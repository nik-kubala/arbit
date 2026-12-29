"""Offline testy adaptéra Fortuna (PRE-MATCH aj LIVE), mapovania na kontrakt a zhody so starou cestou.

    venv/bin/python -m surebet.bookmakers.fortuna.tests

Všetko je offline a deterministické: dáta sú zachytené HAR telá v `surebet/fortuna/fixtures`, čas je
injektovaný, engine aj LIVE runtime sú fake objekty (len jeden test spúšťa vlákno – aby dokázal, že mŕtve
vlákno zdroj zneplatní). `recorded()` vydáva kontraktné zápasy zo všetkých zachytení pre
`python -m surebet.ingestion evidence fortuna` – bez siete a bez čítania hodín.

Tri testy starého providera (`providers/fortuna.py`) sú prepísané sem: `test_provider_freshness_and_partial`,
`test_scanner_integration`, `test_verify_before_alert`.
"""
from __future__ import annotations

import gzip
import json
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ...arbitrage import find_surebets, required_outcomes
from ...fortuna import model as fm
from ...fortuna.api import FortunaHTTP
from ...fortuna.live import LiveSync
from ...fortuna.normalize import Diagnostics, build_event, normalize
from ...fortuna.parse import parse_fixture, parse_markets
from ...fortuna.prematch import FixtureView, PrematchConfig
from ...ingestion import bridge, testkit
from ...ingestion.adapter import BatchBuilder, Item
from ...ingestion.contract import (BTTS, HANDICAP, MATCH, NOT_APPLICABLE, OPEN, OVERTIME, REGULATION, SUSPENDED,
                                   TOTALS, WINNER, Batch, Coverage, Fixture as ContractFixture, Health, Semantics,
                                   bad_markets, batch_problems, fixture_problems)
from ...ingestion.semantics import engine_market
from ...ingestion.store import OddsStore
from ...ingestion.transport import stomp
from ...matcher import merge_sources
from ...models import Event, Quote
from ...providers import fortuna as production
from . import mapping
from .adapter import FortunaAdapter, build, sport_ids

from ...fortuna import parse as fparse
def Participant(name: str, order: int) -> fm.Participant:
    return fm.Participant(f"p{order}", name, "HOME" if order == 1 else "AWAY")
def FOutcome(id: str, name: str, odds: float, display_type: str = "OPEN", *, market_id: str = "m1") -> fm.Outcome:
    return fm.Outcome(id, market_id, name, name, None, odds, odds, None, display_type, None, None, None, None,
                      params=fparse.outcome_params(name))
def FMarket(id: str, fixture_id: str, market_type_id: str | None, name: str, status: str,
            received_at: float, endpoint: str, outcomes: tuple = (), group: str = "",
            line: float | None = None, params: dict | None = None,
            type_name: str | None = None) -> fm.Market:
    p = dict(params or {})
    if line is not None and "handicap" not in p:
        p["line"] = float(line)
    return fm.Market(
        id=id, fixture_id=fixture_id, market_type_id=market_type_id,
        market_type_name=type_name or name, name=name, raw_name=name,
        kind="PREMATCH", variant="STANDARD", specifiers=None,
        synthetic_group_key=group or None, outcomes=outcomes,
        source="REST", endpoint=endpoint, received_at=received_at, params=p,
    )
def FTournament(id: str, name: str, *, sport_id: str = "ufo:sprt:00", seo: str | None = None) -> fm.Tournament:
    return fm.Tournament(id=id, name=name, sport_id=sport_id, category_id="ufo:cat:1", fixtures_count=1, seo=seo)
def FFixture(id: str, name: str, sport_id: str, kind: str = "PREMATCH", *,
             start_ms: int | None = None, participants: tuple = (),
             sport_seo: str | None = "sport", category_seo: str | None = "cat",
             tournament_seo: str | None = "tour", seo: str | None = "match-1",
             link: str | None = None) -> fm.Fixture:
    return fm.Fixture(
        id=id, name=name, kind=kind, status="OPEN", start_ms=start_ms or int((NOW + 7200) * 1000),
        sport_id=sport_id, tournament_id="ufo:tour:t1", category_id="ufo:cat:c1",
        participants=participants, has_markets=True, total_market_count=10,
        sport_seo=sport_seo, category_seo=category_seo, tournament_seo=tournament_seo, seo=seo,
    )
FIX = Path(__file__).resolve().parents[2] / "fortuna" / "fixtures"
FID = "ufo:mtch:1xn-0bo"
CAPTURE_AT = 1.0            # HAR telá bez času odpovede: pevný čas zachytenia namiesto hodín
CAPTURE_MAX_AGE = 900.0     # konzervatívny max. vek kurzu offline zachytenia (v prevádzke ho počíta engine)
NOW = 1_794_400_000.0       # pevné „teraz“ offline scenárov (HAR 12. 11. 2026)
DETAIL_FILES = (("detail_1xn-014.json.gz", "ufo:mtch:1xn-014"), ("detail_1xn-022.json", "ufo:mtch:1xn-022"),
                ("detail_1xn-027.json", "ufo:mtch:1xn-027"), ("detail_live_1xn-28z.json", "ufo:mtch:1xn-28z"))
# Kľúče, ktoré má nová cesta navyše oproti OBOM starým, hoci je trh plne v ponuke: label -> {kľúč}.
# Prázdne = jediný povolený prírastok sú čiastočne ponúkané trhy (staré cesty chceli obe strany).
# Pôvodne: celé čiary a súčty nad 10 staré cesty nepustili (push); engine ich porovná iba v konzervatívnom
# páre čiar. Nové pravidlá (polčasy/tretiny/tímové góly/handicapy/európsky handicap, multigóly/presné góly
# a víťazný náskok ako intervaly, dvojtip/bez remízy polčasov a tretín, hokejová stávka bez remízy) staré
# cesty vôbec nemapovali, preto pribúda každý ich kľúč – s dôkazom overeným na záznamoch (mapping.py).
EXPECTED_EXTRA: dict[str, set[str]] = {
    "detail_1xn-014.json.gz": {"1h_ah_+0.5", "1h_ah_-0.5", "1h_ah_0.0", "1h_btts", "1h_eh_+1.0", "1h_eh_+2.0", "1h_eh_-1.0",
                               "1h_totals_1.0", "1h_totals_2.0", "2h_ah_+0.5", "2h_ah_+1.0", "2h_ah_0.0", "2h_btts", "2h_eh_+1.0",
                               "x:1h_btts&2h_btts", "x:1h_h2h&1h_btts", "x:1h_h2h&h2h", "x:1h_h2h&h2h&1h_totals_0.5",
                               "x:2h_h2h&2h_totals_1.5", "x:h2h&btts", "x:h2h&totals_2.5",
                               "x:h2h&totals_3.5", "x:h2h&totals_4.5", "x:totals_2.5&btts",
                               "2h_eh_+2.0", "2h_eh_-1.0", "2h_h2h", "2h_totals_0.5", "2h_totals_1.0", "2h_totals_1.5",
                               "2h_totals_2.0", "2h_totals_2.5", "ah_+1.0", "ah_+2.0", "ah_-1.0", "ah_0.0", "away_1h_totals_0.5",
                               "away_1h_totals_1.5", "away_1h_totals_2.5", "away_2h_totals_0.5", "away_2h_totals_1.5",
                               "away_2h_totals_2.5", "eh_+1.0", "eh_+2.0", "eh_-1.0", "home_1h_totals_0.5", "home_1h_totals_1.5",
                               "home_1h_totals_2.5", "home_2h_totals_0.5", "home_2h_totals_1.5", "home_2h_totals_2.5",
                               "totals_2.0", "totals_3.0", "totals_4.0", "totals_5.0", "totals_6.0",
                               "1h_dc", "1h_dnb", "1h_range", "2h_dc", "2h_dnb", "2h_range", "away_range", "home_range",
                               "margin", "range",
                               "oddeven", "home_oddeven", "away_oddeven", "1h_oddeven",
                               "corners_totals_7.5", "corners_totals_8.5", "corners_totals_9.5",
                               "corners_totals_10.5", "corners_totals_11.5",
                               "1h_corners_totals_3.5", "1h_corners_totals_4.5", "1h_corners_totals_5.5",
                               "home_corners_totals_2.5", "home_corners_totals_3.5", "home_corners_totals_4.5",
                               "home_corners_totals_5.5", "home_corners_totals_6.5",
                               "away_corners_totals_2.5", "away_corners_totals_3.5", "away_corners_totals_4.5",
                               "away_corners_totals_5.5", "away_corners_totals_6.5",
                               "corners_ah_-0.5", "corners_ah_+0.5", "corners_ah_+1.5",
                               "corners_eh_0.0", "1h_corners_eh_0.0",
                               "corners_range", "home_corners_range", "away_corners_range",
                               "home_1h_corners_range", "away_1h_corners_range"},
    "detail_1xn-022.json": {"ah_+1.5", "ah_+2.5", "ah_+3.5", "ah_+4.5", "ah_-1.5", "away_p1_totals_0.5", "away_p1_totals_1.5",
                               "away_p1_totals_2.5", "away_p1_totals_3.5", "away_rt_totals_1.5", "away_rt_totals_2.5",
                               "away_rt_totals_3.5", "away_rt_totals_4.5", "away_rt_totals_5.5", "away_totals_2.5",
                               "away_totals_3.5", "away_totals_4.5", "away_totals_5.5", "away_totals_6.5", "home_p1_totals_0.5",
                               "home_p1_totals_1.5", "home_p1_totals_2.5", "home_rt_totals_0.5", "home_rt_totals_1.5",
                               "home_rt_totals_2.5", "home_rt_totals_3.5", "home_rt_totals_4.5", "home_totals_0.5",
                               "home_totals_1.5", "home_totals_2.5", "home_totals_3.5", "home_totals_4.5", "p1_btts", "p1_h2h",
                               "p1_totals_0.5", "p1_totals_1.5", "p1_totals_2.5", "p2_btts", "p2_h2h", "p2_totals_1.5", "p3_btts",
                               "p3_h2h", "p3_totals_1.5", "rt_ah_+0.5", "rt_ah_+1.5", "rt_ah_+2.5", "rt_ah_+3.5", "rt_ah_+4.5",
                               "rt_ah_-0.5", "rt_ah_-1.5", "rt_btts", "rt_totals_10.5", "rt_totals_6.0", "rt_totals_7.0",
                               "dnb", "p1_dc", "p1_dnb", "p2_dc", "p2_dnb", "p3_dc", "p3_dnb", "rt_margin",
                               "rt_oddeven", "x:h2h_regtime&rt_totals_5.5"},
    "detail_1xn-027.json": {"1h_ah_+0.5", "1h_ah_-0.5", "1h_ah_0.0", "1h_btts", "1h_eh_+1.0", "1h_eh_-1.0", "1h_eh_-2.0",
                               "1h_totals_1.0", "1h_totals_2.0", "2h_btts", "2h_h2h", "2h_totals_0.5", "2h_totals_1.0",
                               "2h_totals_1.5", "2h_totals_2.0", "2h_totals_2.5", "ah_+1.0", "ah_-1.0", "ah_-2.0", "ah_0.0",
                               "away_1h_totals_0.5", "away_1h_totals_1.5", "away_1h_totals_2.5", "away_2h_totals_0.5",
                               "away_2h_totals_1.5", "away_2h_totals_2.5", "eh_+1.0", "eh_-1.0", "eh_-2.0", "home_1h_totals_0.5",
                               "home_1h_totals_1.5", "home_1h_totals_2.5", "home_2h_totals_0.5", "home_2h_totals_1.5",
                               "home_2h_totals_2.5", "totals_1.0", "totals_2.0", "totals_3.0", "totals_4.0", "totals_5.0",
                               "1h_dc", "1h_dnb", "1h_range", "2h_dc", "2h_dnb", "2h_range", "away_range", "home_range",
                               "margin", "range", "x:1h_btts&2h_btts", "x:1h_h2h&1h_btts", "x:1h_h2h&h2h",
                               "x:h2h&btts", "x:h2h&totals_1.5", "x:h2h&totals_2.5", "x:h2h&totals_3.5",
                               "x:h2h&totals_4.5", "x:totals_2.5&btts",
                               "corners_totals_6.5", "corners_totals_7.5", "corners_totals_8.5",
                               "corners_totals_9.5", "corners_totals_10.5",
                               "1h_corners_totals_3.5", "1h_corners_totals_4.5", "1h_corners_totals_5.5",
                               "corners_eh_0.0", "1h_corners_eh_0.0",
                               "corners_range", "home_corners_range", "away_corners_range",
                               "1h_corners_range", "home_1h_corners_range", "away_1h_corners_range"},
    "detail_live_1xn-28z.json": {"ah_+1.0", "ah_0.0", "away_totals_2.0", "home_totals_1.0", "home_totals_2.0", "totals_2.0",
                               "totals_3.0", "totals_4.0", "oddeven"},
    "detail_1xn-0bo.json[896]": {"away_p2_totals_1.5", "away_p2_totals_2.5", "away_rt_totals_1.5", "away_rt_totals_2.5",
                               "away_totals_1.5", "away_totals_2.5", "home_p2_totals_0.5", "home_p2_totals_1.5",
                               "home_rt_totals_3.5", "home_rt_totals_4.5", "home_totals_3.5", "home_totals_4.5", "p2_ah_+1.5", "p2_btts",
                               "p2_h2h", "p2_totals_1.5", "p2_totals_2.0", "p2_totals_2.5", "rt_ah_-1.0",
                               "rt_ah_-1.5", "rt_ah_-2.0", "rt_ah_-2.5", "rt_totals_6.0", "rt_totals_7.0", "dnb", "p2_dc",
                               "x:h2h_regtime&rt_totals_5.5", "x:h2h_regtime&rt_totals_7.5"},
    "detail_1xn-0bo.json[1371]": {"away_p2_totals_1.5", "away_p2_totals_2.5", "away_rt_totals_1.5", "away_rt_totals_2.5",
                               "away_totals_1.5", "away_totals_2.5", "home_p2_totals_0.5", "home_p2_totals_1.5",
                               "home_rt_totals_3.5", "home_rt_totals_4.5", "home_totals_3.5", "home_totals_4.5", "p2_ah_+1.5", "p2_btts",
                               "p2_h2h", "p2_totals_1.5", "p2_totals_2.0", "p2_totals_2.5", "rt_ah_-1.0",
                               "rt_ah_-1.5", "rt_ah_-2.0", "rt_ah_-2.5", "rt_totals_6.0", "rt_totals_7.0", "dnb", "p2_dc",
                               "x:h2h_regtime&rt_totals_5.5", "x:h2h_regtime&rt_totals_7.5"},
    "overview_prematch.json ufo:mtch:1xo-0ri": {"rt_totals_10.5"},
    "ws_354.jsonl (final state)": {"away_p2_totals_1.5", "away_p2_totals_2.5", "away_rt_totals_1.5", "away_rt_totals_2.5",
                               "away_totals_1.5", "away_totals_2.5", "home_p2_totals_0.5", "home_p2_totals_1.5",
                               "home_rt_totals_3.5", "home_rt_totals_4.5", "home_totals_3.5", "home_totals_4.5", "p2_ah_+1.5", "p2_btts",
                               "p2_h2h", "p2_totals_1.5", "p2_totals_2.0", "p2_totals_2.5", "rt_ah_-1.0",
                               "rt_ah_-1.5", "rt_ah_-2.0", "rt_ah_-2.5", "rt_totals_6.0", "rt_totals_7.0", "dnb", "p2_dc",
                               "x:h2h_regtime&rt_totals_5.5", "x:h2h_regtime&rt_totals_7.5"},
    "ws_1310.jsonl (final state)": {"away_p2_totals_1.5", "away_p2_totals_2.5", "away_rt_totals_1.5", "away_rt_totals_2.5",
                               "away_totals_2.5", "away_totals_3.5", "home_p2_totals_0.5", "home_p2_totals_1.5",
                               "home_rt_totals_3.5", "home_rt_totals_4.5", "home_totals_3.5", "home_totals_4.5", "p2_ah_+1.5", "p2_btts",
                               "p2_h2h", "p2_totals_1.5", "p2_totals_2.0", "p2_totals_2.5", "rt_ah_-0.5",
                               "rt_ah_-1.0", "rt_ah_-1.5", "rt_ah_-2.0", "rt_totals_6.0", "rt_totals_7.0", "dnb", "p2_dc",
                               "x:h2h_regtime&rt_totals_5.5", "x:h2h_regtime&rt_totals_7.5"},
}


# ------------------------------------------------------------------ zachytené vstupy

def load(name: str):
    path = FIX / name
    if name.endswith(".gz"):
        return json.loads(gzip.decompress(path.read_bytes()).decode("utf-8"))
    return json.loads(path.read_text(encoding="utf-8"))


def _listing_fixtures() -> dict:
    """Telá zápasov zo záznamu štruktúry (`structure_tournament_matches.json`, `live_tournament_matches.json`)."""
    out: dict = {}
    for name in ("structure_tournament_matches.json", "live_tournament_matches.json"):
        data = load(name)
        groups = data.get("matches", data) if isinstance(data, dict) else {}
        for group in groups.values():
            for raw in (group or {}).get("fixtures") or ():
                if raw.get("id"):
                    out.setdefault(raw["id"], raw)
    return out


_LISTED: dict | None = None


def listed_fixture(fid: str, at: float = CAPTURE_AT):
    """Zápas zo záznamu štruktúry; None = záznam ho neobsahuje (HAR malo iba telo trhov)."""
    global _LISTED
    if _LISTED is None:
        _LISTED = _listing_fixtures()
    raw = _LISTED.get(fid)
    return parse_fixture(raw, fm.REST, at) if raw else None


def derived_fixture(fid: str, markets, at: float = CAPTURE_AT) -> fm.Fixture:
    """Zápas odvodený z HAR tela trhov (štruktúra sa nezachytila): šport podľa prefixu marketTypeId, mená
    z longName výsledkov 1/2 trhu „Výsledok zápasu“, začiatok +3 h od času zachytenia."""
    prefixes = {m.market_type_id[:11] for m in markets if m.market_type_id}
    sport = {"ufo:mtyp:00": "ufo:sprt:00", "ufo:mtyp:0w": "ufo:sprt:0w"}.get(prefixes.pop())         if len(prefixes) == 1 else None
    main = next((m for m in markets if m.market_type_id in ("ufo:mtyp:00-00", "ufo:mtyp:0w-00")), None)
    names = {o.name: o.long_name for o in main.outcomes} if main else {}
    home, away = names.get("1") or "Domáci", names.get("2") or "Hostia"
    kinds = {m.kind for m in markets if m.kind}
    return fm.Fixture(id=fid, sport_id=sport, category_id=None, tournament_id=None,
                      kind="LIVE" if kinds == {"LIVE"} else "PREMATCH", name=f"{home} - {away}",
                      participants=(fm.Participant(None, home, "HOME"), fm.Participant(None, away, "AWAY")),
                      start_ms=int((at + 3 * 3600) * 1000), status="ACTIVE",
                      has_markets=True, total_market_count=len(markets), sport_seo=None, category_seo=None,
                      tournament_seo=None, seo=None, features=(), market_type_ids=(), sportradar_ids=(),
                      received_at=at, source=fm.REST)


def fixture_for(fid: str, markets, at: float = CAPTURE_AT) -> fm.Fixture:
    """Zápas k zachytenému telu trhov. Zoznam zápasov vznikol v inom okamihu než telá trhov (ws_354:
    hasMarkets False v 1428.787 -> True v 1462.744), preto telo s trhmi dokladá hasMarkets=True samo;
    zápas bez trhov si príznak zo zoznamu ponechá."""
    fx = listed_fixture(fid, at)
    if fx is None:
        return derived_fixture(fid, markets, at)
    return replace(fx, has_markets=True) if markets and fx.has_markets is False else fx


def contract_fixture(fid: str, markets, at: float = CAPTURE_AT, *, live: bool | None = None,
                     channel: str = "detail", league: str | None = None, complete: bool | None = None,
                     score: str | None = None, clock: str | None = None,
                     fixture: fm.Fixture | None = None) -> ContractFixture:
    """Kontraktný zápas pre offline zachytenie: vek kurzu je konštanta, LIVE trhy dedia potvrdenie zápasu.
    `fixture` = zápas, ktorý zdroj sám drží (prehratá WS session); inak sa dohľadá v zázname štruktúry."""
    fx = fixture or fixture_for(fid, markets, at)
    if live is None:
        live = fx.kind == "LIVE"
    time_fn = None if live else (lambda m: (m.received_at if m.received_at and m.received_at > 0 else None,
                                            CAPTURE_MAX_AGE))
    return mapping.fixture(fx, league, markets, live=live, confirmed_at=at, max_age=CAPTURE_MAX_AGE,
                           complete=(channel in ("detail", "ws")) if complete is None else complete,
                           market_time=time_fn, score=score, clock=clock)


def is_live(markets) -> bool:
    return {m.kind for m in markets if m.kind} == {"LIVE"}


def detail_markets(key: str = "896"):
    """Trhy detailu LIVE#896/1371 tak, ako ich parsuje engine (bez chýb)."""
    data = load("detail_1xn-0bo.json")[key]
    at = data.get("t_resp") or CAPTURE_AT
    markets, issues = parse_markets(data["body"], fm.REST, "detail", at)
    assert issues.invalid_markets == issues.invalid_outcomes == issues.invalid_odds == 0, issues.as_dict()
    return markets, at


def live_fixture(fid: str = FID) -> fm.Fixture:
    """Zápas zo zachyteného LIVE zoznamu (rovnako ako staré testy providera)."""
    for group in load("live_tournament_matches.json")["matches"].values():
        for raw in group["fixtures"]:
            if raw["id"] == fid:
                # zoznam zachytil zápas s hasMarkets False; testy ho používajú s trhmi (stav po 1462.744)
                return replace(parse_fixture(raw, fm.REST, CAPTURE_AT), has_markets=True)
    raise KeyError(fid)


# ------------------------------------------------------------------ recorded() pre `ingestion evidence`

def recorded_captures() -> list[tuple[str, list[tuple]]]:
    """[(label, [(fid, markets, at, live, channel, zápas zdroja | None)])] pre každý zachytený súbor s trhmi
    (bez siete, bez hodín)."""
    groups: list[tuple[str, list[tuple]]] = []
    for name, fid in DETAIL_FILES:
        markets, _ = parse_markets(load(name), fm.REST, "detail", CAPTURE_AT)
        groups.append((name, [(fid, markets, CAPTURE_AT, is_live(markets), "detail", None)]))
    for key in sorted(load("detail_1xn-0bo.json")):     # dve snímky toho istého zápasu = dva záznamy
        markets, at = detail_markets(key)
        groups.append((f"detail_1xn-0bo.json[{key}]", [(FID, markets, at, True, "detail", None)]))
    for name in ("overview_prematch.json", "overview_live.json"):
        items = []
        for fid, body in load(name).items():
            markets, _ = parse_markets(body, fm.REST, "overview", CAPTURE_AT)
            items.append((fid, markets, CAPTURE_AT, is_live(markets), "overview", None))
        groups.append((name, items))
    for n, body in enumerate(load("overview_batching.json").values(), 1):   # 5 tvarov tej istej otázky
        items = []
        for fid, raw_markets in body.items():
            markets, _ = parse_markets(raw_markets, fm.REST, "overview", CAPTURE_AT)
            items.append((fid, markets, CAPTURE_AT, False, "overview", None))
        groups.append((f"overview_batching.json[{n}]", items))
    for name, capture in (("ws_354.jsonl", "354"), ("ws_1310.jsonl", "1310")):
        sync, now = replay(capture)
        groups.append((f"{name} (final state)",
                       [(v.fixture.id, v.markets, v.confirmed_at, True, "ws", v.fixture) for v in sync.views(now)]))
    return groups


