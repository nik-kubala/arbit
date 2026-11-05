"""Napodobenina Tipsport LIVE (REST + Socket.IO cez WebSocket) zo zaznamenaných fixtures – len na testy.

python -m surebet.tipsport_feed.devmock [--port 8790] [--speed 10] [--ping 2]

Neobsahuje nič z Tipsportu okrem očistených fixtures a nekomunikuje s Tipsportom. Server má jednu
časovú os ako skutočný server: udalosti z updates_tezt.jsonl (potom syntetické LE/LMEG s rastúcou
verziou) aplikuje na svoj stav, REST vždy vráti aktuálny stav s verziou a WebSocketom rozosiela rámce
42/<namespace>,[udalosť, payload]. Stránka /live sa správa ako klient Tipsportu: súbežne stiahne REST
a otvorí WebSocket, po výpadku sa znova pripojí bez nového REST.

Scenáre: GET /control/drop?stream=LMEG (najbližšia verzia sa klientom nepošle), /control/close
(server zavrie WebSockety), /control/silence?seconds=N (žiadne rámce ani pingy), /control/reload
(stránka sa obnoví), /control/state.
"""
from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .jsonpatch import apply_patch
from .source import RECORDED_DIR, RecordedTipsportSource

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
NAMESPACES = {"LE": "LEIsk", "LMEG": "LMEGIsk"}

PAGE = """<!doctype html><meta charset="utf-8"><title>Mock Tipsport LIVE</title>
<h1>Mock Tipsport LIVE</h1><p id="v">načítavam…</p>
<script>
const P = new URLSearchParams(location.search);
async function loadRest() {
  const [e, o] = await Promise.all([
    fetch("/rest/offer/v1/live/in-play/entities").then((r) => r.json()),
    fetch("/rest/offer/v1/live/in-play/event-groups/odds").then((r) => r.json())]);
  await fetch("/rest/offer/v1/live/event-groups/matches", {method: "POST",
    headers: {"Content-Type": "application/json"}, body: JSON.stringify({section: "IN_PLAY", filter: {}, order: "COMPETITION_SPORT"})});
  await fetch("/rest/ticket/v1/mock-unrelated", {headers: {"X-Mock-Token": "secret-should-not-leak"}});
  document.getElementById("v").textContent = "snapshot LE " + e.patches[0].version + ", LMEG " + o.patches[0].version;
}
function connect() {
  const ws = new WebSocket("ws://" + location.host + "/socket.io/?EIO=4&transport=websocket");
  ws.onmessage = (ev) => {
    const d = ev.data;
    if (d === "2") ws.send("3");
    else if (d.startsWith("0{")) { ws.send("40/LEIsk,"); ws.send("40/LMEGIsk,"); ws.send("40/Smock-session,"); }
    else if (d.startsWith('42/Ctl,["RELOAD"')) location.reload();
    else if (d.startsWith('42/Ctl,["UNSUBSCRIBE"')) { ws.send("41/LEIsk,"); ws.send("41/LMEGIsk,"); }
  };
  ws.onclose = () => setTimeout(connect, 1000);
}
setTimeout(() => { connect(); loadRest(); }, +(P.get("delay") || 1500));
</script>"""


def _ws_frame(text: str) -> bytes:
    data = text.encode()
    n = len(data)
    if n < 126:
        header = bytes([0x81, n])
    elif n < 65536:
        header = bytes([0x81, 126]) + n.to_bytes(2, "big")
    else:
        header = bytes([0x81, 127]) + n.to_bytes(8, "big")
    return header + data


def _ws_read(rfile) -> tuple[int, str] | None:
    head = rfile.read(2)
    if len(head) < 2:
        return None
    opcode, n = head[0] & 0x0F, head[1] & 0x7F
    if n == 126:
        n = int.from_bytes(rfile.read(2), "big")
    elif n == 127:
        n = int.from_bytes(rfile.read(8), "big")
    mask = rfile.read(4) if head[1] & 0x80 else b"\0\0\0\0"
    payload = bytes(b ^ mask[i % 4] for i, b in enumerate(rfile.read(n)))
    return opcode, payload.decode(errors="replace")


