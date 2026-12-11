"""Offline kontrola mutácií a ochranných predpokladov PREMATCH."""
from __future__ import annotations

import socket
from tempfile import TemporaryDirectory
import json
from pathlib import Path
from unittest.mock import patch

from . import collection_ops as ops


class Host:
    def __init__(self):
        self.calls = []
        self.guard = {"state": "active", "approved": True}
        self.rows = {name: {"enabled": True, "running": False, "restriction": None}
                     for name in ops.BOOKS}

    def status(self):
        return {"guard": self.guard, "sources": self.rows}

    def last_stop(self):
        return {"last_stop_at": 100, "last_stop_reason": "MemAvailable 7.98 GiB < 8 GiB"}

    def start(self, names):
        self.calls.append(("start", tuple(names)))

    def stop(self, name):
        self.calls.append(("stop", name))

    def resume(self, name):
        self.calls.append(("resume", name))
        row = self.rows[name]
        row.update(restriction=None, generation=(row.get("generation") or 0) + 1)
        if name in ops.STRICT:
            row["grant"] = True


def test_recover():
    with TemporaryDirectory() as tmp:
        host, now = Host(), 10_000.
        app = ops.Actions(host, Path(tmp) / "audit.sqlite3")
        denial = {"state": "denied", "kind": "upstream", "reason": "zberač hlási denied", "since": now - 100,
                  "incident": "i1", "recovery": "review"}
        host.rows["synottip"].update(restriction=dict(denial), generation=4)
        host.rows["stake"].update(restriction={**denial, "incident": "s1"}, generation=3, grant=False)

        def act(action, **fields):
            with patch.object(ops.time, "time", return_value=now):
                return app.handle("maria", {"action": action, "confirm": True, **fields})

        def rec(name):
            with patch.object(ops.time, "time", return_value=now):
                return app.handle("maria", {})[1]["sources"][name]["recovery"]

        # bez review žiadna obnova; zlý incident 409; nič sa nespustí
        assert not rec("synottip")["allowed"] and act("recover", source="synottip", incident="i1")[0] == 409
        assert act("review", source="synottip", incident="i1", evidence="Opravená klasifikácia Result 0/3")[0] == 200
        assert act("recover", source="synottip", incident="x")[0] == 409
        assert act("recover", source="synottip", incident="i1", evidence="x")[0] == 400 and not host.calls
        # zberač drží vlastný zákaz -> blokované
        host.rows["synottip"]["local_until"] = now + 60
        assert act("recover", source="synottip", incident="i1")[0] == 409 and not host.calls
        host.rows["synottip"]["local_until"] = now - 1
        # guard STOP sa neobchádza
        host.guard["approved"] = False
        assert act("recover", source="synottip", incident="i1")[0] == 409 and not host.calls
        host.guard["approved"] = True
        # incident sa zmení medzi kontrolou a resume -> 409, nič sa nevykoná
        real = host.status
        snaps = iter([real(), {**real(), "sources": {**real()["sources"], "synottip": {
            **host.rows["synottip"], "restriction": {**denial, "incident": "i9"}}}}])
        with patch.object(host, "status", side_effect=lambda: next(snaps)):
            assert act("recover", source="synottip", incident="i1")[0] == 409 and not host.calls
        assert act("recover", source="synottip", incident="i1")[0] == 200
        assert host.calls == [("resume", "synottip"), ("start", ("synottip",))], host.calls   # ostatné zdroje nedotknuté
        done = app.handle("maria", {})[1]["audit"][0]
        assert (done["result"], done["incident"], done["generation_before"], done["generation_after"]) == (
            "command_completed", "i1", 4, 5), done
        assert rec("synottip")["last"]["started"] == now
        # odmietnutie už počas príkazov obnovy (since == začiatok) sa počíta ako opakované
        host.rows["synottip"]["restriction"] = {**denial, "incident": "i2", "since": now}
        assert rec("synottip")["repeated"]
        # upstream znova odmietne krátko po obnove -> opakované, ďalší pokus blokovaný aj s novým review
        host.rows["synottip"]["restriction"] = {**denial, "incident": "i2", "since": now + 30}
        now += 40
        assert act("review", source="synottip", incident="i2", evidence="Druhý pokus, stále odmieta")[0] == 200
        r = rec("synottip")
        assert r["repeated"] and not r["allowed"] and any("upstream stále odmieta" in b for b in r["blockers"]), r
        assert act("recover", source="synottip", incident="i2")[0] == 409 and len(host.calls) == 2
        # po hodine a s review je pokus znova možný
        now += ops.REPEAT_HOLD
        assert rec("synottip")["allowed"]
        # striktný zdroj: obnova vráti novú generáciu aj grant
        assert act("review", source="stake", incident="s1", evidence="Prístup overený, nový claim")[0] == 200
        assert act("recover", source="stake", incident="s1")[0] == 200
        done = app.handle("maria", {})[1]["audit"][0]
        assert (done["generation_after"], done["grant"]) == (4, True), done
        # štart po resume zlyhá: zrušenie odmietnutia ostane zapísané ako command_completed
        host.rows["tipsport"].update(restriction={**denial, "incident": "t1"}, generation=7)
        act("review", source="tipsport", incident="t1", evidence="Prístup overený ručne")
        with patch.object(host, "start", side_effect=OSError):
            assert act("recover", source="tipsport", incident="t1")[0] == 503
        assert rec("tipsport")["last"]["generation_after"] == 8
        assert app.handle("maria", {})[1]["audit"][0]["result"] == "unconfirmed"
        # neobnoviteľné stavy (prah 401, centrálny zákaz) panel neobnoví
        host.rows["nike"]["restriction"] = {**denial, "state": "scoped_access_stop", "incident": "n1"}
        act("review", source="nike", incident="n1", evidence="Prah HTTP 401 dosiahnutý")
        r = rec("nike")
        assert not r["allowed"] and any("SSH" in b for b in r["blockers"]), r
        assert act("recover", source="nike", incident="n1")[0] == 409


