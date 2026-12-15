#!/usr/bin/env python3
"""Deterministic offline adversarial fuzzer for CDP Gateway, OddsStore, and Ingestion.

Exposes:
  - run_gateway_fuzz(seed=1337, iterations=None, fast=False) -> dict
  - CLI: python3 tools/fuzz/fuzz_gateway.py [--seed N] [--iterations N] [--fast] [--json-out PATH]

Strictly offline and local (stdlib + local surebet.* modules only).
"""
from __future__ import annotations

import argparse
import copy
import gzip
import http.client
import json
import logging
import math
import os
import random
import socket
import sys
import tempfile
import threading
import time
import types
import urllib.parse
import uuid
import zlib
from dataclasses import replace
from pathlib import Path
from typing import Any

# Ensure repo root is importable when invoked as a script.
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from surebet.cdp_gateway import gateway as gw_mod
from surebet.cdp_gateway.gateway import (
    DISABLED,
    ENABLED,
    Gateway,
    SiteStates,
    _bounded,
    _bounded_package,
    make_server,
)
from surebet.ingestion import (
    bridge,
    contract,
    coverage,
    deeplink,
    freshness,
    locks,
    overlap,
    publish,
    refresh,
    runtime,
    semantics,
    store as store_mod,
    vectors,
    wire,
)
from surebet.ingestion.adapter import BatchBuilder, BookmakerInfo, Item, Same, market_times
from surebet.ingestion.contract import (
    BTTS,
    CLOCK_AHEAD_SEC,
    CLOSED,
    COMBO,
    DELTA,
    DOUBLE_CHANCE,
    DRAW_NO_BET,
    HANDICAP,
    MARGIN,
    MATCH,
    NOT_APPLICABLE,
    OPEN,
    OVERTIME,
    RANGE,
    REGULATION,
    SCHEMA,
    SNAPSHOT,
    SUSPENDED,
    TOTALS,
    WINNER,
    Batch,
    ContractError,
    Coverage,
    Fixture,
    Health,
    Market,
    Selection,
    Semantics,
    bad_markets,
    batch_problems,
    fixture_problems,
    from_json,
    iter_json,
    market_confirmed_at,
    market_problems,
    to_json,
    valid_price,
)
from surebet.ingestion.freshness import PrematchFreshnessPolicy, UNIFIED_300S_MODE
from surebet.ingestion.overlap import OverlapConsumer, parse_overlap_snapshot
from surebet.ingestion.publish import ExportFeed, HttpSink, Publisher, SinkError
from surebet.ingestion.refresh import (
    RefreshCoordinator,
    RefreshRequest,
    RefreshResult,
    STATUS_COOLDOWN,
    STATUS_ERROR,
    STATUS_FRESH_ENOUGH,
    STATUS_NOT_FOUND,
    STATUS_REFRESHED,
    STATUS_SOURCE_UNAVAILABLE,
    STATUS_TIMEOUT,
    STATUS_UNSUPPORTED,
    fixture_satisfies_fresh_enough,
    parse_boost_payload,
)
from surebet.ingestion.store import APPLIED, DUPLICATE, GAP, REJECTED, OddsStore
from surebet.ingestion.transport import jsonpatch, rate, socketio, stomp
from surebet.ingestion.transport.pool import MarketObservation, merge_partial_and_authoritative

DEFAULT_ITERATIONS = 8_400
FAST_ITERATIONS = 1_120

TARGET_WEIGHTS: dict[str, int] = {
    "gateway_http_decode": 1200,
    "gateway_ingest_and_fencing": 1500,
    "contract_and_wire_decode": 1600,
    "odds_store_invariants": 1600,
    "gateway_store_concurrency": 1300,
    "transport_decoders": 1200,
}

# ---------------------------------------------------------------------------
# Adversarial value pools
# ---------------------------------------------------------------------------

NASTY_ODDS: tuple[Any, ...] = (
    float("nan"),
    float("inf"),
    float("-inf"),
    0,
    0.0,
    -0.0,
    -1,
    -2.5,
    1,
    1.0,
    0.999999,
    10**400,
    -(10**400),
    True,
    False,
    "1,95",
    "2.05",
    "NaN",
    "Infinity",
    "",
    [2.1],
    {"price": 2.1},
)

NASTY_TIMESTAMPS: tuple[Any, ...] = (
    float("nan"),
    float("inf"),
    float("-inf"),
    0,
    0.0,
    -1,
    -1e9,
    -1e14,
    1e20,
    1e308,
    10**400,
    -(10**400),
    True,
    False,
    "1800000000",
    "2026-03-29T02:30:00+02:00",
    None,
    [1800000000],
    {"ts": 1800000000},
    # Real boundary timestamps: DST transitions (Europe/Bratislava 2026), Y2038, Y9999, epoch 0
    1774746000.0,  # 2026-03-29 01:00 UTC (DST spring forward)
    1792890000.0,  # 2026-10-25 01:00 UTC (DST fall back)
    2147483647.0,  # 32-bit signed max
    2147483648.0,  # 32-bit signed overflow
    253402300799.0,  # 9999-12-31 23:59:59 UTC
    253402300800.0,  # 10000-01-01 overflow
)

NASTY_STRINGS: tuple[str, ...] = (
    "",
    " ",
    "\t\r\n",
    "a\x00b",
    "Žluťoučký kůň úpěl ďábelské ódy ĽŠČŤŽÝÁÍÉÚÄÔ",
    "مرحبا\u202eاختبار\u202c",
    "A\u0301" * 64,
    "⚽🏆🔥" * 20,
    "../etc/passwd",
    "http://[::1/bad",
    "x" * 16_384,
    '{"nested": "quote\\"}',
    "foo\nbar",
    "12345678-1234-1234-1234-1234567890ab\n",
    "\ufeffbom\u200bzwsp",
)

UNHASHABLE_VALUES: tuple[Any, ...] = (
    [],
    ["x"],
    {},
    {"k": "v"},
    [{"nested": [1, 2]}],
)

NASTY_SCALARS: tuple[Any, ...] = (
    None,
    True,
    False,
    0,
    -1,
    1,
    1.5,
    float("nan"),
    float("inf"),
    float("-inf"),
    "",
    "1,95",
    "false",
    "true",
    "NaN",
    "Infinity",
    "Žščťžýáíé\x00\u202e",
    [],
    ["a"],
    {},
    {"a": 1},
)

VALID_SPORTS = ("soccer", "icehockey", "basketball", "handball", "tennis", "tabletennis", "volleyball", "esports")

BASE_NOW = 1_800_000_000.0


class _Clock:
    def __init__(self, t: float = BASE_NOW):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t


def _rand_nasty(rng: random.Random) -> Any:
    choice = rng.randrange(5)
    if choice == 0:
        return rng.choice(NASTY_SCALARS)
    if choice == 1:
        return rng.choice(NASTY_STRINGS)
    if choice == 2:
        return rng.choice(NASTY_ODDS)
    if choice == 3:
        return rng.choice(NASTY_TIMESTAMPS)
    return copy.deepcopy(rng.choice(UNHASHABLE_VALUES))


