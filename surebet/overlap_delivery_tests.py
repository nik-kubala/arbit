"""Behaviorálna regresia doručenia signálu `surebet-overlap/1` do plánovania zberu (100 % offline).

Kryté reálne cesty šiestich zdrojov:
  konzument   – reštart producenta (nový epoch) nesmie zamrznúť prijímanie novších snapshotov;
                diagnostic/fuzzy záznamy nikdy neakcelerujú zber (neverifikovaná identita);
                zastaraný signál degraduje na neutrálne tempo.
  Fortuna     – PrematchEngine obnovuje snapshot na začiatku každého kola (bez reloadu by overlap
                po TTL ~3 min ticho vypadol) a skracuje interval len overeným zápasom.
  Tipos       – rýchla vrstva obnovuje snapshot a váha športov zohľadňuje hroziace štarty.
  Synottip    – plan() radí overené prekrytia pred pozadie, zachováva F2 kľúče a bez signálu
                drží pôvodné poradie čerstvosti.
  kapacita    – hroziaci štart zvyšuje naliehavosť a rezerva pozadia proti hladovaniu drží.
"""
from __future__ import annotations
import json
import tempfile
import time
from dataclasses import replace
from pathlib import Path

from .ingestion.contract import Fixture
from .ingestion.overlap import (
    OverlapConsumer,
    ScheduledTask,
    parse_overlap_snapshot,
    sample_overlap_snapshot,
    select_capacity_aware_batch,
)

NOW = 1_764_883_250.0


def _snap(version: int, *, epoch: str | None = "ep1", at: float = NOW, entries: dict | None = None) -> dict:
    raw = sample_overlap_snapshot(at)
    raw["version"] = version
    if epoch is not None:
        raw["epoch"] = epoch
    if entries is not None:
        raw["books"] = entries
    return raw


def test_consumer_epoch_restart_never_freezes() -> None:
    """Reštart producenta: nový epoch s nízkou verziou sa prijme; v rámci epochu staršia verzia nie."""
    cons = OverlapConsumer(clock=lambda: NOW)
    assert cons.apply(_snap(40, epoch="ep1")) is True
    # Rovnaký epoch, staršia verzia -> zamietnuté
    assert cons.apply(_snap(39, epoch="ep1")) is False
    assert cons.status()["version"] == 40
    # Reštart producenta: epoch ep2 začína od 1 -> musí sa prijať, inak konzument zamrzne naveky
    assert cons.apply(_snap(1, epoch="ep2")) is True
    assert cons.status()["version"] == 1 and cons.status()["epoch"] == "ep2"
    # V novom epochu platí pravidlo verzií znovu
    assert cons.apply(_snap(1, epoch="ep2")) is True
    assert cons.apply(_snap(0, epoch="ep2")) is False
    # Zmena epochu znamená nový beh producenta – epoch je identita behu, nie monotónny číselník;
    # zamietnuť vie len staršia verzia v rámci toho istého epochu
    assert cons.apply(_snap(41, epoch="ep1")) is True
    assert cons.status()["epoch"] == "ep1"


def test_consumer_epoch_absent_legacy_behaviour() -> None:
    """Snapshoty bez epochu (starí producenti) sa porovnávajú len podľa verzie ako doteraz."""
    a = _snap(5, epoch=None)
    a.pop("epoch", None)
    b = _snap(4, epoch=None)
    b.pop("epoch", None)
    cons = OverlapConsumer(clock=lambda: NOW)
    assert cons.apply(a) is True
    assert cons.apply(b) is False
    assert parse_overlap_snapshot(a).epoch is None


def test_verified_only_acceleration() -> None:
    """Diagnostické fuzzy záznamy (aj vysoko skórované) majú multiplier 1.0 – plánovač im neverí."""
    diag_high = {
        "bookmaker_count": 4,
        "identity_confidence": 0.97,
        "identity_provenance": "diagnostic_high",
        "compatible_market_families": 9,
        "active_arb_candidate": False,
    }
    verified = {
        "bookmaker_count": 2,
        "identity_confidence": 0.95,
        "identity_provenance": "verified_registry",
        "compatible_market_families": 4,
        "active_arb_candidate": False,
    }
    books = {"BookX": {"f-diag": diag_high, "f-ver": verified}}
    cons = OverlapConsumer(clock=lambda: NOW)
    assert cons.apply(_snap(1, entries=books)) is True
    d = cons.entry("BookX", "f-diag", NOW)
    v = cons.entry("BookX", "f-ver", NOW)
    assert d is not None and d.priority_multiplier() == 1.0, "fuzzy/diagnostic záznam nesmie akcelerovať"
    assert v is not None and v.priority_multiplier() < 1.0, "overený záznam akceleruje"
    assert cons.effective_target_sec(100.0, "BookX", "f-diag", NOW) == 100.0
    assert cons.effective_target_sec(100.0, "BookX", "f-ver", NOW) < 100.0


