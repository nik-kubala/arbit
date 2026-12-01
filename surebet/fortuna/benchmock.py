"""Škálovateľný lokálny mock Fortuna offer API pre benchmark (len 127.0.0.1).

Mock beží v SAMOSTATNOM procese (`multiprocessing`, spawn), aby serverová CPU, GIL
a pamäť neskresľovali meranie klienta. Rodič dostane `MockHandle` (HTTP prístup na
`/__stats`, `/__meta`, `/__shutdown`, `/__truth`) a deterministickú funkciu pravdy
o kurzoch, aby vedel merať zastaranosť bez pýtania servera.

Predpoklady (všetko konfigurovateľné cez `MockConfig`, tlačí sa pri štarte):
- syntetická sada N PRE-MATCH zápasov; podiel športov je škálovaný z reálneho
  `structure_sports_all.json` (pole `fixturesCount`), turnaje majú 5-20 zápasov,
- zmes veľkostí detailu: S 60 % (41/26 trhov), M 35 % (166/214), L 5 % (1706) -
  ASSUMPTION, `mix` je konfigurovateľná a tlačí sa,
- kurzy: deterministická funkcia (fixture, market, outcome, čas) - rovnaká v oboch
  procesoch, žiadny zdieľaný stav. Zmeny sú Poissonov proces s intenzitou podľa pásma
  času do štartu (>24 h 0,3 %/min trhov, 6-24 h 0,6, 1-6 h 1,5, <1 h 4 - ASSUMPTION)
  krát `time_scale` krát deterministický multiplikátor zápasu (log-uniform 0,25x-4x,
  heterogenita ako NHL vs. vzdialený futbal v HAR),
- zmena = malá multiplikatívna úprava kurzu (+-`odds_amp`), občas (4 %) SUSPENDED
  na 15-120 simulovaných sekúnd (deleno `time_scale`); suspendovaný kurz je 1,0
  (rovnako ako v HAR),
- latencia: `latency_base_ms` + `latency_per_kb_ms` * surové KB + jitter,
- voliteľný token bucket (`rate_limit` req/s, `rate_burst`) -> 429 + `Retry-After`,
- voliteľný strop súbežnosti (`max_concurrent`; `over_limit` = wait|503),
- gzip, keď klient pošle `Accept-Encoding: gzip` (cache podľa verzie tela),
- neznámy zápas: detail -> 404, overview neznáme ID vynechá (`unknown_overview="omit"`,
  prepínateľné na `"empty"` = prázdny zoznam). V HAR sa neznáme ID nevyskytuje, engine
  vie rozlíšiť oboje (chýbajúci kľúč = vypnutie dávkovania).

Overview: vracia trhy typov, ktoré overview pre šport naozaj vracia (hokej
0w-00/0w-01/0w-0d overené v HAR, futbal 00-00/00-01/00-03 podľa plánu). Ak tieto typy
šablone zápasu chýbajú (napr. futbal dostane hokejovú malú šablónu), použijú sa prvé
tri typy šablóny - inak by overview pre taký zápas bol prázdny. Kurzy v overview sú TIE
ISTÉ objekty (a teda tie isté čísla) ako v detaile v tom istom okamihu - jedna pravda
pod zámkom zápasu.

Zjednodušenia (ASSUMPTION): kurzy sa neberú zo šablóny, ale z deterministického hashu
id (šablóny majú reálne id aj veľkosti, kurzy nie - klient tak vie pravdu prepočítať bez
metaúdajov); mená účastníkov a id trhov sú syntetické, mená výsledkov ostávajú zo
šablóny; `previousOdds` = počiatočný kurz.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import math
import multiprocessing as mp
import os
import random
import re
import sys
import threading
import time
import traceback
import unicodedata
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterable, Sequence
from urllib.parse import parse_qs, urlparse

FIX = Path(__file__).parent / "fixtures"
PREFIX = "/offer"

SPORTS_PATH = "/structure/api/v1_0/sports"
TOURNAMENTS_PATH = "/structure/api/v1_0/sport/{sid}/tournaments"
MATCHES_PATH = "/structure/api/v1_0/tournament/{tid}/matches"
DETAIL_PATH = "/markets/api/v1_0/fixture/{fid}/markets"
OVERVIEW_PATH = "/markets/api/v1_0/fixtures/markets/overview"
CONTROL_PATHS = ("/__stats", "/__meta", "/__shutdown", "/__health", "/__truth")

# trhy, ktoré overview pre šport naozaj vracia
OVERVIEW_TYPES = {
    "ice-hockey": ("ufo:mtyp:0w-00", "ufo:mtyp:0w-01", "ufo:mtyp:0w-0d"),
    "football": ("ufo:mtyp:00-00", "ufo:mtyp:00-01", "ufo:mtyp:00-03"),
}
# prefix marketTypeId podľa typu športu (výber šablóny detailu)
TYPE_PREFIX = {"ice-hockey": "0w", "football": "00"}

TEMPLATE_FILES = (
    ("0bo", "detail_1xn-0bo.json"),
    ("28z", "detail_live_1xn-28z.json"),
    ("022", "detail_1xn-022.json"),
    ("027", "detail_1xn-027.json"),
    ("014", "detail_1xn-014.json.gz"),
)
TEMPLATE_CLASS = {"0bo": "S", "28z": "S", "022": "M", "027": "M", "014": "L"}

INF = float("inf")
ODDS_MIN = 1.02
ODDS_MAX = 250.0
OPEN = "OPEN"
SUSPENDED = "SUSPENDED"

# indexy stavu jedného výsledku (mutable list - rýchlosť, malá pamäť)
T_EV, S_ODDS, S_DT, S_UNTIL, S_NEXT, S_K, SHOWN_ODDS, SHOWN_DT = range(8)

# sentinely v predrenderovanom JSON (kontrolné znaky json.dumps vždy escapuje)
_SENT_RE = re.compile(r'"\\u0000([OD])(\d+)\\u0000"')


def _fixtures_base() -> Path:
    """Adresár fixtures: `MockConfig.fixtures_dir` > env `FORTUNA_BENCH_FIXTURES` > vedľa modulu."""
    override = os.environ.get("FORTUNA_BENCH_FIXTURES")
    return Path(override) if override else FIX


def _load_json(name: str, base: Path | None = None) -> Any:
    path = (base or _fixtures_base()) / name
    if name.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return json.load(fh)
    return json.loads(path.read_text(encoding="utf-8"))


def load_template_bodies(base: Path | None = None) -> dict[str, list]:
    """Telá trhov šablón (0bo je dict {id: {t_req, t_resp, body}} - použije sa body).

    Chýbajúca šablóna (staršia kópia stromu bez nových HAR fixtures) sa preskočí -
    mock sa potom zmrští na dostupné triedy veľkostí (viď `missing_templates`).
    """
    out: dict[str, list] = {}
    root = base or _fixtures_base()
    for key, name in TEMPLATE_FILES:
        if not (root / name).exists():
            continue
        data = _load_json(name, root)
        if isinstance(data, dict):
            first = next(iter(data.values()))
            if isinstance(first, dict) and "body" in first:
                data = first["body"]
        out[key] = data
    if not out:
        raise RuntimeError(f"v {root} nie je ziadna sablona detailu")
    return out


def missing_templates(base: Path | None = None) -> list[str]:
    """Subory sablon, ktore v tomto strome chybaju (napr. starsia kopia fixtures)."""
    root = base or _fixtures_base()
    return [name for _key, name in TEMPLATE_FILES if not (root / name).exists()]


def h01(*parts: Any) -> float:
    """Deterministické číslo v [0, 1) z ľubovoľných častí (stabilné medzi procesmi)."""
    digest = hashlib.blake2b(digest_size=8)
    for part in parts:
        digest.update(str(part).encode("utf-8"))
        digest.update(b"\x1f")
    return int.from_bytes(digest.digest(), "big") / 2.0 ** 64


def _pick(u: float, weights: Sequence[tuple[str, float]]) -> str:
    """Výber mena podľa váh z čísla u v [0, 1)."""
    total = sum(weight for _name, weight in weights) or 1.0
    acc = 0.0
    for name, weight in weights:
        acc += weight
        if u * total < acc:
            return name
    return weights[-1][0]


def _seo(text: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    out = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
    return out or "x"


def fmt_odds(value: float) -> str:
    return f"{value:.2f}"


# --------------------------------------------------------------------------- pravda
@dataclass
class MockConfig:
    """Nastavenie mocku (picklable - posiela sa do samostatného procesu)."""
    fixtures: int = 2500
    seed: int = 20261112
    # ASSUMPTION: zmes veľkostí detailu (S/M/L) - tlačí sa pri štarte
    mix: tuple = (("S", 0.60), ("M", 0.35), ("L", 0.05))
    # ASSUMPTION: podiel zápasov podľa času do štartu (meno, váha, od s, do s)
    shares: tuple = (("1h", 0.05, 0.0, 3600.0),
                     ("6h", 0.15, 3600.0, 21600.0),
                     ("24h", 0.40, 21600.0, 86400.0),
                     ("rest", 0.40, 86400.0, 604800.0))
    # ASSUMPTION: zmeny kurzov za minútu na trh podľa pásma (hodiny do štartu, zmeny/min)
    rates: tuple = ((1.0, 0.04), (6.0, 0.015), (24.0, 0.006), (None, 0.003))
    rate_mult_range: tuple = (0.25, 4.0)      # heterogenita zápasu (log-uniform)
    odds_amp: float = 0.05                    # amplítuda multiplikatívnej zmeny
    suspend_prob: float = 0.04                # podiel udalostí, ktoré suspendujú vysledok
    suspend_sec: tuple = (15.0, 120.0)        # simulované sekundy
    time_scale: float = 20.0                  # kompresia času (pásma, zmeny; 1 = reálny čas)
    latency_base_ms: float = 60.0
    latency_per_kb_ms: float = 0.02
    latency_jitter_ms: float = 15.0
    rate_limit: float | None = None           # req/s (None = bez limitu)
    rate_burst: float = 5.0
    max_concurrent: int | None = None
    over_limit: str = "wait"                  # wait | 503
    gzip: bool = True
    gzip_level: int = 1
    gzip_min_bytes: int = 256
    fixtures_dir: str = ""                  # prazdne = fixtures vedla modulu; inak cesta
    unknown_overview: str = "omit"             # omit | empty
    log_requests: bool = False

    def assumptions(self) -> list[str]:
        mix = ", ".join(f"{name} {weight:.0%}" for name, weight in self.mix)
        shares = ", ".join(f"{name} {weight:.0%}" for name, weight, _lo, _hi in self.shares)
        labels: list[str] = []
        previous = 0.0
        for limit, value in self.rates:
            label = f"<{limit:g}h" if limit else f">{previous:g}h"
            labels.append(f"{label}: {value:.1%}/min")
            previous = limit if limit else previous
        rates = ", ".join(labels)
        return [
            f"zmes veľkostí detailu (ASSUMPTION): {mix}",
            f"podiel zápasov podľa času do štartu (ASSUMPTION): {shares}",
            f"zmeny kurzov na trh (ASSUMPTION): {rates}",
            f"heterogenita zápasu: log-uniform {self.rate_mult_range[0]:g}x-{self.rate_mult_range[1]:g}x",
            f"time_scale={self.time_scale:g} (pásma aj zmeny zrýchlené; 1 = reálny čas)",
            f"latencia: {self.latency_base_ms:.0f} ms + {self.latency_per_kb_ms:g} ms/KB "
            f"+ jitter {self.latency_jitter_ms:.0f} ms",
            f"rate limit: {'bez limitu' if self.rate_limit is None else f'{self.rate_limit:g} req/s, burst {self.rate_burst:g}'}",
            f"súbežnosť na serveri: {'bez limitu' if self.max_concurrent is None else self.max_concurrent}",
            f"neznáme ID: detail 404, overview '{self.unknown_overview}'",
            "kurzy neberieme zo šablóny - deterministický hash id (reprodukovateľné v klientovi)",
        ]


class Truth:
    """Deterministická pravda o kurzoch: (fixture, market, outcome, čas) -> (kurz, stav).

    Rovnaká implementácia v serverovom aj klientskom procese. Stav je postupnosť
    Poissonovských udalostí od `epoch`; udalosť je malá zmena kurzu alebo SUSPENDED.
    """

    def __init__(self, epoch: float, cfg: MockConfig) -> None:
        self.epoch = float(epoch)
        self.cfg = cfg
        self.scale = float(cfg.time_scale)
        self.rates = tuple(cfg.rates)
        self._mult: dict[str, float] = {}
        self._memo: dict[tuple[str, str, str], list] = {}

    # -- intenzita zmeny ------------------------------------------------------ 
    def fixture_mult(self, fixture_id: str) -> float:
        value = self._mult.get(fixture_id)
        if value is None:
            lo, hi = self.cfg.rate_mult_range
            value = lo * (hi / lo) ** h01(fixture_id, "rate_mult")
            self._mult[fixture_id] = value
        return value

    def rate_per_sec(self, fixture_id: str, start_s: float, t: float) -> float:
        hours = (start_s - t) / 3600.0
        per_min = self.rates[-1][1]
        for limit, value in self.rates:
            if limit is None or hours <= limit:
                per_min = value
                break
        return per_min * self.fixture_mult(fixture_id) * self.scale / 60.0

    def base_odds(self, fixture_id: str, market_id: str, outcome_id: str) -> float:
        u = h01(fixture_id, market_id, outcome_id, "base")
        return round(min(ODDS_MAX, ODDS_MIN + 60.0 * u ** 4), 2)

    # -- stav jedného výsledku ------------------------------------------------
    @staticmethod
    def gap(key: tuple, k: int, rate: float) -> float:
        if rate <= 0.0:
            return INF
        u = h01(key, k, "gap")
        u = min(max(u, 1e-12), 1.0 - 1e-12)
        return -math.log(1.0 - u) / rate

    def reset(self, key: tuple, st: list, fixture_id: str, start_s: float) -> None:
        st[T_EV] = -INF
        st[S_ODDS] = self.base_odds(*key)
        st[S_DT] = OPEN
        st[S_UNTIL] = 0.0
        st[S_K] = 0
        st[S_NEXT] = self.epoch + self.gap(key, 1, self.rate_per_sec(fixture_id, start_s, self.epoch))
        st[SHOWN_ODDS] = st[S_ODDS]
        st[SHOWN_DT] = OPEN

    def step(self, key: tuple, st: list, fixture_id: str, start_s: float) -> None:
        """Aplikuje najbližšiu udalosť a naplánuje ďalšiu (deterministické poradie)."""
        t_ev = st[S_NEXT]
        k = st[S_K] + 1
        st[T_EV] = t_ev
        st[S_K] = k
        if h01(key, k, "susp") < self.cfg.suspend_prob:
            lo, hi = self.cfg.suspend_sec
            st[S_DT] = SUSPENDED
            st[S_UNTIL] = t_ev + (lo + (hi - lo) * h01(key, k, "dur")) / self.scale
        else:
            amp = self.cfg.odds_amp
            factor = math.exp((h01(key, k, "f") * 2.0 - 1.0) * amp)
            st[S_ODDS] = round(min(ODDS_MAX, max(ODDS_MIN, st[S_ODDS] * factor)), 2)
            st[S_DT] = OPEN
            st[S_UNTIL] = 0.0
        st[S_NEXT] = t_ev + self.gap(key, k + 1, self.rate_per_sec(fixture_id, start_s, t_ev))

    def advance(self, key: tuple, st: list, fixture_id: str, start_s: float, now: float) -> None:
        while st[S_NEXT] <= now:
            self.step(key, st, fixture_id, start_s)

    @staticmethod
    def shown(st: list, t: float) -> tuple[float, str]:
        if st[S_DT] == SUSPENDED and t < st[S_UNTIL]:
            return 1.0, SUSPENDED
        return st[S_ODDS], OPEN

    @staticmethod
    def next_change(st: list) -> float:
        """Najbližší čas, kedy sa môže zmeniť zobrazovaný stav (udalosť alebo koniec suspendu)."""
        if st[S_DT] == SUSPENDED and st[S_UNTIL] < st[S_NEXT]:
            return st[S_UNTIL]
        return st[S_NEXT]

    def new_state(self, key: tuple, fixture_id: str, start_s: float) -> list:
        st = [0.0] * 8
        self.reset(key, st, fixture_id, start_s)
        return st

    # -- API pre klienta (bench) ---------------------------------------------
    def state(self, fixture_id: str, market_id: str, outcome_id: str, start_s: float, t: float,
              *, cache: bool = True) -> tuple[float, str]:
        key = (fixture_id, market_id, outcome_id)
        st = self._memo.get(key) if cache else None
        if st is None or t < st[T_EV]:
            st = self.new_state(key, fixture_id, start_s)
            if cache:
                self._memo[key] = st
        self.advance(key, st, fixture_id, start_s, t)
        return self.shown(st, t)

    def clear(self) -> None:
        self._memo.clear()


# --------------------------------------------------------------------------- pamäť
class _Counters:
    """Vláknové počítadlá mocku (cache, render, udalosti)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.values: Counter = Counter()

    def inc(self, name: str, n: int = 1) -> None:
        with self._lock:
            self.values[name] += n

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return dict(self.values)


