"""RAM-admission pre archive mutácie (profiles/compare/promote/rollback/
incorrect-match): writer v RAM-only stave (ram_pending>0) nesmie pustiť
žiadnu mutáciu — ani zmenu súboru profilov, ani _sync/run efekty, ani
override v registri, ani Review Queue zápis, ani invalidation v lane,
ani queue submissions. Kontrola: po drainení writera tie isté akcie
prejdú (control). Vrátane skutočnej HTTP cesty (server.py)."""
from __future__ import annotations

import copy
import http.client
import json
import os
import sqlite3
import tempfile
import threading
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from .. import config, match_profiles
from ..match_store import MatchStore
from .arb import ArbSearch
from .arb_history import ArbHistory
from .devsource import A, B, DevSource
from .server import make_server
from .tests import _Clock, _hub
from .tests_archive_worker import FakeWriter
from .tests_arb_history import _rec
from .tests_compare import _diag_hub, _guard, _pair


class _ReviewQueue:
    def __init__(self):
        self.submitted = []

    def submit(self, **kw):
        self.submitted.append(kw)
        return {"proposal_id": f"rev{len(self.submitted)}"}


def _setup(clock, d, *, block=True):
    """Plný ArbSearch nad diag hubom + profiles file + história + RAM writer + queue."""
    hub, ep, dev, left, right = _diag_hub(clock)
    registry = str(Path(d) / "registry.sqlite3")
    MatchStore(registry).close()
    profiles_path = os.path.join(d, "profiles.json")
    store = match_profiles.ProfileStore(profiles_path, clock)
    store.ensure()
    hist = ArbHistory(os.path.join(d, "hist.sqlite3"), clock=clock)
    writer = FakeWriter(hist)
    if block:
        writer.ram_fail = True
        writer.ram.append(("run", {"id": "seed", "started": 90.0, "ended": None, "updated": 100.0}))
    queue = _ReviewQueue()
    arb = ArbSearch(hub, clock, profiles=store, history=hist, guard=_guard(clock),
                    review_queue=queue, registry_path=registry, archive_writer=writer)
    # POZOR: run_once() číta registry cez config.MATCH_STORE_FILE — testy bežia pod patchom v run().
    return arb, store, profiles_path, hist, writer, queue, registry


def _snap(arb, store, profiles_path, hist, writer, queue, registry):
    from ..match_store import evidence_snapshot
    return {
        "file": Path(profiles_path).read_bytes(),
        "mem_state": copy.deepcopy(store.state),
        "revision": store.state["revision"],
        "compare_run": copy.deepcopy(arb.compare.run),
        "lanes": sorted(arb.lanes),
        "hist_a": len(hist.page("A")), "hist_b": len(hist.page("B")),
        "runs": len(hist.runs()),
        "submissions": writer.submissions,
        "ram_pending": writer.ram_pending,
        "pending": writer.pending_count(),
        "queue": len(queue.submitted),
        "registry": evidence_snapshot(path=registry, now=arb._clock()).records,
    }


def _assert_same(before, after, label):
    for k, v in before.items():
        assert after[k] == v, f"{label}: {k} sa zmenilo {v!r} -> {after[k]!r}"


def _blocked(fn, label) -> None:
    from .archive_writer import ArchiveMutationBlocked
    try:
        fn()
    except ArchiveMutationBlocked as e:
        assert str(e), f"{label}: prázdna chyba"
        return
    raise AssertionError(f"{label}: RAM gate nesmie pustiť mutáciu")


def test_direct_mutations_blocked_before_effects() -> None:
    clock = _Clock()
    with tempfile.TemporaryDirectory() as d:
        arb, store, ppath, hist, writer, queue, registry = _setup(clock, d)
        before = _snap(arb, store, ppath, hist, writer, queue, registry)

        _blocked(lambda: arb.set_profile("B", "Prísny", {"min_confidence": 90}), "set_profile")
        _assert_same(before, _snap(arb, store, ppath, hist, writer, queue, registry), "set_profile")

        _blocked(lambda: arb.set_compare(enabled=True), "set_compare")
        _assert_same(before, _snap(arb, store, ppath, hist, writer, queue, registry), "set_compare")

        ok, check = arb.promote()
        assert ok is False, "promote pod RAM gate musí odmietnuť"
        assert any("RAM" in r or "archív" in r for r in check["reasons"]), check
        _assert_same(before, _snap(arb, store, ppath, hist, writer, queue, registry), "promote")

        _blocked(lambda: arb.rollback(), "rollback")
        _assert_same(before, _snap(arb, store, ppath, hist, writer, queue, registry), "rollback")

        # incorrect-match: aktívna príležitosť v lane A
        arb.run_once()
        key = next(iter(arb.lanes["A"].opps))
        mid = _snap(arb, store, ppath, hist, writer, queue, registry)
        assert mid["queue"] == 0 and mid["registry"] == before["registry"]
        _blocked(lambda: arb.report_incorrect_match(key, author="op", reason="test"), "incorrect")
        after = _snap(arb, store, ppath, hist, writer, queue, registry)
        _assert_same(mid, after, "incorrect")
        assert arb.lanes["A"].opps[key]["state"] == "active", "lane nesmie invalidovať"
        hist.close()


def test_controls_pass_after_ram_drains() -> None:
    clock = _Clock()
    with tempfile.TemporaryDirectory() as d:
        arb, store, ppath, hist, writer, queue, registry = _setup(clock, d)
        writer.ram_fail = False
        assert writer.flush() is True and writer.ram_pending == 0
        arb.set_profile("B", "Prísny", {"min_confidence": 90})
        assert store.state["shadow"]["params"]["min_confidence"] == 90
        arb.set_compare(enabled=True)
        assert store.state["compare"]["enabled"] is True
        arb.run_once()
        key = next(iter(arb.lanes["A"].opps))
        out = arb.report_incorrect_match(key, author="op", reason="test")
        assert out["ok"] and out["override_recorded"] and out["review_id"]
        assert len(queue.submitted) == 1
        assert arb.lanes["A"].opps[key]["state"] == "invalid"
        hist.close()


