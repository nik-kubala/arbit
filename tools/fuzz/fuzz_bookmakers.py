"""Deterministic seeded adversarial parser fuzzer for all 7 surebet-scanner bookmakers.

Covers:
  - Fortuna   (`surebet.fortuna.parse`, `surebet.fortuna.normalize`, `surebet.bookmakers.fortuna.mapping`)
  - Niké      (`surebet.bookmakers.nike.mapping`, `surebet.bookmakers.nike.cdp_source`, `surebet.bookmakers.nike.prematch`)
  - Tipos     (`surebet.bookmakers.tipos.api`, `surebet.bookmakers.tipos.mapping`)
  - SYNOTtip  (`surebet.bookmakers.synottip.mapping`, `surebet.bookmakers.synottip.cdp_source`)
  - Stake     (`surebet.bookmakers.stake.mapping`, `surebet.bookmakers.stake.cdp_source`)
  - Tipsport  (`surebet.bookmakers.tipsport.native_detail`, `surebet.bookmakers.tipsport.mapping`, `surebet.bookmakers.tipsport.cdp_source`)
  - MonacoBet (`surebet.bookmakers.monacobet.mapping`)

Strictly offline and local (zero network, zero external packages beyond Python stdlib).

Usage:
    python3 tools/fuzz/fuzz_bookmakers.py
    python3 tools/fuzz/fuzz_bookmakers.py --fast --seed 1337
    python3 tools/fuzz/fuzz_bookmakers.py --iterations 21000 --json-out /tmp/bm_fuzz.json
"""
from __future__ import annotations

import argparse
import base64
import copy
import gzip
import json
import math
import random
import struct
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

# Ensure repo root is importable when invoked as a script.
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from surebet.bookmakers.fortuna import mapping as fortuna_mapping
from surebet.bookmakers.monacobet import mapping as monacobet_mapping
from surebet.bookmakers.nike import cdp_source as nike_cdp
from surebet.bookmakers.nike import mapping as nike_mapping
from surebet.bookmakers.nike import prematch as nike_prematch
from surebet.bookmakers.stake import cdp_source as stake_cdp
from surebet.bookmakers.stake import mapping as stake_mapping
from surebet.bookmakers.synottip import cdp_source as synottip_cdp
from surebet.bookmakers.synottip import mapping as synottip_mapping
from surebet.bookmakers.tipos import api as tipos_api
from surebet.bookmakers.tipos import mapping as tipos_mapping
from surebet.bookmakers.tipsport import cdp_source as tipsport_cdp
from surebet.bookmakers.tipsport import mapping as tipsport_mapping
from surebet.bookmakers.tipsport import native_detail as tipsport_detail
from surebet.fortuna import normalize as fortuna_normalize
from surebet.fortuna import parse as fortuna_parse
from surebet.ingestion.contract import (
    HANDICAP,
    SNAPSHOT,
    TOTALS,
    Batch,
    ContractError,
    Fixture,
    Health,
    Market,
    Selection,
    bad_markets,
    batch_problems,
    fixture_problems,
    from_json,
    market_problems,
    to_json,
    valid_price,
)

ALL_BOOKMAKERS: tuple[str, ...] = (
    "fortuna",
    "nike",
    "tipos",
    "synottip",
    "stake",
    "tipsport",
    "monacobet",
)
DEFAULT_PER_BOOKMAKER = 3000  # 3,000 * 7 = 21,000 >= 18,000
FAST_PER_BOOKMAKER = 250      # 250 * 7 = 1,750 (< 10s CI mode)
FIXED_NOW = 1797158000.0      # Deterministic offline timestamp (~2026-12-13 UTC)


# ---------------------------------------------------------------------------
# Adversarial payload primitives
# ---------------------------------------------------------------------------

UNICODE_STRINGS: tuple[str, ...] = (
    "",
    "   ",
    "\t\r\n",
    "\x00\x01\x1f",
    "Slovan\u00a0Bratislava",
    "Košice\u200b-\u200cŽilina",
    "\u202e反转文本\u202c",
    "العربية\u200f - עברית",
    "İSTANBUL ß ĽŠČŤŽÝÁÍÉÚÄÔ",
    "A\u0301\u0308\u0327" * 8,
    "⚽🏀🏒🎾🏐🤾🏓",
    "Team|Pipe|Inject",
    "<none>",
    "null",
    "NaN",
    "Infinity",
    "-Infinity",
    "1,95",
    "0.0",
    "-0.0",
    "a" * 4096,
    "9" * 4500,
    "9" * 400 + ".5",
    "-" + "9" * 400 + ".5",
    "{home} {away} {0} {a}:{b}",
    "../etc/passwd",
    "https://evil.example/phish",
)

ADVERSARIAL_ODDS: tuple[Any, ...] = (
    None,
    0,
    0.0,
    -0.0,
    -1,
    -2.5,
    0.5,
    0.999999,
    1,
    1.0,
    1.0001,
    1.0004,
    1.00049,
    1.0005,
    1.01,
    1.95,
    999999.99,
    float("nan"),
    float("inf"),
    float("-inf"),
    10**400,
    -(10**400),
    1e308,
    1e-308,
    True,
    False,
    "1.95",
    "1,95",
    "NaN",
    "Inf",
    "-1.5",
    "",
    [],
    {},
)

ADVERSARIAL_TIMESTAMPS: tuple[Any, ...] = (
    None,
    "",
    "not-a-timestamp",
    "2026-02-30T12:00:00Z",
    "2026-03-29T02:30:00+01:00",  # EU DST spring-forward boundary
    "2026-10-25T02:30:00+02:00",  # EU DST fall-back boundary
    "2026-11-18T12:00:00",        # naive ISO (no TZ)
    "0001-01-01T00:00:00Z",
    "9999-12-31T23:59:59+00:00",
    "Thu, 01 Jan 1970 00:00:00 GMT",
    "Wed, 99 Zzz 99999 99:99:99 GMT",
    "garbage GMT",
    0,
    -1,
    -62135596800000,
    99999999999999999999,
    10**400,
    -(10**400),
    float("nan"),
    float("inf"),
    float("-inf"),
    True,
    False,
    {"Value": None},
    {"Value": True},
    {"Value": float("nan")},
    {"Value": float("inf")},
    {"Value": 10**400},
    {"Value": "1797158000000"},
    [],
)

ADVERSARIAL_IDS: tuple[Any, ...] = (
    None,
    "",
    "   ",
    0,
    -1,
    True,
    False,
    float("nan"),
    float("inf"),
    10**400,
    ["unhashable", "list"],
    {"unhashable": "dict"},
    "id|with|pipe",
    "id/double",
    "\x00bad\nid",
    "a" * 1024,
)

WRONG_TYPE_VALUES: tuple[Any, ...] = (
    None,
    True,
    False,
    0,
    -1,
    1.5,
    float("nan"),
    float("inf"),
    10**400,
    "",
    "wrong_type",
    [],
    [None, 123, "x", [], {}],
    {},
    {"unexpected": [1, 2, 3]},
)


def make_deep_nested(depth: int = 1200, *, as_list: bool = False) -> Any:
    """Build a deeply nested dict/list iteratively (safe to construct, stresses recursive parsers)."""
    cur: Any = "leaf"
    for i in range(depth):
        cur = [cur] if (as_list or i % 2 == 1) else {"k": cur}
    return cur


def make_deep_subtabs(depth: int = 1150) -> dict[str, Any]:
    """Build deeply nested Tipsport subTabs iteratively to test RecursionError safety."""
    cur: dict[str, Any] = {"name": "leaf", "matchView": "WINNER_WHOLE_MATCH", "offerCompetitionAnnuals": []}
    for i in range(depth):
        cur = {"name": f"t{i}", "subTabs": [cur]}
    return cur


def _encode_varint(n: int) -> bytes:
    out = bytearray()
    if n < 0:
        n &= (1 << 64) - 1
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _pb_field(field_no: int, wire: int, payload: bytes) -> bytes:
    tag = _encode_varint((field_no << 3) | wire)
    if wire == 2:
        return tag + _encode_varint(len(payload)) + payload
    return tag + payload


def make_adversarial_protobuf(rng: random.Random, valid_raw_b64: str | None = None) -> str:
    """Generate mutated or synthetic hostile base64 protobuf payloads."""
    mode = rng.randrange(10)
    if mode == 0 and valid_raw_b64:
        raw = bytearray(base64.b64decode(valid_raw_b64))
        if raw:
            cut = rng.randint(0, max(0, len(raw) - 1))
            raw = raw[:cut]
        return base64.b64encode(bytes(raw)).decode("ascii")
    if mode == 1 and valid_raw_b64:
        raw = bytearray(base64.b64decode(valid_raw_b64))
        for _ in range(rng.randint(1, 8)):
            if raw:
                idx = rng.randrange(len(raw))
                raw[idx] ^= rng.randint(1, 255)
        return base64.b64encode(bytes(raw)).decode("ascii")
    if mode == 2:
        # Overlong varint (>10 continuation bytes)
        raw = b"\x08" + (b"\x80" * rng.randint(12, 200)) + b"\x01"
        return base64.b64encode(raw).decode("ascii")
    if mode == 3:
        # Wire-type mismatches on nested message fields (Date=varint, EventTree=varint, Categories=fixed64)
        raw = (
            _pb_field(1, 0, _encode_varint(42))
            + _pb_field(2, 0, _encode_varint(7))
            + _pb_field(3, 2, b"not-a-number")
        )
        return base64.b64encode(raw).decode("ascii")
    if mode == 4:
        # Protobuf Event with float32 NaN / Inf Rate and Date wire-type mismatch
        rate_f = rng.choice((float("nan"), float("inf"), float("-inf"), -1.5, 0.0, 1.0, 1.0004))
        odds_pb = (
            _pb_field(1, 2, b"tip1")
            + _pb_field(2, 2, b"1")
            + _pb_field(3, 5, struct.pack("<f", rate_f))
            + _pb_field(6, 0, _encode_varint(2))
        )
        detail_pb = _pb_field(1, 0, _encode_varint(999)) + _pb_field(4, 2, odds_pb)
        game_pb = _pb_field(1, 2, b"19d1") + _pb_field(2, 2, "Zápas".encode("utf-8")) + _pb_field(6, 2, detail_pb)
        grp_pb = _pb_field(1, 0, _encode_varint(1)) + _pb_field(3, 2, game_pb)
        # Date field 4 deliberately encoded as varint OR NaN double inside Timestamp
        if rng.random() < 0.5:
            date_pb = _pb_field(4, 0, _encode_varint(12345))
        else:
            ts_pb = _pb_field(1, 1, struct.pack("<d", rng.choice((float("nan"), float("inf")))))
            date_pb = _pb_field(4, 2, ts_pb)
        ev_pb = (
            _pb_field(1, 0, _encode_varint(77777))
            + _pb_field(2, 2, b"Home - Away")
            + date_pb
            + _pb_field(6, 2, grp_pb)
            + _pb_field(10, 0, _encode_varint(1))
        )
        base_pb = _pb_field(1, 2, b"28") + _pb_field(2, 2, b"Futbal") + _pb_field(5, 2, ev_pb)
        l2_pb = _pb_field(1, 2, base_pb)
        l1_pb = _pb_field(1, 2, l2_pb)
        outer = _pb_field(1, 2, l1_pb)
        return base64.b64encode(outer).decode("ascii")
    if mode == 5:
        # Invalid wire type (3, 4, 6, 7)
        wire = rng.choice((3, 4, 6, 7))
        raw = bytes([(1 << 3) | wire, 0x01, 0x02])
        return base64.b64encode(raw).decode("ascii")
    if mode == 6:
        # Invalid UTF-8 in string field
        raw = _pb_field(1, 2, _pb_field(1, 2, _pb_field(1, 2, _pb_field(2, 2, b"\xff\xfe\x80"))))
        return base64.b64encode(raw).decode("ascii")
    if mode == 7:
        # Deeply nested length-delimited message (L1->L2->L3->L4) or random bytes
        return base64.b64encode(rng.randbytes(rng.randint(1, 64))).decode("ascii")
    if mode == 8:
        # Invalid base64 text
        return rng.choice(("!!!not-base64!!!", "abc", "", "====", "A" * 5000))
    # Huge declared length (truncated)
    raw = b"\x0a" + _encode_varint(2**31 - 1) + b"short"
    return base64.b64encode(raw).decode("ascii")


def _safe_snapshot(obj: Any, depth: int = 0) -> Any:
    """Create a deep, NaN-comparable structural snapshot without crashing on deep nesting."""
    if depth > 40:
        return ("<deep>", type(obj).__name__)
    t = type(obj)
    if t is float:
        return ("float", "nan") if math.isnan(obj) else ("float", repr(obj))
    if t in (int, bool, str, bytes, type(None)):
        return (t.__name__, obj)
    if t is dict:
        return ("dict", tuple((_safe_snapshot(k, depth + 1), _safe_snapshot(v, depth + 1)) for k, v in obj.items()))
    if t is list:
        return ("list", tuple(_safe_snapshot(x, depth + 1) for x in obj))
    if t is tuple:
        return ("tuple", tuple(_safe_snapshot(x, depth + 1) for x in obj))
    return (t.__name__, repr(obj))


def _is_finite_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


# ---------------------------------------------------------------------------
# Strict invariant checker
# ---------------------------------------------------------------------------

