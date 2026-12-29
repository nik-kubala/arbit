"""One metric per stack tree. Only allowlisted symbols reach persistent storage."""
from __future__ import annotations

import fcntl
import json
import math
import os
import re
import secrets
import stat
import time
from collections import Counter, defaultdict
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from html import escape
from pathlib import Path

SERVICES = ("gateway", "scanner", "inspector")
CPU_SERVICES = (*SERVICES, "fortuna")
# The description travels in both standalone artifacts; the index stays v1.
SOURCES = {
    "py-spy": ("cpu", "samples", "py-spy · active Python stacks"),
    "perf": ("cpu", "samples", "perf · CPU sampling, folded stacks"),
    "sigprof": ("cpu", "samples", "SIGPROF · Python main thread"),
    "tracemalloc": ("ram", "bytes", "tracemalloc · live Python allocations at end"),
    "memray": ("ram", "bytes", "Memray · live allocations at peak"),
    "file": ("disk", "bytes", "regular file · logical read + write · page cache included"),
    "select": ("network", "ns", "socket readability · elapsed select including timeouts"),
}
SYMBOLS = frozenset("""
    other run main replay cycle ingest pump export resolve resolve_fixture apply changes sources
    _upsert _clone_fixture _index_fixture _src_fixtures _resolve _event _make_event _rows
    _static _decide _classify _event_header_meta _availability _retime _reconfirm _classify_market
    _compose_plan wanted _pump_locked _export _chosen _market_confirmed _selection_confirmed
    iter_json _fixture_out _market_out _sem_out _batch_out _squad_out _market_in _fixture_in
    _route _pump_site_locked _freshness_update _fixture_market_expiry market_confirmed_at
    fixture_problems market_problems _bad_markets_inc _fixture_line _market_rows _market_key
    parse_markets parse_market parse_outcome parse_odds _prematch_batch _map_prematch
    _market_classification _selection decode_changes _selection_in
    _similarity _normalize _prefixes _join_many _tier3_on _hyp_select
    _copy _pair_grades _evidence_fuzzy _swap_sides _hard_veto _full _digest
    _validate validate validate_batch validate_fixture to_json from_json fixture_json market_json
    loads dumps encode iterencode decode raw_decode read write wait_readable sendall recv
    snapshot transfer scanner gateway inspector run_once _lane_run _input _diagnostic_opps
    match resolve_verified current_cohort _pair_score _sim_core _sim_normed similarity
    _decide_tier3 _hypotheses _evidence _norm_person _confirmed_groups _anchor_decisions
    _market_surebet _event_surebets find_split find_surebets classify_opportunities
    _market_batch_scan _line_pairs _axis_groups _axis_best _line_best _line_groups _chain
    _fresh_view _quick_profit _fresh _family_leaders _cross_dnb _cross_ot _static_needed
    _leg_payouts required_outcomes calc_stakes best_quote _row_view _filt_view
    parse normalize candidates compute execute fetchall commit replace deepcopy
    malloc free memcpy memset PyObject_Malloc PyObject_Free _PyEval_EvalFrameDefault
""".split())
# tracemalloc has file/line, no function names. Only known source files get a site label.
FILES = frozenset("""
    store.py bridge.py contract.py gateway.py resolve.py arb.py arb_history.py models.py
    matcher.py arbitrage.py incremental.py incremental_match.py markets.py identity.py
    wire.py vectors.py adapter.py confidence.py publication.py replay.py
    encoder.py decoder.py dataclasses.py
""".split())
MAX_WEIGHT = 2**53 - 1
MAX_INDEX = 1 << 20


class EmptyProfile(ValueError):
    """No measurement is available; publishing zero would be misleading."""


def _safe(symbol: str) -> bool:
    if symbol in SYMBOLS:
        return True
    name, _, line = symbol.partition(":")
    return name in FILES and re.fullmatch(r"[1-9][0-9]{0,4}", line) is not None


