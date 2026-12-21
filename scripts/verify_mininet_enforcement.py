"""FR009 isolated OVS verification with scripted inputs and real queue readback."""
import argparse
import json
import os
from pathlib import Path
import re
import signal
import sys
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'src'))
from sdn_fyp.enforcement import Actuator, OwnedQueue, settings, digest
from sdn_fyp.policy import choose, DecisionContext
from sdn_fyp.topology import TopologyManager
from sdn_fyp.ovs import check
from sdn_fyp.drift import SOURCE


def verify(e, s):
    check(e['scope'] == 'scripted reactive inputs / live OVS' and e['ping_loss_percent'] == 0,
          'scope or ping failed')
    check(e['cleanup'] == {'status': 'PASS', 'errors': []}, 'cleanup failed')
    events = e['events']
    check([x['status'] for x in events] ==
          ['VERIFIED', 'APPLIED', 'BLOCKED', 'VERIFIED', 'RESTORED'], 'event sequence')
    initial, up, blocked, before_down, down = events
    check(blocked['reason'] == 'COOLDOWN_ACTIVE' and
          blocked['request']['candidate'] == 'BASELINE' and not blocked['write_attempted'],
          'opposing request was not blocked by cooldown')
    check(up['request']['request'] == 'PROTECTED' and up['request']['queue_id'] == 1
          and up['write_start'] < up['request']['expires_monotonic'], 'wrong request')
    check(up['after']['applied_actions'] == down['after']['applied_actions'] == 1
          and down['after']['state'] == 'BASELINE' and down['after']['verified'], 'accounting')
    check(sum(x['write_attempted'] for x in events) == 2, 'write count')
    for row in events:
        check(row['run_id'] == e['run_id'] and row['end'] >= row['start']
              and 'write_error' not in row and 'readback_error' not in row, 'command or timing error')
    ids = {int(k): v for k, v in e['qos']['queue_uuids'].items()}
    for data, rate in [(initial['readback'], s.baseline_min_bps),
                       (up['preflight'], s.baseline_min_bps),
                       (up['readback'], s.protected_min_bps),
                       (before_down['readback'], s.protected_min_bps),
                       (down['readback'], s.baseline_min_bps)]:
        check(data['owner'] == e['owner_token'] and data['port'] == 's1-eth3'
              and data['qos'] == e['qos']['qos_uuid'] and data['delay_uuid'] == ids[1]
              and data['bulk_uuid'] == ids[2] and ids[1] != ids[2] and data['rate'] == rate,
              'identity or rate mismatch')
        handles = data['handles']
        check(handles == initial['readback']['handles'] and len(set(handles)) == 3, 'class identity')
        for key, value in zip(handles, (s.capacity_bps, rate, s.bulk_min_bps)):
            check(data['kernel'][key] == dict(rate=value, ceil=s.capacity_bps), 'kernel rate')
    writes = [x['argv'] for x in e['commands'] if 'wait-until' in x['argv']]
    check(len(writes) == 2, 'unexpected conditional writes')
    for args, rate in zip(writes, (s.protected_min_bps, s.baseline_min_bps)):
        check(args[-4:] == ['set', 'Queue', ids[1], f'other-config:min-rate={rate}'],
              'wrong mutation target')


def live(out, run_id, s, topology, cfg, hashes):
    check(os.geteuid() == 0, 'use sudo for live mode')
    out.mkdir(parents=True, exist_ok=False)
    e = dict(scope='scripted reactive inputs / live OVS', status='FAIL',
             run_id=run_id, inputs=hashes, events=[], final_test_accessed=False)
    t = TopologyManager(topology, e)
    actuator = None
    def stop(*args):
        raise InterruptedError('termination requested')
    signal.signal(signal.SIGTERM, stop)
    try:
        t.start()
        actuator = Actuator(OwnedQueue(t, s, cfg), s, run_id, 'reactive', e['events'])
        check(actuator.reconcile()['status'] == 'VERIFIED', 'baseline readback failed')
        start = time.monotonic()
        for issue, value, status in [(5, 10_000_000, 'APPLIED'), (10, 6_000_000, 'BLOCKED')]:
            boundary = start + issue
            time.sleep(max(0, boundary-time.monotonic()))
            now = time.monotonic()
            obs = dict(run_id=run_id, source=SOURCE, units='bps', index=issue//5-1,
                       end_monotonic=boundary, available_monotonic=now, status='VALID',
                       offered_bps=value, synthetic=True)
            ctx = DecisionContext(run_id, 'reactive', start, issue, now, obs, None, None,
                                  actuator.snapshot)
            result = actuator.apply(ctx, choose(ctx, s))
            print(issue, result['status'], result['reason'], flush=True)
            check(result['status'] == status, 'unexpected action outcome')
        e['trial_completed'] = True
    except BaseException:
        e['error'] = traceback.format_exc()
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            if actuator is not None:
                e['restoration'] = actuator.restore()['status']
        except BaseException:
            e['restoration_error'] = traceback.format_exc()
        try:
            t.close()
        except BaseException:
            e['cleanup_error'] = traceback.format_exc()
        try:
            check(e.get('trial_completed') and e.get('restoration') == 'RESTORED',
                  'trial or restoration failed')
            verify(e, s)
            e['status'] = 'PASS'
        except Exception as err:
            e['verification_error'] = str(err)
        path = out/'enforcement_manifest.json'
        with path.open('x') as f:
            json.dump(e, f, allow_nan=False, indent=2)
            f.write('\n')
        print('Evidence:', path, '\nSHA256:', digest(path))
        print('Restoration:', e.get('restoration'), 'Cleanup:', e.get('cleanup'))
        if e['status'] != 'PASS':
            print(e.get('error', ''), e.get('verification_error', ''), e['events'][-2:])
            print('MININET_ENFORCEMENT_FAILED')
            return 1
        print('MININET_ENFORCEMENT_VERIFIED')
        return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--audit', action='store_true')
    a = parser.parse_args()
    check(re.fullmatch(r'enforcement_[a-zA-Z0-9_]{1,48}', a.run_id), 'invalid run ID')
    s, topo, cfg = settings(ROOT)
    out = ROOT/'reports/mininet/enforcement_verification'/a.run_id
    check(out.resolve() == out, 'refusing symlink output path')
    paths = ['configs/mininet_enforcement.json', 'configs/mininet_policy.json',
             'configs/mininet_topology.json', 'src/sdn_fyp/enforcement.py',
             'src/sdn_fyp/policy.py', 'src/sdn_fyp/topology.py', 'src/sdn_fyp/ovs.py',
             'scripts/verify_mininet_enforcement.py']
    hashes = {key:digest(ROOT/key) for key in paths}
    if a.audit:
        path = out/'enforcement_manifest.json'
        e = json.loads(path.read_text())
        check(e['status'] == 'PASS' and e['run_id'] == a.run_id and e['inputs'] == hashes
              and e['final_test_accessed'] is False and e['restoration'] == 'RESTORED',
              'manifest mismatch')
        verify(e, s)
        print('SHA256:', digest(path))
        print('MININET_ENFORCEMENT_ARTIFACTS_VERIFIED')
        return 0
    return live(out, a.run_id, s, topo, cfg, hashes)


if __name__ == '__main__':
    sys.exit(main())
