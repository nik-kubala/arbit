"""Testy živého receivera a providera bez siete a bez prehliadača: python -m surebet.tipsport_feed.tests_live

Rozšírenie je simulované dávkami správ v rovnakom formáte, aký posiela background.js; dáta sú
zo zaznamenaných fixtures. Overuje sa transport (stav, kontinuita, bezpečnosť), nie Tipsport.
"""
from __future__ import annotations

import copy
import http.client
import json
import logging
import threading

from ..providers.tipsport_sk_live import BOOKMAKER, parse_snapshot
from .feed import TipsportFeed
from .models import FeedMessage
from .receiver import LiveReceiver, make_server
from .source import RECORDED_DIR, RecordedTipsportSource, replay

ORIGIN = "chrome-extension://abcdefghijklmnopabcdefghijklmnop"


class _Clock:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


class _Ext:
    """Simulované rozšírenie: číslovanie seq rovnako ako background.js."""

    def __init__(self, instance: str = "ext-1"):
        self.instance, self.seq = instance, 0

    def msg(self, kind: str, at: float, **fields) -> dict:
        self.seq += 1
        return {"seq": self.seq, "type": kind, "at": at, **fields}

    def batch(self, messages: list[dict]) -> dict:
        return {"protocol": 1, "client": {"instance": self.instance, "version": "test"}, "messages": messages}


def _frame(m: FeedMessage) -> str:
    return f"42/{m.namespace}," + json.dumps([m.event, m.payload], ensure_ascii=False)


def _rest(ext: _Ext, bundle, kinds=("entities", "odds", "catalog")) -> list[dict]:
    bodies = {"entities": (bundle.entities, bundle.entities_received_at),
              "odds": (bundle.odds, bundle.odds_received_at), "catalog": (bundle.catalog, bundle.odds_received_at)}
    return [ext.msg("rest", bodies[k][1], endpoint=k, status=200, body=bodies[k][0]) for k in kinds]


def _open_socket(ext: _Ext, at: float, socket: str = "s1") -> list[dict]:
    return [ext.msg("attached", at, tab_id=7, path="/live"), ext.msg("ws_open", at, socket=socket),
            ext.msg("ws_handshake", at, socket=socket, ping_interval=25000, ping_timeout=20000),
            ext.msg("ws_ns", at, socket=socket, namespace="LEIsk"), ext.msg("ws_ns", at, socket=socket, namespace="LMEGIsk")]


def _fixture():
    src = RecordedTipsportSource(RECORDED_DIR)
    return src.snapshots(), list(src.messages())


def _connected(clock: _Clock, ext: _Ext, skip=lambda m: False) -> LiveReceiver:
    """Receiver po snapshote a všetkých zaznamenaných udalostiach (3 z nich prídu pred snapshotom)."""
    bundle, msgs = _fixture()
    rx = LiveReceiver(clock=clock)
    rx.start()
    clock.t = msgs[2].received_at
    opened = _open_socket(ext, bundle.entities_received_at)
    early = [ext.msg("ws_event", m.received_at, socket="s1", frame=_frame(m)) for m in msgs[:3]]
    rx.accept(ext.batch(opened + early))
    rx.wait_idle()
    rest = _rest(ext, bundle)
    late = [ext.msg("ws_event", m.received_at, socket="s1", frame=_frame(m)) for m in msgs[3:] if not skip(m)]
    clock.t = msgs[-1].received_at + 1
    rx.accept(ext.batch(rest + late))
    rx.wait_idle()
    return rx


def _odds(data: dict) -> dict[int, tuple]:
    return {s["opp_id"]: (s["odd"], s["betting_enabled"]) for m in data["matches"]
            for mk in m["markets"] for s in mk["selections"]}


