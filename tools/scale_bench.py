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
import gc
import hashlib
import json
import math
import os
import random
import resource
import subprocess
import sys
import time
from dataclasses import replace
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


TRUTH: dict[str, str] = {}                              # id reprezentácie -> skutočný zápas (hodnotenie párovania)


def _rep(rng, p, m, live: bool, legacy: bool = False) -> Event:
    book = p["name"]
    fid = str(rng.randrange(10**8))
    used = p.setdefault("ids", set())
    while fid in used:                                  # natívne ID sú v rámci knihy jedinečné
        fid += "u"
    used.add(fid)
    TRUTH[f"{book}:{fid}"] = str(m["i"])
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


def mutate(sources: list[list[Event]], rng: random.Random, live: bool, frac: float | None = None,
           now: float = NOW, heartbeat: float = 0.0) -> list[list[Event]]:
    """Ďalší cyklus ako z bridge: zmenený zápas je nový objekt (nové kurzy, zmiznutý/pozastavený
    trh), nezmenený ostáva ten istý objekt. PREMATCH ~3 % zápasov za cyklus, LIVE ~40 % (`frac` iné).
    `heartbeat` = podiel nezmenených zápasov, ktoré zdroj len potvrdil: nový objekt, rovnaké ceny,
    updated = now a expires posunuté (ako bridge po `confirmed`)."""
    frac = (.40 if live else .03) if frac is None else frac
    out = []
    for src in sources:
        nxt = []
        for ev in src:
            if rng.random() >= frac:
                if heartbeat and rng.random() < heartbeat:
                    ne = Event(ev.id, ev.sport, ev.league, ev.home, ev.away, ev.start, live=ev.live,
                               start_real=ev.start_real, score=ev.score, refs=dict(ev.refs))
                    for mk, outs in ev.markets.items():
                        for o, qs in outs.items():
                            for q in qs:
                                # už expirovaný kurz (gen: NOW-5) potvrdenie neoživí – zdroj ho nehlási
                                ne.add_quote(mk, o, Quote(q.bookmaker, q.price, link=q.link, updated=now, ref=q.ref,
                                                          trace=q.trace,
                                                          expires=now + 600 if q.expires >= NOW else q.expires))
                    ev = ne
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
                                                  updated=now, ref=q.ref, trace=q.trace, expires=q.expires))
            nxt.append(ne)
        out.append(nxt)
    return out


def churn_events(sources: list[list[Event]], rng: random.Random, churn: float, pool: list) -> list[list[Event]]:
    """Zmena IDENTITY (párovanie ju musí vyhodnotiť znova): preložený začiatok, iný zápis mena,
    zmiznutý zápas; zmiznuté sa s pravdepodobnosťou 1/2 za cyklus vrátia na koniec zdroja (nový zápas)."""
    back = [x for x in pool if rng.random() < .5]
    gone = {id(ev) for _, ev in back}
    pool[:] = [x for x in pool if id(x[1]) not in gone]
    out = []
    for si, src in enumerate(sources):
        nxt = []
        for ev in src:
            if rng.random() >= churn:
                nxt.append(ev)
                continue
            r = rng.random()
            if r < .4:
                nxt.append(replace(ev, start=ev.start + timedelta(minutes=rng.choice((-60, -30, -15, 15, 30, 60)))))
            elif r < .6:
                home = ev.home[:-3] if ev.home.endswith(" FC") else ev.home + " FC"
                nxt.append(replace(ev, home=home))
            else:
                pool.append((si, ev))
        out.append(nxt)
    for si, ev in back:
        out[si].append(ev)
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


def _sb_row(s) -> tuple:
    """Všetko, čo surebet nesie ďalej (odoslanie, história, overenie) – na presné porovnanie s referenciou."""
    return (s.klass, s.event.id, tuple(s.event.members), s.market, s.profit_pct, s.total_stake, tuple(s.reasons),
            s.settlement, tuple(s.risks), s.basis, tuple(s.assumptions),
            json.dumps(getattr(s, "sb_shadow", None), sort_keys=True),
            tuple(getattr(s, "prov_members", None) or ()),
            tuple((l.outcome, l.bookmaker, l.price, l.stake, l.link, l.updated, l.slip, l.where) for l in s.legs))


