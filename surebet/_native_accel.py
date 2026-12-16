"""Zero-dependency native Rust cdylib accelerator loader and FFI wrappers.

Controls native acceleration via ``SUREBET_NATIVE_ACCEL`` (default ``auto``):
- ``off`` / ``0`` / ``false`` / ``no``: disabled; never loads shared library.
- ``auto`` / ``""``: loads shared library if present and ABI-compatible; silent
  fallback to pure Python otherwise.
- ``on`` / ``1`` / ``true`` / ``yes``: loads shared library; logs one warning
  and fails closed to pure Python if missing or ABI-mismatched (never crashes).
- Any unknown value: logs one warning and fails safe to ``off``.

Optional library override via ``SUREBET_NATIVE_LIB``.
"""
from __future__ import annotations

import array
import ctypes
import hashlib
import logging
import math
import os
import re
import stat
import struct
import sys
import threading
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# ABI version, capabilities, status codes, flags, and sentinels
# Must match native/include/surebet_native.h verbatim.
# ---------------------------------------------------------------------------

SUREBET_NATIVE_ABI_VERSION = 1

SB_CAP_ALLOC = 1 << 0
SB_CAP_STAKES = 1 << 1
SB_CAP_SEARCH = 1 << 2
SB_CAP_SIG = 1 << 3

SB_OK = 0
SB_NONE = 1
SB_STEP_LIMIT = 2
SB_DEADLINE = 3
SB_EXPIRED = 4
SB_INVALID_ARG = -1
SB_OVERFLOW = -2
SB_PANIC = -99

SB_MKT_SKIP = 1 << 0
SB_MKT_PAIR_MODE = 1 << 1

SB_NEG_INF = -(1 << 31)
SB_POS_INF = (1 << 31) - 1

SB_SIG_DIGEST_BYTES = 16

# Exact IEEE-754 binary64 integer bound: ints outside [-2^53, 2^53] lose low bits
# when coerced to C double and must fall back to pure-Python Decimal/Fraction.
_INT_EXACT_F64 = 1 << 53
_I64_MIN = -(1 << 63)
_I64_MAX = (1 << 63) - 1
_I32_MIN = -(1 << 31)
_I32_MAX = (1 << 31) - 1

_OFF_VALUES = frozenset({"off", "0", "false", "no"})
_ON_VALUES = frozenset({"on", "1", "true", "yes"})
_AUTO_VALUES = frozenset({"auto", ""})

# Verify array.array typecode sizes match C stdint widths (LP64 / macOS ARM64 / Linux x86_64)
_TC_U8 = "B"
_TC_I32 = "i"
_TC_U32 = "I"
_TC_U64 = "Q"
_TC_F64 = "d"
assert array.array(_TC_U8).itemsize == 1
assert array.array(_TC_I32).itemsize == 4
assert array.array(_TC_U32).itemsize == 4
assert array.array(_TC_U64).itemsize == 8
assert array.array(_TC_F64).itemsize == 8


# ---------------------------------------------------------------------------
# Exact C-ABI ctypes.Structure definitions matching native/include/surebet_native.h
# ---------------------------------------------------------------------------

class SurebetAllocInput(ctypes.Structure):
    _fields_ = [
        ("n", ctypes.c_uint32),
        ("has_partial_limit", ctypes.c_uint8),
        ("has_forced", ctypes.c_uint8),
        ("has_proof_deadline", ctypes.c_uint8),
        ("has_deadline", ctypes.c_uint8),
        ("num", ctypes.c_int64 * 4),
        ("den", ctypes.c_int64 * 4),
        ("steps", ctypes.c_int64 * 4),
        ("mins", ctypes.c_int64 * 4),
        ("maxs", ctypes.c_int64 * 4),
        ("budget", ctypes.c_int64),
        ("threshold_bp", ctypes.c_int64),
        ("partial_limit", ctypes.c_int64),
        ("forced", ctypes.c_int32 * 4),
        ("budget_steps", ctypes.c_int64),
        ("deadline_remaining_ns", ctypes.c_int64),
        ("proof_remaining_ns", ctypes.c_int64),
    ]


class SurebetAllocOutput(ctypes.Structure):
    _fields_ = [
        ("stakes", ctypes.c_int64 * 4),
        ("best_z", ctypes.c_int64),
        ("steps_remaining", ctypes.c_int64),
        ("steps_done", ctypes.c_int64),
        ("found", ctypes.c_uint8),
        ("partial_rejected", ctypes.c_uint8),
        ("_pad", ctypes.c_uint8 * 6),
    ]


class SurebetAltParams(ctypes.Structure):
    _fields_ = [
        ("total_stake", ctypes.c_double),
        ("round_to", ctypes.c_double),
        ("min_profit", ctypes.c_double),
        ("max_profit", ctypes.c_double),
        ("cand_offsets", ctypes.c_uint32 * 5),
        ("top_cand_idx", ctypes.c_int32 * 4),
        ("n_legs", ctypes.c_uint32),
        ("duplicate_top", ctypes.c_uint8),
        ("_pad", ctypes.c_uint8 * 7),
    ]


class SurebetAltOutput(ctypes.Structure):
    _fields_ = [
        ("best_cand_idx", ctypes.c_uint32 * 4),
        ("profit_pct", ctypes.c_double),
        ("stakes", ctypes.c_double * 4),
        ("found", ctypes.c_uint8),
        ("_pad", ctypes.c_uint8 * 7),
    ]


class SurebetLineBestParams(ctypes.Structure):
    _fields_ = [
        ("total_stake", ctypes.c_double),
        ("round_to", ctypes.c_double),
        ("min_profit", ctypes.c_double),
        ("max_profit", ctypes.c_double),
        ("num_keys", ctypes.c_uint32),
        ("num_up_quotes", ctypes.c_uint32),
        ("num_down_quotes", ctypes.c_uint32),
        ("_pad", ctypes.c_uint32),
    ]


class SurebetLineBestOutput(ctypes.Structure):
    _fields_ = [
        ("key_a", ctypes.c_uint32),
        ("key_b", ctypes.c_uint32),
        ("quote_a", ctypes.c_uint32),
        ("quote_b", ctypes.c_uint32),
        ("profit_pct", ctypes.c_double),
        ("total_stake", ctypes.c_double),
        ("stake_a", ctypes.c_double),
        ("stake_b", ctypes.c_double),
        ("found", ctypes.c_uint8),
        ("_pad", ctypes.c_uint8 * 7),
    ]


class SurebetAxisChainParams(ctypes.Structure):
    _fields_ = [
        ("total_stake", ctypes.c_double),
        ("round_to", ctypes.c_double),
        ("min_profit", ctypes.c_double),
        ("max_profit", ctypes.c_double),
        ("n_items", ctypes.c_uint32),
        ("max_legs", ctypes.c_uint32),
        ("is_count", ctypes.c_uint8),
        ("mixed", ctypes.c_uint8),
        ("compute_stakes", ctypes.c_uint8),
        ("_pad", ctypes.c_uint8 * 5),
    ]


class SurebetAxisChainOutput(ctypes.Structure):
    _fields_ = [
        ("n_legs", ctypes.c_uint32),
        ("found", ctypes.c_uint8),
        ("_pad", ctypes.c_uint8 * 3),
        ("item_indices", ctypes.c_uint32 * 4),
        ("best_cost", ctypes.c_double),
        ("profit_pct", ctypes.c_double),
        ("stakes", ctypes.c_double * 4),
    ]


class SurebetMarketBatchParams(ctypes.Structure):
    _fields_ = [
        ("now", ctypes.c_double),
        ("max_age_sec", ctypes.c_double),
        ("total_stake", ctypes.c_double),
        ("round_to", ctypes.c_double),
        ("min_profit", ctypes.c_double),
        ("max_profit", ctypes.c_double),
        ("num_markets", ctypes.c_uint32),
        ("num_outcomes", ctypes.c_uint32),
        ("num_quotes", ctypes.c_uint32),
        ("num_books", ctypes.c_uint32),
        ("has_max_age", ctypes.c_uint8),
        ("_pad", ctypes.c_uint8 * 7),
    ]


class SurebetMarketHit(ctypes.Structure):
    _fields_ = [
        ("market_idx", ctypes.c_uint32),
        ("n_legs", ctypes.c_uint32),
        ("quote_indices", ctypes.c_uint32 * 4),
        ("profit_pct", ctypes.c_double),
        ("total_stake", ctypes.c_double),
        ("stakes", ctypes.c_double * 4),
        ("overflow_legs", ctypes.c_uint8),
        ("_pad", ctypes.c_uint8 * 7),
    ]


