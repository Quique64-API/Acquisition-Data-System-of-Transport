#!/usr/bin/env python3
"""Optional narrow legacy UI fix. --check is read-only, --apply backs up first.

Use only between recordings; does not modify the original binary recorder protocol.
"""
from __future__ import annotations
import argparse
import ast
import datetime
import shutil
from pathlib import Path

DEFAULT=Path.home()/'DAIKIN_RealTime_Dashboard_v03/dashboard/daikin_dashboard.py'
BAD="not math.isnan(s['last_temp_c'])"
GOOD="(isinstance(s.get('last_temp_c'), (int, float)) and math.isfinite(s['last_temp_c']))"

def patch(path,apply=False,backup_dir=None):
    path=Path(path)
    code=path.read_text()
    if BAD not in code:
        if GOOD in code:return 'Already guarded; no changes'
        raise ValueError('Expected legacy temperature expression not found; no changes')
    if code.count(BAD)!=1:
        raise ValueError('Expected exactly one legacy expression; no changes')
    revised=code.replace(BAD,GOOD,1)
    ast.parse(revised)
    if not apply:return 'Vulnerable expression detected. Use --apply when NOT recording.'
    backup_dir=Path(backup_dir or Path.home()/'daikin-backups')
    backup_dir.mkdir(parents=True,exist_ok=True)
    archive=backup_dir/f'daikin_dashboard_v03_BEFORE_DHT_UI_{datetime.datetime.now().strftime("%Y%m%d_%H%M%S")}.py'
    shutil.copy2(path,archive)
    path.write_text(revised)
    return f'Patched UI only. Backed up original to {archive}. Restart v0.3 to apply.'

if __name__=='__main__':
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--source',type=Path,default=DEFAULT)
    ap.add_argument('--apply',action='store_true',help='Opt-in modification of v0.3 UI; leave recorder idle')
    args=ap.parse_args()
    print(patch(args.source,args.apply))
