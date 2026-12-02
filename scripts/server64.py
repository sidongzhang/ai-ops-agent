#!/usr/bin/env python3
"""Maintain the dedicated AIOps deployment on server 64."""
import argparse
import importlib.util
import os
from pathlib import Path
import subprocess
import time
ROOT = Path(__file__).resolve().parents[2]
REPO = ROOT / 'repo'
BIN = ROOT / 'runtime/services/bin'
ENV = dict(os.environ, PATH=f'{REPO}/backend/.venv/bin:{BIN}:/data/zhangsidong/.local/bin:/usr/bin:/bin', UV_CACHE_DIR=str(ROOT/'runtime/uv-cache'), PGPASSFILE=str(ROOT/'config/pgpass'))
def run(args, cwd=REPO, **kwargs):
    return subprocess.run([str(a) for a in args], cwd=cwd, env=ENV, check=True, **kwargs)
def backup():
    p=ROOT/'backups'/time.strftime('controlplane-%Y%m%d-%H%M%S.dump')
    run([BIN/'pg_dump','-h','127.0.0.1','-p','15432','-U','ops','-d','controlplane','-Fc','--no-owner','--no-acl','-f',p])
    p.chmod(0o600)
    print(f'Database backup: {p}')
def deploy():
    backup()
    run([BIN/'uv','sync','--directory','backend','--python',BIN/'python','--frozen'])
    run(['npm','ci','--no-audit','--no-fund'],REPO/'frontend')
    run(['npm','run','lint'],REPO/'frontend')
    release=ROOT/'data/releases'/time.strftime('%Y%m%d-%H%M%S')
    run(['npm','run','build','--','--outDir',release],REPO/'frontend')
    target=REPO/'frontend/dist-prod'
    spec=importlib.util.spec_from_file_location('assets',REPO/'scripts/prepare-local-stack.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    module.preserve_previous_assets(release,target)
    if target.is_dir() and not target.is_symlink():
        target.rename(ROOT/'backups'/time.strftime('frontend-%Y%m%d-%H%M%S'))
    next_link=target.with_name('.dist-prod.next')
    if next_link.is_symlink(): next_link.unlink()
    next_link.symlink_to(release);next_link.replace(target)
    run(['systemctl','--user','stop','aiops-beat','aiops-worker','aiops-diagnosis'])
    run(['systemctl','--user','restart','aiops-api'])
    for _ in range(60):
        result=subprocess.run(['curl','-fsS','--max-time','2','http://127.0.0.1:18000/healthz'],env=ENV,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        if result.returncode==0:break
        time.sleep(1)
    else:raise RuntimeError('API not ready; worker/beat remain stopped. Inspect logs/api.log')
    run(['systemctl','--user','start','aiops-worker','aiops-diagnosis','aiops-beat'])
    run(['curl','-fsS','http://127.0.0.1:18080/healthz'])
    print('Deployment complete. Verify public URL before pushing the release commit.')
if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['status','start','stop','backup','deploy'])
    action=parser.parse_args().action
    if action=='backup':backup()
    elif action=='deploy':deploy()
    elif action=='status':run(['systemctl','--user','--no-pager','status','aiops.target','aiops-api','aiops-worker','aiops-diagnosis','aiops-beat','aiops-web','aiops-tunnel'])
    else:run(['systemctl','--user',action,'aiops.target'])
