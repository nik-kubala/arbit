"""Offline triedenie exportu ReviewQueue. Čas výkopu nie je dôkaz ukončenia.

python -m surebet.identity_r38 review_queue.sqlite3 --at 2026-12-23T17:29:44Z
Výstup obsahuje len ID návrhov, revízie a príznaky, nikdy mená ani rozhodnutia.
"""
import argparse
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from .identity import squad_class_from_text


_VARIANT = re.compile(r'\b(?:b|ii|reserves?|futsal|beach\w*|pl[aá][žz]\w*|u[\s‐‑–—-]*\d{2})\b', re.I)


def senior(label):
    # Vek a B kontrolujeme nezávisle. Neprítomnosť značky nie je dôkaz identity.
    return bool(isinstance(label, str) and label.strip() and not _VARIANT.search(label)
                and not squad_class_from_text(label).known())


def classify(starts, now):
    try:
        times = {datetime.fromisoformat(value) for value in starts}
    except (ValueError, TypeError):
        return 'hold'
    if len(times) != 1:
        return 'hold'
    start = times.pop()
    if start.tzinfo is None or now.tzinfo is None:
        return 'hold'
    if start > now:
        return 'upcoming'
    return 'past_24h' if start < now - timedelta(days=1) else 'recent'


def triage(db, now):
    for key, revision, status, sport, raw, evidence in db.execute(
        "SELECT proposal_id, decision_revision, status, sport, native_identifiers_json, existing_evidence_json "
        "FROM review_proposal WHERE category='identity' AND entity_type='event_match' "
        "AND status IN ('pending','deferred') ORDER BY proposal_id"
    ):
        native = json.loads(raw)
        operator = 'events' in native
        members = native.get('events' if operator else 'members') or []
        if not isinstance(members, list) or not all(isinstance(m, dict) for m in members):
            members = []
        tips = [m for m in members if (
            [m.get('bookmaker'), m.get('source')] if operator else m.get('source')
        ) == ['TipsportSK', 'prematch-cdp']]
        ids = tips[0].get('participant_ids') if len(tips) == 1 else None
        yield dict(proposal=key, revision=revision, status=status, sport=sport,
                   schema='operator' if operator else 'members' if 'members' in native else 'unknown',
                   timing=classify([m.get('start_at' if operator else 'start') for m in members], now),
                   collision=operator or bool(json.loads(evidence).get('collision')),
                   variant=not members or any(not senior(m.get(k)) for m in members
                               for k in ('home', 'away', 'competition')),
                   tipsport=len(tips) == 1,
                   complete_ids=bool(not operator and isinstance(ids, list) and len(ids) == 2
                                     and all(isinstance(i, str) and re.fullmatch(r'team:[1-9]\d*', i)
                                             for i in ids)
                                     and ids[0] != ids[1] and tips[0].get('competition_id')))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('snapshot', type=Path)
    parser.add_argument('--at', type=datetime.fromisoformat, required=True)
    args = parser.parse_args()
    if args.at.tzinfo is None:
        parser.error('--at vyžaduje časové pásmo')
    with closing(sqlite3.connect(args.snapshot.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        for row in triage(db, args.at):
            print(json.dumps(row))
