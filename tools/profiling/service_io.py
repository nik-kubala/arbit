"""Offline service I/O for operators. Run record() in a clean, single-core test environment.

The child has its own empty cwd, synthetic inputs and no configurable endpoints.
Network weights are client select ns against pre-rendered responses, including
server dispatch and scheduling. Disk weights are successful logical bytes
from selected Linux syscalls, including page cache. Syscall elapsed time under
strace is separate, and includes scheduling/tracing; physical IOPS are unknown.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import select
import selectors
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter, defaultdict
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from . import capture, report

T0 = 1_893_456_000.0
PAIR = ("Offline", "prematch")
WAIT_SCOPE = "client_select_prerendered"
CHILD_TIMEOUT = 60
PIPE_LIMIT = 2 << 20


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _frames(frame):
    """Keep actual application frames before applying the 24-frame limit."""
    sites, codes = [], []
    while frame:
        code = frame.f_code
        module = frame.f_globals.get("__name__", "")
        if module == __name__ and code.co_name in ("scanner", "inspector"):
            sites.append(code.co_name)
            break
        if module.startswith("surebet.") or code is capture.IO.wait_readable.__code__:
            codes.append(code)
            file = os.path.basename(code.co_filename)
            sites.append(code.co_name if code.co_name in report.SYMBOLS else
                         f"{file}:{frame.f_lineno}" if file in report.FILES else "other")
        frame = frame.f_back
    return sites[::-1], codes


@contextmanager
def _timed(info):
    wall, cpu = time.monotonic_ns(), time.thread_time_ns()
    yield
    info["cpu_ns"] += time.thread_time_ns() - cpu
    info["wall_ns"] += time.monotonic_ns() - wall


class ReaderProfile(report.Profile):
    """capture.IO calls add synchronously; recover callers above the HTTP library."""
    def __init__(self, service):
        from surebet.ingestion import wire
        from surebet.inspector.hub import Hub

        super().__init__("select")
        self.service = service
        self.wait_samples = 0
        caller = wire.RemoteAdapter._batch if service == "scanner" else Hub._pull_locked
        self.required = [capture.IO.wait_readable.__code__, wire.read_changes.__code__, caller.__code__]

    def add(self, frames, value):
        sites, codes = _frames(sys._getframe(1))
        if sites[:1] != [self.service] or [code for code in codes if code in self.required] != self.required:
            raise RuntimeError("unattributed socket wait")
        super().add(sites, value)
        self.wait_samples += 1


def _observe(stack, peer, profile, info):
    """Verify bytes and decoded envelopes on both runs; add select only when measured."""
    from surebet.ingestion import wire

    owner, recv, decode = threading.get_ident(), socket.socket.recv_into, wire.decode_changes
    io = capture.IO()
    io.network = profile
    received, decoded = bytearray(), []

    def recv_into(sock, buffer, *args, **kwargs):
        if threading.get_ident() != owner:
            return recv(sock, buffer, *args, **kwargs)
        started = time.thread_time_ns()
        if sock.getpeername() != peer or (profile and not io.wait_readable(sock, sock.gettimeout())):
            raise RuntimeError("unexpected peer or timeout")
        n = recv(sock, buffer, *args, **kwargs)
        info["recv_ops"] += 1
        # A ready select with zero elapsed time does not emit a sample.
        if profile and profile.wait_samples != info["recv_ops"]:
            raise ValueError("missing or duplicate wait sample")
        received.extend(memoryview(buffer)[:n])
        info["recv_bytes"] += n
        info["recv_cpu_ns"] += time.thread_time_ns() - started
        return n

    def decode_changes(*args, **kwargs):
        before, started = info["recv_cpu_ns"], time.thread_time_ns()
        batch, size = decode(*args, **kwargs)
        info["decode_cpu_ns"] += time.thread_time_ns() - started - (info["recv_cpu_ns"] - before)
        decoded.append((batch, size))
        info["body_bytes"] += size
        return batch, size

    stack.enter_context(patch.object(socket.socket, "recv_into", recv_into))
    stack.enter_context(patch.object(wire, "decode_changes", decode_changes))
    return received, decoded


def _batch(count, seq):
    from surebet.ingestion import contract as c

    markets = tuple(c.Market(str(m), f"Market {m}", (
        c.Selection("a", "A", 2.0 + (seq if m == 0 else m) / 100),
        c.Selection("b", "B", 1.8)), observed_at=T0) for m in range(8))
    fixtures = tuple(c.Fixture(str(i), f"Pair {i}", "soccer", T0, 120.0, markets,
                               sport="soccer", start=T0 + 3600, observed_at=T0)
                     for i in range(count))
    return c.Batch(*PAIR, "offline", seq, c.SNAPSHOT if seq == 1 else c.DELTA, T0,
                   c.Health(True, "connected", ttl=120.0), after=seq - 1 or None, fixtures=fixtures)


def _responses(count, cycles):
    """Freeze the producer clock, epoch and vector cursors before either reader starts."""
    from surebet.ingestion import vectors
    from surebet.ingestion.store import APPLIED, OddsStore

    store = OddsStore(clock=lambda: T0)
    store.id = "offline"
    basis, epoch, after, ack = {}, "", None, "-"
    for seq in range(1, cycles + 1):
        batch = _batch(count, seq)
        if store.apply(batch).status != APPLIED:
            raise ValueError("producer rejected input")
        expected = store.changes(*PAIR, epoch, after, market_level=True)
        if expected.kind != batch.kind or expected.fixtures != batch.fixtures:
            raise ValueError("producer mismatch")
        body = b"".join(vectors.encode(expected, basis)) + b"null\n"
        cursor = f"{seq:032x}"
        header = (f"HTTP/1.0 200 OK\r\nContent-Type: {vectors.MEDIA}\r\nCache-Control: no-store\r\n"
                  f"{vectors.HEADER}: {ack}:{cursor}\r\nConnection: close\r\n\r\n").encode("ascii")
        query = dict(bookmaker=PAIR[0], source=PAIR[1], mc="1")
        if after is not None:
            query.update(epoch=epoch, after=str(after))
        yield expected, query, ack, header + body, len(body)
        epoch, after, ack = expected.epoch, expected.seq, cursor


def _network(service, count, cycles, measured):
    import requests
    from surebet.ingestion import contract as c, vectors, wire
    from surebet.inspector.hub import Endpoint, Hub

    info = Counter()
    responses = list(_responses(count, cycles))

    def send(handler, store, path, query):
        handler.close_connection = True
        if (path != wire.PREFIX + "changes" or query != params
                or handler.headers.get("Accept") != wire.STREAM_MEDIA
                or handler.headers.get(vectors.HEADER) != f"{service}:{ack}"):
            return handler.send_error(400)
        handler.wfile.write(packet)

    with ExitStack() as stack:
        stack.enter_context(patch.object(wire, "respond_http", send))
        server = stack.enter_context(wire.serve(None, port=0))
        stack.callback(server.shutdown)
        peer = server.server_address
        base = "http://%s:%s" % peer
        session = stack.enter_context(requests.Session())
        session.trust_env = False
        session.max_redirects = 0
        if service == "scanner":
            book = wire.BookmakerInfo("offline", PAIR[0], "offline", "", live=False)
            adapter = wire.RemoteAdapter(book, base, http=session, timeout=5)

            def scanner():
                params = dict(bookmaker=PAIR[0], source=PAIR[1], epoch=epoch, after=after, mc="1")
                return adapter._batch(base, PAIR[1], params)
        else:
            ep = Endpoint(base, "offline")
            hub = stack.enter_context(closing(Hub([ep], {}, clock=lambda: T0, http=session,
                                                  history_dir=str(Path.cwd() / "lane"))))
            lane = hub.lane(PAIR[0])

            def inspector():
                return hub._pull_locked(ep, PAIR)

        profile = ReaderProfile(service)
        received, decoded = _observe(stack, peer, profile if measured else None, info)
        epoch, after = "", ""
        outputs, kinds, packets = [], [], []
        for expected, params, ack, packet, size in responses:
            received.clear()
            decoded.clear()
            with _timed(info):
                result = scanner() if service == "scanner" else inspector()
            if received != packet or len(decoded) != 1 or decoded[0][1] != size:
                raise ValueError("response byte mismatch")
            envelope = c.to_json(decoded[0][0])
            if _digest(envelope) != _digest(c.to_json(expected)):
                raise ValueError("response envelope mismatch")
            epoch, after = expected.epoch, expected.seq
            if service == "scanner":
                if c.to_json(result) != c.to_json(expected):
                    raise ValueError("scanner batch mismatch")
                actual = result
            else:
                actual = lane.store.changes(*PAIR)
                if not result or ep.cursor.get(PAIR) != (epoch, after) or actual.health != expected.health:
                    raise ValueError("inspector cursor or health mismatch")
            rows = c.to_json(actual)["fixtures"]
            if rows != c.to_json(expected)["fixtures"]:
                raise ValueError("fixture mismatch")
            packets.append(hashlib.sha256(received).hexdigest())
            outputs.append(_digest(envelope))
            kinds.append(decoded[0][0].kind)
        profile.stop()
        if service == "inspector":
            info["ingest_ns"] = round(lane.ingest_sec * 1e9)
            info["room_ns"] = round(lane.wait_sec * 1e9)
        if measured:
            if (not profile.stacks or not 0 < info["body_bytes"] < info["recv_bytes"]
                    or (service == "inspector" and info["body_bytes"] != lane.bytes_in)):
                raise ValueError("incomplete reader measurement")
            info["wait_samples"] = profile.wait_samples
            info["wait_path"] = [code.co_qualname for code in reversed(profile.required)]
            info["wait_scope"] = WAIT_SCOPE
            info["wait_ns"] = sum(profile.stacks.values())
            info["stacks"] = list(profile.stacks.items())
            info["captured_at"] = profile.captured_at
            info["duration"] = profile.duration
        return dict(info, digest=_digest(outputs), response_digest=_digest(packets),
                    fixtures=sum(len(b.fixtures) for b, *_ in responses), batches=kinds)


def _trace_args(path):
    """Only our child and named files. Raw numeric arguments suppress buffers/paths."""
    names = ["mark", "state.json", "state.tmp"]
    names += [db + suffix for db in ("events.db", "arb.db") for suffix in ("", "-wal", "-shm")]
    syscalls = "read,write,pread64,pwrite64,fsync,fdatasync,rename,renameat,renameat2"
    return ["strace", "-qq", "-s", "0", "-T", "-C", "-U", "calls,name",
            "-e", "trace=" + syscalls, "-e", "raw=" + syscalls,
            *(arg for name in names for arg in ("-P", str(path / name)))]


@contextmanager
def _mark(info, measured):
    """Synchronous zero-length marker writes join real call boundaries to syscall order."""
    if not measured:
        yield
        return
    from surebet import main
    from surebet.inspector.arb_history import ArbHistory
    from surebet.inspector.history import History

    targets = {fn.__code__ for fn in (main._state_write, main._write_json_atomic,
                                      History.flush, ArbHistory.write)}
    sql = {History.flush.__code__, ArbHistory._transaction.__wrapped__.__code__}
    active = [None]
    markers = info["markers"] = []

    def observe(frame, event, arg):
        code = frame.f_code
        execute = code in sql and event.startswith("c_") and arg.__name__ == "execute"
        if not execute and not (code in targets and event in ("call", "return")):
            return
        if event in ("call", "c_call"):
            sites, _ = _frames(frame)
            stage = active[-1][0] if execute else code.co_qualname
            active.append((stage, sites + (["execute"] if execute else [])))
        else:
            active.pop()
        markers.append(active[-1])
        os.write(fd, b"")

    with open("mark", "xb") as f:
        fd = info["fd"] = f.fileno()
        sys.setprofile(observe)
        try:
            yield
        finally:
            sys.setprofile(None)
    if active != [None]:
        raise ValueError("unbalanced writer calls")


WALS = {"History.flush": "events.db-wal", "ArbHistory.write": "arb.db-wal"}


def _wal_start(info, measured):
    """Observe SQLite's own open files after bootstrap, independently of strace."""
    info["wal"] = {}
    for writer, filename in WALS.items():
        path = Path.cwd() / filename
        with path.open("rb") as f:
            header = f.read(32)
        if len(header) != 32 or int.from_bytes(header[:4], "big") not in (0x377f0682, 0x377f0683):
            raise ValueError("invalid WAL header")
        info["wal"][writer] = dict(page=int.from_bytes(header[8:12], "big"), sizes=[path.stat().st_size])
        if measured:
            files = [int(p.name) for p in Path("/proc/self/fd").iterdir() if p.exists() and p.samefile(path)]
            if not files:
                raise ValueError("missing open WAL")
            info.setdefault("wal_fds", {})[writer] = files


