"""Offline C4 replay harness cielenej revalidácie Synottip (dôkaz, nie automatizácia).

Nahráva zaznamenané odpovede `GetWebStandardEventExt` z `fixtures/` (prematch_ext_3925289,
probe_ext_*) proti zdieľaným kontraktom `ingestion.refresh` (RefreshRequest/RefreshResult,
extract_market_confirmations, fixture_satisfies_fresh_enough). ŽIADNA produkčná cesta, žiadny
nový sieťový klient, žiadna denial trasa ani odblokovanie: simulácia je čisto v pamäti nad
bajtovo reálnymi telami odpovedí.

Rozpočet: harness sám tempo NEPOČÍTA (žiadny druhý regulátor). Konsumuje konečný zoznam časov
slotov (`slots`) – typicky výstup skutočného `tools/bet365-cdp/adaptive-rate.mjs` cez
`tools/bet365-cdp/synottip-replay-slots.mjs` (operátor desired 10 vs interný strop 1 rps,
naučené current 0.6). Jeden zdieľaný rozpočet: každý slot je najviac jedna upstream požiadavka,
rozdelená medzi pozadie (bežné obnovy) a cielenú revalidáciu účtovnou knihou `BudgetLedger` –
ohraničená požičiateľná rezerva (`borrow_max` je strop nesplateného dlhu) a garancia pozadia
(`1 - reserve_share` pri súbežnej práci), splácanie príchodom práce.

Dedup: súbežné požiadavky na rovnaký zápas zdieľajú jednu upstream požiadavku (dedup podľa
`fixture_id` počas letu, nie podľa deadline). Každý čakateľ má vlastné kritériá aj vlastný
deadline a vyhodnotí sa samostatne; potvrdenie platí len zo skutočného pozorovania (capture)
novšieho než začiatok JEHO požiadavky, s presnými trhmi/výbermi, stavmi, TTL a časovými hranicami
(per-request predikát zrkadlí `_verify_proof`/`fixture_satisfies_fresh_enough` aktívnej verify fronty brány).

Úspech znamená „reconfirmed price“ (potvrdený kurz), NIE „verified arb“ – viacnohý prepočet
arbitráže sa tu nevykonáva.

Spustenie:
  node tools/bet365-cdp/synottip-replay-slots.mjs > /tmp/slots.json
  python -m surebet.bookmakers.synottip.revalidation_replay --slots-file /tmp/slots.json
  python -m surebet.bookmakers.synottip.revalidation_replay <scenario.json> [--slots-file slots.json]
  python -m surebet.bookmakers.synottip.tests_revalidation_replay
"""
from __future__ import annotations

import functools
import gzip
import heapq
import json
import math
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping

from ...ingestion.contract import Fixture, OPEN, fixture_problems
from ...ingestion.freshness import PrematchFreshnessPolicy
from ...ingestion.refresh import (RefreshRequest, RefreshResult, STATUS_FRESH_ENOUGH,
                                  STATUS_NOT_FOUND, STATUS_REFRESHED, STATUS_TIMEOUT,
                                  extract_market_confirmations, fixture_satisfies_fresh_enough)
from ..tipos.api import decode, walk
from . import mapping

FIX = Path(__file__).parent / "fixtures"

# Zaznamenané odpovede detailov (fixtures/README.md): názov -> (ľudský šport v ceste, EventID).
# Názvy sú fixné kľúče tohto slovníka (explicitná validácia vo `_capture_spec`): žiadne cesty
# od volajúceho sa neskladajú, číta sa len vnútri FIX.
RECORDED = {
    "prematch_ext_3925289": ("Futbal", 3925289),      # Bodo Glimt - LASK Linz, 194 trhov / 754 kurzov
    "probe_ext_3906268": ("Hokej", 3906268),          # Toronto Marlies - Rochester Americans
    "probe_ext_3966550": ("Futbal", 3966550),         # Deportes Concepcion - Universidad de Chile
    "probe_ext_3990278": ("Basketbal", 3990278),      # SL Benfica B - SC Lusitania
    "probe_ext_3993929": ("Tenis", 3993929),          # Bataljin - Becerra Otarola
}
# Kandidátske TTL podľa zdieľanej politiky unified_300s nad natívnym stropom 360 s (cdp_source.MAX_AGE).
MAX_AGE = PrematchFreshnessPolicy(mode="unified_300s").effective_candidate_max_age(360.0)
_EPS = 1e-9

