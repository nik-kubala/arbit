"""Thread-gate testy životného cyklu ArbSearch (arb.py start/stop/_loop):

konkurentný start() počas finalizácie stop() (vrátane timeoutu), pri fatálnom
exit-e workera a pri RAM-gate exit-e musí byť odmietnutý PRED akoukoľvek
mutáciou (params/revalidator/beh), kým odchádzajúce vlákno nedobehne do
finally (arbitrárne `_thread=None`). Po finalizácii je čistý reštart s novým
vláknom povolený. Všetky synchronizácie sú cez Event/bariéry (blokované
run_once/fail/close_all stubmi), žiadny sleep-gembling."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

from .tests import _Clock


class _Compare:
    """compare stub: počíta begin/end, failed() má voliteľný blokujúci hook."""

    def __init__(self):
        self.run = None
        self.begins = 0
        self.ends = 0
        self.failed_calls: list = []
        self.on_failed = None

    def begin(self, state, now, lanes):
        self.begins += 1
        self.run = {"id": f"run{self.begins}", "started": now, "ended": None, "updated": now}

    def end(self, now):
        self.ends += 1
        return {"id": "ended", "started": now, "ended": now, "updated": now}

    def record(self, now):
        return self.run

    def failed(self, lane, err):
        self.failed_calls.append((lane, err))
        if self.on_failed is not None:
            self.on_failed()


class _Writer:
    """Minimálny writer stub: ram_pending prepínač pre RAM gate, inak no-op True."""

    def __init__(self):
        self.ram_pending = 0
        self.submissions = 0

    def write(self, rows, *, batch_id=None):
        self.submissions += 1
        return True

    def save_run(self, record):
        self.submissions += 1
        return True


def _make_arb(clock, *, writer=None):
    from .arb import ArbSearch
    arb = ArbSearch.__new__(ArbSearch)
    arb.hub = SimpleNamespace(arb_books=lambda: ({"FA": {"BookA"}, "FB": {"BookB"}}, []))
    arb._clock = clock
    arb.history = None
    arb.archive_writer = writer
    arb._lock = threading.Lock()
    arb._stats_lock = threading.Lock()
    arb._wake = threading.Event()
    arb._thread = None
    arb._worker_stopping = False
    arb.running = False
    arb.error = None
    arb.interval = 0.05
    arb._saved_run = 0.0
    arb.lanes = {}
    arb.compare = _Compare()
    arb.params = {}
    arb.profiles = SimpleNamespace(snapshot=lambda: {})
    arb.revalidator = SimpleNamespace(min_profit_pct=111.0, _total_stake=222.0)
    arb.started_at = arb.stopped_at = None
    return arb


def _wait_until(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return False


def _snapshot(arb):
    """Mutovateľný stav, ktorý odmietnutý start() nesmie zmeniť."""
    return (dict(arb.params), arb.revalidator.min_profit_pct, arb.revalidator._total_stake,
            arb.compare.begins, arb.compare.ends, arb._thread)


def _counting_run_once(arb):
    ticks = {"n": 0}
    arb.run_once = lambda: ticks.__setitem__("n", ticks["n"] + 1) or 0.0  # type: ignore[method-assign]
    return ticks


def _clean_restart(arb, old_thread, ticks=None):
    ok, why = arb.start(min_profit=2.0)
    assert ok is True, why
    assert arb._thread is not None and arb._thread is not old_thread and arb._thread.is_alive()
    assert arb.params["min_profit"] == 2.0 and arb.revalidator.min_profit_pct == 2.0
    if ticks is not None:
        assert _wait_until(lambda: ticks["n"] >= 1), "nový worker netickuje"
    assert arb.stop(join_timeout=5.0) is True
    assert arb._thread is None and arb.running is False


def test_start_rejected_during_stop_finalization() -> None:
    """stop() beží (join čaká na blokovaný tick): konkurentný start() je
    okamžite odmietnutý bez mutácií; po dobehnutí stopu čistý reštart."""
    clock = _Clock()
    arb = _make_arb(clock)
    entered, release = threading.Event(), threading.Event()
    stop_result: list = []
    stopper = None
    try:
        def blocking_run_once():
            entered.set()
            release.wait(timeout=10)
            return 0.0

        arb.run_once = blocking_run_once  # type: ignore[method-assign]
        ok, why = arb.start(min_profit=1.0, stake=10.0)
        assert ok is True, why
        old_thread = arb._thread
        assert entered.wait(timeout=5), "worker nevstúpil do ticku"

        def do_stop():
            stop_result.append(arb.stop(join_timeout=10.0))

        stopper = threading.Thread(target=do_stop, daemon=True, name="test-stopper")
        stopper.start()
        assert _wait_until(lambda: not arb.running), "stop nenastavil running=False"

        base = _snapshot(arb)
        ok, _msg = arb.start(min_profit=9.9, stake=99.0)
        assert ok is False, "konkurentný start počas finalizácie stopu sa povolil"
        assert _snapshot(arb) == base, "odmietnutý start zmutoval params/revalidator/beh"

        release.set()
        stopper.join(timeout=5)
        assert stop_result == [True], stop_result
        assert arb._thread is None and not old_thread.is_alive()

        ticks = _counting_run_once(arb)
        _clean_restart(arb, old_thread, ticks)
    finally:
        release.set()
        if stopper is not None:
            stopper.join(timeout=5)
        try:
            arb.stop(join_timeout=2.0)
        except Exception:
            pass


def test_start_rejected_after_stop_timeout_until_worker_exits() -> None:
    """stop() timeout: worker žije ďalej (running=False, finalizácia beží) —
    start() odmietnutý bez mutácií; až po skutočnom exit-e vlákna reštart."""
    clock = _Clock()
    arb = _make_arb(clock)
    entered, release = threading.Event(), threading.Event()
    try:
        def blocking_run_once():
            entered.set()
            release.wait(timeout=10)
            return 0.0

        arb.run_once = blocking_run_once  # type: ignore[method-assign]
        ok, why = arb.start(min_profit=1.0)
        assert ok is True, why
        old_thread = arb._thread
        assert entered.wait(timeout=5), "worker nevstúpil do ticku"

        assert arb.stop(join_timeout=0.2) is False, "blokovaný worker mal stop timeoutnúť"
        assert old_thread.is_alive() and arb.running is False

        base = _snapshot(arb)
        ok, _msg = arb.start(min_profit=9.9)
        assert ok is False, "start pred finalizáciou timeoutnutého stopu sa povolil"
        assert _snapshot(arb) == base, "odmietnutý start zmutoval params/revalidator/beh"
        assert arb._thread is old_thread

        release.set()
        assert _wait_until(lambda: arb._thread is None), "worker po timeoute nikdy nedobehol"
        assert not old_thread.is_alive()

        ticks = _counting_run_once(arb)
        _clean_restart(arb, old_thread, ticks)
    finally:
        release.set()
        try:
            arb.stop(join_timeout=2.0)
        except Exception:
            pass


def test_stale_stop_does_not_claim_successor() -> None:
    """Stale stop(): oneskorený stop() vlákna A po admisii successorа B
    (nový worker, running=True) nesmie B označiť za stopped ani prepísať
    jeho error; B ostáva claimnutý a bežiaci do svojho vlastného stopu."""
    clock = _Clock()
    arb = _make_arb(clock)
    entered_a, release_a = threading.Event(), threading.Event()
    entered_b, release_b = threading.Event(), threading.Event()
    stop_a_result: list = []
    stopper = None
    try:
        def blocking_a():
            entered_a.set()
            release_a.wait(timeout=10)
            return 0.0

        arb.run_once = blocking_a  # type: ignore[method-assign]
        ok, why = arb.start(min_profit=1.0)
        assert ok is True, why
        thread_a = arb._thread
        assert entered_a.wait(timeout=5), "worker A nevstúpil do ticku"

        # Timeoutnutý stop A: A žije ďalej, running=False, flag zdvihnutý.
        assert arb.stop(join_timeout=0.2) is False
        assert thread_a.is_alive() and arb.running is False

        # Oneskorený (stale) stop A v samostatnom vlákne: A je ešte blokovaný
        # v ticku, takže stale stop skončí v join-e na A.
        def do_stale_stop():
            stop_a_result.append(arb.stop(join_timeout=5.0))

        stopper = threading.Thread(target=do_stale_stop, daemon=True, name="test-stale-stopper")
        stopper.start()
        assert _wait_until(lambda: arb._worker_stopping), "stale stop nenastavil flag"

        # Uvoľni A, počkaj na jeho finally, pripusti successor B.
        release_a.set()
        assert _wait_until(lambda: arb._thread is None), "A nikdy nedobehol do finally"
        thread_a.join(timeout=5)
        assert not thread_a.is_alive()

        def blocking_b():
            entered_b.set()
            release_b.wait(timeout=10)
            return 0.0

        arb.run_once = blocking_b  # type: ignore[method-assign]
        ok, why = arb.start(min_profit=2.0)
        assert ok is True, why
        thread_b = arb._thread
        assert thread_b is not thread_a and thread_b.is_alive()
        base_b = _snapshot(arb)
        assert arb.running is True and arb.error is None
        assert entered_b.wait(timeout=5), "worker B nevstúpil do ticku"

        # Stale stop dobehne (A je mŕtve): join vráti okamžite; claim guard
        # nesmie prepísať successor stav ani B zobudiť/označiť za stopped.
        stopper.join(timeout=5)
        assert stop_a_result == [True], stop_a_result
        assert arb.running is True and arb.error is None, (arb.running, arb.error)
        assert arb._thread is thread_b and thread_b.is_alive()
        assert _snapshot(arb) == base_b, "stale stop zmutoval successor stav"

        release_b.set()
        assert arb.stop(join_timeout=5.0) is True
        assert arb._thread is None and arb.running is False
    finally:
        release_a.set()
        release_b.set()
        if stopper is not None:
            stopper.join(timeout=5)
        try:
            arb.stop(join_timeout=2.0)
        except Exception:
            pass

def test_start_rejected_during_fatal_exit_then_clean_restart() -> None:
    """Fatálny exit: worker je v cleanup-e (_worker_fatal) a potom zaparkovaný
    v compare.failed (bez _lock) — start() odmietnutý bez mutácií; po exit-e
    vlákna čistý reštart."""
    clock = _Clock()
    arb = _make_arb(clock)
    cleanup_entered, release_cleanup = threading.Event(), threading.Event()
    failed_entered, release_failed = threading.Event(), threading.Event()
    starter_result: list = []
    starter = None
    try:
        close_calls = {"n": 0}

        def close_all(now, why, **kw):
            close_calls["n"] += 1
            if close_calls["n"] == 1:
                cleanup_entered.set()
                release_cleanup.wait(timeout=10)
            return []

        arb.lanes = {"A": SimpleNamespace(close_all=close_all)}

        def on_failed():
            failed_entered.set()
            release_failed.wait(timeout=10)

        arb.compare.on_failed = on_failed
        arb.run_once = lambda: 0.0  # type: ignore[method-assign]
        arb.running = True
        worker_ref: dict = {}

        def bad_save_run(now, force=False):
            if threading.current_thread() is worker_ref.get("thread"):
                raise RuntimeError("boom-save")

        arb._save_run = bad_save_run  # type: ignore[method-assign]
        worker = threading.Thread(target=arb._loop, daemon=True, name="test-arb-fatal")
        worker_ref["thread"] = worker
        arb._thread = worker
        worker.start()
        assert cleanup_entered.wait(timeout=5), "worker nevstúpil do fatal cleanupu"

        def do_start():
            try:
                starter_result.append(arb.start(min_profit=9.9))
            except Exception as e:  # noqa: BLE501 - výsledok štartu zachytiť, nie zhltnúť
                starter_result.append(e)

        starter = threading.Thread(target=do_start, daemon=True, name="test-starter-fatal")
        starter.start()
        release_cleanup.set()
        assert failed_entered.wait(timeout=5), "worker sa nezaparkoval v compare.failed"
        assert _wait_until(lambda: not starter.is_alive()), "start počas fatal exitu sa zasekol"

        assert starter_result and starter_result[0][0] is False, starter_result
        assert arb.params == {}, arb.params
        assert arb.revalidator.min_profit_pct == 111.0 and arb.revalidator._total_stake == 222.0
        assert arb.compare.begins == 0, arb.compare.begins
        assert arb._thread is worker

        release_failed.set()
        assert _wait_until(lambda: arb._thread is None), "fatálny worker nedobehol do finally"
        worker.join(timeout=5)
        assert not worker.is_alive() and arb.running is False
        assert "RuntimeError" in (arb.error or ""), arb.error

        arb.compare.on_failed = None
        arb._save_run = lambda now, force=False: None  # type: ignore[method-assign]
        ticks = _counting_run_once(arb)
        _clean_restart(arb, worker, ticks)
    finally:
        release_cleanup.set()
        release_failed.set()
        if starter is not None:
            starter.join(timeout=5)
        try:
            arb.stop(join_timeout=2.0)
        except Exception:
            pass


def test_start_rejected_during_ram_gate_exit_then_clean_restart() -> None:
    """RAM-gate exit: worker je zaparkovaný v compare.failed počas
    _archive_gate_stop (bez _lock) — start() okamžite odmietnutý bez mutácií;
    po odblokovaní a uzdravení RAM stavu čistý reštart."""
    clock = _Clock()
    writer = _Writer()
    arb = _make_arb(clock, writer=writer)
    failed_entered, release_failed = threading.Event(), threading.Event()
    starter_result: list = []
    starter = None
    worker = None
    try:
        failed_calls = {"n": 0}

        def on_failed():
            failed_calls["n"] += 1
            if failed_calls["n"] == 1:
                failed_entered.set()
                release_failed.wait(timeout=10)

        arb.compare.on_failed = on_failed
        arb.run_once = lambda: 0.0  # type: ignore[method-assign]
        writer.ram_pending = 1
        arb.running = True
        worker = threading.Thread(target=arb._loop, daemon=True, name="test-arb-gate")
        arb._thread = worker
        worker.start()
        assert failed_entered.wait(timeout=5), "worker nevstúpil do gate-stopu"

        def do_start():
            try:
                starter_result.append(arb.start(min_profit=9.9))
            except Exception as e:  # noqa: BLE501 - výsledok štartu zachytiť, nie zhltnúť
                starter_result.append(e)

        starter = threading.Thread(target=do_start, daemon=True, name="test-starter-gate")
        starter.start()
        assert _wait_until(lambda: not starter.is_alive(), timeout=2.0), \
            "start počas RAM-gate exitu sa mal okamžite odmietnuť, nie čakať na zámkoch"

        assert starter_result and starter_result[0][0] is False, starter_result
        assert arb.params == {}, arb.params
        assert arb.revalidator.min_profit_pct == 111.0 and arb.revalidator._total_stake == 222.0
        assert arb.compare.begins == 0, arb.compare.begins
        assert arb._thread is worker

        release_failed.set()
        assert _wait_until(lambda: arb._thread is None), "gate worker nedobehol do finally"
        worker.join(timeout=5)
        assert not worker.is_alive() and arb.running is False

        writer.ram_pending = 0
        arb.compare.on_failed = None
        ticks = _counting_run_once(arb)
        _clean_restart(arb, worker, ticks)
    finally:
        release_failed.set()
        writer.ram_pending = 0
        if starter is not None:
            starter.join(timeout=5)
        try:
            arb.stop(join_timeout=2.0)
        except Exception:
            pass


def test_start_ram_flip_during_eligibility_no_side_effects() -> None:
    """Deterministický RAM flip počas eligibility(): druhý RAM recheck pod
    _lock v start() odmietne PRED params/revalidator/_end_run/_begin_run —
    žiadny vedľajší efekt, žiadny nový worker, žiadne submissions."""
    clock = _Clock()
    writer = _Writer()
    arb = _make_arb(clock, writer=writer)
    arb.run_once = lambda: 0.0  # type: ignore[method-assign]
    real_books = arb.hub.arb_books

    def flipping_books():
        writer.ram_pending = 1
        return real_books()

    arb.hub = SimpleNamespace(arb_books=flipping_books)
    try:
        base = _snapshot(arb)
        ok, why = arb.start(min_profit=9.9, stake=99.0)
        assert ok is False, why
        assert "RAM" in why, why
        assert _snapshot(arb) == base, "RAM flip počas eligibility zmutoval params/revalidator/beh"
        assert arb._thread is None and arb.running is False
        assert writer.submissions == 0, writer.submissions
        assert arb.compare.begins == 0 and arb.compare.ends == 0
    finally:
        writer.ram_pending = 0
        try:
            arb.stop(join_timeout=2.0)
        except Exception:
            pass
def _callback_arb(clock, writer):
    from .tests_blocked_capture import _check, _comp, _fake_record_factory, _inp, _make_lane, _sb
    from .revalidator import _opp_fingerprint
    _hub_, arb, lane = _make_lane(clock, history=None)
    arb.hub = SimpleNamespace(arb_books=lambda: ({"FA": {"BookA"}, "FB": {"BookB"}}, []))
    arb.archive_writer = writer
    arb.history = None
    arb.running = True
    arb.error = None
    arb.compare = _Compare()
    arb.profiles = SimpleNamespace(snapshot=lambda: {}, state={"revision": 1})
    arb._record = _fake_record_factory(clock)
    arb._block_reason = lambda *a: None
    arb._verified_confidence = lambda sb: {"score": 100, "pairs": []}
    arb._why = lambda o, n: "gone"
    arb._why_cause = lambda o, n: "below_threshold"
    lane.profile = {"name": "p", "version": 1, "digest": "d"}
    arb._meta = lambda lane_, inp: {"lane": lane_.key,
                                    "profile": {"name": "p", "version": 1, "digest": "d"},
                                    "config_revision": 1, "input": inp or {"seq": 1, "digest": "d"}}
    arb.lanes = {"A": lane}
    sb = _sb(clock)
    sb.key = "opp-cb"
    lane.apply(_comp([(sb, False, 300.0, None)]), _inp(clock.t), _check(clock.t))
    reval = {"opp_key": "opp-cb", "key": "opp-cb", "status": "confirmed",
             "confirmed_profit": 5.0, "completed_at": clock.t + 1,
             "fingerprint": _opp_fingerprint(lane.opps["opp-cb"]),
             "episode_since": lane.opps["opp-cb"]["active_since"],
             "generation": 1, "allocation": {"valid": True, "guarantee_safe": True},
             "legs": []}
    return arb, lane, reval


def test_revalidation_write_failure_claims_current_worker_before_start() -> None:
    """Write failure in the callback must claim stopping/wake under _lock
    before a concurrent start can adopt the retiring worker."""
    clock = _Clock()
    write_entered, fail_release = threading.Event(), threading.Event()

    class BlockingWriter(_Writer):
        def write(self, rows, *, batch_id=None):
            self.submissions += len(rows)
            write_entered.set()
            assert fail_release.wait(timeout=10)
            raise ValueError("boom-callback")

    writer = BlockingWriter()
    arb, lane, reval = _callback_arb(clock, writer)
    arb.interval = 1.0
    hold = threading.Event()
    def owned_loop():
        assert hold.wait(timeout=10)
        arb._loop()

    worker = threading.Thread(target=owned_loop, daemon=True, name="retiring-callback-worker")
    arb._thread = worker
    arb._set_worker_owner(worker)
    worker.start()
    starter_result: list = []
    starter = None
    try:
        callback = threading.Thread(target=lambda: arb._on_revalidation_transition(reval),
                                    daemon=True, name="test-revalidation-callback")
        callback.start()
        assert write_entered.wait(timeout=5), "callback never entered writer"

        def do_start():
            try:
                starter_result.append(arb.start(min_profit=9.9))
            except Exception as e:  # noqa: BLE001
                starter_result.append(e)

        starter = threading.Thread(target=do_start, daemon=True, name="test-callback-starter")
        starter.start()

        # Callback holds _lock while writer blocks. Prompt rejection through the
        # lock-free retiring precheck is valid (no wait on _lock, no adoption);
        # blocking until the claim lands is also valid. Either way the result
        # must be (False, reason), never a new worker.
        fail_release.set()
        callback.join(timeout=5)
        assert not callback.is_alive()
        assert _wait_until(lambda: not starter.is_alive()), "start after callback failure hung"
        assert starter_result and isinstance(starter_result[0], tuple) and starter_result[0][0] is False, starter_result
        assert "zastavuje" in starter_result[0][1], starter_result
        assert arb._worker_stopping is True
        assert arb._thread is worker and worker.is_alive()
        assert arb.compare.begins == 0 and arb.compare.ends == 0
        assert "ValueError" in (arb.error or "") and arb.running is False
        # Positive control: after the retiring worker exits, a clean restart works.
        hold.set()
        worker.join(timeout=5)
        assert not worker.is_alive()
        assert arb._thread is None and not arb._worker_stopping
        ticked = threading.Event()
        arb.run_once = lambda: ticked.set() or 0.0  # type: ignore[method-assign]
        ok, why = arb.start(min_profit=2.0)
        assert ticked.wait(timeout=5) and arb.running and not arb.error
        assert ok is True, why
        assert arb.stop(join_timeout=5.0) is True
    finally:
        fail_release.set()
        hold.set()
        if starter is not None:
            starter.join(timeout=5)
        try:
            arb.stop(join_timeout=2.0)
        except Exception:
            pass


def test_late_old_run_callback_ignored_after_successor_redispatch_same_worker() -> None:
    """Old A callback with identical fp/episode/generation must be fenced by
    its dispatch run even when successor B reuses the same worker and the
    latest _reval_runs[key] has been overwritten with B."""
    clock = _Clock()
    written: list = []

    class RecordingWriter(_Writer):
        def write(self, rows, *, batch_id=None):
            self.submissions += 1
            written.extend(list(rows))
            return True

    writer = RecordingWriter()
    arb, lane, reval_a = _callback_arb(clock, writer)
    hold = threading.Event()
    worker = threading.Thread(target=lambda: hold.wait(timeout=10), daemon=True, name="shared-arb-worker")
    worker.start()
    arb._thread = worker
    arb._set_worker_owner(worker)
    arb._reval_runs = {"opp-cb": "runA"}
    arb._reval_last = {}
    try:
        ok, why = arb.start(min_profit=2.0)
        assert ok is True, why
        assert arb._thread is worker
        run_b = arb.compare.run["id"]
        assert run_b != "runA"
        # Successor admits the same native opportunity before the old callback lands.
        arb._reval_runs["opp-cb"] = run_b
        before = list(written)
        arb._on_revalidation_transition({**reval_a, "run_id": "runA", "worker_id": arb._worker_id})
        assert written == before, written
        assert arb.running is True and arb.error is None, (arb.running, arb.error)
        assert arb._reval_last.get("opp-cb") is None, arb._reval_last
        arb._on_revalidation_transition({**reval_a, "run_id": run_b, "worker_id": arb._worker_id})
        assert len(written) == len(before) + 1, written
        assert written[-1][1] == run_b, written[-1]
        assert worker.is_alive()
        hold.set()
        worker.join(timeout=5)
    finally:
        try:
            arb.stop(join_timeout=2.0)
        except Exception:
            pass


def test_old_callback_write_failure_does_not_demote_successor() -> None:
    """A late failure tagged to run A is ignored for successor B even when
    B shares the same worker: B stays running, error-free and claimable."""
    clock = _Clock()
    written: list = []

    class SelectiveWriter(_Writer):
        def write(self, rows, *, batch_id=None):
            self.submissions += 1
            if rows and rows[0][1] == "runA":
                raise ValueError("boom-old-run")
            written.extend(list(rows))
            return True

    writer = SelectiveWriter()
    arb, lane, reval_a = _callback_arb(clock, writer)
    hold = threading.Event()
    worker = threading.Thread(target=lambda: hold.wait(timeout=10), daemon=True, name="shared-arb-worker-old-fail")
    worker.start()
    arb._thread = worker
    arb._set_worker_owner(worker)
    arb._reval_runs = {"opp-cb": "runA"}
    arb._reval_last = {}
    try:
        ok, why = arb.start(min_profit=2.0)
        assert ok is True, why
        run_b = arb.compare.run["id"]
        arb._reval_runs["opp-cb"] = run_b
        arb._on_revalidation_transition({**reval_a, "run_id": "runA", "worker_id": arb._worker_id})
        assert written == [], written
        assert arb.running is True and arb.error is None, (arb.running, arb.error)
        assert arb._worker_stopping is False
        assert arb._thread is worker
        assert worker.is_alive()
        hold.set()
        worker.join(timeout=5)
    finally:
        try:
            arb.stop(join_timeout=2.0)
        except Exception:
            pass


def test_successful_callback_keeps_preexisting_stopping() -> None:
    """A successful callback must never reopen admission: a stopping flag set
    before the callback (concurrent stop/fatal) stays set after a good write."""
    clock = _Clock()
    written: list = []

    class RecordingWriter(_Writer):
        def write(self, rows, *, batch_id=None):
            self.submissions += 1
            written.extend(list(rows))
            return True

    writer = RecordingWriter()
    arb, lane, reval = _callback_arb(clock, writer)
    hold = threading.Event()
    worker = threading.Thread(target=lambda: hold.wait(timeout=10), daemon=True, name="stopping-worker")
    worker.start()
    arb._thread = worker
    arb._set_worker_owner(worker)
    arb._reval_runs = {"opp-cb": "runA"}
    arb._reval_last = {}
    try:
        ok, why = arb.start(min_profit=2.0)
        assert ok is True, why
        run_b = arb.compare.run["id"]
        arb._worker_stopping = True       # concurrent stop/fatal claimed first
        arb._on_revalidation_transition({**reval, "run_id": run_b, "worker_id": arb._worker_id})
        assert len(written) == 1 and written[0][1] == run_b, written
        assert arb._worker_stopping is True, "successful callback reopened admission"
        ok2, why2 = arb.start(min_profit=9.9)
        assert ok2 is False and "zastavuje" in why2, (ok2, why2)
        assert arb._thread is worker and worker.is_alive()
        hold.set()
        worker.join(timeout=5)
    finally:
        hold.set()
        try:
            arb.stop(join_timeout=2.0)
        except Exception:
            pass



def test_snapshot_exception_after_run_replacement():
    from unittest.mock import patch
    from .arb import log

    arb, _, record = _callback_arb(_Clock(), _Writer())
    release_worker, caught, resume_handler = (threading.Event() for _ in range(3))
    worker = threading.Thread(target=release_worker.wait, daemon=True)
    arb._thread = worker
    arb._set_worker_owner(worker)
    worker.start()
    callback = None
    try:
        assert arb.start()[0]
        old = arb.compare.run["id"]
        record.update(run_id=old, worker_id=arb._worker_id)
        fault = ValueError("snapshot run A")

        def after_unlock(msg, exc_type, exc, **kwargs):
            assert exc is fault and kwargs["exc_info"]
            caught.set()
            assert resume_handler.wait(5)

        with patch.object(arb, "_meta", side_effect=fault), patch.object(log, "error", after_unlock):
            callback = threading.Thread(target=arb._on_revalidation_transition, args=(record,))
            callback.start()
            assert caught.wait(5), "callback never reached its snapshot exception handler"
            assert arb.start()[0]
            successor = arb.compare.run["id"]
            assert successor != old and arb._thread is worker and worker.is_alive()
            resume_handler.set()
            callback.join(5)
        assert not callback.is_alive()
        assert arb.compare.run["id"] == successor and arb.running and arb.error is None
        assert not arb._worker_stopping
    finally:
        resume_handler.set()
        release_worker.set()
        worker.join(5)
        if callback is not None:
            callback.join(5)
        arb.stop()


def run() -> None:
    test_start_rejected_during_stop_finalization()
    test_start_rejected_after_stop_timeout_until_worker_exits()
    test_start_rejected_during_fatal_exit_then_clean_restart()
    test_start_rejected_during_ram_gate_exit_then_clean_restart()
    test_start_ram_flip_during_eligibility_no_side_effects()
    test_stale_stop_does_not_claim_successor()
    test_revalidation_write_failure_claims_current_worker_before_start()
    test_late_old_run_callback_ignored_after_successor_redispatch_same_worker()
    test_old_callback_write_failure_does_not_demote_successor()
    test_snapshot_exception_after_run_replacement()
    test_successful_callback_keeps_preexisting_stopping()
    print("inspector thread-gate tests: OK")


if __name__ == "__main__":
    run()
