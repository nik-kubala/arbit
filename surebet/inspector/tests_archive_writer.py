"""Offline testy trvalého outboxu archívu (`archive_writer`): poradie write/save_run v jednej
sekvencii, replay po reštarte pred recovery markerom, retry cez `flush()` bez nových zmien,
idempotentita (receipt batch_id), dvojitá chyba→RAM fronta (status failed, nič sa nestratí),
koruptná pending dávka→karanténa (payload zachovaný, nikdy ticho preskočený), disk-pause
histórie sa radí do fronty. Vstupný bod `run()` volá agregátor `inspector/tests.py`."""
from __future__ import annotations

import copy
import os
import sqlite3
import tempfile
import time
import unittest.mock as mock

from .archive_writer import ArchiveLockError, ArchiveWriter


def _usage(free_box):
    """Fake `shutil.disk_usage` vracajúci z boxu — test nikdy neplní disk."""
    def _fake(path):
        return mock.Mock(total=10**18, used=0, free=free_box[0])
    return _fake


class _Clock:
    def __init__(self, t: float = 1_700_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def _rec(key="ver:k1", since=100.0, last=100.0, profit=4.0, state="active"):
    return {"key": key, "market": "1x2", "label": "Zápas", "state": state, "profit": profit,
            "best_profit": profit, "active_since": since, "first_seen": since, "last_seen": last,
            "invalid_at": None if state == "active" else last, "reason": None,
            "identity_verified": True, "identity_provisional": False, "live": False,
            "event": {"id": "ev1", "sport": "soccer", "league": "Liga", "home": "Alfa",
                      "away": "Beta", "start": since + 3600, "live": False},
            "legs": [{"bookmaker": "FortunaSK", "source": "prematch", "outcome": "home",
                      "fixture": "f1", "market_id": "m1", "selection_id": "s1",
                      "price": 2.0, "stake": 50.0},
                     {"bookmaker": "Tipos", "source": "prematch", "outcome": "away",
                      "fixture": "f2", "market_id": "m2", "selection_id": "s2",
                      "price": 2.1, "stake": 47.6}]}


META = {"profile": {"name": "Produkcia", "version": 1, "digest": "p1"}, "config_revision": 3,
        "input": {"seq": 7, "digest": "in1", "at": 100.0}}
RUN = {"id": "run1", "started": 90.0, "ended": None, "updated": 100.0}


class FakeHistory:
    """Nahrádza ArbHistory: `fail` = DB nedostupná (OperationalError), `disk` = disk-pause
    (write→False / save_run ticho preskočí, disk_paused=True), `apply_then_fail` = aplikuje
    a až potom padne (okno medzi commitom histórie a zmazaním pending riadku)."""

    producer = "inspector"

    def __init__(self, min_free_mb: float = 0.0):
        self.min_free_mb = min_free_mb
        self.fail = self.disk = self.apply_then_fail = False
        self.disk_paused = False
        self.applied: list = []
        self.receipts: set = set()
        self.runs: dict = {}
        self.recovered_count = 0
        self._recovered = False
        self.written = self.skipped = self.errors = 0
        self.last_error = None

    def write(self, rows, *, batch_id=None):
        if self.fail:
            raise sqlite3.OperationalError("database is locked")
        if self.disk:
            self.disk_paused = True
            return False
        self.disk_paused = False
        if batch_id is not None and batch_id in self.receipts:
            return False                      # receipt: už aplikované, no-op
        self.applied.append(("write", copy.deepcopy(rows), batch_id))
        if batch_id is not None:
            self.receipts.add(batch_id)
        self.written += len(rows)
        if self.apply_then_fail:
            raise sqlite3.OperationalError("database is locked")
        return True

    def save_run(self, record):
        if self.fail:
            raise sqlite3.OperationalError("database is locked")
        if self.disk:
            self.disk_paused = True
            self.last_error = "disk: málo miesta"
            return False
        self.disk_paused = False
        self.applied.append(("save_run", copy.deepcopy(record), None))
        self.runs[record["id"]] = copy.deepcopy(record)
        return True

    def _finish_interrupted(self, *, force: bool = False):
        if self.fail:
            raise sqlite3.OperationalError("database is locked")
        if self._recovered and not force:
            return
        self._recovered = True
        self.recovered_count += 1
        self.applied.append(("recover", None, None))


def _kinds(hist: FakeHistory) -> list:
    return [a[0] for a in hist.applied]


def test_happy_path_and_marker_once() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        hist = FakeHistory()
        w = ArchiveWriter(hist, os.path.join(tmp, "pending.sqlite3"), clock=_Clock())
        assert w.recover() is True and hist.recovered_count == 1
        assert w.recover() is True and hist.recovered_count == 1      # marker len raz
        rows = [("A", "run1", _rec(), META)]
        assert w.write(rows) is True
        assert w.save_run(dict(RUN)) is True
        assert w.pending_count() == 0 and w.pending == 0
        assert w.degraded is False and w.status == "ok" and w.last_error is None
        h = w.health()
        assert h["status"] == "ok" and h["pending"] == 0 and h["ram_pending"] == 0
        assert h["quarantined"] == 0 and h["durable"] is True and h["recovered"] is True
        assert _kinds(hist) == ["recover", "write", "save_run"]
        assert hist.applied[1][1] == rows and hist.runs["run1"]["started"] == 90.0
        w.close()


def test_down_queues_in_order_and_flush_retries_without_new_ops() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        hist = FakeHistory()
        hist.fail = True
        w = ArchiveWriter(hist, os.path.join(tmp, "pending.sqlite3"), clock=_Clock())
        assert w.recover() is False                     # degraded, bez raise
        assert w.degraded is True and w.status == "degraded" and w.last_error
        assert w.write([("A", "run1", _rec(), META)]) is False
        assert w.save_run(dict(RUN)) is False
        assert w.write([("A", "run1", _rec(last=110.0), META)]) is False
        assert w.pending_count() == 4                   # marker + 3 ops, jedna sekvencia
        assert hist.applied == [] and hist.recovered_count == 0
        assert w.flush() is False                       # stále dole: nič ticho nezmizne
        assert w.pending_count() == 4
        hist.fail = False                               # DB sa vráti, žiadne nové zmeny
        assert w.flush() is True
        assert _kinds(hist) == ["recover", "write", "save_run", "write"]   # poradie zachované
        assert hist.recovered_count == 1 and w.pending_count() == 0 and w.status == "ok"
        w.close()


def test_restart_replays_old_pending_before_recovery_marker() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        pending = os.path.join(tmp, "pending.sqlite3")
        hist1 = FakeHistory()
        hist1.fail = True
        w1 = ArchiveWriter(hist1, pending, clock=_Clock())
        assert w1.write([("A", "run1", _rec(profit=4.0), META)]) is False   # starý beh, DB dole
        w1.close()                                        # proces "zomrie" za behu
        # Reštart: nový writer + zdravá história; recover() sám (bez ArbSearch.start)
        # musí najprv replayovať staré operácie a až potom prerušiť staré epizódy.
        hist2 = FakeHistory()
        w2 = ArchiveWriter(hist2, pending, clock=_Clock())
        assert w2.recover() is True
        # w1 netušil o recover() → auto-marker pred zápisom; w2 marker až za starým zápisom
        assert _kinds(hist2) == ["recover", "write", "recover"], _kinds(hist2)
        writes = [a for a in hist2.applied if a[0] == "write"]
        assert len(writes) == 1 and writes[0][1][0][2]["profit"] == 4.0
        assert hist2.recovered_count == 2 and w2.pending_count() == 0
        w2.close()


def test_idempotent_replay_after_apply_then_crash() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        hist = FakeHistory()
        hist.apply_then_fail = True                       # história commitne, writer padne pred delete
        w = ArchiveWriter(hist, os.path.join(tmp, "pending.sqlite3"), clock=_Clock())
        rows = [("A", "run1", _rec(), META)]
        assert w.write(rows) is False                     # zaradené, ešte nie potvrdené
        assert len(hist.applied) == 1 or _kinds(hist)[-1] == "write"
        n_after_crash = sum(1 for a in hist.applied if a[0] == "write")
        assert n_after_crash == 1
        hist.apply_then_fail = False
        assert w.flush() is True                          # replay cez receipt = no-op
        assert sum(1 for a in hist.applied if a[0] == "write") == 1   # aplikované práve raz
        assert w.pending_count() == 0
        w.close()


def test_repeat_payload_after_intervening_run_not_merged() -> None:
    """Main: per-operation UUID — rovnaký payload A, potom iná operácia B medzi nimi,
    potom znova A: za výpadku sa nesmú zlúčiť do jednej pending operácie."""
    with tempfile.TemporaryDirectory() as tmp:
        hist = FakeHistory()
        hist.fail = True
        w = ArchiveWriter(hist, os.path.join(tmp, "pending.sqlite3"), clock=_Clock())
        rows_a = [("A", "run1", _rec(profit=4.0), META)]
        assert w.write(rows_a) is False
        assert w.save_run(dict(RUN)) is False           # B medzi dvomi rovnakými A
        assert w.write(copy.deepcopy(rows_a)) is False  # A znova: samostatná operácia
        assert w.pending_count() == 4                   # marker + A + save_run + A
        hist.fail = False
        assert w.flush() is True
        assert _kinds(hist) == ["recover", "write", "save_run", "write"], _kinds(hist)
        w.close()


def test_double_failure_keeps_op_in_ram_and_status_failed() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        pending = os.path.join(tmp, "pending.sqlite3")
        hist = FakeHistory()
        hist.fail = True
        w = ArchiveWriter(hist, pending, clock=_Clock())  # pending DB zdravá: op ide tam
        assert w.write([("A", "run1", _rec(), META)]) is False
        w.close()
        # Dvojitá chyba: história dole + pending cesta neotvoriteľná (adresár namiesto súboru).
        os.mkdir(pending + ".dir")
        hist2 = FakeHistory()
        hist2.fail = True
        w2 = ArchiveWriter(hist2, pending + ".dir", clock=_Clock())
        assert w2.write([("A", "run1", _rec(key="ver:ram"), META)]) is False
        h = w2.health()
        assert h["ram_pending"] >= 1 and h["status"] == "failed" and h["durable"] is False
        assert h["pending"] is None and h["db_pending"] is None and h["counts_known"] is False and h["last_error"]  # bez spojenia: súčet nepoznateľný, RAM nesie dolnú hranicu
        # Zdroj sa vráti a pending cesta sa uvoľní: RAM op sa najprv perzistuje, potom aplikuje.
        os.rmdir(pending + ".dir")
        hist2.fail = False
        assert w2.flush() is True
        assert any(a[0] == "write" and a[1][0][2]["key"] == "ver:ram" for a in hist2.applied)
        assert w2.health()["ram_pending"] == 0 and w2.pending_count() == 0
        w2.close()


def test_corrupt_pending_payload_quarantined_never_skipped() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        pending = os.path.join(tmp, "pending.sqlite3")
        hist = FakeHistory()
        hist.fail = True
        w = ArchiveWriter(hist, pending, clock=_Clock())
        assert w.write([("A", "run1", _rec(), META)]) is False
        w.close()
        con = sqlite3.connect(pending)
        con.execute("UPDATE archive_pending SET payload = '%%%not-json%%%' WHERE kind = 'write'")
        con.commit(); con.close()
        hist2 = FakeHistory()
        w2 = ArchiveWriter(hist2, pending, clock=_Clock())
        assert w2.flush() is True                          # drain pokračuje, jed otrávený sa odloží
        assert w2.health()["quarantined"] == 1 and w2.status == "failed" and w2.last_error
        con = sqlite3.connect(pending)
        rows = con.execute("SELECT payload, reason FROM archive_quarantine").fetchall()
        con.close()
        assert rows == [("%%%not-json%%%", rows[0][1])] and "%%%not-json%%%" in rows[0][0]
        assert "JSON" in rows[0][1] or "json" in rows[0][1].lower()
        assert sum(1 for a in hist2.applied if a[0] == "write") == 0   # skorumpované sa neaplikovalo
        w2.close()


def test_disk_pause_is_queued_not_claimed_applied() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        hist = FakeHistory()
        w = ArchiveWriter(hist, os.path.join(tmp, "pending.sqlite3"), clock=_Clock())
        assert w.recover() is True                     # marker aplikovaný ešte pred disk-pause
        hist.disk = True
        assert w.write([("A", "run1", _rec(), META)]) is False
        assert w.save_run(dict(RUN)) is False
        assert [a for a in hist.applied if a[0] in ("write", "save_run")] == [] and w.degraded is True
        hist.disk = False
        assert w.flush() is True
        assert _kinds(hist) == ["recover", "write", "save_run"]
        w.close()


def test_close_is_idempotent_and_write_after_close_raises() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        hist = FakeHistory()
        w = ArchiveWriter(hist, os.path.join(tmp, "pending.sqlite3"), clock=_Clock())
        assert w.write([("A", "run1", _rec(), META)]) is True
        w.close()
        w.close()                                          # idempotentné
        try:
            w.write([("A", "run1", _rec(), META)])
            raise AssertionError("zápis po close mal raise RuntimeError")
        except RuntimeError:
            pass
        assert w.health()["closed"] is True


def test_empty_write_and_programmer_errors() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        hist = FakeHistory()
        w = ArchiveWriter(hist, os.path.join(tmp, "pending.sqlite3"), clock=_Clock())
        assert w.write([]) is False and w.pending_count() == 0
        try:
            w.write([("A", "run1", {"key": "x", "bad": object()}, META)])
            raise AssertionError("neserializovateľný payload mal raise")
        except ValueError:
            pass
        assert w.pending_count() == 0                      # chyba programátora sa neradí do fronty
        assert hist.applied == []
        w.close()


def test_real_arbhistory_restart_replay_then_interrupted() -> None:
    """End-to-end s reálnou ArbHistory: pending zápis za výpadku sa po reštarte replayne
    a až potom recovery marker označí epizódu ako interrupted (nie naopak)."""
    from .arb_history import ArbHistory
    with tempfile.TemporaryDirectory() as tmp:
        hist_path = os.path.join(tmp, "hist", "arb.sqlite3")
        pending = os.path.join(tmp, "hist", "inspector-arb-pending.sqlite3")
        clock = _Clock()
        h1 = ArbHistory(hist_path, clock=clock, defer_recovery=True)
        w1 = ArchiveWriter(h1, pending, clock=clock)
        h1._con.close()                                    # simulovaný výpadok zdieľanej DB
        assert w1.write([("A", "run1", _rec(), META)]) is False
        assert w1.save_run({"id": "run1", "started": 90.0, "ended": None, "updated": 100.0}) is False
        w1.close()
        h2 = ArbHistory(hist_path, clock=clock, defer_recovery=True)
        w2 = ArchiveWriter(h2, pending, clock=clock)
        assert w2.recover() is True
        page = h2.page("A")
        assert len(page) == 1 and page[0]["state"] == "interrupted", page
        assert h2._con.execute("SELECT COUNT(*) FROM runs WHERE id = 'run1'").fetchone()[0] == 1
        assert w2.pending_count() == 0 and w2.status == "ok"
        w2.close(); h2.close()


def test_real_disk_guard_keeps_pending_until_lowered() -> None:
    """Main: skutočný ArbHistory, vysoký min_free_mb nastavený AŽ PO prvom markerovi —
    potom ostávajú write/save_run aj forced marker nepotvrdené (epizóda nedotknutá,
    0 nových riadkov) pri opakovaných flush; po znížení presne 1 epizóda (interrupted) + 1 beh."""
    from .arb_history import ArbHistory
    with tempfile.TemporaryDirectory() as tmp:
        hist_path = os.path.join(tmp, "hist", "arb.sqlite3")
        pending = os.path.join(tmp, "hist", "inspector-arb-pending.sqlite3")
        clock = _Clock()
        h = ArbHistory(hist_path, clock=clock, defer_recovery=True)
        w = ArchiveWriter(h, pending, clock=clock)
        assert w.recover() is True                        # marker 1 pri normálnej rezerve
        assert w.write([("A", "run1", _rec(), META)]) is True   # existujúca otvorená epizóda
        h.min_free_mb = 10**9                             # guard až teraz (disk nikdy neplníme)
        assert w.write([("A", "run1", _rec(last=110.0, profit=5.0), META)]) is False
        assert w.save_run({"id": "run1", "started": 90.0, "ended": None, "updated": 100.0}) is False
        for _ in range(3):
            assert w.flush() is False
        # epizóda nedotknutá: stále active s profitom 4.0, žiadny nový beh
        assert h._con.execute("SELECT state, profit FROM episodes").fetchall() == [("active", 4.0)]
        assert h._con.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
        assert w.pending_count() == 2 and w.degraded is True
        h.min_free_mb = 0.0                               # guard klesne → replay bez nových zmien
        assert w.flush() is True
        assert h._con.execute("SELECT state, profit FROM episodes").fetchall() == [("active", 5.0)]
        assert h._con.execute("SELECT COUNT(*) FROM runs WHERE id = 'run1'").fetchone()[0] == 1
        assert w.pending_count() == 0 and w.status == "ok"
        w.close(); h.close()


def test_real_disk_guard_blocks_forced_marker() -> None:
    """Main: forced recovery marker Inspectora pod vysokou rezervou NESMIE prerušiť existujúcu
    otvorenú epizódu — marker ostáva pending (flush False), epizóda active; po znížení marker
    epizódu preruší. Guard je len na forced Inspector ceste (Scanner nedotknutý)."""
    from .arb_history import ArbHistory
    with tempfile.TemporaryDirectory() as tmp:
        hist_path = os.path.join(tmp, "hist", "arb.sqlite3")
        pending = os.path.join(tmp, "hist", "inspector-arb-pending.sqlite3")
        clock = _Clock()
        h1 = ArbHistory(hist_path, clock=clock, defer_recovery=True)
        w1 = ArchiveWriter(h1, pending, clock=clock)
        assert w1.write([("A", "run1", _rec(), META)]) is True   # otvorená epizóda, marker 1 za ňou
        w1.close(); h1.close()
        # Reštart s vysokou rezervou: marker 2 (forced) musí počkať, epizóda ostáva active.
        h2 = ArbHistory(hist_path, clock=clock, defer_recovery=True, min_free_mb=10**9)
        w2 = ArchiveWriter(h2, pending, clock=clock)
        assert w2.recover() is False                      # marker pod guardom: pending, nie applied
        assert h2._con.execute("SELECT state FROM episodes").fetchall() == [("active",)]
        assert w2.pending_count() is None and w2.ram_pending >= 1 and w2.degraded is True  # súčet bez spojenia nepoznateľný
        assert w2.flush() is False
        assert h2._con.execute("SELECT state FROM episodes").fetchall() == [("active",)]
        h2.min_free_mb = 0.0
        assert w2.flush() is True                         # marker teraz preruší epizódu
        assert h2._con.execute("SELECT state FROM episodes").fetchall() == [("interrupted",)]
        w2.close(); h2.close()

def test_real_busy_save_run_zero_rows_until_retry() -> None:
    """Main m02355: recover() najprv uspeje; AŽ POTOM držíme BEGIN IMMEDIATE lock,
    save_run cez writer → chyba zdroja je BUSY na save_run (nie na markeri), 0 riadkov
    pred retry a 1 riadok po dvoch retry."""
    from .arb_history import ArbHistory
    with tempfile.TemporaryDirectory() as tmp:
        hist_path = os.path.join(tmp, "hist", "arb.sqlite3")
        pending = os.path.join(tmp, "hist", "inspector-arb-pending.sqlite3")
        clock = _Clock()
        h = ArbHistory(hist_path, clock=clock, defer_recovery=True, timeout=0.2)
        w = ArchiveWriter(h, pending, clock=clock, timeout=0.2)
        assert w.recover() is True                      # marker aplikovaný bez locku
        holder = sqlite3.connect(hist_path, timeout=5)
        holder.execute("BEGIN IMMEDIATE")
        holder.execute("INSERT INTO history_meta (key, value) VALUES ('busy_holder', '1')")
        assert w.save_run({"id": "run1", "started": 90.0, "ended": None, "updated": 100.0}) is False
        assert w.last_error and "save_run" in w.last_error, w.last_error   # chyba z save_run, nie marker
        assert w.health()["pending"] == 1
        holder.execute("ROLLBACK")
        assert h._con.execute("SELECT COUNT(*) FROM runs WHERE id = 'run1'").fetchone()[0] == 0
        assert w.flush() is True                          # retry 1: lock uvoľnený → aplikuje
        assert h._con.execute("SELECT COUNT(*) FROM runs WHERE id = 'run1'").fetchone()[0] == 1
        assert w.flush() is True                          # retry 2: idempotentný no-op, stále 1
        assert h._con.execute("SELECT COUNT(*) FROM runs WHERE id = 'run1'").fetchone()[0] == 1
        assert w.pending_count() == 0
        w.close(); h.close(); holder.close()

def test_two_consecutive_outages_second_marker_closes_rows_between() -> None:
    """Main: dva po sebe idúce výpadky/procesy — druhý marker MUSÍ zavrieť riadky medzi
    markermi (nie preskočiť cez _recovered). Proti regresii: nový writer po prvom markeri
    zapíše riadok za výpadku; po druhom reštarte marker 2 ten riadok preruší."""
    from .arb_history import ArbHistory
    with tempfile.TemporaryDirectory() as tmp:
        hist_path = os.path.join(tmp, "hist", "arb.sqlite3")
        pending = os.path.join(tmp, "hist", "inspector-arb-pending.sqlite3")
        clock = _Clock()
        # Proces 1: zdravý štart → marker 1 aplikovaný, potom riadok k1.
        h1 = ArbHistory(hist_path, clock=clock, defer_recovery=True)
        w1 = ArchiveWriter(h1, pending, clock=clock)
        assert w1.recover() is True
        assert w1.write([("A", "run1", _rec(key="ver:k1"), META)]) is True
        w1.close(); h1.close()
        # Proces 2: DB dole (zatvorené conn), nový riadok k2 + save_run idú do pending.
        h2 = ArbHistory(hist_path, clock=clock, defer_recovery=True)
        w2 = ArchiveWriter(h2, pending, clock=clock)
        h2._con.close()
        assert w2.write([("A", "run2", _rec(key="ver:k2", since=200.0, last=200.0), META)]) is False
        assert w2.save_run({"id": "run2", "started": 190.0, "ended": None, "updated": 200.0}) is False
        w2.close()
        # Proces 3: zdravá história; marker 2 musí prerušiť k1 aj replaynuté k2, nie preskočiť.
        h3 = ArbHistory(hist_path, clock=clock, defer_recovery=True)
        w3 = ArchiveWriter(h3, pending, clock=clock)
        assert w3.recover() is True
        states = {r["key"]: r["state"] for r in h3.page("A", ) + h3.page("A", run="run2")}
        assert states.get("ver:k1") == "interrupted", states
        assert states.get("ver:k2") == "interrupted", states
        assert h3._con.execute("SELECT COUNT(*) FROM runs WHERE id = 'run2'").fetchone()[0] == 1
        w3.close(); h3.close()


def test_real_trigger_blocks_save_run_until_removed() -> None:
    """Main: failing SQLite trigger → save_run sa RETRY-uje (nie karanténa); po odstránení
    triggera flush aplikuje presne raz."""
    from .arb_history import ArbHistory
    with tempfile.TemporaryDirectory() as tmp:
        hist_path = os.path.join(tmp, "hist", "arb.sqlite3")
        pending = os.path.join(tmp, "hist", "inspector-arb-pending.sqlite3")
        clock = _Clock()
        h = ArbHistory(hist_path, clock=clock, defer_recovery=True)
        w = ArchiveWriter(h, pending, clock=clock)
        assert w.recover() is True
        h._con.execute("CREATE TRIGGER boom_runs BEFORE INSERT ON runs BEGIN SELECT RAISE(ABORT, 'boom'); END")
        assert w.save_run({"id": "run1", "started": 90.0, "ended": None, "updated": 100.0}) is False
        assert w.health()["pending"] == 1 and w.health()["quarantined"] == 0   # retry, nie karanténa
        assert h._con.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
        h._con.execute("DROP TRIGGER boom_runs")
        assert w.flush() is True
        assert h._con.execute("SELECT COUNT(*) FROM runs WHERE id = 'run1'").fetchone()[0] == 1
        assert w.pending_count() == 0
        w.close(); h.close()


def test_quarantine_insert_failure_keeps_pending_row() -> None:
    """Main: ak INSERT do karantény zlyhá, pending riadok NESMIE zmiznúť (jedna transakcia)."""
    with tempfile.TemporaryDirectory() as tmp:
        pending = os.path.join(tmp, "pending.sqlite3")
        hist = FakeHistory()
        hist.fail = True
        w = ArchiveWriter(hist, pending, clock=_Clock())
        assert w.write([("A", "run1", _rec(), META)]) is False
        w.close()
        con = sqlite3.connect(pending)
        con.execute("UPDATE archive_pending SET payload = '%%%not-json%%%' WHERE kind = 'write'")
        con.execute("CREATE TRIGGER boom_q BEFORE INSERT ON archive_quarantine BEGIN SELECT RAISE(ABORT, 'boom'); END")
        con.commit(); con.close()
        hist2 = FakeHistory()
        w2 = ArchiveWriter(hist2, pending, clock=_Clock())
        assert w2.flush() is False                       # karanténa nedopadne → drain zastaví
        con = sqlite3.connect(pending)
        n_pending = con.execute("SELECT COUNT(*) FROM archive_pending").fetchone()[0]
        n_quar = con.execute("SELECT COUNT(*) FROM archive_quarantine").fetchone()[0]
        con.execute("DROP TRIGGER boom_q")
        con.commit(); con.close()
        # marker (platný) + skorumpovaný write; flush najprv aplikuje marker, pri write zastaví:
        # pending riadok skorumpovanej dávky ostáva, karanténa je prázdna → nič ticho nezmizlo
        assert n_quar == 0 and n_pending >= 1, (n_pending, n_quar)
        con2 = sqlite3.connect(pending)
        kinds_left = [r[0] for r in con2.execute("SELECT kind FROM archive_pending").fetchall()]
        con2.close()
        assert "write" in kinds_left, kinds_left
        assert w2.flush() is True                        # teraz karanténa + ACK atomicky
        con = sqlite3.connect(pending)
        assert con.execute("SELECT COUNT(*) FROM archive_pending").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM archive_quarantine").fetchone()[0] == 1
        con.close()
        assert w2.health()["quarantined"] == 1 and w2.status == "failed"
        w2.close()


def test_failed_ack_stops_drain_fifo() -> None:
    """Main: failed ACK (DELETE pending) okamžite zastaví drain — novšia operácia
    neprebehne staršiu, ktorá ostáva pending (po reštarte sa replayne cez receipt)."""
    with tempfile.TemporaryDirectory() as tmp:
        pending = os.path.join(tmp, "pending.sqlite3")
        hist = FakeHistory()
        hist.fail = True
        w = ArchiveWriter(hist, pending, clock=_Clock())
        assert w.write([("A", "run1", _rec(), META)]) is False
        assert w.save_run(dict(RUN)) is False
        w.close()
        con = sqlite3.connect(pending)
        # DELETE na archive_pending zlyhá vždy → ACK padne po prvej úspešnej aplikácii
        con.execute("CREATE TRIGGER boom_del BEFORE DELETE ON archive_pending BEGIN SELECT RAISE(ABORT, 'boom'); END")
        con.commit(); con.close()
        hist2 = FakeHistory()
        w2 = ArchiveWriter(hist2, pending, clock=_Clock())
        assert w2.flush() is False
        assert _kinds(hist2) == ["recover"], _kinds(hist2)   # marker aplikovaný, ACK padol → stop
        assert "save_run" not in _kinds(hist2)               # novšia operácia neprebehla
        con = sqlite3.connect(pending)
        con.execute("DROP TRIGGER boom_del")
        con.commit(); con.close()
        assert w2.flush() is True
        # druhý marker (w2.flush auto-recover) + replay: poradie operácií FIFO, nič sa nestratilo;
        # write cez receipt práve raz (pozri nižšie), opakovanie markera je idempotentné
        kinds = _kinds(hist2)
        assert kinds.index("write") < kinds.index("save_run"), kinds
        # receipt: write aplikované práve raz aj po replayi (hist2 receipts pozná len vlastné)
        assert sum(1 for a in hist2.applied if a[0] == "write") == 1
        w2.close()


def test_second_writer_same_path_refused_before_marker() -> None:
    """Main/Oracle: simultánny druhý writer na tej istej pending ceste odmietne štart
    (ArchiveLockError, odlíšená lock_error) skôr než by sa dotkol markeru/histórie;
    prvý writer ďalej funguje nedotknuto."""
    with tempfile.TemporaryDirectory() as tmp:
        pending = os.path.join(tmp, "pending.sqlite3")
        hist1 = FakeHistory()
        w1 = ArchiveWriter(hist1, pending, clock=_Clock())
        assert w1.recover() is True
        applied_before = list(hist1.applied)
        hist2 = FakeHistory()
        w2 = ArchiveWriter(hist2, pending, clock=_Clock())   # konštruktor sám nepadá...
        h = w2.health()
        assert h["lock_error"] and h["lock_owned"] is False and h["status"] == "failed"
        try:
            w2.recover()                                   # ...ale marker/štart je odmietnutý
            raise AssertionError("druhý writer mal dostať ArchiveLockError")
        except ArchiveLockError as e:
            assert "vlastníka" in str(e)
        assert hist2.applied == [] and hist1.applied == applied_before   # história nedotknutá
        assert w1.write([("A", "run1", _rec(), META)]) is True           # vlastník pokračuje
        w2.close(); w1.close()
        # po close vlastníka môže cesta prebrať nový writer
        w3 = ArchiveWriter(FakeHistory(), pending, clock=_Clock())
        assert w3.health()["lock_owned"] is True and w3.recover() is True
        w3.close()


def test_deep_recursive_payload_quarantined_not_thread_kill() -> None:
    """Malformed hlboko vnorený JSON v pending nesmie zabiť replay (RecursionError→karanténa)."""
    with tempfile.TemporaryDirectory() as tmp:
        pending = os.path.join(tmp, "pending.sqlite3")
        hist = FakeHistory()
        hist.fail = True
        w = ArchiveWriter(hist, pending, clock=_Clock())
        assert w.write([("A", "run1", _rec(), META)]) is False
        w.close()
        deep = "[" * 5000 + "]" * 5000
        con = sqlite3.connect(pending)
        con.execute("UPDATE archive_pending SET payload = ? WHERE kind = 'write'", (deep,))
        con.commit(); con.close()
        w2 = ArchiveWriter(FakeHistory(), pending, clock=_Clock())
        assert w2.flush() is True                        # replay prežije, jed odsunutý do karantény
        assert w2.health()["quarantined"] == 1
        w2.close()


def test_ram_fifo_many_ops_dedup_and_no_bypass() -> None:
    """Main m02458: >8 volatílnych ops v RAM (dict FIFO, O(1) dedupe bez scanu):
    opakovany submit toho istého UUID raz; pri návrate disku sa perzistuje/aplikuje
    striktne FIFO a novšie nikdy neprebehnú staršie volatílne ops."""
    with tempfile.TemporaryDirectory() as tmp:
        pending = os.path.join(tmp, "pending.sqlite3")
        hist = FakeHistory()
        hist.fail = True
        w = ArchiveWriter(hist, pending, clock=_Clock())
        # 12 write ops za výpadku histórie; každé submit dostane vlastné UUID (batch_id fix)
        ids: list[str] = []
        for i in range(12):
            assert w.write([("A", "run1", _rec(key=f"ver:k{i}", last=100.0 + i, profit=3.0 + i), META)],
                           batch_id=f"op-{i:02d}") is False
            ids.append(f"op-{i:02d}")
        # opakovany submit s rovnakým UUID (napr. retry volajúceho) = raz, žiadny druhý riadok
        assert w.write([("A", "run1", _rec(key="ver:k0", last=100.0, profit=3.0), META)],
                       batch_id="op-00") is False
        st = w.health()
        # pending DB zdravá → ops sú trvalo zaradené tam (RAM prázdna), dedupe prebieha bez scanu
        assert st["pending"] == 13 and st["ram_pending"] == 0, st   # marker + 12 uniques
        assert w.pending_count() == 13
        # pending DB sa „vráti": najprv perzistuj/aplikuj FIFO prefix, žiadne bypass
        hist.fail = False
        applied_idx = 0
        flushes = 0
        while w.pending_count() > 0 and flushes < 10:
            assert w.flush() is False or w.pending_count() == 0
            flushes += 1
        assert w.flush() is True and w.pending_count() == 0
        keys = [a[1][0][2]["key"] for a in hist.applied if a[0] == "write"]
        assert keys == [f"ver:k{i}" for i in range(12)], keys     # striktné FIFO
        assert len(set(keys)) == 12                                # dedupe: každé práve raz
        w.close()


def test_ram_prefix_drained_before_newer_ops_when_disk_resumes() -> None:
    """Main: >8 RAM ops, disk sa vráti — flush perzistuje/aplikuje FIFO prefix (cap 8),
    zvyšok RAM ostáva pozadu a aplikuje sa až po prefixe v ďalších flush-och."""
    with tempfile.TemporaryDirectory() as tmp:
        pending = os.path.join(tmp, "pending.sqlite3")
        # pending DB nedostupná od štartu (adresár namiesto súboru) + história dole
        disk_dir = pending + ".dir"
        os.mkdir(disk_dir)
        hist = FakeHistory()
        hist.fail = True
        w = ArchiveWriter(hist, disk_dir, clock=_Clock())
        for i in range(10):
            assert w.write([("A", "run1", _rec(key=f"ver:r{i}", last=100.0 + i), META)],
                           batch_id=f"ram-{i:02d}") is False
        assert w.health()["ram_pending"] == 11           # marker + 10
        os.rmdir(disk_dir)                               # cesta sa uvoľní: owner lock+DB idú
        hist.fail = False
        assert w.flush() is False                        # cap 8: prefix perzistovaný+aplikovaný, zvyšok čaká
        keys1 = [a[1][0][2]["key"] for a in hist.applied if a[0] == "write"]
        assert keys1 == [f"ver:r{i}" for i in range(7)], keys1   # marker spotrebuje 1 z cappu
        assert w.health()["ram_pending"] == 3 and w.health()["db_pending"] == 0
        assert w.flush() is True                         # zvyšok FIFO dobehne
        keys = [a[1][0][2]["key"] for a in hist.applied if a[0] == "write"]
        assert keys == [f"ver:r{i}" for i in range(10)], keys
        w.close()


def test_new_op_after_prefix_flush_stays_behind_ram_tail() -> None:
    """Main regression: po prvom prefix flush (8 perzistovaných/aplikovaných, 3 ešte v RAM,
    self._con zdravé) NESMIE nový submit vložiť novú op priamym INSERT-om pred zvyšný RAM
    chvost. Nová op ide za chvost; poradie aplikácie: prefix → pôvodný chvost → nová op."""
    with tempfile.TemporaryDirectory() as tmp:
        pending = os.path.join(tmp, "pending.sqlite3")
        disk_dir = pending + ".dir"
        os.mkdir(disk_dir)
        hist = FakeHistory()
        hist.fail = True
        w = ArchiveWriter(hist, disk_dir, clock=_Clock())
        for i in range(10):
            assert w.write([("A", "run1", _rec(key=f"ver:r{i}", last=100.0 + i), META)],
                           batch_id=f"ram-{i:02d}") is False
        os.rmdir(disk_dir)                               # pending cesta sa uvoľní (con None→reconnect)
        hist.fail = False
        assert w.flush() is False                        # prefix: marker+7, 3 ostávajú v RAM
        assert w.health()["ram_pending"] == 3 and w.health()["db_pending"] == 0
        # KLÚČOVÝ KROK: nový submit po prefix flush, kým je RAM chvost neprázdny
        # submit sám drain-uje (prefix chvost sa perzistuje+aplikuje pred novou op) —
        # nové op môže vrátiť True, ale poradie aplikácie je rozhodujúce (assert nižšie)
        w.write([("A", "run1", _rec(key="ver:NEW", last=999.0), META)], batch_id="op-new")
        assert w.flush() is True
        keys = [a[1][0][2]["key"] for a in hist.applied if a[0] == "write"]
        assert keys == [f"ver:r{i}" for i in range(10)] + ["ver:NEW"], keys
        w.close()


def test_pending_uncertainty_when_con_drops_after_ack() -> None:
    """Main: ak spojenie padne po commite histórie a ACK čítanie zlyhá, writer nesmie tvrdiť
    úspešnú aplikáciu. Scenár: pending cesta nedostupná (con zostáva None, reconnect zlyhá) —
    _is_pending_locked pri mŕtvom spojení (op nie je v RAM) vracia True (neisté) a submit
    vráti False, op ostáva v RAM na replay."""
    with tempfile.TemporaryDirectory() as tmp:
        hist = FakeHistory()
        dead = os.path.join(tmp, "dead.sqlite3") + ".dir"
        os.mkdir(dead)                             # cesta ako adresár: connect vždy zlyhá
        w = ArchiveWriter(hist, dead, clock=_Clock())
        assert w._con is None and w._db_error
        assert w._is_pending_locked("anything") is True   # neistota ≠ potvrdená aplikácia
        assert w._submit("op-x", "write", [("A", "run1", _rec(key="ver:u1"), META)]) is False
        assert "op-x" in w._ram                    # op ostáva zaradená na replay, nie potvrdená
        assert not any(a[0] == "write" for a in hist.applied)
        w.close()


def test_pending_reserve_pauses_without_filling_disk_then_resumes() -> None:
    """Pending na tom istom FS nesmie obísť rezervu: pri nízkom voľnom mieste ostávajú
    op v RAM (žiadne riadky v pending DB, degraded), po uvoľnení sa replayne v poradí."""
    with tempfile.TemporaryDirectory() as tmp:
        hist = FakeHistory(min_free_mb=1.0)
        free = [0]                       # žiadne skutočné napĺňanie disku
        with mock.patch("surebet.inspector.archive_writer.shutil.disk_usage", _usage(free)):
            w = ArchiveWriter(hist, os.path.join(tmp, "pending.sqlite3"), clock=_Clock())
            assert w._con is None and w.health()["reserve_paused"] is True
            assert w.write([("A", "run1", _rec(), META)]) is False
            assert w.save_run(dict(RUN)) is False
            assert w.pending_count() is None and w.ram_pending == 3   # bez spojenia: súčet nepoznateľný (RAM=3 dolná hranica)
            assert w.degraded is True and w.health()["status"] == "failed"
            assert not any(a[0] == "write" for a in hist.applied)
            assert w.flush() is False and w.pending_count() is None and w.ram_pending == 3   # retry pod rezervou stále nič nepíše
            free[0] = 1024**3
            assert w.flush() is True
            assert _kinds(hist) == ["recover", "write", "save_run"] and w.pending_count() == 0
            assert w.health()["reserve_paused"] is False and w.health()["db_pending"] == 0
            w.close()


def test_pending_reserve_independent_volume_and_history_default() -> None:
    """Rezerva sa meria na VOLUME pending cesty (nie histórie); suma je jediný zdroj
    `history.min_free_mb`."""
    with tempfile.TemporaryDirectory() as tmp:
        hist = FakeHistory(min_free_mb=10**9)   # história pod rezervou… ale pending volume má miesto
        seen = []
        def _fake(path):
            seen.append(path)
            return mock.Mock(total=10**21, used=0, free=10**18)
        with mock.patch("surebet.inspector.archive_writer.shutil.disk_usage", _fake):
            w = ArchiveWriter(hist, os.path.join(tmp, "pending.sqlite3"), clock=_Clock())
            assert w.write([("A", "run1", _rec(), META)]) is True   # pending meria vlastný FS
            w.close()
        assert seen and seen[0] == os.path.dirname(os.path.abspath(os.path.join(tmp, "pending.sqlite3")))


def test_pending_reserve_follows_history_setting() -> None:
    """Jediný zdroj: neskoršia zmena `history.min_free_mb` prepne bránu oboma smermi."""
    with tempfile.TemporaryDirectory() as tmp:
        hist = FakeHistory()
        free = [1024**3]
        with mock.patch("surebet.inspector.archive_writer.shutil.disk_usage", _usage(free)):
            w = ArchiveWriter(hist, os.path.join(tmp, "pending.sqlite3"), clock=_Clock())
            assert w.write([("A", "run1", _rec(key="ver:k2", last=110.0), META)]) is True
            hist.min_free_mb = 10**9
            assert w.write([("A", "run1", _rec(key="ver:k2", last=120.0), META)]) is False
            assert w.ram_pending == 1 and w.health()["reserve_paused"] is True
            hist.min_free_mb = 0.0
            assert w.flush() is True and w.pending_count() == 0
            w.close()


_MUTATION_VERBS = ("insert", "update", "delete", "replace", "pragma")


def _mutation_sql(sql: str) -> str | None:
    """Prvé slovo príkazu, ak je mutačné (INSERT/UPDATE/DELETE/REPLACE/PRAGMA …)."""
    words = sql.strip().lstrip("(").split()
    if not words:
        return None
    verb = words[0].strip(";").lower()
    return verb if verb in _MUTATION_VERBS else None


def test_pending_reserve_zero_outbox_dml_when_low() -> None:
    """Pod rezervou NESMIE ísť žiadny DML do existujúcej pending DB. Skutočný trace
    callback na writer spojení počas paused obdobia zachytí každý mutačný verb."""
    with tempfile.TemporaryDirectory() as tmp:
        hist = FakeHistory(min_free_mb=1.0)
        free = [1024**3]
        with mock.patch("surebet.inspector.archive_writer.shutil.disk_usage", _usage(free)):
            pending = os.path.join(tmp, "pending.sqlite3")
            w = ArchiveWriter(hist, pending, clock=_Clock())
            assert w.write([("A", "run1", _rec(), META)]) is True
            traced: list[str] = []
            w._con.set_trace_callback(lambda sql: traced.append(sql))
            free[0] = 0                        # rezerva padne až teraz
            assert w.write([("A", "run1", _rec(key="ver:k2", last=110.0), META)]) is False
            assert w.flush() is False and w.flush() is False
            mutations = [s for s in traced if _mutation_sql(s)]
            assert mutations == [], mutations   # žiadny INSERT/UPDATE/DELETE/PRAGMA pod rezervou
            assert w.ram_pending == 1          # len RAM; prvá op už aplikovaná+ACK pred pádom
            con = sqlite3.connect(pending)
            assert con.execute("SELECT COUNT(*) FROM archive_pending").fetchone()[0] == 0
            con.close()
            free[0] = 1024**3
            assert w.flush() is True and w.pending_count() == 0
            assert any(_mutation_sql(s) == "insert" for s in traced)   # uvoľnenie opäť zapisuje
            w.close()


def test_pending_reserve_flip_within_ram_prefix() -> None:
    """Rezerva sa môže preklopiť vnútri propagácie 8 RAM→DB: prvých pár prefixu sa
    perzistuje/aplikuje, zvyšok ostáva v RAM až po uvoľnení (poradie zachované)."""
    with tempfile.TemporaryDirectory() as tmp:
        hist = FakeHistory(min_free_mb=1.0)
        free = [0]
        with mock.patch("surebet.inspector.archive_writer.shutil.disk_usage", _usage(free)):
            w = ArchiveWriter(hist, os.path.join(tmp, "pending.sqlite3"), clock=_Clock())
            for i in range(5):
                assert w.write([("A", "run1", _rec(key=f"ver:f{i}", last=100.0 + i), META)]) is False
            assert w.ram_pending == 6          # marker + 5
            # flip po 3 propagáciách: fake usage počíta volania
            calls = [0]
            real = _usage(free)
            def _flipping(path):
                calls[0] += 1
                free[0] = 1024**3 if calls[0] <= 2 else 0
                return real(path)
            with mock.patch("surebet.inspector.archive_writer.shutil.disk_usage", _flipping):
                w.flush()
            assert w.ram_pending >= 1 and w.pending_count() == w.ram_pending
            keys = [a[1][0][2]["key"] for a in hist.applied if a[0] == "write"]
            assert keys == sorted(keys)        # FIFO, žiadne predbehnutie
            free[0] = 1024**3
            assert w.flush() is True and w.pending_count() == 0
            keys = [a[1][0][2]["key"] for a in hist.applied if a[0] == "write"]
            assert keys == [f"ver:f{i}" for i in range(5)]
            w.close()


def test_pending_reserve_ack_after_apply_is_idempotent() -> None:
    """Apply pred ACK pod rezervou: riadok ostáva pending (žiadne WAL DELETE),
    po uvoľnení je replay no-op cez receipt (história aplikuje presne raz)."""
    from .arb_history import ArbHistory
    with tempfile.TemporaryDirectory() as tmp:
        hist_path = os.path.join(tmp, "hist", "arb.sqlite3")
        pending = os.path.join(tmp, "hist", "inspector-arb-pending.sqlite3")
        clock = _Clock()
        free = [1024**3]
        h = ArbHistory(hist_path, clock=clock, defer_recovery=True, min_free_mb=1.0)
        with mock.patch("surebet.inspector.archive_writer.shutil.disk_usage", _usage(free)):
            w = ArchiveWriter(h, pending, clock=clock)
            assert w.recover() is True
            # flip sekvenčne: INSERT prejde (málo volaní), pri ACK už rezerva padla
            calls = [0]; limit = [10**9]
            real = _usage(free)
            def _seq(path):
                calls[0] += 1
                free[0] = 1024**3 if calls[0] <= limit[0] else 0
                return real(path)
            with mock.patch("surebet.inspector.archive_writer.shutil.disk_usage", _seq):
                # zistíme počet volaní do ACK: enqueue(1) + persist(1) + ACK(1)
                limit[0] = 3
                assert w.write([("A", "run1", _rec(), META)]) is False   # aplikované, ACK zdržané rezervou
            assert h._con.execute("SELECT state FROM episodes").fetchall() == [("active",)]
            assert w.pending_count() == 1      # riadok ostáva pending, nie zmazaný
            assert w.flush() is False
            free[0] = 1024**3
            assert w.flush() is True           # receipt replay: žiadna duplicitná epizóda
            assert h._con.execute("SELECT COUNT(*) FROM episodes").fetchone()[0] == 1
            assert h._con.execute("SELECT COUNT(*) FROM transitions").fetchone()[0] == 1
            w.close(); h.close()


def test_pending_reserve_quarantine_waits_for_room() -> None:
    """Karanténny INSERT je tiež zápis: pod rezervou ostáva poškodený riadok pending
    (flush False, nič sa nestratí); po uvoľnení sa presunie do karantény."""
    with tempfile.TemporaryDirectory() as tmp:
        hist = FakeHistory(min_free_mb=1.0)
        pending = os.path.join(tmp, "pending.sqlite3")
        free = [1024**3]
        with mock.patch("surebet.inspector.archive_writer.shutil.disk_usage", _usage(free)):
            w = ArchiveWriter(hist, pending, clock=_Clock())
            assert w.recover() is True
            con = sqlite3.connect(pending)
            con.execute("INSERT INTO archive_pending (op_id, kind, payload, created_at)"
                        " VALUES ('bad1', 'write', 'not-json', 1.0)")
            con.commit(); con.close()
            free[0] = 0
            assert w.flush() is False
            con = sqlite3.connect(pending)
            assert con.execute("SELECT COUNT(*) FROM archive_pending WHERE op_id='bad1'").fetchone()[0] == 1
            assert con.execute("SELECT COUNT(*) FROM archive_quarantine").fetchone()[0] == 0
            con.close()
            free[0] = 1024**3
            assert w.flush() is True
            assert w.health()["quarantined"] == 1 and w.pending_count() == 0
            w.close()


def test_pending_reserve_startup_shutdown_restart_deterministic() -> None:
    """Štart/vypnutie pod rezervou: init sa nepripojí, RAM op sa pri close nepredstiera
    ako zapísaná; reštart po uvoľnení proste začne nový marker bez falošnej epizódy."""
    from .arb_history import ArbHistory
    with tempfile.TemporaryDirectory() as tmp:
        hist_path = os.path.join(tmp, "hist", "arb.sqlite3")
        pending = os.path.join(tmp, "hist", "inspector-arb-pending.sqlite3")
        clock = _Clock()
        free = [0]
        with mock.patch("surebet.inspector.archive_writer.shutil.disk_usage", _usage(free)):
            h1 = ArbHistory(hist_path, clock=clock, defer_recovery=True, min_free_mb=1.0)
            w1 = ArchiveWriter(h1, pending, clock=clock)
            assert w1.write([("A", "run1", _rec(), META)]) is False
            assert h1._con.execute("SELECT COUNT(*) FROM episodes").fetchone()[0] == 0
            assert not os.path.exists(pending)               # nikdy sa nevytvoril pending súbor
            w1.close(); h1.close()                           # shutdown pod rezervou: nič ticho zapísané
            free[0] = 1024**3
            h2 = ArbHistory(hist_path, clock=clock, defer_recovery=True, min_free_mb=1.0)
            w2 = ArchiveWriter(h2, pending, clock=clock)
            assert w2.flush() is True
            assert h2._con.execute("SELECT COUNT(*) FROM episodes").fetchone()[0] == 0
            assert w2.write([("A", "run1", _rec(), META)]) is True
            assert h2._con.execute("SELECT state FROM episodes").fetchall() == [("active",)]
            w2.close(); h2.close()


def test_pending_health_confirms_reserve_without_flush() -> None:
    """Health-only potvrdenie rezervy oboma smermi BEZ flush/write: idle writer
    (žiadny nový zápis) musí ukázať čerstvý stav; health nič nezapisuje ani nereconnectuje."""
    with tempfile.TemporaryDirectory() as tmp:
        hist = FakeHistory(min_free_mb=1.0)
        free = [1024**3]
        with mock.patch("surebet.inspector.archive_writer.shutil.disk_usage", _usage(free)):
            w = ArchiveWriter(hist, os.path.join(tmp, "pending.sqlite3"), clock=_Clock())
            assert w.write([("A", "run1", _rec(), META)]) is True
            assert w.health()["reserve_paused"] is False
            free[0] = 0                        # rezerva padne počas idle — žiadny flush
            h = w.health()
            assert h["reserve_paused"] is True and h["status"] == "degraded", h
            assert h["disk_free_mb"] == 0.0 and h["counts_known"] is True
            assert w._con is not None          # health nereconnectovala/nezhodila spojenie
            free[0] = 1024**3                  # a späť hore — stále bez flush
            h = w.health()
            assert h["reserve_paused"] is False and h["status"] == "ok", h
            w.close()


def test_pending_health_unknown_counts_never_ok() -> None:
    """Neprístupná fronta (con=None, RAM prázdna) → pending/db_pending=None,
    counts_known=False, status≠ok; po obnovení spojenia známe hodnoty."""
    with tempfile.TemporaryDirectory() as tmp:
        hist = FakeHistory()
        w = ArchiveWriter(hist, os.path.join(tmp, "pending.sqlite3"), clock=_Clock())
        assert w.write([("A", "run1", _rec(), META)]) is True
        w._drop_con_locked()                   # simulácia mŕtveho spojenia bez RAM chvosta
        h = w.health()
        assert h["pending"] is None and h["db_pending"] is None, h
        assert h["counts_known"] is False and h["status"] != "ok", h
        assert w.pending_count() is None and w.degraded is True
        w.close()


def test_pending_health_unknown_with_ram_and_quarantine() -> None:
    """RAM>0 bez spojenia: pending/db_pending/quarantined=None, counts_known=False
    (ram_pending nesie dolnú hranicu); pred prvým spojením je karanténa neoverená."""
    with tempfile.TemporaryDirectory() as tmp:
        hist = FakeHistory(min_free_mb=1.0)
        free = [0]
        with mock.patch("surebet.inspector.archive_writer.shutil.disk_usage", _usage(free)):
            w = ArchiveWriter(hist, os.path.join(tmp, "pending.sqlite3"), clock=_Clock())
            h = w.health()
            assert h["quarantined"] is None and h["counts_known"] is False, h
            assert h["pending"] is None and h["db_pending"] is None, h
            assert w.write([("A", "run1", _rec(), META)]) is False
            h = w.health()
            assert h["ram_pending"] == 2 and h["pending"] is None and h["db_pending"] is None, h
            assert h["counts_known"] is False and h["status"] == "failed", h
            assert w.pending_count() is None and w.pending is None
            free[0] = 1024**3
            assert w.flush() is True
            h = w.health()
            assert h["counts_known"] is True and h["quarantined"] == 0 and h["pending"] == 0, h
            w.close()

def test_gate_write_before_recovery_ordering() -> None:
    """Gated writer (pending intent): terminál cez write(before_recovery=True)
    je prvý a jediný v sekvencii — žiadny marker pred ním ani za ním; po
    release_recovery ďalší flush naplánuje marker až ZA terminál."""
    with tempfile.TemporaryDirectory() as tmp:
        hist = FakeHistory()
        w = ArchiveWriter(hist, os.path.join(tmp, "pending.sqlite3"), clock=_Clock())
        w.hold_recovery()
        try:
            assert w.write([("A", "run1", _rec(state="invalid", last=200.0), META)], before_recovery=True) is True
            assert _kinds(hist) == ["write"], hist.applied
            assert hist.recovered_count == 0
            assert w.flush() is True                         # gated: marker sa ani neregistruje, fronta prázdna
            assert hist.recovered_count == 0
            w.release_recovery()
            assert w.flush() is True
            assert _kinds(hist) == ["write", "recover"], hist.applied
            assert w.flush() is True and hist.recovered_count == 1   # marker len raz (idempotent)
        finally:
            w.close()


def test_gate_skips_preexisting_marker_row() -> None:
    """Starý pending súbor s markerom PRED terminálom (crash po auto-enqueue):
    gated drain marker preskočí, terminál aplikuje prvý; po release marker
    dobehne v pôvodnej sekvencii (queue nie je prázdna dovtedy)."""
    with tempfile.TemporaryDirectory() as tmp:
        hist = FakeHistory()
        pending = os.path.join(tmp, "pending.sqlite3")
        w = ArchiveWriter(hist, pending, clock=_Clock())
        hist.fail = True
        assert w.write([("A", "run1", _rec(), META)]) is False   # marker + write v pending
        con = sqlite3.connect(pending)
        assert [k for (k,) in con.execute("SELECT kind FROM archive_pending ORDER BY seq")] == ["recover", "write"]
        con.close()
        w.hold_recovery()
        hist.fail = False
        try:
            assert w.flush() is True                          # drenáž dobehla (skip nie je blokovanie)
            assert _kinds(hist) == ["write"], hist.applied    # terminál pred markerom
            assert hist.recovered_count == 0
            assert w.pending_count() == 2                     # prior marker + startup marker ostávajú pending
            w.release_recovery()
            assert w.flush() is True
            assert _kinds(hist) == ["write", "recover", "recover"], hist.applied   # oba markery v sekvencii
            assert hist.recovered_count == 2
        finally:
            w.close()


def test_gate_unavailable_destination_retry_and_restart() -> None:
    """Nedostupná história: gated terminál ostáva v pending (False), marker sa
    nikdy neuloží; po obnovení + release sa replayne terminál a až potom
    marker, aj po reálnom reštarte writera nad tým istým súborom."""
    with tempfile.TemporaryDirectory() as tmp:
        hist = FakeHistory()
        pending = os.path.join(tmp, "pending.sqlite3")
        w = ArchiveWriter(hist, pending, clock=_Clock())
        w.hold_recovery()
        hist.fail = True
        try:
            assert w.write([("A", "run1", _rec(state="invalid", last=200.0), META)],
                           batch_id="term-1", before_recovery=True) is False
            assert hist.applied == [] and w.pending_count() == 2   # startup marker + terminál, žiadny applied
        finally:
            hist.fail = False
        # Reštart pred release: nový writer nad tým istým pending súborom,
        # gated flush aplikuje terminál, marker ešte nie.
        w.close()
        w2 = ArchiveWriter(hist, pending, clock=_Clock())
        w2.hold_recovery()
        try:
            assert w2.flush() is True
            assert _kinds(hist) == ["write"], hist.applied
            assert w2.write([("A", "run1", _rec(state="invalid", last=200.0), META)],
                            batch_id="term-1", before_recovery=True) is True   # receipt idempotent
            assert _kinds(hist) == ["write"], hist.applied   # žiadna duplicitná aplikácia
            w2.release_recovery()
            assert w2.flush() is True
            assert _kinds(hist) == ["write", "recover", "recover"], hist.applied
            assert w2.flush() is True and hist.recovered_count == 2
        finally:
            w2.close()


def test_startup_helper_ordering_real_files() -> None:
    """Skutočný startup helper + skutočné SQLite súbory (história + journal):
    intent-only crash → terminál (invalid) pred interrupted recovery;
    review-pending riadok recovery neblokuje; bez pending intentu recovery
    prebehne normálne (graceful path unchanged)."""
    from .__main__ import _startup_archive_replay
    from .arb_history import ArbHistory
    from .incorrect_match_journal import IncorrectMatchJournal
    with tempfile.TemporaryDirectory() as tmp:
        hist_path = os.path.join(tmp, "arb_history.sqlite3")
        pending = os.path.join(tmp, "inspector-arb-pending.sqlite3")
        journal_path = os.path.join(tmp, "registry.sqlite3.incorrect-match-journal.sqlite3")
        clock = _Clock()
        h1 = ArbHistory(hist_path, clock=clock, defer_recovery=True)
        assert h1.write([("A", "run1", _rec(), META)], batch_id="seed-1") is True
        h1.close()
        term = {**_rec(state="invalid", last=200.0), "reason": "operator rejected"}
        journal = IncorrectMatchJournal(journal_path)
        journal.create({"report_id": "rep1", "opp_key": "ver:k1", "episode_since": 100.0,
                        "fingerprint": None, "pair_key": "pair1", "author": "op", "note": "test",
                        "reported_at": 200.0, "created_at": 200.0, "updated_at": 200.0,
                        "payload": {}, "finish_rows": [["A", term, "run1", META]],
                        "archive_batch_id": "term-1"})
        journal.create({"report_id": "rep2-review-pending", "opp_key": "ver:other", "episode_since": 100.0,
                        "fingerprint": None, "pair_key": "pair2", "author": "op", "note": "test",
                        "reported_at": 200.0, "created_at": 200.0, "updated_at": 200.0,
                        "payload": {}, "finish_rows": [], "archive_batch_id": "term-2"})
        journal.update_phase("rep2-review-pending", archived=True)

        h2 = ArbHistory(hist_path, clock=clock, defer_recovery=True)
        w = ArchiveWriter(h2, pending, clock=clock)
        calls = []

        def replay_if_admitted():
            calls.append(w.ram_pending)
            if not w.ram_pending and w.write([("A", "run1", term, META)], batch_id="term-1",
                                            before_recovery=True):
                journal.update_phase("rep1", archived=True)

        try:
            h2.min_free_mb = 10**9
            _startup_archive_replay(w, journal_path, replay_if_admitted)
            assert calls == [1] and w.ram_pending == 1
            state = h2._con.execute("SELECT state FROM episodes WHERE key='ver:k1'").fetchone()[0]
            assert state == "active", state   # terminál ešte nedorazil → recovery nesmie uzavrieť ako interrupted
            h2.min_free_mb = 0
            _startup_archive_replay(w, journal_path, replay_if_admitted)
            assert calls == [1, 0] and not w.recovery_held and not w.pending_count()
            state = h2._con.execute("SELECT state FROM episodes WHERE key='ver:k1'").fetchone()[0]
            assert state == "invalid", state                    # operátorovo rejected, nie interrupted
            assert h2._recovered is True
        finally:
            w.close(); h2.close()
        # Graceful restart bez pending intentu: recovery normálne.
        h3 = ArbHistory(hist_path, clock=clock, defer_recovery=True)
        w3 = ArchiveWriter(h3, pending, clock=clock)
        try:
            _startup_archive_replay(w3, journal_path, lambda: None)
            assert h3._recovered is True
        finally:
            w3.close(); h3.close()


def test_gate_new_write_queues_until_marker() -> None:
    """Bug 1 (deterministické preloženie): gated writer + nový obyčajný zápis
    (worker tick počas startup gate) — zápis sa len zaradí durable do DB
    sekvencie za markerom (False = neaplikovaný), marker MUSÍ prebehnúť pred
    ním aj po release. Prior zápis (pred gate) ide pred markerom. Promocí
    RAM→DB je gate-nezávislá (FIFO); fence je len aplikačná."""
    with tempfile.TemporaryDirectory() as tmp:
        hist = FakeHistory()
        pending = os.path.join(tmp, "pending.sqlite3")
        w = ArchiveWriter(hist, pending, clock=_Clock())
        hist.fail = True
        assert w.write([("A", "run1", _rec(key="ver:prior"), META)]) is False   # prior proces
        hist.fail = False
        w.hold_recovery()
        try:
            assert w.write([("A", "run1", _rec(key="ver:new"), META)]) is False      # nový: durable queued za markerom
            assert w.ram_pending == 0                                                  # promovované do DB, nie RAM-only
            assert _kinds(hist) == ["write"], hist.applied                         # prior (pred gate) hneď, nový nie
            assert w.flush() is True
            assert _kinds(hist) == ["write"], hist.applied                         # len prior pred markerom
            assert hist.applied[0][1][0][2]["key"] == "ver:prior"
            assert hist.recovered_count == 0
            w.release_recovery()
            assert w.flush() is True
            assert _kinds(hist) == ["write", "recover", "recover", "write"], hist.applied    # markery pred novým
            keys = [a[1][0][2]["key"] for a in hist.applied if a[0] == "write"]
            assert keys == ["ver:prior", "ver:new"]
        finally:
            w.close()


def test_startup_marker_and_post_gate_ordinary_in_ram_before_journal() -> None:
    """Main deadlock regresia: marker + post-gate obyčajná op v RAM PRED
    journal admission (storage dole pri hold aj submit). Po návrate storage
    held flush promovuje FIFO celú RAM do DB (marker, ordinary) — journal
    admission (RAM prázdna) potom vpustí terminál; ordinary ostáva
    NEAPLIKOVANÁ za gate (len durable queued), terminál ide pred markerom.
    Restart nad tým istým pending súborom zachová origin/sekvenciu aj
    receipt idempotenciu (žiadny duplicitný terminál)."""
    from .__main__ import _startup_archive_replay
    from .arb_history import ArbHistory
    from .incorrect_match_journal import IncorrectMatchJournal
    with tempfile.TemporaryDirectory() as tmp:
        hist_path = os.path.join(tmp, "arb_history.sqlite3")
        pending = os.path.join(tmp, "inspector-arb-pending.sqlite3")
        jp = os.path.join(tmp, "journal.sqlite3")
        clock = _Clock()
        h1 = ArbHistory(hist_path, clock=clock, defer_recovery=True)
        assert h1.write([("A", "run1", _rec(), META)], batch_id="seed-1") is True
        h1.close()
        term = {**_rec(state="invalid", last=200.0), "reason": "operator rejected"}
        journal = IncorrectMatchJournal(jp)
        journal.create({"report_id": "rep1", "opp_key": "ver:k1", "episode_since": 100.0,
                        "fingerprint": None, "pair_key": "pair1", "author": "op", "note": "test",
                        "reported_at": 200.0, "created_at": 200.0, "updated_at": 200.0,
                        "payload": {}, "finish_rows": [["A", term, "run1", META]],
                        "archive_batch_id": "term-1"})
        # Pending storage nedostupná od štartu writera: marker aj obyčajná
        # post-gate op ostávajú len v RAM (žiadne DB spojenie).
        os.mkdir(pending + ".dir")
        h2 = ArbHistory(hist_path, clock=clock, defer_recovery=True)
        w = ArchiveWriter(h2, pending + ".dir", clock=clock)
        w.hold_recovery()
        assert w.write([("A", "run1", _rec(key="ver:held-ordinary"), META)], batch_id="held-ord") is False
        assert w.ram_pending == 2                     # startup marker + post-gate ordinary, obe RAM
        # Storage sa vráti; startup helper: held flush promovuje RAM FIFO,
        # až potom journal admission (RAM prázdna) vpustí terminál.
        os.rmdir(pending + ".dir")
        calls = []
        def replay_if_admitted():
            calls.append(w.ram_pending)
            if not w.ram_pending and w.write([("A", "run1", term, META)], batch_id="term-1",
                                            before_recovery=True):
                journal.update_phase("rep1", archived=True)
        try:
            _startup_archive_replay(w, jp, replay_if_admitted)
            assert calls == [0], calls                                   # RAM vyprázdnená pred admission
            assert w.ram_pending == 0 and w.recovery_held is False
            assert w.pending_count() == 0
            state = h2._con.execute("SELECT state FROM episodes WHERE key='ver:k1'").fetchone()[0]
            assert state == "invalid", state                             # terminál pred recovery
            assert h2._recovered is True
            held_states = h2._con.execute(
                "SELECT state FROM episodes WHERE key='ver:held-ordinary'").fetchone()
            assert held_states is not None and held_states[0] == "active", held_states  # aplikovaná až ZA markerom, zachovaná
            # Restart: receipt term-1 idempotentný, žiadna duplicitná aplikácia.
            w.close()
            w2 = ArchiveWriter(h2, pending + ".dir", clock=clock)
            assert w2.write([("A", "run1", term, META)], batch_id="term-1",
                            before_recovery=True) is True
            assert h2._con.execute("SELECT COUNT(*) FROM episodes WHERE key='ver:k1'").fetchone()[0] == 1
            w2.close()
        finally:
            w.close(); h2.close()


def test_gate_many_deferred_markers_no_starvation() -> None:
    """Bug 2 (deterministické preloženie): >=8 odložených recover riadkov na
    čele fronty nesmie vyhladovať terminál za nimi — po gate-apply prechádza
    cursor drenáž celú frontu bez ohľadu na LIMIT."""
    with tempfile.TemporaryDirectory() as tmp:
        hist = FakeHistory()
        pending = os.path.join(tmp, "pending.sqlite3")
        w = ArchiveWriter(hist, pending, clock=_Clock())
        con = sqlite3.connect(pending)
        for i in range(10):
            con.execute("INSERT INTO archive_pending (op_id, kind, payload, created_at) VALUES (?,?,?,?)",
                        (f"mk{i}", "recover", '{"at": 1.0}', 1.0))
        con.commit(); con.close()
        w.hold_recovery()
        try:
            assert w.write([("A", "run1", _rec(state="invalid", last=200.0), META)],
                           batch_id="term-x", before_recovery=True) is True   # terminál prebehol
            assert _kinds(hist) == ["write"], hist.applied
            assert w.pending_count() == 11                                     # 10 markerov + startup marker
            w.release_recovery()
            assert w.flush() is False                                  # LIMIT 8: len časť markerov
            assert w.flush() is True
            assert hist.recovered_count == 11
        finally:
            w.close()


def test_startup_probe_review_only_no_redrain() -> None:
    """Review-only pending (archived=1): startup helper uvoľní gate a volá
    drain len raz — ďalší startup pass pri uvoľnenej gate journal znovu
    nedrenážuje (žiadny 5 s busy-retry šum); recovery prebehne normálne."""
    from .__main__ import _startup_archive_replay
    from .arb_history import ArbHistory
    from .incorrect_match_journal import IncorrectMatchJournal
    with tempfile.TemporaryDirectory() as tmp:
        hist_path = os.path.join(tmp, "arb_history.sqlite3")
        pending = os.path.join(tmp, "inspector-arb-pending.sqlite3")
        journal_path = os.path.join(tmp, "registry.sqlite3.incorrect-match-journal.sqlite3")
        clock = _Clock()
        h = ArbHistory(hist_path, clock=clock, defer_recovery=True)
        assert h.write([("A", "run1", _rec(), META)], batch_id="seed-1") is True
        h.close()
        journal = IncorrectMatchJournal(journal_path)
        journal.create({"report_id": "rev-only", "opp_key": "ver:k1", "episode_since": 100.0,
                        "fingerprint": None, "pair_key": "pair1", "author": "op", "note": "test",
                        "reported_at": 200.0, "created_at": 200.0, "updated_at": 200.0,
                        "payload": {}, "finish_rows": [], "archive_batch_id": "term-r"})
        journal.update_phase("rev-only", archived=True)   # review stále pending
        h2 = ArbHistory(hist_path, clock=clock, defer_recovery=True)
        w = ArchiveWriter(h2, pending, clock=clock)
        calls = []
        try:
            _startup_archive_replay(w, journal_path, lambda: calls.append(1))
            assert calls == [1] and w.recovery_held is False and h2._recovered is True
            _startup_archive_replay(w, journal_path, lambda: calls.append(1))
            assert calls == [1]                       # gate uvoľnená → žiadny re-drain
        finally:
            w.close(); h2.close()

def test_gate_ram_marker_bypass_terminal_with_long_suffix() -> None:
    """Confirmed: RAM startup marker (len RAM pri hold, storage dole) nesmie
    terminálne blokovať _persist_ram_locked po návrate storage: marker sa
    perzistuje do DB sekvencie (aplikáciu naďalej blokuje gate), terminál
    zaradený ZA ním sa aplikuje pred markerom a >DRAIN_LIMIT obyčajných ops
    za ním sa nestratí — po release idú v poradí až za markerom. ACK terminálu
    True len preto, že bol skutočne aplikovaný v tejto drenáži."""
    with tempfile.TemporaryDirectory() as tmp:
        pending = os.path.join(tmp, "pending.sqlite3") + ".dir"
        os.mkdir(pending)                       # pending DB nedostupná: len RAM
        hist = FakeHistory()
        w = ArchiveWriter(hist, pending, clock=_Clock())
        w.hold_recovery()
        try:
            assert w._marker_op_id in w._ram                      # marker len v RAM
            term_rows = [("A", "run1", _rec(key="ver:term", state="invalid", last=200.0), META)]
            assert w.write(term_rows, batch_id="term-ram", before_recovery=True) is False
            for i in range(10):                                   # > DRAIN_LIMIT suffix
                assert w.write([("A", "run1", _rec(key=f"ver:s{i}"), META)],
                               batch_id=f"suf-{i}") is False
            assert hist.applied == [] and hist.recovered_count == 0
            assert list(w._ram)[0] == w._marker_op_id             # FIFO: marker stále na čele RAM
            # Storage sa vráti; resubmit terminálu musí prebiť marker v promocí
            os.rmdir(pending)
            assert w.write(term_rows, batch_id="term-ram", before_recovery=True) is True
            assert _kinds(hist) == ["write"]                       # len terminál aplikovaný
            assert hist.applied[0][1][0][2]["key"] == "ver:term"
            assert hist.recovered_count == 0                       # reálne DB recovery ešte neprebehlo
            assert w._marker_op_id not in w._ram                   # marker perzistovaný do DB sekvencie (gate ho ešte neaplikuje)
            assert w.pending_count() == 11                         # marker + 10 suffix ops, nič stratené
            assert w.ram_pending == 4                              # cap 8/volanie: marker+term+6 suffix promovovaných, 4 v RAM chvoste
            w.flush()                                              # promuje chvost RAM→DB; aplikáciu za gate drží marker bariéra
            assert w.ram_pending == 0 and w.pending_count() == 11  # všetko durable queued v DB sekvencii
            assert _kinds(hist) == ["write"]
            w.release_recovery()
            for _ in range(20):
                if w.flush():
                    break
            assert w.flush() is True
            keys = [a[1][0][2]["key"] for a in hist.applied if a[0] == "write"]
            assert _kinds(hist) == ["write", "recover"] + ["write"] * 10, _kinds(hist)
            assert keys == ["ver:term"] + [f"ver:s{i}" for i in range(10)], keys
            assert hist.recovered_count == 1 and w.pending_count() == 0
        finally:
            w.close()


def test_gate_lazy_boundary_preexisting_pending_with_no_con_at_hold() -> None:
    """Boundary pri _con=None v hold_recovery: preexistujúce durable riadky
    (prior proces) nie je možné klasifikovať cez max(seq) — po reconnente
    sú prior (seq menší než budúci marker seq) a terminál za RAM markerom
    sa aplikuje až za nimi; starý auto-marker v DB čaká na release."""
    with tempfile.TemporaryDirectory() as tmp:
        pending = os.path.join(tmp, "pending.sqlite3")
        hist1 = FakeHistory()
        hist1.fail = True
        w1 = ArchiveWriter(hist1, pending, clock=_Clock())
        assert w1.write([("A", "run1", _rec(key="ver:prior1"), META)]) is False
        assert w1.write([("A", "run1", _rec(key="ver:prior2"), META)]) is False
        w1.close()                                      # durable: auto-marker + 2 writess
        hist = FakeHistory(min_free_mb=1.0)
        free = [0]                                      # rezerva: žiadne spojenie v konštruktore
        with mock.patch("surebet.inspector.archive_writer.shutil.disk_usage", _usage(free)):
            w = ArchiveWriter(hist, pending, clock=_Clock())
            assert w._con is None
            w.hold_recovery()                           # marker len v RAM, hranica lazy
            assert w._gate_seq_lazy is True and w._marker_op_id in w._ram
            free[0] = 1024**3                           # storage sa vráti
            try:
                term_rows = [("A", "run1", _rec(key="ver:term", state="invalid", last=200.0), META)]
                assert w.write(term_rows, batch_id="term-lazy", before_recovery=True) is True
                keys = [a[1][0][2]["key"] for a in hist.applied if a[0] == "write"]
                assert keys == ["ver:prior1", "ver:prior2", "ver:term"], keys
                assert hist.recovered_count == 0        # oba markery ešte pending
                assert w.pending_count() == 2           # starý auto-marker (DB) + startup marker (DB po promocí, gate neaplikuje)
                assert w._marker_op_id not in w._ram
                w.release_recovery()
                assert w.flush() is True
                assert _kinds(hist) == ["write", "write", "write", "recover", "recover"], _kinds(hist)
                assert hist.recovered_count == 2 and w.pending_count() == 0
            finally:
                w.close()

def run() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in tests:
        fn()
    print(f"archive_writer: {len(tests)} testov OK")


if __name__ == "__main__":
    run()
