"""Deterministická simulácia plánovača Fortuna PRE-MATCH: skutočný `PrematchEngine` vo virtuálnom čase.

    python -m surebet.fortuna.schedsim --hours 3 --policy baseline,max --out /tmp/fortuna-sim.json

Bez siete a bez vlákien: engine dostane skutočný `FortunaHTTP` s falošnou session a limiter, ktorý iba posúva
virtuálne hodiny (štart požiadavky = max(teraz, ďalší slot), slot += interval). Simulácia volá rovnaké kroky ako
`run_cycle` (`_take_tasks` -> `_execute` -> `_finish`, hranica kola každých `cycle_sec`), takže meria skutočné
rozhodnutia plánovača, nie jeho model.

Svet je syntetický, ale kalibrovaný podľa živého testu 27. 11. 2026 (release 2019b54, večer): ~2 717 PRE-MATCH
zápasov, 40 športov, 516 turnajov, rozdelenie podľa času do štartu odvodené z dopytu 4,77 req/s, ~170 nových
zápasov/h, ~120 štartov/h, ~53 zmien času štartu/h, latencia ~63 ms. Kurzy sa menia Poissonovým procesom, ktorého
rýchlosť závisí od času do štartu (PREDPOKLAD z benchmock, škálovaný `--rate-scale`; pomer pásiem `--rate-ratio`).
Verzia kurzov je v odpovedi, takže simulácia vie, či zobrazený kurz je naozaj zastaraný (nielen starý).
"""
from __future__ import annotations

import argparse
import bisect
import heapq
import dataclasses
import json
import math
import random
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass, field

from .api import FortunaHTTP
from .prematch import OVERVIEW_PATH, SPORTS_PATH, PrematchConfig, PrematchEngine

# pásma času do štartu (hodiny) a počty zápasov v nich pri štarte simulácie. Kalibrácia podľa konca živého testu
# 27. 11. (večer): dopyt detailov 3,89 req/s = n1/120 + n2/300 + n3/900 + n4/3600, p95 veku 2 908 s => ~950 zápasov
# >24 h (prvé snímky idú podľa štartu, vzdialené posledné), medián 766 s => väčšina zápasov je zajtra (6–24 h).
T0 = 1_795_798_457.0           # začiatok simulácie (≈ začiatok živého testu 27. 11.; na hodnote nezáleží)
BASE = "https://sim-fortuna.test"
SOCCER = "ufo:sprt:00"
BANDS = ((0.0, 1.0), (1.0, 6.0), (6.0, 24.0), (24.0, 168.0))
BAND_NAMES = ("<1h", "1-6h", "6-24h", ">24h")
BAND_COUNTS = (120, 360, 1290, 950)
# Hodinový test 19. 11. (VERIFICATION.md): ID stále v pásmach 9/173/653/1 553 z 2 446, vek p50 2 854 s – ťažisko >24 h.
BAND_COUNTS_FAR = (60, 300, 750, 1607)
# PREDPOKLAD (benchmock): pravdepodobnosť zmeny kurzov zápasu za minútu 4 / 1,5 / 0,6 / 0,3 %
BAND_RATES = (0.04 / 60, 0.015 / 60, 0.006 / 60, 0.003 / 60)
_RE_TOURNAMENTS = re.compile(r"^/structure/api/v1_0/sport/([^/]+)/tournaments$")
_RE_MATCHES = re.compile(r"^/structure/api/v1_0/tournament/([^/]+)/matches$")
_RE_DETAIL = re.compile(r"^/markets/api/v1_0/fixture/([^/]+)/markets$")
_RE_CODEBOOK = re.compile(r"^/markets/api/v1_0/codebook/sport/([^/]+)/overview-market-types$")
LEGACY_TIERS = ((1, 120), (6, 300), (24, 900), (None, 3600))
POLICIES = {
    "baseline": {"fit": False, "tiers": LEGACY_TIERS},        # nastavenie servera do 27. 11. (pevné pásma, balanced)
    "fit-legacy": {"fit": True, "tiers": LEGACY_TIERS},       # pôvodný tvar pásiem, mierka podľa rozpočtu
    "current": {},                                             # defaulty PrematchConfig v tomto strome
    "max": {"mode": "max"},                                    # rovnomerný round robin od najstaršieho
    "adaptive": {"adaptive": True},                            # defaulty + adaptívne intervaly (EWMA zmien)
}