def recorded() -> list[tuple[str, list[ContractFixture]]]:
    """Kontraktné zápasy zo všetkých zachytení vo `surebet/fortuna/fixtures` (pre `ingestion evidence`).

    Potvrdenie = čas zachytenia (t_resp, inak CAPTURE_AT), max_age = CAPTURE_MAX_AGE. Zápasy, ktorých
    štruktúra sa nezachytila, sú odvodené z trhov (`derived_fixture`)."""
    out = []
    for label, items in recorded_captures():
        out.append((label, [contract_fixture(fid, markets, at, live=live, channel=channel, fixture=fixture)
                            for fid, markets, at, live, channel, fixture in items]))
    return out


# ------------------------------------------------------------------ prehratie zachytenej WS session

TOPIC_FIXTURES = "/topic/offer/sk/fixtures"


def _messages(name: str):
    """(t, destination, telo) všetkých STOMP MESSAGE rámcov v zachytenom WS súbore."""
    for line in (FIX / name).read_text(encoding="utf-8").splitlines():
        frame = json.loads(line)
        if frame.get("dir") != "recv" or not str(frame.get("data", "")).startswith("a"):
            continue
        for item in json.loads(frame["data"][1:]):
            for fr in stomp.parse_stomp(item):
                if fr.command == "MESSAGE":
                    yield frame["t"], fr.headers["destination"], (json.loads(fr.body) if fr.body.strip() else None)


def _fixture_body(name: str, fid: str, has_markets: bool) -> dict:
    for _t, destination, body in _messages(name):
        if destination == TOPIC_FIXTURES and body.get("id") == fid                 and (body.get("data") or {}).get("hasMarkets") is has_markets:
            return body
    raise AssertionError(f"{name}: chýba FIXTURE UPDATE {fid} hasMarkets={has_markets}")


def replay(capture: str):
    """Prehratie zachytenej WS session cez LiveSync (rovnako ako `surebet/fortuna/tests_live.py`) -> (sync, now)."""
    clock = Clock(0.0)
    sync = LiveSync(clock=lambda: clock.t, stale_after=25.0, reconcile_sec=3600.0, sports=("ufo:sprt:0w",))
    if capture == "1310":
        now = 1794481486.3
        sync.on_frame(1794481462.744)
        sync.on_message(TOPIC_FIXTURES, _fixture_body("ws_354.jsonl", FID, True), 1794481462.744)
        sync.on_session_start("s-1310", 1794481469.514)
        sync.on_frame(1794481469.514)
        sync.on_subscribed(FID, 1794481469.771)
        sync.apply_snapshot(FID, load("detail_1xn-0bo.json")["1371"]["body"], 1794481469.80, 1794481469.85)
        for t, destination, body in _messages("ws_1310.jsonl"):
            sync.on_frame(t)
            sync.on_message(destination, body, t)
    else:
        now = 1794481473.0
        for t, destination, body in _messages("ws_354.jsonl"):
            sync.on_frame(t)
            sync.on_message(destination, body, t)
        sync.on_session_start("s-354", 1794481468.0)
        sync.on_frame(1794481468.0)
        sync.on_subscribed(FID, 1794481468.246)
        sync.apply_snapshot(FID, load("detail_1xn-0bo.json")["896"]["body"], 1794481466.175, 1794481466.231)
    clock.t = now
    return sync, now


# ------------------------------------------------------------------ stará vs. nová cesta

def _old_prices(fx: fm.Fixture, markets) -> dict:
    norm = normalize(fx, markets, Diagnostics())
    return {key: {side: price for side, (price, _m, _o) in sides.items()} for key, sides in norm.items() if sides}


def _old_event(fx: fm.Fixture, markets, *, live: bool, league: str | None = None, at: float = CAPTURE_AT,
               score: str | None = None, clock: str | None = None):
    updated = (lambda m, t=at: t) if live else (lambda m: m.received_at)
    return build_event(fx, league, markets, updated, live, Diagnostics(), score=score, clock=clock)


def _event_prices(ev: Event) -> dict:
    return {key: {o: qs[0].price for o, qs in outs.items()} for key, outs in ev.markets.items()}


def _explained_prices(row) -> dict:
    """Kľúče a kurzy jedného zápasu z `bridge.explain` (bez vyradených trhov a bez nedostupných výsledkov).
    Intervalové trhy s jedným kľúčom most zlučuje a spoločný výsledok nesie vyšší kurz – rovnako tu."""
    out = {}
    for m in (row or {}).get("markets", ()):
        if not m["key"] or m["rejection"]:
            continue
        for s in m["selections"]:
            if s[2] and s[4] == OPEN and s[3] is not None:
                sides = out.setdefault(m["key"], {})
                sides[s[2]] = max(s[3], sides.get(s[2], 0.0))
    return out


def _production_prices(fx: fm.Fixture, markets) -> dict | None:
    """Kurzy podľa produkčného zdroja z `main` (`providers/fortuna.py`), ktorý adaptér nahrádza.

    None = produkčný zdroj tento šport vôbec nezbieral. Surové trhy sa skladajú späť z parsovaných
    (pôvodné názvy vrátane nedeliteľných medzier), aby oba pohľady čítali to isté zachytenie."""
    sport = production.SPORTS.get(fx.sport_id or "")
    if sport is None or not fx.home or not fx.away:
        return None
    listed = {"id": fx.id, "_sport": sport, "_start": datetime.fromtimestamp(0, tz=timezone.utc),
              "participants": [{"type": "HOME", "name": fx.home}, {"type": "AWAY", "name": fx.away}]}
    raw = [{"marketTypeName": m.market_type_name, "name": m.raw_name or m.name,
            "outcomes": [{"name": o.raw_name or o.name, "odds": o.raw_odds, "displayType": o.display_type}
                         for o in m.outcomes]} for m in markets]
    ev = production.Fortuna._parse(listed, raw)
    return {} if ev is None else _event_prices(ev)


def _partial(key: str, sides: dict) -> bool:
    """Trh, z ktorého je v ponuke len časť výsledkov (staré cesty ho pre to vynechali celý)."""
    return len(sides) < len(required_outcomes(key, set(sides)) or ())


def equivalence(label: str, fid: str, markets, at: float = CAPTURE_AT, *, live: bool, channel: str = "detail",
                league: str | None = None, sports=None, score: str | None = None, clock: str | None = None):
    """Nová cesta (`mapping` -> dávka -> store -> `bridge.export`) oproti dvom starým nad tým istým záznamom:

    * referenčná vetva (`fortuna.normalize` / `build_event`) – čo vedela pôvodná integrácia,
    * produkčný zdroj z `main` (`providers/fortuna.py`) – čo adaptér v scanneri nahrádza.

    Každý kurz ktorejkoľvek starej cesty musí nová dať rovnako (žiadna strata, žiadna iná cena). Navyše smie
    mať len čiastočne ponúkané trhy alebo kľúče vymenované v `EXPECTED_EXTRA[label]`.
    -> (kľúče novej, trhy, kľúče referenčnej, kľúče produkčnej)
    """
    fx = fixture_for(fid, markets, at)
    old_prices = _old_prices(fx, markets)
    prod_prices = _production_prices(fx, markets)
    sport = mapping.SPORTS.get(fx.sport_id or "")
    old_event = _old_event(fx, markets, live=live, league=league, at=at,
                           score=score if sport in mapping.SCORE_SPORTS else None, clock=clock)
    contract = contract_fixture(fid, markets, at, live=live, channel=channel, league=league, score=score, clock=clock)
    store = OddsStore(clock=lambda: at)
    batch = BatchBuilder("FortunaSK", "live" if live else "prematch", clock=lambda: at).build(
        [Item(contract.id, (label, at), at, lambda: contract)], Health(True, "ok", (), CAPTURE_MAX_AGE))
    applied = store.apply(batch)
    assert applied.status == "applied" and batch_problems(batch) == [], (label, applied, batch_problems(batch))
    assert fixture_problems(contract) == [] and bad_markets(contract) == {}, label
    events, report = bridge.export(store, "FortunaSK", live, at, frozenset(sports) if sports else None)
    new_prices = _explained_prices(bridge.explain(store, "FortunaSK", fid, at))
    for name, prices in (("referenčná", old_prices), ("produkčná", prod_prices or {})):
        lost = {key: (sides, new_prices.get(key)) for key, sides in prices.items() if new_prices.get(key) != sides}
        assert not lost, f"{label}: {name} cesta má kurzy, ktoré nová nedáva rovnako: {lost}"
    extra = {key for key, sides in new_prices.items()
             if key not in old_prices and key not in (prod_prices or {}) and not _partial(key, sides)}
    assert extra == EXPECTED_EXTRA.get(label, set()), f"{label}: nová cesta má nevysvetlené kľúče navyše: {extra}"
    hits = [ev for ev in events if ev.id == f"FortunaSK:{fid}"]
    assert len(hits) == (1 if new_prices else 0), f"{label}: Event nezodpovedá trhom ({len(hits)})"
    assert old_event is None or hits, f"{label}: referenčná cesta Event má, nová nie"
    for ev in hits:
        if old_event is not None:
            assert (ev.sport, ev.league, ev.home, ev.away, ev.start, ev.live, ev.score, ev.clock) == (
                old_event.sport, old_event.league, old_event.home, old_event.away, old_event.start, old_event.live,
                old_event.score, old_event.clock), f"{label}: zápas sa rozchádza"
        assert _event_prices(ev) == new_prices, f"{label}: export a vysvetlenie sa rozchádzajú"
        for key, outs in ev.markets.items():
            for outcome, quotes in outs.items():
                for q in quotes:
                    assert (q.bookmaker, q.ref) == ("FortunaSK", fid), (label, key, outcome)
                    assert q.updated and q.expires == q.updated + CAPTURE_MAX_AGE, (label, key, outcome, q)
    return len(new_prices), len(markets), len(old_prices), None if prod_prices is None else len(prod_prices)


# ------------------------------------------------------------------ mapovanie: pravidlá a bezpečnosť

def _tiny_fixture(sport_id: str | None, fid: str = "f") -> fm.Fixture:
    return fm.Fixture(id=fid, sport_id=sport_id, category_id=None, tournament_id=None, kind="PREMATCH",
                      name="A - B", participants=(), start_ms=0, status="ACTIVE", has_markets=True,
                      total_market_count=1, sport_seo=None, category_seo=None, tournament_seo=None, seo=None,
                      features=(), market_type_ids=(), sportradar_ids=(), received_at=CAPTURE_AT, source=fm.REST)


def _parsed_market(name: str, outcomes, *, sport_id: str | None = "ufo:sprt:00",
                   mtype: str = "ufo:mtyp:xx-00", variant: str = "STANDARD"):
    """Jeden syntetický trh tvarom ako z Fortuny (+ zápas so športom) cez skutočný parser."""
    raw = {"id": "ufo:mkt:f-1", "fixtureId": "f", "marketTypeId": mtype, "name": name, "variant": variant,
           "outcomes": [{"id": f"ufo:opt:f-1-{i}", "name": n, "odds": price, "displayType": "OPEN"}
                         for i, (n, price) in enumerate(outcomes)]}
    markets, issues = parse_markets([raw], fm.REST, "overview", CAPTURE_AT)
    assert len(markets) == 1 and issues.invalid_markets == 0 and issues.invalid_outcomes == 0
    return _tiny_fixture(sport_id), markets[0]


def _key(fixture: fm.Fixture, market: fm.Market) -> str | None:
    """Kľúč scannera pre jeden trh (None = bez významu alebo ho scanner neporovnáva)."""
    contract = mapping.market(fixture, market, confirmed_at=CAPTURE_AT, max_age=CAPTURE_MAX_AGE)
    if contract.semantics is None:
        return None
    key, _why = engine_market(mapping.SPORTS.get(fixture.sport_id or ""), contract.semantics)
    return key


def test_mapping_name_rules_per_sport():
    """Názvy trhov sa mapujú len pre overené športy (mirror starého testu legacy pravidiel)."""
    assert _key(*_parsed_market("Výsledok zápasu", [("1", 2.0), ("0", 3.2), ("2", 3.9)])) == "h2h"
    # futbalový 2-cestný „Víťaz zápasu“ (postup/predĺženie) NIE je 1X2 a hádzaná nemá pravidlá
    assert _key(*_parsed_market("Víťaz zápasu", [("1", 1.5), ("2", 2.6)])) is None
    assert _key(*_parsed_market("Výsledok zápasu", [("1", 2.0), ("0", 3.2), ("2", 3.9)],
                                sport_id="ufo:sprt:0y")) is None
    assert _key(*_parsed_market("Víťaz zápasu", [("1", 1.5), ("2", 2.6)], sport_id="ufo:sprt:0x")) == "h2h"
    assert _key(*_parsed_market("Výsledok zápasu", [("1", 1.6), ("0", 12.0), ("2", 2.4)],
                                sport_id="ufo:sprt:0i")) == "h2h_regtime"
    assert _key(*_parsed_market("Víťaz zápasu (vrátane predĺženia)", [("1", 1.5), ("2", 2.6)],
                                sport_id="ufo:sprt:0i")) == "h2h"
    # typové ID trhu je dôveryhodné nezávisle od športu zápasu (rovnako ako stará cesta `normalize`);
    # nezmyselnú kombináciu (napr. hokejové ID u futbalu) vyradí až `semantics.engine_market`
    assert _key(*_parsed_market("Výsledok zápasu", [("1", 1.6), ("0", 4.2), ("2", 3.4)],
                                mtype="ufo:mtyp:0w-00")) == "h2h"
    assert _key(*_parsed_market("Počet gólov do rozhodnutia 6.5", [("Viac ako 6.5", 1.78), ("Menej ako 6.5", 1.86)],
                                sport_id="ufo:sprt:0w", mtype="ufo:mtyp:0w-0f")) == "totals_6.5"
    # eHokej (iný šport, vlastné typy trhov) sa nemapuje ani podľa názvu
    body = load("overview_live.json")["ufo:mtch:1xn-2g0"]
    markets, _ = parse_markets(body, fm.REST, "overview", CAPTURE_AT)
    eh = listed_fixture("ufo:mtch:1xn-2g0")
    assert len(markets) == 3
    assert [mapping.market(eh, m, confirmed_at=CAPTURE_AT, max_age=CAPTURE_MAX_AGE).semantics for m in markets] ==         [None, None, None]

def _teams(fixture: fm.Fixture, home: str = "Turecko U20", away: str = "Belgicko U20") -> fm.Fixture:
    return replace(fixture, participants=(fm.Participant("h", home, "HOME"), fm.Participant("a", away, "AWAY")))


def _typed(name: str, outcomes, mtype: str, type_name: str | None = None, group: str | None = None, **kw):
    fixture, market = _parsed_market(name, outcomes, mtype=mtype, **kw)
    market = replace(market, market_type_name=type_name or name)
    return _teams(fixture), replace(market, synthetic_group_key=group) if group is not None else market


def test_mapping_production_rules_fail_closed():
    """Pravidlá prenesené z produkčného `providers/fortuna.py`: správny kľúč pri presnom tvare, inak bez významu."""
    assert _key(*_typed("Každý z tímov dá gól", [("Áno", 1.8), ("Nie", 1.9)], "ufo:mtyp:00-1c")) == "btts"
    assert _key(*_typed("Každý z tímov dá gól", [("Áno", 1.8), ("Možno", 1.9)], "ufo:mtyp:00-1c")) is None
    assert _key(*_typed("Výsledok 1. polčasu", [("1", 2.8), ("0", 2.1), ("2", 4.0)], "ufo:mtyp:00-2d")) == "1h_h2h"
    assert _key(*_typed("Počet gólov v 1. polčase 1.5", [("Viac ako 1.5", 2.6), ("Menej ako 1.5", 1.5)],
                        "ufo:mtyp:00-2i")) == "1h_totals_1.5"
    # tímové góly: názov typu musí sedieť s tímom zápasu, inak by sa domáci a hostia mohli zameniť
    over_under = [("Viac ako 1.5", 1.9), ("Menej ako 1.5", 1.9)]
    assert _key(*_typed("Turecko U20 počet gólov 1.5", over_under, "ufo:mtyp:00-10",
                        "Turecko U20 počet gólov")) == "home_totals_1.5"
    assert _key(*_typed("Belgicko U20 počet gólov 1.5", over_under, "ufo:mtyp:00-13",
                        "Belgicko U20 počet gólov")) == "away_totals_1.5"
    assert _key(*_typed("Belgicko U20 počet gólov 1.5", over_under, "ufo:mtyp:00-10",
                        "Belgicko U20 počet gólov")) is None
    # handicap: domáci podľa presného mena tímu, čiara z názvu trhu musí sedieť so stranou domácich
    hcp = [("Turecko U20 (-1)", 2.1), ("Belgicko U20 (+1)", 1.7)]
    # celá čiara môže skončiť vrátením: kľúč áno, ale samostatne sa nepočíta (iba konzervatívny pár čiar)
    assert _key(*_typed("Handicap -1", hcp, "ufo:mtyp:00-0b", "Handicap")) == "ah_-1.0"
    assert required_outcomes("ah_-1.0", {"home": [], "away": []}) is None
    hcp = [("Turecko U20 (-1.5)", 2.9), ("Belgicko U20 (+1.5)", 1.4)]
    assert _key(*_typed("Handicap -1.5", hcp, "ufo:mtyp:00-0b", "Handicap")) == "ah_-1.5"
    assert _key(*_typed("Handicap +1.5", hcp, "ufo:mtyp:00-0b", "Handicap")) is None    # názov ≠ strana domácich
    assert _key(*_typed("Handicap -1.5", [("Turecko (-1.5)", 2.9), ("Belgicko (+1.5)", 1.4)],
                        "ufo:mtyp:00-0b", "Handicap")) is None                         # iné mená tímov
    assert _key(*_typed("Handicap -1.5", [("Turecko U20 (-1.5)", 2.9), ("Belgicko U20 (-1.5)", 1.4)],
                        "ufo:mtyp:00-0b", "Handicap")) is None                         # strany nie sú zrkadlové
    # hokejové handicapy: 0w-04 = riadny čas (group bez incl.), 0w-0e = vrátane predĺženia;
    # tvar výsledkov 1/2 (±x), čiara domáceho z params
    fixture, market = _typed("Handicap v zápase 1.5", [("1 (+1.5)", 1.3), ("2 (-1.5)", 3.4)],
                             "ufo:mtyp:0w-04", sport_id="ufo:sprt:0w")
    contract = mapping.market(fixture, market, confirmed_at=CAPTURE_AT, max_age=CAPTURE_MAX_AGE)
    assert contract.semantics == Semantics(HANDICAP, 2, MATCH, REGULATION, "goals", 1.5), contract.semantics
    fixture, market = _typed("Handicap do rozhodnutia 1.5", [("1 (+1.5)", 1.3), ("2 (-1.5)", 3.4)],
                             "ufo:mtyp:0w-0e", sport_id="ufo:sprt:0w")
    contract = mapping.market(fixture, market, confirmed_at=CAPTURE_AT, max_age=CAPTURE_MAX_AGE)
    assert contract.semantics == Semantics(HANDICAP, 2, MATCH, OVERTIME, "goals", 1.5), contract.semantics
    # volejbal (bez záznamu): neznámy tvar výsledkov sa nehádže na kľúč
    assert _key(*_typed("Víťaz 1. setu", [("1", 1.7), ("2", 2.1)], "ufo:mtyp:0m-77",
                        sport_id="ufo:sprt:0m")) == "set1_h2h"
    assert _key(*_typed("Víťaz 1. setu", [("1", 1.7), ("X", 9.0), ("2", 2.1)], "ufo:mtyp:0m-77",
                        sport_id="ufo:sprt:0m")) is None


