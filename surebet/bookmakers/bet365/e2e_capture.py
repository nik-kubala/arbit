"""Offline E2E zbernej cesty Bet365: reálne rozšírenie + reálny receiver + externý CDP klient.

Overuje, čo testy s atrapami nahradiť nemôžu: či sa `chrome.debugger` (rozšírenie) a CDP klient automatu
znesú na tej istej karte a či skutočné Zap rámy prejdú z prehliadača až do `/odds/v1`.

Nič nejde na internet: `--host-resolver-rules` prevedie všetky mená na localhost, takže
`https://www.bet365.com` aj `wss://premws-*.365lpodds.com` obsluhuje lokálny mock s vlastným certifikátom.
Rámy sú skutočné sanitizované záznamy z `fixtures/prematch.json.gz`.

Dve veci, ktoré si vyžiadalo prostredie (platia aj na serveri): `MAP *` prepričuje aj IP literál, takže bez
`EXCLUDE 127.0.0.1` by rozšírenie posielalo svoje dávky na mock namiesto receivera; a `Network.loadingFinished`
dostane debugger až keď stránka telo odpovede prečíta (preto mock stránka volá `r.text()`).

    python -m surebet.bookmakers.bet365.e2e_capture [--chrome PATH] [--no-headless] [--keep]
"""
from __future__ import annotations

import argparse
import base64
import collections
import gzip
import hashlib
import json
import os
import queue
import select
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import websocket

from ...ingestion.contract import OPEN

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
EXTENSION = HERE / "chrome_extension"
FIXTURES = HERE / "fixtures"
DEFAULT_CHROME = ("/Users/nkubala/.agent-browser/browsers/chrome-149.0.7827.54/"
                  "Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing")
RECEIVER_PORT = 8771                    # napevno v chrome_extension/background.js (ENDPOINT)
ZAP_URL = "wss://premws-pt1.365lpodds.com/zap/?uid=e2e-harness"
COUPON_PATH = "/contentdata/matchbettingcontentapi/coupon"
# Rovnaká adresa, akú skladá automat (`tools/bet365-cdp/core.mjs`): hash-route na detail zápasu.
PAGE_URL = "https://www.bet365.com/#/AC/B1/C1/D8/E202407734/F3/I1/P30045/H1#"
WANTED = {("home", 7.0), ("draw", 5.5), ("away", 1.38)}
WANTED_PRICES = {price for _, price in WANTED}
KICKOFF_TEXT = "2026-11-17 19:45 UTC (1794944700)"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


# ---------------------------------------------------------------- fixtures

def _records(name: str) -> list[dict]:
    with gzip.open(FIXTURES / f"{name}.json.gz", "rt", encoding="utf-8") as handle:
        return json.load(handle)


def prematch() -> tuple[bytes, list[str]]:
    """Reálne podklady jedného zápasu: telo HTTP kupónu a prijaté Zap rámce v pôvodnom poradí."""
    records = _records("prematch")
    coupon = next(r["data"] for r in records if r["type"] == "http" and r["path"].endswith("/coupon"))
    frames = [frame for r in records if r["type"] == "ws" for frame in r["data"].split("\x08") if frame]
    if not coupon.startswith("F|") or not frames:
        raise SystemExit("fixtures neobsahujú kupón alebo WS rámy")
    return coupon.encode("utf-8"), frames


# ---------------------------------------------------------------- mock: HTTPS aj WSS na jednom porte

_PAGE_JS = """
window.__frames = 0; window.__ws = null; window.__coupon = 0; window.__state = 'ready';
window.__open = () => {
  if (window.__ws) { try { window.__ws.close(); } catch (e) {} }
  const ws = window.__ws = new WebSocket(ZAP);
  ws.onopen = () => { window.__state = 'open'; document.title = 'open'; };
  ws.onmessage = () => { window.__frames++; document.title = 'frames:' + window.__frames; };
  ws.onclose = () => { window.__state = 'closed'; document.title = 'closed'; };
  return true;
};
window.__fetch = () => fetch(COUPON).then(r => r.text().then(t => r.status + ':' + t.length));
"""