def band_of(hours: float) -> int:
    for i, (_lo, hi) in enumerate(BANDS[:-1]):
        if hours < hi:
            return i
    return len(BANDS) - 1


@dataclass
class _Fx:
    fid: str
    tid: str
    sport: str
    start: float
    created: float
    mult: float
    changes: list = field(default_factory=list)   # časy zmien kurzov (vzostupne)
    gone_at: float | None = None                  # zrušený zápas (zmizne zo zoznamu)


class _Resp:
    """Minimálna odpoveď v tvare `requests.Response` (bez streamovania -> PoliteHTTP použije .json())."""
    __slots__ = ("status_code", "_body", "headers")

    def __init__(self, status: int, body=None):
        self.status_code, self._body, self.headers = status, body, {}

    def json(self):
        if isinstance(self._body, (dict, list)):
            return self._body
        raise ValueError("invalid json")


class SimClock:
    def __init__(self, t: float = T0):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t


class World:
    """Syntetická ponuka Fortuny meniaca sa v čase; odpovedá ako offer API."""

    def __init__(self, seed: int, rate_scale: float = 1.0, rate_ratio: tuple | None = None,
                 latency: float = 0.063, horizon: float = 6 * 3600, arrivals_h: float = 170.0,
                 start_changes_h: float = 53.0, cancels_h: float = 5.0, n_scale: float = 1.0,
                 bands: tuple = BAND_COUNTS):
        self.rng = random.Random(seed)
        self.latency = latency
        self.horizon = T0 + horizon
        rates = BAND_RATES if rate_ratio is None else tuple(BAND_RATES[-1] * r for r in rate_ratio)
        self.rates = tuple(r * rate_scale for r in rates)
        self.sports: list[str] = []
        self.tournaments: dict[str, dict] = {}    # tid -> {"sport", "fixtures": set}
        self.fixtures: dict[str, _Fx] = {}
        self.calls: Counter = Counter()
        self.down: tuple[float, float] | None = None   # (od, do) výpadok servera -> 503
        self._seq = 0
        self._events: list[tuple[float, str]] = []
        self._build(n_scale, bands)
        self._plan_events(arrivals_h, start_changes_h, cancels_h)

    # ---------------------------------------------------------------- stavba sveta
    def _build(self, n_scale: float, bands: tuple) -> None:
        rng = self.rng
        self.sports = [SOCCER] + [f"ufo:sprt:{i:02x}" for i in range(1, 40)]
        weights = {SOCCER: 0.5}
        rest = [rng.paretovariate(1.2) for _ in self.sports[1:]]
        for sid, w in zip(self.sports[1:], rest):
            weights[sid] = 0.5 * w / sum(rest)
        counts = {SOCCER: 250}
        others = 516 - 250
        for sid in self.sports[1:]:
            counts[sid] = max(1, round(others * weights[sid] / 0.5))
        for sid in self.sports:
            for k in range(counts[sid]):
                self.tournaments[f"ufo:tour:{sid[-2:]}-{k:03x}"] = {"sport": sid, "fixtures": set(),
                                                                     "w": rng.paretovariate(1.3) * weights[sid]
                                                                     / counts[sid]}
        tids = list(self.tournaments)
        tw = [self.tournaments[t]["w"] for t in tids]
        for band, n in zip(BANDS, bands):
            for _ in range(round(n * n_scale)):
                tid = rng.choices(tids, tw)[0]
                start = T0 + rng.uniform(band[0], band[1]) * 3600
                self._add(tid, start, T0)
        self._tids, self._tw = tids, tw

    def _add(self, tid: str, start: float, now: float) -> _Fx:
        self._seq += 1
        fx = _Fx(f"ufo:mtch:sim-{self._seq:05d}", tid, self.tournaments[tid]["sport"], start, now,
                 math.exp(self.rng.uniform(math.log(0.25), math.log(4.0))))
        self._gen_changes(fx, now)
        self.fixtures[fx.fid] = fx
        self.tournaments[tid]["fixtures"].add(fx.fid)
        return fx

    def _rate(self, fx: _Fx, t: float) -> tuple[float, float]:
        """(rýchlosť zmien, kedy sa pásmo zmení)."""
        # Na hranici pásma (t = predchádzajúci okraj, aj s chybou zaokrúhlenia) platí už bližšie pásmo; inak by
        # okraj vyšiel == t a zápas by si do štartu nechal rýchlosť vzdialeného pásma.
        b = band_of((fx.start - t) / 3600.0 - 1e-6)
        return self.rates[b] * fx.mult, fx.start - BANDS[b][0] * 3600.0

    def _gen_changes(self, fx: _Fx, since: float) -> None:
        """Poissonove zmeny od `since` do štartu (alebo horizontu); staršie zmeny ostávajú."""
        del fx.changes[bisect.bisect_right(fx.changes, since):]
        t, end = since, min(fx.start, self.horizon)
        while t < end:
            rate, edge = self._rate(fx, t)
            edge = min(edge, end)
            if edge <= t:
                edge = end
            dt = self.rng.expovariate(rate) if rate > 0 else math.inf
            if t + dt < edge:
                t += dt
                fx.changes.append(t)
            else:
                t = edge

    def _plan_events(self, arrivals_h: float, start_changes_h: float, cancels_h: float) -> None:
        rng = self.rng
        for kind, per_h in (("arrival", arrivals_h), ("shift", start_changes_h), ("cancel", cancels_h)):
            t = T0
            while per_h > 0:
                t += rng.expovariate(per_h / 3600.0)
                if t >= self.horizon:
                    break
                self._events.append((t, kind))
        self._events.sort()
        self._ev_pos = 0

    def advance(self, now: float) -> None:
        """Udalosti katalógu do času `now` (nové zápasy, posun štartu, zrušenie)."""
        rng = self.rng
        while self._ev_pos < len(self._events) and self._events[self._ev_pos][0] <= now:
            t, kind = self._events[self._ev_pos]
            self._ev_pos += 1
            if kind == "arrival":
                tid = rng.choices(self._tids, self._tw)[0]
                hours = rng.uniform(6, 24) if rng.random() < 0.15 else rng.uniform(24, 168)
                self._add(tid, t + hours * 3600, t)
                continue
            fx = self._pick(t)
            if fx is None:
                continue
            if kind == "shift":
                fx.start = max(t + 600, fx.start + rng.uniform(-2, 2) * 3600)
                self._gen_changes(fx, t)
            else:
                fx.gone_at = t

    def _pick(self, t: float) -> _Fx | None:
        for _ in range(20):
            fx = self.fixtures[f"ufo:mtch:sim-{self.rng.randint(1, self._seq):05d}"]
            if self.visible(fx, t):
                return fx
        return None

    @staticmethod
    def visible(fx: _Fx, t: float) -> bool:
        return t < fx.start and (fx.gone_at is None or t < fx.gone_at)

    def version(self, fid: str, t: float) -> int:
        return bisect.bisect_right(self.fixtures[fid].changes, t)

    # ---------------------------------------------------------------- odpovede
    def _visible_in(self, tid: str, t: float) -> list[_Fx]:
        return [fx for fid in sorted(self.tournaments[tid]["fixtures"])
                if self.visible(fx := self.fixtures[fid], t)]

    def _fixture_row(self, fx: _Fx) -> dict:
        return {"id": fx.fid, "sportId": fx.sport, "categoryId": "ufo:ctgr:sim", "tournamentId": fx.tid,
                "kind": "PREMATCH", "name": f"{fx.fid} A - {fx.fid} B",
                "participants": [{"id": None, "name": f"{fx.fid} A", "type": "HOME"},
                                 {"id": None, "name": f"{fx.fid} B", "type": "AWAY"}],
                "startDatetime": int(fx.start * 1000), "status": "ACTIVE", "hasMarkets": True,
                "totalMarketCount": 4, "features": [], "marketTypeIds": [], "sportradarIds": []}

    def _detail(self, fx: _Fx, t: float) -> list:
        v = self.version(fx.fid, t)
        out = []
        for k in range(4):
            mid = f"{fx.fid}-m{k}"
            rows = [{"id": f"{mid}-{j}", "marketId": mid, "name": str(j), "displayType": "OPEN",
                     "odds": round(1.2 + ((v * 37 + k * 13 + j * 7) % 300) / 100.0, 2),
                     "order": {"rowOrder": j, "columnOrder": 0}} for j in range(3)]
            out.append({"id": mid, "fixtureId": fx.fid, "marketTypeId": f"ufo:mtyp:sim-{k}", "name": f"Trh {k}",
                        "kind": "PREMATCH", "variant": "STANDARD", "order": k, "overview": k == 0,
                        "outcomes": rows})
        return out

    def respond(self, path: str, params: dict, t: float) -> _Resp:
        if self.down is not None and self.down[0] <= t < self.down[1]:
            self.calls["down"] += 1
            return _Resp(503)
        if path == SPORTS_PATH:
            self.calls["sports"] += 1
            counts = Counter(self.tournaments[fx.tid]["sport"] for fx in self.fixtures.values()
                             if self.visible(fx, t))
            return _Resp(200, [{"id": sid, "name": sid, "fixturesCount": counts[sid], "features": ["MATCHES"]}
                               for sid in self.sports])
        m = _RE_TOURNAMENTS.match(path)
        if m:
            self.calls["tournaments"] += 1
            sid = m.group(1)
            rows = []
            for tid, tour in self.tournaments.items():
                if tour["sport"] != sid:
                    continue
                n = sum(1 for fid in tour["fixtures"] if self.visible(self.fixtures[fid], t))
                if n:
                    rows.append({"id": tid, "sportId": sid, "categoryId": None, "name": tid,
                                 "fixturesCount": n, "features": ["MATCHES"], "seoName": tid[-6:]})
            return _Resp(200, {"sport": {"id": sid, "fixturesCount": sum(r["fixturesCount"] for r in rows)},
                               "categories": [], "tournaments": rows})
        m = _RE_MATCHES.match(path)
        if m:
            self.calls["matches"] += 1
            tid = m.group(1)
            fxs = self._visible_in(tid, t) if tid in self.tournaments else []
            if not fxs:
                return _Resp(404)
            return _Resp(200, {"tournament": {"id": tid, "sportId": self.tournaments[tid]["sport"], "name": tid,
                                              "fixturesCount": len(fxs), "features": ["MATCHES"]},
                               "fixtures": [self._fixture_row(fx) for fx in fxs]})
        m = _RE_DETAIL.match(path)
        if m:
            self.calls["detail"] += 1
            fx = self.fixtures.get(m.group(1))
            if fx is None or not self.visible(fx, t):
                return _Resp(404)
            return _Resp(200, self._detail(fx, t))
        if path == OVERVIEW_PATH:
            self.calls["overview"] += 1
            ids = [x for x in str(params.get("fixtureIds") or "").split(",") if x]
            wanted = {x for x in str(params.get("marketTypeIds") or "").split(",") if x}
            data = {}
            for fid in ids:
                fx = self.fixtures.get(fid)
                if fx is not None and self.visible(fx, t):
                    data[fid] = [m for m in self._detail(fx, t) if not wanted or m["marketTypeId"] in wanted]
            return _Resp(200, data)
        m = _RE_CODEBOOK.match(path)
        if m:
            self.calls["codebook"] += 1
            if m.group(1) not in self.sports:
                return _Resp(404)
            return _Resp(200, [{"marketTypeId": f"ufo:mtyp:sim-{k}", "marketTypeName": f"Trh {k}", "order": k}
                               for k in range(4)])
        self.calls["other"] += 1
        return _Resp(404)


