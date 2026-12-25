"""Prenos dát: prírastky z kumulatívnych počítadiel, reštarty, medzery, dvojité hlásenia, natívne aj prehliadačové zdroje."""
from __future__ import annotations

import json
import os
import tempfile
from contextlib import closing

from . import bandwidth as bw
from .bandwidth import F_RESET, F_SPREAD, TrafficHistory, counters, native, observe

T0 = 1_800_000_000          # celá hodina (zarovnané minúty, štvrťhodiny)


def _obs(at, rx, epoch="e1", since=T0, src="native:fortuna:prematch", bookmaker="FortunaSK", state="active", **c):
    return {"src": src, "bookmaker": bookmaker, "site": src.split(":")[1], "kind": src.split(":")[0],
            "method": "socket-read", "state": state, "epoch": epoch, "since": since, "at": at,
            "c": {"rx": rx, **c}, "endpoints": {}}


def _minutes(h: TrafficHistory) -> dict:
    import sqlite3
    with closing(sqlite3.connect(h.path)) as db:
        return {(slot - T0, src): (round(rx, 3), flags) for slot, src, rx, flags in
                db.execute("SELECT slot, src, rx, flags FROM traffic_min ORDER BY slot")}


def test_deltas_restarts_gaps() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        h = TrafficHistory(tmp)
        n = "native:fortuna:prematch"
        h.add(T0 + 30, [_obs(T0 + 30, 600, requests=2)])            # čerstvý proces: od štartu
        h.add(T0 + 90, [_obs(T0 + 90, 1200, requests=4)])
        h.add(T0 + 95, [_obs(T0 + 90, 1200, requests=4)])            # to isté hlásenie znovu: nič navyše
        assert _minutes(h) == {(0, n): (900, 0), (60, n): (300, 0)}, _minutes(h)
        h = TrafficHistory(tmp)                                       # reštart Inspectora: posledné počítadlá z DB
        h.add(T0 + 150, [_obs(T0 + 150, 1800, requests=6)])
        assert _minutes(h)[(60, n)] == (600, 0) and _minutes(h)[(120, n)] == (300, 0)
        h.add(T0 + 180, [_obs(T0 + 180, 100, epoch="e2", since=T0 + 170)])   # reštart zberača
        assert _minutes(h)[(120, n)] == (400, F_RESET), "nový proces: od jeho štartu, s príznakom"
        h.add(T0 + 780, [_obs(T0 + 780, 700, epoch="e2", since=T0 + 170)])   # 10 min bez hlásenia
        m = _minutes(h)
        assert all(m[(s, n)] == (60, F_SPREAD) for s in range(180, 780, 60)), m
        h.add(T0 + 790, [_obs(T0 + 790, 650, epoch="e2", since=T0 + 170)])   # menšie počítadlo, tá istá epocha
        assert _minutes(h)[(780, n)] == (650, F_RESET)
        h.add(T0 + 800, [_obs(T0 + 900, 9999, epoch="e2", since=T0 + 170)])  # budúcnosť: ignorovať
        # bežiaci proces videný prvýkrát (štart pred 700 s): len východiskový stav, nie spätné dopočítanie
        b = "browser:nike:prematch"
        h.add(T0 + 800, [_obs(T0 + 800, 5_000_000, src=b, bookmaker="NikeSK", since=T0 + 100)])
        assert not any(src == b for _, src in _minutes(h))
        h.add(T0 + 830, [_obs(T0 + 830, 5_000_300, src=b, bookmaker="NikeSK", since=T0 + 100)])

        view = h.read(T0 + 840, "1h")
        src = {s["id"]: s for s in view["sources"]}
        assert src[n]["totals"]["rx"] == 600 * 4 + 100 + 650 and src[b]["totals"]["rx"] == 300
        assert src[n]["state"] == "active" and src[n]["first"] == T0 and src[b]["first"] == T0 + 800
        assert sum((p["books"].get("FortunaSK") or {}).get("net", 0) for p in view["series"]) == 3150
        assert [bk["bookmaker"] for bk in view["books"]] == ["FortunaSK", "NikeSK"], "zoradené podľa objemu"
        assert view["monitoring_since"] == T0
        flags = [p["books"]["FortunaSK"]["flags"] for p in view["series"] if "FortunaSK" in p["books"]]
        assert F_RESET in flags and F_SPREAD in flags
        before = [p for p in view["series"] if p["t"] < T0]
        assert before and all(not p["books"] for p in before), "pred začiatkom merania nič (nie nuly)"
        assert view["series"][-1]["dur"] < 60, "rozpracovaná minúta má skutočnú dĺžku"
        durs = {p["t"] - T0: p["dur"] for p in h.read(T0 + 900, "1h")["series"] if p["t"] >= T0 + 720}
        assert durs == {720: 60, 780: 10, 840: 0, 900: 0}, "úplné až po hlásení najpomalšieho živého zdroja (T0+790)"
        assert abs(src[n]["rate"] - (4 * 60 + 650) / (4 * 60 + 10)) < 1e-9, src[n]["rate"]
        assert src[b]["rate"] is None, "menej než minúta merania: rýchlosť sa neuvádza"
        week = h.read(T0 + 840, "7d")
        assert {s["id"]: s["totals"]["rx"] for s in week["sources"]} == {n: 3150, b: 300}, "štvrťhodiny = minúty"
        assert len(week["series"]) == 168 and week["step"] == 3600
        six = {p["t"] - T0: p["books"]["FortunaSK"] for p in h.read(T0 + 840, "6h")["series"] if "FortunaSK" in p["books"]}
        assert sum(p["net"] for p in six.values()) == 3150, six
        # 5-min interval = OR príznakov svojich minút (reštart v 120 s / 780 s, rozloženie 180–780 s)
        assert six[0]["flags"] == F_RESET | F_SPREAD and six[300]["flags"] == F_SPREAD and six[600]["flags"] == F_RESET | F_SPREAD, six
        late = h.read(T0 + 840 + 200, "1h")
        assert {s["id"]: s["state"] for s in late["sources"]} == {n: "missing", b: "missing"}
        assert all(s["rate"] is None for s in late["sources"])


