"""Offline regresné testy trvalej histórie arbitráže (`arb_history`): baseline #1 oprava JSON stavu
v `opps` aj `runs` vrátane skorumpovaných riadkov, skupinovanie podľa stabilného kľúča, epizódy s
nemenným prvým snapshotom, významné prechody vrátane revalidácie, dedup, žiadny pruning, producentom
viazaná recovery, import legacy riadkov, stránkovanie/filtre a propagácia chyby zápisu."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import zlib

from .arb_history import ArbHistory, group_key


class _Clock:
    def __init__(self, t: float = 1_700_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def _rec(key="ver:k1", since=100.0, last=100.0, profit=4.0, state="active", *, live=False,
         market="1x2", event=None, legs=None, **kw):
    rec = {"key": key, "market": market, "label": "Zápas", "state": state, "profit": profit,
           "best_profit": profit, "active_since": since, "first_seen": since, "last_seen": last,
           "invalid_at": None if state == "active" else last, "reason": None, "identity_verified": True,
           "identity_provisional": False, "live": live,
           "event": event or {"id": "ev1", "sport": "soccer", "league": "Liga", "home": "Alfa", "away": "Beta",
                              "start": since + 3600, "live": live},
           "legs": legs if legs is not None else [
               {"bookmaker": "FortunaSK", "source": "prematch", "outcome": "home", "fixture": "f1",
                "market_id": "m1", "selection_id": "s1", "price": 2.0, "stake": 50.0},
               {"bookmaker": "Tipos", "source": "prematch", "outcome": "away", "fixture": "f2",
                "market_id": "m2", "selection_id": "s2", "price": 2.1, "stake": 47.6}]}
    rec.update(kw)
    return rec


META = {"profile": {"name": "Produkcia", "version": 1, "digest": "p1"}, "config_revision": 3,
        "input": {"seq": 7, "digest": "in1", "at": 100.0}}


def _db(tmp: str) -> str:
    return os.path.join(tmp, "hist", "arb.sqlite3")


def test_reopen_repairs_json_state_in_opps_and_runs() -> None:
    """baseline #1: starý kód opravil len stĺpce; reopen musí opraviť aj JSON v opps aj runs."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        clock = _Clock()
        h = ArbHistory(path, clock=clock)
        h.write([("A", "run1", _rec(), META)])
        h.save_run({"id": "run1", "started": 90.0, "ended": None, "updated": 100.0})
        h.close()
        con = sqlite3.connect(path)
        blob = con.execute("SELECT data FROM opps WHERE lane = 'A'").fetchone()[0]
        assert json.loads(zlib.decompress(blob))["state"] == "active"   # JSON stále klame
        assert con.execute("SELECT state FROM opps WHERE lane = 'A'").fetchone()[0] == "active"
        assert json.loads(con.execute("SELECT data FROM runs").fetchone()[0])["ended"] is None
        con.close()
        h2 = ArbHistory(path, clock=clock)          # reopen oprava
        page = h2.page("A")
        assert page and page[0]["state"] == "interrupted" and page[0]["invalid_at"] == 100.0
        assert "reštartoval" in page[0]["reason"]
        runs = h2.runs()
        assert runs and runs[0]["ended"] == 100.0
        con = sqlite3.connect(path)
        assert con.execute("SELECT state FROM opps WHERE lane = 'A'").fetchone()[0] == "interrupted"
        assert con.execute("SELECT ended FROM runs").fetchone()[0] == 100.0
        con.close()
        h2.close()


