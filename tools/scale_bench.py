"""Škálovací benchmark scannera: heterogénna syntetická záťaž pre 8/25/50/100 stávkoviek.

Na rozdiel od `surebet.bench_engine` (každá stávkovka vidí 70 % programu s rovnakými trhmi a kurzami)
tu majú stávkovky rôznu veľkosť (veľká/stredná/malá), domáci región, vlastnú maržu, rôzne pokrytie
líg podľa úrovne (top/stredná/regionálna), exkluzívne zápasy, rôzny počet trhov, šum v menách
(skratky, diakritika, predpony, prehodené strany), posun začiatku, pozastavené a expirované kurzy.
Kurzy sú z jednej "pravdivej" pravdepodobnosti s maržou a šumom stávkovky, takže surebety vznikajú
prirodzene (viac stávkoviek = viac extrémov) a nie kopírovaním dát.

Cyklus meria tú istú postupnosť ako `main.scan_once` (bez siete): resolve → prematch filter →
find_split → classify (2× pre SILENT_BOOKS) → N prepočtov `compute()` (overovania pred odoslaním).
Ďalšie cykly menia časť zápasov ako bridge (zmenený zápas = nový objekt Event, nezmenený ostáva).

  PYTHONPATH=. python tools/scale_bench.py --books 25 --scale 0.5 --cycles 3 --json /tmp/b25.json
  PYTHONPATH=. python tools/scale_bench.py --sweep 8,25,50,100 --scale 0.25 --out /tmp/sweep.json
  python tools/scale_bench.py --compare /tmp/base.json /tmp/new.json      # zhoda výsledkov + časy

Beží len lokálne, žiadna sieť. Každá veľkosť ide v samostatnom procese (čisté RSS).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import resource
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

from surebet import arbitrage, matcher
from surebet.models import Event, Quote

T0 = datetime(2030, 6, 1, 12, 0, tzinfo=timezone.utc)
NOW = T0.timestamp()
SYL = ["bo", "ra", "ka", "mi", "ta", "lo", "ve", "zu", "ne", "pa", "du", "ke", "si", "ga", "ha", "ju",
       "le", "mo", "na", "ti", "ro", "sa", "vi", "da", "pi", "lu", "fe", "ko", "wu", "ye", "za", "čo",
       "ře", "šu", "ží", "öl", "ån"]
SUFFIX = ["", "", "", " FC", " United", " City", " SK", " 1905", " B", " U19", " W", " Wanderers"]
SPORTS = (("soccer", .55), ("tennis", .15), ("basketball", .10), ("icehockey", .10),
          ("volleyball", .05), ("esports", .05))
THREE_WAY = {"soccer", "icehockey"}
REGIONS = 14
TIERS = (("A", .08), ("B", .30), ("C", .62))
# pokrytie zápasu podľa veľkosti stávkovky a úrovne ligy (C: domáci región / cudzí)
COVER = {"big": {"A": .97, "B": .80, "Ch": .75, "Co": .12},
         "mid": {"A": .90, "B": .45, "Ch": .60, "Co": .04},
         "small": {"A": .75, "B": .15, "Ch": .50, "Co": .01}}
MARKETS = {"big": 70, "mid": 28, "small": 9}          # stredný počet trhov na top zápas
TIER_MK = {"A": 1.0, "B": .6, "C": .3}


def _pick(rng, table):
    x = rng.random()
    for k, w in table:
        if x < w:
            return k
        x -= w
    return table[0][0]
BASE = {"soccer": 2.5, "icehockey": 5.5, "basketball": 160.5, "tennis": 21.5, "volleyball": 3.5,
        "esports": 2.5}


def _team(rng) -> str:
    return "".join(rng.choice(SYL) for _ in range(rng.choice((2, 2, 3)))).title() + rng.choice(SUFFIX)


_ASCII = str.maketrans("čřšžíöå", "crszioa")


def _render(rng, name: str, style: float) -> str:
    """Ako stávkovka meno vypíše: diakritika, skratka, predpona, veľké písmená, bez prípony."""
    if style < .5:
        name = name.translate(_ASCII)
    x = rng.random()
    if x < .10 and " " in name:
        return name.rsplit(" ", 1)[0]
    if x < .14:
        return "FK " + name
    if x < .17:
        return name.upper()
    if x < .20 and len(name) > 6:
        head, _, tail = name.partition(" ")
        return head[:4] + "." + (" " + tail if tail else "")
    return name


def _catalog(sport: str) -> list[tuple[str, tuple[str, ...]]]:
    """Trhy v poradí obľúbenosti: stávkovka s k trhmi vypíše (zhruba) prvých k."""
    win = ("home", "draw", "away") if sport in THREE_WAY else ("home", "away")
    cat = [("h2h", win)]
    if sport == "soccer":
        cat += [("totals_2.5", ("over", "under")), ("btts", ("yes", "no")), ("dc", ("1X", "12", "X2")),
                ("dnb", ("home", "away")), ("1h_h2h", ("home", "draw", "away"))]
    base = BASE[sport]
    step = {"basketball": 2.0, "tennis": 1.0}.get(sport, 1.0)
    for i in range(1, 40):
        off = ((i + 1) // 2) * (1 if i % 2 else -1)
        line = base + off * step
        if line > 0:
            cat.append((f"totals_{line:.1f}", ("over", "under")))
        hl = (off - .5) * (step if sport in ("basketball", "tennis") else 1)
        cat.append((f"ah_{hl:+.1f}", ("home", "away")))
        if sport == "soccer" and i < 6:
            cat.append((f"1h_totals_{i - .5:.1f}", ("over", "under")))
    return cat


def _sig(x: float) -> float:
    return min(.98, max(.02, 1 / (1 + math.exp(-x))))


def _truth(rng, sport: str, cat) -> dict[str, list[float]]:
    """Pravdepodobnosti zo spoločného modelu zápasu (očakávaný súčet `mu`, rozdiel `d`), aby čiary
    medzi sebou súhlasili – inak by páry čiar (over 2.5 / under 3.5) dávali falošné surebety."""
    base = BASE[sport]
    step = {"basketball": 2.0, "tennis": 1.0}.get(sport, 1.0)
    mu, d = base + rng.gauss(0, step), rng.gauss(0, step)
    s = step * .9
    pd = {"soccer": .26, "icehockey": .21}.get(sport, 0.0)
    ph = (1 - pd) * _sig(d / s * 1.3)
    pa = 1 - pd - ph
    out = {}
    for mk, outs in cat:
        if mk == "h2h":
            out[mk] = [ph, pd, pa] if len(outs) == 3 else [ph / (ph + pa), pa / (ph + pa)]
        elif mk == "1h_h2h":
            h = .6 * _sig(d / s)
            out[mk] = [h, .4, .6 - h]
        elif mk == "dc":
            out[mk] = [ph + pd, ph + pa, pd + pa]
        elif mk == "dnb":
            out[mk] = [ph / (ph + pa), pa / (ph + pa)]
        elif mk == "btts":
            y = rng.uniform(.4, .65)
            out[mk] = [y, 1 - y]
        elif mk.startswith("1h_totals_"):
            po = _sig((mu / 2 - float(mk[10:])) / (s * .7))
            out[mk] = [po, 1 - po]
        elif mk.startswith("totals_"):
            po = _sig((mu - float(mk[7:])) / s)
            out[mk] = [po, 1 - po]
        else:                                          # ah_±x: domáci pokryjú, keď rozdiel + čiara > 0
            phc = _sig((d + float(mk[3:])) / s)
            out[mk] = [phc, 1 - phc]
    return out


def gen(books: int, seed: int, scale: float, live: bool, legacy: bool = False) -> list[list[Event]]:
    """LIVE zápasy majú `start_real` ako z bridge (adaptér pozná skutočný začiatok); `legacy=True` = zdroj bez
    neho (PulseScore) -> matcher hľadá kandidátov podľa predpôn v celom športe, nie v 15-min blokoch."""
    rng = random.Random(seed * 1000 + books + (7 if live else 0))
    n_unique = int((3000 + 170 * books) * scale * (.15 if live else 1))
    program = []
    for i in range(n_unique):
        sport = _pick(rng, SPORTS)
        tier = _pick(rng, TIERS)
        start = T0 - timedelta(minutes=rng.randrange(5, 100)) if live else \
            T0 + timedelta(minutes=15 * rng.randrange(4, 7 * 24 * 4))
        cat = _catalog(sport)
        truth = _truth(rng, sport, cat)
        program.append({"i": i, "sport": sport, "tier": tier, "region": rng.randrange(REGIONS),
                        "home": _team(rng), "away": _team(rng), "start": start, "cat": cat,
                        "truth": truth, "score": f"{rng.randrange(3)}-{rng.randrange(3)}"})
    profiles = []
    for b in range(books):
        size = "big" if b % 7 == 0 else "mid" if b % 7 in (1, 2, 3) else "small"
        profiles.append({"name": f"Bk{b:03d}", "size": size, "region": rng.randrange(REGIONS),
                         "margin": rng.uniform(.045, .085), "sigma": rng.uniform(.02, .05),
                         "style": rng.random(), "refs": rng.random() < .35})
    sources: list[list[Event]] = []
    for p in profiles:
        brng = random.Random(f"{seed}-{p['name']}-{live}")
        evs = []
        for m in program:
            tier = m["tier"]
            key = tier if tier != "C" else ("Ch" if m["region"] == p["region"] else "Co")
            if brng.random() >= COVER[p["size"]][key]:
                continue
            evs.append(_rep(brng, p, m, live, legacy))
        for j in range(int(len(evs) * .04)):          # exkluzívne zápasy (špeciály, nižšie ligy)
            m = {"i": f"x{p['name']}{j}", "sport": _pick(brng, SPORTS), "tier": "C", "region": p["region"],
                 "home": _team(brng), "away": _team(brng), "score": "0-0",
                 "start": T0 + timedelta(minutes=15 * brng.randrange(4, 7 * 24 * 4)) if not live else T0}
            m["cat"] = _catalog(m["sport"])
            m["truth"] = _truth(brng, m["sport"], m["cat"])
            evs.append(_rep(brng, p, m, live, legacy))
        sources.append(evs)
    return sources


def _rep(rng, p, m, live: bool, legacy: bool = False) -> Event:
    book = p["name"]
    fid = str(rng.randrange(10**8))
    home, away = _render(rng, m["home"], p["style"]), _render(rng, m["away"], p["style"])
    swap = rng.random() < .01
    if swap:
        home, away = away, home
    jitter = 0 if live else rng.choices((0, 5, -5, 60, -60), weights=(85, 5, 5, 3, 2))[0]
    ev = Event(id=f"{book}:{fid}", sport=m["sport"], league=f"L{m['region']}-{m['tier']}", home=home,
               away=away, start=m["start"] + timedelta(minutes=jitter), live=live, start_real=live and not legacy,
               score=m["score"] if live and rng.random() > .02 else ("9-9" if live else None))
    if p["refs"] and not str(m["i"]).startswith("x"):
        ev.refs = {"sportradar": str(m["i"])}
    k = max(1, int(MARKETS[p["size"]] * TIER_MK[m["tier"]] * rng.lognormvariate(0, .4)))
    for mk, outs in m["cat"][:k + 2]:
        if mk != "h2h" and rng.random() < .15:        # stávkovka trh nemá
            continue
        probs = m["truth"][mk]
        if swap:
            mk = mk if not mk.startswith("ah_") else f"ah_{-float(mk[3:]):+.1f}"
            outs = tuple({"home": "away", "away": "home", "1X": "X2", "X2": "1X"}.get(o, o) for o in outs)
        suspended = rng.random() < .02
        # vlastný odhad stávkovky: relatívny šum pravdepodobnosti, normalizácia, marža; zriedka chybný kurz
        est = [pr * math.exp(rng.gauss(0, p["sigma"] if rng.random() > .002 else .15)) for pr in probs]
        k = sum(probs) / sum(est)                      # dvojtip (dc) nie je rozklad: zachová súčet
        for o, pr in zip(outs, est):
            price = round(1 / (pr * k * (1 + p["margin"])), 2)
            if suspended:
                price = 1.0
            expires = NOW + 600 if rng.random() > .01 else NOW - 5
            ev.add_quote(mk, o, Quote(book, max(price, 1.01) if not suspended else price,
                                      link=f"https://{book.lower()}.example/e/{fid}",
                                      updated=NOW - rng.uniform(0, 120), ref=fid,
                                      trace=f"{book}|{mk}|{o}", expires=expires))
    return ev


def mutate(sources: list[list[Event]], rng: random.Random, live: bool) -> list[list[Event]]:
    """Ďalší cyklus ako z bridge: zmenený zápas je nový objekt (nové kurzy, zmiznutý/pozastavený
    trh), nezmenený ostáva ten istý objekt. PREMATCH ~3 % zápasov za cyklus, LIVE ~40 %."""
    frac = .40 if live else .03
    out = []
    for src in sources:
        nxt = []
        for ev in src:
            if rng.random() >= frac:
                nxt.append(ev)
                continue
            ne = Event(ev.id, ev.sport, ev.league, ev.home, ev.away, ev.start, live=ev.live,
                       start_real=ev.start_real, score=ev.score, refs=dict(ev.refs))
            for mk, outs in ev.markets.items():
                if mk != "h2h" and rng.random() < .01:
                    continue                           # trh zmizol
                susp = rng.random() < (.03 if live else .005)
                # pohyb kurzov ako u stávkovky: relatívne pravdepodobnosti sa posunú, marža trhu ostane
                # (nezávislý šum každého kurzu by umelo vyrábal surebety)
                imp = {o: 1 / qs[0].price for o, qs in outs.items() if qs and qs[0].price > 1}
                moved = {}
                if imp and rng.random() < .3:
                    shift = {o: v * math.exp(rng.gauss(0, .03)) for o, v in imp.items()}
                    k = sum(imp.values()) / sum(shift.values())
                    moved = {o: max(1.01, round(1 / (v * k), 2)) for o, v in shift.items()}
                for o, qs in outs.items():
                    for q in qs:
                        price = moved.get(o, q.price) if q.price > 1 else q.price
                        ne.add_quote(mk, o, Quote(q.bookmaker, 1.0 if susp else price, link=q.link,
                                                  updated=NOW, ref=q.ref, trace=q.trace, expires=q.expires))
            nxt.append(ne)
        out.append(nxt)
    return out


def _digest(res, ops_list) -> dict:
    groups = sorted(tuple(sorted(e.members)) for e in res.confirmed)
    prov = sorted((tuple(sorted(p.members)), tuple(p.reasons)) for p in res.provisional)
    sbs = []
    for ops in ops_list:
        rows = sorted((s.klass, tuple(sorted(s.event.members)), s.market, s.profit_pct, tuple(s.reasons),
                       tuple((l.outcome, l.bookmaker, l.price, l.stake) for l in s.legs))
                      for s in ops.confirmed + ops.provisional)
        sbs.append(rows)
    dec = sorted(json.dumps(d, sort_keys=True, default=str) for d in res.decisions)
    h = lambda x: hashlib.sha1(json.dumps(x, ensure_ascii=False).encode()).hexdigest()[:16]
    return {"groups": len(groups), "groups_sha": h(groups), "provisional": len(prov), "prov_sha": h(prov),
            "decisions": len(dec), "decisions_sha": h(dec),
            "surebets": [len(r) for r in sbs], "surebets_sha": h(sbs)}


def cycle(sources: list[list[Event]], live: bool, silent: list[str], recomputes: int) -> tuple[dict, dict]:
    t = {}
    t0 = time.perf_counter()
    res = matcher.resolve(sources)
    t["resolve"] = time.perf_counter() - t0
    events = res.confirmed
    if not live:
        events = [e for e in events if e.start > T0]
    kw = dict(min_profit=3.0 if live else 1.0, max_profit=float("inf"),
              max_age_sec=30 if live else None, round_to=1.0, books=None, now=NOW)

    def classify(raw=None):
        ops = arbitrage.classify_opportunities(events, res.provisional, 100.0, confirmed_raw=raw, **kw)
        quiet = arbitrage.classify_opportunities(events, res.provisional, 100.0, exclude=silent, **kw)
        return ops, quiet

    t0 = time.perf_counter()
    raw = None
    if not live:
        raw, _near = arbitrage.find_split(events, 100.0, 1.0, -1.5, float("inf"), None, 1.0, None, now=NOW)
    t["find_split"] = time.perf_counter() - t0
    t0 = time.perf_counter()
    ops, quiet = classify(raw)
    t["classify"] = time.perf_counter() - t0
    t0 = time.perf_counter()
    for _ in range(recomputes if not live else 0):
        classify()
    t["recompute"] = time.perf_counter() - t0
    t["total"] = sum(t.values())
    return {k: round(v * 1000, 1) for k, v in t.items()}, _digest(res, [ops, quiet])


def run_one(books: int, seed: int, scale: float, cycles: int, live: bool, recomputes: int,
            legacy: bool = False) -> dict:
    t0 = time.perf_counter()
    sources = gen(books, seed, scale, live, legacy)
    gen_s = time.perf_counter() - t0
    reps = sum(len(s) for s in sources)
    quotes = sum(len(qs) for s in sources for e in s for o in e.markets.values() for qs in o.values())
    markets = sum(len(e.markets) for s in sources for e in s)
    silent = [f"bk{b:03d}" for b in range(books) if b % 7 == 5]
    rng = random.Random(seed + 99)
    rss0 = _rss_mib()
    cyc = []
    for c in range(cycles):
        if c:
            sources = mutate(sources, rng, live)
        times, dig = cycle(sources, live, silent, recomputes)
        cyc.append({"times_ms": times, "digest": dig, "rss_mib": _rss_mib()})
    return {"books": books, "seed": seed, "scale": scale, "live": live, "legacy_live": legacy, "recomputes": recomputes,
            "representations": reps, "markets": markets, "quotes": quotes, "gen_s": round(gen_s, 1),
            "rss_after_gen_mib": rss0, "peak_rss_mib": _rss_mib(), "cycles": cyc}


def _rss_mib() -> float:
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(r / (1024 * 1024) if sys.platform == "darwin" else r / 1024, 1)


def compare(a_path: str, b_path: str) -> int:
    a, b = json.load(open(a_path)), json.load(open(b_path))
    ok = True
    for ra, rb in zip(a["runs"], b["runs"]):
        print(f"books={ra['books']} live={ra['live']} reps={ra['representations']} quotes={ra['quotes']}")
        for i, (ca, cb) in enumerate(zip(ra["cycles"], rb["cycles"])):
            same = ca["digest"] == cb["digest"]
            ok &= same
            ta, tb = ca["times_ms"], cb["times_ms"]
            print(f"  cyklus {i}: zhoda={same} " + " ".join(
                f"{k} {ta[k]:.0f}->{tb[k]:.0f}ms" for k in ta))
            if not same:
                print("    A:", ca["digest"], "\n    B:", cb["digest"])
        print(f"  peak RSS {ra['peak_rss_mib']} -> {rb['peak_rss_mib']} MiB")
    return 0 if ok else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--books", type=int)
    ap.add_argument("--sweep", help="napr. 8,25,50,100 – každá veľkosť v samostatnom procese")
    ap.add_argument("--scale", type=float, default=1.0, help="násobok počtu zápasov (lokálne zdroje)")
    ap.add_argument("--cycles", type=int, default=3)
    ap.add_argument("--recomputes", type=int, default=2, help="prepočty compute() pri overovaní")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--legacy-live", action="store_true", help="LIVE bez skutočného začiatku (start_real=False)")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--json")
    ap.add_argument("--out")
    ap.add_argument("--compare", nargs=2)
    a = ap.parse_args(argv)
    if a.compare:
        return compare(*a.compare)
    if a.sweep:
        runs = []
        for n in [int(x) for x in a.sweep.split(",")]:
            tmp = f"{a.out or '/tmp/scale'}.{n}.json"
            cmd = [sys.executable, __file__, "--books", str(n), "--scale", str(a.scale), "--cycles",
                   str(a.cycles), "--recomputes", str(a.recomputes), "--seed", str(a.seed), "--json", tmp]
            if a.live:
                cmd.append("--live")
            if a.legacy_live:
                cmd.append("--legacy-live")
            # pevný hash seed: pôvodný matcher (18f69f0) mal v LIVE legacy poradie kandidátov z množiny reťazcov
            subprocess.run(cmd, check=True, env={"PYTHONHASHSEED": "0", **os.environ})
            runs.extend(json.load(open(tmp))["runs"])
        json.dump({"runs": runs}, open(a.out or "/tmp/scale.json", "w"), indent=1)
        return 0
    r = run_one(a.books, a.seed, a.scale, a.cycles, a.live or a.legacy_live, a.recomputes, a.legacy_live)
    c = r["cycles"]
    print(f"books={r['books']} live={r['live']} reps={r['representations']} markets={r['markets']} "
          f"quotes={r['quotes']} gen={r['gen_s']}s peakRSS={r['peak_rss_mib']}MiB")
    for i, x in enumerate(c):
        print(f"  cyklus {i}: {x['times_ms']} groups={x['digest']['groups']} prov={x['digest']['provisional']} "
              f"surebets={x['digest']['surebets']}")
    if a.json:
        json.dump({"runs": [r]}, open(a.json, "w"), indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
