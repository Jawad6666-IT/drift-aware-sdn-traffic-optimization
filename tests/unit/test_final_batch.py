"""Offline tests. Never sample the reserved seeds or start a network."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'scripts'))
import final_batch as b


class TestBatch(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp=Path(temp.name)
        self.plan=dict(b.design_check(),seeds=[7,8,9])
        self.topo=b.read(ROOT/'configs/mininet_topology.json')
        self.w=b.read(ROOT/'configs/scenarios/mininet_development.json')
        self.data=(self.plan,None,self.topo,None,({'versions':{}},),None,self.w,{})
        self.rows=[(i,k,s,seed-994,p,'fixture_'+rid,st)
                   for i,k,s,seed,p,rid,st in b.design.registry()]

    def spec(self,s='stable'):
        return b.make_schedule(self.plan,self.topo,self.w,s,7)

    def test_schedule(self):
        a=self.spec()
        c=self.spec('shifted')
        self.assertEqual(a,self.spec())
        self.assertEqual(a['flows']['delay_sensitive'],c['flows']['delay_sensitive'])
        x,y=[z['flows']['bulk']['segments'] for z in (a,c)]
        self.assertEqual(x[:60],y[:60])
        self.assertTrue(all(r['requested_bps']>10000000 for r in y[60:]))
        self.assertTrue(all(r['requested_bps']<10000000 for r in x))
        self.assertEqual(a['flows']['delay_sensitive']['total_scheduled_packets'],30000)
        self.assertEqual(len(y),120)
        for i in range(1,120):
            self.assertEqual(y[i]['first_sequence'],y[i-1]['first_sequence']+y[i-1]['scheduled_packets'])

    def test_invalid_seed(self):
        with self.assertRaises(ValueError):
            b.make_schedule(self.plan,self.topo,self.w,'stable',77)

    def test_pooled_outcome(self):
        b.save(self.tmp/'sender_delay_sensitive.json',{'rtt_samples':[
            dict(sequence=s,rtt_ms=v) for s,v in [(14999,999),(15000,10),(29999,20)]]})
        (self.tmp/'delivery_windows.csv').write_text(
            'window_index,traffic_class,arrival_window_packets,rtt_count\n'+
            ''.join(f'{i},bulk,1000,0\n' for i in range(120))+'60,delay_sensitive,0,2\n')
        result=b.outcome(self.tmp,self.spec())
        self.assertEqual(result['p95_ms'],19.5)
        self.assertEqual(result['bulk_bps'],1600000)

    def test_no_automatic_retry(self):
        d=self.tmp/self.rows[0][5]
        d.mkdir()
        with self.assertRaises(ValueError):
            b.walk(self.tmp,self.rows,self.data,'test','run',1)
        self.assertEqual(len(list(self.tmp.iterdir())),1)

    def test_retry_once(self):
        row=self.rows[0]
        first=self.tmp/row[5]
        first.mkdir()
        second=b.select(self.tmp,row,True)
        self.assertTrue(second.name.endswith('_002'))
        second.mkdir()
        with self.assertRaises(ValueError):
            b.select(self.tmp,row,True)

    def test_pass_cannot_be_replaced(self):
        row=self.rows[0]
        d=self.tmp/row[5]
        d.mkdir()
        b.save(d/'manifest.json',{'status':'PASS'})
        with self.assertRaises(ValueError):
            b.select(self.tmp,row,True)

    def test_failed_trial_preserved(self):
        d=self.tmp/'broken'
        with patch.object(b,'trial',side_effect=RuntimeError('simulated failure')):
            with self.assertRaises(RuntimeError):
                b.run_one(d,self.rows[0],self.spec(),self.data,'fake')
        self.assertEqual(b.read(d/'manifest.json')['status'],'FAIL')

    def test_dry_batch_resume(self):
        with patch.object(b,'trial'),patch.object(b,'verify',return_value=None):
            def fake(path,m,spec,data):
                b.save(path/'schedule.json',spec)
                m['second_half']=None
            b.trial.side_effect=fake
            def run(n):
                return b.walk(self.tmp,self.rows,self.data,'test','run',n)
            self.assertEqual(run(1),1)
            self.assertEqual(run(36),35)
            self.assertEqual(run(36),0)
            self.assertEqual(len(list(self.tmp.glob('*/manifest.json'))),36)
            (self.tmp/self.rows[0][5]/'schedule.json').write_text('{}')
            with self.assertRaises(ValueError):
                run(1)

    def test_trace_replay(self):
        import importlib.util
        spec=importlib.util.spec_from_file_location('fixture_pilot',ROOT/'tests/unit/test_mininet_pilot.py')
        module=importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        schedule=self.spec()
        b.save(self.tmp/'schedule.json',schedule)
        for mode in b.design.MODES:
            with self.subTest(mode=mode):
                fixture=module.TestPilot()
                loop=fixture.setup_loop(mode)
                rows=[loop.tick(fixture.row(i)) for i in range(120)]
                (self.tmp/'ticks.jsonl').write_text(''.join(json.dumps(x)+'\n' for x in rows))
                n=fixture.a.snapshot.applied_actions
                cleanup=fixture.a.restore()
                m=dict(events=fixture.a.events,policy=mode,scheduled_start_monotonic=1000,
                       schedule_sha256=b.canonical_hash(schedule),scores=b.lab.score(rows),
                       delivery_rows=240,recorded_boundaries=121,valid_offered_windows=120,
                       metrics={'actions':n},restoration=cleanup['status'],
                       cleanup={'status':'PASS','errors':[]})
                with patch.object(b,'outcome',return_value='fixture'):
                    self.assertEqual(b.verify(self.tmp,m,schedule),'fixture')
                    m['metrics']['actions']+=1
                    with self.assertRaises(ValueError):
                        b.verify(self.tmp,m,schedule)
