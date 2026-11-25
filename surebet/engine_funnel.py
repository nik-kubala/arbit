"""Merateľný lievik engine pri zamrznutom čase: fixtures -> store -> most -> párovanie -> arbitráž.

Vstup sú kontraktné zápasy (`bookmakers.<kľúč>.tests.recorded()` alebo ľubovoľné `[(popis, [Fixture])]`),
čas `at` je zamrznutý, takže `stale`, `clock_ahead` aj `Quote.expires` rozhodujú presne ako v skene.
Pre každé (ID zápasu, fáza) sa berie NAJNOVŠÍ stav s `confirmed_at <= at` (žiadny pohľad do budúcnosti);
stav po `at` sa vykáže ako `future`. Nič sa neposiela a nič sa nezapisuje.

Obmedzenie: vstup sú fixtures (výňatky stavu), nie kanonické dávky surebet-odds/1 – verné prehratie dávok
by potrebovalo jednu celú snímku na (stávkovka, zdroj) s jej `Health`/TTL a časom prijatia; lievik ich
neprehráva. Historické snímky scannera (`ingest_status.json`) obsahujú len súhrn, nie ceny – nedajú sa
prepočítať; `historical=` ich pripojí ako kontext vedľa výpočtu z fixtures.

    python -m surebet.engine_funnel --at 2026-11-17T13:47:00Z --bookmaker bet365 --bookmaker tipos
"""
from __future__ import annotations

import argparse
import importlib
import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping

from . import config, settlement_rules
from .arbitrage import classify_opportunities
from .ingestion import bridge, registry
from .ingestion.contract import SNAPSHOT, Batch, Fixture, Health
from .ingestion.store import APPLIED, OddsStore
from .matcher import resolve

TTL = 1.0          # záznam = jedna snímka v čase `at`; zdroj nemá predstierať neskoršie dávky
PHASES = {"prematch": False, "live": True}


def as_of(rows: Iterable[tuple[str, Iterable[Fixture]]], at: float) -> tuple[dict[bool, list[Fixture]], dict]:
    """[(popis, [Fixture])] -> stavy platné v čase `at`, rozdelené podľa fázy `{False: prematch, True: live}`.
    Pre každé (ID zápasu, fáza) najnovší `confirmed_at <= at` (rovnaký čas: popis). Fáza je súčasťou kľúča:
    snímka jedného zdroja nikdy neobsahuje stav druhej fázy, obe drží store a o výbere rozhoduje most
    (`_chosen`: LIVE prebíja PREMATCH, prechod je nevratný). `future` = stavy, ktoré v `at` ešte neexistovali."""
    chosen: dict[tuple[str, bool], tuple[Fixture, str]] = {}
    rows = list(rows)
    raw = future = 0
    for label, fixtures in rows:
        for fx in fixtures:
            raw += 1
            if fx.confirmed_at > at:
                future += 1
                continue
            cur = chosen.get((fx.id, fx.live))
            if cur is None or (fx.confirmed_at, label) >= (cur[0].confirmed_at, cur[1]):
                chosen[(fx.id, fx.live)] = (fx, label)
    phases = {False: [fx for (ident, live), (fx, _) in chosen.items() if not live],
              True: [fx for (ident, live), (fx, _) in chosen.items() if live]}
    return phases, {"rows": len(rows), "fixtures": raw, "selected": len(chosen), "future": future}


def _export(bookmaker: str, phases: dict[bool, list[Fixture]], at: float,
            sports: frozenset[str] | None) -> tuple[dict, dict[bool, list], OddsStore | None]:
    """Snímka každej fázy ako vlastný zdroj (ako PREMATCH a LIVE zdroje v skene), potom most pre obe fázy.
    Report sa nemení, takže počty sú skenerové – vrátane `shadowed`, keď LIVE prebíja PREMATCH."""
    store = OddsStore(clock=lambda: at)
    for live, fixtures in ((False, phases.get(False, [])), (True, phases.get(True, []))):
        if not fixtures:
            continue
        res = store.apply(Batch(bookmaker, "funnel-live" if live else "funnel-prematch", "funnel", 1, SNAPSHOT,
                                at, Health(True, "recorded", (), TTL), fixtures=tuple(fixtures)))
        if res.status != APPLIED:
            return {"error": f"{res.status}: {res.detail}"}, {}, None
    reports, events = {}, {}
    for live in (False, True):
        evs, rep = bridge.export(store, bookmaker, live, at, sports)
        reports["live" if live else "prematch"] = rep.as_dict()
        events[live] = evs
    return reports, events, store