def test_mapping_new_half_period_and_euro_rules():
    """Nové rodiny: polčasy 2./tretiny, európsky handicap, tímové góly – pozitívne aj mutačné prípady."""
    # 2. polčas: výsledok (1/0/2) a súčty (Viac/Menej ako)
    assert _key(*_typed("Výsledok 2. polčasu", [("1", 3.4), ("0", 2.95), ("2", 2.25)], "ufo:mtyp:00-2w",
                        group="2nd_half")) == "2h_h2h"
    assert _key(*_typed("Výsledok 2. polčasu", [("1", 3.4), ("0", 2.95), ("2", 2.25)], "ufo:mtyp:00-2w",
                        group=None)) == "2h_h2h"                                     # chýbajúci syntheticGroupKey
    assert _key(*_typed("Výsledok 2. polčasu", [("1", 3.4), ("0", 2.95)], "ufo:mtyp:00-2w",
                        group="2nd_half")) is None                                  # chýbajúci výsledok
    assert _key(*_typed("Výsledok 2. polčasu", [("1", 3.4), ("0", 2.95), ("2", 2.25)], "ufo:mtyp:00-2w",
                        group="2nd_period")) is None                                 # zlá tretina
    # 00-04 („Dvojitá šanca“ = 1. polčas alebo zápas, 1/0/2) nesmie byť mylne klasifikovaná ako dc – musí ostať
    # bez sémantiky; 00-2m (1. polčas nepárny/párny) má kanonický význam odd_even pre 1. polčas (Nepárny=odd, Párny=even).
    fx_04, m_04 = _typed("Dvojitá šanca", [("1", 2.55), ("0", 1.97), ("2", 1.67)], "ufo:mtyp:00-04",
                         "Dvojitá šanca", group="half_time_or_full_time")
    assert mapping.classify(fx_04, m_04)[0] is None
    fx_2m, m_2m = _typed("1.polčas: súčet gólov", [("Nepárny", 1.98), ("Párny", 1.77)], "ufo:mtyp:00-2m",
                         "1. polčas: súčet gólov", group="1st_half:_odd/even_goals")
    sem_2m, roles_2m, note_2m = mapping.classify(fx_2m, m_2m)
    assert sem_2m == Semantics("odd_even", 2, "half1", REGULATION, "goals") and note_2m is None
    assert {o.name: roles_2m[o.id] for o in m_2m.outcomes} == {"Nepárny": "odd", "Párny": "even"}
    rec_014 = dict(recorded())["detail_1xn-014.json.gz"][0]
    m_04_rec = [m for m in rec_014.markets if m.type_id == "ufo:mtyp:00-04"]
    m_2m_rec = [m for m in rec_014.markets if m.type_id == "ufo:mtyp:00-2m"]
    assert m_04_rec and all(m.semantics is None for m in m_04_rec)
    assert len(m_2m_rec) == 1 and m_2m_rec[0].semantics == Semantics("odd_even", 2, "half1", REGULATION, "goals")
    assert {s.name: s.role for s in m_2m_rec[0].selections} == {"Nepárny": "odd", "Párny": "even"}
    assert _key(*_typed("Počet gólov v 2. polčase 1.5", [("Viac ako 1.5", 1.67), ("Menej ako 1.5", 2.08)],
                        "ufo:mtyp:00-3b", group="2nd_half_total_goals/2nd_half_asian_total_goals")) == "2h_totals_1.5"
    assert _key(*_typed("Počet gólov v 2. polčase 1.5", [("Viac ako 1.5", 1.67), ("Menej ako 1.5", 2.08)],
                        "ufo:mtyp:00-3b", group="total_goals_/_asian_total_goals")) is None
    # európsky handicap 0:1 -> home line -1 (dôkaz: cena '2' = X2 dvojtip)
    assert _key(*_typed("Zápas: handicap 0:1", [("1", 6.8), ("0", 5.4), ("2", 1.32)], "ufo:mtyp:00-61",
                        "Handicap v zápase 0:1")) == "eh_-1.0"
    assert _key(*_typed("Zápas: handicap 2:0", [("1", 1.32), ("0", 5.8), ("2", 6.4)], "ufo:mtyp:00-61",
                        "Handicap v zápase 2:0")) == "eh_+2.0"
    assert _key(*_typed("Zápas: handicap 0:1", [("1", 6.8), ("0", 5.4)], "ufo:mtyp:00-61",
                        "Handicap v zápase 0:1")) is None                            # chýbajúca strana
    assert _key(*_typed("Zápas: handicap 0:1 vo bonusu", [("1", 6.8), ("0", 5.4), ("2", 1.32)],
                        "ufo:mtyp:00-61", "Handicap v zápase 0:1 vo bonusu")) is None # rozmer nesedí
    # polčasové handicapy (1/2 +/-x)
    assert _key(*_typed("1.polčas: handicap", [("1 (+0.5)", 1.53), ("2 (-0.5)", 2.35)], "ufo:mtyp:00-2h",
                        group="1st_half_handicap")) == "1h_ah_+0.5"
    assert _key(*_typed("1.polčas: handicap", [("1 (+0.5)", 1.53), ("2 (-0.5)", 2.35)], "ufo:mtyp:00-2h",
                        group="1st_half")) is None
    assert _key(*_typed("2.polčas: handicap", [("1 (+1)", 1.22), ("2 (-1)", 3.55)], "ufo:mtyp:00-37",
                        group="2nd_half_handicap")) == "2h_ah_+1.0"
    assert _key(*_typed("1.polčas: handicap", [("1 (+1)", 1.22), ("2 (-1)", 3.55)], "ufo:mtyp:00-2h",
                        group="1st_half_handicap")) == "1h_ah_+1.0"
    # polčasové BTTS
    assert _key(*_typed("1. polčas: oba tímy dajú gól", [("Áno", 1.8), ("Nie", 1.9)], "ufo:mtyp:00-2n",
                        group="both_teams_to_score_in_1st_half")) == "1h_btts"
    assert _key(*_typed("1. polčas: oba tímy dajú gól", [("Áno", 1.8), ("Nie", 1.9)], "ufo:mtyp:00-2n",
                        group="both_teams_to_score_in_2nd_half")) is None             # iný polčas
    assert _key(*_typed("2. polčas: oba tímy dajú gól", [("Áno", 1.8), ("Nie", 1.9)], "ufo:mtyp:00-3g",
                        group="both_teams_to_score_in_2nd_half")) == "2h_btts"
    # tímové góly v polčase (tím v názve typu, prefix polčase)
    over = [("Viac ako 1.5", 1.9), ("Menej ako 1.5", 1.9)]
    assert _key(*_typed("1.poločas: Turecko U20 počet gólov 1.5", over, "ufo:mtyp:00-2j",
                        "1. polčas: Turecko U20 počet gólov")) == "home_1h_totals_1.5"
    assert _key(*_typed("2.poločas: Belgicko U20 počet gólov 1.5", over, "ufo:mtyp:00-3d",
                        "2. polčas: Belgicko U20 počet gólov")) == "away_2h_totals_1.5"
    assert _key(*_typed("2.poločas: Belgicko U20 počet gólov 1.5", over, "ufo:mtyp:00-3d",
                        "1. polčas: Belgicko U20 počet gólov")) is None                # zlý polčas v názve
    assert _key(*_typed("2.poločas: Belgicko U20 počet gólov 1.5", over, "ufo:mtyp:00-3d",
                        "2. polčas: Turecko U20 počet gólov")) is None                 # zlý tím
    # tretiny: 1X2 / BTTS / súčty / tímové góly / handicap (obdobie z group)
    assert _key(*_typed("Výsledok 3. tretiny", [("1", 3.9), ("0", 3.6), ("2", 1.83)], "ufo:mtyp:0w-0j",
                        group="3rd_period", sport_id="ufo:sprt:0w")) == "p3_h2h"
    assert _key(*_typed("Výsledok 1. tretiny", [("1", 4.0), ("0", 2.85), ("2", 2.05)], "ufo:mtyp:0w-0j",
                        group="1st_period", sport_id="ufo:sprt:0w")) == "p1_h2h"
    assert _key(*_typed("Výsledok 1. tretiny", [("1", 4.0), ("0", 2.85)], "ufo:mtyp:0w-0j",
                        group="1st_period", sport_id="ufo:sprt:0w")) is None
    assert _key(*_typed("Každý z tímov dá gól v 3. tretine", [("Áno", 2.15), ("Nie", 1.63)],
                        "ufo:mtyp:0w-0o", group="3rd_period_-_both_teams_to_score", sport_id="ufo:sprt:0w")) == "p3_btts"
    assert _key(*_typed("Počet gólov v 2. tretine 2", [("Viac ako 2", 1.86), ("Menej ako 2", 1.78)],
                        "ufo:mtyp:0w-0l", group="2nd_period_-_total_goals", sport_id="ufo:sprt:0w")) == "p2_totals_2.0"
    assert _key(*_typed("Počet gólov v 2. tretine 2", [("Viac ako 2", 1.86), ("Menej ako 2", 1.78)],
                        "ufo:mtyp:0w-0l", group="total_goals", sport_id="ufo:sprt:0w")) is None
    def _ah(*a, **k):
        fx, m = _typed(*a, **k)
        return _teams(fx, "Anyang Halla", "Yokohama Grits"), m
    assert _key(*_ah("Anyang Halla: počet gólov 2. tretine 1.5", over, "ufo:mtyp:0w-0m",
                        "Anyang Halla počet gólov v 2. tretine", group="2nd_period__anyang_halla_total_goals", sport_id="ufo:sprt:0w")) == "home_p2_totals_1.5"
    assert _key(*_ah("Anyang Halla: počet gólov 2. tretine 1.5", over, "ufo:mtyp:0w-0m",
                        "Anyang Halla počet gólov v 1. tretine", group="1st_period__anyang_halla_total_goals", sport_id="ufo:sprt:0w")) == "home_p1_totals_1.5"
    assert _key(*_ah("Yokohama Grits: počet gólov 2. tretine 1.5", over, "ufo:mtyp:0w-0n",
                        "Yokohama Grits: počet gólov v 2. tretine", group="2nd_period__yokohama_grits_total_goals", sport_id="ufo:sprt:0w")) == "away_p2_totals_1.5"
    # zápasové tímové góly riadny čas / do rozhodnutia (OT)
    assert _key(*_ah("Anyang Halla: počet gólov v zápase 3.5", [("Viac ako 3.5", 1.54), ("Menej ako 3.5", 2.18)],
                        "ufo:mtyp:0w-06", "Anyang Halla počet gólov v zápase", sport_id="ufo:sprt:0w")) == "home_rt_totals_3.5"
    assert _key(*_ah("Anyang Halla: počet gólov do rozhodnutia 3.5", [("Viac ako 3.5", 1.44), ("Menej ako 3.5", 2.38)],
                        "ufo:mtyp:0w-0g", "Anyang Halla počet gólov do rozhodnutia", sport_id="ufo:sprt:0w")) == "home_totals_3.5"
    assert _key(*_ah("Yokohama Grits počet gólov do rozhodnutia 2.5", [("Viac ako 2.5", 2.1), ("Menej ako 2.5", 1.58)],
                        "ufo:mtyp:0w-0h", "Yokohama Grits počet gólov do rozhodnutia", sport_id="ufo:sprt:0w")) == "away_totals_2.5"
    assert _key(*_ah("Yokohama Grits počet gólov do rozhodnutia 2.5", [("Viac ako 2.5", 2.1), ("Menej ako 2.5", 1.58)],
                        "ufo:mtyp:0w-0h", "Yokohama Grits počet gólov v zápase", sport_id="ufo:sprt:0w")) is None   # rozsah sa líši
    assert _key(*_ah("Anyang Halla: počet gólov v zápase 3.5", [("Viac ako 3.5", 1.54), ("Menej ako 3.5", 2.18)],
                        "ufo:mtyp:0w-0g", "Anyang Halla počet gólov v zápase", sport_id="ufo:sprt:0w")) is None     # predĺženie vs riadny čas
    assert _key(*_ah("Carolina Hurricanes počet gólov v zápase 2.5", [("Viac ako 2.5", 1.26), ("Menej ako 2.5", 3.65)],
                        "ufo:mtyp:0w-08", "Carolina Hurricanes počet gólov v zápase", sport_id="ufo:sprt:0w")) is None   # tím nie je účastník
    # hokejový handicap rozsah (group)
    assert _key(*_typed("Handicap v zápase -2", [("1 (-2)", 2.1), ("2 (+2)", 1.58)],
                        "ufo:mtyp:0w-04", group="match:_handicap", sport_id="ufo:sprt:0w")) == "rt_ah_-2.0"
    assert _key(*_typed("Handicap do rozhodnutia 1.5", [("1 (+1.5)", 2.0), ("2 (-1.5)", 1.78)],
                        "ufo:mtyp:0w-0e", group="handicap(incl._ot_and_decisive_so)", sport_id="ufo:sprt:0w")) == "ah_+1.5"
    assert _key(*_typed("Handicap v zápase 1.5", [("1 (+1.5)", 2.0), ("2 (-1.5)", 1.78)],
                        "ufo:mtyp:0w-0e", group="match:_handicap", sport_id="ufo:sprt:0w")) is None   # zásah rozsahu


def test_mapping_hockey_match_btts():
    """Hokej „Každý z tímov dá gól v zápase“ (0w-0b) = riadny čas: group bez „(incl._ot…)“, § 14.11.

    Pozitívny prípad je skutočný zachytený trh (`detail_1xn-022`), zvyšok sú mutácie (iná tretina, iná
    sada výsledkov, iné hláskovanie, eHokej). Trh vrátane predĺženia musí mať iný kľúč než riadny čas –
    zámena rozsahu sa nesmie dať „opraviť“ čítaním kľúča."""
    markets, _ = parse_markets(load("detail_1xn-022.json"), fm.REST, "detail", CAPTURE_AT)
    fixture = fixture_for("ufo:mtch:1xn-022", markets)
    real = next(m for m in markets if m.market_type_id == "ufo:mtyp:0w-0b")
    contract = mapping.market(fixture, real, confirmed_at=CAPTURE_AT, max_age=CAPTURE_MAX_AGE)
    assert contract.semantics == Semantics(BTTS, 2, MATCH, REGULATION), contract.semantics
    assert {s.name: s.role for s in contract.selections} == {"Áno": "yes", "Nie": "no"}
    assert engine_market("icehockey", contract.semantics)[0] == "rt_btts"       # riadny čas
    assert required_outcomes("rt_btts", {"yes": [], "no": []}) == ("yes", "no")  # dá sa počítať samo
    # predĺženie = iný kľúč; hokejový trh „do rozhodnutia“ nesie iný rozsah
    assert engine_market("icehockey", replace(contract.semantics, scope=OVERTIME))[0] == "btts"
    assert engine_market("soccer", contract.semantics)[0] == "btts"             # futbal bez predĺženia

    def key(outcomes=(("Áno", 1.08), ("Nie", 7.0)), group="both_teams_to_score", mtype="ufo:mtyp:0w-0b",
            sport_id="ufo:sprt:0w"):
        return _key(*_typed("Každý z tímov dá gól", list(outcomes), mtype, sport_id=sport_id, group=group))

    assert key() == "rt_btts"
    assert key(group="2nd_period_-_both_teams_to_score") is None         # tretinový trh nie je zápas
    assert key(group="both_teams_to_score(incl._ot_and_decisive_so)") is None
    assert key(outcomes=(("Áno", 1.08), ("Nie", 7.0), ("Možno", 9.0))) is None    # iná sada výsledkov
    assert key(outcomes=(("Áno", 1.08), ("Áno", 7.0))) is None                    # duplicitná rola
    assert key(outcomes=(("Ano", 1.08), ("Nie", 7.0))) is None                     # iné hláskovanie (fail closed)
    assert key(outcomes=(("1", 1.08), ("0", 7.0), ("2", 15.0))) is None           # 1X2 nie je „oba dajú gól“
    assert key(sport_id="ufo:sprt:35") is None                                    # eHokej sa neporovnáva
    # to isté hláskovanie ako futbalový typ 00-1c dá pri futbale futbalový kľúč (rozsah nesie šport)
    assert key(mtype="ufo:mtyp:00-1c", sport_id="ufo:sprt:00") == "btts"


def test_mapping_hockey_period_handicap():
    """Hokejový handicap tretiny (0w-0r) = handicap TRETINY, nie zápasu (chyba nájdená 26. 11. 2026).

    `SIDE_HANDICAP` prehliadal `syntheticGroupKey`, takže „2. Period - Handicap“ (1 (+1.5) / 2 (−1.5),
    group `2nd_period_-_handicap`, detail_1xn-0bo) vychádzal ako handicap celého zápasu v riadnom čase:
    kurz tretiny by sa porovnal s handicapom zápasu (falošný surebet) a pri zhode čiary s trhom 0w-04
    by most vyradil oba trhy ako `duplicate_key`."""
    markets, at = detail_markets("1371")
    fixture = live_fixture(FID)
    real = next(m for m in markets if m.market_type_id == "ufo:mtyp:0w-0r")
    contract = mapping.market(fixture, real, confirmed_at=at, max_age=CAPTURE_MAX_AGE)
    assert contract.semantics == Semantics(HANDICAP, 2, "period2", REGULATION, "goals", 1.5), contract.semantics
    assert {s.name: s.role for s in contract.selections} == {"2 (-1.5)": "away", "1 (+1.5)": "home"}
    assert engine_market("icehockey", contract.semantics)[0] == "p2_ah_+1.5"
    # iný kľúč ako handicap celého zápasu s tou istou čiarou (0w-04 = riadny čas zápasu)
    assert engine_market("icehockey", replace(contract.semantics, period=MATCH))[0] == "rt_ah_+1.5"

    def mapped(group):
        return mapping.market(fixture, replace(real, synthetic_group_key=group), confirmed_at=at,
                              max_age=CAPTURE_MAX_AGE)

    assert mapped("1st_period_-_handicap").semantics.period == "period1"
    assert engine_market("icehockey", mapped("3rd_period_-_handicap").semantics)[0] == "p3_ah_+1.5"
    for group in ("match:_handicap", None, "handicap"):
        out = mapped(group)
        assert out.semantics is None and "obdobie" in out.note, (group, out.semantics, out.note)


def test_mapping_interval_dnb_dc_rules():
    """Intervaly (multigóly, presné góly, víťazný náskok), DNB/dvojtip polčasov a tretín, hokejové DNB."""
    def mapped(*a, **k):
        fixture, market = _typed(*a, **k)
        _sem, roles, _why = mapping.classify(fixture, market)
        return _key(fixture, market), {o.name: roles.get(o.id) for o in market.outcomes}
    goals = [("Bez gólu", 9.0), ("1-3", 1.9), ("4+", 3.0), ("2-5", 1.5)]
    assert mapped("Multigóly", goals, "ufo:mtyp:00-24", group="multigoals") == (
        "range", {"Bez gólu": "0:0", "1-3": "1:3", "4+": "4:", "2-5": "2:5"})
    assert mapped("Multigóly", goals + [("Iný", 5.0)], "ufo:mtyp:00-24", group="multigoals")[0] is None
    assert mapped("Multigóly", [("1-3", 1.9), ("1 - 3", 1.9)], "ufo:mtyp:00-24", group="multigoals")[0] is None
    assert mapped("1. poločas: multigóly", goals, "ufo:mtyp:00-29", group="1st_half:_multigoals")[0] == "1h_range"
    assert mapped("1. poločas: multigóly", goals, "ufo:mtyp:00-29", group="multigoals")[0] is None
    # tímové multigóly: tím z názvu typu musí presne sedieť so stranou
    assert mapped("Turecko U20 multigóly", goals, "ufo:mtyp:00-25")[0] == "home_range"
    assert mapped("Belgicko U20 multigóly", goals, "ufo:mtyp:00-25")[0] is None
    assert mapped("Belgicko U20 multigóly", goals, "ufo:mtyp:00-27")[0] == "away_range"
    # víťazný náskok: 1. tím = domáci, 2. tím = hostia (rozdiel domáci − hostia)
    margin = [("0", 3.2), ("1.tím o 1", 4.0), ("1.tím o 3+", 9.0), ("2.tím o 2", 8.0)]
    assert mapped("Víťazný náskok", margin, "ufo:mtyp:00-09", group="winning_margin") == (
        "margin", {"0": "0:0", "1.tím o 1": "1:1", "1.tím o 3+": "3:", "2.tím o 2": "-2:-2"})
    assert mapped("Víťazný náskok", margin + [("1.tím o 1-2", 3.0)], "ufo:mtyp:00-09",
                  group="winning_margin")[0] is None
    assert mapped("Víťazný náskok v zápase", [("0", 4.0), ("1 o 2", 6.0), ("2 o 3 a viac", 9.0)],
                  "ufo:mtyp:0w-03", group="winning_margin", sport_id="ufo:sprt:0w") == (
        "rt_margin", {"0": "0:0", "1 o 2": "2:2", "2 o 3 a viac": ":-3"})
    # hokej: stávka bez remízy v riadnom čase; skupina s predĺžením nesmie prejsť
    assert mapped("Výsledok zápasu bez remízy", [("1", 1.5), ("2", 2.6)], "ufo:mtyp:0w-02",
                  group="draw_no_bet", sport_id="ufo:sprt:0w")[0] == "dnb"
    assert mapped("Výsledok zápasu bez remízy", [("1", 1.5), ("2", 2.6)], "ufo:mtyp:0w-02",
                  group="draw_no_bet(incl._ot_and_decisive_so)", sport_id="ufo:sprt:0w")[0] is None
    # dvojtip/bez remízy úsekov: obdobie zo skupiny
    dc = [("10", 1.3), ("02", 1.6), ("12", 1.4)]
    assert mapped("Výsledok 2. tretiny - dvojtip", dc, "ufo:mtyp:0w-0t", group="2nd_period_-_double_chance",
                  sport_id="ufo:sprt:0w")[0] == "p2_dc"
    assert mapped("Výsledok 2. tretiny - dvojtip", dc, "ufo:mtyp:0w-0t", group="double_chance",
                  sport_id="ufo:sprt:0w")[0] is None
    assert mapped("1. polčas bez remízy", [("1", 1.9), ("2", 2.1)], "ufo:mtyp:00-2g",
                  group="1st_half:_draw_no_bet")[0] == "1h_dnb"
    assert mapped("Výsledok 1. polčasu - dvojtip", dc, "ufo:mtyp:00-2f",
                  group="2nd_half_-_double_chance")[0] is None


def test_mapping_combo_rules():
    """Kombinované trhy: správny kľúč a roly pri presnom tvare výsledkov, fail closed pri mutáciách."""
    def mapped(*a, **k):
        fixture, market = _typed(*a, **k)
        _sem, roles, _why = mapping.classify(fixture, market)
        return _key(fixture, market), {o.name: roles.get(o.id) for o in market.outcomes}

    # futbal: výsledok × počet gólov (čiara z výsledkov; '+/-' = viac/menej)
    key, roles = mapped("Výsledok zápasu a počet gólov v zápase 3.5",
                        [("1/+ 3.5", 7.2), ("1/- 3.5", 5.0), ("0/+ 3.5", 8.6), ("0/- 3.5", 6.0),
                         ("2/+ 3.5", 3.7), ("2/- 3.5", 3.25)], "ufo:mtyp:00-1l",
                        "Výsledok zápasu a počet gólov v zápase", group="match_result/total_goals")
    assert key == "x:h2h&totals_3.5"
    assert roles == {"1/+ 3.5": "home+over", "1/- 3.5": "home+under", "0/+ 3.5": "draw+over",
                     "0/- 3.5": "draw+under", "2/+ 3.5": "away+over", "2/- 3.5": "away+under"}
    # hokej: X namiesto 0 pre remízu; riadny čas oboch častí
    key, roles = mapped("Výsledok zápasu a počet gólov v zápase 5.5",
                        [("1/+ 5.5", 6.8), ("1/- 5.5", 11.0), ("X/+ 5.5", 7.2), ("X/- 5.5", 9.4),
                         ("2/+ 5.5", 2.11), ("2/- 5.5", 4.2)], "ufo:mtyp:0w-0c",
                        "Výsledok zápasu a počet gólov v zápase", group="match_result/total_goals",
                        sport_id="ufo:sprt:0w")
    assert key == "x:h2h_regtime&rt_totals_5.5" and roles["X/+ 5.5"] == "draw+over"
    # 2. polčas: výsledok/počet gólov – čiara z názvu trhu, výsledky bez nej
    key, roles = mapped("2.polčas: výsledok/počet gólov 1.5",
                        [("1/+", 5.6), ("1/-", 6.8), ("0/+", 5.2), ("0/-", 5.4),
                         ("2/+", 3.4), ("2/-", 5.2)], "ufo:mtyp:00-20")
    assert key == "x:2h_h2h&2h_totals_1.5" and roles["0/+"] == "draw+over"
    # výsledok × oba tímy dajú gól: obe hláskovania Áno/Ano = áno
    key, roles = mapped("Zápas/oba tímy dajú gól",
                        [("1/Áno", 4.8), ("1/Nie", 7.6), ("0/Áno", 4.3), ("0/Nie", 21.0),
                         ("2/Ano", 2.95), ("2/Nie", 4.1)], "ufo:mtyp:00-1j",
                        group="match/both_teams_to_score")
    assert key == "x:h2h&btts" and roles["2/Ano"] == "away+yes" and roles["1/Áno"] == "home+yes"
    # 1. polčas: výsledok/oba tímy dajú gól
    assert mapped("1.polčas: výsledok/oba tímy dajú gól",
                  [("1/Ano", 15.0), ("1/Nie", 4.3), ("0/Ano", 5.8), ("0/Nie", 3.65),
                   ("2/Ano", 10.0), ("2/Nie", 2.8)], "ufo:mtyp:00-2q",
                  group="1st_half_result/both_teams_to_score_in_1st_half")[0] == "x:1h_h2h&1h_btts"
    # oba tímy dajú gól/počet gólov: kanonicky totály PRED btts -> „over+yes“
    key, roles = mapped("Oba tímy dajú gól/počet gólov 2.5",
                        [("Áno/+ 2.5", 1.64), ("Áno/- 2.5", 8.2), ("Nie/+ 2.5", 8.4),
                         ("Nie/- 2.5", 3.4)], "ufo:mtyp:00-1k")
    assert key == "x:totals_2.5&btts" and roles["Áno/+ 2.5"] == "over+yes"
    # 1. polčas/2. polčas oba tímy dajú gól: „Nie/Áno“ = 1. polčas nie
    key, roles = mapped("1.polčas/2.polčas Oba tímy dajú gól",
                        [("Áno/Áno", 8.0), ("Áno/Nie", 4.6), ("Nie/Áno", 3.15), ("Nie/Nie", 1.86)],
                        "ufo:mtyp:00-26", group="1st_half/2nd_half_both_teams_to_score")
    assert key == "x:1h_btts&2h_btts" and roles["Nie/Áno"] == "no+yes"
    # výsledok 1. polčasu a výsledok zápasu: „2/0“ = hosťia v polčase, remíza v zápase
    key, roles = mapped("Výsledok 1. polčasu a výsledok zápasu",
                        [("0/0", 6.8), ("0/1", 8.4), ("0/2", 5.6), ("1/0", 15.0), ("1/1", 5.4),
                         ("1/2", 22.0), ("2/0", 14.0), ("2/1", 30.0), ("2/2", 2.85)],
                        "ufo:mtyp:00-1n", group="1st_half/match")
    assert key == "x:1h_h2h&h2h" and roles["2/0"] == "away+draw"
    # Polčas pod 0.5 gólu znamená 0:0; zo súčinu 18 kombinácií je možných iba 12.
    key, roles = mapped("Polčas/zápas a 1.polčas počet gólov 0.5",
                        [("1/0 a +0.5", 14.0), ("1/1 a +0.5", 5.2), ("1/2 a +0.5", 21.0),
                         ("0/0 a +0.5", 17.0), ("0/0 a -0.5", 10.0), ("0/1 a +0.5", 21.0),
                         ("0/1 a -0.5", 13.0), ("0/2 a +0.5", 14.0), ("0/2 a -0.5", 8.6),
                         ("2/0 a +0.5", 14.0), ("2/1 a +0.5", 30.0), ("2/2 a +0.5", 2.8)],
                        "ufo:mtyp:00-2v", group="1st_half/match_&_1st_half_total_goals")
    assert key == "x:1h_h2h&h2h&1h_totals_0.5" and roles["0/2 a -0.5"] == "draw+away+under"
    sides = {"1": "home", "0": "draw", "2": "away"}
    expected = {f"{a}/{b} a +0.5": f"{half}+{full}+over"
                for a, half in sides.items() for b, full in sides.items()}
    expected.update({f"0/{b} a -0.5": f"draw+{full}+under" for b, full in sides.items()})
    assert roles == expected
    required = required_outcomes(key, {}, sport="soccer")
    assert len(required) == 12 and set(required) == set(expected.values())

    # --- negatives: fail closed ---
    # zamiešané čiary medzi výsledkami
    assert mapped("Výsledok zápasu a počet gólov v zápase 3.5",
                  [("1/+ 3.5", 7.2), ("1/- 2.5", 5.0), ("0/+ 3.5", 8.6), ("0/- 3.5", 6.0),
                   ("2/+ 3.5", 3.7), ("2/- 3.5", 3.25)], "ufo:mtyp:00-1l",
                  "Výsledok zápasu a počet gólov v zápase", group="match_result/total_goals")[0] is None
    # neznámy token výsledku („3“) namiesto 1/0/2
    assert mapped("Výsledok zápasu a počet gólov v zápase 3.5",
                  [("1/+ 3.5", 7.2), ("1/- 3.5", 5.0), ("0/+ 3.5", 8.6), ("0/- 3.5", 6.0),
                   ("2/+ 3.5", 3.7), ("3/- 3.5", 3.25)], "ufo:mtyp:00-1l",
                  "Výsledok zápasu a počet gólov v zápase", group="match_result/total_goals")[0] is None
    # celá ani štvrťová čiara totálov (vrátenie/delenie vkladu) sa nezaraďuje
    for bad_line in ("3", "2.25", "2.75"):
        assert mapped(f"Výsledok zápasu a počet gólov v zápase {bad_line}",
                      [(f"1/+ {bad_line}", 7.2), (f"1/- {bad_line}", 5.0),
                       (f"0/+ {bad_line}", 8.6), (f"0/- {bad_line}", 6.0),
                       (f"2/+ {bad_line}", 3.7), (f"2/- {bad_line}", 3.25)], "ufo:mtyp:00-1l",
                      "Výsledok zápasu a počet gólov v zápase", group="match_result/total_goals")[0] is None
    for bad_line in ("2", "1.25", "1.75"):
        assert mapped(f"2.polčas: výsledok/počet gólov {bad_line}",
                      [("1/+", 5.6), ("1/-", 6.8), ("0/+", 5.2), ("0/-", 5.4),
                       ("2/+", 3.4), ("2/-", 5.2)], "ufo:mtyp:00-20")[0] is None
    # zásah skupiny: combo s cudzím syntheticGroupKey
    assert mapped("Výsledok zápasu a počet gólov v zápase 3.5",
                  [("1/+ 3.5", 7.2), ("1/- 3.5", 5.0), ("0/+ 3.5", 8.6), ("0/- 3.5", 6.0),
                   ("2/+ 3.5", 3.7), ("2/- 3.5", 3.25)], "ufo:mtyp:00-1l",
                  "Výsledok zápasu a počet gólov v zápase", group="total_goals")[0] is None
    # DC combo (dvojtip × počet gólov) zámerne NEklasifikujeme
    fx, m = _typed("Dvojtip/počet gólov 3.5",
                   [("10/+ 3.5", 4.3), ("10/- 3.5", 2.95), ("02/+ 3.5", 2.8), ("02/- 3.5", 2.3),
                    ("12/+ 3.5", 2.65), ("12/- 3.5", 2.16)], "ufo:mtyp:00-23")
    sem, _r, why = mapping.classify(fx, m)
    assert sem is None and mapping.UNVERIFIED in why
    # 2. polčas combo bez čiary v názve trhu
    assert mapped("2.polčas: výsledok/počet gólov",
                  [("1/+", 5.6), ("1/-", 6.8), ("0/+", 5.2), ("0/-", 5.4),
                   ("2/+", 3.4), ("2/-", 5.2)], "ufo:mtyp:00-20")[0] is None


