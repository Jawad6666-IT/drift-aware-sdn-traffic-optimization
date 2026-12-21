"""FR008/UC008 synthetic tests; no held-out observations or network writes."""
from dataclasses import replace
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np
from sdn_fyp.drift import SOURCE, DriftMonitor, DriftSettings
from sdn_fyp.mininet_forecasting import issue_forecasts, telemetry_window, fit_margin
from sdn_fyp.policy import MODES, QueueSnapshot, choose, load_settings

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("verify_mininet_policy_test",
                                               ROOT / "scripts/verify_mininet_policy.py")
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)
S = load_settings(ROOT / "configs/mininet_policy.json", ROOT / "configs/mininet_topology.json")


def ctx(**kwargs):
    return runner.context(S, **kwargs)


class PolicyTests(unittest.TestCase):
    def check(self, c, request, reason=None, branch=None):
        d = choose(c, S)
        self.assertEqual(d["request"], request)
        self.assertEqual(d["requested_min_bps"], S.minimum(request))
        if reason:
            self.assertEqual(d["reason"], reason)
        if branch:
            self.assertEqual(d["branch"], branch)
        self.assertNotEqual(d["action_status"], "APPLIED")
        json.dumps(d, allow_nan=False)
        return d

    def eligible(self, mode="proposed", state="BASELINE"):
        if state == "BASELINE":
            return ctx(mode=mode, state=state, measured=10e6, point=10e6, lower=9.2e6, upper=11e6)
        return ctx(mode=mode, state=state, measured=6e6, point=6e6, lower=5e6, upper=6.8e6)

    def test_acceptance_table(self):
        self.assertEqual(len(runner.run_cases(S)), 23)

    def test_ordinary_never_changes(self):
        for state in ("BASELINE", "PROTECTED"):
            self.check(self.eligible("ordinary", state), "HOLD", "ORDINARY_BASELINE")

    def test_all_active_modes_both_transitions(self):
        for mode in MODES[1:]:
            with self.subTest(mode=mode):
                self.check(self.eligible(mode), "PROTECTED")
                self.check(self.eligible(mode, "PROTECTED"), "BASELINE")

    def test_scalar_entry_equality(self):
        for mode in ("point", "reactive", "drift_only"):
            self.check(ctx(mode=mode, measured=9e6, point=9e6), "HOLD", "NO_THRESHOLD_CROSSING")

    def test_scalar_release_equality(self):
        for mode in ("point", "reactive", "drift_only"):
            self.check(ctx(mode=mode, state="PROTECTED", measured=7e6, point=7e6),
                       "HOLD", "NO_THRESHOLD_CROSSING")

    def test_interval_straddles_entry(self):
        for mode in ("interval_only", "proposed"):
            self.check(ctx(mode=mode, point=10e6, lower=8e6, upper=12e6), "HOLD")

    def test_interval_straddles_release(self):
        for mode in ("interval_only", "proposed"):
            self.check(ctx(mode=mode, state="PROTECTED", point=6e6, lower=4e6, upper=8e6), "HOLD")

    def test_interval_equality(self):
        self.check(ctx(point=10e6, lower=9e6, upper=11e6), "HOLD")
        self.check(ctx(state="PROTECTED", point=6e6, lower=5e6, upper=7e6), "HOLD")

    def test_invalid_measurements_all_active(self):
        for mode in MODES[1:]:
            c = self.eligible(mode)
            for observation in (None, dict(c.observation, status="INVALID"),
                                dict(c.observation, offered_bps=-1),
                                dict(c.observation, offered_bps=float("nan")),
                                dict(c.observation, offered_bps=True)):
                with self.subTest(mode=mode, observation=observation):
                    self.check(replace(c, observation=observation), "HOLD")

    def test_measured_zero_is_valid(self):
        c = ctx(mode="reactive", state="PROTECTED", measured=0)
        self.check(c, "BASELINE", "RELEASE_CROSSED")

    def test_measurement_identity(self):
        c = self.eligible()
        for change in (dict(run_id="other"), dict(source="receiver"), dict(units="GB"),
                       dict(index=c.observation["index"]-1), dict(end_monotonic=0)):
            self.check(replace(c, observation=dict(c.observation, **change)),
                       "HOLD", "MEASUREMENT_IDENTITY_OR_TIMING")

    def test_measurement_availability(self):
        c = self.eligible()
        for stamp in (None, c.now_monotonic+1, c.observation["end_monotonic"]-1):
            self.check(replace(c, observation=dict(c.observation, available_monotonic=stamp)),
                       "HOLD", "MEASUREMENT_NOT_AVAILABLE")

    def test_forecast_identity(self):
        c = self.eligible()
        for change in (dict(run_id="other"), dict(source="cesnet"), dict(units="bytes"),
                       dict(model="persistence"), dict(model_version="b"*64)):
            self.check(replace(c, forecast=dict(c.forecast, **change)),
                       "HOLD", "FORECAST_IDENTITY_MISMATCH")

    def test_forecast_timing(self):
        c = self.eligible()
        for change in (dict(issue_s=c.issue_s-STEP), dict(issue_monotonic=0),
                       dict(target_index=c.forecast["target_index"]+1),
                       dict(target_end_s=c.forecast["target_end_s"]+STEP),
                       dict(target_start_s=0), dict(target_end_monotonic=0)):
            self.check(replace(c, forecast=dict(c.forecast, **change)),
                       "HOLD", "FORECAST_TIMING_MISMATCH")

    def test_forecast_history_guard(self):
        c = self.eligible()
        for change in (dict(feature_latest_available_monotonic=c.now_monotonic),
                       dict(feature_latest_end_monotonic=c.forecast["issue_monotonic"]),
                       dict(feature_latest_available_monotonic=None)):
            self.check(replace(c, forecast=dict(c.forecast, **change)),
                       "HOLD", "FORECAST_HISTORY_NOT_CAUSAL")

    def test_point_invalid(self):
        c = self.eligible("point")
        for change in (dict(point_status="UNAVAILABLE"), dict(point_bps=-1),
                       dict(point_bps=float("inf")), dict(point_bps=None)):
            self.check(replace(c, forecast=dict(c.forecast, **change)), "HOLD", "POINT_UNAVAILABLE")

    def test_interval_invalid(self):
        c = self.eligible()
        for change in (dict(interval_status="UNAVAILABLE"), dict(lower_bps=-1),
                       dict(upper_bps=float("inf")), dict(lower_bps=11e6, upper_bps=9e6),
                       dict(lower_bps=10.1e6), dict(upper_bps=None)):
            self.check(replace(c, forecast=dict(c.forecast, **change)),
                       "HOLD", "INTERVAL_UNAVAILABLE")

    def test_point_and_drift_only_ignore_interval(self):
        for mode in ("point", "drift_only"):
            c = self.eligible(mode)
            self.check(replace(c, forecast=dict(c.forecast, interval_status="UNAVAILABLE",
                                                lower_bps=None, upper_bps=None)), "PROTECTED")

    def test_reactive_ignores_forecast_and_health(self):
        c = self.eligible("reactive")
        self.check(replace(c, forecast=None, health=None), "PROTECTED", branch="MEASURED")

    def test_nondrift_modes_ignore_health(self):
        for mode in ("point", "interval_only"):
            c = self.eligible(mode)
            self.check(replace(c, health=None), "PROTECTED")
            self.check(replace(c, health=dict(c.health, state="UNRELIABLE")), "PROTECTED")

    def test_drift_warmup_holds(self):
        for mode in ("proposed", "drift_only"):
            c = self.eligible(mode)
            self.check(replace(c, health=dict(c.health, state="INSUFFICIENT_HISTORY")),
                       "HOLD", "INSUFFICIENT_DRIFT_HISTORY")

    def test_drift_identity_and_future(self):
        c = self.eligible()
        self.check(replace(c, health=None), "HOLD", "DRIFT_STATE_UNAVAILABLE")
        self.check(replace(c, health=dict(c.health, model_version="b"*64)),
                   "HOLD", "DRIFT_STATE_UNAVAILABLE")
        self.check(replace(c, health=dict(c.health, event_monotonic=c.now_monotonic+1)),
                   "HOLD", "DRIFT_STATE_TIMING")

    def test_drift_fallback_without_forecast(self):
        for mode in ("proposed", "drift_only"):
            c = self.eligible(mode)
            self.check(replace(c, forecast=None, health=dict(c.health, state="UNRELIABLE")),
                       "PROTECTED", "ENTRY_CROSSED", "DRIFT_REACTIVE_FALLBACK")
            c = self.eligible(mode, "PROTECTED")
            self.check(replace(c, forecast=None, health=dict(c.health, state="UNRELIABLE")),
                       "BASELINE", "RELEASE_CROSSED", "DRIFT_REACTIVE_FALLBACK")

    def test_drift_fallback_invalid_measurement_holds(self):
        c = self.eligible()
        self.check(replace(c, observation=None, health=dict(c.health, state="UNRELIABLE")),
                   "HOLD", "MISSING_MEASUREMENT")

    def test_reliable_missing_interval_does_not_fallback(self):
        c = self.eligible()
        self.check(replace(c, forecast=dict(c.forecast, interval_status="UNAVAILABLE")),
                   "HOLD", "INTERVAL_UNAVAILABLE", "INTERVAL")

    def test_unknown_queue_all_active(self):
        for mode in MODES[1:]:
            c = self.eligible(mode)
            for q in (QueueSnapshot("UNKNOWN", None, False, None),
                      replace(c.queue, verified=False),
                      replace(c.queue, current_min_bps=999999)):
                self.check(replace(c, queue=q), "HOLD", "UNKNOWN_QUEUE_STATE")

    def test_cooldown_shared(self):
        for mode in MODES[1:]:
            c = self.eligible(mode)
            d = self.check(replace(c, queue=replace(c.queue, applied_actions=1,
                                                  last_verified_change_monotonic=c.now_monotonic-5)),
                           "HOLD", "COOLDOWN_ACTIVE")
            self.assertEqual(d["candidate"], "PROTECTED")
            self.assertEqual(d["action_status"], "BLOCKED")

    def test_cooldown_boundary_and_opposing(self):
        c = self.eligible("reactive", "PROTECTED")
        d = self.check(replace(c, queue=replace(c.queue, applied_actions=1,
                                              last_verified_change_monotonic=c.now_monotonic-15)),
                       "BASELINE")
        self.assertEqual(d["action_status"], "REQUESTED")
        self.check(replace(c, queue=replace(c.queue, applied_actions=1,
                                          last_verified_change_monotonic=c.now_monotonic-14.999)),
                   "HOLD", "COOLDOWN_ACTIVE")

    def test_budget_shared(self):
        for mode in MODES[1:]:
            c = self.eligible(mode)
            q = replace(c.queue, applied_actions=S.action_budget, last_verified_change_monotonic=c.now_monotonic-30)
            self.check(replace(c, queue=q), "HOLD", "ACTION_BUDGET_EXHAUSTED")

    def test_last_budget_slot(self):
        c = self.eligible()
        q = replace(c.queue, applied_actions=S.action_budget-1, last_verified_change_monotonic=c.now_monotonic-30)
        self.check(replace(c, queue=q), "PROTECTED")

    def test_unknown_reservation(self):
        c = self.eligible()
        self.check(replace(c, queue=replace(c.queue, reserved_actions=1)), "HOLD", "UNRESOLVED_ACTION")

    def test_invalid_queue_accounting_and_timestamp(self):
        c = self.eligible()
        self.check(replace(c, queue=replace(c.queue, applied_actions=-1)), "HOLD", "INVALID_ACTION_ACCOUNTING")
        self.check(replace(c, queue=replace(c.queue, applied_actions=1)), "HOLD", "INVALID_QUEUE_TIMESTAMP")
        self.check(replace(c, queue=replace(c.queue, last_verified_change_monotonic=c.now_monotonic+1)),
                   "HOLD", "INVALID_QUEUE_TIMESTAMP")

    def test_ttl_equality_and_premature(self):
        c = self.eligible()
        for t in (c.start_monotonic+c.issue_s-0.1, c.start_monotonic+c.issue_s+5):
            self.check(replace(c, now_monotonic=t), "HOLD", "STALE_OR_PREMATURE_DECISION")

    def test_last_moment_before_expiry(self):
        c = self.eligible()
        self.check(replace(c, now_monotonic=c.start_monotonic+c.issue_s+4.99), "PROTECTED")

    def test_state_is_not_mutated(self):
        c = self.eligible()
        copy = dict(c.forecast)
        self.check(c, "PROTECTED")
        self.check(c, "PROTECTED")
        self.assertEqual(c.forecast, copy)
        self.assertEqual(c.queue.state, "BASELINE")
        self.assertEqual(c.queue.applied_actions, 0)

    def test_timing_and_reason_logging(self):
        c = self.eligible()
        d = self.check(c, "PROTECTED")
        self.assertEqual(d["input_observation"]["offered_bps"], c.observation["offered_bps"])
        self.assertEqual(d["input_forecast"]["lower_bps"], c.forecast["lower_bps"])
        self.assertEqual(d["input_queue"]["current_min_bps"], S.baseline_min_bps)
        self.assertGreaterEqual(d["decision_compute_elapsed_ns"], 0)
        self.assertEqual(d["decision_compute_end_ns"]-d["decision_compute_start_ns"],
                         d["decision_compute_elapsed_ns"])
        self.assertEqual(d["expires_monotonic"], c.start_monotonic+c.issue_s+STEP)

    def test_invalid_mode_or_clock(self):
        c = self.eligible()
        for change in (dict(mode="wrong"), dict(issue_s=101), dict(now_monotonic=float("nan"))):
            with self.assertRaises(ValueError):
                choose(replace(c, **change), S)

    def test_invalid_configuration(self):
        for change in (dict(entry_bps=S.release_bps), dict(protected_min_bps=9_000_000),
                       dict(baseline_min_bps=0), dict(delay_queue_id=2),
                       dict(cooldown_seconds=1), dict(action_budget=0),
                       dict(decision_ttl_seconds=6), dict(model_version="bad")):
            with self.assertRaises(ValueError):
                replace(S, **change)

    def test_topology_mismatch_and_final_guard(self):
        base = json.loads((ROOT / "configs/mininet_policy.json").read_text())
        with TemporaryDirectory() as tmp:
            p = Path(tmp)/"policy.json"
            for change in (dict(baseline_min_bps=2_000_000), dict(final_test_access_allowed=True)):
                p.write_text(json.dumps(dict(base, **change)))
                with self.assertRaises(ValueError):
                    load_settings(p, ROOT/"configs/mininet_topology.json")

    def test_existing_forecast_and_detector_contract(self):
        # Real P14 issue_forecasts and P15 DriftMonitor, with synthetic inputs only.
        c = ctx()
        windows = {}
        for i in range(c.issue_s//STEP):
            end = c.start_monotonic+(i+1)*STEP
            row = dict(run_id=c.run_id, window_index=i, scheduled_end_monotonic=end,
                       available_monotonic=end+.05, observation_status="VALID", offered_bps=10e6)
            windows[i] = telemetry_window(row)
        class DummyRF:
            def predict(self, x):
                return np.full(len(x), 10e6)
        model_versions = {name:S.model_version for name in ("persistence", "moving_average", "random_forest")}
        cal = fit_margin([10.5e6]*30, [10e6]*30, S.model, S.model_version)
        issued = issue_forecasts(c.run_id, c.start_monotonic, c.issue_s, windows,
                                 dict(versions=model_versions, moving_average_window=3),
                                 DummyRF(), {S.model:cal})
        f = dict(next(x for x in issued if x["model"]==S.model), source=SOURCE)
        m = DriftMonitor(c.run_id, c.start_monotonic, S.model, S.model_version,
                         DriftSettings(1, 1, 1, 2e6, 1e6))
        event = m.update(c.issue_s//STEP-1, None, None, c.now_monotonic)
        # No completed residual yet: monitor output must cause warm-up HOLD.
        c = replace(c, forecast=f, observation=dict(windows[c.issue_s//STEP-1], source=SOURCE, units="bps"),
                    health=event)
        self.check(c, "HOLD", "INSUFFICIENT_DRIFT_HISTORY")
        # Interval-only does not use the drift state and accepts P14's calibrated forecast.
        self.check(replace(c, mode="interval_only"), "PROTECTED", "LOWER_ABOVE_ENTRY")


STEP = 5
