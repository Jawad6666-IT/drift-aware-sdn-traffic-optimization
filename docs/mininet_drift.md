# Mininet causal residual drift monitor (FR007 / UC007)

The monitor detects sustained prediction error; it does not establish its cause, diagnose attacks, or retrain any model. It uses aggregate upstream offered load (bps) rather than receiver throughput or requested schedules.

## Design and thresholds

SRS FR007 and UC007; SDD pp. 29–31: signed residual e = actual - forecast; rolling score is mean absolute residual over the newest W valid pairs (W=6). After the first full window the state becomes RELIABLE. Three consecutive eligible rolling scores strictly above the alarm threshold cause UNRELIABLE. While UNRELIABLE, three consecutive scores strictly below a lower recovery threshold restore RELIABLE. An eligible non-breach resets its own streak. Pending, missing, invalid, duplicate, out-of-order or mismatched pairs leave the health and streaks unchanged. No automatic retraining. Equality does not trigger/recover.

The original illustrative SDD thresholds (1.5/0.75 Mbps) were not final. Actual RF tune MAE is 3.005 Mbps. Before examining new replay output, specify a transparent calibration-only rule: using the frozen RF, compute the rolling MAE separately per calibration run, collect the 206 expected full-window scores and use the nearest-rank 90th percentile for trigger and median for recovery. Require at least 30 scores and strictly ordered finite thresholds; fail if these are inadequate. Quantiles do not guarantee false-alarm probabilities because residuals are dependent. Values remain developmental settings pending the prospective integration pilot and pre-final freeze. No holdout tuning.

## Causal interface

Create a new DriftMonitor per run and model revision with frozen DriftSettings. Pass the original issued RF forecast record (add explicit source=mininet_offered_bps_v1) and completed telemetry_window record (add source and units=bps) to update(index, forecast, observation, now). Forecast issue time, target index/interval, monotonic target completion, model revision, source, units, and actual availability must agree. A future/invalid observation never exposes an actual/residual in the returned event. Each valid pair is used at most once. The caller must submit the original forecast retained at issuance; the live runner will own that ledger and clock. The monitor rejects clock regressions and skips late older targets. State is run-local; no cross-run history.

## Run development replay

From the project root, with the existing verified artifacts and 5-second telemetry:
```bash
PYTHONPATH=src .venv/bin/python -m pytest -q tests/unit/test_mininet_drift.py
.venv/bin/python scripts/run_mininet_drift.py
.venv/bin/python scripts/run_mininet_drift.py --audit
```

Read-only source inputs include frozen model/calibration/processed manifest hashes, pinned six-run offered data, the existing variable pilot manifest and offered CSV. Model versions and RF artifact digest are checked by the existing load_frozen routine. The replay orders forecast issue and observation availability events, using only available history at issuance. The threshold selection uses only calibration pairs; tuning replays are retrospective development diagnostics, not independent tested performance. Calibration replays use the same calibration sample. No final data is loaded. Each run logs one outcome per scheduled target; invalid or missing actual values are never replaced with zeros.

The earlier 60-second pilot has only 12 windows. With six guarded history windows and a 30-second horizon, the earliest eligible forecast has target end 65 seconds; this pilot therefore verifies insufficient history/missing pairs, not alarm performance. Longer actual tune/calibration runs exercise valid pairs and rolling scores; a longer integrated live pilot remains required at Prompt 18. Synthetic tests verify exact alarm and recovery timing, missing-target behavior and the +2 Mbps example.

Outputs: reports/offline/mininet_drift_v1/drift_manifest.json, drift_events.csv and 01_development_drift.png. Audit reconstructs all event rows and settings and checks file hashes. Existing outputs are never overwritten. On a failure do not delete them; report the error for inspection. Actual known shift times and stable periods are needed to estimate detection delay and false alarms (Prompt 19/20); development alarm counts alone are not those metrics.