def _disk(service, count, cycles, measured):
    if any(Path.cwd().iterdir()):
        raise FileExistsError("empty scratch directory required")
    info = Counter()
    state = Path.cwd() / "state.json"
    with ExitStack() as stack:
        if service == "scanner":
            from surebet import main

            initial = {"diagnostics": "synthetic"}
            state.write_text(json.dumps(initial), encoding="utf-8")

            def scanner(payload):
                main._state_write(state, payload)
        else:
            from surebet.inspector.arb_history import ArbHistory
            from surebet.inspector.history import History

            history = stack.enter_context(closing(History(str(Path.cwd() / "events.db"), clock=lambda: T0)))
            arb = stack.enter_context(closing(ArbHistory(str(Path.cwd() / "arb.db"), clock=lambda: T0)))
            _wal_start(info, measured)

            def inspector(rows):
                if history.flush() != count or not arb.write(rows):
                    raise ValueError("writer skipped")

        outputs = []
        stack.enter_context(_mark(info, measured))
        window = report.Profile("file")
        for i in range(cycles):
            ids = range(i * count + 1, (i + 1) * count + 1)
            at = T0 + i
            records = [{"key": f"offline:{q}", "market": "winner", "state": "active",
                        "first_seen": at, "active_since": at, "last_seen": at, "live": False,
                        "event": {"id": str(q), "sport": "soccer", "start": at + 3600},
                        "profit": 1.0, "best_profit": 1.0, "legs": []} for q in ids]
            if service == "scanner":
                payload = {"updated": at, "events": count, "surebets_count": count, "surebets": records}
                info["previous_bytes"] += state.stat().st_size
                with _timed(info):
                    scanner(payload)
                raw = state.read_bytes()
                if json.loads(raw) != {**initial, **payload} or state.with_suffix(".tmp").exists():
                    raise ValueError("atomic state mismatch")
                info["state_bytes"] += len(raw)
                outputs.append(hashlib.sha256(raw).hexdigest())
            else:
                entries = [(q, json.dumps(dict(q=q, t=at, k="price", b=PAIR[0], s=PAIR[1],
                                               f=str(q), sp="soccer", l=False, o=1.8, n=1.9))) for q in ids]
                for q, text in entries:
                    history.add((q, at, "price", PAIR[1], str(q), "soccer", 0, text))
                rows = [("A", "offline", record, {"input": {"seq": i}}) for record in records]
                with _timed(info):
                    inspector(rows)
                for writer, filename in WALS.items():
                    info["wal"][writer]["sizes"].append(Path(filename).stat().st_size)
                changes = history.since(i * count, count)
                episodes = arb.active_records("inspector", "A", since_last=at)
                saved = sorted((ep["rec"] for ep in episodes), key=lambda r: int(r["event"]["id"]))
                if (changes != entries or history.queue_view()["pending"] or
                        saved != [dict(r, score=None, meta=meta) for _, _, r, meta in rows]):
                    raise ValueError("history readback mismatch")
                info["entries"] += len(changes)
                info["episodes"] += len(saved)
                outputs.append(_digest([changes, saved]))
        window.stop()
        return dict(info, digest=_digest(outputs), cycles=cycles,
                    captured_at=window.captured_at, duration=window.duration)


