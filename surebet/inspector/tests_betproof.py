"""Betproof §15.6/11/12 scenáre + reusable syntetické fixtures pre Coordinator testy.

Fixtures sú zámerne na reálnom čase (resolve_current číta stenu pre snapshot),
MutableClock ich posúva len v rámci platnosti; „refresh" = nové fixtures v novom čase.
"""
from __future__ import annotations

import copy
import json
import os
import time
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from .betproof import FIELDS, BetproofError, check_stat, checked_row, continuation_inputs, prove
from ..ingestion.contract import Semantics
from ..ingestion.semantics import engine_market

SPORT = "tennis"
CANONICAL, _ = engine_market(SPORT, Semantics(family="winner", way=2, period="match", scope="na"))
KEY = "k-test"
BOOKS = (("Tipos", "prematch", "11", "12", "13", "home", 2.2),
         ("Synottip", "prematch", "21", "22", "23", "away", 2.0))


class MutableClock:
    def __init__(self, t0=None):
        self.t = float(int(t0) if t0 is not None else int(time.time()))

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += float(seconds)
        return self.t

    def us(self):
        return int(self.t * 1_000_000)


def _leg_fields(book, source, fixture, mid, sid, outcome, price, start):
    return [book, source, fixture, mid, sid, outcome, price,
            "A - B", "Zápas", "1" if outcome == "home" else "2", start, "Liga"]


def make_selection(clock, *, inspector_since=None, scanner_first_seen=None, prices=None):
    """selection tvar pre prove(): {key, inspector_since, legs(FIELDS arrays), ...}."""
    start = clock.t + 3600
    prices = prices or {}
    legs = []
    for i, (book, source, fixture, mid, sid, outcome, price) in enumerate(BOOKS):
        legs.append(_leg_fields(book, source, fixture, mid, sid, outcome, prices.get(i, price), start))
    sel = {"key": KEY, "inspector_since": clock.t - 20 if inspector_since is None else inspector_since,
           "legs": legs}
    if scanner_first_seen is not None:
        sel["scanner_first_seen"] = scanner_first_seen
    return sel


def scanner_leg(book, source, fixture, mid, sid, outcome, price, *, updated, expires):
    return {"bookmaker": book, "outcome": outcome, "price": price, "stake": 50.0,
            "link": "https://example.invalid/neukladat", "updated": updated,
            "source": source, "fixture": fixture, "market_id": mid, "selection_id": sid,
            "trace": f"{source}|{mid}|{sid}", "expires": expires}


def _kickoff(selection, clock):
    legs = selection.get("legs") or []
    if legs and _num(legs[0][10]):
        return float(legs[0][10])
    if selection.get("start") is not None:
        return float(selection["start"])
    return clock.t + 3600


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def make_scanner_row(clock, selection, *, profit=5.0, prices=None, updated_age=2.0,
                      first_seen=None, start=None, reverse=False, klass="confirmed", settlement="verified",
                      updated_ages=None):
    prices = prices or {}
    legs = []
    for i, f in enumerate(selection["legs"]):
        legs.append(scanner_leg(f[0], f[1], f[2], f[3], f[4], f[5], prices.get(i, f[6]),
                                updated=clock.t - (updated_ages[i] if updated_ages else updated_age),
                                expires=clock.t + 300))
    if reverse:
        legs.reverse()
    return {"key": KEY, "profit": profit, "sport": SPORT, "league": "Liga", "live": False,
            "score": None, "clock": None, "home": "A", "away": "B",
            "start": start or selection.get("start") or _iso(_kickoff(selection, clock)), "market": "Zápas",
            "canonical_market": CANONICAL, "total_stake": 100.0, "klass": klass,
            "reasons": [], "settlement": settlement, "risks": [], "basis": "unknown",
            "assumptions": [], "canonical_id": "ev-1", "identity_verified": True,
            "identity_valid_until": clock.t + 300,
            "first_seen": clock.t - 50 if first_seen is None else first_seen,
            "legs": legs}


def _iso(ts):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def write_scanner(path, rows, clock):
    Path(path).write_text(json.dumps({"updated": clock.t, "surebets_count": len(rows),
                                      "surebets": rows}), encoding="utf-8")
    return Path(path)


def _semantics():
    return Semantics(family="winner", way=2, period="match", scope="na")


def inspector_leg(f, clock, *, price=None, native_start=None, confirmed_status="refreshed", updated=None):
    sem = _semantics()
    return {"bookmaker": f[0], "source": f[1], "fixture": f[2], "market_id": f[3],
            "selection_id": f[4], "outcome": f[5], "price": f[6] if price is None else price,
            "stake": 50.0, "updated": clock.t - 2 if updated is None else updated, "event_name": f[7], "market_name": f[8],
            "selection_name": f[9], "native_start": float(f[10]) if native_start is None else native_start,
            "native_competition": f[11], "type_id": "19",
            "semantics": {"family": sem.family, "way": sem.way, "period": sem.period,
                          "scope": sem.scope, "unit": sem.unit, "line": sem.line,
                          "side": sem.side, "parts": []},
            "deep_link": {"bookmaker": f[0], "native_event_id": f[2], "native_market_id": f[3],
                          "native_selection_id": f[4],
                          "event_url": f"https://example.invalid/{f[2]}"}}


