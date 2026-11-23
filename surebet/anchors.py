"""Tier 1 párovača (D1, plán 6.A + 8.1): kotvy – zápasy rôznych stávkoviek nesúce
rovnaké menované ID tretej strany (Event.refs: priestor -> ID, napr. sportradar).

Kotva rozhoduje len IDENTITU zápasu; orientácia strán sa aj tak počíta z účastníkov
s vlastnou maržou (WP1.1) – okrem nej vraciame len náznak (`orientation`), ktorý
resolve() smie použiť ako potvrdenie, nie ako rozsudok. Každý pár prejde sanity
kontrolou (rovnaký šport a fáza, začiatok v okne športu, žiadny konflikt účastníkov);
nesúhlas znamená, že nejaká stávkovka prilepila nesprávne ID, preto NIKDY MATCH,
len AMBIGUOUS s dôvodom `anchor_conflict` (fail closed, plán 8.1 tabuľka tier 1).

ID zdieľané viacerými zápasmi TEJ istej stávkovky je nejednoznačné – také kotvy
sa vyradia celé (žiadna stávkovka z nich nesmie profitovať). Vstupy sa nikdy
nemenia (zdroje si ich cachujú, AGENTS.md).
"""
from __future__ import annotations

from dataclasses import dataclass

from . import matcher
from .models import Event

# hybridná udalosť (virtuálny futbal) hrá každých ~10 min; aj v týchto športoch
# arcade/e-sport „rovnaké mená“ neznamenajú ten istý zápas
AMBIGUOUS_REASON = "anchor_conflict"


@dataclass(frozen=True, slots=True)
class Anchor:
    """Jeden kotvový pár: dva zápasy rôznych stávkoviek + spoločný（namespace, ID)."""
    a: Event
    b: Event
    namespace: str              # menný priestor ID (napr. sportradar)
    ref: str                    # spoločné ID v ňom
    outcome: str                # match / ambiguous
    reason: str | None          # AMBIGUOUS_REASON pri konflikte, inak None
    detail: str | None          # dôvod vetá z sanity kontroly (names / time_window / …)
    orientation: str | None     # náznak z účastníkov: same / swapped / unknown


def anchor_pairs(events: list[Event]) -> list[Anchor]:
    """Všetky medziknižné páry zdieľajúce menované ID, so sanity rozhodnutím.

    Groupuje sa po (namespace, ID); duplicitné (bookmaker, ID) v rámci jednej
    skupiny kotvu ruší. Sanity vetá prebiehajú cez matcher._hard_veto iba na
    čítanie (žiadny vplyv na jeho cache ani vstup)."""
    # (namespace, id) -> bookmaker -> fixture_id -> Event; duplicitný výskyt toho istého
    # zápasu v dávke nerozbije kotvu (ide o JEDEN zápas, AGENTS.md: cache sa nemení)
    by_ref: dict[tuple[str, str], dict[str, dict[str, Event]]] = {}
    for ev in events:
        book = ev.id.split(":", 1)[0]
        for ns, ref in (ev.refs or {}).items():
            if ref is None or str(ref) == "":
                continue
            by_ref.setdefault((ns, str(ref)), {}).setdefault(book, {})[ev.id] = ev

    out: list[Anchor] = []
    for (ns, ref), by_book in sorted(by_ref.items()):
        # duplicita: dva rôzne zápasy jednej stávkovky nesú to isté ID -> žiadna kotva
        if any(len(fixtures) > 1 for fixtures in by_book.values()):
            continue
        books = sorted(by_book)
        if len(books) < 2:
            continue          # nič medziknižného
        for i in range(len(books)):
            for j in range(i + 1, len(books)):
                for a in by_book[books[i]].values():
                    for b in by_book[books[j]].values():
                        out.append(_decide(a, b, ns, ref))
    return out


def _decide(a: Event, b: Event, ns: str, ref: str) -> Anchor:
    """Sanity kontrola kotvy: vetá párovača rozhodujú o konflikte, nie o zhode."""
    veto = matcher._hard_veto(a, b, matcher.LOOSE_TIME.get(a.sport, matcher.timedelta(minutes=65)))
    if veto:
        return Anchor(a, b, ns, ref, outcome="ambiguous", reason=AMBIGUOUS_REASON,
                      detail=veto, orientation=None)
    rel = matcher.orientation(b.home, b.away, a.home, a.away)
    return Anchor(a, b, ns, ref, outcome="match", reason=None, detail=None,
                  orientation="unknown" if rel is None else rel)
