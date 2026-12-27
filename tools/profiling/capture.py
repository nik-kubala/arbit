"""Opt-in collectors. No service hooks, command execution or discovery of targets."""
from __future__ import annotations

import os
import select
import signal
import stat
import sys
import threading
import time
import tracemalloc
from contextlib import contextmanager
from datetime import timezone
from pathlib import Path

from .report import FILES, SYMBOLS, EmptyProfile, Profile


def _stack(frame):
    names = []
    while frame and len(names) < 24:
        name = frame.f_code.co_name
        if name not in SYMBOLS:
            file = os.path.basename(frame.f_code.co_filename)
            name = f"{file}:{frame.f_lineno}" if file in FILES else "other"
        names.append(name)
        frame = frame.f_back
    return reversed(names)


@contextmanager
def cpu():
    """25 Hz process CPU timer; Python dispatches SIGPROF on the main thread."""
    if (threading.current_thread() is not threading.main_thread() or threading.active_count() != 1
            or not hasattr(signal, "ITIMER_PROF") or any(signal.getitimer(signal.ITIMER_PROF))
            or signal.getsignal(signal.SIGPROF) != signal.SIG_DFL):
        raise RuntimeError("single-threaded replay with free SIGPROF required")
    profile = Profile("sigprof")

    def sample(_, frame):
        if frame:
            profile.add(_stack(frame), 1)

    previous = signal.signal(signal.SIGPROF, sample)
    try:
        signal.setitimer(signal.ITIMER_PROF, 0.04, 0.04)
        yield profile
    finally:
        signal.setitimer(signal.ITIMER_PROF, 0)
        signal.signal(signal.SIGPROF, previous)
        profile.stop()


def _site(frame):
    name = os.path.basename(frame.filename)
    return f"{name}:{frame.lineno}" if name in FILES else "other"


@contextmanager
def ram():
    """Live allocations made in this window. Run separately from timing tests."""
    if tracemalloc.is_tracing():
        raise RuntimeError("tracemalloc in use")
    profile = Profile("tracemalloc")
    tracemalloc.start(6)
    try:
        yield profile
        profile.stop()
        snapshot = tracemalloc.take_snapshot()
    finally:
        tracemalloc.stop()
    for stat_ in snapshot.statistics("traceback"):
        if stat_.size:
            profile.add(map(_site, stat_.traceback), stat_.size)


class IO:
    """Instrument only selected synchronous binary file operations and socket waits."""
    def __init__(self):
        self.disk = Profile("file")
        self.network = Profile("select")
        self.operations = 0

    def write(self, file, data: bytes):
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode) or not isinstance(data, bytes):
            raise ValueError("binary regular file required")
        n = file.write(data)
        self.operations += 1
        if n:
            self.disk.add(_stack(sys._getframe()), n)
        return n

    def read(self, file, size):
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise ValueError("regular file required")
        data = file.read(size)
        if not isinstance(data, bytes):
            raise ValueError("binary file required")
        self.operations += 1
        if data:
            self.disk.add(_stack(sys._getframe()), len(data))
        return data

    def wait_readable(self, sock, timeout):
        if not stat.S_ISSOCK(os.fstat(sock.fileno()).st_mode):
            raise ValueError("socket required")
        start = time.monotonic_ns()
        ready, _, _ = select.select([sock], [], [], timeout)
        elapsed = time.monotonic_ns() - start
        if elapsed:
            self.network.add(_stack(sys._getframe()), elapsed)
        return bool(ready)


def folded(stream, source, duration, captured_at=None):
    """Read py-spy raw or stackcollapse-perf on stdin, discarding paths immediately."""
    if source not in ("py-spy", "perf"):
        raise ValueError("unsupported format")
    profile = Profile(source, duration, captured_at)
    size = 0
    while raw := stream.readline(16385):
        size += len(raw)
        if len(raw) > 16384 or size > 8 * 1024 * 1024:
            raise ValueError("input too large")
        line = raw.decode("utf-8").strip()
        if not line or (source == "py-spy" and line.startswith("py-spy>")):
            continue
        stack, _, count = line.rpartition(" ")
        if not stack or not count.isascii() or not count.isdecimal() or len(count) > 16:
            raise ValueError("invalid folded stack")
        frames = stack.split(";")
        if not all(frames):
            raise ValueError("missing frame")
        symbols = (name.partition(" (")[0] for name in frames)
        profile.add((s if s in SYMBOLS else "other" for s in symbols), int(count))
    if not profile.stacks:
        raise EmptyProfile
    return profile


def memray_peak(path: Path):
    """Read an operator-provided private Memray capture in place. Never dump it."""
    import memray

    st = path.lstat()
    if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid()
            or st.st_mode & 0o077 or st.st_size > 256 << 20):
        raise ValueError("private bounded file required")
    with memray.FileReader(path) as reader:
        meta = reader.metadata
        profile = Profile("memray", (meta.end_time - meta.start_time).total_seconds(),
                          meta.start_time.astimezone(timezone.utc).isoformat())
        for record in reader.get_high_watermark_allocation_records():
            frames = record.stack_trace()
            if frames and record.size:
                profile.add((s if s in SYMBOLS else "other" for s, _, _ in reversed(frames)), record.size)
    return profile
