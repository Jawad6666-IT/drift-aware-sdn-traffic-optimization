import copy
import json
import math
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock

from sdn_fyp.config import load_topology
from sdn_fyp.telemetry import (
    byte_rate, parse_counter, sample_boundary, counter_window, offered_rows,
    collection_schedule, load_profile, delivery_rows, percentile,
    OFFERED_COLUMNS, DELIVERY_COLUMNS, write_csv,
)
from sdn_fyp.workload import CLASSES, canonical_hash

ROOT = Path(__file__).resolve().parents[2]


class TelemetryTests(unittest.TestCase):
    def setUp(self):
        self.profile = load_profile(ROOT/"configs/scenarios/mininet_telemetry_dev.json")
        self.workload = json.loads((ROOT/"configs/scenarios/mininet_development.json").read_text())
        self.topology = load_topology(ROOT/"configs/mininet_topology.json")
        self.schedule = collection_schedule(self.profile,self.workload,self.topology,"variable",102,"pilot")

    def boundary(self,index,bytes_, status="VALID", jitter=.01):
        time = index*5
        return dict(boundary_index=index, scheduled_monotonic=time, captured_monotonic=time+jitter+.01,
                    sources={host:dict(interface="s1-eth"+str(i),ifindex=i,bytes=bytes_,
                                       packets=bytes_//1000,observed_monotonic=time+jitter,
                                       jitter_seconds=jitter,status=status)
                             for i,host in enumerate(("h1","h2"),1)})

    def test_srs_example(self):
        self.assertEqual(byte_rate(1000000,1500000,5),(800000.0,"VALID"))

    def test_valid_zero(self):
        self.assertEqual(byte_rate(50,50,5),(0.0,"VALID"))

    def test_missing(self):
        self.assertEqual(byte_rate(None,500,5),(None,"MISSING"))

    def test_invalid_elapsed(self):
        for t in (0,-1,float("nan"),float("inf"),True):
            self.assertEqual(byte_rate(100,200,t),(None,"INVALID"))

    def test_reset(self):
        self.assertEqual(byte_rate(200,100,5),(None,"COUNTER_RESET"))

    def test_actual_elapsed_not_scheduled(self):
        self.assertAlmostEqual(byte_rate(0,500000,5.125)[0],4000000/5.125)

    def test_parse_valid(self):
        raw=json.dumps([{"ifname":"s1-eth1","ifindex":42,"stats64":{"rx":{"bytes":500000,"packets":500}}}])
        self.assertEqual(parse_counter(raw,"s1-eth1"),{"ifindex":42,"bytes":500000,"packets":500})

    def test_parse_rejects_wrong_interface_or_counter(self):
        raw=json.dumps([{"ifname":"s1-eth1","ifindex":42,"stats64":{"rx":{"bytes":-1,"packets":500}}}])
        for interface in ("s1-eth1","s1-eth2"):
            with self.assertRaises(ValueError):
                parse_counter(raw,interface)

    def test_schedule_dev_determinism(self):
        for scenario in ("stable","variable","bursty"):
            a=collection_schedule(self.profile,self.workload,self.topology,scenario,201,"development")
            b=collection_schedule(self.profile,self.workload,self.topology,scenario,201,"development")
            self.assertEqual(a,b)
            self.assertEqual(a["duration_seconds"],600)
            self.assertEqual(len(a["flows"]["bulk"]["segments"]),120)
            self.assertEqual(canonical_hash(a),canonical_hash(b))
            for f in a["flows"].values():
                self.assertEqual(sum(x["scheduled_packets"] for x in f["segments"]),f["total_scheduled_packets"])

    def test_different_variable_seed(self):
        a=collection_schedule(self.profile,self.workload,self.topology,"variable",201,"development")
        b=collection_schedule(self.profile,self.workload,self.topology,"variable",202,"development")
        self.assertNotEqual([x["requested_bps"] for x in a["flows"]["bulk"]["segments"]],
                            [x["requested_bps"] for x in b["flows"]["bulk"]["segments"]])

    def test_reserved_seed_and_shift_rejected(self):
        for seed, scenario, purpose in ((1001,"stable","pilot"),(1001,"variable","development"),
                                        (201,"shifted","development"),(101,"variable","development")):
            with self.assertRaises(ValueError):
                collection_schedule(self.profile,self.workload,self.topology,scenario,seed,purpose)

    def test_aggregate_and_availability(self):
        rows=offered_rows("r",self.schedule,0,[self.boundary(0,1000),self.boundary(1,501000)],10000000)
        self.assertEqual(len(rows),12)
        self.assertAlmostEqual(rows[0]["offered_bps"],1600000)
        self.assertEqual(rows[0]["observation_status"],"VALID")
        self.assertGreater(rows[0]["available_monotonic"],rows[0]["scheduled_end_monotonic"])
        self.assertEqual(set(rows[0]),set(OFFERED_COLUMNS))
        self.assertIsNone(rows[1]["offered_bps"])
        self.assertEqual(rows[1]["h1_status"],"MISSING")

    def test_no_gap_bridging(self):
        rows=offered_rows("r",self.schedule,0,[self.boundary(0,1000),self.boundary(2,501000),self.boundary(3,601000)],10000000)
        self.assertEqual([x["observation_status"] for x in rows[:3]],["INVALID","INVALID","VALID"])
        self.assertAlmostEqual(rows[2]["offered_bps"],320000)

    def test_one_source_reset_invalidates_aggregate(self):
        a=self.boundary(0,1000); b=self.boundary(1,501000)
        b["sources"]["h2"]["packets"]=0
        rows=offered_rows("r",self.schedule,0,[a,b],10000000)
        self.assertEqual(rows[0]["h2_status"],"COUNTER_RESET")
        self.assertEqual(rows[0]["h1_status"],"VALID")
        self.assertIsNone(rows[0]["offered_bps"])

    def test_interface_change(self):
        a=self.boundary(0,1000); b=self.boundary(1,2000)
        b["sources"]["h2"]["ifindex"]=101
        self.assertEqual(counter_window(a,b,"h2")["status"],"INTERFACE_CHANGED")

    def test_nonpositive_counter_time(self):
        a=self.boundary(0,1000); b=self.boundary(1,2000)
        b["sources"]["h1"]["observed_monotonic"]=a["sources"]["h1"]["observed_monotonic"]
        self.assertEqual(counter_window(a,b,"h1")["status"],"INVALID")

    def test_invalid_boundary(self):
        a=self.boundary(0,1000); b=self.boundary(1,2000,"INVALID_TIMING")
        self.assertEqual(counter_window(a,b,"h1")["status"],"INVALID_BOUNDARY")

    def test_duplicate_boundary_reject(self):
        b=self.boundary(0,1000)
        with self.assertRaises(ValueError):
            offered_rows("r",self.schedule,0,[b,b],10000000)

    def test_late_boundary_no_command(self):
        command=Mock()
        b=sample_boundary(0,1,{"h1":"a","h2":"b"},self.profile,clock=lambda:2,runner=command)
        command.assert_not_called()
        self.assertEqual(b["sources"]["h1"]["status"],"MISSING")

    def test_counter_capture_and_timing(self):
        clock=iter([1,1.03,1.04,1.08,1.09]).__next__
        def run(argv, **kwargs):
            return subprocess.CompletedProcess(argv,0,json.dumps([{"ifname":argv[-1],"ifindex":42,
                    "stats64":{"rx":{"bytes":100,"packets":1}}}]),"")
        b=sample_boundary(0,1,{"h1":"a","h2":"b"},self.profile,clock=clock,runner=run)
        self.assertEqual(b["sources"]["h1"]["status"],"VALID")
        self.assertAlmostEqual(b["sources"]["h1"]["observed_monotonic"],1.015)
        self.assertEqual(b["sources"]["h2"]["status"],"VALID")

    def test_counter_command_failure(self):
        clock=iter([1,1.03,1.04,1.08,1.09]).__next__
        def run(argv,**kwargs):
            raise subprocess.TimeoutExpired(argv,.2)
        b=sample_boundary(0,1,{"h1":"a","h2":"b"},self.profile,clock=clock,runner=run)
        self.assertEqual(b["sources"]["h1"]["status"],"INVALID")

    def fixture_delivery(self):
        results={}
        for label in CLASSES:
            f=self.schedule["flows"][label]
            segments=[]; counts=[]; rtts=[]
            for x in f["segments"]:
                n=x["scheduled_packets"]
                segments.append(dict(index=x["index"],scheduled=n,attempted=n,accepted=n,missed=0,rejected=0))
                counts.append(n)
                if label=="delay_sensitive":
                    ts=int((x["start_offset_seconds"]+.1)*1e9)
                    rtts.append(dict(sequence=x["first_sequence"],send_monotonic_ns=ts,
                                     receive_monotonic_ns=ts+2_000_000,rtt_ms=2.0))
            # First bulk cohort loses 1 accepted packet and one from a later
            # cohort is received in the tail; explicit independent accounting.
            if label=="bulk":
                counts[0]-=1
            arrivals=counts.copy()
            tail=0
            if label=="bulk":
                arrivals[-1]-=1; tail=1
            results[label]={
                "sender":{"role":"sender","class":label,"schedule_sha256":canonical_hash(self.schedule),
                          "segments":segments,"rtt_samples":rtts},
                "receiver":{"role":"receiver","class":label,"schedule_sha256":canonical_hash(self.schedule),
                            "received_by_send_segment":counts,"arrival_window_packets":arrivals,
                            "tail_packets":tail,"invalid_packets":0,"early_packets":0}}
        return results

    def test_delivery_cohort_join_and_tail(self):
        results=self.fixture_delivery()
        rows=delivery_rows("r",self.schedule,results,{1:0,2:0},{1:1000,2:2000},0,63)
        self.assertEqual(len(rows),24)
        self.assertEqual(len({(x["run_id"],x["window_index"],x["traffic_class"]) for x in rows}),24)
        self.assertEqual(set(rows[0]),set(DELIVERY_COLUMNS))
        self.assertEqual(rows[0]["p95_rtt_ms"],2)
        self.assertEqual(rows[1]["lost_accepted_packets"],1)
        self.assertEqual(rows[1]["loss_fraction"],1/rows[1]["accepted_packets"])
        self.assertEqual(rows[-1]["lost_accepted_packets"],0)
        self.assertEqual(rows[-1]["arrival_window_packets"],rows[-1]["accepted_packets"]-1)
        self.assertIsNone(rows[1]["mean_rtt_ms"])
        self.assertEqual(rows[1]["retransmission_status"],"NOT_APPLICABLE_UDP")
        self.assertEqual(rows[0]["available_monotonic"],63)

    def test_delivery_before_tail_rejected(self):
        with self.assertRaises(ValueError):
            delivery_rows("r",self.schedule,self.fixture_delivery(),{1:0,2:0},{1:1,2:1},0,60)

    def test_rtt_duplicate_rejected(self):
        results=self.fixture_delivery()
        samples=results["delay_sensitive"]["sender"]["rtt_samples"]
        samples.append(copy.deepcopy(samples[0]))
        with self.assertRaises(ValueError):
            delivery_rows("r",self.schedule,results,{1:0,2:0},{1:1,2:1},0,63)

    def test_percentile(self):
        self.assertIsNone(percentile([], .95))
        self.assertAlmostEqual(percentile([1,2,3,4,5], .95),4.8)

    def test_full_persisted_audit_and_corruption_rejection(self):
        import importlib.util
        import shutil
        from sdn_fyp.telemetry import checksum
        from sdn_fyp.workload import verify_delivery
        spec=importlib.util.spec_from_file_location("telemetry_audit",ROOT/"scripts/audit_mininet_telemetry.py")
        module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        inputs=("configs/scenarios/mininet_telemetry_dev.json","configs/scenarios/mininet_development.json",
                "configs/mininet_topology.json","scripts/collect_mininet_telemetry.py","src/sdn_fyp/telemetry.py",
                "src/sdn_fyp/workload_probe.py","src/sdn_fyp/workload.py","src/sdn_fyp/topology.py",
                "src/sdn_fyp/topology_probe.py","src/sdn_fyp/ovs.py","src/sdn_fyp/config.py")
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            for name in inputs:
                (root/name).parent.mkdir(parents=True,exist_ok=True)
                shutil.copyfile(ROOT/name,root/name)
            folder=root/"data/raw/mininet/telemetry_dev_v1/pilot/synthetic"
            folder.mkdir(parents=True)
            def dump(name,value):
                (folder/name).write_text(json.dumps(value))
            dump("schedule.json",self.schedule)
            boundaries=[]
            interfaces={}
            for i in range(13):
                b=self.boundary(i,500000*i,jitter=.01)
                for h,r in b["sources"].items():
                    t=b["scheduled_monotonic"]
                    r["read_start_monotonic"]=t
                    r["read_end_monotonic"]=t+.02
                    r["observed_monotonic"]=(t+(t+.02))/2
                    r["jitter_seconds"]=r["observed_monotonic"]-t
                    r["returncode"]=0
                    r["stdout"]=json.dumps([{"ifname":r["interface"],"ifindex":r["ifindex"],
                                 "stats64":{"rx":{"bytes":r["bytes"],"packets":r["packets"]}}}])
                    interfaces[h]={"switch":r["interface"]}
                boundaries.append(b)
            (folder/"counter_boundaries.jsonl").write_text("".join(json.dumps(b)+"\n" for b in boundaries))
            offered=offered_rows("synthetic",self.schedule,0,boundaries,self.topology["capacity_bps"])
            write_csv(folder/"offered_windows.csv",OFFERED_COLUMNS,offered)
            results=self.fixture_delivery()
            processes={}
            for label in CLASSES:
                for role in ("sender","receiver"):
                    name=role+"_"+label
                    dump(name+".json",results[label][role])
                    (folder/(name+".stderr.log")).write_text("")
                    (folder/(name+".events.jsonl")).write_text("{}\n")
                    processes[name]={"returncode":0}
                (folder/("receiver_"+label+".ready")).write_text("READY\n")
            before={1:0,2:0}; after={1:1000,2:2000}
            delivery=delivery_rows("synthetic",self.schedule,results,before,after,0,63)
            write_csv(folder/"delivery_windows.csv",DELIVERY_COLUMNS,delivery)
            manifest=dict(run_id="synthetic",purpose="pilot",scenario="variable",seed=102,
                          status="PASS",cleanup={"status":"PASS","errors":[]},final_data_accessed=False,
                          input_sha256={name:checksum(root/name) for name in inputs},
                          files_sha256={p.name:checksum(p) for p in folder.iterdir()},
                          schedule_sha256=canonical_hash(self.schedule),validated_topology=self.topology,
                          profile=self.profile,topology={"interfaces":interfaces},processes=processes,
                          expected_windows=12,scheduled_start_monotonic=0,delivery_available_monotonic=63,
                          queue_bytes_before=before,queue_bytes_after=after,
                          workload_summary=verify_delivery(self.schedule,results,before,after),
                          valid_offered_windows=12,invalid_offered_windows=0,valid_offered_fraction=1,
                          delivery_rows=24,recorded_boundaries=13,
                          mean_valid_offered_bps=sum(r["offered_bps"] for r in offered)/12)
            dump("telemetry_manifest.json",manifest)
            module.audit(root,"pilot","synthetic")
            with (folder/"offered_windows.csv").open("a") as stream:
                stream.write("corrupt\n")
            with self.assertRaises(ValueError):
                module.audit(root,"pilot","synthetic")

    def test_missing_csv_blank_and_no_overwrite(self):
        rows=offered_rows("r",self.schedule,0,[],10000000)
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"offered.csv"
            write_csv(p,OFFERED_COLUMNS,rows)
            import csv
            with p.open() as stream:
                saved=list(csv.DictReader(stream))
            self.assertEqual(saved[0]["offered_bps"],"")
            self.assertEqual(saved[0]["observation_status"],"INVALID")
            with self.assertRaises(FileExistsError):
                write_csv(p,OFFERED_COLUMNS,rows)


if __name__ == "__main__":
    unittest.main()
