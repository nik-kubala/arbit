"""R8 end-reason regresie: presný scan-absent backfill (77), read-cause prepis, interrupted reason."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import zlib

from .arb_history import SCAN_ABSENT_CAUSE, ArbHistory
from .tests_arb_history import META, _Clock, _db, _rec

EXACT_REASON = ("kombinácia už nie je v aktuálnom skene; "
                "bez priameho merania zisku/ceny príčina nie je známa")


def _term(key, **kw):
    base = dict(state="invalid", end_kind="ended", end_cause="unknown", reason=EXACT_REASON)
    base.update(kw)
    return _rec(key=key, last=100.0, **base)


def _cols(h, key):
    return h._con.execute(
        "SELECT lane, producer, state, end_kind, end_cause, reason FROM episodes WHERE key = ?",
        (key,)).fetchone()


def _tcols(h, eid):
    return h._con.execute(
        "SELECT end_kind, end_cause, reason FROM transitions WHERE episode_id = ? ORDER BY id DESC LIMIT 1",
        (eid,)).fetchone()


def _seed(tmp):
    """Zapíše presné + nematchujúce riadky; marker backfillu zmaže (simulácia DB pred migráciou)."""
    path = _db(tmp)
    clock = _Clock()
    h = ArbHistory(path, clock=clock)
    h.write([("A", "run1", _term("ver:exact"), META)])
    h.write([("B", "run1", _term("ver:lane_b"), META)])
    h.write([("A", "run1", _term("ver:other_reason", reason="kurz preč"), META)])
    h.write([("A", "run1", _term("ver:expired_kind", end_kind="expired"), META)])
    h.write([("A", "run1", _term("ver:real_cause", end_cause="price_changed"), META)])
    h.close()
    s = ArbHistory(path, clock=clock, producer="scanner")
    s.record("scanner", "scanner", "scan1", _term("ver:scanner"), META)
    s.close()
    con = sqlite3.connect(path)
    con.execute("DELETE FROM history_meta WHERE key IN ('backfill_scan_absent','backfill_v2')")
    con.commit(); con.close()
    return path, clock


def test_scan_absent_backfill_exact_and_nonmatching() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path, clock = _seed(tmp)
        h = ArbHistory(path, clock=clock)          # init = backfill
        ep = _cols(h, "ver:exact")
        assert ep[4] == SCAN_ABSENT_CAUSE and ep[3] == "ended", ep
        assert _tcols(h, h._con.execute(
            "SELECT id FROM episodes WHERE key = 'ver:exact'").fetchone()[0])[1] == SCAN_ABSENT_CAUSE
        # zdrojový blob sa NEPREPISUJE: unknown ostáva v latest_data
        blob = h._con.execute(
            "SELECT latest_data FROM episodes WHERE key = 'ver:exact'").fetchone()[0]
        assert json.loads(zlib.decompress(blob))["end_cause"] == "unknown"
        for key in ("ver:lane_b", "ver:scanner", "ver:other_reason", "ver:expired_kind"):
            assert _cols(h, key)[4] == "unknown", (key, _cols(h, key))
        assert _cols(h, "ver:real_cause")[4] == "price_changed"
        h.close()
        h2 = ArbHistory(path, clock=clock)         # idempotentné
        assert _cols(h2, "ver:exact")[4] == SCAN_ABSENT_CAUSE
        h2.close()


def test_scan_absent_read_translation_new_rows() -> None:
    """Nové riadky po migrácii: stĺpec ostáva producer-verny 'unknown', read prepisuje cause."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _term("ver:exact"), META)])
        eid = h.episodes()["rows"][0]["episodes"][0]["id"]
        assert _cols(h, "ver:exact")[4] == "unknown"          # zápis nemení producer dôkaz
        grp = h.episodes()["rows"][0]
        assert grp["end_cause"] == SCAN_ABSENT_CAUSE and grp["end_kind"] == "ended"
        ep = grp["episodes"][0]
        assert ep["end_cause"] == SCAN_ABSENT_CAUSE
        assert ep["transitions"][-1]["end_cause"] == SCAN_ABSENT_CAUSE
        det = h.episode(eid)
        assert det["transitions"][-1]["end_cause"] == SCAN_ABSENT_CAUSE
        assert det["latest"]["end_cause"] == SCAN_ABSENT_CAUSE   # blob read projekcia
        h.close()


