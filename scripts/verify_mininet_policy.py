"""Deterministic synthetic FR008/UC008 acceptance evidence; no network access."""
from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import replace
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from sdn_fyp.policy import (DecisionContext, MODES, QueueSnapshot, choose, load_settings)
from sdn_fyp.drift import SOURCE, STEP, HORIZON

OUTPUT = "reports/mininet/policy_verification/policy_synthetic_001"


def context(s, mode="proposed", state="BASELINE", measured=8e6, point=8e6,
            lower=6.5e6, upper=9.5e6, health="RELIABLE", issue_s=100):
    """Synthetic input factory: all rates are fixture values, never project results."""
    start = 1000.0
    issue = start + issue_s
    common = dict(run_id="synthetic_policy", source=SOURCE, units="bps")
    obs = dict(common, index=issue_s//STEP-1, end_monotonic=issue,
               available_monotonic=issue+.05, status="VALID", offered_bps=measured)
    model = dict(common, model=s.model, model_version=s.model_version)
    forecast = dict(model, issue_s=issue_s, issue_monotonic=issue,
                    target_index=(issue_s+HORIZON)//STEP-1,
                    target_start_s=issue_s+HORIZON-STEP, target_end_s=issue_s+HORIZON,
                    target_end_monotonic=issue+HORIZON,
                    feature_latest_end_monotonic=issue-STEP,
                    feature_latest_available_monotonic=issue-STEP+.05,
                    point_status="VALID", point_bps=point,
                    interval_status="VALID", lower_bps=lower, upper_bps=upper)
    drift = dict(model, state=health, event_monotonic=issue+.05)
    q = QueueSnapshot(state, s.minimum(state), True, None)
    return DecisionContext(common["run_id"], mode, start, issue_s, issue+.1,
                           obs, forecast, drift, q)


def cases(s):
    """Explicit expected outcomes for the SDD comparison and safety table."""
    def make(case, mode, expected, reason, branch, **kw):
        return case, context(s, mode, **kw), expected, reason, branch

    test = [
        make("ordinary_never_requests", "ordinary", "HOLD", "ORDINARY_BASELINE", "ORDINARY",
             measured=12e6, point=12e6, lower=11e6, upper=13e6),
        make("reactive_enter", "reactive", "PROTECTED", "ENTRY_CROSSED", "MEASURED", measured=10e6),
        make("reactive_release", "reactive", "BASELINE", "RELEASE_CROSSED", "MEASURED",
             state="PROTECTED", measured=6e6),
        make("point_enter", "point", "PROTECTED", "ENTRY_CROSSED", "POINT",
             point=10e6, lower=8e6, upper=12e6),
        make("point_release", "point", "BASELINE", "RELEASE_CROSSED", "POINT",
             state="PROTECTED", point=6e6, lower=4e6, upper=8e6),
        make("interval_straddle", "interval_only", "HOLD", "NO_THRESHOLD_CROSSING", "INTERVAL"),
        make("proposed_straddle", "proposed", "HOLD", "NO_THRESHOLD_CROSSING", "INTERVAL"),
        make("proposed_enter", "proposed", "PROTECTED", "LOWER_ABOVE_ENTRY", "INTERVAL",
             point=10e6, lower=9.2e6, upper=11e6),
        make("proposed_release", "proposed", "BASELINE", "UPPER_BELOW_RELEASE", "INTERVAL",
             state="PROTECTED", point=6e6, lower=5e6, upper=6.8e6),
        make("entry_equality", "proposed", "HOLD", "NO_THRESHOLD_CROSSING", "INTERVAL",
             point=10e6, lower=9e6, upper=11e6),
        make("release_equality", "proposed", "HOLD", "NO_THRESHOLD_CROSSING", "INTERVAL",
             state="PROTECTED", point=6e6, lower=5e6, upper=7e6),
        make("interval_ignores_drift", "interval_only", "HOLD", "NO_THRESHOLD_CROSSING", "INTERVAL",
             measured=12e6, health="UNRELIABLE"),
        make("drift_only_point", "drift_only", "PROTECTED", "ENTRY_CROSSED", "POINT",
             point=10e6, lower=8e6, upper=12e6),
        make("proposed_drift_fallback", "proposed", "PROTECTED", "ENTRY_CROSSED", "DRIFT_REACTIVE_FALLBACK",
             measured=10e6, health="UNRELIABLE"),
        make("drift_only_fallback", "drift_only", "BASELINE", "RELEASE_CROSSED", "DRIFT_REACTIVE_FALLBACK",
             state="PROTECTED", measured=6e6, health="UNRELIABLE"),
        make("warmup_hold", "proposed", "HOLD", "INSUFFICIENT_DRIFT_HISTORY", "NONE",
             health="INSUFFICIENT_HISTORY", measured=12e6),
    ]
    c = context(s, point=10e6, lower=9.2e6, upper=11e6)
    test.extend([
        ("missing_measurement", replace(c, observation=None), "HOLD", "MISSING_MEASUREMENT", "NONE"),
        ("invalid_interval", replace(c, forecast=dict(c.forecast, interval_status="UNAVAILABLE")),
         "HOLD", "INTERVAL_UNAVAILABLE", "INTERVAL"),
        ("missing_point", replace(c, mode="point", forecast=None), "HOLD", "MISSING_FORECAST", "POINT"),
        ("unknown_queue", replace(c, queue=QueueSnapshot("UNKNOWN", None, False, None)),
         "HOLD", "UNKNOWN_QUEUE_STATE", "NONE"),
        ("cooldown_block", replace(c, queue=replace(c.queue, last_verified_change_monotonic=c.now_monotonic-5)),
         "HOLD", "COOLDOWN_ACTIVE", "INTERVAL"),
        ("budget_block", replace(c, queue=replace(c.queue, applied_actions=s.action_budget,
                                                last_verified_change_monotonic=c.now_monotonic-30)),
         "HOLD", "ACTION_BUDGET_EXHAUSTED", "INTERVAL"),
        ("stale_decision", replace(c, now_monotonic=c.start_monotonic+c.issue_s+STEP),
         "HOLD", "STALE_OR_PREMATURE_DECISION", "NONE"),
    ])
    return test


