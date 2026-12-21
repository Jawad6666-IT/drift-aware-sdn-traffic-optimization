"""Dedicated Mininet final batch. Default command verifies inputs without sampling."""
import argparse
import csv
import fcntl
import hashlib
import json
import os
import platform
import random
import shutil
import signal
import subprocess
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))
import plan_final as design
import run_mininet_pilot as lab
from sdn_fyp.workload import canonical_hash, require
from sdn_fyp.telemetry import percentile

BASE = 'df19ead28022fdc00df09e9a4972de58acf0b66e'
OUT = ROOT/'reports/mininet/final_v1'
PLAN_FILES = {
    'configs/mininet_final_candidate.json': '57558ffcde43af69669422af039186637131a3cd28f65f78727e5bed4052b027',
    'docs/final_protocol.md': '63fd5d00a48c7e3532c1ae3e36e844bf6c9c2fe87741182389f320a64cf2c561',
    'docs/final_registry.csv': 'a659d051bde1655adf7aed1a9726c476f5e5b7eeee923c99ed1015bf2328e7b2',
    'scripts/plan_final.py': '21e5ec93f5ff35501451d9ea95e30c0b721990eb60e25a26b6987af28ac9fa4b',
    'tests/unit/test_final_plan.py': '4376efff19c786a98e6b008f5db9235b43052e6908d9c8c1fecb9d3e5b057fda',
}
EXTRA = ['scripts/final_batch.py','tests/unit/test_final_batch.py','docs/final_batch.md']
FILES = list(PLAN_FILES)+EXTRA


def read(path):
    return json.loads(path.read_text())


def sha(path):
    require(path.is_file() and not path.is_symlink(), 'Missing or linked file '+str(path))
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save(path, data):
    with path.open('x') as f:
        json.dump(data, f, indent=2, allow_nan=False)
        f.flush()
        os.fsync(f.fileno())


def utc():
    return datetime.now(timezone.utc).isoformat()


def git(*args):
    return subprocess.check_output(['git','-C',str(ROOT),*args],text=True).strip()


def design_check():
    for name, digest in PLAN_FILES.items():
        require(sha(ROOT/name)==digest,'Step 19 candidate changed: '+name)
    plan = design.audit()
    require(len(design.registry())==36,'Registry mismatch')
    return plan


def inputs():
    plan=design_check()
    ref=None
    for mode,digest in plan['pilots'].items():
        p=ROOT/f'reports/mininet/backend_pilots_v1/pilot_{mode}_207_001/pilot_manifest.json'
        require(sha(p)==digest,'Pilot changed: '+mode)
        m=read(p)
        require(m['policy']==mode and m['status']=='PASS' and m['final_data_accessed'] is False
                and m['schedule_sha256']==plan['pilot_schedule_sha256'],'Invalid pilot')
        if ref is None:
            ref=m['input_sha256']
        require(ref==m['input_sha256'],'Unmatched pilot inputs')
    for name,digest in ref.items():
        require(sha(ROOT/name)==digest,'Pilot dependency changed: '+name)
    require({str(p.relative_to(ROOT)) for p in (ROOT/'src/sdn_fyp').glob('*.py')}==
            {p for p in ref if p.startswith('src/sdn_fyp/')},'Source inventory changed')
    policy,topo,cfg=lab.settings(ROOT)
    bundle=lab.frozen(ROOT,policy)
    profile=lab.load_profile(ROOT/'configs/scenarios/mininet_telemetry_dev.json')
    workload=read(ROOT/'configs/scenarios/mininet_development.json')
    names=FILES+['configs/scenarios/mininet_development.json',
                 'data/processed/mininet_v1/dataset_manifest.json']
    hashes={**ref,**{n:sha(ROOT/n) for n in names}}
    return plan,policy,topo,cfg,bundle,profile,workload,hashes


