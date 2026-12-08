"""Worker-lifecycle testy routovania histórie cez ArchiveWriter (arb.py):
write aj save_run (vrátane revalidation callbacku a finalizácie pri stop) idú
cez writer, keď je injektovaný; retry vlastní writer (flush = procesné
vlákno/bootstrap), nie arb; bez writera priama história failuje poctivo a
nečakaná chyba zastaví worker (running=False + error + cleanup)."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace

from .arb_history import ArbHistory
from .devsource import DevSource
from .tests import _Clock, _hub
from .tests_arb_history import _rec


class FakeWriter:
    """Typed kontrakt ArchiveWriter: write/save_run nikdy nehádžu sqlite chybu
    (queue + False + degraded), flush replayne pending kedykoľvek."""

    def __init__(self, history):
        self.history = history
        self.pending: list[tuple[str, object]] = []
        self.ram: list[tuple[str, object]] = []        # len RAM (dvojitá porucha): durable=False
        self.fail = False          # história nedostupná → durably pending
        self.ram_fail = False      # pending DB nedostupná → ram_pending
        self.last_error: str | None = None
        self.flush_calls = 0
        self.submissions = 0

    @property
    def degraded(self) -> bool:
        return bool(self.pending or self.ram)

    @property
    def status(self) -> str:
        return "failed" if self.ram else "degraded" if self.pending else "ok"

    def pending_count(self) -> int:
        return len(self.pending) + len(self.ram)

    @property
    def ram_pending(self) -> int:
        return len(self.ram)

    import contextlib as _contextlib

    @_contextlib.contextmanager
    def admission(self, what="mutácia archívu"):
        from .archive_writer import ArchiveMutationBlocked
        if self.ram:
            raise ArchiveMutationBlocked(
                f"archív len v RAM (dvojitá porucha) — {what} odmietnuté, kým sa RAM nedrainuje/perzistuje")
        yield

    def health(self) -> dict:
        return {"status": self.status, "pending": self.pending_count(),
                "pending_count": self.pending_count(), "ram_pending": len(self.ram),
                "quarantined": 0, "durable": not self.ram, "last_error": self.last_error,
                "degraded": self.degraded}

    def _queue(self, kind, payload):
        if self.ram_fail or self.ram:
            self.ram.append((kind, payload))
            self.last_error = "RAM-only: pending DB nedostupná"
        else:
            self.pending.append((kind, payload))
            self.last_error = "injected failure"
        return False

    def write(self, rows, *, batch_id=None):
        self.submissions += 1
        if self.ram_fail or self.fail or self.ram:
            return self._queue("write", rows)
        self.flush()
        if self.pending:
            return self._queue("write", rows)
        self.history.write(rows)
        return True

    def save_run(self, record):
        self.submissions += 1
        if self.ram_fail or self.fail or self.ram:
            return self._queue("run", record)
        self.flush()
        if self.pending:
            return self._queue("run", record)
        self.history.save_run(record)
        return True

    def flush(self) -> bool:
        self.flush_calls += 1
        if self.fail or self.ram_fail:
            return False
        while self.ram:                                # FIFO: RAM pred durably pending
            kind, payload = self.ram[0]
            if kind == "write":
                self.history.write(payload)
            else:
                self.history.save_run(payload)
            self.ram.pop(0)
        while self.pending:
            kind, payload = self.pending[0]
            if kind == "write":
                self.history.write(payload)
            else:
                self.history.save_run(payload)
            self.pending.pop(0)
        self.last_error = None
        return True


def _fake_compare(record=None):
    return SimpleNamespace(
        run=None,
        record=lambda now: record,
        end=lambda now: record,
        closed=lambda k, o: None,
        failed=lambda *a: None,
    )


def _make_arb(clock, *, history=None, writer=None, record=None):
    from .arb import ArbSearch
    hub, _ep = _hub(clock, DevSource(clock=clock))
    arb = ArbSearch.__new__(ArbSearch)
    arb.hub = hub
    arb._clock = clock
    arb.history = history
    arb.archive_writer = writer
    arb._lock = threading.Lock()
    arb._stats_lock = threading.Lock()
    arb._wake = threading.Event()
    arb._thread = None
    arb.running = False
    arb.error = None
    arb.interval = 0.05
    arb._saved_run = 0.0
    arb.lanes = {}
    arb.compare = _fake_compare(record)
    return arb


def _wait_until(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


RUN1 = {"id": "run1", "started": 90.0, "ended": None, "updated": 100.0}


def test_write_via_writer_degraded_then_writer_flush_recovers() -> None:
    """write cez writer: porucha -> writer pending + state degraded; retry je
    writer.flush() (vlastní ho proces), nie arb fronta; po uzdravení replay."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        hist = ArbHistory(os.path.join(tmp, "h.sqlite3"), clock=clock)
        writer = FakeWriter(hist)
        writer.fail = True
        arb = _make_arb(clock, history=hist, writer=writer)
        arb._finish([("A", _rec())], None)
        view = arb._archive_health()
        assert view["status"] == "degraded" and view["pending"] == 1 and view["last_error"], view
        assert hist.page("A") == []
        writer.fail = False
        assert writer.flush() is True                  # procesné retry, bez nových zmien
        assert arb._archive_health() == {"status": "ok", "pending": 0, "ram_pending": 0,
                                         "db_pending": 0, "counts_known": True,
                                         "reserve_paused": False, "disk_free_mb": None,
                                         "min_free_mb": None, "quarantined": 0,
                                         "last_error": None}
        assert hist.page("A")
        hist.close()


