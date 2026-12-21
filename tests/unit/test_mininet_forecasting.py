"""Synthetic acceptance tests (not measurements from the guest)."""
import csv
import importlib.util
import json
from pathlib import Path
from unittest.mock import patch

import numpy as np
import unittest
from tempfile import TemporaryDirectory

from sdn_fyp import mininet_forecasting as mf
from sdn_fyp.telemetry import OFFERED_COLUMNS

ROOT=Path(__file__).resolve().parents[2]
START=1000.0

def run_fixture(run="r",split="train",n=120,start=START):
    windows={i:dict(run_id=run,index=i,end_monotonic=start+(i+1)*5,
                    available_monotonic=start+(i+1)*5+.03,status="VALID",
                    offered_bps=float((i%9+1)*1_000_000)) for i in range(n)}
    return dict(run_id=run,partition=split,scenario="variable",seed=201,start_monotonic=start,windows=windows)
























def synthetic_root(tmp_path):
    """Build only synthetic input fixture in pytest temp directory."""
    root=tmp_path/"data/raw/mininet/telemetry_dev_v1"
    recs=[]
    for i,(run,split,scenario,seed) in enumerate(mf.ALLOCATION):
        folder=root/"development"/run;folder.mkdir(parents=True)
        start=1000+i*700
        with (folder/"offered_windows.csv").open("w",newline="") as f:
            writer=csv.DictWriter(f,OFFERED_COLUMNS);writer.writeheader()
            for k in range(120):
                writer.writerow(dict(run_id=run,scenario=scenario,seed=seed,window_index=k,
                    window_start_s=k*5,window_end_s=(k+1)*5,
                    scheduled_start_monotonic=start+k*5,scheduled_end_monotonic=start+(k+1)*5,
                    available_monotonic=start+(k+1)*5+.02,h1_status="VALID",h2_status="VALID",
                    observation_status="VALID",offered_bps=(1+(k*17+i)%9)*1e6))
        hashes={"offered_windows.csv":mf.sha256(folder/"offered_windows.csv"),"delivery_windows.csv":"0"*64}
        sh=mf.digest_json([run,seed])
        manifest=dict(run_id=run,scenario=scenario,seed=seed,purpose="development",status="PASS",
            cleanup={"status":"PASS","errors":[]},final_data_accessed=False,expected_windows=120,
            valid_offered_windows=120,invalid_offered_windows=0,delivery_rows=240,recorded_boundaries=121,
            start_utc=f"2026-12-17T{i*2:02}:00:00+00:00",end_utc=f"2026-12-17T{i*2:02}:11:00+00:00",
            scheduled_start_monotonic=start,schedule_sha256=sh,files_sha256=hashes)
        (folder/"telemetry_manifest.json").write_text(json.dumps(manifest))
        recs.append(dict(run_id=run,partition=split,scenario=scenario,seed=seed,valid_windows=120,
             delivery_rows=240,schedule_sha256=sh,manifest_sha256=mf.sha256(folder/"telemetry_manifest.json"),
             files_sha256=hashes))
    path=root/"development_dataset_manifest.json"
    path.write_text(json.dumps(dict(dataset="mininet_telemetry_dev_v1",sampling_seconds=5,
        forecast_horizon_seconds=30,total_valid_windows=720,total_delivery_rows=1440,final_test_accessed=False,runs=recs)))
    return root,mf.sha256(path)

