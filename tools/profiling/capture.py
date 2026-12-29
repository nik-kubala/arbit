"""Opt-in collectors. Only capture_cpu launches py-spy, against an explicit PID."""
from __future__ import annotations

import io
import os
import re
import select
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import tracemalloc
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .report import FILES, SYMBOLS, EmptyProfile, Profile, private_directory, validate_private_file

MAX_FOLDED = 8 << 20
SPY_HZ = 20
SPY_LIMIT_S = 15
SPY_RESERVE_S = 1


class IncompleteCapture(ValueError):
    """Untrusted producer output must never reach diagnostics or publication."""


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


# py-spy 0.4.4 prefers co_qualname on Python 3.11+. Only these exact methods
# can share a bucket with their co_name from the offline sampler.
_QUALIFIED = frozenset("""
    Gateway.ingest Gateway._route Gateway.pump Gateway._pump_site_locked
    Gateway._freshness_update Gateway._compose_plan
    OddsStore.apply OddsStore._upsert OddsStore.changes
    FortunaAdapter._prematch_batch FortunaAdapter._map_prematch
    JSONEncoder.encode JSONEncoder.iterencode JSONDecoder.decode JSONDecoder.raw_decode
""".split())


def _folded_symbol(frame):
    name = frame.partition(" (")[0]
    if name in _QUALIFIED:
        name = name.partition(".")[2]
    return name if name in SYMBOLS else "other"


def folded(stream, source, duration, captured_at=None):
    """Read py-spy raw or stackcollapse-perf on stdin, discarding paths immediately."""
    if source not in ("py-spy", "perf"):
        raise ValueError("unsupported format")
    profile = Profile(source, duration, captured_at)
    size = 0
    while raw := stream.readline(16385):
        size += len(raw)
        if len(raw) > 16384 or size > MAX_FOLDED:
            raise ValueError("input too large")
        line = raw.decode("utf-8").strip()
        if not line:
            continue
        if line.startswith("py-spy>"):
            raise IncompleteCapture
        stack, _, count = line.rpartition(" ")
        if not stack or not count.isascii() or not count.isdecimal() or len(count) > 16:
            raise ValueError("invalid folded stack")
        frames = stack.split(";")
        if not all(frames):
            raise ValueError("missing frame")
        profile.add(map(_folded_symbol, frames), int(count))
    if not profile.stacks:
        raise EmptyProfile
    return profile


def checked_spy(code, err, raw, minimum, elapsed, captured_at):
    """Require one successful py-spy 0.4.4 summary matching the folded weights."""
    if code != 0 or err or not minimum <= elapsed <= min(minimum + 5, SPY_LIMIT_S):
        raise IncompleteCapture
    data, marker, tail = raw.partition(b"py-spy> Wrote raw flamegraph data to '/dev/stdout'.")
    summary = re.fullmatch(
        rb"Samples: ([0-9]{1,16}) Errors: 0\.?"
        rb"(?:\s+py-spy> You can use the flamegraph\.pl script from "
        rb"https://github\.com/brendangregg/[Ff]lame[Gg]raph to generate a SVG\.?)?", tail.strip())
    if not marker or not summary:
        raise IncompleteCapture
    try:
        profile = folded(io.BytesIO(data), "py-spy", elapsed, captured_at)
    except ValueError:
        raise IncompleteCapture from None
    if int(summary[1]) != sum(profile.stacks.values()):
        raise IncompleteCapture
    return profile