def _test_lifecycle() -> None:
    bundle, msgs = _fixture()
    clock, ext = _Clock(msgs[0].received_at - 5), _Ext()
    rx = LiveReceiver(clock=clock)
    rx.start()
    assert rx.status()["status"] == "DISCONNECTED"
    # Udalosti pred snapshotom: stav nie je potvrdený, scanner nič nedostane.
    clock.t = msgs[2].received_at
    opened = _open_socket(ext, msgs[0].received_at - 1)
    early = [ext.msg("ws_event", m.received_at, socket="s1", frame=_frame(m)) for m in msgs[:3]]
    resp = rx.accept(ext.batch(opened + early))
    rx.wait_idle()
    st = rx.status()
    assert resp["ok"] and resp["ack"] == ext.seq and st["status"] == "STALE" and rx.need_snapshot(), st
    assert not rx.snapshot_json()["usable"] and st["updates_received"] == 3
    rx.stop()
    # Celý záznam: snapshot + 65 udalostí -> CONNECTED a rovnaký stav ako offline prehratie.
    clock, ext = _Clock(0), _Ext()
    rx = _connected(clock, ext)
    st = rx.status()
    assert st["status"] == "CONNECTED" and st["usable"] and not st["reasons"], st
    assert (st["streams"]["LE"]["version"], st["streams"]["LMEG"]["version"]) == (10398, 10687)
    assert (st["matches"], st["selections"], st["available_selections"]) == (111, 622, 579), st
    assert st["updates_received"] == 65 and st["streams"]["LMEG"]["last_snapshot_at"] == bundle.odds_received_at
    assert st["last_odds_change_at"] == msgs[-1].received_at and st["last_update_at"] == msgs[-1].received_at
    data = rx.snapshot_json()
    offline = {s.opp_id: (s.odd, s.betting_enabled) for s in replay(RecordedTipsportSource(RECORDED_DIR)).snapshot.selections()}
    assert data["usable"] and data["confirmed_at"] == msgs[-1].received_at and _odds(data) == offline
    # Bez rámcov dlhšie ako pingInterval + pingTimeout (45 s) aktuálnosť nie je potvrdená.
    clock.t = msgs[-1].received_at + 46
    rx.accept(ext.batch([ext.msg("navigated", clock.t, path="/live/zapas/x/1"),
                         ext.msg("heartbeat", clock.t, attached=True, socket_open=True, path=None)]))
    rx.wait_idle()
    st, data = rx.status(), rx.snapshot_json()
    assert st["tab"]["path"] == "/live/zapas/x/1", st["tab"]       # SPA navigácia bez načítania dokumentu
    assert st["status"] == "STALE" and any("dáta" in r for r in st["reasons"]), st
    assert not data["usable"] and data["confirmed_at"] is None
    assert not any(s["available"] for m in data["matches"] for mk in m["markets"] for s in mk["selections"])
    # Ping servera potvrdí živé spojenie; mlčiace rozšírenie -> DISCONNECTED.
    rx.accept(ext.batch([ext.msg("ws_ping", clock.t, socket="s1")]))
    rx.wait_idle()
    assert rx.status()["status"] == "CONNECTED"
    clock.t += 16
    assert rx.status()["status"] == "DISCONNECTED"
    rx.stop()


def _test_gap_and_resync() -> None:
    bundle, msgs = _fixture()
    clock, ext = _Clock(0), _Ext()
    rx = _connected(clock, ext, skip=lambda m: m.event == "LMEG" and m.payload["version"] == 10670)
    st = rx.status()
    assert st["status"] == "STALE" and rx.need_snapshot() and st["streams"]["LMEG"]["gaps"] == [[10670, 10671]], st
    assert any("10670" in e["message"] for e in st["errors"]) and st["available_selections"] == 0
    # Stránka stiahne nový snapshot (tu v10670 z úplného prehratia) -> odložené v10671+ sa doplnia.
    full = TipsportFeed()
    full.load(bundle)
    for m in msgs:
        full.handle(m)
        if m.event == "LMEG" and m.payload["version"] == 10670:
            fresh = {"patches": [{"version": 10670, "value": copy.deepcopy(full.odds.doc)}]}
    rx.accept(ext.batch([ext.msg("rest", clock.t, endpoint="odds", status=200, body=fresh)]))
    rx.wait_idle()
    st = rx.status()
    assert st["status"] == "CONNECTED" and st["streams"]["LMEG"]["version"] == 10687, st
    assert _odds(rx.snapshot_json()) == {s.opp_id: (s.odd, s.betting_enabled) for s in full.snapshot().selections()}
    rx.stop()