class Profile:
    def __init__(self, source: str, duration: float | None = None, captured_at: str | None = None):
        if source not in SOURCES:
            raise ValueError("unknown source")
        self.source = source
        self.started = time.monotonic()
        self.captured_at = (datetime.now(timezone.utc).isoformat(timespec="seconds")
                            if captured_at is None else captured_at)
        self.duration = duration
        self.stacks: Counter[tuple[str, ...]] = Counter()

    def add(self, frames, value: int):
        if type(value) is not int or not 0 < value <= MAX_WEIGHT:
            raise ValueError("invalid weight")
        stack = tuple(name if _safe(name) else "other" for name in frames)[-24:]
        if not stack or (len(self.stacks) >= 4096 and stack not in self.stacks):
            raise ValueError("invalid or oversized stack set")
        self.stacks[stack] += value

    def stop(self):
        self.duration = time.monotonic() - self.started


def _render(profile: Profile, service: str, duration: float, offline: bool):
    kind, unit, source = SOURCES[profile.source]
    widths, leaves = Counter(), Counter()
    children = defaultdict(set)
    for stack, value in profile.stacks.items():
        # Keep the measured operation in the graph; attribute I/O to its caller
        # when that frame survived redaction.
        caller = kind in ("disk", "network") and len(stack) > 1 and stack[-2] != "other"
        leaves[stack[-2] if caller else stack[-1]] += value
        for i, symbol in enumerate(stack):
            if not _safe(symbol):
                raise ValueError("unknown symbol")
            children[stack[:i]].add(symbol)
            widths[stack[:i + 1]] += value
    total = sum(leaves.values())
    if not total:
        raise EmptyProfile
    if not 0 < total <= MAX_WEIGHT:
        raise ValueError("overflow")
    hotspots = [{"label": k, "value": v} for k, v in leaves.most_common(10)]
    height = 88 + 23 * max(map(len, widths))
    prefix = "offline / " if offline else ""
    title = escape(f"{prefix}{service} / {kind} · {total} {unit} · {duration:.3f} s")
    if offline and service == "gateway" and kind in ("disk", "network"):
        source = "synthetic Gateway export · " + source
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 {height}" '
        f'font-family="monospace" font-size="13"><title>{title}</title>',
        f'<rect width="1200" height="{height}" fill="#101620"/>',
        f'<text x="12" y="24" fill="white">{title} · {escape(profile.captured_at)}</text>',
        f'<text x="12" y="47" fill="#acc1d9">{escape(source)} · root below · frames under 1 px hidden</text>',
    ]

    def draw(parent, x):
        for name in sorted(children.get(parent, ())):
            key = parent + (name,)
            value = widths[key]
            w = value * 1176 / total
            if w >= 1:
                y = height - 23 * len(key) - 10
                hue = (sum(map(ord, name)) % 42) + (0 if kind == "cpu" else 155)
                color = "#aebac9" if name == "other" else f"hsl({hue},80%,70%)"
                text = name[:max(0, int((w - 8) / 8))]
                parts.append(
                    f'<g><title>{escape(name)}: {value} {escape(unit)}</title>'
                    f'<rect x="{x:.3f}" y="{y}" width="{w:.3f}" height="22" '
                    f'fill="{color}" stroke="#101620" stroke-width=".5"/>'
                    f'<text x="{x+4:.3f}" y="{y+16}">{escape(text)}</text></g>')
                draw(key, x)
            x += w

    draw((), 12)
    svg = "".join(parts) + "</svg>"
    html = ('<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" '
            f'content="default-src \'none\'"><title>{title}</title>{svg}')
    return svg, html, hotspots


@contextmanager
def private_directory(path: Path, *, exclude=None, lock=True):
    """Keep the directory pinned, reject symlinks at every level and Git worktrees."""
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts or ".git" in path.parts:
        raise ValueError("unsafe path")
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            st = os.fstat(fd)
            if exclude is not None and os.path.samestat(st, exclude):
                raise ValueError("recording inside output directory")
            if st.st_uid not in (0, os.geteuid()) or (st.st_mode & 0o022 and not st.st_mode & stat.S_ISVTX):
                raise ValueError("untrusted parent")
            for marker in (".git", "HEAD"):
                try:
                    os.stat(marker, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                raise ValueError("Git directory")
        st = os.fstat(fd)
        if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o700:
            raise ValueError("private output directory required")
        if lock:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)


