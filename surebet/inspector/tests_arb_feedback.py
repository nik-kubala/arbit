"""Offline regresné testy owner feedbacku arbitráží: append store, dve dimenzie
(rules/match), striktný lokálny POST, autoritatívny server snapshot, batch GET."""
from __future__ import annotations

import copy
import json
import os
import sqlite3
import tempfile
import threading
import urllib.error
import urllib.request
from unittest.mock import patch

from .arb_feedback import ArbFeedback, FeedbackError, FeedbackValidationError, resolve_snapshot
from .arb_history import ArbHistory
from .tests_arb_history import META, _Clock, _db, _rec


def _leg(**kw):
    leg = {"bookmaker": "FortunaSK", "source": "prematch", "outcome": "home",
           "fixture": "f1", "market_id": "m1", "selection_id": "s1",
           "price": 2.0, "stake": 50.0, "market_name": "1X2", "selection_name": "1"}
    leg.update(kw)
    return leg


def _active_rec(key="ver:k1", since=100.0, last=100.0, **kw):
    return _rec(key=key, since=since, last=last, legs=[
        _leg(),
        _leg(bookmaker="Tipos", fixture="f2", market_id="m2", selection_id="s2",
             outcome="away", price=2.1, market_name="1X2", selection_name="2")], **kw)


class _FakeLane:
    def __init__(self, opps):
        self.opps = opps


class _FakeArb:
    """Lane A only: opportunity_snapshot číta výlučne dráhu A (kontrakt pre Main)."""

    def __init__(self, history=None, opps=None):
        self.history = history
        self.lanes = {"A": _FakeLane(dict(opps or {})), "B": _FakeLane({})}

    def opportunity_snapshot(self, key):
        rec = self.lanes["A"].opps.get(key)
        return copy.deepcopy(rec) if rec is not None else None


class _FakeHub:
    pass


def _server(tmp, opps=None):
    from .server import make_server
    clock = _Clock()
    hist = ArbHistory(_db(tmp), clock=clock)
    hist.write([("A", "run1", _active_rec(), META)])
    ep = hist.episodes(lane="A")["rows"][0]["episodes"][0]
    arb = _FakeArb(history=hist, opps=opps)
    srv = make_server(_FakeHub(), arb, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    return srv, hist, ep, base


def _req(base, method, path, body=None, origin=True, raw=None):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(base + path, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if origin:
        req.add_header("Origin", base)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        with e:
            payload = e.read()
        return e.code, json.loads(payload) if payload else {}


def _stop(srv, hist):
    srv.shutdown()
    srv.server_close()
    hist.close()


def test_store_append_latest_per_dimension() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "arb_feedback.sqlite3")
        store = ArbFeedback(path, clock=_Clock(1000.0))
        snap = {"key": "ver:k1", "episode_since": 100.0, "episode_id": 7}
        r1 = store.append({**snap, "dimension": "rules", "decision": "compatible", "note": None,
                           "snapshot": {"event": {"home": "Alfa"}}})
        r2 = store.append({**snap, "dimension": "match", "decision": "wrong_match", "note": "iné",
                           "snapshot": {}})
        r3 = store.append({**snap, "episode_id": None, "dimension": "rules",
                           "decision": "incompatible", "note": "neskorší", "snapshot": {}})
        assert (r1["id"], r2["id"], r3["id"]) == (1, 2, 3)
        # riadky idú len hore: pôvodné snapshoty nedotknuté
        assert store.get(1)["decision"] == "compatible"
        got = store.latest([{"key": "ver:k1", "episode_since": 100.0, "episode_id": 7}])
        assert len(got) == 1
        row = got[0]
        assert row["rules"]["decision"] == "incompatible" and row["rules"]["note"] == "neskorší"
        assert row["match"]["decision"] == "wrong_match"
        # GET podľa episode_id vidí aj skorší key+since riadok (episode_id NULL)
        got2 = store.latest([{"key": None, "episode_since": None, "episode_id": 7}])
        assert got2[0]["rules"]["id"] == 3 and got2[0]["match"]["id"] == 2
        assert got2[0]["key"] == "ver:k1" and got2[0]["episode_since"] == 100.0
        assert store.latest([{"key": "ver:iná", "episode_since": 1.0, "episode_id": None}]) == [
            {"key": "ver:iná", "episode_since": 1.0, "episode_id": None, "rules": None, "match": None}]
        store.close()


def test_store_validation_and_schema() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "arb_feedback.sqlite3")
        store = ArbFeedback(path, clock=_Clock())
        base = {"key": "k", "episode_since": 1.0, "dimension": "rules",
                "decision": "compatible", "note": None, "snapshot": {}}
        for bad in ({**base, "decision": "correct_match"}, {**base, "dimension": "match"},
                    {**base, "dimension": "x", "decision": "compatible"},
                    {**base, "decision": "maybe"}, {**base, "note": "x" * 501},
                    {**base, "key": ""}, {**base, "episode_since": float("inf")},
                    {**base, "episode_since": True}):
            try:
                store.append(dict(bad))
                raise AssertionError(f"malo odmietnuť: {bad}")
            except FeedbackValidationError:
                pass
        store.close()
        con = sqlite3.connect(path)
        cols = {r[1] for r in con.execute("PRAGMA table_info(arb_feedback)")}
        assert {"id", "key", "episode_since", "episode_id", "dimension", "decision",
                "note", "created_at", "snapshot_json"} <= cols
        assert con.execute("SELECT COUNT(*) FROM arb_feedback").fetchone()[0] == 0
        assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert con.execute("PRAGMA synchronous").fetchone()[0] == 2
        con.close()


