"""Offline Proxy Chaos & Resilience Test Suite for tools/prefill_proxy.py.

Standalone stdlib unittest runnable directly via:
    python3 -m unittest -v tools/e2e/test_proxy_chaos.py

100% offline & local: binds all mock upstream proxies and target servers to
127.0.0.1:0 only. Never touches live proxies, live bookmakers, remote hosts,
or ~/.config/surebet-private/**.

Non-negotiable invariants enforced across all chaos modes:
1. Fail-closed proxy: target server receives ZERO direct connections on any
   upstream proxy failure.
2. Secret hygiene: proxy credentials (username, password, user:pass, base64
   Proxy-Authorization token) never appear in HTTP responses, headers, bodies,
   logs, stderr/stdout, exception messages, or tracebacks.
3. Bounded resources: no deadlocks, infinite hangs, socket/FD leaks, or
   runaway thread leaks under chaos or 50-way concurrency.
"""

import base64
import errno
import gc
import hashlib
import io
import logging
import os
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

_TOOLS_DIR = str(Path(__file__).resolve().parents[1])
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

import prefill_proxy  # noqa: E402
from prefill_proxy import relay  # noqa: E402


def _basic_header(username, password):
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}", token


def _close_quietly(sock):
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except (OSError, ssl.SSLError):
        pass
    try:
        sock.close()
    except (OSError, ssl.SSLError):
        pass


def _rst_close(sock):
    """Abrupt TCP RST via SO_LINGER(onoff=1, linger=0)."""
    if sock is None:
        return
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    except (OSError, ssl.SSLError):
        pass
    try:
        sock.close()
    except (OSError, ssl.SSLError):
        pass


def _open_fd_count():
    for path in ("/dev/fd", "/proc/self/fd"):
        if os.path.isdir(path):
            return len(os.listdir(path))
    raise RuntimeError("Neither /dev/fd nor /proc/self/fd available")


def _relay_thread_names():
    return [t.name for t in threading.enumerate() if t.name.startswith("prefill-relay")]


def _read_http_head(sock, timeout=3.0, limit=131072):
    sock.settimeout(timeout)
    buf = bytearray()
    try:
        while b"\r\n\r\n" not in buf and len(buf) < limit:
            chunk = sock.recv(16384)
            if not chunk:
                break
            buf.extend(chunk)
    except (TimeoutError, socket.timeout, ConnectionResetError, BrokenPipeError, OSError):
        pass
    idx = buf.find(b"\r\n\r\n")
    if idx < 0:
        return bytes(buf), b""
    return bytes(buf[: idx + 4]), bytes(buf[idx + 4 :])


def _read_all_until_eof(sock, timeout=3.0, max_bytes=16 * 1024 * 1024):
    sock.settimeout(timeout)
    out = bytearray()
    try:
        while len(out) < max_bytes:
            chunk = sock.recv(65536)
            if not chunk:
                break
            out.extend(chunk)
    except (TimeoutError, socket.timeout, ConnectionResetError, BrokenPipeError, OSError):
        pass
    return bytes(out)


def _read_full_http_response(sock, timeout=3.0):
    head, rest = _read_http_head(sock, timeout=timeout)
    if not head:
        return 0, {}, b"", b""
    lines = head.decode("latin-1").split("\r\n")
    status_line = lines[0]
    parts = status_line.split(" ")
    status = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    body = rest
    if "content-length" in headers and headers["content-length"].isdigit():
        want = int(headers["content-length"])
        sock.settimeout(timeout)
        while len(body) < want:
            try:
                chunk = sock.recv(min(65536, want - len(body)))
            except (TimeoutError, socket.timeout, ConnectionResetError, OSError):
                break
            if not chunk:
                break
            body += chunk
        body = body[:want]
    else:
        body += _read_all_until_eof(sock, timeout=min(timeout, 1.0))
    return status, headers, body, head


class TargetCanaryServer:
    """Local 127.0.0.1 target server tracking every direct TCP connection."""

    def __init__(self, mode="http_or_echo"):
        self.mode = mode
        self._lock = threading.Lock()
        self.connections_accepted = 0
        self._stop = threading.Event()
        self._conns = []
        self._threads = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(128)
        self._sock.settimeout(0.1)
        self.port = self._sock.getsockname()[1]
        self._accept_thread = threading.Thread(
            target=self._serve, daemon=True, name="chaos-target-accept"
        )
        self._accept_thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._lock:
                self.connections_accepted += 1
                self._conns.append(conn)
            t = threading.Thread(
                target=self._handle, args=(conn,), daemon=True, name="chaos-target-conn"
            )
            with self._lock:
                self._threads.append(t)
            t.start()

    def _handle(self, conn):
        try:
            conn.settimeout(5.0)
            if self.mode == "echo":
                while not self._stop.is_set():
                    data = conn.recv(65536)
                    if not data:
                        break
                    conn.sendall(data)
            else:
                first = conn.recv(16384)
                if not first:
                    return
                if first.startswith((b"GET ", b"POST ", b"HEAD ")):
                    body = b"canary-origin-ok"
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Length: "
                        + str(len(body)).encode("ascii")
                        + b"\r\nConnection: close\r\n\r\n"
                        + body
                    )
                else:
                    conn.sendall(first)
                    while not self._stop.is_set():
                        data = conn.recv(65536)
                        if not data:
                            break
                        conn.sendall(data)
        except OSError:
            pass
        finally:
            _close_quietly(conn)

    def close(self):
        self._stop.set()
        _close_quietly(self._sock)
        self._accept_thread.join(timeout=2)
        with self._lock:
            conns = list(self._conns)
            threads = list(self._threads)
        for c in conns:
            _close_quietly(c)
        for t in threads:
            t.join(timeout=2)


class ChaosProxyServer:
    """Local 127.0.0.1 adversarial mock upstream proxy with deterministic teardown."""

    def __init__(self, handler, tls_context=None, backlog=128):
        self._handler = handler
        self._tls_context = tls_context
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._conns = []
        self._threads = []
        self.accepted_count = 0
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(backlog)
        self._sock.settimeout(0.1)
        self.port = self._sock.getsockname()[1]
        self._accept_thread = threading.Thread(
            target=self._serve, daemon=True, name="chaos-proxy-accept"
        )
        self._accept_thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._lock:
                idx = self.accepted_count
                self.accepted_count += 1
                self._conns.append(conn)
            t = threading.Thread(
                target=self._run_conn,
                args=(conn, idx),
                daemon=True,
                name="chaos-proxy-conn",
            )
            with self._lock:
                self._threads.append(t)
            t.start()

    def _run_conn(self, conn, idx):
        active = conn
        try:
            if self._tls_context is not None:
                active = self._tls_context.wrap_socket(conn, server_side=True)
                with self._lock:
                    self._conns.append(active)
            self._handler(active, idx, self._stop)
        except (OSError, ssl.SSLError):
            pass
        finally:
            _close_quietly(active)

    def close(self):
        self._stop.set()
        _close_quietly(self._sock)
        self._accept_thread.join(timeout=2)
        with self._lock:
            conns = list(self._conns)
            threads = list(self._threads)
        for c in conns:
            _close_quietly(c)
        for t in threads:
            t.join(timeout=2)


