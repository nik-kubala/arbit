"""Focused equivalence for the Inspector history page aggregate (compact `episodes`).

The compact page used two full `episodes` scans: a base-filtered `MAX(last)` aggregate and a
global `MAX(id)` aggregate joined `USING (group_key)`. Without base filters both cover the same
group set and `glast` is never read, so the page runs one `MAX(id)` aggregate (disc_sql bez `gf`).

This file pins that path against an independent Python reference that walks the base rows
directly and re-applies the documented semantics (total bez kurzora, keyset `disc DESC,
group_key ASC`, state/end_kind nad skupinou): empty archive, NULL stĺpce, zhodné/nemonotónne
`last`, filtre + kurzor, celý keyset walk a súbežný zápis druhého writera medzi stranami.
`q` filter patrí do fallback vetvy a je pokrytý `tests_arb_history`; tu sa nemeria.
"""
from __future__ import annotations

import json
import tempfile

from .arb_history import ArbHistory, group_key
from .tests_arb_history import META, _Clock, _db, _rec

_COLUMNS = ("id, group_key, producer, lane, run, key, since, last, state, end_kind, sport, live,"
            " books, search, profit")
_FIELDS = [c.strip() for c in _COLUMNS.split(",")]
_KW = dict(producer=None, lane=None, q=None, sport=None, bookmaker=None, run=None,
           group_key_=None, live=None, min_profit=None)
_BASE = ("producer", "lane", "sport", "bookmaker", "run", "live", "min_profit")


def _legs(tag: str, bookmaker: str = "FortunaSK") -> list[dict]:
    return [{"bookmaker": bookmaker, "source": "prematch", "outcome": "home", "fixture": f"f{tag}",
             "market_id": "m1", "selection_id": "s1", "price": 2.0, "stake": 50.0},
            {"bookmaker": "Tipos", "source": "prematch", "outcome": "away", "fixture": "f2",
             "market_id": "m2", "selection_id": "s2", "price": 2.1, "stake": 47.6}]


def _event(tag: str, sport: str = "soccer") -> dict:
    return {"id": f"ev{tag}", "sport": sport, "league": "Liga", "home": f"Dom{tag}", "away": "Beta",
            "start": 4100.0, "live": False}


def _put(h: ArbHistory, tag: str, episodes: list[tuple[float, float, str]], *, lane: str = "A",
         bookmaker: str = "FortunaSK", sport: str = "soccer", profit: float = 4.0,
         end_kind: str | None = "expired") -> None:
    """Jedna skupina (`tag`) s epizódami v poradí (since, last, state); id rastie s poradom.

    Každá epizóda má vlastný `key` – uzavretá epizóda je nemenná, takže zhodný kľúč by
    ďalší zápis zahodil namiesto vzniku novej epizódy v tej istej skupine."""
    for i, (since, last, state) in enumerate(episodes):
        h.write([(lane, "run1", _rec(key=f"k{tag}-{i}", since=since, last=last, state=state,
                                     profit=profit, end_kind=end_kind if state != "active" else None,
                                     legs=_legs(tag, bookmaker), event=_event(tag, sport)), META)])


def _rows(con) -> list[dict]:
    return [dict(zip(_FIELDS, r)) for r in con.execute(f"SELECT {_COLUMNS} FROM episodes")]


def _matches(row: dict, kw: dict) -> bool:
    """Base filter podľa `_filters` bez `q`: rovnosti, `books LIKE '%|bm|%'`, `profit >= min`."""
    want_live = None if kw["live"] is None else (1 if kw["live"] in (True, 1, "1") else 0)
    return bool((not kw["producer"] or row["producer"] == kw["producer"])
                and (not kw["lane"] or row["lane"] == kw["lane"])
                and (not kw["sport"] or row["sport"] == kw["sport"])
                and (not kw["bookmaker"] or f"|{kw['bookmaker']}|" in (row["books"] or ""))
                and (not kw["run"] or row["run"] == kw["run"])
                and (not kw["group_key_"] or row["group_key"] == kw["group_key_"])
                and (want_live is None or row["live"] == want_live)
                and (kw["min_profit"] is None
                     or (row["profit"] is not None and row["profit"] >= kw["min_profit"])))


