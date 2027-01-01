"""R39 native selection proof through Gateway -> Inspector -> pilot DRY dispatch.

Offline only. Nike/Synottip inputs are small faithful native-schema observations;
Tipsport uses its real CDP CaptureSource and recorded replay envelopes. Raw capture
metadata is the only source of confirmation times; opportunity and proof rows are
never hand-built.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import requests

from .. import config, settlement_tiers
from ..bookmakers.nike import INFO as NIKE_INFO
from ..bookmakers.nike.mapping import prematch_fixture as nike_map
from ..bookmakers.synottip import INFO as SYNOTTIP_INFO
from ..bookmakers.synottip.mapping import live as synottip_live_map
from ..bookmakers.synottip.mapping import prematch as synottip_map
from ..bookmakers.tipsport.cdp_source import CaptureSource as TipsportCDP
from ..identity import exact_name
from ..ingestion import contract, registry, wire
from ..ingestion.adapter import BatchBuilder, Item
from ..ingestion.contract import OPEN, Health
from ..ingestion.store import OddsStore
from ..inspector.arb import ArbSearch
from ..inspector.hub import Endpoint, Hub
from ..inspector.revalidator import ArbRevalidator
from ..inspector.tests import _manual_arb_run
from ..match_store import MatchStore
from .pilot_exec_bridge import PilotArbDispatcher
from .tests_r27f_telegram_parity import _StubEngine

ROOT = Path(__file__).resolve().parents[2]
REPLAY = ROOT / "surebet/bookmakers/tipsport/fixtures/replay"
KEYS = {"NikeSK": "nike", "Synottip": "synottip", "TipsportSK": "tipsport"}
SOURCES = {"NikeSK": "prematch", "Synottip": "prematch", "TipsportSK": "prematch-cdp"}
NIKE_EID = "1019850826"
NIKE_MID = "966619141"
SYNOTTIP_EID = 3925289
SYNOTTIP_MID = 925001
SYNOTTIP_IDS = {"over": 925101, "under": 925102}
NIKE_IDS = {"under": "49", "over": "50"}
OFFLINE_NOW = 1794842056.328303
OFFLINE_START = 1795542300.0


def _json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _rival_price(base: float) -> float:
    # About 4 % ROI after native three-decimal rounding; below high-ROI refresh gates.
    price = round(1.0 / (1.0 / 1.04 - 1.0 / base), 3)
    assert price > 1.0 and 1.0 / base + 1.0 / price < 1.0
    assert (1.0 / (1.0 / base + 1.0 / price) - 1.0) * 100.0 < 10.0
    return price


def _nike_raw(home: str, away: str, start: float, competition: str, line: float,
              at: float, prices: dict[str, float]):
    def cell(role: str) -> dict:
        return {"type": "selection", "tip": NIKE_IDS[role],
                "name": ("menej" if role == "under" else "viac") + f" ako {line}",
                "odds": prices[role], "enabled": True, "locked": False}

    event = {"sportEventId": NIKE_EID, "sportId": "1", "matchTemplate": "H2H",
             "participants": [home, away],
             "expiration": datetime.fromtimestamp(start, timezone.utc).isoformat(),
             "isLive": False, "tournamentId": "3108", "tournamentName": competition,
             "betCount": 1, "statisticsId": "", "streams": []}
    bet = {"betId": NIKE_MID, "marketId": "3675", "betParams": [str(line)],
           "bettingState": "running", "game": "Prematch",
           "header": f"{home} - {away} Počet gólov",
           "selectionGrid": [[cell(role) for role in ("under", "over")]],
           "sportEventId": NIKE_EID}
    return nike_map(event, [bet], at, "/futbal", max_age=300.0, transport="REST:detail")


def _synottip_raw(home: str, away: str, start: float, competition: str, line: float,
                  prices: dict[str, float], *, live: bool = False):
    odds = [{"TipID": SYNOTTIP_IDS[role],
             "Name": ("pod" if role == "under" else "nad") + f" ({line})",
             "Rate": prices[role]} for role in ("under", "over")]
    event = {"Id": SYNOTTIP_EID, "Name": f"{home} - {away}",
             "Date": (datetime.fromtimestamp(start, timezone.utc).isoformat() if live
                      else {"Value": int(start * 1000)}),
             "GameGroups": [{"Name": "Hlavné trhy", "Games": [{
                 "ID": "25", "Name": "Celkový počet gólov",
                 "Details": [{"ID": SYNOTTIP_MID, "LineNumber": 1, "OddsList": odds}],
             }]}],
             "DetailCount": 1, "CategoryId": "xx3108", "IsLive": live}
    if live:
        event["ID"] = event.pop("Id")
        event["DetailsCount"] = event.pop("DetailCount")
    path = ({"Id": "16", "Name": "Futbal"}, {"Id": "3108", "Name": competition})
    return event, path


def _synottip_fixture(home: str, away: str, start: float, competition: str, line: float,
                      at: float, prices: dict[str, float]):
    event, path = _synottip_raw(home, away, start, competition, line, prices)
    return synottip_map("Futbal", path, event, confirmed_at=at, observed_at=at,
                        max_age=300.0, complete=True)


def _batch(info, source: str, fx, at: float):
    return BatchBuilder(info.bookmaker, source, lambda: at).build(
        [Item.of(fx)], Health(True, "ok", (), 60.0))


def _tipsport_native(*, stale_sibling: bool = False):
    offer = _json(REPLAY / "offer_default_competition3108.trim.json")
    detail = _json(REPLAY / "detail_control_8485447.trim.json")
    now = detail["received_at"] + (40.0 if stale_sibling else 1.0)
    src = TipsportCDP(clock=lambda: now)
    offer_item = {"url": "https://www.tipsport.sk" + offer["path"],
                  "host": "www.tipsport.sk", "body": None, "data": offer["body"],
                  "captured_at": offer["received_at"], "via": None}
    assert src.accept(offer_item) is None
    match_id = str(detail["body"]["match"]["id"])
    envelope = json.dumps({"schema": "tipsport-cdp-upload/1",
                           "request_started_at": detail["started_at"],
                           "captured_at": detail["received_at"], "kind": "detail",
                           "scope": {"op": "v3/matches", "match_id": match_id},
                           "payload": None})
    detail_item = {"url": "https://www.tipsport.sk" + detail["path"],
                   "host": "www.tipsport.sk", "body": envelope, "data": detail["body"],
                   "captured_at": detail["received_at"], "via": None}
    assert src.accept(detail_item) is None
    batches = src.collect()
    fx = next(fx for batch in batches for fx in batch.fixtures if fx.id == match_id)
    if stale_sibling:
        market, selections = _tipsport_total(fx)
        assert market.semantics.line == 2.5
        base_role = max(("over", "under"), key=lambda role: selections[role].price)
        sibling = selections["over" if base_role == "under" else "under"]
        when = sibling.extra.get("date_closed")
        cell = {"id": int(sibling.id), "eventId": int(market.id),
                "type": "o" if sibling.role == "over" else "u",
                "label": sibling.name, "odd": round(sibling.price + 0.01, 3),
                "bettingEnabled": True, "dateClosed": when}
        match = {"id": int(fx.id), "url": fx.url.removeprefix("https://www.tipsport.sk"),
                 "dateClosed": when, "inLive": False, "ended": False,
                 "participantHome": fx.home, "participantVisiting": fx.away,
                 "oppRows": [{"oppsTab": [cell]}]}
        annual = {"name": fx.competition, "oppHeaders": ["viac", "menej"],
                  "matches": [match]}
        tab = {"matchView": "ASIAN_TOTAL_25", "offerCompetitionAnnuals": [annual]}
        data = {"offerSuperSports": [{"id": {"superSportId": 16}, "name": "Futbal",
                                      "tabs": [tab]}]}
        payload = {"filterByDate": False, "results": False, "limit": 3000,
                   "matchViewFilters": [{"matchView": "ASIAN_TOTAL_25",
                                         "id": {"superSportId": 16}}]}
        body = json.dumps({"schema": "tipsport-cdp-upload/1",
                           "request_started_at": now - 2.5, "captured_at": now - 2.0,
                           "kind": "view",
                           "scope": {"op": "v3/offer", "match_view": "ASIAN_TOTAL_25",
                                     "super_sport_ids": [16]}, "payload": payload})
        update = {"url": "https://www.tipsport.sk/rest/offer/v3/offer?limit=3000",
                  "host": "www.tipsport.sk", "body": body, "data": data,
                  "captured_at": now - 2.0, "via": None}
        assert src.accept(update) is None
        batches += src.collect()
        fx = next(fx for batch in reversed(batches)
                  for fx in batch.fixtures if fx.id == match_id)
    return now, batches, fx, detail


def _tipsport_total(fx):
    choices = []
    for market in fx.markets:
        sem = market.semantics
        if not (market.status == OPEN and sem and sem.family == "totals" and sem.way == 2
                and sem.period == "match" and sem.scope == "regulation" and sem.unit == "goals"
                and sem.side is None and sem.line is not None and (2 * sem.line) % 2 == 1):
            continue
        by_role = {s.role: s for s in market.selections}
        if set(by_role) == {"over", "under"} and all(
                s.status == OPEN and s.price is not None and s.price > 1.20
                for s in by_role.values()):
            choices.append((market, by_role))
    assert choices, "recorded Tipsport detail has no usable regulation half-line total"
    return next((choice for choice in choices if choice[0].semantics.line == 2.5),
                sorted(choices, key=lambda choice: choice[0].semantics.line)[0])


def _scenario(pair: tuple[str, str], *, stale: bool = False):
    assert pair in (("NikeSK", "Synottip"), ("NikeSK", "TipsportSK"),
                    ("Synottip", "TipsportSK"))
    assert not stale or pair == ("NikeSK", "TipsportSK")
    tips_batches = None
    tips_detail = None
    if "TipsportSK" in pair:
        now, tips_batches, tips_fx, tips_detail = _tipsport_native(stale_sibling=stale)
        tips_market, tips_sels = _tipsport_total(tips_fx)
        home, away, start = tips_fx.home, tips_fx.away, tips_fx.start
        competition = tips_fx.competition
        line = tips_market.semantics.line
        base = "TipsportSK"
        base_role = max(("over", "under"), key=lambda role: tips_sels[role].price)
        base_price = tips_sels[base_role].price
        base_stamp = tips_detail["started_at"]
        base_expected = {"bookmaker": base, "source": SOURCES[base], "fixture": tips_fx.id,
                         "market_id": tips_market.id, "selection_id": tips_sels[base_role].id,
                         "outcome": base_role, "price": base_price, "stamp": base_stamp}
    else:
        now = OFFLINE_NOW
        home, away, start, competition, line = "Bodö Glimt", "LASK Linz", OFFLINE_START, "Liga majstrov", 2.5
        base, base_role, base_price, base_stamp = "NikeSK", "under", 2.06, now - 40.0 if stale else now - 4.0
        base_expected = {"bookmaker": base, "source": SOURCES[base], "fixture": NIKE_EID,
                         "market_id": NIKE_MID, "selection_id": NIKE_IDS[base_role],
                         "outcome": base_role, "price": base_price, "stamp": base_stamp}

    rival = next(book for book in pair if book != base)
    rival_role = "over" if base_role == "under" else "under"
    rival_price = _rival_price(base_price)
    rival_stamp = now - 4.0 if rival == "NikeSK" else now - 3.0
    rival_prices = {rival_role: rival_price, base_role: 1.50}
    mapped = {}
    batches = {}
    if base == "TipsportSK":
        mapped[base], batches[base] = tips_fx, tips_batches
    else:
        mapped[base] = _nike_raw(home, away, start, competition, line, base_stamp,
                                 {base_role: base_price, rival_role: 1.50})
        batches[base] = [_batch(NIKE_INFO, SOURCES[base], mapped[base], base_stamp)]

    if rival == "NikeSK":
        mapped[rival] = _nike_raw(home, away, start, competition, line, rival_stamp, rival_prices)
        batches[rival] = [_batch(NIKE_INFO, SOURCES[rival], mapped[rival], rival_stamp)]
        rival_mid, rival_fid = NIKE_MID, NIKE_EID
        rival_sid = NIKE_IDS[rival_role]
    else:
        mapped[rival] = _synottip_fixture(home, away, start, competition, line,
                                         rival_stamp, rival_prices)
        batches[rival] = [_batch(SYNOTTIP_INFO, SOURCES[rival], mapped[rival], rival_stamp)]
        rival_mid, rival_fid = str(SYNOTTIP_MID), str(SYNOTTIP_EID)
        rival_sid = str(SYNOTTIP_IDS[rival_role])
    rival_expected = {"bookmaker": rival, "source": SOURCES[rival], "fixture": rival_fid,
                      "market_id": rival_mid, "selection_id": rival_sid,
                      "outcome": rival_role, "price": rival_price, "stamp": rival_stamp}
    return now, mapped, batches, [base_expected, rival_expected], tips_detail


def _same_leg(leg: dict, expected: dict, *, proof: bool = False) -> bool:
    fixture_key = "fixture_id" if proof else "fixture"
    return (leg.get("bookmaker") == expected["bookmaker"]
            and leg.get("source") == expected["source"]
            and str(leg.get(fixture_key)) == str(expected["fixture"])
            and str(leg.get("market_id")) == str(expected["market_id"])
            and str(leg.get("selection_id")) == str(expected["selection_id"])
            and leg.get("outcome") == expected["outcome"]
            and float(leg.get("price")) == float(expected["price"]))


def _find_row(rows, expected):
    for row in rows:
        legs = row.get("legs") or []
        if (row.get("state") == "active" and not row.get("live") and len(legs) == 2
                and all(any(_same_leg(leg, want) for leg in legs) for want in expected)):
            return row
    return None


class _GatewayHTTP:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        del headers, timeout
        self.calls.append((url, dict(params or {})))
        for base, store in self.routes.items():
            if url.startswith(base + "/"):
                code, body = wire.respond(store, url[len(base):],
                                          {k: str(v) for k, v in (params or {}).items()})
                response = requests.Response()
                response.status_code, response._content, response.url = (
                    code, json.dumps(body).encode(), url)
                return response
        raise requests.ConnectionError(url)


class _RecordingEngine(_StubEngine):
    def __init__(self):
        super().__init__(mode="dry_run")
        self.opportunities = []

    def get_status(self, *, now_ts=None):
        status = super().get_status(now_ts=now_ts)
        status.update(dry_run=True, live_enabled=False, master_env_live_allowed=False)
        return status

    def execute_opportunity(self, opp, *, now_ts=None, record_active_hours_skip=True,
                            expected_mode=None, dispatch_claim=None, dispatch_stopped=None):
        self.opportunities.append(opp)
        return super().execute_opportunity(
            opp, now_ts=now_ts, record_active_hours_skip=record_active_hours_skip,
            expected_mode=expected_mode, dispatch_claim=dispatch_claim, dispatch_stopped=dispatch_stopped)


class NativePilotTests(unittest.TestCase):
    def _native_selection(self, fx, expected):
        market = next(m for m in fx.markets if str(m.id) == str(expected["market_id"]))
        selection = next(s for s in market.selections
                         if str(s.id) == str(expected["selection_id"]))
        self.assertEqual(selection.status, OPEN)
        self.assertEqual(selection.role, expected["outcome"])
        self.assertEqual(float(selection.price), float(expected["price"]))
        if expected["bookmaker"] == "TipsportSK":
            self.assertEqual(contract.selection_stamp(selection), expected["stamp"])
            self.assertNotIn("confirmed_at", selection.extra)
            self.assertEqual((selection.extra.get("cdp") or {}).get("confirmed_at"),
                             expected["stamp"])
        else:
            self.assertEqual(selection.extra.get("confirmed_at"), expected["stamp"])
        return market, selection

    def _exercise(self, pair: tuple[str, str], *, stale: bool = False, conflict: bool = False) -> dict | None:
        now, mapped, batches, expected, _details = _scenario(pair, stale=stale)
        for want in expected:
            self._native_selection(mapped[want["bookmaker"]], want)
        if stale:
            market, _ = self._native_selection(mapped["TipsportSK"], expected[0])
            self.assertEqual(market.confirmed_at, expected[0]["stamp"])
            sibling = next(s for s in market.selections if s.role != expected[0]["outcome"])
            sibling_stamp = contract.selection_stamp(sibling)
            self.assertEqual(sibling_stamp, now - 2.5)
            self.assertNotIn("confirmed_at", sibling.extra)
            self.assertGreater(sibling_stamp, expected[0]["stamp"])

        with tempfile.TemporaryDirectory() as td, ExitStack() as stack:
            root = Path(td)
            stores = {}
            for book, book_batches in batches.items():
                store = OddsStore(clock=lambda: now, identity_index=True)
                for batch in book_batches:
                    store.apply(batch)
                stores[book] = store
            endpoints = [Endpoint(f"https://gateway.test/{KEYS[book]}", KEYS[book])
                         for book in pair]
            http = _GatewayHTTP({ep.url: stores[book] for ep, book in zip(endpoints, pair)})
            infos = registry.infos()
            enabled = {book: infos[KEYS[book]] for book in pair}
            hub = Hub(endpoints, enabled, clock=lambda: now, http=http,
                      history_dir=str(root / "hub"), min_free_mb=0)
            stack.callback(hub.close)
            for ep in endpoints:
                hub.poll(ep)
            self.assertTrue(any("/odds/v1/sources" in url for url, _ in http.calls))
            self.assertTrue(any("/odds/v1/changes" in url for url, _ in http.calls))
            for want in expected:
                current = hub.current_fixture(want["bookmaker"], want["source"],
                                              want["fixture"], now,
                                              market_id=want["market_id"])
                self.assertIsNotNone(current)
                self._native_selection(current[0], want)

            registry_path = str(root / "registry.sqlite3")
            match_store = MatchStore(registry_path)
            try:
                for book, fx in mapped.items():
                    source = SOURCES[book]
                    native_comp = str(fx.competition_id or fx.competition)
                    match_store.record_verified_binding(
                        "competition", book, source, fx.sport, native_comp, "r39-ucl",
                        provenance="R39 offline native input", author="test")
                    for name in (fx.home, fx.away):
                        native = exact_name(name)
                        match_store.record_verified_binding(
                            "participant", book, source, fx.sport, native, native,
                            provenance="R39 offline native input", author="test")
            finally:
                match_store.close()
            stack.enter_context(patch.object(config, "MATCH_STORE_FILE", registry_path))
            stack.enter_context(patch.dict(os.environ, {
                "SUREBET_OWNER_STAKE_FILE": str(root / "stake.json"),
                "PHASE_B_LIVE_EXECUTION": "0",
            }))
            revalidator = ArbRevalidator(hub, clock=lambda: now, auto_enabled=False)
            stack.callback(revalidator.close, wait=True)
            arb = ArbSearch(hub, clock=lambda: now, revalidator=revalidator,
                            registry_path=registry_path)
            if not conflict:
                # Replay native quotes independently when postponement evidence is absent.
                stack.enter_context(patch.object(settlement_tiers, "postponement_status", return_value="unverified"))
            ok, why = stack.enter_context(_manual_arb_run(arb, min_profit=0.0, stake=60.0))
            self.assertTrue(ok, why)
            self.assertIs(arb._thread, threading.current_thread())
            arb.run_once()
            if conflict:
                current = _find_row(arb.lanes["A"].opps.values(), expected)
                self.assertEqual(current["settlement_tiers"]["postponement"], "different")
                verified = pair == ("NikeSK", "TipsportSK")
                self.assertEqual(current["settlement"], "verified" if verified else "unverified")
                self.assertIs(current["settlement_verified"], verified)
            if stale:
                # The ordinary scanner can already reject a 40s quote. Revalidate the genuine
                # earlier detection against this later Hub view as well, not a fabricated row.
                self.assertIsNone(_find_row(arb.lanes["A"].opps.values(), expected))
                from ..ingestion import refresh
                def denied(book, src, req):
                    fx = hub.current_fixture(book, src, req.fixture_id, now, market_id=req.market_ids[0])[0]
                    markets, mm, ms = refresh.extract_market_confirmations(
                        fx, market_ids=req.market_ids, selection_ids=req.selection_ids)
                    return refresh.RefreshResult(req.request_id, req.candidate_id, book, req.fixture_id,
                        refresh.STATUS_REFRESHED, markets=markets, matched_requested_markets=mm,
                        matched_requested_selections=ms)
                postponement = settlement_tiers.postponement_status
                prior = self._exercise(pair)
                self.assertIs(arb._thread, threading.current_thread())
                self.assertIs(settlement_tiers.postponement_status, postponement)
                with patch.object(hub, "refresh_market", side_effect=denied):
                    proof = revalidator.revalidate_sync(prior, now=now, force=True)
                self.assertEqual(proof["status"], "invalidated")
                self.assertTrue(any(l["bookmaker"] == "TipsportSK" and l["status"] == "stale_after_refresh"
                                    and not l.get("pilot_confirmed_at") for l in proof["legs"]))
                return
            row = _find_row(arb.lanes["A"].opps.values(), expected)
            self.assertIsNotNone(row, [r.get("legs") for r in arb.lanes["A"].opps.values()])
            proof = revalidator.revalidate_sync(row, now=now)
            self.assertIn(proof.get("status"), ("confirmed", "estimated"), proof)
            self.assertIs(proof.get("quotes_fresh"), True, proof)
            proof_legs = proof.get("legs") or []
            for want in expected:
                leg = next((leg for leg in proof_legs
                            if _same_leg(leg, want, proof=True)), None)
                self.assertIsNotNone(leg, proof)
                self.assertEqual(leg.get("pilot_confirmed_at"), want["stamp"])

            ordinary = _find_row(arb.lanes["A"].view(True, history_ctx={}), expected)
            self.assertIsNotNone(ordinary)
            self.assertIsNot(ordinary["revalidation"].get("pilot"), True)
            self.assertTrue(all(leg.get("selection_stamped") is not True
                                for leg in ordinary["legs"]))
            self.assertIsNot(proof.get("pilot"), True)

            engine = _RecordingEngine()
            dispatcher = PilotArbDispatcher(
                engine, clock=lambda: now, require_match_urls=True,
                attempt_cooldown_sec=0.0, dry_run_opp_dedup_sec=0.0,
                dry_run_match_spacing_sec=0.0)
            stack.callback(dispatcher.stop)
            arb.pilot_dispatcher = dispatcher
            with patch.object(dispatcher, "notify_opportunities",
                              wraps=dispatcher.notify_opportunities) as sent:
                arb._notify_pilot_dispatcher()
            views = sent.call_args.args[0]
            claim = sent.call_args.kwargs["is_current"]
            view = _find_row(views, expected)

            self.assertIsNotNone(view, views)
            self.assertIs(view["revalidation"].get("pilot"), True)
            for want in expected:
                leg = next(leg for leg in view["legs"] if _same_leg(leg, want))
                self.assertIs(leg.get("selection_stamped"), True)
                self.assertEqual(leg.get("confirmed_at"), want["stamp"])
                self.assertEqual(leg.get("quote_updated_at"), want["stamp"])
            result = dispatcher.process_batch([view], now_ts=now, is_current=claim)
            self.assertIsNotNone(result)
            self.assertTrue(result.allowed, result)
            self.assertEqual(len(engine.opportunities), 1)
            opportunity = engine.opportunities[0]
            self.assertFalse(opportunity.is_live)
            for want in expected:
                leg = next(leg for leg in opportunity.legs
                           if leg.bookmaker == want["bookmaker"])
                self.assertEqual(str(leg.fixture), str(want["fixture"]))
                self.assertEqual(str(leg.market_id), str(want["market_id"]))
                self.assertEqual(str(leg.selection_id), str(want["selection_id"]))
                self.assertEqual(leg.outcome, want["outcome"])
                self.assertEqual(float(leg.price), float(want["price"]))
                self.assertEqual(leg.confirmed_at, want["stamp"])
                self.assertTrue(leg.match_url.startswith("https://"))

            live_engine = _RecordingEngine()
            live_dispatch = PilotArbDispatcher(
                live_engine, clock=lambda: now, require_match_urls=True,
                attempt_cooldown_sec=0.0, dry_run_opp_dedup_sec=0.0,
                dry_run_match_spacing_sec=0.0)
            stack.callback(live_dispatch.stop)
            live_dispatch.process_batch([dict(view, key=view["key"] + ":live", live=True)],
                                        now_ts=now, is_current=lambda _: True)
            self.assertEqual(live_engine.opportunities, [])
            return dict(row)

    def test_postponement_differences_preserve_completed_verdict_and_dry_dispatch(self):
        for pair in (("NikeSK", "Synottip"), ("NikeSK", "TipsportSK"), ("Synottip", "TipsportSK")):
            with self.subTest(pair=pair):
                self._exercise(pair, conflict=True)

    def test_nike_synottip_native_wire_revalidation_and_dry_dispatch(self):
        self._exercise(("NikeSK", "Synottip"))

    def test_nike_tipsport_cdp_native_wire_revalidation_and_dry_dispatch(self):
        self._exercise(("NikeSK", "TipsportSK"))

    def test_synottip_tipsport_cdp_native_wire_revalidation_and_dry_dispatch(self):
        self._exercise(("Synottip", "TipsportSK"))

    def test_stale_unpaired_sibling_never_gets_a_pilot_attempt(self):
        self._exercise(("NikeSK", "TipsportSK"), stale=True)

    def test_live_native_mapping_does_not_acquire_prematch_selection_stamp(self):
        now = OFFLINE_NOW
        event, path = _synottip_raw("Bodö Glimt", "LASK Linz", OFFLINE_START,
                                    "Liga majstrov", 2.5,
                                    {"under": 2.06, "over": 1.68}, live=True)
        fx = synottip_live_map("Futbal", path, event, confirmed_at=now, max_age=30.0,
                               complete=True)
        self.assertTrue(fx.live)
        self.assertTrue(fx.markets)
        self.assertTrue(all("confirmed_at" not in selection.extra
                            for market in fx.markets for selection in market.selections))


if __name__ == "__main__":
    unittest.main()
