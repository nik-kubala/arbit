"""Wave 2B / R19 offline testy synottip mappingu: produkčné záznamy probe 29. 11. 2026,
dvojúrovňová politika R19 (kanonická sémantika len pre jednoznačné rodiny; vyhodnotenie riadneho
dohrania ostáva v `settlement_tiers.py` neoverené bez písomného pravidla HP), bezpečné odmietnutie
skutočne nejednoznačných trhov a emisia dôkazov do zdieľanej Review Queue (C10).
"""
from __future__ import annotations

import copy
import functools
import gzip
import json
import tempfile
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path

from ...ingestion.contract import OVERTIME, REGULATION, Fixture, Semantics
from ...review_queue import ReviewQueue, submit_adapter_review_evidence
from ..tipos.api import decode, walk
from . import mapping
from .tests import FIX

PROBES = {                        # detailné záznamy produkčnej sondy 29. 11. 2026 (fixtures/README.md)
    "Hokej": "probe_ext_3906268",          # Toronto Marlies - Rochester Americans, 74/74
    "Futbal": "probe_ext_3966550",         # Deportes Concepcion - Universidad de Chile, 72/72
    "Basketbal": "probe_ext_3990278",      # SL Benfica B - SC Lusitania, 65/65
    "Tenis": "probe_ext_3993929",          # Bataljin - Becerra Otarola, 12/12
}

# Attested verejné hodnoty tých istých záznamov (5-synottip-promotion): presné nativne labely účastníkov
# a začiatok ako UTC okamih. Sú to verejné športové údaje z fixtures/README.md, nie odvodené tvary.
ATTESTED = {
    "Hokej": ("Toronto Marlies", "Rochester Americans", datetime(2026, 11, 29, 21, 0, tzinfo=timezone.utc)),
    "Futbal": ("Deportes Concepcion", "Universidad de Chile", datetime(2026, 11, 29, 21, 0, tzinfo=timezone.utc)),
    "Basketbal": ("SL Benfica B", "SC Lusitania", datetime(2026, 11, 29, 20, 30, tzinfo=timezone.utc)),
    "Tenis": ("Bataljin, Lawrence", "Becerra Otarola, Ignacio Antonio",
              datetime(2026, 11, 29, 20, 40, tzinfo=timezone.utc)),
}


@functools.lru_cache(maxsize=None)
def _probe(name: str) -> dict:
    with gzip.open(FIX / f"{name}.json.gz") as f:
        return json.loads(f.read())


def _wire(name: str) -> tuple[dict, tuple, dict]:
    """(záznam, path, event) – jediná dekódovacia cesta pre `probe_fixture` aj `probe_wire`."""
    rec = copy.deepcopy(_probe(name))
    (path, event), = walk(decode(rec["response"], "Ext")["Event"]["EventTree"])
    return rec, path, event


def probe_fixture(sport: str) -> Fixture:
    rec, path, event = _wire(PROBES[sport])
    assert str((path[0] or {}).get("Name")) == sport
    return mapping.prematch(sport, path, event, confirmed_at=rec["t"], max_age=360.0, complete=True)


def probe_wire(sport: str) -> tuple[tuple, dict]:
    """Surový (`path`, `event`) toho istého záznamu – pre invarianty, ktoré `Fixture` nedrží."""
    return _wire(PROBES[sport])[1:]


def probe_fixtures() -> list[Fixture]:
    return [probe_fixture(sport) for sport in PROBES]


def _typed(fx: Fixture, type_id: str) -> list:
    return [m for m in fx.markets if m.type_id == type_id]


def test_probe_fixtures_decode_and_cover_everything():
    """Záznamy sondy sa dekódujú, každý zápas je úplný (DetailCount) a žiadny trh/výber sa nestráca."""
    for sport, name in PROBES.items():
        fx = probe_fixture(sport)
        assert fx.complete is True and fx.declared_markets == len(fx.markets), (sport, fx.declared_markets)
        assert fx.sport is not None, sport                     # scanner pozná všetky 4 športy sondy
        assert fx.id and fx.home and fx.away and fx.start, (sport, fx.id)
        for m in fx.markets:
            assert m.type_id and m.selections, (sport, m.type_id)
            for s in m.selections:
                assert s.id and s.name, (sport, m.type_id, s)
    # kontrolné počty z produkčnej sondy (DetailCount v zázname)
    assert len(probe_fixture("Hokej").markets) == 74
    assert len(probe_fixture("Futbal").markets) == 72
    assert len(probe_fixture("Basketbal").markets) == 65
    assert len(probe_fixture("Tenis").markets) == 12


