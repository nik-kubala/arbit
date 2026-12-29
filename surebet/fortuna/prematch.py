"""PRE-MATCH engine Fortuny: dynamické objavovanie štruktúry a priebežná obnova kurzov.

Surová vrstva: engine nič nenormalizuje, drží celé Fixture/Market/Outcome a integrátorovi
vydáva nemenné FixtureView snímky (všetky trhy vrátane nepodporovaných a suspendovaných).

Plánovanie (jedna fronta úloh nad perzistentným poolom `workers` vlákien):
- posuvné okno: nová úloha sa odošle hneď, ako sa uvoľní miesto (žiadna bariéra dávky),
- rozpracovaný šport/turnaj/zápas sa neodošle druhýkrát (deduplikácia v plánovači),
- samostatný plán objavovania a obnovy. Prvé snímky predbiehajú bežné obnovy; pozadie využíva voľné
  miesta, po prekročení termínu ide najstarší splatný detail pred obnovy aj prvé snímky,
- `fit`: pásma detailu sú tvar, nie pevné čísla – násobia sa tak, aby plán obnovy zaplnil rozpočet pruhu
  (kapacita − odhad štruktúry − ostatné kanály); dopyt teda trvalo neprekračuje kapacitu ani ju nenecháva ležať,
- `unified_300s` s `fit`: až po katalógu môže voľné miesto vziať detail od polovice intervalu
  (najskôr po 60 s) alebo pozadie po `unmatched_bg`, podľa času, odkedy čakajú,
- dva kanály trhov na zápas: detail (všetky trhy, `tiers`) a dávkové overview (hlavné trhy, `overview_tiers`);
  každý má vlastný čas snímky a Market.received_at nesie čas odpovede, ktorá trh priniesla,
- po plánovanom štarte sa overí nadradený zoznam; stav LIVE sa z času neodvodzuje.

Zásady:
- zlyhaná požiadavka NIKDY nemaže dáta ani neposúva časy (staré trhy si držia staré received_at),
- 404 matches vyprázdni danú vetvu; pri kladnom počte od rodiča zostáva pokrytie neúplné,
- trhy per zápas sa publikujú výmenou celej tuple, nikdy sa nemutujú na mieste,
- stará odpoveď (menší Result.started_at) nikdy neprepíše novšiu množinu trhov.
"""
from __future__ import annotations

import contextlib
import logging
import math
import threading
import time
from collections import Counter, deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from typing import Callable, Iterable

from ..ingestion.freshness import PrematchFreshnessPolicy, UNIFIED_300S_MODE
from ..ingestion.overlap import OverlapEntry, PROVENANCE_VERIFIED
from ..ingestion.refresh import CollectionObservation
from ..ingestion.transport.http import PaidResponse, Result, percentiles
from .api import FortunaHTTP
from .model import REST, Fixture, Market, Sport, Tournament, is_srl_fixture, is_srl_tournament
from .parse import Issues, parse_fixture, parse_markets, parse_sport, parse_tournament

log = logging.getLogger(__name__)

SPORTS_PATH = "/structure/api/v1_0/sports"
TOURNAMENTS_PATH = "/structure/api/v1_0/sport/{sid}/tournaments"
MATCHES_PATH = "/structure/api/v1_0/tournament/{tid}/matches"
OUTRIGHTS_PATH = "/structure/api/v1_0/tournament/{tid}/outrights"
RACES_PATH = "/structure/api/v1_0/sport/{sid}/races"
TOURNAMENT_BRANCHES = {"matches": MATCHES_PATH, "outrights": OUTRIGHTS_PATH}
DETAIL_PATH = "/markets/api/v1_0/fixture/{fid}/markets"
OVERVIEW_PATH = "/markets/api/v1_0/fixtures/markets/overview"
CODEBOOK_PATH = "/markets/api/v1_0/codebook/sport/{sid}/overview-market-types"

MODES = ("light", "balanced", "max")
MARKETS_MODES = ("detail", "overview")
SUSPENDED = "SUSPENDED"
STRUCTURE = ("sports", "tournaments", *TOURNAMENT_BRANCHES, "races", "codebook")
NON_MATCH_PREFIXES = ("ufo:otrt:", "ufo:race:")


STRUCTURE_RETRY_SEC = 60.0   # ako skoro skúsiť znovu zlyhanú štruktúrnu požiadavku
MARKET_RETRY_SEC = 60.0      # najdlhší odklad obnovy kurzov po zlyhaní
PROGRESS_SEC = 10.0          # minimálny odstup volaní on_progress
WAIT_STEP_SEC = 1.0          # najdlhšie čakanie v jednom kroku slučky (dokončenie úlohy / ďalšia splatnosť)
RANK_TTL_SEC = 0.5           # ako dlho platí zoradený zoznam kandidátov (prepočet stojí O(počet zápasov))
CAPACITY_TTL_SEC = 5.0       # ako dlho platí odhad kapacity (req/s)
DEFAULT_LATENCY_SEC = 0.1    # predpoklad latencie, kým nie je nameraná
PIGGYBACK = 0.5              # dávku overview možno doplniť zápasmi, ktorým uplynula aspoň polovica intervalu
# Overview kanál popri detailoch (aj prvé overview pred detailmi) až od tejto dávky. Bench pri 2 req/s:
# dávka 2 zhoršila zápasy <1 h (10,7 → 16,2 % zastaraných) aj všetky trhy; dávka 10 pri 20 req/s
# dala hlavné trhy 3× čerstvejšie (6,6 → 2,0 %) a prvú úplnú snímku za 10 s namiesto 43 s.
OVERVIEW_SIDE_MIN_BATCH = 5
ADAPT_MIN, ADAPT_MAX = 0.5, 2.0
ADAPT_MIN_SAMPLES = 10       # minimálny počet zápasov s odhadom rýchlosti zmien pre adaptívne intervaly
RATE_ALPHA = 0.3             # váha novej vzorky v EWMA rýchlosti zmien
INF = float("inf")
# Obnova štruktúry podľa TTL nesmie vyhladovať trhy (reálny beh 17. 11. 2026: 360 zoznamov zápasov s rovnakým
# TTL zabralo 118 zo 119 požiadaviek za minútu). Kým sú splatné trhy, obyčajná obnova počká do DEFER × TTL;
# potom ide pred trhy, ale rozložená žetónmi (SLACK × dopyt štruktúry, najviac BURST naraz).
STRUCTURE_DEFER = 1.5
STRUCTURE_SLACK = 1.5
STRUCTURE_BURST = 2.0
STRUCTURE_GRACE = 2.0        # zoznam je pre úplnosť objavovania aktuálny do GRACE × TTL (obnova sa odkladá)
# Pri malej ponuke najviac 1/FIT_MIN_SCALE × rýchlejšie, než predpisujú pásma (strop prevádzky navyše).
FIT_MIN_SCALE = 0.5
# Najviac FIT_MAX_SCALE × pomalšie: interval je aj základ `max_age` pre scanner, takže pomalá sieť (latencia)
# nesmie nafúknuť platnosť starých kurzov bez hranice; nad stropom plán hlási `overloaded` ako pevné pásma.
FIT_MAX_SCALE = 4.0
HOT_SHARE = 0.25            # najviac štvrtina kapacity pre zápasy s boostom (4 req/s, hot 30 s -> 30 zápasov)
DIAG_SAMPLES = 4096          # posledné vzorky diagnostiky obnovy (medzery medzi detailmi, oneskorenie fronty)
SPARE_WINDOW_SEC = 120       # kratšie okno zamieňa medzery medzi vlnami detailov za výpadok kapacity
BACKGROUND_SPARE_SEC = 1800  # pozadie môže využiť voľný slot po 30 min
BACKGROUND_DUE_SEC = 2700    # po 45 min má prednosť najstarší splatný detail
BACKGROUND = frozenset(("unsupported_sport", "unsupported_markets"))

_COUNT_KEYS = ("markets", "outcomes", "open", "suspended", "invalid",
               "markets_open", "markets_suspended", "markets_invalid")


@dataclass
class PrematchConfig:
    """Nastavenie PRE-MATCH engine (mení ju integrátor z .env; rozumné defaulty)."""
    mode: str = "balanced"            # light | balanced | max
    markets: str = "detail"           # detail (s automatickým fallbackom na overview) | overview
    sports: tuple[str, ...] = ()      # filter ID športov Fortuny; prázdne = všetky
    tournaments: tuple[str, ...] = ()  # filter ID turnajov; prázdne = všetky
    sports_ttl: float = 300
    tournaments_ttl: float = 180
    matches_ttl: float = 900
    codebook_ttl: float = 21600       # obnova codebooku overview typov športu (s; zlyhanie obnovy typy nemaže)
    # Tvar pásiem (pri fit relatívny, mierka sa dopočíta z rozpočtu). Simulácia 27. 11. (surebet/fortuna/schedsim.py,
    # ~2 700 zápasov, 4 req/s, 3 h): pôvodný pomer 120/300/900/3600 (30×) nechal vzdialené zápasy čakať ~1 h,
    # vek p95 ~3 000 s; tvar 180/400/900/1800 dal p95 1 400–1 500 s a menej zastaraných kurzov aj vážene
    # rýchlosťou zmien (blízke zápasy ~150 s namiesto ~115 s; horúce surebety obnovuje boost po 30 s).
    tiers: tuple = ((1, 180), (6, 400), (24, 900), (None, 1800))   # (hodiny do štartu alebo None=zvysok, obnova s)
    fit: bool = True                  # pásma detailu škálovať na rozpočet pruhu (False = pevné sekundy)
    overview_batch: int = 1           # max. dávka overview; pri nesúlade dávky sa polovične zmenší (1 = vypnuté)
    workers: int = 4                  # max. súbežných úloh enginu (limit rýchlosti drží FortunaHTTP)
    detail_probe_failures: int = 10   # koľko 'unsupported' detailov po sebe (bez jediného úspechu) vypne detail
    detail_reprobe_sec: float = 1800  # po tomto čase skúsi jeden detail znova
    overview_refresh: bool = True     # v detail režime aj rýchla obnova hlavných trhov dávkovým overview (dávka >= 5)
    overview_tiers: tuple = ((1, 30), (6, 60), (24, 180), (None, 600))  # intervaly overview kanála
    side_batch: int = 200             # typovaný prehľad, najviac 200 overených ID
    side_type_cap: int = 64           # najviac typov v marketTypeIds jednej dávky; zápas mimo cap sa nepridá
    adaptive: bool = False            # interval detailu podľa nameranej rýchlosti zmien (0.5×–2×, pravidlo odmocniny)
    hot_sec: float = 900              # ako dlho je zápas horúci po boost() (surebet / overenie)
    hot_interval: float = 30          # najdlhší interval hlavného kanála horúceho zápasu
    max_detail_age: float = 7200      # horný strop intervalu detailu
    srl_exclusion: bool = True        # skoré vylúčenie Simulated Reality League (výnimka z Collect all)
    freshness: PrematchFreshnessPolicy | None = None  # iba plán fronty; nikdy nemení TTL snímky

class _ObservationSlot:
    """Single-use atomic holder tied to one cached FixtureView; clears payload on claim."""
    __slots__ = ("_lock", "_observation")

    def __init__(self, observation: CollectionObservation) -> None:
        self._lock = threading.Lock()
        self._observation: CollectionObservation | None = observation

    def peek(self) -> CollectionObservation | None:
        with self._lock:
            return self._observation

    def claim(self) -> CollectionObservation | None:
        with self._lock:
            observation = self._observation
            self._observation = None
            return observation


@dataclass(frozen=True)
class FixtureView:
    """Nemenná snímka jedného PRE-MATCH zápasu pre integrátora."""
    fixture: Fixture
    league: str | None                  # názov turnaja
    markets: tuple[Market, ...]         # aktuálne surové trhy (aj nepodporované/suspendované)
    markets_at: float | None            # finished_at poslednej autoritatívnej snímky (detail / hlavný prehľad);
                                        # vedľajší typovaný prehľad ho neobnovuje (čerstvé sú len vrátené trhy)
    markets_endpoint: str | None        # 'detail' | 'overview' – kanál tej istej autoritatívnej odpovede
    detail_at: float | None = None      # finished_at poslednej aplikovanej snímky detailu
    overview_at: float | None = None    # finished_at poslednej aplikovanej snímky overview
    detail_scale: float = 0.0           # mierka platnosti detailu spolu s trhmi (refresh_interval(view=…))
    detail_ids: frozenset = frozenset() # ID trhov poslednej snímky detailu (ich platnosť neskracuje vedľajší kanál)
    detail_adapt: float = 1.0           # násobok podľa volatility v čase toho istého potvrdenia
    has_overview: bool | None = None    # predpočítané pre O(1) _ages() v adaptéri (None = ručná testovacia snímka)
    has_side_overview: bool | None = None
    _observation: _ObservationSlot | None = field(default=None, repr=False, compare=False)

    @property
    def observation(self) -> CollectionObservation | None:
        slot = self._observation
        return None if slot is None else slot.peek()

    def claim_observation(self) -> CollectionObservation | None:
        slot = self._observation
        return None if slot is None else slot.claim()

@dataclass
class _Listing:
    known_ids: set[str] = field(default_factory=set)
    ok_at: float | None = None
    observed_ids: set[str] | None = None
    attempt_at: float | None = None
    error: str | None = None
    next_due: float = 0.0
    retry_at: float = 0.0
    fetched_count: int | None = None
    declared: int | None = None
    not_found: bool = False
    srl_excluded: int = 0

@dataclass
class _Codebook:
    """Zoznam overview typov trhov jedného športu. `types` je tuple aj pri prázdnej odpovedi (autoritatívne
    'žiadne overview typy'); None = ešte žiadny úspech. Zlyhanie obnovy staré typy nemaže: server neznáme typy
    ticho ignoruje (overené 30. 11.: ne-codebook typy vrátili prázdny zoznam trhov, nie chybu)."""
    types: tuple[str, ...] | None = None
    ok_at: float | None = None
    attempt_at: float | None = None
    error: str | None = None
    next_due: float = 0.0
    retry_at: float = 0.0
    failures: int = 0


@dataclass
class _SportState:
    sport: Sport
    has_matches: bool = False
    filtered: bool = False
    tournament_ids: set = field(default_factory=set)
    ok_at: float | None = None          # posledný úspech zoznamu turnajov
    attempt_at: float | None = None
    error: str | None = None
    next_due: float = 0.0               # riadna obnova zoznamu turnajov
    recheck_at: float = math.inf        # skorá kontrola po 404 zápasov
    retry_at: float = 0.0               # skorší pokus po zlyhaní
    races: _Listing | None = None


@dataclass
class _TournamentState:
    tournament: Tournament
    sport_ids: set = field(default_factory=set)    # pod ktorými športmi je turnaj zaradený
    branches: dict[str, _Listing] = field(default_factory=dict)
    filtered: bool = False
    srl_excluded: bool = False

@dataclass
class _FixtureState:
    fixture: Fixture
    league: str | None = None
    seen_at: float = 0.0                            # kedy sa zápas prvýkrát objavil
    markets: tuple[Market, ...] = ()
    markets_at: float | None = None                 # finished_at poslednej aplikovanej odpovede
    markets_endpoint: str | None = None
    detail_at: float | None = None                  # finished_at poslednej aplikovanej snímky detailu
    detail_started_at: float = -1.0                 # started_at tej istej odpovede (ochrana poradia)
    detail_result: tuple[float, str] = (-1.0, "unconfirmed")  # started_at a výsledok posledného čítania
    detail_retry_at: float = 0.0                    # odklad po zlyhaní detailu
    # mierka `fit_scale` (≥ 1) v čase posledného úspešného detailu = základ `max_age` jeho kurzov spolu s aktuálnym
    # pásmom: boost/nové zápasy platnosť potvrdeného kurzu nepredĺžia ani nezmenia token exportu; 0 = bez detailu
    detail_scale: float = 0.0
    detail_ids: frozenset = frozenset()             # ID trhov poslednej aplikovanej snímky detailu
    detail_adapt: float = 1.0
    overview_at: float | None = None
    overview_started_at: float = -1.0
    overview_authoritative_started_at: float = -1.0
    overview_retry_at: float = 0.0
    overview_types: frozenset = frozenset()         # typy trhov, ktoré overview pre zápas kedy vrátilo
    last_attempt_at: float | None = None
    # detail tohto zápasu zlyhal (404/neplatné telo) -> do tohto času iba prehľad, potom znova detail (jeden 404
    # nesmie zápas natrvalo zúžiť na 3 hlavné trhy)
    prefer_overview_until: float = 0.0
    hot_until: float = 0.0                          # do kedy je zápas horúci (boost)
    change_rate: float | None = None                # EWMA podielu zmenených výsledkov detailu za sekundu
    fetch_ok: int = 0
    fetch_fail: int = 0
    priority: str = "classification"
    relevant_detail_at: float | None = None
    request_floor: float = -1.0                   # po zmene fázy/času nezoberieme odpoveď pre starú udalosť
    counts: dict = field(default_factory=lambda: {k: 0 for k in _COUNT_KEYS})
    has_overview: bool = False
    has_side_overview: bool = False
    _view: FixtureView | None = None

@dataclass
class _Task:
    """Jedna požiadavka: štruktúra (šport/turnaj) alebo trhy (detail 1 zápasu / overview dávky)."""
    kind: str                                       # sports | tournaments | matches | detail | overview
    key: str | int | None = None                    # ID športu / turnaja; overenie dávky: poradové číslo nesúladu
    fixtures: tuple[str, ...] = ()                  # ID zápasov
    probe: bool = False                             # detail: pokus po prepnutí na prehľad; overview: overenie dávky
    side: frozenset = frozenset()                   # overview: zápasy, kde bol pri odoslaní hlavným kanálom detail
    types: tuple = ()                               # overview: marketTypeIds typovanej dávky (prázdne = bez filter)