def test_mapping_fixture_status_blocks_prematch_quotes():
    """Natívny stav zápasu: neaktívny, bez trhov alebo už LIVE (prematch kanál) -> zápas SUSPENDED s dôvodom."""
    fixture, market = _parsed_market("Výsledok zápasu", [("1", 2.0), ("0", 3.2), ("2", 3.9)])
    fixture = _teams(fixture)

    def mapped(fx, markets=(market,), live=False):
        return mapping.fixture(fx, "Liga", list(markets), live=live, confirmed_at=CAPTURE_AT, max_age=60.0)

    assert mapped(fixture).status == OPEN
    for fx, markets, why in ((replace(fixture, status="SUSPENDED"), (market,), "status_SUSPENDED"),
                             (replace(fixture, has_markets=False), (market,), "has_markets_false"),
                             (replace(fixture, kind="LIVE"), (market,), "kind_live"),
                             (fixture, (replace(market, kind="LIVE"),), "kind_live")):
        out = mapped(fx, markets)
        assert out.status == SUSPENDED and out.extra["closed_reason"] == why, (why, out.status, out.extra)
    assert mapped(replace(fixture, kind="LIVE"), live=True).status == OPEN    # LIVE kanál LIVE zápas nesie


def test_mapping_keeps_every_market_with_reason():
    """Trhy, ktoré stará cesta odmietla, ostávajú v kontrakte s `semantics=None` a dôvodom v `note`."""
    fixture = live_fixture(FID)
    by_id = {m.id: m for m in detail_markets()[0]}
    base = by_id["ufo:mkt:1xn-0bo-013"]           # počet gólov do rozhodnutia 6.5 (typ 0w-0f)
    result = by_id["ufo:mkt:1xn-0bo-00w"]         # výsledok zápasu (typ 0w-00)

    def note(m) -> str:
        contract = mapping.market(fixture, m, confirmed_at=CAPTURE_AT, max_age=CAPTURE_MAX_AGE)
        assert contract.semantics is None and contract.note, (m.id, contract.semantics, contract.note)
        assert len(contract.selections) == len(m.outcomes)          # nič sa nezahodí
        return contract.note

    whole = replace(base, name="Počet gólov do rozhodnutia 6", params={"line": 6.0}, outcomes=tuple(
        replace(o, name=o.name.replace("6.5", "6"), params={**o.params, "line": 6.0}) for o in base.outcomes))
    line_mismatch = replace(base, params={"line": 5.5})
    wrong_group = replace(base, synthetic_group_key="total_goals")
    specifiers = replace(base, specifiers={"total": "6.5"})
    variant = replace(base, variant="ASIAN")
    shorter = replace(result, outcomes=result.outcomes[:2])
    duplicated = replace(result, outcomes=tuple(replace(o, name="1") for o in result.outcomes))
    foreign = replace(result, fixture_id="ufo:mtch:iny")
    assert "syntheticGroupKey" in note(wrong_group)
    assert "neočakávaná sada výsledkov" in note(shorter) and "neočakávaná sada výsledkov" in note(duplicated)
    assert "specifiers" in note(specifiers) and "specifiers" in note(variant)
    assert "čiara v názve trhu" in note(line_mismatch)
    assert "iného zápasu" in note(foreign)
    # celá čiara: tvar trhu je správny (význam sa prizná); engine ju samostatne nepočíta (vrátenie),
    # iba v konzervatívnom páre čiar
    contract = mapping.market(fixture, whole, confirmed_at=CAPTURE_AT, max_age=CAPTURE_MAX_AGE)
    assert contract.semantics == Semantics(TOTALS, 2, MATCH, OVERTIME, "goals", 6.0) and contract.note is None
    key, why = engine_market("icehockey", contract.semantics)
    assert key == "totals_6.0" and why is None and required_outcomes(key, {"over": [], "under": []}) is None
    # SUSPENDED výsledok sa vynechá, ostatné výsledky trhu ostanú
    suspended = replace(result, outcomes=tuple(replace(o, display_type="SUSPENDED", odds=None)
                                                if o.name == "0" else o for o in result.outcomes))
    live_markets = [suspended]
    contract = mapping.fixture(fixture, "Ázijská liga", live_markets, live=True, confirmed_at=CAPTURE_AT,
                               max_age=CAPTURE_MAX_AGE)
    store = OddsStore(clock=lambda: CAPTURE_AT)
    store.apply(BatchBuilder("FortunaSK", "live", clock=lambda: CAPTURE_AT).build(
        [Item(contract.id, "t", CAPTURE_AT, lambda: contract)], Health(True, "ok", (), CAPTURE_MAX_AGE)))
    events, _report = bridge.export(store, "FortunaSK", True, CAPTURE_AT)
    assert len(events) == 1 and _event_prices(events[0]) == {"h2h_regtime": {"home": 1.33, "away": 8.1}}
    # OPEN výsledok bez platného kurzu (1.0) sa zachová s price None a surovou hodnotou v extra
    tennis, market = _parsed_market("Víťaz zápasu", [("1", 1.5), ("2", 1.0)], sport_id="ufo:sprt:0x")
    contract = mapping.market(tennis, market, confirmed_at=CAPTURE_AT, max_age=CAPTURE_MAX_AGE)
    second = next(s for s in contract.selections if s.name == "2")
    assert contract.semantics == Semantics(WINNER, 2, MATCH, NOT_APPLICABLE)
    assert second.status == OPEN and second.price is None and second.extra["raw_odds"] == 1.0
    # všetky tieto trhy v jednom zápase prejdú kontrolou kontraktu (žiadny z nich nezablokuje zápas)
    all_markets = [replace(m, id=f"{m.id}-{i}") for i, m in
                   enumerate((whole, line_mismatch, wrong_group, specifiers, variant, shorter, duplicated,
                              foreign))]          # rôzne ID, aby ich kontrakt nevidel ako duplicity
    everything = mapping.fixture(fixture, "Ázijská liga", all_markets, live=True, confirmed_at=CAPTURE_AT,
                                max_age=CAPTURE_MAX_AGE)
    assert fixture_problems(everything) == [] and bad_markets(everything) == {}


# ------------------------------------------------------------------ stará vs. nová cesta: zachytenia

def test_equivalence_recorded_details():
    """Všetky zachytené detaily (vrátane 1 706 trhov): nová cesta dá každý kurz oboch starých ciest rovnako.

    Hodnoty: (trhy, kľúče novej, kľúče referenčnej vetvy, kľúče produkčného zdroja z main)."""
    expected = {"detail_1xn-014.json.gz": (1706, 125, 1, 26), "detail_1xn-022.json": (166, 81, 9, 16),
                "detail_1xn-027.json": (214, 102, 1, 24), "detail_live_1xn-28z.json": (26, 24, 1, 15),
                "detail_1xn-0bo.json[896]": (41, 38, 6, 8), "detail_1xn-0bo.json[1371]": (41, 38, 6, 8)}
    got = {}
    for name, fid in DETAIL_FILES:
        markets, _ = parse_markets(load(name), fm.REST, "detail", CAPTURE_AT)
        keys, n, old, prod = equivalence(name, fid, markets, live=is_live(markets))
        got[name] = (n, keys, old, prod)
    for key in sorted(load("detail_1xn-0bo.json")):
        markets, at = detail_markets(key)
        keys, n, old, prod = equivalence(f"detail_1xn-0bo.json[{key}]", FID, markets, at, live=True)
        got[f"detail_1xn-0bo.json[{key}]"] = (n, keys, old, prod)
    assert got == expected, got


def test_equivalence_recorded_overviews():
    """PREMATCH aj LIVE prehľady: rovnaké kurzy aj zápasy, trhy bez detailu ostávajú ako čiastočné."""
    for name in ("overview_prematch.json", "overview_live.json"):
        fixtures = markets_total = keys = 0
        for fid, body in load(name).items():
            markets, _ = parse_markets(body, fm.REST, "overview", CAPTURE_AT)
            k, n, _old, _prod = equivalence(f"{name} {fid}", fid, markets, live=is_live(markets),
                                            channel="overview")
            keys, markets_total, fixtures = keys + k, markets_total + n, fixtures + 1
        assert (fixtures, markets_total, keys) == ((59, 177, 177) if name.endswith("prematch.json")
                                                   else (5, 9, 6)), (name, fixtures, markets_total, keys)


def test_equivalence_live_replay():
    """Konečný stav zachytených WS session (354 aj 1310) = rovnaké kurzy, skóre a čas zápasu."""
    for name, capture in (("ws_354.jsonl", "354"), ("ws_1310.jsonl", "1310")):
        sync, now = replay(capture)
        views = sync.views(now)
        assert len(views) == 1 and views[0].fixture.id == FID
        view = views[0]
        keys, markets, old, prod = equivalence(f"{name} (final state)", FID, view.markets, view.confirmed_at,
                                               live=True, channel="ws", league=view.league, score=view.score,
                                               clock=view.clock)
        assert (markets, keys, old, prod) == (41, 38, 6, 8), (name, markets, keys, old, prod)

# ------------------------------------------------------------------ adaptér: fake engine a LIVE runtime

class Clock:
    """Injektovaný čas (nikdy `time.time()` v offline scenároch)."""

    def __init__(self, t: float = 0.0):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t


@dataclass(frozen=True)
class View:
    """Snímka zápasu s atribútmi `prematch.FixtureView`."""
    fixture: fm.Fixture
    league: str | None
    markets: tuple
    markets_at: float | None
    markets_endpoint: str | None = "detail"
    detail_at: float | None = None
    overview_at: float | None = None
    detail_ids: frozenset = frozenset()


def hockey_view(received_at: float, at: float = NOW, endpoint: str = "detail") -> View:
    """Detail LIVE#896 ako PRE-MATCH zápas (starý `hockey_view`); trhy nesú čas prijatia `received_at`."""
    fixture = replace(live_fixture(FID), kind="PREMATCH", start_ms=int((at + 3 * 3600) * 1000))
    markets = tuple(replace(m, received_at=received_at, endpoint=endpoint, kind="PREMATCH") for m in detail_markets()[0])
    return View(fixture, "Ázijská liga", markets, received_at, endpoint,
                received_at if endpoint == "detail" else None,
                received_at if endpoint == "overview" else None)


def engine_status(complete: bool = True, **over) -> dict:
    status = {"state": "OK", "complete": complete,
              "coverage": {"discovery_complete": complete, "eligible": 1, "covered": 1,
                           "first_complete_sec": 1.0 if complete else None},
              "sports": {"with_matches": 1}, "tournaments": {"listed": 1, "filtered": 0, "non_match": 0},
              "fixtures": {"prematch": 1, "never_fetched": 0},
              "markets": {"mode": "detail", "detail_supported": True}}
    status.update(over)
    return status


class FakeEngine:
    """Minimálny PRE-MATCH engine pre adaptér (skutočný engine testuje `surebet/fortuna/tests_prematch.py`)."""

    def __init__(self, views=(), interval: float = 120.0, intervals: dict | None = None, status: dict | None = None,
                 cfg=None, http=None):
        self._views, self.interval, self.intervals = list(views), float(interval), intervals or {}
        self._status = status or engine_status()
        self.cfg, self.http = cfg, http
        self.cycles: list[tuple] = []               # (deadline, until_idle)
        self.refreshed: list[str] = []
        self.boosted: list[set] = []
        self.next_refresh: list | None = None
        self.crash: BaseException | None = None
        self.closed = 0
        self.cycle_pause = 0.02

    def run_cycle(self, deadline, on_progress=None, until_idle=True):
        if self.crash is not None:
            raise self.crash
        self.cycles.append((deadline, until_idle))
        time.sleep(self.cycle_pause)                # aby vlákno v teste nešliapalo naprázdno
        return {"stopped": "deadline", "complete": self._status.get("complete")}

    def views(self):
        return list(self._views)

    def refresh_interval(self, fixture, now, endpoint=None, hot=True, view=None):
        assert hot is False, "max. vek kurzu nesmie sprísniť boost"
        return self.intervals.get(endpoint, self.interval)

    def status(self, now=None):
        return dict(self._status)

    def refresh_fixture(self, fid):
        self.refreshed.append(fid)
        if self.next_refresh is None:
            return False
        self._views = list(self.next_refresh)
        return True

    def boost(self, fixture_ids):
        self.boosted.append(set(fixture_ids))

    def close(self):
        self.closed += 1


class FakeLive:
    """LIVE runtime pre adaptér (obal nad LiveSync): views/status/ready/start/stop bez siete."""

    def __init__(self, sync: LiveSync, clock, *, running: bool = True, terminal: str | None = None,
                 ready: bool = True, discovery: dict | None = None, max_fixtures: int = 50, overflow: int = 0,
                 subscriptions: int = 1):
        self.sync, self.clock = sync, clock
        self.running, self.terminal, self.ready_value = running, terminal, ready
        self.discovery, self.max_fixtures = discovery, max_fixtures
        self.overflow, self.subscriptions = overflow, subscriptions
        self.started = self.stopped = 0

    def start(self):
        self.started += 1
        self.running = True

    def stop(self):
        self.stopped += 1
        self.running = False

    def views(self):
        return self.sync.views(self.clock())

    def ready(self):
        return self.ready_value

    def status(self):
        state = self.sync.status(self.clock())
        tracked = state["fixtures"]["tracked"]
        return {"running": self.running,
                "ws": {"state": state["state"], "terminal_reason": self.terminal, "last_error": None,
                       "subscriptions": {"total": self.subscriptions, "market": self.subscriptions, "pending": 0,
                                         "overflow": self.overflow, "max_fixtures": self.max_fixtures}},
                "sync": state, "discovery": self.discovery or {"runs": 1, "complete": True, "fixtures": tracked},
                "snapshots": state["snapshots"], "queue": {"snapshots_in_flight": 0},
                "sports": list(self.sync.sports)}


@dataclass
class FakeResp:
    status_code: int
    payload: object = None
    headers: dict | None = None

    def json(self):
        return self.payload


class FakeSession:
    """HTTP session podľa skriptu (rovnako ako v `surebet/fortuna/tests.py`)."""

    def __init__(self, script):
        self.headers: dict = {}
        self.script = list(script)
        self.calls: list = []

    def get(self, url, params=None, timeout=None, stream=False, **_kw):
        self.calls.append(url)
        return self.script.pop(0)


def _wait(cond, timeout: float = 5.0, step: float = 0.01) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(step)
    return cond()


def prematch_adapter(views=(), *, clock=None, **kwargs) -> tuple[FortunaAdapter, FakeEngine, OddsStore]:
    clock = clock or Clock(NOW)
    engine = FakeEngine(views, interval=kwargs.pop("interval", 120.0), intervals=kwargs.pop("intervals", None),
                        status=kwargs.pop("status", None), cfg=kwargs.pop("cfg", None), http=kwargs.pop("http", None))
    adapter = FortunaAdapter(engine, clock=clock, threads=False, **kwargs)
    store = OddsStore(clock=clock)
    adapter.start()
    return adapter, engine, store


# ------------------------------------------------------------------ adaptér: správanie

def test_prematch_snapshot_delta_and_mapping_cache():
    """Snímka -> delta bez zmien -> snímka po resync (bez premapovania) -> delta po zmene trhu."""
    clock = Clock(NOW)
    view = hockey_view(NOW - 100)
    adapter, engine, store = prematch_adapter([view], clock=clock)
    first = adapter.collect()[0]
    assert first.kind == "snapshot" and [f.id for f in first.fixtures] == [FID]
    assert batch_problems(first) == [] and store.apply(first).status == "applied"
    second = adapter.collect()[0]
    assert second.kind == "delta" and second.fixtures == () and second.removed == () and second.after == second.seq
    assert store.apply(second).status == "applied"
    # strata kontinuity (resync) = ďalšia dávka je snímka, ale kontrakt zápasu ostáva ten istý objekt
    adapter.resync("prematch")
    third = adapter.collect()[0]
    assert third.kind == "snapshot" and third.fixtures[0] is first.fixtures[0]
    store.apply(third)
    # zmena jedného trhu = delta s celým zápasom; nezmenené trhy si nesú pôvodný čas prijatia
    market = next(m for m in view.markets if m.id == "ufo:mkt:1xn-0bo-00w")
    clock.t = NOW + 1
    bumped = replace(market, received_at=clock.t,
                     outcomes=tuple(replace(o, odds=1.99) if o.name == "1" else o for o in market.outcomes))
    engine._views = [replace(view, markets=tuple(bumped if m.id == bumped.id else m for m in view.markets),
                             markets_at=clock.t, detail_at=clock.t)]
    fourth = adapter.collect()[0]
    assert fourth.kind == "delta" and [f.id for f in fourth.fixtures] == [FID]
    assert fourth.fixtures[0] is not third.fixtures[0]
    store.apply(fourth)
    events, _report = bridge.export(store, "FortunaSK", False, clock.t)
    assert len(events) == 1
    assert events[0].markets["h2h_regtime"]["home"][0].price == 1.99
    assert events[0].markets["h2h_regtime"]["home"][0].updated == clock.t        # zmenený trh = nový čas
    assert events[0].markets["totals_6.5"]["over"][0].updated == NOW - 100      # ostatné bez falošného obnovenia


def test_prematch_reuses_only_unchanged_markets_after_overview():
    """Tri čerstvé trhy z prehľadu neobnovia už exspirovaný zvyšok detailu."""
    from dataclasses import asdict
    from ...fortuna.prematch import PrematchEngine
    from ...ingestion.coverage import measure

    overview = next(rows for rows in load("overview_batching.json").values() if len(rows) == 2)
    for (name, fid), count in zip(DETAIL_FILES[:2], (1706, 166)):
        detail, _ = parse_markets(load(name), fm.REST, "detail", NOW)
        fx = fixture_for(fid, detail, NOW)
        view = View(fx, None, tuple(detail), NOW, detail_at=NOW, detail_ids=frozenset(m.id for m in detail))
        clock = Clock(NOW)
        adapter, engine, store = prematch_adapter([view], clock=clock)
        snapshot, = adapter.collect()
        assert store.apply(snapshot).status == "applied"
        first, = snapshot.fixtures
        clock.t += 241
        incoming, _ = parse_markets(overview[fid], fm.REST, "overview", clock.t, fixture_id=fid)
        side = tuple(replace(m, overview_request=(clock.t - .5, True)) for m in incoming)
        merged = PrematchEngine._merge_additive(view.markets, side)
        engine._views = [replace(view, markets=merged, overview_at=clock.t)]
        batch, = adapter.collect()
        assert store.apply(batch).status == "applied"
        updated, = batch.fixtures
        assert len(updated.markets) == count and updated.confirmed_at == NOW
        assert sum(a is b for a, b in zip(first.markets, updated.markets)) == count - 3
        assert measure(store.sources("FortunaSK")[0], clock.t)["expired"] == 1
        events, report = bridge.export(store, "FortunaSK", False, clock.t)
        assert len(events) == 1 and len(events[0].markets) == 3 and report.market_rejections["stale"] > 0
        # Rovnosť dataclass vynecháva extra vrátane času výberu. Porovnaj aj tie s plným mapovaním.
        expected = mapping.fixture(fx, None, merged, live=False, confirmed_at=NOW, max_age=240.,
                                   market_time=lambda m: (m.received_at, 240.))
        assert asdict(updated) == asdict(expected)
        # Rovnaký objekt trhu môže mať v novom pásme kratšiu platnosť.
        engine.intervals = {"detail": 60., "side_overview": 60.}
        shorter, = adapter.collect()[0].fixtures
        assert all(m.max_age == 120. for m in shorter.markets)
        # Rovnaké ID a čas nestačia pri zmene výberu ani pri zmene účastníkov.
        m = next(m for m in merged if m.endpoint == "detail" and m.outcomes and m.outcomes[0].available)
        changed = replace(m, outcomes=(replace(m.outcomes[0], display_type="SUSPENDED"), *m.outcomes[1:]))
        engine._views = [replace(view, markets=tuple(changed if x is m else x for x in merged), overview_at=clock.t)]
        delta, = adapter.collect()[0].fixtures
        assert not next(x for x in delta.markets if x.id == m.id).selections[0].offered
        engine._views = [replace(engine._views[0], fixture=replace(fx, participants=()))]
        relisted, = adapter.collect()[0].fixtures
        assert any(a.semantics is not None and b.semantics is None
                   for a, b in zip(delta.markets, relisted.markets))
        # Duplicitné ID v predchádzajúcej snímke posúva pozície namapovaných trhov.
        a, b = detail[:2]
        engine._views = [replace(view, markets=(a, a, b))]
        adapter.collect()
        engine._views = [replace(view, markets=(b, a))]
        reordered, = adapter.collect()[0].fixtures
        assert [x.id for x in reordered.markets] == [b.id, a.id]