def test_unknown_cause_preserved_for_other_reasons() -> None:
    """Broad unknown→NULL NIE je správanie: iný reason nesie 'unknown' aj na reade."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _term("ver:other", reason="kurz preč"), META)])
        ep = h.episodes()["rows"][0]["episodes"][0]
        assert ep["end_cause"] == "unknown"
        h.close()


def test_interrupted_reason_on_new_writes() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(state="interrupted", reason=None), META)])
        ep = h.episodes()["rows"][0]["episodes"][0]
        assert ep["state"] == "interrupted" and ep["reason"] and "reštartoval" in ep["reason"]
        assert ep["end_kind"] is None and ep["end_cause"] is None
        t = h.episode(ep["id"])["transitions"][-1]
        assert t["kind"] == "interrupted" and t["reason"] == ep["reason"]
        h.close()
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(), META)])
        h.interrupt_run("run1", "")                # prázdny reason → kanonické doplnenie
        ep = h.episodes()["rows"][0]["episodes"][0]
        assert ep["state"] == "interrupted" and ep["reason"]
        h.close()


def test_episode_by_key_since_exact_alias_none() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(since=100.0, last=100.0), META)])
        h.write([("A", "run1", _rec(since=999.0, last=110.0), META)])   # adopcia → alias 999
        got = h.episode_by_key_since("ver:k1", 100.0)
        assert got is not None and got["since"] == 100.0 and got["latest"]["profit"] == 4.0
        assert h.episode_by_key_since("ver:k1", 999.0)["id"] == got["id"]
        assert h.episode_by_key_since("ver:k1", 555.0) is None
        assert h.episode_by_key_since("ver:other", 100.0) is None
        assert h.episode_by_key_since("ver:k1", float("nan")) is None
        h.close()


def test_compact_summary_settlement_identity() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        h = ArbHistory(path, clock=_Clock())
        h.write([("A", "run1", _rec(settlement="verified"), META)])
        grp = h.episodes()["rows"][0]
        ep = grp["episodes"][0]
        assert ep["settlement"] == "verified" and ep["identity_verified"] is True
        assert grp["settlement"] == "verified"
        assert ep["latest"]["settlement"] == "verified"
        assert ep["latest"]["identity_verified"] is True
        h.close()
        # starý summary bez polí: settlement 'unknown', identita zo stĺpca (bez hádania).
        # Strip aj latest_data, inak reopen-recovery summary doplní z plného snapshotu.
        con = sqlite3.connect(path)
        for col in ("first_summary", "latest_summary", "latest_data", "first_data"):
            blob = con.execute(f"SELECT {col} FROM episodes").fetchone()[0]
            sm = json.loads(zlib.decompress(blob))
            sm.pop("settlement", None); sm.pop("identity_verified", None)
            con.execute(f"UPDATE episodes SET {col} = ?",
                        (zlib.compress(json.dumps(sm).encode(), 6),))
        blob = con.execute("SELECT data FROM opps").fetchone()[0]
        sm = json.loads(zlib.decompress(blob))
        sm.pop("settlement", None); sm.pop("identity_verified", None)
        con.execute("UPDATE opps SET data = ?",
                    (zlib.compress(json.dumps(sm).encode(), 6),))
        con.execute("UPDATE opps SET state = 'interrupted'")   # už prerušený riadok: reopen ho neprepisuje
        con.execute("UPDATE episodes SET state = 'interrupted'")
        con.commit(); con.close()
        h2 = ArbHistory(path, clock=_Clock())
        ep2 = h2.episodes()["rows"][0]["episodes"][0]
        assert ep2["settlement"] == "unknown", ep2["settlement"]
        assert ep2["identity_verified"] is True
        h2.close()

def test_scanner_outcome_causes_read():
    """R10: price_moved/stale/timeout mapujú kind; scanner absent read prekladá unknown."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock(), producer="scanner")
        moved = _term("ver:moved", end_kind=None, end_cause="price_moved_unprofitable", reason="Po úspešnom refreshi cena klesla a kombinácia už nie je profitable.",
                      revalidation={"status": "invalidated", "cause": "price_moved_unprofitable", "completed_at": 100.0})
        h.record("scanner", "scanner", "run1", moved, META)
        stale = _term("ver:stale", end_kind=None, end_cause="revalidation_stale", reason="Refresh vrátil už expirované potvrdenie; kurz nie je čerstvo potvrdený.",
                      revalidation={"status": "invalidated", "cause": "revalidation_stale", "completed_at": 100.0})
        h.record("scanner", "scanner", "run1", stale, META)
        timeout = _term("ver:timeout", end_kind=None, end_cause="revalidation_timeout", reason="Cielené obnovenie kurzov vypršalo pred potvrdením.",
                        revalidation={"status": "invalidated", "cause": "revalidation_timeout", "completed_at": 100.0})
        h.record("scanner", "scanner", "run1", timeout, META)
        rows = {r[0]: r for r in h._con.execute("SELECT key, end_kind, end_cause FROM episodes")}
        assert rows["ver:moved"][1:] == ("ended", "price_moved_unprofitable"), rows
        assert rows["ver:stale"][1:] == ("expired", "revalidation_stale"), rows
        assert rows["ver:timeout"][1:] == ("ended", "revalidation_timeout"), rows
        eps = {e["key"]: e for g in h.episodes()["rows"] for e in g["episodes"]}
        assert eps["ver:moved"]["end_cause"] == "price_moved_unprofitable"
        assert eps["ver:stale"]["end_kind"] == "expired"
        h.close()


def run() -> None:
    test_scan_absent_backfill_exact_and_nonmatching()
    test_scan_absent_read_translation_new_rows()
    test_unknown_cause_preserved_for_other_reasons()
    test_interrupted_reason_on_new_writes()
    test_episode_by_key_since_exact_alias_none()
    test_compact_summary_settlement_identity()
    test_scanner_outcome_causes_read()
    print("end_reasons: OK")


if __name__ == "__main__":
    run()
