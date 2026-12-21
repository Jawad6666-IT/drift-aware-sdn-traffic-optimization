"""Causal rolling forecast-error health monitor (FR007 / UC007).

No model fitting, socket or switch access. One instance per run and model revision.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math

SOURCE = "mininet_offered_bps_v1"
STEP = 5
HORIZON = 30
STATES = ("INSUFFICIENT_HISTORY", "RELIABLE", "UNRELIABLE")


def finite(value):
    return type(value) in (float, int) and math.isfinite(value)


def positive_int(value):
    return type(value) is int and value > 0


def same_time(a, b):
    return finite(a) and finite(b) and math.isclose(a, b, rel_tol=0, abs_tol=1e-6)


@dataclass(frozen=True)
class DriftSettings:
    window_pairs: int
    consecutive_breaches: int
    consecutive_recoveries: int
    trigger_bps: float
    recovery_bps: float

    def __post_init__(self):
        if not all(positive_int(n) for n in (self.window_pairs,
                self.consecutive_breaches, self.consecutive_recoveries)):
            raise ValueError("Counts must be positive integers")
        if not (finite(self.trigger_bps) and finite(self.recovery_bps)
                and 0 <= self.recovery_bps < self.trigger_bps):
            raise ValueError("Thresholds must be finite, 0 <= recovery < trigger")


class DriftMonitor:
    def __init__(self, run_id, start_monotonic, model, model_version, settings):
        if not all(isinstance(x, str) and x for x in (run_id, model, model_version)):
            raise ValueError("Run, model and version required")
        if not finite(start_monotonic) or start_monotonic < 0:
            raise ValueError("Invalid run clock")
        if not isinstance(settings, DriftSettings):
            raise TypeError("DriftSettings required")
        self.run_id, self.start = run_id, start_monotonic
        self.model, self.version = model, model_version
        self.settings = settings
        self.history = deque(maxlen=settings.window_pairs)
        self.state = STATES[0]
        self.breaches = self.recoveries = self.n_valid = 0
        self.last_target = None
        self.last_event_time = start_monotonic
        self.alarm_time = None

    def snapshot(self):
        score = (math.fsum(abs(x) / self.settings.window_pairs for x in self.history)
                 if len(self.history) == self.settings.window_pairs else None)
        return dict(state=self.state, rolling_mae_bps=score,
                    n_valid=self.n_valid, history_size=len(self.history),
                    breach_count=self.breaches, recovery_count=self.recoveries,
                    alarm_time_monotonic=self.alarm_time,
                    last_processed_target=self.last_target)

    def _reason(self, index, forecast, observation, now):
        if index * STEP + self.start + STEP > now:
            return "PENDING_TARGET"
        if self.last_target is not None and index <= self.last_target:
            return "DUPLICATE_OR_OUT_OF_ORDER"
        if observation is None:
            return "MISSING_OBSERVATION"
        if forecast is None:
            return "MISSING_FORECAST"
        end = self.start + (index + 1) * STEP
        if (observation.get("run_id") != self.run_id
                or forecast.get("run_id") != self.run_id
                or type(observation.get("index")) is not int
                or observation["index"] != index
                or type(forecast.get("target_index")) is not int
                or forecast["target_index"] != index):
            return "PAIR_IDENTITY_MISMATCH"
        if (forecast.get("model") != self.model
                or forecast.get("model_version") != self.version):
            return "MODEL_VERSION_MISMATCH"
        if any(x.get("source") != SOURCE or x.get("units") != "bps"
               for x in (observation, forecast)):
            return "SOURCE_OR_UNIT_MISMATCH"
        if not (same_time(observation.get("end_monotonic"), end)
                and same_time(forecast.get("target_end_monotonic"), end)
                and forecast.get("target_end_s") == (index + 1) * STEP
                and forecast.get("target_start_s") == index * STEP
                and type(forecast.get("issue_s")) is int
                and forecast["issue_s"] == (index + 1) * STEP - HORIZON
                and forecast["issue_s"] > 0
                and same_time(forecast.get("issue_monotonic"), end - HORIZON)):
            return "TIMING_MISMATCH"
        available = observation.get("available_monotonic")
        if finite(available) and available > now:
            return "PENDING_AVAILABILITY"
        if observation.get("status") != "VALID":
            return "INVALID_OBSERVATION"
        if not finite(available) or available < end:
            return "INVALID_AVAILABILITY"
        if forecast.get("point_status") != "VALID":
            return "INVALID_FORECAST"
        actual, point = observation.get("offered_bps"), forecast.get("point_bps")
        if not all(finite(x) and x >= 0 for x in (actual, point)):
            return "INVALID_RATE"
        return None

    def update(self, target_index, forecast, observation, now):
        """Apply a distinct completed pair only; always return an auditable event row.

        Clock regressions or malformed call indices are caller errors; invalid/pending
        pairs are logged and do not change health, history, valid count or streaks.
        """
        if type(target_index) is not int or target_index < 0:
            raise ValueError("Invalid target index")
        if not finite(now) or now < self.last_event_time:
            raise ValueError("Nonmonotonic decision/event clock")
        self.last_event_time = now
        prior = self.state
        reason = self._reason(target_index, forecast, observation, now)
        event = "NONE"
        actual = point = residual = None
        if reason is None:
            actual = float(observation["offered_bps"])
            point = float(forecast["point_bps"])
            residual = actual - point
            self.history.append(residual)
            self.n_valid += 1
            self.last_target = target_index
            stat = self.snapshot()["rolling_mae_bps"]
            if stat is not None:
                if self.state == STATES[0]:
                    self.state, event = STATES[1], "WARMUP_COMPLETE"
                if self.state == STATES[1]:
                    self.breaches = self.breaches + 1 if stat > self.settings.trigger_bps else 0
                    if self.breaches >= self.settings.consecutive_breaches:
                        self.state, event = STATES[2], "ALARM"
                        self.alarm_time = now
                        self.recoveries = 0
                else:
                    self.recoveries = self.recoveries + 1 if stat < self.settings.recovery_bps else 0
                    if self.recoveries >= self.settings.consecutive_recoveries:
                        self.state, event = STATES[1], "RECOVERY"
                        self.breaches = self.recoveries = 0
                        self.alarm_time = None
        return dict(run_id=self.run_id, model=self.model, model_version=self.version,
                    source=SOURCE, units="bps", target_index=target_index,
                    target_start_s=target_index*STEP, target_end_s=(target_index+1)*STEP,
                    event_monotonic=now, event_s=now-self.start,
                    pair_status="VALID" if reason is None else "SKIPPED",
                    reason=reason, prior_state=prior, event=event,
                    actual_bps=actual, point_bps=point, residual_bps=residual,
                    **self.snapshot())


def rolling_scores(residual_sequences, window_pairs):
    """Separate run-local rolling MAE; never bridge run boundaries."""
    if not positive_int(window_pairs):
        raise ValueError("Invalid window size")
    out = []
    for sequence in residual_sequences:
        history = deque(maxlen=window_pairs)
        for residual in sequence:
            if not finite(residual):
                raise ValueError("Invalid calibration residual")
            history.append(residual)
            if len(history) == window_pairs:
                out.append(math.fsum(abs(x) / window_pairs for x in history))
    return out


def select_settings(sequences, window_pairs, breaches, recoveries,
                    trigger_quantile, recovery_quantile, minimum_scores):
    """Predeclared nearest-rank quantiles of calibration-only run-local scores."""
    if not (finite(trigger_quantile) and finite(recovery_quantile)
            and 0 < recovery_quantile < trigger_quantile <= 1
            and positive_int(minimum_scores)):
        raise ValueError("Invalid threshold selection rule")
    scores = sorted(rolling_scores(sequences, window_pairs))
    if len(scores) < minimum_scores:
        raise ValueError("Insufficient calibration rolling scores")
    rank_t = math.ceil(trigger_quantile * len(scores))
    rank_r = math.ceil(recovery_quantile * len(scores))
    settings = DriftSettings(window_pairs, breaches, recoveries,
                             scores[rank_t-1], scores[rank_r-1])
    return settings, dict(n_scores=len(scores), trigger_rank=rank_t,
                          recovery_rank=rank_r, method="nearest_rank",
                          trigger_quantile=trigger_quantile,
                          recovery_quantile=recovery_quantile)