def test_producer_scoped_recovery_and_reopen_idempotent() -> None:
    """Scanner/Inspector si navzájom nezatvárajú aktívne riadky; dvojitý reopen nepridá duplikátny prechod."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        clock = _Clock()
        ins = ArbHistory(path, clock=clock, producer="inspector")
        sca = ArbHistory(path, clock=clock, producer="scanner")
        ins.write([("A", "run1", _rec(), META)])
        sca.record("scanner", "scanner", "scan1", _rec(key="ver:s1"), META)
        sca.close()                                  # scanner aktívne riadky ostanú (vypol sa len klient)
        ins2_path = path
        ins.close()
        con = sqlite3.connect(path)
        assert con.execute("SELECT COUNT(*) FROM transitions WHERE kind = 'interrupted'").fetchone()[0] == 0
        con.close()
        sca2 = ArbHistory(path, clock=clock, producer="scanner")   # len vlastné
        grp = sca2.episodes(producer="scanner")
        assert grp["total"] == 1 and grp["rows"][0]["state"] == "interrupted"
        ins3 = ArbHistory(ins2_path, clock=clock, producer="inspector")  # len vlastné A
        grp_i = ins3.episodes(producer="inspector")
        assert grp_i["rows"][0]["state"] == "interrupted"
        n1 = ins3._con.execute("SELECT COUNT(*) FROM transitions").fetchone()[0]
        ins3.close()
        ins4 = ArbHistory(path, clock=clock, producer="inspector")
        n2 = ins4._con.execute("SELECT COUNT(*) FROM transitions").fetchone()[0]
        assert n1 == n2                              # idempotentné, žiadny nový prechod
        sca2.close()
        ins4.close()


def test_episode_immutable_first_and_transitions_dedup() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        clock = _Clock()
        h = ArbHistory(path, clock=clock)
        h.write([("A", "run1", _rec(profit=4.0), META)])
        h.write([("A", "run1", _rec(last=110.0, profit=4.0), META)])          # dedup
        h.write([("A", "run1", _rec(last=120.0, profit=5.0), META)])          # profit_changed
        h.write([("A", "run1", _rec(last=130.0, profit=5.0, state="invalid", reason="kurz preč"), META)])
        ep = h.episodes()["rows"][0]["episodes"][0]
        assert [t["kind"] for t in ep["transitions"]] == ["appeared", "profit_changed", "invalidated"]
        assert "data" not in ep["transitions"][-1]   # zoznam: prechody bez plných snapshotov
        assert ep["first"]["legs"] and ep["latest"]["event"]["home"] == "Alfa"   # len odľahčený list-summary
        assert "legs" not in ep["first"]["event"] and len(ep["first"]["legs"]) == 2
        assert ep["first_profit"] == 4.0 and ep["profit"] == 5.0 and ep["seen_count"] == 4
        assert ep["state"] == "invalid" and ep["ended_at"] == 130.0
        detail = h.episode(ep["id"])
        assert detail["first"]["profit"] == 4.0 and detail["latest"]["profit"] == 5.0   # prvý nemenný, posledný aktuálny
        assert detail["transitions"][0]["data"]["profit"] == 4.0
        assert detail["transitions"][-1]["data"]["reason"] == "kurz preč"
        assert detail["transitions_total"] == 3 and detail["returned"] == 3 and detail["next_cursor"] is None
        h.close()


def test_revalidation_transition_while_active() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        clock = _Clock()
        h = ArbHistory(path, clock=clock)
        h.write([("A", "run1", _rec(), META)])
        rec = _rec(last=110.0, revalidation={"status": "confirmed", "confirmed_profit": 3.9,
                                               "attempts": 1, "completed_at": 110.0})
        h.write([("A", "run1", rec, META)])
        h.write([("A", "run1", rec, META)])          # rovnaká revalidácia = dedup
        ep = h.episodes()["rows"][0]["episodes"][0]
        assert [t["kind"] for t in ep["transitions"]] == ["appeared", "revalidated"]
        assert ep["transitions"][1]["revalidation"] == {"status": "confirmed", "confirmed_profit": 3.9,
                                                         "completed_at": 110.0}
        assert ep["state"] == "active"
        h.close()


def test_stable_group_across_lanes_keys_and_producers() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        clock = _Clock()
        ins = ArbHistory(path, clock=clock, producer="inspector")
        sca = ArbHistory(path, clock=clock, producer="scanner")
        ins.write([("A", "run1", _rec(key="ver:a"), META)])
        ins.write([("B", "run1", _rec(key="prov:b", last=110.0), META)])       # iný kľúč, rovnaké nohy
        sca.record("scanner", "scanner", "scan1", _rec(key="ev:x|1x2|legs", last=120.0), META)
        res = ins.episodes()
        assert res["total"] == 1, res["total"]
        g = res["rows"][0]
        assert g["episode_count"] == 3
        assert g["producers"] == ["inspector", "scanner"] and g["lanes"] == ["A", "B", "scanner"]
        assert {p["producer"] for p in g["provenance"]} == {"inspector", "scanner"}
        assert g["active"] and g["state"] == "active"
        assert g["event"]["home"] == "Alfa" and g["latest_episode_id"] is not None   # udalosť zo summary, nie plný snapshot
        assert ins.episodes(lane="B", state="active")["total"] == 1
        assert ins.episodes(lane="A", state="active")["total"] == 1
        assert ins.episodes(producer="scanner", state="active")["total"] == 1
        assert ins.episodes(producer="inspector", state="invalid")["total"] == 0   # žiadna len-B neaktívna skupina
        det = ins.episode(g["latest_episode_id"])
        assert det["first"]["legs"] and det["transitions"][0]["data"]["legs"]
        ins.close(); sca.close()


def test_group_key_complete_vs_fallback() -> None:
    full = _rec()
    other_key = _rec(key="iný-kľúč")
    assert group_key(full) == group_key(other_key)
    live = _rec(live=True, event={"id": "ev1", "sport": "soccer", "home": "Alfa", "away": "Beta", "live": True},
                legs=[dict(l, source="live") for l in full["legs"]])
    assert group_key(full) != group_key(live)                      # fáza+zdroj súčasť identity
    missing = _rec(key="k-missing", legs=[{"bookmaker": "X", "outcome": "home", "fixture": "f",
                                           "market_id": "", "selection_id": ""},
                                          full["legs"][1]])
    assert group_key(missing).startswith('["fallback","k-missing"')  # jedna neúplná noha = žiadne miešanie
    other_missing = _rec(key="k-iný", legs=missing["legs"])
    assert group_key(missing) != group_key(other_missing)
    colon = _rec(legs=[{"bookmaker": "B:1", "source": "s:1", "outcome": "o:1", "fixture": "fx:1",
                        "market_id": "m:1", "selection_id": "se:1"},
                       {"bookmaker": "B", "source": "s", "outcome": "o", "fixture": "fx",
                        "market_id": "m", "selection_id": "se"}])
    tricky = _rec(legs=[{"bookmaker": "B", "source": "s:1", "outcome": "o", "fixture": "fx",
                         "market_id": "m", "selection_id": "se"},
                        {"bookmaker": "B:1", "source": "s", "outcome": "o:1", "fixture": "fx:1",
                         "market_id": "m:1", "selection_id": "se:1"}])
    assert group_key(colon) != group_key(tricky)                  # JSON, nie interpunkcia


def test_no_pruning_legacy_import_once_and_producers_split() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        clock = _Clock()
        con = sqlite3.connect(path) if False else None
        os.makedirs(os.path.dirname(path), exist_ok=True)
        con = sqlite3.connect(path)
        con.executescript("""
        CREATE TABLE runs (id TEXT PRIMARY KEY, started REAL NOT NULL, ended REAL, updated REAL NOT NULL, data TEXT NOT NULL);
        CREATE TABLE opps (lane TEXT NOT NULL, run TEXT NOT NULL, key TEXT NOT NULL, since REAL NOT NULL, last REAL NOT NULL,
         ended REAL, state TEXT NOT NULL, profile TEXT, profile_version INTEGER, profile_digest TEXT,
         config_revision INTEGER, input_seq INTEGER, input_digest TEXT, verified INTEGER NOT NULL,
         diagnostic INTEGER NOT NULL, profit REAL, best REAL, reason TEXT, data TEXT NOT NULL,
         PRIMARY KEY (lane, run, key, since));""")
        for lane, key, fx in (("A", "kA", "f1"), ("scanner", "kS", "fxS")):   # rôzne identity
            blob = zlib.compress(json.dumps(_rec(key=key, state="invalid", last=100.0, legs=[
                {"bookmaker": "FortunaSK", "source": "prematch", "outcome": "home", "fixture": fx,
                 "market_id": "m1", "selection_id": "s1"},
                {"bookmaker": "Tipos", "source": "prematch", "outcome": "away", "fixture": "f2",
                 "market_id": "m2", "selection_id": "s2"}])).encode())
            con.execute("INSERT INTO opps VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (lane, "r0", key, 90.0, 100.0, 100.0, "invalid", "P", 1, "d", 1, 1, "in", 1, 0, 4.0, 4.0, None, blob))
        con.commit(); con.close()
        h = ArbHistory(path, clock=clock, retain_days=0.001, retain_mb=0.000001)
        h.prune(force=True)
        assert len(h.page("A")) == 1 and len(h.page("scanner")) == 1    # retencia nič nemažala
        eps = h.episodes()
        assert eps["total"] == 2
        origins = {(e["producer"], e["origin"]) for g in eps["rows"] for e in g["episodes"]}
        assert origins == {("inspector", "legacy_import"), ("scanner", "legacy_import")}
        n = h._con.execute("SELECT COUNT(*) FROM episodes").fetchone()[0]
        h.close()
        h2 = ArbHistory(path, clock=clock)          # import len raz
        assert h2._con.execute("SELECT COUNT(*) FROM episodes").fetchone()[0] == n
        h2.close()


def test_pagination_filters_and_legacy_apis() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        clock = _Clock()
        h = ArbHistory(path, clock=clock)
        for i in range(5):
            h.write([("A", "run1", _rec(key=f"k{i}", since=100.0 + i, last=200.0 + i, profit=3.0 + i,
                                        live=(i % 2 == 0), legs=[
                                            {"bookmaker": f"Book{i}", "source": "prematch", "outcome": "home",
                                             "fixture": f"f{i}", "market_id": "m", "selection_id": "s"},
                                            {"bookmaker": "Tipos", "source": "prematch", "outcome": "away",
                                             "fixture": "fx", "market_id": "m2", "selection_id": "s2"}],
                                        event={"id": f"ev{i}", "sport": "soccer", "league": "Liga",
                                               "home": f"Dom{i}", "away": "Beta", "start": 9999.0,
                                               "live": (i % 2 == 0)}), META)])
        p1 = h.episodes(lane="A", limit=2)
        assert p1["total"] == 5 and len(p1["rows"]) == 2 and p1["next_cursor"]
        p2 = h.episodes(lane="A", limit=2, cursor=p1["next_cursor"])
        p3 = h.episodes(lane="A", limit=2, cursor=p2["next_cursor"])
        keys = [g["group_key"] for g in p1["rows"] + p2["rows"] + p3["rows"]]
        assert len(keys) == len(set(keys)) == 5
        assert p3["next_cursor"] is None
        assert h.episodes(bookmaker="Tipos")["total"] == 5
        assert h.episodes(q="Dom3")["total"] == 1
        assert h.episodes(min_profit=6.5)["total"] == 1   # len zisk 7.0
        assert h.episodes(live=True)["total"] == 3
        assert h.episodes(live="0")["total"] == 2 and h.episodes(live=False)["total"] == 2
        assert h.episodes(state="active")["total"] == 5
        assert h.episodes(before=p1["rows"][0]["last_seen"])["total"] == 4
        assert len(h.page("A", limit=2)) == 2        # legacy API nezmenené
        st = h.stats()
        assert st["rows"] == {"A": 5} and st["episodes"] == {"inspector": 5}
        h.close()


def test_write_error_propagates_and_rolls_back_batch() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        clock = _Clock()
        h = ArbHistory(path, clock=clock)
        h.write([("A", "run1", _rec(), META)])
        con = h._con
        con.execute("CREATE TEMP TRIGGER boom BEFORE INSERT ON episodes BEGIN SELECT RAISE(ABORT, 'boom'); END")
        try:
            h.write([("A", "run1", _rec(key="k2", since=300.0, last=300.0), META)])
            raise AssertionError("malo propagovať")
        except sqlite3.Error:
            pass
        assert h.page("A", limit=10)[0]["key"] == "ver:k1"      # dávka rollbacknutá
        assert h.episodes()["total"] == 1
        con.execute("DROP TRIGGER boom")
        h.write([("A", "run1", _rec(key="k2", since=300.0, last=300.0, legs=[{"bookmaker": "Stake", "source": "prematch", "outcome": "home", "fixture": "fx9", "market_id": "m9", "selection_id": "s9"}, {"bookmaker": "Tipos", "source": "prematch", "outcome": "away", "fixture": "f2", "market_id": "m2", "selection_id": "s2"}]), META)])   # funguje znova, iná identita
        assert h.episodes()["total"] == 2
        h.close()


def test_record_producer_guard_and_disk_skip() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        clock = _Clock()
        h = ArbHistory(path, clock=clock, producer="inspector")
        try:
            h.record("scanner", "scanner", "s1", _rec(), META)
            raise AssertionError("malo odmietnuť cudzieho producenta")
        except ValueError:
            pass
        h.min_free_mb = 10**12
        assert h.record("inspector", "A", "run1", _rec(), META) is False
        assert h.skipped == 1 and h.page("A") == []
        h.min_free_mb = 0
        assert h.record("inspector", "A", "run1", _rec(), META) is True
        h.close()


def test_active_filter_excludes_shadow_only_after_restart() -> None:
    """len-B aktívne skupiny sa po reštarte vyfiltrujú; cudzia neaktívna skupina ostáva neaktívna."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        clock = _Clock()
        ins = ArbHistory(path, clock=clock, producer="inspector")
        sca = ArbHistory(path, clock=clock, producer="scanner")
        ins.write([("B", "run1", _rec(), META)])                 # len tieň B
        sca.record("scanner", "scanner", "scan1", _rec(key="ver:s9", legs=[
            {"bookmaker": "Stake", "source": "prematch", "outcome": "home", "fixture": "fs9",
             "market_id": "ms9", "selection_id": "ss9"},
            {"bookmaker": "Tipos", "source": "prematch", "outcome": "away", "fixture": "f2",
             "market_id": "m2", "selection_id": "s2"}]), META)
        ins.close(); sca.close()
        sca2 = ArbHistory(path, clock=clock, producer="scanner")   # scanner reštart: vlastné -> interrupted
        ins2 = ArbHistory(path, clock=clock, producer="inspector")  # inspector reštart: len B -> interrupted
        assert ins2.episodes(state="active")["total"] == 0
        assert ins2.episodes(producer="scanner", state="interrupted")["total"] == 1
        assert ins2.episodes(lane="B", state="interrupted")["total"] == 1
        assert ins2.episodes(lane="B", state="active")["total"] == 0
        sca2.close(); ins2.close()


