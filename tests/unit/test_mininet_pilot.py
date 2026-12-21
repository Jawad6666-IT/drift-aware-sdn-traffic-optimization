"""Synthetic loop tests, no network or real artifacts."""
import unittest
import numpy as np
from pathlib import Path
from sklearn.ensemble import RandomForestRegressor
from sdn_fyp.pilot import Loop, score, DriftSettings
from sdn_fyp.enforcement import Actuator, settings
from sdn_fyp.mininet_forecasting import MODELS, fit_margin
from sdn_fyp.policy import MODES

S = settings(Path(__file__).resolve().parents[2])[0]


class Queue:
    rate = S.baseline_min_bps

    def read(self):
        return {"rate":self.rate}

    def write(self, old, new):
        if old != self.rate:
            raise ValueError("stale")
        self.rate = new


class TestPilot(unittest.TestCase):
    def setup_loop(self, mode="proposed"):
        self.now = 1000.
        self.a = Actuator(Queue(), S, "pilot", mode, [], lambda:self.now)
        self.a.reconcile()
        m = dict(versions={name:S.model_version for name in MODELS}, moving_average_window=3)
        cal = {name:fit_margin([1]*40,[1]*40,name,S.model_version) for name in MODELS}
        rf = RandomForestRegressor(n_estimators=2, random_state=42)
        rf.fit(np.ones((4,8)), np.full(4,11e6))
        return Loop(self.a, (m,rf,cal,DriftSettings(6,3,3,5e6,1e6)),1000.,120,lambda:self.now)

    def row(self, i):
        end = 1005.+5*i
        self.now = end+.05
        return dict(run_id="pilot",window_index=i,scheduled_end_monotonic=end,
                    available_monotonic=self.now,observation_status="VALID",offered_bps=11e6)

    def test_modes(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                loop = self.setup_loop(mode)
                rows = [loop.tick(self.row(i)) for i in range(120)]
                self.assertEqual(score(rows)["random_forest"]["scored"],108)
                self.assertEqual(rows[11]["health"]["pair_status"],"SKIPPED")
                self.assertEqual(rows[12]["health"]["pair_status"],"VALID")
                self.assertIsNone(rows[-1]["decision"])
                self.assertEqual(self.a.snapshot.applied_actions, int(mode!="ordinary"))
                self.assertEqual(self.a.restore()["status"],"RESTORED")
                self.assertEqual(self.a.io.rate,S.baseline_min_bps)

    def test_future(self):
        loop = self.setup_loop()
        with self.assertRaises(ValueError):
            loop.tick(dict(self.row(0),available_monotonic=1010.))

    def test_gap(self):
        loop = self.setup_loop()
        with self.assertRaises(ValueError):
            loop.tick(self.row(1))

    def test_invalid(self):
        loop = self.setup_loop("reactive")
        r = loop.tick(dict(self.row(0),observation_status="INVALID",offered_bps=None))
        self.assertEqual(r["decision"]["request"],"HOLD")

    def test_late(self):
        loop = self.setup_loop()
        r = self.row(0)
        self.now += 5
        with self.assertRaises(ValueError):
            loop.tick(r)

    def test_guard(self):
        loop = self.setup_loop()
        for i in range(6):
            loop.tick(self.row(i))
        r = loop.tick(dict(self.row(6),offered_bps=1.))
        self.assertEqual(next(f for f in r["forecasts"] if f["model"]=="persistence")["point_bps"],11e6)
