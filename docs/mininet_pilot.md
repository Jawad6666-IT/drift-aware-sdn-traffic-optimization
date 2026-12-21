# Integrated development pilot

Use scripts/run_mininet_pilot.py in the dedicated idle Mininet VM from the project root.
Use --config configs/scenarios/mininet_telemetry_dev.json --scenario bursty --seed 207 --policy proposed --run-id pilot_proposed_207_001.
First use --preflight without sudo. Then run with sudo and no preflight flag. Finally use --audit without sudo. Preserve all failed runs and use fresh IDs for new attempts.
Only use trusted locally trained artifacts. The preflight verifies the pinned drift manifest and its input hashes before loading the model. All pilots take 600 seconds plus setup and teardown. Seeds 207–209 are development only. Only stable, variable and bursty development workloads are accepted.

## Evidence and traceability

- FR003 / UC003. Record 121 boundaries and 120 upstream windows separately from 240 retrospective delivery rows. Retain the existing 95% valid-window gate.
- FR007 / UC007. Join forecasts to completed observations at exact 30 s target ends. The first possible scored pair occurs at 65 s. With complete data the sixth pair occurs at 90 s. Unavailable windows remain explicit.
- FR008 / UC008. The selected policy receives the latest measurement, guarded forecast, health and queue snapshot. All six modes run shadow forecasts. Ordinary holds baseline queues. Verify ordinary forwarding semantics against the SRS before freezing comparisons.
- FR009 / UC009. Use the existing actuator. Read back changes, enforce cooldown and budget, restore baseline and close the owned topology. A failed write verification aborts the pilot.
- Reports are in reports/mininet/backend_pilots_v1/RUN_ID. Inspect pilot_manifest.json, ticks.jsonl and both window CSVs. The final boundary only scores outcomes. The last six forecast targets extend beyond collection and remain unscored.
- Delay is echo RTT in milliseconds. Loss uses accepted sends after tail accounting. Over-capacity seconds measure upstream demand, not measured queue congestion. Decision time covers policy choice only. Loop time includes inference and enforcement after sampling.
- The audit checks file integrity, identities, counts, action totals and recomputed forecast scores. It does not independently reconstruct every live event. Check the VM for residual resources after each run.
- No performance acceptance, final threshold selection or held-out testing is implied by pilot success. Review timing, missing data, control branches and action counts before matched pilots and protocol freeze.
