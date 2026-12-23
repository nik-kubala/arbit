"""Deterministický offline DES benchmark front zberačov (R38) – Fortuna/Stake, baseline vs candidate.

Merané vstupy (agregované, anonymizované snapshoty z proxmox2; za behu žiadne SSH/sieť):
  load.json     {book: [[seconds_to_start, markets, competition_index[, klass]], ...]}  (/api/tree)
  ops.json      per-book rate/coverage/vek – latencia a RPS sú POVINNÉ merané vstupy
                (predvolené: ops.json vedľa load.json; quality.json vedľa neho = voliteľná validácia)

Reálny kód: PrematchFreshnessPolicy.refresh_target_for/horizon_bucket (freshness.py) určuje interval
obnovy podľa horizontu štartu; candidate_ttl_sec (300 s) je prah expired. Zdroj intervalov:
Fortuna = refresh_target_for (reálny call site legacy surebet/fortuna/prematch.py:1334);
Stake = aproximácia HORIZON_GOALS z tools/bet365-cdp/stake.mjs; bez zisteného multiplikátora,
všetky turnaje modelujeme ako užitočné jednostránkové. Nie je to predikcia produkčnej fronty.

Model (deterministický, bez náhody): počiatočné veky rozložené rovnomerne cez interval jednotky
(steady state; last_collect = -interval * (idx+0.5)/n), nie všetko due v t=0. Jednotka fronty:
Fortuna = fixture so start > 0; Stake = competition (ops.json overdue_unit = "tournaments").
1 request na jednotku, servis = request_latency_ms.p50 z ops.json – konzistentné s meraným vekom
(Fortuna cycle ~91 s vs age p50 43 s; Stake ~41 s vs p50 21 s). Kapacita: spacing 1/R medzi startmi,
R = min(current_rps, hard_max_rps), workers W = max(1, ceil(observed_rps * servis)) – všetko z meraných
ops.json hodnôt, nie ladené na výsledok. Žiadny float token bucket (žiadny zero-delay loop).
--matched true|false sa týka iba Fortuny: bez match statusu v load.json uvádzame oba extrémy
(matched=False dáva unmatched_bg 240 s). Stake evalTour používa pri známom štarte horizont
aj bez prekrytia. Nepoznáme pageYield ani overlap multiplikátor, simulujeme len základný cieľ.

Triedy (relevant): riadok load.json môže mať 4. prvok klass (napr. "relevant"); bez neho sa použije
predpoklad relevant pre všetky detaily; skutočný klasifikátor legacy schedulera je
support-based (BACKGROUND = unsupported_sport/unsupported_markets) a z load.json nevypočítateľný.

Politiky:
  baseline (obe knihy) – due-only, najstaršia splatnosť first, bez leadu
  candidate Fortuna    – eligible už od due - lead (lead = min(5 s, 10 % intervalu)); poradie:
                         splatné pred voľnými, predstih iba pre relevantné
  candidate Stake      – eligible od due - lead (lead = min(5 s, 10 % goal)); poradie: due pred spare,
                         potom due; free worker only

Kľúčová metrika: peak počet overdue jednotiek VRÁTANE in-flight. Plus vek p50/p95 a expired
(vek > candidate_ttl) na scan tickoch (60 s), dosiahnuté rps a demand vs kapacita.
Každá konfigurácia sa spustí 2× a metriky sa porovnajú (assert determinizmu). Pri behu sa vypíše
modelovaná policy mode/targets, deployed release ID z ops.json units a vek snapshotu (varovanie > 1 h).

CLI: python -m surebet.ingestion.tests_r38_sim LOAD.json [OPS.json] [--hours H] [--matched true|false]
(predvolené 5 min, matched=true). Bez argumentov vypíše usage a SKIP – žiadna predvolená /tmp cesta;
explicitne zadaný chýbajúci súbor je ERROR (exit 2), nie SKIP. Nie je súčasť predvolenej testovej sady.
"""
from __future__ import annotations

import heapq
import json
import math
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from .freshness import PrematchFreshnessPolicy, UNIFIED_300S_MODE

SCAN_SEC = 60.0
BOOKS = ("FortunaSK", "Stake")
DEFAULT_HOURS = 5.0 / 60.0          # krátky 5-min benchmark
POLICY = PrematchFreshnessPolicy(mode=UNIFIED_300S_MODE)
TTL = POLICY.candidate_ttl_sec


@dataclass
class Unit:
    idx: int
    comp: int | None
    members: list[int]
    start: float
    klass: str | None = None       # 4. prvok riadku load.json; None = časová heuristika
    interval: float = 0.0
    last_collect: float = 0.0
    due: float = 0.0
    version: int = 0
    in_flight: bool = False
    retired: bool = False
    overdue: bool = False
    worker: int = -1