class _LogCollector(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(self.format(record))


class ProxyChaosTest(unittest.TestCase):
    USER = "chaos-proxy-user-991"
    PASSWORD = "UltraSecret!Proxy#Pass42"
    CLIENT_USER = "client-supplied-user"
    CLIENT_PASS = "client-supplied-secret"
    CANARY_MARKER = b"UPSTREAM-CHAOS-SECRET-CANARY"

    @classmethod
    def setUpClass(cls):
        cls._tls_tmpdir = tempfile.TemporaryDirectory()
        cls._tls_cert = None
        cls._tls_ctx = None
        openssl = shutil.which("openssl")
        if openssl and hasattr(ssl, "PROTOCOL_TLS_SERVER"):
            cert = Path(cls._tls_tmpdir.name) / "cert.pem"
            key = Path(cls._tls_tmpdir.name) / "key.pem"
            proc = subprocess.run(
                [
                    openssl,
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-keyout",
                    str(key),
                    "-out",
                    str(cert),
                    "-days",
                    "1",
                    "-nodes",
                    "-subj",
                    "/CN=127.0.0.1",
                    "-addext",
                    "subjectAltName=IP:127.0.0.1,DNS:localhost",
                ],
                capture_output=True,
                timeout=30,
            )
            if proc.returncode == 0:
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ctx.load_cert_chain(str(cert), str(key))
                cls._tls_cert = str(cert)
                cls._tls_ctx = ctx

    @classmethod
    def tearDownClass(cls):
        cls._tls_tmpdir.cleanup()

    def setUp(self):
        self._cleanup = []
        self._log_collector = _LogCollector()
        logging.getLogger().addHandler(self._log_collector)
        self._cleanup.append(
            lambda: logging.getLogger().removeHandler(self._log_collector)
        )

    def tearDown(self):
        for fn in reversed(self._cleanup):
            try:
                fn()
            except Exception:
                pass

    def _start_target(self, mode="http_or_echo"):
        t = TargetCanaryServer(mode=mode)
        self._cleanup.append(t.close)
        return t

    def _start_proxy(self, handler, tls_context=None, backlog=128):
        p = ChaosProxyServer(handler, tls_context=tls_context, backlog=backlog)
        self._cleanup.append(p.close)
        return p

    def _assert_no_secrets(self, *blobs, extra=()):
        auth_hdr, auth_tok = _basic_header(self.USER, self.PASSWORD)
        cli_hdr, cli_tok = _basic_header(self.CLIENT_USER, self.CLIENT_PASS)
        forbidden = [
            self.USER.encode(),
            self.PASSWORD.encode(),
            f"{self.USER}:{self.PASSWORD}".encode(),
            auth_tok.encode(),
            auth_hdr.encode(),
            self.CLIENT_USER.encode(),
            self.CLIENT_PASS.encode(),
            cli_tok.encode(),
            cli_hdr.encode(),
            self.CANARY_MARKER,
        ]
        for s in extra:
            forbidden.append(s.encode() if isinstance(s, str) else s)
        combined = bytearray()
        for b in blobs:
            if isinstance(b, str):
                combined.extend(b.encode("latin-1", errors="replace"))
            elif isinstance(b, (bytes, bytearray)):
                combined.extend(b)
        for rec in self._log_collector.records:
            combined.extend(rec.encode("utf-8", errors="replace"))
        raw = bytes(combined)
        for secret in forbidden:
            if secret:
                self.assertNotIn(
                    secret,
                    raw,
                    f"Secret leaked in output/logs: {secret[:24]!r}",
                )

    def _wait_for(self, predicate, timeout=3.0, step=0.02):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(step)
        return predicate()

    def _http_get(self, relay_port, target_port, path="/probe", timeout=3.0, extra_hdr=b""):
        cli_hdr, _ = _basic_header(self.CLIENT_USER, self.CLIENT_PASS)
        req = (
            f"GET http://127.0.0.1:{target_port}{path} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{target_port}\r\n"
            f"Proxy-Authorization: {cli_hdr}\r\n"
            f"Connection: close\r\n"
        ).encode("ascii") + extra_hdr + b"\r\n"
        with socket.create_connection(("127.0.0.1", relay_port), timeout=timeout) as s:
            s.sendall(req)
            return _read_full_http_response(s, timeout=timeout)

    def _connect_raw(self, relay_port, target_port, timeout=3.0, extra_hdr=b""):
        cli_hdr, _ = _basic_header(self.CLIENT_USER, self.CLIENT_PASS)
        s = socket.create_connection(("127.0.0.1", relay_port), timeout=timeout)
        self._cleanup.append(lambda s=s: _close_quietly(s))
        req = (
            f"CONNECT 127.0.0.1:{target_port} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{target_port}\r\n"
            f"Proxy-Authorization: {cli_hdr}\r\n"
        ).encode("ascii") + extra_hdr + b"\r\n"
        s.sendall(req)
        return s

    # =========================================================================
    # 1. Hung TCP accept / unreachable upstream / connect timeout & close
    # =========================================================================

    def test_unreachable_upstream_fails_closed_zero_direct_connections(self):
        target = self._start_target()
        dead = socket.socket()
        dead.bind(("127.0.0.1", 0))
        dead_port = dead.getsockname()[1]
        dead.close()

        with relay("http", "127.0.0.1", dead_port, self.USER, self.PASSWORD) as r:
            status, headers, body, head = self._http_get(r.port, target.port)
            self.assertEqual(status, 502)
            self.assertEqual(body, b"Bad Gateway\n")
            self.assertTrue(r.failed.is_set())
            self._assert_no_secrets(head, body)

            r.failed.clear()
            s = self._connect_raw(r.port, target.port)
            c_status, _, c_body, c_head = _read_full_http_response(s, timeout=2.0)
            self.assertEqual(c_status, 502)
            self.assertEqual(c_body, b"Bad Gateway\n")
            self.assertTrue(r.failed.is_set())
            self._assert_no_secrets(c_head, c_body)

        self.assertEqual(target.connections_accepted, 0)

    def test_hung_tcp_accept_never_accepts_times_out_fail_closed(self):
        """Listening socket that NEVER calls accept() must time out within _CONNECT_TIMEOUT."""
        target = self._start_target()
        hung = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        hung.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        hung.bind(("127.0.0.1", 0))
        hung.listen(1)
        hung_port = hung.getsockname()[1]
        self._cleanup.append(lambda: _close_quietly(hung))

        with patch.object(prefill_proxy, "_CONNECT_TIMEOUT", 0.25), \
             patch.object(prefill_proxy, "_HTTP_TIMEOUT", 0.35), \
             relay("http", "127.0.0.1", hung_port, self.USER, self.PASSWORD) as r:
            t0 = time.monotonic()
            s = self._connect_raw(r.port, target.port, timeout=2.0)
            status, _, body, head = _read_full_http_response(s, timeout=2.0)
            elapsed = time.monotonic() - t0
            self.assertEqual(status, 502)
            self.assertEqual(body, b"Bad Gateway\n")
            self.assertLess(elapsed, 1.5)
            self.assertTrue(r.failed.is_set())
            self._assert_no_secrets(head, body)

            r.failed.clear()
            t1 = time.monotonic()
            h_status, _, h_body, h_head = self._http_get(r.port, target.port, timeout=2.0)
            elapsed_h = time.monotonic() - t1
            self.assertEqual(h_status, 502)
            self.assertEqual(h_body, b"Bad Gateway\n")
            self.assertLess(elapsed_h, 1.5)
            self.assertTrue(r.failed.is_set())
            self._assert_no_secrets(h_head, h_body)

        self.assertEqual(target.connections_accepted, 0)

    def test_hung_connect_and_tls_handshake_interrupted_promptly_on_relay_close(self):
        """relay.close() must interrupt 10 hung TLS handshakes promptly (<1.5s) with 0 leaked threads."""
        if self._tls_cert is None:
            self.skipTest("openssl/TLS unavailable")
        target = self._start_target()
        entered = threading.Barrier(11)

        def silent_tls_accept(conn, idx, stop):
            try:
                conn.settimeout(2.0)
                conn.recv(4096)  # consume ClientHello then stall forever
                try:
                    entered.wait(timeout=3.0)
                except threading.BrokenBarrierError:
                    pass
                stop.wait(10.0)
            except OSError:
                pass

        proxy = self._start_proxy(silent_tls_accept)
        with patch.dict(os.environ, {"SSL_CERT_FILE": self._tls_cert}), \
             patch.object(prefill_proxy, "_CONNECT_TIMEOUT", 6.0):
            cm = relay("https", "127.0.0.1", proxy.port, self.USER, self.PASSWORD)
            r = cm.__enter__()
            clients = []
            try:
                for _ in range(10):
                    clients.append(self._connect_raw(r.port, target.port, timeout=3.0))
                try:
                    entered.wait(timeout=3.0)
                except threading.BrokenBarrierError:
                    self.fail("Not all 10 TLS handshakes reached upstream")
                t0 = time.monotonic()
                cm.__exit__(None, None, None)
                close_elapsed = time.monotonic() - t0
            finally:
                for c in clients:
                    _close_quietly(c)

        self.assertLess(
            close_elapsed,
            1.5,
            f"relay.close() stalled {close_elapsed:.2f}s on 10 hung TLS handshakes",
        )
        self.assertTrue(
            self._wait_for(lambda: len(_relay_thread_names()) == 0, timeout=2.0),
            f"Leaked relay threads after close: {_relay_thread_names()}",
        )
        self.assertEqual(target.connections_accepted, 0)

    def test_hung_tcp_connect_interrupted_immediately_on_relay_close(self):
        """relay.close() must interrupt an in-flight non-completing TCP connect without hanging 3s+."""
        target = self._start_target()
        orig_socket = prefill_proxy.socket.socket
        in_connect = threading.Event()

        class HungConnectSocket(orig_socket):
            def connect_ex(self, address):
                if address[1] == 65431:
                    in_connect.set()
                    return errno.EINPROGRESS
                return super().connect_ex(address)

            def connect(self, address):
                if address[1] == 65431:
                    in_connect.set()
                    time.sleep(self.gettimeout() or 5.0)
                    raise TimeoutError("simulated hung SYN")
                return super().connect(address)

        with patch.object(prefill_proxy, "_CONNECT_TIMEOUT", 5.0), \
             patch.object(prefill_proxy.socket, "socket", HungConnectSocket):
            cm = relay("http", "127.0.0.1", 65431, self.USER, self.PASSWORD)
            r = cm.__enter__()
            cli = self._connect_raw(r.port, target.port, timeout=2.0)
            try:
                self.assertTrue(in_connect.wait(2.0), "relay never attempted upstream connect")
                t0 = time.monotonic()
                cm.__exit__(None, None, None)
                elapsed = time.monotonic() - t0
            finally:
                _close_quietly(cli)

        self.assertLess(
            elapsed,
            1.5,
            f"relay.close() hung {elapsed:.2f}s waiting on blocked TCP connect",
        )
        self.assertTrue(
            self._wait_for(lambda: len(_relay_thread_names()) == 0, timeout=1.5),
            f"Leaked relay threads after close: {_relay_thread_names()}",
        )
        self.assertEqual(target.connections_accepted, 0)

    # =========================================================================
    # 2. Silent blackhole after CONNECT & mid-tunnel blackhole
    # =========================================================================

    def test_silent_blackhole_after_connect_no_response_bytes(self):
        target = self._start_target()
        saw_connect = threading.Event()

        def blackhole_connect(conn, idx, stop):
            head, _ = _read_http_head(conn, timeout=2.0)
            if head.startswith(b"CONNECT "):
                saw_connect.set()
            stop.wait(10.0)

        proxy = self._start_proxy(blackhole_connect)
        with patch.object(prefill_proxy, "_CONNECT_TIMEOUT", 0.25), \
             relay("http", "127.0.0.1", proxy.port, self.USER, self.PASSWORD) as r:
            t0 = time.monotonic()
            s = self._connect_raw(r.port, target.port, timeout=2.0)
            self.assertTrue(saw_connect.wait(1.5))
            status, _, body, head = _read_full_http_response(s, timeout=2.0)
            elapsed = time.monotonic() - t0
            self.assertEqual(status, 502)
            self.assertEqual(body, b"Bad Gateway\n")
            self.assertLess(elapsed, 1.5)
            self.assertTrue(r.failed.is_set())
            self._assert_no_secrets(head, body)
        self.assertEqual(target.connections_accepted, 0)

    def test_silent_blackhole_mid_tunnel_reaped_after_client_close_while_relay_open(self):
        """After 200 + mid-tunnel blackhole, closing clients must NOT leak threads/FDs while relay is open."""
        target = self._start_target()

        def mid_blackhole(conn, idx, stop):
            head, _ = _read_http_head(conn, timeout=2.0)
            if not head:
                return
            conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            # Consume client hello then stay silent forever without closing.
            try:
                conn.settimeout(0.5)
                conn.recv(4096)
            except OSError:
                pass
            stop.wait(10.0)

        proxy = self._start_proxy(mid_blackhole)
        with patch.object(prefill_proxy, "_HALF_CLOSE_TIMEOUT", 0.25, create=True), \
             relay("http", "127.0.0.1", proxy.port, self.USER, self.PASSWORD) as r:
            gc.collect()
            base_fds = _open_fd_count()
            for _ in range(8):
                cli = self._connect_raw(r.port, target.port, timeout=2.0)
                head, _ = _read_http_head(cli, timeout=2.0)
                self.assertIn(b"200 Connection Established", head)
                cli.sendall(b"\x16\x03\x01client-hello-into-blackhole")
                _close_quietly(cli)

            # While relay is STILL OPEN, all 8 half-closed blackhole tunnels must reap!
            reaped = self._wait_for(lambda: len(r._threads) == 0 and len(r._sockets) == 0, timeout=2.0)
            self.assertTrue(
                reaped,
                f"Mid-tunnel blackholes leaked while relay open: threads={len(r._threads)}, socks={len(r._sockets)}",
            )
            gc.collect()
            # Proxy still holds its own 8 accepted sockets until proxy.close(), so
            # verify relay itself holds 0 client/upstream sockets and 0 conn threads.
            self.assertEqual(len(r._sockets), 0)
            self.assertEqual(len(r._threads), 0)
            # And relay accept loop still accepts new connections!
            self.assertTrue(r._accept_thread.is_alive())
            # Release proxy sockets and check process FD delta.
            proxy.close()
            self.assertTrue(
                self._wait_for(lambda: (gc.collect(), _open_fd_count() <= base_fds + 2)[1], timeout=2.0),
                f"FD leak after reaping mid-tunnel blackholes: before={base_fds} after={_open_fd_count()}",
            )
        self.assertEqual(target.connections_accepted, 0)

    def test_silent_blackhole_mid_tunnel_total_silence_reaped_by_idle_timeout(self):
        """Completely silent tunnel (neither peer sends or closes) must close on _TUNNEL_IDLE_TIMEOUT."""
        target = self._start_target()

        def total_blackhole(conn, idx, stop):
            head, _ = _read_http_head(conn, timeout=2.0)
            if not head:
                return
            conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            stop.wait(10.0)

        proxy = self._start_proxy(total_blackhole)
        with patch.object(prefill_proxy, "_TUNNEL_IDLE_TIMEOUT", 0.3, create=True), \
             relay("http", "127.0.0.1", proxy.port, self.USER, self.PASSWORD) as r:
            cli = self._connect_raw(r.port, target.port, timeout=2.0)
            head, _ = _read_http_head(cli, timeout=2.0)
            self.assertIn(b"200 Connection Established", head)
            t0 = time.monotonic()
            cli.settimeout(2.0)
            data = cli.recv(64)
            elapsed = time.monotonic() - t0
            self.assertEqual(data, b"")
            self.assertLess(elapsed, 1.8)
            self.assertTrue(
                self._wait_for(lambda: len(r._threads) == 0 and len(r._sockets) == 0, timeout=1.5),
                f"Idle blackhole tunnel leaked: threads={len(r._threads)} socks={len(r._sockets)}",
            )
            _close_quietly(cli)
        self.assertEqual(target.connections_accepted, 0)

    def test_backpressure_write_stall_client_rst_exits_promptly(self):
        """If upstream stops reading (backpressure stall) and client sends RST, tunnel must exit promptly."""
        target = self._start_target()

        def non_reading_upstream(conn, idx, stop):
            head, _ = _read_http_head(conn, timeout=2.0)
            if not head:
                return
            conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            # Intentionally NEVER call recv() again to fill TCP receive window.
            stop.wait(10.0)

        proxy = self._start_proxy(non_reading_upstream)
        with patch.object(prefill_proxy, "_TUNNEL_STALL_TIMEOUT", 0.6, create=True), \
             relay("http", "127.0.0.1", proxy.port, self.USER, self.PASSWORD) as r:
            cli = self._connect_raw(r.port, target.port, timeout=2.0)
            head, _ = _read_http_head(cli, timeout=2.0)
            self.assertIn(b"200 Connection Established", head)
            cli.settimeout(0.15)
            chunk = b"B" * 65536
            sent = 0
            try:
                while sent < 16 * 1024 * 1024:
                    cli.sendall(chunk)
                    sent += len(chunk)
            except (TimeoutError, socket.timeout, OSError):
                pass
            _rst_close(cli)
            reaped = self._wait_for(lambda: len(r._threads) == 0 and len(r._sockets) == 0, timeout=2.5)
            self.assertTrue(
                reaped,
                f"Backpressure-stalled tunnel leaked after client RST: threads={len(r._threads)} socks={len(r._sockets)}",
            )
        self.assertEqual(target.connections_accepted, 0)

    # =========================================================================
    # 3. Slow drip headers & slow drip TLS handshake bytes
    # =========================================================================

    def test_slow_drip_connect_response_headers_bounded_by_connect_timeout(self):
        target = self._start_target()

        def drip_connect(conn, idx, stop):
            _read_http_head(conn, timeout=2.0)
            payload = b"HTTP/1.1 200 Connection Established\r\n" + b"X-Drip: 0123456789\r\n" * 30 + b"\r\n"
            for i in range(len(payload)):
                if stop.is_set():
                    break
                try:
                    conn.sendall(payload[i : i + 1])
                except OSError:
                    break
                time.sleep(0.04)

        proxy = self._start_proxy(drip_connect)
        with patch.object(prefill_proxy, "_CONNECT_TIMEOUT", 0.25), \
             relay("http", "127.0.0.1", proxy.port, self.USER, self.PASSWORD) as r:
            t0 = time.monotonic()
            s = self._connect_raw(r.port, target.port, timeout=2.0)
            status, _, body, head = _read_full_http_response(s, timeout=2.0)
            elapsed = time.monotonic() - t0
            self.assertEqual(status, 502)
            self.assertEqual(body, b"Bad Gateway\n")
            self.assertLess(elapsed, 1.5)
            self.assertTrue(r.failed.is_set())
            self._assert_no_secrets(head, body)
        self.assertEqual(target.connections_accepted, 0)

    def test_slow_drip_http_headers_and_body_bounded_by_http_timeout(self):
        target = self._start_target()

        def drip_http(conn, idx, stop):
            _read_http_head(conn, timeout=2.0)
            if idx == 0:
                payload = b"HTTP/1.1 200 OK\r\n" + b"X-Slow: abcdef\r\n" * 25 + b"\r\n"
                for i in range(len(payload)):
                    if stop.is_set():
                        break
                    try:
                        conn.sendall(payload[i : i + 1])
                    except OSError:
                        break
                    time.sleep(0.04)
            else:
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\n")
                for _ in range(500):
                    if stop.is_set():
                        break
                    try:
                        conn.sendall(b"z")
                    except OSError:
                        break
                    time.sleep(0.04)

        proxy = self._start_proxy(drip_http)
        with patch.object(prefill_proxy, "_HTTP_TIMEOUT", 0.3), \
             relay("http", "127.0.0.1", proxy.port, self.USER, self.PASSWORD) as r:
            # 1) Header trickle -> sanitized 502 within deadline
            t0 = time.monotonic()
            status, _, body, head = self._http_get(r.port, target.port, timeout=2.0)
            self.assertLess(time.monotonic() - t0, 1.5)
            self.assertEqual(status, 502)
            self.assertEqual(body, b"Bad Gateway\n")
            self.assertTrue(r.failed.is_set())
            self._assert_no_secrets(head, body)

            # 2) Body trickle -> truncated before 500 bytes, failed set within deadline
            r.failed.clear()
            t1 = time.monotonic()
            status2, _, body2, head2 = self._http_get(r.port, target.port, timeout=2.0)
            self.assertLess(time.monotonic() - t1, 1.5)
            self.assertEqual(status2, 200)
            self.assertLess(len(body2), 500)
            self.assertTrue(r.failed.is_set())
            self._assert_no_secrets(head2, body2)
        self.assertEqual(target.connections_accepted, 0)

    def test_slow_drip_tls_handshake_bytes_bounded_for_connect_and_plain_http(self):
        """Slow-drip TLS ServerHello+Cert must fail within _CONNECT_TIMEOUT for BOTH CONNECT and HTTP GET."""
        if self._tls_cert is None or self._tls_ctx is None:
            self.skipTest("openssl/TLS unavailable")
        target = self._start_target()

        def slow_drip_tls(conn, idx, stop):
            try:
                conn.settimeout(2.0)
                client_hello = conn.recv(4096)
                if not client_hello:
                    return
                in_bio = ssl.MemoryBIO()
                out_bio = ssl.MemoryBIO()
                so = self._tls_ctx.wrap_bio(in_bio, out_bio, server_side=True)
                in_bio.write(client_hello)
                try:
                    so.do_handshake()
                except ssl.SSLWantReadError:
                    pass
                server_flight = out_bio.read()
                for i in range(0, len(server_flight), 2):
                    if stop.is_set():
                        break
                    try:
                        conn.sendall(server_flight[i : i + 2])
                    except OSError:
                        break
                    time.sleep(0.05)
            except (OSError, ssl.SSLError):
                pass

        proxy = self._start_proxy(slow_drip_tls)
        # Keep _HTTP_TIMEOUT large (60s) to prove TLS handshake obeys _CONNECT_TIMEOUT (0.3s)!
        with patch.dict(os.environ, {"SSL_CERT_FILE": self._tls_cert}), \
             patch.object(prefill_proxy, "_CONNECT_TIMEOUT", 0.3), \
             patch.object(prefill_proxy, "_HTTP_TIMEOUT", 60), \
             relay("https", "127.0.0.1", proxy.port, self.USER, self.PASSWORD) as r:
            # 1) CONNECT over slow-drip TLS proxy
            t0 = time.monotonic()
            s = self._connect_raw(r.port, target.port, timeout=2.0)
            status, _, body, head = _read_full_http_response(s, timeout=2.0)
            elapsed_c = time.monotonic() - t0
            self.assertEqual(status, 502)
            self.assertEqual(body, b"Bad Gateway\n")
            self.assertLess(elapsed_c, 1.5, f"CONNECT slow TLS took {elapsed_c:.2f}s")
            self.assertTrue(r.failed.is_set())
            self._assert_no_secrets(head, body)

            # 2) Plain HTTP GET over slow-drip TLS proxy (must NOT wait 60s _HTTP_TIMEOUT!)
            r.failed.clear()
            t1 = time.monotonic()
            h_status, _, h_body, h_head = self._http_get(r.port, target.port, timeout=2.0)
            elapsed_h = time.monotonic() - t1
            self.assertEqual(h_status, 502, "Plain HTTP over slow-drip TLS must fail closed with 502")
            self.assertEqual(h_body, b"Bad Gateway\n")
            self.assertLess(elapsed_h, 1.5, f"Plain HTTP slow TLS hung {elapsed_h:.2f}s instead of _CONNECT_TIMEOUT")
            self.assertTrue(r.failed.is_set())
            self._assert_no_secrets(h_head, h_body)
        self.assertEqual(target.connections_accepted, 0)

    # =========================================================================
    # 4. Oversized HTTP headers / oversized CONNECT response / oversized payload
    # =========================================================================

    def test_oversized_upstream_http_headers_and_numeric_cl_fail_closed(self):
        target = self._start_target()
        cases = [
            ("oversized_line", b"HTTP/1.1 200 OK\r\nX-Huge: " + b"A" * 10000 + b"\r\n\r\n"),
            (
                "too_many_headers",
                b"HTTP/1.1 200 OK\r\n" + b"".join(f"X-H{i}: v\r\n".encode() for i in range(130)) + b"\r\n",
            ),
            (
                "oversized_head_total",
                b"HTTP/1.1 200 OK\r\n" + b"".join(f"X-B{i}: ".encode() + b"B" * 4000 + b"\r\n" for i in range(20)) + b"\r\n",
            ),
            (
                "huge_digit_content_length",
                b"HTTP/1.1 200 OK\r\nContent-Length: " + b"9" * 5000 + b"\r\n\r\n",
            ),
        ]

        def oversized_http(conn, idx, stop):
            _read_http_head(conn, timeout=2.0)
            _, payload = cases[idx % len(cases)]
            try:
                conn.sendall(payload)
            except OSError:
                pass

        proxy = self._start_proxy(oversized_http)
        with relay("http", "127.0.0.1", proxy.port, self.USER, self.PASSWORD) as r:
            for name, _ in cases:
                with self.subTest(case=name):
                    r.failed.clear()
                    status, _, body, head = self._http_get(r.port, target.port, timeout=2.0)
                    self.assertEqual(status, 502, f"{name} did not return sanitized 502")
                    self.assertEqual(body, b"Bad Gateway\n")
                    self.assertTrue(r.failed.is_set())
                    self._assert_no_secrets(head, body)
        self.assertEqual(target.connections_accepted, 0)

    def test_oversized_connect_response_and_endless_stream_fail_closed(self):
        target = self._start_target()

        def oversized_connect(conn, idx, stop):
            _read_http_head(conn, timeout=2.0)
            try:
                if idx == 0:
                    conn.sendall(
                        b"HTTP/1.1 200 Connection Established\r\n"
                        + b"".join(f"X-C{i}: v\r\n".encode() for i in range(130))
                        + b"\r\n"
                    )
                elif idx == 1:
                    conn.sendall(
                        b"HTTP/1.1 200 Connection Established\r\n"
                        + b"".join(f"X-Big{i}: ".encode() + b"C" * 4000 + b"\r\n" for i in range(20))
                        + b"\r\n"
                    )
                elif idx == 2:
                    # Endless non-terminated blast (no CRLF)
                    for _ in range(32):
                        conn.sendall(b"X" * 32768)
                else:
                    # Too many interim 100 responses
                    conn.sendall(b"HTTP/1.1 100 Continue\r\n\r\n" * 8 + b"HTTP/1.1 200 Connection Established\r\n\r\n")
            except OSError:
                pass

        proxy = self._start_proxy(oversized_connect)
        with relay("http", "127.0.0.1", proxy.port, self.USER, self.PASSWORD) as r:
            for name in ("too_many_headers", "oversized_total", "endless_no_crlf", "too_many_interim"):
                with self.subTest(case=name):
                    r.failed.clear()
                    s = self._connect_raw(r.port, target.port, timeout=2.0)
                    status, _, body, head = _read_full_http_response(s, timeout=2.0)
                    self.assertEqual(status, 502, f"{name} did not return sanitized 502")
                    self.assertEqual(body, b"Bad Gateway\n")
                    self.assertTrue(r.failed.is_set())
                    self._assert_no_secrets(head, body)
        self.assertEqual(target.connections_accepted, 0)

    def test_oversized_client_requests_rejected_400_without_touching_upstream(self):
        target = self._start_target()
        proxy = self._start_proxy(lambda c, i, s: None)
        bad_requests = [
            ("oversized_line", f"GET http://127.0.0.1:{target.port}/ HTTP/1.1\r\nX-Big: ".encode() + b"A" * 10000 + b"\r\n\r\n"),
            ("too_many_headers", f"GET http://127.0.0.1:{target.port}/ HTTP/1.1\r\n".encode() + b"".join(f"X-H{i}: 1\r\n".encode() for i in range(120)) + b"\r\n"),
            ("oversized_head", f"GET http://127.0.0.1:{target.port}/ HTTP/1.1\r\n".encode() + b"".join(f"X-B{i}: ".encode() + b"B" * 4000 + b"\r\n" for i in range(20)) + b"\r\n"),
            ("huge_digit_cl", f"POST http://127.0.0.1:{target.port}/ HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: ".encode() + b"9" * 5000 + b"\r\n\r\n"),
            ("huge_digit_connect_port", b"CONNECT 127.0.0.1:" + b"9" * 5000 + b" HTTP/1.1\r\nHost: x\r\n\r\n"),
            ("huge_zero_connect_port", b"CONNECT 127.0.0.1:" + b"0" * 5000 + b" HTTP/1.1\r\nHost: x\r\n\r\n"),
        ]
        with relay("http", "127.0.0.1", proxy.port, self.USER, self.PASSWORD) as r:
            for name, raw_req in bad_requests:
                with self.subTest(case=name):
                    with socket.create_connection(("127.0.0.1", r.port), timeout=2.0) as cli:
                        try:
                            cli.sendall(raw_req)
                        except OSError:
                            pass
                        status, _, body, head = _read_full_http_response(cli, timeout=2.0)
                    self.assertEqual(status, 400, f"{name} did not return 400 Bad Request")
                    self.assertEqual(body, b"Bad Request\n")
                    self.assertFalse(r.failed.is_set())
                    self._assert_no_secrets(head, body)
        self.assertEqual(proxy.accepted_count, 0)
        self.assertEqual(target.connections_accepted, 0)

    def test_large_payload_streaming_and_truncated_oversized_body(self):
        """Stream 4 MiB through HTTP POST/GET, chunked, and CONNECT; detect truncated declared body."""
        expected_auth, _ = _basic_header(self.USER, self.PASSWORD)
        payload = (os.urandom(4096) * 1024)  # 4 MiB exact
        payload_sha = hashlib.sha256(payload).hexdigest()

        def stream_proxy(conn, idx, stop):
            head, rest = _read_http_head(conn, timeout=5.0)
            if not head:
                return
            lines = head.decode("latin-1").split("\r\n")
            headers = {
                k.strip().lower(): v.strip()
                for line in lines[1:]
                if ":" in line
                for k, v in [line.split(":", 1)]
            }
            if headers.get("proxy-authorization") != expected_auth:
                conn.sendall(b"HTTP/1.1 407 Auth Required\r\nContent-Length: 0\r\n\r\n")
                return
            if idx == 0:
                # 4 MiB Content-Length POST echo
                cl = int(headers["content-length"])
                h = hashlib.sha256(rest)
                got = len(rest)
                while got < cl:
                    d = conn.recv(min(65536, cl - got))
                    if not d:
                        return
                    h.update(d)
                    got += len(d)
                digest = h.hexdigest().encode("ascii")
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nX-Post-Sha: " + digest
                    + b"\r\nContent-Length: " + str(len(payload)).encode("ascii")
                    + b"\r\nConnection: close\r\n\r\n"
                )
                conn.sendall(payload)
            elif idx == 1:
                # Chunked echo of 4 MiB
                conn.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n")
                mv = memoryview(payload)
                for off in range(0, len(payload), 65536):
                    blk = mv[off : off + 65536]
                    conn.sendall(f"{len(blk):x}\r\n".encode("ascii") + bytes(blk) + b"\r\n")
                conn.sendall(b"0\r\n\r\n")
            elif idx == 2:
                # CONNECT 4 MiB echo
                conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                if rest:
                    conn.sendall(rest)
                while True:
                    d = conn.recv(65536)
                    if not d:
                        break
                    conn.sendall(d)
            else:
                # Truncated oversized body (claims 50 MiB, sends 4 KiB then closes)
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 52428800\r\nConnection: close\r\n\r\n"
                    + b"T" * 4096
                )

        proxy = self._start_proxy(stream_proxy)
        with relay("http", "127.0.0.1", proxy.port, self.USER, self.PASSWORD) as r:
            # 1) 4 MiB POST + 4 MiB GET response
            with socket.create_connection(("127.0.0.1", r.port), timeout=5.0) as cli:
                cli.settimeout(10.0)
                cli.sendall(
                    f"POST http://127.0.0.1:80/big HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                    f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode("ascii")
                )
                cli.sendall(payload)
                status, hdrs, body, head = _read_full_http_response(cli, timeout=10.0)
            self.assertEqual(status, 200)
            self.assertEqual(hdrs.get("x-post-sha"), payload_sha)
            self.assertEqual(hashlib.sha256(body).hexdigest(), payload_sha)
            self.assertFalse(r.failed.is_set())

            # 2) 4 MiB chunked response
            with socket.create_connection(("127.0.0.1", r.port), timeout=5.0) as cli:
                cli.settimeout(10.0)
                cli.sendall(b"GET http://127.0.0.1:80/chunked HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
                head, rest = _read_http_head(cli, timeout=10.0)
                self.assertIn(b"200 OK", head)
                raw = rest + _read_all_until_eof(cli, timeout=10.0)
            # Dechunk and verify SHA-256
            dechunked = bytearray()
            pos = 0
            while True:
                eol = raw.find(b"\r\n", pos)
                self.assertGreaterEqual(eol, 0, "Malformed chunked stream from relay")
                sz = int(raw[pos:eol], 16)
                pos = eol + 2
                if sz == 0:
                    break
                dechunked.extend(raw[pos : pos + sz])
                pos += sz + 2
            self.assertEqual(hashlib.sha256(dechunked).hexdigest(), payload_sha)
            self.assertFalse(r.failed.is_set())

            # 3) 4 MiB CONNECT tunnel
            cli = self._connect_raw(r.port, 443, timeout=5.0)
            head, rest = _read_http_head(cli, timeout=5.0)
            self.assertIn(b"200 Connection Established", head)
            received = bytearray(rest)
            recv_err = []

            def reader():
                try:
                    cli.settimeout(10.0)
                    while len(received) < len(payload):
                        d = cli.recv(65536)
                        if not d:
                            break
                        received.extend(d)
                except OSError as e:
                    recv_err.append(e)

            rt = threading.Thread(target=reader, daemon=True)
            rt.start()
            cli.sendall(payload)
            cli.shutdown(socket.SHUT_WR)
            rt.join(10.0)
            self.assertEqual(recv_err, [])
            self.assertEqual(hashlib.sha256(received).hexdigest(), payload_sha)
            _close_quietly(cli)

            # 4) Truncated oversized Content-Length response -> relay.failed set
            status_t, _, body_t, _ = self._http_get(r.port, 80, path="/trunc", timeout=5.0)
            self.assertEqual(status_t, 200)
            self.assertEqual(len(body_t), 4096)
            self.assertTrue(r.failed.wait(2.0))

    # =========================================================================
    # 5. Abrupt TCP RST (SO_LINGER 0) & FIN half-closed sockets
    # =========================================================================

    def test_abrupt_tcp_rst_at_every_upstream_phase(self):
        target = self._start_target()

        def rst_proxy(conn, idx, stop):
            try:
                if idx == 0:
                    # Immediate RST on accept before reading request
                    _rst_close(conn)
                    return
                _read_http_head(conn, timeout=2.0)
                if idx == 1:
                    # RST right after CONNECT request (no response bytes)
                    _rst_close(conn)
                elif idx == 2:
                    # RST mid-CONNECT headers
                    conn.sendall(b"HTTP/1.1 200 Con")
                    _rst_close(conn)
                elif idx == 3:
                    # RST right after plain HTTP request
                    _rst_close(conn)
                elif idx == 4:
                    # RST mid-HTTP body
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 10000\r\n\r\n" + b"p" * 100)
                    time.sleep(0.05)
                    _rst_close(conn)
                else:
                    # RST mid-tunnel after 200 Connection Established
                    conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    conn.settimeout(2.0)
                    conn.recv(4096)
                    conn.sendall(b"partial-tunnel-data")
                    time.sleep(0.05)
                    _rst_close(conn)
            except OSError:
                _rst_close(conn)

        proxy = self._start_proxy(rst_proxy)
        err_buf = io.StringIO()
        with redirect_stderr(err_buf), \
             relay("http", "127.0.0.1", proxy.port, self.USER, self.PASSWORD) as r:
            # idx 0..2: CONNECT pre-tunnel RST -> 502 + failed
            for case in ("rst_on_accept", "rst_after_connect", "rst_mid_connect_head"):
                with self.subTest(case=case):
                    r.failed.clear()
                    s = self._connect_raw(r.port, target.port, timeout=2.0)
                    status, _, body, head = _read_full_http_response(s, timeout=2.0)
                    self.assertEqual(status, 502)
                    self.assertEqual(body, b"Bad Gateway\n")
                    self.assertTrue(r.failed.is_set())
                    self._assert_no_secrets(head, body)

            # idx 3: plain HTTP RST before headers -> 502 + failed
            r.failed.clear()
            status, _, body, head = self._http_get(r.port, target.port, timeout=2.0)
            self.assertEqual(status, 502)
            self.assertEqual(body, b"Bad Gateway\n")
            self.assertTrue(r.failed.is_set())
            self._assert_no_secrets(head, body)

            # idx 4: plain HTTP RST mid-body -> truncated + failed
            r.failed.clear()
            status_b, _, body_b, head_b = self._http_get(r.port, target.port, timeout=2.0)
            self.assertEqual(status_b, 200)
            self.assertLess(len(body_b), 10000)
            self.assertTrue(r.failed.wait(2.0))
            self._assert_no_secrets(head_b, body_b)

            # idx 5: mid-tunnel RST -> clean teardown, no hang, no thread/FD leak
            s_mid = self._connect_raw(r.port, target.port, timeout=2.0)
            head_m, rest_m = _read_http_head(s_mid, timeout=2.0)
            self.assertIn(b"200 Connection Established", head_m)
            s_mid.sendall(b"ping-before-rst")
            _ = rest_m + _read_all_until_eof(s_mid, timeout=2.0)
            _close_quietly(s_mid)
            self.assertTrue(
                self._wait_for(lambda: len(r._threads) == 0 and len(r._sockets) == 0, timeout=2.0),
                "Mid-tunnel RST leaked relay resources",
            )

        self.assertEqual(err_buf.getvalue(), "", f"Unexpected stderr during RST chaos: {err_buf.getvalue()!r}")
        self.assertEqual(target.connections_accepted, 0)

    def test_client_rst_storm_and_transient_accept_errors_preserve_relay(self):
        """Client RST storm, ECONNABORTED/EMFILE on accept(), and Thread.start() failure must not kill relay."""
        def ok_proxy(conn, idx, stop):
            head, _ = _read_http_head(conn, timeout=2.0)
            if not head:
                return
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")

        proxy = self._start_proxy(ok_proxy)
        with relay("http", "127.0.0.1", proxy.port, self.USER, self.PASSWORD) as r:
            # 1) 40 concurrent abrupt client RSTs
            def fire_rst():
                try:
                    c = socket.create_connection(("127.0.0.1", r.port), timeout=2.0)
                    _rst_close(c)
                except OSError:
                    pass

            ts = [threading.Thread(target=fire_rst) for _ in range(40)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(5.0)

            # 2) Inject transient ECONNABORTED + EMFILE into accept()
            orig_listener = r._listener
            injected = [
                ConnectionAbortedError(errno.ECONNABORTED, "aborted"),
                OSError(errno.EMFILE, "too many open files"),
            ]
            injected_done = threading.Event()

            class FlakyListener:
                def __getattr__(self, name):
                    return getattr(orig_listener, name)

                def accept(self):
                    if injected:
                        err = injected.pop(0)
                        if not injected:
                            injected_done.set()
                        raise err
                    return orig_listener.accept()

            r._listener = FlakyListener()
            self.assertTrue(injected_done.wait(2.0), "Flaky accept() never invoked")
            time.sleep(0.1)
            self.assertTrue(r._accept_thread.is_alive(), "Accept thread died on transient accept error!")

            # 3) Inject single Thread.start() RuntimeError -> client socket cleaned up, relay stays alive
            orig_start = threading.Thread.start
            fail_once = [True]

            def flaky_start(self_thread):
                if self_thread.name == "prefill-relay-conn" and fail_once[0]:
                    fail_once[0] = False
                    raise RuntimeError("can't start new thread")
                return orig_start(self_thread)

            with patch.object(threading.Thread, "start", flaky_start):
                with socket.create_connection(("127.0.0.1", r.port), timeout=2.0) as c_fail:
                    c_fail.settimeout(2.0)
                    self.assertEqual(c_fail.recv(64), b"")

            # 4) Verify relay still handles normal requests cleanly with 0 leaked sockets
            status, _, body, _ = self._http_get(r.port, 80, path="/still-alive", timeout=2.0)
            self.assertEqual(status, 200)
            self.assertEqual(body, b"ok")
            self.assertTrue(
                self._wait_for(lambda: len(r._threads) == 0 and len(r._sockets) == 0, timeout=2.0),
                f"Leaked after flaky accept/start: threads={len(r._threads)} socks={len(r._sockets)}",
            )

    def test_fin_half_close_client_to_upstream_and_upstream_to_client(self):
        """Verify BOTH half-close directions preserve trailing data cleanly over plain & TLS upstream."""
        # Case A: Client -> upstream FIN half-close (pipelined + post-200)
        up_received = []
        up_done = threading.Event()

        def cli_half_close_proxy(conn, idx, stop):
            head, rest = _read_http_head(conn, timeout=2.0)
            if not head:
                return
            conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            buf = bytearray(rest)
            conn.settimeout(3.0)
            while True:
                d = conn.recv(16384)
                if not d:
                    break
                buf.extend(d)
            up_received.append(bytes(buf))
            # After client FIN, upstream streams multi-chunk reply and closes cleanly.
            conn.sendall(b"REPLY-PART-1:")
            time.sleep(0.05)
            conn.sendall(b"REPLY-PART-2:" + b"Z" * 16384)
            conn.shutdown(socket.SHUT_WR)
            up_done.set()

        proxy_a = self._start_proxy(cli_half_close_proxy)
        with relay("http", "127.0.0.1", proxy_a.port, self.USER, self.PASSWORD) as r:
            cli = self._connect_raw(r.port, 443, timeout=3.0)
            head, rest = _read_http_head(cli, timeout=3.0)
            self.assertIn(b"200 Connection Established", head)
            cli.sendall(b"CLI-MSG-1:" + b"X" * 8192)
            cli.shutdown(socket.SHUT_WR)
            reply = rest + _read_all_until_eof(cli, timeout=3.0)
            self.assertTrue(up_done.wait(3.0))
            self.assertEqual(up_received, [b"CLI-MSG-1:" + b"X" * 8192])
            self.assertEqual(reply, b"REPLY-PART-1:REPLY-PART-2:" + b"Z" * 16384)
            _close_quietly(cli)

        # Case B: Upstream -> client FIN half-close while client still writes
        up_after_fin = []
        up_b_done = threading.Event()

        def up_half_close_proxy(conn, idx, stop):
            head, rest = _read_http_head(conn, timeout=2.0)
            if not head:
                return
            conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            conn.sendall(b"UP-INITIAL-BANNER")
            conn.shutdown(socket.SHUT_WR)  # Half-close upstream->client immediately!
            buf = bytearray(rest)
            conn.settimeout(3.0)
            while True:
                d = conn.recv(16384)
                if not d:
                    break
                buf.extend(d)
            up_after_fin.append(bytes(buf))
            up_b_done.set()

        proxy_b = self._start_proxy(up_half_close_proxy)
        with relay("http", "127.0.0.1", proxy_b.port, self.USER, self.PASSWORD) as r:
            cli = self._connect_raw(r.port, 443, timeout=3.0)
            head, rest = _read_http_head(cli, timeout=3.0)
            self.assertIn(b"200 Connection Established", head)
            # Read until EOF from upstream half-close
            banner = rest + _read_all_until_eof(cli, timeout=3.0)
            self.assertEqual(banner, b"UP-INITIAL-BANNER")
            # Now client still writes multi-chunk data after observing upstream FIN!
            cli.sendall(b"CLIENT-AFTER-UP-FIN-1:")
            time.sleep(0.05)
            cli.sendall(b"CLIENT-AFTER-UP-FIN-2")
            cli.shutdown(socket.SHUT_WR)
            self.assertTrue(up_b_done.wait(3.0))
            self.assertEqual(up_after_fin, [b"CLIENT-AFTER-UP-FIN-1:CLIENT-AFTER-UP-FIN-2"])
            _close_quietly(cli)

        # Case C: Upstream -> client FIN half-close while client sits silent forever -> reaped cleanly
        def up_fin_silent_client(conn, idx, stop):
            _read_http_head(conn, timeout=2.0)
            conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            conn.sendall(b"EOF-SOON")
            conn.shutdown(socket.SHUT_WR)
            stop.wait(10.0)

        proxy_c = self._start_proxy(up_fin_silent_client)
        with patch.object(prefill_proxy, "_HALF_CLOSE_TIMEOUT", 0.25, create=True), \
             relay("http", "127.0.0.1", proxy_c.port, self.USER, self.PASSWORD) as r:
            cli = self._connect_raw(r.port, 443, timeout=3.0)
            head, rest = _read_http_head(cli, timeout=3.0)
            self.assertIn(b"200 Connection Established", head)
            got = rest + _read_all_until_eof(cli, timeout=3.0)
            self.assertEqual(got, b"EOF-SOON")
            # Client deliberately does NOT close or write; relay must reap half-closed tunnel!
            self.assertTrue(
                self._wait_for(lambda: len(r._threads) == 0 and len(r._sockets) == 0, timeout=2.0),
                f"Upstream-FIN half-close leaked when client stayed silent: threads={len(r._threads)}",
            )
            _close_quietly(cli)

        # Case D: TLS upstream proxy half-close (client SHUT_WR preserves trailing plaintext + TLS close_notify -> client EOF)
        if self._tls_cert is not None and self._tls_ctx is not None:
            ready_for_tail = threading.Event()
            tls_done = threading.Event()

            def tls_half_close_proxy(conn, idx, stop):
                try:
                    head, rest = _read_http_head(conn, timeout=3.0)
                    if not head:
                        return
                    conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    ping = rest
                    conn.settimeout(3.0)
                    while len(ping) < 4:
                        d = conn.recv(64)
                        if not d:
                            break
                        ping += d
                    conn.sendall(b"TLS-PART1\n")
                    if ready_for_tail.wait(3.0):
                        conn.sendall(b"TLS-AFTER-CLIENT-FIN\n")
                    try:
                        conn.unwrap()
                    except (OSError, ssl.SSLError):
                        pass
                finally:
                    tls_done.set()

            proxy_d = self._start_proxy(tls_half_close_proxy, tls_context=self._tls_ctx)
            with patch.dict(os.environ, {"SSL_CERT_FILE": self._tls_cert}), \
                 relay("https", "127.0.0.1", proxy_d.port, self.USER, self.PASSWORD) as r:
                cli = self._connect_raw(r.port, 443, timeout=3.0)
                head, rest = _read_http_head(cli, timeout=3.0)
                self.assertIn(b"200 Connection Established", head)
                cli.sendall(b"ping")
                buf = rest
                cli.settimeout(3.0)
                while b"TLS-PART1\n" not in buf:
                    d = cli.recv(1024)
                    self.assertTrue(d, "TLS tunnel closed before TLS-PART1")
                    buf += d
                self.assertEqual(buf, b"TLS-PART1\n")
                cli.shutdown(socket.SHUT_WR)
                time.sleep(0.1)
                ready_for_tail.set()
                tail = _read_all_until_eof(cli, timeout=3.0)
                self.assertEqual(tail, b"TLS-AFTER-CLIENT-FIN\n")
                self.assertTrue(tls_done.wait(3.0))
                _close_quietly(cli)

    # =========================================================================
    # 6. Upstream HTTP 407, 502, 503, 504 & malformed status lines + secret audit
    # =========================================================================

    def test_upstream_407_502_503_504_and_reflection_fail_closed_zero_credential_leak(self):
        """Adversarial proxy echoes Proxy-Authorization in status, headers, and body on 407/502/503/504."""
        target = self._start_target()
        auth_hdr, auth_tok = _basic_header(self.USER, self.PASSWORD)

        scenarios = [
            ("407", 407, "Proxy Authentication Required", False),
            ("502", 502, "Bad Gateway", False),
            ("503", 503, "Service Unavailable", False),
            ("504", 504, "Gateway Timeout", False),
            ("100_leak_then_407", 407, "Proxy Auth", True),
            ("403_header_reflection", 403, "Forbidden", False),
        ]

        def leaky_status_proxy(conn, idx, stop):
            head, _ = _read_http_head(conn, timeout=2.0)
            if not head:
                return
            name, code, phrase, prefix_100 = scenarios[idx % len(scenarios)]
            # Reflect the actual received Proxy-Authorization + raw credentials everywhere!
            leak_str = (
                f"{self.CANARY_MARKER.decode()} user={self.USER} pass={self.PASSWORD} "
                f"tok={auth_tok} hdr={auth_hdr}"
            ).encode("latin-1")
            out = bytearray()
            if prefix_100:
                out.extend(
                    b"HTTP/1.1 100 Continue\r\n"
                    b"X-Interim-Leak: " + leak_str + b"\r\n\r\n"
                )
            body = b"ERROR DETAIL: " + leak_str
            out.extend(
                f"HTTP/1.1 {code} {phrase} ".encode("latin-1") + leak_str + b"\r\n"
                b'Proxy-Authenticate: Basic realm="' + leak_str + b'"\r\n'
                b"WWW-Authenticate: Basic realm=" + leak_str + b"\r\n"
                b"X-Proxy-Debug: " + leak_str + b"\r\n"
                b"Content-Type: text/plain\r\n"
                b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n"
                b"Connection: close\r\n\r\n" + body
            )
            conn.sendall(bytes(out))

        proxy = self._start_proxy(leaky_status_proxy)
        err_buf = io.StringIO()
        out_buf = io.StringIO()
        with redirect_stderr(err_buf), redirect_stdout(out_buf), \
             relay("http", "127.0.0.1", proxy.port, self.USER, self.PASSWORD) as r:
            # Test ALL scenarios on plain HTTP GET
            for name, code, _, _ in scenarios:
                with self.subTest(method="GET", scenario=name):
                    r.failed.clear()
                    status, hdrs, body, head = self._http_get(r.port, target.port, timeout=2.0)
                    self.assertEqual(status, 502, f"GET {name}: expected sanitized 502, got {status}")
                    self.assertEqual(body, b"Bad Gateway\n")
                    self.assertNotIn("proxy-authenticate", hdrs)
                    self.assertNotIn("x-proxy-debug", hdrs)
                    self.assertTrue(r.failed.is_set(), f"GET {name}: relay.failed not set")
                    self._assert_no_secrets(head, body, err_buf.getvalue(), out_buf.getvalue())

            # Test ALL scenarios on CONNECT
            for name, code, _, _ in scenarios:
                with self.subTest(method="CONNECT", scenario=name):
                    r.failed.clear()
                    s = self._connect_raw(r.port, target.port, timeout=2.0)
                    status, hdrs, body, head = _read_full_http_response(s, timeout=2.0)
                    self.assertEqual(status, 502, f"CONNECT {name}: expected sanitized 502, got {status}")
                    self.assertEqual(body, b"Bad Gateway\n")
                    self.assertNotIn("proxy-authenticate", hdrs)
                    self.assertNotIn("x-proxy-debug", hdrs)
                    self.assertTrue(r.failed.is_set(), f"CONNECT {name}: relay.failed not set")
                    self._assert_no_secrets(head, body, err_buf.getvalue(), out_buf.getvalue())

        self.assertEqual(err_buf.getvalue(), "")
        self.assertEqual(out_buf.getvalue(), "")
        self.assertEqual(target.connections_accepted, 0)

    def test_malformed_upstream_status_lines_and_out_of_range_codes_fail_closed(self):
        target = self._start_target()
        auth_hdr, _ = _basic_header(self.USER, self.PASSWORD)
        malformed = [
            ("garbage", b"NOT_HTTP_AT_ALL " + auth_hdr.encode() + b"\r\n\r\n"),
            ("http2", b"HTTP/2 200 OK\r\n\r\n"),
            ("two_digit", b"HTTP/1.1 20 OK\r\n\r\n"),
            ("four_digit", b"HTTP/1.1 2000 OK\r\n\r\n"),
            ("alpha_code", b"HTTP/1.1 abc OK\r\n\r\n"),
            ("status_000", b"HTTP/1.1 000 Weird\r\nContent-Length: 4\r\n\r\nleak"),
            ("status_999", b"HTTP/1.1 999 Weird\r\nContent-Length: 4\r\n\r\nleak"),
            ("nul_in_reason", b"HTTP/1.1 200 OK\x00evil\r\n\r\n"),
            ("empty_head", b"\r\n"),
        ]

        def bad_status_proxy(conn, idx, stop):
            _read_http_head(conn, timeout=2.0)
            _, payload = malformed[idx % len(malformed)]
            try:
                conn.sendall(payload)
            except OSError:
                pass

        proxy = self._start_proxy(bad_status_proxy)
        with relay("http", "127.0.0.1", proxy.port, self.USER, self.PASSWORD) as r:
            for method in ("GET", "CONNECT"):
                for name, _ in malformed:
                    with self.subTest(method=method, case=name):
                        r.failed.clear()
                        if method == "GET":
                            status, _, body, head = self._http_get(r.port, target.port, timeout=2.0)
                        else:
                            s = self._connect_raw(r.port, target.port, timeout=2.0)
                            status, _, body, head = _read_full_http_response(s, timeout=2.0)
                        self.assertEqual(status, 502, f"{method} {name}: expected 502, got {status}")
                        self.assertEqual(body, b"Bad Gateway\n")
                        self.assertTrue(r.failed.is_set())
                        self._assert_no_secrets(head, body)
        self.assertEqual(target.connections_accepted, 0)

    def test_credential_hygiene_in_exceptions_tracebacks_and_repr(self):
        bad_cases = [
            ("ftp", "127.0.0.1", 8080, self.USER, self.PASSWORD),
            ("http", "127.0.0.1", 99999, self.USER, self.PASSWORD),
            ("http", "bad host\r\n", 8080, self.USER, self.PASSWORD),
            ("http", "127.0.0.1", 8080, self.USER, None),
            ("http", "127.0.0.1", 8080, self.USER + ":colon", self.PASSWORD),
            ("http", "127.0.0.1", 8080, self.USER, self.PASSWORD + "\r\nInjected"),
        ]
        for args in bad_cases:
            try:
                with relay(*args):
                    self.fail(f"Expected ValueError for {args[0]}:{args[2]}")
            except Exception as exc:
                tb = traceback.format_exc()
                # Check exc message, repr, __cause__, __context__ (note tb contains source line,
                # so check exc string/args/cause/context strictly for zero secrets).
                self._assert_no_secrets(
                    str(exc),
                    repr(exc),
                    repr(exc.args),
                    repr(exc.__cause__),
                    repr(exc.__context__),
                )
                self.assertNotIn(self.PASSWORD, str(exc))
                self.assertNotIn(self.USER, str(exc))
                self.assertNotIn(self.PASSWORD, tb)
                self.assertNotIn(self.USER, tb)

        # Also check TLS context error and bind error with valid credentials
        with patch.object(prefill_proxy.ssl, "create_default_context", side_effect=RuntimeError("boom")):
            with self.assertRaises(OSError) as cm:
                with relay("https", "127.0.0.1", 8443, self.USER, self.PASSWORD):
                    pass
            self._assert_no_secrets(str(cm.exception), repr(cm.exception), repr(cm.exception.__cause__))

        # Check repr(handle) never exposes credentials
        with relay("http", "127.0.0.1", 1, self.USER, self.PASSWORD) as r:
            self._assert_no_secrets(repr(r), str(r))

    # =========================================================================
    # 7. 50 concurrent mixed tunnels + explicit FD & thread leak audit
    # =========================================================================

    def test_50_concurrent_mixed_tunnels_and_zero_fd_thread_leaks(self):
        """Run 50 simultaneous mixed tunnels (20 happy duplex, 10 407/502/503/504, 8 RST, 6 pre-CONNECT blackhole, 6 mid-tunnel blackhole) and verify zero FD/thread leaks."""
        echo = self._start_target(mode="echo")
        expected_auth, auth_tok = _basic_header(self.USER, self.PASSWORD)

        # Deterministic mode assignment by target path/port marker in CONNECT authority:
        # Use target_port=echo.port for happy, 4431=reject, 4432=rst, 4433=pre_bh, 4434=mid_bh
        def mixed_proxy(conn, idx, stop):
            dest = None
            try:
                head, rest = _read_http_head(conn, timeout=5.0)
                if not head:
                    return
                lines = head.decode("latin-1").split("\r\n")
                start_parts = lines[0].split(" ")
                target = start_parts[1] if len(start_parts) > 1 else ""
                hdrs = {
                    k.strip().lower(): v.strip()
                    for line in lines[1:]
                    if ":" in line
                    for k, v in [line.split(":", 1)]
                }
                if hdrs.get("proxy-authorization") != expected_auth:
                    conn.sendall(b"HTTP/1.1 407 Bad Auth\r\nContent-Length: 0\r\n\r\n")
                    return
                port_s = target.rpartition(":")[2]
                if port_s == str(echo.port):
                    # Happy-path duplex echo tunnel
                    dest = socket.create_connection(("127.0.0.1", echo.port), timeout=5.0)
                    conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    if rest:
                        dest.sendall(rest)

                    def pump(a, b):
                        try:
                            while not stop.is_set():
                                d = a.recv(16384)
                                if not d:
                                    break
                                b.sendall(d)
                        except OSError:
                            pass
                        finally:
                            try:
                                b.shutdown(socket.SHUT_WR)
                            except OSError:
                                pass

                    t1 = threading.Thread(target=pump, args=(conn, dest), daemon=True)
                    t2 = threading.Thread(target=pump, args=(dest, conn), daemon=True)
                    t1.start()
                    t2.start()
                    t1.join(10.0)
                    t2.join(10.0)
                elif port_s == "4431":
                    # Adversarial 407/502/503/504 trying to leak credentials
                    code = (407, 502, 503, 504)[idx % 4]
                    leak = f"{self.CANARY_MARKER.decode()} {self.USER}:{self.PASSWORD} {auth_tok}".encode()
                    conn.sendall(
                        f"HTTP/1.1 {code} Fail ".encode() + leak + b"\r\n"
                        b"Content-Length: " + str(len(leak)).encode() + b"\r\n\r\n" + leak
                    )
                elif port_s == "4432":
                    # Abrupt TCP RST mid-tunnel
                    conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    conn.settimeout(2.0)
                    try:
                        conn.recv(4096)
                    except OSError:
                        pass
                    _rst_close(conn)
                elif port_s == "4433":
                    # Silent blackhole before CONNECT response
                    stop.wait(5.0)
                elif port_s == "4434":
                    # Silent blackhole mid-tunnel after 200
                    conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    conn.settimeout(1.0)
                    try:
                        conn.recv(4096)
                    except OSError:
                        pass
                    stop.wait(5.0)
            except OSError:
                pass
            finally:
                _close_quietly(dest)
                _close_quietly(conn)

        proxy = self._start_proxy(mixed_proxy, backlog=128)
        gc.collect()
        fd_before = _open_fd_count()
        threads_before = threading.active_count()

        # Assign exact counts: 20 happy + 10 reject + 8 rst + 6 pre_bh + 6 mid_bh = 50
        plan = (
            [("happy", echo.port)] * 20
            + [("reject", 4431)] * 10
            + [("rst", 4432)] * 8
            + [("pre_bh", 4433)] * 6
            + [("mid_bh", 4434)] * 6
        )
        self.assertEqual(len(plan), 50)
        barrier = threading.Barrier(50)
        outcomes = [None] * 50

        with patch.object(prefill_proxy, "_CONNECT_TIMEOUT", 0.35), \
             patch.object(prefill_proxy, "_HALF_CLOSE_TIMEOUT", 0.3, create=True), \
             relay("http", "127.0.0.1", proxy.port, self.USER, self.PASSWORD) as r:

            def worker(i, kind, port):
                cli = None
                try:
                    cli = socket.create_connection(("127.0.0.1", r.port), timeout=5.0)
                    cli.settimeout(5.0)
                    barrier.wait(timeout=5.0)
                    cli.sendall(
                        f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode()
                    )
                    if kind == "happy":
                        head, rest = _read_http_head(cli, timeout=5.0)
                        if b"200 Connection Established" not in head:
                            outcomes[i] = ("happy_bad_head", head)
                            return
                        part_a = f"A-{i:02d}-".encode() * 64
                        part_b = f"B-{i:02d}-".encode() * 64
                        cli.sendall(part_a)
                        cli.sendall(part_b)
                        cli.shutdown(socket.SHUT_WR)
                        got = rest + _read_all_until_eof(cli, timeout=5.0)
                        outcomes[i] = ("happy_ok" if got == part_a + part_b else "happy_mismatch", len(got))
                    elif kind in ("reject", "pre_bh"):
                        status, _, body, head = _read_full_http_response(cli, timeout=5.0)
                        outcomes[i] = (kind, status, body, head)
                    elif kind == "rst":
                        head, rest = _read_http_head(cli, timeout=5.0)
                        if b"200 Connection Established" in head:
                            try:
                                cli.sendall(b"ping-rst")
                            except OSError:
                                pass
                            _read_all_until_eof(cli, timeout=2.0)
                        outcomes[i] = ("rst_done", b"200" in head)
                    elif kind == "mid_bh":
                        head, _ = _read_http_head(cli, timeout=5.0)
                        if b"200 Connection Established" in head:
                            cli.sendall(b"hello-mid-blackhole")
                        # Close client without waiting forever; relay must reap the half-closed tunnel.
                        _close_quietly(cli)
                        cli = None
                        outcomes[i] = ("mid_bh_done", b"200" in head)
                except Exception as exc:
                    outcomes[i] = ("exception", repr(exc))
                finally:
                    _close_quietly(cli)

            workers = [
                threading.Thread(target=worker, args=(i, kind, port))
                for i, (kind, port) in enumerate(plan)
            ]
            for w in workers:
                w.start()
            for w in workers:
                w.join(10.0)
                self.assertFalse(w.is_alive(), "Worker thread hung during 50-way chaos storm")

            # Verify every single worker outcome!
            for i, (kind, _) in enumerate(plan):
                res = outcomes[i]
                self.assertIsNotNone(res, f"Worker {i} ({kind}) produced no outcome")
                if kind == "happy":
                    self.assertEqual(res[0], "happy_ok", f"Happy tunnel #{i} failed: {res!r}")
                elif kind in ("reject", "pre_bh"):
                    self.assertEqual(res[1], 502, f"{kind} #{i} expected 502: {res!r}")
                    self.assertEqual(res[2], b"Bad Gateway\n")
                    self._assert_no_secrets(res[3], res[2])
                elif kind == "rst":
                    self.assertEqual(res, ("rst_done", True), f"RST #{i}: {res!r}")
                elif kind == "mid_bh":
                    self.assertEqual(res, ("mid_bh_done", True), f"mid_bh #{i}: {res!r}")

            # Verify ALL 50 connection threads & relay sockets reap WHILE relay is STILL OPEN!
            self.assertTrue(
                self._wait_for(lambda: len(r._threads) == 0 and len(r._sockets) == 0, timeout=3.0),
                f"Relay leaked active handlers after 50-way storm: threads={len(r._threads)} socks={len(r._sockets)}",
            )

        # Close proxy & echo servers, settle GC, and verify process-wide FD & thread counts!
        proxy.close()
        echo.close()
        settled = self._wait_for(
            lambda: (
                gc.collect(),
                len(_relay_thread_names()) == 0
                and threading.active_count() <= threads_before
                and _open_fd_count() <= fd_before,
            )[1],
            timeout=3.0,
        )
        fd_after = _open_fd_count()
        threads_after = threading.active_count()
        self.assertTrue(
            settled,
            f"Resource leak after 50-tunnel chaos storm: "
            f"FDs {fd_before}->{fd_after} (delta {fd_after - fd_before}), "
            f"threads {threads_before}->{threads_after} (delta {threads_after - threads_before}), "
            f"relay_threads={_relay_thread_names()}",
        )
        self.assertEqual(echo.connections_accepted, 20)

    def test_fd_and_thread_leak_check_across_repeated_chaos_storms(self):
        """Run 3 back-to-back mixed HTTP+HTTPS chaos storms and verify strict zero FD and thread leaks."""
        gc.collect()
        fd_baseline = _open_fd_count()
        thread_baseline = threading.active_count()

        def storm_proxy(conn, idx, stop):
            head, _ = _read_http_head(conn, timeout=2.0)
            if not head:
                return
            mode = idx % 5
            if mode == 0:
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            elif mode == 1:
                conn.sendall(b"HTTP/1.1 407 Auth\r\nContent-Length: 4\r\n\r\nfail")
            elif mode == 2:
                conn.sendall(b"HTTP/1.1 503 Busy\r\nContent-Length: 4\r\n\r\nbusy")
            elif mode == 3:
                _rst_close(conn)
            else:
                conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                stop.wait(5.0)

        for wave in range(3):
            use_tls = (wave == 1 and self._tls_cert is not None and self._tls_ctx is not None)
            proxy = self._start_proxy(
                storm_proxy,
                tls_context=self._tls_ctx if use_tls else None,
            )
            env = {"SSL_CERT_FILE": self._tls_cert} if use_tls else {}
            scheme = "https" if use_tls else "http"
            with patch.dict(os.environ, env), \
                 patch.object(prefill_proxy, "_CONNECT_TIMEOUT", 0.25), \
                 patch.object(prefill_proxy, "_HALF_CLOSE_TIMEOUT", 0.25, create=True), \
                 relay(scheme, "127.0.0.1", proxy.port, self.USER, self.PASSWORD) as r:
                threads = []

                def fire(j):
                    c = None
                    try:
                        c = socket.create_connection(("127.0.0.1", r.port), timeout=3.0)
                        c.settimeout(2.0)
                        if j % 5 == 4:
                            c.sendall(b"CONNECT 127.0.0.1:443 HTTP/1.1\r\nHost: 127.0.0.1:443\r\n\r\n")
                            _read_http_head(c, timeout=2.0)
                        else:
                            c.sendall(b"GET http://127.0.0.1:80/w HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                            _read_full_http_response(c, timeout=2.0)
                    except OSError:
                        pass
                    finally:
                        _close_quietly(c)

                for j in range(25):
                    t = threading.Thread(target=fire, args=(j,))
                    t.start()
                    threads.append(t)
                for t in threads:
                    t.join(5.0)
            proxy.close()

        settled = self._wait_for(
            lambda: (
                gc.collect(),
                len(_relay_thread_names()) == 0
                and threading.active_count() <= thread_baseline
                and _open_fd_count() <= fd_baseline,
            )[1],
            timeout=3.0,
        )
        fd_after = _open_fd_count()
        threads_after = threading.active_count()
        self.assertTrue(
            settled,
            f"Leak across 3 chaos waves: FDs {fd_baseline}->{fd_after} (delta {fd_after - fd_baseline}), "
            f"threads {thread_baseline}->{threads_after} (delta {threads_after - thread_baseline}), "
            f"relay_threads={_relay_thread_names()}",
        )

    # =========================================================================
    # 8. Explicit fail-closed proof across all failure modes + positive control
    # =========================================================================

    def test_explicit_fail_closed_proof_target_receives_zero_direct_connections(self):
        """Target server MUST receive 0 direct connections across every failure mode, and >0 only via healthy auth proxy."""
        target = self._start_target(mode="http_or_echo")
        expected_auth, _ = _basic_header(self.USER, self.PASSWORD)

        # 1) Dead upstream port
        dead = socket.socket()
        dead.bind(("127.0.0.1", 0))
        dead_port = dead.getsockname()[1]
        dead.close()
        with relay("http", "127.0.0.1", dead_port, self.USER, self.PASSWORD) as r:
            s1, _, _, _ = self._http_get(r.port, target.port)
            self.assertEqual(s1, 502)
            c1 = self._connect_raw(r.port, target.port)
            cs1, _, _, _ = _read_full_http_response(c1, timeout=2.0)
            self.assertEqual(cs1, 502)

        # 2) Adversarial proxy cycling through 407, 502, 503, 504, RST, blackhole, malformed
        modes = ("407", "502", "503", "504", "rst", "blackhole", "malformed")

        def fail_proxy(conn, idx, stop):
            _read_http_head(conn, timeout=2.0)
            m = modes[idx % len(modes)]
            if m in ("407", "502", "503", "504"):
                conn.sendall(f"HTTP/1.1 {m} Err\r\nContent-Length: 3\r\n\r\nerr".encode())
            elif m == "rst":
                _rst_close(conn)
            elif m == "blackhole":
                stop.wait(5.0)
            elif m == "malformed":
                conn.sendall(b"JUNK_STATUS\r\n\r\n")

        fproxy = self._start_proxy(fail_proxy)
        with patch.object(prefill_proxy, "_CONNECT_TIMEOUT", 0.2), \
             patch.object(prefill_proxy, "_HTTP_TIMEOUT", 0.25), \
             relay("http", "127.0.0.1", fproxy.port, self.USER, self.PASSWORD) as r:
            for _ in modes:
                st, _, _, _ = self._http_get(r.port, target.port, timeout=2.0)
                self.assertEqual(st, 502)
            for _ in modes:
                cs = self._connect_raw(r.port, target.port, timeout=2.0)
                st, _, _, _ = _read_full_http_response(cs, timeout=2.0)
                self.assertEqual(st, 502)

        # 3) Untrusted self-signed HTTPS upstream proxy
        if self._tls_ctx is not None:
            tls_proxy = self._start_proxy(lambda c, i, s: None, tls_context=self._tls_ctx)
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("SSL_CERT_FILE", None)
                with relay("https", "127.0.0.1", tls_proxy.port, self.USER, self.PASSWORD) as r:
                    st, _, _, _ = self._http_get(r.port, target.port, timeout=2.0)
                    self.assertEqual(st, 502)

        # CRITICAL ASSERTION: ZERO direct connections ever reached target!
        self.assertEqual(
            target.connections_accepted,
            0,
            f"FAIL-OPEN VIOLATION: target received {target.connections_accepted} direct connections!",
        )

        # Positive control: healthy authenticating upstream proxy DOES reach target (GET + CONNECT)
        def healthy_proxy(conn, idx, stop):
            dest = None
            try:
                head, rest = _read_http_head(conn, timeout=3.0)
                if not head:
                    return
                lines = head.decode("latin-1").split("\r\n")
                method, tgt, _ = lines[0].split(" ", 2)
                hdrs = {
                    k.strip().lower(): v.strip()
                    for line in lines[1:]
                    if ":" in line
                    for k, v in [line.split(":", 1)]
                }
                if hdrs.get("proxy-authorization") != expected_auth:
                    conn.sendall(b"HTTP/1.1 407 Denied\r\nContent-Length: 0\r\n\r\n")
                    return
                dest = socket.create_connection(("127.0.0.1", target.port), timeout=3.0)
                if method == "CONNECT":
                    conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    if rest:
                        dest.sendall(rest)
                    data = conn.recv(4096)
                    dest.sendall(data)
                    conn.sendall(dest.recv(4096))
                else:
                    dest.sendall(b"GET /ok HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
                    conn.sendall(_read_all_until_eof(dest, timeout=3.0))
            finally:
                _close_quietly(dest)

        hproxy = self._start_proxy(healthy_proxy)
        with relay("http", "127.0.0.1", hproxy.port, self.USER, self.PASSWORD) as r:
            st, _, body, _ = self._http_get(r.port, target.port, timeout=3.0)
            self.assertEqual(st, 200)
            self.assertEqual(body, b"canary-origin-ok")
            cs = self._connect_raw(r.port, target.port, timeout=3.0)
            head, _ = _read_http_head(cs, timeout=3.0)
            self.assertIn(b"200 Connection Established", head)
            cs.sendall(b"hello-target")
            self.assertEqual(cs.recv(64), b"hello-target")
            _close_quietly(cs)

        self.assertEqual(target.connections_accepted, 2)


if __name__ == "__main__":
    unittest.main()
