"""Loopback-only upstream-authenticating relay for Chrome.

Contract: relay(scheme, host, port, username, password) yields an object
with .port (loopback port Chrome should use, unauthenticated) and .failed
(threading.Event set on any upstream/network/auth failure).

Trust boundary: only local processes can reach 127.0.0.1. The relay adds
Basic Proxy-Authorization on HTTP(S) upstreams or negotiates SOCKS5 with
proxy-side DNS and the configured authentication method. It strips any
client-supplied proxy credentials and hop-by-hop headers, and never forwards
an upstream 407 (or any upstream error detail) to Chrome: failures become a
sanitized 502 with no fallback to a direct connection, so Chrome can never
show an auth prompt for the upstream proxy. One request per client and per
upstream connection (Connection: close), so pipelined bytes are discarded
rather than forwarded unauthenticated on a reused hop. Bodies are streamed
in bounded blocks; heads are size/line/count bounded. Nothing is logged.
"""

import base64
import errno
import ipaddress
import re
import selectors
import socket
import ssl
import threading
import time
from contextlib import contextmanager
from urllib.parse import urlsplit

__all__ = ["relay", "resolve_proxy_addresses"]

_MAX_HEAD_BYTES = 65536
_MAX_LINE = 8192
_MAX_HEADERS = 100
_BLOCK = 65536
_MAX_INTERIM = 5
_CONNECT_TIMEOUT = 7
_CLIENT_TIMEOUT = 30
_HTTP_TIMEOUT = 60
_HALF_CLOSE_TIMEOUT = 10
_TUNNEL_STALL_TIMEOUT = 30
_TUNNEL_IDLE_TIMEOUT = 300
_TOKEN_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_DIGITS_RE = re.compile(r"^[0-9]+$")
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_HOST_RE = re.compile(r"^[A-Za-z0-9._:%\-]+$")
_HOP = frozenset({
    "connection", "keep-alive", "proxy-connection", "proxy-authenticate",
    "proxy-authorization", "te", "trailer", "transfer-encoding",
    "content-length", "expect", "upgrade",
})
_BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})


class _ClientError(Exception):
    pass


class _UpstreamError(Exception):
    pass


def resolve_proxy_addresses(host, port, *, allow_loopback=False):
    """Validate the entire answer before dialing any numeric sockaddr in it."""
    answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not answers:
        raise socket.gaierror("empty proxy DNS answer")
    # The low-level relay also serves explicit local fixtures. Never grant a
    # remote proxy name a loopback exception based on its resolved address.
    local = allow_loopback and host.lower().rstrip(".") in ("127.0.0.1", "::1", "localhost")
    for *_, addr in answers:
        ip = ipaddress.ip_address(addr[0])
        if local:
            if not ip.is_loopback:
                raise ValueError("non-loopback fixture address")
        elif (not ip.is_global or ip.is_multicast or ip.is_reserved
              or getattr(ip, "ipv4_mapped", None) or getattr(ip, "is_site_local", False)):
            raise ValueError("non-public proxy address")
    return answers


def _remaining_timeout(deadline, default=None):
    if deadline is None:
        return default
    rem = deadline - time.monotonic()
    if rem <= 0:
        raise TimeoutError("deadline exceeded")
    return rem


def _send(sock, data, role, deadline=None):
    try:
        if deadline is None:
            sock.sendall(data)
            return
        view = memoryview(data)
        sent = 0
        total = len(view)
        while sent < total:
            sock.settimeout(_remaining_timeout(deadline))
            n = sock.send(view[sent:])
            if not n:
                raise OSError("short send")
            sent += n
    except Exception:
        raise (_UpstreamError if role == "upstream" else _ClientError)("send failed") from None


def _raw_shutdown(sock, how):
    try:
        if isinstance(sock, ssl.SSLSocket):
            socket.socket.shutdown(sock, how)
        else:
            sock.shutdown(how)
    except Exception:
        pass


def _force_close(*socks):
    for sock in socks:
        _raw_shutdown(sock, socket.SHUT_RDWR)
        try:
            sock.close()
        except Exception:
            pass