def _build_units(book, rows):
    """Fixtures so start > 0; Fortuna: jednotka = fixture, Stake: jednotka = competition."""
    fixtures, started = [], 0
    for row in rows:
        if row[0] > 0:
            fixtures.append((float(row[0]), int(row[2]), row[3] if len(row) > 3 else None))
        else:
            started += 1
    units, fixture_unit = [], []
    if book == "Stake":
        groups = {}
        for i, (_s, comp, _k) in enumerate(fixtures):
            groups.setdefault(comp, []).append(i)
        fixture_unit = [0] * len(fixtures)
        for comp in sorted(groups):
            members = groups[comp]
            units.append(Unit(idx=len(units), comp=comp, members=members,
                              start=min(fixtures[i][0] for i in members)))
            for i in members:
                fixture_unit[i] = units[-1].idx
    else:
        for i, (s, _c, klass) in enumerate(fixtures):
            units.append(Unit(idx=i, comp=None, members=[i], start=s, klass=klass))
        fixture_unit = list(range(len(fixtures)))
    return fixtures, units, started, fixture_unit


class Sim:
    """Jeden deterministický beh (kniha × politika × matched)."""

    def __init__(self, book, rows, R, service, W, candidate, hours, matched):
        self.book, self.candidate = book, candidate
        self.matched = matched if book == "FortunaSK" else None
        self.R, self.service, self.W = R, service, W
        self.T = hours * 3600.0
        self.fixtures, self.units, self.started, self.fixture_unit = _build_units(book, rows)
        self.active = [True] * len(self.fixtures)
        self.confirmed = [0.0] * len(self.fixtures)
        self.events, self.seq = [], 0
        self.overdue, self.peak = set(), 0
        self.ages, self.expired, self.collects = [], 0, 0
        self.next_start = 0.0       # spacing 1/R medzi startmi – žiadny float token bucket
        self.wakeup = None
        self.busy = [0.0] * W
        n = len(self.units)
        for u in self.units:        # stagger: počiatočné veky rovnomerne cez interval (steady state)
            u.interval = self._target(u, 0.0)
            u.last_collect = -u.interval * (u.idx + 0.5) / n
            u.due = u.last_collect + u.interval
            u.version += 1
            self._push(u.due, "due", (u.idx, u.version))
            for i in u.members:
                self.confirmed[i] = u.last_collect
        self.demand0 = self._demand(self.matched)
        self.demand0_alt = self._demand(not self.matched) if self.matched is not None else None
        for i, (s, _c, _k) in enumerate(self.fixtures):
            self._push(s, "start", i)
        t = 0.0
        while t <= self.T:
            self._push(t, "scan", None)
            t += SCAN_SEC
        self._wake(0.0)

    def _wake(self, t):
        # Súčasne čaká najviac jeden časovač; dokončenie workerov nesmie
        # znásobiť počet budíkov pre ten istý nasledujúci permit.
        if self.wakeup is None or t < self.wakeup:
            self.wakeup = t
            self._push(t, "wakeup", None)

    def _push(self, t, kind, payload):
        self.seq += 1
        heapq.heappush(self.events, (t, self.seq, kind, payload))

    def _target(self, u, now, matched=None):
        """Interval obnovy z reálnej politiky podľa horizontu štartu."""
        m = self.matched if matched is None else matched
        if self.book == "Stake":
            starts = [self.fixtures[i][0] for i in u.members if self.active[i]]
            if not starts:
                return None
            horizon = min(starts) - now
            return 30 if horizon <= 3600 else 60 if horizon <= 21600 else 120 if horizon <= 86400 else 180
        return POLICY.refresh_target_for(u.start, now, matched=m)

    def _demand(self, matched):
        tot = 0.0
        for u in self.units:
            iv = self._target(u, 0.0, matched)
            if iv:
                tot += 1.0 / iv
        return tot

    def _schedule(self, u, now):
        """Po dokončení collectu: nový interval, due = now + interval, nová verzia due eventu."""
        if u.retired:
            return
        interval = self._target(u, now)
        if interval is None:
            u.retired = True
            return
        u.interval = interval
        u.last_collect = now
        u.due = now + interval
        u.version += 1
        self._push(u.due, "due", (u.idx, u.version))

    def _lead(self, u):
        if not self.candidate or (self.book == "FortunaSK" and u.klass not in (None, "relevant")):
            return 0.0
        return min(5.0, 0.1 * u.interval)

    def _pick(self, t):
        cands = []
        for u in self.units:
            if u.retired or u.in_flight:
                continue
            if self.book != "Stake" and u.start <= t:
                continue
            if u.due - self._lead(u) > t:
                continue
            cands.append(u)
        if not cands:
            return None
        return min(cands, key=lambda u: (u.due, u.idx))

    def _next_wakeup(self, t):
        best = None
        for u in self.units:
            if u.retired or u.in_flight:
                continue
            e = u.due - self._lead(u)
            if e > t and (best is None or e < best):
                best = e
        return best

    def _dispatch(self, t):
        for w in range(self.W):
            if self.busy[w] > t:
                continue
            if self.next_start > t:
                self._wake(self.next_start)
                return
            u = self._pick(t)
            if u is None:
                nxt = self._next_wakeup(t)
                if nxt is not None:
                    self._wake(nxt)
                return
            self.next_start = t + 1.0 / self.R
            u.in_flight, u.worker = True, w
            self.busy[w] = t + self.service
            self.collects += 1
            self._push(t + self.service, "done", u.idx)

    def run(self):
        while self.events:
            t, _s, kind, payload = heapq.heappop(self.events)
            if t > self.T:
                break
            if kind == "due":
                idx, ver = payload
                u = self.units[idx]
                if u.version == ver and not u.retired and not u.overdue:
                    u.overdue = True  # overdue vrátane in-flight (done ho až neskôr odoberie)
                    self.overdue.add(idx)
                    self.peak = max(self.peak, len(self.overdue))
            elif kind == "done":
                u = self.units[payload]
                u.in_flight = False
                self.busy[u.worker] = t
                if u.overdue:
                    u.overdue = False
                    self.overdue.discard(u.idx)
                for i in u.members:
                    if self.active[i]:
                        self.confirmed[i] = t
                self._schedule(u, t)
                self._dispatch(t)
            elif kind == "start":
                i = payload
                self.active[i] = False
                u = self.units[self.fixture_unit[i]]
                if self.book == "Stake":
                    if i in u.members:
                        u.members.remove(i)
                    if not u.members:
                        u.retired = True
                else:
                    u.retired = True
                if u.retired and u.overdue:
                    u.overdue = False
                    self.overdue.discard(u.idx)
            elif kind == "scan":
                for i, (s, _c, _k) in enumerate(self.fixtures):
                    if self.active[i] and s > t:
                        age = t - self.confirmed[i]
                        self.ages.append(age)
                        if age >= TTL:
                            self.expired += 1
            elif t == self.wakeup:
                self.wakeup = None
                self._dispatch(t)
        self.ages.sort()
        n = len(self.ages)
        return {
            "units": len(self.units),
            "fixtures": len(self.fixtures),
            "started_excluded": self.started,
            "matched": self.matched,
            "peak_overdue_incl_inflight": self.peak,
            "age_p50": self.ages[int(0.50 * (n - 1))] if n else 0.0,
            "age_p95": self.ages[int(0.95 * (n - 1))] if n else 0.0,
            "expired_samples": self.expired,
            "age_samples": n,
            "collects": self.collects,
            "rps": self.collects / self.T if self.T else 0.0,
            "demand0_rps": self.demand0,
            "demand0_alt_rps": self.demand0_alt,
        }


