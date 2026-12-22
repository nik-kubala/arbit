"""R34c on a real offline Chromium: re-priced and suspended slips, sticky header, Angular's own URL echo."""
from decimal import Decimal
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from . import tests_r34a2_monacobet as shell
from ..pilot_outcome import classify_attempt
from . import relogin
from .base import AdapterPrepareStatus, _LegMark, _leg_key
from .driver import ActiveCdpElement, ElementClickInterceptedError
from .fortuna import FORTUNA_ACTIVE_SELECTORS, FortunaSKAdapter, _dismiss_context
from .monacobet import MONACOBET_DRY_RUN_SELECTORS, MonacoBetDryRunAdapter
from .tests_r33_tt import ARGS, TIPOS, URL, OfflineCase
from .tests_r34a3_monacobet import TestBoundFrame as _BoundFrame

REPRICE = """() => {
  const row = document.querySelector('aside > div');
  row.dataset.atid = row.dataset.atid.replace('2.10', 'NEW');
  row.innerHTML = row.innerHTML.replace('2.10', 'NEW');
}"""


class SlipTests(OfflineCase):
    def after_click(self, script):
        """Run ``script`` right after the pick lands, like a price push would."""
        self.docs[URL] = self.docs[URL].replace("innerHTML\">", "innerHTML;(" + script.replace('"', "&quot;") + ")()\">", 1)

    def test_price_rise_after_click_is_not_a_suspension(self):
        # 2026-12-21 22:53: 1.93 became 1.95 in 88 ms, was read as suspended and poisoned eleven attempts.
        self.after_click(REPRICE.replace("NEW", "2.20"))
        self.docs[URL] = self.docs[URL].replace("10.50 EUR", "11.00 EUR")
        adapter = self.adapter(URL)
        leg = adapter.prepare_leg(URL, **ARGS)
        self.assertTrue(leg.ready, leg.reason)
        self.assertEqual(str(leg.observed_odds), "2.20")
        self.assertTrue(adapter.clear_prepared_leg(leg))
        self.assertEqual(self.page.evaluate("[picks, submits]"), [1, 0])

    def test_price_drop_after_click_aborts_and_leaves_an_empty_slip(self):
        self.after_click(REPRICE.replace("NEW", "1.90"))
        adapter = self.adapter(URL)
        leg = adapter.prepare_leg(URL, **ARGS)
        self.assertEqual(leg.status, AdapterPrepareStatus.ODDS_DROPPED)
        self.assertTrue(adapter.clear_prepared_leg(leg))
        self.assertTrue(adapter._confirmed_empty()[0])

    def test_suspended_leg_is_removed_but_never_ready(self):
        self.after_click("() => document.querySelector('aside > div').setAttribute('data-suspended','true')")
        adapter = self.adapter(URL)
        marks = []
        adapter._pick_journal = marks.append
        leg = adapter.prepare_leg(URL, **ARGS)
        self.assertEqual((leg.ready, leg.status, leg.reason),
                         (False, AdapterPrepareStatus.SELECTION_SUSPENDED, "betslip_selection_suspended"))
        self.assertIsNone(marks[0])
        self.assertEqual([len(m.lines) for m in marks[1:]], [2])
        self.assertTrue(adapter.clear_prepared_leg(leg))

    def test_changed_page_is_our_failure_not_a_market_move(self):
        # A redesigned slip must lower technical reliability, not hide as a suspension.
        changes = {URL: ("aside > div", "Alpha - Beta", "Alpha vs Beta"), TIPOS: (".event-name", "Alpha - Beta", "Alpha vs Beta")}
        for url, (row, old, new) in changes.items():
            with self.subTest(url=url):
                script = f"document.querySelector('{row}').innerHTML = document.querySelector('{row}').innerHTML.replace('{old}','{new}')"
                self.docs[url] += ("<script>addEventListener('click', e => { if (e.target.closest('[data-id],.rate-btn')) "
                                   + script + "; });</script>")
                leg = self.adapter(url).prepare_leg(url, **ARGS)
                self.assertEqual((leg.ready, leg.status, leg.reason),
                                 (False, AdapterPrepareStatus.SELECTION_SUSPENDED, "betslip_leg_unverified"))
                self.assertEqual(classify_attempt({"status": "ABORTED", "reason": leg.reason})["category"], "technical")

    def test_next_adapter_heals_by_record_only(self):
        for url in (URL, TIPOS):
            with self.subTest(url=url):
                adapter = self.adapter(url)
                marks = []
                adapter._pick_journal = marks.append
                self.assertTrue(adapter.prepare_leg(url, **ARGS).ready)
                # A new browser and a new adapter meet the leg the profile kept.
                fresh = self.adapter(url)
                fresh._event_id = "123"
                for foreign in (_LegMark(("gamma - delta", "iný trh: x"), marks[-1].key),
                                _LegMark(marks[-1].lines, '[[["9", null]], null]'),
                                _LegMark(marks[-1].lines, None),
                                _LegMark((), marks[-1].key)):
                    self.assertFalse(fresh.clear_owned_leg(foreign))
                self.assertTrue(fresh.clear_owned_leg(marks[-1]))
                self.assertTrue(fresh._confirmed_empty()[0])
                self.assertEqual(self.page.evaluate("submits"), 0)


    def test_same_ids_in_another_match_are_never_removed(self):
        adapter = self.adapter(URL)
        marks = []
        adapter._pick_journal = marks.append
        self.assertTrue(adapter.prepare_leg(URL, **ARGS).ready)
        row = "document.querySelector('aside > div')"
        for change in (f"{row}.innerHTML = {row}.innerHTML.replace('Alpha - Beta', 'Gamma - Delta')",
                       f"{row}.dataset.atid = {row}.dataset.atid.replace('||123', '||999')"):
            with self.subTest(change=change):
                before = self.page.evaluate("document.querySelector('aside').innerHTML")
                self.page.evaluate(change)
                fresh = self.adapter(URL)
                fresh._event_id = "123"
                self.assertFalse(fresh.clear_owned_leg(marks[-1]))
                self.assertEqual(self.page.locator("aside > div").count(), 1)
                self.page.evaluate("html => { document.querySelector('aside').innerHTML = html; }", before)
        self.assertEqual(self.page.evaluate("submits"), 0)

    def test_failed_click_claims_nothing(self):
        for url in (URL, TIPOS):
            with self.subTest(url=url):
                adapter = self.adapter(url)
                marks = []
                adapter._pick_journal = marks.append
                with patch.object(ActiveCdpElement, "click", side_effect=ElementClickInterceptedError("occluded")):
                    leg = adapter.prepare_leg(url, **ARGS)
                self.assertFalse(leg.ready)
                self.assertEqual(marks, [None])
                # Someone now picks the very same tip by hand.
                self.page.evaluate("document.querySelector('[data-id],.rate-btn').click()")
                self.assertFalse(adapter.clear_prepared_leg(leg))
                self.assertFalse(adapter._confirmed_empty()[0])


