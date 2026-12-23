"""Read-only dashboard. Build the portable view with python dashboard.py --export."""

import json, hashlib, sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
EXPECTED = "581adbb753e8663537113290fcaf3e90bf5c634e24826216cd3427eaa89baa51"


def read_report(report_path):
    raw = Path(report_path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != EXPECTED:
        raise ValueError(
            "The study data changed. Restore data.json from the verified package."
        )
    return json.loads(raw)


def read_plan(path):
    value = json.loads(Path(path).read_text(encoding="utf8"))
    raw = json.dumps(value,sort_keys=True,separators=(",",":")).encode()
    if hashlib.sha256(raw).hexdigest() != "fe951aa4e036696e4f644aaddba3286a0805815701fde780f066f61240cb0b67":
        raise ValueError("Unverified burst plan")
    return value


def render():
    data = json.dumps(read_report(BASE / "data.json"), separators=(",", ":")).replace(
        "<", r"\u003c"
    )
    return (BASE / "view.html").read_text(encoding="utf8").replace("/*PLAN*/", json.dumps(read_plan(BASE / "burst_plan.json"))).replace("/*DATA*/", data)


if __name__ == "__main__":
    if "--export" in sys.argv:
        (BASE / "Jawad_SDN_Dashboard.html").write_text(render(), encoding="utf8")
    else:
        import streamlit as st
        import streamlit.components.v1 as components

        st.set_page_config(
            page_title="SDN | Experiment explorer",
            layout="wide",
            initial_sidebar_state="collapsed",
        )
        try:
            components.html(render(), height=1370, scrolling=True)
        except (OSError, ValueError) as exc:
            st.error("Evidence unavailable. " + str(exc))