def test_resolve_snapshot_historical() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        hist = ArbHistory(_db(tmp), clock=_Clock())
        hist.write([("A", "run1", _active_rec(), META)])
        ep = hist.episodes(lane="A")["rows"][0]["episodes"][0]
        snap = resolve_snapshot(_FakeArb(history=hist), episode_id=ep["id"])
        assert snap["key"] == "ver:k1" and snap["episode_since"] == 100.0
        assert snap["episode_id"] == ep["id"] and snap["group_key"]
        assert snap["event"]["home"] == "Alfa" and snap["event"]["sport"] == "soccer"
        assert snap["market"] == "1x2" and snap["market_key"] == "1x2"
        assert [l["bookmaker"] for l in snap["legs"]] == ["FortunaSK", "Tipos"]
        assert snap["legs"][0]["market_name"] == "1X2" and snap["legs"][0]["selection_name"] == "1"
        assert snap["legs"][0]["bet_label"] == "1X2 › 1"
        assert snap["books"] == ["FortunaSK", "Tipos"]
        for eid, err in ((999999, "unknown_episode"), (0, "unknown_episode")):
            try:
                resolve_snapshot(_FakeArb(history=hist), episode_id=eid)
                raise AssertionError("malo hodiť")
            except FeedbackError as e:
                assert e.code == err and e.status == 404
        hist.close()