class LoginTriggerTests(OfflineCase):
    def test_hidden_password_does_not_block_the_login_button(self):
        # MonacoBet keeps its closed login form laid out with visibility:hidden, so its rects are never empty.
        for style, ready in (("visibility:hidden", True), ("display:none", True), ("", False)):
            with self.subTest(style=style):
                self.docs[URL] = ("<a data-test-role='menu__toggle menu__toggle--login' style='display:block;width:90px;height:30px'>Prihlásiť</a>"
                                  f"<form method=post style='{style}'><input type=password></form>")
                self.page.goto(URL)
                cfg = {"origin": self.page.evaluate("location.origin"), "forbidden": [], "spec": relogin._LOGIN_FORM_SPECS["MonacoBetSK"],
                       "trigger": ",".join(relogin._LOGIN_FORM_SPECS["MonacoBetSK"]["triggers"])}
                self.assertIs(self.page.evaluate(f"cfg => typeof ({relogin._GUARDED_TARGET_JS})(cfg) === 'function'", cfg), ready)


    def test_submit_still_needs_one_visible_filled_same_origin_form(self):
        spec = relogin._LOGIN_FORM_SPECS["MonacoBetSK"]
        user = "<input type=text name=u autocomplete=username data-test-role='login__user-name' value=a>"
        password = "<input type=password autocomplete=current-password data-test-role='login__password' value=b>"
        button = "<button type=submit data-test-role='login__submit'>Prihlásiť</button>"
        for name, form, ready in (
            ("valid", f"<form method=post>{user}{password}{button}</form>", True),
            ("hidden form", f"<form method=post style='visibility:hidden'>{user}{password}{button}</form>", False),
            ("hidden password", f"<form method=post>{user}<span style='visibility:hidden'>{password}</span>{button}</form>", False),
            ("hidden button", f"<form method=post>{user}{password}<span style='visibility:hidden'>{button}</span></form>", False),
            ("two buttons", f"<form method=post>{user}{password}{button}{button}</form>", False),
            ("foreign action", f"<form method=post action='https://evil.invalid/x'>{user}{password}{button}</form>", False),
            ("empty password", f"<form method=post>{user}{password.replace('value=b', '')}{button}</form>", False),
        ):
            with self.subTest(form=name):
                self.docs[URL] = "<style>input,button{display:block;width:160px;height:30px}</style>" + form
                self.page.goto(URL)
                cfg = {"origin": self.page.evaluate("location.origin"), "forbidden": list(relogin._FORBIDDEN_SUBMIT_WORDS), "spec": spec, "trigger": None}
                got = self.page.evaluate(f"cfg => {{ const f = ({relogin._GUARDED_TARGET_JS})(cfg); return typeof f === 'function' && !!f(); }}", cfg)
                self.assertIs(got, ready)