def check_selection_invariants(sel: Selection, *, ctx: str, expect_no_none_id: bool = True) -> list[str]:
    errs: list[str] = []
    if not isinstance(sel, Selection):
        return [f"{ctx}: expected Selection, got {type(sel).__name__}"]
    if not isinstance(sel.id, str) or not sel.id:
        errs.append(f"{ctx}: invalid selection.id={sel.id!r}")
    elif expect_no_none_id and sel.id == "None":
        errs.append(f"{ctx}: selection.id stringified None")
    if not isinstance(sel.name, str):
        errs.append(f"{ctx}: selection.name not str: {type(sel.name).__name__}")
    if sel.price is not None:
        if not valid_price(sel.price):
            errs.append(f"{ctx}: invalid selection.price={sel.price!r} (must be finite float > 1.0)")
    try:
        hash(sel)
    except Exception as exc:
        errs.append(f"{ctx}: selection unhashable: {type(exc).__name__}: {exc}")
    return errs


def check_market_invariants(m: Market, *, ctx: str, expect_no_none_id: bool = True) -> list[str]:
    errs: list[str] = []
    if not isinstance(m, Market):
        return [f"{ctx}: expected Market, got {type(m).__name__}"]
    probs = market_problems(m)
    if probs:
        errs.append(f"{ctx}: market_problems={probs}")
    if expect_no_none_id and m.id == "None":
        errs.append(f"{ctx}: market.id stringified None")
    if not isinstance(m.name, str):
        errs.append(f"{ctx}: market.name not str: {type(m.name).__name__}")
    if not _is_finite_num(m.observed_at):
        errs.append(f"{ctx}: non-finite market.observed_at={m.observed_at!r}")
    if m.source_ts is not None and not _is_finite_num(m.source_ts):
        errs.append(f"{ctx}: non-finite market.source_ts={m.source_ts!r}")
    if m.confirmed_at is not None and (not _is_finite_num(m.confirmed_at) or m.confirmed_at <= 0):
        errs.append(f"{ctx}: invalid market.confirmed_at={m.confirmed_at!r}")
    if m.max_age is not None and (not _is_finite_num(m.max_age) or m.max_age <= 0):
        errs.append(f"{ctx}: invalid market.max_age={m.max_age!r}")
    if m.semantics is not None:
        sem = m.semantics
        if sem.family == TOTALS and (sem.line is None or not _is_finite_num(sem.line) or sem.line < 0):
            errs.append(f"{ctx}: invalid TOTALS line={sem.line!r}")
        if sem.family == HANDICAP and (sem.line is None or not _is_finite_num(sem.line)):
            errs.append(f"{ctx}: invalid HANDICAP line={sem.line!r}")
        if sem.parts:
            for p in sem.parts:
                if p.family == TOTALS and (p.line is None or not _is_finite_num(p.line) or p.line < 0):
                    errs.append(f"{ctx}: invalid COMBO TOTALS line={p.line!r}")
    for s in m.selections:
        errs.extend(check_selection_invariants(s, ctx=f"{ctx}.sel({s.id!r})", expect_no_none_id=expect_no_none_id))
    return errs


def check_fixture_invariants(
    fx: Fixture,
    *,
    ctx: str,
    bookmaker: str,
    expect_no_none_id: bool = True,
    check_roundtrip: bool = True,
) -> list[str]:
    errs: list[str] = []
    if not isinstance(fx, Fixture):
        return [f"{ctx}: expected Fixture, got {type(fx).__name__}"]
    fprobs = fixture_problems(fx)
    if fprobs:
        errs.append(f"{ctx}: fixture_problems={fprobs}")
    bm_probs = bad_markets(fx)
    if bm_probs:
        errs.append(f"{ctx}: bad_markets={bm_probs}")
    if expect_no_none_id and fx.id == "None":
        errs.append(f"{ctx}: fixture.id stringified None")
    if not isinstance(fx.name, str):
        errs.append(f"{ctx}: fixture.name not str: {type(fx.name).__name__}")
    if not isinstance(fx.sport_raw, str):
        errs.append(f"{ctx}: fixture.sport_raw not str: {type(fx.sport_raw).__name__}")
    if not _is_finite_num(fx.observed_at):
        errs.append(f"{ctx}: non-finite fixture.observed_at={fx.observed_at!r}")
    if fx.source_ts is not None and not _is_finite_num(fx.source_ts):
        errs.append(f"{ctx}: non-finite fixture.source_ts={fx.source_ts!r}")
    if fx.start is not None and not _is_finite_num(fx.start):
        errs.append(f"{ctx}: non-finite fixture.start={fx.start!r}")
    if fx.declared_markets is not None and (type(fx.declared_markets) is not int or fx.declared_markets < 0):
        errs.append(f"{ctx}: invalid fixture.declared_markets={fx.declared_markets!r}")
    for k, v in fx.refs.items():
        if not isinstance(k, str) or not isinstance(v, str) or not v.strip() or v == "None":
            errs.append(f"{ctx}: corrupted ref {k!r}={v!r}")
    for m in fx.markets:
        errs.extend(check_market_invariants(m, ctx=f"{ctx}.mkt({m.id!r})", expect_no_none_id=expect_no_none_id))
    if check_roundtrip and not errs:
        batch = Batch(
            bookmaker=bookmaker,
            source="prematch",
            epoch="fuzz",
            seq=1,
            kind=SNAPSHOT,
            at=FIXED_NOW,
            health=Health(True, "ok"),
            fixtures=(fx,),
        )
        bprobs = batch_problems(batch)
        if bprobs:
            errs.append(f"{ctx}: batch_problems={bprobs}")
        else:
            try:
                wire = to_json(batch)
                # Core contract numeric fields must survive from_json cleanly; extra may carry raw native payload.
                rebuilt = from_json(wire)
                if len(rebuilt.fixtures) != 1 or rebuilt.fixtures[0].id != fx.id:
                    errs.append(f"{ctx}: wire roundtrip fixture id mismatch")
            except Exception as exc:
                errs.append(f"{ctx}: wire roundtrip failed: {type(exc).__name__}: {exc}")
    return errs


def check_batch_invariants(batch: Batch, *, ctx: str, expect_no_none_id: bool = True) -> list[str]:
    errs: list[str] = []
    bprobs = batch_problems(batch)
    if bprobs:
        errs.append(f"{ctx}: batch_problems={bprobs}")
    for fx in batch.fixtures:
        errs.extend(
            check_fixture_invariants(
                fx,
                ctx=f"{ctx}.fx({fx.id!r})",
                bookmaker=batch.bookmaker,
                expect_no_none_id=expect_no_none_id,
                check_roundtrip=False,
            )
        )
    if not errs:
        try:
            wire = to_json(batch)
            rebuilt = from_json(wire)
            if len(rebuilt.fixtures) != len(batch.fixtures):
                errs.append(f"{ctx}: batch wire roundtrip fixture count mismatch")
        except Exception as exc:
            errs.append(f"{ctx}: batch wire roundtrip failed: {type(exc).__name__}: {exc}")
    return errs


# ---------------------------------------------------------------------------
# Generic JSON/dict adversarial mutator
# ---------------------------------------------------------------------------

def mutate_value(rng: random.Random, value: Any, *, key_hint: str = "", depth: int = 0) -> Any:
    """Apply a targeted adversarial mutation to a JSON-like value."""
    kl = key_hint.lower()
    if any(tok in kl for tok in ("odd", "rate", "price", "ov")):
        return rng.choice(ADVERSARIAL_ODDS)
    if any(tok in kl for tok in ("time", "date", "expir", "start", "tmstmp", "kickoff", "captured", "updated")):
        return rng.choice(ADVERSARIAL_TIMESTAMPS)
    if any(tok in kl for tok in ("id", "tip", "opp", "bc", "tt", "code")):
        return rng.choice(ADVERSARIAL_IDS)
    if any(tok in kl for tok in ("name", "label", "caption", "slug", "header", "sv", "spec")):
        return rng.choice(UNICODE_STRINGS)
    return rng.choice(WRONG_TYPE_VALUES)


def mutate_tree(rng: random.Random, obj: Any, *, max_ops: int = 4, allow_deep: bool = True) -> Any:
    """Mutate a copied JSON-like dict/list in-place with 1..max_ops adversarial operations."""
    if not isinstance(obj, (dict, list)):
        return rng.choice(WRONG_TYPE_VALUES)
    ops = rng.randint(1, max_ops)
    for _ in range(ops):
        op = rng.randrange(8)
        # Walk down to a random container node
        node: Any = obj
        parent: Any = None
        pkey: Any = None
        for _step in range(rng.randint(0, 4)):
            if isinstance(node, dict) and node:
                k = rng.choice(list(node.keys()))
                parent, pkey, node = node, k, node[k]
            elif isinstance(node, list) and node:
                idx = rng.randrange(len(node))
                parent, pkey, node = node, idx, node[idx]
            else:
                break

        if op == 0 and isinstance(node, dict) and node:
            # Delete a random key
            del node[rng.choice(list(node.keys()))]
        elif op == 1 and isinstance(node, dict) and node:
            # Nullify or wrong-type a random key
            k = rng.choice(list(node.keys()))
            node[k] = mutate_value(rng, node[k], key_hint=str(k))
        elif op == 2 and isinstance(node, dict):
            # Inject an unexpected / extreme key
            node[rng.choice(("extra_fuzz", "id", "odds", "Rate", "specifiers", "betParams", "subTabs"))] = (
                make_deep_nested(1150) if (allow_deep and rng.random() < 0.15) else rng.choice(WRONG_TYPE_VALUES)
            )
        elif op == 3 and isinstance(node, list) and node:
            # Duplicate an element (triggers duplicate ID / conflict paths)
            elem = copy.deepcopy(rng.choice(node))
            node.append(elem)
        elif op == 4 and isinstance(node, list):
            # Inject garbage element into list
            node.append(rng.choice(WRONG_TYPE_VALUES))
        elif op == 5 and isinstance(node, list) and node:
            # Truncate / drop random element
            node.pop(rng.randrange(len(node)))
        elif op == 6 and parent is not None:
            # Replace scalar/subtree with adversarial value
            parent[pkey] = mutate_value(rng, node, key_hint=str(pkey))
        elif op == 7 and isinstance(node, dict) and node:
            # Flip sign / corrupt numeric string or odds in place
            k = rng.choice(list(node.keys()))
            v = node[k]
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                node[k] = rng.choice((float("nan"), float("inf"), float("-inf"), -v, 0, 1.0, 1.0004, True, 10**400))
            elif isinstance(v, str):
                if "+" in v:
                    node[k] = v.replace("+", "-")
                elif "-" in v:
                    node[k] = v.replace("-", "+")
                else:
                    node[k] = rng.choice(UNICODE_STRINGS)
            else:
                node[k] = rng.choice(WRONG_TYPE_VALUES)
    return obj


# ---------------------------------------------------------------------------
# Compact real-fixture corpus loader (cached once per process)
# ---------------------------------------------------------------------------

def _load_json(rel: str) -> Any:
    p = REPO_ROOT / rel
    if p.suffix == ".gz":
        with gzip.open(p, "rt", encoding="utf-8") as f:
            return json.load(f)
    return json.loads(p.read_text(encoding="utf-8"))


