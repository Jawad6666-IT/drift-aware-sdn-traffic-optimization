"""Prompt 10. Use frozen point predictors and calibration only; never open test."""
from __future__ import annotations
import json
from pathlib import Path
import shutil
import sys
import tempfile

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"src"))
from sdn_fyp.calibration import (METHOD, ModelIdentity, CalibrationRecord, calibrate,
                                 interval, interval_metrics)
from sdn_fyp.data import ARCHIVE_SHA256,SPLIT_SHA256,LIMITS,sha256,validate_frozen_split
from sdn_fyp.features import FEATURES,validate_rows,validate_spec
from sdn_fyp.models import MODELS,VERSION,load_frozen,predict,validate_settings

MODEL_SHA="99f8ccf6ce8cc9cba5b6a883b3ec8631d02601093ee30e04d86edfb7a238ae4c"
N_CAL=14571
STAMPS=["issue_time","target_start","target_end","latest_feature_time"]
EXPECTED_CONFIG={"schema_version":1,"dataset_id":"cesnet_agg23_v1","calibration_split":"calibration",
                 "method":METHOD,"coverage":.90,"min_calibration_n":30,"lower_bound":"clip_at_zero",
                 "frozen_model_version":VERSION}


def read_calibration(root, model_manifest):
    data=root/"data/processed/cesnet_v1"
    config=root/"configs"
    path=data/"dataset_manifest.json"
    d=json.loads(path.read_text())
    if (sha256(path)!=model_manifest["dataset_manifest_sha256"] or d["archive_sha256"]!=ARCHIVE_SHA256
            or d["dataset_id"]!="cesnet_agg23_v1" or d["schema_version"]!=1
            or d["feature_columns"]!=list(FEATURES) or d["target_unit"]!="bytes"
            or d["sampling_seconds"]!=60 or d["forecast_horizon_seconds"]!=60
            or d["target_column"]!="target_value"):
        raise ValueError("Dataset/model provenance mismatch")
    if (sha256(config/"cesnet_split.json")!=SPLIT_SHA256 or
            model_manifest["split_config_sha256"]!=SPLIT_SHA256 or d["split_config_sha256"]!=SPLIT_SHA256):
        raise ValueError("Split checksum mismatch")
    split=json.loads((config/"cesnet_split.json").read_text())
    validate_frozen_split(split)
    feat=config/"cesnet_features.json"
    if sha256(feat)!=d["feature_spec_sha256"] or sha256(feat)!=model_manifest["feature_spec_sha256"]:
        raise ValueError("Feature specification checksum mismatch")
    validate_spec(json.loads(feat.read_text()))
    if d["splits"]!=split["partitions"] or any(model_manifest[k]!=d["splits"][s] for k,s in (("training_bounds","train"),("tuning_bounds","tune"))):
        raise ValueError("Partition metadata mismatch")
    for name,digest in {**d["source_files_sha256"],**model_manifest["source_files_sha256"]}.items():
        if sha256(root/name)!=digest:
            raise ValueError("Source checksum mismatch")
    mc=config/"cesnet_models.json"
    if sha256(mc)!=model_manifest["model_config_sha256"]:
        raise ValueError("Model config checksum mismatch")
    validate_settings(json.loads(mc.read_text()))
    if model_manifest["refit_after_selection"] is not False:
        raise ValueError("Model was refitted")
    info=d["files"]["calibration_features.csv"]
    p=data/"calibration_features.csv"
    if (info["rows"]!=N_CAL or d["counts"]["calibration"]["eligible"]!=N_CAL or sha256(p)!=info["sha256"]
            or ("calibration" in model_manifest["input_hashes"] and model_manifest["input_hashes"]["calibration"]!=info["sha256"])):
        raise ValueError("Calibration count/checksum mismatch")
    f=pd.read_csv(p,parse_dates=STAMPS,float_precision="round_trip")
    if len(f)!=N_CAL or not f["split"].eq("calibration").all() or not f["eligible"].eq(True).all():
        raise ValueError("Unexpected calibration partition")
    if (not f["dataset_id"].eq("cesnet_agg23_v1").all()
            or not f["run_id"].eq("offline_cesnet").all()
            or not f["target_id"].eq("cesnet_agg23_v1:"+f.target_end.dt.strftime("%Y-%m-%dT%H:%M:%S")).all()):
        raise ValueError("Calibration target identity mismatch")
    validate_rows(f,pd.Timestamp(LIMITS[2]),pd.Timestamp(LIMITS[3]))
    return f,info["sha256"]