class SurebetSigBatchParams(ctypes.Structure):
    _fields_ = [
        ("now", ctypes.c_double),
        ("max_age_sec", ctypes.c_double),
        ("num_markets", ctypes.c_uint32),
        ("num_outcomes", ctypes.c_uint32),
        ("num_quotes", ctypes.c_uint32),
        ("has_max_age", ctypes.c_uint8),
        ("_pad", ctypes.c_uint8 * 3),
    ]


_EXPECTED_STRUCT_SIZES = (
    (SurebetAllocInput, 232),
    (SurebetAllocOutput, 64),
    (SurebetAltParams, 80),
    (SurebetAltOutput, 64),
    (SurebetLineBestParams, 48),
    (SurebetLineBestOutput, 56),
    (SurebetAxisChainParams, 48),
    (SurebetAxisChainOutput, 72),
    (SurebetMarketBatchParams, 72),
    (SurebetMarketHit, 80),
    (SurebetSigBatchParams, 32),
)

for _cls, _sz in _EXPECTED_STRUCT_SIZES:
    if ctypes.sizeof(_cls) != _sz:
        raise AssertionError(
            f"ABI struct size mismatch for {_cls.__name__}: got {ctypes.sizeof(_cls)}, expected {_sz}"
        )


# ---------------------------------------------------------------------------
# Process-stable bounded interning tables (NEVER reset between scans, NEVER leak)
# ---------------------------------------------------------------------------

_INTERN_LOCK = threading.Lock()
_MARKET_IDS: dict[str, int] = {}
_OUTCOME_IDS: dict[str, int] = {}
_BOOK_IDS: dict[str, int] = {}
_MAX_MARKET_IDS = 65536
_MAX_OUTCOME_IDS = 65536
_MAX_BOOK_IDS = 65536
# Bounded store-name table for O(1) injective 3-tuple continuity token packing
# (NEVER store arbitrary continuity tokens in an unbounded global dict!).
_STORE_IDS: dict[str, int] = {}
_MAX_STORE_IDS = 32767
_TOKEN_SEQ_LIMIT = 1 << 24

_U32_MAX = 0xFFFF_FFFF


def intern_market(market: str) -> int:
    """Process-stable, bounded-memory u64 market-key interning.

    - First ``_MAX_MARKET_IDS`` unique keys receive sequential IDs ``1.._MAX_MARKET_IDS``
      (bit 63 clear, O(1) dict hit).
    - Beyond cap, computes a deterministic stateless domain-tagged blake2b-64 with bit 63 set
      (collision-disjoint from all sequential IDs, zero dict growth, never raises OverflowError).
    """
    mid = _MARKET_IDS.get(market)
    if mid is not None:
        return mid
    if not isinstance(market, str):
        raise TypeError(f"market key must be str, got {type(market).__name__}")
    with _INTERN_LOCK:
        mid = _MARKET_IDS.get(market)
        if mid is not None:
            return mid
        if len(_MARKET_IDS) < _MAX_MARKET_IDS:
            mid = len(_MARKET_IDS) + 1
            _MARKET_IDS[market] = mid
            return mid
    h = hashlib.blake2b(b"SBMKT1", digest_size=8)
    h.update(market.encode("utf-8", "surrogatepass"))
    return (int.from_bytes(h.digest(), "little") & 0x7FFF_FFFF_FFFF_FFFF) | (1 << 63)


def intern_outcome(outcome: str) -> int:
    """Process-stable, bounded-memory u32 outcome-role interning.

    Strictly collision-free: once ``_OUTCOME_IDS`` reaches ``_MAX_OUTCOME_IDS``, uncached
    outcomes raise ``OverflowError`` so callers (e.g. ``incremental._native_sig_map``)
    transparently fall back to exact pure-Python tuple signatures with zero u32 hash collisions.
    """
    oid = _OUTCOME_IDS.get(outcome)
    if oid is not None:
        return oid
    if not isinstance(outcome, str):
        raise TypeError(f"outcome key must be str, got {type(outcome).__name__}")
    with _INTERN_LOCK:
        oid = _OUTCOME_IDS.get(outcome)
        if oid is not None:
            return oid
        cap = min(_MAX_OUTCOME_IDS, _U32_MAX)
        if len(_OUTCOME_IDS) >= cap:
            raise OverflowError("outcome_id intern table reached cap; falling back to Python")
        oid = len(_OUTCOME_IDS) + 1
        _OUTCOME_IDS[outcome] = oid
        return oid


def intern_book(book: str) -> int:
    """Process-stable, bounded-memory u32 bookmaker-name interning (strictly collision-free)."""
    bid = _BOOK_IDS.get(book)
    if bid is not None:
        return bid
    if not isinstance(book, str):
        raise TypeError(f"book key must be str, got {type(book).__name__}")
    with _INTERN_LOCK:
        bid = _BOOK_IDS.get(book)
        if bid is not None:
            return bid
        cap = min(_MAX_BOOK_IDS, _U32_MAX)
        if len(_BOOK_IDS) >= cap:
            raise OverflowError("book_id intern table reached cap; falling back to Python")
        bid = len(_BOOK_IDS) + 1
        _BOOK_IDS[book] = bid
        return bid


def _intern_store(store: str) -> int:
    sid = _STORE_IDS.get(store)
    if sid is not None:
        return sid
    with _INTERN_LOCK:
        sid = _STORE_IDS.get(store)
        if sid is not None:
            return sid
        if len(_STORE_IDS) >= _MAX_STORE_IDS:
            return 0
        sid = len(_STORE_IDS) + 1
        _STORE_IDS[store] = sid
        return sid


def _encode_token_into(h: "hashlib._Hash", obj: Any) -> None:
    t = type(obj)
    if obj is None:
        h.update(b"N")
    elif t is bool:
        h.update(b"B1" if obj else b"B0")
    elif t is int:
        enc = str(obj).encode("ascii")
        h.update(b"I")
        h.update(len(enc).to_bytes(4, "little"))
        h.update(enc)
    elif t is float:
        h.update(b"F")
        h.update(struct.pack("<d", 0.0 if obj == 0.0 else obj))
    elif t is str:
        enc = obj.encode("utf-8", "surrogatepass")
        h.update(b"S")
        h.update(len(enc).to_bytes(4, "little"))
        h.update(enc)
    elif t is bytes:
        h.update(b"Y")
        h.update(len(obj).to_bytes(4, "little"))
        h.update(obj)
    elif t is tuple:
        h.update(b"T")
        h.update(len(obj).to_bytes(4, "little"))
        for item in obj:
            _encode_token_into(h, item)
    else:
        hash(obj)  # raise TypeError on unhashable objects so caller falls back cleanly
        tag = f"{t.__module__}.{t.__qualname__}".encode("utf-8", "surrogatepass")
        rep = repr(obj).encode("utf-8", "surrogatepass")
        h.update(b"O")
        h.update(len(tag).to_bytes(4, "little"))
        h.update(tag)
        h.update(len(rep).to_bytes(4, "little"))
        h.update(rep)


def intern_token(token: Any) -> int:
    """Process-stable, bounded-memory u64 encoding of Quote.continuity tokens.

    - None -> 0
    - Standard 3-tuple (store: str, stream_seq: int, fix_seq: int) within 24-bit bounds:
      (1 << 63) | (sid << 48) | (stream_seq << 24) | fix_seq (O(1), injective, zero dict growth)
    - Any other token: deterministic tagged blake2b-64 with bit 63 cleared and bit 0 set
      ((digest_u64 & 0x7FFF_FFFF_FFFF_FFFF) | 1), collision-disjoint from 0 and packed 3-tuples.
    """
    if token is None:
        return 0
    if type(token) is tuple and len(token) == 3:
        s, a, b = token
        if (type(s) is str and type(a) is int and type(b) is int
                and 0 <= a < _TOKEN_SEQ_LIMIT and 0 <= b < _TOKEN_SEQ_LIMIT):
            sid = _STORE_IDS.get(s)
            if sid is None:
                sid = _intern_store(s)
            if sid:
                return (1 << 63) | (sid << 48) | (a << 24) | b
    h = hashlib.blake2b(b"SBTOK1", digest_size=8)
    _encode_token_into(h, token)
    return (int.from_bytes(h.digest(), "little") & 0x7FFF_FFFF_FFFF_FFFF) | 1


# ---------------------------------------------------------------------------
# Thread-local reusable ctypes scratch buffers (zero per-call struct allocs)
# ---------------------------------------------------------------------------

_AX_DEFAULT_CAP = 256
_AX_SHRINK_CAP = 1024
_MB_HITS_DEFAULT_CAP = 64
_MB_HITS_SHRINK_CAP = 1024
_SIG_DIGESTS_DEFAULT_CAP = 4096 * SB_SIG_DIGEST_BYTES
_SIG_DIGESTS_SHRINK_CAP = 16384 * SB_SIG_DIGEST_BYTES


