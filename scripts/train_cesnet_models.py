"""Prompt 09: fit on train; select and compare on tune only."""
from __future__ import annotations
import json
import platform
import shutil
import sys
import tempfile
from pathlib import Path
from time import perf_counter

import joblib
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import sklearn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/"src"))
from sdn_fyp.data import ARCHIVE_SHA256,SPLIT_SHA256,LIMITS,sha256,validate_frozen_split
from sdn_fyp.features import FEATURES,validate_rows,validate_spec
from sdn_fyp.models import VERSION,MODELS,fit_rf,predict,validate_settings,load_frozen
from sdn_fyp.evaluation import metrics,choose_complete,forecast_table

EXPECTED = {"train":57990,"tune":14572}
STAMPS = ["issue_time","target_start","target_end","latest_feature_time"]
CONTEXT = ["dataset_id","run_id","split","target_id",*STAMPS,"eligible","target_value"]


def read_development(directory: Path, metadata: dict, name: str) -> pd.DataFrame:
    if name not in EXPECTED:
        raise ValueError("Model development may access train and tune only")
    filename = f"{name}_features.csv"
    info = metadata["files"][filename]
    path = directory/filename
    if sha256(path) != info["sha256"] or info["rows"] != EXPECTED[name]:
        raise ValueError("Feature data checksum/count mismatch")
    rows = pd.read_csv(path,parse_dates=STAMPS,float_precision="round_trip")
    if len(rows) != EXPECTED[name] or not set(CONTEXT+list(FEATURES)) <= set(rows):
        raise ValueError("Unexpected development feature schema/count")
    if (not rows["dataset_id"].eq("cesnet_agg23_v1").all() or
        not rows["run_id"].eq("offline_cesnet").all() or not rows["split"].eq(name).all() or
        not rows["eligible"].eq(True).all()):
        raise ValueError("Unexpected source, split or eligibility")
    if not rows["target_id"].eq("cesnet_agg23_v1:"+rows.target_end.dt.strftime("%Y-%m-%dT%H:%M:%S")).all():
        raise ValueError("Invalid target ID")
    i = 0 if name=="train" else 1
    validate_rows(rows,pd.Timestamp(LIMITS[i]),pd.Timestamp(LIMITS[i+1]))
    return rows


def timed_prediction(frame, name, **kw):
    t = perf_counter()
    values = predict(frame,name,**kw)
    return values,perf_counter()-t


def make_plots(tune: pd.DataFrame, preds: dict, scores: list[dict], output: Path):
    # Fixed first 720 tuning targets: not chosen for visual advantage.
    n = min(720,len(tune))
    fig,ax=plt.subplots(figsize=(11,4.7))
    ax.plot(tune.target_end.iloc[:n],tune.target_value.iloc[:n]/1e9,label="Actual",color="black",lw=1.2)
    for name,values in preds.items():
        ax.plot(tune.target_end.iloc[:n],values[:n]/1e9,label=name,lw=.9,alpha=.8)
    ax.set(title="Tuning predictions – first 720 eligible targets",ylabel="Traffic (GB per minute)",xlabel="Source label (timezone unconfirmed)")
    ax.legend(ncol=2);fig.autofmt_xdate();fig.tight_layout();fig.savefig(output/"01_tune_predictions.png",dpi=160);plt.close(fig)
    fig,axes=plt.subplots(3,1,figsize=(10,7),sharex=True)
    for ax,(name,values) in zip(axes,preds.items()):
        ax.plot(tune.target_end,(tune.target_value.to_numpy()-values)/1e9,lw=.6)
        ax.axhline(0,color="black",lw=.6);ax.set_ylabel("GB");ax.set_title(name,loc="left",fontsize=10)
    axes[-1].set_xlabel("Source label (timezone unconfirmed)");fig.suptitle("Tuning residuals (actual − forecast)")
    fig.autofmt_xdate();fig.tight_layout();fig.savefig(output/"02_tune_residuals.png",dpi=160);plt.close(fig)
    fig,ax=plt.subplots(figsize=(8,4.5)); x=np.arange(len(scores))
    ax.bar(x-.18,[s["mae_bytes"]/1e9 for s in scores],.36,label="MAE")
    ax.bar(x+.18,[s["rmse_bytes"]/1e9 for s in scores],.36,label="RMSE")
    ax.set_xticks(x,[s["model"] for s in scores]);ax.set(ylabel="Error (GB per minute)",title="Development tuning comparison (not final test)")
    ax.legend();fig.tight_layout();fig.savefig(output/"03_tune_comparison.png",dpi=160);plt.close(fig)