def _keep(group: list[dict], state: str | None, end_kind: str | None) -> bool:
    """Vonkajšia WHERE semantika (`g`): state aj end_kind sa rozhodujú nad skupinou a skladajú sa."""
    active = any(r["state"] == "active" for r in group)
    latest = max(group, key=lambda r: (r["last"], r["id"]))
    state_ok = (state is None or (state == "active" and active) or (state == "terminated" and not active)
                or (state not in ("active", "terminated") and not active and latest["state"] == state))
    if end_kind is None:
        return bool(state_ok)
    if end_kind == "active":
        return bool(state_ok and active)
    if end_kind == "interrupted":
        return bool(state_ok and not active and latest["state"] == "interrupted")
    seen = None if latest["state"] == "interrupted" else latest["end_kind"]
    return bool(state_ok and not active and seen == end_kind)


def _reference(h: ArbHistory, *, limit: int = 20, cursor: str | None = None, state=None,
               end_kind=None, base: dict | None = None) -> dict:
    """Nezávislá referencia (Python nad base riadkami): total, strana, kurzor a plné karty."""
    kw = dict(_KW)
    kw.update(base or {})
    with h._read_snapshot() as con:
        groups: dict[str, list[dict]] = {}
        disc: dict[str, int] = {}
        for row in _rows(con):
            gk = row["group_key"]
            disc[gk] = max(disc.get(gk, row["id"]), row["id"])
            if _matches(row, kw):
                groups.setdefault(gk, []).append(row)
        kept = [(gk, disc[gk]) for gk, grs in groups.items() if _keep(grs, state, end_kind)]
        total = len(kept)
        kept.sort(key=lambda p: (-p[1], p[0]))
        after = kept
        if cursor:
            c_disc, c_key = json.loads(cursor)
            after = [p for p in kept if p[1] < c_disc or (p[1] == c_disc and p[0] > c_key)]
        page = after[:limit]
        raw = h._compact_fetch(con, [gk for gk, _d in page], kw)
    return {"total": total, "rows": [h._group_row(gk, d, raw[gk]) for gk, d in page],
            "next_cursor": (h._disc_cursor(page[-1][1], page[-1][0])
                            if page and len(after) > limit else None)}


def _parity(h: ArbHistory, page_kw: dict) -> dict:
    """`episodes(compact=True)` musí vrátiť presne referenciu (total, poradie, karty, kurzor)."""
    kw = dict(page_kw)
    base = {k: kw.pop(k) for k in _BASE if k in kw}
    if "group_key" in kw:
        base["group_key_"] = kw.pop("group_key")
    want = _reference(h, base=base, **kw)
    got = h.episodes(compact=True, **page_kw)
    key = [(g["group_key"], g["sort_key"]) for g in got["rows"]]
    assert got["total"] == want["total"], ("total", page_kw, got["total"], want["total"])
    assert key == [(g["group_key"], g["sort_key"]) for g in want["rows"]], ("poradie", page_kw, key)
    assert got["rows"] == want["rows"], ("karty", page_kw)
    assert got["next_cursor"] == want["next_cursor"], ("next_cursor", page_kw)
    assert got["next_before"] is None and got["removed"] == [] and got["reset"] is False
    assert got["rev_cursor"]
    return got


def _gk(tag: str) -> str:
    """Skupinový kľúč tagu (identita z kanonického trhu a nôh, nie z SQL pod testom)."""
    return group_key(_rec(key=f"k{tag}-0", legs=_legs(tag), event=_event(tag)))


def _overlap(head: dict, deep: dict) -> list[str]:
    """Skupiny, ktoré sa objavili v oboch stranách naraz (duplikát keyset stránkovania)."""
    first = {g["group_key"] for g in head["rows"]}
    return [g["group_key"] for g in deep["rows"] if g["group_key"] in first]


def test_compact_page_aggregate_empty_archive() -> None:
    """Prázdny archív a strana za koncom: total 0, žiadne riadky, kurzor None; zhoda s referenciou."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        assert _parity(h, {"limit": 20})["rows"] == []
        assert _parity(h, {"limit": 20, "state": "terminated"})["total"] == 0
        # kurzor nikdy nevznikne; ručný kurzor nad prázdnym archívom = prázdna strana, total 0
        res = _parity(h, {"limit": 20, "cursor": json.dumps([5, "x"])})
        assert res["rows"] == [] and res["total"] == 0 and res["next_cursor"] is None
        h.close()


def test_compact_page_aggregate_null_columns_and_end_kind() -> None:
    """NULL `ended`/`end_kind`/`invalid_at` a interrupted: state/end_kind filter musí sedieť s referenciou."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        _put(h, "a", [(100.0, 100.0, "active")], end_kind=None)
        _put(h, "b", [(110.0, 110.0, "invalid")], end_kind=None)          # ukončená, end_kind NULL
        _put(h, "c", [(120.0, 120.0, "interrupted")], end_kind=None)      # prerušená (NULL end_kind)
        for kw in ({"limit": 20}, {"limit": 20, "state": "active"},
                   {"limit": 20, "state": "terminated"}, {"limit": 20, "state": "invalid"},
                   {"limit": 20, "end_kind": "expired"}, {"limit": 20, "end_kind": "ended"},
                   {"limit": 20, "end_kind": "interrupted"}, {"limit": 20, "end_kind": "active"}):
            _parity(h, kw)
        # end_kind="expired" nad NULL end_kind nesmie nič vrátiť, ale total musí ostať 0 (nie pád)
        assert h.episodes(compact=True, end_kind="expired")["total"] == 0
        h.close()