def make_schedule(plan,topo,w,scenario,seed):
    """Pure constructor. Called on reserved seeds only after the live freeze gate."""
    require(scenario in ('stable','shifted') and seed in plan['seeds'],'Outside design')
    rng=random.Random(seed)
    rates=[rng.choice(plan['shift_bulk_bps'] if scenario=='shifted' and i>=10
                      else plan['stable_bulk_bps']) for i in range(20)]
    spec=dict(profile='final_v1',scope='frozen final experiment',purpose='final',
              scenario=scenario,seed=seed,duration_seconds=600,sample_seconds=5,
              tail_seconds=2,payload_bytes=1000,minimum_attempt_fraction=.95,
              minimum_accept_fraction=.95,flows={})
    for label in lab.CLASSES:
        f=dict(w['flows'][label])
        f.pop('rate_bps',None)
        require(f['host']==topo['queues'][label]['host'] and f['start_offset_seconds']==0,
                'Class binding changed')
        f.update({'class':label,'source_ip':topo['hosts'][f['host']].split('/')[0],
                  'destination_ip':topo['hosts']['h3'].split('/')[0],'segments':[]})
        seq=0
        for i in range(120):
            rate=plan['delay_bps'] if label=='delay_sensitive' else rates[i//6]
            require(0<rate<=20000000,'Rate outside lab limits')
            packets=rate*5//8000
            f['segments'].append(dict(index=i,start_offset_seconds=i*5,duration_seconds=5,
                requested_bps=rate,scheduled_packets=packets,first_sequence=seq))
            seq+=packets
        f['total_scheduled_packets']=seq
        spec['flows'][label]=f
    return spec


def outcome(path,spec):
    flow=spec['flows']['delay_sensitive']
    lo=flow['segments'][60]['first_sequence']
    samples=read(path/'sender_delay_sensitive.json')['rtt_samples']
    values=[x['rtt_ms'] for x in samples if lo<=x['sequence']<flow['total_scheduled_packets']]
    with (path/'delivery_windows.csv').open() as f:
        rows=[r for r in csv.DictReader(f) if int(r['window_index'])>=60]
    bulk=[r for r in rows if r['traffic_class']=='bulk']
    require(sorted(int(r['window_index']) for r in bulk)==list(range(60,120)), 'Bulk window gap')
    require(len(values)==sum(int(r['rtt_count']) for r in rows if r['traffic_class']=='delay_sensitive'),
            'Missing RTT observations')
    return dict(window_s=[300,600],rtt_count=len(values),p95_ms=percentile(values,.95),
                bulk_bps=sum(int(r['arrival_window_packets']) for r in bulk)*8000/300)


def verify(path,m,spec):
    require(read(path/'schedule.json')==spec and canonical_hash(spec)==m['schedule_sha256'],
            'Schedule mismatch')
    require(m['cleanup']=={'status':'PASS','errors':[]} and m['restoration']=='RESTORED',
            'Cleanup or restoration failed')
    ticks=[json.loads(s) for s in (path/'ticks.jsonl').read_text().splitlines()]
    events=[e for e in m['events'] if e['phase']=='DECISION']
    require(len(ticks)==120 and len(events)==119 and m['delivery_rows']==240 and
            m['recorded_boundaries']==121 and m['valid_offered_windows']>=114 and
            lab.score(ticks)==m['scores'],'Incomplete or inconsistent measurements')
    last=None
    rate=1000000
    changes=0
    for i,t in enumerate(ticks):
        due=m['scheduled_start_monotonic']+5*(i+1)
        require(t['index']==i and due<=t['begin']<=t['finish']<due+5,'Deadline missed')
        if i==119:
            continue
        e=events[i]
        require(e['before']['current_min_bps']==rate and e['before']['verified'] and
                e['request']['issue_s']==(i+1)*5 and e['status']==t['decision']['status']
                and e['reason']==t['decision']['reason'],'Decision trace mismatch')
        if e['status']=='APPLIED':
            require(e['write_attempted'] and e['reason']=='READBACK_MATCH' and
                    e['target_bps']==e['readback']['rate']==e['request']['requested_min_bps']
                    and e['target_bps'] in (1000000,3000000) and rate!=e['target_bps']
                    and e['preflight']['rate']==rate and e['write_start']<e['request']['expires_monotonic']
                    and (last is None or e['write_start']-last>=15),'Unsafe write')
            last=e['after']['last_verified_change_monotonic']
            require(e['start']<=e['write_start']<=e['write_end']<=last<=e['end'],'Invalid clocks')
            rate=e['target_bps']
            changes+=1
        else:
            require(e['status']=='BLOCKED' and not e['write_attempted'],'Unexpected write')
        require(e['after']['verified'] and e['after']['current_min_bps']==rate
                and e['after']['applied_actions']==changes,'Queue state mismatch')
    require(changes==m['metrics']['actions']<=10 and (m['policy']!='ordinary' or changes==0),
            'Action accounting failed')
    return outcome(path,spec)


def artifacts(path):
    return {p.name:sha(p) for p in sorted(path.iterdir()) if p.name!='manifest.json'}


def trial(path,m,spec,data):
    _,policy,topo,cfg,bundle,profile,_,_=data
    t=a=None
    try:
        save(path/'schedule.json',spec)
        t=lab.TopologyManager(topo,m)
        t.start()
        a=lab.Actuator(lab.OwnedQueue(t,policy,cfg),policy,m['run_id'],m['policy'],m['events'])
        require(a.reconcile()['status']=='VERIFIED' and a.snapshot.current_min_bps==1000000,
                'Baseline not confirmed')
        lab.execute(t,spec,profile,path,m,a,bundle)
    finally:
        jobs=m.pop('_jobs',{})
        try:
            if a:
                m['restoration']=a.restore()['status']
        finally:
            if t:
                t.close()
            for key,job in jobs.items():
                m['processes'][key].setdefault('returncode',job.poll())
    m['second_half']=verify(path,m,spec)


def run_one(path,row,spec,data,seal,reason=None):
    path.mkdir(exist_ok=False)
    m=dict(status='FAIL',run_id=path.name,order=row[0],scenario=row[2],seed=row[3],policy=row[4],
           purpose='final',started=utc(),start_clock=time.monotonic(),seal=seal,events=[],processes={},
           schedule_sha256=canonical_hash(spec),retry_reason=reason,model_versions=data[4][0]['versions'],
           environment=dict(kernel=platform.release(),python=sys.version,cpu_count=os.cpu_count()))
    save(path/'started.json',dict(run_id=path.name,seal=seal,started=m['started'],retry_reason=reason))
    try:
        trial(path,m,spec,data)
        m['status']='PASS'
    except BaseException:
        m['error']=traceback.format_exc()
        raise
    finally:
        m['ended']=utc()
        m['elapsed_s']=time.monotonic()-m['start_clock']
        m['files']=artifacts(path)
        save(path/'manifest.json',m)


def audit_run(path,row,spec,seal):
    m=read(path/'manifest.json')
    require(m['status']=='PASS' and m['run_id']==path.name and m['seal']==seal
            and (m['order'],m['scenario'],m['seed'],m['policy'])==(row[0],row[2],row[3],row[4])
            and m['files']==artifacts(path),'Changed or invalid run '+path.name)
    require(verify(path,m,spec)==m['second_half'],'Outcome changed')


def select(base,row,retry):
    first=base/row[5]
    second=base/(row[5][:-3]+'002')
    if second.exists():
        require(first.exists() and not retry,'Retry already exists or orphaned')
        if (first/'manifest.json').exists():
            require(read(first/'manifest.json')['status']=='FAIL','Cannot replace pass')
        return second
    if retry:
        require(first.is_dir(),'No failed attempt')
        if (first/'manifest.json').exists():
            m=read(first/'manifest.json')
            require(m['status']=='FAIL' and m.get('cleanup',{}).get('status')!='FAIL',
                    'Cannot retry success or failed cleanup')
        return second
    return first


def walk(base,rows,data,seal,mode,limit,retry_id=None,reason=None):
    """Verify prior runs in order and never silently skip a failed attempt."""
    require(not retry_id or (mode=='run' and reason and retry_id in [r[5] for r in rows]),
            'Retry requires an existing registry ID and documented interruption')
    gap=False
    for row in rows:
        first=base/row[5]
        second=base/(row[5][:-3]+'002')
        if first.exists() or second.exists():
            require(not gap and first.is_dir() and not first.is_symlink() and not second.is_symlink(),
                    'Out-of-order or linked evidence')
        else:
            gap=True
    new=0
    matched={}
    missing=False
    for row in rows:
        retry=retry_id==row[5]
        path=select(base,row,retry)
        if path.exists():
            require(not missing,'Unexpected out-of-order evidence')
        elif mode=='audit':
            missing=True
            continue
        elif retry_id and not retry:
            raise ValueError('Retry must address first incomplete row')
        elif new>=limit:
            break
        spec=make_schedule(data[0],data[2],data[6],row[2],row[3])
        digest=canonical_hash(spec)
        require(matched.setdefault(row[1],digest)==digest,'Schedule mismatch within block')
        receipt=base/(path.name+'.sha256')
        if not path.exists():
            require(not receipt.exists(),'Missing evidence for saved receipt')
            require(shutil.disk_usage(base).free>1024**3,'Less than 1 GiB free')
            for name,expected in data[-1].items():
                require(sha(ROOT/name)==expected,'Frozen input changed: '+name)
            print('START',row[0],path.name,flush=True)
            run_one(path,row,spec,data,seal,reason if retry else None)
            audit_run(path,row,spec,seal)
            save(receipt,sha(path/'manifest.json'))
            new+=1
            if retry:
                retry_id=None
        require(receipt.is_file() and read(receipt)==sha(path/'manifest.json'),
                'Missing or changed manifest receipt. Stop and inspect '+path.name)
        audit_run(path,row,spec,seal)
        print('VERIFIED',row[0],path.name,flush=True)
    return new


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command',choices=['check','freeze','run','audit'],default='check',nargs='?')
    parser.add_argument('--seal')
    parser.add_argument('--limit',type=int,default=1,choices=range(1,37))
    parser.add_argument('--retry-id')
    parser.add_argument('--interruption',choices=['host_power_loss','vm_shutdown'])
    args=parser.parse_args()
    require(bool(args.retry_id)==bool(args.interruption),'Incomplete retry documentation')
    require(git('branch','--show-current')=='local-development','Unexpected branch')
    head=git('rev-parse','HEAD')
    require(not git('status','--porcelain','--untracked-files=no'),'Tracked changes exist')
    data=inputs()
    print('DEPENDENCIES_VERIFIED',head,flush=True)
    print('DISK_FREE_GiB',round(shutil.disk_usage(ROOT).free/2**30,2))
    print('OUTPUT_IGNORED',subprocess.call(['git','check-ignore','-q','reports/mininet/final_v1/freeze.json'],cwd=ROOT)==0)
    for file in EXTRA:
        print(sha(ROOT/file),file)
    if args.command=='check':
        require(head==BASE or git('rev-parse','HEAD^')==BASE,'Unexpected base')
        print('BATCH_PREFLIGHT_OK 36 PLANNED 0 LAUNCHED BY CHECK')
        return
    require(git('rev-parse','HEAD^')==BASE and
            sorted(git('diff','--name-only',BASE,head).splitlines())==sorted(FILES),
            'Commit exactly the eight verified plan and batch files first')
    require(not git('status','--porcelain'),'Untracked content. Inspect git status')
    import numpy, sklearn
    env=dict(python=platform.python_version(),sklearn=sklearn.__version__,numpy=numpy.__version__,
             ovs=subprocess.check_output(['ovs-vsctl','--version'],text=True).splitlines()[0],
             mininet=subprocess.check_output(['mn','--version'],text=True,stderr=subprocess.STDOUT).strip())
    fixed=dict(commit=head,hashes=data[-1],environment=env,protocol=data[0],
               authorization='Final protocol adopted by explicit freeze command only',
               registry=design.table(),analysis='Pooled echo RTT and bulk arrivals in [300,600)')
    seal_path=OUT/'freeze.json'
    if args.command=='freeze':
        require(os.geteuid()!=0,'Freeze as project owner')
        require(git('check-ignore','reports/mininet/final_v1/freeze.json'),'Output must be ignored')
        OUT.mkdir(parents=True,exist_ok=False)
        save(seal_path,dict(fixed=fixed,created_utc=utc()))
        print('FROZEN_NO_RUNS',sha(seal_path))
        return
    require(args.seal and args.seal==sha(seal_path) and read(seal_path)['fixed']==fixed,
            'Supply original freeze digest and unchanged environment')
    if args.command=='audit':
        walk(OUT,design.registry(),data,args.seal,'audit',0)
        print('EXISTING_RUN_AUDIT_OK')
        return
    require(os.geteuid()==0,'Dedicated Ubuntu VM only. Live execution needs sudo')
    def stop(sig,frame):
        raise KeyboardInterrupt('Termination requested')
    signal.signal(signal.SIGTERM,stop)
    with open('/run/lock/sdn_fyp_topology.lock','a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        n=walk(OUT,design.registry(),data,args.seal,'run',args.limit,args.retry_id,args.interruption)
        print('NEW_RUNS_VERIFIED',n)


if __name__=='__main__':
    main()
