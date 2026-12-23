"""Persistent store for the current week's CRRA target allocation."""

import json
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from config import TICKERS

SEOUL = ZoneInfo("Asia/Seoul")


def current_week_key(now: datetime | None = None) -> str:
    now = now or datetime.now(SEOUL)
    if now.tzinfo is None:
        now = now.replace(tzinfo=SEOUL)
    iso = now.astimezone(SEOUL).isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _validate(weights: dict) -> dict[str, float]:
    if set(weights) != set(TICKERS):
        raise RuntimeError("Stored weekly weights do not match the configured ticker universe")
    normalized = {symbol: float(weights[symbol]) for symbol in TICKERS}
    if any(value < 0 or not value < float("inf") for value in normalized.values()):
        raise RuntimeError("Stored weekly weights contain an invalid value")
    if abs(sum(normalized.values()) - 1.0) > 1e-6:
        raise RuntimeError("Stored weekly weights do not sum to 100%")
    return normalized


class WeeklyWeightStore:
    def __init__(self):
        self.path = Path(os.getenv("TOSS_WEEKLY_WEIGHTS_FILE", "weekly_weights.json"))
        if not self.path.is_absolute():
            self.path = Path(__file__).resolve().parent / self.path

    def load(self) -> tuple[str, dict[str, float]] | None:
        if not self.path.exists():
            return None
        try:
            item = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Cannot read weekly weights from {self.path}") from exc
        if not item:
            return None
        week_key = item.get("week_key")
        weights = item.get("weights")
        if not isinstance(week_key, str) or not isinstance(weights, dict):
            raise RuntimeError("Weekly weight state has an invalid format")
        return week_key, _validate(weights)

    def load_risk_scale(self) -> float | None:
        """Load M8's prior exposure state, allowing older weight files."""
        if not self.path.exists():
            return None
        try:
            item = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Cannot read weekly weights from {self.path}") from exc
        value = item.get("risk_scale") if isinstance(item, dict) else None
        if value is None:
            return None
        value = float(value)
        if not 0 <= value <= 1 or value != value:
            raise RuntimeError("Stored M8 risk scale must be between 0 and 1")
        return value

    def load_m8_weights(self, week_key: str) -> dict[str, float] | None:
        """Return the already-calculated M8 target for this ISO week."""
        if not self.path.exists():
            return None
        try:
            item = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Cannot read weekly weights from {self.path}") from exc
        if not isinstance(item, dict) or item.get("week_key") != week_key:
            return None
        weights = item.get("m8_weights")
        return _validate(weights) if isinstance(weights, dict) else None

    def is_current_model(self, week_key: str) -> bool:
        """Distinguish raw M8-era weekly targets from legacy M7 targets."""
        if not self.path.exists():
            return False
        try:
            item = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Cannot read weekly weights from {self.path}") from exc
        return (
            isinstance(item, dict)
            and item.get("week_key") == week_key
            and item.get("model_version") == 2
        )

    def save(
        self, week_key: str, weights: dict[str, float], risk_scale: float | None = None,
        m8_weights: dict[str, float] | None = None,
    ) -> None:
        weights = _validate(weights)
        item = {"week_key": week_key, "model_version": 2, "weights": weights}
        if risk_scale is not None:
            if not 0 <= risk_scale <= 1:
                raise ValueError("risk_scale must be between 0 and 1")
            item["risk_scale"] = float(risk_scale)
        if m8_weights is not None:
            item["m8_weights"] = _validate(m8_weights)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary_path.write_text(json.dumps(item, indent=2), encoding="utf-8")
        os.replace(temporary_path, self.path)