def _trace_lines(trace):
    """Require the final strace count table, including calls outside our windows."""
    lines = trace.splitlines()
    start = next((i for i, line in enumerate(lines) if line.split() == ["calls", "syscall"]), None)
    if start is None or len(lines) < start + 5 or not trace.endswith("\n"):
        raise ValueError("missing syscall summary")
    counts = Counter(line.partition("(")[0] for line in lines[:start])
    if (not re.fullmatch(r"-+ +-+", lines[start + 1]) or lines[start + 1] != lines[-2]
            or lines[-1].split() != [str(start), "total"]):
        raise ValueError("incomplete syscall count")
    for line in lines[start + 2:-2]:
        count, name = line.split()
        if count != str(counts.pop(name, None)):
            raise ValueError("incorrect syscall count")
    if counts:
        raise ValueError("missing syscall count")
    return lines[:start]


def _check_wal(info, windows):
    """Only support contiguous WAL frame appends and FULL's trailing sync."""
    fds = info.pop("wal_fds", {})
    cycles = info.get("cycles", 0)
    if (not 1 <= cycles <= 8 or set(info.get("wal", {})) != WALS.keys() or set(fds) != WALS.keys()
            or len(windows) != cycles * len(WALS)):
        raise ValueError("missing WAL evidence")
    for i, (name, calls) in enumerate(windows):
        cycle, index = divmod(i, len(WALS))
        writer = tuple(WALS)[index]
        wal = info["wal"][writer]
        page, sizes = wal["page"], wal["sizes"]
        if (name != writer or not calls or len(sizes) != cycles + 1
                or not 512 <= page <= 65536 or page & (page - 1)):
            raise ValueError("invalid WAL window")
        start, end = sizes[cycle:cycle + 2]
        fd = calls[0][1]
        if (fd not in fds[writer] or not 32 <= start < end or (start - 32) % (24 + page)
                or (end - start) % (24 + page) or end - start > 100 << 20):
            raise ValueError("unsupported WAL growth")
        if writer == "ArbHistory.write":
            op, sync_fd, n, offset = calls.pop()
            if op not in ("fsync", "fdatasync") or (sync_fd, n, offset) != (fd, 0, None):
                raise ValueError("missing WAL sync")
        if len(calls) != 2 * ((end - start) // (24 + page)):
            raise ValueError("incomplete WAL trace")
        for j, call in enumerate(calls):
            size = page if j % 2 else 24
            if call != ("pwrite64", fd, size, start):
                raise ValueError("unexpected WAL write")
            start += size


def disk_profile(trace, info):
    """Exclude setup, verification, teardown and marker calls from all weights."""
    profile = report.Profile("file", info.pop("duration"), info.pop("captured_at"))
    markers, fd = info.pop("markers"), info.pop("fd")
    paths = defaultdict(Counter)
    windows = []
    inspector = "state_bytes" not in info
    stage, pos = None, 0
    for line in _trace_lines(trace):
        match = re.fullmatch(r"(\w+)\(([^)]*)\)\s+= (0x[\da-f]+|0) <(\d+)\.(\d{6})>", line)
        if not match:
            raise ValueError("invalid or failed syscall")
        op, args, result, sec, usec = match.groups()
        n = int(result, 0)
        values = [int(v, 0) for v in args.split(",")]
        if op == "write" and n == 0 and values[0] == fd:
            if pos >= len(markers) or len(values) != 3 or values[2] != 0:
                raise ValueError("unexpected marker")
            if inspector and stage is None and markers[pos]:
                windows.append((markers[pos][0], []))
            stage = markers[pos]
            pos += 1
            continue
        if stage is None:
            continue
        name, sites = stage
        if inspector:
            if (name != windows[-1][0] or sites[0] != "inspector" or sites[-1] != "execute"
                    or not ((op == "pwrite64" and len(values) == 4 and values[2] == n)
                            or (op in ("fdatasync", "fsync") and len(values) == 1 and n == 0))):
                raise ValueError("unsupported SQLite operation")
            windows[-1][1].append((op, values[0], n, values[3] if len(values) == 4 else None))
        kind = {"pread64": "read", "pwrite64": "write", "fsync": "sync", "fdatasync": "sync",
                "renameat": "rename", "renameat2": "rename"}.get(op, op)
        if kind not in ("read", "write", "sync", "rename"):
            raise ValueError("unexpected syscall")
        paths[name][kind + "_ops"] += 1
        paths[name][kind + "_ns"] += int(sec) * 10**9 + int(usec) * 1000
        if n and kind in ("read", "write"):
            paths[name][kind + "_bytes"] += n
            profile.add([*sites, kind], n)
    if pos != len(markers) or stage is not None or not profile.stacks:
        raise ValueError("incomplete syscall trace")
    if "state_bytes" in info:
        if (set(paths) != {"_state_write", "_write_json_atomic"}
                or paths["_state_write"]["read_bytes"] != info["previous_bytes"]
                or paths["_write_json_atomic"]["write_bytes"] != info["state_bytes"]
                or paths["_write_json_atomic"]["rename_ops"] != info["cycles"]):
            raise ValueError("incomplete scanner file trace")
    else:
        _check_wal(info, windows)
    info["paths"] = dict(paths)
    return profile


def _supervise():
    """PID 1 in an ephemeral namespace. Its exit tears down even detached descendants."""
    if os.getpid() != 1 or not os.geteuid() or [n for _, n in socket.if_nameindex()] != ["lo"]:
        raise RuntimeError("private unprivileged sandbox required")
    child = subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL)
    # Only this init owns/reaps the child. Never signal a PID or process group.
    # stdin is a lifeline held exclusively by the outer reader.
    with os.fdopen(os.pidfd_open(child.pid), "rb", buffering=0) as pidfd:
        ready, _, _ = select.select([0, pidfd], [], [], CHILD_TIMEOUT + 1)
        if pidfd in ready and child.wait() == 0:
            os._exit(0)
    os._exit(1)


