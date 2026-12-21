"""Scripted safety, fault and identity tests. No root privileges."""
from pathlib import Path
from dataclasses import replace
from types import SimpleNamespace
import unittest
from uuid import uuid4
from sdn_fyp.enforcement import settings, Actuator, OwnedQueue
from sdn_fyp.policy import choose, DecisionContext
from sdn_fyp.drift import SOURCE

S, T, C = settings(Path(__file__).resolve().parents[2])
BASE, HIGH = S.baseline_min_bps, S.protected_min_bps


class Fake:
    def __init__(self):
        self.rate = BASE
        self.writes = []
        self.fail_read = self.fail_write = self.fail_after = False

    def read(self):
        if self.fail_read:
            raise RuntimeError('read failure')
        return dict(rate=self.rate)

    def write(self, old, target):
        self.writes.append((old, target))
        if self.fail_write:
            raise RuntimeError('write failure')
        self.rate = target
        self.fail_read = self.fail_after


class Tests(unittest.TestCase):
    def setUp(self):
        self.io = Fake()
        self.now = 105.
        self.a = Actuator(self.io, S, 'r', 'reactive', [], lambda:self.now)
        self.a.reconcile()

    def pair(self, value=10e6):
        c = DecisionContext('r', 'reactive', 100., int(self.now-100), self.now,
                            dict(run_id='r', index=int((self.now-100)/5)-1, units='bps',
                                 source=SOURCE, status='VALID', offered_bps=value,
                                 end_monotonic=self.now, available_monotonic=self.now),
                            None, None, self.a.snapshot)
        return c, choose(c, S)

    def act(self, value=10e6):
        return self.a.apply(*self.pair(value))

    def test_protect(self):
        self.assertEqual(self.act()['status'], 'APPLIED')
        self.assertEqual(self.io.writes, [(BASE, HIGH)])

    def test_cooldown(self):
        self.act()
        self.now += 5
        self.assertEqual(self.act(6e6)['reason'], 'COOLDOWN_ACTIVE')
        self.assertEqual(len(self.io.writes), 1)

    def test_release_boundary(self):
        self.act()
        self.now += S.cooldown_seconds
        self.assertEqual(self.act(6e6)['status'], 'APPLIED')
        self.assertEqual(self.a.snapshot.applied_actions, 2)

    def test_budget(self):
        for i in range(S.action_budget):
            self.assertEqual(self.act(10e6 if i%2 == 0 else 6e6)['status'], 'APPLIED')
            self.now += S.cooldown_seconds
        self.assertEqual(self.act()['reason'], 'ACTION_BUDGET_EXHAUSTED')

    def test_rate_tampering(self):
        for v in (-1, 0, BASE, 2_000_000, HIGH+1, HIGH*1., True, 100_000_000):
            c, d = self.pair()
            self.assertEqual(self.a.apply(c, dict(d, requested_min_bps=v))['status'], 'BLOCKED')
        self.assertFalse(self.io.writes)

    def test_wrong_queue(self):
        c, d = self.pair()
        self.assertEqual(self.a.apply(c, dict(d, queue_id=2))['status'], 'BLOCKED')

    def test_mismatched_context(self):
        c, d = self.pair()
        self.assertEqual(self.a.apply(replace(c, run_id='x'), d)['reason'], 'CONTEXT_MISMATCH')

    def test_duplicate(self):
        self.act(8e6)
        self.assertEqual(self.act()['reason'], 'DUPLICATE_OR_CONFLICT')
        self.assertFalse(self.io.writes)

    def test_expiry(self):
        pair = self.pair()
        self.now += 5
        self.assertEqual(self.a.apply(*pair)['reason'], 'STALE_RECOMPUTE')

    def test_slow_preflight(self):
        def slow():
            self.now += 5
            return dict(rate=BASE)
        self.io.read = slow
        self.assertEqual(self.act()['reason'], 'STALE_RECOMPUTE')
        self.assertFalse(self.io.writes)

    def test_state_changed(self):
        self.io.rate = HIGH
        self.assertEqual(self.act()['status'], 'UNVERIFIED')
        self.assertFalse(self.a.snapshot.verified)
        self.assertFalse(self.io.writes)

    def test_write_failure(self):
        self.io.fail_write = True
        self.assertEqual(self.act()['status'], 'FAILED')
        self.assertEqual(self.a.snapshot.reserved_actions, 1)
        self.assertEqual(self.a.snapshot.applied_actions, 0)
        self.assertEqual(self.a.reconcile()['status'], 'VERIFIED')
        self.assertEqual(self.a.snapshot.reserved_actions, 0)

    def test_readback_failure(self):
        self.io.fail_after = True
        self.assertEqual(self.act()['status'], 'UNVERIFIED')
        self.now += 5
        self.assertEqual(self.act()['reason'], 'CLOSED_OR_UNKNOWN')
        self.assertEqual(len(self.io.writes), 1)
        self.io.fail_read = False
        self.a.reconcile()
        self.a.reconcile()
        self.assertEqual(self.a.snapshot.applied_actions, 1)
        self.assertEqual(self.a.snapshot.last_verified_change_monotonic, self.now)
        self.assertEqual(self.a.snapshot.reserved_actions, 0)

    def test_unresolved_restore(self):
        self.io.fail_after = True
        self.act()
        self.assertEqual(self.a.restore()['status'], 'UNVERIFIED')
        self.assertEqual(len(self.io.writes), 1)

    def test_terminal_restore(self):
        self.act()
        self.assertEqual(self.a.restore()['status'], 'RESTORED')
        self.assertEqual(self.io.rate, BASE)
        self.assertEqual(self.a.snapshot.applied_actions, 1)
        self.assertEqual(self.act()['status'], 'BLOCKED')

    def test_baseline_cleanup_noop(self):
        self.assertFalse(self.a.restore()['write_attempted'])

    def test_hysteresis(self):
        self.assertEqual(self.act(9e6)['reason'], 'NO_THRESHOLD_CROSSING')

    def test_failed_preflight(self):
        self.io.fail_read = True
        self.assertEqual(self.act()['status'], 'UNVERIFIED')
        self.assertFalse(self.io.writes)