class Corpus:
    """Compact seed fixtures derived from real recorded bookmaker captures + synthetic boundary cases."""

    def __init__(self) -> None:
        self._loaded = False
        self.fortuna_fixtures: list[dict[str, Any]] = []
        self.fortuna_markets: list[dict[str, Any]] = []
        self.nike_details: list[dict[str, Any]] = []
        self.nike_lists: list[dict[str, Any]] = []
        self.nike_init: dict[str, Any] = {}
        self.tipos_events: list[tuple[str, tuple[dict[str, Any], ...], dict[str, Any]]] = []
        self.tipos_live: list[tuple[str, dict[str, Any]]] = []
        self.tipos_pb_b64: list[tuple[str, str]] = []
        self.synottip_events: list[tuple[str, tuple[dict[str, Any], ...], dict[str, Any]]] = []
        self.synottip_pb_b64: list[tuple[str, str]] = []
        self.stake_items: list[dict[str, Any]] = []
        self.tipsport_details: list[dict[str, Any]] = []
        self.tipsport_offers: list[dict[str, Any]] = []
        self.monacobet_labels: dict[str, Any] = {}
        self.monacobet_rows: list[dict[str, Any]] = []

    def ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._load_fortuna()
        self._load_nike()
        self._load_tipos()
        self._load_synottip()
        self._load_stake()
        self._load_tipsport()
        self._load_monacobet()
        self._loaded = True

    def _load_fortuna(self) -> None:
        matches_by_tour = _load_json("surebet/fortuna/fixtures/structure_tournament_matches.json")
        for items in matches_by_tour.values():
            if isinstance(items, list):
                for fx in items[:3]:
                    if isinstance(fx, dict):
                        self.fortuna_fixtures.append(fx)
        # Collect diverse representative markets from detail captures (one per marketTypeId, capped)
        seen_types: set[str] = set()
        for rel in (
            "surebet/fortuna/fixtures/detail_1xn-014.json.gz",
            "surebet/fortuna/fixtures/detail_1xn-022.json",
            "surebet/fortuna/fixtures/detail_1xn-027.json",
        ):
            raw_mkts = _load_json(rel)
            if isinstance(raw_mkts, list):
                for m in raw_mkts:
                    if not isinstance(m, dict):
                        continue
                    tid = str(m.get("marketTypeId") or "")
                    if tid not in seen_types:
                        seen_types.add(tid)
                        self.fortuna_markets.append(m)
                        if len(self.fortuna_markets) >= 40:
                            break
        # Add synthetic fixture matching detail fixtureIds
        self.fortuna_fixtures.append({
            "id": "ufo:mtch:1xn-014",
            "sportId": "ufo:sprt:00",
            "categoryId": "ufo:cat:00",
            "tournamentId": "ufo:tour:00-1",
            "kind": "PREMATCH",
            "name": "Slovan Bratislava - Spartak Trnava",
            "participants": [
                {"id": "p1", "name": "Slovan Bratislava", "type": "HOME"},
                {"id": "p2", "name": "Spartak Trnava", "type": "AWAY"},
            ],
            "startDatetime": int((FIXED_NOW + 3600) * 1000),
            "status": "ACTIVE",
            "hasMarkets": True,
            "totalMarketCount": 1,
            "sportSeoName": "futbal",
            "tournamentSeoName": "nike-liga",
            "seoName": "slovan-spartak",
            "sportradarIds": [12345678],
        })

    def _load_nike(self) -> None:
        data = _load_json("surebet/bookmakers/nike/fixtures/prematch.json.gz")
        cat = data.get("catalogue") or {}
        if isinstance(cat, dict):
            self.nike_init = cat.get("init_data") or cat.get("init") or {
                "menu": {"items": [{"slug": "/futbal", "sportId": "1"}, {"slug": "/hokej", "sportId": "3"}]}
            }
            for k, v in cat.items():
                if isinstance(v, dict) and "sportEvents" in v and "bets" in v:
                    # Trim to <= 3 events and their bets for fast per-case mutation
                    evs = (v.get("sportEvents") or [])[:3]
                    eids = {str(e.get("sportEventId")) for e in evs if isinstance(e, dict)}
                    bets = [b for b in (v.get("bets") or []) if isinstance(b, dict) and str(b.get("sportEventId")) in eids][:12]
                    self.nike_lists.append({**v, "sportEvents": evs, "bets": bets, "boxes": (v.get("boxes") or [])[:3]})
        for det in (data.get("details") or [])[:4]:
            if isinstance(det, dict):
                bets = (det.get("bets") or [])[:12]
                self.nike_details.append({**det, "bets": bets})
        extra = _load_json("surebet/bookmakers/nike/fixtures/prematch-extra.json.gz")
        for row in (extra.get("fixtures") or [])[:6]:
            if isinstance(row, dict) and isinstance(row.get("event"), dict):
                self.nike_details.append({
                    "sportEvents": [row["event"]],
                    "bets": (row.get("bets") or [])[:10],
                    "_slug": row.get("slug") or "",
                })

    def _load_tipos(self) -> None:
        ev_file = _load_json("surebet/bookmakers/tipos/fixtures/event_2968621.json.gz")
        resp = ev_file.get("response") or {}
        if isinstance(resp.get("ReturnValue"), str):
            self.tipos_pb_b64.append(("Ext", resp["ReturnValue"]))
            dec = tipos_api.decode(resp, "Ext")
            if dec:
                for path, ev in tipos_api.walk((dec.get("Event") or {}).get("EventTree")):
                    self.tipos_events.append((str(path[0].get("Id") or "28"), tuple(path), self._trim_tipos_event(ev)))
        for rel in (
            "surebet/bookmakers/tipos/fixtures/events_28.json.gz",
            "surebet/bookmakers/tipos/fixtures/events_31.json.gz",
            "surebet/bookmakers/tipos/fixtures/events_5.json.gz",
            "surebet/bookmakers/tipos/fixtures/events_2.json.gz",
        ):
            rec = _load_json(rel)
            if isinstance(rec, list):
                rec = rec[0] if rec else {}
            r = rec.get("response") if isinstance(rec, dict) else None
            if isinstance(r, dict) and isinstance(r.get("ReturnValue"), str):
                self.tipos_pb_b64.append(("Events", r["ReturnValue"]))
                dec = tipos_api.decode(r, "Events")
                if dec:
                    for path, ev in list(tipos_api.walk(dec.get("EventTree")))[:2]:
                        sid = str(path[0].get("Id") or "28") if path else "28"
                        self.tipos_events.append((sid, tuple(path), self._trim_tipos_event(ev)))
        live_rec = _load_json("surebet/bookmakers/tipos/fixtures/live_1.json.gz")
        lv_resp = (live_rec.get("response") or {}).get("ReturnValue") if isinstance(live_rec, dict) else None
        if isinstance(lv_resp, list):
            for sp in lv_resp[:3]:
                if isinstance(sp, dict):
                    sid = str(sp.get("ID") or "28")
                    for ev in (sp.get("Events") or [])[:2]:
                        if isinstance(ev, dict):
                            self.tipos_live.append((sid, self._trim_tipos_event(ev)))

    @staticmethod
    def _trim_tipos_event(ev: dict[str, Any], max_groups: int = 2, max_games: int = 4) -> dict[str, Any]:
        out = dict(ev)
        groups = []
        for g in (ev.get("GameGroups") or [])[:max_groups]:
            if isinstance(g, dict):
                g2 = dict(g)
                g2["Games"] = [dict(gm) for gm in (g.get("Games") or [])[:max_games] if isinstance(gm, dict)]
                groups.append(g2)
        out["GameGroups"] = groups
        return out

    def _load_synottip(self) -> None:
        for rel in (
            "surebet/bookmakers/synottip/fixtures/prematch_ext_3925289.json.gz",
            "surebet/bookmakers/synottip/fixtures/probe_ext_3906268.json.gz",
            "surebet/bookmakers/synottip/fixtures/probe_ext_3966550.json.gz",
        ):
            rec = _load_json(rel)
            resp = rec.get("response") if isinstance(rec, dict) else None
            if isinstance(resp, dict) and isinstance(resp.get("ReturnValue"), str):
                self.synottip_pb_b64.append(("Ext", resp["ReturnValue"]))
                dec = tipos_api.decode(resp, "Ext")
                if dec:
                    for path, ev in tipos_api.walk((dec.get("Event") or {}).get("EventTree")):
                        sport_name = str(path[0].get("Name") or "Futbal") if path else "Futbal"
                        self.synottip_events.append((sport_name, tuple(path), self._trim_tipos_event(ev)))

    def _load_stake(self) -> None:
        raw = _load_json("surebet/bookmakers/stake/fixtures/prematch.json")
        for it in (raw.get("items") or [])[:10]:
            if isinstance(it, dict):
                self.stake_items.append(it)

    def _load_tipsport(self) -> None:
        for rel in (
            "surebet/bookmakers/tipsport/fixtures/replay/detail_control_8485447.trim.json",
            "surebet/bookmakers/tipsport/fixtures/replay/synthetic_detail_other_fixture.json",
        ):
            rec = _load_json(rel)
            body = rec.get("body") if isinstance(rec, dict) and "body" in rec else rec
            if isinstance(body, dict) and isinstance(body.get("match"), dict):
                # Keep a compact copy with first 6 tables for fast mutation
                m = dict(body["match"])
                if isinstance(m.get("eventTables"), list):
                    m["eventTables"] = m["eventTables"][:6]
                self.tipsport_details.append({**body, "match": m})
        for rel in (
            "surebet/bookmakers/tipsport/fixtures/replay/offer_default_competition3108.trim.json",
            "surebet/bookmakers/tipsport/fixtures/replay/offer_view_asian_total_25.trim.json",
            "surebet/bookmakers/tipsport/fixtures/replay/synthetic_v3_offer_shape.json",
        ):
            rec = _load_json(rel)
            body = rec.get("body") if isinstance(rec, dict) and "body" in rec else rec
            if isinstance(body, dict):
                self.tipsport_offers.append(body)

    def _load_monacobet(self) -> None:
        self.monacobet_labels = _load_json("surebet/bookmakers/monacobet/fixtures/labels.json")
        for rel in (
            "surebet/bookmakers/monacobet/fixtures/detail.json",
            "surebet/bookmakers/monacobet/fixtures/overview.json",
            "surebet/bookmakers/monacobet/fixtures/indoor.json",
        ):
            raw = _load_json(rel)
            rows = raw if isinstance(raw, list) else [raw]
            for r in rows[:4]:
                if isinstance(r, dict):
                    # Keep up to 16 betMap entries (always including key markets 1,2,3,227,228,53877,53878 if present)
                    bm = r.get("betMap")
                    if isinstance(bm, dict) and len(bm) > 16:
                        keep = [k for k in ("1", "2", "3", "7", "8", "9", "227", "228", "264", "265", "272", "273", "53877", "53878") if k in bm]
                        for k in bm:
                            if len(keep) >= 16:
                                break
                            if k not in keep:
                                keep.append(k)
                        r = {**r, "betMap": {k: bm[k] for k in keep}}
                    self.monacobet_rows.append(r)


_CORPUS = Corpus()


# ---------------------------------------------------------------------------
# Bookmaker 1: Fortuna
# ---------------------------------------------------------------------------

def _synthetic_fortuna_case(rng: random.Random) -> tuple[dict[str, Any], list[dict[str, Any]], str | None]:
    """Synthetic boundary Fortuna fixture + markets covering all classification shapes."""
    fx_id = "ufo:mtch:fuzz-1"
    fx = {
        "id": fx_id,
        "sportId": rng.choice(("ufo:sprt:00", "ufo:sprt:0w", "ufo:sprt:0i", "ufo:sprt:0x", "ufo:sprt:0m", "ufo:sprt:0y", "ufo:sprt:02")),
        "tournamentId": "ufo:tour:fuzz",
        "kind": "PREMATCH",
        "name": "Home FC - Away FC",
        "participants": [
            {"id": "h1", "name": "Home FC", "type": "HOME"},
            {"id": "a1", "name": "Away FC", "type": "AWAY"},
        ],
        "startDatetime": int((FIXED_NOW + 7200) * 1000),
        "status": "ACTIVE",
        "hasMarkets": True,
        "sportradarIds": [987654],
    }
    kind = rng.randrange(10)
    if kind == 0:
        # Over/Under with huge / negative / NaN line & odds
        line_str = rng.choice(("2.5", "-2.5", "0.0", "9" * 400 + ".5", "1,5", "NaN"))
        mkts = [{
            "id": "m1", "fixtureId": fx_id, "marketTypeId": "ufo:mtyp:00-0u",
            "syntheticGroupKey": "total_goals_/_asian_total_goals",
            "name": f"Počet gólov {line_str}",
            "outcomes": [
                {"id": "o1", "name": f"Viac ako {line_str}", "odds": rng.choice(ADVERSARIAL_ODDS), "displayType": "OPEN"},
                {"id": "o2", "name": f"Menej ako {line_str}", "odds": rng.choice(ADVERSARIAL_ODDS), "displayType": "OPEN"},
            ],
        }]
    elif kind == 1:
        # Handicap sign-attack (both positive, both negative, non-mirroring, huge digits)
        h1 = rng.choice(("+1.5", "-1.5", "+0.0", "-0.0", "+" + "9" * 400 + ".5"))
        h2 = rng.choice(("+1.5", "-1.5", "+2.5", "-" + "9" * 400 + ".5"))
        mkts = [{
            "id": "m2", "fixtureId": fx_id, "marketTypeId": "ufo:mtyp:00-2h",
            "syntheticGroupKey": "1st_half_handicap",
            "name": f"1. polčas: handicap {h1}",
            "outcomes": [
                {"id": "o1", "name": f"1 ({h1})", "odds": 1.9, "displayType": "OPEN"},
                {"id": "o2", "name": f"2 ({h2})", "odds": 1.9, "displayType": "OPEN"},
            ],
        }]
    elif kind == 2:
        # Euro handicap with huge integer strings (>4300 digits!)
        a = rng.choice(("0", "1", "9" * 4500))
        b = rng.choice(("1", "2", "9" * 4500))
        mkts = [{
            "id": "m3", "fixtureId": fx_id, "marketTypeId": "ufo:mtyp:00-61",
            "marketTypeName": f"Handicap v zápase {a}:{b}",
            "name": f"Handicap v zápase {a}:{b}",
            "outcomes": [
                {"id": "o1", "name": "1", "odds": 2.1, "displayType": "OPEN"},
                {"id": "o2", "name": "0", "odds": 3.4, "displayType": "OPEN"},
                {"id": "o3", "name": "2", "odds": 3.2, "displayType": "OPEN"},
            ],
        }]
    elif kind == 3:
        # Interval multigoals / winning margin (reversed bounds "5-2", >4300 digits)
        label1 = rng.choice(("5-2", "10-1", "9" * 4500, "0-0", "Bez gólu", "1.tím o " + "9" * 4500))
        tid = "ufo:mtyp:00-09" if "tím" in label1 else "ufo:mtyp:00-24"
        grp = "winning_margin" if tid == "ufo:mtyp:00-09" else "multigoals"
        mkts = [{
            "id": "m4", "fixtureId": fx_id, "marketTypeId": tid,
            "syntheticGroupKey": grp, "name": "Interval",
            "outcomes": [
                {"id": "o1", "name": label1, "odds": 2.5, "displayType": "OPEN"},
                {"id": "o2", "name": "1-3", "odds": 1.8, "displayType": "OPEN"},
            ],
        }]
    elif kind == 4:
        # Combo with huge / infinite line ("9"*400 + ".5")
        lstr = rng.choice(("2.5", "2.0", "9" * 400 + ".5", "0.5"))
        mkts = [{
            "id": "m5", "fixtureId": fx_id, "marketTypeId": "ufo:mtyp:00-1l",
            "syntheticGroupKey": "match_result/total_goals",
            "name": f"Výsledok/góly {lstr}",
            "outcomes": [
                {"id": "o1", "name": f"1/+ {lstr}", "odds": 2.5, "displayType": "OPEN"},
                {"id": "o2", "name": f"1/- {lstr}", "odds": 4.0, "displayType": "OPEN"},
            ],
        }]
    elif kind == 5:
        # Duplicate outcome IDs and duplicate market IDs
        mkts = [
            {
                "id": "mdup", "fixtureId": fx_id, "marketTypeId": "ufo:mtyp:00-00",
                "syntheticGroupKey": "match", "name": "Výsledok zápasu",
                "outcomes": [
                    {"id": "same_oid", "name": "1", "odds": 2.1, "displayType": "OPEN"},
                    {"id": "same_oid", "name": "0", "odds": 3.2, "displayType": "OPEN"},
                    {"id": "o3", "name": "2", "odds": 3.5, "displayType": "OPEN"},
                ],
            },
            {
                "id": "mdup", "fixtureId": fx_id, "marketTypeId": "ufo:mtyp:00-00",
                "syntheticGroupKey": "match", "name": "Výsledok zápasu",
                "outcomes": [
                    {"id": "o1", "name": "1", "odds": 2.1, "displayType": "OPEN"},
                    {"id": "o2", "name": "0", "odds": 3.2, "displayType": "OPEN"},
                    {"id": "o3", "name": "2", "odds": 3.5, "displayType": "OPEN"},
                ],
            },
        ]
    elif kind == 6:
        # Deeply nested specifiers / extra (ValuePool recursion attack)
        mkts = [{
            "id": "mdeep", "fixtureId": fx_id, "marketTypeId": "ufo:mtyp:00-00",
            "name": "Výsledok zápasu",
            "specifiers": make_deep_nested(1150),
            "unknown_nested": make_deep_nested(1150, as_list=True),
            "outcomes": [
                {"id": "o1", "name": "1", "odds": rng.choice((2.0, 10**400)), "displayType": "OPEN",
                 "specifiers": make_deep_nested(1150)},
            ],
        }]
    elif kind == 7:
        # Corrupted sportradarIds and extreme startDatetime
        fx["sportradarIds"] = rng.choice(([None], [""], [True], [{"bad": 1}], [0], [10**400]))
        fx["startDatetime"] = rng.choice((10**400, -(10**400), True, float("nan"), float("inf")))
        mkts = []
    elif kind == 8:
        # Inverted handicap sign attack (both negative or both positive) -> MUST stay unclassified
        sgn = rng.choice(("-", "+"))
        mkts = [{
            "id": "mhcp_inv", "fixtureId": fx_id, "marketTypeId": "ufo:mtyp:00-0b",
            "syntheticGroupKey": "handicap_/_asian_handicap",
            "name": f"Handicap {sgn}1.5",
            "outcomes": [
                {"id": "o1", "name": f"Home FC ({sgn}1.5)", "odds": 2.0, "displayType": "OPEN"},
                {"id": "o2", "name": f"Away FC ({sgn}1.5)", "odds": 1.9, "displayType": "OPEN"},
            ],
        }]
        return fx, mkts, "check_hcp_unclassified"
    else:
        # Team handicap sign preservation check (valid mirror)
        fx["sportId"] = "ufo:sprt:00"
        mkts = [{
            "id": "mhcp_valid", "fixtureId": fx_id, "marketTypeId": "ufo:mtyp:00-0b",
            "syntheticGroupKey": "handicap_/_asian_handicap",
            "name": "Handicap -1.5",
            "outcomes": [
                {"id": "o1", "name": "Home FC (-1.5)", "odds": 2.35, "displayType": "OPEN"},
                {"id": "o2", "name": "Away FC (+1.5)", "odds": 1.65, "displayType": "OPEN"},
            ],
        }]
        return fx, mkts, "check_hcp_-1.5"
    return fx, mkts, None


