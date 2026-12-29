"""Offline contract, privacy and measurements. Run from a temporary cwd."""
import concurrent.futures
import io
import json
import os
import secrets
import signal
import socket
import tempfile
import threading
import time
import tracemalloc
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from tools.profiling import capture, report


class Profiles(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.capture, self.report = capture, report

    def folded(self, data=b"run;resolve;loads 4\nrun;resolve;apply 2\nrun;loads 1\n"):
        return self.capture.folded(io.BytesIO(data), "perf", 10)

    def test_inclusive_widths_exclusive_leaves_and_no_markup(self):
        profile = self.folded(b"run;resolve;loads 4\nrun;resolve;apply 2\nrun;loads 1\n"
                              b"run;canary;<script> 1\n")
        row = self.report.publish(self.root, "gateway", profile)
        self.assertEqual(row["hotspots"], [{"label": "loads", "value": 5},
                                           {"label": "apply", "value": 2},
                                           {"label": "other", "value": 1}])
        svg = (self.root / row["svg"]).read_text()
        html = (self.root / row["html"]).read_text()
        self.assertIn(svg, html)
        for forbidden in ("canary", "script>", "href=", "src="):
            self.assertNotIn(forbidden, html)
        tree = ET.fromstring(svg)
        bars = {g.find("{*}title").text: float(g.find("{*}rect").get("width"))
                for g in tree.findall(".//{*}g")}
        self.assertAlmostEqual(bars["resolve: 6 samples"] / bars["run: 8 samples"], 0.75)
        self.assertIn("perf", svg)
        for item in self.root.iterdir():
            self.assertEqual(item.stat().st_mode & 0o777, 0o600)

    def test_invalid_inputs_never_publish(self):
        for data in (b"", b" 1\n", b"loads -1\n", b"run 0\n", b"run 2\nx\n",
                     b"run 9007199254740992\n", b"x" * 17000 + b" 1\n"):
            with self.subTest(length=len(data)), self.assertRaises(ValueError):
                self.folded(data)
        for service in ("other", "../", "Gateway"):
            with self.assertRaises(ValueError):
                self.report.publish(self.root, service, self.folded())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_import_never_accepts_raw_site_as_an_allowlisted_function(self):
        row = self.report.publish(self.root, "inspector", self.folded(b"run;store.py:123 1\n"))
        self.assertEqual(row["hotspots"], [{"label": "other", "value": 1}])
        self.assertNotIn("store.py", (self.root / row["svg"]).read_text())

    def test_cpu_profiles_round_trip_through_independent_server_filter(self):
        from surebet.inspector.redesign import resource_files as reader

        paths = {
            "gateway": ("Gateway.pump;Gateway._pump_site_locked;Gateway._freshness_update;_fixture_market_expiry",
                        ["pump", "_pump_site_locked", "_freshness_update", "_fixture_market_expiry"]),
            "fortuna": ("FortunaAdapter._prematch_batch;FortunaAdapter._map_prematch;_market_classification",
                        ["_prematch_batch", "_map_prematch", "_market_classification"]),
            "scanner": ("decode_changes;decode;from_json;_market_in;_selection_in",
                        ["decode_changes", "decode", "from_json", "_market_in", "_selection_in"]),
            "inspector": ("decode_changes;loads;JSONDecoder.decode;JSONDecoder.raw_decode",
                          ["decode_changes", "loads", "decode", "raw_decode"]),
        }
        for service, (stack, _) in paths.items():
            profile = capture.folded(io.BytesIO(f"{stack} 7\n".encode()), "py-spy", 4)
            report.publish(self.root, service, profile)
        view = reader.profile_summary(self.root, time.time())
        self.assertEqual(view["state"], "available")
        self.assertCountEqual([row["service"] for row in view["items"]], paths)
        for row in view["items"]:
            expected = paths[row["service"]][1]
            self.assertEqual([frame[-1] for frame in row["frames"]], expected)
            self.assertEqual(row["hotspots"], [{"label": expected[-1], "value": 7}])
            self.assertEqual(row["source"], "py-spy")
        self.assertEqual(report.SYMBOLS, reader._SYMBOLS)
        self.assertEqual(report.FILES, reader._FILES)

    def test_folded_qualified_names_match_exactly_and_aggregate_before_rendering(self):
        from surebet.inspector.redesign.resource_files import profile_summary

        innocent = "summarize_" + secrets.token_hex(8)
        hostile = "<script>" + secrets.token_hex(8)
        unknown = [innocent, hostile, f"Gateway.{innocent}", f"{innocent}._route",
                   "Gateway._route_extra", "prefix.JSONEncoder.iterencode", "store.py:42"]
        data = (f"Gateway.ingest;Gateway._route (/{innocent}/file.py:12) 3\n"
                "encode;_fixture_line;_market_rows;_market_key 5\n"
                "JSONEncoder.encode;JSONEncoder.iterencode 2\nencode;iterencode 2\n"
                + "".join(f"{name};{name} 1\n" for name in unknown))
        p = capture.folded(io.BytesIO(data.encode()), "py-spy", 4)
        self.assertEqual(p.stacks, {("ingest", "_route"): 3,
                                    ("encode", "_fixture_line", "_market_rows", "_market_key"): 5,
                                    ("encode", "iterencode"): 4, ("other", "other"): 7})
        row = report.publish(self.root, "gateway", p)
        item, = profile_summary(self.root, time.time())["items"]
        self.assertEqual(item["hotspots"], [{"label": "other", "value": 7}, {"label": "_market_key", "value": 5},
                                           {"label": "iterencode", "value": 4}, {"label": "_route", "value": 3}])
        self.assertEqual(item["hotspots"], row["hotspots"])
        self.assertIn("_market_rows", [frame[-1] for frame in item["frames"]])
        for file in self.root.iterdir():
            text = file.read_text()
            for name in (*unknown, "file.py", "Gateway.", "JSONEncoder."):
                self.assertNotIn(name, text)

    def test_fortuna_reader_redacts_foreign_index_and_svg_labels(self):
        from surebet.inspector.redesign.resource_files import profile_summary

        row = report.publish(self.root, "fortuna", self.folded(b"parse_market;parse_odds 3\n"))
        names = ["build_" + secrets.token_hex(6), "../" + secrets.token_hex(6), "Unlisted.parse_odds"]
        row["hotspots"] += [{"label": name, "value": 1} for name in names]
        svg = "<svg>" + "".join(f'<g><title>{name}: 1 samples</title><rect width="8" height="3"/></g>'
                                for name in names) + "</svg>"
        (self.root / row["svg"]).write_text(svg)
        (self.root / "index.json").write_text(json.dumps({"version": 1, "profiles": [row]}))
        item, = profile_summary(self.root, time.time())["items"]
        self.assertEqual([f[-1] for f in item["frames"]], [None] * 3)
        self.assertEqual(item["hotspots"], [{"label": "parse_odds", "value": 3},
                                            *[{"label": "Skryté", "value": 1}] * 3])
        for name in names:
            self.assertNotIn(name, json.dumps(item))

    def test_fortuna_rejects_non_cpu_metrics_on_both_sides(self):
        from surebet.inspector.redesign.resource_files import profile_summary

        index = self.root / "index.json"
        row = report.publish(self.root, "fortuna", self.folded(b"read 1\n"))
        for source, kind, unit in (("memray", "ram", "bytes"), ("file", "disk", "bytes"),
                                   ("select", "network", "ns")):
            row.update(kind=kind, unit=unit)
            index.touch(mode=0o600)
            index.write_text(json.dumps({"version": 1, "profiles": [row]}))
            self.assertEqual(profile_summary(self.root, time.time())["items"], [])
            index.unlink()
            profile = report.Profile(source, 1)
            profile.add(["read"], 1)
            with self.assertRaises(ValueError):
                report.publish(self.root, "fortuna", profile)

    def test_rejects_sensitive_capture_time_and_nonfinite_weight(self):
        p = self.folded()
        p.captured_at = "<canary>"
        with self.assertRaises(ValueError):
            self.report.publish(self.root, "gateway", p)
        with self.assertRaises(ValueError):
            p.add(["read"], float("inf"))
        self.assertFalse(list(self.root.iterdir()))

    def test_private_outside_git_no_symlink_no_overwriting_corrupt_index(self):
        out = self.root / "profiles"
        out.mkdir(mode=0o700)
        link = self.root / "link"
        link.symlink_to(out)
        public = self.root / "public"
        public.mkdir()
        public.chmod(0o755)
        repo = self.root / "repo"
        repo.mkdir()
        (repo / ".git").touch()
        (repo / "data").mkdir(mode=0o700)
        for path in (public, repo / "data", link, Path("."), out / ".."):
            with self.subTest(path=path.name), self.assertRaises((ValueError, OSError)):
                self.report.publish(path, "scanner", self.folded())
        self.assertFalse(list(out.iterdir()))
        index = out / "index.json"
        target = self.root / "target"
        target.write_text('{"version":1,"profiles":[]}')
        index.symlink_to(target)
        with self.assertRaises((OSError, ValueError)):
            self.report.publish(out, "scanner", self.folded())
        self.assertTrue(index.is_symlink())
        index.unlink()
        self.report.publish(out, "scanner", self.folded())
        poisoned = json.loads(index.read_text())
        poisoned["profiles"][0]["hotspots"][0]["label"] = "canary"
        index.write_text(json.dumps(poisoned))
        with self.assertRaises(ValueError):
            self.report.publish(out, "gateway", self.folded())
        self.assertEqual(len(list(out.iterdir())), 3)

    def test_parallel_publication_keeps_each_artifact(self):
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            rows = list(pool.map(lambda _: self.report.publish(self.root, "scanner", self.folded()), range(8)))
        data = json.loads((self.root / "index.json").read_text())
        self.assertCountEqual(data["profiles"], rows)
        self.assertEqual(len(list(self.root.iterdir())), 17)

    def test_interrupted_publication_respects_the_actual_index_commit(self):
        replace = os.replace
        for committed in (False, True):
            for error in (KeyboardInterrupt(), SystemExit(7), OSError()):
                with self.subTest(committed=committed, error=type(error).__name__):
                    out = self.root / f"{committed}-{type(error).__name__}"
                    out.mkdir(mode=0o700)
                    old = report.publish(out, "scanner", self.folded())
                    (out / "other.tmp").write_bytes(b"untouched")
                    before = {p.name: p.read_bytes() for p in out.iterdir()}

                    def interrupt(*args, **kwargs):
                        if committed:
                            replace(*args, **kwargs)
                        raise error

                    with patch.object(os, "replace", interrupt), self.assertRaises(type(error)) as raised:
                        report.publish(out, "scanner", self.folded())
                    self.assertIs(raised.exception, error)
                    files = {p.name: p.read_bytes() for p in out.iterdir()}
                    if committed:
                        new, previous = json.loads(files.pop("index.json"))["profiles"]
                        self.assertEqual(previous, old)
                        self.assertIn(files.pop(new["svg"]), files.pop(new["html"]))
                        before.pop("index.json")
                    self.assertEqual(files, before)

    def test_interrupted_cleanup_does_not_unlink_a_replaced_artifact(self):
        other = self.root / "other"
        other.write_bytes(b"replacement")
        replace = os.replace

        def interrupt(tmp, *args, **kwargs):
            replace(other, self.root / Path(tmp).with_suffix(".svg"))
            raise KeyboardInterrupt

        with patch.object(os, "replace", interrupt), self.assertRaises(KeyboardInterrupt):
            report.publish(self.root, "scanner", self.folded())
        self.assertEqual([(p.suffix, p.read_bytes()) for p in self.root.iterdir()], [(".svg", b"replacement")])

    def test_interrupt_before_first_write_closes_and_removes_new_file(self):
        opened = []

        def interrupt(fd, *args, **kwargs):
            opened.append(fd)
            raise KeyboardInterrupt

        with patch.object(os, "fdopen", interrupt), self.assertRaises(KeyboardInterrupt):
            report.publish(self.root, "scanner", self.folded())
        self.assertEqual(list(self.root.iterdir()), [])
        with self.assertRaises(OSError):
            os.fstat(opened[0])

    def test_existing_index_must_be_private_owned_and_integer_version(self):
        index = self.root / "index.json"
        for version, mode in ((True, 0o600), (1.0, 0o600), (1, 0o644), (1, 0o700)):
            with self.subTest(version=version, mode=mode):
                original = json.dumps(dict(version=version, profiles=[]))
                index.write_text(original)
                index.chmod(mode)
                with self.assertRaises(ValueError):
                    report.publish(self.root, "scanner", self.folded())
                self.assertEqual(index.read_text(), original)
                self.assertEqual(list(self.root.iterdir()), [index])
        index.chmod(0o600)
        with report.private_directory(self.root) as fd, patch("os.geteuid", return_value=os.geteuid() + 1):
            with self.assertRaises(ValueError):
                report._index(fd)

    def test_renderer_escapes_even_a_future_allowlisted_markup_character(self):
        label = "run<&>"
        with patch.object(report, "SYMBOLS", report.SYMBOLS | {label}):
            profile = report.Profile("perf", 10)
            profile.add([label], 7)
            row = report.publish(self.root, "scanner", profile)
        html = (self.root / row["html"]).read_text()
        self.assertNotIn(label, html)
        self.assertIn("run&lt;&amp;&gt;", html)
        tree = ET.parse(self.root / row["svg"])
        self.assertEqual(tree.find(".//{*}g/{*}title").text, "run<&>: 7 samples")

    def test_socket_consumer_failure_closes_reader_before_waiting_for_producer(self):
        from tools.profiling.replay import transfer

        class Failed:
            def wait_readable(self, reader, timeout):
                raise ConnectionAbortedError

        before = set(threading.enumerate())
        with patch.object(threading, "excepthook") as uncaught:
            start = time.monotonic()
            with self.assertRaises(ConnectionAbortedError):
                transfer(Failed(), b"x" * (4 << 20))
            self.assertLess(time.monotonic() - start, 2)
            self.assertFalse(set(threading.enumerate()) - before)
            uncaught.assert_not_called()

    def test_only_successful_logical_io_counts(self):
        io = self.capture.IO()
        with tempfile.TemporaryFile() as f:
            self.assertEqual(io.write(f, b"abcde"), 5)
            f.seek(0)
            self.assertEqual(io.read(f, 3), b"abc")
            self.assertEqual(io.read(f, 30), b"de")
            self.assertEqual(io.read(f, 30), b"")
        row = self.report.publish(self.root, "gateway", io.disk)
        self.assertEqual((row["kind"], row["unit"]), ("disk", "bytes"))
        self.assertEqual({h["label"]: h["value"] for h in row["hotspots"]}, {"write": 5, "read": 5})
        with self.assertRaises(ValueError):
            self.report.publish(self.root, "gateway", io.network)

    def test_socket_readiness_wait_measured_in_ns(self):
        io = self.capture.IO()
        a, b = socket.socketpair()
        with a, b:
            start = time.monotonic_ns()
            self.assertFalse(io.wait_readable(a, 0.01))
            b.sendall(b"x")
            self.assertTrue(io.wait_readable(a, 0.01))
            elapsed = time.monotonic_ns() - start
        row = self.report.publish(self.root, "inspector", io.network)
        self.assertEqual((row["kind"], row["unit"]), ("network", "ns"))
        weight = row["hotspots"][0]["value"]
        self.assertGreaterEqual(weight, 8_000_000)
        self.assertLessEqual(weight, elapsed)

    def test_cpu_uses_real_samples_and_restores_timer_on_failure(self):
        old = signal.getsignal(signal.SIGPROF)
        with self.assertRaises(ArithmeticError), self.capture.cpu() as profile:
            end = time.process_time() + 0.12
            while time.process_time() < end:
                sum(range(1000))
            raise ArithmeticError
        self.assertEqual(signal.getsignal(signal.SIGPROF), old)
        self.assertEqual(signal.getitimer(signal.ITIMER_PROF), (0, 0))
        row = self.report.publish(self.root, "scanner", profile)
        self.assertEqual(row["unit"], "samples")
        self.assertGreater(sum(x["value"] for x in row["hotspots"]), 0)
        signal.setitimer(signal.ITIMER_PROF, 60)
        try:
            with self.assertRaises(RuntimeError), self.capture.cpu():
                pass
            self.assertGreater(signal.getitimer(signal.ITIMER_PROF)[0], 0)
        finally:
            signal.setitimer(signal.ITIMER_PROF, 0)

    def test_retained_python_bytes_and_external_tracer_ownership(self):
        with self.capture.ram() as profile:
            retained = bytearray(256_000)
            del_temporary = bytearray(4_000_000)
            del del_temporary
        self.assertFalse(tracemalloc.is_tracing())
        row = self.report.publish(self.root, "scanner", profile)
        self.assertEqual((row["kind"], row["unit"]), ("ram", "bytes"))
        self.assertTrue(len(retained) <= sum(h["value"] for h in row["hotspots"]) < 4_000_000)
        tracemalloc.start()
        try:
            with self.assertRaises(RuntimeError), self.capture.ram():
                pass
            self.assertTrue(tracemalloc.is_tracing())
        finally:
            tracemalloc.stop()
