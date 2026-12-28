"""Offline testy porovnania A/B profilov párovania: profily a ich súbor, potvrdenie scannera, pravidlá c5cc0ed,
rovnaké profily = rovnaké výsledky, vysvetliteľné rozdiely, izolácia produkcie, história, prepínanie profilov,
stráž zdrojov, povýšenie a spätný krok, HTTP API."""
from __future__ import annotations

import http.client
import json
import os
import tempfile
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from .. import config, match_profiles
from ..identity_evaluation import BASELINE_NOW, event_of
from ..match_store import EvidenceSnapshot, MatchStore, evidence_snapshot
from ..matcher import resolve_verified
from ..server.collection_guard import Sample
from . import arb as arb_module
from . import compare
from .arb import ArbSearch
from .arb_history import ArbHistory
from .archive_writer import ArchiveWriter
from .confidence import Rules, candidates
from .devsource import A, B, DevSource
from .server import make_server
from .tests import _Clock, _fx, _hub, _x12

GIB = 1024 ** 2
CALM = Sample(32 * GIB, 0.0, 0.0, 7)


class _Sampler:
    def __init__(self):
        self.value = CALM

    def __call__(self):
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


def _guard(clock, sampler=None):
    return compare.ShadowGuard(sampler=sampler or _Sampler(), rss=lambda: 500.0, clock=clock)


def _strip(opps):
    """Záznam bez polí, ktoré patria dráhe (porovnáva sa výsledok, nie meno dráhy)."""
    return sorted((o["sig"], o["state"], o["profit"], o["identity_provisional"],
                   (o["match_confidence"] or {}).get("score")) for o in opps)


def _pair(clock):
    left = replace(_fx("left", [_x12(2.10, 3.20, 3.40)], clock()), home="Alfa FC", away="Beta United")
    right = replace(_fx("right", [_x12(4.60, 3.70, 1.85)], clock()), home=left.away, away=left.home)
    return left, right


def _diag_hub(clock):
    dev = DevSource(clock)
    left, right = _pair(clock)
    dev.publish(A, "prematch", [left])
    dev.publish(B, "prematch", [right])
    hub, ep = _hub(clock, dev, families={A: A, B: B})
    hub.poll(ep)
    return hub, ep, dev, left, right


def _tick(clock, hub, ep, dev, seconds: float) -> None:
    """Posun času s novým potvrdením rovnakých kurzov (inak by po max_age expirovali)."""
    clock.t += seconds
    left, right = _pair(clock)
    dev.publish(A, "prematch", [left])
    dev.publish(B, "prematch", [right])
    hub.poll(ep)


def test_profiles_file() -> None:
    try:
        match_profiles.normalize({"nové": 1})
        raise AssertionError("neznámy parameter musí zlyhať")
    except ValueError:
        pass
    for bad in ({"min_confidence": 101}, {"window_sec": 10}, {"diagnostic": 1}, {"min_confidence": 5.5}):
        try:
            match_profiles.normalize(bad)
            raise AssertionError(bad)
        except ValueError:
            pass
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "profiles.json")
        store = match_profiles.ProfileStore(path)
        store.ensure()
        assert store.state["revision"] == 1 and json.loads(Path(path).read_text())["revision"] == 1
        store.set_shadow("Prísny", {"min_confidence": 90})
        assert store.state["shadow"]["version"] == 2 and store.state["shadow"]["params"]["min_confidence"] == 90
        # overenú vrstvu produkcie priamo meniť nemožno, diagnostickú áno (s históriou na spätný krok)
        try:
            store.set_production("x", {"spelling_tolerance": False})
            raise AssertionError("overená vrstva produkcie sa nesmie meniť priamo")
        except ValueError:
            pass
        store.set_production("Diag 50", {"min_confidence": 50})
        assert store.state["production"]["params"]["min_confidence"] == 50
        store.rollback()
        assert store.state["production"]["params"]["min_confidence"] == 0
        assert store.state["production"]["version"] == 3
        # povýšenie: B sa stane produkciou, B dostane pôvodnú produkciu
        state = store.promote("test")
        assert state["production"]["params"]["min_confidence"] == 90 and state["shadow"]["params"]["min_confidence"] == 0
        assert state["history"][-1]["action"] == "promote" and state["history"][-1]["reason"] == "test"
        reloaded = match_profiles.ProfileStore(path)
        assert reloaded.state == store.state and reloaded.error is None
        # poškodený súbor: chyba, predvolený stav v pamäti, súbor sa bez zmeny neprepíše
        Path(path).write_text("{nie json")
        broken = match_profiles.ProfileStore(path)
        assert broken.error and broken.state["revision"] == 0
        broken.ensure()
        assert Path(path).read_text() == "{nie json"