def test_probe_participants_and_start_are_attested_utc():
    """Účastníci a začiatok na attested záznamoch: presné nativne labely bez normalizácie, round-trip mena
    a `start` ako UTC okamih odvodený z protobuf `Date.Value` v ms – nie z lokálneho času hostiteľa.
    Zámerne mimo: ISO/offsetless `Date` (na attested drôte nevzniká) a tvary s medzerovým zvyškom."""
    for sport, (home, away, start) in ATTESTED.items():
        fx = probe_fixture(sport)
        assert (fx.home, fx.away) == (home, away), (sport, fx.home, fx.away)
        assert f"{fx.home} - {fx.away}" == fx.name, (sport, fx.name)      # `_teams` nenechá zvyšok
        _, event = probe_wire(sport)
        date = event["Date"]
        assert isinstance(date, Mapping), (sport, type(date).__name__)    # protobuf {Value: ms}
        ms = date["Value"]
        assert isinstance(ms, (int, float)) and not isinstance(ms, bool), (sport, ms)
        assert fx.start == ms / 1000, (sport, fx.start, ms)               # ms -> s, bez TZ konverzie
        assert datetime.fromtimestamp(fx.start, timezone.utc) == start, (sport, fx.start)


def test_proven_rules_hold_on_production_probes():
    """Existujúce pravidlá (doložené HP 2026) platia na reálnych produkčných záznamoch viacerých športov."""
    hokej = probe_fixture("Hokej")
    m19 = _typed(hokej, "19")[0]
    assert m19.semantics == Semantics("winner", 3, "match", REGULATION)
    assert [s.role for s in m19.selections] == ["home", "draw", "away"]
    m100 = _typed(hokej, "100")[0]
    assert m100.semantics == Semantics("winner", 2, "match", OVERTIME)
    assert sorted(s.role for s in m100.selections) == ["away", "home"]
    m25 = next(m for m in _typed(hokej, "25") if m.semantics)
    assert (m25.semantics.family, m25.semantics.unit, m25.semantics.scope) == ("totals", "goals", REGULATION)

    basket = probe_fixture("Basketbal")
    m13 = _typed(basket, "13")[0]
    assert m13.semantics == Semantics("winner", 2, "match", OVERTIME)
    m182 = next(m for m in _typed(basket, "182") if m.semantics)
    assert m182.semantics.family == "handicap" and m182.semantics.scope == OVERTIME
    assert m182.semantics.unit == "points"

    tenis = probe_fixture("Tenis")
    m2 = _typed(tenis, "2")[0]
    assert m2.semantics == Semantics("winner", 2, "match", "na")

    futbal = probe_fixture("Futbal")
    m64 = _typed(futbal, "64")[0]
    assert m64.semantics == Semantics("winner", 3, "half1", REGULATION)
    m89 = next(m for m in _typed(futbal, "89") if m.semantics)
    assert (m89.semantics.period, m89.semantics.family) == ("half2", "totals")
    # R19: HP-doložené (futbal 46, hokej 27/28) a jednoznačné sondové rodiny sa klasifikujú naprieč 4 športmi
    assert _typed(futbal, "46")[0].semantics == Semantics(
        "combo", 9, parts=(Semantics("winner", 3, "half1", REGULATION), Semantics("winner", 3, "match", REGULATION)))
    assert all(m.semantics is not None and m.semantics.side == "home" for m in _typed(hokej, "27"))
    assert all(m.semantics is not None and m.semantics.side == "away" for m in _typed(hokej, "28"))
    for sport, tids in (
        ("Futbal", ("20", "21", "33", "34", "35", "36", "66", "67", "73", "82", "83", "93")),
        ("Hokej", ("20", "21", "23", "33", "36", "44", "105", "107", "108", "109", "110",
                   "112", "113", "114", "115", "116", "117", "430", "431", "438", "439", "441", "442")),
        ("Basketbal", ("64", "67", "68", "69", "70", "71", "73", "183", "184", "185", "186",
                       "187", "188", "189", "193", "194", "195", "243")),
        ("Tenis", ("3", "4", "6", "170", "171", "174", "350")),
    ):
        fx = probe_fixture(sport)
        for tid in tids:
            ms = _typed(fx, tid)
            assert ms and all(m.semantics is not None for m in ms), (sport, tid)
            if tid in ("33", "34", "35", "73", "93", "116", "174", "186", "193"):
                for m in ms:
                    assert {s.name: s.role for s in m.selections} == {"Nepár": "odd", "Pár": "even"}, (sport, tid)


