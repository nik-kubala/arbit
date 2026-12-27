"""Offline service I/O for operators. Run record() in a clean, single-core test environment.

The child has its own empty cwd, synthetic inputs and no configurable endpoints.
Network weights are reader select ns. Disk weights are successful logical bytes
from selected Linux syscalls, including page cache. Syscall elapsed time under
strace is separate, and includes scheduling/tracing; physical IOPS are unknown.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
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
        self.calls = Counter()
        caller = wire.RemoteAdapter._batch if service == "scanner" else Hub._pull_locked
        self.required = [capture.IO.wait_readable.__code__, wire.read_changes.__code__, caller.__code__]

    def add(self, frames, value):
        sites, codes = _frames(sys._getframe(1))
        if sites[:1] != [self.service] or [code for code in codes if code in self.required] != self.required:
            raise RuntimeError("unattributed socket wait")
        self.calls.update(code.co_qualname for code in self.required)
        super().add(sites, value)


def _observe(stack, peer, profile, info):
    """Only the calling reader thread; never the server or another connection."""
    from surebet.ingestion import wire

    owner, recv, decode = threading.get_ident(), socket.socket.recv_into, wire.decode_changes
    io = capture.IO()
    io.network = profile

    def recv_into(sock, *args, **kwargs):
        if threading.get_ident() != owner:
            return recv(sock, *args, **kwargs)
        started = time.thread_time_ns()
        if sock.getpeername() != peer or not io.wait_readable(sock, sock.gettimeout()):
            raise RuntimeError("unexpected peer or timeout")
        n = recv(sock, *args, **kwargs)
        info["recv_ops"] += 1
        info["recv_bytes"] += n
        info["recv_cpu_ns"] += time.thread_time_ns() - started
        return n

    def decode_changes(*args, **kwargs):
        before, started = info["recv_cpu_ns"], time.thread_time_ns()
        batch, size = decode(*args, **kwargs)
        info["decode_cpu_ns"] += time.thread_time_ns() - started - (info["recv_cpu_ns"] - before)
        info["body_bytes"] += size
        return batch, size

    stack.enter_context(patch.object(socket.socket, "recv_into", recv_into))
    stack.enter_context(patch.object(wire, "decode_changes", decode_changes))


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


def _network(service, count, cycles, measured):
    import requests
    from surebet.ingestion import contract as c, wire
    from surebet.ingestion.store import APPLIED, OddsStore
    from surebet.inspector.hub import Endpoint, Hub

    info = Counter()
    batches = [_batch(count, seq) for seq in range(1, cycles + 1)]
    store = OddsStore(clock=lambda: T0)
    with ExitStack() as stack:
        server = stack.enter_context(wire.serve(store, port=0))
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
        if measured:
            _observe(stack, peer, profile, info)
        epoch, after = "", ""
        outputs, kinds = [], []
        for batch in batches:
            if store.apply(batch).status != APPLIED:
                raise ValueError("producer rejected input")
            expected = store.changes(*PAIR, epoch, after or None, market_level=True)
            if expected.kind != batch.kind or expected.fixtures != batch.fixtures:
                raise ValueError("producer mismatch")
            with _timed(info):
                result = scanner() if service == "scanner" else inspector()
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
            outputs.append(_digest(rows))
            kinds.append(expected.kind)
        profile.stop()
        if service == "inspector":
            info["ingest_ns"] = round(lane.ingest_sec * 1e9)
            info["room_ns"] = round(lane.wait_sec * 1e9)
        if measured:
            if (not profile.stacks or profile.calls["read_changes"] != info["recv_ops"]
                    or not 0 < info["body_bytes"] < info["recv_bytes"]
                    or (service == "inspector" and info["body_bytes"] != lane.bytes_in)):
                raise ValueError("incomplete reader measurement")
            info["calls"] = profile.calls
            info["wait_ns"] = sum(profile.stacks.values())
            info["stacks"] = list(profile.stacks.items())
            info["captured_at"] = profile.captured_at
            info["duration"] = profile.duration
        return dict(info, digest=_digest(outputs), fixtures=sum(len(b.fixtures) for b in batches), batches=kinds)


def _trace_args(path):
    """Only our child and named files. Raw numeric arguments suppress buffers/paths."""
    names = ["mark", "state.json", "state.tmp"]
    names += [db + suffix for db in ("events.db", "arb.db") for suffix in ("", "-wal", "-shm")]
    syscalls = "read,write,pread64,pwrite64,fsync,fdatasync,rename,renameat,renameat2"
    return ["strace", "-qq", "-s", "0", "-T", "-e", "trace=" + syscalls, "-e", "raw=" + syscalls,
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


def disk_profile(trace, info):
    """Exclude setup, verification, teardown and marker calls from all weights."""
    profile = report.Profile("file", info.pop("duration"), info.pop("captured_at"))
    markers, fd = info.pop("markers"), info.pop("fd")
    paths = defaultdict(Counter)
    stage, pos = None, 0
    for line in trace.splitlines():
        match = re.fullmatch(r"(\w+)\(([^)]*)\)\s+= (0x[\da-f]+|0) <(\d+)\.(\d{6})>", line)
        if not match:
            raise ValueError("invalid or failed syscall")
        op, args, result, sec, usec = match.groups()
        n = int(result, 0)
        if op == "write" and n == 0 and int(args.split(",")[0], 0) == fd:
            if pos >= len(markers):
                raise ValueError("unexpected marker")
            stage = markers[pos]
            pos += 1
            continue
        if stage is None:
            continue
        name, sites = stage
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
    elif (set(paths) != {"History.flush", "ArbHistory.write"}
          or any(not p["write_bytes"] for p in paths.values())):
        raise ValueError("incomplete inspector file trace")
    info["paths"] = dict(paths)
    return profile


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
        repo = str(Path(__file__).resolve().parents[2])
        env = dict(PATH=os.defpath, HOME=root, TMPDIR=str(path.parent), PHASE_B_LIVE_EXECUTION="0",
                   PYTHONHASHSEED="0", PYTHONPATH=repo)
        args = [sys.executable, "-B", "-c",
                "import json,sys; from tools.profiling.service_io import _disk,_network; "
                "run = _disk if sys.argv[1] == 'disk' else _network; "
                "print(json.dumps(run(*json.loads(sys.argv[2]))))",
                kind, json.dumps([service, events, cycles, measured])]
        if measured and kind == "disk":
            args = _trace_args(path) + args
        with report.private_directory(path, lock=False):
            run = subprocess.run(args, cwd=path, env=env, stdin=subprocess.DEVNULL,
                                 capture_output=True, timeout=60, text=True)
        if run.returncode:
            raise RuntimeError(f"offline {kind} child failed (rc={run.returncode})")
        info = json.loads(run.stdout)
        if not measured:
            return None, info
        if kind == "disk":
            return disk_profile(run.stderr, info), info
        profile = report.Profile("select", info.pop("duration"), info.pop("captured_at"))
        for frames, weight in info.pop("stacks"):
            profile.add(frames, weight)
        return profile, info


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
        if (info["digest"] != before["digest"] or profile.source != source or not profile.stacks
                or any(s[0] != service or s[-1] not in operations for s in profile.stacks)):
            raise ValueError("invalid attribution or replay mismatch")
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
