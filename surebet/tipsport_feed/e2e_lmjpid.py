"""Chrome E2E ručného LMJPID merania LIVE detailu proti localhost devmocku (nikdy Tipsport).

python -m surebet.tipsport_feed.e2e_lmjpid [--chrome CESTA] [--headed] [--clean]

Scenár A (legacy automatická vetva): spustí skutočný automatický MID/UO beh (skrátený konfiguráciou)
a počas jeho merania doručí syntetické LMJPID LM rámce vlastnému hlavnému prehľadu. Overuje, že surový
obsah LM rámcov sa zachytí aj vtedy, keď existuje LIVE test (mechanism "mid_uo") – natívne tvarované
JSON-Patch aktualizácie, neznáma schéma, medzera vo verziách (102 → 107) a odhlásenie
namespace. Automatický beh sa potom zruší a LIVE stav musí ostať zdravý.

Scenár B (ručný LMJPID): skutočné ovládanie popupu – meranie, výber a obnovenie LIVE prehľadu
(capture_start), viazanie prehľadu, pridanie testu na detaile, úvodná snímka, LM aktualizácia,
kontrolná snímka (live_lm_control), fyzické zatvorenie detailu, missing update (zmena len v kontrolnom
tele bez LM rámca), LM aktualizácia z viazaného prehľadu po zatvorení, ukončenie intervalu, kontrolný
detail a uloženie reportu vrátane offline prehratia uložených dôkazov.

Všetky LMJPID LM rámce sú **syntetické** (devmock) a nič nehovoria o natívnom WebSocket formáte
Tipsportu. Test používa výhradne localhost adresy a skutočné tlačidlá popupu rozšírenia.

Artefakty (snímky obrazovky popupu a reportu, cesty reportov, záznam) sa ukladajú do pracovného
adresára, ktorý sa vypíše na konci (predvolene sa neodstraňuje; ``--clean`` ho po úspechu zmaže).
"""
from __future__ import annotations

import argparse
import base64
import json
import shutil
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

from . import devmock
from .e2e import (Browser, EXTENSION_DIR, MOCK, MOCK_PORT, RX_PORT, Receiver, find_chrome, wait_for,
                  _assert_no_secrets, _record_entries)
from .match_experiment import analyze_record

LIVE_PATH = "/live/zapas/tenis-jianu-filip-cristian-wagner-alexander/8736661"
MATCH_ID = 8736661
COVERED_CELL = 2768100001     # handicap -1.5: 2.4 → LM 101 2.65 → LM 102 2.8
MISSED_CELL = 2768100002      # +1.5: zmena iba v kontrolnom tele bez LM rámca (missing update)
MEASURE_MS = 15000            # skrátený interval automatického behu v scenári A (produkcia 900000)
SETUP_MS = 20000              # skrátený limit prípravy (produkcia 60000)
CONFIG = f"""export const CONFIG = {{
  origin: "{MOCK}", wsPrefix: "ws://127.0.0.1:{MOCK_PORT}/socket.io/", receiverUrl: "http://127.0.0.1:{RX_PORT}",
  autoResyncDefault: false, measureDefault: false, resyncAfterMs: 2000, resyncMinGapMs: 4000,
  autoMeasureDurationMs: {MEASURE_MS}, autoMeasureSetupTimeoutMs: {SETUP_MS},
}};
"""


