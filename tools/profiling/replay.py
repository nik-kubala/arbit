"""Bounded synthetic PREMATCH workloads. No collectors or service processes."""
from __future__ import annotations

import hashlib
import os
import resource
import socket
import sys
import tempfile
import threading
import time
from contextlib import nullcontext
from dataclasses import replace

from surebet.ingestion import bridge, contract
from surebet.ingestion.store import APPLIED, OddsStore
from surebet.inspector import resolve
from tools import scale_bench
from tools.benchmarks import bench_inspector as bench

from . import capture


def _store(events):
    fixtures, _, counts = bench.generate_workload(events, 42)
    store = OddsStore(clock=lambda: bench.T0)
    for book, rows in fixtures.items():
        batch = contract.Batch(
            book, "prematch", "offline", 1, contract.SNAPSHOT, bench.T0,
            contract.Health(True, "connected", ttl=120), fixtures=tuple(rows),
            coverage=contract.Coverage({"fixtures": len(rows)}, {}, True))
        if store.apply(batch).status != APPLIED:
            raise RuntimeError("offline snapshot rejected")
    return store, list(fixtures), counts


def gateway(store, books):
    # Normalize only the random store epoch, so separate transports can compare bytes.
    return b"\n".join(b"".join(contract.iter_json(
        replace(store.changes(book, "prematch"), epoch="offline"))) for book in books)


def inspector(store, books):
    results = []
    for book in books:
        streams = [resolve.Stream(view, view.usable, ()) for view in store.sources(book)]
        events, _ = resolve.export(resolve.resolve(streams), book, False, bench.T0)
        results.extend(events)
    return results


def scanner(sources):
    _, digest = scale_bench.cycle(sources, False, None, 1, now=bench.T0)
    return digest


def transfer(io, payload):
    # Concurrent local producer; no TCP listener, outbound connection or fixed delay.
    reader, writer = socket.socketpair()
    with reader, writer:
        reader.settimeout(5)
        writer.settimeout(5)

        def send():
            with writer:
                try:
                    writer.sendall(payload)
                except OSError:
                    # The reader observes short sends as EOF. It can also abort first.
                    return

        producer = threading.Thread(target=send)
        producer.start()
        try:
            result = bytearray()
            while len(result) < len(payload):
                if not io.wait_readable(reader, 5):
                    raise TimeoutError
                chunk = reader.recv(65536)
                if not chunk:
                    raise EOFError
                result.extend(chunk)
            return result
        finally:
            reader.close()
            producer.join(timeout=1)
            if producer.is_alive():
                raise TimeoutError("local producer did not stop")


def snapshot(io, payload):
    with tempfile.TemporaryFile() as file:
        if io.write(file, payload) != len(payload):
            raise OSError("short write")
        file.seek(0)
        return io.read(file, len(payload))


def _rss():
    if sys.platform == "linux":
        with open("/proc/self/statm", encoding="ascii") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    return None


def replay(service, kind, events, cycles):
    if kind in ("disk", "network") and service != "gateway":
        raise ValueError("transport replay is Gateway only")
    if not (10 <= events <= (120 if kind == "ram" else 400) and 1 <= cycles <= 8):
        raise ValueError("outside replay limits")
    store, books, counts = _store(events)
    info = dict(service=service, kind=kind, cycles=cycles, quotes=counts["quotes"],
                events=events, fixtures=counts["fixtures"])
    if kind in ("disk", "network"):
        payload = gateway(store, books)
        operation = snapshot if kind == "disk" else transfer
    elif service == "scanner":
        sources = [bridge.export(store, book, False, bench.T0)[0] for book in books]

    io = capture.IO()
    monitor = {"cpu": capture.cpu, "ram": capture.ram}.get(kind, nullcontext)
    start = time.monotonic_ns()
    cpu_start = time.process_time_ns()
    rss = []
    with monitor() as profile:
        for _ in range(cycles):
            if kind in ("disk", "network"):
                result = operation(io, payload)
                if result != payload:
                    raise ValueError("payload mismatch")
            elif service == "gateway":
                result = gateway(store, books)
            elif service == "inspector":
                result = inspector(store, books)
            else:
                result = scanner(sources)
            rss.append(_rss())
        cpu_ns = time.process_time_ns() - cpu_start
        elapsed = time.monotonic_ns() - start
        io.disk.stop()
        io.network.stop()
    if kind == "disk":
        profile = io.disk
        info.update(disk_ops=io.operations, disk_bytes=sum(profile.stacks.values()))
    elif kind == "network":
        profile = io.network
        info.update(socket_bytes=cycles * len(payload), wait_ns=sum(profile.stacks.values()))
    if isinstance(result, (bytes, bytearray)):
        info.update(digest=hashlib.sha256(result).hexdigest(), results=len(result))
    elif service == "scanner":
        info.update(results=result["groups"], digest=result["full_sha"])
    else:
        info.update(results=len(result))
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    info.update(cpu_ms=cpu_ns / 1e6, wall_ms=elapsed / 1e6, rss_bytes=rss,
                process_peak_bytes=peak if sys.platform == "darwin" else peak * 1024)
    return profile, info