# poradie spracovania v rovnakom čase: najprv dôkazy, potom požiadavky, sloty, až nakoniec lehoty
_PRIO = {"capture": 0, "verify_capture": 0, "request": 1, "slot": 2, "deadline": 3}


@functools.lru_cache(maxsize=None)
def _record(name: str) -> dict:
    with gzip.open(FIX / f"{name}.json.gz", "rb") as f:
        return json.loads(f.read())


@functools.lru_cache(maxsize=None)
def decode_record(name: str) -> tuple[tuple, dict]:
    """(path, event) jediného zápasu záznamu – reálne protobuf telo, bez siete.
    Natívne `Id` riadku sa overí proti očakávanému EventID záznamu: odpoveď iného zápasu
    sa nikdy nepoužije ako dôkaz požadovaného zápasu."""
    data = decode(_record(name)["response"], "Ext")
    rows = list(walk((data.get("Event") or {}).get("EventTree")))
    if len(rows) != 1:
        raise ValueError(f"{name}: očakávam jeden zápas, je {len(rows)}")
    path, event = rows[0]
    expected = RECORDED[name][1]
    if str(event.get("Id")) != str(expected):
        raise ValueError(f"{name}: natívne Id riadku {event.get('Id')} != očakávané EventID {expected}")
    return path, event


def _stamp(fx: Fixture, at: float) -> Fixture:
    """Per-market `confirmed_at` = čas capture pozorovania, v ktorom trh naozaj je (rovnaký zámer
    ako `cdp_source._stamp`): bez neho by strict dôveryhodnosť padala na fixture fallback."""
    return replace(fx, confirmed_at=at, observed_at=at,
                   markets=tuple(replace(m, confirmed_at=at) for m in fx.markets))


def map_capture(name: str, at: float, *, drop_markets=(), drop_selections=(), price_overrides=None,
                close_fixture=False, suspend_fixture=False, mark_live=False, start=None) -> Fixture:
    """Zmapuje záznam na kontraktový Fixture s per-market časom capture `at`.

    Mutácie sú výslovne označené v scenári (negatívne vetvy): bez nich je obsah bajtovo reálny.
    `close_fixture`/`suspend_fixture` menia stav zápasu, trhov aj výberov; `mark_live` označí zápas
    ako živý (nesmie potvrdiť PREMATCH); `start` prestaví čas výkopu na simulačný čas (test
    „už začatého“ zápasu)."""
    sport, _eid = RECORDED[name]
    path, event = decode_record(name)
    fx = mapping.prematch(sport, path, event, confirmed_at=at, max_age=MAX_AGE, complete=True,
                          observed_at=at)
    fx = _stamp(fx, at)
    if start is not None:
        fx = replace(fx, start=float(start))
    if drop_markets:
        drop = set(str(x) for x in drop_markets)
        fx = replace(fx, markets=tuple(m for m in fx.markets if m.id not in drop), complete=False)
    if drop_selections or price_overrides:
        drops = set(str(x) for x in drop_selections)
        prices = dict(price_overrides or {})
        markets = []
        for m in fx.markets:
            sels = []
            for s in m.selections:
                if s.id in drops:
                    continue
                key = f"{m.id}/{s.id}"
                if key in prices:
                    s = replace(s, price=None if prices[key] is None else float(prices[key]))
                sels.append(s)
            markets.append(replace(m, selections=tuple(sels)))
        fx = replace(fx, markets=tuple(markets))
    if close_fixture or suspend_fixture or mark_live:
        st = "closed" if close_fixture else "suspended"
        fx = replace(fx, status=st, live=bool(mark_live),
                     markets=tuple(replace(m, status=st, selections=tuple(
                         replace(s, status=st, price=None if close_fixture else s.price)
                         for s in m.selections)) for m in fx.markets))
    mutated = any((start is not None, drop_markets, drop_selections, price_overrides,
                   close_fixture, suspend_fixture, mark_live))
    if not mutated:
        # Simulačný čas capture 0.0 je legitímny štart replay; kontraktovú pozitivitu času
        # validujeme na posunutej kópii, obsah záznamu je ten istý.
        probe = fx if at > 0 else replace(fx, confirmed_at=1.0,
                                          markets=tuple(replace(m, confirmed_at=1.0) for m in fx.markets))
        problems = fixture_problems(probe)
        if problems:
            raise ValueError(f"{name}: záznam neprešiel validáciou kontraktu: {problems[:3]}")
    return fx


@dataclass(frozen=True)
class Snapshot:
    """Nemeniteľné pozorovanie zápasu v čase ingestu (dôkaz o pôvode)."""
    fixture: Fixture
    ingested_at: float


