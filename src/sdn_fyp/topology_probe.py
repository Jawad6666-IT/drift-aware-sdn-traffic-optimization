"""Bounded, independent UDP diagnostic for the isolated Mininet lab only.
No retries of rejected packets; fixed shared monotonic measurement interval.
Not the final project traffic workload generator.
"""
import argparse
import errno
import ipaddress
import json
import math
import socket
import struct
import sys
import time

PAYLOAD_BYTES = 1000
# A fixed time-based recovery budget, with a hard packet cap and bounded
# inner batches. Diagnostic pacing tolerates transient VM descheduling;
# it never retries socket-rejected packets or sends after the window.
BATCH_SECONDS = 0.010
CATCHUP_SECONDS = 1.0
MAX_BACKLOG_PACKETS = 4096
MAX_BATCH_PACKETS = 64
BUFFER_BYTES = 4 * 1024 * 1024


def _buffer(sock, sender):
    opt = socket.SO_SNDBUF if sender else socket.SO_RCVBUF
    sock.setsockopt(socket.SOL_SOCKET, opt, BUFFER_BYTES)
    forced = False
    error = None
    # Linux UAPI socket options; per-socket only, never modify sysctl.
    if sys.platform.startswith('linux'):
        name = 'SO_SNDBUFFORCE' if sender else 'SO_RCVBUFFORCE'
        force_opt = getattr(socket, name, 32 if sender else 33)
        try:
            sock.setsockopt(socket.SOL_SOCKET, force_opt, BUFFER_BYTES)
            forced = True
        except OSError as exc:
            error = str(exc)
    return {'actual_buffer_bytes': sock.getsockopt(socket.SOL_SOCKET, opt), 'forced': forced, 'force_error': error}


def _safe_ip(value):
    ip = ipaddress.IPv4Address(value)
    # Only the local project subnet or loopback for software tests.
    if ip not in ipaddress.IPv4Network('10.0.0.0/24') and not ip.is_loopback:
        raise ValueError('only isolated lab or loopback addresses permitted')
    return str(ip)


def validate(start, duration, port, rate):
    if not math.isfinite(start) or not 0.25 <= start-time.monotonic() <= 15:
        raise ValueError('probe start must be scheduled shortly in the future')
    if not math.isfinite(duration) or not 0.25 <= duration <= 60:
        raise ValueError('duration must be 0.25–60 seconds')
    if not 1024 <= port <= 65535 or not 1 <= rate <= 200_000_000:
        raise ValueError('invalid port or bounded probe rate')


def schedule_batch(index, slots, elapsed, rate):
    """Return (skipped slots, exclusive batch end, observed backlog).
    
    Work only on slots already due; cap recovery by age and packet count.
    """
    interval = PAYLOAD_BYTES * 8 / rate
    due = min(slots, int(max(0, elapsed) / interval) + 1)
    backlog = max(0, due - index)
    limit = min(MAX_BACKLOG_PACKETS, max(1, math.ceil(CATCHUP_SECONDS / interval)))
    skip = max(0, backlog - limit)
    return skip, min(due, index + skip + MAX_BATCH_PACKETS), backlog