class _Client:
    def __init__(self, conn: socket.socket):
        self.conn = conn
        self.lock = threading.Lock()
        self.alive = True
        self.subscribed = True

    def send(self, text: str) -> None:
        if not self.alive:
            return
        try:
            with self.lock:
                self.conn.sendall(_ws_frame(text))
        except OSError:
            self.alive = False

    def close(self) -> None:
        self.alive = False
        try:
            self.conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


class MockTipsport:
    """Stav a časová os napodobeniny; spúšťa sa pri prvom WebSocket klientovi."""

    def __init__(self, speed: float = 10.0, ping_interval: float = 2.0, synthetic_interval: float = 0.5):
        src = RecordedTipsportSource(RECORDED_DIR)
        bundle = src.snapshots()
        self.catalog = bundle.catalog
        self.docs = {"LE": copy.deepcopy(bundle.entities["patches"][0]["value"]),
                     "LMEG": copy.deepcopy(bundle.odds["patches"][0]["value"])}
        self.versions = {"LE": bundle.entities["patches"][0]["version"], "LMEG": bundle.odds["patches"][0]["version"]}
        self.messages = list(src.messages())
        self.speed, self.ping_interval, self.synthetic_interval = speed, ping_interval, synthetic_interval
        self.lock = threading.Lock()
        self.clients: list[_Client] = []
        self.drop_next: set[str] = set()
        self.dropped: list[tuple[str, int]] = []
        self.silent_until = 0.0
        self.emitted = 0
        self._started = threading.Event()

    # ---------------------------------------------------------------- časová os
    def start_once(self) -> None:
        if not self._started.is_set():
            self._started.set()
            threading.Thread(target=self._timeline, daemon=True).start()
            threading.Thread(target=self._pinger, daemon=True).start()

    def _wait_if_silent(self) -> None:
        while time.time() < self.silent_until:
            time.sleep(0.05)

    def _timeline(self) -> None:
        prev = self.messages[0].received_at
        for m in self.messages:
            time.sleep(max(0.0, (m.received_at - prev) / self.speed))
            prev = m.received_at
            self._emit(m.event, m.payload["version"], m.payload["patch"])
        with self.lock:                               # prvá bunka s kurzom (pozície sa počas záznamu menia)
            odd_path = next(f"/matchEventGroups/{i}/eventGroups/{j}/cells/{k}/info/odd"
                            for i, g in enumerate(self.docs["LMEG"]["matchEventGroups"])
                            for j, eg in enumerate(g["eventGroups"])
                            for k, cell in enumerate(eg["cells"]) if cell.get("info"))
        tick = 0
        while True:                                   # syntetické pokračovanie s rastúcou verziou
            time.sleep(self.synthetic_interval)
            tick += 1
            stream = "LMEG" if tick % 2 else "LE"
            version = self.versions[stream] + 1
            if stream == "LMEG":
                patch = [{"op": "replace", "path": odd_path, "value": round(1.5 + (version % 10) / 10, 2)}]
            else:
                patch = [{"op": "replace", "path": "/matches/0/score/statusOffer", "value": f"mock {version}"}]
            self._emit(stream, version, patch)

    def _emit(self, stream: str, version: int, patch: list) -> None:
        self._wait_if_silent()
        with self.lock:
            self.docs[stream] = apply_patch(self.docs[stream], patch)
            self.versions[stream] = version
            self.emitted += 1
            if stream in self.drop_next:
                self.drop_next.discard(stream)
                self.dropped.append((stream, version))
                return
            clients = [c for c in self.clients if c.subscribed]
        frame = f"42/{NAMESPACES[stream]}," + json.dumps([stream, {"patch": patch, "version": version}])
        for c in clients:
            c.send(frame)

    def _pinger(self) -> None:
        while True:
            time.sleep(self.ping_interval)
            self._wait_if_silent()
            with self.lock:
                clients = [c for c in self.clients if c.alive]
                self.clients = clients
            for c in clients:
                c.send("2")

    # ---------------------------------------------------------------- REST
    def snapshot(self, stream: str) -> dict:
        with self.lock:
            return {"patches": [{"version": self.versions[stream], "value": copy.deepcopy(self.docs[stream])}]}

    def state(self) -> dict:
        with self.lock:
            return {"versions": dict(self.versions), "clients": sum(c.alive for c in self.clients),
                    "emitted": self.emitted, "dropped": self.dropped}