def make_inspector_row(clock, selection, *, active_since=None, prices=None, confirmed_age=2.0,
                       profit=5.0, klass="confirmed", settlement="verified",
                       settlement_status="compatible", pending=False, native_starts=None,
                       updated_ages=None, confirmed_ages=None, requested_age=1.0, event=None):
    prices = prices or {}
    legs = []
    for i, f in enumerate(selection["legs"]):
        legs.append(inspector_leg(f, clock, price=prices.get(i),
                                  native_start=None if native_starts is None else native_starts[i],
                                  updated=None if updated_ages is None else clock.t - updated_ages[i]))
    if active_since is None:
        active_since = selection["inspector_since"]
    proof_legs = []
    for i, (f, leg) in enumerate(zip(selection["legs"], legs)):
        proof_legs.append({"bookmaker": f[0], "source": f[1], "fixture_id": f[2],
                           "market_id": f[3], "selection_id": f[4], "outcome": f[5],
                           "price": leg["price"], "status": "refreshed",
                           "confirmed_at": clock.t - (confirmed_ages[i] if confirmed_ages else confirmed_age),
                           "quote_updated_at": clock.t - (confirmed_ages[i] if confirmed_ages else confirmed_age),
                           "quote_age_sec": confirmed_ages[i] if confirmed_ages else confirmed_age})
    proof = {"key": KEY, "opp_key": KEY, "status": "confirmed", "force_fresh": True,
             "guarantee_verified": True, "quotes_fresh": True, "episode_since": active_since,
             "generation": 7, "fingerprint": "proof-fp", "confirmed_profit": profit,
             "requested_at": clock.t - requested_age, "completed_at": clock.t - 0.5, "legs": proof_legs,
             "allocation": {"valid": True, "guarantee_safe": True, "preliminary": False,
                            "payout_basis": "market_outcomes",
                            "legs": copy.deepcopy(legs)}}
    row = {"key": KEY, "state": "active", "live": False, "actionable": True,
           "identity_verified": True, "identity_provisional": False, "pending_recheck": pending,
           "klass": klass, "settlement": settlement, "settlement_status": settlement_status,
           "market": CANONICAL, "active_since": active_since,
           "identity_valid_until": clock.t + 300, "actionable_until": clock.t + 60,
           "event": {"id": "ev-1", "sport": SPORT, "league": "Liga", "home": "A", "away": "B",
                     "start": _kickoff(selection, clock), "live": False, **(event or {})},
           "equivalence": {"engine_key": CANONICAL, "period_scope": ["match/na"],
                           "verified": True},
           "revalidation": {"status": "confirmed", "generation": 7},
           "legs": legs, "allocation": proof["allocation"], "profit": profit}
    return row, proof


class FakeArb:
    """Coordinator-facing stub: prove() volá revalidate_opportunity + state()."""

    def __init__(self, clock, row, proof):
        self.clock, self.row, self.proof = clock, row, proof
        self.calls = 0

    def revalidate_opportunity(self, key, *, force=True):
        self.calls += 1
        assert key == self.proof.get("key", KEY) and force is True
        return {"ok": True, "key": key, "revalidation": copy.deepcopy(self.proof)}

    def state(self):
        # Producer-like: Lane.view nesie celý sanitizovaný revalidation záznam vrátane legs.
        row = copy.deepcopy(self.row)
        row["revalidation"] = copy.deepcopy(self.proof)
        return {"now": self.clock.t, "running": True, "error": None,
                "eligibility": {"ok": True}, "opportunities": [row]}


def make_ticket(ordinal, selection, clock, *, submission="planned", accepted_price=None,
                accepted_us=0, planned_minor=4760):
    f = selection["legs"][ordinal]
    native = {"bookmaker": f[0], "outcome": f[5], "source": f[1], "fixture": f[2],
              "market_id": f[3], "selection_id": f[4], "trace": f"{f[1]}|{f[3]}|{f[4]}"}
    ticket = {"id": f"ticket-{ordinal}", "op": "op-1", "ordinal": ordinal, "account": "acc-1",
              "plan_rev": 1, "native": native, "planned_minor": planned_minor,
              "planned_odds": _canon(f[6]), "submission": submission, "result": "none",
              "prepare_id": None, "external_id": None, "submitted_us": None,
              "accepted_us": None, "accepted_minor": None, "accepted_odds": None,
              "decided_us": None, "version": 3}
    if submission == "accepted":
        ticket.update(external_id=f"ext-{ordinal}", accepted_us=accepted_us,
                      accepted_minor=planned_minor,
                      accepted_odds=_canon(f[6] if accepted_price is None else accepted_price))
    return ticket


def _canon(price):
    d = Decimal(str(price)).normalize()
    return format(d, "f")


