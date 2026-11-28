#!/usr/bin/env python3
"""DAIKIN v0.4.4.1: completed-session-only, non-destructive unified ZIP exporter.

Sources: original v0.3 run (read-only), derived BME, continuous Pi4
GPS/Pitot collectors (window-filtered), and verified Pi5 MediaMTX MP4(s).
No frame-level camera synchronization is claimed.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import pandas as pd

RUN_ID_RE = re.compile(r'^real_tcp_\d{8}T\d{6}Z$')
VIDEO_RE = re.compile(r'^(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}-\d{6})\.mp4$')
ORIGINAL_FILES = ('acceleration.csv', 'acceleration_frequency.csv', 'status.csv',
                  'wire.bin', 'packets.jsonl', 'summary.json')
PI5_VIDEO_DIR = '/home/daikin/daikin-camera/recordings/daikin_cam'

@dataclass(frozen=True)
class Settings:
    runs_dir: Path
    staging_dir: Path
    export_dir: Path
    pi5_host: str = '172.20.10.6'
    pi5_user: str = 'daikin'
    pi5_key: Path = Path.home()/'.ssh/id_ed25519_daikin_pi5'
    remote_video_dir: str = PI5_VIDEO_DIR

    @classmethod
    def defaults(cls):
        return cls(Path.home()/'daikin-data-logger/DAIKIN_MPU_DHT_WiFi_TCP_v01/logs/real_sensor_tcp_runs',
                   Path.home()/'daikin-v04_2', Path.home()/'daikin-v04_4_1/exports')

@dataclass(frozen=True)
class VideoClip:
    filename: str
    source_path: str
    start_utc: datetime
    duration_s: float
    size_bytes: int

    @property
    def end_utc(self):
        return self.start_utc + timedelta(seconds=self.duration_s)


def archive_for(settings: Settings, run_id: str) -> Path:
    if not RUN_ID_RE.fullmatch(run_id):
        raise ValueError('Invalid session identifier')
    return settings.export_dir/f'DAIKIN_unified_v0441_{run_id}.zip'


def remote_command(settings: Settings, *argv: str) -> str:
    """Use a fixed, noninteractive SSH endpoint; only validated MP4 basenames."""
    cmd=['ssh','-i',str(settings.pi5_key),'-o','BatchMode=yes','-o','ConnectTimeout=8',
         '-o','ServerAliveInterval=5',f'{settings.pi5_user}@{settings.pi5_host}',shlex.join(argv)]
    return subprocess.run(cmd,capture_output=True,text=True,check=True,timeout=35).stdout.strip()


def timezone_from_offset(offset: str):
    match = re.fullmatch(r'([+-])(\d{2})(\d{2})', offset.strip())
    if not match:
        raise ValueError(f'Pi5 UTC offset unavailable: {offset!r}')
    delta = timedelta(hours=int(match.group(2)), minutes=int(match.group(3)))
    return timezone(delta if match.group(1)=='+' else -delta)


def parse_clip_name(name: str, pi5_tz) -> datetime | None:
    match=VIDEO_RE.fullmatch(name)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1),'%Y-%m-%d_%H-%M-%S-%f').replace(tzinfo=pi5_tz).astimezone(timezone.utc)
    except ValueError:
        return None


def overlap_seconds(a: datetime, b: datetime, c: datetime, d: datetime) -> float:
    return max(0., (min(b,d)-max(a,c)).total_seconds())


def select_overlapping_clips(clips: list[VideoClip], start: datetime, end: datetime,
                             min_coverage: float = 0.90) -> tuple[list[VideoClip],float]:
    selected=sorted([v for v in clips if overlap_seconds(start,end,v.start_utc,v.end_utc)>2.],
                    key=lambda v:v.start_utc)
    # Union of overlapping intervals, without double-counting overlap from adjacent files.
    spans=[]
    for v in selected:
        left=max(start,v.start_utc); right=min(end,v.end_utc)
        if not spans or left>spans[-1][1]:spans.append([left,right])
        else:spans[-1][1]=max(spans[-1][1],right)
    covered=sum((r-l).total_seconds() for l,r in spans)
    interval=(end-start).total_seconds()
    ratio=covered/interval if interval>0 else 0.
    if ratio<min_coverage:
        raise RuntimeError(f'Camera coverage is only {ratio:.1%}; do not create an incomplete archive')
    return selected,ratio


def list_pi5_clips(settings: Settings, start: datetime, end: datetime) -> tuple[list[VideoClip],str]:
    """Filename dates use Pi5 local wall time; validate candidate duration with ffprobe."""
    offset=remote_command(settings,'date','+%z')
    tz=timezone_from_offset(offset)
    output=remote_command(settings,'find',settings.remote_video_dir,'-maxdepth','1',
                          '-type','f','-name','*.mp4','-printf','%f\\n')
    clips=[]
    for name in output.splitlines():
        timestamp=parse_clip_name(name,tz)
        # Current MediaMTX splits footage into ~5-minute MP4 files; allow a
        # 30-minute lookback for longer segment settings, then validate overlap.
        if timestamp is None or not (start-timedelta(minutes=30)<=timestamp<=end+timedelta(seconds=10)):
            continue
        path=f'{settings.remote_video_dir}/{name}'
        try:
            metadata=json.loads(remote_command(settings,'ffprobe','-v','error',
                          '-show_entries','format=duration,size','-of','json',path))['format']
            duration=float(metadata['duration']); size=int(metadata['size'])
        except (ValueError,KeyError,subprocess.CalledProcessError,subprocess.TimeoutExpired):
            continue  # In-progress or unusable MP4; watcher retries later.
        if duration<=0 or size<=0:continue
        clips.append(VideoClip(name,path,timestamp,duration,size))
    return clips,offset


def session_time_details(run:Path) -> tuple[datetime,datetime,int,int]:
    """Derive a defensible UTC window; tolerate isolated malformed CSV rows.

    The old code rejected the *entire* run if a single recv_utc value was
    malformed. We retain all original raw rows, record the invalid timestamp
    count, but require >=95% plausibly timestamped samples for export.
    """
    try:
        df=pd.read_csv(run/'acceleration.csv',usecols=['recv_utc'],dtype=str,
                       on_bad_lines='skip')
    except (OSError,ValueError) as exc:
        raise ValueError(f'Cannot read recv_utc from acceleration.csv: {exc}') from exc
    if df.empty:
        raise ValueError('Acceleration file has no rows; wait for recorder finalization')
    strings=df['recv_utc'].fillna('').astype(str).str.strip()
    # Pandas mixed-format parsing handles both Z and +00:00 with fractional
    # seconds. Older versions may not support format='mixed'.
    try:
        parsed=pd.to_datetime(strings,utc=True,errors='coerce',format='mixed')
    except (TypeError,ValueError):
        parsed=pd.to_datetime(strings,utc=True,errors='coerce')
    if parsed.isna().all():
        # As a last resort allow normal ISO-8601 with explicit timezone only.
        # Do not silently reinterpret timezone-naive timestamps as Pi local time.
        def strict_iso(value):
            try:
                if not value or not (value.endswith('Z') or '+' in value[10:] or '-' in value[10:]):
                    return pd.NaT
                return datetime.fromisoformat(value.replace('Z','+00:00')).astimezone(timezone.utc)
            except (ValueError,TypeError):
                return pd.NaT
        parsed=pd.to_datetime(strings.map(strict_iso),utc=True,errors='coerce')
    # Session IDs are UTC timestamps assigned by the original Pi4 recorder.
    # Use a 10-minute tolerance before the filename start and a 24-hour upper
    # limit to prevent a single corrupt row producing an absurd video window.
    match=RUN_ID_RE.fullmatch(run.name)
    if match:
        expected=datetime.strptime(run.name[9:],'%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc)
        plausible=parsed.between(expected-timedelta(minutes=10),expected+timedelta(hours=24))
        parsed=parsed.where(plausible)
    good=parsed.dropna()
    bad=len(parsed)-len(good)
    if len(good)<2 or len(good)/len(parsed)<0.95:
        examples=', '.join(repr(v) for v in strings.head(3).tolist())
        raise ValueError(f'Insufficient valid acceleration reception timestamps: '
                         f'{len(good)}/{len(parsed)} valid; examples: {examples}')
    start=good.min().to_pydatetime();end=good.max().to_pydatetime()
    if (end-start).total_seconds()<1:
        raise ValueError('Acceleration reception window shorter than one second')
    try:
        summary=json.loads((run/'summary.json').read_text())
        elapsed=float(summary.get('active_duration_s',0) or 0)
        if 1<elapsed<86400 and (end-start).total_seconds()>elapsed+120:
            raise ValueError('Reception window inconsistent with recorder active_duration_s')
    except (OSError,json.JSONDecodeError,TypeError):
        pass
    return start,end,len(df),bad


def session_times(run:Path):
    """Compatibility wrapper for older tooling."""
    start,end,count,_=session_time_details(run)
    return start,end,count


def sha256_file(path:Path):
    digest=hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda:handle.read(1024*1024),b''):
            digest.update(chunk)
    return digest.hexdigest()


def fetch_pi5_video(settings: Settings, clip:VideoClip, dest:Path):
    ssh_opts=['-i',str(settings.pi5_key),'-o','BatchMode=yes','-o','ConnectTimeout=8']
    command=['scp','-q',*ssh_opts,f'{settings.pi5_user}@{settings.pi5_host}:{clip.source_path}',str(dest)]
    subprocess.run(command,check=True,timeout=300)
    if dest.stat().st_size!=clip.size_bytes:
        raise RuntimeError(f'Video size mismatch: {clip.filename}')


def ensure_bme(settings:Settings,run:Path) -> Path:
    target=settings.staging_dir/'logs/node_a/decoded'/run.name/'bme280.csv'
    if not target.is_file():
        from decode_esp32_a_wire import decode_file
        decode_file(run/'wire.bin',target.parent,include_accel=False)
    if not target.is_file() or target.stat().st_size==0:
        raise RuntimeError('Decoded BME280 file is missing or empty')
    return target


def filter_sensor(path:Path,start:datetime,end:datetime,name:str):
    if not path.is_file():raise FileNotFoundError(path)
    data=pd.read_csv(path)
    if 'received_utc' not in data.columns:
        raise ValueError(f'{name} is missing received_utc')
    stamps=pd.to_datetime(data['received_utc'],utc=True,errors='coerce',format='mixed')
    chosen=data.loc[stamps.between(start,end,inclusive='both')].copy()
    if chosen.empty:
        raise RuntimeError(f'No {name} packets during this session')
    return chosen


def sequence_metrics(df:pd.DataFrame):
    if df.empty or 'seq' not in df.columns:return {'samples':0,'missing_seq':None}
    seq=pd.to_numeric(df['seq'],errors='coerce').dropna()
    diff=seq.diff().dropna()
    result={'samples':len(seq),
            'missing_seq':int((diff[diff>1]-1).sum()),
            'duplicate_seq':int((diff==0).sum()),
            'resets_or_reordering':int((diff<0).sum())}
    if 'uptime_ms' in df and len(df)>1:
        uptime=pd.to_numeric(df['uptime_ms'],errors='coerce')
        d=uptime.diff().dropna()
        d=d[(d>0)&(d<60000)]
        result.update({'median_interval_ms':float(d.median()) if len(d) else None,
                       'mean_interval_ms':float(d.mean()) if len(d) else None})
    return result


def export_session(settings:Settings, run_id:str, *,
                   clips_override:list[VideoClip]|None=None,
                   video_fetcher:Callable|None=None,
                   min_coverage:float=0.90) -> Path:
    """Never overwrite a prior archive. Atomic write, validate ZIP, then publish."""
    path=archive_for(settings,run_id)
    if path.is_file():return path
    run=settings.runs_dir/run_id
    if not run.is_dir() or not (run/'summary.json').is_file():
        raise RuntimeError('Recording must finish before export (summary.json missing)')
    for name in ORIGINAL_FILES:
        if not (run/name).is_file():raise FileNotFoundError(run/name)
    start,end,acc_count,invalid_time_count=session_time_details(run)
    bme=ensure_bme(settings,run)
    bme_count=len(pd.read_csv(bme))
    if bme_count==0:raise RuntimeError('BME280 data is empty')
    gps=filter_sensor(settings.staging_dir/'logs/node_a/gps.csv',start,end,'GPS')
    pitot=filter_sensor(settings.staging_dir/'logs/node_b/pitot.csv',start,end,'Pitot')
    if clips_override is None:
        clips,pi5_offset=list_pi5_clips(settings,start,end)
    else:
        clips,pi5_offset=clips_override,'provided_test_override'
    clips,coverage=select_overlapping_clips(clips,start,end,min_coverage)
    summary=json.loads((run/'summary.json').read_text())
    settings.export_dir.mkdir(parents=True,exist_ok=True)
    fetch=video_fetcher or fetch_pi5_video
    with tempfile.TemporaryDirectory(prefix='daikin_v0441_',dir=settings.export_dir) as folder:
        temp=Path(folder)
        mp4_records=[]
        for index,clip in enumerate(clips,1):
            name='camera.mp4' if len(clips)==1 else f'camera_{index:03d}.mp4'
            dest=temp/name
            fetch(settings,clip,dest)
            if dest.stat().st_size!=clip.size_bytes:
                raise RuntimeError(f'Copied MP4 size mismatch for {clip.filename}')
            mp4_records.append((dest,name,{
                'source_host':settings.pi5_host,'source_path':clip.source_path,
                'start_utc_estimated_from_filename':clip.start_utc.isoformat(),
                'end_utc_estimated_from_filename_and_duration':clip.end_utc.isoformat(),
                'duration_s':clip.duration_s,'size_bytes':clip.size_bytes,
                'sha256':sha256_file(dest),
                'offset_of_sensor_start_within_video_s':round((start-clip.start_utc).total_seconds(),3)}))
        manifest={
          'schema':'DAIKIN_unified_session_v0.4.4.1','created_utc':datetime.now(timezone.utc).isoformat(),
          'session_id':run_id,'sensor_window_start_utc':start.isoformat(),
          'sensor_window_end_utc':end.isoformat(),'sensor_window_seconds':round((end-start).total_seconds(),6),
          'counts':{'acceleration':acc_count,'acceleration_invalid_reception_timestamps':invalid_time_count,'bme280':bme_count,'gps_packets':len(gps),
                    'gps_valid_fixes':int(gps['fix_valid'].astype(str).str.lower().eq('true').sum())
                        if 'fix_valid' in gps else None,'pitot':len(pitot)},
          'pitot_integrity':sequence_metrics(pitot),
          'legacy_summary_status':summary.get('status'),
          'legacy_parser_note':'v0.3 does not recognize ESP32 A BME280 ID 0x1B0; original CHECK retained.',
          'camera':{'clips':[record for _,_,record in mp4_records],
                    'coverage_fraction_estimated':round(coverage,5),
                    'pi5_local_utc_offset_at_export':pi5_offset},
          'synchronization_note':'GPS and Pitot selected by Pi4 received_utc. Pi5 MP4 filename is an '
             'estimated camera clock start and MP4 duration is ffprobe-derived. Camera/Pi4 clocks '
             'not measured for offset or drift; NO frame-accurate synchronization is established.',
          'sources_note':'Files in original/ are copied without modification; invalid acceleration reception timestamps are counted (not rewritten); sensor CSVs are filtered by reception time.'
        }
        partial=temp/'archive.zip'
        with zipfile.ZipFile(partial,'w',compression=zipfile.ZIP_DEFLATED,compresslevel=5,allowZip64=True) as z:
            for n in ORIGINAL_FILES:z.write(run/n, f'{run_id}/original/{n}')
            z.write(bme,f'{run_id}/sensors/bme280.csv')
            z.writestr(f'{run_id}/sensors/gps.csv',gps.to_csv(index=False))
            z.writestr(f'{run_id}/sensors/pitot.csv',pitot.to_csv(index=False))
            for file,name,_ in mp4_records:z.write(file,f'{run_id}/video/{name}')
            z.writestr(f'{run_id}/manifest.json',json.dumps(manifest,indent=2)+'\n')
        with zipfile.ZipFile(partial) as z:
            failed=z.testzip()
            if failed:raise RuntimeError(f'ZIP CRC check failed: {failed}')
        if path.exists():return path
        os.replace(partial,path)
    return path


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run',required=True,help='real_tcp_YYYYMMDDTHHMMSSZ')
    args=parser.parse_args()
    path=export_session(Settings.defaults(),args.run)
    print(f'VALIDATED: {path} ({path.stat().st_size:,} bytes)',flush=True)

if __name__=='__main__':main()