@dataclass
class _FetchOutcome:
    """Výsledok jednej požiadavky na trhy, aplikuje ho hlavné vlákno pod zámkom."""
    fixture_id: str
    ok: bool
    markets: tuple = ()
    endpoint: str = "overview"
    started_at: float = 0.0
    finished_at: float = 0.0
    error: str | None = None
    issues: Issues | None = None
    replace: bool = False                           # detail = autoritatívna náhrada celej množiny
    unsupported_detail: bool = False                # detail vrátil 404
    detail_result: tuple[float, str] | None = None
    side: bool = False                              # overview odoslané ako vedľajší kanál (rola pri požiadavke)
    typed: bool = False                             # overview odoslané s marketTypeIds (typovaný filter)
    coop_refused: bool = False
    paid: PaidResponse | None = field(default=None, repr=False, compare=False)


def _market_counts(markets: Iterable[Market]) -> tuple[dict[str, int], bool, bool]:
    """Počty trhov/výsledkov pre status + príznaky overview kanála (pre O(1) _ages() v adaptéri)."""
    c = {k: 0 for k in _COUNT_KEYS}
    has_ov = has_side = False
    for m in markets:
        c["markets"] += 1
        if m.endpoint == "overview":
            if m.overview_request is not None and m.overview_request[1]:
                has_side = True
            else:
                has_ov = True
        any_open = any_susp = False
        for o in m.outcomes:
            c["outcomes"] += 1
            if o.available:
                c["open"] += 1
                any_open = True
            elif o.display_type == SUSPENDED:
                c["suspended"] += 1
                any_susp = True
            else:
                c["invalid"] += 1
        if any_open:
            c["markets_open"] += 1
        elif any_susp:
            c["markets_suspended"] += 1
        else:
            c["markets_invalid"] += 1
    return c, has_ov, has_side

def _counts_shift(total: dict, removed: dict, added: dict) -> dict:
    for k in _COUNT_KEYS:
        total[k] += added[k] - removed[k]
    return total


def _list_state(ok_at: float | None, error: str | None, attempt_at: float | None, ttl: float, now: float) -> str:
    """'ok' / 'failed' / 'pending' štruktúrneho zoznamu. Novšie zlyhanie po TTL je 'failed' ako doteraz;
    obmedzená obnova (bez zlyhania) smie meškať do STRUCTURE_GRACE × TTL bez straty úplnosti."""
    age = None if ok_at is None else now - ok_at
    if age is not None and age <= ttl:
        return "ok"
    if error and (attempt_at or 0) >= (ok_at or -1):
        return "failed"
    return "ok" if age is not None and age <= ttl * STRUCTURE_GRACE else "pending"


def _reason(text: str, items: list[str], max_show: int = 3) -> list[str]:
    """Skrátený dôvod neúplnosti: počet + pár vzoriek."""
    if not items:
        return []
    shown = ", ".join(items[:max_show])
    extra = f" a ďalších {len(items) - max_show}" if len(items) > max_show else ""
    return [f"{text}: {len(items)} ({shown}{extra})"]


def _tier(tiers: tuple, fixture: Fixture, now: float) -> float:
    """Interval podľa hodín do štartu (posledný stupeň platí aj pre zápas bez času štartu)."""
    if not tiers:
        return 3600.0
    if fixture.start_ms is None or (fixture.id.startswith(NON_MATCH_PREFIXES) and fixture.start_ms / 1000.0 <= now):
        return float(tiers[-1][1])
    hours = (fixture.start_ms / 1000.0 - now) / 3600.0
    for limit, seconds in tiers:
        if limit is None or hours <= limit:
            return float(seconds)
    return float(tiers[-1][1])


def _fit_scale_capped(bases: list[float], budget: float, cap: float) -> float:
    """Mierka pásiem detailu: najmenšia, pri ktorej Σ 1/min(báza×mierka, cap) ≤ rozpočet.
    `_interval` reže aj natiahnuté pásmo na `max_detail_age`, takže bez stropu by mierka podstrelila
    rozpočet (bázy 60/200 s, strop 300 s, rozpočet 0,01: 2,167 → skutočne 1/130+1/300 = 0,0110)."""
    bases.sort()                                         # vzostupne: strop odreže najväčšie bázy
    n = len(bases)
    uncapped = sum(1.0 / b for b in bases)               # Σ 1/báza tých, ktoré strop ešte nereže
    scale = 0.0
    for k in range(n + 1):
        if k:
            uncapped -= 1.0 / bases[n - k]
        rest = budget - k / cap                          # rozpočet po odrezaní k pásiem na strope
        if rest <= 0:                                    # podlahu Σ1/cap neprestrelí ani strop
            return FIT_MAX_SCALE
        if k == n:                                       # všetko na strope: najmenšia taká mierka
            scale = cap / bases[0]
            break
        scale = uncapped / rest
        if bases[n - k - 1] * scale <= cap:              # menšie bázy sa ešte neodrezali
            break
    return min(FIT_MAX_SCALE, max(FIT_MIN_SCALE, scale))


def _tier_label(tiers: tuple, fixture: Fixture, now: float) -> str:
    """Pásmo zápasu pre diagnostiku ('<=1h', …, 'rest'); rovnaké hranice ako `_tier`."""
    if fixture.start_ms is not None and not (fixture.id.startswith(NON_MATCH_PREFIXES)
                                             and fixture.start_ms / 1000.0 <= now):
        hours = (fixture.start_ms / 1000.0 - now) / 3600.0
        for limit, _seconds in tiers:
            if limit is not None and hours <= limit:
                return f"<={limit}h"
    return "rest"


def _odds_map(markets: Iterable[Market]) -> dict:
    return {o.id: (o.odds, o.display_type) for m in markets for o in m.outcomes}


def _age_stats(ages: list[float]) -> dict:
    out = percentiles(ages, (50, 90, 95, 99))
    out["max"] = round(max(ages), 1) if ages else None
    out["count"] = len(ages)
    return out


