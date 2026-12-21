"""FR009 / UC009. One serialized writer per isolated run."""
import hashlib
import json
import math
import threading
import time
from dataclasses import asdict, replace
from uuid import UUID

from .config import load_topology
from .ovs import check, parse_htb_rates
from .policy import QueueSnapshot, choose, load_settings, MODES


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def settings(root):
    folder = root / 'configs'
    cp, tp = folder/'mininet_policy.json', folder/'mininet_topology.json'
    cfg = json.loads((folder/'mininet_enforcement.json').read_text())
    check(cfg['profile'] == 'isolated_mininet_enforcement_v1'
          and cfg['final_test_access_allowed'] is False, 'wrong scope')
    check(digest(cp) == cfg['policy_sha256'] and digest(tp) == cfg['topology_sha256'],
          'policy/topology changed')
    timeout, poll = cfg['readback_timeout_seconds'], cfg['poll_seconds']
    check(all(type(x) in (float, int) and math.isfinite(x) for x in (timeout, poll))
          and 0.01 <= poll < timeout <= 5, 'invalid polling limits')
    return load_settings(cp, tp), load_topology(tp), cfg


class OwnedQueue:
    """Bind to the already started TopologyManager. No lookup by rate for OVS writes."""
    def __init__(self, topology, policy, config):
        self.ovs, self.s = topology.ovs, policy
        self.port, self.owner = topology.egress, topology.owner
        check(topology.owns_network and self.port == topology.interfaces['h3']['switch']
              and self.port == 's1-eth3', 'wrong egress')
        binding = topology.evidence['qos']
        self.qos = str(UUID(binding['qos_uuid']))
        self.delay, self.bulk = [str(UUID(binding['queue_uuids'][i])) for i in (1, 2)]
        check(self.delay != self.bulk, 'queue alias')
        self.timeout = config['readback_timeout_seconds']
        self.poll = config['poll_seconds']
        self.handles = None
        self.identity = dict(port=self.port, owner=self.owner, qos=self.qos,
                             delay_uuid=self.delay, bulk_uuid=self.bulk)

    def database(self):
        g, s = self.ovs.get, self.s
        check(self.ovs.vs('port-to-br', self.port) == 's1'
              and g('Port', self.port, 'qos') == self.qos, 'binding changed')
        for table, row in [('QoS', self.qos), ('Queue', self.delay), ('Queue', self.bulk)]:
            check(g(table, row, 'external_ids:sdn_fyp_run') == self.owner, 'owner changed')
            check(int(g(table, row, 'other-config:max-rate')) == s.capacity_bps, 'ceiling changed')
        check(g('QoS', self.qos, 'type') == 'linux-htb'
              and g('QoS', self.qos, 'queues:1') == self.delay
              and g('QoS', self.qos, 'queues:2') == self.bulk, 'queue mapping changed')
        check(int(g('Queue', self.bulk, 'other-config:min-rate')) == s.bulk_min_bps,
              'bulk allocation changed')
        rate = int(g('Queue', self.delay, 'other-config:min-rate'))
        check(rate in (s.baseline_min_bps, s.protected_min_bps), 'unexpected Q1 rate')
        return rate

    def kernel(self, rate):
        raw = self.ovs.cmd('tc', 'class', 'show', 'dev', self.port)
        classes = {}
        for line in raw.splitlines():
            rows = parse_htb_rates(line)
            if rows:
                handle = line.split()[2]
                check(handle not in classes, 'duplicate HTB class')
                classes[handle] = rows[0]
        cap = self.s.capacity_bps
        expected = [cap, rate, self.s.bulk_min_bps]
        if self.handles is None:
            check(rate == self.s.baseline_min_bps, 'initial rate is not baseline')
            found = []
            for value in expected:
                matches = [k for k, v in classes.items() if v == dict(rate=value, ceil=cap)]
                check(len(matches) == 1, 'ambiguous or missing initial HTB class')
                found.append(matches[0])
            check(len(set(found)) == 3, 'ambiguous HTB identity')
            self.handles = tuple(found)
        for h, value in zip(self.handles, expected):
            check(classes.get(h) == dict(rate=value, ceil=cap), 'effective HTB rate mismatch')
        return classes

    def read(self):
        rate = self.database()
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                classes = self.kernel(rate)
                break
            except RuntimeError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(self.poll)
        check(self.database() == rate, 'rate changed during readback')
        return dict(**self.identity, rate=rate, kernel=classes, handles=list(self.handles))

    def write(self, old, new):
        s = self.s
        check(type(old) is int and type(new) is int
              and {old, new} == {s.baseline_min_bps, s.protected_min_bps}, 'forbidden rate')
        tag = 'external_ids:sdn_fyp_run=' + self.owner
        cap = f'other-config:max-rate={s.capacity_bps}'
        # A single conditional OVSDB transaction. Never mutate a replaced binding.
        self.ovs.vs('--', 'wait-until', 'Port', self.port, 'qos='+self.qos,
                    '--', 'wait-until', 'QoS', self.qos, tag, cap, 'type=linux-htb',
                    'queues:1='+self.delay, 'queues:2='+self.bulk,
                    '--', 'wait-until', 'Queue', self.bulk, tag, cap,
                    f'other-config:min-rate={s.bulk_min_bps}',
                    '--', 'wait-until', 'Queue', self.delay, tag, cap,
                    f'other-config:min-rate={old}',
                    '--', 'set', 'Queue', self.delay, f'other-config:min-rate={new}')


