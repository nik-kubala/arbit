"""End-to-end remote STATUS_NOT_FOUND: authoritative removal must reach the Scanner store.

A remote refresh verdict of `not_found` (requested market/selection/fixture proven
absent from a fresh capture) is not an error: the producer's delta carrying the
removal must be pumped into the local store by Runner.refresh, exactly like the
local branch (runtime._perform) already does. Error-like verdicts
(error/cooldown/source_unavailable/timeout/unsupported) must NOT pump, so an
incomplete/partial source is never deleted by assumption.
"""
from __future__ import annotations

import time

from . import bridge, refresh, runtime, store, wire
from .adapter import BatchBuilder, BookmakerInfo, Item
from .contract import MATCH, OPEN, REGULATION, WINNER, Health, Market, Selection, Semantics


def _sel(sid: str, price: float) -> Selection:
    return Selection(id=sid, name=sid, price=price, role="home" if sid == "s1" else "away", extra={})


def _market(mid: str, at: float, price: float = 2.0) -> Market:
    return Market(
        id=mid, name="1X2", type_id="1x2",
        semantics=Semantics(WINNER, 3, MATCH, REGULATION),
        selections=(_sel("s1", price), _sel("s2", 3.5)),
        confirmed_at=at, observed_at=at, max_age=600.0, extra={},
    )


def _fx(fid: str, at: float, markets: tuple[Market, ...]) -> wire_fixture:  # type: ignore[name-defined]
    from .contract import Fixture
    return Fixture(
        id=fid, name="Team A - Team B", sport_raw="football", sport="soccer",
        home="Team A", away="Team B", start=at + 7200.0, confirmed_at=at,
        max_age=600.0, markets=markets, complete=True, observed_at=at, extra={},
    )


class _Producer:
    """Remote-side producer state served over wire.serve; refresh verdict is scripted per test."""

    info = BookmakerInfo("fake", "FakeBook", "fake", "https://fake.example", prematch=True, live=False)

    def __init__(self, fixtures: dict[str, object]):
        self.fixtures = fixtures            # fid -> Fixture (current truth at the producer)
        self.builder = BatchBuilder("FakeBook", "prematch")
        self.verdict: str = refresh.STATUS_NOT_FOUND
        self.verdict_error: str | None = "requested_market_missing"

    def collect(self):
        items = [Item.of(fx) for fx in self.fixtures.values()]
        return [self.builder.build(items, Health(True, "ok", ttl=600.0))]

    def refresh_cb(self, req: refresh.RefreshRequest) -> refresh.RefreshResult:
        fx = self.fixtures.get(req.fixture_id)
        markets, ok_m, ok_s = refresh.extract_market_confirmations(
            fx, market_ids=req.market_ids, selection_ids=req.selection_ids) if fx else ({}, False, False)
        status = self.verdict
        if status == refresh.STATUS_REFRESHED and (not ok_m or not ok_s):
            status = refresh.STATUS_NOT_FOUND
        return refresh.RefreshResult(
            request_id=req.request_id, candidate_id=req.candidate_id,
            bookmaker=req.bookmaker, fixture_id=req.fixture_id, status=status,
            source_state="HEALTHY", fixture_confirmed_at=fx.confirmed_at if fx else None,
            markets=markets, matched_requested_markets=ok_m,
            matched_requested_selections=ok_s,
            error=None if status == refresh.STATUS_REFRESHED else self.verdict_error,
        )


def _ids(st: store.OddsStore, now: float) -> set[str]:
    return {fx.id for v in st.sources("FakeBook", now) for fx in v.fixtures}


def _market_ids(st: store.OddsStore, fid: str, now: float) -> set[str]:
    for v in st.sources("FakeBook", now):
        for fx in v.fixtures:
            if fx.id == fid:
                return {m.id for m in fx.markets}
    return set()


