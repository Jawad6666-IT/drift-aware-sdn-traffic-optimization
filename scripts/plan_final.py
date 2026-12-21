"""Offline final design and preflight. No traffic generation or test data access."""
import csv, hashlib, io, json, shutil, subprocess
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
MODES = ('ordinary','reactive','point','interval_only','drift_only','proposed')
SEEDS = (1001,1002,1003)
def check(ok, message):
    if not ok:
        raise ValueError(message)

def registry():
    # Williams square. Each mode appears once per position and each
    # ordered within-block predecessor pair appears exactly once overall.
    out = []
    for b in range(6):
        seed = SEEDS[b//2]
        scenario = ('stable','shifted','shifted','stable','stable','shifted')[b]
        for offset in (0,1,5,2,4,3):
            mode = MODES[(b+offset)%6]
            out.append((len(out)+1,b+1,scenario,seed,mode,
                        f'final_{scenario}_{seed}_{mode}_001','PLANNED'))
    return out

def table():
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator='\n')
    writer.writerow('order block scenario seed policy run_id status'.split())
    writer.writerows(registry())
    return buf.getvalue()

def evaluate(pairs):
    """Tuples: seed, proposed/reference RTT p95 ms, proposed/reference bulk bps.
    Separate checks of completeness, action safety and run validity are mandatory."""
    import math
    check(len(pairs)==3 and sorted(p[0] for p in pairs)==list(SEEDS),'Incomplete pairs')
    d, penalty = [], []
    for seed,p,r,b,t in pairs:
        check(all(math.isfinite(x) and x>=0 for x in (p,r,b,t)) and t>0,'Undefined outcome')
        d.append(p-r)
        penalty.append((t-b)/t)
    return d,penalty,sum(d)/3<=-1 and all(x<0 for x in d) and max(penalty)<=.05

def audit(root=ROOT):
    read = lambda name: json.loads((root/name).read_text())
    plan = read('configs/mininet_final_candidate.json')
    check(plan['status']=='CANDIDATE' and not plan['allow_live'], 'Unexpected scope')
    check(plan['seeds']==list(SEEDS) and plan['modes']==list(MODES), 'Design changed')
    check((root/'docs/final_registry.csv').read_bytes()==table().encode(),'Registry changed')
    p = read('configs/mininet_policy.json')
    for key,val in plan['policy'].items():
        check(p[key]==val, 'Policy mismatch '+key)
    for f in ('mininet_telemetry_dev','mininet_development'):
        check(read('configs/scenarios/'+f+'.json')['reserved_final_seeds']==list(SEEDS),
              'Seed reservation mismatch')
    return plan

def main():
    plan=audit()
    git=lambda *args: subprocess.check_output(['git',*args],cwd=ROOT,text=True).strip()
    head=git('rev-parse','HEAD')
    check(head.startswith('df19ead') and git('branch','--show-current')=='local-development','Wrong commit')
    check(not git('status','--porcelain','--untracked-files=no'),'Tracked changes')
    print('HEAD',head)
    for f in ('configs/mininet_final_candidate.json','docs/final_registry.csv','docs/final_protocol.md',
              'scripts/plan_final.py','tests/unit/test_final_plan.py'):
        print(hashlib.sha256((ROOT/f).read_bytes()).hexdigest(),f)
    print('Free GiB',round(shutil.disk_usage(ROOT).free/2**30,2))
    for key,digest in plan['pilots'].items():
        rid='pilot_'+key+'_207_001'
        path=ROOT/'reports/mininet/backend_pilots_v1'/rid/'pilot_manifest.json'
        check(hashlib.sha256(path.read_bytes()).hexdigest()==digest,'Pilot changed '+key)
        m=json.loads(path.read_text())
        check(m['status']=='PASS' and m['policy']==key and m['final_data_accessed'] is False,'Pilot invalid')
        check(m['schedule_sha256']==plan['pilot_schedule_sha256'],'Schedule changed')
        for rel,expected in m['input_sha256'].items():
            check(hashlib.sha256((ROOT/rel).read_bytes()).hexdigest()==expected,'Input changed '+rel)
        print('PILOT_INPUTS_OK',key)
    print('PLAN_VERIFIED 36 PLANNED 0 LAUNCHED')
if __name__=='__main__':
    main()
