"""Training-only CESNET-AGG23 descriptive analysis (Prompt 07).

Run from the project root: .venv/bin/python scripts/cesnet_eda.py
No model fit, calibration or test-target analysis is performed.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from zipfile import ZipFile

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

ARCHIVE_SHA256 = "174120ed501061912c79007bfeba0f57ea3329cc0608ad854cf27ba8cc65170c"
DOI = "10.5281/zenodo.8053021"
TRAIN_START = "2023-02-25 00:00:00"
TRAIN_END = "2023-04-06 11:49:00"
TRAIN_EXPECTED = 58309
TRAIN_OBSERVED = 58008
MEMBER = "CESNET-AGG23.csv"
MINUTE = pd.Timedelta(minutes=1)
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def validate_config(config: dict) -> None:
    """Reject changed source, target, cadence, split or allowed EDA periods."""
    expected = {
        "dataset": "CESNET-AGG23", "doi": DOI,
        "archive_sha256": ARCHIVE_SHA256, "sampling_seconds": 60,
        "forecast_horizon_seconds": 60, "target_column": "bytes",
        "target_unit": "bytes", "eda_allowed_partitions": ["train"],
        "split_method": "chronological_expected_minute_grid",
        "split_percentages": [60, 15, 15, 10],
        "timestamp_timezone": "not established",
        "timestamp_window_label": "start/end convention unconfirmed",
    }
    for key, value in expected.items():
        if config.get(key) != value:
            raise ValueError(f"Unexpected configuration field: {key}")
    names = ["train", "tune", "calibration", "test"]
    limits = [TRAIN_START, TRAIN_END, "2023-04-16 14:47:00",
              "2023-04-26 17:44:00", "2023-05-03 11:43:00"]
    if set(config["partitions"]) != set(names):
        raise ValueError("Unexpected split names")
    for i, (name, expected_n, observed_n) in enumerate(zip(
        names, [58309, 14578, 14577, 9719], [58008, 14578, 14577, 9719]
    )):
        wanted = {
            "start_inclusive": limits[i], "end_exclusive": limits[i+1],
            "expected_minutes": expected_n, "observed_rows": observed_n,
            "missing_minutes": expected_n - observed_n,
        }
        if config["partitions"][name] != wanted:
            raise ValueError(f"Changed split: {name}")


def read_training(archive: Path, start: str, end: str,
                  expected: int, observed: int) -> pd.Series:
    """Read numeric targets only inside the allowed training label interval.

    The source was already structurally audited as strictly increasing.
    At the first later label, stop before interpreting its target value.
    Retain gaps in the full minute index as NaN, never impute.
    """
    left, right = datetime.strptime(start, TIME_FORMAT), datetime.strptime(end, TIME_FORMAT)
    if right <= left or left.second or right.second:
        raise ValueError("Invalid minute-label boundaries")
    times, values = [], []
    previous = None
    with ZipFile(archive) as z:
        with z.open(MEMBER) as handle, io.TextIOWrapper(handle, encoding="utf-8", newline="") as text:
            reader = csv.reader(text)
            header = next(reader)
            if len(set(header)) != len(header) or not {"time", "bytes"} <= set(header):
                raise ValueError("Invalid source header")
            ti, bi = header.index("time"), header.index("bytes")
            for row in reader:
                if len(row) != len(header):
                    raise ValueError("Invalid row width")
                stamp = datetime.strptime(row[ti], TIME_FORMAT)
                if stamp >= right:
                    break  # Do not parse or inspect the later target.
                if stamp < left or stamp.second or (previous is not None and stamp <= previous):
                    raise ValueError("Unexpected timestamp/order/duplicate")
                value = float(row[bi])
                if not math.isfinite(value) or value < 0:
                    raise ValueError("Invalid training target")
                times.append(stamp)
                values.append(value)
                previous = stamp
    index = pd.date_range(left, right, freq="min", inclusive="left", name="time")
    if len(index) != expected or len(values) != observed:
        raise ValueError("Training counts differ from frozen split")
    series = pd.Series(values, index=pd.DatetimeIndex(times), dtype="float64", name="bytes").reindex(index)
    if series.notna().sum() != observed:
        raise ValueError("Training alignment mismatch")
    return series


def runs(mask: np.ndarray) -> list[tuple[int, int]]:
    """Half-open [start, end) runs of True, separating gaps."""
    changes = np.diff(np.r_[False, mask, False].astype(np.int8))
    return list(zip(np.flatnonzero(changes == 1), np.flatnonzero(changes == -1)))


def gap_table(s: pd.Series) -> pd.DataFrame:
    return pd.DataFrame(
        [(str(s.index[a]), str(s.index[b-1]), int(b-a))
         for a, b in runs(s.isna().to_numpy())],
        columns=["first_missing", "last_missing", "missing_minutes"],
    )


def autocorrelation(s: pd.Series, lags: list[int]) -> pd.DataFrame:
    """Pearson correlation for exact lag pairs in the same contiguous valid run.

    Pool eligible pairs across segments; exclude pairs spanning missing slots.
    No significance or independence claim is made.
    """
    a = s.to_numpy(dtype=float)
    segments = [a[i:j] for i, j in runs(np.isfinite(a))]
    rows = []
    for lag in sorted(set(lags)):
        if lag < 1:
            raise ValueError("Lags must be positive")
        eligible = [seg for seg in segments if len(seg) > lag]
        count = sum(len(seg)-lag for seg in eligible)
        corr = None
        if count >= 2:
            x = np.concatenate([seg[:-lag] for seg in eligible])
            y = np.concatenate([seg[lag:] for seg in eligible])
            if x.min() != x.max() and y.min() != y.max():
                corr = float(np.corrcoef(x, y)[0, 1])
                if not math.isfinite(corr):
                    corr = None
        rows.append((lag, count, corr))
    return pd.DataFrame(rows, columns=["lag_minutes", "eligible_pairs", "pearson_r"])


def burst_table(s: pd.Series, threshold: float) -> pd.DataFrame:
    """Descriptive consecutive training minutes strictly above training P95."""
    rows = []
    for a, b in runs((s > threshold).to_numpy()):
        x = s.iloc[a:b]
        rows.append((str(x.index[0]), str(x.index[-1]), len(x), float(x.max()),
                     float(x.sum())))
    return pd.DataFrame(rows, columns=["first_label", "last_label", "minutes",
                                      "peak_bytes", "total_observed_bytes"])


def grouped_profile(s: pd.Series, keys) -> pd.DataFrame:
    g = s.groupby(keys)
    return g.agg(expected_minutes="size", observed_minutes="count", mean_bytes="mean",
                 median_bytes="median", p95_bytes=lambda x: x.quantile(0.95),
                 min_bytes="min", max_bytes="max")


def describe(s: pd.Series) -> dict:
    x = s.dropna()
    if len(x) < 2 or not np.isfinite(x).all() or (x < 0).any():
        raise ValueError("Insufficient or invalid training observations")
    q = x.quantile([0.01, 0.05, 0.25, 0.50, 0.75, 0.95, 0.99])
    mean = float(x.mean())
    std = float(x.std(ddof=1))
    skew = float(x.skew()) if len(x) >= 3 and std > 0 else None
    return {
        "expected_minutes": len(s), "observed_rows": len(x),
        "missing_minutes": int(s.isna().sum()),
        "coverage_percent": float(100 * len(x) / len(s)),
        "duplicate_timestamps": 0, "invalid_observed_targets": 0,
        "zero_minutes": int((x == 0).sum()), "minimum_bytes": float(x.min()),
        "maximum_bytes": float(x.max()), "mean_bytes": mean,
        "sample_sd_bytes": std, "coefficient_of_variation": std/mean if mean > 0 else None,
        "sample_skewness": skew,
        "quantiles_bytes": {f"p{int(k*100):02d}": float(v) for k, v in q.items()},
        "total_observed_bytes": float(x.sum()),
    }


def save_fig(fig, path: Path) -> None:
    fig.tight_layout()
    fig.savefig(path, dpi=160)
    plt.close(fig)


def make_plots(s, daily, hourly, weekday, acf, threshold, output):
    ylabel = "Aggregate GB per minute (decimal GB)"
    fig, ax = plt.subplots(figsize=(12, 4))
    ax.plot(s.index, s / 1e9, lw=.45, color="#2563eb")
    ax.axhline(threshold/1e9, ls="--", color="#b45309", label="Training P95")
    ax.set(title="Training traffic — missing minutes left blank", ylabel=ylabel,
           xlabel="Source timestamp label (timezone unconfirmed)")
    ax.legend()
    save_fig(fig, output/"01_training_timeline.png")

    fig, ax = plt.subplots(figsize=(8, 4.5))
    ax.hist(s.dropna()/1e9, bins=60, color="#2563eb", edgecolor="white")
    ax.axvline(threshold/1e9, ls="--", color="#b45309", label="Training P95")
    ax.set(title="Training traffic distribution", xlabel=ylabel, ylabel="Observed minutes")
    ax.legend()
    save_fig(fig, output/"02_distribution.png")

    fig, (ax, ax2) = plt.subplots(2, 1, figsize=(11, 6), sharex=True)
    ax.plot(daily.index, daily["mean_bytes"]/1e9, marker=".", label="Observed daily mean")
    ax.set(ylabel=ylabel, title="Daily training trend (partial days retained)")
    ax2.plot(daily.index, daily["coverage_percent"], marker=".", color="#059669")
    ax2.set(ylabel="Coverage (%)", xlabel="Source date", ylim=(0, 105))
    save_fig(fig, output/"03_daily_trend.png")

    fig, (a,b) = plt.subplots(1,2,figsize=(11,4))
    a.plot(hourly.index, hourly["mean_bytes"]/1e9, marker=".", label="Mean")
    a.plot(hourly.index, hourly["median_bytes"]/1e9, label="Median")
    a.set(xlabel="Source hour", ylabel=ylabel, title="Hourly profile")
    a.legend()
    b.bar(weekday.index, weekday["mean_bytes"]/1e9, color="#059669")
    b.set_xticks(range(7), ["Mon","Tue","Wed","Thu","Fri","Sat","Sun"])
    b.set(xlabel="Source weekday", title="Weekday profile", ylabel=ylabel)
    save_fig(fig, output/"04_time_profiles.png")

    fig, (a,b) = plt.subplots(1,2,figsize=(11,4))
    short=acf[acf["lag_minutes"]<=120]
    long=acf[acf["lag_minutes"]>120]
    a.plot(short["lag_minutes"], short["pearson_r"], color="#2563eb")
    a.set(xlabel="Lag (minutes)", ylabel="Pearson r", title="Short lags", ylim=(-1.05,1.05))
    b.bar([str(v) for v in long["lag_minutes"]], long["pearson_r"].astype(float), color="#059669")
    b.tick_params(axis="x", rotation=45)
    b.set(xlabel="Lag (minutes)", ylabel="Pearson r", title="Selected long lags", ylim=(-1.05,1.05))
    save_fig(fig, output/"05_autocorrelation.png")


def analyze(s: pd.Series, output: Path) -> dict:
    """Write training-only statistics, tables and plots to an empty directory."""
    if not output.is_dir() or any(output.iterdir()):
        raise ValueError("Analysis output directory must be empty")
    summary = describe(s)
    gap = gap_table(s)
    threshold = summary["quantiles_bytes"]["p95"]
    bursts = burst_table(s, threshold)
    daily = grouped_profile(s, s.index.normalize())
    daily["coverage_percent"] = daily.observed_minutes / daily.expected_minutes * 100
    hourly = grouped_profile(s, s.index.hour)
    weekday = grouped_profile(s, s.index.dayofweek)
    acf = autocorrelation(s, list(range(1,121)) + [180,360,720,1440,2880,10080])
    for name, table, use_index in [
        ("gaps",gap,False), ("daily",daily,True), ("hourly",hourly,True),
        ("weekday",weekday,True), ("autocorrelation",acf,False), ("bursts",bursts,False)
    ]:
        table.to_csv(output/f"{name}.csv", index=use_index, index_label="source_label" if use_index else None)
    summary.update({
        "partition": "train",
        "start_inclusive": str(s.index[0]),
        "end_exclusive": str(s.index[-1] + MINUTE),
        "timestamp_timezone": "not established",
        "timestamp_window_label": "start/end convention unconfirmed",
        "burst_rule": "consecutive observed minutes strictly above training P95; descriptive only",
        "burst_threshold_bytes": threshold,
        "burst_events": len(bursts),
        "burst_minutes": int(bursts.minutes.sum()),
        "longest_burst_minutes": int(bursts.minutes.max()) if len(bursts) else 0,
        "gap_count": len(gap),
        "autocorrelation_rule": "Pearson correlation on exact lag pairs in the same contiguous observed segment",
        "selected_autocorrelation": [
            {"lag_minutes": int(row.lag_minutes), "eligible_pairs": int(row.eligible_pairs),
             "pearson_r": float(row.pearson_r) if pd.notna(row.pearson_r) else None}
            for row in acf.itertuples() if row.lag_minutes in (1,5,15,30,60,120,1440,10080)
        ],
        "caveats": [
            "EDA is descriptive and training-only; P95 is not a deployed drift threshold.",
            "Missing minutes remain missing, no interpolation or zero fill.",
            "Daily means use observed minutes, including partial boundary days.",
            "Source hour/weekday labels are not confirmed local time.",
            "All statistics use bytes; plot GB means decimal bytes divided by 1e9."
        ]
    })
    make_plots(s,daily,hourly,weekday,acf,threshold,output)
    return summary


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    config_path = root/"configs/cesnet_split.json"
    archive = root/"data/raw/cesnet/CESNET-AGG23.zip"
    output = root/"reports/offline/cesnet_eda"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    validate_config(config)
    if sha256(archive) != ARCHIVE_SHA256:
        raise ValueError("Archive checksum differs")
    if output.exists():
        raise FileExistsError(f"Output already exists; preserve prior results: {output}")
    s = read_training(archive,TRAIN_START,TRAIN_END,TRAIN_EXPECTED,TRAIN_OBSERVED)
    if sorted(gap_table(s).missing_minutes.tolist()) != [13,288]:
        raise ValueError("Unexpected training gaps")
    output.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".cesnet_eda_",dir=output.parent))
    try:
        summary = analyze(s,stage)
        summary.update({"dataset":"CESNET-AGG23","doi":DOI,"archive_sha256":ARCHIVE_SHA256,
                        "split_config_sha256":sha256(config_path),
                        "analysis_script_sha256":sha256(Path(__file__))})
        (stage/"summary.json").write_text(json.dumps(summary,indent=2,allow_nan=False)+"\n",encoding="utf-8")
        if output.exists():
            raise FileExistsError(output)
        stage.rename(output)
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    print(json.dumps(summary,indent=2,allow_nan=False))
    print("Output directory:",output)
    print("CESNET_TRAIN_EDA_OK")


if __name__ == "__main__":
    main()
