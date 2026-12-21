"""FR003/UC003: upstream RX rates, explicit invalid windows, offline delivery metrics."""
from __future__ import annotations

import csv
import hashlib
import json
import math
import random
import subprocess
import time
from pathlib import Path
from copy import deepcopy

from .workload import CLASSES, build_schedule, canonical_hash, require, verify_delivery

HOSTS = ("h1", "h2")
COUNTER_FIELDS = ("bytes", "packets")
OFFERED_COLUMNS = (
    "run_id", "scenario", "seed", "window_index", "window_start_s", "window_end_s",
    "scheduled_start_monotonic", "scheduled_end_monotonic", "available_monotonic",
    "h1_interface", "h2_interface",
    "h1_elapsed_s", "h2_elapsed_s", "h1_start_jitter_s", "h1_end_jitter_s",
    "h2_start_jitter_s", "h2_end_jitter_s", "h1_delta_bytes", "h2_delta_bytes",
    "h1_offered_bps", "h2_offered_bps", "h1_status", "h2_status",
    "offered_bps", "observation_status", "offered_exceeds_capacity",
)
DELIVERY_COLUMNS = (
    "run_id", "scenario", "seed", "window_index", "window_start_s", "window_end_s",
    "traffic_class", "scheduled_packets", "attempted_packets", "accepted_packets",
    "missed_schedule_packets", "socket_rejected_packets", "received_send_cohort_packets",
    "arrival_window_packets", "receiver_payload_bps", "lost_accepted_packets",
    "loss_fraction", "loss_status", "rtt_count", "mean_rtt_ms", "p95_rtt_ms",
    "rtt_status", "transport_retransmissions", "retransmission_status",
    "measurement_status", "available_monotonic",
)


def load_profile(path):
    p = json.loads(Path(path).read_text())
    require(p["scope"] == "telemetry development only", "telemetry development only")
    require(p["sample_seconds"] == 5 and p["forecast_horizon_seconds"] == 30,
            "SRS sampling/horizon mismatch")
    require(p["pilot_duration_seconds"] == 60 and p["development_duration_seconds"] == 600,
            "unexpected development duration")
    require(p["pilot_seeds"] == [101, 102, 103] and
            p["development_seeds"] == list(range(201, 210)) and
            p["reserved_final_seeds"] == [1001, 1002, 1003], "seed scope mismatch")
    for key, expected in (
        ("max_boundary_lateness_seconds", .25),
        ("max_counter_read_seconds", .20),
        ("counter_command_timeout_seconds", .20),
        ("min_valid_aggregate_fraction", .95),
    ):
        require(p[key] == expected, f"unexpected initial pilot setting: {key}")
    return p