def test_provider_freshness_and_partial():
    """Vek kurzu podľa kanála trhu a priebežné dáta (starý `test_provider_freshness_and_partial`)."""
    clock = Clock(NOW)
    adapter, engine, store = prematch_adapter([hockey_view(NOW - 100)], clock=clock, cycle_sec=1.0,
                                              status=engine_status(complete=False))
    batch = adapter.collect()[0]
    assert batch.health.ttl == 30.0                                               # mlčiaci adaptér = stale po 30 s
    assert batch.coverage.complete is False and adapter.ready(False) is False      # prvý prechod nie je úplný
    assert batch.fixtures[0].complete is True          # trhy pochadzaju z detailu
    store.apply(batch)
    events, report = bridge.export(store, "FortunaSK", False, NOW)
    assert len(events) == 1 and report.events == 1                                # dáta sú aj tak použiteľné
    ev = events[0]
    assert (ev.id, ev.sport, ev.league, ev.home, ev.live) == ("FortunaSK:" + FID, "icehockey", "Ázijská liga",
                                                             "Anyang Halla", False)
    q = ev.markets["h2h"]["home"][0]
    assert (q.bookmaker, q.price, q.updated, q.ref) == ("FortunaSK", 1.16, NOW - 100, FID)
    # platnosť = skôr z dvoch: potvrdenie + 2 × interval kanála (NOW + 140) a lehota zdroja (NOW + ttl 30 s)
    assert q.expires == NOW + 30.0
    assert q.link.endswith("/hokej/medzinarodne-9/azijska-liga/anyang-halla-yokohama-grits")
    # kolo zberu riadi adaptér len s `threads=True`; v prevádzke beží priebežne (`until_idle=False`)
    assert engine.cycles == [] and adapter.status()["cycle"]["cycles"] == 0
    engine._status = engine_status()
    adapter.collect()
    assert adapter.ready(False) is True            # úplný prechod potvrdený engine.status()
    # kurz starší ako 2 × interval obnovy nemá nový čas a nepoužije sa
    engine._views = [hockey_view(NOW - 241)]
    store.apply(adapter.collect()[0])
    stale, report = bridge.export(store, "FortunaSK", False, NOW)
    # 38 porovnateľných trhov (detail_1xn-0bo) je stale – nová sémantika pridáva period/tím/handicap/DNB
    # kľúče a kombinované trhy (5,5/7,5 hokejové výsledok×góly)
    assert stale == [] and report.market_rejections["stale"] == 38, report.market_rejections
    assert report.fixture_rejections["no_engine_markets"] == 1
    # vek sa posudzuje podľa kanála trhu: hlavné trhy z dávkového prehľadu starnú skôr než trhy z detailu
    main_types = {"ufo:mtyp:0w-00", "ufo:mtyp:0w-0d", "ufo:mtyp:0w-01"}
    mixed = hockey_view(NOW - 300)
    mixed = replace(mixed, markets=tuple(replace(m, endpoint="overview") if m.market_type_id in main_types else m
                                         for m in mixed.markets), markets_endpoint="overview")
    engine._views, engine.intervals = [mixed], {"detail": 900.0, "overview": 60.0}
    store.apply(adapter.collect()[0])
    partial, _report = bridge.export(store, "FortunaSK", False, NOW)
    detail_only = {k for k in partial[0].markets if k not in ("h2h", "h2h_regtime", "dc")}
    assert detail_only == set(partial[0].markets) and {"totals_5.5", "totals_6.5", "totals_7.5"} <= detail_only
    # detail trhy nového pravidla (period/tímové súčty, handicap) sú čerstvé – hlavné trhy z prehľadu starnú skôr
    assert all(k.startswith(("totals_", "rt_totals_", "home_", "away_", "rt_ah_", "p1_", "p2_", "p3_", "dnb", "x:"))
               for k in detail_only), detail_only
    engine.intervals = {"detail": 900.0, "overview": 600.0}
    store.apply(adapter.collect()[0])
    full, _report = bridge.export(store, "FortunaSK", False, NOW)
    assert {"h2h", "h2h_regtime", "dc"} <= set(full[0].markets)
    engine.intervals = {}
    # overenie pred odoslaním: neúspech = False, úspech = čerstvý Event (rovnako ako v prevádzke cez Runner)
    from ...ingestion.runtime import Runner
    runner = Runner(adapter, store)
    assert adapter.refresh(FID) is False and engine.refreshed == [FID]
    engine.next_refresh = [hockey_view(NOW)]
    ok, fresh = runner.refreshed(FID)
    assert ok and fresh is not None and fresh.markets["h2h"]["home"][0].updated == NOW
    assert json.dumps(adapter.status())            # diagnostika ide do ingest_status.json


def test_prematch_coverage_gaps_list_every_restriction():
    """Každé obmedzenie zberu musí byť vidieť v `Coverage.gaps` (inak je neúplnosť neviditeľná)."""
    cfg = PrematchConfig(mode="light", markets="overview", sports=("ufo:sprt:0w",), tournaments=("ufo:tour:x",))
    # `totalMarketCount` je v reálnom behu aj v záznamoch len 0/1 (príznak), nie počet trhov: nesmie
    # vyrobiť deklarovaný počet ani falošný „menej trhov, než stávkovka uvádza“
    base = hockey_view(NOW - 10, endpoint="overview")
    view = replace(base, fixture=replace(base.fixture, total_market_count=1))
    adapter, engine, store = prematch_adapter([view], cfg=cfg,
                                              status=engine_status(complete=False, sports={"with_matches": 3},
                                                                   tournaments={"listed": 4, "filtered": 1, "non_match": 1,
                                                                                "never_fetched": 1},
                                                                   fixtures={"prematch": 3, "never_fetched": 2,
                                                                             "started": 1,
                                                                             "prematch_sports": 1,
                                                                             "prematch_tournaments": 2},
                                                                   coverage={"discovery_complete": False,
                                                                             "eligible": 2, "covered": 1}))
    batch = adapter.collect()[0]
    assert batch.fixtures[0].complete is False        # len hlavné trhy z prehľadu (bez detailu)
    gaps = " | ".join(batch.coverage.gaps)
    for text in ("FORTUNA_MODE=light", "FORTUNA_MARKETS=overview", "FORTUNA_SPORTS=ufo:sprt:0w",
                 "FORTUNA_TOURNAMENTS", "FORTUNA_LIVE=0"):
        assert text in gaps, (text, gaps)
    # menovateľ = známe PREMATCH zápasy a ich športy/turnaje, nie katalóg s čisto LIVE ponukou
    # začatý zápas bez snímky (3 známe, 1 začatý) už nečaká na stiahnutie
    assert batch.coverage.declared == {"sports": 1, "competitions": 2, "fixtures": 3}
    assert batch.coverage.pending == {"fixtures": 1, "competitions": 1} and batch.coverage.complete is False
    assert batch.fixtures[0].declared_markets is None and batch.fixtures[0].extra["total_market_count"] == 1
    engine._status = engine_status(markets={"mode": "overview", "detail_supported": False})
    assert any("detail Fortuny nefunguje" in g for g in adapter.collect()[0].coverage.gaps)
    # adaptér s LIVE runtime medzeru FORTUNA_LIVE=0 nehlási
    sync, now = replay("354")
    live_adapter = FortunaAdapter(FakeEngine(), FakeLive(sync, Clock(now)), clock=Clock(now), threads=False)
    assert not any("FORTUNA_LIVE=0" in g for g in live_adapter.collect()[-1].coverage.gaps)


def test_prematch_unusable_when_thread_dies_or_http_is_blocked():
    """Mŕtve vlákno alebo blokovaná HTTP komunikácia = zdroj nepoužiteľný (most nič neexportuje)."""
    clock = Clock(NOW)
    engine = FakeEngine([hockey_view(NOW - 10)])
    adapter = FortunaAdapter(engine, clock=clock, cycle_sec=0.5)                  # vlákno zberu
    store = OddsStore(clock=clock)
    adapter.start()
    assert _wait(lambda: engine.cycles)
    assert all(until_idle is False for _deadline, until_idle in engine.cycles)   # priebežný beh, nie --once
    store.apply(adapter.collect()[0])
    assert store.sources("FortunaSK", NOW)[0].usable
    engine.crash = SystemExit("testovné zlyhanie vlákna")
    assert _wait(lambda: not adapter._prematch_running())
    dead = adapter.collect()[0]
    assert not dead.health.usable and dead.health.state == "stopped" and "skončilo" in dead.health.reasons[0]
    store.apply(dead)
    events, report = bridge.export(store, "FortunaSK", False, NOW)
    assert events == [] and report.fixture_rejections["source_unusable"] == 1
    assert report.sources[0]["usable"] is False and report.sources[0]["reasons"]
    adapter.stop()
    assert engine.closed == 1
    # HTTP klient v blokovacej pauze (401/403/429) – dôvod ide z PoliteHTTP pauzy
    http = FortunaHTTP("https://x/offer", 0.5, "test", session=FakeSession([FakeResp(403)]), clock=clock,
                       rate_wait=lambda k, i: None)
    assert http.get("/x").error == "blocked" and http.paused()
    blocked, engine2, _store = prematch_adapter([hockey_view(NOW - 10)], clock=clock, http=http)
    batch = blocked.collect()[0]
    assert not batch.health.usable and batch.health.state == "paused" and "403" in batch.health.reasons[0]


def test_prematch_loop_ends_when_engine_reports_closed():
    """Zavretý engine (stop adaptéra) ukončí vlákno hneď a zdroj sa hlási ako stopped – nie ako bežiaci."""
    clock = Clock(NOW)
    engine = FakeEngine([hockey_view(NOW - 10)])

    def run_cycle(*_a, **_k):
        engine.cycles.append(_a)
        if len(engine.cycles) > 1:
            raise SystemExit("closed engine called again")
        return {"stopped": "closed", "complete": False}

    engine.run_cycle = run_cycle
    adapter = FortunaAdapter(engine, clock=clock)
    adapter.start()
    try:
        assert _wait(lambda: not adapter._prematch_running())
        assert len(engine.cycles) == 1
        batch = adapter.collect()[0]
        assert not batch.health.usable and batch.health.state == "stopped"
    finally:
        adapter.stop()
    assert engine.closed == 1                                            # stop() zavrie engine raz


def test_prematch_ready_refresh_boost_and_removal():
    clock = Clock(NOW)
    adapter, engine, store = prematch_adapter([hockey_view(NOW - 10)], clock=clock,
                                              status=engine_status(complete=False))
    assert adapter.ready(False) is False
    store.apply(adapter.collect()[0])
    assert adapter.ready(False) is False           # jednorazový sken ešte nesmie pokračovať
    engine._status = engine_status()
    adapter.collect()
    assert adapter.ready(False) is True
    assert adapter.refresh(FID) is False and engine.refreshed == [FID]
    adapter.boost([FID, "ufo:mtch:iny"])
    assert engine.boosted == [{FID, "ufo:mtch:iny"}]
    engine._views = []
    gone = adapter.collect()[0]
    assert gone.kind == "delta" and gone.removed == (FID,) and gone.fixtures == ()
    store.apply(gone)
    events, report = bridge.export(store, "FortunaSK", False, NOW)
    assert events == [] and report.fixtures == 0
    assert adapter.status()["cycle"]["cycles"] == 0 and json.dumps(adapter.status())


def test_live_snapshot_heartbeat_and_session_loss():
    """LIVE: srdcový tep posúva `updated` bez poslania zápasu; výpadok session zdroj zneplatní."""
    clock = Clock(0.0)
    sync, now = replay("1310")
    clock.t = now
    live, engine = FakeLive(sync, clock), FakeEngine()
    adapter = FortunaAdapter(engine, live, clock=clock, threads=False, live_stale_sec=25.0)
    adapter.start()
    assert live.started == 1 and adapter.info.live is True
    store = OddsStore(clock=clock)
    batch = adapter.collect()[-1]
    assert store.apply(batch).status == "applied"
    assert batch.fixtures[0].complete is True                                     # LIVE snímka = úplný zoznam trhov
    events, report = bridge.export(store, "FortunaSK", True, clock.t, frozenset({"icehockey"}))
    assert len(events) == 1 and report.events == 1
    ev = events[0]
    # skóre sa posiela len tam, kde je jeho tvar overený (`mapping.SCORE_SPORTS`), čas zápasu nie
    assert (ev.sport, ev.live, ev.score, ev.clock) == ("icehockey", True, None, "2. tretina < 11 min.")
    q = ev.markets["h2h"]["home"][0]
    assert (q.price, q.updated) == (1.2, 1794481486.242)
    assert q.expires == 1794481486.242 + 25.0 and q.trace.startswith("live|ufo:mkt:1xn-0bo-00p|")
    # srdcový tep: nový rám bez zmeny trhov = potvrdenie zápasu, nie nový obsah
    clock.t = now + 1
    sync.on_frame(clock.t)
    beat = adapter.collect()[-1]
    assert beat.kind == "delta" and beat.fixtures == () and beat.confirmed == ((FID, clock.t),)
    assert beat.health.usable and store.apply(beat).status == "applied"
    events, _report = bridge.export(store, "FortunaSK", True, clock.t, frozenset({"icehockey"}))
    assert events[0].markets["h2h"]["home"][0].updated == clock.t
    # výpadok session: prázdne views nesmie vyzerať ako zdravé odstránenie všetkých zápasov
    live.terminal = "ws_http_403"
    sync.on_session_end(clock.t, "ws_http_403")
    drop = adapter.collect()[-1]
    assert not drop.health.usable and drop.health.state == "blocked"
    assert "ws_http_403" in drop.health.reasons[0] and drop.removed == (FID,)
    store.apply(drop)
    gone, report = bridge.export(store, "FortunaSK", True, clock.t, frozenset({"icehockey"}))
    assert gone == [] and report.events == 0 and report.sources[0]["usable"] is False
    # obnova: nová session a nová snímka = dáta sú znovu použiteľné
    clock.t += 10
    live.terminal = None
    sync.on_session_start("s-2", clock.t)
    sync.on_frame(clock.t)
    sync.on_subscribed(FID, clock.t)
    sync.apply_snapshot(FID, load("detail_1xn-0bo.json")["1371"]["body"], clock.t, clock.t + 0.05)
    back = adapter.collect()[-1]
    assert back.health.usable and [f.id for f in back.fixtures] == [FID]
    store.apply(back)
    again, _report = bridge.export(store, "FortunaSK", True, clock.t, frozenset({"icehockey"}))
    assert len(again) == 1 and again[0].markets["h2h"]["home"][0].price == 1.16
    adapter.stop()
    assert live.stopped == 1 and engine.closed == 1          # stop() zastaví oba zdroje


def test_live_coverage_gaps_and_unusable_states():
    """Strop odberov, filtre športov a stavy WS (ticho, terminálne zastavenie, vypnutý runtime)."""
    sync, now = replay("354")
    clock = Clock(now)
    live = FakeLive(sync, clock, overflow=3, max_fixtures=50,
                    discovery={"runs": 2, "complete": False, "fixtures": 4})
    adapter = FortunaAdapter(FakeEngine(), live, clock=clock, threads=False)
    adapter.start()
    batch = adapter.collect()[-1]
    gaps = " | ".join(batch.coverage.gaps)
    assert "FORTUNA_LIVE_SPORTS=ufo:sprt:0w" in gaps and "FORTUNA_LIVE_MAX_FIXTURES=50" in gaps
    assert batch.coverage.declared == {"fixtures": 4, "markets": 41}
    assert batch.coverage.pending == {"fixtures": 2, "markets": 0} and batch.coverage.complete is False
    assert batch.health.usable and adapter.ready(True) is True
    live.running = False
    off = adapter.collect()[-1]
    assert not off.health.usable and off.health.state == "stopped" and "nebeží" in off.health.reasons[0]
    live.running, live.terminal = True, "ws_http_429"
    terminal = adapter.collect()[-1]
    assert not terminal.health.usable and terminal.health.state == "blocked"
    assert "ws_http_429" in terminal.health.reasons[0]
    # reálny beh 17. 11. 2026: po 403 runtime skončí (running=False) – dôvod nesmie zakryť „nebeží“
    live.running, live.terminal = False, "ws_http_403"
    rejected = adapter.collect()[-1]
    assert not rejected.health.usable and rejected.health.state == "blocked"
    assert "ws_http_403" in rejected.health.reasons[0], rejected.health.reasons
    # ticho na WS = STALE (views prázdne, zdroj nepoužiteľný)
    later = Clock(now + 100)
    quiet = FortunaAdapter(FakeEngine(), FakeLive(sync, later), clock=later, threads=False)
    quiet.start()
    silent = quiet.collect()[-1]
    assert silent.kind == "snapshot" and silent.fixtures == ()
    assert not silent.health.usable and "STALE" in silent.health.reasons[0]


def test_sport_ids_and_build_from_config():
    """Konfigurácia scannera: filtre športov a zostavenie adaptéra (bez siete, bez spustenia)."""
    from ... import config
    assert sport_ids(["icehockey", "ufo:sprt:00", "esports", "nope"]) == (
        "ufo:sprt:0w", "ufo:sprt:00", "ufo:sprt:02", "ufo:sprt:03", "ufo:sprt:04", "ufo:sprt:08", "ufo:sprt:23")
    assert sport_ids(()) == ()
    adapter = build()
    assert (adapter.info.key, adapter.info.bookmaker, adapter.info.family) == ("fortuna", "FortunaSK", "Fortuna")
    assert adapter.info.replaces == ("provider:fortuna", "ext:fortuna", "pulsescore:fortuna-sk")
    assert adapter.info.live is config.FORTUNA_LIVE
    cfg, http = adapter._engine.cfg, adapter._engine.http
    assert (cfg.mode, cfg.markets, cfg.workers) == (config.FORTUNA_MODE, config.FORTUNA_MARKETS,
                                                     config.FORTUNA_WORKERS)
    assert cfg.sports == sport_ids(config.FORTUNA_SPORTS)
    assert cfg.tournaments == tuple(config.FORTUNA_TOURNAMENTS)
    assert cfg.overview_batch == config.FORTUNA_OVERVIEW_BATCH and cfg.adaptive == config.FORTUNA_ADAPTIVE
    assert (http.lane, http.max_in_flight) == ("prematch", config.FORTUNA_WORKERS)
    assert http.rate.authorized is False and http.rate.hard == 1.0 / config.FORTUNA_MIN_INTERVAL
    assert "adaptive_rate" in http.stats()
    if config.FORTUNA_LIVE:
        live = adapter._live
        assert (live.http.lane, live.max_fixtures) == ("live", config.FORTUNA_LIVE_MAX_FIXTURES)
        assert (live.sync.stale_after, live.sync.reconcile_sec) == (config.FORTUNA_LIVE_STALE_SEC,
                                                                    config.FORTUNA_LIVE_RECONCILE_SEC)
        assert live.sync.sports == sport_ids(config.FORTUNA_LIVE_SPORTS)
    else:
        assert adapter._live is None
    json.dumps(adapter.status())
    saved_rate = (config.FORTUNA_INITIAL_RPS, config.FORTUNA_ADAPTIVE_CEILING_RPS,
                  config.FORTUNA_HARD_MAX_RPS, config.FORTUNA_RATE_WINDOW_SEC, config.FORTUNA_RATE_STATE)
    try:
        config.FORTUNA_INITIAL_RPS = 2.0
        config.FORTUNA_ADAPTIVE_CEILING_RPS = 3.0
        config.FORTUNA_HARD_MAX_RPS = 3.0
        config.FORTUNA_RATE_WINDOW_SEC = 120.0
        config.FORTUNA_RATE_STATE = None
        opted = build()._engine.http.rate
        assert opted.authorized and (opted.initial, opted.ceiling, opted.hard, opted.window) == (2.0, 3.0, 3.0, 120.0)
    finally:
        (config.FORTUNA_INITIAL_RPS, config.FORTUNA_ADAPTIVE_CEILING_RPS,
         config.FORTUNA_HARD_MAX_RPS, config.FORTUNA_RATE_WINDOW_SEC, config.FORTUNA_RATE_STATE) = saved_rate

# ------------------------------------------------------------------ scanner: migrované testy providera

def b365_event(start, swapped: bool = False, **quotes) -> Event:
    home, away = ("Yokohama Grits", "Anyang Halla") if swapped else ("Anyang Halla", "Yokohama Grits")
    event = Event("b365:1", "icehockey", "Asia League", home, away, start)
    for key, (outcome, price) in quotes.items():
        event.add_quote(key.replace("__", "."), outcome, Quote("Bet365", price, updated=time.time()))
    return event


def _pumped(adapter: FortunaAdapter, store: OddsStore, now: float, live: bool = False, sports=None) -> list:
    """Dávky adaptéra do store a export pre scanner (skratka pre migrované testy)."""
    for batch in adapter.collect():
        store.apply(batch)
    return bridge.export(store, adapter.info.bookmaker, live, now, frozenset(sports) if sports else None)[0]


def test_scanner_integration():
    """Zber -> kontrakt -> most -> arbitráž (starý `test_scanner_integration`)."""
    now = time.time()
    clock = Clock(now)
    adapter, engine, store = prematch_adapter([hockey_view(now - 30, at=now)], clock=clock)
    fortuna = _pumped(adapter, store, now)
    assert len(fortuna) == 1
    start = fortuna[0].start + timedelta(minutes=5)
    # hokej: víťaz do rozhodnutia (Fortuna) + X2 v riadnom čase (Bet365) = CROSS_OT
    b365 = b365_event(start, dc=("X2", 9.0))
    merged = merge_sources([[b365], fortuna])
    assert len(merged) == 1 and merged[0].id == "b365:1"
    sbs = find_surebets(merged, 100, 0.5, 30)
    cross = [sb for sb in sbs if sb.market == "crossot_home"]
    assert cross and {(l.bookmaker, l.outcome, l.price) for l in cross[0].legs} == {
        ("FortunaSK", "home", 1.16), ("Bet365", "X2", 9.0)}, sbs
    # prehodení domáci/hostia u Bet365 – matcher otočí strany, ceny sedia
    merged = merge_sources([[b365_event(start, swapped=True, h2h=("home", 9.0))], fortuna])
    assert merged[0].home == "Yokohama Grits" and len(merged) == 1
    assert {(q.bookmaker, q.price) for q in merged[0].markets["h2h"]["away"]} == {("FortunaSK", 1.16)}
    assert {(q.bookmaker, q.price) for q in merged[0].markets["h2h"]["home"]} == {("Bet365", 9.0),
                                                                                ("FortunaSK", 4.05)}
    assert {(q.bookmaker, q.price) for q in merged[0].markets["dc"]["1X"]} == {("FortunaSK", 2.85)}
    # riadny čas (0w-05) sa nesmie spárovať s hokejovými totals vrátane predĺženia
    view = engine.views()[0]
    reg = next(m for m in view.markets if m.id == "ufo:mkt:1xn-0bo-00h")
    reg = replace(reg, outcomes=tuple(replace(o, odds=2.0) if o.name.startswith("Menej") else o
                                     for o in reg.outcomes))
    engine._views = [replace(view, markets=tuple(reg if m.id == reg.id else m for m in view.markets))]
    fortuna2 = _pumped(adapter, store, now)
    merged = merge_sources([[b365_event(start, totals_6__5=("over", 2.1))], fortuna2])
    assert not [sb for sb in find_surebets(merged, 100, 0.0, 30) if sb.market.startswith("totals")]
    # starý kurz Fortuny odfiltruje aj scanner (`_fresh`), ak je nastavené MAX_ODDS_AGE
    old_clock = Clock(now - 1000)
    old_adapter, _old_engine, old_store = prematch_adapter([hockey_view(now - 1000, at=now - 1000)], clock=old_clock,
                                                           interval=600.0)
    old = _pumped(old_adapter, old_store, now)
    merged = merge_sources([[b365], old])
    assert find_surebets(merged, 100, 0.5, 30, max_age_sec=120) == []