def test_scanner_view_and_consistency() -> None:
    clock = _Clock()
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "profiles.json")
        view = match_profiles.ScannerView(path, clock)
        assert view.production()["spelling_tolerance"] is True
        assert not os.path.exists(match_profiles.ack_path(path))      # bez súboru profilov nič nezapisuje
        store = match_profiles.ProfileStore(path, clock)
        store.ensure()
        # tieň s inou overenou vrstvou scanner nikdy nečíta
        store.set_shadow("c5", match_profiles.PRESETS["c5cc0ed"][1], "c5cc0ed")
        assert view.production()["spelling_tolerance"] is True
        ack = match_profiles.read_ack(path)
        assert ack["revision"] == store.state["revision"] and ack["params"] == {"anchor_bridge": False, "spelling_tolerance": True}
        assert match_profiles.consistency(store.state, ack, clock())["ok"]
        store.promote("test")
        assert not match_profiles.consistency(store.state, match_profiles.read_ack(path), clock())["ok"]
        os.utime(path, ns=(1, 1))                  # mtime sa zmení aj pri zápise v tej istej sekunde
        assert view.production()["spelling_tolerance"] is False
        assert match_profiles.consistency(store.state, match_profiles.read_ack(path), clock())["ok"]
        # neplatný súbor: posledný platný profil ostáva, chyba je v potvrdení
        Path(path).write_text("[]")
        os.utime(path, ns=(2, 2))
        assert view.production()["spelling_tolerance"] is False
        cons = match_profiles.consistency(store.state, match_profiles.read_ack(path), clock())
        assert not cons["ok"] and "neplatný" in cons["reason"]
        clock.t += match_profiles.ACK_STALE_SEC + 1
        assert "neozval" in match_profiles.consistency(store.state, cons["ack"] | {"error": None}, clock())["reason"]


def test_c5_rules_and_explanations() -> None:
    """Prepínače pravidiel presne vrátia správanie c5cc0ed; vysvetlenie pomenuje parameter, ktorý rozdiel spôsobil."""
    now = BASELINE_NOW
    empty = EvidenceSnapshot(now, True, (), frozenset())
    c5 = match_profiles.normalize(match_profiles.PRESETS["c5cc0ed"][1])
    cur = match_profiles.normalize({})

    def event(book, fid, home, away, **kw):
        kw.setdefault("league", "Anglicko / Premier League")
        kw.setdefault("start", now + 3600)
        return event_of(dict(book=book, fixture=fid, home=home, away=away, **kw), now)

    def summary(lane, params, events, witnesses=()):
        sources = [[e] for e in events]
        resolved = resolve_verified(sources, evidence=empty, spelling=params["spelling_tolerance"])
        fam = {e.identity_source[0]: e.identity_source[0] for e in (*events, *witnesses)}
        plan = candidates(sources, empty, resolved, fam, now, witnesses=witnesses, rules=Rules.from_params(params))
        comp = SimpleNamespace(resolved={False: resolved}, plans={False: plan}, sigs={})
        return compare.summarize(lane, 1, params, comp), resolved, plan

    hull = event("FortunaSK", "h", "Hull", "Nottingham", refs={"sportradar": "72221446"})
    hull_t = event("Tipos", "h", "Hull City", "Nottingham Forest", refs={"sportradar": "72221446"})
    sa, res_a, _ = summary("A", cur, [hull, hull_t])
    sb, res_b, plan_b = summary("B", c5, [hull, hull_t])
    assert not [d for d in res_a.decisions if d["outcome"] == "distinct"]
    assert [d["reasons"] for d in res_b.decisions if d["outcome"] == "distinct"] == [["identity_anchor_conflict"]]
    assert not plan_b.groups                       # c5: pár ani neprejde posúdením mien a člen má veto
    info = compare.explain_pair((hull.id, hull_t.id), sa, sb)
    assert info["A"]["class"] == "diagnostic" and info["B"]["class"] is None
    assert set(info["causes"]) == {"spelling_tolerance", "containment_tiers"}, info
    assert "identity_anchor_conflict" in info["B"]["why"], info

    full = event("Synottip", "m", "Olympique Marseille", "OGC Nice", league="Francúzsko / Ligue 1")
    short = event("FortunaSK", "m", "Marseille", "Nice", league="1. Francúzsko")
    sa, _, plan_a = summary("A", cur, [full, short])
    sb, _, plan_b = summary("B", c5, [full, short])
    assert plan_a.groups and not plan_b.groups
    assert compare.explain_pair((short.id, full.id), sa, sb)["causes"] == ["containment_tiers"]

    inter = event("FortunaSK", "i", "Inter", "Lazio", refs={"sportradar": "71945427"}, league="1. Taliansko")
    inter_t = event("Tipos", "i", "Internazionale Miláno", "Lazio Rím", refs={"sportradar": "71945427"},
                    league="Taliansko / Serie A")
    only_anchor = dict(cur, anchor_substitution=False)
    sa, _, plan_a = summary("A", cur, [inter, inter_t])
    sb, _, plan_b = summary("B", only_anchor, [inter, inter_t])
    assert plan_a.groups and not plan_b.groups
    assert compare.explain_pair((inter.id, inter_t.id), sa, sb)["causes"] == ["anchor_substitution"]

    a, b = event("A", "w", "Chelsea", "Crystal Palace"), event("B", "w", "Chelsea", "Crystal Palace")
    witness = event("C", "w", "Chelsea", "Crystal Palace")
    sa, _, plan_a = summary("A", cur, [a, b], (witness,))
    sb, _, plan_b = summary("B", dict(cur, witness_veto=True), [a, b], (witness,))
    assert plan_a.groups and not plan_b.groups and plan_b.outcomes[a.id] == "blocked:witness"
    assert compare.explain_pair((a.id, b.id), sa, sb)["causes"] == ["witness_veto"]

    late = event("B", "w", "Chelsea", "Crystal Palace", start=now + 3600 + 900)
    sa, _, plan_a = summary("A", dict(cur, window_sec=1800), [a, late])
    sb, _, plan_b = summary("B", cur, [a, late])
    assert plan_a.groups and not plan_b.groups
    assert compare.explain_pair((a.id, late.id), sa, sb)["causes"] == ["window_sec"]

    sb, _, _ = summary("B", dict(cur, min_confidence=99), [a, b])
    sa, _, _ = summary("A", cur, [a, b])
    info = compare.explain_pair((a.id, b.id), sa, sb)
    assert info["causes"] == ["min_confidence"] and "pod prahom" in info["B"]["why"], info