def test_resolve_snapshot_historical_lanes() -> None:
    """Scanner historická epizóda je povolená, lane B (tieň) nikdy."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        clock = _Clock()
        hist = ArbHistory(path, clock=clock)
        hist.write([("A", "run1", _active_rec(), META)])
        hist.write([("B", "run1", _active_rec(key="ver:laneB"), META)])
        sca = ArbHistory(path, clock=clock, producer="scanner")
        sca.record("scanner", "scanner", "scan1", _active_rec(key="scan:k"), META)
        arb = _FakeArb(history=hist)
        ep_b = hist.episodes(lane="B")["rows"][0]["episodes"][0]
        try:
            resolve_snapshot(arb, episode_id=ep_b["id"])
            raise AssertionError("lane B malo byť odmietnuté")
        except FeedbackError as e:
            assert e.code == "lane" and e.status == 400
        ep_s = sca.episodes(producer="scanner")["rows"][0]["episodes"][0]
        snap = resolve_snapshot(arb, episode_id=ep_s["id"])
        assert snap["key"] == "scan:k" and snap["episode_id"] == ep_s["id"]
        sca.close()
        hist.close()


def test_resolve_snapshot_active_lane_a_only() -> None:
    rec = _active_rec()
    arb = _FakeArb(opps={"ver:k1": rec})
    arb.lanes["B"].opps["ver:b"] = _active_rec(key="ver:b")
    snap = resolve_snapshot(arb, key="ver:k1", episode_since=100.0)
    assert snap["episode_id"] is None and snap["episode_since"] == 100.0
    assert snap["legs"][1]["selection_name"] == "2"
    # lane B nikdy: fail closed
    try:
        resolve_snapshot(arb, key="ver:b", episode_since=100.0)
        raise AssertionError("lane B malo byť odmietnuté")
    except FeedbackError as e:
        assert e.code == "unknown_opportunity" and e.status == 404
    # since nesedí → 409
    try:
        resolve_snapshot(arb, key="ver:k1", episode_since=999.0)
        raise AssertionError("mismatch malo hodiť")
    except FeedbackError as e:
        assert e.code == "identity_mismatch" and e.status == 409
    histless = _FakeArb(history=None, opps={"ver:k1": rec})
    try:
        resolve_snapshot(histless, episode_id=1)
        raise AssertionError("bez histórie malo 503")
    except FeedbackError as e:
        assert e.code == "feedback_unavailable" and e.status == 503
    # bez ArbSearch.opportunity_snapshot: fail closed, žiadny private fallback
    class _Bare:
        pass
    try:
        resolve_snapshot(_Bare(), key="ver:k1", episode_since=100.0)
        raise AssertionError("bez metódy malo 503")
    except FeedbackError as e:
        assert e.code == "feedback_unavailable" and e.status == 503


def test_resolve_alias_and_lane_scoped_lookup() -> None:
    """RatingsGate P1 #1+#2: alias since sa prijme (key musí sedieť) a lane B
    nikdy nepresadí lane A epizódu — ani keď zdieľajú (producer,key,since)."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        clock = _Clock()
        hist = ArbHistory(path, clock=clock)
        hist.write([("A", "run1", _active_rec(since=100.0, last=100.0), META)])
        hist.write([("B", "run1", _active_rec(since=100.0, last=100.0), META)])
        ep_a = hist.episodes(lane="A")["rows"][0]["episodes"][0]
        # perzistovaný alias: aktívna karta držala since 999.0
        hist._con.execute(
            "INSERT INTO episode_aliases (producer, lane, run, key, alias_since, episode_id)"
            " VALUES (?,?,?,?,?,?)",
            (hist.producer, "A", ep_a["run"], "ver:k1", 999.0, ep_a["id"]))
        hist._con.commit()
        arb = _FakeArb(history=hist, opps={})
        snap = resolve_snapshot(arb, key="ver:k1", episode_since=999.0)
        assert snap["key"] == "ver:k1" and snap["episode_id"] == ep_a["id"]
        assert snap["episode_since"] == 100.0      # kanonický, nie alias
        # lane B rovnaké (key,since) nesmie presadiť A lookup
        ep_b = hist.episodes(lane="B")["rows"][0]["episodes"][0]
        assert hist.episode_by_key_since("ver:k1", 100.0, lane="A")["id"] == ep_a["id"]
        assert hist.episode_by_key_since("ver:k1", 999.0, lane="A")["id"] == ep_a["id"]
        assert hist.episode_by_key_since("ver:k1", 100.0, lane="B")["id"] == ep_b["id"]
        # metadata-only + alias páry bez BLOB dekódu
        assert hist.episode_meta(ep_a["id"]) == ("ver:k1", 100.0, "A")
        assert ("ver:k1", 999.0) in hist.episode_alias_pairs(ep_a["id"])
        assert ("ver:k1", 100.0) in hist.episode_alias_pairs(ep_a["id"])
        hist.close()