def _full(outputs) -> list:
    rows = []
    for x in outputs:
        if isinstance(x, list):                       # find_split main / near
            rows.append([_sb_row(s) for s in x])
        else:                                         # Opportunities: poradie aj INVALID počítadlá
            rows.append(([_sb_row(s) for s in x.confirmed], [_sb_row(s) for s in x.provisional],
                         sorted(x.invalid.items())))
    return rows


def arb(res, live: bool, silent: list[str] | None, recomputes: int, engine=None, now: float = NOW):
    """Arbitrážna časť skenu nad hotovým párovaním (rovnaké volania ako scan_once)."""
    t = {}
    events = res.confirmed
    if not live:
        events = [e for e in events if e.start > T0]
    eng = {} if engine is None else {"engine": engine}       # plný prepočet beží aj na starom kóde (porovnanie)
    kw = dict(min_profit=3.0 if live else 1.0, max_profit=float("inf"),
              max_age_sec=30 if live else None, round_to=1.0, books=None, now=now, **eng)

    def classify(raw=None):
        ops = arbitrage.classify_opportunities(events, res.provisional, 100.0, confirmed_raw=raw, **kw)
        quiet = (None if silent is None else arbitrage.classify_opportunities(
            events, res.provisional, 100.0, exclude=silent, **kw))
        return ops, quiet

    out = []
    t0 = time.perf_counter()
    raw = None
    if not live:
        raw, near = arbitrage.find_split(events, 100.0, 1.0, -1.5, float("inf"), None, 1.0, None, now=now, **eng)
        out += [raw, near]
    t["find_split"] = time.perf_counter() - t0
    t0 = time.perf_counter()
    ops, quiet = classify(raw)
    out.extend(x for x in (ops, quiet) if x is not None)
    t["classify"] = time.perf_counter() - t0
    t0 = time.perf_counter()
    for _ in range(recomputes if not live else 0):
        out.extend(x for x in classify() if x is not None)
    t["recompute"] = time.perf_counter() - t0
    if engine is not None:
        t0 = time.perf_counter()
        engine.sweep()
        t["sweep"] = time.perf_counter() - t0
    return t, (ops, quiet), out


