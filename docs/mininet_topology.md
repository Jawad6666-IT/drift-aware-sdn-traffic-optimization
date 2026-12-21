# Mininet topology verification (FR001 / UC001)

Development only. SRS §2.1.1 and §3.1; SDD §6.1–6.2. Do not interpret the trial as final acceptance or a policy comparison. Run only in the dedicated idle Ubuntu SDN VM, not a production or shared network.

## Design

```mermaid
flowchart TD
    h1["h1: 10.0.0.1, delay-sensitive"] -->|source ingress| s1["s1: Linux OVS, OpenFlow 1.3"]
    h2["h2: 10.0.0.2, bulk"] -->|source ingress| s1
    s1 -->|set_queue 1 or 2| egress["Receiver-facing egress: single HTB, 10 Mbps"]
    egress --> h3["h3: 10.0.0.3"]
```

A virtual host is a Linux network namespace, and a virtual switch forwards traffic between its ports. Mininet creates plain virtual Ethernet links; no TCLink bandwidth parameter is used. Actual interface names and OpenFlow port numbers are discovered at startup. OVSDB attaches one linux-htb QoS instance to the h3-facing port, and explicit OpenFlow matches classify traffic from h1/h2 to h3. Ordinary forwarding handles replies. Queue 1 baseline minimum 1 Mbps (protected candidate 3 Mbps); queue 2 minimum 2 Mbps. Both max rates equal 10 Mbps so the **parent** is the shared limit. Minimum is a reservation under contention, not a fixed cap. This stage sets only baseline; protected transition is a later enforcement milestone.

## Revised verification workload (v2)

The first live run (`topology_verify_001`) passed connectivity, kernel HTB rate readback and queue counters, but failed because both measured iperf3 send rates were below the bottleneck. Aggregate sending was about 8.107 Mbps; aggregate receiving 8.025 Mbps. Cleanup passed. This is not a successful overload demonstration; retain its evidence unchanged.

The revised diagnostic uses isolated Python UDP senders, explicitly scheduled 1000-byte datagrams at 12 Mbps per source for 12 seconds. Nonblocking sends record accepted payload, attempted demand, missed schedule slots and socket backpressure. Bounded per-socket buffer adjustments do not change system settings. Two receivers independently count unique sequence numbers inside the common monotonic interval; tail packets are recorded separately. Actual switch-facing RX byte and packet counters are sampled before and after the trial and converted to conservative upstream link rates. This is not the final workload or loss-measurement implementation. The iperf3 summary helper is retained for later development.

The original strict criteria remain: both accepted sender payload rates must exceed 10 Mbps, aggregate receiver payload rate 6.5–12.5 Mbps, both queue counters increase. In addition, actual aggregate switch ingress must exceed 10 Mbps and packet accounting must reconcile. Receiver payload goodput is not identical to HTB link-layer rate. These are provisional topology checks; final tolerances must be frozen in pilot. No policy changes or final experiments are implied by this test.

## Execution

From the project root, run unprivileged tests first:

```bash
PYTHONPATH=src .venv/bin/python -m pytest -q tests/unit/test_mininet_topology.py
```

Then only in the idle dedicated VM:

```bash
sudo .venv/bin/python scripts/verify_mininet_topology.py --run-id topology_verify_002
```

Run ID must be unique. Output lives in `reports/mininet/topology_verification/<run-id>/`. `validated_config.json` stores the loaded settings; `topology_status.json` stores actual commands, queue bindings, kernel rate readback, ping, paced UDP sender/receiver JSON, upstream RX snapshots, counter deltas, success/failure and cleanup evidence. A failed run remains preserved. Never remove a previous evidence folder to rerun. Investigate the failure and use a different run ID after confirming the VM is idle.

Cleanup stops only spawned iperf3 processes, detaches the owned QoS, stops the created Mininet instance and destroys only OVS records tagged with this run's unique token. No global `mn -c`, no global OVS deletion. On unexpected crash or cleanup failure, stop and send the evidence plus `sudo ovs-vsctl show`, `sudo ovs-vsctl list QoS`, `sudo ovs-vsctl list Queue`, and `ip -br link` for targeted recovery. Do not run further topology commands until resolved.

## References

- Project SRS FR001 / UC001; SDD §6.1–6.2 and traceability table.
- Mininet API: https://mininet.org/api/classmininet_1_1net_1_1Mininet.html
- Open vSwitch QoS FAQ: https://docs.openvswitch.org/en/stable/faq/qos/
- OVS database manual: https://man7.org/linux/man-pages/man5/ovs-vswitchd.conf.db.5.html


## Diagnostic revision v3

Guest trial 003 produced upstream overload but failed the unchanged sender
schedule criterion: 14,767 and 14,217 attempted out of 18,000 slots per source.
No attempted send reported a socket error. One sender woke about 0.503 s late.
The original eight-packet recovery cap discarded overdue slots too aggressively.
The v3 diagnostic groups wake-ups at up to 10 ms intervals, permits up to one
second of scheduled recovery (hard limit 4096 packets), and processes no more
than 64 packets per inner batch. Overdue slots beyond that budget are counted
as missed. No packet is retried or deliberately sent after the measurement
window. Burst catch-up is diagnostic-only, not the experimental workload.
All configured traffic rates, duration, queue settings and acceptance
thresholds remain unchanged. The actual guest test must pass independently.