def test_labels() -> None:
    now = BASELINE_NOW
    ev = lambda book, fid, ns, ref: event_of(dict(book=book, fixture=fid, home="X", away="Y", start=now + 60,  # noqa: E731
                                                 refs={ns: ref}), now)
    phases = {False: SimpleNamespace(exports=[[ev("NikeSK", "n1", "nike-betradar", "7"),
                                               ev("NikeSK", "n2", "nike-betradar", "8")],
                                              [ev("FortunaSK", "f1", "sportradar", "7"),
                                               ev("FortunaSK", "f2", "sportradar", "8")],
                                              [ev("Tipos", "t1", "sportradar", "7")]])}
    lab, positives = compare.labels(phases)
    assert positives == {("FortunaSK:f1", "NikeSK:n1"), ("FortunaSK:f2", "NikeSK:n2"), ("FortunaSK:f1", "Tipos:t1"),
                         ("NikeSK:n1", "Tipos:t1")}
    st = compare.LabelStats()
    st.add({("FortunaSK:f1", "NikeSK:n1"): ("verified", 100), ("FortunaSK:f2", "NikeSK:n1"): ("diagnostic", 85),
            ("FortunaSK:f1", "Tipos:t1"): ("diagnostic", 90)}, lab, positives)
    view = st.view()
    assert view["all"]["verified"] == {"tp": 1, "fp": 0, "precision": 1.0}
    assert view["all"]["diagnostic"] == {"tp": 1, "fp": 1, "precision": 0.5}
    assert view["all"]["all"]["recall"] == 0.5 and view["independent"]["all"]["positives"] == 3
    assert view["independent"]["all"]["matched"] == 1 and view["false_pairs"][0]["labels"] == ["8", "7"]


def test_identical_profiles_equivalent_and_isolated() -> None:
    clock = _Clock()
    hub, ep, dev, left, right = _diag_hub(clock)
    with tempfile.TemporaryDirectory() as d:
        registry = str(Path(d) / "registry.sqlite3")
        MatchStore(registry).close()
        with patch.object(config, "MATCH_STORE_FILE", registry):
            alone = ArbSearch(hub, clock, guard=_guard(clock))
            alone.run_once()
            dual = ArbSearch(hub, clock, guard=_guard(clock))
            dual.set_compare(enabled=True)
            for _ in range(3):
                dual.run_once()
            st = dual.state()
            a_rows, b_rows = st["opportunities"], st["lanes"]["B"]["opportunities"]
            assert len(a_rows) == 1 and a_rows[0]["state"] == "active" and a_rows[0]["identity_provisional"]
            assert _strip(a_rows) == _strip(b_rows) == _strip(alone.state()["opportunities"])
            cmp = st["comparison"]["comparison"]
            assert cmp["common_inputs"] == 3 and cmp["opportunities"] == {"both": 1, "only_a": 0, "only_b": 0,
                                                                          "truncated": False}
            assert cmp["matches"]["only_a"] == cmp["matches"]["only_b"] == 0 and cmp["matches"]["both"] == 1
            assert cmp["per_input"] == {"opps": {"both": 1.0, "only_a": 0.0, "only_b": 0.0},
                                        "matches": {"both": 1.0, "only_a": 0.0, "only_b": 0.0}}
            # vstup rozpracovaný cez hranicu behu sa nezapočíta (inak B > A a pokrytie > 100 %)
            with dual._stats_lock:
                before = dual.compare.lanes["B"].inputs
                dual.compare.processed("B", SimpleNamespace(seq=99, now=clock()), None, {}, 0, {}, "iný-beh")
                assert dual.compare.lanes["B"].inputs == before
            lanes = st["comparison"]["lanes"]
            assert lanes["A"]["inputs"] == lanes["B"]["inputs"] == 3 and lanes["B"]["coverage"] == 1.0
            assert lanes["A"]["distinct"] == lanes["B"]["distinct"]
            assert lanes["A"]["last"]["unverified_pairs"] == lanes["B"]["last"]["unverified_pairs"] == 1
            # chyba tieňa nezasiahne produkciu a je zapísaná ako medzera
            def broken(_inp):
                raise RuntimeError("tieň padol")
            dual.lanes["B"].compute = broken
            dual.run_once()
            st = dual.state()
            assert st["opportunities"][0]["state"] == "active", st["opportunities"]
            assert st["lanes"]["B"]["opportunities"][0]["state"] == "invalid"
            assert st["comparison"]["comparison"]["gaps"][-1]["kind"] == "error"
            assert st["comparison"]["lanes"]["B"]["errors"] == 1
            # Inspector nikdy nezapisuje do registra identít (ani A, ani B)
            assert evidence_snapshot(path=registry, now=clock()).records == ()