def test_detail_pagination_and_list_no_unbounded_snapshots() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        clock = _Clock()
        h = ArbHistory(path, clock=clock)
        h.write([("A", "run1", _rec(profit=4.0), META)])
        for i in range(5):
            h.write([("A", "run1", _rec(last=110.0 + i * 10, profit=4.0 + i), META)])
        lst = h.episodes()
        ep = lst["rows"][0]["episodes"][0]
        assert len(ep["transitions"]) == 5 and all("data" not in t for t in ep["transitions"])   # prvý repeat-profit je dedup
        assert ep["first"]["legs"] and ep["latest"]["legs"]
        eid = ep["id"]
        d1 = h.episode(eid, limit=2)
        assert d1["transitions_total"] == 5 and d1["returned"] == 2 and d1["next_cursor"]
        assert [t["profit"] for t in d1["transitions"]] == [4.0, 5.0]
        d2 = h.episode(eid, limit=2, before_cursor=d1["next_cursor"])
        d3 = h.episode(eid, limit=2, before_cursor=d2["next_cursor"])
        assert [t["profit"] for t in d2["transitions"] + d3["transitions"]] == [6.0, 7.0, 8.0]
        assert d3["next_cursor"] is None and d3["returned"] == 1
        assert h.episode(999999) is None
        h.close()


def test_low_disk_visible_in_health_and_stats() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        clock = _Clock()
        h = ArbHistory(path, clock=clock, min_free_mb=10**12)
        assert h.record("inspector", "A", "run1", _rec(), META) is False
        health = h.health()
        assert health["disk_paused"] is True and health["skipped"] == 1 and health["last_error"]
        assert "voľných menej" in health["last_error"]
        st = h.stats()
        assert st["disk_paused"] is True and st["last_error"] == health["last_error"]
        h.min_free_mb = 0
        assert h.record("inspector", "A", "run1", _rec(), META) is True
        assert h.health()["last_error"] is None and h.health()["disk_paused"] is False
        h.close()


def _term(tmp, **kw):
    h = ArbHistory(_db(tmp), clock=_Clock())
    h.write([("A", "run1", _rec(**kw), META)])
    return h


def test_end_kind_from_explicit_and_cause() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        h = _term(tmp, state="invalid", end_kind="expired", reason="BookA: kurz expiroval")
        ep = h.episodes()["rows"][0]["episodes"][0]
        assert ep["end_kind"] == "expired" and ep["end_cause"] is None
        t = h.episode(ep["id"])
        assert t["transitions"][-1]["end_kind"] == "expired"
        h.close()
    with tempfile.TemporaryDirectory() as tmp:
        h = _term(tmp, state="invalid", end_cause="quote_stale", reason="BookA: kurz expiroval")
        assert h.episodes()["rows"][0]["episodes"][0]["end_kind"] == "expired"
        h.close()
    with tempfile.TemporaryDirectory() as tmp:
        h = _term(tmp, state="invalid", end_cause="native_unavailable", reason="chýba")
        assert h.episodes()["rows"][0]["episodes"][0]["end_kind"] == "ended"
        h.close()
    with tempfile.TemporaryDirectory() as tmp:
        h = _term(tmp, state="invalid", end_cause="native_price", reason="cena")
        assert h.episodes()["rows"][0]["episodes"][0]["end_kind"] == "rejected"
        h.close()
    with tempfile.TemporaryDirectory() as tmp:
        h = _term(tmp, state="invalid", reason="kurz expiroval pred 999 s")   # žiadny strojový signál
        ep = h.episodes()["rows"][0]["episodes"][0]
        assert ep["end_kind"] == "ended" and ep["end_cause"] is None          # nikdy parsovanie SK textu
        h.close()
    with tempfile.TemporaryDirectory() as tmp:
        h = _term(tmp, preliminary=True, state="invalid", end_kind="rejected", reason="blocked:native_price")
        assert h.episode(h.episodes()["rows"][0]["episodes"][0]["id"])["transitions"][-1]["end_kind"] == "rejected"
        h.close()

