"""Opt-in supervisor. No arguments or enabled=false: no files, workers or listeners created."""
from __future__ import annotations

import fcntl
import functools
import json
import os
import signal
import stat
import sys
import threading
from contextlib import ExitStack
from pathlib import Path

from ..ingestion import wire
from ..server.collection_guard import APPROVAL
from .authority import Authority, BACKSTOP, Mirror, PRIMARY
from .peer import Peer
from .protocol import Channel, check_interface, client, handle, overlay, serve_peer, server
from .schema import fields, require
from .worker import Gate, Producer, Worker, admit


def _private(path):
    with Path(path).open("rb") as f:
        info = os.fstat(f.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and not info.st_mode & 0o077 and 0 < info.st_size <= 4096)
        return f.read(4097)


def _loop(stop, fn, delay):
    while not stop.is_set():
        try:
            fn()
        except Exception:
            # Never log a local source exception or relay its body. A failed
            # heartbeat cannot extend a grant; a failed pump increases lag.
            if stop.wait(1.):
                break
        stop.wait(delay)


def _serve(cfg, stack, stop):
    failover = cfg.get("protocol") == "coop/3"
    fields(cfg, "enabled", "node", "local", "peer", "interface", "port", "key_file", "wire_key_file",
           "state", "approval_file", "bookmakers_file", "sites_file", "denials_file",
           "sources", "export_port", *(("protocol", "pair_limits") if failover else ()))
    node, local, peer, port = (cfg[k] for k in ("node", "local", "peer", "port"))
    require(node in (PRIMARY, BACKSTOP) and type(port) is int and 1024 <= port <= 65535)
    overlay(local, peer)
    state = Path(cfg["state"])
    info = state.stat()
    require(state.is_absolute() and not state.is_symlink() and stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.geteuid() and not info.st_mode & 0o077)
    lock = stack.enter_context((state / "supervisor.lock").open("a"))
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    approval = Path(cfg["approval_file"])
    require(node != BACKSTOP or approval == APPROVAL)
    key = _private(cfg["key_file"])
    require(failover or not (state / "coop3.pair").exists())
    channel = Channel(key, failover=failover)
    token = _private(cfg["wire_key_file"]).decode("ascii").strip()
    require(len(token) >= 16 and token.isprintable() and token.encode() != key)
    sources = cfg["sources"]
    require(type(sources) is dict and 1 <= len(sources) <= 16)
    gate = Gate(Path(cfg["bookmakers_file"]), approval, Path(cfg["sites_file"]), Path(cfg["denials_file"]),
                {book: Path(row["stop_file"]) for book, row in sources.items()})

    def listen(srv):
        stack.callback(srv.server_close)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        stack.callback(srv.shutdown)

    export = cfg["export_port"]
    if node == BACKSTOP or export is not None:
        require(type(export) is int and 1024 <= export <= 65535
                and all(row["port"] != export for row in sources.values()))
    tasks = []
    if failover:
        check_interface(cfg["interface"])
        require(type(cfg["pair_limits"]) is dict and cfg["pair_limits"].keys() == sources.keys())
        rpc = client(local, peer, port, channel, interface=cfg["interface"]) if node == PRIMARY else None
        coordinator = Peer(node, cfg["pair_limits"], state, gate, rpc=rpc, can_refresh=gate.can_refresh)
        view, call = coordinator.view, coordinator.local
        if node == PRIMARY:
            tasks.append(coordinator.discover)
        else:
            tasks.append(functools.partial(serve_peer, stop, (local, port),
                                           lambda sock: handle(sock, channel, coordinator),
                                           peer=peer, interface=cfg["interface"]))
    elif node == BACKSTOP:
        view = Authority(state, gate, can_refresh=gate.can_refresh)
        call = functools.partial(view.call, BACKSTOP)
    else:
        call = client(local, peer, port, channel, interface=cfg["interface"])
        view = Mirror(gate, call, can_refresh=gate.can_refresh) if export is not None else None
    workers = {}
    for book, row in sources.items():
        fields(row, "port", "stream", "stop_file")
        producer = Producer(book, row["port"], row["stream"], token, pauses=failover)
        stack.callback(producer.close)
        workers[book] = Worker(book, gate, call, producer, authority=view, can_refresh=gate.can_refresh,
                               state=state, budget_wait=coordinator.budget_wait if failover else None)
    if node == BACKSTOP and not failover:
        listen(server((local, port), lambda sock: handle(sock, channel, view), peer=peer,
                      interface=cfg["interface"]))
    if export is not None:
        export_server = wire.serve(view.store, port=export, token=token, refresh=view.refresh)
        stack.callback(export_server.server_close)
        stack.callback(export_server.shutdown)
    path = state / "permit.sock"
    if path.is_socket():  # only after acquiring the exclusive state lock
        path.unlink()
    local_server = server(str(path), lambda sock: admit(sock, workers))
    stack.callback(path.unlink, missing_ok=True)
    listen(local_server)
    for w in workers.values():
        tasks.extend([w.heartbeat, w.pump])
        if isinstance(view, Mirror):
            tasks.append(functools.partial(view.sync, w.book))
    for fn in tasks:
        thread = threading.Thread(target=_loop, args=(stop, fn, .25), daemon=True)
        thread.start()
        stack.callback(thread.join, 1)
    stack.callback(stop.set)
    stop.wait()


def main(argv):
    if not argv:
        return 0
    try:
        require(len(argv) == 1)
        cfg = json.loads(Path(argv[0]).read_bytes())
        require(type(cfg) is dict and type(cfg.get("enabled")) is bool)
        if not cfg["enabled"]:
            return 0
        stop = threading.Event()
        with ExitStack() as stack:
            for sig in (signal.SIGINT, signal.SIGTERM):
                stack.callback(signal.signal, sig, signal.signal(sig, lambda *_: stop.set()))
            _serve(cfg, stack, stop)
        return 0
    except Exception:
        print("coop: STOP", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