class _Scratch:
    __slots__ = (
        "alloc_in", "alloc_out", "alloc_in_p", "alloc_out_p",
        "cs_in", "cs_out", "cs_profit", "cs_in_p", "cs_out_p", "cs_profit_p",
        "alt_params", "alt_out", "alt_params_p", "alt_out_p",
        "alt_prices", "alt_fams", "alt_prices_p", "alt_fams_p",
        "lb_params", "lb_out", "lb_params_p", "lb_out_p",
        "ax_params", "ax_out", "ax_params_p", "ax_out_p",
        "ax_lo_arr", "ax_hi_arr", "ax_pr_arr", "ax_fam_arr", "ax_oid_arr",
        "ax_ones_fam", "ax_ones_fam_p",
        "mb_params", "mb_params_p", "mb_count", "mb_count_p",
        "mb_hits", "mb_hits_cap", "mb_hits_p",
        "sig_params", "sig_params_p", "sig_undated", "sig_undated_p",
        "sig_digests", "sig_digests_cap", "sig_digests_p",
    )

    def __init__(self) -> None:
        self.alloc_in = SurebetAllocInput()
        self.alloc_out = SurebetAllocOutput()
        self.alloc_in_p = ctypes.byref(self.alloc_in)
        self.alloc_out_p = ctypes.byref(self.alloc_out)

        self.cs_in = (ctypes.c_double * 16)()
        self.cs_out = (ctypes.c_double * 16)()
        self.cs_profit = ctypes.c_double()
        self.cs_in_p = ctypes.addressof(self.cs_in)
        self.cs_out_p = ctypes.addressof(self.cs_out)
        self.cs_profit_p = ctypes.byref(self.cs_profit)

        self.alt_params = SurebetAltParams()
        self.alt_out = SurebetAltOutput()
        self.alt_params_p = ctypes.byref(self.alt_params)
        self.alt_out_p = ctypes.byref(self.alt_out)
        self.alt_prices = (ctypes.c_double * 32)()
        self.alt_fams = (ctypes.c_uint32 * 32)()
        self.alt_prices_p = ctypes.addressof(self.alt_prices)
        self.alt_fams_p = ctypes.addressof(self.alt_fams)

        self.lb_params = SurebetLineBestParams()
        self.lb_out = SurebetLineBestOutput()
        self.lb_params_p = ctypes.byref(self.lb_params)
        self.lb_out_p = ctypes.byref(self.lb_out)

        self.ax_params = SurebetAxisChainParams()
        self.ax_out = SurebetAxisChainOutput()
        self.ax_params_p = ctypes.byref(self.ax_params)
        self.ax_out_p = ctypes.byref(self.ax_out)
        self.ax_lo_arr = array.array(_TC_I32)
        self.ax_hi_arr = array.array(_TC_I32)
        self.ax_pr_arr = array.array(_TC_F64)
        self.ax_fam_arr = array.array(_TC_U32)
        self.ax_oid_arr = array.array(_TC_U32)
        self.ax_ones_fam = array.array(_TC_U32, [1] * _AX_DEFAULT_CAP)
        self.ax_ones_fam_p = self.ax_ones_fam.buffer_info()[0]

        self.mb_params = SurebetMarketBatchParams()
        self.mb_params_p = ctypes.byref(self.mb_params)
        self.mb_count = ctypes.c_uint32()
        self.mb_count_p = ctypes.byref(self.mb_count)
        self.mb_hits_cap = _MB_HITS_DEFAULT_CAP
        self.mb_hits = (SurebetMarketHit * _MB_HITS_DEFAULT_CAP)()
        self.mb_hits_p = ctypes.addressof(self.mb_hits)

        self.sig_params = SurebetSigBatchParams()
        self.sig_params_p = ctypes.byref(self.sig_params)
        self.sig_undated = ctypes.c_uint32()
        self.sig_undated_p = ctypes.byref(self.sig_undated)
        self.sig_digests_cap = _SIG_DIGESTS_DEFAULT_CAP
        self.sig_digests = (ctypes.c_uint8 * _SIG_DIGESTS_DEFAULT_CAP)()
        self.sig_digests_p = ctypes.addressof(self.sig_digests)

    def ensure_mb_hits(self, needed: int) -> None:
        if needed > self.mb_hits_cap:
            cap = self.mb_hits_cap
            while cap < needed:
                cap *= 2
            self.mb_hits = (SurebetMarketHit * cap)()
            self.mb_hits_cap = cap
            self.mb_hits_p = ctypes.addressof(self.mb_hits)

    def maybe_shrink_mb_hits(self) -> None:
        if self.mb_hits_cap > _MB_HITS_SHRINK_CAP:
            self.mb_hits_cap = _MB_HITS_DEFAULT_CAP
            self.mb_hits = (SurebetMarketHit * _MB_HITS_DEFAULT_CAP)()
            self.mb_hits_p = ctypes.addressof(self.mb_hits)

    def ensure_sig_digests(self, needed_bytes: int) -> None:
        if needed_bytes > self.sig_digests_cap:
            cap = self.sig_digests_cap
            while cap < needed_bytes:
                cap *= 2
            self.sig_digests = (ctypes.c_uint8 * cap)()
            self.sig_digests_cap = cap
            self.sig_digests_p = ctypes.addressof(self.sig_digests)

    def maybe_shrink_sig_digests(self) -> None:
        if self.sig_digests_cap > _SIG_DIGESTS_SHRINK_CAP:
            self.sig_digests_cap = _SIG_DIGESTS_DEFAULT_CAP
            self.sig_digests = (ctypes.c_uint8 * _SIG_DIGESTS_DEFAULT_CAP)()
            self.sig_digests_p = ctypes.addressof(self.sig_digests)

    def maybe_shrink_ax(self) -> None:
        if (len(self.ax_lo_arr) > _AX_SHRINK_CAP
                or len(self.ax_fam_arr) > _AX_SHRINK_CAP
                or len(self.ax_ones_fam) > _AX_SHRINK_CAP):
            self.ax_lo_arr = array.array(_TC_I32)
            self.ax_hi_arr = array.array(_TC_I32)
            self.ax_pr_arr = array.array(_TC_F64)
            self.ax_fam_arr = array.array(_TC_U32)
            self.ax_oid_arr = array.array(_TC_U32)
            if len(self.ax_ones_fam) > _AX_SHRINK_CAP:
                self.ax_ones_fam = array.array(_TC_U32, [1] * _AX_DEFAULT_CAP)
                self.ax_ones_fam_p = self.ax_ones_fam.buffer_info()[0]


_TLS = threading.local()


def _scratch() -> _Scratch:
    sc = getattr(_TLS, "sc", None)
    if sc is None:
        sc = _Scratch()
        _TLS.sc = sc
    return sc


# ---------------------------------------------------------------------------
# Runtime loader state & counters
# ---------------------------------------------------------------------------

_STATE_LOCK = threading.Lock()

ENABLED: bool = False
_MODE: str = "off"
_LIB: ctypes.CDLL | None = None
_LIB_PATH: str | None = None
_ABI_VERSION: int | None = None
_CAPABILITIES: int = 0
_SOURCE_FINGERPRINT: str | None = None
_ERROR: str | None = None

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

_fn_abi_version = None
_fn_capabilities = None
_fn_source_fingerprint = None
_fn_round2 = None
_fn_alloc = None
_fn_calc_stakes = None
_fn_alt = None
_fn_line_best = None
_fn_axis_chain = None
_fn_market_batch = None
_fn_sig_batch = None

_CALLS_ALLOC = 0
_CALLS_STAKES = 0
_CALLS_ALT = 0
_CALLS_LINE_BEST = 0
_CALLS_AXIS_CHAIN = 0
_CALLS_MARKET_BATCH = 0
_CALLS_SIG_BATCH = 0

_FALLBACKS_ALLOC = 0
_FALLBACKS_STAKES = 0
_FALLBACKS_ALT = 0
_FALLBACKS_LINE_BEST = 0
_FALLBACKS_AXIS_CHAIN = 0
_FALLBACKS_MARKET_BATCH = 0
_FALLBACKS_SIG_BATCH = 0

_PANICS = 0
_PANIC_LOGGED: set[str] = set()
_LOAD_WARNED_KEYS: set[tuple[str, str]] = set()


def _lib_filename() -> str:
    if sys.platform == "darwin":
        return "lib_surebet_native.dylib"
    if sys.platform == "win32":
        return "surebet_native.dll"
    return "lib_surebet_native.so"


def _candidate_paths(explicit_lib: str | None) -> list[Path]:
    if explicit_lib is not None:
        s = explicit_lib.strip()
        if s:
            return [Path(s)]
    env_lib = os.environ.get("SUREBET_NATIVE_LIB", "").strip()
    if env_lib:
        return [Path(env_lib)]
    name = _lib_filename()
    pkg_dir = Path(__file__).resolve().parent
    repo_root = pkg_dir.parent
    # Resolve parent directories only; keep leaf filename unresolved so os.lstat detects symlinks.
    return [
        (repo_root / "native" / "build").resolve() / name,
        pkg_dir / name,
    ]