def _bounded_output(proc, deadline):
    out, err = bytearray(), bytearray()
    with selectors.DefaultSelector() as pipes:
        pipes.register(proc.stdout, selectors.EVENT_READ, out)
        pipes.register(proc.stderr, selectors.EVENT_READ, err)
        while pipes.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not (ready := pipes.select(remaining)):
                raise TimeoutError("offline child timed out")
            for key, _ in ready:
                data = os.read(key.fd, min(65536, PIPE_LIMIT - len(key.data) + 1))
                if not data:
                    pipes.unregister(key.fd)
                elif len(key.data) + len(data) > PIPE_LIMIT:
                    raise OverflowError("offline child output limit")
                else:
                    key.data.extend(data)
    try:
        rc = proc.wait(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        raise TimeoutError("offline child timed out") from None
    if rc:
        raise RuntimeError("offline sandbox or child failed")
    return out.decode("utf-8"), err.decode("utf-8")


def _run_child(args, path):
    """No fallback to an unsupervised process when namespaces are unavailable."""
    if sys.platform != "linux" or not os.geteuid() or not hasattr(os, "pidfd_open"):
        raise RuntimeError("unprivileged Linux with pidfd required")
    repo = Path(__file__).resolve().parents[2]
    env = dict(PATH=os.defpath, HOME=str(path), TMPDIR=str(path), PHASE_B_LIVE_EXECUTION="0",
               PYTHONHASHSEED="0", PYTHONPATH="/repo")
    cmd = ["bwrap", "--unshare-all", "--unshare-user", "--as-pid-1", "--die-with-parent",
           "--cap-drop", "ALL", "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
           "--ro-bind-try", "/lib", "/lib", "--ro-bind-try", "/lib64", "/lib64",
           "--ro-bind-try", "/etc/ssl/certs", "/etc/ssl/certs", "--proc", "/proc", "--dev", "/dev",
           "--ro-bind", repo / "surebet", "/repo/surebet",
           "--ro-bind", repo / "tools/profiling", "/repo/tools/profiling"]
    if not Path(sys.prefix).is_relative_to("/usr"):
        cmd += ["--ro-bind", sys.prefix, sys.prefix]
    cmd += ["--bind", path, path, "--chdir", path, "--", sys.executable, "-B", "-c",
            "from tools.profiling.service_io import _supervise; _supervise()", *args]
    deadline = time.monotonic() + CHILD_TIMEOUT
    # Defer Ctrl-C across ownership transfer and teardown, including a second interrupt.
    blocked = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
    try:
        with subprocess.Popen(cmd, cwd=path, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, start_new_session=True) as proc:
            try:
                signal.pthread_sigmask(signal.SIG_SETMASK, blocked)
                return _bounded_output(proc, deadline)
            finally:
                signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
                proc.stdin.close()
                proc.wait()
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, blocked)


