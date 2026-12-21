"""Validate the fixed FR001/UC001 topology before any network side effects."""
import ipaddress
import json
from pathlib import Path


def require(condition, message):
    if not condition:
        raise ValueError(message)


def positive_int(value, label):
    require(type(value) is int and value > 0, f"{label} must be a positive integer")
    return value


def validate_topology(config):
    require(config['profile'] == 'mininet_topology_v1', 'unsupported topology profile')
    require(config['switch'] == 's1', 'switch must be s1 for this topology')
    hosts = config['hosts']
    require(set(hosts) == {'h1', 'h2', 'h3'}, 'exactly h1, h2, h3 required')
    ips = [ipaddress.IPv4Interface(hosts[h]) for h in ('h1', 'h2', 'h3')]
    require(len({ip.ip for ip in ips}) == 3, 'duplicate host address')
    require(all(ip.network == ipaddress.IPv4Network('10.0.0.0/24') and ip.ip not in (ip.network.network_address, ip.network.broadcast_address) for ip in ips), 'hosts must use usable 10.0.0.0/24 addresses')
    ports = config['switch_ports']
    require(set(ports) == set(hosts), 'port mapping must cover exactly three hosts')
    require(all(type(p) is int for p in ports.values()) and set(ports.values()) == {1, 2, 3}, 'unique switch ports 1, 2, 3 required')
    capacity = positive_int(config['capacity_bps'], 'capacity_bps')
    # Limit verification to a small, isolated virtual lab.
    require(capacity <= 100_000_000, 'capacity exceeds small-lab verification limit')
    queues = config['queues']
    require(set(queues) == {'delay_sensitive', 'bulk'}, 'exactly two classes required')
    delay, bulk = queues['delay_sensitive'], queues['bulk']
    for queue, qid, host in ((delay, 1, 'h1'), (bulk, 2, 'h2')):
        require(type(queue['id']) is int and queue['id'] == qid and queue['host'] == host, 'invalid class/queue identifier mapping')
        minimum = positive_int(queue['min_bps'], 'queue min_bps')
        maximum = positive_int(queue['max_bps'], 'queue max_bps')
        require(minimum <= maximum == capacity, 'both ceilings must equal parent capacity; no competing class caps')
    protected = positive_int(delay['protected_min_bps'], 'protected_min_bps')
    require(delay['min_bps'] < protected <= delay['max_bps'], 'protected minimum must exceed baseline within ceiling')
    require(protected + bulk['min_bps'] <= capacity, 'protected queue allocations exceed capacity')
    v = config['verification']
    require(1 <= positive_int(v['warmup_seconds'], 'warm-up') <= 30, 'invalid warm-up')
    require(10 <= positive_int(v['duration_seconds'], 'duration') <= 60, 'invalid trial duration')
    offered = positive_int(v['offered_bps_per_source'], 'offered rate')
    require(capacity < offered <= 2 * capacity, 'each source must oversubscribe parent with a bounded rate')
    for key, lower, upper in (('upper_tolerance_fraction', 0, .25), ('minimum_utilization_fraction', .5, 1)):
        val = v[key]
        require(type(val) in (int, float) and lower < val <= upper, f'invalid {key}')
    ser = v['server_ports']
    require(type(ser) is list and len(ser) == 2 and all(type(p) is int and 1024 <= p <= 65535 for p in ser) and len(set(ser)) == 2, 'two distinct unprivileged server ports required')
    return config


def load_topology(path):
    return validate_topology(json.loads(Path(path).read_text()))