def plots(table, metrics, out):
    fig,axes=plt.subplots(3,1,figsize=(11,9),sharex=True)
    for ax,(name,g) in zip(axes,table.groupby("model",sort=False)):
        g=g.iloc[:360]
        ax.fill_between(g.target_end,g.lower/1e9,g.upper/1e9,alpha=.24,label="90% nominal interval")
        ax.plot(g.target_end,g.target_value/1e9,color="black",lw=.8,label="Actual")
        ax.plot(g.target_end,g.prediction/1e9,lw=.8,label="Forecast")
        ax.set_title(name,loc="left");ax.set_ylabel("GB/min");ax.legend(loc="upper right",fontsize=8)
    axes[-1].set_xlabel("Source label (timezone unconfirmed)")
    fig.suptitle("Calibration diagnostics only – first 360 eligible targets")
    fig.autofmt_xdate();fig.tight_layout();fig.savefig(out/"01_calibration_intervals.png",dpi=150);plt.close(fig)
    fig,axes=plt.subplots(1,2,figsize=(10,4.2))
    names=[s["model"] for s in metrics]
    axes[0].bar(names,[s["empirical_coverage"]*100 for s in metrics]);axes[0].axhline(90,ls="--",color="black")
    axes[0].set_ylabel("Coverage (%)");axes[0].set_ylim(0,100)
    axes[1].bar(names,[s["mean_width"]/1e9 for s in metrics]);axes[1].set_ylabel("Mean width (GB/min)")
    for ax in axes: ax.tick_params(axis="x",rotation=20)
    fig.suptitle("Same-calibration-sample diagnostics (not held-out coverage)")
    fig.tight_layout();fig.savefig(out/"02_calibration_comparison.png",dpi=150);plt.close(fig)