def test_terminal_exists_exact_alias_and_rejections() -> None:
    """Exact evidence: persisted alias accepted; different producer/episode/run,
    unpersisted since, wrong group/end and active rows are not proof."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        # Canonical episode since=100; later writes adopt source since 999/1000
        # (persisted aliases), then the operator terminal closes canonical 100.
        h.write([("A", "run1", _rec(since=100.0, last=100.0), META)])
        h.write([("A", "run1", _rec(since=999.0, last=110.0), META)])
        h.write([("A", "run1", _rec(since=1000.0, last=120.0), META)])
        term = _rec(since=1000.0, last=140.0, state="invalid",
                    end_kind="rejected", end_cause="operator_incorrect_match")
        h.write([("A", "run1", term, META)])
        gk = group_key(term)
        kw = dict(lane="A", run="run1", key="ver:k1", group_key=gk,
                  end_kind="rejected", end_cause="operator_incorrect_match")
        assert h.terminal_exists(since=100.0, **kw) is True          # exact canonical
        assert h.terminal_exists(since=999.0, **kw) is True          # persisted alias
        assert h.terminal_exists(since=1000.0, **kw) is True         # persisted alias
        assert h.terminal_exists(since=555.0, **kw) is False         # never persisted / interval only
        assert h.terminal_exists(since=100.0, **{**kw, "run": "run2"}) is False
        assert h.terminal_exists(since=100.0, **{**kw, "key": "ver:other"}) is False
        assert h.terminal_exists(since=100.0, **{**kw, "group_key": gk + "x"}) is False
        assert h.terminal_exists(since=100.0, **{**kw, "end_cause": "other"}) is False
        assert h.terminal_exists(since=100.0, **{**kw, "end_kind": "ended"}) is False
        h.close()
    # Different producer on the same file must not accept inspector evidence.
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(state="invalid", end_kind="rejected",
                                     end_cause="operator_incorrect_match"), META)])
        gk = group_key(_rec(state="invalid", end_kind="rejected",
                             end_cause="operator_incorrect_match"))
        assert h.terminal_exists(lane="A", run="run1", key="ver:k1", since=100.0,
                                 group_key=gk, end_kind="rejected",
                                 end_cause="operator_incorrect_match") is True
        h.close()
        s = ArbHistory(_db(tmp), clock=_Clock(), producer="scanner")
        assert s.terminal_exists(lane="A", run="run1", key="ver:k1", since=100.0,
                                 group_key=gk, end_kind="rejected",
                                 end_cause="operator_incorrect_match") is False
        s.close()
    # Active episode is never terminal proof.
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(), META)])
        assert h.terminal_exists(lane="A", run="run1", key="ver:k1", since=100.0,
                                 group_key=group_key(_rec()), end_kind="rejected",
                                 end_cause="operator_incorrect_match") is False
        h.close()


def test_end_kind_precedence_inheritance_and_coexistence() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(end_kind="expired", end_cause="quote_stale"), META)])
        assert h.episodes()["rows"][0]["episodes"][0]["end_kind"] is None   # active ignoruje end_*
        h.write([("A", "run1", _rec(last=110.0), META)])                    # dedup bez end_*
        h.write([("A", "run1", _rec(last=120.0, state="invalid", end_cause="identity_expired"), META)])
        ep = h.episodes()["rows"][0]["episodes"][0]
        assert ep["end_kind"] == "expired" and ep["end_cause"] == "identity_expired"
        assert ep["transitions"][-1]["end_kind"] == "expired"
        assert h.episodes()["rows"][0]["end_kind"] == "expired"
        assert h.episodes(end_kind="expired")["total"] == 1
        assert h.episodes(end_kind="rejected")["total"] == 0
        assert h.episodes(end_kind="active")["total"] == 0
        assert h.episodes(state="invalid")["total"] == 1              # legacy filter zachovaný
        # repeated invalid episode, then active again in same group
        h.write([("A", "run1", _rec(since=200.0, last=200.0, state="invalid", end_kind="rejected"), META)])
        h.write([("A", "run1", _rec(since=300.0, last=300.0), META)])
        grp = h.episodes()["rows"][0]
        assert grp["episode_count"] == 3 and grp["state"] == "active" and grp["end_kind"] is None
        assert [e["end_kind"] for e in grp["episodes"]] == ["expired", "rejected", None]
        assert h.episodes(end_kind="expired")["total"] == 0            # aktívna skupina sa nepovažuje za expired
        assert h.episodes(end_kind="active")["total"] == 1
        assert h.episodes(state="invalid")["total"] == 0               # group state = active má prednosť
        h.close()


def test_list_bounded_episodes_and_detail_keyset() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        for i in range(30):
            h.write([("A", "run1", _rec(since=100.0 + i * 100, last=100.0 + i * 100,
                                        state="invalid" if i < 29 else "active",
                                        end_kind="ended" if i < 29 else None), META)])
        res = h.episodes(limit=1)
        grp = res["rows"][0]
        assert grp["episodes_total"] == 30 and len(grp["episodes"]) == 20 and grp["episodes_truncated"] is True
        assert grp["episodes"][-1]["state"] == "active"               # najnovšie vždy prítomné
        assert grp["transitions_count"] == 30                         # total počíta všetky epizódy skupiny
        detail = h.episode(grp["episodes"][0]["id"], limit=1)
        assert detail["transitions_total"] == 1 and detail["returned"] == 1
        h.close()


def test_timeout_kwarg_and_open_failure_raises() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock(), timeout=0.1)
        assert h._con.execute("PRAGMA busy_timeout").fetchone()[0] == 100
        h.close()
    with tempfile.TemporaryDirectory() as tmp:
        bad = os.path.join(tmp, "not-a-dir")
        open(bad, "w").write("x")
        try:
            ArbHistory(os.path.join(bad, "a.sqlite3"), clock=_Clock())
            raise AssertionError("malo zlyhať otvorenie")
        except Exception:
            pass


def test_simultaneous_instances_migration_once() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        a = ArbHistory(path, clock=_Clock())
        b = ArbHistory(path, clock=_Clock(), producer="scanner")
        a.write([("A", "run1", _rec(), META)])
        b.record("scanner", "scanner", "scan1", _rec(key="ver:s1"), META)
        meta = a._con.execute("SELECT COUNT(*) FROM history_meta WHERE key='legacy_imported'").fetchone()[0]
        assert meta == 1
        a.close(); b.close()
        c = ArbHistory(path, clock=_Clock())
        assert c._con.execute("SELECT COUNT(*) FROM episodes WHERE origin='legacy_import'").fetchone()[0] == 0
        c.close()


def test_defer_recovery_and_batch_receipt() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        clock = _Clock()
        h = ArbHistory(path, clock=clock, producer="scanner")
        h.record("scanner", "scanner", "scan0", _rec(key="ver:old"), META)
        h.close()
        # defer: aktívna epizóda ostáva aktívna; replay OLD dávky s batch_id ju nezduplikuje
        d = ArbHistory(path, clock=clock, producer="scanner", defer_recovery=True, timeout=0.1)
        assert d.episodes(producer="scanner")["rows"][0]["state"] == "active"
        assert d.write([("scanner", "scan0", _rec(key="ver:old", last=100.0), META)],
                       batch_id="b-old") is True
        assert d.write([("scanner", "scan0", _rec(key="ver:old", last=100.0), META)],
                       batch_id="b-old") is False          # idempotentný replay
        assert d.episodes(producer="scanner")["rows"][0]["episode_count"] == 1
        d._finish_interrupted()                            # boundary: až teraz preruš
        assert d._con.execute("SELECT state FROM episodes").fetchall() == [("interrupted",)]
        d._finish_interrupted()                            # druhý raz no-op
        assert d._con.execute("SELECT COUNT(*) FROM transitions WHERE kind='interrupted'").fetchone()[0] == 1
        d.close()
        # bez batch_id receipt nevzniká
        e = ArbHistory(path, clock=_Clock(), producer="scanner")
        e.write([("scanner", "scan1", _rec(key="ver:new", since=200.0, last=200.0), META)])
        assert e._con.execute("SELECT COUNT(*) FROM history_replays").fetchone()[0] == 1
        e.close()


def test_concurrent_alter_race_tolerated() -> None:
    """Dve inštancie naraz na tom istom súbore: ALTER duplicate-column sa toleruje (operational retry)."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        a = ArbHistory(path, clock=_Clock())
        b = ArbHistory(path, clock=_Clock(), producer="scanner")
        a.write([("A", "run1", _rec(state="invalid", end_kind="expired"), META)])
        b.record("scanner", "scanner", "s1", _rec(key="ver:sx", end_kind="rejected", legs=[{"bookmaker": "Stake", "source": "prematch", "outcome": "home", "fixture": "fsx", "market_id": "msx", "selection_id": "ssx"}, {"bookmaker": "Tipos", "source": "prematch", "outcome": "away", "fixture": "f2", "market_id": "m2", "selection_id": "s2"}]), META)
        assert a.episodes(end_kind="expired")["total"] == 1
        assert b.episodes(producer="scanner", end_kind="rejected")["total"] == 0   # aktívna
        a.close(); b.close()


