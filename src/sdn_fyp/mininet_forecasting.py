"""Causal Mininet forecast features, independent point models and interval calibration."""
from __future__ import annotations

import csv
import hashlib
import json
import math
from datetime import datetime
from pathlib import Path

import joblib
import numpy as np
from sklearn.ensemble import RandomForestRegressor

from .telemetry import OFFERED_COLUMNS

STEP, HORIZON, HISTORY, GUARD = 5, 30, 6, 1
MODELS = ("persistence", "moving_average", "random_forest")
FEATURES = tuple(f"lag_{i}_bps" for i in range(HISTORY)) + ("mean_3_bps", "mean_6_bps")
ALLOCATION = tuple(
    (f"telemetry_dev_{i:03d}", ("train", "tune", "calibration")[(i-1)//2],
     "variable" if i % 2 else "bursty", 200+i) for i in range(1, 7)
)
DATASET_SHA256 = "bfde3f9bc086aae9015efa7ff38e31b487c4473a926ede10ddf0db2acdde7ac3"


def check(condition, message):
    if not condition:
        raise ValueError(message)


def sha256(path):
    with Path(path).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def digest_json(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def finite_nonnegative(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x >= 0


def number(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def equal_time(a, b):
    return isinstance(a, (int, float)) and math.isfinite(a) and math.isclose(a, b, abs_tol=1e-6, rel_tol=0)


def read_config(path):
    c = json.loads(Path(path).read_text())
    check(c["workflow"] == "mininet_offered_bps_v1" and c["dataset_manifest_sha256"] == DATASET_SHA256,
          "wrong workflow/dataset")
    check((c["sample_seconds"], c["horizon_seconds"], c["history_windows"], c["availability_guard_windows"])
          == (STEP, HORIZON, HISTORY, GUARD), "timing/features mismatch")
    check(c["moving_average_candidates"] == [3, 6] and c["random_state"] == 42
          and c["nominal_coverage"] == .9 and c["minimum_calibration_samples"] == 30,
          "unexpected model/calibration settings")
    check(c["selection_metric"] == "tune_mae_bps" and c["refit_after_selection"] is False
          and c["final_test_access_allowed"] is False, "development scope mismatch")
    check(len(c["random_forest_candidates"]) == 3, "candidate count mismatch")
    return c


def load_development(root, expected_digest=DATASET_SHA256):
    """Only read six pinned runs. Verify provenance and offered CSVs; no test paths."""
    root = Path(root)
    path = root/"development_dataset_manifest.json"
    check(sha256(path) == expected_digest, "development dataset manifest hash mismatch")
    manifest = json.loads(path.read_text())
    check(manifest["dataset"] == "mininet_telemetry_dev_v1" and manifest["sampling_seconds"] == STEP
          and manifest["forecast_horizon_seconds"] == HORIZON and manifest["final_test_accessed"] is False,
          "manifest scope mismatch")
    check(manifest["total_valid_windows"] == 720 and manifest["total_delivery_rows"] == 1440,
          "manifest count mismatch")
    check(len(manifest["runs"]) == len(ALLOCATION), "wrong run count")
    out, previous_end, schedules = [], None, set()
    for r, expected in zip(manifest["runs"], ALLOCATION):
        run, split, scenario, seed = expected
        check((r["run_id"],r["partition"],r["scenario"],r["seed"]) == expected, "split allocation mismatch")
        folder = root/"development"/run
        mp = folder/"telemetry_manifest.json"
        check(sha256(mp) == r["manifest_sha256"], "run manifest hash mismatch")
        m = json.loads(mp.read_text())
        check((m["run_id"],m["scenario"],m["seed"]) == (run,scenario,seed)
              and m["purpose"] == "development" and m["status"] == "PASS"
              and m["cleanup"] == {"status":"PASS","errors":[]} and m["final_data_accessed"] is False,
              "run identity/scope mismatch")
        check((m["expected_windows"],m["valid_offered_windows"],m["invalid_offered_windows"],
               m["delivery_rows"],m["recorded_boundaries"]) == (120,120,0,240,121), "run count mismatch")
        check(r["valid_windows"] == 120 and r["delivery_rows"] == 240, "provenance count mismatch")
        start, end = datetime.fromisoformat(m["start_utc"]), datetime.fromisoformat(m["end_utc"])
        check(start < end and (previous_end is None or previous_end <= start), "chronology mismatch")
        previous_end = end
        sh = r["schedule_sha256"]
        check(sh == m["schedule_sha256"] and sh not in schedules, "schedule identity mismatch")
        schedules.add(sh)
        for name in ("offered_windows.csv","delivery_windows.csv"):
            check(r["files_sha256"][name] == m["files_sha256"][name], "file manifest mismatch")
        offered = folder/"offered_windows.csv"
        check(sha256(offered) == r["files_sha256"]["offered_windows.csv"], "offered CSV hash mismatch")
        # Delivery outcomes are retrospective and not even parsed by the forecasting workflow.
        with offered.open(newline="") as f:
            reader = csv.DictReader(f)
            check(tuple(reader.fieldnames or ()) == OFFERED_COLUMNS, "offered schema mismatch")
            rows = list(reader)
        start_mono = m["scheduled_start_monotonic"]
        check(len(rows) == 120, "offered count mismatch")
        windows = {}
        for i, raw in enumerate(rows):
            check(raw["run_id"] == run and raw["scenario"] == scenario and raw["seed"] == str(seed)
                  and raw["window_index"] == str(i), "row identity/order mismatch")
            check(raw["window_start_s"] == str(i*STEP) and raw["window_end_s"] == str((i+1)*STEP),
                  "nominal window mismatch")
            a,b,available = (number(raw[x]) for x in ("scheduled_start_monotonic","scheduled_end_monotonic","available_monotonic"))
            check(equal_time(a, start_mono+i*STEP) and equal_time(b, start_mono+(i+1)*STEP), "monotonic axis mismatch")
            value = number(raw["offered_bps"])
            check(raw["observation_status"] == "VALID" and finite_nonnegative(value)
                  and available is not None and available >= b
                  and raw["h1_status"] == raw["h2_status"] == "VALID", "invalid persisted observation")
            windows[i] = {"run_id":run, "index":i, "end_monotonic":b, "available_monotonic":available,
                          "status":"VALID", "offered_bps":value}
        out.append({"run_id":run,"partition":split,"scenario":scenario,"seed":seed,
                    "start_monotonic":start_mono,"windows":windows})
    return out


def telemetry_window(row):
    """Adapt a live offered_rows() record to the same causal feature schema.
    Preserve invalid/missing states and availability; receiver fields are ignored.
    """
    return {"run_id":row["run_id"],"index":row["window_index"],
            "end_monotonic":row["scheduled_end_monotonic"],
            "available_monotonic":row.get("available_monotonic"),
            "status":row["observation_status"],"offered_bps":row.get("offered_bps")}


def target_indices(issue_s):
    check(type(issue_s) is int and issue_s >= STEP and issue_s % STEP == 0, "non-grid issue time")
    end = issue_s + HORIZON
    return end//STEP-1, end-STEP, end


def issue_features(run_id, start, issue_s, windows):
    """Use only six preceding guarded windows, fully available by nominal issue.
    Pure function usable with incrementally collected telemetry; no target access.
    """
    target, target_start, target_end = target_indices(issue_s)
    issue = start+issue_s
    base = dict(run_id=run_id, issue_s=issue_s, issue_monotonic=issue,
                target_index=target, target_start_s=target_start, target_end_s=target_end,
                target_end_monotonic=start+target_end, units="bps")
    anchor = issue_s//STEP-1-GUARD
    if anchor-HISTORY+1 < 0:
        return dict(base,status="UNAVAILABLE",reason="INSUFFICIENT_HISTORY")
    rates, available_times, end_times = [], [], []
    for i in range(anchor,anchor-HISTORY,-1):
        row = windows.get(i)
        if row is None:
            return dict(base,status="UNAVAILABLE",reason="MISSING_HISTORY")
        if row.get("run_id") != run_id or row.get("index") != i or not equal_time(row.get("end_monotonic"),start+(i+1)*STEP):
            return dict(base,status="UNAVAILABLE",reason="HISTORY_IDENTITY_OR_TIMING")
        avail = row.get("available_monotonic")
        if not finite_nonnegative(avail) or avail < row["end_monotonic"] or avail > issue:
            return dict(base,status="UNAVAILABLE",reason="HISTORY_NOT_AVAILABLE")
        if row.get("status") != "VALID" or not finite_nonnegative(row.get("offered_bps")):
            return dict(base,status="UNAVAILABLE",reason="INVALID_HISTORY")
        rates.append(float(row["offered_bps"]))
        available_times.append(avail)
        end_times.append(row["end_monotonic"])
    vector = rates + [sum(rates[:3])/3,sum(rates)/6]
    return dict(base,status="VALID",reason=None,features=dict(zip(FEATURES,vector)),
                history_window_indices=list(range(anchor,anchor-HISTORY,-1)),
                feature_latest_end_monotonic=max(end_times),feature_latest_available_monotonic=max(available_times))


def build_dataset(run):
    """Offline only: join each issue to the completed target with explicit exclusions."""
    n = len(run["windows"])
    split = run["partition"]
    check(split in ("train","tune","calibration"), "final targets prohibited")
    rows, audit = [], []
    for k in range(1,n+1):
        f = issue_features(run["run_id"],run["start_monotonic"],k*STEP,run["windows"])
        detail = dict(run_id=run["run_id"],partition=split,scenario=run["scenario"],seed=run["seed"],
                      issue_s=f["issue_s"],target_start_s=f["target_start_s"],target_end_s=f["target_end_s"],
                      target_index=f["target_index"],issue_monotonic=f["issue_monotonic"],
                      target_end_monotonic=f["target_end_monotonic"])
        if f["target_index"] >= n:
            reason = "TARGET_OUTSIDE_RUN"
        elif f["status"] != "VALID":
            reason = f["reason"]
        else:
            target = run["windows"].get(f["target_index"])
            reason = None
            if (target is None or target.get("run_id") != run["run_id"] or target.get("index") != f["target_index"]
                or target.get("status") != "VALID" or not finite_nonnegative(target.get("offered_bps"))
                or not equal_time(target.get("end_monotonic"),f["target_end_monotonic"])
                or not finite_nonnegative(target.get("available_monotonic"))
                or target["available_monotonic"] < f["target_end_monotonic"]):
                reason = "INVALID_OR_MISSING_TARGET"
        audit.append(dict(detail,status="ELIGIBLE" if reason is None else "EXCLUDED",reason=reason))
        if reason is None:
            rows.append(dict(detail,**f["features"], target_bps=target["offered_bps"],
                             target_available_monotonic=target["available_monotonic"],
                             feature_latest_end_monotonic=f["feature_latest_end_monotonic"],
                             feature_latest_available_monotonic=f["feature_latest_available_monotonic"]))
    return rows,audit


def metrics(actual,predicted):
    a,p = np.asarray(actual,dtype=float),np.asarray(predicted,dtype=float)
    check(a.ndim == p.ndim == 1 and len(a)==len(p)>0 and np.isfinite(a).all() and np.isfinite(p).all()
          and (a>=0).all() and (p>=0).all(),"invalid scoring arrays")
    delta = a-p
    return {"eligible":len(a),"scored":len(a),"missing_predictions":0,
            "mae_bps":float(np.mean(np.abs(delta))),"rmse_bps":float(np.sqrt(np.mean(delta**2)))}


def array(rows):
    return np.asarray([[r[x] for x in FEATURES] for r in rows],dtype=float)


def fit_select(train,tune,config):
    x_train,y_train = array(train),np.asarray([r["target_bps"] for r in train])
    x_tune,y_tune = array(tune),np.asarray([r["target_bps"] for r in tune])
    records=[]
    for w in config["moving_average_candidates"]:
        records.append(dict(model="moving_average",parameters={"window":w},**metrics(y_tune,x_tune[:,:w].mean(axis=1))))
    ma = min(records,key=lambda r:r["mae_bps"])["parameters"]["window"]
    best = None
    for params in config["random_forest_candidates"]:
        rf = RandomForestRegressor(**params,random_state=config["random_state"],n_jobs=1)
        rf.fit(x_train,y_train)
        record = dict(model="random_forest",parameters=params,**metrics(y_tune,rf.predict(x_tune)))
        records.append(record)
        if best is None or record["mae_bps"] < best[0]["mae_bps"]:
            best = record,rf
    return ma,best[1],best[0]["parameters"],records


def points(model,ma,rf,x):
    if model == "persistence":
        result=x[:,0]
    elif model == "moving_average":
        result=x[:,:ma].mean(axis=1)
    elif model == "random_forest":
        result=rf.predict(x)
    else:
        raise ValueError("unknown model")
    check(np.isfinite(result).all() and (result>=0).all(),"invalid model output")
    return result


def fit_margin(actual,predicted,model,version,coverage=.9,min_n=30):
    a,p=np.asarray(actual,dtype=float),np.asarray(predicted,dtype=float)
    check(a.ndim == p.ndim == 1 and len(a)==len(p) and np.isfinite(a).all()
          and np.isfinite(p).all() and (a>=0).all() and (p>=0).all(),"invalid calibration arrays")
    check(0<coverage<1 and type(min_n) is int and min_n>0,"invalid calibration settings")
    n=len(a); rank=math.ceil((n+1)*coverage)
    record=dict(model=model,model_version=version,method="absolute_residual_order_statistic",
                nominal_coverage=coverage,minimum_samples=min_n,n=n,rank=rank,units="bps")
    if n<min_n or rank>n:
        return dict(record,status="UNAVAILABLE",reason="INSUFFICIENT_CALIBRATION",margin_bps=None)
    margin=float(np.sort(np.abs(a-p))[rank-1])
    return dict(record,status="VALID",reason=None,margin_bps=margin)


def interval(point,model,version,cal):
    base=dict(lower_bps=None,upper_bps=None,interval_status="UNAVAILABLE",interval_reason=None)
    if not finite_nonnegative(point):
        return dict(base,interval_reason="POINT_UNAVAILABLE")
    if not isinstance(cal,dict) or cal.get("model")!=model or cal.get("model_version")!=version or cal.get("units")!="bps":
        return dict(base,interval_reason="CALIBRATION_MISMATCH")
    try:
        n,minimum,c,rank=cal["n"],cal["minimum_samples"],cal["nominal_coverage"],cal["rank"]
        if (type(n) is not int or type(minimum) is not int or minimum<1 or n<minimum
            or not 0<c<1 or rank!=math.ceil((n+1)*c) or not 1<=rank<=n):
            return dict(base,interval_reason="INSUFFICIENT_OR_INVALID_CALIBRATION")
    except (KeyError,TypeError,ValueError,OverflowError):
        return dict(base,interval_reason="INVALID_CALIBRATION")
    margin=cal.get("margin_bps")
    if cal.get("status")!="VALID" or not finite_nonnegative(margin):
        return dict(base,interval_reason="INVALID_CALIBRATION")
    return dict(base,lower_bps=max(0.,point-margin),upper_bps=point+margin,interval_status="VALID")


def load_frozen(model_dir,calibration_dir):
    """Load only trusted local artifact after verifying its recorded digest and identities."""
    model_dir,calibration_dir=Path(model_dir),Path(calibration_dir)
    manifest=json.loads((model_dir/"model_manifest.json").read_text())
    check(manifest["workflow"]=="mininet_offered_bps_v1" and manifest["features"]==list(FEATURES)
          and manifest["dataset_manifest_sha256"]==DATASET_SHA256
          and manifest["final_test_accessed"] is False,"incompatible model manifest")
    check(sha256(model_dir/"random_forest.joblib")==manifest["random_forest_sha256"],"RF artifact hash mismatch")
    check(manifest["versions"]["random_forest"]==manifest["random_forest_sha256"],"RF version mismatch")
    common={k:manifest[k] for k in ("workflow","dataset_manifest_sha256","features","config_sha256")}
    check(manifest["moving_average_window"] in (3,6) and
          manifest["versions"]["persistence"]==digest_json(dict(common,model="persistence")) and
          manifest["versions"]["moving_average"]==digest_json(dict(common,model="moving_average",window=manifest["moving_average_window"])),
          "baseline version mismatch")
    rf=joblib.load(model_dir/"random_forest.joblib")  # trusted, locally produced file only
    check(isinstance(rf,RandomForestRegressor) and rf.n_features_in_==len(FEATURES),"invalid RF model")
    cal=json.loads((calibration_dir/"calibration_manifest.json").read_text())
    check(cal["model_manifest_sha256"]==sha256(model_dir/"model_manifest.json")
          and cal["final_test_accessed"] is False,"calibration identity mismatch")
    check(set(cal["records"])==set(MODELS),"calibration inventory mismatch")
    return manifest,rf,cal["records"]


def issue_forecasts(run_id,start,issue_s,windows,manifest,rf,calibrations):
    """Integration entrypoint for replay/live telemetry: consumes only offered history."""
    f=issue_features(run_id,start,issue_s,windows)
    base={k:v for k,v in f.items() if k not in ("features","status","reason","history_window_indices")}
    result=[]
    for model in MODELS:
        version=manifest["versions"].get(model)
        point=None; reason=f["reason"]
        if f["status"]=="VALID":
            if not version or (model=="random_forest" and rf is None):
                reason="MODEL_UNAVAILABLE"
            else:
                x=np.asarray([[f["features"][name] for name in FEATURES]])
                point=float(points(model,manifest["moving_average_window"],rf,x)[0])
        result.append(dict(base,model=model,model_version=version,point_bps=point,
                           point_status="VALID" if point is not None else "UNAVAILABLE",point_reason=reason,
                           **interval(point,model,version,calibrations.get(model))))
    return result