def test_book_entries_carry_multiplier_and_start() -> None:
    """Výrez pre bránu/kolektory nesie kanonický multiplier aj start_ts; stale snapshot je prázdny."""
    cons = OverlapConsumer(clock=lambda: NOW)
    assert cons.apply(sample_overlap_snapshot(NOW - 50)) is True
    ent = cons.book_entries("FortunaSK", NOW)
    assert "ufo:mtch:arb1" in ent
    row = ent["ufo:mtch:arb1"]
    assert 0 < row["multiplier"] < 1.0
    assert row["start_ts"] == NOW - 50 + 1800.0
    assert row["active_arb_candidate"] is True
    assert row["compatible_market_families"] == 8
    # Po TTL žiadne záznamy – degradácia na neutrálne tempo, nie posledná známa priorita
    assert cons.book_entries("FortunaSK", NOW + 400.0) == {}


def test_imminent_start_weighting_and_background_reserve() -> None:
    """Hroziaci štart zvyšuje naliehavosť; rezerva pozadia drží aj pri preťažení."""
    soon = ScheduledTask("soon", age_sec=60.0, target_sec=60.0, matched=True, start_in_sec=900.0)
    far = ScheduledTask("far", age_sec=60.0, target_sec=60.0, matched=True, start_in_sec=50_000.0)
    assert soon.urgency > far.urgency
    beyond = ScheduledTask("out", age_sec=60.0, target_sec=60.0, matched=True, start_in_sec=5000.0)
    assert beyond.urgency > far.urgency and beyond.urgency < soon.urgency
    tasks = [
        *[ScheduledTask(f"m{i}", age_sec=60.0, target_sec=30.0, matched=True) for i in range(100)],
        *[ScheduledTask(f"bg{i}", age_sec=300.0, target_sec=240.0, matched=False) for i in range(100)],
    ]
    cap = select_capacity_aware_batch(tasks, batch_size=20, available_rps=1.5, background_reserve_share=0.15)
    assert cap.capacity_insufficient is True
    assert cap.background_reserved_used == 3
    assert sum(1 for fid in cap.selected_ids if fid.startswith("bg")) >= 3


def test_fortuna_engine_reloads_overlap_and_accelerates_only_verified() -> None:
    """PrematchEngine: reload na začiatku kola + skrátený interval len pre overený záznam."""
    from .bookmakers.fortuna.mapping import prematch_priority
    from .fortuna.prematch import PrematchConfig
    from .fortuna.tests_prematch import (
        HOCKEY, Clock, FakeFortuna, _fixture, _market, _matches_payload,
        _sports_only_hockey, _tournaments_payload, engine_for,
    )

    tid = "ufo:tour:test-ovdel"
    fid_hit = "ufo:mtch:ov1"
    fid_bg = "ufo:mtch:ov2"
    entries = {
        "FortunaSK": {
            fid_hit: {
                "bookmaker_count": 3, "identity_confidence": 0.99,
                "identity_provenance": "verified_anchor", "compatible_market_families": 8,
                "active_arb_candidate": True, "best_profit_pct": 1.5,
            },
        },
    }

    class ReloadCountingConsumer:
        """Obálka OverlapConsumer počítajúca reloady (engine ju musí volať každé kolo)."""

        def __init__(self, inner: OverlapConsumer):
            self._inner = inner
            self.reloads = 0

        def reload(self) -> bool:
            self.reloads += 1
            return self._inner.reload()

        def __getattr__(self, name):
            return getattr(self._inner, name)

    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "overlap.json"
        path.write_text(json.dumps(_snap(1, entries=entries)), encoding="utf-8")
        inner = OverlapConsumer(path, clock=lambda: NOW)
        assert inner.reload() is True
        overlap = ReloadCountingConsumer(inner)

        fake = FakeFortuna(
            sports=_sports_only_hockey(2),
            tournaments={HOCKEY: _tournaments_payload([(tid, "NHL", 2, ("MATCHES",), HOCKEY)])},
            matches={tid: _matches_payload(tid, [
                _fixture(fid_hit, "A - B", "A", "B", int((NOW + 20_000) * 1000), tid),
                _fixture(fid_bg, "C - D", "C", "D", int((NOW + 20_000) * 1000), tid),
            ])},
            detail={fid_hit: [_market("m1", fid_hit)], fid_bg: [_market("m2", fid_bg)]},
        )
        clock = Clock(NOW)
        eng = engine_for(fake, clock, PrematchConfig(workers=1, tiers=((float("inf"), 600),)),
                         priority=prematch_priority, overlap=overlap)
        eng.run_cycle(clock.t + 100)
        assert overlap.reloads >= 1, "engine nesmie čítať snapshot len raz pri štarte"
        v_hit = eng.view(fid_hit)
        v_bg = eng.view(fid_bg)
        iv_hit = eng.refresh_interval(v_hit.fixture, clock.t, "detail", hot=True, view=v_hit)
        iv_bg = eng.refresh_interval(v_bg.fixture, clock.t, "detail", hot=True, view=v_bg)
        assert iv_hit < iv_bg, "overený 3-knihový aktívny kandidát musí mať kratší interval"
        assert iv_hit <= 600 * 0.35 * 0.85 + 1, (iv_hit, iv_bg)

        # Zastaranie signálu: súbor prepíšeme starým generated_at; po reload v kole sa overlap vypne.
        stale = _snap(2, entries=entries)
        stale["generated_at"] = NOW - 10_000.0
        stale["ttl_sec"] = 60.0
        path.write_text(json.dumps(stale), encoding="utf-8")
        import os
        os.utime(path, (time.time(), time.time() + 1))
        eng.run_cycle(clock.t + 200)
        iv_hit2 = eng.refresh_interval(v_hit.fixture, clock.t, "detail", hot=True, view=v_hit)
        assert iv_hit2 == iv_bg, "zastaraný signál degraduje na neutrálne tempo"


