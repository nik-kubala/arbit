"""Focused regressions: immutable group-episode paging + recent terminal-episode paging.

group_episodes: cursor keys on immutable episode id (not mutable `last`), with a
fixed head bound captured on the first page; invalid cursors are caller errors.
recent_episodes: newest terminal episodes first, anchored on the immutable latest
terminal transition id per episode, fixed transition head; groups with a live
active episode still surface their terminal episode (never as active).
"""
from __future__ import annotations

import json
import os
import tempfile

from .arb_history import ArbHistory
from .tests_arb_history import META, _Clock, _db, _rec


def _seed_group(h: ArbHistory, n: int = 5) -> str:
    """One group, n episodes in write order (increasing since/last); last episode active."""
    for i in range(n):
        h.write([("A", "run1", _rec(since=100.0 + i * 100, last=100.0 + i * 100,
                                    state="active" if i == n - 1 else "invalid",
                                    end_kind="expired" if i == n - 1 else "ended"), META)])
    return h.episodes()["rows"][0]["group_key"]

def test_group_episodes_legacy_default_and_embedded_cursor() -> None:
    """Default /group režim ostáva legacy: last DESC + [last,id] kurzor (aj vložený
    episodes_next_cursor z listu); nemonotónne `last` sa v legacy poradí doručia všetky."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        # Nemonotónne last voči id: id1 last=1000, id2 last=100, id3 last=200.
        for since, last in ((900.0, 1000.0), (50.0, 100.0), (150.0, 200.0)):
            h.write([("A", "run1", _rec(since=since, last=last, state="invalid", end_kind="ended"), META)])
        gk = h.episodes()["rows"][0]["group_key"]
        grp = h.episodes(episodes_limit=1)["rows"][0]
        assert grp["episodes_total"] == 3 and grp["episodes_next_cursor"]
        seen, cursor = [], grp["episodes_next_cursor"]
        while cursor:
            page = h.group_episodes(gk, limit=1, cursor=cursor)
            seen += [e["id"] for e in page["episodes"]]
            cursor = page["next_cursor"]
        assert len(seen) == 2 and len(set(seen)) == 2       # embedded legacy pokračuje bez straty
        first = h.group_episodes(gk, limit=2)               # legacy prvá strana: last 1000, 200
        assert [e["last_seen"] for e in first["episodes"]] == [1000.0, 200.0]
        rest = h.group_episodes(gk, limit=2, cursor=first["next_cursor"])
        assert [e["last_seen"] for e in rest["episodes"]] == [100.0] and rest["next_cursor"] is None
        h.close()


def test_group_episodes_stable_immutable_nonmonotone() -> None:
    """Stable režim (stable=True / gep kurzor): id DESC + head; nemonotónne last
    epizódy sa nestratia, neskoršie zápisy stranu neposunú, legacy kurzor → 400."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        for since, last in ((900.0, 1000.0), (50.0, 100.0), (150.0, 200.0)):
            h.write([("A", "run1", _rec(since=since, last=last, state="invalid", end_kind="ended"), META)])
        gk = h.episodes()["rows"][0]["group_key"]
        p1 = h.group_episodes(gk, limit=1, stable=True)
        assert p1["total"] == 3 and p1["episodes"][0]["last_seen"] == 200.0 and p1["next_cursor"]
        # Neskorší zápis (nová epizóda + dotyk existujúcej) nesmie walk posunúť.
        h.write([("A", "run1", _rec(since=1100.0, last=1100.0, state="invalid", end_kind="ended"), META)])
        seen = [e["id"] for e in p1["episodes"]]
        cursor = p1["next_cursor"]
        while cursor:
            page = h.group_episodes(gk, limit=1, cursor=cursor)   # gep tvar aktivuje stable sám
            assert page["total"] == 3
            seen += [e["id"] for e in page["episodes"]]
            cursor = page["next_cursor"]
        assert len(seen) == 3 and len(set(seen)) == 3 and seen == sorted(seen, reverse=True)
        try:
            h.group_episodes(gk, stable=True, cursor=json.dumps([100.0, 1]))
            raise AssertionError("legacy kurzor v stable režime mal padnúť")
        except ValueError:
            pass
        h.close()