class PrematchEngine:
    """Objavovanie športov -> turnajov -> zápasov -> trhov a priebežná obnova.

    `run_cycle` riadi jedno vlákno (úlohy vykonáva pool); `refresh_fixture`, `boost`, `views`, `status`
    smú z iných vlákien.
    """

    def __init__(self, http: FortunaHTTP, config: PrematchConfig | None = None,
                 clock: Callable[[], float] = time.time,
                 priority: Callable[[Fixture, tuple[Market, ...]], tuple[str, float | None]] | None = None,
                 overview_types_filter: Callable[[str, tuple[str, ...]], tuple[str, ...]] | None = None,
                 overlap: object | None = None) -> None:
        self.http = http
        self.cfg = config or PrematchConfig()
        if self.cfg.mode not in MODES:
            raise ValueError(f"neznámy mode {self.cfg.mode!r} (čakám {MODES})")
        if self.cfg.markets not in MARKETS_MODES:
            raise ValueError(f"neznámy markets {self.cfg.markets!r} (čakám {MARKETS_MODES})")
        self.clock = clock
        self._priority = priority
        self.capture_collection = None
        self._overview_types_filter = overview_types_filter
        self._filtered_side_types: dict[tuple[str, tuple[str, ...]], tuple[str, ...]] = {}
        self._overlap = overlap
        self._schedule_fit: tuple[float, float] | None = None
        self._detail_requests_by_priority = Counter()
        self._promoted = Counter()
        self._workers = max(1, int(self.cfg.workers))
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._pool: ThreadPoolExecutor | None = None
        self._closed = False
        self._sports: dict[str, _SportState] = {}
        self._sport_order: list[str] = []
        self._tournaments: dict[str, _TournamentState] = {}
        self._fixtures: dict[str, _FixtureState] = {}
        self._issues = Issues()
        self._invalid = Counter()                    # neparsovateľné položky podľa druhu
        self._totals = {k: 0 for k in _COUNT_KEYS}
        self._removed_fixtures = 0
        self._sports_ok_at: float | None = None
        self._sports_attempt_at: float | None = None
        self._sports_error: str | None = None
        self._sports_next_due = 0.0
        self._sports_recheck_at = math.inf
        self._sports_retry_at = 0.0
        self._filtered_sports = frozenset(self.cfg.sports)
        self._filtered_tournaments = frozenset(self.cfg.tournaments)
        self._detail_supported: bool | None = None   # None = neznáme, True/False = overené
        self._detail_successes = 0
        self._detail_unsupported_streak = 0
        self._last_detail_probe: float | None = None
        self._batch_cap = max(1, int(self.cfg.overview_batch), int(self.cfg.side_batch))
        self._batching_mismatches = 0
        self._shrunk_serial = 0                      # posledný nesúlad dávky, ktorý už dávku zmenšil
        self._mismatch_sizes: dict[int, int] = {}    # séria nesúladu -> veľkosť dávky, ktorá kľúč vynechala
        self._outdated_skips = 0
        self._paused_skips = 0
        # diagnostika obnovy (ohraničená): (pásmo, s medzi úspešnými detailmi), oneskorenie splatného detailu pri
        # výbere, čakanie nového zápasu na prvý detail
        self._diag_gap: deque[tuple[str, float]] = deque(maxlen=DIAG_SAMPLES)
        self._priority_gaps: deque[tuple[str, float]] = deque(maxlen=DIAG_SAMPLES)
        self._diag_delay: deque[float] = deque(maxlen=DIAG_SAMPLES)
        self._diag_first: deque[float] = deque(maxlen=DIAG_SAMPLES)
        self._ok_structure_runs = 0
        self._fail_structure_runs = 0
        self._cycle_no = 0
        self._last_cycle: dict | None = None
        self._last_progress = 0.0
        self._cycle_seen: set[str] = set()           # v 'max' režime: čo už v tomto kole bolo
        self._inflight_structure: set[tuple[str, str | None]] = set()
        self._inflight_fx: Counter = Counter()       # zápas -> počet rozpracovaných požiadaviek na trhy
        self._urgent: deque[_Task] = deque()         # samostatné overview po nesúlade dávky
        self._rank: list[tuple] = []                 # zoradení kandidáti (prio, fid, kanál)
        self._rank_fill: list[tuple] = []            # overview kandidáti na doplnenie dávky (prio, fid, kanál)
        self._rank_pos = self._rank_ov_pos = self._rank_fill_pos = 0
        self._rank_taken: set[tuple[str, str]] = set()
        self._rank_at = -INF
        self._rank_dirty = True
        self._median_rate: float | None = None
        self._capacity: tuple[float, float] | None = None   # (vypočítané kedy, req/s)
        self._round_robin: tuple[float, float] | None = None   # (vypočítané kedy, s) – max režim volá často
        self._market_ok: deque[float] = deque(maxlen=DIAG_SAMPLES)
        self._bonus_sent: deque[float] = deque(maxlen=DIAG_SAMPLES)
        self._active_sent: deque[float] = deque(maxlen=DIAG_SAMPLES)
        self._ttl_pressure = False
        self._detail_count = 0
        self._fit: tuple[float, float] | None = None           # (vypočítané kedy, násobok pásiem detailu)
        self._first_run_at: float | None = None
        self._first_complete_at: float | None = None
        self._structure_tokens = STRUCTURE_BURST
        self._structure_tokens_at: float | None = None
        self._codebooks: dict[str, _Codebook] = {}   # overview typy trhov podľa športu (typovaný vedľajší kanál)
        self._side_requests = 0                      # typované vedľajšie prehľady spolu
        self._side_markets = 0                       # trhy z nich aplikované (počet položiek odpovedí)
        self._side_outcomes = 0                      # výsledky týchto trhov
        self._srl_excluded_tournaments: set[str] = set()
        self._srl_excluded_fixtures: set[str] = set()
        self._refresh_inflight: dict[str, tuple[float, threading.Event, dict]] = {}
        self._market_version = 0

    def market_version(self) -> int:
        """Monotónne číslo verzie trhov/zápasov pre lacné cachovanie `review_evidence` v adaptéri."""
        return self._market_version

    # ---------------------------------------------------------------- verejné API
    def _view_of(self, st: _FixtureState) -> FixtureView:
        view = st._view
        if view is None:
            view = FixtureView(st.fixture, st.league, st.markets, st.markets_at, st.markets_endpoint,
                               st.detail_at, st.overview_at, st.detail_scale, st.detail_ids, st.detail_adapt,
                               st.has_overview, st.has_side_overview)
            st._view = view
        return view

    def views(self) -> list[FixtureView]:
        """Konzistentná snímka PRE-MATCH zápasov (bez LIVE a iných druhov); nemenné FixtureView sú cachované."""
        with self._lock:
            out = [self._view_of(st) for st in self._fixtures.values() if st.fixture.kind == "PREMATCH"]
        out.sort(key=lambda v: (v.fixture.start_ms is None, v.fixture.start_ms or 0, v.fixture.id))
        return out

    def view(self, fixture_id: str) -> FixtureView | None:
        with self._lock:
            st = self._fixtures.get(fixture_id)
            return None if st is None else self._view_of(st)
    def refresh_interval(self, fixture: Fixture, now: float, endpoint: str | None = None, hot: bool = True,
                         view: FixtureView | None = None) -> float:
        """Očakávaná perióda obnovy kanála `endpoint` (predvolene hlavného kanála zápasu), nikdy 0.
        hot=False: základ pre max. vek kurzu bez boostu. Detail použije mierku zo snímky `view`;
        `overview` a `side_overview` určujú platnosť podľa role konkrétneho trhu pri potvrdení.
        Pásmo sa s blížiacim štartom skracuje ako pri pevných pásmach."""
        with self._lock:
            st = self._fixtures.get(fixture.id)
            if st is None or st.fixture is not fixture:
                st = _FixtureState(fixture=fixture,
                                   prefer_overview_until=st.prefer_overview_until if st else 0.0,
                                   hot_until=st.hot_until if st else 0.0,
                                   change_rate=st.change_rate if st else None,
                                   detail_scale=st.detail_scale if st else 0.0,
                                   detail_adapt=st.detail_adapt if st else 1.0)
            ep = endpoint or self._plan_unit_endpoint(st, now)[0]
            if not hot and ep == "detail":
                scale = view.detail_scale if view is not None else st.detail_scale
                adapt = view.detail_adapt if view is not None else st.detail_adapt
                return self._interval(st, ep, now, hot=False, scale=scale or 1.0, adapt=adapt)
            if ep == "side_overview":
                return self._interval(st, "overview", now, hot=hot, side=True)
            if not hot and ep == "overview":
                return self._interval(st, ep, now, hot=False, side=False)
            return self._interval(st, ep, now, hot=hot)

    def refresh_fixture_detailed(self, fixture_id: str, *, market_ids: Iterable[str] | None = None,
                                 deadline_ms: int | None = None, force_fresh: bool = False, ticket=None) -> dict:
        """Cielená obnova jedného zápasu s C4 single-flight deduplikáciou, deadlinom a ochranou proti stopu.

        Nikdy neobchádza aktívnu HTTP pauzu/ACCESS-STOP. Pri `force_fresh=True` vždy vyvolá novú
        zdrojovú požiadavku so `started_at >= začiatok volania`. Pri `force_fresh=False` zdeduplikuje
        bežiacu ekvivalentnú požiadavku na detail toho istého zápasu.
        """
        req_start = self.clock()
        deadline_at = None if deadline_ms is None else req_start + max(0.0, float(deadline_ms)) / 1000.0
        if self.http.paused():
            return {"ok": False, "status": "source_unavailable", "deduplicated": False, "elapsed_ms": 0,
                    "view": self.view(fixture_id), "error": "http_paused", "source_state": "BLOCKED"}
        if deadline_at is not None and deadline_at <= req_start:
            return {"ok": False, "status": "timeout", "deduplicated": False, "elapsed_ms": 0,
                    "view": self.view(fixture_id), "error": "deadline_exceeded", "source_state": "HEALTHY"}
        wait_ev: threading.Event | None = None
        shared_box: dict | None = None
        my_ev: threading.Event | None = None
        my_box: dict | None = None
        with self._lock:
            st = self._fixtures.get(fixture_id)
            if st is None or not self._market_schedulable(st.fixture, req_start):
                return {"ok": False, "status": "not_found", "deduplicated": False, "elapsed_ms": 0,
                        "view": None, "error": "fixture_not_found_or_closed", "source_state": "HEALTHY"}
            inflight = self._refresh_inflight.get(fixture_id)
            if not force_fresh and inflight is not None:
                _started, wait_ev, shared_box = inflight
            else:
                endpoint, probe = self._plan_unit_endpoint(st, req_start)
                if probe:
                    self._last_detail_probe = req_start
                self._inflight_fx[fixture_id] += 1
                if endpoint == "detail":
                    self._detail_requests_by_priority[st.priority] += 1
                my_ev = threading.Event()
                my_box = {}
                if not force_fresh or fixture_id not in self._refresh_inflight:
                    self._refresh_inflight[fixture_id] = (req_start, my_ev, my_box)
        if wait_ev is not None and shared_box is not None:
            timeout = None if deadline_at is None else max(0.0, deadline_at - self.clock())
            finished = wait_ev.wait(timeout=timeout)
            elapsed = int(max(0.0, (self.clock() - req_start) * 1000.0))
            if not finished:
                return {"ok": False, "status": "timeout", "deduplicated": True, "elapsed_ms": elapsed,
                        "view": self.view(fixture_id), "error": "deadline_exceeded", "source_state": "HEALTHY"}
            out = dict(shared_box)
            out.pop("paid", None)
            out["deduplicated"] = True
            out["elapsed_ms"] = elapsed
            return out
        res: dict | None = None
        try:
            prio_cm = getattr(self.http, "priority", None)
            if deadline_at is not None and self.clock() >= deadline_at:
                outcomes = [_FetchOutcome(fixture_id, False, (), endpoint, req_start, self.clock(), "timeout")]
            else:
                rem_ms = None if deadline_at is None else max(0.0, (deadline_at - self.clock()) * 1000.0)
                ctx = prio_cm(rem_ms, deadline_at=deadline_at) if callable(prio_cm) else contextlib.nullcontext()
                with ctx:
                    outcomes, _ = self._fetch_unit(
                        _Task(endpoint, fixtures=(fixture_id,), probe=probe),
                        deadline_at=deadline_at,
                        **({"ticket": ticket} if ticket is not None else {}),
                    )
            # Capture the applied view while still holding the same lock. A later
            # overview must never be attributed to this C4 request or its waiters.
            with self._lock:
                applied, failed, _skipped = self._apply_outcomes(outcomes)
                applied_view = self.view(fixture_id) if applied else None
            elapsed = int(max(0.0, (self.clock() - req_start) * 1000.0))
            paused_now = self.http.paused()
            first_err = next((o.error for o in outcomes if o.error), None)
            if applied > 0:
                # The merged view can retain an earlier detail or a later overview,
                # even at identical wall-clock timestamps. Only credit actual input.
                outcome, = outcomes
                incoming = {m.id: m for m in outcome.markets}
                present = {m.id: m for m in applied_view.markets}
                if outcome.endpoint == "detail":
                    retained = {mid for mid in present.keys() | incoming.keys()
                                if present.get(mid) is not incoming.get(mid)}
                else:
                    retained = {mid for mid, m in present.items() if mid not in incoming
                                or m.overview_request != (outcome.started_at, outcome.side)}
                res = {"ok": True, "status": "refreshed", "deduplicated": False, "elapsed_ms": elapsed,
                       "view": applied_view, "receipt_at": outcome.finished_at, "error": None,
                       "retained": frozenset(retained), "full_detail": outcome.endpoint == "detail",
                       "source_state": "BLOCKED" if paused_now else "HEALTHY"}
                if ticket is not None:
                    res["paid"] = outcome.paid
            elif paused_now or first_err in ("paused", "blocked"):
                res = {"ok": False, "status": "source_unavailable", "deduplicated": False, "elapsed_ms": elapsed,
                       "view": self.view(fixture_id), "error": first_err or "http_paused", "source_state": "BLOCKED"}
            elif first_err == "timeout" or (deadline_at is not None and self.clock() >= deadline_at):
                res = {"ok": False, "status": "timeout", "deduplicated": False, "elapsed_ms": elapsed,
                       "view": self.view(fixture_id), "error": "deadline_exceeded", "source_state": "HEALTHY"}
            else:
                res = {"ok": False, "status": "error", "deduplicated": False, "elapsed_ms": elapsed,
                       "view": self.view(fixture_id), "error": first_err or ("refresh_failed" if failed else "outdated"),
                       "source_state": "DEGRADED" if failed else "HEALTHY"}
            return res
        finally:
            with self._lock:
                self._release_fixtures((fixture_id,))
                if my_ev is not None:
                    cur = self._refresh_inflight.get(fixture_id)
                    if cur is not None and cur[1] is my_ev:
                        del self._refresh_inflight[fixture_id]
            if my_ev is not None and my_box is not None:
                if res is not None:
                    my_box.update(res)
                else:
                    my_box.update({"ok": False, "status": "error", "deduplicated": False,
                                   "elapsed_ms": int(max(0.0, (self.clock() - req_start) * 1000.0)),
                                   "view": self.view(fixture_id), "error": "refresh_failed",
                                   "source_state": "DEGRADED"})
                my_ev.set()

    def refresh_fixture(self, fixture_id: str) -> bool:
        """Obnoví trhy jedného zápasu (overenie pred alertom) vlastnou požiadavkou. True = aplikované čerstvé trhy.

        Volateľné z iného vlákna ako `run_cycle`; k rozpracovanej plánovanej požiadavke sa nepripája
        (overenie musí začať až teraz) a stará odpoveď sa zahodí podľa started_at.
        """
        return bool(self.refresh_fixture_detailed(fixture_id, force_fresh=True)["ok"])
    def boost(self, fixture_ids: Iterable[str], now: float | None = None) -> None:
        """Horúce zápasy (surebet, overenie): na `hot_sec` skrátený interval hlavného kanála na `hot_interval`.
        Najviac HOT_SHARE kapacity: pri desiatkach (aj falošných) surebetov by boost inak vyhladoval ostatné zápasy;
        prednosť majú naposledy posilnené."""
        now = self.clock() if now is None else float(now)
        with self._lock:
            for fid in fixture_ids:
                st = self._fixtures.get(fid)
                if st is not None:
                    st.hot_until = now + self.cfg.hot_sec
            capacity = self._capacity_rps(now)
            if capacity not in (0, INF):
                limit = max(1, int(capacity * HOT_SHARE * self.cfg.hot_interval))
                hot = sorted((st for st in self._fixtures.values()
                              if st.hot_until > now and self._market_schedulable(st.fixture, now)),
                             key=lambda s: s.hot_until, reverse=True)
                for st in hot[limit:]:
                    st.hot_until = 0.0
            self._fit = None
            self._schedule_fit = None
            self._rank_dirty = True
        self._wake.set()

    def close(self) -> None:
        """Ukončí pool vlákien (rozpracované požiadavky dobehnú v pozadí) a čakajúce kolo hneď vráti."""
        with self._lock:
            pool, self._pool = self._pool, None
            self._closed = True
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)
        self._wake.set()

    def run_cycle(self, deadline: float, on_progress: Callable[[], None] | None = None,
                  until_idle: bool = True) -> dict:
        """Spracúva úlohy do `deadline`. until_idle=True: skončí, keď nič nie je splatné;
        False: čaká na ďalšie splatné úlohy až do `deadline` (priebežný beh)."""
        t0 = self.clock()
        http_before = self.http.total
        with self._lock:
            self._cycle_no += 1
            cycle_no = self._cycle_no
            self._cycle_seen = set()
            self._last_progress = t0
            self._rank_dirty = True
            if self._first_run_at is None:
                self._first_run_at = t0
        next_overlap = t0
        report: dict = {
            "cycle": cycle_no, "started_at": t0, "finished_at": None, "duration": None,
            "stopped": "idle", "requests": 0, "paused": False,
            "structure": dict.fromkeys((*STRUCTURE, "failures"), 0),
            "markets": {"units": 0, "fixtures": 0, "applied": 0, "failed": 0, "skipped_outdated": 0},
            "batching_mismatches": 0, "complete": False, "state": "OK",
        }
        pool = None if self._closed else self._executor()
        running: dict[Future, _Task] = {}
        stop: str | None = None
        try:
            while True:
                now = self.clock()
                # Produkčné kolo trvá 120 s. Nové priority aj odvolania načítaj už počas neho.
                if self._overlap is not None and stop is None and next_overlap <= now < deadline:
                    next_overlap = now + 10
                    try:
                        if self._overlap.reload():
                            self._rank_dirty = True
                    except Exception:
                        log.warning("Fortuna: nedostupná aktualizácia overlapu")
                    now = self.clock()
                if stop is None:
                    if self._closed:
                        stop = "closed"
                    elif self.http.paused():
                        stop = "paused"
                    elif report["stopped"] == "standby":
                        stop = "standby"
                    elif now >= deadline:
                        stop = "deadline"
                if stop is None and self._closed:
                    stop = "closed"
                if stop is None and len(running) < self._workers:
                    for task in self._take_tasks(now, self._workers - len(running), until_idle):
                        running[pool.submit(self._execute, task)] = task
                if not running:
                    if stop is None and until_idle:
                        stop = "idle"
                    if stop is not None:
                        break
                    self._progress(on_progress, now)
                    self._wake.wait(max(0.0, min(WAIT_STEP_SEC, deadline - now)))
                    self._wake.clear()
                    continue
                done, _ = wait(list(running), timeout=WAIT_STEP_SEC, return_when=FIRST_COMPLETED)
                applied_markets = False
                for fut in done:
                    applied_markets |= self._finish(running.pop(fut), fut, report)
                self._progress(on_progress, self.clock(), force=applied_markets)
        finally:
            if running:                                  # výnimka v slučke: dobehnúť a uvoľniť kľúče
                wait(list(running))
                for fut, task in list(running.items()):
                    try:
                        self._finish(task, fut, report)
                    except Exception:  # noqa: BLE001
                        log.exception("Fortuna PREMATCH: dokončenie úlohy zlyhalo")
            if report["paused"] or (report["stopped"] == "standby" and self.http.paused()):
                stop = "paused"
            report["stopped"] = stop or "idle"
            t1 = self.clock()
            report["finished_at"] = t1
            report["duration"] = t1 - t0
            report["requests"] = self.http.total - http_before
            st = self.status(t1)
            report["complete"] = st["complete"]
            report["state"] = st["state"]
            # Skutočný tlak na čerstvosť: po termíne je aspoň jeden zápas. Rast tempa je inak tichý.
            if (set_demand := getattr(self.http, "set_demand", None)) is not None:
                groups = st["schedule"]["groups"]
                overdue = (st["fixtures"]["overdue"] if self._priority is None
                           else sum(g["overdue"] for g in groups.values()))
                pending = (st["fixtures"]["never_fetched"] if self._priority is None
                           else sum(g["awaiting_snapshot"] for g in groups.values()))
                set_demand(bool(overdue), pending=pending, overdue=overdue)
            with self._lock:
                self._last_cycle = report
        return report

    def status(self, now: float | None = None) -> dict:
        """Stav úplnosti (coverage) a aktuálnosti (freshness) oddelene; výstup je JSON-serializovateľný."""
        now = self.clock() if now is None else float(now)
        cfg = self.cfg
        http_stats = self.http.stats()
        with self._lock:
            reasons: list[str] = []
            # --- zoznam športov ---
            if self._sports_error == "partial_sports":
                reasons.append("zoznam športov je neúplný")
            elif self._sports_ok_at is None:
                reasons += [f"zoznam športov zlyhal ({self._sports_error})" if self._sports_error
                            else "zoznam športov ešte nebol stiahnutý"]
            elif _list_state(self._sports_ok_at, self._sports_error, self._sports_attempt_at,
                             cfg.sports_ttl, now) != "ok":
                reasons.append(f"zoznam športov je starší ako {cfg.sports_ttl:.0f} s")
            # --- turnaje podľa športov ---
            sport_failed: list[str] = []
            sport_pending: list[str] = []
            sport_ok = 0
            for sid in self._sport_order:
                st = self._sports[sid]
                if not self._sport_eligible(st):
                    continue
                state = ("failed" if st.error == "partial_tournaments" else
                         _list_state(st.ok_at, st.error, st.attempt_at, cfg.tournaments_ttl, now))
                if state == "ok":
                    sport_ok += 1
                elif state == "failed":
                    sport_failed.append(f"{st.sport.name} ({sid}): {st.error}")
                else:
                    sport_pending.append(f"{st.sport.name} ({sid})")
            reasons += _reason("turnaje športov zlyhali", sport_failed)
            reasons += _reason("turnaje športov čakajú na obnovu", sport_pending)
            race_failed: list[str] = []
            race_pending: list[str] = []
            race_ok = 0
            for sid in self._sport_order:
                st = self._sports[sid]
                ls = st.races
                if st.filtered or ls is None:
                    continue
                state = "failed" if ls.error else _list_state(ls.ok_at, None, ls.attempt_at, cfg.tournaments_ttl, now)
                if state == "failed":
                    race_failed.append(f"{st.sport.name} ({sid}): {ls.error}")
                elif state == "pending":
                    race_pending.append(f"{st.sport.name} ({sid})")
                else:
                    race_ok += 1
            reasons += _reason("zoznamy dostihov zlyhali", race_failed)
            reasons += _reason("zoznamy dostihov čakajú na obnovu", race_pending)
            # --- turnaje ---
            t_ok = t_failed = t_pending = t_non_match = t_filtered = t_never = 0
            mismatches: list[dict] = []
            t_failed_names: list[str] = []
            t_pending_names: list[str] = []
            for tid in sorted(self._tournaments):
                ts = self._tournaments[tid]
                if ts.filtered:
                    t_filtered += 1
                    continue
                if not ts.branches:
                    t_non_match += 1
                    continue
                t_never += any(ls.ok_at is None for ls in ts.branches.values())
                has_outrights = "outrights" in ts.branches
                states = {("failed" if ls.error and (has_outrights or ls.error == "partial_listing") else
                           _list_state(ls.ok_at, ls.error, ls.attempt_at, cfg.matches_ttl, now))
                          for ls in ts.branches.values()}
                fresh = states == {"ok"}
                if fresh:
                    t_ok += 1
                elif "failed" in states:
                    t_failed += 1
                    errors = ", ".join(f"{branch}: {ls.error}" for branch, ls in ts.branches.items() if ls.error)
                    t_failed_names.append(f"{ts.tournament.name} ({tid}): {errors}")
                else:
                    t_pending += 1
                    t_pending_names.append(f"{ts.tournament.name} ({tid})")
                if has_outrights:
                    observed, declared, conflict = self._non_match_count(ts)
                    if observed is not None and declared is not None and (observed != declared or conflict):
                        latest = max((ls.ok_at for ls in ts.branches.values() if ls.ok_at is not None), default=None)
                        mismatches.append({"tournament": tid, "name": ts.tournament.name, "declared": declared,
                                           "received": observed, "ok_at": latest,
                                           "classification": "incomplete" if observed < declared else "flagged"})
                    if not self._non_match_complete(ts, observed, declared, conflict):
                        echoes = ", ".join(f"{name}={ls.declared}" for name, ls in ts.branches.items())
                        reasons.append(f"turnaj {ts.tournament.name} ({tid}): neúplné vetvy ponuky "
                                       f"(deklarované {declared}, prijaté {observed}, rozpor počtov {conflict}, {echoes})")
                elif fresh or ts.branches["matches"].error == "partial_listing":
                    ls = ts.branches["matches"]
                    received = len(ls.observed_ids if ls.observed_ids is not None else ls.known_ids) + ls.srl_excluded
                    declared = ls.declared if ls.declared is not None else ts.tournament.fixtures_count
                    if declared is not None and received != declared:
                        mismatches.append({"tournament": tid, "name": ts.tournament.name, "declared": declared,
                                           "received": received, "ok_at": ls.ok_at,
                                           "classification": "incomplete" if received < declared else "flagged"})
                        reasons.append(f"turnaj {ts.tournament.name} ({tid}) nedoručil všetky zápasy "
                                       f"(deklarované {declared}, prijaté {received})")
            reasons += _reason("matches turnajov zlyhali", t_failed_names)
            reasons += _reason("matches turnajov čakajú na obnovu", t_pending_names)
            reasons += _reason("športy s neznámou vetvou ponuky", [
                f"{st.sport.name} ({sid}): {', '.join(st.sport.features)}"
                for sid, st in self._sports.items() if not st.filtered and (st.sport.fixtures_count or 0) > 0
                and not (self._sport_eligible(st) or st.races is not None)])
            discovery_complete = not reasons
            # --- súčty turnajov vs. šport ---
            sport_sums: list[dict] = []
            for sid in self._sport_order:
                st = self._sports[sid]
                if not st.tournament_ids or st.ok_at is None or now - st.ok_at > cfg.tournaments_ttl:
                    continue
                declared = st.sport.fixtures_count
                total = sum((self._tournaments[t].tournament.fixtures_count or 0)
                            for t in sorted(st.tournament_ids) if t in self._tournaments)
                sport_sums.append({"sport": sid, "name": st.sport.name, "declared": declared,
                                   "sum_tournaments": total, "ok": declared is None or declared == total})
            # --- zápasy: pokrytie a čerstvosť ---
            markets_mode = self._markets_mode()
            side_on = self._overview_side_on()
            f_known = len(self._fixtures)
            f_pre = f_other = f_never = f_fresh = f_overdue = f_started = 0
            covered = with_detail = with_overview = hot = 0
            max_overdue = 0.0
            oldest_age: float | None = None
            main_ages: list[float] = []
            detail_ages: list[float] = []
            overview_ages: list[float] = []
            overview_raw_ages: list[float] = []
            overview_covered_by_detail = 0
            overview_ineligible_stale = 0
            lateness: list[float] = []
            uncovered: list[str] = []
            demand = 0.0
            batch = self._effective_batch()
            side_batch = self._effective_side_batch()
            side_demand = 0.0
            intervals: list[float] = []
            non_match_counts: Counter = Counter()
            groups: dict[str, dict] = {}
            targets: dict[str, list[float]] = {}
            group_ages: dict[str, list[float]] = {}
            unschedulable = 0
            detail_results = dict.fromkeys(("unconfirmed", "nonempty", "empty", "failed"), 0)
            pre_sports: set[str] = set()
            pre_tournaments: set[str] = set()
            for st in self._fixtures.values():
                if st.fixture.kind != "PREMATCH":
                    f_other += 1
                    continue
                f_pre += 1
                pre_sports.add(st.fixture.sport_id or st.fixture.sport_seo or "unknown")
                pre_tournaments.add(st.fixture.tournament_id or st.fixture.tournament_seo or "")
                started = self._started(st.fixture, now)
                ep = self._plan_unit_endpoint(st, now)[0]
                main_at = st.detail_at if ep == "detail" else self._overview_at(st)
                interval = self._scheduled_interval(st, ep, now)
                if self._priority is not None and not started and not self._market_schedulable(st.fixture, now):
                    unschedulable += 1
                    continue
                if self._priority is not None and started:
                    f_started += 1
                    continue
                if st.markets_at is None:
                    f_never += 1
                else:
                    age = max(0.0, now - (main_at if main_at is not None else st.markets_at))
                    oldest_age = age if oldest_age is None else max(oldest_age, age)
                    if age <= interval:
                        f_fresh += 1
                    else:
                        f_overdue += 1
                        max_overdue = max(max_overdue, age - interval)
                if started:
                    f_started += 1
                    continue
                if self._priority is not None:
                    overdue = main_at is not None and now - main_at > interval
                    group = groups.setdefault(st.priority, {"fixtures": 0, "awaiting_snapshot": 0, "overdue": 0})
                    group["fixtures"] += 1
                    group["awaiting_snapshot"] += main_at is None
                    group["overdue"] += overdue
                    if ep == "detail":
                        targets.setdefault(st.priority, []).append(interval)
                    if st.detail_at is not None:
                        group_ages.setdefault(st.priority, []).append(now - st.detail_at)
                intervals.append(interval)
                detail_results[st.detail_result[1]] += 1
                hot += st.hot_until > now
                if st.detail_at is not None:
                    with_detail += 1
                    detail_ages.append(now - st.detail_at)
                side_types = self._side_types(st) if (side_on and ep == "detail" and st.priority not in BACKGROUND) else None
                ov_active = ep == "overview" or side_types is not None
                if ov_active:
                    eff_ov = self._overview_at(st)
                    if eff_ov is not None:
                        overview_ages.append(max(0.0, now - eff_ov))
                        if st.overview_at is None or (st.detail_at is not None and st.detail_at > st.overview_at):
                            overview_covered_by_detail += 1
                    if st.overview_at is not None:
                        with_overview += 1
                        overview_raw_ages.append(max(0.0, now - st.overview_at))
                elif st.overview_at is not None:
                    with_overview += 1
                    overview_ineligible_stale += 1
                if main_at is not None:
                    covered += 1
                    main_ages.append(now - main_at)
                    lateness.append((now - main_at) / interval - 1.0)
                else:
                    uncovered.append(st.fixture.id)
                demand += 1.0 / interval if ep == "detail" else 1.0 / (interval * batch)
                if side_types is not None:
                    side = 1.0 / (self._interval(st, "overview", now) * side_batch)
                    side_demand += side
                    demand += side
                if st.fixture.id.startswith(NON_MATCH_PREFIXES):
                    non_match_counts[st.fixture.id.split(":")[1]] += 1
            eligible = f_pre - f_started - unschedulable
            if uncovered:
                reasons += _reason("zápasy ešte nemajú snímku trhov", sorted(uncovered))
            complete = not reasons
            if complete and self._first_complete_at is None:
                self._first_complete_at = now
            demand += self._structure_load()
            capacity = self._capacity_rps(now)
            guaranteed = max([self._round_robin_sec()] + intervals)
            state = self._state(reasons)
            totals = dict(self._totals)
            first_run = self._first_run_at
            gaps: dict[str, list[float]] = {}
            for label, gap in self._diag_gap:
                gaps.setdefault(label, []).append(gap)
            priority_gaps: dict[str, list[float]] = {}
            for label, gap in self._priority_gaps:
                priority_gaps.setdefault(label, []).append(gap)
            for label, group in groups.items():
                group.update(detail_target_sec=_age_stats(targets.get(label, [])),
                             detail_age_sec=_age_stats(group_ages.get(label, [])),
                             detail_refresh_gap_sec=_age_stats(priority_gaps.get(label, [])))
            return {
                "state": state,
                "mode": cfg.mode,
                "markets": {
                    "mode": markets_mode,
                    "configured": cfg.markets,
                    "detail_supported": self._detail_supported,
                    "detail_successes": self._detail_successes,
                    "unsupported_streak": self._detail_unsupported_streak,
                    "last_detail_probe": self._last_detail_probe,
                    "overview_batch": batch,
                    "overview_batch_configured": cfg.overview_batch,
                    "overview_refresh": side_on,
                    "batching_disabled": cfg.overview_batch > 1 and batch == 1,
                    "batching_mismatches": self._batching_mismatches,
                    "total": totals["markets"], "open": totals["markets_open"],
                    "suspended": totals["markets_suspended"], "invalid": totals["markets_invalid"],
                    "side": {
                        "batch": side_batch, "configured": cfg.side_batch,
                        "requests": self._side_requests,
                        "markets": self._side_markets, "outcomes": self._side_outcomes,
                        "markets_per_request": (round(self._side_markets / self._side_requests, 1)
                                                if self._side_requests else None),
                        "outcomes_per_request": (round(self._side_outcomes / self._side_requests, 1)
                                                 if self._side_requests else None),
                        "demand_rps": round(side_demand, 3),
                        "types_filtered": self._overview_types_filter is not None,
                    },
                    "codebook": {
                        "sports": len(self._codebook_sports()),
                        "ok": sum(1 for b in self._codebooks.values() if b.types is not None),
                        "empty": sum(1 for b in self._codebooks.values() if b.types == ()),
                        "failed": sorted(sid for sid, b in self._codebooks.items() if b.error is not None),
                        "failures": sum(b.failures for b in self._codebooks.values()),
                        "ttl": cfg.codebook_ttl,
                    },
                },
                "outcomes": {"total": totals["outcomes"], "open": totals["open"],
                             "suspended": totals["suspended"], "invalid": totals["invalid"]},
                "sports": {
                    "listed": len(self._sports), "with_matches": sum(
                        1 for st in self._sports.values()
                        if st.has_matches and (st.sport.fixtures_count or 0) > 0),
                    "non_match": sum(1 for st in self._sports.values()
                                     if not (st.has_matches and (st.sport.fixtures_count or 0) > 0)),
                    "filtered": sum(1 for st in self._sports.values() if st.filtered),
                    "ok_at": self._sports_ok_at, "error": self._sports_error,
                    "tournaments": {"ok": sport_ok, "failed": len(sport_failed), "pending": len(sport_pending)},
                    "races": {"ok": race_ok, "failed": len(race_failed), "pending": len(race_pending)},
                },
                "tournaments": {
                    "listed": len(self._tournaments), "fetched_ok": t_ok, "failed": t_failed,
                    "pending": t_pending, "never_fetched": t_never, "non_match": t_non_match, "filtered": t_filtered,
                    "srl_excluded": len(self._srl_excluded_tournaments),
                    "partial_listings": sum(ls.error == "partial_listing"
                                            for ts in self._tournaments.values() for ls in ts.branches.values()),
                    "count_mismatches": mismatches, "sport_sums": sport_sums,
                },
                "fixtures": {
                    "known": f_known, "prematch": f_pre, "other_kind": f_other,
                    "prematch_sports": len(pre_sports), "prematch_tournaments": len(pre_tournaments),
                    "never_fetched": f_never, "fresh": f_fresh, "overdue": f_overdue,
                    "max_overdue_sec": max_overdue, "oldest_markets_age_sec": oldest_age,
                    "removed": self._removed_fixtures, "started": f_started,
                    "native_closed": unschedulable,
                    "srl_excluded": len(self._srl_excluded_fixtures),
                    "outrights": non_match_counts["otrt"], "races": non_match_counts["race"],
                },
                "coverage": {
                    "discovery_complete": discovery_complete,
                    "eligible": eligible, "covered": covered,
                    "with_detail": with_detail, "with_overview": with_overview,
                    "detail_results": detail_results,
                    "detail_pct": round(100.0 * with_detail / eligible, 2) if eligible else None,
                    "covered_pct": round(100.0 * covered / eligible, 2) if eligible else None,
                    "first_complete_sec": (round(self._first_complete_at - first_run, 1)
                                           if self._first_complete_at is not None and first_run is not None
                                           else None),
                },
                "freshness": {
                    "main_age_sec": _age_stats(main_ages),
                    "detail_age_sec": _age_stats(detail_ages),
                    "overview_age_sec": _age_stats(overview_ages),
                    "overview_raw_age_sec": _age_stats(overview_raw_ages),
                    "overview_covered_by_detail": overview_covered_by_detail,
                    "overview_ineligible_stale": overview_ineligible_stale,
                    "lateness": percentiles(lateness, digits=2),
                    "full_detail_refresh_sec": (round(max(detail_ages), 1)
                                                if detail_ages and with_detail == eligible else None),
                    # splatného detailu pri výbere (0 = včas) a čakanie nového zápasu na prvý detail
                    "refresh_gap_sec": {label: _age_stats(v) for label, v in sorted(gaps.items())},
                    "queue_delay_sec": _age_stats(list(self._diag_delay)),
                    "first_detail_wait_sec": _age_stats(list(self._diag_first)),
                },
                "schedule": {
                    "workers": self._workers,
                    "in_flight": sum(self._inflight_fx.values()) + len(self._inflight_structure),
                    "demand_rps": round(demand, 3),
                    "capacity_rps": round(capacity, 3) if capacity != INF else None,
                    "overloaded": capacity != INF and demand > capacity * (1 + 1e-9),   # fit = presne kapacita
                    "est_full_detail_pass_sec": (round(eligible / capacity, 1)
                                                 if capacity not in (0, INF) and markets_mode == "detail" else None),
                    "hot": hot, "adaptive": cfg.adaptive, "median_change_rate": self._median_rate,
                    "fit_scale": round(self._fit_scale(now), 3) if self._fit_on() else None,
                    "queue_fit_scale": (round(self._fit_scale(now, scheduling=True), 3)
                                        if self._priority is not None and self._fit_on() else None),
                    "groups": groups,
                    "detail_attempts_by_priority": dict(self._detail_requests_by_priority),
                    "promoted_to_relevant": dict(self._promoted),
                    "overlap": self._overlap.status(now) if self._overlap is not None else None,
                },
                "srl": {
                    "exclusion": cfg.srl_exclusion,
                    "excluded_tournaments": len(self._srl_excluded_tournaments),
                    "excluded_fixtures": len(self._srl_excluded_fixtures),
                },
                "issues": self._issues.as_dict(),
                "invalid": {k: v for k, v in sorted(self._invalid.items())},
                "complete": complete, "reasons": reasons,
                "guaranteed_full_refresh_sec": guaranteed,
                "outdated_skips": self._outdated_skips, "paused_skips": self._paused_skips,
                "http": http_stats,
                "last_cycle": self._last_cycle,
            }

    # ---------------------------------------------------------------- režimy a intervaly
    def _markets_mode(self) -> str:
        """Efektívny režim trhov: 'detail' alebo 'overview'."""
        if self.cfg.mode == "light" or self.cfg.markets == "overview":
            return "overview"
        return "overview" if self._detail_supported is False else "detail"

    def _overview_side_on(self) -> bool:
        """Beží popri detailoch aj typovaný dávkový overview kanál hlavných trhov?"""
        return (self.cfg.overview_refresh and self.cfg.mode == "balanced"
                and self._markets_mode() == "detail" and self._effective_side_batch() >= OVERVIEW_SIDE_MIN_BATCH)

    def _effective_batch(self) -> int:
        return max(1, min(int(self.cfg.overview_batch), self._batch_cap))

    def _effective_side_batch(self) -> int:
        return max(1, min(200, int(self.cfg.side_batch), self._batch_cap))

    def _side_types(self, st: _FixtureState) -> tuple | None:
        """Zoradené overview typy športu zápasu pre typovaný vedľajší kanál; None = bez úspešného codebooku
        alebo bez užitočných (klasifikovaných) typov – taký zápas vedľajší kanál nemá (detail beží ako doteraz)."""
        sid = st.fixture.sport_id or ""
        book = self._codebooks.get(sid)
        if book is None or not book.types:
            return None
        if self._overview_types_filter is None:
            return book.types
        key = (sid, book.types)
        filtered = self._filtered_side_types.get(key)
        if filtered is None:
            filtered = tuple(self._overview_types_filter(sid, book.types))
            self._filtered_side_types[key] = filtered
        return filtered or None
    def _codebook_sports(self) -> set[str]:
        """Športy so známy PREMATCH zápasom – pre ne sa drží codebook overview typov."""
        return {st.fixture.sport_id for st in self._fixtures.values()
                if st.fixture.kind == "PREMATCH" and st.fixture.sport_id}


    def _capacity_rps(self, now: float, nominal: bool = False) -> float:
        """Odhad priepustnosti pruhu: min(1 / interval limitera, workers / latencia p50). Iba odhad pre plán.
        nominal=True počíta s nastaveným `min_interval` a latenciou úspešných čítaní: dočasné spomalenie po 429/503
        ani timeouty výpadku sa do neho nerátajú (inak by `fit` natiahol pásma a s nimi max_age nových kurzov)."""
        cached = self._capacity
        if not nominal and cached is not None and now - cached[0] < CAPACITY_TTL_SEC:
            return cached[1]
        attr = "min_interval" if nominal else "interval"
        interval = float(getattr(self.http, attr, getattr(self.http, "min_interval", 0.5)) or 0.0)
        latency = DEFAULT_LATENCY_SEC
        metrics = getattr(self.http, "metrics", None)
        if callable(metrics):
            p50 = (metrics(window=300.0).get("latency_ok_ms" if nominal else "latency_ms") or {}).get("p50")
            if p50:
                latency = p50 / 1000.0
        workers = min(self._workers, int(getattr(self.http, "max_in_flight", self._workers) or self._workers))
        rate = 1.0 / interval if interval > 0 else INF
        capacity = min(rate, max(1, workers) / max(latency, 0.01))
        if not nominal:
            self._capacity = (now, capacity)
        return capacity

    def _round_robin_sec(self) -> float:
        """Odhad jedného kola obnovy všetkých PRE-MATCH zápasov pri odhadovanej kapacite (nikdy 0).
        Uložené na CAPACITY_TTL_SEC: provider sa pýta pri každom zápase a počítanie je O(počet zápasov)."""
        now = self.clock()
        cached = self._round_robin
        if cached is not None and 0 <= now - cached[0] < CAPACITY_TTL_SEC:
            return cached[1]
        n = sum(1 for st in self._fixtures.values() if st.fixture.kind == "PREMATCH")
        capacity = self._capacity_rps(now)
        value = max(1.0, n / capacity) if capacity not in (0, INF) else max(1.0, n * 0.05)
        self._round_robin = (now, value)
        return value

    def _fit_on(self) -> bool:
        cfg = self.cfg
        return cfg.fit and cfg.mode != "max" and self._markets_mode() == "detail"

    def _structure_load(self) -> float:
        """Očakávané req/s štruktúry. Pri fit sú trhy vždy splatné, takže obnova zoznamov podľa TTL čaká
        na STRUCTURE_DEFER × TTL (simulácia 3 h: skutočne ~0,64 req/s pri odhade TTL ~0,88)."""
        return self._structure_demand() / (STRUCTURE_DEFER if self._fit_on() else 1.0)

    def _structure_demand(self) -> float:
        """Požiadavky/s potrebné na štruktúru (zoznamy športov, turnajov a zápasov podľa TTL)."""
        cfg = self.cfg
        sports = sum(1 for st in self._sports.values() if self._sport_eligible(st))
        sports += sum(1 for st in self._sports.values() if st.races is not None and not st.filtered)
        tournaments = sum(len(ts.branches) for ts in self._tournaments.values() if not ts.filtered)
        return (1.0 / max(cfg.sports_ttl, 1.0) + sports / max(cfg.tournaments_ttl, 1.0)
                + tournaments / max(cfg.matches_ttl, 1.0)
                + len(self._codebook_sports()) / max(cfg.codebook_ttl, 1.0))

    def _adapt(self, st: _FixtureState) -> float:
        """Násobok intervalu detailu podľa rýchlosti zmien voči mediánu (pravidlo odmocniny, 0.5×–2×)."""
        median = self._median_rate
        if not self.cfg.adaptive or not median or st.change_rate is None:
            return 1.0
        if st.change_rate <= 0:
            return ADAPT_MAX
        return min(ADAPT_MAX, max(ADAPT_MIN, math.sqrt(median / st.change_rate)))

    def _interval(self, st: _FixtureState, endpoint: str, now: float, hot: bool = True,
                  scale: float | None = None, side: bool | None = None, adapt: float | None = None) -> float:
        """Perióda obnovy kanála `endpoint` zápasu (s); hot=False ignoruje boost, `scale` nahradí `fit_scale`,
        `side` (prehľad ako vedľajší kanál) nahradí rolu podľa aktuálneho plánu."""
        cfg = self.cfg
        if cfg.mode == "max":
            return self._round_robin_sec()
        if side is None:
            side = self._plan_unit_endpoint(st, now)[0] == "detail"
        side = side and endpoint == "overview"
        seconds = _tier(cfg.overview_tiers if side else cfg.tiers, st.fixture, now)
        if cfg.mode == "light":
            seconds *= 2.0
        if endpoint == "detail":
            if cfg.fit:
                seconds *= self._fit_scale(now) if scale is None else scale
            seconds = min(seconds * (self._adapt(st) if adapt is None else adapt), cfg.max_detail_age)
        if hot and self._overlap is not None and st.priority not in BACKGROUND:
            seconds = float(self._overlap.effective_target_sec(seconds, "FortunaSK", st.fixture.id, now=now))
            if endpoint == "detail":
                seconds = min(seconds, cfg.max_detail_age)
        if hot and not side and st.hot_until > now:
            seconds = min(seconds, cfg.hot_interval)
        return max(seconds, 0.001)
    def _fit_scale(self, now: float, *, scheduling: bool = False) -> float:
        """Násobok pásiem detailu, pri ktorom Σ 1/interval detailu = kapacita − štruktúra − overview/boost.
        Štruktúra je `_structure_load` (pri záťaži odložená obnova); malé prekročenie objavovaním a retry
        vyrovná poradie podľa normalizovaného meškania rovnomerne pre všetkých.
        Pevné pásma pri veľkej ponuke trvalo prekračovali kapacitu (živý test 27. 11.: dopyt 4,77 pri 4 req/s,
        vzdialené zápasy hodinu bez obnovy) a pri malej ponuke nechávali rozpočet nevyužitý. Rovnaký násobok pre
        všetky pásma zachová ich pomer (bližší zápas vždy častejšie). Uložené na CAPACITY_TTL_SEC (O(zápasov))."""
        cached = self._schedule_fit if scheduling else self._fit
        # aj skorší čas (adaptér pýta vek outrightu k jeho štartu) berie aktuálnu mierku – je globálna
        if cached is not None and now - cached[0] < CAPACITY_TTL_SEC:
            return cached[1]
        cfg = self.cfg
        side_on = self._overview_side_on()
        batch = self._effective_batch()
        side_batch = self._effective_side_batch()
        bases: list[float] = []                          # bázy detailu (pásmo × adaptácia) pred mierkou
        other = 0.0
        for st in self._fixtures.values():
            if st.fixture.kind != "PREMATCH" or self._started(st.fixture, now):
                continue
            if scheduling and not self._market_schedulable(st.fixture, now):
                continue
            if self._plan_unit_endpoint(st, now)[0] == "detail":
                if scheduling and st.priority in BACKGROUND:
                    other += 1 / BACKGROUND_DUE_SEC
                    continue
                if st.hot_until > now:                   # boost (surebet): pevne hot_interval, mierka naň nepôsobí
                    other += 1.0 / max(cfg.hot_interval, 0.001)
                else:
                    bases.append(max(_tier(cfg.tiers, st.fixture, now) * self._adapt(st), 0.001))
                if side_on and self._side_types(st) is not None:
                    other += 1.0 / (self._interval(st, "overview", now) * side_batch)
            else:                                        # prehľad ako hlavný kanál: rovnako ako dopyt v status()
                other += 1.0 / (self._interval(st, "overview", now) * batch)
        # Nominálna kapacita: pri pauze/spomalení po 429/503 by sa inak natiahol plán aj `max_age` a scanner by
        # počas výpadku bral staré kurzy ako platné (simulácia 10 min 503: vek p50 2 000 s, 0 nepoužiteľných).
        capacity = self._capacity_rps(now, nominal=not scheduling)
        if not bases or capacity in (0, INF):
            scale = 1.0
        else:
            budget = max(capacity - self._structure_load() - other, 0.1 * capacity)
            scale = _fit_scale_capped(bases, budget, cfg.max_detail_age)
        if scheduling:
            self._schedule_fit = (now, scale)
        else:
            self._fit = (now, scale)
        return scale

    @staticmethod
    def _overview_at(st: _FixtureState) -> float | None:
        """Čas poslednej snímky hlavných trhov (detail ich obsahuje tiež)."""
        if st.overview_at is None:
            return st.detail_at
        return st.overview_at if st.detail_at is None else max(st.overview_at, st.detail_at)

    @staticmethod
    def _started(fx: Fixture, now: float) -> bool:
        return (not fx.id.startswith(NON_MATCH_PREFIXES)
                and fx.start_ms is not None and fx.start_ms / 1000.0 <= now)

    def _market_schedulable(self, fx: Fixture, now: float) -> bool:
        return (fx.kind == "PREMATCH" and not self._started(fx, now)
                and fx.has_markets is not False and fx.status in (None, "ACTIVE"))

    def _refresh_tier(self, st: _FixtureState, now: float) -> int:
        if st.hot_until > now:
            return 0
        snap = self._overlap.active_snapshot(now) if self._overlap else None
        if not snap or not (entries := snap.books.get("FortunaSK")):
            return 1
        entry = entries.get(st.fixture.id)
        if entry and entry.active_arb_candidate:
            return 0
        return 1 if entry and entry.refresh_priority else 2

    def _scheduled_interval(self, st: _FixtureState, endpoint: str, now: float) -> float:
        if self._priority is None or endpoint != "detail" or self.cfg.mode == "max":
            return self._interval(st, endpoint, now)
        if st.priority in BACKGROUND:
            return BACKGROUND_DUE_SEC
        if self._refresh_tier(st, now) == 2:
            return float(self.cfg.max_detail_age)
        scale = self._fit_scale(now, scheduling=True) if self.cfg.fit else None
        interval = self._interval(st, endpoint, now, scale=scale)
        policy = self.cfg.freshness
        if policy is not None and policy.mode == UNIFIED_300S_MODE and st.priority == "relevant":
            entry = self._overlap.entry("FortunaSK", st.fixture.id, now) if self._overlap else None
            matched = bool(entry and entry.refresh_priority)
            start = st.fixture.start_ms
            target = policy.refresh_target_for(start / 1000 if start is not None else None, now, matched=matched)
            return min(interval, target)
        return interval

    def _classify_priority(self, st: _FixtureState) -> None:
        if self._priority is None:
            return
        priority, st.relevant_detail_at = self._priority(st.fixture, st.markets)
        if (priority != "relevant" and st.detail_at is None
                and self.cfg.markets != "overview" and self.cfg.mode != "light"):
            priority = "classification"       # čiastočný prehľad nepreukazuje, že ďalšie trhy nie sú podporované
        if priority != st.priority:
            if st.priority in BACKGROUND and priority == "relevant":
                self._promoted[st.priority] += 1
            st.priority = priority
            self._rank_dirty = True

    def _plan_unit_endpoint(self, st: _FixtureState, now: float) -> tuple[str, bool]:
        """(endpoint hlavného kanála, je to ojedinelý probe detailu po globálnom prepnutí na prehľad)?"""
        if self.cfg.mode == "light" or self.cfg.markets == "overview":
            return "overview", False
        if self._detail_supported is False:
            # globálne prepnuté na prehľad: jeden probe detailu raz za detail_reprobe_sec
            last = self._last_detail_probe
            if last is None or now - last >= self.cfg.detail_reprobe_sec:
                return "detail", True
            return "overview", False
        if st.prefer_overview_until > now:
            return "overview", False
        return "detail", False

    def _sport_eligible(self, st: _SportState) -> bool:
        return (not st.filtered and (st.sport.fixtures_count or 0) > 0
                and any(f in st.sport.features for f in ("MATCHES", "OUTRIGHTS")))

    def _state(self, reasons: list[str]) -> str:
        if self.http.paused():
            return "PAUSED"
        if self._sports_ok_at is None:
            return "ERROR" if self._sports_attempt_at is not None else "DEGRADED"
        if not self._fixtures and self._ok_structure_runs == 0 and self._fail_structure_runs > 0:
            return "ERROR"
        return "DEGRADED" if reasons else "OK"

    # ---------------------------------------------------------------- plánovanie
    @staticmethod
    def _structure_due(ok_at: float | None, next_due: float, retry_at: float, error: str | None,
                       now: float) -> bool:
        """Splatnosť štruktúrnej požiadavky: nikdy sa neopakuje hneď po zlyhaní (retry_at)."""
        if error is not None:
            return now >= retry_at
        return True if ok_at is None else now >= next_due

    def _listing_due(self, ls: _Listing, count: int | None, now: float) -> tuple[bool, bool]:
        changed = count is not None and ls.fetched_count is not None and count != ls.fetched_count
        due = now >= ls.retry_at and (changed or ls.ok_at is None or now >= ls.next_due or ls.error is not None)
        return due, changed

    def _structure_tasks(self, now: float, limit: int, refresh_limit: int | None = None) -> tuple[list[_Task], int]:
        """(úlohy, z toho obnov). Objavovanie (prvé načítanie, chyba, zmena počtu zápasov, vynútené znovunačítanie
        po štarte zápasu) má vždy prednosť. Obyčajná obnova podľa TTL ide od najstaršej splatnosti; s
        `refresh_limit` (splatné trhy čakajú) len zoznamy staršie ako DEFER × TTL a najviac `refresh_limit`."""
        if limit <= 0:
            return [], 0
        discovery: list[_Task] = []
        refresh: list[tuple[float, _Task]] = []
        busy = self._inflight_structure
        cfg = self.cfg

        def add(task: _Task, ok_at: float | None, error: str | None, next_due: float, ttl: float,
                changed: bool = False) -> None:
            if ok_at is None or error is not None or changed or next_due < ok_at + ttl:
                discovery.append(task)
            elif refresh_limit is None or now - ok_at >= ttl * STRUCTURE_DEFER:
                refresh.append((next_due, task))

        due = min(self._sports_next_due, self._sports_recheck_at)
        if ("sports", None) not in busy and self._structure_due(
                self._sports_ok_at, due, self._sports_retry_at, self._sports_error, now):
            add(_Task("sports"), self._sports_ok_at, self._sports_error, due, cfg.sports_ttl,
                now >= self._sports_recheck_at)
        for sid in self._sport_order:
            st = self._sports[sid]
            if self._sport_eligible(st) and ("tournaments", sid) not in busy:
                due = min(st.next_due, st.recheck_at)
                if self._structure_due(st.ok_at, due, st.retry_at, st.error, now):
                    add(_Task("tournaments", sid), st.ok_at, st.error, due, cfg.tournaments_ttl,
                        now >= st.recheck_at)
            ls = st.races
            if not st.filtered and ls is not None and ("races", sid) not in busy:
                due, changed = self._listing_due(ls, st.sport.fixtures_count, now)
                if due:
                    add(_Task("races", sid), ls.ok_at, ls.error, ls.next_due, cfg.tournaments_ttl, changed)
        for tid in sorted(self._tournaments):
            ts = self._tournaments[tid]
            if ts.filtered:
                continue
            for kind, ls in ts.branches.items():
                if (kind, tid) in busy:
                    continue
                due, changed = self._listing_due(ls, ts.tournament.fixtures_count, now)
                if due:
                    add(_Task(kind, tid), ls.ok_at, ls.error, ls.next_due, cfg.matches_ttl, changed)
        for sid in sorted(self._codebook_sports()):
            book = self._codebooks.setdefault(sid, _Codebook())
            if ("codebook", sid) not in busy and self._structure_due(book.ok_at, book.next_due, book.retry_at,
                                                                     book.error, now):
                add(_Task("codebook", sid), book.ok_at, book.error, book.next_due, cfg.codebook_ttl)
        out = discovery[:limit]
        room = limit - len(out) if refresh_limit is None else min(limit - len(out), refresh_limit)
        refresh.sort(key=lambda r: r[0])
        taken = [task for _due, task in refresh[:max(0, room)]]
        return out + taken, len(taken)

    def _structure_budget(self, now: float) -> float:
        """Žetóny na obnovu štruktúry pri splatných trhoch (dopĺňajú sa rýchlosťou SLACK × dopyt štruktúry)."""
        last = self._structure_tokens_at
        if last is not None:
            rate = self._structure_demand() * STRUCTURE_SLACK
            self._structure_tokens = min(STRUCTURE_BURST, self._structure_tokens + max(0.0, now - last) * rate)
        self._structure_tokens_at = now
        return self._structure_tokens

    def _take_tasks(self, now: float, slots: int, until_idle: bool = True) -> list[_Task]:
        """Ďalšie úlohy do voľných miest okna; označí ich ako rozpracované."""
        with self._lock:
            tasks: list[_Task] = []
            while self._urgent and len(tasks) < slots:
                task = self._urgent.popleft()
                fid = task.fixtures[0]
                st = self._fixtures.get(fid)
                if st is not None and self._market_schedulable(st.fixture, now) and not self._inflight_fx[fid]:
                    tasks.append(task)
                    self._inflight_fx[fid] += 1  # rezervuj ešte pred výberom detailov aj dopĺňaním dávok
            urgent_count = len(tasks)
            structure, refreshed = self._structure_tasks(now, slots - len(tasks),
                                                         int(self._structure_budget(now)))
            tasks += structure
            self._inflight_structure.update((t.kind, t.key) for t in structure)
            if len(tasks) < slots:
                tasks += self._market_tasks(now, slots - len(tasks))
                if (not tasks and not until_idle and self.cfg.mode == "max" and self._cycle_seen
                        and not self._inflight_fx):
                    self._cycle_seen = set()             # priebežný beh: ďalšie kolo round robinu
                    self._rank_dirty = True
                    tasks += self._market_tasks(now, slots)
            if len(tasks) < slots:                       # trhy nič nepotrebujú: obnova štruktúry bez stropu
                idle, more = self._structure_tasks(now, slots - len(tasks))
                tasks += idle
                refreshed += more
                # Zvyšok poradia až po katalógu. Neprepočítaj ho pred zápisom in-flight.
                if len(tasks) < slots and self._rank_pos < len(self._rank):
                    tasks += self._market_tasks(now, slots - len(tasks), spare=True)
            self._structure_tokens = max(0.0, self._structure_tokens - refreshed)
            for index, task in enumerate(tasks):
                if task.kind in STRUCTURE:
                    self._inflight_structure.add((task.kind, task.key))
                else:
                    side = set()
                    for fid in task.fixtures:
                        if index >= urgent_count:
                            self._inflight_fx[fid] += 1
                        st = self._fixtures.get(fid)
                        if st is not None:
                            st.last_attempt_at = now
                            if task.kind == "detail":
                                self._detail_requests_by_priority[st.priority] += 1
                            if task.kind == "overview" and self._plan_unit_endpoint(st, now)[0] == "detail":
                                side.add(fid)
                    task.side = frozenset(side)
            return tasks

    def _market_tasks(self, now: float, limit: int, *, spare: bool = False) -> list[_Task]:
        if limit <= 0:
            return []
        exhausted = self._rank_pos >= len(self._rank)
        if not spare and (self._rank_dirty or now - self._rank_at >= RANK_TTL_SEC
                          or (exhausted and now > self._rank_at)):
            self._rebuild_rank(now)
        out: list[_Task] = []
        batch = self._effective_batch()
        while len(out) < limit:
            picked = self._next_entry(now, spare)
            if picked is None:
                break
            st, channel = picked
            fid = st.fixture.id
            if channel == "side":
                endpoint, probe = "overview", False
            else:
                endpoint, probe = self._plan_unit_endpoint(st, now)
                if probe:
                    self._last_detail_probe = now
                if endpoint == "detail":
                    if st.detail_at is None:
                        self._diag_first.append(max(0.0, now - st.seen_at))
                    else:
                        self._diag_delay.append(max(0.0, now - st.detail_at - self._scheduled_interval(st, "detail", now)))
            self._rank_taken.add((fid, channel))
            if self.cfg.mode == "max":
                self._cycle_seen.add(fid)
            if endpoint == "overview":
                if channel == "side":
                    types = tuple(self._side_types(st) or ())
                    if not types or len(types) > self.cfg.side_type_cap:
                        continue                     # bez codebooku alebo únia presiahne cap aj samostatne – detail beží
                    size = self._effective_side_batch()
                    type_union = set(types)
                    group = [fid] + (self._fill_group(now, size - 1, {fid}, "side", type_union) if size > 1 else [])
                    out.append(_Task("overview", fixtures=tuple(group), types=tuple(sorted(type_union))))
                else:
                    size = batch
                    group = [fid] + (self._fill_group(now, size - 1, {fid}, "main", None) if size > 1 else [])
                    out.append(_Task("overview", fixtures=tuple(group)))
            else:
                out.append(_Task(endpoint, fixtures=(fid,), probe=probe))
            if spare and (entry := self._fast_overlap(st, now, side=channel == "side")):
                self._bonus_sent.append(now)
                if endpoint == "detail" and entry.active_arb_candidate:
                    self._active_sent.append(now)
        return out

    def _next_entry(self, now: float, spare: bool) -> tuple[_FixtureState, str] | None:
        """Najvyššie zoradený kandidát, ktorý je stále splatný a nie je rozpracovaný."""
        while self._rank_pos < len(self._rank):
            prio, fid, channel = self._rank[self._rank_pos]
            if prio[0] == 3 and not spare:
                break
            self._rank_pos += 1
            st = self._valid_entry(fid, channel, now)
            if st is not None:
                return st, channel
        return None

    def _valid_entry(self, fid: str, channel: str, now: float, fill: bool = False) -> _FixtureState | None:
        if (fid, channel) in self._rank_taken:
            return None
        st = self._fixtures.get(fid)
        if st is None or not self._market_schedulable(st.fixture, now):
            return None
        if self._inflight_fx[fid]:
            self._rank_dirty = True                      # po dokončení treba kandidátov prepočítať
            return None
        if self.cfg.mode == "max" and fid in self._cycle_seen:
            return None
        # Jeden zápas naraz iba v jednej úlohe, aj keď je splatný v oboch kanáloch.
        if (self.cfg.freshness is not None and self.cfg.freshness.mode == UNIFIED_300S_MODE
                and (fid, "side" if channel == "main" else "main") in self._rank_taken):
            self._rank_dirty = True
            return None
        if fill:
            return st
        if channel == "side":
            return st if self._side_prio(st, now)[0] == "rank" else None
        return st if self._main_prio(st, now) is not None else None

    def _fill_group(self, now: float, need: int, taken: set[str], kind: str,
                    type_union: set[str] | None) -> list[str]:
        """Doplní dávku overview rovnakého druhu (`kind`): najprv splatní kandidáti, potom tí, ktorým uplynula
        polovica intervalu. Vedľajšia dávka najprv zoskupí zápasy rovnakého športu (0 nových typov v `type_union`),
        až potom dopĺňa iné športy do `side_type_cap`; hlavná dávka mieša len hlavné zápasy."""
        out: list[str] = []
        rank = self._rank
        fill = self._rank_fill
        if kind == "side" and type_union is not None:
            # 1. priechod: rovnaký šport / podmnožina typov (nepridáva cudzie marketTypeIds do jednej dávky)
            for idx in range(self._rank_ov_pos, len(rank)):
                if len(out) >= need:
                    return out
                _prio, fid, channel = rank[idx]
                if channel != "side" or fid in taken:
                    continue
                st = self._valid_entry(fid, channel, now)
                if st is None:
                    continue
                types = self._side_types(st)
                if types is None or not set(types).issubset(type_union):
                    continue
                out.append(fid)
                taken.add(fid)
                self._rank_taken.add((fid, channel))
                if self.cfg.mode == "max":
                    self._cycle_seen.add(fid)
            for idx in range(self._rank_fill_pos, len(fill)):
                if len(out) >= need:
                    return out
                _prio, fid, channel = fill[idx]
                if fid in taken:
                    continue
                st = self._valid_entry(fid, channel, now, fill=True)
                if st is None:
                    continue
                types = self._side_types(st)
                if types is None or not set(types).issubset(type_union):
                    continue
                out.append(fid)
                taken.add(fid)
                self._rank_taken.add((fid, channel))
        while self._rank_ov_pos < len(rank) and len(out) < need:
            _prio, fid, channel = rank[self._rank_ov_pos]
            self._rank_ov_pos += 1                       # detailové položky ostávajú pre _next_entry (vlastný ukazovateľ)
            st = None if fid in taken else self._valid_entry(fid, channel, now)
            if st is None:
                continue
            if channel == "main" and self._plan_unit_endpoint(st, now) != ("overview", False):
                continue
            if kind == "side":
                if channel != "side":
                    continue                           # hlavné zápasy do hlavných dávok – zmiešanie by pokazilo cap
                types = self._side_types(st)
                if types is None or len(type_union | set(types)) > self.cfg.side_type_cap:
                    continue
                type_union.update(types)
            elif channel != "main":
                continue                               # vedľajšie zápasy si nesú vlastné typované dávky
            out.append(fid)
            taken.add(fid)
            self._rank_taken.add((fid, channel))
            if self.cfg.mode == "max":
                self._cycle_seen.add(fid)
        while kind == "side" and self._rank_fill_pos < len(fill) and len(out) < need:
            _prio, fid, channel = fill[self._rank_fill_pos]
            self._rank_fill_pos += 1
            st = None if fid in taken else self._valid_entry(fid, channel, now, fill=True)
            if st is None:
                continue
            types = self._side_types(st)
            if types is None or len(type_union | set(types)) > self.cfg.side_type_cap:
                continue
            type_union.update(types)
            out.append(fid)
            taken.add(fid)
            self._rank_taken.add((fid, channel))
        return out

    def _fast_overlap(self, st: _FixtureState, now: float, *, side: bool = False) -> OverlapEntry | None:
        policy = self.cfg.freshness
        if self._ttl_pressure or self._overlap is None or st.priority != "relevant" or policy is None:
            return None
        # Rezervuj 1,5 kola detailov za TTL. Počítaj úspešné trhové požiadavky
        # po katalógu, nie ID v dávke. Bonus účtuj už pri výbere, aj keď zlyhá.
        for window in (self._market_ok, self._bonus_sent, self._active_sent):
            while window and window[0] <= now - SPARE_WINDOW_SEC:
                window.popleft()
        # Aj pozadie spotrebuje sloty. Pod 2,5 meraného kola nestačí rezerva na jeho obnovu.
        one_pass = SPARE_WINDOW_SEC * self._detail_count / policy.candidate_ttl_sec
        if len(self._market_ok) < 2.5 * one_pass:
            return None
        spare = len(self._market_ok) - 1.5 * one_pass
        if len(self._bonus_sent) + 1 > spare:
            return None
        entry = self._overlap.entry("FortunaSK", st.fixture.id, now)
        if entry and entry.identity_provenance in PROVENANCE_VERIFIED and entry.compatible_market_families > 0:
            # Aktívne detaily nemajú vyčerpať všetko, ostatní nechajú priestor na jeden zápas každých 5 s.
            if entry.active_arb_candidate and not side:
                # Rozlož limit detailov na 5 s okná, nie na jedinú vlnu za 120 s.
                burst = max(1, int(spare * 5 / (3 * SPARE_WINDOW_SEC)))
                if len(self._active_sent) >= burst and self._active_sent[-burst] > now - 5:
                    return None
                return entry if len(self._active_sent) < max(3, spare / 3) else None
            held = max(0, min(SPARE_WINDOW_SEC // 5, int(spare / 3)) - len(self._active_sent))
            if len(self._bonus_sent) + 1 <= spare - held:
                return entry
        return None

    def _main_prio(self, st: _FixtureState, now: float) -> tuple | None:
        """Jednotné termíny (-1), prvé snímky (0), obnovy (1), staré pozadie (2), voľná kapacita (3)."""
        endpoint, _probe = self._plan_unit_endpoint(st, now)
        start = float(st.fixture.start_ms) if st.fixture.start_ms is not None else INF
        if endpoint == "detail":
            at, retry = st.detail_at, st.detail_retry_at
        else:
            at, retry = self._overview_at(st), st.overview_retry_at
        if now < retry:
            return None
        # aditívny prehľad bez detailu potvrdzuje len trhy, nie zápas -> hlavný kanál ostáva "prvá snímka"
        if at is None or (endpoint == "overview" and st.markets_at is None):
            if self.cfg.freshness is not None and self.cfg.freshness.mode == UNIFIED_300S_MODE and endpoint == "detail":
                return (-1, st.seen_at, start)  # prvý detail nesmie pri trvalom tlaku čakať za každou obnovou
            return (0, 1, start)
        if self.cfg.mode == "max":
            return (1, at, start)
        policy = self.cfg.freshness
        spare = (policy is not None and policy.mode == UNIFIED_300S_MODE
                 and endpoint == "detail" and self._fit_on())
        if endpoint == "detail" and st.priority in BACKGROUND and not st.prefer_overview_until:
            age = now - at
            if age >= BACKGROUND_DUE_SEC:
                return (-1, at + BACKGROUND_DUE_SEC, start)
            if age >= BACKGROUND_SPARE_SEC:
                return (2, at, start)
            if spare and age >= policy.refresh_targets_sec["unmatched_bg"]:
                return (3, 2, at + policy.refresh_targets_sec["unmatched_bg"], start)
            return None
        interval = self._scheduled_interval(st, endpoint, now)
        if endpoint == "detail" and st.relevant_detail_at is not None:
            deadline = st.relevant_detail_at + interval
            if now >= deadline:
                return (-1, deadline, start)
        if (endpoint == "detail" and self.cfg.freshness is not None
                and self.cfg.freshness.mode == UNIFIED_300S_MODE and now >= at + interval):
            return (-1, at + interval, start)
        late = (now - at) / interval - 1.0
        if endpoint == "detail" and st.prefer_overview_until:
            late = max(late, 0.0)                        # cooldown po 404 vypršal: detail skúsiť hneď, kurzy prehľadu starnú
        # Až po riadnych termínoch a katalógu: kandidát, typovaná dávka, ostatné detaily.
        if spare and st.priority == "relevant" and late < 0:
            entry = self._fast_overlap(st, now)
            if entry and entry.active_arb_candidate and now >= at + 5:
                return (3, 0, at + 5, start)
            # Voľný slot po katalógu: najprv dokonči blízky termín, až potom bežné bonusy.
            deadline = at + interval
            if deadline - now <= min(5.0, interval / 10):
                return (3, 1, deadline, start)
            # Častejšie celé detaily by znovu prenášali aj stovky nezmenených vedľajších trhov.
            ready = at + (55.0 if entry else max(60.0, interval / 2))
            if now >= ready:
                return (3, 2, ready, start)
        return (1, -late, start) if late >= 0 else None

    def _side_prio(self, st: _FixtureState, now: float) -> tuple[str | None, tuple | None]:
        """Priorita overview kanála popri detailoch: ('rank', prio) splatné, ('fill', prio) do dávky, (None, None)."""
        if st.priority == "unsupported_sport":
            return None, None
        if self._side_types(st) is None:
            return None, None                      # bez úspešného codebooku športu vedľajší kanál nebeží
        if now < st.overview_retry_at:
            return None, None
        start = float(st.fixture.start_ms) if st.fixture.start_ms is not None else INF
        at = self._overview_at(st)
        if st.priority == "unsupported_markets":
            # Podporovaný šport môže pridať nový trh; obsadí len voľné miesto v cudzej dávke.
            if at is None or now - at >= (1 - PIGGYBACK) * self._interval(st, "overview", now):
                return "fill", (1.0, start)
            return None, None
        if at is None:
            return "rank", (0, 0, start)
        interval = self._interval(st, "overview", now)
        if self.cfg.freshness is not None and self.cfg.freshness.mode == UNIFIED_300S_MODE and now >= at + interval:
            return "rank", (-1, at + interval, start)  # dávka aj detail súťažia podľa skutočnej splatnosti
        if (self.cfg.fit and self.cfg.freshness is not None and self.cfg.freshness.mode == UNIFIED_300S_MODE
                and now >= at + 6 and self._fast_overlap(st, now, side=True)):
            if now >= at + 7:
                return "rank", (3, 1, at + 7, start)
            return "fill", (0.0, start)
        late = (now - at) / interval - 1.0
        if late >= 0:
            return "rank", (1, -late, start)
        if late >= -PIGGYBACK:
            return "fill", (-late, start)
        return None, None

    def _rebuild_rank(self, now: float) -> None:
        """Zoradí kandidátov trhových úloh (O(počet zápasov), preto najviac raz za RANK_TTL_SEC)."""
        ranked: list[tuple] = []
        fill: list[tuple] = []
        rates: list[float] = []
        side_on = self._overview_side_on()
        policy = self.cfg.freshness
        self._ttl_pressure = False
        self._detail_count = 0
        if policy and self._overlap:
            for st in self._fixtures.values():
                if (not self._market_schedulable(st.fixture, now)
                        or self._plan_unit_endpoint(st, now)[0] != "detail"):
                    continue
                self._detail_count += 1
                if (st.priority not in BACKGROUND and st.detail_at is not None
                        and now - st.detail_at >= policy.candidate_ttl_sec - 35):
                    self._ttl_pressure = True
        for st in self._fixtures.values():
            if st.fixture.kind != "PREMATCH":
                continue
            if self._started(st.fixture, now):
                self._note_started(st, now)
                continue
            if st.change_rate is not None:
                rates.append(st.change_rate)
            if not self._market_schedulable(st.fixture, now):
                continue
            fid = st.fixture.id
            if self._inflight_fx[fid] or (self.cfg.mode == "max" and fid in self._cycle_seen):
                continue
            prio = self._main_prio(st, now)
            if prio is not None:
                ranked.append((prio + (fid,), fid, "main"))
            # Pri jednotnej politike typovaná dávka súťaží vlastným termínom aj so splatným detailom.
            if (side_on and self._plan_unit_endpoint(st, now)[0] == "detail"
                    and (prio is None or prio[0] == 0
                         or (self.cfg.freshness is not None and self.cfg.freshness.mode == UNIFIED_300S_MODE))):
                kind, side = self._side_prio(st, now)
                if kind == "rank":
                    ranked.append((side + (fid,), fid, "side"))
                elif kind == "fill" and (prio is None or prio[0] != -1):
                    fill.append((side + (fid,), fid, "side"))
        # Rezerva (3) zostáva za katalógom. Pred bežnými obnovami ide splatný prekryv.
        if self._overlap and self._overlap.active_snapshot(now):
            ranked.sort(key=lambda r: (r[0][0] == 3, self._refresh_tier(self._fixtures[r[1]], now), r[0]))
        else:
            ranked.sort()
        fill.sort()
        self._rank, self._rank_fill = ranked, fill
        self._rank_pos = self._rank_ov_pos = self._rank_fill_pos = 0
        self._rank_taken = set()
        self._rank_at = now
        self._rank_dirty = False
        if self.cfg.adaptive and len(rates) >= ADAPT_MIN_SAMPLES:
            rates.sort()
            self._median_rate = rates[len(rates) // 2] or None
        else:
            self._median_rate = None

    def _note_started(self, st: _FixtureState, now: float) -> None:
        """Okolo plánovaného štartu over nadradený zoznam; zápas sám na LIVE nepreznačuj."""
        self._relist_soon(st, st.fixture.start_ms / 1000.0, now)

    def _relist_soon(self, st: _FixtureState, since: float, now: float | None = None) -> None:
        """Ak je zoznam zápasov turnaja starší než udalosť `since`, načíta sa hneď znova."""
        fid = st.fixture.id
        if fid.startswith("ufo:race:"):
            ss = self._sports.get(st.fixture.sport_id)
            ls = ss.races if ss is not None else None
        else:
            ts = self._tournaments.get(st.fixture.tournament_id)
            kind = "outrights" if fid.startswith("ufo:otrt:") else "matches"
            ls = ts.branches.get(kind) if ts is not None else None
        if ls is not None and ls.ok_at is not None and ls.ok_at < since:
            ls.next_due = min(ls.next_due, since if now is None else now)

    def _release_fixtures(self, fids: Iterable[str]) -> None:
        for fid in fids:
            self._inflight_fx[fid] -= 1
            if self._inflight_fx[fid] <= 0:
                del self._inflight_fx[fid]

    def _executor(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._pool is None:
                self._pool = ThreadPoolExecutor(max_workers=self._workers, thread_name_prefix="fortuna-pm")
            return self._pool

    def _execute(self, task: _Task):
        """Vykoná požiadavku úlohy (pracovné vlákno; stav enginu nemení)."""
        if task.kind == "sports":
            return self.http.get(SPORTS_PATH, {"timeFilter": "all"}, endpoint="sports")
        if task.kind == "tournaments":
            return self.http.get(TOURNAMENTS_PATH.format(sid=task.key), {"categories": "true", "timeFilter": "all"},
                                 endpoint="tournaments")
        if task.kind in TOURNAMENT_BRANCHES:
            return self.http.get(TOURNAMENT_BRANCHES[task.kind].format(tid=task.key),
                                 {"timeFilter": "all"}, endpoint=task.kind)
        if task.kind == "races":
            return self.http.get(RACES_PATH.format(sid=task.key), {"timeFilter": "all"}, endpoint=task.kind)
        if task.kind == "codebook":
            return self.http.get(CODEBOOK_PATH.format(sid=task.key), {"timeFilter": "all"}, endpoint="codebook")
        return self._fetch_unit(task)

    def _finish(self, task: _Task, fut: Future, report: dict) -> bool:
        """Aplikuje výsledok dokončenej úlohy v riadiacom vlákne; True = zmenili sa trhy."""
        try:
            result = fut.result()
        except Exception:  # noqa: BLE001 – chyba v úlohe nesmie zastaviť plánovač ani nechať kľúč „rozpracovaný“
            log.exception("Fortuna PREMATCH: úloha %s %s zlyhala", task.kind, task.key or task.fixtures[:3])
            result = None
        with self._lock:
            if task.kind in STRUCTURE:
                self._inflight_structure.discard((task.kind, task.key))
            else:
                self._release_fixtures(task.fixtures)
        if task.kind in STRUCTURE:
            if result is None:
                result = Result(False, error="internal_error", started_at=self.clock(), finished_at=self.clock())
            self._apply_structure(task, result, report)
            with self._lock:
                self._rank_dirty = True
            return False
        if result is None:
            now = self.clock()
            result = ([_FetchOutcome(fid, False, (), task.kind, now, now, "internal_error")
                       for fid in task.fixtures], [])
        outcomes, mismatch_ids = result
        if any(o.coop_refused for o in outcomes):
            report["stopped"] = "standby"
        if task.types and len(task.fixtures) > 50 and (mismatch_ids or any(
                o.error in ("http_400", "http_413", "http_414", "http_431", "too_large", "invalid_payload",
                            "invalid_json", "missing_key")
                for o in outcomes)):
            with self._lock:
                self._batch_cap = min(self._batch_cap, 50)
                self._rank_dirty = True
            # Nevyvolaj až 200 okamžitých individuálnych sond. Chýbajúce ID
            # ostanú nepotvrdené a vrátia sa do riadneho plánu menších dávok.
            if mismatch_ids:
                report["batching_mismatches"] += 1
                self._batching_mismatches += 1
                mismatch_ids = []
        report["markets"]["units"] += 1
        report["markets"]["fixtures"] += len(task.fixtures)
        if mismatch_ids:
            # chýbajúci kľúč môže byť zápas, ktorý medzitým zmizol: overí sa samostatnou požiadavkou a dávka sa
            # zmenší, až keď samostatná odpoveď kľúč obsahuje (dávka teda naozaj vynechala existujúci zápas)
            report["batching_mismatches"] += 1
            with self._lock:
                self._batching_mismatches += 1
                serial = self._batching_mismatches
                self._mismatch_sizes[serial] = len(task.fixtures)
                for fid in mismatch_ids:
                    self._urgent.append(_Task("overview", key=serial, fixtures=(fid,), probe=True, types=task.types))
        if task.kind == "overview" and task.types:
            with self._lock:
                self._side_requests += 1
        for o in outcomes:
            o.side = o.endpoint == "overview" and o.fixture_id in task.side
        applied, failed, skipped = self._apply_outcomes(outcomes)
        if applied and applied == len(task.fixtures):
            self._market_ok.append(self.clock())
        report["markets"]["applied"] += applied
        report["markets"]["failed"] += failed
        report["markets"]["skipped_outdated"] += skipped
        if task.kind == "overview" and task.probe and any(o.ok for o in outcomes):
            self._shrink_batch(int(task.key or 0))
        return applied > 0

    # ---------------------------------------------------------------- štruktúra
    def _apply_structure(self, task: _Task, res: Result, report: dict) -> None:
        """Aplikuje odpoveď štruktúrnej úlohy (riadiace vlákno)."""
        if self._paused_result(res, report):
            return
        kind, key = task.kind, str(task.key) if task.key is not None else None
        if kind == "sports":
            if res.ok and isinstance(res.data, list):
                with self._lock:
                    complete = self._apply_sports(res.data, res.finished_at)
                    if complete:
                        self._ok_structure_runs += 1
                    else:
                        self._fail_structure_runs += 1
                report["structure"]["sports" if complete else "failures"] += 1
            else:
                self._fail_sports(res)
                report["structure"]["failures"] += 1
            return
        if kind == "tournaments":
            if res.ok and isinstance(res.data, dict) and isinstance(res.data.get("tournaments"), list):
                with self._lock:
                    complete = self._apply_tournaments(key, res.data, res.finished_at)
                    if complete:
                        self._ok_structure_runs += 1
                    else:
                        self._fail_structure_runs += 1
                report["structure"]["tournaments" if complete else "failures"] += 1
            else:
                self._fail_tournaments(key, res)
                report["structure"]["failures"] += 1
            return
        if kind == "codebook":
            with self._lock:
                if self._apply_codebook(key, res):
                    self._ok_structure_runs += 1
                    report["structure"]["codebook"] += 1
                else:
                    self._fail_structure_runs += 1
                    report["structure"]["failures"] += 1
            return
        with self._lock:
            if self._apply_listing(kind, key, res):
                self._ok_structure_runs += 1
                report["structure"][kind] += 1
            else:
                self._fail_structure_runs += 1
                report["structure"]["failures"] += 1

    def _paused_result(self, res: Result, report: dict) -> bool:
        """Pauza (403/429) alebo práve začatá pauza: nič sa nemení, cyklus sa zastaví."""
        if getattr(res, "coop_refused", False) and not self.http.paused():
            report["stopped"] = "standby"
            return True
        if res.error in ("paused", "blocked") or self.http.paused():
            report["stopped"] = "paused"
            report["paused"] = True
            return True
        return False

    def _apply_sports(self, data: list, finished_at: float) -> bool:
        parsed: list[Sport] = []
        for d in data:
            sport = parse_sport(d)
            if sport is None:
                self._invalid["sports"] += 1
            else:
                parsed.append(sport)
        new_ids = {s.id for s in parsed}
        complete = len(new_ids) == len(data)
        if complete:
            for sid in self._sports.keys() - new_ids:
                st = self._sports.pop(sid)
                self._drop_sport_tournaments(sid, st)
        for sport in parsed:
            st = self._sports.get(sport.id)
            if st is None:
                st = _SportState(sport=sport)
                self._sports[sport.id] = st
            else:
                st.sport = sport
            st.has_matches = "MATCHES" in sport.features
            if "RACES" in sport.features and sport.fixtures_count != 0:
                if st.races is None:
                    st.races = _Listing()
            else:
                st.races = None
            st.filtered = bool(self._filtered_sports) and sport.id not in self._filtered_sports
            if not self._sport_eligible(st) and st.tournament_ids:
                self._drop_sport_tournaments(sport.id, st)
        self._sport_order = sorted(self._sports)
        self._sports_attempt_at = finished_at
        if not complete:
            self._sports_error = "partial_sports"
            self._sports_retry_at = finished_at + self.cfg.sports_ttl
            return False
        self._sports_ok_at = finished_at
        if finished_at >= self._sports_next_due or self._sports_recheck_at == math.inf:
            self._sports_next_due = finished_at + self.cfg.sports_ttl
        self._sports_recheck_at = math.inf
        self._sports_retry_at = 0.0
        self._sports_error = None
        self._gc_fixtures()
        return True

    def _apply_tournaments(self, sid: str, data: dict, finished_at: float) -> bool:
        sport = self._sports.get(sid)
        if sport is None:
            return True
        raw = data.get("tournaments")
        parsed: list[Tournament] = []
        for d in raw if isinstance(raw, list) else []:
            tournament = parse_tournament(d)
            if tournament is None:
                self._invalid["tournaments"] += 1
            else:
                parsed.append(tournament)
        new_ids = {t.id for t in parsed}
        paging = data.get("pagingInfo")
        complete = (len(new_ids) == len(raw) and
                    (not isinstance(paging, dict) or paging.get("hasNext") is not True))
        if complete:
            for tid in sport.tournament_ids - new_ids:
                ts = self._tournaments.get(tid)
                if ts is not None:
                    ts.sport_ids.discard(sid)
                    if not ts.sport_ids:
                        del self._tournaments[tid]
            sport.tournament_ids.clear()
        for tournament in parsed:
            ts = self._tournaments.get(tournament.id)
            if ts is None:
                ts = _TournamentState(tournament=tournament)
                self._tournaments[tournament.id] = ts
            else:
                ts.tournament = tournament
            ts.sport_ids.add(sid)
            srl_t = self.cfg.srl_exclusion and is_srl_tournament(tournament, sport_id=sid)
            ts.srl_excluded = srl_t
            if srl_t:
                self._srl_excluded_tournaments.add(tournament.id)
                ts.branches = {}
                ts.filtered = True
                sport.tournament_ids.add(tournament.id)
                continue
            branches = (kind for kind in TOURNAMENT_BRANCHES
                        if kind.upper() in tournament.features and tournament.fixtures_count != 0)
            previous = ts.branches if not complete else {}
            ts.branches = {**previous, **{kind: ts.branches.get(kind) or _Listing() for kind in branches}}
            matches = ts.branches.get("matches")
            declared = tournament.fixtures_count or 0
            if matches is not None and len(ts.branches) == 1 and declared > 0:
                # Čerstvý nadradený zoznam znova potvrdil chýbajúce zápasy.
                if matches.not_found and matches.ok_at is not None and matches.ok_at < finished_at:
                    matches.next_due = min(matches.next_due, finished_at)
                if (matches.error == "partial_listing" and matches.observed_ids is not None
                        and len(matches.observed_ids) < min(declared, matches.declared or 0)
                        and matches.attempt_at is not None and matches.attempt_at < finished_at):
                    retry = max(finished_at, matches.attempt_at + STRUCTURE_RETRY_SEC)
                    matches.retry_at = min(matches.retry_at, retry)
            ts.filtered = bool(self._filtered_tournaments) and tournament.id not in self._filtered_tournaments
            sport.tournament_ids.add(tournament.id)
        sport.attempt_at = finished_at
        if not complete:
            sport.error = "partial_tournaments"
            sport.retry_at = finished_at + self.cfg.tournaments_ttl
            return False
        sport.ok_at = finished_at
        # Mimoriadna kontrola nemusí zachytiť oneskorené vyradenie. Neposuň riadny termín.
        if finished_at >= sport.next_due or sport.recheck_at == math.inf:
            sport.next_due = finished_at + self.cfg.tournaments_ttl
        sport.recheck_at = math.inf
        sport.retry_at = 0.0
        sport.error = None
        self._gc_fixtures()
        return True

    def _non_match_count(self, ts: _TournamentState) -> tuple[int | None, int | None, bool]:
        """fixturesCount zahŕňa obe vetvy; staršia odpoveď nesmie prebiť nový nadriadený zoznam."""
        declared = ts.tournament.fixtures_count
        listings = [ls for ls in ts.branches.values() if ls.observed_ids is not None]
        if not listings:
            return None, declared, False
        observed = len(set().union(*(ls.observed_ids for ls in listings))) + sum(ls.srl_excluded for ls in listings)
        conflict = any(ls.declared is not None and ls.declared != declared for ls in listings)
        # /matches počíta aj LIVE, /outrights môže zopakovať iba súčet PREMATCH (archív 22/21).
        matches, outrights = ts.branches.get("matches"), ts.branches.get("outrights")
        if (conflict and observed == declared and matches and outrights and matches.declared == declared
                and matches.observed_ids and outrights.observed_ids and not any(ls.srl_excluded for ls in listings)
                and matches.ok_at is not None and outrights.ok_at is not None
                and abs(matches.ok_at - outrights.ok_at) < self.cfg.matches_ttl
                and self._non_match_complete(ts, observed, declared, False)):
            live = 0
            for ls, prefix in ((matches, "ufo:mtch:"), (outrights, "ufo:otrt:")):
                for fid in ls.observed_ids:
                    st = self._fixtures.get(fid)
                    if not fid.startswith(prefix) or st is None or st.fixture.tournament_id != ts.tournament.id:
                        return observed, declared, True
                    if ls is matches and st.fixture.kind == "LIVE":
                        live += 1
                    elif st.fixture.kind != "PREMATCH":
                        return observed, declared, True
            conflict = not live or outrights.declared != observed - live
        return observed, declared, conflict

    @staticmethod
    def _non_match_complete(ts: _TournamentState, observed: int | None, declared: int | None,
                            conflict: bool) -> bool:
        return (declared is not None and observed == declared and not conflict
                and all(ls.observed_ids is not None and ls.error is None and ls.fetched_count == declared
                        for ls in ts.branches.values()))

    def _apply_codebook(self, sid: str, res: Result) -> bool:
        """Odpoveď codebooku overview typov športu. Úspech je autoritatívny (aj prázdny zoznam); zlyhanie staré
        typy nemaže – server neznáme typy ticho ignoruje, takže zastaraný codebook je bezpečnejší než žiadny."""
        book = self._codebooks.get(sid)
        if book is None:
            return True                                   # šport medzitým zmizol z ponuky
        book.attempt_at = res.finished_at
        if res.ok and isinstance(res.data, list):
            types = sorted({row["marketTypeId"] for row in res.data
                            if isinstance(row, dict) and isinstance(row.get("marketTypeId"), str)
                            and row["marketTypeId"]})
            if types or not res.data:
                book.types = tuple(types)
                book.ok_at = res.finished_at
                book.next_due = res.finished_at + self.cfg.codebook_ttl
                book.retry_at = 0.0
                book.error = None
                return True
        book.error = res.error or "invalid_payload"
        book.retry_at = res.finished_at + min(self.cfg.codebook_ttl, STRUCTURE_RETRY_SEC)
        book.failures += 1
        log.debug("Fortuna PREMATCH: codebook športu %s zlyhal: %s", sid, book.error)
        return False

    def _apply_listing(self, kind: str, key: str, res: Result) -> bool:
        if kind == "races":
            sport = self._sports.get(key)
            if sport is None or sport.races is None:
                return True
            ls, ttl, count = sport.races, self.cfg.tournaments_ttl, sport.sport.fixtures_count
        else:
            ts = self._tournaments.get(key)
            if ts is None or kind not in ts.branches:
                return True
            ls, ttl, count = ts.branches[kind], self.cfg.matches_ttl, ts.tournament.fixtures_count

        data = res.data if res.ok and isinstance(res.data, dict) else {}
        empty = res.not_found and kind == "matches"
        raw = [] if empty else data.get("fixtures")
        tournaments = data.get("tournaments") if kind == "races" else None
        parsed = []
        error = res.error or "invalid_payload"
        t = parse_tournament(data.get("tournament"))
        declared = t.fixtures_count if t is not None and t.id == key else None
        if isinstance(raw, list) and (kind != "races" or isinstance(tournaments, list)):
            for row in raw:
                fixture = parse_fixture(row, REST, res.finished_at, self._issues)
                if fixture is None or not fixture.id:
                    self._invalid["fixtures"] += 1
                else:
                    parsed.append(fixture)
            if len(parsed) == len(raw):
                error = None
                paging = data.get("pagingInfo")
                if ((isinstance(paging, dict) and paging.get("hasNext") is True)
                        or len({f.id for f in parsed}) != len(parsed)
                        or (kind == "matches" and "outrights" not in ts.branches
                            and declared is not None and "OUTRIGHTS" not in t.features and len(parsed) < declared)):
                    error = "partial_listing"
        race_tours: dict[str, Tournament] = {}
        if kind == "races" and isinstance(tournaments, list):
            race_tours = {t.id: t for row in tournaments if (t := parse_tournament(row)) is not None}
            declared_sport = parse_sport(data.get("sport"))
            if len(race_tours) != len(tournaments) or any(f.tournament_id not in race_tours for f in parsed):
                error = "invalid_races_catalogue"
                parsed = [f for f in parsed if f.tournament_id in race_tours]
            elif sport.sport.features == ("RACES",):
                declared = (declared_sport.fixtures_count if declared_sport is not None
                            and declared_sport.fixtures_count is not None else count)
                if declared is None or len({f.id for f in parsed}) != declared:
                    error = "incomplete_races_catalogue"

        new_ids: set[str] = set()
        srl_in_listing = 0
        for fixture in parsed:
            if kind == "races" and self._filtered_tournaments and fixture.tournament_id not in self._filtered_tournaments:
                continue
            owner = self._tournaments.get(fixture.tournament_id)
            league_name = (race_tours[fixture.tournament_id].name if kind == "races"
                           else ((owner.tournament.name if owner is not None else None) or ts.tournament.name))
            if self.cfg.srl_exclusion and is_srl_fixture(fixture, league=league_name):
                srl_in_listing += 1
                self._srl_excluded_fixtures.add(fixture.id)
                continue
            new_ids.add(fixture.id)
            st = self._fixtures.get(fixture.id)
            if (st is None or (not fixture.id.startswith(NON_MATCH_PREFIXES) and st.fixture.start_ms != fixture.start_ms)
                    or (not self._market_schedulable(st.fixture, res.finished_at)
                        and self._market_schedulable(fixture, res.finished_at))):
                if st is not None:
                    self._totals = _counts_shift(self._totals, st.counts, dict.fromkeys(_COUNT_KEYS, 0))
                st = _FixtureState(fixture=fixture, seen_at=res.finished_at, request_floor=res.finished_at)
                self._fixtures[fixture.id] = st
            else:
                changed = (fixture.sport_id, fixture.home, fixture.away) != (st.fixture.sport_id, st.fixture.home, st.fixture.away)
                st.fixture = fixture
                st._view = None
                if changed:
                    self._classify_priority(st)
            if st.league != league_name:
                st.league = league_name
                st._view = None
        ls.srl_excluded = srl_in_listing
        ls.attempt_at = res.finished_at
        ls.error = error
        if error is not None:
            ls.known_ids.update(new_ids)
            if error == "partial_listing":
                ls.observed_ids = new_ids
                ls.declared = declared
                ls.fetched_count = count
                ls.retry_at = res.finished_at + ttl           # neroztáčaj nezmenený nesúlad počtu
            else:
                ls.observed_ids = None
                ls.retry_at = res.finished_at + min(ttl, STRUCTURE_RETRY_SEC)
            log.debug("Fortuna PREMATCH: %s %s zlyhalo: %s", kind, key, error)
            return False

        ls.declared = declared
        ls.ok_at = res.finished_at
        ls.next_due = res.finished_at + ttl
        ls.retry_at = 0.0
        ls.fetched_count = count
        if empty and len(ts.branches) == 1 and (count or 0) > 0:
            # Pri rozpore s počtom MATCHES zlúč prvé 404 za šport. Trvalý rozpor nezrýchľuj.
            ls.retry_at = res.finished_at + min(ttl, STRUCTURE_RETRY_SEC)
            if not ls.not_found:
                for sid in ts.sport_ids:
                    parent = self._sports[sid]
                    # Odvolaný turnaj over skôr, samotné /matches stále čaká na backoff.
                    parent.recheck_at = min(parent.recheck_at, res.finished_at + 5)
        ls.not_found = empty
        if kind != "races" and "outrights" in ts.branches:
            ls.observed_ids = new_ids
            ls.known_ids.update(new_ids)
            if self._non_match_complete(ts, *self._non_match_count(ts)):
                for branch in ts.branches.values():
                    branch.known_ids = branch.observed_ids.copy()
        else:
            ls.known_ids = new_ids
            ls.observed_ids = new_ids
        self._gc_fixtures()
        return True

    def _drop_sport_tournaments(self, sid: str, st: _SportState) -> None:
        for tid in sorted(st.tournament_ids):
            ts = self._tournaments.get(tid)
            if ts is not None:
                ts.sport_ids.discard(sid)
                if not ts.sport_ids:
                    del self._tournaments[tid]
        st.tournament_ids = set()

    def _gc_fixtures(self) -> None:
        """Udalosť zostáva, kým patrí aspoň do jednej úspešne načítanej vetvy."""
        live: set[str] = set()
        for ts in self._tournaments.values():
            for ls in ts.branches.values():
                live.update(ls.known_ids)
        for st in self._sports.values():
            if st.races is not None:
                live.update(st.races.known_ids)
        empty = {k: 0 for k in _COUNT_KEYS}
        for fid in list(self._fixtures):
            if fid not in live:
                self._totals = _counts_shift(self._totals, self._fixtures[fid].counts, empty)
                del self._fixtures[fid]
                self._removed_fixtures += 1
                self._market_version += 1

        for sid in list(self._codebooks):            # codebook športu bez zápasov sa už neobnovuje
            if sid not in self._codebook_sports():
                del self._codebooks[sid]

    def _fail_sports(self, res: Result) -> None:
        with self._lock:
            self._sports_attempt_at = res.finished_at
            self._sports_error = res.error or "invalid_payload"
            self._sports_retry_at = res.finished_at + min(self.cfg.sports_ttl, STRUCTURE_RETRY_SEC)
            self._fail_structure_runs += 1
        log.debug("Fortuna PREMATCH: zoznam športov zlyhal: %s", self._sports_error)

    def _fail_tournaments(self, sid: str, res: Result) -> None:
        with self._lock:
            st = self._sports.get(sid)
            if st is not None:
                st.attempt_at = res.finished_at
                # Iba prvá 404 v sérii. Rozhoduje /sports, nie samotná 404.
                if res.not_found and st.error != "not_found" and self._sports_ok_at is not None:
                    self._sports_recheck_at = self._sports_ok_at + STRUCTURE_RETRY_SEC
                st.error = res.error or "invalid_payload"
                st.retry_at = res.finished_at + min(self.cfg.tournaments_ttl, STRUCTURE_RETRY_SEC)
            self._fail_structure_runs += 1
        log.debug("Fortuna PREMATCH: turnaje športu %s zlyhali: %s", sid, res.error or "invalid_payload")

    # ---------------------------------------------------------------- trhy
    def _fetch_unit(self, task: _Task, *, deadline_at: float | None = None,
                    ticket=None) -> tuple[list[_FetchOutcome], list[str]]:
        """Vykoná požiadavky trhovej úlohy (beží v pracovnom vlákne, nesmie meniť stav).
        Vracia (výsledky, ID chýbajúce v dávkovej odpovedi)."""
        if deadline_at is not None and self.clock() >= deadline_at:
            now = self.clock()
            return [_FetchOutcome(fid, False, (), task.kind, now, now, "timeout") for fid in task.fixtures], []
        if task.kind == "detail":
            return self._fetch_detail(task.fixtures[0], deadline_at=deadline_at, ticket=ticket), []
        ids = list(task.fixtures)
        params = {"fixtureIds": ",".join(ids)}
        if task.types:
            params["marketTypeIds"] = ",".join(task.types)
        if len(ids) == 1:
            return self._fetch_overview(ids, task.types, deadline_at=deadline_at, ticket=ticket), []
        res = self.http.get(OVERVIEW_PATH, params, endpoint="overview")
        if res.ok and not isinstance(res.data, dict):
            return [], ids
        missing = [fid for fid in ids if res.ok and fid not in res.data]
        present = [fid for fid in ids if fid not in missing]
        return self._overview_outcomes(res, present, bool(task.types)), missing

    def _fetch_detail(self, fid: str, *, deadline_at: float | None = None, ticket=None) -> list[_FetchOutcome]:
        if deadline_at is not None and self.clock() >= deadline_at:
            now = self.clock()
            return [_FetchOutcome(fid, False, (), "detail", now, now, "timeout")]
        res = self.http.get(DETAIL_PATH.format(fid=fid), None, endpoint="detail",
                            **({"ticket": ticket} if ticket is not None else {}))
        if res.error in ("paused", "blocked"):
            return [self._fail_outcome(fid, res.error, res, "detail")]
        if res.ok and isinstance(res.data, list):
            markets, issues = parse_markets(res.data, REST, "detail", res.finished_at, fixture_id=fid)
            if (issues.invalid_markets or issues.invalid_outcomes
                    or any(not isinstance(row.get("outcomes"), list) for row in res.data)
                    or len({m.id for m in markets}) != len(markets)
                    or any(m.fixture_id != fid for m in markets)):
                return [_FetchOutcome(fid, False, endpoint="detail", started_at=res.started_at,
                                      finished_at=res.finished_at, error="partial_detail", issues=issues)]
            return [_FetchOutcome(fid, True, tuple(markets), "detail", res.started_at, res.finished_at,
                                  None, issues, replace=True, paid=res.paid,
                                  detail_result=(res.started_at, "nonempty" if res.data else "empty"))]
        if res.not_found:                                 # chýbajúci detail → dočasne hlavný prehľad
            if deadline_at is not None and self.clock() >= deadline_at:
                now = self.clock()
                return [_FetchOutcome(fid, False, (), "detail", res.started_at, now, "timeout")]
            outcomes = self._fetch_overview([fid], deadline_at=deadline_at, ticket=ticket)
            for o in outcomes:
                o.unsupported_detail = True
                o.detail_result = (res.started_at, "failed")
            return outcomes
        return [self._fail_outcome(fid, "invalid_payload" if res.ok else res.error or f"http_{res.status}", res, "detail")]

    def _fetch_overview(self, ids: list[str], types: tuple = (), *, deadline_at: float | None = None,
                        ticket=None) -> list[_FetchOutcome]:
        if deadline_at is not None and self.clock() >= deadline_at:
            now = self.clock()
            return [_FetchOutcome(fid, False, (), "overview", now, now, "timeout") for fid in ids]
        params = {"fixtureIds": ids[0]}
        if types:
            params["marketTypeIds"] = ",".join(types)
        res = self.http.get(OVERVIEW_PATH, params, endpoint="overview",
                            **({"ticket": ticket} if ticket is not None else {}))
        return self._overview_outcomes(res, ids, bool(types))

    def _overview_outcomes(self, res: Result, ids: list[str], typed: bool = False) -> list[_FetchOutcome]:
        """Výsledok pre každé ID; chýbajúci kľúč v odpovedi = 'missing_key' (zápas zmizol alebo sa zavrel)."""
        if res.error in ("paused", "blocked"):
            return [self._fail_outcome(fid, res.error, res, "overview") for fid in ids]
        if not res.ok:
            return [self._fail_outcome(fid, res.error or f"http_{res.status}", res, "overview") for fid in ids]
        if not isinstance(res.data, dict):
            return [self._fail_outcome(fid, "invalid_payload", res, "overview") for fid in ids]
        out: list[_FetchOutcome] = []
        for fid in ids:
            items = res.data.get(fid)
            if not isinstance(items, list):
                out.append(self._fail_outcome(fid, "missing_key" if items is None else "invalid_payload",
                                              res, "overview"))
                continue
            markets, issues = parse_markets(items, REST, "overview", res.finished_at, fixture_id=fid)
            out.append(_FetchOutcome(fid, True, tuple(markets), "overview", res.started_at, res.finished_at,
                                     None, issues, typed=typed, paid=res.paid))
        return out

    @staticmethod
    def _fail_outcome(fid: str, error: str, res: Result, endpoint: str) -> _FetchOutcome:
        return _FetchOutcome(fid, False, (), endpoint, res.started_at, res.finished_at, error,
                             coop_refused=getattr(res, "coop_refused", False))

    def _apply_outcomes(self, outcomes: list[_FetchOutcome]) -> tuple[int, int, int]:
        """Aplikuje výsledky pod zámkom; vracia (applied, failed, skipped_outdated)."""
        applied = failed = skipped = 0
        for o in outcomes:
            if o.coop_refused:
                continue
            with self._lock:
                st = self._fixtures.get(o.fixture_id)
                if st is None or o.started_at < st.request_floor:
                    continue                              # zápas zmizol alebo odpoveď patrí starému rozpisu
                if o.unsupported_detail and o.detail_result is not None and o.detail_result[0] < st.request_floor:
                    continue                              # fallback zo starého detailu nesmie odložiť nový detail
                if o.ok and not self._market_schedulable(st.fixture, o.finished_at):
                    continue
                detail_result = o.detail_result
                if o.endpoint == "detail" and not o.ok and o.error not in ("paused", "blocked"):
                    detail_result = (o.started_at, "failed")
                if detail_result is not None and detail_result[0] < st.detail_result[0] and (
                        o.unsupported_detail or not o.ok):
                    self._outdated_skips += 1
                    skipped += 1
                    continue
                if detail_result is not None and detail_result[0] >= st.detail_result[0]:
                    st.detail_result = detail_result
                if o.unsupported_detail:
                    st.prefer_overview_until = o.finished_at + self.cfg.detail_reprobe_sec
                    self._note_detail_unsupported(o.finished_at)
                if o.ok:
                    if o.endpoint == "detail":
                        self._detail_supported = True
                        self._detail_successes += 1
                        self._detail_unsupported_streak = 0
                        if o.started_at < st.detail_started_at:
                            self._outdated_skips += 1
                            skipped += 1
                            continue
                        markets = o.markets
                        if st.overview_started_at > o.started_at:
                            # Čiastočný prehľad neprepotvrdzuje trhy zo starších dávok.
                            newer = tuple(m for m in st.markets if m.overview_request is not None
                                          and m.overview_request[0] > o.started_at)
                            if st.overview_authoritative_started_at > o.started_at:
                                markets = self._merge_overview(markets, newer, st.overview_types)
                            else:
                                markets = self._merge_additive(markets, newer)
                        if self.cfg.adaptive:
                            self._note_change_rate(st, o.markets, o.finished_at)
                        if st.detail_at is not None:
                            self._diag_gap.append((_tier_label(self.cfg.tiers, st.fixture, o.finished_at),
                                                   o.finished_at - st.detail_at))
                            if self._priority is not None:
                                self._priority_gaps.append((st.priority, o.finished_at - st.detail_at))
                        st.detail_at, st.detail_started_at, st.detail_retry_at = o.finished_at, o.started_at, 0.0
                        st.detail_ids = frozenset(m.id for m in o.markets)
                        st.prefer_overview_until = 0.0
                        # mierka ≥ 1: rýchlejšia obnova pri malej ponuke (alebo mierka z neúplného katalógu pri
                        # štarte) platnosť nesprísni pod pevné pásma – inak by kurz vypršal pred plánovanou obnovou
                        st.detail_scale = max(1.0, self._fit_scale(o.finished_at))
                        st.detail_adapt = self._adapt(st)
                        authoritative = True
                    else:
                        if o.started_at < max(st.overview_started_at, st.detail_started_at):
                            self._outdated_skips += 1
                            skipped += 1
                            continue
                        request = (o.started_at, o.side)
                        overview = tuple(replace(m, overview_request=request) for m in o.markets)
                        if o.side and o.typed:
                            # Typovaný vedľajší prehľad: iba ADITÍVNA náhrada vrátených trhov podľa ID.
                            # Typovaný prehľad má deterministický strop trhov na zápas (typy dohromady,
                            # nie na typ), takže chýbajúci trh nedokazuje zavretie – nič sa nemaže.
                            # Platí aj pred prvým detailom: trhy pribudnú, autoritatívny čas zápasu však nie.
                            authoritative = False
                            markets = self._merge_additive(st.markets, overview)
                            self._side_markets += len(o.markets)
                            self._side_outcomes += sum(len(m.outcomes) for m in o.markets)
                        else:
                            authoritative = True
                            if not o.typed:
                                st.overview_types = frozenset(
                                    st.overview_types | {m.market_type_id for m in o.markets if m.market_type_id})
                            markets = self._merge_overview(st.markets, overview, st.overview_types)
                            st.overview_authoritative_started_at = o.started_at
                        st.overview_at, st.overview_started_at, st.overview_retry_at = (
                            o.finished_at, o.started_at, 0.0)
                    new_counts, has_ov, has_side = _market_counts(markets)
                    self._totals = _counts_shift(self._totals, st.counts, new_counts)
                    st.counts = new_counts
                    st.markets = markets
                    st.has_overview = has_ov
                    st.has_side_overview = has_side
                    self._classify_priority(st)
                    if authoritative:
                        # čerstvosť celej zostavy potvrdzuje len autoritatívna odpoveď (detail, hlavný prehľad);
                        # vedľajší typovaný prehľad obnoví čas len vráteným trhom (ich Market.received_at)
                        st.markets_at = o.finished_at
                        st.markets_endpoint = o.endpoint
                    st._view = None
                    if (o.paid and o.paid.start.purpose == "collect" and self.capture_collection
                            and o.paid.started_at == o.started_at and o.paid.finished_at == o.finished_at
                            and st.markets_at is not None):
                        # Even equal timestamps cannot identify retained markets.
                        incoming = o.markets if o.endpoint == "detail" else overview
                        by_id = {m.id: m for m in incoming}
                        if len(by_id) == len(incoming):
                            retained = {m.id for m in markets if by_id.get(m.id) is not m}
                            view = self._view_of(st)
                            observation = self.capture_collection(view, o.paid, o.endpoint == "detail", retained)
                            if observation is not None:
                                st._view = replace(view, _observation=_ObservationSlot(observation))
                    st.fetch_ok += 1
                    self._market_version += 1
                    if o.issues is not None:
                        self._issues.merge(o.issues)
                    applied += 1
                elif o.error in ("paused", "blocked"):
                    self._paused_skips += 1
                else:
                    st.fetch_fail += 1
                    if o.issues is not None:
                        self._issues.merge(o.issues)
                    retry = o.finished_at + min(self._interval(st, o.endpoint, o.finished_at), MARKET_RETRY_SEC)
                    if o.endpoint == "detail":
                        st.detail_retry_at = retry
                        if st.prefer_overview_until:
                            # jednorazový probe po cooldowne zlyhal: späť na prehľad, inak by hlavné trhy starli
                            st.prefer_overview_until = o.finished_at + self.cfg.detail_reprobe_sec
                    else:
                        st.overview_retry_at = retry
                    if o.error == "missing_key":
                        self._relist_soon(st, o.finished_at)  # zápas v ponuke asi už nie je
                    failed += 1
        return applied, failed, skipped

    @staticmethod
    def _merge_additive(old: tuple[Market, ...], new: tuple[Market, ...]) -> tuple[Market, ...]:
        """Aditívne zlúčenie: vrátené trhy nahradia rovnomenné podľa ID (pozícia ostáva), nič sa nemaže."""
        new_ids = {m.id for m in new}
        by_id: dict[str, Market] = {}
        for m in old:
            by_id[m.id] = m if m.id not in new_ids else m   # pozícia ostáva, obsah nahradí nová odpoveď nižšie
        for m in new:
            by_id[m.id] = m
        return tuple(by_id.values())

    @staticmethod
    def _merge_overview(old: tuple[Market, ...], new: tuple[Market, ...],
                        overview_types: frozenset | set) -> tuple[Market, ...]:
        """Netypovaný prehľad je podmnožina trhov (iba hlavné typy športu, ktoré kedy vrátil). Je autoritatívny pre:
        - trhy týchto typov, ktoré pochádzali z prehľadu: chýbajúci trh (zmena línie = nové ID, zavretý trh,
          prázdne `[]`) sa hneď odstráni, aby jeho starý kurz nežil vedľa nového; trh typu, ktorý prehľad
          nepokrýva (napr. z typovanej odpovede), sa nemaže – jeho neprítomnosť nič nedokazuje,
        - trhy z detailu s overview typom, ktorý má jedinú líniu: ak v prehľade chýba, trh sa zavrel alebo
          zmenil líniu. Viaclíniové typy z detailu zostávajú (prehľad nesie iba hlavnú líniu) a starnú svojím časom."""
        new_ids = {m.id for m in new}
        per_type = Counter(m.market_type_id for m in old if m.market_type_id)
        by_id: dict[str, Market] = {}
        for m in old:
            if m.id in new_ids:
                by_id[m.id] = m                           # pozícia ostáva, obsah nahradí nová odpoveď
                continue
            t = m.market_type_id
            if m.endpoint == "overview":
                if t and t in overview_types:
                    continue                              # trh hlavného typu z prehľadu: v odpovedi nie je = zmizol
            elif t and t in overview_types and per_type[t] <= 1:
                continue
            by_id[m.id] = m
        for m in new:
            by_id[m.id] = m
        return tuple(by_id.values())

    @staticmethod
    def _note_change_rate(st: _FixtureState, new_markets: tuple[Market, ...], finished: float) -> None:
        """EWMA podielu zmenených výsledkov (kurz/stav, pribudnuté, zmiznuté) za sekundu medzi snímkami detailu."""
        if st.detail_at is None or finished <= st.detail_at or not st.markets:
            return
        old = _odds_map(st.markets)
        new = _odds_map(new_markets)
        changed = sum(1 for k, v in new.items() if old.get(k) != v) + sum(1 for k in old if k not in new)
        union = len(old) + sum(1 for k in new if k not in old)
        rate = changed / max(1, union) / (finished - st.detail_at)
        st.change_rate = rate if st.change_rate is None else st.change_rate + RATE_ALPHA * (rate - st.change_rate)

    def _note_detail_unsupported(self, finished_at: float) -> None:
        self._detail_unsupported_streak += 1
        if self._last_detail_probe is None or finished_at > self._last_detail_probe:
            self._last_detail_probe = finished_at
        if (self._detail_supported is not False and self._detail_successes == 0
                and self._detail_unsupported_streak >= self.cfg.detail_probe_failures):
            self._detail_supported = False
            log.warning("Fortuna PREMATCH: detail trhy pre PRE-MATCH nefungujú (%d pokusov) – prechádzam na prehľad",
                        self._detail_unsupported_streak)

    def _shrink_batch(self, serial: int) -> None:
        """Overený nesúlad dávky: dávka sa polovične zmenší (1 = dávkovanie vypnuté), späť sa nezväčšuje.
        Jeden nesúlad (`serial`) zmenší dávku najviac raz, aj keď v nej chýbalo viac zápasov."""
        with self._lock:
            if serial <= self._shrunk_serial:
                return
            self._shrunk_serial = serial
            old = self._batch_cap
            self._batch_cap = min(old, max(1, self._mismatch_sizes.pop(serial, old) // 2))
            self._rank_dirty = True
            new = self._batch_cap
        if new != old:
            log.warning("Fortuna PREMATCH: dávková odpoveď vynechala existujúci zápas – strop dávky %d -> %d "
                        "(prehľad %d, vedľajší %d)", old, new, self._effective_batch(), self._effective_side_batch())

    def _progress(self, on_progress: Callable[[], None] | None, now: float | None = None,
                  force: bool = False) -> None:
        if on_progress is None:
            return
        now = self.clock() if now is None else now
        if not force and now - self._last_progress < PROGRESS_SEC:
            return
        self._last_progress = now
        try:
            on_progress()
        except Exception:  # noqa: BLE001 – priebežné zverejnenie nesmie zhodiť cyklus
            log.exception("Fortuna PREMATCH: on_progress zlyhal")