def page_html() -> str:
    consts = f"const ZAP = {json.dumps(ZAP_URL)}, COUPON = {json.dumps(COUPON_PATH)};"
    return ('<!doctype html><html lang="sk"><head><meta charset="utf-8"><title>365 mock</title></head>\n'
            '<body><h1>365 mock</h1><pre id="state">ready</pre><script>\n' + consts + _PAGE_JS
            + '</script></body></html>')


def ws_frame(payload: bytes, opcode: int = 1) -> bytes:
    head = bytearray([0x80 | opcode])
    size = len(payload)
    if size < 126:
        head.append(size)
    elif size < 65536:
        head.append(126)
        head += size.to_bytes(2, "big")
    else:
        head.append(127)
        head += size.to_bytes(8, "big")
    return bytes(head) + payload


class WsConn:
    """Jedno prijaté Zap spojenie: rámy vkladá iné vlákno, posiela vlákno HTTP handlera."""

    def __init__(self, wfile):
        self.wfile, self.alive, self.sent = wfile, True, 0

    def send(self, text: str) -> None:
        self.wfile.write(ws_frame(text.encode("utf-8")))
        self.wfile.flush()
        self.sent += 1


class Mock:
    """Lokálny HTTPS + WSS server; po prepnutí `block` vracia kupónu 403 (simulácia odmietnutia)."""

    def __init__(self, cert: Path, key: Path, coupon: bytes, frames: list[str]):
        self.coupon, self.frames, self.block = coupon, frames, False
        self.conns: list[WsConn] = []
        self.paths: collections.Counter[str] = collections.Counter()
        self.lock = threading.Lock()
        self.handshakes = 0
        self.stop = threading.Event()
        self.outgoing: queue.Queue[str] = queue.Queue()
        mock = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                return

            def _body(self, status: int, body: bytes, kind: str = "text/plain; charset=utf-8"):
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                mock.paths[path] += 1
                if path == "/zap/":
                    return self._websocket()
                if path == COUPON_PATH:
                    if mock.block:
                        return self._body(403, b'{"error":"mock block"}')
                    return self._body(200, mock.coupon)
                if path == "/":
                    return self._body(200, page_html().encode("utf-8"), "text/html; charset=utf-8")
                self._body(404, b"nope")

            def _websocket(self):
                key = self.headers.get("Sec-WebSocket-Key", "")
                accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
                self.wfile.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                                  f"Connection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n").encode())
                self.wfile.flush()
                self.close_connection = True
                conn = WsConn(self.wfile)
                with mock.lock:
                    mock.conns.append(conn)
                mock.handshakes += 1
                sock = self.connection
                sock.settimeout(0.5)
                try:
                    while not mock.stop.is_set() and conn.alive:
                        if select.select([sock], [], [], 0)[0]:
                            # Rámce od prehliadača sú maskované a nesú len ping/pong; pre test ich len odčítame.
                            if not sock.recv(65536):
                                break
                        try:
                            conn.send(mock.outgoing.get_nowait())
                        except queue.Empty:
                            time.sleep(0.03)
                except (OSError, ssl.SSLError):
                    pass
                finally:
                    conn.alive = False
                    try:
                        self.wfile.write(ws_frame(b"", opcode=8))
                        self.wfile.flush()
                    except OSError:
                        pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(cert), str(key))
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True, name="mock").start()
        threading.Thread(target=self._push, daemon=True, name="mock-push").start()

    def _push(self):
        """Reálne rámy posiela dokola do otvoreného spojenia; páči sa to tým, ktoré vidí debugger."""
        index = 0
        while not self.stop.wait(0.4):
            with self.lock:
                live = [c for c in self.conns if c.alive]
            if live:
                self.outgoing.put(self.frames[index % len(self.frames)])
                index += 1

    @property
    def frames_sent(self) -> int:
        with self.lock:
            return sum(c.sent for c in self.conns)

    def close(self):
        self.stop.set()
        self.server.shutdown()
        self.server.server_close()


# ---------------------------------------------------------------- CDP klient (to, čo robí automat)