def make_server(mock: MockTipsport, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def _json(self, payload, code=200):
            body = json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path.startswith("/rest/offer/v1/live/event-groups/matches"):
                return self._json(mock.catalog)
            self._json({"error": "not found"}, 404)

        def do_GET(self):
            url = urlparse(self.path)
            q = parse_qs(url.query)
            if url.path == "/socket.io/":
                return self._websocket()
            if url.path == "/live":
                body = PAGE.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                return self.wfile.write(body)
            if url.path == "/rest/offer/v1/live/in-play/entities":
                return self._json(mock.snapshot("LE"))
            if url.path == "/rest/offer/v1/live/in-play/event-groups/odds":
                return self._json(mock.snapshot("LMEG"))
            if url.path == "/rest/ticket/v1/mock-unrelated":
                return self._json({"ticket": "nesúvisiace dáta"})
            if url.path == "/control/drop":
                mock.drop_next.add(q.get("stream", ["LMEG"])[0])
                return self._json(mock.state())
            if url.path == "/control/close":
                with mock.lock:
                    clients, mock.clients = list(mock.clients), []
                for c in clients:
                    c.close()
                return self._json(mock.state())
            if url.path == "/control/silence":
                mock.silent_until = time.time() + float(q.get("seconds", ["5"])[0])
                return self._json(mock.state())
            if url.path == "/control/reload":
                with mock.lock:
                    clients = list(mock.clients)
                for c in clients:
                    c.send('42/Ctl,["RELOAD"]')
                return self._json(mock.state())
            if url.path in ("/control/unsubscribe", "/control/binary"):
                with mock.lock:
                    clients = list(mock.clients)
                for c in clients:
                    if url.path.endswith("unsubscribe"):
                        c.send('42/Ctl,["UNSUBSCRIBE"]')
                    else:
                        c.subscribed = False
                        c.send('451-/LMEGIsk,["LMEG",{"_placeholder":true,"num":0,"extra":"binary-sensitive-payload"}]')
                return self._json(mock.state())
            if url.path == "/control/state":
                return self._json(mock.state())
            self._json({"error": "not found"}, 404)

        def _websocket(self):
            key = self.headers.get("Sec-WebSocket-Key", "")
            accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()
            self.wfile.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                              f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
            self.wfile.flush()
            client = _Client(self.connection)
            client.send('0{"sid":"mock-sid-should-not-leak","upgrades":[],"pingInterval":%d,"pingTimeout":%d,'
                        '"maxPayload":1000000}' % (mock.ping_interval * 1000, mock.ping_interval * 1000))
            with mock.lock:
                mock.clients.append(client)
            mock.start_once()
            while client.alive:
                frame = _ws_read(self.rfile)
                if frame is None or frame[0] == 0x8:
                    break
                text = frame[1]
                if text.startswith("40/"):
                    ns = text[3:].split(",", 1)[0]
                    client.send(f'40/{ns},{{"sid":"mock-ns-sid"}}')
                    if ns.startswith("S"):        # session namespace – rozšírenie ho nesmie preposlať
                        client.send(f'42/{ns},["MULTIBET_TICKET_UPDATED",{{"version":1,"value":{{"ticketBuilderId":1}}}}]')
                        client.send('42/B,["I","mock 1.0"]')
                elif text.startswith(("41/LEIsk,", "41/LMEGIsk,")):
                    client.subscribed = False        # bez prijatej 41 odpovede; pingy pokračujú
            client.close()
            self.close_connection = True

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    return server


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m surebet.tipsport_feed.devmock", description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=8790)
    ap.add_argument("--speed", type=float, default=10.0, help="zrýchlenie prehrávania záznamu")
    ap.add_argument("--ping", type=float, default=2.0, help="pingInterval aj pingTimeout v sekundách")
    args = ap.parse_args(argv)
    server = make_server(MockTipsport(args.speed, args.ping), args.port)
    print(f"Mock Tipsport LIVE: http://127.0.0.1:{args.port}/live")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
