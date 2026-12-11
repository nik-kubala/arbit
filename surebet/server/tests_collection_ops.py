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