class LmBrowser(Browser):
    """Browser s CDP príkazmi v rámci session – snímky obrazovky pre dôkazné artefakty."""

    def session_cmd(self, session_id: str, method: str, **params):
        self._id += 1
        self.ws.send(json.dumps({"sessionId": session_id, "id": self._id, "method": method, "params": params}))
        while True:
            message = json.loads(self.ws.recv())
            if message.get("id") == self._id and message.get("sessionId") == session_id:
                if "error" in message:
                    raise RuntimeError(f"{method}: {message['error']}")
                return message["result"]

    def screenshot(self, session_id: str, path: Path, *, width: int = 420, height: int = 1100) -> None:
        self.session_cmd(session_id, "Emulation.setDeviceMetricsOverride", width=width, height=height,
                         deviceScaleFactor=1, mobile=False)
        data = self.session_cmd(session_id, "Page.captureScreenshot", format="png", captureBeyondViewport=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(base64.b64decode(data["data"]))


def popup_state(browser: LmBrowser, session: str) -> dict:
    return browser.evaluate(session, "(async () => await chrome.runtime.sendMessage({type:'state'}))()")


def capture_alerts(browser: LmBrowser, session: str) -> None:
    browser.evaluate(session, "(() => { window.__alerts = window.__alerts || []; "
                              "window.alert = (message) => { window.__alerts.push(String(message)); }; return true; })()")


def alerts(browser: LmBrowser, session: str) -> list:
    return browser.evaluate(session, "window.__alerts || []") or []


def wait_ready(browser: LmBrowser, session: str, expression: str, what: str, timeout: float = 20) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            if browser.evaluate(session, expression):
                return
        except RuntimeError:
            pass
        if time.monotonic() > deadline:
            raise AssertionError(f"{what}: popup nie je pripravený do {timeout} s; hlásenia {alerts(browser, session)!r}")
        time.sleep(0.15)


def click_button(browser: LmBrowser, session: str, button: str, what: str, timeout: float = 20) -> None:
    wait_ready(browser, session,
               "(() => { const b = document.getElementById(%s); return !!b && !b.disabled; })()" % json.dumps(button),
               what, timeout)
    browser.evaluate(session, "document.getElementById(%s).click()" % json.dumps(button))


def activate(browser: LmBrowser, session: str, target_id: str, path: str, timeout: float = 15) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        browser.activate(target_id)
        time.sleep(0.25)
        state = popup_state(browser, session)
        if (state.get("active") or {}).get("path") == path:
            return state
        if time.monotonic() > deadline:
            raise AssertionError(f"popup nevidí aktívnu kartu {path}: {(state.get('active') or {})!r}")


def wait_auto(browser: LmBrowser, session: str, pred, what: str, timeout: float = 120) -> dict:
    deadline = time.monotonic() + timeout
    last = {}
    while time.monotonic() < deadline:
        last = (popup_state(browser, session) or {}).get("autoTest") or {}
        if pred(last):
            return last
        time.sleep(0.2)
    raise AssertionError(f"{what}: autoTest={last!r}")


def wait_test(browser: LmBrowser, session: str, pred, what: str, timeout: float = 30) -> dict:
    deadline = time.monotonic() + timeout
    last = {}
    while time.monotonic() < deadline:
        state = popup_state(browser, session) or {}
        last = ((state.get("testMatches") or {}).get(str(MATCH_ID))) or {}
        if pred(last):
            return state
        time.sleep(0.2)
    raise AssertionError(f"{what}: test={last!r}, hlásenia {alerts(browser, session)!r}")


def tab_exists(browser: LmBrowser, session: str, tab_id) -> bool:
    if not isinstance(tab_id, int):
        return False
    return bool(browser.evaluate(session, "(async () => { try { await chrome.tabs.get(%d); return true; } "
                                 "catch (error) { return false; } })()" % tab_id))


def set_measure(browser: LmBrowser, session: str, on: bool) -> None:
    browser.evaluate(session, "(() => { const b = document.getElementById('measure'); b.checked = %s; "
                              "b.dispatchEvent(new Event('change')); })()" % ("true" if on else "false"))
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if (popup_state(browser, session)["settings"]["measure"]) is on:
            return
        time.sleep(0.2)
    raise AssertionError("merací režim sa neprepol cez popup")


def measure_rows(record: Path) -> list[dict]:
    return [entry for entry in _record_entries(record) if entry.get("channel") == "measure"]


def wait_rows(record: Path, pred, what: str, timeout: float = 20) -> list[dict]:
    deadline = time.monotonic() + timeout
    rows: list[dict] = []
    while time.monotonic() < deadline:
        rows = measure_rows(record)
        if pred(rows):
            return rows
        time.sleep(0.2)
    raise AssertionError(f"{what}: dôkazy neprišli do {timeout} s")


def frame_payload(entry: dict) -> list:
    frame = entry["message"]["frame"]
    return json.loads(frame[frame.index("["):])


def lm_frames(rows: list[dict], tab_id: int | None = None) -> list[dict]:
    found = [entry for entry in rows if entry["message"].get("type") == "ws_test"
             and entry["message"].get("event") == "LM"]
    if tab_id is not None:
        found = [entry for entry in found if (entry.get("source") or {}).get("tab_id") == tab_id]
    return found


def lm_entries(rows: list[dict], tab_id: int | None = None) -> list[tuple]:
    """(version, patch entry) z každého zachyteného verzovaného LM rámca."""
    entries = []
    for entry in lm_frames(rows, tab_id):
        payload = frame_payload(entry)
        if len(payload) != 2 or payload[0] != "LM" or not isinstance(payload[1], dict):
            continue
        if isinstance(payload[1].get("patch"), list):
            entries.append((payload[1].get("version"), payload[1]))
    return entries


def cell_odd(value: dict, cell_id: int):
    for table in value["eventTables"]:
        for box in table.get("boxes") or []:
            for cell in box.get("cells") or []:
                if cell.get("id") == cell_id:
                    return cell.get("odd")
    return None


def cell_path(value: dict, cell_id: int):
    for table_index, table in enumerate(value["eventTables"]):
        for box_index, box in enumerate(table.get("boxes") or []):
            for cell_index, cell in enumerate(box.get("cells") or []):
                if cell.get("id") == cell_id:
                    return f"/eventTables/{table_index}/boxes/{box_index}/cells/{cell_index}/odd"
    return None


def detail_snapshot_value(entry: dict) -> dict:
    return entry["message"]["body"]["matchPatches"]["patches"][0]["value"]


def detail_snapshots(rows: list[dict], tab_id: int) -> list[dict]:
    return [entry for entry in rows
            if entry["message"].get("type") == "live_snapshot"
            and (entry.get("source") or {}).get("tab_id") == tab_id
            and entry["message"].get("status") == 200
            and isinstance(entry["message"].get("body"), dict)]


def find_target(browser: LmBrowser, fragment: str, timeout: float = 20) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for target in browser.cmd("Target.getTargets")["targetInfos"]:
            if target["type"] == "page" and fragment in target["url"]:
                return target["targetId"]
        time.sleep(0.2)
    raise AssertionError(f"karta s adresou {fragment!r} sa nenašla")


def scenario_legacy(browser: LmBrowser, receiver: Receiver, mock, record: Path, root: Path) -> tuple:
    print("Scenár A: surové LMJPID LM rámce počas legacy automatického behu (MID/UO)")
    with mock.lock:
        mock.live_denied_probe = False
        mock.live_lmjpid_overview = True
        mock.live_mid_mode = "join"
        mock.live_detail_override = {}
        mock.deny_live_detail = False
        mock.live_detail_invalid = False
    popup = browser.open_popup()
    session = browser.attach_session(popup)
    browser.wait_dom_ready(session, "!!document.getElementById('auto-start')")
    capture_alerts(browser, session)

    foreign = browser.open(MOCK + "/live?socket_role=foreign&delay=200")
    wait_for(receiver, lambda st: any(s["path"] == "/live" and s["mode"] == "live" for s in st["sources"]),
             "cudzia LIVE karta pripojená", timeout=20)
    foreign_tab = next(s["tab_id"] for s in receiver.status()["sources"]
                       if s["path"] == "/live" and s["mode"] == "live")

    assert (popup_state(browser, session) or {}).get("settings", {}).get("autoResync") is False
    browser.evaluate(session, "(() => { const i = document.getElementById('auto-match-url'); i.value = %s; "
                              "i.dispatchEvent(new Event('input', {bubbles: true})); })()" % json.dumps(MOCK + LIVE_PATH))
    browser.evaluate(session, "document.getElementById('auto-start').click()")
    auto = wait_auto(browser, session, lambda a: a.get("phase") == "measuring" and a.get("experiment_id"),
                     "automatický beh vo fáze merania")
    experiment_id = auto["experiment_id"]
    overview_tab = auto["overview_tab_id"]
    state = popup_state(browser, session)
    test = (state.get("testMatches") or {}).get(str(MATCH_ID))
    assert test and test.get("experiment_id") == experiment_id and test.get("mechanism") == "mid_uo", test
    assert tab_exists(browser, session, foreign_tab), "cudziu kartu beh zatvoril"
    assert mock.wait_lmjpid(MATCH_ID, timeout=20, roles={"overview"}), "vlastný prehľad autobehu nemá LMJPID"

    # Syntetické LMJPID LM prípady idú len vlastnému hlavnému prehľadu automatického behu.
    assert mock.live_lm_patch(version=101, cells={COVERED_CELL: 2.65}, roles={"overview"}) >= 1
    assert mock.live_lm_patch(version=102, cells={COVERED_CELL: 2.8}, roles={"overview"}) >= 1
    assert mock.live_lm_unknown(roles={"overview"}) >= 1
    assert mock.live_lm_patch(version=107, cells={MISSED_CELL: 1.95}, roles={"overview"}) >= 1  # medzera 102 → 107
    assert mock.live_lm_disconnect(MATCH_ID) >= 1

    rows = wait_rows(record, lambda rs: len(lm_frames(rs, overview_tab)) >= 4, "LM rámce legacy vetvy")
    auto_frames = lm_frames(rows, overview_tab)
    assert all(entry["message"]["match_id"] == MATCH_ID for entry in auto_frames), auto_frames
    assert all(entry["message"]["namespace"] == f"LMJPID{MATCH_ID}sk" for entry in auto_frames), auto_frames
    entries = lm_entries(rows, overview_tab)
    versions = [version for version, _ in entries]
    assert any(version == 101 and any(op.get("value") == 2.65 and op.get("path", "").endswith("/odd")
                                      for op in item["patch"]) for version, item in entries), entries
    assert any(version == 102 and any(op.get("value") == 2.8 and op.get("path", "").endswith("/odd")
                                      for op in item.get("patch", [])) for version, item in entries), entries
    payloads = [frame_payload(entry) for entry in auto_frames]
    assert any(len(payload) == 2 and payload[1] == {"unknown": [1, 2]} for payload in payloads), payloads
    assert any(version == 107 for version in versions), entries
    assert not [version for version in versions if version in (103, 104, 105, 106)], "medzera vo verziách"
    assert any(entry["message"].get("kind") == "disconnect"
               and (entry["message"].get("namespace") or "").startswith("LMJPID")
               and (entry.get("source") or {}).get("tab_id") == overview_tab for entry in rows), "ns_seen odhlásenie"
    _assert_no_secrets(record, "scenár A")
    print(f"  ✓ legacy vetva: {len(auto_frames)} surových LM rámcov vlastného prehľadu "
          f"(natívny patch, neznáma schéma, medzera verzií, odhlásenie namespace)")

    click_button(browser, session, "auto-cancel", "tlačidlo Zastaviť test")
    auto = wait_auto(browser, session, lambda a: a.get("phase") in ("aborted", "complete", "error"),
                     "zrušený automatický beh", timeout=60)
    deadline = time.monotonic() + 20
    owned = [auto.get(key) for key in ("overview_tab_id", "detail_tab_id", "control_tab_id")]
    while time.monotonic() < deadline and any(tab_exists(browser, session, tab_id) for tab_id in owned):
        time.sleep(0.2)
    assert not any(tab_exists(browser, session, tab_id) for tab_id in owned), auto
    wait_for(receiver, lambda st: st["status"] == "CONNECTED", "LIVE stav po zrušení", timeout=30)
    assert receiver.status()["sources"] and any(s["tab_id"] == foreign_tab and s["status"] == "CONNECTED"
                                                for s in receiver.status()["sources"]), "cudzia karta poškodená"
    assert not alerts(browser, session), alerts(browser, session)
    print("  ✓ automatický beh zrušený, vlastné karty zavreté, cudzia LIVE karta zdravá")
    return session, foreign, foreign_tab


def scenario_manual(browser: LmBrowser, receiver: Receiver, mock, record: Path, root: Path,
                    artifacts: dict, session: str, foreign: str, foreign_tab: int) -> None:
    print("Scenár B: ručný LMJPID test – výber prehľadu, otvorený detail, kontrolná snímka, report")
    browser.close_tab(foreign)
    wait_for(receiver, lambda st: not any(s["tab_id"] == foreign_tab for s in st["sources"]),
             "zatvorenie cudzej karty", timeout=15)
    with mock.lock:
        mock.live_denied_probe = False
        mock.live_lmjpid_overview = True
        mock.live_detail_override = {}        # úvodná snímka = čistá fixture (verzia 100)
        mock.patches_served = 0

    set_measure(browser, session, True)
    assert (popup_state(browser, session) or {}).get("settings", {}).get("autoResync") is False
    overview = browser.open(MOCK + "/live?delay=200")
    wait_for(receiver, lambda st: any(s["path"] == "/live" and s["mode"] == "live" and s["status"] == "CONNECTED"
                                      for s in st["sources"]), "vlastný LIVE prehľad", timeout=30)
    state = activate(browser, session, overview, "/live")
    overview_tab = state["active"]["id"]
    click_button(browser, session, "watch", "tlačidlo Sledovať aktívnu kartu (prehľad)")
    click_button(browser, session, "bind-sport", "tlačidlo Zvoliť kartu pre test")
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        bound = (popup_state(browser, session) or {}).get("liveOverviewSource") or {}
        if bound.get("tab_id") == overview_tab and bound.get("path") == "/live":
            break
        time.sleep(0.2)
    else:
        raise AssertionError(f"LIVE prehľad sa neviazal: {alerts(browser, session)!r}")
    click_button(browser, session, "reload", "tlačidlo Obnoviť prehľad (capture_start)")
    rows = wait_rows(record, lambda rs: any(entry["message"].get("type") == "live_socket"
                                            and entry["message"].get("state") == "capture_start"
                                            and (entry.get("source") or {}).get("tab_id") == overview_tab
                                            for entry in rs), "capture_start značka")
    capture = [entry for entry in rows if entry["message"].get("type") == "live_socket"
               and entry["message"].get("state") == "capture_start"
               and (entry.get("source") or {}).get("tab_id") == overview_tab][-1]
    assert capture["message"].get("socket") is None, capture["message"]
    wait_rows(record, lambda rs: any(entry["message"].get("type") == "live_socket"
                                     and entry["message"].get("state") in ("open", "handshake")
                                     and entry["message"].get("seq", 0) > capture["message"]["seq"]
                                     and (entry.get("source") or {}).get("tab_id") == overview_tab
                                     for entry in rs), "spojenie prehľadu po obnove")
    print("  ✓ capture_start pred obnovou prehľadu a nové Engine.IO spojenie po nej")

    detail = browser.open(MOCK + LIVE_PATH + "?delay=300")
    wait_for(receiver, lambda st: any(s["path"] == LIVE_PATH and s["mode"] == "live" for s in st["sources"]),
             "vlastný LIVE detail", timeout=30)
    state = activate(browser, session, detail, LIVE_PATH)
    detail_tab = state["active"]["id"]
    assert state["active"]["kind"] == "live-detail", state["active"]
    click_button(browser, session, "watch", "tlačidlo Sledovať aktívnu kartu (detail)")
    click_button(browser, session, "add-test", "tlačidlo pridať testovací zápas")
    state = wait_test(browser, session, lambda t: t.get("mechanism") == "lmjpid" and t.get("experiment_id"),
                      "založený LMJPID test")
    test = state["testMatches"][str(MATCH_ID)]
    experiment_id = test["experiment_id"]
    assert test["overview_tab_id"] == overview_tab and test["detail_tab_id"] == detail_tab, test
    assert test["phase"] == "await_baseline" and test["detail_path"] == LIVE_PATH, test
    assert isinstance(test["detail_generation"], int) and test["detail_generation"] >= 1, test

    rows = wait_rows(record, lambda rs: any(entry["message"].get("type") == "live_start" for entry in rs),
                     "live_start značka")
    start = [entry for entry in rows if entry["message"].get("type") == "live_start"
             and (entry.get("source") or {}).get("tab_id") == overview_tab][-1]
    assert start["message"]["mechanism"] == "lmjpid", start["message"]
    assert start["message"]["overview_capture_from_navigation"] is True, start["message"]
    assert start["message"]["detail_tab_id"] == detail_tab and start["message"]["detail_path"] == LIVE_PATH, start["message"]
    assert start["message"]["detail_generation"] == test["detail_generation"], start["message"]
    assert start["message"]["overview_generation"] == capture["source"]["generation"], start["message"]
    print("  ✓ live_start s mechanism lmjpid, plnou identitou zdrojov a uznanou provenienciou obnovenia")

    click_button(browser, session, "reload", "tlačidlo Obnoviť detailu (úvodná snímka)")
    wait_test(browser, session, lambda t: t.get("phase") == "detail_open", "úvodná snímka detailu")
    rows = wait_rows(record, lambda rs: bool(detail_snapshots(rs, detail_tab)), "úvodná live_snapshot")
    baseline = detail_snapshots(rows, detail_tab)[0]
    assert cell_odd(detail_snapshot_value(baseline), COVERED_CELL) == 2.4, detail_snapshot_value(baseline)
    assert not [entry for entry in rows if entry["message"].get("type") == "live_lm_control"], "kontrolná značka pred snímkou"
    print("  ✓ úvodná snímka otvoreného detailu (bez kontrolnej značky)")

    assert mock.live_lm_patch(version=101, cells={COVERED_CELL: 2.65}, roles={"detail"}) >= 1
    rows = wait_rows(record, lambda rs: bool(lm_frames(rs, detail_tab)), "LM rámec otvoreného detailu")
    detail_lm = lm_frames(rows, detail_tab)
    assert len(detail_lm) == 1, detail_lm
    message = detail_lm[0]["message"]
    assert message["namespace"] == f"LMJPID{MATCH_ID}sk" and message["match_id"] == MATCH_ID, message
    payload = frame_payload(detail_lm[0])
    assert payload[0] == "LM" and payload[1]["version"] == 101, payload
    assert any(op.get("value") == 2.65 for op in payload[1]["patch"]), payload
    assert any(entry["message"].get("type") == "live_socket" and entry["message"].get("socket") == message["socket"]
               for entry in rows), "LM rámec bez známeho spojenia"
    assert any(entry["message"].get("type") == "ns_seen" and entry["message"].get("socket") == message["socket"]
               and entry["message"].get("namespace") == f"LMJPID{MATCH_ID}sk" for entry in rows), "chýba ns_seen"
    print("  ✓ surový LM rámec (JSON-Patch) z otvoreného detailu so známym socketom a namespace")

    with mock.lock:
        mock.live_detail_override = {"version": 102, "odds": {COVERED_CELL: 2.65, MISSED_CELL: 1.95}}
    click_button(browser, session, "reload", "tlačidlo Obnoviť detailu (kontrolná snímka)")
    rows = wait_rows(record, lambda rs: len(detail_snapshots(rs, detail_tab)) >= 2, "kontrolná snímka detailu")
    baseline, control = detail_snapshots(rows, detail_tab)[0], detail_snapshots(rows, detail_tab)[1]
    control_value = detail_snapshot_value(control)
    assert cell_odd(control_value, COVERED_CELL) == 2.65 and cell_odd(control_value, MISSED_CELL) == 1.95, control_value
    missed_path = cell_path(control_value, MISSED_CELL)
    assert all(missed_path not in [op.get("path") for op in item.get("patch", [])]
               for _, item in lm_entries(rows, detail_tab)), "missing update nesmie prísť LM rámcom tejto karty"
    markers = [entry for entry in rows if entry["message"].get("type") == "live_lm_control"]
    assert len(markers) == 1, markers
    marker = markers[0]["message"]
    assert marker["detail_tab_id"] == detail_tab and marker["detail_generation"] == test["detail_generation"]
    assert marker["detail_path"] == LIVE_PATH, marker
    assert baseline["message"]["at"] < marker["at"] < control["message"]["started_at"], (baseline["message"]["at"], marker["at"], control["message"]["started_at"])
    print("  ✓ kontrolná značka pred obnovou, kontrolná snímka vidí LM pokrytú aj nepokrytú zmenu")

    browser.close_tab(detail)
    wait_test(browser, session, lambda t: t.get("phase") == "overview_only", "zatvorený detail")
    rows = wait_rows(record, lambda rs: any(entry["message"].get("type") == "live_detail_closed" for entry in rs),
                     "live_detail_closed")
    closed = [entry for entry in rows if entry["message"].get("type") == "live_detail_closed"][-1]
    assert closed["message"]["detail_tab_id"] == detail_tab and closed["message"].get("measure_dropped") == 0, closed["message"]
    assert not tab_exists(browser, session, detail_tab), "detailová karta musí byť fyzicky zatvorená"

    assert mock.live_lm_patch(version=103, cells={COVERED_CELL: 2.8}, roles={"overview"}) >= 1
    rows = wait_rows(record, lambda rs: bool(lm_frames(rs, overview_tab)), "LM rámec z viazaného prehľadu")
    closed_lm = lm_frames(rows, overview_tab)
    assert len(closed_lm) == 1, closed_lm
    assert closed_lm[0]["message"]["at"] > closed["message"]["at"], "rámec musí byť až po fyzickom zatvorení"
    assert frame_payload(closed_lm[0])[1]["version"] == 103
    print("  ✓ surový LM rámec doručený iba viazanému prehľadu po fyzickom zatvorení detailu")

    activate(browser, session, overview, "/live")
    click_button(browser, session, "end-interval", "tlačidlo Ukončiť interval bez detailu")
    wait_test(browser, session, lambda t: t.get("phase") == "await_final", "ukončený interval")
    rows = wait_rows(record, lambda rs: any(entry["message"].get("type") == "live_window_end" for entry in rs),
                     "live_window_end")
    end = [entry for entry in rows if entry["message"].get("type") == "live_window_end"][-1]
    assert end["message"].get("measure_dropped") == 0 and end["message"]["at"] > closed_lm[0]["message"]["at"], end["message"]
    print("  ✓ explicitný koniec intervalu na viazanom prehľade s nulovými stratami merania")

    with mock.lock:
        mock.live_detail_override = {"version": 103, "odds": {COVERED_CELL: 2.8, MISSED_CELL: 1.95}}
    browser.open(MOCK + LIVE_PATH + "?delay=1200")
    wait_test(browser, session, lambda t: t.get("phase") == "complete", "kontrolný detail", timeout=60)
    rows = wait_rows(record, lambda rs: any(entry["message"].get("type") == "live_snapshot"
                                            and (entry.get("source") or {}).get("tab_id") != detail_tab
                                            and entry["message"].get("status") == 200 for entry in rs),
                     "kontrolná snímka po termine")
    opens = [entry for entry in rows if entry["message"].get("type") == "live_detail_open"]
    assert opens and opens[-1]["message"]["detail_tab_id"] != detail_tab, opens
    control_tab = opens[-1]["message"]["detail_tab_id"]
    finals = detail_snapshots(rows, control_tab)
    assert finals and cell_odd(detail_snapshot_value(finals[-1]), COVERED_CELL) == 2.8, finals
    print("  ✓ kontrolný detail po termine uzavrel obe fázy")

    wait_for(receiver, lambda st: st["status"] == "CONNECTED", "LIVE po kontrole", timeout=30)
    assert receiver.rx.snapshot_json()["usable"], "LIVE prehľad musí ostať použiteľný"
    with urllib.request.urlopen(f"http://127.0.0.1:{RX_PORT}/live/experiments/{experiment_id}", timeout=10) as resp:
        result = json.loads(resp.read())
    assert result.get("mechanism") == "lmjpid" and result.get("mode") == "live", result
    stages = result.get("stages") or {}
    for name in ("detail_open", "overview_only"):
        stage = stages.get(name) or {}
        assert stage.get("baseline") is not None and stage.get("final") is not None, (name, stage)
    assert stages["detail_open"]["outcome"] == "MISSED", stages["detail_open"]
    assert stages["detail_open"]["summary"]["covered_changes"] == 1
    assert stages["detail_open"]["summary"]["uncovered_changes"] == 1
    assert stages["overview_only"]["outcome"] == "COVERED", stages["overview_only"]
    assert stages["overview_only"]["summary"]["detail_only_covered"] == 1
    print("  ✓ receiver vracia obe nezávislé fázy s baseline aj final (LMJPID dispatch)")

    activate(browser, session, overview, "/live")
    click_button(browser, session, "save-report", "tlačidlo Uložiť report testu")
    deadline = time.monotonic() + 20
    report = None
    while time.monotonic() < deadline:
        report = browser.evaluate(session, "(async () => (await chrome.storage.session.get('manualReport')).manualReport)()")
        if report and report.get("experiment_id") == experiment_id:
            break
        time.sleep(0.2)
    else:
        raise AssertionError(f"report sa neuložil: {report!r}, hlásenia {alerts(browser, session)!r}")
    url = report["url"]
    files = report["files"]
    assert url.endswith(f"/live/experiments/{experiment_id}/report"), url
    for key in ("markdown", "json", "record", "html"):
        path = Path(files[key])
        assert path.is_file() and path.stat().st_size > 0, (key, files)
    with urllib.request.urlopen(url, timeout=10) as resp:
        page = resp.read().decode("utf-8")
    assert "LMJPID" in page
    with urllib.request.urlopen(url[: -len("/report")] + "/report.json", timeout=10) as resp:
        document = json.loads(resp.read())
    assert document["export_schema"]["kind"] == "live-lmjpid-experiment-report", document["export_schema"]
    assert document.get("mechanism") == "lmjpid"
    records = document["evidence"]["records"]
    replayed = next(row for row in analyze_record(records) if row["experiment_id"] == experiment_id)
    assert replayed["mechanism"] == "lmjpid"
    for name in ("detail_open", "overview_only"):
        assert replayed["stages"][name].get("outcome") == document["stages"][name].get("outcome"), name
    _assert_no_secrets(record, "scenár B")
    assert not alerts(browser, session), alerts(browser, session)
    print("  ✓ report uložený, /report.json má LMJPID schému a prehratie dôkazov dáva rovnaké fázy")

    screenshots = root / "screenshots"
    browser.evaluate(session, "document.querySelector('details').open = true")
    time.sleep(1)
    browser.screenshot(session, screenshots / "popup-lmjpid.png")
    report_target = find_target(browser, f"/live/experiments/{experiment_id}/report")
    report_session = browser.attach_session(report_target)
    browser.wait_dom_ready(report_session, "document.readyState === 'complete'")
    time.sleep(0.5)
    browser.screenshot(report_session, screenshots / "report-lmjpid.png", width=1100, height=1400)
    artifacts.update({"experiment_id": experiment_id, "overview_tab": overview_tab, "detail_tab": detail_tab,
                      "control_tab": control_tab, "report_url": url, "report_files": files,
                      "popup_screenshot": str(screenshots / "popup-lmjpid.png"),
                      "report_screenshot": str(screenshots / "report-lmjpid.png"),
                      "popup_text": browser.evaluate(session, "document.getElementById('info').innerText"),
                      "stage_outcomes": {name: (stages.get(name) or {}).get("outcome") for name in ("detail_open", "overview_only")}})
    print(f"  ✓ snímky: popup-lmjpid.png, report-lmjpid.png (experiment {experiment_id})")

    print("Scenár C: odmietnutý WebSocket pozastaví ručný LMJPID test bez obnovovania")
    control_target = find_target(browser, LIVE_PATH + "?delay=1200")
    activate(browser, session, control_target, LIVE_PATH)
    click_button(browser, session, "add-test", "nový ručný test odmietnutia")
    denial_url = MOCK + LIVE_PATH + "?delay=300&deny_ws=1"
    browser.evaluate(session, "(async () => await chrome.tabs.update(%d, {url: %s}))()" %
                     (control_tab, json.dumps(denial_url)))
    wait_test(browser, session, lambda test: test.get("phase") == "paused",
              "automatické pozastavenie po odmietnutí WebSocketu", timeout=15)
    assert receiver.rx.snapshot_json()["usable"], "odmietnutie merania nesmie poškodiť zdravý LIVE prehľad"
    _assert_no_secrets(record, "scenár C")
    print("  ✓ ručný test je pozastavený, LIVE prehľad ostal zdravý")


def run(chrome: str, headed: bool, clean: bool) -> None:
    root = Path(tempfile.mkdtemp(prefix="tipsport-lmjpid-"))
    extension = root / "extension"
    shutil.copytree(EXTENSION_DIR, extension)
    (extension / "config.js").write_text(CONFIG, encoding="utf-8")
    record = root / "capture.jsonl"
    receiver = Receiver(record)
    mock = devmock.MockTipsport(speed=10, ping_interval=2)
    server = devmock.make_server(mock, MOCK_PORT)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    browser = LmBrowser(chrome, extension, root / "profile", headed)
    artifacts = {"root": str(root), "record": str(record)}
    failed = False
    try:
        session, foreign, foreign_tab = scenario_legacy(browser, receiver, mock, record, root)
        scenario_manual(browser, receiver, mock, record, root, artifacts, session, foreign, foreign_tab)
    except BaseException:
        failed = True
        raise
    finally:
        browser.quit()
        server.shutdown()
        server.server_close()
        receiver.server.shutdown()
        receiver.server.server_close()
        receiver.rx.stop()
        artifacts_path = root / "lmjpid-artifacts.json"
        artifacts_path.write_text(json.dumps(artifacts, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print("Artefakty LMJPID E2E:", artifacts_path)
        for key in ("report_url", "popup_screenshot", "report_screenshot", "experiment_id", "stage_outcomes"):
            if artifacts.get(key):
                print(f"  {key}: {artifacts[key]}")
        if artifacts.get("report_files"):
            print(f"  report_files: {artifacts['report_files']}")
        if clean and not failed:
            shutil.rmtree(root, ignore_errors=True)
            print("  (pracovný adresár zmazaný --clean)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m surebet.tipsport_feed.e2e_lmjpid",
                                     description=__doc__.splitlines()[0])
    parser.add_argument("--chrome", default=find_chrome(), help="Chrome for Testing (bežný Chrome nevie --load-extension)")
    parser.add_argument("--headed", action="store_true", help="viditeľné okno namiesto headless")
    parser.add_argument("--clean", action="store_true", help="po úspechu zmaž pracovný adresár (inak ostáva na dôkazy)")
    args = parser.parse_args(argv)
    if not args.chrome:
        print("Chýba Chrome for Testing: npx @puppeteer/browsers install chrome@stable alebo --chrome CESTA")
        return 2
    print(f"LMJPID E2E rozšírenia proti mocku ({args.chrome.split('/')[-1]}):")
    run(args.chrome, args.headed, args.clean)
    print("LMJPID E2E prešiel ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
