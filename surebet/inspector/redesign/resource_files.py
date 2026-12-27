"""Bounded local readers for the operator dashboard. Never publish source documents."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import xml.etree.ElementTree as ET
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta
from itertools import islice
from pathlib import Path

from ...server.ram_history import MAX_FILE_BYTES
from . import bettracker_backup as backup


def number(value, maximum=2**53 - 1):
    return value if type(value) in (float, int) and 0 <= value <= maximum else None


def mapping(value):
    return value if isinstance(value, dict) else {}


@contextmanager
def directory_fd(path: Path, *, outside_git=False):
    """Pin each component, including the final directory, without following links."""
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("directory")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for component in path.parts[1:]:
            child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            if outside_git:
                if component == ".git":
                    raise ValueError("git directory")
                for marker in (".git", "HEAD"):
                    with suppress(FileNotFoundError):
                        os.stat(marker, dir_fd=fd, follow_symlinks=False)
                        raise ValueError("git directory")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _file(fd, name, limit, *, private=False):
    if "/" in name or name in (".", ".."):
        raise ValueError("filename")
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    raw_fd = os.open(name, flags, dir_fd=fd)
    try:
        info = os.fstat(raw_fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit
                or (private and not backup._is_private_file(info))):
            raise ValueError("file")
        with os.fdopen(raw_fd, "rb", closefd=False) as stream:
            yield stream
    finally:
        os.close(raw_fd)


def read_json(fd, name, limit, *, private=False):
    with _file(fd, name, limit, private=private) as stream:
        raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("oversize")
        return mapping(json.loads(raw.decode("utf-8")))


def _receipt(fd, name, names, now):
    """Evidence from publication, never a new restore or a live ledger read."""
    if any(name + suffix in names for suffix in ("-wal", "-shm", "-journal")):
        return None
    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    if not (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and backup._is_private_file(info)):
        return None
    meta = read_json(fd, name + ".meta.json", 65536, private=True)
    manifest = read_json(fd, name + ".sha256", 16384, private=True)
    result = mapping(meta.get("verify_result"))
    checks = mapping(result.get("checks"))
    required = ("path", "no_sidecars", "manifest", "size", "sha256", "restore_stage",
                "sqlite_integrity", "foreign_keys", "schema", "ledger_continuity")
    created, verified = meta.get("created_us"), meta.get("verified_at_us")
    digest = manifest.get("sha256")
    if (type(created) is int and type(verified) is int and 0 < created <= verified <= now * 1e6
            and meta.get("format_version") == backup.META_FORMAT_VERSION
            and meta.get("verified") is True and result.get("ok") is True
            and all(checks.get(key) is True for key in required)
            and result.get("error_codes") == [] and result.get("sidecars_found") == []
            and result.get("filename") == meta.get("filename") == name
            and manifest.get("created_us") == created and result.get("verified_at_us") == verified
            and manifest.get("application_id") == meta.get("application_id") == result.get("application_id") == backup.APP_ID
            and isinstance(digest, str) and re.fullmatch("[a-f0-9]{64}", digest)
            and digest == meta.get("sha256") == result.get("sha256") == result.get("expected_sha256")
            and result.get("size_bytes") == meta.get("size_bytes") == manifest.get("size") == info.st_size > 0):
        return created / 1e6
    return None


def backup_summary(directory: Path | None, now: float, retention: int | None) -> dict:
    out = dict(state="unconfigured", count=None, verified=None, latest_at=None, retention=retention)
    if not directory:
        return out
    try:
        with directory_fd(directory) as fd, os.scandir(fd) as entries:
            names = {entry.name for entry in islice(entries, 1025)}
            if len(names) > 1024 or not backup._is_private_dir(os.fstat(fd)):
                raise ValueError("unsafe directory")
            candidates = [n for n in names if not n.startswith(".") and n.endswith(backup.BACKUP_SUFFIXES)]
            receipts = []
            for name in candidates:
                with suppress(OSError, ValueError, RecursionError):
                    if (at := _receipt(fd, name, names, now)) is not None:
                        receipts.append(at)
    except (OSError, ValueError):
        return {**out, "state": "unavailable"}
    latest = max(receipts, default=None)
    state = ("empty" if not candidates else "partial" if len(receipts) != len(candidates)
             else "stale" if now - latest > backup.DEFAULT_MAX_AGE_HOURS * 3600 else "verified")
    return dict(state=state, count=len(candidates), verified=len(receipts), latest_at=latest, retention=retention)


def _rollup(hours, first, step):
    points = []
    for start in range(first, 336, step):
        group = [hours[i] for i in range(start, start + step) if i in hours]
        if not group:
            continue
        n = sum(b["n"] for b in group)
        m = sum(b["m"] for b in group)
        points.append(dict(at=max(b["at"] for b in group), samples=n,
                           minimum_mb=min((b["low"] for b in group if b["n"]), default=None),
                           available_mb=round(sum(b["av"] for b in group)/n, 1) if n else None,
                           cpu_psi=round(sum(b["cp"] for b in group)/m, 2) if m else None))
    return points


def host_history(directory: Path, now: float) -> dict[str, list[dict]]:
    """One bounded C14 pass: 48 hourly and 56 six-hour buckets, with gaps and minima."""
    since = now - 14 * 86400
    day = datetime.fromtimestamp(since).date()
    buckets = {}
    with suppress(OSError, ValueError), directory_fd(directory) as fd:
        while day <= datetime.fromtimestamp(now).date():
            filename = f"host-{day.isoformat()}.ndjson"
            day += timedelta(days=1)
            with suppress(OSError, ValueError), _file(fd, filename, MAX_FILE_BYTES) as stream:
                # The writer emits one short line per five seconds; also bound a growing file.
                for _ in range(20000):
                    line = stream.readline(512)
                    if not line or len(line) == 512:
                        break
                    try:
                        row = mapping(json.loads(line))
                    except (ValueError, RecursionError):
                        continue
                    at, av, cp = number(row.get("at")), number(row.get("av")), number(row.get("cp"), 100)
                    if at is None or not since <= at <= now or (av is None and cp is None):
                        continue
                    key = min(335, int((at - since) // 3600))
                    b = buckets.setdefault(key, dict(at=at, av=0, cp=0, n=0, m=0, low=None))
                    b["at"] = max(at, b["at"])
                    if av is not None:
                        b["av"] += av
                        b["n"] += 1
                        b["low"] = min(av, b["low"]) if b["low"] is not None else av
                    if cp is not None:
                        b["cp"] += cp
                        b["m"] += 1
    return {"48h": _rollup(buckets, 336 - 48, 1), "14d": _rollup(buckets, 0, 6)}


# S1 v1 is an optional, independent producer. Unknown labels never cross the API,
# even if they look like identifiers or originate in a profile's SVG title.
_SYMBOLS = frozenset("""
    other run main replay cycle ingest pump export resolve resolve_fixture apply changes sources
    _upsert _clone_fixture _index_fixture _src_fixtures _resolve _event _make_event _rows
    _static _decide _classify _event_header_meta _availability _retime _reconfirm _classify_market
    _compose_plan wanted _pump_locked _export _chosen _market_confirmed _selection_confirmed
    iter_json _fixture_out _market_out _sem_out _batch_out _squad_out _market_in _fixture_in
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
_FILES = frozenset("""
    store.py bridge.py contract.py gateway.py resolve.py arb.py arb_history.py models.py
    matcher.py arbitrage.py incremental.py incremental_match.py markets.py identity.py
    wire.py vectors.py adapter.py confidence.py publication.py replay.py
    encoder.py decoder.py dataclasses.py
""".split())
_UNITS = {"cpu": "samples", "ram": "bytes", "disk": "bytes", "network": "ns"}
_SOURCES = {
    "cpu": {"py-spy · active Python stacks": "py-spy", "perf · CPU sampling, folded stacks": "perf",
            "SIGPROF · Python main thread": "sigprof"},
    "ram": {"tracemalloc · live Python allocations at end": "tracemalloc",
            "Memray · live allocations at peak": "memray"},
    "disk": {"regular file · logical read + write · page cache included": "file"},
    "network": {"socket readability · elapsed select including timeouts": "select"},
}


