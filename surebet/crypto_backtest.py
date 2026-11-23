"""🪙 KRYPTO backtest: ktoré kombinácie krypto stávkoviek dávajú surebety a ako dlho vydržia.

Server pri každom skene zapíše všetky kombinácie CRYPTO_BOOKS (nie len najlepšiu) so ziskom
≥ max(CRYPTO_MIN_PROFIT, SEND_MIN_PROFIT). Keď surebet zmizne, uloží sa jeden riadok do
crypto_backtest.jsonl: od kedy do kedy platil, max. zisk, stávkovky, šport, trh.

    python -m surebet.crypto_backtest              # report z crypto_backtest.jsonl
    python -m surebet.crypto_backtest subor.jsonl
"""
from __future__ import annotations

import itertools
import json
import math
import statistics
import sys
import time
from collections import defaultdict
from pathlib import Path

from .arbitrage import book_family, book_ok, required_outcomes, valid_price
from .markets import parse

FILE = Path("crypto_backtest.jsonl")
MAX_OPEN_SEC = 6 * 3600     # dlhšie otvorený surebet uzavrieť (zamrznuté dáta) – report ho aj tak ukáže


def _best_per_book(quotes, names, max_age_sec, now) -> dict:
    """Najlepší kurz každej krypto stávkovky pre jeden výsledok."""
    out = {}
    for q in quotes:
        if not valid_price(q.price) or not book_ok(q.bookmaker, names):
            continue
        if max_age_sec and q.updated is not None and (not isinstance(q.updated, (int, float))
                                                      or not math.isfinite(q.updated) or now - q.updated > max_age_sec):
            continue
        fam = book_family(q.bookmaker)
        if fam not in out or q.price > out[fam].price:
            out[fam] = q
    return out


def _combos(ev, market, outcome_names, per_outcome, min_profit, max_profit):
    if any(not per_outcome[o] for o in outcome_names):
        return
    ceil = sum(1 / max(q.price for q in per_outcome[o].values()) for o in outcome_names)
    if (1 / ceil - 1) * 100 < min_profit:
        return                                   # ani najlepšie kurzy nedajú minimum (väčšina trhov)
    for books in itertools.product(*(list(per_outcome[o]) for o in outcome_names)):
        if len(set(books)) < 2:
            continue
        qs = [per_outcome[o][b] for o, b in zip(outcome_names, books)]
        profit = (1 / sum(1 / q.price for q in qs) - 1) * 100
        if min_profit <= profit <= max_profit:
            yield {"event": ev.id, "sport": ev.sport, "league": ev.league, "home": ev.home, "away": ev.away,
                   "start": ev.start.isoformat(), "market": market,
                   "legs": [[o, b, q.price] for o, b, q in zip(outcome_names, books, qs)],
                   "books": sorted(set(books)), "profit": round(profit, 2)}


def find_all(events, names, min_profit, max_profit=float("inf"), max_age_sec=None, now=None) -> list[dict]:
    """Všetky kombinácie krypto stávkoviek so ziskom v rozsahu (aj druhá, tretia najlepšia)."""
    now = now or time.time()
    out = []
    for ev in events:
        best = {}
        for market, raw in ev.markets.items():
            needed = required_outcomes(market, raw)
            if not needed:
                continue
            per = {o: _best_per_book(raw.get(o, []), names, max_age_sec, now) for o in needed}
            best[market] = per
            out.extend(_combos(ev, market, needed, per, min_profit, max_profit))
        if ev.sport == "soccer" and "h2h" in ev.markets and "dc" in ev.markets:
            # kríž 1X2 + opačná dvojitá šanca (tabuľka CROSS_DC z arbitrage.py, K7 – jediný spotrebič je tu)
            dc = {o: _best_per_book(q, names, max_age_sec, now) for o, q in ev.markets["dc"].items()}
            h2h = best.get("h2h") or {o: _best_per_book(q, names, max_age_sec, now) for o, q in ev.markets["h2h"].items()}
            for single, double in (("home", "X2"), ("away", "1X"), ("draw", "12")):
                per = {single: h2h.get(single) or {}, double: dc.get(double) or {}}
                out.extend(_combos(ev, f"cross_{single}", (single, double), per, min_profit, max_profit))
    return out