def test_tipos_fast_layer_reloads_and_weights_imminent() -> None:
    """Tipos rýchla vrstva: reload snapshotu + poradie športov preferuje prekrytie a hroziaci štart."""
    from .bookmakers.tipos.tests import CAPTURE_AT, Clock, FakeClient
    from .bookmakers.tipos.adapter import TiposAdapter

    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31", "41"), clock, live=None)
    ad = TiposAdapter(client, cycle_sec=180.0, live_sec=0.0, clock=clock, threads=False,
                      fast_cycle_sec=45.0)
    ov = OverlapConsumer(clock=clock)
    ad._overlap = ov
    ad.start()
    ad.cycle()

    vb_fid = next(fid for fid, st in ad._prematch_state.items() if st.sport == "41")
    assert ov.apply({
        "schema": "surebet-overlap/1", "version": 1, "generated_at": clock.t, "ttl_sec": 300,
        "epoch": "t1", "producer": "test",
        "books": {"Tipos": {vb_fid: {
            "bookmaker_count": 3, "identity_confidence": 0.99,
            "identity_provenance": "verified_anchor", "compatible_market_families": 6,
            "active_arb_candidate": True,
        }}},
    })
    ordered = ad._ordered_sports(["31", "41"])
    assert ordered[0] == "41", "šport s overeným aktívnym kandidátom ide prvý"

    # Hroziaci štart športu sa prenáša do úloh kapacitného plánovača (imminence váha)
    hockey_states = {fid: st for fid, st in ad._prematch_state.items() if st.sport == "31"}
    assert hockey_states, "test potrebuje zápas v športe 31"
    start_soon = clock.t + 900.0
    for fid, st in hockey_states.items():
        st.fixture = replace(st.fixture, start=start_soon)
    order = ad._ordered_sports(["31", "41"])
    assert set(order) == {"31", "41"}
    cap = ad._last_capacity
    assert cap is not None and cap["total_tasks"] == 2
    # úlohy so start_in ≤ 1800 s majú urgency × 1.6 – overené priamo na ScheduledTask
    t_soon = ScheduledTask("s", age_sec=45.0, target_sec=45.0, matched=False, start_in_sec=900.0)
    t_none = ScheduledTask("n", age_sec=45.0, target_sec=45.0, matched=False, start_in_sec=None)
    assert abs(t_soon.urgency - t_none.urgency * 1.6) < 1e-9

    # fast_cycle volá reload konzumenta (bez reloadu by signál po TTL zanikal)
    calls = {"n": 0}
    orig_reload = ov.reload

    def counting_reload() -> bool:
        calls["n"] += 1
        return orig_reload()

    ov.reload = counting_reload  # type: ignore[assignment]
    ad.fast_cycle()
    assert calls["n"] >= 1, "rýchla vrstva musí snapshot obnovovať"


