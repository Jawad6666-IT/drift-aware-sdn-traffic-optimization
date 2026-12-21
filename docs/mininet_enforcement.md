# Queue enforcement and verification

FR009 and UC009 cover applying a request to the delay-sensitive queue. NFR005–008 cover bounds, cooldown, failures and isolation. This development package uses the existing dedicated VM and the verified P16 policy configuration. No final workload or model data is required.

## Contract

1. Load the pinned policy and topology files with settings(). Their digests and the existing validators protect the pilot limits. Use one Actuator per run and mode. A lock serializes its calls. The runner must own the lab exclusively, supply the newest context, and stop on failed or uncertain operations.
2. After TopologyManager.start(), bind OwnedQueue to the receiver-facing port s1-eth3. Check the run tag, QoS UUID, Q1 and Q2 UUIDs, scheduler and ceilings. The Linux HTB class handles are identified at baseline by unique configured rates and retained for subsequent checks. An ambiguous mapping fails closed. The kernel check is additional evidence about effective rates. UUID checks establish OVS queue identity.
3. Call reconcile() to verify baseline before any policy decision. Pass actuator.snapshot to DecisionContext. Use choose(ctx, policy), then actuator.apply(ctx, request). The actuator checks the run, mode, time and previous snapshot, recomputes the decision and repeats the policy check after reading the switch. A stale request is blocked. Obtain a fresh context on the next tick. Never replay an old request.
4. Hysteresis requires a strict entry above 9 Mbps or release below 7 Mbps on the selected signal. Equality holds. The only controllable minimum is Q1 at 1 or 3 Mbps. Q2 remains at 2 Mbps and the parent at 10 Mbps. All active modes use 15 seconds from the last verified change and a ten-change run budget. These are pilot values. Unresolved attempts reserve one slot and prevent further changes.
5. The OVSDB transaction uses wait-until conditions on the port, tagged QoS and both queues, including their former rates. The sole set operation changes Q1 other-config:min-rate by UUID. Post-write reads recheck OVSDB and Linux traffic control. The kernel polling grace is three seconds with 0.1 second sleeps. Individual commands have separate timeouts, so the entire operation may take longer. The live runner must record end-to-end timing and any overruns.
6. Each event retains its input, outcome, reason, timings and snapshots. REQUESTED is the policy output. BLOCKED means no write. APPLIED requires effective readback. FAILED records a command error without confirmation. UNVERIFIED means the expected state could not be established. A command error followed by confirmed target is logged explicitly and the transition counted. The acceptance script rejects any command error. An unknown state freezes changes. Reconcile before resuming, counting a confirmed pending change only once. Terminate if uncertainty persists.
7. restore() permanently closes the decision path. It verifies current ownership and returns to baseline when safe. Restoration is separately logged terminal maintenance outside the experiment's cooldown and action count. A failed restoration fails the trial. The existing manager stops owned processes and removes owned resources even if restoration failed. Do not use global cleanup commands. Preserve failed evidence for investigation.

## Test and inspect

Use Ubuntu in the dedicated idle VM. Run from the project root.

    PYTHONPATH=src .venv/bin/python -m pytest -q tests/unit/test_mininet_enforcement.py
    sudo .venv/bin/python scripts/verify_mininet_enforcement.py --run-id enforcement_001
    .venv/bin/python scripts/verify_mininet_enforcement.py --run-id enforcement_001 --audit

At 5 seconds a scripted reactive input requests protection. At 10 seconds a lower input requests release inside cooldown. It must be blocked. Terminal maintenance then restores baseline before teardown. The live switch and readbacks are real, while the two traffic values are synthetic. No throughput or delay claim follows. Failure injection uses simulated adapters in unit tests. Run a second isolated trial with enforcement_002 after the first audit and idle checks to verify restart isolation. Each run requires a new ID. The script refuses to overwrite evidence.

Inspect reports/mininet/enforcement_verification/<run-id>/enforcement_manifest.json. It includes the command transcript, event log, binding, hashes, status and cleanup. The audit checks saved outcomes, class rates, write targets and current source digests. It cannot inspect a torn-down switch. Compare the displayed SHA256 to the original run. If a run fails, retain the directory, inspect errors and the read-only OVS inventory, and stop before another trial. No forced deletion or threshold changes.