def make_tickets(selection, clock, *, accepted=(), accepted_prices=None, accepted_us=None):
    accepted_prices = accepted_prices or {}
    return [make_ticket(i, selection, clock,
                        submission="accepted" if i in accepted else "planned",
                        accepted_price=accepted_prices.get(i),
                        accepted_us=clock.us() - 1_000_000 if accepted_us is None else accepted_us)
            for i in range(len(selection["legs"]))]


BOOKS3 = (("Tipos", "prematch", "11", "12", "13", "home", 3.4),
          ("Synottip", "prematch", "21", "22", "23", "draw", 3.6),
          ("FortunaSK", "prematch", "31", "32", "33", "away", 2.9))
CANONICAL3, _ = engine_market("soccer", Semantics(family="winner", way=3, period="match", scope="regulation"))


def make_selection3(clock, *, inspector_since=None, scanner_first_seen=None, prices=None):
    """Realistický 3-way soccer h2h selection (home/draw/away → market_outcomes)."""
    start = clock.t + 3600
    prices = prices or {}
    legs = []
    for i, (book, source, fixture, mid, sid, outcome, price) in enumerate(BOOKS3):
        legs.append(_leg_fields(book, source, fixture, mid, sid, outcome, prices.get(i, price), start))
    sel = {"key": KEY, "sport": "soccer", "canonical_market": CANONICAL3,
           "inspector_since": clock.t - 20 if inspector_since is None else inspector_since,
           "legs": legs}
    if scanner_first_seen is not None:
        sel["scanner_first_seen"] = scanner_first_seen
    return sel


def make_rows3(clock, selection, *, profit=4.0):
    """Scanner+Inspector riadky pre make_selection3 (soccer h2h way=3)."""
    sem = Semantics(family="winner", way=3, period="match", scope="regulation")
    slegs = [scanner_leg(f[0], f[1], f[2], f[3], f[4], f[5], f[6],
                         updated=clock.t - 2, expires=clock.t + 300) for f in selection["legs"]]
    srow = {"key": KEY, "profit": profit, "sport": "soccer", "league": "Liga", "live": False,
            "score": None, "clock": None, "home": "A", "away": "B",
            "start": selection.get("start") or _iso(_kickoff(selection, clock)),
            "market": "Zápas", "canonical_market": CANONICAL3, "total_stake": 100.0,
            "klass": "confirmed", "reasons": [], "settlement": "verified", "risks": [],
            "basis": "unknown", "assumptions": [], "canonical_id": "ev-3",
            "identity_verified": True, "identity_valid_until": clock.t + 300,
            "first_seen": (selection.get("scanner_first_seen") if selection.get("scanner_first_seen") is not None else clock.t - 50),
            "legs": slegs}
    ileg_dicts = []
    for f in selection["legs"]:
        leg = inspector_leg(f, clock, price=f[6])
        leg["semantics"] = {"family": sem.family, "way": sem.way, "period": sem.period,
                            "scope": sem.scope, "unit": sem.unit, "line": sem.line,
                            "side": sem.side, "parts": []}
        ileg_dicts.append(leg)
    proof_legs = [{"bookmaker": f[0], "source": f[1], "fixture_id": f[2], "market_id": f[3],
                   "selection_id": f[4], "outcome": f[5], "price": f[6], "status": "refreshed",
                   "confirmed_at": clock.t - 2, "quote_updated_at": clock.t - 2, "quote_age_sec": 2}
                  for f in selection["legs"]]
    alloc = {"valid": True, "guarantee_safe": True, "preliminary": False,
             "payout_basis": "market_outcomes", "legs": copy.deepcopy(ileg_dicts)}
    active_since = selection["inspector_since"]
    proof = {"key": KEY, "opp_key": KEY, "status": "confirmed", "force_fresh": True,
             "guarantee_verified": True, "quotes_fresh": True, "episode_since": active_since,
             "generation": 9, "fingerprint": "proof-fp3", "confirmed_profit": profit,
             "requested_at": clock.t - 1, "completed_at": clock.t - 0.5, "legs": proof_legs,
             "allocation": alloc}
    irow = {"key": KEY, "state": "active", "live": False, "actionable": True,
            "identity_verified": True, "identity_provisional": False, "pending_recheck": False,
            "klass": "confirmed", "settlement": "verified", "settlement_status": "compatible",
            "market": CANONICAL3, "active_since": active_since,
            "identity_valid_until": clock.t + 300, "actionable_until": clock.t + 60,
            "event": {"id": "ev-3", "sport": "soccer", "league": "Liga", "home": "A", "away": "B",
                      "start": _kickoff(selection, clock), "live": False},
            "equivalence": {"engine_key": CANONICAL3, "period_scope": ["match/regulation"], "verified": True},
            "revalidation": {"status": "confirmed", "generation": 9},
            "legs": ileg_dicts, "allocation": alloc, "profit": profit}
    return srow, FakeArb(clock, irow, proof)


