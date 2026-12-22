#!/bin/bash
set -eu
cd "$(dirname "$0")"
exec .dashboard-env/bin/python -m streamlit run dashboard.py --global.developmentMode=false --server.address=127.0.0.1 --server.port=8501 --server.headless=true --browser.gatherUsageStats=false