def _capacity(ops, book):
    """(R rps, servis s, workers W) výhradne z meraných ops.json hodnôt."""
    rate = ((ops.get("books") or {}).get(book) or {}).get("rate") or {}
    hard = rate.get("hard_max_rps")
    cur = rate.get("current_rps")
    lat = (rate.get("request_latency_ms") or {}).get("p50")
    obs = rate.get("observed_rps")
    if not hard or not cur or lat is None or obs is None:
        raise ValueError(f"ops.json rate pre {book} nemá merané current_rps/hard_max_rps/latency p50/observed_rps")
    R = min(float(cur), float(hard))
    service = float(lat) / 1000.0
    W = max(1, math.ceil(float(obs) * service))
    return R, service, W


def _measured_ref(ops, quality, book):
    b = (ops.get("books") or {}).get(book) or {}
    m, r = b.get("selection") or {}, b.get("rate") or {}
    parts = []
    if m.get("p50") is not None:
        parts.append(f"age p50={m['p50']}s p95={m.get('p95')}s")
    if m.get("newest_at") is not None:
        parts.append(f"newest_at age={time.time() - float(m['newest_at']):.0f}s")
    if r.get("observed_rps") is not None:
        parts.append(f"observed_rps={r['observed_rps']}")
    qb = ((quality or {}).get("books") or {}).get(book) or {}
    if qb.get("peak") is not None:
        parts.append(f"overdue peak={qb['peak']} median={qb.get('overdue_median')} n={qb.get('n')}min")
    return ", ".join(parts) or "n/a"


