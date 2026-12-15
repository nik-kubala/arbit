"""Regresie pre poctivé koncové dôvody lane/scanner (2026-12-09).

Reálne prípady z terénu:
- #2652: „below_threshold“ bez priameho dôkazu o ROI/prahu — generický fallback.
- #2669: endpoint konštatoval „zápas zmizol“ z momentálneho pohľadu storu,
  čo nedokazuje stiahnutie upstreamom.
- #2645: „native_invalid“ je spoločný padací kód bez špecifikácie (cena? kontinuita? vek?).

Kontrakt: dôvod smie tvrdiť len to, čo kontrola skutočne pozorovala. Bez
vlastného dôkazu je dôvod generický („nemožno určiť“) s end_kind=ended.
Ceny/expirácia/identity-revokácie, ktoré kontrola skutočne našla, sa zachovávajú.
"""
from __future__ import annotations

import os
import tempfile
from types import SimpleNamespace

from ..ingestion.contract import Fixture, Market, Selection, Semantics, WINNER
from .arb import ArbSearch, _end_kind_for_cause
from .arb_history import _end_kind, ArbHistory
from .tests import START, _Clock, _hub


def _market(mid="1x2", price=2.2, **kw):
    return Market(mid, "Zapas 1X2",
                  (Selection(f"{mid}-1", "1", price, role="home"),
                   Selection(f"{mid}-X", "X", 3.0, role="draw"),
                   Selection(f"{mid}-2", "2", price, role="away")),
                  "1X2", semantics=Semantics(WINNER, 3), transport="demo", **kw)


def _fx(fid, markets, now, **kw):
    return Fixture(fid, f"{fid} Domaci – {fid} Hostia", "soccer", now, 300.0,
                   tuple(markets), sport="soccer", competition="Liga",
                   competition_id="liga", home=f"{fid} Domaci",
                   away=f"{fid} Hostia", start=START, **kw)


class _Stream:
    """Minimalny stand-in pre resolve.Stream pouzity v _terminal_reason."""
    def __init__(self, sid, available=True, why=()):
        self.id, self.available, self.why = sid, available, tuple(why)


class _Hub:
    def __init__(self, track=None, streams=None, families=None):
        self._track, self._streams = track or {}, streams or {}
        self._families = families or {}

    def streams(self, bookmaker, now):
        return list(self._streams.get(bookmaker, ()))

    def family(self, bookmaker):
        return {"family": self._families.get(bookmaker, bookmaker)}

    def track(self, key):
        return self._track.get(key)


def _track(fx, removed_at=None):
    return SimpleNamespace(fx=fx, removed_at=removed_at, removed_why=None)


def _opp(now, leg_price=2.2, *, live=False, max_age=300.0, book="BookA",
         source="prematch", fixture="f1", market="1x2", selection="1x2-1"):
    return {"live": live, "max_age": max_age, "legs": [{
        "bookmaker": book, "source": source, "fixture": fixture, "family": book,
        "market_id": market, "selection_id": selection, "price": leg_price}]}


def _search(hub):
    s = ArbSearch.__new__(ArbSearch)
    s.hub = hub
    return s


def _run_case(name, *, fx, now, expect_cause, leg_price=2.2, opp_live=False,
              track=None, streams=None, families=None, max_age=300.0):
    track = _track(fx) if track is None else track
    streams = streams if streams is not None else _host_streams()
    hub = _Hub({("BookA", "prematch", "f1"): track}, streams, families)
    search = _search(hub)
    opp = _opp(now, leg_price, live=opp_live, max_age=max_age)
    reason, cause = search._terminal_reason(opp, now)
    kind = _end_kind_for_cause(cause)
    # Produkcny konsument archivuje end_kind/end_cause z tohto povodu.
    stored_kind, stored_cause = _end_kind({"state": "invalid", "end_kind": kind,
                                           "end_cause": cause, "reason": reason})
    assert cause == expect_cause, (name, cause, reason)
    assert stored_cause == expect_cause, (name, stored_cause, stored_kind, reason)
    return reason, cause, kind, stored_kind


