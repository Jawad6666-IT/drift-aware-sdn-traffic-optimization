"""Synthetic tests; no production/held-out target values read."""
import json
from pathlib import Path
from zipfile import ZipFile

import numpy as np
import pandas as pd
import unittest
import tempfile

from sdn_fyp.data import validate_series, read_archive, parse_label
from sdn_fyp.features import build_rows, validate_rows, validate_spec, FEATURES

BASE = pd.Timestamp("2023-01-01")
ROOT = Path(__file__).resolve().parents[2]


def label(i):
    return (BASE + pd.Timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S")


def grid(n=12, *, absent=(), override=None):
    override = override or {}
    pairs = [(label(i), override.get(i, str(i+1))) for i in range(n) if i not in absent]
    return validate_series(pairs, label(0), label(n))


def test_missing_is_not_zero():
    g = grid(absent=(3,), override={4:"0"})
    assert g.iloc[3].observation_status == "missing_minute" and np.isnan(g.iloc[3].bytes)
    assert g.iloc[4].observation_status == "observed" and g.iloc[4].bytes == 0


def test_invalid_target_flag():
    for bad in ["NaN", "inf", "-1", "bad", ""]:
        g = grid(override={3:bad})
        assert g.iloc[3].observation_status == "invalid_target"
        assert np.isnan(g.iloc[3].bytes)


def test_reject_unresolved_labels():
    cases = [
        [(label(1),"1"),(label(1),"2")],
        [(label(2),"1"),(label(1),"2")],
        [("2023-01-01 00:00:01","1")],
        [("2023-01-01 00:00:00+00:00","1")],
        [(label(12),"1")],
    ]
    for raw in cases:
        with unittest.TestCase().assertRaises(ValueError):
            validate_series(raw, label(0), label(12))


def test_forecast_formula_and_target():
    rows, audit = build_rows(grid(), "train")
    first = rows.iloc[0]
    assert len(rows) == 6 and len(audit) == 12
    assert first.issue_time == pd.Timestamp(label(5))
    assert first.target_end == pd.Timestamp(label(6))
    assert first.latest_feature_time == first.issue_time
    assert list(first[[f"lag_{i}" for i in range(6)]]) == [6,5,4,3,2,1]
    assert first.mean_3 == 5 and first.mean_6 == 3.5 and first.target_value == 7


def test_gap_breaks_history_until_six_new_valid_observations():
    rows, audit = build_rows(grid(20, absent=(7,)), "train")
    assert audit.iloc[7].exclusion_reason == "missing_minute"
    assert (audit.iloc[8:14].exclusion_reason == "invalid_or_missing_history").all()
    assert audit.iloc[14].eligible
    assert list(rows.target_end) == [pd.Timestamp(label(6))] + [pd.Timestamp(label(i)) for i in range(14,20)]


def test_invalid_value_breaks_history():
    rows, audit = build_rows(grid(20, override={7:"nan"}), "train")
    assert audit.iloc[7].exclusion_reason == "invalid_target"
    assert not audit.iloc[8:14].eligible.any()
    assert audit.iloc[14].eligible


def test_future_changes_do_not_change_prior_features():
    a, _ = build_rows(grid(20), "train")
    b, _ = build_rows(grid(20, override={10:"100000", 11:"999999"}), "train")
    ix = a.target_end <= pd.Timestamp(label(10))
    pd.testing.assert_frame_equal(a.loc[ix,list(FEATURES)], b.loc[ix,list(FEATURES)])
    assert a.loc[a.target_end.eq(pd.Timestamp(label(10))),"target_value"].iloc[0] != b.loc[b.target_end.eq(pd.Timestamp(label(10))),"target_value"].iloc[0]


def test_partition_isolation_and_disjoint_targets():
    g = grid(24)
    a, aa = build_rows(g.iloc[:12], "train")
    b, ba = build_rows(g.iloc[12:], "test")
    assert set(a.target_id).isdisjoint(b.target_id)
    assert b.iloc[0].target_end == pd.Timestamp(label(18))
    assert (ba.iloc[:6].exclusion_reason == "partition_warmup").all()
    assert (aa.iloc[:6].exclusion_reason == "partition_warmup").all()


def test_future_feature_timestamp_fails():
    rows, _ = build_rows(grid(), "train")
    rows.loc[0,"latest_feature_time"] += pd.Timedelta(minutes=1)
    with unittest.TestCase().assertRaisesRegex(ValueError,"feature timestamp"):
        validate_rows(rows, BASE, pd.Timestamp(label(12)))


def test_short_partition_no_eligible_rows():
    rows, audit = build_rows(grid(5), "test")
    assert rows.empty and len(audit) == 5 and not audit.eligible.any()


def test_grid_rejects_compressed_missing_minutes():
    g = grid().drop(pd.Timestamp(label(3)))
    with unittest.TestCase().assertRaisesRegex(ValueError,"minute grid"):
        build_rows(g, "train")


def test_synthetic_archive_and_width_check():
    with tempfile.TemporaryDirectory() as td:
        tmp_path = Path(td)
        path = tmp_path/"sample.zip"
        with ZipFile(path,"w") as z:
            z.writestr("CESNET-AGG23.csv",f"time,bytes\n{label(0)},10\n{label(2)},30\n")
        g = read_archive(path,label(0),label(4),expected_columns=2)
        assert len(g)==4 and g.bytes.notna().sum()==2
        with ZipFile(path,"w") as z:
            z.writestr("CESNET-AGG23.csv",f"time,bytes\n{label(0)},10,extra\n")
        with unittest.TestCase().assertRaisesRegex(ValueError,"row width"):
            read_archive(path,label(0),label(4),expected_columns=2)



def test_feature_spec_exact():
    cfg = json.loads((ROOT/"configs/cesnet_features.json").read_text())
    validate_spec(cfg)
    cfg["lags"].append(6)
    with unittest.TestCase().assertRaises(ValueError):
        validate_spec(cfg)


# Standard-library runner for environments without pytest. Pytest collects
# these same top-level test functions in the Ubuntu project.
if __name__ == "__main__":
    suite = unittest.TestSuite(unittest.FunctionTestCase(fn) for name,fn in sorted(globals().items())
                               if name.startswith("test_") and callable(fn))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(not result.wasSuccessful())
