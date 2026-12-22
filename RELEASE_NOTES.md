# v0.1.0 — SDN Research Prototype

## Overview

This release provides a Python-based research prototype for traffic forecasting, drift detection and risk-constrained QoS control in Mininet.

## Features

- CESNET-AGG23 offline traffic forecasting
- Persistence, Moving Average and Random Forest models
- Calibrated prediction intervals
- Causal rolling residual drift detection
- Six QoS control policies
- Open vSwitch queue enforcement and readback
- Experiment auditing and interruption recovery

## Validation

- 269 local automated tests passed.
- GitHub Actions offline tests passed on fc5efcb.
- 36 accepted Mininet experiments across three seeds and two scenarios.
- 37 total attempts, including one preserved interrupted attempt.

## Experimental findings

The proposed controller recorded a mean paired post-shift P95 RTT difference of +0.599 ms relative to interval-only control.

The primary latency improvement criterion was not achieved. Bulk throughput and action-budget constraints were satisfied.

## Limitations

The evaluation used an emulated network and three independent seeds. The separate unseen-burst requirement remains partially validated.

Production deployment has not been established.

## Reproducibility

The repository includes source code, configurations, tests, protocol documentation and summarized results.

Raw datasets, trained models and private experimental evidence are excluded.
