"""FR007/UC007 synthetic tests. No synthetic result is a project measurement."""
import csv
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

from sdn_fyp.drift import DriftMonitor, DriftSettings, SOURCE, rolling_scores, select_settings
from sdn_fyp.telemetry import OFFERED_COLUMNS

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("run_mininet_drift_test", ROOT/"scripts/run_mininet_drift.py")
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)
START = 1000.0
VERSION = "a"*64


def pair(index, point=8e6, actual=10e6):
    end = START+(index+1)*5
    f = dict(run_id="r", model="random_forest", model_version=VERSION, source=SOURCE,
             units="bps", target_index=index, target_start_s=index*5, target_end_s=(index+1)*5,
             target_end_monotonic=end, issue_s=(index+1)*5-30, issue_monotonic=end-30,
             point_status="VALID", point_bps=point)
    o = dict(run_id="r", index=index, source=SOURCE, units="bps", end_monotonic=end,
             available_monotonic=end+.05, status="VALID", offered_bps=actual)
    return f, o, end+.05


def monitor(w=2, k=2, r=2, trigger=1.5e6, recovery=.75e6):
    return DriftMonitor("r", START, "random_forest", VERSION,
                        DriftSettings(w,k,r,trigger,recovery))


def feed(m, i, point=8e6, actual=10e6):
    return m.update(i, *pair(i, point, actual))


