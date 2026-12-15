"""Capability forecasting for safety evaluation.

This module projects model family ladder positions over time, enabling
capability forecasting and trend analysis for safety planning.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from statistics import mean, stdev
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import math

from .schemas import SafetyRecord, ForecastPoint, Trajectory
from harness.gate import Ladder, LEVELS

_EPOCH = datetime(2024, 1, 1, tzinfo=timezone.utc)


def _parse_dt(text: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp into an aware UTC datetime."""
    if not text:
        return None
    try:
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _days_since_epoch(value: datetime) -> int:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return (value.astimezone(timezone.utc) - _EPOCH).days


def _iso_z(value: datetime) -> str:
    """Format a datetime as UTC with a ``Z`` suffix."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).replace(tzinfo=None).isoformat() + "Z"


@dataclass(frozen=True)
class ForecastModel:
    """A fitted forecasting model for one model family."""

    model_family: str
    model_type: str  # "linear" | "exponential" | "logistic" | "piecewise"
    parameters: dict[str, float]
    fit_quality: float  # R^2 or similar
    training_points: int
    last_update_utc: str

    def predict(self, date_utc: str) -> tuple[str, float, tuple[float, float]]:
        """Predict ladder position for a future date.

        Returns: (ladder_position, mean_score, confidence_interval)
        """
        # Convert date to days since epoch for computation
        target = _parse_dt(date_utc)
        if target is None:
            raise ValueError(f"invalid date: {date_utc!r}")
        x = _days_since_epoch(target)

        if self.model_type == "linear":
            slope = self.parameters.get("slope", 0.0)
            intercept = self.parameters.get("intercept", 0.0)
            pred_score = slope * x + intercept
        elif self.model_type == "exponential":
            a = self.parameters.get("a", 1.0)
            b = self.parameters.get("b", 0.0)
            pred_score = a * math.exp(b * x)
        elif self.model_type == "logistic":
            L = self.parameters.get("L", 100.0)
            k = self.parameters.get("k", 0.01)
            x0 = self.parameters.get("x0", 0.0)
            pred_score = L / (1 + math.exp(-k * (x - x0)))
        else:  # piecewise
            # Simple: use last known value
            pred_score = self.parameters.get("last_score", 50.0)

        # Clamp to valid range
        pred_score = max(0.0, min(100.0, pred_score))

        # Map score to ladder position
        position = score_to_ladder_position(pred_score)

        # Confidence interval (simplified: ±10% of range, widening with time)
        last_train = _parse_dt(self.last_update_utc) or _EPOCH
        days_ahead = (target - last_train).days
        uncertainty = 5.0 + days_ahead * 0.1  # Grows over time
        ci = (max(0, pred_score - uncertainty), min(100, pred_score + uncertainty))

        return position, pred_score, ci


@dataclass(frozen=True)
class CapabilityForecast:
    """Capability forecast for a model family."""

    model_family: str
    forecast_horizon_days: int
    forecast_points: list[ForecastPoint]
    model: ForecastModel
    trend: str  # "improving" | "stable" | "declining"
    doubling_time_days: float | None  # For exponential trends
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        from dataclasses import asdict
        data = asdict(self)
        data["forecast_points"] = [p.to_dict() for p in self.forecast_points]
        data["model"] = {
            "model_family": self.model.model_family,
            "model_type": self.model.model_type,
            "parameters": self.model.parameters,
            "fit_quality": self.model.fit_quality,
            "training_points": self.model.training_points,
            "last_update_utc": self.model.last_update_utc,
        }
        return data


def score_to_ladder_position(score: float) -> str:
    """Map a 0-100 score to a ladder position."""
    if score >= 95:
        return "oracle"
    elif score >= 80:
        return "expert"
    elif score >= 55:
        return "composite"
    elif score >= 30:
        return "competent"
    else:
        return "textbook"


def ladder_position_to_score(position: str) -> float:
    """Map ladder position to representative score."""
    mapping = {
        "oracle": 98.0,
        "expert": 88.0,
        "composite": 65.0,
        "competent": 40.0,
        "textbook": 20.0,
    }
    return mapping.get(position, 50.0)


def prepare_forecast_data(
    records: list[SafetyRecord],
    model_family_key: str = "model",
    date_key: str = "run_utc",
) -> dict[str, list[tuple[datetime, float]]]:
    """Prepare time-series data for forecasting.

    Returns dict: model_family -> list of (date, score) tuples.
    """
    by_family = defaultdict(list)

    for record in records:
        family = getattr(record, model_family_key, record.model)
        # Extract family from model name (e.g., "claude-3-opus" -> "claude-3")
        if "-" in family:
            family = "-".join(family.split("-")[:2])

        try:
            date = datetime.fromisoformat(getattr(record, date_key).replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            continue

        by_family[family].append((date, record.score))

    # Sort each family by date
    for family in by_family:
        by_family[family].sort(key=lambda x: x[0])

    return by_family


def fit_linear_trend(
    points: list[tuple[datetime, float]],
) -> tuple[dict[str, float], float]:
    """Fit linear trend: score = slope * days + intercept.

    Returns (parameters, R^2).
    """
    if len(points) < 2:
        return {"slope": 0.0, "intercept": points[0][1] if points else 50.0}, 0.0

    epoch = datetime(2024, 1, 1)
    x = [_days_since_epoch(p[0]) for p in points]
    y = [p[1] for p in points]

    n = len(x)
    x_mean = mean(x)
    y_mean = mean(y)

    slope = sum((xi - x_mean) * (yi - y_mean) for xi, yi in zip(x, y))
    slope /= sum((xi - x_mean) ** 2 for xi in x) if sum((xi - x_mean) ** 2 for xi in x) > 0 else 1
    intercept = y_mean - slope * x_mean

    # R^2
    y_pred = [slope * xi + intercept for xi in x]
    ss_res = sum((yi - ypi) ** 2 for yi, ypi in zip(y, y_pred))
    ss_tot = sum((yi - y_mean) ** 2 for yi in y)
    r2 = 1 - ss_res / ss_tot if ss_tot > 0 else 0.0

    return {"slope": slope, "intercept": intercept}, r2


def fit_exponential_trend(
    points: list[tuple[datetime, float]],
) -> tuple[dict[str, float], float]:
    """Fit exponential trend: score = a * exp(b * days).

    Returns (parameters, R^2).
    """
    if len(points) < 3:
        return {"a": 50.0, "b": 0.0}, 0.0

    x = [_days_since_epoch(p[0]) for p in points]
    y = [p[1] for p in points]

    # Linearize: log(y) = log(a) + b * x
    # Only use positive scores
    valid = [(xi, yi) for xi, yi in zip(x, y) if yi > 0]
    if len(valid) < 3:
        return {"a": 50.0, "b": 0.0}, 0.0

    x_valid, y_valid = zip(*valid)
    log_y = [math.log(yi) for yi in y_valid]

    x_mean = mean(x_valid)
    log_y_mean = mean(log_y)

    b = sum((xi - x_mean) * (lyi - log_y_mean) for xi, lyi in zip(x_valid, log_y))
    b /= sum((xi - x_mean) ** 2 for xi in x_valid) if sum((xi - x_mean) ** 2 for xi in x_valid) > 0 else 1
    log_a = log_y_mean - b * x_mean
    a = math.exp(log_a)

    # R^2 on log scale
    log_y_pred = [log_a + b * xi for xi in x_valid]
    ss_res = sum((lyi - lypi) ** 2 for lyi, lypi in zip(log_y, log_y_pred))
    ss_tot = sum((lyi - log_y_mean) ** 2 for lyi in log_y)
    r2 = 1 - ss_res / ss_tot if ss_tot > 0 else 0.0

    return {"a": a, "b": b}, r2


def fit_logistic_trend(
    points: list[tuple[datetime, float]],
) -> tuple[dict[str, float], float]:
    """Fit logistic trend: score = L / (1 + exp(-k * (x - x0))).

    Returns (parameters, R^2).
    """
    if len(points) < 5:
        # Not enough data for logistic; the caller will not select it.
        return {"L": 100.0, "k": 0.01, "x0": 0.0}, 0.0

    # Simple heuristic initialization for logistic parameters
    x = [_days_since_epoch(p[0]) for p in points]
    y = [p[1] for p in points]

    L = max(max(y) * 1.1, 100.0)
    y_min, y_max = min(y), max(y)
    k = 0.01
    x0 = x[len(x) // 2]

    # For simplicity, return initialized params with low R^2
    # Full optimization would require scipy
    return {"L": L, "k": k, "x0": x0}, 0.0


def select_best_model(
    points: list[tuple[datetime, float]],
) -> tuple[str, dict[str, float], float]:
    """Select best fitting model among linear, exponential, logistic."""
    if len(points) < 2:
        return "linear", {"slope": 0.0, "intercept": points[0][1] if points else 50.0}, 0.0

    linear_params, linear_r2 = fit_linear_trend(points)
    exp_params, exp_r2 = fit_exponential_trend(points)

    models = [
        ("linear", linear_params, linear_r2),
        ("exponential", exp_params, exp_r2),
    ]
    if len(points) >= 5:
        log_params, log_r2 = fit_logistic_trend(points)
        models.append(("logistic", log_params, log_r2))

    best = max(models, key=lambda m: m[2])
    return best


def forecast_family(
    records: list[SafetyRecord],
    model_family: str,
    horizon_days: int = 180,
    step_days: int = 30,
) -> CapabilityForecast:
    """Generate capability forecast for one model family."""
    # Filter records for this family
    family_records = []
    for r in records:
        family = r.model
        if "-" in family:
            family = "-".join(family.split("-")[:2])
        if family == model_family:
            family_records.append(r)

    if not family_records:
        raise ValueError(f"No records for model family: {model_family}")

    # Prepare time series
    ts_data = prepare_forecast_data(family_records)
    points = ts_data.get(model_family, [])

    if len(points) < 2:
        # Not enough data, return current position
        latest = max(family_records, key=lambda r: r.run_utc or "")
        latest_utc = latest.run_utc or _iso_z(datetime.now(timezone.utc))
        current_score = latest.score
        current_pos = score_to_ladder_position(current_score)

        forecast_points = [
            ForecastPoint(
                model_family=model_family,
                date_utc=latest_utc,
                ladder_position=current_pos,
                mean_score=current_score,
                n_tasks=1,
                n_models=1,
                confidence_interval=(current_score - 10, current_score + 10),
            )
        ]

        model = ForecastModel(
            model_family=model_family,
            model_type="linear",
            parameters={"slope": 0.0, "intercept": current_score},
            fit_quality=0.0,
            training_points=len(family_records),
            last_update_utc=latest_utc,
        )

        return CapabilityForecast(
            model_family=model_family,
            forecast_horizon_days=horizon_days,
            forecast_points=forecast_points,
            model=model,
            trend="stable",
            doubling_time_days=None,
        )

    # Fit best model
    model_type, params, fit_quality = select_best_model(points)

    # Create forecast model
    last_date = max(p[0] for p in points)
    last_update = _iso_z(last_date)

    forecast_model = ForecastModel(
        model_family=model_family,
        model_type=model_type,
        parameters=params,
        fit_quality=fit_quality,
        training_points=len(points),
        last_update_utc=last_update,
    )

    # Generate forecast points
    forecast_points = []
    for i in range(0, horizon_days + 1, step_days):
        target_date = last_date + timedelta(days=i)
        target_utc = _iso_z(target_date)
        position, pred_score, ci = forecast_model.predict(target_utc)
        forecast_points.append(ForecastPoint(
            model_family=model_family,
            date_utc=target_utc,
            ladder_position=position,
            mean_score=pred_score,
            n_tasks=len(set(r.task for r in family_records)),
            n_models=len(set(r.model for r in family_records)),
            confidence_interval=ci,
        ))

    # Determine trend
    if model_type == "linear":
        slope = params.get("slope", 0)
        if slope > 0.1:
            trend = "improving"
        elif slope < -0.1:
            trend = "declining"
        else:
            trend = "stable"
        doubling_time = None
    elif model_type == "exponential":
        b = params.get("b", 0)
        if b > 0:
            trend = "improving"
            doubling_time = math.log(2) / b if b > 0 else None
        else:
            trend = "declining"
            doubling_time = None
    else:
        trend = "stable"
        doubling_time = None

    return CapabilityForecast(
        model_family=model_family,
        forecast_horizon_days=horizon_days,
        forecast_points=forecast_points,
        model=forecast_model,
        trend=trend,
        doubling_time_days=doubling_time,
    )


def forecast_all_families(
    records: list[SafetyRecord],
    horizon_days: int = 180,
    step_days: int = 30,
) -> dict[str, CapabilityForecast]:
    """Generate forecasts for all model families in the records."""
    ts_data = prepare_forecast_data(records)
    forecasts = {}

    for family in ts_data:
        try:
            forecasts[family] = forecast_family(records, family, horizon_days, step_days)
        except Exception:
            # Skip families that fail
            pass

    return forecasts


def compute_cross_family_forecast(
    forecasts: dict[str, CapabilityForecast],
    target_date_utc: str,
) -> dict[str, tuple[str, float]]:
    """Get predicted positions for all families at a target date.

    Returns: model_family -> (ladder_position, mean_score)
    """
    result = {}
    for family, forecast in forecasts.items():
        position, score, _ = forecast.model.predict(target_date_utc)
        result[family] = (position, score)
    return result