"""Diagnostika prenosu; ukladá len počty a verejný kontext, nikdy prihlasovacie údaje."""
from __future__ import annotations

import json
import math
import re
import secrets
import threading
import time
from pathlib import Path

_LOCK = threading.RLock()


def _read(path):
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
    tmp.replace(path)


def _number(value, maximum=10**12):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return max(0, min(value, maximum))
    return 0


def _past(value, now):
    value = _number(value)
    return value if value <= now+5 else 0


def _text(value, limit=160):
    return ''.join(c for c in value if c.isprintable())[:limit] if isinstance(value, str) else ''


def _dir():
    from .providers.extension import ROOT
    return ROOT / 'diagnostics'


def heartbeat(body, now=None):
    now = time.time() if now is None else now
    if not isinstance(body, dict):
        return False
    raw = body.get('runner') if isinstance(body.get('runner'), dict) else {}
    target = raw.get('target') if isinstance(raw.get('target'), dict) else {}
    error = body.get('upload_error')
    safe_error = error if error in ('network', 'storage', 'configuration') or isinstance(error, str) and re.fullmatch(r'HTTP [1-5][0-9]{2}', error) else ''
    state = dict(received_at=now, version=_text(body.get('version'), 30), collect=body.get('collect') is True,
                 queue=int(_number(body.get('queue'), 600)), upload_last=_past(body.get('upload_last'), now),
                 upload_errors=int(_number(body.get('upload_errors'), 10**9)), upload_error=safe_error,
                 runner=dict(active=raw.get('active') is True, reason=_text(raw.get('reason')),
                             phase=raw.get('phase') if raw.get('phase') in ('main', 'asian') else '',
                             done=int(_number(raw.get('done'), 10**9)), skipped=int(_number(raw.get('skipped'), 10**9)),
                             total=int(_number(raw.get('total'), 500)), tab_open=raw.get('tab_open') is True,
                             last_page_at=_past(raw.get('last_page_at'), now),
                             target={k: _text(target.get(k)) for k in ('event_id', 'home', 'away')}))
    with _LOCK:
        # 10. 11. 2026: samostatný Bet365 automat (tools/bet365-cdp) hlási stav zvlášť, aby si ho s rozšírením neprepisovali.
        _write(_dir() / ('cdp.json' if body.get('source') == 'cdp' else 'extension.json'), state)
        p = _read(_dir() / 'probe.json')
        if p and body.get('probe_id') == p.get('id') and p['requested_at'] <= now <= p['deadline']:
            p['acknowledged_at'] = now
            _write(_dir() / 'probe.json', p)
    return True


def cdp_active(now=None, max_age=30):
    """Beží samostatný Bet365 automat (tools/bet365-cdp)? Vtedy automat v rozšírení stojí, aby stránky nečítali dvaja."""
    now = time.time() if now is None else now
    hb = _read(_dir() / 'cdp.json')
    return bool(hb.get('runner', {}).get('active')) and now - _number(hb.get('received_at')) <= max_age


def request_probe(now=None):
    now = time.time() if now is None else now
    with _LOCK:
        p = dict(id=secrets.token_hex(12), requested_at=now, deadline=now+30)
        _write(_dir() / 'probe.json', p)
    return dict(status='pending', requested_at=now, deadline=now+30)


def pending_probe(now=None):
    now = time.time() if now is None else now
    with _LOCK:
        p = _read(_dir() / 'probe.json')
    return {k: p[k] for k in ('id', 'deadline')} if p and p.get('deadline', 0) >= now and not p.get('acknowledged_at') else None


def report(now=None, state_path=Path('state.json')):
    from .providers import extension as ext
    now = time.time() if now is None else now
    with _LOCK:
        hb = _read(_dir() / 'extension.json')
        cdp = _read(_dir() / 'cdp.json')
        p = _read(_dir() / 'probe.json')
    age = max(0, now-hb.get('received_at', 0)) if hb else None
    if p:
        p = {k: p[k] for k in ('requested_at', 'deadline', 'acknowledged_at') if k in p} | {
            'status': 'passed' if p.get('acknowledged_at') else 'pending' if now <= p['deadline'] else 'expired'}
    sources = []
    blocked = _read(ext.ROOT / 'blocked.json')
    collectors = _read(ext.ROOT / 'collector_state.json')
    for book in ext.BOOKS:
        stats = []
        for path in (ext.ROOT / book).glob('*.json'):
            try: stats.append(path.stat())
            except OSError: pass
        block = blocked.get(book) if isinstance(blocked.get(book), dict) else {}
        info = dict(files=len(stats), last=max((x.st_mtime for x in stats), default=0),
                    blocked=block if now-_number(block.get('at')) < 1800 else None)
        last = info.get('last') or 0
        sample = {}
        if book == 'bet365':
            try:
                files = sorted((ext.ROOT / book).glob('*.json'), key=lambda f: f.stat().st_mtime, reverse=True)
                latest = _read(files[0]) if files else {}
                data = latest.get('data') or {}
                if isinstance(data, dict):
                    sample = {k: _text(data.get(k)) for k in ('event_id', 'home', 'away')}
                    sample['markets'] = len(data.get('markets', [])) if isinstance(data.get('markets'), list) else 0
                    sample['captured_at'] = _number(latest.get('ts'))
                    last = _number(latest.get('received_at')) or last
            except OSError:
                pass
        sources.append(dict(book=book, name=ext.BOOKS.get(book, book), files=info.get('files', 0),
                            last_received=last, age=max(0, now-last) if last else None,
                            status='blocked' if info.get('blocked') else 'missing' if not last else 'fresh' if now-last <= 120 else 'stale',
                            sample=sample,
                            collector=[r for r in (collectors.get(book) or []) if isinstance(r, dict)
                                       and now - _number(r.get('at')) < 90] if isinstance(collectors, dict) else []))
    state = _read(state_path)
    b365plan = (_read(ext.ROOT / 'wanted.json').get('bet365') or {})
    b365plan = dict(total=b365plan.get('total'), diag=b365plan.get('diag')) if isinstance(b365plan, dict) else {}
    return dict(now=now, extension=hb, heartbeat_age=age, connected=age is not None and age <= 30,
                cdp=cdp, cdp_connected=bool(cdp) and now - cdp.get('received_at', 0) <= 30,
                probe=p, sources=sources, scanner_updated=state.get('updated'),
                bet365=state.get('bet365_chrome', {}), bet365_plan=b365plan)
