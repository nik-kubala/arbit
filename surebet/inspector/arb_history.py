"""Trvalá história príležitostí arbitráže Inspectora: logicky oddelené dráhy A (produkcia) a B (tieň) v jednom
SQLite súbore v adresári histórie Inspectora (rovnaká infraštruktúra a limity ako história zmien).

Riadok = jeden výskyt príležitosti (`since` = začiatok aktívneho obdobia) s presnou verziou profilu, revíziou
konfigurácie, revíziou vstupu a časmi zistenia. Zápis len pri zmene (nový výskyt, iný zisk, koniec). Mazanie
histórie jednej alebo oboch dráh nemení aktívne príležitosti ani výpočet: aktívny výskyt sa pri ďalšej zmene
zapíše znova. Štatistiky behov (`runs`) mazanie histórie nemení. Retencia: vek a veľkosť (platí, čo nastane
skôr), pod rezervou voľného miesta sa nezapisuje a vynechané zápisy sa počítajú ako medzera.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import threading
import time
import zlib

log = logging.getLogger("surebet.inspector")
PRUNE_SEC = 60.0
PAGE_MAX = 1000
LEVEL = 6


def _decode(data) -> dict:
    """Záznam je zlib-komprimovaný JSON (≈5× menší); staršie riadky boli čistý text."""
    return json.loads(zlib.decompress(data) if isinstance(data, bytes) else data)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, started REAL NOT NULL, ended REAL, updated REAL NOT NULL,
                                 data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS opps (lane TEXT NOT NULL, run TEXT NOT NULL, key TEXT NOT NULL, since REAL NOT NULL,
                                 last REAL NOT NULL, ended REAL, state TEXT NOT NULL, profile TEXT,
                                 profile_version INTEGER, profile_digest TEXT, config_revision INTEGER,
                                 input_seq INTEGER, input_digest TEXT, verified INTEGER NOT NULL,
                                 diagnostic INTEGER NOT NULL, profit REAL, best REAL, reason TEXT, data TEXT NOT NULL,
                                 PRIMARY KEY (lane, run, key, since));
CREATE INDEX IF NOT EXISTS opps_lane_last ON opps (lane, last);
CREATE INDEX IF NOT EXISTS opps_last ON opps (last);
"""


