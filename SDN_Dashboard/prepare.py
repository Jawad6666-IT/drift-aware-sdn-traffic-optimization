"""Offline packer. Only run against the archived study and its audited evaluation tables."""

import sys, csv, json, hashlib, math, statistics, zipfile
from pathlib import Path


def check(ok, label):
    if not ok:
        raise ValueError(label)


def digest(b):
    return hashlib.sha256(b).hexdigest()


def prepare(raw, tables):
    check(
        digest(raw.read_bytes())
        == "fdfcc4a7f7e563594f42229cad1b2d798bdf9f2cbb2f40f368eaafc603d9c981",
        "Wrong study archive",
    )

    def read(f):
        with (tables / (f + ".csv")).open(encoding="utf8") as h:
            return list(csv.DictReader(h))

    runs = read("runs")
    scores = read("scores")
    with zipfile.ZipFile(raw) as a:
        for r in runs:
            rid = r["run"]
            path = "final_v1/" + rid
            manifest = a.read(path + "/manifest.json")
            check(digest(manifest) == json.loads(a.read(path + ".sha256")), "receipt")
            m = json.loads(manifest)
            check(
                m["status"] == "PASS"
                and m["run_id"] == rid
                and m["policy"] == r["policy"]
                and m["scenario"] == r["scenario"]
                and str(m["seed"]) == r["seed"]
                and m["cleanup"]["status"] == "PASS"
                and m["restoration"] == "RESTORED",
                "identity",
            )
            ticks = a.read(path + "/ticks.jsonl")
            check(digest(ticks) == m["files"]["ticks.jsonl"], "tick digest")
            ts = [json.loads(x) for x in ticks.splitlines()]
            check(len(ts) == 120, "windows")
            r["scores"] = {s["model"]: s for s in scores if s["run"] == rid}
            r["series"] = [
                dict(
                    t=5 * (i + 1),
                    actual=t["observation"]["offered_bps"],
                    state=t["health"]["state"],
                    event=t["health"]["event"],
                    event_s=t["health"]["event_s"],
                    error=t["health"]["rolling_mae_bps"],
                    decision=t["decision"],
                    pred={},
                )
                for i, t in enumerate(ts)
            ]
            for i, t in enumerate(ts):
                for f in t["forecasts"]:
                    j = f["target_index"]
                    check(
                        j == i + 6
                        and f["target_end_s"] == (j + 1) * 5
                        and f["run_id"] == rid,
                        "alignment",
                    )
                    if j < 120 and f["point_status"] == "VALID":
                        check(
                            f["interval_status"] == "VALID"
                            and 0 <= f["lower_bps"] <= f["point_bps"] <= f["upper_bps"],
                            "bounds",
                        )
                        r["series"][j]["pred"][f["model"]] = [
                            f[x + "_bps"] for x in ["point", "lower", "upper"]
                        ]
            r["writes"] = []
            for e in m["events"]:
                if e.get("phase") == "DECISION" and e["status"] == "APPLIED":
                    rate = e["readback"]["rate"]
                    check(
                        rate == e["target_bps"] and rate in (1000000, 3000000),
                        "readback",
                    )
                    r["writes"].append(
                        [e["end"] - m["scheduled_start_monotonic"], rate / 1e6]
                    )
    return dict(runs=runs, offline=read("cesnet"), pairs=read("primary"))


if __name__ == "__main__":
    data = prepare(*map(Path, sys.argv[1:]))
    from dashboard import EXPECTED, BASE

    output = json.dumps(data, separators=(",", ":"), allow_nan=False).encode("utf8")
    check(
        digest(output) == EXPECTED,
        "Derived data disagree with the archived dashboard. No file changed.",
    )
    (BASE / "data.json").write_bytes(output)