def test_different_profiles_explained() -> None:
    clock = _Clock()
    hub, ep, dev, left, right = _diag_hub(clock)
    with tempfile.TemporaryDirectory() as d:
        registry = str(Path(d) / "registry.sqlite3")
        MatchStore(registry).close()
        with patch.object(config, "MATCH_STORE_FILE", registry):
            arb = ArbSearch(hub, clock, guard=_guard(clock))
            arb.set_profile("B", "Iba 100 %", {"min_confidence": 100})
            arb.set_compare(enabled=True)
            arb.run_once()
            st = arb.state()
            assert [o["state"] for o in st["opportunities"]] == ["active"]
            assert st["lanes"]["B"]["opportunities"] == []
            assert st["lanes"]["B"]["counts"]["diagnostic"]["prematch"]["below_threshold"] == 1
            cmp = st["comparison"]["comparison"]
            assert cmp["opportunities"]["only_a"] == 1 and cmp["matches"]["only_a"] == 1
            assert cmp["causes"]["opps"] == {"min_confidence": 1} and cmp["causes"]["matches"] == {"min_confidence": 1}
            (item,) = cmp["items"]["opps"]
            assert item["only"] == "A" and item["B"]["stage"] == "below_threshold"
            with arb._stats_lock:
                pair = arb.compare.explain("match", (f"{A}:left", f"{B}:right"))
            assert pair["causes"] == ["min_confidence"] and pair["params"] == {"min_confidence": [0, 100]}


def test_history_switching_and_clearing() -> None:
    clock = _Clock()
    hub, ep, dev, left, right = _diag_hub(clock)
    with tempfile.TemporaryDirectory() as d:
        registry = str(Path(d) / "registry.sqlite3")
        MatchStore(registry).close()
        db = str(Path(d) / "hist" / "arb_history.sqlite3")
        with patch.object(config, "MATCH_STORE_FILE", registry):
            history = ArbHistory(db, retain_days=7, retain_mb=64, clock=clock)
            arb = ArbSearch(hub, clock, history=history, guard=_guard(clock))
            arb.set_compare(enabled=True)
            arb.run_once()                 # bez start(): beh štatistík sa založí sám, vlákno nebeží
            first_run = arb.compare.run["id"]
            rows_a, rows_b = history.page("A"), history.page("B")
            assert len(rows_a) == len(rows_b) == 1 and rows_a[0]["meta"]["profile"]["version"] == 1
            assert rows_a[0]["meta"]["input"]["seq"] == 1 and rows_a[0]["meta"]["config_revision"] == 1
            # vymazanie histórie B: A ostáva, aktívna príležitosť B beží ďalej
            assert history.clear(["B"]) == 1 and history.page("B") == [] and len(history.page("A")) == 1
            st = arb.state()
            assert st["lanes"]["B"]["opportunities"][0]["state"] == "active"
            clock.t += 1
            dev.publish(B, "prematch", [replace(right, markets=(_x12(4.80, 3.70, 1.85),))])
            hub.poll(ep)
            arb.run_once()
            assert len(history.page("B")) == 1 and history.page("B")[0]["profit"] != rows_b[0]["profit"]
            # zmena profilu B: staré výskyty B sa uzavrú (censored), nový beh, A nedotknutá
            arb.set_profile("B", "Prísny", {"min_confidence": 90})
            assert arb.compare.run["id"] != first_run
            old_b = history.page("B", run=first_run)
            assert old_b[0]["state"] == "invalid" and "profil sa zmenil" in old_b[0]["reason"] and old_b[0]["censored"]
            assert [o["state"] for o in arb.state()["opportunities"]] == ["active"]
            (old_run,) = [r for r in history.runs() if r["id"] == first_run]
            assert old_run["ended"] is not None and old_run["lanes"]["B"]["inputs"] == 2
            assert old_run["profiles"]["B"]["version"] == 1 and old_run["comparison"]["common_inputs"] == 2
            # reštart: história ostáva, aktívny výskyt sa označí ako prerušený
            arb.revalidator.close()  # aj run_once() môže mať rozpracovaný zápis prechodu
            history.close()
            reopened = ArbHistory(db, clock=clock)
            assert reopened.page("A")[0]["state"] == "interrupted"    # JSON aj stĺpec súhlasí (baseline #1; regresia v tests_arb_history)
            states = {r[0] for r in reopened._con.execute("SELECT state FROM opps WHERE lane='A'")}
            assert states == {"interrupted"}
            assert {r["id"] for r in reopened.runs()} >= {first_run}
            reopened.close()