def send(src, dst, port, start, duration, rate):
    src, dst = _safe_ip(src), _safe_ip(dst)
    validate(start, duration, port, rate)
    # Explicit uniform schedule. If descheduled, skip excessive backlog rather
    # than suddenly injecting unbounded traffic.
    slots = int(duration * rate / (PAYLOAD_BYTES * 8))
    attempted = accepted = missed = 0
    largest_backlog = largest_batch = 0
    errors = {}
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind((src, 0))
        buf = _buffer(sock, True)
        sock.setblocking(False)
        end = start + duration
        index = 0
        time.sleep(max(0, start - time.monotonic()))
        first = time.monotonic()
        while index < slots:
            now = time.monotonic()
            if now >= end:
                missed += slots - index
                break
            skip, batch_end, backlog = schedule_batch(index, slots, now-start, rate)
            largest_backlog = max(largest_backlog, backlog)
            if backlog == 0:
                time.sleep(max(0, min(BATCH_SECONDS, end-now)))
                continue
            missed += skip
            index += skip
            largest_batch = max(largest_batch, batch_end-index)
            while index < batch_end:
                if time.monotonic() >= end:
                    break
                packet = struct.pack('!Q', index) + bytes(PAYLOAD_BYTES - 8)
                attempted += 1
                try:
                    if sock.sendto(packet, (dst, port)) != PAYLOAD_BYTES:
                        raise RuntimeError('unexpected partial datagram send')
                    accepted += 1
                except OSError as exc:
                    if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.ENOBUFS):
                        raise
                    name = errno.errorcode.get(exc.errno, str(exc.errno))
                    errors[name] = errors.get(name, 0) + 1
                index += 1
        # The loop can finish at last scheduled slot slightly before the end.
        time.sleep(max(0, end - time.monotonic()))
        finished = time.monotonic()
    assert slots == attempted + missed and attempted == accepted + sum(errors.values())
    return {'role':'sender','source':src,'destination':dst,'port':port,'duration_seconds':duration,
            'configured_bps':rate,'scheduled_packets':slots,'attempted_packets':attempted,
            'accepted_packets':accepted,'missed_schedule_packets':missed,'socket_errors':errors,
            'attempted_bps':attempted*PAYLOAD_BYTES*8/duration,'accepted_bps':accepted*PAYLOAD_BYTES*8/duration,
            'pacing_batch_seconds':BATCH_SECONDS,'catchup_seconds':CATCHUP_SECONDS,
            'max_backlog_packets_observed':largest_backlog,'max_batch_packets_observed':largest_batch,
            'start_lateness_seconds':max(0,first-start),'finish_lateness_seconds':max(0,finished-end),**buf}


def receive(dst, src, port, start, duration, rate):
    dst, src = _safe_ip(dst), _safe_ip(src)
    validate(start, duration, port, rate)
    end = start + duration
    slots = int(duration * rate / (PAYLOAD_BYTES * 8))
    seen = set()
    in_window = tail = invalid = duplicates = early = 0
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        buf = _buffer(sock, False)
        sock.bind((dst, port))
        sock.settimeout(0.1)
        # Record late delivery separately; exclude it from window throughput.
        while time.monotonic() < end+2:
            try:
                packet, peer = sock.recvfrom(PAYLOAD_BYTES+1)
            except socket.timeout:
                continue
            now = time.monotonic()
            if peer[0] != src or len(packet) != PAYLOAD_BYTES:
                invalid += 1
                continue
            seq = struct.unpack('!Q',packet[:8])[0]
            if seq >= slots:
                invalid += 1
                continue
            if now < start:
                early += 1
                continue
            if seq in seen:
                duplicates += 1
                continue
            seen.add(seq)
            if now < end:
                in_window += 1
            else:
                tail += 1
    return {'role':'receiver','source':src,'destination':dst,'port':port,'duration_seconds':duration,
            'in_window_packets':in_window,'tail_packets':tail,'unique_packets':len(seen),
            'invalid_packets':invalid,'early_packets':early,'duplicates':duplicates,
            'received_bps':in_window*PAYLOAD_BYTES*8/duration,**buf}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('role',choices=['sender','receiver'])
    p.add_argument('--source',required=True)
    p.add_argument('--destination',required=True)
    p.add_argument('--port',required=True,type=int)
    p.add_argument('--start',required=True,type=float)
    p.add_argument('--duration',required=True,type=float)
    p.add_argument('--rate',required=True,type=int)
    a=p.parse_args()
    args=(a.source,a.destination,a.port,a.start,a.duration,a.rate)
    result=send(*args) if a.role=='sender' else receive(a.destination,a.source,a.port,a.start,a.duration,a.rate)
    print(json.dumps(result),flush=True)

if __name__=='__main__': main()
