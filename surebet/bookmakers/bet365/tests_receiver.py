"""Loopback a pôvod požiadaviek sa overujú na skutočnom HTTP serveri."""
from __future__ import annotations

from http.client import HTTPConnection
import os
import threading

from .hub_source import HubSource
from .receiver import MAX_BODY, make_server


def test_receiver_rejects_web_origins_rebinding_and_invalid_payloads():
    extension = "a" * 32
    server = make_server(HubSource(), port=0, extension_ids=frozenset({extension}))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        cases = (
            ({}, b"{}", 403),
            ({"Origin": "https://www.bet365.com"}, b"{}", 403),
            ({"Origin": "chrome-extension://" + "b" * 32}, b"{}", 403),
            ({"Host": "attacker.invalid"}, b"{}", 403),
            ({"Content-Type": "text/plain"}, b"{}", 415),
            ({"Content-Length": str(MAX_BODY + 1)}, b"{}", 413),
            ({}, b"[]", 400),
            ({}, b"{", 400),
        )
        for overrides, body, expected in cases:
            headers = {"Origin": "chrome-extension://" + extension, "Content-Type": "application/json"}
            if expected == 403 and not overrides:
                headers.pop("Origin")
            headers.update(overrides)
            connection = HTTPConnection("127.0.0.1", port, timeout=2)
            try:
                connection.request("POST", "/ingest", body, headers)
                response = connection.getresponse()
                assert response.status == expected, (overrides, response.status)
                response.read()
            finally:
                connection.close()
        connection = HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            connection.request("GET", "/odds/v1/sources", headers={"Host": "attacker.invalid"})
            response = connection.getresponse()
            assert response.status == 403
            response.read()
        finally:
            connection.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_receiver_cannot_bind_public_interface():
    try:
        make_server(HubSource(), host="0.0.0.0", port=0)
    except ValueError:
        pass
    else:
        raise AssertionError("receiver nesmie vystaviť neautentifikovaný ingest do siete")


def test_second_receiver_on_the_same_host_exits_before_binding():
    import subprocess
    import sys
    import tempfile
    from pathlib import Path

    root = str(Path(__file__).resolve().parents[3])
    locks_dir = tempfile.mkdtemp()
    env = {**os.environ, "INGEST_LOCK_DIR": locks_dir, "PYTHONPATH": root}
    code = ("import time; from surebet.bookmakers.bet365.receiver import hold_locks; hold_locks(); "
            "print('held', flush=True); time.sleep(60)")
    first = subprocess.Popen([sys.executable, "-c", code], cwd=root, env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        line = first.stdout.readline()
        assert line.strip() == "held", (line, first.stderr.read())
        for name in ("Bet365-live.lock", "Bet365-prematch.lock"):
            assert (Path(locks_dir) / name).exists(), name
        second = subprocess.run([sys.executable, "-c", code], cwd=root, env=env,
                                capture_output=True, text=True, timeout=30)
        assert second.returncode != 0
        assert "producent už beží" in second.stderr, second.stderr
    finally:
        first.kill()
        first.wait(timeout=10)


def test_sigterm_stops_the_http_server():
    import signal
    import subprocess
    import sys
    from pathlib import Path

    root = str(Path(__file__).resolve().parents[3])
    env = {**os.environ, "INGEST_LOCK_DIR": "", "PYTHONPATH": root}
    code = ("from surebet.bookmakers.bet365.receiver import main; "
            "raise SystemExit(main(['--port', '0']))")
    proc = subprocess.Popen([sys.executable, "-c", code], cwd=root, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        line = proc.stderr.readline()
        assert "Bet365 receiver" in line, line
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=20) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)


def run():
    tests = [fn for name, fn in sorted(globals().items()) if name.startswith("test_")]
    for fn in tests:
        fn()
    print(f"Bet365 receiver: OK – {len(tests)} testy hranice dôvery")


if __name__ == "__main__":
    run()
