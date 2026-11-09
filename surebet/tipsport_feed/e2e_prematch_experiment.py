"""Chrome E2E PRE-MATCH experimentu iba proti localhost devmocku; nikdy proti Tipsportu.

python -m surebet.tipsport_feed.e2e_prematch_experiment [--keep] [--headed]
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
from pathlib import Path
from urllib.request import urlopen

from . import devmock
from .e2e import (Browser, EXTENSION_DIR, MOCK, MOCK_PORT, RX_PORT, Receiver, TEST_CONFIG,
                  _assert_no_secrets, find_chrome, wait_for)
from .tests_prematch_experiment import MATCH_ID, _cells, _scenario
from .match_experiment import analyze_record

SPORT_PATH = "/kurzy/hadzana-20"
DETAIL_PATH = f"/kurzy/zapas/mock/{MATCH_ID}"


def run(chrome: str, headed: bool = False, keep: bool = False) -> None:
    root = Path(tempfile.mkdtemp(prefix="tipsport-pm-experiment-"))
    extension = root / "extension"
    shutil.copytree(EXTENSION_DIR, extension)
    (extension / "config.js").write_text(TEST_CONFIG.replace("autoResyncDefault: true", "autoResyncDefault: false"))
    receiver = Receiver(root / "capture.jsonl")
    mock = devmock.MockTipsport()
    server = devmock.make_server(mock, MOCK_PORT)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    browser = Browser(chrome, extension, root / "profile", headed)
    try:
        popup = browser.open_popup()
        popup_session = browser.attach_session(popup)
        browser.wait_dom_ready(popup_session, "!!document.getElementById('measure')")

        def state():
            return browser.evaluate(popup_session, "(async () => await chrome.runtime.sendMessage({type:'state'}))()")

        def act(target, button, path):
            deadline = time.monotonic() + 10
            while True:
                browser.activate(target)
                active = (state().get("active") or {})
                enabled = browser.evaluate(popup_session, "(() => { const b=document.getElementById(%s); return !!b && !b.disabled; })()" % json.dumps(button))
                if active.get("path") == path and enabled:
                    browser.evaluate(popup_session, "document.getElementById(%s).click()" % json.dumps(button))
                    return
                assert time.monotonic() < deadline, (button, active)
                time.sleep(0.1)

        def capture_popup(name):
            browser.activate(popup)
            browser.evaluate(popup_session, "new Promise(resolve => setTimeout(resolve, 2200))")
            clip = browser.evaluate(popup_session,
                "({x:0,y:0,width:document.body.offsetWidth+24,height:document.body.scrollHeight+24,scale:1})")
            browser._id += 1
            request_id = browser._id
            browser.ws.send(json.dumps({"sessionId": popup_session, "id": request_id,
                "method": "Page.captureScreenshot", "params": {"format": "png", "clip": clip,
                                                              "captureBeyondViewport": True}}))
            while True:
                reply = json.loads(browser.ws.recv())
                if reply.get("id") == request_id:
                    assert "error" not in reply, reply
                    (root / name).write_bytes(base64.b64decode(reply["result"]["data"]))
                    return

        def experiment(experiment_id):
            return next((row for row in receiver.status()["capacity"].get("prematch_experiments", [])
                         if row["experiment_id"] == experiment_id), {})

        def wait_experiment(experiment_id, predicate, description):
            wait_for(receiver, lambda status: predicate(next((row for row in status["capacity"].get("prematch_experiments", [])
                     if row["experiment_id"] == experiment_id), {})), description)
            return experiment(experiment_id)

        sport = browser.open(MOCK + SPORT_PATH + "?offer=20&clean=1&socket_role=sport&delay=500")
        wait_for(receiver, lambda status: status["prematch"]["selections"] > 0
                 and any(client.alive and client.role == "sport" and ("MID8424987sk", "ODDS") in client.rooms
                         for client in mock.clients), "prirodzený športový socket ešte pred zapnutím merania")
        browser.evaluate(popup_session, "(() => { const b=document.getElementById('measure'); b.checked=true; b.dispatchEvent(new Event('change')); })()")
        deadline = time.monotonic() + 10
        while not state()["settings"]["measure"]:
            assert time.monotonic() < deadline
            time.sleep(0.1)
        act(sport, "bind-sport", SPORT_PATH)
        browser.wait_dom_ready(popup_session,
            "(async()=>!!(await chrome.runtime.sendMessage({type:'state'})).sportSource)()")
        # Žiadny reload športovej karty: musí sa merať jej už existujúci socket.
        other = browser.open(MOCK + SPORT_PATH + "?offer=20&clean=1&socket_role=other&delay=500")

        def begin():
            previous_id = (state().get("testMatches", {}).get(str(MATCH_ID)) or {}).get("experiment_id")
            detail = browser.open(MOCK + DETAIL_PATH + "?delay=500")
            act(detail, "add-test", DETAIL_PATH)
            browser.activate(detail)
            deadline = time.monotonic() + 10
            while True:
                selected = state().get("testMatches", {}).get(str(MATCH_ID)) or {}
                experiment_id = selected.get("experiment_id")
                if experiment_id and experiment_id != previous_id:
                    break
                assert time.monotonic() < deadline, ("nový manuálny experiment potrebuje nové UUID", selected)
                time.sleep(0.1)
            act(detail, "reload", DETAIL_PATH)
            result = wait_experiment(experiment_id, lambda row: row.get("baseline") is not None,
                                     "úplný PRE-MATCH detail")
            assert result["baseline"]["body"] == mock.prematch_detail()
            assert result["baseline"]["priced_count"] == 40
            browser.close_tab(detail)
            closed = wait_experiment(experiment_id, lambda row: row.get("interval", {}).get("closed_at") is not None,
                                     "fyzicky zatvorený detail")
            assert closed["baseline"]["body"] == result["baseline"]["body"]
            return experiment_id

        def finish(experiment_id):
            if not experiment(experiment_id).get("interval", {}).get("ended_explicitly"):
                act(sport, "end-interval", SPORT_PATH)
            wait_experiment(experiment_id, lambda row: row.get("interval", {}).get("ended_explicitly"), "ukončený interval")
            control = browser.open(MOCK + DETAIL_PATH + "?delay=500")
            wait_for(receiver, lambda status: any(source["path"] == DETAIL_PATH for source in status["sources"]), "kontrolná karta")
            act(control, "reload", DETAIL_PATH)
            result = wait_experiment(experiment_id, lambda row: row.get("final") is not None, "kontrolný snapshot")
            return result, control

        experiment_id = begin()
        _, (main_id, covered_id, missed_id), initial = _scenario()
        initial_cells = _cells(initial)
        changes = {opp_id: round(initial_cells[opp_id]["odd"] + 0.25, 2)
                   for opp_id in (main_id, covered_id, missed_id)}
        mock.update_prematch(changes, emit_ids={main_id, covered_id}, roles={"sport"})
        mock.update_prematch(changes, emit_ids={missed_id}, roles={"other", "detail"})
        wait_experiment(experiment_id, lambda row: row.get("summary", {}).get("sport_uo_entries", 0) >= 2,
                        "UO zo športovej karty")
        act(sport, "end-interval", SPORT_PATH)
        wait_experiment(experiment_id, lambda row: row.get("interval", {}).get("ended_explicitly"), "pevný koniec intervalu")
        mock.update_prematch(changes, emit_ids={missed_id}, roles={"sport"})  # po konci nesmie opraviť dôkaz
        result, control = finish(experiment_id)
        assert result["outcome"] == "MISSED", result
        summary = result["summary"]
        assert summary["changed_opps"] == 3 and summary["covered_changes"] == 2 and summary["uncovered_changes"] == 1, summary
        assert summary["detail_only_changed"] == 2 and summary["detail_only_covered"] == 1, summary
        assert result["baseline"]["tab_id"] != result["final"]["tab_id"]
        assert any(row["opp_id"] == missed_id and not row["matched"] for row in result["opportunities"])
        assert result["continuity"]["proven"] is False
        capture_popup("popup-drift.png")
        act(control, "save-report", DETAIL_PATH)
        deadline = time.monotonic() + 15
        while True:
            saved = browser.evaluate(popup_session,
                "(async () => (await chrome.storage.session.get('manualReport')).manualReport)()")
            if saved and saved.get("experiment_id") == experiment_id:
                break
            assert time.monotonic() < deadline, ("ručný PRE-MATCH export nebol uložený", saved)
            time.sleep(0.1)
        with urlopen(f"http://127.0.0.1:{RX_PORT}/prematch/experiments/{experiment_id}/report.json", timeout=10) as response:
            portable = json.load(response)
        replayed = analyze_record(portable["evidence"]["records"])[0]
        assert replayed["outcome"] == "MISSED"
        assert replayed["summary"]["covered_changes"] == 2 and replayed["summary"]["uncovered_changes"] == 1
        assert replayed["baseline"]["body"] == result["baseline"]["body"]
        print("  ✓ ručný PRE-MATCH report z popupu obsahuje pôvodné dôkazy a dá rovnaký nezávislý drift")
        browser.close_tab(control)
        print("  ✓ športová karta pokryla hlavný aj detailný kurz; iná karta a neskoré UO nezakryli nepokrytú zmenu")

        quiet_id = begin()
        quiet, quiet_control = finish(quiet_id)
        assert quiet["outcome"] == "AMBIGUOUS_NO_CHANGES", quiet
        assert quiet["summary"]["all_prices_match"] and quiet["summary"]["changed_opps"] == 0
        assert quiet["continuity"]["proven"] is False
        browser.close_tab(quiet_control)
        print("  ✓ nezmenené ceny sú nejednoznačný výsledok, nie potvrdenie kontinuity")

        matched_id = begin()
        current_cells = _cells(mock.prematch_detail())
        matched_changes = {opp_id: round(current_cells[opp_id]["odd"] + 0.10, 2)
                           for opp_id in (main_id, covered_id, missed_id)}
        mock.update_prematch(matched_changes, emit_ids=set(matched_changes), roles={"sport"})
        wait_experiment(matched_id, lambda row: row.get("summary", {}).get("sport_uo_entries", 0) >= 3,
                        "všetky tri športové cenové zmeny")
        matched, matched_control = finish(matched_id)
        assert matched["outcome"] == "COVERED", matched
        assert matched["summary"]["covered_changes"] == 3 and matched["summary"]["uncovered_changes"] == 0
        assert matched["continuity"]["proven"] is False
        browser.close_tab(matched_control)
        print("  ✓ zhodné meniace sa ceny dokazujú iba pokrytie pozorovaných zmien, nie úplnú kontinuitu")

        avail_id = begin()
        availability = {main_id: False}   # syntetický prechod dostupnosti; nie je dôkaz reálnej Tipsport schémy UO
        mock.update_prematch({}, emit_ids={main_id}, roles={"sport"}, availability=availability)
        wait_experiment(avail_id, lambda row: row.get("summary", {}).get("sport_uo_entries", 0) >= 1,
                        "športové UO s explicitným príznakom dostupnosti")
        avail, avail_control = finish(avail_id)
        assert avail["outcome"] == "AMBIGUOUS_NO_CHANGES", avail
        avail_summary = avail["summary"]
        assert avail_summary["availability_changed_opps"] == 1 and avail_summary["all_prices_match"] is True, avail_summary
        quote = next(row for row in avail["opportunities"] if row["opp_id"] == main_id)
        assert quote["availability_changed"] is True and quote["price_changed"] is False, quote
        assert quote["initial_betting_enabled"] is True and quote["final_betting_enabled"] is False, quote
        assert quote["covered_by_sport"] is True and "dostupnosť pokrylo" in quote["reason"], quote
        browser.close_tab(avail_control)
        print("  ✓ vypnutie dostupnosti pokrylo explicitné športové UO (syntetický tvar, nie reálna schéma)")

        queued_id = begin()
        current = _cells(mock.prematch_detail())[main_id]["odd"]
        queued_change = {main_id: round(current + 0.10, 2)}
        mock.update_prematch(queued_change, emit_ids={main_id}, roles={"sport"})
        wait_experiment(queued_id, lambda row: row.get("summary", {}).get("sport_uo_entries", 0) >= 1,
                        "športový kurz pred kontrolou čakajúcej fronty")
        act(sport, "end-interval", SPORT_PATH)
        wait_experiment(queued_id, lambda row: row.get("interval", {}).get("ended_explicitly"), "koniec merania fronty")
        with receiver.rx._lock:  # blokovaný príjem, nie umelé udržiavanie socketu
            mock.update_prematch(queued_change, emit_ids={main_id}, roles={"sport"})
            queued_control = browser.open(MOCK + DETAIL_PATH + "?delay=500")
            deadline = time.monotonic() + 10
            while state()["testMatches"][str(MATCH_ID)]["phase"] != "complete":
                assert time.monotonic() < deadline, "Chrome nezachytil kontrolný REST"
                time.sleep(0.1)
            assert any(source["path"] == DETAIL_PATH and source["mqueue"] > 0 for source in state()["sources"])
            browser.close_tab(queued_control)
        queued = wait_experiment(queued_id, lambda row: row.get("final") is not None,
                                 "kontrolný detail zavretý ešte pred potvrdením meracej fronty")
        assert queued["final"]["body"] == mock.prematch_detail()
        assert queued["summary"]["covered_changes"] == 1 and queued["summary"]["uncovered_changes"] == 0
        wait_for(receiver, lambda status: not any(source["path"] == DETAIL_PATH for source in status["sources"]),
                 "odstránený detail bez straty zachytenej snímky")
        print("  ✓ čakajúca úplná kontrolná snímka prežila fyzické zatvorenie pred doručením")

        loss_id = begin()
        with mock.lock:
            sport_clients = [client for client in mock.clients if client.alive and client.role == "sport"]
        for client in sport_clients:
            client.close()
        loss = wait_experiment(loss_id, lambda row: row.get("continuity", {}).get("status") == "OBSERVED_BREAK",
                               "pozorovaný výpadok športového socketu")
        assert loss["continuity"]["proven"] is False
        assert loss["final"] is None and loss["summary"]["changed_opps"] is None
        print("  ✓ strata športového socketu zostala explicitným protidôkazom")

        denied_detail = browser.open(MOCK + DETAIL_PATH + "?denied=1&delay=500")
        act(denied_detail, "add-test", DETAIL_PATH)
        denied_id = state()["testMatches"][str(MATCH_ID)]["experiment_id"]
        act(denied_detail, "reload", DETAIL_PATH)
        denied = wait_experiment(denied_id, lambda row: row.get("outcome") == "ABORTED", "zastavenie pri HTTP 403")
        assert state()["testMatches"][str(MATCH_ID)]["phase"] == "paused"
        assert denied["continuity"]["proven"] is False
        assert denied["final"] is None and denied["summary"]["uncovered_changes"] is None
        capture_popup("popup-paused.png")
        browser.close_tab(denied_detail)
        print("  ✓ HTTP 403 zastaví PRE-MATCH experiment bez obchádzania a bez automatického obnovenia")

        # Fresh native navigation can prove absence; an old socket cannot.
        browser.close_tab(sport)
        mock.sport_mid_mode = "none"
        sport = browser.open(MOCK + SPORT_PATH + "?offer=20&clean=1&socket_role=sport&delay=500")
        act(sport, "bind-sport", SPORT_PATH)
        sport_session = browser.attach_session(sport)
        previous_origin = browser.evaluate(sport_session, "performance.timeOrigin")
        act(sport, "reload", SPORT_PATH)
        browser.wait_dom_ready(sport_session,
            f"document.readyState === 'complete' && performance.timeOrigin > {previous_origin}")
        absent_id = begin()
        price = round(_cells(mock.prematch_detail())[covered_id]["odd"] + 0.33, 2)
        mock.update_prematch({covered_id: price}, emit_ids=set(), roles={"sport"})
        absent, absent_control = finish(absent_id)
        assert absent["outcome"] == "NO_SUBSCRIPTION", absent
        assert absent["subscription"]["capture_complete"] is True
        assert absent["summary"]["detail_only_price_changed"] == 1
        assert absent["summary"]["covered_changes"] == 0 and absent["continuity"]["proven"] is False
        browser.close_tab(absent_control)
        print("  ✓ ručná obnova športovej karty preukázala NO_SUBSCRIPTION pri skutočnom kontrolnom rozdiele")

        # Disabling measurement invalidates navigation proof even if the tab stays open.
        for enabled in (False, True):
            browser.evaluate(popup_session,
                "(() => { const b=document.getElementById('measure'); b.checked=%s; b.dispatchEvent(new Event('change')); })()"
                % json.dumps(enabled))
            deadline = time.monotonic() + 10
            while state()["settings"]["measure"] != enabled:
                assert time.monotonic() < deadline
                time.sleep(0.1)
        interrupted_id = begin()
        mock.update_prematch({covered_id: round(price + 0.07, 2)}, emit_ids=set(), roles={"sport"})
        interrupted, interrupted_control = finish(interrupted_id)
        assert interrupted["subscription"]["capture_complete"] is False
        assert interrupted["outcome"] != "NO_SUBSCRIPTION"
        assert "CAPTURE_COMPLETENESS_NOT_ESTABLISHED" in interrupted["continuity"]["missing_evidence"]
        browser.close_tab(interrupted_control)
        print("  ✓ vypnutie/zapnutie merania bez novej navigácie nemôže predstierať negatívny dôkaz odberu")
        _assert_no_secrets(root / "capture.jsonl", "PRE-MATCH experiment")
        receiver.rx.wait_idle()
        from .capacity_report import build_report, render_markdown
        report = build_report(str(root / "capture.jsonl"), phase="PRE-MATCH sport-only localhost E2E")
        reported = next(row for row in report["prematch_experiments"] if row["experiment_id"] == experiment_id)
        assert reported["summary"]["covered_changes"] == 2 and reported["summary"]["uncovered_changes"] == 1
        (root / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))
        (root / "report.md").write_text(render_markdown(report))
        print("  ✓ report nezávisle rekonštruuje rovnaký výsledok z raw záznamu, súkromné markery neunikli")
    finally:
        failed = sys.exc_info()[0] is not None
        browser.quit()
        server.shutdown(); server.server_close()
        receiver.server.shutdown(); receiver.server.server_close(); receiver.rx.stop()
        if keep or failed:
            print("Záznam experimentu:", root)
        else:
            shutil.rmtree(root)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--chrome", default=find_chrome())
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args(argv)
    if not args.chrome:
        parser.error("chýba Chrome for Testing; zadaj --chrome")
    run(args.chrome, args.headed, args.keep)
    print("PRE-MATCH experiment Chrome E2E prešiel")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