def _allocate_counts(total_iterations: int) -> dict[str, int]:
    total_weight = sum(TARGET_WEIGHTS.values())
    counts: dict[str, int] = {}
    assigned = 0
    names = list(TARGET_WEIGHTS.keys())
    for name in names[:-1]:
        n = max(1, (total_iterations * TARGET_WEIGHTS[name]) // total_weight)
        counts[name] = n
        assigned += n
    counts[names[-1]] = max(1, total_iterations - assigned)
    return counts


# ---------------------------------------------------------------------------
# Helpers: synthetic fixtures, fake cdp_source, store invariant checker
# ---------------------------------------------------------------------------

def _valid_selection(sid: str, price: float, role: str | None = None, status: str = OPEN) -> Selection:
    return Selection(id=sid, name=f"Sel {sid}", price=price, status=status, role=role, extra={})


def _valid_market(
    mid: str = "m1",
    p1: float = 2.1,
    px: float = 3.4,
    p2: float = 3.6,
    *,
    confirmed_at: float | None = BASE_NOW,
    max_age: float | None = 300.0,
    status: str = OPEN,
    observed_at: float = BASE_NOW,
) -> Market:
    return Market(
        id=mid,
        name="1X2",
        type_id="1x2",
        status=status,
        semantics=Semantics(WINNER, 3, MATCH, REGULATION),
        selections=(
            _valid_selection(f"{mid}-1", p1, "home"),
            _valid_selection(f"{mid}-x", px, "draw"),
            _valid_selection(f"{mid}-2", p2, "away"),
        ),
        observed_at=observed_at,
        confirmed_at=confirmed_at,
        max_age=max_age,
        extra={},
    )


def _valid_fixture(
    fid: str = "fx1",
    at: float = BASE_NOW,
    *,
    markets: tuple[Market, ...] | None = None,
    sport: str = "soccer",
    live: bool = False,
    status: str = OPEN,
    complete: bool = True,
    max_age: float = 300.0,
    start: float | None = None,
) -> Fixture:
    if markets is None:
        markets = (_valid_market("m1", confirmed_at=at, observed_at=at, max_age=max_age),)
    return Fixture(
        id=fid,
        name="Slovan Bratislava - Spartak Trnava",
        sport_raw="football",
        sport=sport,
        competition="Niké liga",
        home="Slovan Bratislava",
        away="Spartak Trnava",
        start=at + 3600.0 if start is None else start,
        live=live,
        status=status,
        complete=complete,
        confirmed_at=at,
        max_age=max_age,
        observed_at=at,
        markets=markets,
        extra={},
    )


def _valid_batch_json(at: float = BASE_NOW, seq: int = 1, kind: str = SNAPSHOT, after: int | None = None) -> dict:
    b = Batch(
        bookmaker="FakeBook",
        source="prematch",
        epoch="ep-fuzz",
        seq=seq,
        kind=kind,
        after=after,
        at=at,
        health=Health(True, "ok", (), 60.0),
        fixtures=(_valid_fixture("fx1", at),),
        coverage=Coverage({"fixtures": 1}, {}, True, ()),
    )
    return to_json(b)


def _assert_store_clean(store: OddsStore, now: float, *, check_bridge: bool = True) -> None:
    """Strict non-negotiable data integrity invariants over every fixture in OddsStore."""
    views = store.sources(now=now)
    seen_books: set[str] = set()
    for v in views:
        seen_books.add(v.bookmaker)
        assert isinstance(v.bookmaker, str) and v.bookmaker, f"invalid bookmaker {v.bookmaker!r}"
        assert isinstance(v.source, str) and v.source, f"invalid source {v.source!r}"
        for fx in v.fixtures:
            assert isinstance(fx.id, str) and fx.id, f"bad fixture id: {fx.id!r}"
            assert isinstance(fx.live, bool), f"non-bool fixture.live: {fx.live!r}"
            assert isinstance(fx.confirmed_at, (int, float)) and not isinstance(fx.confirmed_at, bool), (
                f"bad confirmed_at type: {fx.confirmed_at!r}"
            )
            assert math.isfinite(fx.confirmed_at) and fx.confirmed_at > 0, (
                f"non-finite/non-positive confirmed_at: {fx.confirmed_at!r}"
            )
            assert isinstance(fx.max_age, (int, float)) and not isinstance(fx.max_age, bool), (
                f"bad max_age type: {fx.max_age!r}"
            )
            assert math.isfinite(fx.max_age) and fx.max_age > 0, f"bad max_age: {fx.max_age!r}"
            if fx.start is not None:
                assert isinstance(fx.start, (int, float)) and not isinstance(fx.start, bool) and math.isfinite(fx.start), (
                    f"bad start: {fx.start!r}"
                )
            assert isinstance(fx.extra, dict) or hasattr(fx.extra, "get"), f"non-mapping fixture.extra: {fx.extra!r}"
            seen_mids: set[str] = set()
            for m in fx.markets:
                assert isinstance(m.id, str) and m.id and m.id not in seen_mids, f"bad/dup market id: {m.id!r}"
                seen_mids.add(m.id)
                if m.confirmed_at is not None:
                    assert (
                        isinstance(m.confirmed_at, (int, float))
                        and not isinstance(m.confirmed_at, bool)
                        and math.isfinite(m.confirmed_at)
                        and m.confirmed_at > 0
                    ), f"bad market confirmed_at: {m.confirmed_at!r}"
                seen_sids: set[str] = set()
                for s in m.selections:
                    assert isinstance(s.id, str) and s.id and s.id not in seen_sids, f"bad/dup sel id: {s.id!r}"
                    seen_sids.add(s.id)
                    if s.price is not None:
                        assert valid_price(s.price), f"POISONED ODDS IN STORE: {s.price!r} in {fx.id}/{m.id}/{s.id}"
        # Coverage and wire serialization must never crash on stored data.
        cov_out = coverage.measure(v, now)
        assert isinstance(cov_out, dict)
        batch = store.changes(v.bookmaker, v.source, now=now)
        if batch is not None:
            raw_json = to_json(batch)
            # Ensure strict JSON without NaN/Infinity on valid prices/timestamps.
            assert isinstance(raw_json, dict)
            chunks = b"".join(iter_json(batch, framed=True))
            assert chunks.endswith(b"null\n")
    if check_bridge:
        for bm in seen_books:
            for live in (False, True):
                events, rep = bridge.export(store, bm, live, now)
                for ev in events:
                    for _mk, sides in ev.markets.items():
                        for _role, quotes in sides.items():
                            for q in quotes:
                                assert valid_price(q.price), f"POISONED ODDS IN EXPORT: {q.price!r}"
                bridge._STATIC.pop((bm, live), None)


def _fake_cdp_module(
    site: str = "fakebook",
    hosts: tuple[str, ...] = ("fake.example",),
    bookmaker: str = "FakeBook",
    *,
    strict: bool = False,
    requires_gen: bool = False,
) -> types.ModuleType:
    mod = types.ModuleType(f"fuzz_cdp_{site}")
    mod.SITE = site
    mod.HOSTS = hosts
    mod.SOURCE = "prematch"
    if strict:
        mod.GENERATION_FENCED_MARKERS = True
    if requires_gen:
        mod.REQUIRES_GENERATION = True
    info_obj = BookmakerInfo(site, bookmaker, bookmaker, f"https://{hosts[0]}/", True, False)

    class CaptureSource:
        info = info_obj

        def __init__(self, clock=None):
            self._clock = clock or time.time
            self.builder = BatchBuilder(self.info.bookmaker, "prematch", self._clock)
            self.fx: dict[str, Fixture] = {}
            self.accepted_items: list[dict] = []
            self.resyncs = 0

        def accept(self, item: dict) -> str | None:
            self.accepted_items.append(item)
            d = item.get("data")
            if not isinstance(d, dict) or not isinstance(d.get("id"), str) or not d["id"]:
                return "parse_error"
            price = d.get("price", 2.1)
            at = item["captured_at"]
            mid = str(d.get("market_id", "1x2"))
            s1 = Selection("1", "Home", price, role="home")
            s2 = Selection("2", "Draw", 3.4, role="draw")
            s3 = Selection("3", "Away", 3.6, role="away")
            m = Market(
                mid,
                "1X2",
                (s1, s2, s3),
                type_id="1x2",
                semantics=Semantics(WINNER, 3, MATCH, REGULATION),
                observed_at=at,
                confirmed_at=at,
                max_age=300.0,
            )
            self.fx[d["id"]] = Fixture(
                d["id"],
                "Home - Away",
                "football",
                at,
                300.0,
                (m,),
                sport="soccer",
                home="Home",
                away="Away",
                start=at + 3600.0,
                observed_at=at,
            )
            return None

        def collect(self):
            if not self.fx:
                return []
            return [self.builder.build([Item.of(f) for f in self.fx.values()], Health(True, "ok", (), 60.0))]

        def resync(self, source: str):
            self.resyncs += 1
            self.builder.reset()

        def plan(self, now: float, peers):
            return {"wanted": sorted(self.fx)[:50], "peers": len(peers)}

        def status(self):
            return {"fixtures": len(self.fx)}

    mod.CaptureSource = CaptureSource
    return mod


# ---------------------------------------------------------------------------
# Target 1: Gateway + Wire HTTP decoding & schema validation
# ---------------------------------------------------------------------------

def _raw_http_request(
    port: int,
    method: str,
    path: str,
    headers: dict[str, str],
    body: bytes = b"",
    *,
    raw_request_line: bytes | None = None,
    timeout: float = 2.0,
) -> tuple[int, bytes]:
    """Send raw HTTP/1.1 request over loopback socket and parse status code + body."""
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        if raw_request_line is not None:
            head = raw_request_line + b"\r\n"
        else:
            head = f"{method} {path} HTTP/1.1\r\n".encode("latin1")
        hdr_lines = [b"Host: 127.0.0.1", b"Connection: close"]
        for k, v in headers.items():
            hdr_lines.append(f"{k}: {v}".encode("latin1", errors="replace"))
        req = head + b"\r\n".join(hdr_lines) + b"\r\n\r\n" + body
        sock.sendall(req)
        chunks = []
        while True:
            try:
                part = sock.recv(65536)
            except socket.timeout:
                break
            if not part:
                break
            chunks.append(part)
    data = b"".join(chunks)
    if not data:
        raise AssertionError(f"Empty HTTP response (server crashed/dropped connection) for {method} {path!r}")
    sep = data.find(b"\r\n\r\n")
    if sep < 0:
        raise AssertionError(f"Malformed HTTP response without header separator: {data[:200]!r}")
    status_line = data[: data.find(b"\r\n")].decode("latin1", errors="replace")
    parts = status_line.split(" ", 2)
    if len(parts) < 2 or not parts[1].isdigit():
        raise AssertionError(f"Bad HTTP status line: {status_line!r}")
    return int(parts[1]), data[sep + 4 :]


def _fuzz_gateway_http_decode(rng: random.Random, count: int, seed: int) -> tuple[int, list[dict]]:
    passed = 0
    failures: list[dict] = []
    clock = _Clock(BASE_NOW)
    ingest_tok = "fuzz-ingest-tok"
    odds_tok = "fuzz-odds-tok"

    with tempfile.TemporaryDirectory(prefix="fuzz_gw_http_") as tmp:
        mods = {
            "fakebook": _fake_cdp_module("fakebook", ("fake.example",), "FakeBook"),
            "nike": _fake_cdp_module("nike", ("nike.sk",), "NikeSK", strict=True),
            "stake": _fake_cdp_module("stake", ("stake.com",), "Stake", strict=True),
        }
        gw = Gateway(["fakebook", "nike", "stake"], tmp, clock=clock, lock_dir="", modules=mods)
        # Seed initial valid data so /api/status and /odds/v1/changes have active state
        gw.ingest([{"url": "https://fake.example/api/x", "data": {"id": "init1", "price": 2.2}, "captured_at": clock.t}])
        gw.pump()
        srv = make_server(gw, "127.0.0.1", 0, ingest_token=ingest_tok, odds_token=odds_tok)
        srv.daemon_threads = True
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()

        # Also start a wire.serve instance on a second loopback port to fuzz wire HTTP too
        wire_srv = wire.serve(gw.store, "127.0.0.1", 0, token=odds_tok, boost=gw.accept_boost, refresh=gw.request_refresh)
        wire_port = wire_srv.server_address[1]

        try:
            for idx in range(count):
                case_desc = ""
                try:
                    kind = idx % 14
                    if kind == 0:
                        # Deeply nested JSON (RecursionError probe) across all POST endpoints
                        depth = rng.choice((600, 1200, 2000))
                        nested = (b"[" * depth) + (b"]" * depth)
                        ep = rng.choice((
                            "/api/ingest",
                            "/api/extension-heartbeat",
                            "/api/ingest-nike-generation",
                            "/api/ingest-stake-generation",
                            "/api/ingest-verify-result",
                            "/odds/v1/boost",
                            "/odds/v1/refresh",
                        ))
                        tok_hdr = (
                            {wire.TOKEN_HEADER: odds_tok}
                            if ep.startswith("/odds/")
                            else {"X-Ingest-Token": ingest_tok}
                        )
                        case_desc = f"nested_json depth={depth} ep={ep}"
                        code, resp = _raw_http_request(
                            port, "POST", ep, {**tok_hdr, "Content-Length": str(len(nested))}, nested
                        )
                        expected_codes = (200, 400) if ep in ("/api/ingest", "/api/extension-heartbeat") else (400,)
                        assert code in expected_codes, f"expected {expected_codes} for {case_desc}, got {code}: {resp[:120]!r}"
                        json.loads(resp.decode("utf-8"), parse_constant=_reject_nan)

                    elif kind == 1:
                        # NaN / Infinity / -Infinity in JSON bodies
                        tok = rng.choice(("NaN", "Infinity", "-Infinity"))
                        ep = rng.choice((
                            "/api/ingest",
                            "/api/extension-heartbeat",
                            "/api/ingest-nike-generation",
                            "/api/ingest-verify-result",
                            "/odds/v1/boost",
                            "/odds/v1/refresh",
                        ))
                        if ep == "/api/ingest":
                            payload = (
                                '{"items":[{"url":"https://fake.example/__surebet_state","data":{"v":'
                                + tok
                                + '},"captured_at":1800000000}]}'
                            ).encode("utf-8")
                        elif ep == "/api/extension-heartbeat":
                            payload = ('{"v":' + tok + ',"version":"1.0"}').encode("utf-8")
                        elif ep == "/api/ingest-nike-generation":
                            payload = ('{"previous":' + tok + ',"claim":"12345678-1234-1234-1234-1234567890ab"}').encode()
                        elif ep == "/api/ingest-verify-result":
                            payload = ('{"request_id":"r1","ok":true,"generation":' + tok + "}").encode()
                        elif ep == "/odds/v1/boost":
                            payload = (
                                '{"bookmaker":"FakeBook","items":[{"fixture_id":"fx1","ttl_sec":' + tok + "}]}"
                            ).encode()
                        else:
                            payload = (
                                '{"bookmaker":"FakeBook","fixture_id":"fx1","max_confirmed_age_sec":' + tok + "}"
                            ).encode()
                        tok_hdr = (
                            {wire.TOKEN_HEADER: odds_tok}
                            if ep.startswith("/odds/")
                            else {"X-Ingest-Token": ingest_tok}
                        )
                        case_desc = f"nan_inf_json tok={tok} ep={ep}"
                        code, resp = _raw_http_request(
                            port, "POST", ep, {**tok_hdr, "Content-Length": str(len(payload))}, payload
                        )
                        assert code in (200, 400, 404, 409), f"unexpected {code} for {case_desc}"
                        json.loads(resp.decode("utf-8"), parse_constant=_reject_nan)
                        # After any NaN/Inf ingest/heartbeat, /api/status MUST STILL emit strict valid JSON!
                        sc, sbody = _raw_http_request(port, "GET", "/api/status", {wire.TOKEN_HEADER: odds_tok})
                        assert sc == 200, f"/api/status returned {sc}"
                        json.loads(sbody.decode("utf-8"), parse_constant=_reject_nan)

                    elif kind == 2:
                        # Malformed IPv6 / broken URL request paths on Gateway and wire.serve
                        bad_path = rng.choice((
                            b"GET http://[::1/api/status HTTP/1.1",
                            b"GET //[bad/odds/v1/sources HTTP/1.1",
                            b"POST http://[::1/api/ingest HTTP/1.1",
                            b"GET http://[::1/healthz HTTP/1.1",
                        ))
                        target_port = port if rng.randrange(2) == 0 else wire_port
                        case_desc = f"bad_url_path port={target_port} line={bad_path!r}"
                        code, resp = _raw_http_request(
                            target_port,
                            "GET",
                            "/",
                            {wire.TOKEN_HEADER: odds_tok, "X-Ingest-Token": ingest_tok, "Content-Length": "0"},
                            raw_request_line=bad_path,
                        )
                        assert code in (400, 403, 404), f"expected 400/403/404 for {case_desc}, got {code}"
                        json.loads(resp.decode("utf-8"), parse_constant=_reject_nan)

                    elif kind == 3:
                        # Malformed gzip: truncated, corrupt bytes, trailing junk, bomb over MAX_JSON (capped)
                        sub = rng.randrange(4)
                        if sub == 0:
                            good = gzip.compress(b'{"items":[]}')
                            raw = good[: max(2, len(good) // 2)]
                        elif sub == 1:
                            raw = b"\x1f\x8b\x08\x00" + bytes(rng.randrange(256) for _ in range(32))
                        elif sub == 2:
                            raw = gzip.compress(b'{"items":[]}') + b"trailing-junk"
                        else:
                            # Small invalid utf-8 inside valid gzip
                            raw = gzip.compress(b'{"items":[{"url":"\xff\xfe\xfd"}]}')
                        case_desc = f"bad_gzip sub={sub}"
                        code, resp = _raw_http_request(
                            port,
                            "POST",
                            "/api/ingest",
                            {"X-Ingest-Token": ingest_tok, "X-Gzip": "1", "Content-Length": str(len(raw))},
                            raw,
                        )
                        assert code in (400, 413), f"expected 400/413 for {case_desc}, got {code}: {resp[:120]!r}"
                        json.loads(resp.decode("utf-8"), parse_constant=_reject_nan)

                    elif kind == 4:
                        # Bad Content-Length (negative, non-numeric, huge > MAX_BODY, > MAX_ITEMS)
                        sub = rng.randrange(4)
                        if sub == 0:
                            hdrs = {"X-Ingest-Token": ingest_tok, "Content-Length": "-5"}
                            body = b""
                            expected = (411,)
                        elif sub == 1:
                            hdrs = {"X-Ingest-Token": ingest_tok, "Content-Length": "not-an-int"}
                            body = b""
                            expected = (411,)
                        elif sub == 2:
                            hdrs = {"X-Ingest-Token": ingest_tok, "Content-Length": str(gw_mod.MAX_BODY + 1)}
                            body = b""
                            expected = (413,)
                        else:
                            body = json.dumps({"items": [{"url": "https://fake.example/x"}] * (gw_mod.MAX_ITEMS + 1)}).encode()
                            hdrs = {"X-Ingest-Token": ingest_tok, "Content-Length": str(len(body))}
                            expected = (413,)
                        case_desc = f"content_length_bounds sub={sub}"
                        code, resp = _raw_http_request(port, "POST", "/api/ingest", hdrs, body)
                        assert code in expected, f"expected {expected} for {case_desc}, got {code}"
                        json.loads(resp.decode("utf-8"), parse_constant=_reject_nan)

                    elif kind == 5:
                        # /api/ingest-nike-generation & /api/ingest-stake-generation adversarial payloads
                        ep = rng.choice(("/api/ingest-nike-generation", "/api/ingest-stake-generation"))
                        sub = rng.randrange(6)
                        if sub == 0:
                            # Trailing newline in UUID claim MUST be rejected!
                            payload_obj: Any = {
                                "previous": 0,
                                "claim": "12345678-1234-1234-1234-1234567890ab\n",
                            }
                            expect = (400,)
                        elif sub == 1:
                            payload_obj = {"previous": True, "claim": "12345678-1234-1234-1234-1234567890ab"}
                            expect = (400,)
                        elif sub == 2:
                            payload_obj = {"previous": -1, "claim": "12345678-1234-1234-1234-1234567890ab"}
                            expect = (400,)
                        elif sub == 3:
                            payload_obj = {"previous": 1.5, "claim": "12345678-1234-1234-1234-1234567890ab"}
                            expect = (400,)
                        elif sub == 4:
                            payload_obj = [1, 2, 3]
                            expect = (400,)
                        else:
                            payload_obj = {
                                "previous": 0,
                                "claim": "revoke:12345678-1234-1234-1234-1234567890ab\n",
                            }
                            expect = (400,)
                        body = json.dumps(payload_obj).encode("utf-8")
                        case_desc = f"claim_gen ep={ep} sub={sub}"
                        code, resp = _raw_http_request(
                            port, "POST", ep, {"X-Ingest-Token": ingest_tok, "Content-Length": str(len(body))}, body
                        )
                        assert code in expect, f"expected {expect} for {case_desc}, got {code}: {resp[:120]!r}"
                        json.loads(resp.decode("utf-8"), parse_constant=_reject_nan)

                    elif kind == 6:
                        # /api/ingest-verify-result adversarial payloads (e.g., ok="false", non-str request_id)
                        sub = rng.randrange(5)
                        if sub == 0:
                            payload_obj = {"request_id": "req_missing", "ok": "false"}
                            expect = (400,)
                        elif sub == 1:
                            payload_obj = {"request_id": None, "ok": True}
                            expect = (400,)
                        elif sub == 2:
                            payload_obj = {"request_id": ["r1"], "ok": True}
                            expect = (400,)
                        elif sub == 3:
                            payload_obj = "not-a-dict"
                            expect = (400,)
                        else:
                            payload_obj = {"request_id": "req_unknown_xyz", "ok": False, "error": "nope"}
                            expect = (404,)
                        body = json.dumps(payload_obj).encode("utf-8")
                        case_desc = f"verify_result sub={sub}"
                        code, resp = _raw_http_request(
                            port,
                            "POST",
                            "/api/ingest-verify-result",
                            {"X-Ingest-Token": ingest_tok, "Content-Length": str(len(body))},
                            body,
                        )
                        assert code in expect, f"expected {expect} for {case_desc}, got {code}: {resp[:120]!r}"
                        json.loads(resp.decode("utf-8"), parse_constant=_reject_nan)

                    elif kind == 7:
                        # Auth enforcement (missing/wrong token MUST always return 403)
                        ep = rng.choice((
                            ("GET", "/api/status"),
                            ("GET", "/api/ingest-wanted"),
                            ("GET", "/api/ingest-verify"),
                            ("GET", "/odds/v1/sources"),
                            ("POST", "/api/ingest"),
                            ("POST", "/odds/v1/boost"),
                            ("POST", "/odds/v1/refresh"),
                        ))
                        case_desc = f"auth_fail method={ep[0]} path={ep[1]}"
                        code, resp = _raw_http_request(
                            port, ep[0], ep[1], {"X-Ingest-Token": "wrong", wire.TOKEN_HEADER: "wrong", "Content-Length": "2"},
                            b"{}" if ep[0] == "POST" else b"",
                        )
                        assert code == 403, f"expected 403 for {case_desc}, got {code}"
                        json.loads(resp.decode("utf-8"), parse_constant=_reject_nan)

                    elif kind == 8:
                        # Random fuzzed ingest JSON items (huge strings, extreme unicode, weird types)
                        items = []
                        for _ in range(rng.randint(1, 5)):
                            s = rng.choice(NASTY_STRINGS)
                            items.append({
                                "url": rng.choice((
                                    "https://fake.example/api/x",
                                    "https://fake.example/__surebet_state",
                                    "https://fake.example/__surebet_traffic",
                                    f"https://fake.example/{urllib.parse.quote(s[:120])}",
                                    s[:200],
                                    123,
                                    None,
                                )),
                                "data": rng.choice((
                                    {"id": s[:64], "price": rng.choice((2.1, -1, 0, "1,95", True, None))},
                                    {"rps": rng.choice((1.0, "bad", None, [1]))},
                                    s[:4096],
                                    None,
                                    [1, 2, 3],
                                )),
                                "captured_at": rng.choice((clock.t, clock.t * 1000, clock.t + 100, -5, 0, "bad", True, None)),
                                "via": rng.choice((None, "chance", "evil", 123, ["x"])),
                                "generation": rng.choice((None, 0, 1, -1, "1", True, 1.5, [])),
                            })
                        body = json.dumps({"items": items}, ensure_ascii=False).encode("utf-8")
                        automat = rng.choice(("prematch", "bot-1", "bad\nname", "x" * 100, "špecial"))
                        case_desc = f"fuzz_ingest_http automat={automat!r}"
                        code, resp = _raw_http_request(
                            port,
                            "POST",
                            "/api/ingest",
                            {
                                "X-Ingest-Token": ingest_tok,
                                "X-Surebet-Automat": automat.replace("\r", "").replace("\n", ""),
                                "Content-Length": str(len(body)),
                            },
                            body,
                        )
                        assert code in (200, 400, 413), f"expected 200/400/413 for {case_desc}, got {code}"
                        json.loads(resp.decode("utf-8"), parse_constant=_reject_nan)

                    elif kind == 9:
                        # Boost & Refresh HTTP fuzzing on both Gateway and wire.serve
                        ep = rng.choice(("/odds/v1/boost", "/odds/v1/refresh"))
                        target_port = port if rng.randrange(2) == 0 else wire_port
                        sub = rng.randrange(5)
                        if ep == "/odds/v1/boost":
                            payloads = [
                                {"bookmaker": "FakeBook", "fixtures": ["fx1", "fx2"]},
                                {"bookmaker": "", "fixtures": ["fx1"]},
                                {"bookmaker": "FakeBook", "fixtures": [123]},
                                {"bookmaker": "FakeBook", "items": [{"fixture_id": "fx1", "ttl_sec": -1}]},
                                {"bookmaker": "FakeBook", "items": [{"fixture_id": "fx1", "market_ids": "not_list"}]},
                            ]
                            body = json.dumps(payloads[sub]).encode("utf-8")
                            expect = (200,) if sub == 0 else (400,)
                        else:
                            payloads = [
                                {"bookmaker": "FakeBook", "fixture_id": "fx1", "deadline_ms": 50},
                                {"bookmaker": "FakeBook", "fixture_id": "fx1", "deadline_ms": True},
                                {"bookmaker": "FakeBook", "fixture_id": "fx1", "max_confirmed_age_sec": -1},
                                {"bookmaker": "FakeBook", "fixture_id": "fx1", "market_ids": "m1"},
                                {"bookmaker": "UnknownBook", "fixture_id": "fx1", "deadline_ms": 200},
                            ]
                            body = json.dumps(payloads[sub]).encode("utf-8")
                            expect = (200,) if sub == 4 else (400,)
                        case_desc = f"boost_refresh ep={ep} port={target_port} sub={sub}"
                        code, resp = _raw_http_request(
                            target_port,
                            "POST",
                            ep,
                            {wire.TOKEN_HEADER: odds_tok, "Content-Length": str(len(body))},
                            body,
                        )
                        assert code in expect, f"expected {expect} for {case_desc}, got {code}: {resp[:120]!r}"
                        json.loads(resp.decode("utf-8"), parse_constant=_reject_nan)

                    elif kind == 10:
                        # /odds/v1/changes query parameter fuzzing
                        after = rng.choice(("", "0", "-1", "abc", "9" * 5000, "NaN", "1.5"))
                        bm = rng.choice(("FakeBook", "Missing", "", "Žšč"))
                        src = rng.choice(("prematch", "live", ""))
                        qs = urllib.parse.urlencode({"bookmaker": bm, "source": src, "epoch": "ep", "after": after})
                        case_desc = f"changes_query after={after[:20]!r} bm={bm!r}"
                        code, resp = _raw_http_request(
                            port, "GET", f"/odds/v1/changes?{qs}", {wire.TOKEN_HEADER: odds_tok}
                        )
                        assert code in (200, 400, 404), f"unexpected {code} for {case_desc}"
                        json.loads(resp.decode("utf-8"), parse_constant=_reject_nan)

                    elif kind == 11:
                        # Malformed raw JSON bytes (truncated, invalid UTF-8, garbage)
                        raw = rng.choice((
                            b"",
                            b"{",
                            b'{"items": [',
                            b"\xff\xfe\x00\x01",
                            b"null",
                            b"12345",
                            b'"just a string"',
                            b'{"items": "not-a-list"}',
                        ))
                        case_desc = f"malformed_raw_json raw={raw[:20]!r}"
                        code, resp = _raw_http_request(
                            port, "POST", "/api/ingest", {"X-Ingest-Token": ingest_tok, "Content-Length": str(len(raw))}, raw
                        )
                        assert code in (200, 400), f"unexpected {code} for {case_desc}"
                        json.loads(resp.decode("utf-8"), parse_constant=_reject_nan)

                    elif kind == 12:
                        # /healthz, /api/ingest-wanted, /api/ingest-verify, /api/status, /odds/v1/sources
                        ep = rng.choice((
                            ("/healthz", {}),
                            ("/api/ingest-wanted", {"X-Ingest-Token": ingest_tok}),
                            ("/api/ingest-verify", {"X-Ingest-Token": ingest_tok}),
                            ("/api/status", {wire.TOKEN_HEADER: odds_tok}),
                            ("/odds/v1/sources", {wire.TOKEN_HEADER: odds_tok}),
                        ))
                        case_desc = f"get_valid ep={ep[0]}"
                        code, resp = _raw_http_request(port, "GET", ep[0], ep[1])
                        assert code == 200, f"expected 200 for {case_desc}, got {code}"
                        json.loads(resp.decode("utf-8"), parse_constant=_reject_nan)

                    else:
                        # Unknown paths return clean 404 JSON
                        method = rng.choice(("GET", "POST"))
                        path = rng.choice(("/api/does-not-exist", "/odds/v1/unknown", "/admin"))
                        case_desc = f"unknown_path {method} {path}"
                        code, resp = _raw_http_request(
                            port,
                            method,
                            path,
                            {"X-Ingest-Token": ingest_tok, wire.TOKEN_HEADER: odds_tok, "Content-Length": "0"},
                        )
                        assert code == 404, f"expected 404 for {case_desc}, got {code}"
                        json.loads(resp.decode("utf-8"), parse_constant=_reject_nan)

                    passed += 1
                except Exception as exc:
                    failures.append({
                        "target": "gateway_http_decode",
                        "seed": seed,
                        "case_id": idx,
                        "detail": case_desc,
                        "error": f"{type(exc).__name__}: {exc}",
                    })
        finally:
            srv.shutdown()
            srv.server_close()
            wire_srv.shutdown()
            wire_srv.server_close()
            locks.release_all()

    return passed, failures


def _reject_nan(val: str) -> Any:
    raise ValueError(f"Invalid JSON constant emitted: {val}")


# ---------------------------------------------------------------------------
# Target 2: Gateway ingest routing, generation fencing, SiteStates, boost, bounds
# ---------------------------------------------------------------------------

def _fuzz_gateway_ingest_and_fencing(rng: random.Random, count: int, seed: int) -> tuple[int, list[dict]]:
    passed = 0
    failures: list[dict] = []
    clock = _Clock(BASE_NOW)

    with tempfile.TemporaryDirectory(prefix="fuzz_gw_fence_") as tmp:
        mods = {
            "fakebook": _fake_cdp_module("fakebook", ("fake.example",), "FakeBook", strict=False),
            "tipsport": _fake_cdp_module("tipsport", ("tipsport.sk",), "TipsportSK", strict=False),
            "stake": _fake_cdp_module("stake", ("stake.com",), "Stake", strict=True),
            "nike": _fake_cdp_module("nike", ("nike.sk",), "NikeSK", strict=True),
        }
        gw = Gateway(["fakebook", "tipsport", "stake", "nike"], tmp, clock=clock, lock_dir="", modules=mods)
        # Initialize generations explicitly via operator enable so CAS can start cleanly
        gw.states.set("stake", ENABLED, None, "operator")
        gw.states.set("nike", ENABLED, None, "operator")

        stake_claim = str(uuid.uuid4())
        nike_claim = str(uuid.uuid4())

        try:
            for idx in range(count):
                case_desc = ""
                try:
                    kind = idx % 10
                    if kind == 0:
                        # Strict site (stake/nike) rapid generation flips + stale/ungranted fencing
                        site = rng.choice(("stake", "nike"))
                        host = "stake.com" if site == "stake" else "nike.sk"
                        gw.states.set(site, ENABLED, None, "operator", allowed_from=None)
                        cur = gw.states.generation(site)
                        new_claim = str(uuid.uuid4())
                        res = gw.claim_stake_generation(cur, new_claim) if site == "stake" else gw.claim_nike_generation(cur, new_claim)
                        if res["ok"]:
                            granted_gen = res["generation"]
                            if site == "stake":
                                stake_claim = new_claim
                            else:
                                nike_claim = new_claim
                        else:
                            granted_gen = gw.states.generation(site)

                        # Stale, negative, future, wrong-type, missing generations MUST be rejected!
                        bad_gens = [
                            None,
                            granted_gen - 1,
                            granted_gen + 1,
                            -1,
                            True,
                            False,
                            "1",
                            str(granted_gen),
                            float("nan"),
                            float("inf"),
                            1.5,
                            [granted_gen],
                        ]
                        bad_gen = rng.choice(bad_gens)
                        before_acc = gw.sites[site].accepted
                        item: dict[str, Any] = {
                            "url": f"https://{host}/api/odds",
                            "data": {"id": f"e-{idx}", "price": 2.2},
                            "captured_at": clock.t,
                        }
                        if bad_gen is not None:
                            item["generation"] = bad_gen
                        case_desc = f"strict_fence site={site} granted={granted_gen} bad_gen={bad_gen!r}"
                        r = gw.ingest([item], "prematch")
                        assert r["accepted"] == 0 and r["rejected"].get("stale_generation") == 1, (case_desc, r)
                        assert gw.sites[site].accepted == before_acc

                        # Stale blocked marker MUST NOT block strict site
                        blk = {
                            "url": f"https://{host}/__surebet_blocked",
                            "data": {"status": 403},
                            "captured_at": clock.t,
                        }
                        if bad_gen is not None:
                            blk["generation"] = bad_gen
                        rb = gw.ingest([blk], "prematch")
                        assert rb["rejected"].get("stale_generation") == 1, (case_desc, rb)
                        assert gw.states.get(site)["state"] == ENABLED

                    elif kind == 1:
                        # Non-strict site malformed generation MUST NOT bypass generation fencing!
                        cur = gw.states.generation("fakebook")
                        bad_gen = rng.choice(("999", True, False, 1.5, float("nan"), float("inf"), [cur], {"g": cur}))
                        item = {
                            "url": "https://fake.example/api/odds",
                            "data": {"id": f"ns-{idx}", "price": 2.1},
                            "captured_at": clock.t,
                            "generation": bad_gen,
                        }
                        case_desc = f"nonstrict_malformed_gen cur={cur} bad_gen={bad_gen!r}"
                        r = gw.ingest([item], "prematch")
                        assert r["accepted"] == 0 and r["rejected"].get("stale_generation") == 1, (case_desc, r)

                    elif kind == 2:
                        # Strict stripped lifecycle marker:
                        # 1) Bogus lifecycle dict from stale episode MUST be rejected as stale_generation
                        # 2) Valid stripped lifecycle from stale episode MUST NOT touch contact_at or collector_state!
                        gw.states.set("stake", ENABLED, None, "operator", allowed_from=None)
                        cur = gw.states.generation("stake")
                        if not gw.states.claimed("stake"):
                            c = str(uuid.uuid4())
                            gw.claim_stake_generation(cur, c)
                            stake_claim = c
                        cur = gw.states.generation("stake")
                        gw.sites["stake"].contact_at = None
                        gw.sites["stake"].collector_state = None
                        gw.sites["stake"].lifecycle = None

                        sub = rng.randrange(2)
                        if sub == 0:
                            # Invalid lifecycle dict with stale generation
                            item = {
                                "url": "https://stake.com/__surebet_state",
                                "data": {"lifecycle": {"bad": "junk"}, "rps": 9.9},
                                "captured_at": clock.t,
                                "generation": max(0, cur - 1),
                            }
                            case_desc = f"stale_bogus_lifecycle gen={cur - 1}"
                            r = gw.ingest([item], "prematch")
                            assert r["rejected"].get("stale_generation") == 1, (case_desc, r)
                            assert gw.sites["stake"].contact_at is None
                            assert gw.sites["stake"].collector_state is None
                        else:
                            # Valid lifecycle stop ACK from stale episode must NOT fake live contact_at
                            item = {
                                "url": "https://stake.com/__surebet_state",
                                "data": {
                                    "lifecycle": {
                                        "site": "stake",
                                        "phase": "stopped",
                                        "generation": max(0, cur - 1),
                                        "at": clock.t,
                                    },
                                    "rps": 9.9,
                                },
                                "captured_at": clock.t,
                                "generation": max(0, cur - 1),
                            }
                            case_desc = f"stale_valid_lifecycle_no_contact gen={cur - 1}"
                            r = gw.ingest([item], "prematch")
                            assert r["accepted"] == 1, (case_desc, r)
                            assert gw.sites["stake"].collector_state is None
                            assert gw.sites["stake"].contact_at is None, (
                                "stale stripped lifecycle marker must not reset contact_at!"
                            )

                    elif kind == 3:
                        # captured_at validation: NaN/Inf/bool/str/negative/zero/future/ms
                        bad_at = rng.choice((
                            float("nan"),
                            float("inf"),
                            float("-inf"),
                            True,
                            False,
                            "1800000000",
                            None,
                            0,
                            -1,
                            -1e12,
                            1e16,
                            clock.t + 60.0,
                            (clock.t + 60.0) * 1000.0,
                        ))
                        item = {
                            "url": "https://fake.example/api/odds",
                            "data": {"id": f"ts-{idx}", "price": 2.3},
                            "captured_at": bad_at,
                        }
                        case_desc = f"bad_captured_at={bad_at!r}"
                        r = gw.ingest([item], "prematch")
                        assert r["accepted"] == 0, f"bad captured_at accepted! {case_desc} -> {r}"

                    elif kind == 4:
                        # Poisoned odds through Gateway -> OddsStore MUST NEVER land in store!
                        bad_price = rng.choice(NASTY_ODDS)
                        gw.states.set("fakebook", ENABLED, None, "operator", allowed_from=None)
                        cur = gw.states.generation("fakebook")
                        item = {
                            "url": "https://fake.example/api/odds",
                            "data": {"id": f"poison-{idx % 7}", "price": bad_price},
                            "captured_at": clock.t,
                            "generation": cur,
                        }
                        case_desc = f"gateway_poison_odds price={bad_price!r}"
                        gw.ingest([item], "prematch")
                        gw.pump()
                        _assert_store_clean(gw.store, clock.t)

                    elif kind == 5:
                        # SiteStates corruption resilience: reload(strict=False) MUST NEVER crash!
                        path = gw.states.path
                        backup = path.read_bytes() if path.exists() else None
                        try:
                            corrupt = rng.choice((
                                b"{corrupt",
                                b"[]",
                                b'{"version": 2, "sites": {}}',
                                b'{"version": 1, "sites": []}',
                                b"\xff\xfe",
                                b'{"version": 1, "sites": {"fakebook": {"state": "alien"}}, "generations": {"fakebook": "bad"}, "claims": {"stake": {"generation": true, "claim": 1}}}',
                            ))
                            case_desc = f"corrupt_sites_json payload={corrupt[:40]!r}"
                            path.write_bytes(corrupt)
                            # Bump mtime_ns to ensure reload attempts parse
                            st = path.stat()
                            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
                            gw.states.reload(strict=False)
                            # status() and plan() must survive corrupted sites.json
                            assert isinstance(gw.status(), dict)
                            assert isinstance(gw.plan(), dict)
                        finally:
                            if backup is not None:
                                path.write_bytes(backup)
                                st = path.stat()
                                os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000))
                            else:
                                path.unlink(missing_ok=True)
                            gw.states.reload(strict=False, force=True)

                    elif kind == 6:
                        # accept_boost + active_boosts with nasty ttl_sec and non-str IDs
                        bad_ttl = rng.choice((float("nan"), float("inf"), float("-inf"), -10.0, 0.0, 30.0))
                        bad_ids: list[Any] = rng.choice((
                            ["fx1", "fx2"],
                            ["fx1", 123, None, ""],
                            [123, "abc"],
                            [],
                        ))
                        case_desc = f"accept_boost ttl={bad_ttl!r} ids={bad_ids!r}"
                        gw.accept_boost("FakeBook", bad_ids, ttl_sec=bad_ttl)
                        active = gw.active_boosts("fakebook", clock.t)
                        assert all(isinstance(x, str) and x for x in active), active
                        # Must never stay alive forever on Inf ttl
                        if not math.isfinite(bad_ttl):
                            future_active = gw.active_boosts("fakebook", clock.t + 10_000.0)
                            assert future_active == [], f"non-finite ttl leaked permanent boost: {future_active}"
                        p = gw.plan()
                        assert isinstance(p, dict)

                    elif kind == 7:
                        # _bounded and _bounded_package with circular refs, NaN, huge lists, unicode
                        sub = rng.randrange(4)
                        if sub == 0:
                            circ: dict[str, Any] = {"a": 1}
                            circ["self"] = circ
                            case_desc = "bounded_circular_ref"
                            out1 = _bounded(circ)
                            out2 = _bounded_package({"market_review": [circ], "rest": circ})
                        elif sub == 1:
                            nan_obj = {"v": float("nan"), "inf": float("inf"), "market_review": [{"k": float("nan")}]}
                            case_desc = "bounded_nan_inf"
                            out1 = _bounded(nan_obj)
                            out2 = _bounded_package(nan_obj)
                        elif sub == 2:
                            huge = {"big": "Ž" * 50_000, "market_review": [{"id": i, "s": "x" * 600} for i in range(40)]}
                            case_desc = "bounded_huge_review"
                            out1 = _bounded(huge)
                            out2 = _bounded_package(huge)
                        else:
                            weird = _rand_nasty(rng)
                            case_desc = f"bounded_weird type={type(weird).__name__}"
                            out1 = _bounded(weird)
                            out2 = _bounded_package(weird)
                        # Both outputs MUST serialize cleanly under strict JSON (allow_nan=False)
                        json.dumps(out1, ensure_ascii=False, allow_nan=False, default=str)
                        json.dumps(out2, ensure_ascii=False, allow_nan=False, default=str)

                    elif kind == 8:
                        # Disable -> ingest rejected -> re-enable bumps generation -> old data dropped
                        gw.states.set("fakebook", DISABLED, "fuzz_disable", "operator", allowed_from=None)
                        cur_disabled = gw.states.generation("fakebook")
                        r_dis = gw.ingest(
                            [{"url": "https://fake.example/api/x", "data": {"id": "dis", "price": 2.1}, "captured_at": clock.t}],
                            "prematch",
                        )
                        case_desc = f"disable_reenable_gen cur={cur_disabled}"
                        assert r_dis["rejected"].get("site_disabled") == 1, r_dis
                        gw.states.set("fakebook", ENABLED, None, "operator", allowed_from=None)
                        new_gen = gw.states.generation("fakebook")
                        assert new_gen > cur_disabled, (cur_disabled, new_gen)
                        # Stale item from pre-disable generation must be rejected
                        r_old = gw.ingest(
                            [
                                {
                                    "url": "https://fake.example/api/x",
                                    "data": {"id": "old", "price": 2.1},
                                    "captured_at": clock.t,
                                    "generation": cur_disabled,
                                }
                            ],
                            "prematch",
                        )
                        assert r_old["rejected"].get("stale_generation") == 1, r_old
                        # Fresh item with new_gen succeeds
                        r_ok = gw.ingest(
                            [
                                {
                                    "url": "https://fake.example/api/x",
                                    "data": {"id": "fresh", "price": 2.4},
                                    "captured_at": clock.t,
                                    "generation": new_gen,
                                }
                            ],
                            "prematch",
                        )
                        assert r_ok["accepted"] == 1, r_ok

                    else:
                        # Aux channel (chance.sk -> tipsport) + unknown_via + native + telemetry + unrouted
                        items = [
                            {"url": "https://www.chance.sk/api/x", "data": {}, "captured_at": clock.t},
                            {"url": "https://www.ifortuna.sk/api/x", "data": {}, "captured_at": clock.t},
                            {"url": "https://www.etipos.sk/api/x", "data": {}, "captured_at": clock.t},
                            {"url": "https://www.bet365.com/api/x", "data": {}, "captured_at": clock.t},
                            {"url": f"https://unknown-{idx % 100}.example/x", "data": {}, "captured_at": clock.t},
                            {"url": "https://tipsport.sk/api/x", "data": {"id": "tp1", "price": 2.1}, "via": "evil", "captured_at": clock.t},
                            {"url": "https://stake.com/api/x", "data": {"id": "st1", "price": 2.1}, "via": "chance", "captured_at": clock.t},
                            _rand_nasty(rng),
                        ]
                        case_desc = f"mixed_routing idx={idx}"
                        r = gw.ingest(items, "prematch")
                        assert r["ok"] is True
                        assert len(gw.unrouted) <= 64

                    passed += 1
                except Exception as exc:
                    failures.append({
                        "target": "gateway_ingest_and_fencing",
                        "seed": seed,
                        "case_id": idx,
                        "detail": case_desc,
                        "error": f"{type(exc).__name__}: {exc}",
                    })
        finally:
            locks.release_all()

    return passed, failures


# ---------------------------------------------------------------------------
# Target 3: Contract, Wire, Vectors, Refresh, Publish, Overlap decoding
# ---------------------------------------------------------------------------

def _mutate_batch_dict(rng: random.Random, base: dict) -> tuple[dict, str]:
    d = copy.deepcopy(base)
    mode = rng.randrange(18)
    val = _rand_nasty(rng)
    if mode == 0:
        d["bookmaker"] = val
        return d, f"bookmaker={val!r}"
    if mode == 1:
        d["source"] = val
        return d, f"source={val!r}"
    if mode == 2:
        d["epoch"] = val
        return d, f"epoch={val!r}"
    if mode == 3:
        d["seq"] = val
        return d, f"seq={val!r}"
    if mode == 4:
        d["at"] = val
        return d, f"at={val!r}"
    if mode == 5:
        d["health"]["reasons"] = val
        return d, f"health.reasons={val!r}"
    if mode == 6:
        d["health"]["ttl"] = val
        return d, f"health.ttl={val!r}"
    if mode == 7:
        d["coverage"][rng.choice(("declared", "pending", "gaps", "complete"))] = val
        return d, f"coverage={val!r}"
    if mode == 8:
        d["kind"] = DELTA
        d["after"] = 0
        d["seq"] = 1
        d["confirmed"] = [[rng.choice(("fx1", None, 123, ["x"])), val]]
        return d, f"confirmed={d['confirmed']!r}"
    if mode == 9:
        d["kind"] = DELTA
        d["after"] = 0
        d["seq"] = 1
        d["market_confirmed"] = [[rng.choice(("fx1", None, ["x"])), rng.choice(("m1", None, ["m"])), val]]
        return d, f"market_confirmed={d['market_confirmed']!r}"
    if mode == 10:
        fx = d["fixtures"][0]
        field_name = rng.choice((
            "id", "name", "sport_raw", "sport", "competition", "home", "away",
            "start", "live", "status", "complete", "declared_markets",
            "confirmed_at", "max_age", "observed_at", "extra", "refs", "squad",
            "participant_ids", "identity_extra_refs", "identity_extra_headers",
        ))
        fx[field_name] = val
        return d, f"fixture.{field_name}={val!r}"
    if mode == 11:
        m = d["fixtures"][0]["markets"][0]
        field_name = rng.choice((
            "id", "name", "type_id", "status", "observed_at", "confirmed_at", "max_age", "extra", "selections",
        ))
        m[field_name] = val
        return d, f"market.{field_name}={val!r}"
    if mode == 12:
        sem = d["fixtures"][0]["markets"][0]["semantics"]
        field_name = rng.choice(("family", "way", "period", "scope", "unit", "line", "side", "parts"))
        sem[field_name] = val
        return d, f"semantics.{field_name}={val!r}"
    if mode == 13:
        s = d["fixtures"][0]["markets"][0]["selections"][0]
        field_name = rng.choice(("id", "name", "price", "status", "role", "extra"))
        s[field_name] = val
        return d, f"selection.{field_name}={val!r}"
    if mode == 14:
        # Duplicate fixture IDs, market IDs, or selection IDs
        sub = rng.randrange(3)
        if sub == 0:
            fx2 = copy.deepcopy(d["fixtures"][0])
            fx2["confirmed_at"] = BASE_NOW - 50.0
            fx2["markets"][0]["selections"][0]["price"] = 9.9
            d["fixtures"].append(fx2)
            return d, "dup_fixture_id"
        if sub == 1:
            m2 = copy.deepcopy(d["fixtures"][0]["markets"][0])
            d["fixtures"][0]["markets"].append(m2)
            return d, "dup_market_id"
        s2 = copy.deepcopy(d["fixtures"][0]["markets"][0]["selections"][0])
        d["fixtures"][0]["markets"][0]["selections"].append(s2)
        return d, "dup_selection_id"
    if mode == 15:
        # NaN / Inf / zero / negative / bool / "1,95" specifically on selection price
        p = rng.choice(NASTY_ODDS)
        d["fixtures"][0]["markets"][0]["selections"][0]["price"] = p
        return d, f"nasty_price={p!r}"
    if mode == 16:
        # Partial overview + bad observed_at (tests market_confirmed_at safety)
        fx = d["fixtures"][0]
        fx["extra"] = {"partial_overview": True}
        fx["markets"][0]["confirmed_at"] = None
        fx["markets"][0]["observed_at"] = val
        return d, f"partial_overview_observed_at={val!r}"
    # mode 17: drop a required key
    drop_key = rng.choice(("schema", "bookmaker", "source", "epoch", "seq", "kind", "at", "health"))
    d.pop(drop_key, None)
    return d, f"missing_{drop_key}"


def _fuzz_contract_and_wire_decode(rng: random.Random, count: int, seed: int) -> tuple[int, list[dict]]:
    passed = 0
    failures: list[dict] = []
    base = _valid_batch_json()

    for idx in range(count):
        case_desc = ""
        try:
            kind = idx % 8
            if kind in (0, 1, 2):
                # Mutate Batch JSON -> from_json -> OddsStore.apply -> verify strict invariants
                mut, desc = _mutate_batch_dict(rng, base)
                case_desc = f"batch_json_mutate {desc}"
                try:
                    batch = from_json(mut)
                except ContractError:
                    passed += 1
                    continue
                # Validation functions MUST NEVER crash on any decoded Batch
                _ = batch_problems(batch)
                for fx in batch.fixtures:
                    _ = fixture_problems(fx)
                    _ = bad_markets(fx)
                    for m in fx.markets:
                        _ = market_problems(m)
                        _ = market_confirmed_at(fx, m, strict=False)
                        _ = market_confirmed_at(fx, m, strict=True)
                st = OddsStore(clock=lambda: BASE_NOW, identity_index=bool(idx & 1))
                # Pre-populate fx1 for DELTA tests so confirmed/market_confirmed paths execute!
                if batch.kind == DELTA:
                    st.apply(from_json(_valid_batch_json(seq=0)))
                    if batch.after == 0 and batch.seq == 1:
                        pass
                res = st.apply(batch)
                assert res.status in (APPLIED, DUPLICATE, GAP, REJECTED)
                _assert_store_clean(st, BASE_NOW)

            elif kind == 3:
                # Direct Python-API malformed Batch/Fixture/Market/Selection into OddsStore.apply
                bad_val = _rand_nasty(rng)
                sub = rng.randrange(9)
                st = OddsStore(clock=lambda: BASE_NOW, identity_index=True)
                st.apply(Batch("BookA", "prematch", "ep", 1, SNAPSHOT, BASE_NOW, Health(True, "ok", (), 60.0),
                               fixtures=(_valid_fixture("fx1", BASE_NOW),)))
                if sub == 0:
                    b = Batch("BookA", "prematch", "ep", 2, DELTA, BASE_NOW, Health(True, "ok", (), 60.0),
                              after=1, confirmed=(("fx1", bad_val),))
                    case_desc = f"direct_confirmed bad_val={bad_val!r}"
                elif sub == 1:
                    b = Batch("BookA", "prematch", "ep", 2, DELTA, BASE_NOW, Health(True, "ok", (), 60.0),
                              after=1, market_confirmed=(("fx1", "m1", bad_val),))
                    case_desc = f"direct_market_confirmed bad_val={bad_val!r}"
                elif sub == 2:
                    sel = Selection(bad_val, "N", 2.1, role=bad_val)
                    m = Market(bad_val, "M", (sel,), semantics=Semantics(bad_val, bad_val))
                    fx = _valid_fixture("fx1", BASE_NOW, markets=(m,))
                    b = Batch("BookA", "prematch", "ep", 2, DELTA, BASE_NOW, Health(True, "ok", (), 60.0),
                              after=1, fixtures=(fx,))
                    case_desc = f"direct_unhashable_market bad_val={bad_val!r}"
                elif sub == 3:
                    fx = replace(_valid_fixture("fx1", BASE_NOW), id=bad_val)
                    b = Batch("BookA", "prematch", "ep", 2, SNAPSHOT, BASE_NOW, Health(True, "ok", (), 60.0),
                              fixtures=(fx,))
                    case_desc = f"direct_bad_fixture_id bad_val={bad_val!r}"
                elif sub == 4:
                    b = Batch(bad_val, bad_val, bad_val, 1, SNAPSHOT, BASE_NOW, Health(True, "ok", (), 60.0))
                    case_desc = f"direct_bad_envelope_ids bad_val={bad_val!r}"
                elif sub == 5:
                    fx = replace(_valid_fixture("fx1", BASE_NOW), extra=bad_val, live=bad_val)
                    b = Batch("BookA", "prematch", "ep", 2, DELTA, BASE_NOW, Health(True, "ok", (), 60.0),
                              after=1, fixtures=(fx,))
                    case_desc = f"direct_bad_extra_live bad_val={bad_val!r}"
                elif sub == 6:
                    # Non-iterable Batch collection fields (fixtures/removed/confirmed/market_confirmed)
                    col_field = rng.choice(("fixtures", "removed", "confirmed", "market_confirmed"))
                    b = replace(Batch("BookA", "prematch", "ep", 2, DELTA, BASE_NOW, Health(True, "ok", (), 60.0), after=1),
                                **{col_field: rng.choice((123, None, True))})
                    case_desc = f"direct_non_iterable_batch field={col_field}"
                elif sub == 7:
                    # Non-Fixture item in Batch.fixtures
                    b = Batch("BookA", "prematch", "ep", 2, SNAPSHOT, BASE_NOW, Health(True, "ok", (), 60.0),
                              fixtures=(rng.choice((123, None, "bad")),))  # type: ignore[arg-type]
                    case_desc = "direct_non_fixture_in_batch"
                else:
                    # Non-Market item in Fixture.markets (also tests Gateway._clean_fixture_for_freshness)
                    fx = replace(_valid_fixture("fx1", BASE_NOW), markets=(_valid_market("m1", confirmed_at=BASE_NOW), 123))  # type: ignore[arg-type]
                    Gateway._clean_fixture_for_freshness(fx)
                    b = Batch("BookA", "prematch", "ep", 2, SNAPSHOT, BASE_NOW, Health(True, "ok", (), 60.0),
                              fixtures=(fx,))
                    case_desc = "direct_non_market_in_fixture"
                res = st.apply(b)
                assert res.status in (APPLIED, DUPLICATE, GAP, REJECTED)
                _assert_store_clean(st, BASE_NOW)

            elif kind == 4:
                # vectors.encode / vectors.decode adversarial inputs
                sub = rng.randrange(4)
                header = copy.deepcopy(base)
                header.pop("fixtures", None)
                if sub == 0:
                    # Valid round-trip via vectors.encode -> vectors.decode
                    b_in = from_json(base)
                    enc_basis: dict = {}
                    raw_lines = b"".join(vectors.encode(b_in, enc_basis)).splitlines()
                    hdr = json.loads(raw_lines[0])
                    rows = [json.loads(line) for line in raw_lines[1:]]
                    dec_basis: dict = {}
                    b_out = vectors.decode(hdr, rows, dec_basis)
                    assert len(b_out.fixtures) == 1
                    case_desc = "vectors_roundtrip"
                elif sub == 1:
                    # Malformed compact reference row with NaN/Inf/out-of-bounds index/bool
                    bad_row = {
                        **copy.deepcopy(base["fixtures"][0]),
                        "markets": [[rng.choice((-1, 0, 99, True, "0")), rng.choice(NASTY_TIMESTAMPS), rng.choice(NASTY_TIMESTAMPS), rng.choice(("ws", 123, None))]],
                    }
                    case_desc = f"vectors_bad_ref row={bad_row['markets']!r}"
                    try:
                        b_out = vectors.decode(header, [bad_row], {"fx1": (_valid_market(),)})
                        st = OddsStore(clock=lambda: BASE_NOW)
                        st.apply(b_out)
                        _assert_store_clean(st, BASE_NOW)
                    except ContractError:
                        pass
                elif sub == 2:
                    # Non-dict row / missing markets list
                    bad_row = rng.choice((None, 123, [], {"id": "fx1", "markets": "bad"}))
                    case_desc = f"vectors_bad_row={bad_row!r}"
                    try:
                        vectors.decode(header, [bad_row], {})
                        raise AssertionError(f"Expected ContractError for {case_desc}")
                    except ContractError:
                        pass
                else:
                    # clock_skew with NaN / Inf / backward clock
                    t_at = rng.choice((float("nan"), float("inf"), float("-inf"), BASE_NOW - 20.0, BASE_NOW + 20.0, BASE_NOW))
                    skew = wire.clock_skew(t_at, BASE_NOW, BASE_NOW + 0.5)
                    case_desc = f"clock_skew at={t_at!r} skew={skew!r}"
                    if not math.isfinite(t_at):
                        assert not math.isfinite(skew) or abs(skew) > wire.MAX_CLOCK_SKEW_SEC, (
                            f"clock_skew hid non-finite timestamp {t_at!r} as {skew!r}!"
                        )

            elif kind == 5:
                # RemoteAdapter._names and _accept with adversarial HTTP responses
                info = BookmakerInfo("fake", "FakeBook", "fake", "https://fake.example", True, False)
                sub = rng.randrange(4)
                if sub == 0:
                    payload = rng.choice((None, 123, "bad", {"a": 1}, [None], [123], [{"bookmaker": "FakeBook", "source": ["bad"]}]))
                    class _FakeHTTP:
                        def get(self, *a, **kw):
                            class _R:
                                def raise_for_status(self): pass
                                def json(self): return payload
                            return _R()
                    ra = wire.RemoteAdapter(info, "http://fake-local:1", http=_FakeHTTP(), clock=lambda: BASE_NOW)
                    case_desc = f"remote_names payload={payload!r}"
                    _base, names, err = ra._names("http://fake-local:1")
                    assert names is None or all(isinstance(n, str) and n for n in names), (names, err)
                elif sub == 1:
                    # RemoteAdapter._accept catching RecursionError cleanly
                    ra = wire.RemoteAdapter(info, "http://fake-local:1", clock=lambda: BASE_NOW)
                    from concurrent.futures import Future
                    fut: Future = Future()
                    fut.set_exception(RecursionError("deep json"))
                    errs: list[str] = []
                    case_desc = "remote_accept_recursion_error"
                    out = ra._accept(fut, "http://fake-local:1", "prematch", (), BASE_NOW, errs)
                    assert out is None and errs
                elif sub == 2:
                    # RefreshRequest.from_json / RefreshResult.from_json / parse_boost_payload
                    bad = _rand_nasty(rng)
                    case_desc = f"refresh_json bad={bad!r}"
                    try:
                        RefreshRequest.from_json(bad)
                    except ValueError:
                        pass
                    try:
                        parse_boost_payload(bad)
                    except ValueError:
                        pass
                    # RefreshResult.from_json must handle non-Mapping and bad elapsed_ms/fixture_confirmed_at cleanly
                    res_input = rng.choice((
                        bad,
                        {"status": "refreshed", "elapsed_ms": bad, "fixture_confirmed_at": bad, "markets": bad},
                    ))
                    rr = RefreshResult.from_json(res_input)
                    assert isinstance(rr, RefreshResult)
                    assert isinstance(rr.elapsed_ms, int)
                    if rr.fixture_confirmed_at is not None:
                        assert (
                            isinstance(rr.fixture_confirmed_at, (int, float))
                            and not isinstance(rr.fixture_confirmed_at, bool)
                            and math.isfinite(rr.fixture_confirmed_at)
                        ), f"bad fixture_confirmed_at in RefreshResult: {rr.fixture_confirmed_at!r}"
                else:
                    # Publisher._adopt + HttpSink.send with malformed server JSON / Retry-After
                    class _FakeSinkHTTP:
                        def post(self, *a, **kw):
                            class _R:
                                status_code = rng.choice((200, 429, 500))
                                headers = {"Retry-After": rng.choice(("5", "9" * 400, "²", "٣", "①", "bad", ""))}
                                def json(self):
                                    return rng.choice((None, [], 123, {"results": [None, {"bookmaker": "B", "source": "s"}], "cursors": [None, {"bookmaker": "B", "source": "s", "epoch": "e", "seq": True}]}))
                            return _R()
                    sink = HttpSink("http://127.0.0.1:9999", "tok", http=_FakeSinkHTTP())
                    case_desc = "publish_sink_and_adopt"
                    try:
                        resp = sink.send({"protocol": publish.PROTOCOL, "batches": []})
                        pub = Publisher(ExportFeed("http://127.0.0.1:9998"), sink, clock=lambda: BASE_NOW)
                        pub._adopt(resp)
                        for _k, st_obj in pub.streams.items():
                            if st_obj.cursor is not None:
                                assert type(st_obj.cursor[1]) is int, f"bool seq in publisher cursor: {st_obj.cursor!r}"
                    except SinkError as se:
                        if se.retry_after is not None:
                            assert math.isfinite(se.retry_after), f"non-finite retry_after: {se.retry_after!r}"

            elif kind == 6:
                # Overlap snapshot parsing + OverlapConsumer reload on bad/nested JSON
                sub = rng.randrange(3)
                if sub == 0:
                    bad = _rand_nasty(rng)
                    case_desc = f"overlap_parse bad={bad!r}"
                    try:
                        parse_overlap_snapshot(bad)
                    except (ValueError, TypeError):
                        pass
                elif sub == 1:
                    raw = overlap.sample_overlap_snapshot(BASE_NOW)
                    bk = raw["books"]["FortunaSK"]["ufo:mtch:arb1"]
                    k = rng.choice(list(bk.keys()))
                    bk[k] = _rand_nasty(rng)
                    case_desc = f"overlap_entry_mutate key={k}"
                    snap = parse_overlap_snapshot(raw)
                    assert isinstance(snap.books, dict)
                else:
                    with tempfile.TemporaryDirectory(prefix="fuzz_ov_") as td:
                        p = Path(td) / "overlap.json"
                        p.write_text("[" * 1200 + "]" * 1200, encoding="utf-8")
                        cons = OverlapConsumer(p, clock=lambda: BASE_NOW)
                        case_desc = "overlap_reload_deep_json"
                        assert cons.reload() is False

            else:
                # Semantics.problems + engine_market with fuzzed Semantics fields
                sem = Semantics(
                    family=rng.choice((WINNER, TOTALS, HANDICAP, BTTS, RANGE, MARGIN, COMBO, _rand_nasty(rng))),
                    way=rng.choice((1, 2, 3, True, False, 0, -1, ["2"])),
                    period=rng.choice((MATCH, "half1", "set1", "bad\n", _rand_nasty(rng))),
                    scope=rng.choice((REGULATION, OVERTIME, NOT_APPLICABLE, _rand_nasty(rng))),
                    unit=rng.choice((None, "goals", "points", "sets", "games", _rand_nasty(rng))),
                    line=rng.choice((None, 2.5, -0.5, 0.0, float("nan"), float("inf"), True, "2,5")),
                    side=rng.choice((None, "home", "away", _rand_nasty(rng))),
                )
                case_desc = f"semantics_fuzz {sem!r}"
                probs = sem.problems()
                if not probs:
                    sp = rng.choice(VALID_SPORTS + (None, "unknown"))
                    key, why = semantics.engine_market(sp, sem)
                    assert (key is None) != (why is None)

            passed += 1
        except Exception as exc:
            failures.append({
                "target": "contract_and_wire_decode",
                "seed": seed,
                "case_id": idx,
                "detail": case_desc,
                "error": f"{type(exc).__name__}: {exc}",
            })

    return passed, failures


# ---------------------------------------------------------------------------
# Target 4: OddsStore, Out-of-Order, Partial/Degraded Sweep Protection, Freshness
# ---------------------------------------------------------------------------

def _fuzz_odds_store_invariants(rng: random.Random, count: int, seed: int) -> tuple[int, list[dict]]:
    passed = 0
    failures: list[dict] = []

    # Load real Nike fixtures once for partial-vs-full sweep protection checks through Gateway
    from surebet.bookmakers.nike import tests as nike_tests
    nike_rec = nike_tests.load()
    nike_details = nike_rec["details"][:2]

    for idx in range(count):
        case_desc = ""
        try:
            kind = idx % 8

            if kind == 0:
                # Price poisoning: NaN/Inf/-Inf/0/neg/1.0/bool/"1,95" MUST NEVER enter OddsStore!
                clock = _Clock(BASE_NOW)
                st = OddsStore(clock, identity_index=True)
                bad_p = rng.choice(NASTY_ODDS)
                good_m = _valid_market("m_good", 2.1, 3.4, 3.6, confirmed_at=clock.t)
                bad_m = Market(
                    "m_bad",
                    "Poisoned",
                    (Selection("s1", "1", bad_p, role="home"), Selection("s2", "2", 2.0, role="away")),
                    semantics=Semantics(WINNER, 2, MATCH, NOT_APPLICABLE),
                    confirmed_at=clock.t,
                    max_age=300.0,
                )
                fx = _valid_fixture("fx_poison", clock.t, markets=(good_m, bad_m))
                case_desc = f"store_price_poison bad_p={bad_p!r}"
                res = st.apply(Batch("BookA", "prematch", "e1", 1, SNAPSHOT, clock.t, Health(True, "ok", (), 60.0), fixtures=(fx,)))
                assert res.status == APPLIED
                (v,) = st.sources("BookA", clock.t)
                assert [m.id for m in v.fixtures[0].markets] == ["m_good"], f"poisoned market survived: {bad_p!r}"
                _assert_store_clean(st, clock.t)

            elif kind == 1:
                # Stale snapshot protection after gap:
                # 1) Same-epoch stale snapshot (seq < ahead_seq) MUST be GAP
                # 2) Old-epoch snapshot after new-epoch delta MUST be GAP
                clock = _Clock(BASE_NOW)
                st = OddsStore(clock)
                f1 = _valid_fixture("f1", clock.t)
                f2 = _valid_fixture("f2", clock.t)
                assert st.apply(Batch("BookA", "prematch", "e1", 1, SNAPSHOT, clock.t, Health(True, "ok", (), 60.0), fixtures=(f1,))).status == APPLIED
                ahead_seq = rng.randint(3, 20)
                stale_seq = rng.randint(1, ahead_seq - 1)
                if rng.randrange(2) == 0:
                    # Same-epoch gap -> stale snapshot in e1
                    case_desc = f"same_epoch_stale_snap ahead=e1/{ahead_seq} stale=e1/{stale_seq}"
                    g = st.apply(Batch("BookA", "prematch", "e1", ahead_seq, DELTA, clock.t + 1, Health(True, "ok", (), 60.0), after=ahead_seq - 1, fixtures=(f2,)))
                    assert g.status == GAP
                    s_stale = st.apply(Batch("BookA", "prematch", "e1", stale_seq, SNAPSHOT, clock.t + 2, Health(True, "ok", (), 60.0), fixtures=()))
                    assert s_stale.status == GAP, f"Stale same-epoch snapshot e1/{stale_seq} wiped store despite ahead e1/{ahead_seq}!"
                    assert {f.id for f in st.sources("BookA", clock.t + 2)[0].fixtures} == {"f1"}
                    s_ok = st.apply(Batch("BookA", "prematch", "e1", ahead_seq, SNAPSHOT, clock.t + 3, Health(True, "ok", (), 60.0), fixtures=(f2,)))
                    assert s_ok.status == APPLIED
                else:
                    # Cross-epoch gap -> old-epoch snapshot e1 MUST be rejected even with high seq
                    case_desc = f"old_epoch_stale_snap ahead=e2/{ahead_seq} old=e1/{ahead_seq + 5}"
                    g = st.apply(Batch("BookA", "prematch", "e2", ahead_seq, DELTA, clock.t + 1, Health(True, "ok", (), 60.0), after=ahead_seq - 1, fixtures=(f2,)))
                    assert g.status == GAP
                    s_stale = st.apply(Batch("BookA", "prematch", "e1", ahead_seq + 5, SNAPSHOT, clock.t + 2, Health(True, "ok", (), 60.0), fixtures=()))
                    assert s_stale.status == GAP, "Old-epoch snapshot wiped store after newer epoch seen!"
                    assert {f.id for f in st.sources("BookA", clock.t + 2)[0].fixtures} == {"f1"}
                    s_ok = st.apply(Batch("BookA", "prematch", "e2", 1, SNAPSHOT, clock.t + 3, Health(True, "ok", (), 60.0), fixtures=(f2,)))
                    assert s_ok.status == APPLIED
                assert {f.id for f in st.sources("BookA", clock.t + 3)[0].fixtures} == {"f2"}

            elif kind == 2:
                # Out-of-order confirmed / market_confirmed + BatchBuilder out-of-order market_times!
                clock = _Clock(BASE_NOW)
                bb = BatchBuilder("BookA", "prematch", clock)
                st = OddsStore(clock)
                t0 = clock.t
                m1 = _valid_market("m1", 2.1, 3.4, 3.6, confirmed_at=t0)
                fx0 = _valid_fixture("f1", t0, markets=(m1,))
                tok = Same((fx0.id,))
                b1 = bb.build([Item("f1", tok, t0, lambda: fx0, markets=(("m1", t0),))], Health(True, "ok", (), 60.0))
                assert st.apply(b1).status == APPLIED

                # Advance market to t0 + 20
                t_hi = t0 + rng.uniform(10.0, 50.0)
                t_older = t0 + rng.uniform(1.0, 5.0)
                t_mid = t_older + rng.uniform(0.5, 2.0)
                case_desc = f"batch_builder_ooo t0={t0} hi={t_hi} older={t_older} mid={t_mid}"
                b2 = bb.build([Item("f1", tok, t_hi, lambda: fx0, markets=(("m1", t_hi),))], Health(True, "ok", (), 60.0))
                assert st.apply(b2).status == APPLIED
                # Now older observation arrives at BatchBuilder (t_older < t_hi)
                b3 = bb.build([Item("f1", tok, t_older, lambda: fx0, markets=(("m1", t_older),))], Health(True, "ok", (), 60.0))
                assert b3.market_confirmed == () and b3.confirmed == ()
                assert st.apply(b3).status == APPLIED
                # Next, another STILL-STALE observation arrives (t_older < t_mid < t_hi):
                # BatchBuilder MUST NOT have regressed its tracked timestamp to t_older!
                b4 = bb.build([Item("f1", tok, t_mid, lambda: fx0, markets=(("m1", t_mid),))], Health(True, "ok", (), 60.0))
                assert b4.market_confirmed == (), f"BatchBuilder regressed market timestamp and re-emitted stale {t_mid} < {t_hi}: {b4.market_confirmed}"
                # Store must still have t_hi
                fx_stored = st.sources("BookA", clock.t)[0].fixtures[0]
                assert fx_stored.confirmed_at == t_hi and fx_stored.markets[0].confirmed_at == t_hi

            elif kind == 3:
                # merge_partial_and_authoritative out-of-order + NaN/Inf protection
                m1_t100 = _valid_market("m1", 2.0, 3.5, 3.8, confirmed_at=100.0)
                m2_t100 = _valid_market("m2", 1.9, 3.6, 4.0, confirmed_at=100.0)
                m2_t120 = _valid_market("m2", 1.85, 3.6, 4.2, confirmed_at=120.0)
                m1_t110 = _valid_market("m1", 2.05, 3.5, 3.7, confirmed_at=110.0)
                state, auth_at = merge_partial_and_authoritative(
                    {}, {"m1": m1_t100, "m2": m2_t100}, request_started_at=100.0, authoritative=True
                )
                state, auth_at = merge_partial_and_authoritative(
                    state, {"m2": m2_t120}, request_started_at=120.0, authoritative=False, last_authoritative_started_at=auth_at
                )
                # Poison attempt with NaN / Inf / -Inf must NOT wipe markets or corrupt auth_at!
                bad_t = rng.choice((float("nan"), float("inf"), float("-inf")))
                is_auth = bool(rng.randrange(2))
                case_desc = f"merge_partial_nan_inf bad_t={bad_t!r} auth={is_auth}"
                state_after, auth_after = merge_partial_and_authoritative(
                    state, {"m3": m1_t110}, request_started_at=bad_t, authoritative=is_auth, last_authoritative_started_at=auth_at
                )
                assert "m1" in state_after and "m2" in state_after, f"non-finite timestamp wiped markets: {state_after.keys()}"
                assert math.isfinite(auth_after) and auth_after == 100.0, f"auth_at corrupted: {auth_after!r}"
                # Subsequent legitimate authoritative at t=110 must still keep partial m2 from t=120
                state_final, auth_final = merge_partial_and_authoritative(
                    state_after, {"m1": m1_t110}, request_started_at=110.0, authoritative=True, last_authoritative_started_at=auth_after
                )
                assert state_final["m1"].market.confirmed_at == 110.0
                assert state_final["m2"].market.confirmed_at == 120.0
                assert auth_final == 110.0

            elif kind == 4:
                # Partial/degraded sweep protection (event_removed protection):
                # 1) Degraded DELTA (Health(False) / Coverage(complete=False)) followed by recovery MUST NOT wipe live prematch events
                clock = _Clock(BASE_NOW)
                st = OddsStore(clock, identity_index=True)
                live_fxs = tuple(_valid_fixture(f"ev-{i}", clock.t) for i in range(rng.randint(2, 6)))
                assert st.apply(Batch("BookA", "prematch", "e1", 1, SNAPSHOT, clock.t, Health(True, "ok", (), 60.0),
                                      fixtures=live_fxs, coverage=Coverage({"fixtures": len(live_fxs)}, {}, True))).status == APPLIED
                # Degraded/partial heartbeat/delta
                clock.t += 5.0
                assert st.apply(Batch("BookA", "prematch", "e1", 1, DELTA, clock.t,
                                      Health(False, "degraded", ("partial_sweep",), 60.0), after=1,
                                      coverage=Coverage({"fixtures": len(live_fxs)}, {"fixtures": 2}, False))).status == APPLIED
                # Recovery delta with one refreshed fixture
                clock.t += 5.0
                refreshed = _valid_fixture("ev-0", clock.t)
                assert st.apply(Batch("BookA", "prematch", "e1", 2, DELTA, clock.t,
                                      Health(True, "ok", (), 60.0), after=1, fixtures=(refreshed,),
                                      coverage=Coverage({"fixtures": len(live_fxs)}, {}, True))).status == APPLIED
                case_desc = f"degraded_delta_no_wipe count={len(live_fxs)}"
                got_ids = {f.id for f in st.sources("BookA", clock.t)[0].fixtures}
                assert got_ids == {f.id for f in live_fxs}, f"degraded sweep wiped events: {got_ids}"
                _assert_store_clean(st, clock.t)

            elif kind == 5:
                # Real Nike CaptureSource via Gateway: partial/broken sweep followed by full sweep
                # MUST NEVER wipe live prematch events!
                if idx < 160 or rng.randrange(4) == 0:
                    at = nike_tests.AT
                    clk = _Clock(at)
                    with tempfile.TemporaryDirectory(prefix="fuzz_nike_sweep_") as td:
                        gw = Gateway(["nike"], td, clock=clk, lock_dir="")
                        gw.states.set("nike", ENABLED, None, "operator")
                        assert gw.claim_nike_generation(0, str(uuid.uuid4()))["ok"]
                        a_raw, b_raw = nike_details[0], nike_details[1]
                        aid = str(a_raw["sportEvents"][0]["sportEventId"])
                        bid = str(b_raw["sportEvents"][0]["sportEventId"])
                        # Full listing + details for both events
                        items = [
                            dict(nike_tests.page(a_raw, at=clk.t, pid="100", end="done"), generation=1),
                            dict(nike_tests._detail(a_raw, clk.t), generation=1),
                            dict(nike_tests._detail(b_raw, clk.t), generation=1),
                        ]
                        assert gw.ingest(items, "prematch")["accepted"] == 3
                        gw.pump()
                        ids_before = {f.id for f in gw.store.sources("NikeSK", clk.t)[0].fixtures}
                        assert {aid, bid} <= ids_before
                        # Partial/broken sweep (end="error" / missing pages, empty sportEvents)
                        clk.t += 10.0
                        empty = {"sportEvents": [], "bets": [], "hasMoreBets": False}
                        bad_end = rng.choice(("error", "aborted", "timeout"))
                        broken_page = dict(nike_tests.page(empty, at=clk.t, pid="200", started=clk.t - 1, end=bad_end), generation=1)
                        gw.ingest([broken_page], "prematch")
                        gw.pump()
                        ids_after_broken = {f.id for f in gw.store.sources("NikeSK", clk.t)[0].fixtures}
                        case_desc = f"nike_broken_sweep end={bad_end}"
                        assert ids_before <= ids_after_broken, f"Broken sweep wiped live Nike events! {ids_before} -> {ids_after_broken}"
                        # Subsequent full sweep containing event A (without B yet) still keeps A open and NEVER immediately wipes B
                        clk.t += 10.0
                        full_a = dict(nike_tests.page(a_raw, at=clk.t, pid="300", started=clk.t - 1, end="done"), generation=1)
                        gw.ingest([full_a], "prematch")
                        gw.pump()
                        ids_after_full = {f.id for f in gw.store.sources("NikeSK", clk.t)[0].fixtures}
                        assert aid in ids_after_full and bid in ids_after_full, (
                            f"First full sweep prematurely wiped event B before TTL! {ids_after_full}"
                        )
                        _assert_store_clean(gw.store, clk.t)

            elif kind == 6:
                # Duplicate fixture IDs within a single Batch + clock skew / DST / epoch bounds
                clock = _Clock(BASE_NOW)
                st = OddsStore(clock, identity_index=True)
                t_new = BASE_NOW
                t_old = BASE_NOW - 100.0
                fx_new = _valid_fixture("dup1", t_new, markets=(_valid_market("m1", 2.5, 3.2, 3.1, confirmed_at=t_new),))
                fx_old = _valid_fixture("dup1", t_old, markets=(_valid_market("m1", 1.8, 3.5, 4.5, confirmed_at=t_old),))
                case_desc = "dup_fixture_id_in_batch_preserves_newer_or_rejects"
                res = st.apply(Batch("BookA", "prematch", "e1", 1, SNAPSHOT, t_new, Health(True, "ok", (), 60.0),
                                     fixtures=(fx_new, fx_old)))
                if res.status == APPLIED:
                    fxs = [f for f in st.sources("BookA", t_new)[0].fixtures if f.id == "dup1"]
                    assert len(fxs) == 1
                    assert fxs[0].confirmed_at >= t_new, (
                        f"Older duplicate fixture in same batch overwrote newer one: {fxs[0].confirmed_at} < {t_new}"
                    )
                # DST & extreme valid/invalid start timestamps in OddsStore + bridge.export
                ts = rng.choice(NASTY_TIMESTAMPS)
                fx_ts = _valid_fixture("ts1", clock.t, start=ts)
                st2 = OddsStore(clock, identity_index=True)
                st2.apply(Batch("BookA", "prematch", "e1", 1, SNAPSHOT, clock.t, Health(True, "ok", (), 60.0), fixtures=(fx_ts,)))
                _assert_store_clean(st2, clock.t)

            else:
                # PrematchFreshnessPolicy (300/30/15s) + RefreshCoordinator backward clock skew!
                pol = PrematchFreshnessPolicy(mode=UNIFIED_300S_MODE)
                assert pol.candidate_ttl_sec == 300.0
                assert pol.publish_max_age_sec == 30.0
                assert pol.publish_fresh_without_reval_sec == 15.0
                assert pol.high_profit_publish_max_age_sec == 15.0
                assert pol.high_profit_threshold_pct == 10.0
                assert pol.high_roi_review_threshold_pct == 20.0
                # Bad/bool/non-numeric age_sec or profit_pct must NEVER pass as fresh or crash
                bad_age = rng.choice((None, float("nan"), float("inf"), float("-inf"), True, False, "5.0", -10.0, 31.0))
                case_desc = f"freshness_policy bad_age={bad_age!r}"
                ok_pub, why_pub = pol.check_publish_freshness(bad_age, trusted_confirmation=True)
                assert ok_pub is False and why_pub is not None, f"bad age {bad_age!r} passed freshness check!"
                assert pol.requires_fresh_confirmation(bad_age) is True
                # Backward clock skew on RefreshCoordinator MUST NOT lock cooldown!
                clk = _Clock(2000.0)
                coord = RefreshCoordinator(clock=clk, cooldown_sec=15.0)
                fx = _valid_fixture("f1", 1900.0)
                req1 = RefreshRequest("BookA", "f1", market_ids=("m1",), force_fresh=False)
                r1 = coord.execute(
                    req1,
                    get_current=lambda: fx,
                    get_source_state=lambda: ("HEALTHY", True),
                    perform_refresh=lambda r: (STATUS_REFRESHED, _valid_fixture("f1", clk.t), None),
                )
                assert r1.status == STATUS_REFRESHED
                # Step clock backwards by 100s (NTP step)
                clk.t = 1900.0
                req2 = RefreshRequest("BookA", "f1", market_ids=("m1",), force_fresh=False)
                r2 = coord.execute(
                    req2,
                    get_current=lambda: _valid_fixture("f1", 1800.0),
                    get_source_state=lambda: ("HEALTHY", True),
                    perform_refresh=lambda r: (STATUS_REFRESHED, _valid_fixture("f1", clk.t), None),
                )
                assert r2.status != STATUS_COOLDOWN, "Backward clock jump locked RefreshCoordinator in cooldown!"

            passed += 1
        except Exception as exc:
            failures.append({
                "target": "odds_store_invariants",
                "seed": seed,
                "case_id": idx,
                "detail": case_desc,
                "error": f"{type(exc).__name__}: {exc}",
            })

    return passed, failures


# ---------------------------------------------------------------------------
# Target 5: Multi-threaded concurrency stress (OddsStore, Gateway, Runner)
# ---------------------------------------------------------------------------

def _fuzz_gateway_store_concurrency(rng: random.Random, count: int, seed: int) -> tuple[int, list[dict]]:
    passed = 0
    failures: list[dict] = []

    # Split `count` across 3 multi-threaded stress harnesses so every operation counts deterministically
    n_store = max(20, count // 3)
    n_gw = max(20, count // 3)
    n_runner = max(20, count - n_store - n_gw)

    # 5A: OddsStore concurrent apply + export + changes + fixture + authoritative + drop_source
    store_errors: list[str] = []
    store_ops = [0]
    store_lock = threading.Lock()
    clock_t = [BASE_NOW]
    st = OddsStore(clock=lambda: clock_t[0], identity_index=True)
    # Seed initial snapshot
    st.apply(Batch("BookA", "prematch", "e0", 1, SNAPSHOT, BASE_NOW, Health(True, "ok", (), 120.0),
                   fixtures=(_valid_fixture("f0", BASE_NOW), _valid_fixture("f1", BASE_NOW))))

    per_worker = max(5, n_store // 4)
    stop_ev = threading.Event()

    def _writer(tid: int) -> None:
        lrng = random.Random(seed ^ (tid * 1009 + 17))
        seq = 2
        epoch = f"ep-{tid}"
        for i in range(per_worker):
            if stop_ev.is_set():
                return
            try:
                now = BASE_NOW + i * 0.05
                clock_t[0] = max(clock_t[0], now)
                op = lrng.randrange(6)
                if op == 0:
                    fxs = tuple(_valid_fixture(f"f{k}", now, markets=(_valid_market("m1", 1.5 + k * 0.2, 3.2, 4.0, confirmed_at=now),))
                                for k in range(lrng.randint(1, 5)))
                    st.apply(Batch("BookA", "prematch", epoch, seq, SNAPSHOT, now, Health(True, "ok", (), 120.0), fixtures=fxs))
                    seq += 1
                elif op == 1:
                    cur = st.cursor("BookA", "prematch")
                    if cur:
                        ep, s = cur
                        st.apply(Batch("BookA", "prematch", ep, s + 1, DELTA, now, Health(True, "ok", (), 120.0),
                                       after=s, fixtures=(_valid_fixture("f0", now),)))
                elif op == 2:
                    cur = st.cursor("BookA", "prematch")
                    if cur:
                        ep, s = cur
                        st.apply(Batch("BookA", "prematch", ep, s + 1, DELTA, now, Health(True, "ok", (), 120.0),
                                       after=s, market_confirmed=(("f0", "m1", now + 0.1),)))
                elif op == 3:
                    # Poisoned batch attempt concurrently with readers
                    bad_m = Market("mbad", "Bad", (Selection("s1", "1", float("nan")),), confirmed_at=now)
                    st.apply(Batch("BookA", "prematch", epoch, seq, SNAPSHOT, now, Health(True, "ok", (), 120.0),
                                   fixtures=(_valid_fixture("f0", now, markets=(_valid_market("m1", confirmed_at=now), bad_m)),)))
                    seq += 1
                elif op == 4:
                    st.apply(Batch("BookA", "live", epoch, seq, SNAPSHOT, now, Health(True, "ok", (), 120.0),
                                   fixtures=(_valid_fixture("f1", now, live=True),)))
                    seq += 1
                else:
                    if lrng.randrange(5) == 0:
                        st.drop_source("BookA", "live")
                with store_lock:
                    store_ops[0] += 1
            except Exception as exc:
                store_errors.append(f"writer-{tid}@{i}: {type(exc).__name__}: {exc}")

    def _reader(tid: int) -> None:
        lrng = random.Random(seed ^ (tid * 3001 + 31))
        for i in range(per_worker):
            if stop_ev.is_set():
                return
            try:
                now = clock_t[0]
                op = lrng.randrange(5)
                if op == 0:
                    views = st.sources("BookA", now)
                    for v in views:
                        for fx in v.fixtures:
                            for m in fx.markets:
                                for s in m.selections:
                                    if s.price is not None and not valid_price(s.price):
                                        raise AssertionError(f"torn/poisoned price {s.price!r}")
                elif op == 1:
                    events, _ = bridge.export(st, "BookA", False, now)
                    for ev in events:
                        for _mk, sides in ev.markets.items():
                            for _r, qs in sides.items():
                                for q in qs:
                                    if not valid_price(q.price):
                                        raise AssertionError(f"torn export price {q.price!r}")
                elif op == 2:
                    st.changes("BookA", "prematch", now=now, market_level=True)
                elif op == 3:
                    st.authoritative_fixture("BookA", "prematch", "f0", now)
                    st.fixture("BookA", "prematch", "f0", now)
                else:
                    st.identity_candidates("soccer", False, BASE_NOW + 3600.0, (), now)
                with store_lock:
                    store_ops[0] += 1
            except Exception as exc:
                store_errors.append(f"reader-{tid}@{i}: {type(exc).__name__}: {exc}")

    threads = [
        threading.Thread(target=_writer, args=(0,)),
        threading.Thread(target=_writer, args=(1,)),
        threading.Thread(target=_reader, args=(2,)),
        threading.Thread(target=_reader, args=(3,)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)
        if t.is_alive():
            stop_ev.set()
            store_errors.append(f"DEADLOCK in OddsStore concurrency thread {t.name}")
    bridge._STATIC.pop(("BookA", False), None)
    bridge._STATIC.pop(("BookA", True), None)

    for err in store_errors:
        failures.append({"target": "gateway_store_concurrency", "seed": seed, "case_id": 0, "detail": "store_conc", "error": err})
    passed += max(0, min(n_store, store_ops[0]) - len(store_errors))

    # 5B: Gateway concurrent ingest + pump + plan + status + boost + CAS generation + duplicate request_id verify
    gw_errors: list[str] = []
    gw_ops = [0]
    gw_lock = threading.Lock()
    with tempfile.TemporaryDirectory(prefix="fuzz_gw_conc_") as tmp:
        gclk = _Clock(BASE_NOW)
        mods = {
            "fakebook": _fake_cdp_module("fakebook", ("fake.example",), "FakeBook"),
            "stake": _fake_cdp_module("stake", ("stake.com",), "Stake", strict=True),
        }
        gw = Gateway(["fakebook", "stake"], tmp, clock=gclk, lock_dir="", modules=mods)
        gw.states.set("stake", ENABLED, None, "operator")
        gw.claim_stake_generation(0, str(uuid.uuid4()))

        gw_per = max(5, n_gw // 4)
        gw_stop = threading.Event()

        def _gw_ingester() -> None:
            lrng = random.Random(seed ^ 777)
            for i in range(gw_per):
                if gw_stop.is_set():
                    return
                try:
                    gw.ingest(
                        [
                            {
                                "url": "https://fake.example/api/x",
                                "data": {"id": f"e{i % 5}", "price": lrng.choice((2.1, 2.5, float("nan"), -1))},
                                "captured_at": gclk.t,
                            },
                            {
                                "url": "https://fake.example/__surebet_state",
                                "data": {"rps": 2.0},
                                "captured_at": gclk.t,
                            },
                        ],
                        f"bot-{i % 3}",
                    )
                    if i % 3 == 0:
                        gw.pump()
                    with gw_lock:
                        gw_ops[0] += 1
                except Exception as exc:
                    gw_errors.append(f"gw_ingester@{i}: {type(exc).__name__}: {exc}")

        def _gw_planner() -> None:
            for i in range(gw_per):
                if gw_stop.is_set():
                    return
                try:
                    p = gw.plan()
                    assert isinstance(p, dict) and "sites" in p
                    st_dict = gw.status()
                    assert isinstance(st_dict, dict) and "sites" in st_dict
                    gw.accept_boost("FakeBook", [f"e{i % 5}"], ttl_sec=60.0)
                    with gw_lock:
                        gw_ops[0] += 1
                except Exception as exc:
                    gw_errors.append(f"gw_planner@{i}: {type(exc).__name__}: {exc}")

        def _gw_verifier() -> None:
            for i in range(gw_per):
                if gw_stop.is_set():
                    return
                try:
                    pv = gw.pending_verifications()
                    for item in pv["items"]:
                        gw.submit_verify_result(item["request_id"], ok_flag=True, generation=item.get("generation"))
                    with gw_lock:
                        gw_ops[0] += 1
                except Exception as exc:
                    gw_errors.append(f"gw_verifier@{i}: {type(exc).__name__}: {exc}")

        def _gw_gen_and_refresh() -> None:
            lrng = random.Random(seed ^ 999)
            for i in range(gw_per):
                if gw_stop.is_set():
                    return
                try:
                    cur = gw.states.generation("stake")
                    if i % 4 == 0:
                        gw.claim_stake_generation(cur, str(uuid.uuid4()))
                    elif i % 4 == 1:
                        # Colliding duplicate request_id on two different fixtures concurrently!
                        dup_rid = f"dup_req_{i}"
                        r_out: list[RefreshResult] = []
                        def _call(fid: str):
                            req = RefreshRequest("FakeBook", fid, request_id=dup_rid, deadline_ms=250, force_fresh=True)
                            r_out.append(gw.request_refresh(req))
                        t1 = threading.Thread(target=_call, args=("e0",))
                        t2 = threading.Thread(target=_call, args=("e1",))
                        t1.start()
                        t2.start()
                        t1.join(timeout=3.0)
                        t2.join(timeout=3.0)
                        if t1.is_alive() or t2.is_alive():
                            raise AssertionError("duplicate request_id deadlocked refresh")
                        # Neither call should corrupt the other's pending ticket; at most one owns dup_rid
                        # and the second must get clean duplicate_request_id error (not silently overwrite!)
                        # Wait: if t1 finished before t2 started, both are valid independent runs.
                        assert len(r_out) == 2
                    else:
                        gw.heartbeat(f"bot-{lrng.randrange(3)}", {"version": "1.0", "ok": True})
                    with gw_lock:
                        gw_ops[0] += 1
                except Exception as exc:
                    gw_errors.append(f"gw_gen@{i}: {type(exc).__name__}: {exc}")

        gthreads = [
            threading.Thread(target=_gw_ingester),
            threading.Thread(target=_gw_planner),
            threading.Thread(target=_gw_verifier),
            threading.Thread(target=_gw_gen_and_refresh),
        ]
        for t in gthreads:
            t.start()
        for t in gthreads:
            t.join(timeout=20.0)
            if t.is_alive():
                gw_stop.set()
                gw_errors.append(f"DEADLOCK in Gateway concurrency thread {t.name}")

        # Explicit deterministic check for colliding in-flight duplicate request_id!
        try:
            hold_started = threading.Event()
            t1_res: list[RefreshResult] = []
            t2_res: list[RefreshResult] = []

            def _first():
                req = RefreshRequest("FakeBook", "coll_a", request_id="same_rid_fixed", deadline_ms=1500, force_fresh=True)
                t1_res.append(gw.request_refresh(req))

            t1 = threading.Thread(target=_first)
            t1.start()
            # Wait until first ticket is parked in _pending_verifies
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if any(it["request_id"] == "same_rid_fixed" for it in gw.pending_verifications()["items"]):
                    hold_started.set()
                    break
                time.sleep(0.005)
            assert hold_started.is_set(), "first refresh ticket did not park in pending_verifies"

            # Second concurrent caller reuses the exact same request_id for a DIFFERENT fixture!
            req2 = RefreshRequest("FakeBook", "coll_b", request_id="same_rid_fixed", deadline_ms=500, force_fresh=True)
            r2 = gw.request_refresh(req2)
            t2_res.append(r2)
            assert r2.status == STATUS_ERROR and r2.error == "duplicate_request_id", (
                f"Colliding in-flight request_id overwrote live ticket instead of rejecting: {r2!r}"
            )
            # First ticket MUST still be alive and completable!
            assert gw.submit_verify_result("same_rid_fixed", ok_flag=False, error="done_first") is True, (
                "First refresh ticket was clobbered by duplicate request_id!"
            )
            t1.join(timeout=3.0)
            assert len(t1_res) == 1
        except Exception as exc:
            gw_errors.append(f"dup_request_id_collision: {type(exc).__name__}: {exc}")

        locks.release_all()

    for err in gw_errors:
        failures.append({"target": "gateway_store_concurrency", "seed": seed, "case_id": 1, "detail": "gw_conc", "error": err})
    passed += max(0, min(n_gw, gw_ops[0]) - len(gw_errors))

    # 5C: Runner concurrent PREMATCH/LIVE report updates + status()/write_status() (dict-changed-size race)
    run_errors: list[str] = []
    run_ops = [0]
    run_lock = threading.Lock()
    with tempfile.TemporaryDirectory(prefix="fuzz_run_conc_") as tmp:
        status_path = Path(tmp) / "ingest_status.json"
        r_store = OddsStore(clock=lambda: BASE_NOW, identity_index=True)

        class _MemAdapter:
            info = BookmakerInfo("fuzzrun", "FuzzRun", "FuzzRun", "https://fuzz.example", True, True)
            def __init__(self):
                self._bb = BatchBuilder("FuzzRun", "prematch", lambda: BASE_NOW)
            def start(self): pass
            def stop(self): pass
            def collect(self):
                return [self._bb.build([Item.of(_valid_fixture("rf1", BASE_NOW))], Health(True, "ok", (), 60.0))]
            def resync(self, source): self._bb.reset()
            def ready(self, live): return True
            def status(self): return {"ok": True}

        r_obj = runtime.Runner(_MemAdapter(), r_store)
        r_obj.pump()
        saved_runners = dict(runtime._RUNNERS)
        runtime._RUNNERS["fuzzrun"] = r_obj
        run_per = max(5, n_runner // 2)
        run_stop = threading.Event()

        def _mutator() -> None:
            for i in range(run_per):
                if run_stop.is_set():
                    return
                try:
                    # Simulate concurrent PREMATCH / LIVE report dict changes (same lock as IngestProvider.fetch)
                    rep = bridge.Report("FuzzRun", bool(i & 1), BASE_NOW)
                    with r_obj._reports_lock:
                        r_obj.reports[bool(i & 1)] = rep
                        if i % 3 == 0:
                            r_obj.reports.pop(not bool(i & 1), None)
                    with run_lock:
                        run_ops[0] += 1
                except Exception as exc:
                    run_errors.append(f"runner_mutator@{i}: {type(exc).__name__}: {exc}")

        def _inspector() -> None:
            for i in range(run_per):
                if run_stop.is_set():
                    return
                try:
                    st_out = r_obj.status(BASE_NOW)
                    assert isinstance(st_out, dict)
                    if i % 5 == 0:
                        runtime.write_status(BASE_NOW + i * 60.0, path=status_path, force=True)
                    with run_lock:
                        run_ops[0] += 1
                except Exception as exc:
                    run_errors.append(f"runner_inspector@{i}: {type(exc).__name__}: {exc}")

        try:
            rt1 = threading.Thread(target=_mutator)
            rt2 = threading.Thread(target=_inspector)
            rt1.start()
            rt2.start()
            rt1.join(timeout=15.0)
            rt2.join(timeout=15.0)
            if rt1.is_alive() or rt2.is_alive():
                run_stop.set()
                run_errors.append("DEADLOCK in Runner concurrency test")
        finally:
            runtime._RUNNERS.clear()
            runtime._RUNNERS.update(saved_runners)

    for err in run_errors:
        failures.append({"target": "gateway_store_concurrency", "seed": seed, "case_id": 2, "detail": "runner_conc", "error": err})
    passed += max(0, min(n_runner, run_ops[0]) - len(run_errors))

    # Normalize passed count so exact total == count when zero failures
    if not failures:
        passed = count
    return passed, failures


# ---------------------------------------------------------------------------
# Target 6: Transport decoders (STOMP/SockJS, Socket.IO, JSON Patch, Rate, DeepLink)
# ---------------------------------------------------------------------------

def _fuzz_transport_decoders(rng: random.Random, count: int, seed: int) -> tuple[int, list[dict]]:
    passed = 0
    failures: list[dict] = []

    for idx in range(count):
        case_desc = ""
        try:
            kind = idx % 5
            if kind == 0:
                # STOMP + SockJS decoder fuzzing including deep nesting
                sub = rng.randrange(4)
                if sub == 0:
                    msg = "a" + ("[" * 1200) + ("]" * 1200)
                    case_desc = "stomp_sockjs_deep_json"
                    out = stomp.decode_sockjs(msg)
                    assert out[0] == "?"
                elif sub == 1:
                    msg = rng.choice(("o", "h", "a[]", 'c[1000,"bye"]', "a[123]", "a{bad", "", None, 123, "a" + rng.choice(NASTY_STRINGS)))
                    case_desc = f"stomp_sockjs msg={str(msg)[:40]!r}"
                    out = stomp.decode_sockjs(msg)
                    assert isinstance(out, tuple) and len(out) == 2
                elif sub == 2:
                    raw = rng.choice((
                        "MESSAGE\ndestination:/t\ncontent-length:999\n\nhi\x00",
                        "MESSAGE\ncontent-length:-5\n\nhi\x00",
                        "MESSAGE\ncontent-length:1\n\nŽ\x00",  # mid-UTF8 byte slice!
                        "MESSAGE\nbad\\q:val\n\n\x00",
                        "MESSAGE\nkey:val\\\n\n\x00",
                        "MESSAGE\nno_colon\n\n\x00",
                        "\n\n\x00",
                        "unterminated",
                        "MESSAGE\n\nhello\x00",
                    ))
                    case_desc = f"stomp_parse raw={raw[:40]!r}"
                    try:
                        frames = stomp.parse_stomp(raw)
                        assert isinstance(frames, list)
                    except ValueError:
                        pass
                else:
                    s = rng.choice(NASTY_STRINGS)
                    case_desc = "stomp_escape_roundtrip"
                    assert stomp.unescape_header(stomp.escape_header(s)) == s

            elif kind == 1:
                # Socket.IO parser fuzzing including deep JSON nesting
                sub = rng.randrange(3)
                if sub == 0:
                    frame = "42" + ("[" * 1200) + ("]" * 1200)
                    case_desc = "socketio_deep_json"
                elif sub == 1:
                    frame = rng.choice((
                        "0", "2", "3", "40", "451-[\"ev\"]", "46", "42", "42/ns,bad",
                        '42["ev", 1, 2]', '42/ns,42["ev"]', "42[]", "42[123]", "42[unterminated",
                        "42" + rng.choice(NASTY_STRINGS),
                    ))
                    case_desc = f"socketio_frame frame={frame[:40]!r}"
                else:
                    frame = '42["tick",{"price":NaN}]'
                    case_desc = "socketio_nan"
                try:
                    ev = socketio.parse_event(frame)
                    assert ev is None or isinstance(ev, socketio.SocketIOEvent)
                except ValueError:
                    pass

            elif kind == 2:
                # JSON Patch RFC 6902 fuzzing (including deeply nested deepcopy RecursionError probe)
                doc: Any = {"a": [1, 2, {"b": "x"}], "c/d": {"~": 0}}
                if idx % 25 == 2:
                    deep_v: Any = 1
                    for _ in range(1200):
                        deep_v = [deep_v]
                    ops = [{"op": "add", "path": "/deep", "value": deep_v}]
                    case_desc = "jsonpatch_deep_recursion"
                else:
                    ops = [
                        {
                            "op": rng.choice(("add", "remove", "replace", "move", "copy", "test", "bogus", None, 123)),
                            "path": rng.choice(("", "/a/0", "/a/-", "/a/01", "/a/99", "/c~1d/~0", "/bad~2esc", "no_slash", None, 123)),
                            "from": rng.choice(("", "/a/0", "/a", "/missing", "bad", None)),
                            "value": _rand_nasty(rng),
                        }
                        for _ in range(rng.randint(1, 3))
                    ]
                    case_desc = f"jsonpatch ops={ops[0]['op']!r}/{ops[0]['path']!r}"
                try:
                    jsonpatch.apply_patch(doc, ops)
                except jsonpatch.PatchError:
                    pass

            elif kind == 3:
                # AdaptiveRate + RateStore fuzzing (NaN/Inf/corrupt file/deep JSON)
                clk = _Clock(BASE_NOW)
                sub = rng.randrange(3)
                if sub == 0:
                    with tempfile.TemporaryDirectory(prefix="fuzz_rate_") as td:
                        p = Path(td) / "rates.json"
                        p.write_text(rng.choice(("[" * 1200 + "]" * 1200, "{bad", '{"schema":"surebet-native-rates/1","rates":{"s":{"p":{"current":"NaN","ceiling":Infinity,"strikes":9999}}}}')), encoding="utf-8")
                        case_desc = "rate_store_corrupt"
                        ar = rate.AdaptiveRate("s", "p", 2.0, state=p, clock=clk)
                        assert math.isfinite(ar.current) and ar.current > 0
                        assert math.isfinite(ar.ceiling) and ar.ceiling > 0
                elif sub == 1:
                    ar = rate.AdaptiveRate("s", "p", 2.0, initial_rps=2.0, adaptive_ceiling_rps=5.0, hard_max_rps=10.0, clock=clk)
                    ar.use_transport_timing()
                    ar.record_transport_timing(rng.choice((float("nan"), -5.0, float("inf"), 10.0)), rng.choice((float("nan"), -1.0, float("inf"), 25.0)))
                    ar.observe(clk.t - 0.1, rng.choice(("ok", "transient", "restricted", "no_request")), "refresh", retry=rng.choice((0.0, 5.0)))
                    snap = ar.snapshot()
                    case_desc = "adaptive_rate_observe"
                    assert math.isfinite(snap["current_rps"]) and snap["current_rps"] > 0
                else:
                    bad_rps = rng.choice((float("nan"), float("inf"), float("-inf"), 0.0, -1.0, "bad"))
                    case_desc = f"adaptive_rate_init bad_rps={bad_rps!r}"
                    try:
                        rate.AdaptiveRate("s", "p", 2.0, hard_max_rps=bad_rps, clock=clk)
                        raise AssertionError(f"Expected ValueError for hard_max_rps={bad_rps!r}")
                    except ValueError:
                        pass

            else:
                # DeepLink validation fuzzing (must NEVER allow secrets, http, credentials, disallowed domains)
                url = rng.choice((
                    "https://www.ifortuna.sk/match/1?token=secret123",
                    "https://www.ifortuna.sk/match/1#access_token=abc",
                    "https://user:pass@www.ifortuna.sk/match/1",
                    "http://www.ifortuna.sk/match/1",
                    "javascript:alert(1)",
                    "https://evil-ifortuna.sk/match/1",
                    "https://www.ifortuna.sk.evil.com/match/1",
                    "https://[::1/bad",
                    "https://www.ifortuna.sk/match/1\nX-Inject: 1",
                    "https://www.ifortuna.sk/match/1",
                    _rand_nasty(rng),
                ))
                case_desc = f"deeplink_validate url={str(url)[:60]!r}"
                ok, why = deeplink.validate_bookmaker_url(url, ("www.ifortuna.sk", "ifortuna.sk"))
                if url == "https://www.ifortuna.sk/match/1":
                    assert ok is True and why is None
                else:
                    assert ok is False, f"Unsafe deeplink URL accepted: {url!r}"

            passed += 1
        except Exception as exc:
            failures.append({
                "target": "transport_decoders",
                "seed": seed,
                "case_id": idx,
                "detail": case_desc,
                "error": f"{type(exc).__name__}: {exc}",
            })

    return passed, failures


# ---------------------------------------------------------------------------
# Public API & CLI
# ---------------------------------------------------------------------------

def run_gateway_fuzz(
    seed: int = 1337,
    iterations: int | None = None,
    fast: bool = False,
) -> dict[str, Any]:
    """Run deterministic offline adversarial fuzzing across Gateway, OddsStore, and Ingestion.

    Returns:
        {
            "total": int,
            "passed": int,
            "failed": int,
            "failures": list[dict],
            "by_target": {target: {"total": int, "passed": int, "failed": int}},
            "seed": int,
            "fast": bool,
            "duration_sec": float,
        }
    """
    t0 = time.monotonic()
    total_target = iterations if iterations is not None else (FAST_ITERATIONS if fast else DEFAULT_ITERATIONS)
    if total_target < len(TARGET_WEIGHTS):
        total_target = len(TARGET_WEIGHTS)
    counts = _allocate_counts(total_target)

    # Silence expected warning/error logs from fuzzing malformed inputs; restore in finally.
    loggers = [
        logging.getLogger("surebet.cdp_gateway"),
        logging.getLogger("surebet.ingestion"),
        logging.getLogger("surebet.publish"),
        logging.getLogger("surebet.ingestion.transport.rate"),
    ]
    prev_levels = [lg.level for lg in loggers]
    for lg in loggers:
        lg.setLevel(logging.CRITICAL + 1)

    targets = [
        ("gateway_http_decode", _fuzz_gateway_http_decode),
        ("gateway_ingest_and_fencing", _fuzz_gateway_ingest_and_fencing),
        ("contract_and_wire_decode", _fuzz_contract_and_wire_decode),
        ("odds_store_invariants", _fuzz_odds_store_invariants),
        ("gateway_store_concurrency", _fuzz_gateway_store_concurrency),
        ("transport_decoders", _fuzz_transport_decoders),
    ]

    by_target: dict[str, dict[str, int]] = {}
    all_failures: list[dict] = []
    total_run = 0
    total_passed = 0

    try:
        for i, (name, fn) in enumerate(targets):
            n = counts[name]
            sub_seed = (seed * 1_000_003 + (i + 1) * 97_531) & 0xFFFFFFFF
            trng = random.Random(sub_seed)
            p_cnt, fails = fn(trng, n, sub_seed)
            f_cnt = len(fails)
            by_target[name] = {"total": n, "passed": p_cnt, "failed": f_cnt}
            total_run += n
            total_passed += p_cnt
            all_failures.extend(fails)
    finally:
        for lg, lvl in zip(loggers, prev_levels):
            lg.setLevel(lvl)

    duration = round(time.monotonic() - t0, 3)
    return {
        "total": total_run,
        "passed": total_passed,
        "failed": len(all_failures),
        "failures": all_failures,
        "by_target": by_target,
        "seed": seed,
        "fast": fast,
        "duration_sec": duration,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Deterministic offline Gateway/OddsStore/Ingestion adversarial fuzzer")
    ap.add_argument("--seed", type=int, default=1337, help="Deterministic PRNG seed (default: 1337)")
    ap.add_argument("--iterations", type=int, default=None, help=f"Total iterations (default: {DEFAULT_ITERATIONS}, --fast: {FAST_ITERATIONS})")
    ap.add_argument("--fast", action="store_true", help=f"Fast CI mode ({FAST_ITERATIONS} iterations, <10s)")
    ap.add_argument("--json-out", type=str, default=None, help="Optional path to write JSON report")
    args = ap.parse_args(argv)

    res = run_gateway_fuzz(seed=args.seed, iterations=args.iterations, fast=args.fast)
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")

    print(
        f"fuzz_gateway: total={res['total']} passed={res['passed']} failed={res['failed']} "
        f"seed={res['seed']} fast={res['fast']} duration={res['duration_sec']:.2f}s"
    )
    for name, stats in res["by_target"].items():
        print(f"  - {name:28s}: total={stats['total']:5d} passed={stats['passed']:5d} failed={stats['failed']:4d}")
    if res["failures"]:
        print(f"\nFirst {min(25, len(res['failures']))} unique failures:")
        seen_sig: set[tuple[str, str]] = set()
        shown = 0
        for fail in res["failures"]:
            sig = (fail["target"], fail["error"])
            if sig in seen_sig:
                continue
            seen_sig.add(sig)
            print(f"  [{fail['target']} #{fail['case_id']}] {fail['detail']} -> {fail['error']}")
            shown += 1
            if shown >= 25:
                break
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