def replay(service, kind, events, cycles, *, measured=True, scratch=None):
    """Return (v1-compatible profile or None for baseline, aggregate evidence)."""
    if (service not in ("scanner", "inspector") or kind not in ("disk", "network")
            or type(events) is not int or type(cycles) is not int
            or not 10 <= events <= 200 or not 1 <= cycles <= 8 or type(measured) is not bool):
        raise ValueError("invalid offline workload")
    with tempfile.TemporaryDirectory(dir=scratch) as root:
        path = Path(root).resolve()
        if shutil.disk_usage(path).free < (9 << 30) + (100 << 20):
            raise OSError("insufficient offline scratch space")
        args = [sys.executable, "-B", "-c",
                "import json,sys; from tools.profiling.service_io import _disk,_network; "
                "run = _disk if sys.argv[1] == 'disk' else _network; "
                "print(json.dumps(run(*json.loads(sys.argv[2]))))",
                kind, json.dumps([service, events, cycles, measured])]
        if measured and kind == "disk":
            args = _trace_args(path) + args
        with report.private_directory(path, lock=False):
            stdout, stderr = _run_child(args, path)
        info = json.loads(stdout)
        if not measured:
            return None, info
        if kind == "disk":
            return disk_profile(stderr, info), info
        profile = report.Profile("select", info.pop("duration"), info.pop("captured_at"))
        for frames, weight in info.pop("stacks"):
            profile.add(frames, weight)
        return profile, info


