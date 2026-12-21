#!/usr/bin/env python3
"""Read-only audit of Mininet development feature, model and calibration artifacts."""
import csv
import json
import math
import sys
from pathlib import Path

import numpy as np
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"src"))
from sdn_fyp.mininet_forecasting import (MODELS,FEATURES,array,build_dataset,check,
    fit_margin,interval,load_development,load_frozen,metrics,points,read_config,sha256)


def read_csv(path):
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


def compare_csv(path,expected):
    saved=read_csv(path)
    check(len(saved)==len(expected),f"row count mismatch: {path}")
    for row,exp in zip(saved,expected):
        check(row=={k:"" if v is None else str(v) for k,v in exp.items()},f"record mismatch: {path}")


def audit(root):
    root=Path(root)
    cfg=read_config(root/"configs/mininet_models.json")
    proc=root/"data/processed/mininet_v1"; model=root/"artifacts/models/mininet_v1"
    cal=root/"artifacts/calibration/mininet_v1"; report=root/"reports/offline/mininet_models_v1"
    ds=json.loads((proc/"dataset_manifest.json").read_text())
    summary=json.loads((report/"summary.json").read_text())
    for key,path in (("processed_manifest_sha256",proc/"dataset_manifest.json"),
                     ("model_manifest_sha256",model/"model_manifest.json"),
                     ("calibration_manifest_sha256",cal/"calibration_manifest.json")):
        check(sha256(path)==summary[key],f"manifest mismatch: {path}")
    for folder,manifest,manifest_name in ((proc,ds,"dataset_manifest.json"),(report,summary,"summary.json")):
        check(set(manifest["files"])=={p.name for p in folder.iterdir() if p.is_file() and p.name!=manifest_name},
              "file inventory mismatch")
        for name,digest in manifest["files"].items():
            check(sha256(folder/name)==digest,f"file hash mismatch: {name}")
    check(ds["final_test_accessed"] is False and summary["final_test_accessed"] is False,"unexpected final scope")
    check(ds["source_manifest_sha256"]==cfg["dataset_manifest_sha256"],"source manifest mismatch")
    runs=load_development(root/"data/raw/mininet/telemetry_dev_v1",cfg["dataset_manifest_sha256"])
    splits={p:[] for p in ("train","tune","calibration")}; events=[]
    for r in runs:
        rows,log=build_dataset(r);splits[r["partition"]].extend(rows);events.extend(log)
    for p,rows in splits.items():
        compare_csv(proc/f"{p}_features.csv",rows)
        check(len(rows)==ds["split_rows"][p]==summary["split_rows"][p],"partition count mismatch")
    compare_csv(proc/"feature_audit.csv",events)
    manifest,rf,calibrations=load_frozen(model,cal)
    check(manifest["processed_manifest_sha256"]==sha256(proc/"dataset_manifest.json") and
          manifest["config_sha256"]==sha256(root/"configs/mininet_models.json") and
          manifest["training_rows"]==len(splits["train"]) and manifest["tuning_rows"]==len(splits["tune"]),
          "model training provenance mismatch")
    saved=read_csv(report/"scored_forecasts.csv")
    for p in ("tune","calibration"):
        rows=splits[p]; y=[r["target_bps"] for r in rows];x=array(rows)
        for method in MODELS:
            pred=points(method,manifest["moving_average_window"],rf,x)
            m=metrics(y,pred)
            logged=next(s for s in summary["point_scores"] if s["partition"]==p and s["model"]==method)
            check(all(math.isclose(m[k],logged[k],rel_tol=1e-12) for k in m),"score mismatch")
            s=[r for r in saved if r["partition"]==p and r["model"]==method]
            check(len(s)==len(rows),"scored count mismatch")
            for row,point,rec in zip(rows,pred,s):
                check(rec["run_id"]==row["run_id"] and int(rec["issue_s"])==row["issue_s"]
                    and int(rec["target_end_s"])==row["target_end_s"]
                    and rec["model_version"]==manifest["versions"][method]
                    and math.isclose(float(rec["actual_bps"]),row["target_bps"],rel_tol=1e-12)
                    and math.isclose(float(rec["point_bps"]),point,rel_tol=1e-12),"forecast alignment mismatch")
            if p=="calibration":
                recomputed=fit_margin(y,pred,method,manifest["versions"][method],
                                     cfg["nominal_coverage"],cfg["minimum_calibration_samples"])
                c=calibrations[method]
                check(all(c[k]==v for k,v in recomputed.items()),"calibration residual margin mismatch")
                for point,rec in zip(pred,s):
                    bounds=interval(float(point),method,manifest["versions"][method],c)
                    check(rec["interval_status"]==bounds["interval_status"]=="VALID" and
                          math.isclose(float(rec["lower_bps"]),bounds["lower_bps"],rel_tol=1e-12)
                          and math.isclose(float(rec["upper_bps"]),bounds["upper_bps"],rel_tol=1e-12),
                          "interval mismatch")
                for regime in ("all","variable","bursty"):
                    subset=[rec for rec in s if regime=="all" or rec["scenario"]==regime]
                    coverage=sum(float(rec["lower_bps"])<=float(rec["actual_bps"])<=float(rec["upper_bps"]) for rec in subset)
                    width=float(np.mean([float(rec["upper_bps"])-float(rec["lower_bps"]) for rec in subset]))
                    logged_interval=next(x for x in summary["interval_scores"] if x["model"]==method and x["scenario"]==regime)
                    check(logged_interval["eligible"]==logged_interval["scored"]==len(subset) and
                          logged_interval["covered"]==coverage and
                          math.isclose(logged_interval["empirical_coverage"],coverage/len(subset),rel_tol=1e-12) and
                          math.isclose(logged_interval["mean_width_bps"],width,rel_tol=1e-12),"coverage/width mismatch")
            print(f"PASS {p} {method}: {m['scored']} scored, MAE={m['mae_bps']:.2f} bps, RMSE={m['rmse_bps']:.2f} bps")
    print("Dataset manifest:",sha256(proc/"dataset_manifest.json"))
    print("Model manifest:",sha256(model/"model_manifest.json"))
    print("Calibration manifest:",sha256(cal/"calibration_manifest.json"))
    print("MININET_MODEL_ARTIFACTS_VERIFIED")

if __name__=="__main__":
    audit(ROOT)
