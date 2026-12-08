"""Restart threshold regression: ArbSearch.start() default -> revalidator.

Bug: start(min_profit=None) left revalidator.min_profit_pct at a previously
set explicit value, while scan/preliminary fall back to config.MIN_PROFIT.
A repriced PREMATCH profit between the two could then wrongly confirm.
"""
from __future__ import annotations

import os
import tempfile
from unittest.mock import patch

from .. import config
from . import revalidator as reval_mod
from .arb import ArbSearch
from .devsource import A, B, DevSource, pump
from .tests import _Clock, _fx, _hub, _x12


def _fresh_hub(clock):
    dev = DevSource(clock)
    for bk in (A, B):
        dev.publish(bk, "prematch", [_fx(bk, [_x12(2.10, 3.70, 4.60)], clock())])
    hub, ep = _hub(clock, dev, families={A: A, B: B})
    hub.poll(ep)
    return hub, ep, dev


def test_restart_default_resets_revalidator_threshold() -> None:
    eff = 1.0  # pinned: deterministic regardless of ambient MIN_PROFIT env/config
    _prev_min_profit = config.MIN_PROFIT
    config.MIN_PROFIT = eff
    try:
        _run_restart_default_resets_revalidator_threshold(eff)
    finally:
        config.MIN_PROFIT = _prev_min_profit


def _run_restart_default_resets_revalidator_threshold(eff: float) -> None:
    clock = _Clock()
    hub, ep, dev = _fresh_hub(clock)
    # Revalidator hub swapped to FakeHub whose refreshed quotes reprice to
    # 2.01/2.01 = +0.5% (< eff, >= 0): confirms only if stale explicit 0 survives.
    from .tests_revalidation import FakeHub, _fx as _rfx, _market as _rmkt, _opp as _ropp
    now = clock.t
    fh = FakeHub(clock)
    fh.fixtures[("BookA", "prematch", "f1")] = _rfx("f1", [_rmkt("m1", "s1", 2.01, now, confirmed_at=now)], now)
    fh.fixtures[("BookB", "prematch", "f2")] = _rfx("f2", [_rmkt("m2", "s2", 2.01, now, confirmed_at=now)], now)
    rev = reval_mod.ArbRevalidator(fh, clock=clock, auto_enabled=False)
    arb = None
    td = tempfile.mkdtemp(prefix="arb-restart-profit-")
    reg = os.path.join(td, "reg.sqlite3")
    try:
        with patch.object(config, "MATCH_STORE_FILE", reg):
            arb = ArbSearch(hub, clock=clock, revalidator=rev, registry_path=reg)
        # start() spawns the scan loop thread; stop() joins it (fail-closed).
        ok, _ = arb.start(min_profit=0.0)          # explicit zero preserved
        assert ok and arb.params["min_profit"] == 0.0 and rev.min_profit_pct == 0.0
        assert arb.stop(join_timeout=5)
        ok, _ = arb.start()                        # implicit default restart
        assert ok and arb.params["min_profit"] is None
        assert rev.min_profit_pct == eff, (rev.min_profit_pct, eff)   # PREMATCH eff, not LIVE, not stale 0
        assert arb.stop(join_timeout=5)
        res = rev.revalidate_sync(_ropp(now), None, now=now, force=True)
        assert res["status"] == "invalidated" and res.get("confirmed_profit") == 0.5, res
        assert res["reason"] == "profit_dropped:0.50%", res
        # explicit zero again from default state preserved verbatim + repriced confirms
        ok, _ = arb.start(min_profit=0.0)
        assert ok and rev.min_profit_pct == 0.0 and arb.params["min_profit"] == 0.0
        assert arb.stop(join_timeout=5)
        res0 = rev.revalidate_sync(_ropp(now), None, now=now, force=True)
        assert res0["status"] == "confirmed" and res0.get("confirmed_profit") == 0.5, res0
        incompatible = {**_ropp(now), "settlement": "incompatible"}
        denied = rev.revalidate_sync(incompatible, None, now=now, force=True)
        assert denied["status"] == "invalidated" and denied["confirmed_profit"] == 0.5, denied
        assert denied["reason"] == "BookA:allocation_not_guaranteed", denied
    finally:
        if arb is not None:
            try: arb.stop(join_timeout=5)
            except Exception: pass
        rev.close(wait=False)
        try: hub.close()
        except Exception: pass


def run() -> None:
    test_restart_default_resets_revalidator_threshold()
    print("inspector restart-profit tests: OK")


if __name__ == "__main__":
    run()
