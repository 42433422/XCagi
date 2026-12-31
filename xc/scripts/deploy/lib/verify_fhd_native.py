#!/usr/bin/env python3
"""Static and runtime ABI checks for the CVM x86-64 glibc 2.28 release wheel."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import zipfile

TARGET = "manylinux_2_28_x86_64"
TAG = f"cp311-abi3-{TARGET}"
NATIVE = "xcagi_core/xcagi_core.abi3.so"


def digest(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def glibc_requirements(output):
    names = re.findall(r"\bName:\s+(GLIBC_\S+)", output)
    if not names:
        raise ValueError("no GLIBC version needs found in native ELF")
    parsed = []
    for name in names:
        raw = name.removeprefix("GLIBC_")
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,2}", raw):
            raise ValueError("unsupported GLIBC symbol version")
        parts = tuple(map(int, raw.split(".")))
        version = parts + (0,) * (3 - len(parts))
        if version > (2, 28, 0):
            raise ValueError(f"native ELF requires {name}, above CVM 2.28")
        parsed.append(version)
    return ".".join(map(str, max(parsed)[:2]))


def verify_elf(path, *, run=subprocess.check_output):
    path = Path(path)
    with path.open("rb") as stream:
        header = stream.read(64)
    if (
        len(header) < 64
        or header[:6] != b"\x7fELF\x02\x01"
        or struct.unpack_from("<H", header, 18)[0] != 62
    ):
        raise ValueError("expected little-endian ELF64 x86-64")
    if struct.unpack_from("<H", header, 16)[0] != 3:
        raise ValueError("expected ELF shared object")
    env = {**os.environ, "LC_ALL": "C"}
    output = run(
        ["readelf", "--version-info", "--wide", str(path)],
        text=True,
        timeout=30,
        env=env,
    )
    return {
        "elf_sha256": digest(path),
        "glibc_max": glibc_requirements(output),
        "machine": "linux/amd64",
    }


def verify_wheel(path):
    path = Path(path)
    if not path.name.endswith(f"-{TAG}.whl"):
        raise ValueError("wheel has wrong cp311-abi3 platform tag")
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        metadata = [n for n in names if n.endswith(".dist-info/WHEEL")]
        if (
            len(metadata) != 1
            or names.count(NATIVE) != 1
            or len(names) != len(set(names))
        ):
            raise ValueError("wheel metadata or native module missing/ambiguous")
        if f"Tag: {TAG}" not in archive.read(metadata[0]).decode().splitlines():
            raise ValueError("wheel metadata tag mismatch")
        # This original host archive exposes xcagi_core directly. Reject extra
        # bundled ELF libraries rather than silently dropping them during install.
        for item in archive.infolist():
            if item.is_dir() or item.filename == NATIVE:
                continue
            with archive.open(item) as stream:
                if stream.read(4) == b"\x7fELF":
                    raise ValueError("unexpected additional wheel ELF")
        return hashlib.sha256(archive.read(NATIVE)).hexdigest()


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--wheel", type=Path, required=True)
    p.add_argument("--elf", type=Path, required=True)
    p.add_argument("--receipt", type=Path, required=True)
    p.add_argument("--source-sha", required=True)
    p.add_argument("--tool-sha", required=True)
    p.add_argument("--source-tree", required=True)
    p.add_argument("--image", required=True)
    p.add_argument("--verify-existing", action="store_true")
    args = p.parse_args()
    for identity in (args.source_sha, args.tool_sha, args.source_tree):
        if not re.fullmatch(r"[0-9a-f]{40}", identity):
            raise ValueError("invalid frozen Git identity")
    if not re.fullmatch(
        r"quay\.io/pypa/manylinux_2_28_x86_64@sha256:[0-9a-f]{64}", args.image
    ):
        raise ValueError("unpinned manylinux image")
    evidence = verify_elf(args.elf)
    if verify_wheel(args.wheel) != evidence["elf_sha256"]:
        raise ValueError("installed ELF differs from wheel module")
    expected = {
        **evidence,
        "wheel_sha256": digest(args.wheel),
        "tag": TAG,
        "source_sha": args.source_sha,
        "tool_sha": args.tool_sha,
        "source_tree": args.source_tree,
        "image": args.image,
        "runtime_import_sql": True,
    }
    if args.verify_existing:
        if json.loads(args.receipt.read_text()) != expected:
            raise ValueError("native receipt/source/ELF mismatch")
    else:
        # Only the pinned container invokes this after actual import + SQLite smoke.
        with args.receipt.open("x") as f:
            json.dump(expected, f, sort_keys=True)
            f.write("\n")


if __name__ == "__main__":
    main()