def test_group_episodes_paginates_all_25_without_duplicates() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        for i in range(25):
            h.write([("A", "run1", _rec(since=100.0 + i * 100, last=100.0 + i * 100,
                                        state="invalid" if i < 24 else "active",
                                        end_kind="rejected" if i % 2 else "ended"), META)])
        gk = h.episodes()["rows"][0]["group_key"]
        grp = h.episodes()["rows"][0]
        assert grp["episodes_total"] == 25 and len(grp["episodes"]) == 20 and grp["episodes_truncated"]
        assert grp["episodes_next_cursor"]          # UI 'load older' detection
        seen, cursor = [], None
        while True:
            page = h.group_episodes(gk, limit=7, cursor=cursor)
            assert page["total"] == 25
            seen += [e["id"] for e in page["episodes"]]
            cursor = page["next_cursor"]
            if cursor is None:
                break
        assert len(seen) == 25 and len(set(seen)) == 25
        first_ids = {e["id"] for e in grp["episodes"]}
        assert first_ids <= set(seen)               # list page je podmnožinou plného čítania
        rej = h.group_episodes(gk, limit=100, end_kind="rejected")
        assert rej["total"] == 12 and all(e["end_kind"] == "rejected" for e in rej["episodes"])
        assert h.group_episodes(gk, end_kind="active")["total"] == 1
        try:
            h.group_episodes(gk, end_kind="bogus")
            raise AssertionError("malo odmietnuť zlý end_kind")
        except ValueError:
            pass
        h.close()


