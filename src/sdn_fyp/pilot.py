"""Development-only feedback loop. Each instance owns one run."""
import json
import time
from .drift import DriftMonitor, DriftSettings, SOURCE
from .mininet_forecasting import (load_frozen, issue_forecasts, telemetry_window,
                                  check, sha256, interval)
from .policy import DecisionContext, choose


def frozen(root, policy):
    def read(name):
        return json.loads((root/name).read_text())

    path = "reports/offline/mininet_drift_v1/drift_manifest.json"
    check(sha256(root/path) == "2a3637b6304dd00afefdcf9cc9022515594a0ebe122cc5021d74aba21169f87f",
          "Unexpected drift manifest")
    d = read(path)
    check(d["status"] == "PASS" and d["final_test_accessed"] is False
          and d["model_version"] == policy.model_version
          and d["config_sha256"] == sha256(root/"configs/mininet_drift.json"),
          "Drift identity mismatch")
    models = root/"artifacts/models/mininet_v1"
    cal = root/"artifacts/calibration/mininet_v1"
    for key, file in (("model", models/"model_manifest.json"),
                      ("calibration", cal/"calibration_manifest.json"),
                      ("processed", root/"data/processed/mininet_v1/dataset_manifest.json")):
        check(sha256(file) == d["inputs"][key+"_manifest_sha256"], "Changed "+key)
    m, rf, records = load_frozen(models, cal)
    check(m["versions"]["random_forest"] == policy.model_version
          and m["config_sha256"] == sha256(root/"configs/mininet_models.json"),
          "Frozen model mismatch")
    for name, version in m["versions"].items():
        check(interval(0., name, version, records[name])["interval_status"] == "VALID",
              "Calibration unavailable")
    return m, rf, records, DriftSettings(**d["settings"])


class Loop:
    def __init__(self, actuator, bundle, start, count, clock=time.monotonic):
        self.a, self.start, self.count, self.clock = actuator, start, count, clock
        self.m, self.rf, self.cal, settings = bundle
        self.monitor = DriftMonitor(actuator.run_id, start, actuator.s.model,
                                    actuator.s.model_version, settings)
        self.windows, self.pending = {}, {}

    def tick(self, row):
        begin = self.clock()
        a = self.a
        i = len(self.windows)
        issue = (i+1)*5
        w = dict(telemetry_window(row), source=SOURCE, units="bps")
        check(i < self.count and w["index"] == i and w["run_id"] == a.run_id
              and w["end_monotonic"] == self.start+issue
              and self.start+issue <= begin < self.start+issue+5, "Boundary mismatch")
        check(w["available_monotonic"] <= begin, "Future sample")
        health = self.monitor.update(i, self.pending.pop(i, None), w, begin)
        # Guard one window. The just-completed sample is for reactive control only.
        forecasts = [dict(f, source=SOURCE) for f in issue_forecasts(
            a.run_id, self.start, issue, self.windows, self.m, self.rf, self.cal)]
        self.windows[i] = w
        f = next(x for x in forecasts if x["model"] == a.s.model)
        self.pending[f["target_index"]] = f
        result = dict(index=i, observation=w, forecasts=forecasts, health=health,
                      begin=begin, forecast_ready=self.clock(), decision=None)
        if i+1 < self.count:
            ctx = DecisionContext(a.run_id, a.mode, self.start, issue, self.clock(),
                                  w, f, health, a.snapshot)
            request = choose(ctx, a.s)
            result["decision_seconds"] = self.clock()-ctx.now_monotonic
            event = a.apply(ctx, request)
            check(event["status"] in ("APPLIED", "BLOCKED") and
                  event["reason"] not in ("STALE_RECOMPUTE", "REQUEST_MISMATCH",
                                          "CONTEXT_MISMATCH", "CLOSED_OR_UNKNOWN"),
                  "Enforcement failed: "+event["reason"])
            result["decision"] = dict(status=event["status"], reason=event["reason"],
                                      branch=request["branch"], request=request["request"])
        result["finish"] = self.clock()
        check(result["finish"] < self.start+issue+5, "Feedback deadline missed")
        return result


def score(rows):
    pairs = [(rows[i-6]["forecasts"], r["observation"]["offered_bps"])
             for i, r in enumerate(rows) if i >= 6 and r["health"]["pair_status"] == "VALID"]
    check(len(pairs) >= 6 and any(r["health"]["state"] != "INSUFFICIENT_HISTORY"
                                 for r in rows[:-1]), "Drift monitor never ready")
    scores = {}
    for j, f in enumerate(pairs[0][0]):
        errors, widths, hits = [], [], []
        for forecasts, y in pairs:
            x = forecasts[j]
            check(x["interval_status"] == "VALID" and x["model"] == f["model"],
                  "Incomplete matched forecast")
            errors.append(abs(x["point_bps"]-y))
            widths.append(x["upper_bps"]-x["lower_bps"])
            hits.append(x["lower_bps"] <= y <= x["upper_bps"])
        n = len(errors)
        scores[f["model"]] = dict(scored=n, mae_bps=sum(errors)/n,
            rmse_bps=(sum(x*x for x in errors)/n)**.5,
            coverage=sum(hits)/n, width_bps=sum(widths)/n)
    return scores