class ReplayStore:
    """Minimalistický offline obraz brány: posledné pozorovanie na zápas, TTL expirácia ako v store.

    Zápas, ktorého všetky dôkazy vypršali (`confirmed_at + max_age < now`), sa pri čítaní chová ako
    neexistujúci – rovnako ako reálny OddsStore, kde expirované kurzy nie sú použiteľné."""

    def __init__(self) -> None:
        self._snap: dict[str, Snapshot] = {}

    def ingest(self, fixture: Fixture, at: float) -> None:
        self._snap[fixture.id] = Snapshot(fixture, at)

    def get(self, fixture_id: str, now: float) -> Snapshot | None:
        snap = self._snap.get(fixture_id)
        if snap is None:
            return None
        fx = snap.fixture
        newest = max([fx.confirmed_at] + [m.confirmed_at or fx.confirmed_at for m in fx.markets])
        if newest + fx.max_age < now - _EPS:
            return None
        return snap


class BudgetLedger:
    """Účtovná kniha jedného zdieľaného rozpočtu slotov medzi pozadie a cielenú revalidáciu.

    Model (work-conserving, slot-for-slot dlh len v účtovníctve):
      - `reserve_share` určuje turn vzor revalidácie podľa poradia slotu; doplnok je garancia
        (floor) pozadia – pri práci oboch strán sa turny nikdy neprepisujú;
      - dispatch je vždy work-conserving: slot s aspoň jednou prácou sa NIKDY nepremešká.
        Voľné turny druhej strany si osamelá strana vždy požičia (nevyužitá rezerva ide bežnému
        zberu a naopak) – žiadne zámerné idle pri visiacej práci;
      - dlh sa počíta len pri SÚBEŽNEJ práci: prekročenie podielu jednej strany voči druhej
        narastá v `deficit` a je ohraničené `borrow_max` (účtovný strop, nie brzda dispatchu);
        spláca sa preferenciou veriteľa pri súbežnej práci – hladovanie slabšej strany je tak
        zhora ohraničené bez mrhania kapacity;
      - požičky pri osamelej práci sa do dlhu NEZAPOČÍTAVAJU (sú bezplatné – druhá strana nič
        nemohla využiť); `borrowed` ich len počíta ako dôkaz využitia rezervy;
      - invariant: `abs(deficit) <= borrow_max`, kde `deficit > 0` znamená „revalidácia dlží
        pozadiu“ a `deficit < 0` „pozadie dlží revalidácii“.
    """

    def __init__(self, reserve_share: float = 0.5, borrow_max: int = 4) -> None:
        if not 0.0 < reserve_share < 1.0:
            raise ValueError("reserve_share musí byť v (0, 1)")
        if borrow_max < 1:
            raise ValueError("borrow_max musí byť aspoň 1")
        self.reserve_share = float(reserve_share)
        self.borrow_max = int(borrow_max)
        self.deficit = 0                    # >0: revalidácia dlží pozadiu; <0: pozadie dlží revalidácii
        self.granted = {"revalidation": 0, "background": 0}
        self.borrowed = {"revalidation": 0, "background": 0}   # sloty mimo vlastného turnu (bezplatné pri osamelej práci)
        self.repaid_slots = {"revalidation": 0, "background": 0}   # sloty veriteľa splácaním dlhu pri súbežnej práci
        self.idle = 0                       # sloty bez akejkoľvek práce (jediný prípad neobsadeného slotu)
        self._max_abs_deficit = 0
        self._index = 0                     # poradie slotu (turn vzor)

    def allocate(self, *, refresh_work: bool, background_work: bool) -> str | None:
        """Rozdá jeden slot; work-conserving – nikdy nevráti None, ak existuje práca."""
        index, self._index = self._index, self._index + 1
        frac = (index * self.reserve_share) % 1.0
        turn_reval = frac < self.reserve_share - 1e-12 or frac < 1e-12
        if not refresh_work and not background_work:
            self.idle += 1
            return None
        if refresh_work and not background_work:
            lane = "revalidation"
            if not turn_reval:
                self.borrowed["revalidation"] += 1   # bezplatná požička turnu pozadia (účtovne neutrálna)
        elif background_work and not refresh_work:
            lane = "background"
            if turn_reval:
                self.borrowed["background"] += 1     # bezplatná požička rezervy (účtovne neutrálna)
        elif self.deficit < 0:
            lane = "revalidation"                    # splátka dlhu pozadia: veriteľ má prednosť
            self.deficit += 1
            self.repaid_slots["revalidation"] += 1
        elif self.deficit > 0:
            lane = "background"                      # splátka dlhu revalidácie: veriteľ má prednosť
            self.deficit -= 1
            self.repaid_slots["background"] += 1
        elif turn_reval:
            lane = "revalidation"
        else:
            lane = "background"
        if refresh_work and background_work and self.deficit == 0:
            # účtovný dlh prekročenia podielu len pri súbežnej práci a mimo splátok,
            # ohraničený borrow_max (účtovníctvo, nikdy nie brzda dispatchu)
            if lane == "revalidation" and not turn_reval:
                self.deficit = min(self.borrow_max, self.deficit + 1)
            elif lane == "background" and turn_reval:
                self.deficit = max(-self.borrow_max, self.deficit - 1)
        self._max_abs_deficit = max(self._max_abs_deficit, abs(self.deficit))
        self.granted[lane] += 1
        return lane

    def as_dict(self) -> dict:
        return {"reserve_share": self.reserve_share, "borrow_max": self.borrow_max,
                "deficit": self.deficit, "max_abs_deficit": self._max_abs_deficit,
                "granted": dict(self.granted), "borrowed": dict(self.borrowed),
                "repaid_slots": dict(self.repaid_slots), "idle": self.idle,
                "bounded": self._max_abs_deficit <= self.borrow_max}


