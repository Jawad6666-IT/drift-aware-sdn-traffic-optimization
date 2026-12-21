#!/usr/bin/env python3
"""Run one development-only closed-loop Mininet pilot."""
import argparse
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/"src"))
from sdn_fyp.enforcement import Actuator, OwnedQueue, settings
from sdn_fyp.policy import MODES
from sdn_fyp.pilot import Loop, frozen, score
from sdn_fyp.telemetry import percentile
from sdn_fyp.topology import TopologyManager
from sdn_fyp.workload import CLASSES, canonical_hash, require, verify_delivery
from sdn_fyp.telemetry import (HOSTS, OFFERED_COLUMNS, DELIVERY_COLUMNS, load_profile,
                              collection_schedule, sample_boundary, offered_rows,
                              delivery_rows, checksum, write_csv)


def write_json(path, value):
    with path.open("x") as stream:
        json.dump(value, stream, indent=2, allow_nan=False)
        stream.write("\n")


def execute(t, schedule, profile, out, evidence, actuator, bundle):
    time.sleep(t.cfg["verification"]["warmup_seconds"])
    before = t.ovs.queue_bytes(t.cfg["switch"], t.ports["h3"])
    evidence["queue_bytes_before"] = before
    start = time.monotonic() + 5
    end = start + schedule["duration_seconds"]
    evidence["scheduled_start_monotonic"] = start
    evidence["scheduled_end_monotonic"] = end
    step = schedule["sample_seconds"]
    count = schedule["duration_seconds"] // step
    evidence["expected_windows"] = count
    interfaces = {h: t.interfaces[h]["switch"] for h in HOSTS}
    require(len(set(interfaces.values())) == len(HOSTS), "duplicate upstream interface")
    loop = Loop(actuator, bundle, start, count)
    rows = []
    jobs = {}
    logs = evidence["processes"]
    env = dict(os.environ, PYTHONPATH=str(ROOT/"src"))
    boundaries = []
    evidence["_jobs"] = jobs

    def spawn(role, label):
        key = role+"_"+label
        host = "h3" if role == "receiver" else schedule["flows"][label]["host"]
        stdout, stderr = out/(key+".json"), out/(key+".stderr.log")
        ready = out/(key+".ready")
        args = [sys.executable, "-m", "sdn_fyp.workload_probe", role, label,
                str(out/"schedule.json"), repr(start), str(ready)]
        logs[key] = {"host": host, "argv": args, "stdout": stdout.name, "stderr": stderr.name,
                     "events": ready.with_suffix(".events.jsonl").name, "launch_monotonic": time.monotonic()}
        with stdout.open("x") as o, stderr.open("x") as e:
            p = t.hosts[host].popen(args, stdout=o, stderr=e, env=env)
        t.processes.append(p)
        jobs[key] = p
        logs[key]["pid"] = p.pid

    def poll():
        for name, p in jobs.items():
            rc = p.poll()
            if rc is not None and "returncode" not in logs[name]:
                now = time.monotonic()
                logs[name].update(returncode=rc, observed_exit_monotonic=now)
                require(rc == 0, f"process_failed:{name}:exit={rc}")
                minimum_end = end + (schedule["tail_seconds"] if name.startswith("receiver_")
                                     or name == "sender_delay_sensitive" else 0)
                require(now >= minimum_end-.05, f"process_exited_early:{name}")

    try:
        with (out/"counter_boundaries.jsonl").open("x", buffering=1) as counter_log, (out/"ticks.jsonl").open("x", buffering=1) as ticks:
            for label in CLASSES:
                spawn("receiver", label)
            while not all((out/("receiver_"+label+".ready")).is_file() for label in CLASSES):
                poll()
                require(time.monotonic() < start-1.5, "receiver readiness timeout")
                time.sleep(.05)
            for label in CLASSES:
                spawn("sender", label)
            poll()
            require(time.monotonic() < start, "sender startup exceeded lead time")
            index = 0
            while index <= count or any(p.poll() is None for p in jobs.values()) or any(
                    "returncode" not in logs[k] for k in jobs):
                poll()
                if index <= count and time.monotonic() >= start+index*step:
                    sample = sample_boundary(index, start+index*step, interfaces, profile)
                    counter_log.write(json.dumps(sample, allow_nan=False)+"\n")
                    boundaries.append(sample)
                    if index:
                        window = offered_rows(evidence["run_id"], schedule, start,
                                              boundaries[-2:], t.cfg["capacity_bps"])[index-1]
                        tick = loop.tick(window)
                        ticks.write(json.dumps(tick, allow_nan=False)+"\n")
                        rows.append(tick)
                    index += 1
                    if index == 1 or index == count+1 or (index-1) % 12 == 0:
                        print(f"Counter boundaries recorded: {index}/{count+1}", flush=True)
                    continue
                require(time.monotonic() <= end+schedule["tail_seconds"]+8, "collection timeout")
                time.sleep(.015)
        after = t.ovs.queue_bytes(t.cfg["switch"], t.ports["h3"])
        evidence["queue_bytes_after"] = after
        results = {label: {role: json.loads((out/(role+"_"+label+".json")).read_text())
                           for role in ("sender", "receiver")} for label in CLASSES}
        evidence["workload_summary"] = verify_delivery(schedule, results, before, after)
        # All retrospective metrics become available only after the tail and raw log read.
        available = time.monotonic()
        delivery = delivery_rows(evidence["run_id"], schedule, results, before, after, start, available)
        write_csv(out/"delivery_windows.csv", DELIVERY_COLUMNS, delivery)
        evidence["delivery_rows"] = len(delivery)
        evidence["scores"] = score(rows)
        rtts = [v["rtt_ms"] for v in results["delay_sensitive"]["sender"]["rtt_samples"]]
        require(rtts, "No RTT samples")
        evidence["metrics"] = dict(rtt_count=len(rtts), mean_rtt_ms=sum(rtts)/len(rtts),
            p95_rtt_ms=percentile(rtts, .95), actions=actuator.snapshot.applied_actions,
            decisions=len(rows)-1, max_loop_seconds=max(r["finish"]-r["begin"] for r in rows),
            mean_decision_seconds=sum(r["decision_seconds"] for r in rows[:-1])/(len(rows)-1),
            valid_over_capacity_seconds=5*sum(r["observation"]["status"]=="VALID" and
                r["observation"]["offered_bps"]>t.cfg["capacity_bps"] for r in rows))
        for label in CLASSES:
            group = [r for r in delivery if r["traffic_class"]==label]
            evidence["metrics"][label] = dict(
                throughput_bps=sum(r["receiver_payload_bps"] for r in group)/count,
                loss_fraction=sum(r["lost_accepted_packets"] for r in group)/
                              sum(r["accepted_packets"] for r in group))
        evidence["delivery_available_monotonic"] = available
    finally:
        # Always account for every scheduled window once the run has a common start,
        # even when a generator fails; unavailable boundaries never become zero.
        offered = offered_rows(evidence["run_id"], schedule, start, boundaries, t.cfg["capacity_bps"])
        write_csv(out/"offered_windows.csv", OFFERED_COLUMNS, offered)
        valid = sum(row["observation_status"] == "VALID" for row in offered)
        evidence["offered_windows"] = len(offered)
        evidence["valid_offered_windows"] = valid
        evidence["invalid_offered_windows"] = len(offered)-valid
        evidence["recorded_boundaries"] = len(boundaries)
        evidence["valid_offered_fraction"] = valid/len(offered)
        evidence["mean_valid_offered_bps"] = sum(row["offered_bps"] for row in offered
                                                 if row["observation_status"] == "VALID")/valid if valid else None
    require(evidence["recorded_boundaries"] == count+1, "missing boundary records")
    require(evidence["valid_offered_fraction"] >= profile["min_valid_aggregate_fraction"],
            "valid upstream coverage below pilot gate")
    require(evidence["delivery_rows"] == count*2, "delivery join incomplete")
    require(evidence["mean_valid_offered_bps"] > 0, "no observed upstream traffic")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--policy", required=True, choices=MODES)
    parser.add_argument("--config", required=True, choices=["configs/scenarios/mininet_telemetry_dev.json"])
    parser.add_argument("--preflight", action="store_true")
    parser.add_argument("--audit", action="store_true")
    parser.add_argument("--scenario", required=True, choices=["stable", "variable", "bursty"])
    parser.add_argument("--seed", required=True, type=int)
    a = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", a.run_id):
        parser.error("invalid run identifier")
    if not (a.preflight or a.audit) and os.geteuid() != 0:
        parser.error("sudo required in the dedicated idle SDN VM")
    require(a.seed in (207,208,209), "Development pilot seeds 207-209 only")
    config_path = ROOT/a.config
    workload_path = ROOT/"configs/scenarios/mininet_development.json"
    topology_path = ROOT/"configs/mininet_topology.json"
    profile = load_profile(config_path)
    policy, topology, cfg = settings(ROOT)
    bundle = frozen(ROOT, policy)
    workload = json.loads(workload_path.read_text())
    schedule = collection_schedule(profile, workload, topology, a.scenario, a.seed, "development")
    schedule_hash = canonical_hash(schedule)
    require(schedule == collection_schedule(profile, workload, topology, a.scenario, a.seed, "development"),
            "schedule not reproducible")
    out = ROOT/"reports/mininet/backend_pilots_v1"/a.run_id
    inputs = {str(p.relative_to(ROOT)): checksum(p) for p in [
        *sorted((ROOT/"src/sdn_fyp").glob("*.py")), Path(__file__).resolve(),
        config_path, workload_path, topology_path,
        *(ROOT/"configs"/("mininet_"+k+".json") for k in
          ("models","policy","drift","enforcement")),
        ROOT/"reports/offline/mininet_drift_v1/drift_manifest.json",
        ROOT/"artifacts/models/mininet_v1/model_manifest.json",
        ROOT/"artifacts/calibration/mininet_v1/calibration_manifest.json"]}
    if a.audit:
        m = json.loads((out/"pilot_manifest.json").read_text())
        require(m["status"]=="PASS" and m["run_id"]==a.run_id and m["policy"]==a.policy
                and m["schedule_sha256"]==schedule_hash and m["input_sha256"]==inputs
                and m["restoration"]=="RESTORED" and m["cleanup"]=={"status":"PASS","errors":[]}
                and m["final_data_accessed"] is False, "Audit identity or cleanup failed")
        require(m["files_sha256"]=={p.name:checksum(p) for p in out.iterdir()
                if p.is_file() and p.name!="pilot_manifest.json"}, "Pilot files changed")
        rows = [json.loads(x) for x in (out/"ticks.jsonl").read_text().splitlines()]
        decisions = [e for e in m["events"] if e["phase"]=="DECISION"]
        require(len(rows)==120 and len(decisions)==119 and m["delivery_rows"]==240
                and m["recorded_boundaries"]==121 and m["valid_offered_fraction"]>=.95
                and [r["index"] for r in rows]==list(range(120))
                and score(rows)==m["scores"] and m["metrics"]["actions"]==
                sum(e["status"]=="APPLIED" for e in decisions)<=policy.action_budget,
                "Pilot accounting failed")
        print("PILOT_AUDIT_OK", checksum(out/"pilot_manifest.json"))
        return 0
    require(not out.exists(), "Run ID already used")
    if a.preflight:
        print("PILOT_PREFLIGHT_OK", a.policy, schedule_hash)
        return 0
    with open("/run/lock/sdn_fyp_topology.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX|fcntl.LOCK_NB)
        actuator = None
        out.mkdir(parents=True, exist_ok=False)
        evidence = {"run_id": a.run_id, "purpose": "development", "scope": "Integrated pilot only",
                    "status": "FAIL", "scenario": a.scenario, "seed": a.seed, "processes": {},
                    "profile": profile, "schedule_sha256": schedule_hash, "validated_topology": topology,
                    "start_utc": datetime.now(timezone.utc).isoformat(),
                    "offered_rate_basis": "sum of source-facing switch RX byte differences / actual monotonic elapsed time",
                    "receiver_rate_basis": "unique UDP payload bytes in arrival window / scheduled duration",
                    "loss_basis": "accepted send cohort minus unique receiver delivery after tail / accepted send cohort",
                    "rtt_basis": "sender-clock UDP echo RTT, grouped by send cohort, not one-way latency",
                    "final_data_accessed": False,
                    "input_sha256": inputs, "events": [], "policy": a.policy,
                    "model_versions": bundle[0]["versions"]}
        t = None

        def stop(signum, frame):
            raise KeyboardInterrupt(f"signal {signum}")

        old = signal.signal(signal.SIGTERM, stop)
        try:
            write_json(out/"schedule.json", schedule)
            t = TopologyManager(topology, evidence)
            t.start()
            actuator = Actuator(OwnedQueue(t, policy, cfg), policy, a.run_id, a.policy, evidence["events"])
            require(actuator.reconcile()["status"]=="VERIFIED", "Baseline failed")
            execute(t, schedule, profile, out, evidence, actuator, bundle)
            evidence["status"] = "VERIFIED_PENDING_CLEANUP"
        except BaseException as exc:
            evidence["error"] = f"{type(exc).__name__}: {exc}"
            traceback.print_exc()
        finally:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            jobs = evidence.pop("_jobs", {})
            try:
                try:
                    if actuator:
                        evidence["restoration"] = actuator.restore()["status"]
                finally:
                    clean = t.close() if t else True
                if t is None:
                    evidence["cleanup"] = {"status": "NOT_STARTED", "errors": []}
                evidence["status"] = "PASS" if clean and evidence.get("restoration")=="RESTORED" and evidence["status"] == "VERIFIED_PENDING_CLEANUP" else "FAIL"
            except BaseException as exc:
                evidence["status"] = "FAIL"
                evidence["cleanup_exception"] = str(exc)
            finally:
                for name, job in jobs.items():
                    if "returncode" not in evidence["processes"][name]:
                        evidence["processes"][name].update(returncode=job.poll(),
                            observed_exit_monotonic=time.monotonic(), terminated_during_cleanup=True)
                signal.signal(signal.SIGTERM, old)
                evidence["end_utc"] = datetime.now(timezone.utc).isoformat()
                evidence["files_sha256"] = {p.name: checksum(p) for p in sorted(out.iterdir()) if p.is_file()}
                write_json(out/"pilot_manifest.json", evidence)
        print(json.dumps({k: evidence.get(k) for k in (
            "status","purpose","scenario","seed","schedule_sha256","expected_windows",
            "offered_windows","valid_offered_windows","invalid_offered_windows","recorded_boundaries",
            "valid_offered_fraction","mean_valid_offered_bps","delivery_rows","workload_summary",
            "error","cleanup","restoration","metrics","scores")}, indent=2))
        print("Evidence:", out/"pilot_manifest.json")
        print("MININET_PILOT_VERIFIED" if evidence["status"]=="PASS" else "MININET_PILOT_FAILED")
        return 0 if evidence["status"]=="PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
