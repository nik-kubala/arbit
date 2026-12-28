"""Offline regresie: výnimka, telo odpovede ani identita nepatria do logu."""
from contextlib import contextmanager
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

import requests

from . import alerts, info_channel, notifier, telegram_calc as calc
from .providers.the_odds_api import TheOddsAPI


MARK = "private-marker"


def transport_error(category=requests.ConnectionError):
    cause = OSError(f"https://{MARK}/request")
    cause.__context__ = TimeoutError(f"https://{MARK}/request?key={MARK}")
    error = category(MARK)
    error.__cause__ = cause
    return error


def rate_limit(body, header=None):
    response = requests.Response()
    response.status_code = 429
    response._content = (body if isinstance(body, str) else json.dumps(body)).encode()
    if header is not None:
        response.headers["Retry-After"] = header
    return response


class RateLimitedServer:
    """Falošný Telegram so spoločnými hodinami: počíta požiadavky vo vnútri okna po HTTP 429."""

    def __init__(self, limited_at, delay, repeat=False):
        self.limited_at, self.delay, self.repeat = limited_at, delay, repeat
        self.clock, self.calls, self.accepted, self.violations = 1000.0, 0, 0, 0
        self.slept, self.until, self.methods = [], {}, []

    def post(self, url, json=None, timeout=None):
        self.calls += 1
        key = (url.split("/")[3], str(json["chat_id"]))
        limited = self.calls % self.limited_at == 0 if self.repeat else self.calls == self.limited_at
        if self.clock < self.until.get(key, 0):
            self.violations += 1
            limited = True
        if limited:
            self.until[key] = max(self.until.get(key, 0), self.clock + self.delay)
            return rate_limit({"parameters": {"retry_after": self.until[key] - self.clock}})
        self.accepted += 1
        self.methods.append(url.rsplit("/", 1)[1])
        response = Mock(ok=True, status_code=200, text="")
        response.json.return_value = {"result": {"message_id": 17}}
        return response

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.clock += seconds

    @contextmanager
    def patched(self):
        with patch.object(requests, "post", self.post), patch.object(calc._SESSION, "post", self.post), \
                patch.object(notifier.time, "sleep", self.sleep), \
                patch.object(notifier.time, "monotonic", lambda: self.clock):
            yield