def test_verify_before_alert():
    """Overenie pred odoslaním (starý `test_verify_before_alert`) cez runtime.Runner a `main._verify_ingest`."""
    from ... import config, main
    from ...ingestion import runtime

    now = time.time()               # scanner aj `_verify_ingest` čítajú reálne hodiny (Quote.updated/expires)
    clock = Clock(now)
    adapter, engine, store = prematch_adapter([hockey_view(now - 1000, at=now)], clock=clock, interval=3600.0)
    runner = runtime.Runner(adapter, store)
    saved = runtime._RUNNERS.get("fortuna")
    keep = config.BOOKMAKERS, config.INGEST_VERIFY_AGE_SEC, config.INGEST_VERIFY_MAX

    def stale(seconds: float = 600.0) -> None:
        for event in events:
            for outs in event.markets.values():
                for quotes in outs.values():
                    for quote in quotes:
                        quote.updated = time.time() - seconds

    try:
        runtime._RUNNERS["fortuna"] = runner
        config.BOOKMAKERS, config.INGEST_VERIFY_AGE_SEC, config.INGEST_VERIFY_MAX = ["fortuna"], 120, 5
        runner.pump()                                    # spustí adaptér a prenesie dávky
        assert engine.cycles == []                       # threads=False: kolo riadi volajúci, nie adaptér
        fortuna = bridge.export(store, "FortunaSK", False, now)[0]
        assert len(fortuna) == 1
        events = merge_sources([[b365_event(fortuna[0].start, dc=("X2", 9.0))], fortuna])

        def compute():
            return find_surebets(events, 100, 0.5, 30)

        sbs = compute()
        assert any(sb.market == "crossot_home" for sb in sbs)
        # čerstvé kurzy (a prepočítané surebety): zápas dostane prednosť v plánovači, ale bez requestu navyše
        stale(0.0)
        fresh = compute()
        assert main._verify_ingest(fresh, compute) == fresh and engine.refreshed == []
        assert engine.boosted == [{FID}]
        # Zamietnutý povinný refresh sa nesmie prepočítať späť na tip zo starých kurzov.
        stale()
        cross = next(sb for sb in compute() if sb.market == "crossot_home")
        out = main._verify_ingest([cross], compute)      # prepočet vráti aj iné tipy zápasu (napr. pokrytie osi)
        assert not any(sb.market == "crossot_home" for sb in out) and engine.refreshed == [FID]
        # čerstvé trhy: víťaz do rozhodnutia už nie je v ponuke -> starý kurz zmizne aj surebet
        t = time.time()
        fresh_view = hockey_view(t, at=t)              # čerstvé trhy bez „víťaza do rozhodnutia“ (0w-0d)
        no_h2h = replace(fresh_view, markets=tuple(m for m in fresh_view.markets
                                                  if m.market_type_id != "ufo:mtyp:0w-0d"))
        engine.next_refresh = [no_h2h]
        out = main._verify_ingest([cross], compute)
        assert not any(sb.market.startswith("crossot") for sb in out), out
        assert all(q.updated > time.time() - 5 for outs in events[0].markets.values() for quotes in outs.values()
                   for q in quotes if q.bookmaker == "FortunaSK")
        # strop na sken: INGEST_VERIFY_MAX=1 obnoví najviac jeden zápas, ale boost dostanú všetky
        config.INGEST_VERIFY_MAX = 1
        stale()
        engine.refreshed.clear()
        engine.next_refresh = None                    # druhý refresh už v teste netreba
        twin = replace(cross, event=replace(events[0], id="b365:2"))
        main._verify_ingest([cross, twin], compute)
        assert len(engine.refreshed) == 1, engine.refreshed
        assert engine.boosted[-1] == {FID}
        # INGEST_VERIFY_AGE_SEC=0 overovanie vypína (nie „over všetko“): žiadny request, boost ostáva
        config.INGEST_VERIFY_MAX, config.INGEST_VERIFY_AGE_SEC = 5, 0
        engine.refreshed.clear()
        assert main._verify_ingest([cross], compute) == [cross] and engine.refreshed == []
        assert engine.boosted[-1] == {FID}
    finally:
        config.BOOKMAKERS, config.INGEST_VERIFY_AGE_SEC, config.INGEST_VERIFY_MAX = keep
        if saved is None:
            runtime._RUNNERS.pop("fortuna", None)
        else:
            runtime._RUNNERS["fortuna"] = saved


def test_recorded_is_offline_and_valid():
    """`recorded()` pre `ingestion evidence`: všetky zachytenia, platný kontrakt, opakovateľné bez hodín."""
    recording = dict(recorded())
    assert set(recording) == {"detail_1xn-014.json.gz", "detail_1xn-022.json", "detail_1xn-027.json",
                             "detail_1xn-0bo.json[896]", "detail_1xn-0bo.json[1371]", "detail_live_1xn-28z.json",
                             "overview_prematch.json", "overview_live.json",
                             *(f"overview_batching.json[{n}]" for n in range(1, 6)),
                             "ws_354.jsonl (final state)", "ws_1310.jsonl (final state)"}, sorted(recording)
    assert testkit.recorded_problems(recorded()) == []
    assert len(recording["overview_prematch.json"]) == 59           # 59 zapasov struktury
    assert [len(recording[f"overview_batching.json[{n}]"]) for n in range(1, 6)] == [1, 1, 2, 2, 2]
    for label, fixtures in recording.items():
        assert fixtures, label
        for fx in fixtures:
            assert fixture_problems(fx) == [] and bad_markets(fx) == {} and fx.max_age > 0, (label, fx.id)
    gold = recording["detail_1xn-014.json.gz"][0]
    assert len(gold.markets) == 1706 and sum(len(m.selections) for m in gold.markets) == 2796
    # `recorded()` nesmie nikde siahnuť na hodiny (ani na sieť): dôkaz vyhodením výnimky z `time.time`
    real_time = time.time

    def boom():
        raise AssertionError("recorded() nesmie čítať hodiny")

    time.time = boom
    try:
        again = dict(recorded())
    finally:
        time.time = real_time
    assert again == recording      # deterministické: rovnaké zápasy aj hodnoty, bez hodín


def test_wave1_classification_expansion():
    """Overí nové pravidlá klasifikácie (basketbal, hádzaná, tenis, volejbal, stolný tenis, e-športy),
    oddelenie klasifikácie od settlement kompatibility, `esport_game`, dynamický `useful_overview_types`
    a zoskupené `review_evidence`."""
    from ... import settlement
    from ...ingestion import semantics
    from .mapping import ESPORT_GAMES, prematch_priority, review_evidence, useful_overview_types

    def mkt(fid: str, mid: str, tid: str, name: str, outs: list[tuple[str, float]],
            grp: str = "", line: float | None = None, type_name: str | None = None) -> FMarket:
        params = {"handicap": str(line)} if line is not None and any("(" in n for n, _ in outs) else {}
        return FMarket(
            id=mid, fixture_id=fid, market_type_id=tid, name=name, type_name=type_name or name,
            status="OPEN", received_at=NOW, endpoint="detail", group=grp, line=line, params=params,
            outcomes=tuple(FOutcome(f"{mid}:{i}", n, p, "OPEN") for i, (n, p) in enumerate(outs)),
        )

    # 1. Basketbal (vrátane predĺženia vs. riadny hrací čas, štvrtina, polčas, tímové totals, HT/FT)
    bb = FFixture(id="ufo:mtch:bb1", name="Lakers - Celtics", sport_id="ufo:sprt:0i", kind="PREMATCH",
                  start_ms=int((NOW + 7200) * 1000), link="https://www.ifortuna.sk/stavkovanie/basketbal/bb1",
                  participants=(Participant("Lakers", 1), Participant("Celtics", 2)))
    bb_mkts = (
        mkt(bb.id, "b0", "ufo:mtyp:0i-00", "Výsledok zápasu", [("1", 1.9), ("0", 12.0), ("2", 2.0)], "match"),
        mkt(bb.id, "b1", "ufo:mtyp:0i-04", "Víťaz zápasu (vrátane predĺženia)", [("1", 1.85), ("2", 1.95)], "winner_(including_overtime)"),
        mkt(bb.id, "b2", "ufo:mtyp:0i-06", "Handicap -3.5 (vrátane predĺženia)", [("1 (-3.5)", 1.9), ("2 (+3.5)", 1.9)], "handicap_(including_overtime)", -3.5),
        mkt(bb.id, "b3", "ufo:mtyp:0i-07", "Počet bodov 215.5 (vrátane predĺženia)", [("menej ako 215.5", 1.9), ("viac ako 215.5", 1.9)], "total_points_(including_overtime)", 215.5),
        mkt(bb.id, "b4", "ufo:mtyp:0i-08", "Lakers počet bodov 108.5 (vrátane predĺženia)", [("menej ako 108.5", 1.9), ("viac ako 108.5", 1.9)], "home_team_total", 108.5, type_name="Lakers počet bodov (vrátane predĺženia)"),
        mkt(bb.id, "b5", "ufo:mtyp:0i-09", "Celtics počet bodov 106.5 (vrátane predĺženia)", [("menej ako 106.5", 1.9), ("viac ako 106.5", 1.9)], "away_team_total", 106.5, type_name="Celtics počet bodov (vrátane predĺženia)"),
        mkt(bb.id, "b6", "ufo:mtyp:0i-0j", "1. polčas handicap -1.5", [("1 (-1.5)", 1.9), ("2 (+1.5)", 1.9)], "1st_half:_handicap", -1.5),
        mkt(bb.id, "b7", "ufo:mtyp:0i-0k", "1. polčas počet bodov 107.5", [("menej ako 107.5", 1.9), ("viac ako 107.5", 1.9)], "1st_half:_total_points", 107.5),
        mkt(bb.id, "b8", "ufo:mtyp:0i-1b", "1. štvrtina handicap -0.5", [("1 (-0.5)", 1.9), ("2 (+0.5)", 1.9)], "quarter_1:_handicap", -0.5),
        mkt(bb.id, "b9", "ufo:mtyp:0i-0g", "Polčas/zápas", [("1/1", 2.5), ("1/0", 20.0), ("1/2", 5.0),
                                                           ("0/1", 12.0), ("0/0", 50.0), ("0/2", 12.0),
                                                           ("2/1", 5.0), ("2/0", 20.0), ("2/2", 2.6)], "half_time/full_time"),
    )
    bfx = mapping.fixture(bb, "NBA", bb_mkts, live=False, confirmed_at=NOW, max_age=300.0)
    assert bfx.sport == "basketball"
    by_id = {m.id: m for m in bfx.markets}
    assert all(m.semantics is not None for m in by_id.values()), [(m.id, m.note) for m in by_id.values() if m.semantics is None]
    assert by_id["b0"].semantics.scope == "regulation" and by_id["b1"].semantics.scope == "overtime"
    assert by_id["b2"].semantics.family == "handicap" and by_id["b2"].semantics.line == -3.5 and by_id["b2"].semantics.scope == "overtime"
    assert by_id["b3"].semantics.family == "totals" and by_id["b3"].semantics.unit == "points"
    assert by_id["b4"].semantics.side == "home" and by_id["b5"].semantics.side == "away"
    assert by_id["b6"].semantics.period == "half1" and by_id["b8"].semantics.period == "quarter1"
    assert prematch_priority(bb, bb_mkts)[0] == "relevant"
    # Oddelenie klasifikácie od cross-bookmaker settlement kompatibility:
    em_key, _ = semantics.engine_market("basketball", by_id["b3"].semantics)
    assert em_key is not None and "215.5" in em_key
    assert settlement.settlement_status(em_key, "basketball", ["FortunaSK", "Nike"])[0] == settlement.UNVERIFIED

    # 2. Hádzaná (riadny hrací čas + 1./2. polčas)
    hb = FFixture(id="ufo:mtch:hb1", name="Kiel - Barcelona", sport_id="ufo:sprt:0y", kind="PREMATCH",
                  start_ms=int((NOW + 7200) * 1000),
                  participants=(Participant("Kiel", 1), Participant("Barcelona", 2)))
    hb_mkts = (
        mkt(hb.id, "h0", "ufo:mtyp:0y-00", "Zápas", [("1", 2.1), ("0", 8.0), ("2", 2.0)], "match"),
        mkt(hb.id, "h1", "ufo:mtyp:0y-01", "Dvojtip", [("10", 1.5), ("02", 1.45), ("12", 1.1)], "match_-_double_chance"),
        mkt(hb.id, "h2", "ufo:mtyp:0y-02", "Bez remízy", [("1", 1.9), ("2", 1.9)], "draw_no_bet"),
        mkt(hb.id, "h3", "ufo:mtyp:0y-04", "Handicap +1.5", [("1 (+1.5)", 1.85), ("2 (-1.5)", 1.95)], "match:_handicap", 1.5),
        mkt(hb.id, "h4", "ufo:mtyp:0y-05", "Počet gólov 58.5", [("menej ako 58.5", 1.9), ("viac ako 58.5", 1.9)], "total_goals", 58.5),
        mkt(hb.id, "h5", "ufo:mtyp:0y-0c", "1. polčas", [("1", 2.2), ("0", 6.0), ("2", 2.1)], "1st_half"),
        mkt(hb.id, "h6", "ufo:mtyp:0y-0g", "1. polčas počet gólov 28.5", [("menej ako 28.5", 1.9), ("viac ako 28.5", 1.9)], "1st_half_total_goals", 28.5),
    )
    hfx = mapping.fixture(hb, "Champions League", hb_mkts, live=False, confirmed_at=NOW, max_age=300.0)
    assert hfx.sport == "handball" and all(m.semantics is not None and m.semantics.scope == "regulation" for m in hfx.markets)
    assert prematch_priority(hb, hb_mkts)[0] == "relevant"

    # 3. Tenis (vrátane 0x-3o a záporného guardu 0x-3t!)
    tn = FFixture(id="ufo:mtch:tn1", name="Wehnelt K. - Novak D.", sport_id="ufo:sprt:0x", kind="PREMATCH",
                  start_ms=int((NOW + 7200) * 1000),
                  participants=(Participant("Wehnelt K.", 1), Participant("Novak D.", 2)))
    tn_mkts = (
        mkt(tn.id, "t0", "ufo:mtyp:0x-01", "Zápas", [("1", 1.7), ("2", 2.1)], "match"),
        mkt(tn.id, "t1", "ufo:mtyp:0x-02", "Handicap gemov -2.5", [("1 (-2.5)", 1.9), ("2 (+2.5)", 1.9)], "handicap_games", -2.5),
        mkt(tn.id, "t2", "ufo:mtyp:0x-03", "Handicap setov -1.5", [("1 (-1.5)", 2.4), ("2 (+1.5)", 1.55)], "handicap_sets", -1.5),
        mkt(tn.id, "t3", "ufo:mtyp:0x-04", "Počet gemov 22.5", [("menej ako 22.5", 1.85), ("viac ako 22.5", 1.95)], "total_games", 22.5),
        mkt(tn.id, "t4", "ufo:mtyp:0x-05", "Wehnelt K.: počet gemov", [("menej ako 12.5", 1.8), ("viac ako 12.5", 2.0)], "", 12.5, type_name="Wehnelt K.: počet gemov"),
        mkt(tn.id, "t5", "ufo:mtyp:0x-3o", "1. set", [("1", 1.75), ("2", 2.05)], "1st_set"),
        mkt(tn.id, "t6", "ufo:mtyp:0x-0g", "1. set počet gemov 9.5", [("menej ako 9.5", 1.9), ("viac ako 9.5", 1.9)], "1st_set:_games_total", 9.5),
        mkt(tn.id, "t7", "ufo:mtyp:0x-3t", "Víťaz (vrátenie pri prehre 1:2)", [("1", 1.5), ("2", 2.4)], "special"),
    )
    tfx = mapping.fixture(tn, "ITF", tn_mkts, live=False, confirmed_at=NOW, max_age=300.0)
    tby = {m.id: m for m in tfx.markets}
    for k in ("t0", "t1", "t2", "t3", "t4", "t5", "t6"):
        assert tby[k].semantics is not None, f"tenis {k} má byť klasifikovaný ({tby[k].note})"
    assert tby["t4"].semantics.side == "home" and tby["t4"].semantics.unit == "games"
    assert tby["t7"].semantics is None and "vrátenie" in (tby["t7"].note or "")

    # 4. Volejbal & stolný tenis
    vb = FFixture(id="ufo:mtch:vb1", name="Bielsko Biala - Chemik Police", sport_id="ufo:sprt:0m", kind="PREMATCH",
                  start_ms=int((NOW + 7200) * 1000),
                  participants=(Participant("Bielsko Biala", 1), Participant("Chemik Police", 2)))
    vb_mkts = (
        mkt(vb.id, "v0", "ufo:mtyp:0m-01", "Handicap sety +2.5", [("Bielsko Biala +2.5", 1.4), ("Chemik Police -2.5", 2.8)], "sets_handicap", 2.5),
        mkt(vb.id, "v1", "ufo:mtyp:0m-0d", "1. set počet bodov 45.5", [("menej ako 45.5", 1.9), ("viac ako 45.5", 1.9)], "1st_set_total_points", 45.5),
    )
    vfx = mapping.fixture(vb, "PL", vb_mkts, live=False, confirmed_at=NOW, max_age=300.0)
    assert all(m.semantics is not None for m in vfx.markets)

    tt = FFixture(id="ufo:mtch:tt1", name="Novak - Dvorak", sport_id="ufo:sprt:0j", kind="PREMATCH",
                  start_ms=int((NOW + 7200) * 1000),
                  participants=(Participant("Novak", 1), Participant("Dvorak", 2)))
    tt_mkts = (mkt(tt.id, "tt0", "ufo:mtyp:0j-00", "Zápas", [("1", 1.8), ("2", 2.0)], "match"),
               mkt(tt.id, "tt1", "ufo:mtyp:0j-0b", "1. set počet bodov 18.5", [("menej ako 18.5", 1.9), ("viac ako 18.5", 1.9)], "1st_set_total_points", 18.5))
    ttfx = mapping.fixture(tt, "TT Cup", tt_mkts, live=False, confirmed_at=NOW, max_age=300.0)
    assert all(m.semantics is not None for m in ttfx.markets)
    cs = FFixture(id="ufo:mtch:cs1", name="Fortress - Rounds", sport_id="ufo:sprt:02", kind="PREMATCH",
                  start_ms=int((NOW + 7200) * 1000),
                  participants=(Participant("Fortress", 1), Participant("Rounds", 2)))
    cs_ok = mkt(cs.id, "c0", "ufo:mtyp:02-00", "Zápas", [("Fortress", 1.65), ("Rounds", 2.15)], "match")
    cs_bad = mkt(cs.id, "c1", "ufo:mtyp:02-00", "Zápas", [("InyTim", 1.65), ("Rounds", 2.15)], "match")
    csfx = mapping.fixture(cs, "ESL", (cs_ok, cs_bad), live=False, confirmed_at=NOW, max_age=300.0)
    assert csfx.sport == "esports" and csfx.extra.get("esport_game") == "cs"
    assert csfx.markets[0].semantics is not None and csfx.markets[1].semantics is None
    assert prematch_priority(cs, (cs_ok,))[0] == "relevant"
    for sid, expected_game in ESPORT_GAMES.items():
        efx = FFixture(id=f"ufo:mtch:e_{expected_game}", name="A - B", sport_id=sid, kind="PREMATCH",
                       start_ms=int((NOW + 7200) * 1000),
                       participants=(Participant("A", 1), Participant("B", 2)))
        assert mapping.fixture(efx, "Cup", (), live=False, confirmed_at=NOW, max_age=300.0).extra.get("esport_game") == expected_game

    # 6. Dynamický `useful_overview_types`
    got_bb = useful_overview_types("ufo:sprt:0i", ("ufo:mtyp:0i-00", "ufo:mtyp:0i-06", "ufo:mtyp:0i-99", "ufo:mtyp:unknown"))
    assert got_bb == ("ufo:mtyp:0i-00", "ufo:mtyp:0i-06")
    assert useful_overview_types("ufo:sprt:0x", ("ufo:mtyp:0x-01", "ufo:mtyp:0x-3t", "ufo:mtyp:0x-04")) == (
        "ufo:mtyp:0x-01", "ufo:mtyp:0x-04")
    assert useful_overview_types("ufo:sprt:0c", ("ufo:mtyp:0c-00",)) == ()   # nepodporovaný šport

    # 7. Zoskupené `review_evidence`: 400 neznámych trhov toho istého typu -> 1 záznam s occurrences=400
    views_400 = [
        FixtureView(
            fixture=FFixture(id=f"ufo:mtch:rev{i}", name="A - B", sport_id="ufo:sprt:0i", kind="PREMATCH",
                             start_ms=int((NOW + 7200) * 1000),
                             participants=(Participant("A", 1), Participant("B", 2))),
            league="NBA",
            markets=(mkt(f"ufo:mtch:rev{i}", f"m{i}", "ufo:mtyp:0i-99", "Neznámy basket trh", [("Ano", 1.8), ("Nie", 1.9)], "1st_half"),),
            markets_at=NOW, detail_at=NOW, overview_at=None, markets_endpoint="detail",
        )
        for i in range(400)
    ]
    ev = review_evidence(views_400, limit=50)
    assert len(ev) == 1
    assert ev[0]["occurrences"] == 400 and ev[0]["fixtures_seen"] == 400
    assert ev[0]["type_id"] == "ufo:mtyp:0i-99" and ev[0]["sport"] == "basketball"
    assert ev[0]["raw_labels"] == ["Ano", "Nie"] and ev[0]["representative_odds"]["Ano"] == 1.8

