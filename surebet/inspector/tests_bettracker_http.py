"""Offline HTTP hranica BetTrackera v2 (§11/§13, §15.8): routing, autentifikácia, CSP.

Parent integruje a spúšťa. Fake koordinátor nahrádza Mainov Coordinator; importuje sa
iba skutočný `make_server` a `register_bettracker_routes`.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace

from . import server as srv_mod
from .bettracker_http import register_bettracker_routes
from .redesign.bettracker_store import BetError
from .server import RouteRegistry, make_server

KEY = "ab" * 32
ORIGIN = "http://127.0.0.1:8790"
NETLOC = "127.0.0.1:8790"
CREDS = {"Host": NETLOC, "Authorization": f"Bearer {KEY}"}
BT_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; "
          "connect-src 'self' http://127.0.0.1:18791; base-uri 'none'; "
          "frame-ancestors 'none'; form-action 'none'")


class FakeCoordinator:
    """Len zaznamenáva; authorize volá dvakrát, aby test preukázal opakované overenie."""

    def __init__(self, auth_file, rotate=None):
        self.auth_file = auth_file
        self.rotate = rotate
        self.reads = []
        self.commands = []
        self.writes = 0
        self.started = False
        self.closed = False

    def start(self):
        self.started = True

    def close(self):
        self.closed = True

    def read(self, resource, filters):
        self.reads.append((resource, dict(filters)))
        if filters.get("mode") == "AUTO":
            raise BetError("invalid_request", 400, "Režim AUTO nie je povolený")
        if filters.get("boom"):
            raise BetError("infeasible", 422, "Limit",
                           reasons=[{"account": "a1", "field": "turnover_day",
                                     "required": 20000, "remaining": 18000}])
        return {"resource": resource, "filters": filters, "mode": "MANUAL"}

    def command(self, command, *, authorize):
        self.commands.append(command)
        authorize()
        if self.rotate is not None:
            rotate, self.rotate = self.rotate, None
            rotate()                      # odvolanie medzi preflight a zápisom
            authorize()                   # musí zlyhať: žiadny zápis
        if command.get("action") == "explode":
            raise BetError("infeasible", 422, "Limit",
                           reasons=[{"account": "a1", "field": "stake_max",
                                     "required": 5000, "remaining": 1000}])
        self.writes += 1
        return {"request_id": command["request_id"], "duplicate": False,
                "versions": {}, "state": {}, "allowed_actions": []}


@contextmanager
def running(routes, static_dir):
    old_static = srv_mod.STATIC
    srv_mod.STATIC = static_dir
    hub = SimpleNamespace(books=lambda: [{"name": "FortunaSK"}])
    arb = SimpleNamespace()
    server = make_server(hub, arb, "127.0.0.1", 0, routes=routes, operator_origin=ORIGIN,
                         bettracker_enabled=bool(routes.get_handler("/api/bettracker/v2/overview")))
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        srv_mod.STATIC = old_static


def call(port, method, path, body=None, headers=None, raw=None):
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        payload = raw if raw is not None else (
            json.dumps(body).encode() if body is not None else None)
        conn.request(method, path, payload, headers or {})
        resp = conn.getresponse()
        data = resp.read()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, hdrs, data
    finally:
        conn.close()


def call_raw(port, method, path, pairs, body=b""):
    """Surové hlavičky vrátane duplikátov (http.client inak nedovolí opakovať)."""
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for k, v in pairs:
            conn.putheader(k, v)
        conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def write_auth(path, key=KEY):
    path.write_text(hashlib.sha256(key.encode()).hexdigest() + "\n", encoding="ascii")
    os.chmod(path, 0o600)


def body_of(data):
    return json.loads(data)


def run():
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        static_dir = root / "static"
        static_dir.mkdir()
        (static_dir / "index.html").write_text(
            "<!doctype html><html><head><title>x</title></head><body></body></html>")
        (static_dir / "bettracker.html").write_text(
            "<!doctype html><html><head></head><body>BT</body></html>")
        (static_dir / "bettracker.js").write_text('"use strict";')
        (static_dir / "bettracker.css").write_text("body{}")

        auth = root / "auth.hash"
        write_auth(auth)

        # --- vypnutý BetTracker: žiadne trasy, žiadna stránka, žiadna meta ---
        with running(RouteRegistry(), static_dir) as port:
            status, _, _ = call(port, "GET", "/api/bettracker/v2/overview", headers=CREDS)
            assert status == 404, status
            status, _, _ = call(port, "GET", "/operator/bettracker/",
                                headers={"Host": NETLOC, "Origin": ORIGIN})
            assert status == 404, status
            status, _, data = call(port, "GET", "/", headers={"Host": NETLOC})
            assert status == 200 and b"surebet-bettracker" not in data
            status, _, data = call(port, "GET", "/api/books", headers={"Host": NETLOC})
            assert status == 200 and body_of(data) == [{"name": "FortunaSK"}]  # klasika beží

        # --- zapnutý s fake koordinátorom ---
        coord = FakeCoordinator(auth)
        routes = RouteRegistry()
        register_bettracker_routes(routes, coord, ORIGIN, auth)
        assert routes.paths()["GET"] == [
            "/api/bettracker/v2/audit", "/api/bettracker/v2/command",
            "/api/bettracker/v2/operations", "/api/bettracker/v2/overview",
            "/api/bettracker/v2/report", "/api/bettracker/v2/tickets"]
        assert routes.paths()["POST"] == ["/api/bettracker/v2/command"]

        logs = []
        log_handler = logging.Handler(logging.DEBUG)
        log_handler.emit = lambda rec: logs.append(rec.getMessage())
        bt_log = logging.getLogger("surebet.inspector.bettracker")
        bt_log.addHandler(log_handler)
        bt_log.setLevel(logging.DEBUG)
        try:
            with running(routes, static_dir) as port:
                # GET: bez kľúča / zlý kľúč / cudzí Host / cudzí Origin -> 403 iba kód
                for hdrs in ({"Host": NETLOC},
                             {**CREDS, "Authorization": "Bearer " + "00" * 32},
                             {**CREDS, "Host": "evil.example"},
                             {**CREDS, "Origin": "http://127.0.0.1:9999"}):
                    status, hdrs_out, data = call(port, "GET", "/api/bettracker/v2/overview",
                                                  headers=hdrs)
                    assert status == 403 and set(body_of(data)) == {"error"}, (status, data)
                    assert "access-control-allow-origin" not in hdrs_out
                assert coord.reads == []

                # GET bez Origin (navigácia) aj s presným Origin prechádza; filter ide koordinátorovi
                status, _, data = call(port, "GET", "/api/bettracker/v2/operations?id=op1",
                                       headers=CREDS)
                assert status == 200 and body_of(data)["resource"] == "operations"
                assert coord.reads[-1] == ("operations", {"id": "op1"})
                status, _, _ = call(port, "GET", "/api/bettracker/v2/command?request_id=r1",
                                    headers={**CREDS, "Origin": ORIGIN})
                assert status == 200 and coord.reads[-1] == ("command", {"request_id": "r1"})

                # duplicitná hlavička Authorization -> 403 (AJ GET)
                status, _ = call_raw(port, "GET", "/api/bettracker/v2/overview",
                                     [("Host", NETLOC),
                                      ("Authorization", f"Bearer {KEY}"),
                                      ("Authorization", f"Bearer {KEY}")])
                assert status == 403, status

                # mode=AUTO s pravým kľúčom odmietne koordinátor (§15.8)
                status, _, data = call(port, "GET", "/api/bettracker/v2/overview?mode=AUTO",
                                       headers=CREDS)
                assert status == 400 and body_of(data)["error"] == "invalid_request"

                # BetError 422: tvar {error, reasons...} bez message; 403 len kód
                status, _, data = call(port, "GET", "/api/bettracker/v2/tickets?boom=1",
                                       headers=CREDS)
                payload = body_of(data)
                assert status == 422 and payload["error"] == "infeasible", payload
                assert payload["reasons"][0]["field"] == "turnover_day" and "message" not in payload

                good = {"request_id": "r-1", "action": "stop", "confirmed": True,
                        "expected": {}, "data": {"reason":
                            '{"x":1}'}}
                post_path = "/api/bettracker/v2/command"
                origin = {"Origin": ORIGIN}

                # POST bez Origin / s cudzím Origin -> 403; bez kľúča -> 403
                for hdrs in ({**CREDS, "Content-Type": "application/json"},
                             {**CREDS, "Content-Type": "application/json",
                              "Origin": "http://localhost:8790"},
                             {"Host": NETLOC, "Origin": ORIGIN,
                              "Content-Type": "application/json"}):
                    status, _, data = call(port, "POST", post_path, good, headers=hdrs)
                    assert status == 403 and set(body_of(data)) == {"error"}, (status, data)
                assert coord.commands == []

                # zlý Content-Type, query, neznáme pole, pokus vydávať sa za system -> 400
                status, _, _ = call(port, "POST", post_path, good,
                                    headers={**CREDS, **origin, "Content-Type": "text/plain"})
                assert status == 400
                status, _, _ = call(port, "POST", post_path + "?x=1", good,
                                    headers={**CREDS, **origin, "Content-Type": "application/json"})
                assert status == 400
                status, _, _ = call(port, "POST", post_path, {**good, "actor": "system"},
                                    headers={**CREDS, **origin, "Content-Type": "application/json"})
                assert status == 400
                status, _, _ = call(port, "POST", post_path,
                                    {**good, "confirmed": False},
                                    headers={**CREDS, **origin, "Content-Type": "application/json"})
                assert status == 400

                # duplicitné kľúče JSON, NaN, prekročená veľkosť -> nič sa nezapíše
                ct = {**CREDS, **origin, "Content-Type": "application/json"}
                for raw in (b'{"request_id":"r","request_id":"r2","action":"stop",'
                            b'"confirmed":true,"expected":{},"data":{}}',
                            b'{"request_id":"r","action":"stop","confirmed":true,'
                            b'"expected":{},"data":{"x":NaN}}',
                            b'{"request_id":"r","action":"stop","confirmed":true,'
                            b'"expected":{},"data":{"x":' + b"1" * 70000 + b"}}"):
                    status, _, data = call(port, "POST", post_path, headers=ct, raw=raw)
                    assert status in (400, 413), (status, data[:80])
                assert coord.commands == [] and coord.writes == 0

                # tajomstvo v tele nesmie skončiť v logu ani v odpovedi
                sneaky = {**good, "request_id": "r-secret", "data": {"reason": "SECRET-MARKER-9"}}
                status, _, data = call(port, "POST", post_path, sneaky,
                                       headers={**CREDS, **origin,
                                                "Content-Type": "application/json",
                                                "Authorization": "Bearer " + "00" * 32})
                assert status == 403
                joined = "\n".join(logs)
                assert "SECRET-MARKER-9" not in joined and KEY not in joined
                assert b"SECRET-MARKER-9" not in data and KEY.encode() not in data

                # platný príkaz: authorize sa overí znova pred zápisom, koordinátor zapíše
                status, _, data = call(port, "POST", post_path, good, headers=ct)
                assert status == 200 and body_of(data)["request_id"] == "r-1", data
                assert coord.writes == 1

                # odvolaný kľúč (medzi preflight a zápisom) -> 403 a žiaden zápis navyše
                coord.rotate = lambda: write_auth(auth, "cd" * 32)
                status, _, data = call(port, "POST", post_path, {**good, "request_id": "r-2"},
                                       headers=ct)
                assert status == 403 and body_of(data) == {"error": "forbidden"}, (status, data)
                assert coord.writes == 1
                write_auth(auth)  # vráť pôvodný kľúč

                # súbor s nesprávnym režimom / symlink -> zatvorené
                os.chmod(auth, 0o644)
                status, _, _ = call(port, "GET", "/api/bettracker/v2/overview", headers=CREDS)
                assert status == 403
                os.chmod(auth, 0o600)
                link_target = root / "real.hash"
                write_auth(link_target)
                os.remove(auth)
                os.symlink(link_target, auth)
                status, _, _ = call(port, "GET", "/api/bettracker/v2/overview", headers=CREDS)
                assert status == 403
                os.remove(auth)
                write_auth(auth)

                # stránka + assety: presný CSP len dokument, presmerovanie bez lomítka
                status, hdrs, data = call(port, "GET", "/operator/bettracker/",
                                          headers={"Host": NETLOC, "Origin": ORIGIN})
                assert status == 200 and b"BT" in data
                assert hdrs["content-security-policy"] == BT_CSP, hdrs
                assert hdrs["referrer-policy"] == "no-referrer"
                status, hdrs, _ = call(port, "GET", "/operator/bettracker/bettracker.js",
                                       headers={"Host": NETLOC, "Origin": ORIGIN})
                assert status == 200 and hdrs["content-type"].startswith("text/javascript")
                status, _, _ = call(port, "GET", "/operator/bettracker/bettracker.css",
                                    headers={"Host": NETLOC, "Origin": ORIGIN})
                assert status == 200
                status, hdrs, _ = call(port, "GET", "/operator/bettracker",
                                       headers={"Host": NETLOC})
                assert status == 308 and hdrs["location"] == "/operator/bettracker/"
                status, _, _ = call(port, "GET", "/operator/bettracker/bettracker.js",
                                    headers={"Host": NETLOC, "Origin": "http://127.0.0.1:1"})
                assert status == 403

                # klasika: meta len pri zhode pôvodu a zapnutej trase; bez Origin tiež (navigácia)
                status, _, data = call(port, "GET", "/", headers={"Host": NETLOC})
                assert status == 200 and b'name="surebet-bettracker" content="enabled"' in data
                status, _, data = call(port, "GET", "/",
                                       headers={"Host": NETLOC, "Origin": "http://127.0.0.1:1"})
                assert status == 200 and b"surebet-bettracker" not in data
                status, _, data = call(port, "GET", "/api/books", headers={"Host": NETLOC})
                assert status == 200 and body_of(data) == [{"name": "FortunaSK"}]
        finally:
            bt_log.removeHandler(log_handler)
    print("OK: BetTracker HTTP hranica (routing, auth, CSP, meta, tajomstvá v logoch)")


if __name__ == "__main__":
    run()