def test_group_episodes_invalid_cursor_rejected() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        gk = _seed_group(h, 3)
        for bad in ('["gep", 1]', '["gep", "x", 9]', '["gep", 1, 9, -1]', '["gep", true, 9]'):
            try:
                h.group_episodes(gk, cursor=bad)
                raise AssertionError(f"malo odmietnuť cursor {bad!r}")
            except ValueError:
                pass
        # Legacy tolerancia ostáva: zlý legacy kurzor = prvá strana (predchádzajúce správanie).
        assert h.group_episodes(gk, cursor="bogus")["episodes"]
        h.close()


def test_recent_episodes_order_head_and_mixed_group() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        # Group X: two terminal episodes (ended 300, 700), then active again.
        h.write([("A", "run1", _rec(key="ver:x", since=100.0, last=300.0, state="invalid", end_kind="ended"), META)])
        h.write([("A", "run1", _rec(key="ver:x", since=400.0, last=700.0, state="invalid", end_kind="expired"), META)])
        h.write([("A", "run1", _rec(key="ver:x", since=800.0, last=800.0, state="active"), META)])
        # Group Y: one terminal episode (ended 500).
        h.write([("A", "run1", _rec(key="ver:y", since=200.0, last=500.0, state="invalid", end_kind="ended"), META)])
        # Group Z: active only — never in recent.
        h.write([("A", "run1", _rec(key="ver:z", since=900.0, last=900.0, state="active"), META)])
        page = h.recent_episodes(limit=2)
        rows = page["rows"]
        assert page["total"] == 3, page["total"]
        assert [r["ended_at"] for r in rows] == [700.0, 500.0]        # terminal time DESC
        assert all(r["state"] != "active" for r in rows)             # no active peer leaks in
        assert rows[0]["end_kind"] == "expired" and rows[0]["state"] == "invalid"
        assert rows[0]["latest"]["legs"] and "economics" not in rows[0]   # plain episode shape, no rollups
        assert "episodes" not in rows[0] and "group_key" in rows[0]
        # A newer terminal episode written after page 1 must not enter the walk.
        h.write([("A", "run1", _rec(key="ver:y", since=1000.0, last=1100.0, state="invalid", end_kind="ended"), META)])
        page2 = h.recent_episodes(limit=2, cursor=page["next_cursor"])
        assert page2["total"] == 3
        assert [r["ended_at"] for r in page2["rows"]] == [300.0] and page2["next_cursor"] is None
        h.close()


def test_recent_episodes_tie_and_cursor_validation() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        for i, key in enumerate(("ver:a", "ver:b")):                          # same terminal time
            h.write([("A", "run1", _rec(key=key, since=100.0, last=500.0, state="invalid", end_kind="ended"), META)])
        p1 = h.recent_episodes(limit=1)
        assert p1["total"] == 2 and len(p1["rows"]) == 1 and p1["next_cursor"]
        p2 = h.recent_episodes(limit=1, cursor=p1["next_cursor"])
        assert len(p2["rows"]) == 1 and p2["next_cursor"] is None
        assert p1["rows"][0]["id"] != p2["rows"][0]["id"]   # tie broken by transition id, no dup
        for bad in ("bogus", '["recent", 1, 2]', '["rev", 1, 9, 0]'):
            try:
                h.recent_episodes(cursor=bad)
                raise AssertionError(f"malo odmietnuť cursor {bad!r}")
            except ValueError:
                pass
        h.close()


def test_recent_episodes_filters_before_limit() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(key="ver:new", since=100.0, last=900.0, state="invalid",
                                    end_kind="ended", profit=1.0), META)])
        h.write([("A", "run1", _rec(key="ver:old", since=100.0, last=500.0, state="invalid",
                                    end_kind="ended", profit=8.0), META)])
        page = h.recent_episodes(limit=1, min_profit=5.0)                     # newest filtered out
        assert page["total"] == 1 and page["rows"][0]["ended_at"] == 500.0 and page["next_cursor"] is None
        h.close()