def test_http_mutations_blocked_until_drain() -> None:
    clock = _Clock()
    with tempfile.TemporaryDirectory() as d:
        arb, store, ppath, hist, writer, queue, registry = _setup(clock, d)
        arb.run_once()   # aktívna príležitosť pre incorrect-match cestu
        key = next(iter(arb.lanes["A"].opps))
        srv = make_server(arb.hub, arb, port=0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]

        def call(method, path, body=None):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            c.request(method, path, body=json.dumps(body) if body is not None else None,
                      headers={"Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port}"})
            r = c.getresponse()
            raw = r.read()
            c.close()
            return r.status, json.loads(raw)

        try:
            before = _snap(arb, store, ppath, hist, writer, queue, registry)
            for label, path, body in [
                ("profile", "/api/arb/profile", {"lane": "B", "params": {"min_confidence": 90}}),
                ("compare", "/api/arb/compare", {"enabled": True}),
                ("promote", "/api/arb/promote", {}),
                ("rollback", "/api/arb/rollback", {}),
                ("incorrect", "/api/arb/incorrect-match", {"key": key, "reason": "x"}),
            ]:
                code, res = call("POST", path, body)
                assert code == 409, (label, code, res)
                assert res.get("error") or res.get("check"), (label, res)
                assert res.get("ok") is not True, (label, res)
                _assert_same(before, _snap(arb, store, ppath, hist, writer, queue, registry), f"http-{label}")
            assert arb.lanes["A"].opps[key]["state"] == "active"

            # control: po drainení rovnaké cesty prejdú
            writer.ram_fail = False
            assert writer.flush() is True
            code, res = call("POST", "/api/arb/profile", {"lane": "B", "params": {"min_confidence": 90}})
            assert code == 200 and res["ok"], (code, res)
            code, res = call("POST", "/api/arb/compare", {"enabled": True})
            assert code == 200 and res["ok"], (code, res)
            code, res = call("POST", "/api/arb/profile", {"lane": "A", "params": {"min_confidence": 0}})
            assert code == 200 and res["ok"], (code, res)   # vytvorí history záznam pre rollback
            code, res = call("POST", "/api/arb/rollback", {})
            assert code == 200 and res["ok"], (code, res)
            code, res = call("POST", "/api/arb/incorrect-match", {"key": key, "reason": "x"})
            assert code == 200 and res["ok"], (code, res)
        finally:
            srv.shutdown()
            srv.server_close()
            hist.close()
def test_atomic_admission_writer_barrier() -> None:
    """Skutočný writer guard: efekt pod admission() drží writer._lock. Súbežný
    worker submit (ktorý by flipol RAM) musí čakať; po uvoľnení guardu RAM
    flipne AŽ potom — mutácia už prebehla pri ram==0, bez medzery."""
    import time as _time
    from .archive_writer import ArchiveWriter
    from .tests_archive_writer import FakeHistory, _rec as _wrec, META as _WMETA
    clock = _Clock()
    with tempfile.TemporaryDirectory() as d:
        hist = FakeHistory()
        writer = ArchiveWriter(hist, os.path.join(d, "pending.sqlite3"), clock=clock)
        assert writer.recover() is True and writer.ram_pending == 0
        inside = threading.Event()
        release = threading.Event()
        result = {}

        def operator():
            try:
                with writer.admission("test"):
                    inside.set()
                    assert release.wait(timeout=10)
                    result["ram"] = writer.ram_pending
            except BaseException as e:  # noqa: BLE001
                result["error"] = e

        def worker_submit():
            # Worker volá write() — musí čakať na writer._lock držaný guardom.
            result["write"] = writer.write([("A", "run1", _wrec(), _WMETA)])

        t_op = threading.Thread(target=operator, daemon=True)
        t_op.start()
        assert inside.wait(timeout=10), "operator guard sa neotvoril"
        hist.min_free_mb = 10**9   # rezerva: pending zápis odmietnutý → RAM fronta
        t_w = threading.Thread(target=worker_submit, daemon=True)
        t_w.start()
        _time.sleep(0.3)
        assert t_w.is_alive(), "worker submit nesmie prejsť cez držený guard"
        release.set()
        t_op.join(timeout=10)
        t_w.join(timeout=10)
        assert not t_op.is_alive() and not t_w.is_alive(), "deadlock"
        assert "error" not in result, result
        assert result.get("ram") == 0, "mutácia bežala pri ram==0"
        assert writer.ram_pending == 1, "flip až po guardu"
        hist.min_free_mb = 0.0
        hist.fail = False
        assert writer.flush() is True and writer.ram_pending == 0
        writer.close()


def test_admission_blocks_when_ram_or_closed() -> None:
    from .archive_writer import ArchiveMutationBlocked, ArchiveWriter
    from .tests_archive_writer import FakeHistory
    clock = _Clock()
    with tempfile.TemporaryDirectory() as d:
        hist = FakeHistory()
        writer = ArchiveWriter(hist, os.path.join(d, "pending.sqlite3"), clock=clock)
        assert writer.recover() is True
        with writer.admission("x"):
            pass
        writer._ram["seed"] = ("write", "{}")   # simulovaná RAM-only porucha
        try:
            with writer.admission("x"):
                raise AssertionError("RAM admission musí blokovať")
        except ArchiveMutationBlocked:
            pass
        writer._ram.clear()
        writer.close()
        try:
            with writer.admission("x"):
                raise AssertionError("zatvorený writer musí blokovať")
        except ArchiveMutationBlocked:
            pass


def test_writer_clear_rechecks_under_lock() -> None:
    from .archive_writer import ArchiveMutationBlocked, ArchiveWriter
    from .tests_archive_writer import FakeHistory
    clock = _Clock()
    with tempfile.TemporaryDirectory() as d:
        hist = FakeHistory()
        hist.cleared = []
        hist.clear = lambda lanes: hist.cleared.append(list(lanes)) or 7  # noqa: SLF001
        writer = ArchiveWriter(hist, os.path.join(d, "pending.sqlite3"), clock=clock)
        assert writer.recover() is True
        assert writer.clear(["A"]) == 7 and hist.cleared == [["A"]]
        writer._ram["seed"] = ("write", "{}")
        try:
            writer.clear(["A"])
            raise AssertionError("clear s RAM backlogom musí blokovať")
        except ArchiveMutationBlocked:
            pass
        assert hist.cleared == [["A"]], "blocked clear nesmie zmazať"
        writer.close()


