"""Deterministic development-only traffic schedules and evidence validation."""
import hashlib
import json
import random

CLASSES = ("delay_sensitive", "bulk")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def canonical_hash(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def integer(x, low, high, name):
    require(type(x) is int and low <= x <= high, f"invalid {name}")
    return x


def build_schedule(cfg, scenario, seed, topology):
    require(cfg["scope"] == "pilot development only", "not a development profile")
    require(type(seed) is int and seed in cfg["development_seeds"] and seed not in cfg["reserved_final_seeds"], "seed not authorized for development")
    require(scenario in ("stable", "variable", "bursty"), "unknown or held-out scenario")
    step = integer(cfg["sample_seconds"], 1, 10, "sample_seconds")
    duration = integer(cfg["duration_seconds"], 10, 60, "duration_seconds")
    require(duration % step == 0, "duration must align to segments")
    n = duration // step
    require(cfg["payload_bytes"] == 1000, "payload must match probe")
    integer(cfg["receiver_tail_seconds"], 1, 5, "receiver tail")
    for name in ("minimum_attempt_fraction", "minimum_accept_fraction"):
        require(cfg[name] == .95, "pilot sender acceptance fixed at 95%")
    require(set(cfg["flows"]) == set(CLASSES), "exactly two classes required")
    rng = random.Random(seed)
    p = cfg["scenarios"][scenario]
    if scenario == "stable":
        bulk = [p["bulk_bps"]] * n
    elif scenario == "variable":
        choices = p["bulk_choices_bps"]
        require(len(choices) >= 2 and len(set(choices)) == len(choices), "invalid choices")
        bulk = [rng.choice(choices) for _ in range(n)]
    else:
        k = integer(p["burst_slots"], 1, n - 2, "burst slots")
        indices = set(rng.sample(range(1, n-1), k))
        require(p["bulk_burst_bps"] > p["bulk_base_bps"], "invalid burst rates")
        bulk = [p["bulk_burst_bps"] if i in indices else p["bulk_base_bps"] for i in range(n)]
    flows = {}
    endpoints = set()
    for label, expected_host in zip(CLASSES, ("h1", "h2")):
        f = cfg["flows"][label]
        require(f["host"] == expected_host and topology["queues"][label]["host"] == expected_host, "class mapping mismatch")
        require(f["echo"] is (label == "delay_sensitive"), "incorrect echo mode")
        offset = integer(f["start_offset_seconds"], 0, duration-step, "offset")
        require(offset % step == 0, "offset must align to segments")
        ports = [integer(f[k], 1024, 65535, k) for k in ("source_port", "destination_port")]
        require(len(set(ports)) == 2 and not endpoints.intersection(ports), "duplicate ports")
        endpoints.update(ports)
        rates = [f["rate_bps"]] * n if label == "delay_sensitive" else bulk
        segments = []
        seq = 0
        for i, rate in enumerate(rates):
            integer(rate, 1, 20_000_000, "payload rate")
            rate = rate if i*step >= offset else 0
            packets = rate * step // (8*cfg["payload_bytes"])
            if rate:
                require(packets > 0, "positive slot has no packets")
            segments.append({"index": i, "start_offset_seconds": i*step, "duration_seconds": step,
                             "requested_bps": rate, "scheduled_packets": packets, "first_sequence": seq})
            seq += packets
        flows[label] = {"class": label, "host": expected_host, "source_ip": topology["hosts"][expected_host].split("/")[0],
                        "destination_ip": topology["hosts"]["h3"].split("/")[0], "source_port": ports[0], "destination_port": ports[1],
                        "echo": f["echo"], "start_offset_seconds": offset, "segments": segments, "total_scheduled_packets": seq}
    return {"profile": cfg["profile"], "scenario": scenario, "seed": seed, "duration_seconds": duration,
            "sample_seconds": step, "tail_seconds": cfg["receiver_tail_seconds"], "payload_bytes": cfg["payload_bytes"],
            "minimum_attempt_fraction": cfg["minimum_attempt_fraction"], "minimum_accept_fraction": cfg["minimum_accept_fraction"],
            "scope": "development only", "flows": flows}


def verify_delivery(schedule, results, queue_before, queue_after):
    summary = {}
    duration = schedule["duration_seconds"]
    for label in CLASSES:
        f = schedule["flows"][label]
        s, r = results[label]["sender"], results[label]["receiver"]
        for item, role in ((s, "sender"), (r, "receiver")):
            require(item["role"] == role and item["class"] == label, "log identity mismatch")
            require(item["schedule_sha256"] == canonical_hash(schedule), "log schedule mismatch")
        require(len(s["segments"]) == len(f["segments"]), "sender segment count mismatch")
        require(len(r["received_by_send_segment"]) == len(f["segments"]), "receiver segment count mismatch")
        totals = dict(scheduled=0, attempted=0, accepted=0, missed=0, rejected=0, received=0)
        for spec, observed, received in zip(f["segments"], s["segments"], r["received_by_send_segment"]):
            planned = spec["scheduled_packets"]
            require(observed["index"] == spec["index"] and observed["scheduled"] == planned, "sender slot mismatch")
            require(all(type(observed[k]) is int and observed[k] >= 0 for k in ("attempted", "accepted", "missed", "rejected")), "invalid counts")
            require(planned == observed["attempted"] + observed["missed"], "missed accounting mismatch")
            require(observed["attempted"] == observed["accepted"] + observed["rejected"], "socket accounting mismatch")
            require(type(received) is int and 0 <= received <= observed["accepted"], "invalid receiver count")
            for k in ("attempted", "accepted", "missed", "rejected"):
                totals[k] += observed[k]
            totals["scheduled"] += planned
            totals["received"] += received
        require(totals["scheduled"] == f["total_scheduled_packets"] > 0, "schedule total mismatch")
        require(totals["attempted"] >= schedule["minimum_attempt_fraction"] * totals["scheduled"], f"{label}: sender schedule not achieved")
        require(totals["accepted"] >= schedule["minimum_accept_fraction"] * totals["scheduled"], f"{label}: accepted demand deficient")
        require(totals["received"] > 0 and r["invalid_packets"] == 0 and r["early_packets"] == 0, f"{label}: invalid or absent delivery")
        require(sum(r["arrival_window_packets"]) + r["tail_packets"] == totals["received"], "receiver accounting mismatch")
        require((not f["echo"]) or bool(s["rtt_samples"]), "delay-sensitive RTT samples absent")
        q = 1 if label == "delay_sensitive" else 2
        delta = queue_after[q] - queue_before[q]
        require(delta > 0, f"queue {q} did not increase")
        factor = schedule["payload_bytes"] * 8 / duration
        summary[label] = {**totals, "requested_mean_bps": sum(x["requested_bps"] * x["duration_seconds"] for x in f["segments"]) / duration,
                          "sender_accepted_payload_bps": totals["accepted"] * factor,
                          "receiver_window_payload_bps": sum(r["arrival_window_packets"]) * factor,
                          "receiver_tail_packets": r["tail_packets"], "queue_byte_delta": delta,
                          "rtt_sample_count": len(s["rtt_samples"])}
    return summary
