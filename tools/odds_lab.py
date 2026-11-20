#!/usr/bin/env python3
"""Koordinačný štart Odds Inspectora; režimy offline a real sa nestretávajú."""
from __future__ import annotations

import argparse
import importlib
import logging
import os
import re
import runpy
import signal
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from threading import Event, Thread

SCRIPT = Path(__file__).resolve()
WORKTREES = SCRIPT.parents[2]
BOOKS = {
    "bet365": "bet365-ingestion",
    "tipos": "tipos-ingestion",
    "fortuna": "fortuna-native",
    "doxxbet": "doxxbet-ingestion",
    "nike": "nike-ingestion",
    "synottip": "synottip-ingestion",
    "chance": "chance-ingestion",
}
INSPECTOR = WORKTREES / "odds-inspector-history"
PARTS = (*BOOKS, "inspector")
REAL = ("fortuna", "tipos", "nike", "synottip")
REAL_SOURCES = {key: ("prematch", "live") for key in REAL if key != "synottip"}
REAL_SOURCES["synottip"] = ("live",)
# Pripájajú sa iba už existujúce lokálne exporty; launcher ich v real režime nespustí.
REAL_SOURCES["bet365"] = (r"capture-[0-9a-f]{12}-[0-9]+:(?:observed|prematch|live)",)
REAL_SOURCES["chance"] = ("prematch", "live")
UNAVAILABLE = {
    "bet365": "Blokované: chýba povolený zdroj aktuálnych kurzov.",
    "doxxbet": "Nedostupné: ohraničená E_ sonda nemá export.",
    "chance": "Blokované: natívny katalóg odmietol prístup.",
}


def ports(mode: str) -> dict[str, int]:
    base = 8870 if mode == "offline" else 8770
    return {**{key: base + i for i, key in enumerate(BOOKS, 1)}, "inspector": base + 20}


def loopback_only(event, args):
    if event == "socket.connect":
        address = args[1]
        host = address[0] if isinstance(address, tuple) else None
    elif event == "socket.getaddrinfo":
        host = args[0]
    else:
        return
    if host not in ("127.0.0.1", "::1", b"127.0.0.1", b"::1"):
        raise PermissionError("Tento proces smie nadväzovať iba loopback spojenia.")


def inspector(mode: str, port: int) -> int:
    import surebet.bookmakers

    # Rovnaký overlay ako integračná brána, ale registry vidí INFO všetkých adaptérov naraz.
    registry_dir = Path("bookmakers").absolute()
    registry_dir.mkdir()
    for key, branch in BOOKS.items():
        (registry_dir / key).symlink_to(WORKTREES / branch / "surebet" / "bookmakers" / key, target_is_directory=True)
    surebet.bookmakers.__path__.insert(0, str(registry_dir))

    from surebet.inspector import __main__ as cli, server
    from surebet.ingestion.registry import infos

    if mode == "real":
        metadata = infos()
        allowed = {f"http://127.0.0.1:{ports(mode)[key]}": (metadata[key].bookmaker, patterns)
                   for key, patterns in REAL_SOURCES.items()}

        def real_endpoints(_extra):
            return [cli.Endpoint(url, "lokálny natívny export") for url in allowed]

        cli.endpoints_from_config = real_endpoints

    class LabHub(cli.Hub):
        def _get(self, ep, path, **params):
            data, size = super()._get(ep, path, **params)
            if mode == "real" and path == "/odds/v1/sources":
                bookmaker, patterns = allowed[ep.url]
                if not isinstance(data, list) or any(
                    not isinstance(s, dict) or s.get("bookmaker") != bookmaker
                    or not any(re.fullmatch(p, str(s.get("source", ""))) for p in patterns)
                    for s in data
                ):
                    raise ValueError("Export ohlásil inú identitu alebo replay; celý vstup odmietnutý.")
            return data, size

        def books(self):
            data = super().books()
            for book in data["books"]:
                if book["bookmaker"] == "Chance":
                    book["name"] = "Chance"  # rodina ostáva Tipsport, identita v záložke nie
                if mode == "real" and not book["sources"] and book["key"] in UNAVAILABLE:
                    book["state"] = "unreachable"
                    book["endpoint_error"] = UNAVAILABLE[book["key"]]
            return data

    cli.Hub = LabHub

    # Štítok zostáva pri navigácii na históriu aj arbitráž. Originálne UI ani worktree sa nemení.
    static = Path("static").absolute()
    static.mkdir()
    for name in ("app.js", "app.css"):
        (static / name).symlink_to(server.STATIC / name)
    title = "OFFLINE REPLAY – NIE AKTUÁLNE KURZY" if mode == "offline" else "Inšpektor kurzov · REÁLNE MERANIE"
    (static / "index.html").write_text((server.STATIC / "index.html").read_text().replace("Inšpektor kurzov", title))
    server.STATIC = static
    return cli.main(["--host", "127.0.0.1", "--port", str(port), "--history-dir", "history"])