def test_recent_episodes_hidden_active_and_old_episode_terminal() -> None:
    """Skrytý aktívny reprezentant skupiny nesmie zmeniť recent riadok; epizóda
    uzavretá po head zachytení walku sa doň nedostane ani s pre-head stavom."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        h.write([("A", "run1", _rec(key="ver:m", since=100.0, last=400.0, state="invalid", end_kind="expired"), META)])
        h.write([("A", "run1", _rec(key="ver:m", since=500.0, last=900.0, state="active"), META)])
        h.write([("A", "run1", _rec(key="ver:o", since=100.0, last=100.0, state="active"), META)])
        page = h.recent_episodes(limit=1)
        assert page["total"] == 1 and page["rows"][0]["state"] == "invalid"
        assert page["rows"][0]["end_kind"] == "expired" and page["rows"][0]["ended_at"] == 400.0
        assert "active" not in page["rows"][0] and "episodes" not in page["rows"][0]
        h.write([("A", "run1", _rec(key="ver:o", since=100.0, last=1000.0, state="invalid", end_kind="ended"), META)])
        if page["next_cursor"]:
            again = h.recent_episodes(limit=10, cursor=page["next_cursor"])
            assert again["total"] == 1
        fresh = h.recent_episodes(limit=10)
        assert fresh["total"] == 2 and fresh["rows"][0]["ended_at"] == 1000.0
        h.close()


def test_recent_episodes_producer_group_roi_binding_and_post_head() -> None:
    """P1 regresia: poradie väzieb head→filtre. S producer/group_key/min_profit
    musia filtre platiť na epizódu; post-head mutácia ROI walk nemení."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        # Tri terminálne epizódy jednej skupiny: ROI 9 (nová), 6, 1.
        for since, last, profit in ((100.0, 150.0, 1.0), (200.0, 280.0, 6.0), (300.0, 900.0, 9.0)):
            h.write([("A", "run1", _rec(key="ver:g", since=since, last=last, state="invalid",
                                        end_kind="ended", profit=profit), META)])
        gk = h.episodes()["rows"][0]["group_key"]
        kw = dict(producer="inspector", group_key=gk, min_profit=5.0)
        page = h.recent_episodes(limit=1, **kw)
        assert page["total"] == 2 and page["rows"][0]["profit"] == 9.0 and page["rows"][0]["ended_at"] == 900.0
        # Post-head: ukončiť ešte jednu epizódu skupiny s vysokým ROI.
        h.write([("A", "run1", _rec(key="ver:g", since=1000.0, last=1100.0, state="invalid",
                                    end_kind="ended", profit=12.0), META)])
        page2 = h.recent_episodes(limit=1, cursor=page["next_cursor"], **kw)
        assert page2["total"] == 2 and page2["rows"][0]["profit"] == 6.0 and page2["next_cursor"] is None
        # Cudzí producer/group_key: filtre viažu správne hodnoty (nie head).
        assert h.recent_episodes(group_key="nope", min_profit=5.0)["total"] == 0
        assert h.recent_episodes(producer="scanner", group_key=gk, min_profit=5.0)["total"] == 0
        h.close()


def run() -> None:
    test_group_episodes_legacy_default_and_embedded_cursor()
    test_group_episodes_stable_immutable_nonmonotone()
    test_group_episodes_invalid_cursor_rejected()
    test_recent_episodes_order_head_and_mixed_group()
    test_recent_episodes_tie_and_cursor_validation()
    test_recent_episodes_filters_before_limit()
    test_recent_episodes_hidden_active_and_old_episode_terminal()
    test_recent_episodes_producer_group_roi_binding_and_post_head()
    print("inspector history recent/group paging: OK")


if __name__ == "__main__":
    run()
