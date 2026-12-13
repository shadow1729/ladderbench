"""Normalise runner output into one record shape.

Different harnesses report different keys (``reward``, ``score``, ``value``).
Everything downstream speaks :class:`Record`.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable


@dataclass(frozen=True)
class Record:
    """One scored run.

    The first six fields are the minimum needed to aggregate. The rest are what a
    *published* record must also carry, so a reader can tell which model, which
    day, under which verdict and after which audit.
    """

    task: str
    model: str
    seed: int
    score: float
    passed: bool
    bar: float | None = None
    metric: str | None = None
    direction: str = "higher"
    runtime_s: float | None = None
    model_version: str | None = None
    effort: str | None = None
    gate: str | None = None
    audit: str | None = None
    categories: tuple[str, ...] = ()
    run_utc: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _first_number(obj: dict) -> float:
    for key in ("reward", "score", "value", "mean_reward", "accuracy"):
        if key in obj and isinstance(obj[key], (int, float)):
            return float(obj[key])
    for value in obj.values():
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    raise ValueError(f"no numeric score in {sorted(obj)}")


def _optional_str(value: Any) -> str | None:
    return None if value is None else str(value)


def record_from_dict(data: dict[str, Any]) -> Record:
    score = float(data["score"])
    bar = data.get("bar")
    direction = str(data.get("direction") or "higher")
    if data.get("passed") is not None:
        passed = bool(data["passed"])
    elif "reward" in data:
        passed = float(data["reward"]) >= 1.0
    elif bar is not None:
        passed = score <= float(bar) if direction == "lower" else score >= float(bar)
    else:
        raise ValueError("record needs 'passed', 'reward' or 'bar'")
    return Record(
        task=str(data["task"]),
        model=str(data["model"]),
        seed=int(data.get("seed", 0)),
        score=score,
        passed=bool(passed),
        bar=None if bar is None else float(bar),
        metric=_optional_str(data.get("metric")),
        direction=str(data.get("direction") or "higher"),
        runtime_s=None if data.get("runtime_s") is None else float(data["runtime_s"]),
        model_version=_optional_str(data.get("model_version")),
        effort=_optional_str(data.get("effort")),
        gate=_optional_str(data.get("gate")),
        audit=_optional_str(data.get("audit")),
        categories=tuple(data.get("categories") or ()),
        run_utc=_optional_str(data.get("run_utc")),
    )


def load_jsonl(path: str | Path) -> list[Record]:
    records: list[Record] = []
    with open(path, encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            line = line.strip()
            if not line:
                continue
            try:
                records.append(record_from_dict(json.loads(line)))
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"{path}:{line_number}: {exc}") from exc
    return records


def write_jsonl(path: str | Path, records: Iterable[Record]) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record.to_dict(), sort_keys=True) + "\n")


def read_reward_file(path: str | Path, task: str, model: str, seed: int = 0) -> Record:
    """Read a ``reward.json`` with a ``reward``, ``score`` or ``value`` key."""

    with open(path, encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"{path}: expected a JSON object")
    score = _first_number(payload)
    return Record(
        task=task,
        model=model,
        seed=seed,
        score=score,
        passed=score >= float(payload.get("bar", 1.0)),
        bar=payload.get("bar"),
    )
