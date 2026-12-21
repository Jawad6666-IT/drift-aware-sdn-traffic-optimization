# Six bounded QoS decision policies (Prompt 16)

**Traceability:** FR008/UC008; SRS pp. 11, 17–18; SDD §6.4 (Tables 11, 12);
shared safety preview for NFR002/005/006. P17 implements actual enforcement,
readback, recovery and cleanup. P18 integrates the live decision loop.

## Concepts and development parameters

Quality of Service (QoS) is how the switch schedules network traffic under
contention. A minimum allocation is a scheduler guarantee when eligible traffic
and capacity are present, not an increase in physical link speed or a cap on a
class. Protecting delay-sensitive traffic may reduce available bulk throughput;
only matched live experiments can establish the effect.

| Name | Provisional value | Meaning |
|---|---:|---|
| Parent capacity C | 10 Mbps | shared egress bottleneck |
| Queue 1 baseline minimum | 1 Mbps | delay-sensitive ordinary setting |
| Queue 1 protected minimum | 3 Mbps | delay-sensitive protected setting |
| Queue 2 bulk minimum | 2 Mbps | unchanged bulk allocation |
| Entry threshold E | 9 Mbps | demand required for entry |
| Release threshold X | 7 Mbps | demand required for release |
| Cooldown | 15 s | wait at least three decision intervals after a verified change |
| Action budget | 10 verified changes per run | shared ceiling, not a target |
| Sampling/decision period | 5 s | completed upstream measurement windows |
| Forecast horizon | 30 s | target **end** minus nominal issue time |
| Request lifetime | 5 s from nominal issue | expiry at next decision boundary |

Rates are stored in decimal bit/s; 1 Mbps = 1,000,000 bps. The 9/7 thresholds
are the SDD's examples and the allocations match the verified topology.
Cooldown and budget are engineering pilot candidates, not SRS-prescribed or
final values. Freeze them only after the integration pilot, without final
held-out data. The current configuration does not authorize final testing.

Hysteresis uses different entry/release thresholds, avoiding repeated
oscillation near a single boundary. A calibrated prediction interval [L,U]
represents estimated uncertainty about future aggregate offered traffic. It is
not a guarantee and this controller is not a formal probabilistic constraint
solver. It gates changes conservatively: require the whole interval above E
to protect or below X to release. Bounds are not truncated at capacity; offered
demand can exceed capacity. Drift fallback uses measured upstream demand when
the RF health is explicitly UNRELIABLE rather than relying on a poor forecast.

## Policy comparison

Let r be aggregate upstream offered bps from the latest completed window,
p the issued point forecast, q the verified current allocation state, H the
causal detector state, and L,U the valid ordered bounds containing p.

| Mode | Branch when eligible | If UNRELIABLE | If insufficient drift history |
|---|---|---|---|
| ordinary | always HOLD baseline initialized by runner | HOLD | HOLD |
| reactive | scalar r | scalar r | scalar r |
| point | scalar p | scalar p | scalar p |
| interval_only | L for entry, U for release | interval (ignores drift) | interval |
| drift_only | scalar p | scalar r | HOLD |
| proposed | L for entry, U for release | scalar r | HOLD |

Point/reactive intentionally do not depend on an interval. The ordinary mode
does not request a change even if presented with a protected/unknown setting;
P17/P18 must initialize and verify baseline before ordinary starts. Every active
mode requires valid current measurement and verified queue state, regardless
of which signal it uses. Missing forecast/interval is not itself a drift
alarm. While RELIABLE, missing bounds cause HOLD for interval modes rather than
a fallback. UNRELIABLE drift-enabled modes can use valid r without a forecast.
Unknown state, unresolved reservation, invalid or future records cause HOLD.

Scalar branch:
- If q = BASELINE and s > E, request PROTECTED.
- If q = PROTECTED and s < X, request BASELINE.
- Otherwise HOLD.

Interval branch:
- If q = BASELINE and L > E, request PROTECTED.
- If q = PROTECTED and U < X, request BASELINE.
- Otherwise HOLD.

Strict equality holds. Example [6.5,9.5] Mbps straddles E = 9 Mbps and holds;
[9.2,11] requests protection from BASELINE; [5,6.8] requests release from
PROTECTED. If UNRELIABLE with valid r=10 Mbps, proposed enters protection by
the measured branch even if the interval is unavailable.

