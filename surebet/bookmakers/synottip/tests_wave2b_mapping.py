"""Wave 2B offline testy synottip mappingu: produkčné záznamy probe 29. 11. 2026,
bezpečné odmietnutie nedoložených trhov a emisia dôkazov do zdieľanej Review Queue (C10).

Bez siete, hodín a produkcie. Pravidlo Wave 2B: žiadne nové sémantiky bez písomného pravidla
vyhodnotenia v hernom pláne SYNOTtip 2026 – cenová konzistencia ani zhoda názvov s inou
stávkovkou nie sú dôkaz vyhodnotenia. Nedoložené trhy musia ostať v kontrakte so
`semantics=None` a viditeľným dôvodom, nie zmiznúť.
"""
from __future__ import annotations

import copy
import functools
import gzip
import json
import tempfile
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


@functools.lru_cache(maxsize=None)
def _probe(name: str) -> dict:
    with gzip.open(FIX / f"{name}.json.gz") as f:
        return json.loads(f.read())


def probe_fixture(sport: str) -> Fixture:
    rec = copy.deepcopy(_probe(PROBES[sport]))
    (path, event), = walk(decode(rec["response"], "Ext")["Event"]["EventTree"])
    assert str((path[0] or {}).get("Name")) == sport
    return mapping.prematch(sport, path, event, confirmed_at=rec["t"], max_age=360.0, complete=True)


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


def test_unproven_families_stay_unclassified_on_probes():
    """Nedoložené rodiny (bez písomného pravidla HP) ostanú na produkčných záznamoch bez sémantiky.
    Ich ceny a názvy sedia na známe významy, ale cena/názov nie je dôkaz vyhodnotenia (rozhodnutie Wave 2B)."""
    checks = [
        # dvojtip/stávka bez remízy – HP vyhodnotenie nedefinuje (ani v častiach zápasu)
        ("Futbal", "20"), ("Futbal", "21"), ("Futbal", "66"), ("Futbal", "67"),
        ("Hokej", "20"), ("Hokej", "21"), ("Hokej", "112"), ("Hokej", "117"),
        ("Basketbal", "67"), ("Basketbal", "83"), ("Basketbal", "188"),
        # obaja dajú gól – HP nedefinuje
        ("Futbal", "36"), ("Hokej", "36"), ("Hokej", "110"),
        # hokej vrátane nájazdov – či sa nájazdový gól počíta do počtu/handicapu HP nedoložuje
        ("Hokej", "102"),
        # hokej tretiny a basketbal štvrtiny/polčasy – HP čl. 8 písm. I.d nedoložený pre tieto časti
        ("Hokej", "105"), ("Hokej", "107"), ("Hokej", "108"), ("Hokej", "109"),
        ("Hokej", "113"), ("Hokej", "114"), ("Hokej", "115"),
        ("Hokej", "430"), ("Hokej", "431"), ("Hokej", "438"), ("Hokej", "441"),
        ("Basketbal", "187"), ("Basketbal", "243"), ("Basketbal", "189"),
        ("Basketbal", "64"), ("Basketbal", "69"), ("Basketbal", "68"),
        ("Basketbal", "81"), ("Basketbal", "89"), ("Basketbal", "85"),
        # basketbal vrátane predĺženia počty – rozsah v názve, ale počítanie bodov do týchto trhov HP nedoložuje
        ("Basketbal", "183"), ("Basketbal", "184"), ("Basketbal", "185"),
        # tímové polčasové počty basketbalu – rovnako nedoložené (časť + rozsah)
        ("Basketbal", "70"), ("Basketbal", "71"),
        # tenis gemy/sety – presné mená a čiary doložené, vyhodnotenie nie
        ("Tenis", "3"), ("Tenis", "4"), ("Tenis", "6"),
        # intervalový rozdiel – klauzula HP o rozdielových trhoch nedoložená
        ("Hokej", "23"),
        # kombinácie s nedoloženými časťami (dvojtip, BTTS, rozsah počtu)
        ("Hokej", "44"),
    ]
    for sport, tid in checks:
        fx = probe_fixture(sport)
        typed = _typed(fx, tid)
        assert typed, (sport, tid, "sonda musí typ obsahovať, inak je kontrola prázdna")
        for m in typed:
            assert m.semantics is None, (sport, tid, m.name)
            assert m.note, (sport, tid)                        # dôvod je vždy viditeľný
    # dôvody dvojtipu/BTTS/DNB sú konkrétne (KNOWN_UNMAPPED), nie všeobecné
    assert _typed(probe_fixture("Futbal"), "20")[0].note == mapping.KNOWN_UNMAPPED["20"]
    assert _typed(probe_fixture("Futbal"), "36")[0].note == mapping.KNOWN_UNMAPPED["36"]
    assert _typed(probe_fixture("Futbal"), "21")[0].note == mapping.KNOWN_UNMAPPED["21"]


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
    dc = next((r for r in rows if r["type_id"] == "20" and r["sport"] == "soccer"), None)
    assert dc is not None
    assert dc["reason"] == mapping.KNOWN_UNMAPPED["20"]
    assert dc["count"] >= 1 and dc["fixture_count"] >= 1
    assert dc["sample_names"] and dc["sample_odds"], dc
    assert any("Zápas" in n or "Dvojtip" in n for n in dc["sample_names"])
    # klasifikované typy sa do evidencie nedostanú
    assert not any(r["type_id"] == "19" for r in rows)
    assert not any(r["type_id"] == "25" and r["sport"] == "soccer" for r in rows)
    # obdobie sa dá odhadnúť z natívneho prefixu názvu (nie klasifikácia): „1. tretina - …“ -> „tretina“
    third = next((r for r in rows if r["type_id"] == "107"), None)
    assert third is not None and third["period_hint"] == "tretina"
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
        row = next((r for r in rows if r["native_identifiers"].get("type_id") == "20"), None)
        assert row is not None and row["status"] == "pending"
        assert row["existing_evidence"]["occurrences"] >= 1
        # opakované vloženie: rovnaký počet riadkov, vyšší observation_count, rovnaká decision_revision
        n2 = submit_adapter_review_evidence(q, "Synottip", items, now=1060.0)
        rows2 = q.list_proposals(category="market_classification", bookmaker="Synottip")
        assert len(rows2) == len(rows) and n2 == len(items)
        row2 = next(r for r in rows2 if r["native_identifiers"].get("type_id") == "20")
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
    m20 = _typed(fx, "20")[0]
    assert m20.semantics is None                                 # bez významu…
    assert all(s.price is not None for s in m20.selections)      # …ale ceny a labely v kontrakte sú
    assert {s.name for s in m20.selections} == {"10", "02", "12"}
    # syntetický stav mimo ponuky: Rate 1 = pozastavené, cena sa nestráca do arbitráže
    raw = {"TipID": "42", "Name": "1", "Rate": 1, "State": 3}
    sel = mapping.selection(raw, None)
    assert sel.price is None and sel.status == "suspended" and sel.extra.get("rate") == 1


def run():
    test_probe_fixtures_decode_and_cover_everything()
    test_proven_rules_hold_on_production_probes()
    test_unproven_families_stay_unclassified_on_probes()
    test_ambiguous_variants_fail_closed()
    test_market_review_evidence_shape()
    test_review_queue_roundtrip_offline()
    test_native_identifiers_and_states_survive()
    print("synottip wave2b mapping: OK – 7 testov")


if __name__ == "__main__":
    run()