def collection_schedule(profile, workload_cfg, topology, scenario, seed, purpose):
    """Build longer development schedules without modifying the verified P12 pilot."""
    require(purpose in ("pilot", "development"), "invalid purpose")
    require(type(seed) is int and seed in profile[purpose + "_seeds"]
            and seed not in profile["reserved_final_seeds"], "seed not authorized")
    require(scenario in ("stable", "variable", "bursty"), "held-out scenario prohibited")
    # Reuse P12 validation/class identity/port assignment and rate bounds.
    config = deepcopy(workload_cfg)
    config["development_seeds"] = list(profile[purpose + "_seeds"])
    config["duration_seconds"] = 60
    spec = build_schedule(config, scenario, seed, topology)
    require(spec["sample_seconds"] == profile["sample_seconds"], "sampling mismatch")
    duration = profile[purpose + "_duration_seconds"]
    n = duration // spec["sample_seconds"]
    rng = random.Random(seed)
    scenario_config = config["scenarios"][scenario]
    if scenario == "stable":
        bulk = [scenario_config["bulk_bps"]] * n
    elif scenario == "variable":
        bulk = [rng.choice(scenario_config["bulk_choices_bps"]) for _ in range(n)]
    else:
        # Same development burst amplitudes; independent slots, not the final shift.
        burst_indices = set(rng.sample(range(1, n - 1), n // 3))
        bulk = [scenario_config["bulk_burst_bps"] if i in burst_indices
                else scenario_config["bulk_base_bps"] for i in range(n)]
    for label in CLASSES:
        flow = spec["flows"][label]
        rates = [config["flows"][label]["rate_bps"]] * n if label == "delay_sensitive" else bulk
        seq = 0
        segments = []
        for i, rate in enumerate(rates):
            require(type(rate) is int and 0 < rate <= 20_000_000, "invalid offered rate")
            step = spec["sample_seconds"]
            if i * step < flow["start_offset_seconds"]:
                rate = 0
            packets = rate * step // (8 * spec["payload_bytes"])
            segments.append(dict(index=i, start_offset_seconds=i*step, duration_seconds=step,
                                 requested_bps=rate, scheduled_packets=packets, first_sequence=seq))
            seq += packets
        flow["segments"] = segments
        flow["total_scheduled_packets"] = seq
    spec.update(profile=profile["profile"], duration_seconds=duration,
                scope="development only", purpose=purpose)
    return spec


def byte_rate(previous, current, elapsed):
    """No reset, missing or nonpositive elapsed can turn into zero traffic."""
    if previous is None or current is None or elapsed is None:
        return None, "MISSING"
    if (type(previous) is not int or type(current) is not int
            or previous < 0 or current < 0
            or not isinstance(elapsed, (int, float)) or isinstance(elapsed, bool)
            or not math.isfinite(elapsed) or elapsed <= 0):
        return None, "INVALID"
    if current < previous:
        return None, "COUNTER_RESET"
    rate = 8 * (current - previous) / elapsed
    if not math.isfinite(rate):
        return None, "INVALID"
    return rate, "VALID"


def parse_counter(raw, interface):
    rows = json.loads(raw)
    require(isinstance(rows, list) and len(rows) == 1 and rows[0]["ifname"] == interface,
            "unexpected interface")
    row = rows[0]
    stats = row.get("stats64") or row.get("stats")
    rx = stats["rx"]
    require(type(row["ifindex"]) is int and row["ifindex"] > 0, "invalid interface index")
    require(all(type(rx[k]) is int and rx[k] >= 0 for k in COUNTER_FIELDS), "invalid RX counter")
    return {"ifindex": row["ifindex"], "bytes": rx["bytes"], "packets": rx["packets"]}


def sample_boundary(index, deadline, interfaces, profile, clock=time.monotonic, runner=subprocess.run):
    """Read actual source-facing switch RX counters; bracket each read in monotonic time."""
    records = {}
    for host in HOSTS:
        interface = interfaces[host]
        begin = clock()
        rec = {"interface": interface, "read_start_monotonic": begin,
               "status": "MISSING", "reason": "boundary deadline missed"}
        if 0 <= begin - deadline <= profile["max_boundary_lateness_seconds"]:
            argv = ["ip", "-j", "-s", "link", "show", "dev", interface]
            rec["argv"] = argv
            try:
                result = runner(argv, text=True, capture_output=True,
                                timeout=profile["counter_command_timeout_seconds"])
                rec.update(stdout=result.stdout, stderr=result.stderr, returncode=result.returncode)
                if result.returncode != 0:
                    raise ValueError(f"counter command rc={result.returncode}")
                rec.update(parse_counter(result.stdout, interface))
                rec.update(status="VALID", reason=None)
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as exc:
                rec.update(status="INVALID", reason=f"{type(exc).__name__}: {exc}")
        end = clock()
        rec["read_end_monotonic"] = end
        rec["observed_monotonic"] = (begin + end) / 2
        rec["jitter_seconds"] = rec["observed_monotonic"] - deadline
        if rec["status"] == "VALID" and (
            end < begin or end - begin > profile["max_counter_read_seconds"]
            or end - deadline > profile["max_boundary_lateness_seconds"]
        ):
            rec.update(status="INVALID_TIMING", reason="read duration or boundary tolerance exceeded")
        records[host] = rec
    return {"boundary_index": index, "scheduled_monotonic": deadline,
            "captured_monotonic": clock(), "sources": records}


def counter_window(a, b, host):
    prev = a["sources"].get(host, {}) if a else {}
    cur = b["sources"].get(host, {}) if b else {}
    elapsed = None
    delta = None
    rate = None
    if prev.get("status") != "VALID" or cur.get("status") != "VALID":
        status = "MISSING" if not prev or not cur or "MISSING" in (prev.get("status"), cur.get("status")) else "INVALID_BOUNDARY"
    elif (prev["interface"], prev["ifindex"]) != (cur["interface"], cur["ifindex"]):
        status = "INTERFACE_CHANGED"
    else:
        elapsed = cur["observed_monotonic"] - prev["observed_monotonic"]
        if cur["packets"] < prev["packets"] or cur["bytes"] < prev["bytes"]:
            status = "COUNTER_RESET"
        else:
            rate, status = byte_rate(prev["bytes"], cur["bytes"], elapsed)
            if status == "VALID":
                delta = cur["bytes"] - prev["bytes"]
    return dict(interface=cur.get("interface") or prev.get("interface"),
                elapsed_s=elapsed, delta_bytes=delta, offered_bps=rate, status=status,
                start_jitter_s=prev.get("jitter_seconds"), end_jitter_s=cur.get("jitter_seconds"))


def offered_rows(run_id, schedule, start, boundaries, capacity):
    step = schedule["sample_seconds"]
    count = schedule["duration_seconds"] // step
    by_index = {}
    for item in boundaries:
        index = item["boundary_index"]
        require(type(index) is int and 0 <= index <= count and index not in by_index,
                "duplicate/out-of-range boundary")
        require(math.isclose(item["scheduled_monotonic"], start+index*step, rel_tol=0, abs_tol=1e-7),
                "wrong scheduled boundary")
        by_index[index] = item
    rows = []
    for i in range(count):
        a, b = by_index.get(i), by_index.get(i+1)
        row = dict(run_id=run_id, scenario=schedule["scenario"], seed=schedule["seed"],
                   window_index=i, window_start_s=i*step, window_end_s=(i+1)*step,
                   scheduled_start_monotonic=start+i*step, scheduled_end_monotonic=start+(i+1)*step,
                   available_monotonic=b["captured_monotonic"] if b else None)
        for host in HOSTS:
            row.update({f"{host}_{k}": v for k, v in counter_window(a, b, host).items()})
        valid = all(row[f"{host}_status"] == "VALID" for host in HOSTS)
        total = sum(row[f"{host}_offered_bps"] for host in HOSTS) if valid else None
        row.update(offered_bps=total, observation_status="VALID" if valid else "INVALID",
                   offered_exceeds_capacity=total > capacity if valid else None)
        rows.append(row)
    return rows


def percentile(values, p):
    if not values:
        return None
    x = sorted(values)
    position = (len(x)-1)*p
    low = int(position)
    return x[low] + (x[min(low+1, len(x)-1)]-x[low])*(position-low)


def delivery_rows(run_id, schedule, results, before, after, start, available):
    """Retrospective metrics: send cohorts for loss and RTT; arrival windows for throughput."""
    verify_delivery(schedule, results, before, after)
    step = schedule["sample_seconds"]
    duration = schedule["duration_seconds"]
    n = duration // step
    require(available >= start + duration + schedule["tail_seconds"], "delivery not complete")
    rows = []
    for label in CLASSES:
        sender, receiver = (results[label][role] for role in ("sender", "receiver"))
        segments = schedule["flows"][label]["segments"]
        require(len(receiver["arrival_window_packets"]) == n and
                all(type(x) is int and x>=0 for x in receiver["arrival_window_packets"]),
                "invalid arrival counts")
        rtt_by_slot = [[] for _ in range(n)]
        seen = set()
        import bisect
        first = [x["first_sequence"] for x in segments]
        for rtt in sender["rtt_samples"]:
            seq = rtt["sequence"]
            require(type(seq) is int and seq>=0 and seq not in seen, "duplicate/invalid echo sequence")
            i = bisect.bisect_right(first, seq)-1
            require(i >= 0 and seq < first[i] + segments[i]["scheduled_packets"], "RTT sequence not scheduled")
            ts, tr = rtt["send_monotonic_ns"], rtt["receive_monotonic_ns"]
            require(type(ts) is int and type(tr) is int and
                    start*1e9 <= ts <= tr <= available*1e9, "RTT monotonic bounds")
            value = (tr-ts)/1e6
            require(math.isclose(value, rtt["rtt_ms"], rel_tol=1e-9, abs_tol=1e-9), "RTT mismatch")
            seen.add(seq)
            rtt_by_slot[i].append(value)
        for i, seg in enumerate(sender["segments"]):
            accepted = seg["accepted"]
            received = receiver["received_by_send_segment"][i]
            arrival = receiver["arrival_window_packets"][i]
            rtts = rtt_by_slot[i]
            require(len(rtts) <= received, "RTT count exceeds received cohort")
            rows.append(dict(
                run_id=run_id, scenario=schedule["scenario"], seed=schedule["seed"],
                window_index=i, window_start_s=i*step, window_end_s=(i+1)*step,
                traffic_class=label, scheduled_packets=seg["scheduled"], attempted_packets=seg["attempted"],
                accepted_packets=accepted, missed_schedule_packets=seg["missed"],
                socket_rejected_packets=seg["rejected"], received_send_cohort_packets=received,
                arrival_window_packets=arrival, receiver_payload_bps=arrival*schedule["payload_bytes"]*8/step,
                lost_accepted_packets=accepted-received, loss_fraction=(accepted-received)/accepted if accepted else None,
                loss_status="VALID" if accepted else "NO_ACCEPTED_PACKETS", rtt_count=len(rtts),
                mean_rtt_ms=sum(rtts)/len(rtts) if rtts else None, p95_rtt_ms=percentile(rtts,.95),
                rtt_status=("VALID" if rtts else "NO_ECHO_SAMPLES") if label=="delay_sensitive" else "NOT_APPLICABLE",
                transport_retransmissions=None, retransmission_status="NOT_APPLICABLE_UDP",
                measurement_status="VALID", available_monotonic=available,
            ))
    return sorted(rows, key=lambda x:(x["window_index"],CLASSES.index(x["traffic_class"])))


def write_csv(path, fields, rows):
    with Path(path).open("x", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def checksum(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()