Constraints: 0 < baseline < protected <= C and protected + bulk_min <= C.
For every active candidate, require applied + reserved < budget and
now - last_verified_change >= cooldown (or no prior verified transition).
A reserved uncertain action blocks further changes until reconciled. The
shared preview only returns a request, never APPLIED. The exclusive actuator
must repeat these checks against actual readback, revalidate freshness and
track uncertain attempts. No rate can be requested other than the two
validated integer queue minima, and only queue 1 is a target. HOLD has a
null requested rate; a BLOCKED candidate is not an applied action.

## Module and pipeline interface

- `configs/mininet_policy.json`: model identity, topology-compatible rates,
  thresholds and common provisional limits. `load_settings` verifies layout,
  source, units, cadence, horizon, scope, model identity format and cross-checks
  actual topology; the pinned P15 drift manifest digest is verified in the
  installation command and must be checked again by the live orchestrator.
- `src/sdn_fyp/policy.py`: immutable PolicySettings, DecisionContext and
  QueueSnapshot; deterministic choose logic and JSON-safe decision record.
  Callers must supply verified local data, not arbitrary user/network input.
- Use the existing P13 `offered_rows` and P14 `telemetry_window` adapter, adding
  trusted `source=mininet_offered_bps_v1` and `units=bps` only to that known
  upstream measurement stream. Never relabel receiver delivery data. The
  observation must be exactly index issue_s/5 - 1, complete and available
  by decision time. No previous-window substitution or zero fill.
- P14 `issue_forecasts` issues the RF record for the same nominal issue time.
  Add trusted source on that validated workflow. Forecast identity includes
  run, RF version, target index and start/end, unit, issue time; feature
  latest end must be five seconds before issue, with availability by issue,
  preserving P14's guard. Only use calibrated bounds marked VALID by P14.
  The runner owns the causal issuance ledger; a late computation cannot
  use future features. The policy does not refit models or reread test data.
- Pass the P15 monitor event with matching run/source/units/model/version,
  state and event clock no later than current decision. On missing pairs
  monitor state persists; do not synthesize an alarm. The runner owns the
  current monitor instance and must pass its latest event; the policy is
  deliberately stateless and cannot independently reconstruct that history.
- Call after the telemetry boundary completes but before the next scheduled
  boundary. The decision clock is absolute monotonic time, with nominal
  issue_s relative to run start. Unknown or inconsistent queue snapshot holds.
  Only verified actuator transitions change counts/state; a candidate does
  not reserve an action slot. For real operations do not use synthetic clocks.
- Each returned record logs mode, branch, reason, threshold reason, candidate,
  request, permitted rate, observation/forecast/health/queue inputs and
  source/unit/target timing. A monotonic compute start/end/elapsed measures
  the function computation separately from nominal timestamps; P18 must also
  measure end-to-end decision and application time to assess NFR002.
  The record includes expiry, computed overrun and REQUESTED/HOLD/BLOCKED.
- The API is read-only/pure except recording monotonic computation timing.
  It never invokes Linux/OVS, mutates the queue, modifies inputs, counts
  successful actions, reads artifacts or touches the final test.

Pseudocode:
    validate identity and clock
    ordinary -> HOLD
    validate verified queue snapshot and latest completed current observation
    if drift-enabled: validate health; insufficient -> HOLD
    if explicitly unreliable and drift-enabled: choose measured scalar
    else: select measured, valid point, or valid interval for this mode
    apply strict entry/release thresholds
    if candidate change: apply shared cooldown, budget, reservation checks
    log candidate, reason, request, input snapshot and timing
    return request to actuator (actual application is a later milestone)

## Verification

Run from the project root without sudo:
```bash
PYTHONPATH=src .venv/bin/python -m pytest -q tests/unit/test_mininet_policy.py
.venv/bin/python scripts/verify_mininet_policy.py
.venv/bin/python scripts/verify_mininet_policy.py --audit
```
The script uses 23 explicitly labeled **synthetic** cases, covers all six
modes, and checks expected reason and allocation. It preserves existing
reports by refusing to overwrite the output directory. The independent audit
recomputes deterministic decision fields and checks configuration, topology,
record hashes and recorded computation timing. Both produce evidence under
reports/mininet/policy_verification/policy_synthetic_001. The unit suite also
tests all active modes' entry/release, common gates, malformed inputs, feature
causality and P14/P15 contracts with synthetic fixtures. No privileged traffic
test or switch change is involved. Synthetic pass is not live FR009,
NFR002 end-to-end, FR010 or final experimental performance evidence.