class MininetForecastTests(unittest.TestCase):
    def test_live_telemetry_adapter(self):
        row={"run_id":"r","window_index":3,"scheduled_end_monotonic":1020.0,
             "available_monotonic":1020.03,"observation_status":"INVALID",
             "offered_bps":None,"receiver_payload_bps":123}
        converted=mf.telemetry_window(row)
        self.assertEqual(converted["status"],"INVALID")
        self.assertIsNone(converted["offered_bps"])
        self.assertNotIn("receiver_payload_bps",converted)

    def test_srs_target_example(self):
        assert mf.target_indices(60)==(17,85,90)

    def test_off_grid_rejected(self):
        for issue in [0,1,61,60.1,True]:
            with unittest.TestCase().assertRaises(ValueError):
                mf.target_indices(issue)

    def test_history_guard(self):
        r=run_fixture()
        f=mf.issue_features("r",START,60,r["windows"])
        assert f["status"]=="VALID"
        assert f["history_window_indices"]==[10,9,8,7,6,5]
        assert f["feature_latest_end_monotonic"]==1055
        assert f["feature_latest_available_monotonic"]<=1060

    def test_future_mutation_invariance(self):
        r=run_fixture()
        before=mf.issue_features("r",START,60,r["windows"])
        for i,w in r["windows"].items():
            if i>=11:
                w["offered_bps"]=999999999.
        after=mf.issue_features("r",START,60,r["windows"])
        assert before==after

    def test_future_timestamp_rejected(self):
        r=run_fixture();r["windows"][10]["available_monotonic"]=1060.001
        assert mf.issue_features("r",START,60,r["windows"])["reason"]=="HISTORY_NOT_AVAILABLE"

    def test_invalid_history_not_bridged(self):
        r=run_fixture();r["windows"][9]["status"]="INVALID"
        assert mf.issue_features("r",START,60,r["windows"])["reason"]=="INVALID_HISTORY"

    def test_missing_history_not_bridged(self):
        r=run_fixture();del r["windows"][9]
        assert mf.issue_features("r",START,60,r["windows"])["reason"]=="MISSING_HISTORY"

    def test_cross_run_rejected(self):
        r=run_fixture();r["windows"][10]["run_id"]="another"
        assert mf.issue_features("r",START,60,r["windows"])["reason"]=="HISTORY_IDENTITY_OR_TIMING"

    def test_warmup(self):
        r=run_fixture()
        assert mf.issue_features("r",START,30,r["windows"])["reason"]=="INSUFFICIENT_HISTORY"
        assert mf.issue_features("r",START,35,r["windows"])["status"]=="VALID"

    def test_accountability(self):
        r=run_fixture()
        features,audit=mf.build_dataset(r)
        assert len(audit)==120 and len(features)==108
        assert sum(a["reason"]=="TARGET_OUTSIDE_RUN" for a in audit)==6
        assert sum(a["reason"]=="INSUFFICIENT_HISTORY" for a in audit)==6
        assert min(x["issue_s"] for x in features)==35
        assert max(x["target_end_s"] for x in features)==600
        assert all(x["target_end_s"]-x["issue_s"]==30 for x in features)

    def test_invalid_target_excluded(self):
        r=run_fixture();r["windows"][17]["status"]="INVALID"
        rows,audit=mf.build_dataset(r)
        assert next(a for a in audit if a["issue_s"]==60)["reason"]=="INVALID_OR_MISSING_TARGET"
        assert not any(r["issue_s"]==60 for r in rows)

    def test_final_split_rejected(self):
        with unittest.TestCase().assertRaises(ValueError):
            mf.build_dataset(run_fixture(split="test"))

    def test_srs_baselines(self):
        x=np.array([[8e6,7e6,6e6,5e6,4e6,3e6,7e6,5.5e6]])
        assert mf.points("persistence",3,None,x)[0]==8e6
        assert mf.points("moving_average",3,None,x)[0]==7e6

    def test_metrics(self):
        z=mf.metrics([1e6,3e6],[2e6,2e6])
        assert z["mae_bps"]==z["rmse_bps"]==1e6 and z["scored"]==2

    def test_order_statistic(self):
        y=np.arange(1,101,dtype=float);p=np.zeros(100)
        c=mf.fit_margin(y,p,"rf","v",.9,30)
        assert c["rank"]==91 and c["margin_bps"]==91

    def test_srs_bounds(self):
        c=mf.fit_margin(np.full(30,9.5e6),np.full(30,8e6),"rf","v")
        assert mf.interval(8e6,"rf","v",c)["lower_bps"]==6.5e6
        assert mf.interval(8e6,"rf","v",c)["upper_bps"]==9.5e6

    def test_nonnegative_lower_bound(self):
        c=mf.fit_margin(np.full(30,2e6),np.zeros(30),"rf","v")
        assert mf.interval(1e6,"rf","v",c)["lower_bps"]==0

    def test_inadequate_calibration(self):
        c=mf.fit_margin([5],[3],"rf","v")
        assert c["status"]=="UNAVAILABLE" and mf.interval(4,"rf","v",c)["interval_status"]=="UNAVAILABLE"

    def test_version_mismatch(self):
        c=mf.fit_margin(np.ones(30),np.ones(30),"rf","v")
        assert mf.interval(1,"rf","wrong",c)["interval_reason"]=="CALIBRATION_MISMATCH"

    def test_malformed_rank(self):
        c=mf.fit_margin(np.ones(30),np.ones(30),"rf","v")
        c["rank"]=1
        assert mf.interval(1,"rf","v",c)["interval_status"]=="UNAVAILABLE"

    def test_invalid_point(self):
        assert mf.interval(None,"rf","v",{})["interval_reason"]=="POINT_UNAVAILABLE"

    def test_unavailable_forecast(self):
        r=run_fixture()
        f=mf.issue_forecasts("r",START,5,r["windows"],{"versions":{}},None,{})
        assert len(f)==3 and all(x["point_status"]=="UNAVAILABLE" and x["interval_status"]=="UNAVAILABLE" for x in f)

    def test_missing_rf(self):
        r=run_fixture()
        f=mf.issue_forecasts("r",START,60,r["windows"],{"versions":dict.fromkeys(mf.MODELS,"v"),
            "moving_average_window":3},None,{})
        assert f[2]["point_reason"]=="MODEL_UNAVAILABLE" and all(x["target_end_s"]==90 for x in f)

    def test_pinned_manifest_rejection(self):
        with TemporaryDirectory() as directory:
            tmp_path=Path(directory)
            root,digest=synthetic_root(tmp_path)
            with unittest.TestCase().assertRaisesRegex(ValueError,"manifest hash"):
                mf.load_development(root)

    def test_csv_hash_rejection(self):
        with TemporaryDirectory() as directory:
            tmp_path=Path(directory)
            root,digest=synthetic_root(tmp_path)
            f=root/"development/telemetry_dev_001/offered_windows.csv"
            f.write_text(f.read_text()+"\n")
            with unittest.TestCase().assertRaisesRegex(ValueError,"offered CSV hash"):
                mf.load_development(root,digest)

    def test_allocation_and_no_delivery_access(self):
        with TemporaryDirectory() as directory:
            tmp_path=Path(directory)
            root,digest=synthetic_root(tmp_path)
            runs=mf.load_development(root,digest)
            assert len(runs)==6 and sum(len(r["windows"]) for r in runs)==720
            assert [r["partition"] for r in runs]==["train","train","tune","tune","calibration","calibration"]

    def test_end_to_end_synthetic(self):
        with TemporaryDirectory() as directory:
            tmp_path=Path(directory)
            raw,digest=synthetic_root(tmp_path)
            cfg=json.loads((ROOT/"configs/mininet_models.json").read_text())
            cfg["dataset_manifest_sha256"]=digest
            (tmp_path/"configs").mkdir()
            (tmp_path/"configs/mininet_models.json").write_text(json.dumps(cfg))
            spec=importlib.util.spec_from_file_location("train_mf_test",ROOT/"scripts/train_mininet_models.py")
            mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)
            with patch.object(mf,"DATASET_SHA256",digest),patch.object(mod,"DATASET_SHA256",digest):
                s=mod.run(tmp_path)
                assert s["split_rows"]=={"train":216,"tune":216,"calibration":216}
                assert all(x["scored"]==216 for x in s["point_scores"])
                assert len(s["calibration_records"])==3 and not s["final_test_accessed"]
                p=tmp_path/"reports/offline/mininet_models_v1/forecast_issuance.csv"
                with p.open() as f:
                    rows=list(csv.DictReader(f))
                assert len(rows)==4*120*3 and "actual_bps" not in rows[0]
                assert all(r["interval_status"]=="UNAVAILABLE" for r in rows if r["partition"]=="tune")
                audit_spec=importlib.util.spec_from_file_location("audit_mf_test",ROOT/"scripts/audit_mininet_models.py")
                audit_mod=importlib.util.module_from_spec(audit_spec);audit_spec.loader.exec_module(audit_mod)
                audit_mod.audit(tmp_path)
                target=tmp_path/"reports/offline/mininet_models_v1/point_metrics.csv"
                old=target.read_text()
                target.write_text(old+"\n")
                with unittest.TestCase().assertRaisesRegex(ValueError,"file hash mismatch"):
                    audit_mod.audit(tmp_path)
                target.write_text(old)
                with unittest.TestCase().assertRaisesRegex(ValueError,"preserve"):
                    mod.run(tmp_path)
