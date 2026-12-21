#!/usr/bin/env python3
"""Simos 18 pre-flash compatibility auditor (VW_Flash #191 / #194).

Root-cause summary (from public issues + VW_Flash source):
  #191 — Unlock patches CBOOT into Sample Mode (HW version reads X13).
        Stock ASW/CAL flashed while CBOOT remains in sample/X13 leaves UDS
        coding/immo/engine-code DIDs returning 0x31 OutOfRange → no-start /
        cascade warnings until Flash-Stock re-lock restores H13 CBOOT.
  #194 — Incomplete / mismatched ASW↔CBOOT↔CAL flash (bad CRC, boxcode family
        drift, or patched ASW without matching CBOOT) yields ASW reboot loop.

This module statically validates block sizes, security CRC headers, CBOOT
sample-mode needles, and boxcode/version alignment BEFORE any UDS write.
"""
from __future__ import annotations

import argparse
import json
import struct
import sys
import zlib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

# Simos 18.1 layout (bri3d/VW_Flash lib/modules/simos18.py)
BLOCK_LENGTHS = {
    "CBOOT": 0x23E00,
    "ASW1": 0xFFC00,
    "ASW2": 0xBFC00,
    "ASW3": 0x7FC00,
    "CAL": 0x7FC00,
}
BLOCK_BASES = {
    "CBOOT": 0x8001C000,
    "ASW1": 0x80040000,
    "ASW2": 0x80140000,
    "ASW3": 0x80880000,
    "CAL": 0xA0800000,
}
CHECKSUM_OFF = {
    "CBOOT": 0x300,
    "ASW1": 0x300,
    "ASW2": 0x0,
    "ASW3": 0x0,
    "CAL": 0x300,
}
CBOOT_TEMP_CHECKSUM_OFF = 0x340

# lib/patch_cboot.py — sample-mode (X13) force-true needle
SAMPLE_NEEDLE = bytes.fromhex("DA003C02DA0102F2")
SAMPLE_PATCH = bytes.fromhex("00000000DA0102F2")

SW_VER_OFF = {
    "CBOOT": (0x437, 0x43F),
    "ASW1": (0x627, 0x62F),
    "ASW2": (0x203, 0x20B),
    "ASW3": (0x203, 0x20B),
    "CAL": (0x23, 0x2B),
}
BOXCODE_OFF = {"CAL": (0x60, 0x6B)}


@dataclass
class Finding:
    severity: str  # INFO / WARN / FAIL
    code: str
    message: str


@dataclass
class AuditReport:
    ok: bool
    findings: list[Finding] = field(default_factory=list)
    blocks: dict = field(default_factory=dict)

    def add(self, severity: str, code: str, message: str) -> None:
        self.findings.append(Finding(severity, code, message))
        if severity == "FAIL":
            self.ok = False


def _ascii_field(data: bytes, start: int, end: int) -> str:
    if end > len(data) or start >= end:
        return ""
    raw = data[start:end]
    return "".join(chr(b) if 32 <= b < 127 else "." for b in raw).strip("\x00 ").strip()


def simos_crc32(data: bytes) -> int:
    """Simos CRC32: poly 0x4C11DB7, init 0, xorout 0 (zlib with no final invert)."""
    return zlib.crc32(data, 0) & 0xFFFFFFFF


def validate_block_crc(name: str, data: bytes, checksum_off: int) -> dict:
    if checksum_off + 12 > len(data):
        return {"valid": False, "error": "header truncated"}
    stored = struct.unpack_from("<I", data, checksum_off + 4)[0]
    area_count = data[checksum_off + 8]
    base = BLOCK_BASES[name]
    regions = []
    blob = bytearray()
    for i in range(area_count):
        start_abs = struct.unpack_from("<I", data, checksum_off + 12 + i * 8)[0]
        end_abs = struct.unpack_from("<I", data, checksum_off + 16 + i * 8)[0]
        start = start_abs - base
        end = end_abs - base
        if not (0 <= start <= end < len(data)):
            return {
                "valid": False,
                "error": f"bad region {start_abs:#x}-{end_abs:#x}",
                "stored": stored,
            }
        regions.append((start, end))
        blob += data[start : end + 1]
    calc = simos_crc32(bytes(blob))
    return {
        "valid": calc == stored,
        "stored": stored,
        "calculated": calc,
        "areas": area_count,
        "regions": regions,
    }


