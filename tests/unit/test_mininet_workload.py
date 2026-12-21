"""Synthetic schedule and accounting tests; no privileged network operations."""
import copy
import json
from pathlib import Path
import unittest

from sdn_fyp.workload import build_schedule, canonical_hash, verify_delivery

ROOT=Path(__file__).resolve().parents[2]
CFG=json.loads((ROOT/"configs/scenarios/mininet_development.json").read_text())
TOPO=json.loads((ROOT/"configs/mininet_topology.json").read_text())


def fixture():
    s=build_schedule(CFG,"stable",101,TOPO)
    r={}
    for label,f in s["flows"].items():
        seg=[dict(index=x["index"],scheduled=x["scheduled_packets"],attempted=x["scheduled_packets"],
                  accepted=x["scheduled_packets"],missed=0,rejected=0) for x in f["segments"]]
        vals=[x["scheduled"] for x in seg]
        base={"class":label,"schedule_sha256":canonical_hash(s)}
        r[label]={"sender":dict(base,role="sender",segments=seg,rtt_samples=[{"rtt_ms":1}] if f["echo"] else []),
                  "receiver":dict(base,role="receiver",received_by_send_segment=vals,arrival_window_packets=vals,
                                  tail_packets=0,invalid_packets=0,early_packets=0)}
    return s,r


class WorkloadTests(unittest.TestCase):
    def test_reproducible(self):
        for scenario in ("stable","variable","bursty"):
            with self.subTest(scenario=scenario):
                a=build_schedule(CFG,scenario,101,TOPO)
                self.assertEqual(a,build_schedule(CFG,scenario,101,TOPO))
                self.assertEqual(len(canonical_hash(a)),64)
                self.assertEqual(len(a["flows"]["bulk"]["segments"]),6)

    def test_stable(self):
        a=build_schedule(CFG,"stable",101,TOPO)
        self.assertEqual({x["requested_bps"] for x in a["flows"]["bulk"]["segments"]},{5500000})

    def test_variable(self):
        a=build_schedule(CFG,"variable",101,TOPO)
        self.assertGreater(len({x["requested_bps"] for x in a["flows"]["bulk"]["segments"]}),1)

    def test_burst(self):
        a=build_schedule(CFG,"bursty",101,TOPO)
        rates=[x["requested_bps"] for x in a["flows"]["bulk"]["segments"]]
        self.assertEqual(rates.count(12000000),2)
        self.assertEqual(rates[0],3500000)
        self.assertEqual(rates[-1],3500000)

    def test_seed_changes(self):
        self.assertNotEqual(build_schedule(CFG,"variable",101,TOPO),build_schedule(CFG,"variable",102,TOPO))

    def test_reserved(self):
        for scenario,seed in [("stable",1001),("shifted",101),("stable",999),("stable",True)]:
            with self.subTest(scenario=scenario,seed=seed), self.assertRaises(ValueError):
                build_schedule(CFG,scenario,seed,TOPO)

    def test_offset(self):
        c=copy.deepcopy(CFG);c["flows"]["bulk"]["start_offset_seconds"]=5
        a=build_schedule(c,"stable",101,TOPO)
        self.assertEqual(a["flows"]["bulk"]["segments"][0]["scheduled_packets"],0)
        self.assertEqual(a["flows"]["bulk"]["segments"][1]["first_sequence"],0)

    def test_class_mapping(self):
        c=copy.deepcopy(CFG);c["flows"]["bulk"]["host"]="h1"
        with self.assertRaises(ValueError):
            build_schedule(c,"stable",101,TOPO)

    def test_duplicate_port(self):
        c=copy.deepcopy(CFG);c["flows"]["bulk"]["destination_port"]=5201
        with self.assertRaises(ValueError):
            build_schedule(c,"stable",101,TOPO)

    def test_invalid_rate(self):
        c=copy.deepcopy(CFG);c["scenarios"]["stable"]["bulk_bps"]=0
        with self.assertRaises(ValueError):
            build_schedule(c,"stable",101,TOPO)

    def test_delivery(self):
        s,r=fixture()
        self.assertEqual(verify_delivery(s,r,{1:0,2:0},{1:100,2:100})["bulk"]["sender_accepted_payload_bps"],5499200)

    def test_delivery_rejects(self):
        for failure in ("hash","lost_sender","queue","receiver","counts","rtt"):
            s,r=fixture();before={1:0,2:0};after={1:100,2:100}
            if failure=="hash":r["bulk"]["receiver"]["schedule_sha256"]="bad"
            if failure=="lost_sender":
                for seg in r["bulk"]["sender"]["segments"]:
                    seg.update(attempted=0,accepted=0,missed=seg["scheduled"])
                r["bulk"]["receiver"]["received_by_send_segment"]=[0]*6
                r["bulk"]["receiver"]["arrival_window_packets"]=[0]*6
            if failure=="queue":after[1]=0
            if failure=="receiver":r["bulk"]["receiver"]["invalid_packets"]=1
            if failure=="counts":r["bulk"]["sender"]["segments"][0]["attempted"]-=1
            if failure=="rtt":r["delay_sensitive"]["sender"]["rtt_samples"]=[]
            with self.subTest(failure=failure), self.assertRaises(ValueError):
                verify_delivery(s,r,before,after)


if __name__=="__main__":
    unittest.main()
