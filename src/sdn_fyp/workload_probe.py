"""Continuous paced UDP sender / receiver; lab endpoints only."""
import argparse
import bisect
import errno
import json
from pathlib import Path
import select
import socket
import struct
import time

from .topology_probe import _buffer, _safe_ip, schedule_batch
from .workload import canonical_hash

HEADER = struct.Struct("!QQ")
PAYLOAD = 1000


def endpoint(f, source):
    return (_safe_ip(f["source_ip" if source else "destination_ip"]),
            f["source_port" if source else "destination_port"])


def wait_until(t):
    time.sleep(max(0, t-time.monotonic()))


def sender(schedule, label, start, event=lambda _: None):
    f = schedule["flows"][label]
    end = start + schedule["duration_seconds"]
    stats, sent_at, rtts = [], {}, []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(endpoint(f, True))
        buffer = _buffer(sock, True)
        sock.setblocking(False)
        dest = endpoint(f, False)
        event({"event":"bound","monotonic":time.monotonic(),"role":"sender","class":label})
        def drain():
            if not f["echo"]:
                return
            for _ in range(256):
                try:
                    data, addr = sock.recvfrom(PAYLOAD)
                except BlockingIOError:
                    break
                now = time.monotonic_ns()
                if addr == dest and len(data) == PAYLOAD:
                    seq, stamp = HEADER.unpack_from(data)
                    if sent_at.get(seq) == stamp:
                        del sent_at[seq]
                        rtts.append({"sequence":seq, "send_monotonic_ns":stamp, "receive_monotonic_ns":now,
                                     "rtt_ms":(now-stamp)/1e6})
        for seg in f["segments"]:
            t0 = start+seg["start_offset_seconds"]
            t1 = t0+seg["duration_seconds"]
            wait_until(t0)
            rate, slots = seg["requested_bps"], seg["scheduled_packets"]
            i = attempted = accepted = rejected = 0
            errors = {}
            while i < slots and time.monotonic() < t1:
                now = time.monotonic()
                skip, batch_end, backlog = schedule_batch(i, slots, now-t0, rate)
                i += skip
                if not backlog:
                    drain()
                    wait_until(min(t1, now+.01))
                    continue
                while i < batch_end and time.monotonic() < t1:
                    seq = seg["first_sequence"] + i
                    stamp = time.monotonic_ns()
                    packet = HEADER.pack(seq, stamp) + bytes(PAYLOAD-HEADER.size)
                    attempted += 1
                    try:
                        if sock.sendto(packet, dest) != PAYLOAD:
                            raise RuntimeError("partial datagram")
                        accepted += 1
                        if f["echo"]:
                            sent_at[seq] = stamp
                    except OSError as exc:
                        if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.ENOBUFS):
                            raise
                        rejected += 1
                        key = errno.errorcode.get(exc.errno, str(exc.errno))
                        errors[key] = errors.get(key, 0)+1
                    i += 1
                drain()
            while time.monotonic() < t1:
                drain()
                wait_until(min(t1, time.monotonic()+.01))
            stats.append({"index":seg["index"],"scheduled":slots,"attempted":attempted,"accepted":accepted,
                          "missed":slots-attempted,"rejected":rejected,"socket_errors":errors,
                          "observed_end_monotonic":time.monotonic()})
            event({"event":"segment_complete",**stats[-1]})
        # Echoes completed during the bounded tail are retained.
        while f["echo"] and time.monotonic() < end+schedule["tail_seconds"]:
            drain()
            wait_until(min(end+schedule["tail_seconds"], time.monotonic()+.01))
    return {"role":"sender","class":label,"schedule_sha256":canonical_hash(schedule),"segments":stats,
            "rtt_samples":rtts,"unreturned_echoes":len(sent_at),"buffer":buffer}


def receiver(schedule, label, start, ready, event=lambda _: None):
    f = schedule["flows"][label]
    segments = f["segments"]
    starts = [x["first_sequence"] for x in segments]
    counts = [0]*len(segments)
    arrivals = [0]*len(segments)
    seen = set()
    invalid = early = duplicate = tail = echo_errors = 0
    end = start + schedule["duration_seconds"]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(endpoint(f, False))
        buffer = _buffer(sock, False)
        sock.setblocking(False)
        ready.write_text("READY\n")
        event({"event":"bound","monotonic":time.monotonic(),"role":"receiver","class":label})
        next_event = start+schedule["sample_seconds"]
        while time.monotonic() < end+schedule["tail_seconds"]:
            if time.monotonic() >= next_event:
                event({"event":"receiver_progress","monotonic":time.monotonic(),"received_by_send_segment":counts,"arrival_window_packets":arrivals,"tail_packets":tail})
                next_event += schedule["sample_seconds"]
            if not select.select([sock], [], [], max(0,min(.05,end+schedule["tail_seconds"]-time.monotonic())))[0]:
                continue
            try:
                packet, addr = sock.recvfrom(PAYLOAD+1)
            except BlockingIOError:
                continue
            now = time.monotonic()
            if now >= end+schedule["tail_seconds"]:
                break
            if addr != endpoint(f, True) or len(packet) != PAYLOAD:
                invalid += 1
                continue
            seq, stamp = HEADER.unpack_from(packet)
            if seq >= f["total_scheduled_packets"] or not start*1e9 <= stamp <= now*1e9:
                invalid += 1
                continue
            if now < start:
                early += 1
                continue
            j = bisect.bisect_right(starts, seq)-1
            if j < 0 or seq >= starts[j]+segments[j]["scheduled_packets"]:
                invalid += 1
                continue
            if seq in seen:
                duplicate += 1
                continue
            seen.add(seq)
            counts[j] += 1
            if now < end:
                arrivals[min(len(arrivals)-1,int((now-start)//schedule["sample_seconds"]))] += 1
            else:
                tail += 1
            if f["echo"]:
                try:
                    sock.sendto(packet, addr)
                except OSError:
                    echo_errors += 1
    return {"role":"receiver","class":label,"schedule_sha256":canonical_hash(schedule),
            "received_by_send_segment":counts,"arrival_window_packets":arrivals,"tail_packets":tail,
            "invalid_packets":invalid,"early_packets":early,"duplicate_packets":duplicate,
            "echo_socket_errors":echo_errors,"buffer":buffer}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("role", choices=["sender","receiver"])
    p.add_argument("label", choices=["delay_sensitive","bulk"])
    p.add_argument("schedule", type=Path)
    p.add_argument("start",type=float)
    p.add_argument("ready",type=Path)
    a=p.parse_args()
    s=json.loads(a.schedule.read_text())
    if not .1 <= a.start-time.monotonic() <= 15:
        raise ValueError("start must be in near future")
    begin=time.monotonic()
    with a.ready.with_suffix(".events.jsonl").open("x", buffering=1) as stream:
        def event(record):
            stream.write(json.dumps(record)+"\n")
        out=sender(s,a.label,a.start,event) if a.role=="sender" else receiver(s,a.label,a.start,a.ready,event)
        event({"event":"finished","monotonic":time.monotonic()})
    out.update(observed_start_monotonic=begin, observed_end_monotonic=time.monotonic())
    print(json.dumps(out),flush=True)


if __name__=="__main__":
    main()