def _check_reader(service, profile, before, info, events, cycles):
    """Recheck the surviving v1 frames as well as the child's code-object checks."""
    from surebet.ingestion import wire

    _, reader, caller = ReaderProfile(service).required

    def sites(code):
        return {f"wire.py:{line}" for _, _, line in code.co_lines() if line}

    def valid_stack(stack):
        if len(stack) < 4 or stack[1] not in callers or stack[2] not in readers:
            return False
        # A wait for HTTP headers, the first body line, or a streamed vector row.
        tail = stack[3:-1]
        return (not tail or (len(tail) in (2, 4) and tail[0] in decoder and tail[-1] in lines
                             and (len(tail) == 2 or (tail[1] == "decode" and tail[2] in fixtures))))

    # hub.py isn't a v1 symbol; its frame is deliberately redacted to "other".
    callers = sites(caller) if service == "scanner" else {"other"}
    readers = sites(reader)
    decoder, lines = sites(wire.decode_changes.__code__), sites(wire._lines.__code__)
    fixtures = {s for code in wire.decode_changes.__code__.co_consts
                if getattr(code, "co_name", None) == "fixtures" for s in sites(code)}
    if (not all(map(valid_stack, profile.stacks))
            or info.get("wait_path") != [caller.co_qualname, "read_changes", "IO.wait_readable"]
            or info.get("wait_scope") != WAIT_SCOPE
            or not 0 < info.get("recv_ops", 0) == info.get("wait_samples")
            or sum(profile.stacks.values()) != info.get("wait_ns")
            or not 0 < info.get("body_bytes", 0) < info.get("recv_bytes", 0)
            or info.get("batches") != ["snapshot"] + ["delta"] * (cycles - 1)
            or info.get("fixtures") != events * cycles
            or not re.fullmatch("[0-9a-f]{64}", info.get("response_digest", ""))
            or any(before.get(k) != info[k] for k in
                   ("batches", "fixtures", "body_bytes", "recv_bytes", "response_digest"))):
        raise ValueError("invalid reader path or response parity")