def cycle(sources: list[list[Event]], live: bool, silent: list[str] | None, recomputes: int, engine=None,
          now: float = NOW, diff: bool = False, match=None, rows: bool = False) -> tuple[dict, dict]:
    """`engine` = incremental.ArbMemo, `match` = incremental_match.MatchMemo; `diff` = navyše plné
    párovanie aj plný prepočet arbitráže a presné porovnanie všetkých výstupov."""
    t0, c0 = time.perf_counter(), time.process_time()
    res = match.resolve(sources) if match is not None else matcher.resolve(sources)
    t = {"resolve": time.perf_counter() - t0}
    ta, ops_pair, out = arb(res, live, silent, recomputes, engine, now)
    t.update(ta)
    t["total"] = sum(t.values())
    t["cpu"] = time.process_time() - c0
    times = {k: round(v * 1000, 1) for k, v in t.items()}
    dig = _digest(res, [x for x in ops_pair if x is not None])
    # všetky výstupy arbitráže (nohy, vklady, triedy, počítadlá INVALID) – porovnanie verzií cez --compare
    dig["full_sha"] = hashlib.sha1(json.dumps(_full(out), ensure_ascii=False, default=str).encode()).hexdigest()[:16]
    if diff:
        if match is not None:
            from surebet.incremental_match import resolution_view
            t0 = time.perf_counter()
            ref = matcher.resolve(sources)
            times["full_resolve"] = round((time.perf_counter() - t0) * 1000, 1)
            dig["equal_resolve"] = resolution_view(ref) == resolution_view(res)
        tf, _, ref = arb(res, live, silent, recomputes, None, now)
        times["full_arb"] = round(sum(tf.values()) * 1000, 1)
        dig["equal_full"] = _full(ref) == _full(out)
    if rows:
        dig["rows"] = {"groups": sorted(json.dumps(sorted(e.members)) for e in res.confirmed),
                       "prov": sorted(json.dumps([sorted(p.members), p.reasons], default=str) for p in res.provisional),
                       "decisions": sorted(json.dumps(d, sort_keys=True, default=str) for d in res.decisions),
                       "surebets": [sorted(json.dumps(_sb_row(s), ensure_ascii=False, default=str) for s in
                                           (x if isinstance(x, list) else x.confirmed + x.provisional))
                                    for x in out],
                       "invalid": [dict(x.invalid) for x in out if not isinstance(x, list)]}
    if engine is not None:
        dig["memo"] = {"entries": len(engine.memo), "size": engine.size, "sigs": len(engine.sigs),
                       "hits": engine.hits, "misses": engine.misses,
                       "uncached": engine.uncached, "unit_hits": engine.unit_hits, "unit_misses": engine.unit_misses,
                       "sig_hits": engine.sig_hits, "sig_misses": engine.sig_misses}
        engine.hits = engine.misses = engine.uncached = engine.unit_hits = engine.unit_misses = 0
        engine.sig_hits = engine.sig_misses = 0
    if match is not None:
        dig["match"] = {"components": match.components, "hits": match.hits, "misses": match.misses,
                        "rematched": match.rematched, "fallbacks": match.fallbacks}
        match.components = match.hits = match.misses = match.rematched = match.fallbacks = 0
    return times, dig


def _owned(sources: list[list[Event]], shard: tuple[int, int]) -> set[str]:
    """Športy pre worker `i` z `n` (LPT podľa počtu reprezentácií): šport je celý v jednom procese."""
    i, n = shard
    count: dict[str, int] = {}
    for src in sources:
        for ev in src:
            count[ev.sport] = count.get(ev.sport, 0) + 1
    load, own = [0] * n, [set() for _ in range(n)]
    for sport, k in sorted(count.items(), key=lambda x: (-x[1], x[0])):
        w = min(range(n), key=lambda j: (load[j], j))
        load[w] += k
        own[w].add(sport)
    return own[i]


_GC = [0.0, 0.0]                  # [začiatok zberu, súčet času všetkých zberov GC v s]


def _gc_cb(phase: str, _info: dict) -> None:
    if phase == "start":
        _GC[0] = time.perf_counter()
    else:
        _GC[1] += time.perf_counter() - _GC[0]


