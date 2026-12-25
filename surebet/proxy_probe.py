"""Fixed-destination proxy check. Inspector uses only the authenticated local socket."""
from __future__ import annotations

import base64
import ipaddress
import json
import math
import queue
import re
import socket
import ssl
import struct
import threading
import time
from contextlib import ExitStack
from pathlib import Path

SOCKET_PATH = "/run/surebet-server/proxy-probe.sock"
TIMEOUT = 10.0
_DNS_SLOTS = threading.BoundedSemaphore(4)
ERRORS = {
    "proxy_dns_error": "DNS: skontrolujte názov proxy.",
    "proxy_tcp_unreachable": "TCP: proxy je nedostupná. Skontrolujte port a sieťové pravidlá.",
    "proxy_tls_error": "TLS: skontrolujte certifikát a protokol proxy.",
    "proxy_target_tls_error": "Tunel neoveril TLS certifikát neutrálneho cieľa. Skontrolujte pravidlá proxy.",
    "proxy_timeout": "Čas spojenia vypršal. Skontrolujte port, protokol a firewall.",
    "proxy_auth_required_407": "Proxy odmietla prihlásenie (407). Skontrolujte meno a heslo.",
    "proxy_denied_403": "Proxy zamietla CONNECT (403). Skontrolujte povolenia.",
    "proxy_connect_rejected": "Proxy nepovolila tunel na neutrálny cieľ.",
    "proxy_invalid_response": "Neplatná odpoveď proxy. Skontrolujte protokol.",
    "proxy_address_denied": "Test povoľuje iba verejné adresy proxy.",
    "proxy_service_unavailable": "Služba overenia proxy nie je dostupná. Skontrolujte lokálny socket.",
    "socks5_auth_failed": "SOCKS5 odmietol prihlásenie. Skontrolujte meno a heslo.",
    "socks5_unavailable_install_pysocks": "Chýba ovládač PySocks. Nainštalujte ho v prostredí služby.",
    "proxy_config_error": "Skontrolujte protokol, adresu, port a prihlasovacie údaje.",
    "proxy_credentials_invalid": "Skontrolujte prihlasovacie údaje. HTTP a HTTPS kolektora vyžadujú Latin-1, SOCKS5 najviac 255 bajtov UTF-8 na pole.",
    "enter_both_credentials_or_clear": "Pri zmene trasy zadajte meno aj heslo znova.",
}


class ProbeError(ValueError):
    def __init__(self, code: str):
        self.code = code if code in ERRORS else "proxy_config_error"
        super().__init__(self.code)


def _result(start, code=None):
    return dict(ok=code is None, status="connected" if code is None else "unreachable",
                error=code, detail=ERRORS.get(code, ""), tested_at=time.time(),
                latency_ms=round((time.monotonic() - start) * 1000, 1))


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return left


