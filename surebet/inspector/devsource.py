"""Lokálny testovací zdroj /odds/v1 pre inšpektor – bez akejkoľvek siete k stávkovkám.

    python -m surebet.inspector.devsource                    # syntetické DemoBetA + DemoBetB (port 8771)
    python -m surebet.inspector.devsource --replay tipsport  # záznamy adaptéra z jeho tests.recorded()
    kill -HUP <pid>                                          # reštart zdroja = nová epocha (resync u čitateľa)

Demo je scenár na overenie dashboardu, nie produkčné dáta: jeden skutočný surebet, ktorý periodicky
zaniká (zmena kurzu), a pasce, ktoré arbitráž odmietnuť MUSÍ – iná čiara, iný rozsah (predĺženie),
trh bez významu, pozastavený trh, starý trh. LIVE zápasy menia kurzy, skóre, trhy a stav výberov,
zdroj DemoBetB/live má periodický výpadok. Replay posiela zápasy zo záznamov adaptéra s časmi posunutými
na teraz a deterministicky menenými kurzami; zdroj sa volá `replay-*`, aby si ho nikto nepomýlil so živým.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import importlib
import json
import logging
import signal
import threading
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlparse

from ..ingestion import wire
from ..ingestion.adapter import BatchBuilder, Item, Same
from ..ingestion.contract import (DOUBLE_CHANCE, NOT_APPLICABLE, OPEN, OVERTIME, SUSPENDED, TOTALS, WINNER,
                                  Coverage, Fixture, Health, Market, Selection, Semantics)
from ..ingestion.store import OddsStore

log = logging.getLogger(__name__)
A, B = "DemoBetA", "DemoBetB"
OK = Health(True, "connected", (), ttl=10)


def _content(fx: Fixture) -> Fixture:
    return replace(fx, confirmed_at=0.0, observed_at=0.0,
                   markets=tuple(replace(m, observed_at=0.0) for m in fx.markets))


class Stamper:
    """Posledný odoslaný stav zápasov zdroja. `observed_at` zápasu a trhu sa posunie len pri skutočnej
    zmene obsahu – nezmenený zápas sa len potvrdí (rovnaký objekt = lacné `Same`)."""

    def __init__(self):
        self._last: dict[str, tuple[Fixture, Fixture, Fixture]] = {}   # id -> (vstup, obsah, výstup)

    def stamp(self, fx: Fixture, now: float) -> Fixture:
        old = self._last.get(fx.id)
        if old is not None and old[0] is fx:
            return old[2]
        content = _content(fx)
        if old is not None and old[1] == content:
            self._last[fx.id] = (fx, content, old[2])
            return old[2]
        before = {m.id: (c, m) for c, m in zip(old[1].markets, old[2].markets)} if old else {}
        markets = []
        for c, m in zip(content.markets, fx.markets):
            hit = before.get(m.id)
            markets.append(hit[1] if hit and hit[0] == c else replace(m, observed_at=now))
        out = replace(fx, observed_at=now, markets=tuple(markets))
        self._last[fx.id] = (fx, content, out)
        return out

    def keep(self, ids: set[str]) -> None:
        for fid in [f for f in self._last if f not in ids]:
            del self._last[fid]


class DevSource:
    """OddsStore plnený ako zo skutočného adaptéra (BatchBuilder: snapshot, potom delty)."""

    def __init__(self, clock=time.time):
        self.clock = clock
        self.lock = threading.Lock()
        self.store = OddsStore(clock=clock)
        self._builders: dict[tuple[str, str], BatchBuilder] = {}
        self._stampers: dict[tuple[str, str], Stamper] = {}

    def restart(self) -> None:
        """Ako reštart procesu zberača: nový store = nová epocha, čitateľ musí prejsť na snapshot."""
        with self.lock:
            self.store = OddsStore(clock=self.clock)
            self._builders.clear()
            self._stampers.clear()
        log.info("Zdroj reštartovaný, nová epocha %s", self.store.id)

    def publish(self, bookmaker: str, source: str, fixtures: list[Fixture], health: Health = OK,
                coverage: Coverage | None = None):
        with self.lock:
            now = self.clock()
            key = (bookmaker, source)
            builder = self._builders.setdefault(key, BatchBuilder(bookmaker, source, self.clock))
            stamper = self._stampers.setdefault(key, Stamper())
            items = []
            for fx in fixtures:
                out = stamper.stamp(fx, now)
                items.append(Item(out.id, Same([out]), now, lambda out=out: replace(out, confirmed_at=now)))
            stamper.keep({fx.id for fx in fixtures})
            applied = self.store.apply(builder.build(items, health, coverage))
            if applied.resync:
                builder.reset()
            return applied

    def find(self, fid: str) -> tuple[str, str, Fixture] | None:
        for v in self.store.sources():
            for fx in v.fixtures:
                if fx.id == fid:
                    return v.bookmaker, v.source, fx
        return None


# ------------------------------------------------------------------ syntetický scenár

def _sel(sid: str, name: str, role: str | None, price: float | None, status: str = OPEN) -> Selection:
    return Selection(sid, name, price, status, role)


def _mk(mid: str, name: str, sels, sem: Semantics | None = None, type_id: str | None = None, status: str = OPEN,
        note: str | None = None, **kw) -> Market:
    return Market(mid, name, tuple(sels), type_id or mid, status, sem, note, transport="demo", **kw)


def _x12(p1: float, px: float, p2: float, mid: str = "1x2", draw_status: str = OPEN) -> Market:
    return _mk(mid, "Zápas 1X2", [_sel(f"{mid}-1", "1", "home", p1), _sel(f"{mid}-X", "X", "draw", px, draw_status),
                                  _sel(f"{mid}-2", "2", "away", p2)], Semantics(WINNER, 3), "1X2")


def _two(p1: float, p2: float, sem: Semantics, mid: str = "win", name: str = "Víťaz zápasu") -> Market:
    return _mk(mid, name, [_sel(f"{mid}-1", "1", "home", p1), _sel(f"{mid}-2", "2", "away", p2)], sem, "WIN")


def _totals(line: float, over: float, under: float, status: str = OPEN, mid: str | None = None) -> Market:
    mid = mid or f"ou{line:g}"
    return _mk(mid, f"Počet gólov {line:g}", [_sel(f"{mid}-o", f"Viac ako {line:g}", "over", over),
                                             _sel(f"{mid}-u", f"Menej ako {line:g}", "under", under)],
               Semantics(TOTALS, 2, unit="goals", line=line), "OU", status)


_WIN2 = {"icehockey": Semantics(WINNER, 2, scope=OVERTIME), "basketball": Semantics(WINNER, 2, scope=OVERTIME),
         "tennis": Semantics(WINNER, 2, scope=NOT_APPLICABLE), "esports": Semantics(WINNER, 2, scope=NOT_APPLICABLE)}
_FILLER = (("soccer", "Futbal", ("Demo liga", "Demo pohár", "Druhá liga")),
           ("icehockey", "Hokej", ("Demo extraliga", "Demo NHL")),
           ("tennis", "Tenis", ("Demo Open", "Demo Masters")),
           ("basketball", "Basketbal", ("Demo NBA",)))


def _h(*parts) -> int:
    return int(hashlib.blake2s("|".join(map(str, parts)).encode(), digest_size=4).hexdigest(), 16)


class Demo:
    def __init__(self, port: int, events: int = 200, clock=time.time):
        self.t0 = clock()
        self.port, self.events = port, events
        self.start = (int(self.t0) // 3600 + 3) * 3600      # celá hodina o 2–3 h, stabilná počas behu

    def url(self, fid: str) -> str:
        return f"http://127.0.0.1:{self.port}/event/{fid}"

    def _fx(self, fid: str, home: str, away: str, sport: str, comp: str, start: float, markets, now: float, *,
            live: bool = False, url: str | None = None, score: str | None = None, clock: str | None = None,
            max_age: float = 30.0, sport_raw: str | None = None) -> Fixture:
        return Fixture(fid, f"{home} – {away}", sport_raw or sport, now, max_age, tuple(markets), sport=sport,
                       competition=comp, competition_id=comp.lower().replace(" ", "-"), home=home, away=away,
                       start=start, live=live, url=url, score=score, clock=clock)

    def state(self, now: float) -> dict[tuple[str, str], tuple[list[Fixture], Health, Coverage | None]]:
        e = now - self.t0
        s = self.start
        # Alfa – Beta: A 2.10 + B 3.70/4.60 = surebet ~3,7 %; pri 1.85 zanikne (invalidácia v dashboarde)
        home_a = 2.10 if e % 40 < 25 else 1.85
        pa = [self._fx("A-1001", "Alfa FC", "Beta United", "soccer", "Demo liga", s, [
                  _x12(home_a, 3.60, 3.90),
                  _totals(3.5, 2.60, 1.50),                       # pasca: B má 2.5 – iná čiara
                  _mk("cs", "Presný výsledok", [_sel("cs-10", "1:0", None, 7.5), _sel("cs-11", "1:1", None, 6.0),
                                                _sel("cs-01", "0:1", None, 9.0)],
                      type_id="CS", note="typ trhu bez overených pravidiel vyhodnotenia – len zber")],
                  now, url=self.url("A-1001")),
              self._fx("A-1002", "Gama", "Delta", "soccer", "Demo liga", s + 3600, [_x12(1.95, 3.40, 4.20)], now,
                       url=self.url("A-1002"))]
        if e % 120 < 60:                                          # zápas, ktorý sa objavuje a mizne
            pa.append(self._fx("A-1003", "Eta", "Theta", "soccer", "Demo pohár", s + 7200,
                               [_x12(2.50, 3.20, 2.80)], now, url=self.url("A-1003")))
        dc_open = e % 60 >= 30
        pb = [self._fx("B-77", "Alfa FC", "Beta United", "soccer", "Demo Liga", s, [
                  _x12(1.80, 3.70, 4.60),
                  _totals(2.5, 1.70, 1.98),
                  _two(1.45, 2.70, Semantics(WINNER, 2, scope=OVERTIME), "wot", "Víťaz vrátane predĺženia"),  # pasca
                  _mk("dc", "Dvojitá šanca", [_sel("dc-1X", "1X", "1X", 1.20), _sel("dc-X2", "X2", "X2", 1.80 if dc_open else 2.30),
                                              _sel("dc-12", "12", "12", 1.28)],
                      Semantics(DOUBLE_CHANCE, 3), "DC", OPEN if dc_open else SUSPENDED)], now),
              self._fx("B-78", "Gama", "Delta", "soccer", "Demo Liga", s + 3600, [
                  # pasca: s A by to bol surebet, ale trh je starý (potvrdený pred 10 min, max_age 60 s)
                  replace(_x12(2.30, 3.50, 3.95, mid="1x2old"), confirmed_at=self.t0 - 600, max_age=60)], now)]
        fa, fb = self._filler(now)
        pa += fa
        pb += fb

        tick, goals = int(e // 5), int(e // 120)
        score, clock = f"{(goals + 1) // 2}:{goals // 2}", f"{30 + int(e // 60) % 60}'"
        ls = self.t0 - 1800
        la = [self._fx("A-L1", "Epsilon", "Zeta", "soccer", "Demo liga", ls, [
                  _x12(round(2.00 + 0.05 * (tick % 6), 2), 3.20, 3.60),
                  _totals(2.5, 1.90, 1.85, SUSPENDED if e % 45 < 8 else OPEN)]
                  + ([_mk("next", "Ďalší gól", [_sel("next-1", "Epsilon", None, 1.90), _sel("next-0", "Žiadny", None, 9.0),
                                                _sel("next-2", "Zeta", None, 2.10)],
                          type_id="NG", note="LIVE trh bez overených pravidiel – len zber")] if e % 90 < 30 else []),
                  now, live=True, url=self.url("A-L1"), score=score, clock=clock, max_age=10),
              self._fx("A-L2", "Omega", "Sigma", "esports", "Demo CS liga", ls, [_two(1.80, 2.00, _WIN2["esports"])],
                       now, live=True, url=self.url("A-L2"), max_age=10)]
        lb = [self._fx("B-L1", "Epsilon", "Zeta", "soccer", "Demo Liga", ls, [
                  _x12(round(1.95 + 0.04 * ((tick + 3) % 5), 2), 3.30, 3.70,
                       draw_status=SUSPENDED if e % 50 < 10 else OPEN),
                  _totals(2.5, 1.85, 1.90)], now, live=True, score=score, clock=clock, max_age=10),
              self._fx("B-L2", "Omega", "Sigma", "esports", "Demo CS liga", ls, [_two(1.85, 1.95, _WIN2["esports"])],
                       now, live=True, max_age=10)]
        outage = 150 <= e % 180 < 170
        hb_live = Health(False, "syncing", ("demo: simulovaný výpadok spojenia",), ttl=10) if outage else OK
        cov = Coverage(declared={"fixtures": len(pa)}, complete=True)
        return {(A, "prematch"): (pa, OK, cov), (B, "prematch"): (pb, OK, None),
                (A, "live"): (la, OK, None), (B, "live"): (lb, hb_live, None)}

    def _filler(self, now: float) -> tuple[list[Fixture], list[Fixture]]:
        """Objemové zápasy (navigácia, výkon). A má maržu ~7 %, B je vždy o 2 % nižšie = žiadny surebet."""
        fa, fb = [], []
        tick = int((now - self.t0) // 10)
        for i in range(self.events):
            sport, label, comps = _FILLER[i % len(_FILLER)]
            comp = comps[(i // len(_FILLER)) % len(comps)]
            home, away = (f"Hráč {i}A", f"Hráč {i}B") if sport == "tennis" else (f"{label} {i} Domáci", f"{label} {i} Hostia")
            p1 = 1.5 + _h("p", i) % 250 / 100
            if (i + tick) % 7 == 0:
                p1 += 0.03 * (tick % 3 - 1)
            start = self.start + (i % 48) * 1800
            if sport == "soccer":
                px = 3.4
                p2 = 1 / (1.08 - 1 / p1 - 1 / px)
                ma = _x12(round(p1, 2), px, round(p2, 2))
                mb = _x12(round(p1 * 0.98, 2), round(px * 0.98, 2), round(p2 * 0.98, 2))
            else:
                p2 = 1 / (1.07 - 1 / p1)
                ma = _two(round(p1, 2), round(p2, 2), _WIN2[sport])
                mb = _two(round(p1 * 0.98, 2), round(p2 * 0.98, 2), _WIN2[sport])
            fa.append(self._fx(f"A-F{i}", home, away, sport, comp, start, [ma], now, url=self.url(f"A-F{i}")))
            fb.append(self._fx(f"B-F{i}", home, away, sport, comp, start, [mb], now))
        return fa, fb


# ------------------------------------------------------------------ prehratie záznamov adaptéra

def _shift(fx: Fixture, d: float) -> Fixture:
    def ts(v):
        return None if v is None else v + d
    return replace(fx, confirmed_at=fx.confirmed_at + d, observed_at=fx.observed_at + d if fx.observed_at else 0.0,
                   source_ts=ts(fx.source_ts), start=ts(fx.start),
                   markets=tuple(replace(m, observed_at=m.observed_at + d if m.observed_at else 0.0,
                                         source_ts=ts(m.source_ts), confirmed_at=ts(m.confirmed_at))
                                 for m in fx.markets))


class Replay:
    """Zápasy z `surebet/bookmakers/<kľúč>/tests.py:recorded()` (rovnaká cesta ako za behu, bez siete)."""

    def __init__(self, key: str, clock=time.time):
        from ..ingestion import registry
        self.info = registry.infos()[key]
        self.t0 = clock()
        rows = importlib.import_module(f"surebet.bookmakers.{key}.tests").recorded()
        base: dict[str, Fixture] = {}
        for _label, fixtures in rows:
            for fx in fixtures:
                base[fx.id] = fx            # neskorší záznam toho istého zápasu vyhrá
        self.base = {fid: _shift(fx, self.t0 - fx.confirmed_at) for fid, fx in base.items()}
        self.health = Health(True, "connected", (f"replay: záznamy adaptéra {key}, kurzy menené deterministicky – nie živé dáta",),
                             ttl=10)

    def _variant(self, fx: Fixture, tick: int) -> Fixture:
        bump = _h("b", fx.id) % 10 == tick % 10
        markets, changed = [], False
        for n, m in enumerate(fx.markets):
            status = SUSPENDED if m.status == OPEN and _h("s", fx.id, m.id) % 40 == (tick // 5) % 40 else m.status
            sels = m.selections
            if bump and n == 0:
                f = 1.03 if (tick // 10) % 2 else 0.97
                sels = tuple(replace(x, price=round(max(1.01, x.price * f), 2)) if x.price else x for x in sels)
            if status != m.status or sels is not m.selections:
                m, changed = replace(m, status=status, selections=sels), True
            markets.append(m)
        return replace(fx, markets=tuple(markets)) if changed else fx

    def state(self, now: float):
        tick = int((now - self.t0) // 2)
        out: dict[tuple[str, str], tuple[list[Fixture], Health, Coverage | None]] = {}
        for fx in self.base.values():
            key = (self.info.bookmaker, "replay-live" if fx.live else "replay-prematch")
            out.setdefault(key, ([], self.health, None))[0].append(self._variant(fx, tick))
        return out


# ------------------------------------------------------------------ HTTP

def _event_page(found: tuple[str, str, Fixture] | None) -> str:
    if found is None:
        return "<h1>Zápas už zdroj neponúka</h1>"
    bk, src, fx = found
    rows = "".join(
        f"<tr><td>{html.escape(m.name)}</td><td>{html.escape(m.status)}</td><td>{html.escape(x.name)}</td>"
        f"<td><b>{'' if x.price is None else f'{x.price:.2f}'}</b></td><td>{html.escape(x.status)}</td></tr>"
        for m in fx.markets for x in m.selections)
    return (f"<!doctype html><meta charset=utf-8><meta http-equiv=refresh content=2><title>{html.escape(fx.name)}</title>"
            f"<body style='font:14px system-ui;background:#111;color:#ddd'><p>Lokálny testovací zdroj (devsource) – "
            f"nie skutočná stávkovka.</p><h1>{html.escape(bk)} · {html.escape(fx.name)}</h1><p>{html.escape(src)} · "
            f"{html.escape(fx.competition)} · {html.escape(fx.score or '')}</p><table border=1 cellpadding=4>"
            f"<tr><th>Trh</th><th>Stav</th><th>Výber</th><th>Kurz</th><th>Stav výberu</th></tr>{rows}</table>")


def make_server(dev: DevSource, host: str = "127.0.0.1", port: int = 8771) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            url = urlparse(self.path)
            if url.path.startswith(wire.PREFIX):
                code, data = wire.respond(dev.store, url.path, dict(parse_qsl(url.query)))
                self._send(code, json.dumps(data).encode(), "application/json")
            elif url.path.startswith("/event/"):
                self._send(200, _event_page(dev.find(url.path[len("/event/"):])).encode(), "text/html; charset=utf-8")
            else:
                self._send(404, b'{"error": "not found"}', "application/json")

    if host not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit("devsource počúva len na localhoste")
    return ThreadingHTTPServer((host, port), Handler)


def pump(dev: DevSource, scenarios, now: float | None = None) -> None:
    now = dev.clock() if now is None else now
    for sc in scenarios:
        for (bk, src), (fixtures, health, cov) in sc.state(now).items():
            dev.publish(bk, src, fixtures, health, cov)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m surebet.inspector.devsource", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8771)
    ap.add_argument("--replay", action="append", default=[], metavar="KĽÚČ",
                    help="prehrať záznamy adaptéra (fortuna, tipsport, …); dá sa opakovať")
    ap.add_argument("--demo", action="store_true", help="syntetické DemoBetA/B (predvolené, ak nie je --replay)")
    ap.add_argument("--events", type=int, default=200, help="počet objemových demo zápasov na stávkovku")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    dev = DevSource()
    scenarios: list = [Replay(k) for k in a.replay]
    if a.demo or not a.replay:
        scenarios.append(Demo(a.port, a.events))
    server = make_server(dev, port=a.port)
    signal.signal(signal.SIGHUP, lambda *_: dev.restart())
    threading.Thread(target=server.serve_forever, daemon=True, name="devsource-http").start()
    log.info("devsource: http://127.0.0.1:%d/odds/v1/sources (%s)", a.port,
             ", ".join(type(s).__name__ for s in scenarios))
    try:
        while True:
            pump(dev, scenarios)
            time.sleep(1.0)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
