# SDN Lab · Experiment explorer

Jawad Ullah · Department of Information Technology · The Islamia University of Bahawalpur

[Public dashboard](https://jawad6666-it.github.io/drift-aware-sdn-traffic-optimization/) · [Published v0.2.1](https://github.com/Jawad6666-IT/drift-aware-sdn-traffic-optimization/releases/tag/v0.2.1)

This revision builds on the published dashboard. The online copy can differ until the revision is deployed. The application replays saved experiments. It has no credentials or switch controls.

## Demonstrate a forecast in two minutes

1. In Windows File Explorer, open Jawad_SDN_Dashboard.html in Edge or Chrome. It works offline.
2. Choose Traffic & forecasts, Shifted, seed 1001, Proposed and Random forest. At 325 s, compare the 5.290 Mbit/s forecast issued at 295 s with 14.482 Mbit/s observed. The upper bound was 10.653 Mbit/s. Arrow keys move the time slider in five-second increments.
3. In Drift & queues, distinguish the 325 s window from the alarm at 325.111 s and confirmed change near 327.615 s. The policy used measured fallback.
4. Under Policy comparison, check the other seeds. In seconds 300–600 the proposed policy reduced P95 RTT on one seed. Across all three, it increased P95 RTT by 0.599 ms on average. The delay criterion failed. The largest bulk penalty was 3.024%, below 5%. The most changes in any run were three, below the ten-change budget.
5. In Reports, export the three primary pairs or inspect the accepted reactive retry at shifted seed 1001. CESNET has a separate one-minute horizon and byte units. Never combine its values with Mininet rates.

## Run locally in Ubuntu

Allow 2–5 minutes. In the VS Code SSH Ubuntu terminal, start inside SDN_Dashboard. Use Python 3.12. Only installation needs internet access.

    python3 -B -m unittest -v test_dashboard test_plan_view
    python3 -m venv .dashboard-env
    .dashboard-env/bin/python -m pip install -r requirements.txt
    .dashboard-env/bin/python -m pip check
    bash run_streamlit.sh

In VS Code, forward port 8501 under Ports and open the displayed address in the Windows browser. Keep the terminal running. Use Ctrl+C to stop. If port 8501 is already occupied, use the standalone HTML or the running instance. A checksum error calls for restoring data.json from a verified package.

## Interpret exports

The run JSON includes the full selected trace. Window CSV contains upstream rates in bit/s and model forecasts aligned by target end. recorded_s is the tick recording time. event_s is blank without a transition. Missing values remain blank. The final observation has no subsequent decision. Run summaries include both full-trial and second-half metrics. Changes count the entire trial. Loss and missed sends are separate. The original archive retains the interrupted attempt.

## Reproduce and check

Use python3 dashboard.py --export to rebuild the offline HTML from view.html and data.json. Rebuilding data requires the pinned original archive and the Evidence directory. In a separate working copy run python3 prepare.py ~/SDN_Final_Evidence_36.zip ../Evidence. The packer checks run identities, receipts, timing and bounds before replacing the data. Use python3 -B -m unittest -v test_dashboard test_plan_view to verify the result.

For optional UI regression testing, install Playwright and Chromium separately. Set CHROMIUM to the executable path and run python3 verify_browser.py http://127.0.0.1:8501 in a second Ubuntu terminal. The test writes screenshots to the parent directory. Supply only the local Streamlit address. Run without an address to check the portable version alone.

The experiment baseline is c3371f3. FR004 remains partial until the separate held-out burst evaluation is completed and reviewed.

## FR004 burst plan

The **Burst plan** tab shows three proposed traffic schedules and the order of 18 planned trials. Supervisor approval is pending. No supplemental measurements have been collected. The CSV and JSON plan downloads are separate from the 36 accepted runs. The downloadable v0.2.1 release predates this tab.