def recorded_bet365_move():
    # Rovnaký prehrávač a sanitizeované WS rámce ako regresia natívneho zberača, nie ručne zmenené ceny.
    from surebet.bookmakers.bet365.tests_hub import load, setup

    _, hub, send = setup(now=time.time())
    initial = next(r["data"] for r in load("hockey-live")
                   if r["type"] == "ws" and r["data"].startswith("\x14InPlay"))
    send("ws", socket="s1", data=initial)

    def fixture():
        return next(f for b in hub.collect() if b.source.endswith(":live") and b.health.usable
                    for f in b.fixtures if f.id == "204630463")

    before = fixture()
    for record in load("hockey-live-deltas"):
        send("ws", socket="s1", data=record["data"])
        if "L204724355-474735787_26_0\x01U|OD=9/100;" in record["data"]:
            return before, fixture()
    raise ValueError("V zázname Bet365 chýba koniec cenového prechodu.")


def replay(key: str, port: int) -> int:
    import surebet

    # Inspector dodá testovací exporter, zvyšok importov a fixtures sú z worktree zberača.
    surebet.__path__.append(str(INSPECTOR / "surebet"))
    from surebet.ingestion.contract import DELTA, Coverage, Health
    from surebet.inspector.devsource import DevSource, _shift, make_server

    package = importlib.import_module(f"surebet.bookmakers.{key}")
    records = importlib.import_module(f"{package.__name__}.tests").recorded()
    fixtures = {}
    for _, rows in records:
        for f in rows:
            identity = (f.live, f.id)
            if f.complete or identity not in fixtures or not fixtures[identity].complete:
                fixtures[identity] = f
    pending = recorded_bet365_move() if key == "bet365" else None
    if pending is not None:
        before, after = pending
        fixtures[before.live, before.id] = before
    now = time.time()
    grouped = {live: {fid: _shift(f, now - f.confirmed_at) for (mode, fid), f in fixtures.items() if mode == live}
               for live in (False, True)}
    health = Health(True, "connected", ("OFFLINE REPLAY: historický záznam, nie aktuálna ponuka",), 5)
    coverage = Coverage(gaps=("Vzorka zo záznamov; pokrytie aktuálnej ponuky nie je známe.",))
    dev = DevSource()

    def publish():
        for live, values in grouped.items():
            if values:
                name = "replay-live" if live else "replay-prematch"
                dev.publish(package.INFO.bookmaker, name, list(values.values()), health, coverage)

    publish()
    baseline = Event()
    if pending is not None:
        changes = dev.store.changes

        def watched(bookmaker, source, epoch=None, after=None, now=None):
            batch = changes(bookmaker, source, epoch, after, now)
            if batch is not None and batch.kind == DELTA and source == "replay-live":
                baseline.set()  # čitateľ už získal snímku a nadväzuje platným kurzorom
            return batch

        dev.store.changes = watched
    with make_server(dev, port=port) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        print(f"OFFLINE REPLAY {package.INFO.bookmaker}: {len(grouped[False])} PREMATCH / "
              f"{len(grouped[True])} LIVE, http://127.0.0.1:{port}/odds/v1/sources")
        while True:
            time.sleep(1)
            if pending is not None and baseline.is_set():
                _, after = pending
                grouped[after.live][after.id] = _shift(after, time.time() - after.confirmed_at)
                pending = None
            publish()


def on_stop(_sig, _frame):
    raise KeyboardInterrupt


def run_child(mode: str, part: str) -> int:
    port = ports(mode)[part]
    if part == "inspector" or mode == "offline":
        sys.addaudithook(loopback_only)
    signal.signal(signal.SIGTERM, on_stop)
    try:
        if part == "inspector":
            return inspector(mode, port)
        if mode == "offline":
            return replay(part, port)
        if part not in REAL or os.environ.get("ODDS_LAB_APPROVED") != part:
            raise SystemExit("Natívny zber vyžaduje výslovný súhlas s povoleným rozsahom.")
        if part == "synottip":
            sys.argv = ["surebet.bookmakers.synottip.probe", "--authorized", "--seconds", "90",
                        "--max-requests", "30", "--min-interval", "1", "--port", str(port)]
            runpy.run_module(sys.argv[0], run_name="__main__", alter_sys=True)
        from odds_lab_native import run

        return run(part, port)
    except KeyboardInterrupt:
        return 0