def _host_streams():
    return {"BookA": [_Stream("prematch", True)]}


def test_native_unavailable_maps_to_ended_not_rejected():
    # Oracle: arb.py ma vlastnu _END_* kopiu, consumer arb_history.native_unavailable
    # -> end_kind=ended, ale producer _end_kind_for_cause ho dava na rejected.
    assert _end_kind_for_cause("native_unavailable") == "ended"
    assert _end_kind({"state": "invalid", "end_cause": "native_unavailable"}) == ("ended", "native_unavailable")


def test_terminal_reason_2669_stream_gone_is_stream_unavailable():
    # #2669: noha BookA nie je v aktualnom pohlade - vieme len, ze stream nie je teraz dostupny.
    now = 1_000_000.0
    fx = _fx("f1", [_market()], now)
    reason, cause, kind, stored = _run_case(
        "stream-unavailable", fx=fx, now=now, expect_cause="stream_unavailable",
        streams={"BookA": [_Stream("prematch", False, ("stale",))]})
    assert "zmizol" not in reason and "stream" in reason, reason
    assert kind == "ended" and stored == "ended", (reason, cause, kind, stored)


def test_terminal_reason_2669_fixture_removed_is_fixture_not_observed():
    # Tracker hovori removed_at; dovod smie len popísat lokalne pozorovanie:
    # zapas uz nie je v aktualnej tracker ponuke (bez tvrdenia o upstream stiahnuti).
    now = 1_000_000.0
    fx = _fx("f1", [_market()], now)
    reason, cause, kind, stored = _run_case(
        "fixture-removed", fx=fx, now=now, expect_cause="fixture_not_observed",
        track=_track(fx, removed_at=now - 5))
    assert "zmizol z ponuky" not in reason, reason
    assert kind == "ended" and stored == "ended", (reason, cause, kind, stored)


def test_terminal_reason_2652_fallback_is_scan_absent_not_below_threshold():
    # #2652: vsetky kontrolovatelne stavy noh sedia (cena/status/age), ale opportunity
    # nie je v current. Stary fallback tvrdi ROI/priklad bez priameho merania.
    now = 1_000_000.0
    fx = _fx("f1", [_market()], now)
    reason, cause, kind, stored = _run_case(
        "fallback", fx=fx, now=now, expect_cause="scan_combination_absent")
    assert "marza pod minimom" not in reason and "pod minimom" not in reason, reason
    assert kind == "ended" and stored == "ended", (reason, cause, kind, stored)


def test_terminal_reason_price_change_is_genuinely_observed():
    # #2645 pozitvna kontrola: skutocne pozorvovana zmena ceny ostava priciny.
    now = 1_000_000.0
    fx = _fx("f1", [_market(price=2.5)], now)
    reason, cause, kind, stored = _run_case(
        "price", fx=fx, now=now, expect_cause="price_changed", leg_price=2.2)
    assert "2.2" in reason and "2.5" in reason, reason
    # Po aktivnej epizode je zmena ceny ended, nie rejected (rejected len veto pred publikaciou).
    assert kind == "ended" and stored == "ended", (reason, cause, kind, stored)
    assert _end_kind_for_cause("quote_price_changed") == "ended"


