#!/usr/bin/env python3
"""Build development datasets, select Mininet models, calibrate and replay their inference."""
from __future__ import annotations
import csv
import json
import platform
import sys
from collections import Counter
from pathlib import Path

import joblib
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import sklearn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"src"))
from sdn_fyp.mininet_forecasting import (
    ALLOCATION, DATASET_SHA256, FEATURES, MODELS, STEP, HORIZON,
    array, build_dataset, check, digest_json, fit_margin, fit_select,
    interval, issue_forecasts, load_development, load_frozen, metrics,
    points, read_config, sha256
)


def write_json(path,value):
    with path.open("x") as f:
        json.dump(value,f,indent=2,allow_nan=False)
        f.write("\n")


def write_csv(path,rows):
    check(bool(rows),f"empty CSV: {path}")
    fields=list(dict.fromkeys(k for row in rows for k in row))
    with path.open("x",newline="") as f:
        writer=csv.DictWriter(f,fields)
        writer.writeheader()
        writer.writerows(rows)


def run(root):
    root=Path(root)
    config_path=root/"configs/mininet_models.json"
    cfg=read_config(config_path)
    raw=root/"data/raw/mininet/telemetry_dev_v1"
    proc=root/"data/processed/mininet_v1"
    model_dir=root/"artifacts/models/mininet_v1"
    cal_dir=root/"artifacts/calibration/mininet_v1"
    report=root/"reports/offline/mininet_models_v1"
    dirs=(proc,model_dir,cal_dir,report)
    check(not any(p.exists() for p in dirs),"preserve existing Mininet development outputs")
    runs=load_development(raw,cfg["dataset_manifest_sha256"])
    splits={k:[] for k in ("train","tune","calibration")}
    audit=[]; counts=[]
    for r in runs:
        rows,excluded=build_dataset(r)
        splits[r["partition"]].extend(rows)
        audit.extend(excluded)
        counts.append(dict(run_id=r["run_id"],partition=r["partition"],scenario=r["scenario"],
                           scheduled_issues=len(excluded),eligible=len(rows),
                           reasons=dict(Counter(x["reason"] or "ELIGIBLE" for x in excluded))))
    check(all(len(v)>0 for v in splits.values()),"empty eligible partition")
    keys={k:{(r["run_id"],r["target_index"]) for r in rows} for k,rows in splits.items()}
    check(all(len(keys[k])==len(v) for k,v in splits.items()) and
          sum(len(s) for s in keys.values())==len(set.union(*keys.values())),
          "overlapping/duplicated targets")
    check(all(r["feature_latest_available_monotonic"]<=r["issue_monotonic"] and
              r["feature_latest_end_monotonic"]<=r["issue_monotonic"] and
              r["target_end_s"]-r["issue_s"]==HORIZON
              for rows in splits.values() for r in rows),"noncausal feature/target")
    print("Eligible supervised windows:",{k:len(v) for k,v in splits.items()})
    ma,rf,params,candidates=fit_select(splits["train"],splits["tune"],cfg)
    # All model choices frozen before the calibration targets are scored.
    for p in dirs:
        p.mkdir(parents=True,exist_ok=False)
    for k,rows in splits.items():
        write_csv(proc/f"{k}_features.csv",rows)
    write_csv(proc/"feature_audit.csv",audit)
    dataset=dict(workflow=cfg["workflow"],source_manifest_sha256=sha256(raw/"development_dataset_manifest.json"),
                 sampling_seconds=STEP,horizon_seconds=HORIZON,feature_names=list(FEATURES),
                 feature_contract="six contiguous guarded windows ending at or before issue-5s, available by issue",
                 counts=counts,split_rows={k:len(v) for k,v in splits.items()},
                 final_test_accessed=False,files={p.name:sha256(p) for p in sorted(proc.iterdir())})
    write_json(proc/"dataset_manifest.json",dataset)
    joblib.dump(rf,model_dir/"random_forest.joblib",compress=3)
    rf_sha=sha256(model_dir/"random_forest.joblib")
    common=dict(workflow=cfg["workflow"],dataset_manifest_sha256=DATASET_SHA256,features=list(FEATURES),
                config_sha256=sha256(config_path))
    versions={"persistence":digest_json(dict(common,model="persistence")),
              "moving_average":digest_json(dict(common,model="moving_average",window=ma)),
              "random_forest":rf_sha}
    model_manifest=dict(common,versions=versions,moving_average_window=ma,random_forest_parameters=params,
                        random_forest_sha256=rf_sha,random_state=cfg["random_state"],
                        training_rows=len(splits["train"]),tuning_rows=len(splits["tune"]),
                        processed_manifest_sha256=sha256(proc/"dataset_manifest.json"),
                        selection_metric="tune_mae_bps",refit_after_selection=False,
                        final_test_accessed=False,python=platform.python_version(),numpy=np.__version__,
                        sklearn=sklearn.__version__,joblib=joblib.__version__)
    write_json(model_dir/"model_manifest.json",model_manifest)
    write_csv(report/"tuning_candidates.csv",
              [dict(r,parameters=json.dumps(r["parameters"],sort_keys=True)) for r in candidates])
    cal_rows=splits["calibration"]
    y_cal=[r["target_bps"] for r in cal_rows]; x_cal=array(cal_rows)
    cal_records={}
    for model in MODELS:
        p=points(model,ma,rf,x_cal)
        cal_records[model]=dict(fit_margin(y_cal,p,model,versions[model],cfg["nominal_coverage"],
                                          cfg["minimum_calibration_samples"]),
                                calibration_run_ids=[r["run_id"] for r in runs if r["partition"]=="calibration"],
                                calibration_span_s=[min(r["target_start_s"] for r in cal_rows),
                                                    max(r["target_end_s"] for r in cal_rows)])
        check(cal_records[model]["status"]=="VALID","calibration inadequate")
    cal_manifest=dict(workflow=cfg["workflow"],model_manifest_sha256=sha256(model_dir/"model_manifest.json"),
                      processed_manifest_sha256=sha256(proc/"dataset_manifest.json"),
                      records=cal_records,final_test_accessed=False,model_refit=False)
    write_json(cal_dir/"calibration_manifest.json",cal_manifest)
    loaded,loaded_rf,loaded_cal=load_frozen(model_dir,cal_dir)
    check(np.array_equal(rf.predict(x_cal),loaded_rf.predict(x_cal)),"RF reload mismatch")

    # Replay actual issue grid using only OFFERED telemetry whose availability is no later than the issue.
    # Forecast issuance CSV deliberately has no actual targets or retrospective receiver measurements.
    forecasts=[]; scored=[]; by_key={}
    for r in runs:
        if r["partition"]=="train":
            continue  # no in-sample forecast performance claimed
        for k in range(1,len(r["windows"])+1):
            t=k*STEP
            issue=r["start_monotonic"]+t
            available={i:w for i,w in r["windows"].items() if w["available_monotonic"]<=issue}
            for f in issue_forecasts(r["run_id"],r["start_monotonic"],t,available,loaded,loaded_rf,loaded_cal if r["partition"]=="calibration" else {}):
                f.update(partition=r["partition"],scenario=r["scenario"],seed=r["seed"],
                         issuance_mode="offline_causal_replay")
                forecasts.append(f)
                by_key[(f["run_id"],f["issue_s"],f["model"])]=f
    point_scores=[]; interval_scores=[]
    for partition in ("tune","calibration"):
        rows=splits[partition]
        for model in MODELS:
            predictions=[]
            for row in rows:
                f=by_key[(row["run_id"],row["issue_s"],model)]
                check(f["point_status"]=="VALID" and f["target_index"]==row["target_index"]
                      and f["model_version"]==versions[model],"common eligible forecast missing")
                # Intervals are calibrated later: tuning intervals must not be scored as available at tuning time.
                result = interval(f["point_bps"],model,versions[model],cal_records[model]) if partition=="calibration" else {}
                scored.append(dict(run_id=row["run_id"],partition=partition,scenario=row["scenario"],
                                   model=model,model_version=versions[model],issue_s=row["issue_s"],
                                   target_start_s=row["target_start_s"],target_end_s=row["target_end_s"],
                                   target_available_monotonic=row["target_available_monotonic"],
                                   actual_bps=row["target_bps"],point_bps=f["point_bps"],**result))
                predictions.append(f["point_bps"])
            point_scores.append(dict(partition=partition,model=model,**metrics([r["target_bps"] for r in rows],predictions)))
            if partition=="calibration":
                for regime in ("all","variable","bursty"):
                    subset=[r for r in scored if r["partition"]==partition and r["model"]==model
                            and (regime=="all" or r["scenario"]==regime)]
                    valid=[r for r in subset if r["interval_status"]=="VALID"]
                    covered=sum(r["lower_bps"]<=r["actual_bps"]<=r["upper_bps"] for r in valid)
                    interval_scores.append(dict(partition=partition,model=model,scenario=regime,eligible=len(subset),
                        scored=len(valid),covered=covered,empirical_coverage=covered/len(valid) if valid else None,
                        mean_width_bps=float(np.mean([r["upper_bps"]-r["lower_bps"] for r in valid])) if valid else None))
    # For tune -- no calibration intervals existed at tune time; export no bounds.
    for f in forecasts:
        if f["partition"]=="tune":
            f.update(lower_bps=None,upper_bps=None,interval_status="UNAVAILABLE",interval_reason="NOT_CALIBRATED_AT_TUNING")
        elif f["partition"]=="calibration":
            # Calibration replay uses fitted-on-same-sample margins retrospectively, never a controller claim.
            f["issuance_mode"]="offline_causal_point_replay_retrospective_calibration_interval"
    write_csv(report/"forecast_issuance.csv",forecasts)
    write_csv(report/"scored_forecasts.csv",scored)
    write_csv(report/"point_metrics.csv",point_scores)
    write_csv(report/"calibration_metrics.csv",interval_scores)
    fig,ax=plt.subplots(figsize=(9,4.5))
    selected=[r for r in point_scores if r["partition"]=="tune"]
    ax.bar([r["model"] for r in selected],[r["mae_bps"]/1e6 for r in selected])
    ax.set_ylabel("MAE (Mbit/s)")
    ax.set_title("Mininet tuning partition — common windows, not final test")
    fig.tight_layout(); fig.savefig(report/"01_tune_mae.png",dpi=150); plt.close(fig)
    fig,ax=plt.subplots(figsize=(10,4.5))
    rf_run=[r for r in scored if r["run_id"]=="telemetry_dev_006" and r["model"]=="random_forest"]
    ax.plot([r["target_end_s"] for r in rf_run],[r["actual_bps"]/1e6 for r in rf_run],label="Actual",linewidth=1)
    ax.plot([r["target_end_s"] for r in rf_run],[r["point_bps"]/1e6 for r in rf_run],label="RF",linewidth=1)
    ax.fill_between([r["target_end_s"] for r in rf_run],[r["lower_bps"]/1e6 for r in rf_run],
                    [r["upper_bps"]/1e6 for r in rf_run],alpha=.2,label="Same-sample calibrated interval")
    ax.set(xlabel="Target window end (s)",ylabel="Offered load (Mbit/s)",
           title="Bursty calibration run — descriptive only")
    ax.legend();fig.tight_layout();fig.savefig(report/"02_calibration_intervals.png",dpi=150);plt.close(fig)
    summary=dict(scope="development only; tune selection and same-sample calibration diagnostics; NOT final test",
                 split_rows=dataset["split_rows"],per_run=counts,selected_ma=ma,selected_rf=params,
                 point_scores=point_scores,interval_scores=interval_scores,
                 calibration_records=cal_records,final_test_accessed=False,model_refit=False,
                 processed_manifest_sha256=sha256(proc/"dataset_manifest.json"),
                 model_manifest_sha256=sha256(model_dir/"model_manifest.json"),
                 calibration_manifest_sha256=sha256(cal_dir/"calibration_manifest.json"),
                 files={p.name:sha256(p) for p in sorted(report.iterdir())})
    write_json(report/"summary.json",summary)
    print(json.dumps(summary,indent=2,allow_nan=False))
    print("MININET_MODEL_DEVELOPMENT_OK")
    return summary


if __name__=="__main__":
    run(ROOT)
