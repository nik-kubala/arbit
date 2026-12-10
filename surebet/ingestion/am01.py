"""Jednorazové párovanie prirodzeného prenosu Gateway → Scanner. Bez aktivácie je nečinné."""
import hashlib
import json
import logging
import os
import threading
import time

_log = logging.getLogger('surebet.ingestion.am01')
_lock = threading.Lock()
_remaining = 256
try:
    _until = int(os.environ.get('SUREBET_AM01_UNTIL', '0'))
except ValueError:
    _until = 0
_duration = _until - time.time()
_deadline = time.monotonic() + _duration if 0 < _duration <= 1800 else 0


def active(bookmaker, source):
    return _deadline and bookmaker == 'Synottip' and source == 'prematch' and _remaining and time.monotonic() < _deadline


def state(value):
    return value if value in ('ok', 'unusable', 'gap', 'duplicate_producer', 'source_mismatch', 'clock_skew') else 'other'


def emit(phase, epoch, seq, at, **fields):
    global _remaining
    with _lock:
        if _remaining <= 0 or time.monotonic() >= _deadline or time.time() >= _until:
            return
        _remaining -= 1
    epoch_tag = hashlib.sha256(epoch.encode('utf-8', 'surrogatepass')).hexdigest()[:16] if epoch else None
    row = dict(phase=phase, epoch=epoch_tag, seq=seq, at=at, **fields)
    _log.info('EH_AM01_V1 %s', json.dumps(row, separators=(',', ':')))