class SimSession:
    """`requests.Session` pre FortunaHTTP: odpoveď podľa stavu sveta v čase štartu, hodiny posunie o latenciu."""

    def __init__(self, world: World, clock: SimClock):
        self.world, self.clock = world, clock
        self.headers: dict = {}

    def get(self, url: str, params=None, timeout=None, stream=False, **_kw) -> _Resp:
        t = self.clock.t
        resp = self.world.respond(url[len(BASE):], dict(params or {}), t)
        self.clock.t = t + self.world.latency
        return resp


class _Done:
    __slots__ = ("_value",)

    def __init__(self, value):
        self._value = value

    def result(self):
        return self._value


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    data = sorted(values)
    k = (len(data) - 1) * q / 100.0
    lo, hi = math.floor(k), math.ceil(k)
    return round(data[lo] + (data[hi] - data[lo]) * (k - lo), 1)


def simulate(policy: str, hours: float = 3.0, seed: int = 1, rate_scale: float = 1.0,
             rate_ratio: tuple | None = None, min_interval: float = 0.25, workers: int = 2,
             cycle_sec: float = 120.0, sample_sec: float = 30.0, outage: tuple | None = None,
             config: dict | None = None, n_scale: float = 1.0, bands: tuple = BAND_COUNTS) -> dict:
    """Jeden beh: vráti metriky pokrytia, čerstvosti a požiadaviek. `outage` = (od s, trvanie s) výpadku 503."""
    random.seed(seed)                       # jitter pauz v transporte (http.py) používa globálny `random`
    world = World(seed, rate_scale=rate_scale, rate_ratio=rate_ratio, horizon=hours * 3600 + 600,
                  n_scale=n_scale, bands=bands)
    if outage:
        world.down = (T0 + outage[0], T0 + outage[0] + outage[1])
    clock = SimClock()
    limiter = [T0]

    def rate_wait(_key: str, interval: float) -> None:
        clock.t = max(clock.t, limiter[0])
        limiter[0] = clock.t + interval

    http = FortunaHTTP(BASE, min_interval=min_interval, session=SimSession(world, clock), clock=clock,
                       rate_wait=rate_wait, max_in_flight=workers)
    known = {f.name for f in dataclasses.fields(PrematchConfig)}   # starší strom (pred `fit`) kľúč ignoruje
    cfg = PrematchConfig(workers=workers, **{k: v for k, v in {**POLICIES.get(policy, {}), **(config or {})}.items()
                                             if k in known})
    eng = PrematchEngine(http, cfg, clock=clock)
    end = T0 + hours * 3600
    report = {"markets": {"units": 0, "fixtures": 0, "applied": 0, "failed": 0, "skipped_outdated": 0},
              "structure": Counter(), "batching_mismatches": 0, "stopped": None, "paused": False}
    running: list = []
    seq = 0
    now = T0
    next_cycle = T0
    next_sample = T0 + sample_sec
    eng._first_run_at = T0
    # metriky
    last_detail: dict[str, float] = {}             # fid -> detail_at posledného úspešného detailu
    last_version: dict[str, int] = {}
    intervals: dict[str, list] = {b: [] for b in BAND_NAMES}
    details = useful = 0
    samples: list[dict] = []
    first_cover: float | None = None
    passes: list[float] = []                       # časy dokončenia úplných prechodov detailov
    pass_mark: float | None = None
    wall0 = time.process_time()

    def note_detail(fid: str) -> None:
        nonlocal details, useful
        st = eng._fixtures.get(fid)
        if st is None or st.detail_at is None or last_detail.get(fid) == st.detail_at:
            return
        details += 1
        v = world.version(fid, st.detail_started_at)
        if fid in last_version and v != last_version[fid]:
            useful += 1
        prev = last_detail.get(fid)
        if prev is not None:
            fx = world.fixtures[fid]
            intervals[BAND_NAMES[band_of((fx.start - st.detail_at) / 3600.0)]].append(st.detail_at - prev)
        last_detail[fid], last_version[fid] = st.detail_at, v

    def sample(t: float) -> None:
        nonlocal first_cover, pass_mark
        ages = {b: [] for b in BAND_NAMES}
        stale = Counter()
        weight_stale = weight = 0.0
        unusable = uncovered = eligible = 0
        oldest_gap = 0.0
        mark = T0 if pass_mark is None else pass_mark
        fresh = T0 if first_cover is None else mark  # prvé pokrytie: stačí akýkoľvek detail, aj spred posunu `mark`
        pending = cohort = 0                       # ponuka sveta pri `mark` (cohort) a z nej ešte bez detailu od `fresh`
        # Meria sa voči celej ponuke sveta, nie len zápasom, ktoré planner už pozná (neobjavené = nepokryté).
        ov_ages = {b: [] for b in BAND_NAMES}         # vek hlavných trhov z overview kanála (st.overview_at)
        mm_ages = {b: [] for b in BAND_NAMES}         # vek hlavných trhov z ľubovoľného kanála (detail ich nesie tiež)
        for fid, fx in world.fixtures.items():
            if not world.visible(fx, t):
                continue
            st = eng._fixtures.get(fid)
            if st is not None and st.overview_at is not None:
                ov_ages[BAND_NAMES[band_of((fx.start - t) / 3600.0)]].append(t - st.overview_at)
            if st is not None and (st.detail_at is not None or st.overview_at is not None):
                mm_ages[BAND_NAMES[band_of((fx.start - t) / 3600.0)]].append(
                    t - max(st.detail_at or 0.0, st.overview_at or 0.0))
            eligible += 1
            done = st is not None and st.detail_at is not None
            if fx.created <= mark:
                cohort += 1
                pending += not done or st.detail_at < fresh
            band = BAND_NAMES[band_of((fx.start - t) / 3600.0)]
            if not done:
                uncovered += 1
                oldest_gap = max(oldest_gap, t - max(fx.created, T0))
                continue
            age = t - st.detail_at
            ages[band].append(age)
            oldest_gap = max(oldest_gap, age)
            is_stale = world.version(fid, t) > world.version(fid, st.detail_started_at)
            stale[band] += is_stale
            rate, _edge = world._rate(fx, t)
            weight += rate
            weight_stale += rate * is_stale
            max_age = 2.0 * max(60.0, eng.refresh_interval(st.fixture, t, "detail", hot=False))
            unusable += age > max_age
        all_ages = [a for v in ages.values() for a in v]
        # Prechod = celá ponuka existujúca na jeho začiatku (neprázdna) má detail novší ako začiatok; príchody počas
        # prechodu patria do ďalšieho (inak by pri ~170 príchodoch/h úplné pokrytie nenastalo nikdy).
        if not cohort:
            pass_mark = t                          # prázdna ponuka: prechod začne až s prvými zápasmi
        elif not pending:
            if first_cover is None:
                first_cover = t
            else:
                passes.append(t)
            pass_mark = t
        samples.append({
            "t": round(t - T0, 1), "eligible": eligible, "uncovered": uncovered,
            "age_p50": _pct(all_ages, 50), "age_p95": _pct(all_ages, 95),
            "age_max": round(max(all_ages), 1) if all_ages else None,
            "stale_pct": round(100.0 * sum(stale.values()) / max(1, len(all_ages)), 2),
            "stale_weighted_pct": round(100.0 * weight_stale / weight, 2) if weight else None,
            "unusable": unusable, "oldest_gap": round(oldest_gap, 1),
            "bands": {b: {"n": len(v), "age_p50": _pct(v, 50), "age_p95": _pct(v, 95),
                          "stale_pct": round(100.0 * stale[b] / len(v), 2) if v else None,
                          "ov_age_p50": _pct(ov_ages[b], 50), "ov_age_p95": _pct(ov_ages[b], 95),
                          "ov_n": len(ov_ages[b]),
                          "mm_age_p50": _pct(mm_ages[b], 50), "mm_age_p95": _pct(mm_ages[b], 95)}
                      for b, v in ages.items()},
        })

    while now < end:
        world.advance(now)
        if now >= next_cycle:                      # hranica `run_cycle` (adaptér volá kolá po cycle_sec)
            eng._cycle_no += 1
            eng._cycle_seen = set()
            eng._rank_dirty = True
            eng.status(now)
            next_cycle += cycle_sec
        free = workers - len(running)
        if free > 0 and not http.paused():
            for task in eng._take_tasks(now, free, until_idle=False):
                clock.t = now
                result = eng._execute(task)
                seq += 1
                heapq.heappush(running, (max(clock.t, now), seq, task, result))
            clock.t = now
        step = min(running[0][0] if running else now + 1.0, now + 1.0, next_sample, next_cycle, end)
        now = max(step, now + 1e-6)
        while running and running[0][0] <= now:
            fin, _s, task, result = heapq.heappop(running)
            clock.t = fin
            eng._finish(task, _Done(result), report)
            for fid in task.fixtures:
                note_detail(fid)
        clock.t = now
        if now >= next_sample:
            sample(now)
            next_sample += sample_sec
    status = eng.status(now)
    gaps = list(intervals.values())
    every = [x for v in gaps for x in v]
    calls = dict(world.calls)
    total = sum(calls.values())                    # aj 503 počas výpadku: minuli slot limitera
    structure = sum(calls.get(k, 0) for k in ("sports", "tournaments", "matches"))
    tail = [s for s in samples if s["t"] >= (hours * 3600) - 3600]   # posledná hodina = ustálený stav
    return {
        "policy": policy, "config": {k: (list(v) if isinstance(v, tuple) else v)
                                     for k, v in {**POLICIES.get(policy, {}), **(config or {})}.items()},
        "hours": hours, "seed": seed, "rate_scale": rate_scale,
        "rate_ratio": list(rate_ratio) if rate_ratio else None, "outage": outage, "bands": list(bands),
        "requests": {"total": total, "per_sec": round(total / (hours * 3600), 3), "by_kind": calls,
                     "structure_share": round(structure / max(1, total), 3),
                     "details_applied": details, "useful_details": useful,
                     "useful_per_detail": round(useful / max(1, details), 3)},
        "coverage": {"first_full_detail_sec": round(first_cover - T0, 1) if first_cover else None,
                     "engine_first_complete_sec": status["coverage"]["first_complete_sec"],
                     "passes_sec": [round(p - T0, 1) for p in passes],
                     "pass_lengths_sec": [round(b - a, 1) for a, b in zip(
                         [first_cover] + passes[:-1], passes)] if first_cover else [],
                     "final_eligible": status["coverage"]["eligible"],
                     "final_covered": status["coverage"]["covered"]},
        "refresh_interval_sec": {b: {"n": len(v), "p50": _pct(v, 50), "p95": _pct(v, 95),
                                     "max": round(max(v), 1) if v else None} for b, v in intervals.items()},
        "refresh_interval_all": {"p50": _pct(every, 50), "p95": _pct(every, 95),
                                 "max": round(max(every), 1) if every else None},
        "steady": _steady(tail),
        "final": samples[-1] if samples else None,
        "engine": {"demand_rps": status["schedule"]["demand_rps"], "overloaded": status["schedule"]["overloaded"],
                   "overdue": status["fixtures"]["overdue"], "lateness": status["freshness"]["lateness"]},
        "cpu_sec": round(time.process_time() - wall0, 1),
        "timeline": [{k: s[k] for k in ("t", "eligible", "uncovered", "age_p50", "age_p95", "age_max",
                                        "stale_pct", "unusable")} for s in samples[::10]],
    }