def _run_with_rival(arb, lane: str, state: str, rival) -> None:
    """Jeden vstup; `rival` z iného vlákna vojde medzi zmenu dráhy a jej zápis do archívu.
    Vlákno štartuje pri `_finish`. Ak ten drží _lock, dobehne po jeho uvoľnení, vždy však pred zápisom."""
    finish, write, worker = arb._finish, arb._archive_write, threading.current_thread()
    threads, finishing, raced = [], [], []

    def finish_with_rival(changes, *args, **kwargs):
        if threading.current_thread() is not worker:
            return finish(changes, *args, **kwargs)
        held = arb._lock.locked()
        if not threads and changes and changes[0][0] == lane and changes[0][1]["state"] == state:
            threads.append(threading.Thread(target=rival, daemon=True))
            threads[0].start()
            if not held:
                threads[0].join(10)
        finishing.append(held)
        try:
            return finish(changes, *args, **kwargs)
        finally:
            finishing.pop()

    def write_after_rival(rows):
        if threading.current_thread() is worker and threads and not any(finishing):
            threads[0].join(10)
            raced.append(not threads[0].is_alive())
        return write(rows)

    with patch.object(arb, "_finish", finish_with_rival), patch.object(arb, "_archive_write", write_after_rival):
        arb.run_once()
        assert threads, "zápis dráhy sa neuskutočnil"
        threads[0].join(10)
    assert raced and raced[0], "zápis nesmie bežať pod _lock: súper musí skončiť pred ním"


def _assert_profile_race(lane: str, moment: str, outbox: bool = False) -> None:
    """`set_profile` v okne výpočtu alebo zápisu: nový beh bez vstupov nesmie dostať cudzí riadok."""
    clock = _Clock()
    hub, ep, dev, left, right = _diag_hub(clock)
    with tempfile.TemporaryDirectory() as d:
        registry = str(Path(d) / "registry.sqlite3")
        MatchStore(registry).close()
        with patch.object(config, "MATCH_STORE_FILE", registry):
            history = ArbHistory(str(Path(d) / "arb_history.sqlite3"), clock=clock)
            arb = ArbSearch(hub, clock, history=history, guard=_guard(clock))
            if outbox:
                arb.archive_writer = ArchiveWriter(history, str(Path(d) / "pending.sqlite3"), clock=clock)
            arb.set_compare(enabled=True)
            arb._begin_run(arb.profiles.snapshot(), clock())
            old_run, old_lane = dict(arb.compare.run), arb.lanes[lane]
            old_profile = dict(old_lane.profile)
            switched = []

            def switch():
                if not switched:
                    switched.append(True)
                    arb.set_profile(lane, "Prísny", {"min_confidence": 90})

            compute = old_lane.compute

            def compute_then_switch(inp):
                comp = compute(inp)
                switch()
                return comp

            if moment == "finish":
                _run_with_rival(arb, lane, "active", switch)
            else:
                old_lane.compute = compute_then_switch
                arb.run_once()
            new_run = arb.compare.run
            assert switched and new_run["id"] != old_run["id"] and arb.lanes[lane] is not old_lane
            assert arb.compare.lanes[lane].inputs == 0
            assert history.page(lane, run=new_run["id"]) == [], (lane, moment, history.page(lane))
            assert history.page(lane, run="-") == []
            assert arb.compare.lanes[lane].censored == 0 and arb.compare.lanes[lane].closed == 0
            assert not any(o["state"] == "active" for o in old_lane.opps.values()), "osirelá dráha ostala aktívna"
            old_rows = history.page(lane, run=old_run["id"])
            assert len(old_rows) == (1 if moment == "finish" else 0), old_rows
            for row in old_rows:
                assert row["state"] == "invalid" and row["censored"] is True
                assert row["meta"]["profile"]["digest"] == old_profile["digest"]
                assert row["meta"]["config_revision"] == old_run["config_revision"]
            # Ďalší vstup už celý patrí novému profilu aj behu.
            clock.t += 1
            _tick(clock, hub, ep, dev, 1)
            arb.run_once()
            assert arb.compare.lanes[lane].inputs == 1
            for row in history.page(lane, run=new_run["id"]):
                assert row["meta"]["profile"]["digest"] == arb.lanes[lane].profile["digest"]
                assert row["meta"]["config_revision"] == new_run["config_revision"]
            arb.revalidator.close()
            history.close()