def test_earlier_schema_opens_and_backfills_summaries() -> None:
    """#1: DB s epizódami bez end_kind/summary stĺpcov sa otvorí; summary sa doplní z dát."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        con = sqlite3.connect(path)
        con.executescript("""
        CREATE TABLE runs (id TEXT PRIMARY KEY, started REAL NOT NULL, ended REAL, updated REAL NOT NULL, data TEXT NOT NULL);
        CREATE TABLE opps (lane TEXT NOT NULL, run TEXT NOT NULL, key TEXT NOT NULL, since REAL NOT NULL, last REAL NOT NULL,
         ended REAL, state TEXT NOT NULL, profile TEXT, profile_version INTEGER, profile_digest TEXT,
         config_revision INTEGER, input_seq INTEGER, input_digest TEXT, verified INTEGER NOT NULL,
         diagnostic INTEGER NOT NULL, profit REAL, best REAL, reason TEXT, data TEXT NOT NULL,
         PRIMARY KEY (lane, run, key, since));
        CREATE TABLE episodes (id INTEGER PRIMARY KEY AUTOINCREMENT, producer TEXT NOT NULL, lane TEXT NOT NULL,
         run TEXT NOT NULL, group_key TEXT NOT NULL, key TEXT NOT NULL, since REAL NOT NULL, started REAL NOT NULL,
         last REAL NOT NULL, ended REAL, state TEXT NOT NULL, origin TEXT NOT NULL,
         seen_count INTEGER NOT NULL DEFAULT 1, first_profit REAL, profit REAL, best REAL, reason TEXT,
         invalid_at REAL, sport TEXT, live INTEGER, books TEXT, search TEXT,
         first_data BLOB NOT NULL, latest_data BLOB NOT NULL,
         UNIQUE (producer, lane, run, key, since));
        CREATE TABLE transitions (id INTEGER PRIMARY KEY AUTOINCREMENT, episode_id INTEGER NOT NULL,
         producer TEXT, lane TEXT, group_key TEXT, key TEXT, at REAL NOT NULL, kind TEXT NOT NULL, state TEXT,
         profit REAL, reason TEXT, censored INTEGER NOT NULL DEFAULT 0, verified INTEGER NOT NULL DEFAULT 0,
         provisional INTEGER NOT NULL DEFAULT 0, reval_status TEXT, reval_profit REAL, reval_at REAL, data BLOB NOT NULL);
        CREATE TABLE history_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE history_replays (batch_id TEXT PRIMARY KEY, applied_at REAL NOT NULL);
        """)
        blob = zlib.compress(json.dumps(_rec(state="invalid", end_kind="expired")).encode())
        con.execute("INSERT INTO episodes (producer,lane,run,group_key,key,since,started,last,ended,state,origin,"
                    "seen_count,first_profit,profit,best,reason,invalid_at,sport,live,books,search,first_data,latest_data)"
                    " VALUES ('inspector','A','r1','g1','ver:k1',100,100,100,100,'invalid','live',1,4,4,4,NULL,100,'soccer',0,'|FortunaSK|','alfa',?,?)", (blob, blob))
        con.commit(); con.close()
        h = ArbHistory(path, clock=_Clock())          # nesmie crashnúť na indexe end_kind
        ep = h.episodes()["rows"][0]["episodes"][0]
        assert ep["first"]["event"]["home"] == "Alfa" and ep["latest"]["legs"]   # backfill summary
        assert ep["end_kind"] == "expired"            # end_kind dopočítaný zo snapshotu
        h.close()


def test_busy_recovery_retries_same_object_and_disk_pause_oserror() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        clock = _Clock()
        h = ArbHistory(path, clock=clock, timeout=0.1)
        h.write([("A", "run1", _rec(), META)])
        h.close()
        holder = sqlite3.connect(path, timeout=5)
        holder.execute("BEGIN IMMEDIATE")
        holder.execute("UPDATE opps SET state=state WHERE 0")
        try:
            try:
                d = ArbHistory(path, clock=clock, producer="inspector", timeout=0.1, defer_recovery=True)
            except sqlite3.OperationalError:
                d = None              # WAL pragma nesmie pod BUSY zhodiť init; retry nižšie po uvoľnení
            if d is None:
                holder.execute("ROLLBACK")
                d = ArbHistory(path, clock=clock, producer="inspector", timeout=0.1, defer_recovery=True)
                holder.execute("BEGIN IMMEDIATE")
                holder.execute("UPDATE opps SET state=state WHERE 0")
            try:
                d._finish_interrupted()
                raise AssertionError("BUSY malo propagovať")
            except sqlite3.Error:
                pass
            holder.execute("ROLLBACK")
        finally:
            try:
                holder.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            holder.close()
        d._finish_interrupted()                        # ten istý objekt retry po uvoľnení
        assert d.episodes()["rows"][0]["state"] == "interrupted"
        d.close()
        s = ArbHistory(path, clock=clock, producer="scanner", timeout=0.1)
        s.min_free_mb = 10**12
        try:
            s.write([("scanner", "scan1", _rec(key="ver:s1"), META)], batch_id="bx")
            raise AssertionError("disk pause pre scanner malo byť OSError")
        except OSError:
            pass
        assert s.health()["disk_paused"] is True and s.health()["skipped"] >= 1
        s.min_free_mb = 0
        assert s.write([("scanner", "scan1", _rec(key="ver:s1"), META)], batch_id="bx") is True
        s.close()


def test_terminal_time_and_meaningful_kind() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(last=100.0), META)])
        h.write([("A", "run1", _rec(last=100.0, state="invalid", invalid_at=130.0,
                                    end_kind="expired", reason="x"), META)])   # last_seen starý
        ep = h.episodes()["rows"][0]["episodes"][0]
        assert ep["last_seen"] == 130.0 and ep["transitions"][-1]["at"] == 130.0
        assert ep["transitions"][-1]["kind"] == "invalidated"
        h.close()
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(state="invalid", end_cause="quote_stale"), META)])
        h.write([("A", "run1", _rec(last=110.0, state="invalid", end_cause="family_changed"), META)])
        ep = h.episodes()["rows"][0]["episodes"][0]
        assert [t["kind"] for t in ep["transitions"]] == ["invalidated"]   # uzavretá epizóda je nemenná
        assert ep["transitions"][-1]["end_kind"] == "expired"
        assert ep["seen_count"] == 1 and ep["last_seen"] == 100.0 and ep["end_cause"] == "quote_stale"
        h.close()


def test_group_aggregates_sql_and_active_beyond_window() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        for i in range(25):                            # 25 closed, then one older active reappears first in time
            h.write([("B", "run1", _rec(since=100.0 + i * 100, last=100.0 + i * 100,
                                        state="invalid", end_kind="ended", profit=3.0 + i,
                                        best_profit=9.0 if i == 0 else 3.0 + i), META)])
        h.write([("A", "run1", _rec(since=50.0, last=50.0, profit=4.0, best_profit=4.0), META)])
        grp = h.episodes(state="active")["rows"][0]
        assert grp["active"] is True and grp["state"] == "active"
        assert grp["best_profit"] == 27.0              # MAX(best) cez všetky epizódy, nie latest (aktívna má len 4.0)
        assert grp["first_profit"] == 4.0              # najstaršia epizóda (since=50)
        assert grp["episodes_total"] == 26
        assert grp["lanes"] == ["A", "B"] and grp["provenance"] == [
            {"producer": "inspector", "lane": "A"}, {"producer": "inspector", "lane": "B"}]
        try:
            h.episodes(end_kind="expird")
        except ValueError:
            pass
        else:
            raise AssertionError("an invalid filter must not return all episodes")
        assert grp["transitions_count"] == 26
        assert h.episodes(producer="inspector")["rows"][0]["transitions_count"] == 26
        a_only = h.episodes(lane="A")["rows"][0]
        assert a_only["transitions_count"] == 1 and a_only["episode_count"] == 1   # filtrované počty
        assert a_only["episodes"][0]["transitions_count"] == 1
        h.close()


def test_best_profit_max_monotonic_and_since_adoption_aligns_opps() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(profit=4.0, best_profit=8.0), META)])
        h.write([("A", "run1", _rec(last=110.0, profit=5.0, best_profit=5.0), META)])
        ep = h.episodes()["rows"][0]["episodes"][0]
        assert ep["best_profit"] == 8.0                # MAX, nikdy pokles
        # since sa posunie počas aktivity: opps PK aj JSON musia zostať na kanonickom since epizódy
        h.write([("A", "run1", _rec(since=999.0, last=120.0, profit=4.0), META)])
        rows = h._con.execute("SELECT since, state FROM opps WHERE lane='A' ORDER BY since").fetchall()
        assert rows == [(100.0, "active")]              # kanonický since, nie osiirelý posunutý riadok
        assert h.page("A")[0]["active_since"] == 100.0
        # druhý posun + zatvorenie posunutým since: jediný riadok na oboch projekciách, bez duplicitnej epizódy
        h.write([("A", "run1", _rec(since=1000.0, last=130.0, profit=6.0), META)])
        h.write([("A", "run1", _rec(since=1000.0, last=140.0, profit=6.0, state="invalid"), META)])
        assert h._con.execute("SELECT since, last, profit, best, state FROM episodes").fetchall() == [
            (100.0, 140.0, 6.0, 8.0, "invalid")]
        assert h._con.execute("SELECT since, last, profit, best, state FROM opps").fetchall() == [
            (100.0, 140.0, 6.0, 8.0, "invalid")]
        # oneskorený zápis (last < ep_last) nesmie regresovať ani opps, ani epizódu
        h.write([("A", "run1", _rec(since=1000.0, last=135.0, profit=1.0), META)])
        assert h._con.execute("SELECT since, last, profit, best, state FROM opps").fetchall() == [
            (100.0, 140.0, 6.0, 8.0, "invalid")]
        assert h._con.execute("SELECT since, last, profit, best, state FROM episodes").fetchall() == [
            (100.0, 140.0, 6.0, 8.0, "invalid")]
        h.close()


def test_group_episodes_full_filters() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        for i in range(3):
            h.write([("A", "run1", _rec(since=100.0 + i * 100, last=100.0 + i * 100,
                                        state="invalid", live=False, profit=4.0 + i,
                                        event={"id": f"ev{i}", "sport": "tennis" if i == 2 else "soccer",
                                               "league": "L", "home": f"H{i}", "away": "B", "start": 9999.0,
                                               "live": False}), META)])
        assert h.episodes()["total"] == 1            # rovnaké nohy+trh+fáza -> jedna skupina
        gk = h.episodes()["rows"][0]["group_key"]
        assert h.group_episodes(gk, sport="tennis")["total"] == 1
        assert h.group_episodes(gk, live=False)["total"] == 3
        assert h.group_episodes(gk, live=True)["total"] == 0
        assert h.group_episodes(gk, min_profit=6.0)["total"] == 1
        assert h.group_episodes(gk, q="h2")["total"] == 1
        assert h.group_episodes(gk, bookmaker="Tipos")["total"] == 3
        h.close()


def _aba_rec(at: float, prices, stakes, since: float = 100.0, **kw):
    legs = [
        {"bookmaker": "FortunaSK", "source": "prematch", "outcome": "home", "fixture": "f1",
         "market_id": "m1", "selection_id": "s1", "price": prices[0], "stake": stakes[0]},
        {"bookmaker": "Tipos", "source": "prematch", "outcome": "away", "fixture": "f2",
         "market_id": "m2", "selection_id": "s2", "price": prices[1], "stake": stakes[1]}]
    return _rec(since=since, last=at, profit=21.81, legs=legs, **kw)


def test_price_swap_same_roi_is_meaningful_and_archived() -> None:
    """Main: A/B/A pri rovnakom ROI 21,81 — swap cien/vkladov je významný; identický repeat je dedup."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _aba_rec(100.0, [2.2, 2.73], [62.5, 50.4]), META)])
        h.write([("A", "run1", _aba_rec(100.0, [2.2, 2.73], [62.5, 50.4]), META)])      # identical repeat
        h.write([("A", "run1", _aba_rec(101.0, [2.73, 2.2], [50.4, 62.5]), META)])    # B: swapped
        h.write([("A", "run1", _aba_rec(101.0, [2.73, 2.2], [50.4, 62.5]), META)])    # identical repeat
        h.write([("A", "run1", _aba_rec(102.0, [2.2, 2.73], [62.5, 50.4]), META)])    # A again
        ep = h.episodes()["rows"][0]["episodes"][0]
        assert [t["kind"] for t in ep["transitions"]] == ["appeared", "state_changed", "state_changed"]
        assert ep["seen_count"] == 5
        detail = h.episode(ep["id"])
        assert detail["transitions"][1]["data"]["legs"][0]["price"] == 2.73
        assert detail["transitions"][1]["data"]["legs"][0]["stake"] == 50.4
        assert detail["transitions"][2]["data"]["legs"][0]["price"] == 2.2
        # allocation-only zmena pri rovnakých cenách je tiež významná
        rec = _aba_rec(103.0, [2.2, 2.73], [62.5, 50.4])
        rec["allocation"] = {"stakes": [70.0, 42.9]}
        h.write([("A", "run1", rec, META)])
        ep2 = h.episodes()["rows"][0]["episodes"][0]
        assert len(ep2["transitions"]) == 4 and ep2["transitions"][-1]["kind"] == "state_changed"
        h.close()