def test_operator_mutations_real_writer_noop_when_ram_blocked() -> None:
    """End-to-end: reálny writer v RAM stave — set_profile/promote/rollback/
    incorrect-match nesmú mať ŽIADNY efekt (súbor/registry/queue/lane)."""
    from contextlib import ExitStack
    from .archive_writer import ArchiveWriter
    clock = _Clock()
    with tempfile.TemporaryDirectory() as d, ExitStack() as cleanup:
        arb, store, ppath, hist, _fw, queue, registry = _setup(clock, d, block=False)
        cleanup.callback(hist.close)
        # Na test blokovania stačí detekcia. Úlohy na pozadí by mohli prežiť
        # výmenu zapisovača alebo zatvorenie histórie pri chybe.
        rev = arb.revalidator
        rev.auto_enabled = False
        try:
            arb._stop_ops_review_sync(timeout=10)
            arb.run_once()
        finally:
            rev.close(wait=True, timeout=10)
            assert not rev._inflight_opps, "Revalidácia po run_once nedobehla"
            synced = arb.wait_ops_review_sync(timeout=10)
            assert synced, "Synchronizácia frontu po run_once nedobehla"
        key = next(iter(arb.lanes["A"].opps))
        real = ArchiveWriter(hist, os.path.join(d, "realpending.sqlite3"), clock=clock)
        cleanup.callback(real.close)
        assert real.recover() is True
        arb.archive_writer = real
        real._ram["seed"] = ("write", "{}")   # dvojitá porucha
        assert real.ram_pending == real.pending_count() == 1
        before = _snap(arb, store, ppath, hist, _fw, queue, registry)
        _blocked(lambda: arb.set_profile("B", "Prísny", {"min_confidence": 90}), "real-set_profile")
        ok, check = arb.promote()
        assert ok is False, "promote pod RAM musí odmietnuť"
        assert any("RAM" in r for r in check["reasons"])
        _blocked(lambda: arb.rollback(), "real-rollback")
        _blocked(lambda: arb.report_incorrect_match(key, reason="test"), "real-incorrect")
        assert arb.lanes["A"].opps[key]["state"] == "active"
        _assert_same(before, _snap(arb, store, ppath, hist, _fw, queue, registry), "real-writer")
        assert real.ram_pending == real.pending_count() == 1
        real._ram.clear()
        arb.set_profile("B", "Prísny", {"min_confidence": 90})
        assert store.state["shadow"]["params"]["min_confidence"] == 90


def test_promote_check_revision_fields() -> None:
    clock = _Clock()
    with tempfile.TemporaryDirectory() as d:
        arb, store, ppath, hist, writer, queue, registry = _setup(clock, d, block=False)
        chk = arb.promote_check()
        assert chk["revision"] == store.state["revision"]
        assert chk["production_digest"] == store.state["production"]["digest"]
        assert chk["shadow_digest"] == store.state["shadow"]["digest"]
        hist.close()


def test_manual_revalidation_admitted_before_dispatch() -> None:
    """Skutočná metóda: RAM flip POČAS sync revalidácie nesmie výsledok
    spätne odmietnuť — admission+stamp prebehli pred dispatchom, sync beží
    bez zámkov, callback nesie immutable (worker,run) pár."""
    from .archive_writer import ArchiveWriter
    from .revalidator import ArbRevalidator
    from .tests_archive_mutations import _setup
    clock = _Clock()
    with tempfile.TemporaryDirectory() as d:
        arb, store, ppath, hist, _fw, queue, registry = _setup(clock, d, block=False)
        real = ArchiveWriter(hist, os.path.join(d, "manualpending.sqlite3"), clock=clock)
        assert real.recover() is True
        arb.archive_writer = real
        arb.run_once()
        key = next(iter(arb.lanes["A"].opps))
        rev = ArbRevalidator(arb.hub, clock=clock, auto_enabled=False)
        arb.revalidator = rev
        # Barrieéra vo vnútri sync siete: flip RAM počas revalidácie.
        entered = threading.Event()
        release = threading.Event()
        orig_sync = rev.revalidate_sync

        def blocking_sync(*a, **kw):
            entered.set()
            assert release.wait(timeout=10)
            return orig_sync(*a, **kw)

        rev.revalidate_sync = blocking_sync  # type: ignore[method-assign]
        out = {}

        def call():
            try:
                out["res"] = arb.revalidate_opportunity(key, force=True)
            except BaseException as e:  # noqa: BLE001
                out["err"] = e

        t = threading.Thread(target=call, daemon=True)
        t.start()
        assert entered.wait(timeout=10), "sync dispatch sa nespustil"
        # Stamp už zachytený pri admission; výsledok nesmie niesť run po flipe.
        assert arb._reval_runs.get(key)
        real._ram["flip"] = ("write", "{}")   # outage začne až po admission
        release.set()
        t.join(timeout=10)
        assert not t.is_alive(), "deadlock"
        assert "err" not in out, out
        assert out["res"]["ok"] is True, out
        assert out["res"]["revalidation"].get("run_id") == arb._reval_runs[key]
        rev.close(wait=False)
        real.close()
        hist.close()


def test_promote_rechecks_evidenced_run() -> None:
    """Skutočná promote(): výmena behu medzi checkom a admission musí
    povýšenie odmietnuť (exact evidenced run), bez zmeny súboru profilov."""
    from . import arb as arb_mod
    clock = _Clock()
    with tempfile.TemporaryDirectory() as d:
        arb, store, ppath, hist, writer, queue, registry = _setup(clock, d, block=False)
        writer.ram_fail = False
        assert writer.flush() is True
        arb.set_profile("B", "Prísny", {"min_confidence": 90})
        arb.set_compare(enabled=True)
        arb.run_once()
        with patch.object(arb_mod, "PROMOTE_MIN_INPUTS", 1):
            chk = arb.promote_check()
            assert chk["ok"], chk["reasons"]
            before_file = Path(ppath).read_bytes()
            orig_check = arb.promote_check

            def swapped():
                c = orig_check()
                # Súbežný nový beh pred admission: evidenced run už neaktuálny.
                arb.compare.begin(store.state, clock(), list(arb.lanes))
                return c

            arb.promote_check = swapped  # type: ignore[method-assign]
            ok, _res = arb.promote()
            arb.promote_check = orig_check  # type: ignore[method-assign]
            assert ok is False, "stale evidenced run nesmie povýšiť"
            assert Path(ppath).read_bytes() == before_file
        hist.close()