def fuzz_fortuna_case(rng: random.Random, idx: int) -> list[str]:
    errs: list[str] = []
    oracle: str | None = None
    if idx % 3 == 0:
        fx_raw, mkts_raw, oracle = _synthetic_fortuna_case(rng)
    else:
        fx_raw = copy.deepcopy(rng.choice(_CORPUS.fortuna_fixtures))
        sample_m = [copy.deepcopy(rng.choice(_CORPUS.fortuna_markets)) for _ in range(rng.randint(1, 3))]
        fid = fx_raw.get("id")
        if isinstance(fid, str):
            for m in sample_m:
                m["fixtureId"] = fid
        mkts_raw = sample_m
        if rng.random() < 0.85:
            fx_raw = mutate_tree(rng, fx_raw, max_ops=3, allow_deep=(idx % 25 == 0))
        if rng.random() < 0.85:
            mkts_raw = mutate_tree(rng, mkts_raw, max_ops=4, allow_deep=(idx % 25 == 0))

    snap_fx = _safe_snapshot(fx_raw)
    snap_mkts = _safe_snapshot(mkts_raw)
    try:
        issues = fortuna_parse.Issues()
        parsed_fx = fortuna_parse.parse_fixture(fx_raw, "rest", FIXED_NOW, issues)
        parsed_mkts, _m_issues = fortuna_parse.parse_markets(
            mkts_raw, "rest", "detail", FIXED_NOW, fixture_id=parsed_fx.id if parsed_fx else None
        )
        # Also test standalone helpers
        if idx % 10 == 0:
            fortuna_parse.parse_odds(rng.choice(ADVERSARIAL_ODDS))
            fortuna_parse.number(rng.choice(UNICODE_STRINGS))
            fortuna_parse.parse_sport(fx_raw)
            fortuna_parse.parse_tournament(fx_raw)

        if parsed_fx is not None:
            for pm in parsed_mkts:
                for po in pm.outcomes:
                    if po.odds is not None and not valid_price(po.odds):
                        errs.append(f"fortuna.parse emitted invalid outcome odds={po.odds!r}")
            contract_fx = fortuna_mapping.fixture(
                parsed_fx, "League", parsed_mkts, live=False, confirmed_at=FIXED_NOW, max_age=300.0
            )
            errs.extend(check_fixture_invariants(contract_fx, ctx="fortuna.mapping", bookmaker="FortunaSK"))
            if oracle == "check_hcp_-1.5":
                hcp_m = next((m for m in contract_fx.markets if m.id == "mhcp_valid"), None)
                if hcp_m is None or hcp_m.semantics is None or hcp_m.semantics.line != -1.5:
                    errs.append(f"fortuna handicap sign oracle failed: got {hcp_m.semantics if hcp_m else None}")
            elif oracle == "check_hcp_unclassified":
                hcp_m = next((m for m in contract_fx.markets if m.id == "mhcp_inv"), None)
                if hcp_m is None or hcp_m.semantics is not None:
                    errs.append(f"fortuna inverted handicap misclassified: got {hcp_m.semantics if hcp_m else None}")
            # Also exercise review_evidence and normalize/build_event
            fortuna_mapping.review_evidence([(parsed_fx, "League", parsed_mkts)], limit=10)
            fortuna_normalize.normalize(parsed_fx, parsed_mkts)
            fortuna_normalize.build_event(parsed_fx, "League", parsed_mkts, lambda _m: FIXED_NOW, False)
    except Exception as exc:
        errs.append(f"fortuna unhandled {type(exc).__name__}: {exc}")

    if _safe_snapshot(fx_raw) != snap_fx or _safe_snapshot(mkts_raw) != snap_mkts:
        errs.append("fortuna silently mutated input fixture")
    return errs


# ---------------------------------------------------------------------------
# Bookmaker 2: Niké
# ---------------------------------------------------------------------------

def _synthetic_nike_case(rng: random.Random) -> tuple[dict[str, Any], list[dict[str, Any]], str, str | None]:
    eid = "nike-fuzz-1"
    ev = {
        "sportEventId": eid,
        "sportId": "1",
        "matchTemplate": "H2H",
        "participants": ["Slovan", "Trnava"],
        "tournamentName": "Liga",
        "tournamentId": "100",
        "expiration": "2026-12-14T18:00:00Z",
        "isLive": False,
        "betCount": 2,
    }
    kind = rng.randrange(8)
    if kind == 0:
        # Handicap sign-preservation oracle (valid -1.5)
        bets = [{
            "betId": "b_hcp", "sportEventId": eid, "marketId": 458,
            "bettingState": "RUNNING", "header": "Handicap",
            "betParams": ["-1.5"],
            "selectionGrid": [[
                {"type": "selection", "tip": "49", "name": "Slovan -1.5", "odds": 2.4, "enabled": True, "locked": False},
                {"type": "selection", "tip": "50", "name": "Trnava +1.5", "odds": 1.6, "enabled": True, "locked": False},
            ]],
        }]
        return ev, bets, "/futbal", "check_hcp_-1.5"
    if kind == 1:
        # Adversarial betParams (NaN/Inf/10**400/bool/non-list/negative totals)
        bets = [{
            "betId": "b_param", "sportEventId": eid, "marketId": rng.choice((3675, 458)),
            "bettingState": "RUNNING", "header": "Počet gólov",
            "betParams": rng.choice(([True], [10**400], [float("nan")], [float("inf")], [-2.5], 123, True, [{}])),
            "selectionGrid": [[
                {"type": "selection", "tip": "49", "name": "menej ako 2.5", "odds": rng.choice(ADVERSARIAL_ODDS), "enabled": True, "locked": False},
                {"type": "selection", "tip": "50", "name": "viac ako 2.5", "odds": rng.choice(ADVERSARIAL_ODDS), "enabled": True, "locked": False},
            ]],
        }]
    elif kind == 2:
        # Empty betId, duplicate betId, or "/double" collision
        bets = [
            {
                "betId": "", "sportEventId": eid, "marketId": 361, "bettingState": "RUNNING",
                "selectionGrid": [[{"type": "selection", "tip": "49", "name": "Slovan", "odds": 2.0, "enabled": True, "locked": False}]],
            },
            {
                "betId": "b1", "sportEventId": eid, "marketId": 361, "bettingState": "RUNNING",
                "selectionGrid": [[{"type": "selection", "tip": "", "name": "Slovan", "odds": 2.0, "enabled": True, "locked": False}]],
            },
            {
                "betId": "b1", "sportEventId": eid, "marketId": 361, "bettingState": "RUNNING",
                "selectionGrid": [[{"type": "selection", "tip": "50", "name": "Trnava", "odds": 2.0, "enabled": True, "locked": False}]],
            },
        ]
    elif kind == 3:
        # Non-dict bet in bets list (hits _unassigned_participants) + participants=None
        ev["participants"] = rng.choice((None, 123, True, [None, {"sk": "A"}]))
        bets = [None, 123, "bad", {"betId": "ok1", "sportEventId": eid, "marketId": 122, "selectionGrid": []}]
    elif kind == 4:
        # Double-chance + /double collision with explicit betId "b1/double"
        bets = [
            {
                "betId": "b1", "sportEventId": eid, "marketId": 361, "bettingState": "RUNNING",
                "selectionGrid": [[
                    {"type": "selection", "tip": "49", "name": "Slovan", "odds": 2.1, "enabled": True, "locked": False},
                    {"type": "selection", "tip": "88", "name": "remíza", "odds": 3.2, "enabled": True, "locked": False},
                    {"type": "selection", "tip": "50", "name": "Trnava", "odds": 3.4, "enabled": True, "locked": False},
                    {"type": "selection", "tip": "52", "name": "1X", "odds": 1.3, "enabled": True, "locked": False},
                    {"type": "selection", "tip": "51", "name": "12", "odds": 1.25, "enabled": True, "locked": False},
                    {"type": "selection", "tip": "53", "name": "X2", "odds": 1.7, "enabled": True, "locked": False},
                ]],
            },
            {
                "betId": "b1/double", "sportEventId": eid, "marketId": 122, "bettingState": "RUNNING",
                "selectionGrid": [[
                    {"type": "selection", "tip": "49", "name": "áno", "odds": 1.8, "enabled": True, "locked": False},
                    {"type": "selection", "tip": "50", "name": "nie", "odds": 2.0, "enabled": True, "locked": False},
                ]],
            },
        ]
    elif kind == 5:
        # Malformed event IDs / timestamps
        ev["sportEventId"] = rng.choice(ADVERSARIAL_IDS)
        ev["sportId"] = rng.choice(ADVERSARIAL_IDS)
        ev["expiration"] = rng.choice(ADVERSARIAL_TIMESTAMPS)
        bets = []
    elif kind == 6:
        # Trailing huge digits in selection name ("menej ako " + "9"*400)
        huge = "9" * 400 + ".5"
        bets = [{
            "betId": "b_huge", "sportEventId": eid, "marketId": 3675, "bettingState": "RUNNING",
            "betParams": [huge],
            "selectionGrid": [[
                {"type": "selection", "tip": "49", "name": f"menej ako {huge}", "odds": 1.9, "enabled": True, "locked": False},
                {"type": "selection", "tip": "50", "name": f"viac ako {huge}", "odds": 1.9, "enabled": True, "locked": False},
            ]],
        }]
    else:
        # Inverted handicap sign attack (both negative) -> MUST stay unclassified
        bets = [{
            "betId": "b_hcp_inv", "sportEventId": eid, "marketId": 458, "bettingState": "RUNNING",
            "betParams": ["-1.5"],
            "selectionGrid": [[
                {"type": "selection", "tip": "49", "name": "Slovan -1.5", "odds": 2.4, "enabled": True, "locked": False},
                {"type": "selection", "tip": "50", "name": "Trnava -1.5", "odds": 1.6, "enabled": True, "locked": False},
            ]],
        }]
        return ev, bets, "/futbal", "check_hcp_unclassified"
    return ev, bets, "/futbal", None