def test_sanitize_and_observe() -> None:
    good = {"schema": bw.SCHEMA, "method": "cdp-network", "epoch": "ab", "since": 1, "at": 2,
            "c": {"rx": 5, "evil": "x", "tx": -1, "ws_rx": True},
            "endpoints": {f"api h{i}": {"rx": i} for i in range(40)}}
    c = counters(good)
    assert c["c"] == {"rx": 5} and len(c["endpoints"]) == bw.MAX_ENDPOINTS
    for bad in ({**good, "schema": "x"}, {**good, "method": "guess"}, {**good, "at": 0}, {**good, "epoch": ""}, None):
        assert counters(bad) is None
    t = lambda rx: {**good, "c": {"rx": rx}}
    gateway = {"name": "gateway", "reachable": True, "summary": {
        "schema": "surebet-collector-status/1",
        "sites": {"tipsport": {"bookmaker": "TipsportSK", "state": "silent", "traffic": {"prematch": t(1)}},
                  "nike": {"bookmaker": "NikeSK", "state": "disabled", "traffic": {"prematch": t(2), "x": "bad"}}},
        "aux": {"chance": {"parent": "tipsport", "state": "rate_limited", "traffic": {"prematch": t(3)}}},
        "telemetry": {"bet365_dom": {"state": "enabled", "traffic": {"prematch": t(4)}}}}}
    fortuna = {"name": "fortuna", "reachable": True, "summary": {"traffic": {"bookmaker": "FortunaSK", "lanes": {
        "prematch": {**good, "method": "socket-read", "c": {"rx": 6}, "state": "paused"}}}}}
    got = {o["src"]: (o["bookmaker"], o["state"], o["c"]["rx"]) for o in observe([gateway, fortuna])}
    assert got == {"browser:tipsport:prematch": ("TipsportSK", "paused", 1),
                   "browser:nike:prematch": ("NikeSK", "stopped", 2),
                   "browser:chance:prematch": ("TipsportSK", "stopped", 3),     # odmietnutie brány = zastavený
                   "browser:bet365:prematch": ("Bet365", "active", 4),
                   "native:fortuna:prematch": ("FortunaSK", "paused", 6)}, got
    http = {"schema": bw.SCHEMA, "method": "socket-read", "epoch": "e", "since": 1, "at": 2, "c": {"rx": 9}}
    tipos_like = {"bookmakers": {"tipos": {"adapter": {"http": {"prematch": {"traffic": http, "terminal": "403"},
                                                                 "live": {"traffic": http}}}}}}
    fortuna_like = {"bookmakers": {"fortuna": {"adapter": {"prematch": {"http": {"traffic": http,
                                                                                  "paused_until": 5}}}}}}
    assert {m: v["state"] for m, v in native(tipos_like, "tipos").items()} == {"prematch": "stopped", "live": "active"}
    assert native(fortuna_like, "fortuna")["prematch"]["state"] == "paused"
    assert native({"bookmakers": {}}, "fortuna") == {} and native([], "x") == {}