@dataclass
class _Waiter:
    req: RefreshRequest
    submitted_at: float
    deadline_at: float
    deduplicated: bool
    result: RefreshResult | None = None
    outcome: str | None = None            # reconfirmed_price | fresh_enough | failed_to_reconfirm


@dataclass
class _Entry:
    """Jeden upstream pokus na zápas zdieľaný čakateľmi (dedup podľa fixture počas letu)."""
    fixture_id: str
    leader_started: float
    state: str = "queued"                 # queued | in_flight | done
    granted_at: float | None = None
    completes_at: float | None = None
    waiters: list[_Waiter] = field(default_factory=list)


def observe(snap: Snapshot | None, req: RefreshRequest, now: float, since: float) -> tuple[bool, str]:
    """Predikát per-request dôkazu aktívnej revalidácie (zrkadlí `cdp_gateway.gateway._verify_proof` a
    koordinátor `fixture_satisfies_fresh_enough`; pasívna pozorovacia vetva brány bola odstránená –
    revalidácia ide výhradne cez generickú verify frontu brány):
    zápas otvorený, nezačatý, nie živý; každý požadovaný trh otvorený, v ponuke, dôveryhodne
    potvrdený vlastným časom v okne `(since, now]`; vek v rámci min(max_confirmed_age, eff TTL);
    presné požadované výbery ponúkané. `since` = začiatok JEHO požiadavky pri force_fresh,
    inak -nekonečno (existujúce pozorovanie)."""
    if snap is None:
        return False, "no_observation"
    fx = snap.fixture
    if not req.requires_new_source_confirmation:
        since = -math.inf
    markets, ok_m, _ok_s = extract_market_confirmations(
        fx, market_ids=req.market_ids, selection_ids=req.selection_ids)
    if fx.live:
        return False, "fixture_live"
    if fx.status != OPEN:
        return False, f"fixture_status:{fx.status}"
    if not (ok_m and bool(markets)):
        return False, "requested_markets_or_selections_missing"
    if fx.start is not None and fx.start <= now:
        return False, "fixture_already_started"
    by_id = {m.id: m for m in fx.markets}
    want_s = set(req.selection_ids)
    offered: set[str] = set()
    present: set[str] = set()
    for mid, info in markets.items():
        m_obj = by_id.get(mid)
        if m_obj is None or m_obj.status != OPEN:
            return False, f"market_status:{m_obj.status if m_obj is not None else 'missing'}"
        at = info["confirmed_at"]
        if not info["confirmation_trusted"] or at is None:
            return False, "untrusted_confirmation"
        if not since < at <= now + _EPS:
            return False, "evidence_predates_request"
        eff_age = m_obj.max_age if m_obj.max_age is not None else fx.max_age
        if now - at > min(req.max_confirmed_age_sec, eff_age):
            return False, "evidence_outside_ttl_or_age_window"
        for s in m_obj.selections:
            if want_s and s.id in want_s:
                present.add(s.id)
            if s.offered and (not want_s or s.id in want_s):
                offered.add(s.id)
        if not want_s and not any(s.offered for s in m_obj.selections):
            return False, "no_offered_selection"
    # Požadovaný výber, ktorý v čerstvom dôkaze vôbec nie je (ID neexistuje) = missing;
    # výber, ktorý v trhu JE, ale nie je ponúkaný (cena stiahnutá/pozastavený) = not_offered.
    if want_s and not want_s <= present:
        return False, "requested_markets_or_selections_missing"
    if want_s and not want_s <= offered:
        return False, "requested_selection_not_offered"
    return True, "reconfirmed"


