"""DAIKIN v0.4.4.1: bounded incremental readers of *existing* files (read-only).

Never controls acquisition, re-parses historical CSVs each interval, or writes into
v0.3 recordings. A separate daemon thread polls file append offsets.
"""
from __future__ import annotations

import csv
import io
import os
import threading
import time
from collections import deque
from pathlib import Path
from typing import Optional

from decode_esp32_a_wire import decode_frame

DEFAULT_RUNS = Path.home()/"daikin-data-logger/DAIKIN_MPU_DHT_WiFi_TCP_v01/logs/real_sensor_tcp_runs"
DEFAULT_GPS = Path.home()/"daikin-v04_2/logs/node_a/gps.csv"
DEFAULT_PITOT = Path.home()/"daikin-v04_2/logs/node_b/pitot.csv"


class CsvTail:
    """Cursor-based append reader with bounded in-memory rows and partial-line handling."""
    def __init__(self, limit=6000, initial_bytes=400_000):
        self.rows = deque(maxlen=limit)
        self.initial_bytes = initial_bytes
        self.path = None
        self.inode = None
        self.offset = 0
        self.pending = b''
        self.header = []
        self.serial = 0

    def poll(self, path):
        path = Path(path)
        try:
            st = path.stat()
        except OSError:
            return 0
        identity = (str(path), st.st_ino)
        new_file = identity != (self.path, self.inode) or st.st_size < self.offset
        if new_file:
            self.path, self.inode = identity
            self.rows.clear()
            self.pending = b''
            self.offset = 0
            self.header = []
            self.serial = 0
            with path.open('rb') as f:
                line = f.readline()
            self.offset = len(line)
            self.header = next(csv.reader([line.decode('utf-8-sig', 'replace').strip()]), [])
            if st.st_size > self.initial_bytes:
                self.offset = max(len(line), st.st_size - self.initial_bytes)
                # The first line in the tail may be incomplete. Skip it.
                with path.open('rb') as f:
                    f.seek(self.offset)
                    f.readline()
                    self.offset = f.tell()
        if not self.header or st.st_size <= self.offset:
            return 0
        with path.open('rb') as f:
            f.seek(self.offset)
            chunk = f.read()
            self.offset = f.tell()
        if not chunk:
            return 0
        parts = (self.pending + chunk).split(b'\n')
        self.pending = parts.pop()
        added = 0
        for raw in parts:
            if not raw.strip():
                continue
            try:
                cells = next(csv.reader([raw.decode('utf-8', 'replace').rstrip('\r')]))
            except (csv.Error, UnicodeError):
                continue
            if len(cells) != len(self.header):
                continue
            self.serial += 1
            self.rows.append((self.serial, dict(zip(self.header, cells))))
            added += 1
        return added

    def recent(self, n=None):
        out = list(self.rows)
        return [] if n == 0 else (out[-n:] if n is not None else out)

    def since(self, cursor, n=400):
        if cursor is None:
            return self.recent(min(n,len(self.rows)))
        return [(i,r) for i,r in self.rows if i > cursor][-n:]


class WireEnvTail:
    """Incremental COBS/CRC parser for only BME280 frames from active wire.bin."""
    def __init__(self, limit=1000, initial_bytes=512_000):
        self.rows = deque(maxlen=limit)
        self.initial_bytes = initial_bytes
        self.path = None
        self.inode = None
        self.offset = 0
        self.pending = bytearray()

    def poll(self, path):
        path = Path(path)
        try:
            st = path.stat()
        except OSError:
            return 0
        identity = (str(path),st.st_ino)
        if identity != (self.path,self.inode) or st.st_size < self.offset:
            self.path,self.inode = identity
            self.rows.clear()
            self.pending.clear()
            self.offset = max(0,st.st_size-self.initial_bytes)
        if st.st_size <= self.offset:
            return 0
        with path.open('rb') as f:
            f.seek(self.offset)
            raw=f.read()
            self.offset=f.tell()
        count=0
        for b in raw:
            if b:
                if len(self.pending)<512:
                    self.pending.append(b)
                else:
                    self.pending.clear()
            elif self.pending:
                try:
                    result=decode_frame(bytes(self.pending))
                except (ValueError,IndexError):
                    result=None
                self.pending.clear()
                if result is not None and result[0]=='env':
                    row=result[1]
                    if row.get('valid'):
                        self.rows.append(row)
                        count+=1
        return count

    def recent(self):
        return list(self.rows)


def _latest_run(base):
    root=Path(base)
    if not root.is_dir(): return None
    matches=(p for p in root.iterdir() if p.is_dir() and (p/'acceleration.csv').exists())
    return max(matches,key=lambda p:p.stat().st_mtime,default=None)


class LiveCache:
    """Shared bounded telemetry cache; every snapshot is a small copy."""
    def __init__(self,runs_dir=DEFAULT_RUNS,gps_csv=DEFAULT_GPS,pitot_csv=DEFAULT_PITOT):
        self.runs_dir=Path(runs_dir)
        self.gps_csv=Path(gps_csv)
        self.pitot_csv=Path(pitot_csv)
        self.accel=CsvTail(limit=8000,initial_bytes=900_000)
        self.gps=CsvTail(limit=2400,initial_bytes=380_000)
        self.pitot=CsvTail(limit=4000,initial_bytes=380_000)
        self.env=WireEnvTail(limit=1200,initial_bytes=512_000)
        self.lock=threading.RLock()
        self.run:Optional[Path]=None
        self._thread=None
        self.errors=deque(maxlen=15)
        self._next_run_scan=0.0

    def poll(self):
        with self.lock:
            now=time.monotonic()
            if now>=self._next_run_scan:
                self.run=_latest_run(self.runs_dir)
                self._next_run_scan=now+3.0
            if self.run:
                self.accel.poll(self.run/'acceleration.csv')
                self.env.poll(self.run/'wire.bin')
            self.gps.poll(self.gps_csv)
            self.pitot.poll(self.pitot_csv)

    def _loop(self):
        while True:
            try:self.poll()
            except Exception as exc:
                with self.lock:
                    self.errors.append(f'{type(exc).__name__}: {exc}')
            time.sleep(0.5)

    def start(self):
        if self._thread and self._thread.is_alive():return
        self._thread=threading.Thread(target=self._loop,daemon=True,name='daikin_live_file_tailer')
        self._thread.start()

    def snapshot(self,accel=2500,gps=1200,pitot=300,env=True):
        with self.lock:
            return {
              'run':self.run.name if self.run else '',
              'run_path':str(self.run) if self.run else '',
              'accel':self.accel.recent(accel),
              'gps':self.gps.recent(gps),
              'pitot':self.pitot.recent(pitot),
              'env':self.env.recent() if env else [],
              'errors':list(self.errors),
            }

    def new_acceleration(self,cursor,run,n=250):
        with self.lock:
            name=self.run.name if self.run else ''
            # On a run switch, send the latest window and reset the cursor token.
            if not name:return name,[]
            return name,self.accel.since(cursor if run==name else None,n=n)