def test_revalidate_same_fixture_price_change_2645():
    # #2645 cez skutočne použitú cestu Lane.revalidate (nie len helper):
    # diagnostická príležitosť BookA:f1/BookB:f2, rovnaký zápas, cena BookA
    # sa medzi apply a revalidate zmenila 2.20 -> 2.50. native_valid vráti
    # False (bool agregát), detail dá _terminal_reason raz: price_changed/ended.
    from datetime import datetime, timezone

    from ..models import Event, Quote
    from . import confidence
    from .tests_blocked_capture import _check, _comp, _fake_record_factory, _inp, _make_lane

    clock = _Clock()
    now = clock.t
    _hub_, arb, lane = _make_lane(clock)
    _base_record = _fake_record_factory(clock)
    def _record_2645(sb_, live_, max_age_, now_, family_, rating_, diagnostic_):
        rec_ = _base_record(sb_, live_, max_age_, now_, family_, rating_, diagnostic_)
        for _leg in rec_["legs"]:
            if _leg["bookmaker"] == "BookA":
                _leg["market_id"], _leg["selection_id"] = "1x2", "1x2-1"
            else:
                _leg["market_id"], _leg["selection_id"] = "1x2", "1x2-2"
        return rec_
    arb._record = _record_2645
    arb._block_reason = lambda *a: None
    arb._verified_confidence = lambda sb: {"score": 100, "pairs": []}
    # Produkčný _terminal_reason ostáva (bez stubov): detail číta živý hub.
    start_dt = datetime.fromtimestamp(START, tz=timezone.utc)
    q_a = Quote("BookA", 2.20, updated=now, ref="f1", trace="prematch|1x2|1x2-1",
                continuity=("BookA", "prematch", "f1"))
    q_b = Quote("BookB", 2.20, updated=now, ref="f2", trace="prematch|1x2|1x2-2",
                continuity=("BookB", "prematch", "f2"))
    from ..ingestion import bridge as _bridge
    _fxa0 = _fx("f1", [_market()], now)
    _fxb0 = _fx("f2", [_market()], now)
    ev_a = _bridge.native_event(_fxa0, "BookA", "prematch")
    ev_b = _bridge.native_event(_fxb0, "BookB", "prematch")
    ev_a.markets = {"h2h": {"home": [q_a]}}
    ev_b.markets = {"h2h": {"away": [q_b]}}
    ev_a.members = ["BookA:f1", "BookB:f2"]
    ev_b.members = ["BookA:f1", "BookB:f2"]
    ev_a.orient = {"BookA:f1": "same"}
    ev_b.orient = {"BookB:f2": "same"}
    ev = Event("BookA:f1", "soccer", "Liga", "Domáci", "Hostia", start_dt,
               markets={"h2h": {"home": [q_a], "away": [q_b]}},
               members=["BookA:f1", "BookB:f2"],
               orient={"BookA:f1": "same", "BookB:f2": "same"})
    leg_a = SimpleNamespace(outcome="home", bookmaker="BookA", price=2.20, stake=45.45,
                            link=None, updated=now, quote=q_a)
    leg_b = SimpleNamespace(outcome="away", bookmaker="BookB", price=2.20, stake=45.45,
                            link=None, updated=now, quote=q_b)
    sb = SimpleNamespace(key="opp-2645", market="h2h", legs=[leg_a, leg_b], event=ev,
                         profit_pct=5.0, total_stake=90.90, identity_verified=False,
                         identity_valid_until=None, settlement="verified",
                         klass="provisional")
    rating = {"score": 100, "pairs": []}
    native = {"BookA:f1": ev_a, "BookB:f2": ev_b}
    stamp_rows = [("BookA", "prematch", _fx("f1", [_market()], now)),
                  ("BookB", "prematch", _fx("f2", [_market()], now))]
    stamp_idx = confidence.stamp_index(confidence.stamp(stamp_rows))
    chk = _check(now)
    chk._stamps = {False: stamp_idx, True: {}}
    comp = _comp([(sb, False, 300.0, (rating, native))])
    comp.observed = {False}
    _hub_.current_fixture = lambda bk, src, fid, n, *, market_id=None: (
        (_fxa0 if bk == "BookA" else _fxb0), None,
        (bk, src, fid))
    _inp_now = _inp(now)
    _inp_now.observed = {False: confidence.stamp(stamp_rows), True: frozenset()}
    lane.apply(comp, _inp_now, chk)
    assert sb.key in lane._active and lane.opps[sb.key]["state"] == "active", lane.opps.get(sb.key)
    # Stamp zhoda: obe strany rovnaké hlavičky (zmena ceny nie je zmena pečiatky).
    stamps = {False: stamp_idx, True: stamp_idx}
    lane._diagnostic_stamps = {False: stamps[False]}
    lane._diagnostic_family = _family()
    lane._diagnostic_revision = 1
    lane.last_run = now
    # Aktuálny pohľad: rovnaký zápas BookA, cena už 2.50 (detail upstream).
    fx_a_new = _fx("f1", [_market(price=2.50)], now)
    fx_b_same = _fx("f2", [_market()], now)
    token = ("BookA", "prematch", "f1")
    hub = arb.hub
    hub.streams = lambda bk, n=None, **kw: [_Stream("prematch", True)]  # noqa: ARG005
    hub.family = lambda bk: {"family": bk}
    hub.track = lambda key: SimpleNamespace(
        fx=fx_a_new if key == ("BookA", "prematch", "f1") else fx_b_same,
        removed_at=None, removed_why=None)
    hub.current_fixture = lambda bk, src, fid, n, *, market_id=None: (
        (fx_a_new if bk == "BookA" else fx_b_same), None, token) \
        if bk == "BookA" else ((fx_b_same), None, ("BookB", "prematch", "f2"))
    arb.hub = hub
    changes = lane.revalidate(now, SimpleNamespace(revision=1), _family(),
                              lambda: stamps)
    assert len(changes) == 1, changes
    row = changes[0]
    assert row["state"] == "invalid" and row["end_cause"] == "price_changed", row
    assert row["end_kind"] == "ended", row
    assert "2.2" in row["reason"] and "2.5" in row["reason"], row["reason"]
    assert row.get("identity_verified") is False, row  # diagnostická nikdy overená nebola


