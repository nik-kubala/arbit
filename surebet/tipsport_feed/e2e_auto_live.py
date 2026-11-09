"""Chrome E2E automatického LIVE testu (jedno vloženie adresy + Start) proti localhost devmocku.

Nikdy nebeží proti Tipsportu: všetky adresy sú mock na 127.0.0.1, merací interval aj limit prípravy sú
skrátené vo vytvorenej kópii rozšírenia (``autoMeasureDurationMs``, ``autoMeasureSetupTimeoutMs``).
Bežný tok nevyžaduje žiadne ručné kliknutia – vloží sa natívna LIVE adresa detailu a stlačí Start.
Koordinátor si sám otvorí vlastný hlavný prehľad /live, počká na potvrdenie zápasu v údajoch tejto
karty, otvorí a raz obnoví vlastný úvodný detail (plná natívna LM odpoveď), fyzicky ho zatvorí, meria
iba vlastný hlavný prehľad a po termíne otvorí vlastný kontrolný detail. Test overuje hranice okna,
vlastníctvo kariet, výsledky pokrytia a neporušenosť cudzej karty.

python -m surebet.tipsport_feed.e2e_auto_live [--keep] [--headed] [--chrome CESTA] [--only ...]
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from urllib.error import HTTPError

from . import devmock
from .e2e import (Browser, EXTENSION_DIR, MOCK, MOCK_PORT, RX_PORT, Receiver, TEST_CONFIG,
                  _assert_no_secrets, _record_entries, find_chrome, wait_for)
from .match_experiment import analyze_record

LIVE_PATH = "/live/zapas/tenis-jianu-filip-cristian-wagner-alexander/8736661"
UNKNOWN_PATH = "/live/zapas/tenis-neznamy/9999999"   # v natívnom hlavnom prehľade sa nenachádza
MATCH_ID = 8736661
# Detail-only bunky sanitizovanej LM fixture (v natívnom hlavnom prehľade nie sú); zmena = kandidát COVERED.
COVERED_OPP = 2768000001       # rohy „Menej ako 9.5", úvodná cena 1.8
MISSED_OPP = 2768100002        # handicap „+1.5", úvodná cena 1.5
AVAILABILITY_OPP = 2768100001  # handicap „-1.5", úvodná cena 2.4
REMOVED_OPP = 2768000002       # rohy „Viac ako 9.5", úvodná cena 2.0
ADDED_OPP = 2768300001         # bunka iba v kontrolnej snímke
MEASURE_MS = 8000              # skrátený testovací interval (produkcia má 900000)
SETUP_MS = 20000               # skrátený limit prípravy (produkcia má 60000)
SCENARIOS = ("start", "redirect", "redirect-nosub", "covered", "missed", "quiet", "nosub", "availability",
             "ended", "missing", "invalid", "contamination", "cancel", "deny")

def run(chrome: str, headed: bool = False, keep: bool = False, only: tuple[str, ...] = SCENARIOS) -> None:
    root = Path(tempfile.mkdtemp(prefix="tipsport-auto-live-"))
    extension = root / "extension"
    shutil.copytree(EXTENSION_DIR, extension)
    config = re.sub(r"autoMeasureDurationMs\s*:\s*\d+\s*,?\s*", "", TEST_CONFIG)
    config = re.sub(r"autoMeasureSetupTimeoutMs\s*:\s*\d+\s*,?\s*", "", config)
    config = config.replace("measureDefault: false,",
                            "measureDefault: false, autoMeasureDurationMs: %d, autoMeasureSetupTimeoutMs: %d,"
                            % (MEASURE_MS, SETUP_MS))
    (extension / "config.js").write_text(config, encoding="utf-8")

    receiver = Receiver(root / "capture.jsonl")
    mock = devmock.MockTipsport(natural_sport=True)
    mock.live_denied_probe = False        # vlastné karty automatického behu nedostávajú umelé 403 sondy
    server = devmock.make_server(mock, MOCK_PORT)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    browser = Browser(chrome, extension, root / "profile", headed)
    try:
        run_scenarios(browser, receiver, mock, root, only)
    finally:
        failed = sys.exc_info()[0] is not None
        browser.quit()
        server.shutdown(); server.server_close()
        receiver.server.shutdown(); receiver.server.server_close(); receiver.rx.stop()
        if keep or failed:
            print("Záznam automatického LIVE testu:", root)
        else:
            shutil.rmtree(root)


def run_scenarios(browser: Browser, receiver: Receiver, mock, root: Path, only) -> None:
    status = receiver.status()
    assert status.get("features", {}).get("live_auto_export") is True, (
        "receiver nemá features.live_auto_export; najprv nasaď backend LIVE exportu")
    assert status.get("features", {}).get("live_evidence_version") == 1, status.get("features")

    popup = browser.open_popup()
    popup_session = browser.attach_session(popup)
    browser.wait_dom_ready(popup_session, "!!document.getElementById('auto-start')")
    cur = [popup_session]
    owned_ids: set[int] = set()

    def ev(expr):
        return browser.evaluate(cur[0], expr)

    def state():
        return browser.evaluate(cur[0], "(async () => await chrome.runtime.sendMessage({type:'state'}))()")

    def auto():
        run_state = (state() or {}).get("autoTest") or {}
        for key in ("overview_tab_id", "detail_tab_id", "control_tab_id"):
            tab_id = run_state.get(key)
            if isinstance(tab_id, int):
                owned_ids.add(tab_id)
        return run_state

    def wait_auto(pred, what, timeout=45):
        deadline = time.monotonic() + timeout
        last = {}
        while time.monotonic() < deadline:
            last = auto()
            if pred(last):
                return last
            time.sleep(0.1)
        raise AssertionError(f"{what}: stav auto={last!r}")

    def experiment_row(experiment_id):
        with urllib.request.urlopen(
                f"http://127.0.0.1:{RX_PORT}/live/experiments/{experiment_id}", timeout=10) as r:
            return json.loads(r.read())

    def wait_experiment(experiment_id, pred, what, timeout=45):
        deadline = time.monotonic() + max(timeout, MEASURE_MS / 1000 + 30)
        row = {}
        while time.monotonic() < deadline:
            try:
                row = experiment_row(experiment_id)
            except HTTPError as error:
                if error.code != 404:
                    raise
                row = {}
            if pred(row):
                return row
            time.sleep(0.2)
        raise AssertionError(f"{what}: {row!r}")

    def live_snapshot(tab_id):
        with urllib.request.urlopen(
                f"http://127.0.0.1:{RX_PORT}/live/snapshot?tab_id={int(tab_id)}", timeout=10) as r:
            return json.loads(r.read())

    def tab_exists(tab_id):
        return bool(browser.evaluate(cur[0],
            "(async () => { try { await chrome.tabs.get(%d); return true; } catch (e) { return false; } })()"
            % int(tab_id)))

    def wait_own_tabs_closed(a, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            ids = [tid for tid in (a.get("overview_tab_id"), a.get("detail_tab_id"), a.get("control_tab_id")) if tid]
            if ids and not any(tab_exists(tid) for tid in ids):
                return
            time.sleep(0.2)
        raise AssertionError(f"vlastné karty behu neboli po dokončení zatvorené: {a!r}")

    def start_auto(url):
        """Jediná používateľská akcia: vloženie adresy a Start (žiadne ručné viazanie/pridanie/koniec/obnovenie)."""
        browser.activate(popup)
        try:
            browser.wait_dom_ready(cur[0], "(() => { const b = document.getElementById('auto-start');"
                                   " return !!b && !b.disabled; })()", timeout=15)
        except RuntimeError as error:
            popup_state = ev("({ready: document.readyState, startDisabled: document.getElementById('auto-start')?.disabled,"
                             " status: document.getElementById('auto-status')?.textContent,"
                             " mode: document.getElementById('auto-mode')?.textContent,"
                             " autoStarting, autoCancelling, autoError})")
            raise AssertionError(f"Start nepripravený: popup={popup_state!r}, extension={state()!r}") from error
        ev("(() => { const i = document.getElementById('auto-match-url'); i.value = %s;"
           " i.dispatchEvent(new Event('input', {bubbles: true})); })()" % json.dumps(url))
        ev("document.getElementById('auto-start').click()")

    def begin_run():
        start_auto(MOCK + LIVE_PATH)
        a = wait_auto(lambda a: a.get("phase") == "measuring", "beh vo fáze merania", timeout=90)
        assert a.get("mode") == "live", a
        assert a.get("experiment_id"), a
        assert a.get("overview_tab_id") and a.get("detail_tab_id"), a
        assert a.get("interval_started_at") and a.get("deadline_at"), a
        period_ms = (a["deadline_at"] - a["interval_started_at"]) * 1000
        assert abs(period_ms - MEASURE_MS) <= 1, (period_ms, MEASURE_MS)
        assert a.get("control_tab_id") is None, "kontrolný detail sa nesmie otvoriť pred termínom"
        browser.wait_dom_ready(cur[0], "!document.getElementById('auto-clock').hidden"
                               " && document.getElementById('auto-mode').textContent.trim() === 'LIVE'",
                               timeout=10)
        return a

    def wait_complete(experiment_id, timeout=60):
        a = wait_auto(lambda a: a.get("phase") == "complete" and a.get("experiment_id") == experiment_id
                      and not a.get("settling"), "dokončený beh", timeout=timeout)
        assert a.get("files") and a.get("report_url"), a
        assert a["report_url"].startswith(
            f"http://127.0.0.1:{RX_PORT}/live/experiments/{experiment_id}/"), a["report_url"]
        for key in ("markdown", "json", "record"):
            path = Path(a["files"][key])
            assert path.is_file() and path.stat().st_size > 0, (key, a["files"])
            assert Path.cwd().resolve() not in path.resolve().parents, "artefakty nesmú byť v CWD/repe"
        wait_own_tabs_closed(a)
        return a

    def measure_rows(experiment_id=None):
        rows = []
        for entry in _record_entries(root / "capture.jsonl"):
            if entry.get("channel") != "measure":
                continue
            message = entry.get("message") or {}
            if experiment_id and message.get("experiment_id") != experiment_id:
                continue
            rows.append(entry)
        return rows

    def reset_mock():
        with mock.lock:
            mock.prematch_overrides.clear()
            mock.prematch_active_overrides.clear()
            mock.sport_mid_mode = "join"
            mock.deny_detail = False
            mock.live_mid_mode = "join"
            mock.live_detail_override = {}          # predvolene žiadne kontrolné zmeny (deterministicky)
            mock.deny_live_detail = False
            mock.live_detail_invalid = False
            mock.live_denied_probe = False
            mock.live_initial_spa = False

    def restore_live_flags():
        applied = mock.state()["live_flags_applied"]
        mock.queue_live_flags(ended=False, not_started=False)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if mock.state()["live_flags_applied"] > applied:
                return
            time.sleep(0.1)
        raise AssertionError("mock nevrátil príznaky zápasu po teste konca zápasu")

    # --------------------------------------------------------------- neporušená cudzia karta
    user_url = MOCK + "/live?socket_role=foreign&delay=200"
    user_tab = browser.open(user_url)
    time.sleep(0.5)
    assert user_tab, "cudzia používateľská karta sa neotvorila"
    wait_for(receiver, lambda st: any(s["path"] == "/live" and s["mode"] == "live" for s in st["sources"]),
             "cudzia LIVE karta pripojená", timeout=20)

    if "start" in only:
        # Zameriavacý scenár: jedna adresa, jedno kliknutie, vlastný prehľad aj detail, plná LM snímka,
        # fyzické zatvorenie detailu, meranie až po termín, až potom kontrolný detail a report.
        reset_mock()
        a = begin_run()
        experiment_id = a["experiment_id"]
        assert a.get("overview_tab_id") and a.get("overview_tab_id") != a.get("detail_tab_id"), a
        assert tab_exists(a["overview_tab_id"]), "vlastný hlavný prehľad musí byť počas merania otvorený"
        assert not tab_exists(a["detail_tab_id"]), "úvodný detail musí byť fyzicky zatvorený"
        assert ev("document.getElementById('auto-mode')?.textContent.trim()") == "LIVE", (
            ev("document.getElementById('auto-status')?.textContent"))
        assert not ev("document.getElementById('auto-clock').hidden"), "odpočítavanie musí byť viditeľné"

        snap = live_snapshot(a["overview_tab_id"])
        assert snap["usable"] is True and snap["source"], snap
        assert snap["source"]["tab_id"] == a["overview_tab_id"] and snap["source"]["mode"] == "live" \
            and snap["source"]["path"] == "/live", snap["source"]
        match = next((m for m in snap["matches"] if m["match_id"] == MATCH_ID), None)
        assert match and match["not_started"] is False and match["ended"] is not True, match

        exp = wait_experiment(experiment_id, lambda r: r.get("baseline") and
                              r.get("interval", {}).get("closed_at") is not None,
                              "úvodná LM snímka po fyzickom zavretí detailu", timeout=60)
        assert exp["mode"] == "live", exp.get("mode")
        assert exp["baseline"]["tab_id"] == a["detail_tab_id"], exp["baseline"]
        assert exp["baseline"]["started_at"] >= a.get("baseline_reload_at", 0), ("snímka pred čerstvým limitom úvodnej snímky", exp["baseline"], a)
        body = exp["baseline"]["body"]["matchPatches"]["patches"][0]["value"]
        assert body["id"] == MATCH_ID, body.get("id")
        tables = body["eventTables"]
        cells = [cell for table in tables for box in table.get("boxes", []) for cell in box.get("cells", [])]
        assert len(tables) == 4 and len(cells) == 9, (len(tables), len(cells))
        assert {c["id"] for c in cells} == {2767577023, 2767577024, 2768000001, 2768000002, 2768100001,
                                           2768100002, 2768200001, 2768200002, 2768200003}, cells
        assert exp["baseline"]["cell_count"] == 9, exp["baseline"]
        assert exp["interval"]["closed_at"] == a["interval_started_at"], (exp["interval"], a)
        overview_source = exp.get("overview_source") or {}
        assert overview_source.get("tab_id") == a["overview_tab_id"], (overview_source, a)
        wait_for(receiver, lambda st: not any(s["path"] == LIVE_PATH for s in st["sources"]),
                 "odstránený úvodný detail", timeout=15)
        detail_rows = [entry for entry in _record_entries(root / "capture.jsonl")
                       if (entry.get("source") or {}).get("tab_id") == a["detail_tab_id"]]
        assert any(entry["message"].get("type") == "rest" for entry in detail_rows), \
            "vlastný detail nevykonal ani jednu natívnu REST požiadavku; stránka sa nenaložila"

        # vlastné dôkazy v meracom kanále: životný cyklus, plná snímka, socket a odber prehľadu
        rows = measure_rows(experiment_id)
        types = {entry["message"].get("type") for entry in rows}
        assert {"live_start", "live_snapshot", "live_detail_closed"} <= types, types
        started = next(entry["message"] for entry in rows if entry["message"].get("type") == "live_start")
        start_entry = next(entry for entry in rows if entry["message"].get("type") == "live_start")
        assert started["match_id"] == MATCH_ID, started
        assert started["overview_tab_id"] == a["overview_tab_id"] and started["detail_tab_id"] == a["detail_tab_id"], started
        assert started["overview_path"] == "/live" and started["overview_capture_from_navigation"] is True, started
        assert isinstance(started["overview_generation"], int) and started["overview_generation"] > 0, started
        assert start_entry["source"]["tab_id"] == a["overview_tab_id"] and start_entry["source"]["mode"] == "live", start_entry["source"]
        snapshot_rows = [entry for entry in rows if entry["message"].get("type") == "live_snapshot"
                         and entry["message"].get("status") == 200 and entry["message"].get("body")]
        assert snapshot_rows, "plná LM odpoveď sa nezachytila"
        assert all(entry["source"]["tab_id"] == a["detail_tab_id"] for entry in snapshot_rows), \
            "snímku poskytla iná karta než vlastný detail"
        assert all(entry["message"]["request_path"] == f"/rest/offer/v3/live/matches/{MATCH_ID}/patches"
                   for entry in snapshot_rows), snapshot_rows[0]["message"]
        # socket a odberové dôkazy nemajú experiment_id (generické merania), preto bez filtra experimentu
        overview_rows = [entry for entry in measure_rows() if entry["source"]["tab_id"] == a["overview_tab_id"]]
        overview_types = {entry["message"].get("type") for entry in overview_rows}
        assert "live_socket" in overview_types, overview_types
        assert any(entry["message"].get("type") == "live_socket"
                   and entry["message"].get("state") == "handshake" for entry in overview_rows), \
            "chýba prijatý Engine.IO handshake vlastného prehľadu"
        assert any(entry["message"].get("type") == "ns_seen" and entry["message"].get("namespace") == f"MID{MATCH_ID}sk"
                   and entry["message"].get("direction") == "received" for entry in overview_rows), \
            "chýba prijaté potvrdenie MID namespace vlastného prehľadu"
        assert any(entry["message"].get("type") == "ns_join" and entry["message"].get("namespace") == f"MID{MATCH_ID}sk"
                   and entry["message"].get("room") == "ODDS" for entry in overview_rows), \
            "chýba odoslaná žiadosť JOIN_ROOM ODDS vlastného prehľadu"

        # zatvorenie a znovuotvorenie popupu počas behu nesmie beh zastaviť
        browser.close_tab(popup)
        time.sleep(1.0)
        popup = browser.open_popup()
        cur[0] = browser.attach_session(popup)
        browser.wait_dom_ready(cur[0], "!!document.getElementById('auto-start')")
        reopened = auto()
        assert reopened.get("experiment_id") == experiment_id, reopened
        assert reopened.get("phase") in ("measuring", "control", "saving", "complete"), reopened

        deadline_ts = a["deadline_at"]
        while True:
            a = auto()
            now = time.time()
            if a.get("control_tab_id"):
                control_ts = now
                break
            assert now < deadline_ts + 10, "kontrolný detail sa nikdy neotvoril"
            if now < deadline_ts:
                assert not any(s["path"] == LIVE_PATH for s in receiver.status()["sources"]), \
                    "kontrolný detail sa otvoril pred termínom"
            time.sleep(0.05)
        assert control_ts >= deadline_ts - 0.5, (control_ts, deadline_ts)
        assert a["control_tab_id"] not in (a["overview_tab_id"], a["detail_tab_id"]), a
        a = wait_complete(experiment_id)
        assert a.get("control_tab_id"), a
        print("  ✓ jedna adresa a Start: vlastný prehľad, plná LM snímka, zatvorený detail a kontrola až po termíne")

    for redirect_case, expected in (("redirect", "COVERED"), ("redirect-nosub", "NO_SUBSCRIPTION")):
        if redirect_case not in only:
            continue
        # Prípravné /live sa natívne prepne na šport počas rozčítaného LMEG. Nesmie navždy
        # zostať viazané na starú generáciu ani preznačiť starú odpoveď za čerstvú snímku.
        reset_mock()
        mock.live_initial_spa = True
        mock.live_mid_mode = "none" if expected == "NO_SUBSCRIPTION" else "join"
        try:
            start_auto(MOCK + LIVE_PATH)
            a = wait_auto(lambda a: a.get("phase") in ("measuring", "error", "aborted"),
                          "meranie po úvodnom SPA prechode", timeout=60)
            assert a.get("phase") == "measuring", a
            experiment_id = a["experiment_id"]
            snap = live_snapshot(a["overview_tab_id"])
            assert snap["usable"] is True and snap["source"]["path"] == "/live/futbal-16", snap
            assert any(m["match_id"] == MATCH_ID and m["markets"] for m in snap["matches"]), snap
            if expected == "COVERED":
                mock.live_detail_override = {"odds": {COVERED_OPP: 1.70}}
                mock.live_uo([{"oppId": COVERED_OPP, "odd": 1.70}], roles={"overview"})
            final = wait_experiment(experiment_id, lambda r: r.get("final"),
                                    "kontrolná snímka po prípravnom presmerovaní")
            assert final["outcome"] == expected, final
            assert final["overview_source"]["path"] == "/live/futbal-16", final["overview_source"]
            assert final["summary"]["detail_only_covered"] == (1 if expected == "COVERED" else 0) \
                and final["summary"]["uncovered_changes"] == 0, final["summary"]
            if expected == "NO_SUBSCRIPTION":
                assert final["subscription"]["namespace_connected"] is False \
                    and final["subscription"]["join_room_odds_requested"] is False, final["subscription"]
            assert final["subscription"]["capture_complete"] is True, final["subscription"]
            assert final["continuity"]["proven"] is False, final["continuity"]
            a = wait_complete(experiment_id)
            records = _record_entries(root / "capture.jsonl")
            overview_records = [row for row in records
                                if row["source"]["tab_id"] == a["overview_tab_id"]]
            assert {row["message"].get("endpoint") for row in overview_records
                    if row["message"].get("type") == "rest" and row["message"].get("body")} \
                >= {"entities", "odds"}, "nový prehľad nemá obe vlastné natívne snímky"
            probes = {row["source"]["tab_id"] for row in records
                      if row["message"].get("type") == "attached"
                      and row["source"]["path"] == "/live" and row["message"]["at"] >= a["started_at"]}
            assert len(probes) == 1 and a["overview_tab_id"] not in probes, probes
            assert not any(tab_exists(tab_id) for tab_id in probes), "prípravný prehľad ostal otvorený"
            replayed = next(row for row in analyze_record(records)
                            if row["experiment_id"] == experiment_id)
            assert replayed["outcome"] == expected and replayed["summary"] == final["summary"], replayed
        finally:
            mock.live_initial_spa = False
        print(f"  ✓ úvodný SPA prechod: čisté LE/LMEG, presný nový zdroj, výsledok {expected}")

    if "covered" in only:
        # UO pre detail-only bunku počas okna + rovnaká zmena v kontrolnej snímke = COVERED.
        reset_mock()
        a = begin_run()
        experiment_id = a["experiment_id"]
        mock.live_detail_override = {"odds": {COVERED_OPP: 1.70}}
        delivered = mock.live_uo([{"oppId": COVERED_OPP, "odd": 1.70}], roles={"overview"})
        assert delivered >= 1, "UO sa nedoručilo vlastnému hlavnému prehľadu"
        final = wait_experiment(experiment_id, lambda r: r.get("final"), "kontrolná snímka", timeout=60)
        assert final["outcome"] == "COVERED", final
        summary = final["summary"]
        assert summary["changed_opps"] == 1 and summary["covered_changes"] == 1 \
            and summary["uncovered_changes"] == 0, summary
        assert summary["detail_only_price_changed"] == 1 and summary["detail_only_covered"] == 1, summary
        assert summary["all_prices_match"] is True and summary["all_states_match"] is True, summary
        quotes = {quote["opp_id"]: quote for quote in final["opportunities"]}
        quote = quotes[COVERED_OPP]
        assert quote["detail_only"] is True and quote["covered_by_sport"] is True, quote
        assert quote["predicted_odd"] == 1.70 and quote["final_odd"] == 1.70, quote
        subscription = final["subscription"]
        assert subscription["namespace_connected"] is True and subscription["join_room_odds_requested"] is True, subscription
        assert subscription["observed_uo_messages"] >= 1, subscription
        assert final["continuity"]["proven"] is False
        a = wait_complete(experiment_id)
        saved = json.loads(Path(a["files"]["json"]).read_text(encoding="utf-8"))
        assert saved["outcome"] == "COVERED" and saved["summary"]["covered_changes"] == 1, saved["summary"]
        record = [json.loads(line) for line in Path(a["files"]["record"]).read_text(encoding="utf-8").splitlines() if line]
        replayed = next(row for row in analyze_record(record) if row["experiment_id"] == experiment_id)
        assert replayed["outcome"] == saved["outcome"], replayed
        for key in ("changed_opps", "covered_changes", "uncovered_changes", "detail_only_price_changed"):
            assert replayed["summary"][key] == saved["summary"][key], (key, replayed["summary"])
        assert replayed["baseline"]["body"] == saved["baseline"]["body"]
        assert replayed["final"]["body"] == saved["final"]["body"]
        print("  ✓ detail-only kurz doručený UO vlastného prehľadu = COVERED a prehrateľný z JSONL")

    if "missed" in only:
        # Zmena detail-only kurzu bez akéhokoľvek UO musí zostať nepozorovaná (MISSED).
        reset_mock()
        a = begin_run()
        experiment_id = a["experiment_id"]
        mock.live_detail_override = {"odds": {MISSED_OPP: 1.60}}
        final = wait_experiment(experiment_id, lambda r: r.get("final"), "kontrolná snímka", timeout=60)
        assert final["outcome"] == "MISSED", final
        summary = final["summary"]
        assert summary["changed_opps"] == 1 and summary["covered_changes"] == 0 \
            and summary["uncovered_changes"] == 1, summary
        assert summary["detail_only_price_changed"] == 1 and summary["detail_only_missed"] == 1, summary
        assert summary["all_prices_match"] is False and summary["all_states_match"] is False, summary
        assert final["subscription"]["observed_uo_messages"] == 0, final["subscription"]
        assert final["continuity"]["proven"] is False
        wait_complete(experiment_id)
        print("  ✓ zmena bez UO = MISSED; ticho nesmie vyzerať ako pokrytie")

    if "quiet" in only:
        # Bez zmien cien aj bez UO: nejednoznačný výsledok, nikdy potvrdená kontinuita.
        reset_mock()
        a = begin_run()
        experiment_id = a["experiment_id"]
        final = wait_experiment(experiment_id, lambda r: r.get("final"), "kontrolná snímka", timeout=60)
        assert final["outcome"] == "AMBIGUOUS_NO_CHANGES", final
        summary = final["summary"]
        assert summary["changed_opps"] == 0 and summary["all_prices_match"] is True \
            and summary["all_states_match"] is True, summary
        assert summary["detail_only_price_changed"] == 0, summary
        subscription = final["subscription"]
        assert subscription["status"] == "REQUESTED" and subscription["observed_uo_messages"] == 0, subscription
        assert final["continuity"]["proven"] is False and final["continuity"]["status"] != "OBSERVED_BREAK"
        wait_complete(experiment_id)
        print("  ✓ nezmenené ceny a ticho = AMBIGUOUS_NO_CHANGES, nie dôkaz kontinuity")

    if "nosub" in only:
        # Doložený negatívny odber vlastného prehľadu (bez MID connect a JOIN_ROOM ODDS) = NO_SUBSCRIPTION.
        reset_mock()
        mock.live_mid_mode = "none"
        try:
            a = begin_run()
            experiment_id = a["experiment_id"]
            final = wait_experiment(experiment_id, lambda r: r.get("final"), "kontrolná snímka", timeout=60)
            assert final["outcome"] == "NO_SUBSCRIPTION", final
            subscription = final["subscription"]
            assert subscription["status"] == "NO_SUBSCRIPTION", subscription
            assert subscription["capture_complete"] is True, subscription
            assert subscription["namespace_connected"] is False, subscription
            assert subscription["join_room_odds_requested"] is False, subscription
            assert subscription["observed_uo_messages"] == 0, subscription
            assert final["summary"]["changed_opps"] == 0 and final["summary"]["all_prices_match"] is True, final["summary"]
            assert final["continuity"]["proven"] is False and final["continuity"]["status"] != "OBSERVED_BREAK"
            wait_complete(experiment_id)
        finally:
            mock.live_mid_mode = "join"
        print("  ✓ vlastný prehľad bez MID/ODDS odberu = NO_SUBSCRIPTION, nie ticho")

    if "availability" in only:
        # Dostupnosť: explicitná zmena active pokrytá UO + cenová zmena = COVERED;
        # topológia: pridaná a odstránená bunka sa nikdy neuznajú ako pokryté = MISSED.
        reset_mock()
        a = begin_run()
        experiment_id = a["experiment_id"]
        mock.live_detail_override = {"odds": {COVERED_OPP: 1.70}, "active": {AVAILABILITY_OPP: False}}
        delivered = mock.live_uo([{"oppId": COVERED_OPP, "odd": 1.70},
                                  {"oppId": AVAILABILITY_OPP, "odd": 2.4, "active": False}], roles={"overview"})
        assert delivered >= 1, "UO sa nedoručilo vlastnému hlavnému prehľadu"
        final = wait_experiment(experiment_id, lambda r: r.get("final"), "kontrolná snímka", timeout=60)
        assert final["outcome"] == "COVERED", final
        summary = final["summary"]
        assert summary["availability_changed_opps"] == 1 and summary["detail_only_price_changed"] == 1, summary
        assert summary["uncovered_changes"] == 0 and summary["all_states_match"] is True, summary
        quotes = {quote["opp_id"]: quote for quote in final["opportunities"]}
        availability = quotes[AVAILABILITY_OPP]
        assert availability["availability_changed"] is True, availability
        assert availability["final_betting_enabled"] is False, availability
        assert availability["predicted_betting_enabled"] is False, availability
        assert availability["covered_by_sport"] is True, availability
        wait_complete(experiment_id)
        print("  ✓ explicitná dostupnosť aj kurz pokryté UO vlastného prehľadu = COVERED")

        reset_mock()
        a = begin_run()
        experiment_id = a["experiment_id"]
        mock.live_detail_override = {
            "remove": [REMOVED_OPP],
            "add": [{"table": "tid2295943449", "box": "b2295943449",
                     "cell": {"id": ADDED_OPP, "name": "Pridaná voľba", "active": True, "odd": 1.9,
                              "eventId": 2295943449}}]}
        final = wait_experiment(experiment_id, lambda r: r.get("final"), "kontrolná snímka", timeout=60)
        assert final["outcome"] == "MISSED", final
        summary = final["summary"]
        assert summary["changed_opps"] == 2 and summary["uncovered_changes"] == 2, summary
        quotes = {quote["opp_id"]: quote for quote in final["opportunities"]}
        added = quotes[ADDED_OPP]
        assert added["initial_present"] is False and added["final_present"] is True, added
        assert added["changed"] is True and added["covered_by_sport"] is False, added
        removed = quotes[REMOVED_OPP]
        assert removed["final_present"] is False and removed["changed"] is True \
            and removed["covered_by_sport"] is False, removed
        wait_complete(experiment_id)
        print("  ✓ pridaná aj odstránená bunka zostávajú neuznané a výsledok je MISSED")

    if "ended" in only:
        # Skutočný koniec zápasu počas okna: explicitné zastavenie bez retry a bez kontrolného detailu.
        reset_mock()
        try:
            a = begin_run()
            experiment_id = a["experiment_id"]
            mock.queue_live_flags(ended=True)
            a = wait_auto(lambda a: a.get("phase") in ("aborted", "error") and not a.get("settling"),
                          "zastavenie po skončení zápasu", timeout=40)
            assert a.get("phase") == "error", a
            assert "skončil" in (a.get("error") or ""), a
            assert a.get("control_tab_id") is None, a
            assert mock.state()["live_flags_applied"] >= 1, mock.state()
            wait_own_tabs_closed(a)
            assert a.get("files", {}).get("json"), a
            saved = json.loads(Path(a["files"]["json"]).read_text(encoding="utf-8"))
            assert saved["final"] is None and saved["summary"]["changed_opps"] is None, saved
        finally:
            restore_live_flags()
        print("  ✓ skončený zápas zastaví beh bez retry a nevytvorí kontrolnú snímku")

    if "missing" in only:
        # Zápas mimo potvrdeného hlavného prehľadu: zastavenie pred vlastným detailom aj intervalom.
        reset_mock()
        previous_experiment = auto().get("experiment_id")
        before = mock.hits.get("live-patches", 0)
        start_auto(MOCK + UNKNOWN_PATH)
        a = wait_auto(lambda a: a.get("experiment_id") != previous_experiment
                      and a.get("phase") in ("aborted", "error") and not a.get("settling"),
                      "rozhodnutie pri zápase mimo hlavného prehľadu", timeout=50)
        assert a.get("phase") == "error", a
        assert a.get("detail_tab_id") is None, a
        assert a.get("interval_started_at") is None and a.get("deadline_at") is None, a
        assert a.get("control_tab_id") is None and not a.get("files"), a
        assert mock.hits.get("live-patches", 0) == before, "LM detail sa nesmie vyžiadať pred potvrdením zápasu"
        if a.get("overview_tab_id"):
            assert not tab_exists(a["overview_tab_id"]), a
        assert state()["settings"]["measure"] is False, state()["settings"]
        try:
            experiment_row(a["experiment_id"])
        except HTTPError as error:
            assert error.code == 404, error
        else:
            raise AssertionError("zápas mimo hlavného prehľadu vytvoril experiment")
        print("  ✓ zápas mimo vlastného hlavného prehľadu: koniec pred detailom, intervalom a kontrolou")

    if "invalid" in only:
        # LM odpoveď bez plnej hodnoty nesmie vytvoriť úvodnú snímku ani interval.
        reset_mock()
        mock.live_detail_invalid = True
        previous_experiment = auto().get("experiment_id")
        before = mock.hits.get("live-patches", 0)
        try:
            start_auto(MOCK + LIVE_PATH)
            a = wait_auto(lambda a: a.get("experiment_id") != previous_experiment
                          and a.get("phase") in ("aborted", "error") and not a.get("settling"),
                          "rozhodnutie pri neúplnej LM odpovedi", timeout=50)
            assert a.get("phase") == "error", a
            assert "limite" in (a.get("error") or ""), a
            assert a.get("interval_started_at") is None and a.get("deadline_at") is None, a
            assert a.get("control_tab_id") is None, a
            assert mock.hits.get("live-patches", 0) > before, "LM odpoveď sa vôbec nevyžiadala"
            wait_own_tabs_closed(a)
            row = experiment_row(a["experiment_id"])
            assert row.get("baseline") is None and row.get("final") is None, row
            saved = json.loads(Path(a["files"]["json"]).read_text(encoding="utf-8"))
            assert saved["baseline"] is None and saved["final"] is None, saved
        finally:
            mock.live_detail_invalid = False
        print("  ✓ neúplná LM odpoveď nevytvorí snímku; beh sa zastaví bez intervalu")

    if "contamination" in only:
        # Cudzia karta: UO doručené len inej karte vlastníka nesmie pokryť zmenu.
        reset_mock()
        a = begin_run()
        experiment_id = a["experiment_id"]
        mock.live_detail_override = {"odds": {COVERED_OPP: 1.70}}
        delivered = mock.live_uo([{"oppId": COVERED_OPP, "odd": 1.70}], roles={"foreign"})
        assert delivered >= 1, "UO sa nedoručilo cudzej karte"
        final = wait_experiment(experiment_id, lambda r: r.get("final"), "kontrolná snímka", timeout=60)
        assert final["outcome"] == "MISSED", final
        assert final["summary"]["uncovered_changes"] == 1, final["summary"]
        assert final["subscription"]["observed_uo_messages"] == 0, final["subscription"]
        wait_complete(experiment_id)
        print("  ✓ UO cudzej karty nepokrylo zmenu vlastného prehľadu (MISSED)")

        # Neskoré UO po skončení okna nesmie opraviť už vyhodnotenú zmenu.
        reset_mock()
        a = begin_run()
        experiment_id = a["experiment_id"]
        mock.live_detail_override = {"odds": {MISSED_OPP: 1.60}}
        a = wait_auto(lambda a: a.get("control_tab_id") and a.get("experiment_id") == experiment_id,
                      "kontrolný detail po termíne", timeout=40)
        delivered = mock.live_uo([{"oppId": MISSED_OPP, "odd": 1.60}], roles={"overview"})
        assert delivered >= 1, "neskoršie UO sa nedoručilo vlastnému prehľadu"
        a = wait_complete(experiment_id)
        final = wait_experiment(experiment_id, lambda r: r.get("final"), "kontrolná snímka", timeout=30)
        assert final["outcome"] == "MISSED", final
        assert final["summary"]["covered_changes"] == 0 and final["summary"]["uncovered_changes"] == 1, final["summary"]
        assert final["summary"]["ignored_outside_window_uo_messages"] >= 1, final["summary"]
        print("  ✓ UO po skončení okna neopraví predikciu (MISSED, mimo okna)")

    if "cancel" in only:
        reset_mock()
        a = begin_run()
        browser.wait_dom_ready(cur[0], "(() => { const b = document.getElementById('auto-cancel');"
                               " return !!b && !b.disabled; })()", timeout=10)
        ev("document.getElementById('auto-cancel').click()")
        a = wait_auto(lambda a: a.get("phase") in ("aborted", "error") and not a.get("settling"),
                      "zrušený beh", timeout=25)
        assert a.get("phase") == "aborted", a
        wait_own_tabs_closed(a)
        deadline_ts = a.get("deadline_at") or 0
        time.sleep(max(0.5, deadline_ts + 2 - time.time()))
        assert not a.get("control_tab_id"), a
        wait_for(receiver, lambda st: not any(s["path"] == LIVE_PATH for s in st["sources"]),
                 "žiadny kontrolný detail po zrušení", timeout=15)
        print("  ✓ zrušenie zastaví beh a po termíne nevytvorí kontrolný detail")

    if "deny" in only:
        reset_mock()
        try:
            a = begin_run()
            experiment_id = a["experiment_id"]
            before = mock.hits.get("live-patches", 0)
            mock.deny_live_detail = True
            a = wait_auto(lambda a: a.get("phase") in ("aborted", "error") and not a.get("settling"),
                          "zastavenie pri HTTP 403", timeout=70)
            assert a.get("files") and "403" in (a.get("error") or ""), a
            incomplete = json.loads(Path(a["files"]["json"]).read_text(encoding="utf-8"))
            assert incomplete["final"] is None and incomplete["summary"]["changed_opps"] is None, incomplete
            hits = mock.hits.get("live-patches", 0)
            assert hits == before + 1, (before, hits)
            time.sleep(3)
            assert mock.hits.get("live-patches", 0) == hits, "403 sa opakovane skúšalo"
            assert experiment_row(experiment_id).get("final") is None, "403 nesmie vyrobiť kontrolnú snímku"
            wait_own_tabs_closed(a)
        finally:
            mock.deny_live_detail = False
        print("  ✓ HTTP 403 zastaví beh bez opakovania požiadavky")

    # --------------------------------------------------------------- cudzia karta ostáva nedotknutá
    targets = {t["targetId"]: t.get("url") for t in browser.cmd("Target.getTargets")["targetInfos"]}
    assert targets.get(user_tab) == user_url, "pôvodná používateľská karta sa zmenila alebo zmizla"
    print("  ✓ pôvodná používateľská karta ostala nedotknutá")

    resyncs = [entry for entry in _record_entries(root / "capture.jsonl")
               if entry.get("message", {}).get("type") == "resync_reload"
               and (entry.get("source") or {}).get("tab_id") in owned_ids]
    assert not resyncs, f"automatický resync obnovil vlastnú kartu testu: {resyncs[:1]}"
    print("  ✓ automatický resync neobnovil žiadnu vlastnú kartu testu")

    _assert_no_secrets(root / "capture.jsonl", "automatický LIVE test")
    receiver.rx.wait_idle()
    print("  ✓ žiadne súkromné markery v zázname")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--chrome", default=find_chrome(), help="Chrome for Testing (bežný Chrome nevie --load-extension)")
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--keep", action="store_true", help="ponechať dočasný profil a záznam")
    parser.add_argument("--only", choices=SCENARIOS, nargs="+", default=list(SCENARIOS),
                        help="spustiť iba vybrané scenáre")
    args = parser.parse_args(argv)
    if not args.chrome:
        parser.error("chýba Chrome for Testing; zadaj --chrome")
    run(args.chrome, args.headed, args.keep, tuple(args.only))
    print("Automatický LIVE Chrome E2E prešiel")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