class _MarketBody:
    """JSON telo jedného trhu; kurzy a displayType sú rozpätia na prepis.

    Drží sa len výsledný text (nie zoznam častí) - pamäť ostáva na úrovni surového
    JSON datasetu. Prepis kurzu je splice na ~1 KB, takže je to lacnejšie ako
    znovu vygenerovať celý trh.
    """

    __slots__ = ("id", "type_id", "outcome_ids", "text", "slots")

    def __init__(self, market_id: str, type_id: str | None, outcome_ids: list[str],
                 text: str, slots: list[list[int]]) -> None:
        self.id = market_id
        self.type_id = type_id
        self.outcome_ids = outcome_ids
        self.text = text
        self.slots = slots          # [odds_start, odds_len, dt_start, dt_len] na výsledok

    def _shift(self, position: int, delta: int) -> None:
        if not delta:
            return
        for slot in self.slots:
            if slot[0] > position:
                slot[0] += delta
            if slot[2] > position:
                slot[2] += delta

    def patch(self, slot_index: int, odds: float, display: str) -> None:
        """Zapíše kurz a displayType (displayType je v JSON za kurzom, preto prvý).

        Po každom prepise sa musí uložiť aj nová dĺžka - dĺžky sa menia (OPEN 6 <->
        SUSPENDED 11 znakov, kurz prechodom 9.99 -> 10.5)."""
        slot = self.slots[slot_index]
        new_dt = '"' + display + '"'
        if self.text[slot[2]:slot[2] + slot[3]] != new_dt:
            self.text = self.text[:slot[2]] + new_dt + self.text[slot[2] + slot[3]:]
            self._shift(slot[2], len(new_dt) - slot[3])
            slot[3] = len(new_dt)
        new_odds = fmt_odds(odds)
        if self.text[slot[0]:slot[0] + slot[1]] != new_odds:
            self.text = self.text[:slot[0]] + new_odds + self.text[slot[0] + slot[1]:]
            self._shift(slot[0], len(new_odds) - slot[1])
            slot[1] = len(new_odds)