def _test_reconnect_and_transport() -> None:
    _, msgs = _fixture()
    clock, ext = _Clock(0), _Ext()
    rx = _connected(clock, ext)
    t = clock.t

    def send(*messages):
        resp = rx.accept(ext.batch(list(messages)))
        rx.wait_idle()
        return resp

    send(ext.msg("ws_closed", t, socket="s1"))
    assert rx.status()["status"] == "DISCONNECTED"
    # Nové spojenie: kým každý stream nedostane nadväzujúcu verziu, výpadok mohol niečo skryť.
    send(ext.msg("ws_open", t, socket="s2"))
    st = rx.status()
    assert st["status"] == "STALE" and st["unconfirmed"] == ["LE", "LMEG"], st
    send(ext.msg("ws_event", t, socket="s2", frame='42/LEIsk,["LE",{"version":10399,"patch":[]}]'))
    assert rx.status()["unconfirmed"] == ["LMEG"] and rx.status()["status"] == "STALE"
    batch = ext.batch([ext.msg("ws_event", t, socket="s2", frame='42/LMEGIsk,["LMEG",{"version":10688,"patch":[]}]')])
    rx.accept(batch)
    rx.wait_idle()
    assert rx.status()["status"] == "CONNECTED"
    # Opakovane poslaná dávka (rozšírenie nedostalo potvrdenie) sa nespracuje druhýkrát.
    received = rx.status()["updates_received"]
    rx.accept(batch)
    rx.wait_idle()
    assert rx.status()["updates_received"] == received and rx.status()["status"] == "CONNECTED"
    # Stratená dávka (preskočené seq) = neznáme straty -> celý stav stale, treba snapshot.
    ext.seq += 1
    send(ext.msg("ws_ping", t, socket="s2"))
    st = rx.status()
    assert st["status"] == "STALE" and rx.need_snapshot() and any("stratené" in e["message"] for e in st["errors"]), st
    rx.stop()
    # Reštart rozšírenia (nová inštancia) počas zdravého stavu tiež zneplatní stav.
    clock, ext = _Clock(0), _Ext()
    rx = _connected(clock, ext)
    restarted = _Ext("ext-2")
    rx.accept(restarted.batch([restarted.msg("heartbeat", clock.t, attached=True, socket_open=True, path="/live")]))
    rx.wait_idle()
    assert rx.status()["status"] == "STALE" and rx.need_snapshot()
    rx.stop()
    # Neplatné dávky receiver odmietne bez zmeny stavu.
    rx = LiveReceiver(clock=_Clock(0))
    for bad in ({"protocol": 2, "messages": []}, {"protocol": 1, "messages": [{"type": "ws_ping"}]}, []):
        try:
            rx.accept(bad)
        except ValueError:
            continue
        raise AssertionError(bad)


def _test_malformed_frame_requires_snapshot() -> None:
    """Nečitateľný LE/LMEG môže skrývať zmenu; ping nesmie potvrdiť staré kurzy."""
    clock, ext = _Clock(0), _Ext()
    rx = _connected(clock, ext)
    try:
        rx.accept(ext.batch([
            ext.msg("ws_event", clock.t, socket="s1", frame='42/LMEGIsk,["LMEG",{invalid'),
            ext.msg("ws_ping", clock.t, socket="s1"),
        ]))
        rx.wait_idle()
        st, data = rx.status(), rx.snapshot_json()
        assert st["status"] == "STALE" and rx.need_snapshot(), st
        assert not data["usable"] and st["available_selections"] == 0
        assert not any(s["available"] for m in data["matches"] for mk in m["markets"] for s in mk["selections"])
        # Obe nové snímky obnovia potvrdený stav; iba jedna nestačí.
        for stream, endpoint, version in ((rx.feed.entities, "entities", 10399), (rx.feed.odds, "odds", 10688)):
            body = {"patches": [{"version": version, "value": copy.deepcopy(stream.doc)}]}
            rx.accept(ext.batch([ext.msg("rest", clock.t, endpoint=endpoint, status=200, body=body)]))
            rx.wait_idle()
            assert rx.snapshot_json()["usable"] is (endpoint == "odds")
        assert rx.status()["status"] == "CONNECTED"
    finally:
        rx.stop()


