"""Offline testy event_projection: allowlist schéma, secret regresia, envelope.

python -m surebet.inspector.redesign.tests_event_projection
"""
from __future__ import annotations

import json

from .event_projection import project_event_read

SECRET = "SENTINEL-SECRET-DO-NOT-LEAK-9f3b"
NOW = 1_700_000_000.0


def _event_payload() -> dict:
    return {
        "now": NOW, "bookmaker": "FortunaSK", "source": "prematch", "id": "42",
        "name": "A – B", "home": "A", "away": "B", "sport": "football", "sport_raw": "Football",
        "competition": "Liga", "competition_id": "c1", "start": NOW + 3600, "live": False,
        "status": "open", "score": None, "clock": None, "complete": True, "declared_markets": 2,
        "observed_at": NOW - 5, "source_ts": None, "confirmed_at": NOW - 10, "max_age": 120,
        "received_at": NOW - 5, "first_seen": NOW - 100, "removed_at": None, "removed_why": None,
        "extra": {"event_url": f"https://bookmaker.example/{SECRET}", "cookie": SECRET},
        "link": {"url": f"https://bookmaker.example/{SECRET}", "kind": "source", "note": SECRET},
        "fixture_rejection": None,
        "source_state": {"usable": True, "state": "ok", "reasons": [f"https://x/{SECRET}", f"Bearer {SECRET}", "ok"], "deadline": NOW + 60, "session": SECRET},
        "also_in": ["live", f"https://x/{SECRET}"],
        "markets": [{
            "id": "m1", "name": "1X2", "type_id": "t1", "status": "open",
            "semantics": {"family": "h2h", "way": 3, "period": "match", "scope": "regulation",
                          "unit": None, "line": None, "side": None, "parts": [], "extra_sem": SECRET},
            "note": None, "observed_at": NOW - 5, "source_ts": None, "transport": "native",
            "confirmed_at": NOW - 10, "max_age": 120, "expires": NOW + 110,
            "key": "h2h_3way", "why": None, "detail": None, "new_at": None, "status_change": None,
            "extra": {"table_id": "t1", "auth_token": SECRET, "raw_headers": {"Cookie": SECRET}},
            "selections": [{"id": "s1", "name": "A", "role": "home", "price": 2.1, "status": "open",
                            "offered": True, "extra": {"opp_number": "1", "session_id": SECRET},
                            "move": [2.0, 2.1, NOW - 30], "new_at": None}],
            "removed_selections": [],
        }],
        "gone": [],
        "history": [{"q": 1, "t": NOW, "k": "price_up", "b": "FortunaSK", "s": "prematch",
                     "f": "42", "e": "A – B", "l": False, "m": "m1", "mn": "1X2", "si": "s1", "sn": "A",
                     "o": 2.0, "n": 2.1, "x": "", "headers": SECRET}],
        "new_sec": 300,
        "unexpected_top": SECRET,
    }


def _resolution_payload() -> dict:
    return {
        "now": NOW, "bookmaker": "NikeSK", "id": "7", "live": False, "header": "prematch",
        "reason": None, "detail": None, "fixture_rejection": None,
        "carriers": [{"stream": "prematch", "available": True, "why": [], "priority": 1,
                      "live": False, "confirmed_at": NOW - 3, "complete": True, "markets": 2, "why": [f"Bearer {SECRET}"],
                      "name": "A – B", "sport": "football", "home": "A", "away": "B",
                      "start": NOW + 60, "token": SECRET}],
        "markets": [{"id": "m1", "name": "1X2", "status": "open", "key": "h2h_3way", "why": None,
                     "detail": None, "stream": "prematch", "copies": ["prematch"], "confirmed_at": NOW - 3,
                     "selections": [{"id": "s1", "name": "A", "role": "home", "price": 1.9,
                                     "status": "open", "offered": True, "extra": {"x": SECRET}}]}],
        "excluded_markets": [{"id": "m2", "stream": "live", "reason": "stale", "detail": f"cookie={SECRET}",
                              "copies": ["live"], "note": SECRET}],
        "raw_dump": {"cookie": SECRET},
    }


