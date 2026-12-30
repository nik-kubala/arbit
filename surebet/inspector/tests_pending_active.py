"""Aktívna záložka: kandidáti Scannera čakajúci na overenie Inspectorom (`ArbSearch._pending`)
a oddelenie Histórie (`episodes(state="terminated")`) od práve aktívnych skupín."""
from __future__ import annotations

import tempfile
import threading
from contextlib import closing, contextmanager, nullcontext
from types import SimpleNamespace as NS

from .arb import ArbSearch
from .arb_history import ArbHistory, group_key
from .tests_arb_history import META, _Clock, _db, _rec

T = 1_700_000_000.0


class _Hub:
    """Minimálny hub: prúd `prematch` pre každú stávkovku, trackované zápasy z nôh _rec()."""

    def __init__(self, legs):
        self.available = {l["bookmaker"]: True for l in legs}
        self.tracks, self.unknown, self.not_authority = {}, set(), set()
        for l in legs:
            sel = NS(id=l["selection_id"], status="open", offered=True, price=l["price"])
            m = NS(id=l["market_id"], status="open", confirmed_at=T - 10, max_age=300.0, selections=[sel])
            fx = NS(live=False, confirmed_at=T - 10, max_age=300.0, markets=[m])
            self.tracks[(l["bookmaker"], l["source"], l["fixture"])] = NS(removed_at=None, fx=fx)

    def snapshot(self, now):
        return nullcontext()

    def streams(self, bk, now):
        return [NS(id="prematch", available=self.available.get(bk, False))]

    def family(self, bk):
        return {"family": None if bk in self.unknown else bk}

    def track(self, key):
        return self.tracks.get(key)

    def current_fixture(self, bk, source, fixture, now, *, market_id=None):
        t = self.tracks.get((bk, source, fixture))
        return None if t is None or (bk, fixture) in self.not_authority else (t.fx, now + 60, "tok")

    def sel(self, bk, fixture):
        return next(t.fx.markets[0] for k, t in self.tracks.items() if k[0] == bk and k[2] == fixture)


def _search(hist, hub):
    s = NS(history=hist, hub=hub, _clock=lambda: T, running=False,
           _lock=threading.Lock(), lanes={"A": NS(opps={})})
    s._leg_terminal = lambda opp, now: ArbSearch._leg_terminal(s, opp, now)
    s._pending_rows = lambda now, known=None: ArbSearch._pending_rows(s, now, known)
    s._pending = lambda now, opps, rows: ArbSearch._pending(s, now, opps, rows)
    return s


def _pending(s, lane_opps=()):
    return ArbSearch._pending(s, T, list(lane_opps))


def _scan(h, **kw):
    kw.setdefault("since", T - 60)
    kw.setdefault("last", T - 5)
    h.record("scanner", "scanner", "scan1", _rec(key=kw.pop("key", "ver:s1"), **kw), META)


def _setup(tmp):
    path = _db(tmp)
    clock = _Clock(T)
    return ArbHistory(path, clock=clock, producer="scanner"), ArbHistory(path, clock=clock, producer="inspector")


def test_pending_reads_candidates_and_inspector_groups_in_one_statement():
    with tempfile.TemporaryDirectory() as tmp:
        sca, ins = _setup(tmp)
        with closing(sca), closing(ins):
            s = _search(ins, _Hub(_rec()["legs"]))
            snapshot = ins._read_snapshot
            statements = []

            @contextmanager
            def traced_snapshot():
                with snapshot() as con:
                    con.set_trace_callback(statements.append)
                    try:
                        yield con
                    finally:
                        con.set_trace_callback(None)

            ins._read_snapshot = traced_snapshot

            def check(keys):
                statements.clear()
                assert [p["key"] for p in _pending(s)] == keys
                assert len(statements) == 1

            check([])
            _scan(sca, since=T - 900, last=T - 301)
            check([])                                     # po TTL
            _scan(sca)
            check(["ver:s1"])
            ins.record("inspector", "A", "run1", _rec(key="ver:a1", state="invalid", last=T - 3), META)
            check([])                                     # zamietnutie pozná iba história
            _scan(sca, state="invalid", end_kind="rejected", last=T - 2)
            check([])                                     # Scanner epizódu ukončil


def test_pending_read_failure_warns_and_hides_candidate():
    import sqlite3
    from unittest import TestCase
    from unittest.mock import patch

    with tempfile.TemporaryDirectory() as tmp:
        sca, ins = _setup(tmp)
        with closing(sca), closing(ins):
            _scan(sca)
            s = _search(ins, _Hub(_rec()["legs"]))
            with patch.object(ins, "active_records", side_effect=sqlite3.OperationalError("read failed")):
                with TestCase().assertLogs("surebet.inspector", level="WARNING"):
                    assert _pending(s) == []
            assert len(_pending(s)) == 1


