"""E2E test CDP cesty: brána `surebet.cdp_gateway` + zberače `tools/bet365-cdp/main.mjs` + mock stávkoviek na localhost.

Všetko beží OFFLINE: Chrome dostane `--host-resolver-rules="MAP * 127.0.0.1:<mockport>, EXCLUDE localhost"`,
takže každé meno (nike.sk, doxxbet.sk, sport.synottip.sk, ...) sa prekladá na localhost mock – do internetu
neodíde ani jedna požiadavka. Mock odpovedá zaznamenanými fixtures z balíkov, kde sú, inak synteticky.
Samoobslužné kontroly: každá stránka prijala položky a vyváža zápasy s cenami; nikto iný sa neozval
(`unrouted`); po 403 na jednej stránke brána staví stránku a zberač do nej prestane chodiť.

Spustenie: `venv/bin/python -m surebet.cdp_gateway.e2e [--sites nike,doxxbet,synottip] [--chrome PATH] [--keep]`
"""
from __future__ import annotations

import argparse
import base64
import datetime
import gzip
import json
import os
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

REPO = Path(__file__).resolve().parents[2]
DEFAULT_CHROME = ("/Users/nkubala/.agent-browser/browsers/chrome-149.0.7827.54/"
                  "Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing")
ALL_SITES = ("nike", "doxxbet", "synottip", "tipsport", "stake")
SITE_HOSTS = {"nike": "www.nike.sk", "doxxbet": "www.doxxbet.sk", "synottip": "sport.synottip.sk",
              "tipsport": "www.tipsport.sk", "stake": "stake.com"}
AUX_HOSTS = {"chance": "www.chance.sk"}          # druhý kanál Tipsportu (nie je samostatná stránka)
# Služby samotného Chrome (GAIA/checkin, DNS-over-HTTPS sondy Debian Chromia): aj tie sa prekladajú na mock
# (MAP * ...), nie do internetu.
BROWSER_NOISE = {"accounts.google.com", "android.clients.google.com", "clients2.google.com",
                 "clients4.google.com", "content-autofill.googleapis.com", "update.googleapis.com",
                 "optimizationguide-pa.googleapis.com", "safebrowsing.googleapis.com", "www.googleapis.com",
                 "chrome.cloudflare-dns.com", "dns.google"}
TOKEN = "e2e-ingest-token"
WAIT_SITES_SEC = 120.0
WAIT_DENIED_SEC = 40.0
QUIET_SEC = 10.0


# --------------------------------------------------------------------------- pomocné

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http_json(url: str, timeout: float = 3.0, headers: dict | None = None, body: dict | None = None):
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    ctx = ssl._create_unverified_context() if url.startswith("https:") else None
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        return json.loads(r.read().decode("utf-8"))


def _wait_port(port: int, deadline: float, name: str) -> None:
    started = time.time()
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.2)
    raise SystemExit(f"{name}: port {port} sa neotvoril do {time.time() - started:.0f} s")


