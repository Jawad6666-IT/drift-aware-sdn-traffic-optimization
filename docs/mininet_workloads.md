# FR002 / UC002: development workload verification

This pilot is separate from the earlier FR001 diagnostic trial and from final experiments. Do not modify the verified topology or queue limits. Its 30 s duration and rates are pilot choices, not final frozen research settings.

## Traffic classes and design

- h1 delay-sensitive: small sequence-numbered UDP flow, 400,000 payload bit/s, echo from h3. RTT is measured using the sender's monotonic clock, from send to returned echo. RTT is not one-way latency. A missing echo cannot distinguish forward and return loss.
- h2 bulk: sustained or variable rate-controlled UDP payload to h3; no echo. UDP (User Datagram Protocol) does not guarantee delivery, ordering or congestion control. TCP (Transmission Control Protocol) supplies reliable, ordered delivery and adapts the sending rate. iperf3 is an open-source TCP/UDP throughput test tool. The SDD prefers iperf3 UDP for bulk, but earlier diagnostic runs showed under-delivery and VM scheduling difficulties. This pilot uses instrumented paced UDP instead for both classes; document the transport change. It is not a simulation of TCP congestion-control behavior.
- Ports 42001 -> 5201 for h1, 42002 -> 5202 for h2; classification is verified using the topology's ingress/destination OpenFlow rule mapping, explicit endpoint validation, and both queue counter deltas. Queue 1 and 2 have unchanged parent shared capacity of 10 Mbps.
- Each 5-second segment has an integer count of 1000-byte payload packets, floor(rate * seconds / 8000). The configured rate is unchanged; packet rounding, scheduling misses and socket rejection are recorded. Senders recover bounded overdue work (the previously verified pacing helper), never retry rejected datagrams, and do not carry work into a new segment.
- Stable bulk = 5.5 Mbps, variable bulk = seeded choices of 2.5/4/6.5/8.5 Mbps, bursty bulk = 3.5 Mbps with two seeded interior 12 Mbps segments. A burst is a short period of higher configured demand. A random seed is a repeatable starting value for a pseudorandom generator; identical inputs generate the same schedule hash. Different seeds are allowed to produce some identical choices. Development seeds 101–103; final 1001–1003 are explicitly rejected here. The shifted regime is not generated; final schedule design must be frozen separately before evaluation.
- Offered **configured demand**, sender socket accepted payload, and receiver unique payload (within scheduled duration plus separately counted tail) use different definitions. Neither is the upstream switch-counter forecast target: FR003 will measure that independently. UDP/IP/Ethernet headers and reverse echoes must not be silently added to a payload rate.

## Verification in dedicated isolated Ubuntu VM

Use sudo only for starting the isolated topology. Do not run concurrently with another lab. The existing topology lock and scoped ownership/cleanup are reused. No global OVS deletion or sysctl changes. New evidence directories refuse overwrites. Each process has a separate final JSON, stderr, and progressive event log; failed peers may have partial event logs rather than final JSON. The manifest records process lifecycle and status, raw queue readback, the schedule's canonical hash, and cleanup status.

Run stable twice with the same seed, then variable and bursty, then deliberately stop one sender. The normal runs require both classes to transfer data, both queue counters to increase, RTT samples and valid receiver accounting, at least 95% attempted and accepted scheduled packets per class across the run. Per-segment deficits are retained, not discarded. The fault run must record an actual generator termination and FAIL with a nonzero exit status, successful cleanup and preserved evidence. Never classify that run as a performance success. Do not use pilot logs as a final evaluation or training dataset until the independent telemetry workflow exists.

```bash
cd /home/sdnuser/sdn_fyp
PYTHONPATH=src .venv/bin/python -m pytest -q tests/unit/test_mininet_workload.py
sudo .venv/bin/python scripts/run_mininet_workload.py --run-id workload_stable_001 --scenario stable --seed 101
sudo .venv/bin/python scripts/run_mininet_workload.py --run-id workload_stable_002 --scenario stable --seed 101
sudo .venv/bin/python scripts/run_mininet_workload.py --run-id workload_variable_001 --scenario variable --seed 101
sudo .venv/bin/python scripts/run_mininet_workload.py --run-id workload_bursty_001 --scenario bursty --seed 101
sudo .venv/bin/python scripts/run_mininet_workload.py --run-id workload_fault_001 --scenario stable --seed 101 --fault-stop bulk
```

Normal run marker: MININET_WORKLOAD_VERIFIED. Fault marker: MININET_WORKLOAD_FAILED (expected, inspect error process_failed:sender_bulk and cleanup PASS). If any normal run fails, preserve evidence and stop before further runs. Do not repeat the same run ID or relax acceptance criteria.