class Observer:
    """Sleduje surebety medzi skenmi; zmiznutý zapíše (prvý/posledný výskyt, max. zisk, počet skenov)."""

    def __init__(self, path: Path = FILE):
        self.path = path
        self.open: dict[str, dict] = {}

    @staticmethod
    def key(o: dict) -> str:
        return f"{o['event']}|{o['market']}|" + "|".join(f"{x[0]}@{x[1]}" for x in o["legs"])

    def update(self, obs: list[dict], now: float | None = None) -> int:
        now = now or time.time()
        seen = set()
        for o in obs:
            k = self.key(o)
            seen.add(k)
            cur = self.open.get(k)
            if cur is None:
                self.open[k] = dict(o, first=now, last=now, max_profit=o["profit"], scans=1)
            else:
                cur.update(last=now, profit=o["profit"], max_profit=max(cur["max_profit"], o["profit"]),
                           scans=cur["scans"] + 1, legs=o["legs"])
        done = [k for k, v in self.open.items() if k not in seen or now - v["first"] > MAX_OPEN_SEC]
        if done:
            try:
                with self.path.open("a", encoding="utf-8") as fh:
                    for k in done:
                        v = self.open.pop(k)
                        v["duration"] = round(v["last"] - v["first"], 1)
                        fh.write(json.dumps(v, ensure_ascii=False) + "\n")
            except OSError:
                pass
        return len(done)


def load(path: Path = FILE) -> list[dict]:
    rows = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    except FileNotFoundError:
        pass
    return rows


_FAM = {("totals", "half1"): "1h_totals", ("totals", "regtime"): "rt", ("totals", "sets"): "sets",
         ("ah", "match"): "ah", ("ah", "regtime"): "rt", ("ah", "sets"): "sets",
         ("h2h", "match"): "h2h", ("h2h", "regtime"): "h2h_regtime", ("h2h", "set1"): "set1_h2h"}


def _fam(market: str) -> str:
    """Rodina trhu pre report (približná skupina, ne identita): cross_home -> cross,
    rt_totals_5.5 -> rt, sets_ah_-1.5 -> sets – čo najbližšie k pôvodnému zoskupeniu."""
    mk = parse(market)
    if mk.way == 0:
        return market
    if mk.family.startswith("cross"):
        return "cross"
    if mk.family == "dnb" or mk.family.startswith("dnb_"):
        return "dnb"
    return _FAM.get((mk.family, mk.period), mk.family)


def summary(rows: list[dict], min_duration: float = 0) -> dict:
    """Agregácia: kombinácie stávkoviek, stávkovky, športy, trhy. min_duration = ignorovať surebety kratšie ako X s
    (zablikanie kurzu – reálne sa nedajú staviť)."""
    rows = [r for r in rows if r.get("duration", 0) >= min_duration]
    def stats(rs):
        prof = [r["max_profit"] for r in rs]
        dur = [r.get("duration", 0) for r in rs]
        return {"n": len(rs), "zapasov": len({(r["home"], r["away"], r["start"]) for r in rs}),
                "zisk_median": round(statistics.median(prof), 2) if prof else 0,
                "zisk_max": round(max(prof), 2) if prof else 0,
                "trvanie_median_s": round(statistics.median(dur)) if dur else 0}
    combos, books, sports, markets = defaultdict(list), defaultdict(list), defaultdict(list), defaultdict(list)
    for r in rows:
        combos[" + ".join(r["books"])].append(r)
        for b in r["books"]:
            books[b].append(r)
        sports[r["sport"]].append(r)
        markets[_fam(r["market"])].append(r)
    order = lambda d: sorted(((k, stats(v)) for k, v in d.items()), key=lambda x: -x[1]["n"])  # noqa: E731
    span = (min((r["first"] for r in rows), default=0), max((r["last"] for r in rows), default=0))
    return {"surebetov": len(rows), "od": span[0], "do": span[1], "hodin": round((span[1] - span[0]) / 3600, 1),
            "kombinacie": order(combos), "stavkovky": order(books), "sporty": order(sports), "trhy": order(markets)}


def report(rows: list[dict], min_duration: float = 0) -> str:
    s = summary(rows, min_duration)
    if not s["surebetov"]:
        return "Zatiaľ žiadne krypto surebety v zázname."
    lines = [f"🪙 KRYPTO backtest: {s['surebetov']} surebetov za {s['hodin']} h"
             + (f" (len trvajúce ≥ {min_duration:.0f} s)" if min_duration else "")]
    for title, key in (("Kombinácie stávkoviek", "kombinacie"), ("Stávkovky", "stavkovky"),
                       ("Športy", "sporty"), ("Trhy", "trhy")):
        lines.append(f"\n{title}:")
        lines.append(f"  {'':34} {'počet':>6} {'zápasy':>7} {'zisk med.':>9} {'max':>6} {'trvá med.':>9}")
        for k, v in s[key][:15]:
            lines.append(f"  {k[:34]:34} {v['n']:>6} {v['zapasov']:>7} {v['zisk_median']:>8.2f}% {v['zisk_max']:>5.1f}%"
                         f" {v['trvanie_median_s']:>8}s")
    return "\n".join(lines)


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    md = next((float(a.split("=", 1)[1]) for a in sys.argv[1:] if a.startswith("--min-trvanie=")), 0)
    print(report(load(Path(args[0]) if args else FILE), md))
