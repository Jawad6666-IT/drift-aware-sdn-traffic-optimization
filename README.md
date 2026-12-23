# Drift-Aware Traffic Forecasting and Risk-Constrained QoS Control for Enterprise Software-Defined Networks

[![Offline unit tests](https://github.com/Jawad6666-IT/drift-aware-sdn-traffic-optimization/actions/workflows/offline.yml/badge.svg)](https://github.com/Jawad6666-IT/drift-aware-sdn-traffic-optimization/actions/workflows/offline.yml)

[Explore the dashboard](https://jawad6666-it.github.io/drift-aware-sdn-traffic-optimization/) · [Download the v0.2.1 HTML](https://github.com/Jawad6666-IT/drift-aware-sdn-traffic-optimization/releases/download/v0.2.1/Jawad_SDN_Dashboard.html) · [Demonstration guide](SDN_Dashboard/README.md)

A Python command-line prototype for forecasting offered traffic and controlling two queues on an emulated bottleneck. The study compares six policies in a dedicated Mininet lab. It does not establish production performance.

**Result.** In shifted traffic, the proposed controller increased mean paired post-shift P95 round-trip time by 0.599 ms relative to interval-only control. One of three seeds improved. The bulk and action limits held. [Paired observations](docs/paired.csv) · [Protocol](docs/final_protocol.md) · [Run registry](docs/final_registry.csv)

## How traffic and decisions move

```mermaid
flowchart LR
  A[h1 delay sensitive] --> S[s1 Open vSwitch]
  B[h2 bulk] --> S
  S --> Q[Two HTB queues]
  Q -->|10 Mbit/s| R[h3 receiver]
  S -. ingress counters .-> C[Python controller]
  C -. bounded writes and readback .-> Q
```

```mermaid
flowchart TD
  T[Five-second offered load] --> F[Forecast 30 seconds ahead]
  F --> I[Calibrated interval]
  T --> D[Drift check on matured forecast errors]
  D --> G{Forecast reliable?}
  I --> G
  G -->|Yes| P[Interval decision]
  G -->|No| M[Measured-load fallback]
  G -->|Insufficient history| H[Hold]
  P --> B[Check cooldown, budget and deadline]
  M --> B
  B --> E[Enforce eligible change and verify rate]
```

[Forecast windows](docs/mininet_forecasting.md) · [Drift](docs/mininet_drift.md) · [Policies](docs/mininet_policy.md) · [Enforcement](docs/mininet_enforcement.md)

## Interactive experiment dashboard

The optional read-only dashboard provides access to 36 accepted
Mininet experiments across two scenarios, three seeds and six policies.

### Dashboard features

- Experiment overview and network topology
- Traffic measurements and forecasting intervals
- Concept drift detection and queue allocation
- Matched policy comparisons
- Independent CESNET forecasting results
- CSV and JSON evidence exports

### Local installation

Run the following commands from the repository root.

    cd SDN_Dashboard
    python3.12 -m venv .dashboard-env
    .dashboard-env/bin/python -m pip install -r requirements.txt
    bash run_streamlit.sh

Open http://127.0.0.1:8501 in your browser.

The dashboard displays archived experimental measurements.
It cannot modify network configurations or initiate experiments.

A portable HTML version is included for offline demonstrations.

See the [dashboard documentation](SDN_Dashboard/README.md)
for detailed installation and usage instructions.

## Run offline tests

In an Ubuntu 24.04 terminal at the repository root, use Python 3.12. The offline tests need no sudo or network emulation. Installing dependencies requires package access.

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pip check
.venv/bin/python -m pytest -q tests/unit
```

The experimental checkout passed 269 backend tests. [Published dashboard checks](https://github.com/Jawad6666-IT/drift-aware-sdn-traffic-optimization/actions/runs/51182151427) passed at 70b8018. Run the current dashboard tests from SDN_Dashboard with `python3 -B -m unittest -v test_dashboard test_plan_view`. [GitHub Actions offline tests](https://github.com/Jawad6666-IT/drift-aware-sdn-traffic-optimization/actions/runs/51102730850) passed on commit fc5efcb.

## Run a live topology check

Use a separate idle Ubuntu VM with sudo and no other OVS workloads. Start with a fresh checkout. Never use a production switch. The lab environment inherits Ubuntu's Mininet Python bindings.

```bash
sudo apt-get update
sudo apt-get install -y python3-venv mininet openvswitch-switch python3-openvswitch iproute2 iputils-ping iperf3 ethtool wget
sudo systemctl enable --now openvswitch-switch
python3 -m venv --system-site-packages .lab
.lab/bin/python -m pip install -r requirements.txt
sudo ovs-vsctl list-br
```

If the bridge list is empty and the lab is dedicated, run the following once. Expect MININET_TOPOLOGY_VERIFIED and an empty bridge list after cleanup.

```bash
sudo .lab/bin/python scripts/verify_mininet_topology.py --run-id "demo_$(date +%s)"
sudo ovs-vsctl list-br
```

For a separate 60-second development experiment, follow the [telemetry design](docs/mininet_telemetry.md).

```bash
id="demo_$(date +%s)"
sudo .lab/bin/python scripts/collect_mininet_telemetry.py --run-id "$id" --purpose pilot --scenario variable --seed 102
.lab/bin/python scripts/audit_mininet_telemetry.py --run-id "$id" --purpose pilot
```

## Reproduction boundaries

**CESNET-AGG23 v1** supplies the independent one-minute offline benchmark in aggregate bytes. Review [dataset terms](https://doi.org/10.5281/zenodo.8053021) before download. Use an empty data workspace with wget and the offline environment.

```bash
(
  set -e
  meta=data/raw/cesnet/zenodo_record.json
  test ! -e "$meta"
  wget -O "$meta" https://zenodo.org/api/records/8053021
  for task in acquire_cesnet cesnet_eda preprocess_cesnet train_cesnet_models calibrate_cesnet; do
    .venv/bin/python "scripts/$task.py"
  done
)
```

Chronological partitions contain 57,990 training, 14,572 tuning, 14,571 calibration and 9,713 test rows. Test MAE in million bytes was 1,498.71 for persistence, 1,612.59 for moving average and 1,485.13 for Random Forest.

**Mininet** uses independent offered-load observations in bit/s. Fitting requires the original six development runs and pinned manifest under data/raw/mininet/telemetry_dev_v1. Drift analysis also requires the original pilot. These inputs and trained models are excluded. With trusted originals and unused output folders, run in order and stop on error.

```bash
.lab/bin/python scripts/train_mininet_models.py
.lab/bin/python scripts/audit_mininet_models.py
.lab/bin/python scripts/run_mininet_drift.py
.lab/bin/python scripts/run_mininet_drift.py --audit
```

The [historical runner](docs/final_batch.md) validates exact Git history, environment, artifacts and pilot hashes. Its launch instructions apply only to the historical experiment setup. Do not refreeze or rerun the completed study. The source alone cannot recreate its private evidence.

## Evaluation

Mean of three run-level P95 RTT values during seconds 300–600, in milliseconds. Each scenario used seeds 1001–1003.

| Policy | Stable | Shifted |
|---|---:|---:|
| Ordinary | 22.235 | 21.649 |
| Reactive | 22.860 | 20.381 |
| Point | 23.416 | 20.559 |
| Interval only | 21.645 | 19.596 |
| Drift only | 23.804 | 20.634 |
| Proposed | 21.141 | 20.194 |

The primary comparison required a negative difference for every shifted seed and a mean at or below −1 ms. Differences were −0.365, +0.139 and +2.023 ms. Three pairs provide limited evidence about other workloads. Worst paired bulk penalty was 3.024% against a 5% ceiling. All runs respected the ten-action budget.

There were 37 attempts and 36 accepted runs. After host standby interrupted shifted reactive seed 1001, attempt 002 replaced 001 in the analysis. The failed attempt was preserved. Three invalid windows remain documented. The sustained shift does not resolve the separate unseen-burst requirement.

## Attribution

Jawad Ullah, The Islamia University of Bahawalpur. See CITATION.cff. Redistribution terms await owner review. Dataset and external dependency terms apply separately.

## FR004 burst plan

The **Burst plan** tab shows three proposed traffic schedules and the order of 18 planned trials. Supervisor approval is pending. No supplemental measurements have been collected. The CSV and JSON plan downloads are separate from the 36 accepted runs. The downloadable v0.2.1 release predates this tab.
