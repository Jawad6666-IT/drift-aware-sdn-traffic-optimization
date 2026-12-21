"""Reusable nonnegative-load prediction intervals (FR006/UC006).

The order statistic is conformal-style; nominal coverage is not a guarantee
under temporal dependence or distribution shift. No model fitting occurs here.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal, ROUND_CEILING
from math import isfinite
import re

import numpy as np
import pandas as pd

METHOD = "absolute_residual_order_statistic_v1"


@dataclass(frozen=True)
class ModelIdentity:
    dataset_id: str
    model_name: str
    model_version: str
    model_manifest_sha256: str
    feature_spec_sha256: str
    target_unit: str
    sampling_seconds: int
    forecast_horizon_seconds: int

    def __post_init__(self):
        for value in (self.dataset_id, self.model_name, self.model_version, self.target_unit):
            if not isinstance(value, str) or not value.strip():
                raise ValueError("Missing model identity")
        for digest in (self.model_manifest_sha256, self.feature_spec_sha256):
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ValueError("Invalid identity digest")
        for seconds in (self.sampling_seconds, self.forecast_horizon_seconds):
            if type(seconds) is not int or seconds <= 0:
                raise ValueError("Invalid sampling or horizon")


def order_rank(n: int, coverage: float) -> int:
    """One-based ceil((n+1)*coverage); do not cap an infeasible rank."""
    if type(n) is not int or n < 0 or not isfinite(coverage) or not 0 < coverage < 1:
        raise ValueError("Invalid count or coverage")
    return int((Decimal(n+1)*Decimal(str(coverage))).to_integral_value(rounding=ROUND_CEILING))


@dataclass(frozen=True)
class CalibrationRecord:
    identity: ModelIdentity
    method: str
    coverage: float
    min_calibration_n: int
    eligible: int
    valid_n: int
    invalid_n: int
    rank: int
    margin: float | None
    calibration_start: str | None
    calibration_end: str | None
    status: str
    reason: str

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, payload):
        record = cls(**{**payload, "identity": ModelIdentity(**payload["identity"])})
        record.validate()
        return record

    def validate(self):
        if (self.method != METHOD or type(self.min_calibration_n) is not int
                or self.min_calibration_n < 1
                or any(type(x) is not int or x < 0 for x in (self.eligible,self.valid_n,self.invalid_n))
                or self.valid_n + self.invalid_n != self.eligible
                or self.rank != order_rank(self.valid_n, self.coverage)):
            raise ValueError("Invalid calibration metadata")
        if self.valid_n:
            start, end = pd.Timestamp(self.calibration_start), pd.Timestamp(self.calibration_end)
            if pd.isna(start) or pd.isna(end) or end < start:
                raise ValueError("Invalid calibration span")
        elif self.calibration_start is not None or self.calibration_end is not None:
            raise ValueError("Empty calibration span mismatch")
        adequate = self.valid_n >= self.min_calibration_n and self.rank <= self.valid_n
        if adequate:
            if (self.status != "valid" or self.reason != "ok" or self.margin is None
                    or not isfinite(self.margin) or self.margin < 0):
                raise ValueError("Invalid margin or calibration status")
        else:
            reason = "insufficient_calibration" if self.valid_n < self.min_calibration_n else "infeasible_rank"
            if self.status != "unavailable" or self.margin is not None or self.reason != reason:
                raise ValueError("Inadequate calibration must be unavailable")


def calibrate(identity: ModelIdentity, target_times, actual, predicted, *,
              split: str, coverage: float = .90, min_calibration_n: int = 30) -> CalibrationRecord:
    """Freeze the margin using only chronological calibration residuals.

    Invalid pairs are counted and excluded; duplicate or unordered times fail.
    Dataset/horizon/feature/model identities are bound to the result.
    """
    if split != "calibration":
        raise ValueError("Only calibration partition permitted")
    if type(min_calibration_n) is not int or min_calibration_n < 1:
        raise ValueError("Invalid minimum calibration count")
    order_rank(0, coverage)
    y, p = np.asarray(actual,dtype=float), np.asarray(predicted,dtype=float)
    t = pd.DatetimeIndex(target_times)
    if y.ndim != 1 or p.shape != y.shape or len(t)!=len(y):
        raise ValueError("Calibration pairs must align")
    if t.hasnans or not t.is_unique or not t.is_monotonic_increasing:
        raise ValueError("Calibration timestamps must be unique and chronological")
    valid = np.isfinite(y)&np.isfinite(p)&(y>=0)&(p>=0)
    errors = np.abs(y[valid]-p[valid])
    n = int(valid.sum())
    k = order_rank(n, coverage)
    reason = "insufficient_calibration" if n < min_calibration_n else ("infeasible_rank" if k>n else "ok")
    margin = float(np.partition(errors,k-1)[k-1]) if reason=="ok" else None
    dates=t[valid]
    record=CalibrationRecord(identity,METHOD,float(coverage),min_calibration_n,len(y),n,len(y)-n,k,
                             margin,dates[0].isoformat() if n else None,dates[-1].isoformat() if n else None,
                             "valid" if reason=="ok" else "unavailable",reason)
    record.validate()
    return record


@dataclass(frozen=True)
class IntervalResult:
    lower: float | None
    upper: float | None
    status: str
    reason: str


def interval(point: float, identity: ModelIdentity, record: CalibrationRecord | None) -> IntervalResult:
    def unavailable(reason):
        return IntervalResult(None,None,"unavailable",reason)
    if not isinstance(record, CalibrationRecord):
        return unavailable("missing_calibration_record")
    if identity != record.identity:
        return unavailable("model_identity_mismatch")
    try:
        record.validate()
    except (TypeError,ValueError,OverflowError):
        return unavailable("invalid_calibration_record")
    if record.status != "valid":
        return unavailable(record.reason)
    try:
        point=float(point)
    except (TypeError,ValueError,OverflowError):
        return unavailable("invalid_forecast")
    if not isfinite(point) or point<0:
        return unavailable("invalid_forecast")
    q=record.margin
    lo,hi=max(0.,point-q),point+q
    if not isfinite(lo) or not isfinite(hi) or not lo<=point<=hi:
        return unavailable("invalid_bounds")
    return IntervalResult(lo,hi,"valid","ok")


def interval_metrics(actual, lower, upper):
    """Coverage and mean width on valid actual/interval pairs only.

    Missing/invalid bounds and actuals are counted; no success for missing values.
    """
    y,l,u=(np.asarray(x,dtype=float) for x in (actual,lower,upper))
    if y.ndim!=1 or l.shape!=y.shape or u.shape!=y.shape:
        raise ValueError("Interval evaluation rows must align")
    actual_ok=np.isfinite(y)&(y>=0)
    bounds_ok=np.isfinite(l)&np.isfinite(u)&(l>=0)&(u>=l)
    valid=actual_ok&bounds_ok
    n=int(valid.sum())
    covered=int(((y>=l)&(y<=u)&valid).sum())
    return {"eligible":len(y),"scored":n,"covered":covered,
            "missing_or_invalid_intervals":int((~bounds_ok).sum()),
            "invalid_actuals":int((~actual_ok).sum()),"excluded":len(y)-n,
            "empirical_coverage":covered/n if n else None,
            "mean_width":float(np.mean(u[valid]-l[valid])) if n else None}


def coverage_by_regime(actual, lower, upper, regimes):
    """Use externally predeclared regime labels; no outcome-based grouping."""
    y,l,u=(np.asarray(x,dtype=float) for x in (actual,lower,upper))
    r=np.asarray(regimes,dtype=object)
    if y.ndim!=1 or not (l.shape==u.shape==r.shape==y.shape):
        raise ValueError("Regime evaluation rows must align")
    if any(not isinstance(x,str) or not x.strip() for x in r):
        raise ValueError("Missing regime label")
    return {str(k):interval_metrics(y[r==k],l[r==k],u[r==k]) for k in sorted(set(r))}
