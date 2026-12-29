"""Diferenčné testy inkrementálnej arbitráže (incremental.ArbMemo) proti plnému prepočtu.

Po KAŽDOM prechode stavu (nezmenené dáta, heartbeat, zmeny kurzov, nové/zmiznuté zápasy, pozastavenie,
expirácia bez nových cien, výpadok a návrat producenta, zmena ID zápasu, resync, prehodené tímy, neistá
skupina, zmena politiky, PREMATCH -> LIVE, zmena na mieste počas overenia) sa porovnajú kompletné výstupy
skenu: find_split (main/near), classify (aj tichý beh s exclude) a prepočet overenia – nohy, vklady,
triedy, dôvody, settlement, tieň aj INVALID počítadlá. Beží: python -m surebet.tests."""
from __future__ import annotations

import json
import math
import random
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from . import arbitrage, settlement_rules
from .incremental import ArbMemo
from .incremental_match import MatchMemo, resolution_view
from .matcher import resolve
from .models import Event, ProvisionalGroup, Quote

NOW = 1_900_000_000.0
T0 = datetime(2030, 3, 1, 12, 0, tzinfo=timezone.utc)
BOOKS = ("TipsportCZ", "TipsportSK", "FortunaSK", "NikeSK", "DOXXbet", "Pinnacle", "Bet365")
SILENT = ["pinnacle", "fortuna"]
TTL = {b: (40.0 if b in ("NikeSK", "DOXXbet") else 600.0) for b in BOOKS}   # krátka platnosť = expirácia


def _sig(x: float) -> float:
    return 1 / (1 + math.exp(-x))


def _truth(sport: str, d: float, mu: float) -> dict[str, list[tuple[str, float]]]:
    """Konzistentné pravdepodobnosti trhov jedného zápasu (rozdiel síl d, očakávaný súčet mu)."""
    if sport == "tennis":
        ph = _sig(d)
        return {"h2h": [("home", ph), ("away", 1 - ph)],
                "totals_22.5": [("over", _sig((mu - 22.5) / 3)), ("under", 1 - _sig((mu - 22.5) / 3))],
                "ah_-2.5": [("home", _sig((3 * d - 2.5) / 3)), ("away", 1 - _sig((3 * d - 2.5) / 3))],
                "ah_+2.5": [("home", _sig((3 * d + 2.5) / 3)), ("away", 1 - _sig((3 * d + 2.5) / 3))]}
    pd = .27 if sport == "soccer" else .22
    ph = (1 - pd) * _sig(d / .9)
    pa = 1 - pd - ph
    out = {"dc": [("1X", ph + pd), ("12", ph + pa), ("X2", pd + pa)]}
    if sport == "soccer":
        out["h2h"] = [("home", ph), ("draw", pd), ("away", pa)]
        out["dnb"] = [("home", ph / (ph + pa)), ("away", pa / (ph + pa))]
        lines = (1.5, 2.5, 3.5)
    else:                                    # hokej: víťaz s predĺžením + 1X2 v riadnom čase (crossot)
        out["h2h"] = [("home", ph + pd / 2), ("away", pa + pd / 2)]
        out["h2h_regtime"] = [("home", ph), ("draw", pd), ("away", pa)]
        lines = (4.5, 5.5)
    for line in lines:
        po = _sig((mu - line) / 1.1)
        out[f"totals_{line}"] = [("over", po), ("under", 1 - po)]
    for h in (-1.5, -0.5, 0.5, 1.5):
        phc = _sig((d + h) / 1.1)
        out[f"ah_{h:+.1f}"] = [("home", phc), ("away", 1 - phc)]
    return out


class World:
    """Stav zdrojov ako ho vidí scanner: kurzy kníh, potvrdenia (heartbeat) a natívne ID zápasov."""

    def __init__(self, seed: int):
        self.rng = random.Random(seed)
        self.events: list[dict] = []
        self.prices: dict[tuple, float] = {}       # (kniha, zápas, trh, výsledok) -> kurz (1.0 = pozastavený)
        self.confirmed = {b: NOW for b in BOOKS}
        self.offline: set[str] = set()
        self.ids: dict[tuple, str] = {}
        self.shift: dict[tuple, int] = {}          # (kniha, zápas) -> posun začiatku v minútach (preloženie)
        self.names: dict[tuple, tuple] = {}        # (kniha, zápas) -> (domáci, hostia) podľa knihy
        self.refs: dict[tuple, str] = {}           # (kniha, zápas) -> sportradar ID (kotva)
        self.real = False                          # LIVE so skutočným začiatkom (start_real) / legacy
        self.now = NOW
        for _ in range(30):
            self.add_event()

    def add_event(self) -> None:
        rng = self.rng
        i = len(self.events)
        sport = rng.choice(("soccer", "soccer", "icehockey", "tennis"))
        mu = {"soccer": 2.6, "icehockey": 5.4, "tennis": 22.0}[sport] + rng.uniform(-.6, .6)
        ev = {"i": i, "sport": sport, "home": f"Alfa{i} Mesto", "away": f"Beta{i} Dedina",
              "start": T0 + timedelta(minutes=30 * i), "truth": _truth(sport, rng.gauss(0, .8), mu),
              "live": False, "gone": False}
        self.events.append(ev)
        for b in BOOKS:
            if rng.random() < .8:
                self.quote_book(b, ev)

    def quote_book(self, b: str, ev: dict) -> None:
        rng = self.rng
        for m, outs in ev["truth"].items():
            if rng.random() < .15:
                continue                       # kniha trh nemá
            est = [p * math.exp(rng.gauss(0, .06)) for _, p in outs]
            k = (1 + rng.uniform(.02, .06)) / sum(est)
            for (o, _), e in zip(outs, est):
                self.prices[(b, ev["i"], m, o)] = round(1 / (e * k), 2)

    def build(self, live: bool = False) -> list[list[Event]]:
        """Nové objekty pri každom volaní (ako most/bridge pri každom exporte)."""
        out = []
        for b in BOOKS:
            if b in self.offline:
                continue
            src: dict[int, Event] = {}
            at = self.confirmed[b]
            for (bk, i, m, o), p in self.prices.items():
                ev = self.events[i]
                if bk != b or ev["gone"] or ev["live"] != live:
                    continue
                e = src.get(i)
                if e is None:
                    nid = self.ids.get((b, i), str(i))
                    home, away = self.names.get((b, i), (ev["home"], ev["away"]))
                    e = src[i] = Event(f"{b}:{nid}", ev["sport"], "Liga", home, away,
                                       ev["start"] + timedelta(minutes=self.shift.get((b, i), 0)),
                                       live=live, score="1:0" if live else None, start_real=live and self.real)
                    if (b, i) in self.refs:
                        e.refs = {"sportradar": self.refs[(b, i)]}
                e.add_quote(m, o, Quote(b, p, link=f"https://{b}/{i}", updated=at, expires=at + TTL[b],
                                        ref=f"{b}-{i}"))
            out.append(list(src.values()))
        return out

    def keys(self, pred=lambda k: True) -> list[tuple]:
        return [k for k in self.prices if pred(k) and not self.events[k[1]]["gone"]]