def _test_socket_and_snapshot_generations() -> None:
    clock, ext = _Clock(0), _Ext()
    rx = _connected(clock, ext)
    try:
        clock.t += 1
        # Starý socket nesmie potvrdiť nový ani omladiť jeho dáta.
        rx.accept(ext.batch([
            ext.msg("ws_open", clock.t, socket="s2"),
            ext.msg("ws_event", clock.t, socket="s1", frame='42/LEIsk,["LE",{"version":10399,"patch":[]}]'),
            ext.msg("ws_event", clock.t, socket="s1", frame='42/LMEGIsk,["LMEG",{"version":10688,"patch":[]}]'),
            ext.msg("ws_closed", clock.t, socket="s1"),
            ext.msg("ws_ping", clock.t + 100, socket="s1"),
            ext.msg("ws_ping", clock.t, socket="s2"),
        ]))
        rx.wait_idle()
        st = rx.status()
        assert st["status"] == "STALE" and st["unconfirmed"] == ["LE", "LMEG"], st
        assert st["streams"]["LE"]["version"] == 10398 and st["streams"]["LMEG"]["version"] == 10687
        assert st["socket"]["last_frame_at"] == clock.t
        rx.accept(ext.batch([
            ext.msg("ws_event", clock.t, socket="s2", frame='42/LEIsk,["LE",{"version":10399,"patch":[]}]'),
            ext.msg("ws_event", clock.t, socket="s2", frame='42/LMEGIsk,["LMEG",{"version":10688,"patch":[]}]'),
        ]))
        rx.wait_idle()
        assert rx.snapshot_json()["usable"]
        # Stratená správa: oneskorené snímky spred straty nesmú obnoviť ani rovnakú verziu.
        old_at = clock.t
        bodies = {kind: {"patches": [{"version": stream.version, "value": copy.deepcopy(stream.doc)}]}
                  for kind, stream in (("entities", rx.feed.entities), ("odds", rx.feed.odds))}
        clock.t += 1
        ext.seq += 1
        rx.accept(ext.batch([ext.msg("ws_ping", clock.t, socket="s2")] +
                           [ext.msg("rest", old_at, endpoint=kind, status=200, body=body) for kind, body in bodies.items()]))
        rx.wait_idle()
        assert rx.status()["status"] == "STALE" and rx.need_snapshot()
        rx.accept(ext.batch([ext.msg("rest", clock.t, endpoint=kind, status=200, body=body) for kind, body in bodies.items()]))
        rx.wait_idle()
        assert rx.snapshot_json()["usable"]
    finally:
        rx.stop()


def _test_provider_identity() -> None:
    clock, ext = _Clock(0), _Ext()
    rx = _connected(clock, ext)
    try:
        data = rx.snapshot_json()
        events = {e.id: e for e in parse_snapshot(data, {"tabletennis"})}
        event = events["tipsk:8733746"]
        assert (event.home, event.away) == ("Hořejší Miroslav", "Koldas Tomáš")
        aliases = {e.id for e in parse_snapshot(data, {"table-tennis"})}
        assert aliases == set(events) and "tipsk:8733746" in aliases
    finally:
        rx.stop()


