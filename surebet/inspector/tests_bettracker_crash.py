"""§15.7 crash testy: skutočné smrti subprocessu v bodoch COMMIT/HTTP/klik/platba.

Dieťa zdieľa ten istý adresár/DB ako rodič,
vykoná presne jeden krok a buď sa úmyselne zabije (`os._exit(137)` po
potvrdenom commite/zápise), alebo odovzdá výsledok cez stdout JSON.
Rodič potom DB znova otvorí cez `Flow.open()` (recover) a overí stav.
Žiadne reálne údaje, žiadna sieť, žiadny produkčný súbor.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PY = sys.executable

CHILD = textwrap.dedent("""
    import json, os, sys
    sys.path.insert(0, os.environ["PYTHONPATH"])
    from surebet.inspector.tests_bettracker_flow import Flow
    base, mode = sys.argv[1], sys.argv[2]
    f = Flow(base)
    out = {}
    if mode == "ready":
        f.ready(intent=False)
    elif mode == "intent":
        f.ready()
        out = {"op": f.op, "ticket": f.detail()["tickets"][0]["id"],
               "state": f.detail()["state"]}
    elif mode == "submitted":
        f.ready()
        f.act("submitted", 0, submitted_us=f.clock.us())
        out = {"op": f.op, "ticket": f.detail()["tickets"][0]["id"]}
    elif mode == "accept":
        f.ready()
        f.accept(0, 4760, "2.2")
        out = {"op": f.op, "ticket": f.detail()["tickets"][0]["id"]}
    elif mode == "decision":
        f.ready()
        f.accept(0, 4760, "2.2")
        dec = f.act("decision", 0, result="won", decided_us=f.clock.us(),
                    cost_minor=4760, evidence=f.evidence("crash-decision"))
        out = {"op": f.op, "ticket": f.detail()["tickets"][0]["id"],
               "decision_seq": dec["seq"]}
    elif mode == "lostaccept":
        f.ready()
        sent = f.cmd("accept", 0, accepted_minor=4760, accepted_odds="2.2",
                     accepted_us=f.clock.us(), submitted_us=f.clock.us(),
                     external_id="A0", evidence=f.evidence("R0"))
        f.co.command(sent)
        out = {"op": f.op, "request_id": sent["request_id"], "command": sent}
    if mode != "lostaccept":
        os._exit(137)
    print("BETCRASH-RESULT " + json.dumps(out))
