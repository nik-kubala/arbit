"""Offline kontrakt SYNOTtip: platný plán pred požiadavkou aj pri nulovej generácii."""
import json
import tempfile
import unittest
from unittest.mock import patch

from ...cdp_gateway.gateway import DISABLED, ENABLED, Gateway
from ...ingestion import bridge
from ...ingestion.contract import market_confirmed_at
from .cdp_source import SITE, SOURCE
from .tests import _declare, event_types, list_page, page_item
from .tests_replay_generation import BOOK, FID, MID, _binding, _capture
from .tests_wave2b_source import T0, _full_detail_item


class CaptureEpoch(unittest.TestCase):
    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.directory = state.name
        self.now = T0
        self.cold()

    def cold(self):
        self.gw = Gateway([SITE], self.directory, clock=lambda: self.now, lock_dir="")

    def pump(self):
        self.gw.pump(SITE)
        self.assertIsNone(self.gw.sites[SITE].error)
        view, = self.gw.store.sources(BOOK)
        return view

    def deliver(self, *items):
        receipt = self.gw.ingest(list(items), "prematch")
        return receipt, self.pump()

    def reenable(self):
        for state in (DISABLED, ENABLED):
            self.now += 1
            self.assertTrue(self.gw.states.set(SITE, state, None, "test"))
            self.pump()

    def test_source_epoch_survives_resync_but_not_replacement(self):
        store, first = self.gw.store.id, self.pump().epoch
        self.gw.sites[SITE].source.resync(SOURCE)
        self.assertEqual(self.pump().epoch, first)
        self.reenable()
        second = self.pump().epoch
        self.assertEqual(self.gw.store.id, store)
        self.assertNotEqual(second, first)
        self.cold()
        self.assertNotEqual(self.gw.store.id, store)
        self.assertNotEqual(self.pump().epoch, second)
        self.assertEqual(self.gw.states.generation(SITE), 1)

    def test_exact_plan_pair_across_cached_plan_reenable_and_cold(self):
        pairs = []
        for transition in (None, self.reenable, self.cold):
            if transition:
                transition()
            epoch = self.pump().epoch
            for site in (SITE, None, SITE):
                plan = self.gw.plan(site_filter=site)
                pairs.append((plan["generation"][SITE], plan.get("capture_epoch", {}).get(SITE), epoch))
        self.assertEqual([g for g, _, _ in pairs], [0] * 3 + [1] * 6)
        self.assertTrue(all(actual == expected and expected for _, actual, expected in pairs),
                        "plán neuvádza epochu zdroja, ktorý prijme odpoveď")

    def test_legacy_zero_fresh_first_detail_at_start(self):
        # Rovnaký kontrakt ako prvý ingest v test_concurrent_selection_requests_exact_publication_proof.
        receipt, view = self.deliver(_binding(self.gw) | _full_detail_item(T0))
        self.assertEqual((receipt["accepted"], view.usable, [f.id for f in view.fixtures]), (1, True, [FID]))

    def test_legacy_zero_delayed_first_detail_same_tick_after_live(self):
        # Stratený ACK. Pôvodný neoznačený tvar aj presnú označenú kópiu po reštarte zamietni.
        binding = _binding(self.gw)
        queued = json.dumps(_full_detail_item(T0))
        tagged = binding | json.loads(queued)
        self.assertEqual(self.deliver(tagged)[0]["accepted"], 1)
        receipt, view = self.deliver(_capture(T0, detail=True, live=True, **binding))
        self.assertEqual((receipt["accepted"], len(view.fixtures)), (1, 0))
        self.assertFalse(self.deliver(tagged)[1].fixtures)
        self.cold()
        self.assertEqual(self.gw.started_at, T0)
        self.assertTrue(queued == json.dumps(_full_detail_item(self.now)))
        receipt, view = self.deliver(json.loads(queued))
        self.assertEqual((receipt["accepted"], len(view.fixtures)), (0, 0))
        receipt, view = self.deliver(tagged)
        self.assertEqual((receipt["accepted"], len(view.fixtures)), (0, 0))

    def test_inflight_detail_without_epoch_after_restart(self):
        # Predošlý plán, odpoveď až sekundu po štarte. Toto isté dostane brána od nového
        # neoznačeného producenta v pôvodnom test_new_generation_and_exact_identity.
        self.reenable()
        gen = self.gw.plan(site_filter=SITE)["generation"][SITE]
        self.now += 3  # rovnaký okamih reštartu ako v Replay.reenable()
        self.cold()
        current = self.gw.plan(site_filter=SITE)["generation"][SITE]
        self.now += 1
        old = _capture(self.now, detail=True, generation=gen)
        self.assertTrue(old == _capture(self.now, detail=True, generation=current))
        receipt, view = self.deliver(old)
        self.assertEqual((receipt["accepted"], len(view.fixtures)), (0, 0))

    def test_new_post_restart_detail_survives_mixed_retry_batch(self):
        self.reenable()
        before = _binding(self.gw)
        first = before["capture_epoch"]
        stale = _capture(self.now, **before)
        self.cold()
        after = _binding(self.gw)
        second = after["capture_epoch"]
        self.assertNotEqual(first, second)
        fresh = _capture(self.now, detail=True, **after)
        self.now += 2
        receipt, view = self.deliver(stale, fresh, dict(fresh, capture_epoch=None),
                                     dict(fresh, capture_epoch=True))
        self.assertEqual((receipt["accepted"], receipt.get("rejected_indices")), (1, [0, 2, 3]))
        fx, = view.fixtures
        market, = fx.markets
        self.assertEqual((fx.id, market.id, market_confirmed_at(fx, market, strict=True)),
                         (FID, MID, (T0 + 2, "market")))

    def check_time(self, detail):
        item = _capture(T0, detail=detail, **_binding(self.gw))
        invalid = (None, False, True, -1, 0, "1", float("inf"), float("nan"), T0 + .001, T0 + 6)
        bad = [dict(item, captured_at=value) for value in invalid]
        bad.append({k: v for k, v in item.items() if k != "captured_at"})
        receipt, _ = self.deliver(*bad, item)
        self.assertEqual(receipt.get("rejected_indices"), list(range(len(bad))))
        self.assertEqual(receipt["accepted"], 1)

    def test_invalid_missing_or_future_list_time(self):
        self.check_time(detail=False)

    def test_invalid_missing_or_future_detail_time(self):
        self.check_time(detail=True)

    def test_market_expiry_at_boundary_then_new_confirmation(self):
        first = _capture(self.now, **_binding(self.gw))
        receipt, view = self.deliver(first)
        self.assertEqual((receipt["accepted"], view.usable), (1, True))
        fx, = view.fixtures
        market, = fx.markets
        self.now += market.max_age if market.max_age is not None else fx.max_age
        receipt, expired = self.deliver({"url": "https://sport.synottip.sk/__surebet_state",
                                         "data": {"site": SITE}, "captured_at": self.now})
        self.assertEqual(receipt["accepted"], 1)
        self.now += 1
        _, renewed = self.deliver(_capture(self.now, detail=True, **_binding(self.gw)))
        event, = bridge.export(self.gw.store, BOOK, False, self.now)[0]
        self.assertEqual(event.markets["h2h"]["home"][0].updated, self.now)
        self.assertEqual((expired.usable, expired.state, renewed.usable), (False, "stale", True))

    def test_no_legacy_or_ambiguous_generation_even_at_zero(self):
        bound = _capture(self.now, **_binding(self.gw))
        invalid = [_capture(self.now), _capture(self.now, generation=0),
                   _capture(self.now, capture_epoch=bound["capture_epoch"])]
        invalid.extend(dict(bound, generation=g) for g in (False, None, "0", -1, 0.0, 0.1))
        receipt, view = self.deliver(*invalid)
        self.assertEqual(receipt["accepted"], 0)
        self.assertFalse(view.fixtures)
        self.assertIsNone(self.gw.sites[SITE].contact_at)

    def test_milliseconds_and_pre_source_clock(self):
        self.reenable()
        item = _capture(self.now, **_binding(self.gw))
        self.now += 3
        receipt, view = self.deliver(dict(item, captured_at=T0), dict(item, captured_at=round((T0 + 2) * 1000)))
        self.assertEqual(receipt.get("rejected_indices"), [0])
        self.assertEqual(view.fixtures[0].markets[0].confirmed_at, T0 + 2)

    def test_rotation_during_parse_rejects_receipt_and_drops_old_source(self):
        item = _capture(self.now, **_binding(self.gw))
        site = self.gw.sites[SITE]
        old_source = site.source
        parse = old_source.accept

        def delayed(raw):
            result = parse(raw)
            for state in (DISABLED, ENABLED):
                self.assertTrue(self.gw.states.set(SITE, state, None, "test"))
            return result

        with patch.object(old_source, "accept", delayed):
            reply = self.gw.ingest([item], "prematch")
        self.assertEqual(reply["accepted"], 0)
        self.assertIsNot(site.source, old_source)
        self.assertIsNone(site.last_accepted_capture_at)
        self.assertFalse(self.pump().fixtures)
        fresh = _capture(self.now, **_binding(self.gw))
        self.assertEqual(self.deliver(fresh)[0]["accepted"], 1)

    def test_rotation_during_plan_does_not_mix_old_fragment_and_new_head(self):
        source = self.gw.sites[SITE].source
        build = source.plan

        def rotate(*args):
            result = build(*args)
            for state in (DISABLED, ENABLED):
                self.assertTrue(self.gw.states.set(SITE, state, None, "test"))
            return result

        with patch.object(source, "plan", rotate):
            mixed = self.gw.plan(site_filter=SITE)
        self.assertNotIn(SITE, mixed.get("capture_epoch", {}))
        self.assertEqual(_binding(self.gw), {"generation": 1, "capture_epoch": self.pump().epoch})

    def test_failed_replacement_never_reissues_old_epoch_or_exports_old_markets(self):
        old = _capture(self.now, **_binding(self.gw))
        self.assertTrue(self.deliver(old)[1].usable)
        self.assertTrue(self.gw.states.set(SITE, DISABLED, None, "test"))
        self.gw.pump(SITE)
        self.assertTrue(self.gw.states.set(SITE, ENABLED, None, "test"))
        with patch.object(self.gw, "_new_source", side_effect=RuntimeError("synthetic")), \
                self.assertLogs("surebet.cdp_gateway", "ERROR"):
            self.gw.pump(SITE)
        plan = self.gw.plan(site_filter=SITE)
        self.gw.pump(SITE)
        mixed = dict(old, generation=plan["generation"][SITE])
        receipt = self.gw.ingest([old, mixed], "prematch")
        self.assertEqual((SITE in plan.get("capture_epoch", {}), receipt["accepted"],
                          len(bridge.export(self.gw.store, BOOK, False, self.now)[0])), (False, 0, 0))
        self.assertNotIn(SITE, plan.get("wanted", {}))
        for state in (DISABLED, ENABLED):
            self.assertTrue(self.gw.states.set(SITE, state, None, "test"))
        fresh = _capture(self.now, **_binding(self.gw))
        self.assertNotEqual(fresh["capture_epoch"], old["capture_epoch"])
        self.assertTrue(self.deliver(fresh)[1].usable)

    def test_expired_item_cannot_refresh_health_with_catalogue_or_lifecycle(self):
        item = _capture(self.now, **_binding(self.gw))
        self.now += 361
        _, view = self.deliver(item)
        self.assertEqual((view.usable, view.state), (False, "stale"))
        marker = {"url": "https://sport.synottip.sk/__surebet_state", "generation": 0,
                  "data": {"site": SITE, "nike_lifecycle": "paused"}}
        receipt, view = self.deliver(marker, _capture(self.now, **_binding(self.gw)))
        self.assertEqual((receipt["accepted"], view.usable), (2, True))

    def test_header_without_prices_does_not_extend_market_health(self):
        self.assertTrue(self.deliver(_capture(self.now, **_binding(self.gw)))[1].usable)
        self.now += 360
        binding = _binding(self.gw)
        header = _declare(event_types(set()), 0)
        item = page_item(list_page([], 1, bodies=[header]), skip=0, top=100, games=[19],
                         pass_=round(self.now * 1000), at=self.now)
        receipt, view = self.deliver(binding | item)
        self.assertEqual((receipt["accepted"], view.usable, view.state), (1, False, "stale"))
        fx, = view.fixtures
        market, = fx.markets
        self.assertEqual((fx.confirmed_at, market.confirmed_at), (self.now, T0))

    def test_inflight_bound_detail_after_cold_then_identical_fresh_payload(self):
        self.reenable()
        old = _binding(self.gw)
        self.cold()
        fresh = _binding(self.gw)
        self.now += 1
        self.assertEqual(old["generation"], fresh["generation"])
        payload = _capture(self.now, detail=True)
        receipt, view = self.deliver(old | payload)
        self.assertEqual((receipt["rejected"], len(view.fixtures)), ({"stale_epoch": 1}, 0))
        receipt, view = self.deliver(fresh | payload)
        self.assertEqual((receipt["accepted"], view.usable), (1, True))

    def test_untagged_denial_marker_still_stops_data(self):
        bound = _capture(self.now, **_binding(self.gw))
        stop = {"url": "https://sport.synottip.sk/__surebet_blocked", "data": {"status": 403}}
        with self.assertLogs("surebet.cdp_gateway", "WARNING"):
            receipt, view = self.deliver(stop, bound)
        self.assertEqual((receipt["accepted"], receipt["rejected"]), (1, {"site_disabled": 1}))
        self.assertFalse(view.usable)
        plan = self.gw.plan(site_filter=SITE)
        self.assertIn(SITE, plan["disabled"])
        self.assertNotIn(SITE, plan.get("capture_epoch", {}))


def run():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(CaptureEpoch)
    result = unittest.TextTestRunner().run(suite)
    assert result.wasSuccessful()


if __name__ == "__main__":
    run()