def _result(req: RefreshRequest, status: str, *, snap: Snapshot | None, started: float, now: float,
            deduplicated: bool, error: str | None) -> RefreshResult:
    ok_status = status in (STATUS_REFRESHED, STATUS_FRESH_ENOUGH)
    markets, ok_m, ok_s = extract_market_confirmations(
        snap.fixture if snap else None, market_ids=req.market_ids, selection_ids=req.selection_ids)
    return RefreshResult(
        request_id=req.request_id, candidate_id=req.candidate_id,
        bookmaker=req.bookmaker, fixture_id=req.fixture_id,
        status=status, source_state="REPLAY",
        deduplicated=deduplicated, elapsed_ms=int(round((now - started) * 1000)),
        fixture_confirmed_at=snap.fixture.confirmed_at if snap else None,
        markets=markets if ok_status else {},
        matched_requested_markets=ok_m, matched_requested_selections=ok_s,
        error=error)


class RevalidationReplay:
    """Deterministická discrete-event simulácia; jediný čas je scenárový (sekundy od štartu replay)."""

    def __init__(self, spec: Mapping[str, Any]) -> None:
        self.spec = dict(spec)
        self.bookmaker = str(self.spec.get("bookmaker") or "Synottip")
        slots = sorted(float(x) for x in self.spec.get("slots") or [])
        if len(set(slots)) != len(slots):
            raise ValueError("slots musia byť jedinečné")
        self.slots = slots
        self.horizon = float(self.spec.get("horizon") or (self.slots[-1] + 30.0 if self.slots else 30.0))
        self.fetch_latency = float(self.spec.get("fetch_latency_sec", 1.5))
        budget = dict(self.spec.get("budget") or {})
        self.ledger = BudgetLedger(reserve_share=float(budget.get("reserve_share", 0.5)),
                                   borrow_max=int(budget.get("borrow_max", 4)))
        self.store = ReplayStore()
        self._entries: dict[str, _Entry] = {}
        self._events: list[tuple[float, int, int, str, Any]] = []   # heap (at, prio, seq, kind, payload)
        self._seq = 0
        self.stats = {"fetches": 0, "bg_captures": 0, "verify_captures": 0}
        self._reports: list[dict] = []
        self._bg_ready: list[dict] = []          # práca pozadia čakajúca na slot
        self._bg_schedule: list[tuple[float, dict]] = []
        self._load()

    # ------------------------------------------------------------------ vstup scenára
    def _push(self, at: float, kind: str, payload: Any) -> None:
        self._seq += 1
        heapq.heappush(self._events, (float(at), _PRIO[kind], self._seq, kind, payload))

    def _capture_spec(self, raw: Mapping[str, Any]) -> dict:
        fx_name = str(raw.get("fixture") or "")
        if fx_name not in RECORDED:
            raise ValueError(f"neznámy záznam {fx_name!r}; dostupné: {sorted(RECORDED)}")
        return {"fixture": fx_name,
                "drop_markets": raw.get("drop_markets") or (),
                "drop_selections": raw.get("drop_selections") or (),
                "price_overrides": raw.get("price_overrides") or {},
                "close_fixture": bool(raw.get("close_fixture")),
                "suspend_fixture": bool(raw.get("suspend_fixture")),
                "mark_live": bool(raw.get("mark_live")),
                "start": raw.get("start")}

    def _ingest_capture(self, spec: dict, at: float) -> Snapshot:
        fx = map_capture(spec["fixture"], at, drop_markets=spec["drop_markets"],
                         drop_selections=spec["drop_selections"], price_overrides=spec["price_overrides"],
                         close_fixture=spec["close_fixture"], suspend_fixture=spec["suspend_fixture"],
                         mark_live=spec["mark_live"], start=spec["start"])
        self.store.ingest(fx, at)
        snap = self.store.get(fx.id, at)
        assert snap is not None
        return snap

    def _verify_spec(self, fixture_name: str) -> dict:
        """Mutácie odpovede cieleného fetchu: explicitné `verify` pre daný záznam, inak reálne telo."""
        for raw in self.spec.get("verify") or []:
            if str(raw.get("fixture") or "") == fixture_name:
                return self._capture_spec(raw)
        return self._capture_spec({"fixture": fixture_name})

    def _load(self) -> None:
        initial = self.spec.get("initial") or ["prematch_ext_3925289"]
        for name in initial:
            spec = self._capture_spec({"fixture": name})
            # čas 0.0 nie je platný kontraktový confirmed_at (> 0): počiatočný stav „už zozbieraný pred
            # replay“ nesie capture tesne pred štartom simulácie, nie vynulovaný dôkaz.
            fx = map_capture(spec["fixture"], 0.001)
            self.store.ingest(fx, 0.001)
        # pozadie: periodické capture zoznamov; čas je pripravenosť práce, slot ju obslúži s latenciou
        for raw in self.spec.get("captures") or []:
            spec = self._capture_spec(raw)
            period = float(raw.get("period_sec") or 0.0)
            times: list[float] = []
            if "at" in raw:
                times.append(float(raw["at"]))
            if period > 0:
                t = times[0] if times else float(raw.get("start", 0.0))
                while t <= self.horizon + self.fetch_latency + 5.0:
                    if t not in times:
                        times.append(t)
                    t += period
            if not times:
                raise ValueError("capture potrebuje 'at' alebo 'period_sec'")
            for t in sorted(times):
                self._bg_schedule.append((t, spec))
        self._bg_schedule.sort(key=lambda x: x[0])
        for raw in self.spec.get("requests") or []:
            fx_name = str(raw.get("fixture") or "")
            if fx_name not in RECORDED:
                raise ValueError(f"neznámy záznam {fx_name!r}")
            _sport, eid = RECORDED[fx_name]
            at = float(raw.get("at", 0.0))
            req = RefreshRequest(
                bookmaker=self.bookmaker, fixture_id=str(eid),
                candidate_id=str(raw["candidate_id"]) if raw.get("candidate_id") else None,
                market_ids=tuple(str(x) for x in raw.get("market_ids") or ()),
                selection_ids=tuple(str(x) for x in raw.get("selection_ids") or ()),
                deadline_ms=int(raw.get("deadline_ms", 4000)),
                max_confirmed_age_sec=float(raw.get("max_confirmed_age_sec", 15.0)),
                force_fresh=bool(raw.get("force_fresh", False)),
                anomaly_reasons=tuple(str(x) for x in raw.get("anomaly_reasons") or ()),
            )
            self._push(at, "request", req)
        for i, slot_at in enumerate(self.slots):
            self._push(slot_at, "slot", i)

    # ------------------------------------------------------------------ hodnotenie
    def _evaluate(self, w: _Waiter, now: float) -> None:
        snap = self.store.get(w.req.fixture_id, now)
        ok, why = observe(snap, w.req, now, w.submitted_at)
        if ok:
            w.result = _result(w.req, STATUS_REFRESHED, snap=snap, started=w.submitted_at, now=now,
                               deduplicated=w.deduplicated, error=None)
            w.outcome = "reconfirmed_price"
        else:
            w.result = _result(w.req, STATUS_NOT_FOUND, snap=snap, started=w.submitted_at, now=now,
                               deduplicated=w.deduplicated, error=why)
            w.outcome = "failed_to_reconfirm"

    def _timeout(self, w: _Waiter, error: str) -> None:
        snap = self.store.get(w.req.fixture_id, w.deadline_at)
        w.result = _result(w.req, STATUS_TIMEOUT, snap=snap, started=w.submitted_at,
                           now=w.deadline_at, deduplicated=w.deduplicated, error=error)
        w.outcome = "failed_to_reconfirm"

    def _submit(self, req: RefreshRequest, at: float) -> None:
        entry = self._entries.get(req.fixture_id)
        deduplicated = entry is not None and entry.state in ("queued", "in_flight")
        snap = self.store.get(req.fixture_id, at)
        fx = snap.fixture if snap else None
        w = _Waiter(req=req, submitted_at=at, deadline_at=at + req.deadline_ms / 1000.0,
                    deduplicated=deduplicated)
        if not deduplicated and fixture_satisfies_fresh_enough(fx, req, at):
            w.result = _result(req, STATUS_FRESH_ENOUGH, snap=snap, started=at, now=at,
                               deduplicated=False, error=None)
            w.outcome = "fresh_enough"
            self._reports.append(self._report(w))
            return
        if entry is None or entry.state == "done":
            entry = _Entry(fixture_id=req.fixture_id, leader_started=at)
            self._entries[req.fixture_id] = entry
        entry.waiters.append(w)
        self._push(w.deadline_at, "deadline", w)

    def _report(self, w: _Waiter) -> dict:
        res = w.result
        assert res is not None
        return {"request_id": res.request_id, "fixture_id": res.fixture_id,
                "candidate_id": res.candidate_id,
                "at": round(w.submitted_at, 3), "deadline_ms": w.req.deadline_ms,
                "force_fresh": w.req.requires_new_source_confirmation,
                "market_ids": list(w.req.market_ids), "selection_ids": list(w.req.selection_ids),
                "status": res.status, "outcome": w.outcome, "deduplicated": res.deduplicated,
                "elapsed_ms": res.elapsed_ms, "error": res.error,
                "fixture_confirmed_at": res.fixture_confirmed_at,
                "matched_markets": res.matched_requested_markets,
                "matched_selections": res.matched_requested_selections,
                "markets": {mid: {"confirmed_at": m.get("confirmed_at"),
                                  "trusted": m.get("confirmation_trusted"),
                                  "status": m.get("status"),
                                  "prices": m.get("prices")}
                            for mid, m in (res.markets or {}).items()}}

    # ------------------------------------------------------------------ beh
    def run(self) -> dict:
        bg_i = 0
        while self._events:
            at, _prio, _seq, kind, payload = heapq.heappop(self._events)
            # materializácia práce pozadia časom
            while bg_i < len(self._bg_schedule) and self._bg_schedule[bg_i][0] <= at + _EPS:
                self._bg_ready.append(self._bg_schedule[bg_i][1])
                bg_i += 1
            if kind == "slot":
                # sloty sa nikdy nezahadzujú podľa horizontu: sú to konečné dôkazy tempa a každý
                # nesie rozpočet; zahodený slot by vymyslel voľnú kapacitu, ktorú upstream nemal.
                refresh_work = any(e.state == "queued" for e in self._entries.values())
                lane = self.ledger.allocate(refresh_work=refresh_work, background_work=bool(self._bg_ready))
                if lane == "revalidation":
                    entry = min((e for e in self._entries.values() if e.state == "queued"),
                                key=lambda e: e.leader_started)
                    entry.state = "in_flight"
                    entry.granted_at = at
                    entry.completes_at = at + self.fetch_latency
                    self.stats["fetches"] += 1
                    name = next(n for n, (_s, eid) in RECORDED.items() if str(eid) == entry.fixture_id)
                    spec = self._verify_spec(name)
                    self._push(entry.completes_at, "verify_capture",
                               dict(spec, at=entry.completes_at, claim=entry.fixture_id))
                elif lane == "background":
                    spec = self._bg_ready.pop(0)
                    self._push(at + self.fetch_latency, "capture",
                               dict(spec, at=at + self.fetch_latency))
                    self.stats["bg_captures"] += 1
            elif kind == "capture":
                spec = dict(payload)
                self._ingest_capture(spec, spec["at"])
            elif kind == "verify_capture":
                spec = dict(payload)
                claim = spec.pop("claim")
                snap = self._ingest_capture(spec, spec["at"])
                self.stats["verify_captures"] += 1
                entry = self._entries.get(claim)
                if entry is not None and entry.state == "in_flight":
                    entry.state = "done"
                    for pos, w in enumerate(entry.waiters):
                        if w.result is None:
                            w.deduplicated = pos > 0
                            self._evaluate(w, spec["at"])
                            self._reports.append(self._report(w))
            elif kind == "request":
                self._submit(payload, at)
            elif kind == "deadline":
                w = payload
                if w.result is None:
                    # individuálna lehota pred dôkazom: zdieľaný fetch beží ďalej pre ostatných
                    self._timeout(w, "deadline_before_proof")
                    self._reports.append(self._report(w))
        # nedokončení čakatelia (konečné sloty): čestný timeout namiesto vymysleného úspechu
        for entry in self._entries.values():
            for w in entry.waiters:
                if w.result is None:
                    self._timeout(w, "slots_exhausted_before_proof")
                    self._reports.append(self._report(w))
        return self.report()

    # ------------------------------------------------------------------ výstup
    def report(self) -> dict:
        prov = dict(self.spec.get("slot_provenance") or {})
        slots = list(self.slots)
        gaps = [round(b - a, 6) for a, b in zip(slots, slots[1:])]
        min_gap = min(gaps) if gaps else None
        hard = prov.get("hard")
        effective_rate = round(1.0 / min_gap, 6) if min_gap else None
        return {
            "schema": "synottip-revalidation-replay/1",
            "kind": "offline replay harness – doklad C4, žiadna produkčná cesta",
            "bookmaker": self.bookmaker,
            "slot_provenance": prov,
            "slots": {"count": len(slots), "first": slots[0] if slots else None,
                      "last": slots[-1] if slots else None, "min_gap_sec": min_gap,
                      "effective_rate_rps": effective_rate,
                      "hard_cap_rps": hard, "learned_current_rps": prov.get("current"),
                      "desired_cap_rps": prov.get("desired"),
                      "desired_never_exceeded": (hard is None or effective_rate is None
                                               or effective_rate <= float(hard) + 1e-6),
                      "no_extra_requests": self.stats["fetches"] + self.stats["bg_captures"] <= len(slots)},
            "budget": self.ledger.as_dict(),
            "stats": dict(self.stats),
            "verdicts": self._verdicts(),
            "requests": sorted(self._reports, key=lambda r: (r["at"], r["request_id"])),
        }

    def _verdicts(self) -> dict:
        out: dict[str, int] = {"reconfirmed_price": 0, "fresh_enough": 0, "failed_to_reconfirm": 0}
        for r in self._reports:
            key = r.get("outcome") or "failed_to_reconfirm"
            out[key] = out.get(key, 0) + 1
        out["total"] = len(self._reports)
        return out