def _steady(tail: list[dict]) -> dict:
    """Priemer metrík vzoriek ustáleného stavu (posledná hodina)."""
    if not tail:
        return {}

    def avg(key, rows=tail):
        vals = [r[key] for r in rows if r.get(key) is not None]
        return round(sum(vals) / len(vals), 1) if vals else None

    bands = {}
    for b in BAND_NAMES:
        rows = [s["bands"][b] for s in tail]
        bands[b] = {k: avg(k, rows) for k in ("n", "age_p50", "age_p95", "stale_pct", "ov_age_p50", "ov_age_p95", "ov_n", "mm_age_p50", "mm_age_p95")}
    return {"age_p50": avg("age_p50"), "age_p95": avg("age_p95"), "age_max": avg("age_max"),
            "stale_pct": avg("stale_pct"), "stale_weighted_pct": avg("stale_weighted_pct"),
            "unusable": avg("unusable"), "oldest_gap": max(s["oldest_gap"] for s in tail), "bands": bands}


def _row(r: dict) -> str:
    s, rq, cv = r["steady"], r["requests"], r["coverage"]
    b = s.get("bands", {})
    return (f"{r['policy']:<14} req/s {rq['per_sec']:.2f} str {rq['structure_share']:.2f} "
            f"full {cv['first_full_detail_sec']} pass {cv['pass_lengths_sec'][:3]} | age p50/p95/max "
            f"{s.get('age_p50')}/{s.get('age_p95')}/{s.get('age_max')} stale {s.get('stale_pct')}% "
            f"w {s.get('stale_weighted_pct')}% unusable {s.get('unusable')} | <1h {b.get('<1h', {}).get('age_p95')} "
            f"1-6h {b.get('1-6h', {}).get('age_p95')} 6-24h {b.get('6-24h', {}).get('age_p95')} "
            f">24h {b.get('>24h', {}).get('age_p95')} | useful/detail {rq['useful_per_detail']} cpu {r['cpu_sec']}s")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--hours", type=float, default=3.0)
    ap.add_argument("--policy", default="baseline", help="čiarkou oddelené: " + ",".join(POLICIES))
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--rate-scale", type=float, default=1.0)
    ap.add_argument("--rate-ratio", default="", help="pomer rýchlostí zmien pásiem <1h,1-6h,6-24h,>24h (napr. 13,5,2,1)")
    ap.add_argument("--outage", default="", help="výpadok 503: od_s,trvanie_s")
    ap.add_argument("--config", default="", help="JSON s ďalšími poľami PrematchConfig")
    ap.add_argument("--n-scale", type=float, default=1.0, help="násobok počtu zápasov")
    ap.add_argument("--bands", default="", help="počty zápasov v pásmach <1h,1-6h,6-24h,>24h alebo 'far' (19. 11.)")
    ap.add_argument("--out", default="")
    args = ap.parse_args(argv)
    ratio = tuple(float(x) for x in args.rate_ratio.split(",")) if args.rate_ratio else None
    outage = tuple(float(x) for x in args.outage.split(",")) if args.outage else None
    bands = (BAND_COUNTS_FAR if args.bands == "far" else
             tuple(int(x) for x in args.bands.split(",")) if args.bands else BAND_COUNTS)
    extra = json.loads(args.config) if args.config else None
    if extra:
        for k, v in list(extra.items()):
            if isinstance(v, list):
                extra[k] = tuple(tuple(x) if isinstance(x, list) else x for x in v)
    results = []
    for policy in args.policy.split(","):
        r = simulate(policy, hours=args.hours, seed=args.seed, rate_scale=args.rate_scale, rate_ratio=ratio,
                     outage=outage, config=extra, n_scale=args.n_scale, bands=bands)
        results.append(r)
        print(_row(r), flush=True)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(results, fh, ensure_ascii=False, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
