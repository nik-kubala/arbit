"""Regresie backfill_v2: normalizácia stale end_kind/end_cause interrupted epizód/prechodov.

Pokrytie: DB s nastaveným backfill_v1 (ale bez v2) dostane na otvorení iba nedestruktívny
v2 pass — stĺpce aj dekódované JSON bloby interrupted riadkov bez stale end_*, platné
terminálne riadky nedotknuté, nede kódovateľné bloby ponechané (stĺpce vyčistené), žiadny
replay destruktívneho v1 reconcile. Plus consumer guardy a write() cesta pre priamy
interrupted záznam so zvyškami; pre-marker cesta: nede kódovateľný latest → SQL vyčistené,
valid terminal SQL má prioritu pred nekonzistentným blobom.
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import zlib

from .arb_history import ArbHistory, _blob, _safe_decode


class _Clock:
    def __init__(self, t: float = 1_700_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def _rec(key="ver:k1", since=100.0, last=100.0, profit=4.0, state="active", **kw):
    rec = {"key": key, "market": "1x2", "label": "Zápas", "state": state, "profit": profit,
           "best_profit": profit, "active_since": since, "first_seen": since, "last_seen": last,
           "invalid_at": None if state == "active" else last, "reason": None, "identity_verified": True,
           "identity_provisional": False, "live": False,
           "event": {"id": "ev1", "sport": "soccer", "league": "Liga", "home": "Alfa", "away": "Beta",
                     "start": since + 3600, "live": False},
           "legs": [{"bookmaker": "FortunaSK", "source": "prematch", "outcome": "home", "fixture": "f1",
                     "market_id": "m1", "selection_id": "s1", "price": 2.0, "stake": 50.0},
                    {"bookmaker": "Tipos", "source": "prematch", "outcome": "away", "fixture": "f2",
                     "market_id": "m2", "selection_id": "s2", "price": 2.1, "stake": 47.6}]}
    rec.update(kw)
    return rec


META = {"profile": {"name": "Produkcia", "version": 1, "digest": "p1"}, "config_revision": 3,
        "input": {"seq": 7, "digest": "in1", "at": 100.0}}


def _db(tmp: str) -> str:
    return os.path.join(tmp, "hist", "arb.sqlite3")


def _seed(tmp: str) -> tuple[str, int, int]:
    """DB: 1 interrupted epizóda (po reštarte), 1 platná invalid/expired epizóda. Vráti path, eids."""
    path = _db(tmp)
    h = ArbHistory(path, clock=_Clock())
    h.write([("A", "run1", _rec(), META)])
    h.write([("A", "run1", _rec(key="ver:k2", since=200.0, last=200.0, state="invalid",
                                end_kind="expired", end_cause="quote_stale",
                                publication_verified=True,
                                legs=[{**leg, "selection_id": leg["selection_id"] + "-x"}
                                      for leg in _rec()["legs"]]), META)])
    h.close()
    h2 = ArbHistory(path, clock=_Clock())          # ver:k1 -> interrupted
    con = h2._con
    # stale end_* na interrupted epizóde + jej interrupted prechode (aj v bloboch)
    con.execute("UPDATE episodes SET end_kind = 'expired', end_cause = 'quote_stale'"
                " WHERE key = 'ver:k1'")
    con.execute("UPDATE transitions SET end_kind = 'rejected', end_cause = 'identity_failed'"
                " WHERE episode_id = (SELECT id FROM episodes WHERE key = 'ver:k1')"
                " AND kind = 'interrupted'")
    for tbl, idcol in (("episodes", "latest_data"), ("transitions", "data")):
        rows = con.execute(
            f"SELECT id, {idcol} FROM {tbl} WHERE key = 'ver:k1'").fetchall() \
            if tbl == "episodes" else con.execute(
            f"SELECT id, {idcol} FROM {tbl} WHERE episode_id ="
            f" (SELECT id FROM episodes WHERE key = 'ver:k1') AND kind = 'interrupted'").fetchall()
        for rid, blob in rows:
            rec = _safe_decode(blob)
            assert rec.get("state") == "interrupted", (tbl, rec.get("state"))
            rec["end_kind"], rec["end_cause"], rec["cause"] = "expired", "quote_stale", "quote_stale"
            con.execute(f"UPDATE {tbl} SET {idcol} = ? WHERE id = ?", (_blob(rec), rid))
    # marker stav "8805e72-era": v1 nastavený, v2 chýba
    assert con.execute("SELECT 1 FROM history_meta WHERE key = 'backfill_v2'").fetchone()
    con.execute("DELETE FROM history_meta WHERE key = 'backfill_v2'")
    eids = dict(con.execute("SELECT key, id FROM episodes").fetchall())
    h2.close()
    return path, eids["ver:k1"], eids["ver:k2"]


def test_v2_normalizes_interrupted_columns_and_blobs_preserves_valid_terminal() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path, eid_int, eid_inv = _seed(tmp)
        h = ArbHistory(path, clock=_Clock(), defer_recovery=True)   # len v2 pass
        con = h._con
        assert con.execute("SELECT 1 FROM history_meta WHERE key = 'backfill_v2'").fetchone()
        # interrupted stĺpce vyčistené
        assert con.execute("SELECT end_kind, end_cause FROM episodes WHERE id = ?",
                           (eid_int,)).fetchone() == (None, None)
        assert con.execute("SELECT end_kind, end_cause FROM transitions"
                           " WHERE episode_id = ? AND kind = 'interrupted'",
                           (eid_int,)).fetchone() == (None, None)
        # platná terminálna epizóda/prechod nedotknuté
        assert con.execute("SELECT end_kind, end_cause FROM episodes WHERE id = ?",
                           (eid_inv,)).fetchone() == ("expired", "quote_stale")
        t_inv = con.execute("SELECT end_kind, end_cause FROM transitions"
                            " WHERE episode_id = ? ORDER BY at DESC LIMIT 1",
                            (eid_inv,)).fetchone()
        assert t_inv == ("expired", "quote_stale")
        # interrupted bloby bez stale polí (epizóda aj prechod)
        ep_blob = _safe_decode(con.execute("SELECT latest_data FROM episodes WHERE id = ?",
                                           (eid_int,)).fetchone()[0])
        assert ep_blob.get("state") == "interrupted"
        assert not any(k in ep_blob for k in ("end_kind", "end_cause", "cause"))
        tr_blob = _safe_decode(con.execute("SELECT data FROM transitions"
                                           " WHERE episode_id = ? AND kind = 'interrupted'",
                                           (eid_int,)).fetchone()[0])
        assert not any(k in tr_blob for k in ("end_kind", "end_cause", "cause"))
        # valid terminal blob si end_* zachováva
        inv_blob = _safe_decode(con.execute("SELECT latest_data FROM episodes WHERE id = ?",
                                            (eid_inv,)).fetchone()[0])
        assert inv_blob.get("end_kind") == "expired"
        # konzumenti: interrupted nesmie hlásiť expired/rejected ani v detaili
        eps = {e["key"]: e for g in h.episodes()["rows"] for e in g["episodes"]}
        assert eps["ver:k1"]["end_kind"] is None and eps["ver:k1"]["end_cause"] is None
        assert eps["ver:k2"]["end_kind"] == "expired"
        t_int = eps["ver:k1"]["transitions"][-1]
        assert t_int["kind"] == "interrupted" and t_int["end_kind"] is None
        assert h.episodes(end_kind="expired")["total"] == 1      # len platná terminálna skupina
        assert h.episodes(end_kind="rejected")["total"] == 0
        assert h.episodes(end_kind="interrupted")["total"] == 1
        detail = h.episode(eid_int)
        assert detail["end_kind"] is None
        assert detail["transitions"][-1]["end_kind"] is None
        assert not any(k in detail["latest"] for k in ("end_kind", "end_cause", "cause"))
        gk = detail["group_key"]
        assert h.group_episodes(gk, end_kind="expired")["total"] == 0
        assert h.group_episodes(gk, end_kind="interrupted")["total"] == 1
        h.close()
        # reopen: v2 už nastavený — údaje stabilné, žiadny replay
        h3 = ArbHistory(path, clock=_Clock(), defer_recovery=True)
        assert h3._con.execute("SELECT end_kind FROM episodes WHERE id = ?",
                               (eid_int,)).fetchone()[0] is None
        h3.close()


def test_v2_undecodable_blob_columns_cleaned_blob_untouched() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path, eid_int, _ = _seed(tmp)
        con = sqlite3.connect(path)
        con.execute("UPDATE episodes SET latest_data = ? WHERE id = ?", (b"not-zlib-ep", eid_int))
        con.execute("UPDATE transitions SET data = ? WHERE episode_id = ? AND kind = 'interrupted'",
                    (b"not-zlib-tr", eid_int))
        con.commit(); con.close()
        h = ArbHistory(path, clock=_Clock(), defer_recovery=True)
        assert h._con.execute("SELECT end_kind, end_cause FROM episodes WHERE id = ?",
                              (eid_int,)).fetchone() == (None, None)
        assert h._con.execute("SELECT data FROM transitions WHERE episode_id = ?"
                              " AND kind = 'interrupted'", (eid_int,)).fetchone()[0] == b"not-zlib-tr"
        assert h._con.execute("SELECT latest_data FROM episodes WHERE id = ?",
                              (eid_int,)).fetchone()[0] == b"not-zlib-ep"
        ep = {e["key"]: e for g in h.episodes()["rows"] for e in g["episodes"]}["ver:k1"]
        assert ep["state"] == "interrupted" and ep["end_kind"] is None
        h.close()


def test_write_interrupted_record_drops_stale_end_fields_everywhere() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        h = ArbHistory(path, clock=_Clock(), defer_recovery=True)
        rec = _rec(state="interrupted", end_kind="expired", end_cause="quote_stale",
                   cause="quote_stale", invalid_at=150.0, last=150.0)
        assert h.write([("A", "run1", rec, META)])
        assert h._con.execute("SELECT end_kind, end_cause, state FROM episodes").fetchone() == \
            (None, None, "interrupted")
        assert h._con.execute("SELECT end_kind, end_cause FROM transitions").fetchone() == (None, None)
        blob = _safe_decode(h._con.execute("SELECT latest_data FROM episodes").fetchone()[0])
        assert not any(k in blob for k in ("end_kind", "end_cause", "cause"))
        opps_blob = _safe_decode(h._con.execute("SELECT data FROM opps").fetchone()[0])
        assert not any(k in opps_blob for k in ("end_kind", "end_cause", "cause"))
        h.close()


def test_pre_marker_undecodable_latest_clears_sql_and_valid_terminal_wins() -> None:
    """Pre-marker DB (bez v1 aj v2): nede kódovateľný latest_data interrupted epizódy
    → SQL end_* vyčistené tou istou cestou. Platná terminálna epizóda s nekonzistentným
    interrupted blobom: SQL end_* má prioritu, nič sa nečistí (blob sa nemení)."""
    with tempfile.TemporaryDirectory() as tmp:
        path, eid_int, eid_inv = _seed(tmp)
        con = sqlite3.connect(path)
        con.execute("DELETE FROM history_meta WHERE key LIKE 'backfill%'")
        con.execute("UPDATE episodes SET latest_data = ? WHERE id = ?", (b"not-zlib-ep", eid_int))
        bad = _rec(state="interrupted", end_kind="expired", end_cause="quote_stale")
        con.execute("UPDATE episodes SET latest_data = ? WHERE id = ?", (_blob(bad), eid_inv))
        con.commit(); con.close()
        h = ArbHistory(path, clock=_Clock(), defer_recovery=True)
        assert h._con.execute("SELECT end_kind, end_cause FROM episodes WHERE id = ?",
                              (eid_int,)).fetchone() == (None, None)
        assert h._con.execute("SELECT latest_data FROM episodes WHERE id = ?",
                              (eid_int,)).fetchone()[0] == b"not-zlib-ep"   # blob nedotknutý
        assert h._con.execute("SELECT end_kind, end_cause FROM episodes WHERE id = ?",
                              (eid_inv,)).fetchone() == ("expired", "quote_stale")
        inv_blob = _safe_decode(h._con.execute(
            "SELECT latest_data FROM episodes WHERE id = ?", (eid_inv,)).fetchone()[0])
        assert inv_blob.get("state") == "interrupted" and inv_blob.get("end_kind") == "expired"
        assert h._con.execute("SELECT 1 FROM history_meta WHERE key = 'backfill_v2'").fetchone()
        h.close()


def test_sql_interrupted_strips_blob_regardless_of_blob_state_and_covers_first_and_opps() -> None:
    """Opačný smer nekonzistencie: SQL interrupted + blob active/invalid so stale end_* →
    strip vždy (SQL autoritatívne); first_data len keď sám hlási interrupted; opps.data rovnako."""
    with tempfile.TemporaryDirectory() as tmp:
        path, eid_int, _ = _seed(tmp)
        con = sqlite3.connect(path)
        active_blob = _rec(state="active", end_kind="expired", end_cause="quote_stale")
        con.execute("UPDATE episodes SET latest_data = ? WHERE id = ?", (_blob(active_blob), eid_int))
        con.execute("UPDATE episodes SET first_data = ? WHERE id = ?",
                    (_blob(_rec(state="interrupted", end_kind="rejected",
                                end_cause="identity_failed")), eid_int))
        inv_blob = _rec(state="invalid", end_kind="expired", end_cause="quote_stale")
        con.execute("UPDATE transitions SET data = ? WHERE episode_id = ? AND kind = 'interrupted'",
                    (_blob(inv_blob), eid_int))
        con.execute("UPDATE opps SET data = ? WHERE lane = 'A' AND key = 'ver:k1'",
                    (_blob(active_blob),))
        con.commit(); con.close()
        h = ArbHistory(path, clock=_Clock(), defer_recovery=True)
        detail_latest = _safe_decode(h._con.execute(
            "SELECT latest_data FROM episodes WHERE id = ?", (eid_int,)).fetchone()[0])
        assert detail_latest.get("state") == "active"   # blob state sa nemení, len end_* preč
        assert not any(k in detail_latest for k in ("end_kind", "end_cause", "cause"))
        first_blob = _safe_decode(h._con.execute(
            "SELECT first_data FROM episodes WHERE id = ?", (eid_int,)).fetchone()[0])
        assert not any(k in first_blob for k in ("end_kind", "end_cause", "cause"))
        tr_blob = _safe_decode(h._con.execute(
            "SELECT data FROM transitions WHERE episode_id = ? AND kind = 'interrupted'",
            (eid_int,)).fetchone()[0])
        assert not any(k in tr_blob for k in ("end_kind", "end_cause", "cause"))
        page_rows = [r for r in h.page("A") if r.get("key") == "ver:k1"]
        assert page_rows and not any(k in page_rows[0] for k in ("end_kind", "end_cause", "cause"))
        # opps.data bajty ostávajú byte-for-byte (len read projekcia čistí pohľad)
        raw_opps = _safe_decode(h._con.execute(
            "SELECT data FROM opps WHERE lane = 'A' AND key = 'ver:k1'").fetchone()[0])
        assert raw_opps.get("end_kind") == "expired"
        h.close()


def test_marked_archive_consumer_guards_never_report_interrupted_as_terminal() -> None:
    """Už-označený archív (v2 nastavený) so stale riadkami: konzumenti nesmú hlásiť
    interrupted ako expired/rejected — relational filtre ani decoded pohľad."""
    with tempfile.TemporaryDirectory() as tmp:
        path, eid_int, eid_inv = _seed(tmp)
        con = sqlite3.connect(path)
        con.execute("INSERT OR IGNORE INTO history_meta VALUES ('backfill_v2', '1')")
        con.commit(); con.close()
        h = ArbHistory(path, clock=_Clock(), defer_recovery=True)
        assert h.episodes(end_kind="expired")["total"] == 1      # len valid terminálna skupina
        assert h.episodes(end_kind="rejected")["total"] == 0
        assert h.episodes(end_kind="interrupted")["total"] == 1
        ep = {e["key"]: e for g in h.episodes()["rows"] for e in g["episodes"]}["ver:k1"]
        assert ep["end_kind"] is None and ep["end_cause"] is None
        assert ep["transitions"][-1]["end_kind"] is None
        detail = h.episode(eid_int)
        assert detail["end_kind"] is None
        assert not any(k in detail["latest"] for k in ("end_kind", "end_cause", "cause"))
        assert detail["transitions"][-1]["end_kind"] is None
        gk = detail["group_key"]
        assert h.group_episodes(gk, end_kind="expired")["total"] == 0
        assert h.group_episodes(gk, end_kind="interrupted")["total"] == 1
        h.close()


def run() -> None:
    test_v2_normalizes_interrupted_columns_and_blobs_preserves_valid_terminal()
    test_v2_undecodable_blob_columns_cleaned_blob_untouched()
    test_write_interrupted_record_drops_stale_end_fields_everywhere()
    test_pre_marker_undecodable_latest_clears_sql_and_valid_terminal_wins()
    test_sql_interrupted_strips_blob_regardless_of_blob_state_and_covers_first_and_opps()
    test_marked_archive_consumer_guards_never_report_interrupted_as_terminal()
    print("inspector history_migration_interrupted: OK")


if __name__ == "__main__":
    run()
