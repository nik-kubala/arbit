"""Testy admin mock dát: tvar odpovedí zodpovedá očakávaniam admin.js.

Spustenie (z koreňa worktree):
  uv run --no-project --python 3.11 --with-requirements requirements.txt python -m surebet.inspector.redesign.tests_admin_mock
"""
from __future__ import annotations

import json
import math
import socket
from pathlib import Path

from . import admin_mock

NOW = 1_700_000_100.0


def _get(routes: dict, path: str, **params):  # type: ignore[no-untyped-def]
    fn = routes[path]
    return fn({"now": str(NOW), **{k: str(v) for k, v in params.items()}})


def test_routes_keys() -> None:
    r = admin_mock.routes()
    assert set(r) == {"/api/books", "/api/ops", "/api/host", "/api/servers",
                      "/api/quality/history", "/api/bandwidth"}, r.keys()


def test_books_shape() -> None:
    books = _get(admin_mock.routes(), "/api/books")["books"]
    assert len(books) == 6
    by_key = {b["key"]: b for b in books}
    assert set(by_key) == {"fortuna", "nike", "tipos", "synottip", "stake", "tipsport"}
    tipos = by_key["tipos"]
    assert tipos["fixtures"] == 0 and tipos["usable"] is False
    assert tipos["coverage"] == {}
    assert tipos["sources"][0]["reasons"], "tipos má mať dôvod"
    syn = by_key["synottip"]
    assert syn["state"] == "degraded" and syn["usable"] is False
    assert syn["sources"][0]["fixtures"] > 0
    for b in books:
        assert b["bookmaker"] and b["state"] and b["enabled"] is True
        src = b["sources"][0]
        for field in ("source", "usable", "state", "reasons", "age", "fixtures", "endpoint"):
            assert field in src, (b["key"], field)
        assert b["coverage"] is not None and b["offering"] is not None
        assert b["feed"]["epoch"] and isinstance(b["feed"]["seq"], int)
    # syntetické hodnoty: žiadna produkčná cesta/PID sa nekopíruje
    blob = json.dumps(books)
    assert "/var/lib/surebet-server" not in blob
    assert "proxmox2" not in blob
    assert "8770" not in blob and "8780" not in blob


def test_quality_history_shape_and_ranges() -> None:
    r = admin_mock.routes()
    for minutes, step in ((15, 60), (60, 180), (360, 180), (1440, 300)):
        q = _get(r, "/api/quality/history", minutes=minutes)
        assert q["step_sec"] == step, (minutes, q["step_sec"])
        assert q["points"], minutes
        rows = q["points"][-1]["rows"]
        assert len(rows) == 7  # 6 + DOXXbet
        for row in rows:
            for f in ("bookmaker", "source", "mode", "observed_rps", "current_rps",
                      "p50", "p95", "expired_pct", "complete_pct", "changes", "overdue"):
                assert f in row, (minutes, f)
        tipos = [x for x in rows if x["bookmaker"] == "Tipos"][0]
        assert tipos["p50"] is None and tipos["observed_rps"] is None
        fortuna = [x for x in rows if x["bookmaker"] == "FortunaSK"][0]
        assert fortuna["p50"] is not None and fortuna["p95"] >= fortuna["p50"]
        assert 0 <= fortuna["expired_pct"] <= 100
        assert "resources" in q["points"][-1]
        assert q["points"][-1]["at"] > q["points"][0]["at"]
    # default bez parametra
    q = r["/api/quality/history"]({})
    assert q["points"]


def test_deterministic() -> None:
    r = admin_mock.routes()
    a = _get(r, "/api/books")
    b = _get(r, "/api/books")
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    q1 = json.dumps(_get(r, "/api/quality/history", minutes=60), sort_keys=True)
    q2 = json.dumps(_get(r, "/api/quality/history", minutes=60), sort_keys=True)
    assert q1 == q2


def test_time_evolution() -> None:
    r = admin_mock.routes()
    a = r["/api/quality/history"]({"now": str(NOW), "minutes": "60"})
    b = r["/api/quality/history"]({"now": str(NOW + 3600), "minutes": "60"})
    ra = [x for x in a["points"][-1]["rows"] if x["bookmaker"] == "FortunaSK"][0]
    rb = [x for x in b["points"][-1]["rows"] if x["bookmaker"] == "FortunaSK"][0]
    assert ra["p50"] != rb["p50"] or ra["expired_pct"] != rb["expired_pct"]


def test_ops_shape() -> None:
    ops = _get(admin_mock.routes(), "/api/ops")
    assert {o["name"] for o in ops["ops"]} == {"gateway", "fortuna", "tipos"}
    for o in ops["ops"]:
        assert "reachable" in o and "error" in o and "summary" in o
    assert ops["host"]["configured"] is True
    assert ops["host"]["host"]["host"]["hostname"] == "mock-host"
    assert ops["bookmakers"] == ["FortunaSK", "NikeSK", "Tipos", "Synottip", "Stake", "TipsportSK"]
    assert ops["conflicts"] == []
    modes = ops["modes"]
    assert "FortunaSK/prematch" in modes and "Tipos/live" in modes
    tipo_mode = modes["Tipos/prematch"]
    assert tipo_mode["fixtures"] == 0 and tipo_mode["usable"] is False
    assert tipo_mode["reasons"]
    fortuna_mode = modes["FortunaSK/prematch"]
    for f in ("fixtures", "markets", "selections", "odds_freshness", "eligible", "last_batch"):
        assert f in fortuna_mode, f
    for f in ("age_lt_30", "age_lt_120", "age_lt_600", "age_gte_600", "expired"):
        assert f in fortuna_mode["odds_freshness"]
    ing = ops["ingestion"]["per_source"]
    assert "FortunaSK/prematch" in ing
    for f in ("fixtures", "markets", "selections", "rejected_batches", "last_batch"):
        assert f in ing["FortunaSK/prematch"]
    rates = ops["rates"]["entries"]
    assert len(rates) == 6
    for e in rates:
        for f in ("bookmaker", "observed_rps", "current_rps", "success_rate", "mode"):
            assert f in e, f
    assert ops["rates"]["freshness"]["total"] == 6
    qrows = ops["quality"]["rows"]
    assert len(qrows) == 6
    for row in qrows:
        for f in ("bookmaker", "source", "mode", "state", "coverage", "freshness"):
            assert f in row, f
    fortuna = [x for x in qrows if x["bookmaker"] == "FortunaSK"][0]
    assert fortuna["coverage"]["complete_pct"] is not None
    assert fortuna["freshness"]["market"]["p50"] is not None
    collectors = ops["collectors"]
    assert any(c.get("role") == "cdp-gateway" for c in collectors)
    assert any(c.get("name") == "tipos" for c in collectors)


