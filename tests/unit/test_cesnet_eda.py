"""Synthetic checks; deliberately do not depend on the real CESNET archive."""
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

import numpy as np
import pandas as pd

here = Path(__file__).resolve()
script = here.with_name("cesnet_eda.py")
if not script.exists():
    script = here.parents[2]/"scripts/cesnet_eda.py"
spec = importlib.util.spec_from_file_location("cesnet_eda", script)
eda = importlib.util.module_from_spec(spec)
spec.loader.exec_module(eda)


class TestEDA(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def archive(self, rows):
        file = self.root/"fixture.zip"
        with ZipFile(file,"w") as z:
            z.writestr(eda.MEMBER, "time,bytes\n"+"\n".join(rows)+"\n")
        return file

    def series(self, values):
        return pd.Series(values, index=pd.date_range("2023-01-01",periods=len(values),freq="min"), dtype=float)

    def test_train_only_and_preserved_gap(self):
        archive=self.archive(["2023-01-01 00:00:00,1.5","2023-01-01 00:02:00,3",
                              "2023-01-01 00:03:00,NOT_A_NUMBER"])
        s=eda.read_training(archive,"2023-01-01 00:00:00","2023-01-01 00:03:00",3,2)
        self.assertEqual(s.iloc[0],1.5)
        self.assertTrue(pd.isna(s.iloc[1]))
        self.assertEqual(s.iloc[2],3)

    def test_reject_duplicate(self):
        archive=self.archive(["2023-01-01 00:00:00,1","2023-01-01 00:00:00,2"])
        with self.assertRaises(ValueError):
            eda.read_training(archive,"2023-01-01 00:00:00","2023-01-01 00:02:00",2,2)

    def test_reject_negative_target(self):
        archive=self.archive(["2023-01-01 00:00:00,-1"])
        with self.assertRaises(ValueError):
            eda.read_training(archive,"2023-01-01 00:00:00","2023-01-01 00:01:00",1,1)

    def test_reject_wrong_counts(self):
        archive=self.archive(["2023-01-01 00:00:00,1"])
        with self.assertRaises(ValueError):
            eda.read_training(archive,"2023-01-01 00:00:00","2023-01-01 00:02:00",2,2)

    def test_gap_lengths(self):
        s=self.series([1,np.nan,np.nan,2,np.nan,3])
        self.assertEqual(eda.gap_table(s).missing_minutes.tolist(),[2,1])

    def test_acf_never_crosses_gaps(self):
        s=self.series([1,2,np.nan,3,4,5])
        table=eda.autocorrelation(s,[1,2,3])
        self.assertEqual(table.eligible_pairs.tolist(),[3,1,0])
        self.assertAlmostEqual(table.pearson_r.iloc[0],1.0)
        self.assertTrue(pd.isna(table.pearson_r.iloc[1]))

    def test_acf_constant_undefined(self):
        self.assertTrue(pd.isna(eda.autocorrelation(self.series([2,2,2]),[1]).pearson_r.iloc[0]))

    def test_burst_events_separate_at_gaps_and_equality(self):
        bursts=eda.burst_table(self.series([1,10,11,np.nan,12,5,13]),5)
        self.assertEqual(bursts.minutes.tolist(),[2,1,1])
        self.assertEqual(bursts.peak_bytes.tolist(),[11,12,13])

    def test_describe_missing_excluded(self):
        result=eda.describe(self.series([0,2,np.nan,4]))
        self.assertEqual(result["mean_bytes"],2)
        self.assertEqual(result["observed_rows"],3)
        self.assertEqual(result["missing_minutes"],1)
        self.assertEqual(result["zero_minutes"],1)

    def test_render_and_tables(self):
        output=self.root/"report"; output.mkdir()
        s=self.series([float(i%13) for i in range(180)])
        s.iloc[15:18]=np.nan
        summary=eda.analyze(s,output)
        self.assertEqual(summary["observed_rows"],177)
        self.assertEqual(summary["partition"],"train")
        self.assertEqual(summary["gap_count"],1)
        json.dumps(summary,allow_nan=False)
        self.assertEqual(len(list(output.glob("*.csv"))),6)
        self.assertEqual(len(list(output.glob("*.png"))),5)
        with self.assertRaises(ValueError):
            eda.analyze(s,output)

    def test_config_rejects_exposure(self):
        config = {
            "dataset": "CESNET-AGG23", "doi": eda.DOI,
            "archive_sha256": eda.ARCHIVE_SHA256, "sampling_seconds": 60,
            "forecast_horizon_seconds": 60, "target_column": "bytes",
            "target_unit": "bytes", "eda_allowed_partitions": ["train"],
            "split_method": "chronological_expected_minute_grid",
            "split_percentages": [60, 15, 15, 10],
            "timestamp_timezone": "not established",
            "timestamp_window_label": "start/end convention unconfirmed",
            "partitions": {},
        }
        limits = [eda.TRAIN_START, eda.TRAIN_END, "2023-04-16 14:47:00",
                  "2023-04-26 17:44:00", "2023-05-03 11:43:00"]
        for i, (name, expected, observed) in enumerate(zip(
            ["train", "tune", "calibration", "test"],
            [58309, 14578, 14577, 9719], [58008, 14578, 14577, 9719]
        )):
            config["partitions"][name] = {
                "start_inclusive": limits[i], "end_exclusive": limits[i+1],
                "expected_minutes": expected, "observed_rows": observed,
                "missing_minutes": expected-observed
            }
        eda.validate_config(config)
        config["eda_allowed_partitions"] = ["train", "test"]
        with self.assertRaisesRegex(ValueError, "eda_allowed_partitions"):
            eda.validate_config(config)
        config["eda_allowed_partitions"] = ["train"]
        config["partitions"]["train"]["end_exclusive"] = limits[2]
        with self.assertRaisesRegex(ValueError, "Changed split: train"):
            eda.validate_config(config)


if __name__ == "__main__":
    unittest.main()