def _read_spy(proc, minimum, producer_seconds, deadline):
    """Bound both pipes and elapsed time. Start the clock after the sampling banner."""
    data = bytearray()
    started = elapsed = None
    with selectors.DefaultSelector() as pipes:
        pipes.register(proc.stdout, selectors.EVENT_READ)
        pipes.register(proc.stderr, selectors.EVENT_READ)
        while pipes.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not (ready := pipes.select(remaining)):
                raise IncompleteCapture
            for key, _ in ready:
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    pipes.unregister(key.fd)
                    continue
                if key.fileobj is proc.stderr or len(data) + len(chunk) > MAX_FOLDED:
                    raise IncompleteCapture
                data.extend(chunk)
                if started is None:
                    if b"\n" not in data:
                        if len(data) > 256:
                            raise IncompleteCapture
                        continue
                    banner, _, data = data.partition(b"\n")
                    expected = (f"py-spy> Sampling process {SPY_HZ} times a second for "
                                f"{producer_seconds} seconds. Press Control-C to exit.")
                    if banner.strip() != expected.encode():
                        raise IncompleteCapture
                    started = time.monotonic()
                    captured_at = datetime.now(timezone.utc).isoformat()
                # Raw format serializes at the end of sampling. A slow write,
                # summary or process teardown cannot satisfy the time gate.
                if elapsed is None and data.strip():
                    elapsed = time.monotonic() - started
    if elapsed is None:
        raise IncompleteCapture
    code = proc.wait(timeout=max(0, deadline - time.monotonic()))
    if time.monotonic() > deadline:
        raise IncompleteCapture
    return checked_spy(code, b"", bytes(data), minimum, elapsed, captured_at)


def capture_cpu(pid: int, duration: int):
    # py-spy can emit raw data before -d seconds have elapsed since its banner.
    # The reserve extends the producer request only, never the measured window.
    producer_seconds = duration + SPY_RESERVE_S
    if pid <= 0 or duration < 1 or producer_seconds > SPY_LIMIT_S:
        raise ValueError("invalid PID or duration")
    binary = shutil.which("py-spy")
    if not binary or not os.path.isabs(binary):
        raise ImportError("py-spy unavailable")
    command = [binary, "record", "--nonblocking", "-f", "raw", "-r", str(SPY_HZ),
               "-d", str(producer_seconds), "-p", str(pid), "-o", "/dev/stdout"]
    deadline = time.monotonic() + min(duration + 5, SPY_LIMIT_S)
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, env={"LC_ALL": "C", "NO_COLOR": "1"}) as proc:
        try:
            return _read_spy(proc, duration, producer_seconds, deadline)
        except subprocess.TimeoutExpired:
            raise IncompleteCapture from None
        finally:
            if proc.poll() is None:
                proc.kill()


@contextmanager
def private_recording(path: Path, output: Path):
    """Keep the original file pinned across all native reader passes."""
    with private_directory(output, lock=False) as out:
        excluded = os.fstat(out)
        with private_directory(path.parent, exclude=excluded, lock=False) as parent:
            flags = getattr(os, "O_PATH", os.O_RDONLY | os.O_NONBLOCK)
            fd = os.open(path.name, flags | os.O_NOFOLLOW, dir_fd=parent)
            try:
                before = os.fstat(fd)
                validate_private_file(before, 256 << 20)
                # Never give FileReader a mutable pathname. Fail closed if the OS
                # doesn't expose a descriptor alias to this exact inode.
                base = "/proc/self/fd" if sys.platform == "linux" else "/dev/fd"
                alias = Path(base) / str(fd)
                if not os.path.samestat(before, alias.stat()):
                    raise ValueError("recording descriptor unavailable")
                yield alias
                with private_directory(path.parent, exclude=excluded, lock=False) as current:
                    after = os.stat(path.name, dir_fd=current, follow_symlinks=False)
                    validate_private_file(after, 256 << 20)
                    if (not os.path.samestat(os.fstat(parent), os.fstat(current))
                            or not os.path.samestat(before, after)
                            or before.st_size != after.st_size or before.st_ctime_ns != after.st_ctime_ns
                            or before.st_mtime_ns != after.st_mtime_ns):
                        raise ValueError("recording changed")
            finally:
                os.close(fd)


def memray_peak(path: Path, output: Path):
    """Read an operator-provided private Memray capture in place. Never dump it."""
    import memray

    with private_recording(path, output) as pinned, memray.FileReader(pinned) as reader:
        meta = reader.metadata
        profile = Profile("memray", (meta.end_time - meta.start_time).total_seconds(),
                          meta.start_time.astimezone(timezone.utc).isoformat())
        for record in reader.get_high_watermark_allocation_records():
            frames = record.stack_trace()
            if frames and record.size:
                profile.add((s if s in SYMBOLS else "other" for s, _, _ in reversed(frames)), record.size)
    return profile