def benchmark(load_path=None, ops_path=None, hours=DEFAULT_HOURS, matched=True, out=print):
    if load_path is None:
        out("r38_sim: SKIP – žiadny vstup (žiadna predvolená /tmp cesta); "
            "CLI: python -m surebet.ingestion.tests_r38_sim LOAD.json [OPS.json] [--hours H] [--matched true|false]")
        return
    lp = Path(load_path)
    if not lp.exists():
        raise FileNotFoundError(f"r38_sim: explicitne zadaný load.json neexistuje: {lp}")
    op = Path(ops_path) if ops_path else lp.with_name("ops.json")
    if not op.exists():
        raise FileNotFoundError(f"r38_sim: chýba meraný ops.json (latencia/RPS sa neinventujú): {op}")
    load = json.loads(lp.read_text())
    ops = json.loads(op.read_text())
    qp = lp.with_name("quality.json")
    quality = json.loads(qp.read_text()) if qp.exists() else None
    epoch = ops.get("epoch")
    if epoch is not None:
        age = time.time() - float(epoch)
        out(f"snapshot: ops.json epoch age={age:.0f}s"
            + ("  POZOR – snapshot starší ako 1 h, load nemusí zodpovedať produkcii" if age > 3600 else ""))
    out(f"model: freshness mode={POLICY.mode} candidate_ttl={TTL}s "
        f"targets={dict(POLICY.refresh_targets_sec)} FortunaSK.matched={matched}")
    units_meta = ops.get("units") or {}
    if units_meta:
        out("deployed (ops.json units): " + ", ".join(
            f"{k}={v.get('release')}" for k, v in units_meta.items()))
    out(f"r38_sim: load={lp.name} ops={op.name} hours={hours:.4g} books={','.join(BOOKS)} "
        f"(TipsportSK: samostatný test-tipsport-capacity.mjs)")
    for book in BOOKS:
        rows = load.get(book)
        if not rows:
            out(f"{book}: SKIP – nie je v load.json")
            continue
        R, service, W = _capacity(ops, book)
        fixtures, units, started, _fu = _build_units(book, rows)
        buckets = {}
        for s, _c, _k in fixtures:
            b = POLICY.horizon_bucket(s, 0.0)
            buckets[b] = buckets.get(b, 0) + 1
        provided = sum(1 for u in units if u.klass is not None)
        src = ("refresh_target_for (reálny call site legacy fortuna/prematch.py:1334)"
               if book == "FortunaSK" else
               "HORIZON_GOALS aproximácia (stake.mjs)")
        eff = min(R, W / service)
        out(f"{book}: fixtures={len(fixtures)} (started vylúčené={started}) units={len(units)} "
            f"buckets={buckets} classes provided={provided} assumed={len(units) - provided} "
            f"interval_src={src}")
        out(f"  cap R={R:.4g}rps service={service:.4f}s W={W} eff={eff:.4g}rps")
        for kind, candidate in (("baseline", False), ("candidate", True)):
            m1 = Sim(book, rows, R, service, W, candidate, hours, matched).run()
            m2 = Sim(book, rows, R, service, W, candidate, hours, matched).run()
            assert m1 == m2, f"determinizmus: {book}/{kind}/matched={matched} sa líši medzi behmi"
            assert 0 <= m1["peak_overdue_incl_inflight"] <= m1["units"] and m1["collects"] > 0
            scenario = "horizon_only" if m1["matched"] is None else f"matched={m1['matched']}"
            alt = "" if m1["demand0_alt_rps"] is None else f" (alt_matched={m1['demand0_alt_rps']:.4g}rps)"
            out(f"  {kind:9s} {scenario} peak_overdue_incl_inflight={m1['peak_overdue_incl_inflight']} "
                f"age_p50={m1['age_p50']:.1f}s age_p95={m1['age_p95']:.1f}s "
                f"expired={m1['expired_samples']}/{m1['age_samples']} rps={m1['rps']:.4g} "
                f"demand0={m1['demand0_rps']:.4g}rps{alt} "
                f"collects={m1['collects']}")
            if m1["demand0_rps"] > eff:
                out(f"  {kind:9s} POZOR: demand0 {m1['demand0_rps']:.4g} > eff {eff:.4g} rps – "
                    f"fronta rastie, peak overdue je štrukturálny (nie chyba politiky)")
        out(f"  measured (ops/quality): {_measured_ref(ops, quality, book)}")
    out("r38_sim: determinism OK – každá konfigurácia 2×, metriky zhodné")


if __name__ == "__main__":
    args = sys.argv[1:]
    hours = DEFAULT_HOURS
    matched = True
    if "--hours" in args:
        i = args.index("--hours")
        hours = float(args[i + 1])
        args = args[:i] + args[i + 2:]
    if "--matched" in args:
        i = args.index("--matched")
        matched = args[i + 1].lower() not in ("false", "0", "no")
        args = args[:i] + args[i + 2:]
    try:
        benchmark(args[0] if args else None, args[1] if len(args) > 1 else None, hours, matched)
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as e:
        print(f"r38_sim: ERROR {e}")
        sys.exit(2)
