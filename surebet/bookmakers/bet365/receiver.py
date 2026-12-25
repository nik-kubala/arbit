"""Lokálny receiver pasívneho Chrome zberu a štandardný export kurzov."""
from __future__ import annotations

import argparse
import json
import logging
import re
import signal
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from ...ingestion import locks, wire
from . import INFO
from .hub_source import HubExport, HubSource

DEFAULT_PORT = 8771
MAX_BODY = 8 * 1024 * 1024
log = logging.getLogger(__name__)
_EXTENSION = re.compile(r"chrome-extension://([a-p]{32})\Z")


def make_server(source: HubSource, host: str = "127.0.0.1", port: int = DEFAULT_PORT,
                extension_ids: frozenset[str] = frozenset()) -> ThreadingHTTPServer:
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("receiver smie počúvať iba na loopback")
    export = HubExport(source, source.clock)

    class Handler(BaseHTTPRequestHandler):
        server_version = "surebet-bet365-receiver"

        def setup(self):
            super().setup()
            self.connection.settimeout(5)

        def log_message(self, *_):
            return

        def _host_ok(self):
            port = self.server.server_address[1]
            return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

        def _origin_ok(self):
            match = _EXTENSION.fullmatch(self.headers.get("Origin", ""))
            return bool(match and (not extension_ids or match[1] in extension_ids))

        def _extra_headers(self):
            """Hlavičky každej odpovede: nosniff a CORS len pre povolený pôvod rozšírenia."""
            headers = {"X-Content-Type-Options": "nosniff"}
            if self._origin_ok():
                headers["Access-Control-Allow-Origin"] = self.headers["Origin"]
                headers["Vary"] = "Origin"
            return headers

        def _send(self, status, payload):
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for name, value in self._extra_headers().items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)
            if status >= 400:
                log.warning("Bet365 receiver HTTP %s", status)

        def do_OPTIONS(self):
            if not self._host_ok() or not self._origin_ok() or self.path != "/ingest":
                return self._send(403, {"error": "nepovolený pôvod požiadavky"})
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", self.headers["Origin"])
            self.send_header("Access-Control-Allow-Methods", "POST")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Vary", "Origin")
            self.end_headers()

        def do_GET(self):
            if not self._host_ok():
                return self._send(403, {"error": "nepovolený Host"})
            parsed = urlsplit(self.path)
            if parsed.path == "/status":
                return self._send(200, source.status())
            if parsed.path.startswith("/odds/v1/"):
                query = {k: v[0] for k, v in parse_qs(parsed.query, keep_blank_values=True).items() if len(v) == 1}
                source_name = query.get("source", "")
                # Stream len pre explicitne vyjednaný PREMATCH; live a plain klienti ostávajú na pôvodnej ceste.
                if ((source_name == "prematch" or source_name.endswith(":prematch"))
                        and self.headers.get("Accept") == wire.STREAM_MEDIA):
                    status = export.respond_http(self, parsed.path, query, self._extra_headers())
                    if status >= 400:
                        log.warning("Bet365 receiver HTTP %s", status)
                    return
                status, payload = export.respond(parsed.path, query)
                return self._send(status, payload)
            self._send(404, {"error": "neznáma cesta"})

        def do_POST(self):
            if self.path != "/ingest":
                return self._send(404, {"error": "neznáma cesta"})
            if not self._host_ok() or not self._origin_ok():
                return self._send(403, {"error": "príjem iba z povoleného Chrome rozšírenia"})
            if self.headers.get("Content-Type", "").split(";", 1)[0].strip() != "application/json":
                return self._send(415, {"error": "očakávam application/json"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if not 0 < length <= MAX_BODY:
                return self._send(413, {"error": "neplatná veľkosť dávky"})
            try:
                payload = json.loads(self.rfile.read(length))
                reply = source.accept(payload)
            except (ValueError, UnicodeError):
                return self._send(400, {"error": "neplatná dávka; zber vyžaduje nové pripojenie a snímku"})
            self._send(200, reply)

    server = ThreadingHTTPServer((host, port), Handler)
    server._vector_slots = export.vector_slots
    server.daemon_threads = True
    return server


def hold_locks(lock_dir: str | None = None) -> list:
    """Receiver vyrába PREMATCH aj LIVE zdroje, preto drží obe zámky do konca procesu.

    Druhý receiver na tom istom stroji skončí `SystemExit` s PID držiteľa ešte pred otvorením portu.
    """
    return [locks.hold(INFO.bookmaker, mode, lock_dir) for mode in ("live", "prematch")]


def stop_on_signals() -> threading.Event:
    """SIGTERM/SIGINT len nastaví vrátenú udalosť; volá sa pred hlásením pripravenosti, aby signál
    poslaný hneď po ňom (systemd stop počas štartu) nezabil proces predvoleným spôsobom."""
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    return stop


def serve(server: ThreadingHTTPServer, stop: threading.Event) -> None:
    """Beží do `stop` (SIGTERM/SIGINT cez `stop_on_signals`), potom HTTP server zavrie.

    Vlastná slučka namiesto `serve_forever()` + `shutdown()`: `shutdown()` zavolaný skôr, než vlákno
    vstúpi do `serve_forever()`, sa zablokuje navždy (serve_forever si príznak na začiatku vynuluje)."""
    server.timeout = 0.5
    while not stop.is_set():
        server.handle_request()
    server.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m surebet.bookmakers.bet365.receiver",
                                     description="Pasívny Bet365 zber: localhost príjem a /odds/v1 export.")
    parser.add_argument("--host", choices=("127.0.0.1", "localhost"), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--extension-id", action="append", default=[], help="povolené Chrome ID; možno zopakovať")
    args = parser.parse_args(argv)
    if any(not re.fullmatch(r"[a-p]{32}", value) for value in args.extension_id):
        parser.error("neplatné ID Chrome rozšírenia")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    hold_locks()
    server = make_server(HubSource(), args.host, args.port, frozenset(args.extension_id))
    stop = stop_on_signals()
    log.info("Bet365 receiver http://%s:%d/status (zámky Bet365 live+prematch držím)",
             args.host, server.server_address[1])
    if not args.extension_id:
        log.warning("Príjem z ľubovoľného Chrome rozšírenia; odporúčané --extension-id.")
    serve(server, stop)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