def _row(s) -> tuple:
    return (s.klass, s.event.id, tuple(s.event.members), s.market, s.profit_pct, s.total_stake, tuple(s.reasons),
            s.settlement, tuple(s.risks), s.basis, tuple(s.assumptions),
            json.dumps(getattr(s, "sb_shadow", None), sort_keys=True), tuple(getattr(s, "prov_members", None) or ()),
            tuple((l.outcome, l.bookmaker, l.price, l.stake, l.link, l.updated, l.slip, l.where) for l in s.legs))


def _rows(x) -> list:
    if isinstance(x, list):
        return [_row(s) for s in x]
    return [[_row(s) for s in x.confirmed], [_row(s) for s in x.provisional], sorted(x.invalid.items())]


def _scan(events, groups, now, engine, live: bool, between=None) -> list:
    """Arbitrážna časť scan_once: find_split + classify (normálny a tichý beh) + prepočet overenia."""
    eng = {} if engine is None else {"engine": engine}
    kw = dict(min_profit=1.0 if not live else 0.5, max_profit=float("inf"), max_age_sec=30 if live else None,
              round_to=1.0, books=None, now=now, **eng)
    out = []
    raw = None
    if not live:
        raw, near = arbitrage.find_split(events, 100.0, 1.0, -1.5, float("inf"), None, 1.0, None, now=now, **eng)
        out += [raw, near]
    out.append(arbitrage.classify_opportunities(events, groups, 100.0, confirmed_raw=raw, **kw))
    out.append(arbitrage.classify_opportunities(events, groups, 100.0, exclude=SILENT, **kw))
    if between is not None:
        between(events)                         # overenie zmení kurzy zápasu na mieste (ako _apply_b365)
    out.append(arbitrage.classify_opportunities(events, groups, 100.0, **kw))
    return [_rows(x) for x in out]


def _check(world: World, engines: dict, label: str, extra_groups=(), between=None, expect_cached=None) -> None:
    for live in (False, True):
        res = resolve(world.build(live))
        groups = list(res.provisional) + [g for g in extra_groups if g.event.live == live]
        eng = engines[live]
        eng.hits = eng.misses = eng.uncached = 0
        ref = _scan(res.confirmed, groups, world.now, None, live, between)
        if between is not None:                # rovnaký východiskový stav pre inkrementálny beh
            res = resolve(world.build(live))
            groups = list(res.provisional) + [g for g in extra_groups if g.event.live == live]
        got = _scan(res.confirmed, groups, world.now, eng, live, between)
        assert got == ref, f"{label} ({'LIVE' if live else 'PREMATCH'}): inkrementálny výsledok sa líši od plného"
        assert eng.mismatches == 0, label
        if expect_cached is not None and not live:
            assert (eng.misses == 0 and eng.uncached == 0) == expect_cached, \
                f"{label}: misses={eng.misses} uncached={eng.uncached}, očakávané z pamäte={expect_cached}"
        eng.sweep()