def test_save_run_via_writer_recovers_on_flush() -> None:
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        hist = ArbHistory(os.path.join(tmp, "h.sqlite3"), clock=clock)
        writer = FakeWriter(hist)
        writer.fail = True
        arb = _make_arb(clock, history=hist, writer=writer, record=dict(RUN1))
        arb._save_run(clock.t, force=True)
        view = arb._archive_health()
        assert view["status"] == "degraded" and view["pending"] == 1, view
        assert hist.runs() == []
        writer.fail = False
        writer.flush()
        assert arb._archive_health()["status"] == "ok"
        assert [r["id"] for r in hist.runs()] == ["run1"]
        hist.close()


def test_callback_write_routes_through_writer() -> None:
    """Revalidation callback cez writer.write (nie priamo do histórie)."""
    from .tests_blocked_capture import _check, _comp, _fake_record_factory, _inp, _make_lane, _sb
    from .revalidator import _opp_fingerprint

    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        hist = ArbHistory(os.path.join(tmp, "h.sqlite3"), clock=clock)
        writer = FakeWriter(hist)
        _hub_, arb, lane = _make_lane(clock, history=hist)
        arb.archive_writer = writer
        arb.compare = SimpleNamespace(run=None)
        arb._record = _fake_record_factory(clock)
        arb._block_reason = lambda *a: None
        arb._verified_confidence = lambda sb: {"score": 100, "pairs": []}
        arb._why = lambda o, n: "gone"; arb._why_cause = lambda o, n: "below_threshold"
        lane.profile = {"name": "p", "version": 1, "digest": "d"}
        arb._meta = lambda lane_, inp: {"lane": lane_.key,
                                       "profile": {"name": "p", "version": 1, "digest": "d"},
                                       "config_revision": 1, "input": inp or {"seq": 1, "digest": "d"}}
        arb.lanes = {"A": lane}
        sb = _sb(clock); sb.key = "opp-cb"
        lane.apply(_comp([(sb, False, 300.0, None)]), _inp(clock.t), _check(clock.t))
        fp = _opp_fingerprint(lane.opps["opp-cb"])
        writer.fail = True
        arb._on_revalidation_transition(
            {"opp_key": "opp-cb", "key": "opp-cb", "status": "confirmed", "confirmed_profit": 5.0,
             "completed_at": clock.t + 1, "fingerprint": fp, "generation": 1,
             "allocation": {"valid": True, "guarantee_safe": True}, "legs": []})
        assert writer.pending_count() == 1, writer.pending
        assert arb._archive_health()["status"] == "degraded"
        assert getattr(arb, "error", None) is None   # writer queue ≠ fatálna chyba
        writer.fail = False
        writer.flush()
        page = hist.page("A")
        assert page and page[0].get("revalidation", {}).get("status") == "confirmed", page
        hist.close()