def _test_http_security() -> None:
    from .hub import FeedReceiver

    clock = _Clock(100.0)
    rx = FeedReceiver(clock=clock)
    rx.start()
    server = make_server(rx, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    body = json.dumps({"protocol": 2, "client": {"instance": "http-test", "version": "0.2.0"},
                       "source": {"tab_id": 1, "generation": 1, "path": "/live", "mode": "live"},
                       "messages": [{"seq": 1, "type": "attached", "at": 100.0, "path": "/live"}]})

    def call(method, path, headers, data=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        out = resp.status, resp.read()
        conn.close()
        return out

    host = {"Host": f"127.0.0.1:{port}"}
    ok = dict(host, Origin=ORIGIN, **{"Content-Type": "application/json"})
    assert call("POST", "/ingest", ok, body)[0] == 200
    # Webová stránka (iný Origin), chýbajúci Origin, zlý Content-Type a cudzí Host (DNS rebinding) neprejdú.
    assert call("POST", "/ingest", dict(ok, Origin="https://evil.example"), body)[0] == 403
    assert call("POST", "/ingest", {k: v for k, v in ok.items() if k != "Origin"}, body)[0] == 403
    assert call("POST", "/ingest", dict(ok, **{"Content-Type": "text/plain"}), body)[0] == 415
    assert call("GET", "/status", {"Host": f"evil.example:{port}"})[0] == 403
    status, raw = call("GET", "/status", host)
    assert status == 200 and json.loads(raw)["status"] in ("DISCONNECTED", "STALE")
    assert call("GET", "/snapshot", host)[0] == 200 and call("GET", "/", host)[0] == 200
    assert call("GET", "/odds", host)[0] == 200
    server.shutdown()
    server.server_close()
    # S povoleným ID rozšírenia prejde len to rozšírenie.
    server = make_server(rx, "127.0.0.1", 0, extension_ids={"abcdefghijklmnopabcdefghijklmnop"})
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    host = {"Host": f"127.0.0.1:{port}", "Content-Type": "application/json"}
    assert call("POST", "/ingest", dict(host, Origin=ORIGIN), body)[0] == 200
    assert call("POST", "/ingest", dict(host, Origin="chrome-extension://otherextensionid"), body)[0] == 403
    server.shutdown()
    server.server_close()
    rx.stop()


def _test_http_rejects_ambiguous_tab_selection() -> None:
    from .hub import FeedReceiver

    rx = FeedReceiver()
    rx.start()
    server = make_server(rx, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    try:
        for query in ("tab_id=", "tab_id=abc", "tab_id=-1", "tab_id=1&tab_id=2"):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("GET", "/prematch/snapshot?" + query)
                response = conn.getresponse()
                assert response.status == 400, (query, response.status, response.read())
                response.read()
            finally:
                conn.close()
    finally:
        server.shutdown()
        server.server_close()
        rx.stop()


def _test_provider_mapping() -> None:
    bundle, msgs = _fixture()
    clock, ext = _Clock(bundle.odds_received_at + 1), _Ext()
    rx = LiveReceiver(clock=clock)
    rx.start()
    rx.accept(ext.batch(_open_socket(ext, bundle.odds_received_at) + _rest(ext, bundle)))
    rx.wait_idle()
    data = rx.snapshot_json()
    assert data["usable"], rx.status()
    # LIVE sekcia obsahuje aj zápasy „Za okamih“: do živého scannera patria až po začatí.
    waiting = {e.id for e in parse_snapshot(data, {"soccer", "tennis"})}
    assert "tipsk:8659543" not in waiting and "tipsk:8736531" not in waiting, waiting
    # Potvrdená LE zmena začiatku ich sprístupní bez zmeny zachytených kurzov.
    patch = [{"op": "replace", "path": f"/matches/{i}/notStarted", "value": False}
             for i, m in enumerate(rx.feed.entities.doc["matches"]) if m["id"] in (8659543, 8736531)]
    clock.t += 1
    rx.accept(ext.batch([ext.msg("ws_event", clock.t, socket="s1",
                                frame='42/LEIsk,' + json.dumps(["LE", {"version": 10366, "patch": patch}]))]))
    rx.wait_idle()
    data = rx.snapshot_json()
    events = {e.id: e for e in parse_snapshot(data, {"soccer", "tennis", "basketball"})}
    sydney = events["tipsk:8659543"]
    assert (sydney.sport, sydney.home, sydney.away, sydney.live, sydney.score) == (
        "soccer", "Sydney Olympic FC", "Oakleigh Cannons", True, None), sydney
    prices = {(k, o): q[0].price for k, outs in sydney.markets.items() for o, q in outs.items()}
    # Neoverený čas vyhodnotenia totals sa nesmie tváriť ako zameniteľný trh scannera.
    assert prices == {("h2h", "home"): 3.0, ("h2h", "draw"): 3.8, ("h2h", "away"): 2.05}, prices
    q = sydney.markets["h2h"]["home"][0]
    assert (q.bookmaker, q.updated) == (BOOKMAKER, data["confirmed_at"])
    assert q.link == "https://www.tipsport.sk/live/zapas/futbal-sydney-olympic-fc-oakleigh-cannons/8659543"
    assert events["tipsk:8732495"].score == "0-0"            # skóre "0:0" v tvare, ktorý porovnáva matcher
    tennis = events["tipsk:8733213"]
    assert {o: q[0].price for o, q in tennis.markets["h2h"].items()} == {"home": 3.45, "away": 1.25}
    # Uzavretá príležitosť (bettingEnabled false) sa do scannera nedostane.
    assert set(events["tipsk:8736531"].markets["h2h"]) == {"away"}
    # Basketbal 1X2 s remízou je riadny čas, nie víťaz zápasu s predĺžením.
    assert "h2h_regtime" in events["tipsk:8488839"].markets and "h2h" not in events["tipsk:8488839"].markets
    assert not any(e.sport == "esports" for e in events.values())
    # Nepotvrdený stav = scanner nedostane nič.
    assert parse_snapshot(dict(data, usable=False), {"soccer"}) == []
    clock.t += 60
    assert parse_snapshot(rx.snapshot_json(), {"soccer"}) == []
    rx.stop()


def _test_real_capture() -> None:
    """Skutočný Tipsport (5. 11. 2026, Chrome 156, rozšírenie 0.1.0): prúd aj s operáciami copy
    (LMEG v16585, LE v16235 – v HAR fixtures neboli) sa aplikuje bez medzier a stav je CONNECTED."""
    path = RECORDED_DIR / "live_capture_2026-11-05.jsonl"
    messages = [json.loads(line) for line in path.open(encoding="utf-8")]
    clock = _Clock(messages[0]["at"])
    rx = LiveReceiver(clock=clock)
    rx.start()
    for m in messages:
        clock.t = m["at"]
        rx.accept({"protocol": 1, "client": {"instance": "real", "version": "0.1.0"}, "messages": [m]})
    rx.wait_idle()
    st = rx.status()
    assert st["status"] == "CONNECTED" and not st["errors"] and not st["lost_versions"], st
    # LE 16148–16236 a LMEG 16501–16589 = 2 × 89 súvislých verzií po snapshotoch 16147 / 16500
    assert set(st["update_statuses"]) == {"applied"} and st["updates_received"] == 178, st["update_statuses"]
    assert (st["streams"]["LE"]["version"], st["streams"]["LMEG"]["version"]) == (16236, 16589)
    rx.stop()


def run() -> None:
    logging.getLogger("surebet.tipsport_feed.receiver").setLevel(logging.ERROR)   # očakávané varovania testov
    _test_lifecycle()
    _test_gap_and_resync()
    _test_reconnect_and_transport()
    _test_malformed_frame_requires_snapshot()
    _test_socket_and_snapshot_generations()
    _test_http_security()
    _test_http_rejects_ambiguous_tab_selection()
    _test_provider_mapping()
    _test_provider_identity()
    _test_real_capture()
    print("Tipsport live receiver: testy prešli ✅")


if __name__ == "__main__":
    run()