def test_host_shape() -> None:
    host = _get(admin_mock.routes(), "/api/host")
    assert host["configured"] is True
    assert host["error"] is None
    h = host["host"]
    assert h["schema"] == "surebet-host-status/1"
    inner = h["host"]
    assert inner["hostname"] == "mock-host"
    assert inner["cpu_count"] == 6
    assert len(inner["load"]) == 3
    assert inner["mem_total_mb"] > inner["mem_available_mb"] > 0
    assert inner["disks"] and "mock" in inner["disks"][0]["path"]
    units = h["units"]
    for name in ("surebet-server-gateway.service", "surebet-server-scanner.service",
                 "surebet-server-inspector.service", "surebet-server-tipos.service"):
        assert name in units, name
    tipos_u = units["surebet-server-tipos.service"]
    assert tipos_u["active"] == "failed" and tipos_u["restarts"] >= 1
    for u in units.values():
        for f in ("active", "sub", "since", "restarts", "memory_mb", "cpu_pct"):
            assert f in u, f
    assert any("failed" in a for a in h["alerts"])
    blob = json.dumps(host)
    assert "proxmox2" not in blob and "/var/lib/surebet-server" not in blob


def test_servers_shape() -> None:
    srv = _get(admin_mock.routes(), "/api/servers")
    assert srv["servers"] == [] and srv["ingest"] is True
    assert math.isfinite(srv["now"])


def test_bandwidth_shape_and_ranges() -> None:
    r = admin_mock.routes()
    for rng in ("1h", "6h", "24h", "nonsense"):
        bw = _get(r, "/api/bandwidth", range=rng)
        assert bw["range"] in ("1h", "6h", "24h")
        assert bw["series"] and bw["books"] and bw["sources"]
        assert bw["books"][0]["totals"]["rx"] is not None
        for pt in bw["series"]:
            assert "t" in pt and "dur" in pt and "books" in pt
            for bk in pt["books"].values():
                for f in ("net", "body", "tx", "requests", "failed"):
                    assert f in bk
        if rng == "6h":
            bw6 = bw
    tipos = [b for b in bw6["books"] if b["bookmaker"] == "Tipos"][0]
    assert tipos["fixtures"] == 0 and tipos["states"] == ["stopped"]
    assert tipos["totals"]["rx"] == 0.0
    fortuna = [b for b in bw6["books"] if b["bookmaker"] == "FortunaSK"][0]
    assert fortuna["totals"]["rx"] > 0 and fortuna["totals"]["requests"] > 0
    assert fortuna["coverage"] == 1.0
    src = [s for s in bw6["sources"] if s["bookmaker"] == "FortunaSK"][0]
    assert src["method"] == "socket-read" and src["state"] == "active"


def test_js_reads_mock_keys() -> None:
    """Kľúče, ktoré admin.js/admin_model.js čítajú, musia v mocku existovať."""
    r = admin_mock.routes()
    books = _get(r, "/api/books")["books"][0]
    ops = _get(r, "/api/ops")
    host = _get(r, "/api/host")
    q_last = _get(r, "/api/quality/history")["points"][-1]
    bw = _get(r, "/api/bandwidth")
    checks = [
        books["key"], books["bookmaker"], books["state"], books["usable"], books["enabled"],
        books["fixtures"], books["coverage"], books["sources"][0]["reasons"],
        ops["ops"][0]["name"], ops["ops"][0]["reachable"], ops["bookmaker_states"],
        ops["collectors"][0]["uploads"], ops["modes"], ops["ingestion"]["per_source"],
        ops["rates"]["entries"][0]["observed_rps"], ops["quality"]["rows"][0]["freshness"],
        host["host"]["host"]["load"], host["host"]["units"], host["host"]["alerts"],
        q_last["rows"][0]["expired_pct"], q_last["resources"]["cpu_pct"],
        bw["books"][0]["totals"], bw["series"][0]["books"], bw["sources"][0]["state"],
    ]
    assert all(c is not None for c in checks)
    js = (Path(__file__).parent / "static" / "admin.js").read_text(encoding="utf-8")
    model = (Path(__file__).parent / "static" / "admin_model.js").read_text(encoding="utf-8")
    for token in ("/api/books", "/api/ops", "/api/host", "/api/quality/history", "/api/bandwidth",
                  "/api/app/review", "observed_rps", "expired_pct", "complete_pct"):
        assert token in js or token in model, token


def run() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print(f"  ✓ {t.__name__}")
    print(f"tests_admin_mock OK ({len(tests)})")


if __name__ == "__main__":
    run()
