"""Synthetic-only tests; no actual CESNET observations or protected targets read."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from sdn_fyp.data import ARCHIVE_SHA256, SPLIT_SHA256, LIMITS, sha256
from sdn_fyp.features import FEATURES, build_rows
from sdn_fyp.models import MODELS, VERSION, fit_rf, load_frozen, matrix, predict, validate_settings
from sdn_fyp.evaluation import choose_complete, forecast_table, metrics

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("train_cesnet_models", ROOT/"scripts/train_cesnet_models.py")
driver = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(driver)


def example(split="train", count=36):
    index = pd.date_range(LIMITS[0 if split=="train" else 1],periods=count+6,freq="min")
    x = np.arange(len(index),dtype=float)
    values = 1e9*(10 + 3*np.sin(x/4) + x/40)
    grid = pd.DataFrame({"bytes":values,"observation_status":"observed"},index=index)
    return build_rows(grid,split)[0]


class TestModels(unittest.TestCase):
    def test_baseline_formula(self):
        f=example()
        f.loc[0,list(FEATURES)]=[8,7,6,5,4,3,7,5.5]
        self.assertEqual(predict(f,"persistence")[0],8)
        self.assertEqual(predict(f,"moving_average",window=3)[0],7)
        self.assertEqual(predict(f,"moving_average",window=6)[0],5.5)
        with self.assertRaises(ValueError):
            predict(f,"moving_average",window=2)

    def test_matrix_no_target_leak(self):
        f=example(); a=matrix(f)
        f["target_value"]=1e20
        np.testing.assert_array_equal(a,matrix(f))

    def test_fit_reject_nontraining_data(self):
        with self.assertRaises(ValueError):
            fit_rf(example("tune"),{"n_estimators":2},42,1)

    def test_rf_predictions_ignore_target_column(self):
        f=example(); model=fit_rf(f,{"n_estimators":3,"max_depth":3},42,1)
        tune=example("tune"); a=predict(tune,"random_forest",rf=model)
        tune["target_value"]=1e20
        np.testing.assert_array_equal(a,predict(tune,"random_forest",rf=model))
        self.assertTrue(np.isfinite(a).all())

    def test_invalid_features(self):
        f=example(); f.loc[0,"lag_0"]=np.inf
        with self.assertRaises(ValueError):
            predict(f,"persistence")

    def test_metrics_known(self):
        result=metrics([1,3],{"a":np.array([2,1])})[0]
        self.assertEqual(result["mae_bytes"],1.5)
        self.assertAlmostEqual(result["rmse_bytes"],np.sqrt(2.5))
        self.assertEqual(result["scored"],2)

    def test_common_mask_and_missing_counts(self):
        result=metrics([1,2,3],{"a":[1,np.nan,5],"b":[0,3,-1]})
        self.assertEqual([x["scored"] for x in result],[1,1])
        self.assertEqual([x["missing_predictions"] for x in result],[1,1])
        self.assertEqual([x["mae_bytes"] for x in result],[0,1])

    def test_metrics_reject_wrong_shape(self):
        with self.assertRaises(ValueError):
            metrics([1,2],{"a":[1]})

    def test_candidate_tie_break_and_invalid(self):
        base={"eligible":2,"scored":2,"missing_predictions":0,"mae_bytes":3.0,"rmse_bytes":4.0}
        a={**base,"order":0}
        b={**base,"order":1,"rmse_bytes":3.5}
        c={**base,"order":2,"mae_bytes":0.0,"scored":1,"missing_predictions":1}
        self.assertIs(choose_complete([a,b,c]),b)
        self.assertIs(choose_complete([{**a,"order":2},a]),a)
        with self.assertRaises(ValueError):
            choose_complete([c])

    def test_forecast_identity_and_status(self):
        f=example("tune"); y=f.target_value.to_numpy()
        p=y.copy(); p[0]=np.nan
        tab=forecast_table(f,{"persistence":p,"moving_average":y+1},VERSION)
        self.assertEqual(len(tab),2*len(f))
        for name,group in tab.groupby("model"):
            self.assertListEqual(group.target_id.tolist(),f.target_id.tolist())
        self.assertEqual(tab.iloc[0].status,"invalid_prediction")
        self.assertEqual(tab.iloc[len(f)].residual,-1)

    def test_config_requires_frozen_settings(self):
        cfg=json.loads((ROOT/"configs/cesnet_models.json").read_text())
        validate_settings(cfg)
        cfg["selection_split"]="test"
        with self.assertRaises(ValueError):
            validate_settings(cfg)

    def test_forbid_protected_split(self):
        with self.assertRaises(ValueError):
            driver.read_development(Path("/does_not_exist"),{},"test")
        with self.assertRaises(ValueError):
            driver.read_development(Path("/does_not_exist"),{},"calibration")

    def test_read_development_hash_and_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)
            f=example("train")
            path=p/"train_features.csv"
            f.to_csv(path,index=False,float_format="%.17g")
            m={"files":{"train_features.csv":{"rows":len(f),"sha256":sha256(path)}}}
            with patch.object(driver,"EXPECTED",{"train":len(f),"tune":36}):
                self.assertEqual(len(driver.read_development(p,m,"train")),len(f))
                f.loc[0,"latest_feature_time"]=f.loc[0,"target_end"]
                f.to_csv(path,index=False,float_format="%.17g")
                with self.assertRaises(ValueError):
                    driver.read_development(p,m,"train")
                m["files"]["train_features.csv"]["sha256"]=sha256(path)
                with self.assertRaises(ValueError):
                    driver.read_development(p,m,"train")

    def test_full_synthetic_pipeline_and_tamper_guard(self):
        """Run actual driver on small synthetic train/tune fixture, patch counts ONLY.
        Calibration/test files deliberately do not exist.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            for name in ("configs/cesnet_features.json","configs/cesnet_split.json",
                         "configs/cesnet_models.json","src/sdn_fyp/data.py","src/sdn_fyp/features.py",
                         "src/sdn_fyp/models.py","src/sdn_fyp/evaluation.py",
                         "scripts/preprocess_cesnet.py","scripts/train_cesnet_models.py"):
                dest=root/name;dest.parent.mkdir(parents=True,exist_ok=True)
                shutil.copy(ROOT/name,dest)
            data=root/"data/processed/cesnet_v1";data.mkdir(parents=True)
            files={}; counts={}
            n={"train":96,"tune":48}
            for name,count in n.items():
                df=example(name,count)
                fn=f"{name}_features.csv";df.to_csv(data/fn,index=False,float_format="%.17g")
                files[fn]={"rows":count,"sha256":sha256(data/fn)}
                counts[name]={"eligible":count}
            split=json.loads((root/"configs/cesnet_split.json").read_text())
            manifest={"schema_version":1,"dataset_id":"cesnet_agg23_v1","archive_sha256":ARCHIVE_SHA256,
                      "split_config_sha256":SPLIT_SHA256,"feature_spec_sha256":sha256(root/"configs/cesnet_features.json"),
                      "feature_columns":list(FEATURES),"forecast_horizon_seconds":60,"sampling_seconds":60,
                      "target_unit":"bytes","target_column":"target_value","splits":split["partitions"],"counts":counts,"files":files,
                      "source_files_sha256":{name:sha256(root/name) for name in
                       ["src/sdn_fyp/data.py","src/sdn_fyp/features.py","scripts/preprocess_cesnet.py"]}}
            (data/"dataset_manifest.json").write_text(json.dumps(manifest))
            with patch.object(driver,"EXPECTED",n):
                driver.run(root)
                with self.assertRaises(FileExistsError):
                    driver.run(root)
            a=root/"artifacts/models/cesnet_v1";b=root/"reports/offline/cesnet_models_v1"
            saved,w,rf=load_frozen(a)
            self.assertIn(w,(3,6))
            self.assertFalse(saved["holdout_accessed"])
            summary=json.loads((b/"summary.json").read_text())
            self.assertFalse(summary["calibration_or_test_targets_read"])
            self.assertEqual(summary["candidate_count"],6)
            self.assertEqual(summary["model_manifest_sha256"],sha256(a/"model_manifest.json"))
            for name,digest in summary["files"].items():
                self.assertEqual(sha256(b/name),digest)
            table=pd.read_csv(b/"tune_forecasts.csv",float_precision="round_trip")
            self.assertEqual(len(table),3*n["tune"])
            self.assertSetEqual(set(table.model),set(MODELS))
            self.assertSetEqual(set(table.status),{"valid"})
            for name,group in table.groupby("model"):
                self.assertListEqual(group.target_id.tolist(),example("tune",n["tune"]).target_id.tolist())
            for score in summary["scores"]:
                self.assertEqual(score["scored"],n["tune"])
                self.assertEqual(score["missing_predictions"],0)
            with (a/"random_forest.joblib").open("ab") as f: f.write(b"tampered")
            with self.assertRaisesRegex(ValueError,"checksum"):
                load_frozen(a)


if __name__=="__main__":
    unittest.main(verbosity=2)