def refresh(arb, path, clock, selection, first_seen=None, *, prices=None,
            scanner_kw=None, inspector_kw=None):
    """Prepíše Scanner súbor + FakeArb riadok v aktuálnom čase hodiny.

    Štart zápasu sa nemení (berie sa zo selection.legs[0][10] / selection['start']),
    takže posunutie MutableClock nemení kickoff. Ceny v oboch zdrojoch nahradí
    dict {ordinal: price}; first_seen zachová pôvodnú epizódu Scannera.
    Vracia (selection, scanner_row, arb) pripravené na prove().
    """
    selection = copy.deepcopy(selection)
    for ordinal, price in (prices or {}).items():
        selection["legs"][ordinal][6] = price
    srow = make_scanner_row(clock, selection, first_seen=first_seen, **(scanner_kw or {}))
    write_scanner(path, [srow], clock)
    row, proof = make_inspector_row(clock, selection, **(inspector_kw or {}))
    arb.row, arb.proof = row, proof
    return selection, srow, arb


def refresh3(arb, path, clock, selection, first_seen=None, *, accepted=(), accepted_us=None):
    """Ako refresh() pre 3-way: prepíše súbor+FakeArb, zachováva štart aj first_seen."""
    selection = copy.deepcopy(selection)
    if first_seen is not None:
        selection["scanner_first_seen"] = first_seen
    srow, new_arb = make_rows3(clock, selection)
    write_scanner(path, [srow], clock)
    arb.row, arb.proof = new_arb.row, new_arb.proof
    tickets = make_tickets(selection, clock, accepted=accepted, accepted_us=accepted_us)
    return selection, srow, arb, tickets


class BetproofTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.clock = MutableClock()
        self.selection = make_selection(self.clock)
        self.path = Path(self.tmp.name) / "state.json"

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, *, scanner_kw=None, inspector_kw=None, selection=None):
        selection = selection or self.selection
        srow = make_scanner_row(self.clock, selection, **(scanner_kw or {}))
        write_scanner(self.path, [srow], self.clock)
        row, proof = make_inspector_row(self.clock, selection, **(inspector_kw or {}))
        return selection, srow, FakeArb(self.clock, row, proof)

    def test_fresh_prove_and_row_shape(self):
        selection, srow, arb = self.build(scanner_kw={"reverse": True})
        out = prove(arb, self.path, selection, make_tickets(selection, self.clock), self.clock)
        row = out["row"]
        self.assertEqual(row["key"], KEY)
        self.assertEqual(row["canonical_market"], CANONICAL)
        self.assertEqual(row["first_seen"], srow["first_seen"])
        self.assertEqual(row["inspector_since"], selection["inspector_since"])
        self.assertEqual(row["fields"], selection["legs"])  # pôvodné FIELDS arrays
        self.assertEqual(len(row["legs"]), 2)
        self.assertTrue(all(isinstance(leg["price"], float) for leg in row["legs"]))
        self.assertIsInstance(row["deadline_us"], int)
        self.assertEqual(len(row["fingerprint"]), 64)
        self.assertEqual(len(out["digest"]), 64)
        self.assertEqual(out["generation"], 7)
        st = os.stat(self.path)
        self.assertEqual(out["stat"], (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns))
        check_stat(self.path, out["stat"])  # guard ok
        self.assertNotIn("http", json.dumps(row).lower())
        self.assertEqual(out["accepted"], [])
        self.assertEqual(out["remaining"], [0, 1])

    def test_mutable_clock_refresh(self):
        selection, _, arb = self.build()
        prove(arb, self.path, selection, make_tickets(selection, self.clock), self.clock)
        self.clock.advance(40)  # za publish limit aj actionable oknom
        with self.assertRaises(BetproofError):
            prove(arb, self.path, selection, make_tickets(selection, self.clock), self.clock)
        # refresh: čerstvé fixtures v novom čase
        self.selection = make_selection(self.clock)
        selection2, _, arb2 = self.build()
        prove(arb2, self.path, selection2, make_tickets(selection2, self.clock), self.clock)

    def test_episode_price_and_pending_rejections(self):
        cases = [
            ({"inspector_kw": {"active_since": self.clock.t - 5}}, "epizóda inspektora"),
            ({"scanner_kw": {"prices": {0: 2.5}}}, "cena scannera"),
            ({"inspector_kw": {"prices": {1: 2.5}}}, "cena inspektora"),
            ({"inspector_kw": {"event": {"id": None}}}, "neznáma udalosť pre limit expozície"),
            ({"inspector_kw": {"pending": True}}, "pending"),
            ({"inspector_kw": {"settlement_status": "unknown"}}, "settlement_status"),
            ({"inspector_kw": {"klass": "provisional"}}, "klass"),
            ({"inspector_kw": {"native_starts": [self.clock.t - 1, self.clock.t + 3600]}}, "native_start"),
        ]
        for kw, why in cases:
            with self.subTest(why=why):
                selection, _, arb = self.build(**kw)
                with self.assertRaises(BetproofError):
                    prove(arb, self.path, selection, make_tickets(selection, self.clock), self.clock)

    def test_profit_freshness_thresholds(self):
        # ≥10 % ROI: potvrdenie staré 16 s nestačí (limit 15 s)
        selection, _, arb = self.build(inspector_kw={"profit": 12.0, "confirmed_age": 16.0},
                                       scanner_kw={"profit": 12.0, "updated_age": 2.0})
        with self.assertRaises(BetproofError):
            prove(arb, self.path, selection, make_tickets(selection, self.clock), self.clock)
        # ≥20 %: confirmed_at pred epizódou nestačí
        ep = selection["inspector_since"]
        selection, _, arb = self.build(inspector_kw={"profit": 25.0, "confirmed_age": 30.0},
                                       scanner_kw={"profit": 25.0})
        arb.proof["legs"] = [dict(l, confirmed_at=ep - 1, quote_updated_at=ep - 1) for l in arb.proof["legs"]]
        with self.assertRaises(BetproofError):
            prove(arb, self.path, selection, make_tickets(selection, self.clock), self.clock)

    def test_duplicate_key_and_symlink_and_stat_guard(self):
        selection, srow, arb = self.build()
        write_scanner(self.path, [srow, copy.deepcopy(srow)], self.clock)
        with self.assertRaises(BetproofError):
            prove(arb, self.path, selection, make_tickets(selection, self.clock), self.clock)
        write_scanner(self.path, [srow], self.clock)
        link = Path(self.tmp.name) / "link.json"
        link.symlink_to(self.path)
        with self.assertRaises(BetproofError):
            prove(arb, link, selection, make_tickets(selection, self.clock), self.clock)
        out = prove(arb, self.path, selection, make_tickets(selection, self.clock), self.clock)
        self.clock.advance(1)
        write_scanner(self.path, [srow], self.clock)
        with self.assertRaises(BetproofError):
            check_stat(self.path, out["stat"])  # prepísaný súbor ≠ pôvodná momentka

    def test_accepted_price_exception_section_15_12(self):
        accepted_us = self.clock.us() - 5_000_000
        snapshot_row = make_scanner_row(self.clock, self.selection)
        selection = dict(self.selection, snapshot=snapshot_row,
                         sequence=[0, 1])
        tickets = make_tickets(selection, self.clock, accepted=(0,), accepted_us=accepted_us)
        # verejná cena prvej nohy klesla 2.2 -> 2.14 v oboch zdrojoch; druhá presne plánovaná
        _, _, arb = self.build(scanner_kw={"prices": {0: 2.14}},
                               inspector_kw={"prices": {0: 2.14}})
        out = prove(arb, self.path, selection, tickets, self.clock)
        self.assertEqual(out["row"]["legs"][0]["price"], 2.2)   # prijatý kurz z knihy
        self.assertEqual(out["row"]["legs"][1]["price"], 2.0)
        self.assertEqual(out["accepted"], [0])
        self.assertEqual(out["remaining"], [1])
        # zmena akceptovaného kurzu na doklade od plánu -> žiadny ďalší pokyn
        bad = make_tickets(selection, self.clock, accepted=(0,), accepted_prices={0: 2.19},
                           accepted_us=accepted_us)
        with self.assertRaises(BetproofError):
            prove(arb, self.path, selection, bad, self.clock)
        # zostávajúca scanner noha staršia než prijatie -> blokovať
        _, _, arb = self.build(scanner_kw={"prices": {0: 2.14}, "updated_age": 10.0},
                               inspector_kw={"prices": {0: 2.14}})
        with self.assertRaises(BetproofError):
            prove(arb, self.path, selection, tickets, self.clock)

    def test_continuation_inputs_replaces_only_accepted_price(self):
        accepted_us = self.clock.us() - 5_000_000
        selection = self.selection
        plan = {"key": KEY, "inspector_since": selection["inspector_since"],
                "legs": copy.deepcopy(selection["legs"]), "sequence": [0, 1],
                "canonical_market": CANONICAL,
                "until": self.clock.t + 120}
        tickets = make_tickets(selection, self.clock, accepted=(0,), accepted_us=accepted_us)
        scanner_row = make_scanner_row(self.clock, selection, prices={0: 2.14})
        inspector_row, _proof = make_inspector_row(self.clock, selection, prices={0: 2.14})
        inspector_row["revalidation"] = {"status": "confirmed", "generation": 7, "legs": _proof["legs"]}
        before = copy.deepcopy(plan["legs"])
        reqs = continuation_inputs(plan, tickets, scanner_row, inspector_row, self.clock.t)
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0]["legs"][0][6], 2.14)
        self.assertEqual(reqs[0]["legs"][1], before[1])
        self.assertEqual(plan["legs"], before)  # žiadna mutácia vstupu
        # neprijatý prefix (prijatá len druhá) -> odmietnuť
        bad = make_tickets(selection, self.clock, accepted=(1,), accepted_us=accepted_us)
        with self.assertRaises(BetproofError):
            continuation_inputs(plan, bad, scanner_row, inspector_row, self.clock.t)

    def test_checked_row_shared_deadline_all_legs(self):
        selection, _, arb = self.build()
        result = arb.revalidate_opportunity(KEY, force=True)
        result = {**result, "state": arb.state()}
        request = {"key": KEY, "episode": selection["inspector_since"],
                   "until": self.clock.t + 120, "legs": copy.deepcopy(selection["legs"])}
        row = checked_row(request, result, self.clock.t)
        self.assertLessEqual(row["deadline"], self.clock.t + 60)  # actionable_until
        result["state"]["opportunities"][0]["legs"][1]["native_start"] = self.clock.t + 10
        request["legs"][1][10] = self.clock.t + 10
        row = checked_row(request, result, self.clock.t)
        self.assertAlmostEqual(row["deadline"], self.clock.t + 10, places=6)

    def test_row_metadata_and_ages(self):
        selection, _, arb = self.build()
        out = prove(arb, self.path, selection, make_tickets(selection, self.clock), self.clock)
        row = out["row"]
        self.assertEqual(row["event_id"], "ev-1")
        leg = row["legs"][0]
        for k in ("event_name", "market_name", "selection_name", "semantics",
                  "inspector_updated", "confirmed_at", "native_start"):
            self.assertIn(k, leg)
        self.assertEqual(leg["status"], "refreshed")
        self.assertEqual(out["ages"]["limit_sec"], 30.0)
        self.assertEqual(out["ages"]["legs"][0]["inspector_updated"], leg["inspector_updated"])
        self.assertLessEqual(out["deadline_us"], int((self.clock.t + 28) * 1_000_000) + 1_000_000)

    def test_remaining_needs_both_confirmations_after_acceptance(self):
        accepted_us = self.clock.us() - 5_000_000
        snapshot_row = make_scanner_row(self.clock, self.selection)
        selection = dict(self.selection, snapshot=snapshot_row, sequence=[0, 1])
        tickets = make_tickets(selection, self.clock, accepted=(0,), accepted_us=accepted_us)
        # restante: inspector confirmed_at pred prijatím (age 10 s > 5 s od prijatia)
        _, _, arb = self.build(scanner_kw={"prices": {0: 2.14}},
                               inspector_kw={"prices": {0: 2.14}, "confirmed_ages": [2.0, 10.0],
                                             "updated_ages": [2.0, 2.0]})
        with self.assertRaises(BetproofError):
            prove(arb, self.path, selection, tickets, self.clock)
        # restante: quote_updated_at skorší než confirmed_at a pred prijatím → blokovať
        _, _, arb = self.build(scanner_kw={"prices": {0: 2.14}},
                               inspector_kw={"prices": {0: 2.14}})
        arb.proof["legs"][1] = dict(arb.proof["legs"][1], quote_updated_at=self.clock.t - 10)
        with self.assertRaises(BetproofError):
            prove(arb, self.path, selection, tickets, self.clock)
        # scan-time updated starý (producer!) s čerstvým confirmed_at → OK
        _, _, arb = self.build(scanner_kw={"prices": {0: 2.14}},
                               inspector_kw={"prices": {0: 2.14}, "updated_ages": [2.0, 25.0]})
        prove(arb, self.path, selection, tickets, self.clock)

    def test_high20_strict_post_detection_both_sources(self):
        # scanner ≥20 % ale updated == first_seen (nie striktne po) → odmietnuť
        selection, _, arb = self.build(scanner_kw={"profit": 25.0, "updated_age": 50.0})
        with self.assertRaises(BetproofError):
            prove(arb, self.path, selection, make_tickets(selection, self.clock), self.clock)
        # inspector ≥20 %, confirmed_at == requested_at → POVOLENÉ (rovnosť, revalidator)
        selection, _, arb = self.build(inspector_kw={"profit": 25.0, "requested_age": 2.0, "confirmed_age": 2.0},
                                       scanner_kw={"profit": 25.0})
        prove(arb, self.path, selection, make_tickets(selection, self.clock), self.clock)
        # inspector ≥20 %, confirmed_at pred requested_at → odmietnuť
        selection, _, arb = self.build(inspector_kw={"profit": 25.0, "requested_age": 1.0, "confirmed_age": 5.0},
                                       scanner_kw={"profit": 25.0})
        with self.assertRaises(BetproofError):
            prove(arb, self.path, selection, make_tickets(selection, self.clock), self.clock)

    def test_scanner_reread_after_slow_arb(self):
        selection, srow, arb = self.build()
        selection = dict(selection, scanner_first_seen=srow["first_seen"])
        calls = {"n": 0}
        orig = arb.revalidate_opportunity
        def slow(key, *, force=True):
            calls["n"] += 1
            # počas revalidácie sa Scanner súbor prepíše novšou epizódou
            bad = make_scanner_row(self.clock, selection, first_seen=self.clock.t - 10)
            write_scanner(self.path, [bad], self.clock)
            return orig(key, force=force)
        arb.revalidate_opportunity = slow
        with self.assertRaises(BetproofError):
            prove(arb, self.path, selection, make_tickets(selection, self.clock), self.clock)
        self.assertEqual(calls["n"], 1)

    def test_three_leg_realistic(self):
        selection = make_selection3(self.clock)
        srow, arb = make_rows3(self.clock, selection)
        write_scanner(self.path, [srow], self.clock)
        out = prove(arb, self.path, selection, make_tickets(selection, self.clock), self.clock)
        self.assertEqual(len(out["row"]["legs"]), 3)
        self.assertEqual(out["row"]["canonical_market"], CANONICAL3)
        self.assertEqual(out["row"]["event_id"], "ev-3")
        # 3-way po prijatí prvej: refresh3 zachováva zvyšné presne
        accepted_us = self.clock.us() - 5_000_000
        sel2 = dict(selection, snapshot=srow, sequence=[0, 1, 2])
        tickets = make_tickets(sel2, self.clock, accepted=(0,), accepted_us=accepted_us)
        sel2, srow2, arb2, tickets = refresh3(arb, self.path, self.clock, sel2,
                                              first_seen=srow["first_seen"],
                                              accepted=(0,), accepted_us=accepted_us)
        sel2["snapshot"] = srow
        out = prove(arb2, self.path, sel2, tickets, self.clock)
        self.assertEqual(out["accepted"], [0])
        self.assertEqual(out["remaining"], [1, 2])

    def test_empty_tickets_select_quote_reserve(self):
        selection, _, arb = self.build()
        out = prove(arb, self.path, selection, [], self.clock)
        self.assertEqual(out["accepted"], [])
        self.assertEqual(out["remaining"], [0, 1])
        # [] + explicit (non-ascending) sequence: accepted prázdny, remaining = sequence
        selection2 = dict(selection, sequence=[1, 0])
        out = prove(arb, self.path, selection2, [], self.clock)
        self.assertEqual(out["remaining"], [1, 0])
        self.assertEqual(out["sequence"], [1, 0])
        # neúplný zoznam (1 z 2) stále odmietnuť
        with self.assertRaises(BetproofError):
            prove(arb, self.path, selection, make_tickets(selection, self.clock)[:1], self.clock)

    def test_three_leg_nonascending_sequence(self):
        selection = make_selection3(self.clock)
        srow, arb = make_rows3(self.clock, selection)
        write_scanner(self.path, [srow], self.clock)
        accepted_us = self.clock.us() - 5_000_000
        # poradie [2,0,1]: prijaté len ordinal 2 (prvý v sequence) je validný prefix
        sel = dict(selection, snapshot=srow, sequence=[2, 0, 1])
        tickets = make_tickets(sel, self.clock, accepted=(2,), accepted_us=accepted_us)
        # verejná cena ordinalu 2 zmenená v oboch zdrojoch
        sel_b, srow_b, arb_b, _ = refresh3(arb, self.path, self.clock, sel,
                                           first_seen=srow["first_seen"], accepted=(2,),
                                           accepted_us=accepted_us)
        sel_b["snapshot"] = srow
        sel_b["sequence"] = [2, 0, 1]
        out = prove(arb_b, self.path, sel_b, tickets, self.clock)
        self.assertEqual(out["accepted"], [2])
        self.assertEqual(out["remaining"], [0, 1])
        # prijaté len ordinal 0 pri sequence [2,0,1] NIE je prefix → odmietnuť
        tickets_bad = make_tickets(sel, self.clock, accepted=(0,), accepted_us=accepted_us)
        with self.assertRaises(BetproofError):
            prove(arb_b, self.path, sel_b, tickets_bad, self.clock)
        # prijaté {2,1} pri sequence [2,0,1] tiež nie je prefix (1 je posledný)
        tickets_bad2 = make_tickets(sel, self.clock, accepted=(2, 1), accepted_us=accepted_us)
        with self.assertRaises(BetproofError):
            prove(arb_b, self.path, sel_b, tickets_bad2, self.clock)

    def test_canon_odds_two(self):
        from .betproof import _canon_odds
        from decimal import Decimal
        self.assertEqual(_canon_odds("2"), Decimal("2"))
        self.assertEqual(_canon_odds("2.2"), Decimal("2.2"))
        for bad in ("2.0", "1", "1.0", "0.5", "", "abc", "2.20"):
            with self.assertRaises(BetproofError, msg=bad):
                _canon_odds(bad)

    def test_payout_basis_both_sides_required(self):
        # Inspector legs_only allocation → odmietnuť (checked_row sám to povoľuje pre legacy helper, prove nie)
        selection, _, arb = self.build(inspector_kw={})
        arb.row["allocation"] = dict(arb.row["allocation"], payout_basis="legs_only")
        arb.proof["allocation"] = dict(arb.proof["allocation"], payout_basis="legs_only")
        with self.assertRaises(BetproofError):
            prove(arb, self.path, selection, make_tickets(selection, self.clock), self.clock)
        # Scanner bez market_outcomes: zmeníme canonical na nepodporovaný → snapshot payout_basis None
        selection, _, arb = self.build(scanner_kw={"profit": 5.0})
        srow = make_scanner_row(self.clock, selection)
        srow["canonical_market"] = "neexistujuci_trh"
        write_scanner(self.path, [srow], self.clock)
        with self.assertRaises(BetproofError):
            prove(arb, self.path, selection, make_tickets(selection, self.clock), self.clock)

    def test_fingerprint_independent_of_key_price_order(self):
        selection, _, arb = self.build()
        out1 = prove(arb, self.path, selection, make_tickets(selection, self.clock), self.clock)
        # iné key epizódy + iné poradie legs v selection → rovnaký fingerprint
        sel2 = copy.deepcopy(selection)
        sel2["legs"] = list(reversed(sel2["legs"]))
        sel2["key"] = "iny-kluc-epizody"
        # scanner/inspector kľúč musí sedieť s prove key cez FakeArb; prepíš fixtures na nový kľúč
        srow = make_scanner_row(self.clock, sel2)
        srow["key"] = "iny-kluc-epizody"
        write_scanner(self.path, [srow], self.clock)
        row, proof = make_inspector_row(self.clock, sel2)
        row["key"] = proof["key"] = proof["opp_key"] = "iny-kluc-epizody"
        arb2 = FakeArb(self.clock, row, proof)
        out2 = prove(arb2, self.path, sel2, [], self.clock)
        self.assertEqual(out1["fingerprint"], out2["fingerprint"])
        self.assertNotEqual(out1["digest"], out2["digest"])

    def test_more_than_four_legs_denied(self):
        selection = make_selection(self.clock)
        leg = selection["legs"][0]
        five = [list(leg),
                list(selection["legs"][1]),
                [leg[0], leg[1], "99", leg[3], "98", "home", 2.0] + list(leg[7:]),
                [leg[0], leg[1], "98", leg[3], "97", "home", 2.0] + list(leg[7:]),
                [leg[0], leg[1], "97", leg[3], "96", "home", 2.0] + list(leg[7:])]
        bad = dict(selection, legs=five)
        _, _, arb = self.build(selection=selection)
        with self.assertRaises(BetproofError):
            prove(arb, self.path, bad, [], self.clock)

    def test_producer_stale_scan_updated_fresh_revalidation(self):
        # #1: scan-time leg.updated 25 s starý, revalidation confirmed_at čerstvý → OK
        selection, _, arb = self.build(
            inspector_kw={"updated_ages": [25.0, 25.0], "confirmed_age": 1.0})
        out = prove(arb, self.path, selection, make_tickets(selection, self.clock), self.clock)
        self.assertEqual(out["ages"]["legs"][0]["confirmed_at"], self.clock.t - 1.0)
        # #2: scanner leg.updated 20 s pred first_seen pri <20 % → OK (v okne 30 s)
        selection, _, arb = self.build(scanner_kw={"updated_age": 20.0})
        prove(arb, self.path, selection, make_tickets(selection, self.clock), self.clock)
        # quote_updated_at starší než limit a skorší než confirmed_at → odmietnuť (arb.py:665-670)
        selection, _, arb = self.build()
        arb.proof["legs"][0] = dict(arb.proof["legs"][0], quote_updated_at=self.clock.t - 40)
        with self.assertRaises(BetproofError):
            prove(arb, self.path, selection, make_tickets(selection, self.clock), self.clock)

    def test_keyerror_maps_to_opportunity_changed(self):
        selection, _, arb = self.build()
        def gone(key, *, force=True):
            raise KeyError("opportunity_not_found")
        arb.revalidate_opportunity = gone
        with self.assertRaises(BetproofError) as cm:
            prove(arb, self.path, selection, [], self.clock)
        self.assertEqual(cm.exception.code, "opportunity_changed")
        self.assertEqual(cm.exception.status, 409)

    def test_founder_fields_not_required(self):
        # #4: iný founder home/away/league/canonical_id v snapshots → OK
        accepted_us = self.clock.us() - 5_000_000
        snapshot_row = make_scanner_row(self.clock, self.selection, first_seen=self.clock.t - 50)
        snapshot_row.update(home="X", away="Y", league="Iná liga", canonical_id="canon-iny")
        selection = dict(self.selection, snapshot=snapshot_row, sequence=[0, 1],
                         scanner_first_seen=snapshot_row["first_seen"])
        tickets = make_tickets(selection, self.clock, accepted=(0,), accepted_us=accepted_us)
        _, _, arb = self.build(scanner_kw={"prices": {0: 2.14}},
                               inspector_kw={"prices": {0: 2.14},
                                             "event": {"home": "X", "away": "Y"}})
        out = prove(arb, self.path, selection, tickets, self.clock)
        self.assertEqual(out["accepted"], [0])


def run():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(BetproofTest)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise SystemExit(1)


if __name__ == "__main__":
    run()
