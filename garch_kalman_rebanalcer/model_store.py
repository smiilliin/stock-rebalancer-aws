from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import json
from pathlib import Path

import numpy as np

from garch_student_t import GarchStudentT
from kalman import LogVarianceKalman
from models import GarchTParameters, KalmanParameters
from trainer import TrainedTickerModel


_FORMAT_VERSION = 1


def save_trained_models(models, path, metadata=None):
    """Persist model parameters and inference state as portable JSON."""
    records = {}
    for ticker, model in models.items():
        if (
            model.garch.params is None
            or model.garch.last_return is None
            or model.garch.last_variance is None
        ):
            raise ValueError(f"{ticker}: GARCH model is not fully initialized.")

        variances = model.garch.conditional_variances
        records[ticker] = {
            "interval_fractions": list(model.interval_fractions),
            "garch": {
                "parameters": asdict(model.garch.params),
                "last_return": model.garch.last_return,
                "last_variance": model.garch.last_variance,
                "conditional_variances": (
                    variances.tolist() if variances is not None else None
                ),
            },
            "kalman": {
                "parameters": asdict(model.kalman.params),
                "state": model.kalman.x,
                "state_variance": model.kalman.p,
            },
        }

    document = {
        "format_version": _FORMAT_VERSION,
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "metadata": metadata or {},
        "models": records,
    }

    output_path = Path(path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = output_path.with_suffix(output_path.suffix + ".tmp")
    with temporary_path.open("w", encoding="utf-8") as output:
        json.dump(document, output, indent=2, allow_nan=False)
        output.write("\n")
    temporary_path.replace(output_path)
    return output_path


def load_trained_models(path):
    """Restore inference-ready ticker models from a JSON model artifact."""
    with Path(path).open("r", encoding="utf-8") as source:
        document = json.load(source)
    if document.get("format_version") != _FORMAT_VERSION:
        raise ValueError("Unsupported trained-model artifact format version.")

    records = document.get("models")
    if not isinstance(records, dict):
        raise ValueError("The model artifact contains no ticker models.")
    if not records:
        metadata = document.get("metadata")
        if (
            not isinstance(metadata, dict)
            or metadata.get("pretraining_skipped") is not True
        ):
            raise ValueError("The model artifact contains no ticker models.")
        return {}

    models = {}
    for ticker, record in records.items():
        garch_record = record["garch"]
        garch = GarchStudentT()
        garch.params = GarchTParameters(**garch_record["parameters"])
        garch.last_return = float(garch_record["last_return"])
        garch.last_variance = float(garch_record["last_variance"])
        if not np.isfinite(garch.last_return) or (
            not np.isfinite(garch.last_variance) or garch.last_variance <= 0
        ):
            raise ValueError(f"{ticker}: invalid persisted GARCH state.")
        conditional_variances = garch_record["conditional_variances"]
        garch.conditional_variances = (
            np.asarray(conditional_variances, dtype=float)
            if conditional_variances is not None
            else None
        )
        if (
            garch.conditional_variances is not None
            and not np.all(np.isfinite(garch.conditional_variances))
        ):
            raise ValueError(f"{ticker}: invalid persisted GARCH variance path.")

        kalman_record = record["kalman"]
        kalman = LogVarianceKalman(
            KalmanParameters(**kalman_record["parameters"])
        )
        kalman.x = float(kalman_record["state"])
        kalman.p = float(kalman_record["state_variance"])
        if not np.isfinite(kalman.x) or not np.isfinite(kalman.p) or kalman.p <= 0:
            raise ValueError(f"{ticker}: invalid persisted Kalman state.")

        fractions = tuple(float(value) for value in record["interval_fractions"])
        if (
            len(fractions) != 4
            or any(not np.isfinite(value) or value <= 0 for value in fractions)
            or not np.isclose(sum(fractions), 1.0, atol=1e-6)
        ):
            raise ValueError(f"{ticker}: invalid persisted interval fractions.")

        models[ticker] = TrainedTickerModel(
            garch=garch,
            kalman=kalman,
            interval_fractions=fractions,
            ticker=ticker,
        )
    return models