# ---------------------------------------------------------------------- scenáre a CLI

def default_scenario() -> dict:
    """Základný dôkazový scenár: force_fresh revalidácia reálneho zápasu s výslovne reálnym
    trhom a výberom zo záznamu (nie prázdne tably), sloty z výstupu skutočného AdaptiveRate
    (desired 10 / internal hard 1 / learned 0.6)."""
    fx = map_capture("prematch_ext_3925289", 1.0)
    market = fx.markets[0]                        # reálny trh 478806894 „Zápas“ (1X2) s reálnymi kurzami
    return {
        "bookmaker": "Synottip", "horizon": 60.0, "fetch_latency_sec": 1.5,
        "initial": ["prematch_ext_3925289", "probe_ext_3906268", "probe_ext_3993929"],
        "captures": [
            {"fixture": "probe_ext_3906268", "at": 2.0, "period_sec": 6.0},
            {"fixture": "probe_ext_3993929", "at": 3.0, "period_sec": 6.0},
            {"fixture": "prematch_ext_3925289", "at": 4.0, "period_sec": 9.0},
        ],
        "requests": [
            {"at": 0.5, "fixture": "prematch_ext_3925289", "force_fresh": True, "deadline_ms": 8000,
             "market_ids": [market.id], "selection_ids": [s.id for s in market.selections],
             "candidate_id": "cand-demo"},
            {"at": 0.6, "fixture": "prematch_ext_3925289", "force_fresh": True, "deadline_ms": 1200,
             "market_ids": [market.id], "selection_ids": [s.id for s in market.selections],
             "candidate_id": "cand-short"},
        ],
    }