def test_compact_page_aggregate_ties_and_backdated_last() -> None:
    """Zhodné `last` naprieč skupinami a nemonotónne `last` voči id: poradie drží MAX(id), nie MAX(last)."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        _put(h, "a", [(100.0, 500.0, "invalid")])
        _put(h, "b", [(100.0, 500.0, "invalid")])                     # zhodný last s "a"
        _put(h, "c", [(100.0, 900.0, "invalid"), (200.0, 300.0, "invalid"),
                      (300.0, 310.0, "active")])                     # MAX(last)=900 pri id 3, MAX(id)=5
        res = _parity(h, {"limit": 20})
        assert [g["sort_key"] for g in res["rows"]] == [5, 2, 1]       # MAX(id) DESC, nie MAX(last)
        # celý keyset walk po limit=2 pokryje každú skupinu práve raz, poradie aj kurzory sedia
        seen, cursor = [], None
        while True:
            page = _parity(h, {"limit": 2, "cursor": cursor} if cursor else {"limit": 2})
            seen += [g["group_key"] for g in page["rows"]]
            cursor = page["next_cursor"]
            if not cursor:
                break
        assert len(seen) == len(set(seen)) == 3, seen
        h.close()


def test_compact_page_aggregate_filters_and_cursor() -> None:
    """Base filtre (lane/sport/bookmaker/min_profit/live) + state/end_kind + kurzor: plná zhoda."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        _put(h, "a", [(100.0, 100.0, "invalid")], lane="A", bookmaker="FortunaSK", profit=9.0)
        _put(h, "b", [(110.0, 110.0, "invalid")], lane="B", bookmaker="FortunaSK", profit=4.0)
        _put(h, "c", [(120.0, 120.0, "active")], lane="A", bookmaker="Tipos", profit=1.0)
        _put(h, "d", [(130.0, 130.0, "invalid"), (140.0, 140.0, "invalid")],
             lane="A", bookmaker="Bet365", sport="tennis", profit=7.0)
        for kw in ({"limit": 20, "lane": "A"}, {"limit": 20, "lane": "B"},
                   {"limit": 20, "sport": "tennis"}, {"limit": 20, "bookmaker": "FortunaSK"},
                   {"limit": 20, "min_profit": 4.0}, {"limit": 20, "live": "1"},
                   {"limit": 20, "lane": "A", "state": "terminated"},
                   {"limit": 20, "lane": "A", "end_kind": "expired"},
                   {"limit": 20, "state": "terminated", "end_kind": "expired"},   # skladané filtre
                   {"limit": 20, "bookmaker": "FortunaSK", "state": "active"}):
            _parity(h, kw)
        head = _parity(h, {"limit": 1, "lane": "A"})
        assert head["next_cursor"]
        deep = _parity(h, {"limit": 1, "lane": "A", "cursor": head["next_cursor"]})
        assert not _overlap(head, deep)             # keyset: žiadna skupina v dvoch stranách
        # kurzor + filter + state/end_kind naraz
        _parity(h, {"limit": 5, "lane": "A", "state": "terminated", "cursor": head["next_cursor"]})
        _parity(h, {"limit": 5, "bookmaker": "FortunaSK", "end_kind": "expired",
                    "cursor": head["next_cursor"]})
        h.close()


