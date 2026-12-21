"""Isolated FR001/UC001 topology lifecycle and short verification traffic trial."""
import ipaddress
import json
import math
import os
import re
from pathlib import Path
import subprocess
import sys
import time
import uuid

from .config import validate_topology
from .ovs import OVSAdapter, check, verify_htb


def verify_trial(config, sent, received, before, after):
    c, v = config['capacity_bps'], config['verification']
    check(len(sent) == len(received) == 2 and all(math.isfinite(x) and x > 0 for x in sent + received), 'invalid throughput measurements')
    check(all(x > c for x in sent), 'both actual sender rates must oversubscribe capacity')
    total = sum(received)
    check(c * v['minimum_utilization_fraction'] <= total <= c * (1 + v['upper_tolerance_fraction']), f'aggregate receiver throughput {total:.0f} bps outside verification bounds')
    delta = {qid: after[qid] - before[qid] for qid in (1, 2)}
    check(all(x > 0 for x in delta.values()), 'both queue counters must increase without reset')
    return {'sender_bps': sent, 'receiver_bps': received, 'aggregate_receiver_bps': total, 'queue_byte_deltas': delta, 'receiver_utilization_fraction': total / c}


def iperf_rate(result, receiver):
    check(not result.get('error'), f'iperf3 error: {result.get("error")}')
    end = result['end']
    key = 'sum_received' if receiver else 'sum_sent'
    record = end.get(key)
    if record is None:
        record = end.get('sum')
        # Only permit the old UDP summary if sender attribution is explicit.
        check(record is not None and record.get('sender') is (not receiver), 'iperf3 summary direction unconfirmed')
    rate = float(record['bits_per_second'])
    check(math.isfinite(rate) and rate > 0, 'invalid iperf3 rate')
    return rate


def parse_ingress_snapshot(raw, interface, t0, t1):
    data = json.loads(raw)
    check(len(data) == 1 and data[0]['ifname'] == interface, 'unexpected ingress interface')
    stats = data[0].get('stats64') or data[0].get('stats')
    check(stats is not None, 'missing link counters')
    rx = stats['rx']
    check(all(type(rx[k]) is int and rx[k] >= 0 for k in ('bytes','packets')), 'invalid RX counters')
    check(math.isfinite(t0) and math.isfinite(t1) and t0 <= t1, 'invalid sample time')
    return {'interface':interface, 'bytes':rx['bytes'], 'packets':rx['packets'], 'start_monotonic':t0, 'end_monotonic':t1}


def ingress_rates(before, after):
    rates = []
    for name in ('h1','h2'):
        a,b = before[name],after[name]
        check(a['interface'] == b['interface'], 'ingress interface changed')
        # Outer timing bounds yield a conservative rate (includes overhead/time outside workload).
        elapsed = b['end_monotonic'] - a['start_monotonic']
        delta = b['bytes'] - a['bytes']
        check(math.isfinite(elapsed) and elapsed > 0 and delta > 0 and b['packets'] > a['packets'], 'missing/reset ingress counter')
        rates.append(delta*8/elapsed)
    return rates


def verify_paced_trial(cfg, results, ingress, before, after):
    duration = cfg['verification']['duration_seconds']
    configured = cfg['verification']['offered_bps_per_source']
    cap = cfg['capacity_bps']
    sent, received = [], []
    for name in ('h1','h2'):
        s,r = results['sender_'+name],results['receiver_'+name]
        check(s['role']=='sender' and r['role']=='receiver' and s['source']==r['source'] and s['destination']==r['destination'] and s['port']==r['port'], 'probe identity mismatch')
        check(s['source']==str(ipaddress.IPv4Interface(cfg['hosts'][name]).ip) and s['destination']==str(ipaddress.IPv4Interface(cfg['hosts']['h3']).ip) and s['port']==cfg['verification']['server_ports'][0 if name=='h1' else 1], 'unexpected probe endpoint')
        check(s['configured_bps']==configured and s['duration_seconds']==r['duration_seconds']==duration, 'probe config mismatch')
        check(s['scheduled_packets']==s['attempted_packets']+s['missed_schedule_packets'] and s['attempted_packets']==s['accepted_packets']+sum(s['socket_errors'].values()), 'sender packet accounting mismatch')
        check(math.isclose(s['attempted_bps'],s['attempted_packets']*8000/duration), 'attempted rate accounting mismatch')
        check(s['attempted_bps'] >= .95*configured, 'sender schedule not achieved')
        check(r['unique_packets']==r['in_window_packets']+r['tail_packets'] <= s['accepted_packets'], 'receiver packet accounting mismatch')
        check(r['invalid_packets']==r['early_packets']==r['duplicates']==0, 'unexpected receiver datagrams')
        check(math.isclose(s['accepted_bps'],s['accepted_packets']*8000/duration) and math.isclose(r['received_bps'],r['in_window_packets']*8000/duration), 'rate accounting mismatch')
        sent.append(s['accepted_bps']); received.append(r['received_bps'])
    # Original sender / receiver / queue checks remain. In addition, verify
    # actual switch-facing RX throughput upstream (link-counter bit/s, not payload).
    check(len(ingress)==2 and all(math.isfinite(x) and x>0 for x in ingress) and sum(ingress)>cap, 'upstream ingress did not oversubscribe capacity')
    out=verify_trial(cfg,sent,received,before,after)
    out['upstream_ingress_bps']=ingress
    out['aggregate_upstream_ingress_bps']=sum(ingress)
    out['sender_rate_basis']='socket accepted payload bytes / scheduled duration'
    out['receiver_rate_basis']='unique UDP payload bytes received within scheduled duration'
    out['ingress_rate_basis']='switch-facing RX byte deltas / conservative surrounding monotonic interval'
    return out