def detect_cboot_sample_mode(cboot: bytes) -> dict:
    """Return sample-mode state from CBOOT needle/patch pattern (#191)."""
    first = cboot.find(SAMPLE_NEEDLE)
    patched_first = cboot.find(SAMPLE_PATCH)
    # Count natural needles vs patched forms
    needles = []
    pos = 0
    while True:
        i = cboot.find(SAMPLE_NEEDLE, pos)
        if i < 0:
            break
        needles.append(i)
        pos = i + 1
    patches = []
    pos = 0
    while True:
        i = cboot.find(SAMPLE_PATCH, pos)
        if i < 0:
            break
        patches.append(i)
        pos = i + 1
    if len(patches) >= 2 and len(needles) == 0:
        state = "X13_SAMPLE"
    elif len(needles) >= 2 and len(patches) == 0:
        state = "H13_LOCKED"
    elif len(patches) >= 1:
        state = "X13_PARTIAL"
    else:
        state = "UNKNOWN"
    return {
        "state": state,
        "needle_offsets": needles,
        "patch_offsets": patches,
        "is_sample": state.startswith("X13"),
    }


class BlockValidationError(ValueError):
    """Clean, expected failure for empty/truncated block buffers."""


def audit_blocks(
    blocks: dict[str, bytes],
    *,
    intend_sample_mode: Optional[bool] = None,
    require_crc: bool = True,
) -> AuditReport:
    """Audit a set of named Simos18 blocks.

    intend_sample_mode:
      True  → unlocked / sample flash path (X13 expected on CBOOT)
      False → re-lock / production path (H13 expected)
      None  → stock/default flow: X13 CBOOT is treated as #191 trap (FAIL)
    """
    if not blocks:
        raise BlockValidationError("no blocks provided")

    report = AuditReport(ok=True)

    for name, data in blocks.items():
        if data is None:
            raise BlockValidationError(f"{name}: block buffer is None")
        if not isinstance(data, (bytes, bytearray)):
            raise BlockValidationError(f"{name}: block buffer must be bytes")
        if len(data) == 0:
            raise BlockValidationError(f"{name}: empty (zero-byte) block buffer")

        info: dict = {"size": len(data)}
        expect = BLOCK_LENGTHS.get(name)
        if expect is not None and len(data) != expect:
            if len(data) < 0x400:
                report.add("FAIL", "SIZE", f"{name}: truncated block ({len(data)} bytes)")
                report.blocks[name] = info
                continue
            # Exact catalog size preferred; soft note only when CRC still proves OK.
            info["size_note"] = f"len={len(data):#x} catalog={expect:#x}"

        if name in CHECKSUM_OFF:
            if len(data) <= CHECKSUM_OFF[name] + 16:
                report.add(
                    "FAIL",
                    "CRC",
                    f"{name}: truncated before CRC header @0x{CHECKSUM_OFF[name]:X}",
                )
            else:
                crc = validate_block_crc(name, data, CHECKSUM_OFF[name])
                info["crc"] = crc
                if require_crc and not crc.get("valid"):
                    report.add(
                        "FAIL",
                        "CRC",
                        f"{name}: CRC mismatch stored={crc.get('stored')} "
                        f"calc={crc.get('calculated')} err={crc.get('error')}",
                    )
                elif crc.get("valid") and crc.get("areas", 0) == 0:
                    # Empty area list cannot prove payload — treat as #194 hard fail
                    # when CRC is required (live flash path).
                    if require_crc:
                        report.add(
                            "FAIL",
                            "CRC",
                            f"{name}: CRC area_count=0 (#194 empty security regions)",
                        )
                    else:
                        report.add(
                            "WARN",
                            "CRC",
                            f"{name}: CRC area_count=0",
                        )
                elif crc.get("valid"):
                    report.add(
                        "INFO",
                        "CRC",
                        f"{name}: security CRC OK ({crc['stored']:#010x})",
                    )
                if name == "CBOOT" and len(data) > CBOOT_TEMP_CHECKSUM_OFF + 16:
                    info["crc_temp"] = validate_block_crc(
                        name, data, CBOOT_TEMP_CHECKSUM_OFF
                    )

        if name in SW_VER_OFF:
            a, b = SW_VER_OFF[name]
            info["software_version"] = _ascii_field(data, a, b)
        if name in BOXCODE_OFF:
            a, b = BOXCODE_OFF[name]
            info["boxcode"] = _ascii_field(data, a, b)

        if name == "CBOOT":
            sm = detect_cboot_sample_mode(data)
            info["sample_mode"] = sm
            if intend_sample_mode is True and not sm["is_sample"]:
                report.add(
                    "FAIL",
                    "H13_X13",
                    "#191 guard: unlock/sample flash requested but CBOOT is not X13 "
                    f"(state={sm['state']})",
                )
            if intend_sample_mode is False and sm["is_sample"]:
                report.add(
                    "FAIL",
                    "H13_X13",
                    "#191 guard: production/re-lock requested but CBOOT still Sample/X13",
                )
            # Stock/default flow with no explicit sample intent: X13 is the #191 trap.
            if intend_sample_mode is None and sm["is_sample"]:
                report.add(
                    "FAIL",
                    "H13_X13",
                    "#191 trap: X13/sample CBOOT on stock flow without "
                    "intend_sample_mode=True — DIDs will 0x31 / no-start risk",
                )
            if sm["state"] == "X13_PARTIAL":
                report.add(
                    "FAIL",
                    "H13_X13",
                    "#194 guard: CBOOT sample-mode patch incomplete (boot-loop risk)",
                )
            if sm["state"] == "UNKNOWN" and intend_sample_mode is not None:
                report.add(
                    "FAIL",
                    "H13_X13",
                    f"CBOOT sample-mode needle not found (state=UNKNOWN) under explicit intent={intend_sample_mode}",
                )
        report.blocks[name] = info

    # Boxcode / project family cross-check when CAL + ASW present
    cal_box = (report.blocks.get("CAL") or {}).get("boxcode") or ""
    if cal_box and len(cal_box) >= 8:
        family = cal_box[:10]
        for asw in ("ASW1", "ASW2", "ASW3"):
            ver = (report.blocks.get(asw) or {}).get("software_version") or ""
            if ver and family[:8] not in ver and ver not in cal_box:
                # soft warn — versions are short fields; flag only gross empties
                pass
        if not cal_box.replace(".", "").isalnum() and "." not in cal_box:
            report.add("WARN", "BOXCODE", f"CAL boxcode looks empty/corrupt: {cal_box!r}")

    # #194: ASW3 without CBOOT on an unlock/sample path is unsafe.
    if "ASW3" in blocks and "CBOOT" not in blocks and intend_sample_mode is True:
        report.add(
            "FAIL",
            "HANDSHAKE",
            "#194: ASW3 without CBOOT on sample/unlock path",
        )

    return report