def test_price_swap_archived_middle_survives_close_reopen_old_db() -> None:
    """Stredný B snapshot musí prežiť close/reopen; staré DB bez fingerprint stĺpcov sa otvorí."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        h = ArbHistory(path, clock=_Clock())
        h.write([("A", "run1", _aba_rec(100.0, [2.2, 2.73], [62.5, 50.4]), META)])
        h.write([("A", "run1", _aba_rec(101.0, [2.73, 2.2], [50.4, 62.5]), META)])
        h.write([("A", "run1", _aba_rec(102.0, [2.2, 2.73], [62.5, 50.4],
                                        state="invalid", invalid_at=102.0, end_kind="ended"), META)])
        eid = h.episodes()["rows"][0]["episodes"][0]["id"]
        h.close()
        h2 = ArbHistory(path, clock=_Clock())
        detail = h2.episode(eid)
        assert [t["data"]["legs"][0]["price"] for t in detail["transitions"]] == [2.2, 2.73, 2.2]
        assert detail["transitions"][1]["at"] == 101.0
        h2.close()
        # old DB: episodes/transitions bez fingerprint stĺpcov (pred touto migráciou)
        con = sqlite3.connect(path)
        con.execute("ALTER TABLE episodes DROP COLUMN fingerprint")
        con.execute("ALTER TABLE transitions DROP COLUMN fingerprint")
        con.commit(); con.close()
        import os
        assert os.path.exists(path)
        h3 = ArbHistory(path, clock=_Clock())          # migrácia spätne doplní stĺpce
        h3.write([("A", "run1", _aba_rec(200.0, [2.2, 2.73], [62.5, 50.4], since=200.0), META)])
        h3.write([("A", "run1", _aba_rec(201.0, [2.73, 2.2], [50.4, 62.5], since=200.0), META)])
        eps = h3.episodes()["rows"][0]["episodes"]
        new_ep = [e for e in eps if e["since"] == 200.0][0]
        assert [t["kind"] for t in new_ep["transitions"]] == ["appeared", "state_changed"]
        h3.close()


def test_publication_verified_tristate_and_transition_legs() -> None:
    """publication_verified je tri-state (null neznáme) oddelený od identity_verified; zmena je prechod."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        base = _rec(profit=6.0)                                   # identity_verified=True, publication chýba
        h.write([("A", "run1", base, META)])
        h.write([("A", "run1", _rec(last=110.0, profit=6.0), META)])          # dedup (obe null)
        gate = _rec(last=120.0, profit=6.0, publication_verified=True)       # post-gate zmena
        h.write([("A", "run1", gate, META)])
        h.write([("A", "run1", gate, META)])                                  # identický repeat dedup
        h.write([("A", "run1", _rec(last=130.0, profit=6.0, publication_verified=False), META)])
        ep = h.episodes()["rows"][0]["episodes"][0]
        assert ep["identity_verified"] is True                    # samostatne exposed
        assert ep["publication_verified"] is False                # latest tri-state
        assert [t["kind"] for t in ep["transitions"]] == ["appeared", "state_changed", "state_changed"]
        assert [t["publication_verified"] for t in ep["transitions"]] == [None, True, False]
        assert all(isinstance(t["id"], int) for t in ep["transitions"])
        detail = h.episode(ep["id"])
        t2 = detail["transitions"][1]
        assert t2["id"] == ep["transitions"][1]["id"] and t2["publication_verified"] is True
        assert t2["legs"][0]["price"] == 2.0 and t2["legs"][0]["stake"] is not None
        assert t2["data"]["legs"][0]["price"] == 2.0              # plný snapshot stále prístupný
        assert detail["publication_verified"] is False
        grp = h.episodes()["rows"][0]
        assert grp["publication_verified"] is False and grp["identity_verified"] is True
        h.close()


