"""HTTP príjem dávok od producentov: `POST /ingest/v1/batches`, `GET /ingest/v1/hello` (protokol surebet-ingest/1).

Predvolene len 127.0.0.1 (vzdialené servery cez SSH tunel `ssh -R`); mimo loopbacku iba s TLS certifikátom.
Každá požiadavka musí mať `Authorization: Bearer <token>` producenta z `dashboard_producers.json`. Telo je JSON
(voliteľne gzip) s obmedzenou veľkosťou aj po rozbalení; súbežných požiadaviek je najviac `max_conn`, ďalšie
dostanú 503 s Retry-After (publisher počká a pošle znova – dávky sú idempotentné cez epoch/seq).
"""
from __future__ import annotations

import json
import logging
import ssl
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .fleet import MAX_BATCHES, PROTOCOL, STALE_SEC, Fleet

log = logging.getLogger("surebet.inspector")
MAX_BODY = 64 * 1024 * 1024        # po rozbalení; jedna snímka sa deliť nesmie, preto je to `--max-body-mb`
#                                   (2000 zápasov × 80 trhov ≈ 75 MB JSON → pri takých snímkach limit zvýš;
#                                   platí na jednu súbežnú požiadavku, max_conn ich pustí naraz 64)
LOOPBACK = ("127.0.0.1", "localhost", "::1")


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128


def _gunzip(body: bytes, limit: int) -> bytes | None:
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = d.decompress(body, limit + 1)
    if len(out) > limit or d.unconsumed_tail:
        return None
    return out + d.flush()


def make_ingest_server(fleet: Fleet, host: str = "127.0.0.1", port: int = 8791, tls_cert: str | None = None,
                       tls_key: str | None = None, max_body: int = MAX_BODY, max_conn: int = 64) -> _Server:
    if host not in LOOPBACK and not (tls_cert and tls_key):
        raise SystemExit(f"príjem na {host} mimo loopbacku vyžaduje --tls-cert a --tls-key "
                         "(alebo nechaj 127.0.0.1 a použi SSH tunel)")
    slots = threading.BoundedSemaphore(max_conn)

    class Handler(BaseHTTPRequestHandler):
        server_version = "surebet-ingest/1"
        protocol_version = "HTTP/1.1"
        timeout = 30

        def log_message(self, fmt, *args):  # noqa: D401 – bez zápisu tokenov či tiel do logu
            log.debug("ingest %s: " + fmt, self.client_address[0], *args)

        def _send(self, status: int, obj: dict, close: bool = False, retry_after: int | None = None) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if retry_after is not None:
                self.send_header("Retry-After", str(retry_after))
            if close:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            self.wfile.write(body)

        def _error(self, status: int, code: str, detail: str = "", **kw) -> None:
            self._send(status, {"error": code, "detail": detail}, **kw)

        def _auth(self) -> str | None:
            h = self.headers.get("Authorization", "")
            token = h[7:].strip() if h[:7].lower() == "bearer " else ""
            return fleet.producers.auth(token)

        def do_GET(self):  # noqa: N802
            if self.path.split("?", 1)[0] != "/ingest/v1/hello":
                return self._error(404, "not_found")
            server = self._auth()
            if server is None:
                return self._error(401, "unauthorized", "chýba alebo neplatný Bearer token")
            self._send(200, {"protocol": PROTOCOL, "server": server, "server_time": time.time(),
                             "max_body": max_body, "max_batches": MAX_BATCHES, "stale_sec": STALE_SEC})

        def do_POST(self):  # noqa: N802
            if self.path.split("?", 1)[0] != "/ingest/v1/batches":
                return self._error(404, "not_found", close=True)
            if not slots.acquire(blocking=False):
                return self._error(503, "busy", "príliš veľa súbežných požiadaviek", close=True, retry_after=1)
            try:
                self._batches()
            finally:
                slots.release()

        def _batches(self) -> None:
            server = self._auth()
            if server is None:
                return self._error(401, "unauthorized", "chýba alebo neplatný Bearer token", close=True)
            if not self.headers.get("Content-Type", "").lower().startswith("application/json"):
                return self._error(415, "unsupported_media_type", "očakávaný application/json", close=True)
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                return self._error(411, "length_required", close=True)
            if length < 0 or length > max_body:
                return self._error(413, "too_large", f"max {max_body} B", close=True)
            body = self.rfile.read(length)
            if len(body) != length:
                return self._error(400, "invalid_json", "neúplné telo", close=True)
            enc = self.headers.get("Content-Encoding", "identity").lower()
            if enc == "gzip":
                try:
                    body = _gunzip(body, max_body)
                except zlib.error:
                    return self._error(400, "invalid_json", "poškodený gzip")
                if body is None:
                    return self._error(413, "too_large", f"po rozbalení max {max_body} B")
            elif enc != "identity":
                return self._error(415, "unsupported_media_type", f"Content-Encoding {enc}")
            try:
                env = json.loads(body)
            except (ValueError, UnicodeDecodeError) as e:
                return self._error(400, "invalid_json", str(e)[:200])
            try:
                status, out = fleet.receive(server, env, len(body), self.client_address[0])
            except Exception:  # noqa: BLE001 – chyba jednej obálky nesmie zhodiť príjem
                log.exception("príjem obálky od %s zlyhal", server)
                return self._error(500, "internal", "chyba dashboardu; publisher pošle obálku znova")
            self._send(status, out, retry_after=1 if status in (409, 503) else None)

    srv = _Server((host, port), Handler)
    if tls_cert and tls_key:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(tls_cert, tls_key)
        # handshake až vo vlákne požiadavky – pomalý klient nezablokuje prijímanie ďalších spojení
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True, do_handshake_on_connect=False)
    return srv
