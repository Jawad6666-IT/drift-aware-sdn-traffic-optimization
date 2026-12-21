"""Causal point forecasting on the shared feature specification."""
from __future__ import annotations
import json
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
import sklearn
from sklearn.ensemble import RandomForestRegressor
from .data import sha256
from .features import FEATURES

MODELS = ("persistence", "moving_average", "random_forest")
VERSION = "cesnet_point_v1"


def validate_settings(settings: dict) -> None:
    expected = {
        "schema_version": 1, "dataset_id": "cesnet_agg23_v1",
        "training_split": "train", "selection_split": "tune",
        "selection_metric": "mae_bytes", "tie_break": "rmse_bytes_then_candidate_order",
        "ma_windows": [3, 6], "rf_seed": 42, "rf_n_jobs": 2,
        "rf_candidates": [
            {"n_estimators":80,"max_depth":12,"min_samples_leaf":4,"max_features":1.0},
            {"n_estimators":80,"max_depth":18,"min_samples_leaf":4,"max_features":1.0},
            {"n_estimators":80,"max_depth":18,"min_samples_leaf":4,"max_features":"sqrt"}],
        "refit_after_selection": False,
    }
    if settings != expected:
        raise ValueError("Unexpected frozen model-development settings")


def matrix(frame: pd.DataFrame) -> np.ndarray:
    """Explicit feature allowlist: no target, split or timestamp is a predictor."""
    x = frame[list(FEATURES)].to_numpy(dtype=np.float64)
    if x.shape[0] == 0 or not np.isfinite(x).all() or (x < 0).any():
        raise ValueError("Empty or invalid feature matrix")
    return x


def fit_rf(frame: pd.DataFrame, candidate: dict, seed: int, jobs: int):
    if not frame["split"].eq("train").all():
        raise ValueError("RF fitting accepts training only")
    x = matrix(frame)
    y = frame["target_value"].to_numpy(dtype=np.float64)
    if not np.isfinite(y).all() or (y < 0).any():
        raise ValueError("Invalid training target")
    model = RandomForestRegressor(**candidate, random_state=seed, n_jobs=jobs)
    return model.fit(x, y)


def predict(frame: pd.DataFrame, model_name: str, *, window: int = 3, rf=None) -> np.ndarray:
    x = matrix(frame)
    if model_name == "persistence":
        values = x[:, 0]
    elif model_name == "moving_average":
        if window not in (3, 6):
            raise ValueError("Moving average requires declared window 3 or 6")
        values = x[:, :window].mean(axis=1)
    elif model_name == "random_forest":
        if rf is None or getattr(rf, "n_features_in_", None) != len(FEATURES):
            raise ValueError("Missing or incompatible trained RF")
        values = rf.predict(x)
    else:
        raise ValueError("Unknown model")
    values = np.asarray(values, dtype=np.float64)
    if values.shape != (len(frame),):
        raise ValueError("Wrong prediction count/shape")
    # Nonfinite or negative predictions are invalid, never clipped or imputed.
    return np.where(np.isfinite(values) & (values >= 0), values, np.nan)


def load_frozen(artifact_dir: Path):
    """Load only the trusted local model produced by our training pipeline.

    joblib deserialization is not safe for untrusted artifacts. A checksum
    detects accidental changes; it does not establish trust in an attacker-
    supplied manifest. Reuse the recorded scikit-learn version.
    """
    manifest = json.loads((artifact_dir/"model_manifest.json").read_text())
    if (manifest["schema_version"] != 1 or manifest["model_version"] != VERSION or manifest["dataset_id"] != "cesnet_agg23_v1"
            or manifest["feature_columns"] != list(FEATURES)
            or manifest["sampling_seconds"] != 60 or manifest["forecast_horizon_seconds"] != 60
            or manifest["target_unit"] != "bytes" or manifest["holdout_accessed"] is not False
            or manifest["software_versions"]["scikit_learn"] != sklearn.__version__):
        raise ValueError("Incompatible model manifest")
    for name in ("random_forest.joblib", "baseline_config.json"):
        if sha256(artifact_dir/name) != manifest["artifacts"][name]:
            raise ValueError("Artifact checksum mismatch")
    baseline = json.loads((artifact_dir/"baseline_config.json").read_text())
    if baseline != {"persistence": "lag_0", "moving_average_window": manifest["selected_ma_window"]}:
        raise ValueError("Baseline settings mismatch")
    if baseline["moving_average_window"] not in (3,6):
        raise ValueError("Invalid baseline window")
    rf = joblib.load(artifact_dir/"random_forest.joblib")
    if not isinstance(rf, RandomForestRegressor):
        raise ValueError("Unexpected estimator")
    if rf.n_features_in_ != len(FEATURES):
        raise ValueError("Unexpected RF feature count")
    chosen = {**manifest["selected_rf"], "random_state": manifest["rf_seed"], "n_jobs": manifest["rf_n_jobs"]}
    if any(rf.get_params().get(k) != v for k,v in chosen.items()):
        raise ValueError("Model parameters disagree with manifest")
    return manifest, baseline["moving_average_window"], rf
