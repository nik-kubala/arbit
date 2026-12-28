"""Syntetické prehratie jedného trhu z PREMATCH. Bez HTTP, hodiny a stav sú lokálne."""
import json
import tempfile
import unittest
from dataclasses import replace

from ... import arbitrage, identity, matcher, publication
from ...cdp_gateway.gateway import DISABLED, ENABLED, Gateway
from ...ingestion import bridge
from ...ingestion.contract import market_confirmed_at, selection_stamp
from ...ingestion.freshness import PrematchFreshnessPolicy
from ...ingestion.refresh import extract_market_confirmations
from ...ingestion.store import OddsStore
from ...match_store import EvidenceRecord, EvidenceSnapshot
from .cdp_source import SITE, SOURCE
from .tests import _declare, _item, _pb, event_types, list_page, page_item
from .tests_wave2b_source import EXT, T0, _ext_rv

BOOK, FID, MID, SID = "Synottip", "3925289", "478806894", "1050469380"


def _binding(gw):
    plan = gw.plan(site_filter=SITE)
    return {"generation": plan["generation"][SITE], "capture_epoch": plan["capture_epoch"][SITE]}


def _capture(at, *, detail=False, live=False, **fields):
    event = _declare(event_types({"19"}), 1) + (_pb(14, 1) if live else b"")
    if detail:
        item = _item(EXT, json.dumps({"EventID": int(FID)}), _ext_rv([event]), at=at)
    else:
        item = page_item(list_page([], 1, bodies=[event]), skip=0, top=100, games=[19],
                         pass_=round(at * 1000), at=at)
    return {k: item[k] for k in ("url", "body", "data", "captured_at")} | fields


def _verdict(gw, now):
    """Suchá kontrola Scannerom: skutočná snímka Gateway + syntetický súper a register v RAM."""
    snapshot = gw.store.changes(BOOK, SOURCE, now=now)
    reader = OddsStore(clock=lambda: now, identity_index=True)
    assert reader.apply(snapshot).status == "applied"
    fx, = snapshot.fixtures
    market, = fx.markets
    prices = {"home": 1.3, "draw": 6.1, "away": 6.1}
    selections = tuple(replace(s, id=s.role, price=prices[s.role], extra={"confirmed_at": now})
                       for s in market.selections)
    other = replace(market, id="rival", selections=selections, confirmed_at=now, observed_at=now)
    peer = replace(fx, id="peer", refs={}, markets=(other,), confirmed_at=now, observed_at=now)
    assert reader.apply(replace(snapshot, bookmaker="Rival", fixtures=(peer,))).status == "applied"
    books = (BOOK, "Rival")
    bindings = (("competition", "10"), ("participant", identity.exact_name(fx.home)),
                ("participant", identity.exact_name(fx.away)))
    records = tuple(EvidenceRecord(kind, book, SOURCE, "soccer", key, key, 1., "synthetic",
                                   "test", T0, None, None, True)
                    for book in books for kind, key in bindings)
    evidence = EvidenceSnapshot(now, True, records, frozenset())
    inputs = [bridge.export(reader, book, False, now)[0] for book in books]
    groups = matcher.resolve_verified(inputs, evidence=evidence).confirmed
    bet, = arbitrage.find_surebets(groups, now=now)
    leg, = (leg for leg in bet.legs if leg.bookmaker == BOOK)
    assert leg.quote.ref == FID and leg.quote.trace == f"prematch|{MID}|{SID}"
    assert 1 < bet.profit_pct < 10
    return publication.validate(bet, evidence, now, current=reader.authoritative_fixture,
                                policy=PrematchFreshnessPolicy()) or "eligible"


