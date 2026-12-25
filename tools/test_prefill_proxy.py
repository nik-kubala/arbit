"""Offline tests for tools/prefill_proxy.py relay() contract.

Local mock authenticating upstream proxy + local origin/echo servers only.
No real providers, no configuration tests (Main owns those).
"""
import base64
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from prefill_proxy import relay


def basic(user, password):
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


class Buffered:
    """Socket wrapper keeping bytes past a header block intact."""

    def __init__(self, sock):
        self.sock = sock
        self.buf = b""

    def read_until(self, sep=b"\r\n\r\n", limit=65536):
        while sep not in self.buf:
            chunk = self.sock.recv(16384)
            if not chunk:
                break
            self.buf += chunk
            if len(self.buf) > limit:
                break
        idx = self.buf.find(sep)
        if idx < 0:
            out, self.buf = self.buf, b""
            return out, b""
        head = self.buf[: idx + len(sep)]
        rest = self.buf[idx + len(sep) :]
        self.buf = b""
        return head, rest

    def read_exact(self, n):
        out = self.buf
        self.buf = b""
        while len(out) < n:
            chunk = self.sock.recv(min(16384, n - len(out)))
            if not chunk:
                break
            out += chunk
        if len(out) > n:
            self.buf, out = out[n:], out[:n]
        return out

    def read_some_more(self, first=b""):
        out = first + self.buf
        self.buf = b""
        return out


def splice(a_sock, a_leftover, b_sock):
    """Bidirectional pump. Caller joins threads, then closes BOTH sockets.

    Each pump half-closes the peer write side on EOF/error and then closes
    its source socket: closing the source unblocks the sibling pump parked
    in recv() on it, so the pair always terminates once either side ends.
    Join-then-close in the caller (see MockProxy) avoids closing a socket
    out from under a pump that has not started yet.
    """
    def pump(src, src_leftover, dst):
        try:
            if src_leftover:
                dst.sendall(src_leftover)
            while True:
                data = src.recv(16384)
                if not data:
                    break
                dst.sendall(data)
        except (OSError, ssl.SSLError):
            pass
        finally:
            for fn in (lambda: dst.shutdown(socket.SHUT_WR),
                       lambda: src.shutdown(socket.SHUT_RDWR),
                       src.close):
                try:
                    fn()
                except (OSError, ssl.SSLError):
                    pass

    threads = [
        threading.Thread(target=pump, args=(a_sock, a_leftover, b_sock), daemon=True),
        threading.Thread(target=pump, args=(b_sock, b"", a_sock), daemon=True),
    ]
    for t in threads:
        t.start()
    return threads


