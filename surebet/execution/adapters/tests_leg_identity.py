"""Offline only: same price and payout must never authorize a different leg."""
import json
import unittest
from dataclasses import replace
from decimal import Decimal
from unittest.mock import patch

from .base import AdapterPrepareStatus, AdapterSubmitStatus
from .fortuna import FortunaSKAdapter
from .tests_adapters import FakeElement, _build_fortuna_match_driver


SID = 'ufo:opt:m1-k1-1'
MID = 'ufo:mkt:m1-k1'
ROW = '[data-test="betslip-leg"]'
FIELD = 'input[data-test="betslip-payin-input"]'


class LegIdentityTest(unittest.TestCase):
    def _submit_receipt(self, request, payload):
        """Only the external RPC response is simulated; the bridge binds the observed receipt."""
        from unittest.mock import Mock
        from ..adapter import LegRole
        from ..pilot_exec_bridge import UnixSocketBookmakerAdapter
        from ..policy import LegQuote
        from ..tests_live_settlement import lab_plan, reviewed
        from .submit_trace import PressDeadline
        from .provider_receipts import ProviderReceipt, proof_wire, provider_proof

        other = LegQuote("FortunaSK", "2.20", "over", fixture="f", market_id="m", selection_id="s")
        ordered = (request, other) if request.leg_role == LegRole.LEG1 else (other, request)
        plan = lab_plan(ordered, stakes=(500, 500))
        client = Mock()
        accepted = payload.get("status") == "ACCEPTED"
        row = ProviderReceipt(bookmaker="NikeSK", leg=2, fixture="42", market_id="555", selection_id="777",
            outcome="under", intent_id="intent", proof_ref="synthetic", provider_at=1001., observed_at=1001.,
            status="accepted" if accepted else "rejected", ticket_id="NK-1" if accepted else None,
            accepted_cents=500 if accepted else None, accepted_odds="1.95" if accepted else None,
            accepted_at=1001. if accepted else None, storno_activated=None, ticket_storno_deadline_at=None)
        payload.update(provider_proof=proof_wire(provider_proof(row)),
                       metadata={"timeline": [{"kind": "submit_press", "at": 1000.5}, {"kind": "click_delivered"}]})
        payload.setdefault("dry_run", False)
        payload.setdefault("anomaly_code", "NONE")
        def response(*args, proof, **kwargs):
            self.assertTrue(proof(object()))
            return {"ok": True, "result": payload}
        client.call.side_effect = response
        bridge = UnixSocketBookmakerAdapter("NikeSK", client, clock=lambda: 1002.)
        bridge.pilot_plan = plan
        bridge.browser_proof = lambda _: True
        bridge.press_deadline = (PressDeadline(2, 1012., 1010., 1010., 1000.) if request.leg_role == LegRole.LEG2
                                 else PressDeadline(1, None, None, 1010., 1000.))
        with reviewed(plan):
            observed = bridge.submit_leg(request, dry_run=False)
        self.assertEqual(client.call.call_count, 1)
        return observed

    def test_receipt_must_match_the_reserved_leg_even_for_the_same_price(self):
        from .provider_receipts import ReceiptError, bind_provider_receipt
        from .tests_provider_receipts import _case

        for leg in (1, 2):
            for rejected in (False, True):
                row, context = _case(leg, rejected)
                other, swapped = _case(3 - leg, rejected)
                if leg == 2 and not rejected:
                    # Nike may now be first, but a first-leg acceptance needs
                    # protection. Isolate that failure before testing the role.
                    with self.assertRaises(ReceiptError) as error:
                        bind_provider_receipt([dict(row, leg=1)], **context)
                    self.assertEqual(error.exception.reason_code, "receipt_terms_invalid")
                    terms = dict(storno_activated=True, ticket_storno_deadline_at=1050)
                    row.update(terms)
                    context["result"] = replace(context["result"], **terms)
                self.assertEqual(bind_provider_receipt([row], **context).leg, leg)
                for wrong, expected in ((dict(row, leg=3 - leg), context), (other, context),
                                        (row, context | dict(request=swapped["request"]))):
                    with self.subTest(leg=leg, rejected=rejected), self.assertRaises(ReceiptError) as error:
                        bind_provider_receipt([wrong], **expected)
                    self.assertEqual(error.exception.reason_code, "receipt_unbound")

    def test_provider_binding_cannot_be_enabled_by_page_data(self):
        from .tests_r36_submit import leg

        for book in ("FortunaSK", "NikeSK"):
            with self.subTest(book=book):
                driver, state, adapter, prep = leg(book)
                driver.elements["body"][0].attrs["data-receipt-binding-verified"] = "true"
                self.assertIs(adapter.receipt_binding_verified, False)
                self.assertFalse(adapter._safe_odds_policies)
                self.assertEqual(adapter.submit_leg(prep, dry_run=False).reason, "receipt_binding_unverified")
                self.assertEqual(state["submit_btn"].click_count, 0)

    def test_refusal_cannot_be_hidden_by_an_accepted_status_on_the_same_receipt(self):
        from .tests_r36_submit import leg
        for conflict in ("attribute", "child", "text"):
            with self.subTest(conflict=conflict):
                driver, state, adapter, prep = leg("NikeSK")
                adapter.receipt_binding_verified = True
                row = FakeElement(text="rejected" if conflict == "text" else "", attrs={
                    "data-ticket-status": "accepted", "data-ticket-id": "NK-1", "data-stake-cents": "500",
                    "data-odds": "1.95", "data-event-id": "42", "data-market-id": "555",
                    "data-selection-id": "777", "data-outcome": "away"})
                if conflict == "attribute":
                    row.attrs["data-status"] = "rejected"
                if conflict == "child":
                    row.children["[data-ticket-status]"] = [FakeElement(attrs={"data-ticket-status": "rejected"})]
                state["submit_btn"].on_click = lambda _: driver.elements.update({'[data-atid="ticket-receipt"]': [row]})
                result = adapter.submit_leg(prep, dry_run=False)
                self.assertEqual(result.status, AdapterSubmitStatus.UNCERTAIN)
                self.assertEqual(result.ticket_id, "NK-1")

    def test_core_conversion_cannot_turn_a_banner_or_foreign_receipt_into_a_safe_refusal(self):
        from .base import SubmitLegResult
        from ..adapter import SubmitStatus

        for observed in ({}, dict(fixture="42", market_id="555", selection_id="foreign", outcome="away")):
            result = SubmitLegResult(AdapterSubmitStatus.REJECTED, "NikeSK", False, 1001., **observed)
            self.assertEqual(result.to_core_result().status, SubmitStatus.UNCERTAIN)

    def test_refusal_keeps_receipt_identity_through_broker_and_bridge(self):
        from .tests_r36_submit import leg
        from ..tests_pilot_warm_parallel import EXEC_BROKER
        from ..pilot_contracts import PilotSubmitRequest, PilotSubmitStatus
        from ..adapter import LegRole

        for role in (LegRole.LEG1, LegRole.LEG2):
            request = PilotSubmitRequest("a", "e", "intent", "cmd", role, "NikeSK",
                500, Decimal("1.95"), 1000., fixture="42", market_id="555", selection_id="777", outcome="under")
            for kind in ("foreign", "missing", "conflict", "ticket", "stake", "bad_stake", "odds",
                         "missing_intent", "other_intent", "mixed", "bound"):
                with self.subTest(role=role, kind=kind):
                    driver, state, adapter, prep = leg("NikeSK")
                    adapter.receipt_binding_verified = True
                    attrs = {"data-ticket-status": "rejected", "data-event-id": "42", "data-market-id": "555",
                             "data-selection-id": "888" if kind == "foreign" else "777", "data-outcome": "under",
                             "data-intent-id": "old" if kind == "other_intent" else "intent"}
                    if kind == "missing":
                        del attrs["data-market-id"]
                    if kind == "missing_intent":
                        del attrs["data-intent-id"]
                    attrs.update({"stake": {"data-stake-cents": "500"}, "bad_stake": {"data-stake-cents": "?"},
                                  "odds": {"data-odds": "1.95"}, "ticket": {"data-ticket-id": "NK-1"},
                                  "mixed": {"data-status": "accepted"}}.get(kind, {}))
                    row = FakeElement(attrs=attrs)
                    if kind == "conflict":
                        row.children["[data-selection-id]"] = [FakeElement(attrs={"data-selection-id": "999"})]
                    state["submit_btn"].on_click = lambda _: driver.elements.update({'[data-atid="ticket-receipt"]': [row]})
                    result = adapter.submit_leg(prep, dry_run=False, leg=role.value, now_ts=1001.)
                    payload = EXEC_BROKER._serialize_submit_result(result)
                    observed = self._submit_receipt(request, payload)
                    expected = (PilotSubmitStatus.REJECTED if kind == "bound" and role == LegRole.LEG2
                                else PilotSubmitStatus.UNCERTAIN)
                    self.assertEqual(observed.status, expected)
                    if kind in ("foreign", "bound", "missing_intent"):
                        self.assertEqual(observed.selection_id, "888" if kind == "foreign" else "777")
                    self.assertEqual(state["submit_btn"].click_count, 1)

    def test_rpc_refusal_cannot_substitute_missing_or_malformed_observation_time(self):
        from ..adapter import LegRole
        from ..pilot_contracts import PilotSubmitRequest, PilotSubmitStatus
        req = PilotSubmitRequest("a", "e", "intent", "cmd", LegRole.LEG2, "NikeSK",
            500, Decimal("1.95"), 1000., fixture="42", market_id="555", selection_id="777", outcome="under")
        for ts in (None, False, "1001", 0, 999, 1015, float("nan"), float("inf")):
            with self.subTest(ts=ts):
                payload = dict(status="REJECTED", bookmaker="NikeSK", fixture="42", market_id="555",
                               selection_id="777", outcome="under", intent_id="intent", observed_at=ts)
                result = self._submit_receipt(req, payload)
                self.assertEqual(result.status, PilotSubmitStatus.UNCERTAIN)

    def test_wire_cannot_replace_conflicting_typed_refusal_evidence(self):
        from ..adapter import LegRole
        from ..pilot_contracts import PilotSubmitRequest, PilotSubmitResult, PilotSubmitStatus
        ids = dict(fixture="42", market_id="555", selection_id="777", outcome="away")
        req = PilotSubmitRequest("a", "e", "intent", "cmd", LegRole.LEG2, "NikeSK",
                                 500, Decimal("1.95"), 1000., **ids)
        raw = dict(status="REJECTED", bookmaker="NikeSK", intent_id="intent", observed_at=1001., **ids)
        for intent, ts in (("foreign", 1001.), ("intent", 1002.)):
            with self.subTest(intent=intent, ts=ts):
                reply = PilotSubmitResult(PilotSubmitStatus.REJECTED, "NikeSK", ts, intent_id=intent, **ids)
                self.assertEqual(reply.bind(req, LegRole.LEG2, raw=raw).status, PilotSubmitStatus.UNCERTAIN)

    def test_multiple_receipts_always_uncertain_before_status(self):
        from .tests_r36_submit import leg
        for role in ("LEG1", "LEG2"):
            for first in ("rejected", "accepted"):
                for second in ("accepted", "rejected"):
                    with self.subTest(role=role, first=first, second=second):
                        driver, state, adapter, prep = leg("NikeSK")
                        adapter.receipt_binding_verified = True  # Offline synthetic DOM only.
                        rows = [FakeElement(attrs={"data-ticket-id": f"NK-{n}", "data-ticket-status": status,
                                "data-stake-cents": "500", "data-odds": "1.95"})
                                for n, status in enumerate((first, second))]
                        state["submit_btn"].on_click = lambda _: driver.elements.update({'[data-atid="ticket-receipt"]': rows})
                        result = adapter.submit_leg(prep, dry_run=False, leg=role)
                        self.assertEqual(result.status, AdapterSubmitStatus.UNCERTAIN)
                        self.assertIsNone(result.ticket_id)
                        self.assertEqual(state["submit_btn"].click_count, 1)

    def test_unproven_binding_blocks_live_press(self):
        from .tests_r36_submit import leg
        for book in ("FortunaSK", "NikeSK"):
            with self.subTest(book=book):
                _, state, adapter, prep = leg(book)
                result = adapter.submit_leg(prep, dry_run=False)
                self.assertEqual(state["submit_btn"].click_count, 0)
                self.assertEqual(result.status, AdapterSubmitStatus.ABORTED)
                self.assertEqual(result.reason, "receipt_binding_unverified")

    def test_receipt_selectors_count_distinct_visible_tickets(self):
        from playwright.sync_api import sync_playwright
        from tools.e2e.mock_bookmakers import chromium_executable
        from .nike import NikeSKAdapter

        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=chromium_executable(pw),
                                         args=["--disable-background-networking"])
            page = browser.new_context(offline=True, service_workers="block").new_page()
            page.set_content("""
                <div data-atid="ticket-receipt" class="ticket-receipt" data-ticket-id="NK-1"
                     data-status="accepted" data-event-id="42" data-market-id="555"
                     data-selection-id="777" data-outcome="away">Accepted</div>
                <div hidden data-ticket-receipt data-ticket-id="NK-2">Accepted</div>
            """)
            adapter = NikeSKAdapter(page)
            self.assertEqual(adapter._inspect_receipt_modal()["selection_id"], "777")
            page.locator("[data-ticket-receipt]").evaluate("el => el.hidden = false")
            self.assertNotIn("selection_id", adapter._inspect_receipt_modal())
            browser.close()

    def test_incomplete_submit_request_never_reaches_broker(self):
        from unittest.mock import Mock
        from ..adapter import LegRole
        from ..pilot_contracts import PilotSubmitRequest, PilotUnavailableError
        from ..pilot_exec_bridge import UnixSocketBookmakerAdapter

        request = PilotSubmitRequest("a", "e", "intent", "cmd", LegRole.LEG2, "NikeSK",
                                     500, Decimal("1.95"), 1000., fixture="42", market_id="555",
                                     selection_id="777", outcome="away")
        for field in ("fixture", "market_id", "selection_id", "outcome"):
            client = Mock()
            client.call.return_value = {"ok": True, "result": {"status": "REJECTED"}}
            with self.subTest(field=field), self.assertRaises(PilotUnavailableError):
                UnixSocketBookmakerAdapter("NikeSK", client).submit_leg(replace(request, **{field: " "}), dry_run=False)
            client.call.assert_not_called()

    def test_submit_identity_comes_from_one_receipt_not_the_prepared_slip(self):
        from .tests_r36_submit import leg
        from ..tests_pilot_warm_parallel import EXEC_BROKER
        from ..pilot_contracts import PilotSubmitRequest, PilotSubmitStatus
        from ..adapter import LegRole

        request = PilotSubmitRequest("a", "e", "intent", "cmd", LegRole.LEG2, "NikeSK",
                                     500, Decimal("1.95"), 1000., fixture="42", market_id="555",
                                     selection_id="777", outcome="under")
        # A foreign receipt must not inherit the requested selection from the RPC.
        for kind in ("missing", "foreign", "conflict", "outcome_conflict", "multiple",
                     "second_modal", "no_book", "match", "bound_intent", "old_intent", "mixed_intent"):
            with self.subTest(kind=kind):
                driver, state, adapter, prep = leg("NikeSK")
                adapter.receipt_binding_verified = True
                row = FakeElement(attrs={"data-ticket-id": "NK-1", "data-ticket-status": "accepted",
                                         "data-stake-cents": "500", "data-odds": "1.95",
                                         "data-event-id": "42", "data-market-id": "555",
                                         "data-selection-id": "888" if kind == "foreign" else "777",
                                         "data-outcome": "under"})
                if kind == "missing":
                    del row.attrs["data-selection-id"]
                if kind == "conflict":
                    row.children["[data-selection-id]"] = [FakeElement(attrs={"data-selection-id": "999"})]
                if kind == "outcome_conflict":
                    row.children["[data-outcome]"] = [FakeElement(attrs={"data-outcome": "home"})]
                if kind in ("bound_intent", "mixed_intent", "old_intent"):
                    row.attrs["data-intent-id"] = "old" if kind == "old_intent" else "intent"
                if kind == "mixed_intent":
                    row.children["[data-intent-id]"] = [FakeElement(attrs={"data-intent-id": "old"})]

                def receipt_after_click(_):
                    driver.elements['[data-atid="ticket-receipt"]'] = [row, row] if kind == "multiple" else [row]
                    if kind == "second_modal":
                        driver.elements['.ticket-receipt'] = [FakeElement(attrs={"data-ticket-id": "NK-2"})]

                state["submit_btn"].on_click = receipt_after_click
                result = adapter.submit_leg(prep, dry_run=False, now_ts=1001.)
                ambiguous = kind in ("multiple", "second_modal")
                self.assertEqual(result.status, AdapterSubmitStatus.UNCERTAIN if ambiguous else AdapterSubmitStatus.ACCEPTED)
                payload = EXEC_BROKER._serialize_submit_result(result)
                self.assertIsNone(payload["accepted_at"])
                payload["accepted_at"] = 1001. if not ambiguous else None
                if kind == "no_book":
                    del payload["bookmaker"]
                observed = self._submit_receipt(request, payload)
                expected = PilotSubmitStatus.ACCEPTED if kind == "bound_intent" else PilotSubmitStatus.UNCERTAIN
                self.assertEqual(observed.status, expected)
                if kind == "bound_intent":
                    self.assertEqual(observed.intent_id, "intent")
                self.assertEqual((observed.ticket_id, observed.accepted_cents), (None, None) if ambiguous else ("NK-1", 500))
                self.assertNotIn("777", observed.reason)
                if kind in ("foreign", "match"):
                    self.assertEqual(observed.selection_id, "888" if kind == "foreign" else "777")

    def test_core_bridge_does_not_infer_ticket_activation_from_book_capability(self):
        from .base import SubmitLegResult

        for status in (AdapterSubmitStatus.ACCEPTED, AdapterSubmitStatus.CAPPED):
            result = SubmitLegResult(status, "TipsportSK", False, 1001., ticket_id="TS-1",
                                     accepted_stake_cents=500, accepted_odds=Decimal("1.95"), accepted_at=1001.)
            self.assertIsNone(result.to_core_result().storno_activated)

    def fixture(self):
        driver, state = _build_fortuna_match_driver()
        self.adapter = FortunaSKAdapter(driver, poll_interval_s=.01)
        self.state = state
        self.slip = state['betslip_wrapper'].children
        self.field = state['stake_el']
        pick = state['pick_btn']
        click = pick.on_click

        def selected(el):
            click(el)
            self.row = self.slip[ROW][0]
            self.row.attrs.update({'data-market-id': MID, 'data-event-id': '42'})

        pick.on_click = selected
        self.addCleanup(lambda: self.assertEqual(state['submit_btn'].click_count, 0))

    def prepare(self):
        return self.adapter.prepare_leg('https://www.ifortuna.sk/match/1', 'Zápas', 'Slovan', 5, '2.10',
                                        selection_id=SID, market_id=MID)

    def change(self, kind):
        attrs = self.row.attrs
        child = self.row.children['[data-selection-id]'][0]
        if kind in ('other', 'missing', 'suffix'):
            new = {'other': 'B', 'suffix': 'other-' + SID, 'missing': None}[kind]
            attrs['data-selection-id'] = child.attrs['data-selection-id'] = new
        elif kind == 'conflict':
            child.attrs['data-selection-id'] = 'B'
        elif kind == 'multiple':
            self.row.children['[data-selection-id]'].append(FakeElement(attrs={'data-selection-id': 'B'}))
        elif kind == 'event':
            attrs['data-event-id'] = '43'
        elif kind in ('child_market', 'child_event'):
            key = 'data-market-id' if kind == 'child_market' else 'data-event-id'
            self.row.children[f'[{key}]'] = [FakeElement(attrs={key: '999'})]
        elif kind == 'lost_child':
            del self.row.children['[data-selection-id]']
        elif kind == 'market':
            attrs['data-market-id'] = 'foreign'
        elif kind == 'no_market':
            attrs.pop('data-market-id')
        elif kind == 'label':
            self.row.children['[data-test="betslip-leg-selection"]'][0].text = 'Not Slovan'
        elif kind == 'second_row':
            self.slip[ROW].append(FakeElement(text='other'))
        elif kind == 'suspended':
            attrs['data-suspended'] = 'true'
        elif kind == 'odds':
            self.state['leg_odds_el'].text = '1.50'
        elif kind == 'stake':
            self.field.value = '6'
        elif kind == 'payout':
            self.slip['[data-test="betslip-potential-win"]'][0].text = '77,00 €'
        elif kind == 'duplicate_payout':
            self.slip['[data-test="betslip-potential-win"]'].append(FakeElement(text='77,00 €'))
        elif kind == 'duplicate_field':
            self.slip[FIELD].append(FakeElement(value='6', attrs=dict(self.field.attrs)))
        elif kind == 'otp':
            self.field.attrs['autocomplete'] = 'one-time-code'
            self.field.input_value = lambda: self.fail('OTP field read')
        elif kind == 'password':
            self.field.attrs['type'] = 'password'
            self.field.input_value = lambda: self.fail('password field read')
        else:
            self.fail(kind)

    def attempt(self, refill):
        if not refill:
            return self.prepare
        original = self.prepare()
        self.assertTrue(original.ready, original.reason)
        return lambda: self.adapter.recheck_prepared_leg(original, new_stake_eur=7)

    def test_first_read_rejects_market_mismatch_missing_conflicting_and_suffix_ids(self):
        for kind in ('market', 'missing', 'suffix', 'conflict', 'multiple', 'child_market', 'child_event'):
            with self.subTest(kind=kind):
                self.fixture()
                click = self.state['pick_btn'].on_click
                self.state['pick_btn'].on_click = lambda el: (click(el), self.change(kind))
                self.assertFalse(self.prepare().ready)
                self.assertEqual(self.field.fill_history, [])

    def test_hydration_cannot_replace_the_event_and_market_under_the_same_id(self):
        sid = 'ufo:opt:1yk-008-02g-01'
        driver, state = _build_fortuna_match_driver(odds='2.16', selection_id=sid)
        slip = state['betslip_wrapper']
        query = slip.query_all
        rows = [FakeElement(), FakeElement(
            text='dnes 20:30\nCrystal Palace - Sunderland\nPočet gólov 2.5: Menej ako 2.5\n2.16',
            children={'[data-selection-id]': [FakeElement(
                text='Počet gólov 2.5: Menej ako 2.5', attrs={'data-selection-id': sid})]})]
        seen = []

        def hydrate(selector):
            result = query(selector)
            if selector == ROW and result:
                seen.append(rows[bool(seen)])
                return [seen[-1]]
            return result

        slip.query_all = hydrate
        result = FortunaSKAdapter(driver).prepare_leg(
            'https://www.ifortuna.sk/stavkovanie/futbal/slovan-trnava', 'Zápas', 'Slovan', 5,
            '2.10', selection_id=sid)
        self.assertEqual(seen[:2], rows)
        self.assertFalse(result.ready)
        self.assertEqual(state['stake_el'].fill_history, [])
        self.assertEqual(state['submit_clicks'], 0)

    def test_no_choice_without_a_nonempty_exact_native_key(self):
        self.fixture()
        for requested, shown in ((None, None), (' ', ' '), ('777', 'te-pick-simple-556-777'), ('777', None)):
            with self.subTest(requested=requested, shown=shown):
                self.assertFalse(self.adapter._verify_betslip_leg_matches(
                    dict(selection_id=shown, full_text='1.95', selection_text='1'),
                    selection='1', selection_id=requested))

    def test_wrong_pick_never_pressed_even_after_the_screenshot(self):
        for late in (False, True):
            with self.subTest(late=late):
                self.fixture()
                pick = self.state['pick_btn']
                if late:
                    pick.assert_hit_target = lambda: setattr(self.adapter, '_safe_screenshot',
                        lambda: pick.attrs.update({'data-selection-id': 'B'}))
                else:
                    pick.attrs['data-market-id'] = 'B'
                self.assertFalse(self.prepare().ready)
                self.assertEqual(pick.click_count, 0)

    def test_both_fills_keep_the_original_leg(self):
        for refill in (False, True):
            for kind in ('other', 'suffix', 'missing', 'market', 'no_market', 'event', 'label', 'multiple',
                         'child_event', 'child_market', 'lost_child'):
                with self.subTest(refill=refill, kind=kind):
                    self.fixture()
                    attempt = self.attempt(refill)
                    fill = self.field.on_fill
                    self.field.on_fill = lambda el, value: (fill(el, value), self.change(kind))
                    result = attempt()
                    self.assertFalse(result.ready)
                    self.assertEqual(result.selection_id, SID)
                    self.assertIsNone(result.prepare_token)
                    self.assertEqual(self.field.fill_history, ['5', '7'] if refill else ['5'])

    def test_no_write_to_repurposed_field_or_changed_leg(self):
        for refill in (False, True):
            for kind in ('market', 'otp', 'different_role', 'password'):
                with self.subTest(refill=refill, kind=kind):
                    self.fixture()
                    attempt = self.attempt(refill)
                    if kind == 'market':
                        self.field.assert_hit_target = lambda: self.change('market')
                    else:
                        attrs = {'otp': {'autocomplete': 'one-time-code'}, 'password': {'type': 'password'},
                                 'different_role': {'data-test': 'bonus'}}[kind]
                        self.field.attrs.update(attrs)
                    self.assertFalse(attempt().ready)
                    self.assertEqual(self.field.fill_history, ['5'] if refill else [])

    def test_spin_control_is_not_a_pin_field(self):
        for marker in ('slip-spin', 'PIN', 'card-pin', 'userPin', 'OTP', 'password'):
            with self.subTest(marker=marker):
                self.fixture()
                self.field.attrs['id'] = marker
                allowed = marker == 'slip-spin'
                self.assertEqual(self.prepare().ready, allowed)
                self.assertEqual(self.field.fill_history, ['5'] if allowed else [])

    def test_never_read_an_input_repurposed_during_fill(self):
        for refill in (False, True):
            for kind in ('otp', 'password'):
                with self.subTest(refill=refill, kind=kind):
                    self.fixture()
                    attempt = self.attempt(refill)
                    self.field.on_fill = lambda el, value: self.change(kind)
                    self.assertFalse(attempt().ready)
                    self.assertEqual(self.field.fill_history, ['5', '7'] if refill else ['5'])

    def test_blank_readback_cannot_borrow_a_matching_second_field(self):
        for refill in (False, True):
            with self.subTest(refill=refill):
                self.fixture()
                attempt = self.attempt(refill)
                fill = self.field.on_fill

                def replace_field(el, value):
                    fill(el, value)
                    el.value = ''
                    el.attrs['value'] = value
                    self.slip[FIELD] = [FakeElement(value=value, attrs=dict(el.attrs))]

                self.field.on_fill = replace_field
                with patch.object(self.adapter, '_locate_stake_input', wraps=self.adapter._locate_stake_input) as locate:
                    result = attempt()
                self.assertFalse(result.ready)
                self.assertIn('readback_mismatch', result.reason)
                self.assertEqual(locate.call_count, 1)

    def test_late_change_while_locating_submit_vetoes_ready_even_without_refill(self):
        for stage in ('prepare', 'refill', 'recheck'):
            for kind in ('event', 'stake', 'payout', 'duplicate_payout', 'duplicate_field', 'otp', 'password'):
                with self.subTest(stage=stage, kind=kind):
                    self.fixture()
                    if stage == 'recheck':
                        original = self.prepare()
                        self.assertTrue(original.ready)
                        attempt = lambda: self.adapter.recheck_prepared_leg(original)
                    else:
                        attempt = self.attempt(stage == 'refill')
                    with patch.object(self.state['submit_btn'], 'scroll_into_view',
                                      side_effect=lambda: self.change(kind)) as scroll:
                        result = attempt()
                    scroll.assert_called_once()
                    self.assertFalse(result.ready)
                    self.assertIsNone(result.prepare_token)

    def test_fill_readback_is_consumed_once_on_the_same_element(self):
        for refill in (False, True):
            with self.subTest(refill=refill):
                self.fixture()
                attempt = self.attempt(refill)
                reads = []

                def read():
                    reads.append(tuple(self.field.fill_history))
                    if self.field.value == ('7' if refill else '5'):
                        self.slip[FIELD] = [FakeElement(value=self.field.value, attrs=dict(self.field.attrs))]
                    return self.field.value

                self.field.input_value = read
                self.assertTrue(attempt().ready)
                self.assertEqual(reads, [('5',), ('5', '7')] if refill else [('5',)])

    def test_recheck_cannot_establish_a_new_identity_or_lose_the_original(self):
        self.fixture()
        original = self.prepare()
        self.assertTrue(original.ready, original.reason)
        for altered in (replace(original, _leg_identity=None), replace(original, market_id='foreign')):
            self.assertFalse(self.adapter.recheck_prepared_leg(altered).ready)
            self.assertEqual(self.adapter.submit_leg(altered, dry_run=True).status, AdapterSubmitStatus.ABORTED)
        self.change('event')
        self.assertFalse(self.adapter.recheck_prepared_leg(original, new_stake_eur=7).ready)
        self.assertEqual(self.field.fill_history, ['5'])
        self.assertEqual(self.adapter.submit_leg(original, dry_run=True).status, AdapterSubmitStatus.ABORTED)

    def test_browser_identity_stays_local_across_broker_and_pilot_conversions(self):
        from ..adapter import LegRole, PrepareStatus
        from ..pilot_contracts import KwargPilotAdapterWrapper, PilotPrepareRequest
        from ..pilot_exec_bridge import UnixSocketBookmakerAdapter
        from ..tests_pilot_warm_parallel import EXEC_BROKER

        self.fixture()
        request = PilotPrepareRequest(
            attempt_id='attempt', execution_id='exec', command_id='prepare', leg_role=LegRole.LEG1,
            bookmaker='FortunaSK', stake_cents=500, expected_odds=Decimal('2.15'), requested_at=1000.,
            match_url='https://www.ifortuna.sk/match/1', market='Zápas', selection='Slovan',
            market_id=MID, selection_id=SID)
        wrapper = KwargPilotAdapterWrapper(self.adapter, bookmaker=request.bookmaker)
        prepared = wrapper.prepare_leg(request)
        self.assertEqual(prepared.status, PrepareStatus.READY, prepared.reason)
        original = wrapper._prepared_cache[prepared.prepare_token]
        fresh = self.adapter.recheck_prepared_leg(original, new_stake_eur=7)
        self.assertTrue(fresh.ready, fresh.reason)
        for raw, stake in ((original, 500), (fresh, 700)):
            with self.subTest(stake=stake):
                wire = json.loads(json.dumps(EXEC_BROKER._serialize_prepare_result(raw), allow_nan=False))
                pilot = UnixSocketBookmakerAdapter.deserialize_prepare_result(request.bookmaker, wire, request)
                core = raw.to_core_result()
                self.assertEqual(pilot.status, PrepareStatus.READY)
                self.assertEqual(core.status, PrepareStatus.READY)
                self.assertEqual(pilot.metadata['prepared_stake_cents'], stake)
                self.assertEqual(pilot.prepare_token, raw.prepare_token)
                for obj in (prepared, raw, pilot, core):
                    meta = json.dumps(dict(obj.metadata), allow_nan=False)
                    for private in ('_leg_identity', SID, MID):
                        self.assertNotIn(private, meta)
        self.change('event')
        self.assertFalse(self.adapter.recheck_prepared_leg(fresh).ready)
        self.assertEqual(self.adapter.submit_leg(fresh, dry_run=True).status, AdapterSubmitStatus.ABORTED)

    def test_late_change_after_audit_aborts_before_dry_run_halt(self):
        for kind in ('other', 'no_market', 'event', 'label', 'second_row', 'suspended', 'odds', 'stake',
                     'payout', 'duplicate_payout', 'duplicate_field', 'otp', 'password'):
            with self.subTest(kind=kind):
                self.fixture()
                original = self.prepare()
                self.assertTrue(original.ready, original.reason)

                def mutate(**kw):
                    if kw.get('state') == 'PRE_SUBMIT' and kw.get('outcome') == 'ready':
                        self.change(kind)

                with patch.object(self.adapter, '_record_audit', side_effect=mutate):
                    result = self.adapter.submit_leg(original, dry_run=True)
                self.assertEqual(result.status, AdapterSubmitStatus.ABORTED)
                self.assertEqual(self.state['submit_clicks'], 0)

    def test_same_identity_new_price_refill_and_dry_run_halt(self):
        self.fixture()
        original = self.prepare()
        self.assertTrue(original.ready, original.reason)
        self.state['leg_odds_el'].text = '2.20'
        self.row.text = self.row.text.replace('2.15', '2.20')
        result = self.adapter.recheck_prepared_leg(original, new_stake_eur=7)
        self.assertEqual(result.status, AdapterPrepareStatus.READY, result.reason)
        self.assertEqual(result.potential_payout_cents, 1540)
        self.assertEqual(self.adapter.submit_leg(result, dry_run=True).status, AdapterSubmitStatus.DRY_RUN_HALT)
        self.assertEqual(self.state['submit_clicks'], 0)


