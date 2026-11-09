"""Chrome E2E automatického PRE-MATCH testu (jedno vloženie adresy + Start) proti localhost devmocku.

Nikdy nebeží proti Tipsportu: všetky adresy sú mock na 127.0.0.1 a merací interval je skrátený vo
vytvorenej kópii rozšírenia (``autoMeasureDurationMs``). Bežný tok nevyžaduje žiadne ručné
„zvoliť / pridať / ukončiť / obnoviť“ kliknutia – vloží sa natívna adresa detailu a stlačí Start.
Koordinátor si sám otvorí vlastnú športovú kartu (adresa z natívneho katalógu), úvodný detail aj
kontrolný detail. Test overuje hranice okna, vlastníctvo kariet a neporušenosť cudzej karty.

python -m surebet.tipsport_feed.e2e_auto_prematch [--keep] [--headed] [--chrome CESTA]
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError

from . import devmock
from .e2e import (Browser, EXTENSION_DIR, MOCK, MOCK_PORT, RX_PORT, Receiver, TEST_CONFIG,
                  _assert_no_secrets, find_chrome, wait_for)
from .match_experiment import analyze_record
from .tests_prematch_experiment import MATCH_ID, _cells, _scenario

DETAIL_PATH = f"/kurzy/zapas/hadzana-viborg-esbjerg/{MATCH_ID}/co-sa-tipuje"  # podpohľad; kontrolný detail musí znovu použiť pozorovanú cestu
MEASURE_MS = 7000                           # testovacia skrátená perióda (produkcia má 900000)
SCENARIOS = ("preflight", "stale", "missing", "happy", "covered", "cancel", "quiet", "deny", "nosub", "unsub")


class _StaleReceiver:
    """Zastaraný receiver na porte receivera: prizná iba ``prematch_auto_export`` bez verzie dôkazov 0.3.3."""

    def __init__(self, port: int):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/status":
                    body = json.dumps({"receiver_id": "stale-receiver-0001",
                                       "features": {"prematch_auto_export": True}}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def run(chrome: str, headed: bool = False, keep: bool = False, only: tuple[str, ...] = SCENARIOS) -> None:
    root = Path(tempfile.mkdtemp(prefix="tipsport-auto-pm-"))
    extension = root / "extension"
    shutil.copytree(EXTENSION_DIR, extension)
    config = re.sub(r"autoMeasureDurationMs\s*:\s*\d+\s*,?\s*", "", TEST_CONFIG)
    config = config.replace("autoResyncDefault: true", "autoResyncDefault: false")
    config = config.replace("measureDefault: false,",
                            "measureDefault: false, autoMeasureDurationMs: %d," % MEASURE_MS)
    (extension / "config.js").write_text(config, encoding="utf-8")

    receiver = Receiver(root / "capture.jsonl")
    mock = devmock.MockTipsport(natural_sport=True)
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
            print("Záznam automatického PRE-MATCH testu:", root)
        else:
            shutil.rmtree(root)


def run_scenarios(browser: Browser, receiver: Receiver, mock, root: Path, only) -> None:
    status = receiver.status()
    assert status.get("features", {}).get("prematch_auto_export") is True, (
        "receiver nemá features.prematch_auto_export; najprv nasaď backend automatického exportu")

    popup = browser.open_popup()
    popup_session = browser.attach_session(popup)
    browser.wait_dom_ready(popup_session, "!!document.getElementById('auto-start')")
    cur = [popup_session]                       # popup sa v priebehu testu zatvára a otvára

    def ev(expr):
        return browser.evaluate(cur[0], expr)

    def state():
        return browser.evaluate(cur[0], "(async () => await chrome.runtime.sendMessage({type:'state'}))()")

    def auto():
        return (state() or {}).get("autoTest") or {}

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
                f"http://127.0.0.1:{RX_PORT}/prematch/experiments/{experiment_id}", timeout=10) as r:
            return json.loads(r.read())

    def wait_experiment(experiment_id, pred, what, timeout=45):
        deadline = time.monotonic() + timeout
        row = {}
        while time.monotonic() < deadline:
            try:
                row = experiment_row(experiment_id)
            except HTTPError as error:
                if error.code != 404:
                    raise
                row = {}                        # ešte nezaregistrovaný
            if pred(row):
                return row
            time.sleep(0.2)
        raise AssertionError(f"{what}: {row!r}")

    def tab_exists(tab_id):
        return bool(browser.evaluate(cur[0],
            "(async () => { try { await chrome.tabs.get(%d); return true; } catch (e) { return false; } })()"
            % int(tab_id)))

    def page_targets():
        return {target["targetId"] for target in browser.cmd("Target.getTargets")["targetInfos"]
                if target["type"] == "page"}

    def wait_own_tabs_closed(a, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            ids = [tid for tid in (a.get("sport_tab_id"), a.get("control_tab_id")) if tid]
            if ids and not any(tab_exists(tid) for tid in ids):
                return
            time.sleep(0.2)
        raise AssertionError(f"vlastné karty behu neboli po dokončení zatvorené: {a!r}")

    def start_auto(url):
        """Jediná používateľská akcia: vloženie adresy a Start (žiadne ručné viazanie/pridanie/koniec/obnovenie)."""
        browser.activate(popup)                  # používateľ otvára popup; pozadie môže tlmiť jeho refresh
        try:
            browser.wait_dom_ready(cur[0], "(() => { const b = document.getElementById('auto-start');"
                                   " return !!b && !b.disabled; })()", timeout=15)
        except RuntimeError as error:
            popup_state = ev("({ready: document.readyState, visibility: document.visibilityState,"
                            " startDisabled: document.getElementById('auto-start')?.disabled,"
                            " status: document.getElementById('auto-status')?.textContent,"
                            " autoStarting, autoCancelling, autoError})")
            raise AssertionError(f"Start nepripravený: popup={popup_state!r}, extension={state()!r}") from error
        ev("(() => { const i = document.getElementById('auto-match-url'); i.value = %s;"
           " i.dispatchEvent(new Event('input', {bubbles: true})); })()" % json.dumps(url))
        ev("document.getElementById('auto-start').click()")

    def begin_run():
        start_auto(MOCK + DETAIL_PATH)
        a = wait_auto(lambda a: a.get("phase") == "measuring", "beh vo fáze merania", timeout=50)
        assert a.get("mode") == "prematch", a
        assert a.get("experiment_id"), a
        assert a.get("sport_tab_id") and a.get("detail_tab_id"), a
        assert a.get("interval_started_at") and a.get("deadline_at"), a
        period_ms = (a["deadline_at"] - a["interval_started_at"]) * 1000
        assert abs(period_ms - MEASURE_MS) <= 1, (period_ms, MEASURE_MS)
        assert a.get("control_tab_id") is None, "kontrolný detail sa nesmie otvoriť pred termínom"
        return a

    def reset_mock():
        with mock.lock:
            mock.prematch_overrides.clear()
            mock.prematch_active_overrides.clear()
            mock.sport_mid_mode = "join"
            mock.deny_detail = False

    # --------------------------------------------------------------- neporušená cudzia karta
    # cudzia karta na inej ceste (nie vybraný detail): nesmie vyvolať rýchly 403 mock-denied počas behu
    user_url = MOCK + "/kurzy?delay=200&clean=1"
    user_tab = browser.open(user_url)
    time.sleep(0.5)
    assert user_tab, "cudzia používateľská karta sa neotvorila"

    if "preflight" in only:
        # Zrušenie ešte počas predštartovej prípravy: cancel sa odošle skôr, než sa dokončí start.
        reset_mock()
        reply = browser.evaluate(cur[0], """(() => {
          document.getElementById('auto-match-url').value = %s;
          document.getElementById('auto-start').click();
          const cancelEnabled = !document.getElementById('auto-cancel').disabled;
          document.getElementById('auto-cancel').click();
          return {cancelEnabled};
        })()""" % json.dumps(MOCK + DETAIL_PATH))
        assert reply["cancelEnabled"], "predštart sa nedá zrušiť skutočným tlačidlom"
        time.sleep(2.0)                                   # priestor, aby prípadná vlastná karta vznikla
        a = auto()
        assert a.get("phase") not in ("discovering", "sport", "baseline", "measuring", "control", "saving"), a
        assert not a.get("sport_tab_id") and not a.get("detail_tab_id") and not a.get("control_tab_id"), a
        assert not any(s["path"] == DETAIL_PATH for s in receiver.status()["sources"]), \
            "predštartová karta predsa vznikla"
        experiment_id = a.get("experiment_id")
        if experiment_id:
            try:
                row = experiment_row(experiment_id)
            except HTTPError as error:
                if error.code != 404:
                    raise
                row = {}
            assert not row.get("baseline") and row.get("final") is None, row
        assert state()["settings"]["measure"] is False, state()["settings"]
        print("  ✓ zrušenie počas predštartu: žiadne vlastné karty, žiadny experiment, merací príznak späť vypnutý")

    if "stale" in only:
        # Starý receiver bez verzie dôkazov: štart musí byť odmietnutý a nesmie vzniknúť vlastná karta.
        reset_mock()
        previous_auto = auto()
        targets_before = page_targets()
        receiver.server.shutdown()
        receiver.server.server_close()
        stale = _StaleReceiver(RX_PORT)
        stale.start()
        reply = None
        try:
            reply = browser.evaluate(
                cur[0], "(async () => await chrome.runtime.sendMessage({type:'auto_test_start', url: %s}))()"
                % json.dumps(MOCK + DETAIL_PATH))
            assert reply and reply.get("ok") is False, ("starý receiver nesmie spustiť test", reply)
            time.sleep(2.5)                       # vlastné karty vznikajú do ~2 s; žiadna nesmie pribudnúť
            assert page_targets() == targets_before, "odmietnutý štart predsa otvoril vlastnú kartu"
            assert auto() == previous_auto, "odmietnutý štart nesmie prepísať výsledok predchádzajúceho behu"
            assert state()["settings"]["measure"] is False, "odmietnutý štart nesmie zapnúť meranie"
        finally:
            if reply and reply.get("ok"):
                browser.evaluate(cur[0], "(async () => await chrome.runtime.sendMessage({type:'auto_test_cancel'}))()")
                time.sleep(1.5)
            stale.stop()
            receiver.rx.stop()
            receiver.start()
        print("  ✓ starý receiver (bez prematch_evidence_version) odmietnutý bez vlastných kariet")

    if "missing" in only:
        reset_mock()
        original_offer = mock.offer_body
        removed = []

        def without_selected_match(scope_type, scope_id):
            body = original_offer(scope_type, scope_id)
            if scope_type == "SUPERSPORT" and scope_id == 20:
                for sport in body["offerSuperSports"]:
                    for tab in sport["tabs"]:
                        for annual in tab["offerCompetitionAnnuals"]:
                            removed.extend(match for match in annual["matches"] if match["id"] == MATCH_ID)
                            annual["matches"] = [match for match in annual["matches"] if match["id"] != MATCH_ID]
            return body

        before = mock.hits.get(f"/rest/offer/v3/matches/{MATCH_ID}", 0)
        previous_experiment = auto().get("experiment_id")
        mock.offer_body = without_selected_match
        try:
            start_auto(MOCK + DETAIL_PATH)
            a = wait_auto(lambda a: a.get("experiment_id") != previous_experiment
                          and a.get("phase") not in ("idle", "discovering", "sport"),
                          "rozhodnutie nového behu po zachytení športovej ponuky", timeout=25)
            assert removed, "mock neposkytol ponuku bez zvoleného zápasu"
            assert a.get("phase") == "error", ("zápas mimo ponuky nesmie začať baseline ani interval", a)
            a = wait_auto(lambda a: a.get("phase") == "error" and not a.get("settling"),
                          "ukončená príprava zápasu mimo ponuky")
            assert a.get("interval_started_at") is None and a.get("deadline_at") is None, a
            assert a.get("control_tab_id") is None and not a.get("files"), a
            assert mock.hits.get(f"/rest/offer/v3/matches/{MATCH_ID}", 0) == before + 1, \
                "nesmie sa obnoviť úvodný detail ani otvoriť kontrolný"
            assert all(not tab_exists(a[key]) for key in ("detail_tab_id", "sport_tab_id")), a
            assert state()["settings"]["measure"] is False, state()["settings"]
            try:
                experiment_row(a["experiment_id"])
            except HTTPError as error:
                assert error.code == 404, error
            else:
                raise AssertionError("zápas mimo športovej ponuky vytvoril experiment")
        finally:
            mock.offer_body = original_offer
        print("  ✓ zápas mimo natívnej športovej ponuky: koniec pred baseline, intervalom a kontrolným detailom")

    if "happy" in only:
        reset_mock()
        a = begin_run()
        experiment_id = a["experiment_id"]
        exp = wait_experiment(experiment_id, lambda r: r.get("baseline") and
                              r.get("interval", {}).get("closed_at") is not None,
                              "úvodná snímka po fyzickom zavretí detailu")
        assert exp["baseline"]["body"] == mock.prematch_detail(), "úvodná snímka nie je celý natívny detail"
        assert exp["baseline"]["priced_count"] == 40, exp["baseline"]
        assert exp["baseline"]["tab_id"] == a["detail_tab_id"], (exp["baseline"], a)
        assert exp["interval"]["closed_at"] == a["interval_started_at"], (exp["interval"], a)
        assert not tab_exists(a["detail_tab_id"]), "úvodný detail musí byť fyzicky zatvorený"
        assert a["sport_tab_id"] != a["detail_tab_id"], a
        wait_for(receiver, lambda st: not any(s["path"] == DETAIL_PATH for s in st["sources"]),
                 "odstránený úvodný detail", timeout=15)
        print("  ✓ jeden Start: vlastný úvodný detail zavretý, meranie beží, kontrola ešte nie")

        _, (main_id, covered_id, missed_id), initial = _scenario()
        initial_cells = _cells(initial)
        changes = {opp: round(initial_cells[opp]["odd"] + 0.25, 2)
                   for opp in (main_id, covered_id, missed_id)}
        mock.update_prematch(changes, emit_ids={main_id, covered_id}, roles={"list"})
        mock.update_prematch(changes, emit_ids={missed_id}, roles={"detail"})
        wait_experiment(experiment_id, lambda r: r.get("summary", {}).get("sport_uo_entries", 0) >= 2,
                        "UO z vlastnej športovej karty počas okna")

        # zavretie a znovuotvorenie popupu počas behu nesmie beh zastaviť
        browser.close_tab(popup)
        time.sleep(1.0)
        popup = browser.open_popup()
        cur[0] = browser.attach_session(popup)
        browser.wait_dom_ready(cur[0], "!!document.getElementById('auto-start')")
        reopened = auto()
        assert reopened.get("experiment_id") == experiment_id, reopened
        assert reopened.get("phase") in ("measuring", "control", "saving", "complete"), reopened
        print("  ✓ zatvorenie a znovuotvorenie popupu beh nezastavilo")

        deadline_ts = a["deadline_at"]
        control_ts = None
        while True:
            a = auto()
            now = time.time()
            if a.get("control_tab_id"):
                control_ts = now
                break
            assert now < deadline_ts + 8, "kontrolný detail sa nikdy neotvoril"
            if now < deadline_ts:
                assert not any(s["path"] == DETAIL_PATH for s in receiver.status()["sources"]), \
                    "kontrolný detail sa otvoril pred termínom"
            time.sleep(0.05)
        assert control_ts >= deadline_ts - 0.5, (control_ts, deadline_ts)
        assert a["control_tab_id"] != a["detail_tab_id"] and a["control_tab_id"] != a["sport_tab_id"], a
        print("  ✓ kontrolný detail sa otvoril až po termíne, nie pred ním")

        a = wait_auto(lambda a: a.get("phase") == "complete" and not a.get("settling"),
                      "dokončený beh", timeout=50)
        assert a.get("files") and a.get("report_url"), a
        final = wait_experiment(experiment_id, lambda r: r.get("final"), "kontrolná snímka")
        assert final["outcome"] == "MISSED", final
        summary = final["summary"]
        assert summary["changed_opps"] == 3 and summary["covered_changes"] == 2 \
            and summary["uncovered_changes"] == 1, summary
        assert final["baseline"]["tab_id"] != final["final"]["tab_id"], final
        assert any(o["opp_id"] == missed_id and not o["matched"] for o in final["opportunities"]), \
            final["opportunities"]
        assert final["continuity"]["proven"] is False

        files = a["files"]
        for key in ("markdown", "json", "record"):
            path = Path(files[key])
            assert path.is_file() and path.stat().st_size > 0, (key, files)
            assert Path.cwd().resolve() not in path.resolve().parents, "artefakty nesmú byť v CWD/repe"
        saved = json.loads(Path(files["json"]).read_text(encoding="utf-8"))
        assert saved["experiment_id"] == experiment_id, saved
        assert saved["summary"]["covered_changes"] == 2 \
            and saved["summary"]["uncovered_changes"] == 1, saved
        md = Path(files["markdown"]).read_text(encoding="utf-8")
        assert str(covered_id) in md and str(missed_id) in md, "report vynechal konkrétny detailový drift"
        record = [json.loads(line) for line in Path(files["record"]).read_text(encoding="utf-8").splitlines() if line]
        replayed = next(row for row in analyze_record(record) if row["experiment_id"] == experiment_id)
        assert replayed["outcome"] == saved["outcome"], replayed
        for key in ("changed_opps", "covered_changes", "uncovered_changes"):
            assert replayed["summary"][key] == saved["summary"][key], (key, replayed["summary"])
        assert replayed["baseline"]["body"] == saved["baseline"]["body"]
        assert replayed["final"]["body"] == saved["final"]["body"]
        assert a["report_url"].startswith(f"http://127.0.0.1:{RX_PORT}/"), a["report_url"]
        wait_own_tabs_closed(a)
        print("  ✓ dokončený beh uložil artefakty a nezávisle obnovil rovnaký výsledok")
        print(f"  ✓ jedna hlavná + jedna detailová zmena pokryté, nepokrytá handicapová odhalená (experiment {experiment_id})")

    if "covered" in only:
        reset_mock()
        a = begin_run()
        experiment_id = a["experiment_id"]
        _, (_, covered_id, availability_id), body = _scenario()
        moved = round(_cells(body)[covered_id]["odd"] + 0.25, 2)
        mock.update_prematch({covered_id: moved}, emit_ids={covered_id, availability_id},
                            roles={"list"}, availability={availability_id: False})
        final = wait_experiment(experiment_id, lambda r: r.get("final"), "pokrytá detail-only kontrola", timeout=50)
        assert final["outcome"] == "COVERED", final
        assert final["summary"]["detail_only_price_changed"] == 1
        assert final["summary"]["availability_changed_opps"] == 1
        assert final["summary"]["all_states_match"] is True
        quotes = {quote["opp_id"]: quote for quote in final["opportunities"]}
        assert quotes[covered_id]["detail_only"] and quotes[covered_id]["predicted_odd"] == moved
        assert quotes[covered_id]["covered_by_sport"] is True
        assert quotes[availability_id]["final_betting_enabled"] is False
        assert quotes[availability_id]["predicted_betting_enabled"] is False
        assert quotes[availability_id]["covered_by_sport"] is True
        assert final["subscription"]["namespace_connected"] is True
        assert final["subscription"]["join_room_odds_requested"] is True
        assert final["continuity"]["proven"] is False
        wait_auto(lambda a: a.get("phase") == "complete" and not a.get("settling"),
                  "dokončený rozhodujúci mock", timeout=50)
        print("  ✓ rozhodujúci detail-only kurz aj explicitná dostupnosť doručené športovým UO = COVERED")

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
        wait_for(receiver, lambda st: not any(s["path"] == DETAIL_PATH for s in st["sources"]),
                 "žiadny kontrolný detail po zrušení", timeout=15)
        print("  ✓ zrušenie zastaví beh a po termíne nevytvorí kontrolný detail")

    if "quiet" in only:
        reset_mock()
        a = begin_run()
        experiment_id = a["experiment_id"]
        final = wait_experiment(experiment_id, lambda r: r.get("final"), "kontrolná snímka tichého behu",
                                timeout=50)
        assert final["outcome"] == "AMBIGUOUS_NO_CHANGES", final
        assert final["summary"]["all_prices_match"] and final["summary"]["changed_opps"] == 0, final["summary"]
        assert final["continuity"]["proven"] is False
        subscription = final["subscription"]
        assert subscription["status"] == "REQUESTED", subscription
        assert subscription["namespace_connected"] is True and subscription["join_room_odds_requested"] is True
        assert subscription["observed_uo_messages"] == 0
        wait_auto(lambda a: a.get("phase") == "complete" and not a.get("settling"),
                 "dokončený tichý beh", timeout=50)
        print("  ✓ nezmenené ceny sú nejednoznačný výsledok, nie potvrdenie kontinuity")

    if "deny" in only:
        reset_mock()
        a = begin_run()
        experiment_id = a["experiment_id"]
        before = mock.hits.get(f"/rest/offer/v3/matches/{MATCH_ID}", 0)
        mock.deny_detail = True
        a = wait_auto(lambda a: a.get("phase") in ("aborted", "error") and not a.get("settling"),
                      "zastavenie pri HTTP 403", timeout=70)
        assert a.get("files") and "403" in a.get("error", ""), a
        incomplete = json.loads(Path(a["files"]["json"]).read_text(encoding="utf-8"))
        assert incomplete["final"] is None and incomplete["summary"]["changed_opps"] is None, incomplete
        hits = mock.hits.get(f"/rest/offer/v3/matches/{MATCH_ID}", 0)
        assert hits == before + 1, (before, hits)
        time.sleep(3)
        assert mock.hits.get(f"/rest/offer/v3/matches/{MATCH_ID}", 0) == hits, "403 sa opakovane skúšalo"
        assert experiment_row(experiment_id).get("final") is None, "403 nesmie vyrobiť kontrolnú snímku"
        print("  ✓ HTTP 403 zastaví beh bez opakovania požiadavky")

    def subscription_run(mode):
        """Beh bez zmien cien s úvodným MID/ODDS odberom športovej stránky podľa režimu mocku."""
        reset_mock()
        mock.sport_mid_mode = mode
        try:
            a = begin_run()
            experiment_id = a["experiment_id"]
            wait_auto(lambda x: x.get("phase") == "complete" and not x.get("settling"),
                      "dokončený beh", timeout=50)
            row = wait_experiment(experiment_id, lambda r: r.get("final"), "kontrolná snímka")
            return a, row
        finally:
            mock.sport_mid_mode = "join"

    if "nosub" in only:
        a, final = subscription_run("none")
        wait_own_tabs_closed(a)
        assert final["outcome"] == "NO_SUBSCRIPTION", final
        sub = final["subscription"]
        assert sub["status"] == "NO_SUBSCRIPTION" and sub["capture_complete"] is True, sub
        assert sub["namespace_connected"] is False and sub["join_room_odds_requested"] is False, sub
        assert sub["observed_uo_messages"] == 0, sub
        for code in ("MID_CONNECT_NOT_OBSERVED", "ODDS_JOIN_NOT_OBSERVED", "TARGET_UO_NOT_OBSERVED"):
            assert code in sub["missing_evidence"], sub
        assert final["summary"]["changed_opps"] == 0 and final["summary"]["all_prices_match"] is True, final["summary"]
        assert final["continuity"]["proven"] is False and final["continuity"]["status"] != "OBSERVED_BREAK"
        print("  ✓ zachytená športová karta bez MID/ODDS odberu je NO_SUBSCRIPTION, nie ticho")

    if "unsub" in only:
        a, final = subscription_run("leave")
        wait_own_tabs_closed(a)
        sub = final["subscription"]
        assert sub["status"] == "NO_SUBSCRIPTION" and sub["capture_complete"] is True, sub
        assert sub["namespace_connected"] is True and sub["join_room_odds_requested"] is False, sub
        assert any(socket.get("join_room_odds_at") is not None for socket in sub["sockets"]), sub["sockets"]
        assert "ODDS_JOIN_NOT_OBSERVED" in sub["missing_evidence"], sub
        assert final["outcome"] == "NO_SUBSCRIPTION", final
        print("  ✓ pozorované JOIN_ROOM ODDS aj neskorší skutočný LEAVE_ROOM = zrušený odber, NO_SUBSCRIPTION")

    # --------------------------------------------------------------- cudzia karta ostáva nedotknutá
    targets = {t["targetId"]: t.get("url") for t in browser.cmd("Target.getTargets")["targetInfos"]}
    assert targets.get(user_tab) == user_url, "pôvodná používateľská karta sa zmenila alebo zmizla"
    print("  ✓ pôvodná používateľská karta ostala nedotknutá")

    _assert_no_secrets(root / "capture.jsonl", "automatický PRE-MATCH test")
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
    print("Automatický PRE-MATCH Chrome E2E prešiel")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