class Cdp:
    """Priame pripojenie na kartu alebo service worker; len posiela príkazy, nič si nevymýšľa."""

    def __init__(self, url: str, label: str):
        self.label, self.next_id, self.calls, self.errors = label, 0, 0, 0
        self.failures: list[str] = []
        self.ws = websocket.create_connection(url, timeout=20, suppress_origin=True)

    def call(self, method: str, params: dict | None = None, timeout: float = 20):
        self.next_id += 1
        ident = self.next_id
        self.ws.send(json.dumps({"id": ident, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        while True:
            self.ws.settimeout(max(0.1, deadline - time.time()))
            try:
                raw = self.ws.recv()
            except websocket.WebSocketTimeoutException:
                self.errors += 1
                self.failures.append(f"{method}: bez odpovede")
                raise RuntimeError(f"{method}: bez odpovede") from None
            message = json.loads(raw if isinstance(raw, str) else raw.decode("utf-8"))
            if message.get("id") != ident:
                continue
            self.calls += 1
            if "error" in message:
                self.errors += 1
                self.failures.append(f"{method}: {message['error'].get('message')}")
                raise RuntimeError(f"{method}: {message['error'].get('message')}")
            return message.get("result", {})

    def evaluate(self, expression: str, await_promise: bool = False, timeout: float = 20):
        result = self.call("Runtime.evaluate", {"expression": expression, "returnByValue": True,
                                                "awaitPromise": await_promise}, timeout)
        if result.get("exceptionDetails"):
            details = result["exceptionDetails"]
            text = (details.get("exception") or {}).get("description") or details.get("text") or "?"
            raise RuntimeError(f"evaluate({expression[:40]}): {text.splitlines()[0]}")
        return (result.get("result") or {}).get("value")

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


# ---------------------------------------------------------------- drobnosti

def http_json(url: str, timeout: float = 5):
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read())


def safe_json(url: str):
    try:
        return http_json(url, timeout=3)
    except Exception:
        return None


def targets(port: int) -> list[dict]:
    try:
        return http_json(f"http://127.0.0.1:{port}/json/list")
    except Exception:
        return []


def wait_for(predicate, timeout: float, step: float = 0.4):
    deadline = time.time() + timeout
    while True:
        value = predicate()
        if value or time.time() > deadline:
            return value
        time.sleep(step)


def extension_id(path: Path) -> str:
    """Chromium: ID nezbaleného rozšírenia = prvých 32 hex sha256(absolutnej cesty), 0-f -> a-p."""
    digest = hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:32]
    return "".join(chr(ord("a") + int(ch, 16)) for ch in digest)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def port_free(port: int) -> bool:
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def pgrep(pattern: str) -> list[str]:
    try:
        found = subprocess.run(["pgrep", "-fl", "--", pattern], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    return [line for line in found.stdout.splitlines() if line.strip()]


def tail(path: Path, lines: int = 8) -> str:
    if not path.exists():
        return "(žiadny log)"
    text = path.read_text(errors="replace").strip().splitlines()
    return " ⏎ ".join(text[-lines:]) or "(prázdny)"


# ---------------------------------------------------------------- súhrn

class Report:
    def __init__(self):
        self.rows: list[tuple[str, bool, str]] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.rows.append((name, bool(ok), detail))
        print(f"[{'OK  ' if ok else 'FAIL'}] {name} – {detail}", flush=True)
        return bool(ok)

    def note(self, text: str) -> None:
        print(f"[INFO] {text}", flush=True)

    def table(self) -> str:
        width = max([len(row[0]) for row in self.rows] + [8])
        lines = ["", "| kontrola".ljust(width + 2) + "| výsledok | detail",
                 "|" + "-" * (width + 1) + "|----------|" + "-" * 40]
        for name, ok, detail in self.rows:
            lines.append(f"| {name.ljust(width)} | {'OK ' if ok else 'FAIL'}     | {detail}")
        return "\n".join(lines)

    @property
    def ok(self) -> bool:
        return all(row[1] for row in self.rows)


# ---------------------------------------------------------------- beh

def launch_chrome(binary: str, profile: Path, debug_port: int, mock_port: int, headless: bool, log: Path):
    arguments = [binary, f"--user-data-dir={profile}", f"--load-extension={EXTENSION}",
                 f"--disable-extensions-except={EXTENSION}", f"--remote-debugging-port={debug_port}",
                 "--remote-allow-origins=*", "--ignore-certificate-errors",
                 # `EXCLUDE 127.0.0.1` je nutné: `MAP *` prepričuje aj IP literál, takže by rozšírenie
                 # posielalo svoje POSTy na http://127.0.0.1:8771/ingest na mock a receiver by nedostal nič.
                 f"--host-resolver-rules=MAP * 127.0.0.1:{mock_port}, EXCLUDE localhost, EXCLUDE 127.0.0.1",
                 "--no-first-run", "--no-default-browser-check", "--disable-sync",
                 "--disable-features=Translate", "--window-size=1100,1500"]
    if headless:
        arguments.insert(1, "--headless=new")
    if getattr(os, "geteuid", lambda: 1)() == 0:
        arguments.insert(1, "--no-sandbox")     # Debian pod Xvfb často ako root
    handle = log.open("wb")
    return subprocess.Popen(arguments, stdout=handle, stderr=subprocess.STDOUT)


def open_popup(browser: "Cdp", debug_port: int, ident: str, timeout: float = 20):
    """Auto režim zapína operátor v popupe (`popup.js` posiela tú istú správu); SW cieľ neotvárame."""
    tab = browser.call("Target.createTarget", {"url": f"chrome-extension://{ident}/popup.html"})
    entry = wait_for(lambda: next((t for t in targets(debug_port) if t.get("id") == tab["targetId"]), None), timeout)
    if not entry:
        return None, tab["targetId"], None
    client = None
    try:
        client = Cdp(entry["webSocketDebuggerUrl"], "popup rozšírenia")
    except Exception:
        return None, tab["targetId"], entry.get("url")
    return client, tab["targetId"], entry.get("url")


def changes(prematch_source: str):
    return safe_json(f"http://127.0.0.1:{RECEIVER_PORT}/odds/v1/changes"
                     f"?bookmaker=Bet365&source={prematch_source}")


def status() -> dict:
    return safe_json(f"http://127.0.0.1:{RECEIVER_PORT}/status") or {}


def views() -> list[dict]:
    return status().get("views", [])


def offered(batch) -> set:
    """(rola, kurz) všetkých ponúkaných výberov v dávke – to, čo by videla arbitráž."""
    if not isinstance(batch, dict):
        return set()
    out = set()
    for fixture in batch.get("fixtures") or []:
        for market in fixture.get("markets") or []:
            for selection in market.get("selections") or []:
                if selection.get("price") is not None and selection.get("status") == OPEN:
                    out.add((selection.get("role"), float(selection["price"])))
    return out


def summarize(batch) -> str:
    """Stručný, ale presný obraz dávky: čo hub naozaj vydal (aby sa dal uviesť dôvod, nie len „ceny nie sú")."""
    if not isinstance(batch, dict):
        return str(batch)
    parts = []
    for fixture in (batch.get("fixtures") or [])[:2]:
        markets = [f"{m.get('id')}[{m.get('status')}]=" + ",".join(
            f"{s.get('role') or '-'}:{s.get('price')}:{s.get('status')}" for s in (m.get("selections") or [])[:4])
            for m in (fixture.get("markets") or [])]
        parts.append(f"{fixture.get('id')} start={fixture.get('start')} live={fixture.get('live')} " + " ".join(markets))
    return (f"kind={batch.get('kind')} usable={(batch.get('health') or {}).get('usable')} "
            f"fixtures={len(batch.get('fixtures') or [])} removed={len(batch.get('removed') or [])} :: " + " ;; ".join(parts))


def run(args, report: Report, tmp: Path) -> int:
    chrome = receiver = mock = None
    page = browser = popup = popup2 = None
    cleaned = [False]
    receiver_log, chrome_log = tmp / "receiver.log", tmp / "chrome.log"
    try:
        coupon, frames = prematch()
        cert, key = tmp / "cert.pem", tmp / "key.pem"
        result = subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                                 "-keyout", str(key), "-out", str(cert), "-subj", "/CN=www.bet365.com",
                                 "-addext", "subjectAltName=DNS:www.bet365.com,"
                                            "DNS:premws-pt1.365lpodds.com,IP:127.0.0.1"],
                                capture_output=True, text=True, timeout=60)
        report.check("self-signed certifikát (openssl)", result.returncode == 0 and cert.exists(),
                     f"{result.stderr.strip()[-160:] if result.returncode else 'CN=www.bet365.com'}")

        mock = Mock(cert, key, coupon, frames)
        report.check("mock HTTPS+WSS na localhoste", True,
                     f"127.0.0.1:{mock.port}, {len(frames)} skutočných rámcov, kupón {len(coupon)} B")

        if not port_free(RECEIVER_PORT):
            report.check(f"voľný port {RECEIVER_PORT} pre receiver", False,
                         "obsadený iným procesom; port je napevno v background.js")
            return 2

        ident = extension_id(EXTENSION)
        # Prostredie receivera cez env(1): zdedí prostredie harnessu a doplní izolované zámky, bez PulseScore.
        receiver = subprocess.Popen(["env", f"INGEST_LOCK_DIR={tmp / 'locks'}", "PYTHONUNBUFFERED=1", "PULSESCORE_KEY=",
                                     sys.executable, "-m", "surebet.bookmakers.bet365.receiver",
                                     "--port", str(RECEIVER_PORT), "--extension-id", ident],
                                    cwd=str(REPO), stdout=receiver_log.open("wb"), stderr=subprocess.STDOUT)
        ping = wait_for(lambda: safe_json(f"http://127.0.0.1:{RECEIVER_PORT}/status"), 25)
        report.check("receiver (reálny proces) beží", bool(ping and ping.get("bookmaker") == "Bet365"),
                     f"PID {receiver.pid}, /status ok" if ping else f"log: {tail(receiver_log)}")

        debug_port = free_port()
        chrome = launch_chrome(args.chrome, tmp / "profile", debug_port, mock.port, args.headless, chrome_log)
        version = wait_for(lambda: safe_json(f"http://127.0.0.1:{debug_port}/json/version"), 40)
        if not report.check("Chrome beží (CDP port)", bool(version),
                            (version or {}).get("Browser", f"log: {tail(chrome_log, 12)}")):
            return 2

        # Karta sa vytvára ako prvá, aby sa service worker rozšírenia naozaj zobudil (tabs.onCreated/onUpdated).
        browser = Cdp(version["webSocketDebuggerUrl"], "browser")
        tab = browser.call("Target.createTarget", {"url": PAGE_URL})
        entry = wait_for(lambda: next((t for t in targets(debug_port) if t.get("id") == tab["targetId"]), None), 20)
        if not report.check("karta s adresou Bet365 existuje", bool(entry),
                            f"{PAGE_URL}" if entry else f"cieľ sa neobjavil; log: {tail(chrome_log, 12)}"):
            return 2
        popup, popup_tab, popup_url = open_popup(browser, debug_port, ident)
        observed = (popup_url or "").split("/")[2]
        report.check("ID nezbaleného rozšírenia sedí s Chromium", observed == ident,
                     f"CDP hlási {observed}, výpočet zo sha256(cesty) dáva {ident}")
        if not report.check("popup rozšírenia sa otvorí (ako to robí operátor)", popup is not None,
                            popup_url or "popup sa nepodarilo otvoriť"):
            return 2

        def attempt(name, action, detail="", ok=None):
            """Krok, ktorý môže zlyhať na CDP: vždy zapíše kontrolu a nikdy nenechá beh spadnúť."""
            try:
                value = action()
            except Exception as error:
                report.check(name, False, f"{type(error).__name__}: {error}")
                return None
            report.check(name, True if ok is None else ok(value),
                         detail(value) if callable(detail) else detail)
            return value

        def enable_auto():
            """Presne to, čo robí operátor: popup pošle `{type:'auto', value:true}` a odpovie stavom."""
            problems = []
            for attempt_no in range(6):
                try:
                    reply = popup.evaluate(
                        "new Promise(r => chrome.runtime.sendMessage({type: 'auto', value: true}, r))",
                        await_promise=True)
                    stored = popup.evaluate("chrome.storage.local.get(['auto','autoBlock'])", await_promise=True)
                except Exception as error:
                    problems.append(f"pokus {attempt_no + 1}: {type(error).__name__}: {error}")
                else:
                    if isinstance(reply, dict) and reply.get("auto") is True and (stored or {}).get("auto") is True:
                        if problems:
                            report.note(f"`setAuto(true)` prvý raz neprešlo ({problems[0]}); ďalší pokus áno")
                        return True
                    problems.append(f"pokus {attempt_no + 1}: storage.auto={stored}")
                time.sleep(0.5)
            raise RuntimeError("; ".join(problems))

        attempt("auto režim zapnutý cez popup (ako operátor)", enable_auto,
                "popup pošle `{type:'auto', value:true}`; storage.auto=true")
        popup.close()
        popup = None
        browser.call("Target.closeTarget", {"targetId": popup_tab})
        report.note("popup sa zavrel; auto režim je zapísaný v storage a zber beží v service workeri rozšírenia")

        # ---------- A) rozšírenie sa pripojí samo (sweep) bez externého klienta
        attached = wait_for(lambda: [v for v in views() if v.get("attached")], 20)
        report.check("A: chrome.debugger sa pripojil sám (auto režim)", bool(attached),
                     f"/status views: {attached}" if attached else
                     f"žiadna pripojená karta; log: {tail(receiver_log)}")

        # ---------- B) externý CDP klient na tú istú kartu (to je automat)
        def open_page():
            client = Cdp(entry["webSocketDebuggerUrl"], "externý CDP klient (karta)")
            client.call("Page.enable")
            return client

        page = attempt("B: externý CDP klient sa pripojil k tej istej karte", open_page,
                       f"cieľ {entry['id'][:8]}, {entry['url']}")
        if page is None:
            return 2

        before = len(views())

        def navigate():
            page.call("Page.navigate", {"url": "about:blank"})
            time.sleep(0.5)
            page.call("Page.navigate", {"url": PAGE_URL}, timeout=30)
            return True

        attempt("C: navigácia automatu (about:blank -> cieľová adresa, ako cdp.mjs)", navigate,
                f"pred navigáciou {before} pripojených kontextov")
        report.note("about:blank musí kartu odpojiť; rozšírenie sa musí pripojiť znova, hoci kartu drží cudzí CDP klient")
        reattached = wait_for(lambda: [v for v in views() if v.get("attached")], 25)
        report.check("D: rozšírenie sa pripojí aj s cudzou CDP session na karte", bool(reattached),
                     f"views={reattached}" if reattached else f"/status={status()}")
        attempt("E: externý klient naďalej velí (žiadne 'Another debugger')",
                lambda: page.evaluate("document.readyState") == "complete",
                lambda _: f"{page.calls} príkazov, {page.errors} chýb {page.failures[:2]}")

        # ---------- F) skutočné rámy cez skutočný WSS do receivera, počas práce externého klienta
        cdp_times: list[float] = [time.time()]
        state = {"prices_at": None, "premarket": None, "frames": None, "connected_at": None,
                 "sent_before": mock.frames_sent}

        def stream_frames():
            page.evaluate("window.__open()")
            for step in range(14):
                time.sleep(0.5)
                cdp_times.append(time.time())
                if step == 2:
                    state["coupon"] = page.evaluate("window.__fetch()", await_promise=True)
                state["page"] = page.evaluate("window.__state + '|' + window.__frames + '|' + window.__coupon")
                if state["connected_at"] is None and [v for v in views()
                                                       if v.get("state") == "connected" and v.get("pm_fixtures")]:
                    state["connected_at"] = time.time()
                if state["prices_at"] is None:
                    names = [src["source"] for src in
                             (safe_json(f"http://127.0.0.1:{RECEIVER_PORT}/odds/v1/sources") or [])
                             if src.get("bookmaker") == "Bet365"]
                    state["premarket"] = next((n for n in names if n.endswith(":prematch")), None)
                    if state["premarket"] and WANTED_PRICES <= {price for _, price in offered(changes(state["premarket"]))}:
                        state["prices_at"] = time.time()
            state["frames"] = page.evaluate("window.__frames")
            return True

        attempt("F: externý klient pracuje počas toku rámcov (14 × evaluate za ~7 s)", stream_frames,
                lambda _: f"{page.calls} príkazov, {page.errors} chýb")
        cdp_times.append(time.time())
        sent = mock.frames_sent - state["sent_before"]
        report.note(f"stránka: {state.get('page')}, kupón cez CDP: HTTP {state.get('coupon')}, "
                    f"mock obslúžil {dict(mock.paths)}")
        report.note(f"/status.views: {views()}")     # pripojenie a počty posudzujeme z receivera, nie zo SW
        report.check("G: stránka prijala rámy z mock WSS", bool(state["frames"]) and mock.handshakes > 0,
                     f"handshake={mock.handshakes}, do prehliadača={state['frames']}, z mocku={sent}")
        report.check("H: WS rámy dorazili do receivera počas práce externého CDP klienta",
                     state["connected_at"] is not None and cdp_times[0] <= state["connected_at"] <= cdp_times[-1] + 3,
                     f"stav `connected` s PM o {state['connected_at'] - cdp_times[0]:.1f} s od začiatku CDP slučky"
                     if state["connected_at"] else f"nikdy nebol connected; /status.views={views()}")

        sources = safe_json(f"http://127.0.0.1:{RECEIVER_PORT}/odds/v1/sources") or []
        bet365_sources = sorted(src["source"] for src in sources if src.get("bookmaker") == "Bet365")
        report.check("I: /odds/v1/sources vypisuje zdroje Bet365", bool(bet365_sources), f"{bet365_sources}")

        batch = changes(state["premarket"]) if state["premarket"] else None
        got = offered(batch)
        prices = {price for _, price in got}
        report.check("J: /odds/v1/changes vracia ceny z reálnych rámcov (1.38/5.5/7.0)",
                     WANTED_PRICES <= prices and state["prices_at"] is not None,
                     summarize(batch) + f" ;; ceny {sorted(prices)}" + (
                         f" (prvé {state['prices_at'] - cdp_times[0]:.1f} s po začiatku CDP slučky)"
                         if state["prices_at"] else " (počas CDP slučky sa neukázali)"))
        report.note(f"identity: role {sorted(r for r, _ in got if r) or 'žiadne'} – PM rámy nesú identitu (role/klúč) len "
                    f"cez šablónu kupónu a hub ju vydá iba pre zápas, ktorý ešte nezačal; nahraný výkop "
                    f"{KICKOFF_TEXT} je v minulosti, takže hub správne odmieta prematch identitu a ceny ostanú bez "
                    f"role (rovnaká vzorka s umelými hodinami dá h2h 7.0/5.5/1.38 – pokrýva `tests_hub`)")

        # ---------- K) 403 na dopyt, ktorý rozšírenie sleduje (contentapi/ XHR) -> trvalá blokácia
        mock.block = True
        code = attempt("K: mock vracia na sledovaný dopyt 403",
                       lambda: page.evaluate("window.__fetch()", await_promise=True),
                       lambda value: f"odpoveď {value}", ok=lambda value: str(value).startswith("403"))
        blocked = wait_for(lambda: next((f for f in status().get("finished", []) if f.get("state") == "blocked"),
                                        None), 25)
        report.check("L: rozšírenie po 403 zber zastaví (`blocked`)", bool(blocked),
                     f"HTTP {code}; /status.finished={blocked}" if blocked else f"/status={status()}")
        def released():
            current = changes(state["premarket"])
            return current if isinstance(current, dict) and current["health"]["usable"] is False else None

        after_block = wait_for(released, 15)
        report.check("M: po blokácii nie je použiteľný žiadny zdroj (fail closed)",
                     isinstance(after_block, dict) and after_block["health"]["usable"] is False,
                     json.dumps(after_block, ensure_ascii=False)[:200] if after_block else
                     json.dumps(changes(state["premarket"]), ensure_ascii=False)[:200] if state["premarket"]
                     else "zdroj neznámy")

        popup2, popup2_tab, _ = open_popup(browser, debug_port, ident)
        storage = attempt("N: blokácia je trvalá v chrome.storage.local (číta ju popup)",
                          lambda: popup2.evaluate("chrome.storage.local.get(['auto','autoBlock'])",
                                                  await_promise=True),
                          lambda value: f"storage={value}", ok=lambda value: bool((value or {}).get("autoBlock")))
        if popup2:
            popup2.close()
            popup2 = None
            browser.call("Target.closeTarget", {"targetId": popup2_tab})

        new_tab = attempt("O: nová karta s adresou Bet365", lambda: browser.call(
            "Target.createTarget", {"url": PAGE_URL}), lambda value: f"cieľ {value['targetId'][:8]}")
        attempt("O2: navigácia karty", lambda: page.call("Page.navigate", {"url": PAGE_URL}, timeout=30) is not None,
                "rovnaká karta, nová Dokument požiadavka")
        time.sleep(6)
        after = status()
        report.check("P: auto režim sa po blokácii znova nepripojí (ani na novej karte)",
                     not [v for v in after.get("views", []) if v.get("attached")] and not views(),
                     f"views={after.get('views')}, finished={after.get('finished')}")
        if new_tab:
            browser.call("Target.closeTarget", {"targetId": new_tab["targetId"]})
        report.note(f"súbeh debuggerov: {'FUNGUJE' if page.errors == 0 and reattached else 'ZLYHAL'} – "
                    f"externý klient {page.calls} príkazov/{page.errors} chýb, "
                    f"rozšírenie sa pripojilo aj s cudzou CDP session: {bool(reattached)}")
        report.note("403: rozšírenie berie ako odmietnutie len odpovede na `contentapi/` XHR a WS handshake, "
                    "nie samotný dokument (Document sa nesleduje v `state.requests`)")
        warnings = [line for line in receiver_log.read_text(errors="replace").splitlines() if "WARNING" in line]
        if warnings:
            report.note(f"receiver zapísal {len(warnings)} varovanie(í), posledné: {warnings[-1]}")

        for client in (page, popup, popup2, browser):
            if client:
                client.close()
        page = popup = popup2 = browser = None
        shutdown(report, chrome, receiver, mock, tmp, args)
        cleaned[0] = True
        chrome = receiver = mock = None
        return 0 if report.ok else 1
    finally:
        for client in (page, popup, popup2, browser):
            if client:
                client.close()
        if not cleaned[0]:
            shutdown(report, chrome, receiver, mock, tmp, args)