class ArbHistory:
    def __init__(self, path: str, retain_days: float = 30.0, retain_mb: float = 256.0, min_free_mb: float = 0.0,
                 clock=time.time):
        self.path, self.retain_days, self.retain_mb, self.min_free_mb = path, retain_days, retain_mb, min_free_mb
        self._clock = clock
        self._lock = threading.Lock()
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._con = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        self._con.execute("PRAGMA auto_vacuum=INCREMENTAL")     # platí len pre nový súbor (retencia vracia miesto)
        self._con.execute("PRAGMA journal_mode=WAL")
        self._con.execute("PRAGMA synchronous=NORMAL")
        self._con.executescript(_SCHEMA)
        self._pruned = 0.0
        self.written = self.skipped = self.errors = 0
        self.cleared: dict[str, float] = {}
        self._finish_interrupted()

    def _finish_interrupted(self) -> None:
        """Beh prerušený pádom/reštartom: koniec = posledná aktualizácia; aktívne výskyty sa uzavrú ako nedokončené."""
        with self._lock:
            self._con.execute("UPDATE runs SET ended = updated WHERE ended IS NULL")
            self._con.execute("UPDATE opps SET state = 'interrupted', ended = last, "
                              "reason = 'Inspector sa reštartoval počas aktívneho výskytu' WHERE state = 'active'")

    def _disk_ok(self) -> bool:
        if not self.min_free_mb:
            return True
        try:
            return shutil.disk_usage(os.path.dirname(os.path.abspath(self.path))).free >= self.min_free_mb * 1024**2
        except OSError:
            return False

    def write(self, rows: list[tuple[str, str, dict, dict]]) -> None:
        """rows = (dráha, beh, záznam príležitosti, meta) – meta: profil, revízie, vstup."""
        if not rows:
            return
        if not self._disk_ok():
            self.skipped += len(rows)
            return
        data = []
        for lane, run, rec, meta in rows:
            profile = meta["profile"]
            rating = rec.get("match_confidence") or {}
            data.append((lane, run, rec["key"], rec["active_since"], rec["last_seen"],
                         rec["invalid_at"] if rec["state"] != "active" else None, rec["state"], profile["name"],
                         profile["version"], profile["digest"], meta["config_revision"], meta["input"]["seq"],
                         meta["input"]["digest"], int(bool(rec["identity_verified"])),
                         int(bool(rec["identity_provisional"])), rec["profit"], rec.get("best_profit"),
                         rec.get("reason"), zlib.compress(json.dumps(
                             {**rec, "score": rating.get("score"), "meta": meta}, ensure_ascii=False,
                             separators=(",", ":"), default=str).encode(), LEVEL)))
        try:
            with self._lock:
                self._con.execute("BEGIN")
                self._con.executemany(
                    "INSERT INTO opps (lane, run, key, since, last, ended, state, profile, profile_version,"
                    " profile_digest, config_revision, input_seq, input_digest, verified, diagnostic, profit, best,"
                    " reason, data) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
                    " ON CONFLICT (lane, run, key, since) DO UPDATE SET last=excluded.last, ended=excluded.ended,"
                    " state=excluded.state, input_seq=excluded.input_seq, input_digest=excluded.input_digest,"
                    " verified=excluded.verified, profit=excluded.profit, best=excluded.best,"
                    " reason=excluded.reason, data=excluded.data", data)
                self._con.execute("COMMIT")
            self.written += len(data)
        except sqlite3.Error:
            self.errors += 1
            self.skipped += len(data)
            log.exception("História arbitráže sa nezapísala")
            try:
                self._con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        self.prune()

    def save_run(self, run: dict) -> None:
        if not self._disk_ok():
            self.skipped += 1
            return
        try:
            with self._lock:
                self._con.execute(
                    "INSERT INTO runs (id, started, ended, updated, data) VALUES (?,?,?,?,?) ON CONFLICT (id) DO "
                    "UPDATE SET ended=excluded.ended, updated=excluded.updated, data=excluded.data",
                    (run["id"], run["started"], run.get("ended"), run.get("updated", self._clock()),
                     json.dumps(run, ensure_ascii=False, separators=(",", ":"), default=str)))
        except sqlite3.Error:
            self.errors += 1
            log.exception("Štatistika behu porovnania sa nezapísala")

    def prune(self, force: bool = False) -> None:
        now = self._clock()
        if not force and now - self._pruned < PRUNE_SEC:
            return
        self._pruned = now
        try:
            with self._lock:
                if self.retain_days:
                    cut = now - self.retain_days * 86400
                    self._con.execute("DELETE FROM opps WHERE last < ? AND state != 'active'", (cut,))
                    self._con.execute("DELETE FROM runs WHERE updated < ? AND ended IS NOT NULL", (cut,))
                if self.retain_mb:
                    limit = self.retain_mb * 1024**2
                    while self._size() > limit:
                        n = self._con.execute("DELETE FROM opps WHERE rowid IN (SELECT rowid FROM opps "
                                              "WHERE state != 'active' ORDER BY last LIMIT 1000)").rowcount
                        if not n:
                            break
                        self._con.execute("PRAGMA incremental_vacuum")
        except sqlite3.Error:
            self.errors += 1
            log.exception("Retencia histórie arbitráže zlyhala")

    def _size(self) -> int:
        pages = self._con.execute("PRAGMA page_count").fetchone()[0] - self._con.execute(
            "PRAGMA freelist_count").fetchone()[0]
        return pages * self._con.execute("PRAGMA page_size").fetchone()[0]

    def clear(self, lanes: list[str]) -> int:
        with self._lock:
            n = self._con.execute(f"DELETE FROM opps WHERE lane IN ({','.join('?' * len(lanes))})", lanes).rowcount
        for lane in lanes:
            self.cleared[lane] = self._clock()
        return n

    def page(self, lane: str, limit: int = 200, before: float | None = None, run: str | None = None) -> list[dict]:
        sql, args = "SELECT data FROM opps WHERE lane = ?", [lane]
        if before is not None:
            sql, args = sql + " AND last < ?", args + [before]
        if run:
            sql, args = sql + " AND run = ?", args + [run]
        sql += " ORDER BY last DESC LIMIT ?"
        with self._lock:
            rows = self._con.execute(sql, args + [max(1, min(limit, PAGE_MAX))]).fetchall()
        return [_decode(r[0]) for r in rows]

    def runs(self, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._con.execute("SELECT data FROM runs ORDER BY started DESC LIMIT ?",
                                     (max(1, min(limit, 200)),)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def stats(self) -> dict:
        with self._lock:
            counts = dict(self._con.execute("SELECT lane, COUNT(*) FROM opps GROUP BY lane").fetchall())
            runs = self._con.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
            size = self._size()
        try:
            disk = os.path.getsize(self.path) + sum(os.path.getsize(self.path + s) for s in ("-wal", "-shm")
                                                    if os.path.exists(self.path + s))
        except OSError:
            disk = None
        return {"path": self.path, "rows": counts, "runs": runs, "bytes_used": size, "bytes_on_disk": disk,
                "written": self.written, "skipped": self.skipped, "errors": self.errors, "cleared": self.cleared,
                "retain_days": self.retain_days, "retain_mb": self.retain_mb}

    def close(self) -> None:
        with self._lock:
            self._con.close()