def test_writer_programmer_error_stops_worker_visibly() -> None:
    """Writer hádže (programátorská chyba): callback ju neschová — error je
    nastavený a running=False (fatálne, viditeľné), nie tichá strata."""
    from .tests_blocked_capture import _check, _comp, _fake_record_factory, _inp, _make_lane, _sb
    from .revalidator import _opp_fingerprint

    class ExplodingWriter(FakeWriter):
        def write(self, rows, *, batch_id=None):
            raise ValueError("neserializovateľný payload")

    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        hist = ArbHistory(os.path.join(tmp, "h.sqlite3"), clock=clock)
        _hub_, arb, lane = _make_lane(clock, history=hist)
        arb.archive_writer = ExplodingWriter(hist)
        arb.running = True
        arb.compare = SimpleNamespace(run=None)
        arb._record = _fake_record_factory(clock)
        arb._block_reason = lambda *a: None
        arb._verified_confidence = lambda sb: {"score": 100, "pairs": []}
        arb._why = lambda o, n: "gone"; arb._why_cause = lambda o, n: "below_threshold"
        lane.profile = {"name": "p", "version": 1, "digest": "d"}
        arb._meta = lambda lane_, inp: {"lane": lane_.key,
                                       "profile": {"name": "p", "version": 1, "digest": "d"},
                                       "config_revision": 1, "input": inp or {"seq": 1, "digest": "d"}}
        arb.lanes = {"A": lane}
        sb = _sb(clock); sb.key = "opp-cb"
        lane.apply(_comp([(sb, False, 300.0, None)]), _inp(clock.t), _check(clock.t))
        fp = _opp_fingerprint(lane.opps["opp-cb"])
        arb._on_revalidation_transition(
            {"opp_key": "opp-cb", "key": "opp-cb", "status": "confirmed", "confirmed_profit": 5.0,
             "completed_at": clock.t + 1, "fingerprint": fp, "generation": 1,
             "allocation": {"valid": True, "guarantee_safe": True}, "legs": []})
        assert arb.running is False and "ValueError" in (arb.error or ""), (arb.running, arb.error)
        hist.close()


def test_direct_history_honest_failure_no_buffer() -> None:
    """Bez writera (priame testy): sqlite chyba z history.write propaguje
    úprimne volajúcemu — arb nevytvára druhú spool frontu."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        hist = ArbHistory(os.path.join(tmp, "h.sqlite3"), clock=clock)
        arb = _make_arb(clock, history=hist)
        con = hist._con
        con.execute("CREATE TEMP TRIGGER boom BEFORE INSERT ON episodes "
                    "BEGIN SELECT RAISE(ABORT, 'boom'); END")
        con.commit()
        try:
            arb._finish([("A", _rec())], None)
            raise AssertionError("priamy zápis mal zlyhať úprimne")
        except sqlite3.IntegrityError:
            pass
        con.execute("DROP TRIGGER boom"); con.commit()
        arb._finish([("A", _rec())], None)             # po uzdravení priamy zápis ide
        assert hist.page("A")
        hist.close()


def test_real_thread_with_writer_survives_and_stop_is_clean() -> None:
    """Skutočný worker + writer v poruche: thread žije (writer queue-uje),
    po uzdravení writer.flush() (procesné retry) vyprázdni frontu aj po
    stop() workera; running odráža realitu."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        hist = ArbHistory(os.path.join(tmp, "h.sqlite3"), clock=clock)
        writer = FakeWriter(hist)
        writer.fail = True
        arb = _make_arb(clock, history=hist, writer=writer, record=dict(RUN1))
        ticks = {"n": 0}

        def run_once_stub():
            ticks["n"] += 1
            return 0.0

        arb.run_once = run_once_stub                   # type: ignore[method-assign]
        arb.running = True
        arb._thread = threading.Thread(target=arb._loop, daemon=True, name="test-arb")
        _thread = arb._thread
        _thread.start()
        assert _wait_until(lambda: ticks["n"] >= 3), "worker netickuje"
        arb._finish([("A", _rec())], None)             # zmena počas poruchy → writer queue
        assert _thread.is_alive() and arb.running is True
        assert writer.pending_count() >= 1
        assert arb.stop(join_timeout=5.0) is True
        assert not _thread.is_alive() and arb.running is False
        writer.fail = False
        assert writer.flush() is True                  # retry aj po stopnutí workera
        assert hist.page("A") and [r["id"] for r in hist.runs()] == ["run1"]
        hist.close()