def _family():
    return {"BookA": "BookA", "BookB": "BookB"}


def test_terminal_reason_unconfirmed_market_has_no_confirmation_not_expired():
    # Explicitne neovereny trh (confirmed_at=None + confirmed_by_fixture=False):
    # stary kod by spadol alebo vydal expiracny dovod. Dokaz o expiracii neexistuje.
    now = 1_000_000.0
    fx = _fx("f1", [_market(confirmed_at=None, extra={"confirmed_by_fixture": False})], now - 10_000)
    reason, cause, kind, stored = _run_case(
        "unconfirmed", fx=fx, now=now, expect_cause="confirmation_time_unavailable")
    assert "expiroval" not in reason, reason
    assert kind == "ended" and stored == "ended", (reason, cause, kind, stored)


def test_terminal_reason_missing_confirmed_at_has_no_confirmation_not_expired():
    now = 1_000_000.0
    fx = _fx("f1", [_market(confirmed_at=None)], now - 10_000)
    fx = SimpleNamespace(**{**fx.__dict__}) if False else fx
    # Fixture bez finite confirmed_at: nesmieme tvrdit expiraciu.
    bad = _fx("f1", [_market(confirmed_at=None)], float("nan"))
    reason, cause, kind, stored = _run_case(
        "missing-confirmed", fx=bad, now=now, expect_cause="confirmation_time_unavailable")
    assert "expiroval" not in reason, reason
    assert kind == "ended" and stored == "ended", (reason, cause, kind, stored)


def test_terminal_reason_genuine_expiry_preserved():
    now = 1_000_000.0
    fx = _fx("f1", [_market()], now - 1000)
    reason, cause, kind, stored = _run_case(
        "expiry", fx=fx, now=now, expect_cause="quote_stale")
    assert "expiroval" in reason or "starší" in reason, reason
    assert kind == "expired" and stored == "expired", (reason, cause, kind, stored)