class LineKeyTests(OfflineCase):
    """Two lines of one market, or two matches of one pair, look almost the same. The key must tell them apart."""

    def test_monacobet_line_row_fixture_order_and_rematch(self):
        slip = ("<span class='ticket-header--matches-nmb'>1</span><ds-ticket-match {5}><div class='ticket-match--wrapper'>"
                "<span class='ticket-match-teams--team'>{0}</span><span class='ticket-match-teams--team away'>{1}</span>"
                "<div class='ticket-match-tip'><div>Počet gólov</div><div>•</div><div>Menej</div><div>{2}</div>"
                "<div>{3}</div></div>{4}</div></ds-ticket-match>")
        driver = self.adapter(URL).driver
        adapter = MonacoBetDryRunAdapter.__new__(MonacoBetDryRunAdapter)
        adapter._selectors = MONACOBET_DRY_RUN_SELECTORS
        adapter._target = ("Alpha", "Beta", "Počet gólov", "Menej ako 2.25", "77", "Menej")
        adapter._target_line, adapter._target_outcome_kind = Decimal("2.25"), "total"
        adapter._target_group_labels, adapter._detail_spec = (), None
        adapter._composite = SimpleNamespace(read_frame=lambda: driver)

        def read(home, away, line, price, extra="", ticket="id='138-ticket'"):
            self.page.evaluate("html => { document.body.innerHTML = html; }",
                               slip.format(home, away, line, price, extra, ticket))
            row, = driver.query_all(".ticket-match--wrapper")
            return row, adapter._read_betslip_leg_info(row)

        def mark(row, info):
            return adapter._mark_leg(row, info, None, market="Počet gólov", selection="Menej ako 2.25",
                                     market_id="5", selection_id="77", event_name="Alpha - Beta")

        ours = ("Alpha", "Beta", "2.25", "1.90")
        row, info = read(*ours)
        self.assertFalse(info["suspended"], info)
        own = mark(row, info)
        self.assertIsNotNone(own)
        suspended = "<b class='suspended'>Pozastavené</b>"
        for args, expected in (((*ours[:3], "1.85"), True), ((*ours, suspended), True),
                               (("Alpha", "Beta", "2.75", "1.90"), False), (("Alpha", "Beta", "0.5", "1.90"), False),
                               (("Alpha", "Beta", "2.75", ""), False), (("Beta", "Alpha", "2.25", "1.90"), False),
                               (("Gamma", "Delta", "2.25", "1.90"), False),
                               ((*ours, "", "id='139-ticket'"), False), ((*ours, suspended, "id='139-ticket'"), False),
                               ((*ours, "", ""), False), ((*ours, "", "id='ticket'"), False)):
            with self.subTest(args=args):
                row, info = read(*args)
                self.assertIs(own.matches(info, _leg_key(row, info)), expected)
        # Without the match number a leg can still be verified, but nothing may claim it later.
        row, info = read(*ours, "", "")
        self.assertFalse(info["suspended"])
        self.assertIsNone(mark(row, info))

    def test_fortuna_without_native_selection_has_no_key(self):
        from .tests_r26f_live_dom import _FakeEl
        adapter = FortunaSKAdapter.__new__(FortunaSKAdapter)
        adapter._selectors = FORTUNA_ACTIVE_SELECTORS
        keys = []
        for attrs in ({"data-selection-id": "ufo:opt:1x"}, {"data-selection-id": "ufo:opt:2y"}, {}):
            row = _FakeEl("Alpha - Beta\nVýsledok zápasu: Alpha\n1.90", attrs=attrs)
            keys.append(_leg_key(row, adapter._read_betslip_leg_info(row)))
        self.assertIsNotNone(keys[0])
        self.assertNotEqual(keys[0], keys[1])
        self.assertIsNone(keys[2])

    def test_fortuna_and_nike_keep_the_line(self):
        from .tests_r26f_live_dom import _FakeEl, _make_nike_adapter, _FakeDriver
        nike = _make_nike_adapter(_FakeDriver("https://www.nike.sk/tipovanie/zapas/1", {}))
        fortuna = FortunaSKAdapter.__new__(FortunaSKAdapter)
        fortuna._selectors = FORTUNA_ACTIVE_SELECTORS
        cases = ((nike, "Alpha vs Beta\nPočet gólov viac ako {}\n1.90", "te-pick-simple-10-{}"),
                 (fortuna, "Alpha - Beta\nPočet gólov: Viac ako {}\n1.90", "x{}"))
        for adapter, text, row_id in cases:
            with self.subTest(adapter=adapter.BOOKMAKER):
                keys = []
                for line, tip in (("2.25", "1"), ("2.75", "2")):
                    row = _FakeEl(text.format(line), attrs={"id": row_id.format(tip), **(
                        {"data-selection-id": "same"} if adapter is fortuna else {})})
                    keys.append(_leg_key(row, adapter._read_betslip_leg_info(row)))
                self.assertNotIn(None, keys)
                self.assertNotEqual(*keys)


