"""Plán bežných PREMATCH stránok; žiadne volania Bet365 ani PulseScore."""
from __future__ import annotations

import json
import os
import re
import time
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


KNOWN_PATH = 'ingest/bet365_known.json'
KNOWN_KEEP_SEC = 8 * 86400
_KNOWN = {'data': None, 'saved': 0.0, 'dirty': False}


def load_known(path=KNOWN_PATH):
    """ID zápasov Bet365, ktoré sme už raz videli (aj z PulseScore); prežijú výpadok PS aj reštart."""
    if _KNOWN['data'] is None:
        try:
            with open(path, encoding='utf-8') as f:
                raw = json.load(f)
            _KNOWN['data'] = {str(k): v for k, v in raw.items() if isinstance(v, dict)}
        except (OSError, ValueError, AttributeError):
            _KNOWN['data'] = {}
    return _KNOWN['data']


def update_known(events, now, path=KNOWN_PATH, every=60):
    """Zapamätá si ID/mená/čas zápasov Bet365 z aktuálnych kurzov. Nič nesťahuje."""
    known = load_known(path)
    for ev in events:
        if ev.live or ev.sport != 'soccer':
            continue
        ids = set()
        for outcomes in ev.markets.values():
            for rows in outcomes.values():
                for q in rows:
                    if q.bookmaker == 'Bet365':
                        i = route_id(q.link)
                        if i:
                            ids.add(i)
        if len(ids) != 1:
            continue
        i = ids.pop()
        row = dict(home=ev.home, away=ev.away, start=ev.start.timestamp(), seen=now)
        old = known.get(i)
        if not old or old.get('home') != row['home'] or old.get('away') != row['away'] \
                or old.get('start') != row['start'] or now - old.get('seen', 0) > 3600:
            known[i] = row
            _KNOWN['dirty'] = True
    for i in [i for i, v in known.items() if v.get('start', 0) < now - 3 * 3600 or now - v.get('seen', 0) > KNOWN_KEEP_SEC]:
        del known[i]
        _KNOWN['dirty'] = True
    if _KNOWN['dirty'] and now - _KNOWN['saved'] >= every:
        try:
            os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
            with open(path + '.tmp', 'w', encoding='utf-8') as f:
                json.dump(known, f)
            os.replace(path + '.tmp', path)
            _KNOWN['saved'] = now
            _KNOWN['dirty'] = False
        except OSError:
            pass
    return known


def list_hints(events, now, closeness=None):
    """Nápoveď pre nezávislý zberač (12. 11. 2026): pri každom zozname Bet365 (liga, turnaj, súťaž) koľko jeho zápasov má aj
    iná stávkovka (`paired`), koľko je blízko surebetu (`hot`) a koľko má len Bet365 (`alone`). Zberač podľa toho volí TEMPO
    čítania zoznamu; čo číta, si hľadá sám. Kľúč = označenie zoznamu (E…, T…, H…, V…, J…)."""
    from .bet365_chrome import LIST_WHERE, list_parts
    out = {}
    for ev in events:
        if getattr(ev, 'live', False) or ev.start.timestamp() <= now:
            continue
        lids, rivals = set(), False
        for outcomes in ev.markets.values():
            for rows in outcomes.values():
                for q in rows:
                    if q.bookmaker != 'Bet365':
                        rivals = True
                    elif getattr(q, 'where', None) == LIST_WHERE and q.link:
                        parts = list_parts(q.link)
                        if parts:
                            lids.add(parts[0])
        if not lids:
            continue
        near = -100
        if rivals and closeness:
            try:
                near = closeness(ev)
            except Exception:  # noqa: BLE001 – nápoveď nesmie zhodiť plán
                near = -100
        for lid in lids:
            h = out.setdefault(lid, {'paired': 0, 'hot': 0, 'alone': 0})
            if not rivals:
                h['alone'] += 1
            else:
                h['paired'] += 1
                h['hot'] += int(near >= -3)
    return dict(sorted(out.items())[:600])