def test_revalidate_started_preserves_exact_code_expired():
    # EpisodeReview: `code if '_' in str(code) else 'blocked'` stratil kod
    # `started` z validatora -> ended. Exaktny kod ostava pricinu a mapuje sa
    # na expired; ludsky detail je len popis, nikdy nahrada kodu.
    from .tests_blocked_capture import _check, _comp, _fake_record_factory, _inp, _make_lane, _sb

    clock = _Clock()
    now = clock.t
    _hub_, arb, lane = _make_lane(clock)
    arb._record = _fake_record_factory(clock)
    arb._block_reason = lambda *a: "started"
    arb._verified_confidence = lambda sb: {"score": 100, "pairs": []}
    sb = _sb(clock)
    sb.key = "opp-started"
    lane.apply(_comp([(sb, False, 300.0, None)]), _inp(now), _check(now))
    # apply blocked vetva je samostatna (preliminary); aktivny riadok pre
    # revalidate vlozime priamo cez lane.opps/_active zdielanou cestou:
    arb._block_reason = lambda *a: None
    lane.apply(_comp([(sb, False, 300.0, None)]), _inp(now), _check(now))
    assert lane.opps[sb.key]["state"] == "active", lane.opps.get(sb.key)
    arb._block_reason = lambda *a: "started"
    changes = lane.revalidate(now, SimpleNamespace(revision=1), _family(), lambda: {})
    assert len(changes) == 1, changes
    row = changes[0]
    assert row["end_cause"] == "started", row
    assert row["end_kind"] == "expired", row
    assert row["reason"] == "zápas sa začal", row["reason"]


def test_block_reason_uses_stable_causes_not_slovak():
    # _block_reason je zdrojom end_cause pre blocked zaznamy; slovensky text
    # sposobi, ze consumer ho zaradi ako ended (ziadny strojovy signal).
    from .arb import ArbSearch as _AS

    clock = _Clock()
    from .devsource import DevSource
    hub, _ep = _hub(clock, DevSource(clock=clock))
    search = _AS.__new__(_AS)
    search.hub = hub
    sb = SimpleNamespace(legs=[SimpleNamespace(bookmaker="BookA")],
                         event=SimpleNamespace(live=False, identity_proof=SimpleNamespace(native={}, instance="x")))
    why = search._block_reason(sb, SimpleNamespace(), clock.t, 300.0,
                               {"BookA": "WRONG"})
    assert why == "family_changed", why
    # S korektnou rodinou nesmie _block_reason vratit slovensku vetu; bez
    # pristupu ku validate/cohort moze vratit len stabilny kod alebo None.
    why2 = search._block_reason(sb, SimpleNamespace(), clock.t, 300.0,
                                {"BookA": hub.family("BookA")["family"]})
    assert why2 is None or (" " not in str(why2) and "_" in str(why2)), why2


def test_episode_boundary_identity_and_best_profit_not_leaked():
    # Oracle: Lane kopiruje best_profit/changes/first_seen z predchadzajucej
    # uzavretej epizódy na novy aktivny zaznam; identity_verified=False sa
    # zapisuje vynucene pri kazdom ukonceni. Pri cross-boundary (#2669-style)
    # rediscovery nesmie nova epizoda zdedit ekonomiku starej.
    from .tests_blocked_capture import _check, _comp, _fake_record_factory, _inp, _make_lane, _sb

    clock = _Clock()
    _hub_, arb, lane = _make_lane(clock)
    arb._record = _fake_record_factory(clock)
    arb._block_reason = lambda *a: None
    arb._verified_confidence = lambda sb: {"score": 100, "pairs": []}
    arb._terminal_reason = lambda o, n: ("gone: unknown", "unknown")
    sb = _sb(clock)
    sb.key = "opp-boundary"
    lane.apply(_comp([(sb, False, 300.0, None)]), _inp(clock.t), _check(clock.t))
    first = lane.opps["opp-boundary"]
    assert first["identity_verified"] is True and first["best_profit"] == 5.0
    clock.t += 100
    sb.profit_pct = 9.0
    lane.apply(_comp([(sb, False, 300.0, None)]), _inp(clock.t), _check(clock.t))
    assert lane.opps["opp-boundary"]["best_profit"] == 9.0
    clock.t += 100
    lane.apply(_comp([]), _inp(clock.t), _check(clock.t))
    assert lane.opps["opp-boundary"]["state"] == "invalid"
    # Terminálny riadok zachováva overenú identitu, ktorej platnosť sme mali.
    assert lane.opps["opp-boundary"]["identity_verified"] is True
    clock.t += 100
    sb.profit_pct = 3.0
    lane.apply(_comp([(sb, False, 300.0, None)]), _inp(clock.t), _check(clock.t))
    second = lane.opps["opp-boundary"]
    assert second["state"] == "active"
    assert second["best_profit"] == 3.0, second
    assert second["first_seen"] == clock.t and second["active_since"] == clock.t, second
    assert second.get("changes", 0) == 0, second