def _gz(path: Path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def _plain(path: Path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


class Fixtures:
    """Odpovede pre mock: zaznamenané fixtures balíkov, kde sú; syntetické telá odvodené z nich inak."""

    def __init__(self, repo: Path):
        self.note: list[str] = []
        self.nike_list = self.nike_detail = self.doxx_list = self.doxx_detail = None
        self.syn_events: dict[str, dict] = {}
        self.syn_detail = None
        self.tp_list = self.tp_detail = None
        self.stake: dict[tuple[str, str], dict[str, dict]] = {}
        self._load_nike(repo)
        self._load_doxxbet(repo)
        self._load_synottip(repo)
        self._load_tipsport(repo)
        self._load_stake(repo)

    def _load_nike(self, repo: Path) -> None:
        p = repo / "surebet/bookmakers/nike/fixtures/prematch.json.gz"
        if not p.exists():
            self.note.append("nike: chýba fixtures/prematch.json.gz")
            return
        d = _gz(p)
        details = [x for x in d.get("details") or [] if isinstance(x, dict)]
        # zoznam sa skladá z detailov (HAR záznam zoznamu v fixture nie je): tie isté trhy, ktoré zberač číta
        events, bets, markets = [], [], []
        # PREMATCH scenár musí aj po dátume záznamu naplánovať skutočné detaily.
        kickoff = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=2)).isoformat()
        for det in details:
            for event in det.get("sportEvents") or []:
                event["expiration"] = kickoff
            for bet in det.get("bets") or []:
                if "expirationTime" in bet:
                    bet["expirationTime"] = kickoff
            events += det.get("sportEvents") or []
            bets += det.get("bets") or []
            markets += det.get("markets") or []
        self.nike_list = {"hasMoreBets": False, "maxBoxOrder": "", "boxes": [], "sportEvents": events,
                          "bets": bets, "markets": markets}
        # Syntetický výrez katalógu `init-data/portal` v tvare reálneho záznamu (menu.items[] koreňových športov):
        # dve menu = zberač prejde objav katalógu aj rotáciu, prázdne menu vráti prázdnu stranu (nike_page).
        self.nike_catalogue = {"menu": {"items": [{"slug": "/futbal", "sportId": 1, "items": []},
                                                   {"slug": "/hokej", "sportId": 3, "items": []}]}}
        self.nike_detail = {str((det.get("sportEvents") or [{}])[0].get("sportEventId")): det for det in details}
        self.note.append(f"nike: fixtures prematch.json.gz ({len(events)} zápasov, {len(bets)} stávok v zozname)")

    def _load_doxxbet(self, repo: Path) -> None:
        d = repo / "surebet/bookmakers/doxxbet/fixtures"
        for name, attr in (("offers-prematch.json.gz", "doxx_list"), ("detail-hockey.json.gz", "doxx_detail")):
            p = d / name
            if not p.exists():
                self.note.append(f"doxxbet: chýba fixtures/{name}")
                continue
            body = _gz(p)
            setattr(self, attr, body[0]["data"] if isinstance(body, list) else body)
        if self.doxx_list:
            # Záznam je zo 17. 11.: celé dni posunu (čas dňa a poradie ostávajú), inak by už všetko „začalo“.
            rows = self.doxx_list.get("EventChanceTypes") or []
            parse = datetime.datetime.fromisoformat
            starts = [parse(r["EventDate"]) for r in rows if r.get("EventDate")]
            days = max(0, (datetime.datetime.now() - min(starts)).days + 1) if starts else 0
            for r in rows:
                if r.get("EventDate"):
                    r["EventDate"] = (parse(r["EventDate"]) + datetime.timedelta(days=days)).isoformat()
            self.note.append(f"doxxbet: fixtures offers-prematch.json.gz ({len(rows)} udalostí), začiatky posunuté o {days} dní")

    def _load_synottip(self, repo: Path) -> None:
        events = {}
        for p in sorted((repo / "surebet/bookmakers/tipos/fixtures").glob("events_*.json.gz")):
            body = _gz(p)
            cat = str((body.get("body") or {}).get("CategoryID") or "")
            events[cat] = body.get("response")
        p = repo / "surebet/bookmakers/synottip/fixtures/prematch_ext_3925289.json.gz"
        detail = _gz(p).get("response") if p.exists() else None
        # Záznamy sú z novembra 2026: balík zápasy začaté 6 h pred posledným capture oreže, preto sa všetky
        # začiatky (protobuf Event.Date v ms) posunú rovnakým krokom tak, aby najskorší bol o deň v budúcnosti.
        starts: list[int] = []
        for rv, msg in [(r, "Events") for r in events.values()] + [(detail, "Ext")]:
            _syn_shift(rv, msg, lambda v: starts.append(v) or v)
        delta = int((time.time() + 86400) * 1000) - min(starts) if starts else 0
        self.syn_events = {c: _syn_shift(r, "Events", lambda v: v + delta) for c, r in events.items()}
        self.syn_detail = _syn_shift(detail, "Ext", lambda v: v + delta)
        self.note.append(f"synottip: zoznam z tipos fixtures/events_*.json.gz ({len(self.syn_events)} kategórií)"
                         + (", detail z synottip prematch_ext_3925289.json.gz" if self.syn_detail else "")
                         + f", začiatky posunuté o {delta / 86400000:.1f} dňa")

    def _load_tipsport(self, repo: Path) -> None:
        d = repo / "surebet/tipsport_feed/fixtures/prematch"
        offers = sorted((d / "offers").glob("competition_*.json")) if (d / "offers").is_dir() else []
        if offers:
            self.tp_list = _plain(offers[0])
            self.note.append(f"tipsport: zoznam z tipsport_feed fixtures/prematch/offers/{offers[0].name}")
        p = d / "match_detail_8424987.json"
        if p.exists():
            self.tp_detail = _plain(p)
            self.note.append("tipsport: detail z tipsport_feed fixtures/prematch/match_detail_8424987.json")


    def nike_page(self, menu: str):
        """Zoznam pre jedno menu. Fixture obsahuje len futbalové zápasy: iné menu (tenis/hokej/volejbal) vráti
        prázdnu stranu – inak by tie isté zápasy prešli pod posledným menu a Niké by mali šport hokej/tenis."""
        if not self.nike_list:
            return None
        if menu and menu not in ("%2Ffutbal", "/futbal"):
            return {"hasMoreBets": False, "maxBoxOrder": "", "boxes": [], "sportEvents": [], "bets": [], "markets": []}
        return self.nike_list

    def _load_stake(self, repo: Path) -> None:
        """Natívne polia syntetickej ponuky; začiatky posunieme pred hodiny testu."""
        p = repo / "surebet/bookmakers/stake/fixtures/prematch.json"
        if not p.exists():
            self.note.append("stake: chýba fixtures/prematch.json")
            return
        data = _plain(p)
        for item in data.get("items") or []:
            d = item.get("data") or {}
            key = (str(d.get("sport") or ""), str(d.get("path") or ""))
            for f in d.get("fx") or []:
                # Detail jednej skupiny nenahrádza celý turnajový fixture.
                rows = self.stake.setdefault(key, {})
                if d.get("detail") and f["slug"] in rows:
                    continue
                f["data"]["startTime"] = datetime.datetime.fromtimestamp(
                    time.time() + 7200, datetime.timezone.utc).isoformat()
                rows[f["slug"]] = f
        self.note.append(f"stake: fixtures prematch.json ({len(self.stake)} turnajov, "
                         f"{sum(len(r) for r in self.stake.values())} zápasov)")


PAGE = ("<!doctype html><html><head><meta charset=\"utf-8\"><title>{host}</title></head><body>"
        "<h1>{host}</h1><div id=\"app\">e2e mock</div>{script}</body></html>")


class MockHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: "MockServer"

    def log_message(self, *a):          # výpis mocku nikto nechce
        pass

    def do_GET(self):
        self._serve("GET", b"")

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        self._serve("POST", self.rfile.read(n) if n else b"")

    def _serve(self, method: str, body: bytes) -> None:
        host = (self.headers.get("Host") or "").split(":")[0].lower()
        url = urlparse(self.path)
        if host in ("127.0.0.1", "localhost"):
            return self._control(url)
        self.server.note(host, method, url.path)
        if host in self.server.denied:
            return self._send(403, b"e2e: 403", "text/plain")
        if host == SITE_HOSTS["nike"] and url.path.startswith("/api-gw/"):
            with self.server.lock:
                pause, self.server.nike_pause_once = self.server.nike_pause_once, False
            if pause:
                return self._send(503, b"temporary", "text/plain", {"Retry-After": "15"})
        if host == SITE_HOSTS["tipsport"]:
            # Tvar produkcie 6.12.2026: relácia vzniká dokumentom /kurzy, REST bez nej vracia 401.
            if url.path == "/kurzy":
                return self._send(200, PAGE.format(host=host, script=""), "text/html",
                                  {"Set-Cookie": "JSESSIONID=e2e-session; Path=/; Secure; HttpOnly"})
            if url.path.startswith("/rest/") and "JSESSIONID=e2e-session" not in (self.headers.get("Cookie") or ""):
                return self._send(401, {"statusCode": 401, "errorCode": "SESSION_DOES_NOT_EXIST"}, "application/json")
        status, ctype, payload = self.server.route(host, method, url.path, url.query, body)
        self._send(status, payload, ctype)

    def _control(self, url) -> None:
        q = parse_qs(url.query)
        if url.path == "/_mock/state":
            return self._send(200, json.dumps(self.server.snapshot()).encode(), "application/json")
        if url.path == "/_mock/deny":
            host = (q.get("host") or [""])[0].lower()
            with self.server.lock:
                self.server.denied.add(host)
            return self._send(200, json.dumps({"denied": sorted(self.server.denied)}).encode(), "application/json")
        return self._send(404, b"{}", "application/json")

    def _send(self, status: int, payload: bytes, ctype: str, headers: dict | None = None) -> None:
        if isinstance(payload, (dict, list)):
            payload, ctype = json.dumps(payload).encode(), "application/json"
        elif isinstance(payload, str):
            payload, ctype = payload.encode(), ctype or "text/html"
        self.send_response(status)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith("text/") or "json" in ctype else ""))
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(payload)


