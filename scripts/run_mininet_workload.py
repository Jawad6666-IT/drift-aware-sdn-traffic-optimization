#!/usr/bin/env python3
"""Execute an isolated development workload; never overwrite a prior run."""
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
from sdn_fyp.config import load_topology
from sdn_fyp.topology import TopologyManager
from sdn_fyp.workload import CLASSES, build_schedule, canonical_hash, verify_delivery, require


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, allow_nan=False)+"\n")


def execute(t, schedule, out, evidence, fault):
    time.sleep(t.cfg["verification"]["warmup_seconds"])
    before = t.ovs.queue_bytes(t.cfg["switch"], t.ports["h3"])
    evidence["queue_bytes_before"] = before
    start = time.monotonic()+5
    end = start+schedule["duration_seconds"]
    evidence["scheduled_start_monotonic"] = start
    evidence["scheduled_end_monotonic"] = end
    jobs = {}
    logs = evidence["processes"]
    env = dict(os.environ, PYTHONPATH=str(ROOT/"src"))
    def spawn(role,label):
        key = role+"_"+label
        host = "h3" if role=="receiver" else schedule["flows"][label]["host"]
        stdout, stderr = out/(key+".json"), out/(key+".stderr.log")
        ready = out/(key+".ready")
        args=[sys.executable,"-m","sdn_fyp.workload_probe",role,label,str(out/"schedule.json"),repr(start),str(ready)]
        logs[key] = {"host":host,"argv":args,"stdout":stdout.name,"stderr":stderr.name,"events":ready.with_suffix(".events.jsonl").name,"launch_monotonic":time.monotonic()}
        with stdout.open("x") as o, stderr.open("x") as e:
            p=t.hosts[host].popen(args,stdout=o,stderr=e,env=env)
        t.processes.append(p)
        jobs[key]=p
        logs[key]["pid"]=p.pid
    def poll():
        for name,p in jobs.items():
            rc=p.poll()
            if rc is not None and "returncode" not in logs[name]:
                logs[name].update(returncode=rc, observed_exit_monotonic=time.monotonic())
                if rc:
                    raise RuntimeError(f"process_failed:{name}:exit={rc}")
                minimum_end=end + (schedule["tail_seconds"] if name.startswith("receiver_") or name=="sender_delay_sensitive" else 0)
                if time.monotonic() < minimum_end-.05:
                    raise RuntimeError(f"process_exited_early:{name}")
    try:
        for label in CLASSES:
            spawn("receiver",label)
        while not all((out/("receiver_"+label+".ready")).is_file() for label in CLASSES):
            poll()
            require(time.monotonic() < start-1.5,"receiver readiness timeout")
            time.sleep(.05)
        for label in CLASSES:
            spawn("sender",label)
        poll()
        require(time.monotonic() < start, "sender startup exceeded schedule lead time")
        faulted=False
        while any(p.poll() is None for p in jobs.values()) or any("returncode" not in logs[k] for k in jobs):
            if fault and not faulted and time.monotonic() >= start+schedule["duration_seconds"]/2:
                victim=jobs["sender_"+fault]
                require(victim.poll() is None,"fault victim not alive")
                victim.terminate()
                faulted=True
                evidence["fault_injected"]={"class":fault,"monotonic":time.monotonic(),"signal":"SIGTERM"}
            poll()
            require(time.monotonic() <= end+schedule["tail_seconds"]+8,"workload timeout")
            time.sleep(.05)
        results = {label:{role:json.loads((out/(role+"_"+label+".json")).read_text()) for role in ("sender","receiver")} for label in CLASSES}
        after=t.ovs.queue_bytes(t.cfg["switch"],t.ports["h3"])
        evidence["queue_bytes_after"]=after
        evidence["summary"]=verify_delivery(schedule,results,before,after)
        if fault:
            raise RuntimeError("fault injection failed to identify process failure")
    finally:
        # Preserve exit codes even for canceled peers; topology close will perform final scoped cleanup.
        for name,p in jobs.items():
            if p.poll() is not None and "returncode" not in logs[name]:
                logs[name].update(returncode=p.returncode,observed_exit_monotonic=time.monotonic())
        evidence["_jobs"]=jobs


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--run-id",required=True)
    p.add_argument("--scenario",required=True,choices=["stable","variable","bursty"])
    p.add_argument("--seed",required=True,type=int)
    p.add_argument("--fault-stop",choices=CLASSES)
    a=p.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}",a.run_id):
        p.error("invalid run identifier")
    if os.geteuid()!=0:
        p.error("sudo required in dedicated idle SDN VM")
    with open("/run/lock/sdn_fyp_topology.lock","a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        out=ROOT/"reports/mininet/workload_verification"/a.run_id
        out.mkdir(parents=True,exist_ok=False)
        evidence={"run_id":a.run_id,"scope":"FR002/UC002 pilot only","status":"FAIL",
                  "start_utc":datetime.now(timezone.utc).isoformat(),"processes":{},"fault_requested":a.fault_stop}
        t=None
        def stop(signum,frame):
            raise KeyboardInterrupt(f"signal {signum}")
        old=signal.signal(signal.SIGTERM,stop)
        try:
            topology=load_topology(ROOT/"configs/mininet_topology.json")
            cfg=json.loads((ROOT/"configs/scenarios/mininet_development.json").read_text())
            schedule=build_schedule(cfg,a.scenario,a.seed,topology)
            evidence["schedule_sha256"]=canonical_hash(schedule)
            evidence["schedule_reproducible"]=schedule==build_schedule(cfg,a.scenario,a.seed,topology)
            require(evidence["schedule_reproducible"],"schedule not reproducible")
            write_json(out/"schedule.json",schedule)
            evidence["validated_topology"]=topology
            t=TopologyManager(topology,evidence)
            t.start()
            execute(t,schedule,out,evidence,a.fault_stop)
            evidence["status"]="VERIFIED_PENDING_CLEANUP"
        except BaseException as exc:
            evidence["error"]=f"{type(exc).__name__}: {exc}"
            traceback.print_exc()
        finally:
            signal.signal(signal.SIGTERM,signal.SIG_IGN)
            jobs=evidence.pop("_jobs",{})
            try:
                clean=t.close() if t else True
                if t is None:
                    evidence["cleanup"]={"status":"NOT_STARTED","errors":[]}
                if clean and evidence["status"]=="VERIFIED_PENDING_CLEANUP":
                    evidence["status"]="PASS"
                else:
                    evidence["status"]="FAIL"
            except BaseException as exc:
                evidence["status"]="FAIL"
                evidence["cleanup_exception"]=str(exc)
            finally:
                for name,job in jobs.items():
                    if "returncode" not in evidence["processes"][name]:
                        evidence["processes"][name].update(returncode=job.poll(),observed_exit_monotonic=time.monotonic(),terminated_during_cleanup=True)
                signal.signal(signal.SIGTERM,old)
                evidence["end_utc"]=datetime.now(timezone.utc).isoformat()
                write_json(out/"workload_manifest.json",evidence)
        # A deliberately killed generator is still a FAILED run, never a successful workload.
        print(json.dumps({"status":evidence["status"],"schedule_sha256":evidence.get("schedule_sha256"),
                          "summary":evidence.get("summary"),"error":evidence.get("error"),"cleanup":evidence.get("cleanup")},indent=2))
        print("Evidence:",out/"workload_manifest.json")
        print("MININET_WORKLOAD_VERIFIED" if evidence["status"]=="PASS" else "MININET_WORKLOAD_FAILED")
        return 0 if evidence["status"]=="PASS" else 1


if __name__=="__main__":
    raise SystemExit(main())