def _diag_payload() -> dict:
    return {
        "now": NOW, "bookmaker": "Tipos", "unexpected": SECRET,
        "sources": [{
            "source": "prematch", "usable": True, "state": "ok", "reasons": [f"Bearer {SECRET}"], "epoch": "e1", "seq": 5,
            "collected": {"sports": 2, "competitions": 3, "fixtures": 10, "live": 1, "markets": 20,
                          "selections": 40, "offered": 38},
            "declared": {"fixtures": 10}, "pending": {}, "discovery_complete": True,
            "classified_markets": 18, "partial_fixtures": 0, "expired": 0,
            "confirmed_age": {"median": 12.5, "max": 40.0},
            "market_shortfall": [{"fixture": "9", "declared": 5, "collected": 3, "dbg": SECRET}],
            "problems": [f"https://x/{SECRET}"], "rejects": [[NOW, "batch", SECRET]],
            "store": {"gaps": 0, "session": SECRET},
            "markets": {"stale": 0, "suspended": 1, "closed": 2, "unclassified": 2, "removed_recent": 1},
            "transport": {"snapshots": 3, "gaps": 0, "cookie": SECRET},
            "duplicate_fixture_count": 1,
            "duplicate_fixtures": [{"key": "football | a – b | 1700000000.0", "ids": ["9", "10"]}],
            "store_dyn": {SECRET: 1},
            "by_sport": {"football": {"fixtures": 10, "secret": SECRET}},
            "headers": {"Set-Cookie": SECRET},
        }],
        "reports": {
            "prematch": {"bookmaker": "Tipos", "live": False, "at": NOW, "sources": ["prematch"],
                         "fixtures": 10, "events": 9, "markets": 20, "markets_exported": 18, "quotes": 36,
                         "fixture_rejections": {"identity_conflict": 1, "session": SECRET},
                         "market_rejections": {"stale": 2},
                         "unclassified": {"1X2": 3}, "unsupported": {}, "role_less": {}, "unmapped_sports": {},
                         "raw": SECRET},
            "live": None,
        },
        "transport": [{"q": 2, "t": NOW, "k": "src_gap", "b": "Tipos", "s": "prematch", "x": "gap"}],
        "resources": {"batches": 5, "fixtures_in": 50, "bytes_in": 1000, "ingest_ms_avg": 1.5,
                      "backpressure_sec": 0.0, "last_batch": NOW, "tracked_fixtures": 10, "seq": 7,
                      "process_rss_peak_mb": 123.0, "cookie": SECRET,
                      "history": {"path": f"/var/lib/{SECRET}", "rows": 100, "bytes": 2048, "pending": 0,
                                  "errors": 0, "paused": False, "first_q": 1, "last_q": 100, "missing": 0,
                                  "last_error": SECRET}},
    }


def _must_raise(fn) -> None:
    try:
        fn()
    except ValueError:
        return
    raise AssertionError("ValueError sa nespustila")