class Replay(unittest.TestCase):
    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.directory = state.name
        self.now = T0 - 1
        self.cold()
        self.now = T0

    def cold(self):
        self.gw = Gateway([SITE], self.directory, clock=lambda: self.now, lock_dir="")
        plan = self.gw.plan(site_filter=SITE)
        self.assertIn(SITE, plan["sites"])
        self.gen = plan["generation"][SITE]

    def reenable(self):
        self.now += 1
        self.assertTrue(self.gw.states.set(SITE, DISABLED, None, "test"))
        self.gw.pump(SITE)
        self.now += 1
        self.assertTrue(self.gw.states.set(SITE, ENABLED, None, "test"))
        self.now += 3
        self.cold()
        self.assertEqual(self.gen, 1)

    def deliver(self, item):
        result = self.gw.ingest([item], "prematch")
        self.gw.pump(SITE)
        self.assertIsNone(self.gw.sites[SITE].error)
        return result

    def events(self):
        return bridge.export(self.gw.store, BOOK, False, self.now)[0]

    def check_quote(self, at):
        event, = self.events()
        quote, = event.markets["h2h"]["home"]
        self.assertEqual((quote.bookmaker, quote.ref, quote.trace, quote.price, quote.updated),
                         (BOOK, FID, f"prematch|{MID}|{SID}", 1.53, at))
        fx, _, _ = self.gw.store.authoritative_fixture(BOOK, SOURCE, FID, self.now, market_id=MID)
        market, = fx.markets
        self.assertEqual(market_confirmed_at(fx, market, strict=True), (at, "market"))
        self.assertEqual(selection_stamp(next(s for s in market.selections if s.id == SID)), at)
        return fx

    def check_blocked(self, item):
        receipt = self.deliver(item)
        count = len(self.events())
        if count and "captured_at" in item:
            self.check_quote(item["captured_at"])
        verdict = _verdict(self.gw, self.now) if count else "blocked"
        self.assertEqual((receipt["accepted"], count, verdict), (0, 0, "blocked"))

    def test_old_generation_zero(self):
        old = _capture(self.now, **_binding(self.gw))
        self.reenable()
        self.assertEqual(self.deliver(old)["rejected"], {"stale_generation": 1})
        self.assertFalse(self.events())

    def test_missing_generation_list(self):
        old = _capture(self.now)
        self.reenable()
        self.check_blocked(old)

    def test_null_generation_detail(self):
        old = _capture(self.now, detail=True, generation=None)
        self.reenable()
        self.check_blocked(old)

    def test_missing_generation_even_after_restart_time(self):
        self.reenable()
        self.now += 1
        self.check_blocked(_capture(self.now))

    def test_missing_capture_time_cannot_use_receipt_time(self):
        self.reenable()
        item = _capture(self.now, detail=True, **_binding(self.gw))
        del item["captured_at"]
        self.now += 31
        self.check_blocked(item)

    def test_new_generation_and_exact_identity(self):
        self.reenable()
        self.now += 1
        self.assertEqual(self.deliver(_capture(self.now, detail=True, **_binding(self.gw)))["accepted"], 1)
        fx = self.check_quote(self.now)
        self.assertEqual(_verdict(self.gw, self.now), "eligible")
        _, hit, found = extract_market_confirmations(fx, market_ids=[MID], selection_ids=[SID, "missing"])
        self.assertEqual((hit, found), (True, False))

    def test_legacy_zero_and_31s_stale(self):
        self.assertEqual(self.deliver(_capture(self.now, detail=True, **_binding(self.gw)))["accepted"], 1)
        self.now += 31
        self.gw.pump(SITE)
        self.check_quote(T0)
        self.assertEqual(_verdict(self.gw, self.now), "publish_stale")

    def veto(self):
        self.reenable()
        self.now += 1
        old = _capture(self.now, **_binding(self.gw))
        self.deliver(old)
        self.check_quote(self.now)
        self.now += 1
        self.assertEqual(self.deliver(_capture(self.now, live=True, detail=True, **_binding(self.gw)))["accepted"], 1)
        self.assertFalse(self.events())
        self.now += 4
        return old

    def test_warm_veto_resync_then_new_prematch(self):
        old = self.veto()
        self.gw.sites[SITE].source.resync(SOURCE)
        self.deliver(old)
        self.assertFalse(self.events())
        self.deliver(_capture(self.now - 4, **_binding(self.gw)))  # zhodný čas ako IsLive
        self.assertFalse(self.events())
        self.deliver(_capture(self.now, **_binding(self.gw)))
        self.check_quote(self.now)

    def test_cold_veto_matching_generation(self):
        old = self.veto()
        self.deliver(old)
        self.assertFalse(self.events())
        self.cold()
        self.assertEqual(self.gen, old["generation"])
        self.check_blocked(old)

    def test_new_prematch_after_cold_veto(self):
        self.veto()
        self.cold()
        self.now += 1
        self.deliver(_capture(self.now, **_binding(self.gw)))
        self.check_quote(self.now)

    def test_resync_after_gap_preserves_capture(self):
        self.deliver(_capture(self.now, **_binding(self.gw)))
        self.now += 1
        item = _capture(self.now, **_binding(self.gw))
        self.assertEqual(self.gw.ingest([item], "prematch")["accepted"], 1)
        lost, = self.gw.sites[SITE].source.collect()  # nedoručená delta
        self.assertEqual(lost.kind, "delta")
        self.now += 5
        self.gw.pump(SITE)
        view, = self.gw.store.sources(BOOK)
        self.assertEqual((view.counters["gaps"], view.counters["snapshots"]), (1, 2))
        self.check_quote(T0 + 1)

    def test_expired_markets_with_active_collector(self):
        self.deliver(_capture(self.now, **_binding(self.gw)))
        self.now += self.check_quote(T0).max_age + 1
        marker = {"url": "https://sport.synottip.sk/__surebet_state", "data": {"site": SITE},
                  "generation": self.gen, "captured_at": self.now}
        self.assertEqual(self.deliver(marker)["accepted"], 1)
        view, = self.gw.store.sources(BOOK)
        self.assertFalse(self.events())
        self.assertEqual((view.usable, view.state), (False, "stale"))


def run():
    result = unittest.TextTestRunner().run(unittest.defaultTestLoader.loadTestsFromTestCase(Replay))
    assert result.wasSuccessful()


if __name__ == "__main__":
    run()
