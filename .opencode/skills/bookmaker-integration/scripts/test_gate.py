"""Offline regressions for the integration skill. Does not start any collectors."""
import gzip
import http.client
import importlib.util
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parents[3]


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gate = load_script("check_integration")
checker = load_script("check_inspector")


class InspectorIsolation(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.trap = checker.Trap()
        self.stack.callback(self.trap.close)

    def inspector(self, export_url):
        work = self.stack.enter_context(tempfile.TemporaryDirectory())
        inspector = checker.Inspector(ROOT, "", export_url, work, self.trap)
        self.stack.callback(inspector.stop)
        return inspector

    def test_overlapping_inspectors_keep_their_own_listeners_and_history(self):
        with patch.object(sys, "path", [str(ROOT), *sys.path]):
            from surebet.ingestion import wire

        outside = Path(self.stack.enter_context(tempfile.TemporaryDirectory())) / "outside.sqlite3"
        running = {}
        for name in ("TestA", "TestB"):
            col = checker.Collector(name)
            col.state = {"prematch": {"ctl-1": checker.control_fixture()}}
            col.publish("prematch")
            export = self.stack.enter_context(wire.serve(col.store, port=0))
            self.stack.callback(export.shutdown)
            host, port = export.server_address
            with patch.dict(os.environ, SUREBET_ARB_HISTORY_DB=str(outside)):
                inspector = self.inspector(f"http://{host}:{port}")
                try:
                    inspector.start()  # First child stays up until both have served their own data.
                except checker.Fail:
                    self.fail(f"{name} could not start alongside {list(running)}")
            running[name] = inspector

        self.assertFalse(outside.exists())
        ports = set()
        for name, inspector in running.items():
            ports.update((inspector.port, inspector.ingest_port))
            checker.until(lambda: (row := inspector.book(name)) and row["state"] == "ok", name)
            status = inspector.get("/api/books")
            self.assertEqual([row["bookmaker"] for row in status["books"]], [name])
            self.assertEqual(Path(status["history_dir"]).resolve(), Path(inspector.workdir, "history").resolve())
            conn = http.client.HTTPConnection(checker.LOOPBACK, inspector.ingest_port, timeout=5)
            try:
                conn.request("GET", "/ingest/v1/hello")
                self.assertEqual(conn.getresponse().status, 401)
            finally:
                conn.close()
        self.assertEqual(len(ports), 4)
        self.assertEqual(self.trap.hits, 0)

    def test_failed_restart_never_contacts_a_previous_port(self):
        with patch.object(checker, "BOOT", "raise SystemExit(7)"):
            inspector = self.inspector(self.trap.url)
            # A different listener owns the previous address when the new child fails.
            inspector.port = urlsplit(self.trap.url).port
            with self.assertRaises(checker.Fail):
                inspector.start()
        self.assertEqual(self.trap.hits, 0)
        self.assertIsNone(inspector.proc)

    def test_startup_timeout_reaps_the_child(self):
        inspector = self.inspector(self.trap.url)
        receive = socket.recv_fds

        def short_deadline(channel, *args):
            nonlocal child
            child = inspector.proc
            channel.settimeout(0.1)
            return receive(channel, *args)

        child = None
        with patch.object(checker, "BOOT", "import signal; signal.pause()"), \
                patch.object(socket, "recv_fds", short_deadline), self.assertRaises(TimeoutError):
            inspector.start()
        self.assertIsNotNone(child.returncode)
        self.assertEqual(self.trap.hits, 0)


class IntegrationGate(unittest.TestCase):
    def test_scaffold_both_transports_and_no_overwrite(self):
        for mode, base in (("native", "BaseHttpAdapter"), ("cdp", "BaseChromeAdapter")):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                books = root / "surebet/bookmakers"
                books.mkdir(parents=True)
                (books / "__init__.py").touch()
                args = [sys.executable, str(SCRIPTS / "scaffold.py"), "example", "--bookmaker", "ExampleSK",
                        "--family", "Example", "--site", "https://example.invalid", "--mode", mode]
                result = subprocess.run(args, cwd=root, capture_output=True)
                self.assertEqual(result.returncode, 0)
                pkg = books / "example"
                for module in pkg.glob("*.py"):
                    compile(module.read_text(), str(module), "exec")
                # Import the generated code against the real shared contract, with a synthetic package path.
                subprocess.run([sys.executable, "-c", """
import sys
from pathlib import Path
from surebet import bookmakers
bookmakers.__path__.insert(0, str(Path("surebet/bookmakers").resolve()))
from surebet.bookmakers.example import INFO
assert "surebet.ingestion.adapter" not in sys.modules
assert INFO.collector_mode == sys.argv[1] and not INFO.live and INFO.session is None
from surebet.bookmakers.example.adapter import ExampleAdapter
assert sys.argv[2] in {t.__name__ for t in ExampleAdapter.__mro__}
""", mode, base], cwd=root, check=True, env={"PYTHONPATH": str(SCRIPTS.parents[3])})
                self.assertTrue(all((root / "docs/bookmakers/example" / name).is_file() for name in gate.DOCS))
                (pkg / "tests.py").write_text("preserve")
                self.assertEqual(subprocess.run(args, cwd=root, capture_output=True).returncode, 1)
                self.assertEqual((pkg / "tests.py").read_text(), "preserve")

    def test_gzip_and_raw_har_are_checked_without_echoing_content(self):
        self.assertTrue(hasattr(gate, "fixture_problem"))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "recording.json.gz")
            path.write_bytes(gzip.compress(b'{"authorization": "synthetic-marker"}'))
            problem = gate.fixture_problem(path)
            self.assertTrue(problem)
            self.assertNotIn("synthetic-marker", problem)
            path.write_bytes(gzip.compress(b'{"offers": []}'))
            self.assertIsNone(gate.fixture_problem(path))
            self.assertTrue(gate.fixture_problem(path.rename(Path(tmp, "recording.har.gz"))))

    def test_empty_generator_and_stale_or_extra_evidence_are_rejected(self):
        self.assertTrue(hasattr(gate, "recordings"))
        with self.assertRaises(ValueError):
            gate.recordings(iter(()))
        table = "| Záznam | Trhy |\n|---|---|\n| A | 12 |"
        self.assertTrue(gate.evidence_matches(table, table))
        self.assertFalse(gate.evidence_matches(table, table.replace("12", "13")))
        self.assertFalse(gate.evidence_matches(table, table + "\n| old | 0 |"))

    def test_all_discovers_unimportable_packages_and_unregistered_budget(self):
        self.assertTrue(hasattr(gate, "all_keys"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for key in ("active", "broken"):
                pkg = root / "surebet/bookmakers" / key
                pkg.mkdir(parents=True)
                (pkg / "__init__.py").write_text("raise RuntimeError")
            (root / "surebet/bookmakers/unregistered").mkdir()
            (root / "surebet/bookmakers/unregistered/adapter.py").touch()
            self.assertEqual(gate.all_keys(root, {"missing", "active"}),
                             ["active", "broken", "missing", "unregistered"])


if __name__ == "__main__":
    unittest.main()
