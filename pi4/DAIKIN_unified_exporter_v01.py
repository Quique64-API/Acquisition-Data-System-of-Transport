#!/usr/bin/env python3
# Process a recorded acquisition session for offline analysis.
"""Build a standalone DAIKIN experiment ZIP. Original acquisition files untouched."""
import argparse
import hashlib
import json
import subprocess
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
import pandas as pd

RUNS = Path.home()/'daikin-data-logger/DAIKIN_MPU_DHT_WiFi_TCP_v01/logs/real_sensor_tcp_runs'
STAGE = Path.home()/'daikin-v04_2'
KEY = Path.home()/'.ssh/id_ed25519_daikin_pi5'

parser = argparse.ArgumentParser()
parser.add_argument('--run', default='real_tcp_20261119T005907Z')
parser.add_argument('--pi5-video', default='/home/daikin/daikin-camera/recordings/daikin_cam/2026-11-18_18-59-09-485027.mp4')
args = parser.parse_args()

run = RUNS/args.run
outdir = STAGE/'exports'
outdir.mkdir(parents=True,exist_ok=True)
target = outdir/f'DAIKIN_unified_{run.name}.zip'
if target.exists():
    raise SystemExit(f'Archive already exists (not overwritten): {target}')

original = ['acceleration.csv','acceleration_frequency.csv','status.csv','wire.bin','packets.jsonl','summary.json']
source = {n:run/n for n in original}
source['bme280.csv'] = STAGE/'logs/node_a/decoded'/run.name/'bme280.csv'
source['gps.csv'] = STAGE/'logs/node_a/gps.csv'
source['pitot.csv'] = STAGE/'logs/node_b/pitot.csv'
missing = [str(p) for p in source.values() if not p.is_file()]
if missing:
    raise SystemExit('Missing required files:\n'+'\n'.join(missing))

acc = pd.read_csv(source['acceleration.csv'],usecols=['recv_utc'])
times = pd.to_datetime(acc['recv_utc'], utc=True, errors='coerce')
if times.isna().any() or times.empty:
    raise SystemExit('Acceleration timestamps invalid')
start,end = times.min(),times.max()
summary = json.loads(source['summary.json'].read_text())
env = pd.read_csv(source['bme280.csv'])
if env.empty:
    raise SystemExit('Decoded BME280 CSV is empty')

selected = {}
for sensor in ['gps','pitot']:
    data = pd.read_csv(source[f'{sensor}.csv'])
    stamps = pd.to_datetime(data['received_utc'],utc=True,errors='coerce')
    filtered = data.loc[stamps.between(start,end,inclusive='both')].copy()
    if filtered.empty:
        raise SystemExit(f'No {sensor.upper()} samples overlap the session window')
    selected[sensor]=filtered

with tempfile.TemporaryDirectory(prefix='daikin_export_',dir=outdir) as td:
    video = Path(td)/'camera.mp4'
    ssh_opts=['-i',str(KEY),'-o','BatchMode=yes','-o','ConnectTimeout=12']
    remote='daikin@172.20.10.6'
    probe=subprocess.run(['ssh',*ssh_opts,remote,'ffprobe','-v','error',
        '-show_entries','format=duration,size','-of','json',args.pi5_video],
        capture_output=True,text=True,check=True)
    video_info=json.loads(probe.stdout)['format']
    subprocess.run(['scp','-q',*ssh_opts,f'{remote}:{args.pi5_video}',str(video)],check=True)
    if video.stat().st_size != int(video_info['size']):
        raise SystemExit('Camera file copy has an unexpected size')
    digest = hashlib.sha256()
    with video.open('rb') as fp:
        for chunk in iter(lambda:fp.read(1024*1024),b''):
            digest.update(chunk)
    manifest={
        'schema':'DAIKIN_unified_session_v0.1',
        'created_utc':datetime.now(timezone.utc).isoformat(),
        'session_id':run.name,
        'sensor_window_start_utc':start.isoformat(),
        'sensor_window_end_utc':end.isoformat(),
        'sensor_window_seconds':round((end-start).total_seconds(),6),
        'counts':{
            'acceleration':len(acc),
            'bme280':len(env),
            'gps_packets':len(selected['gps']),
            'gps_valid_fixes':int(selected['gps']['fix_valid'].astype(str).str.lower().eq('true').sum()),
            'pitot':len(selected['pitot']),
        },
        'legacy_summary_status':summary.get('status'),
        'legacy_parser_note':'The legacy v0.3 recorder does not recognize ESP32 A BME280 frame ID 0x1B0. Preserve original CHECK status.',
        'camera':{
            'source_host':'172.20.10.6',
            'source_path':args.pi5_video,
            'duration_s':float(video_info['duration']),
            'size_bytes':video.stat().st_size,
            'sha256':digest.hexdigest(),
        },
        'synchronization_note':'GPS and Pitot filtered by Raspberry Pi 4 receive timestamps. Video selected by observed matching file timestamps and duration. Frame-accurate synchronization NOT established.',
    }
    partial=target.with_suffix('.zip.partial')
    try:
        with zipfile.ZipFile(partial,'w',compression=zipfile.ZIP_DEFLATED,compresslevel=6,allowZip64=True) as archive:
            for n in original:
                archive.write(source[n], f'{run.name}/original/{n}')
            archive.write(source['bme280.csv'],f'{run.name}/sensors/bme280.csv')
            for s in ['gps','pitot']:
                archive.writestr(f'{run.name}/sensors/{s}.csv',selected[s].to_csv(index=False))
            archive.write(video,f'{run.name}/video/camera.mp4')
            archive.writestr(f'{run.name}/manifest.json',json.dumps(manifest,indent=2)+'\n')
        with zipfile.ZipFile(partial) as archive:
            damaged=archive.testzip()
            if damaged:
                raise SystemExit(f'ZIP failed integrity test: {damaged}')
        partial.rename(target)
    finally:
        partial.unlink(missing_ok=True)

print('SUCCESS:',target)
print('ZIP size:',round(target.stat().st_size/1e6,2),'MB')
print('Counts:',manifest['counts'])
print('Video duration:',manifest['camera']['duration_s'],'s')
print('Original recorder status (unchanged):',manifest['legacy_summary_status'])
print('Archive CRC verification: PASS')
