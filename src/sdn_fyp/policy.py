"""Pure bounded QoS decisions for FR008 / UC008. Never writes to OVS.

The caller passes the latest completed nominal observation, an issued forecast,
forecast health, and a verified queue snapshot. Only the actuator may change
the queue or increment the verified action count.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
import json
import math
from pathlib import Path
import re
import time
from typing import Mapping

from .config import load_topology
from .drift import SOURCE, STEP, HORIZON, STATES

MODES = ("ordinary", "reactive", "point", "interval_only", "drift_only", "proposed")
DRIFT_MODES = ("drift_only", "proposed")
SHA256 = re.compile(r"[0-9a-f]{64}")


def finite(x):
    return type(x) in (int, float) and abs(x) <= 1e100 and math.isfinite(x)


def rate(x):
    return finite(x) and x >= 0


def integer(x):
    return type(x) is int


def same_time(a, b):
    return finite(a) and finite(b) and math.isclose(a, b, rel_tol=0, abs_tol=1e-6)


def require(ok, message):
    if not ok:
        raise ValueError(message)


@dataclass(frozen=True)
class PolicySettings:
    model: str
    model_version: str
    entry_bps: int
    release_bps: int
    capacity_bps: int
    delay_queue_id: int
    baseline_min_bps: int
    protected_min_bps: int
    bulk_queue_id: int
    bulk_min_bps: int
    cooldown_seconds: int
    action_budget: int
    decision_ttl_seconds: int

    def __post_init__(self):
        require(self.model == "random_forest" and isinstance(self.model_version, str)
                and SHA256.fullmatch(self.model_version), "Invalid model identity")
        numbers = (self.entry_bps, self.release_bps, self.capacity_bps,
                   self.delay_queue_id, self.baseline_min_bps, self.protected_min_bps,
                   self.bulk_queue_id, self.bulk_min_bps, self.cooldown_seconds,
                   self.action_budget, self.decision_ttl_seconds)
        require(all(integer(x) and x > 0 for x in numbers), "Positive integer settings required")
        require(0 < self.release_bps < self.entry_bps <= self.capacity_bps,
                "Invalid hysteresis thresholds")
        require(0 < self.baseline_min_bps < self.protected_min_bps <= self.capacity_bps
                and self.protected_min_bps + self.bulk_min_bps <= self.capacity_bps,
                "Queue allocations exceed capacity or are unordered")
        require((self.delay_queue_id, self.bulk_queue_id) == (1, 2),
                "Wrong queue identifiers")
        require(self.decision_ttl_seconds == STEP and self.cooldown_seconds >= STEP,
                "TTL must be one decision period; cooldown at least one period")

    def minimum(self, state):
        return {"BASELINE": self.baseline_min_bps,
                "PROTECTED": self.protected_min_bps}.get(state)


def load_settings(config_path, topology_path):
    cfg = json.loads(Path(config_path).read_text())
    require(cfg["profile"] == "mininet_policy_dev_v1" and
            cfg["scope"] == "provisional development and pilot only; not final freeze" and
            cfg["workflow"] == SOURCE and cfg["units"] == "bps" and
            cfg["sample_seconds"] == STEP and cfg["horizon_seconds"] == HORIZON and
            cfg["modes"] == list(MODES) and cfg["final_test_access_allowed"] is False,
            "Wrong development policy contract")
    require(isinstance(cfg["drift_manifest_sha256"], str) and
            SHA256.fullmatch(cfg["drift_manifest_sha256"]), "Invalid drift manifest digest")
    settings = PolicySettings(**{k: cfg[k] for k in PolicySettings.__dataclass_fields__})
    topology = load_topology(topology_path)
    ds, bulk = topology["queues"]["delay_sensitive"], topology["queues"]["bulk"]
    require((settings.capacity_bps, settings.delay_queue_id, settings.baseline_min_bps,
             settings.protected_min_bps, settings.bulk_queue_id, settings.bulk_min_bps)
            == (topology["capacity_bps"], ds["id"], ds["min_bps"],
                ds["protected_min_bps"], bulk["id"], bulk["min_bps"]),
            "Policy settings disagree with validated topology")
    return settings


@dataclass(frozen=True)
class QueueSnapshot:
    state: str
    current_min_bps: int | None
    verified: bool
    last_verified_change_monotonic: float | None
    applied_actions: int = 0
    reserved_actions: int = 0


@dataclass(frozen=True)
class DecisionContext:
    run_id: str
    mode: str
    start_monotonic: float
    issue_s: int
    now_monotonic: float
    observation: Mapping | None
    forecast: Mapping | None
    health: Mapping | None
    queue: QueueSnapshot


def get(record, field):
    return record.get(field) if isinstance(record, Mapping) else None


def measurement_reason(c):
    o, issue = c.observation, c.start_monotonic + c.issue_s
    if not isinstance(o, Mapping):
        return "MISSING_MEASUREMENT"
    if (get(o, "run_id") != c.run_id or get(o, "source") != SOURCE
            or get(o, "units") != "bps"
            or not integer(get(o, "index")) or o["index"] != c.issue_s // STEP - 1
            or not same_time(get(o, "end_monotonic"), issue)):
        return "MEASUREMENT_IDENTITY_OR_TIMING"
    avail = get(o, "available_monotonic")
    if not finite(avail) or not o["end_monotonic"] <= avail <= c.now_monotonic:
        return "MEASUREMENT_NOT_AVAILABLE"
    if get(o, "status") != "VALID" or not rate(get(o, "offered_bps")):
        return "INVALID_MEASUREMENT"
    return None


def forecast_reason(c, s, interval_required):
    f, issue = c.forecast, c.start_monotonic + c.issue_s
    if not isinstance(f, Mapping):
        return "MISSING_FORECAST"
    end = c.issue_s + HORIZON
    if (get(f, "run_id") != c.run_id or get(f, "source") != SOURCE
            or get(f, "units") != "bps" or get(f, "model") != s.model
            or get(f, "model_version") != s.model_version):
        return "FORECAST_IDENTITY_MISMATCH"
    if (not integer(get(f, "issue_s")) or f["issue_s"] != c.issue_s
            or not same_time(get(f, "issue_monotonic"), issue)
            or not integer(get(f, "target_index")) or f["target_index"] != end // STEP - 1
            or not integer(get(f, "target_start_s")) or f["target_start_s"] != end - STEP
            or not integer(get(f, "target_end_s")) or f["target_end_s"] != end
            or not same_time(get(f, "target_end_monotonic"), c.start_monotonic + end)
            or c.now_monotonic >= c.start_monotonic + end - STEP):
        return "FORECAST_TIMING_MISMATCH"
    if get(f, "point_status") != "VALID" or not rate(get(f, "point_bps")):
        return "POINT_UNAVAILABLE"
    feature_end, feature_available = get(f, "feature_latest_end_monotonic"), get(f, "feature_latest_available_monotonic")
    if (not same_time(feature_end, issue - STEP) or not finite(feature_available)
            or not feature_end <= feature_available <= issue):
        return "FORECAST_HISTORY_NOT_CAUSAL"
    if interval_required:
        lo, hi = get(f, "lower_bps"), get(f, "upper_bps")
        if (get(f, "interval_status") != "VALID" or not rate(lo) or not rate(hi)
                or not lo <= f["point_bps"] <= hi):
            return "INTERVAL_UNAVAILABLE"
    return None


def health_reason(c, s):
    h = c.health
    if (get(h, "run_id") != c.run_id or get(h, "source") != SOURCE
            or get(h, "units") != "bps" or get(h, "model") != s.model
            or get(h, "model_version") != s.model_version
            or get(h, "state") not in STATES):
        return "DRIFT_STATE_UNAVAILABLE"
    stamp = get(h, "event_monotonic")
    if not finite(stamp) or not c.start_monotonic <= stamp <= c.now_monotonic:
        return "DRIFT_STATE_TIMING"
    if h["state"] == "INSUFFICIENT_HISTORY":
        return "INSUFFICIENT_DRIFT_HISTORY"
    return None


def queue_reason(c, s):
    q = c.queue
    if (not isinstance(q, QueueSnapshot) or q.verified is not True
            or q.state not in ("BASELINE", "PROTECTED")
            or not integer(q.current_min_bps) or q.current_min_bps != s.minimum(q.state)):
        return "UNKNOWN_QUEUE_STATE"
    if (not integer(q.applied_actions) or q.applied_actions < 0
            or not integer(q.reserved_actions) or q.reserved_actions < 0):
        return "INVALID_ACTION_ACCOUNTING"
    t = q.last_verified_change_monotonic
    if t is not None and (not finite(t) or not c.start_monotonic <= t <= c.now_monotonic):
        return "INVALID_QUEUE_TIMESTAMP"
    if q.applied_actions > 0 and t is None:
        return "INVALID_QUEUE_TIMESTAMP"
    if q.reserved_actions > 0:
        return "UNRESOLVED_ACTION"
    return None


def common_gate(c, s):
    """Read-only preview shared by active modes. Actuator must revalidate."""
    q = c.queue
    if q.applied_actions + q.reserved_actions >= s.action_budget:
        return "ACTION_BUDGET_EXHAUSTED"
    if (q.last_verified_change_monotonic is not None
            and c.now_monotonic - q.last_verified_change_monotonic < s.cooldown_seconds):
        return "COOLDOWN_ACTIVE"
    return None


def safe_value(x):
    """JSON-safe scalar input for decision logs (NaN/invalid types become null)."""
    if isinstance(x, str) or type(x) is bool or finite(x) or x is None:
        return x
    return None


def choose(c: DecisionContext, s: PolicySettings):
    """Return an auditable request, without mutating inputs or inferring writes.

    now_monotonic is the caller's decision clock. CPU duration is logged
    separately from the nominal/synthetic timeline. Equality is a HOLD.
    """
    begin = time.monotonic_ns()
    require(isinstance(c, DecisionContext) and isinstance(s, PolicySettings),
            "Expected decision context and validated settings")
    require(isinstance(c.run_id, str) and c.run_id and c.mode in MODES,
            "Invalid run or policy mode")
    require(finite(c.start_monotonic) and c.start_monotonic >= 0 and
            integer(c.issue_s) and c.issue_s >= STEP and c.issue_s % STEP == 0 and
            finite(c.now_monotonic) and c.now_monotonic >= c.start_monotonic,
            "Invalid decision clock")
    issue = c.start_monotonic + c.issue_s
    expiry = issue + s.decision_ttl_seconds
    q = c.queue
    branch, reason, candidate, signal = "NONE", None, "HOLD", None
    if not issue <= c.now_monotonic < expiry:
        reason = "STALE_OR_PREMATURE_DECISION"
    elif c.mode == "ordinary":
        branch, reason = "ORDINARY", "ORDINARY_BASELINE"
    else:
        reason = queue_reason(c, s) or measurement_reason(c)
        use_interval = False
        if reason is None:
            if c.mode == "reactive":
                branch = "MEASURED"
            elif c.mode in DRIFT_MODES:
                reason = health_reason(c, s)
                if reason is None and c.health["state"] == "UNRELIABLE":
                    branch = "DRIFT_REACTIVE_FALLBACK"
                elif reason is None:
                    use_interval = c.mode == "proposed"
                    branch = "INTERVAL" if use_interval else "POINT"
            else:
                use_interval = c.mode == "interval_only"
                branch = "INTERVAL" if use_interval else "POINT"
        if reason is None:
            if branch in ("MEASURED", "DRIFT_REACTIVE_FALLBACK"):
                signal = c.observation["offered_bps"]
            else:
                reason = forecast_reason(c, s, use_interval)
                if reason is None:
                    signal = (c.forecast["lower_bps" if q.state == "BASELINE" else "upper_bps"]
                              if use_interval else c.forecast["point_bps"])
        if reason is None:
            if q.state == "BASELINE" and signal > s.entry_bps:
                candidate = "PROTECTED"
                reason = "LOWER_ABOVE_ENTRY" if use_interval else "ENTRY_CROSSED"
            elif q.state == "PROTECTED" and signal < s.release_bps:
                candidate = "BASELINE"
                reason = "UPPER_BELOW_RELEASE" if use_interval else "RELEASE_CROSSED"
            else:
                reason = "NO_THRESHOLD_CROSSING"
    threshold_reason = reason
    blocked = common_gate(c, s) if candidate != "HOLD" else None
    action = "HOLD" if blocked else candidate
    if blocked:
        reason = blocked
    record = {
        "run_id": c.run_id, "mode": c.mode, "source": SOURCE, "units": "bps",
        "model": s.model, "model_version": s.model_version,
        "issue_s": c.issue_s, "issue_monotonic": issue,
        "decision_monotonic": c.now_monotonic, "expires_monotonic": expiry,
        "target_end_s": c.issue_s + HORIZON,
        "branch": branch, "reason": reason, "threshold_reason": threshold_reason,
        "candidate": candidate, "request": action,
        "requested_min_bps": s.minimum(action), "queue_id": s.delay_queue_id,
        "signal_bps": safe_value(signal),
        "entry_bps": s.entry_bps, "release_bps": s.release_bps,
        "input_observation": {k: safe_value(get(c.observation, k)) for k in
                              ("run_id", "source", "units", "index", "status", "end_monotonic",
                               "available_monotonic", "offered_bps")},
        "input_forecast": {k: safe_value(get(c.forecast, k)) for k in
                           ("run_id", "source", "units", "model", "model_version", "issue_s",
                            "issue_monotonic", "target_index", "target_start_s", "target_end_s",
                            "target_end_monotonic", "feature_latest_end_monotonic",
                            "feature_latest_available_monotonic", "point_status", "point_bps", "point_reason",
                            "interval_status", "lower_bps", "upper_bps", "interval_reason")},
        "input_health": {k: safe_value(get(c.health, k)) for k in
                         ("run_id", "source", "units", "model", "model_version", "state",
                          "event_monotonic")},
        "input_queue": ({k: safe_value(v) for k, v in asdict(q).items()}
                        if isinstance(q, QueueSnapshot) else None),
        "cooldown_seconds": s.cooldown_seconds, "action_budget": s.action_budget,
        "action_status": "BLOCKED" if blocked else ("HOLD" if action == "HOLD" else "REQUESTED"),
    }
    end = time.monotonic_ns()
    record.update(decision_compute_start_ns=begin, decision_compute_end_ns=end,
                  decision_compute_elapsed_ns=end - begin,
                  compute_overrun=end - begin >= STEP * 1_000_000_000)
    # True live freshness and switch verification are rechecked by P17.
    return record
