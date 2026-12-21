#!/usr/bin/env python3
"""Calibrate FR007 monitor on development data; replay only saved pilot/tune data."""
from __future__ import annotations

import argparse
import csv
from dataclasses import asdict
import json
from pathlib import Path
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from sdn_fyp.drift import (SOURCE, STEP, HORIZON, DriftMonitor, DriftSettings,
                           finite, same_time, select_settings)
from sdn_fyp.mininet_forecasting import (check, issue_forecasts, load_development,
                                        load_frozen, number, sha256)
from sdn_fyp.telemetry import OFFERED_COLUMNS

OUTPUT = "reports/offline/mininet_drift_v1"
CONFIG = "configs/mininet_drift.json"
PATHS = {
    "processed_manifest_sha256": "data/processed/mininet_v1/dataset_manifest.json",
    "model_manifest_sha256": "artifacts/models/mininet_v1/model_manifest.json",
    "calibration_manifest_sha256": "artifacts/calibration/mininet_v1/calibration_manifest.json",
}


def read_config(root):
    cfg = json.loads((root / CONFIG).read_text())
    check(cfg["workflow"] == SOURCE and cfg["model"] == "random_forest"
          and cfg["sample_seconds"] == STEP and cfg["horizon_seconds"] == HORIZON
          and cfg["threshold_selection"] == "calibration_only_nearest_rank_rolling_mae"
          and cfg["pilot_run_id"] == "telemetry_pilot_001"
          and cfg["final_test_access_allowed"] is False
          and cfg["automatic_retraining"] is False, "Invalid drift scope")
    for key, rel in PATHS.items():
        check(sha256(root / rel) == cfg[key], f"Frozen artifact mismatch: {rel}")
    return cfg


def load_pilot(root, run_id):
    check(run_id == "telemetry_pilot_001", "Only pre-existing pilot allowed")
    folder = root / "data/raw/mininet/telemetry_dev_v1/pilot" / run_id
    path = folder / "telemetry_manifest.json"
    m = json.loads(path.read_text())
    check(m["purpose"] == "pilot" and m["run_id"] == run_id
          and m["scenario"] == "variable" and m["seed"] == 102
          and m["status"] == "PASS" and m["cleanup"] == {"status": "PASS", "errors": []}
          and m["final_data_accessed"] is False
          and m["expected_windows"] == m["valid_offered_windows"] == 12
          and m["recorded_boundaries"] == 13
          and m["schedule_sha256"] == "090d2d2cfde91f737cfacb1c9c856516f42cf06404d2b8cce62263a8b459022b",
          "Pilot provenance mismatch")
    offered = folder / "offered_windows.csv"
    check(sha256(offered) == m["files_sha256"]["offered_windows.csv"], "Pilot offered hash mismatch")
    with offered.open(newline="") as f:
        reader = csv.DictReader(f)
        check(tuple(reader.fieldnames or ()) == OFFERED_COLUMNS, "Pilot offered schema mismatch")
        rows = list(reader)
    check(len(rows) == 12, "Pilot row count")
    start = m["scheduled_start_monotonic"]
    windows = {}
    for i, row in enumerate(rows):
        check(row["run_id"] == run_id and row["scenario"] == "variable"
              and row["seed"] == "102" and row["window_index"] == str(i)
              and row["window_start_s"] == str(i*STEP)
              and row["window_end_s"] == str((i+1)*STEP), "Pilot row identity")
        end, available, rate = (number(row[k]) for k in
                                ("scheduled_end_monotonic", "available_monotonic", "offered_bps"))
        check(same_time(number(row["scheduled_start_monotonic"]), start+i*STEP)
              and same_time(end, start+(i+1)*STEP)
              and finite(available) and available >= end and finite(rate) and rate >= 0
              and row["observation_status"] == row["h1_status"] == row["h2_status"] == "VALID",
              "Pilot measurement invalid")
        windows[i] = dict(run_id=run_id, index=i, end_monotonic=end,
                          available_monotonic=available, status="VALID", offered_bps=rate)
    return dict(run_id=run_id, partition="pilot", scenario="variable", seed=102,
                start_monotonic=start, windows=windows), sha256(path)


