#!/usr/bin/env python3
"""Build ``results/pilot/runs.jsonl`` from every readable run source.

The pilot is a union of two importers, because the runs were stored two ways:

- job trees under ``~/NEMESIS/probes`` (``tools/import_runs.py``);
- zip exports on the Desktop (``tools/import_offline.py``).

Both are merged here and seeds are reassigned per task x model in run-time order,
so the output is stable and each record keeps exactly one meaning.

Usage::

    python3 tools/build_pilot.py \\
        --jobs ~/NEMESIS/probes \\
        --acoustic ~/Desktop \\
        --tasks benchmark/tasks \\
        --out results/pilot/runs.jsonl
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from import_offline import import_acoustic
from import_runs import import_source


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=Path, help="root of packaged job trees")
    parser.add_argument("--acoustic", type=Path, help="directory holding acoustic zip exports")
    parser.add_argument("--tasks", type=Path, default=Path("benchmark/tasks"))
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    notes: list[str] = []
    records: list[dict] = []

    if args.jobs:
        job_records, job_notes = import_source(args.jobs, args.tasks)
        records.extend(job_records)
        notes.extend(job_notes)

    if args.acoustic:
        zips = sorted(args.acoustic.glob("acoustic-mantainence-*.zip"))
        if not zips:
            notes.append(f"{args.acoustic}: no acoustic zip exports found")
        records.extend(import_acoustic(zips, notes))

    records.sort(key=lambda r: (r["task"], r["model"], r["run_utc"] or ""))
    counts: dict[tuple[str, str], int] = {}
    for record in records:
        key = (record["task"], record["model"])
        counts[key] = counts.get(key, 0) + 1
        record["seed"] = counts[key]
    records.sort(key=lambda r: (r["task"], r["model"], r["seed"]))

    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, sort_keys=True) + "\n")

    tasks = sorted({r["task"] for r in records})
    models = sorted({r["model"] for r in records})
    print(f"{len(records)} records, {len(tasks)} task(s), {len(models)} model(s)")
    for note in notes:
        print(f"  note: {note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
