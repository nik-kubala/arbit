"""Napodobenina Tipsportu (LIVE + športová ponuka) zo zaznamenaných fixtures – len na testy.

python -m surebet.tipsport_feed.devmock [--port 8790] [--speed 10] [--ping 2]

Neobsahuje nič z Tipsportu okrem očistených fixtures a nekomunikuje s Tipsportom.

LIVE: server má jednu časovú os ako skutočný server: udalosti z updates_tezt.jsonl (potom syntetické
LE/LMEG s rastúcou verziou) aplikuje na svoj stav, REST vždy vráti aktuálny stav s verziou a WebSocketom
rozosiela rámce 42/<namespace>,[udalosť, payload]. Stránka /live sa správa ako klient Tipsportu: súbežne
stiahne REST a otvorí WebSocket, po výpadku sa znova pripojí bez nového REST.

PRE-MATCH: stránky /kurzy a /kurzy/hadzana-20 stiahnu športový strom, TOP zápasy a ponuku (POST
/rest/offer/v2/offer?limit=75 s verejnými filtrami typu a id); stránka /kurzy/zapas/.../<id> (aj
s podpohľadom, napr. /co-sa-tipuje) stiahne detail zápasu GET /rest/offer/v3/matches/<id> a sprievodné
štatistiky. Telá ponúk číta
z surebet/tipsport_feed/fixtures/prematch (sanitizované balíkom parsera). Stránky posielajú aj vedome
nepovolené požiadavky (tikety, neznáme REST, komunitné štatistiky) a neznáme WS rámce, aby test dokázal,
že ich rozšírenie nepreposiela. Žiadne predzápasové zmeny kurzov WebSocketom nie sú pozorované ani
napodobnené – iba statické REST snímky po načítaní stránky.

Testovacie prepínače odberu na stránke /kurzy: ``MockTipsport.sport_mid_mode`` = ``join`` (predvolené),
``none`` (bez MID connect a JOIN_ROOM ODDS) alebo ``leave`` (JOIN_ROOM ODDS a hneď počas prípravy
skutočný LEAVE_ROOM ODDS, ešte pred športovým oknom). ``update_prematch(..., availability={opp_id: bool})`` posiela syntetické explicitné
príznaky ``active`` v UO a v detaili; je to iba test prenosu doručeného poľa, nie tvrdenie o reálnej
Tipsport schéme dostupnosti.

Scenáre: GET /control/drop?stream=LMEG (najbližšia verzia sa klientom nepošle), /control/close
(server zavrie WebSockety), /control/silence?seconds=N (žiadne rámce ani pingy), /control/reload
(stránka sa obnoví), /control/state. Stránky podporujú ?delay=ms (oneskorenie štartu),
?then=cesta&then_delay=ms (samovoľná navigácia), list ?slow_offer_scope=<id> (oneskorená ponuka cez
keepalive, ktorá prežije navigáciu) a detail ?slow_detail=1 (oneskorený detail cez keepalive).
Voliteľný prirodzený režim ``MockTipsport(natural_sport=True)`` obsluhuje športovú adresu bez parametrov
(adresa z natívneho katalógu, napr. /kurzy/hadzana-20): stránka si sama vyžiada svoju ponuku a neposiela
umelý mock-denied. ``/control/deny-detail?on=1`` nechá detail REST odpovedať HTTP 403 (izolovaný scenár).

Automatický LIVE experiment (e2e_auto_live.py): stránky ``/live`` a ``/live/zapas/…`` sa správajú ako
natívny klient – hlavný prehľad odoberá MID testovacieho zápasu (``live_mid_mode`` join/none/leave) a
voliteľne skúša nesledovaný mock-denied endpoint (``live_denied_probe``; automatický beh si umelé
odmietnutia vypne). ``queue_live_flags`` mení príznaky zápasu vo verzii časovej osi (koniec zápasu),
``live_uo`` posiela skutočný UO rámec klientom s odobraným MID/ODDS a ``live_detail_override``
deterministicky mení kontrolné LM telo. Všetko je iba lokálna napodobenina, nie dôkaz o Tipsporte.

LMJPID LM rámce (``live_lm``, ``live_lm_patch``, ``live_lm_unknown``,
``live_lm_disconnect``, ``wait_lmjpid``, ``live_lmjpid_overview``) sú **syntetické** rámce
``42/LMJPID<id>sk,["LM", {"patch": […], "version": N}]`` podľa natívneho záznamu v zistení 47.
Ich obsah je stále lokálny test, nie dôkaz skutočného odberu Tipsportu.
Prípady: verzované JSON-Patch aktualizácie všetkých trhov, chýbajúca aktualizácia a neznáma schéma
(``live_lm_unknown``), medzera vo verziách (voľba ``version``) a odhlásenie namespace
(``live_lm_disconnect``).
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
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from ..ingestion.transport.jsonpatch import apply_patch
from .source import RECORDED_DIR, RecordedTipsportSource
PREMATCH_DIR = Path(__file__).resolve().parent / "fixtures" / "prematch"
# Predzápasový odber športovej stránky /kurzy pre testy odberových dôkazov (join/none/leave).
# "leave" zruší skutočne odoslanú ODDS žiadosť ešte v príprave; bez závislosti od dĺžky prípravy testu.
_MID_SUBSCRIBE = {
    "join": 'ws.send("40/MID8424987sk,"); ws.send(\'42/MID8424987sk,["JOIN_ROOM",{"room":"ODDS"}]\'); ',
    "none": "",
    "leave": 'ws.send("40/MID8424987sk,"); ws.send(\'42/MID8424987sk,["JOIN_ROOM",{"room":"ODDS"}]\'); '
             'ws.send(\'42/MID8424987sk,["LEAVE_ROOM",{"room":"ODDS"}]\'); ',
}
# LIVE hlavný prehľad pre automatický experiment: natívna stránka /live odoberá MID testovacieho zápasu;
# "none" simuluje doložený negatívny odber (NO_SUBSCRIPTION), "leave" skutočné okamžité odhlásenie.
_LIVE_MID_SUBSCRIBE = {
    "join": 'ws.send("40/MID8736661sk,"); ws.send(\'42/MID8736661sk,["JOIN_ROOM",{"room":"ODDS"}]\'); ',
    "none": "",
    "leave": 'ws.send("40/MID8736661sk,"); ws.send(\'42/MID8736661sk,["JOIN_ROOM",{"room":"ODDS"}]\'); '
             'ws.send(\'42/MID8736661sk,["LEAVE_ROOM",{"room":"ODDS"}]\'); ',
}
# Nesledovaná sonda s HTTP 403 na stránkach /live*; automatický experiment si ju vypne (live_denied_probe).
_LIVE_DENIED_PROBE = 'await fetch("/rest/offer/v1/mock-denied").then((r) => r.status).catch(() => 0);'
# Prirodzený režim: adresa športu z natívneho katalógu -> rozsah ponuky SUPERSPORT (bez umelého mock-denied)
_NATURAL_SPORTS = {"/kurzy/hadzana-20": 20}
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
NAMESPACES = {"LE": "LEIsk", "LMEG": "LMEGIsk"}

PAGE = """<!doctype html><meta charset="utf-8"><title>Mock Tipsport LIVE</title>
<h1>Mock Tipsport LIVE</h1><p id="v">načítavam…</p>
<script>
const P = new URLSearchParams(location.search);
async function loadRest() {
  const entities = fetch("/rest/offer/v1/live/in-play/entities").then((r) => r.json());
  const odds = fetch("/rest/offer/v1/live/in-play/event-groups/odds").then((r) => r.json());
  const e = await entities;
  __LIVE_INITIAL_SPA__
  const o = await odds;
  await fetch("/rest/offer/v1/live/event-groups/matches", {method: "POST",
    headers: {"Content-Type": "application/json"}, body: JSON.stringify({section: "IN_PLAY", filter: {}, order: "COMPETITION_SPORT"})});
  __LIVE_DENIED_PROBE__
  await fetch("/rest/ticket/v1/mock-unrelated", {headers: {"X-Mock-Token": "secret-should-not-leak"}});
  document.getElementById("v").textContent = "snapshot LE " + e.patches[0].version + ", LMEG " + o.patches[0].version;
}
function connect() {
  const ws = new WebSocket("ws://" + location.host + "/socket.io/?EIO=4&transport=websocket&mock_role=" + encodeURIComponent(P.get("socket_role") || "overview"));
  ws.onmessage = (ev) => {
    const d = ev.data;
    if (d === "2") ws.send("3");
    else if (d.startsWith("0{")) { ws.send("40/LEIsk,"); ws.send("40/LMEGIsk,"); __LIVE_MID_SUBSCRIBE__ws.send("40/Smock-session,"); __LIVE_LMJPID__ }
    else if (d.startsWith('42/Ctl,["RELOAD"')) location.reload();
    else if (d.startsWith('42/Ctl,["UNSUBSCRIBE"')) { ws.send("41/LEIsk,"); ws.send("41/LMEGIsk,"); }
  };
  ws.onclose = () => setTimeout(connect, 1000);
}
if (P.get("deny_ws")) { setTimeout(() => { const denied = new WebSocket("ws://" + location.host + "/socket.io/?EIO=4&transport=websocket&deny=1"); denied.onerror = () => {}; }, +(P.get("delay") || 300) + 500); }
setTimeout(() => { connect(); loadRest(); }, +(P.get("delay") || 1500));
</script>"""

LIST_PAGE = """<!doctype html><meta charset="utf-8"><title>Mock Tipsport kurzy</title>
<h1>Mock Tipsport kurzy</h1><p id="v">načítavam…</p>
<script>
const P = new URLSearchParams(location.search);
async function loadRest() {
  await fetch("/rest/offer/v6/sports").then((r) => r.json());
  await fetch("/rest/offer/v1/matches/top").then((r) => r.json());
  const offerId = P.get("offer") ? +P.get("offer") : __DEFAULT_OFFER__;
  if (offerId) await fetch("/rest/offer/v2/offer?limit=75", {method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({results: false, highlightAnyTime: false, limit: 75, order: "DATESTART",
      type: "SUPERSPORT", id: offerId,
      matchViewFilters: [], withLive: true})}).then((r) => r.json());
  if (P.get("slow_offer_scope")) await fetch("/rest/offer/v2/offer?limit=75&slow_offer=1", {method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({results: false, highlightAnyTime: false, limit: 75, order: "DATESTART",
      type: "COMPETITION", id: +P.get("slow_offer_scope"),
      matchViewFilters: [], withLive: true}), keepalive: true}).then((r) => r.json());
  if (P.get("clean") !== "1" && !__FORCE_CLEAN__) await fetch("/rest/offer/v1/mock-denied").then((r) => r.status).catch(() => 0);
  await fetch("/rest/ticket/v1/mock-unrelated", {headers: {"X-Mock-Token": "secret-should-not-leak"}});
  await fetch("/rest/unknown/v1/mock-private");
  document.getElementById("v").textContent = "ponuka načítaná";
}
function connect() {
  const ws = new WebSocket("ws://" + location.host + "/socket.io/?EIO=4&transport=websocket&mock_role=" + encodeURIComponent(P.get("socket_role") || "list"));
  ws.onmessage = (ev) => {
    const d = ev.data;
    if (d === "2") ws.send("3");
    else if (d.startsWith("0{")) { __MID_SUBSCRIBE__ws.send("40/Smock-session,"); }
    else if (d.startsWith('42/Ctl,["RELOAD"')) location.reload();
  };
  ws.onclose = () => setTimeout(connect, 1000);
}
setTimeout(() => { connect(); loadRest(); }, +(P.get("delay") || 300));
if (P.get("then")) setTimeout(() => { location.href = P.get("then"); }, +(P.get("then_delay") || 600));
</script>"""

DETAIL_PAGE = r"""<!doctype html><meta charset="utf-8"><title>Mock Tipsport detail</title>
<h1>Mock Tipsport detail</h1><p id="v">načítaný detail</p>
<script>
const P = new URLSearchParams(location.search);
const matchId = (location.pathname.match(/^\/kurzy\/zapas\/[^/]+\/(\d+)(?:\/[^?]*)?$/) || [])[1];
async function loadRest() {
  await fetch("/rest/offer/v6/sports").then((r) => r.json());
  await fetch("/rest/offer/v1/matches/top").then((r) => r.json());
  await fetch("/rest/offer/v3/matches/" + matchId + (P.get("slow_detail") ? "?slow_detail=1" : ""),
    {keepalive: !!P.get("slow_detail")}).then((r) => r.json()).catch(() => ({}));
  await fetch("/rest/offer/v1/matches/" + matchId + "/prematch-stats").then((r) => r.json()).catch(() => ({}));
  await fetch("/rest/offer/v4/matches/" + matchId + "/community-stats").then((r) => r.json()).catch(() => ({}));
  if (P.get("denied")) await fetch("/rest/offer/v1/mock-denied").then((r) => r.status).catch(() => 0);
  await fetch("/rest/ticket/v1/mock-unrelated", {headers: {"X-Mock-Token": "secret-should-not-leak"}});
  await fetch("/rest/unknown/v1/mock-private");
  document.getElementById("v").textContent = "detail " + matchId + " načítaný";
}
function connect() {
  const ws = new WebSocket("ws://" + location.host + "/socket.io/?EIO=4&transport=websocket&mock_role=detail");
  ws.onmessage = (ev) => {
    const d = ev.data;
    if (d === "2") ws.send("3");
    else if (d.startsWith("0{")) {
      ws.send("40/MID" + matchId + "sk,");
      ws.send("42/MID" + matchId + "sk,[\"JOIN_ROOM\",{\"room\":\"ODDS\"}]");
      ws.send("40/Smock-session,");
    }
    else if (d.startsWith('42/Ctl,["RELOAD"')) location.reload();
  };
  ws.onclose = () => setTimeout(connect, 1000);
}
setTimeout(() => { connect(); loadRest(); }, +(P.get("delay") || 300));
if (P.get("then")) setTimeout(() => { location.href = P.get("then"); }, +(P.get("then_delay") || 600));
</script>"""

LIVE_DETAIL_PAGE = r"""<!doctype html><meta charset="utf-8"><title>Mock Tipsport LIVE detail</title>
<h1>Mock Tipsport LIVE detail</h1><p id="v">načítavam…</p>
<script>
const P = new URLSearchParams(location.search);
const matchId = (location.pathname.match(/^\/live\/zapas\/[^/]+\/(\d+)(?:\/[^?]*)?$/) || [])[1];
async function loadRest() {
  const [e, o] = await Promise.all([
    fetch("/rest/offer/v1/live/in-play/entities").then((r) => r.json()),
    fetch("/rest/offer/v1/live/in-play/event-groups/odds").then((r) => r.json())]);
  await fetch("/rest/offer/v1/live/event-groups/matches", {method: "POST",
    headers: {"Content-Type": "application/json"}, body: JSON.stringify({section: "IN_PLAY", filter: {}, order: "COMPETITION_SPORT"})});
  await fetch("/rest/offer/v3/live/matches/" + matchId + "/patches?withEventTables=true&ticketBuilderId=1").then((r) => r.json()).catch(() => ({}));
  __LIVE_DENIED_PROBE__
  await fetch("/rest/ticket/v1/mock-unrelated", {headers: {"X-Mock-Token": "secret-should-not-leak"}});
  document.getElementById("v").textContent = "live detail " + matchId + " načítaný (LE " + e.patches[0].version + ", LMEG " + o.patches[0].version + ")";
}
function connect() {
  const ws = new WebSocket("ws://" + location.host + "/socket.io/?EIO=4&transport=websocket&mock_role=" + encodeURIComponent(P.get("socket_role") || "detail"));
  ws.onmessage = (ev) => {
    const d = ev.data;
    if (d === "2") ws.send("3");
    else if (d.startsWith("0{")) {
      ws.send("40/LEIsk,"); ws.send("40/LMEGIsk,"); ws.send("40/Smock-session,");
      ws.send("40/MID" + matchId + "sk,"); ws.send("40/LMSID" + matchId + "sk,"); ws.send("40/LMJPID" + matchId + "sk,");
      ws.send("42/MID" + matchId + "sk,[\"JOIN_ROOM\",{\"room\":\"ODDS\"}]");
    }
    else if (d.startsWith('42/Ctl,["RELOAD"')) location.reload();
  };
  ws.onclose = () => setTimeout(connect, 1000);
}
if (P.get("deny_ws")) { setTimeout(() => { const denied = new WebSocket("ws://" + location.host + "/socket.io/?EIO=4&transport=websocket&deny=1"); denied.onerror = () => {}; }, +(P.get("delay") || 300) + 500); }
setTimeout(() => { connect(); loadRest(); }, +(P.get("delay") || 300));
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
    def __init__(self, conn: socket.socket, role: str = "live"):
        self.conn = conn
        self.lock = threading.Lock()
        self.alive = True
        self.subscribed = True
        self.namespaces = set()
        self.role = role
        self.rooms: set[tuple[str, str]] = set()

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

    def __init__(self, speed: float = 10.0, ping_interval: float = 2.0, synthetic_interval: float = 0.5,
                 natural_sport: bool = False):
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
        self.hits: dict[str, int] = {}
        self.slow_offer_served = 0
        self.slow_detail_served = 0
        self.slow_release = {"detail": threading.Event(), "offer": threading.Event()}
        self.patches_served = 0
        self.prematch_overrides: dict[int, float] = {}
        self.prematch_active_overrides: dict[int, bool] = {}   # syntetické prechody dostupnosti (nie reálna schéma UO)
        self.sport_mid_mode = "join"        # úvodný odber MID/ODDS na stránke /kurzy: join/none/leave
        self.natural_sport = natural_sport   # športové stránky bez umelého mock-denied a s prirodzenou ponukou z adresy
        self.deny_detail = False             # /control/deny-detail: detail REST odpovie HTTP 403
        self.deny_live_detail = False        # test: LM detail odpovie HTTP 403
        self.live_detail_invalid = False     # test: LM odpovie bez plnej hodnoty (len patch)
        self.live_mid_mode = "join"          # odber MID/ODDS na stránke /live: join/none/leave
        self.live_denied_probe = True        # stránky /live* skúšajú nesledovaný endpoint (HTTP 403)
        self.live_lmjpid_overview = False    # synteticky: stránka /live sa pripojí aj do LMJPID zápasu
        self.live_detail_override = None     # deterministické kontrolné zmeny LM tela (od E2E)
        self.live_initial_spa = False        # úvodné /live prejde počas rozčítaného LMEG na športovú URL
        self.live_flag_queue: list[dict] = []  # zmeny príznakov zápasu, vykoná ich časová os
        self.live_flags_applied = 0
        self._fixtures: dict[str, object] = {}
        self._fixture_lock = threading.Lock()
        self._started = threading.Event()

    def snapshot(self, stream: str) -> dict:
        with self.lock:
            return {"patches": [{"version": self.versions[stream], "value": copy.deepcopy(self.docs[stream])}]}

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
                with self.lock:
                    flags, self.live_flag_queue = list(self.live_flag_queue), []
                    patch = []
                    for item in flags:
                        index = next((i for i, m in enumerate(self.docs["LE"]["matches"])
                                      if m["id"] == item["match_id"]), None)
                        if index is None:
                            continue
                        if "ended" in item:
                            patch.append({"op": "replace", "path": f"/matches/{index}/ended", "value": item["ended"]})
                        if "not_started" in item:
                            patch.append({"op": "replace", "path": f"/matches/{index}/notStarted", "value": item["not_started"]})
                    if flags:
                        self.live_flags_applied += 1
                if not patch:                         # zmena príznakov má prednosť pred syntetickým skóre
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

    # ---------------------------------------------------------------- predzápasové fixtures
    def prematch_body(self, name: str):
        """Sanitizovaná športová fixture (parserov balík); chýbajúca len ak parser nedodal."""
        with self._fixture_lock:
            cached = self._fixtures.get(name)
        if cached is None:
            try:
                cached = json.loads((PREMATCH_DIR / name).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
            with self._fixture_lock:
                self._fixtures[name] = cached
        return copy.deepcopy(cached)

    def prematch_detail(self):
        body = self.prematch_body("match_detail_8424987.json")
        if body is None:
            return None
        with self.lock:
            overrides = dict(self.prematch_overrides)
            actives = dict(self.prematch_active_overrides)
        for table in body["match"]["eventTables"]:
            for box in table["boxes"]:
                for cell in box["cells"]:
                    if cell["id"] in overrides:
                        cell["odd"] = overrides[cell["id"]]
                    if cell["id"] in actives:
                        cell["active"] = actives[cell["id"]]
        return body

    def update_prematch(self, changes: dict[int, float], *, emit_ids: set[int], roles: set[str],
                        availability: dict[int, bool] | None = None) -> None:
        """Podnet testovacej napodobeniny; UO len prirodzene pripojeným mock miestnostiam.

        ``availability`` posiela syntetické explicitné príznaky ``active`` v UO; nie je to tvrdenie
        o reálnej schéme Tipsport UO, iba kontrola, že rozšírenie prenáša iba doručené pole.
        """
        namespace = "MID8424987sk"
        availability = availability or {}
        with self.lock:
            self.prematch_overrides.update(changes)
            self.prematch_active_overrides.update(availability)
            clients = [client for client in self.clients if client.alive and client.role in roles
                       and (namespace, "ODDS") in client.rooms]
        entries = []
        for opp_id in sorted(set(emit_ids) | set(availability)):
            entry: dict = {"oppId": opp_id}
            if opp_id in changes:
                entry["odd"] = changes[opp_id]
            if opp_id in availability:
                entry["active"] = availability[opp_id]
            entries.append(entry)
        frame = f"42/{namespace}," + json.dumps(["UO", entries])
        for client in clients:
            client.send(frame)

    def _lm_fixture(self) -> dict:
        """Kópia natívnej LM fixture detailu (bez ovplyvnenia počítadla REST podaní)."""
        with self._fixture_lock:
            cached = self._fixtures.get("live_detail_patches.json")
        if cached is None:
            cached = json.loads((RECORDED_DIR / "live_detail_patches.json").read_text(encoding="utf-8"))
            with self._fixture_lock:
                self._fixtures["live_detail_patches.json"] = cached
        return copy.deepcopy(cached)

    def live_patches(self):
        """LM detail testovacieho zápasu; druhé a ďalšie podanie nesie kontrolné zmeny pre drift.

        Ak test nastaví ``live_detail_override``, platí iba on (deterministické kontrolné telo).
        """
        with self.lock:
            self.patches_served += 1
            served = self.patches_served
            override = copy.deepcopy(self.live_detail_override)
        body = self._lm_fixture()
        if override is not None:
            self._apply_live_detail_override(body, override)
        elif served >= 3:
            for table in body["matchPatches"]["patches"][0]["value"]["eventTables"]:
                for box in table.get("boxes", []):
                    for cell in box.get("cells", []):
                        if cell.get("id") == 2767577023:
                            cell["odd"] = 1.10
                        elif cell.get("id") == 2768000001:
                            cell["odd"] = 1.70
        return body

    # ---------------------------------------------------------------- syntetické LMJPID LM rámce
    def _lm_cell_path(self, cell_id: int) -> str | None:
        """Cesta bunky v natívnom LM tele (pre JSON-Patch); hodnoty iba z fixture."""
        value = self._lm_fixture()["matchPatches"]["patches"][0]["value"]
        for table_index, table in enumerate(value["eventTables"]):
            for box_index, box in enumerate(table.get("boxes") or []):
                for cell_index, cell in enumerate(box.get("cells") or []):
                    if cell.get("id") == cell_id:
                        return f"/eventTables/{table_index}/boxes/{box_index}/cells/{cell_index}/odd"
        return None

    def lmjpid_clients(self, match_id: int = 8736661, roles: set[str] | None = None) -> list:
        """Pripojení mock klienti s LMJPID<match_id>sk; voliteľne len podľa mock rolí."""
        namespace = f"LMJPID{match_id}sk"
        with self.lock:
            return [client for client in self.clients if client.alive and namespace in client.namespaces
                    and (not roles or client.role in roles)]

    def wait_lmjpid(self, match_id: int = 8736661, timeout: float = 10.0, roles: set[str] | None = None) -> bool:
        """Počká, kým sa aspoň jeden klient prihlási do LMJPID<match_id>sk (testová pomôcka)."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.lmjpid_clients(match_id, roles):
                return True
            time.sleep(0.05)
        return False

    def live_lm(self, payload: dict, *, match_id: int = 8736661, roles: set[str] | None = None) -> int:
        """Pošle **syntetický** LMJPID LM rámec ``42/LMJPID<id>sk,["LM", payload]``.

        Obálka používa natívne pozorovaný tvar {patch, version}. Testový obsah nie je
        dôkazom skutočného odberu ani kontinuity Tipsportu.
        """
        frame = f"42/LMJPID{match_id}sk," + json.dumps(["LM", payload])
        delivered = 0
        for client in self.lmjpid_clients(match_id, roles):
            client.send(frame)
            delivered += 1
        return delivered


    def live_lm_patch(self, *, version: int, cells: dict[int, float] | None = None,
                      match_id: int = 8736661, roles: set[str] | None = None) -> int:
        """Syntetická verzovaná JSON-Patch aktualizácia buniek (medzera verzií je voľba ``version``)."""
        ops = []
        for cell_id, odd in (cells or {}).items():
            path = self._lm_cell_path(cell_id)
            if path is None:
                raise ValueError(f"bunka {cell_id} nie je v LM fixture")
            ops.append({"op": "replace", "path": path, "value": odd})
        return self.live_lm({"version": version, "patch": ops}, match_id=match_id, roles=roles)

    def live_lm_unknown(self, *, match_id: int = 8736661, roles: set[str] | None = None) -> int:
        """Syntetický neznámy obsah bez samopopisnej obálky (rozšírenie ho preposiela surovo)."""
        return self.live_lm({"unknown": [1, 2]}, match_id=match_id, roles=roles)

    def live_lm_disconnect(self, match_id: int = 8736661) -> int:
        """Syntetické serverové odhlásenie namespace LMJPID<id>sk (nie dôkaz o natívnom správaní)."""
        namespace = f"LMJPID{match_id}sk"
        delivered = 0
        for client in self.lmjpid_clients(match_id):
            client.send(f"41/{namespace},")
            client.namespaces.discard(namespace)
            delivered += 1
        return delivered

    @staticmethod
    def _apply_live_detail_override(body: dict, override: dict) -> None:
        """Kontrolné telo LM: ceny, explicitná dostupnosť, odstránené a pridané bunky (test topológie)."""
        if "version" in override:
            body["matchPatches"]["patches"][0]["version"] = override["version"]
        tables = body["matchPatches"]["patches"][0]["value"]["eventTables"]
        cells = {cell["id"]: cell for table in tables for box in table.get("boxes", [])
                 for cell in box.get("cells", [])}
        for cell_id, odd in (override.get("odds") or {}).items():
            if cell_id in cells:
                cells[cell_id]["odd"] = odd
        for cell_id, active in (override.get("active") or {}).items():
            if cell_id in cells:
                cells[cell_id]["active"] = active
        removed = set(override.get("remove") or [])
        if removed:
            for table in tables:
                for box in table.get("boxes", []):
                    box["cells"] = [cell for cell in box.get("cells", []) if cell.get("id") not in removed]
        for item in override.get("add") or []:
            table = next((t for t in tables if t.get("id") == item.get("table")), None)
            box = next((b for b in (table or {}).get("boxes", []) if b.get("id") == item.get("box")), None)
            if box is not None:
                box.setdefault("cells", []).append(copy.deepcopy(item["cell"]))

    def queue_live_flags(self, *, ended: bool | None = None, not_started: bool | None = None,
                         match_id: int = 8736661) -> None:
        """Zaradí zmenu príznakov LIVE zápasu; vykoná ju časová os vo svojej verzii (jeden zapisovateľ)."""
        item: dict = {"match_id": match_id}
        if ended is not None:
            item["ended"] = bool(ended)
        if not_started is not None:
            item["not_started"] = bool(not_started)
        with self.lock:
            self.live_flag_queue.append(item)

    def live_uo(self, entries: list[dict], *, match_id: int = 8736661,
                roles: set[str] | None = None) -> int:
        """Pošle skutočný UO rámec klientom s odobraným MID/ODDS; voliteľne len podľa mock rolí."""
        namespace = f"MID{match_id}sk"
        frame = f"42/{namespace}," + json.dumps(["UO", entries])
        with self.lock:
            clients = [client for client in self.clients if client.alive and namespace in client.namespaces
                       and (namespace, "ODDS") in client.rooms and (not roles or client.role in roles)]
        for client in clients:
            client.send(frame)
        return len(clients)

    def live_page_body(self, template: str) -> str:
        """Stránka /live* pre testy: prirodzený/vedome vypnutý odber MID a voliteľná 403 sonda."""
        body = template.replace("__LIVE_MID_SUBSCRIBE__",
                                _LIVE_MID_SUBSCRIBE.get(self.live_mid_mode, _LIVE_MID_SUBSCRIBE["join"]))
        body = body.replace("__LIVE_LMJPID__",
                            'ws.send("40/LMJPID8736661sk,"); ' if self.live_lmjpid_overview else "")
        body = body.replace("__LIVE_DENIED_PROBE__", _LIVE_DENIED_PROBE if self.live_denied_probe else "")
        return body.replace("__LIVE_INITIAL_SPA__", (
            'if (location.pathname === "/live" && !location.search) '
            '{ history.replaceState(null, "", "/live/futbal-16"); }'
        ) if self.live_initial_spa else "")

    def hit(self, path: str) -> None:
        with self.lock:
            self.hits[path] = self.hits.get(path, 0) + 1

    def offer_body(self, scope_type: str, scope_id: int):
        mapping = {("SUPERSPORT", 20): "offers/supersport_20.json",
                   ("COMPETITION", 6021): "offers/competition_6021.json",
                   ("COMPETITION", 9703): "offers/competition_9703.json"}
        name = mapping.get((scope_type, scope_id))
        return self.prematch_body(name) if name else None

    def state(self) -> dict:
        with self.lock:
            return {"versions": dict(self.versions), "clients": sum(c.alive for c in self.clients),
                    "emitted": self.emitted, "dropped": self.dropped, "hits": dict(self.hits),
                    "slow_offer_served": self.slow_offer_served, "slow_detail_served": self.slow_detail_served,
                    "patches_served": self.patches_served, "natural_sport": self.natural_sport,
                    "deny_detail": self.deny_detail, "deny_live_detail": self.deny_live_detail,
                    "live_detail_invalid": self.live_detail_invalid, "live_mid_mode": self.live_mid_mode,
                    "live_lmjpid_overview": self.live_lmjpid_overview,
                    "live_flags_applied": self.live_flags_applied,
                    "live_detail_override": self.live_detail_override is not None}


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

        def _page(self, body: str):
            data = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            return self.wfile.write(data)

        def _list_page(self, path: str):
            """Šablóna zoznamu: v prirodzenom režime si známa športová adresa sama vyžiada svoju ponuku
            a neposiela umelý mock-denied; staré správanie (placeholdery ``null``/``false``) ostáva.
            Neznáme cesty sa nesmú líšiť od pôvodného 404."""
            default_offer, force_clean = "null", "false"
            offer = _NATURAL_SPORTS.get(path) if mock.natural_sport else None
            if offer is not None:
                default_offer, force_clean = str(offer), "true"
            return self._page(LIST_PAGE.replace("__DEFAULT_OFFER__", default_offer)
                              .replace("__FORCE_CLEAN__", force_clean)
                              .replace("__MID_SUBSCRIBE__", _MID_SUBSCRIBE.get(mock.sport_mid_mode, _MID_SUBSCRIBE["join"])))

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            url = urlparse(self.path)
            if url.path.startswith("/rest/offer/v1/live/event-groups/matches"):
                return self._json(mock.catalog)
            if url.path == "/rest/offer/v2/offer":
                mock.hit(url.path)
                try:
                    scope = json.loads(raw.decode())
                except ValueError:
                    scope = {}
                body = mock.offer_body(scope.get("type"), scope.get("id"))
                if body is None:
                    return self._json({"error": "neznámy rozsah ponuky"}, 404)
                if parse_qs(url.query).get("slow_offer"):
                    if not mock.slow_release["offer"].wait(30):
                        return self._json({"error": "test neuvoľnil oneskorenú ponuku"}, 504)
                    mock.slow_offer_served += 1
                    body["mockMarker"] = "slow-offer-not-forwarded"
                return self._json(body)
            self._json({"error": "not found"}, 404)


        def do_GET(self):
            url = urlparse(self.path)
            q = parse_qs(url.query)
            if url.path == "/socket.io/":
                return self._websocket()
            if url.path in ("/live", "/live/futbal-16"):
                return self._page(mock.live_page_body(PAGE))
            if url.path.startswith("/live/zapas/"):
                return self._page(mock.live_page_body(LIVE_DETAIL_PAGE))
            if url.path in ("/kurzy", "/kurzy/hadzana-20"):
                return self._list_page(url.path)
            if url.path.startswith("/kurzy/zapas/"):
                return self._page(DETAIL_PAGE)
            if url.path == "/rest/offer/v6/sports":
                mock.hit(url.path)
                body = mock.prematch_body("sports_tree_snapshot.json")
                return self._json(body if body is not None else {"error": "chýba fixture"}, 200 if body is not None else 500)
            if url.path == "/rest/offer/v1/matches/top":
                mock.hit(url.path)
                body = mock.prematch_body("top_matches_context.json")
                return self._json(body if body is not None else {"error": "chýba fixture"}, 200 if body is not None else 500)
            if url.path == "/rest/offer/v3/matches/8424987":
                mock.hit(url.path)
                if mock.deny_detail:
                    return self._json({"error": "mock 403"}, 403)
                if q.get("slow_detail"):
                    if not mock.slow_release["detail"].wait(30):
                        return self._json({"error": "test neuvoľnil oneskorený detail"}, 504)
                    mock.slow_detail_served += 1
                body = mock.prematch_detail()
                return self._json(body if body is not None else {"error": "chýba fixture"}, 200 if body is not None else 500)
            if url.path.startswith("/rest/offer/v3/matches/") and url.path.removeprefix("/rest/offer/v3/matches/").isdigit():
                mock.hit(url.path)
                return self._json({"error": "neznámy zápas"}, 404)
            if url.path.startswith("/rest/offer/v3/live/matches/") and url.path.endswith("/patches"):
                mid = url.path[len("/rest/offer/v3/live/matches/"):-len("/patches")]
                mock.hit("live-patches")
                if mock.deny_live_detail:
                    return self._json({"error": "mock 403"}, 403)
                if mid != "8736661":
                    return self._json({"error": "neznámy zápas"}, 404)
                if mock.live_detail_invalid:   # odpoveď bez plnej hodnoty: engine ju nesmie prijať ako snímku
                    return self._json({"matchPatches": {"patches": [
                        {"version": 1, "patch": [{"op": "replace", "path": "/status", "value": "mock"}]}]}})
                return self._json(mock.live_patches())
            if url.path == "/rest/offer/v1/mock-denied":
                mock.hit(url.path)
                return self._json({"error": "mock 403"}, 403)
            if url.path == "/rest/offer/v1/live/in-play/entities":
                return self._json(mock.snapshot("LE"))
            if url.path == "/rest/offer/v1/live/in-play/event-groups/odds":
                if mock.live_initial_spa:
                    time.sleep(0.5)          # skutočná požiadavka začala ešte pred zmenou cesty
                return self._json(mock.snapshot("LMEG"))
            if url.path.endswith("/prematch-stats"):
                mock.hit("prematch-stats")
                return self._json({"eventStats": [], "marker": "prematch-stats-not-forwarded"})
            if url.path.endswith("/community-stats"):
                mock.hit("community-stats")
                return self._json({"community": "community-stats-not-forwarded"})
            if url.path == "/rest/unknown/v1/mock-private":
                mock.hit(url.path)
                return self._json({"private": "unknown-rest-not-forwarded"})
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
            if url.path == "/control/release-slow":
                gate = mock.slow_release.get(q.get("kind", [""])[0])
                if gate is None:
                    return self._json({"error": "neznáma odpoveď"}, 400)
                gate.set()
                return self._json(mock.state())
            if url.path == "/control/uo":
                mid = q.get("match", ["8736661"])[0]
                odd = float(q.get("odd", ["1.10"])[0])
                ns = f"MID{mid}sk"
                frame = f'42/{ns},' + json.dumps(["UO", [{"oppId": 2767577023, "odd": odd}]])
                with mock.lock:
                    clients = [c for c in mock.clients if c.alive and ns in c.namespaces]
                for c in clients:
                    c.send(frame)
                return self._json(mock.state())
            if url.path == "/control/deny-detail":
                mock.deny_detail = q.get("on", ["1"])[0] != "0"
                return self._json(mock.state())
            if url.path == "/control/state":
                return self._json(mock.state())
            self._json({"error": "not found"}, 404)

        def _websocket(self):
            if "deny=1" in self.path:
                self.wfile.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                self.wfile.flush()
                self.close_connection = True
                return
            key = self.headers.get("Sec-WebSocket-Key", "")
            accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()
            self.wfile.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                              f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
            self.wfile.flush()
            role = parse_qs(urlparse(self.path).query).get("mock_role", ["live"])[0]
            client = _Client(self.connection, role=role)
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
                    client.namespaces.add(ns)
                    client.send(f'40/{ns},{{"sid":"mock-ns-sid"}}')
                    if ns.startswith("S"):        # session namespace – rozšírenie ho nesmie preposlať
                        client.send(f'42/{ns},["MULTIBET_TICKET_UPDATED",{{"version":1,"value":{{"ticketBuilderId":1}}}}]')
                        client.send('42/B,["I","mock 1.0"]')
                    elif ns.startswith("MID"):   # predzápasový namespace – rámce sa nesmú preposielať
                        sender = client

                        def _probe(sender=sender, ns=ns):
                            time.sleep(0.3)
                            if ns != "MID8736661sk":
                                sender.send(f'42/{ns},["ODD",{{"version":1,"patch":[],"extra":"mid-odds-not-forwarded"}}]')
                            if ns == "MID8736661sk":
                                if mock.live_detail_override is not None:
                                    return  # deterministický automat nemiešaj s pevným T3 warmup driftom
                                updates = [{"oppId": 2767577023, "odd": 1.10}, {"oppId": 2768000001, "odd": 1.80}]
                            elif ns == "MID8424987sk":
                                body = mock.prematch_detail()
                                updates = [{"oppId": cell["id"], "odd": cell["odd"]}
                                           for table in body["match"]["eventTables"]
                                           for box in table["boxes"] for cell in box["cells"]
                                           if cell["id"] == 2766116577] if body else []
                            else:
                                updates = []
                            if (ns, "ODDS") in sender.rooms:
                                sender.send(f"42/{ns}," + json.dumps(["UO", updates]))

                        threading.Thread(target=_probe, daemon=True).start()
                    elif ns.startswith("LMSID"):  # skóre zápasu: v meracom režime sa preposiela LSCBE
                        sender = client

                        def _score(sender=sender, ns=ns):
                            time.sleep(0.2)
                            sender.send(f'42/{ns},' + json.dumps(["LSCBE", {"scoreOffer": "0:0", "statusOffer": "2. set"}]))

                        threading.Thread(target=_score, daemon=True).start()
                elif text.startswith("42/") and "," in text:
                    namespace, raw = text[3:].split(",", 1)
                    try:
                        event, payload = json.loads(raw)
                    except (ValueError, TypeError):
                        continue
                    if event in ("JOIN_ROOM", "LEAVE_ROOM") and isinstance(payload, dict) \
                            and payload.get("room") == "ODDS":
                        if event == "JOIN_ROOM":
                            client.rooms.add((namespace, "ODDS"))
                        else:
                            client.rooms.discard((namespace, "ODDS"))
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
    print(f"Mock Tipsport LIVE+PRE-MATCH: http://127.0.0.1:{args.port}/live http://127.0.0.1:{args.port}/kurzy")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