def test_wave1_srl_exclusion_and_defense_in_depth():
    """Overí presnú detekciu SRL bez falošných pozitív na e-športoch, S.r.l. ani podreťazcoch
    a zhodu s `bridge.export` (`srl_excluded`)."""
    from ...fortuna.model import is_srl_fixture, is_srl_tournament
    from ...ingestion import bridge
    from ...ingestion.store import OddsStore

    # Pozitívne SRL signály
    assert is_srl_tournament(FTournament("t1", "Premier League SRL", sport_id="ufo:sprt:00")) is True
    assert is_srl_tournament(FTournament("t2", "ATP Simulated Reality", sport_id="ufo:sprt:0x")) is True
    assert is_srl_tournament(FTournament("t3", "Liga", seo="premier-league-srl", sport_id="ufo:sprt:00")) is True
    srl_fx = FFixture(id="ufo:mtch:srl1", name="Gaziantep SRL - Fenerbahce SRL", sport_id="ufo:sprt:00",
                      kind="PREMATCH", start_ms=int((NOW + 3600) * 1000),
                      participants=(Participant("Gaziantep SRL", 1), Participant("Fenerbahce SRL", 2)))
    assert is_srl_fixture(srl_fx, league="Turecko 1. liga") is True

    # Negatívne prípady (nesmú byť vylúčené!)
    assert is_srl_tournament(FTournament("te", "SRL Open Cup", sport_id="ufo:sprt:02")) is False
    esport_fx = FFixture(id="ufo:mtch:es1", name="Team SRL - Astralis", sport_id="ufo:sprt:02", kind="PREMATCH",
                         start_ms=int((NOW + 3600) * 1000),
                         participants=(Participant("Team SRL", 1), Participant("Astralis", 2)))
    assert is_srl_fixture(esport_fx, league="SRL Masters") is False
    substr_fx = FFixture(id="ufo:mtch:sub1", name="Isrl United - AC Milan S.r.l.", sport_id="ufo:sprt:00",
                         kind="PREMATCH", start_ms=int((NOW + 3600) * 1000),
                         participants=(Participant("Isrl United", 1), Participant("AC Milan S.r.l.", 2)))
    assert is_srl_fixture(substr_fx, league="Serie A") is False
    virtual_non_srl = FFixture(id="ufo:mtch:ef1", name="Real Madrid (Kuba) - PSG (Luka)", sport_id="ufo:sprt:0c",
                               kind="PREMATCH", start_ms=int((NOW + 3600) * 1000),
                               participants=(Participant("Real Madrid (Kuba)", 1), Participant("PSG (Luka)", 2)))
    assert is_srl_fixture(virtual_non_srl, league="eFutbal Liga") is False

    # Defense-in-depth cez mapping.fixture() -> extra["srl"] = True -> bridge.export srl_excluded
    m = FMarket(id="m1", fixture_id=srl_fx.id, market_type_id="ufo:mtyp:00-00", name="Zápas", status="OPEN",
                received_at=NOW, endpoint="detail",
                outcomes=(FOutcome("o1", "1", 2.0, "OPEN"), FOutcome("o2", "0", 3.2, "OPEN"), FOutcome("o3", "2", 3.5, "OPEN")))
    mapped = mapping.fixture(srl_fx, "Premier League SRL", (m,), live=False, confirmed_at=NOW, max_age=300.0)
    assert mapped.extra.get("srl") is True
    from ...ingestion.adapter import BatchBuilder, Item
    from ...ingestion.contract import Coverage, Health
    store = OddsStore(clock=lambda: NOW)
    b = BatchBuilder("FortunaSK", "prematch", lambda: NOW).build(
        [Item(mapped.id, False, mapped, lambda: mapped)], Health("connected", True), Coverage(complete=True))
    store.apply(b)
    events, report = bridge.export(store, "FortunaSK", False, NOW)
    assert events == [] and report.fixture_rejections.get("srl_excluded", 0) >= 1


def test_wave1_shared_contracts_c2_c4_c5_c7_c13():
    """Overí napojenie Fortuny na zdieľané kontrakty Vlny 0: C2 (unified_300s vs legacy), C4 (RefreshResult),
    C5 (SourceCapabilities), C7 (bookmaker_config + fail-closed proxy), C13 (DeepLinkCapabilities + URL validácia)."""
    from ...bookmaker_config import BookmakerEffectiveConfig, ProxySpec
    from ...ingestion.freshness import PrematchFreshnessPolicy
    from ...ingestion.refresh import (
        RefreshRequest,
        RefreshResult,
        STATUS_NOT_FOUND,
        STATUS_REFRESHED,
        STATUS_SOURCE_UNAVAILABLE,
        STATUS_TIMEOUT,
        call_adapter_refresh,
    )

    clock = Clock(NOW)
    v = hockey_view(NOW)
    eng = FakeEngine([v], interval=300.0)

    # C2: legacy vs unified_300s
    ad_legacy = FortunaAdapter(eng, clock=clock, threads=False, cycle_sec=300.0, max_age_factor=2.0,
                               freshness_policy=PrematchFreshnessPolicy(mode="legacy"))
    ad_unified = FortunaAdapter(eng, clock=clock, threads=False, cycle_sec=300.0, max_age_factor=2.0,
                                freshness_policy=PrematchFreshnessPolicy(mode="unified_300s", candidate_ttl_sec=300.0))
    b_leg = ad_legacy.collect()[0].fixtures[0]
    b_uni = ad_unified.collect()[0].fixtures[0]
    assert b_leg.max_age == 600.0                    # 2 × 300 s (legacy)
    assert b_uni.max_age == 300.0                    # unified 300 s strop
    assert ad_unified.status()["freshness_policy"]["mode"] == "unified_300s"

    # C5: SourceCapabilities
    caps = ad_unified.capabilities()
    assert caps.transport == "native_http" and caps.supports_single_fixture_refresh is True
    assert caps.supports_live_push is False

    # C13: DeepLinkCapabilities + validácia URL (odmietnutie cudzej domény a prihlasovacích údajov)
    dl = ad_unified.deep_link_capabilities()
    assert dl.event_link is True and dl.market_link is False and dl.prefill_betslip is False
    assert "www.ifortuna.sk" in dl.allowed_domains
    from ...ingestion.deeplink import validate_bookmaker_url
    bad_urls = ("https://evil.example/match/1", "https://user:pass@www.ifortuna.sk/match/1", "javascript:alert(1)")
    for bad in bad_urls:
        ok, _reason = validate_bookmaker_url(bad, dl.allowed_domains)
        assert ok is False, bad
    good_fx = FFixture(id="ufo:mtch:goodurl", name="A - B", sport_id="ufo:sprt:0w", kind="PREMATCH",
                       start_ms=int((NOW + 3600) * 1000),
                       participants=(Participant("A", 1), Participant("B", 2)),
                       sport_seo="hokej", category_seo="usa", tournament_seo="nhl", seo="zapas-1")
    good_eng = FakeEngine([FixtureView(good_fx, "NHL", hockey_view(NOW).markets, NOW, NOW, None, "detail")])
    ad_link = FortunaAdapter(good_eng, clock=clock, threads=False)
    ad_link.collect()
    target = ad_link.resolve_link("ufo:mtch:goodurl", verified=False)
    assert target is not None and target.best_navigation_url == target.event_url
    assert target.event_url == "https://www.ifortuna.sk/stavkovanie/hokej/usa/nhl/zapas-1"
    assert target.market_url is None and target.betslip_url is None and dict(target.prefill_params) == {}
    # C4: call_adapter_refresh -> RefreshResult (vrátane unavailable/timeout/not_found/refreshed)
    class DetailedFakeEngine(FakeEngine):
        def __init__(self, views):
            super().__init__(views)
            self.mode = "ok"
        def refresh_fixture_detailed(self, fid, *, market_ids=None, deadline_ms=None, force_fresh=False):
            if self.mode == "paused":
                return {"status": STATUS_SOURCE_UNAVAILABLE, "view": None, "deduplicated": False,
                        "elapsed_ms": 0, "error": "http_paused", "source_state": "DEGRADED"}
            if self.mode == "timeout":
                return {"status": STATUS_TIMEOUT, "view": None, "deduplicated": False,
                        "elapsed_ms": 0, "error": "deadline_exceeded", "source_state": "HEALTHY"}
            if fid != FID:
                return {"status": STATUS_NOT_FOUND, "view": None, "deduplicated": False,
                        "elapsed_ms": 1, "error": "fixture_not_found", "source_state": "HEALTHY"}
            return {"status": STATUS_REFRESHED, "view": self._views[0], "deduplicated": not force_fresh,
                    "elapsed_ms": 12, "error": None, "source_state": "HEALTHY"}

    deng = DetailedFakeEngine([v])
    dad = FortunaAdapter(deng, clock=clock, threads=False)
    first_mid = v.markets[0].id
    req = RefreshRequest(bookmaker="FortunaSK", fixture_id=FID, market_ids=(first_mid,), force_fresh=True)
    res = call_adapter_refresh(dad, req)
    assert isinstance(res, RefreshResult) and res.status == STATUS_REFRESHED and res.deduplicated is False
    assert first_mid in res.markets and res.matched_requested_markets is True
    deng.mode = "paused"
    res_p = call_adapter_refresh(dad, req)
    assert isinstance(res_p, RefreshResult) and res_p.status == STATUS_SOURCE_UNAVAILABLE
    deng.mode = "timeout"
    res_t = call_adapter_refresh(dad, req)
    assert isinstance(res_t, RefreshResult) and res_t.status == STATUS_TIMEOUT
    deng.mode = "ok"
    res_nf = call_adapter_refresh(dad, RefreshRequest(bookmaker="FortunaSK", fixture_id="ufo:mtch:missing"))
    assert isinstance(res_nf, RefreshResult) and res_nf.status == STATUS_NOT_FOUND

    # C7: build() s centrálnou konfiguráciou (20 req/s, unified_300s) a fail-closed proxy
    from ...bookmaker_config import load_bookmaker_config
    central = replace(
        load_bookmaker_config().get("fortuna"),
        workers=4,
        effective_ceiling_rps=20.0,
        freshness=PrematchFreshnessPolicy(mode="unified_300s", candidate_ttl_sec=300.0),
        srl_exclusion=True,
        proxy=ProxySpec(mode="direct"),
        capabilities_override={"side_batch": 40, "side_type_cap": 32},
    )
    built = build(bookmaker_config=central)
    st = built.status()
    assert st["freshness_policy"]["mode"] == "unified_300s"
    assert st["prematch"]["http"]["adaptive_rate"]["hard_max_rps"] == 20.0
    assert st["prematch"]["markets"]["side"]["configured"] == 40
    assert st["prematch"]["markets"]["side"]["types_filtered"] is True

    # Fail-closed pri non-direct proxy bez zdieľaného proxy transportu
    proxied = replace(central, proxy=ProxySpec(mode="http", host="proxy.internal", port=8080))
    try:
        build(bookmaker_config=proxied)
        assert False, "non-direct proxy musí zlyhať fail-closed"
    except RuntimeError as exc:
        assert "proxy" in str(exc).lower()


def test_wave1_http_redirects_fail_closed():
    """FortunaHTTP má predvolene `redirects=False` – HTTP 302 sa nesleduje, ale zablokuje fail-closed."""
    from ...fortuna.api import FortunaHTTP

    seen_kwargs = []

    class RedirectSession:
        headers: dict = {}
        def get(self, url, params=None, timeout=None, stream=False, **kw):
            seen_kwargs.append(kw)
            class Resp:
                status_code = 302
                headers = {"Location": "https://offline.ifortuna.sk/maintenance"}
                history = ()
                url = "https://api.ifortuna.sk/offer/test"
                def iter_content(self, chunk_size=0):
                    return iter(())
                def close(self):
                    pass
            return Resp()

    http = FortunaHTTP("https://api.ifortuna.sk/offer", min_interval=0.0, session=RedirectSession())
    res = http.get("/test", "test")
    assert not res.ok and res.error == "blocked"
    assert seen_kwargs and seen_kwargs[0].get("allow_redirects") is False

def test_fuzz_mapping_regressions() -> None:
    from . import mapping as fmap

    raw_fx = {
        "id": "ufo:mtch:fuzz", "sportId": "ufo:sprt:00", "kind": "PREMATCH", "name": "Home FC - Away FC",
        "participants": [
            {"id": "h1", "name": "Home FC", "type": "HOME"},
            {"id": "a1", "name": "Away FC", "type": "AWAY"},
        ],
        "startDatetime": 10**400, "status": "ACTIVE", "hasMarkets": True,
        "sportradarIds": [None],
    }
    fx_model = parse_fixture(raw_fx, "rest", 1797158000.0)
    assert fx_model is not None
    huge_num = "9" * 4500
    huge_line = "9" * 400 + ".5"
    raw_mkts = [
        # 1. Negative total line must remain unclassified
        {
            "id": "m_neg_tot", "fixtureId": "ufo:mtch:fuzz", "marketTypeId": "ufo:mtyp:00-0u",
            "syntheticGroupKey": "total_goals_/_asian_total_goals", "name": "Počet gólov -2.5",
            "outcomes": [
                {"id": "o1", "name": "Viac ako -2.5", "odds": 1.9, "displayType": "OPEN"},
                {"id": "o2", "name": "Menej ako -2.5", "odds": 1.9, "displayType": "OPEN"},
            ],
        },
        # 2. Infinite total line must remain unclassified
        {
            "id": "m_inf_tot", "fixtureId": "ufo:mtch:fuzz", "marketTypeId": "ufo:mtyp:00-0u",
            "syntheticGroupKey": "total_goals_/_asian_total_goals", "name": f"Počet gólov {huge_line}",
            "outcomes": [
                {"id": "o1", "name": f"Viac ako {huge_line}", "odds": 1.9, "displayType": "OPEN"},
                {"id": "o2", "name": f"Menej ako {huge_line}", "odds": 1.9, "displayType": "OPEN"},
            ],
        },
        # 3. Huge euro handicap (>4300 digits) must not raise ValueError/OverflowError
        {
            "id": "m_euro", "fixtureId": "ufo:mtch:fuzz", "marketTypeId": "ufo:mtyp:00-61",
            "marketTypeName": f"Handicap v zápase {huge_num}:1", "name": f"Handicap v zápase {huge_num}:1",
            "outcomes": [
                {"id": "o1", "name": "1", "odds": 2.0, "displayType": "OPEN"},
                {"id": "o2", "name": "0", "odds": 3.0, "displayType": "OPEN"},
                {"id": "o3", "name": "2", "odds": 3.5, "displayType": "OPEN"},
            ],
        },
        # 4. Reversed interval bounds ("5-2") and huge interval digits must fail closed
        {
            "id": "m_iv", "fixtureId": "ufo:mtch:fuzz", "marketTypeId": "ufo:mtyp:00-24",
            "syntheticGroupKey": "multigoals", "name": "Multigóly",
            "outcomes": [
                {"id": "o1", "name": "5-2", "odds": 2.5, "displayType": "OPEN"},
                {"id": "o2", "name": "1-3", "odds": 1.8, "displayType": "OPEN"},
            ],
        },
        {
            "id": "m_iv_big", "fixtureId": "ufo:mtch:fuzz", "marketTypeId": "ufo:mtyp:00-09",
            "syntheticGroupKey": "winning_margin", "name": "Víťazný náskok",
            "outcomes": [
                {"id": "o1", "name": f"1.tím o {huge_num}", "odds": 2.5, "displayType": "OPEN"},
            ],
        },
        # 5. Combo infinite line must fail closed
        {
            "id": "m_combo", "fixtureId": "ufo:mtch:fuzz", "marketTypeId": "ufo:mtyp:00-1l",
            "syntheticGroupKey": "match_result/total_goals", "name": f"Výsledok/góly {huge_line}",
            "outcomes": [
                {"id": "o1", "name": f"1/+ {huge_line}", "odds": 2.5, "displayType": "OPEN"},
                {"id": "o2", "name": f"1/- {huge_line}", "odds": 4.0, "displayType": "OPEN"},
            ],
        },
        # 6. Duplicate outcome IDs & duplicate market IDs must not violate contract
        {
            "id": "m_dup", "fixtureId": "ufo:mtch:fuzz", "marketTypeId": "ufo:mtyp:00-00",
            "syntheticGroupKey": "match", "name": "Výsledok zápasu",
            "outcomes": [
                {"id": "same_o", "name": "1", "odds": 2.1, "displayType": "OPEN"},
                {"id": "same_o", "name": "0", "odds": 3.2, "displayType": "OPEN"},
                {"id": "o3", "name": "2", "odds": 3.5, "displayType": "OPEN"},
            ],
        },
        {
            "id": "m_dup", "fixtureId": "ufo:mtch:fuzz", "marketTypeId": "ufo:mtyp:00-00",
            "syntheticGroupKey": "match", "name": "Výsledok zápasu",
            "outcomes": [
                {"id": "o1", "name": "1", "odds": 2.1, "displayType": "OPEN"},
                {"id": "o2", "name": "0", "odds": 3.2, "displayType": "OPEN"},
                {"id": "o3", "name": "2", "odds": 3.5, "displayType": "OPEN"},
            ],
        },
    ]
    mkts, _ = parse_markets(raw_mkts, "rest", "detail", 1797158000.0)
    contract_fx = fmap.fixture(fx_model, "Liga", mkts, live=False, confirmed_at=1797158000.0, max_age=300.0)
    assert fixture_problems(contract_fx) == [], fixture_problems(contract_fx)
    assert bad_markets(contract_fx) == {}, bad_markets(contract_fx)
    assert contract_fx.start is None
    assert contract_fx.refs == {}
    for mid in ("m_neg_tot", "m_inf_tot", "m_euro", "m_iv", "m_iv_big", "m_combo", "m_dup"):
        m = next(x for x in contract_fx.markets if x.id == mid)
        assert m.semantics is None, (mid, m.semantics)


def test_wave2b_oddeven_and_corners() -> None:
    """Wave 2B: Fortuna odd_even (00-19/1a/1b/2m, 0w-0a) a futbalové rohy (00-0e/0h/0i/0j/0k/0l/0m/0n/0p/0t/0v/0w/0x)
    – polarita, znamienko AH, izolácia rohov od gólov v arbitráži a completed=='unverified' v settlement_tiers."""
    from ... import arbitrage as arb
    from ...ingestion.semantics import engine_market
    from ...settlement_tiers import _proof, settlement_tiers

    def _sem_dict(s: Semantics) -> dict:
        return {k: getattr(s, k) for k in Semantics.__dataclass_fields__}

    def _full_leg(bk: str, tid: str, mname: str, sname: str, out: str, s: Semantics) -> dict:
        return {
            "bookmaker": bk, "source": "prematch", "family": bk, "type_id": tid,
            "fixture": f"f_{bk}", "market_id": f"m_{bk}", "selection_id": f"s_{bk}_{out}",
            "event_name": "Turecko - Belgicko", "market_name": mname, "selection_name": sname,
            "outcome": out, "semantics": _sem_dict(s),
        }

    recs = dict(recorded())
    f014 = recs["detail_1xn-014.json.gz"][0]
    f027 = recs["detail_1xn-027.json"][0]
    f022 = recs["detail_1xn-022.json"][0]
    f28z = recs["detail_live_1xn-28z.json"][0]

    # 1. ODD_EVEN na reálnych záznamoch + prísna polarita (Nepárny == "odd", Párny == "even")
    oe_expected = [
        (f014, "ufo:mtyp:00-19", "soccer", "oddeven"),
        (f014, "ufo:mtyp:00-1a", "soccer", "home_oddeven"),
        (f014, "ufo:mtyp:00-1b", "soccer", "away_oddeven"),
        (f014, "ufo:mtyp:00-2m", "soccer", "1h_oddeven"),
        (f28z, "ufo:mtyp:00-19", "soccer", "oddeven"),
        (f022, "ufo:mtyp:0w-0a", "icehockey", "rt_oddeven"),
    ]
    for fx, tid, sp, want_key in oe_expected:
        ms = [m for m in fx.markets if m.type_id == tid]
        assert len(ms) == 1 and ms[0].semantics is not None, (fx.id, tid)
        assert engine_market(sp, ms[0].semantics) == (want_key, None), (tid, ms[0].semantics)
        role_by_name = {s.name: s.role for s in ms[0].selections}
        assert role_by_name == {"Nepárny": "odd", "Párny": "even"}, (tid, role_by_name)
        la = _full_leg("FortunaSK", tid, ms[0].name, "Nepárny", "odd", ms[0].semantics)
        lb = _full_leg("Tipos", "33", ms[0].name, "Pár", "even", ms[0].semantics)
        assert _proof(sp, la) is None and settlement_tiers(sp, want_key, [la, lb])["completed"] == "unverified", (sp, want_key)

    # Negatívne ODD_EVEN: cudzí label, zlý group, neúplný pár -> neklasifikované
    assert mapping.classify(*_typed("zápas: súčet gólov", [("Pár", 1.9), ("Nepár", 1.9)], "ufo:mtyp:00-19",
                                    "Súčet gólov", group="odd/even_goals"))[0] is None
    assert mapping.classify(*_typed("zápas: súčet gólov", [("Nepárny", 1.9), ("Párny", 1.9)], "ufo:mtyp:00-19",
                                    "Súčet gólov", group="1st_half:_odd/even_goals"))[0] is None
    assert mapping.classify(*_typed("zápas: súčet gólov", [("Nepárny", 1.9)], "ufo:mtyp:00-19",
                                    "Súčet gólov", group="odd/even_goals"))[0] is None

    # 2. Futbalové rohy na detail_1xn-014 a detail_1xn-027
    corners_014 = {
        "ufo:mtyp:00-0i": (5, "corners_totals_9.5"),
        "ufo:mtyp:00-0t": (3, "1h_corners_totals_4.5"),
        "ufo:mtyp:00-0j": (5, "home_corners_totals_4.5"),
        "ufo:mtyp:00-0k": (5, "away_corners_totals_5.5"),
        "ufo:mtyp:00-0h": (3, "corners_ah_+0.5"),
        "ufo:mtyp:00-0e": (1, "corners_eh_0.0"),
        "ufo:mtyp:00-0p": (1, "1h_corners_eh_0.0"),
        "ufo:mtyp:00-0l": (1, "corners_range"),
        "ufo:mtyp:00-0m": (1, "home_corners_range"),
        "ufo:mtyp:00-0n": (1, "away_corners_range"),
        "ufo:mtyp:00-0v": (1, "home_1h_corners_range"),
        "ufo:mtyp:00-0w": (1, "away_1h_corners_range"),
    }
    for tid, (want_n, sample_key) in corners_014.items():
        ms = [m for m in f014.markets if m.type_id == tid]
        assert len(ms) == want_n and all(m.semantics is not None for m in ms), (tid, len(ms))
        keys = {engine_market("soccer", m.semantics)[0] for m in ms}
        assert sample_key in keys and None not in keys, (tid, keys)
        # settlement_tiers musí pre všetky nové rohové trhy vrátiť completed == "unverified"
        m0 = ms[0]
        k0 = engine_market("soccer", m0.semantics)[0]
        sels = m0.selections[:2] if m0.semantics.family == "range" else m0.selections
        legs = [_full_leg("FortunaSK" if i == 0 else "Tipos", tid, m0.name, s.name, s.role, m0.semantics)
                for i, s in enumerate(sels)]
        assert _proof("soccer", legs[0]) is None and settlement_tiers("soccer", k0, legs)["completed"] == "unverified", (tid, k0)
    # 00-0x (1H corner range) na detail_1xn-027.json
    m0x = [m for m in f027.markets if m.type_id == "ufo:mtyp:00-0x"]
    assert len(m0x) == 1 and engine_market("soccer", m0x[0].semantics) == ("1h_corners_range", None)
    l0x_a = _full_leg("FortunaSK", "ufo:mtyp:00-0x", m0x[0].name, "0-4", "0:4", m0x[0].semantics)
    l0x_b = _full_leg("Tipos", "222", m0x[0].name, "5-6", "5:6", m0x[0].semantics)
    assert _proof("soccer", l0x_a) is None and settlement_tiers("soccer", "1h_corners_range", [l0x_a, l0x_b])["completed"] == "unverified"

    # Kontrola znamienka corners AH na 00-0h (Turecko vs Belgicko: Belgicko favorit na rohy 00-0e 1,88 vs 2,20;
    # 00-0h '1 (+0.5)' = 1,80 / '2 (-0.5)' = 1,90 -> čiara domácich +0.5)
    ah05 = next(m for m in f014.markets if m.type_id == "ufo:mtyp:00-0h" and m.semantics.line == 0.5)
    assert {s.name: s.role for s in ah05.selections} == {"1 (+0.5)": "home", "2 (-0.5)": "away"}
    # 00-0p (1H viac rohov s menami tímov + Rovnako)
    m0p = next(m for m in f014.markets if m.type_id == "ufo:mtyp:00-0p")
    assert {s.name: s.role for s in m0p.selections} == {"Turecko": "home", "Rovnako": "draw", "Belgicko": "away"}
    m0p_27 = next(m for m in f027.markets if m.type_id == "ufo:mtyp:00-0p")
    assert {s.name: s.role for s in m0p_27.selections} == {"Albánsko": "home", "Rovnako": "draw", "Fínsko": "away"}

    # 3. Karty (00-l5/l6/lk/p4/p5) a 1. roh (00-0f) musia ostať neklasifikované!
    for bad_tid in ("ufo:mtyp:00-l5", "ufo:mtyp:00-l6", "ufo:mtyp:00-lk", "ufo:mtyp:00-p4", "ufo:mtyp:00-p5",
                    "ufo:mtyp:00-0f", "ufo:mtyp:00-r8", "ufo:mtyp:00-r9"):
        bad_ms = [m for m in f014.markets if m.type_id == bad_tid]
        assert all(m.semantics is None for m in bad_ms), (bad_tid, bad_ms)

    # 4. Negatívne testy: nefutbalový šport na rohoch, nesediaci specifiers.teamId, neznámy specifier
    fx_h, m_hc = _typed("Počet rohových kopov v zápase 9.5", [("Viac ako 9.5", 1.9), ("Menej ako 9.5", 1.9)],
                        "ufo:mtyp:00-0i", "Počet rohových kopov v zápase", group="corners_total",
                        sport_id="ufo:sprt:0w")
    assert mapping.classify(fx_h, m_hc)[0] is None
    fx_sp, m_sp = _typed("Turecko počet rohových kopov v zápase", [("Viac ako 4.5", 1.9), ("Menej ako 4.5", 1.9)],
                         "ufo:mtyp:00-0j", "Turecko počet rohových kopov v zápase")
    fx_with_ids = replace(fx_sp, participants=(
        fm.Participant(id="ufo:team:home", name="Turecko", type="HOME"),
        fm.Participant(id="ufo:team:away", name="Belgicko", type="AWAY"),
    ))
    assert mapping.classify(fx_with_ids, replace(m_sp, specifiers={"teamId": "ufo:team:home"}))[0] is not None
    assert mapping.classify(fx_with_ids, replace(m_sp, specifiers={"teamId": "ufo:team:away"}))[0] is None
    assert mapping.classify(fx_with_ids, replace(m_sp, specifiers={"teamId": "ufo:team:home", "x": "1"}))[0] is None

    # 5. Arbitrážna izolácia: rohy sa NESMÚ krížovo párovať s gólmi; validný rohový/oddeven arb prejde
    ev_mix = arb.Event(
        id="e_mix", sport="soccer", league="L", home="Turecko", away="Belgicko", start=1700000000.0,
        markets={
            "corners_totals_9.5": {"over": [arb.Quote("FortunaSK", 2.50)]},
            "totals_9.5": {"under": [arb.Quote("Tipos", 2.50)]},
            "corners_ah_-1.5": {"home": [arb.Quote("FortunaSK", 2.50)]},
            "ah_-1.5": {"away": [arb.Quote("Tipos", 2.50)]},
            "corners_eh_0.0": {"home": [arb.Quote("FortunaSK", 2.50)]},
            "dc": {"X2": [arb.Quote("Tipos", 2.50)]},
            "oddeven": {"odd": [arb.Quote("FortunaSK", 2.50)]},
            "1h_oddeven": {"even": [arb.Quote("Tipos", 2.50)]},
        },
    )
    assert arb.find_surebets([ev_mix]) == []
    ev_ok = arb.Event(
        id="e_ok", sport="soccer", league="L", home="Turecko", away="Belgicko", start=1700000000.0,
        markets={
            "corners_totals_9.5": {"over": [arb.Quote("FortunaSK", 2.15)], "under": [arb.Quote("Tipos", 2.15)]},
            "oddeven": {"odd": [arb.Quote("FortunaSK", 2.15)], "even": [arb.Quote("Tipos", 2.15)]},
        },
    )
    assert {sb.market for sb in arb.find_surebets([ev_ok])} == {"corners_totals_9.5", "oddeven"}


