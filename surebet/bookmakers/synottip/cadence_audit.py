"""Offline audit pôvodného F2 modelu: intervaly pozorovaní, nie vek na hodinách.

python -m surebet.bookmakers.synottip.cadence_audit CAPTURE_DIRECTORY
"""
from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from email.utils import parsedate_to_datetime
from math import ceil
from pathlib import Path

from ..tipos.api import decode, walk


def gaps(series, step):
    # Rovnaké fázy ako v historickom cadence.py; vzorky nie sú nezávislé.
    return sorted(t[i] - t[i - step] for t in series for i in range(step, len(t)))


def quantiles(samples):
    return [round(samples[ceil(p * len(samples) / 100) - 1], 2) for p in (50, 90, 95, 99)] if samples else None


def audit(root):
    requests, times, start, families, cats = set(), defaultdict(set), {}, defaultdict(set), {}
    wall = None
    pages = 0
    with (root / 'events.jsonl').open() as stream:
        for line in stream:
            row = json.loads(line)
            kind = row['kind']
            if kind == 'req' and row['url'].endswith('/GetWebStandardEvents'):
                requests.add(row['requestId'])
            elif wall is None and kind in ('resp', 'resp_extra'):
                date = next((v for k, v in row.get('headers', {}).items() if k.lower() == 'date'), None)
                if date:
                    wall = parsedate_to_datetime(date).timestamp() - row['t']
            elif kind == 'body' and row['requestId'] in requests:
                p = (root / row['file']).resolve()
                if not p.is_relative_to(root.resolve()):
                    raise ValueError('capture body outside root')
                decoded = decode(json.loads(p.read_bytes()), 'Events')
                if not decoded:
                    continue
                pages += 1
                for path, e in walk(decoded.get('EventTree') or {}):
                    stamp = (e.get('Date') or {}).get('Value')
                    if not isinstance(stamp, (int, float)):
                        continue
                    fid = e['Id']
                    start[fid] = stamp / 1000
                    cats[fid] = path[0]['Name']
                    times[fid].add(row['t'])
                    families[fid].update(str(g['ID']).partition('d')[0] for group in e.get('GameGroups', ()) for g in group.get('Games', ()) if g.get('ID'))
    if wall is None:
        raise ValueError('missing server Date')
    out = {'pages': pages, 'quantiles': ['p50','p90','p95','p99'], 'horizons': {}}
    buckets = defaultdict(dict)
    for fid, ts in times.items():
        seq = sorted(ts)
        days = (start[fid] - wall - seq[0]) / 86400
        if days > 0:
            buckets['<24h' if days < 1 else '1-3d' if days < 3 else '>=3d'][fid] = seq
    for horizon, rows in sorted(buckets.items()):
        step = 2 if horizon == '>=3d' else 1
        out['horizons'][horizon] = dict(events=len(rows), full_s=quantiles(gaps(rows.values(),1)), horizon_model_s=quantiles(gaps(rows.values(),step)))
        if step == 2:
            affected = [fid for fid, seq in rows.items() if len(seq) > 2]
            out['affected_far_events'] = {str(fid): cats[fid] for fid in sorted(affected)}
            out['affected_sports'] = dict(Counter(cats[fid] for fid in affected).most_common())
            # Expozícia typu: počet dotknutých zápasov, ktoré ho aspoň raz niesli. Nie interval trhu.
            out['exposed_events_by_native_type'] = dict(Counter(f for fid in affected for f in families[fid]).most_common())
    return out


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('capture', type=Path)
    print(json.dumps(audit(parser.parse_args().capture), ensure_ascii=False))
