"""Unprivileged synthetic tests; no Mininet/OVS side effects."""
import json
from pathlib import Path
import unittest
import time
from unittest.mock import patch
from sdn_fyp.config import validate_topology, load_topology
from sdn_fyp.ovs import parse_queue_bytes, verify_htb
from sdn_fyp.topology import (TopologyManager, verify_trial, iperf_rate, parse_ingress_snapshot,
                              ingress_rates, verify_paced_trial)
from sdn_fyp.topology_probe import _safe_ip, validate, schedule_batch, MAX_BATCH_PACKETS

ROOT = Path(__file__).resolve().parents[2]

class TopologyTests(unittest.TestCase):
    def cfg(self):
        return json.loads((ROOT / 'configs/mininet_topology.json').read_text())

    def test_valid(self):
        self.assertEqual(load_topology(ROOT / 'configs/mininet_topology.json'), self.cfg())

    def test_invalid_capacity(self):
        for value in [0, -1, True, 1.0]:
            with self.subTest(value=value):
                cfg=self.cfg(); cfg['capacity_bps']=value
                with self.assertRaisesRegex(ValueError,'capacity'):
                    validate_topology(cfg)

    def test_invalid_configuration(self):
        for change in ['duplicate_port','duplicate_address','queue_id','excess_allocation','competing_cap','same_server_port','not_oversubscribed','bad_tolerance']:
            with self.subTest(change=change):
                cfg=self.cfg()
                if change == 'duplicate_port': cfg['switch_ports']['h2']=1
                elif change == 'duplicate_address': cfg['hosts']['h2']=cfg['hosts']['h1']
                elif change == 'queue_id': cfg['queues']['bulk']['id']=1
                elif change == 'excess_allocation': cfg['queues']['delay_sensitive']['protected_min_bps']=9_000_000
                elif change == 'competing_cap': cfg['queues']['bulk']['max_bps']=6_000_000
                elif change == 'same_server_port': cfg['verification']['server_ports']=[5201,5201]
                elif change == 'not_oversubscribed': cfg['verification']['offered_bps_per_source']=9_000_000
                else: cfg['verification']['upper_tolerance_fraction']=.5
                with self.assertRaises(ValueError): validate_topology(cfg)

    def test_counter_parser(self):
        self.assertEqual(parse_queue_bytes('port 3 queue 1: bytes=123, pkts=4\nport 3 queue 2: tx_bytes=456, pkts=5'),{1:123,2:456})

    def test_missing_counter(self):
        with self.assertRaisesRegex(RuntimeError,'queue 2'):
            parse_queue_bytes('queue 1: bytes=1')

    def test_htb_readback(self):
        raw='class htb 1:fffe root rate 10Mbit ceil 10Mbit\nclass htb 1:2 parent 1:fffe rate 1000Kbit ceil 10Mbit\nclass htb 1:3 parent 1:fffe rate 2Mbit ceil 10Mbit'
        self.assertEqual(len(verify_htb(raw,self.cfg())),3)
        with self.assertRaises(RuntimeError):
            verify_htb(raw.replace('ceil 10Mbit','ceil 9Mbit'),self.cfg())

    def test_competing_shaper(self):
        TopologyManager._unshaped('qdisc noqueue 0: root refcnt 2')
        with self.assertRaises(RuntimeError):
            TopologyManager._unshaped('qdisc tbf 1: root rate 10Mbit')

    def test_trial_pass(self):
        r=verify_trial(self.cfg(),[12e6,12e6],[4e6,5e6],{1:1,2:2},{1:100,2:200})
        self.assertEqual(r['aggregate_receiver_bps'],9e6)
        self.assertEqual(r['queue_byte_deltas'],{1:99,2:198})

    def test_trial_reject(self):
        cases=[([1e6,12e6],[4e6,5e6],{1:12,2:13}),([12e6,12e6],[9e6,9e6],{1:12,2:13}),([12e6,12e6],[.5e6,.5e6],{1:12,2:13}),([12e6,12e6],[4e6,5e6],{1:1,2:13}),([12e6,12e6],[4e6,5e6],{1:0,2:13}),([12e6,12e6],[float('nan'),5e6],{1:12,2:13})]
        for case in cases:
            with self.subTest(case=case):
                with self.assertRaises(RuntimeError): verify_trial(self.cfg(),case[0],case[1],{1:1,2:2},case[2])

    def test_direction(self):
        end={'sum_sent':{'bits_per_second':12e6},'sum_received':{'bits_per_second':4e6}}
        self.assertEqual(iperf_rate({'end':end},False),12e6)
        self.assertEqual(iperf_rate({'end':end},True),4e6)
        with self.assertRaises(RuntimeError): iperf_rate({'end':{'sum':{'bits_per_second':4e6,'sender':True}}},True)

    def test_invalid_config_prevents_manager(self):
        cfg=self.cfg();cfg['capacity_bps']=0
        with self.assertRaises(ValueError): TopologyManager(cfg,{})

    def test_ingress_parser(self):
        raw=json.dumps([{'ifname':'s1-eth1','stats64':{'rx':{'bytes':1234,'packets':5}}}])
        self.assertEqual(parse_ingress_snapshot(raw,'s1-eth1',1,1.1)['bytes'],1234)
        with self.assertRaises(RuntimeError): parse_ingress_snapshot(raw,'wrong',1,1.1)

    def test_ingress_delta(self):
        a={name:{'interface':name,'bytes':100,'packets':1,'start_monotonic':0,'end_monotonic':.1} for name in ('h1','h2')}
        b={name:{'interface':name,'bytes':12_000_100,'packets':12001,'start_monotonic':7.9,'end_monotonic':8} for name in ('h1','h2')}
        self.assertEqual(ingress_rates(a,b),[12e6,12e6])
        b['h1']['bytes']=99
        with self.assertRaises(RuntimeError): ingress_rates(a,b)

    def paced_fixture(self):
        results={}
        for i,name in enumerate(('h1','h2')):
            base={'source':f'10.0.0.{i+1}','destination':'10.0.0.3','port':5201+i,'duration_seconds':12}
            results['sender_'+name]={**base,'role':'sender','configured_bps':12e6,'scheduled_packets':18000,'attempted_packets':18000,'missed_schedule_packets':0,'accepted_packets':18000,'socket_errors':{},'attempted_bps':12e6,'accepted_bps':12e6}
            results['receiver_'+name]={**base,'role':'receiver','unique_packets':7500,'in_window_packets':7500,'tail_packets':0,'invalid_packets':0,'early_packets':0,'duplicates':0,'received_bps':5e6}
        return results

    def test_paced_trial_pass(self):
        result=verify_paced_trial(self.cfg(),self.paced_fixture(),[12e6,12e6],{1:1,2:1},{1:100,2:100})
        self.assertEqual(result['aggregate_upstream_ingress_bps'],24e6)

    def test_paced_trial_reject_underload(self):
        with self.assertRaisesRegex(RuntimeError,'upstream ingress'):
            verify_paced_trial(self.cfg(),self.paced_fixture(),[3e6,4e6],{1:1,2:1},{1:100,2:100})

    def test_paced_accounting_reject(self):
        result=self.paced_fixture();result['sender_h1']['accepted_packets']=17999
        with self.assertRaisesRegex(RuntimeError,'accounting'):
            verify_paced_trial(self.cfg(),result,[12e6,12e6],{1:1,2:1},{1:100,2:100})

    def test_probe_address_guard(self):
        self.assertEqual(_safe_ip('10.0.0.3'),'10.0.0.3')
        with self.assertRaises(ValueError): _safe_ip('192.0.2.1')

    def test_probe_schedule_guard(self):
        with self.assertRaises(ValueError): validate(time.monotonic()-1,12,5201,12_000_000)

    def test_catchup_after_half_second_delay(self):
        # No slots dropped for a delay similar to guest trial 003.
        skip, end, backlog = schedule_batch(0,18000,.503,12_000_000)
        self.assertEqual(skip,0)
        self.assertEqual(end,MAX_BATCH_PACKETS)
        self.assertGreater(backlog,750)

    def test_catchup_drops_only_excess_backlog(self):
        skip, end, backlog = schedule_batch(0,18000,2.0,12_000_000)
        self.assertEqual(backlog,3001)
        self.assertEqual(skip,1501)
        self.assertEqual(end-skip,MAX_BATCH_PACKETS)

    def test_schedule_never_sends_future_or_excess_slots(self):
        self.assertEqual(schedule_batch(16,18000,.010,12_000_000),(0,16,0))
        self.assertEqual(schedule_batch(17995,18000,12,12_000_000),(0,18000,5))

    def test_paced_trial_reject_missed_schedule(self):
        result=self.paced_fixture()
        s=result['sender_h1']
        s.update(attempted_packets=15000,accepted_packets=15000,missed_schedule_packets=3000,
                 attempted_bps=10e6,accepted_bps=10e6)
        with self.assertRaisesRegex(RuntimeError,'sender schedule'):
            verify_paced_trial(self.cfg(),result,[12e6,12e6],{1:1,2:1},{1:100,2:100})

    def test_paced_trial_reject_inconsistent_attempted_rate(self):
        result=self.paced_fixture()
        result['sender_h1']['attempted_bps']=13e6
        with self.assertRaisesRegex(RuntimeError,'attempted rate accounting'):
            verify_paced_trial(self.cfg(),result,[12e6,12e6],{1:1,2:1},{1:100,2:100})

if __name__ == '__main__': unittest.main()