def _validate(row):
    # Validate old entries too: never propagate foreign fields or arbitrary markup.
    if set(row) != {"id", "service", "kind", "captured_at", "duration_s", "unit", "hotspots", "svg", "html"}:
        raise ValueError("unexpected fields")
    ident = row["id"]
    duration = row["duration_s"]
    date = row["captured_at"]
    if not (
        re.fullmatch("[a-zA-Z0-9_-]{1,64}", ident)
        and row["service"] in (CPU_SERVICES if row["kind"] == "cpu" else SERVICES)
        and (row["kind"], row["unit"]) in {s[:2] for s in SOURCES.values()}
        and all(row[ext] == f"{ident}.{ext}" for ext in ("svg", "html"))
        and type(duration) in (float, int) and math.isfinite(duration) and duration > 0
        and re.fullmatch(r"[0-9T:.-]+(?:Z|\+00:00)", date)
        and datetime.fromisoformat(date).tzinfo == timezone.utc
        and isinstance(row["hotspots"], list) and 1 <= len(row["hotspots"]) <= 10
        and all(set(h) == {"label", "value"} and _safe(h["label"])
                and type(h["value"]) is int and 0 < h["value"] <= MAX_WEIGHT for h in row["hotspots"])
    ):
        raise ValueError("invalid profile")


def validate_private_file(st, limit):
    if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or not 0 < st.st_size <= limit
            or st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o600):
        raise ValueError("private bounded file required")


def _index(fd):
    try:
        index = os.open("index.json", os.O_NOFOLLOW | os.O_RDONLY | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return []
    with os.fdopen(index, "rb") as file:
        validate_private_file(os.fstat(index), MAX_INDEX)
        doc = json.loads(file.read(MAX_INDEX + 1).decode("utf-8"))
    if (set(doc) != {"version", "profiles"} or type(doc["version"]) is not int
            or doc["version"] != 1 or not isinstance(doc["profiles"], list)):
        raise ValueError("unsupported index")
    for row in doc["profiles"]:
        _validate(row)
    return doc["profiles"]


def _discard_unpublished(fd, ident, created):
    # A signal can arrive after rename but before os.replace returns. Check the
    # bounded manifest under the same lock; on uncertainty preserve the files.
    try:
        if any(row["id"] == ident for row in _index(fd)):
            return
    except Exception:
        return
    for name, original in created.items():
        with suppress(OSError):
            current = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if os.path.samestat(original, current):
                os.unlink(name, dir_fd=fd)


def publish(path: Path, service: str, profile: Profile, *, offline=False, expected_dir=None) -> dict:
    """Publish files first and atomically replace the manifest last."""
    if profile.duration is None:
        profile.stop()
    kind, unit, _ = SOURCES[profile.source]
    ident = ("offline-" if offline else "") + f"{service}-{kind}-{secrets.token_hex(10)}"
    svg, html, hotspots = _render(profile, service, profile.duration, offline)
    row = dict(id=ident, service=service, kind=kind, unit=unit, captured_at=profile.captured_at,
               duration_s=profile.duration, hotspots=hotspots, svg=ident + ".svg", html=ident + ".html")
    _validate(row)
    with private_directory(path) as fd:
        if expected_dir is not None and not os.path.samestat(expected_dir, os.fstat(fd)):
            raise ValueError("output directory changed")
        rows = _index(fd)
        data = json.dumps({"version": 1, "profiles": [row, *rows]}, allow_nan=False)
        if len(data) > MAX_INDEX or len(svg) > 2_000_000:
            raise ValueError("rotate output directory")
        tmp = ident + ".tmp"
        created = {}
        try:
            for name, body in ((row["svg"], svg), (row["html"], html), (tmp, data)):
                file = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=fd)
                try:
                    created[name] = os.fstat(file)
                    with os.fdopen(file, "w", encoding="utf-8", closefd=False) as out:
                        out.write(body)
                finally:
                    os.close(file)
            os.replace(tmp, "index.json", src_dir_fd=fd, dst_dir_fd=fd)
        except BaseException:
            _discard_unpublished(fd, ident, created)
            raise
    return row
