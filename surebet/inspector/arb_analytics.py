"""Read-only SQL agregáty nad históriou arbitráže (`arb_history.sqlite3`).

Celý výpočet beží v SQLite (`GROUP BY` + `AVG/COUNT`, `json_each` nad stĺpcom
`books`, window `ROW_NUMBER` nad `transitions`) — žiadne dekódovanie blobov,
žiadne načítavanie riadkov do Pythonu. Jediný kontakt s DB je `mode=ro`
snapshot transakcia; bez zápisu/migrácie a bez vedľajších efektov na `/api/arb`.

Sémantika (aktuálna schéma `episodes`, viď `arb_history._SCHEMA2`):
- `books` = `"|" + "|".join(sorted(bookmakerov)) + "|"` (pipe-orámovaný,
  zoradený; `arb_history._books`). Delenie v SQL: `substr(books,2,len-2)`
  → `A|B` → JSON pole cez `replace(..., '|', '","')` → `json_each`.
- Producent/dráha: `producer='inspector'` má dráhy `A` (produkcia) a `B`
  (tieň/shadow — `arb.STORE_KEY`); `producer='scanner'` má dráhu `scanner`
  (`_derived_producer`: lane `scanner` ↔ producer `scanner`, inak inspector).
  Hlavné agregáty = produkcia (`lane IN ('A','scanner')`) a prematch
  (`live` 0/NULL). Tiene (B), LIVE a cudzie dráhy sa počítajú osobitne
  v `excluded` a nikdy nevstupujú do priemerov. Producenti sú oddelene
  v `by_producer`.
- ROI je uložené percento zisku (`profit`/`best`/`first_profit`). Každý
  priemer nesie vedľa seba poctivé `n` = `COUNT(<hodnota>)`. Signed reval
  (`reval_profit`, aj záporné) sa uvádza so znamienkom a vlastným `n` —
  bez žiadneho blanket „safe" verdiktu.
"""
from __future__ import annotations

import os
import sqlite3
import urllib.parse

_BASE = "(lane = 'A' OR lane = 'scanner')"
_PREMATCH = " AND (live IS NULL OR live = 0)"
_BOOKS_OK = "books IS NOT NULL AND books != '' AND books != '||'"
# '|A|B|' → substr(...,2,len-2) = 'A|B' → JSON '["A","B"]' → json_each.value
_BOOKS_JSON = "'[\"' || replace(substr(books, 2, length(books) - 2), '|', '\",\"') || '\"]'"


def _empty() -> dict:
    z = {"n": 0, "avg_pct": None}
    return {"available": False, "scope": "prematch production (lane A+scanner, nie B/LIVE)",
            "episodes_total": 0, "by_state": {}, "by_producer": {},
            "excluded": {"shadow_B": 0, "live": 0, "other_lane": 0},
            "roi": dict(z, avg_first_pct=None, avg_first_n=0,
                        avg_best_pct=None, avg_best_n=0, median_pct=None),
            "pairs": [], "pairs_least": None, "pairs_most": None, "books": [],
            "end_kinds": {}, "end_causes": {},
            "revalidation": {"episodes_with_any": 0, "latest_status": {}, "ever": {},
                             "confirmed": dict(z), "signed_delta": dict(z)},
            "raw_vs_confirmed": {"raw": dict(z), "confirmed": dict(z),
                                 "paired": {"n": 0, "avg_raw_pct": None,
                                            "avg_confirmed_pct": None,
                                            "avg_delta_pct": None}},
            "missing": {"profit": 0, "books": 0, "first_profit": 0, "best": 0}}


def _r4(v):
    return None if v is None else round(float(v), 4)