def test_pending_under_state_lock_only_uses_preloaded_rows():
    with tempfile.TemporaryDirectory() as tmp:
        sca, ins = _setup(tmp)
        with closing(sca), closing(ins):
            _scan(sca)
            s = _search(ins, _Hub(_rec()["legs"]))
            lock, snapshot, reads = s._lock, ins._read_snapshot, []

            class CheckedLock:
                locked = lock.locked

                def __enter__(self):
                    assert lock.acquire(blocking=False), "pending re-entered the state lock"

                def __exit__(self, *exc):
                    lock.release()

            @contextmanager
            def observed_snapshot():
                reads.append(lock.locked())
                with snapshot() as con:
                    yield con

            s._lock = CheckedLock()
            ins._read_snapshot = observed_snapshot
            loaded = s._pending_rows(T, set())
            with s._lock:
                assert [p["key"] for p in ArbSearch._pending(s, T, [], loaded)] == ["ver:s1"]
                assert ArbSearch._pending(s, T, [], None) == []
                assert ArbSearch._pending(s, T, [_rec()], None) == []
            assert reads == [False]
            assert [p["key"] for p in ArbSearch.pending_view(s)["pending"]] == ["ver:s1"]
            assert reads == [False, False]


def test_active_unverified_candidate_is_pending_not_actionable():
    with tempfile.TemporaryDirectory() as tmp:
        sca, ins = _setup(tmp)
        _scan(sca)
        rec = _rec()
        out = _pending(_search(ins, _Hub(rec["legs"])))
        assert len(out) == 1, out
        p = out[0]
        assert p["verification"] == "pending" and p["actionable"] is False and p["producer"] == "scanner"
        assert p["group_key"] == group_key(rec) and p["profit"] == 4.0
        assert p["event"]["home"] == "Alfa" and [l["price"] for l in p["legs"]] == [2.0, 2.1]
        assert all(l["confirmed_at"] == T - 10 for l in p["legs"])
        assert "stake" not in p["legs"][0]               # žiadne vklady – nie je to akčná arbitráž
        # historické príznaky záznamu nesmú čakajúceho povýšiť na overený/akčný
        flagged = {**rec, "actionable": True, "publication_verified": True, "identity_verified": True,
                   "settlement": "verified", "state": "active"}
        q = ArbSearch._pending(_search(ins, _Hub(rec["legs"])), T, [],
                               ([{"rec": flagged, "group_key": "gx", "episode_id": 9, "since": T, "last_seen": T}], set()))
        assert len(q) == 1 and q[0]["actionable"] is False and q[0]["verification"] == "pending"
        assert q[0]["publication_verified"] is False
        sca.close(); ins.close()


def test_pending_view_is_read_only():
    with tempfile.TemporaryDirectory() as tmp:
        sca, ins = _setup(tmp)
        _scan(sca)
        hub = _Hub(_rec()["legs"])

        def boom(*a, **k):
            raise AssertionError("pending_view nesmie revalidovať")
        s = _search(ins, hub)
        s.lanes["A"].revalidate = boom
        v = ArbSearch.pending_view(s)
        assert v["now"] == T and len(v["pending"]) == 1 and v["pending"][0]["actionable"] is False
        sca.close(); ins.close()


def test_transition_to_verified_and_inspector_rejection_hide_pending():
    with tempfile.TemporaryDirectory() as tmp:
        sca, ins = _setup(tmp)
        _scan(sca)
        s = _search(ins, _Hub(_rec()["legs"]))
        verified = _rec(key="ver:a1")                    # Inspector lane A pozná rovnaké nohy
        assert _pending(s, [verified]) == []             # overená sekcia, nie duplicitne
        assert _pending(s, [_rec(key="ver:a1", state="invalid")]) == []   # Inspector zamietol
        assert len(_pending(s)) == 1                     # Inspector ju zabudol → znovu čaká
        sca.close(); ins.close()


def test_inspector_history_unknown_family_and_lost_authority_hide_pending():
    with tempfile.TemporaryDirectory() as tmp:
        sca, ins = _setup(tmp)
        _scan(sca)
        legs = _rec()["legs"]
        hub = _Hub(legs)
        s = _search(ins, hub)
        assert len(_pending(s)) == 1
        hub.unknown.add(legs[0]["bookmaker"])            # neznáma rodina → Lane A by ju vyradila
        assert _pending(s) == []
        hub.unknown.clear()
        hub.not_authority.add((legs[1]["bookmaker"], legs[1]["fixture"]))   # prúd už nie je autorita trhu
        assert _pending(s) == []
        hub.not_authority.clear()
        # Inspector skupinu zamietol a RAM ju už orezala: história ju stále pozná → nie čakajúca
        ins.record("inspector", "A", "run1", _rec(key="ver:a1", state="invalid", last=T - 30), META)
        assert _pending(s) == []
        # riadok bez stávkovky v nohe nesmie zhodiť /api/arb
        bad = _rec(key="ver:s2")
        bad["legs"][0].pop("bookmaker")
        assert ArbSearch._pending(s, T, [], ([{"rec": bad, "group_key": "g", "episode_id": 1,
                                               "since": T, "last_seen": T}], set())) == []
        sca.close(); ins.close()