def run() -> None:
    # --- happy path + secret regresia vo všetkých nečakaných poliach
    for path, payload in (("/api/event", _event_payload()), ("/api/resolution", _resolution_payload()),
                          ("/api/diag", _diag_payload())):
        out = project_event_read(path, payload)
        assert SECRET not in json.dumps(out, ensure_ascii=False), path
        assert "extra" not in json.dumps(out), path  # arbitrary extra sa nerozbaľuje
    ev = project_event_read("/api/event", _event_payload())
    assert ev["markets"][0]["key"] == "h2h_3way"
    assert ev["markets"][0]["selections"][0]["price"] == 2.1
    assert ev["markets"][0]["selections"][0]["move"] == [2.0, 2.1, NOW - 30]
    assert ev["markets"][0]["semantics"]["family"] == "h2h"
    assert "link" not in ev and "extra" not in ev
    assert ev["history"][0]["market_name"] == "1X2"
    assert ev["source_state"]["reasons"] == ["ok"]
    assert ev["also_in"] == ["live"]

    res = project_event_read("/api/resolution", _resolution_payload())
    assert res["carriers"][0]["stream"] == "prematch"
    assert res["excluded_markets"][0] == {"id": "m2", "stream": "live", "reason": "stale",
                                          "detail": None, "copies": ["live"]}
    assert res["carriers"][0]["why"] == []

    dg = project_event_read("/api/diag", _diag_payload())
    assert dg["sources"][0]["collected"]["fixtures"] == 10
    assert dg["sources"][0]["rejects"] == [[NOW, "batch"]]  # kategória áno, voľný dôvod nie
    assert dg["reports"]["prematch"]["fixture_rejections"] == {"identity_conflict": 1}
    assert dg["sources"][0]["reasons"] == [] and dg["sources"][0]["problems"] == []
    assert dg["sources"][0]["store"] == {"gaps": 0}
    assert dg["reports"]["live"] is None
    assert "path" not in json.dumps(dg["resources"])  # history.path (filesystem) sa nepreposiela

    # --- prázdny obsah je platný (nie chyba)
    empty_ev = {"now": NOW, "bookmaker": "FortunaSK", "source": "prematch", "id": "x",
                "markets": [], "history": []}
    band = project_event_read("/api/event", empty_ev)
    assert band["markets"] == [] and band["home"] is None and band["also_in"] == []
    empty_diag = {"now": NOW, "bookmaker": "Tipos", "sources": [], "reports": {},
                  "transport": [], "resources": None}
    band = project_event_read("/api/diag", empty_diag)
    assert band["sources"] == [] and band["resources"] is None

    # --- neplatný riadok vnoreného zoznamu sa zahodí, celok prežije
    p = _event_payload()
    p["markets"] = [{"bogus": True}, p["markets"][0]]
    p["history"] = [{"q": "nie"}, p["history"][0]]
    out = project_event_read("/api/event", p)
    assert len(out["markets"]) == 1 and len(out["history"]) == 1

    # --- natívne ID s dvojbodkou (nie URL) prejde; envelope s URL id -> ValueError
    p = _event_payload()
    p["markets"][0]["selections"][0]["id"] = "sel:42:home"
    assert project_event_read("/api/event", p)["markets"][0]["selections"][0]["id"] == "sel:42:home"
    bad = _event_payload(); bad["id"] = f"https://x/{SECRET}"
    _must_raise(lambda: project_event_read("/api/event", bad))

    # --- reviewer probes: verbatim id/name/k/stream/family so secret tvarom -> riadok von
    p = _event_payload()
    p["markets"][0]["id"] = f"https://x/{SECRET}"
    p["markets"][0]["name"] = f"cookie={SECRET}"
    p["markets"][0]["selections"][0]["id"] = f"Bearer {SECRET}"
    p["markets"][0]["semantics"]["family"] = f"www.evil.example/{SECRET}"
    p["history"] = [{"q": 9, "t": NOW, "k": f"https://x/{SECRET}"}, p["history"][0]]
    out = project_event_read("/api/event", p)
    assert SECRET not in json.dumps(out, ensure_ascii=False)
    assert out["markets"] == []  # market riadok zahodený celý
    assert len(out["history"]) == 1 and out["history"][0]["q"] == 1

    p = _resolution_payload()
    p["carriers"][0]["stream"] = f"https://x/{SECRET}"
    p["excluded_markets"][0]["id"] = f"sessionid={SECRET}"
    out = project_event_read("/api/resolution", p)
    assert SECRET not in json.dumps(out, ensure_ascii=False)
    assert out["carriers"] == [] and out["excluded_markets"] == []

    p = _diag_payload()
    p["sources"][0]["market_shortfall"] = [{"fixture": f"https://x/{SECRET}", "declared": 5, "collected": 3}]
    p["sources"][0]["duplicate_fixtures"] = [{"key": f"Bearer {SECRET}", "ids": ["9"]}]
    out = project_event_read("/api/diag", p)
    assert SECRET not in json.dumps(out, ensure_ascii=False)
    assert out["sources"][0]["market_shortfall"] == []
    assert out["sources"][0]["duplicate_fixtures"] == []

    # --- reálne counter kľúče (bridge dynamika, declared markets) + typy bez float mutácie
    p = _diag_payload()
    p["reports"]["prematch"]["fixture_rejections"] = {"fixture_closed": 2, "started": 1, SECRET: 9}
    p["reports"]["prematch"]["market_rejections"] = {"market_suspended": 3}
    p["sources"][0]["declared"] = {"markets": 5, "fixtures": 1}
    out = project_event_read("/api/diag", p)
    assert out["reports"]["prematch"]["fixture_rejections"] == {"fixture_closed": 2, "started": 1}
    assert out["reports"]["prematch"]["market_rejections"] == {"market_suspended": 3}
    assert out["sources"][0]["declared"] == {"markets": 5, "fixtures": 1}
    assert all(isinstance(v, int) for v in out["sources"][0]["declared"].values())

    # --- neplatný envelope -> ValueError
    _must_raise(lambda: project_event_read("/api/event", None))
    _must_raise(lambda: project_event_read("/api/event", []))
    _must_raise(lambda: project_event_read("/api/event", {"now": NOW}))  # chýbajú povinné polia
    bad = _event_payload(); bad["now"] = "teraz"
    _must_raise(lambda: project_event_read("/api/event", bad))
    bad = _event_payload(); bad["markets"] = {}
    _must_raise(lambda: project_event_read("/api/event", bad))
    bad = _event_payload(); bad["id"] = 42
    _must_raise(lambda: project_event_read("/api/event", bad))
    bad = _resolution_payload(); del bad["excluded_markets"]
    _must_raise(lambda: project_event_read("/api/resolution", bad))
    bad = _diag_payload(); bad["reports"] = []
    _must_raise(lambda: project_event_read("/api/diag", bad))
    _must_raise(lambda: project_event_read("/api/raw", {}))  # raw cesta nikdy
    _must_raise(lambda: project_event_read("/api/anything", {}))

    print("tests_event_projection OK")


if __name__ == "__main__":
    run()