def fuzz_nike_case(rng: random.Random, idx: int) -> list[str]:
    errs: list[str] = []
    mode = idx % 4
    if mode in (0, 1):
        # Direct mapping fuzz
        oracle = None
        if mode == 0:
            ev, bets, slug, oracle = _synthetic_nike_case(rng)
        else:
            det = copy.deepcopy(rng.choice(_CORPUS.nike_details))
            ev = copy.deepcopy((det.get("sportEvents") or [{}])[0])
            bets = copy.deepcopy(det.get("bets") or [])
            slug = str(det.get("_slug") or "/futbal")
            if rng.random() < 0.85:
                ev = mutate_tree(rng, ev, max_ops=3, allow_deep=False)
            if rng.random() < 0.85:
                bets = mutate_tree(rng, bets, max_ops=4, allow_deep=False)
        snap_ev = _safe_snapshot(ev)
        snap_bets = _safe_snapshot(bets)
        try:
            fx = nike_mapping.prematch_fixture(ev, bets, FIXED_NOW, slug, complete=True)
            errs.extend(check_fixture_invariants(fx, ctx="nike.mapping", bookmaker="NikeSK"))
            if oracle == "check_hcp_-1.5":
                hm = next((m for m in fx.markets if m.id == "b_hcp"), None)
                if hm is None or hm.semantics is None or hm.semantics.line != -1.5:
                    errs.append(f"nike handicap sign oracle failed: {hm.semantics if hm else None}")
            elif oracle == "check_hcp_unclassified":
                hm = next((m for m in fx.markets if m.id == "b_hcp_inv"), None)
                if hm is None or hm.semantics is not None:
                    errs.append(f"nike inverted handicap misclassified: {hm.semantics if hm else None}")
            # Also exercise merge_catalogue, merge_markets, merge_incomplete, market_review_evidence
            nike_mapping.merge_catalogue(fx.markets, fx.markets)
            nike_mapping.merge_markets(fx.markets, fx.markets)
            nike_mapping.merge_incomplete(fx, fx)
            nike_mapping.market_review_evidence([fx], limit=10)
        except ContractError:
            pass
        except Exception as exc:
            errs.append(f"nike.mapping unhandled {type(exc).__name__}: {exc}")
        if _safe_snapshot(ev) != snap_ev or _safe_snapshot(bets) != snap_bets:
            errs.append("nike.mapping silently mutated input")
    elif mode == 2:
        # CDP CaptureSource fuzz (list + detail + init-data)
        src = nike_cdp.CaptureSource(clock=lambda: FIXED_NOW)
        choice = rng.randrange(3)
        if choice == 0 and _CORPUS.nike_lists:
            payload = copy.deepcopy(rng.choice(_CORPUS.nike_lists))
            if rng.random() < 0.85:
                payload = mutate_tree(rng, payload, max_ops=4, allow_deep=False)
            url = "https://www.nike.sk/api-gw/nikeone/v1/boxes/search/portal?menu=%2Ffutbal&date=2026-12-14&pass=1&chains=1&page=0&end=done"
        elif choice == 1:
            payload = copy.deepcopy(rng.choice(_CORPUS.nike_details))
            eid = str(((payload.get("sportEvents") or [{}])[0] if isinstance(payload.get("sportEvents"), list) and payload.get("sportEvents") else {}).get("sportEventId", "1"))
            if rng.random() < 0.85:
                payload = mutate_tree(rng, payload, max_ops=4, allow_deep=False)
            url = f"https://www.nike.sk/api-gw/nikeone/v1/boxes/extended/sport-event-id?sportEventId={eid}"
        else:
            payload = copy.deepcopy(_CORPUS.nike_init)
            if rng.random() < 0.85:
                payload = mutate_tree(rng, payload, max_ops=3, allow_deep=False)
            url = "https://www.nike.sk/api-gw/nikeone/v1/init-data/portal"
        cap_at = FIXED_NOW if rng.random() < 0.75 else rng.choice(ADVERSARIAL_TIMESTAMPS)
        item = {"url": url, "host": "www.nike.sk", "body": None, "data": payload, "captured_at": cap_at, "via": ""}
        snap_item = _safe_snapshot(item)
        try:
            src.accept(item)
            for batch in src.collect():
                errs.extend(check_batch_invariants(batch, ctx="nike.cdp"))
        except Exception as exc:
            errs.append(f"nike.cdp unhandled {type(exc).__name__}: {exc}")
        if _safe_snapshot(item) != snap_item:
            errs.append("nike.cdp silently mutated input")
    else:
        # nike.prematch._ingest fuzz
        page = copy.deepcopy(rng.choice(_CORPUS.nike_lists)) if _CORPUS.nike_lists else {"boxes": [], "bets": [], "sportEvents": []}
        page = mutate_tree(rng, page, max_ops=4, allow_deep=False)
        snap_page = _safe_snapshot(page)
        try:
            events: dict[str, Any] = {}
            gaps: list[str] = []
            if isinstance(page, dict):
                nike_prematch._ingest(page, events, gaps, "/futbal", FIXED_NOW)
        except Exception as exc:
            errs.append(f"nike.prematch._ingest unhandled {type(exc).__name__}: {exc}")
        if _safe_snapshot(page) != snap_page:
            errs.append("nike.prematch._ingest silently mutated input")
    return errs


# ---------------------------------------------------------------------------
# Bookmaker 3: Tipos
# ---------------------------------------------------------------------------

def _synthetic_tipos_event(rng: random.Random) -> tuple[str, tuple[dict[str, Any], ...], dict[str, Any], str | None]:
    path = ({"Id": "28", "Name": "Futbal"}, {"Id": "100", "Name": "Slovensko"}, {"Id": "200", "Name": "Liga"})
    ev: dict[str, Any] = {
        "Id": 2968621,
        "Name": "Slovan - Trnava",
        "Date": {"Value": int((FIXED_NOW + 3600) * 1000)},
        "DetailCount": 1,
        "StatisticsExternalId": "555111",
        "GameGroups": [],
    }
    kind = rng.randrange(10)
    if kind == 0:
        # Valid handicap oracle (-1.5)
        ev["GameGroups"] = [{"ID": 1, "Name": "Main", "Games": [{
            "ID": "24", "Name": "Handicap", "Details": [{
                "ID": 9001, "OddsList": [
                    {"TipID": "t1", "Name": "Tím 1 (-1.5)", "Rate": 2.35, "State": 2},
                    {"TipID": "t2", "Name": "Tím 2 (+1.5)", "Rate": 1.62, "State": 2},
                ],
            }],
        }]}]
        return "28", path, ev, "check_hcp_-1.5"
    if kind == 1:
        # Inf / NaN / 1.0004 / 10**400 Rate in OddsList
        ev["GameGroups"] = [{"ID": 1, "Name": "Main", "Games": [{
            "ID": "19d1", "Name": "Zápas", "Details": [{
                "ID": 9002, "OddsList": [
                    {"TipID": "t1", "Name": "1", "Rate": rng.choice(ADVERSARIAL_ODDS), "State": 2},
                    {"TipID": "t2", "Name": "X", "Rate": rng.choice(ADVERSARIAL_ODDS), "State": 2},
                    {"TipID": "t3", "Name": "2", "Rate": rng.choice(ADVERSARIAL_ODDS), "State": 2},
                ],
            }],
        }]}]
    elif kind == 2:
        # Huge / negative / Inf totals line
        lstr = rng.choice(("-2.5", "0.0", "9" * 400 + ".5", "2.5"))
        ev["GameGroups"] = [{"ID": 1, "Name": "Main", "Games": [{
            "ID": "25", "Name": "Celkový počet gólov", "Details": [{
                "ID": 9003, "OddsList": [
                    {"TipID": "t1", "Name": f"Pod ({lstr})", "Rate": 1.9, "State": 2},
                    {"TipID": "t2", "Name": f"Nad ({lstr})", "Rate": 1.9, "State": 2},
                ],
            }],
        }]}]
    elif kind == 3:
        # Euro handicap >4300 digits
        a, b = rng.choice(("0", "9" * 4500)), rng.choice(("1", "9" * 4500))
        ev["GameGroups"] = [{"ID": 1, "Name": "Main", "Games": [{
            "ID": "22", "Name": f"Handicap {a}:{b}", "Details": [{
                "ID": 9004, "OddsList": [
                    {"TipID": "t1", "Name": f"Tím 1 ({a}:{b})", "Rate": 2.0, "State": 2},
                    {"TipID": "t2", "Name": f"X ({a}:{b})", "Rate": 3.5, "State": 2},
                    {"TipID": "t3", "Name": f"Tím 2 ({a}:{b})", "Rate": 3.5, "State": 2},
                ],
            }],
        }]}]
    elif kind == 4:
        # Reversed / huge interval bounds
        lbl = rng.choice(("5-2", "10-1", "9" * 4500, "9" * 4500 + "+"))
        ev["GameGroups"] = [{"ID": 1, "Name": "Main", "Games": [{
            "ID": "32", "Name": "Rozpätie gólov", "Details": [{
                "ID": 9005, "OddsList": [
                    {"TipID": "t1", "Name": lbl, "Rate": 2.5, "State": 2},
                ],
            }],
        }]}]
    elif kind == 5:
        # Duplicate / empty / None / unhashable IDs in Detail & OddsList
        ev["GameGroups"] = [{"ID": 1, "Name": "Main", "Games": [{
            "ID": "19d1", "Name": "Zápas", "Details": [
                {"ID": rng.choice(ADVERSARIAL_IDS), "OddsList": [
                    {"TipID": rng.choice(ADVERSARIAL_IDS), "Name": "1", "Rate": 2.1, "State": 2},
                    {"TipID": "dup", "Name": "X", "Rate": 3.1, "State": 2},
                    {"TipID": "dup", "Name": "2", "Rate": 3.2, "State": 2},
                ]},
            ],
        }]}]
    elif kind == 6:
        # Date & Id type confusion (bool True, string, 10**400, None)
        ev["Date"] = rng.choice(ADVERSARIAL_TIMESTAMPS)
        ev["Id"] = rng.choice(ADVERSARIAL_IDS)
        ev["DetailCount"] = rng.choice(WRONG_TYPE_VALUES)
    elif kind == 7:
        # Non-iterable / non-Mapping GameGroups / Games / Details / OddsList
        ev["GameGroups"] = rng.choice((123, True, [None, 123, {"Games": 456}, {"Games": [{"Details": "bad"}]}]))
    else:
        # Combo with huge / negative line
        lstr = rng.choice(("-1.5", "9" * 400 + ".5", "2.5"))
        ev["GameGroups"] = [{"ID": 1, "Name": "Main", "Games": [{
            "ID": "44", "Name": "1x2 a celkový počet gólov", "Details": [{
                "ID": 9006, "OddsList": [
                    {"TipID": "t1", "Name": f"Tím 1 a nad ({lstr})", "Rate": 2.5, "State": 2},
                    {"TipID": "t2", "Name": f"Tím 1 a pod ({lstr})", "Rate": 3.5, "State": 2},
                ],
            }],
        }]}]
    return "28", path, ev, None


def fuzz_tipos_case(rng: random.Random, idx: int) -> list[str]:
    errs: list[str] = []
    mode = idx % 4
    if mode == 0:
        # Protobuf decoder + walk + available + game_ids fuzz
        msg_name, sample_b64 = rng.choice(_CORPUS.tipos_pb_b64)
        bad_b64 = make_adversarial_protobuf(rng, sample_b64)
        envelope = {"ReturnValue": bad_b64}
        try:
            decoded = tipos_api.decode(envelope, msg_name)
            if decoded is not None:
                tree = decoded.get("EventTree") if msg_name == "Events" else (
                    decoded.get("Event").get("EventTree") if isinstance(decoded.get("Event"), Mapping) else None
                )
                for path, ev in tipos_api.walk(tree):
                    try:
                        fx = tipos_mapping.prematch(
                            str(path[0].get("Id") or "28") if path and isinstance(path[0], Mapping) else "28",
                            path, ev, confirmed_at=FIXED_NOW, max_age=300.0, observed_at=FIXED_NOW,
                        )
                        errs.extend(check_fixture_invariants(fx, ctx="tipos.pb->prematch", bookmaker="Tipos"))
                    except ContractError:
                        pass
                if msg_name == "Events":
                    tipos_api.available(decoded)
                    tipos_api.game_ids(decoded)
        except tipos_api.ApiError:
            pass
        except Exception as exc:
            errs.append(f"tipos.api/pb unhandled {type(exc).__name__}: {exc}")
    elif mode in (1, 2):
        # Prematch mapping fuzz (synthetic + real mutated)
        oracle = None
        if mode == 1:
            sid, path, ev, oracle = _synthetic_tipos_event(rng)
        else:
            sid, path_t, ev_t = rng.choice(_CORPUS.tipos_events)
            path = copy.deepcopy(path_t)
            ev = copy.deepcopy(ev_t)
            if rng.random() < 0.85:
                ev = mutate_tree(rng, ev, max_ops=4, allow_deep=False)
        snap_ev = _safe_snapshot(ev)
        try:
            fx = tipos_mapping.prematch(sid, path, ev, confirmed_at=FIXED_NOW, max_age=300.0, observed_at=FIXED_NOW)
            errs.extend(check_fixture_invariants(fx, ctx="tipos.prematch", bookmaker="Tipos"))
            if oracle == "check_hcp_-1.5":
                hm = next((m for m in fx.markets if m.id == "9001"), None)
                if hm is None or hm.semantics is None or hm.semantics.line != -1.5:
                    errs.append(f"tipos handicap sign oracle failed: {hm.semantics if hm else None}")
            tipos_mapping.collect_review_evidence([fx], max_groups=10)
        except ContractError:
            pass
        except Exception as exc:
            errs.append(f"tipos.prematch unhandled {type(exc).__name__}: {exc}")
        if _safe_snapshot(ev) != snap_ev:
            errs.append("tipos.prematch silently mutated input")
    else:
        # Live mapping fuzz
        sid, ev_t = rng.choice(_CORPUS.tipos_live) if _CORPUS.tipos_live else ("28", {"ID": 1, "Name": "A - B", "GameGroups": []})
        ev = copy.deepcopy(ev_t)
        ev = mutate_tree(rng, ev, max_ops=4, allow_deep=False)
        snap_ev = _safe_snapshot(ev)
        try:
            fx = tipos_mapping.live(sid, ev, confirmed_at=FIXED_NOW, max_age=60.0, observed_at=FIXED_NOW, detail=bool(idx % 2))
            errs.extend(check_fixture_invariants(fx, ctx="tipos.live", bookmaker="Tipos"))
        except ContractError:
            pass
        except Exception as exc:
            errs.append(f"tipos.live unhandled {type(exc).__name__}: {exc}")
        if _safe_snapshot(ev) != snap_ev:
            errs.append("tipos.live silently mutated input")
    return errs