class FortunaStickyHeaderTests(unittest.TestCase):
    def test_every_removal_entry_point_carries_the_dismiss_context(self):
        # 2026-12-21 22:58: occluded at (1226,62); the scroll retry exists but needs this context.
        adapter = FortunaSKAdapter.__new__(FortunaSKAdapter)
        seen = []

        def probe(self, *args, **kwargs):
            seen.append(_dismiss_context.get()[3])
            return True

        adapter._audit = None
        with patch.object(FortunaSKAdapter, "_resolve_audit", lambda self, audit: audit), \
                patch.object(FortunaSKAdapter, "_clear_one_leg", probe):
            self.assertTrue(adapter.clear_prepared_leg(None))
            self.assertTrue(adapter.clear_owned_leg(_LegMark((), None)))
        self.assertEqual(seen, ["CLEANUP", "CLEANUP"])

    def test_scroll_retry_runs_in_cleanup(self):
        from .tests_r27f_targets import _build_fortuna_match_driver
        driver, state = _build_fortuna_match_driver()
        target = state["stake_el"]
        target.attrs["data-test"] = "betslip-leg-remove-button"
        hits = []

        def occluded_once():
            hits.append(1)
            if len(hits) == 1:
                raise ElementClickInterceptedError("occluded", reason="occluded", cx=1226, cy=62, occluder={"tag": "span"},
                                                   portal={"present": False}, close={"present": False})

        target.assert_hit_target = occluded_once
        adapter = FortunaSKAdapter(driver)
        with patch.object(adapter, "_scroll_element_center"), patch.object(
                FortunaSKAdapter, "_clear_one_leg", lambda self, *a, **k: self._prepare_click_target(target)):
            xy, err = adapter.clear_owned_leg(_LegMark((), None))
        self.assertIsNone(err)
        self.assertIsNotNone(xy)


class MonacoRouterEchoTests(_BoundFrame):
    """Only the inherited fixture is wanted here; its own tests run in their module."""

    def echo(self, url, frame="frame", attached=()):
        original = self.client.send

        def send(method, params=None, **kw):
            result = original(method, params, **kw)
            if method == "Runtime.evaluate" and "new Promise" in (params or {}).get("expression", "") and not self.sent:
                self.sent = True
                self.client._events += [
                    *({"sessionId": "frame", "method": "Page.frameAttached",
                       "params": {"frameId": child, "parentFrameId": "frame"}} for child in attached),
                    {"sessionId": "frame", "method": "Page.frameStartedLoading", "params": {"frameId": frame}},
                    {"sessionId": "frame", "method": "Page.navigatedWithinDocument", "params": {"frameId": frame, "url": url}}]
            return result

        self.sent = False
        return patch.object(self.client, "send", send)

    def test_same_url_echo_after_load_keeps_the_frame(self):
        self.client.urls["frame"] = shell._DETAIL.replace("123", "456")
        with self.echo(shell._DETAIL):
            result = self.prepare()
        self.assertTrue(self.sent)
        self.assertTrue(result.ready, result.reason)

    def test_nested_frame_activity_keeps_the_frame(self):
        self.client.urls["frame"] = shell._DETAIL.replace("123", "456")
        with self.echo("https://chat.invalid/", "chat", attached=("chat",)):
            result = self.prepare()
        self.assertTrue(self.sent)
        self.assertTrue(result.ready, result.reason)

    def test_other_route_or_frame_still_invalidates(self):
        # The offer frame itself and frames without a proven parent are never "nested".
        for url, frame, attached in ((shell._DETAIL.replace("123", "999"), "frame", ("frame",)), (shell._DETAIL, "other", ()),
                                     (shell._DETAIL, "top", ()), (shell._DETAIL, None, ())):
            with self.subTest(url=url, frame=frame):
                self.setUp()
                self.client.urls["frame"] = shell._DETAIL.replace("123", "456")
                with self.echo(url, frame, attached):
                    result = self.prepare()
                self.assertFalse(result.ready)
                self.assertEqual(result.reason, "oo_frame_invalidated")
                self.assertRegex(self.ad._composite.frame_loss,
                                 r"^Page\.(frameStartedLoading|navigatedWithinDocument):frame$")
                self.assertTrue(self.page.locator("section").first.is_hidden())


for _name in [n for n in dir(_BoundFrame) if n.startswith("test_")]:
    setattr(MonacoRouterEchoTests, _name, None)
del _BoundFrame


if __name__ == "__main__":
    unittest.main()