def _check_lib_fs_safety(path: Path) -> tuple[bool, str | None, bool]:
    """Strict pre-dlopen filesystem safety gate (covers both SUREBET_NATIVE_LIB and default paths).

    Returns ``(ok, error_message, is_missing)``.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False, f"native library not found at {path}", True
    except OSError as exc:
        return False, f"cannot lstat native library {path}: {exc}", False

    st_mode = st.st_mode
    if stat.S_ISLNK(st_mode):
        return False, f"refusing to load symlink native library: {path}", False
    if not stat.S_ISREG(st_mode):
        return False, f"refusing to load non-regular native library: {path}", False
    if os.name == "posix":
        if (st_mode & 0o022) != 0:
            return (
                False,
                f"refusing to load group/world-writable native library {path} (mode={oct(stat.S_IMODE(st_mode))})",
                False,
            )
        uid = os.getuid()
        if st.st_uid not in (0, uid):
            return (
                False,
                f"refusing to load native library {path} with untrusted owner uid={st.st_uid} (expected 0 or {uid})",
                False,
            )
    return True, None, False


def _expected_source_fingerprint() -> str | None:
    """Compute deterministic SHA-256 hex digest over sorted native/include/surebet_native.h
    + native/src/**/*.rs. Must match tools/build_native.sh::compute_source_sha256() byte-for-byte.
    Returns None if the native/ source directory or source files are absent."""
    repo_root = Path(__file__).resolve().parent.parent
    native_dir = repo_root / "native"
    if not native_dir.is_dir():
        return None
    files: list[tuple[str, Path]] = []
    hdr = native_dir / "include" / "surebet_native.h"
    if hdr.is_file() and not hdr.is_symlink():
        files.append(("native/include/surebet_native.h", hdr))
    src_dir = native_dir / "src"
    if src_dir.is_dir():
        for p in src_dir.rglob("*.rs"):
            if p.is_file() and not p.is_symlink():
                files.append((p.relative_to(repo_root).as_posix(), p))
    if not files:
        return None
    files.sort(key=lambda item: item[0])
    h = hashlib.sha256()
    for rel, fpath in files:
        fh = hashlib.sha256(fpath.read_bytes()).hexdigest()
        h.update(f"{fh}  {rel}\n".encode("ascii"))
    return h.hexdigest()


def _bind_symbols(lib: ctypes.CDLL) -> tuple:
    c_u32 = ctypes.c_uint32
    c_i32 = ctypes.c_int32
    c_f64 = ctypes.c_double
    c_vp = ctypes.c_void_p

    fn_abi = lib.surebet_native_abi_version
    fn_abi.argtypes = []
    fn_abi.restype = c_u32

    fn_caps = lib.surebet_native_capabilities
    fn_caps.argtypes = []
    fn_caps.restype = c_u32

    fn_r2 = lib.surebet_round2
    fn_r2.argtypes = [c_f64]
    fn_r2.restype = c_f64

    fn_alloc = lib.surebet_alloc_solve_grid
    fn_alloc.argtypes = [ctypes.POINTER(SurebetAllocInput), ctypes.POINTER(SurebetAllocOutput)]
    fn_alloc.restype = c_i32

    fn_cs = lib.surebet_calc_stakes
    fn_cs.argtypes = [c_vp, c_u32, c_f64, c_f64, ctypes.POINTER(c_f64), c_vp]
    fn_cs.restype = c_i32

    fn_alt = lib.surebet_find_alternative
    fn_alt.argtypes = [
        ctypes.POINTER(SurebetAltParams),
        c_vp,
        c_vp,
        ctypes.POINTER(SurebetAltOutput),
    ]
    fn_alt.restype = c_i32

    fn_lb = lib.surebet_line_best
    fn_lb.argtypes = [
        ctypes.POINTER(SurebetLineBestParams),
        c_vp,  # lo
        c_vp,  # hi
        c_vp,  # top_up
        c_vp,  # top_down
        c_vp,  # up_offsets
        c_vp,  # up_prices
        c_vp,  # up_family_ids
        c_vp,  # up_eligible
        c_vp,  # down_offsets
        c_vp,  # down_prices
        c_vp,  # down_family_ids
        c_vp,  # down_eligible
        ctypes.POINTER(SurebetLineBestOutput),
    ]
    fn_lb.restype = c_i32

    fn_ax = lib.surebet_axis_chain
    fn_ax.argtypes = [
        ctypes.POINTER(SurebetAxisChainParams),
        c_vp,  # lo
        c_vp,  # hi
        c_vp,  # prices
        c_vp,  # family_ids
        c_vp,  # outcome_ids
        ctypes.POINTER(SurebetAxisChainOutput),
    ]
    fn_ax.restype = c_i32

    fn_mb = lib.surebet_market_batch
    fn_mb.argtypes = [
        ctypes.POINTER(SurebetMarketBatchParams),
        c_vp,  # market_outcome_offsets
        c_vp,  # market_flags
        c_vp,  # outcome_quote_offsets
        c_vp,  # prices
        c_vp,  # expiries
        c_vp,  # has_expiry
        c_vp,  # updates
        c_vp,  # has_updated
        c_vp,  # family_ids
        c_vp,  # book_ids
        c_vp,  # book_allowed
        c_vp,  # out_hits
        c_u32, # out_cap
        ctypes.POINTER(c_u32),  # out_count
    ]
    fn_mb.restype = c_i32

    fn_sig = lib.surebet_native_sig_batch
    fn_sig.argtypes = [
        ctypes.POINTER(SurebetSigBatchParams),
        c_vp,  # market_outcome_offsets
        c_vp,  # market_ids
        c_vp,  # outcome_quote_offsets
        c_vp,  # outcome_ids
        c_vp,  # book_ids
        c_vp,  # prices
        c_vp,  # expiries
        c_vp,  # has_expiry
        c_vp,  # updates
        c_vp,  # has_updated
        c_vp,  # token_ids
        c_vp,  # out_digests
        c_vp,  # out_valid_counts
        ctypes.POINTER(c_u32),  # out_undated_count
    ]
    fn_sig.restype = c_i32

    fn_fp = lib.surebet_source_fingerprint
    fn_fp.argtypes = []
    fn_fp.restype = ctypes.c_char_p

    return fn_abi, fn_caps, fn_r2, fn_alloc, fn_cs, fn_alt, fn_lb, fn_ax, fn_mb, fn_sig, fn_fp


def _warn_once(kind: str, msg: str) -> None:
    key = (kind, msg)
    if key not in _LOAD_WARNED_KEYS:
        _LOAD_WARNED_KEYS.add(key)
        log.warning("surebet._native_accel: %s", msg)


def _clear_bindings() -> None:
    global ENABLED, _LIB, _LIB_PATH, _ABI_VERSION, _CAPABILITIES, _SOURCE_FINGERPRINT
    global _fn_abi_version, _fn_capabilities, _fn_source_fingerprint, _fn_round2, _fn_alloc
    global _fn_calc_stakes, _fn_alt, _fn_line_best, _fn_axis_chain
    global _fn_market_batch, _fn_sig_batch
    ENABLED = False
    _LIB = None
    _LIB_PATH = None
    _ABI_VERSION = None
    _CAPABILITIES = 0
    _SOURCE_FINGERPRINT = None
    _fn_abi_version = _fn_capabilities = _fn_source_fingerprint = _fn_round2 = _fn_alloc = None
    _fn_calc_stakes = _fn_alt = _fn_line_best = _fn_axis_chain = None
    _fn_market_batch = _fn_sig_batch = None


def _configure(raw_mode: str, explicit_lib: str | None = None) -> bool:
    global ENABLED, _MODE, _LIB, _LIB_PATH, _ABI_VERSION, _CAPABILITIES, _SOURCE_FINGERPRINT, _ERROR
    global _fn_abi_version, _fn_capabilities, _fn_source_fingerprint, _fn_round2, _fn_alloc
    global _fn_calc_stakes, _fn_alt, _fn_line_best, _fn_axis_chain
    global _fn_market_batch, _fn_sig_batch

    with _STATE_LOCK:
        _clear_bindings()
        _ERROR = None
        norm = raw_mode.strip().lower()
        if norm in _OFF_VALUES:
            _MODE = "off"
            return False
        if norm in _AUTO_VALUES:
            _MODE = "auto"
        elif norm in _ON_VALUES:
            _MODE = "on"
        else:
            _MODE = "off"
            _ERROR = f"unknown SUREBET_NATIVE_ACCEL value {raw_mode!r}; failing safe to off"
            _warn_once("unknown_mode", _ERROR)
            return False

        candidates = _candidate_paths(explicit_lib)
        load_err: str | None = None
        missing_err: str | None = None
        for path in candidates:
            ok_fs, fs_err, is_missing = _check_lib_fs_safety(path)
            if not ok_fs:
                if is_missing:
                    missing_err = fs_err
                else:
                    load_err = fs_err
                continue
            try:
                expected_fp = _expected_source_fingerprint()
                if expected_fp is None:
                    load_err = (
                        f"cannot verify source fingerprint for {path}: "
                        f"native/ source directory missing; failing closed"
                    )
                    continue
                lib = ctypes.CDLL(str(path))
                syms = _bind_symbols(lib)
                abi = int(syms[0]())
                if abi != SUREBET_NATIVE_ABI_VERSION:
                    load_err = (
                        f"ABI version mismatch for {path}: got {abi}, "
                        f"expected {SUREBET_NATIVE_ABI_VERSION}"
                    )
                    continue
                raw_fp = syms[10]()
                if not isinstance(raw_fp, (bytes, bytearray)):
                    load_err = f"invalid or empty source fingerprint for {path}: {raw_fp!r}"
                    continue
                fp_str = raw_fp.decode("ascii", "replace")
                if not _HEX64_RE.fullmatch(fp_str):
                    load_err = (
                        f"invalid source fingerprint format for {path}: {fp_str!r} "
                        f"(expected 64 lowercase hex chars)"
                    )
                    continue
                if fp_str != expected_fp:
                    load_err = (
                        f"stale/mismatched source fingerprint for {path}: "
                        f"binary={fp_str[:16]}... != source={expected_fp[:16]}... "
                        f"(rebuild with ./tools/build_native.sh)"
                    )
                    continue
                caps = int(syms[1]())
                _LIB = lib
                _LIB_PATH = str(path)
                _ABI_VERSION = abi
                _CAPABILITIES = caps
                _SOURCE_FINGERPRINT = fp_str
                (
                    _fn_abi_version,
                    _fn_capabilities,
                    _fn_round2,
                    _fn_alloc,
                    _fn_calc_stakes,
                    _fn_alt,
                    _fn_line_best,
                    _fn_axis_chain,
                    _fn_market_batch,
                    _fn_sig_batch,
                    _fn_source_fingerprint,
                ) = syms
                ENABLED = True
                return True
            except Exception as exc:  # noqa: BLE001 — fail closed cleanly
                load_err = f"failed loading {path}: {exc}"

        _ERROR = load_err or missing_err or "native library unavailable"
        if load_err is not None or _MODE == "on":
            _warn_once("load_failed", f"{_ERROR}; falling back to pure Python")
        return False


def reload_from_env() -> bool:
    """Re-read SUREBET_NATIVE_ACCEL and SUREBET_NATIVE_LIB and update state."""
    return _configure(os.environ.get("SUREBET_NATIVE_ACCEL", "auto"), None)


def set_override(mode_value: str | None = None, lib_path: str | None = None) -> bool:
    """Override native accel mode/library path (for testing). None reloads from env."""
    if mode_value is None and lib_path is None:
        return reload_from_env()
    raw = os.environ.get("SUREBET_NATIVE_ACCEL", "auto") if mode_value is None else str(mode_value)
    return _configure(raw, lib_path)


def is_enabled() -> bool:
    return ENABLED


def mode() -> str:
    return _MODE


def reset_stats() -> None:
    global _CALLS_ALLOC, _CALLS_STAKES, _CALLS_ALT, _CALLS_LINE_BEST
    global _CALLS_AXIS_CHAIN, _CALLS_MARKET_BATCH, _CALLS_SIG_BATCH
    global _FALLBACKS_ALLOC, _FALLBACKS_STAKES, _FALLBACKS_ALT, _FALLBACKS_LINE_BEST
    global _FALLBACKS_AXIS_CHAIN, _FALLBACKS_MARKET_BATCH, _FALLBACKS_SIG_BATCH
    global _PANICS
    _CALLS_ALLOC = _CALLS_STAKES = _CALLS_ALT = _CALLS_LINE_BEST = 0
    _CALLS_AXIS_CHAIN = _CALLS_MARKET_BATCH = _CALLS_SIG_BATCH = 0
    _FALLBACKS_ALLOC = _FALLBACKS_STAKES = _FALLBACKS_ALT = _FALLBACKS_LINE_BEST = 0
    _FALLBACKS_AXIS_CHAIN = _FALLBACKS_MARKET_BATCH = _FALLBACKS_SIG_BATCH = 0
    _PANICS = 0


def status() -> dict[str, Any]:
    calls = {
        "alloc_solve_grid": _CALLS_ALLOC,
        "calc_stakes": _CALLS_STAKES,
        "find_alternative": _CALLS_ALT,
        "line_best": _CALLS_LINE_BEST,
        "axis_chain": _CALLS_AXIS_CHAIN,
        "market_batch": _CALLS_MARKET_BATCH,
        "sig_batch": _CALLS_SIG_BATCH,
    }
    fallbacks = {
        "alloc_solve_grid": _FALLBACKS_ALLOC,
        "calc_stakes": _FALLBACKS_STAKES,
        "find_alternative": _FALLBACKS_ALT,
        "line_best": _FALLBACKS_LINE_BEST,
        "axis_chain": _FALLBACKS_AXIS_CHAIN,
        "market_batch": _FALLBACKS_MARKET_BATCH,
        "sig_batch": _FALLBACKS_SIG_BATCH,
    }
    return {
        "enabled": ENABLED,
        "mode": _MODE,
        "lib_path": _LIB_PATH,
        "abi_version": _ABI_VERSION,
        "capabilities": _CAPABILITIES,
        "source_fingerprint": _SOURCE_FINGERPRINT,
        "error": _ERROR,
        "calls": calls,
        "total_calls": sum(calls.values()),
        "fallbacks": fallbacks,
        "total_fallbacks": sum(fallbacks.values()),
        "panics": _PANICS,
    }


def _on_panic(kernel: str) -> None:
    global _PANICS
    _PANICS += 1
    with _STATE_LOCK:
        if kernel not in _PANIC_LOGGED:
            _PANIC_LOGGED.add(kernel)
            log.error("surebet._native_accel: native kernel %s caught panic (SB_PANIC); falling back to Python", kernel)


def _arr_ptr(arr: array.array | None) -> int:
    if arr is None or len(arr) == 0:
        return 0
    return arr.buffer_info()[0]


def _f64_exact_ok(x: Any) -> bool:
    """Return True iff x converts to C double without precision loss (rejects bool and |int| > 2^53)."""
    tx = type(x)
    if tx is float:
        return True
    if tx is int:
        return -_INT_EXACT_F64 <= x <= _INT_EXACT_F64
    return False


def _i64_exact_ok(x: Any) -> bool:
    """Return True iff x is a genuine int (not bool) fitting in signed int64."""
    return type(x) is int and _I64_MIN <= x <= _I64_MAX


def round2_native(x: float) -> float | None:
    """Invoke native surebet_round2(x), returning None if unavailable or x is bool / |int| > 2^53."""
    fn = _fn_round2
    if fn is None or not _f64_exact_ok(x):
        return None
    return float(fn(x))


# ---------------------------------------------------------------------------
# Kernel 1: surebet_alloc_solve_grid
# ---------------------------------------------------------------------------

def alloc_solve_grid(
    n: int,
    num: list[int],
    den: list[int],
    steps: list[int],
    mins: list[int],
    maxs: list[int],
    budget: int,
    threshold_bp: int,
    has_partial_limit: int,
    partial_limit: int,
    has_forced: int,
    forced: list[int] | None,
    budget_steps_val: int,
    has_deadline: int,
    deadline_remaining_ns: int,
    has_proof_deadline: int,
    proof_remaining_ns: int,
) -> tuple[int, list[int] | None, int, int, int]:
    """Invoke native surebet_alloc_solve_grid.

    Returns ``(rc, stakes_or_None, best_z, steps_remaining, partial_rejected)``.
    If ``rc < 0`` (invalid arg / overflow / panic), caller MUST fall back to Python.
    """
    global _CALLS_ALLOC, _FALLBACKS_ALLOC
    fn = _fn_alloc
    if fn is None:
        return SB_INVALID_ARG, None, 0, budget_steps_val, 0
    if (type(n) is not int or not (2 <= n <= 4)
            or len(num) < n or len(den) < n or len(steps) < n or len(mins) < n or len(maxs) < n
            or not (_i64_exact_ok(budget) and _i64_exact_ok(threshold_bp)
                    and _i64_exact_ok(partial_limit) and _i64_exact_ok(budget_steps_val)
                    and _i64_exact_ok(deadline_remaining_ns) and _i64_exact_ok(proof_remaining_ns))):
        _FALLBACKS_ALLOC += 1
        return SB_INVALID_ARG, None, 0, budget_steps_val, 0
    for i in range(n):
        if not (_i64_exact_ok(num[i]) and _i64_exact_ok(den[i]) and _i64_exact_ok(steps[i])
                and _i64_exact_ok(mins[i]) and _i64_exact_ok(maxs[i])):
            _FALLBACKS_ALLOC += 1
            return SB_OVERFLOW, None, 0, budget_steps_val, 0
    if has_forced:
        if forced is None or len(forced) < n:
            _FALLBACKS_ALLOC += 1
            return SB_INVALID_ARG, None, 0, budget_steps_val, 0
        for i in range(n):
            fi = forced[i]
            if type(fi) is not int or not (_I32_MIN <= fi <= _I32_MAX):
                _FALLBACKS_ALLOC += 1
                return SB_INVALID_ARG, None, 0, budget_steps_val, 0

    sc = _scratch()
    inp = sc.alloc_in
    inp.n = n
    inp.has_partial_limit = has_partial_limit
    inp.has_forced = has_forced
    inp.has_proof_deadline = has_proof_deadline
    inp.has_deadline = has_deadline
    for i in range(n):
        inp.num[i] = num[i]
        inp.den[i] = den[i]
        inp.steps[i] = steps[i]
        inp.mins[i] = mins[i]
        inp.maxs[i] = maxs[i]
    for i in range(n, 4):
        inp.num[i] = 0
        inp.den[i] = 0
        inp.steps[i] = 0
        inp.mins[i] = 0
        inp.maxs[i] = 0
    inp.budget = budget
    inp.threshold_bp = threshold_bp
    inp.partial_limit = partial_limit
    if has_forced and forced is not None:
        for i in range(n):
            inp.forced[i] = forced[i]
        for i in range(n, 4):
            inp.forced[i] = 0
    else:
        inp.forced[0] = inp.forced[1] = inp.forced[2] = inp.forced[3] = 0
    inp.budget_steps = budget_steps_val
    inp.deadline_remaining_ns = deadline_remaining_ns
    inp.proof_remaining_ns = proof_remaining_ns

    _CALLS_ALLOC += 1
    rc = fn(sc.alloc_in_p, sc.alloc_out_p)
    if rc < 0:
        _FALLBACKS_ALLOC += 1
        if rc == SB_PANIC:
            _on_panic("alloc_solve_grid")
        return rc, None, 0, budget_steps_val, 0

    out = sc.alloc_out
    if rc == SB_OK and out.found:
        stakes = [int(out.stakes[i]) for i in range(n)]
        return rc, stakes, int(out.best_z), int(out.steps_remaining), int(out.partial_rejected)
    return rc, None, 0, int(out.steps_remaining), int(out.partial_rejected)


# ---------------------------------------------------------------------------
# Kernel 2a: surebet_calc_stakes
# ---------------------------------------------------------------------------

def calc_stakes_native(
    prices: list[float] | tuple[float, ...],
    total_stake: float,
    round_to: float,
) -> tuple[float, list[float]] | None:
    """Invoke native surebet_calc_stakes. Returns (profit_pct, stakes) or None on fallback."""
    global _CALLS_STAKES, _FALLBACKS_STAKES
    fn = _fn_calc_stakes
    if fn is None:
        return None
    n = len(prices)
    if n == 0:
        return None
    if not (_f64_exact_ok(total_stake) and _f64_exact_ok(round_to)):
        _FALLBACKS_STAKES += 1
        return None
    sc = _scratch()
    if n <= 16:
        cs_in = sc.cs_in
        for i in range(n):
            p = prices[i]
            if type(p) is not float and not (type(p) is int and -_INT_EXACT_F64 <= p <= _INT_EXACT_F64):
                _FALLBACKS_STAKES += 1
                return None
            cs_in[i] = p
        _CALLS_STAKES += 1
        rc = fn(sc.cs_in_p, n, total_stake, round_to, sc.cs_profit_p, sc.cs_out_p)
        if rc != SB_OK:
            _FALLBACKS_STAKES += 1
            if rc == SB_PANIC:
                _on_panic("calc_stakes")
            return None
        cs_out = sc.cs_out
        return sc.cs_profit.value, [cs_out[i] for i in range(n)]
    for p in prices:
        if type(p) is not float and not (type(p) is int and -_INT_EXACT_F64 <= p <= _INT_EXACT_F64):
            _FALLBACKS_STAKES += 1
            return None
    in_arr = array.array(_TC_F64, prices)
    out_arr = array.array(_TC_F64, [0.0]) * n
    _CALLS_STAKES += 1
    rc = fn(in_arr.buffer_info()[0], n, total_stake, round_to, sc.cs_profit_p, out_arr.buffer_info()[0])
    if rc != SB_OK:
        _FALLBACKS_STAKES += 1
        if rc == SB_PANIC:
            _on_panic("calc_stakes")
        return None
    return sc.cs_profit.value, list(out_arr)


# ---------------------------------------------------------------------------
# Kernel 2b: surebet_find_alternative
# ---------------------------------------------------------------------------

def find_alternative_native(
    n_legs: int,
    cand_offsets: list[int],
    cand_prices: list[float],
    cand_fams: list[int],
    top_cand_idx: list[int],
    duplicate_top: int,
    total_stake: float,
    round_to: float,
    min_profit: float,
    max_profit: float,
) -> tuple[int, tuple[int, ...] | None, float, list[float] | None]:
    """Invoke native surebet_find_alternative.

    Returns ``(rc, best_cand_idx_tuple, unrounded_profit_pct, stakes_list)``.
    """
    global _CALLS_ALT, _FALLBACKS_ALT
    fn = _fn_alt
    if fn is None:
        return SB_INVALID_ARG, None, 0.0, None
    if (type(n_legs) is not int or not (2 <= n_legs <= 4)
            or len(cand_offsets) <= n_legs or len(top_cand_idx) < n_legs):
        _FALLBACKS_ALT += 1
        return SB_INVALID_ARG, None, 0.0, None
    total_cands = cand_offsets[n_legs]
    if type(total_cands) is not int or not (0 <= total_cands <= 32) or len(cand_prices) < total_cands or len(cand_fams) < total_cands:
        _FALLBACKS_ALT += 1
        return SB_INVALID_ARG, None, 0.0, None
    if not (_f64_exact_ok(total_stake) and _f64_exact_ok(round_to)
            and _f64_exact_ok(min_profit) and _f64_exact_ok(max_profit)):
        _FALLBACKS_ALT += 1
        return SB_OVERFLOW, None, 0.0, None

    sc = _scratch()
    ap = sc.alt_prices
    af = sc.alt_fams
    for i in range(total_cands):
        cp = cand_prices[i]
        if type(cp) is not float and not (type(cp) is int and -_INT_EXACT_F64 <= cp <= _INT_EXACT_F64):
            _FALLBACKS_ALT += 1
            return SB_OVERFLOW, None, 0.0, None
        ap[i] = cp
        af[i] = cand_fams[i]

    p = sc.alt_params
    p.total_stake = total_stake
    p.round_to = round_to
    p.min_profit = min_profit
    p.max_profit = max_profit
    for i in range(n_legs + 1):
        p.cand_offsets[i] = cand_offsets[i]
    for i in range(n_legs + 1, 5):
        p.cand_offsets[i] = total_cands
    for i in range(n_legs):
        p.top_cand_idx[i] = top_cand_idx[i]
    for i in range(n_legs, 4):
        p.top_cand_idx[i] = -1
    p.n_legs = n_legs
    p.duplicate_top = duplicate_top

    _CALLS_ALT += 1
    rc = fn(sc.alt_params_p, sc.alt_prices_p, sc.alt_fams_p, sc.alt_out_p)
    if rc < 0:
        _FALLBACKS_ALT += 1
        if rc == SB_PANIC:
            _on_panic("find_alternative")
        return rc, None, 0.0, None
    if rc == SB_NONE or not sc.alt_out.found:
        return SB_NONE, None, 0.0, None
    out = sc.alt_out
    idxs = tuple(int(out.best_cand_idx[i]) for i in range(n_legs))
    stakes = [out.stakes[i] for i in range(n_legs)]
    return SB_OK, idxs, out.profit_pct, stakes


# ---------------------------------------------------------------------------
# Kernel 3a: surebet_line_best
# ---------------------------------------------------------------------------

def line_best_native(
    lo: array.array,
    hi: array.array,
    top_up: array.array | None,
    top_down: array.array | None,
    up_offsets: array.array,
    up_prices: array.array,
    up_fams: array.array,
    up_eligible: array.array | None,
    down_offsets: array.array,
    down_prices: array.array,
    down_fams: array.array,
    down_eligible: array.array | None,
    total_stake: float,
    round_to: float,
    min_profit: float,
    max_profit: float,
) -> tuple[int, tuple[int, int, int, int, float, float, float, float] | None]:
    """Invoke native surebet_line_best.

    On SB_OK returns ``(SB_OK, (key_a, key_b, quote_a, quote_b, profit_pct, total_stake, stake_a, stake_b))``
    where ``profit_pct`` and ``total_stake`` are already ``round2``-rounded.
    """
    global _CALLS_LINE_BEST, _FALLBACKS_LINE_BEST
    fn = _fn_line_best
    if fn is None:
        return SB_INVALID_ARG, None

    num_keys = len(lo)
    if num_keys < 2:
        return SB_NONE, None
    if not (_f64_exact_ok(total_stake) and _f64_exact_ok(round_to)
            and _f64_exact_ok(min_profit) and _f64_exact_ok(max_profit)):
        _FALLBACKS_LINE_BEST += 1
        return SB_OVERFLOW, None

    sc = _scratch()
    p = sc.lb_params
    p.total_stake = total_stake
    p.round_to = round_to
    p.min_profit = min_profit
    p.max_profit = max_profit
    p.num_keys = num_keys
    p.num_up_quotes = len(up_prices)
    p.num_down_quotes = len(down_prices)
    p._pad = 0

    _CALLS_LINE_BEST += 1
    rc = fn(
        sc.lb_params_p,
        _arr_ptr(lo),
        _arr_ptr(hi),
        _arr_ptr(top_up),
        _arr_ptr(top_down),
        up_offsets.buffer_info()[0],
        _arr_ptr(up_prices),
        _arr_ptr(up_fams),
        _arr_ptr(up_eligible),
        down_offsets.buffer_info()[0],
        _arr_ptr(down_prices),
        _arr_ptr(down_fams),
        _arr_ptr(down_eligible),
        sc.lb_out_p,
    )
    if rc < 0:
        _FALLBACKS_LINE_BEST += 1
        if rc == SB_PANIC:
            _on_panic("line_best")
        return rc, None
    out = sc.lb_out
    if rc == SB_NONE or not out.found:
        return SB_NONE, None
    return SB_OK, (
        int(out.key_a),
        int(out.key_b),
        int(out.quote_a),
        int(out.quote_b),
        out.profit_pct,
        out.total_stake,
        out.stake_a,
        out.stake_b,
    )


# ---------------------------------------------------------------------------
# Kernel 3b: surebet_axis_chain
# ---------------------------------------------------------------------------

def axis_chain_native_small(
    n_items: int,
    lo: list[int],
    hi: list[int],
    prices: list[float],
    family_ids: list[int] | None,
    outcome_ids: list[int],
    *,
    max_legs: int,
    is_count: bool,
    mixed: bool,
    compute_stakes: bool,
    total_stake: float = 0.0,
    round_to: float = 0.0,
    min_profit: float = 0.0,
    max_profit: float = math.inf,
    prices_validated: bool = False,
) -> tuple[int, tuple[int, tuple[int, ...], float, list[float]] | None]:
    """Fast reusable-buffer wrapper for surebet_axis_chain (uses C array.fromlist instead of ctypes element loop)."""
    global _CALLS_AXIS_CHAIN, _FALLBACKS_AXIS_CHAIN
    fn = _fn_axis_chain
    if fn is None:
        return SB_INVALID_ARG, None
    if type(n_items) is not int or n_items < 0 or n_items > _U32_MAX:
        _FALLBACKS_AXIS_CHAIN += 1
        return SB_INVALID_ARG, None
    if n_items == 0:
        return SB_NONE, None
    if (lo is None or hi is None or prices is None or outcome_ids is None
            or len(lo) < n_items or len(hi) < n_items or len(prices) < n_items
            or len(outcome_ids) < n_items or (family_ids is not None and len(family_ids) < n_items)):
        _FALLBACKS_AXIS_CHAIN += 1
        return SB_INVALID_ARG, None
    if not (_f64_exact_ok(total_stake) and _f64_exact_ok(round_to)
            and _f64_exact_ok(min_profit) and _f64_exact_ok(max_profit)):
        _FALLBACKS_AXIS_CHAIN += 1
        return SB_OVERFLOW, None
    if not prices_validated:
        for pr in prices:
            if type(pr) is not float and not (type(pr) is int and -_INT_EXACT_F64 <= pr <= _INT_EXACT_F64):
                _FALLBACKS_AXIS_CHAIN += 1
                return SB_OVERFLOW, None

    sc = _scratch()
    try:
        alo = sc.ax_lo_arr
        ahi = sc.ax_hi_arr
        apr = sc.ax_pr_arr
        aoid = sc.ax_oid_arr
        del alo[:]
        del ahi[:]
        del apr[:]
        del aoid[:]
        try:
            alo.fromlist(lo)
            ahi.fromlist(hi)
            apr.fromlist(prices)
            aoid.fromlist(outcome_ids)
            if family_ids is None:
                if n_items > len(sc.ax_ones_fam):
                    sc.ax_ones_fam = array.array(_TC_U32, [1] * max(n_items, len(sc.ax_ones_fam) * 2))
                    sc.ax_ones_fam_p = sc.ax_ones_fam.buffer_info()[0]
                fam_p = sc.ax_ones_fam_p
            else:
                afam = sc.ax_fam_arr
                del afam[:]
                afam.fromlist(family_ids)
                fam_p = afam.buffer_info()[0]
        except (OverflowError, TypeError):
            _FALLBACKS_AXIS_CHAIN += 1
            return SB_OVERFLOW, None

        p = sc.ax_params
        p.total_stake = total_stake
        p.round_to = round_to
        p.min_profit = min_profit
        p.max_profit = max_profit
        p.n_items = n_items
        p.max_legs = max_legs
        p.is_count = 1 if is_count else 0
        p.mixed = 1 if mixed else 0
        p.compute_stakes = 1 if compute_stakes else 0

        _CALLS_AXIS_CHAIN += 1
        rc = fn(
            sc.ax_params_p,
            alo.buffer_info()[0],
            ahi.buffer_info()[0],
            apr.buffer_info()[0],
            fam_p,
            aoid.buffer_info()[0],
            sc.ax_out_p,
        )
        if rc < 0:
            _FALLBACKS_AXIS_CHAIN += 1
            if rc == SB_PANIC:
                _on_panic("axis_chain")
            return rc, None
        out = sc.ax_out
        if rc == SB_NONE or not out.found:
            return SB_NONE, None
        nl = int(out.n_legs)
        idxs = tuple(int(out.item_indices[i]) for i in range(nl))
        stakes = [out.stakes[i] for i in range(nl)] if compute_stakes else []
        return SB_OK, (nl, idxs, out.profit_pct, stakes)
    finally:
        if n_items > _AX_SHRINK_CAP or len(sc.ax_ones_fam) > _AX_SHRINK_CAP:
            sc.maybe_shrink_ax()


def axis_chain_native(
    lo: array.array,
    hi: array.array,
    prices: array.array,
    family_ids: array.array,
    outcome_ids: array.array,
    *,
    max_legs: int,
    is_count: bool,
    mixed: bool,
    compute_stakes: bool,
    total_stake: float = 0.0,
    round_to: float = 0.0,
    min_profit: float = 0.0,
    max_profit: float = math.inf,
) -> tuple[int, tuple[int, tuple[int, ...], float, list[float]] | None]:
    """Invoke native surebet_axis_chain.

    On SB_OK returns ``(SB_OK, (n_legs, item_indices_tuple, profit_pct, stakes_list))``
    where ``profit_pct`` is unrounded (exact ``profit`` if ``compute_stakes`` else ``_quick_profit``).
    """
    global _CALLS_AXIS_CHAIN, _FALLBACKS_AXIS_CHAIN
    fn = _fn_axis_chain
    if fn is None:
        return SB_INVALID_ARG, None
    if lo is None or hi is None or prices is None or family_ids is None or outcome_ids is None:
        _FALLBACKS_AXIS_CHAIN += 1
        return SB_INVALID_ARG, None

    n_items = len(prices)
    if n_items == 0:
        return SB_NONE, None
    if (n_items > _U32_MAX or len(lo) < n_items or len(hi) < n_items
            or len(family_ids) < n_items or len(outcome_ids) < n_items):
        _FALLBACKS_AXIS_CHAIN += 1
        return SB_INVALID_ARG, None
    if not (_f64_exact_ok(total_stake) and _f64_exact_ok(round_to)
            and _f64_exact_ok(min_profit) and _f64_exact_ok(max_profit)):
        _FALLBACKS_AXIS_CHAIN += 1
        return SB_OVERFLOW, None

    sc = _scratch()
    p = sc.ax_params
    p.total_stake = total_stake
    p.round_to = round_to
    p.min_profit = min_profit
    p.max_profit = max_profit
    p.n_items = n_items
    p.max_legs = max_legs
    p.is_count = 1 if is_count else 0
    p.mixed = 1 if mixed else 0
    p.compute_stakes = 1 if compute_stakes else 0

    _CALLS_AXIS_CHAIN += 1
    rc = fn(
        sc.ax_params_p,
        lo.buffer_info()[0],
        hi.buffer_info()[0],
        prices.buffer_info()[0],
        family_ids.buffer_info()[0],
        outcome_ids.buffer_info()[0],
        sc.ax_out_p,
    )
    if rc < 0:
        _FALLBACKS_AXIS_CHAIN += 1
        if rc == SB_PANIC:
            _on_panic("axis_chain")
        return rc, None
    out = sc.ax_out
    if rc == SB_NONE or not out.found:
        return SB_NONE, None
    nl = int(out.n_legs)
    idxs = tuple(int(out.item_indices[i]) for i in range(nl))
    stakes = [out.stakes[i] for i in range(nl)] if compute_stakes else []
    return SB_OK, (nl, idxs, out.profit_pct, stakes)


# ---------------------------------------------------------------------------
# Kernel 3c: surebet_market_batch
# ---------------------------------------------------------------------------

def market_batch_native(
    now: float,
    max_age_sec: float | None,
    total_stake: float,
    round_to: float,
    min_profit: float,
    max_profit: float,
    market_outcome_offsets: array.array,
    market_flags: array.array | None,
    outcome_quote_offsets: array.array,
    prices: array.array,
    expiries: array.array | None,
    has_expiry: array.array | None,
    updates: array.array | None,
    has_updated: array.array | None,
    family_ids: array.array,
    book_ids: array.array | None,
    book_allowed: array.array | None,
) -> tuple[int, list[tuple[int, int, tuple[int, ...], float, float, list[float], bool]] | None]:
    """Invoke native surebet_market_batch, automatically resizing output hit buffer on SB_OVERFLOW.

    Returns ``(SB_OK, hits_list)`` where each hit is
    ``(market_idx, n_legs, quote_indices, profit_pct, total_stake, stakes, overflow_legs)``
    with ``profit_pct`` and ``total_stake`` already ``round2``-rounded.
    """
    global _CALLS_MARKET_BATCH, _FALLBACKS_MARKET_BATCH
    fn = _fn_market_batch
    if fn is None:
        return SB_INVALID_ARG, None

    nm = len(market_outcome_offsets) - 1
    if nm <= 0:
        return SB_OK, []
    if (not (_f64_exact_ok(now) and _f64_exact_ok(total_stake) and _f64_exact_ok(round_to)
             and _f64_exact_ok(min_profit) and _f64_exact_ok(max_profit))
            or (max_age_sec is not None and not _f64_exact_ok(max_age_sec))):
        _FALLBACKS_MARKET_BATCH += 1
        return SB_OVERFLOW, None
    no = len(outcome_quote_offsets) - 1
    nq = len(prices)
    nb = len(book_allowed) if book_allowed is not None else 0

    sc = _scratch()
    try:
        p = sc.mb_params
        p.now = now
        p.has_max_age = 1 if max_age_sec else 0
        p.max_age_sec = float(max_age_sec) if max_age_sec else 0.0
        p.total_stake = total_stake
        p.round_to = round_to
        p.min_profit = min_profit
        p.max_profit = max_profit
        p.num_markets = nm
        p.num_outcomes = no
        p.num_quotes = nq
        p.num_books = nb

        mo_p = market_outcome_offsets.buffer_info()[0]
        mf_p = _arr_ptr(market_flags)
        oq_p = outcome_quote_offsets.buffer_info()[0]
        pr_p = _arr_ptr(prices)
        ex_p = _arr_ptr(expiries)
        he_p = _arr_ptr(has_expiry)
        up_p = _arr_ptr(updates)
        hu_p = _arr_ptr(has_updated)
        fam_p = _arr_ptr(family_ids)
        bid_p = _arr_ptr(book_ids)
        bal_p = _arr_ptr(book_allowed)

        sc.mb_count.value = 0
        _CALLS_MARKET_BATCH += 1
        rc = fn(
            sc.mb_params_p,
            mo_p, mf_p, oq_p, pr_p, ex_p, he_p, up_p, hu_p, fam_p, bid_p, bal_p,
            sc.mb_hits_p, sc.mb_hits_cap, sc.mb_count_p,
        )
        count = int(sc.mb_count.value)
        # Only resize and retry on genuine hit-buffer capacity overflow (count in (cap, nm]);
        # arithmetic SB_OVERFLOW leaves count == 0 and must fall back immediately without retry.
        if rc == SB_OVERFLOW and sc.mb_hits_cap < count <= nm:
            sc.ensure_mb_hits(count)
            sc.mb_count.value = 0
            _CALLS_MARKET_BATCH += 1
            rc = fn(
                sc.mb_params_p,
                mo_p, mf_p, oq_p, pr_p, ex_p, he_p, up_p, hu_p, fam_p, bid_p, bal_p,
                sc.mb_hits_p, sc.mb_hits_cap, sc.mb_count_p,
            )
            count = int(sc.mb_count.value)

        if rc != SB_OK:
            _FALLBACKS_MARKET_BATCH += 1
            if rc == SB_PANIC:
                _on_panic("market_batch")
            return rc, None

        if count == 0:
            return SB_OK, []

        hits_buf = sc.mb_hits
        out: list = []
        for i in range(count):
            h = hits_buf[i]
            nl = int(h.n_legs)
            ovf = bool(h.overflow_legs)
            if ovf:
                out.append((int(h.market_idx), nl, (), h.profit_pct, h.total_stake, [], True))
            else:
                qis = tuple(int(h.quote_indices[j]) for j in range(nl))
                stks = [h.stakes[j] for j in range(nl)]
                out.append((int(h.market_idx), nl, qis, h.profit_pct, h.total_stake, stks, False))
        return SB_OK, out
    finally:
        if sc.mb_hits_cap > _MB_HITS_SHRINK_CAP:
            sc.maybe_shrink_mb_hits()


# ---------------------------------------------------------------------------
# Kernel 4: surebet_native_sig_batch
# ---------------------------------------------------------------------------

def sig_batch_native(
    now: float,
    max_age_sec: float | None,
    market_outcome_offsets: array.array,
    market_ids: array.array,
    outcome_quote_offsets: array.array,
    outcome_ids: array.array,
    book_ids: array.array,
    prices: array.array,
    expiries: array.array | None,
    has_expiry: array.array | None,
    updates: array.array | None,
    has_updated: array.array | None,
    token_ids: array.array | None,
) -> tuple[bytes, int] | None:
    """Invoke native surebet_native_sig_batch.

    Returns ``(raw_digest_bytes, undated_count)`` where ``len(raw_digest_bytes) == num_markets * 16``,
    or ``None`` on error/fallback.
    """
    global _CALLS_SIG_BATCH, _FALLBACKS_SIG_BATCH
    fn = _fn_sig_batch
    if fn is None:
        return None

    nm = len(market_ids)
    if nm == 0:
        return b"", 0
    if not _f64_exact_ok(now) or (max_age_sec is not None and not _f64_exact_ok(max_age_sec)):
        _FALLBACKS_SIG_BATCH += 1
        return None

    no = len(outcome_ids)
    nq = len(prices)
    needed_bytes = nm * SB_SIG_DIGEST_BYTES

    sc = _scratch()
    try:
        sc.ensure_sig_digests(needed_bytes)

        p = sc.sig_params
        p.now = now
        p.has_max_age = 1 if max_age_sec else 0
        p.max_age_sec = float(max_age_sec) if max_age_sec else 0.0
        p.num_markets = nm
        p.num_outcomes = no
        p.num_quotes = nq

        sc.sig_undated.value = 0
        _CALLS_SIG_BATCH += 1
        rc = fn(
            sc.sig_params_p,
            market_outcome_offsets.buffer_info()[0],
            market_ids.buffer_info()[0],
            outcome_quote_offsets.buffer_info()[0],
            _arr_ptr(outcome_ids),
            _arr_ptr(book_ids),
            _arr_ptr(prices),
            _arr_ptr(expiries),
            _arr_ptr(has_expiry),
            _arr_ptr(updates),
            _arr_ptr(has_updated),
            _arr_ptr(token_ids),
            sc.sig_digests_p,
            0,  # out_valid_counts unused
            sc.sig_undated_p,
        )
        if rc != SB_OK:
            _FALLBACKS_SIG_BATCH += 1
            if rc == SB_PANIC:
                _on_panic("sig_batch")
            return None

        raw = ctypes.string_at(sc.sig_digests_p, needed_bytes)
        return raw, int(sc.sig_undated.value)
    finally:
        if sc.sig_digests_cap > _SIG_DIGESTS_SHRINK_CAP:
            sc.maybe_shrink_sig_digests()


# Initialize once at module import time according to SUREBET_NATIVE_ACCEL.
reload_from_env()
