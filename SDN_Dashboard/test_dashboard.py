import unittest, math, statistics, tempfile, json
from pathlib import Path
from dashboard import read_report, BASE, render


class EvidenceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.study = read_report(BASE / "data.json")
        cls.runs = cls.study["runs"]

    def test_design(self):
        self.assertEqual(
            {
                (s, str(k), p)
                for s in ("stable", "shifted")
                for k in range(1001, 1004)
                for p in (
                    "ordinary",
                    "interval_only",
                    "point",
                    "drift_only",
                    "reactive",
                    "proposed",
                )
            },
            {(r["scenario"], r["seed"], r["policy"]) for r in self.runs},
        )
        self.assertEqual(len(self.runs), 36)
        self.assertEqual(self.runs[6]["run"], "final_shifted_1001_reactive_002")

    def test_windows(self):
        a = [z for r in self.runs for z in r["series"]]
        self.assertEqual(len(a), 4320)
        self.assertEqual(sum(z["actual"] is None for z in a), 3)
        self.assertEqual(sum(bool(z["decision"]) for z in a), 4284)
        self.assertEqual(sum(z["event"] == "ALARM" for z in a), 30)

    def test_scores(self):
        for r in self.runs:
            for k, s in r["scores"].items():
                pairs = [
                    (z["actual"], z["pred"][k])
                    for z in r["series"]
                    if z["actual"] is not None and k in z["pred"]
                ]
                self.assertEqual(len(pairs), int(s["scored"]))
                errs = [abs(v - f[0]) / 1e6 for v, f in pairs]
                for key, observed in [
                    ("mae", statistics.mean(errs)),
                    ("rmse", math.sqrt(statistics.mean(e * e for e in errs))),
                    (
                        "coverage",
                        100 * statistics.mean(int(f[1] <= v <= f[2]) for v, f in pairs),
                    ),
                    ("width", statistics.mean((f[2] - f[1]) / 1e6 for v, f in pairs)),
                ]:
                    self.assertAlmostEqual(observed, float(s[key]), places=7)

    def test_actions(self):
        self.assertEqual(sum(len(r["writes"]) for r in self.runs), 13)
        for r in self.runs:
            self.assertEqual(len(r["writes"]), int(r["actions"]))
            self.assertTrue(all(v in [1, 3] and 0 < t < 600 for t, v in r["writes"]))

    def test_primary(self):
        for x in self.study["pairs"]:
            a, b = [
                next(r for r in self.runs if r["run"] == x[k])
                for k in ("left", "right")
            ]
            self.assertAlmostEqual(
                float(a["half_p95_ms"]) - float(b["half_p95_ms"]), float(x["delta_ms"])
            )
            self.assertAlmostEqual(
                100 * (1 - float(a["half_bulk_mbps"]) / float(b["half_bulk_mbps"])),
                float(x["bulk_penalty_pct"]),
            )
        self.assertAlmostEqual(
            statistics.mean(float(x["delta_ms"]) for x in self.study["pairs"]),
            0.59889641667,
        )

    def test_missing_or_altered(self):
        with tempfile.TemporaryDirectory() as t:
            file = Path(t) / "d.json"
            with self.assertRaises(FileNotFoundError):
                read_report(file)
            file.write_text("{}")
            with self.assertRaises(ValueError):
                read_report(file)

    def test_offline(self):
        self.assertEqual([int(x["scored"]) for x in self.study["offline"]], [9713] * 3)

    def test_export(self):
        html = render()
        self.assertEqual(
            html, (BASE / "Jawad_SDN_Dashboard.html").read_text(encoding="utf8")
        )
        for x in ["owner_token", "<script src", "/home/sdnuser", "sudo ", "/*DATA*/"]:
            self.assertNotIn(x, html)

    def test_decision_alignment(self):
        for r in self.runs:
            self.assertEqual([z["t"] for z in r["series"]], list(range(5, 601, 5)))
            self.assertIsNone(r["series"][-1]["decision"])
            self.assertEqual(
                sum(z["decision"]["status"] == "APPLIED" for z in r["series"][:-1]),
                len(r["writes"]),
            )

    def test_shifted_pairs(self):
        self.assertEqual(
            {q["seed"] for q in self.study["pairs"]}, {"1001", "1002", "1003"}
        )
        self.assertEqual(sum(float(q["delta_ms"]) < 0 for q in self.study["pairs"]), 1)
        self.assertLess(
            max(float(q["bulk_penalty_pct"]) for q in self.study["pairs"]), 5
        )

    def test_demo(self):
        r = next(x for x in self.runs if x["run"] == "final_shifted_1001_proposed_001")
        w = r["series"][64]
        self.assertEqual(
            (w["t"], w["event"], w["decision"]["status"]), (325, "ALARM", "APPLIED")
        )
        self.assertGreater(w["actual"], w["pred"]["random_forest"][2])

    def test_release_links(self):
        content = render()
        self.assertIn("releases/tag/v0.2.0", content)
        self.assertNotIn("releases/tag/v0.1.0", content)
        self.assertNotIn("STUDY_PLACEHOLDER", content)


if __name__ == "__main__":
    unittest.main()