class _Reader:
    """Buffered socket reader; leftover bytes stay for body/tunnel stage."""

    __slots__ = ("sock", "role", "buf", "deadline")

    def __init__(self, sock, role, deadline=None):
        self.deadline = deadline
        self.sock = sock
        self.role = role
        self.buf = bytearray()

    def fail(self, msg="protocol error"):
        raise (_UpstreamError if self.role == "upstream" else _ClientError)(msg)

    def _recv(self, n):
        try:
            if self.deadline is not None:
                self.sock.settimeout(_remaining_timeout(self.deadline))
            return self.sock.recv(n)
        except (_ClientError, _UpstreamError):
            raise
        except Exception:
            raise (_UpstreamError if self.role == "upstream" else _ClientError)("recv failed") from None

    def read_some(self, n):
        """Up to n bytes; b'' only on clean EOF."""
        if self.buf:
            out = bytes(self.buf[:n])
            del self.buf[:n]
            return out
        return self._recv(n)

    def read_line(self, limit):
        while True:
            idx = self.buf.find(b"\n")
            if idx >= 0:
                if idx + 1 > limit:
                    self.fail("line too long")
                raw = bytes(self.buf[:idx + 1])
                del self.buf[:idx + 1]
                if raw.endswith(b"\r\n"):
                    raw = raw[:-2]
                else:
                    raw = raw[:-1]
                return raw.decode("latin-1")
            if len(self.buf) > limit:
                self.fail("line too long")
            chunk = self._recv(16384)
            if not chunk:
                self.fail("unexpected EOF")
            self.buf.extend(chunk)


def _read_head(reader):
    """Return (first_line, [(lower_name, orig_name, value)]), bounded."""
    total = 0
    first = None
    headers = []
    while True:
        line = reader.read_line(_MAX_LINE)
        total += len(line) + 2
        if total > _MAX_HEAD_BYTES:
            reader.fail("head too large")
        if line == "":
            break
        if first is None:
            first = line
            continue
        if line[0] in " \t" or ":" not in line:
            reader.fail("bad header line")
        name, _, value = line.partition(":")
        if not _TOKEN_RE.match(name):
            reader.fail("bad header name")
        value = value.strip(" \t")
        if any((ord(c) < 32 and c != "\t") or ord(c) == 127 for c in value):
            reader.fail("bad header value")
        headers.append((name.lower(), name, value))
        if len(headers) > _MAX_HEADERS:
            reader.fail("too many headers")
    if first is None:
        reader.fail("empty head")
    return first, headers


def _values(headers, name):
    return [v for n, _, v in headers if n == name]


def _forward_pairs(headers):
    """End-to-end headers only: no hop, framing, proxy-*, or nominated ones."""
    nominated = set()
    for v in _values(headers, "connection"):
        nominated.update(t.strip().lower() for t in v.split(",") if t.strip())
    return [
        (orig, val) for lower, orig, val in headers
        if lower not in _HOP and lower not in nominated
        and not lower.startswith("proxy-")
    ]


def _parse_framing(headers, reader):
    """Return ('chunked'|'length'|'none', length_or_None)."""
    te = _values(headers, "transfer-encoding")
    cl = _values(headers, "content-length")
    if te and cl:
        reader.fail("both TE and CL")
    if te:
        tokens = [t.strip().lower() for v in te for t in v.split(",") if t.strip()]
        if tokens != ["chunked"]:
            reader.fail("unsupported TE")
        return "chunked", None
    if cl:
        nums = []
        for v in cl:
            for t in v.split(","):
                t = t.strip()
                if not _DIGITS_RE.match(t):
                    reader.fail("bad CL")
                t_norm = t.lstrip("0") or "0"
                if len(t_norm) > 19:
                    reader.fail("bad CL")
                nums.append(int(t_norm))
        if len(set(nums)) != 1 or nums[0] > 2**63 - 1:
            reader.fail("conflicting CL")
        return "length", nums[0]
    return "none", 0


def _chunked_pieces(reader):
    """Yield dechunked pieces; consumes trailers before returning."""
    while True:
        line = reader.read_line(1024)
        size_s = line.split(";", 1)[0].strip(" \t")
        if not _HEX_RE.match(size_s):
            reader.fail("bad chunk size")
        size = int(size_s, 16)
        if size == 0:
            total = 0
            while True:
                trailer = reader.read_line(_MAX_LINE)
                total += len(trailer) + 2
                if total > _MAX_HEAD_BYTES:
                    reader.fail("trailers too large")
                if trailer == "":
                    return
        remaining = size
        while remaining:
            piece = reader.read_some(min(_BLOCK, remaining))
            if not piece:
                reader.fail("EOF in chunk")
            remaining -= len(piece)
            yield piece
        if reader.read_line(16) != "":
            reader.fail("bad chunk terminator")


def _stream_exact(reader, n, write):
    remaining = n
    while remaining:
        piece = reader.read_some(min(_BLOCK, remaining))
        if not piece:
            reader.fail("EOF in body")
        write(piece)
        remaining -= len(piece)