def _check_writers(service, profile, before, info, events, cycles):
    """Reconcile the published stacks with the verified per-writer byte totals."""
    paths = info.get("paths", {})
    if service == "scanner":
        keys = ("cycles", "previous_bytes", "state_bytes")
        expected = {("scanner", "other", "read"): info.get("previous_bytes"),
                    ("scanner", "other", "other", "write"): info.get("state_bytes")}
        if (paths.get("_state_write", {}).get("read_bytes") != info.get("previous_bytes")
                or paths.get("_write_json_atomic", {}).get("write_bytes") != info.get("state_bytes")
                or paths.get("_write_json_atomic", {}).get("rename_ops") != cycles):
            raise ValueError("scanner path mismatch")
    else:
        from surebet.inspector.arb_history import ArbHistory

        keys = ("cycles", "wal", "entries", "episodes")
        if (info.get("entries") != events * cycles or info.get("episodes") != events * cycles
                or set(info.get("wal", {})) != WALS.keys() or set(paths) != WALS.keys()):
            raise ValueError("inspector evidence mismatch")
        for writer, wal in info["wal"].items():
            sizes = wal["sizes"]
            if len(sizes) != cycles + 1 or sizes[-1] - sizes[0] != paths[writer]["write_bytes"]:
                raise ValueError("WAL byte mismatch")
        code = ArbHistory._transaction.__wrapped__.__code__
        sites = {f"arb_history.py:{line}" for _, _, line in code.co_lines() if line}
        expected = {("inspector", "other", "execute", "write"): paths["History.flush"]["write_bytes"]}
        for stack in profile.stacks:
            if len(stack) == 5 and stack[1] == "write" and stack[2] in sites and stack[3:] == ("execute", "write"):
                expected[stack] = paths["ArbHistory.write"]["write_bytes"]
        if len(expected) != 2 or paths["ArbHistory.write"].get("sync_ops") != cycles:
            raise ValueError("missing inspector commit")
    if (info.get("cycles") != cycles or any(info.get(k) != before.get(k) for k in keys)
            or dict(profile.stacks) != expected):
        raise ValueError("writer path or replay mismatch")