def plan(events, now, enabled, hours=168, closeness=None, known=None, lists=None, list_period=2002, list_sec=180):
    """Plán návštev. `known`: ID zápasov z minulosti – použijú sa, keď PS Bet365 práve nedodáva (429, výpadok)."""
    targets = {}
    diag = dict(events=0, with_bet365=0, no_id=0, many_ids=0, fresh=0, stale=0, known=len(known or {}), from_known=0)
    ps_ids, chrome_fresh = set(), set()
    index = {}
    if enabled:
        for ev in events:
            if ev.live or ev.sport != 'soccer' or not now < ev.start.timestamp() <= now + min(hours or 168, 168)*3600:
                continue
            diag['events'] += 1
            index.setdefault((name_key(ev.home), name_key(ev.away)), []).append(ev)
            stale, ids, rivals, any_b365 = [], set(), False, False
            for key, outcomes in ev.markets.items():
                if not (key == 'h2h' or re.fullmatch(r'(?:totals_\d+\.5|ah_[+-]\d+\.5)', key)):
                    continue
                qs = [q for rows in outcomes.values() for q in rows]
                rivals |= any(q.bookmaker != 'Bet365' for q in qs)
                b365 = [q for q in qs if q.bookmaker == 'Bet365' and q.origin != 'chrome']
                any_b365 |= bool(b365)
                for q in qs:
                    if q.bookmaker == 'Bet365' and q.origin == 'chrome' and route_id(q.link) \
                            and stamp(q.updated, now) and now - stamp(q.updated, now) <= 120:
                        chrome_fresh.add(route_id(q.link))
                ids.update(route_id(q.link) for q in b365 if route_id(q.link))
                if b365 and any(not stamp(q.updated, now) or now - stamp(q.updated, now) > 120 for q in b365):
                    stale.append(key)
            ps_ids |= ids
            diag['with_bet365'] += bool(any_b365)
            if len(ids) > 1:
                diag['many_ids'] += 1
            if any_b365 and not ids:
                diag['no_id'] += 1
            if len(ids) != 1:
                continue
            if not stale:
                diag['fresh'] += 1
                continue
            diag['stale'] += 1
            event_id = ids.pop()
            local = ev.start.astimezone(ZoneInfo('Europe/Bratislava'))
            near = closeness(ev) if closeness else -100
            target = dict(event_id=event_id, home=ev.home, away=ev.away,
                          home_key=name_key(ev.home), away_key=name_key(ev.away),
                          date_label=f'{local.day} {MONTHS[local.month-1]} {local:%H:%M}',
                          start=ev.start.timestamp(), markets=sorted(stale),
                          priority=0 if near >= -3 else 1 if rivals else 2)
            targets[event_id] = target
        # PS Bet365 dnes nedodalo tento zápas (chyba 429, výpadok): Chrome ho zbiera sám podľa zapamätaného ID.
        for event_id, row in (known or {}).items():
            if event_id in targets or event_id in ps_ids or event_id in chrome_fresh or not str(event_id).isdigit():
                continue
            try:
                start = float(row['start'])
                home, away = str(row['home']), str(row['away'])
            except (KeyError, TypeError, ValueError):
                continue
            if not now < start <= now + min(hours or 168, 168)*3600 or not name_key(home) or not name_key(away):
                continue
            rival_ev = next((e for e in index.get((name_key(home), name_key(away)), [])
                             if abs(e.start.timestamp() - start) <= 900), None)
            rivals = bool(rival_ev) and any(q.bookmaker != 'Bet365' for o in rival_ev.markets.values()
                                             for rows in o.values() for q in rows)
            near = closeness(rival_ev) if (closeness and rival_ev) else -100
            local = datetime.fromtimestamp(start, timezone.utc).astimezone(ZoneInfo('Europe/Bratislava'))
            targets[event_id] = dict(event_id=str(event_id), home=home, away=away,
                                     home_key=name_key(home), away_key=name_key(away),
                                     date_label=f'{local.day} {MONTHS[local.month-1]} {local:%H:%M}',
                                     start=start, markets=['ah_-0.5', 'h2h'],
                                     priority=0 if near >= -3 else 1 if rivals else 2, source='known')
            diag['from_known'] += 1
    ordered = sorted(targets.values(), key=lambda t: (t['priority'], t['start'], t['event_id']))
    out = dict(enabled=bool(enabled), version=2, targets=ordered[:500], total=len(ordered),
               horizon_hours=min(hours or 168, 168), diag=diag)
    if enabled:
        out['list_hints'] = list_hints(events, now, closeness)
    if enabled and lists:
        # Automat z nich skladá adresu sám (iba J/E + číslice); nič iné sa do adresy nedostane.
        out.update(lists=[x for x in dict.fromkeys(lists) if re.fullmatch(r'[JET]\d{1,12}', str(x))][:40],
                   list_period=int(list_period), list_sec=float(list_sec))
    if enabled:
        try:   # čakajúce overenia tipov – prednostné ciele (pozri bet365_chrome.request_verify)
            from .bet365_chrome import pending_verify
            out['verify'] = verify_targets(pending_verify(now), now)
        except Exception:  # noqa: BLE001
            out['verify'] = []
    return out


def verify_targets(pending, now):
    """Prednostné ciele automatu z čakajúcich žiadostí o overenie tipu (rovnaký tvar ako bežné ciele)."""
    out = []
    for event_id, row in (pending or {}).items():
        try:
            start, home, away, at = float(row['start']), str(row['home']), str(row['away']), float(row['at'])
        except (KeyError, TypeError, ValueError):
            continue
        if not str(event_id).isdigit() or not name_key(home) or not name_key(away) or now - at > 60:
            continue
        local = datetime.fromtimestamp(start, timezone.utc).astimezone(ZoneInfo('Europe/Bratislava'))
        markets = [m for m in row.get('markets') or [] if isinstance(m, str)] or ['h2h']
        out.append(dict(event_id=str(event_id), home=home, away=away, home_key=name_key(home), away_key=name_key(away),
                        date_label=f'{local.day} {MONTHS[local.month-1]} {local:%H:%M}', start=start,
                        markets=sorted(markets), priority=-1, verify_at=at,
                        **({'sport': row['sport'], 'comp': str(row['comp'])} if row.get('sport') in ('tennis', 'volleyball')
                           and str(row.get('comp') or '').isdigit() else {})))
    return out[:10]