def test_incorrect_match_episode_refence() -> None:
    """Skutočná report_incorrect_match: epizóda vymenená počas hub lookupov
    (rovnaký fingerprint) nesmie zapísať override/queue ani invalidovať."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as d:
        arb, store, ppath, hist, writer, queue, registry = _setup(clock, d, block=False)
        writer.ram_fail = False
        assert writer.flush() is True
        arb.run_once()
        key = next(iter(arb.lanes["A"].opps))
        orig_cf = arb.hub.current_fixture
        swapped = {"done": False}

        def cf(*a, **kw):
            if not swapped["done"]:
                swapped["done"] = True
                row = arb.lanes["A"].opps[key]
                row["active_since"] = float(row.get("active_since") or 0.0) + 1000.0
            return orig_cf(*a, **kw)

        arb.hub.current_fixture = cf  # type: ignore[method-assign]
        try:
            arb.report_incorrect_match(key, author="op", reason="ep")
            raise AssertionError("nová epizóda sa počas lookupov nesmie nahlásiť")
        except KeyError:
            pass
        finally:
            arb.hub.current_fixture = orig_cf  # type: ignore[method-assign]
        assert queue.submitted == [], "queue nesmie zapísať pri zmenenej epizóde"
        assert arb.lanes["A"].opps[key]["state"] == "active"
        hist.close()



def test_incorrect_match_writer_flips_during_lookup():
    from .archive_writer import ArchiveWriter
    clock = _Clock()
    with tempfile.TemporaryDirectory() as d:
        arb, _, _, hist, _, queue, registry = _setup(clock, d, block=False)
        writer = ArchiveWriter(hist, os.path.join(d, "pending.sqlite3"), clock=clock)
        arb.archive_writer = writer
        assert writer.recover()
        with patch.object(config, "MATCH_STORE_FILE", registry):
            arb.run_once()
        key = next(iter(arb.lanes["A"].opps))
        lookup, flipped = threading.Event(), threading.Event()
        def induce_outage():
            assert lookup.wait(5)
            hist.min_free_mb = 10**9
            writer.save_run(arb.compare.record(clock()))
            flipped.set()

        original = arb.hub.current_fixture
        def during_lookup(*args, **kwargs):
            lookup.set()
            assert flipped.wait(5) and writer.ram_pending == 1
            return original(*args, **kwargs)

        from ..match_store import evidence_snapshot
        def mappings():
            return evidence_snapshot(path=registry, now=clock()).denied

        before = mappings()
        t = threading.Thread(target=induce_outage, daemon=True)
        t.start()
        try:
            with patch.object(arb.hub, "current_fixture", during_lookup):
                _blocked(lambda: arb.report_incorrect_match(key), "outage during lookup")
            assert mappings() == before and not queue.submitted
            assert arb.lanes["A"].opps[key]["state"] == "active"
            hist.min_free_mb = 0
            assert writer.flush() and not writer.ram_pending
            accepted = arb.report_incorrect_match(key)
            assert accepted["override_recorded"] and accepted["review_id"]
            assert mappings() != before and len(queue.submitted) == 1
            assert arb.lanes["A"].opps[key]["state"] == "invalid"
        finally:
            t.join(5)
            hist.min_free_mb = 0
            writer.close()
            hist.close()


@contextmanager
def _reported_pair(*, fail_enqueue=False):
    from .archive_writer import ArchiveWriter

    clock = _Clock()
    with tempfile.TemporaryDirectory() as d:
        arb, _, _, hist, _, queue, registry = _setup(clock, d, block=False)
        with closing(hist), closing(ArchiveWriter(hist, os.path.join(d, "pending.db"), clock=clock)) as writer, \
                patch.object(config, "MATCH_STORE_FILE", registry):
            arb.archive_writer = writer
            arb.revalidator.auto_enabled = False
            try:
                arb.set_compare(enabled=True, max_cpu_share=1.)
                arb.run_once()
                key, = arb.lanes["A"]._active
                assert key in arb.lanes["B"]._active
                clock.t += .25
                target, method = (writer, "_enqueue_locked") if fail_enqueue else (arb, "_im_finish_rows")
                with patch.object(target, method, side_effect=OSError("archive unavailable")):
                    old = arb.report_incorrect_match(key, episode_since=1_000_000.)
                assert old["override_recorded"] and not old["archived"] and not queue.submitted
                assert all(key not in lane._active for lane in arb.lanes.values())
                with closing(MatchStore(registry, panel=True)) as store:
                    assert store.revoke_override("pair", old["pair_key"])
                clock.t += 1.25
                yield arb, clock, key, old["report_id"]
            finally:
                arb.stop()
                arb.revalidator.close()
                arb.hub.close()


def test_operator_end_enqueue_error_keeps_backpressure() -> None:
    with _reported_pair(fail_enqueue=True) as (arb, _, key, rid):
        writer = arb.archive_writer
        assert writer.ram_pending == 1 and arb.im_has_unarchived()
        _blocked(lambda: arb.set_compare(enabled=False), "terminal in RAM")
        assert writer.flush() and not writer.ram_pending
        assert arb.report_incorrect_match(key, report_id=rid)["ok"]
        assert len(arb.review_queue.submitted) == 1


def test_operator_end_retry_loses_reserve_after_admission() -> None:
    with _reported_pair() as (arb, _, key, rid):
        writer, hist = arb.archive_writer, arb.history
        enqueue = writer._enqueue_locked

        def reserve_lost(*args):
            hist.min_free_mb = 10**9
            return enqueue(*args)

        try:
            with patch.object(writer, "_enqueue_locked", reserve_lost):
                ack = arb.report_incorrect_match(key, report_id=rid)
            assert not ack["archived"] and not arb.review_queue.submitted
        finally:
            hist.min_free_mb = 0
        assert writer.flush() and writer.pending_count() == 0
        assert arb.report_incorrect_match(key, report_id=rid)["ok"]
        for lane in ("A", "B"):
            ep = hist.episode_by_key_since(key, 1_000_000., lane=lane)
            assert [t["kind"] for t in ep["transitions"]] == ["appeared", "invalidated"]


def test_operator_end_precedes_successor_in_durable_fifo() -> None:
    """Výpadok pri dokončení hlásenia, potom aj cieľa: po páde musí stačiť trvalé FIFO."""
    with _reported_pair() as (arb, clock, key, rid):
        writer, hist = arb.archive_writer, arb.history
        with patch.object(arb, "_im_finish_rows", return_value=False), \
                patch.object(hist, "write", side_effect=sqlite3.OperationalError("offline")):
            arb.run_once()
        assert all(key in lane._active for lane in arb.lanes.values())
        report = arb._imj_read(report_id=rid)
        assert not report["archived"] and not arb.review_queue.submitted
        with closing(sqlite3.connect(writer.pending_path)) as db:
            batches = db.execute("SELECT op_id,payload FROM archive_pending WHERE kind='write' ORDER BY seq").fetchall()
        assert [op == report["archive_batch_id"] for op, _ in batches] == [True, False, False]
        assert [[(lane, rec["active_since"], rec["state"]) for lane, _, rec, _ in json.loads(payload)
                 if rec["key"] == key] for _, payload in batches] == [
            [("A", 1_000_000., "invalid"), ("B", 1_000_000., "invalid")],
            [("A", 1_000_001.5, "active")], [("B", 1_000_001.5, "active")]]
        assert writer.flush() and arb.im_has_unarchived()
        for lane in ("A", "B"):
            assert hist.episode_by_key_since(key, clock(), lane=lane)["state"] == "active"


def test_report_successor_before_original_ack() -> None:
    """Druhé hlásenie nesmie získať dôkaz z prvého cez alias ani stratiť vlastné prechody."""
    with _reported_pair() as (arb, clock, key, rid):
        with patch.object(arb, "_im_finish_rows", side_effect=OSError("archive unavailable")):
            arb.run_once()
        assert arb.im_has_unarchived()
        clock.t += 1
        new = arb.report_incorrect_match(key, episode_since=1_000_001.5)
        assert new["ok"] and not new["replayed"] and new["report_id"] != rid
        assert arb.report_incorrect_match(key, report_id=rid)["ok"]
        assert not arb.im_has_unarchived() and len(arb.review_queue.submitted) == 2
        for lane in ("A", "B"):
            for since, end in ((1_000_000., 1_000_000.25), (1_000_001.5, 1_000_002.5)):
                ep = arb.history.episode_by_key_since(key, since, lane=lane)
                assert (ep["since"], ep["ended_at"], ep["end_cause"]) == (
                    since, end, "operator_incorrect_match")
                assert [t["kind"] for t in ep["transitions"]] == ["appeared", "invalidated"]


def test_locked_review_queue_survives_tick_prune_and_restart():
    from contextlib import contextmanager, closing
    from ..review_queue import ReviewQueue
    from .archive_writer import ArchiveWriter
    from .arb import KEEP_INVALID_SEC

    clock = _Clock()
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)

        @contextmanager
        def inspector():
            arb, _, _, hist, _, _, registry = _setup(clock, d, block=False)
            writer = ArchiveWriter(hist, str(root / "pending.db"), clock=clock)
            assert writer.recover()
            arb.archive_writer = writer
            arb.review_queue = ReviewQueue(root / "review.db", registry_path=registry)
            srv = make_server(arb.hub, arb, port=0)
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            def post(body):
                conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=12)
                try:
                    conn.request("POST", "/api/arb/incorrect-match", body=json.dumps(body),
                                 headers={"Content-Type": "application/json",
                                          "Origin": f"http://127.0.0.1:{srv.server_port}"})
                    resp = conn.getresponse()
                    return resp.status, json.loads(resp.read())
                finally:
                    conn.close()
            try:
                with patch.object(config, "MATCH_STORE_FILE", registry):
                    yield arb, post
            finally:
                srv.shutdown()
                srv.server_close()
                thread.join(5)
                writer.close()
                hist.close()

        def terminal(key):
            with closing(sqlite3.connect(root / "hist.sqlite3")) as db:
                return db.execute("SELECT end_kind,end_cause FROM transitions "
                                  "WHERE key=? AND end_kind IS NOT NULL", (key,)).fetchall()

        with inspector() as (arb, post):
            arb.run_once()
            key, row = next(iter(arb.lanes["A"].opps.items()))
            legs = json.loads(json.dumps(row["legs"]))
            at = clock()
            # Lost first POST, no journal: same key now belongs to a later episode.
            code, mismatch = post({"key": key, "attempt_id": "previous-episode", "reason": "old reason",
                                   "episode_since": row["active_since"] - 1})
            assert code == 400 and mismatch["error"] == "episode_mismatch", (code, mismatch)
            assert row["state"] == "active" and not terminal(key)
            assert arb._imj_read_attempt("previous-episode") is None
            with closing(sqlite3.connect(root / "review.db")) as lock:
                lock.execute("BEGIN IMMEDIATE")
                code, partial = post({"key": key, "reason": "wrong participants", "author": "local-test"})
                assert code == 503 and partial["status"] == "partial" and not partial["ok"], (code, partial)
                assert partial.get("override_recorded") and partial.get("archived") and partial["retryable"], partial
                assert partial["report_id"] and partial["review_pending"] and not partial.get("review_id")
                clock.t += 1
                arb.run_once()
                clock.t += KEEP_INVALID_SEC + 1
                arb.run_once()
                assert key not in arb.lanes["A"].opps
                assert terminal(key) == [("rejected", "operator_incorrect_match")]
                lock.rollback()

        with inspector() as (arb, post):
            assert key not in arb.lanes["A"].opps
            retry = {"key": key, "report_id": partial["report_id"]}
            submit = arb.review_queue.submit
            def lost_ack(**proposal):
                submit(**proposal)
                raise sqlite3.OperationalError("lost review ACK after COMMIT")
            with patch.object(arb.review_queue, "submit", lost_ack):
                code, ambiguous = post(retry)
                assert code == 503 and ambiguous["review_pending"], (code, ambiguous)

        with inspector() as (arb, post):
            responses = [post(retry), post(retry)]
            assert all(code == 200 and result["ok"] for code, result in responses), responses
            assert responses[0][1]["review_id"] == responses[1][1]["review_id"]
            assert terminal(key) == [("rejected", "operator_incorrect_match")]
            with closing(sqlite3.connect(root / "review.db")) as db:
                rows = db.execute("SELECT observation_count,examples_json,reason FROM review_proposal").fetchall()
                assert len(rows) == 1
                count, examples, reason = rows[0]
                example, = json.loads(examples)
                assert count == 1 and reason.endswith("wrong participants")
                assert example["opportunity"]["legs"] == legs and example["reported_at"] == at
            with closing(sqlite3.connect(root / "registry.sqlite3")) as db:
                assert db.execute("SELECT count(*) FROM override WHERE scope='pair' AND verdict='different'").fetchone() == (1,)

def test_report_drive_releases_locks_during_review_submit() -> None:
    """Regression (lock inversion): while review_queue.submit is blocked, a real
    concurrent tick must acquire ArbSearch._lock and complete; the drive must not
    reacquire while holding the writer lock, because it holds neither. Also pins:
    once=True only at the per-report site, compare.closed counted once."""
    from .archive_writer import ArchiveWriter

    clock = _Clock()
    with tempfile.TemporaryDirectory() as d:
        arb, _, _, hist, _, _, registry = _setup(clock, d, block=False)
        writer = ArchiveWriter(hist, os.path.join(d, "pending-reg.sqlite3"), clock=clock)
        assert writer.recover()
        arb.archive_writer = writer
        submitted = threading.Event()
        release = threading.Event()
        seen = {}

        class BlockingQueue:
            def submit(self, **kw):
                seen.update(kw)
                submitted.set()
                assert release.wait(timeout=10), "test never released review submit"
                return {"proposal_id": "rev-blocked"}

        arb.review_queue = BlockingQueue()
        try:
            with patch.object(config, "MATCH_STORE_FILE", registry):
                arb.run_once()
            key = next(iter(arb.lanes["A"].opps))
            before_closed = dict(arb.compare.lanes["A"].invalidations)
            result = {}

            def drive():
                try:
                    result["out"] = arb.report_incorrect_match(key, author="op", reason="blocked-review")
                except BaseException as e:  # noqa: BLE001
                    result["error"] = e

            t_drive = threading.Thread(target=drive, daemon=True)
            t_drive.start()
            assert submitted.wait(timeout=10), "review submit never started"
            assert seen.get("once") is True, seen
            assert seen.get("dedup_key", "").startswith("incorrect_match_report|"), seen
            for lock in (arb._lock, writer._lock):
                assert lock.acquire(blocking=False), "report drive held a lock during review queue IO"
                lock.release()
            tick_done = threading.Event()

            def tick():
                try:
                    arb.run_once()
                except BaseException as e:  # noqa: BLE001
                    result["tick_error"] = e
                finally:
                    tick_done.set()

            t_tick = threading.Thread(target=tick, daemon=True)
            t_tick.start()
            assert tick_done.wait(timeout=10), "concurrent tick blocked behind review submit (lock inversion)"
            assert "tick_error" not in result, result
            release.set()
            t_drive.join(timeout=10)
            t_tick.join(timeout=10)
            assert not t_drive.is_alive() and not t_tick.is_alive(), "deadlock"
            assert "error" not in result, result
            out = result["out"]
            assert out["ok"] and out["review_id"] == "rev-blocked", out
            after_closed = dict(arb.compare.lanes["A"].invalidations)
            delta = {k: after_closed.get(k, 0) - before_closed.get(k, 0)
                     for k in set(after_closed) | set(before_closed)}
            assert sum(delta.values()) == 1, (before_closed, after_closed)
        finally:
            release.set()
            writer.close()
            hist.close()

def test_held_drain_prioritizes_unarchived_over_review_only() -> None:
    """Startup gate: with recovery held, 50 older claimed/review-only rows must
    not starve the newest unarchived intent in the 50-row incomplete window."""
    from .archive_writer import ArchiveWriter
    from .incorrect_match_journal import IncorrectMatchJournal

    clock = _Clock()
    with tempfile.TemporaryDirectory() as d:
        arb, _, _, hist, _, _, registry = _setup(clock, d, block=False)
        writer = ArchiveWriter(hist, os.path.join(d, "pending-held.sqlite3"), clock=clock)
        assert writer.recover()
        arb.archive_writer = writer
        try:
            with patch.object(config, "MATCH_STORE_FILE", registry):
                arb.run_once()
            key = next(iter(arb.lanes["A"].opps))
            out = arb.report_incorrect_match(key, author="op", reason="starvation")
            assert out["ok"], out
            j = IncorrectMatchJournal(registry + ".incorrect-match-journal.sqlite3")
            j.update_phase(out["report_id"], archived=False, review_done=False,
                           review_claimed=False, review_id=None)
            now = clock.t
            for i in range(50):
                j.create({"report_id": f"imr-old-{i:02d}", "opp_key": f"old:{i}",
                          "episode_since": now - 1000 + i, "fingerprint": "x",
                          "pair_key": f"old:{i}", "author": "op", "note": "old",
                          "reported_at": now - 1000 + i, "created_at": now - 1000 + i,
                          "updated_at": now - 1000 + i,
                          "payload": {"opportunity": {"legs": [], "event": {}}, "native_events": []},
                          "finish_rows": [], "archive_batch_id": f"im-old-{i}", "attempt_id": None})
                j.update_phase(f"imr-old-{i:02d}", archived=True, review_claimed=True,
                               review_error="pending")
            writer.hold_recovery()
            try:
                arb._im_drain_pending()
                row = j.get(out["report_id"])
                assert row["archived"] and row["review_done"] and row["review_id"], row
            finally:
                writer.release_recovery()
                writer.flush()
        finally:
            writer.close()
            hist.close()

def _crash_driver_main() -> None:
    """Subprocess driver: real report_incorrect_match against a REAL ReviewQueue.
    HARD-CRASHES (os._exit, no cleanup/flush — the closest deterministic
    approximation of process death) either inside submit BEFORE the queue
    COMMIT (mode=before: nothing persisted) or AFTER the real submit returned
    its committed receipt but BEFORE _im_record_review can journal it
    (mode=after: proposal durable, journal review_done still 0, DB marker
    review_claimed=1 stale from the dead process). Parent then restarts a
    fresh ArbSearch on the same dirs and lets the AUTOMATIC drain replay
    (run_once/start tick — no manual _im_drive/report retry) complete it."""
    import sys as _sys
    mode = os.environ["IM_CRASH_MODE"]
    root = Path(os.environ["IM_CRASH_ROOT"])
    from ..review_queue import ReviewQueue
    arb, _, _, hist, _, _, registry = _setup(_Clock(), str(root), block=False)
    real = ReviewQueue(str(root / "review.db"), registry_path=registry)
    if mode == "after":
        def _crash_after_commit(**kw):
            real.submit(**kw)
            _sys.stdout.flush()
            os._exit(3)
        arb.review_queue = SimpleNamespace(submit=_crash_after_commit)
    else:
        def _crash_before_commit(**kw):
            _sys.stdout.flush()
            os._exit(4)
        arb.review_queue = SimpleNamespace(submit=_crash_before_commit)
    with patch.object(config, "MATCH_STORE_FILE", registry):
        arb.run_once()
        key = next(iter(arb.lanes["A"].opps))
        print(f"KEY={key}", flush=True)
        arb.report_incorrect_match(key, author="op", reason="crash-test")
    print("UNREACHABLE", flush=True)
    _sys.exit(9)


def test_stale_review_claimed_recovers_after_hard_crash() -> None:
    """Stale review_claimed after process death: hard-crash before/after the
    real ReviewQueue COMMIT; automatic restart replay (fresh ArbSearch +
    tick drain, NO manual drive) finishes the report exactly once —
    original evidence + observation_count preserved (once=True)."""
    import subprocess
    import sys as _sys
    from ..review_queue import ReviewQueue
    from .incorrect_match_journal import IncorrectMatchJournal
    legs_by_mode = {}
    for mode, crash_code in (("before", 4), ("after", 3)):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            clock = _Clock()
            env = dict(os.environ, IM_CRASH_MODE=mode, IM_CRASH_ROOT=d,
                       PYTHONPATH=str(Path(__file__).resolve().parents[2]))
            proc = subprocess.run(
                [_sys.executable, "-m", "surebet.inspector.tests_archive_mutations",
                 "--im-crash-driver"],
                cwd=str(root), env=env, capture_output=True, text=True, timeout=120)
            assert proc.returncode == crash_code, (mode, proc.returncode, proc.stdout, proc.stderr)
            key = next(ln.split("=", 1)[1] for ln in proc.stdout.splitlines() if ln.startswith("KEY="))
            # Dead process left the stale DB marker claim behind.
            jpath = root / "registry.sqlite3.incorrect-match-journal.sqlite3"
            rows = []
            with closing(sqlite3.connect(str(jpath))) as db:
                db.row_factory = sqlite3.Row
                rows = [dict(r) for r in db.execute(
                    "SELECT report_id,payload_json,override_done,archived,review_done,review_claimed "
                    "FROM incorrect_match_reports")]
            assert len(rows) == 1, rows
            jrow = rows[0]
            assert jrow["override_done"] and jrow["archived"] and not jrow["review_done"], jrow
            assert jrow["review_claimed"] == 1, ("stale DB marker must be present pre-restart", jrow)
            payload = json.loads(jrow["payload_json"])
            legs_by_mode[mode] = json.loads(json.dumps(payload["opportunity"]["legs"]))
            if mode == "after":
                # Real queue COMMIT survived the crash; journal never got the receipt.
                q = ReviewQueue(str(root / "review.db"))
                props = q.list_proposals()
                assert len(props) == 1 and props[0]["observation_count"] == 1, props
            else:
                q = ReviewQueue(str(root / "review.db"))
                assert q.list_proposals() == [], "before-commit crash must persist nothing"
            # Restart: fresh process-state ArbSearch over the SAME dirs; pull the
            # automatic tick drain only (run_once) — never a manual drive/retry.
            arb, _, _, hist, _, _, registry = _setup(clock, d, block=False)
            arb.review_queue = ReviewQueue(str(root / "review.db"), registry_path=registry)
            try:
                with patch.object(config, "MATCH_STORE_FILE", registry):
                    assert jrow["report_id"] not in getattr(arb, "_im_review_inflight", set())
                    arb.run_once()
                jr = IncorrectMatchJournal(str(jpath)).get(jrow["report_id"])
                assert jr["review_done"] and jr["review_id"] and not jr["review_claimed"], jr
                props = arb.review_queue.list_proposals()
                assert len(props) == 1, props
                prop = props[0]
                assert prop["observation_count"] == 1, prop
                assert prop["reason"].endswith("crash-test"), prop["reason"]
                example, = prop["fixture_examples"]
                assert example["opportunity"]["legs"] == legs_by_mode[mode], example
                assert example["report_id"] == jrow["report_id"], example
                assert example["reported_at"] == jr["reported_at"], example
            finally:
                hist.close()

def test_drain_fair_bounded_keyset_over_permanent_failures() -> None:
    """Fair bounded drain: >50 permanently failing rows must not starve a
    later recoverable row; per-stream keyset cursor advances one bounded page
    per tick (no O(N) re-scan of the failing head), wraps deterministically
    after the tail, and preserves failed rows/receipts. Both normal and
    held/prioritized (unarchived-first) modes."""
    from .incorrect_match_journal import IncorrectMatchJournal

    def _seed(jarn, clock_t, n_fail):
        for i in range(n_fail):
            rid = f"imr-fail-{i:02d}"
            jarn.create({"report_id": rid, "opp_key": f"fail:{i}",
                         "episode_since": clock_t - 1000 + i, "fingerprint": "x",
                         "pair_key": f"fail:{i}", "author": "op", "note": "perm-fail",
                         "reported_at": clock_t - 1000 + i, "created_at": clock_t - 1000 + i,
                         "updated_at": clock_t - 1000 + i,
                         "payload": {"opportunity": {"legs": [], "event": {}}, "native_events": []},
                         "finish_rows": [], "archive_batch_id": f"im-fail-{i}", "attempt_id": None})
            jarn.update_phase(rid, override_done=True, archived=True, review_done=False,
                              review_error="perm-fail", review_retryable=True)
        rid_ok = "imr-ok-late"
        jarn.create({"report_id": rid_ok, "opp_key": "ok:late",
                     "episode_since": clock_t - 900, "fingerprint": "x",
                     "pair_key": "ok:late", "author": "op", "note": "recoverable",
                     "reported_at": clock_t - 900, "created_at": clock_t - 900,
                     "updated_at": clock_t - 900,
                     "payload": {"opportunity": {"legs": [], "event": {}}, "native_events": []},
                     "finish_rows": [], "archive_batch_id": "im-ok-late", "attempt_id": None})
        jarn.update_phase(rid_ok, override_done=True, archived=True, review_done=False,
                          review_error="pending", review_retryable=True)
        return rid_ok

    def _failing_queue():
        class _Q:
            def __init__(self):
                self.calls = []
            def submit(self, **kw):
                self.calls.append(kw["dedup_key"])
                if "imr-ok-late" in kw["dedup_key"]:
                    return {"proposal_id": "rev-ok-late"}
                raise RuntimeError("permanent review failure")
        return _Q()

    for held in (False, True):
        clock = _Clock()
        with tempfile.TemporaryDirectory() as d:
            arb, _, _, hist, _, _, registry = _setup(clock, d, block=False)
            arb.review_queue = _failing_queue()
            j = IncorrectMatchJournal(registry + ".incorrect-match-journal.sqlite3")
            rid_ok = _seed(j, clock.t, 55)
            # Held/prioritized mode must keep its gate writer; empty finish_rows
            # archives without touching it, so the run stays hermetic.
            if held:
                arb.archive_writer = SimpleNamespace(recovery_held=True)
            try:
                arb._im_drain_pending()   # tick 1: first bounded page only
                assert not j.get(rid_ok)["review_done"], j.get(rid_ok)
                assert j.get(rid_ok)["review_id"] is None, j.get(rid_ok)
                assert len(arb.review_queue.calls) <= 50, arb.review_queue.calls
                arb._im_drain_pending()   # tick 2: cursor page reaches the recoverable row
                ok = j.get(rid_ok)
                assert ok["review_done"] and ok["review_id"] == "rev-ok-late", ok
                # Failed rows and their receipts are preserved verbatim.
                for i in range(55):
                    row = j.get(f"imr-fail-{i:02d}")
                    assert row is not None and not row["review_done"], (i, row)
                    assert row["review_error"], ("receipt lost", i, row)
                # Wraparound determinism: next ticks still re-attempt failures
                # (bounded, from the head again) and never lose the receipt.
                before = len(arb.review_queue.calls)
                arb._im_drain_pending()
                assert len(arb.review_queue.calls) > before, arb.review_queue.calls
                assert j.get(rid_ok)["review_id"] == "rev-ok-late"
            finally:
                hist.close()

def test_tick_never_waits_behind_inflight_manual_review() -> None:
    """Fence race (check-then-becomes-follower): a tick whose drain-check sees
    the report FREE, then a manual drive starts and blocks in submit, then
    the tick drives — the tick must return the truthful existing partial
    immediately, never wait behind the manual submit, never re-enter it, and
    never poll sqlite under the fence lock. A duplicate MANUAL drive waits
    on the leader notify (no timed polling) and then reads the receipt."""
    from .archive_writer import ArchiveWriter
    from .incorrect_match_journal import IncorrectMatchJournal

    clock = _Clock()
    with tempfile.TemporaryDirectory() as d:
        arb, _, _, hist, _, _, registry = _setup(clock, d, block=False)
        writer = ArchiveWriter(hist, os.path.join(d, "pending-fence.sqlite3"), clock=clock)
        assert writer.recover()
        arb.archive_writer = writer
        submitted = threading.Event()
        release = threading.Event()
        calls = []

        class BlockingQueue:
            def submit(self, **kw):
                calls.append(kw)
                submitted.set()
                assert release.wait(timeout=15), "fence test never released"
                return {"proposal_id": "rev-fence"}

        arb.review_queue = BlockingQueue()
        try:
            # Seed one archived-but-not-reviewed report straight in the journal
            # so both drives target the review phase of the same id.
            j = IncorrectMatchJournal(registry + ".incorrect-match-journal.sqlite3")
            rid = "imr-fence-1"
            j.create({"report_id": rid, "opp_key": "fence:key", "episode_since": clock.t,
                      "fingerprint": "x", "pair_key": "fence:key", "author": "op",
                      "note": "fence", "reported_at": clock.t, "created_at": clock.t,
                      "updated_at": clock.t,
                      "payload": {"opportunity": {"legs": [], "event": {}}, "native_events": []},
                      "finish_rows": [], "archive_batch_id": "im-fence-1", "attempt_id": None})
            j.update_phase(rid, override_done=True, archived=True)
            # No sqlite IO under the fence: _imj_read explodes while held —
            # proves tick/drain paths do zero timed reads under the lock, and
            # the manual follower's receipt read happens outside it.
            real_read = arb._imj_read
            guard = {"on": False}

            def guarded_read(*a, **kw):
                if guard["on"]:
                    raise AssertionError("sqlite read while fence held (timed polling)")
                return real_read(*a, **kw)

            arb._imj_read = guarded_read
            manual = {}

            def manual_drive():
                try:
                    manual["out"] = arb._im_drive(rid, replayed=False)
                except BaseException as e:  # noqa: BLE001
                    manual["error"] = e

            follower = {}

            def manual_follower():
                try:
                    follower["out"] = arb._im_drive(rid, replayed=True)
                except BaseException as e:  # noqa: BLE001
                    follower["error"] = e

            tick_checked = threading.Event()
            tick_continue = threading.Event()
            real_drive = arb._im_drive
            tick_results = []

            def after_drain_check(report_id, **kwargs):
                if kwargs.get("background"):
                    tick_checked.set()
                    assert tick_continue.wait(10)
                result = real_drive(report_id, **kwargs)
                if kwargs.get("background"):
                    tick_results.append(result)
                return result

            arb._im_drive = after_drain_check
            t_tick = threading.Thread(target=arb._im_drain_pending, daemon=True)
            t_tick.start()
            assert tick_checked.wait(10), "tick must pass the initial in-flight check"
            t_manual = threading.Thread(target=manual_drive, daemon=True)
            t_manual.start()
            assert submitted.wait(timeout=15), "manual review submit never started"
            assert rid in arb._im_review_inflight
            # Duplicate manual drive: waits on notify, then reads receipt.
            t_follower = threading.Thread(target=manual_follower, daemon=True)
            t_follower.start()
            t_follower.join(timeout=0.4)
            assert t_follower.is_alive(), "manual follower must wait for the leader receipt"
            # Now parked on the notify: prove no sqlite read happens under the
            # fence by arming the guard and confirming the thread stays parked
            # (a timed poll would trip the guard and die).
            guard["on"] = True
            t_follower.join(timeout=0.4)
            assert t_follower.is_alive() and "error" not in follower, follower
            guard["on"] = False
            tick_continue.set()
            t_tick.join(5)
            assert not t_tick.is_alive(), "tick waited behind manual submission after its initial check"
            assert len(tick_results) == 1 and not tick_results[0]["ok"], tick_results
            assert len(calls) == 1, ("tick re-entered the manual submit", calls)
            jrow = j.get(rid)
            assert not jrow["review_done"] and jrow["review_claimed"], jrow
            release.set()
            t_manual.join(timeout=15)
            t_follower.join(timeout=15)
            t_tick.join(timeout=15)
            assert not t_manual.is_alive() and not t_follower.is_alive(), "deadlock"
            assert "error" not in manual and "error" not in follower, (manual, follower)
            assert manual["out"]["ok"] and manual["out"]["review_id"] == "rev-fence", manual
            assert follower["out"]["ok"] and follower["out"]["review_id"] == "rev-fence", follower
            assert len(calls) == 1, ("duplicate manual re-submitted", calls)
            assert j.get(rid)["review_done"]
        finally:
            release.set()
            writer.close()
            hist.close()


def run() -> None:
    # Každý test si registráciu vytvára v TemporaryDirectory; config patch musí trvať
    # počas celého testu, preto ho držíme tu okolo všetkých troch (registry sa líšia podľa tmp).
    import tempfile as _tf
    _outer = _tf.TemporaryDirectory()
    _reg = str(Path(_outer.name) / "registry.sqlite3")
    MatchStore(_reg).close()
    with patch.object(config, "MATCH_STORE_FILE", _reg):
        test_direct_mutations_blocked_before_effects()
        test_controls_pass_after_ram_drains()
        test_http_mutations_blocked_until_drain()
        test_atomic_admission_writer_barrier()
        test_admission_blocks_when_ram_or_closed()
        test_writer_clear_rechecks_under_lock()
        test_operator_mutations_real_writer_noop_when_ram_blocked()
        test_promote_check_revision_fields()
        test_manual_revalidation_admitted_before_dispatch()
        test_promote_rechecks_evidenced_run()
        test_incorrect_match_episode_refence()
        test_incorrect_match_writer_flips_during_lookup()
        test_operator_end_enqueue_error_keeps_backpressure()
        test_operator_end_retry_loses_reserve_after_admission()
        test_operator_end_precedes_successor_in_durable_fifo()
        test_report_successor_before_original_ack()
        test_locked_review_queue_survives_tick_prune_and_restart()
        test_report_drive_releases_locks_during_review_submit()
        test_held_drain_prioritizes_unarchived_over_review_only()
        test_stale_review_claimed_recovers_after_hard_crash()
        test_drain_fair_bounded_keyset_over_permanent_failures()
        test_tick_never_waits_behind_inflight_manual_review()
    _outer.cleanup()


if __name__ == "__main__":
    import sys as _sys_main
    if "--im-crash-driver" in _sys_main.argv:
        _crash_driver_main()
    else:
        run()
        print("archive mutations RAM admission tests OK")