def _transitions(world: World, engines: dict) -> int:
    """Pomenované prechody v realistickom poradí; vráti počet surebetov referencie na kontrolu pokrytia."""
    rng = world.rng
    _check(world, engines, "studený štart")
    _check(world, engines, "nezmenené dáta", expect_cached=True)
    world.now += 5
    world.confirmed = {b: world.now for b in BOOKS}                      # heartbeat: nové objekty, iné updated/expires
    _check(world, engines, "heartbeat bez zmeny cien", expect_cached=True)
    k = rng.choice(world.keys())
    world.prices[k] = round(world.prices[k] * 1.07, 2)
    _check(world, engines, "malá zmena kurzu", expect_cached=False)
    keys = world.keys()
    for k in rng.sample(keys, len(keys) // 2):
        world.prices[k] = round(max(1.01, world.prices[k] * math.exp(rng.gauss(0, .05))), 2)
    _check(world, engines, "veľká zmena kurzov")
    world.add_event()
    world.events[3]["gone"] = True
    _check(world, engines, "nový a zmiznutý zápas")
    susp = world.keys(lambda k: k[1] == 5 and k[0] == "TipsportCZ")
    saved = {k: world.prices[k] for k in susp}
    for k in susp:
        world.prices[k] = 1.0
    _check(world, engines, "pozastavenie trhov")
    world.prices.update(saved)
    _check(world, engines, "obnovenie trhov")
    world.now += 45                                                     # Niké/DOXX bez potvrdenia expirujú
    _check(world, engines, "expirácia bez nových cien", expect_cached=False)
    world.confirmed["NikeSK"] = world.now
    _check(world, engines, "heartbeat obnoví platnosť")
    world.confirmed["DOXXbet"] = world.now
    world.offline.add("FortunaSK")
    _check(world, engines, "výpadok producenta")
    world.offline.discard("FortunaSK")
    world.confirmed["FortunaSK"] = world.now
    _check(world, engines, "návrat producenta (reštart, nová epocha)")
    for i in range(0, 12):
        world.ids[("Bet365", i)] = f"re{i}"
    _check(world, engines, "zmena natívnych ID zápasov")
    keys = world.keys()
    for k in rng.sample(keys, len(keys) // 3):                           # zmeškané delty -> plný resync
        world.prices[k] = round(max(1.01, world.prices[k] * math.exp(rng.gauss(0, .04))), 2)
    world.events[7]["gone"] = True
    world.add_event()
    world.confirmed = {b: world.now for b in BOOKS}
    _check(world, engines, "resync po zmeškaných deltách")
    ev = next(e for e in world.events if e["sport"] == "soccer" and not e["gone"])
    flip = world.keys(lambda k: k[0] == "NikeSK" and k[1] == ev["i"] and k[2] == "h2h")
    back = {k: world.prices[k] for k in flip}
    for k in flip:                                                      # Niké prehodí tímy: favorit na druhej strane
        o = {"home": "away", "away": "home"}.get(k[3], k[3])
        world.prices[k] = back.get((k[0], k[1], k[2], o), world.prices[k])
    _check(world, engines, "stávkovka s prehodenými tímami (flipped_books)")
    world.prices.update(back)
    _check(world, engines, "prehodenie opravené")
    settlement_rules.REFERENCE_ONLY = frozenset({"bet365"})
    try:
        _check(world, engines, "zmena politiky (stávkovka len na porovnanie)", expect_cached=True)
    finally:
        settlement_rules.REFERENCE_ONLY = frozenset()
    # neistá skupina: hypotetické zlúčenie dvoch zápasov (aj orientačne voľná)
    srcs = world.build()
    a, b = srcs[0][0], srcs[2][-1]
    merged = Event(f"{a.id}+{b.id}", a.sport, a.league, a.home, a.away, a.start, members=[a.id, b.id])
    for e in (a, b):
        for m, outs in e.markets.items():
            for o, qs in outs.items():
                for q in qs:
                    merged.add_quote(m, o, q)
    groups = [ProvisionalGroup(merged, ["ambiguous_event"], [a.id, b.id]),
              ProvisionalGroup(merged, ["ambiguous_orientation"], [a.id, b.id], orientation_free=True)]
    _check(world, engines, "neistá skupina", extra_groups=groups)

    def verify(events):                                                 # overenie: čerstvé kurzy jednej knihy
        for e in events[:5]:
            for outs in e.markets.values():
                for o, qs in outs.items():
                    outs[o] = [replace(q, price=round(q.price * 1.05, 2)) if q.bookmaker == "TipsportCZ" else q
                               for q in qs]
    _check(world, engines, "zmena na mieste medzi hľadaniami (overenie)", between=verify)

    def rebrand(events):                                                # rovnaká cena, iná stávkovka (iná rodina)
        for e in events:
            for outs in e.markets.values():
                for o, qs in outs.items():
                    outs[o] = [replace(q, bookmaker="TipsportSK") if q.bookmaker == "FortunaSK" else q for q in qs]
    _check(world, engines, "kurz na tej istej pozícii pod inou stávkovkou", between=rebrand)
    for e in world.events[:6]:                                          # PREMATCH -> LIVE (vek kurzu rozhoduje)
        e["live"] = True
    world.confirmed = {b: world.now - 20 for b in BOOKS}
    _check(world, engines, "PREMATCH -> LIVE")
    world.now += 15                                                     # LIVE kurzy prekročia vek 30 s
    _check(world, engines, "LIVE starnutie kurzov")
    world.confirmed = {b: world.now for b in BOOKS}
    _check(world, engines, "LIVE heartbeat")
    res = resolve(world.build())
    return sum(len(x) for x in _scan(res.confirmed, res.provisional, world.now, None, False)[0:1])


def _fuzz(seed: int, steps: int) -> None:
    """Náhodné poradie prechodov; porovnanie po každom kroku."""
    world = World(seed)
    engines = {False: ArbMemo(), True: ArbMemo()}
    rng = world.rng
    for step in range(steps):
        r = rng.random()
        if r < .25:
            keys = world.keys()
            for k in rng.sample(keys, max(1, int(len(keys) * rng.choice((.01, .05, .2, 1.0))))):
                world.prices[k] = round(max(1.0, world.prices[k] * math.exp(rng.gauss(0, .05))), 2)
        elif r < .35:
            world.add_event()
        elif r < .45:
            rng.choice([e for e in world.events if not e["gone"]])["gone"] = True
        elif r < .55:
            world.now += rng.choice((5, 20, 45))
        elif r < .65:
            world.confirmed[rng.choice(BOOKS)] = world.now
        elif r < .72:
            b = rng.choice(BOOKS)
            world.offline ^= {b}
        elif r < .80:
            rng.choice([e for e in world.events if not e["gone"]])["live"] ^= True
        elif r < .88:
            world.ids[(rng.choice(BOOKS), rng.randrange(len(world.events)))] = f"x{step}"
        # inak nezmenené dáta (len nové objekty)
        _check(world, engines, f"fuzz {seed} krok {step}")


def _fallback() -> None:
    """Pokazená pamäť: kontrola proti plnému prepočtu ju odhalí, zaloguje, vyprázdni a vráti referenciu."""
    world = World(3)
    res = resolve(world.build())
    eng = ArbMemo(check_every=1)
    ref = arbitrage.find_surebets(res.confirmed, 100.0, -1.5, now=world.now)
    assert ref, "fixture musí mať aspoň jeden kandidát"
    assert _rows(eng.find_surebets(res.confirmed, 100.0, -1.5, now=world.now)) == _rows(ref)
    for entry in eng.memo.values():                      # podvrhnutý vklad v pamäti
        for pk, rows in entry[1].items():
            if isinstance(rows, tuple) and rows and isinstance(rows[0], tuple) and len(rows[0]) == 4:
                market, profit, total, legs = rows[0]
                entry[1][pk] = ((market, profit, total, tuple(l[:4] + (l[4] + 1,) for l in legs)),) + rows[1:]
    got = eng.find_surebets(res.confirmed, 100.0, -1.5, now=world.now)
    assert eng.mismatches == 1 and _rows(got) == _rows(ref), "pokazená pamäť musí vrátiť plný prepočet"
    # PREMATCH s vekovým limitom strieda find_split a undated: obe kontroly musia mať vlastnú kadenciu.
    eng = ArbMemo(check_every=2)
    opts = dict(min_profit=-1.5, max_age_sec=600, now=world.now)
    expected = arbitrage.find_surebets(res.confirmed, **opts)
    assert expected and _rows(eng.find_surebets(res.confirmed, **opts)) == _rows(expected)
    eng.undated(res.confirmed, 600, None, None, world.now)
    for key, (_, values) in eng.memo.items():
        if key[0] == "event":
            for params in values:
                if isinstance(params, tuple) and params[0] != "undated":
                    values[params] = ()
    got = eng.find_surebets(res.confirmed, **opts)
    assert eng.mismatches == 1 and _rows(got) == _rows(expected), "undated nesmie vyhladovať kontrolu výsledku"
    assert len(eng.memo) == 0
    eng = ArbMemo(check_every=2)
    def split():
        return arbitrage.find_split(res.confirmed, 100.0, -1.5, -2, now=world.now, engine=eng)
    split_ref = arbitrage.find_split(res.confirmed, 100.0, -1.5, -2, now=world.now)
    assert split_ref[0] and _rows(split()[0]) == _rows(split_ref[0])
    eng.find_surebets(res.confirmed, min_profit=-2, exclude=SILENT, now=world.now)
    for key, (_, values) in eng.memo.items():
        if key[0] == "event":
            for params in values:
                if isinstance(params, tuple) and not params[6]:
                    values[params] = ()
    assert _rows(split()[0]) == _rows(split_ref[0]) and eng.mismatches == 1
    # výnimka v pamäti (nie rozdiel výsledku) nesmie zastaviť sken: plný prepočet, pamäť vyprázdnená
    eng = ArbMemo()
    eng.find_surebets(res.confirmed, 100.0, -1.5, now=world.now)
    for entry in eng.memo.values():
        for pk, rows in entry[1].items():
            if isinstance(rows, tuple) and rows and isinstance(rows[0], tuple) and len(rows[0]) == 4:
                entry[1][pk] = (("zlý riadok",),)
    got = eng.find_surebets(res.confirmed, 100.0, -1.5, now=world.now)
    assert eng.failures == 1 and _rows(got) == _rows(ref) and not eng.memo, "výnimka musí vrátiť plný prepočet"
    eng.find_surebets(res.confirmed, 100.0, -1.5, now=world.now)
    for entry in eng.sigs.values():                # pokazená pamäť signatúr: classify ide ďalej bez nich
        entry[1] = {m: ("zlá",) for m in entry[1]}
    kw = dict(total_stake=100.0, min_profit=-1.5, max_age_sec=600, now=world.now)
    a = arbitrage.classify_opportunities(res.confirmed, res.provisional, **kw)
    b = arbitrage.classify_opportunities(res.confirmed, res.provisional, engine=eng, **kw)
    assert eng.failures == 2 and a.invalid == b.invalid
    assert [_row(s) for s in a.confirmed + a.provisional] == [_row(s) for s in b.confirmed + b.provisional]
    # počítadlá lievika idú vždy plným výpočtom (rovnaké stats)
    from collections import Counter
    s1, s2 = Counter(), Counter()
    arbitrage.find_surebets(res.confirmed, 100.0, 1.0, now=world.now, stats=s1)
    eng.find_surebets(res.confirmed, 100.0, 1.0, now=world.now, stats=s2)
    assert s1 == s2


def _mcheck(world: World, mms: dict, label: str, overrides=None, expect_hits=None, seen=None) -> None:
    """Komponentové párovanie (MatchMemo) == plný resolve: skupiny, členovia, orientácia, kurzy (identita
    objektov), provizórne skupiny aj rozhodnutia; pri expect_hits sa PREMATCH nesmie párovať znova."""
    for live in (False, True):
        src = world.build(live)
        ref = resolve(src, overrides=overrides)
        mm = mms[live]
        misses = mm.misses
        got = mm.resolve(src, overrides=overrides)
        assert resolution_view(got) == resolution_view(ref), \
            f"{label} ({'LIVE' if live else 'PREMATCH'}): komponentové párovanie sa líši od plného resolve"
        assert mm.mismatches == 0, label
        if expect_hits is not None and not live:
            assert (mm.misses == misses) == expect_hits, f"{label}: nové párovanie={mm.misses - misses}"
        if seen is not None:
            seen["provisional"] += len(ref.provisional)
            seen["swapped"] += sum(r == "swapped" for g in ref.confirmed for r in g.orient.values())
            seen["joined"] += sum(len(g.members) > 1 for g in ref.confirmed)


def _match_transitions() -> dict:
    from . import config
    world = World(5)
    mms = {False: MatchMemo(), True: MatchMemo()}
    seen = {"provisional": 0, "swapped": 0, "joined": 0}
    chk = lambda label, **kw: _mcheck(world, mms, label, seen=seen, **kw)
    bk = lambda i, n=0: [b for b in BOOKS if any(k[:2] == (b, i) for k in world.prices)][n]   # kniha so zápasom
    eid = lambda i, n=0: f"{bk(i, n)}:{world.ids.get((bk(i, n), i), str(i))}"
    chk("studený štart")
    chk("nezmenené dáta", expect_hits=True)
    for k in world.rng.sample(world.keys(), len(world.prices) // 5):
        world.prices[k] = round(world.prices[k] * 1.05, 2)
    chk("zmena kurzov bez zmeny identity", expect_hits=True)
    world.now += 20
    world.confirmed = {b: world.now for b in BOOKS}
    chk("heartbeat", expect_hits=True)
    world.shift[(bk(3), 3)] = 20
    chk("preložený zápas v jednej knihe", expect_hits=False)
    world.shift[(bk(3), 3)] = 600
    chk("zápas preložený o 10 h (rozpad skupiny)")
    del world.shift[(bk(3), 3)]
    chk("návrat pôvodného času")
    world.names[(bk(5, 1), 5)] = (world.events[5]["away"], world.events[5]["home"])
    chk("prehodené strany (swapped)", expect_hits=False)
    world.names[(bk(6, 1), 6)] = (world.events[6]["home"] + " B", world.events[6]["away"])
    world.names[(bk(7, 2), 7)] = ("Alfa7 Mestecko", "Beta7 Dedinka")
    chk("podobné mená (neisté páry)")
    world.names[(bk(8), 8)] = (world.events[9]["home"], world.events[9]["away"])
    chk("mená iného zápasu v inom čase")
    for n in range(3):
        world.refs[(bk(10, n), 10)] = "sr:10"
    world.names[(bk(10, 2), 10)] = ("Gama Mesto", "Delta Obec")
    chk("kotva spája zápas s inými menami")
    world.refs[(bk(11), 11)] = world.refs[(bk(11), 12)] = "sr:11"
    world.refs[(bk(11, 1), 11)] = "sr:11"
    chk("duplicitná kotva v jednej knihe sa ruší")
    a, b = eid(13), eid(13, 1)
    chk("override different", overrides={"|".join(sorted((a, b))): "different"})
    chk("override same_swapped mimo kandidátov", overrides={"|".join(sorted((a, eid(14)))): "same_swapped"})
    chk("bez override (zmena kľúča vyprázdni pamäť)")
    world.events[15]["gone"] = True
    world.add_event()
    chk("zmiznutý a nový zápas")
    world.ids[(bk(16), 16)] = "nove-id"
    chk("zmenené natívne ID")
    world.offline.add("NikeSK")
    chk("výpadok producenta")
    world.offline.discard("NikeSK")
    chk("návrat producenta")
    for i in (2, 3, 5, 10, 17, 18):
        world.events[i]["live"] = True
    chk("PREMATCH -> LIVE (legacy bez skutočného začiatku)")
    world.real = True
    chk("LIVE so skutočným začiatkom")
    fb = mms[False].fallbacks
    dup = next(b for b in BOOKS if {(b, 20), (b, 21)} <= {k[:2] for k in world.prices})
    world.ids[(dup, 20)] = world.ids.get((dup, 21), "21")
    chk("duplicitné ID (plné párovanie)")
    assert mms[False].fallbacks == fb + 1
    del world.ids[(dup, 20)]
    old = config.MATCH_TIER3
    try:
        config.MATCH_TIER3 = True
        chk("MATCH_TIER3 (plné párovanie)")
    finally:
        config.MATCH_TIER3 = old
    chk("späť na komponenty")
    chk("nezmenené dáta po návrate", expect_hits=True)
    return seen


def _match_fuzz(seed: int, steps: int) -> None:
    world = World(seed)
    mms = {False: MatchMemo(), True: MatchMemo()}
    rng = world.rng
    for step in range(steps):
        r = rng.random()
        live = [e for e in world.events if not e["gone"]]
        b, ev = rng.choice(BOOKS), rng.choice(live)
        key = (b, ev["i"])
        if r < .15:
            world.shift[key] = rng.choice((-60, -20, -10, 10, 20, 90, 600))
        elif r < .30:
            world.names[key] = rng.choice(((ev["away"], ev["home"]), (ev["home"] + " B", ev["away"]),
                                           (ev["home"].upper(), ev["away"]), ("Iny Klub", ev["away"])))
        elif r < .40:
            world.refs[key] = rng.choice((f"sr:{ev['i']}", f"sr:{ev['i'] + 1}"))
        elif r < .50:
            world.add_event()
        elif r < .58:
            ev["gone"] = True
        elif r < .66:
            ev["live"] ^= True
        elif r < .72:
            world.real = not world.real
        elif r < .80:
            world.offline ^= {b}
        elif r < .86:
            world.ids[key] = f"z{step}"
        elif r < .93:
            for k in rng.sample(world.keys(), len(world.prices) // 10):
                world.prices[k] = round(max(1.0, world.prices[k] * math.exp(rng.gauss(0, .05))), 2)
        _mcheck(world, mms, f"párovanie fuzz {seed} krok {step}")


def _match_oracle() -> None:
    """Pokazená pamäť párovania: kontrola proti plnému resolve ju odhalí a vráti plný výsledok."""
    world = World(5)
    src = world.build()
    mm = MatchMemo(check_every=1)
    ref = resolve(src)
    assert resolution_view(mm.resolve(src)) == resolution_view(ref)
    broken = 0
    for _, _, _, (groups, _) in mm.comps.values():
        for k, (founder, joins) in enumerate(groups):
            if joins:
                groups[k] = (founder, joins[1:])                 # podvrhnutá pamäť: chýba člen
                broken += 1
    assert broken, "fixture musí mať spojené skupiny"
    src = world.build()
    got = mm.resolve(src)
    assert mm.mismatches == 1 and resolution_view(got) == resolution_view(resolve(src))
    assert not mm.comps and not mm.adj

    # Chybná spoločná kotva z jednej knihy nesmie vytvoriť neobmedzený graf.
    a = Event("A:1", "basketball", "League", "Alphas", "Betas", T0, refs={"sportradar": "1"})
    b = replace(a, id="B:1", start=T0 + timedelta(minutes=30))
    duplicate = replace(a, id="A:2", home="Gammas", away="Deltas")
    mm = MatchMemo(max_edges=2)
    assert len(mm.resolve([[a], [b]]).confirmed) == 1
    src = [[a, duplicate], [b]]
    assert resolution_view(mm.resolve(src)) == resolution_view(resolve(src))
    assert mm.fallbacks == mm.evictions == 1 and not mm.adj
    for _ in range(2):
        assert len(mm.resolve([[a], [b]]).confirmed) == 1
    assert mm.hits > 0


def _edges() -> None:
    """Protipríklady nezávislej revízie: každý musí dať presne výsledok plného výpočtu."""
    from decimal import Decimal
    from unittest.mock import patch
    from zoneinfo import ZoneInfo

    from . import matcher

    def btts(eid="A:1", expires=None) -> Event:
        a = Event(eid, "soccer", "League", "Alphas", "Betas", T0)
        a.add_quote("btts", "yes", Quote("A", 2.2, expires=expires))
        a.add_quote("btts", "no", Quote("B", 2.2))
        return a

    def same(memo, events, **kw) -> list:
        got = _rows(memo.find_surebets(events, now=NOW, **kw))
        assert got == _rows(arbitrage.find_surebets(events, now=NOW, **kw)), kw
        return got

    # Jediná kniha nestačí, no chýbajúci vek sa počíta aj pri nej. Pridanie druhej nesmie minúť tip.
    solo, memo = btts(), ArbMemo()
    no = solo.markets["btts"].pop("no")
    assert memo.undated([solo], 30, None, None, NOW) == 1
    solo.markets["btts"]["yes"][0] = Quote("A", 2.2, updated=NOW)
    memo.sweep()
    assert memo.undated([solo], 30, None, None, NOW) == 0
    assert not same(memo, [solo], max_age_sec=30)
    memo.sweep()
    assert not memo.sigs
    solo.markets["btts"]["no"] = no
    assert same(memo, [solo])

    # Potvrdenie mení nohu, nie výsledok výpočtu. Expirácia a zmena rodiny ho musia zrušiť.
    a, memo, families = btts(), ArbMemo(), {"A": "A", "B": "B"}
    for offset in (-2, -1):
        for qs in a.markets["btts"].values():
            qs[0] = replace(qs[0], updated=NOW + offset, expires=NOW + 1)
        assert same(memo, [a], family=families.__getitem__, max_age_sec=30)
    assert memo.sig_misses == 1 and memo.hits == 1
    assert not memo.find_surebets([a], family=families.__getitem__, max_age_sec=30, now=NOW + 2)
    assert same(memo, [a], family=families.__getitem__, max_age_sec=30)
    families["B"] = "A"
    assert not same(memo, [a], family=families.__getitem__, max_age_sec=30)

    # prestavaný kurz s rovnakou hodnotou iného typu: Decimal nie je platná cena
    a, memo = btts(), ArbMemo()
    assert same(memo, [a])
    a.markets["btts"]["yes"][0] = replace(a.markets["btts"]["yes"][0], price=Decimal("2.2"))
    assert not same(memo, [a])
    # kurz expirovaný počas klasifikácie: každé hľadanie berie vlastný čas ako plný výpočet
    pgs = [ProvisionalGroup(btts(eid, e), ["ambiguous_event"], [eid, "B:1"])
           for eid, e in (("A:1", None), ("A:2", NOW + .5))]
    with patch("time.time", side_effect=[NOW, NOW + 1]):
        ref = arbitrage.classify_opportunities([], pgs, confirmed_raw=[])
    with patch("time.time", side_effect=[NOW, NOW + 1]):
        got = arbitrage.classify_opportunities([], pgs, confirmed_raw=[], engine=ArbMemo())
    assert len(ref.provisional) == 1 and _rows(got) == _rows(ref)
    # Druhý beh berie len confirmed. Vynechanie cenzu nesmie predĺžiť TTL ani zmeniť vylúčenie.
    quiet, memo = btts("A:3", NOW + .5), ArbMemo()
    for qs in quiet.markets["btts"].values():
        qs[0] = replace(qs[0], updated=NOW)
    for at, excluded in ((NOW, ["c"]), (NOW + .5, ["c"]), (NOW + 1, ["c"]), (NOW, ["a"])):
        args = dict(now=at, max_age_sec=30, exclude=excluded)
        full = arbitrage.classify_opportunities([quiet], pgs, **args)
        fast = arbitrage.classify_opportunities([quiet], engine=memo, count_stale=False, **args)
        assert _rows(fast.confirmed) == _rows(full.confirmed)
        assert bool(fast.confirmed) == (at <= NOW + .5 and "a" not in excluded)
    # vlastná funkcia rodín (mapovanie sa mení), nehashovateľný callable, zmena BOOK_FAMILY za behu
    a, memo, aliases = btts(), ArbMemo(), {}
    assert same(memo, [a], family=lambda b: aliases.get(b, b))
    aliases["B"] = "A"
    assert not same(memo, [a], family=lambda b: aliases.get(b, b))

    class Fam:
        __hash__ = None

        def __call__(self, b):
            return b
    assert same(memo, [a], family=Fam()) and memo.failures == 0
    assert same(memo, [a])
    with patch.dict(arbitrage.BOOK_FAMILY, {"A": "X", "B": "X"}):
        assert not same(memo, [a])
    # neplatná cena s nečitateľnou expiráciou: plný výpočet ju preskočí, pamäť nesmie zlyhať
    a, memo = btts(), ArbMemo()
    a.add_quote("btts", "yes", Quote("C", 1.0, expires="unknown"))
    assert same(memo, [a]) and memo.failures == 0
    for max_age in (None, 0):
        a, memo = btts(), ArbMemo()
        assert memo.undated([a], max_age, None, None, NOW) == 2
        a.markets["btts"]["yes"][0] = replace(a.markets["btts"]["yes"][0], updated=NOW)
        assert memo.undated([a], max_age, None, None, NOW) == 1
    # Chybná signatúra odhalená pri počítaní veku nesmie byť použitá pri hľadaní.
    a, b = btts("A:1"), btts("A:2")
    for ev in (a, b):
        ev.markets["btts"]["no"][0] = replace(ev.markets["btts"]["no"][0], updated=NOW)
    memo = ArbMemo(check_every=2)
    assert memo.undated([a, b], 30, None, None, NOW) == 2
    a.markets["btts"]["yes"][0] = replace(a.markets["btts"]["yes"][0], updated=NOW)
    sigs = memo.signatures([a, b], NOW, 30)
    sigs[0] = sigs[1]
    with patch.object(memo, "signatures", return_value=sigs):
        obs = arbitrage.classify_opportunities([a, b], max_age_sec=30, now=NOW, engine=memo)
    ref = arbitrage.classify_opportunities([a, b], max_age_sec=30, now=NOW)
    assert memo.mismatches == 1 and _rows(obs) == _rows(ref)
    # strop pamäte platí aj pre varianty parametrov a signatúry, nielen kľúče
    memo = ArbMemo(max_entries=10)
    for stake in range(100, 150):
        same(memo, [btts()], total_stake=stake)
        assert memo.size + len(memo.sigs) <= 10
    many = [btts(f"A:{i}") for i in range(50)]
    for i, ev in enumerate(many):
        ev.markets["btts"]["yes"][0] = Quote("A", 2.2 + i / 100)
    same(memo, many)
    assert memo.evictions and not memo.failures and memo.size + len(memo.sigs) <= 10
    # čiary pri obrích kurzoch: pri zhode zisku vyhrá prvá dvojica v poradí trhov ako bez orezania
    e = Event("A:1", "soccer", "League", "Alphas", "Betas", T0)
    for line, o, b, p in ((2, "over", "A", 399999999999999.94), (3, "under", "B", 133333333333333.3),
                          (4, "over", "B", 399999999999999.94), (5, "under", "A", 133333333333333.31)):
        e.add_quote(f"totals_{line}.0", o, Quote(b, p))
    assert arbitrage.find_surebets([e], now=NOW)[0].market == "totals_2.0~totals_3.0"
    # párovanie: posun okamihu cez zmenu času (fold) a zmena FAR_TIME za behu
    t = datetime(2030, 10, 27, 0, 30, tzinfo=timezone.utc)
    local = t.astimezone(ZoneInfo("Europe/Bratislava"))
    a = Event("A:1", "basketball", "League", "Alphas", "Betas", t)
    b = replace(a, id="B:1", start=local)
    mm = MatchMemo()
    assert len(mm.resolve([[a], [b]], v2=False).confirmed) == 1
    src = [[a], [replace(b, start=local.replace(fold=1))]]
    ref = resolve(src, v2=False)
    assert len(ref.confirmed) == 2 and resolution_view(mm.resolve(src, v2=False)) == resolution_view(ref)
    a = Event("A:1", "soccer", "League", "Leotar Trebinje", "Sutjeska", T0)
    src = [[a], [replace(a, id="B:1", home="Leotar", start=T0 + timedelta(minutes=30))]]
    mm = MatchMemo()
    assert len(mm.resolve(src, v2=True).confirmed) == 1
    with patch.object(matcher, "FAR_TIME", timedelta(minutes=25)):
        ref = resolve(src, v2=True)
        assert len(ref.confirmed) == 2 and resolution_view(mm.resolve(src, v2=True)) == resolution_view(ref)


def _unit_lifetime() -> None:
    """Zásah celého zápasu udrží aj nepoužitý variant bez hashovania jeho častí."""
    class Stake(float):
        hashes = 0

        def __hash__(self):
            self.hashes += 1
            return super().__hash__()

    def event(eid, price):
        ev = Event(eid, "soccer", "League", "Alphas", "Betas", T0)
        ev.add_quote("btts", "yes", Quote("A", 2.2))
        ev.add_quote("btts", "no", Quote("B", 2.2))
        ev.add_quote("h2h", "home", Quote("A", price))
        return ev

    memo = ArbMemo()

    def find(events, stake=100.):
        got = memo.find_surebets(events, total_stake=stake, now=NOW)
        ref = arbitrage.find_surebets(events, total_stake=stake, now=NOW)
        assert got == ref and all(x.event is y.event for x, y in zip(got, ref))
        assert all(a.quote is b.quote for x, y in zip(got, ref) for a, b in zip(x.legs, y.legs))
        assert not memo.failures and not memo.mismatches

    a, b, c = event("A:1", 1.8), event("A:2", 1.9), event("A:3", 1.6)
    dormant = Stake(125.)
    find([a, b, c])
    find([a, b, c], dormant)
    memo.sweep()
    dormant.hashes = 0
    find([a, b, c])
    memo.sweep()
    assert dormant.hashes == 0, dormant.hashes

    # Prvý vlastník vypadol. Druhý drží oba varianty spoločného trhu až do zmeny.
    find([b, c])
    memo.sweep()
    find([b])
    memo.sweep()
    hits, misses = memo.unit_hits, memo.unit_misses
    find([event("A:2", 1.7)], dormant)
    assert memo.unit_hits > hits and memo.unit_misses > misses
    memo.sweep()
    # Bez uloženého výsledku zápasu platia len priamo použité časti tohto skenu.
    uncached = replace(a, registry_revision=[])
    find([uncached])
    memo.sweep()
    assert memo.uncached == 1 and memo._unit_val and not memo.memo
    memo.sweep()
    assert not memo._unit_val and not memo.sigs and memo.size == 0

    # Zmenšenie pod štvrtinu špičky zachová živú zdieľanú časť. Potom vynúť strop
    # pri pridaní ďalšieho variantu a over, že po vyprázdnení nezostali odkazy.
    find([event(f"A:{i}", 1.1 + i / 100) for i in range(50)] + [a, b])
    memo.sweep()
    find([a, b])
    memo.sweep()
    assert len(memo.sigs) == 2 and memo.size == len(memo._unit_val) + 2
    memo.max_entries = memo.size + len(memo.memo) + len(memo.sigs)
    find([a], dormant)
    assert memo.evictions == 1 and not memo._unit_val and not memo._unit_gen
    assert not memo.memo and not memo.sigs and memo.size == 0


def _native_signature_edges() -> int:
    """Python fallback signatúr nad skutočným SnapshotMarkets == materializovaná referencia.

    Jeden slot zámerne necháva zmiešané typy updated netriedené pomocným _uniq_sorted; test má pokryť
    signatúru, nie obmedzenia buildára. Compact aj bežné riadky majú rovnakú referenčnú cestu.
    """
    from decimal import Decimal

    from . import incremental as inc
    from .models import SnapshotMarkets

    class FloatSubclass(float):
        pass

    class IntSubclass(int):
        pass

    prices = (2.0, 2, True, Decimal("2.0"), None, "2.0", math.nan, math.inf, -math.inf,
              FloatSubclass(2.0), IntSubclass(2))
    updates = (NOW, NOW - 40, 123, True, Decimal("123"), None, "123", math.nan, math.inf,
               FloatSubclass(NOW), IntSubclass(NOW))
    cases = 0
    for compact in (False, True):
        for deadline in (None, NOW + 5, NOW - 20):
            for end in (NOW + 10, NOW - 10):
                for age in (None, 0, 30):
                    for price in prices:
                        for updated in updates:
                            if compact:
                                data = {"m": [("home", price, 0, "m", "h"), ("away", 2.0, 0, "m", "a")]}
                                meta = ("A", None, "f", "test", "tok")
                            else:
                                data = {"m": [("home", "A", price, None, 0, "f", "th", "tokh"),
                                              ("away", "B", 2.0, None, 0, "f", "ta", "toka")]}
                                meta = None
                            mk = SnapshotMarkets.native(data, deadline, ("r", cases), (end,), (updated,), meta)
                            expected = {m: inc.market_signature(m, outs, NOW, age) for m, outs in mk.items()}
                            got = inc._native_signatures(mk, NOW, age)
                            assert got == expected, (compact, deadline, end, age, price, updated, got, expected)
                            cases += 1
    return cases


def run() -> None:
    _unit_lifetime()
    print("incremental: životnosť zdieľaných častí a variantov OK")
    edge_cases = _native_signature_edges()
    print(f"incremental: SnapshotMarkets signatúry == market_signature ({edge_cases} prípadov) OK")
    world = World(11)
    engines = {False: ArbMemo(), True: ArbMemo()}
    n = _transitions(world, engines)
    assert n > 0, "scenár musí obsahovať surebety, inak porovnanie nič nedokazuje"
    print(f"incremental: pomenované prechody OK (surebety v referencii {n})")
    for seed in (1, 2):
        _fuzz(seed, 25)
    print("incremental: náhodné prechody 2×25 OK")
    _fallback()
    print("incremental: kontrola proti plnému prepočtu a fallback OK")
    seen = _match_transitions()
    assert seen["provisional"] and seen["swapped"] and seen["joined"], f"scenár párovania musí pokryť {seen}"
    print(f"incremental: párovanie po komponentoch == plný resolve ({seen})")
    for seed in (3, 4):
        _match_fuzz(seed, 30)
    print("incremental: párovanie – náhodné prechody 2×30 OK")
    _match_oracle()
    print("incremental: párovanie – kontrola proti plnému resolve a fallback OK")
    _edges()
    print("incremental: protipríklady revízie (čas, typy, rodiny, strop, čiary, fold, FAR_TIME) OK")


if __name__ == "__main__":
    run()