def run_one(books: int, seed: int, scale: float, cycles: int, live: bool, recomputes: int,
            legacy: bool = False, engine: str = "full", frac: float | None = None, heartbeat: float = 0.0,
            advance: float = 0.0, churn: float = 0.0, match: bool = True, fracs: list[float] | None = None,
            shard: tuple[int, int] | None = None, rows: bool = False, outage: int | None = None,
            gc_every: int = 0) -> dict:
    """`fracs` = podiel zmenených zápasov pre cykly 1, 2, … (namiesto jedného `frac`); `shard` = (i, n):
    worker spracuje len svoje športy (zdroje generuje a mení celé, aby postupnosť zmien bola rovnaká);
    `outage` = index knihy, ktorej zdroj v cykle 2 vypadne (prázdny) a v cykle 3 sa vráti celý;
    `gc_every` > 0 = ako GC_FULL_SEC v scanneri: generácia 2 len ručne po každom `gc_every`-tom cykle."""
    gc.callbacks.append(_gc_cb)
    if gc_every:
        gc.set_threshold(*gc.get_threshold()[:2], 1_000_000)
    t0 = time.perf_counter()
    sources = gen(books, seed, scale, live, legacy)
    gen_s = time.perf_counter() - t0
    reps = sum(len(s) for s in sources)
    quotes = sum(len(qs) for s in sources for e in s for o in e.markets.values() for qs in o.values())
    markets = sum(len(e.markets) for s in sources for e in s)
    silent = [f"bk{b:03d}" for b in range(books) if b % 7 == 5]
    own = _owned(sources, shard) if shard else None
    rng = random.Random(seed + 99)
    crng, pool = random.Random(seed + 7), []      # samostatný generátor: bez churn rovnaká postupnosť ako predtým
    rss0, rss_gen = _rss_mib(), _rss_now_mib()
    memo = mm = None
    if engine != "full":
        from surebet.incremental import ArbMemo
        memo = ArbMemo()
        if match:
            from surebet.incremental_match import MatchMemo
            mm = MatchMemo()
    cyc = []
    for c in range(cycles):
        now = NOW + c * advance
        if c:
            sources = mutate(sources, rng, live, fracs[c - 1] if fracs else frac, now, heartbeat)
            if churn:
                sources = churn_events(sources, crng, churn, pool)
        view = sources if own is None else [[e for e in s if e.sport in own] for s in sources]
        if outage is not None and c == 2:
            view = [[] if i == outage else s for i, s in enumerate(view)]
        g0 = _GC[1]
        times, dig = cycle(view, live, silent, recomputes, memo, now, diff=engine == "diff", match=mm, rows=rows)
        if gc_every and (c + 1) % gc_every == 0:
            t0 = time.perf_counter()
            gc.collect()
            times["total"] = round(times["total"] + (time.perf_counter() - t0) * 1000, 1)
        times["gc"] = round((_GC[1] - g0) * 1000, 1)
        cyc.append({"times_ms": times, "digest": dig, "rss_mib": _rss_mib(), "rss_now_mib": _rss_now_mib(),
                    "frac": fracs[c - 1] if fracs and c else frac if c else None})
    return {"books": books, "seed": seed, "scale": scale, "live": live, "legacy_live": legacy, "recomputes": recomputes,
            "engine": engine, "frac": frac, "fracs": fracs, "heartbeat": heartbeat, "advance": advance, "churn": churn,
            "gc_every": gc_every,
            "match": bool(mm), "representations": reps, "markets": markets, "quotes": quotes, "gen_s": round(gen_s, 1),
            "shard": list(shard) if shard else None, "sports": sorted(own) if own is not None else None,
            "rss_after_gen_mib": rss0, "rss_now_after_gen_mib": rss_gen, "peak_rss_mib": _rss_mib(), "cycles": cyc}


def _rss_now_mib() -> float:
    """Aktuálne RSS (ps), nie maximum – rast pamäte pri opakovaných cykloch."""
    out = subprocess.run(["ps", "-o", "rss=", "-p", str(os.getpid())], capture_output=True, text=True).stdout
    return round(int(out.strip() or 0) / 1024, 1)


def _rss_mib() -> float:
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(r / (1024 * 1024) if sys.platform == "darwin" else r / 1024, 1)


def compare(a_path: str, b_path: str) -> int:
    a, b = json.load(open(a_path)), json.load(open(b_path))
    ok = True
    for ra, rb in zip(a["runs"], b["runs"]):
        print(f"books={ra['books']} live={ra['live']} reps={ra['representations']} quotes={ra['quotes']}")
        for i, (ca, cb) in enumerate(zip(ra["cycles"], rb["cycles"])):
            da, db = ({k: v for k, v in c["digest"].items()
                       if k not in ("memo", "match", "equal_full", "equal_resolve", "rows")}
                      for c in (ca, cb))
            same = da == db
            ok &= same
            ta, tb = ca["times_ms"], cb["times_ms"]
            print(f"  cyklus {i}: zhoda={same} " + " ".join(
                f"{k} {ta[k]:.0f}->{tb.get(k, 0):.0f}ms" for k in ta))
            if not same:
                print("    A:", ca["digest"], "\n    B:", cb["digest"])
        print(f"  peak RSS {ra['peak_rss_mib']} -> {rb['peak_rss_mib']} MiB")
    return 0 if ok else 1


