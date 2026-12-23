import unittest
from dashboard import BASE, read_plan, render

class PlanTest(unittest.TestCase):
    def test_separate_registry(self):
        plan = read_plan(BASE/'burst_plan.json')
        self.assertFalse(plan['allow_live'])
        self.assertEqual({r['status'] for r in plan['registry']},{'PLANNED'})
        self.assertEqual(len({r['run_id'] for r in plan['registry']}),18)
        for s in plan['schedules']:
            self.assertEqual(len(s['bulk_bps']),120)
            self.assertEqual(len({r['policy'] for r in plan['registry'] if r['seed']==s['seed']}),6)
    def test_reject_other_data(self):
        with self.assertRaises(ValueError):
            read_plan(BASE/'data.json')
    def test_embedded(self):
        self.assertNotIn('/*PLAN*/',render())
