"""Plán bežných PREMATCH stránok; žiadne volania Bet365 ani PulseScore."""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from .bet365_chrome import route_id, stamp

STOP = {'fc', 'fk', 'sk', 'cf', 'cfc', 'ac', 'afc', 'bc', 'as', 'mfk', 'msk', 'ofk', 'tj', 'sc',
        'sv', 'ssc', 'us', 'ud', 'cd', 'sd', 'ca', 'rc', 'rcd', 'calcio', 'club', 'team', 'de', 'la'}
MONTHS = ('jan', 'feb', 'mar', 'apr', 'máj', 'jún', 'júl', 'aug', 'sep', 'okt', 'nov', 'dec')


def name_key(name):
    plain = unicodedata.normalize('NFKD', name).encode('ascii', 'ignore').decode().lower()
    return ' '.join(sorted(t for t in re.sub('[^a-z0-9 ]', ' ', plain).split() if t not in STOP))


def plan(events, now, enabled, hours=168, closeness=None):
    targets = {}
    if enabled:
        for ev in events:
            if ev.live or ev.sport != 'soccer' or not now < ev.start.timestamp() <= now + min(hours or 168, 168)*3600:
                continue
            stale, ids, rivals = [], set(), False
            for key, outcomes in ev.markets.items():
                if not (key == 'h2h' or re.fullmatch(r'(?:totals_\d+\.5|ah_[+-]\d+\.5)', key)):
                    continue
                qs = [q for rows in outcomes.values() for q in rows]
                rivals |= any(q.bookmaker != 'Bet365' for q in qs)
                b365 = [q for q in qs if q.bookmaker == 'Bet365' and q.origin != 'chrome']
                ids.update(route_id(q.link) for q in b365 if route_id(q.link))
                if b365 and any(not stamp(q.updated, now) or now - stamp(q.updated, now) > 120 for q in b365):
                    stale.append(key)
            if len(ids) != 1 or not stale:
                continue
            event_id = ids.pop()
            local = ev.start.astimezone(ZoneInfo('Europe/Bratislava'))
            near = closeness(ev) if closeness else -100
            target = dict(event_id=event_id, home=ev.home, away=ev.away,
                          home_key=name_key(ev.home), away_key=name_key(ev.away),
                          date_label=f'{local.day} {MONTHS[local.month-1]} {local:%H:%M}',
                          start=ev.start.timestamp(), markets=sorted(stale),
                          priority=0 if near >= -3 else 1 if rivals else 2)
            targets[event_id] = target
    ordered = sorted(targets.values(), key=lambda t: (t['priority'], t['start'], t['event_id']))
    return dict(enabled=bool(enabled), version=2, targets=ordered[:500], total=len(ordered),
                horizon_hours=min(hours or 168, 168))
