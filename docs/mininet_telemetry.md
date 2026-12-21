# FR003 / UC003 — Network telemetry and independent Mininet collection

## What is measured

The target is the sum of the RX-byte rates of the two source-facing switch
interfaces discovered by TopologyManager. These counters are upstream of the
shared HTB egress. They are not the configured sending rates, socket-accepted
payload rates, or receiver throughput. Link byte counters include protocol
overhead and any incidental traffic on these dedicated lab interfaces; the
baseline topology pings and warm-up precede the measurement. Receiver UDP
payload excludes Ethernet/IP/UDP overhead. No claim of exact equality between
these two measures is made.

For each source, elapsed time is the difference between the midpoints of the
monotonic clock brackets around consecutive counter reads. The rate is
8 * (current_bytes - previous_bytes) / actual_elapsed_seconds. A 500,000 byte
increase in five seconds is 800,000 bit/s (0.8 Mbps). Zero delta with positive
elapsed time is valid zero traffic; a reset, missing boundary, changed
interface identity, malformed read or nonpositive elapsed time is invalid.
The aggregate is valid only if **both** upstream rates are valid. It is never
bridged across a missing boundary. Integer byte and packet counters and raw
command output are kept in JSONL.

Initial pilot sampling is 5 seconds, with 30-second-ahead forecasting reserved
for Prompt 14. There are n+1 requested boundaries for n windows. Read brackets,
scheduled boundaries, actual elapsed time, per-source midpoint jitter and
availability monotonic times are kept. The initial read duration limit is
0.20 s; both reads must finish within 0.25 s after their scheduled boundary.
Both are provisional pilot quality gates, not final experiment parameters.
The 95% valid aggregate threshold is a development run acceptance criterion,
not an imputation rule. All scheduled rows, including invalid ones, are retained.
Monotonic timestamps are comparable within one VM boot/run, not across unrelated
boots. Run-relative time and run IDs are explicit.

## Receiver measurements

The existing verified UDP instruments are reused without changing Prompt 12.
Each class's unique payload arrivals are counted in five-second arrival windows;
throughput is payload bits divided by the nominal five-second receiver window.
Loss uses the send cohort and a fixed receiver tail: (accepted - uniquely
received by end of tail) / accepted. Sender schedule misses and socket rejects
are separate counts, not network losses. A zero denominator is unavailable.
Late tail arrivals count toward delivery of their originating cohort but are
not counted as in-window throughput. UDP has no transport retransmission
counter; its separate field is blank with NOT_APPLICABLE_UDP.

Delay-sensitive RTT is measured on the sender monotonic clock using echoed
sequence-numbered packets. RTT is not one-way delay. Raw RTT samples are
preserved and grouped by scheduled send cohort. Mean and linearly interpolated
P95 are reported only when samples exist. Bulk echo latency is unavailable.
No missing RTT is treated as zero. Retrospective receiver metrics become
available only after all processes and the tail complete: these values are
**not causal online features** for forecasting or decision-making. The upstream
rate's availability field records completion of the boundary read; data
processing is offline at this milestone. Offered rate above parent capacity
is a diagnostic overload proxy, not evidence of queue occupancy or exact
congestion duration.

## Collection plan and data separation

Pilot: 60 s, seed 101/102/103, 12 windows. Development: 600 s, seeds 201–209,
120 windows per independent run. Rates match the verified stable, variable and
development-bursty amplitudes; the longer schedules are deterministic from
their development seeds and include no held-out shifted regime. Development
bursty slots occupy one third of the slots, excluding boundaries. This is a
pilot design choice, not a frozen final scenario. No test seed 1001–1003 is
allowed. Pilot logs are kept separate from development logs. Future chronological
splits and calibration must use eligible, completed windows from independent
runs; never concatenate across run boundaries. Final shifted workloads remain
uncollected and separate. No CESNET model, data or timing is reused.

## Files and schemas

Each non-overwriting run directory is
`data/raw/mininet/telemetry_dev_v1/{pilot|development}/<run_id>/`.

- `schedule.json`: canonical requested schedule and seed.
- `counter_boundaries.jsonl`: one record per scheduled boundary with source,
  interface, read bracket, midpoint, raw command output/return code, counters,
  validity and reason. Unrecorded boundaries after an execution failure are
  represented as invalid scheduled windows in the CSV.
- `offered_windows.csv`: one row per scheduled window; run/scenario/seed,
  index, nominal and monotonic boundaries, observed availability, interface,
  per-source actual elapsed/jitter/delta/rate/status, aggregate offered_bps,
  observation_status and overload proxy. Blank means unavailable.
- `delivery_windows.csv`: two rows per completed window keyed by
  (run_id, window_index, traffic_class), with schedule, accepted, missed,
  rejected, received cohort and arrival counts; receiver payload bps, accepted
  loss count/fraction/status, RTT count/mean/P95/status, retransmission status,
  measurement status and retrospective availability. If execution fails before
  trustworthy delivery is available, this table is absent rather than fabricated.
- Sender/receiver JSON, progress JSONL, stderr and readiness files: raw evidence.
- `telemetry_manifest.json`: profile, source and file checksums, topology,
  schedule hash, nullable error, process exits, cleanup and sample accounting.

## Commands (Ubuntu, project root)

First run the unit test. Run the live pilot separately and wait for PASS.
Then invoke the read-only audit, which reconstructs CSVs from preserved raw
records and verifies their hashes. A failed run is retained; diagnose before
using a new ID. Do not use global network cleanup commands.

```bash
PYTHONPATH=src .venv/bin/python -m pytest -q tests/unit/test_mininet_telemetry.py
sudo .venv/bin/python scripts/collect_mininet_telemetry.py --purpose pilot --scenario variable --seed 102 --run-id telemetry_pilot_001
.venv/bin/python scripts/audit_mininet_telemetry.py --purpose pilot --run-id telemetry_pilot_001
```

After pilot verification, collect independent development runs on the dedicated
VM sequentially, using unique IDs and the same topology. Keep each failure and
do not use it for training. Use the audit after each run. Development datasets
are not final evaluation results. No external network traffic is generated.
