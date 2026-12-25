"""Offline Chrome route contract: temporary files and loopback TCP only."""
import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from surebet.execution.readers import cli


PILOT = Path(__file__).resolve().parent
WRITER = PILOT.parent / "pilot-broker/phaseb-route-write"
ROUTE = dict(scheme="https", host="upstream.invalid", port=3128, username="user", password="p@ss")


class ChromeRouteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "proxy.json"
        self.path.write_text(json.dumps({"fortuna": ROUTE, "TipsportSK": {"mode": "direct"}}))
        self.path.chmod(0o600)
        self.commit = runpy.run_path(str(WRITER))["commit"]
        self.probe = runpy.run_path(str(PILOT / "bin/phaseb-session-probe"))
        self.vnc = runpy.run_path(str(PILOT / "bin/vnc-login-profile"))

    def stamp(self):
        st = self.path.stat()
        return [st.st_ino, st.st_ctime_ns]

    def test_isolated_writer_imports_registry_from_release_only(self):
        shadow = self.path.parent / "surebet"
        shadow.mkdir()
        (shadow / "__init__.py").write_text("raise AssertionError('unsafe import')")
        script = """
import json, os, pathlib, runpy, sys
path = pathlib.Path('proxy.json')
st = path.stat()
commit = runpy.run_path(sys.argv[1])['commit']
commit(path, os.getuid(), [st.st_ino, st.st_ctime_ns], {'Synottip': json.load(sys.stdin)})
"""
        result = subprocess.run([sys.executable, "-IB", "-c", script, str(WRITER)],
                                cwd=self.path.parent, input=json.dumps(ROUTE),
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(json.loads(self.path.read_text())["Synottip"], ROUTE)

    def test_writer_updates_existing_alias_and_adds_only_canonical_missing_book(self):
        for scheme in ("http", "socks5", "https"):
            with self.subTest(scheme=scheme):
                route = dict(ROUTE, scheme=scheme)
                stamp = self.stamp()
                self.commit(self.path, os.getuid(), stamp, {"fortuna": route, "MonacoBetSK": route})
                self.assertEqual(json.loads(self.path.read_text()),
                                 {"fortuna": route, "MonacoBetSK": route, "TipsportSK": {"mode": "direct"}})
                self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
                with self.assertRaises(ValueError):
                    self.commit(self.path, os.getuid(), stamp, {"fortuna": ROUTE})

    def test_writer_rejects_bad_batch_without_replacing_file(self):
        for i, change in enumerate([
            {"monacobet": ROUTE}, {"default": ROUTE}, {"UnknownSK": ROUTE},
            {"TipsportSK": {"mode": "direct"}}, {"NikeSK": {"mode": "direct"}},
            {"TipsportSK": dict(ROUTE, mode="direct")}, {"fortuna": dict(ROUTE, scheme="direct")},
            {"fortuna": dict(ROUTE, port=True)}, {"fortuna": dict(ROUTE, host="127.0.0.1")},
            {"fortuna": dict(ROUTE, username="")}, {"fortuna": dict(ROUTE, password=None)},
            {"fortuna": dict(ROUTE, scheme="socks5", password="é" * 128)},
        ]):
            with self.subTest(case=i):
                stamp = self.stamp()
                with self.assertRaises(ValueError):
                    self.commit(self.path, os.getuid(), stamp, {"fortuna": dict(ROUTE, port=8080), **change})
                self.assertEqual(self.stamp(), stamp)

    def test_authenticated_dict_and_url_routes_in_all_readers(self):
        for scheme in ("http", "https", "socks5"):
            expected = dict(ROUTE, scheme=scheme)
            for entry in (expected, f"{scheme}://user:p%40ss@upstream.invalid:3128"):
                with self.subTest(scheme=scheme, form=type(entry).__name__):
                    for script in (self.probe, self.vnc):
                        self.assertEqual(script["_parse_proxy_entry"](entry, "edit", allow_loopback=False), expected)
                    self.path.write_text(json.dumps({"FortunaSK": entry}))
                    route = cli.load_and_validate_proxy_route(self.path, "FortunaSK")
                    self.assertEqual(vars(route), dict(expected, bookmaker="FortunaSK"))
                    self.assertNotIn(ROUTE["host"], repr(route))
                    with patch.object(socket, "create_connection", side_effect=OSError(ROUTE["host"])):
                        with self.assertRaises(cli.ReadOnlyProxyConfigError) as err:
                            cli.preflight_proxy_tcp(route)
                    self.assertNotIn(ROUTE["host"], str(err.exception))

    def test_socks5_rejects_incomplete_oversized_local_or_ambiguous_routes(self):
        route = dict(ROUTE, scheme="socks5")
        for bad in (dict(route, password=""), dict(route, username="ü" * 128),
                    dict(route, type="http"), dict(route, host="localhost"), dict(route, mode="direct"),
                    dict(scheme="socks5", url="http://user:p@upstream.invalid:3128"),
                    "socks5://user:%ZZ@upstream.invalid:3128",
                    "socks5://user:%FF@upstream.invalid:3128", "socks5://upstream.invalid:3128"):
            for script, failure in ((self.probe, "SessionProbeFailure"), (self.vnc, "VncLoginFailure")):
                with self.subTest(parser=failure), self.assertRaises(script[failure]):
                    script["_parse_proxy_entry"](bad, "edit", allow_loopback=False)
            self.path.write_text(json.dumps({"FortunaSK": bad}))
            with self.subTest(parser="cli"), self.assertRaises(cli.ReadOnlyProxyConfigError):
                cli.load_and_validate_proxy_route(self.path, "FortunaSK")

    def test_dns_failure_does_not_echo_proxy_address_in_diagnostics(self):
        self.path.write_text(json.dumps({"FortunaSK": ROUTE}))
        with patch.object(socket, "getaddrinfo", side_effect=socket.gaierror(-2, ROUTE["host"])):
            for script, load, failure in (
                (self.probe, "_load_and_verify_proxy_route", "SessionProbeFailure"),
                (self.vnc, "load_and_verify_proxy_route", "VncLoginFailure"),
            ):
                with self.subTest(script=load):
                    with self.assertRaises(script[failure]) as err:
                        script[load](str(self.path), "FortunaSK")
                    self.assertEqual(err.exception.exit_code, 13)
                    self.assertNotIn(ROUTE["host"], str(err.exception))

    def test_socks5_preflight_checks_only_proxy_and_redacts_route(self):
        with socket.socket() as upstream:
            upstream.bind(("127.0.0.1", 0))
            upstream.listen(4)
            host, port = upstream.getsockname()
            route = dict(ROUTE, scheme="socks5", host=host, port=port)
            self.path.write_text(json.dumps({"FortunaSK": route}))
            self.assertEqual(self.probe["_load_and_verify_proxy_route"](
                str(self.path), "FortunaSK", allow_loopback=True), route)
            verified, summary = self.vnc["load_and_verify_proxy_route"](
                str(self.path), "FortunaSK", allow_loopback_proxy=True)
            self.assertEqual(verified, route)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                rc = cli.main(["--bookmaker", "FortunaSK", "--proxy-config", str(self.path),
                               "--allow-loopback-proxy-for-test", "--dry-run-preflight"],
                              env={"PHASE_B_LIVE_EXECUTION": "0", "PHASE_B_READONLY_ONLY": "1"})
            self.assertEqual(rc, 0)
            reported = json.loads(output.getvalue())["proxy_route"]
            self.assertEqual(reported["scheme"], "socks5")
            for field in ("host", "port", "username", "password"):
                self.assertNotIn(field, reported)
                self.assertNotIn(field, summary)


if __name__ == "__main__":
    unittest.main()