# ---------------------------------------------------------------------------
# Bookmaker 4: SYNOTtip
# ---------------------------------------------------------------------------

def _synthetic_synottip_event(rng: random.Random) -> tuple[str, tuple[dict[str, Any], ...], dict[str, Any], str | None]:
    path = ({"Id": "28", "Name": "Futbal"}, {"Id": "100", "Name": "SK"}, {"Id": "200", "Name": "Liga"})
    ev: dict[str, Any] = {
        "Id": 3925289,
        "Name": "Slovan - Trnava",
        "Date": {"Value": int((FIXED_NOW + 3600) * 1000)},
        "DetailCount": 1,
        "StatisticsExternalId": "888222",
        "GameGroups": [],
    }
    kind = rng.randrange(8)
    if kind == 0:
        # Valid handicap oracle (-1.5)
        ev["GameGroups"] = [{"ID": 1, "Name": "Main", "Games": [{
            "ID": "24", "Name": "Handicap", "Details": [{
                "ID": 8001, "OddsList": [
                    {"TipID": "s1", "Name": "Tím 1 (-1.5)", "Rate": 2.25},
                    {"TipID": "s2", "Name": "Tím 2 (+1.5)", "Rate": 1.68},
                ],
            }],
        }]}]
        return "Futbal", path, ev, "check_hcp_-1.5"
    if kind == 1:
        # Inf / NaN / 1.0004 / 10**400 Rate
        ev["GameGroups"] = [{"ID": 1, "Name": "Main", "Games": [{
            "ID": "19d1", "Name": "Zápas", "Details": [{
                "ID": 8002, "OddsList": [
                    {"TipID": "s1", "Name": "1", "Rate": rng.choice(ADVERSARIAL_ODDS)},
                    {"TipID": "s2", "Name": "0", "Rate": rng.choice(ADVERSARIAL_ODDS)},
                    {"TipID": "s3", "Name": "2", "Rate": rng.choice(ADVERSARIAL_ODDS)},
                ],
            }],
        }]}]
    elif kind == 2:
        # Huge / negative totals line
        lstr = rng.choice(("-2.5", "0.0", "9" * 400 + ".5", "2.5"))
        ev["GameGroups"] = [{"ID": 1, "Name": "Main", "Games": [{
            "ID": "25", "Name": "Celkový počet gólov", "Details": [{
                "ID": 8003, "OddsList": [
                    {"TipID": "s1", "Name": f"Pod ({lstr})", "Rate": 1.9},
                    {"TipID": "s2", "Name": f"Nad ({lstr})", "Rate": 1.9},
                ],
            }],
        }]}]
    elif kind == 3:
        # Euro handicap >4300 digits
        a, b = rng.choice(("0", "9" * 4500)), rng.choice(("2", "9" * 4500))
        ev["GameGroups"] = [{"ID": 1, "Name": "Main", "Games": [{
            "ID": "22", "Name": f"Handicap {a}:{b}", "Details": [{
                "ID": 8004, "OddsList": [
                    {"TipID": "s1", "Name": "Tím 1", "Rate": 2.0},
                    {"TipID": "s2", "Name": "Remíza", "Rate": 3.5},
                    {"TipID": "s3", "Name": "Tím 2", "Rate": 3.5},
                ],
            }],
        }]}]
    elif kind == 4:
        # Date & DetailCount & Id type attacks
        ev["Date"] = rng.choice(ADVERSARIAL_TIMESTAMPS)
        ev["DetailCount"] = rng.choice(WRONG_TYPE_VALUES)
        ev["Id"] = rng.choice(ADVERSARIAL_IDS)
    elif kind == 5:
        # Duplicate / empty / unhashable Detail/Tip IDs
        ev["GameGroups"] = [{"ID": 1, "Name": "Main", "Games": [{
            "ID": "19d1", "Name": "Zápas", "Details": [{
                "ID": rng.choice(ADVERSARIAL_IDS),
                "OddsList": [
                    {"TipID": rng.choice(ADVERSARIAL_IDS), "Name": "1", "Rate": 2.0},
                    {"TipID": "dup", "Name": "0", "Rate": 3.0},
                    {"TipID": "dup", "Name": "2", "Rate": 3.5},
                ],
            }],
        }]}]
    elif kind == 6:
        # Non-iterable GameGroups / Games / Details
        ev["GameGroups"] = rng.choice((123, True, [None, {"Games": 999}, {"Games": [{"Details": True}]}]))
    else:
        # Combo with huge / negative line
        lstr = rng.choice(("-1.5", "9" * 400 + ".5", "2.5"))
        ev["GameGroups"] = [{"ID": 1, "Name": "Main", "Games": [{
            "ID": "44", "Name": "1x2 a celkový počet gólov", "Details": [{
                "ID": 8006, "OddsList": [
                    {"TipID": "s1", "Name": f"Tím 1 a nad ({lstr})", "Rate": 2.4},
                    {"TipID": "s2", "Name": f"Tím 1 a pod ({lstr})", "Rate": 3.4},
                ],
            }],
        }]}]
    return "Futbal", path, ev, None


def fuzz_synottip_case(rng: random.Random, idx: int) -> list[str]:
    errs: list[str] = []
    mode = idx % 3
    if mode in (0, 1):
        oracle = None
        if mode == 0:
            sport, path, ev, oracle = _synthetic_synottip_event(rng)
        else:
            sport, path_t, ev_t = rng.choice(_CORPUS.synottip_events)
            path = copy.deepcopy(path_t)
            ev = copy.deepcopy(ev_t)
            if rng.random() < 0.85:
                ev = mutate_tree(rng, ev, max_ops=4, allow_deep=False)
        snap_ev = _safe_snapshot(ev)
        try:
            fx = synottip_mapping.prematch(sport, path, ev, confirmed_at=FIXED_NOW, max_age=300.0, observed_at=FIXED_NOW)
            errs.extend(check_fixture_invariants(fx, ctx="synottip.prematch", bookmaker="Synottip"))
            if oracle == "check_hcp_-1.5":
                hm = next((m for m in fx.markets if m.id == "8001"), None)
                if hm is None or hm.semantics is None or hm.semantics.line != -1.5:
                    errs.append(f"synottip handicap sign oracle failed: {hm.semantics if hm else None}")
            synottip_mapping.market_review_evidence([fx], limit=10)
        except ContractError:
            pass
        except Exception as exc:
            errs.append(f"synottip.prematch unhandled {type(exc).__name__}: {exc}")
        if _safe_snapshot(ev) != snap_ev:
            errs.append("synottip.prematch silently mutated input")
    else:
        # CaptureSource.accept + collect with fuzzed protobuf, timestamps, body params
        src = synottip_cdp.CaptureSource(clock=lambda: FIXED_NOW)
        _msg, sample_b64 = rng.choice(_CORPUS.synottip_pb_b64)
        if idx % 9 == 2:
            # Explicit valid detail protobuf + hostile captured_at (NaN, Inf, 0, bool, 10**400)
            hostile_at = rng.choice((float("nan"), float("inf"), float("-inf"), 0, 0.0, True, False, 10**400))
            item = {
                "url": "https://sport.synottip.sk/WebServices/Api/SportsBettingService.svc/GetWebStandardEventExt",
                "host": "sport.synottip.sk",
                "body": {"EventID": 3925289},
                "data": {"ReturnValue": _CORPUS.synottip_pb_b64[0][1]},
                "captured_at": hostile_at,
            }
            ret = src.accept(item)
            if ret != "bad_capture_time":
                errs.append(f"synottip.cdp accepted hostile captured_at={hostile_at!r}: ret={ret!r}")
            for batch in src.collect():
                errs.extend(check_batch_invariants(batch, ctx="synottip.cdp.hostile_at"))
            return errs
        is_detail = bool(rng.randrange(2))
        url = (
            "https://sport.synottip.sk/WebServices/Api/SportsBettingService.svc/GetWebStandardEventExt"
            if is_detail
            else "https://sport.synottip.sk/WebServices/Api/SportsBettingService.svc/GetWebStandardEvents"
        )
        pb_val = sample_b64 if rng.random() < 0.45 else make_adversarial_protobuf(rng, sample_b64)
        body: Any = (
            {"EventID": rng.choice((3925289, "3925289", None, "bad"))}
            if is_detail
            else {
                "CategoryID": rng.choice(("28", "", None)),
                "Skip": rng.choice((0, -1, "0", True)),
                "Top": rng.choice((50, 0, -5, True)),
                "page": rng.choice((0, -1, True)),
                "pass": rng.choice((1000, "1000", None)),
                "GameIds": rng.choice(([19, 25], None, [], [0], [2**64], ["bad"])),
            }
        )
        if rng.random() < 0.2:
            body = json.dumps(body) if rng.random() < 0.5 else "{truncated"
        cap_at = FIXED_NOW if rng.random() < 0.6 else rng.choice(ADVERSARIAL_TIMESTAMPS)
        item = {
            "url": url,
            "host": "sport.synottip.sk",
            "body": body,
            "data": {"ReturnValue": pb_val} if rng.random() < 0.9 else rng.choice(WRONG_TYPE_VALUES),
            "captured_at": cap_at,
        }
        snap_item = _safe_snapshot(item)
        try:
            src.accept(item)
            for batch in src.collect():
                errs.extend(check_batch_invariants(batch, ctx="synottip.cdp"))
        except Exception as exc:
            errs.append(f"synottip.cdp unhandled {type(exc).__name__}: {exc}")
        if _safe_snapshot(item) != snap_item:
            errs.append("synottip.cdp silently mutated input")
    return errs


# ---------------------------------------------------------------------------
# Bookmaker 5: Stake
# ---------------------------------------------------------------------------

def _synthetic_stake_row(rng: random.Random) -> tuple[str, str, dict[str, Any], dict[str, Any], str | None]:
    tour = {"id": "tour-uuid-1", "name": "Premier League", "fixtureCount": 1, "category": {"name": "England"}}
    row: dict[str, Any] = {
        "id": "stake-uuid-1",
        "slug": "home-vs-away-1234",
        "name": "Home FC - Away FC",
        "status": "active",
        "provider": "betradar",
        "extId": "sr:match:123456",
        "data": {
            "__typename": "SportFixtureDataMatch",
            "isOutright": False,
            "startTime": "2026-12-14T18:00:00Z",
            "teams": [
                {"name": "Home FC", "qualifier": "home"},
                {"name": "Away FC", "qualifier": "away"},
            ],
        },
        "group": [],
    }
    kind = rng.randrange(8)
    if kind == 0:
        # Valid handicap oracle (-1.5)
        row["group"] = [{"name": "Main", "templates": [{
            "extId": 16, "name": "Handicap",
            "markets": [{
                "extId": "m-hcp-1", "status": "active", "specifiers": "hcp=-1.5",
                "outcomes": [
                    {"extId": 1714, "name": "Home (-1.5)", "odds": 2.3, "active": True},
                    {"extId": 1715, "name": "Away (+1.5)", "odds": 1.65, "active": True},
                ],
            }],
        }]}]
        return "soccer", "england/premier-league", tour, row, "check_hcp_-1.5"
    if kind == 1:
        # Duplicate outcome IDs on a CLASSIFIED market (was dropping sem AFTER setting s.role!)
        row["group"] = [{"name": "Main", "templates": [{
            "extId": 1, "name": "1X2",
            "markets": [{
                "extId": "m-dup-sel", "status": "active", "specifiers": "",
                "outcomes": [
                    {"extId": 1, "name": "Home", "odds": 2.1, "active": True},
                    {"extId": "1", "name": "Home dup", "odds": 2.1, "active": True},
                    {"extId": 2, "name": "Draw", "odds": 3.2, "active": True},
                ],
            }],
        }]}]
    elif kind == 2:
        # Duplicate outcome names with missing extId -> same sid "?" / "X"
        row["group"] = [{"name": "Main", "templates": [{
            "extId": 999, "name": "Unknown",
            "markets": [{
                "extId": "m-noid", "status": "active", "specifiers": "",
                "outcomes": [
                    {"extId": None, "name": "Same", "odds": 1.9, "active": True},
                    {"extId": None, "name": "Same", "odds": 2.0, "active": True},
                    {"extId": None, "name": "", "odds": 2.1, "active": True},
                    {"extId": None, "name": "", "odds": 2.2, "active": True},
                ],
            }],
        }]}]
    elif kind == 3:
        # Huge/NaN/Inf/10**400 odds & start
        row["start"] = rng.choice(ADVERSARIAL_TIMESTAMPS)
        row["data"]["startTime"] = rng.choice(ADVERSARIAL_TIMESTAMPS)
        row["group"] = [{"name": "Main", "templates": [{
            "extId": 1, "name": "1X2",
            "markets": [{
                "extId": "m-odds", "status": "active", "specifiers": "",
                "outcomes": [
                    {"extId": 1, "name": "H", "odds": rng.choice(ADVERSARIAL_ODDS), "active": True},
                    {"extId": 2, "name": "D", "odds": rng.choice(ADVERSARIAL_ODDS), "active": True},
                    {"extId": 3, "name": "A", "odds": rng.choice(ADVERSARIAL_ODDS), "active": True},
                ],
            }],
        }]}]
    elif kind == 4:
        # Negative total line ("total=-2.5") or huge specifier
        spec = rng.choice(("total=-2.5", "total=-0.5", "total=0.5", "total=9" + "9" * 400 + ".5", "hcp=NaN", "bad=spec=x|bad=y"))
        row["group"] = [{"name": "Main", "templates": [{
            "extId": 18, "name": "Total",
            "markets": [{
                "extId": "m-tot", "status": "active", "specifiers": spec,
                "outcomes": [
                    {"extId": 12, "name": "Over", "odds": 1.9, "active": True},
                    {"extId": 13, "name": "Under", "odds": 1.9, "active": True},
                ],
            }],
        }]}]
    elif kind == 5:
        # Non-iterable group / templates / markets / outcomes / teams / competitors
        row["data"]["teams"] = rng.choice((123, True, None, "bad"))
        row["data"]["competitors"] = rng.choice((123, True, None))
        row["group"] = rng.choice((123, True, [{"templates": 456}, {"templates": [{"markets": 789}]},
                                               {"templates": [{"markets": [{"extId": "m1", "outcomes": 999}]}]}]))
    elif kind == 6:
        # Duplicate market instances across two groups, second has non-iterable outcomes
        row["group"] = [
            {"name": "G1", "templates": [{"extId": 1, "name": "1X2", "markets": [
                {"extId": "m-same", "status": "active", "specifiers": "",
                 "outcomes": [{"extId": 1, "name": "H", "odds": 2.0, "active": True}]}
            ]}]},
            {"name": "G2", "templates": [{"extId": 1, "name": "1X2", "markets": [
                {"extId": "m-same", "status": "active", "specifiers": "",
                 "outcomes": rng.choice((123, True, None, [None, {"extId": 1, "odds": float("nan"), "active": True}]))}
            ]}]},
        ]
    else:
        # Malformed fixture IDs / pipe characters / empty ID
        row["id"] = rng.choice(ADVERSARIAL_IDS)
        row["slug"] = rng.choice(UNICODE_STRINGS)
    return "soccer", "england/premier-league", tour, row, None