def test_rejected_or_ended_scanner_candidate_not_pending():
    with tempfile.TemporaryDirectory() as tmp:
        sca, ins = _setup(tmp)
        _scan(sca)
        _scan(sca, state="invalid", end_kind="rejected", last=T - 2)
        assert _pending(_search(ins, _Hub(_rec()["legs"]))) == []
        sca.close(); ins.close()


def test_expired_candidate_and_stale_or_changed_legs():
    with tempfile.TemporaryDirectory() as tmp:
        sca, ins = _setup(tmp)
        _scan(sca, since=T - 900, last=T - 301)          # Scanner ho > TTL nepotvrdil (napr. spadol)
        hub = _Hub(_rec()["legs"])
        assert _pending(_search(ins, hub)) == []
        _scan(sca, last=T - 5)
        assert len(_pending(_search(ins, hub))) == 1
        hub.sel("Tipos", "f2").confirmed_at = T - 400    # trh po TTL
        assert _pending(_search(ins, hub)) == []
        hub.sel("Tipos", "f2").confirmed_at = T - 10
        hub.sel("Tipos", "f2").selections[0].price = 1.9   # kurz sa zmenil
        assert _pending(_search(ins, hub)) == []
        sca.close(); ins.close()


def test_source_interruption_hides_then_recovers_without_terminal_record():
    with tempfile.TemporaryDirectory() as tmp:
        sca, ins = _setup(tmp)
        _scan(sca)
        hub = _Hub(_rec()["legs"])
        s = _search(ins, hub)
        eid = _pending(s)[0]["episode_id"]
        hub.available["Tipos"] = False
        assert _pending(s) == []                          # výpadok: nezobrazuj ako aktuálne
        assert ins.episodes(state="terminated")["total"] == 0   # ale ani nevznikol historický koniec
        assert ins.episodes(state="active")["total"] == 1
        hub.available["Tipos"] = True
        assert [p["episode_id"] for p in _pending(s)] == [eid]  # tá istá epizóda
        sca.close(); ins.close()


def test_duplicate_discovery_one_card_per_group():
    with tempfile.TemporaryDirectory() as tmp:
        sca, ins = _setup(tmp)
        _scan(sca, key="ver:s1", last=T - 20)
        _scan(sca, key="ev:x|1x2|legs", last=T - 5)       # iný kľúč, rovnaké nohy
        out = _pending(_search(ins, _Hub(_rec()["legs"])))
        assert len(out) == 1 and out[0]["key"] == "ev:x|1x2|legs"   # najnovší zápis
        sca.close(); ins.close()


def test_live_candidate_excluded():
    with tempfile.TemporaryDirectory() as tmp:
        sca, ins = _setup(tmp)
        _scan(sca, live=True)
        assert _pending(_search(ins, _Hub(_rec()["legs"]))) == []
        sca.close(); ins.close()


def _legs(i):
    return [{"bookmaker": "FortunaSK", "source": "prematch", "outcome": "home", "fixture": f"f{i}",
             "market_id": f"m{i}", "selection_id": f"s{i}", "price": 2.0, "stake": 50.0},
            {"bookmaker": "Tipos", "source": "prematch", "outcome": "away", "fixture": f"g{i}",
             "market_id": f"n{i}", "selection_id": f"t{i}", "price": 2.1, "stake": 47.6}]


def test_pending_excludes_known_groups_before_limit():
    with tempfile.TemporaryDirectory() as tmp:
        sca, ins = _setup(tmp)
        with closing(sca), closing(ins):
            candidates = [_rec(key=f"s{i}", legs=_legs(i), since=T - 250, last=T - 1 - i)
                          for i in range(201)]
            assert sca.write([("scanner", "scan1", rec, META) for rec in candidates])
            s = _search(ins, _Hub([leg for rec in candidates for leg in rec["legs"]]))
            assert [p["key"] for p in _pending(s)] == [f"s{i}" for i in range(200)]
            # Rejections in either lane count at the TTL boundary, but expire just outside it.
            assert ins.write([("A" if i % 2 else "B", "run1",
                               _rec(key=f"i{i}", legs=_legs(i), state="invalid",
                                    since=T - 400, last=T - (300 if i < 200 else 301)), META)
                              for i in range(201)])
            ins._con.execute("ANALYZE")
            assert [p["key"] for p in _pending(s)] == ["s200"]
            assert _pending(s, [candidates[-1]]) == []


