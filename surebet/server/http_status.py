"""Local PREMATCH response windows. Never parse error text or accumulate polls."""
from __future__ import annotations

import json
import os
import re
import stat
from contextlib import ExitStack
from pathlib import Path

from ..ingestion.registry import infos

HTTP_FRESH_SEC = 60
_LIMIT = 8 * 1024 * 1024
_FIELDS = ("responses", "http_403", "http_429")


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("ambiguous status")
    return result


def _read(root, *parts):
    """Fixed paths under the monitor's state root; no links, FIFOs or unbounded reads."""
    try:
        with ExitStack() as stack:
            flags = os.O_RDONLY | os.O_NOFOLLOW
            fd = None
            for name in (root, *parts[:-1]):
                fd = os.open(name, flags | os.O_DIRECTORY, dir_fd=fd)
                stack.callback(os.close, fd)
            # An atomic rename can unlink the old inode between open and fstat.
            # Reopen once in the pinned directory, with all checks still in force.
            for _ in range(2):
                source = os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=fd)
                stack.callback(os.close, source)
                st = os.fstat(source)
                if st.st_nlink != 0:
                    break
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > _LIMIT:
                return {}
            with os.fdopen(source, "rb", closefd=False) as stream:
                data = stream.read(_LIMIT + 1)
            if len(data) != st.st_size or os.fstat(source).st_mtime_ns != st.st_mtime_ns:
                return {}
            return _mapping(json.loads(data.decode("utf-8"), object_pairs_hook=_unique))
    except (OSError, ValueError, RecursionError):
        return {}


def http_window(raw, now):
    """The same strict projection is used at the monitor and operator boundaries."""
    row = _mapping(raw)
    at, since = row.get("at"), row.get("since")
    if not (type(at) in (float, int) and type(since) in (float, int)
            and 0 < since <= at <= now and now - at < HTTP_FRESH_SEC and at - since <= 60):
        return None
    counts = {key: row.get(key) for key in _FIELDS}
    if not all(type(v) is int and 0 <= v <= 8192 for v in counts.values()):
        return None
    if not counts["responses"] or counts["http_403"] + counts["http_429"] > counts["responses"]:
        return None
    return dict(at=at, since=since, **counts)


def _from_process(window, props, now):
    pid = _mapping(window).get("pid")
    if type(pid) is int and pid > 0 and pid == props.get("MainPID") and props.get("ActiveState") == "active":
        return http_window(window, now)
    return None


def collect_http_sources(state_dir, units, prefix, clock):
    """Check each producer at read time, then expire windows at the end of I/O."""
    root = Path(state_dir)
    books = {k: info for k, info in infos().items() if info.prematch}
    result = dict.fromkeys(books)
    for key, info in books.items():
        if info.collector_mode != "native" or not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", key):
            continue
        props = units.get(f"{prefix}{key}.service", {})
        if props.get("ActiveState") != "active":
            continue
        doc = _read(root, key, "ingest_status.json")
        read_at = clock()
        book = _mapping(_mapping(doc.get("bookmakers")).get(key))
        if book.get("bookmaker") != info.bookmaker:
            continue
        adapter = _mapping(book.get("adapter"))
        lanes = [_mapping(adapter.get("prematch")).get("http"), _mapping(adapter.get("http")).get("prematch")]
        candidates = [lane for lane in lanes if isinstance(lane, dict)]
        if len(candidates) == 1:
            sample = _mapping(candidates[0].get("metrics")).get("http_window")
            result[key] = _from_process(sample, props, read_at)

    seen = set()
    for unit, props in units.items():
        match = re.fullmatch(re.escape(prefix) + r"automat@([A-Za-z0-9_-]{1,48})\.service", unit)
        if not match or props.get("ActiveState") != "active":
            continue
        doc = _read(root, "automat", match[1], "status.json")
        read_at = clock()
        windows = _mapping(doc.get("http_windows"))
        for key in books.keys() & windows.keys():
            if books[key].collector_mode != "cdp":
                continue
            sample = _from_process(windows[key], props, read_at)
            if sample:
                result[key] = None if key in seen else sample
                seen.add(key)
    checked_at = clock()
    return {key: http_window(row, checked_at) for key, row in result.items()}, checked_at