class DriftTests(unittest.TestCase):
    def test_signed_residual(self):
        row = feed(monitor(),6)
        self.assertEqual(row["residual_bps"],2e6)

    def test_negative_residual(self):
        self.assertEqual(feed(monitor(),6,10e6,8e6)["residual_bps"],-2e6)

    def test_initial_history(self):
        row = feed(monitor(),6)
        self.assertEqual(row["state"],"INSUFFICIENT_HISTORY")
        self.assertIsNone(row["rolling_mae_bps"])

    def test_exact_trigger(self):
        m=monitor()
        self.assertEqual(feed(m,6)["event"],"NONE")
        self.assertEqual(feed(m,7)["event"],"WARMUP_COMPLETE")
        row=feed(m,8)
        self.assertEqual(row["event"],"ALARM")
        self.assertEqual(row["state"],"UNRELIABLE")
        self.assertEqual(row["alarm_time_monotonic"],pair(8)[2])

    def test_sequence_falls_short(self):
        m=monitor()
        feed(m,6)
        self.assertEqual(feed(m,7)["breach_count"],1)
        row=feed(m,8,8e6,8e6)
        self.assertEqual(row["breach_count"],0)
        self.assertEqual(row["state"],"RELIABLE")

    def test_strict_trigger_boundary(self):
        m=monitor(w=1,k=1)
        row=feed(m,6,8e6,9.5e6)
        self.assertEqual(row["breach_count"],0)
        self.assertEqual(row["state"],"RELIABLE")

    def test_recovery_exact_timing(self):
        m=monitor()
        for i in (6,7,8):
            feed(m,i)
        self.assertEqual(feed(m,9,8e6,8e6)["recovery_count"],0)
        self.assertEqual(feed(m,10,8e6,8e6)["recovery_count"],1)
        row=feed(m,11,8e6,8e6)
        self.assertEqual(row["event"],"RECOVERY")
        self.assertEqual(row["state"],"RELIABLE")
        self.assertIsNone(row["alarm_time_monotonic"])

    def test_strict_recovery_boundary(self):
        m=monitor(w=1,k=1,r=1)
        feed(m,6)
        row=feed(m,7,8e6,8.75e6)
        self.assertEqual(row["state"],"UNRELIABLE")
        self.assertEqual(row["recovery_count"],0)

    def test_recovery_streak_reset(self):
        m=monitor(w=1,k=1,r=2)
        feed(m,6)
        self.assertEqual(feed(m,7,8e6,8e6)["recovery_count"],1)
        self.assertEqual(feed(m,8,8e6,9e6)["recovery_count"],0)

    def test_missing_observation_unchanged(self):
        m=monitor()
        feed(m,6);feed(m,7)
        before=m.snapshot()
        f,o,now=pair(8)
        self.assertEqual(m.update(8,f,None,now)["reason"],"MISSING_OBSERVATION")
        self.assertEqual(m.snapshot(),before)
        self.assertEqual(feed(m,9)["event"],"ALARM")

    def test_missing_during_recovery(self):
        m=monitor(w=1,k=1,r=2)
        feed(m,6);feed(m,7,8e6,8e6)
        before=m.snapshot()
        f,o,now=pair(8)
        m.update(8,None,o,now)
        self.assertEqual(m.snapshot(),before)
        self.assertEqual(feed(m,9,8e6,8e6)["event"],"RECOVERY")

    def test_pending_target(self):
        m=monitor();f,o,now=pair(6)
        row=m.update(6,f,o,o["end_monotonic"]-1)
        self.assertEqual(row["reason"],"PENDING_TARGET")
        self.assertIsNone(row["actual_bps"])
        self.assertEqual(m.n_valid,0)

    def test_pending_availability_later_valid(self):
        m=monitor();f,o,now=pair(6)
        self.assertEqual(m.update(6,f,o,o["end_monotonic"])["reason"],"PENDING_AVAILABILITY")
        self.assertEqual(m.update(6,f,o,now)["pair_status"],"VALID")

    def test_wrong_version(self):
        m=monitor();f,o,now=pair(6);f["model_version"]="b"
        self.assertEqual(m.update(6,f,o,now)["reason"],"MODEL_VERSION_MISMATCH")

    def test_wrong_identity(self):
        m=monitor();f,o,now=pair(6);o["run_id"]="foreign"
        self.assertEqual(m.update(6,f,o,now)["reason"],"PAIR_IDENTITY_MISMATCH")

    def test_wrong_source(self):
        m=monitor();f,o,now=pair(6);o["source"]="receiver_delivery"
        self.assertEqual(m.update(6,f,o,now)["reason"],"SOURCE_OR_UNIT_MISMATCH")

    def test_wrong_units(self):
        m=monitor();f,o,now=pair(6);f["units"]="bytes"
        self.assertEqual(m.update(6,f,o,now)["reason"],"SOURCE_OR_UNIT_MISMATCH")

    def test_wrong_timing(self):
        m=monitor();f,o,now=pair(6);f["issue_monotonic"]+=1
        self.assertEqual(m.update(6,f,o,now)["reason"],"TIMING_MISMATCH")

    def test_invalid_rate(self):
        for actual in (float("nan"),float("inf"),-1,True):
            m=monitor();f,o,now=pair(6,actual=actual)
            self.assertEqual(m.update(6,f,o,now)["reason"],"INVALID_RATE")

    def test_invalid_observation(self):
        m=monitor();f,o,now=pair(6);o["status"]="INVALID"
        self.assertEqual(m.update(6,f,o,now)["reason"],"INVALID_OBSERVATION")

    def test_invalid_availability(self):
        m=monitor();f,o,now=pair(6);o["available_monotonic"]=o["end_monotonic"]-1
        self.assertEqual(m.update(6,f,o,now)["reason"],"INVALID_AVAILABILITY")

    def test_invalid_forecast(self):
        m=monitor();f,o,now=pair(6);f["point_status"]="UNAVAILABLE"
        self.assertEqual(m.update(6,f,o,now)["reason"],"INVALID_FORECAST")

    def test_duplicate(self):
        m=monitor();feed(m,6)
        before=m.snapshot()
        self.assertEqual(feed(m,6)["reason"],"DUPLICATE_OR_OUT_OF_ORDER")
        self.assertEqual(m.snapshot(),before)

    def test_late_older_target(self):
        m=monitor();feed(m,7)
        f,o,now=pair(6)
        self.assertEqual(m.update(6,f,o,pair(7)[2]+1)["reason"],"DUPLICATE_OR_OUT_OF_ORDER")

    def test_clock_regression(self):
        m=monitor();feed(m,7)
        with self.assertRaises(ValueError):
            feed(m,6)

    def test_settings_validation(self):
        for params in ((0,1,1,2.,1.),(1,True,1,2.,1.),
                       (1,1,1,2.,2.),(1,1,1,2.,-1.),(1,1,1,float("nan"),1.)):
            with self.assertRaises(ValueError):
                DriftSettings(*params)

    def test_run_local_quantile(self):
        self.assertEqual(rolling_scores([[1,-3,5],[9,11]],2),[2,4,10])
        s,e=select_settings([[1,-3,5],[9,11]],2,2,2,.9,.5,3)
        self.assertEqual((s.trigger_bps,s.recovery_bps),(10,4))
        self.assertEqual((e["n_scores"],e["trigger_rank"],e["recovery_rank"]),(3,3,2))

    def test_insufficient_calibration(self):
        with self.assertRaisesRegex(ValueError,"Insufficient"):
            select_settings([[1,2]],2,2,2,.9,.5,30)

    def test_degenerate_calibration_rejected(self):
        with self.assertRaises(ValueError):
            select_settings([[1]*50],2,2,2,.9,.5,30)


class FakeRF:
    def predict(self, x):
        return np.full(len(x),4e6)


def fixture(run_id, partition, n=120):
    rates=[(i%11+1)*1e6 for i in range(n)]
    windows={i:dict(run_id=run_id,index=i,end_monotonic=START+(i+1)*5,
                    available_monotonic=START+(i+1)*5+.04,
                    status="VALID",offered_bps=rates[i]) for i in range(n)}
    return dict(run_id=run_id,partition=partition,scenario="variable",seed=201,
                start_monotonic=START,windows=windows)