def _symbol(value):
    if not isinstance(value, str):
        return None
    if value in _SYMBOLS:
        return value
    filename, _, line = value.partition(":")
    if filename in _FILES and re.fullmatch("[1-9][0-9]{0,4}", line):
        return value
    return None


def _graph(fd, name, kind):
    """Reconstruct geometry only. HTML, SVG attributes, styles, links and arbitrary text stay local."""
    limit = 2_000_000
    with _file(fd, name, limit, private=True) as f:
        raw = f.read(limit + 1)
    if (len(raw) > limit or b"<!" in raw or b"\0" in raw or raw.count(b"<") > 40000
            or b"xmlns:" in raw or raw.count(b"xmlns") > 1):
        raise ValueError("unsafe svg")
    root = ET.fromstring(raw.decode("utf-8"))
    if root.tag not in ("svg", "{http://www.w3.org/2000/svg}svg"):
        raise ValueError("svg")
    # S1 v1 puts provenance in the graph header, not the index. Only emit an enum.
    suffix = " · root below · frames under 1 px hidden"
    sources = [_SOURCES[kind].get(t.text.removesuffix(suffix)) for t in root.findall("{*}text")
               if t.text and t.text.endswith(suffix)]
    source = sources[0] if len(sources) == 1 else None
    out = []
    for group in root.iter():
        if "transform" in group.attrib:
            raise ValueError("unsupported transform")
        if group is not root and group.tag not in ("g", "{http://www.w3.org/2000/svg}g"):
            continue
        title = group.findtext("{*}title", "") if group is not root else ""
        for rect in group.findall("{*}rect"):
            caption = rect.findtext("{*}title", title)
            if not caption:
                continue  # background
            label = _symbol(caption.partition(": ")[0]) if len(caption) <= 128 else None
            try:
                xywh = [float(rect.get(k, "0")) for k in ("x", "y", "width", "height")]
            except (ValueError, OverflowError):
                continue
            if all(0 <= v <= 100000 for v in xywh) and min(xywh[2:]) > 0:
                if len(out) >= 2048:
                    raise ValueError("too many frames")
                out.append([*xywh, label])
    return out, source