def run(root: Path):
    data=root/"data/processed/cesnet_v1"
    artifact=root/"artifacts/models/cesnet_v1"
    report=root/"reports/offline/cesnet_models_v1"
    if artifact.exists() or report.exists():
        raise FileExistsError("Preserve existing model/report; do not overwrite")
    manifest_path=data/"dataset_manifest.json"
    manifest=json.loads(manifest_path.read_text())
    feature_path=root/"configs/cesnet_features.json"
    split_path=root/"configs/cesnet_split.json"
    model_path=root/"configs/cesnet_models.json"
    if (manifest["schema_version"]!=1 or manifest["dataset_id"]!="cesnet_agg23_v1" or manifest["archive_sha256"]!=ARCHIVE_SHA256 or
        manifest["split_config_sha256"]!=SPLIT_SHA256 or sha256(split_path)!=SPLIT_SHA256 or
        manifest["feature_spec_sha256"]!=sha256(feature_path) or manifest["feature_columns"]!=list(FEATURES)
        or manifest["forecast_horizon_seconds"]!=60 or manifest["sampling_seconds"]!=60 or
        manifest["target_unit"]!="bytes" or manifest["target_column"]!="target_value"):
        raise ValueError("Incompatible preprocessing provenance")
    frozen_split = json.loads(split_path.read_text())
    validate_frozen_split(frozen_split)
    if manifest["splits"] != frozen_split["partitions"] or any(
        manifest["counts"][name]["eligible"] != n for name,n in EXPECTED.items()
    ):
        raise ValueError("Preprocessing partition metadata mismatch")
    validate_spec(json.loads(feature_path.read_text()))
    for name in ("src/sdn_fyp/data.py","src/sdn_fyp/features.py","scripts/preprocess_cesnet.py"):
        if manifest["source_files_sha256"][name]!=sha256(root/name):
            raise ValueError("Preprocessing source revision mismatch")
    cfg=json.loads(model_path.read_text());validate_settings(cfg)
    train=read_development(data,manifest,"train")
    tune=read_development(data,manifest,"tune")
    if set(train.target_id)&set(tune.target_id) or train.target_end.max()>=tune.target_end.min():
        raise ValueError("Train/tuning overlap")
    y=tune.target_value.to_numpy()
    candidates=[]
    def measure(model,order,values,params,fit_seconds,predict_seconds):
        score=metrics(y,{model:values})[0]
        row={**score,"order":order,"settings":params,"fit_seconds":fit_seconds,"predict_seconds":predict_seconds}
        candidates.append(row);return row
    p,pt=timed_prediction(tune,"persistence")
    pers=measure("persistence",0,p,{"lag":0},0.0,pt)
    if pers["missing_predictions"] or not np.isfinite(pers["mae_bytes"]):
        raise ValueError("Invalid persistence baseline")
    ma_rows=[];ma_preds={}
    for i,w in enumerate(cfg["ma_windows"]):
        a,elapsed=timed_prediction(tune,"moving_average",window=w)
        ma_preds[i]=a
        ma_rows.append(measure("moving_average",i,a,{"window":w},0.0,elapsed))
    best_ma=choose_complete(ma_rows)
    rf_rows=[];best_rf=None;previous_best=None;best_pred=None
    for i,param in enumerate(cfg["rf_candidates"]):
        print(f"Fitting Random Forest candidate {i+1}/{len(cfg['rf_candidates'])}",flush=True)
        t=perf_counter();model=fit_rf(train,param,cfg["rf_seed"],cfg["rf_n_jobs"]);ft=perf_counter()-t
        r,elapsed=timed_prediction(tune,"random_forest",rf=model)
        result=measure("random_forest",i,r,param,ft,elapsed)
        rf_rows.append(result)
        print(f"Candidate {i+1} fit completed in {ft:.2f} s; tuning MAE (bytes): {result['mae_bytes']}",flush=True)
        try: choice=choose_complete(rf_rows)
        except ValueError: continue
        if choice is result:
            best_rf=model;previous_best=result;best_pred=r.copy()
    best=choose_complete(rf_rows)
    if previous_best is not best or best_rf is None:
        raise RuntimeError("Model selection state inconsistent")
    preds={"persistence":p,"moving_average":ma_preds[best_ma["order"]],"random_forest":best_pred}
    scores=metrics(y,preds)
    if any(s["missing_predictions"] or s["scored"]!=len(tune) for s in scores):
        raise ValueError("Incomplete final comparison; no frozen model")
    for s,selected in zip(scores,[pers,best_ma,best]):
        s.update({"fit_seconds":selected["fit_seconds"],"predict_seconds":selected["predict_seconds"]})
    artifact.parent.mkdir(parents=True,exist_ok=True);report.parent.mkdir(parents=True,exist_ok=True)
    a=Path(tempfile.mkdtemp(prefix=".cesnet_models_",dir=artifact.parent))
    b=Path(tempfile.mkdtemp(prefix=".cesnet_dev_",dir=report.parent))
    moved=False; complete=False
    try:
        joblib.dump(best_rf,a/"random_forest.joblib",compress=3)
        w=best_ma["settings"]["window"]
        (a/"baseline_config.json").write_text(json.dumps({"persistence":"lag_0","moving_average_window":w},indent=2)+"\n")
        versions={"python":platform.python_version(),"numpy":np.__version__,"pandas":pd.__version__,"scikit_learn":sklearn.__version__,"joblib":joblib.__version__,"matplotlib":matplotlib.__version__}
        mm={"schema_version":1,"model_version":VERSION,"source":"CESNET-AGG23","dataset_id":"cesnet_agg23_v1",
            "dataset_manifest_sha256":sha256(manifest_path),"feature_spec_sha256":sha256(feature_path),
            "model_config_sha256":sha256(model_path),"split_config_sha256":sha256(split_path),
            "input_hashes":{name:manifest["files"][f"{name}_features.csv"]["sha256"] for name in EXPECTED},
            "source_files_sha256":{name:sha256(root/name) for name in ["src/sdn_fyp/models.py","src/sdn_fyp/evaluation.py","scripts/train_cesnet_models.py"]},
            "feature_columns":list(FEATURES),"sampling_seconds":60,"forecast_horizon_seconds":60,"target_unit":"bytes",
            "training_bounds":manifest["splits"]["train"],"tuning_bounds":manifest["splits"]["tune"],
            "train_rows":len(train),"tune_rows":len(tune),"holdout_accessed":False,"refit_after_selection":False,
            "selection_metric":cfg["selection_metric"],"tie_break":cfg["tie_break"],"selected_ma_window":w,
            "selected_rf":best["settings"],"rf_seed":cfg["rf_seed"],"rf_n_jobs":cfg["rf_n_jobs"],
            "software_versions":versions,"artifacts":{name:sha256(a/name) for name in ["random_forest.joblib","baseline_config.json"]}}
        (a/"model_manifest.json").write_text(json.dumps(mm,indent=2)+"\n")
        _,wr,rf=load_frozen(a)
        if wr!=w or not np.array_equal(predict(tune,"random_forest",rf=rf),best_pred):
            # Parallel RF summation may differ by a few floating-point ulps.
            if wr!=w or not np.allclose(predict(tune,"random_forest",rf=rf),best_pred,rtol=1e-13,atol=1e-6):
                raise ValueError("Saved model round-trip mismatch")
        forecast_table(tune,preds,VERSION).to_csv(b/"tune_forecasts.csv",index=False,float_format="%.17g")
        pd.DataFrame(scores).to_csv(b/"tune_metrics.csv",index=False)
        pd.DataFrame([{**c,"settings":json.dumps(c["settings"],sort_keys=True)} for c in candidates]).to_csv(b/"tuning_candidates.csv",index=False)
        make_plots(tune,preds,scores,b)
        summary={"evaluation_scope":"tune only; selected on same tuning split, not final test","model_version":VERSION,
                 "train_rows":len(train),"tune_rows":len(tune),"selected_ma_window":w,"selected_rf":best["settings"],
                 "scores":scores,"candidate_count":len(candidates),"calibration_or_test_targets_read":False,
                 "model_manifest_sha256":sha256(a/"model_manifest.json"),
                 "files":{f.name:sha256(f) for f in sorted(b.iterdir())}}
        (b/"summary.json").write_text(json.dumps(summary,indent=2)+"\n")
        if artifact.exists() or report.exists():
            raise FileExistsError("Preserve existing outputs")
        a.rename(artifact);moved=True
        b.rename(report);complete=True
    finally:
        if a.exists(): shutil.rmtree(a)
        if b.exists(): shutil.rmtree(b)
        if moved and not complete: shutil.rmtree(artifact)
    print(json.dumps(summary,indent=2))
    print("Model manifest:",artifact/"model_manifest.json")
    print("Development reports:",report)
    print("CESNET_MODEL_DEVELOPMENT_OK")

if __name__=="__main__":
    run(ROOT)