def fuzz_stake_case(rng: random.Random, idx: int) -> list[str]:
    errs: list[str] = []
    mode = idx % 3
    if mode in (0, 1):
        oracle = None
        if mode == 0:
            sport, path, tour, row, oracle = _synthetic_stake_row(rng)
        else:
            it = copy.deepcopy(rng.choice(_CORPUS.stake_items))
            data = it.get("data") or {}
            sport = str(data.get("sport") or "soccer")
            path = str(data.get("path") or "england/premier-league")
            tour = data.get("tournament")
            fx_list = data.get("fx") or []
            row = copy.deepcopy(rng.choice(fx_list)) if fx_list else {}
            if rng.random() < 0.85:
                row = mutate_tree(rng, row, max_ops=4, allow_deep=False)
        snap_row = _safe_snapshot(row)
        fid = str(row.get("id")) if isinstance(row, Mapping) and isinstance(row.get("id"), (str, int)) and not isinstance(row.get("id"), bool) and str(row.get("id")).strip() else "stake-fallback-1"
        try:
            if isinstance(row, Mapping):
                hdr = stake_mapping.fixture_header(
                    fid, sport, path, row, tournament=tour, confirmed_at=FIXED_NOW, max_age=300.0, transport="cdp:graphql"
                )
                mkts = stake_mapping.fixture_markets(
                    fid, hdr.sport, row, confirmed_at=FIXED_NOW, observed_at=FIXED_NOW, transport="cdp:graphql", max_age=300.0
                )
                from dataclasses import replace
                fx = replace(hdr, markets=mkts)
                errs.extend(check_fixture_invariants(fx, ctx="stake.mapping", bookmaker="Stake"))
                if oracle == "check_hcp_-1.5":
                    hm = next((m for m in fx.markets if m.id == f"{fid}:mktm-hcp-1:hcp=-1.5"), None)
                    if hm is None or hm.semantics is None or hm.semantics.line != -1.5:
                        errs.append(f"stake handicap sign oracle failed: {hm.semantics if hm else None}")
                stake_mapping.market_review_evidence([fx], limit=10)
        except ContractError:
            pass
        except Exception as exc:
            errs.append(f"stake.mapping unhandled {type(exc).__name__}: {exc}")
        if _safe_snapshot(row) != snap_row:
            errs.append("stake.mapping silently mutated input")
    else:
        # Stake CaptureSource fuzz
        src = stake_cdp.CaptureSource(clock=lambda: FIXED_NOW)
        it = copy.deepcopy(rng.choice(_CORPUS.stake_items))
        it["started_at"] = FIXED_NOW - 1.0
        it["captured_at"] = FIXED_NOW
        if rng.random() < 0.85:
            it = mutate_tree(rng, it, max_ops=4, allow_deep=False)
        snap_it = _safe_snapshot(it)
        try:
            src.accept(it)
            for batch in src.collect():
                errs.extend(check_batch_invariants(batch, ctx="stake.cdp"))
        except Exception as exc:
            errs.append(f"stake.cdp unhandled {type(exc).__name__}: {exc}")
        if _safe_snapshot(it) != snap_it:
            errs.append("stake.cdp silently mutated input")
    return errs


# ---------------------------------------------------------------------------
# Bookmaker 6: Tipsport
# ---------------------------------------------------------------------------

def _synthetic_tipsport_match(rng: random.Random) -> tuple[dict[str, Any], str | None]:
    match: dict[str, Any] = {
        "match_id": 8485447,
        "name": "Home Team - Away Team",
        "super_sport_id": 7,  # basketball
        "competition": "NBA",
        "competition_id": 3108,
        "start": "2026-12-14T18:00:00+01:00",
        "markets": [],
    }
    kind = rng.randrange(10)
    if kind == 0:
        # Valid handicap oracle (-5.5)
        match["markets"] = [{
            "event_id": 1001, "name": "Handicap vrátane predĺženia",
            "event_group_id": "ASIAN_HANDICAP_WHOLE_MATCH_WITH_OVERTIME",
            "selections": [
                {"opp_id": 2001, "label": "1 (- 5.5)", "name": "Home (-5.5)", "odd": 1.92, "betting_enabled": True, "updated_at": FIXED_NOW},
                {"opp_id": 2002, "label": "2 (+ 5.5)", "name": "Away (+5.5)", "odd": 1.88, "betting_enabled": True, "updated_at": FIXED_NOW},
            ],
        }]
        return match, "check_hcp_-5.5"
    if kind == 1:
        # Inf / NaN / 10**400 odd & updated_at
        match["markets"] = [{
            "event_id": 1002, "name": "Výsledok zápasu", "event_group_id": "WINNER_3W-1/1",
            "selections": [
                {"opp_id": 2010, "label": "1", "name": "Home", "odd": rng.choice(ADVERSARIAL_ODDS), "betting_enabled": True, "updated_at": rng.choice(ADVERSARIAL_TIMESTAMPS)},
                {"opp_id": 2011, "label": "0", "name": "Draw", "odd": rng.choice(ADVERSARIAL_ODDS), "betting_enabled": True, "updated_at": FIXED_NOW},
                {"opp_id": 2012, "label": "2", "name": "Away", "odd": rng.choice(ADVERSARIAL_ODDS), "betting_enabled": True, "updated_at": FIXED_NOW},
            ],
        }]
    elif kind == 2:
        # super_sport_id = float('inf') / True / 10**400 + event_stat_ids non-iterable
        match["super_sport_id"] = rng.choice((float("inf"), float("nan"), True, False, 10**400, "16" * 3000))
        match["event_stat_ids"] = rng.choice((None, 123, True))
        match["event_table_groups"] = rng.choice((None, 123, False))
    elif kind == 3:
        # Duplicate opp_id, empty opp_id, None opp_id, duplicate event_id
        match["markets"] = [
            {
                "event_id": rng.choice((1003, None, "")), "name": "Výsledok zápasu", "event_group_id": "WINNER_3W-1/1",
                "selections": [
                    {"opp_id": rng.choice(ADVERSARIAL_IDS), "label": "1", "name": "Home", "odd": 2.1, "betting_enabled": True},
                    {"opp_id": 99, "label": "0", "name": "Draw", "odd": 3.1, "betting_enabled": True},
                    {"opp_id": 99, "label": "2", "name": "Away", "odd": 3.4, "betting_enabled": True},
                ],
            },
            {
                "event_id": 1003, "name": "Výsledok zápasu", "event_group_id": "WINNER_3W-1/1",
                "selections": [
                    {"opp_id": 101, "label": "1", "name": "Home", "odd": 2.1, "betting_enabled": True},
                ],
            },
        ]
    elif kind == 4:
        # Non-iterable selections / source=str / markets=int
        match["markets"] = rng.choice((123, True, [None, "bad", {"event_id": 1004, "source": "not-dict", "selections": 123},
                                                   {"event_id": 1005, "source": [], "selections": [None, 123]}]))
    elif kind == 5:
        # Inverted handicap sign attack (both minus) & huge digits -> MUST stay unclassified
        lbl = rng.choice(("9" * 400 + ".5", "5.5", "0.0"))
        match["markets"] = [{
            "event_id": 1006, "name": "Handicap vrátane predĺženia",
            "event_group_id": "ASIAN_HANDICAP_WHOLE_MATCH_WITH_OVERTIME",
            "selections": [
                {"opp_id": 2020, "label": f"1 (- {lbl})", "name": "Home", "odd": 1.9, "betting_enabled": True},
                {"opp_id": 2021, "label": f"2 (- {lbl})", "name": "Away", "odd": 1.9, "betting_enabled": True},
            ],
        }]
        return match, "check_hcp_unclassified"
    elif kind == 6:
        # Malformed timestamps & match_id
        match["start"] = rng.choice(ADVERSARIAL_TIMESTAMPS)
        match["date_closed"] = rng.choice(ADVERSARIAL_TIMESTAMPS)
        match["match_id"] = rng.choice(ADVERSARIAL_IDS)
    elif kind == 7:
        # Totals huge line
        lbl = "9" * 400 + ".5"
        match["markets"] = [{
            "event_id": 1007, "name": "Počet bodov vrátane predĺženia",
            "event_group_id": "ASIAN_TOTAL_WHOLE_MATCH_WITH_OVERTIME_POINTS",
            "selections": [
                {"opp_id": 2030, "label": f"- {lbl}", "name": "Under", "odd": 1.9, "betting_enabled": True},
                {"opp_id": 2031, "label": f"+ {lbl}", "name": "Over", "odd": 1.9, "betting_enabled": True},
            ],
        }]
    else:
        # Malformed native_teams
        match["native_teams"] = rng.choice(([("Home Team", 123), ("Away Team", None)], "bad", [1, 2, 3], [(None, ["x"]), None]))
    return match, None