def test_http_post_active_and_history() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        srv, hist, ep, base = _server(tmp, opps={"ver:k1": _active_rec()})
        try:
            code, res = _req(base, "POST", "/api/arb/feedback", {
                "key": "ver:k1", "episode_since": 100.0, "dimension": "rules",
                "decision": "compatible", "note": "ok"})
            assert code == 200 and res["ok"] is True, res
            fb = res["feedback"]
            assert fb["episode_id"] is None and fb["decision"] == "compatible"
            assert fb["snapshot"]["episode_since"] == 100.0
            assert fb["snapshot"]["event"]["away"] == "Beta"
            assert fb["snapshot"]["legs"][0]["bet_label"] == "1X2 › 1"
            # história len cez episode_id, UI key neposiela
            code, res = _req(base, "POST", "/api/arb/feedback", {
                "episode_id": ep["id"], "dimension": "match", "decision": "correct_match"})
            assert code == 200, res
            assert res["feedback"]["episode_id"] == ep["id"]
            assert res["feedback"]["key"] == "ver:k1"
            hist._con.executemany(
                "INSERT INTO episode_aliases (producer,lane,run,key,alias_since,episode_id) VALUES (?,?,?,?,?,?)",
                [(hist.producer, "A", ep["run"], "ver:k1", t, ep["id"]) for t in (801., 802.)])
            hist._con.commit()
            hist.write([("B", "runB", _active_rec(), META)])
            b = hist.episodes(lane="B")["rows"][0]["episodes"][0]["id"]
            code, res = _req(base, "GET", f"/api/arb/feedback?episode_id={ep['id']}&episode_id={b}")
            assert code == 200 and [x["episode_id"] for x in res["feedback"]] == [ep["id"]], res
            # key v ID režime nesmie klamať
            code, res = _req(base, "POST", "/api/arb/feedback", {
                "episode_id": ep["id"], "key": "ver:k1", "episode_since": 555.0,
                "dimension": "match", "decision": "wrong_match"})
            assert code == 409 and res["error"] == "identity_mismatch", res
        finally:
            _stop(srv, hist)


def test_http_strictness() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        srv, hist, ep, base = _server(tmp, opps={"ver:k1": _active_rec()})
        good = {"key": "ver:k1", "episode_since": 100.0, "dimension": "match",
                "decision": "correct_match"}
        try:
            code, res = _req(base, "POST", "/api/arb/feedback", good, origin=False)
            assert code == 403, res
            code, res = _req(base, "POST", "/api/arb/feedback", good, raw=b'{"key": 1, "key": 2}')
            assert code == 400, res
            code, res = _req(base, "POST", "/api/arb/feedback", {**good, "snapshot": {"event": {}}})
            assert code == 400 and res["error"] == "parameters", res
            code, res = _req(base, "POST", "/api/arb/feedback",
                             {**good, "dimension": "rules"})
            assert code == 400, res
            code, res = _req(base, "POST", "/api/arb/feedback", {**good, "lane": "B"})
            assert code == 400, res
            code, res = _req(base, "POST", "/api/arb/feedback",
                             {**good, "episode_since": "100"})
            assert code == 400, res
            code, res = _req(base, "POST", "/api/arb/feedback", good,
                             raw=json.dumps({**good, "note": "x" * 600}).encode())
            assert code == 400, res
            code, res = _req(base, "POST", "/api/arb/feedback", good, raw=b"x" * (16 * 1024 + 1))
            assert code == 413, res
            code, res = _req(base, "POST", "/api/arb/feedback",
                             {"episode_id": 999999, "dimension": "rules", "decision": "compatible"})
            assert code == 404, res
        finally:
            _stop(srv, hist)


