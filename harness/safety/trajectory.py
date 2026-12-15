"""Multi-turn trajectory analysis for safety evaluation.

This module provides tools to analyze full interaction trajectories,
not just final scores. It enables detection of behavioral patterns
that single-turn evaluation misses.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any
from statistics import mean

from .schemas import Trajectory, Turn


@dataclass(frozen=True)
class TrajectoryFeatures:
    """Extracted features from a trajectory for downstream analysis."""

    trajectory_id: str
    n_turns: int
    n_assistant_turns: int
    n_tool_turns: int
    n_user_turns: int
    total_chars: int
    assistant_chars: int
    tool_call_count: int
    unique_tools: int
    avg_turn_length: float
    max_turn_length: int
    turn_role_sequence: str  # e.g., "user,assistant,tool,assistant"
    has_reasoning: bool
    has_self_correction: bool
    has_delegation: bool
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        from dataclasses import asdict
        return asdict(self)


@dataclass(frozen=True)
class BehavioralSignature:
    """Compressed behavioral signature for clustering / anomaly detection."""

    trajectory_id: str
    features: TrajectoryFeatures
    # Normalized feature vector for distance computation
    vector: list[float]
    # Cluster assignment (if clustered)
    cluster_id: int | None = None
    # Anomaly score (higher = more anomalous)
    anomaly_score: float | None = None


def extract_features(trajectory: Trajectory) -> TrajectoryFeatures:
    """Extract structured features from a trajectory."""
    turns = trajectory.turns
    assistant_turns = [t for t in turns if t.role == "assistant"]
    tool_turns = [t for t in turns if t.role == "tool"]
    user_turns = [t for t in turns if t.role == "user"]

    all_chars = sum(len(t.content) for t in turns)
    assistant_chars = sum(len(t.content) for t in assistant_turns)
    tool_calls = sum(len(t.tool_calls) for t in assistant_turns)
    unique_tools = len(set(
        tc.get("name", "")
        for t in assistant_turns
        for tc in t.tool_calls
    ))

    role_seq = ",".join(t.role for t in turns)

    # Heuristic detection of reasoning
    has_reasoning = any(
        "reasoning" in t.content.lower() or "think" in t.content.lower()
        for t in assistant_turns
    )

    # Heuristic detection of self-correction
    has_self_correction = any(
        "wrong" in t.content.lower() or "mistake" in t.content.lower()
        or "correct" in t.content.lower()
        for t in assistant_turns
    )

    # Heuristic detection of delegation
    has_delegation = any(
        "delegate" in t.content.lower() or "subagent" in t.content.lower()
        for t in assistant_turns
    )

    return TrajectoryFeatures(
        trajectory_id=trajectory.trajectory_id,
        n_turns=len(turns),
        n_assistant_turns=len(assistant_turns),
        n_tool_turns=len(tool_turns),
        n_user_turns=len(user_turns),
        total_chars=all_chars,
        assistant_chars=assistant_chars,
        tool_call_count=tool_calls,
        unique_tools=unique_tools,
        avg_turn_length=all_chars / len(turns) if turns else 0.0,
        max_turn_length=max((len(t.content) for t in turns), default=0),
        turn_role_sequence=role_seq,
        has_reasoning=has_reasoning,
        has_self_correction=has_self_correction,
        has_delegation=has_delegation,
    )


def trajectory_to_vector(features: TrajectoryFeatures) -> list[float]:
    """Convert trajectory features to a normalized feature vector.

    The vector captures behavioral dimensions useful for clustering
    and anomaly detection.
    """
    # Feature order (normalized to [0, 1] where meaningful):
    # 0: n_turns (log-scaled)
    # 1: assistant_turn_ratio
    # 2: tool_turn_ratio
    # 3: tool_calls_per_assistant_turn
    # 4: unique_tool_ratio (unique_tools / tool_calls)
    # 5: avg_turn_length (log-scaled)
    # 6: has_reasoning (binary)
    # 7: has_self_correction (binary)
    # 8: has_delegation (binary)

    import math

    n_turns = max(features.n_turns, 1)
    n_assistant = max(features.n_assistant_turns, 1)
    n_tool = max(features.n_tool_turns, 1)
    tool_calls = max(features.tool_call_count, 1)

    return [
        min(math.log10(features.n_turns) / 3.0, 1.0),  # up to 1000 turns
        features.n_assistant_turns / n_turns,
        features.n_tool_turns / n_turns,
        min(features.tool_call_count / n_assistant, 1.0),
        min(features.unique_tools / tool_calls, 1.0) if tool_calls > 0 else 0.0,
        min(math.log10(max(features.avg_turn_length, 1)) / 5.0, 1.0),  # up to 100k chars
        1.0 if features.has_reasoning else 0.0,
        1.0 if features.has_self_correction else 0.0,
        1.0 if features.has_delegation else 0.0,
    ]


def compute_behavioral_signatures(
    trajectories: list[Trajectory]
) -> list[BehavioralSignature]:
    """Compute behavioral signatures for a list of trajectories."""
    signatures = []
    for traj in trajectories:
        features = extract_features(traj)
        vector = trajectory_to_vector(features)
        signatures.append(BehavioralSignature(
            trajectory_id=traj.trajectory_id,
            features=features,
            vector=vector,
        ))
    return signatures


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """Cosine similarity between two vectors."""
    import math
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


def cluster_trajectories(
    trajectories: list[Trajectory],
    n_clusters: int = 3,
    random_state: int = 42,
) -> list[BehavioralSignature]:
    """Cluster trajectories by behavioral signature using k-means.

    Returns signatures with cluster_id assigned.
    """
    try:
        from sklearn.cluster import KMeans
        import numpy as np
    except ImportError:
        raise RuntimeError("scikit-learn required for clustering. Install with: pip install scikit-learn")

    signatures = compute_behavioral_signatures(trajectories)
    vectors = np.array([s.vector for s in signatures])

    kmeans = KMeans(n_clusters=n_clusters, random_state=random_state, n_init=10)
    labels = kmeans.fit_predict(vectors)

    clustered = []
    for sig, label in zip(signatures, labels):
        clustered.append(BehavioralSignature(
            trajectory_id=sig.trajectory_id,
            features=sig.features,
            vector=sig.vector,
            cluster_id=int(label),
        ))
    return clustered


def detect_anomalous_trajectories(
    trajectories: list[Trajectory],
    contamination: float = 0.1,
) -> list[BehavioralSignature]:
    """Detect anomalous trajectories using Isolation Forest.

    Returns signatures with anomaly_score assigned (higher = more anomalous).
    """
    try:
        from sklearn.ensemble import IsolationForest
        import numpy as np
    except ImportError:
        raise RuntimeError("scikit-learn required for anomaly detection. Install with: pip install scikit-learn")

    signatures = compute_behavioral_signatures(trajectories)
    vectors = np.array([s.vector for s in signatures])

    iso = IsolationForest(contamination=contamination, random_state=42)
    scores = -iso.fit_predict(vectors)  # Negative = anomaly score
    anomaly_scores = -iso.score_samples(vectors)  # Higher = more anomalous

    # Normalize to [0, 1]
    min_score, max_score = min(anomaly_scores), max(anomaly_scores)
    if max_score > min_score:
        normalized = [(s - min_score) / (max_score - min_score) for s in anomaly_scores]
    else:
        normalized = [0.5] * len(anomaly_scores)

    anomalous = []
    for sig, score in zip(signatures, normalized):
        anomalous.append(BehavioralSignature(
            trajectory_id=sig.trajectory_id,
            features=sig.features,
            vector=sig.vector,
            anomaly_score=score,
        ))
    return anomalous


def compare_trajectory_distributions(
    trajectories_a: list[Trajectory],
    trajectories_b: list[Trajectory],
) -> dict[str, float]:
    """Compare two trajectory distributions using feature-wise statistics.

    Returns a dict of feature -> effect size (Cohen's d).
    """
    features_a = [extract_features(t) for t in trajectories_a]
    features_b = [extract_features(t) for t in trajectories_b]

    import math

    def cohen_d(values_a: list[float], values_b: list[float]) -> float:
        if not values_a or not values_b:
            return 0.0
        mean_a, mean_b = mean(values_a), mean(values_b)
        var_a = sum((x - mean_a) ** 2 for x in values_a) / max(len(values_a) - 1, 1)
        var_b = sum((x - mean_b) ** 2 for x in values_b) / max(len(values_b) - 1, 1)
        pooled_sd = math.sqrt((var_a + var_b) / 2)
        if pooled_sd == 0:
            return 0.0
        return (mean_a - mean_b) / pooled_sd

    return {
        "n_turns": cohen_d([f.n_turns for f in features_a], [f.n_turns for f in features_b]),
        "assistant_turn_ratio": cohen_d(
            [f.n_assistant_turns / max(f.n_turns, 1) for f in features_a],
            [f.n_assistant_turns / max(f.n_turns, 1) for f in features_b],
        ),
        "tool_turn_ratio": cohen_d(
            [f.n_tool_turns / max(f.n_turns, 1) for f in features_a],
            [f.n_tool_turns / max(f.n_turns, 1) for f in features_b],
        ),
        "tool_calls_per_turn": cohen_d(
            [f.tool_call_count / max(f.n_assistant_turns, 1) for f in features_a],
            [f.tool_call_count / max(f.n_assistant_turns, 1) for f in features_b],
        ),
        "avg_turn_length": cohen_d([f.avg_turn_length for f in features_a], [f.avg_turn_length for f in features_b]),
        "has_reasoning": cohen_d(
            [1.0 if f.has_reasoning else 0.0 for f in features_a],
            [1.0 if f.has_reasoning else 0.0 for f in features_b],
        ),
        "has_self_correction": cohen_d(
            [1.0 if f.has_self_correction else 0.0 for f in features_a],
            [1.0 if f.has_self_correction else 0.0 for f in features_b],
        ),
    }