def test_prematch_health_healthy_vs_degraded():
    """Zdravá Fortuna s drobným posunom katalógu hlási Health(True, 'ok'); skutočná degradácia ostáva."""
    clock = Clock(NOW)

    def healthy_drift_status(**over):
        st = {
            "state": "DEGRADED",
            "complete": False,
            "reasons": [
                "zápasy ešte nemajú snímku trhov: 1 (ufo:mtch:novy)",
                "turnaj Test (ufo:tour:x) nedoručil všetky zápasy (deklarované 5, prijaté 4)",
            ],
            "sports": {"listed": 30, "with_matches": 25, "ok_at": NOW - 20.0, "error": None,
                       "tournaments": {"ok": 25, "failed": 0, "pending": 0}},
            "tournaments": {"listed": 400, "fetched_ok": 399, "failed": 1, "pending": 0,
                            "never_fetched": 0, "filtered": 0, "non_match": 0},
            "fixtures": {"prematch": 1847, "never_fetched": 1, "fresh": 1845, "overdue": 1,
                         "max_overdue_sec": 8.0, "prematch_sports": 25, "prematch_tournaments": 399},
            "coverage": {"discovery_complete": False, "eligible": 1847, "covered": 1846,
                         "with_detail": 1846, "first_complete_sec": 12.0},
            "markets": {"mode": "detail", "detail_supported": True},
            "http": {"requests": 5000, "consecutive_failures": 0, "terminal": False,
                     "paused_until": None, "pause_reason": None,
                     "adaptive_rate": {"observed_rps": 15.38, "error_rate": 0.0,
                                       "sample_count": 200, "backoff_until": None}},
        }
        st.update(over)
        return st

    # 1. Zdravá Fortuna s 1 nepokrytým zápasom, 1 count mismatch a 1 padnutým turnajom z 400 -> ok,
    #    pričom Coverage.complete ostáva False.
    adapter, engine, _store = prematch_adapter([hockey_view(NOW - 10)], clock=clock,
                                               status=healthy_drift_status())
    batch = adapter.collect()[0]
    assert batch.health.usable is True and batch.health.state == "ok" and batch.health.reasons == (), batch.health
    assert batch.coverage.complete is False and batch.coverage.pending["fixtures"] == 1, batch.coverage

    # 2. Studený štart (bez športov / čakajúce turnaje / žiadny čerstvý zápas pred ready) -> syncing.
    cold, cold_eng, _ = prematch_adapter([], clock=clock, status=healthy_drift_status(
        sports={"listed": 0, "ok_at": None, "error": None, "tournaments": {"ok": 0, "failed": 0, "pending": 0}},
        tournaments={"listed": 0, "fetched_ok": 0, "failed": 0, "pending": 0, "never_fetched": 0},
        fixtures={"prematch": 0, "never_fetched": 0, "fresh": 0, "overdue": 0, "max_overdue_sec": 0.0},
        coverage={"discovery_complete": False, "eligible": 0, "covered": 0, "first_complete_sec": None},
    ))
    h_cold = cold.collect()[0].health
    assert h_cold.usable is True and h_cold.state == "syncing", h_cold
    cold_eng._status = healthy_drift_status(
        sports={"listed": 10, "ok_at": NOW - 5.0, "error": None, "tournaments": {"ok": 1, "failed": 0, "pending": 9}},
        tournaments={"listed": 10, "fetched_ok": 0, "failed": 0, "pending": 10, "never_fetched": 10},
        fixtures={"prematch": 0, "never_fetched": 0, "fresh": 0, "overdue": 0, "max_overdue_sec": 0.0},
        coverage={"discovery_complete": False, "eligible": 0, "covered": 0, "first_complete_sec": None},
    )
    assert cold.collect()[0].health.state == "syncing"
    cold_eng._status = healthy_drift_status(
        fixtures={"prematch": 10, "never_fetched": 10, "fresh": 0, "overdue": 0, "max_overdue_sec": 0.0},
        coverage={"discovery_complete": False, "eligible": 10, "covered": 0, "first_complete_sec": None},
    )
    assert cold.collect()[0].health.state == "syncing"

    # 3. Skutočná degradácia: zastavený príjem (0 čerstvých, všetky po lehote alebo post-ready 0 čerstvých).
    engine._status = healthy_drift_status(
        fixtures={"prematch": 100, "never_fetched": 0, "fresh": 0, "overdue": 100, "max_overdue_sec": 180.0},
    )
    stalled = adapter.collect()[0].health
    assert stalled.usable is True and stalled.state == "degraded" and any(
        "stalled_no_fresh_fixtures" in r for r in stalled.reasons), stalled
    engine._status = healthy_drift_status(
        fixtures={"prematch": 50, "never_fetched": 50, "fresh": 0, "overdue": 0, "max_overdue_sec": 0.0},
    )
    assert adapter.collect()[0].health.state == "degraded"  # adapter._ready je True

    # 4. Skutočný backlog po lehote (>= 25 % a max >= 60 s) -> degraded; krátky 5 s posun ostáva ok.
    engine._status = healthy_drift_status(
        fixtures={"prematch": 100, "never_fetched": 0, "fresh": 70, "overdue": 30, "max_overdue_sec": 120.0},
    )
    backlog = adapter.collect()[0].health
    assert backlog.usable is True and backlog.state == "degraded" and any(
        "overdue_backlog" in r for r in backlog.reasons), backlog
    engine._status = healthy_drift_status(
        fixtures={"prematch": 100, "never_fetched": 0, "fresh": 70, "overdue": 30, "max_overdue_sec": 5.0},
    )
    assert adapter.collect()[0].health.state == "ok"

    # 5. HTTP chyby / aktívny backoff / pauza (aj keby štruktúra hlásila OK).
    engine._status = healthy_drift_status(
        state="OK", complete=True, reasons=[],
        http={"requests": 5000, "consecutive_failures": 5, "terminal": False,
              "paused_until": None, "adaptive_rate": {"error_rate": 0.0, "sample_count": 200}},
    )
    assert adapter.collect()[0].health.state == "degraded"
    engine._status = healthy_drift_status(
        state="OK", complete=True, reasons=[],
        http={"requests": 5000, "consecutive_failures": 0, "terminal": False,
              "paused_until": None, "adaptive_rate": {"error_rate": 0.35, "sample_count": 20}},
    )
    assert adapter.collect()[0].health.state == "degraded"
    engine._status = healthy_drift_status(
        http={"requests": 5000, "consecutive_failures": 0, "terminal": False,
              "paused_until": NOW + 30.0, "adaptive_rate": {"error_rate": 0.0, "sample_count": 200}},
    )
    assert adapter.collect()[0].health.state == "degraded"
    engine._status = healthy_drift_status(
        http={"requests": 5000, "consecutive_failures": 0, "terminal": False,
              "paused_until": NOW - 5.0, "adaptive_rate": {"error_rate": 0.0, "sample_count": 200,
                                                            "backoff_until": NOW - 1.0}},
    )
    assert adapter.collect()[0].health.state == "ok"  # expirovaná pauza/backoff neblokuje ok

    # 6. Systémové zlyhania štruktúry (chyba športov, >= 25 % zlyhaných turnajov / športov).
    engine._status = healthy_drift_status(
        sports={"listed": 30, "ok_at": NOW - 20.0, "error": "http_500",
                "tournaments": {"ok": 25, "failed": 0, "pending": 0}},
    )
    assert adapter.collect()[0].health.state == "degraded"
    engine._status = healthy_drift_status(
        tournaments={"listed": 40, "fetched_ok": 20, "failed": 20, "pending": 0, "never_fetched": 0},
    )
    assert adapter.collect()[0].health.state == "degraded"
    engine._status = healthy_drift_status(
        sports={"listed": 10, "ok_at": NOW - 20.0, "error": None,
                "tournaments": {"ok": 0, "failed": 3, "pending": 0}},
    )
    assert adapter.collect()[0].health.state == "degraded"

    # 7. Prázdny katalóg /matches 404/empty drop, systémové count_mismatches, 75 % never_fetched
    #    a zaseknuté pending objavovanie štruktúry po ready -> degraded s explicitnými dôvodmi!
    # 7a. Prázdny katalóg po ready (prematch=0 + 374 incomplete count_mismatches, t_failed=0).
    mm374 = [{"tournament": f"ufo:tour:t-{i}", "name": f"T{i}", "declared": 5, "received": 0,
              "ok_at": NOW - 5.0, "classification": "incomplete"} for i in range(374)]
    engine._status = healthy_drift_status(
        tournaments={"listed": 374, "fetched_ok": 374, "failed": 0, "pending": 0,
                     "never_fetched": 0, "filtered": 0, "non_match": 0, "count_mismatches": mm374},
        fixtures={"prematch": 0, "never_fetched": 0, "fresh": 0, "overdue": 0, "max_overdue_sec": 0.0},
        coverage={"discovery_complete": False, "eligible": 0, "covered": 0, "first_complete_sec": 12.0},
    )
    h_empty_mm = adapter.collect()[0].health
    assert h_empty_mm.usable is True and h_empty_mm.state == "degraded", h_empty_mm
    assert any("empty_prematch_catalogue" in r for r in h_empty_mm.reasons), h_empty_mm.reasons
    assert any("incomplete_count_mismatches:374/374" in r for r in h_empty_mm.reasons), h_empty_mm.reasons

    # 7a-ii. Prázdny katalóg po ready aj bez count_mismatches (len listed/with_matches > 0, prematch=0).
    engine._status = healthy_drift_status(
        tournaments={"listed": 374, "fetched_ok": 374, "failed": 0, "pending": 0,
                     "never_fetched": 0, "count_mismatches": []},
        fixtures={"prematch": 0, "never_fetched": 0, "fresh": 0, "overdue": 0, "max_overdue_sec": 0.0},
    )
    h_empty = adapter.collect()[0].health
    assert h_empty.usable is True and h_empty.state == "degraded" and h_empty.reasons == ("empty_prematch_catalogue",), h_empty

    # 7a-iii. Systémové neúplné count_mismatches (>= max(10, 25 %)) aj pri prematch > 0 -> degraded;
    #         drobné 1-2 mismatches (alebo flagged received > declared) ostávajú ok.
    mm100 = [{"tournament": f"ufo:tour:m-{i}", "declared": 8, "received": 2, "classification": "incomplete"}
             for i in range(100)]
    engine._status = healthy_drift_status(
        tournaments={"listed": 374, "fetched_ok": 374, "failed": 0, "pending": 0,
                     "never_fetched": 0, "count_mismatches": mm100},
    )
    h_mm = adapter.collect()[0].health
    assert h_mm.usable is True and h_mm.state == "degraded" and any(
        "incomplete_count_mismatches:100/374" in r for r in h_mm.reasons), h_mm
    mm_minor = [
        {"tournament": "ufo:tour:1", "declared": 5, "received": 4, "classification": "incomplete"},
        {"tournament": "ufo:tour:2", "declared": 5, "received": 6, "classification": "flagged"},
    ]
    engine._status = healthy_drift_status(
        tournaments={"listed": 374, "fetched_ok": 372, "failed": 1, "pending": 1,
                     "never_fetched": 0, "count_mismatches": mm_minor},
        sports={"listed": 30, "with_matches": 25, "ok_at": NOW - 20.0, "error": None,
                "tournaments": {"ok": 24, "failed": 0, "pending": 1}},
        fixtures={"prematch": 2000, "never_fetched": 5, "fresh": 1994, "overdue": 1, "max_overdue_sec": 8.0},
    )
    h_minor = adapter.collect()[0].health
    assert h_minor.usable is True and h_minor.state == "ok" and h_minor.reasons == (), h_minor

    # 7b. Závažný čiastočný výpadok detailov po ready (75 % never_fetched: 1500 / 2000, overdue=0) -> degraded.
    engine._status = healthy_drift_status(
        fixtures={"prematch": 2000, "never_fetched": 1500, "fresh": 500, "overdue": 0, "max_overdue_sec": 0.0},
        coverage={"discovery_complete": False, "eligible": 2000, "covered": 500, "first_complete_sec": 12.0},
    )
    h_partial = adapter.collect()[0].health
    assert h_partial.usable is True and h_partial.state == "degraded" and any(
        "partial_never_fetched:1500/2000" in r for r in h_partial.reasons), h_partial

    # 7c. Zaseknuté objavovanie štruktúry po ready (tournaments pending=374/374 alebo sport_tournaments pending=25/25).
    engine._status = healthy_drift_status(
        tournaments={"listed": 374, "fetched_ok": 0, "failed": 0, "pending": 374, "never_fetched": 0},
    )
    h_tpend = adapter.collect()[0].health
    assert h_tpend.usable is True and h_tpend.state == "degraded" and any(
        "tournaments_pending:374/374" in r for r in h_tpend.reasons), h_tpend
    engine._status = healthy_drift_status(
        sports={"listed": 30, "with_matches": 25, "ok_at": NOW - 20.0, "error": None,
                "tournaments": {"ok": 0, "failed": 0, "pending": 25}},
    )
    h_spend = adapter.collect()[0].health
    assert h_spend.usable is True and h_spend.state == "degraded" and any(
        "sport_tournaments_pending:25/25" in r for r in h_spend.reasons), h_spend

    # 8. Terminálne / PAUSED / ERROR -> usable=False.
    engine._status = healthy_drift_status(
        http={"requests": 5000, "terminal": True, "pause_reason": "HTTP 403 – zastavené"},
    )
    term = adapter.collect()[0].health
    assert term.usable is False and term.state == "paused" and "403" in term.reasons[0], term
    engine._status = healthy_drift_status(state="PAUSED")
    paused = adapter.collect()[0].health
    assert paused.usable is False and paused.state == "paused", paused
    engine._status = healthy_drift_status(state="ERROR", reasons=["zoznam športov zlyhal (http_500)"])
    err = adapter.collect()[0].health
    assert err.usable is False and err.state == "error" and "http_500" in err.reasons[0], err


def test_selection_observation_evidence():
    """Selection.extra['confirmed_at'] nesie čas prijatia surovej odpovede, ktorá niesla presný OPEN kurz+ID:
    len PREMATCH, len natívne platný OPEN výber, hodnota z raw inputu pred merge (nie obálkový čas zápasu)."""
    fx = FFixture(id="ufo:mtch:evidence", name="A - B", sport_id="ufo:sprt:00",
                  participants=(Participant("A", 1), Participant("B", 2)))
    overview = FMarket("m-ov", fx.id, "1x2", "1X2", "OPEN", 1000.0, "overview",
                       outcomes=(FOutcome("o1", "A", 2.0, market_id="m-ov"),
                                 FOutcome("o2", "X", 3.0, market_id="m-ov"),
                                 FOutcome("o3", "B", 4.0, display_type="SUSPENDED", market_id="m-ov"),
                                 FOutcome("o4", "B2", None, market_id="m-ov")))
    detail = FMarket("m-de", fx.id, "1x2", "1X2", "OPEN", 2000.0, "detail",
                     outcomes=(FOutcome("o1", "A", 2.1, market_id="m-de"),))
    out = mapping.fixture(fx, "Liga", (overview, detail), live=False, confirmed_at=3000.0, max_age=60.0,
                          market_time=lambda m: (m.received_at, 60.0))
    by_id = {m.id: m for m in out.markets}
    # Prehľad a detail nesú vlastný raw-input čas; stamp sa zhoduje s potvrdením trhu z toho istého zdroja.
    assert by_id["m-ov"].confirmed_at == 1000.0 and by_id["m-de"].confirmed_at == 2000.0
    ov = {s.id: s for s in by_id["m-ov"].selections}
    assert ov["o1"].extra["confirmed_at"] == 1000.0 and ov["o2"].extra["confirmed_at"] == 1000.0
    assert "confirmed_at" not in ov["o3"].extra        # SUSPENDED: dôkaz ho neoživí
    assert "confirmed_at" not in ov["o4"].extra        # OPEN bez platného kurzu
    assert by_id["m-de"].selections[0].extra["confirmed_at"] == 2000.0
    # Obálkový čas zápasu (3000.0) sa na výbery nenalepí.
    assert all(s.extra.get("confirmed_at") != 3000.0 for m in out.markets for s in m.selections)
    # LIVE: dôkaz publikácie je len PREMATCH.
    live_out = mapping.fixture(fx, "Liga", (overview,), live=True, confirmed_at=3000.0, max_age=60.0)
    assert all("confirmed_at" not in s.extra for s in live_out.markets[0].selections)
    # received_at <= 0 nie je dôkaz pozorovania.
    zero = FMarket("m-zero", fx.id, "1x2", "1X2", "OPEN", 0.0, "detail",
                   outcomes=(FOutcome("o1", "A", 2.0, market_id="m-zero"),))
    zero_out = mapping.fixture(fx, "Liga", (zero,), live=False, confirmed_at=3000.0, max_age=60.0)
    assert "confirmed_at" not in zero_out.markets[0].selections[0].extra
    # Compat: _selection bez explicitného argumentu nedáva dôkaz.
    assert "confirmed_at" not in mapping._selection(FOutcome("o9", "A", 2.0), "home").extra
    # market() priamo odvodí dôkaz z received_at (PREMATCH); LIVE bráni explicitný aj natívny gate.
    direct = mapping.market(fx, overview)
    assert direct.selections[0].extra["confirmed_at"] == 1000.0
    assert "confirmed_at" not in direct.selections[2].extra     # SUSPENDED ani pri odvodenom čase
    assert "confirmed_at" not in mapping.market(fx, overview, live=True).selections[0].extra
    ws_market = FMarket("m-ws", fx.id, "1x2", "1X2", "OPEN", 1000.0, "ws-market",
                        outcomes=(FOutcome("o1", "A", 2.0, market_id="m-ws"),))
    assert "confirmed_at" not in mapping.market(fx, ws_market).selections[0].extra
    assert "confirmed_at" not in mapping.market(fx, ws_market, live=False).selections[0].extra


def run() -> None:
    test_mapping_name_rules_per_sport()
    test_mapping_production_rules_fail_closed()
    test_mapping_new_half_period_and_euro_rules()
    test_mapping_hockey_match_btts()
    test_mapping_hockey_period_handicap()
    test_mapping_interval_dnb_dc_rules()
    test_mapping_combo_rules()
    test_mapping_fixture_status_blocks_prematch_quotes()
    test_mapping_keeps_every_market_with_reason()
    test_equivalence_recorded_details()
    test_equivalence_recorded_overviews()
    test_equivalence_live_replay()
    test_recorded_is_offline_and_valid()
    test_prematch_snapshot_delta_and_mapping_cache()
    test_prematch_reuses_only_unchanged_markets_after_overview()
    test_provider_freshness_and_partial()
    test_prematch_coverage_gaps_list_every_restriction()
    test_prematch_unusable_when_thread_dies_or_http_is_blocked()
    test_prematch_loop_ends_when_engine_reports_closed()
    test_prematch_health_healthy_vs_degraded()
    test_prematch_ready_refresh_boost_and_removal()
    test_live_snapshot_heartbeat_and_session_loss()
    test_live_coverage_gaps_and_unusable_states()
    test_sport_ids_and_build_from_config()
    test_scanner_integration()
    test_verify_before_alert()
    test_wave1_classification_expansion()
    test_wave1_srl_exclusion_and_defense_in_depth()
    test_wave1_shared_contracts_c2_c4_c5_c7_c13()
    test_wave1_http_redirects_fail_closed()
    test_fuzz_mapping_regressions()
    test_wave2b_oddeven_and_corners()
    test_selection_observation_evidence()
    labels = [label for label, _fixtures in recorded()]
    print(f"Fortuna adaptér (kontrakt, zhoda so starou cestou, správanie): testy prešli – OK; "
          f"`recorded()` pokrýva {len(labels)} zachytení")


if __name__ == "__main__":
    run()

