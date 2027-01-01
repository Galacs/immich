#!/usr/bin/env python3
"""Lower the minimum OS metadata of Flutter/iOS binaries to iOS 14.

Flutter 3.47+ ships an engine built with an iOS 15 minimum. The engine is
otherwise still usable on iOS 14, so this helper rewrites the Mach-O minos
load command and the matching MinimumOSVersion plist entry. It is only used
for the unsigned, TrollStore-installed iOS 14 build.

Usage:
    patch_ios14.py patch <path> [<path> ...]
    patch_ios14.py verify <path> [<path> ...]
"""

from __future__ import annotations

import argparse
import os
import plistlib
import struct
import sys
from pathlib import Path

TARGET = (14, 0, 0)
TARGET_STRING = "14.0"

MH_MAGIC = 0xFEEDFACE
MH_CIGAM = 0xCEFAEDFE
MH_MAGIC_64 = 0xFEEDFACF
MH_CIGAM_64 = 0xCFFAEDFE
FAT_MAGIC = 0xCAFEBABE
FAT_CIGAM = 0xBEBAFECA
FAT_MAGIC_64 = 0xCAFEBABF
FAT_CIGAM_64 = 0xBFBAFECA

LC_VERSION_MIN_IPHONEOS = 0x24
LC_BUILD_VERSION = 0x32


def decode_version(value: int) -> tuple[int, int, int]:
    return (value >> 16) & 0xFFFF, (value >> 8) & 0xFF, value & 0xFF


def encode_version(value: tuple[int, int, int]) -> int:
    return (value[0] << 16) | (value[1] << 8) | value[2]


def version_string(value: tuple[int, int, int]) -> str:
    return ".".join(str(part) for part in value)


def slices(data: bytes) -> list[tuple[int, int]]:
    if len(data) < 4:
        return []

    magic_be = struct.unpack_from(">I", data, 0)[0]
    if magic_be == FAT_MAGIC or magic_be == FAT_MAGIC_64:
        is_64 = magic_be == FAT_MAGIC_64
        count = struct.unpack_from(">I", data, 4)[0]
        records: list[tuple[int, int]] = []
        entry_size = 32 if is_64 else 20
        for index in range(count):
            offset = 8 + index * entry_size
            if is_64:
                slice_offset, slice_size = struct.unpack_from(">QQ", data, offset + 8)
            else:
                slice_offset, slice_size = struct.unpack_from(">II", data, offset + 8)
            records.append((slice_offset, slice_size))
        return records

    magic_le = struct.unpack_from("<I", data, 0)[0]
    if magic_le in (MH_MAGIC, MH_CIGAM, MH_MAGIC_64, MH_CIGAM_64):
        return [(0, len(data))]
    return []


def iter_macho_files(paths: list[Path]):
    for root in paths:
        if root.is_file():
            yield root
            continue
        for directory, _dirs, files in os.walk(root):
            for name in files:
                candidate = Path(directory) / name
                try:
                    with candidate.open("rb") as handle:
                        header = handle.read(4)
                except OSError:
                    continue
                if len(header) != 4:
                    continue
                magic = struct.unpack(">I", header)[0]
                if magic in (
                    FAT_MAGIC,
                    FAT_MAGIC_64,
                ) or struct.unpack("<I", header)[0] in (
                    MH_MAGIC,
                    MH_CIGAM,
                    MH_MAGIC_64,
                    MH_CIGAM_64,
                ):
                    yield candidate