def test_unexpected_worker_fault_stops_with_cleanup() -> None:
    """Nečakaná chyba mimo run_once guardy (save_run priamej histórie hádže):
    _loop zachytí, nastaví running=False+error, uzavrie lanes a thread skončí."""
    clock = _Clock()

    class BadRunHist:
        def write(self, rows):
            return True

        def save_run(self, record):
            raise sqlite3.OperationalError("database is locked")

        stats = lambda self: {}                        # noqa: E731

    arb = _make_arb(clock, history=BadRunHist(), record=dict(RUN1))
    arb.run_once = lambda: 0.0                         # type: ignore[method-assign]
    closed = []
    fake_lane = SimpleNamespace(close_all=lambda now, why, **k: closed.append(why) or [])
    arb.lanes = {"A": fake_lane}
    arb.running = True
    arb._thread = threading.Thread(target=arb._loop, daemon=True, name="test-arb-fatal")
    _thread = arb._thread
    _thread.start()
    _thread.join(timeout=5)
    assert not _thread.is_alive(), "vlákno po fatálnej chybe stále žije"
    assert arb.running is False
    assert "OperationalError" in (arb.error or ""), arb.error
    assert closed == ["fatálna chyba workera"], closed


def test_ram_double_failure_gates_and_recovers_no_duplicates() -> None:
    """Dvojitá porucha (len RAM): worker pauzovaný na ďalšom ticku BEZ
    close_all (epizódy active, žiadne fabulované konce); štart odmietnutý
    opakovane bez submissions; po flush explicitný start povolený, jeden worker."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        hist = ArbHistory(os.path.join(tmp, "h.sqlite3"), clock=clock)
        writer = FakeWriter(hist)
        writer.ram_fail = True
        arb = _make_arb(clock, history=hist, writer=writer, record=dict(RUN1))
        fails = []
        arb.compare.failed = lambda lane, err: fails.append((lane, err))
        ended = []
        arb.compare.end = lambda now: ended.append(now) or dict(RUN1)
        closed = []
        arb.lanes = {"A": SimpleNamespace(
            close_all=lambda now, why, **k: closed.append((why, k.get("censored"))) or [])}
        ticks = {"n": 0}
        arb.run_once = lambda: ticks.__setitem__("n", ticks["n"] + 1) or 0.0  # type: ignore[method-assign]
        arb.running = True
        arb._thread = threading.Thread(target=arb._loop, daemon=True, name="test-arb-ram")
        _thread = arb._thread
        _thread.start()
        _thread.join(timeout=5)
        assert not _thread.is_alive() and arb.running is False
        assert closed == [], closed                              # pauza NEzatvára epizódy
        assert ended, "finálny save_run behu sa mal enqueue"
        assert writer.ram_pending > 0
        sub0 = writer.submissions
        assert arb.start()[0] is False
        assert arb.start()[0] is False                            # opakované: stále odmietnuté
        assert writer.submissions == sub0, "steady submissions pod RAM gate"
        assert arb._archive_health()["ram_pending"] > 0
        writer.ram_fail = False
        assert writer.flush() is True
        assert arb._archive_health()["ram_pending"] == 0
        arb.hub = SimpleNamespace(arb_books=lambda: ({"FA": {"BookA"}, "FB": {"BookB"}}, []))
        arb.profiles = SimpleNamespace(snapshot=lambda: {})
        arb.revalidator = None
        arb._wake = threading.Event()
        arb.compare.begin = lambda state, now, lanes: setattr(arb.compare, "run", {"id": "run2"})
        ok, _why = arb.start()
        assert ok is True, _why
        assert arb._thread is not None and arb._thread.is_alive()
        first = arb._thread
        ok2, _w2 = arb.start()                                    # druhý start: žiadny duplicitný worker
        assert arb._thread is first
        assert arb.stop(join_timeout=5.0) is True
        hist.close()


def test_late_inflight_callback_after_pause_same_run() -> None:
    """Neskorý inflight callback po RAM pauze: epizóda ostala active (bez
    close_all), callback prejde fence a zapíše sa v PÔVODNOM behu (nie '-');
    manuálny sync je pod gate odmietnutý; dedup až po admission."""
    from .tests_blocked_capture import _check, _comp, _fake_record_factory, _inp, _make_lane, _sb
    from .revalidator import _opp_fingerprint

    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        hist = ArbHistory(os.path.join(tmp, "h.sqlite3"), clock=clock)
        writer = FakeWriter(hist)
        _hub_, arb, lane = _make_lane(clock, history=hist)
        arb.archive_writer = writer
        arb.compare = SimpleNamespace(run={"id": "run-orig"}, record=lambda now: dict(RUN1),
                                      end=lambda now: dict(RUN1), failed=lambda *a: None,
                                      closed=lambda *a: None)
        arb._record = _fake_record_factory(clock)
        arb._block_reason = lambda *a: None
        arb._verified_confidence = lambda sb: {"score": 100, "pairs": []}
        arb._why = lambda o, n: "gone"; arb._why_cause = lambda o, n: "below_threshold"
        lane.profile = {"name": "p", "version": 1, "digest": "d"}
        arb._meta = lambda lane_, inp: {"lane": lane_.key,
                                       "profile": {"name": "p", "version": 1, "digest": "d"},
                                       "config_revision": 1, "input": inp or {"seq": 1, "digest": "d"}}
        arb.lanes = {"A": lane}
        arb.running = True
        sb = _sb(clock); sb.key = "opp-cb"
        lane.apply(_comp([(sb, False, 300.0, None)]), _inp(clock.t), _check(clock.t))
        arb._reval_runs = {"opp-cb": "run-orig"}                 # dispatch run (trigger admission)
        arb._reval_last = {}
        fp = _opp_fingerprint(lane.opps["opp-cb"])
        reval = {"opp_key": "opp-cb", "key": "opp-cb", "status": "confirmed", "confirmed_profit": 5.0,
                 "completed_at": clock.t + 1, "fingerprint": fp, "generation": 1,
                 "allocation": {"valid": True, "guarantee_safe": True}, "legs": []}
        writer.ram_fail = True
        arb._archive_gate_stop()                                  # pauza: žiadny close_all
        assert arb.running is False
        assert lane.opps["opp-cb"]["state"] == "active"           # epizóda prežila pauzu
        arb.compare.run = None                                    # compare.end() ju nuluje
        arb._on_revalidation_transition(dict(reval))              # neskorý inflight → pôvodný beh
        assert arb._reval_last.get("opp-cb") is not None
        write_runs = [row[1] for kind, payload in writer.ram if kind == "write" for row in payload]
        assert write_runs == ["run-orig"], write_runs
        assert arb.revalidate_opportunity("opp-cb")["ok"] is False  # manuálny sync odmietnutý
        sub1 = writer.submissions
        arb._on_revalidation_transition(dict(reval))              # duplikát: dedup po admission
        assert writer.submissions == sub1
        writer.ram_fail = False
        assert writer.flush() is True
        rows = hist._con.execute("SELECT run FROM opps WHERE lane='A'").fetchall()
        assert rows == [("run-orig",)], rows
        page = hist.page("A")
        assert page and page[0].get("revalidation", {}).get("status") == "confirmed", page
        hist.close()


def test_direct_false_save_run_raises() -> None:
    """Priama história bez writera: save_run False (disk-pause) hádže poctivo."""
    clock = _Clock()
    arb = _make_arb(clock, history=SimpleNamespace(write=lambda r: True, save_run=lambda r: False),
                    record=dict(RUN1))
    try:
        arb._archive_save_run(dict(RUN1))
        raise AssertionError("False priamy save_run mal hodiť")
    except OSError:
        pass


def test_derived_batch_enqueue_despite_ram_flip() -> None:
    """Už odvodený batch sa enqueue celý aj keď RAM flipne počas ticku
    (žiadna strata objavov prijatého ticku) — gate je pred odvodzovaním."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        hist = ArbHistory(os.path.join(tmp, "h.sqlite3"), clock=clock)
        writer = FakeWriter(hist)
        arb = _make_arb(clock, history=hist, writer=writer)
        arb._finish([("A", _rec())], None)
        writer.ram_fail = True
        arb._finish([("A", _rec(last=110.0))], None)              # odvodené pred gate checkom → enqueue
        assert writer.ram_pending >= 1
        writer.ram_fail = False
        assert writer.flush() is True
        assert hist.page("A")
        hist.close()