class Actuator:
    def __init__(self, backend, policy, run_id, mode, events, clock=time.monotonic):
        check(mode in MODES and bool(run_id), 'invalid run or mode')
        self.io, self.s, self.run_id, self.mode = backend, policy, run_id, mode
        self.events, self.clock = events, clock
        self.lock = threading.RLock()
        self.snapshot = QueueSnapshot('UNKNOWN', None, False, None)
        self.pending = None
        self.closed = False
        self.last_issue = 0
        self.start = None

    def _begin(self, phase):
        event = dict(run_id=self.run_id, mode=self.mode, phase=phase,
                     start=self.clock(), before=asdict(self.snapshot), write_attempted=False)
        self.events.append(event)
        return event

    def _finish(self, e, status, reason):
        e.update(status=status, reason=reason, end=self.clock(), after=asdict(self.snapshot))
        return e

    def _unknown(self):
        self.snapshot = replace(self.snapshot, state='UNKNOWN', current_min_bps=None,
                                verified=False, reserved_actions=int(self.pending is not None))

    def _accept(self, rate, changed):
        q = self.snapshot
        check(type(rate) is int and rate in (self.s.baseline_min_bps, self.s.protected_min_bps),
              'unrecognized verified setting')
        state = 'BASELINE' if rate == self.s.baseline_min_bps else 'PROTECTED'
        self.snapshot = QueueSnapshot(state, rate, True,
                                      self.clock() if changed else q.last_verified_change_monotonic,
                                      q.applied_actions + int(changed), 0)
        self.pending = None
        self.known_rate = rate

    def reconcile(self):
        with self.lock:
            e = self._begin('READBACK')
            try:
                e['readback'] = self.io.read()
                rate = e['readback']['rate']
                if self.pending is None:
                    check(rate == getattr(self, 'known_rate', self.s.baseline_min_bps),
                          'external change or initial state mismatch')
                    changed = False
                else:
                    old, target, cleanup = self.pending
                    check(rate in (old, target), 'unresolved setting')
                    changed = rate == target and not cleanup
                self._accept(rate, changed)
                return self._finish(e, 'VERIFIED', 'RECONCILED_CHANGE' if changed else 'STATE_VERIFIED')
            except Exception as exc:
                self._unknown()
                return self._finish(e, 'UNVERIFIED', str(exc))

    def _transition(self, e, target, cleanup=False):
        old = self.snapshot.current_min_bps
        self.pending = (old, target, cleanup)
        e.update(write_attempted=True, write_start=self.clock(), target_bps=target)
        try:
            self.io.write(old, target)
        except Exception as exc:
            e['write_error'] = repr(exc)
        e['write_end'] = self.clock()
        try:
            e['readback'] = self.io.read()
            observed = e['readback']['rate']
            check(observed == target, 'requested rate not confirmed')
            self._accept(observed, not cleanup)
        except Exception as exc:
            self._unknown()
            e['readback_error'] = repr(exc)
            return self._finish(e, 'FAILED' if 'write_error' in e else 'UNVERIFIED',
                                'VERIFY_BEFORE_RETRY')
        return self._finish(e, 'RESTORED' if cleanup else 'APPLIED',
                            'CONFIRMED_AFTER_COMMAND_ERROR' if 'write_error' in e else 'READBACK_MATCH')

    def apply(self, ctx, request):
        with self.lock:
            e = self._begin('DECISION')
            e['request'] = dict(request)
            def block(reason):
                return self._finish(e, 'BLOCKED', reason)
            if self.closed or not self.snapshot.verified:
                return block('CLOSED_OR_UNKNOWN')
            if ctx.run_id != self.run_id or ctx.mode != self.mode or ctx.queue != self.snapshot:
                return block('CONTEXT_MISMATCH')
            if self.start is not None and ctx.start_monotonic != self.start:
                return block('RUN_CLOCK_CHANGED')
            if ctx.issue_s <= self.last_issue:
                return block('DUPLICATE_OR_CONFLICT')
            if ctx.now_monotonic > self.clock():
                return block('FUTURE_DECISION')
            original = choose(ctx, self.s)
            keys = ('run_id', 'mode', 'issue_s', 'issue_monotonic', 'decision_monotonic',
                    'expires_monotonic', 'queue_id', 'request', 'requested_min_bps',
                    'action_status', 'branch', 'reason', 'input_queue', 'input_forecast',
                    'input_observation', 'input_health', 'model_version', 'units', 'source')
            if any(k not in request or type(request[k]) is not type(original[k])
                   or request[k] != original[k] for k in keys):
                return block('REQUEST_MISMATCH')
            self.last_issue, self.start = ctx.issue_s, ctx.start_monotonic
            if original['request'] == 'HOLD':
                return block(original['reason'])
            if self.clock() >= original['expires_monotonic']:
                return block('STALE_RECOMPUTE')
            try:
                e['preflight'] = self.io.read()
                check(e['preflight']['rate'] == self.snapshot.current_min_bps,
                      'verified state changed')
            except Exception as exc:
                self._unknown()
                return self._finish(e, 'UNVERIFIED', str(exc))
            fresh = choose(replace(ctx, now_monotonic=self.clock(), queue=self.snapshot), self.s)
            if fresh['request'] != original['request'] or self.clock() >= original['expires_monotonic']:
                return block('STALE_RECOMPUTE')
            return self._transition(e, fresh['requested_min_bps'])

    def restore(self):
        """Terminal maintenance only. Never resume decisions after calling this."""
        with self.lock:
            self.closed = True
            if self.reconcile()['status'] != 'VERIFIED':
                e = self._begin('CLEANUP')
                return self._finish(e, 'UNVERIFIED', 'UNSAFE_TO_RESTORE')
            e = self._begin('CLEANUP')
            if self.snapshot.state == 'BASELINE':
                return self._finish(e, 'RESTORED', 'ALREADY_BASELINE')
            return self._transition(e, self.s.baseline_min_bps, True)
