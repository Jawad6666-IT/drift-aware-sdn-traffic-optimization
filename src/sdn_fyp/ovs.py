"""Owned OVS operations. All commands use argument vectors, no shell expansion."""
import re
import subprocess
from uuid import UUID


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


class OVSAdapter:
    def __init__(self, log):
        self.log = log

    def cmd(self, *args):
        result = subprocess.run(args, text=True, capture_output=True, timeout=20)
        self.log.append({'argv': list(args), 'returncode': result.returncode, 'stdout': result.stdout, 'stderr': result.stderr})
        result.check_returncode()
        return result.stdout.strip()

    def vs(self, *args):
        return self.cmd('ovs-vsctl', '--timeout=10', *args)

    def of(self, *args):
        return self.cmd('ovs-ofctl', '-O', 'OpenFlow13', *args)

    def get(self, table, row, column):
        return self.vs('get', table, row, column).strip('"')

    def owned_rows(self, table, owner):
        raw = self.vs('--bare', '--no-heading', '--columns=_uuid', 'find', table, f'external_ids:sdn_fyp_run={owner}')
        return [str(UUID(x)) for x in raw.split()]

    def attach(self, bridge, egress, cfg, owner):
        c = cfg['capacity_bps']
        delay, bulk = (cfg['queues'][k] for k in ('delay_sensitive', 'bulk'))
        tag = f'external_ids:sdn_fyp_run={owner}'
        self.vs('--', 'set', 'Port', egress, 'qos=@qos', '--', '--id=@qos', 'create', 'QoS', 'type=linux-htb', f'other-config:max-rate={c}', 'queues:1=@q1', 'queues:2=@q2', tag,
                '--', '--id=@q1', 'create', 'Queue', f'other-config:min-rate={delay["min_bps"]}', f'other-config:max-rate={c}', tag,
                '--', '--id=@q2', 'create', 'Queue', f'other-config:min-rate={bulk["min_bps"]}', f'other-config:max-rate={c}', tag)
        qos = str(UUID(self.get('Port', egress, 'qos')))
        qids = {qid: str(UUID(self.get('QoS', qos, f'queues:{qid}'))) for qid in (1, 2)}
        check(self.owned_rows('QoS', owner) == [qos] and set(self.owned_rows('Queue', owner)) == set(qids.values()) and len(set(qids.values())) == 2, 'owned QoS/queue mapping mismatch')
        check(self.get('QoS', qos, 'type') == 'linux-htb' and int(self.get('QoS', qos, 'other-config:max-rate')) == c, 'parent QoS readback mismatch')
        for qid, queue in ((1, delay), (2, bulk)):
            check(int(self.get('Queue', qids[qid], 'other-config:min-rate')) == queue['min_bps'], 'queue minimum mismatch')
            check(int(self.get('Queue', qids[qid], 'other-config:max-rate')) == c, 'queue ceiling mismatch')
        return {'qos_uuid': qos, 'queue_uuids': qids, 'capacity_bps': c}

    def install_flows(self, bridge, ports, receiver):
        self.of('del-flows', bridge)
        self.of('add-flow', bridge, 'priority=0,actions=NORMAL')
        for host, qid in (('h1', 1), ('h2', 2)):
            self.of('add-flow', bridge, f'priority=100,in_port={ports[host]},ip,nw_dst={receiver},actions=set_queue:{qid},output:{ports["h3"]}')
        raw = self.of('dump-flows', bridge)
        for host, qid in (('h1', 1), ('h2', 2)):
            check(any(f'in_port={ports[host]}' in line and f'nw_dst={receiver}' in line and f'actions=set_queue:{qid},output:{ports["h3"]}' in line for line in raw.splitlines()), 'traffic classification rule not read back')
        check(any('priority=0' in line and 'actions=NORMAL' in line for line in raw.splitlines()), 'return forwarding missing')
        return raw

    def queue_bytes(self, bridge, port):
        return parse_queue_bytes(self.of('queue-stats', bridge, str(port)))


def parse_queue_bytes(text):
    counts = {}
    for qid in (1, 2):
        match = re.search(rf'queue\s+{qid}:.*?\b(?:tx_)?bytes=(\d+)', text)
        check(match is not None, f'queue {qid} byte counter missing')
        counts[qid] = int(match.group(1))
    return counts


def parse_htb_rates(text):
    """Normalize tc text rate/ceil units to bit/s (decimal SI)."""
    rates = []
    for line in text.splitlines():
        if not line.startswith('class htb '):
            continue
        vals = re.findall(r'\b(rate|ceil)\s+([\d.]+)([KMG]?bit)\b', line, re.I)
        scale = {'bit': 1, 'kbit': 1000, 'mbit': 1000000, 'gbit': 1000000000}
        row = {key.lower(): round(float(n) * scale[unit.lower()]) for key, n, unit in vals}
        if set(row) == {'rate', 'ceil'}:
            rates.append(row)
    return rates


def verify_htb(text, config):
    rates = parse_htb_rates(text)
    c = config['capacity_bps']
    required = [{'rate': c, 'ceil': c}] + [{'rate': q['min_bps'], 'ceil': c} for q in config['queues'].values()]
    for row in required:
        check(row in rates, f'kernel HTB class absent: {row}')
    return rates