def close_quietly(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except (OSError, ssl.SSLError):
        pass
    try:
        sock.close()
    except (OSError, ssl.SSLError):
        pass


def parse_head(head):
    lines = head.decode("iso-8859-1").split("\r\n")
    start = lines[0] if lines else ""
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return start, headers


class OriginHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _record(self, body=b""):
        lowered = {k.lower(): v for k, v in self.headers.items()}
        self.server.records.append(
            (self.command, self.path, lowered, body)
        )

    def do_GET(self):
        self._record()
        body = f"get-ok:{self.path}".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        self._record(body)
        out = b"post-echo:" + body
        self.send_response(201)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("X-Echo-Length", str(len(body)))
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


class EchoServer(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self.conns = []

    def run(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.conns.append(conn)
            threading.Thread(target=self._echo, args=(conn,), daemon=True).start()

    @staticmethod
    def _echo(conn):
        try:
            while True:
                data = conn.recv(16384)
                if not data:
                    break
                conn.sendall(data)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self):
        close_quietly(self.sock)
        for c in self.conns:
            close_quietly(c)


class MockProxy(threading.Thread):
    """Authenticating HTTP proxy. 407 body deliberately leaks what it saw."""

    MARKER = b"UPSTREAM-407-SENSITIVE-MARKER"

    def __init__(self, username, password, tls_context=None, barrier=None, gate=None):
        super().__init__(daemon=True)
        self.expected = basic(username, password)
        self.barrier = barrier
        # gate: optional (entered, release) Events; handler pauses after
        # recording/authenticating but before answering, so tests can shut
        # the relay down with a request genuinely in flight upstream.
        # release is awaited with a bounded timeout so a buggy relay can
        # never wedge the mock forever.
        self.gate = gate
        self.tls_context = tls_context
        self.records = []  # (start_line, headers, body)
        self.client_conns = []
        self._stopped = threading.Event()
        raw = socket.socket()
        raw.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        raw.bind(("127.0.0.1", 0))
        raw.listen(16)
        raw.settimeout(0.2)
        self.sock = raw
        self.port = raw.getsockname()[1]

    def run(self):
        while not self._stopped.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                if self._stopped.is_set():
                    return
                continue
            if self.tls_context is not None:
                try:
                    conn = self.tls_context.wrap_socket(conn, server_side=True)
                except (OSError, ssl.SSLError):
                    try:
                        conn.close()
                    except OSError:
                        pass
                    continue
            self.client_conns.append(conn)
            threading.Thread(target=self._serve_client, args=(conn,), daemon=True).start()

    def _serve_client(self, conn):
        dest = None
        threads = ()
        try:
            reader = Buffered(conn)
            head, rest = reader.read_until()
            if not head:
                return
            start, headers = parse_head(head)
            parts = start.split(" ")
            method = parts[0] if parts else ""
            target = parts[1] if len(parts) > 1 else ""
            body = rest
            if method not in ("CONNECT", "GET"):
                n = int(headers.get("content-length") or 0)
                if n > len(body):
                    body += reader.read_exact(n - len(body))
                body = body[:n]
            self.records.append((start, headers, body))
            if headers.get("proxy-authorization") != self.expected:
                seen = headers.get("proxy-authorization", "<none>").encode()
                payload = self.MARKER + b" saw=" + seen
                conn.sendall(
                    b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                    b'Proxy-Authenticate: Basic realm="mock"\r\n'
                    b"Content-Type: text/plain\r\n"
                    b"Content-Length: " + str(len(payload)).encode() + b"\r\n\r\n" + payload
                )
                return
            if self.barrier is not None:
                try:
                    self.barrier.wait(timeout=5)
                except threading.BrokenBarrierError:
                    pass
            if self.gate is not None:
                entered, release = self.gate
                entered.set()
                release.wait(timeout=10)
            if method == "CONNECT":
                host, _, port_s = target.rpartition(":")
                dest = socket.create_connection((host.strip("[]"), int(port_s)), timeout=5)
                conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                threads = splice(conn, rest, dest)
                for t in threads:
                    t.join(timeout=30)
                return
            # Absolute-form: http://host:port/path...
            from urllib.parse import urlsplit

            u = urlsplit(target)
            dest = socket.create_connection((u.hostname, u.port or 80), timeout=5)
            path = u.path or "/"
            if u.query:
                path += "?" + u.query
            fwd_headers = {k: v for k, v in headers.items()
                           if k != "proxy-authorization"}
            fwd_headers["connection"] = "close"
            lines = [f"{method} {path} HTTP/1.1", f"Host: {u.netloc}"]
            for k, v in fwd_headers.items():
                if k == "host":
                    continue
                lines.append(f"{k}: {v}")
            dest.sendall(("\r\n".join(lines) + "\r\n\r\n").encode() + body)
            while True:
                data = dest.recv(16384)
                if not data:
                    break
                conn.sendall(data)
        except (OSError, ssl.SSLError, ValueError):
            pass
        finally:
            for t in threads:
                t.join(timeout=5)
            if dest is not None:
                close_quietly(dest)
            close_quietly(conn)

    def close(self):
        self._stopped.set()
        if self.gate is not None:
            self.gate[1].set()
        close_quietly(self.sock)
        for c in self.client_conns:
            close_quietly(c)


class RelayProxyTest(unittest.TestCase):
    USER = "alice-upstream"
    PASSWORD = "s3cret-pw-A"
    CLIENT_BAD = "Basic " + base64.b64encode(b"client-bogus:badpw").decode()

    def setUp(self):
        self.origin = ThreadingHTTPServer(("127.0.0.1", 0), OriginHandler)
        self.origin.records = []
        self.origin_port = self.origin.server_address[1]
        threading.Thread(target=self.origin.serve_forever, daemon=True).start()
        self.echo = EchoServer()
        self.echo.start()
        self._cleanup = []

    def tearDown(self):
        for fn in reversed(self._cleanup):
            try:
                fn()
            except Exception:
                pass
        self.origin.shutdown()
        self.origin.server_close()
        self.echo.close()

    # -- helpers ---------------------------------------------------------
    def mock_proxy(self, user=None, password=None, **kw):
        p = MockProxy(user or self.USER, password or self.PASSWORD, **kw)
        p.start()
        self._cleanup.append(p.close)
        return p

    def enter_relay(self, cm):
        """Enter a manually-built relay cm and register it for cleanup."""
        r = cm.__enter__()
        self._cleanup.append(lambda cm=cm: cm.__exit__(None, None, None))
        return r

    def use_relay(self, scheme="http", host="127.0.0.1", port=None,
                  user=None, password=None):
        return self.enter_relay(relay(scheme, host, port, user, password))

    def assert_no_secrets(self, raw, *extra_secrets):
        secrets = [self.PASSWORD.encode(), self.CLIENT_BAD.encode(),
                   b"badpw", b"client-bogus", MockProxy.MARKER,
                   basic(self.USER, self.PASSWORD).encode()]
        for s in extra_secrets:
            secrets.append(s.encode() if isinstance(s, str) else s)
        for secret in secrets:
            if secret:
                self.assertNotIn(secret, raw)

    def read_response(self, sock, timeout=5):
        sock.settimeout(timeout)
        reader = Buffered(sock)
        head, rest = reader.read_until()
        if not head:
            return 0, {}, b"", b""
        start, headers = parse_head(head)
        body = rest
        if "content-length" in headers:
            n = int(headers["content-length"])
            if len(body) < n:
                body += reader.read_exact(n - len(body))
            body = body[:n]
        status = int(start.split(" ")[1]) if len(start.split(" ")) > 1 else 0
        return status, headers, body, head

    def read_raw_until_eof_or_timeout(self, sock, timeout=3):
        sock.settimeout(timeout)
        chunks = []
        try:
            while True:
                data = sock.recv(16384)
                if not data:
                    break
                chunks.append(data)
        except (socket.timeout, TimeoutError):
            pass
        return b"".join(chunks)

    def http_via_relay(self, relay_port, method, path, body=b"", extra=b""):
        url = f"http://127.0.0.1:{self.origin_port}{path}".encode()
        req = method + b" " + url + b" HTTP/1.1\r\nHost: 127.0.0.1\r\n"
        req += b"Proxy-Authorization: " + self.CLIENT_BAD.encode() + b"\r\n"
        req += b"X-Client-Mark: yes\r\nConnection: close\r\n"
        if body or method == b"POST":
            req += b"Content-Length: " + str(len(body)).encode() + b"\r\n"
        req += extra + b"\r\n" + body
        with socket.create_connection(("127.0.0.1", relay_port), timeout=5) as s:
            s.sendall(req)
            return self.read_response(s)

    def connect_via_relay(self, relay_port, echo_port=None):
        """Open socket, send CONNECT, consume 200 head; return (sock, reader, rest)."""
        s = socket.create_connection(("127.0.0.1", relay_port), timeout=5)
        self._cleanup.append(lambda s=s: close_quietly(s))
        s.sendall(
            f"CONNECT 127.0.0.1:{echo_port or self.echo.port} HTTP/1.1\r\n"
            f"Host: 127.0.0.1\r\n\r\n".encode())
        s.settimeout(5)
        reader = Buffered(s)
        head, rest = reader.read_until()
        self.assertIn(b" 200 ", b" " + head.split(b"\r\n")[0] + b" ")
        self.assert_no_secrets(head)
        return s, reader, rest

    def assert_duplex(self, sock, reader, rest=b""):
        """Prove simultaneous bidirectional flow, not ping-pong.

        Payload A is sent, then payload B is sent BEFORE A's echo is read.
        A recv loop (via the Buffered reader, so any bytes already buffered
        past the CONNECT head are not lost) must then yield A+B in order,
        then a third round-trip C. A relay that serializes directions or
        closes one side after the first reply fails the A+B-before-read or
        the C round-trip.
        """
        a = b"duplex-A\x00\xff" * 64
        b = b"duplex-B-simultaneous" * 64
        c = b"duplex-C-third-round"
        sock.sendall(a)
        sock.sendall(b)  # both in flight before any read: truly simultaneous
        want = a + b
        got = rest
        rest = b""
        while len(got) < len(want):
            chunk = reader.sock.recv(16384)
            self.assertTrue(chunk, "tunnel closed mid-duplex-exchange")
            got += chunk
        self.assertEqual(got[: len(want)], want)
        self.assertEqual(got[len(want):], b"")
        sock.sendall(c)
        got_c = b""
        while len(got_c) < len(c):
            chunk = sock.recv(16384)
            self.assertTrue(chunk, "tunnel closed before third round-trip")
            got_c += chunk
        self.assertEqual(got_c[: len(c)], c)

    def exit_relay(self, cm, timeout=5):
        """Exit context in a thread; fail (not hang) if shutdown stalls."""
        done = threading.Event()

        def _exit():
            try:
                cm.__exit__(None, None, None)
            finally:
                done.set()

        t = threading.Thread(target=_exit, daemon=True)
        t.start()
        self.assertTrue(done.wait(timeout), "relay shutdown hung")
        t.join(timeout)

    def assert_upstream_closed(self, proxy, timeout=5):
        """Mock-held upstream conn(s) must observe EOF/reset within timeout.

        A timeout is a failure (socket still open), never swallowed. Filenos
        already closed by the mock's own handler finally count as closed.
        """
        self.assertTrue(proxy.client_conns, "mock never saw an upstream connection")
        for conn in proxy.client_conns:
            if conn.fileno() == -1:
                continue
            conn.settimeout(timeout)
            try:
                data = conn.recv(16384)
            except (ConnectionResetError, ssl.SSLError):
                data = b""
            self.assertEqual(data, b"", "upstream socket still open after shutdown")

    # -- SOCKS5 upstream (drive the mock peer from the test thread) --------
    def socks_exchange(self, request, *, auth=True):
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(3)
        r = self.use_relay("socks5", port=listener.getsockname()[1],
                           user="u" if auth else None, password="pä" if auth else None)
        client = socket.create_connection(("127.0.0.1", r.port), timeout=3)
        self.addCleanup(client.close)
        client.sendall(request)
        upstream, _ = listener.accept()
        self.addCleanup(upstream.close)
        upstream.settimeout(3)
        peer = Buffered(upstream)
        self.assertEqual(peer.read_exact(3), b"\x05\x01\x02" if auth else b"\x05\x01\x00")
        return r, client, peer

    def test_socks5_authenticated_connect_remote_dns_and_buffered_bytes(self):
        lookup = socket.getaddrinfo
        lookups = []

        def loopback_only(host, *args, **kwargs):
            lookups.append(host)
            if host != "127.0.0.1":
                raise OSError("no external DNS")
            return lookup(host, *args, **kwargs)

        with patch.object(socket, "getaddrinfo", loopback_only):
            r, client, peer = self.socks_exchange(
                b"CONNECT test.invalid:443 HTTP/1.1\r\nHost: test.invalid\r\n\r\nhello")
            peer.sock.sendall(b"\x05\x02")
            self.assertEqual(peer.read_exact(7), b"\x01\x01u\x03p\xc3\xa4")
            peer.sock.sendall(b"\x01\x00")
            self.assertEqual(peer.read_exact(19), b"\x05\x01\x00\x03\x0ctest.invalid\x01\xbb")
            peer.sock.sendall(b"\x05\x00\x00\x04" + bytes(18) + b"world")
            head, rest = Buffered(client).read_until()
            self.assertIn(b" 200 ", head)
            self.assertEqual(rest + Buffered(client).read_exact(5 - len(rest)), b"world")
            self.assertEqual(peer.read_exact(5), b"hello")
            self.assertFalse(r.failed.is_set())
            self.assertEqual(set(lookups), {"127.0.0.1"})

    def test_socks5_http_sends_origin_form_and_strips_proxy_credentials(self):
        r, client, peer = self.socks_exchange(
            b"GET http://test.invalid:8080/a?q=b HTTP/1.1\r\nHost: wrong.invalid\r\n"
            b"Proxy-Authorization: Basic bogus\r\n\r\n")
        peer.sock.sendall(b"\x05\x02")
        self.assertEqual(peer.read_exact(7), b"\x01\x01u\x03p\xc3\xa4")
        peer.sock.sendall(b"\x01\x00")
        self.assertEqual(peer.read_exact(19), b"\x05\x01\x00\x03\x0ctest.invalid\x1f\x90")
        peer.sock.sendall(b"\x05\x00\x00\x03\x03bnd\x00\x00")
        head, _ = peer.read_until()
        line, headers = parse_head(head)
        self.assertEqual(line, "GET /a?q=b HTTP/1.1")
        self.assertEqual(headers["host"], "test.invalid:8080")
        self.assertNotIn("proxy-authorization", headers)
        peer.sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        self.assertEqual(self.read_response(client)[2], b"ok")
        self.assertFalse(r.failed.is_set())

    def test_socks5_method_downgrade_auth_failure_and_connect_denial_fail_closed(self):
        for stage in ("downgrade", "auth", "denied", "invalid", "truncated"):
            with self.subTest(stage=stage):
                r, client, peer = self.socks_exchange(
                    b"CONNECT 127.0.0.1:443 HTTP/1.1\r\n\r\npayload")
                if stage == "downgrade":
                    peer.sock.sendall(b"\x05\x00")
                else:
                    peer.sock.sendall(b"\x05\x02")
                    self.assertEqual(peer.read_exact(7), b"\x01\x01u\x03p\xc3\xa4")
                    if stage == "auth":
                        peer.sock.sendall(b"\x01\x01")
                    else:
                        peer.sock.sendall(b"\x01\x00")
                        self.assertEqual(peer.read_exact(10), b"\x05\x01\x00\x01\x7f\x00\x00\x01\x01\xbb")
                        peer.sock.sendall({"denied": b"\x05\x05\x00\x01",
                                           "invalid": b"\x05\x00\x00\x09",
                                           "truncated": b"\x05\x00\x00\x01\x7f"}[stage])
                        peer.sock.shutdown(socket.SHUT_WR)
                status, _, body, head = self.read_response(client)
                self.assertEqual((status, body), (502, b"Bad Gateway\n"))
                self.assert_no_secrets(head + body, "pä")
                self.assertTrue(r.failed.is_set())
                self.assertEqual(peer.sock.recv(32), b"")

    def test_socks5_handshake_deadline_applies_to_http(self):
        with patch("prefill_proxy._CONNECT_TIMEOUT", .3):
            r, client, peer = self.socks_exchange(b"GET http://test.invalid/ HTTP/1.1\r\n\r\n", auth=False)
            peer.sock.sendall(b"\x05")
            self.assertEqual(self.read_response(client, timeout=2)[0], 502)
            self.assertTrue(r.failed.is_set())

    def test_socks5_rejects_invalid_auth_octet_lengths_before_listening(self):
        for user, password in [("", "p"), ("u", ""), ("é" * 128, "p"), ("u", "p" * 256)]:
            with self.assertRaises(ValueError):
                with relay("socks5", "127.0.0.1", 1080, user, password):
                    pass

    # -- plain HTTP ------------------------------------------------------
    def test_http_get_auth_injected_client_auth_replaced(self):
        proxy = self.mock_proxy()
        r = self.use_relay(port=proxy.port, user=self.USER, password=self.PASSWORD)
        status, headers, body, head = self.http_via_relay(r.port, b"GET", "/hello?q=1")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"get-ok:/hello?q=1")
        self.assert_no_secrets(head + body)
        self.assertEqual(len(proxy.records), 1)
        _, ph, _ = proxy.records[0]
        self.assertEqual(ph.get("proxy-authorization"), basic(self.USER, self.PASSWORD))
        self.assertNotEqual(ph.get("proxy-authorization"), self.CLIENT_BAD)
        # Origin saw the request, never the (client or upstream) proxy auth.
        self.assertEqual(len(self.origin.records), 1)
        _, opath, oh, _ = self.origin.records[0]
        self.assertEqual(opath, "/hello?q=1")
        self.assertEqual(oh.get("x-client-mark"), "yes")
        self.assertNotIn("proxy-authorization", oh)
        self.assertFalse(r.failed.is_set())

    def test_http_post_body_forwarded_intact(self):
        proxy = self.mock_proxy()
        r = self.use_relay(port=proxy.port, user=self.USER, password=self.PASSWORD)
        payload = bytes(range(256)) * 4 + b"\x00binary\r\n\r\nnot-headers"
        status, headers, body, head = self.http_via_relay(
            r.port, b"POST", "/submit", body=payload)
        self.assertEqual(status, 201)
        self.assertEqual(body, b"post-echo:" + payload)
        self.assert_no_secrets(head + body)
        self.assertEqual(len(self.origin.records), 1)
        _, opath, oh, obody = self.origin.records[0]
        self.assertEqual(opath, "/submit")
        self.assertEqual(obody, payload)
        self.assertEqual(proxy.records[0][2], payload)
        self.assertFalse(r.failed.is_set())

    def test_http_no_credentials_when_none_configured(self):
        proxy = self.mock_proxy()
        r = self.use_relay(port=proxy.port, user=None, password=None)
        # Mock requires auth, so with no upstream creds the relay must fail
        # cleanly (failed set, nothing sensitive reflected) -- not succeed.
        status, headers, body, head = self.http_via_relay(r.port, b"GET", "/nope")
        self.assert_no_secrets(head + body)
        self.assertNotEqual(status, 200)
        self.assertTrue(r.failed.wait(3))

    # -- CONNECT ---------------------------------------------------------
    def test_silent_connect_fails_before_navigation_and_never_tunnels(self):
        entered, release = threading.Event(), threading.Event()
        proxy = self.mock_proxy(gate=(entered, release))
        r = self.use_relay(port=proxy.port, user=self.USER, password=self.PASSWORD)
        with patch('prefill_proxy._CONNECT_TIMEOUT', .25, create=True), \
                socket.create_connection(('127.0.0.1', r.port), timeout=2) as client:
            client.sendall(b'CONNECT 127.0.0.1:443 HTTP/1.1\r\nHost: 127.0.0.1:443\r\n\r\n')
            self.assertTrue(entered.wait(1))
            status, _, body, head = self.read_response(client, timeout=2)
            self.assertEqual(status, 502)
            self.assertTrue(r.failed.is_set())
            self.assert_no_secrets(head + body)

    def test_connect_preserves_http2_preface_and_binary_frames(self):
        proxy = self.mock_proxy()
        r = self.use_relay(port=proxy.port, user=self.USER, password=self.PASSWORD)
        client, reader, rest = self.connect_via_relay(r.port)
        with client:
            stream = b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n' + bytes.fromhex('000000040000000000')
            client.sendall(stream)
            self.assertEqual(rest + reader.read_exact(len(stream) - len(rest)), stream)

    def test_connect_duplex_simultaneous_both_directions(self):
        proxy = self.mock_proxy()
        r = self.use_relay(port=proxy.port, user=self.USER, password=self.PASSWORD)
        s, reader, rest = self.connect_via_relay(r.port)
        try:
            self.assert_duplex(s, reader, rest)
            self.assertEqual(
                proxy.records[0][1].get("proxy-authorization"),
                basic(self.USER, self.PASSWORD))
            self.assertFalse(r.failed.is_set())
        finally:
            close_quietly(s)

    # -- failures --------------------------------------------------------
    def test_relay_rechecks_entire_dns_answer_before_each_dial(self):
        import prefill_proxy

        # A previous preflight got a public IP; the next lookup may differ.
        r = prefill_proxy._Relay("socks5", "upstream.invalid", 1080, "u", "p")
        self.addCleanup(r.close)
        public = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 1080))
        for address in ("127.0.0.1", "10.0.0.5", "169.254.1.1", "224.0.0.1",
                        "fec0::1", "ff02::1", "::ffff:8.8.8.8", "::1"):
            family = socket.AF_INET6 if ":" in address else socket.AF_INET
            blocked = (family, socket.SOCK_STREAM, 6, "", (address, 1080))
            with self.subTest(address=address), \
                    patch.object(socket, "getaddrinfo", return_value=[public, blocked]), \
                    patch.object(socket.socket, "connect_ex", return_value=1) as dial:
                with self.assertRaises(prefill_proxy._UpstreamError):
                    r._connect_tcp(time.monotonic() + 1)
                dial.assert_not_called()

    def test_rebound_proxy_hostname_cannot_reach_loopback_with_credentials(self):
        proxy = self.mock_proxy()
        r = self.use_relay(host="upstream.invalid", port=proxy.port, user=self.USER, password=self.PASSWORD)
        lookup = socket.getaddrinfo

        def rebind(host, *args, **kwargs):
            return lookup("127.0.0.1", *args, **kwargs)

        with patch.object(socket, "getaddrinfo", rebind):
            status, _, body, head = self.http_via_relay(r.port, b"GET", "/rebind")
        self.assertEqual(status, 502)
        self.assertTrue(r.failed.is_set())
        self.assert_no_secrets(head + body, "upstream.invalid")
        self.assertEqual(proxy.records, [])

    def test_wrong_auth_407_sanitized_and_failed_set(self):
        proxy = self.mock_proxy()
        r = self.use_relay(port=proxy.port, user=self.USER, password="wrong-pw-B")
        status, headers, body, head = self.http_via_relay(r.port, b"GET", "/secret")
        raw = head + body
        self.assert_no_secrets(raw, "wrong-pw-B", basic(self.USER, "wrong-pw-B").encode())
        self.assertNotIn(MockProxy.MARKER, raw)
        self.assertEqual(status, 502, "upstream 407 must become sanitized 502")
        self.assertEqual(body, b"Bad Gateway\n")
        self.assertNotIn("proxy-authenticate", headers)

    def test_connect_wrong_auth_sanitized_and_failed_set(self):
        proxy = self.mock_proxy()
        r = self.use_relay(port=proxy.port, user="bob", password="nope-pw-C")
        with socket.create_connection(("127.0.0.1", r.port), timeout=5) as s:
            s.sendall(f"CONNECT 127.0.0.1:{self.echo.port} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
            raw = self.read_raw_until_eof_or_timeout(s)
        self.assert_no_secrets(raw, "nope-pw-C", basic("bob", "nope-pw-C").encode())
        self.assertNotIn(b"200", raw.split(b"\r\n")[0] if raw else b"")
        self.assertTrue(r.failed.wait(3))

    def test_unreachable_upstream_fails_cleanly(self):
        dead = socket.socket()
        dead.bind(("127.0.0.1", 0))
        dead_port = dead.getsockname()[1]
        dead.close()  # nothing listens now
        r = self.use_relay(port=dead_port, user=self.USER, password=self.PASSWORD)
        status, headers, body, head = self.http_via_relay(r.port, b"GET", "/x")
        self.assert_no_secrets(head + body)
        self.assertEqual(status, 502)
        self.assertEqual(body, b"Bad Gateway\n")
        self.assertTrue(r.failed.wait(3), "unreachable upstream must set .failed")
        self.assertEqual(self.origin.records, [])

    # -- concurrency: different credentials per relay --------------------
    def test_concurrent_relays_use_their_own_credentials(self):
        barrier = threading.Barrier(2)
        p1 = self.mock_proxy("user-one", "pw-one-D", barrier=barrier)
        p2 = self.mock_proxy("user-two", "pw-two-E", barrier=barrier)
        r1 = self.use_relay(port=p1.port, user="user-one", password="pw-one-D")
        r2 = self.use_relay(port=p2.port, user="user-two", password="pw-two-E")
        results = {}

        def fetch(name, rport, path):
            try:
                results[name] = self.http_via_relay(rport, b"GET", path)
            except Exception as exc:  # surfaced by assertions below
                results[name] = exc

        threads = [
            threading.Thread(target=fetch, args=("one", r1.port, "/one")),
            threading.Thread(target=fetch, args=("two", r2.port, "/two")),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        for name, expect in (("one", b"get-ok:/one"), ("two", b"get-ok:/two")):
            res = results.get(name)
            self.assertIsInstance(res, tuple, f"{name}: {res!r}")
            self.assertEqual(res[0], 200)
            self.assertEqual(res[2], expect)
        auth1 = [h.get("proxy-authorization") for _, h, _ in p1.records]
        auth2 = [h.get("proxy-authorization") for _, h, _ in p2.records]
        self.assertEqual(auth1, [basic("user-one", "pw-one-D")])
        self.assertEqual(auth2, [basic("user-two", "pw-two-E")])
        self.assertFalse(r1.failed.is_set())
        self.assertFalse(r2.failed.is_set())

    # -- shutdown --------------------------------------------------------
    def _shutdown_live_tunnel(self, scheme, tls_context=None):
        """CONNECT tunnel live; exit must close client AND upstream sockets."""
        baseline = threading.active_count()
        proxy = self.mock_proxy(tls_context=tls_context)
        cm = relay(scheme, "127.0.0.1", proxy.port, self.USER, self.PASSWORD)
        r = self.enter_relay(cm)
        tunnel, reader, rest = self.connect_via_relay(r.port)
        idle = socket.create_connection(("127.0.0.1", r.port), timeout=5)
        try:
            self.assert_duplex(tunnel, reader, rest)
            self.assertTrue(proxy.client_conns, "mock should hold upstream conn")
            self.exit_relay(cm)
            # Client side of the tunnel is closed by the relay...
            tunnel.settimeout(3)
            try:
                self.assertEqual(tunnel.recv(64), b"",
                                 "open tunnel socket not closed on shutdown")
            except (ConnectionResetError, BrokenPipeError):
                pass
            # ...and so is the relay's upstream socket (P1-1 regression:
            # detached raw socket never shut the live SSLSocket down).
            self.assert_upstream_closed(proxy)
            deadline = time.time() + 4
            while time.time() < deadline and threading.active_count() > baseline + 1:
                time.sleep(0.05)
            self.assertLessEqual(
                threading.active_count(), baseline + 1,
                "relay/mock threads leaked after shutdown")
            with self.assertRaises(OSError):
                socket.create_connection(("127.0.0.1", r.port), timeout=2)
        finally:
            close_quietly(tunnel)
            close_quietly(idle)

    def test_shutdown_closes_live_tunnel_and_upstream(self):
        self._shutdown_live_tunnel("http")

    def test_shutdown_inflight_request_upstream_closed(self):
        """Relay exit while a plain-HTTP request is parked upstream.

        The gated mock has recorded+authenticated the request but not yet
        answered; relay close() must force-close the upstream socket (mock
        sees EOF) and return promptly, not wait out the 60s upstream timeout.
        """
        entered, release = threading.Event(), threading.Event()
        proxy = self.mock_proxy(gate=(entered, release))
        cm = relay("http", "127.0.0.1", proxy.port, self.USER, self.PASSWORD)
        r = self.enter_relay(cm)
        outcome = {}

        def fetch():
            try:
                outcome["res"] = self.http_via_relay(r.port, b"GET", "/inflight")
            except Exception as exc:
                outcome["err"] = exc

        t = threading.Thread(target=fetch, daemon=True)
        t.start()
        try:
            self.assertTrue(entered.wait(5), "mock never saw the in-flight request")
            self.exit_relay(cm)
            self.assert_upstream_closed(proxy)
            t.join(5)
            self.assertFalse(t.is_alive(), "client fetch hung after shutdown")
            raw = repr(outcome.get("err", "")).encode()
            res = outcome.get("res")
            if res:
                raw += res[2] + res[3]
            self.assert_no_secrets(raw)
        finally:
            release.set()
            if proxy.client_conns:
                close_quietly(proxy.client_conns[0])

    def test_shutdown_closes_speculative_idle_client_socket(self):
        """Chrome-style idle socket connected but never sent anything (P1-3)."""
        proxy = self.mock_proxy()
        cm = relay("http", "127.0.0.1", proxy.port, self.USER, self.PASSWORD)
        r = self.enter_relay(cm)
        idle = socket.create_connection(("127.0.0.1", r.port), timeout=5)
        try:
            time.sleep(0.2)  # allow relay accept/thread spawn to settle
            self.exit_relay(cm)
            idle.settimeout(3)
            try:
                self.assertEqual(idle.recv(64), b"",
                                 "idle accepted socket not closed on shutdown")
            except (ConnectionResetError, BrokenPipeError):
                pass
            self.assertEqual(proxy.records, [], "idle socket must not reach upstream")
        finally:
            close_quietly(idle)

    # -- TLS upstream ------------------------------------------------------
    def _tls_material(self, td):
        """Generate a local self-signed cert for 127.0.0.1 via openssl CLI."""
        openssl = shutil.which("openssl")
        if not openssl:
            self.skipTest("openssl unavailable for local self-signed cert")
        cert, key = Path(td) / "cert.pem", Path(td) / "key.pem"
        proc = subprocess.run(
            [openssl, "req", "-x509", "-newkey", "rsa:2048", "-keyout", str(key),
             "-out", str(cert), "-days", "1", "-nodes", "-subj", "/CN=127.0.0.1",
             "-addext", "subjectAltName=IP:127.0.0.1,DNS:localhost"],
            capture_output=True, timeout=30)
        if proc.returncode != 0:
            self.skipTest(f"openssl certgen failed: {proc.stderr[:200]!r}")
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(cert), str(key))
        return cert, ctx

    def test_tls_upstream_selfsigned_rejected_without_env(self):
        """Without SSL_CERT_FILE trust, self-signed upstream fails closed."""
        if not hasattr(ssl, "PROTOCOL_TLS_SERVER"):
            self.skipTest("no TLS server support")
        with tempfile.TemporaryDirectory() as td:
            _cert, ctx = self._tls_material(td)
            proxy = self.mock_proxy(tls_context=ctx)
            saved = os.environ.pop("SSL_CERT_FILE", None)
            try:
                r = self.use_relay(scheme="https", port=proxy.port,
                                   user=self.USER, password=self.PASSWORD)
            finally:
                if saved is not None:
                    os.environ["SSL_CERT_FILE"] = saved
            status, headers, body, head = self.http_via_relay(r.port, b"GET", "/tls")
            self.assertEqual(status, 502)
            self.assertEqual(body, b"Bad Gateway\n")
            self.assert_no_secrets(head + body)
            self.assertTrue(r.failed.is_set())
            self.assertEqual(proxy.records, [])

    def test_tls_upstream_verified_via_ssl_cert_file(self):
        """Positive verified-TLS path.

        SSL_CERT_FILE is set (test process only, via patch.dict) BEFORE the
        relay context is created, so ssl.create_default_context() in the
        relay (W9) trusts our local self-signed cert. The env var never
        leaks to other tests (patch.dict restores). Proves: TLS handshake +
        auth injection over TLS (GET), simultaneous duplex CONNECT over the
        TLS hop (P1-2 regression surface), and prompt live-tunnel shutdown
        closing the SSLSocket upstream side (P1-1 regression).
        """
        if not hasattr(ssl, "PROTOCOL_TLS_SERVER"):
            self.skipTest("no TLS server support")
        with tempfile.TemporaryDirectory() as td:
            cert, ctx = self._tls_material(td)
            proxy = self.mock_proxy(tls_context=ctx)
            with patch.dict(os.environ, {"SSL_CERT_FILE": str(cert)}):
                cm = relay("https", "127.0.0.1", proxy.port,
                           self.USER, self.PASSWORD)
                r = self.enter_relay(cm)
                try:
                    status, headers, body, head = self.http_via_relay(
                        r.port, b"GET", "/tls-ok")
                    self.assertEqual(status, 200)
                    self.assertEqual(body, b"get-ok:/tls-ok")
                    self.assert_no_secrets(head + body)
                    self.assertEqual(
                        proxy.records[-1][1].get("proxy-authorization"),
                        basic(self.USER, self.PASSWORD))
                    self.assertFalse(r.failed.is_set())
                    tunnel, reader, rest = self.connect_via_relay(r.port)
                    try:
                        self.assert_duplex(tunnel, reader, rest)
                    finally:
                        tunnel_open = tunnel
                    self.assertFalse(r.failed.is_set())
                    # Live TLS tunnel shutdown closes the live SSLSocket.
                    self.exit_relay(cm)
                    close_quietly(tunnel_open)
                    self.assert_upstream_closed(proxy)
                except Exception:
                    try:
                        cm.__exit__(None, None, None)
                    except Exception:
                        pass
                    raise

    def test_tls_connect_client_half_close_preserves_plaintext_and_no_ciphertext_leak(self):
        """Regression #1: SHUT_WR on SSLSocket must not clear _sslobj or leak TLS ciphertext."""
        if not hasattr(ssl, "PROTOCOL_TLS_SERVER"):
            self.skipTest("no TLS server support")
        with tempfile.TemporaryDirectory() as td:
            cert, ctx = self._tls_material(td)
            ready_for_part2 = threading.Event()
            srv_done = threading.Event()
            srv_sock = socket.socket()
            srv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv_sock.bind(("127.0.0.1", 0))
            srv_sock.listen(4)
            srv_port = srv_sock.getsockname()[1]
            self._cleanup.append(lambda: close_quietly(srv_sock))

            def tls_proxy_server():
                try:
                    raw_c, _ = srv_sock.accept()
                    conn = ctx.wrap_socket(raw_c, server_side=True)
                    try:
                        r = Buffered(conn)
                        head, _ = r.read_until()
                        self.assertIn(b"CONNECT ", head)
                        conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                        # Wait for initial client ping
                        ping = conn.recv(64)
                        self.assertEqual(ping, b"ping")
                        conn.sendall(b"part1-ok\n")
                        # Wait until client half-closed (and relay processed EOF)
                        self.assertTrue(ready_for_part2.wait(5))
                        conn.sendall(b"AFTER-HALF-CLOSE-PLAINTEXT\n")
                        try:
                            conn.unwrap()
                        except Exception:
                            pass
                    finally:
                        close_quietly(conn)
                finally:
                    srv_done.set()

            t = threading.Thread(target=tls_proxy_server, daemon=True)
            t.start()

            with patch.dict(os.environ, {"SSL_CERT_FILE": str(cert)}):
                r = self.use_relay(scheme="https", port=srv_port,
                                   user=self.USER, password=self.PASSWORD)
                client, reader, rest = self.connect_via_relay(r.port, echo_port=443)
                client.sendall(b"ping")
                part1 = rest
                while b"part1-ok\n" not in part1:
                    chunk = client.recv(4096)
                    self.assertTrue(chunk, "closed before part1")
                    part1 += chunk
                self.assertEqual(part1, b"part1-ok\n")
                # Half-close client write side while upstream TLS still has data to send
                client.shutdown(socket.SHUT_WR)
                time.sleep(0.15)
                ready_for_part2.set()
                tail = self.read_raw_until_eof_or_timeout(client, timeout=3)
                self.assertEqual(tail, b"AFTER-HALF-CLOSE-PLAINTEXT\n")
                self.assertTrue(srv_done.wait(3))

    def test_relay_close_uses_raw_shutdown_without_clearing_sslobj(self):
        """Regression #1: _Relay.close() must not call SSLSocket.shutdown cross-thread."""
        import prefill_proxy

        class FakeSSL(ssl.SSLSocket):
            pass

        orig_ssl_shutdown = ssl.SSLSocket.shutdown
        called_ssl_shutdown = []

        def spy_ssl_shutdown(self_sock, how):
            called_ssl_shutdown.append(how)
            return orig_ssl_shutdown(self_sock, how)

        # Verify _force_close and _Relay.close use socket.socket.shutdown
        # rather than SSLSocket.shutdown by testing against a live TLS proxy gate.
        if not hasattr(ssl, "PROTOCOL_TLS_SERVER"):
            self.skipTest("no TLS server support")
        with tempfile.TemporaryDirectory() as td:
            cert, ctx = self._tls_material(td)
            entered, release = threading.Event(), threading.Event()
            proxy = self.mock_proxy(tls_context=ctx, gate=(entered, release))
            with patch.dict(os.environ, {"SSL_CERT_FILE": str(cert)}), \
                 patch.object(ssl.SSLSocket, "shutdown", spy_ssl_shutdown):
                cm = relay("https", "127.0.0.1", proxy.port, self.USER, self.PASSWORD)
                r = self.enter_relay(cm)
                outcome = {}

                def fetch():
                    try:
                        outcome["res"] = self.http_via_relay(r.port, b"GET", "/tls-close")
                    except Exception as exc:
                        outcome["err"] = exc

                t = threading.Thread(target=fetch, daemon=True)
                t.start()
                self.assertTrue(entered.wait(5))
                self.exit_relay(cm)
                t.join(5)
                release.set()
                self.assertEqual(called_ssl_shutdown, [])

    def test_relay_init_and_start_failures_do_not_leak_socketpair_fds(self):
        """Regression #12: startup errors in _Relay.__init__ / start() must close socketpair FDs."""
        import prefill_proxy

        created_pairs = []
        orig_socketpair = socket.socketpair

        def tracking_socketpair(*a, **kw):
            pair = orig_socketpair(*a, **kw)
            created_pairs.append(pair)
            return pair

        try:
            # 1) SSL context creation failure
            with patch("prefill_proxy.socket.socketpair", tracking_socketpair), \
                 patch("prefill_proxy.ssl.create_default_context", side_effect=RuntimeError("no tls")):
                with self.assertRaises(OSError):
                    with relay("https", "127.0.0.1", 9999, "u", "p"):
                        pass
                for r_sock, w_sock in created_pairs:
                    self.assertEqual(r_sock.fileno(), -1, "wake_r leaked on TLS ctx error")
                    self.assertEqual(w_sock.fileno(), -1, "wake_w leaked on TLS ctx error")
                created_pairs.clear()

            # 2) Listener bind failure after _Relay.__init__ created socketpair
            orig_socket = socket.socket

            class FailingBindSocket(orig_socket):
                def bind(self, *a, **kw):
                    raise OSError("bind denied")

            with patch("prefill_proxy.socket.socketpair", tracking_socketpair), \
                 patch("prefill_proxy.socket.socket", FailingBindSocket):
                with self.assertRaises(OSError):
                    with relay("http", "127.0.0.1", 9999, "u", "p"):
                        pass
                self.assertEqual(len(created_pairs), 1)
                for r_sock, w_sock in created_pairs:
                    self.assertEqual(r_sock.fileno(), -1, "wake_r leaked on start() error")
                    self.assertEqual(w_sock.fileno(), -1, "wake_w leaked on start() error")
        finally:
            for r_sock, w_sock in created_pairs:
                close_quietly(r_sock)
                close_quietly(w_sock)

    def test_expired_deadline_never_sets_zero_timeout_and_fails_immediately(self):
        """Regression #12: expired deadline must fail rather than calling settimeout(0)."""
        import prefill_proxy

        a, b = socket.socketpair()
        try:
            b.sendall(b"already-readable\r\n")
            a.settimeout(5.0)
            timeouts_seen = []
            orig_settimeout = a.settimeout

            class SpySock:
                def __init__(self, inner):
                    self._inner = inner

                def settimeout(self, val):
                    timeouts_seen.append(val)
                    return self._inner.settimeout(val)

                def recv(self, n):
                    return self._inner.recv(n)

                def gettimeout(self):
                    return self._inner.gettimeout()

            spy = SpySock(a)
            reader = prefill_proxy._Reader(spy, "upstream", deadline=time.monotonic() - 0.1)
            with self.assertRaises(prefill_proxy._UpstreamError):
                reader.read_some(16)
            self.assertNotIn(0, timeouts_seen)
            self.assertNotIn(0.0, timeouts_seen)
            self.assertEqual(a.gettimeout(), 5.0)
        finally:
            close_quietly(a)
            close_quietly(b)

    def test_http_trickle_client_and_upstream_fail_within_deadline(self):
        """Regression #12: _handle_http must enforce overall deadlines against trickle hangs."""
        import selectors
        import prefill_proxy

        # 1) Trickle client request
        proxy = self.mock_proxy()
        with patch("prefill_proxy._CLIENT_TIMEOUT", 0.25, create=True):
            r = self.use_relay(port=proxy.port, user=self.USER, password=self.PASSWORD)
            t0 = time.monotonic()
            with socket.create_connection(("127.0.0.1", r.port), timeout=5) as s, \
                 selectors.DefaultSelector() as sel:
                s.settimeout(2)
                sel.register(s, selectors.EVENT_READ)
                for ch in (b"G", b"E", b"T", b" ", b"h", b"t", b"t", b"p", b":"):
                    if sel.select(0):
                        break
                    try:
                        s.sendall(ch)
                    except OSError:
                        break
                    if sel.select(0.08):
                        break
                try:
                    raw = self.read_raw_until_eof_or_timeout(s, timeout=2)
                except ConnectionResetError:
                    raw = b""
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 1.5)
            self.assertEqual(proxy.records, [])
            if raw:
                self.assertIn(b"400", raw.split(b"\r\n")[0])

        # 2) Trickle upstream response headers
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        srv_port = srv.getsockname()[1]
        self._cleanup.append(lambda: close_quietly(srv))

        def trickle_upstream():
            c, _ = srv.accept()
            try:
                Buffered(c).read_until()
                for b_chunk in [b"HTTP/1.1 200 OK\r\n", b"X-A: ", b"1\r\n", b"X-B: ", b"2\r\n"]:
                    try:
                        c.sendall(b_chunk)
                    except OSError:
                        break
                    time.sleep(0.12)
                time.sleep(0.5)
            finally:
                close_quietly(c)

        t = threading.Thread(target=trickle_upstream, daemon=True)
        t.start()
        with patch("prefill_proxy._HTTP_TIMEOUT", 0.25, create=True):
            r2 = self.use_relay(port=srv_port, user=self.USER, password=self.PASSWORD)
            t0 = time.monotonic()
            status, headers, body, head = self.http_via_relay(r2.port, b"GET", "/trickle")
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 1.5)
            self.assertEqual(status, 502)
            self.assertTrue(r2.failed.is_set())

    def test_tunnel_enotconn_on_half_close_still_drains_buffered_data(self):
        """Regression #1: OSError(ENOTCONN) on dst.shutdown(SHUT_WR) must not abort _tunnel."""
        import errno
        import prefill_proxy

        cli_peer, cli_relay = socket.socketpair()
        up_relay, up_peer = socket.socketpair()
        tunnel_err = []
        shutdown_called = threading.Event()
        try:
            r = prefill_proxy._Relay("http", "127.0.0.1", 80, None, None)
            conn = prefill_proxy._Conn(cli_relay)
            ureader = prefill_proxy._Reader(up_relay, "upstream")
            ureader.buf.extend(b"buffered-to-client:")
            cli_peer.shutdown(socket.SHUT_WR)

            class WrapSock:
                def __init__(self, inner):
                    self._inner = inner

                def __getattr__(self, name):
                    return getattr(self._inner, name)

                def fileno(self):
                    return self._inner.fileno()

                def shutdown(self, how):
                    if how == socket.SHUT_WR:
                        shutdown_called.set()
                        raise OSError(errno.ENOTCONN, "not connected")
                    return self._inner.shutdown(how)

            def run_tunnel():
                try:
                    r._tunnel(conn, WrapSock(up_relay), ureader)
                except BaseException as exc:
                    tunnel_err.append(exc)
                finally:
                    close_quietly(cli_relay)

            t = threading.Thread(target=run_tunnel, daemon=True)
            t.start()
            self.assertTrue(shutdown_called.wait(2))
            up_peer.sendall(b"more-after-enotconn")
            up_peer.close()
            got = self.read_raw_until_eof_or_timeout(cli_peer, timeout=2)
            t.join(2)
            self.assertFalse(t.is_alive())
            self.assertEqual(tunnel_err, [])
            self.assertEqual(got, b"buffered-to-client:more-after-enotconn")
        finally:
            close_quietly(cli_peer)
            close_quietly(cli_relay)
            close_quietly(up_relay)
            close_quietly(up_peer)
            r.close()

    # -- Phase B transparency & fail-closed regressions ------------------
    def test_http_transparency_preserves_security_headers_redirects_chunked_and_origin_403(self):
        """Plain HTTP relay preserves COEP/CORP/COOP/CSP/XFO, 302, chunked, and origin 403."""
        raw_srv = socket.socket()
        raw_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        raw_srv.bind(("127.0.0.1", 0))
        raw_srv.listen(8)
        srv_port = raw_srv.getsockname()[1]
        self._cleanup.append(lambda: close_quietly(raw_srv))
        stop_srv = threading.Event()
        self._cleanup.append(stop_srv.set)

        body_403 = b"<html><title>Tipsport.sk | Chyba</title></html>"
        responses = {
            "/sec-chunked": (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/html; charset=utf-8\r\n"
                b"Transfer-Encoding: chunked\r\n"
                b"Cross-Origin-Embedder-Policy: require-corp\r\n"
                b"Cross-Origin-Resource-Policy: same-origin\r\n"
                b"Cross-Origin-Opener-Policy: same-origin\r\n"
                b"Content-Security-Policy: default-src 'self'; frame-ancestors 'self'\r\n"
                b"X-Frame-Options: SAMEORIGIN\r\n"
                b"Server: cloudflare\r\n"
                b"CF-Ray: a6aa2714afc0c273-VIE\r\n"
                b"Connection: keep-alive, X-Hop-Secret\r\n"
                b"X-Hop-Secret: must-be-stripped\r\n"
                b'Proxy-Authenticate: Basic realm="spoof"\r\n'
                b"\r\n"
                b"12\r\n<html><title>Fortu\r\n"
                b"11\r\nna</title></html>\r\n"
                b"0\r\n\r\n"
            ),
            "/redir": (
                b"HTTP/1.1 302 Found\r\n"
                b"Location: https://www.ifortuna.sk/stavkovanie\r\n"
                b"Content-Length: 0\r\n"
                b"\r\n"
            ),
            "/origin-403": (
                b"HTTP/1.1 403 Forbidden\r\n"
                b"Server: cloudflare\r\n"
                b"CF-Ray: a6aa29761d4734c2-VIE\r\n"
                b"Content-Type: text/html; charset=UTF-8\r\n"
                b"Cross-Origin-Resource-Policy: same-site\r\n"
                b"Content-Length: " + str(len(body_403)).encode() + b"\r\n"
                b"\r\n" + body_403
            ),
        }

        def serve_origin():
            raw_srv.settimeout(0.2)
            while not stop_srv.is_set():
                try:
                    c, _ = raw_srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    return
                try:
                    head, _ = Buffered(c).read_until()
                    start, _ = parse_head(head)
                    path = start.split(" ")[1] if len(start.split(" ")) > 1 else ""
                    c.sendall(responses[path])
                except (OSError, KeyError):
                    pass
                finally:
                    close_quietly(c)

        threading.Thread(target=serve_origin, daemon=True).start()

        proxy = self.mock_proxy()
        r = self.use_relay(port=proxy.port, user=self.USER, password=self.PASSWORD)

        def fetch_raw(path):
            req = (
                f"GET http://127.0.0.1:{srv_port}{path} HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{srv_port}\r\n"
                f"Proxy-Authorization: {self.CLIENT_BAD}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii")
            with socket.create_connection(("127.0.0.1", r.port), timeout=5) as s:
                s.sendall(req)
                raw = self.read_raw_until_eof_or_timeout(s, timeout=3)
            self.assert_no_secrets(raw)
            head_raw, _, body_raw = raw.partition(b"\r\n\r\n")
            lines = head_raw.decode("latin-1").split("\r\n")
            return lines[0], lines[1:], body_raw

        # 1) Chunked 200 with COEP/CORP/COOP/CSP/XFO preserved & hop-by-hop stripped
        status_line, hdr_lines, chunked_body = fetch_raw("/sec-chunked")
        self.assertEqual(status_line, "HTTP/1.1 200 OK")
        for expected_hdr in (
            "Content-Type: text/html; charset=utf-8",
            "Cross-Origin-Embedder-Policy: require-corp",
            "Cross-Origin-Resource-Policy: same-origin",
            "Cross-Origin-Opener-Policy: same-origin",
            "Content-Security-Policy: default-src 'self'; frame-ancestors 'self'",
            "X-Frame-Options: SAMEORIGIN",
            "Server: cloudflare",
            "CF-Ray: a6aa2714afc0c273-VIE",
            "Transfer-Encoding: chunked",
            "Connection: close",
        ):
            self.assertIn(expected_hdr, hdr_lines)
        lower_names = {h.split(":", 1)[0].strip().lower() for h in hdr_lines}
        self.assertNotIn("x-hop-secret", lower_names)
        self.assertNotIn("proxy-authenticate", lower_names)
        self.assertNotIn("keep-alive", lower_names)
        self.assertTrue(chunked_body.endswith(b"0\r\n\r\n"))
        # Dechunk and verify payload integrity
        pos = 0
        decoded = bytearray()
        while True:
            crlf = chunked_body.index(b"\r\n", pos)
            sz = int(chunked_body[pos:crlf], 16)
            pos = crlf + 2
            if sz == 0:
                break
            decoded.extend(chunked_body[pos:pos + sz])
            pos += sz + 2
        self.assertEqual(bytes(decoded), b"<html><title>Fortuna</title></html>")
        self.assertFalse(r.failed.is_set())

        # 2) 302 redirect Location preserved verbatim
        status_line, hdr_lines, redir_body = fetch_raw("/redir")
        self.assertEqual(status_line, "HTTP/1.1 302 Found")
        self.assertIn("Location: https://www.ifortuna.sk/stavkovanie", hdr_lines)
        self.assertIn("Content-Length: 0", hdr_lines)
        self.assertEqual(redir_body, b"")
        self.assertFalse(r.failed.is_set())

        # 3) Origin 403 Forbidden passed through verbatim without setting relay.failed
        status_line, hdr_lines, got_403 = fetch_raw("/origin-403")
        self.assertEqual(status_line, "HTTP/1.1 403 Forbidden")
        self.assertIn("Server: cloudflare", hdr_lines)
        self.assertIn("CF-Ray: a6aa29761d4734c2-VIE", hdr_lines)
        self.assertIn("Cross-Origin-Resource-Policy: same-site", hdr_lines)
        self.assertEqual(got_403, body_403)
        self.assertFalse(r.failed.is_set())

    def test_connect_tunnel_preserves_coep_corp_csp_403_and_proxy_connect_403_fails_closed(self):
        """CONNECT splices origin 403/COEP/CORP/CSP verbatim; proxy CONNECT 403 fails closed."""
        origin_body = b"<html><title>Tipsport.sk | Chyba</title></html>"
        origin_resp = (
            b"HTTP/1.1 403 Forbidden\r\n"
            b"Server: cloudflare\r\n"
            b"CF-Ray: a6aa29761d4734c2-VIE\r\n"
            b"Cross-Origin-Embedder-Policy: require-corp\r\n"
            b"Cross-Origin-Resource-Policy: same-origin\r\n"
            b"Content-Security-Policy: frame-ancestors 'none'\r\n"
            b"X-Frame-Options: DENY\r\n"
            b"Content-Type: text/html; charset=UTF-8\r\n"
            b"Content-Length: " + str(len(origin_body)).encode() + b"\r\n"
            b"Connection: close\r\n"
            b"\r\n" + origin_body
        )

        # 1) Raw CONNECT tunnel byte-for-byte transparency
        origin_srv = socket.socket()
        origin_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        origin_srv.bind(("127.0.0.1", 0))
        origin_srv.listen(4)
        origin_port = origin_srv.getsockname()[1]
        self._cleanup.append(lambda: close_quietly(origin_srv))

        def serve_once(sock, tls_ctx=None):
            try:
                c, _ = sock.accept()
                if tls_ctx is not None:
                    c = tls_ctx.wrap_socket(c, server_side=True)
                try:
                    Buffered(c).read_until()
                    c.sendall(origin_resp)
                finally:
                    close_quietly(c)
            except (OSError, ssl.SSLError):
                pass

        t_plain = threading.Thread(target=serve_once, args=(origin_srv,), daemon=True)
        t_plain.start()

        proxy = self.mock_proxy()
        r = self.use_relay(port=proxy.port, user=self.USER, password=self.PASSWORD)
        tun, _reader, rest = self.connect_via_relay(r.port, echo_port=origin_port)
        try:
            tun.sendall(b"GET / HTTP/1.1\r\nHost: www.tipsport.sk\r\nConnection: close\r\n\r\n")
            got = rest + self.read_raw_until_eof_or_timeout(tun, timeout=3)
        finally:
            close_quietly(tun)
        t_plain.join(3)
        self.assertEqual(got, origin_resp)
        self.assertFalse(r.failed.is_set())
        self.assertEqual(
            proxy.records[-1][1].get("proxy-authorization"),
            basic(self.USER, self.PASSWORD),
        )

        # 2) End-to-end TLS inside CONNECT (when openssl is available)
        if hasattr(ssl, "PROTOCOL_TLS_SERVER") and shutil.which("openssl"):
            with tempfile.TemporaryDirectory() as td:
                cert, srv_ctx = self._tls_material(td)
                tls_srv = socket.socket()
                tls_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                tls_srv.bind(("127.0.0.1", 0))
                tls_srv.listen(4)
                tls_port = tls_srv.getsockname()[1]
                self._cleanup.append(lambda: close_quietly(tls_srv))
                t_tls = threading.Thread(
                    target=serve_once, args=(tls_srv, srv_ctx), daemon=True
                )
                t_tls.start()

                tun2, _r2, rest2 = self.connect_via_relay(r.port, echo_port=tls_port)
                self.assertEqual(rest2, b"")
                cli_ctx = ssl.create_default_context(cafile=str(cert))
                tls_tun = cli_ctx.wrap_socket(tun2, server_hostname="127.0.0.1")
                try:
                    tls_tun.sendall(
                        b"GET / HTTP/1.1\r\nHost: www.ifortuna.sk\r\nConnection: close\r\n\r\n"
                    )
                    got_tls = self.read_raw_until_eof_or_timeout(tls_tun, timeout=3)
                finally:
                    close_quietly(tls_tun)
                t_tls.join(3)
                self.assertEqual(got_tls, origin_resp)
                self.assertFalse(r.failed.is_set())

        # 3) Upstream proxy returning 403 on CONNECT itself MUST fail closed (502 + failed + 0 direct)
        canary_hits = []
        canary = socket.socket()
        canary.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        canary.bind(("127.0.0.1", 0))
        canary.listen(4)
        canary_port = canary.getsockname()[1]
        self._cleanup.append(lambda: close_quietly(canary))

        def watch_canary():
            canary.settimeout(0.5)
            try:
                c, _ = canary.accept()
                canary_hits.append(True)
                close_quietly(c)
            except OSError:
                pass

        t_canary = threading.Thread(target=watch_canary, daemon=True)
        t_canary.start()

        deny_proxy = socket.socket()
        deny_proxy.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        deny_proxy.bind(("127.0.0.1", 0))
        deny_proxy.listen(4)
        deny_port = deny_proxy.getsockname()[1]
        self._cleanup.append(lambda: close_quietly(deny_proxy))
        secret_marker = b"UPSTREAM-PROXY-403-INTERNAL-DETAIL"

        def serve_deny():
            try:
                c, _ = deny_proxy.accept()
                try:
                    Buffered(c).read_until()
                    c.sendall(
                        b"HTTP/1.1 403 Forbidden\r\n"
                        b"Content-Type: text/plain\r\n"
                        b"Content-Length: " + str(len(secret_marker)).encode() + b"\r\n\r\n"
                        + secret_marker
                    )
                finally:
                    close_quietly(c)
            except OSError:
                pass

        t_deny = threading.Thread(target=serve_deny, daemon=True)
        t_deny.start()

        r_deny = self.use_relay(port=deny_port, user=self.USER, password=self.PASSWORD)
        with socket.create_connection(("127.0.0.1", r_deny.port), timeout=5) as s:
            s.sendall(
                f"CONNECT 127.0.0.1:{canary_port} HTTP/1.1\r\nHost: 127.0.0.1:{canary_port}\r\n\r\n"
                .encode("ascii")
            )
            status, _headers, body, head = self.read_response(s, timeout=3)
        t_deny.join(3)
        t_canary.join(1)
        self.assertEqual(status, 502)
        self.assertEqual(body, b"Bad Gateway\n")
        self.assert_no_secrets(head + body, secret_marker)
        self.assertTrue(r_deny.failed.wait(3))
        self.assertEqual(canary_hits, [])


if __name__ == "__main__":
    unittest.main()