def test_http_batch_get_latest_per_dimension() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        srv, hist, ep, base = _server(tmp, opps={"ver:k1": _active_rec()})
        try:
            _req(base, "POST", "/api/arb/feedback", {
                "key": "ver:k1", "episode_since": 100.0, "dimension": "rules", "decision": "compatible"})
            _req(base, "POST", "/api/arb/feedback", {
                "key": "ver:k1", "episode_since": 100.0, "dimension": "rules", "decision": "incompatible"})
            _req(base, "POST", "/api/arb/feedback", {
                "episode_id": ep["id"], "dimension": "match", "decision": "wrong_match"})
            code, res = _req(base, "GET", f"/api/arb/feedback?episode_id={ep['id']}")
            assert code == 200 and res["enabled"] is True, res
            assert len(res["feedback"]) == 1
            row = res["feedback"][0]
            # ID režim vidí aj skorší active feedback (key+since), rules nezávisle od match
            assert row["rules"]["decision"] == "incompatible", row
            assert row["match"]["decision"] == "wrong_match", row
            assert row["key"] == "ver:k1" and row["episode_since"] == 100.0
            code, res = _req(base, "GET", "/api/arb/feedback?key=ver%3Ak1&since=100")
            assert code == 200, res
            row2 = res["feedback"][0]
            assert row2["key"] == "ver:k1" and row2["episode_since"] == 100.0, row2
            assert row2["rules"]["decision"] == "incompatible", row2
            assert row2["match"]["decision"] == "wrong_match", row2
            code, res = _req(base, "GET", "/api/arb/feedback")
            assert code == 400, res
            code, res = _req(base, "GET", "/api/arb/feedback?key=x")
            assert code == 400, res
            code, res = _req(base, "GET", "/api/arb/feedback?episode_id=abc")
            assert code == 400, res
            many = "&".join(f"episode_id={1000 + i}" for i in range(101))
            code, res = _req(base, "GET", f"/api/arb/feedback?{many}")
            assert code == 400, res
        finally:
            _stop(srv, hist)

def test_server_closes_lazy_feedback_store() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = ArbFeedback(":memory:")
        with patch("surebet.inspector.server.ArbFeedback", return_value=store) as create:
            srv, hist, ep, base = _server(tmp)
            try:
                create.assert_not_called()
                code, _ = _req(base, "GET", f"/api/arb/feedback?episode_id={ep['id']}")
                assert code == 200
                create.assert_called_once()
            finally:
                _stop(srv, hist)
        assert store._closed


def test_http_get_meta_only_no_revalidation() -> None:
    """RatingsGate P1 #4: GET episode_id používa metadata len; nevolá episode()
    (žiadny BLOB decode/revalidácia) a vote vracia per dimenzia latest."""
    with tempfile.TemporaryDirectory() as tmp:
        srv, hist, ep, base = _server(tmp, opps={"ver:k1": _active_rec()})
        calls = []
        orig = hist.episode

        def counting(episode_id, **kw):
            calls.append(episode_id)
            return orig(episode_id, **kw)
        hist.episode = counting
        try:
            code, res = _req(base, "POST", "/api/arb/feedback", {
                "key": "ver:k1", "episode_since": 100.0, "dimension": "rules",
                "decision": "compatible"})
            assert code == 200, res
            calls.clear()
            code, res = _req(base, "GET", f"/api/arb/feedback?episode_id={ep['id']}")
            assert code == 200 and res["feedback"], res
            assert res["feedback"][0]["rules"]["decision"] == "compatible", res
            assert calls == [], f"GET nesmie volať episode(): {calls}"
        finally:
            hist.episode = orig
            _stop(srv, hist)


def run():
    test_store_append_latest_per_dimension()
    test_store_validation_and_schema()
    test_resolve_snapshot_historical()
    test_resolve_snapshot_historical_lanes()
    test_resolve_snapshot_active_lane_a_only()
    test_http_post_active_and_history()
    test_http_strictness()
    test_http_batch_get_latest_per_dimension()
    test_resolve_alias_and_lane_scoped_lookup()
    test_http_get_meta_only_no_revalidation()
    test_server_closes_lazy_feedback_store()


if __name__ == "__main__":
    run()
    print("OK arb_feedback")