def patch_macho(path: Path) -> list[str]:
    data = bytearray(path.read_bytes())
    changed: list[str] = []
    for slice_offset, _slice_size in slices(data):
        magic = struct.unpack_from("<I", data, slice_offset)[0]
        if magic == MH_MAGIC_64:
            header_size = 32
            ncmds_offset = slice_offset + 16
        elif magic == MH_MAGIC:
            header_size = 28
            ncmds_offset = slice_offset + 16
        else:
            continue
        ncmds = struct.unpack_from("<I", data, ncmds_offset)[0]
        command = slice_offset + header_size
        for _ in range(ncmds):
            cmd, cmdsize = struct.unpack_from("<II", data, command)
            if cmdsize < 8:
                break
            if cmd == LC_BUILD_VERSION:
                minos = decode_version(struct.unpack_from("<I", data, command + 12)[0])
                if minos > TARGET:
                    struct.pack_into("<I", data, command + 12, encode_version(TARGET))
                    changed.append(f"minos {version_string(minos)} -> {TARGET_STRING}")
            elif cmd == LC_VERSION_MIN_IPHONEOS:
                minos = decode_version(struct.unpack_from("<I", data, command + 8)[0])
                if minos > TARGET:
                    struct.pack_into("<I", data, command + 8, encode_version(TARGET))
                    changed.append(f"version_min {version_string(minos)} -> {TARGET_STRING}")
            command += cmdsize

    if changed:
        path.write_bytes(data)
    return changed


def patch_plist(path: Path) -> list[str]:
    try:
        with path.open("rb") as handle:
            data = plistlib.load(handle)
    except Exception:
        return []
    if not isinstance(data, dict):
        return []

    changed: list[str] = []
    for key in ("MinimumOSVersion", "LSMinimumSystemVersion"):
        value = data.get(key)
        if not isinstance(value, str):
            continue
        try:
            parsed = tuple(int(part) for part in value.split("."))
        except ValueError:
            continue
        if parsed > TARGET:
            data[key] = TARGET_STRING
            changed.append(f"{key} {value} -> {TARGET_STRING}")

    if not changed:
        return []

    fmt = plistlib.FMT_BINARY if path.read_bytes()[:8] == b"bplist00" else plistlib.FMT_XML
    with path.open("wb") as handle:
        plistlib.dump(data, handle, fmt=fmt, sort_keys=False)
    return changed


def patch_paths(paths: list[Path]) -> int:
    for path in iter_macho_files(paths):
        changed = patch_macho(path)
        if changed:
            print(f"patched {path}: {', '.join(changed)}")

    for root in paths:
        if root.is_file():
            candidates = [root] if root.suffix == ".plist" else []
        else:
            candidates = [Path(directory) / name for directory, _dirs, files in os.walk(root) for name in files if name.endswith(".plist")]
        for candidate in candidates:
            changed = patch_plist(candidate)
            if changed:
                print(f"patched {candidate}: {', '.join(changed)}")
    return 0


def verify_paths(paths: list[Path]) -> int:
    failures: list[str] = []
    for path in iter_macho_files(paths):
        data = path.read_bytes()
        reported: list[str] = []
        for slice_offset, _slice_size in slices(data):
            magic = struct.unpack_from("<I", data, slice_offset)[0]
            if magic == MH_MAGIC_64:
                header_size = 32
            elif magic == MH_MAGIC:
                header_size = 28
            else:
                continue
            ncmds = struct.unpack_from("<I", data, slice_offset + 16)[0]
            command = slice_offset + header_size
            for _ in range(ncmds):
                cmd, cmdsize = struct.unpack_from("<II", data, command)
                if cmdsize < 8:
                    break
                if cmd == LC_BUILD_VERSION:
                    minos = decode_version(struct.unpack_from("<I", data, command + 12)[0])
                elif cmd == LC_VERSION_MIN_IPHONEOS:
                    minos = decode_version(struct.unpack_from("<I", data, command + 8)[0])
                else:
                    command += cmdsize
                    continue
                if minos > TARGET:
                    reported.append(version_string(minos))
                command += cmdsize
        if reported:
            failures.append(f"{path}: minimum OS {', '.join(sorted(set(reported)))}")
    if failures:
        print("Binaries still require a newer iOS:", file=sys.stderr)
        for failure in failures:
            print(f"  {failure}", file=sys.stderr)
        return 1

    print(f"All Mach-O binaries under {', '.join(str(path) for path in paths)} require iOS {TARGET_STRING} or older")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("patch", "verify"))
    parser.add_argument("paths", nargs="+", type=Path)
    args = parser.parse_args()
    if args.action == "patch":
        return patch_paths(args.paths)
    return verify_paths(args.paths)


if __name__ == "__main__":
    raise SystemExit(main())