def _syno_fixture(fid: str, *, confirmed: float, start: float | None) -> Fixture:
    return Fixture(
        id=fid, name=f"A - B {fid}", sport_raw="Futbal", confirmed_at=confirmed, max_age=360.0,
        markets=(), sport="soccer", competition="Liga", home="A", away="B",
        start=start, live=False, status="open", complete=False, observed_at=confirmed,
    )


def test_synottip_plan_orders_verified_overlap_first_and_keeps_f2_shape() -> None:
    """Synottip plan(): overené prekrytie pred pozadím, diagnostic ignorované, F2 kľúče zachované,
    počet plánovaných detailov sa nemení (len poradie = žiadne nové upstream požiadavky)."""
    from .bookmakers.synottip.cdp_source import CaptureSource

    now = 1_700_000_000.0
    src = CaptureSource(clock=lambda: now)
    fresh_old = now - 300.0
    fresh_new = now - 10.0
    start_far = now + 20 * 3600.0
    # bg: najčerstvejší, ale bez prekrytia; hit: starší, ale overený v 3 knihách
    src._fixtures["bg1"] = _syno_fixture("bg1", confirmed=fresh_new, start=start_far)
    src._fixtures["hit"] = _syno_fixture("hit", confirmed=fresh_old, start=start_far)
    src._fixtures["diag"] = _syno_fixture("diag", confirmed=fresh_old, start=start_far)

    base = src.plan(now)
    assert base["wanted"][:1] == ["bg1"], "bez signálu poradie = čerstvosť"
    count_before = len(base["wanted"])

    src.set_overlap({
        "hit": {"bookmaker_count": 3, "identity_provenance": "verified_anchor",
                "compatible_market_families": 6, "active_arb_candidate": False,
                "multiplier": 0.55, "start_ts": start_far},
        "diag": {"bookmaker_count": 4, "identity_provenance": "diagnostic_high",
                 "compatible_market_families": 0, "active_arb_candidate": False,
                 "multiplier": 1.0, "start_ts": start_far},
    })
    plan = src.plan(now)
    assert plan["wanted"][0] == "hit", "overené prekrytie ide pred čerstvejšie pozadie"
    assert len(plan["wanted"]) == count_before, "overlap mení len poradie, nie počet detailov"
    assert plan["wanted"].index("diag") > 0, "diagnostic záznam (multiplier 1.0) nesmie dostať prekryté prvenstvo"
    # F2 kľúče a shape plánu zostávajú (filtrované kolá sa overlapom neobchádzajú)
    src._passes["28"] = {"pass": 7, "complete": True, "pages": 2, "seen": {"bg1", "hit", "diag"},
                         "gap": False, "declared": 3}
    plan2 = src.plan(now)
    assert plan2.get("full_pass") == {"28": 7}, "F2 full_pass kľúč zostáva nedotknutý"
    # aktívny kandidát pred obyčajným overeným prekrytím
    src.set_overlap({
        "hit": {"multiplier": 0.55, "active_arb_candidate": False, "start_ts": start_far},
        "diag": {"multiplier": 0.35, "active_arb_candidate": True, "start_ts": start_far},
    })
    plan3 = src.plan(now)
    assert plan3["wanted"][0] == "diag", "aktívny arbitrážny kandidát má prednosť pred overeným párom"
    # zastaranie/zánik signálu (None) -> späť na čerstvosť
    src.set_overlap(None)
    assert src.plan(now)["wanted"][:1] == ["bg1"]
    # hroziaci štart prekrytia porazí vzdialenejšie prekrytie rovnakej váhy
    src._fixtures["hit2"] = _syno_fixture("hit2", confirmed=fresh_old, start=now + 900.0)
    src.set_overlap({
        "hit": {"multiplier": 0.55, "active_arb_candidate": False, "start_ts": start_far},
        "hit2": {"multiplier": 0.55, "active_arb_candidate": False, "start_ts": now + 900.0},
    })
    plan4 = src.plan(now)
    assert plan4["wanted"][0] == "hit2", "pri rovnakom multiplieri vyhráva skorší štart"


def run() -> None:
    test_consumer_epoch_restart_never_freezes()
    test_consumer_epoch_absent_legacy_behaviour()
    test_verified_only_acceleration()
    test_book_entries_carry_multiplier_and_start()
    test_imminent_start_weighting_and_background_reserve()
    test_fortuna_engine_reloads_overlap_and_accelerates_only_verified()
    test_tipos_fast_layer_reloads_and_weights_imminent()
    test_synottip_plan_orders_verified_overlap_first_and_keeps_f2_shape()
    print("overlap_delivery_tests: OK – 8 behaviorálnych regresií doručenia overlap signálu offline")


if __name__ == "__main__":
    run()
