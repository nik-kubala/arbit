"""Offline tests: only synthetic files, an isolated proc tree and a loopback server."""
import http.client
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ..server import make_server
from .server import Upstream, _preview_upstream_get_spec, make_server as make_preview


class Routes(unittest.TestCase):
    def test_preview_has_one_exact_read_without_credentials(self):
        self.assertEqual(_preview_upstream_get_spec("/api/resources"), ("/api/resources", 0, False))
        with self.assertRaises(ValueError):
            _preview_upstream_get_spec("/api/resources?path=anything")
        with self.assertRaises(ValueError):
            _preview_upstream_get_spec("/api/resources?")

    def test_preview_rejects_cross_origin_before_proxy(self):
        from .resources import ResourceDiagnostics
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        resources = ResourceDiagnostics(proc=root / "absent")
        resources.sample(time.time())
        inspector = make_server(None, None, port=0, operator_origin="http://localhost:9000", resources=resources)
        worker = threading.Thread(target=inspector.serve_forever, args=(.01,), daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(inspector.server_close)
        self.addCleanup(inspector.shutdown)
        upstream = Upstream(f"http://127.0.0.1:{inspector.server_port}")
        upstream.netloc = "localhost:9000"  # trusted Host, independent of the test socket
        app = SimpleNamespace(mock=False, production=False, preview_tracker=True, upstream=upstream)
        server = make_preview(app, port=0)
        thread = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
        thread.start()
        try:
            for headers, expected in (({"Origin": "https://invalid.example"}, 403),
                                      ({"Sec-Fetch-Site": "cross-site"}, 403), ({}, 200)):
                conn = http.client.HTTPConnection("localhost", server.server_port, timeout=2)
                try:
                    conn.request("GET", "/api/resources", headers=headers)
                    response = conn.getresponse()
                    body = json.loads(response.read())
                    self.assertEqual(response.status, expected)
                    if expected == 200:
                        self.assertEqual(body["monitor_state"], "unavailable")
                        self.assertIsNone(body["current"]["headroom_mb"])
                        self.assertEqual(body["state"], "fresh")
                finally:
                    conn.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_operator_only_cached_get(self):
        for enabled in (False, True):
            origin = "http://localhost:9000"
            server = make_server(None, None, host="localhost", port=0,
                                 operator_origin=origin if enabled else None,
                                 resources=SimpleNamespace(snapshot=lambda: {"state": "unavailable"}))
            thread = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
            thread.start()
            try:
                def get(target, source=origin):
                    conn = http.client.HTTPConnection("localhost", server.server_port, timeout=2)
                    try:
                        conn.request("GET", target, headers={"Host": "localhost:9000", "Origin": source})
                        response = conn.getresponse()
                        self.assertEqual(response.getheader("Cache-Control"), "no-store")
                        return response.status, json.loads(response.read())
                    finally:
                        conn.close()
                self.assertEqual(get("/api/resources", "https://invalid.example")[0], 403)
                self.assertEqual(get("/api/app/meta")[1]["resources"], enabled)
                if enabled:
                    self.assertEqual(get("/api/resources"), (200, {"state": "unavailable"}))
                    self.assertEqual(get("/api/resources?file=../index.json")[0], 400)
                else:
                    self.assertEqual(get("/api/resources")[0], 403)
            finally:
                server.shutdown()
                server.server_close()
                thread.join()


class Files(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.now = 1_798_761_600
        self.index = self.root / "index.json"
        self.record = dict(id="cpu-A_01", service="gateway", kind="cpu",
                           captured_at="2026-12-20T12:00:00Z", duration_s=10, unit="samples",
                           hotspots=[{"label": "wait_readable", "value": 20}],
                           svg="cpu-A_01.svg", html="cpu-A_01.html")
        self.svg = self.root / self.record["svg"]
        self.svg.write_text('<svg xmlns="http://www.w3.org/2000/svg"><g><title>wait_readable</title>'
                            '<rect x="1" y="2" width="70" height="9" onclick="unsafe()"/></g>'
                            '<script>unsafe()</script></svg>')
        self.svg.chmod(0o600)
        self.index.touch(mode=0o600)

    def profiles(self, **changes):
        from .resource_files import profile_summary
        self.index.write_text(json.dumps({"version": 1, "profiles": [{**self.record, **changes}]}))
        return profile_summary(self.root, self.now)["items"]

    def test_only_numeric_geometry_and_safe_labels(self):
        items = self.profiles(hotspots=self.record["hotspots"] + [
            {"label": "<img onerror=unsafe()>", "value": 123},
            {"label": "secret_marker", "value": 42}, {"label": "bad/path", "value": 123},
            {"label": "bad", "value": True}, {"label": "read", "value": 25},
            {"label": "unlisted_marker", "value": 5}, {"label": "write", "value": 1.1}])
        self.assertEqual([x["label"] for x in items[0]["hotspots"]],
                         ["Skryté", "Skryté", "Skryté", "read", "wait_readable", "Skryté"])
        self.assertEqual(items[0]["frames"], [[1, 2, 70, 9, "wait_readable"]])
        for text in ("unsafe", "secret", "bad", ".svg", ".html", "cpu-A_01", "<"):
            self.assertNotIn(text, json.dumps(items))

    def test_hidden_hotspot_preserves_weight_and_rank(self):
        item, = self.profiles(hotspots=[{"label": "read", "value": 10},
                                       {"label": "private_marker", "value": 900}])
        self.assertEqual(item["hotspots"], [{"label": "Skryté", "value": 900},
                                            {"label": "read", "value": 10}])
        self.assertNotIn("private_marker", json.dumps(item))

    def test_contract_rejects_bad_names_types_or_time(self):
        for fields in ({"svg": "../other.svg"}, {"id": "../cpu"}, {"id": "a" * 65},
                       {"html": "other.html"}, {"unit": "s"}, {"unit": "bytes"}, {"service": "other"},
                       {"captured_at": "2026-12-20"}, {"captured_at": "2050-12-20T00:00:00Z"},
                       {"duration_s": False}, {"kind": []}, {"duration_s": float("inf")}):
            with self.subTest(fields=fields):
                self.assertEqual(self.profiles(**fields), [])

    def test_same_timestamp_captures_selectable_without_exposing_ids(self):
        from .resource_files import profile_summary
        other = dict(self.record, id="second", svg="second.svg", html="second.html")
        self.index.write_text(json.dumps({"version": 1, "profiles": [self.record, other]}))
        items = profile_summary(self.root, self.now)["items"]
        self.assertNotEqual(items[0].get("key"), items[1].get("key"))
        self.assertNotIn("second", json.dumps(items))

    def test_nested_svg_label_and_entity_rejection(self):
        self.svg.write_text('<svg><rect x="3" width="70" height="9"><title>wait_readable</title></rect></svg>')
        self.assertEqual(self.profiles()[0]["frames"], [[3, 0, 70, 9, "wait_readable"]])
        self.svg.write_text('<svg><g transform="scale(2)"><rect width="8" height="3"/></g></svg>')
        self.assertFalse(self.profiles()[0]["frames"])

    def test_s1_offline_graph_omits_background_and_unlisted_titles(self):
        ident = "offline-gateway-network-synthetic"
        self.svg.rename(self.root / f"{ident}.svg")
        (self.root / f"{ident}.svg").write_text(
            '<svg xmlns="http://www.w3.org/2000/svg"><title>private_marker</title>'
            '<rect width="1200" height="157" fill="#101620"/>'
            '<text x="12" y="47">socket readability · elapsed select including timeouts'
            ' · root below · frames under 1 px hidden</text>'
            '<g><title>replay: 123 ns</title><rect x="12" y="124" width="1176" height="22"/></g>'
            '<g><title>private_marker: 123 ns</title><rect x="12" y="101" width="1176" height="22"/></g>'
            '<g><title>wait_readable: 123 ns</title><rect x="12" y="78" width="1176" height="22"/></g></svg>')
        item, = self.profiles(id=ident, svg=f"{ident}.svg", html=f"{ident}.html", kind="network", unit="ns")
        self.assertIs(item.get("offline"), True)
        self.assertEqual(item.get("source"), "select")
        self.assertEqual([f[-1] for f in item["frames"]], ["replay", None, "wait_readable"])
        self.assertNotIn("socket readability", json.dumps(item))
        self.assertNotIn("private_marker", json.dumps(item))
        self.assertNotIn(ident, json.dumps(item))

    def test_s1_synthetic_export_requires_exact_offline_gateway_io_header(self):
        from .resource_files import profile_summary
        prefix = "synthetic Gateway export · "
        suffix = " · root below · frames under 1 px hidden"
        disk = "regular file · logical read + write · page cache included"
        network = "socket readability · elapsed select including timeouts"
        cache = {}

        def capture(kind, label, *, service="gateway", offline=True, duplicate=False):
            ident = ("offline-" if offline else "") + "gateway-" + kind + "-example"
            row = dict(self.record, id=ident, service=service, kind=kind, svg=ident + ".svg",
                       html=ident + ".html", unit={"network": "ns", "disk": "bytes", "cpu": "samples"}[kind])
            self.index.write_text(json.dumps({"version": 1, "profiles": [row]}))
            path = self.root / row["svg"]
            if label is not None:
                header = f"<text>{label}{suffix}</text>"
                path.write_text("<svg>" + header * (2 if duplicate else 1) +
                                '<g><title>read</title><rect width="8" height="3"/></g></svg>')
                path.chmod(0o600)
            item, = profile_summary(self.root, self.now, cache=cache)["items"]
            self.assertIs(item["offline"], offline)
            self.assertNotIn("synthetic Gateway", json.dumps(item))
            self.assertNotIn("private_marker", json.dumps(item))
            return item["source"]

        for kind, header, source in (("disk", disk, "file"), ("network", network, "select")):
            with self.subTest(kind=kind):
                self.assertEqual(capture(kind, prefix + header), source)
                # Only the index changes. The cached SVG cannot carry Gateway provenance across services.
                self.assertIsNone(capture(kind, None, service="inspector"))
                self.assertIsNone(capture(kind, prefix + header, offline=False))
                self.assertEqual(capture(kind, header, offline=False), source)
                self.assertIsNone(capture(kind, prefix + header, duplicate=True))
                for bad in (prefix + "private_marker", "private_marker · " + header,
                            prefix * 2 + header, prefix + header + " private_marker",
                            prefix + header + suffix + "<tspan>private_marker</tspan>"):
                    self.assertIsNone(capture(kind, bad))
        self.assertIsNone(capture("network", prefix + disk))
        self.assertIsNone(capture("cpu", prefix + "SIGPROF · Python main thread"))

    def test_s1_ram_preserves_only_known_file_sites(self):
        self.svg.write_text('<svg><g><title>wire.py:42: 610 bytes</title>'
                            '<rect x="4" y="8" width="90" height="22"/></g></svg>')
        item, = self.profiles(kind="ram", unit="bytes", hotspots=[{"label": k, "value": 610}
                              for k in ("wire.py:42", "unlisted.py:42", "wire.py:123456")])
        self.assertEqual(item["hotspots"], [{"label": "wire.py:42", "value": 610},
                                            *[{"label": "Skryté", "value": 610}] * 2])
        self.assertEqual(item["frames"][0][-1], "wire.py:42")
        self.assertIs(item["offline"], False)

    def test_s1_unrecognized_or_conflicting_provenance_never_becomes_a_label(self):
        for label in ("private_marker", "private_marker · SIGPROF", "tracemalloc · live Python allocations at end"):
            self.svg.write_text(f'<svg><text>{label} · root below · frames under 1 px hidden</text>'
                                '<g><title>read: 1 samples</title><rect width="20" height="22"/></g></svg>')
            item, = self.profiles()
            self.assertIsNone(item.get("source"))
            self.assertNotIn(label, json.dumps(item))

    def test_s1_index_version_type_and_hardlinks(self):
        from .resource_files import profile_summary
        for version in (True, 1.0, "1", 2):
            self.index.write_text(json.dumps({"version": version, "profiles": [self.record]}))
            self.assertEqual(profile_summary(self.root, self.now)["state"], "unavailable")
        (self.root / "other.svg").hardlink_to(self.svg)
        self.assertEqual(self.profiles()[0]["frames"], [])
        (self.root / "other.json").hardlink_to(self.index)
        self.assertEqual(profile_summary(self.root, self.now)["state"], "unavailable")

    def test_graph_rejects_excess_frames_but_preserves_hotspots(self):
        rect = '<rect width="1" height="22"/>'
        for size, accepted in ((2048, 2048), (2049, 0)):
            self.svg.write_text('<svg><g><title>wait_readable</title>' + rect * size + '</g></svg>')
            item, = self.profiles()
            self.assertEqual(len(item["frames"]), accepted)
            self.assertEqual(item["hotspots"], self.record["hotspots"])

    def test_aggregate_frame_limit_explicit_for_selectable_profile(self):
        from . import resource_files as files
        records = []
        rect = '<rect width="1" height="22"/>'
        for i in range(3):
            name = f"graph{i}"
            records.append(dict(self.record, id=name, svg=f"{name}.svg", html=f"{name}.html"))
            path = self.root / f"{name}.svg"
            path.write_text('<svg><g><title>read</title>' + rect * 2048 + '</g></svg>')
            path.chmod(0o600)
        self.index.write_text(json.dumps({"version": 1, "profiles": records}))
        view = files.profile_summary(self.root, self.now)
        self.assertEqual([len(p["frames"]) for p in view["items"]], [2048, 2048, 0])
        self.assertIs(view["items"][-1].get("frame_limit"), True)
        self.assertEqual(view["items"][-1]["hotspots"], self.record["hotspots"])
        # A non-zero remainder can also be too small; don't repeatedly parse
        # a graph that cannot fit. A changed budget must still reveal it.
        (self.root / "graph0.svg").write_text('<svg><g><title>read</title>' + rect + '</g></svg>')
        cache = {}
        with patch.object(files, "_graph", wraps=files._graph) as parse:
            for i in range(2):
                view = files.profile_summary(self.root, self.now + i * 60, cache=cache)
                self.assertIs(view["items"][-1].get("frame_limit"), True)
            self.assertEqual(parse.call_count, 3)
            self.index.write_text(json.dumps({"version": 1, "profiles": records[1:]}))
            view = files.profile_summary(self.root, self.now + 120, cache=cache)
            self.assertEqual([len(p["frames"]) for p in view["items"]], [2048, 2048])

    def test_cache_avoids_reparse_and_rechecks_private_inputs(self):
        from . import resource_files as files
        from .resources import ResourceDiagnostics
        other = dict(self.record, id="second", svg="second.svg", html="second.html")
        svg2 = self.root / other["svg"]
        svg2.write_bytes(self.svg.read_bytes())
        svg2.chmod(0o600)
        self.index.write_text(json.dumps({"version": 1, "profiles": [self.record, other]}))
        d = ResourceDiagnostics(profiles=self.root, proc=self.root / "absent")
        def refresh():
            self.now += 61
            d.sample(self.now)
            return d.snapshot(self.now)["profiles"]["items"]
        with patch.object(files, "_graph", wraps=files._graph) as parse, \
                patch.object(files, "_profile", wraps=files._profile) as decode:
            first = refresh()
            self.assertEqual(refresh(), first)
            self.assertEqual((parse.call_count, decode.call_count), (2, 2))
            st = self.svg.stat()
            new = self.root / "replacement"
            new.write_bytes(self.svg.read_bytes().replace(b'width="70"', b'width="60"'))
            new.chmod(0o600)
            os.utime(new, ns=(st.st_atime_ns, st.st_mtime_ns))
            new.replace(self.svg)
            self.assertEqual(refresh()[0]["frames"][0][2], 60)
            self.assertEqual(first[0]["frames"][0][2], 70)
            self.assertEqual(parse.call_count, 3)
            self.svg.chmod(0o644)
            self.assertFalse(refresh()[0]["frames"])
            self.svg.unlink()
            self.svg.symlink_to(svg2)
            self.assertFalse(refresh()[0]["frames"])
            self.index.write_text(json.dumps({"version": 1, "profiles": [other]}))
            self.assertEqual(len(refresh()), 1)
            self.assertEqual(parse.call_count, 3)
            self.index.chmod(0o644)
            self.assertEqual(refresh(), [])
            self.index.chmod(0o600)
            (self.root / ".git").mkdir()
            self.assertEqual(refresh(), [])

    def test_s1_requires_private_files_and_no_git_markers(self):
        self.root.chmod(0o755)
        self.assertEqual(self.profiles(), [])
        self.root.chmod(0o700)
        self.index.chmod(0o644)
        self.assertEqual(self.profiles(), [])
        self.index.chmod(0o600)
        self.svg.chmod(0o644)
        self.assertFalse(self.profiles()[0]["frames"])
        (self.root / "HEAD").symlink_to("missing")
        self.assertEqual(self.profiles(), [])

    def test_no_follow_size_caps_and_no_markup_fallback(self):
        from .resource_files import profile_summary
        self.svg.rename(self.root / "outside")
        self.svg.symlink_to(self.root / "outside")
        self.assertEqual(self.profiles()[0]["frames"], [])
        self.svg.unlink()
        self.svg.write_text('<!DOCTYPE svg [<!ENTITY x "x">]><svg>&x;</svg>')
        self.svg.chmod(0o600)
        self.assertEqual(self.profiles()[0]["frames"], [])
        with self.svg.open("wb") as out:
            out.truncate(3 * 1024**2)
        self.assertEqual(self.profiles()[0]["frames"], [])
        with self.index.open("wb") as out:
            out.truncate(2 * 1024**2)
        self.assertEqual(profile_summary(self.root, self.now)["state"], "unavailable")
        self.index.unlink()
        self.index.symlink_to(self.root / "outside")
        self.assertEqual(profile_summary(self.root, self.now)["state"], "unavailable")
        self.index.unlink()
        self.index.touch(mode=0o600)
        self.profiles()
        (self.root / "link").symlink_to(self.root)
        self.assertEqual(profile_summary(self.root / "link", self.now)["items"], [])
        (self.root / ".git").mkdir()
        self.assertEqual(profile_summary(self.root, self.now)["items"], [])

    def test_full_fourteen_day_host_window_and_malformed_lines(self):
        from .resource_files import host_history
        for age in (15, 13, 3, 0):
            at = self.now - age * 86400
            path = self.root / time.strftime("host-%Y-%m-%d.ndjson", time.localtime(at))
            path.write_text("invalid\n" + "\n".join(json.dumps({"at": at, "av": v, "cp": 1})
                                                     for v in (8500, 9000, False)))
        points = host_history(self.root, self.now)["14d"]
        self.assertEqual(len(points), 3)
        self.assertEqual(points[0]["minimum_mb"], 8500)
        self.assertEqual(points[0]["available_mb"], 8750)
        self.assertEqual(points[-1]["cpu_psi"], 1)

    def test_48h_is_a_real_hourly_rollup_with_partial_coverage(self):
        from .resource_files import host_history
        for hours, value in [(49, 1), (48, 8100), (46.5, 9300), (46.25, 8300), (0, 10000), (-1, 20000)]:
            at = self.now - hours * 3600
            path = self.root / time.strftime("host-%Y-%m-%d.ndjson", time.localtime(at))
            with path.open("a") as out:
                out.write(json.dumps({"at": at, "av": value, "cp": 2}) + "\n")
        series = host_history(self.root, self.now)["48h"]
        self.assertEqual([p["available_mb"] for p in series], [8100, 8800, 10000])
        self.assertEqual([p["minimum_mb"] for p in series], [8100, 8300, 10000])
        self.assertEqual([p["samples"] for p in series], [1, 2, 1])
        self.assertEqual(series[-1]["at"], self.now)

    def test_ram_gaps_use_real_cadence_across_hours_and_six_hour_boundaries(self):
        from .resource_files import host_history

        # A sample just before the six-hour boundary, then a 5.2 s cadence.
        start = self.now - 21600
        path = self.root / time.strftime("host-%Y-%m-%d.ndjson", time.localtime(start))
        ticks = range(-52, 216000, 52)

        def history(skip):
            with path.open("w") as out:
                for tick in ticks:
                    row = {"at": start + tick / 10, "cp": 1}
                    if not skip(tick):
                        row["av"] = 9000
                    out.write(json.dumps(row) + "\n")
            return host_history(self.root, self.now)

        data = history(lambda t: False)
        hours = data["48h"][-6:]
        self.assertEqual({p["samples"] for p in hours}, {692, 693})
        self.assertEqual(data["14d"][-1]["samples"], len(ticks) - 1)
        for point in [*hours, data["14d"][-1]]:
            self.assertAlmostEqual(point["max_gap_s"], 5.2, places=5)

        # PSI continues through a RAM outage crossing an hourly boundary and
        # after the final RAM reading. Neither counts as RAM coverage.
        data = history(lambda t: 35700 <= t < 36300 or t == 52 * 2000 or t >= 215800)
        self.assertAlmostEqual(data["48h"][-5]["max_gap_s"], 67.6, places=5)
        self.assertAlmostEqual(data["14d"][-1]["max_gap_s"], 67.6, places=5)
        self.assertAlmostEqual(data["48h"][-4]["max_gap_s"], 10.4, places=5)
        self.assertAlmostEqual(data["48h"][-1]["max_gap_s"], 25.2, places=5)

    def test_ram_gaps_include_leading_edge_and_interior_despite_duplicate_samples(self):
        from .resource_files import host_history

        start = self.now - 48 * 3600
        path = self.root / time.strftime("host-%Y-%m-%d.ndjson", time.localtime(start))
        # More than 720 observations in the hour cannot fill missing time.
        times = [start + 90] * 730 + [start + 120, start + 3599, start + 3600]
        path.write_text("".join(json.dumps({"at": at, "av": 0}) + "\n" for at in times))
        data = host_history(self.root, self.now)
        self.assertEqual(data["48h"][0]["samples"], len(times) - 1)
        self.assertEqual(data["48h"][0]["max_gap_s"], 3599 - 120)
        self.assertEqual(data["48h"][1]["max_gap_s"], 47 * 3600)
        self.assertEqual(data["14d"][0]["max_gap_s"], 12 * 86400 + 90)
        with path.open("a") as out:
            out.write(json.dumps({"at": start + 119, "av": 0}) + "\n")
        self.assertIsNone(host_history(self.root, self.now)["48h"][0]["max_gap_s"])


class MonitorPipeline(unittest.TestCase):
    """Systemd and the host are synthetic; use the real status, history and cached wire view."""

    def setUp(self):
        from .resources import ResourceDiagnostics
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.proc = self.root / "proc"
        self.proc.mkdir()
        (self.proc / "meminfo").write_text("MemTotal: 16384000 kB\nMemAvailable: 12288000 kB\n")
        self.path = self.root / "status.json"
        self.history = self.root / "history.json"
        self.approval = self.root / "approved"
        self.now = 1_798_761_600
        self.d = ResourceDiagnostics(self.path, proc=self.proc)

    def collect(self, shows, journal="", *, ram_history=None):
        from ...server import monitor
        units = {f"surebet-server-{key}.service": value for key, value in shows.items()}

        def systemctl(argv, **kwargs):
            result = units[argv[2]]
            if isinstance(result, Exception):
                raise result
            rc, text = result if isinstance(result, tuple) else (0, result)
            return subprocess.CompletedProcess(argv, rc, text, "private_marker")

        with patch.object(monitor.subprocess, "run", systemctl), \
                patch.object(monitor.platform, "node", return_value="private_marker"), \
                patch.object(monitor, "read_loadavg", return_value=[0, 0, 0]), \
                patch.object(monitor, "statvfs_mb", return_value={"free_mb": 2048, "total_mb": 4096}):
            self.status = monitor.collect_once(
                self.now, str(self.path), str(self.history), units=list(units),
                proc_root=str(self.proc), disk_path=str(self.root), approval_path=str(self.approval),
                journal_runner=lambda _: journal, ram_history=ram_history)
        return self.view()

    def view(self):
        self.d.sample(self.now)
        view = self.d.snapshot(self.now)
        self.assertNotIn("private_marker", json.dumps(view, allow_nan=False))
        return view

    def test_failed_queries_discard_even_plausible_stdout(self):
        view = self.collect({
            "scanner": (1, "ActiveState=active\nMemoryCurrent=1048576\nNRestarts=4"),
            "gateway": OSError("private_marker"), "inspector": subprocess.TimeoutExpired("show", 10),
            "worker": "", "gone": "LoadState=not-found\nActiveState=inactive\nNRestarts=0",
        })
        self.assertEqual(len(view["services"]), 5)
        for row in view["services"]:
            with self.subTest(service=row["name"]):
                self.assertEqual(row["active"], "unknown")
                for key in ("cpu_pct", "memory_mb", "restarts"):
                    self.assertIsNone(row[key])
                unit = f"surebet-server-{row['name']}.service"
                self.assertIsNone(self.status["units"][unit]["cpu_seconds"])
                self.assertIsNone(self.status["memory"]["samples"][-1]["units"][unit])

    def test_gaps_do_not_seed_cpu_or_restart_deltas_and_measured_zero_survives(self):
        unit = "surebet-server-scanner.service"
        zero = "ActiveState=inactive\nMemoryCurrent=0\nNRestarts=0\nCPUUsageNSec=0"
        self.collect({"scanner": zero})
        self.now += 15
        row, = self.collect({"scanner": zero})["services"]
        self.assertEqual((row["active"], row["memory_mb"], row["cpu_pct"], row["restarts"]),
                         ("inactive", 0, 0, 0))
        self.assertEqual(self.status["units"][unit]["cpu_seconds"], 0)
        self.now += 15
        row, = self.collect({"scanner": "ActiveState=active\nMemoryMax=1048576\nCPUUsageNSec=-1"})["services"]
        self.assertEqual((row["active"], row["memory_mb"], row["cpu_pct"], row["restarts"]),
                         ("active", None, None, None))
        sample = json.loads(self.history.read_text())["samples"][-1]
        for key in ("units_mb", "cpu", "restarts"):
            self.assertIsNone(sample[key][unit])
        self.now += 15
        row, = self.collect({"scanner": "ActiveState=active\nCPUUsageNSec=1500000000\nNRestarts=3"})["services"]
        self.assertIsNone(row["cpu_pct"])
        self.assertFalse(self.status["alerts"])
        self.now += 15
        view = self.collect({"scanner": "ActiveState=active\nCPUUsageNSec=3000000000\nNRestarts=4"})
        self.assertEqual(view["services"][0]["cpu_pct"], 10)
        self.assertEqual(view["alert_count"], 1)

    def test_unset_systemd_counters_do_not_trigger_memory_or_restart_alerts(self):
        self.collect({"scanner": "ActiveState=active\nNRestarts=1\nCPUUsageNSec=5"})
        self.now += 15
        unset = "18446744073709551615"
        view = self.collect({"scanner": f"ActiveState=active\nMemoryMax=1048576\nMemoryCurrent={unset}\n"
                                        f"CPUUsageNSec={unset}\nNRestarts=-1"})
        row, = view["services"]
        self.assertEqual((row["memory_mb"], row["cpu_pct"], row["restarts"]), (None, None, None))
        self.assertFalse(self.status["alerts"])

    def incident(self):
        return self.collect({
            **{f"worker{i}": "ActiveState=active\nMemoryCurrent=2097152" for i in range(6)},
            "collection-guard": "ActiveState=failed\nSubState=private_marker",
            "gateway": (1, "ActiveState=inactive"),
        }, "2026-12-10T12:00:00Z STOP prevádzkového zberu: private_marker")

    def test_safe_guard_alerts_and_priority_expire_with_the_monitor(self):
        view = self.incident()
        self.assertEqual(view["services"][0]["name"], "collection-guard")
        self.assertEqual(view["guard"], {"state": "failed", "approved": False,
                                         "last_stop_at": 1_796_904_000})
        self.assertEqual(view["alert_count"], 1)
        self.approval.touch()
        self.now += 15
        recovered = self.collect({"collection-guard": "ActiveState=active"})
        self.assertEqual(recovered["guard"], {**view["guard"], "state": "active", "approved": True})
        self.assertEqual(recovered["alert_count"], 0)
        self.assertIs(recovered["guard"]["approved"], True)
        stale = self.d.snapshot(self.now + 46)
        self.assertIsNone(stale.get("guard"))
        self.assertIsNone(stale.get("alert_count"))
        self.assertEqual(stale["services"], [])

    def test_invalid_guard_and_unknown_alerts_are_not_approval_or_all_clear(self):
        self.collect({})
        self.status["memory"]["guard"] = {"state": "private_marker", "approved": 1,
                                          "last_stop_at": self.now + 1, "last_stop_reason": "private_marker"}
        self.status["alerts"] = "private_marker"
        self.path.write_text(json.dumps(self.status))
        view = self.view()
        self.assertEqual(view.get("guard"), {"state": "unknown", "approved": None, "last_stop_at": None})
        self.assertIsNone(view["alert_count"])

    def test_service_cap_does_not_hide_a_failure(self):
        self.collect({})
        self.status["units"] = {f"surebet-server-job{i}.service": {"active": "active"} for i in range(96)}
        self.status["units"]["surebet-server-scanner.service"] = {"active": "failed"}
        self.path.write_text(json.dumps(self.status))
        rows = self.view()["services"]
        self.assertEqual(len(rows), 96)
        self.assertEqual(rows[0]["name"], "scanner")

    def test_pss_coverage_is_distinct_from_cgroup_ram_and_host_history(self):
        self.collect({"scanner": "ActiveState=active\nMemoryCurrent=1048576"})
        memory = self.status["memory"]
        memory.pop("process_totals", None)  # legacy monitor: only the process list exists
        for values, truncated, expected in (([], False, "unavailable"), ([None], False, "unavailable"),
                                            ([0, None], False, "partial"), ([3], True, "partial"),
                                            ([0], False, "available")):
            with self.subTest(values=values, truncated=truncated):
                memory.update(processes_truncated=truncated,
                              processes=[dict(pss_mb=v, name="private_marker") for v in values])
                self.path.write_text(json.dumps(self.status))
                view = self.view()
                self.assertEqual(view.get("pss_state"), expected)
                self.assertEqual(view["services"][0]["memory_mb"], 1)
                self.assertFalse(view["incomplete"])
        self.assertNotEqual(self.d.snapshot(self.now + 46).get("pss_state"), "available")

    def render(self, view, *, elapsed=0):
        if not shutil.which("node"):
            self.skipTest("Node required for the synthetic Server tab")
        dom = Path(__file__).with_name("tests_resources_dom.mjs")
        result = subprocess.run(["node", str(dom), str(elapsed)], input=json.dumps(view), text=True,
                                capture_output=True, timeout=5, check=True)
        self.assertNotIn("private_marker", result.stdout)
        return json.loads(result.stdout)

    def test_server_tab_renders_the_incident_before_expanding_services(self):
        rendered = self.render(self.incident())
        self.assertEqual(rendered["rows"][0][:5], ["collection-guard", "Chyba", "–", "–", "–"])
        self.assertIn(["gateway", "Neznámy", "–", "–", "–", "–"], rendered["rows"])
        self.assertIn("Stav stráže zberu: Chyba", rendered["text"])
        self.assertIn("Posledný STOP", rendered["text"])
        self.assertNotIn("Posledný STOP: neznámy", rendered["text"])
        self.assertIn("Schválenie: nie", rendered["text"])
        self.assertIn("Upozornenia monitora: 1", rendered["text"])
        self.assertIn("PSS: nedostupné", rendered["text"])

    def test_partial_process_scan_and_approved_guard_reach_the_tab(self):
        self.approval.touch()
        for pid in ("31", "32"):
            directory = self.proc / pid
            directory.mkdir()
            (directory / "cgroup").write_text("0::/system.slice/surebet-server-scanner.service\n")
            (directory / "comm").write_text("private_marker")
        (self.proc / "31/smaps_rollup").write_text("Pss: 0 kB\n")
        (self.proc / "32/status").write_text("VmRSS: 512 kB\n")
        view = self.collect({"collection-guard": "ActiveState=active", "scanner": "ActiveState=active"})
        rendered = self.render(view)
        self.assertIn("Stav stráže zberu: Beží", rendered["text"])
        self.assertIn("Schválenie: áno", rendered["text"])
        self.assertIn("Posledný STOP: neznámy", rendered["text"])
        self.assertIn("Upozornenia monitora: 0", rendered["text"])
        self.assertIn("PSS: neúplné", rendered["text"])

    def test_server_tab_uses_fixed_labels_and_keeps_real_zero(self):
        shows = {"scanner": "ActiveState=inactive\nMemoryCurrent=0\nNRestarts=0\nCPUUsageNSec=0"}
        self.collect(shows)
        self.now += 15
        view = self.collect(shows)
        view.update(guard={"state": "private_marker", "approved": "private_marker",
                           "last_stop_reason": "private_marker", "last_stop_at": "private_marker"},
                    alerts=["private_marker"], alert_count="private_marker", pss_state="private_marker")
        rendered = self.render(view)
        self.assertEqual(rendered["rows"][0][:5], ["scanner", "Vypnutá", "0 MiB", "0,0 %", "0"])
        self.assertIn("Schválenie: neznáme", rendered["text"])
        self.assertIn("PSS: nedostupné", rendered["text"])

    def test_server_tab_prioritizes_failed_rows_on_older_ram_sorted_payloads(self):
        view = self.incident()
        for key in ("guard", "alert_count", "pss_state"):
            view.pop(key, None)
        view["services"].sort(key=lambda s: -(s["memory_mb"] or 0))
        rendered = self.render(view)
        self.assertEqual(rendered["rows"][0][0], "collection-guard")
        self.assertIn("Schválenie: neznáme", rendered["text"])
        self.assertNotIn("Upozornenia monitora: 0", rendered["text"])

    def scanner_process(self, pid):
        directory = self.proc / str(pid)
        directory.mkdir()
        (directory / "cgroup").write_text("0::/system.slice/surebet-server-scanner.service\n")
        (directory / "smaps_rollup").write_text("Pss: 0 kB\n")
        return directory

    def test_safety_unknown_second_membership_prevents_complete_pss(self):
        self.scanner_process(31)
        second = self.scanner_process(32)
        group = self.root / "sys/fs/cgroup/system.slice/surebet-server-scanner.service"
        group.mkdir(parents=True)
        shows = {"scanner": "ActiveState=active\nTasksCurrent=2\nMemoryCurrent=1048576"}
        (second / "cgroup").unlink()
        for source in ("proc", "cgroup.procs"):
            with self.subTest(source=source):
                if source == "cgroup.procs":
                    (group / source).write_text("31\n32\n")
                self.now += 60
                view = self.collect(shows)
                self.assertEqual(view["pss_state"], "partial")
                self.assertEqual(view["services"][0]["memory_mb"], 1)
                self.assertEqual([p["pid"] for p in self.status["memory"]["processes"]], [31])
                self.now += 15
                self.assertEqual(self.collect(shows)["pss_state"], "partial")
        (second / "cgroup").write_text("0::/system.slice/surebet-server-scanner.service\n")
        self.now += 60
        self.assertEqual(self.collect(shows)["pss_state"], "available")

    def test_safety_incomplete_pid_enumeration_is_not_full_coverage(self):
        first = self.scanner_process(31)
        (first / "status").write_text("Threads: 2\n")
        group = self.root / "sys/fs/cgroup/system.slice/surebet-server-scanner.service"
        group.mkdir(parents=True)
        (group / "cgroup.procs").write_text("31\ninvalid\n")
        shows = {"scanner": "ActiveState=active\nTasksCurrent=2"}
        with self.subTest(source="invalid"):
            self.assertEqual(self.collect(shows)["pss_state"], "partial")
        (group / "cgroup.procs").write_text("31\n")
        self.now += 60
        # TasksCurrent counts threads. Another unit reporting tasks but no visible PID is a gap.
        self.assertEqual(self.collect(shows)["pss_state"], "available")
        self.now += 60
        shows["gateway"] = "ActiveState=active\nTasksCurrent=1"
        self.assertEqual(self.collect(shows)["pss_state"], "partial")

    def test_safety_unaccounted_tasks_prevent_full_pss_even_with_a_readable_pid(self):
        first = self.scanner_process(31)
        shows = {"scanner": "ActiveState=active\nTasksCurrent=2"}
        for threads in (None, 1, 2):
            with self.subTest(threads=threads):
                if threads:
                    (first / "status").write_text(f"Threads: {threads}\n")
                self.now += 60
                self.assertEqual(self.collect(shows)["pss_state"], "available" if threads == 2 else "partial")

    def test_nested_cgroup_without_tasks_includes_the_whole_proc_tree(self):
        self.scanner_process(31)
        child = self.scanner_process(32)
        rel = "system.slice/nested.slice/surebet-server-scanner.service"
        (self.proc / "31/cgroup").write_text(f"0::/{rel}\n")
        (child / "cgroup").write_text(f"0::/{rel}/part/sub\n")
        group = self.root / "sys/fs/cgroup" / rel
        (group / "part/sub").mkdir(parents=True)
        (group / "part/sub/cgroup.procs").write_text("32\n")
        (group / "cgroup.procs").write_text("31\n")
        shows = {"scanner": f"ActiveState=active\nControlGroup=/{rel}"}
        for elapsed in (0, 15):
            self.now += elapsed
            with self.subTest(elapsed=elapsed):
                self.assertEqual(self.collect(shows)["pss_state"], "available")
                self.assertEqual([p["pid"] for p in self.status["memory"]["processes"]], [31, 32])
        (group / "cgroup.procs").unlink()
        self.now += 60
        self.assertEqual(self.collect(shows)["pss_state"], "available")
        self.assertEqual([p["pid"] for p in self.status["memory"]["processes"]], [31, 32])

    def test_chromium_totals_precede_display_cap_and_follow_process_churn(self):
        from ...server.ram_history import DurableRamHistory
        unit = "surebet-server-browser@prematch.service"
        rel = f"system.slice/browsers.slice/{unit}"
        group = self.root / "sys/fs/cgroup" / rel
        group.mkdir(parents=True)
        (group / "cgroup.procs").write_text("31\n31\n")
        (group / "pids.current").write_text("254\n")
        for pid in range(31, 284):
            directory = self.scanner_process(pid)
            suffix = "" if pid == 31 else "/renderer/sub"
            (directory / "cgroup").write_text(f"0::/{rel}{suffix}\n")
            (directory / "smaps_rollup").write_text("Rss: 1024 kB\nPss: 512 kB\n")
            (directory / "status").write_text(f"Threads: {2 if pid == 31 else 1}\n")
        # A previous systemctl query counted more tasks. Use the same-scan v2 count.
        shows = {"browser@prematch": f"ActiveState=active\nMainPID=31\nControlGroup=/{rel}\nTasksCurrent=260"}
        history = DurableRamHistory(self.root / "ram-history")
        view = self.collect(shows, ram_history=history)
        mem = self.status["memory"]
        self.assertEqual(len(mem["processes"]), 40)
        self.assertIs(mem["processes_truncated"], True)
        self.assertFalse(mem["durable"]["incomplete"].get("rss_partial"))
        self.assertEqual(view["pss_state"], "available")
        self.assertEqual(view["services"][0].get("rss_mb"), 253)
        self.assertEqual(view["services"][0]["pss_mb"], 126.5)
        self.assertEqual(view["services"][0]["pids"], 253)
        self.assertIn("PSS 126,5 MiB", self.render(view)["text"])
        self.assertNotIn("PSS 126,5 MiB", self.render(view, elapsed=61)["text"])
        path, = (self.root / "ram-history").glob("rss-*.ndjson")
        self.assertEqual(json.loads(path.read_text())["u"][unit], [253, 126.5])
        shutil.rmtree(self.proc / "32")
        self.now += 15
        self.assertEqual(self.collect(shows, ram_history=history)["services"][0]["pids"], 253)
        self.assertEqual(len(path.read_text().splitlines()), 1)
        self.now += 45
        (group / "pids.current").write_text("253\n")
        self.assertEqual(self.collect(shows, ram_history=history)["services"][0]["pids"], 252)
        self.assertEqual(json.loads(path.read_text().splitlines()[-1])["u"][unit], [252, 126])

    def test_global_preview_limit_does_not_clip_service_totals_or_round_each_pid(self):
        shows = {}
        for i in range(7):
            shows[f"worker{i}"] = "ActiveState=active"
            for pid in range(100 + i * 40, 140 + i * 40):
                directory = self.scanner_process(pid)
                (directory / "cgroup").write_text(f"0::/system.slice/surebet-server-worker{i}.service\n")
                (directory / "smaps_rollup").write_text("Rss: 512 kB\nPss: 32 kB\n")
        view = self.collect(shows)
        self.assertEqual(len(self.status["memory"]["processes"]), 240)
        self.assertEqual(view["pss_state"], "available")
        self.assertEqual([r["pss_mb"] for r in view["services"]], [1.25] * 7)

    def test_incomplete_metric_is_null_for_the_unit_and_durable_sample(self):
        from ...server.ram_history import DurableRamHistory
        first = self.scanner_process(31)
        (first / "smaps_rollup").write_text("Rss: 2048 kB\nPss: 1024 kB\n")
        second = self.scanner_process(32)
        (second / "smaps_rollup").write_text("Pss: 0 bogus\n")
        (second / "status").write_text("VmRSS: 512 kB\n")
        hist = DurableRamHistory(self.root / "ram-history")
        shows = {"scanner": "ActiveState=active\nMainPID=31"}
        for elapsed in (0, 15):
            self.now += elapsed
            view = self.collect(shows, ram_history=hist)
            self.assertEqual(view["pss_state"], "partial")
            self.assertTrue(self.status["memory"]["durable"]["incomplete"]["rss_partial"])
            row, = view["services"]
            self.assertEqual((row["rss_mb"], row["pss_mb"], row["pss_pids"]), (2.5, None, 1))
            self.assertIn("PSS –", self.render(view)["text"])
        path, = (self.root / "ram-history").glob("rss-*.ndjson")
        self.assertEqual(json.loads(path.read_text())["u"]["surebet-server-scanner.service"], [2.5, None])
        self.now += 30
        self.collect(shows, ram_history=hist)
        expired = self.d.snapshot(self.now + 15)
        self.assertIsNone(expired["services"][0].get("rss_mb"))
        self.assertNotIn("RSS 2,5 MiB", self.render(self.d.snapshot(self.now), elapsed=15)["text"])

    def test_overlapping_control_groups_have_one_owner_per_pid(self):
        for pid, suffix in ((31, ""), (32, "/child/sub"), (33, "-outside")):
            d = self.scanner_process(pid)
            (d / "cgroup").write_text(f"0::/group{suffix}\n")
            (d / "smaps_rollup").write_text("Rss: 2048 kB\nPss: 1024 kB\n")
        view = self.collect({"scanner": "ActiveState=active\nControlGroup=/group\nTasksCurrent=2",
                             "gateway": "ActiveState=active\nControlGroup=/group/child\nTasksCurrent=1"})
        self.assertEqual(sorted(r["pid"] for r in self.status["memory"]["processes"]), [31, 32])
        self.assertEqual([s["pss_mb"] for s in view["services"]], [1, 1])

    def test_denied_rollup_is_distinct_from_missing_and_does_not_hide_other_services(self):
        guard = "surebet-server-collection-guard.service"
        self.scanner_process(31)
        directory = self.scanner_process(32)
        (directory / "cgroup").write_text(f"0::/system.slice/{guard}\n")
        (directory / "status").write_text("VmRSS: 512 kB\n")
        read = Path.read_text

        def denied(path, *args, **kwargs):
            if path == directory / "smaps_rollup":
                raise PermissionError("private_marker")
            return read(path, *args, **kwargs)

        with patch.object(Path, "read_text", denied):
            view = self.collect({"scanner": "ActiveState=active\nMainPID=31",
                                 "collection-guard": "ActiveState=active\nMainPID=32"})
        self.assertEqual(view["pss_state"], "partial")
        self.assertEqual(self.status["memory"]["process_totals"][guard].get("smaps_denied"), 1)
        by_name = {s["name"]: s for s in view["services"]}
        self.assertEqual(by_name["scanner"]["pss_mb"], 0)
        self.assertEqual(by_name["collection-guard"]["rss_mb"], .5)
        self.assertIsNone(by_name["collection-guard"]["pss_mb"])
        self.assertNotIn("smaps_denied", json.dumps(view))

    def test_unrelated_unknown_pid_does_not_erase_a_proven_complete_tree(self):
        self.scanner_process(31)
        (self.proc / "32").mkdir()
        group = self.root / "sys/fs/cgroup/system.slice/surebet-server-scanner.service"
        group.mkdir(parents=True)
        (group / "pids.current").write_text("1\n")
        (group / "cgroup.procs").write_text("31\n")
        view = self.collect({"scanner": "ActiveState=active\nMainPID=31"})
        self.assertEqual(view["services"][0]["pss_mb"], 0)
        self.assertEqual(view["pss_state"], "available")

    def test_held_totals_do_not_cross_main_pid_change(self):
        from ...server.ram_history import DurableRamHistory
        history = DurableRamHistory(self.root / "ram-history")
        self.scanner_process(31)
        self.collect({"scanner": "ActiveState=active\nMainPID=31"}, ram_history=history)
        self.now += 15
        view = self.collect({"scanner": "ActiveState=active\nMainPID=32"}, ram_history=history)
        self.assertEqual(view["pss_state"], "unavailable")
        self.assertIsNone(view["services"][0].get("pss_mb"))
        self.assertTrue(self.status["memory"]["durable"]["incomplete"].get("rss_partial"))

    def test_held_totals_only_republish_valid_measurements(self):
        from ...server.ram_history import DurableRamHistory
        ram = DurableRamHistory(self.root / "ram-history")
        shows = {"scanner": "ActiveState=active\nMainPID=31"}
        (self.scanner_process(31) / "status").write_text("VmRSS: 512 kB\n")
        self.collect(shows, ram_history=ram)
        prior = json.loads(self.history.read_text())
        total, = prior["process_totals"].values()
        total.update(extra="private_marker", pss_pids=True)
        self.history.write_text(json.dumps(prior))
        self.now += 15
        view = self.collect(shows, ram_history=ram)
        self.assertNotIn("private_marker", json.dumps(self.status["memory"]["process_totals"]))
        self.assertIsNone(view["services"][0].get("pss_mb"))
        self.assertTrue(self.status["memory"]["durable"]["incomplete"]["rss_partial"])

    def test_native_response_window_counts_the_response_not_stop_or_pause_replays(self):
        from ...ingestion.tests import Clock, _Resp, _Seq
        from ...ingestion.transport.http import PoliteHTTP
        for code in (403, 429):
            with self.subTest(code=code):
                clock = Clock(self.now - 10)
                session = _Seq(clock, [_Resp(code, headers={"Retry-After": "120"})])
                http = PoliteHTTP("https://fixture.invalid", {}, "test", session=session, clock=clock,
                                  rate_wait=lambda *_: None)
                with self.assertLogs(level="WARNING"):
                    http.get("/test")
                    http.get("/test")
                expected = dict(pid=os.getpid(), since=self.now - 10, at=clock.t, responses=1,
                                http_403=int(code == 403), http_429=int(code == 429))
                for _ in range(2):
                    self.assertEqual(http.stats()["metrics"].get("http_window"), expected)
                clock.t += 61
                self.assertIsNone(http.stats()["metrics"]["http_window"])

    def test_native_overflow_stays_unknown_until_evicted_response_leaves_window(self):
        from ...ingestion.tests import Clock
        from ...ingestion.transport.http import PoliteHTTP
        clock = Clock(self.now)
        with patch("surebet.ingestion.transport.http.METRIC_SAMPLES", 2):
            http = PoliteHTTP("https://fixture.invalid", {}, "test", clock=clock)
        for code in (403, 429, 200):
            http._record("fixture", "observed", clock.t, clock.t, 0, 0, code)
            clock.t += 1
        clock.t = self.now + 60
        self.assertIsNone(http.metrics()["http_window"])
        clock.t += 1
        window = http.metrics()["http_window"]
        self.assertEqual((window["responses"], window["http_403"], window["http_429"]), (2, 0, 1))

    def test_native_and_cdp_windows_are_snapshots_not_deltas_or_log_matches(self):
        from ...ingestion.registry import infos
        sample = dict(at=self.now - 48, since=self.now - 108, responses=17, http_403=2, http_429=0)
        http = {"metrics": {"http_window": dict(sample, pid=72)}, "last_error": "private_marker 429"}
        (self.root / "fortuna").mkdir()
        (self.root / "fortuna/ingest_status.json").write_text(json.dumps({
            "bookmakers": {"fortuna": {"bookmaker": "FortunaSK", "adapter": {
                "prematch": {"http": http}, "live": {"http": http}, "metrics": http["metrics"]}}}}))
        cdp = self.root / "automat/prematch"
        cdp.mkdir(parents=True)
        (cdp / "status.json").write_text(json.dumps({"denied": {"chance": 403}, "http_windows": {
            "nike": dict(sample, pid=73, http_429=4, secret="private_marker"),
            "fortuna": dict(sample, pid=73, http_403=3), "private_marker": dict(sample, pid=73)}}))
        shows = {"fortuna": "ActiveState=active\nMainPID=72", "automat@prematch": "ActiveState=active\nMainPID=73"}
        for elapsed in (0, 5):
            self.now += elapsed
            view = self.collect(shows)
            self.assertEqual(self.status.get("http_sources", {}).get("fortuna"), sample)
            self.assertEqual(self.status["http_sources"]["nike"], dict(sample, http_429=4))
            self.assertNotIn("private_marker", json.dumps(self.status["http_sources"]))
            by_key = {row["key"]: row for row in view["http_sources"]}
            self.assertEqual(set(by_key), {k for k, info in infos().items() if info.prematch})
            self.assertEqual((by_key["nike"]["http_403"], by_key["nike"]["http_429"]), (2, 4))
            self.assertIsNone(by_key["chance"]["http_403"])
            self.assertEqual(by_key["fortuna"]["http_429"], 0)
            text = self.render(view)["text"]
            self.assertIn("HTTP 403", text)
            self.assertIn("HTTP 429", text)
            self.assertIn("NikeSK CDP 2 4", text)
            self.assertIn("FortunaSK HTTP 2 0", text)
            self.assertIn("ChanceSK CDP – –", text)
        self.assertIn("NikeSK CDP – –", self.render(view, elapsed=8)["text"])
        self.assertTrue(all(row["http_403"] is None for row in self.d.snapshot(self.now + 8)["http_sources"]))
        self.assertFalse(self.d.snapshot(self.now + 46)["http_sources"])

    def test_http_written_during_monitor_io_reaches_inspector_without_redating_host(self):
        from ...server import http_status, monitor
        native = self.root / "fortuna"
        cdp = self.root / "automat/prematch"
        native.mkdir()
        cdp.mkdir(parents=True)
        units = {"surebet-server-fortuna.service": 72, "surebet-server-automat@prematch.service": 73}
        read = http_status._read
        clock = SimpleNamespace(time=lambda: self.now)

        def finish_tick(_):
            raise StopIteration

        clock.sleep = finish_tick

        def systemctl(argv, **kwargs):
            self.now += 1
            return subprocess.CompletedProcess(argv, 0, f"ActiveState=active\nMainPID={units[argv[2]]}", "")

        def window(at, code, pid=73):
            return dict(pid=pid, at=at, since=at - 10, responses=1,
                        http_403=int(code == 403), http_429=int(code == 429))

        def read_during_publication(root, *parts):
            if parts[-1] == "ingest_status.json":
                http = {"metrics": {"http_window": window(self.now, 403, 72)}}
                (native / parts[-1]).write_text(json.dumps({"bookmakers": {"fortuna": {
                    "bookmaker": "FortunaSK", "adapter": {"prematch": {"http": http}}}}}))
            else:
                self.now += 2
                (cdp / parts[-1]).write_text(json.dumps({"http_windows": {
                    "nike": window(self.now, 429), "chance": window(self.now + .25, 403),
                    "doxxbet": window(self.now - 60, 403), "synottip": window(self.now - 59, 200)}}))
            return read(root, *parts)

        baseline = self.now
        for interval in (0, 15):
            with self.subTest(interval=interval), patch.object(monitor, "time", clock), \
                    patch.object(monitor, "list_units", return_value=list(units)), \
                    patch.object(monitor.subprocess, "run", systemctl), \
                    patch.object(monitor, "read_guard_journal", return_value=(None, None)), \
                    patch.object(http_status, "_read", read_during_publication):
                start = self.now = baseline + interval * 10
                args = ["--interval", str(interval), "--out", str(self.path), "--history", str(self.history),
                        "--proc-root", str(self.proc), "--disk-path", str(self.root)]
                if interval:
                    with self.assertRaises(StopIteration):
                        monitor.main(args)
                else:
                    self.assertEqual(monitor.main(args), 0)
                raw = json.loads(self.path.read_text())
                self.assertEqual((raw["at"], raw["memory"]["processes_at"]), (start, start))
                self.now += .5
                view = self.view()
                rows = {r["key"]: r for r in view["http_sources"]}
                self.assertEqual(rows["fortuna"]["http_403"], 1)
                self.assertEqual(rows["nike"]["http_429"], 1)
                self.assertIsNone(raw["http_sources"]["chance"])  # future at read, past at Inspector
                self.assertIsNone(raw["http_sources"]["doxxbet"])  # exactly 60 s old
                self.assertEqual(rows["nike"]["expires_at"], start + 64)
                self.assertEqual(rows["synottip"]["http_429"], 0)
                self.assertEqual(view["pss_expires_at"], start + 60)
                later = self.d.snapshot(start + 5)
                self.assertIsNone(next(r for r in later["http_sources"] if r["key"] == "synottip")["http_429"])
                self.assertEqual(self.d.snapshot(start + 45.1)["monitor_state"], "stale")
                # A modified timestamp after the monitor's final read stays invalid
                # even if it is in the past by the time the Inspector reads it.
                raw["http_sources"]["nike"]["at"] = start + 4.25
                self.path.write_text(json.dumps(raw))
                self.assertIsNone(next(r for r in self.view()["http_sources"] if r["key"] == "nike")["http_429"])

    def test_inspector_timestamps_its_status_read_after_concurrent_publication(self):
        from . import resources
        directory = self.root / "automat/prematch"
        directory.mkdir(parents=True)
        at = self.now
        window = dict(at=at, since=at - 1, pid=73, responses=1, http_403=0, http_429=1)
        (directory / "status.json").write_text(json.dumps({"http_windows": {"nike": window}}))
        self.collect({"automat@prematch": "ActiveState=active\nMainPID=73"})
        d = resources.ResourceDiagnostics(self.path, proc=self.proc)
        read = resources.read_json

        def read_status(*args):
            self.now = at + .5
            d._stop.set()  # run exactly one real worker iteration
            return read(*args)

        self.now = at - 1
        with patch.object(resources, "time", SimpleNamespace(time=lambda: self.now)), \
                patch.object(resources, "read_json", read_status):
            d._run()
        view = d.snapshot(self.now)
        self.assertEqual(view["monitor_state"], "fresh")
        self.assertIn(("nike", 1), [(r["key"], r["http_429"]) for r in view["http_sources"]])
        self.assertEqual(view["host_at"], at)
        self.assertEqual(d.snapshot(at + 45.1)["monitor_state"], "stale")
        d.sample(at - 1)  # explicit clocks must not consult the wall clock
        self.assertFalse(d.snapshot(at - 1)["http_sources"])
        self.assertNotEqual(d.snapshot(at + 1)["monitor_state"], "fresh")

    def test_atomic_replacement_between_open_and_stat_reads_complete_new_status(self):
        directory = self.root / "automat/prematch"
        directory.mkdir(parents=True)
        target = directory / "status.json"
        target.write_text("{}")
        window = dict(at=self.now, since=self.now - 1, pid=73, responses=1, http_403=1, http_429=0)
        replacement = directory / "next"
        replacement.write_text(json.dumps({"http_windows": {"nike": window}}))
        original = os.open

        def replace_on_open(name, *args, **kwargs):
            fd = original(name, *args, **kwargs)
            if name == "status.json" and replacement.exists():
                replacement.replace(target)
            return fd

        with patch.object(os, "open", replace_on_open):
            view = self.collect({"automat@prematch": "ActiveState=active\nMainPID=73"})
        self.assertEqual(next(r for r in view["http_sources"] if r["key"] == "nike")["http_403"], 1)

    def test_window_rejects_bad_counts_stale_data_old_process_and_ambiguous_meters(self):
        base = self.root / "automat"
        (base / "one").mkdir(parents=True)
        file = base / "one/status.json"
        shows = {"automat@one": "ActiveState=active\nMainPID=72"}
        good = dict(at=self.now, since=self.now - 12, responses=1, http_403=0, http_429=1, pid=72)
        self.assertIn("http_sources", self.collect(shows))
        for bad in (dict(pid=73), dict(at=self.now + 1), dict(at=self.now - 61, since=self.now - 71),
                    dict(since=self.now - 61), dict(http_403=1), dict(http_429=False), dict(http_403=-1),
                    dict(responses=0), dict(http_429=None), dict(http_429=1.5)):
            with self.subTest(bad=bad):
                file.write_text(json.dumps({"http_windows": {"nike": {**good, **bad}}}))
                view = self.collect(shows)
                self.assertIsNone(next(row for row in view["http_sources"] if row["key"] == "nike")["http_429"])
        file.write_text(json.dumps({"http_windows": {"nike": good}}))
        (base / "two").mkdir()
        (base / "two/status.json").write_text(json.dumps({"http_windows": {"nike": dict(good, pid=73)}}))
        self.collect({**shows, "automat@two": "ActiveState=active\nMainPID=73"})
        self.assertIsNone(self.status["http_sources"]["nike"])
        file.rename(self.root / "elsewhere")
        file.symlink_to(self.root / "elsewhere")
        self.collect(shows)
        self.assertIsNone(self.status["http_sources"]["nike"])

    def test_tipos_native_layout_and_host_status_whitelist(self):
        sample = dict(at=self.now, since=self.now - 2, responses=2, http_403=0, http_429=0)
        (self.root / "tipos").mkdir()
        (self.root / "tipos/ingest_status.json").write_text(json.dumps({
            "bookmakers": {"tipos": {"bookmaker": "Tipos", "adapter": {
                "http": {"prematch": {"metrics": {"http_window": dict(sample, pid=81)}}}}}}}))
        self.collect({"tipos": "ActiveState=active\nMainPID=81"})
        self.assertEqual(self.status.get("http_sources", {}).get("tipos"), sample)
        self.status["http_sources"].update(private_marker=sample, tipos=dict(sample, http_403="private_marker"))
        self.path.write_text(json.dumps(self.status))
        row = next(r for r in self.view()["http_sources"] if r["key"] == "tipos")
        self.assertIsNone(row["http_403"])

    def test_safety_replayed_snapshot_cannot_renew_approval(self):
        self.approval.touch()
        view = self.collect({"collection-guard": "ActiveState=active"})
        self.assertIn("Schválenie: áno", self.render([view] * 4, elapsed=45)["text"])
        self.assertIn("Schválenie: neznáme", self.render([view] * 4, elapsed=46)["text"])

    def test_safety_unmount_clears_the_timeout_of_a_stalled_poll(self):
        rendered = self.render(self.incident(), elapsed=16)
        self.assertIn("Schválenie: nie", rendered["text"])
        self.assertEqual(rendered["pendingTimers"], 0)

    def test_safety_bounded_proc_walk_never_traverses_delegated_subtree(self):
        from ...server import monitor
        self.scanner_process(31)
        unit = "surebet-server-scanner.service"
        group = self.root / "sys/fs/cgroup/system.slice" / unit
        group.mkdir(parents=True)
        (group / "cgroup.procs").write_text("31\n")
        for error in (False, True):
            with self.subTest(error=error):
                def entries(directory):
                    self.assertEqual(directory, self.proc)
                    if error:
                        raise PermissionError
                    for pid in range(31, 31 + monitor.PROCESS_WALK_MAX + 1):
                        yield SimpleNamespace(name=str(pid), is_symlink=lambda: False)
                    self.fail("unbounded directory scan")

                with patch.object(monitor.os, "scandir", lambda d: nullcontext(entries(d))):
                    rows, _, incomplete = monitor.scan_processes(str(self.proc), [unit], self.now)
                self.assertEqual([r["pid"] for r in rows], [] if error else [31])
                self.assertTrue(incomplete)

    def test_safety_older_host_or_replayed_approval_after_loss_of_evidence(self):
        self.approval.touch()
        view = self.collect({"collection-guard": "ActiveState=active"})
        denied = {**view, "guard": {**view["guard"], "approved": False}}
        newer = {**view, "now": self.now + 15}
        older = {**newer, "sampled_at": self.now + 15, "host_at": self.now - 1}
        for prior in (denied, {**view, "monitor_state": "unavailable"}, {**view, "state": "stale"}):
            for after in (older, view):
                with self.subTest(state=prior["monitor_state"], host=after["host_at"]):
                    self.assertNotIn("Schválenie: áno", self.render([prior, after], elapsed=15)["text"])
        self.assertIn("Schválenie: áno", self.render([denied, newer], elapsed=15)["text"])

    def test_safety_response_latency_consumes_pss_and_monitor_lifetime(self):
        self.scanner_process(31)
        self.approval.touch()
        shows = {"scanner": "ActiveState=active", "collection-guard": "ActiveState=active"}
        self.collect(shows)
        self.now += 45
        self.collect(shows)
        for age, expected in ((14, "áno"), (44, "neznáme")):
            with self.subTest(age=age):
                text = self.render({"delay": 2, "view": self.d.snapshot(self.now + age)})["text"]
                self.assertIn("PSS: nedostupné", text)
                self.assertIn("Schválenie: " + expected, text)

    def test_safety_pss_expires_while_newer_host_sample_is_still_fresh(self):
        self.scanner_process(31)
        shows = {"scanner": "ActiveState=active"}
        self.collect(shows)
        self.now += 45
        self.assertEqual(self.collect(shows)["pss_state"], "available")
        self.assertEqual(self.d.snapshot(self.now + 14)["pss_state"], "available")
        view = self.d.snapshot(self.now + 15)
        self.assertEqual(view["monitor_state"], "fresh")
        self.assertEqual(view["pss_state"], "unavailable")
        self.assertIn("PSS: nedostupné", self.render(view)["text"])
        self.d.sample(self.now + 20)
        self.assertEqual(self.d.snapshot(self.now + 20)["pss_state"], "unavailable")

    def test_safety_pss_expires_between_polls_without_expiring_the_guard(self):
        self.scanner_process(31)
        self.approval.touch()
        shows = {"scanner": "ActiveState=active", "collection-guard": "ActiveState=active"}
        self.collect(shows)
        self.now += 45
        self.collect(shows)
        view = self.d.snapshot(self.now + 14)
        self.assertIn("PSS: dostupné", self.render(view)["text"])
        text = self.render(view, elapsed=2)["text"]
        self.assertIn("PSS: nedostupné", text)
        self.assertIn("Schválenie: áno", text)

    def test_safety_history_cannot_renew_guard_approval(self):
        from ...server.monitor import build_status
        history = dict(guard_state="active", guard_approved=True, guard_stop_at=self.now - 100)
        with patch("platform.node", return_value="synthetic"):
            status, _ = build_status(self.now, {}, history, meminfo={}, load=[], disk={"free_mb": 2048},
                                     psi={}, swap_counters=(None, None), sizes=[])
        guard = status["memory"]["guard"]
        self.assertIsNone(guard["approved"])
        self.assertEqual(guard["state"], "unknown")
        self.assertEqual(guard["last_stop_at"], self.now - 100)

    def test_safety_old_monitor_cannot_show_current_approval_or_zero_alerts(self):
        self.approval.touch()
        view = self.collect({"collection-guard": "ActiveState=active"})
        for key in ("host_at", "sampled_at"):
            with self.subTest(key=key):
                text = self.render({**view, key: self.now - 46})["text"]
                self.assertIn("Schválenie: neznáme", text)
                self.assertNotIn("Upozornenia monitora: 0", text)
                self.assertNotIn("Dostatočná rezerva RAM", text)

    def test_safety_guard_expires_on_screen_before_the_next_poll(self):
        self.approval.touch()
        self.collect({"collection-guard": "ActiveState=active"})
        view = self.d.snapshot(self.now + 44)
        self.assertIn("Schválenie: áno", self.render(view)["text"])
        text = self.render(view, elapsed=2)["text"]
        self.assertIn("Schválenie: neznáme", text)
        self.assertNotIn("Upozornenia monitora: 0", text)

    def test_safety_unmeasured_ram_is_unknown_in_both_host_views(self):
        for field in ("", "MemAvailable: bad kB", "MemAvailable: -1 kB", "MemAvailable: 16384001 kB"):
            with self.subTest(field=field):
                (self.proc / "meminfo").write_text(f"MemTotal: 16384000 kB\n{field}\n")
                view = self.collect({})
                self.assertIsNone(self.status["host"]["mem_available_mb"])
                self.assertIsNone(self.status["memory"]["available_mb"])
                self.assertIsNone(json.loads(self.history.read_text())["samples"][-1]["available_mb"])
                self.assertIsNone(view["current"]["headroom_mb"])
                self.assertNotIn("available_mb", view["series"][-1])

    def test_safety_invalid_ram_cannot_reuse_a_cached_low_reserve(self):
        from ...server.monitor import build_status
        durable = {"available": True, "reserve": {"level": "critical", "headroom_mb": -1}}
        for value in (None, False, -1, float("nan"), 16001):
            with self.subTest(value=value), patch("platform.node", return_value="synthetic"):
                history = {}
                status, alerts = build_status(
                    self.now, {}, history, meminfo={"MemTotal": 16000, "MemAvailable": value},
                    load=[], disk={"free_mb": 2048}, psi={}, swap_counters=(None, None), sizes=[],
                    durable=durable)
                self.assertFalse(alerts)
                self.assertIsNone(status["host"]["mem_available_mb"])
                self.assertIsNone(history["samples"][-1]["available_mb"])
                self.assertEqual(status["memory"]["durable"]["reserve"]["level"], "unknown")

    def test_safety_invalid_ram_cannot_trigger_low_reserve_or_enter_durable_history(self):
        from ...server.monitor import collect_host_only
        from ...server.ram_history import DurableRamHistory
        directory = self.root / "ram-history"
        history = DurableRamHistory(directory)
        (self.proc / "pressure").mkdir()
        (self.proc / "pressure/cpu").write_text("some avg10=1.00\n")
        (self.scanner_process(31) / "status").write_text("VmRSS: 512 kB\n")
        shows = {"scanner": "ActiveState=active\nMemoryCurrent=1048576"}
        for value in ("0 MB", "0", "0 kB\nMemAvailable: 0 kB", "16384001 kB", "0 kB"):
            with self.subTest(value=value):
                self.now += 15
                (self.proc / "meminfo").write_text(f"MemTotal: 16384000 kB\nMemAvailable: {value}\n")
                collect_host_only(self.now - 5, str(self.proc), history)
                view = self.collect(shows, ram_history=history)
                measured = value == "0 kB"
                self.assertEqual(view["alert_count"], 1 if measured else 0)
                self.assertEqual(self.status["memory"]["durable"]["reserve"]["level"],
                                 "critical" if measured else "unknown")
                path, = directory.glob("host-*.ndjson")
                for line in path.read_text().splitlines()[-2:]:
                    self.assertEqual(json.loads(line).get("av"), 0 if measured else None)


class Samples(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.proc = self.root / "proc"
        (self.proc / "net").mkdir(parents=True)
        self.path = self.root / "status.json"
        self.now = 1_798_761_600
        self.body = {"schema": "surebet-host-status/1", "at": self.now,
                     "host": {"mem_total_mb": 24000, "hostname": "private_marker",
                              "disks": [{"total_mb": 75000, "free_mb": 35000, "path": "private_marker"}]},
                     "memory": {"available_mb": 9000, "durable": {
                         "ranges": {"24h": [{"at": self.now - 2000, "available_mb": 9400,
                                             "units_mb": {"private_marker": 12}}]}}},
                     "units": {"surebet-server-gateway.service": {"active": "active", "main_pid": 31,
                                "cpu_pct": 131, "memory_mb": 200, "since": "private_marker"},
                               "private_marker": {"active": "active"}}}

    def diagnostics(self):
        from .resources import ResourceDiagnostics
        return ResourceDiagnostics(self.path, proc=self.proc,
                                   quality_history=lambda minutes: {"points": [
                                       {"at": self.now - 1200, "resources": {"cpu_pct": 13}}]})

    def counters(self, n):
        (self.proc / "stat").write_text(f"cpu {n} 0 0 {3*n} 0 0 0 0\n")
        (self.proc / "net/dev").write_text(f"a\nb\n eth0: {n} 0 0 0 0 0 0 0 {2*n}\n")
        dev = self.root.stat().st_dev
        (self.proc / "diskstats").write_text(
            f"{os.major(dev)} {os.minor(dev)} volume 0 0 {n} 0 0 0 {n*2} 0 0 0 0\n")

    def test_cached_rates_history_reset_and_redaction(self):
        d = self.diagnostics()
        self.path.write_text(json.dumps(self.body))
        self.counters(100)
        d.sample(self.now)
        self.assertIsNone(d.snapshot(self.now)["current"]["read_bps"])
        self.counters(250)
        d.sample(self.now + 15)
        self.path.unlink()
        view = d.snapshot(self.now + 16)
        self.assertNotIn("private_marker", json.dumps(view))
        self.assertEqual(view["current"]["headroom_mb"], 808)
        self.assertEqual(view["current"]["cpu_pct"], 25)
        self.assertEqual(view["current"]["rx_bps"], 10)
        self.assertEqual(view["current"]["tx_bps"], 20)
        self.assertEqual(view["current"]["read_bps"], 5120)
        self.assertEqual(view["current"]["write_bps"], 10240)
        self.assertEqual(view["current"]["disk_free_mb"], 35000)
        self.assertEqual(view["series"][0]["cpu_pct"], 13)
        self.assertEqual(view["ram"]["24h"][0]["available_mb"], 9400)
        self.assertEqual(view["services"][0]["cpu_pct"], 131)
        self.assertIsNone(view["services"][0]["commit"])
        self.counters(5)
        d.sample(self.now + 30)
        current = d.snapshot(self.now + 30)["current"]
        for key in ("cpu_pct", "rx_bps", "read_bps", "headroom_mb"):
            self.assertIsNone(current[key])

    def test_48h_in_cached_snapshot_without_reading_again(self):
        directory = self.root / "ram-history"
        directory.mkdir()
        for hour in range(49):
            at = self.now - hour * 3600
            path = directory / time.strftime("host-%Y-%m-%d.ndjson", time.localtime(at))
            with path.open("a") as f:
                f.write(json.dumps({"at": at, "av": 10000, "cp": 2}) + "\n")
        d = self.diagnostics()
        d.sample(self.now)
        directory.rename(self.root / "away")
        view = d.snapshot(self.now + 3)
        self.assertEqual(len(view["ram"]["48h"]), 48)
        self.assertEqual(len(view["ram"]["14d"]), 8)
        d.sample(self.now + 840)
        self.assertEqual(d.snapshot(self.now + 840)["ram_history_at"], self.now)

    def test_wire_history_is_downsampled_at_source_without_changing_latest(self):
        d = self.diagnostics()
        for i in reversed(range(1, 1441)):
            d._record(self.now - i * 60, {"cpu_pct": 12, "rx_bps": 60})
        d.sample(self.now)
        history = d.snapshot(self.now)["series"]
        self.assertLessEqual(len(history), 271)
        self.assertEqual(history[-1]["at"], self.now)
        self.assertEqual(history[-60]["at"], self.now - 59 * 60)
        self.assertEqual(history[0]["cpu_pct"], 12)

    def test_wire_minute_alignment_at_realistic_drift_and_real_gap(self):
        from .resources import ResourceDiagnostics, _series_for_wire
        for interval in (15.001, 15.1, 15.234):
            d = ResourceDiagnostics()
            for i in range(6000):
                now = self.now + i * interval
                d._record(now, {"cpu_pct": 12})
                if 240 <= i < 360 or i == 5999:
                    wire = _series_for_wire(d._series, now)
                    self.assertLessEqual(len(wire), 271)
                    hour = [p["at"] for p in wire if p["at"] >= now - 3600]
                    self.assertLessEqual(max(b - a for a, b in zip(hour, hour[1:])), 105)
                    self.assertLessEqual(hour[0] - (now - 3600), 105)
            d._record(now + 240, {"cpu_pct": 33})
            history = _series_for_wire(d._series, now + 240)
            self.assertGreater(history[-1]["at"] - history[-2]["at"], 105)

    def test_host_history_incomplete_ignores_other_streams(self):
        from .resources import _ram_ranges
        flags = {"readers": True, "svc": True, "rss": True, "rss_partial": True, "host": False}
        memory = {"durable": {"incomplete": flags}}
        self.assertIs(_ram_ranges(memory, self.now)[1], False)
        flags["host"] = True
        self.assertIs(_ram_ranges(memory, self.now)[1], True)

    def test_stale_monitor_or_sampler_never_claims_headroom(self):
        d = self.diagnostics()
        for offset in (-46, 1):
            self.path.write_text(json.dumps({**self.body, "at": self.now + offset}))
            d.sample(self.now)
            view = d.snapshot(self.now)
            self.assertIsNone(view["current"]["headroom_mb"])
            self.assertEqual(view["services"], [])
        self.body["memory"]["available_mb"] = 8000
        self.path.write_text(json.dumps(self.body))
        d.sample(self.now)
        self.assertEqual(d.snapshot(self.now)["current"]["headroom_mb"], -192)
        stale = d.snapshot(self.now + 60)
        self.assertEqual(stale["state"], "stale")
        self.assertIsNone(stale["current"]["headroom_mb"])
        self.assertEqual(stale["services"], [])
        self.assertEqual(stale["backup"]["state"], "unavailable")

    def test_redact_sensitive_unit_names_and_exclude_unknown_revisions(self):
        self.body["units"]["surebet-server-secret-marker.service"] = {"active": "active"}
        self.body["units"]["surebet-server-job-1234567.service"] = {"active": "active"}
        self.path.write_text(json.dumps(self.body))
        d = self.diagnostics()
        d.sample(self.now)
        view = d.snapshot(self.now)
        self.assertEqual([s["name"] for s in view["services"]], ["gateway"])
        self.assertIsNone(view["drift"])

    def test_drift_requires_evidence_bound_to_a_live_unit(self):
        d = self.diagnostics()
        for i, unit in enumerate(("gateway", "scanner", "inspector"), 31):
            name = f"surebet-server-{unit}.service"
            self.body["units"][name] = {"active": "active", "main_pid": i}
            pid = self.proc / str(i)
            pid.mkdir()
            (pid / "cgroup").write_text("0::/system.slice/" + (name if i != 33 else "other.service"))
            sha = ("a" if i == 31 else "b") * 40
            release = f"/opt/surebet-server/releases/{sha}"
            target = pid / "root" / release[1:]
            target.mkdir(parents=True)
            (target / "REVISION").write_text(sha + "\n")
            (pid / "environ").write_bytes(f"PYTHONPATH={release}\0OTHER=private_marker\0".encode())
        self.path.write_text(json.dumps(self.body))
        d.sample(self.now)
        view = d.snapshot(self.now)
        self.assertIs(view["drift"], True)
        self.assertEqual({s["name"]: s["commit"] for s in view["services"]},
                         {"gateway": "a"*12, "scanner": "b"*12, "inspector": None})
        self.assertNotIn("private_marker", json.dumps(view))

        # A short SHA that matches the prefix of a longer one is inconclusive.
        revision = self.proc / "32/root/opt/surebet-server/releases" / ("b" * 40) / "REVISION"
        revision.write_text("a" * 8 + "\n")
        d.sample(self.now)
        self.assertIsNone(d.snapshot(self.now)["drift"])
        revision.write_text("a" * 40 + "\n")
        d.sample(self.now)
        self.assertIs(d.snapshot(self.now)["drift"], False)
        (self.proc / "32/environ").write_bytes(b"PYTHONPATH=/opt/surebet-server/current\0")
        d.sample(self.now)
        self.assertIsNone(d.snapshot(self.now)["drift"])

    def test_template_units_accept_only_matching_systemd_slice_and_release(self):
        name = "surebet-server-browser@worker.service"
        self.body["units"] = {name: {"active": "active", "main_pid": 31}}
        self.path.write_text(json.dumps(self.body))
        pid = self.proc / "31"
        release = "/opt/surebet-server/releases/actual-release"
        root = pid / "root" / release[1:]
        root.mkdir(parents=True)
        (root / "REVISION").write_text("a" * 40 + "\n")
        (pid / "environ").write_bytes(f"PYTHONPATH={release}\0".encode())
        d = self.diagnostics()
        for slice_name, expected in ((r"system-surebet\x2dserver\x2dbrowser.slice", "a" * 12),
                                     ("mismatch.slice", None)):
            (pid / "cgroup").write_text(f"0::/system.slice/{slice_name}/{name}\n")
            d.sample(self.now)
            services = d.snapshot(self.now)["services"]
            self.assertEqual([s["name"] for s in services], ["browser@worker"])
            self.assertEqual(services[0]["commit"], expected)

    def test_invalid_disk_free_does_not_exceed_capacity(self):
        self.body["host"]["disks"][0]["free_mb"] = 99999
        self.path.write_text(json.dumps(self.body))
        d = self.diagnostics()
        d.sample(self.now)
        self.assertIsNone(d.snapshot(self.now)["current"]["disk_free_mb"])