class FixtureData:
    """Všetko potrebné na vygenerovanie odpovede pre jeden zápas.

    Telá trhov sa stavajú lenivo (prvý request) - pamäť rastie s počtom dotknutých
    zápasov, nie s veľkosťou datasetu.
    """

    __slots__ = ("fixture_id", "key", "sport_id", "sport_type", "start_ms", "template", "cls",
                 "markets", "outcomes", "overview_idx", "overview_types", "lock",
                 "version", "next_change_at", "_body", "_body_version", "_gz", "_gz_version",
                 "truth", "counters", "market_type_ids")

    def __init__(self, fixture_id: str, key: str, sport_id: str, sport_type: str, start_ms: int,
                 template: str, cls: str, truth: Truth, counters: _Counters,
                 markets: list[_MarketBody], outcomes: list[list], overview_idx: tuple,
                 overview_types: tuple, market_type_ids: tuple) -> None:
        self.fixture_id = fixture_id
        self.key = key
        self.sport_id = sport_id
        self.sport_type = sport_type
        self.start_ms = start_ms
        self.template = template
        self.cls = cls
        self.markets = markets
        self.outcomes = outcomes
        self.overview_idx = overview_idx
        self.overview_types = overview_types
        self.market_type_ids = market_type_ids
        self.lock = threading.Lock()
        self.version = 0
        self.next_change_at = -INF
        self._body: bytes | None = None
        self._body_version = -1
        self._gz: bytes | None = None
        self._gz_version = -1
        self.truth = truth
        self.counters = counters

    # -- render ------------------------------------------------------------------
    def _advance(self, now: float) -> None:
        truth = self.truth
        start_s = self.start_ms / 1000.0
        next_min = INF
        changed = False
        self.counters.inc("advance_calls")
        for market_index, slot_index, key, st in self.outcomes:
            if st[S_NEXT] <= now:
                before = st[S_K]
                truth.advance(key, st, self.fixture_id, start_s, now)
                self.counters.inc("events", st[S_K] - before)
            odds, display = truth.shown(st, now)
            if st[SHOWN_ODDS] != odds or st[SHOWN_DT] != display:
                st[SHOWN_ODDS] = odds
                st[SHOWN_DT] = display
                self.markets[market_index].patch(slot_index, odds, display)
                changed = True
            nxt = truth.next_change(st)
            if nxt < next_min:
                next_min = nxt
        self.next_change_at = next_min
        if changed:
            self.version += 1

    def _raw(self, now: float) -> bytes:
        if now >= self.next_change_at:
            self._advance(now)
        if self._body is None or self._body_version != self.version:
            self._body = ("[" + ",".join(m.text for m in self.markets) + "]").encode("utf-8")
            self._body_version = self.version
            self.counters.inc("body_render")
        else:
            self.counters.inc("body_cache_hit")
        return self._body

    def response(self, now: float, want_gzip: bool, level: int) -> tuple[bytes, bytes, bool]:
        """(surové telo, telo na drôte, použil sa gzip)."""
        with self.lock:
            raw = self._raw(now)
            if not want_gzip:
                return raw, raw, False
            if self._gz is None or self._gz_version != self._body_version:
                self._gz = gzip.compress(raw, level)
                self._gz_version = self._body_version
                self.counters.inc("gzip_render")
            else:
                self.counters.inc("gzip_cache_hit")
            return raw, self._gz, True

    def overview_body(self, now: float, indexes: Iterable[int]) -> bytes:
        with self.lock:
            if now >= self.next_change_at:
                self._advance(now)
            return ("[" + ",".join(self.markets[i].text for i in indexes) + "]").encode("utf-8")

    def overview_indexes(self, types: Sequence[str] | None) -> list[int]:
        if not types:
            return list(self.overview_idx)
        wanted = set(types)
        per_type: dict[str, int] = {}
        out: list[int] = []
        for i, m in enumerate(self.markets):
            if m.type_id not in wanted:
                continue
            per_type[m.type_id] = per_type.get(m.type_id, 0) + 1
            if per_type[m.type_id] <= 3:                 # typovaný prehľad: najviac ~3 línie na typ (zmerané)
                out.append(i)
        return out

    def market_count(self) -> int:
        return len(self.markets)

    def outcome_count(self) -> int:
        return len(self.outcomes)

    def meta(self) -> dict:
        return {
            "sport": self.sport_id,
            "type": self.sport_type,
            "start_ms": self.start_ms,
            "tmpl": self.template,
            "cls": self.cls,
            "markets": len(self.markets),
            "outcomes": len(self.outcomes),
            "overview_types": list(self.overview_types),
            "overview_markets": len(self.overview_idx),
        }