class LogRedaction(unittest.TestCase):
    def setUp(self):
        self.clock = 1000.0
        for patcher in (patch.dict(notifier._RETRY_AT, clear=True),
                        patch.object(notifier.time, "monotonic", lambda: self.clock)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def advance(self, seconds):
        self.clock += seconds

    def assert_clean(self, captured):
        # Pri regresii nevypisuj obsah zachytených záznamov ani traceback.
        self.assertFalse(any(MARK in line for line in captured.output))
        self.assertFalse(any(record.exc_info for record in captured.records))
        self.assertFalse(any(MARK in repr(record.args) for record in captured.records))

    def test_notifier_transport_and_refusal(self):
        sender = notifier.TelegramNotifier(MARK, MARK)
        sender.calc_button = False
        denied = Mock(ok=False, status_code=400, text=MARK)
        with patch.object(requests, "post", side_effect=[transport_error(requests.Timeout), denied, denied]), \
                patch.object(notifier.time, "sleep", side_effect=self.advance), self.assertLogs(notifier.log, "ERROR") as logs:
            self.assertFalse(sender.send(MARK))
        self.assert_clean(logs)
        self.assertTrue(any("Timeout" in line for line in logs.output))
        self.assertTrue(any("400" in line for line in logs.output))

    def test_notifier_malformed_429_does_not_escape_to_caller(self):
        sender = notifier.TelegramNotifier(MARK, MARK)
        sender.calc_button = False
        accepted = Mock(ok=True)
        accepted.json.return_value = {"result": {"message_id": 17}}
        invalid = [MARK, [MARK], {"parameters": [MARK]}]
        invalid.extend({"parameters": {"retry_after": raw}} for raw in
                       (MARK, -1, -0.5, True, False, float("nan"), float("inf"), float("-inf"), {"value": MARK}))
        for case, body in enumerate(invalid):
            with self.subTest(case=case), patch.object(requests, "post", side_effect=[rate_limit(body, MARK), accepted]), \
                    patch.object(notifier.time, "sleep", side_effect=self.advance) as sleep, self.assertLogs(notifier.log) as logs:
                self.assertEqual(notifier.send_checked(sender, MARK, lambda: True), 17)
                sleep.assert_called_once_with(3)
                self.assert_clean(logs)
                self.assertTrue(any("HTTP 429" in line for line in logs.output))

    def test_notifier_waits_for_longer_of_header_and_body(self):
        sender = notifier.TelegramNotifier(MARK, MARK)
        sender.calc_button = False
        accepted = Mock(ok=True)
        accepted.json.return_value = {"result": {}}
        cases = (
            (MARK, "25", 25),
            ("", "Thu, 01 Jan 1970 00:00:25 GMT", 25),
            ({"parameters": {"retry_after": [MARK]}}, "23", 23),
            ({"parameters": {"retry_after": 15.0}}, None, 15),
            ({"parameters": {"retry_after": 7.25}}, "5", 8),
            ({"parameters": {"retry_after": 1}}, "17", 17),
        )
        with self.assertLogs(notifier.log) as logs, patch.object(notifier.time, "time", return_value=0):
            for case, (body, header, delay) in enumerate(cases):
                with self.subTest(case=case), patch.object(notifier.time, "sleep", side_effect=self.advance) as sleep, \
                        patch.object(requests, "post", side_effect=[rate_limit(body, header), accepted]):
                    self.assertTrue(sender.send(MARK))
                    sleep.assert_called_once_with(delay)
        self.assert_clean(logs)

    def test_notifier_repeated_429_does_not_expand_attempt_budget(self):
        sender = notifier.TelegramNotifier(MARK, MARK)
        sender.calc_button = False
        with patch.object(requests, "post", return_value=rate_limit({}, "1")) as post, \
                patch.object(notifier.time, "sleep", side_effect=self.advance):
            self.assertFalse(sender.send(MARK))
            self.assertEqual(post.call_count, 6)  # HTML aj čistý text, najviac tri pokusy pre každý

    def test_notifier_excess_wait_blocks_plain_text_and_immediate_new_send_after_edit(self):
        for response in (rate_limit({"parameters": {"retry_after": 45.0}}), rate_limit("not modified", "45")):
            notifier._RETRY_AT.clear()
            sender = notifier.TelegramNotifier(MARK, MARK)
            sender.calc_button = False
            accepted = Mock(ok=True)
            accepted.json.return_value = {"result": {}}
            with patch.object(requests, "post", side_effect=[response, accepted]) as post, \
                    patch.object(notifier.time, "sleep", side_effect=self.advance) as sleep, \
                    self.assertLogs(notifier.log) as logs:
                self.clock = 10
                self.assertFalse(sender.edit(17, MARK))
                self.clock = 24                     # zostáva 31 s, viac než limit doručenia
                self.assertFalse(sender.send(MARK))
                self.assertEqual(post.call_count, 1)
                sleep.assert_not_called()
                self.clock = 54                     # zvyšok okna sa zmestí do limitu: počká presne do jeho konca
                self.assertTrue(sender.send(MARK))
                sleep.assert_called_once_with(1)
                self.assertEqual((post.call_count, self.clock), (2, 55))
            self.assert_clean(logs)
            self.assertTrue(any("HTTP 429" in line for line in logs.output))

    def test_notifier_large_integer_does_not_overflow_into_short_retry(self):
        delay = 10 ** 400  # platné celé číslo mimo rozsahu float
        for response in (rate_limit({"parameters": {"retry_after": delay}}), rate_limit({}, str(delay))):
            notifier._RETRY_AT.clear()
            sender = notifier.TelegramNotifier(MARK, MARK)
            sender.calc_button = False
            with patch.object(requests, "post", return_value=response) as post, \
                    patch.object(notifier.time, "sleep", side_effect=self.advance) as sleep, self.assertLogs(notifier.log) as logs:
                self.assertFalse(sender.send(MARK))
                sleep.assert_not_called()
                self.assertEqual(post.call_count, 1)
            self.assert_clean(logs)

    def test_notifier_edit_rechecks_permission_after_429(self):
        sender = notifier.TelegramNotifier(MARK, MARK)
        sender.calc_button = False
        for raw, delay in ((30, 30), ("7", 7)):
            limited = rate_limit({"parameters": {"retry_after": raw}})
            allowed = iter([True, False])
            with self.subTest(delay=delay), patch.object(requests, "post", side_effect=[limited, Mock(ok=True)]), \
                    patch.object(notifier.time, "sleep", side_effect=self.advance) as sleep:
                self.assertFalse(notifier.send_checked(sender, MARK, lambda: next(allowed), message_id=17))
                sleep.assert_called_once_with(delay)

    def test_calc_poll_and_send(self):
        denied = Mock(ok=False, status_code=403, text=MARK)
        with patch.object(requests, "post", side_effect=transport_error()), \
                patch.object(calc._SESSION, "post", side_effect=[denied, transport_error()]), \
                self.assertLogs(calc.log) as logs:
            self.assertIsNone(calc._api(MARK, "getUpdates"))
            self.assertIs(calc._api(MARK, "sendMessage"), denied)
            self.assertIsNone(calc._api(MARK, "editMessageText", text=MARK))
        self.assert_clean(logs)
        for method in ("getUpdates", "editMessageText"):
            self.assertTrue(any(method in line and "ConnectionError" in line for line in logs.output))
        self.assertTrue(any("sendMessage" in line and "HTTP 403" in line for line in logs.output))

    def test_calc_edit_handles_malformed_and_in_budget_429(self):
        tip = {"chat": MARK, "mid": 17, "parts": {}}
        for body, delay in (({"parameters": [MARK]}, 3), ({"parameters": {"retry_after": 20.0}}, 20)):
            with self.subTest(delay=delay), patch.object(calc, "_current_tip", return_value=True), \
                    patch.object(calc, "render", return_value=MARK), patch.object(calc.time, "sleep", side_effect=self.advance) as sleep, \
                    patch.object(calc._SESSION, "post", side_effect=[rate_limit(body), Mock(ok=True)]), \
                    self.assertLogs("surebet") as logs:
                self.assertTrue(calc._edit(MARK, tip, 10))
                sleep.assert_called_once_with(delay)
                self.assert_clean(logs)
                self.assertTrue(any("editMessageText" in line and "HTTP 429" in line for line in logs.output))

    def test_calc_edit_does_not_retry_over_budget_or_after_tip_expires(self):
        tip = {"chat": MARK, "mid": 17, "parts": {}}
        for header, waits, still_current in (("25", [], True), ("15", [15], False)):
            notifier._RETRY_AT.clear()
            with self.subTest(waits=waits), patch.object(calc, "_current_tip", side_effect=[True, True, still_current]), \
                    patch.object(calc, "render", return_value=MARK), patch.object(calc.time, "sleep", side_effect=self.advance) as sleep, \
                    patch.object(calc._SESSION, "post", return_value=rate_limit(MARK, header)) as post, \
                    self.assertLogs("surebet") as logs:
                self.assertFalse(calc._edit(MARK, tip, 10))
                self.assertEqual(post.call_count, 1)
                self.assertEqual([c.args[0] for c in sleep.call_args_list], waits)
                self.assert_clean(logs)

    def test_calc_button_cleanup_survives_malformed_429(self):
        with TemporaryDirectory() as tmp, patch.object(calc, "TIPS_FILE", Path(tmp) / "tips"), \
                patch.object(calc, "OLD_V1_TIPS", Path(tmp) / "old"), patch.object(calc, "_TIPS", None), \
                patch.object(calc._SESSION, "post", side_effect=[rate_limit(None), Mock(ok=True)]), \
                patch.object(calc.time, "sleep", side_effect=self.advance) as sleep, self.assertLogs("surebet") as logs:
            calc.OLD_V1_TIPS.write_text(json.dumps({f"{MARK}:17": {}}), encoding="utf-8")
            self.assertEqual(calc.strip_old_buttons([MARK], before=0, pause=0), 1)
            sleep.assert_any_call(5)
        self.assert_clean(logs)

    def test_calc_cleanup_stops_on_excess_wait(self):
        with TemporaryDirectory() as tmp, patch.object(calc, "TIPS_FILE", Path(tmp) / "tips"), \
                patch.object(calc, "OLD_V1_TIPS", Path(tmp) / "old"), patch.object(calc, "_TIPS", None), \
                patch.object(calc, "CLEANUP_FLAG", Path(tmp) / "flag"), \
                patch.object(calc._SESSION, "post", return_value=rate_limit({}, "61")) as post, \
                patch.object(calc.time, "sleep", side_effect=self.advance) as sleep, self.assertLogs("surebet") as logs:
            calc.OLD_V1_TIPS.write_text(json.dumps({f"{MARK}:17": {}, f"{MARK}:18": {}}), encoding="utf-8")
            calc._cleanup_once([MARK], before=0)
            self.assertFalse(calc.CLEANUP_FLAG.exists())
            self.assertEqual(post.call_count, 1)
            sleep.assert_not_called()
        self.assert_clean(logs)

    def test_calc_batch_stops_for_whole_retry_window(self):
        """Prvé kliknutie, zvyšok dávky, ďalší klik aj potvrdenie zdieľajú jedno čakanie po HTTP 429."""
        for limited_at in (1, 2):                 # limit príde pri kliknutom tipe alebo až v dávke
            server, chat = RateLimitedServer(limited_at, 45), 9000 + limited_at
            tips = {f"{chat}:{mid}": {"chat": str(chat), "mid": mid, "parts": {}, "at": 1000 + mid, "bot": ""}
                    for mid in range(30)}
            with self.subTest(limited_at=limited_at), TemporaryDirectory() as tmp, server.patched(), \
                    patch.object(calc, "AMOUNTS_FILE", Path(tmp) / "amounts"), patch.object(calc, "_AMOUNTS", {}), \
                    patch.object(calc, "_TIPS", tips), patch.object(calc, "_current_tip", return_value=True), \
                    patch.object(calc, "render", return_value=MARK), patch.object(calc.time, "time", return_value=2000), \
                    self.assertLogs("surebet") as logs:
                calc.apply_amount(MARK, chat, 10, first_mid=3, background=False)
                self.assertEqual(server.calls, limited_at)
                calc.apply_amount(MARK, chat, 20, first_mid=4, background=False)
                calc._api(MARK, "sendMessage", chat_id=chat, text=MARK)
                self.assertEqual(server.calls, limited_at)
                self.assertTrue(calc._api(MARK, "sendMessage", chat_id=chat + 100, text=MARK).ok)
                server.clock += 45
                calc.apply_amount(MARK, chat, 30, first_mid=3, background=False)
                self.assertEqual(server.calls, limited_at + 1 + 1 + calc.REWRITE_MAX_COUNT)
                self.assertEqual(server.violations, 0)
            self.assert_clean(logs)

    def test_calc_batch_waits_out_short_windows(self):
        server, chat = RateLimitedServer(3, 15, repeat=True), 9010
        tips = {f"{chat}:{mid}": {"chat": str(chat), "mid": mid, "parts": {}, "at": 1000 + mid, "bot": ""}
                for mid in range(9)}
        with TemporaryDirectory() as tmp, server.patched(), \
                patch.object(calc, "AMOUNTS_FILE", Path(tmp) / "amounts"), patch.object(calc, "_AMOUNTS", {}), \
                patch.object(calc, "_TIPS", tips), patch.object(calc, "_current_tip", return_value=True), \
                patch.object(calc, "render", return_value=MARK), patch.object(calc.time, "time", return_value=2000), \
                self.assertLogs("surebet") as logs:
            calc.apply_amount(MARK, chat, 10, first_mid=3, background=False)
        self.assertEqual((server.accepted, server.violations), (9, 0))
        self.assert_clean(logs)

    def test_retry_window_is_shared_between_notifier_instances_and_calculator(self):
        server, chat = RateLimitedServer(1, 45), "9020"
        with server.patched(), patch("surebet.config.TELEGRAM_TOKEN", MARK), \
                patch("surebet.config.TELEGRAM_VKLAD", False), patch("surebet.config.ALERT_CHAT_IDS", [chat]), \
                patch("surebet.config.TELEGRAM_INFO_CHAT_ID", chat), self.assertLogs("surebet") as logs:
            for _ in range(3):
                alerts._deliver(MARK)
            self.assertFalse(info_channel._send(MARK))
            self.assertFalse(notifier.TelegramNotifier(MARK, chat).edit(17, MARK))
            self.assertIsNone(calc._api(MARK, "sendMessage", chat_id=int(chat), text=MARK))
            self.assertEqual((server.calls, server.violations), (1, 0))
            self.assertTrue(notifier.TelegramNotifier(MARK, "9021").send(MARK))     # iný chat
            self.assertTrue(notifier.TelegramNotifier("other", chat).send(MARK))    # iný bot
            server.clock += 45
            self.assertTrue(info_channel._send(MARK))
        self.assert_clean(logs)

    def test_new_notifier_waits_only_for_rest_of_short_window(self):
        server, chat = RateLimitedServer(1, 20), 9030
        with server.patched(), self.assertLogs("surebet") as logs:
            self.assertEqual(calc._api(MARK, "sendMessage", chat_id=chat, text=MARK).status_code, 429)
            server.clock += 5
            sender = notifier.TelegramNotifier(MARK, str(chat))
            sender.calc_button = False
            self.assertTrue(sender.send(MARK))
        self.assertEqual((server.slept, server.violations), ([15], 0))
        self.assert_clean(logs)

    def run_in_thread(self, target):
        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        thread.join(10)
        self.assertFalse(thread.is_alive())

    def test_window_opened_during_permission_check_blocks_first_post(self):
        """Iná inštancia dostane HTTP 429, kým prvé odoslanie overuje platnosť tipu."""
        for delay, still_allowed, expected in ((45, True, False), (20, True, 17), (20, False, False)):
            server, checks = RateLimitedServer(1, delay), []

            def allowed():
                checks.append(server.clock)
                if len(checks) > 1:
                    return still_allowed
                self.run_in_thread(lambda: calc._api(MARK, "sendMessage", chat_id=9040, text=MARK))
                return True

            notifier._RETRY_AT.clear()
            sender = notifier.TelegramNotifier(MARK, "9040")
            sender.calc_button = False
            with self.subTest(delay=delay, still_allowed=still_allowed), server.patched(), \
                    self.assertLogs("surebet") as logs:
                self.assertEqual(notifier.send_checked(sender, MARK, allowed), expected)
                self.assertEqual((server.violations, server.calls), (0, 2 if expected else 1))
                self.assertEqual(checks, [1000] if delay == 45 else [1000, 1020])
            self.assert_clean(logs)

    def test_concurrent_send_waits_for_result_and_rechecks_permission(self):
        """Druhá inštancia nesmie odoslať, kým prvá nemá odpoveď; potom znova overí okno aj platnosť."""
        for status in (429, 200):
            server, checked, results = RateLimitedServer(1 if status == 429 else 99, 45), threading.Event(), []
            fresh = [True]
            first, second = (notifier.TelegramNotifier(MARK, "9041") for _ in range(2))
            first.calc_button = second.calc_button = False

            def allowed():
                current = fresh[0]
                checked.set()
                return current

            other = threading.Thread(target=lambda: results.append(notifier.send_checked(second, MARK, allowed)), daemon=True)
            answer = server.post

            def post(url, json=None, timeout=None):
                if not other.ident:
                    other.start()
                    self.assertTrue(checked.wait(10))
                    fresh[0] = False
                return answer(url, json, timeout)

            server.post = post
            notifier._RETRY_AT.clear()
            with self.subTest(status=status), server.patched(), self.assertLogs("surebet") as logs:
                notifier.log.warning("začiatok")
                self.assertEqual(first.send(MARK), 17 if status == 200 else False)
                other.join(10)
                self.assertFalse(other.is_alive())
                self.assertEqual((results, server.calls, server.violations), ([False], 1, 0))
            self.assert_clean(logs)

    def test_temporary_message_is_deleted_after_retry_window(self):
        """Čakanie po HTTP 429 mazanie odloží, aj keď limit spôsobí samotné mazanie."""
        for limited_by_other in (True, False):
            server = RateLimitedServer(2, 45)
            notifier._RETRY_AT.clear()
            with self.subTest(limited_by_other=limited_by_other), server.patched(), \
                    patch.object(calc.threading, "Timer") as timer, self.assertLogs("surebet") as logs:
                calc._temp(MARK, -9050, MARK)
                (ttl, delete), _ = timer.call_args
                self.assertEqual(ttl, calc.TEMP_MSG_SEC)
                if limited_by_other:
                    self.assertEqual(calc._api(MARK, "sendMessage", chat_id=-9050, text=MARK).status_code, 429)
                delete()
                self.assertEqual(server.methods, ["sendMessage", "deleteMessage"])
                self.assertEqual((server.slept, server.violations), ([45], 0))
            self.assert_clean(logs)

    def test_deferred_delete_is_bounded(self):
        for delay, posts in ((0, 10), (10 ** 6, 1)):
            server = RateLimitedServer(99, delay)
            notifier._RETRY_AT.clear()
            with self.subTest(delay=delay), server.patched(), patch.object(calc.threading, "Timer") as timer, \
                    self.assertLogs("surebet") as logs:
                calc._temp(MARK, -9051, MARK)
                server.limited_at, server.repeat = 1, True
                timer.call_args.args[1]()
                self.assertEqual((server.calls, server.slept, server.violations), (1 + posts, [], 0))
            self.assert_clean(logs)

    def test_group_answer_cleanup_is_deferred(self):
        server, chat = RateLimitedServer(1, 45), -9052
        prompt = {"message_id": 90, "text": "✍️ napíš sumu vkladu", "from": {"is_bot": True}}
        update = {"message": {"message_id": 91, "text": "250", "chat": {"id": chat}, "from": {"id": 5},
                              "reply_to_message": prompt}}
        with TemporaryDirectory() as tmp, server.patched(), patch.object(calc, "AMOUNTS_FILE", Path(tmp) / "amounts"), \
                patch.object(calc, "_AMOUNTS", {}), patch.object(calc, "_TIPS", {"tip": {"chat": str(chat)}}), \
                patch.object(calc.threading, "Timer") as timer, self.assertLogs("surebet") as logs:
            calc._api(MARK, "sendMessage", chat_id=chat, text=MARK)
            calc.handle_update(MARK, update)
            self.assertEqual((server.calls, server.slept), (1, []))   # obsluha kliknutí nečaká
            for call in timer.call_args_list:
                call.args[1]()
            self.assertEqual(server.methods, ["deleteMessage", "deleteMessage"])
            self.assertEqual((server.slept, server.violations), ([45], 0))
        self.assert_clean(logs)

    def test_group_stakes_are_revalidated_after_concurrent_delete(self):
        """Tip platí v t0, vyprší v t3, súbežné mazanie uvoľní chat v t6: vklady sa už nesmú odoslať."""
        chat, stakes = -9053, "stakes-body"
        prompt = {"message_id": 90, "text": "✍️ napíš sumu vkladu", "from": {"is_bot": True},
                  "reply_to_message": {"message_id": 11}}
        update = {"message": {"message_id": 91, "text": "250", "chat": {"id": chat}, "from": {"id": 5},
                              "reply_to_message": prompt}}
        for expires in (1003, 2000):
            server, holding, validated = RateLimitedServer(99, 0), threading.Event(), threading.Event()
            answer, checks, sent, threads = server.post, [], [], []

            def current(_tip):
                valid = server.clock < expires
                checks.append(valid)
                if len(checks) == 2:              # druhé overenie v t0; mazanie ešte drží chat
                    validated.set()
                return valid

            def post(url, json=None, timeout=None):
                if url.endswith("/deleteMessage") and not holding.is_set():
                    holding.set()
                    self.assertTrue(validated.wait(10))
                    server.clock = 1006
                elif url.endswith("/sendMessage"):
                    sent.append(json["text"])
                return answer(url, json, timeout)

            def timer(delay, run):
                def start():
                    if not delay:
                        threads.append(threading.Thread(target=run, daemon=True))
                        threads[-1].start()
                        self.assertTrue(holding.wait(10))
                return Mock(start=start)

            server.post = post
            notifier._RETRY_AT.clear()
            with self.subTest(expires=expires), TemporaryDirectory() as tmp, server.patched(), \
                    patch.object(calc, "AMOUNTS_FILE", Path(tmp) / "amounts"), patch.object(calc, "_AMOUNTS", {}), \
                    patch.object(calc, "_TIPS", {f"{chat}:11": {"chat": str(chat), "mid": 11, "parts": {}}}), \
                    patch.object(calc, "_current_tip", current), patch.object(calc, "stakes_text", return_value=stakes), \
                    patch.object(calc.threading, "Timer", timer):
                calc.handle_update(MARK, update)
                for thread in threads:
                    thread.join(10)
                    self.assertFalse(thread.is_alive())
                self.assertEqual(len(sent), 1)
                self.assertEqual(sent[0] == stakes, expires == 2000)
                self.assertEqual("uložený" in sent[0], expires == 1003)
                self.assertEqual(server.methods.count("deleteMessage"), 2)

    def test_button_cleanup_keeps_record_when_limited(self):
        """Čakanie otvorené súbežným odoslaním ani opakované HTTP 429 nesmú zahodiť neupravený tip."""
        chat, wait_until = -9054, notifier._wait_until
        for concurrent in (True, False):
            server, opened = RateLimitedServer(1, 75 if concurrent else 5, repeat=True), []

            def race(key, limit):
                ready = wait_until(key, limit)
                if concurrent and not opened:
                    opened.append(True)
                    self.run_in_thread(lambda: calc._api(MARK, "sendMessage", chat_id=chat, text=MARK))
                return ready

            notifier._RETRY_AT.clear()
            with self.subTest(concurrent=concurrent), TemporaryDirectory() as tmp, server.patched(), \
                    patch.object(calc, "TIPS_FILE", Path(tmp) / "tips"), patch.object(calc, "OLD_V1_TIPS", Path(tmp) / "old"), \
                    patch.object(calc, "CLEANUP_FLAG", Path(tmp) / "flag"), patch.object(calc, "_TIPS", None), \
                    patch.object(notifier, "_wait_until", race), self.assertLogs("surebet") as logs:
                calc.register(chat, 21, {})
                calc._cleanup_once([MARK], before=float("inf"))
                self.assertFalse(calc.CLEANUP_FLAG.exists())
                self.assertIn(f"{chat}:21", calc._TIPS)
                self.assertIn(f"{chat}:21", calc._load_tips())
                self.assertEqual((server.calls, server.accepted, server.violations), (1 if concurrent else 2, 0, 0))
            self.assert_clean(logs)

    def test_delete_lock_wait_stays_within_deadline(self):
        server, key = RateLimitedServer(99, 0), notifier._retry_key(MARK, -9055)

        class BusyLock:
            def acquire(self, timeout):
                server.clock += min(timeout, 47 * 3600)
                notifier._RETRY_AT[key] = server.clock + 60
                return True

            def release(self):
                pass

        gate = notifier._SendGate()
        gate.lock = BusyLock()
        with server.patched(), patch.dict(notifier._SEND_GATES, {key: gate}, clear=True), self.assertLogs("surebet") as logs:
            calc._delete(MARK, -9055, 17, background=False)
        self.assertLessEqual(server.clock, 1000 + calc.DELETE_MAX_SEC)
        self.assertEqual(server.calls, 0)
        self.assert_clean(logs)

    def test_deferred_deletes_share_one_waiting_thread(self):
        server, chat, slept = RateLimitedServer(1, 45), -9056, []
        with server.patched(), patch.object(calc.threading, "Timer") as timer, self.assertLogs("surebet") as logs:
            calc._api(MARK, "sendMessage", chat_id=chat, text=MARK)
            for mid in range(20):
                calc._delete(MARK, chat, mid)
            first, *others = [call.args[1] for call in timer.call_args_list]

            def sleep(seconds):
                slept.append(seconds)
                if len(slept) == 1:
                    for run in others:
                        self.run_in_thread(run)
                    self.assertEqual(server.methods, [])
                server.sleep(seconds)

            with patch.object(notifier.time, "sleep", sleep):
                first()
        self.assertEqual((slept, server.violations), ([45], 0))
        self.assertEqual(server.methods, ["deleteMessage"] * 20)
        self.assert_clean(logs)

    def test_send_gates_are_released_with_last_sender(self):
        server = RateLimitedServer(99999, 0)
        with server.patched(), patch.dict(notifier._SEND_GATES, clear=True):
            for chat in range(100):
                self.assertTrue(calc._api(MARK, "sendMessage", chat_id=chat, text=MARK).ok)
            self.assertEqual(len(notifier._SEND_GATES), 0)

    def test_callback_and_unauthorized_verdict(self):
        cb = {"from": {"id": MARK}, "message": {"chat": {"id": MARK}}, "data": MARK}
        with patch.object(calc, "_api"), patch.object(calc, "_tip", return_value=None), \
                patch.object(calc, "_review_parse", return_value=("item", "same")), \
                patch("surebet.review.allowed_chat", return_value=False), self.assertLogs(calc.log) as logs:
            calc.handle_update(MARK, {"callback_query": cb}, background=False)
        self.assert_clean(logs)
        self.assertEqual([r.levelname for r in logs.records], ["WARNING", "INFO"])

    def test_calc_failures_do_not_log_tracebacks_or_paths(self):
        with TemporaryDirectory() as tmp, self.assertLogs(calc.log, "ERROR") as logs:
            calc._atomic(Path(tmp) / MARK / "missing", b"")
            with patch.object(calc, "_current_tip", side_effect=ValueError(MARK)):
                self.assertFalse(calc._edit(MARK, {"mid": MARK}, 1))
            with patch.object(calc, "handle_update", side_effect=RuntimeError(MARK)):
                calc._safe_handle(MARK, {})
            with patch.object(calc, "CLEANUP_FLAG", Path(tmp) / "flag"), \
                    patch.object(calc, "strip_old_buttons", side_effect=RuntimeError(MARK)):
                calc._cleanup_once([], 0)
        self.assert_clean(logs)
        self.assertEqual(len(logs.records), 4)
        for line, category in zip(logs.output, ("FileNotFoundError", "ValueError", "RuntimeError", "RuntimeError")):
            self.assertIn(category, line)

    def test_alerts_missing_and_failing_target(self):
        target = Mock(chat_id=MARK)
        target.send.side_effect = RuntimeError(MARK)
        delivered = []
        other = Mock(send=delivered.append)
        with patch.object(alerts, "_targets", side_effect=[[], [target, other]]), \
                self.assertLogs("surebet.alerts") as logs:
            alerts._deliver(MARK)
            alerts._deliver(MARK)
        self.assert_clean(logs)
        self.assertEqual(len(logs.records), 2)
        self.assertIn("RuntimeError", logs.output[1])
        self.assertEqual(delivered, [MARK])

    def test_odds_api_http_error_keeps_status_only(self):
        api = TheOddsAPI(MARK, ["soccer"])
        denied = requests.Response()
        denied.status_code = 401
        denied.url = f"https://{MARK}/odds?apiKey={MARK}"
        with patch.object(api.session, "get", return_value=denied), \
                self.assertLogs("surebet.providers.the_odds_api") as logs:
            self.assertEqual(api.fetch(), [])
        self.assert_clean(logs)
        self.assertTrue(any("HTTPError" in line and "HTTP 401" in line for line in logs.output))

    def test_odds_api_no_response_does_not_break_next_sport(self):
        api = TheOddsAPI(MARK, ["soccer", "tennis"])
        empty = Mock(headers={})
        empty.json.return_value = []
        with patch.object(api.session, "get", side_effect=[requests.Timeout(MARK), empty]) as get, \
                self.assertLogs("surebet.providers.the_odds_api", "WARNING") as logs:
            self.assertEqual(api.fetch(), [])
        self.assert_clean(logs)
        self.assertTrue(any("Timeout" in line and "HTTP –" in line for line in logs.output))
        self.assertEqual(get.call_count, 2)

    def test_odds_api_public_sport_distinguishes_failures(self):
        api = TheOddsAPI(MARK, ["soccer_epl", "soccer_germany_bundesliga"])
        with patch.object(api.session, "get", side_effect=[transport_error(), transport_error()]), \
                self.assertLogs("surebet.providers.the_odds_api", "WARNING") as logs:
            self.assertEqual(api.fetch(), [])
        self.assert_clean(logs)
        self.assertIn("soccer_epl", logs.output[0])
        self.assertIn("soccer_germany_bundesliga", logs.output[1])
        self.assertTrue(all("ConnectionError" in line for line in logs.output))

    def test_odds_api_unknown_key_and_header_are_private_even_on_success(self):
        api = TheOddsAPI(MARK, [f"soccer_epl_{MARK}", "soccer_unlisted"])
        for header in (MARK, None):
            ok = Mock(headers={"x-requests-remaining": header})
            ok.json.return_value = [{"id": "event", "sport_key": "soccer_epl", "home_team": "A", "away_team": "B",
                                     "commence_time": "2030-01-01T18:00:00Z"}]
            with self.subTest(missing=header is None), \
                    patch.object(api.session, "get", side_effect=[transport_error(), ok]), \
                    self.assertLogs("surebet.providers.the_odds_api") as logs:
                self.assertEqual([event.id for event in api.fetch()], ["event"])
                self.assert_clean(logs)
                self.assertFalse(any("soccer_" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
