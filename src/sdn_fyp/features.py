"""Causal feature construction; one-minute-ahead source-label forecasting."""
from __future__ import annotations

import numpy as np
import pandas as pd

LAGS = tuple(range(6))
WINDOWS = (3, 6)
FEATURES = tuple(f"lag_{i}" for i in LAGS) + tuple(f"mean_{i}" for i in WINDOWS)
MINUTE = pd.Timedelta(minutes=1)
DATASET = "cesnet_agg23_v1"


def validate_spec(spec: dict) -> None:
    expected = {
        "dataset": "CESNET-AGG23", "schema_version": 1, "sampling_seconds": 60,
        "forecast_horizon_seconds": 60, "target_column": "bytes", "target_unit": "bytes",
        "lags": list(LAGS), "rolling_mean_windows": list(WINDOWS),
        "sampling_timestamp": "source_label; logical end proxy only",
        "timezone": "not established",
        "history_policy": "within_partition_contiguous_observed",
        "missing_policy": "exclude_no_imputation",
        "split_config_sha256": "fb228a783b2ca84b3401932a1927d160fc78980c50c869c784e5be252cb8c93b"
    }
    if spec != expected:
        raise ValueError("Feature specification differs from frozen v1")


def build_rows(grid: pd.DataFrame, split: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Return eligible feature rows and a value-free audit of every target slot.

    Each partition is processed independently: six observations through issue t
    predict the label t+1 minute. Nominal (t,t+1] notation is a computational
    proxy only; the source's physical timestamp convention is not established.
    """
    idx = grid.index
    if (not isinstance(idx, pd.DatetimeIndex) or idx.tz is not None or
            idx.hasnans or not idx.is_unique or not idx.is_monotonic_increasing or
            len(idx) == 0 or not idx.equals(pd.date_range(idx[0], periods=len(idx),
                                                          freq="min", name=idx.name)) or
            (idx != idx.floor("min")).any()):
        raise ValueError("Expected consecutive timezone-naive minute grid")
    x = grid["bytes"].astype(float)
    status = grid["observation_status"]
    valid = status.eq("observed")
    if not (valid == (np.isfinite(x) & (x >= 0))).all():
        raise ValueError("Observation status/value disagreement")
    if not status.isin(["observed", "missing_minute", "invalid_target"]).all():
        raise ValueError("Unexpected observation status")

    # Index is target label. At target j, lag_0 is observation j-1.
    history = valid.shift(1, fill_value=False).rolling(6, min_periods=6).sum().eq(6)
    boundary = np.arange(len(idx)) < 6
    eligible = valid & history & ~boundary
    reason = np.select(
        [~valid, boundary, ~history],
        [status.to_numpy(), "partition_warmup", "invalid_or_missing_history"],
        default="eligible",
    )
    audit = pd.DataFrame({
        "dataset_id": DATASET, "split": split, "target_label": idx,
        "target_status": status.to_numpy(), "eligible": eligible.to_numpy(),
        "exclusion_reason": reason,
    })
    rows = pd.DataFrame(index=idx)
    rows["dataset_id"] = DATASET
    rows["run_id"] = "offline_cesnet"
    rows["split"] = split
    rows["issue_time"] = idx - MINUTE
    rows["target_start"] = idx - MINUTE
    rows["target_end"] = idx
    rows["latest_feature_time"] = idx - MINUTE
    rows["target_id"] = [f"{DATASET}:{stamp:%Y-%m-%dT%H:%M:%S}" for stamp in idx]
    for lag in LAGS:
        rows[f"lag_{lag}"] = x.shift(lag+1)
    for w in WINDOWS:
        rows[f"mean_{w}"] = x.shift(1).rolling(w, min_periods=w).mean()
    rows["target_value"] = x
    rows["eligible"] = True
    rows["exclusion_reason"] = ""
    rows = rows.loc[eligible].reset_index(drop=True)
    validate_rows(rows, idx[0], idx[-1] + MINUTE)
    return rows, audit


def validate_rows(rows: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> None:
    if rows.empty:
        return
    if not rows["target_id"].is_unique or not rows["target_end"].is_monotonic_increasing:
        raise ValueError("Repeated or disordered target")
    if not (rows["target_end"]-rows["issue_time"]).eq(MINUTE).all():
        raise ValueError("Incorrect horizon")
    if not rows["target_start"].eq(rows["issue_time"]).all():
        raise ValueError("Incorrect target start")
    if not rows["latest_feature_time"].eq(rows["issue_time"]).all():
        raise ValueError("Future or mismatched feature timestamp")
    if not ((rows["issue_time"]-5*MINUTE >= start) & (rows["target_end"] < end)).all():
        raise ValueError("Partition boundary violation")
    val = rows[[*FEATURES, "target_value"]].to_numpy(float)
    if not (np.isfinite(val).all() and (val >= 0).all()):
        raise ValueError("Invalid eligible values")
    for w in WINDOWS:
        wanted = rows[[f"lag_{i}" for i in range(w)]].mean(axis=1)
        if not np.allclose(rows[f"mean_{w}"], wanted, rtol=1e-12, atol=1e-12):
            raise ValueError("Inconsistent rolling mean")
