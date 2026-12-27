"""Offline Chrome route contract: temporary files and loopback TCP only."""
import contextlib
import errno
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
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

    def test_installed_scripts_find_sibling_current_without_pythonpath(self):
        root = self.path.parent
        bin_dir = root / "readonly-pilot" / "bin"
        bin_dir.mkdir(parents=True)
        (root / "current").symlink_to(PILOT.parents[2], target_is_directory=True)
        cwd = root / "unrelated"
        cwd.mkdir()
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        for name in ("vnc-login-profile", "phaseb-session-probe"):
            with self.subTest(script=name):
                script = shutil.copy2(PILOT / "bin" / name, bin_dir)
                result = subprocess.run([sys.executable, script, "--help"], cwd=cwd, env=env,
                                        capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)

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

    def test_writer_accepts_read_induced_atime_change(self):
        # Make the first read eligible to refresh atime on relatime filesystems.
        mtime = self.path.stat().st_mtime_ns
        os.utime(self.path, ns=(mtime - 86_400_000_000_000, mtime))
        self.commit(self.path, os.getuid(), self.stamp(), {"Synottip": ROUTE})
        self.assertEqual(json.loads(self.path.read_text())["Synottip"], ROUTE)

    def test_writer_refuses_symlink_before_reading(self):
        link = self.path.with_suffix(".link")
        link.symlink_to(self.path)
        with self.assertRaises(OSError) as exc:
            self.commit(link, os.getuid(), self.stamp(), {"Synottip": ROUTE})
        self.assertEqual(exc.exception.errno, errno.ELOOP)
        self.assertTrue(link.is_symlink())

    def test_writer_rejects_changes_between_read_and_replace(self):
        loads = json.loads
        for change in ("replace", "symlink", "chmod", "link", "rewrite", "mtime_ns"):
            with self.subTest(change=change):
                path = self.path.with_name(change)
                path.write_bytes(b"{}")
                path.chmod(0o600)
                st = path.stat()
                other = path.with_suffix(".other")

                def concurrent_change(*args, **kwargs):
                    config = loads(*args, **kwargs)
                    if change == "replace":
                        other.write_bytes(b"{}")
                        other.chmod(0o600)
                        other.replace(path)
                    elif change == "symlink":
                        path.rename(other)
                        path.symlink_to(other)
                    elif change == "chmod":
                        path.chmod(0o400)
                    elif change == "link":
                        other.hardlink_to(path)
                    elif change == "rewrite":
                        path.write_bytes(b"[]")
                    else:
                        # Change one nanosecond without crossing a whole second.
                        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns ^ 1))
                    return config

                with patch.object(json, "loads", side_effect=concurrent_change) as read:
                    with self.assertRaises(ValueError):
                        self.commit(path, os.getuid(), [st.st_ino, st.st_ctime_ns], {"Synottip": ROUTE})
                    read.assert_called_once()
                self.assertEqual(path.read_bytes(), b"[]" if change == "rewrite" else b"{}")
                self.assertEqual(path.is_symlink(), change == "symlink")

    def test_writer_rejects_bad_batch_without_replacing_file(self):
        for i, change in enumerate([
            {"monacobet": ROUTE}, {"default": ROUTE}, {"UnknownSK": ROUTE},
            {"TipsportSK": {"mode": "direct"}}, {"NikeSK": {"mode": "direct"}},
            {"TipsportSK": dict(ROUTE, mode="direct")}, {"fortuna": dict(ROUTE, scheme="direct")},
            {"fortuna": dict(ROUTE, port=True)}, {"fortuna": dict(ROUTE, host="127.0.0.1")},
            {"fortuna": dict(ROUTE, host="fec0::1")}, {"fortuna": dict(ROUTE, host="::ffff:8.8.8.8")},
            {"fortuna": dict(ROUTE, username="")}, {"fortuna": dict(ROUTE, password=None)},
            {"fortuna": dict(ROUTE, scheme="socks5", password="é" * 128)},
        ]):
            with self.subTest(case=i):
                stamp = self.stamp()
                with self.assertRaises(ValueError):
                    self.commit(self.path, os.getuid(), stamp, {"fortuna": dict(ROUTE, port=8080), **change})
                self.assertEqual(self.stamp(), stamp)

    def test_writer_rejects_colliding_aliases_before_atomic_replace(self):
        for alias, book in [("fortuna", "FortunaSK"), (" Niké-SK ", "NikeSK"),
                            ("eTipos", "Tipos"), ("synot tip SK", "Synottip"),
                            ("Stake_com", "Stake"), ("tipsport", "TipsportSK")]:
            with self.subTest(alias=alias):
                entry = {"mode": "direct"} if book == "TipsportSK" else ROUTE
                self.path.write_text(json.dumps({alias: entry}))
                stamp = self.stamp()
                with self.assertRaises(ValueError):
                    self.commit(self.path, os.getuid(), stamp, {book: ROUTE})
                self.assertEqual(self.stamp(), stamp)
                self.assertEqual(json.loads(self.path.read_text()), {alias: entry})

        for content in ('{"NikeSK": {}, "nike": {}}', '{"NikeSK": {}, "NikeSK": {}}'):
            with self.subTest(existing=content):
                self.path.write_text(content)
                stamp = self.stamp()
                with self.assertRaises(ValueError):
                    self.commit(self.path, os.getuid(), stamp, {"NikeSK": ROUTE})
                self.assertEqual(self.stamp(), stamp)

    def test_writer_can_update_any_unambiguous_session_alias(self):
        for alias in self.probe["BOOKMAKER_ALIASES"]:
            with self.subTest(alias=alias):
                self.path.write_text(json.dumps({alias: ROUTE}))
                new = dict(ROUTE, port=3129)
                self.commit(self.path, os.getuid(), self.stamp(), {alias: new})
                self.assertEqual(json.loads(self.path.read_text()), {alias: new})

    def test_invalid_proxy_fields_never_reach_cli_output(self):
        root = self.path.parent
        (root / "profiles").mkdir(mode=0o700)
        (root / "meminfo").write_text("MemTotal: 32768000 kB\nMemAvailable: 20971520 kB\n")
        (root / "psi").write_text("some avg10=1.20 avg60=1.10 avg300=1.00 total=100\n")
        (root / "passwd").write_bytes(b"12345678")
        (root / "passwd").chmod(0o600)
        args = ["--proxy-config", str(self.path)]
        pilot = [*args, "--profiles-root", str(root / "profiles"), "--meminfo", str(root / "meminfo"),
                 "--cpu-psi", str(root / "psi"), "--lock-file", str(root / "lock")]
        env = {"PHASE_B_READONLY_ONLY": "1", "PHASE_B_LIVE_EXECUTION": "0",
               "PHASE_B_RO_ENV_FILE": str(root / "absent.env")}
        marker = "sensitive-upstream.invalid"
        for case, config in enumerate((
            {"FortunaSK": dict(ROUTE, mode=marker)},
            {"FortunaSK": {**ROUTE, marker: "unexpected"}},
            {"FortunaSK": {"mode": "direct", marker: "unexpected"}},
            {marker: ROUTE},
        )):
            self.path.write_text(json.dumps(config))
            for name, main, argv, code in (
                ("probe", self.probe["main"], ["--bookmaker", "FortunaSK", *pilot], 12),
                ("vnc", self.vnc["main"], ["start", "FortunaSK", "--dry-run", "--json",
                                           "--passwd-file", str(root / "passwd"), *pilot], 12),
                ("cli", cli.main, ["--bookmaker", "FortunaSK", "--dry-run-preflight", *args], 2),
            ):
                out, err = io.StringIO(), io.StringIO()
                with self.subTest(case=case, reader=name), patch.dict(os.environ, env, clear=True), \
                        patch.object(socket, "getaddrinfo", side_effect=AssertionError("unexpected DNS")), \
                        contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    self.assertEqual(main(argv), code, err.getvalue())
                    self.assertIn("proxy", err.getvalue().lower())
                    self.assertNotIn(marker, out.getvalue() + err.getvalue())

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
                    with patch.object(socket, "getaddrinfo", side_effect=OSError(ROUTE["host"])):
                        with self.assertRaises(cli.ReadOnlyProxyConfigError) as err:
                            cli.preflight_proxy_tcp(route)
                    self.assertNotIn(ROUTE["host"], str(err.exception))

    def test_socks5_rejects_incomplete_oversized_local_or_ambiguous_routes(self):
        route = dict(ROUTE, scheme="socks5")
        for bad in (dict(route, password=""), dict(route, username="ü" * 128),
                    dict(route, type="http"), dict(route, host="localhost"), dict(route, mode="direct"),
                    dict(scheme="socks5", url="http://" + "user:p@upstream.invalid:3128"),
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

    def test_preflights_validate_every_dns_result_before_any_tcp(self):
        self.path.write_text(json.dumps({"FortunaSK": ROUTE}))
        route = cli.load_and_validate_proxy_route(self.path, "FortunaSK")
        public = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 3128))
        for ip in ("127.0.0.1", "172.16.0.1", "224.0.0.1", "fec0::1", "ff02::1", "::ffff:8.8.8.8"):
            family = socket.AF_INET6 if ":" in ip else socket.AF_INET
            blocked = (family, socket.SOCK_STREAM, 6, "", (ip, 3128))
            for name, load, failure in (
                ("probe", lambda: self.probe["_load_and_verify_proxy_route"](str(self.path), "FortunaSK"),
                 self.probe["SessionProbeFailure"]),
                ("vnc", lambda: self.vnc["load_and_verify_proxy_route"](str(self.path), "FortunaSK"),
                 self.vnc["VncLoginFailure"]),
                ("cli", lambda: cli.preflight_proxy_tcp(route), cli.ReadOnlyProxyConfigError),
            ):
                with self.subTest(reader=name, ip=ip), \
                        patch.object(socket, "getaddrinfo", return_value=[public, blocked]), \
                        patch.object(socket.socket, "connect", side_effect=OSError) as dial:
                    with self.assertRaises(failure):
                        load()
                    dial.assert_not_called()

    def test_registered_config_entry_does_not_prevent_other_slots_loading(self):
        from surebet import bookmaker_registry as registry
        self.path.write_text(json.dumps({"FortunaSK": ROUTE, "DemoSK": ROUTE}))
        with patch.object(registry, "SESSION_BOOKS", (*registry.SESSION_BOOKS, "DemoSK")), \
                patch.object(socket, "getaddrinfo", return_value=[
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 3128))]), \
                patch.object(socket.socket, "connect"):
            self.assertEqual(self.probe["_load_and_verify_proxy_route"](str(self.path), "FortunaSK"), ROUTE)
            self.assertEqual(self.vnc["load_and_verify_proxy_route"](str(self.path), "FortunaSK")[0], ROUTE)
            self.assertEqual(cli.load_and_validate_proxy_route(self.path, "FortunaSK").scheme, "https")
            with self.assertRaises(cli.ReadOnlyProxyConfigError):
                cli.load_and_validate_proxy_route(self.path, "DemoSK")

    def test_slow_dns_is_bounded_for_manual_preflights(self):
        route = cli.load_and_validate_proxy_route(self.path, "FortunaSK")
        for load, failure in (
            (lambda: self.vnc["load_and_verify_proxy_route"](str(self.path), "FortunaSK", tcp_timeout_sec=.05),
             self.vnc["VncLoginFailure"]),
            (lambda: cli.preflight_proxy_tcp(route, timeout_s=.05), cli.ReadOnlyProxyConfigError),
        ):
            release = threading.Event()
            def slow(*args, event=release, **kwargs):
                event.wait(1.5)
                return []
            with self.subTest(reader=failure.__name__), patch.object(socket, "getaddrinfo", side_effect=slow):
                try:
                    start = time.monotonic()
                    with self.assertRaises(failure):
                        load()
                    self.assertLess(time.monotonic() - start, .8)
                finally:
                    release.set()

    def test_preflights_dial_only_the_validated_numeric_address_once(self):
        self.path.write_text(json.dumps({"FortunaSK": ROUTE}))
        route = cli.load_and_validate_proxy_route(self.path, "FortunaSK")
        address = ("8.8.8.8", 3128)
        public = (socket.AF_INET, socket.SOCK_STREAM, 6, "", address)
        for name, load in (
            ("probe", lambda: self.probe["_load_and_verify_proxy_route"](str(self.path), "FortunaSK")),
            ("vnc", lambda: self.vnc["load_and_verify_proxy_route"](str(self.path), "FortunaSK")),
            ("cli", lambda: cli.preflight_proxy_tcp(route)),
        ):
            with self.subTest(reader=name), \
                    patch.object(socket, "getaddrinfo", side_effect=[[public]]) as lookup, \
                    patch.object(socket.socket, "connect") as dial:
                load()
                self.assertEqual(lookup.call_count, 1)
                dial.assert_called_once_with(address)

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