def _surebet(sb) -> dict:
    return {"event": f"{sb.event.home} – {sb.event.away}", "sport": sb.event.sport,
            "start": sb.event.start.isoformat() if sb.event.start else None, "market": sb.market,
            "profit": sb.profit_pct, "klass": getattr(sb, "klass", None),
            "reasons": list(getattr(sb, "reasons", None) or []),
            "legs": [{"outcome": l.outcome, "bookmaker": l.bookmaker, "price": l.price}
                     for l in sb.legs]}


def funnel(inputs: Mapping[str, Iterable[tuple[str, Iterable[Fixture]]]], at: float, *,
           phase: str = "prematch", sports: Iterable[str] | None = None,
           total_stake: float = 100.0, min_profit: float = 1.0, max_profit: float = float("inf"),
           max_age_sec: float | None = None, round_to: float = 0,
           books: list[str] | None = None, v2: bool | None = None,
           historical=None, top: int = 40) -> dict:
    """Prejde celý lievik nad záznamami pri čase `at` a vráti počty + dôvody na každom stupni.

    Jednotky: `engine.invalid.stale` je počet KURZOV bez známeho veku (WP1.6), ostatné kľúče
    `invalid` sú počty príležitostí; `engine.stats` sú počty trhov (nie kurzov) okrem
    `quotes_candidate` a `surebets`. `quotes_exported` = súčet `Report.quotes` fázy."""
    if phase not in PHASES:
        raise SystemExit(f"phase musí byť {sorted(PHASES)}")
    sports = frozenset(sports) if sports else None
    out: dict = {"at": {"epoch": at, "iso": datetime.fromtimestamp(at, tz=timezone.utc).isoformat()},
                 "phase": phase, "params": {"total_stake": total_stake, "min_profit": min_profit,
                                            "max_profit": None if max_profit == float("inf") else max_profit,
                                            "max_age_sec": max_age_sec, "round_to": round_to,
                                            "books": books, "sports": sorted(sports) if sports else None},
                 "bookmakers": {}, "match": {}, "engine": {}}
    if historical is not None:
        out["historical"] = historical          # súhrn uložený skenerom; neprepočítava sa (nemá ceny)
    sources: list[list] = []
    for bookmaker in sorted(inputs):
        phases, counts = as_of(inputs[bookmaker], at)
        bridge._STATIC.pop((bookmaker, False), None)      # jednorazový store nenechá pamäť mosta
        bridge._STATIC.pop((bookmaker, True), None)
        try:
            reports, events, _store = _export(bookmaker, phases, at, sports)
        except Exception as exc:  # noqa: BLE001 – jedna stávkovka nesmie zabiť lievik; chyba je vo výstupe
            reports, events, _store = {"error": f"{type(exc).__name__}: {exc}"}, {}, None
        finally:
            bridge._STATIC.pop((bookmaker, False), None)
            bridge._STATIC.pop((bookmaker, True), None)
        out["bookmakers"][bookmaker] = {"input": counts, **reports}
        if _store is not None:      # odmietnuté zápasy/trhy store-om nesmú zmiznúť z lievika
            out["bookmakers"][bookmaker]["store"] = {
                v.source: {"counters": dict(v.counters), "rejects": [list(r) for r in v.rejects[-5:]]}
                for v in _store.sources(bookmaker, at)}
        if reports.get("error"):
            continue
        sources.append(events[PHASES[phase]])

    resolution = resolve(sources, v2=v2) if sources else None
    confirmed = resolution.confirmed if resolution else []
    provisional = resolution.provisional if resolution else []
    members = [getattr(e, "members", None) or [e.id] for e in confirmed]
    decisions = Counter()
    for d in (resolution.decisions if resolution else []):
        if isinstance(d, dict):
            decisions[f"{d.get('outcome')}:{(d.get('reasons') or ['?'])[0]}"] += 1
    out["match"] = {"sources": len(sources), "events": sum(len(s) for s in sources),
                    "confirmed_groups": len(confirmed),
                    "grouped": sum(1 for m in members if len(m) > 1),
                    "singles": sum(1 for m in members if len(m) == 1),
                    "pairs": sum(len(m) * (len(m) - 1) // 2 for m in members if len(m) > 1),
                    "provisional_groups": len(provisional),
                    "provisional_reasons": dict(Counter(r for g in provisional for r in (g.reasons or []))),
                    "decisions": dict(decisions)}

    stats: Counter = Counter()
    ops = classify_opportunities(confirmed, provisional, total_stake, min_profit, max_profit,
                                 max_age_sec, round_to, books, None, now=at, stats=stats)
    shown = ops.confirmed[:top]
    out["engine"] = {"confirmed": len(ops.confirmed), "provisional": len(ops.provisional),
                     "invalid": dict(ops.invalid), "stats": dict(stats),
                     "quotes_exported": sum(b.get(phase, {}).get("quotes", 0)
                                            for b in out["bookmakers"].values()),
                     "provisional_reasons": dict(Counter(r for sb in ops.provisional
                                                         for r in (sb.reasons or []))),
                     "policy": {
                         # REFERENCE_ONLY_BOOKS sa uplatňuje v classify_opportunities: noha len na
                         # porovnanie -> PROVISIONAL s dôvodom reference_only, nikdy confirmed
                         "reference_only_books": sorted(settlement_rules.REFERENCE_ONLY),
                         "reference_only_applied_by": "classify_opportunities (settlement_rules.assess)",
                         # čo beží až pri odosielaní v skene a lievik to NEPREHRÁVA (potrebuje živý refresh)
                         "publish_gates_not_replayed": {
                             "refresh": "main._verify_ingest / _verify_books (fresh stav adaptéra)",
                             "send_age_sec": config.INGEST_MAX_SEND_AGE_SEC,
                             "profit_min": max(config.SEND_MIN_PROFIT, config.MIN_PROFIT),
                             "silent_books": list(config.SILENT_BOOKS),
                             "private_books": list(config.PRIVATE_BOOKS)},
                     },
                     "omitted": len(ops.confirmed) - len(shown),
                     "surebets": [_surebet(sb) for sb in shown],
                     "provisional_surebets": [_surebet(sb) for sb in ops.provisional[:top]]}
    return out


# ---------------------------------------------------------------------------------------------- CLI
def parse_at(text: str) -> float:
    try:
        return float(text)
    except ValueError:
        pass
    dt = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()


def load_inputs(keys: list[str]) -> dict[str, list[tuple[str, list[Fixture]]]]:
    infos = registry.infos()
    out = {}
    for key in keys:
        if key not in infos:
            raise SystemExit(f"neznámy adaptér {key!r} (dostupné: {', '.join(sorted(infos))})")
        tests = importlib.import_module(f"surebet.bookmakers.{key}.tests")
        recorded = getattr(tests, "recorded", None)
        if recorded is None:
            raise SystemExit(f"{key}: tests.py nemá recorded() -> [(popis, [Fixture])]")
        out[infos[key].bookmaker] = [(label, list(fxs)) for label, fxs in recorded()]
    return out


def available() -> list[str]:
    out = []
    for key in sorted(registry.infos()):
        try:
            tests = importlib.import_module(f"surebet.bookmakers.{key}.tests")
        except Exception:  # noqa: BLE001 – chýbajúca závislosť adaptéra nemá zabiť výpis
            continue
        if hasattr(tests, "recorded"):
            out.append(key)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--at", required=True, help="zamrznutý čas: epoch alebo ISO 8601 (Z povolené)")
    ap.add_argument("--bookmaker", action="append", default=[], help=f"kľúč adaptéra (predvolene všetky: "
                                                                    f"{', '.join(available())})")
    ap.add_argument("--phase", choices=sorted(PHASES), default="prematch")
    ap.add_argument("--min-profit", type=float, default=1.0)
    ap.add_argument("--max-profit", type=float, default=float("inf"))
    ap.add_argument("--max-age-min", type=float, default=0.0)
    ap.add_argument("--stake", type=float, default=100.0)
    ap.add_argument("--round", type=float, default=0.0)
    ap.add_argument("--books", default="", help="čiarkami oddelené časti názvov stávkoviek")
    ap.add_argument("--status", help="ingest_status.json – historický súhrn skenera ako kontext")
    ap.add_argument("--out", help="zapísať JSON aj do súboru")
    ap.add_argument("--v1", action="store_true", help="vynútiť pravidlá párovania v1")
    ap.add_argument("--v2", action="store_true", help="vynútiť pravidlá párovania v2")
    a = ap.parse_args(argv)
    if a.v1 and a.v2:
        raise SystemExit("--v1 a --v2 sú vzájomne vylúčené")
    historical = json.loads(Path(a.status).read_text(encoding="utf-8")) if a.status else None
    at = parse_at(a.at)
    inputs = load_inputs(a.bookmaker or available())
    report = funnel(inputs, at, phase=a.phase,
                    total_stake=a.stake, min_profit=a.min_profit, max_profit=a.max_profit,
                    max_age_sec=a.max_age_min * 60 or None, round_to=a.round,
                    books=[b.strip() for b in a.books.split(",") if b.strip()] or None,
                    v2=True if a.v2 else False if a.v1 else None, historical=historical)
    text = json.dumps(report, ensure_ascii=False, indent=1, default=str)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