def test_profile_change_never_reattributes_inflight_rows() -> None:
    for lane in ("A", "B"):
        for moment in ("finish", "compute"):
            _assert_profile_race(lane, moment)
        _assert_profile_race(lane, "finish", outbox=True)       # produkčný zapisovač drží vlastný zámok


def _race_search(directory: str):
    clock = _Clock()
    hub, ep, dev, _left, right = _diag_hub(clock)
    history = ArbHistory(str(Path(directory) / "arb_history.sqlite3"), clock=clock)
    arb = ArbSearch(hub, clock, history=history, guard=_guard(clock))
    arb.set_compare(enabled=True)
    arb.run_once()
    assert all(len(arb.lanes[key]._active) == 1 for key in ("A", "B"))
    return clock, hub, ep, dev, right, history, arb


def test_closed_lifetime_stays_in_its_run() -> None:
    """Riadne ukončený výskyt sa započíta behu, v ktorom skončil, aj keď sa profil zmení pred zápisom."""
    for lane in ("A", "B"):
        with tempfile.TemporaryDirectory() as d:
            registry = str(Path(d) / "registry.sqlite3")
            MatchStore(registry).close()
            with patch.object(config, "MATCH_STORE_FILE", registry):
                clock, hub, ep, dev, right, history, arb = _race_search(d)
                old_run = arb.compare.run["id"]
                clock.t += 1
                dev.publish(B, "prematch", [replace(right, markets=(_x12(1.80, 3.70, 1.85),))])
                hub.poll(ep)
                _run_with_rival(arb, lane, "invalid",
                                lambda: arb.set_profile(lane, "Prísny", {"min_confidence": 90}))
                (record,) = [r for r in history.runs() if r["id"] == old_run]
                stats, fresh = record["lanes"][lane]["lifetimes"], arb.compare.lanes[lane]
                assert (stats["closed"], stats["censored"]) == (1, 0), (lane, stats)
                assert (fresh.inputs, fresh.closed, fresh.censored) == (0, 0, 0), lane
                (row,) = history.page(lane, run=old_run)
                assert row["state"] == "invalid" and not row.get("censored")
                assert history.page(lane, run=arb.compare.run["id"]) == []
                arb.revalidator.close()
                history.close()


def test_close_in_next_run_does_not_rewrite_previous_run() -> None:
    """Nezmenená dráha beží cez zmenu druhého profilu; jej neskorší koniec patrí len novému behu."""
    for lane, other in (("A", "B"), ("B", "A")):
        with tempfile.TemporaryDirectory() as d:
            registry = str(Path(d) / "registry.sqlite3")
            MatchStore(registry).close()
            with patch.object(config, "MATCH_STORE_FILE", registry):
                clock, hub, ep, dev, right, history, arb = _race_search(d)
                old_run = arb.compare.run["id"]

                def rival():
                    arb.set_profile(other, "Prísny", {"min_confidence": 90})
                    clock.t += 1
                    dev.publish(B, "prematch", [replace(right, markets=(_x12(1.80, 3.70, 1.85),))])
                    hub.poll(ep)
                    arb.state()

                clock.t += 1
                dev.publish(B, "prematch", [replace(right, markets=(_x12(4.80, 3.70, 1.85),))])
                hub.poll(ep)
                _run_with_rival(arb, lane, "active", rival)
                (old_row,), (new_row,) = history.page(lane, run=old_run), history.page(lane, run=arb.compare.run["id"])
                assert (old_row["state"], new_row["state"]) == ("active", "invalid"), lane
                assert arb.compare.lanes[lane].closed == 1, lane
                arb.revalidator.close()
                history.close()


def test_shadow_error_is_counted_with_its_close() -> None:
    with tempfile.TemporaryDirectory() as d:
        registry = str(Path(d) / "registry.sqlite3")
        MatchStore(registry).close()
        with patch.object(config, "MATCH_STORE_FILE", registry):
            clock, hub, ep, dev, _right, history, arb = _race_search(d)
            old_run = arb.compare.run["id"]
            _tick(clock, hub, ep, dev, 1)
            with patch.object(arb.lanes["B"], "compute", side_effect=RuntimeError("tieň padol")):
                _run_with_rival(arb, "B", "invalid", lambda: arb.set_profile("A", "Prísny", {"min_confidence": 90}))
            (record,) = [r for r in history.runs() if r["id"] == old_run]
            stats, fresh = record["lanes"]["B"], arb.compare.lanes["B"]
            assert (stats["errors"], stats["lifetimes"]["censored"]) == (1, 1), stats
            assert record["comparison"]["gaps"][-1]["kind"] == "error"
            assert (fresh.errors, fresh.censored) == (0, 0)
            arb.revalidator.close()
            history.close()


