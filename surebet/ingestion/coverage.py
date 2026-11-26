"""Merateľné pokrytie: čo stávkovka podľa objavovania ponúka (Coverage z adaptéra) vs. čo je naozaj v store.

`measure()` nič netvrdí – len počíta a vypíše `problems`. Prázdne `problems` znamenajú „v rámci toho, čo
adaptér vie objaviť, nič nechýba“; čo adaptér objaviť nevie, musí uviesť v `Coverage.gaps` a v COVERAGE.md.
"""
from __future__ import annotations

from collections import Counter

from .contract import Fixture
from .store import SourceView

DECLARED_KEYS = ("sports", "competitions", "fixtures", "markets")


_STATS: dict[tuple[str, str], dict[str, tuple]] = {}


def forget(bookmaker: str, source: str) -> None:
    """Zabudnutý zdroj (`OddsStore.drop_source`) nesmie držať pamäť na svoje zápasy a trhy."""
    _STATS.pop((bookmaker, source), None)


def _stats(view: SourceView) -> dict[str, tuple[int, int, int]]:
    """Zápas -> (výsledky, ponúkané výsledky, trhy s významom). Stávkovka môže mať státisíce trhov,
    preto sa zápas prepočíta len keď sa zmenil jeho obsah (tá istá n-tica `markets`)."""
    old, new = _STATS.get((view.bookmaker, view.source), {}), {}
    for f in view.fixtures:
        hit = old.get(f.id)
        if hit is None or hit[0] is not f.markets:
            hit = (f.markets, (sum(len(m.selections) for m in f.markets),
                               sum(s.offered for m in f.markets for s in m.selections),
                               sum(m.semantics is not None for m in f.markets)))
        new[f.id] = hit
    _STATS[(view.bookmaker, view.source)] = new
    return {i: h[1] for i, h in new.items()}


def _collected(fixtures: tuple[Fixture, ...], stats: dict[str, tuple[int, int, int]]) -> dict[str, int]:
    return {"sports": len({f.sport_raw for f in fixtures}),
            "competitions": len({f.competition_id or f.competition for f in fixtures}),
            "fixtures": len(fixtures), "live": sum(f.live for f in fixtures),
            "markets": sum(len(f.markets) for f in fixtures),
            "selections": sum(s[0] for s in stats.values()), "offered": sum(s[1] for s in stats.values())}


def measure(view: SourceView, now: float) -> dict:
    fx = view.fixtures
    stats = _stats(view)
    got = _collected(fx, stats)
    cov = view.coverage
    problems = list(view.reasons)
    if cov is None:
        problems.append("adaptér nehlási známy rozsah ponuky – úplnosť sa nedá overiť")
    else:
        if cov.complete is not True:
            problems.append("objavovanie zatiaľ nepotvrdilo úplný prechod ponukou")
        for key in DECLARED_KEYS:
            if key in cov.declared and got[key] < cov.declared[key]:
                problems.append(f"{key}: zozbierané {got[key]} z {cov.declared[key]} známych")
        problems += [f"{key}: {n} čaká na stiahnutie" for key, n in cov.pending.items() if n]
        problems += [f"známa medzera: {g}" for g in cov.gaps]
    partial = [f for f in fx if not f.complete]
    if partial:
        problems.append(f"{len(partial)} zápasov má len čiastočný zoznam trhov (bez detailu)")
    short = sorted(((f.declared_markets - len(f.markets), f.id, f.declared_markets, len(f.markets))
                    for f in fx if f.declared_markets is not None and len(f.markets) < f.declared_markets),
                   reverse=True)
    if short:
        problems.append(f"{len(short)} zápasov má menej trhov, než stávkovka uvádza "
                        f"(spolu chýba {sum(s[0] for s in short)})")
    expired = sum(1 for f in fx if now > f.confirmed_at + f.max_age)
    if expired:
        problems.append(f"{expired} zápasov má potvrdenie staršie než ich max_age")
    for key in ("gaps", "rejected_batches", "rejected_fixtures", "rejected_markets", "confirmed_unknown"):
        if view.counters.get(key):
            problems.append(f"store: {key} = {view.counters[key]}")
    ages = sorted(now - f.confirmed_at for f in fx)
    by_sport: dict[str, Counter] = {}
    for f in fx:
        c = by_sport.setdefault(f.sport_raw, Counter())
        c["fixtures"] += 1
        c["markets"] += len(f.markets)
        c["classified"] += stats[f.id][2]
    return {
        "source": view.source, "usable": view.usable, "state": view.state, "collected": got,
        "declared": dict(cov.declared) if cov else None, "pending": dict(cov.pending) if cov else None,
        "discovery_complete": cov.complete if cov else None,
        "classified_markets": sum(c["classified"] for c in by_sport.values()),
        "partial_fixtures": len(partial),
        "market_shortfall": [{"fixture": i, "declared": d, "collected": c} for _, i, d, c in short[:10]],
        "confirmed_age": {"median": round(ages[len(ages) // 2], 1), "max": round(ages[-1], 1)} if ages else None,
        "expired": expired,
        "by_sport": {s: {**c, "sport": next((f.sport for f in fx if f.sport_raw == s), None)}
                     for s, c in sorted(by_sport.items())},
        "store": view.counters, "rejects": [list(r) for r in view.rejects[-5:]],
        "problems": problems,
    }
