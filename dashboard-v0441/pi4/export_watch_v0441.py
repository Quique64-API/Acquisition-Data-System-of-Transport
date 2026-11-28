"""A small read-only recording watcher with a single background ZIP exporter."""
import logging
import threading
import time
from pathlib import Path

from session_export_v0441 import Settings,archive_for,export_session

LOG=logging.getLogger(__name__)

class ExportWatch:
    def __init__(self,settings=None):
        self.settings=settings or Settings.defaults()
        self._lock=threading.Lock()
        self._state={'run':'','phase':'Initializing','details':''}
        self._attempts={}
        self._thread=None

    def snapshot(self):
        with self._lock:
            return dict(self._state)

    def set_state(self,run,phase,details=''):
        with self._lock:
            self._state={'run':run,'phase':phase,'details':str(details)[:250]}

    def run_once(self):
        root=self.settings.runs_dir
        if not root.is_dir():
            self.set_state('', 'No runs directory',str(root))
            return
        # Only latest run: older validated archives are never overwritten.
        runs=[p for p in root.iterdir() if p.is_dir() and (p/'acceleration.csv').is_file()]
        if not runs:
            self.set_state('','No recordings')
            return
        run=max(runs,key=lambda p:p.stat().st_mtime)
        name=run.name
        if not (run/'summary.json').is_file():
            self.set_state(name,'Recording active','Awaiting summary.json')
            return
        try:
            zip_path=archive_for(self.settings,name)
        except ValueError as exc:
            self.set_state(name,'Invalid session',str(exc));return
        if zip_path.is_file():
            self.set_state(name,'Ready',zip_path.name)
            return
        if time.monotonic()<self._attempts.get(name,0):
            return
        self.set_state(name,'Packaging','Acquiring video over SSH; dashboard remains responsive')
        try:
            output=export_session(self.settings,name)
            self.set_state(name,'Ready',output.name)
            LOG.info('Unified export ready: %s',output)
        except Exception as exc:
            # Camera files may still be finalizing: avoid high-rate SSH retry loops.
            self._attempts[name]=time.monotonic()+45
            self.set_state(name,'Retrying',f'{type(exc).__name__}: {exc}')
            LOG.exception('Unified export attempt failed for %s',name)

    def serve(self):
        while True:
            try:self.run_once()
            except Exception:LOG.exception('Export watcher unexpected failure')
            time.sleep(8)

    def start(self):
        if self._thread and self._thread.is_alive():return
        self._thread=threading.Thread(target=self.serve,name='daikin_export_watch',daemon=True)
        self._thread.start()