def record(output, service, kind, events, cycles, *, scratch=None):
    """Measure two fresh children, publishing only a matching offline recording."""
    with report.private_directory(output, lock=False) as fd:
        expected = os.fstat(fd)
        scratch = Path(scratch or tempfile.gettempdir()).resolve()
        if (scratch.is_relative_to(output)
                or any(not row["id"].startswith("offline-") for row in report._index(fd))):
            raise ValueError("use a separate offline output directory")
        _, before = replay(service, kind, events, cycles, measured=False, scratch=scratch)
        profile, info = replay(service, kind, events, cycles, measured=True, scratch=scratch)
        source, operations = {"disk": ("file", {"read", "write"}),
                              "network": ("select", {"wait_readable"})}[kind]
        if (not re.fullmatch("[0-9a-f]{64}", info.get("digest", "")) or info["digest"] != before.get("digest")
                or profile.source != source or not profile.stacks
                or any(s[0] != service or s[-1] not in operations for s in profile.stacks)):
            raise ValueError("invalid attribution or replay mismatch")
        if kind == "network":
            _check_reader(service, profile, before, info, events, cycles)
        else:
            _check_writers(service, profile, before, info, events, cycles)
        row = report.publish(output, service, profile, offline=True, expected_dir=expected)
    return {"profile": row, "total": sum(profile.stacks.values()), "synthetic": True,
            "baseline": before, "measured": info}


def cli():
    from .__main__ import Parser, quiet

    parser = Parser(description="Synthetic offline service I/O only", allow_abbrev=False)
    parser.add_argument("--service", choices=("scanner", "inspector"), required=True)
    parser.add_argument("--kind", choices=("network", "disk"), required=True)
    parser.add_argument("--events", type=int, default=40, help="10–200")
    parser.add_argument("--cycles", type=int, default=2, help="1–8")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        with quiet():
            result = record(args.output, args.service, args.kind, args.events, args.cycles)
    except Exception:
        sys.exit("offline replay failed; check dependencies, workload and private directories")
    print(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    cli()