def _profile(row, now):
    ident = row.get("id")
    duration = number(row.get("duration_s"), 86400)
    if (not isinstance(ident, str) or not re.fullmatch("[a-zA-Z0-9_-]{1,64}", ident)
            or row.get("service") not in ("gateway", "scanner", "inspector")
            or not isinstance(row.get("kind"), str) or row["kind"] not in _UNITS
            or row.get("unit") != _UNITS[row["kind"]] or not duration
            or row.get("svg") != ident + ".svg" or row.get("html") != ident + ".html"
            or not isinstance(row.get("hotspots"), list) or not 1 <= len(row["hotspots"]) <= 10
            or not isinstance(row.get("captured_at"), str)):
        return None
    try:
        stamp = datetime.fromisoformat(row["captured_at"])
        if stamp.utcoffset() != timedelta(0) or not 0 < stamp.timestamp() <= now:
            return None
    except (ValueError, OverflowError, OSError):
        return None
    spots = []
    for entry in row["hotspots"]:
        label = _symbol(mapping(entry).get("label"))
        value = number(mapping(entry).get("value"))
        if label and type(value) is int and value > 0:
            spots.append(dict(label=label, value=value))
    spots.sort(key=lambda s: -s["value"])
    key = hashlib.sha256(ident.encode("ascii")).hexdigest()[:16]
    return dict(key=key, service=row["service"], kind=row["kind"], unit=row["unit"], at=stamp.timestamp(),
                duration_s=duration, offline=ident.startswith("offline-"), source=None, hotspots=spots, frames=[])


def profile_summary(directory: Path | None, now: float) -> dict:
    if not directory:
        return {"state": "unconfigured", "items": []}
    try:
        with directory_fd(directory, outside_git=True) as fd:
            if not backup._is_private_dir(os.fstat(fd)):
                raise ValueError("unsafe directory")
            index = read_json(fd, "index.json", 1 << 20, private=True)
            rows = index.get("profiles")
            if (type(index.get("version")) is not int or index["version"] != 1
                    or not isinstance(rows, list) or len(rows) > 8192):
                raise ValueError("index")
            valid = {}
            for row in rows:
                item = _profile(mapping(row), now)
                if item and row["svg"] not in valid:
                    valid[row["svg"]] = item
            items = []
            remaining = 4096
            for name, item in sorted(valid.items(), key=lambda pair: -pair[1]["at"])[:24]:
                with suppress(OSError, ValueError, ET.ParseError, RecursionError):
                    if remaining:
                        frames, item["source"] = _graph(fd, name, item["kind"])
                        if len(frames) <= remaining:
                            item["frames"] = frames
                            remaining -= len(frames)
                items.append(item)
            partial = len(items) != len(rows) or any(not p["frames"] or not p["hotspots"] for p in items)
            state = "partial" if partial else "available" if items else "empty"
            return {"state": state, "items": items}
    except (OSError, ValueError, RecursionError):
        return {"state": "unavailable", "items": []}