def test_publication_verified_historical_never_inferred_from_identity() -> None:
    """Staré riadky bez poľa ostávajú null; identity_verified=True sám osebe nikdy netvrdí publikáciu."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        h = ArbHistory(path, clock=_Clock())
        h.write([("A", "run1", _rec(profit=5.0), META)])          # identity True, žiadny publication signál
        h.close()
        con = sqlite3.connect(path)
        con.execute("ALTER TABLE episodes DROP COLUMN publication_verified")
        con.execute("ALTER TABLE transitions DROP COLUMN publication_verified")
        con.commit(); con.close()
        h2 = ArbHistory(path, clock=_Clock())                     # migrácia bez inferencie
        ep = h2.episodes()["rows"][0]["episodes"][0]
        assert ep["identity_verified"] is True and ep["publication_verified"] is None
        h2.close()


def test_archive_interrupted_not_rewritten_and_transitions_identity_backfill() -> None:
    """#2: interrupted epizódy sa pri reštarte neprepisujú; transitions.identity z verified=1."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        h = ArbHistory(path, clock=_Clock())
        h.write([("A", "run1", _rec(), META)])
        h.close()
        h2 = ArbHistory(path, clock=_Clock())          # -> interrupted
        assert h2.episodes()["rows"][0]["state"] == "interrupted"
        # simuluj starú DB: transitions.identity_verified chýba (NULL), verified stojí
        con = h2._con
        con.execute("UPDATE transitions SET identity_verified = NULL")
        con.execute("DELETE FROM history_meta WHERE key = 'backfill_v1'")   # skutočný upgrade: marker chýba
        snap = con.execute("SELECT COUNT(*) FROM episodes").fetchone()[0]
        h2.close()
        h3 = ArbHistory(path, clock=_Clock())          # reopen: backfill transitions.identity z verified
        ep = h3.episodes()["rows"][0]["episodes"][0]
        assert ep["transitions"][0]["identity_verified"] is True
        assert ep["transitions"][0]["publication_verified"] is None
        # druhý reopen nesmie prepisovať riadky (rowid/content nezmenené naprieč reopenmi bez zmien)
        before = h3._con.execute("SELECT id, state, end_kind, first_summary FROM episodes").fetchall()
        h3.close()
        h4 = ArbHistory(path, clock=_Clock())
        after = h4._con.execute("SELECT id, state, end_kind, first_summary FROM episodes").fetchall()
        assert before == after
        h4.close()


def test_archive_scanner_first_repairs_other_lane_blob_before_import() -> None:
    """#3: Scanner najprv: importer zarovná blob podľa SQL stĺpcov aj pre cudziu dráhu; Inspector neskôr sweepne."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        con = sqlite3.connect(path)
        con.executescript("""
        CREATE TABLE runs (id TEXT PRIMARY KEY, started REAL NOT NULL, ended REAL, updated REAL NOT NULL, data TEXT NOT NULL);
        CREATE TABLE opps (lane TEXT NOT NULL, run TEXT NOT NULL, key TEXT NOT NULL, since REAL NOT NULL, last REAL NOT NULL,
         ended REAL, state TEXT NOT NULL, profile TEXT, profile_version INTEGER, profile_digest TEXT,
         config_revision INTEGER, input_seq INTEGER, input_digest TEXT, verified INTEGER NOT NULL,
         diagnostic INTEGER NOT NULL, profit REAL, best REAL, reason TEXT, data TEXT NOT NULL,
         PRIMARY KEY (lane, run, key, since));""")
        # corrupt: SQL hovorí invalid/ended/reason, JSON hovorí active
        rec = _rec(state="active")
        blob = zlib.compress(json.dumps(rec).encode())
        con.execute("INSERT INTO opps VALUES ('A','r0','kA',90,100,100,'invalid','P',1,'d',1,1,'in',1,0,4,4,'SQL dôvod',?)", (blob,))
        con.execute("INSERT INTO runs VALUES ('r0', 90, NULL, 100, ?)",
                    (json.dumps({"id": "r0", "started": 90.0, "ended": None, "updated": 100.0}),))
        con.commit(); con.close()
        sca = ArbHistory(path, clock=_Clock(), producer="scanner")   # scanner prvý
        ep = sca.episodes(producer="inspector")["rows"][0]["episodes"][0]
        assert ep["state"] == "invalid" and ep["reason"] == "SQL dôvod"
        det = sca.episode(ep["id"])
        assert det["latest"]["state"] == "invalid" and det["latest"]["reason"] == "SQL dôvod"
        assert det["latest"]["invalid_at"] == 100.0
        sca.close()
        ins = ArbHistory(path, clock=_Clock(), producer="inspector") # inspector sweep ešte opraví runs
        assert ins.runs()[0]["ended"] == 100.0
        page = ins.page("A")
        assert page[0]["state"] == "invalid" and page[0]["reason"] == "SQL dôvod"
        ins.close()


def test_group_page_is_one_snapshot() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        reader = ArbHistory(path, clock=_Clock())
        writer = ArbHistory(path, clock=_Clock(), defer_recovery=True)
        try:
            writer.write([("A", "run1", _rec(last=100., profit=5.), META)])
            original = reader._group
            def reprice_then_fetch(*args, **kwargs):
                writer.write([("A", "run1", _rec(last=101., profit=1.), META)])
                return original(*args, **kwargs)
            from unittest.mock import patch
            with patch.object(reader, "_group", reprice_then_fetch):
                page = reader.episodes(min_profit=4.)
            assert page["total"] == 1 and page["rows"][0]["episode_count"] == 1
            assert page["rows"][0]["profit"] == 5.
            assert reader.episodes(min_profit=4.)["rows"] == []
        finally:
            writer.close()
            reader.close()


def run() -> None:
    test_reopen_repairs_json_state_in_opps_and_runs()
    test_producer_scoped_recovery_and_reopen_idempotent()
    test_episode_immutable_first_and_transitions_dedup()
    test_revalidation_transition_while_active()
    test_stable_group_across_lanes_keys_and_producers()
    test_group_key_complete_vs_fallback()
    test_no_pruning_legacy_import_once_and_producers_split()
    test_pagination_filters_and_legacy_apis()
    test_write_error_propagates_and_rolls_back_batch()
    test_record_producer_guard_and_disk_skip()
    test_active_filter_excludes_shadow_only_after_restart()
    test_detail_pagination_and_list_no_unbounded_snapshots()
    test_low_disk_visible_in_health_and_stats()
    test_end_kind_from_explicit_and_cause()
    test_end_kind_precedence_inheritance_and_coexistence()
    test_list_bounded_episodes_and_detail_keyset()
    test_timeout_kwarg_and_open_failure_raises()
    test_simultaneous_instances_migration_once()
    test_defer_recovery_and_batch_receipt()
    test_concurrent_alter_race_tolerated()
    test_group_episodes_paginates_all_25_without_duplicates()
    test_earlier_schema_opens_and_backfills_summaries()
    test_busy_recovery_retries_same_object_and_disk_pause_oserror()
    test_terminal_time_and_meaningful_kind()
    test_group_aggregates_sql_and_active_beyond_window()
    test_group_page_is_one_snapshot()
    test_best_profit_max_monotonic_and_since_adoption_aligns_opps()
    test_group_episodes_full_filters()
    test_price_swap_same_roi_is_meaningful_and_archived()
    test_price_swap_archived_middle_survives_close_reopen_old_db()
    test_publication_verified_tristate_and_transition_legs()
    test_publication_verified_historical_never_inferred_from_identity()
    test_archive_interrupted_not_rewritten_and_transitions_identity_backfill()
    test_archive_scanner_first_repairs_other_lane_blob_before_import()
    test_terminal_exists_exact_alias_and_rejections()
    print("inspector arb_history: OK")


if __name__ == "__main__":
    run()