def run(root: Path):
    point=root/"artifacts/models/cesnet_v1"
    art=root/"artifacts/calibration/cesnet_v1"
    rep=root/"reports/offline/cesnet_intervals_v1"
    if art.exists() or rep.exists():
        raise FileExistsError("Preserve prior calibration artifacts/reports")
    if sha256(point/"model_manifest.json")!=MODEL_SHA:
        raise ValueError("Frozen model manifest differs from verified Prompt 09")
    m,w,rf=load_frozen(point)
    setting=root/"configs/cesnet_intervals.json"
    cfg=json.loads(setting.read_text())
    if cfg!=EXPECTED_CONFIG:
        raise ValueError("Unexpected interval settings")
    f,cal_sha=read_calibration(root,m)
    y=f.target_value.to_numpy(float)
    records={};tables=[];scores=[]
    base=["dataset_id","run_id","split","target_id",*STAMPS,"target_value"]
    for name in MODELS:
        ident=ModelIdentity("cesnet_agg23_v1",name,VERSION,MODEL_SHA,m["feature_spec_sha256"],"bytes",60,60)
        p=predict(f,name,window=w,rf=rf)
        rec=calibrate(ident,f.target_end,y,p,split="calibration",coverage=cfg["coverage"],
                      min_calibration_n=cfg["min_calibration_n"])
        if rec.status!="valid":
            raise ValueError(f"Calibration unavailable for {name}: {rec.reason}")
        records[name]=rec.to_dict()
        if CalibrationRecord.from_dict(records[name])!=rec:
            raise ValueError("Calibration record roundtrip failed")
        bounds=[interval(v,ident,rec) for v in p]
        tab=f[base].copy()
        tab["model"]=name;tab["model_version"]=VERSION;tab["target_unit"]="bytes"
        tab["prediction"]=p;tab["residual"]=y-p
        tab["absolute_residual"]=np.abs(y-p)
        tab["method"]=METHOD;tab["coverage_target"]=cfg["coverage"];tab["margin"]=rec.margin
        tab["lower"]=[b.lower for b in bounds];tab["upper"]=[b.upper for b in bounds]
        tab["interval_status"]=[b.status for b in bounds];tab["interval_reason"]=[b.reason for b in bounds]
        tab["covered"]=tab["interval_status"].eq("valid")&(tab.lower<=y)&(y<=tab.upper)
        tab["width"]=tab.upper-tab.lower
        score=interval_metrics(y,tab.lower,tab.upper)
        scores.append({"model":name,"nominal_coverage":rec.coverage,"rank":rec.rank,"margin_bytes":rec.margin,
                       "valid_calibration_n":rec.valid_n,**score})
        tables.append(tab)
    table=pd.concat(tables,ignore_index=True)
    art.parent.mkdir(parents=True,exist_ok=True);rep.parent.mkdir(parents=True,exist_ok=True)
    a=Path(tempfile.mkdtemp(prefix=".calibration_",dir=art.parent))
    b=Path(tempfile.mkdtemp(prefix=".calibration_",dir=rep.parent))
    moved=False;complete=False
    try:
        for name,record in records.items():
            (a/f"{name}.json").write_text(json.dumps(record,indent=2,allow_nan=False)+"\n")
        manifest={"schema_version":1,"dataset_id":"cesnet_agg23_v1","model_version":VERSION,"method":METHOD,
                  "model_manifest_sha256":MODEL_SHA,"feature_spec_sha256":m["feature_spec_sha256"],
                  "dataset_manifest_sha256":m["dataset_manifest_sha256"],"calibration_features_sha256":cal_sha,
                  "split_config_sha256":SPLIT_SHA256,"calibration_config_sha256":sha256(setting),
                  "source_files_sha256":{n:sha256(root/n) for n in
                                          ("src/sdn_fyp/calibration.py","scripts/calibrate_cesnet.py")},
                  "calibration_split":"calibration","calibration_bounds":json.loads((root/"configs/cesnet_split.json").read_text())["partitions"]["calibration"],
                  "calibration_rows":len(f),"coverage_target":cfg["coverage"],"min_calibration_n":cfg["min_calibration_n"],
                  "test_targets_read":False,"model_refit":False,"records":{n:sha256(a/n) for n in sorted(f"{name}.json" for name in records)}}
        (a/"calibration_manifest.json").write_text(json.dumps(manifest,indent=2,allow_nan=False)+"\n")
        table.to_csv(b/"calibration_intervals.csv",index=False,float_format="%.17g")
        pd.DataFrame(scores).to_csv(b/"calibration_metrics.csv",index=False)
        plots(table,scores,b)
        summary={"evaluation_scope":"same calibration sample; descriptive diagnostics, NOT held-out performance",
                 "model_version":VERSION,"calibration_rows":len(f),"coverage_target":cfg["coverage"],
                 "test_targets_read":False,"model_refit":False,"scores":scores,
                 "calibration_manifest_sha256":sha256(a/"calibration_manifest.json"),
                 "files":{p.name:sha256(p) for p in sorted(b.iterdir())}}
        (b/"summary.json").write_text(json.dumps(summary,indent=2,allow_nan=False)+"\n")
        if art.exists() or rep.exists(): raise FileExistsError("Preserve prior outputs")
        a.rename(art);moved=True;b.rename(rep);complete=True
    finally:
        if a.exists(): shutil.rmtree(a)
        if b.exists(): shutil.rmtree(b)
        if moved and not complete: shutil.rmtree(art)
    print(json.dumps(summary,indent=2))
    print("Calibration manifest:",art/"calibration_manifest.json")
    print("Calibration reports:",rep)
    print("CESNET_CALIBRATION_OK")


if __name__=="__main__":
    run(ROOT)