class MockServer(ThreadingHTTPServer):
    """Mock všetkých stávkoviek na jednom porte (Chrome prekladá každé meno na 127.0.0.1:<port>)."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, fx: Fixtures, expected: set[str]):
        super().__init__(addr, MockHandler)
        self.fx, self.expected = fx, set(expected)
        self.lock = threading.Lock()
        self.hits: list[tuple[float, str, str, str]] = []
        self.denied: set[str] = set()
        self.nike_pause_once = False
        self.unexpected: set[str] = set()

    def note(self, host: str, method: str, path: str) -> None:
        with self.lock:
            self.hits.append((time.time(), host, method, path))
            if host not in self.expected:
                self.unexpected.add(host)

    def paths_for(self, host: str) -> list[str]:
        with self.lock:
            return [p for _t, h, _m, p in self.hits if h == host]

    def snapshot(self) -> dict:
        with self.lock:
            per: dict[str, int] = {}
            for _t, h, _m, _p in self.hits:
                per[h] = per.get(h, 0) + 1
            return {"hits": per, "unexpected": sorted(self.unexpected), "denied": sorted(self.denied)}

    # ------------------------------------------------------------------ odpovede
    def route(self, host: str, method: str, path: str, query: str, body: bytes):
        fx = self.fx
        if host.endswith("nike.sk"):
            if path.startswith("/api-gw/nikeone/v1/boxes/extended/sport-event-id"):
                sid = (parse_qs(query).get("sportEventId") or [""])[0]
                det = (fx.nike_detail or {}).get(str(sid))
                return (200, "application/json", det) if det else (404, "application/json", {"error": "no_fixture"})
            if path.startswith("/api-gw/nikeone/v1/init-data/portal"):
                cat = getattr(fx, "nike_catalogue", None)
                return (200, "application/json", cat) if cat else (404, "application/json", {})
            if path.startswith("/api-gw/nikeone/v1/boxes/search/portal"):
                menu = (parse_qs(query).get("menu") or [""])[0]
                page = fx.nike_page(menu)
                return (200, "application/json", page) if page else (404, "application/json", {})
            return (200, "text/html", PAGE.format(host=host, script=""))
        if host.endswith("doxxbet.sk"):
            if path.endswith("/offer/GetOfferList"):
                return (200, "application/json", fx.doxx_list) if fx.doxx_list else (404, "application/json", {})
            if path.endswith("/offer/GetOfferEventDetail"):
                return (200, "application/json", fx.doxx_detail) if fx.doxx_detail else (404, "application/json", {})
            return (200, "text/html", PAGE.format(host=host, script=""))
        if host.endswith("synottip.sk") or host.endswith("etipos.sk"):
            if path == "/WebServices/ApiSession/SportsBettingSessionService.svc/GetLiveInitData":
                return (200, "application/json", {"Result": 1, "Token": "E2EMOCKTOKEN0123456789"})
            if path.endswith("GetWebStandardEvents"):
                cat = ""
                try:
                    cat = str((json.loads(body or b"{}") or {}).get("CategoryID") or "")
                except ValueError:
                    pass
                rv = (fx.syn_events.get(cat)
                      or (fx.syn_events.get("28") if fx.syn_events else None))
                return (200, "application/json", rv) if rv else (404, "application/json", {})
            if path.endswith("GetWebStandardEventExt"):
                return (200, "application/json", fx.syn_detail) if fx.syn_detail else (404, "application/json", {})
            if path.endswith("GetWebStandardCategories"):
                # SYNTETICKÝ katalóg (schéma app.min.js): športy = kategórie zoznamov z fixtures, každý s jednou podkategóriou
                return (200, "application/json", {"Result": 1, "ReturnValue": _syn_catalogue(sorted(fx.syn_events))})
            return (200, "text/html", PAGE.format(host=host, script=""))
        if host.endswith("tipsport.sk") or host.endswith("chance.sk"):
            if path.startswith("/rest/offer/v2/offer"):
                return (200, "application/json", _tipsport_body(fx.tp_list)) if fx.tp_list else (404, "application/json", {})
            if path.startswith("/rest/offer/v3/offer"):
                # Bulk pohľad (matchViewFilters): reálny živý tvar nie je zaznamenaný – SYNTETICKY sa vráti zoznam
                # zo záznamu v tvare odpovede archívneho zberača (tabs[].matchView + offerCompetitionAnnuals), len pre
                # pohľad, ktorého riadky záznam naozaj nesie (prvá záložka katalógu); ostatné pohľady sú prázdne.
                # Overuje to cestu zberač → brána → export.
                try:
                    view = (json.loads(body or b"{}").get("matchViewFilters") or [{}])[0].get("matchView")
                except (ValueError, AttributeError, IndexError):
                    view = None
                out = _tipsport_body(fx.tp_list) if fx.tp_list else None
                first = [((ss.get("tabs") or [{}])[0].get("matchView")) for ss in (out or {}).get("offerSuperSports") or []]
                if not view or view not in first:
                    return (200, "application/json", {"offerSuperSports": []})
                for ss in out.get("offerSuperSports") or []:
                    tabs = ss.get("tabs") or [{}]
                    ss["tabs"] = [{"matchView": view, "offerCompetitionAnnuals": tabs[0].get("offerCompetitionAnnuals") or []}]
                return (200, "application/json", out)
            if path.startswith("/rest/offer/v3/matches/"):
                mid = path.rsplit("/", 1)[-1].split("?")[0]
                det = _tipsport_body(fx.tp_detail, mid)
                return (200, "application/json", det) if det else (404, "application/json", {})
            return (200, "text/html", PAGE.format(host=host, script=""))
        if host.endswith("stake.com"):
            if path.startswith("/_api/v1/graphql"):
                return (200, "application/json", _stake_answer(body, fx.stake))
            if path == "/sports/home":
                # Pri vypnutých skriptoch sa žiadny z troch fetchov nesmie dostať k mocku.
                script = "<script>setTimeout(()=>[1,2,3].forEach(i=>fetch('/background/'+i)),8200)</script>"
                return (200, "text/html", PAGE.format(host=host, script=script))
            return (200, "text/plain", "ok")
        return (404, "text/html", PAGE.format(host=host, script=""))


def _pb_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        byte, n = n & 0x7F, n >> 7
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _pb_rewrite(b: bytes, msg: str, fn) -> bytes:
    """Prepíše protobuf podľa schémy Tipos/Synottip: `fn` dostane každé `Timestamp.Value` (začiatok zápasu
    v ms) a vráti novú hodnotu; ostatné polia sa kopírujú bajt po bajte, dĺžky podsprávy sa prepočítajú."""
    from ..bookmakers.tipos.api import _SCHEMA, _varint
    schema, out, pos = _SCHEMA[msg], bytearray(), 0
    while pos < len(b):
        start = pos
        key, pos = _varint(b, pos)
        field, wire = key >> 3, key & 7
        sub = (schema.get(field) or (None, None))[1]
        if wire == 0:
            value, pos = _varint(b, pos)
            if msg == "Timestamp" and field == 1:
                out += _pb_varint(key) + _pb_varint(fn(value))
                continue
        elif wire == 2:
            size, pos = _varint(b, pos)
            if sub not in (None, "s"):
                inner = _pb_rewrite(b[pos:pos + size], sub, fn)
                out += _pb_varint(key) + _pb_varint(len(inner)) + inner
                pos += size
                continue
            pos += size
        elif wire in (1, 5):
            pos += 8 if wire == 1 else 4
        else:
            raise ValueError(f"protobuf: neznámy typ poľa {wire}")
        out += b[start:pos]
    return bytes(out)


def _syn_shift(resp, msg: str, fn):
    """Obálka `{ReturnValue: base64 protobuf, ...}` s prepísanými začiatkami zápasov (pozri `_pb_rewrite`)."""
    if not isinstance(resp, dict) or not resp.get("ReturnValue"):
        return resp
    raw = _pb_rewrite(base64.b64decode(resp["ReturnValue"]), msg, fn)
    return {**resp, "ReturnValue": base64.b64encode(raw).decode("ascii")}


def _syn_catalogue(cats: list[str]) -> str:
    """Base64 `GetWebStandardCategoriesResponse`: pole 1 -> pole 1* {Base{Id, Name}, podkategória pole 4}."""
    def pb(field: int, payload: bytes) -> bytes:
        n, size = len(payload), b""
        while True:
            size += bytes([(n & 127) | (128 if n > 127 else 0)])
            n >>= 7
            if not n:
                break
        return bytes([field * 8 + 2]) + size + payload
    sports = b"".join(pb(1, pb(1, pb(1, c.encode()) + pb(2, b"S" + c.encode())) + pb(4, pb(1, pb(1, b"x" + c.encode()))))
                      for c in cats)
    return base64.b64encode(pb(1, sports)).decode("ascii")



def _tipsport_body(body, mid: str | None = None):
    """Záznamy Tipsportu sú z novembra 2026: začiatky treba posunúť do budúcnosti, inak balík staré zápasy
    oreže (`_prune`) a nič nevyvezie. Pri detaile sa prepíše aj `match.id`, aby telo patrilo zápasu z URL
    (balík kontroluje zhodu; druhý kanál Chance na tom istom zápase si to kontroluje tiež)."""
    if not body:
        return body
    out = json.loads(json.dumps(body))
    when = time.strftime("%Y-%m-%dT%H:%M:%S.000+00:00", time.gmtime(time.time() + 2 * 86400))

    def fix(match):
        if isinstance(match, dict) and match.get("dateClosed"):
            match["dateClosed"] = when
            match["inLive"] = False         # záznam detailu je z LIVE; PREMATCH overenie živý zápas nepotvrdí

    match = out.get("match")
    if isinstance(match, dict):
        fix(match)
        if mid and str(mid).isdigit():
            match["id"] = int(mid)
    for ss in out.get("offerSuperSports") or []:
        for tab in list(ss.get("tabs") or []) + list(ss.get("hiddenTabs") or []):
            for ca in (tab or {}).get("offerCompetitionAnnuals") or []:
                for m in ca.get("matches") or []:
                    fix(m)
    return out


def _stake_answer(body: bytes, stake: dict) -> dict:
    """Offline model len skutočne používaných operácií; neznámy dotaz je chyba."""
    try:
        q = json.loads(body or b"{}")
    except ValueError:
        q = {}
    query, var = str(q.get("query") or ""), (q.get("variables") or {})
    sport = str(var.get("sport") or "")
    offset = int(var.get("offset") or 0)
    if "sportList(" in query:
        return {"data": {"sportList": []}}
    if "slugSport(" in query:
        tours = []
        for (sp, path), rows in sorted(stake.items()):
            if sp == sport:
                cat, _, tour = path.partition("/")
                tours.append({"id": path, "slug": tour, "name": tour, "category": {"name": cat, "slug": cat},
                              "fixtureCount": len(rows)})
        return {"data": {"slugSport": {"tournamentList": tours[offset:offset + 300]}}}
    if "slugFixture(" in query:
        row = next((r[var["f"]] for r in stake.values() if var.get("f") in r), None)
        return {"data": {"slugFixture": row}}
    if "slugTournament(" in query:
        rows = stake.get((sport, f"{var.get('category')}/{var.get('tournament')}"), {})
        return {"data": {"slugTournament": {"fixtureList": list(rows.values())[offset:offset + 50]}}}
    return {"errors": [{"message": "unknown mock query"}]}


# --------------------------------------------------------------------------- procesy

def _start_mock(port: int, fx: Fixtures, expected: set[str]) -> MockServer:
    srv = MockServer(("127.0.0.1", port), fx, expected)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(fx.cert), str(fx.key))
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True, name="e2e-mock").start()
    return srv


def _make_cert(tmp: Path, hosts: list[str]) -> tuple[Path, Path]:
    cert, key = tmp / "mock-cert.pem", tmp / "mock-key.pem"
    san = ",".join("DNS:" + h for h in hosts)
    cmd = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=e2e-mock",
           "-addext", f"subjectAltName={san}", "-keyout", str(key), "-out", str(cert)]
    subprocess.run(cmd, check=True, capture_output=True)
    return cert, key


def _stop(proc: subprocess.Popen | None, name: str) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        proc.wait(timeout=10)


def run(args) -> int:
    sites = [s for s in args.sites if (REPO / "surebet/bookmakers" / s / "cdp_source.py").exists()]
    missing = [s for s in args.sites if s not in sites]
    if not sites:
        print("e2e: ani jedna požiadavka nemá balík s cdp_source.py (WIP balíky sa preskakujú)", file=sys.stderr)
        return 2
    aux = bool(args.chance and "tipsport" in sites)
    if args.chance and not aux:
        print("· chance: potrebuje zapnutý Tipsport (balík cdp_source.py) – preskakujem")
    tmp = Path(tempfile.mkdtemp(prefix="cdp-e2e-"))
    mock_port, gw_port, cdp_port = _free_port(), _free_port(), _free_port()
    expected = {SITE_HOSTS[s] for s in sites} | ({AUX_HOSTS["chance"]} if aux else set())
    mock = gateway = chrome = node = inspector = None
    ok, problems = True, []
    try:
        fx = Fixtures(REPO)
        fx.cert, fx.key = _make_cert(tmp, sorted(expected | {"localhost"}))
        for n in fx.note:
            print("·", n)
        mock = _start_mock(mock_port, fx, expected)
        env = {**os.environ, "CDP_INGEST_TOKEN": TOKEN}
        central_books = {}
        if "stake" in sites:
            subprocess.run([sys.executable, "-m", "surebet.cdp_gateway", "sites", "enable", "stake",
                            "--state-dir", str(tmp / "state")], cwd=REPO, env=env, check=True, capture_output=True)
            central_books["stake"] = {"enabled": True, "mode": "cdp", "desired_max_rps": 10,
                "initial_rps": 1, "workers": 2, "freshness": {"prematch_policy_mode": "unified_300s",
                "candidate_ttl_sec": 300}}
        if "tipsport" in sites:
            # Tipsport zbiera len s výslovnou aktiváciou v centrále a výslovnou priamou trasou (proxies.json).
            central_books["tipsport"] = {"enabled": True, "desired_max_rps": 10, "initial_rps": 1, "workers": 1,
                "freshness": {"prematch_policy_mode": "unified_300s", "candidate_ttl_sec": 300}}
            (tmp / "proxies.json").write_text(json.dumps({"schema": "surebet-proxies/1",
                "bookmakers": {"tipsport": {"enabled": False, "mode": "direct"}}}))
            env["SUREBET_PROXIES_FILE"] = str(tmp / "proxies.json")
        if central_books:
            for site in sites + (["chance"] if aux else []):
                central_books.setdefault(site, {"enabled": True})
            central = tmp / "bookmakers.json"
            central.write_text(json.dumps({"schema": "surebet-bookmakers-config/1", "bookmakers": central_books}))
            env["SUREBET_BOOKMAKERS_CONFIG"] = str(central)
        gateway = subprocess.Popen([sys.executable, "-m", "surebet.cdp_gateway", "serve", "--host", "127.0.0.1",
                                    "--port", str(gw_port), "--state-dir", str(tmp / "state"), "--sites", ",".join(sites)],
                                   cwd=REPO, env=env, start_new_session=True,
                                   stdout=(tmp / "gateway.log").open("w"), stderr=subprocess.STDOUT)
        _wait_port(gw_port, time.time() + 30, "brána")
        gw_base = f"http://127.0.0.1:{gw_port}"
        health = _http_json(gw_base + "/healthz")
        assert health.get("ok") is True, health

        profile = tmp / "chrome-profile"
        chrome = subprocess.Popen([args.chrome, "--headless=new", f"--remote-debugging-port={cdp_port}",
                                   f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
                                   "--disable-background-networking", "--disable-component-update", "--disable-sync",
                                   "--disable-default-apps", "--disable-client-side-phishing-detection",
                                   "--disable-domain-reliability", "--metrics-recording-only", "--no-service-autorun",
                                   "--disable-breakpad", "--no-pings", "--password-store=basic", "--use-mock-keychain",
                                   "--disable-search-engine-choice-screen",
                                   "--disable-features=Translate,OptimizationHints,OptimizationGuideModelDownloading,"
                                   "MediaRouter,AccountConsistency,ChromeSignin,SigninPromo,GaiaServices",
                                   "--ignore-certificate-errors",
                                   f"--host-resolver-rules=MAP www.google.com ~NOTFOUND, MAP * 127.0.0.1:{mock_port}, EXCLUDE localhost",
                                   "about:blank"], start_new_session=True,
                                  stdout=(tmp / "chrome.log").open("w"), stderr=subprocess.STDOUT)
        _wait_port(cdp_port, time.time() + 30, "Chrome (CDP)")

        data = tmp / "data"
        if "synottip" in sites:
            data.mkdir(exist_ok=True)
            (data / "synottip-state.json").write_text("{}")
            (data / "synottip-auth401.json").write_text(json.dumps({
                "version": 1, "events": [], "pauseUntil": 0, "last": None, "stopped": False}))
        cfg = {"server": gw_base, "token": TOKEN, "sites": sites + (["chance"] if aux else []), "collect_all": True,
               "nike_rps": 10, "nike_round_sec": 5, "nike_list_interval_sec": 5, "nike_hours": 6,
               "doxx_rps": 1.5, "doxx_round_sec": 5, "doxx_hours": 6,
               "synottip_rps": 10, "synottip_list_sec": 5, "synottip_hours": 6,
               "tipsport_discovery_sec": 10, "tipsport_view_sec": 20,
               "chance_rps": 1, "chance_from": 0, "chance_goal_sec": 60,
               "stake_disc_sec": 120, "stake_full_sec": 8}
        (tmp / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        node_env = {**env, "SUREBET_SERVER": gw_base, "SUREBET_TOKEN": TOKEN, "SUREBET_CDP_PORT": str(cdp_port),
                    "SUREBET_DATA_DIR": str(data), "SUREBET_CONFIG": str(tmp / "config.json"), "SUREBET_NAME": "e2e"}
        # Produkčný automat sleduje mtime a končí pri aktualizácii. Testuje sa jedna nemenná verzia.
        tools = tmp / "tools/bet365-cdp"
        tools.mkdir(parents=True)
        for module in (REPO / "tools/bet365-cdp").glob("*.mjs"):
            shutil.copyfile(module, tools / module.name)
        (tmp / "surebet").mkdir()
        shutil.copyfile(REPO / "surebet/source_budgets.json", tmp / "surebet/source_budgets.json")
        node = subprocess.Popen([args.node, str(tools / "main.mjs")], cwd=REPO, env=node_env,
                                start_new_session=True,
                                stdout=(tmp / "automat.log").open("w"), stderr=subprocess.STDOUT)

        per_site, ready = {}, {}
        deadline = time.time() + WAIT_SITES_SEC
        while time.time() < deadline:
            try:
                st = _http_json(gw_base + "/api/status", timeout=5)
            except (urllib.error.URLError, OSError, ValueError):
                time.sleep(1)
                continue
            for s in sites:
                site = st["sites"].get(s) or {}
                src = site.get("source") or {}
                per_site[s] = {"state": site.get("state"), "accepted": site.get("accepted"),
                               "rejected": site.get("rejected"), "fixtures": src.get("fixtures"),
                               "priced": src.get("priced"), "error": site.get("error")}
                # vyvážané zápasy s cenami priamo z /odds/v1/changes (nie z hlášky brány)
                got = _changes_fixtures(gw_base, str(site.get("bookmaker") or ""), src.get("name") or "prematch")
                ready[s] = (site.get("accepted", 0) > 0) and got["fixtures"] > 0 and got["priced"] > 0
                if s == "tipsport":         # bulk pohľad (v3/offer, matchViewFilters) musí prejsť až do balíka
                    pkg = site.get("package") or {}
                    per_site[s]["bulk_scope"] = (pkg.get("scopes") or {}).get("v3/offer")
                    ready[s] = ready[s] and bool(per_site[s]["bulk_scope"])
                per_site[s]["exported"] = got
            if all(ready.get(s) for s in sites):
                break
            time.sleep(2)

        for s in sites:
            if not ready.get(s):
                ok = False
                problems.append(f"{s}: zberač nedodal zápasy s cenami do {WAIT_SITES_SEC:.0f} s ({per_site.get(s)})")

        # nikto cudzí sa neozval a nikto neostal nesmerovaný
        foreign = sorted(mock.unexpected - BROWSER_NOISE)
        noise = sorted(mock.unexpected & BROWSER_NOISE)
        if foreign:
            ok = False
            problems.append(f"mock dostal požiadavky na neočakávané mená: {foreign}")
        if noise:
            print(f"· Chrome si vypýtal vlastné služby (prekladá ich na mock, nie do internetu): {noise}")
        final = _http_json(gw_base + "/api/status", timeout=5)
        plan_now = _plan_counts(gw_base, sites)
        if final.get("unrouted"):
            ok = False
            problems.append(f"brána má nesmerované položky: {final['unrouted']}")
        automats = final.get("automats") or {}
        if "e2e" not in automats:
            ok = False
            problems.append(f"brána nevidí automat podľa mena (SUREBET_NAME): {sorted(automats)}")
        if aux:
            chance_items = ((final.get("aux") or {}).get("chance") or {}).get("items", 0)
            if chance_items <= 0:
                ok = False
                problems.append("chance: kanál neposlal ani jeden detail s via:'chance'")

        # zber → brána → Inspector (rovnaký proces/API ako Fortuna a Tipos) → scanner (RemoteAdapter + bridge)
        books = {s: (str((final["sites"].get(s) or {}).get("bookmaker") or ""),
                     str(((final["sites"].get(s) or {}).get("source") or {}).get("name") or "prematch")) for s in sites}
        insp_port = _free_port()
        inspector = subprocess.Popen([sys.executable, "-m", "surebet.inspector", "--host", "127.0.0.1",
                                      "--port", str(insp_port), "--only-export", "--export", gw_base,
                                      "--ops", f"gateway={gw_base}/api/status", "--no-ingest",
                                      "--history-dir", str(tmp / "inspector_history")],
                                     cwd=tmp, env={**env, "PYTHONPATH": str(REPO)}, start_new_session=True,
                                     stdout=(tmp / "inspector.log").open("w"), stderr=subprocess.STDOUT)
        _wait_port(insp_port, time.time() + 30, "Inspector")
        inspected = _check_inspector(f"http://127.0.0.1:{insp_port}", books, problems)
        scanned = _check_scanner(gw_base, sites, books, tmp, problems)
        if ready.get("nike"):
            _check_nike_episode(mock, gw_base, cdp_port, data)
        # C4: presný výber musí dostať nové potvrdenie cez /odds/v1/refresh → zberač → upload → store.
        # Tipsport overuje detailom, preto len trh, ktorého štruktúru dal detail.
        for site_name, book, source in (("stake", "Stake", "prematch"), ("tipsport", "TipsportSK", "prematch-cdp")):
            if not ready.get(site_name):
                continue
            batch = _http_json(gw_base + f"/odds/v1/changes?bookmaker={book}&source={source}")
            fid, mid, sid = next((f["id"], m["id"], sel["id"]) for f in batch["fixtures"]
                                 for m in f["markets"] if m.get("semantics") and m["status"] == "open"
                                 and (site_name != "tipsport" or (m.get("extra") or {}).get("structure_source") == "detail")
                                 for sel in m["selections"] if sel["status"] == "open" and sel["price"])
            req = {"bookmaker": book, "fixture_id": fid, "market_ids": [mid], "selection_ids": [sid],
                   "force_fresh": True, "deadline_ms": 20000}
            before = time.time()
            proof = _http_json(gw_base + "/odds/v1/refresh", timeout=22, body=req)
            detail = proof.get("markets", {}).get(mid, {})
            if not (proof["status"] == "refreshed" and proof["matched_requested_selections"]
                    and detail.get("confirmed_at", 0) >= before and detail.get("prices", {}).get(sid)):
                problems.append(f"{book}: chýba nové potvrdenie presného výberu: {proof}")
            print(f"· revalidácia {book} {fid}/{mid}/{sid}: {proof['status']}")
        if ready.get("stake"):
            # Aj samostatná správa o prenose patrí otvorenej epizóde, nielen kurzové dáta.
            due = time.monotonic() + 35
            while time.monotonic() < due:
                site = _http_json(gw_base + "/api/status")["sites"]["stake"]
                if ((site.get("traffic") or {}).get(node_env["SUREBET_NAME"], {}).get("c") or {}).get("requests", 0) > 0:
                    break
                time.sleep(1)
            else:
                problems.append("Stake: prenos aktívnej generácie nedorazil do brány")
            with mock.lock:
                timed = [(ts, path) for ts, h, _, path in mock.hits if h == SITE_HOSTS["stake"]
                         and (path.startswith("/background/") or path == "/_api/v1/graphql")]
            bg = {path for _, path in timed if path.startswith("/background/")}
            spacing = min((b[0] - a[0] for a, b in zip(timed, timed[1:])), default=0)
            if bg or spacing < 0.8:  # žiadne skripty stránky; príchody GraphQL pri rozpočte 1/s
                problems.append(f"Stake: nepovolené HTTP pozadia alebo prekročené tempo API: {sorted(bg)}, {spacing:.3f}s")
            print(f"· Stake: požiadavky skriptov stránky {len(bg)}/3, minimum medzi HTTP API {spacing:.3f}s")
        ok = ok and not problems

        # 403 na jednej stránke: brána ju staví a zberač do nej prestane chodiť
        victim = sites[0]
        host = SITE_HOSTS[victim]
        _http_json(f"https://127.0.0.1:{mock_port}/_mock/deny?host={host}", timeout=5)
        denied_deadline = time.time() + WAIT_DENIED_SEC
        state = None
        while time.time() < denied_deadline:
            state = ((_http_json(gw_base + "/api/status", timeout=5)["sites"].get(victim) or {}).get("state"))
            if state in ("denied", "rate_limited", "auth_required", "challenge"):
                break
            time.sleep(1)
        if state not in ("denied", "rate_limited", "auth_required", "challenge"):
            ok = False
            problems.append(f"{victim}: brána po 403 neprepla stav (je {state})")
        # od chvíle, keď brána stránku staví, do nej zberač nesmie chodiť ani raz
        before = len(mock.paths_for(host))
        time.sleep(QUIET_SEC)
        after = len(mock.paths_for(host))
        if after != before:
            ok = False
            problems.append(f"{victim}: zberač po 403 ešte {after - before}× zabúchal ({QUIET_SEC:.0f} s ticho)")
        denial = {"site": victim, "state": state, "hits_after_denial": after - before}

        print("\n== výsledok ==")
        for s in sites:
            v = per_site.get(s) or {}
            ex = v.get("exported") or {}
            print(f"{s:9} prijaté {v.get('accepted')} · zápasy v exporte {ex.get('fixtures')} · s cenami {ex.get('priced')}"
                  f" · odmietnuté {v.get('rejected')} · stav {v.get('state')}")
        print(f"Inspector /api/ops: {inspected}")
        print(f"plán brány (koľko id/turnajov žiada): {plan_now}")
        for s in sites:
            ex = (per_site.get(s) or {}).get("exported") or {}
            if ex.get("sample"):
                print(f"· vzorka {s} v exporte: {ex['sample']}")
        print(f"scanner (RemoteAdapter → bridge → merge_sources → find_surebets): {scanned}")
        print(f"403 test: {denial}")
        print(f"automaty v bráne: {sorted(automats)} · nesmerované: {final.get('unrouted')} · mock požiadavky: "
              f"{mock.snapshot()['hits']}")
        if missing:
            print(f"preskočené (bez balíka cdp_source.py): {missing}")
        if problems:
            print("\nPROBLÉMY:")
            for p in problems:
                print(" -", p)
        else:
            print("\nE2E OK – mock, brána aj zberače spolu fungujú (offline).")
        return 0 if ok else 1
    finally:
        _stop(inspector, "Inspector")
        _stop(node, "automat")
        _stop(chrome, "Chrome")
        _stop(gateway, "brána")
        if mock is not None:
            mock.shutdown()
        if node is not None:
            print(f"· záznamy: {tmp} (automat.log, gateway.log, chrome.log)" + (" [--keep]" if args.keep else ""))
        if not args.keep:
            shutil.rmtree(tmp, ignore_errors=True)


def _check_inspector(base: str, books: dict, problems: list) -> dict:
    """Inspector musí vidieť každú stávkovku ako 'ingesting' (použiteľný zdroj s práve platnými ponúkanými
    kurzami, nie heartbeat), riadok stránky z --ops a počet zápasov zdroja. `eligible` (zápasy s trhom pre
    arbitráž) sa len vypisuje – záznam môže mať všetky trhy neklasifikované (collect all, classify few)."""
    from surebet.inspector.quality import SAMPLE_SEC
    # Prvá vzorka môže predbehnúť prvý export aj stavový poll; počkaj na ďalšiu celú vzorku.
    deadline, view, seen = time.monotonic() + 2 * SAMPLE_SEC + 5, {}, {}
    while time.monotonic() < deadline:
        try:
            view = _http_json(base + "/api/ops", timeout=10)
        except (urllib.error.URLError, OSError, ValueError):
            time.sleep(1)
            continue
        modes, rows = view.get("modes") or {}, view.get("collectors") or []
        seen = {}
        for s, (bk, src) in books.items():
            m = modes.get(f"{bk}/{src}") or {}
            seen[s] = {"ingesting": bool(m.get("ingesting")), "eligible": m.get("eligible", 0),
                       "site_row": next((r.get("state") for r in rows if r.get("site") == s), None),
                       "fixtures": m.get("fixtures", 0)}
        if all(v["ingesting"] and v["site_row"] == "enabled" and v["fixtures"] > 0 for v in seen.values()):
            break
        time.sleep(2)
    if not seen:
        problems.append("Inspector: /api/ops nevrátil platný pohľad pred uplynutím lehoty")
    for s, v in seen.items():
        if not (v["ingesting"] and v["site_row"] == "enabled" and v["fixtures"] > 0):
            problems.append(f"{s}: Inspector neukazuje príjem ({v})")
    if view.get("conflicts"):
        problems.append(f"Inspector hlási konflikty producentov: {view['conflicts']}")
    return seen


SCANNER = r"""
import dataclasses, json, time
from surebet import config
from surebet.ingestion import bridge, runtime
from surebet.ingestion.adapter import BatchBuilder, Item
from surebet.ingestion.contract import Health
from surebet.ingestion.store import OddsStore
from surebet.matcher import merge_sources
from surebet.arbitrage import find_surebets
ps = runtime.providers(config.BOOKMAKERS, live=False, ready_timeout=20)
raw = {}
for p in ps:                      # presne krok scannera: RemoteAdapter -> store -> bridge.export
    ev = p.fetch()
    rep = p.runner.reports[False]
    raw[p.name] = {"events": len(ev), "fixtures": rep.fixtures, "rejections": dict(rep.fixture_rejections)}