def test_pending_repeated_known_group_cannot_hide_older_candidate():
    with tempfile.TemporaryDirectory() as tmp:
        sca, ins = _setup(tmp)
        with closing(sca), closing(ins):
            assert sca.write([("scanner", "scan1", _rec(key=f"s{i}", legs=_legs(0), last=T - 1), META)
                              for i in range(200)])
            _scan(sca, key="older", legs=_legs(1), last=T - 30)
            s = _search(ins, _Hub(_legs(0) + _legs(1)))
            known = _rec(key="known", legs=_legs(0), last=T - 1)
            assert [p["key"] for p in _pending(s, [known])] == ["older"]
            s.lanes["A"].opps["known"] = known
            assert [p["key"] for p in ArbSearch.pending_view(s)["pending"]] == ["older"]
            s.lanes["A"].opps.clear()
            assert ins.write([("A", "run1", known, META)])
            assert [p["key"] for p in ArbSearch.pending_view(s)["pending"]] == ["older"]


def test_history_terminated_separates_active_and_paginates():
    with tempfile.TemporaryDirectory() as tmp:
        sca, ins = _setup(tmp)
        for i in range(4):                                # 4 ukončené skupiny Inspectora
            ins.write([("A", "run1", _rec(key=f"ver:k{i}", legs=_legs(i), since=100.0 + i, last=100.0 + i,
                                          profit=3.0 + i), META)])
            ins.write([("A", "run1", _rec(key=f"ver:k{i}", legs=_legs(i), since=100.0 + i, last=150.0 + i,
                                          profit=3.0 + i, state="invalid", end_kind="expired"), META)])
        _scan(sca, legs=_legs(9))                         # práve aktívny kandidát Scannera
        ins.write([("A", "run1", _rec(key="ver:k0", legs=_legs(0), since=200.0, last=200.0), META)])  # k0 znovu aktívna
        assert ins.episodes()["total"] == 5
        term = ins.episodes(state="terminated", limit=2)
        assert term["total"] == 3 and len(term["rows"]) == 2 and term["next_cursor"]
        rest = ins.episodes(state="terminated", limit=2, cursor=term["next_cursor"])
        keys = [g["group_key"] for g in term["rows"] + rest["rows"]]
        assert sorted(keys) == sorted(group_key(_rec(legs=_legs(i))) for i in (1, 2, 3)) and rest["next_cursor"] is None
        assert ins.episodes(state="terminated", min_profit=5.5)["total"] == 1     # filter + stav spolu
        assert ins.episodes(state="active")["total"] == 2
        _scan(sca, legs=_legs(9), state="invalid", end_kind="expired", last=T - 1)   # skutočný koniec
        assert ins.episodes(state="terminated")["total"] == 4
        sca.close(); ins.close()


def test_started_prematch_fixture_excluded_from_pending():
    with tempfile.TemporaryDirectory() as tmp:
        sca, ins = _setup(tmp)
        _scan(sca)
        legs = _rec()["legs"]
        hub = _Hub(legs)
        s = _search(ins, hub)
        hub.tracks[(legs[0]["bookmaker"], legs[0]["source"], legs[0]["fixture"])].fx.start = T + 60
        assert len(_pending(s)) == 1
        hub.tracks[(legs[0]["bookmaker"], legs[0]["source"], legs[0]["fixture"])].fx.start = T - 5
        assert _pending(s) == []
        hub.tracks[(legs[0]["bookmaker"], legs[0]["source"], legs[0]["fixture"])].fx.start = T
        assert _pending(s) == []
        sca.close(); ins.close()


def run() -> None:
    test_pending_reads_candidates_and_inspector_groups_in_one_statement()
    test_pending_read_failure_warns_and_hides_candidate()
    test_pending_under_state_lock_only_uses_preloaded_rows()
    test_active_unverified_candidate_is_pending_not_actionable()
    test_pending_view_is_read_only()
    test_transition_to_verified_and_inspector_rejection_hide_pending()
    test_inspector_history_unknown_family_and_lost_authority_hide_pending()
    test_rejected_or_ended_scanner_candidate_not_pending()
    test_expired_candidate_and_stale_or_changed_legs()
    test_source_interruption_hides_then_recovers_without_terminal_record()
    test_duplicate_discovery_one_card_per_group()
    test_pending_excludes_known_groups_before_limit()
    test_pending_repeated_known_group_cannot_hide_older_candidate()
    test_live_candidate_excluded()
    test_started_prematch_fixture_excluded_from_pending()
    test_history_terminated_separates_active_and_paginates()
    print("inspector pending-active: OK")


if __name__ == "__main__":
    run()