def fuzz_tipsport_case(rng: random.Random, idx: int) -> list[str]:
    errs: list[str] = []
    mode = idx % 4
    if mode == 0:
        # Direct tipsport.mapping.fixture fuzz
        match, oracle = _synthetic_tipsport_match(rng)
        snap = _safe_snapshot(match)
        try:
            fx = tipsport_mapping.fixture(match, live=False, confirmed_at=FIXED_NOW, max_age=300.0, complete=True, transport="CDP")
            errs.extend(check_fixture_invariants(fx, ctx="tipsport.mapping", bookmaker="TipsportSK"))
            if oracle == "check_hcp_-5.5":
                hm = next((m for m in fx.markets if m.id == "1001"), None)
                if hm is None or hm.semantics is None or hm.semantics.line != -5.5:
                    errs.append(f"tipsport handicap sign oracle failed: {hm.semantics if hm else None}")
            elif oracle == "check_hcp_unclassified":
                hm = next((m for m in fx.markets if m.id == "1006"), None)
                if hm is None or hm.semantics is not None:
                    errs.append(f"tipsport inverted handicap misclassified: {hm.semantics if hm else None}")
            tipsport_mapping.collect_review_evidence([fx], max_groups=10)
        except ContractError:
            pass
        except Exception as exc:
            errs.append(f"tipsport.mapping unhandled {type(exc).__name__}: {exc}")
        if _safe_snapshot(match) != snap:
            errs.append("tipsport.mapping silently mutated input")
    elif mode == 1:
        # native_detail.parse_detail -> mapping.fixture fuzz
        body = copy.deepcopy(rng.choice(_CORPUS.tipsport_details))
        if rng.random() < 0.85:
            body = mutate_tree(rng, body, max_ops=4, allow_deep=False)
        snap = _safe_snapshot(body)
        try:
            _mid, row = tipsport_detail.parse_detail(body, FIXED_NOW)
            # Check no NaN/Inf odds emitted by parse_detail
            for m in row.get("markets") or ():
                for s in m.get("selections") or ():
                    if s.get("odd") is not None and not _is_finite_num(s["odd"]):
                        errs.append(f"tipsport.native_detail emitted non-finite odd={s['odd']!r}")
            fx = tipsport_mapping.fixture(row, live=False, confirmed_at=FIXED_NOW, max_age=300.0, complete=True, transport="CDP")
            errs.extend(check_fixture_invariants(fx, ctx="tipsport.detail->mapping", bookmaker="TipsportSK"))
        except ValueError:
            # parse_detail explicitly documents ValueError on missing/invalid required fields (ContractError is ValueError)
            pass
        except Exception as exc:
            errs.append(f"tipsport.native_detail unhandled {type(exc).__name__}: {exc}")
        if _safe_snapshot(body) != snap:
            errs.append("tipsport.native_detail silently mutated input")
    elif mode == 2:
        # Tipsport CaptureSource.accept + collect with detail / offer / deep subTabs / envelopes
        src = tipsport_cdp.CaptureSource(clock=lambda: FIXED_NOW)
        sub = rng.randrange(3)
        if sub == 0:
            body = copy.deepcopy(rng.choice(_CORPUS.tipsport_details))
            mid = body.get("match", {}).get("id", 8485447) if isinstance(body, dict) and isinstance(body.get("match"), dict) else 8485447
            if rng.random() < 0.85:
                body = mutate_tree(rng, body, max_ops=4, allow_deep=False)
            url = f"https://www.tipsport.sk/rest/offer/v3/matches/{mid}"
            req_body: Any = json.dumps({
                "schema": tipsport_cdp.ENVELOPE_SCHEMA,
                "request_started_at": FIXED_NOW - 0.5,
                "captured_at": FIXED_NOW,
                "kind": "detail",
                "scope": {"op": "v3/matches", "match_id": str(mid)},
            }) if rng.random() < 0.7 else rng.choice((None, "{bad", {"schema": "wrong"}))
        elif sub == 1:
            body = copy.deepcopy(rng.choice(_CORPUS.tipsport_offers))
            if rng.random() < 0.85:
                body = mutate_tree(rng, body, max_ops=4, allow_deep=False)
            url = rng.choice(("https://www.tipsport.sk/rest/offer/v2/offer", "https://www.tipsport.sk/rest/offer/v3/offer"))
            req_body = None
        else:
            # Deeply nested subTabs + Inf/10**400 cell odd
            body = {
                "offerSuperSports": [{
                    "id": {"superSportId": 16},
                    "name": "Futbal",
                    "tabs": [make_deep_subtabs(1150) if idx % 12 == 2 else {
                        "name": "t",
                        "offerCompetitionAnnuals": [{
                            "name": "Liga", "competitionId": 1,
                            "matches": [{
                                "id": 999999, "nameFull": "A - B", "superSportId": 16,
                                "inLive": False, "ended": False, "dateClosed": "2026-12-14T18:00:00+01:00",
                                "oppRows": [{"oppsTab": [
                                    {"id": 11, "eventId": 22, "label": "1", "odd": rng.choice(ADVERSARIAL_ODDS), "bettingEnabled": True},
                                    {"id": 12, "eventId": 22, "label": "2", "odd": 2.0, "bettingEnabled": True},
                                ]}],
                            }],
                        }],
                    }],
                }]
            }
            url = "https://www.tipsport.sk/rest/offer/v2/offer"
            req_body = None
        item = {"url": url, "host": "www.tipsport.sk", "body": req_body, "data": body, "captured_at": FIXED_NOW, "via": ""}
        snap_item = _safe_snapshot(item)
        try:
            src.accept(item)
            for batch in src.collect():
                errs.extend(check_batch_invariants(batch, ctx="tipsport.cdp"))
        except Exception as exc:
            errs.append(f"tipsport.cdp unhandled {type(exc).__name__}: {exc}")
        if _safe_snapshot(item) != snap_item:
            errs.append("tipsport.cdp silently mutated input")
    else:
        # Direct internal helper fuzz (_offer_nodes, _detail_completeness, _offer_cell, _detail_evidence, _grid)
        try:
            if idx % 8 == 3:
                tipsport_cdp._offer_nodes(make_deep_subtabs(1150), None, None)
            bad_match = {
                "eventTables": rng.choice(([None], [123], [{"id": "t1", "boxes": [None]}], [{"id": "t1", "boxes": [{"cells": [None, {"id": 1, "eventId": 2, "odd": float("inf")}]}]}])),
                "eventTableGroups": [{"groupId": "GROUP_ALL", "tableIds": ["t1"]}],
            }
            tipsport_cdp._detail_completeness(bad_match, 1)
            ev_map = tipsport_cdp._detail_evidence(bad_match)
            for cell in ev_map.values():
                if cell.get("price") is not None and not valid_price(cell["price"]):
                    errs.append(f"tipsport._detail_evidence invalid price={cell['price']!r}")
            c = tipsport_cdp._offer_cell({"id": 1, "eventId": 2, "odd": rng.choice(ADVERSARIAL_ODDS), "bettingEnabled": True})
            if c is not None and c.get("price") is not None and not valid_price(c["price"]):
                errs.append(f"tipsport._offer_cell invalid price={c['price']!r}")
        except Exception as exc:
            errs.append(f"tipsport.cdp helper unhandled {type(exc).__name__}: {exc}")
    return errs


# ---------------------------------------------------------------------------
# Bookmaker 7: MonacoBet
# ---------------------------------------------------------------------------

def _synthetic_monacobet_case(rng: random.Random) -> tuple[dict[str, Any], dict[str, Any], str | None]:
    labels = _CORPUS.monacobet_labels
    raw = copy.deepcopy(_CORPUS.monacobet_rows[0])
    kind = rng.randrange(8)
    if kind == 0:
        # Valid soccer handicap sign oracle: hcp=-1.5 -> Semantics(HANDICAP, line=-1.5)
        raw["sport"] = "S"
        raw["betMap"] = {
            "53877": {"hcp=-1.5": {"bc": 604, "bpc": 1715, "ov": 2.45, "s": "U", "sv": "hcp=-1.5", "tt": 53877}},
            "53878": {"hcp=-1.5": {"bc": 604, "bpc": 1716, "ov": 1.58, "s": "U", "sv": "hcp=-1.5", "tt": 53878}},
        }
        return raw, labels, "check_hcp_-1.5"
    if kind == 1:
        # Adversarial kickOffTime / tmstmp / id / blocked / status
        raw["kickOffTime"] = rng.choice(ADVERSARIAL_TIMESTAMPS)
        raw["tmstmp"] = rng.choice(ADVERSARIAL_TIMESTAMPS)
        raw["id"] = rng.choice(ADVERSARIAL_IDS)
        raw["leagueId"] = rng.choice(ADVERSARIAL_IDS)
        raw["leagueName"] = rng.choice(WRONG_TYPE_VALUES)
    elif kind == 2:
        # Adversarial betMap cell values (NaN/Inf/10**400 ov, missing keys, unhashable tt/bc, bad sv)
        raw["betMap"] = {
            "1": {"NULL": {
                "bc": rng.choice((552, None, [], {}, True)),
                "bpc": 1574,
                "ov": rng.choice(ADVERSARIAL_ODDS),
                "s": rng.choice(("U", "L", None, 123)),
                "sv": rng.choice(("NULL", None, 123, [])),
                "tt": rng.choice((1, True, None, "", [])),
            }},
        }
    elif kind == 3:
        # Malformed betMap structure (None, list, non-dict variants, non-dict cell)
        raw["betMap"] = rng.choice((None, [], 123, {"1": None}, {"1": [1, 2]}, {"1": {"NULL": "not-dict"}}, {"1": {"NULL": {}}}))
    elif kind == 4:
        # Malformed labels (missing betPickMap/betMap, None values)
        bad_labels = rng.choice((None, {}, {"betPickMap": None, "betMap": None}, {"betPickMap": {"1_S": None}, "betMap": {"1": None}}))
        return raw, bad_labels, None
    elif kind == 5:
        # Extreme/inverted/negative lines in sv ("total=-2.5", "total=00.5", "hcp=9999.5", "total="+"9"*400+".5")
        sv = rng.choice(("total=-2.5", "total=0.0", "total=00.5", "total=" + "9" * 400 + ".5", "hcp=-0.5", "hcp=+1.5"))
        raw["sport"] = "S"
        raw["betMap"] = {
            "227": {sv: {"bc": 610, "bpc": 1727, "ov": 1.9, "s": "U", "sv": sv, "tt": 227}},
            "228": {sv: {"bc": 610, "bpc": 1728, "ov": 1.9, "s": "U", "sv": sv, "tt": 228}},
        }
    elif kind == 6:
        # Missing required top-level keys (sport, home, away, status, blocked)
        for k in rng.sample(("sport", "home", "away", "leagueName", "leagueId", "kickOffTime", "tmstmp", "status", "blocked", "betMap"), k=rng.randint(1, 4)):
            raw.pop(k, None)
    else:
        # Adversarial brMatchId / sourceId / home / away unicode & wrong types
        raw["brMatchId"] = rng.choice(ADVERSARIAL_IDS)
        raw["sourceId"] = rng.choice(ADVERSARIAL_IDS)
        raw["home"] = rng.choice(WRONG_TYPE_VALUES)
        raw["away"] = rng.choice(WRONG_TYPE_VALUES)
    return raw, labels, None


def fuzz_monacobet_case(rng: random.Random, idx: int) -> list[str]:
    errs: list[str] = []
    oracle: str | None = None
    if idx % 3 == 0:
        raw, labels, oracle = _synthetic_monacobet_case(rng)
    else:
        raw = copy.deepcopy(rng.choice(_CORPUS.monacobet_rows))
        labels = _CORPUS.monacobet_labels
        if rng.random() < 0.85:
            raw = mutate_tree(rng, raw, max_ops=4, allow_deep=False)
    snap_raw = _safe_snapshot(raw)
    try:
        fx = monacobet_mapping.fixture(raw, labels, FIXED_NOW, bool(idx % 2))
        errs.extend(check_fixture_invariants(fx, ctx="monacobet.mapping", bookmaker="MonacoBet"))
        if oracle == "check_hcp_-1.5":
            hm = next((m for m in fx.markets if m.id == "604:hcp=-1.5"), None)
            if hm is None or hm.semantics is None or hm.semantics.line != -1.5:
                errs.append(f"monacobet handicap sign oracle failed: {hm.semantics if hm else None}")
    except ValueError:
        # monacobet.mapping.fixture explicitly raises ValueError (including ContractError) on invalid payloads
        pass
    except Exception as exc:
        errs.append(f"monacobet.mapping unhandled {type(exc).__name__}: {exc}")
    if _safe_snapshot(raw) != snap_raw:
        errs.append("monacobet.mapping silently mutated input")
    return errs


# ---------------------------------------------------------------------------
# Dispatcher & Public API
# ---------------------------------------------------------------------------

_RUNNERS: dict[str, Callable[[random.Random, int], list[str]]] = {
    "fortuna": fuzz_fortuna_case,
    "nike": fuzz_nike_case,
    "tipos": fuzz_tipos_case,
    "synottip": fuzz_synottip_case,
    "stake": fuzz_stake_case,
    "tipsport": fuzz_tipsport_case,
    "monacobet": fuzz_monacobet_case,
}


def run_bookmaker_fuzz(
    seed: int = 1337,
    iterations: int | None = None,
    fast: bool = False,
    *,
    bookmakers: Sequence[str] | None = None,
    max_failures_recorded: int = 200,
) -> dict[str, Any]:
    """Run deterministic adversarial mutation fuzzing across all 7 bookmakers.

    Returns:
        {
            "total": int,
            "passed": int,
            "failures": list[dict],
            "by_target": dict[str, dict],
            "seed": int,
            "fast": bool,
            "duration_sec": float,
        }
    """
    t0 = time.monotonic()
    _CORPUS.ensure_loaded()
    targets = tuple(bookmakers) if bookmakers is not None else ALL_BOOKMAKERS
    for bm in targets:
        if bm not in _RUNNERS:
            raise ValueError(f"Unknown bookmaker target: {bm!r}")

    if iterations is None:
        per = FAST_PER_BOOKMAKER if fast else DEFAULT_PER_BOOKMAKER
        counts = {bm: per for bm in targets}
    else:
        if iterations < len(targets):
            counts = {bm: 1 for bm in targets[: max(0, iterations)]}
            for bm in targets[max(0, iterations) :]:
                counts[bm] = 0
        else:
            base, rem = divmod(iterations, len(targets))
            counts = {bm: base + (1 if i < rem else 0) for i, bm in enumerate(targets)}

    total = 0
    passed = 0
    failures: list[dict[str, Any]] = []
    by_target: dict[str, dict[str, int]] = {}

    for bm in targets:
        runner = _RUNNERS[bm]
        bm_idx = ALL_BOOKMAKERS.index(bm)
        bm_total = counts[bm]
        bm_passed = 0
        bm_failed = 0
        # Independent per-bookmaker deterministic sub-RNG so filtering/reordering never shifts seeds
        bm_rng = random.Random(seed * 1000003 + bm_idx * 9176 + (1 if fast else 0))
        for i in range(bm_total):
            case_seed = bm_rng.randrange(0, 2**32)
            case_rng = random.Random(case_seed)
            errs = runner(case_rng, i)
            total += 1
            if not errs:
                passed += 1
                bm_passed += 1
            else:
                bm_failed += 1
                if len(failures) < max_failures_recorded:
                    failures.append({
                        "bookmaker": bm,
                        "case_index": i,
                        "case_seed": case_seed,
                        "errors": errs[:5],
                    })
        by_target[bm] = {"total": bm_total, "passed": bm_passed, "failed": bm_failed}

    return {
        "total": total,
        "passed": passed,
        "failures": failures,
        "by_target": by_target,
        "seed": seed,
        "fast": bool(fast),
        "duration_sec": round(time.monotonic() - t0, 3),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Deterministic 7-bookmaker adversarial parser fuzzer")
    parser.add_argument("--seed", type=int, default=1337, help="Deterministic PRNG seed (default: 1337)")
    parser.add_argument("--iterations", type=int, default=None, help="Total cases across selected bookmakers")
    parser.add_argument("--fast", action="store_true", help="Fast CI mode (~1,750 cases, <10s)")
    parser.add_argument("--bookmaker", action="append", choices=ALL_BOOKMAKERS, help="Filter to specific bookmaker(s)")
    parser.add_argument("--json-out", type=str, default=None, help="Write JSON report to this path")
    args = parser.parse_args(argv)

    result = run_bookmaker_fuzz(
        seed=args.seed,
        iterations=args.iterations,
        fast=args.fast,
        bookmakers=args.bookmaker,
    )
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print(
        f"Bookmaker fuzzer (seed={result['seed']}, fast={result['fast']}): "
        f"{result['passed']}/{result['total']} passed in {result['duration_sec']:.2f}s"
    )
    for bm, stats in result["by_target"].items():
        status = "OK" if stats["failed"] == 0 else f"FAIL ({stats['failed']})"
        print(f"  {bm:10s}: {stats['passed']}/{stats['total']}  [{status}]")
    if result["failures"]:
        print(f"\nSample failures (showing up to 20 of {len(result['failures'])} recorded):")
        for f in result["failures"][:20]:
            print(f"  [{f['bookmaker']} #{f['case_index']} seed={f['case_seed']}] {f['errors'][0]}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
