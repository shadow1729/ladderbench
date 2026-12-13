#!/usr/bin/env python3
"""Fingerprint an archive without copying it.

Records the size, modification time and SHA-256 of every file, plus one
combined hash for the whole archive. The result is a receipt: it proves which
files existed at a given moment and that they have not changed since.

It never copies, moves or modifies anything; it only reads and writes one JSON
file.

Usage::

    python3 tools/fingerprint_archive.py /path/to/archive \\
        --out provenance/archive-fingerprint.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", ".venv", ".DS_Store"}


def sha256_file(path: Path, block: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(block):
            digest.update(chunk)
    return digest.hexdigest()


def fingerprint(root: str | Path) -> dict:
    root = Path(root).resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"{root} is not a directory")

    entries: list[dict] = []
    combined = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_dir() or any(part in SKIP_DIRS for part in path.parts):
            continue
        relative = path.relative_to(root).as_posix()
        stat = path.stat()
        digest = sha256_file(path)
        entries.append(
            {
                "path": relative,
                "size": stat.st_size,
                "mtime_utc": datetime.fromtimestamp(
                    stat.st_mtime, tz=timezone.utc
                ).isoformat(timespec="seconds"),
                "sha256": digest,
            }
        )
        combined.update(relative.encode("utf-8"))
        combined.update(b"\0")
        combined.update(digest.encode("ascii"))
        combined.update(b"\0")

    total_bytes = sum(entry["size"] for entry in entries)
    return {
        "root": root.name,
        "files": len(entries),
        "bytes": total_bytes,
        "archive_sha256": combined.hexdigest(),
        "generated_utc": datetime.now(tz=timezone.utc).isoformat(timespec="seconds"),
        "entries": entries,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    record = fingerprint(args.archive)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(
        f"{record['files']} files, {record['bytes'] / 1e6:.1f} MB, "
        f"archive sha256 {record['archive_sha256'][:16]}..."
    )
    print(f"written to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