def test_native_file_to_api() -> None:
    """ingest_status.json (PoliteHTTP.stats) -> ops-file -> história -> /api/bandwidth; súbor bez zmeny = chýba."""
    from ..ingestion.transport.http import PoliteHTTP
    from .hub import Hub
    from .ops import OpsMonitor
    from .server import make_server
    import http.client
    import threading
    clock = [T0 + 10.0]
    with tempfile.TemporaryDirectory() as tmp:
        client = PoliteHTTP("http://127.0.0.1:9", {}, "fortuna", clock=lambda: clock[0])
        path = os.path.join(tmp, "ingest_status.json")

        def write(rx):
            client._traffic.update(rx=rx, requests=1, body_wire=rx // 2, body=rx * 4)
            with open(path, "w") as f:
                json.dump({"updated": clock[0], "bookmakers": {"fortuna": {"adapter": {
                    "prematch": {"http": client.stats()}}}}}, f)

        ops = OpsMonitor([], clock=lambda: clock[0], ops_files=[("fortuna", path)])
        hub = Hub([], {}, clock=lambda: clock[0], history_dir=tmp, min_free_mb=0, ops=ops)
        try:
            for step, rx in enumerate((1000, 2000, 3000)):
                clock[0] = T0 + 10 + 60 * step
                write(rx)
                ops.poll_once()
                hub._sample_ops(clock[0], record=True)
            srv = make_server(hub, None, port=0)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            port = srv.server_address[1]

            def get(q):
                with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as c:
                    c.request("GET", f"/api/bandwidth{q}", headers={"Host": f"127.0.0.1:{port}"})
                    r = c.getresponse()
                    return r.status, json.loads(r.read())
            try:
                code, view = get("?range=1h")
                assert code == 200 and get("?range=2h")[0] == 400
                (s,) = view["sources"]
                c = client.traffic()["c"]
                assert s["id"] == "native:fortuna:prematch" and s["bookmaker"] == "FortunaSK"
                assert s["totals"]["rx"] == c["rx"] == 6000, (s["totals"], c)
                assert s["totals"]["body"] == c["body"] and s["totals"]["requests"] == 3
                assert s["method"] == "socket-read" and s["state"] == "active"
                assert view["cost"]["sources"] == 1 and view["cost"]["ms"] is not None
                clock[0] += 300                                  # producent zastal, súbor ostal
                ops.poll_once()
                hub._sample_ops(clock[0], record=True)
                _, view = get("?range=1h")
                assert view["sources"][0]["state"] == "missing" and view["sources"][0]["totals"]["rx"] == 6000
            finally:
                srv.shutdown()
                srv.server_close()
        finally:
            hub.close()


def run() -> None:
    test_deltas_restarts_gaps()
    test_sanitize_and_observe()
    test_native_file_to_api()
    print("inspector bandwidth: OK")


if __name__ == "__main__":
    run()
