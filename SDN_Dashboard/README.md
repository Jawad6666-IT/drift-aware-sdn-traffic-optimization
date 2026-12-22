# SDN experiment explorer • supplemental application

Jawad Ullah | The Islamia University of Bahawalpur

## Open on Windows in 30 seconds
In File Explorer extract the package, open SDN_Dashboard and double-click Jawad_SDN_Dashboard.html. Choose Edge or Chrome. No server, login, VM, extensions or internet are needed. If your download opens as a preview, save the file and open it in the browser. Browser downloads appear in your selected download folder.

## Demo in 3 minutes
1. On Overview explain the topology, the shared 10 Mbit/s egress, the 36 accepted runs and the +0.599 ms mean difference.
2. In Traffic & forecasts choose Shifted, 1001, Proposed, Random forest. At 325 s the actual was 14.482 Mbit/s. The prediction issued at 295 s was 5.290 Mbit/s. Move the slider. Change models without changing controller history.
3. In Drift & queues, check the alarm in the window ending at 325 s. The scheduled decision and the readback completion at about 327.615 s are different timestamps. Review holds and applied events in the scrollable table.
4. In Policy comparison switch between second-half and full-run summaries. The primary three pairs always use shifted seconds 300–600. Delay and bulk refer to the two traffic classes. A lower RTT is better.
5. In CESNET show the separate byte benchmark. In Reports export CSV summaries or a JSON run report. A missing window stays blank. Changing a selector never sends a network command.

## Optional Streamlit on Ubuntu • 5–10 minutes
Use a separate directory, outside both existing checkouts. Copy the SDN_Dashboard folder to ~/SDN_Dashboard. In the VS Code Ubuntu terminal connected to sdn-fyp, run these commands in order. Use Python 3.12 with venv and internet access for installation only.

    cd ~/SDN_Dashboard
    python3 -m unittest -v test_dashboard
    python3 -m venv .dashboard-env
    .dashboard-env/bin/python -m pip install -r requirements.txt
    .dashboard-env/bin/python -m pip check
    bash run_streamlit.sh

In VS Code use Ports > Forward a Port > 8501. Use the displayed local address in the Windows browser, usually http://127.0.0.1:8501. Use Ctrl+C in the Ubuntu terminal to stop. No sudo, Mininet, GitHub credentials or database. If port 8501 is occupied use the standalone HTML. A changed data file triggers a validation error. Restore the original folder rather than editing any measurements.

## Files and reproduction
dashboard.py reads data.json and verifies its study-specific SHA-256. The dashboard UI, styling, SVG plots and export logic live in view.html. To recreate the portable file from this folder, run python3 dashboard.py --export. This replaces the generated HTML only. The 8 unit tests use Python's standard library. The optional developer smoke test verify_browser.py uses Python Playwright and Chromium. Set CHROMIUM to the browser executable and supply the running local Streamlit URL as its argument. The app itself does not require Playwright.

prepare.py is the reproducible packer for a developer with the original SDN_Final_Evidence_36.zip and the unchanged Evidence folder in the submission package. From a separate working copy in Ubuntu run python3 prepare.py ~/SDN_Final_Evidence_36.zip ../Evidence then run the tests. It verifies the pinned archive, 36 accepted receipts, time alignment and recorded bounds. No raw archive, private credentials, raw command logs or experimental controls are embedded.

The model chart aligns forecasts to the end of the predicted five-second window. Issued forecasts whose targets fall outside the run do not appear. Invalid upstream observations show gaps. The error curve tracks forest health even for policies which ignore it. Queue state is derived from the initial minimum and confirmed changes through decision completion. The final restoration is separate. The CESNET tab contains aggregate test scores only.

Historical experiment c3371f3. Public release v0.1.0 at 855fce4. This supplement is separate from the release. The study missed its latency target and FR004 remains partial. No new trials have been launched.