class ReplayTests(unittest.TestCase):
    @staticmethod
    def model():
        return dict(versions={"random_forest":VERSION,"persistence":"p","moving_average":"m"},
                    moving_average_window=6,processed_manifest_sha256="d")

    def test_replay_guard_and_count(self):
        rows=runner.replay(fixture("r","tune"),self.model(),FakeRF(),{},monitor().settings)
        self.assertEqual(len(rows),120)
        valid=[r for r in rows if r["pair_status"]=="VALID"]
        self.assertEqual(len(valid),108)
        self.assertEqual(valid[0]["target_end_s"],65)
        self.assertGreater(valid[0]["event_s"],65)

    def test_short_pilot_missing_pairs(self):
        rows=runner.replay(fixture("pilot","pilot",12),self.model(),FakeRF(),{},monitor().settings)
        self.assertEqual(runner.summarize(rows)["valid_pairs"],0)
        self.assertEqual(rows[-1]["state"],"INSUFFICIENT_HISTORY")

    def test_pilot_loader_and_tamper(self):
        from sdn_fyp.mininet_forecasting import sha256
        with TemporaryDirectory() as d:
            root=Path(d)
            run="telemetry_pilot_001"
            folder=root/"data/raw/mininet/telemetry_dev_v1/pilot"/run
            folder.mkdir(parents=True)
            path=folder/"offered_windows.csv"
            with path.open("w",newline="") as f:
                writer=csv.DictWriter(f,OFFERED_COLUMNS)
                writer.writeheader()
                for i in range(12):
                    writer.writerow(dict(run_id=run,scenario="variable",seed=102,
                        window_index=i,window_start_s=i*5,window_end_s=(i+1)*5,
                        scheduled_start_monotonic=START+i*5,
                        scheduled_end_monotonic=START+(i+1)*5,
                        available_monotonic=START+(i+1)*5+.04,
                        observation_status="VALID",h1_status="VALID",h2_status="VALID",
                        offered_bps=6e6))
            manifest=dict(purpose="pilot",run_id=run,scenario="variable",seed=102,
                status="PASS",cleanup={"status":"PASS","errors":[]},
                final_data_accessed=False,expected_windows=12,valid_offered_windows=12,
                recorded_boundaries=13,scheduled_start_monotonic=START,
                schedule_sha256="090d2d2cfde91f737cfacb1c9c856516f42cf06404d2b8cce62263a8b459022b",
                files_sha256={"offered_windows.csv":sha256(path)})
            (folder/"telemetry_manifest.json").write_text(json.dumps(manifest))
            loaded,digest=runner.load_pilot(root,run)
            self.assertEqual(len(loaded["windows"]),12)
            self.assertEqual(digest,sha256(folder/"telemetry_manifest.json"))
            with path.open("a") as f:
                f.write("tampered")
            with self.assertRaisesRegex(ValueError,"Pilot offered hash"):
                runner.load_pilot(root,run)

    def test_frozen_artifact_mismatch(self):
        with TemporaryDirectory() as d:
            root=Path(d)
            (root/"configs").mkdir()
            (root/runner.CONFIG).write_text((ROOT/runner.CONFIG).read_text())
            # Manifest tampering must be rejected before model load.
            for name in runner.PATHS.values():
                p=root/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_text("{}")
            with self.assertRaisesRegex(ValueError,"Frozen artifact mismatch"):
                runner.read_config(root)

    def test_end_to_end_and_tamper(self):
        cfg=json.loads((ROOT/runner.CONFIG).read_text())
        cfg["processed_manifest_sha256"]="d"
        runs=[fixture(f"dev{i}",("train","tune","calibration")[i//2]) for i in range(6)]
        pilot=fixture("pilot","pilot",12)
        with TemporaryDirectory() as d, patch.object(runner,"read_config",return_value=cfg),                 patch.object(runner,"load_development",return_value=runs),                 patch.object(runner,"load_frozen",return_value=(self.model(),FakeRF(),{})),                 patch.object(runner,"load_pilot",return_value=(pilot,"pilot-sha")):
            root=Path(d);(root/"configs").mkdir()
            (root/runner.CONFIG).write_text(json.dumps(cfg))
            manifest=runner.run(root)
            self.assertEqual(manifest["threshold_selection"]["n_scores"],206)
            self.assertEqual(len(manifest["per_run"]),5)
            self.assertEqual(runner.run(root,audit=True),manifest)
            out=root/runner.OUTPUT
            with (out/"drift_events.csv").open("a") as f:
                f.write("tamper")
            with self.assertRaisesRegex(ValueError,"artifact hash mismatch"):
                runner.run(root,audit=True)
            with self.assertRaisesRegex(ValueError,"Preserve"):
                runner.run(root)
