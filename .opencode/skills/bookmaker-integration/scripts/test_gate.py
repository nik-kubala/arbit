"""Offline regressions for the integration skill. Does not start any collectors."""
import gzip
import http.client
import importlib.util
import os
import signal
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

    def empty_inspector(self):
        with patch.object(sys, "path", [str(ROOT), *sys.path]):
            from surebet.ingestion import wire

        export = self.stack.enter_context(wire.serve(checker.Collector("Test").store, port=0))
        self.stack.callback(export.shutdown)
        return self.inspector(f"http://{checker.LOOPBACK}:{export.server_port}")

    def test_api_startup_retries_a_transient_timeout_on_the_same_child(self):
        inspector = self.empty_inspector()
        attempts = []
        request = http.client.HTTPConnection.request

        def noisy(connection, *args, **kwargs):
            attempts.append((inspector.proc.pid, connection.port))
            if len(attempts) == 1:
                raise TimeoutError
            return request(connection, *args, **kwargs)

        with patch.object(http.client.HTTPConnection, "request", noisy):
            inspector.start()
        self.assertEqual(attempts, [(inspector.proc.pid, inspector.port)] * 2)
        self.assertIn("books", inspector.get("/api/books"))

    def test_api_crash_keeps_the_exit_code_and_transport_error(self):
        inspector = self.empty_inspector()

        def crash(*args, **kwargs):
            inspector.proc.kill()
            inspector.proc.wait(timeout=5)
            raise ConnectionResetError

        with patch.object(http.client.HTTPConnection, "request", crash), \
                self.assertRaisesRegex(checker.Fail, f"rc {-signal.SIGKILL}") as caught:
            inspector.start()
        self.assertIsInstance(caught.exception.__cause__, ConnectionResetError)
        self.assertIsNone(inspector.proc)
        self.assertFalse(inspector.listeners)

    def test_inspector_exits_on_loss_of_its_private_owner_socket(self):
        inspector = self.empty_inspector()
        owner, child = socket.socketpair()
        with owner, child:
            cmd = [sys.executable, "-c", checker.BOOT, str(child.fileno()), *inspector.args]
            proc = subprocess.Popen(cmd, cwd=inspector.workdir, env=inspector.env, pass_fds=(child.fileno(),),
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                child.close()
                owner.settimeout(10)
                ready, listeners, _, _ = socket.recv_fds(owner, 1, 2)
                for fd in listeners:
                    os.close(fd)
                self.assertEqual((ready, len(listeners)), (b"R", 2))
                owner.close()  # Same EOF as the kernel closing the checker on SIGKILL.
                self.assertNotEqual(proc.wait(timeout=3), 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=5)

    def test_shutdown_timeout_does_not_replace_startup_cancellation(self):
        inspector = self.inspector(self.trap.url)
        wait = subprocess.Popen.wait
        killed = []

        def stall(proc, timeout=None):
            if timeout == 15:
                killed.append(proc)
                raise subprocess.TimeoutExpired("inspector", timeout)
            return wait(proc, timeout)

        with patch.object(socket, "recv_fds", side_effect=KeyboardInterrupt("cancelled")), \
                patch.object(subprocess.Popen, "wait", stall), self.assertRaisesRegex(KeyboardInterrupt, "cancelled"):
            inspector.start()
        self.assertEqual(len(killed), 1)
        self.assertIsNotNone(killed[0].returncode)
        self.assertIsNone(inspector.proc)


class IntegrationGate(unittest.TestCase):
    def test_interrupt_after_communicate_is_delivered_after_stream_cleanup(self):
        popen = subprocess.Popen
        children = []

        def launch(*args, **kwargs):
            child = popen(*args, **kwargs)
            children.append(child)
            close = child.stdout.close

            def close_output():
                close()
                if child.returncode is not None:
                    signal.raise_signal(signal.SIGINT)

            child.stdout.close = close_output
            return child

        previous = signal.getsignal(signal.SIGINT)
        with patch.object(subprocess, "Popen", launch), self.assertRaises(KeyboardInterrupt):
            gate.run_child([sys.executable, "-c", "pass"], capture_output=True, timeout=5)
        self.assertIs(signal.getsignal(signal.SIGINT), previous)
        self.assertEqual(children[0].returncode, 0)
        self.assertTrue(children[0].stdout.closed and children[0].stderr.closed)

    def test_darwin_group_permission_error_requires_confirmed_exit(self):
        with patch.object(sys, "platform", "darwin"), patch.object(os, "killpg", side_effect=PermissionError):
            with subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True) as exiting:
                # The first non-blocking poll can miss a leader already exiting on Darwin.
                with patch.object(exiting, "poll", return_value=None):
                    gate._signal_group(exiting, signal.SIGKILL)
                self.assertEqual(exiting.returncode, 0)
            with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE,
                                  start_new_session=True) as running:
                try:
                    with self.assertRaises(PermissionError):
                        gate._signal_group(running, signal.SIGKILL)
                    self.assertIsNone(running.poll())
                finally:
                    running.communicate(b"\n", timeout=5)

    def test_timeout_and_repeated_interrupt_close_the_whole_worker_tree(self):
        # Both generations keep the connection open. EOF proves that neither still
        # holds it; closing our end also releases the fixture if the test fails.
        worker = """
import signal, socket, subprocess, sys
control = socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=5)
control.settimeout(12)
signal.signal(signal.SIGTERM, lambda *_: control.sendall(b'T'))
sleeper = subprocess.Popen([sys.executable, '-c', '''
import signal, socket, sys
signal.signal(signal.SIGTERM, signal.SIG_IGN)
sock = socket.socket(fileno=int(sys.argv[1]))
sock.settimeout(12)
sock.sendall(b'R')
sock.recv(1)
''', str(control.fileno())], pass_fds=(control.fileno(),))
control.recv(1)
sleeper.wait(timeout=2)
"""
        supervisor = """
import signal, subprocess, sys
sys.path.insert(0, sys.argv[1])
import check_integration as gate
signal.signal(signal.SIGTERM, signal.default_int_handler)
gate.CHILD_GRACE = 0.4
gate.WORKER_GRACE = 2
mode = sys.argv[2]
cmd = [sys.executable, '-c', *sys.argv[3:6]]
if mode in ('nested', 'hangup'):
    cmd = [sys.executable, '-c', sys.argv[6], sys.argv[1], 'inner', *sys.argv[3:6]]
try:
    gate.run_child(cmd, worker=mode in ('nested', 'hangup'), capture_output=mode == 'exited',
                   timeout={'timeout': 1, 'cancel_timeout': 1, 'nested': None, 'hangup': None}.get(mode, 10))
except subprocess.TimeoutExpired:
    sys.exit(41)
except KeyboardInterrupt:
    sys.exit(42)
"""
        # A dead leader may still have a grandchild holding the captured stdout pipe.
        exited = """
import os, socket, subprocess, sys
reader, writer = os.pipe()
subprocess.Popen([sys.executable, '-c', '''
import os, signal, socket, sys
signal.signal(signal.SIGTERM, signal.SIG_IGN)
os.read(int(sys.argv[3]), 1)
sock = socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=5)
sock.sendall(b'R')
sock.recv(1)
''', *sys.argv[1:], str(reader)], pass_fds=(reader,))
"""
        for mode in ("timeout", "interrupt", "nested", "exited", "hangup", "cancel_timeout"):
            with self.subTest(mode=mode), socket.socket() as barrier:
                barrier.bind((checker.LOOPBACK, 0))
                barrier.listen()
                barrier.settimeout(5)
                cmd = [sys.executable, "-c", supervisor, str(SCRIPTS), mode, exited if mode == "exited" else worker,
                       checker.LOOPBACK, str(barrier.getsockname()[1]), supervisor]
                proc = subprocess.Popen(cmd, start_new_session=True, stderr=subprocess.DEVNULL)
                try:
                    with barrier.accept()[0] as control:
                        control.settimeout(4)
                        self.assertEqual(control.recv(1), b"R")
                        if mode not in ("timeout", "cancel_timeout"):
                            proc.send_signal(signal.SIGHUP if mode == "hangup" else signal.SIGINT)
                        if mode != "exited":
                            self.assertEqual(control.recv(1), b"T")
                        if mode in ("interrupt", "nested", "cancel_timeout"):
                            proc.send_signal(signal.SIGINT)
                        self.assertEqual(proc.wait(timeout=4), 41 if mode == "timeout" else 42)
                        self.assertEqual(control.recv(1), b"")
                finally:
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait(timeout=5)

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