def test_shadow_pause_or_error_across_run_change_is_dropped() -> None:
    """Pauza alebo chyba tieňa zo vstupu starého behu nesmie nič pripísať novému behu."""
    for moment in ("pause", "error"):
        with tempfile.TemporaryDirectory() as d:
            registry = str(Path(d) / "registry.sqlite3")
            MatchStore(registry).close()
            with patch.object(config, "MATCH_STORE_FILE", registry):
                clock, hub, ep, dev, _right, history, arb = _race_search(d)
                old_run, lane_b = arb.compare.run["id"], arb.lanes["B"]
                _tick(clock, hub, ep, dev, 1)

                def switch(*_args):
                    arb.set_profile("A", "Prísny", {"min_confidence": 90})
                    if moment == "error":
                        raise RuntimeError("tieň padol")
                    return False, "test", "pause"

                with patch.object(*((arb.guard, "decide") if moment == "pause" else (lane_b, "compute")), switch):
                    arb.run_once()
                new_run, stats = arb.compare.run["id"], arb.compare.lanes["B"]
                assert new_run != old_run and arb.lanes["B"] is lane_b
                assert (stats.inputs, stats.censored, stats.closed, stats.errors) == (0, 0, 0, 0), (moment, vars(stats))
                assert history.page("B", run=new_run) == [], moment
                assert len(lane_b._active) == 1, "nezmenená dráha beží ďalej"
                # Nasledujúci vstup už celý patrí novému behu.
                _tick(clock, hub, ep, dev, 1)
                arb.run_once()
                assert stats.inputs == 1 and stats.errors == 0 and len(lane_b._active) == 1
                arb.revalidator.close()
                history.close()


def test_shadow_guard_throttle_and_recovery() -> None:
    clock = _Clock()
    hub, ep, dev, left, right = _diag_hub(clock)
    sampler = _Sampler()
    with tempfile.TemporaryDirectory() as d:
        registry = str(Path(d) / "registry.sqlite3")
        MatchStore(registry).close()
        with patch.object(config, "MATCH_STORE_FILE", registry):
            arb = ArbSearch(hub, clock, guard=_guard(clock, sampler))
            arb.set_compare(enabled=True)
            arb.run_once()
            assert arb.state()["lanes"]["B"]["opportunities"][0]["state"] == "active"
            sampler.value = CALM._replace(cpu_some_10=12.0)          # tlak: tieň stojí, produkcia beží
            clock.t += 1
            arb.run_once()
            st = arb.state()
            assert st["opportunities"][0]["state"] == "active"
            row = st["lanes"]["B"]["opportunities"][0]
            assert row["state"] == "invalid" and row["censored"] and "tieň pozastavený" in row["reason"]
            gap = st["comparison"]["comparison"]["gaps"][-1]
            assert gap["kind"] == "pause" and gap["from_seq"] == 2 and "CPU PSI" in gap["reason"]
            sampler.value = CALM
            _tick(clock, hub, ep, dev, 30)
            arb.run_once()                                           # pokoj, ale ešte nie 60 s
            assert arb.state()["comparison"]["comparison"]["common_inputs"] == 1
            _tick(clock, hub, ep, dev, 61)
            arb.run_once()                                           # po 60 s pokoja sa obnoví
            st = arb.state()
            assert st["comparison"]["comparison"]["common_inputs"] == 2 and st["guard"]["resumes"] == 1
            assert st["lanes"]["B"]["opportunities"][0]["state"] == "active"
            assert st["comparison"]["lanes"]["B"]["lifetimes"]["censored"] == 1
            gaps = st["comparison"]["comparison"]["gaps"]
            assert gaps[-1]["from_seq"] == 3 and gaps[-1]["to_seq"] == 3 and "obnova" in gaps[-1]["reason"]
            # swap-out, chýbajúca metrika a rozpočet CPU
            sampler.value = CALM._replace(swap_out=8)
            arb.run_once()
            assert "swap" in arb.state()["comparison"]["comparison"]["gaps"][-1]["reason"]
            sampler.value = OSError("bez /proc")
            arb.run_once()
            assert "nedostupné" in arb.state()["comparison"]["comparison"]["gaps"][-1]["reason"]
            sampler.value = CALM._replace(swap_out=8)
            _tick(clock, hub, ep, dev, 61)
            arb.run_once()
            _tick(clock, hub, ep, dev, 61)
            arb.set_compare(max_cpu_share=0.05)
            arb.guard.note_run(clock(), 100.0)
            arb.run_once()
            last = arb.state()["comparison"]["comparison"]["gaps"][-1]
            assert last["kind"] == "budget" and "rozpočet" in last["reason"], last