def start(mode: str, part: str, run: Path) -> subprocess.Popen:
    worktree = INSPECTOR if part == "inspector" else WORKTREES / BOOKS[part]
    cwd = run / part
    cwd.mkdir()
    env = {"HOME": str(cwd), "PATH": os.defpath, "PYTHONPATH": str(worktree), "PYTHONNOUSERSITE": "1"}
    if part == "inspector":
        env["BOOKMAKERS"] = ",".join(BOOKS)
        env["INGEST_REMOTE"] = ",".join(f"{key}=http://127.0.0.1:{ports(mode)[key]}"
                                        for key in (BOOKS if mode == "offline" else REAL_SOURCES))
    elif mode == "real":
        env["ODDS_LAB_APPROVED"] = part   # main už overil výber a --approved
        if part == "fortuna":
            env.update(FORTUNA_LIVE="1", FORTUNA_LIVE_SNAPSHOT_WORKERS="1")
    with (cwd / "process.log").open("x") as log:
        return subprocess.Popen([sys.executable, "-Bu", str(SCRIPT), "_child", mode, part], cwd=cwd, env=env,
                                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)


def stop(children):
    for proc in children:
        if proc.poll() is None:
            proc.terminate()
    deadline = time.monotonic() + 10
    for proc in children:
        try:
            proc.wait(max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("mode", choices=("offline", "real"))
    ap.add_argument("parts", nargs="*", metavar="PROCES")
    ap.add_argument("--approved", action="store_true",
                    help="potvrdené oprávnenie zdrojov aj schválený rozsah všetkých zvolených reálnych zberov")
    a = ap.parse_args()
    parts = list(dict.fromkeys(a.parts or (PARTS if a.mode == "offline" else ("inspector",))))
    if any(p not in PARTS for p in parts):
        ap.error(f"procesy: {', '.join(PARTS)}")
    if a.mode == "real":
        if unavailable := set(parts) - {"inspector", *REAL}:
            ap.error(f"V tomto meraní sa nespúšťa: {', '.join(sorted(unavailable))}. Pozri docs/odds-inspector-lab.md.")
        if any(p in REAL for p in parts) and not a.approved:
            ap.error("Najprv potvrď povolenie zdrojov aj súhlas s rozsahom zvolených zberov (--approved).")
    elif a.approved:
        ap.error("--approved patrí iba k reálnemu meraniu")

    for key, name in BOOKS.items():
        if not (WORKTREES / name / "surebet" / "bookmakers" / key / "__init__.py").is_file():
            ap.error(f"chýba worktree adaptéra: {WORKTREES / name}")
    if not (INSPECTOR / "surebet/inspector/__main__.py").is_file():
        ap.error(f"chýba worktree Inspectora: {INSPECTOR}")
    busy = []
    for part in parts:
        port = ports(a.mode)[part]
        with socket.socket() as check:
            check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                check.bind(("127.0.0.1", port))
            except OSError as exc:
                busy.append(f"{part} {port}: {exc}")
    if busy:
        ap.error("; ".join(busy))

    run = Path(tempfile.mkdtemp(prefix=f"odds-{a.mode}-")).resolve()
    print(f"{a.mode.upper()} · {run}\nDohľad PID {os.getpid()} · Ctrl+C zastaví iba tento štart", flush=True)
    if "inspector" in parts:
        print(f"Panel: http://127.0.0.1:{ports(a.mode)['inspector']}", flush=True)
    active = {}
    failed = False
    stopping = False

    def stop_requested(_sig, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop_requested)
    signal.signal(signal.SIGINT, stop_requested)
    try:
        for part in parts:
            if stopping:
                break
            active[part] = start(a.mode, part, run)
            print(f"{part}: PID {active[part].pid} · log {run / part / 'process.log'}", flush=True)
        while active and not stopping:
            for part, proc in list(active.items()):
                if (code := proc.poll()) is not None:
                    print(f"{part} skončil ({code}); log {run / part / 'process.log'}", flush=True)
                    failed |= code != 0
                    del active[part]
            time.sleep(0.25)
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        stop(list(active.values()))
    return int(failed)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if len(sys.argv) == 4 and sys.argv[1] == "_child":
        raise SystemExit(run_child(*sys.argv[2:]))
    raise SystemExit(main())
