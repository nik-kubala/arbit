"""Low-frequency verify-latest for Inspector. No archive writes or persistent evidence."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import bettracker_backup as backup
from .resource_files import MAX_BACKUP_BYTES, backup_inventory

_RESULT = {20: "ok", 21: "failed"}  # any other exit (including a signal) is inconclusive
_PERIOD = 3600
_MIN_INTERVAL = 300


def _worker():
    """Private stdin; return only an exit code, never the verifier's detailed report."""
    import resource

    os.nice(10)
    os.umask(0o077)
    for kind, cap in ((resource.RLIMIT_CORE, 0), (resource.RLIMIT_CPU, 10),
                      (resource.RLIMIT_FSIZE, MAX_BACKUP_BYTES)):
        resource.setrlimit(kind, (cap, cap))
    if sys.platform.startswith("linux"):
        resource.setrlimit(resource.RLIMIT_AS, (256 << 20, 256 << 20))
    tempfile.tempdir = os.getcwd()  # even on staging failure, never fall back to the archive
    directory, latest, checked_us = json.load(sys.stdin)
    result = backup.verify_latest_backup(directory, now_us=checked_us)
    if result.get("verified_at_us") != checked_us:
        return 1
    if result.get("ok") is False:
        return 21
    return 20 if result.get("ok") is True and result.get("filename") == latest else 1


class BackupMonitor:
    """One writer independent of the 15 s sampler; readers only see a sanitized snapshot."""

    def __init__(self, directory):
        self.directory = Path(directory).absolute() if directory else None
        target = os.environ.get("BETTRACKER_BACKUP_RETENTION", "").strip() or str(backup.DEFAULT_RETENTION)
        self.retention = int(target) if re.fullmatch("[1-9][0-9]{0,4}", target) else None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="inspector-backups", daemon=True)
        self._process = None
        self._identity = None
        self._next = self._earliest = 0
        self._view = (0, {"state": "unavailable" if directory else "unconfigured",
                          "verify_status": "unknown", "checked_at": None})

    def start(self):
        if self.directory:
            self._thread.start()

    def stop(self):
        self._stop.set()
        child = self._process
        if child:
            child.kill()
        if self._thread.is_alive():
            self._thread.join(timeout=3)

    def _run(self):
        while not self._stop.is_set():
            self.refresh(time.time())
            self._stop.wait(60)

    def _verify(self, latest, now):
        tmp = Path(os.environ.get("TMPDIR") or "/tmp").resolve()
        if tmp.is_relative_to(self.directory):
            return "unknown"
        # Pin the imported code to this release. No inherited site credentials,
        # command-line archive paths, shell, verifier stdout or stderr.
        cmd = [sys.executable, "-I", "-B", "-c",
               "import sys; sys.path.insert(0,sys.argv[1]); "
               "from surebet.inspector.redesign.resource_backup import _worker; sys.exit(_worker())",
               str(Path(__file__).resolve().parents[3])]
        request = json.dumps([str(self.directory), latest, int(now * 1e6)]).encode()
        with tempfile.TemporaryDirectory(dir=tmp) as scratch:
            with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  cwd=scratch, env={"TMPDIR": scratch}) as child:
                self._process = child
                try:
                    if self._stop.is_set():
                        child.kill()
                        return "unknown"
                    child.communicate(request, timeout=20)
                    return _RESULT.get(child.returncode, "unknown")
                except subprocess.TimeoutExpired:
                    child.kill()
                    return "unknown"
                finally:
                    self._process = None

    def refresh(self, now):
        summary, identity = backup_inventory(self.directory, now, self.retention)
        changed = identity != self._identity
        if changed or not identity:
            self._identity = identity
            self._next = 0
            status, checked = "unknown", None
        else:
            previous = self._view[1]
            status, checked = previous["verify_status"], previous["checked_at"]
        self._view = now, dict(summary, verify_status=status, checked_at=checked)
        if not identity or now < max(self._next, self._earliest):
            return
        self._earliest = now + _MIN_INTERVAL
        try:
            status = self._verify(identity[0], now)
        except (OSError, ValueError, subprocess.SubprocessError):
            status = "unknown"
        summary, after = backup_inventory(self.directory, now, self.retention)
        if identity != after:
            status = "unknown"
        self._identity = after
        self._next = now + (_PERIOD if status != "unknown" else _MIN_INTERVAL)
        self._view = now, dict(summary, verify_status=status, checked_at=now if status != "unknown" else None)

    def snapshot(self, now):
        scanned, view = self._view
        checked = view["checked_at"]
        if scanned and not 0 <= now - scanned <= 90:
            return dict(view, state="unavailable", verify_status="stale" if checked else "unknown")
        if checked and not 0 <= now - checked <= _PERIOD + 90:
            return dict(view, verify_status="stale")
        return view
