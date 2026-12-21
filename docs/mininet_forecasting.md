# Mininet forecasting (FR004–FR006 / UC004–UC006)

Independent Mininet offered-load regression in bit/s, not CESNET bytes/minute.
The source is the pinned, six-run provenance manifest from Prompt 13. Training,
tuning and calibration each have two independent 600 s runs, variable and
development-bursty. Final stable/shifted trials and final seeds are not read.
The 60 s telemetry pilot is excluded. No automatic retraining.

## Time and causality

At nominal issue time t=60 s, the target is average offered load in [85,90] s:
the right endpoint of the target is issue + 30 s; the target index is 17
(zero-based). A live boundary reading nominally ending at t becomes available
slightly after t, so use a conservative fixed one-window guard. At issue 60,
the last eligible sample ends at 55 s. Six contiguous windows ending at 30,
35, 40, 45, 50 and 55 s must all be valid and available by 60 s. Do not fill,
bridge gaps, substitute receiver delivery or scheduled requested traffic, or
cross independent run boundaries. The feature vector contains these six rates
(newest first) and trailing means of the last three and six. The guard is a
development design decision, not an SRS change; it avoids the race between
boundary measurement completion and inference. In a live controller, adapt live offered_rows with telemetry_window and invoke
issue_forecasts at the nominal issue grid using only the arrived telemetry,
record actual invocation time/delay separately; full live orchestration is
reserved for the backend milestone. Offline issuance is explicitly replay,
not a claim of live decision latency.

All 120 scheduled issues per run are audited, including warmup and last six
targets outside the run. With fully valid timely input, expected 108 eligible
samples/run (216/partition); actual counts come from the guest run. No overlap
between partition run IDs or targets. The feature audit includes exclusion
reasons, target bounds and issue timestamps. Actual target values are joined
only in the offline supervised dataset or scoring log.

## Models and calibration

Persistence = latest eligible observed rate; MA = average of latest 3 or 6
eligible rates, selected on tuning MAE. RF fits only training rows, three
small fixed candidates, seed 42, n_jobs=1. Choose lowest tuning MAE; deterministic
candidate order breaks ties. Models frozen before scoring calibration; no
refit using tuning or calibration data. MAE = sum |y - prediction| / n; RMSE =
sqrt(mean squared residual). Every score reports eligible/scored counts.

For each model calibrate q at rank ceil((n+1)*0.90) of sorted absolute residuals
from calibration runs only. Require at least 30 and rank <= n, compatible
model version and units. Bounds [max(0,p-q), p+q]. The intervals' empirical
coverage is descriptive on the calibration sample; calibration replay bounds
are retrospective, not contemporaneously available. Tuning intervals are
unavailable. Dependence and shift mean no coverage guarantee; final held-out
overall and regime coverage/width remain pending. Example p=8 Mbps, q=1.5
Mbps gives 6.5–9.5 Mbps. Model artifact loads only from trusted local sources
after checking the RF artifact hash.

## Guest execution

From project root:
```bash
PYTHONPATH=src .venv/bin/python -m pytest -q tests/unit/test_mininet_forecasting.py
.venv/bin/python scripts/train_mininet_models.py
.venv/bin/python scripts/audit_mininet_models.py
```
No sudo required. Output directories must not already exist: preserve earlier
evidence on any error and diagnose before retry. No final seeds or test targets
read. Reports: feature audit, model manifest, tuning candidates, calibration
manifest, issued forecast log (no targets), scored forecasts, score tables,
two plots and summary. Output paths data/processed/mininet_v1,
artifacts/models/mininet_v1, artifacts/calibration/mininet_v1 and
reports/offline/mininet_models_v1. Point replay and calibrated bounds expose
status/reason, run, issue/target timestamps, model version and bps for later
causal residual matching and policy use. Generated data/artifacts/reports
remain local and Git-ignored.