def shutdown(report: Report, chrome, receiver, mock, tmp: Path, args) -> None:
    """Ukončí Chrome aj receiver a overí, že po behu nič neostalo."""
    if mock:
        mock.close()
    chrome_code = None
    if chrome:
        chrome.terminate()
        try:
            chrome.wait(timeout=20)
        except subprocess.TimeoutExpired:
            chrome.kill()
            chrome.wait(timeout=10)
        chrome_code = chrome.returncode
    receiver_code = None
    if receiver:
        receiver.terminate()
        try:
            receiver_code = receiver.wait(timeout=20)
        except subprocess.TimeoutExpired:
            receiver.kill()
            receiver_code = receiver.wait(timeout=10)
    leftover = [line for line in pgrep(f"user-data-dir={tmp / 'profile'}") if "pgrep" not in line]
    for line in leftover:
        os.kill(int(line.split(" ", 1)[0]), 9)
    report.check("Q: ukončenie bez zvyškov (Chrome, receiver, mock)",
                 chrome_code in (None, 0) and receiver_code in (None, 0) and not leftover,
                 f"Chrome exit {chrome_code}, receiver exit {receiver_code}, zostatky: {leftover or 'žiadne'}")
    if args.keep:
        report.note(f"dočasný adresár ponechaný: {tmp}")
    else:
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m surebet.bookmakers.bet365.e2e_capture",
                                     description="Offline E2E: reálne rozšírenie + receiver + externý CDP klient.")
    default = DEFAULT_CHROME if Path(DEFAULT_CHROME).exists() else \
        (shutil.which("chromium") or shutil.which("chromium-browser") or "chromium")
    parser.add_argument("--chrome", default=default, help="cesta k prehliadaču (predvolene macOS CfT, inak chromium)")
    parser.add_argument("--no-headless", "--headed", dest="headless", action="store_false",
                        help="bežné okno namiesto headless=new (server: Xvfb)")
    parser.add_argument("--keep", action="store_true", help="nechať dočasný profil, certifikát a logy")
    args = parser.parse_args(argv)
    report = Report()
    tmp = Path(tempfile.mkdtemp(prefix="bet365-e2e-"))
    started = time.time()
    report.note(f"Chrome: {args.chrome} ({'headless=new' if args.headless else 'okno/Xvfb'}), W={REPO}")
    try:
        code = run(args, report, tmp)
    except KeyboardInterrupt:
        code = 130
    except Exception as error:                      # harness nesmie spadnúť bez súhrnu
        code = 1
        report.check("harness dobehol bez výnimky", False, f"{type(error).__name__}: {error}")
    print(report.table())
    print(f"\ncesty: {HERE / 'e2e_capture.py'} | dočasný adresár: {'ponechaný' if args.keep else 'zmazaný'} {tmp}")
    print(f"trvanie: {time.time() - started:.1f} s | {'VŠETKO OK' if report.ok else 'CHYBY'}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