def test_compact_page_aggregate_concurrent_append() -> None:
    """Druhý writer medzi stranami: karty aj total ostávajú zhodné s referenciou, kurzor drží snímku."""
    with tempfile.TemporaryDirectory() as tmp:
        path = _db(tmp)
        h = ArbHistory(path, clock=_Clock())
        w = ArbHistory(path, clock=_Clock())
        _put(h, "a", [(100.0, 100.0, "invalid")])
        _put(h, "b", [(110.0, 110.0, "invalid")])
        _put(h, "c", [(120.0, 120.0, "invalid")])
        head = _parity(h, {"limit": 2})
        assert head["total"] == 3 and head["next_cursor"]
        # cudzí writer: nová epizóda skupiny "a" (disc skočí nad kurzor) + nová skupina "z"
        _put(w, "a", [(400.0, 400.0, "active")])
        _put(w, "z", [(500.0, 500.0, "invalid")])
        deep = _parity(h, {"limit": 2, "cursor": head["next_cursor"]})
        # total = 4 skupiny (nové "z"); "a" so skokovým disc sa v starej strane neobjaví
        assert deep["total"] == 4
        assert _gk("a") not in [g["group_key"] for g in deep["rows"]]
        fresh = _parity(h, {"limit": 2})
        assert fresh["rows"][0]["group_key"] == _gk("z")    # najnovší disc je nová skupina
        assert fresh["total"] == 4
        h.close()


def test_compact_page_aggregate_single_scan_shape() -> None:
    """Fast path musí byť jeden agregát (`MAX(id)`), filter vetva musí ostať pôvodná (`gf` join)."""
    h = ArbHistory(":memory:", clock=_Clock())
    seen: list[str] = []
    h._con.set_trace_callback(seen.append)
    _put(h, "a", [(100.0, 100.0, "invalid")])
    seen.clear()
    h.episodes(compact=True)
    page = [s for s in seen if "AS MATERIALIZED" in s]
    assert len(page) == 1 and page[0].count("FROM episodes") == 1, page
    assert "MAX(id) AS disc" in page[0] and "MAX(last)" not in page[0], page[0]
    seen.clear()
    h.episodes(compact=True, lane="A")          # base filter → pôvodná dvojagregátová vetva
    page = [s for s in seen if "AS MATERIALIZED" in s]
    assert len(page) == 1 and "MAX(last) AS glast" in page[0] and "JOIN" in page[0], page[0]
    h._con.set_trace_callback(None)
    h.close()


def test_compact_page_aggregate_literal_filter_guard() -> None:
    """Gate je doslovný `base == "1 = 1"`, nie „bez args" (P2-1 z recenzie).

    Kladný prípad: bez parametrov vracia `_filters` presne tautológiu s prázdnymi args → fast path
    s jedným agregátom. Simulovaný parameterless restriktívny predikát (`lane = 'A'` bez `?`, teda
    aj bez args) musí ostať na pôvodnej dvojagregátovej vetve — inak `gf` zmizne, filter sa stratí
    a do strany pribudnú skupiny mimo filtra.
    """
    h = ArbHistory(":memory:", clock=_Clock())
    _put(h, "a", [(100.0, 100.0, "invalid")], lane="A")
    _put(h, "b", [(110.0, 110.0, "invalid")], lane="A")
    _put(h, "c", [(120.0, 120.0, "invalid")], lane="B")
    seen: list[str] = []
    h._con.set_trace_callback(seen.append)
    assert h._filters("", **_KW) == ("1 = 1", [])         # presne sentinel + prázdne args
    h.episodes(compact=True, limit=20)
    page = [s for s in seen if "AS MATERIALIZED" in s]
    assert len(page) == 1 and page[0].count("FROM episodes") == 1 and "MAX(last)" not in page[0], page
    orig = ArbHistory._filters

    def literal(self, prefix, **kw):
        base, args = orig(self, prefix, **kw)
        return (base, args) if args else ("lane = 'A'", [])

    ArbHistory._filters = literal
    try:
        seen.clear()
        got = h.episodes(compact=True, limit=20)
        want = _reference(h, limit=20, base={"lane": "A"})
    finally:
        ArbHistory._filters = orig
    page = [s for s in seen if "AS MATERIALIZED" in s]
    assert len(page) == 1 and "MAX(last) AS glast" in page[0] and "JOIN" in page[0], page
    assert got["total"] == want["total"] == 2, (got["total"], want["total"])
    assert [(g["group_key"], g["sort_key"]) for g in got["rows"]] == [
        (g["group_key"], g["sort_key"]) for g in want["rows"]]
    assert got["rows"] == want["rows"] and got["next_cursor"] == want["next_cursor"]
    h._con.set_trace_callback(None)
    h.close()


def run() -> None:
    test_compact_page_aggregate_empty_archive()
    test_compact_page_aggregate_null_columns_and_end_kind()
    test_compact_page_aggregate_ties_and_backdated_last()
    test_compact_page_aggregate_filters_and_cursor()
    test_compact_page_aggregate_concurrent_append()
    test_compact_page_aggregate_single_scan_shape()
    test_compact_page_aggregate_literal_filter_guard()
    print("inspector history aggregate: OK")


if __name__ == "__main__":
    run()
