"""Prompt 08 driver. Run from the local SDN FYP repository root."""
from __future__ import annotations
import json
import shutil
import sys
import tempfile
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from sdn_fyp.data import (ARCHIVE_SHA256, SPLIT_SHA256, PARTITIONS, LIMITS,
                          EXPECTED, OBSERVED, parse_label, validate_frozen_split,
                          read_archive, sha256)
from sdn_fyp.features import FEATURES, build_rows, validate_spec


def run(root: Path) -> None:
    archive = root / "data/raw/cesnet/CESNET-AGG23.zip"
    split_file = root / "configs/cesnet_split.json"
    feature_file = root / "configs/cesnet_features.json"
    output = root / "data/processed/cesnet_v1"
    if output.exists():
        raise FileExistsError(f"Preserve existing results: {output}")
    if sha256(archive) != ARCHIVE_SHA256 or sha256(split_file) != SPLIT_SHA256:
        raise ValueError("Source archive or frozen split checksum mismatch")
    split = json.loads(split_file.read_text())
    spec = json.loads(feature_file.read_text())
    validate_frozen_split(split)
    validate_spec(spec)
    grid = read_archive(archive, LIMITS[0], LIMITS[-1])
    if len(grid) != sum(EXPECTED):
        raise ValueError("Unexpected total grid length")
    missing = grid.index[grid.observation_status.eq("missing_minute")]
    expected_missing = pd.date_range("2023-02-25 15:51", "2023-02-25 20:38", freq="min").append(
        pd.date_range("2023-03-17 10:07", "2023-03-17 10:19", freq="min"))
    if not missing.equals(expected_missing):
        raise ValueError("Missing-minute labels differ from structural audit")
    if grid.observation_status.eq("invalid_target").any():
        raise ValueError("Invalid numeric values in pinned archive")
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".cesnet_preprocess_", dir=output.parent))
    try:
        counts, files, target_ids = {}, {}, set()
        for n, name in enumerate(PARTITIONS):
            p = split["partitions"][name]
            part = grid.loc[(grid.index >= parse_label(p["start_inclusive"])) &
                            (grid.index < parse_label(p["end_exclusive"]))]
            if len(part) != EXPECTED[n] or part.observation_status.eq("observed").sum() != OBSERVED[n]:
                raise ValueError("Partition observed counts changed")
            rows, audit = build_rows(part, name)
            ids = set(rows.target_id)
            if target_ids & ids or len(ids) != len(rows):
                raise ValueError("Target identities overlap")
            target_ids.update(ids)
            expected_eligible = (57990, 14572, 14571, 9713)[n]
            if len(rows) != expected_eligible:
                raise ValueError(f"Unexpected eligible count for {name}: {len(rows)}")
            for df, filename in [(rows, f"{name}_features.csv"), (audit, f"{name}_audit.csv")]:
                df.to_csv(tmp / filename, index=False, float_format="%.17g")
                files[filename] = {"sha256": sha256(tmp / filename), "rows": len(df)}
            counts[name] = {
                "expected_slots": len(part), "observed": int(part.observation_status.eq("observed").sum()),
                "eligible": len(rows), "excluded": len(audit)-len(rows),
                "outcomes": {str(k): int(v) for k,v in audit.exclusion_reason.value_counts().items()},
            }
        manifest = {
            "schema_version": 1, "dataset_id": "cesnet_agg23_v1", "dataset": "CESNET-AGG23",
            "doi": "10.5281/zenodo.8053021", "version": "1", "license": "CC BY 4.0",
            "archive": archive.name, "archive_sha256": ARCHIVE_SHA256,
            "source_url": "https://doi.org/10.5281/zenodo.8053021",
            "split_config_sha256": SPLIT_SHA256, "feature_spec_sha256": sha256(feature_file),
            "source_files_sha256": {name: sha256(root/name) for name in
                ["src/sdn_fyp/data.py", "src/sdn_fyp/features.py", "scripts/preprocess_cesnet.py"]},
            "feature_columns": list(FEATURES), "target_column": "target_value", "target_unit": "bytes",
            "source_timestamp_timezone": "not established", "source_timestamp_window_label": "unconfirmed",
            "target_window_semantics": "nominal source-label end proxy; not verified physical interval",
            "sampling_seconds": 60, "forecast_horizon_seconds": 60, "splits": split["partitions"],
            "history_policy": spec["history_policy"], "missing_policy": spec["missing_policy"],
            "counts": counts, "files": files,
            "test_policy": "test features file reserved; no model fitting, tuning, calibration or scoring on test",
        }
        (tmp / "dataset_manifest.json").write_text(json.dumps(manifest, indent=2)+"\n")
        if output.exists():
            raise FileExistsError(f"Preserve existing results: {output}")
        tmp.rename(output)
    finally:
        if tmp.exists():
            shutil.rmtree(tmp)
    # Print structural evidence only; no raw values or held-out statistics.
    print(json.dumps(counts, indent=2))
    print("Manifest:", output / "dataset_manifest.json")
    print("CESNET_PREPROCESS_OK")


if __name__ == "__main__":
    run(ROOT)