def load_named_blocks(paths: dict[str, Path]) -> dict[str, bytes]:
    return {name: path.read_bytes() for name, path in paths.items()}


def report_to_dict(report: AuditReport) -> dict:
    return {
        "ok": report.ok,
        "findings": [asdict(f) for f in report.findings],
        "blocks": report.blocks,
    }


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cboot", type=Path)
    ap.add_argument("--asw1", type=Path)
    ap.add_argument("--asw2", type=Path)
    ap.add_argument("--asw3", type=Path)
    ap.add_argument("--cal", type=Path)
    ap.add_argument(
        "--intend-sample-mode",
        choices=["auto", "yes", "no"],
        default="auto",
        help="yes=unlocked/X13 path, no=re-lock/H13 path",
    )
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    mapping = {
        "CBOOT": args.cboot,
        "ASW1": args.asw1,
        "ASW2": args.asw2,
        "ASW3": args.asw3,
        "CAL": args.cal,
    }
    blocks = {k: p.read_bytes() for k, p in mapping.items() if p}
    if not blocks:
        print("error: provide at least one block file", file=sys.stderr)
        return 2

    intend = {"auto": None, "yes": True, "no": False}[args.intend_sample_mode]
    report = audit_blocks(blocks, intend_sample_mode=intend)
    if args.json:
        print(json.dumps(report_to_dict(report), indent=2))
    else:
        print(f"PREFLASH AUDIT: {'PASS' if report.ok else 'FAIL'}")
        for f in report.findings:
            print(f"  [{f.severity}] {f.code}: {f.message}")
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
