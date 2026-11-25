"""E2E test Chrome rozšírenia proti napodobenine Tipsportu (devmock) – bez prístupu k Tipsportu.

python -m surebet.tipsport_feed.e2e [--chrome CESTA] [--headed]

Spustí receiver (127.0.0.1:8766), devmock (127.0.0.1:8790) a Chrome for Testing s dočasným profilom
a kópiou rozšírenia nasmerovanou na mock (auto-resync zapnutý, kratšie časy). Rozšírenie číta sieť cez
chrome.debugger rovnako ako v bežnom Chrome; vlastný CDP port testu slúži na správu kariet
(create/close/activate) a na vyhodnotenie správ popupu rozšírenia (skutočné runtime správy, žiadne
testovacie háky v rozšírení).

Protokol 2: každá karta/generácia má vlastné seq a frontu; dávka nesie práve jednu generáciu.
Overí: LIVE snapshot, aktualizácie, filtrovanie cudzích dát, chýbajúcu verziu + resync, výpadok
WebSocketu, ticho, obnovenie stránky, zatvorenie karty a reštart receivera (12 LIVE scenárov);
súčasne: /kurzy zoznam + /kurzy/hadzana-20 + explicitne vybraný detail, nevybraný detail sa ignoruje,
suffixový detail (napr. /co-sa-tipuje) sa správa ako detail – nevybraný sa nesleduje, po Watch+Reload
doručí všetky natívne trhy/podmienky, podpohľad toho istého zápasu drží výber a cudzí zápas ho zruší,
explicit select/unwatch, zatvorenie/odpojenie zdroja nepoškodí ostatné, navigácia zahodí dobehnutú
odpoveď starej generácie, po reštarte receivera sa LIVE obnoví resyncom a PRE-MATCH nevyrobí žiadne
fantómové snímky (žiadne autopollovanie).
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import websocket

from ..providers.tipsport_sk_live import parse_snapshot
from . import devmock
from .feed import TipsportFeed
from .hub import FeedReceiver
from .models import SnapshotBundle
from .receiver import CONNECTED, DISCONNECTED, STALE, make_server

RX_PORT, MOCK_PORT = 8766, 8790
EXTENSION_DIR = Path(__file__).resolve().parent / "chrome_extension"
MOCK = f"http://127.0.0.1:{MOCK_PORT}"
TEST_CONFIG = f"""export const CONFIG = {{
  origin: "{MOCK}", wsPrefix: "ws://127.0.0.1:{MOCK_PORT}/socket.io/", receiverUrl: "http://127.0.0.1:{RX_PORT}",
  autoResyncDefault: true, measureDefault: false, resyncAfterMs: 2000, resyncMinGapMs: 4000,
}};
"""
DETAIL_A = "/kurzy/zapas/hadzana-viborg-esbjerg/8424987"
DETAIL_A_SUFFIX = DETAIL_A + "/co-sa-tipuje"           # tvar adresy detailu z reálneho záznamu (podpohľad)
DETAIL_B = "/kurzy/zapas/gramo-neznamy/111111"
KNOWN_OPPS = {2766116577: 7.1, 2766116568: 2.06}      # detail 8424987 zo sanitizovanej fixture
FORBIDDEN = ("mock-sid-should-not-leak", "mock-ns-sid", "secret-should-not-leak", "MULTIBET", "Smock-session",
             "nesúvisiace dáta", "X-Mock-Token", "mid-odds-not-forwarded", "prematch-stats-not-forwarded",
             "community-stats-not-forwarded", "unknown-rest-not-forwarded", "slow-offer-not-forwarded")


def find_chrome() -> str | None:
    pattern = os.path.expanduser("~/Library/Caches/ms-playwright/chromium-*/chrome-mac*/"
                                 "Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing")
    found = sorted(glob.glob(pattern))
    return found[-1] if found else None


class Browser:
    """Chrome for Testing s dočasným profilom; CDP na správu kariet a správy popupu rozšírenia."""

    def __init__(self, chrome: str, extension: Path, profile: Path, headed: bool):
        self.extension = extension
        args = [chrome, f"--user-data-dir={profile}", f"--load-extension={extension}",
                f"--disable-extensions-except={extension}", "--no-first-run", "--no-default-browser-check",
                "--remote-debugging-port=0", "about:blank"]
        if not headed:
            args.insert(1, "--headless=new")
        self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        port_file = profile / "DevToolsActivePort"
        deadline = time.time() + 30
        while not port_file.exists() or len(port_file.read_text().splitlines()) < 2:
            if time.time() > deadline:
                raise RuntimeError("Chrome for Testing nenaštartoval")
            time.sleep(0.1)
        port, path = port_file.read_text().splitlines()[:2]
        # Chrome 149+ odmieta CDP WebSocket s hlavičkou Origin bez --remote-allow-origins; harness ju neposiela.
        self.ws = websocket.create_connection(f"ws://127.0.0.1:{port}{path}", timeout=30, suppress_origin=True)
        self._id = 0

    def cmd(self, method: str, **params) -> dict:
        self._id += 1
        self.ws.send(json.dumps({"id": self._id, "method": method, "params": params}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == self._id:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg["result"]

    def open(self, url: str) -> str:
        return self.cmd("Target.createTarget", url=url)["targetId"]

    def close_tab(self, target_id: str) -> None:
        self.cmd("Target.closeTarget", targetId=target_id)

    def activate(self, target_id: str) -> None:
        self.cmd("Target.activateTarget", targetId=target_id)

    def open_popup(self) -> str:
        """Otvorí popup.html nášho rozšírenia ako kartu; test cez ňu posiela skutočné runtime správy.

        V Chrome for Testing beží aj vstavané rozšírenie s vlastným workerom; náš worker sa vyberá
        podľa chrome.runtime.getManifest().name, nikdy nie podľa poradia cieľov."""
        our_name = json.loads((self.extension / "manifest.json").read_text(encoding="utf-8"))["name"]
        deadline = time.time() + 15
        while True:
            targets = self.cmd("Target.getTargets")["targetInfos"]
            workers = [t for t in targets if t["type"] == "service_worker"
                       and t["url"].startswith("chrome-extension://")]
            for target in workers:
                try:
                    session = self.attach_session(target["targetId"])
                    name = self.evaluate(session, "chrome.runtime.getManifest().name")
                except Exception:
                    continue
                if name == our_name:
                    return self.open(f"chrome-extension://{target['url'].split('/')[2]}/popup.html")
            if time.time() > deadline:
                raise RuntimeError(f"service worker rozšírenia {our_name!r} sa nenašiel")
            time.sleep(0.3)

    def attach_session(self, target_id: str) -> str:
        return self.cmd("Target.attachToTarget", targetId=target_id, flatten=True)["sessionId"]

    def evaluate(self, session_id: str, expression: str):
        self._id += 1
        self.ws.send(json.dumps({"sessionId": session_id, "id": self._id, "method": "Runtime.evaluate",
                                 "params": {"expression": expression, "awaitPromise": True,
                                            "returnByValue": True}}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == self._id and msg.get("sessionId") == session_id:
                if "error" in msg:
                    raise RuntimeError(f"evaluate: {msg['error']}")
                result = msg["result"]["result"]
                if result.get("subtype") == "error":
                    raise RuntimeError(f"evaluate: {result.get('description')}")
                return result.get("value")

    def wait_dom_ready(self, session_id: str, expression: str, timeout: float = 15) -> None:
        """Počká na runtime kontext a DOM cieľa; nový target nemá hneď 'default execution context'."""
        deadline = time.time() + timeout
        while True:
            try:
                if self.evaluate(session_id, expression):
                    return
            except RuntimeError:
                pass                          # kontext ešte nevznikol – skús znova
            if time.time() > deadline:
                raise RuntimeError(f"cieľ nie je pripravený do {timeout} s")
            time.sleep(0.1)

    def quit(self) -> None:
        try:
            self.cmd("Browser.close")
        except Exception:
            self.proc.terminate()
        self.proc.wait(timeout=10)


class Receiver:
    def __init__(self, record: Path):
        self.record = record
        self.start()

    def start(self) -> None:
        self.rx = FeedReceiver(record_path=str(self.record))
        self.rx.start()
        self.server = make_server(self.rx, "127.0.0.1", RX_PORT)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def restart(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.rx.stop()
        self.start()

    def status(self) -> dict:
        return self.rx.status()


def wait_for(receiver: Receiver, pred, what: str, timeout: float = 30) -> dict:
    deadline = time.time() + timeout
    st = receiver.status()
    while time.time() < deadline:
        st = receiver.status()
        if pred(st):
            return st
        time.sleep(0.2)
    raise AssertionError(f"{what}: neprišlo do {timeout} s; stav {st['status']} {st['reasons']} "
                         f"LE {st['streams']['LE']['version']} LMEG {st['streams']['LMEG']['version']} "
                         f"chyby {st['errors'][-3:]}")


def _record_entries(record: Path) -> list:
    entries = []
    for line in record.read_text(encoding="utf-8").splitlines():
        if line.strip():
            entries.append(json.loads(line))
    return entries


def _record_path_requests(record: Path, request_path: str) -> list:
    """Všetky preposlané REST správy s danou cestou požiadavky (dôkaz úniku odkiaľkoľvek)."""
    found = []
    for entry in _record_entries(record):
        msg = entry.get("message", {})
        if msg.get("type") == "rest" and msg.get("request_path") == request_path:
            found.append(((entry.get("source") or {}).get("tab_id"), (entry.get("source") or {}).get("generation")))
    return found

def _record_tab_requests(record: Path, tab_id: int, request_path: str) -> list:
    """Všetky preposlané REST správy danej karty s danou cestou požiadavky (dôkaz úniku)."""
    found = []
    for entry in _record_entries(record):
        msg = entry.get("message", {})
        if msg.get("type") == "rest" and msg.get("request_path") == request_path \
                and (entry.get("source") or {}).get("tab_id") == tab_id:
            found.append((msg.get("endpoint"), msg.get("status"), (entry.get("source") or {}).get("generation")))
    return found


def _mock(path: str) -> dict:
    with urllib.request.urlopen(MOCK + path, timeout=5) as r:
        return json.loads(r.read())


def _prematch(receiver: Receiver) -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{RX_PORT}/prematch/snapshot", timeout=10) as r:
        return json.loads(r.read())


def _wait_prematch(receiver: Receiver, pred, what: str, timeout: float = 30) -> dict:
    deadline = time.time() + timeout
    pre: dict | None = None
    while time.time() < deadline:
        try:
            pre = _prematch(receiver)
        except OSError:
            time.sleep(0.3)
            continue
        if pred(pre):
            return pre
        time.sleep(0.3)
    raise AssertionError(f"{what}: neprišlo do {timeout} s; "
                         f"{pre['status'] if pre else 'receiver mlčí'} {len(pre['matches']) if pre else 0} zápasov")


def _wait_hits(path: str, count: int, what: str, timeout: float = 30) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _mock("/control/state")["hits"].get(path, 0) >= count:
            return
        time.sleep(0.2)
    raise AssertionError(f"{what}: mock nedostal {path} do {timeout} s")


def _wait_source(receiver: Receiver, path: str, what: str, timeout: float = 30,
                 mode: str = "prematch", generation: int | None = None,
                 tab_id: int | None = None) -> list:
    def match(st: dict) -> list:
        return [x for x in st["sources"] if x["path"] == path and x["mode"] == mode
                and (generation is None or x["generation"] == generation)
                and (tab_id is None or x["tab_id"] == tab_id)]

    st = wait_for(receiver, lambda s: match(s), what, timeout)
    return match(st)


def _wait_slow_detail(timeout: float = 30) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _mock("/control/state")["slow_detail_served"] >= 1:
            return
        time.sleep(0.2)
    raise AssertionError(f"oneskorená odpoveď detailu neprišla do {timeout} s")


def _wait_slow_offer(timeout: float = 30) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _mock("/control/state")["slow_offer_served"] >= 1:
            return
        time.sleep(0.2)
    raise AssertionError(f"oneskorená ponuka neprišla do {timeout} s")


def _prematch_odds(snapshot: dict) -> dict:
    return {s["opp_id"]: s["odd"] for m in snapshot["matches"] for market in m["markets"]
            for s in market["selections"]}


def _fixture_detail_cells() -> dict:
    """(opp_id) -> (názov, kurz) všetkých buniek sanitizovanej fixture detailu 8424987."""
    body = json.loads((devmock.PREMATCH_DIR / "match_detail_8424987.json").read_text(encoding="utf-8"))
    cells = {}
    for table in body["match"]["eventTables"]:
        for box in table["boxes"]:
            for cell in box["cells"]:
                odd = cell.get("odd")
                if isinstance(odd, bool) or not isinstance(odd, (int, float)):
                    continue
                cells[cell["id"]] = (cell["name"], float(odd))
    return cells


def _detail_cells_present(snapshot: dict, expected: dict) -> bool:
    """Všetky natívne bunky detailu (názvy trhov/podmienok aj kurzy) sú v prematch snímke."""
    got = {s["opp_id"]: s for m in snapshot["matches"] for market in m["markets"]
           for s in market["selections"]}
    for opp_id, (name, odd) in expected.items():
        selection = got.get(opp_id)
        if selection is None or selection["name"] != name or selection["odd"] != odd:
            return False
    return True


def _wait_tab_requests(record: Path, tab_id: int, request_path: str, pred, what: str,
                       timeout: float = 30) -> list:
    """Počká, kým záznam obsahuje preposlané REST správy danej karty/cesty spĺňajúce predikát."""
    deadline = time.time() + timeout
    rows: list = []
    while time.time() < deadline:
        rows = _record_tab_requests(record, tab_id, request_path)
        if pred(rows):
            return rows
        time.sleep(0.3)
    raise AssertionError(f"{what}: neprišlo do {timeout} s; {rows!r}")


def _assert_no_secrets(record: Path, where: str) -> None:
    captured = record.read_text(encoding="utf-8")
    for secret in FORBIDDEN:
        assert secret not in captured, f"{where}: rozšírenie preposlalo nepovolené dáta: {secret}"


def _odds_equal_to_mock(receiver: Receiver) -> None:
    """Porovná použiteľné kurzy s nezávislým stavom mocku, nie neatomicky čítané čísla verzií."""
    _mock("/control/silence?seconds=4")
    time.sleep(0.8)
    deadline = time.time() + 2.0
    while True:
        st = _mock("/control/state")
        data = receiver.rx.snapshot_json()
        with urllib.request.urlopen(MOCK + "/rest/offer/v1/live/in-play/entities") as r:
            entities = json.loads(r.read())
        with urllib.request.urlopen(MOCK + "/rest/offer/v1/live/in-play/event-groups/odds") as r:
            odds = json.loads(r.read())
        reference = TipsportFeed()
        reference.load(SnapshotBundle(entities, odds))
        expected = {s.opp_id: (s.odd, s.betting_enabled) for s in reference.snapshot().selections()}
        got = {s["opp_id"]: (s["odd"], s["betting_enabled"]) for m in data["matches"] for mk in m["markets"]
               for s in mk["selections"]}
        if data["usable"] and got == expected:
            break
        assert time.time() < deadline, (data["versions"], st["versions"],
                                        f"rozdiel v {len(set(got.items()) ^ set(expected.items()))} príležitostiach")
        time.sleep(0.2)
    time.sleep(2.0)                                  # koniec ticha, aby ďalší scenár začínal z CONNECTED


def run(chrome: str, headed: bool) -> None:
    tmp = Path(tempfile.mkdtemp(prefix="tipsport-e2e-"))
    ext = tmp / "extension"
    shutil.copytree(EXTENSION_DIR, ext)
    (ext / "config.js").write_text(TEST_CONFIG, encoding="utf-8")
    record = tmp / "capture.jsonl"
    receiver = Receiver(record)
    mock = devmock.MockTipsport(speed=10, ping_interval=2)
    mock_server = devmock.make_server(mock, MOCK_PORT)
    threading.Thread(target=mock_server.serve_forever, daemon=True).start()
    browser = Browser(chrome, ext, tmp / "profile", headed)
    popup_target: str | None = None
    popup_session: str | None = None

    def popup_message(msg_type: str):
        nonlocal popup_target, popup_session
        if popup_target is None:
            popup_target = browser.open_popup()
            popup_session = browser.attach_session(popup_target)
            # nový target nemá hneď runtime kontext ani DOM; čakať na #watch nášho popupu, nie na sleep
            browser.wait_dom_ready(popup_session,
                                   "!!document.getElementById('watch') && !!chrome.runtime && !!chrome.runtime.id")
        reply = browser.evaluate(popup_session, "(async () => await chrome.runtime.sendMessage({type: %s}))()"
                                 % json.dumps(msg_type))
        assert isinstance(reply, dict), f"popup {msg_type} nevrátil odpoveď: {reply!r}"
        return reply

    def active_state(target_id: str, path: str, timeout: float = 10) -> dict:
        """Aktivuje kartu a vráti stav z popupu, keď jeho aktívnou kartou je práve tá na danej ceste."""
        popup_message("state")            # vytvorenie popupu aktivuje jeho kartu; cieľ sa aktivuje až potom
        deadline = time.time() + timeout
        state: dict = {}
        while True:
            browser.activate(target_id)
            time.sleep(0.3)
            state = popup_message("state")
            if (state.get("active") or {}).get("path") == path:
                return state
            if time.time() > deadline:
                raise AssertionError(f"popup nevidí aktívnu kartu na {path}: {(state.get('active') or {})!r}")

    def act(target_id: str, button: str, path: str, not_tab: int | None = None) -> None:
        """Otvorí popup (ak treba) PRED aktiváciou cieľa, počká, kým jeho stav vidí cieľovú kartu
        a tlačidlo je pripravené, a klikne na skutočné tlačidlo popupu (#watch/#unwatch/#reload)."""
        deadline = time.time() + 10
        while True:
            state = active_state(target_id, path, timeout=max(0.5, deadline - time.time()))
            active = state.get("active") or {}
            enabled = browser.evaluate(popup_session, "(() => { const b = document.getElementById(%s); return !!b && !b.disabled; })()" % json.dumps(button))
            if enabled and (not_tab is None or active.get("id") != not_tab):
                break
            if time.time() > deadline:
                raise AssertionError(f"popup nie je pripravený pre {button} na {path}: {active!r}, enabled={enabled}")
        browser.evaluate(popup_session, "document.getElementById(%s).click()" % json.dumps(button))

    ok = lambda name: print(f"  ✓ {name}")
    try:
        # ---------------------------------------------------------- LIVE fáza (12 scenárov)
        live = browser.open(MOCK + "/live?delay=1500")
        ok_live = lambda s: s["status"] == CONNECTED and any(
            x["mode"] == "live" and x["status"] == CONNECTED for x in s["sources"])
        wait_for(receiver, ok_live, "inicializácia snapshotu")
        st = wait_for(receiver, lambda s: s["streams"]["LE"]["version"] >= 10398 and s["streams"]["LMEG"]["version"] >= 10687
                      and ok_live(s), "prehratie záznamu (pridanie/odstránenie zápasov, presuny polí)")
        assert st["matches"] == 111 and st["selections"] == 622, (st["matches"], st["selections"])
        ok(f"snapshot + priebežné aktualizácie: CONNECTED, {st['matches']} zápasov, {st['selections']} príležitostí")
        _odds_equal_to_mock(receiver)
        ok("normalizované kurzy = nezávisle normalizovaný stav servera (vrátane syntetických zmien kurzu)")
        _assert_no_secrets(record, "LIVE fáza")
        ok("rozšírenie neposlalo sid, tokeny, session namespace, tikety ani nesúvisiace REST")

        _mock("/control/unsubscribe")
        st = wait_for(receiver, lambda s: s["status"] == STALE and any(
            x["mode"] == "live" for x in s["sources"]), "klientske odhlásenie namespace", timeout=5)
        assert not receiver.rx.snapshot_json()["usable"] and st["available_selections"] == 0
        wait_for(receiver, lambda s: s["status"] == CONNECTED, "resync po odhlásení namespace", timeout=40)
        ok("odchádzajúce odhlásenie LE/LMEG pri živých pingoch -> STALE -> resync")

        _mock("/control/binary")
        st = wait_for(receiver, lambda s: s["status"] == STALE and any(
            x["mode"] == "live" for x in s["sources"]), "nepodporovaný live binárny rámec", timeout=5)
        assert not receiver.rx.snapshot_json()["usable"] and st["available_selections"] == 0
        assert "binary-sensitive-payload" not in record.read_text(encoding="utf-8")
        wait_for(receiver, lambda s: s["status"] == CONNECTED, "resync po binárnej udalosti", timeout=40)
        ok("nepodporovaný live binárny rámec -> STALE bez preposlania payloadu -> resync")

        _mock("/control/drop?stream=LMEG")
        wait_for(receiver, lambda s: s["status"] == STALE and s["lost_versions"] and any(
            x["mode"] == "live" for x in s["sources"]), "detekcia chýbajúcej verzie")
        st = wait_for(receiver, ok_live, "auto-resync po medzere", timeout=40)
        assert any("obnovilo kartu" in e["message"] for e in st["errors"]), st["errors"]
        ok(f"chýbajúca verzia {st['lost_versions'][-1]} -> STALE -> obnovenie karty -> CONNECTED")

        _mock("/control/close")
        wait_for(receiver, lambda s: s["status"] != CONNECTED, "výpadok WebSocketu")
        wait_for(receiver, ok_live, "obnova po výpadku", timeout=40)
        ok("prerušenie spojenia -> nie CONNECTED -> znova CONNECTED")

        _mock("/control/silence?seconds=7")
        wait_for(receiver, lambda s: s["status"] == STALE and any("dáta" in r for r in s["reasons"])
                 and any(x["mode"] == "live" for x in s["sources"]), "ticho na spojení")
        wait_for(receiver, ok_live, "obnova po tichu", timeout=30)
        ok("bez dát dlhšie ako pingInterval + pingTimeout -> STALE -> CONNECTED")

        before = receiver.status()["snapshots_received"]
        _mock("/control/reload")
        wait_for(receiver, lambda s: s["snapshots_received"] >= before + 2 and ok_live(s),
                 "obnovenie stránky")
        ok("obnovenie stránky -> nový snapshot -> CONNECTED")

        browser.close_tab(live)
        wait_for(receiver, lambda s: s["status"] == DISCONNECTED and not any(
            x["mode"] == "live" for x in s["sources"]), "zatvorenie karty")
        live = browser.open(MOCK + "/live?delay=1500")
        wait_for(receiver, ok_live, "nová karta")

        receiver.restart()
        wait_for(receiver, lambda s: s["status"] == CONNECTED and any(
            x["mode"] == "live" and x["status"] == CONNECTED for x in s["sources"]),
            "reštart receivera (auto-resync)", timeout=40)
        _odds_equal_to_mock(receiver)
        ok("po všetkých LIVE scenároch sú kurzy zhodné so serverom")

        st = receiver.status()
        live_sources = [x for x in st["sources"] if x["mode"] == "live"]
        assert len(live_sources) == 1 and live_sources[0]["status"] == CONNECTED, st["sources"]
        assert st["prematch"]["status"] == "WAITING_SNAPSHOT" and st["prematch"]["matches"] == 0, st["prematch"]

        # ---------------------------------------------------------- nevybraný suffixový detail sa ignoruje
        expected_detail = _fixture_detail_cells()
        assert expected_detail, "chýba sanitizovaná fixture detailu 8424987"
        top_hits = _mock("/control/state")["hits"].get("/rest/offer/v1/matches/top", 0)
        sfx = browser.open(MOCK + DETAIL_A_SUFFIX + "?delay=300")
        _wait_hits("/rest/offer/v1/matches/top", top_hits + 1, "načítanie karty suffixového detailu")
        time.sleep(1.5)                       # dobeh CDP udalostí; zdroj nesmie vzniknúť nikdy
        st = receiver.status()
        assert not any(x["path"] == DETAIL_A_SUFFIX for x in st["sources"]), st["sources"]
        assert not [e for e in _record_entries(record) if (e.get("source") or {}).get("path") == DETAIL_A_SUFFIX], \
            "nevybraný suffixový detail preposlal dáta"
        state = active_state(sfx, DETAIL_A_SUFFIX)
        assert state["active"]["kind"] == "detail", state["active"]
        assert state["active"]["watched"] is False and state["active"]["selected"] is None, state["active"]
        ok("nevybraný suffixový detail (co-sa-tipuje): karta sa nesleduje, popup hlási detail")

        # ---------------------------------------------------------- súbeh LIVE + /kurzy
        list_tab = browser.open(MOCK + "/kurzy?delay=300")
        _wait_source(receiver, "/kurzy", "auto-watch /kurzy")
        pre = _wait_prematch(receiver, lambda p: p["matches"], "snímka ponuky /kurzy")
        st = receiver.status()
        assert st["status"] == CONNECTED, st["status"]
        assert not pre["usable"] and pre["status"] == "SNAPSHOT_ONLY", pre["status"]
        assert [m["match_id"] for m in pre["matches"]] and not [  # TOP snímka sa drží ako pozorovaná
            c for c in pre["coverage"]
            if c.get("request_path") not in ("/rest/offer/v6/sports", "/rest/offer/v1/matches/top")], pre["coverage"]
        assert parse_snapshot(pre, {"soccer", "handball"}) == []
        ok(f"súbeh LIVE + /kurzy: LIVE {st['status']}, PRE-MATCH {pre['status']} "
           f"s {len(pre['matches'])} zápasmi, scanner odmieta")

        sport_tab = browser.open(MOCK + "/kurzy/hadzana-20?delay=300&offer=20")
        _wait_source(receiver, "/kurzy/hadzana-20", "auto-watch /kurzy/hadzana-20")
        _wait_hits("/rest/offer/v2/offer", 1, "ponuka športu")
        pre = _wait_prematch(receiver, lambda p: any(
            c.get("request_path") == "/rest/offer/v2/offer"
            and c.get("source", {}).get("path") == "/kurzy/hadzana-20" for c in p["coverage"]),
            "snímka športu")
        assert receiver.status()["status"] == CONNECTED
        ok(f"súbeh + /kurzy/hadzana-20: PRE-MATCH má {len(pre['matches'])} zápasov, LIVE beží")

        # ---------------------------------------------------------- nevybraný detail sa ignoruje
        detailA = browser.open(MOCK + DETAIL_A + "?delay=300")
        _wait_hits("/rest/offer/v3/matches/8424987", 1, "detail 8424987")
        time.sleep(1.5)                              # dobeh CDP udalostí; zdroj nesmie vzniknúť nikdy
        st = receiver.status()
        tabA = None
        assert not _record_path_requests(record, "/rest/offer/v3/matches/8424987")
        pre = _prematch(receiver)
        assert 2766116568 not in _prematch_odds(pre)  # dodatočný totals trh, nie víťaz už načítaný zo zoznamu
        ok("nevybraný detail: karta sa nesleduje, REST detailu sa nepreposiela")

        # ---------------------------------------------------------- explicitný výber + reload
        gens_before = {(x["path"], x["tab_id"]): x["generation"] for x in receiver.status()["sources"]}
        act(detailA, "watch", DETAIL_A)
        srcA = _wait_source(receiver, DETAIL_A, "explicitný výber detailu")
        assert srcA[0]["generation"] == 1, srcA
        tabA = srcA[0]["tab_id"]
        act(detailA, "reload", DETAIL_A)
        pre = _wait_prematch(receiver, lambda p: all(_prematch_odds(p).get(o) == odd for o, odd in KNOWN_OPPS.items()),
                             "kurzy vybraného detailu")
        st = receiver.status()
        assert st["status"] == CONNECTED
        assert not [c for c in pre["coverage"]
                    if c.get("source", {}).get("path") not in ("/kurzy", "/kurzy/hadzana-20", DETAIL_A)], pre["coverage"]
        for (path, tab_id), gen in gens_before.items():
            now = next(x["generation"] for x in st["sources"] if x["path"] == path and x["tab_id"] == tab_id)
            assert now == gen, (path, gen, now)
        ok("explicitný výber + reload: detail pridaný k ostatným, ostatné generácie nezmenené")

        # ---------------------------------------------------------- suffixový detail: Watch+Reload, podpohľad, cudzí zápas
        act(sfx, "watch", DETAIL_A_SUFFIX)
        src_sfx = _wait_source(receiver, DETAIL_A_SUFFIX, "explicitný výber suffixového detailu")
        sfx_tab = src_sfx[0]["tab_id"]
        assert src_sfx[0]["generation"] == 1, src_sfx
        state = active_state(sfx, DETAIL_A_SUFFIX)
        assert state["active"]["kind"] == "detail" and state["active"]["watched"] is True \
            and state["active"]["selected"] == DETAIL_A_SUFFIX, state["active"]
        act(sfx, "reload", DETAIL_A_SUFFIX)
        _wait_tab_requests(record, sfx_tab, "/rest/offer/v3/matches/8424987",
                           lambda rows: any(x[0] == "detail" and x[1] == 200 for x in rows),
                           "detail preposlaný zo suffixovej karty")
        pre = _wait_prematch(receiver, lambda p: _detail_cells_present(p, expected_detail) and any(
            c.get("endpoint") == "detail" and c.get("request_path") == "/rest/offer/v3/matches/8424987"
            and c.get("source", {}).get("tab_id") == sfx_tab
            and c.get("source", {}).get("path") == DETAIL_A_SUFFIX for c in p["coverage"]),
            "všetky natívne trhy suffixového detailu")
        assert not pre["usable"]
        ok(f"suffixový detail po Watch+Reload: {len(expected_detail)} natívnych príležitostí (trhy aj podmienky)")

        sub_hits = _mock("/control/state")["hits"].get("/rest/offer/v3/matches/8424987", 0)
        sfx_session = browser.attach_session(sfx)
        browser.evaluate(sfx_session, "setTimeout(() => { location.href = %s; }, 0)"
                         % json.dumps(DETAIL_A + "?delay=300"))
        _wait_source(receiver, DETAIL_A, "rovnaký zápas v inom podpohľade", generation=2, tab_id=sfx_tab)
        _wait_hits("/rest/offer/v3/matches/8424987", sub_hits + 1, "detail po prechode na podpohľad")
        state = active_state(sfx, DETAIL_A)
        assert state["active"]["kind"] == "detail" and state["active"]["watched"] is True \
            and state["active"]["selected"] == DETAIL_A, state["active"]
        _wait_tab_requests(record, sfx_tab, "/rest/offer/v3/matches/8424987",
                           lambda rows: any(x[0] == "detail" and x[1] == 200 and x[2] == 2 for x in rows),
                           "detail druhej generácie po podpohľade")
        ok("podpohľad toho istého zápasu drží výber (generácia 2, bez nového Watch)")

        foreign_111 = len(_record_path_requests(record, "/rest/offer/v3/matches/111111"))
        browser.evaluate(sfx_session, "setTimeout(() => { location.href = %s; }, 0)"
                         % json.dumps(DETAIL_B + "?delay=300"))
        wait_for(receiver, lambda s: not any(x["tab_id"] == sfx_tab for x in s["sources"]),
                 "cudzí zápas zruší výber a zdroj")
        time.sleep(1.5)                       # dobeh CDP udalostí
        assert len(_record_path_requests(record, "/rest/offer/v3/matches/111111")) == foreign_111, \
            "cudzí nevybraný detail preposlal REST"
        assert not _record_tab_requests(record, sfx_tab, "/rest/offer/v3/matches/111111"), \
            "karta po prechode na cudzí zápas preposiela"
        state = active_state(sfx, DETAIL_B)
        assert state["active"]["kind"] == "detail" and state["active"]["watched"] is False \
            and state["active"]["selected"] is None, state["active"]
        browser.close_tab(sfx)
        ok("prechod na iný zápas zruší výber: zdroj končí, nič sa nepreposiela")

        # ---------------------------------------------------------- druhý detail: ignorovaný, potom pridaný
        detailB = browser.open(MOCK + DETAIL_B + "?delay=300")
        _wait_hits("/rest/offer/v3/matches/111111", 1, "detail 111111")
        time.sleep(1.5)
        st = receiver.status()
        assert not any(x["path"] == DETAIL_B for x in st["sources"]), st["sources"]
        assert not _record_path_requests(record, "/rest/offer/v3/matches/111111")
        ok("druhý nevybraný detail (404) sa ignoruje")
        act(detailB, "watch", DETAIL_B)
        srcB = _wait_source(receiver, DETAIL_B, "výber druhého detailu")
        tabB = srcB[0]["tab_id"]
        assert tabB != tabA
        act(detailB, "reload", DETAIL_B)
        # Pred prvou cenovou snímkou je zdroj WAITING_SNAPSHOT, inak STALE.
        # Rozhoduje spracovaná chyba a izolácia ostatných kurzov, nie poradie TOP/404.
        wait_for(receiver, lambda s: any(endpoint == "detail" and status == 404
                                        for endpoint, status, _ in _record_tab_requests(
                                            record, tabB, "/rest/offer/v3/matches/111111")),
                 "spracovaná 404 druhého detailu")
        pre = _prematch(receiver)
        assert all(match["match_id"] != 111111 for match in pre["matches"]), \
            "neplatný detail nesmie vytvoriť fiktívny zápas"
        assert all(_prematch_odds(pre).get(o) == odd for o, odd in KNOWN_OPPS.items()), \
            "prvý detail zmizol po pridaní druhého"
        assert receiver.status()["status"] == CONNECTED
        ok("vybrané detaily sa pridávajú, nenahrádzajú (prvý drží kurzy, druhý 404 v zdrojoch)")

        # ---------------------------------------------------------- unwatch a zatvorenie zdroja
        act(detailA, "unwatch", DETAIL_A)
        wait_for(receiver, lambda s: not any(x["path"] == DETAIL_A for x in s["sources"]), "odpojenie detailu")
        pre = _wait_prematch(receiver, lambda p: 2766116568 not in _prematch_odds(p) and p["matches"],
                             "zmiznutie detailu")
        assert 2766116577 in _prematch_odds(pre), "prehľadové kurzy zápasu sa nesmú stratiť s detailom"
        assert receiver.status()["status"] == CONNECTED
        ok("unwatch zastaví len aktuálnu kartu; LIVE aj zoznamy bežia ďalej")

        browser.close_tab(list_tab)
        wait_for(receiver, lambda s: not any(x["path"] == "/kurzy" for x in s["sources"]), "zatvorenie zoznamu")
        st = receiver.status()
        assert st["status"] == CONNECTED
        pre = _prematch(receiver)
        assert pre["matches"], "športová ponuka zmizla so zatvoreným zoznamom"
        assert not [c for c in pre["coverage"] if c.get("source", {}).get("path") == "/kurzy"], pre["coverage"]
        ok("zatvorenie zdroja nepoškodí ostatné (LIVE CONNECTED, šport drží snímky)")

        # ---------------------------------------------------------- navigácia zahodí dobehnutú odpoveď
        slow = browser.open(MOCK + DETAIL_A + "?delay=60000&slow_detail=1")
        act(slow, "watch", DETAIL_A, not_tab=tabA)
        src_slow = _wait_source(receiver, DETAIL_A, "watch pomalého detailu")
        slow_tab = src_slow[0]["tab_id"]
        slow_session = browser.attach_session(slow)
        before_hits = _mock("/control/state")["hits"].get("/rest/offer/v3/matches/8424987", 0)
        browser.evaluate(slow_session, "void loadRest()")
        _wait_hits("/rest/offer/v3/matches/8424987", before_hits + 1, "požiadavka vybraného detailu pred navigáciou")
        browser.evaluate(slow_session, "setTimeout(() => { location.href = '/kurzy/hadzana-20?offer=20'; }, 0)")
        # nová karta, nezávislý zdroj (unikátne tab_id overí aj izoláciu zdrojov)
        nav = _wait_source(receiver, "/kurzy/hadzana-20", "navigácia na zoznam", generation=2, tab_id=slow_tab)
        _wait_prematch(receiver, lambda p: any(c.get("source", {}).get("tab_id") == slow_tab
                      and c.get("source", {}).get("generation") == 2
                      and c.get("endpoint") == "offer" for c in p["coverage"]), "nová ponuka pred dobehnutím detailu")
        _mock("/control/release-slow?kind=detail")
        _wait_slow_detail()
        st = receiver.status()
        row = next(x for x in st["sources"] if x["tab_id"] == slow_tab)
        assert row["generation"] == 2 and row["path"] == "/kurzy/hadzana-20" \
            and row["status"] == "SNAPSHOT_ONLY", row
        assert not _record_tab_requests(record, slow_tab, "/rest/offer/v3/matches/8424987"), \
            "dobehnutá odpoveď prenikla do novej generácie"
        ok("navigácia zahodí dobehnutú odpoveď starej generácie (zdroj zdravý, bez úniku)")

        # ---------------------------------------------------------- stará ponuka po navigácii sa zahodí
        slow_offer = browser.open(MOCK + "/kurzy?delay=60000&slow_offer_scope=6021")
        src_offer = _wait_source(receiver, "/kurzy", "watch pomalého zoznamu")
        offer_tab = src_offer[0]["tab_id"]
        offer_session = browser.attach_session(slow_offer)
        before_hits = _mock("/control/state")["hits"].get("/rest/offer/v2/offer", 0)
        browser.evaluate(offer_session, "void loadRest()")
        _wait_hits("/rest/offer/v2/offer", before_hits + 1, "požiadavka pôvodnej ponuky pred navigáciou")
        browser.evaluate(offer_session, "setTimeout(() => { location.href = '/kurzy/hadzana-20?offer=20'; }, 0)")
        _wait_source(receiver, "/kurzy/hadzana-20", "navigácia po pomalej ponuke",
                     generation=2, tab_id=offer_tab)
        _wait_prematch(receiver, lambda p: any(
            c.get("request_path") == "/rest/offer/v2/offer"
            and c.get("source", {}).get("tab_id") == offer_tab for c in p["coverage"]),
            "ponuka novej generácie")
        _mock("/control/release-slow?kind=offer")
        _wait_slow_offer()
        time.sleep(1.0)                              # dobeh CDP udalostí po oneskorenej odpovedi
        st = receiver.status()
        row = next(x for x in st["sources"] if x["tab_id"] == offer_tab)
        assert row["generation"] == 2 and row["path"] == "/kurzy/hadzana-20" \
            and row["status"] == "SNAPSHOT_ONLY", row
        assert "slow-offer-not-forwarded" not in record.read_text(encoding="utf-8"), \
            "stará odpoveď ponuky prenikla do novej generácie"
        ok("stará ponuka po navigácii sa zahodí (nová generácia má vlastnú ponuku, bez úniku)")

        # ---------------------------------------------------------- reštart receivera so zdrojmi
        browser.close_tab(detailA)
        browser.close_tab(detailB)
        receiver.restart()
        wait_for(receiver, lambda s: s["status"] == CONNECTED and any(
            x["mode"] == "live" and x["status"] == CONNECTED for x in s["sources"]),
            "reštart receivera so zdrojmi", timeout=40)
        st = receiver.status()
        modes = sorted(x["mode"] for x in st["sources"])
        assert modes.count("prematch") >= 2 and "live" in modes, st["sources"]
        assert sum(x["mode"] == "live" and x["status"] == CONNECTED for x in st["sources"]) == 1, st["sources"]
        pre = _prematch(receiver)
        assert pre["status"] == "WAITING_SNAPSHOT" and pre["matches"] == [] and not pre["usable"], pre
        assert parse_snapshot(pre, {"soccer", "handball"}) == []
        _odds_equal_to_mock(receiver)
        ok("po reštarte: LIVE obnovené resyncom, PRE-MATCH bez fantómových snímok (žiadne autopollovanie)")
        _assert_no_secrets(record, "súbeh kariet")
        ok("ani súbeh kariet nepreposlal súkromné dáta ani neznáme WS rámce")

        # ---------------------------------------------------------- merací režim kapacity
        assert not [e for e in _record_entries(record) if e.get("channel") == "measure"], \
            "meranie beží bez zapnutia"
        ok("merací režim predvolene vypnutý: záznam neobsahuje meracie správy")

        def popup_set_measure(on: bool) -> None:
            popup_message("state")
            browser.evaluate(popup_session, "(() => { const b = document.getElementById('measure');"
                             " b.checked = %s; b.dispatchEvent(new Event('change')); })()"
                             % ("true" if on else "false"))
            deadline = time.time() + 10
            while True:
                st = popup_message("state")
                if st["settings"]["measure"] is on:
                    return
                assert time.time() < deadline, "merací režim sa neprepol"

        with mock.lock:
            mock.live_detail_override = {}  # počiatočná LM bez driftu závislého od počtu starších načítaní
        popup_set_measure(True)
        ok("merací režim zapnutý cez popup")

        live_detail = browser.open(MOCK + "/live/zapas/mock-test/8736661?delay=300")
        _wait_source(receiver, "/live/zapas/mock-test/8736661", "auto-watch LIVE detailu", mode="live")
        act(live_detail, "add-test", "/live/zapas/mock-test/8736661")
        state = active_state(live_detail, "/live/zapas/mock-test/8736661")
        assert state["active"]["kind"] == "live-detail" and state["active"]["testMatch"] == "8736661", state["active"]
        assert "8736661" in state["testMatches"], state["testMatches"]
        test_tab_id = state["active"]["id"]
        ok("testovací zápas vybraný explicitne (LIVE detail)")

        def capacity(st: dict) -> dict:
            return st["capacity"]

        def test_match(st: dict):
            for src in capacity(st)["sources"]:
                if src["tab_id"] != test_tab_id:
                    continue
                for tm in src["test_matches"]:
                    if tm["match_id"] == 8736661:
                        return tm
            return None

        act(live_detail, "reload", "/live/zapas/mock-test/8736661")
        st = wait_for(receiver, lambda s: (test_match(s) or {}).get("snapshots")
                      and capacity(s)["session"]["join_requested"] >= 1
                      and capacity(s)["session"]["rooms_with_observed_updates"] >= 1,
                      "meracia snímka, prijatá udalosť a heartbeat")
        tm = test_match(st)
        assert tm["snapshots"][0]["cells"] == 9 and tm["snapshots"][0]["active_cells"] == 8, tm
        assert tm["unknown_count"] == 0 and tm["state"] in ("FULL", "CURRENT"), tm
        session = capacity(st)["session"]
        assert session["join_requested"] >= 1 and session["joins_by_room"].get("ODDS", 0) >= 1, session
        assert session["rooms_with_observed_updates"] >= 1, session
        ok(f"meranie: odbery {session['join_requested']}, miestnosti s aktualizáciami "
           f"{session['rooms_with_observed_updates']}, LM snímka {tm['snapshots'][0]['cells']} buniek")

        # REST snímka ani heartbeat nedokazujú doručenie neskoršieho UO rámca.
        _mock("/control/uo?match=8736661&odd=1.10")
        wait_for(receiver, lambda s: (test_match(s) or {}).get("uo_messages", 0) >= 1,
                 "prijaté UO testovacieho zápasu")

        measure_rows = [e["message"] for e in _record_entries(record) if e.get("channel") == "measure"]
        ws_test = [m for m in measure_rows if m.get("type") == "ws_test"]
        assert ws_test, "meracie správy ws_test chýbajú"
        assert all(m["match_id"] == 8736661 for m in ws_test), ws_test[:2]
        assert all(m["event"] in ("UO", "LM") for m in ws_test), ws_test
        assert any(m["event"] == "UO" for m in ws_test), "UO rámec sa nezachytil"
        assert not [m for m in ws_test if m["match_id"] == 8424987], "nevybraný zápas preposlal obsah"
        assert any(m.get("type") == "rest_measure" for m in measure_rows), "LM telo sa nezachytilo"
        assert any(m.get("type") == "ns_join" and m.get("room") == "ODDS" for m in measure_rows), "JOIN_ROOM chýba"
        ok("obsahy UO/LM len pre vybraný testovací zápas; JOIN_ROOM a namespaces sa merajú")

        with mock.lock:
            mock.live_detail_override = {"odds": {2767577023: 1.10, 2768000001: 1.70}}
        act(live_detail, "reload", "/live/zapas/mock-test/8736661")
        st = wait_for(receiver, lambda s: (test_match(s) or {}).get("state") == "DRIFT", "kontrolná snímka a drift")
        tm = test_match(st)
        assert tm["drift"] == {"changed": 2, "covered": 1, "missed_count": 1, "missed": [2768000001]}, tm["drift"]
        ok("kontrolné porovnanie: UO pokrylo 1 zmenu, 1 nepozorovaná (rohy) = drift")

        st = receiver.status()
        session = capacity(st)["session"]
        assert session["http"]["403"] >= 1, session
        assert any(any(r.get("status") == 403 for r in (src.get("http_log") or []))
                   for src in capacity(st)["sources"]), capacity(st)["sources"]
        ok("HTTP 403 z nesledovaného endpointu sa zaznamenal")

        browser.open(MOCK + "/live?delay=300&deny_ws=1")
        wait_for(receiver, lambda s: capacity(s)["session"]["ws"]["refused"] >= 1, "odmietnuté WS pripojenie")
        ok("odmietnuté WebSocket pripojenie sa zaznamenalo")

        assert receiver.status()["status"] == "CONNECTED"
        _assert_no_secrets(record, "merací režim")
        ok("merací režim nemenil LIVE stav a nepreposlal nepovolené dáta")

        popup_set_measure(False)
        st = popup_message("state")
        assert st["settings"]["measure"] is False
        ok("merací režim vypnutý")
    finally:
        browser.quit()
        mock_server.shutdown()
        receiver.server.shutdown()
        receiver.rx.stop()
        if sys.exc_info()[0] is None:
            shutil.rmtree(tmp, ignore_errors=True)
        else:
            print(f"E2E zlyhal; zaznam a profil ponechane v {tmp}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m surebet.tipsport_feed.e2e", description=__doc__.splitlines()[0])
    ap.add_argument("--chrome", default=find_chrome(), help="Chrome for Testing (bežný Chrome nevie --load-extension)")
    ap.add_argument("--headed", action="store_true", help="viditeľné okno namiesto headless")
    args = ap.parse_args(argv)
    if not args.chrome:
        print("Chýba Chrome for Testing: npx @puppeteer/browsers install chrome@stable alebo --chrome CESTA")
        return 2
    print(f"E2E rozšírenia proti mocku ({args.chrome.split('/')[-1]}):")
    run(args.chrome, args.headed)
    print("E2E prešiel ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