def run() -> None:
    now = time.time()
    fx1 = _fx("fx1", now - 120.0, (_market("m1", now - 120.0), _market("m2", now - 120.0, 1.9)))
    fx2 = _fx("fx2", now - 120.0, (_market("m1", now - 120.0),))
    prod = _Producer({"fx1": fx1, "fx2": fx2})

    prod_store = store.OddsStore()
    for b in prod.collect():
        assert prod_store.apply(b).status == store.APPLIED
    srv = wire.serve(prod_store, "127.0.0.1", 0, token="secret", refresh=prod.refresh_cb)
    port = srv.server_address[1]
    try:
        remote = wire.RemoteAdapter(prod.info, f"http://127.0.0.1:{port}", token="secret")
        scan_store = store.OddsStore(clock=lambda: now)
        runner = runtime.Runner(remote, scan_store)
        runner.pump()
        assert _ids(scan_store, now) == {"fx1", "fx2"}, _ids(scan_store, now)
        assert _market_ids(scan_store, "fx1", now) == {"m1", "m2"}

        # 1) not_found (requested market proven absent) + producer delta without m2:
        # the removal MUST land in the Scanner store via Runner.refresh alone (no extra pump).
        prod.fixtures["fx1"] = _fx("fx1", now - 60.0, (_market("m1", now - 60.0),))
        for b in prod.collect():
            assert prod_store.apply(b).status == store.APPLIED
        res = runner.refresh(refresh.RefreshRequest(
            bookmaker="FakeBook", fixture_id="fx1", market_ids=("m2",), selection_ids=("s1",),
            force_fresh=True))
        assert res.status == refresh.STATUS_NOT_FOUND and not res.ok, res
        assert _market_ids(scan_store, "fx1", now) == {"m1"}, _market_ids(scan_store, "fx1", now)
        assert _ids(scan_store, now) == {"fx1", "fx2"}

        # 2) not_found on the whole fixture: producer dropped fx2 entirely.
        del prod.fixtures["fx2"]
        for b in prod.collect():
            assert prod_store.apply(b).status == store.APPLIED
        res2 = runner.refresh(refresh.RefreshRequest(
            bookmaker="FakeBook", fixture_id="fx2", market_ids=("m1",), force_fresh=True))
        assert res2.status == refresh.STATUS_NOT_FOUND, res2
        assert _ids(scan_store, now) == {"fx1"}, _ids(scan_store, now)
        assert bridge.one(scan_store, "FakeBook", "fx2", False, now) is None

        # 3) error-like verdicts must NOT pump/delete: producer delta (fx1 gone) stays
        # out of the Scanner store until a later successful refresh/sync.
        for verdict in (refresh.STATUS_ERROR, refresh.STATUS_SOURCE_UNAVAILABLE,
                        refresh.STATUS_TIMEOUT, refresh.STATUS_COOLDOWN, refresh.STATUS_UNSUPPORTED):
            del prod.fixtures["fx1"]
            for b in prod.collect():
                assert prod_store.apply(b).status == store.APPLIED
            prod.verdict, prod.verdict_error = verdict, "boom"
            r = runner.refresh(refresh.RefreshRequest(
                bookmaker="FakeBook", fixture_id="fx1", market_ids=("m1",), force_fresh=True))
            assert r.status == verdict and not r.ok, r
            assert _ids(scan_store, now) == {"fx1"}, (verdict, _ids(scan_store, now))
            # restore producer truth for the next verdict
            prod.fixtures["fx1"] = _fx("fx1", now - 60.0, (_market("m1", now - 60.0),))
            for b in prod.collect():
                assert prod_store.apply(b).status == store.APPLIED
            prod.verdict = refresh.STATUS_NOT_FOUND

        # 4) a subsequent not_found refresh finally syncs the pending removal.
        del prod.fixtures["fx1"]
        for b in prod.collect():
            assert prod_store.apply(b).status == store.APPLIED
        res4 = runner.refresh(refresh.RefreshRequest(
            bookmaker="FakeBook", fixture_id="fx1", market_ids=("m1",), force_fresh=True))
        assert res4.status == refresh.STATUS_NOT_FOUND, res4
        assert _ids(scan_store, now) == set(), _ids(scan_store, now)
    finally:
        srv.shutdown()
        srv.server_close()
    print("ingestion.tests_remote_refresh_notfound: OK – remote not_found delta synced, errors do not delete")


if __name__ == "__main__":
    run()
