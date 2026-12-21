"""Synthetic-only tests: real CESNET and its final test data are never opened."""
from __future__ import annotations
from dataclasses import replace
import importlib.util
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from sdn_fyp.calibration import (ModelIdentity, CalibrationRecord, calibrate, interval,
                                 interval_metrics, order_rank, coverage_by_regime)
from sdn_fyp.data import ARCHIVE_SHA256,SPLIT_SHA256,LIMITS,sha256
from sdn_fyp.features import FEATURES,build_rows
from sdn_fyp.models import VERSION,MODELS

ROOT=Path(__file__).resolve().parents[2]

def module(name):
    spec=importlib.util.spec_from_file_location(name,ROOT/"scripts"/f"{name}.py")
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m

caldriver=module("calibrate_cesnet")
traindriver=module("train_cesnet_models")
IDENT=ModelIdentity("synthetic_mininet","random_forest","point_v1","a"*64,"b"*64,"Mbps",5,30)

def record(n=40,margin=1.5,coverage=.9,minimum=30):
    t=pd.date_range("2023-01-01",periods=n,freq="5s")
    return calibrate(IDENT,t,np.full(n,8+margin),np.full(n,8.),split="calibration",
                     coverage=coverage,min_calibration_n=minimum)


class TestCalibration(unittest.TestCase):
    def test_exact_finite_sample_rank(self):
        self.assertEqual(order_rank(14571,.9),13115)
        self.assertEqual(order_rank(9,.9),9)
        self.assertEqual(order_rank(8,.9),9)
        self.assertEqual(order_rank(49,.9),45)
        with self.assertRaises(ValueError): order_rank(10,1.)

    def test_srs_acceptance_bounds(self):
        result=interval(8.,IDENT,record())
        self.assertEqual((result.lower,result.upper,result.status),(6.5,9.5,"valid"))

    def test_known_order_statistic(self):
        t=pd.date_range("2023-01-01",periods=9,freq="5s")
        r=calibrate(IDENT,t,np.arange(1,10),np.zeros(9),split="calibration",
                    coverage=.8,min_calibration_n=1)
        self.assertEqual((r.rank,r.margin),(8,8.))

    def test_clipping_and_zero_margin(self):
        r=interval(.5,IDENT,record())
        self.assertEqual((r.lower,r.upper),(0.,2.))
        r=interval(0.,IDENT,record(margin=0))
        self.assertEqual((r.lower,r.upper),(0.,0.))

    def test_insufficient_and_infeasible(self):
        self.assertEqual(interval(8,IDENT,record(29)).reason,"insufficient_calibration")
        r=record(n=3,coverage=.99,minimum=1)
        self.assertEqual(interval(8,IDENT,r).reason,"infeasible_rank")
        self.assertIsNone(r.margin)

    def test_mismatched_model_source_horizon(self):
        r=record()
        for k,v in (("model_version","other"),("dataset_id","cesnet"),("forecast_horizon_seconds",60),
                    ("model_name","persistence"),("feature_spec_sha256","c"*64),("target_unit","bytes")):
            self.assertEqual(interval(8,replace(IDENT,**{k:v}),r).reason,"model_identity_mismatch")

    def test_unavailable_point_and_missing_calibration(self):
        for v in (None,-1,np.inf,np.nan,"x"):
            result=interval(v,IDENT,record())
            self.assertEqual((result.status,result.reason),("unavailable","invalid_forecast"))
            self.assertIsNone(result.lower)
        self.assertEqual(interval(8,IDENT,None).reason,"missing_calibration_record")

    def test_bad_record_and_overflow(self):
        for r in (replace(record(),margin=-1),replace(record(),rank=1),replace(record(),coverage=1.0)):
            self.assertEqual(interval(8,IDENT,r).reason,"invalid_calibration_record")
        self.assertEqual(interval(1.7e308,IDENT,replace(record(),margin=1.7e308)).reason,"invalid_bounds")

    def test_invalid_pairs_and_denominator(self):
        t=pd.date_range("2023-01-01",periods=40,freq="5s")
        y=np.ones(40);p=np.full(40,2.);y[0]=np.nan;p[1]=-1
        r=calibrate(IDENT,t,y,p,split="calibration")
        self.assertEqual((r.valid_n,r.invalid_n,r.margin),(38,2,1.))
        m=interval_metrics([0,2,3,4,np.nan],[0,1,1,np.nan,0],[0,2,2,6,3])
        self.assertEqual((m["scored"],m["covered"],m["missing_or_invalid_intervals"],m["invalid_actuals"]),(3,2,1,1))
        self.assertAlmostEqual(m["empirical_coverage"],2/3)
        self.assertEqual(m["mean_width"],2/3)

    def test_missing_pairs_and_empty_diagnostic(self):
        r=calibrate(IDENT,[],[],[],split="calibration")
        self.assertEqual(r.status,"unavailable")
        self.assertIsNone(interval_metrics([1],[np.nan],[np.nan])["empirical_coverage"])
        self.assertIsNone(interval_metrics([1],[np.nan],[np.nan])["mean_width"])

    def test_chronology_and_split(self):
        t=pd.date_range("2023-01-01",periods=3,freq="5s")
        for dates,split in ((t,"test"),(t,"train"),(t,"tune"),(t[::-1],"calibration"),
                            ([t[0],t[0],t[1]],"calibration")):
            with self.assertRaises(ValueError):
                calibrate(IDENT,dates,[1,2,3],[1,2,3],split=split)

    def test_roundtrip(self):
        r=record()
        self.assertEqual(CalibrationRecord.from_dict(json.loads(json.dumps(r.to_dict()))),r)

    def test_regime_metrics(self):
        m=coverage_by_regime([1,2,3,4],[0,1,4,3],[1,2,5,4],["stable","stable","shifted","shifted"])
        self.assertEqual(m["stable"]["empirical_coverage"],1.)
        self.assertEqual(m["shifted"]["empirical_coverage"],.5)

    def test_full_synthetic_pipeline(self):
        # Real training and calibration drivers, synthetic numbers/counts only.
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            sources=("configs/cesnet_features.json","configs/cesnet_split.json","configs/cesnet_models.json",
                     "configs/cesnet_intervals.json","src/sdn_fyp/data.py","src/sdn_fyp/features.py",
                     "src/sdn_fyp/models.py","src/sdn_fyp/evaluation.py","src/sdn_fyp/calibration.py",
                     "scripts/preprocess_cesnet.py","scripts/train_cesnet_models.py","scripts/calibrate_cesnet.py")
            for name in sources:
                dest=root/name;dest.parent.mkdir(parents=True,exist_ok=True);shutil.copy(ROOT/name,dest)
            data=root/"data/processed/cesnet_v1";data.mkdir(parents=True)
            sizes={"train":96,"tune":48,"calibration":42};files={};counts={}
            for j,(name,n) in enumerate(sizes.items()):
                t=pd.date_range(LIMITS[j],periods=n+6,freq="min")
                x=np.arange(n+6,dtype=float)
                frame,_=build_rows(pd.DataFrame({"bytes":1e9*(10+2*np.sin(x/5)+x/80),
                                                 "observation_status":"observed"},index=t),name)
                fn=f"{name}_features.csv"
                frame.to_csv(data/fn,index=False,float_format="%.17g")
                files[fn]={"rows":n,"sha256":sha256(data/fn)};counts[name]={"eligible":n}
            split=json.loads((root/"configs/cesnet_split.json").read_text())
            manifest={"schema_version":1,"dataset_id":"cesnet_agg23_v1","archive_sha256":ARCHIVE_SHA256,
                      "split_config_sha256":SPLIT_SHA256,"feature_spec_sha256":sha256(root/"configs/cesnet_features.json"),
                      "feature_columns":list(FEATURES),"forecast_horizon_seconds":60,"sampling_seconds":60,
                      "target_unit":"bytes","target_column":"target_value","splits":split["partitions"],
                      "counts":counts,"files":files,"source_files_sha256":{name:sha256(root/name) for name in
                      ("src/sdn_fyp/data.py","src/sdn_fyp/features.py","scripts/preprocess_cesnet.py")}}
            (data/"dataset_manifest.json").write_text(json.dumps(manifest))
            with patch.object(traindriver,"EXPECTED",{"train":96,"tune":48}):
                traindriver.run(root)
            # Calibration must work even if all train/tune/test numeric files are absent.
            for name in ("train","tune"): (data/f"{name}_features.csv").unlink()
            self.assertFalse((data/"test_features.csv").exists())
            point=root/"artifacts/models/cesnet_v1/model_manifest.json"
            original=sha256(point)
            with patch.object(caldriver,"MODEL_SHA",original),patch.object(caldriver,"N_CAL",42):
                caldriver.run(root)
                with self.assertRaises(FileExistsError): caldriver.run(root)
            self.assertEqual(sha256(point),original)
            art=root/"artifacts/calibration/cesnet_v1"
            rep=root/"reports/offline/cesnet_intervals_v1"
            m=json.loads((art/"calibration_manifest.json").read_text())
            s=json.loads((rep/"summary.json").read_text())
            self.assertFalse(m["test_targets_read"]);self.assertFalse(m["model_refit"])
            self.assertEqual(s["calibration_manifest_sha256"],sha256(art/"calibration_manifest.json"))
            for n,h in m["records"].items():
                self.assertEqual(sha256(art/n),h)
                self.assertEqual(CalibrationRecord.from_dict(json.loads((art/n).read_text())).valid_n,42)
            for n,h in s["files"].items():self.assertEqual(sha256(rep/n),h)
            tab=pd.read_csv(rep/"calibration_intervals.csv")
            self.assertEqual(len(tab),3*42)
            self.assertEqual(set(tab.model),set(MODELS))
            self.assertEqual(set(tab.split),{"calibration"})
            self.assertEqual(set(tab.interval_status),{"valid"})
            for score in s["scores"]:
                self.assertEqual(score["eligible"],42)
                self.assertEqual(score["scored"],42)
                self.assertGreaterEqual(score["empirical_coverage"],.9)
            with (data/"calibration_features.csv").open("a") as f:f.write("tampered")
            with self.assertRaisesRegex(ValueError,"checksum"):
                caldriver.read_calibration(root,json.loads(point.read_text()))


if __name__=="__main__":
    unittest.main(verbosity=2)