def test_unproven_families_stay_unclassified_on_probes():
    """Skutočne nejednoznačné alebo nekompatibilné rodiny ostávajú na sondách striktne bez sémantiky
    (hokej OT+SO 102, basketbal 2. polčas 81/83/85/89/93, Safebet 2629, bez stávky na tím 478/479,
    presný výsledok 45/5)."""
    checks = [
        # Safebet 2+ a bez stávky na tím – nekompatibilné / nedefinované
        ("Futbal", "2629"), ("Futbal", "478"), ("Futbal", "479"),
        # hokej vrátane nájazdov – či sa nájazdový gól počíta do počtu HP nedoložuje
        ("Hokej", "102"),
        # basketbal 2. polčas – nejednoznačné započítanie predĺženia (OT ambiguity!)
        ("Basketbal", "81"), ("Basketbal", "83"), ("Basketbal", "85"), ("Basketbal", "89"), ("Basketbal", "93"),
        # presný výsledok a ostatné nepodporované trhy
        ("Futbal", "45"), ("Hokej", "5"), ("Tenis", "5"), ("Tenis", "12"),
    ]
    for sport, tid in checks:
        fx = probe_fixture(sport)
        typed = _typed(fx, tid)
        assert typed, (sport, tid, "sonda musí typ obsahovať, inak je kontrola prázdna")
        for m in typed:
            assert m.semantics is None, (sport, tid, m.name)
            assert m.note, (sport, tid)                        # dôvod je vždy viditeľný
    assert _typed(probe_fixture("Futbal"), "2629")[0].note == mapping.KNOWN_UNMAPPED["2629"]
    assert _typed(probe_fixture("Hokej"), "102")[0].note == mapping.KNOWN_UNMAPPED["102"]
    assert _typed(probe_fixture("Basketbal"), "81")[0].note == mapping.SPORT_UNMAPPED[("Basketbal", "81")]
    assert _typed(probe_fixture("Basketbal"), "85")[0].note == mapping.SPORT_UNMAPPED[("Basketbal", "85")]
    assert _typed(probe_fixture("Basketbal"), "93")[0].note == mapping.SPORT_UNMAPPED[("Basketbal", "93")]


def test_ambiguous_variants_fail_closed():
    """Zmenený názov typu alebo sada výsledkov = bez sémantiky s dôvodom, nikdy nie hadaný význam."""
    def cls(sport, tid, name, *labels):
        return mapping.classify(sport, tid, name, [{"TipID": str(i), "Name": n} for i, n in enumerate(labels)])

    # remíza napísaná „x“ (konvencia Tiposu) namiesto synottip „0“ -> odmietnutie, nie párovanie
    sem, roles, note = cls("Futbal", "19", "Zápas", "1", "x", "2")
    assert sem is None and "sada" in note
    # dvojtip s Tipos labelmi – natívne synottip labely sú 10/02/12; cudzie = nedôvera
    sem, roles, note = cls("Hokej", "100", "Víťaz (vrátane predĺženia a nájazdov)", "1", "x")
    assert sem is None
    # názov bez prípony „(vrátane predĺženia…)“ nesmie dostať rozsah s predĺžením
    sem, roles, note = cls("Hokej", "100", "Víťaz", "1", "2")
    assert sem is None and note == "názov typu trhu nesedí s pravidlom"
    # „2. polčas“ pod typom 1. polčasu (64) = nedôverihodné obdobie
    sem, roles, note = cls("Futbal", "64", "2. polčas", "1", "0", "2")
    assert sem is None
    # typ mimo RULES aj mimo známych dôvodov = všeobecný neoverený dôvod (neprezrádza význam)
    sem, roles, note = cls("Hokej", "9999", "Hocičo", "1", "2")
    assert sem is None and note == mapping.UNVERIFIED