def test_scanner_terminal_decisions_distinguish_final_vs_detected():
    # Scanner producer: kandidát chýbajúci až vo finálnom rozhodnutí čaká na overenie
    # (aktívny, nikdy akčný/publikačne overený); chýbajúci už v detekcii = ended.
    # Dôvody nemajú tvrdiť expiráciu ani ROI.
    from ..scanner_arb_history import HistorySink, ScannerHistory
    from ..tests_scanner_arb_history import _arc_sb
    from ..models import Event
    from datetime import datetime, timezone

    ev = Event("f:1", "soccer", "L", "A", "B", datetime.now(timezone.utc))
    sb = _arc_sb(ev, verified=True)
    with tempfile.TemporaryDirectory() as d:
        sink = HistorySink(os.path.join(d, "h.sqlite3"), os.path.join(d, "spool.sqlite3"), "run1",
                           min_free_mb=0)
        try:
            hist = ArbHistory(os.path.join(d, "h.sqlite3"), producer="scanner")
            rec = ScannerHistory(hist)
            rec.detected(False, [sb], [], 100.0)
            rec.decided(False, [], [], 101.0)
            snap = hist.episodes(producer="scanner")["rows"][0]["episodes"][0]
            latest = hist.episode(snap["id"])["latest"]
            assert latest["state"] == "active" and latest.get("actionable") is False, latest
            assert latest.get("publication_verified") is False, latest
            rec.detected(False, [], [], 102.0)
            latest = hist.episode(snap["id"])["latest"]
            assert latest["state"] == "invalid" and latest.get("end_kind") == "ended", latest
            assert "expiroval" not in str(latest.get("reason") or ""), latest
            assert "marža" not in str(latest.get("reason") or "") and "pod minimom" not in str(latest.get("reason") or ""), latest
            hist.close()
        finally:
            sink.close(force=True)


def test_terminal_reason_prematch_started_before_live_flip():
    from dataclasses import replace as _replace
    now = 1_000_000.0
    for start in (now - 5, now):
        fx = _replace(_fx("f1", [_market()], now), start=start)
        reason, cause, kind, stored = _run_case(
            f"started-{start}", fx=fx, now=now, expect_cause="started")
        assert "začal" in reason, reason
        assert kind == "expired" and stored == "expired", (reason, cause, kind, stored)


def run() -> None:
    test_native_unavailable_maps_to_ended_not_rejected()
    test_terminal_reason_2669_stream_gone_is_stream_unavailable()
    test_terminal_reason_2669_fixture_removed_is_fixture_not_observed()
    test_terminal_reason_2652_fallback_is_scan_absent_not_below_threshold()
    test_terminal_reason_prematch_started_before_live_flip()
    test_terminal_reason_price_change_is_genuinely_observed()
    test_revalidate_same_fixture_price_change_2645()
    test_terminal_reason_unconfirmed_market_has_no_confirmation_not_expired()
    test_terminal_reason_missing_confirmed_at_has_no_confirmation_not_expired()
    test_terminal_reason_genuine_expiry_preserved()
    test_revalidate_started_preserves_exact_code_expired()
    test_block_reason_uses_stable_causes_not_slovak()
    test_episode_boundary_identity_and_best_profit_not_leaked()
    test_scanner_terminal_decisions_distinguish_final_vs_detected()
    print("inspector lifecycle-reason tests: OK")


if __name__ == "__main__":
    run()