def load_spec(path: str | Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    slots_file = None
    scenario_path = None
    i = 0
    while i < len(args):
        if args[i] == "--slots-file" and i + 1 < len(args):
            slots_file = args[i + 1]
            i += 2
        else:
            scenario_path = args[i]
            i += 1
    if slots_file:
        spec = default_scenario() if scenario_path is None else load_spec(scenario_path)
        slots_doc = json.loads(Path(slots_file).read_text(encoding="utf-8"))
        spec["slots"] = slots_doc["slots"]
        spec["slot_provenance"] = {"generator": "tools/bet365-cdp/synottip-replay-slots.mjs",
                                   "engine": "tools/bet365-cdp/adaptive-rate.mjs "
                                             "(skutočný AdaptiveRate.pace, virtuálne hodiny)",
                                   "desired": slots_doc.get("desired"), "initial": slots_doc.get("initial"),
                                   "hard": slots_doc.get("hard"), "current": slots_doc.get("current")}
    elif scenario_path is not None:
        spec = load_spec(scenario_path)
    else:
        print("použitie: python -m surebet.bookmakers.synottip.revalidation_replay "
              "[scenario.json] [--slots-file slots.json]", file=sys.stderr)
        return 2
    replay = RevalidationReplay(spec)
    print(json.dumps(replay.run(), ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