def test_scoped_restrictions():
    with TemporaryDirectory() as tmp:
        data = Path(tmp)
        path = data / "synottip-auth401.json"
        path.write_text(json.dumps({"version": 1, "events": [], "stopped": True,
                                    "pauseUntil": 0, "last": {"at": 123, "operation": "GetWebStandardCategories"}}))
        stop = ops._synottip_stop(data, 4)
        assert stop["state"] == "scoped_access_stop" and stop["since"] == 123, stop
        assert "401" in stop["reason"] and "GetWebStandardCategories" in stop["reason"], stop
        path.write_text(json.dumps({"version": 1, "events": [], "stopped": False,
                                    "pauseUntil": 300, "last": {"at": 123, "operation": "GetWebStandardCategories"}}))
        with patch.object(ops.time, "time", return_value=200):
            stop = ops._synottip_stop(data, 4)
        assert stop["state"] == "retry_pause" and stop["until"] == 300, stop
        path.unlink()
        assert ops._synottip_stop(data, 4)["state"] == "unknown"


def run():
    test_scoped_restrictions()
    test_recover()
    test_cold_automat_with_other_sites()
    test_peer_cred()
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "audit.sqlite3"
        host = Host()
        app = ops.Actions(host, path)
        stop = {"state": "auth_required", "reason": "HTTP 401", "since": 10., "incident": "a"}
        host.rows["tipsport"]["restriction"] = stop
        host.rows["tipos"]["enabled"] = False

        def act(action, **fields):
            return app.handle("maria", {"action": action, "confirm": True, **fields})

        assert act("start", source="tipsport")[0] == 409 and not host.calls
        assert act("start", source="/usr/bin/systemctl")[0] == 400 and not host.calls
        assert act("start_all")[0] == 200
        assert set(host.calls[-1][1]) == {"fortuna", "nike", "stake", "synottip"}
        host.guard["approved"] = False
        assert act("start_all")[0] == 409 and len(host.calls) == 1
        assert act("approve_guard")[0] == 400 and len(host.calls) == 1
        assert act("stop_all")[0] == 200 and host.calls[-1] == ("stop", None)
        assert act("review", source="tipsport", incident="stale", evidence="Overené u prevádzkovateľa")[0] == 409
        assert act("review", source="tipsport", incident="a", evidence="Overené u prevádzkovateľa")[0] == 200
        assert host.rows["tipsport"]["restriction"] == stop and len(host.calls) == 2
        audit = app.handle("maria", {})[1]["audit"]
        assert audit[0]["actor"] == "maria" and audit[0]["action"] == "review"
        assert audit[0]["incident"] == "a" and audit[0]["reason"] == "HTTP 401"
        with patch.object(app, "_audit", side_effect=OSError):
            assert act("stop", source="fortuna")[0] == 503 and len(host.calls) == 2
    print("collection_ops: OK")


def test_cold_automat_with_other_sites():
    with TemporaryDirectory() as tmp:
        host = Host()
        host.rows["nike"]["unit_state"] = "inactive"
        snapshot = {**host.status(), "other_browser_sites": ["chance"]}
        app = ops.Actions(host, Path(tmp) / "audit.sqlite3")
        with patch.object(host, "status", return_value=snapshot):
            assert app.handle("maria", {"action": "start", "confirm": True, "source": "nike"})[0] == 409
            code, result = app.handle("maria", {"action": "start_all", "confirm": True})
        assert code == 200 and "chance" in result["message"], result
        assert host.calls == [("start", ("fortuna", "tipos"))], host.calls


def test_peer_cred():
    import os
    with TemporaryDirectory() as tmp:
        host = Host()
        app = ops.Actions(host, Path(tmp) / "audit.sqlite3")
        uid = os.getuid()

        def send(expected_uid):
            a, b = socket.socketpair()
            with a, b:
                a.sendall(b'{"data": {"action": "stop_all", "confirm": true}}\n')
                ops._handle_conn(b, app, expected_uid=expected_uid)
                return json.loads(a.recv(65536))

        # cudzí uid → 403, žiadny host call
        assert send(uid + 99999)[0] == 403 and not host.calls, host.calls
        if not hasattr(socket, "SO_PEERCRED"):  # macOS: SO_PEERCRED neexistuje, broker beží len na Linuxe
            assert send(uid)[0] == 403 and not host.calls
            return
        assert send(uid)[0] == 200 and host.calls == [("stop", None)], host.calls
        actor = app.handle("x", {})[1]["audit"][0]["actor"]
        assert actor == f"inspector-panel pid={os.getpid()} uid={uid}", actor


if __name__ == "__main__":
    run()