def test_market_review_evidence_shape():
    """Zoskupená natívna evidencia neklasifikovaných trhov: ohraničená, združená podľa typu a dôvodu."""
    rows = mapping.market_review_evidence(probe_fixtures(), limit=100)
    assert rows, "sonda má neklasifikované trhy"
    so = next((r for r in rows if r["type_id"] == "102" and r["sport"] == "icehockey"), None)
    assert so is not None
    assert so["reason"] == mapping.KNOWN_UNMAPPED["102"]
    assert so["count"] == 3 and so["fixture_count"] == 1
    assert so["sample_names"] and so["sample_odds"], so
    assert any("predĺženia" in n for n in so["sample_names"])
    safe = next((r for r in rows if r["type_id"] == "2629" and r["sport"] == "soccer"), None)
    assert safe is not None and safe["reason"] == mapping.KNOWN_UNMAPPED["2629"]
    # klasifikované typy sa do evidencie nedostanú
    assert not any(r["type_id"] == "19" for r in rows)
    assert not any(r["type_id"] == "20" and r["sport"] == "soccer" for r in rows)
    assert not any(r["type_id"] == "25" and r["sport"] == "soccer" for r in rows)
    assert not any(r["type_id"] == "116" and r["sport"] == "icehockey" for r in rows)
    # obdobie sa dá odhadnúť z natívneho prefixu názvu (nie klasifikácia): „2. polčas - …“ -> „polčas“
    half_bb_oe = next((r for r in rows if r["type_id"] == "93" and r["sport"] == "basketball"), None)
    assert half_bb_oe is not None and half_bb_oe["period_hint"] == "polčas"
    half_bb = next((r for r in rows if r["type_id"] == "85" and r["sport"] == "basketball"), None)
    assert half_bb is not None and half_bb["period_hint"] == "polčas"
    # každá skupina je ohraničená (nie riadok na každý trh)
    assert all(len(r["sample_selections"]) <= 6 for r in rows)
    assert all(sel.split(":", 1)[0].isdigit() for r in rows for sel in r["sample_selections"][:2] if ":" in sel)


def test_review_queue_roundtrip_offline():
    """C10: záznamy zo synottip sondy prejdú cez submit_adapter_review_evidence do zdieľanej fronty;
    opakovaná emisia deduplikuje (decision_revision sa nemení, observation_count rastie)."""
    items = mapping.market_review_evidence(probe_fixtures(), limit=100)
    with tempfile.TemporaryDirectory() as td:
        q = ReviewQueue(Path(td) / "rq.sqlite3")
        n1 = submit_adapter_review_evidence(q, "Synottip", items, now=1000.0)
        assert n1 == len(items)
        rows = q.list_proposals(category="market_classification", bookmaker="Synottip")
        assert len(rows) == len(items)
        row = next((r for r in rows if r["native_identifiers"].get("type_id") == "102"), None)
        assert row is not None and row["status"] == "pending"
        assert row["existing_evidence"]["occurrences"] == 3
        # opakované vloženie: rovnaký počet riadkov, vyšší observation_count, rovnaká decision_revision
        n2 = submit_adapter_review_evidence(q, "Synottip", items, now=1060.0)
        rows2 = q.list_proposals(category="market_classification", bookmaker="Synottip")
        assert len(rows2) == len(rows) and n2 == len(items)
        row2 = next(r for r in rows2 if r["native_identifiers"].get("type_id") == "102")
        assert row2["observation_count"] == 2 and row2["decision_revision"] == 1
        # vzorka obsahuje natívny kontext zápasu (fixture example)
        assert row2["fixture_examples"], row2


def test_native_identifiers_and_states_survive():
    """Natívne ID (TipID, Detail ID, Game.ID) a stavy mimo ponuky zostávajú v kontrakte,
    aj keď trh nemá význam – review ich potrebuje na rozhodnutie."""
    fx = probe_fixture("Hokej")
    for m in fx.markets:
        assert m.id.isdigit(), m.id                              # Detail ID
        assert str(m.extra.get("game", "")).split("d", 1)[0] == m.type_id or not m.extra.get("game"), m.extra
    m102 = _typed(fx, "102")[0]
    assert m102.semantics is None                                # bez významu (OT+SO)…
    assert all(s.price is not None for s in m102.selections)     # …ale ceny a labely v kontrakte sú
    assert len(m102.selections) == 2
    # syntetický stav mimo ponuky: Rate 1 = pozastavené, cena sa nestráca do arbitráže
    raw = {"TipID": "42", "Name": "1", "Rate": 1, "State": 3}
    sel = mapping.selection(raw, None)
    assert sel.price is None and sel.status == "suspended" and sel.extra.get("rate") == 1


def run():
    test_probe_fixtures_decode_and_cover_everything()
    test_probe_participants_and_start_are_attested_utc()
    test_proven_rules_hold_on_production_probes()
    test_unproven_families_stay_unclassified_on_probes()
    test_ambiguous_variants_fail_closed()
    test_market_review_evidence_shape()
    test_review_queue_roundtrip_offline()
    test_native_identifiers_and_states_survive()
    print("synottip wave2b mapping: OK – 8 testov")


if __name__ == "__main__":
    run()