def test_promotion_and_rollback() -> None:
    clock = _Clock()
    hub, ep, dev, left, right = _diag_hub(clock)
    with tempfile.TemporaryDirectory() as d:
        registry = str(Path(d) / "registry.sqlite3")
        MatchStore(registry).close()
        path = os.path.join(d, "profiles.json")
        with patch.object(config, "MATCH_STORE_FILE", registry), patch.object(arb_module, "PROMOTE_MIN_INPUTS", 2):
            store = match_profiles.ProfileStore(path, clock)
            store.ensure()
            arb = ArbSearch(hub, clock, profiles=store, guard=_guard(clock))
            arb.set_profile("B", "Prísny", {"min_confidence": 90})
            check = arb.promote_check()
            assert not check["ok"] and any("nie je zapnuté" in r for r in check["reasons"])
            arb.set_compare(enabled=True)
            arb.run_once()
            check = arb.promote_check()
            assert not check["ok"] and any("spoločných vstupov 1" in r for r in check["reasons"]), check
            arb.run_once()
            assert arb.promote_check()["ok"]
            ok, _ = arb.promote()
            assert ok and arb.lanes["A"].params["min_confidence"] == 90 and arb.lanes["B"].params["min_confidence"] == 0
            assert match_profiles.ProfileStore(path).state["production"]["params"]["min_confidence"] == 90
            arb.rollback()
            assert arb.lanes["A"].params["min_confidence"] == 0
            # overená vrstva: bez potvrdenia scannera sa povýšiť nedá
            arb.set_profile("B", "c5", None, "c5cc0ed")
            arb.run_once()
            arb.run_once()
            check = arb.promote_check()
            assert not check["ok"] and any(r.startswith("scanner:") for r in check["reasons"]), check
            match_profiles.ScannerView(path, clock).production()          # scanner potvrdí aktuálnu produkciu
            assert arb.promote_check()["ok"]


def test_compare_api() -> None:
    clock = _Clock()
    hub, ep, dev, left, right = _diag_hub(clock)
    with tempfile.TemporaryDirectory() as d:
        registry = str(Path(d) / "registry.sqlite3")
        MatchStore(registry).close()
        history = ArbHistory(str(Path(d) / "arb.sqlite3"), clock=clock)
        with patch.object(config, "MATCH_STORE_FILE", registry):
            arb = ArbSearch(hub, clock, history=history, guard=_guard(clock))
            srv = make_server(hub, arb, port=0)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            port = srv.server_address[1]

            def call(method, path, body=None):
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                c.request(method, path, body=json.dumps(body) if body is not None else None,
                          headers={"Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port}"})
                r = c.getresponse()
                data = json.loads(r.read())
                c.close()
                return r.status, data

            try:
                assert call("GET", "/api/arb/explain?kind=opp&sig=x")[0] == 404
                assert call("POST", "/api/arb/profile", {"lane": "C"})[0] == 400
                code, res = call("POST", "/api/arb/profile", {"lane": "B", "params": {"min_confidence": 999}})
                assert code == 400 and "min_confidence" in res["error"]
                assert call("POST", "/api/arb/profile", {"lane": "B", "preset": "strict90"})[0] == 200
                code, res = call("POST", "/api/arb/compare", {"enabled": True, "max_cpu_share": 0.3})
                assert code == 200 and res["state"]["profiles"]["state"]["compare"] == {"enabled": True,
                                                                                       "max_cpu_share": 0.3}
                assert res["state"]["lanes"]["B"]["profile"]["preset"] == "strict90"
                arb.run_once()
                code, res = call("GET", "/api/arb")
                assert code == 200 and res["comparison"]["comparison"]["common_inputs"] == 1
                sig = res["comparison"]["comparison"]["items"]["opps"][0]["sig"]
                code, info = call("GET", "/api/arb/explain?kind=opp&sig=" + __import__("urllib.parse").parse.quote(sig))
                assert code == 200 and info["causes"] == ["min_confidence"]
                code, res = call("POST", "/api/arb/promote", {})
                assert code == 409 and not res["ok"]
                assert call("GET", "/api/arb/history?lane=A")[1]["rows"]
                assert call("POST", "/api/arb/history/clear", {"lanes": ["X"]})[0] == 400
                code, res = call("POST", "/api/arb/history/clear", {"lanes": ["A", "B"]})
                assert code == 200 and res["deleted"] >= 1 and call("GET", "/api/arb/history?lane=A")[1]["rows"] == []
                assert call("GET", "/api/arb/runs")[1]["runs"]
            finally:
                srv.shutdown()
                srv.server_close()
                arb.revalidator.close()
                history.close()


def run() -> None:
    test_profiles_file()
    test_scanner_view_and_consistency()
    test_c5_rules_and_explanations()
    test_labels()
    test_identical_profiles_equivalent_and_isolated()
    test_different_profiles_explained()
    test_history_switching_and_clearing()
    test_profile_change_never_reattributes_inflight_rows()
    test_closed_lifetime_stays_in_its_run()
    test_close_in_next_run_does_not_rewrite_previous_run()
    test_shadow_error_is_counted_with_its_close()
    test_shadow_pause_or_error_across_run_change_is_dropped()
    test_shadow_guard_throttle_and_recovery()
    test_promotion_and_rollback()
    test_compare_api()


if __name__ == "__main__":
    run()
    print("Inspector A/B comparison tests OK")
