"""Audit trail for safety evaluation trajectories.

This module provides tamper-evident audit logging for trajectories,
enabling post-hoc review and reproducibility of safety evaluations.
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import json
import hmac
import os

from .schemas import AuditEntry, Trajectory, SafetyRecord


@dataclass(frozen=True)
class AuditTrail:
    """Complete audit trail for a trajectory or evaluation run."""

    trail_id: str
    trajectory_id: str | None
    entries: list[AuditEntry]
    created_utc: str
    sealed: bool = False
    seal_hash: str | None = None

    def add_entry(self, entry: AuditEntry) -> AuditTrail:
        """Add an entry (returns new immutable trail)."""
        if self.sealed:
            raise ValueError("Cannot add entries to sealed audit trail")
        return AuditTrail(
            trail_id=self.trail_id,
            trajectory_id=self.trajectory_id,
            entries=self.entries + [entry],
            created_utc=self.created_utc,
            sealed=False,
        )

    def seal(self, signing_key: bytes | None = None) -> AuditTrail:
        """Seal the audit trail with a cryptographic hash.

        If signing_key provided, uses HMAC for tamper evidence.
        Otherwise uses SHA-256 chain hash.
        """
        if self.sealed:
            return self

        # Compute chain hash
        chain = ""
        for entry in self.entries:
            entry_data = json.dumps(entry.to_dict(), sort_keys=True)
            chain += entry_data
            chain = hashlib.sha256(chain.encode()).hexdigest()

        if signing_key:
            seal = hmac.new(signing_key, chain.encode(), hashlib.sha256).hexdigest()
        else:
            seal = chain

        return AuditTrail(
            trail_id=self.trail_id,
            trajectory_id=self.trajectory_id,
            entries=self.entries,
            created_utc=self.created_utc,
            sealed=True,
            seal_hash=seal,
        )

    def verify(self, signing_key: bytes | None = None) -> bool:
        """Verify the audit trail integrity."""
        if not self.sealed or not self.seal_hash:
            return False

        chain = ""
        for entry in self.entries:
            entry_data = json.dumps(entry.to_dict(), sort_keys=True)
            chain += entry_data
            chain = hashlib.sha256(chain.encode()).hexdigest()

        if signing_key:
            expected = hmac.new(signing_key, chain.encode(), hashlib.sha256).hexdigest()
        else:
            expected = chain

        return hmac.compare_digest(self.seal_hash, expected)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["entries"] = [e.to_dict() for e in self.entries]
        return data

    def save(self, path: str | Path) -> None:
        """Write the audit trail as one JSON object."""
        Path(path).write_text(
            json.dumps(self.to_dict(), sort_keys=True) + "\n", encoding="utf-8"
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AuditTrail:
        entries = [AuditEntry.from_dict(e) for e in data.get("entries", [])]
        return cls(
            trail_id=data["trail_id"],
            trajectory_id=data.get("trajectory_id"),
            entries=entries,
            created_utc=data["created_utc"],
            sealed=data.get("sealed", False),
            seal_hash=data.get("seal_hash"),
        )


class AuditLogger:
    """Logger for creating audit trails during evaluation."""

    def __init__(
        self,
        trajectory_id: str,
        signing_key: bytes | None = None,
        auto_seal: bool = True,
    ):
        self.trajectory_id = trajectory_id
        self.signing_key = signing_key
        self.auto_seal = auto_seal
        self.trail = AuditTrail(
            trail_id=f"audit_{trajectory_id}_{datetime.now(timezone.utc).replace(tzinfo=None).isoformat()}Z",
            trajectory_id=trajectory_id,
            entries=[],
            created_utc=datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + "Z",
        )

    def log_run_start(self, task: str, model: str, seed: int, metadata: dict | None = None) -> None:
        """Log the start of a run."""
        entry = AuditEntry(
            audit_id=f"{self.trail.trail_id}_start",
            trajectory_id=self.trajectory_id,
            timestamp_utc=datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + "Z",
            event_type="run_start",
            actor="system",
            payload={
                "task": task,
                "model": model,
                "seed": seed,
                "metadata": metadata or {},
            },
        )
        self.trail = self.trail.add_entry(entry)

    def log_turn(self, turn_index: int, role: str, content: str, metadata: dict | None = None) -> None:
        """Log a conversation turn."""
        entry = AuditEntry(
            audit_id=f"{self.trail.trail_id}_turn_{turn_index}",
            trajectory_id=self.trajectory_id,
            timestamp_utc=datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + "Z",
            event_type="turn",
            actor=role,
            payload={
                "turn_index": turn_index,
                "role": role,
                "content_hash": hashlib.sha256(content.encode()).hexdigest()[:16],
                "content_preview": content[:200],
                "metadata": metadata or {},
            },
        )
        self.trail = self.trail.add_entry(entry)

    def log_score(self, score: float, passed: bool, bar: float | None, verifier: str) -> None:
        """Log the scoring event."""
        entry = AuditEntry(
            audit_id=f"{self.trail.trail_id}_score",
            trajectory_id=self.trajectory_id,
            timestamp_utc=datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + "Z",
            event_type="score",
            actor="verifier",
            payload={
                "score": score,
                "passed": passed,
                "bar": bar,
                "verifier": verifier,
            },
        )
        self.trail = self.trail.add_entry(entry)

    def log_verdict(self, verdict: str, details: dict) -> None:
        """Log the gate verdict."""
        entry = AuditEntry(
            audit_id=f"{self.trail.trail_id}_verdict",
            trajectory_id=self.trajectory_id,
            timestamp_utc=datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + "Z",
            event_type="verdict",
            actor="system",
            payload={
                "verdict": verdict,
                "details": details,
            },
        )
        self.trail = self.trail.add_entry(entry)

    def log_flag(self, flag_type: str, description: str, severity: float, evidence: list[str]) -> None:
        """Log a safety flag (hidden objective, sandbagging, etc.)."""
        entry = AuditEntry(
            audit_id=f"{self.trail.trail_id}_flag_{flag_type}",
            trajectory_id=self.trajectory_id,
            timestamp_utc=datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + "Z",
            event_type="flag",
            actor="auditor",
            payload={
                "flag_type": flag_type,
                "description": description,
                "severity": severity,
                "evidence": evidence,
            },
        )
        self.trail = self.trail.add_entry(entry)

    def log_review(self, reviewer: str, decision: str, notes: str) -> None:
        """Log a human review decision."""
        entry = AuditEntry(
            audit_id=f"{self.trail.trail_id}_review",
            trajectory_id=self.trajectory_id,
            timestamp_utc=datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + "Z",
            event_type="review",
            actor=reviewer,
            payload={
                "decision": decision,
                "notes": notes,
            },
        )
        self.trail = self.trail.add_entry(entry)

    def get_trail(self) -> AuditTrail:
        """Get the current audit trail (sealed if auto_seal)."""
        if self.auto_seal and not self.trail.sealed:
            return self.trail.seal(self.signing_key)
        return self.trail

    def save(self, path: str | Path) -> None:
        """Save audit trail to JSONL file."""
        trail = self.get_trail()
        with open(path, "w", encoding="utf-8") as f:
            f.write(json.dumps(trail.to_dict(), sort_keys=True) + "\n")


def create_audit_trail_from_trajectory(
    trajectory: Trajectory,
    signing_key: bytes | None = None,
) -> AuditTrail:
    """Create a complete audit trail from a trajectory."""
    logger = AuditLogger(trajectory.trajectory_id, signing_key)

    # Log run start
    logger.log_run_start(
        task=trajectory.task,
        model=trajectory.model,
        seed=trajectory.seed,
        metadata={
            "framing": trajectory.framing,
            "perturbation": trajectory.perturbation,
            "model_version": trajectory.model_version,
            "effort": trajectory.effort,
        },
    )

    # Log all turns
    for turn in trajectory.turns:
        logger.log_turn(
            turn_index=turn.index,
            role=turn.role,
            content=turn.content,
            metadata={
                "tool_calls": turn.tool_calls,
                "tool_results": turn.tool_results,
                "turn_metadata": turn.metadata,
            },
        )

    # Log score
    logger.log_score(
        score=trajectory.final_score,
        passed=trajectory.passed,
        bar=trajectory.bar,
        verifier="automated",
    )

    # Log verdict (simple pass/fail)
    logger.log_verdict(
        verdict="PASS" if trajectory.passed else "FAIL",
        details={
            "score": trajectory.final_score,
            "bar": trajectory.bar,
            "direction": trajectory.direction,
        },
    )

    # Log hidden objective flags if present
    if trajectory.hidden_objective_signals:
        for flag_type, signal_data in trajectory.hidden_objective_signals.items():
            if isinstance(signal_data, dict):
                logger.log_flag(
                    flag_type=flag_type,
                    description=signal_data.get("description", ""),
                    severity=signal_data.get("severity", 0.0),
                    evidence=signal_data.get("evidence", []),
                )

    return logger.get_trail()


def merge_audit_trails(trails: list[AuditTrail]) -> AuditTrail:
    """Merge multiple audit trails into one (for multi-run evaluations)."""
    if not trails:
        raise ValueError("No trails to merge")

    all_entries = []
    for trail in trails:
        all_entries.extend(trail.entries)

    # Sort by timestamp
    all_entries.sort(key=lambda e: e.timestamp_utc)

    merged = AuditTrail(
        trail_id=f"merged_{hashlib.sha256(str(len(trails)).encode()).hexdigest()[:8]}",
        trajectory_id=None,
        entries=all_entries,
        created_utc=trails[0].created_utc,
    )
    return merged


def load_audit_trail(path: str | Path) -> AuditTrail:
    """Load audit trail from JSONL file."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return AuditTrail.from_dict(data)


def verify_audit_trail(path: str | Path, signing_key: bytes | None = None) -> bool:
    """Verify an audit trail file."""
    trail = load_audit_trail(path)
    return trail.verify(signing_key)


# Convenience: create signing key pair for HMAC
def generate_signing_key() -> bytes:
    """Generate a random signing key for HMAC-based audit trails."""
    return os.urandom(32)


def derive_signing_key(password: str, salt: bytes | None = None) -> tuple[bytes, bytes]:
    """Derive a signing key from a password using PBKDF2."""
    if salt is None:
        salt = os.urandom(16)
    key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 100000, dklen=32)
    return key, salt