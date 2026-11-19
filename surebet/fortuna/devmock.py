"""Lokálny mock Fortuny (HTTP offer API + SockJS/STOMP WebSocket) z offline fixtures – len 127.0.0.1.

Slúži na e2e test skutočného runtime (requests, websocket-client, vlákna, reconnect) bez reálnej Fortuny.
Dáta sú konzistentné: hokej = 9 zaznamenaných turnajov (59 PRE-MATCH zápasov) a LIVE zápas 1xn-0bo.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

FIX = Path(__file__).parent / "fixtures"
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
LIVE_FID = "ufo:mtch:1xn-0bo"
SNAPSHOT_PATH = f"/markets/api/v1_0/fixture/{LIVE_FID}/markets"


def _load(name: str):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


class MockData:
    def __init__(self, prematch_detail: bool = False):
        self.prematch_detail = prematch_detail          # False = PRE-MATCH detail vracia 404 (test fallbacku)
        self.matches = _load("structure_tournament_matches.json")
        self.overview = _load("overview_prematch.json")
        self.detail = _load("detail_1xn-0bo.json")["1371"]["body"]
        live = _load("live_tournament_matches.json")["matches"]["ufo:tour:0w-00f"]
        self.live_fixture = copy.deepcopy(live["fixtures"][0])
        self.live_fixture["hasMarkets"] = True
        self.live_tournament = live["tournament"]
        sports = _load("structure_sports_all.json")
        self.hockey = dict(next(s for s in sports if s["id"] == "ufo:sprt:0w"))
        # Nahrávka obsahuje iba zápasy; v tomto mocku nedeclarujeme nezachytené outright vetvy.
        self.hockey["features"] = ["MATCHES"]
        self.tournaments = [dict(m["tournament"], features=["MATCHES"], fixturesCount=len(m["fixtures"]))
                            for m in self.matches.values()]
        self.hockey["fixturesCount"] = sum(t["fixturesCount"] for t in self.tournaments)
        frames = [json.loads(line) for line in (FIX / "ws_1310.jsonl").read_text(encoding="utf-8").splitlines()]
        self.market_bodies = []                          # STOMP telá MARKET správ pre 1xn-0bo v poradí
        from ..ingestion.transport.stomp import decode_sockjs, parse_stomp
        for f in frames:
            if f["dir"] != "recv":
                continue
            kind, payload = decode_sockjs(f["data"])
            if kind != "a":
                continue
            for item in payload:
                for fr in parse_stomp(item):
                    if fr.command == "MESSAGE" and fr.headers.get("destination") == f"/topic/offer/sk/market.{LIVE_FID}":
                        self.market_bodies.append(fr.body)
        self.requests: list[str] = []

    def http(self, path: str, query: dict) -> tuple[int, object]:
        self.requests.append(path)
        p = "/structure/api/v1_0"
        if path == f"{p}/sports":
            return 200, [self.hockey]
        if path == f"{p}/sport/ufo:sprt:0w/tournaments":
            return 200, {"sport": self.hockey, "categories": [], "tournaments": self.tournaments}
        if path.startswith(f"{p}/tournament/") and path.endswith("/matches"):
            tid = path.split("/")[5]
            return (200, {"tournament": next(t for t in self.tournaments if t["id"] == tid),
                          "fixtures": self.matches[tid]["fixtures"]}) if tid in self.matches else (404, None)
        if path == "/markets/api/v1_0/fixtures/markets/overview":
            ids = [i for v in query.get("fixtureIds", []) for i in v.split(",")]
            return 200, {fid: self.overview.get(fid, []) for fid in ids}
        if path.startswith("/markets/api/v1_0/fixture/") and path.endswith("/markets"):
            fid = path.split("/")[5]
            if fid == LIVE_FID:
                return 200, self.detail
            if fid in self.overview and self.prematch_detail:
                return 200, self.overview[fid]
            return 404, None
        if path == f"{p}/live/sports":
            return 200, [dict(self.hockey, fixturesCount=1)]
        if path == f"{p}/live/sport/ufo:sprt:0w/tournaments":
            return 200, {"sport": dict(self.hockey, fixturesCount=1), "categories": [],
                         "tournaments": [dict(self.live_tournament, fixturesCount=1)]}
        if path == f"{p}/live/tournament/ufo:tour:0w-00f/matches":
            return 200, {"tournament": self.live_tournament, "fixtures": [self.live_fixture]}
        if path.startswith(f"{p}/live/tournament/"):
            return 404, None
        return 404, None


# ------------------------------------------------------------------------------------------- WebSocket
def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("closed")
        buf += chunk
    return buf


def ws_read(sock: socket.socket) -> tuple[int, str]:
    b1, b2 = _recv_exact(sock, 2)
    opcode, n = b1 & 0x0F, b2 & 0x7F
    if n == 126:
        n = struct.unpack(">H", _recv_exact(sock, 2))[0]
    elif n == 127:
        n = struct.unpack(">Q", _recv_exact(sock, 8))[0]
    mask = _recv_exact(sock, 4) if b2 & 0x80 else b"\0\0\0\0"
    data = bytes(b ^ mask[i % 4] for i, b in enumerate(_recv_exact(sock, n)))
    return opcode, data.decode("utf-8", "replace")


def ws_send(sock: socket.socket, text: str, opcode: int = 1) -> None:
    data = text.encode("utf-8")
    n = len(data)
    head = bytes([0x80 | opcode]) + (bytes([n]) if n < 126 else
                                     b"\x7e" + struct.pack(">H", n) if n < 65536 else b"\x7f" + struct.pack(">Q", n))
    sock.sendall(head + data)


class MockWS:
    """SockJS + STOMP server: CONNECT -> CONNECTED, SUBSCRIBE -> pre market.1xn-0bo prehrá zaznamenané správy.
    `close_after` = po koľkých prehratých správach server zavrie session (test reconnectu), len v 1. session.
    `delay` = pauza medzi REST snímkou a replayom; dlhšia ako okno snímky v LiveSync (margin)."""

    def __init__(self, data: MockData, close_after: int | None = None, pace: float = 0.01, delay: float = 1.5,
                 idle_heartbeat: float | None = None):
        self.data, self.close_after, self.pace, self.delay = data, close_after, pace, delay
        self.idle_heartbeat = idle_heartbeat
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.sessions: list[dict] = []
        self._stop = False
        threading.Thread(target=self._accept, daemon=True, name="mock-ws").start()

    def stop(self) -> None:
        self._stop = True
        self.sock.close()

    def _accept(self) -> None:
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._session, args=(conn,), daemon=True).start()

    def _session(self, conn: socket.socket) -> None:
        sess = {"path": None, "sent": [], "subscribed": [], "closed_by_server": False,
                "lock": threading.Lock(), "closed": threading.Event()}
        self.sessions.append(sess)
        try:
            req = b""
            while b"\r\n\r\n" not in req:
                req += conn.recv(4096)
            lines = req.decode().split("\r\n")
            sess["path"] = lines[0].split(" ")[1]
            sess["origin"] = next((line.split(":", 1)[1].strip() for line in lines
                                   if line.lower().startswith("origin:")), None)
            key = next(l.split(":", 1)[1].strip() for l in lines if l.lower().startswith("sec-websocket-key"))
            accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
            conn.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                          f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
            with sess["lock"]:
                ws_send(conn, "o")
            if self.idle_heartbeat is not None:
                threading.Thread(target=self._idle, args=(conn, sess), daemon=True).start()
            first = len(self.sessions) == 1
            while not self._stop:
                op, text = ws_read(conn)
                if op == 8:
                    return
                if op == 9:
                    with sess["lock"]:
                        ws_send(conn, text, 10)
                    continue
                from ..ingestion.transport.stomp import unescape_header
                for frame in json.loads(text):
                    sess["sent"].append(frame)
                    cmd = frame.split("\n", 1)[0]
                    headers = {unescape_header(k): unescape_header(v) for k, v in
                               (l.split(":", 1) for l in frame.split("\n\n", 1)[0].split("\n")[1:] if ":" in l)}
                    if cmd == "CONNECT":
                        with sess["lock"]:
                            ws_send(conn, "a" + json.dumps(["CONNECTED\nversion:1.2\nheart-beat:10000,10000\n"
                                                            "user-name:00000000-0000-0000-0000-000000000000\n\n\0"]))
                    elif cmd == "SUBSCRIBE":
                        sess["subscribed"].append(headers.get("destination"))
                        if headers.get("destination") == f"/topic/offer/sk/market.{LIVE_FID}":
                            snaps = self.data.requests.count(SNAPSHOT_PATH)
                            threading.Thread(target=self._replay, args=(conn, headers["id"], sess, first, snaps),
                                             daemon=True).start()
        except (ConnectionError, OSError, ValueError):
            return
        finally:
            sess["closed"].set()
            try:
                conn.close()
            except OSError:
                pass

    def _idle(self, conn: socket.socket, sess: dict) -> None:
        try:
            while not sess["closed"].wait(self.idle_heartbeat) and not self._stop:
                with sess["lock"]:
                    ws_send(conn, "h")
        except OSError:
            return

    def _replay(self, conn: socket.socket, sub_id: str, sess: dict, first: bool, snaps: int) -> None:
        # replay až po REST snímke tejto session + `delay`: správa v okne snímky by bola v LiveSync
        # oprávnene nejednoznačná (bez poradového čísla nevieme, čo je novšie) a test by bol závislý od časovania
        end = time.time() + 10
        while self.data.requests.count(SNAPSHOT_PATH) <= snaps and time.time() < end and not self._stop:
            time.sleep(0.02)
        time.sleep(self.delay)
        from ..ingestion.transport.stomp import encode_frame
        try:
            for i, body in enumerate(self.data.market_bodies):
                if first and self.close_after is not None and i >= self.close_after:
                    sess["closed_by_server"] = True
                    with sess["lock"]:
                        ws_send(conn, 'c[3000,"Go away!"]')
                    conn.close()
                    return
                frame = encode_frame("MESSAGE", {"destination": f"/topic/offer/sk/market.{LIVE_FID}",
                                                 "subscription": sub_id, "message-id": f"mock-{i}",
                                                 "content-length": str(len(body.encode("utf-8")))}, body)
                with sess["lock"]:
                    ws_send(conn, "a" + json.dumps([frame]))
                time.sleep(self.pace)
            while not self._stop:           # potom len heartbeaty (server je živý)
                with sess["lock"]:
                    ws_send(conn, 'a["\\n"]')
                time.sleep(0.5)
        except OSError:
            return


# ------------------------------------------------------------------------------------------- HTTP
class MockHTTP:
    def __init__(self, data: MockData):
        self.data = data
        mock = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                u = urlparse(self.path)
                path = unquote(u.path)
                if path.startswith("/stomp/info"):
                    status, body = 200, {"websocket": True, "origins": ["*:*"], "cookie_needed": True, "entropy": 1}
                else:
                    status, body = mock.data.http(path[len("/offer"):], parse_qs(u.query))
                raw = json.dumps(body, ensure_ascii=False).encode() if body is not None else b""
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True, name="mock-http").start()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}/offer"

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