def replay(run, model_manifest, rf, records, settings):
    """Event-time replay: no observation used before its recorded availability.

    Logs one completed-target outcome per scheduled window, including no forecast
    at the initial boundaries. Out-of-order valid completions are not re-scored.
    """
    start, run_id = run["start_monotonic"], run["run_id"]
    windows = run["windows"]
    n = len(windows)
    monitor = DriftMonitor(run_id, start, "random_forest",
                           model_manifest["versions"]["random_forest"], settings)
    events = [(start+k*STEP, 0, k*STEP) for k in range(1, n+1)]
    for k in range(n):
        w = windows.get(k)
        nominal_end = start+(k+1)*STEP
        # Actual replay source is complete and valid; for absent/invalid records,
        # log at the next boundary (one-cadence grace), not before target completion.
        time = w.get("available_monotonic") if w else None
        time = max(nominal_end, time) if finite(time) else nominal_end+STEP
        events.append((time, 1, k))
    issued, output = {}, []
    for now, kind, key in sorted(events):
        if kind == 0:
            available = {i: w for i, w in windows.items()
                         if finite(w.get("available_monotonic"))
                         and w["available_monotonic"] <= now}
            f = next(f for f in issue_forecasts(run_id, start, key, available,
                     model_manifest, rf, records) if f["model"] == "random_forest")
            check(f["target_index"] not in issued, "Duplicate issue target")
            issued[f["target_index"]] = dict(f, source=SOURCE)
        else:
            w = windows.get(key)
            row = monitor.update(key, issued.get(key),
                                 dict(w, source=SOURCE, units="bps") if w else None, now)
            output.append(dict(row, partition=run["partition"], scenario=run["scenario"],
                               seed=run["seed"]))
    check(len(output) == n and len({r["target_index"] for r in output}) == n,
          "Target accountability mismatch")
    return output


def summarize(rows):
    return dict(run_id=rows[0]["run_id"], partition=rows[0]["partition"],
                scenario=rows[0]["scenario"], target_windows=len(rows),
                valid_pairs=sum(r["pair_status"] == "VALID" for r in rows),
                skipped_pairs=sum(r["pair_status"] != "VALID" for r in rows),
                rolling_updates=sum(r["pair_status"] == "VALID" and
                                    r["rolling_mae_bps"] is not None for r in rows),
                alarms=sum(r["event"] == "ALARM" for r in rows),
                recoveries=sum(r["event"] == "RECOVERY" for r in rows),
                final_state=rows[-1]["state"])


def build(root):
    cfg = read_config(root)
    model, rf, records = load_frozen(root / "artifacts/models/mininet_v1",
                                     root / "artifacts/calibration/mininet_v1")
    check(model["processed_manifest_sha256"] == cfg["processed_manifest_sha256"], "Model provenance")
    runs = load_development(root / "data/raw/mininet/telemetry_dev_v1")
    pilot, pilot_sha = load_pilot(root, cfg["pilot_run_id"])
    # Threshold fitting uses signed RF residuals from the calibration runs only.
    dummy = DriftSettings(cfg["window_pairs"], cfg["consecutive_breaches"],
                          cfg["consecutive_recoveries"], 1.0, 0.0)
    cal = [r for r in runs if r["partition"] == "calibration"]
    tune = [r for r in runs if r["partition"] == "tune"]
    check(len(cal) == len(tune) == 2, "Development split mismatch")
    cal_rows = [replay(r, model, rf, {}, dummy) for r in cal]
    sequences = [[x["residual_bps"] for x in rows if x["pair_status"] == "VALID"]
                 for rows in cal_rows]
    check([len(seq) for seq in sequences] == [108, 108], "Calibration pair count mismatch")
    settings, selection = select_settings(
        sequences, cfg["window_pairs"], cfg["consecutive_breaches"],
        cfg["consecutive_recoveries"], cfg["trigger_quantile"],
        cfg["recovery_quantile"], cfg["minimum_calibration_rolling_scores"])
    # Point model is frozen. Do not use retrospective interval bounds for health.
    replays = [replay(r, model, rf, {}, settings) for r in (*tune, *cal, pilot)]
    by_run = [summarize(rows) for rows in replays]
    check(all(r["valid_pairs"] == 108 for r in by_run if r["partition"] != "pilot"),
          "Development replay pair count mismatch")
    check(by_run[-1]["valid_pairs"] == 0 and by_run[-1]["final_state"] == "INSUFFICIENT_HISTORY",
          "Unexpected eligible pilot pair")
    manifest = dict(
        status="PASS", scope="development replay; calibration descriptive; no final experiment",
        workflow=SOURCE, model="random_forest", model_version=model["versions"]["random_forest"],
        config_sha256=sha256(root / CONFIG), inputs={k: cfg[k] for k in PATHS},
        pilot_manifest_sha256=pilot_sha, settings=asdict(settings),
        threshold_selection=selection, calibration_run_ids=[r["run_id"] for r in cal],
        per_run=by_run, final_test_accessed=False, model_refit=False,
        pilot_limitation="60 s pilot shorter than first eligible target end (65 s); no eligible pair; warmup behavior only",
        evaluation_limitation="No annotated shift/stable final windows; alarm counts descriptive, not detection accuracy or false-alarm rate",
    )
    return manifest, [r for rows in replays for r in rows]