class TopologyManager:
    def __init__(self, config, evidence):
        self.cfg = validate_topology(config)
        self.evidence = evidence
        self.ovs = OVSAdapter(evidence.setdefault('commands', []))
        self.owner = 'fyp-' + uuid.uuid4().hex
        evidence['owner_token'] = self.owner
        self.net = None
        self.hosts = {}
        self.processes = []
        self.ports = {}
        self.interfaces = {}
        self.egress = None
        self.owns_network = False

    def preflight(self):
        check(os.geteuid() == 0, 'run only in dedicated idle SDN VM with sudo')
        check(self.ovs.cmd('systemctl', 'is-active', 'openvswitch-switch') == 'active', 'OVS service not active')
        check(not self.ovs.vs('list-br'), 'refusing to modify existing bridges')
        for table in ('QoS', 'Queue'):
            check(not self.ovs.vs('--bare', '--no-heading', '--columns=_uuid', 'list', table), f'pre-existing {table} rows; investigate without global cleanup')
        sw = self.cfg['switch']
        names = [sw] + [f'{sw}-eth{i}' for i in (1, 2, 3)] + [f'h{i}-eth0' for i in (1, 2, 3)]
        check(not any(Path('/sys/class/net', name).exists() for name in names), 'a lab interface already exists')
        self.evidence['preflight'] = 'PASS'

    def start(self):
        self.preflight()
        # Lazy imports make configuration and parser tests runnable without Mininet.
        from mininet.net import Mininet
        from mininet.node import OVSSwitch
        from mininet.link import Link
        self.net = Mininet(controller=None, build=False, autoStaticArp=True, link=Link)
        self.owns_network = True
        sw = self.net.addSwitch(self.cfg['switch'], cls=OVSSwitch, failMode='standalone', protocols='OpenFlow13', datapath='kernel')
        for name in ('h1', 'h2', 'h3'):
            host = self.net.addHost(name, ip=self.cfg['hosts'][name])
            self.hosts[name] = host
            link = self.net.addLink(host, sw, port1=0, port2=self.cfg['switch_ports'][name])
            self.interfaces[name] = {'host': link.intf1.name, 'switch': link.intf2.name}
        self.net.build()
        self.net.start()
        bridge = self.cfg['switch']
        check(self.ovs.vs('list-br').split() == [bridge], 'unexpected bridge inventory')
        check('system@' in self.ovs.cmd('ovs-dpctl', 'show'), 'kernel datapath absent')
        check(set(self.ovs.vs('list-ports', bridge).split()) == {i['switch'] for i in self.interfaces.values()}, 'actual switch ports differ from owned links')
        for name, interfaces in self.interfaces.items():
            ofport = int(self.ovs.get('Interface', interfaces['switch'], 'ofport'))
            check(ofport > 0, 'invalid OpenFlow port')
            self.ports[name] = ofport
        check(len(set(self.ports.values())) == 3, 'duplicate actual OpenFlow port')
        self.egress = self.interfaces['h3']['switch']
        self.evidence['topology'] = {'bridge': bridge, 'interfaces': self.interfaces, 'ofports': self.ports, 'bottleneck_interface': self.egress, 'queues': {'delay_sensitive': 1, 'bulk': 2}}
        self.evidence['qos'] = self.ovs.attach(bridge, self.egress, self.cfg, self.owner)
        dst = str(ipaddress.IPv4Interface(self.cfg['hosts']['h3']).ip)
        self.evidence['flows'] = self.ovs.install_flows(bridge, self.ports, dst)
        # Wait briefly for OVSDB changes to reach kernel traffic control.
        deadline = time.monotonic() + 10
        while True:
            qdisc = self.ovs.cmd('tc', 'qdisc', 'show', 'dev', self.egress)
            classes = self.ovs.cmd('tc', 'class', 'show', 'dev', self.egress)
            try:
                check('qdisc htb ' in qdisc, 'receiver-facing HTB absent')
                self.evidence['kernel_rates'] = verify_htb(classes, self.cfg)
                break
            except RuntimeError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.25)
        # Ensure no competing rate limiter on the other links, and no ingress policing.
        for name, ints in self.interfaces.items():
            switch_int, host_int = ints['switch'], ints['host']
            check(int(self.ovs.get('Interface', switch_int, 'ingress_policing_rate')) == 0, 'unexpected ingress policing')
            if switch_int != self.egress:
                check(self.ovs.get('Port', switch_int, 'qos') == '[]', 'unexpected second port QoS')
                self._unshaped(self.ovs.cmd('tc', 'qdisc', 'show', 'dev', switch_int))
            output, err, code = self.hosts[name].pexec('tc', 'qdisc', 'show', 'dev', host_int)
            self.evidence['commands'].append({'host': name, 'argv': ['tc', 'qdisc', 'show', 'dev', host_int], 'stdout': output, 'stderr': err, 'returncode': code})
            check(code == 0, 'host qdisc readback failed')
            self._unshaped(output)
        check(self.net.pingAll(timeout='2') == 0, 'connectivity verification failed')
        self.evidence['ping_loss_percent'] = 0
        return self

    @staticmethod
    def _unshaped(text):
        # Plain veth links should use noqueue; allow ordinary non-shaping FIFO/FQ defaults.
        allowed = {'noqueue', 'pfifo', 'pfifo_fast', 'bfifo', 'fq', 'fq_codel', 'mq'}
        check(all(kind in allowed for kind in re.findall(r'\bqdisc\s+(\S+)', text)), 'competing/unknown qdisc detected')

    def _spawn(self, host, args):
        p = host.popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.processes.append(p)
        return p

    def _result(self, process, name, timeout):
        out, err = process.communicate(timeout=timeout)
        self.evidence.setdefault('iperf3', {})[name] = {'returncode': process.returncode, 'stdout': out, 'stderr': err}
        check(process.returncode == 0, f'{name} failed')
        return json.loads(out)

    def _ingress_snapshot(self):
        result = {}
        for name in ('h1', 'h2'):
            interface = self.interfaces[name]['switch']
            t0 = time.monotonic()
            raw = self.ovs.cmd('ip', '-j', '-s', 'link', 'show', 'dev', interface)
            t1 = time.monotonic()
            result[name] = parse_ingress_snapshot(raw, interface, t0, t1)
        return result

    def trial(self):
        # Keep all original shaping settings; replace only the diagnostic generator.
        cfg, v = self.cfg, self.cfg['verification']
        self.evidence['trial_method'] = 'paced_udp_v3_batched_with_upstream_ingress'
        time.sleep(v['warmup_seconds'])
        before = self.ovs.queue_bytes(cfg['switch'], self.ports['h3'])
        self.evidence['queue_bytes_before'] = before
        dst = str(ipaddress.IPv4Interface(cfg['hosts']['h3']).ip)
        probe = str(Path(__file__).with_name('topology_probe.py').resolve())
        start = time.monotonic() + 4.0
        common = ['--destination', dst, '--start', repr(start), '--duration', str(v['duration_seconds']), '--rate', str(v['offered_bps_per_source'])]
        jobs = {}
        for name, port in zip(('h1','h2'), v['server_ports']):
            source = str(ipaddress.IPv4Interface(cfg['hosts'][name]).ip)
            args = ['--source', source, '--port', str(port)] + common
            jobs['receiver_'+name] = self._spawn(self.hosts['h3'], [sys.executable, probe, 'receiver']+args)
        time.sleep(.4)
        for name, port in zip(('h1','h2'), v['server_ports']):
            source = str(ipaddress.IPv4Interface(cfg['hosts'][name]).ip)
            args = ['--source', source, '--port', str(port)] + common
            jobs['sender_'+name] = self._spawn(self.hosts[name], [sys.executable, probe, 'sender']+args)
        time.sleep(max(0, start - time.monotonic() - .3))
        check(all(p.poll() is None for p in jobs.values()), 'UDP probe startup failure')
        ingress_before = self._ingress_snapshot()
        self.evidence['ingress_before'] = ingress_before
        check(all(row['end_monotonic'] <= start for row in ingress_before.values()), 'upstream sample did not precede trial')
        # At sender completion snapshot upstream; egress may still be draining.
        results = {}
        for name in ('sender_h1', 'sender_h2'):
            results[name] = self._probe_result(jobs[name], name, v['duration_seconds']+15)
        ingress_after = self._ingress_snapshot()
        self.evidence['ingress_after'] = ingress_after
        check(all(row['start_monotonic'] >= start+v['duration_seconds'] for row in ingress_after.values()), 'upstream sample ended before trial')
        for name in ('receiver_h1', 'receiver_h2'):
            results[name] = self._probe_result(jobs[name], name, 15)
        after = self.ovs.queue_bytes(cfg['switch'], self.ports['h3'])
        self.evidence['queue_bytes_after'] = after
        self.evidence['final_tc_classes'] = self.ovs.cmd('tc', '-s', 'class', 'show', 'dev', self.egress)
        self.evidence['final_tc_qdisc'] = self.ovs.cmd('tc', '-s', 'qdisc', 'show', 'dev', self.egress)
        self.evidence['probe_results'] = results
        ingress = ingress_rates(ingress_before, ingress_after)
        self.evidence['upstream_ingress_bps'] = ingress
        sent = [results['sender_'+n]['accepted_bps'] for n in ('h1','h2')]
        received = [results['receiver_'+n]['received_bps'] for n in ('h1','h2')]
        self.evidence['observed_sender_bps'] = sent
        self.evidence['observed_receiver_bps'] = received
        self.evidence['trial'] = verify_paced_trial(cfg, results, ingress, before, after)
        return self.evidence['trial']

    def _probe_result(self, process, name, timeout):
        out, err = process.communicate(timeout=timeout)
        self.evidence.setdefault('udp_probe_processes', {})[name] = {'returncode': process.returncode, 'stdout': out, 'stderr': err}
        check(process.returncode == 0, f'{name} probe failed: {err}')
        return json.loads(out)

    def close(self):
        errors = []
        def attempt(fn):
            try:
                fn()
            except Exception as exc:
                errors.append(f'{type(exc).__name__}: {exc}')
        for p in self.processes:
            def stop(p=p):
                if p.poll() is None:
                    p.terminate()
                    try:
                        p.communicate(timeout=3)
                    except subprocess.TimeoutExpired:
                        p.kill()
                        p.communicate(timeout=3)
            attempt(stop)
        if self.owns_network:
            if self.egress:
                # Clear only the owned egress. A different attached object is never removed.
                def detach():
                    qos = self.ovs.get('Port', self.egress, 'qos')
                    if qos != '[]':
                        check(qos in self.ovs.owned_rows('QoS', self.owner), 'foreign QoS attached; cleanup needs investigation')
                        self.ovs.vs('clear', 'Port', self.egress, 'qos')
                attempt(detach)
            if self.net is not None:
                attempt(self.net.stop)
            for table in ('QoS', 'Queue'):
                def destroy(table=table):
                    for row in self.ovs.owned_rows(table, self.owner):
                        self.ovs.vs('--if-exists', 'destroy', table, row)
                    check(not self.ovs.owned_rows(table, self.owner), f'residual owned {table} rows')
                attempt(destroy)
            attempt(lambda: check(self.cfg['switch'] not in self.ovs.vs('list-br').split(), 'owned bridge remains'))
            for names in self.interfaces.values():
                attempt(lambda names=names: check(not any(Path('/sys/class/net', name).exists() for name in names.values()), 'owned interface remains'))
            attempt(lambda: check(all(p.poll() is not None for p in self.processes), 'owned traffic process remains'))
        self.evidence['cleanup'] = {'status': 'FAIL' if errors else ('PASS' if self.owns_network else 'NOT_STARTED'), 'errors': errors}
        return not errors
