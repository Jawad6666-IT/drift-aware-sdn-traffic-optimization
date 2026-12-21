"""CESNET source validation and explicit minute-grid observations."""
from __future__ import annotations

import csv
import hashlib
import io
import math
from datetime import datetime
from pathlib import Path
from zipfile import ZipFile

import pandas as pd

FORMAT = "%Y-%m-%d %H:%M:%S"
ARCHIVE_SHA256 = "174120ed501061912c79007bfeba0f57ea3329cc0608ad854cf27ba8cc65170c"
SPLIT_SHA256 = "fb228a783b2ca84b3401932a1927d160fc78980c50c869c784e5be252cb8c93b"
MEMBER = "CESNET-AGG23.csv"
PARTITIONS = ("train", "tune", "calibration", "test")
LIMITS = ("2023-02-25 00:00:00", "2023-04-06 11:49:00", "2023-04-16 14:47:00",
          "2023-04-26 17:44:00", "2023-05-03 11:43:00")
EXPECTED = (58309, 14578, 14577, 9719)
OBSERVED = (58008, 14578, 14577, 9719)


def sha256(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def parse_label(text: str) -> datetime:
    """Strict canonical, timezone-naive minute labels; no silent timezone assignment."""
    stamp = datetime.strptime(text, FORMAT)
    if stamp.strftime(FORMAT) != text or stamp.second:
        raise ValueError(f"Non-canonical minute label: {text}")
    return stamp


def validate_frozen_split(cfg: dict) -> None:
    keys = {"dataset": "CESNET-AGG23", "doi": "10.5281/zenodo.8053021",
            "archive_sha256": ARCHIVE_SHA256, "sampling_seconds": 60,
            "forecast_horizon_seconds": 60, "target_column": "bytes",
            "target_unit": "bytes", "split_method": "chronological_expected_minute_grid",
            "split_percentages": [60, 15, 15, 10],
            "timestamp_timezone": "not established",
            "timestamp_window_label": "start/end convention unconfirmed",
            "eda_allowed_partitions": ["train"]}
    for k, v in keys.items():
        if cfg.get(k) != v:
            raise ValueError(f"Changed split metadata: {k}")
    if set(cfg["partitions"]) != set(PARTITIONS):
        raise ValueError("Unexpected partitions")
    for i, name in enumerate(PARTITIONS):
        if cfg["partitions"][name] != {
            "start_inclusive": LIMITS[i], "end_exclusive": LIMITS[i+1],
            "expected_minutes": EXPECTED[i], "observed_rows": OBSERVED[i],
            "missing_minutes": EXPECTED[i]-OBSERVED[i],
        }:
            raise ValueError(f"Changed frozen partition: {name}")


def validate_series(raw, start: str, end: str) -> pd.DataFrame:
    """Audit input order before reindexing; flag absent and invalid targets.

    Unresolved duplicate/order/timestamp errors fail closed instead of selecting
    an arbitrary duplicate. Raw is an iterable of (source label, bytes text).
    """
    left, right = parse_label(start), parse_label(end)
    if left >= right:
        raise ValueError("Empty/reversed grid")
    labels, values, reasons = [], [], []
    previous = None
    for label, value in raw:
        stamp = parse_label(label)
        if not left <= stamp < right:
            raise ValueError("Timestamp outside frozen coverage")
        if previous is not None and stamp <= previous:
            raise ValueError("Duplicate or non-increasing source timestamp")
        previous = stamp
        try:
            x = float(value)
            valid = math.isfinite(x) and x >= 0
        except (TypeError, ValueError, OverflowError):
            x, valid = float("nan"), False
        labels.append(stamp)
        values.append(x if valid else float("nan"))
        reasons.append("observed" if valid else "invalid_target")
    grid = pd.date_range(left, right, freq="min", inclusive="left", name="source_time")
    result = pd.DataFrame({"bytes": values, "observation_status": reasons},
                          index=pd.DatetimeIndex(labels, name="source_time")).reindex(grid)
    result["observation_status"] = result["observation_status"].fillna("missing_minute")
    return result


def read_archive(path: Path, start: str, end: str, *, expected_columns: int = 62) -> pd.DataFrame:
    """Read single verified CSV member, interpreting only time and bytes."""
    with ZipFile(path) as z:
        if z.namelist().count(MEMBER) != 1:
            raise ValueError("Missing or ambiguous CSV member")
        with z.open(MEMBER) as stream, io.TextIOWrapper(stream, encoding="utf-8", newline="") as f:
            reader = csv.reader(f)
            header = next(reader)
            if (len(header) != expected_columns or len(set(header)) != len(header)
                    or not {"time", "bytes"} <= set(header)):
                raise ValueError("Unexpected source header")
            ti, bi = header.index("time"), header.index("bytes")

            def project():
                for row in reader:
                    if len(row) != len(header):
                        raise ValueError("Invalid CSV row width")
                    yield row[ti], row[bi]

            return validate_series(project(), start, end)