def run(root, audit=False):
    root = Path(root)
    out = root / OUTPUT
    if not audit:
        check(not out.exists(), "Preserve existing drift results; use --audit")
    manifest, rows = build(root)
    if audit:
        saved = json.loads((out / "drift_manifest.json").read_text())
        expected = {k: v for k, v in saved.items() if k != "files"}
        check(expected == manifest, "Drift manifest reconstruction mismatch")
        check(set(saved["files"]) == {"drift_events.csv", "01_development_drift.png"},
              "Drift output inventory mismatch")
        for name, digest in saved["files"].items():
            check(sha256(out / name) == digest, f"Drift artifact hash mismatch: {name}")
        with (out / "drift_events.csv").open(newline="") as f:
            persisted = list(csv.DictReader(f))
        check(persisted == [{k: "" if v is None else str(v) for k, v in r.items()} for r in rows],
              "Drift event reconstruction mismatch")
        print("MININET_DRIFT_ARTIFACTS_VERIFIED")
        print("Manifest:", sha256(out / "drift_manifest.json"))
        return saved
    out.mkdir(parents=True, exist_ok=False)
    with (out / "drift_events.csv").open("x", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    fig, axes = plt.subplots(2, 2, figsize=(12, 7), sharey=True)
    for ax, stats in zip(axes.flat, manifest["per_run"][:4]):
        series = [r for r in rows if r["run_id"] == stats["run_id"]
                  and r["pair_status"] == "VALID" and r["rolling_mae_bps"] is not None]
        ax.plot([r["event_s"] for r in series], [r["rolling_mae_bps"]/1e6 for r in series],
                label="Rolling MAE")
        ax.axhline(manifest["settings"]["trigger_bps"]/1e6, color="darkred", ls="--", label="Trigger")
        ax.axhline(manifest["settings"]["recovery_bps"]/1e6, color="green", ls=":", label="Recovery")
        for row in series:
            if row["event"] in ("ALARM", "RECOVERY"):
                ax.scatter(row["event_s"], row["rolling_mae_bps"]/1e6,
                           marker="^" if row["event"] == "ALARM" else "v",
                           color="darkred" if row["event"] == "ALARM" else "green")
        ax.set(title=f"{stats['run_id']} | {stats['partition']} / {stats['scenario']}",
               xlabel="Availability time since run start (s)", ylabel="Rolling MAE (Mbps)")
        ax.legend(fontsize=8)
    fig.suptitle("Mininet development-only residual monitor")
    fig.tight_layout()
    fig.savefig(out / "01_development_drift.png", dpi=150)
    plt.close(fig)
    manifest["files"] = {p.name: sha256(p) for p in sorted(out.iterdir())}
    with (out / "drift_manifest.json").open("x") as f:
        json.dump(manifest, f, indent=2, allow_nan=False)
        f.write("\n")
    print(json.dumps(manifest, indent=2, allow_nan=False))
    print("Manifest:", sha256(out / "drift_manifest.json"))
    print("MININET_DRIFT_DEVELOPMENT_OK")
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audit", action="store_true", help="Read-only reconstruction")
    args = parser.parse_args()
    run(ROOT, args.audit)