def test_stop_finalization_via_writer_queued_not_lost() -> None:
    """stop() finalizácia cez writer: porucha → queued (nie strata), po
    uzdravení writer.flush() zapíše; stop() vráti True."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        hist = ArbHistory(os.path.join(tmp, "h.sqlite3"), clock=clock)
        writer = FakeWriter(hist)
        writer.fail = True
        arb = _make_arb(clock, history=hist, writer=writer, record=dict(RUN1))
        arb.running = True
        assert arb.stop(join_timeout=1.0) is True
        view = arb._archive_health()
        assert view["pending"] >= 1 and view["status"] == "degraded", view
        writer.fail = False
        writer.flush()
        assert [r["id"] for r in hist.runs()] == ["run1"]
        hist.close()


def test_stop_direct_history_failure_visible_false() -> None:
    """Bez writera stop() finalizácia hádže → stop vráti False + error
    (fail-closed poctivo, nie swallow)."""
    clock = _Clock()

    class BadRunHist:
        def save_run(self, record):
            raise sqlite3.OperationalError("database is locked")

    arb = _make_arb(clock, history=BadRunHist(), record=dict(RUN1))
    arb.running = True
    assert arb.stop(join_timeout=1.0) is False
    assert "OperationalError" in (arb.error or "")


def test_history_stats_sqlite_error_still_exposes_archive_writer() -> None:
    clock = _Clock()

    class BrokenStats:
        def stats(self):
            raise sqlite3.OperationalError("database is locked")

    with tempfile.TemporaryDirectory() as tmp:
        hist = ArbHistory(os.path.join(tmp, "h.sqlite3"), clock=clock)
        writer = FakeWriter(hist)
        arb = _make_arb(clock, history=BrokenStats(), writer=writer)
        stats, archive = arb._history_view()
        assert stats is None
        assert archive == {"status": "ok", "pending": 0, "ram_pending": 0, "db_pending": 0,
                           "counts_known": True, "reserve_paused": False,
                           "disk_free_mb": None, "min_free_mb": None,
                           "quarantined": 0, "last_error": None}, archive
        writer.fail = True
        arb._archive_save_run(dict(RUN1))              # queue do writera
        _stats, archive = arb._history_view()
        assert archive["status"] == "degraded" and archive["pending"] == 1, archive
        hist.close()


def test_legacy_direct_history_without_writer() -> None:
    """Priame konštrukcie bez writera: write/save_run idú priamo do history
    objektu tak ako predtým (vrátane falošných test doubles)."""
    clock = _Clock()
    calls = []

    class DirectHist:
        def write(self, rows):
            calls.append(("write", rows))
            return True

        def save_run(self, record):
            calls.append(("run", record))

    arb = _make_arb(clock, history=DirectHist(), record=dict(RUN1))
    arb._finish([("A", _rec())], None)
    arb._save_run(clock.t, force=True)
    assert [k for k, _ in calls] == ["write", "run"], calls
    assert arb._archive_health()["status"] == "ok"


def test_real_archive_writer_integration() -> None:
    """Skutočný ArchiveWriter: arb cez neho zapíše riadok aj beh; pri výpadku
    histórie ostáva pending a writer.flush() po recovery doplní bez straty."""
    try:
        from .archive_writer import ArchiveWriter
    except ImportError:
        print("  (real ArchiveWriter nedostupný — integration test preskočený)")
        return
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        hist = ArbHistory(os.path.join(tmp, "h.sqlite3"), clock=clock, defer_recovery=True)
        writer = ArchiveWriter(hist, os.path.join(tmp, "pending.sqlite3"), clock=clock)
        arb = _make_arb(clock, history=hist, writer=writer, record=dict(RUN1))
        arb._finish([("A", _rec())], None)
        arb._save_run(clock.t, force=True)
        assert arb._archive_health()["status"] == "ok", arb._archive_health()
        assert hist.page("A") and [r["id"] for r in hist.runs()] == ["run1"]
        hist.close()
        arb._finish([("A", _rec(last=110.0))], None)
        view = arb._archive_health()
        assert view["status"] in ("degraded", "failed") and (view["pending"] or 0) >= 1, view
        hist2 = ArbHistory(os.path.join(tmp, "h.sqlite3"), clock=clock, defer_recovery=True)
        writer.history = hist2
        assert writer.flush() is True
        assert arb._archive_health()["status"] == "ok", arb._archive_health()
        assert hist2.page("A")
        writer.close()
        hist2.close()


def run() -> None:
    test_write_via_writer_degraded_then_writer_flush_recovers()
    test_save_run_via_writer_recovers_on_flush()
    test_callback_write_routes_through_writer()
    test_writer_programmer_error_stops_worker_visibly()
    test_direct_history_honest_failure_no_buffer()
    test_real_thread_with_writer_survives_and_stop_is_clean()
    test_unexpected_worker_fault_stops_with_cleanup()
    test_ram_double_failure_gates_and_recovers_no_duplicates()
    test_late_inflight_callback_after_pause_same_run()
    test_direct_false_save_run_raises()
    test_derived_batch_enqueue_despite_ram_flip()
    test_stop_finalization_via_writer_queued_not_lost()
    test_stop_direct_history_failure_visible_false()
    test_history_stats_sqlite_error_still_exposes_archive_writer()
    test_legacy_direct_history_without_writer()
    test_real_archive_writer_integration()
    print("inspector archive-worker tests: OK")


if __name__ == "__main__":
    run()
