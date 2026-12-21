import importlib.util,unittest
from pathlib import Path
root=Path(__file__).resolve().parents[2]
spec=importlib.util.spec_from_file_location('final_plan',root/'scripts/plan_final.py')
p=importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)
class TestPlan(unittest.TestCase):
    def test_unique(self):
        self.assertEqual(len(set(x[5] for x in p.registry())),36)
    def test_matching(self):
        for seed in p.SEEDS:
            for s in ('shifted','stable'):
                self.assertCountEqual([r[4] for r in p.registry() if r[2:4]==(s,seed)],p.MODES)
    def test_order(self):
        rows=p.registry()
        for i in range(6):
            self.assertCountEqual([x[4] for x in rows[i::6]],p.MODES)
        self.assertEqual(len({(a[4],b[4]) for a,b in zip(rows,rows[1:]) if a[1]==b[1]}),30)
    def test_limits(self):
        self.assertTrue(p.evaluate([(s,19,20,95,100) for s in p.SEEDS])[2])
        self.assertFalse(p.evaluate([(s,19,20,94,100) for s in p.SEEDS])[2])
        self.assertFalse(p.evaluate([(s,19.9,20,99,100) for s in p.SEEDS])[2])
    def test_missing(self):
        with self.assertRaises(ValueError): p.evaluate([])
        with self.assertRaises(ValueError): p.evaluate([(s,19,20,0,0) for s in p.SEEDS])
    def test_inconsistent_direction(self):
        self.assertFalse(p.evaluate([(s,21 if s==1001 else 17,20,100,100) for s in p.SEEDS])[2])