class SynottipIdentityTest(unittest.TestCase):
    def test_same_price_row_swapped_during_pre_submit_audit(self):
        from playwright.sync_api import sync_playwright
        from tools.e2e.mock_bookmakers import chromium_executable
        from .tests_synottip import Audit, HTML, URL, SynottipAdapter

        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=chromium_executable(pw),
                                         args=['--disable-background-networking'])
            ctx = browser.new_context(offline=True, service_workers='block')
            ctx.route('**/*', lambda r: r.fulfill(content_type='text/html; charset=utf-8', body=HTML)
                      if r.request.url == URL else r.abort())
            page = ctx.new_page()

            class SwapOnAudit(Audit):
                def record_step(self, **kw):
                    if kw.get('state') == 'PRE_SUBMIT' and kw.get('outcome') == 'ready':
                        page.locator('#row').evaluate('row => row.dataset.selectionId = "1070361245"')
                    return super().record_step(**kw)

            adapter = SynottipAdapter(page, audit=SwapOnAudit(), poll_interval_s=.01, action_timeout_s=.5)
            ready = adapter.prepare_leg(URL, 'Výsledok', 'Domáci', 5, '2.00', expected_odds='2.10',
                                        market_id='487660953', selection_id='1070361244', event_name='A - B')
            self.assertTrue(ready.ready, ready.reason)
            result = adapter.submit_leg(ready, dry_run=True)
            self.assertEqual(result.status, AdapterSubmitStatus.ABORTED)
            self.assertEqual(page.locator('#row').get_attribute('data-selection-id'), '1070361245')
            self.assertEqual(page.evaluate('[picked, sent]'), [1, 0])
            self.assertEqual(page.locator('input').input_value(), '5')
            browser.close()