# záznamy majú začiatky v minulosti ('started'): rovnaké prenesené zápasy so začiatkom posunutým
# do budúcnosti (nič iné sa nemení) prejdú normalizáciou, párovaním a výpočtom arbitráže
now, store, books = time.time(), OddsStore(), []
for p in ps:
    info = p.runner.adapter.info
    books.append(info.bookmaker)
    for v in p.runner.store.sources(info.bookmaker, now):
        fx = [f if f.start is None or f.start > now else dataclasses.replace(f, start=now + 3600.0) for f in v.fixtures]
        if fx:
            store.apply(BatchBuilder(info.bookmaker, v.source, clock=lambda: now).build(
                [Item.of(f) for f in fx], Health(True, "ok", ())))
lists, why = {}, {}
for bk in books:
    lists[bk], rep = bridge.export(store, bk, False, now)
    why[bk] = dict(rep.fixture_rejections)
merged = merge_sources([v for v in lists.values() if v])
found = find_surebets(merged, 100.0, 0.0)
quoted = sorted({q.bookmaker for e in merged for o in e.markets.values() for qs in o.values() for q in qs})
print(json.dumps({"scanner_step": raw, "shifted_events": {k: len(v) for k, v in lists.items()}, "shifted_rejections": why,
                  "merged": len(merged), "books": quoted, "surebets": len(found)}))