def merge_shards(paths: list[str], ref_path: str | None) -> dict:
    """Spojí výstupy workerov (`--shard i/n --rows`): čas cyklu = najpomalší worker (bežia súbežne), CPU = súčet;
    s `ref_path` (beh bez shardov s `--rows`) porovná všetky riadky – skupiny, hypotézy, rozhodnutia, surebety."""
    runs = [json.load(open(p))["runs"][0] for p in paths]
    ref = json.load(open(ref_path))["runs"][0] if ref_path else None
    out = []
    for c in range(len(runs[0]["cycles"])):
        cs = [r["cycles"][c] for r in runs]
        rows = {k: sorted(x for cy in cs for x in cy["digest"]["rows"][k]) for k in ("groups", "prov", "decisions")}
        rows["surebets"] = [sorted(x for cy in cs for x in cy["digest"]["rows"]["surebets"][i])
                            for i in range(len(cs[0]["digest"]["rows"]["surebets"]))]
        inv = []
        for i in range(len(cs[0]["digest"]["rows"]["invalid"])):
            acc: dict[str, int] = {}
            for cy in cs:
                for k, v in cy["digest"]["rows"]["invalid"][i].items():
                    acc[k] = acc.get(k, 0) + v
            inv.append({k: v for k, v in acc.items() if v})
        rows["invalid"] = inv
        row = {"wall_ms": max(cy["times_ms"]["total"] for cy in cs), "cpu_ms": round(sum(cy["times_ms"]["cpu"] for cy in cs), 1),
               "worker_ms": [cy["times_ms"]["total"] for cy in cs], "rss_now_mib": [cy["rss_now_mib"] for cy in cs]}
        if ref:
            rr = ref["cycles"][c]
            want = dict(rr["digest"]["rows"])
            want["invalid"] = [{k: v for k, v in d.items() if v} for d in want["invalid"]]
            row["equal_ref"] = rows == want
            row["ref_ms"] = rr["times_ms"]["total"]
            row["ref_cpu_ms"] = rr["times_ms"]["cpu"]
        out.append(row)
    return {"sports": [r["sports"] for r in runs], "cycles": out,
            "peak_rss_mib": [r["peak_rss_mib"] for r in runs],
            "rss_now_after_gen_mib": [r["rss_now_after_gen_mib"] for r in runs]}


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
    ap.add_argument("--fracs", help="podiely zmenených zápasov pre cykly 1, 2, … (napr. 0,0.01,0.05,0.2,1)")
    ap.add_argument("--shard", help="i/n – worker spracuje len svoje športy (LPT podľa počtu reprezentácií)")
    ap.add_argument("--shards", type=int, help="spustí n workerov súbežne a spojí ich výstupy (s --ref porovná)")
    ap.add_argument("--ref", help="výstup behu bez shardov s --rows (referencia pre --shards)")
    ap.add_argument("--rows", action="store_true", help="uloží všetky riadky výstupu (pre --shards)")
    ap.add_argument("--engine", choices=("full", "inc", "diff"), default="full",
                    help="full = pôvodný plný prepočet, inc = incremental.ArbMemo + MatchMemo, diff = inc + plná referencia")
    ap.add_argument("--no-match", action="store_true", help="inc/diff bez MatchMemo (len arbitráž inkrementálne)")
    ap.add_argument("--frac", type=float, help="podiel zmenených zápasov za cyklus (predvolene 3 %% / LIVE 40 %%)")
    ap.add_argument("--heartbeat", type=float, default=0.0, help="podiel nezmenených zápasov len potvrdených zdrojom")
    ap.add_argument("--advance", type=float, default=0.0, help="posun hodín medzi cyklami v sekundách (expirácia)")
    ap.add_argument("--churn", type=float, default=0.0,
                    help="podiel zápasov so zmenenou identitou za cyklus (preložený, premenovaný, zmiznutý/nový)")
    ap.add_argument("--outage-book", type=int, help="index knihy, ktorej zdroj v cykle 2 vypadne a v cykle 3 sa vráti")
    ap.add_argument("--gc-full-every", type=int, default=0,
                    help="generácia 2 GC len ručne po každom N-tom cykle (ako GC_FULL_SEC v scanneri); 0 = Python")
    a = ap.parse_args(argv)
    if a.compare:
        return compare(*a.compare)
    fracs = [float(x) for x in a.fracs.split(",")] if a.fracs else None
    cycles = len(fracs) + 1 if fracs else a.cycles
    fwd = ["--scale", str(a.scale), "--cycles", str(cycles), "--recomputes", str(a.recomputes), "--seed", str(a.seed),
           "--engine", a.engine, "--heartbeat", str(a.heartbeat), "--advance", str(a.advance), "--churn", str(a.churn)]
    fwd += (["--no-match"] if a.no_match else []) + (["--frac", str(a.frac)] if a.frac is not None else [])
    fwd += (["--fracs", a.fracs] if a.fracs else []) + (["--live"] if a.live else [])
    fwd += (["--legacy-live"] if a.legacy_live else []) + (["--outage-book", str(a.outage_book)]
                                                         if a.outage_book is not None else [])
    fwd += ["--gc-full-every", str(a.gc_full_every)]
    # pevný hash seed: pôvodný matcher (18f69f0) mal v LIVE legacy poradie kandidátov z množiny reťazcov
    env = {**os.environ, "PYTHONHASHSEED": "0"}
    if a.shards:
        base = a.json or "/tmp/shards.json"
        paths = [f"{base}.s{i}.json" for i in range(a.shards)]
        procs = [subprocess.Popen([sys.executable, __file__, "--books", str(a.books), *fwd, "--rows",
                                   "--shard", f"{i}/{a.shards}", "--json", p], env=env, stdout=subprocess.DEVNULL)
                 for i, p in enumerate(paths)]
        if any([p.wait() for p in procs]):
            return 1
        m = merge_shards(paths, a.ref)
        for i, cy in enumerate(m["cycles"]):
            print(f"  cyklus {i}: {cy}")
        print(f"  športy: {m['sports']} peak RSS {m['peak_rss_mib']} "
              f"po gen {m['rss_now_after_gen_mib']}")
        json.dump(m, open(base, "w"), indent=1)
        return 0 if all(cy.get("equal_ref", True) for cy in m["cycles"]) else 1
    if a.sweep:
        runs = []
        for n in [int(x) for x in a.sweep.split(",")]:
            tmp = f"{a.out or '/tmp/scale'}.{n}.json"
            subprocess.run([sys.executable, __file__, "--books", str(n), *fwd, "--json", tmp], check=True, env=env)
            runs.extend(json.load(open(tmp))["runs"])
        json.dump({"runs": runs}, open(a.out or "/tmp/scale.json", "w"), indent=1)
        return 0
    shard = tuple(int(x) for x in a.shard.split("/")) if a.shard else None
    r = run_one(a.books, a.seed, a.scale, cycles, a.live or a.legacy_live, a.recomputes, a.legacy_live,
                a.engine, a.frac, a.heartbeat, a.advance, a.churn, not a.no_match, fracs, shard, a.rows, a.outage_book,
                a.gc_full_every)
    c = r["cycles"]
    print(f"books={r['books']} live={r['live']} reps={r['representations']} markets={r['markets']} "
          f"quotes={r['quotes']} gen={r['gen_s']}s peakRSS={r['peak_rss_mib']}MiB engine={r['engine']}")
    for i, x in enumerate(c):
        d = x["digest"]
        print(f"  cyklus {i}: {x['times_ms']} groups={d['groups']} prov={d['provisional']} "
              f"surebets={d['surebets']} rss={x['rss_now_mib']}" +
              (f" memo={d['memo']}" if "memo" in d else "") +
              (f" match={d['match']}" if "match" in d else "") +
              (f" equal_resolve={d['equal_resolve']}" if "equal_resolve" in d else "") +
              (f" equal_full={d['equal_full']}" if "equal_full" in d else ""))
    if a.json:
        json.dump({"runs": [r]}, open(a.json, "w"), indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