def _resolve(host, port, deadline):
    # getaddrinfo has no timeout. A blocked resolver must not hold the broker
    # maintenance lock or create unbounded pending threads on repeated tests.
    result = queue.SimpleQueue()
    def lookup():
        try:
            result.put(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
        except (OSError, UnicodeError):
            result.put([])
        finally:
            _DNS_SLOTS.release()

    if not _DNS_SLOTS.acquire(timeout=_remaining(deadline)):
        raise TimeoutError
    try:
        threading.Thread(target=lookup, daemon=True).start()
    except RuntimeError:
        _DNS_SLOTS.release()
        raise socket.gaierror from None
    try:
        return result.get(timeout=_remaining(deadline))
    except queue.Empty:
        raise TimeoutError from None


def _connect(host, port, deadline):
    # Validate the whole answer before connecting. Never resolve a second time.
    answers = _resolve(host, port, deadline)
    if not answers:
        raise socket.gaierror
    for *_, addr in answers:
        ip = ipaddress.ip_address(addr[0])
        if (not ip.is_global or ip.is_multicast or ip.is_reserved or getattr(ip, "ipv4_mapped", None)
                or getattr(ip, "is_site_local", False)):
            raise ProbeError("proxy_address_denied")
    for family, kind, proto, _, addr in answers:
        try:
            with ExitStack() as stack:
                conn = stack.enter_context(socket.socket(family, kind, proto))
                conn.settimeout(_remaining(deadline))
                conn.connect(addr)
                stack.pop_all()
                return conn
        except TimeoutError:
            raise
        except OSError:
            continue
    raise ConnectionError


def preflight_tcp(host, port, timeout, *, allow_loopback=False):
    """Chrome startup only. The operator probe never accepts local fixtures."""
    deadline = time.monotonic() + min(timeout, TIMEOUT)
    if not allow_loopback or host.lower().rstrip(".") not in ("localhost", "127.0.0.1", "::1"):
        with _connect(host, port, deadline):
            return
    answers = _resolve(host, port, deadline)
    if not answers or any(not ipaddress.ip_address(sa[0]).is_loopback for *_, sa in answers):
        raise ProbeError("proxy_address_denied")
    for family, kind, proto, _, addr in answers:
        try:
            with socket.socket(family, kind, proto) as sock:
                sock.settimeout(_remaining(deadline))
                sock.connect(addr)
                return
        except TimeoutError:
            raise
        except OSError:
            continue
    raise ConnectionError


def _tunnel(conn, scheme, user, password, deadline, basic_encoding):
    def send(data):
        conn.settimeout(_remaining(deadline))
        conn.sendall(data)

    def read(n):
        data = bytearray()
        while len(data) < n:
            conn.settimeout(_remaining(deadline))
            block = conn.recv(n - len(data))
            if not block:
                raise ProbeError("proxy_invalid_response")
            data.extend(block)
        return bytes(data)

    if scheme in ("http", "https"):
        headers = b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n"
        if user:
            auth = base64.b64encode((user + ":" + password).encode(basic_encoding))
            headers += b"Proxy-Authorization: Basic " + auth + b"\r\n"
        send(headers + b"\r\n")
        response = bytearray()
        while b"\r\n\r\n" not in response:
            conn.settimeout(_remaining(deadline))
            block = conn.recv(4096)
            if not block or len(response) + len(block) > 16384:
                raise ProbeError("proxy_invalid_response")
            response.extend(block)
        match = re.match(rb"HTTP/1\.[01] (\d{3})(?: |\r\n)", response)
        if not match:
            raise ProbeError("proxy_invalid_response")
        status = int(match[1])
        if status != 200:
            raise ProbeError({407: "proxy_auth_required_407", 403: "proxy_denied_403"}.get(
                status, "proxy_connect_rejected"))
        if response.partition(b"\r\n\r\n")[2]:
            raise ProbeError("proxy_invalid_response")
        return

    # Require RFC 1929 when credentials were supplied. A no-auth greeting alone
    # must never count as a successful test of entered credentials.
    method = 2 if user else 0
    send(bytes([5, 1, method]))
    if read(2) != bytes([5, method]):
        raise ProbeError("socks5_auth_failed")
    if user:
        u, p = user.encode(), password.encode()
        send(bytes([1, len(u)]) + u + bytes([len(p)]) + p)
        if read(2) != b"\x01\x00":
            raise ProbeError("socks5_auth_failed")
    send(b"\x05\x01\x00\x03\x0bexample.com\x01\xbb")
    ver, status, reserved, kind = read(4)
    if ver != 5 or reserved or kind not in (1, 3, 4):
        raise ProbeError("proxy_invalid_response")
    if status:
        raise ProbeError("proxy_connect_rejected")
    read(({1: 4, 4: 16}[kind] if kind != 3 else read(1)[0]) + 2)


def _verify_target(conn, deadline):
    """Prove that CONNECT actually carries TLS. MemoryBIO supports TLS inside HTTPS proxies."""
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    tls = ssl.create_default_context().wrap_bio(incoming, outgoing, server_hostname="example.com")
    try:
        while True:
            try:
                tls.do_handshake()
                complete = True
            except ssl.SSLWantReadError:
                complete = False
            if outgoing.pending:
                conn.settimeout(_remaining(deadline))
                conn.sendall(outgoing.read())
            if complete:
                return
            conn.settimeout(_remaining(deadline))
            packet = conn.recv(16384)
            if not packet:
                raise ProbeError("proxy_target_tls_error")
            incoming.write(packet)
    except ssl.SSLError:
        raise ProbeError("proxy_target_tls_error") from None


def probe(route: dict, timeout: float = TIMEOUT, *, collector=False) -> dict:
    start = time.monotonic()
    deadline = start + min(timeout, TIMEOUT)
    try:
        scheme, host, port = route["scheme"], route["host"], route["port"]
        user, password = route.get("username") or "", route.get("password") or ""
        if (scheme not in ("http", "https", "socks5", "socks5h")
                or not isinstance(host, str) or not re.fullmatch(r"[a-zA-Z0-9._:\[\]-]{1,253}", host)
                or type(port) is not int or not 1 <= port <= 65535
                or not isinstance(user, str) or not isinstance(password, str)
                or ":" in user or (password and not user)):
            raise ProbeError("proxy_config_error")
        basic_encoding = "latin-1" if collector else "utf-8"
        if scheme in ("http", "https"):
            try:
                (user + ":" + password).encode(basic_encoding)
            except UnicodeEncodeError:
                raise ProbeError("proxy_credentials_invalid") from None
        if scheme.startswith("socks"):
            try:
                import socks  # noqa: F401 - required by the actual collector
            except ImportError:
                raise ProbeError("socks5_unavailable_install_pysocks") from None
            if bool(user) != bool(password) or max(len(user.encode()), len(password.encode())) > 255:
                raise ProbeError("proxy_config_error")
        host = host.removeprefix("[").removesuffix("]")
        with ExitStack() as stack:
            conn = stack.enter_context(_connect(host, port, deadline))
            if scheme == "https":
                conn.settimeout(_remaining(deadline))
                conn = stack.enter_context(ssl.create_default_context().wrap_socket(conn, server_hostname=host))
            # requests' Basic authentication uses Latin-1; the Chrome relay uses UTF-8.
            _tunnel(conn, scheme, user, password, deadline, basic_encoding)
            _verify_target(conn, deadline)
        return _result(start)
    except ProbeError as exc:
        code = exc.code
    except socket.gaierror:
        code = "proxy_dns_error"
    except ssl.SSLError:
        code = "proxy_tls_error"
    except TimeoutError:
        code = "proxy_timeout"
    except OSError:
        code = "proxy_tcp_unreachable"
    except (ValueError, KeyError, TypeError):
        code = "proxy_config_error"
    return _result(start, code)


def _service_socket(timeout):
    sock = socket.socket(socket.AF_UNIX)
    try:
        sock.settimeout(timeout)
        sock.connect(SOCKET_PATH)
        return sock
    except OSError:
        sock.close()
        raise


def inspector_probe(spec, timeout=TIMEOUT):
    """No in-process network fallback, including when socket activation fails."""
    start = time.monotonic()
    route = dict(scheme=spec.protocol, host=spec.host, port=spec.port,
                 username=spec.username, password=spec.password)
    try:
        deadline = start + min(TIMEOUT, timeout)
        with _service_socket(_remaining(deadline)) as sock:
            sock.sendall(json.dumps(dict(route=route, deadline=deadline), ensure_ascii=False).encode() + b"\n")
            sock.settimeout(_remaining(deadline))
            with sock.makefile("rb") as stream:
                reply = stream.readline(128)
        if reply == b"connected\n":
            return _result(start)
        code = reply.decode("ascii").strip()
        if code in ERRORS:
            return _result(start, code)
    except TimeoutError:
        return _result(start, "proxy_timeout")
    except (OSError, ValueError):
        pass
    return _result(start, "proxy_service_unavailable")


def _inspector_peer(sock):
    import pwd
    pid, uid, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    return (uid == pwd.getpwnam("surebet-server").pw_uid
            and Path(f"/proc/{pid}/cgroup").read_text().strip().endswith("/surebet-server-inspector.service"))


def serve(sock):
    """systemd Accept=yes: one bounded request, no filesystem access to proxy stores."""
    try:
        sock.settimeout(2)
        if not _inspector_peer(sock):
            return
        with sock.makefile("rb") as stream:
            raw = stream.readline(16385)
        if not raw.endswith(b"\n") or len(raw) > 16384:
            return
        frame = json.loads(raw)
        route, deadline = frame["route"], frame["deadline"]
        if type(deadline) not in (int, float) or not math.isfinite(deadline):
            return
        if not isinstance(route, dict) or set(route) != {"scheme", "host", "port", "username", "password"}:
            return
        try:
            budget = min(_remaining(deadline), TIMEOUT)
        except TimeoutError:
            code = "proxy_timeout"
        else:
            result = probe(route, budget, collector=True)
            code = "connected" if result["ok"] else result["error"]
        if code in ERRORS or code == "connected":
            sock.sendall(code.encode("ascii") + b"\n")
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return


if __name__ == "__main__":
    with socket.socket(fileno=0) as connection:
        serve(connection)