def _split_sizes(count: int, seed: int, salt: str) -> list[int]:
    """Rozdelí počet zápasov na turnaje veľkosti 5-20 (posledný zvyšok sa pripojí)."""
    sizes: list[int] = []
    left = count
    i = 0
    while left > 0:
        size = min(left, 5 + int(h01(seed, "size", salt, i) * 16))
        left -= size
        if 0 < left < 5:
            size += left
            left = 0
        sizes.append(size)
        i += 1
    return sizes


class Dataset:
    """Syntetická štruktúra (športy, turnaje, zápasy) + telá trhov a pravda o kurzoch."""

    def __init__(self, cfg: MockConfig, epoch: float) -> None:
        self.cfg = cfg
        self.epoch = float(epoch)
        self.base = Path(cfg.fixtures_dir) if cfg.fixtures_dir else _fixtures_base()
        self.truth = Truth(epoch, cfg)
        self.counters = _Counters()
        self.build_sec = 0.0
        self.sports: list[dict] = []
        self.tournaments: dict[str, dict] = {}
        self.sport_tournaments: dict[str, list[str]] = {}
        self.fixtures: dict[str, dict] = {}
        self.tournament_fixtures: dict[str, list[dict]] = {}
        self.data: dict[str, FixtureData] = {}
        self.class_counts: Counter = Counter()
        self.warnings: list[str] = []
        self.templates: tuple[str, ...] = ()
        self._payloads: dict[str, tuple[bytes, bytes | None]] = {}
        self._payload_lock = threading.Lock()
        self._build()

    # -- stavba -----------------------------------------------------------------
    def _build(self) -> None:
        cfg = self.cfg
        sports_raw = _load_json("structure_sports_all.json", self.base)
        total_real = sum(int(s.get("fixturesCount") or 0) for s in sports_raw) or 1
        scale = cfg.fixtures / float(total_real)
        tourn_tmpl = _load_json("structure_sport_0w_tournaments.json", self.base)
        cat_names = [c["name"] for c in (tourn_tmpl.get("categories") or [])]
        tourn_names = [t["name"] for t in (tourn_tmpl.get("tournaments") or [])]
        fixture_tmpl = self._fixture_template()
        templates = load_template_bodies()
        self.templates = tuple(sorted(templates))
        classes = {TEMPLATE_CLASS[key] for key in templates}
        mix = [(name, weight) for name, weight in cfg.mix if name in classes]
        missing_mix = [name for name, _weight in cfg.mix if name not in classes]
        if missing_mix:
            self.warnings.append(
                f"chýbajú šablóny pre triedy {missing_mix} - zmes sa prepočítala na {mix}")
        if not mix:
            mix = [(name, 1.0) for name in sorted(classes)]
        pool = self._participant_pool()
        weights = [(name, weight) for name, weight, _lo, _hi in cfg.shares]
        spans = {name: (lo, hi) for name, _w, lo, hi in cfg.shares}
        index = 0
        for sport in sports_raw:
            real = int(sport.get("fixturesCount") or 0)
            eligible = "MATCHES" in (sport.get("features") or []) and real > 0
            count = int(round(real * scale))
            self.sports.append(dict(sport, fixturesCount=count))
            tids: list[str] = []
            self.sport_tournaments[sport["id"]] = tids
            if not eligible or count <= 0:
                continue
            key = sport["id"].split(":")[-1]
            sizes = _split_sizes(count, cfg.seed, sport["id"])
            n_cat = max(1, (len(sizes) + 3) // 4)
            for j, size in enumerate(sizes):
                ci = j % n_cat
                cname = cat_names[ci % len(cat_names)] if cat_names and sport.get("type") == "ice-hockey" \
                    else f"{sport['name']} skupina {ci + 1}"
                category = {"id": f"ufo:ctgr:{key}-{ci:02d}", "sportId": sport["id"], "name": cname,
                            "sportSeoName": sport.get("seoName"), "seoName": _seo(cname) + f"-{key}",
                            "sportOrder": sport.get("order", 100), "order": 1000 + ci, "icon": "default.png",
                            "fixturesCount": 0, "filters": ["all", "today"], "features": ["MATCHES"]}
                tname = tourn_names[j % len(tourn_names)] if tourn_names and sport.get("type") == "ice-hockey" \
                    else f"{sport['name']} liga {j + 1}"
                tid = f"ufo:tour:{key}-{j:03d}"
                features = ["MATCHES"] if j % 5 else ["MATCHES", "OUTRIGHTS"]
                tournament = {"id": tid, "sportId": sport["id"], "categoryId": category["id"],
                              "name": tname, "sportSeoName": sport.get("seoName"),
                              "categorySeoName": category["seoName"], "seoName": _seo(tname) + f"-{key}-{j}",
                              "icon": "default.png", "sportOrder": sport.get("order", 100),
                              "categoryOrder": 10, "order": 1000000 + j, "fixturesCount": size,
                              "listUnderSport": bool(j % 2), "filters": ["all", "today", "tomorrow"],
                              "features": features}
                self.tournaments[tid] = tournament
                tids.append(tid)
                fixtures: list[dict] = []
                self.tournament_fixtures[tid] = fixtures
                for _ in range(size):
                    fid = f"ufo:mtch:b{index:05d}"
                    bucket = _pick(h01(cfg.seed, "bucket", index), weights)
                    lo, hi = spans[bucket]
                    start_ms = int((self.epoch + lo + h01(cfg.seed, "start", index) * (hi - lo)) * 1000)
                    cls = _pick(h01(cfg.seed, "cls", index), mix)
                    tmpl = self._pick_template(cls, sport, templates, index)
                    home = f"{pool[(2 * index) % len(pool)]} {index:05d}"
                    away = f"{pool[(2 * index + 1) % len(pool)]} {index:05d}"
                    data = self._build_data(fid, f"b{index:05d}", sport, start_ms, tmpl,
                                            templates[tmpl], cls)
                    self.data[fid] = data
                    fixture = self._fixture_json(fixture_tmpl, data, sport, tournament, home, away)
                    self.fixtures[fid] = fixture
                    fixtures.append(fixture)
                    self.class_counts[cls] += 1
                    index += 1

    def _fixture_template(self) -> dict:
        data = _load_json("structure_tournament_matches.json", self.base)
        first = next(iter(data.values()))
        return dict(first["fixtures"][0])

    def _participant_pool(self) -> list[str]:
        data = _load_json("structure_tournament_matches.json", self.base)
        names: list[str] = []
        for entry in data.values():
            for fixture in entry["fixtures"]:
                for part in fixture.get("participants") or []:
                    name = part.get("name")
                    if name and name not in names:
                        names.append(name)
        return names or ["Tím"]

    def _pick_template(self, cls: str, sport: dict, templates: dict[str, list], index: int) -> str:
        candidates = [key for key in templates if TEMPLATE_CLASS.get(key) == cls] or sorted(templates)
        prefix = TYPE_PREFIX.get(sport.get("type") or "")
        if prefix:
            matching = [key for key in candidates
                        if str(templates[key][0].get("marketTypeId") or "").split("-")[0].endswith(prefix)]
            if matching:
                candidates = matching
        weights = [(key, 1.0) for key in candidates]
        return _pick(h01(self.cfg.seed, "tmpl", index), weights)

    def _build_data(self, fid: str, key: str, sport: dict, start_ms: int, tmpl: str, body: list,
                    cls: str) -> FixtureData:
        truth = self.truth
        start_s = start_ms / 1000.0
        tmpl_key = str(body[0].get("fixtureId") or "").split(":")[-1]
        markets: list[_MarketBody] = []
        outcomes: list[list] = []
        type_order: list[str] = []
        for market in body:
            mtype = market.get("marketTypeId")
            if mtype and mtype not in type_order:
                type_order.append(mtype)
            m2 = dict(market)
            raw_outcomes = [dict(o) for o in (market.get("outcomes") or [])]
            m2["outcomes"] = raw_outcomes
            market_id = str(market.get("id") or "").replace(tmpl_key, key)
            m2["id"] = market_id
            m2["fixtureId"] = fid
            m2["kind"] = "PREMATCH"
            base_odds: list[float] = []
            outcome_ids: list[str] = []
            for slot_index, outcome in enumerate(raw_outcomes):
                outcome_id = str(outcome.get("id") or "").replace(tmpl_key, key)
                outcome["id"] = outcome_id
                outcome["marketId"] = market_id
                base = truth.base_odds(fid, market_id, outcome_id)
                outcome["previousOdds"] = base
                outcome["odds"] = f"\x00O{slot_index}\x00"
                outcome["displayType"] = f"\x00D{slot_index}\x00"
                base_odds.append(base)
                outcome_ids.append(outcome_id)
            text = json.dumps(m2, ensure_ascii=False, separators=(",", ":")).replace(tmpl_key, key)
            parts = _SENT_RE.split(text)
            if len(parts) % 3 != 1:
                raise RuntimeError(f"sentinel split zlyhal pre trh {market_id} ({len(parts)} častí)")
            # časti: text, (typ, index, text)* - pozície kurzov a displayType
            slots: list[list[int]] = [[0, 0, 0, 0] for _ in raw_outcomes]
            pieces = [parts[0]]
            position = len(parts[0])
            for i in range(1, len(parts), 3):
                kind, slot_index, chunk = parts[i], int(parts[i + 1]), parts[i + 2]
                if kind == "O":
                    value = fmt_odds(base_odds[slot_index])
                    slots[slot_index][0], slots[slot_index][1] = position, len(value)
                elif kind == "D":
                    value = '"' + OPEN + '"'
                    slots[slot_index][2], slots[slot_index][3] = position, len(value)
                else:
                    raise RuntimeError(f"neznámy sentinel {kind!r} v trhu {market_id}")
                length = len(value)
                pieces.append(value)
                pieces.append(chunk)
                position += length + len(chunk)
            market_index = len(markets)
            markets.append(_MarketBody(market_id, mtype, outcome_ids, "".join(pieces), slots))
            for slot_index, outcome_id in enumerate(outcome_ids):
                okey = (fid, market_id, outcome_id)
                st = truth.new_state(okey, fid, start_s)
                outcomes.append([market_index, slot_index, okey, st])
        sport_types = OVERVIEW_TYPES.get(sport.get("type") or "", ())
        present = tuple(t for t in sport_types if t in type_order)
        if not present:
            present = tuple(type_order[:3])
        present_set = set(present)
        overview_idx = tuple(i for i, m in enumerate(markets) if m.type_id in present_set)
        return FixtureData(fid, key, sport["id"], sport.get("type") or "", start_ms, tmpl, cls,
                           truth, self.counters, markets, outcomes, overview_idx, present,
                           tuple(type_order))

    @staticmethod
    def _fixture_json(tmpl: dict, data: FixtureData, sport: dict, tournament: dict,
                      home: str, away: str) -> dict:
        out = dict(tmpl)
        key = data.key
        out.update({
            "id": data.fixture_id,
            "sportId": sport["id"],
            "categoryId": tournament["categoryId"],
            "tournamentId": tournament["id"],
            "sportradarIds": [f"{72000000 + int(key[1:])}"],
            "kind": "PREMATCH",
            "name": f"{home} - {away}",
            "sportSeoName": sport.get("seoName"),
            "categorySeoName": tournament["categorySeoName"],
            "tournamentSeoName": tournament["seoName"],
            "seoName": f"{_seo(home)}-{_seo(away)}",
            "participants": [
                {"id": f"ufo:team:{key}-h", "name": home, "type": "HOME", "icon": "default.png"},
                {"id": f"ufo:team:{key}-a", "name": away, "type": "AWAY", "icon": "default.png"},
            ],
            "startDatetime": data.start_ms,
            "totalMarketCount": data.market_count(),
            "marketTypeIds": list(data.market_type_ids),
            "hasMarkets": True,
            "status": "ACTIVE",
        })
        return out

    # -- odpovede statickej štruktúry --------------------------------------------
    def _payload(self, cache_key: str, obj: Any) -> tuple[bytes, bytes | None]:
        with self._payload_lock:
            cached = self._payloads.get(cache_key)
            if cached is not None:
                return cached
        raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        gz = gzip.compress(raw, self.cfg.gzip_level) if len(raw) >= self.cfg.gzip_min_bytes else None
        with self._payload_lock:
            self._payloads[cache_key] = (raw, gz)
        return raw, gz

    def sports_payload(self) -> tuple[bytes, bytes | None]:
        return self._payload("sports", self.sports)

    def tournaments_payload(self, sid: str) -> tuple[bytes, bytes | None] | None:
        if sid not in self.sport_tournaments:
            return None
        sport = next((s for s in self.sports if s["id"] == sid), None)
        items = [self.tournaments[t] for t in self.sport_tournaments[sid]]
        payload = {"sport": sport, "categories": [], "tournaments": items}
        return self._payload(f"tournaments:{sid}", payload)

    def matches_payload(self, tid: str) -> tuple[bytes, bytes | None] | None:
        tournament = self.tournaments.get(tid)
        if tournament is None:
            return None
        fixtures = self.tournament_fixtures.get(tid) or []
        # konzistencia: fixturesCount v odpovedi musí sedieť s počtom zápasov
        payload = {"tournament": dict(tournament, fixturesCount=len(fixtures)), "fixtures": fixtures}
        return self._payload(f"matches:{tid}", payload)

    # -- meta -------------------------------------------------------------------
    def meta(self) -> dict:
        return {
            "epoch": self.epoch,
            "fixtures": len(self.data),
            "markets": sum(d.market_count() for d in self.data.values()),
            "outcomes": sum(d.outcome_count() for d in self.data.values()),
            "sports": len(self.sports),
            "tournaments": len(self.tournaments),
            "build_sec": self.build_sec,
            "time_scale": self.cfg.time_scale,
            "unknown_overview": self.cfg.unknown_overview,
            "class_counts": dict(self.class_counts),
            "templates": list(self.templates),
            "fixtures_dir": str(self.base),
            "missing_templates": missing_templates(self.base),
            "warnings": list(self.warnings),
            "assumptions": self.cfg.assumptions(),
            "fixture": {fid: d.meta() for fid, d in self.data.items()},
        }

    def stats(self) -> dict:
        return {
            "epoch": self.epoch,
            "build_sec": self.build_sec,
            "fixtures": len(self.data),
            "tournaments": len(self.tournaments),
            "sports": len(self.sports),
            "markets": sum(d.market_count() for d in self.data.values()),
            "outcomes": sum(d.outcome_count() for d in self.data.values()),
            "class_counts": dict(self.class_counts),
            "counters": self.counters.snapshot(),
            "templates": list(self.templates),
            "fixtures_dir": str(self.base),
            "missing_templates": missing_templates(self.base),
            "warnings": list(self.warnings),
        }


# --------------------------------------------------------------------------- HTTP
class _Bucket:
    """Token bucket (req/s, burst); vracia čakanie v sekundách alebo None."""

    def __init__(self, rate: float | None, burst: float) -> None:
        self.rate = rate
        self.capacity = max(1.0, float(burst))
        self.tokens = self.capacity
        self.updated = time.monotonic()
        self.lock = threading.Lock()

    def take(self) -> float | None:
        if self.rate is None:
            return None
        with self.lock:
            now = time.monotonic()
            self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
            self.updated = now
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return None
            return max(1.0, math.ceil((1.0 - self.tokens) / self.rate))


class _Stats:
    """Počty podľa endpointov, stavové kódy, bajty, latencia, CPU."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.started = time.time()
        self.by_endpoint: dict[str, dict] = {}
        self.by_status: Counter = Counter()
        self.total = 0
        self.raw_bytes = 0
        self.wire_bytes = 0
        self.gzip_responses = 0
        self.throttled = 0
        self.rejected = 0
        self.concurrency_waits = 0
        self.handling_ms: list[float] = []

    def record(self, endpoint: str, status: int, raw: int, wire: int, ms: float, *, gzip_used: bool,
               throttled: bool = False, control: bool = False) -> None:
        now = time.time()
        with self.lock:
            entry = self.by_endpoint.get(endpoint)
            if entry is None:
                entry = {"count": 0, "status": {}, "raw": 0, "wire": 0, "first_at": now, "last_at": now}
                self.by_endpoint[endpoint] = entry
            entry["count"] += 1
            entry["status"][str(status)] = entry["status"].get(str(status), 0) + 1
            entry["raw"] += raw
            entry["wire"] += wire
            entry["last_at"] = now
            self.by_status[str(status)] += 1
            if not control:
                self.total += 1
                self.raw_bytes += raw
                self.wire_bytes += wire
                if gzip_used:
                    self.gzip_responses += 1
                if throttled:
                    self.throttled += 1
                if len(self.handling_ms) < 20000:
                    self.handling_ms.append(ms)

    def snapshot(self, dataset: Dataset, extra: dict) -> dict:
        with self.lock:
            handling = sorted(self.handling_ms)
            by_endpoint = {k: dict(v, status=dict(v["status"])) for k, v in self.by_endpoint.items()}
            out = {
                "uptime": max(0.0, time.time() - self.started),
                "requests": self.total,
                "raw_bytes": self.raw_bytes,
                "wire_bytes": self.wire_bytes,
                "gzip_responses": self.gzip_responses,
                "throttled_429": self.throttled,
                "rejected_503": self.rejected,
                "concurrency_waits": self.concurrency_waits,
                "by_endpoint": by_endpoint,
                "by_status": dict(self.by_status),
                "handling_ms": _percentiles(handling),
            }
        out.update(dataset.stats())
        out.update(extra)
        return out


def _percentiles(values: Sequence[float]) -> dict[str, float]:
    if not values:
        return {"p50": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0, "n": 0}
    def pick(q: float) -> float:
        idx = min(len(values) - 1, int(round(q * (len(values) - 1))))
        return round(values[idx], 3)
    return {"p50": pick(0.50), "p95": pick(0.95), "p99": pick(0.99), "max": round(values[-1], 3),
            "n": len(values)}


def _rss_mb() -> float:
    import resource
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(rss / 2 ** 20 if sys.platform == "darwin" else rss / 1024.0, 1)


def _cpu_sec() -> float:
    import resource
    usage = resource.getrusage(resource.RUSAGE_SELF)
    return round(usage.ru_utime + usage.ru_stime, 3)


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128

    def __init__(self, address, handler, dataset: Dataset, cfg: MockConfig) -> None:
        super().__init__(address, handler)
        self.dataset = dataset
        self.cfg = cfg
        self.stats = _Stats()
        self.bucket = _Bucket(cfg.rate_limit, cfg.rate_burst)
        self.slots = threading.BoundedSemaphore(cfg.max_concurrent) if cfg.max_concurrent else None
        self.stopping = threading.Event()


def _fixture_ids(query: dict) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()
    for name in ("fixtureIds", "fixtureIds[]"):
        for value in query.get(name) or []:
            for part in str(value).split(","):
                part = part.strip()
                if part and part not in seen:
                    seen.add(part)
                    ids.append(part)
    return ids


def _market_types(query: dict) -> list[str] | None:
    types: list[str] = []
    for name in ("marketTypeIds", "marketTypeIds[]"):
        for value in query.get(name) or []:
            for part in str(value).split(","):
                part = part.strip()
                if part and part not in types:
                    types.append(part)
    return types or None


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "FortunaBenchMock/1.0"
    sys_version = ""

    server: _Server

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003 - API BaseHTTPRequestHandler
        if self.server.cfg.log_requests:
            sys.stderr.write("[benchmock] %s\n" % (fmt % args))

    def do_GET(self) -> None:  # noqa: N802 - API BaseHTTPRequestHandler
        self._serve()

    def do_POST(self) -> None:  # noqa: N802 - API BaseHTTPRequestHandler
        self._serve()

    def do_HEAD(self) -> None:  # noqa: N802 - API BaseHTTPRequestHandler
        self._serve()

    # -- odpoveď -----------------------------------------------------------------
    def _respond(self, status: int, payload: bytes, *, endpoint: str, raw_len: int, gzip_used: bool,
                 started: float, retry_after: int | None = None, count: bool = True,
                 control: bool = False, throttled: bool = False) -> None:
        headers = [("Content-Length", str(len(payload))), ("Cache-Control", "no-store"),
                   ("Content-Type", "application/json; charset=utf-8")]
        if gzip_used:
            headers.append(("Content-Encoding", "gzip"))
        if retry_after is not None:
            headers.append(("Retry-After", str(int(retry_after))))
        body = b"" if self.command == "HEAD" else payload
        try:
            self.send_response(status)
            for name, value in headers:
                self.send_header(name, value)
            self.end_headers()
            if body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass
        if count:
            self.server.stats.record(endpoint, status, raw_len, len(payload),
                                     (time.perf_counter() - started) * 1000.0, gzip_used=gzip_used,
                                     throttled=throttled, control=control)

    def _json(self, status: int, obj: Any, *, endpoint: str, started: float, count: bool = True,
              control: bool = False, retry_after: int | None = None, gzip_used: bool = False,
              payload: bytes | None = None, throttled: bool = False) -> None:
        raw = payload if payload is not None else json.dumps(obj).encode("utf-8")
        self._respond(status, raw, endpoint=endpoint, raw_len=len(raw), gzip_used=gzip_used,
                      started=started, retry_after=retry_after, count=count, control=control,
                      throttled=throttled)

    def _accepts_gzip(self) -> bool:
        return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

    def _delay(self, raw_len: int) -> None:
        cfg = self.server.cfg
        delay = cfg.latency_base_ms + cfg.latency_per_kb_ms * (raw_len / 1024.0)
        delay += random.uniform(-1.0, 1.0) * cfg.latency_jitter_ms
        if delay > 0:
            time.sleep(delay / 1000.0)

    # -- routovanie ---------------------------------------------------------------
    def _serve(self) -> None:
        started = time.perf_counter()
        try:
            parsed = urlparse(self.path)
            path = parsed.path or "/"
            if path.startswith(PREFIX):
                rel = path[len(PREFIX):] or "/"
            else:
                rel = path
            if rel in CONTROL_PATHS:
                self._control(rel, parse_qs(parsed.query, keep_blank_values=True), started)
                return
            if not rel.startswith("/"):
                rel = "/" + rel
            self._offer(rel, parse_qs(parsed.query, keep_blank_values=True), started)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            traceback.print_exc()
            try:
                self._json(500, {"error": "mock_error"}, endpoint="other", started=started)
            except Exception:
                pass

    def _control(self, rel: str, query: dict, started: float) -> None:
        server = self.server
        if rel == "/__health":
            self._json(200, {"ok": True}, endpoint="control", started=started, control=True)
            return
        if rel == "/__shutdown":
            server.stopping.set()
            self._json(200, {"ok": True}, endpoint="control", started=started, control=True)
            return
        if rel == "/__stats":
            extra = {"cpu_sec": _cpu_sec(), "rss_mb": _rss_mb(), "threads": threading.active_count(),
                     "rate_limit": server.cfg.rate_limit, "max_concurrent": server.cfg.max_concurrent,
                     "latency_base_ms": server.cfg.latency_base_ms,
                     "latency_per_kb_ms": server.cfg.latency_per_kb_ms}
            self._json(200, server.stats.snapshot(server.dataset, extra), endpoint="control",
                       started=started, control=True)
            return
        if rel == "/__meta":
            with server.dataset._payload_lock:
                cached = server.dataset._payloads.get("meta")
            if cached is None:
                raw = json.dumps(server.dataset.meta(), ensure_ascii=False,
                                 separators=(",", ":")).encode("utf-8")
                cached = (raw, gzip.compress(raw, server.cfg.gzip_level))
                with server.dataset._payload_lock:
                    server.dataset._payloads["meta"] = cached
            self._json(200, None, payload=cached[0], endpoint="control", started=started, control=True)
            return
        if rel == "/__truth":
            fid = (query.get("fixture") or [""])[0]
            market_id = (query.get("market") or [""])[0]
            outcome_id = (query.get("outcome") or [""])[0]
            t = float((query.get("t") or [time.time()])[0])
            data = server.dataset.data.get(fid)
            if data is None:
                self._json(404, {"error": "unknown_fixture"}, endpoint="control", started=started,
                           control=True)
                return
            odds, display = server.dataset.truth.state(fid, market_id, outcome_id,
                                                       data.start_ms / 1000.0, t, cache=False)
            self._json(200, {"odds": odds, "display": display, "t": t}, endpoint="control",
                       started=started, control=True)
            return
        self._json(404, {"error": "not_found"}, endpoint="control", started=started, control=True)

    def _offer(self, rel: str, query: dict, started: float) -> None:
        dataset = self.server.dataset
        if rel == SPORTS_PATH:
            raw, gz = dataset.sports_payload()
            self._send_payload("sports", raw, gz, started)
            return
        if rel.startswith("/structure/api/v1_0/sport/") and rel.endswith("/tournaments"):
            sid = rel[len("/structure/api/v1_0/sport/"):-len("/tournaments")]
            payload = dataset.tournaments_payload(sid)
            if payload is None:
                self._json(404, {"error": "not_found"}, endpoint="tournaments", started=started)
            else:
                self._send_payload("tournaments", payload[0], payload[1], started)
            return
        if rel.startswith("/structure/api/v1_0/tournament/") and rel.endswith("/matches"):
            tid = rel[len("/structure/api/v1_0/tournament/"):-len("/matches")]
            payload = dataset.matches_payload(tid)
            if payload is None:
                self._json(404, {"error": "not_found"}, endpoint="matches", started=started)
            else:
                self._send_payload("matches", payload[0], payload[1], started)
            return
        if rel == OVERVIEW_PATH:
            self._markets("overview", _fixture_ids(query), query, started)
            return
        if rel.startswith("/markets/api/v1_0/codebook/sport/") and rel.endswith("/overview-market-types"):
            sid = rel[len("/markets/api/v1_0/codebook/sport/"):-len("/overview-market-types")]
            self._codebook(sid, started)
            return
        if rel.startswith("/markets/api/v1_0/fixture/") and rel.endswith("/markets"):
            fid = rel[len("/markets/api/v1_0/fixture/"):-len("/markets")]
            self._markets("detail", [fid], query, started)
            return
        self._json(404, {"error": "not_found"}, endpoint="other", started=started)

    def _codebook(self, sid: str, started: float) -> None:
        """Typy prehľadu športu: únia overview typov jeho zápasov (rovnaký tvar ako produkčný codebook)."""
        dataset = self.server.dataset
        if sid not in dataset.sport_tournaments:
            self._json(404, {"error": "not_found"}, endpoint="codebook", started=started)
            return
        types: list[str] = []
        for data in dataset.data.values():
            if data.sport_id != sid:
                continue
            for t in data.overview_types:
                if t not in types:
                    types.append(t)
        rows = [{"marketTypeId": t, "marketTypeName": t, "order": i} for i, t in enumerate(sorted(types))]
        raw = json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._respond(200, raw, endpoint="codebook", raw_len=len(raw), gzip_used=False, started=started)

    def _send_payload(self, endpoint: str, raw: bytes, gz: bytes | None, started: float) -> None:
        gzip_used = bool(self.server.cfg.gzip and gz is not None and self._accepts_gzip())
        payload = gz if gzip_used and gz is not None else raw
        self._delay(len(raw))
        self._respond(200, payload, endpoint=endpoint, raw_len=len(raw), gzip_used=gzip_used,
                      started=started)

    # -- trhy ---------------------------------------------------------------------
    def _markets(self, endpoint: str, ids: list[str], query: dict, started: float) -> None:
        server = self.server
        dataset = server.dataset
        if endpoint == "detail":
            if ids[0] not in dataset.data:
                self._json(404, {"error": "not_found"}, endpoint="detail", started=started)
                return
        elif not ids:
            self._json(200, {}, endpoint="overview", started=started)
            return
        wait = server.bucket.take()
        if wait is not None:
            self._json(429, {"error": "rate_limited"}, endpoint=endpoint, started=started,
                       retry_after=wait, throttled=True)
            return
        hold = False
        if server.slots is not None:
            if server.slots.acquire(blocking=False):
                hold = True
            elif server.cfg.over_limit == "503":
                server.stats.rejected += 1
                self._json(503, {"error": "busy"}, endpoint=endpoint, started=started, retry_after=1)
                return
            else:
                server.stats.concurrency_waits += 1
                hold = server.slots.acquire(timeout=60.0)
                if not hold:
                    server.stats.rejected += 1
                    self._json(503, {"error": "busy"}, endpoint=endpoint, started=started, retry_after=1)
                    return
        try:
            want_gzip = bool(server.cfg.gzip and self._accepts_gzip())
            now = time.time()
            if endpoint == "detail":
                raw, wire, gzip_used = dataset.data[ids[0]].response(now, want_gzip, server.cfg.gzip_level)
            else:
                types = _market_types(query)
                parts: list[str] = []
                for fid in ids:
                    data = dataset.data.get(fid)
                    if data is None:
                        if server.cfg.unknown_overview == "empty":
                            parts.append(json.dumps(fid) + ":[]")
                        continue
                    body = data.overview_body(now, data.overview_indexes(types))
                    parts.append(json.dumps(fid) + ":" + body.decode("utf-8"))
                raw = ("{" + ",".join(parts) + "}").encode("utf-8")
                gzip_used = bool(want_gzip and len(raw) >= server.cfg.gzip_min_bytes)
                wire = gzip.compress(raw, server.cfg.gzip_level) if gzip_used else raw
        except Exception:
            traceback.print_exc()
            self._json(500, {"error": "mock_error"}, endpoint=endpoint, started=started)
            return
        finally:
            if hold:
                server.slots.release()
        self._delay(len(raw))
        self._respond(200, wire, endpoint=endpoint, raw_len=len(raw), gzip_used=gzip_used, started=started)


# --------------------------------------------------------------------------- proces
def _stopper(httpd: _Server) -> None:
    httpd.stopping.wait(24 * 3600)
    try:
        httpd.shutdown()
    except Exception:
        pass


def _server_main(cfg: MockConfig, pipe: Any) -> None:
    try:
        epoch = time.time()
        started = time.perf_counter()
        dataset = Dataset(cfg, epoch)
        dataset.build_sec = time.perf_counter() - started
        httpd = _Server(("127.0.0.1", 0), _Handler, dataset, cfg)
        pipe.send({"port": httpd.server_address[1], "epoch": epoch, "build_sec": dataset.build_sec,
                   "fixtures": len(dataset.data),
                   "markets": sum(d.market_count() for d in dataset.data.values()),
                   "outcomes": sum(d.outcome_count() for d in dataset.data.values())})
        stopper = threading.Thread(target=_stopper, args=(httpd,), name="benchmock-stop", daemon=True)
        stopper.start()
        httpd.serve_forever(poll_interval=0.2)
        httpd.server_close()
    except Exception:
        try:
            pipe.send({"error": traceback.format_exc()})
        except Exception:
            traceback.print_exc()
        raise


class MockHandle:
    """Klientská rúčka na mock: štatistiky, meta, deterministická pravda, stop."""

    def __init__(self, proc: Any, root: str, info: dict, cfg: MockConfig) -> None:
        self.proc = proc
        self.root = root.rstrip("/")
        self.base_url = self.root + PREFIX
        self.info = dict(info)
        self.cfg = cfg
        self.epoch = float(info.get("epoch") or time.time())
        self.build_sec = float(info.get("build_sec") or 0.0)
        self._truth = Truth(self.epoch, cfg)
        self._meta: dict | None = None
        self._starts: dict[str, float] = {}
        self._overview: dict[str, tuple[str, ...]] = {}

    # -- HTTP ---------------------------------------------------------------------
    def _get_json(self, path: str, timeout: float = 60.0) -> dict:
        request = urllib.request.Request(self.root + path, headers={"Accept-Encoding": "identity"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))

    def stats(self) -> dict:
        return self._get_json("/__stats")

    def alive(self) -> bool:
        return bool(self.proc is not None and self.proc.is_alive())

    def stop(self, timeout: float = 15.0) -> None:
        try:
            self._get_json("/__shutdown", timeout=5.0)
        except Exception:
            pass
        proc = self.proc
        if proc is None:
            return
        proc.join(timeout)
        try:
            if proc.is_alive():
                proc.terminate()
                proc.join(5.0)
            if proc.is_alive():
                proc.kill()
                proc.join(2.0)
        except ValueError:
            pass

    # -- meta a pravda -------------------------------------------------------------
    def meta(self) -> dict:
        if self._meta is None:
            meta = self._get_json("/__meta", timeout=120.0)
            self._meta = meta
            for fid, item in (meta.get("fixture") or {}).items():
                self._starts[fid] = float(item["start_ms"]) / 1000.0
                self._overview[fid] = tuple(item.get("overview_types") or ())
        return self._meta

    def fixtures(self) -> dict[str, dict]:
        return self.meta().get("fixture") or {}

    def start_s(self, fixture_id: str) -> float:
        if not self._starts:
            self.meta()
        return self._starts[fixture_id]

    def overview_types(self, fixture_id: str) -> tuple[str, ...]:
        if not self._overview:
            self.meta()
        return self._overview.get(fixture_id, ())

    def truth_at(self, fixture_id: str, market_id: str, outcome_id: str, t: float,
                 *, cache: bool = True) -> tuple[float, str]:
        """(kurz, displayType) podľa rovnakej deterministickej funkcie ako server."""
        return self._truth.state(fixture_id, market_id, outcome_id, self.start_s(fixture_id), t,
                                 cache=cache)

    def truth(self, fixture_id: str, market_id: str, outcome_id: str, t: float | None = None,
              *, cache: bool = True) -> tuple[float, str]:
        """Pravda o kurze v čase `t` (default teraz) - rovnaká funkcia ako na serveri."""
        return self.truth_at(fixture_id, market_id, outcome_id,
                             time.time() if t is None else float(t), cache=cache)

    def clear_truth_cache(self) -> None:
        self._truth.clear()


def start_server(cfg: MockConfig | None = None, *, timeout: float = 300.0) -> tuple[str, MockHandle]:
    """Spustí mock v samostatnom procese; vráti (base_url, handle)."""
    cfg = cfg or MockConfig()
    context = mp.get_context("spawn")
    parent, child = context.Pipe(duplex=False)
    proc = context.Process(target=_server_main, args=(cfg, child), name="fortuna-benchmock", daemon=True)
    proc.start()
    child.close()
    if not parent.poll(timeout):
        proc.terminate()
        raise RuntimeError(f"benchmock sa nespustil do {timeout:.0f} s")
    try:
        info = parent.recv()
    finally:
        parent.close()
    if "error" in info:
        proc.join(5.0)
        raise RuntimeError("benchmock zlyhal pri štarte:\n" + str(info["error"]))
    root = f"http://127.0.0.1:{info['port']}"
    return root + PREFIX, MockHandle(proc, root, info, cfg)


if __name__ == "__main__":  # ručné spustenie mocku (ladenie)
    count = int(sys.argv[1]) if len(sys.argv) > 1 else 300
    base_url, handle = start_server(MockConfig(fixtures=count))
    print(f"benchmock: {base_url} (fixtures={count}, build={handle.build_sec:.1f} s) - Ctrl+C koniec")
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        handle.stop()
    print("benchmock: koniec")