class BindingTests(unittest.TestCase):
    def setUp(self):
        self.qos, self.q1, self.q2 = [str(uuid4()) for _ in range(3)]
        self.args = []
        self.values = {'qos':self.qos, 'queues:1':self.q1, 'queues:2':self.q2,
                       'external_ids:sdn_fyp_run':'owned', 'type':'linux-htb',
                       'other-config:max-rate':S.capacity_bps}
        def get(table, row, key):
            if key == 'other-config:min-rate':
                return BASE if row == self.q1 else S.bulk_min_bps
            return self.values[key]
        def vs(*args):
            self.args.append(args)
            return 's1'
        self.raw = ('class htb 1:fffe root rate 10Mbit ceil 10Mbit\n'
                    'class htb 1:2 parent 1:fffe rate 1Mbit ceil 10Mbit\n'
                    'class htb 1:3 parent 1:fffe rate 2Mbit ceil 10Mbit')
        t = SimpleNamespace(ovs=SimpleNamespace(vs=vs, get=get, cmd=lambda *args:self.raw),
                            owner='owned', egress='s1-eth3', owns_network=True,
                            interfaces={'h3':{'switch':'s1-eth3'}},
                            evidence={'qos':dict(qos_uuid=self.qos, queue_uuids={1:self.q1, 2:self.q2})})
        self.b = OwnedQueue(t, S, C)

    def test_binding(self):
        self.assertEqual(self.b.read()['rate'], BASE)

    def test_foreign_ownership(self):
        self.values['external_ids:sdn_fyp_run'] = 'other'
        with self.assertRaises(RuntimeError):
            self.b.database()

    def test_swapped_queue(self):
        self.values['queues:1'] = self.q2
        with self.assertRaises(RuntimeError):
            self.b.database()

    def test_kernel_handle(self):
        self.b.read()
        self.raw = self.raw.replace('1:2 ', '1:4 ')
        with self.assertRaises(RuntimeError):
            self.b.kernel(BASE)

    def test_conditional_mutation(self):
        self.b.write(BASE, HIGH)
        self.assertEqual(self.args[-1][-4:], ('set', 'Queue', self.q1, 'other-config:min-rate=3000000'))
        self.assertEqual(self.args[-1].count('wait-until'), 4)

    def test_outside_whitelist(self):
        for value in (-1, 2_000_000, BASE, 11_000_000):
            with self.assertRaises(RuntimeError):
                self.b.write(BASE, value)
        self.assertFalse(self.args)
