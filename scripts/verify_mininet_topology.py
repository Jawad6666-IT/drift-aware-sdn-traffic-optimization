#!/usr/bin/env python3
"""Run once on dedicated idle VM. Save successful AND failed run evidence."""
import argparse
import copy
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import sys
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from sdn_fyp.config import load_topology, validate_topology
from sdn_fyp.topology import TopologyManager


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--config', type=Path, default=ROOT / 'configs/mininet_topology.json')
    args = parser.parse_args()
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', args.run_id):
        parser.error('run identifier must be 1–64 safe ASCII characters')
    # Lock before creating a run. No concurrent topology operations on the VM.
    if os.geteuid() != 0:
        parser.error('sudo required on dedicated VM')
    with open('/run/lock/sdn_fyp_topology.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        out = ROOT / 'reports/mininet/topology_verification' / args.run_id
        out.mkdir(parents=True, exist_ok=False)
        evidence = {'run_id': args.run_id, 'start_utc': datetime.now(timezone.utc).isoformat(), 'scope': 'FR001/UC001 initial verification only, not final experiment', 'status': 'FAIL'}
        topology = None
        def interrupt(signum, frame):
            raise KeyboardInterrupt(f'signal {signum}')
        old = signal.signal(signal.SIGTERM, interrupt)
        try:
            config = load_topology(args.config)
            evidence['validated_config'] = config
            (out / 'validated_config.json').write_text(json.dumps(config, indent=2) + '\n')
            invalid = copy.deepcopy(config)
            invalid['capacity_bps'] = 0
            try:
                validate_topology(invalid)
            except ValueError as exc:
                evidence['invalid_capacity_rejection'] = str(exc)
            else:
                raise RuntimeError('capacity zero accepted')
            topology = TopologyManager(config, evidence)
            topology.start()
            trial = topology.trial()
            evidence['status'] = 'VERIFIED_PENDING_CLEANUP'
            print(json.dumps(trial, indent=2), flush=True)
        except BaseException as exc:
            evidence['error'] = f'{type(exc).__name__}: {exc}'
            traceback.print_exc()
        finally:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            try:
                clean = topology.close() if topology is not None else True
                if topology is None:
                    evidence['cleanup'] = {'status': 'NOT_STARTED', 'errors': []}
                evidence['status'] = 'PASS' if evidence['status'] == 'VERIFIED_PENDING_CLEANUP' and clean else 'FAIL'
            except BaseException as exc:
                evidence['status'] = 'FAIL'
                evidence['cleanup_exception'] = str(exc)
            finally:
                signal.signal(signal.SIGTERM, old)
                evidence['end_utc'] = datetime.now(timezone.utc).isoformat()
                (out / 'topology_status.json').write_text(json.dumps(evidence, indent=2, default=str) + '\n')
                print('Evidence:', out / 'topology_status.json', flush=True)
        print('MININET_TOPOLOGY_VERIFIED' if evidence['status'] == 'PASS' else 'MININET_TOPOLOGY_FAILED', flush=True)
        return 0 if evidence['status'] == 'PASS' else 1


if __name__ == '__main__':
    raise SystemExit(main())
