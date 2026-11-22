"""Lokálna flotila pre zjednotený dashboard – všetko len na 127.0.0.1, žiadna stávkovka, žiadny PulseScore.

    python tools/dashboard_fleet.py            # spustí dashboard + 2 „servery“ a nechá bežať (Ctrl+C)
    python tools/dashboard_fleet.py --check    # E2E: overí zjednotenie, arbitráž, výpadok, reštarty a skončí
    python tools/dashboard_fleet.py --check --tls   # to isté, príjem dávok cez HTTPS (self-signed, openssl)

Server A exportuje DemoBetA + DemoBetB (devsource Demo), server B tie isté zápasy DemoBetA, ale len s jedným
trhom navyše (`extra-ou7.5`, complete=False). Dashboard musí ukázať zjednotenie oboch, DemoBetA ako jednu
rodinu a pri výpadku servera A prestať jeho kurzy používať. Dashboard aj publishery bežia ako skutočné
procesy (`python -m surebet.inspector`, `python -m surebet.ingestion publish`) v dočasnom adresári.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from dataclasses import replace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from surebet.inspector import devsource  # noqa: E402
from surebet.inspector.producers import ProducersFile  # noqa: E402

A, B = devsource.A, devsource.B


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Complement:
    """Tie isté zápasy DemoBetA ako Demo, ale len s trhom, ktorý server A nemá (doplnková ponuka)."""

    def __init__(self, demo: devsource.Demo, n: int = 50):
        self.demo, self.n = demo, n

    def state(self, now: float):
        out = {}
        for (bk, src), (fixtures, health, _cov) in self.demo.state(now).items():
            if bk == A:
                extra = [replace(fx, markets=(devsource._totals(7.5, 1.95, 1.9, mid="extra-ou7.5"),), complete=False)
                         for fx in fixtures[:self.n] if not fx.live]
                out[(bk, src)] = (extra, health, None)
        return out


def _export(scenario) -> tuple[devsource.DevSource, int]:
    dev, port = devsource.DevSource(), _port()
    srv = devsource.make_server(dev, port=port)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def pump():
        while True:
            devsource.pump(dev, [scenario])
            time.sleep(1.0)
    devsource.pump(dev, [scenario])
    threading.Thread(target=pump, daemon=True).start()
    return dev, port


class Fleet:
    def __init__(self, tls: bool, workdir: str | None, port: int | None):
        self.dir = workdir or tempfile.mkdtemp(prefix="dashboard-fleet-")
        self.tls = tls
        self.port, self.iport = port or _port(), _port()
        self.producers = os.path.join(self.dir, "dashboard_producers.json")
        pf = ProducersFile(self.producers)
        self.tokens = {"srvA": pf.add("srvA", [A, B], 0), "srvB": pf.add("srvB", [A], 1)}
        demo_port = _port()
        demo = devsource.Demo(demo_port, events=300)
        self.exports = {"srvA": _export(demo)[1], "srvB": _export(Complement(demo))[1]}
        self.env = {**os.environ, "PYTHONPATH": ROOT, "PYTHONDONTWRITEBYTECODE": "1"}
        for k in ("BOOKMAKERS", "PUBLISH_URL", "PUBLISH_TOKEN", "INGEST_REMOTE", "INGEST_REMOTE_TOKEN"):
            self.env.pop(k, None)
        self.cert = self.key = None
        if tls:
            self.cert, self.key = os.path.join(self.dir, "cert.pem"), os.path.join(self.dir, "key.pem")
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj",
                            "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", self.key,
                            "-out", self.cert], check=True, capture_output=True)
        self.dash = None
        self.pubs: dict[str, subprocess.Popen] = {}

    @property
    def ingest_url(self) -> str:
        return f"{'https' if self.tls else 'http'}://127.0.0.1:{self.iport}"

    def start_dashboard(self) -> None:
        cmd = [sys.executable, "-m", "surebet.inspector", "--only-export", "--port", str(self.port),
               "--ingest-port", str(self.iport), "--producers", self.producers,
               "--history-dir", os.path.join(self.dir, "history"),
               "--family", f"{A}={A}", "--family", f"{B}={B}"]
        if self.tls:
            cmd += ["--tls-cert", self.cert, "--tls-key", self.key]
        self.dash = subprocess.Popen(cmd, cwd=self.dir, env=self.env, stdout=open(os.path.join(self.dir, "dashboard.log"), "a"),
                                     stderr=subprocess.STDOUT)
        self.wait(lambda: self.get("/api/books"), 20, "dashboard sa nespustil")

    def start_publisher(self, name: str) -> None:
        env = {**self.env, "PUBLISH_TOKEN": self.tokens[name]}
        cmd = [sys.executable, "-m", "surebet.ingestion", "publish", "--dashboard", self.ingest_url, "--instance", "main",
               "--export", f"http://127.0.0.1:{self.exports[name]}"]
        if self.tls:
            cmd += ["--ca-file", self.cert]
        self.pubs[name] = subprocess.Popen(cmd, cwd=self.dir, env=env, stdout=open(os.path.join(self.dir, f"{name}.log"), "a"),
                                           stderr=subprocess.STDOUT)

    def get(self, path: str):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=5) as r:
                return json.load(r)
        except OSError:
            return None

    def post(self, path: str, body: dict) -> int:
        origin = f"http://127.0.0.1:{self.port}"
        req = urllib.request.Request(origin + path, json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "Origin": origin})
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status

    @staticmethod
    def wait(fn, timeout: float, what: str):
        t0 = time.time()
        while time.time() - t0 < timeout:
            v = fn()
            if v:
                return v, time.time() - t0
            time.sleep(0.25)
        raise AssertionError(f"{what} (po {timeout:g} s)")

    def stop(self) -> None:
        for p in [*self.pubs.values(), self.dash]:
            if p and p.poll() is None:
                p.send_signal(signal.SIGTERM)
        for p in [*self.pubs.values(), self.dash]:
            if p:
                try:
                    p.wait(10)
                except subprocess.TimeoutExpired:
                    p.kill()


def _server(f: Fleet, name: str) -> dict:
    return next((s for s in (f.get("/api/servers") or {}).get("servers", []) if s["server"] == name), {})


def _book(f: Fleet, bk: str) -> dict:
    return next((b for b in (f.get("/api/books") or {}).get("books", []) if b["bookmaker"] == bk), {})


def _both_online(f: Fleet):
    return all(_server(f, n).get("state") == "online" for n in ("srvA", "srvB"))


def check(f: Fleet) -> None:
    times = {}
    f.start_dashboard()
    for n in ("srvA", "srvB"):
        f.start_publisher(n)
    _, times["online"] = f.wait(lambda: _both_online(f), 30, "servery nie sú online")

    def union():
        rows = (f.get(f"/api/odds?bk={A}&limit=5000") or {}).get("events", [])
        two = [r for r in rows if len(r["streams"]) == 2 and r["available_streams"] == 2]
        return two[0] if two else None
    row, times["union"] = f.wait(union, 20, "žiadny zápas DemoBetA z oboch serverov")
    res = f.get(f"/api/resolution?bk={A}&fid={urllib.request.quote(row['id'])}")
    by = {m["id"]: m["stream"] for m in res["markets"]}
    assert by.get("extra-ou7.5") == "srvB/main/" + by["extra-ou7.5"].split("/", 2)[2], by
    assert any(s.startswith("srvA/") for s in by.values()), f"chýbajú trhy servera A: {by}"
    time.sleep(5)       # server A medzitým znova potvrdí svoje (complete=True) zápasy; doplnok B nesmie zmiznúť
    res = f.get(f"/api/resolution?bk={A}&fid={urllib.request.quote(row['id'])}")
    assert "extra-ou7.5" in {m["id"] for m in res["markets"]}, res.get("excluded_markets")
    book = _book(f, A)
    assert {s["server"] for s in book["sources"]} == {"srvA", "srvB"}, book["sources"]
    assert book["offering"]["state"] == "not_verified"
    elig = f.get("/api/arb")["eligibility"]
    assert elig["ok"] and sorted(elig["families"]) == [A, B], elig
    print(f"  zjednotenie: zápas {row['id']} má {len(by)} trhov z {sorted(set(by.values()))}")

    assert f.post("/api/arb/start", {}) == 200
    _, times["arb"] = f.wait(lambda: [o for o in f.get("/api/arb")["opportunities"] if o["state"] == "active"], 20,
                             "arbitráž nenašla demo príležitosť")
    opp = next(o for o in f.get("/api/arb")["opportunities"] if o["state"] == "active")
    assert len({leg["family"] for leg in opp["legs"]}) == len({leg["bookmaker"] for leg in opp["legs"]}) >= 2, opp["legs"]
    print(f"  arbitráž: {opp['profit']:.2f} % · nohy {[(leg['bookmaker'], leg['source']) for leg in opp['legs']]}")

    # výpadok servera A bez bye (kill -9): pripojenie mlčí, kurzy prestanú byť dostupné, dáta zostanú na kontrolu
    f.pubs["srvA"].kill()
    f.pubs["srvA"].wait()
    t0 = time.time()
    f.wait(lambda: _server(f, "srvA").get("state") == "stale", 30, "server A nie je stale")
    times["stale_detect"] = time.time() - t0
    f.wait(lambda: not _book(f, B).get("usable", True), 10, "DemoBetB zostal dostupný bez servera")
    elig = f.get("/api/arb")["eligibility"]
    assert not elig["ok"] and B not in elig["families"], elig
    assert _book(f, B)["coverage"]["fixtures"] > 0, "dáta mŕtveho servera zmizli"
    _, times["arb_invalid"] = f.wait(lambda: not [o for o in f.get("/api/arb")["opportunities"] if o["state"] == "active"],
                                     20, "arbitráž nezanikla po výpadku")
    print(f"  výpadok A: stale po {times['stale_detect']:.1f} s, arbitráž zanikla")

    # nový beh servera A (iný run): prijatý po STALE_SEC, pokračuje bez novej snímky ak kurzor sedí
    f.start_publisher("srvA")
    t0 = time.time()
    f.wait(lambda: _both_online(f) and _book(f, B).get("usable"), 40, "server A sa nezotavil")
    times["restart_recover"] = time.time() - t0

    # reštart dashboardu: publishery dostanú medzeru -> snímka; servers.json obnoví zoznam
    f.dash.send_signal(signal.SIGTERM)
    f.dash.wait(15)
    t0 = time.time()
    f.start_dashboard()
    f.wait(lambda: _both_online(f) and _book(f, A).get("usable") and _book(f, B).get("usable"), 40,
           "po reštarte dashboardu sa servery nezotavili")
    times["dashboard_restart_recover"] = time.time() - t0
    f.wait(union, 20, "zjednotenie po reštarte")
    srv = f.get("/api/servers")
    assert all(s["conflicts"] == 0 or s["server"] == "srvA" for s in srv["servers"]), srv
    print("  časy [s]:", {k: round(v, 2) for k, v in times.items()})


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--tls", action="store_true")
    ap.add_argument("--dir")
    ap.add_argument("--port", type=int, help="port dashboardu (predvolene voľný)")
    a = ap.parse_args(argv)
    f = Fleet(a.tls, a.dir, a.port)
    try:
        if a.check:
            check(f)
            print(f"dashboard_fleet: OK ({'TLS' if a.tls else 'HTTP'}; adresár {f.dir})")
            return 0
        f.start_dashboard()
        for n in ("srvA", "srvB"):
            f.start_publisher(n)
        print(f"Dashboard: http://127.0.0.1:{f.port}  príjem: {f.ingest_url}  adresár: {f.dir}  (Ctrl+C)")
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        return 0
    finally:
        f.stop()


if __name__ == "__main__":
    raise SystemExit(main())