def _socks5_connect(sock, host, port, auth, deadline):
    """RFC 1928/1929 CONNECT on the registered socket, under one deadline."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # Chrome supplies ASCII (including punycode). Only the proxy resolves it.
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,255}", host):
            raise _ClientError("bad SOCKS destination") from None
        address = b"\x03" + bytes([len(host)]) + host.encode("ascii")
    else:
        address = (b"\x01" if ip.version == 4 else b"\x04") + ip.packed

    reader = _Reader(sock, "upstream", deadline)

    def read(n):
        data = bytearray()
        _stream_exact(reader, n, data.extend)
        return bytes(data)

    # Offer exactly one method: an authenticated route must never downgrade.
    method = b"\x02" if auth else b"\x00"
    _send(sock, b"\x05\x01" + method, "upstream", deadline)
    if read(2) != b"\x05" + method:
        raise _UpstreamError("SOCKS method rejected")
    if auth:
        _send(sock, auth, "upstream", deadline)
        if read(2) != b"\x01\x00":
            raise _UpstreamError("SOCKS authentication rejected")
    _send(sock, b"\x05\x01\x00" + address + port.to_bytes(2, "big"), "upstream", deadline)
    reply = read(4)
    if reply[:3] != b"\x05\x00\x00":
        raise _UpstreamError("SOCKS CONNECT rejected")
    size = read(1)[0] if reply[3] == 3 else {1: 4, 4: 16}.get(reply[3])
    if not size:
        raise _UpstreamError("bad SOCKS address")
    read(size + 2)  # BND.ADDR and BND.PORT only; preserve all tunnel bytes.


def _write_chunked(sock, data, role, deadline=None):
    _send(sock, b"%x\r\n" % len(data), role, deadline=deadline)
    _send(sock, data, role, deadline=deadline)
    _send(sock, b"\r\n", role, deadline=deadline)


def _send_head(sock, first, pairs, role, deadline=None):
    lines = [first] + ["%s: %s" % (n, v) for n, v in pairs]
    _send(sock, ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"), role, deadline=deadline)


def _parse_status(first, reader):
    parts = first.split(" ", 2)
    if len(parts) < 2 or parts[0] not in ("HTTP/1.0", "HTTP/1.1") \
            or not re.match(r"^[1-5][0-9]{2}$", parts[1]):
        reader.fail("bad status line")
    reason = parts[2] if len(parts) == 3 else ""
    if any((ord(c) < 32 and c != "\t") or ord(c) == 127 for c in reason):
        reader.fail("bad reason")
    return parts[0], int(parts[1]), reason


def _status_line(version, code, reason):
    return "%s %03d%s" % (version, code, (" " + reason) if reason else "")


class _Conn:
    __slots__ = ("client", "reader", "final_sent", "tunnel_started", "upstream_started")

    def __init__(self, client):
        self.client = client
        self.reader = _Reader(client, "client")
        self.final_sent = False
        self.tunnel_started = False
        self.upstream_started = False


class _Relay:
    def __init__(self, scheme, host, port, username, password):
        if scheme not in ("http", "https", "socks5"):
            raise ValueError("scheme must be 'http', 'https' or 'socks5'")
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("port must be an int in 1..65535")
        if not isinstance(host, str) or not host:
            raise ValueError("host must be a non-empty string")
        if host.startswith("["):
            if not host.endswith("]"):
                raise ValueError("bad host")
            host = host[1:-1]
            try:
                ipaddress.ip_address(host)
            except ValueError:
                raise ValueError("bad host") from None
        elif not _HOST_RE.match(host):
            raise ValueError("bad host")
        if (username is None) != (password is None):
            raise ValueError("username and password must both be set or both be None")
        self._auth = None
        self._auth_b64 = None
        self._socks_auth = None
        if username is not None:
            if not isinstance(username, str) or not isinstance(password, str) \
                    or ":" in username \
                    or any(ord(c) < 32 or ord(c) == 127 for c in username) \
                    or any(ord(c) < 32 or ord(c) == 127 for c in password):
                raise ValueError("bad credentials")
            try:
                user, pwd = username.encode("utf-8"), password.encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError("bad credentials") from None
            if scheme == "socks5":
                if not 1 <= len(user) <= 255 or not 1 <= len(pwd) <= 255:
                    raise ValueError("bad SOCKS credentials")
                self._socks_auth = b"\x01" + bytes([len(user)]) + user + bytes([len(pwd)]) + pwd
            else:
                self._auth_b64 = base64.b64encode(user + b":" + pwd).decode("ascii")
                self._auth = "Basic " + self._auth_b64
        self._scheme = scheme
        self._host = host
        self._up_port = port
        self.failed = threading.Event()
        self.port = None
        self._listener = None
        self._accept_thread = None
        self._stop = threading.Event()
        self._closed = False
        self._close_lock = threading.Lock()
        self._lock = threading.Lock()
        self._sockets = set()
        self._threads = set()
        self._wake_r = None
        self._wake_w = None
        self._tls = None
        if scheme == "https":
            try:
                self._tls = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
            except Exception:
                raise OSError("failed to create TLS context") from None
        self._wake_r, self._wake_w = socket.socketpair()

    # -- lifecycle ---------------------------------------------------------
    def start(self):
        listener = None
        try:
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", 0))
            listener.listen(128)
            listener.settimeout(0.2)
            self._listener = listener
            self.port = listener.getsockname()[1]
            self._accept_thread = threading.Thread(
                target=self._serve, daemon=True, name="prefill-relay-accept")
            self._accept_thread.start()
        except Exception:
            self._listener = None
            if listener is not None:
                _force_close(listener)
            self.close()
            raise OSError("failed to start loopback relay") from None
        return self

    def close(self):
        with self._close_lock:
            with self._lock:
                if self._closed:
                    return
                self._closed = True
        self._stop.set()
        if self._listener is not None:
            try:
                self._listener.close()
            except Exception:
                pass
        if self._wake_w is not None:
            try:
                self._wake_w.send(b"\0")
            except Exception:
                pass
        current = threading.current_thread()
        if self._accept_thread is not None and self._accept_thread is not current:
            self._accept_thread.join(timeout=2)
        with self._lock:
            socks = list(self._sockets)
            threads = list(self._threads)
        # Interrupt blocked I/O via raw FD shutdown() only (bypassing
        # SSLSocket.shutdown so _sslobj is never mutated cross-thread);
        # owners perform their own close() in finally.
        for s in socks:
            _raw_shutdown(s, socket.SHUT_RDWR)
        join_deadline = time.monotonic() + 3.0
        for t in threads:
            if t is not current:
                rem = join_deadline - time.monotonic()
                if rem > 0:
                    t.join(timeout=rem)
        with self._lock:
            leftover = list(self._sockets)
        if leftover:
            _force_close(*leftover)
        for s in (self._wake_r, self._wake_w):
            if s is not None:
                _force_close(s)

    def _register(self, sock):
        with self._lock:
            if self._closed:
                raise _UpstreamError("relay closed")
            self._sockets.add(sock)

    def _unregister(self, sock):
        with self._lock:
            self._sockets.discard(sock)

    _TRANSIENT_ACCEPT = frozenset({
        errno.ECONNABORTED, errno.ECONNRESET, errno.EINTR,
        errno.EAGAIN, errno.EWOULDBLOCK,
    })
    _PRESSURE_ACCEPT = frozenset({
        errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM,
    })

    # -- accept / dispatch -------------------------------------------------
    def _serve(self):
        while not self._stop.is_set():
            try:
                client, addr = self._listener.accept()
            except socket.timeout:
                continue
            except OSError as exc:
                if self._stop.is_set():
                    break
                if exc.errno in self._TRANSIENT_ACCEPT:
                    continue
                if exc.errno in self._PRESSURE_ACCEPT:
                    self._stop.wait(0.05)
                    continue
                break
            if addr[0] != "127.0.0.1":
                client.close()
                continue
            t = threading.Thread(target=self._handle_entry, args=(client,),
                                 daemon=True, name="prefill-relay-conn")
            with self._lock:
                if self._closed:
                    spawn = False
                else:
                    spawn = True
                    self._sockets.add(client)
                    self._threads.add(t)
            if not spawn:
                client.close()
                continue
            try:
                t.start()
            except Exception:
                with self._lock:
                    self._sockets.discard(client)
                    self._threads.discard(t)
                _force_close(client)

    def _handle_entry(self, client):
        try:
            self._handle(client)
        finally:
            with self._lock:
                self._sockets.discard(client)
                self._threads.discard(threading.current_thread())

    def _handle(self, client):
        conn = _Conn(client)
        try:
            try:
                client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                client.settimeout(_CLIENT_TIMEOUT)
                conn.reader.deadline = time.monotonic() + _CLIENT_TIMEOUT
            except OSError:
                return
            first, headers = _read_head(conn.reader)
            parts = first.split(" ")
            if len(parts) != 3 or "" in parts \
                    or not _TOKEN_RE.match(parts[0]) \
                    or parts[2] not in ("HTTP/1.0", "HTTP/1.1"):
                raise _ClientError("bad request line")
            method, target = parts[0], parts[1]
            if any(ord(c) < 32 or ord(c) == 127 for c in target):
                raise _ClientError("bad target")
            try:
                target.encode("ascii")
            except UnicodeEncodeError:
                raise _ClientError("bad target") from None
            if method == "CONNECT":
                self._handle_connect(conn, target, headers)
            else:
                self._handle_http(conn, method, target, headers)
        except _UpstreamError:
            self.failed.set()
            if not conn.final_sent and not conn.tunnel_started and not self._stop.is_set():
                self._send_simple(client, 502, "Bad Gateway")
        except _ClientError:
            if not conn.final_sent and not conn.tunnel_started and not self._stop.is_set():
                self._send_simple(client, 400, "Bad Request")
        except Exception:
            if conn.upstream_started and not conn.tunnel_started:
                self.failed.set()
        finally:
            self._unregister(client)
            _force_close(client)

    def _send_simple(self, client, code, phrase):
        body = (phrase + "\n").encode("ascii")
        head = ("HTTP/1.1 %d %s\r\nContent-Type: text/plain; charset=utf-8\r\n"
                "Content-Length: %d\r\nConnection: close\r\n"
                "Cache-Control: no-store\r\n\r\n" % (code, phrase, len(body)))
        try:
            client.settimeout(5)
            client.sendall(head.encode("ascii") + body)
        except Exception:
            pass

    # -- upstream ----------------------------------------------------------
    def _wait_ready(self, sock, event, deadline):
        """Wait for socket readiness or relay shutdown within deadline."""
        if self._stop.is_set():
            raise _UpstreamError("relay closed")
        rem = _remaining_timeout(deadline)
        try:
            with selectors.DefaultSelector() as sel:
                sel.register(sock, event)
                sel.register(self._wake_r, selectors.EVENT_READ)
                ready = sel.select(rem)
        except (OSError, ValueError):
            raise _UpstreamError("relay closed") from None
        if self._stop.is_set():
            raise _UpstreamError("relay closed")
        if not any(k.fileobj is sock for k, _ in ready):
            raise TimeoutError("deadline exceeded")

    def _connect_tcp(self, connect_deadline):
        if self._stop.is_set():
            raise _UpstreamError("relay closed")
        try:
            infos = resolve_proxy_addresses(self._host, self._up_port, allow_loopback=True)
        except Exception:
            raise _UpstreamError("upstream connect failed") from None
        for af, socktype, proto, _, sa in infos:
            if self._stop.is_set():
                raise _UpstreamError("relay closed")
            raw = None
            try:
                raw = socket.socket(af, socktype, proto)
                self._register(raw)
                raw.setblocking(False)
                err = raw.connect_ex(sa)
                if err in (errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY):
                    self._wait_ready(raw, selectors.EVENT_WRITE, connect_deadline)
                    err = raw.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                if err == 0:
                    raw.getpeername()
                    raw.setblocking(True)
                    return raw
            except _UpstreamError:
                if raw is not None:
                    self._close_upstream(raw)
                raise
            except TimeoutError:
                if raw is not None:
                    self._close_upstream(raw)
                raise _UpstreamError("upstream connect failed") from None
            except Exception:
                pass
            if raw is not None:
                self._close_upstream(raw)
        raise _UpstreamError("upstream connect failed")

    def _tls_handshake(self, sock, connect_deadline):
        sock.setblocking(False)
        while True:
            if self._stop.is_set():
                raise _UpstreamError("relay closed")
            try:
                sock.do_handshake()
                break
            except ssl.SSLWantReadError:
                self._wait_ready(sock, selectors.EVENT_READ, connect_deadline)
            except ssl.SSLWantWriteError:
                self._wait_ready(sock, selectors.EVENT_WRITE, connect_deadline)
        sock.setblocking(True)

    def _open_upstream(self, deadline, host, port):
        """Return the live upstream socket (the SSLSocket itself when TLS)."""
        connect_deadline = time.monotonic() + _CONNECT_TIMEOUT
        if deadline is not None:
            connect_deadline = min(connect_deadline, deadline)
        raw = self._connect_tcp(connect_deadline)
        sock = None
        try:
            raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if self._tls is not None:
                # do_handshake_on_connect=False: swap raw->sock in the
                # registry BEFORE any handshake wait, so close() can
                # interrupt via wake pipe or raw FD shutdown safely.
                sock = self._tls.wrap_socket(
                    raw, server_hostname=self._host, do_handshake_on_connect=False)
                with self._lock:
                    self._sockets.discard(raw)
                    if self._closed:
                        _force_close(sock)
                        raise _UpstreamError("relay closed")
                    self._sockets.add(sock)
                self._tls_handshake(sock, connect_deadline)
                sock.settimeout(_remaining_timeout(deadline, _HTTP_TIMEOUT))
                return sock
            if self._scheme == "socks5":
                _socks5_connect(raw, host, port, self._socks_auth, connect_deadline)
            raw.settimeout(_remaining_timeout(deadline, _HTTP_TIMEOUT))
            return raw
        except (_ClientError, _UpstreamError):
            if sock is not None:
                self._close_upstream(sock)
            elif raw is not None:
                self._close_upstream(raw)
            raise
        except Exception:
            self._close_upstream(sock if sock is not None else raw)
            raise _UpstreamError("upstream handshake failed") from None

    def _close_upstream(self, sock):
        # Owner-thread teardown only (called from handler finally).
        self._unregister(sock)
        _force_close(sock)
        try:
            sock.close()
        except Exception:
            pass

    def _auth_pair(self):
        return [("Proxy-Authorization", self._auth)] if self._auth else []

    def _contains_auth(self, reason, pairs):
        if not self._auth:
            return False
        needles = (self._auth, self._auth_b64) if (
            self._auth_b64 and len(self._auth_b64) >= 8) else (self._auth,)
        for text in (reason, *(v for _, v in pairs)):
            for needle in needles:
                if needle in text:
                    return True
        return False

    # -- plain HTTP --------------------------------------------------------
    def _handle_http(self, conn, method, target, headers):
        try:
            url = urlsplit(target)
            host_hdr = url.hostname
            url_port = url.port
            userinfo = url.username is not None or url.password is not None
        except ValueError:
            raise _ClientError("bad absolute URL") from None
        if url.scheme != "http" or not url.netloc or host_hdr is None \
                or userinfo or url.fragment or url_port == 0:
            raise _ClientError("only absolute http URLs are accepted")
        path = (url.path or "/") + (("?" + url.query) if url.query else "")
        # SOCKS connects to the origin itself, which expects origin-form.
        rebuilt = path if self._scheme == "socks5" else "http://" + url.netloc + path
        hosts = _values(headers, "host")
        if len(hosts) > 1:
            raise _ClientError("duplicate Host")
        # We answer 100-continue ourselves and keep Expect off the upstream hop.
        expects = [v.strip().lower() for v in _values(headers, "expect")]
        if expects:
            if expects != ["100-continue"]:
                raise _ClientError("unsupported Expect")
            _send(conn.client, b"HTTP/1.1 100 Continue\r\n\r\n", "client",
                  deadline=conn.reader.deadline)
        mode, length = _parse_framing(headers, conn.reader)

        up_deadline = time.monotonic() + _HTTP_TIMEOUT
        sock = self._open_upstream(up_deadline, host_hdr, url_port or 80)
        conn.upstream_started = True
        ureader = _Reader(sock, "upstream", up_deadline)
        try:
            pairs = [("Host", url.netloc if self._scheme == "socks5" or not hosts else hosts[0])]
            pairs += [(n, v) for n, v in _forward_pairs(headers) if n.lower() != "host"]
            if mode == "length":
                pairs.append(("Content-Length", str(length)))
            elif mode == "chunked":
                pairs.append(("Transfer-Encoding", "chunked"))
            elif method in _BODY_METHODS:
                pairs.append(("Content-Length", "0"))
            pairs += self._auth_pair()
            pairs.append(("Connection", "close"))
            _send_head(sock, "%s %s HTTP/1.1" % (method, rebuilt), pairs, "upstream",
                       deadline=up_deadline)

            if mode == "length":
                _stream_exact(conn.reader, length,
                              lambda d: _send(sock, d, "upstream", deadline=up_deadline))
            elif mode == "chunked":
                for piece in _chunked_pieces(conn.reader):
                    _write_chunked(sock, piece, "upstream", deadline=up_deadline)
                _send(sock, b"0\r\n\r\n", "upstream", deadline=up_deadline)

            self._relay_response(conn, method, sock, ureader)
        finally:
            self._close_upstream(sock)

    def _relay_response(self, conn, method, sock, ureader):
        interim = 0
        while True:
            first, headers = _read_head(ureader)
            version, code, reason = _parse_status(first, ureader)
            if code in (101, 407, 502, 503, 504):
                raise _UpstreamError("upstream rejected")
            if 100 <= code < 200:
                interim += 1
                if interim > _MAX_INTERIM:
                    raise _UpstreamError("too many interim responses")
                fwd = _forward_pairs(headers)
                if self._contains_auth(reason, fwd):
                    raise _UpstreamError("upstream credential reflection")
                if code == 100:
                    # Expect is stripped and satisfied locally; never forward
                    # unsolicited upstream 100 headers before the final status.
                    continue
                _send_head(conn.client, _status_line(version, code, reason),
                           fwd, "client",
                           deadline=time.monotonic() + _CLIENT_TIMEOUT)
                continue
            break

        no_body = method == "HEAD" or code in (204, 205, 304)
        preserved_cl = None
        if no_body:
            pmode, plength = _parse_framing(headers, ureader)
            if pmode == "length":
                preserved_cl = plength
            mode, length = "none", 0
        else:
            mode, length = _parse_framing(headers, ureader)
            if mode == "none":
                mode = "close"

        pairs = _forward_pairs(headers)
        if self._contains_auth(reason, pairs):
            raise _UpstreamError("upstream credential reflection")
        if mode == "chunked":
            pairs.append(("Transfer-Encoding", "chunked"))
        elif mode == "length":
            pairs.append(("Content-Length", str(length)))
        elif preserved_cl is not None and (method == "HEAD" or code == 304):
            pairs.append(("Content-Length", str(preserved_cl)))
        pairs.append(("Connection", "close"))
        conn.final_sent = True
        client_deadline = time.monotonic() + _CLIENT_TIMEOUT
        _send_head(conn.client, _status_line(version, code, reason), pairs, "client",
                   deadline=client_deadline)

        if mode == "chunked":
            for piece in _chunked_pieces(ureader):
                _write_chunked(conn.client, piece, "client", deadline=client_deadline)
            _send(conn.client, b"0\r\n\r\n", "client", deadline=client_deadline)
        elif mode == "length":
            _stream_exact(ureader, length,
                          lambda d: _send(conn.client, d, "client", deadline=client_deadline))
        elif mode == "close":
            while True:
                piece = ureader.read_some(_BLOCK)
                if not piece:
                    break
                _send(conn.client, piece, "client", deadline=client_deadline)

    # -- CONNECT -----------------------------------------------------------
    def _handle_connect(self, conn, target, headers):
        authority = target
        if target.startswith("["):
            end = target.find("]")
            rest = target[end + 1:] if end >= 0 else ""
            host = target[1:end] if end >= 0 else ""
            try:
                ipaddress.ip_address(host)
            except ValueError:
                raise _ClientError("bad authority") from None
            if not rest.startswith(":") or not _DIGITS_RE.match(rest[1:]):
                raise _ClientError("bad authority")
            port_s = rest[1:]
        else:
            host, sep, port_s = target.rpartition(":")
            if not sep or not host or ":" in host \
                    or not re.match(r"^[A-Za-z0-9._\-]+$", host) \
                    or not _DIGITS_RE.match(port_s):
                raise _ClientError("bad authority")
        port_norm = port_s.lstrip("0") or "0"
        if len(port_norm) > 5 or not 1 <= int(port_norm) <= 65535:
            raise _ClientError("bad authority")
        if _parse_framing(headers, conn.reader) != ("none", 0) \
                or _values(headers, "expect"):
            raise _ClientError("CONNECT must not carry a body")
        # One budget for TCP, proxy TLS and CONNECT (including trickled headers).
        deadline = time.monotonic() + _CONNECT_TIMEOUT
        sock = self._open_upstream(deadline, host, int(port_norm))
        conn.upstream_started = True
        ureader = _Reader(sock, "upstream", deadline)
        try:
            if self._scheme != "socks5":
                self._http_connect(ureader, authority)
            conn.final_sent = True
            conn.tunnel_started = True
            _send(conn.client, b"HTTP/1.1 200 Connection Established\r\n\r\n", "client",
                  deadline=conn.reader.deadline)
            try:
                conn.client.settimeout(None)
                sock.settimeout(None)
            except Exception:
                pass
            self._tunnel(conn, sock, ureader)
        finally:
            self._close_upstream(sock)

    def _http_connect(self, reader, authority):
        pairs = [("Host", authority)] + self._auth_pair() + [("Proxy-Connection", "close")]
        _send_head(reader.sock, "CONNECT %s HTTP/1.1" % authority, pairs, "upstream",
                   deadline=reader.deadline)
        for _ in range(_MAX_INTERIM + 1):
            first, _headers = _read_head(reader)
            _version, code, _reason = _parse_status(first, reader)
            if code == 200:
                return
            if code == 101 or code >= 200:
                raise _UpstreamError("CONNECT rejected")
        raise _UpstreamError("too many interim responses")

    def _tunnel(self, conn, sock, ureader):
        """Single-threaded splice; only this thread touches the SSLSocket."""
        if self._stop.is_set():
            return
        client = conn.client
        for s in (client, sock):
            try:
                s.setblocking(False)
            except Exception:
                _force_close(client, sock)
                return
        out_up = bytearray(conn.reader.buf)
        conn.reader.buf.clear()
        out_cli = bytearray(ureader.buf)
        ureader.buf.clear()
        # One bounded buffer per direction. Each SSL operation may need the
        # opposite readiness; retry only the operation whose event arrived.
        read, write = selectors.EVENT_READ, selectors.EVENT_WRITE
        peers = {client: sock, sock: client}
        outgoing = {client: out_cli, sock: out_up}
        receive_on = {client: read, sock: read}
        send_on = {client: write, sock: write}
        now = time.monotonic()
        last_activity = now
        stall_since = {
            client: now if out_cli else None,
            sock: now if out_up else None,
        }
        try:
            sel = selectors.DefaultSelector()
        except OSError:
            return
        with sel:
            try:
                sel.register(self._wake_r, read)
            except (OSError, ValueError):
                return
            while not self._stop.is_set():
                if not any(receive_on.values()) and not any(outgoing.values()):
                    return
                now = time.monotonic()
                limit = _TUNNEL_IDLE_TIMEOUT
                if not all(receive_on.values()):
                    limit = min(limit, _HALF_CLOSE_TIMEOUT)
                rem = limit - (now - last_activity)
                if rem <= 0:
                    return
                for started in stall_since.values():
                    if started is not None:
                        s_rem = _TUNNEL_STALL_TIMEOUT - (now - started)
                        if s_rem <= 0:
                            return
                        if s_rem < rem:
                            rem = s_rem
                for src, dst in peers.items():
                    mask = 0 if outgoing[dst] else receive_on[src]
                    if outgoing[src]:
                        mask |= send_on[src]
                    if src in sel.get_map():
                        if not mask:
                            sel.unregister(src)
                        else:
                            sel.modify(src, mask)
                    elif mask:
                        sel.register(src, mask)
                pending = (receive_on[sock] == read and not out_cli
                           and isinstance(sock, ssl.SSLSocket) and sock.pending())
                has_paused = any(
                    receive_on[src] and outgoing[dst] and not outgoing[src]
                    for src, dst in peers.items()
                )
                wait = 0 if pending else min(0.25 if has_paused else 1.0, rem)
                ready = {k.fileobj: m for k, m in sel.select(wait)}
                if self._stop.is_set():
                    return
                if pending:
                    ready[sock] = ready.get(sock, 0) | read
                if has_paused:
                    for src, dst in peers.items():
                        if receive_on[src] and outgoing[dst] and not outgoing[src]:
                            try:
                                err = src.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                            except OSError:
                                err = errno.ECONNRESET
                            if err:
                                if src is client:
                                    return
                                receive_on[src] = 0
                progressed = False
                for src, dst in peers.items():
                    mask = ready.get(src, 0)
                    buf = outgoing[src]
                    if buf and mask & send_on[src]:
                        try:
                            n = src.send(buf)
                            if not n:
                                return
                            del buf[:n]
                            send_on[src] = write
                            progressed = True
                            stall_since[src] = time.monotonic() if buf else None
                        except ssl.SSLWantReadError:
                            send_on[src] = read
                        except (BlockingIOError, ssl.SSLWantWriteError):
                            send_on[src] = write
                    if not outgoing[dst] and mask & receive_on[src]:
                        try:
                            data = src.recv(_BLOCK)
                            if data:
                                outgoing[dst].extend(data)
                                receive_on[src] = read
                                progressed = True
                                stall_since[dst] = time.monotonic()
                            else:
                                receive_on[src] = 0
                                progressed = True
                                if not isinstance(dst, ssl.SSLSocket):
                                    try:
                                        dst.shutdown(socket.SHUT_WR)
                                    except OSError:
                                        pass
                        except ssl.SSLZeroReturnError:
                            receive_on[src] = 0
                            progressed = True
                            if not isinstance(dst, ssl.SSLSocket):
                                try:
                                    dst.shutdown(socket.SHUT_WR)
                                except OSError:
                                    pass
                        except ssl.SSLWantWriteError:
                            receive_on[src] = write
                        except (BlockingIOError, ssl.SSLWantReadError):
                            receive_on[src] = read
                if progressed:
                    last_activity = time.monotonic()


@contextmanager
def relay(scheme, host, port, username, password):
    """Context manager yielding the relay handle (.port, .failed, .close())."""
    handle = _Relay(scheme, host, port, username, password)
    try:
        handle.start()
        yield handle
    finally:
        handle.close()
