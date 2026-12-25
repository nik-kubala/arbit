"""Offline regresie pre operátorskú konfiguráciu proxy a obnovu MonacoBetSK."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from .ingestion.transport import proxy


class CollectorProxyTests(unittest.TestCase):
    def test_api_hides_local_paths_and_prefers_https_for_new_routes_only(self):
        response = self.store.view_all()
        self.assertNotIn(str(self.path.parent), json.dumps(response))
        self.assertEqual(self.store.view_one("monacobet")["protocol"], "https")
        self.store.save("monacobet", dict(self.route, protocol="http"))
        self.assertEqual(self.store.view_one("monacobet")["protocol"], "http")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "proxies.json"
        self.calls = []
        self.result = {"ok": True, "status": "connected", "error": None, "latency_ms": 8, "tested_at": 123}

        def probe(spec, timeout):
            self.calls.append(spec)
            return self.result

        self.store = proxy.ProxyConfigStore(self.path, probe_fn=probe)
        self.routes = {}
        proxy.register_proxy_routes(SimpleNamespace(add_post=self.routes.__setitem__,
                                                    add_get=self.routes.__setitem__), self.store)
        self.route = dict(enabled=True, protocol="https", host="hidden.invalid", port=3128,
                          username="hidden-user", password="hidden-password")

    def post(self, action, bk="nike", **fields):
        return self.routes["/api/proxies/" + action]({"bookmaker": bk, **fields}, {}, {})

    def test_masked_form_cannot_merge_after_another_save(self):
        self.store.save("nike", self.route)
        rows = self.routes["/api/proxies"]({}, {})[1]["bookmakers"]
        revision = next(row for row in rows if row["bookmaker"] == "nike").get("config_revision")
        self.assertTrue(revision)
        other = proxy.ProxyConfigStore(self.path)
        other.save("nike", dict(self.route, host="changed.invalid"))
        paths = (self.path, self.store.secrets_path)
        versions = [p.stat().st_ino for p in paths]
        for action in ("test", "save"):
            for stale in (revision, "", None):
                code, result = self.post(action, config_revision=stale, host="", port=None, password="edit")
                self.assertEqual(code, 409)
                self.assertIn("detail", result)
        self.assertFalse(self.calls)
        self.assertEqual(versions, [p.stat().st_ino for p in paths])
        current = self.store.view_one("nike")["config_revision"]
        self.assertNotEqual(revision, current)
        for action in ("test", "save"):
            self.assertEqual(self.post(action, config_revision=current, password="edit")[0], 200)
        self.assertEqual(self.calls[-1].host, "changed.invalid")
        self.assertEqual(other.resolve("nike").password, "edit")

    def test_resume_rechecks_secret_after_approval_in_collector(self):
        self.store.save("monacobet", self.route)
        stop = self.store.monaco_stop = self.path.with_name("STOP")
        stop.write_text("403")
        revision = self.store.view_one("monacobet")["revision"]
        self.assertTrue(self.store.request_resume(revision))
        collector = proxy.ProxyConfigStore(self.path)
        self.assertTrue(collector.resume_requested(stop))
        self.store.save("nike", {"enabled": False})
        self.assertTrue(collector.resume_requested(stop))
        secrets = json.loads(self.store.secrets_path.read_text())
        secrets[collector.resolve("monacobet").credentials_ref]["password"] = "changed"
        self.store.secrets_path.write_text(json.dumps(secrets))
        self.assertFalse(collector.resume_requested(stop))
        self.assertTrue(stop.exists())

    def test_resume_cannot_approve_an_unversioned_environment_secret(self):
        stop = self.store.monaco_stop = self.path.with_name("STOP")
        stop.write_text("403")
        self.store.save("monacobet", self.route)
        doc = json.loads(self.path.read_text())
        doc["bookmakers"]["monacobet"]["credentials_ref"] = "env:TEST_PROXY_FAKE"
        self.path.write_text(json.dumps(doc))
        with patch.dict("os.environ", {"TEST_PROXY_FAKE": "user:sample"}):
            row = self.store.view_one("monacobet")
            self.assertFalse(row["resume_allowed"])
            self.assertFalse(self.store.request_resume(row["revision"]))
            self.assertFalse(self.calls)

    def test_missing_stored_secret_requires_replacement_or_clear(self):
        for edit in (dict(username="replacement", password="pair"), dict(clear_credentials=True)):
            self.store.save("nike", self.route)
            self.store.secrets_path.unlink()
            original = self.path.read_bytes()
            revision = self.store.view_one("nike")["config_revision"]
            for enabled in (True, False):
                code, result = self.post("save", enabled=enabled, host="", port=None, config_revision=revision)
                self.assertEqual((code, result.get("error")), (400, "missing_proxy_secret"))
            self.assertEqual(original, self.path.read_bytes())
            self.assertFalse(self.store.secrets_path.exists())
            self.assertEqual(self.post("save", enabled=True, **edit)[0], 200)
            self.assertEqual(self.store.resolve("nike").password, edit.get("password"))

    def test_incomplete_secret_cannot_turn_into_anonymous_access(self):
        self.store.save("monacobet", self.route)
        stop = self.store.monaco_stop = self.path.with_name("STOP")
        stop.write_text("403")
        ref = self.store.resolve("monacobet").credentials_ref
        for broken in ({}, {"password": "incomplete"}, {"username": None}, {"username": 1, "password": 2}):
            self.store.secrets_path.write_text(json.dumps({ref: broken}))
            self.assertEqual(self.store.resolve("monacobet").error, "missing_proxy_secret")
            self.assertFalse(self.store.view_one("monacobet")["resume_allowed"])
            self.assertFalse(self.post("test", "monacobet")[1]["ok"])
            self.assertFalse(self.calls)
        self.assertEqual(self.post("save", "monacobet", **self.route)[0], 200)

    def test_ipv6_is_unbracketed_for_probe_and_bracketed_once_for_requests(self):
        for host in ("2001:db8::1", "[2001:db8::1]"):
            route = dict(self.route, host=host)
            self.store.save("nike", route)
            self.assertTrue(self.post("test", host="2001:db8::1")[1]["ok"])
            self.assertEqual(self.calls[-1].host, "2001:db8::1")
            for spec in (self.store.resolve("nike"), proxy.ResolvedProxy("nike", True, "https", host, 3128)):
                self.assertTrue(spec.proxy_url().endswith("[2001:db8::1]:3128"))
        for invalid in ("[2001:db8::1", "2001:db8::1]", "name:3128"):
            self.assertEqual(self.post("test", **dict(self.route, host=invalid))[0], 400)

    def test_direct_transport_keeps_exception_class_without_message(self):
        import requests
        from .ingestion.transport.http import PoliteHTTP

        client = PoliteHTTP("https://example.invalid", {}, "nike", proxy=proxy.ResolvedProxy("nike"),
                            rate_wait=lambda *_: None)
        with patch.object(client.session, "get", side_effect=requests.exceptions.SSLError("hidden.invalid")):
            self.assertEqual(client.get("/").error, "connection")
        self.assertEqual(client.last_error, "connection SSLError")
        unsafe = type("hidden.invalid", (requests.RequestException,), {})
        with patch.object(client.session, "get", side_effect=unsafe("hidden.invalid")):
            self.assertEqual(client.get("/").error, "connection")
        self.assertEqual(client.last_error, "connection RequestException")

    def test_blank_address_and_individual_credential_edits_match_save(self):
        self.store.save("nike", self.route)
        for edit, pair in [({}, ("hidden-user", "hidden-password")),
                           ({"password": "new"}, ("hidden-user", "new")),
                           ({"username": "other"}, ("other", "new")),
                           ({"clear_credentials": True}, (None, None))]:
            with self.subTest(edit=list(edit)):
                data = dict(enabled=True, host="", port=None, username=None, password="")
                data.update(edit)
                original = self.store.resolve("nike")
                self.assertEqual(self.post("test", **data)[0], 200)
                self.assertEqual(original, self.store.resolve("nike"))
                self.assertEqual(self.post("save", **data)[0], 200)
                for spec in (self.calls[-1], self.store.resolve("nike")):
                    self.assertEqual((spec.protocol, spec.host, spec.port), ("https", "hidden.invalid", 3128))
                    self.assertEqual((spec.username, spec.password), pair)

    def test_changed_route_never_inherits_a_secret(self):
        self.store.save("nike", self.route)
        for edit in (dict(host="other.invalid"), dict(port=80), dict(protocol="http")):
            for op in ("test", "save"):
                for partial in ({}, {"username": "new"}, {"password": "new"}):
                    code, response = self.post(op, enabled=True, **edit, **partial)
                    self.assertEqual(code, 400)
                    self.assertEqual(response["error"], "enter_both_credentials_or_clear")
        self.assertEqual(self.calls, [])
        for changes in (dict(username="new", password="pair"), dict(clear_credentials=True)):
            self.store.save("nike", self.route)
            for op in ("test", "save"):
                self.assertEqual(self.post(op, enabled=True, host="other.invalid", **changes)[0], 200)
            for spec in (self.calls[-1], self.store.resolve("nike")):
                self.assertEqual(spec.host, "other.invalid")
                self.assertEqual((spec.username, spec.password), (changes.get("username"), changes.get("password")))

    def test_unchecked_test_only_probes_proxy_and_keeps_disabled_route(self):
        self.assertFalse(self.post("test")[1]["ok"])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.post("test", **dict(self.route, enabled=False))[0], 200)
        self.assertTrue(self.calls[-1].enabled)
        self.assertFalse(self.path.exists())
        self.store.save("nike", self.route)
        self.store.save("nike", {"enabled": False})
        self.assertTrue(self.post("test", enabled=False, host="", port=None)[1]["ok"])
        self.assertTrue(self.calls[-1].enabled)
        self.assertTrue(self.post("test")[1]["ok"])
        self.assertFalse(self.store.resolve("nike").enabled)

    def test_unchanged_form_persists_success_and_failure_only_for_enabled_route(self):
        row = self.store.save("nike", self.route)
        form = dict(enabled=True, config_revision=row["config_revision"], protocol="https",
                    host="", port=None, username=None)
        self.assertTrue(self.post("test", **form)[1]["ok"])
        reload = proxy.ProxyConfigStore(self.path)
        self.assertTrue(reload.view_one("nike")["last_test"]["ok"])
        self.result = dict(ok=False, status="unreachable", error="proxy_timeout", tested_at=456)
        for edit in (dict(enabled=False), dict(protocol="http", clear_credentials=True),
                     dict(clear_credentials=True), dict(password="temporary")):
            self.assertFalse(self.post("test", **dict(form, **edit))[1]["ok"])
            self.assertTrue(self.calls[-1].enabled)
            self.assertTrue(reload.view_one("nike")["last_test"]["ok"])
        self.post("test", **dict(form, **self.route))
        self.assertEqual(reload.view_one("nike")["last_test"]["error"], "proxy_timeout")
        self.assertEqual(reload.resolve("nike").password, self.route["password"])
        self.store.save("nike", {"enabled": False})
        self.post("test", **self.route)
        self.assertIsNone(reload.view_one("nike")["last_test"])

    def test_credentials_only_preview_does_not_update_history(self):
        self.store.save("nike", self.route)
        self.assertTrue(self.post("test", password="temporary")[1]["ok"])
        self.assertEqual(self.calls[-1].password, "temporary")
        self.assertIsNone(self.store.view_one("nike")["last_test"])
        self.post("test")
        self.assertTrue(self.store.view_one("nike")["last_test"]["ok"])
        self.store.save("nike", dict(self.route, password="changed"))
        self.assertIsNone(self.store.view_one("nike")["last_test"])

    def test_config_probe_exceptions_and_legacy_history_are_private(self):
        self.store.save("nike", self.route)
        spec = self.store.resolve("nike")
        marker = "hidden-legacy"
        self.result = {"ok": False, "error": marker, "status": marker, "detail": marker,
                       "debug": marker, "effective_route": marker, "tested_at": marker, "latency_ms": marker}
        doc = json.loads(self.path.read_text())
        doc["bookmakers"]["nike"].update(last_test=self.result, updated_at=marker)
        self.path.write_text(json.dumps(doc))
        invalid = proxy.ResolvedProxy("nike", True, marker, marker, 3128, error="missing_proxy_secret:" + marker)
        outputs = [spec, spec.public_dict(), invalid, self.store.view_all(),
                   self.post("test"), self.post("save", enabled=True, protocol=marker),
                   proxy.redact_proxy_text("ProxyError: connection to hidden.invalid:3128 failed")]
        with patch.object(self.store, "_probe_fn", side_effect=OSError(marker)):
            outputs.append(self.post("test"))
        self.assertNotIn("hidden", repr(outputs))
        self.assertNotIn(spec.credentials_ref, repr(outputs))
        self.assertIsNone(spec.public_dict()["port"])
        self.assertNotIn(marker, str(json.loads(self.path.read_text())["bookmakers"]["nike"]["last_test"]))

    def test_malformed_success_cannot_authorize_resume(self):
        self.store.save("monacobet", self.route)
        self.store.monaco_stop = self.path.with_name("STOP")
        self.store.monaco_stop.write_text("403")
        revision = self.store.view_one("monacobet")["revision"]
        for result in ({"ok": True, "status": "direct"}, {"ok": True, "status": "connected", "error": "bad"},
                       {"ok": True, "status": "unknown"}, None):
            self.result = result
            code, _ = self.post("resume", "monacobet", confirmed=True, revision=revision)
            self.assertNotEqual(code, 200)
            self.assertFalse(self.store.resume_requested(self.store.monaco_stop))

    def test_only_allowlisted_probe_errors_and_safe_legacy_407_survive(self):
        self.store.save("nike", self.route)
        for error in ("proxy_dns_error", "proxy_tcp_unreachable", "proxy_timeout", "proxy_tls_error",
                      "proxy_service_unavailable", "proxy_auth_required_407"):
            self.result.update(ok=False, status="unreachable", error=error, detail="hidden")
            result = self.post("test")[1]["test"]
            self.assertEqual(result["error"], error)
            self.assertTrue(result["detail"])
            self.assertNotIn("hidden", str(result))
        self.result.update(error="proxy_or_stop_changed")
        self.assertEqual(self.post("test")[1]["test"]["error"], "proxy_error")
        doc = json.loads(self.path.read_text())
        doc["bookmakers"]["nike"]["last_test"] = {
            "ok": False, "error": "OSError: proxy_auth_required_407 hidden", "detail": "hidden",
        }
        self.path.write_text(json.dumps(doc))
        legacy = self.store.view_one("nike")["last_test"]
        self.assertIn("407", legacy["detail"])
        self.assertNotIn("hidden", str(legacy))

    def test_saved_probe_cannot_stamp_a_changed_configuration(self):
        self.store.save("monacobet", self.route)
        stop = self.store.monaco_stop = self.path.with_name("STOP")
        stop.write_text("403")
        revision = self.store.view_one("monacobet")["revision"]

        def reconfigure(*_):
            self.store.save("monacobet", dict(self.route, password="changed"))
            return self.result

        self.store._probe_fn = reconfigure
        code, result = self.post("resume", "monacobet", confirmed=True, revision=revision)
        self.assertEqual((code, result["error"]), (409, "proxy_or_stop_changed"))
        self.assertFalse(self.store.resume_requested(stop))
        self.post("test", "monacobet")
        self.assertIsNone(self.store.view_one("monacobet")["last_test"])

    def test_resume_distinguishes_407_from_stale_revision(self):
        self.store.save("monacobet", self.route)
        stop = self.store.monaco_stop = self.path.with_name("STOP")
        stop.write_text("403")
        revision = self.store.view_one("monacobet")["revision"]
        for fields in ({"confirmed": True}, {"revision": revision}, {"confirmed": True, "revision": "old"}):
            self.assertNotEqual(self.post("resume", "monacobet", **fields)[0], 200)
        self.assertEqual(self.calls, [])
        self.result.update(ok=False, status="unreachable", error="proxy_auth_required_407", detail="hidden")
        code, result = self.post("resume", "monacobet", confirmed=True, revision=revision)
        self.assertEqual(code, 409)
        self.assertIn("407", result["error"])
        self.assertIn("407", result["detail"])
        self.assertNotIn("hidden", str(result))
        self.assertFalse(self.store.resume_requested(stop))

        def race(*_):
            stop.write_text("new STOP")
            return {"ok": True, "status": "connected"}

        self.store._probe_fn = race
        code, result = self.post("resume", "monacobet", confirmed=True, revision=revision)
        self.assertEqual((code, result["error"]), (409, "proxy_or_stop_changed"))
        self.assertFalse(self.store.resume_requested(stop))

    def test_missing_driver_only_blocks_socks(self):
        with patch.object(proxy, "socks_available", return_value=False):
            for protocol in ("socks5", "socks5h"):
                result = self.post("test", **dict(self.route, protocol=protocol))[1]
                self.assertFalse(result["ok"])
                self.assertIn("socks", result["test"]["error"])
            self.assertFalse(self.calls)
            self.assertTrue(self.post("test", **self.route)[1]["ok"])

    def test_unrepresentable_credentials_refused_before_test_or_save(self):
        for protocol, username in (("http", "účet"), ("https", "účet"), ("socks5", "é" * 128)):
            for action in ("test", "save"):
                code, response = self.post(action, **dict(self.route, protocol=protocol, username=username))
                self.assertEqual(code, 400)
                self.assertNotIn(username, json.dumps(response, ensure_ascii=False))
        self.assertFalse(self.calls)
        self.assertFalse(self.path.exists())