def _has_transitions(con) -> bool:
    t = {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "transitions" not in t:
        return False
    cols = {r[1] for r in con.execute("PRAGMA table_info(transitions)")}
    return {"episode_id", "reval_status", "reval_profit", "at"}.issubset(cols)


def _roi(con, base) -> dict:
    n, avg, fn, favg, bn, bavg = con.execute(
        "SELECT COUNT(profit), AVG(profit), COUNT(first_profit), AVG(first_profit), "
        f"COUNT(best), AVG(best) FROM episodes WHERE {base}").fetchone()
    median = None
    if n:
        lo = con.execute(
            f"SELECT profit FROM episodes WHERE {base} AND profit IS NOT NULL "
            "ORDER BY profit LIMIT 1 OFFSET ?", ((n - 1) // 2,)).fetchone()[0]
        if n % 2 == 0:
            hi = con.execute(
                f"SELECT profit FROM episodes WHERE {base} AND profit IS NOT NULL "
                "ORDER BY profit LIMIT 1 OFFSET ?", (n // 2,)).fetchone()[0]
            median = _r4((lo + hi) / 2)
        else:
            median = _r4(lo)
    return {"n": n, "avg_pct": _r4(avg), "avg_first_pct": _r4(favg), "avg_first_n": fn,
            "avg_best_pct": _r4(bavg), "avg_best_n": bn, "median_pct": median}


def _pairs(con, base) -> list:
    rows = con.execute(
        "SELECT replace(substr(books,2,length(books)-2),'|',' × ') AS pair, "
        "COUNT(*) AS n, COUNT(profit), AVG(profit) "
        f"FROM episodes WHERE {base} AND length(books)-length(replace(books,'|',''))=3 "
        "GROUP BY books ORDER BY n DESC, books").fetchall()
    return [{"pair": p, "episodes": eps, "n": n, "avg_roi_pct": _r4(avg)}
            for p, eps, n, avg in rows]


def _books_agg(con, base, total) -> list:
    rows = con.execute(
        "WITH split AS ("
        "  SELECT e.profit AS profit, j.value AS book "
        f"  FROM episodes e, json_each({_BOOKS_JSON.replace('books', 'e.books')}) j "
        f"  WHERE {base} AND e.{_BOOKS_OK}) "
        "SELECT book, COUNT(*) AS episodes, COUNT(profit) AS n, AVG(profit) AS avg_roi_pct "
        "FROM split GROUP BY book ORDER BY episodes DESC, book").fetchall()
    return [{"bookmaker": b, "episodes": eps, "n": n,
             "share_pct": round(100 * eps / total, 4) if total else 0.0,
             "avg_roi_pct": _r4(avg)} for b, eps, n, avg in rows]


def _ranked_reval(con, base):
    """(SELECT ...) posledného reval prechodu epizódy v produkčnej množine."""
    b = base.replace("lane", "e.lane").replace("live", "e.live")
    return ("SELECT t.episode_id, t.reval_status, t.reval_profit FROM ("
            "  SELECT t2.episode_id, t2.reval_status, t2.reval_profit, ROW_NUMBER() OVER (PARTITION BY t2.episode_id "
            "  ORDER BY t2.at DESC, t2.id DESC) AS rn FROM transitions t2 "
            f"  JOIN episodes e ON e.id = t2.episode_id WHERE {b} "
            "  AND t2.reval_status != 'detected') t WHERE t.rn = 1")


def _revalidation(con, base) -> dict:
    z = {"n": 0, "avg_pct": None}
    if not _has_transitions(con):
        return {"episodes_with_any": 0, "latest_status": {}, "ever": {},
                "confirmed": dict(z), "signed_delta": dict(z)}
    ranked = _ranked_reval(con, base)
    latest = {str(s): c for s, c in con.execute(
        f"SELECT reval_status, COUNT(*) FROM ({ranked}) GROUP BY reval_status").fetchall()}
    b = base.replace("lane", "e.lane").replace("live", "e.live")
    ever = {str(s): c for s, c in con.execute(
        "SELECT t.reval_status, COUNT(DISTINCT t.episode_id) FROM transitions t "
        f"JOIN episodes e ON e.id = t.episode_id WHERE {b} "
        "AND t.reval_status != 'detected' GROUP BY t.reval_status").fetchall()}
    conf_n, conf_avg = con.execute(
        f"SELECT COUNT(reval_profit), AVG(reval_profit) FROM ({ranked}) "
        "WHERE reval_status = 'confirmed'").fetchone()
    sd_n, sd_avg = con.execute(
        f"SELECT COUNT(*), AVG(t.reval_profit - e.profit) FROM ({ranked}) t "
        "JOIN episodes e ON e.id = t.episode_id "
        "WHERE t.reval_profit IS NOT NULL AND e.profit IS NOT NULL").fetchone()
    return {"episodes_with_any": sum(latest.values()), "latest_status": latest,
            "ever": ever,
            "confirmed": {"n": conf_n, "avg_pct": _r4(conf_avg)},
            "signed_delta": {"n": sd_n, "avg_pct": _r4(sd_avg)}}


def _raw_vs_confirmed(con, base, roi, confirmed) -> dict:
    pair_n = 0
    pair_raw = pair_conf = None
    if _has_transitions(con):
        ranked = _ranked_reval(con, base)
        pair_n, pair_raw, pair_conf = con.execute(
            f"SELECT COUNT(*), AVG(e.profit), AVG(r.reval_profit) FROM ({ranked}) r "
            "JOIN episodes e ON e.id = r.episode_id "
            "WHERE r.reval_status = 'confirmed' AND r.reval_profit IS NOT NULL "
            "AND e.profit IS NOT NULL").fetchone()
    delta = _r4(pair_conf - pair_raw) if pair_conf is not None and pair_raw is not None else None
    return {"raw": {"n": roi["n"], "avg_pct": roi["avg_pct"]},
            "confirmed": confirmed,
            "paired": {"n": pair_n, "avg_raw_pct": _r4(pair_raw),
                       "avg_confirmed_pct": _r4(pair_conf), "avg_delta_pct": delta}}


def analytics(path: str) -> dict:
    """Agregát histórie arbitráže zo súboru `path` (JSON-serializovateľný).

    Chýbajúci súbor/tabuľka/stĺpce → `available=False` s nulovými vzorkami.
    Nikdy nevytvára ani nemení súbor; všetky agregáty počíta SQLite.
    """
    out = _empty()
    if not path or not os.path.isfile(path):
        return out
    uri = "file:" + urllib.parse.quote(os.path.abspath(path)) + "?mode=ro"
    try:
        con = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5)
    except sqlite3.Error:
        return out
    try:
        con.execute("BEGIN")
        tables = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "episodes" not in tables:
            con.execute("ROLLBACK")
            return out
        cols = {r[1] for r in con.execute("PRAGMA table_info(episodes)")}
        need = {"producer", "lane", "state", "profit", "first_profit", "best",
                "books", "end_kind", "end_cause", "live"}
        if not need.issubset(cols):
            con.execute("ROLLBACK")
            return out

        def one(sql):
            return con.execute(sql).fetchone()[0]

        def col(sql):
            return {str(r[0]): r[1] for r in con.execute(sql).fetchall()
                    if r[0] is not None}

        base = _BASE + _PREMATCH
        out["available"] = True
        out["episodes_total"] = one(f"SELECT COUNT(*) FROM episodes WHERE {base}")
        out["by_state"] = col(
            f"SELECT state, COUNT(*) FROM episodes WHERE {base} GROUP BY state")
        out["by_producer"] = col(
            f"SELECT producer, COUNT(*) FROM episodes WHERE {base} GROUP BY producer")
        out["excluded"] = {
            "shadow_B": one("SELECT COUNT(*) FROM episodes WHERE lane = 'B'"),
            "live": one("SELECT COUNT(*) FROM episodes WHERE live = 1 "
                        f"AND {_BASE}"),
            "other_lane": one("SELECT COUNT(*) FROM episodes WHERE "
                              f"NOT {_BASE} AND lane != 'B'")}
        out["roi"] = _roi(con, base)
        out["missing"] = {
            "profit": one(f"SELECT COUNT(*) FROM episodes WHERE {base} AND profit IS NULL"),
            "books": one(f"SELECT COUNT(*) FROM episodes WHERE {base} AND "
                         f"NOT ({_BOOKS_OK})"),
            "first_profit": one(f"SELECT COUNT(*) FROM episodes WHERE {base} AND first_profit IS NULL"),
            "best": one(f"SELECT COUNT(*) FROM episodes WHERE {base} AND best IS NULL")}
        out["end_kinds"] = col(
            f"SELECT end_kind, COUNT(*) FROM episodes WHERE {base} "
            "AND end_kind IS NOT NULL GROUP BY end_kind")
        out["end_causes"] = col(
            f"SELECT end_cause, COUNT(*) FROM episodes WHERE {base} "
            "AND end_cause IS NOT NULL GROUP BY end_cause")
        out["pairs"] = _pairs(con, base)
        if out["pairs"]:
            out["pairs_most"] = out["pairs"][0]
            out["pairs_least"] = out["pairs"][-1]
        out["books"] = _books_agg(con, base, out["episodes_total"])
        out["revalidation"] = _revalidation(con, base)
        out["raw_vs_confirmed"] = _raw_vs_confirmed(con, base, out["roi"], out["revalidation"]["confirmed"])
        con.execute("ROLLBACK")
        return out
    except sqlite3.Error:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        return _empty()
    finally:
        con.close()


__all__ = ["analytics"]