""")


def _child(base, mode, *, kill=False):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run([PY, "-B", "-c", CHILD, str(base), mode],
                          cwd=str(base), env=env, capture_output=True,
                          text=True, timeout=120)
    if kill:
        assert proc.returncode == 137, (mode, proc.returncode, proc.stdout[-500:], proc.stderr[-2000:])
        return None
    assert proc.returncode == 0, (mode, proc.stdout[-500:], proc.stderr[-3000:])
    for line in proc.stdout.splitlines():
        if line.startswith("BETCRASH-RESULT "):
            return json.loads(line[len("BETCRASH-RESULT "):])
    raise AssertionError(f"dieťa {mode} nevrátilo výsledok:\n{proc.stdout}\n{proc.stderr}")


def _flow(tmp):
    """Znovaotvorenie existujúcej knihy po smrti dieťaťa (bez migrate/configure)."""
    from types import SimpleNamespace
    from surebet.inspector.tests_bettracker_flow import Flow
    from surebet.inspector import tests_betproof as feed
    f = object.__new__(Flow)
    f.base = Path(tmp)
    f.db = f.base / "v2.db"
    f.path = f.base / "scanner.json"
    f.backups = f.base / "copies"
    f.clock = _clock_of(tmp)
    f.selection = feed.make_selection(f.clock)
    f.first = f.clock.t - 50
    f.arb = feed.FakeArb(f.clock, *feed.make_inspector_row(f.clock, f.selection))
    f.arb.revalidator = SimpleNamespace(min_profit_pct=1.)
    f.op = None
    f.open()
    view = f.co.read("overview", {})
    f.accounts = [a["id"] for a in view["accounts"]]
    f.refresh()
    return f


def _clock_of(tmp):
    """Hodiny z DB: max recorded_us z udalostí, inak MutableClock teraz."""
    import sqlite3
    from surebet.inspector.tests_betproof import MutableClock
    db_path = Path(tmp) / "v2.db"
    clock = MutableClock()
    if db_path.exists():
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            row = con.execute("SELECT MAX(recorded_us) FROM events").fetchone()
            con.close()
            if row and row[0]:
                clock.t = row[0] / 1_000_000 + 1
        except sqlite3.Error:
            pass
    return clock


def _account_by_book(f, idx):
    view = f.co.read("overview", {})
    acc_id = f.detail()["tickets"][idx]["account"] if f.op else f.accounts[idx]
    return next(a for a in view["accounts"] if a["id"] == acc_id)


def _expect(fn, code=None, status=None):
    from surebet.inspector.redesign.bettracker_store import BetError
    try:
        fn()
    except BetError as exc:
        if code is not None:
            assert exc.code == code, (code, exc.code, exc.message)
        if status is not None:
            assert exc.status == status, (status, exc.status)
        return exc
    raise AssertionError(f"čakal BetError {code}")



def _adopt_op(f):
    items = f.co.read("operations", {})["items"]
    assert items, "po reštarte chýba operácia"
    f.op = items[0]["id"]
    return f.detail()

def death_after_intent_commit(tmp):
    """Smrť po COMMIT intent: startup recover -> submission_unknown, H držaný."""
    _child(tmp, "intent", kill=True)
    f = _flow(tmp)
    try:
        op = _adopt_op(f)
        t0, t1 = op["tickets"]
        assert t0["submission"] == "unknown", t0
        assert t1["hold_minor"] == 5236, t1
        assert op["state"] == "submission_unknown", op["state"]
        assert "intent" not in op["allowed_actions"], op["allowed_actions"]
        a0 = _account_by_book(f, 0)
        assert a0["held"] == 4760, a0
    finally:
        f.co.close()


def death_before_intent_commit(tmp):
    """Smrť pred intent (iba reserve+prepare+ready): žiadny unknown, žiadny pokus."""
    _child(tmp, "ready", kill=True)
    f = _flow(tmp)
    op = _adopt_op(f)
    subs = [t["submission"] for t in op["tickets"]]
    assert "unknown" not in subs and "intent_recorded" not in subs, subs
    assert "attempted" not in subs, subs
    f.co.close()


def death_after_reported_click(tmp):
    """Smrť po operátorom nahlásenom kliku (submitted): attempted -> unknown, H držaný."""
    _child(tmp, "submitted", kill=True)
    f = _flow(tmp)
    try:
        op = _adopt_op(f)
        t0 = op["tickets"][0]
        assert t0["submission"] == "unknown", t0
        assert t0["hold_minor"] == 4760, t0
        assert op["state"] == "submission_unknown", op["state"]
        # žiadny automatický nový pokus/okno: intent nie je povolený
        assert "intent" not in op["allowed_actions"], op["allowed_actions"]
    finally:
        f.co.close()


def lost_accept_response(tmp):
    """Strata HTTP odpovede po prijatí: rovnaký request_id replay = duplicate, jeden debit."""
    sent = _child(tmp, "lostaccept")
    f = _flow(tmp)
    try:
        # dieťa odoslalo accept cez command(), ale "odpoveď sa stratila":
        # rodič replayne presne ten istý príkaz
        f.op = sent["op"]
        f.refresh(0)
        replay = f.co.command(sent["command"])
        assert replay.get("duplicate") is True, replay
        op = f.detail()
        t0 = op["tickets"][0]
        assert t0["submission"] == "accepted", t0
        assert t0["accepted_minor"] == 4760 and t0["accepted_odds"] == "2.2", t0
        a0 = _account_by_book(f, 0)
        assert a0["cash"] == 5240 and a0["held"] == 0 and a0["open_cost"] == 4760, a0
        # zmenené telo s rovnakým request_id -> 409, bez druhého debitu
        bad = json.loads(json.dumps(sent["command"]))
        bad["data"]["accepted_minor"] = 4700
        _expect(lambda: f.co.command(bad), "idempotency_conflict", 409)
        a0b = _account_by_book(f, 0)
        assert a0b["cash"] == 5240, a0b
    finally:
        f.co.close()


def death_after_accept_commit(tmp):
    """Smrť po COMMIT prijatia: nový proces vidí accepted, presne jeden debit, bez okna."""
    _child(tmp, "accept", kill=True)
    f = _flow(tmp)
    try:
        op = _adopt_op(f)
        t0 = op["tickets"][0]
        assert t0["submission"] == "accepted" and t0["accepted_minor"] == 4760, t0
        assert t0["hold_minor"] == 0, t0
        a0 = _account_by_book(f, 0)
        assert a0["cash"] == 5240 and a0["open_cost"] == 4760, a0
        assert t0.get("prepare_id") in (None, ""), t0
    finally:
        f.co.close()


def death_between_decision_and_credit(tmp):
    """Smrť medzi rozhodnutím a platbou: žiadny výnos, open_minor ostáva, kredit doplniteľný."""
    out = _child(tmp, "decision", kill=True)
    assert out is None
    f = _flow(tmp)
    try:
        # op sa po reštarte musí nájsť cez zoznam operácií (nový Flow nemá op)
        items = f.co.read("operations", {})["items"]
        assert items, "žiadna operácia po reštarte"
        f.op = items[0]["id"]
        op = f.detail()
        t0 = op["tickets"][0]
        assert t0["submission"] == "accepted", t0
        assert t0.get("decided_us") is not None, t0
        # nerozhodnutá platba nie je výnos: cash nezmenený, open_cost plný
        a0 = _account_by_book(f, 0)
        assert a0["cash"] == 5240 and a0["open_cost"] == 4760, a0
        assert t0["pending_cost_minor"] == 4760, t0
        assert t0["decisions"][0]["credited"] is False, t0
        # kredit je po reštarte doplniteľný práve raz
        dec_seq = None
        for ev in f.co.read("audit", {"ticket": t0["id"]})["items"]:
            if ev.get("kind") == "decision":
                dec_seq = ev["seq"]
        assert dec_seq is not None
        f.act("credit", 0, decision_seq=dec_seq, cost_minor=4760,
              gross_minor=10472, fee_minor=0, credited_us=f.clock.us(),
              evidence=f.evidence("crash-credit"))
        t0b = f.detail()["tickets"][0]
        assert t0b["decisions"][0]["credited"] is True and t0b["open_minor"] == 0, t0b
        a0b = _account_by_book(f, 0)
        assert a0b["cash"] == 5240 + 10472 and a0b["open_cost"] == 0, a0b
    finally:
        f.co.close()


def older_restore_blocks_resume(tmp):
    """Obnova staršej zálohy: resume blokuje do rekonciliácie každého účtu po restore markeri."""
    from surebet.inspector.tests_bettracker_flow import Flow
    from surebet.inspector.redesign.bettracker_schema import backup, restore
    f = Flow(tmp)
    f.ready()
    f.accept(0, 4760, "2.2")
    # konzistentná záloha po prijatí
    bak = Path(tmp) / "older.sqlite3"
    brep = backup(f.db, bak)
    assert brep["last_seq"] > 0
    # ďalší účtovný fakt po zálohe (credit), ktorý obnova nesmie ticho preskočiť
    dec = f.act("decision", 0, result="won", decided_us=f.clock.us(),
                cost_minor=4760, evidence=f.evidence("crash-older-decision"))
    f.act("credit", 0, decision_seq=dec["seq"], cost_minor=4760,
          gross_minor=10472, fee_minor=0, credited_us=f.clock.us(),
          evidence=f.evidence("crash-older-credit"))
    assert _account_by_book(f, 0)["cash"] == 5240 + 10472
    f.co.close()
    restored = Path(tmp) / "restored.db"
    f.clock.advance(1)
    rrep = restore(bak, restored, now=f.clock.us())
    assert rrep["restore_pending"] is True and rrep["stopped"] is True
    assert rrep["last_seq"] == brep["last_seq"] + 1
    # nový Flow nad obnovenou DB: Flow vždy migrate(None) na f.db; obnovu
    # preto pripojíme priamo cez Ledger/Coordinator ručne
    from surebet.inspector.bettracker import Coordinator
    from surebet.inspector.bettracker_test_server import _guard
    from surebet.inspector.redesign.bettracker_store import Ledger
    clock = f.clock
    store = Ledger(restored, now=clock.us, backup_dir=f.backups)
    co = Coordinator(store, f.arb, f.path, _guard, clock)
    co.recover(clock.us(), startup=True)
    try:
        view = co.read("overview", {})
        assert view["restore_pending"] is True and view["stopped"] is True, view
        # resume pred rekonciliáciou -> 409 (invalid_transition/stale_version)
        resume = dict(request_id=str(uuid.uuid4()), action="resume",
                      data=dict(reason="obnova"), confirmed=True,
                      expected=dict(control=view["control"]))
        _expect(lambda: co.command(resume))
        view2 = co.read("overview", {})
        assert view2["restore_pending"] is True
        # Aj výpis so správnou sumou musí byť novší než obnova.
        stale = view2["accounts"][0]["id"]
        for acc in view2["accounts"]:
            cmd = dict(request_id=str(uuid.uuid4()), action="reconcile",
                       data=dict(account=acc["id"], statement_minor=acc["cash"],
                                 observed_us=clock.us() - int(acc["id"] == stale),
                                 evidence=dict(type="account_statement",
                                               reference="restore-check",
                                               at_us=clock.us()),
                                 reason="porovnanie po obnove"),
                       confirmed=True,
                       expected=dict(control=view2["control"],
                                     accounts={acc["id"]: acc["version"]}))
            co.command(cmd)
            if acc["id"] == stale:
                stale_cmd = cmd
            view2 = co.read("overview", {})
        # recovery po startup obnovení zanechá session_lost review; resume
        # vyžaduje najprv jeho vyriešenie (recovery.control: žiadne otvorené reviews)
        for alert in list(view2["alerts"]):
            if alert.get("reason") == "backup_required" or "id" not in alert:
                continue
            op_row = co.read("operations", {"id": alert["op"]})["items"][0] if alert.get("op") else None
            exp = dict(control=view2["control"], accounts={a["id"]: a["version"] for a in view2["accounts"]})
            if op_row:
                exp["op"] = op_row["version"]
                tk = next((x for x in op_row["tickets"] if x["id"] == alert.get("ticket")), None)
                if tk:
                    exp["ticket"] = tk["version"]
            cmd = dict(request_id=str(uuid.uuid4()), action="resolve_review",
                       data=dict(review=alert["id"], reason="kontrola po obnove",
                                 evidence=dict(type="account_statement",
                                               reference="restore-check",
                                               at_us=clock.us())),
                       confirmed=True, expected=exp)
            co.command(cmd)
            view2 = co.read("overview", {})
        resume["expected"] = dict(control=view2["control"])
        resume["request_id"] = str(uuid.uuid4())
        _expect(lambda: co.command(resume), "invalid_transition", 409)
        acc = next(a for a in view2["accounts"] if a["id"] == stale)
        co.command(dict(stale_cmd, request_id=str(uuid.uuid4()),
                        data=dict(stale_cmd["data"], observed_us=clock.us()),
                        expected=dict(control=view2["control"], accounts={stale: acc["version"]})))
        resume["request_id"] = str(uuid.uuid4())
        co.command(resume)
        view3 = co.read("overview", {})
        assert view3["restore_pending"] is False, view3
    finally:
        co.close()


def run():
    cases = [
        death_after_intent_commit,
        death_before_intent_commit,
        death_after_reported_click,
        lost_accept_response,
        death_after_accept_commit,
        death_between_decision_and_credit,
        older_restore_blocks_resume,
    ]
    for case in cases:
        with tempfile.TemporaryDirectory() as tmp:
            case(Path(tmp))
        print(f"OK {case.__name__}")
    print("§15.7 crash scenáre prešli")


if __name__ == "__main__":
    run()