"""





def _check_scanner(gw_base: str, sites: list, books: dict, tmp: Path, problems: list) -> dict:
    """Scanner v samostatnom procese s konfiguráciou ako na serveri: INGEST_REMOTE kľúč=brána, bez PulseScore."""
    env = {**os.environ, "PYTHONPATH": str(REPO), "BOOKMAKERS": ",".join(sites),
           "INGEST_REMOTE": ",".join(f"{s}={gw_base}" for s in sites), "CDP_GATEWAY_URL": gw_base,
           "PULSESCORE_OFF": "1", "PULSESCORE_KEY": "", "INGEST_SERVE": "0", "PROVIDERS": "",
           **{k: "" for k in ("TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID", "TELEGRAM_INFO_CHAT_ID", "ALERT_CHAT_IDS")}}
    r = subprocess.run([sys.executable, "-c", SCANNER], cwd=tmp, env=env, capture_output=True, text=True, timeout=180)
    if r.returncode != 0:
        problems.append(f"scanner zlyhal: {r.stderr.strip()[-800:]}")
        return {}
    out = json.loads(r.stdout.strip().splitlines()[-1])
    for s, (bk, _src) in books.items():
        step = out["scanner_step"].get(f"{bk} PREMATCH") or {}
        if not step.get("fixtures"):
            problems.append(f"{s}: scanner nedostal žiadne PREMATCH zápasy {bk} ({step})")
        why = out["shifted_rejections"].get(bk) or {}
        if not out["shifted_events"].get(bk):
            # každý balík má v zázname aspoň jeden trh s doloženým významom – nula je chyba mapovania alebo prenosu
            problems.append(f"{s}: po normalizácii žiadne udalosti {bk} pre arbitráž ({why})")
        elif bk not in out["books"]:
            problems.append(f"{s}: kurzy {bk} chýbajú po merge_sources ({out['books']})")
    return out




def _check_nike_episode(mock, gateway, cdp_port, data):
    """Reálna karta počas dočasného 503 zostane živá, po skutočnom zatvorení ju nahradí nová."""
    host = SITE_HOSTS["nike"]
    def targets():
        return {t["id"] for t in _http_json(f"http://127.0.0.1:{cdp_port}/json/list")
                if urlparse(t["url"]).hostname == host}
    def wait_for(fn, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if result := fn():
                return result
            time.sleep(.25)
        raise AssertionError(f"Niké: podmienka nenastala za {timeout} s")
    def site():
        return _http_json(gateway + "/api/status")["sites"]["nike"]
    def generation():
        return _http_json(gateway + "/api/ingest-wanted?source=cdp", headers={"X-Ingest-Token": TOKEN})["generation"]["nike"]
    def pause_until():
        p = data / "nike-state.json"
        until = json.loads(p.read_bytes())["adaptive_rate"]["backoff"] if p.is_file() else 0
        return until if until > time.time() + 2 else None
    before = targets()
    assert len(before) == 1
    gen = generation()
    with mock.lock:
        mock.nike_pause_once = True
    until = wait_for(pause_until, 40)
    start = time.time() + .5   # z testu vylúč požiadavky odoslané ešte pred prijatím 503
    wait_for(lambda: (site().get("collector_state") or {}).get("nike_lifecycle") == "paused"
             and not site()["source"]["usable"], max(2, until - time.time() - 1))
    while time.time() < until - .5:
        assert targets() == before, "dočasný backoff zrušil vlastnú kartu"
        time.sleep(.25)
    with mock.lock:
        assert not any(start <= ts < until - .5 and h == host for ts, h, _, _ in mock.hits)
    assert generation() == gen
    accepted = site()["accepted"]
    wait_for(lambda: site()["accepted"] > accepted and site()["source"]["usable"], 40)
    assert targets() == before and generation() == gen
    # Zatvára sa výhradne karta z izolovaného localhost Chrome spusteného týmto testom.
    urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/close/{next(iter(before))}", timeout=3).close()
    wait_for(lambda: targets() and targets().isdisjoint(before) and generation() > gen, 40)
    accepted = site()["accepted"]
    wait_for(lambda: site()["accepted"] > accepted and site()["source"]["usable"], 40)
    print(f"· Niké: bez požiadaviek počas 503; rovnaká karta/generácia {gen}; po strate nová {generation()}")


def _plan_counts(base: str, sites: list) -> dict:
    """Koľko id/turnajov si brána pýta od každého zberača (plán je to, čo zberač číta každú sekundu)."""
    try:
        plan = _http_json(base + "/api/ingest-wanted?source=cdp", timeout=5,
                          headers={"X-Ingest-Token": TOKEN})
    except (urllib.error.URLError, OSError, ValueError):
        return {}
    out = {}
    for name in sites:
        wanted = (plan.get("wanted") or {}).get(name) or []
        hot = (plan.get("hot") or {}).get(name) or []
        out[name] = {"wanted": len(wanted), "hot": len(hot), "disabled": name in (plan.get("disabled") or [])}
    return out


def _changes_fixtures(base: str, bookmaker: str, source: str) -> dict:
    """Koľko zápasov a cien vidno v /odds/v1 (rovnaká cesta, akú číta scanner)."""
    if not bookmaker:
        return {"fixtures": 0, "priced": 0}
    try:
        b = _http_json(f"{base}/odds/v1/changes?bookmaker={bookmaker}&source={source}", timeout=5)
    except (urllib.error.URLError, OSError, ValueError):
        return {"fixtures": 0, "priced": 0}
    fx = b.get("fixtures") or []
    priced = sum(1 for f in fx for m in f.get("markets") or [] for s in m.get("selections") or []
                 if isinstance(s.get("price"), (int, float)))
    sample = [{"id": f.get("id"), "home": f.get("home"), "away": f.get("away"), "sport": f.get("sport"),
               "start": f.get("start"), "markets": len(f.get("markets") or [])} for f in fx[:2]]
    return {"fixtures": len(fx), "priced": priced, "removed": len(b.get("removed") or []),
            "schema": b.get("schema"), "kind": b.get("kind"), "sample": sample}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m surebet.cdp_gateway.e2e", description=__doc__)
    p.add_argument("--sites", default=",".join(ALL_SITES),
                   help="stránky na test (chýbajúce balíky s cdp_source.py sa preskočia)")
    p.add_argument("--chrome", default=os.environ.get("E2E_CHROME", DEFAULT_CHROME))
    p.add_argument("--node", default=os.environ.get("E2E_NODE", shutil.which("node") or "node"))
    p.add_argument("--keep", action="store_true", help="nechať dočasný priečinok (logy)")
    p.add_argument("--chance", action="store_true",
                   help="zapnúť aj druhý kanál Chance (vyžaduje Tipsport); overí uploady s via:'chance'")
    args = p.parse_args(argv)
    args.sites = [s.strip().lower() for s in args.sites.split(",") if s.strip()]
    unknown = [s for s in args.sites if s not in ALL_SITES]
    if unknown:
        p.error(f"neznáme stránky {unknown} (známe: {', '.join(ALL_SITES)})")
    if not Path(args.chrome).exists():
        print(f"e2e: Chrome for Testing sa nenašiel ({args.chrome}); použi --chrome", file=sys.stderr)
        return 2
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
