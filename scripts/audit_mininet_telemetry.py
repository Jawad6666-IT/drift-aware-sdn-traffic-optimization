#!/usr/bin/env python3
"""Read-only independent reconstruction of a successful telemetry run."""
import argparse
import csv
import json
import math
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/"src"))
from sdn_fyp.config import load_topology
from sdn_fyp.workload import CLASSES, canonical_hash, require, verify_delivery
from sdn_fyp.telemetry import (HOSTS, OFFERED_COLUMNS, DELIVERY_COLUMNS, load_profile,
                              collection_schedule, offered_rows, delivery_rows, checksum, parse_counter)


def compare_csv(path, columns, rows):
    with path.open(newline="") as stream:
        reader = csv.DictReader(stream)
        require(reader.fieldnames == list(columns), "CSV schema mismatch")
        saved = list(reader)
    expected = [{k: "" if row[k] is None else str(row[k]) for k in columns} for row in rows]
    require(saved == expected, f"CSV reconstruction mismatch: {path.name}")


def audit(root, purpose, run_id):
    require(purpose in ("pilot", "development") and
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", run_id), "invalid run path")
    folder = root/"data/raw/mininet/telemetry_dev_v1"/purpose/run_id
    manifest = json.loads((folder/"telemetry_manifest.json").read_text())
    require(manifest["status"] == "PASS" and manifest["cleanup"] == {"status":"PASS","errors":[]},
            "run or cleanup not successful")
    require(manifest["run_id"] == run_id and manifest["purpose"] == purpose and
            manifest["final_data_accessed"] is False, "run identity/scope mismatch")
    expected_inputs = {
        "configs/scenarios/mininet_telemetry_dev.json", "configs/scenarios/mininet_development.json",
        "configs/mininet_topology.json", "scripts/collect_mininet_telemetry.py",
        "src/sdn_fyp/telemetry.py", "src/sdn_fyp/workload_probe.py", "src/sdn_fyp/workload.py",
        "src/sdn_fyp/topology.py", "src/sdn_fyp/topology_probe.py", "src/sdn_fyp/ovs.py", "src/sdn_fyp/config.py"}
    require(set(manifest["input_sha256"]) == expected_inputs, "input inventory mismatch")
    for name, digest in manifest["input_sha256"].items():
        require(checksum(root/name) == digest, f"source changed: {name}")
    require(set(manifest["files_sha256"]) ==
            {p.name for p in folder.iterdir() if p.is_file() and p.name != "telemetry_manifest.json"},
            "output inventory mismatch")
    required_outputs = {"schedule.json", "counter_boundaries.jsonl", "offered_windows.csv", "delivery_windows.csv"}
    for label in CLASSES:
        for role in ("sender", "receiver"):
            name = role+"_"+label
            required_outputs.update({name+".json", name+".stderr.log", name+".events.jsonl"})
        required_outputs.add("receiver_"+label+".ready")
    require(required_outputs <= set(manifest["files_sha256"]), "required raw evidence absent")
    for name, digest in manifest["files_sha256"].items():
        require(checksum(folder/name) == digest, f"output changed: {name}")
    schedule = json.loads((folder/"schedule.json").read_text())
    profile = load_profile(root/"configs/scenarios/mininet_telemetry_dev.json")
    topology = load_topology(root/"configs/mininet_topology.json")
    workload = json.loads((root/"configs/scenarios/mininet_development.json").read_text())
    require(manifest["validated_topology"] == topology and manifest["profile"] == profile,
            "configuration mismatch")
    require(canonical_hash(schedule) == manifest["schedule_sha256"] and
            schedule == collection_schedule(profile, workload, topology, manifest["scenario"], manifest["seed"], purpose),
            "schedule mismatch")
    count = schedule["duration_seconds"]//schedule["sample_seconds"]
    require(count == manifest["expected_windows"], "window count mismatch")
    start = manifest["scheduled_start_monotonic"]
    boundaries = [json.loads(line) for line in (folder/"counter_boundaries.jsonl").read_text().splitlines()]
    require([b["boundary_index"] for b in boundaries] == list(range(count+1)), "boundary sequence mismatch")
    for b in boundaries:
        require(set(b["sources"]) == set(HOSTS), "source boundary inventory mismatch")
        for host, rec in b["sources"].items():
            require(rec["interface"] == manifest["topology"]["interfaces"][host]["switch"], "interface mismatch")
            if rec["status"] == "VALID":
                parsed = parse_counter(rec["stdout"], rec["interface"])
                require(rec["returncode"] == 0 and all(rec[k] == v for k,v in parsed.items()),
                        "counter raw output mismatch")
                begin, end = rec["read_start_monotonic"], rec["read_end_monotonic"]
                require(0 <= end-begin <= profile["max_counter_read_seconds"] and
                        0 <= begin-b["scheduled_monotonic"] and
                        end-b["scheduled_monotonic"] <= profile["max_boundary_lateness_seconds"],
                        "counter timing does not qualify")
                require(math.isclose(rec["observed_monotonic"],(begin+end)/2,rel_tol=0,abs_tol=1e-9) and
                        math.isclose(rec["jitter_seconds"],rec["observed_monotonic"]-b["scheduled_monotonic"],
                                     rel_tol=0,abs_tol=1e-9), "counter timing mismatch")
    offered = offered_rows(run_id, schedule, start, boundaries, topology["capacity_bps"])
    compare_csv(folder/"offered_windows.csv", OFFERED_COLUMNS, offered)
    processes = manifest["processes"]
    require(set(processes) == {role+"_"+label for label in CLASSES for role in ("sender","receiver")} and
            all(p["returncode"] == 0 for p in processes.values()), "process failure")
    results = {label:{role:json.loads((folder/(role+"_"+label+".json")).read_text())
                       for role in ("sender","receiver")} for label in CLASSES}
    before = {int(k): v for k,v in manifest["queue_bytes_before"].items()}
    after = {int(k): v for k,v in manifest["queue_bytes_after"].items()}
    require(verify_delivery(schedule, results, before, after) == manifest["workload_summary"], "workload mismatch")
    delivered = delivery_rows(run_id, schedule, results, before, after, start, manifest["delivery_available_monotonic"])
    compare_csv(folder/"delivery_windows.csv", DELIVERY_COLUMNS, delivered)
    valid = sum(row["observation_status"]=="VALID" for row in offered)
    require(len(offered)==count and len(delivered)==count*2 and valid/count >= profile["min_valid_aggregate_fraction"] and
            valid==manifest["valid_offered_windows"] and len(offered)-valid==manifest["invalid_offered_windows"] and
            len(delivered)==manifest["delivery_rows"] and len(boundaries)==manifest["recorded_boundaries"],
            "manifest accountability mismatch")
    mean = sum(row["offered_bps"] for row in offered if row["observation_status"]=="VALID")/valid
    require(math.isclose(mean, manifest["mean_valid_offered_bps"]) and valid/count == manifest["valid_offered_fraction"],
            "summary mismatch")
    print(f"{run_id}: {valid}/{count} valid offered windows, {len(delivered)} class delivery rows, mean {mean:.2f} bps")
    print("MININET_TELEMETRY_EVIDENCE_VERIFIED")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--purpose", required=True, choices=["pilot","development"])
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args()
    audit(ROOT, args.purpose, args.run_id)