def run_cases(settings):
    rows = []
    for name, ctx, expected, reason, branch in cases(settings):
        d = choose(ctx, settings)
        if (d["request"], d["reason"], d["branch"]) != (expected, reason, branch):
            raise AssertionError(f"{name}: {d['request']}/{d['reason']}/{d['branch']}")
        if d["requested_min_bps"] != settings.minimum(expected):
            raise AssertionError(f"{name}: unexpected requested rate")
        if d["action_status"] == "APPLIED":
            raise AssertionError("Pure policy asserted applied action")
        rows.append(dict(case=name, expected_request=expected, expected_reason=reason,
                         expected_branch=branch, result="PASS", **d))
    return rows


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--audit", action="store_true", help="verify saved synthetic evidence, no overwrite")
    args = p.parse_args()
    cfg = ROOT / "configs/mininet_policy.json"
    topo = ROOT / "configs/mininet_topology.json"
    s = load_settings(cfg, topo)
    out = ROOT / OUTPUT
    rows = run_cases(s)
    stable_keys = set(rows[0]) - {"decision_compute_start_ns", "decision_compute_end_ns",
                                  "decision_compute_elapsed_ns", "compute_overrun"}
    def stable(rs):
        return [{k: row[k] for k in stable_keys} for row in rs]
    if args.audit:
        manifest = json.loads((out / "policy_manifest.json").read_text())
        saved = json.loads((out / "decision_records.json").read_text())
        if (manifest["status"] != "PASS" or manifest["scope"] != "synthetic decisions only"
                or manifest["config_sha256"] != digest(cfg) or manifest["topology_sha256"] != digest(topo)
                or manifest["record_sha256"] != digest(out / "decision_records.json")
                or manifest["case_count"] != len(rows) or stable(saved) != stable(rows)
                or manifest["final_test_accessed"] is not False
                or manifest["switch_writes"] != 0):
            raise ValueError("Synthetic evidence mismatch")
        for row in saved:
            if (row["decision_compute_end_ns"] - row["decision_compute_start_ns"]
                    != row["decision_compute_elapsed_ns"] or row["decision_compute_elapsed_ns"] < 0
                    or row["compute_overrun"] !=
                    (row["decision_compute_elapsed_ns"] >= STEP * 1_000_000_000)):
                raise ValueError("Invalid decision timing evidence")
        print("MININET_POLICY_ARTIFACTS_VERIFIED")
    else:
        out.mkdir(parents=True, exist_ok=False)
        with (out / "decision_records.json").open("x") as f:
            json.dump(rows, f, indent=2, allow_nan=False)
            f.write("\n")
        manifest = dict(status="PASS", scope="synthetic decisions only",
                        modes=list(MODES), case_count=len(rows),
                        config_sha256=digest(cfg), topology_sha256=digest(topo),
                        record_sha256=digest(out / "decision_records.json"),
                        final_test_accessed=False, switch_writes=0)
        with (out / "policy_manifest.json").open("x") as f:
            json.dump(manifest, f, indent=2)
            f.write("\n")
        print(json.dumps(manifest, indent=2))
        print("MININET_POLICY_SYNTHETIC_OK")
    print("Manifest:", digest(out / "policy_manifest.json"))
    print("Output:", out)


if __name__ == "__main__":
    main()
