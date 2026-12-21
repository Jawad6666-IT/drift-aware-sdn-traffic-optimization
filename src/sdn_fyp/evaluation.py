"""Aligned development evaluation. All methods score a common finite set."""
from __future__ import annotations
import numpy as np
import pandas as pd


def metrics(y, predictions: dict[str, np.ndarray]) -> list[dict]:
    y = np.asarray(y, dtype=float)
    if y.ndim != 1 or not len(y) or not np.isfinite(y).all() or (y<0).any():
        raise ValueError("Invalid expected target vector")
    valid = {}
    for name, p in predictions.items():
        p = np.asarray(p, dtype=float)
        if p.shape != y.shape:
            raise ValueError("Wrong prediction count/shape")
        valid[name] = np.isfinite(p) & (p >= 0)
    if not valid:
        raise ValueError("No methods")
    common = np.logical_and.reduce(list(valid.values()))
    n = int(common.sum())
    output = []
    for name, p in predictions.items():
        residual = y[common] - np.asarray(p, dtype=float)[common]
        output.append({"model": name, "eligible":len(y), "scored":n,
                       "missing_predictions":int((~valid[name]).sum()),
                       "common_excluded":len(y)-n,
                       "mae_bytes": float(np.mean(np.abs(residual))) if n else None,
                       "rmse_bytes":float(np.sqrt(np.mean(residual**2))) if n else None})
    return output


def choose_complete(candidates: list[dict]) -> dict:
    """Only complete forecasts compete; deterministic predeclared tie-break."""
    complete = [c for c in candidates if c["missing_predictions"] == 0
                and c["eligible"] == c["scored"] and c["mae_bytes"] is not None
                and np.isfinite(c["mae_bytes"]) and np.isfinite(c["rmse_bytes"])]
    if not complete:
        raise ValueError("No complete valid candidate")
    return min(complete,key=lambda c:(c["mae_bytes"],c["rmse_bytes"],c["order"]))


def forecast_table(frame: pd.DataFrame, predictions: dict, version: str) -> pd.DataFrame:
    """Long-form forecasts with exact target IDs and target timing."""
    cols = ["dataset_id","run_id","split","target_id","issue_time","target_start",
            "target_end","latest_feature_time","target_value"]
    result = []
    for name, values in predictions.items():
        values = np.asarray(values,dtype=float)
        if values.shape != (len(frame),):
            raise ValueError("Wrong forecast length")
        a = frame[cols].copy()
        a["model"] = name
        a["model_version"] = version
        a["target_unit"] = "bytes"
        a["prediction"] = values
        valid = np.isfinite(values) & (values >= 0)
        a.loc[~valid, "prediction"] = np.nan
        a["status"] = np.where(valid,"valid","invalid_prediction")
        a["residual"] = a["target_value"] - a["prediction"]
        result.append(a)
    return pd.concat(result,ignore_index=True)
