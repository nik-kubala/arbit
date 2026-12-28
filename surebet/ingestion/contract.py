"""Jednotný kontrakt kurzov medzi adaptérom stávkovky a zvyškom scannera – `surebet-odds/1`.

Adaptér odovzdáva VŠETKO, čo u stávkovky našiel (šport, súťaž, zápas, trh, výsledok, kurz), aj trhy,
ktorým scanner nerozumie. Význam trhu (`Semantics`) je voliteľný a explicitný: kto ho nevie doložiť,
nechá `semantics=None` a dôvod napíše do `note`. Arbitráž porovnáva výhradne trhy s rovnakým významom,
nikdy podľa podobného názvu (prevod na kľúče scannera je v `semantics.py`, export v `bridge.py`).

Jednotka prenosu je `Batch`:
  snapshot  úplný stav zdroja – zápas, ktorý v ňom nie je, prestal existovať
  delta     zmeny od `after` (seq predchádzajúcej dávky): celé zápasy (`fixtures`), zrušené zápasy
            (`removed`) a potvrdenia bez zmeny obsahu (`confirmed`)
Kontinuitu stráži `store.OddsStore` cez (epoch, after, seq); strata dávky = zdroj je nepoužiteľný až do
ďalšej snímky. Zápas sa vždy posiela celý (nahrádza predchádzajúci stav), takže čitateľ nikdy nevidí
polovičnú zmenu. Ten istý zápas v `removed` aj `fixtures` tej istej delty = nová generácia (odstránenie
a opätovné pridanie medzi dvoma odbermi): čitateľ ho najprv zruší a potom pridá, čím stratí spojitosť.

Verzia: `rodina/major`. Nové nepovinné polia major nemenia (čitateľ neznáme kľúče ignoruje); zmena
významu existujúceho poľa = nový major a `store` takú dávku odmietne.
"""
from __future__ import annotations

import itertools
import json
import math
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

try:
    import orjson
except ImportError:
    orjson = None

_INF = math.inf
_NEG_INF = -math.inf

from ..identity import SquadClass, UNKNOWN
from ..markets import interval_role, role_interval   # interval_role: adaptéry skladajú roly „od:do“

SCHEMA_FAMILY, SCHEMA_MAJOR = "surebet-odds", 1
SCHEMA = f"{SCHEMA_FAMILY}/{SCHEMA_MAJOR}"

OPEN, SUSPENDED, CLOSED = "open", "suspended", "closed"
STATUSES = (OPEN, SUSPENDED, CLOSED)
SNAPSHOT, DELTA = "snapshot", "delta"
CLOCK_AHEAD_SEC = 5.0              # väčší časový posun vpred nie je platné potvrdenie

# Rodiny trhov, ktorých význam vie kontrakt opísať. Rola výsledku je z pohľadu DOMÁCICH (prvý účastník).
WINNER, DOUBLE_CHANCE, DRAW_NO_BET, TOTALS, HANDICAP, BTTS, ODD_EVEN = (
    "winner", "double_chance", "draw_no_bet", "totals", "handicap", "btts", "odd_even")
# Intervalové rodiny (way 1): každý výber je interval celých čísel „od:do“ (prázdna hranica = otvorená),
# výbery sa smú prekrývať aj nepokryť všetko. RANGE = počet (gólov/bodov…, voliteľne jedného tímu):
# presný počet „2:2“, rozpätie „2:3“, „5+“ = „5:“. MARGIN = rozdiel domáci − hostia: „X“ = „0:0“,
# „domáci o 2“ = „2:2“, „hostia o 3+“ = „:-3“. Zvyšok („iný“) nie je interval -> výber bez roly.
RANGE, MARGIN = "range", "margin"
INTERVAL = (RANGE, MARGIN)
# Kombinovaný výsledkový trh (1X2 a počet gólov, výsledok a obaja dajú gól, polčas/zápas…): `parts` sú
# úplné významy častí v kanonickom poradí (_COMBO_PARTS, obdobie pred zápasom), výsledok je spojenie
# rolí častí znakom „+“ v tom istom poradí („home+over“, „draw+home“ = remíza v polčase, domáci v zápase).
COMBO = "combo"
_COMBO_PARTS = (WINNER, TOTALS, BTTS)
ROLES: dict[str, dict[int, tuple[str, ...]]] = {
    WINNER: {2: ("home", "away"), 3: ("home", "draw", "away")},
    DOUBLE_CHANCE: {3: ("1X", "X2", "12")},
    DRAW_NO_BET: {2: ("home", "away")},
    TOTALS: {2: ("over", "under")},
    HANDICAP: {2: ("home", "away"), 3: ("home", "draw", "away")},
    BTTS: {2: ("yes", "no")},
    ODD_EVEN: {2: ("odd", "even")},
    RANGE: {1: ()},
    MARGIN: {1: ()},
    COMBO: {},                       # počet výsledkov = súčin častí (Semantics.roles)
}
# Čo sa počíta do výsledku: riadny hrací čas / vrátane predĺženia a rozstrelu / šport predĺženie nemá
REGULATION, OVERTIME, NOT_APPLICABLE = "regulation", "overtime", "na"
SCOPES = (REGULATION, OVERTIME, NOT_APPLICABLE)
UNITS = ("goals", "points", "sets", "games", "maps", "corners")
MATCH = "match"
_PERIOD = re.compile(r"^(match|[a-z]+[0-9]{1,2})$")      # match, half1, period2, set1, quarter3, map1 …
_LINED = (TOTALS, HANDICAP)
_UNIT_ONLY = (RANGE, MARGIN, ODD_EVEN)


class ContractError(ValueError):
    """Dávka alebo jej časť nezodpovedá kontraktu."""


@dataclass(frozen=True, slots=True)
class Semantics:
    """Význam trhu nezávislý od stávkovky. Dva trhy sú porovnateľné len pri ZHODE všetkých polí."""
    family: str
    way: int                        # počet výsledkov trhu (2 alebo 3)
    period: str = MATCH             # match / half1 / set1 …
    scope: str = REGULATION         # regulation / overtime / na
    unit: str | None = None         # totals/handicap/interval/odd_even: goals / points / sets / games / maps / corners
    line: float | None = None       # totals: čiara; handicap: čiara DOMÁCICH
    side: str | None = None         # totals/range/odd_even jedného tímu: home / away
    parts: tuple[Semantics, ...] = ()   # combo: významy častí (ostatné polia combo trhu ostávajú predvolené)

    def problems(self) -> list[str]:
        out = []
        if not isinstance(self.family, str):
            return [f"neznáma rodina trhu {self.family!r}"]
        ways = ROLES.get(self.family)
        if ways is None:
            return [f"neznáma rodina trhu {self.family!r}"]
        if self.family == COMBO:
            return self._combo_problems()
        if self.parts:
            return [f"{self.family} nesmie mať časti"]
        if type(self.way) is not int or self.way not in ways:
            out.append(f"{self.family} nemôže mať {self.way} výsledky")
        if type(self.period) is not str:
            if not isinstance(self.period, str) or (self.period != MATCH and not _PERIOD.match(self.period)):
                out.append(f"neplatné obdobie {self.period!r}")
        elif self.period != MATCH and not _PERIOD.match(self.period):
            out.append(f"neplatné obdobie {self.period!r}")
        if self.scope not in SCOPES:
            out.append(f"neplatný rozsah {self.scope!r}")
        if self.family in _LINED:
            if self.unit not in UNITS:
                out.append(f"{self.family} bez jednotky")
            if not _finite(self.line):
                out.append(f"{self.family} bez čiary")
        elif self.family in _UNIT_ONLY:
            if self.unit not in UNITS:
                out.append(f"{self.family} bez jednotky")
            if self.line is not None:
                out.append(f"{self.family} nesmie mať čiaru")
        elif self.unit is not None or self.line is not None:
            out.append(f"{self.family} nesmie mať čiaru ani jednotku")
        if self.side is not None and (self.family not in (TOTALS, RANGE, ODD_EVEN) or self.side not in ("home", "away")):
            out.append(f"neplatná strana {self.side!r}")
        return out

    def _combo_problems(self) -> list[str]:
        parts = self.parts if isinstance(self.parts, tuple) else ()
        if len(parts) < 2 or not all(isinstance(p, Semantics) and p.family in _COMBO_PARTS and p.side is None
                                     and not p.problems() for p in parts):
            return ["combo: aspoň dve platné časti 1X2 / totals / btts bez strany"]
        order = [(_COMBO_PARTS.index(p.family), p.period == MATCH, p.period) for p in parts]
        out = [] if order == sorted(set(order)) else ["combo: časti v kanonickom poradí bez duplicít"]
        if (self.way, self.period, self.scope, self.unit, self.line, self.side) != \
                (len(self.roles()), MATCH, REGULATION, None, None, None):
            out.append("combo: way = počet kombinácií, ostatné polia predvolené (význam nesú časti)")
        return out

    def role_ok(self, role: str) -> bool:
        """Intervalové rodiny: rola je interval „od:do“ (počet nezáporný); ostatné: pevný zoznam rolí."""
        if self.family not in INTERVAL:
            return role in self.roles()
        iv = role_interval(role)
        return iv is not None and (self.family == MARGIN or iv[0] >= 0)

    def roles(self) -> tuple[str, ...]:
        if self.family == COMBO:
            return tuple("+".join(c) for c in itertools.product(*(ROLES[p.family][p.way] for p in self.parts)))
        return ROLES[self.family][self.way]


@dataclass(frozen=True, slots=True)
class Selection:
    id: str                         # ID výsledku u stávkovky
    name: str                       # pôvodný popis
    price: float | None             # desatinný kurz > 1; None = stávkovka kurz neponúka (pôvodná hodnota v extra)
    status: str = OPEN
    role: str | None = None         # home/draw/away/over/under/yes/no/1X/X2/12 – len pri trhu so Semantics
    extra: Mapping[str, Any] = field(default_factory=dict, compare=False)

    @property
    def offered(self) -> bool:
        return self.status == OPEN and self.price is not None


@dataclass(frozen=True, slots=True)
class Market:
    id: str                         # ID trhu u stávkovky (stabilné počas života trhu)
    name: str                       # pôvodný názov
    selections: tuple[Selection, ...]
    type_id: str | None = None      # ID/kód typu trhu u stávkovky (kľúč pre pravidlá a štatistiku pokrytia)
    status: str = OPEN
    semantics: Semantics | None = None
    note: str | None = None         # prečo trh nemá Semantics (neoverený typ, neočakávané výsledky…)
    observed_at: float = 0.0        # kedy tento obsah prišiel (lokálny čas prijatia)
    source_ts: float | None = None  # čas zmeny podľa stávkovky, ak ho uvádza
    transport: str = ""             # rest / ws / browser … (odkiaľ obsah je)
    confirmed_at: float | None = None   # trh potvrdzovaný iným tempom než zápas; None = platí Fixture.confirmed_at
    max_age: float | None = None        # None = platí Fixture.max_age
    extra: Mapping[str, Any] = field(default_factory=dict, compare=False)


@dataclass(frozen=True, slots=True)
class Fixture:
    id: str                         # ID zápasu u stávkovky
    name: str
    sport_raw: str                  # šport podľa stávkovky (ID alebo názov)
    confirmed_at: float             # kedy adaptér naposledy potvrdil, že tento stav platí
    max_age: float                  # ako dlho po confirmed_at smie scanner kurzy použiť (s)
    markets: tuple[Market, ...] = ()
    sport: str | None = None        # šport scannera (soccer, icehockey…); None = scanner ho nepozná
    competition: str = ""
    competition_id: str | None = None
    home: str | None = None
    away: str | None = None
    start: float | None = None      # unix čas začiatku
    live: bool = False
    status: str = OPEN
    complete: bool = True           # markets = úplný zoznam trhov zápasu (detail), nie len výber z prehľadu
    declared_markets: int | None = None   # počet trhov, ktorý stávkovka pri zápase sama uvádza
    observed_at: float = 0.0
    source_ts: float | None = None
    url: str | None = None
    score: str | None = None
    clock: str | None = None
    extra: Mapping[str, Any] = field(default_factory=dict, compare=False)
    refs: Mapping[str, str] = field(default_factory=dict)  # zmena kotvy je obsahová delta, nie heartbeat
    # trieda účastníka ( gender/age/reserve ) podľa mena a súťaže (identity.SquadClass); None = adaptér nevie
    squad: "SquadClass | None" = None
    identity_conflict: bool = False  # nevyhodnotiteľná alebo rozporná hlavička; kurzy sa stále zbierajú
    participant_ids: tuple[str | None, str | None] | None = None  # natívne HOME, AWAY, nie spoločné ID
    identity_extra_refs: tuple[tuple[str, str, str], ...] = ()  # šport, namespace, ID; iba veto
    # Šport, výkop, HOME, AWAY, súťaž; alternatívna hlavička nikdy nenesie ceny.
    identity_extra_headers: tuple[tuple[str, float, str, str, str], ...] = ()

    def __post_init__(self):
        # Rovnaká hranica pre lokálny Batch aj JSON. Chybný doklad nikdy nepovýšime na reťazcové ID.
        conflict = self.identity_conflict is not False
        if type(self.refs) is not dict and not isinstance(self.refs, Mapping):
            conflict = True
            object.__setattr__(self, "refs", {})
        elif self.refs:
            refs = {k: str(v) for k, v in self.refs.items() if isinstance(k, str) and k.strip()
                    and (type(v) is int or (isinstance(v, str) and v.strip()))}
            conflict |= len(refs) != len(self.refs)
            object.__setattr__(self, "refs", refs)
        if self.competition_id is not None and not isinstance(self.competition_id, str):
            conflict = True
            object.__setattr__(self, "competition_id", None)
        pair = self.participant_ids
        if pair is not None:
            valid = (isinstance(pair, (tuple, list)) and len(pair) == 2 and pair[0] != pair[1]
                     and all(x is None or (isinstance(x, str) and x.strip()) for x in pair))
            conflict |= not valid
            object.__setattr__(self, "participant_ids", tuple(pair) if valid else None)
        alternatives = self.identity_extra_refs
        if alternatives or not isinstance(alternatives, (tuple, list)):
            conflict = True
            clean = {
                tuple(ref) for ref in alternatives if isinstance(ref, (tuple, list))
                and len(ref) == 3 and isinstance(ref[0], str)
                and all(isinstance(x, str) and x.strip() for x in ref[1:])
            } if isinstance(alternatives, (tuple, list)) else set()
            object.__setattr__(self, "identity_extra_refs", tuple(sorted(clean)))
        elif isinstance(alternatives, list):
            object.__setattr__(self, "identity_extra_refs", ())
        headers = self.identity_extra_headers
        if headers or not isinstance(headers, (tuple, list)):
            conflict = True
            clean_headers = set()
            if isinstance(headers, (tuple, list)):
                for row in headers:
                    if not isinstance(row, (tuple, list)) or len(row) != 5:
                        continue
                    sport, start, home, away, league = row
                    if (all(isinstance(s, str) and s.strip() for s in (sport, home, away))
                            and isinstance(league, str) and type(start) in (int, float)
                            and -62135596800 <= start < 253402300800):
                        clean_headers.add((sport, start, home, away, league))
            object.__setattr__(self, "identity_extra_headers", tuple(sorted(clean_headers)))
        elif isinstance(headers, list):
            object.__setattr__(self, "identity_extra_headers", ())
        if conflict:
            object.__setattr__(self, "identity_conflict", True)


@dataclass(frozen=True, slots=True)
class Health:
    usable: bool                    # smie scanner kurzy tohto zdroja použiť?
    state: str                      # connected / syncing / stale / blocked / stopped (text pre človeka)
    reasons: tuple[str, ...] = ()
    ttl: float = 60.0               # ďalšia dávka príde najneskôr o toľkoto sekúnd, inak je zdroj stale


@dataclass(frozen=True, slots=True)
class Coverage:
    """Čo stávkovka podľa objavovania ponúka (strana „známe“); čo sa naozaj zozbieralo, počíta store."""
    declared: Mapping[str, int] = field(default_factory=dict)   # sports / competitions / fixtures / markets
    pending: Mapping[str, int] = field(default_factory=dict)    # známe, ale ešte nestiahnuté
    complete: bool | None = None    # adaptér tvrdí, že objavovanie prešlo celé (None = nevie)
    gaps: tuple[str, ...] = ()      # známe medzery slovne (neprístupné športy, limity odberov…)


class _LocalHints:
    # Not a dataclass field: never serialized or carried into another batch by replace().
    __slots__ = ("_local_selections",)


@dataclass(frozen=True, slots=True)
class Batch(_LocalHints):
    bookmaker: str                  # identita stávkovky v scanneri (FortunaSK)
    source: str                     # zdroj v rámci stávkovky (prematch / live / browser)
    epoch: str                      # mení sa pri reštarte zdroja; delta platí len v epoche svojej snímky
    seq: int
    kind: str
    at: float
    health: Health
    after: int | None = None        # delta: seq dávky, na ktorú nadväzuje
    fixtures: tuple[Fixture, ...] = ()
    removed: tuple[str, ...] = ()
    confirmed: tuple[tuple[str, float], ...] = ()
    coverage: Coverage | None = None
    schema: str = SCHEMA
    # (zápas, trh, čas): potvrdenie jednotlivých trhov bez prenosu celého zápasu; len pre čitateľa,
    # ktorý o ne požiada (`changes(..., market_level=True)`), inak ich store pošle ako celý zápas.
    market_confirmed: tuple[tuple[str, str, float], ...] = ()
    # Native receipt only. Never renew a market or fixture from this delta.
    selection_confirmed: tuple[tuple[str, str, str, float, str | None, float], ...] = ()

def _squad_out(s) -> dict | None:
    """SquadClass -> JSON (tri dimenzie, každá hodnota alebo unknown)."""
    if s is None:
        return None
    return {"gender": s.gender, "age": s.age, "reserve": s.reserve}


def _squad_in(d) -> "SquadClass | None":
    """JSON -> SquadClass; chýbajúci/neplatný objekt = None (fail closed, nikdy hádanka)."""
    if type(d) is not dict and not isinstance(d, Mapping):
        return None
    return SquadClass(*(str(d.get(k) or UNKNOWN) for k in ("gender", "age", "reserve")))

def _finite(v) -> bool:
    if type(v) is float:
        return _NEG_INF < v < _INF
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return False
    try:
        return math.isfinite(v)
    except OverflowError:
        return False

@dataclass(frozen=True, slots=True, eq=False)
class _Stamp(Mapping):
    """Immutable metadata for selections reconfirmed together on a local raw-cache hit."""
    confirmed_at: float

    def __iter__(self):
        return iter(("confirmed_at",))

    def __len__(self):
        return 1

    def __getitem__(self, key):
        if key == "confirmed_at":
            return self.confirmed_at
        raise KeyError(key)

    def get(self, key, default=None):
        return self.confirmed_at if key == "confirmed_at" else default


def selection_stamp(s: Selection) -> float | None:
    """Only explicit evidence; legacy captures have no request provenance."""
    cdp = s.extra.get("cdp")
    at = s.extra.get("confirmed_at")
    if cdp is not None:
        if not isinstance(cdp, Mapping) or cdp.get("legacy"):
            return None
        cell = cdp.get("confirmed_at")
        if "confirmed_at" in s.extra and (not _finite(at) or at != cell):
            return None
        at = cell
    return at if _finite(at) and at > 0 else None


def _check_receipts(rows) -> bool:
    if not isinstance(rows, (tuple, list)):
        return False
    seen = set()
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 6:
            return False
        fid, mid, sid, price, role, at = row
        if (not fid or not mid or not sid or type(fid) is not str or type(mid) is not str or type(sid) is not str
                or not valid_price(price) or (role is not None and type(role) is not str)
                or not _finite(at) or at <= 0 or row[:3] in seen):
            return False
        seen.add(row[:3])
    return True


def valid_price(v) -> bool:
    if type(v) is float:
        return 1.0 < v < _INF
    return _finite(v) and v > 1


def compatible(schema) -> bool:
    """Rovnaká rodina a major; nižší/vyšší major sa nečíta naslepo."""
    family, _, major = str(schema).partition("/")
    return family == SCHEMA_FAMILY and major == str(SCHEMA_MAJOR)


def market_problems(m: Market) -> list[str]:
    out = []
    if type(m) is not Market and not isinstance(m, Market):
        return ["neplatný trh"]
    mid = m.id
    if (type(mid) is not str and not isinstance(mid, str)) or not mid:
        return ["trh bez ID"]
    if m.status not in STATUSES:
        out.append(f"neplatný stav trhu {m.status!r}")
    sels = m.selections
    if type(sels) is not tuple and not isinstance(sels, (tuple, list)):
        return out + ["trh bez výberov"]
    m_extra = m.extra
    if type(m_extra) is not dict and not isinstance(m_extra, Mapping):
        out.append("neplatné extra trhu")
    obs = m.observed_at
    if not ((_NEG_INF < obs < _INF) if type(obs) is float else _finite(obs)):
        out.append("neplatné observed_at trhu")
    sem = m.semantics
    seen = set()
    roles: list[str] | None = [] if sem is not None else None
    for s in sels:
        if type(s) is not Selection and not isinstance(s, Selection):
            out.append("neplatný výber")
            continue
        sid = s.id
        if (type(sid) is not str and not isinstance(sid, str)) or not sid or sid in seen:
            out.append(f"výsledok bez ID alebo duplicitné ID {sid!r}")
        else:
            seen.add(sid)
        if s.status not in STATUSES:
            out.append(f"neplatný stav výsledku {s.status!r}")
        sp = s.price
        if sp is not None and not ((1.0 < sp < _INF) if type(sp) is float else valid_price(sp)):
            out.append(f"neplatný kurz {sp!r}")
        sr = s.role
        if sr is not None:
            if type(sr) is not str and not isinstance(sr, str):
                out.append(f"neplatná rola {sr!r}")
            elif sem is None:
                out.append("rola výsledku bez významu trhu")
            elif roles is not None:
                roles.append(sr)
        s_extra = s.extra
        if type(s_extra) is not dict and not isinstance(s_extra, Mapping):
            out.append("neplatné extra výberu")
    if sem is not None:
        if type(sem) is not Semantics and not isinstance(sem, Semantics):
            return out + ["neplatný význam trhu"]
        bad = sem.problems()
        if bad:
            return out + bad
        # K6/WP3.4: výber BEZ roly v trhu so významom nie je porušenie kontraktu – adaptér ho
        # nemapoval; most ho preskočí a spočíta (Report.role_less). Prísne zostáva všetko ostatné:
        # duplicitné aj neznáme roly trh vyradia celý.
        assert roles is not None
        if len(set(roles)) != len(roles):
            out.append(f"výsledky {roles} nezodpovedajú {sem.roles()}")
        elif sem.family not in INTERVAL:
            allowed = sem.roles()
            if not all(r in allowed for r in roles):
                out.append(f"výsledky {roles} nezodpovedajú {allowed}")
        elif not all(sem.role_ok(r) for r in roles):
            out.append(f"výsledky {roles} nezodpovedajú {sem.roles()}")
    mc = m.confirmed_at
    if mc is not None and not ((0.0 < mc < _INF) if type(mc) is float else (_finite(mc) and mc > 0)):
        out.append("neplatné confirmed_at trhu")
    ma = m.max_age
    if ma is not None and not ((0.0 < ma < _INF) if type(ma) is float else (_finite(ma) and ma > 0)):
        out.append("neplatné max_age trhu")
    return out


def fixture_problems(fx: Fixture) -> list[str]:
    """Chyby samotného zápasu (bez trhov) – taký zápas store odmietne celý."""
    if type(fx) is not Fixture and not isinstance(fx, Fixture):
        return ["neplatný zápas"]
    if (type(fx.id) is not str and not isinstance(fx.id, str)) or not fx.id:
        return ["zápas bez ID"]
    out = []
    if fx.status not in STATUSES:
        out.append(f"neplatný stav zápasu {fx.status!r}")
    if type(fx.live) is not bool:
        out.append(f"neplatné live {fx.live!r}")
    if type(fx.extra) is not dict and not isinstance(fx.extra, Mapping):
        out.append("neplatné extra zápasu")
    if type(fx.sport_raw) is not str and not isinstance(fx.sport_raw, str):
        out.append("neplatný sport_raw")
    if fx.sport is not None and type(fx.sport) is not str and not isinstance(fx.sport, str):
        out.append("neplatný sport")
    if type(fx.competition) is not str and not isinstance(fx.competition, str):
        out.append("neplatná súťaž")
    if fx.home is not None and type(fx.home) is not str and not isinstance(fx.home, str):
        out.append("neplatný home")
    if fx.away is not None and type(fx.away) is not str and not isinstance(fx.away, str):
        out.append("neplatný away")
    if fx.declared_markets is not None and (type(fx.declared_markets) is not int or fx.declared_markets < 0):
        out.append("neplatný declared_markets")
    ca = fx.confirmed_at
    if not ((0.0 < ca < _INF) if type(ca) is float else (_finite(ca) and ca > 0)):
        out.append("chýba confirmed_at")
    ma = fx.max_age
    if not ((0.0 < ma < _INF) if type(ma) is float else (_finite(ma) and ma > 0)):
        out.append("chýba max_age")
    obs = fx.observed_at
    if not ((_NEG_INF < obs < _INF) if type(obs) is float else _finite(obs)):
        out.append("neplatné observed_at")
    st = fx.start
    if st is not None and not ((_NEG_INF < st < _INF) if type(st) is float else _finite(st)):
        out.append("neplatný začiatok")
    if type(fx.markets) is not tuple and not isinstance(fx.markets, (tuple, list)):
        out.append("neplatné trhy")
    return out


def bad_markets(fx: Fixture) -> dict[str, list[str]]:
    """ID trhu -> chyby. Chybný trh store vyradí a zapíše; zvyšok zápasu ostáva."""
    if not isinstance(fx, Fixture) or not isinstance(fx.markets, (tuple, list)):
        return {}
    out: dict[str, list[str]] = {}
    seen = set()
    for m in fx.markets:
        bad = market_problems(m)
        mid = m.id if isinstance(m, Market) else None
        if isinstance(mid, str) and mid:
            if mid in seen:
                bad = bad + ["duplicitné ID trhu"]
            seen.add(mid)
        if bad:
            out.setdefault(str(mid), []).extend(bad)
    return out


def batch_problems(b: Batch) -> list[str]:
    """Chyby obálky (celá dávka sa odmietne). Chyby jednotlivých zápasov rieši store po jednom."""
    if not isinstance(b, Batch):
        return ["neplatná dávka"]
    out = []
    if not compatible(b.schema):
        out.append(f"nepodporovaná schéma {b.schema!r}")
    if (not isinstance(b.bookmaker, str) or not b.bookmaker
            or not isinstance(b.source, str) or not b.source
            or not isinstance(b.epoch, str) or not b.epoch):
        out.append("chýba bookmaker/source/epoch")
    if not isinstance(b.seq, int) or isinstance(b.seq, bool) or b.seq < 0:
        out.append("neplatné seq")
    if not isinstance(b.fixtures, (tuple, list)):
        out.append("neplatné fixtures")
    if b.kind == SNAPSHOT:
        if b.after is not None or b.removed or b.confirmed or b.market_confirmed or b.selection_confirmed:
            out.append("snapshot nesmie mať after/removed/confirmed/market_confirmed")
    elif b.kind == DELTA:
        if not isinstance(b.after, int) or isinstance(b.after, bool) or not 0 <= b.after <= b.seq:
            out.append("delta bez platného after")
        elif b.after == b.seq and (b.fixtures or b.removed or b.confirmed or b.market_confirmed or b.selection_confirmed):
            out.append("delta s after == seq nesmie niesť zmeny")
    else:
        out.append(f"neznámy druh dávky {b.kind!r}")
    if type(b.removed) is not tuple and not isinstance(b.removed, (tuple, list)):
        out.append("neplatné removed")
    else:
        for x in b.removed:
            if not (type(x) is str and x) and (not isinstance(x, str) or not x):
                out.append("neplatné removed")
                break
    if type(b.confirmed) is not tuple and not isinstance(b.confirmed, (tuple, list)):
        out.append("neplatné confirmed")
    else:
        for x in b.confirmed:
            if type(x) is tuple and len(x) == 2 and type(x[0]) is str and x[0] and type(x[1]) is float and 0.0 < x[1] < _INF:
                continue
            if not (isinstance(x, tuple) and len(x) == 2 and isinstance(x[0], str) and x[0]
                    and _finite(x[1]) and x[1] > 0):
                out.append("neplatné confirmed")
                break
    if type(b.market_confirmed) is not tuple and not isinstance(b.market_confirmed, (tuple, list)):
        out.append("neplatné market_confirmed")
    else:
        for x in b.market_confirmed:
            if (type(x) is tuple and len(x) == 3 and type(x[0]) is str and type(x[1]) is str
                    and type(x[2]) is float and 0.0 < x[2] < _INF):
                continue
            if not (isinstance(x, tuple) and len(x) == 3 and isinstance(x[0], str) and isinstance(x[1], str)
                    and _finite(x[2]) and x[2] > 0):
                out.append("neplatné market_confirmed")
                break
    if b.selection_confirmed != () and not _check_receipts(b.selection_confirmed):
        out.append("neplatné selection_confirmed")
    if not _finite(b.at):
        out.append("chýba čas dávky")
    if not isinstance(b.health, Health) or not _finite(b.health.ttl) or b.health.ttl <= 0:
        out.append("neplatné health.ttl")
    if b.coverage is not None and (
            not isinstance(b.coverage, Coverage)
            or (type(b.coverage.declared) is not dict and not isinstance(b.coverage.declared, Mapping))
            or (type(b.coverage.pending) is not dict and not isinstance(b.coverage.pending, Mapping))):
        out.append("neplatné coverage")
    return out


_REPEATED_TEXT = frozenset(("name", "type_id", "status", "note", "transport", "role",
                            "family", "period", "scope", "unit", "side"))


@lru_cache(maxsize=4096)
def _shared_text(value: str) -> str:
    return value


def _text(value):
    return _shared_text(value) if type(value) is str and len(value) <= 96 else value


# ------------------------------------------------------------------ JSON (prenos medzi procesmi a strojmi)

def _sem_out(s: Semantics | None, compact: bool = False) -> dict | None:
    if s is None:
        return None
    out = {"family": s.family, "way": s.way}
    if not compact or s.period != MATCH:
        out["period"] = s.period
    if not compact or s.scope != REGULATION:
        out["scope"] = s.scope
    if not compact or s.unit is not None:
        out["unit"] = s.unit
    if not compact or s.line is not None:
        out["line"] = s.line
    if not compact or s.side is not None:
        out["side"] = s.side
    if s.parts:
        out["parts"] = [_sem_out(p, compact) for p in s.parts]
    return out


# Iba nemenné skalárne významy. Ceny, čas, ID ani natívne extra sem nepatria.
_shared_semantics = lru_cache(maxsize=2048, typed=True)(Semantics)


def _sem_in(d: Mapping, _depth: int = 0) -> Semantics:
    if _depth > 8:
        raise ContractError("Semantics: príliš hlboké vnorenie parts")
    if type(d) is dict and "parts" not in d and "family" in d and "way" in d:
        family, way = d["family"], d["way"]
        period, scope = d.get("period", MATCH), d.get("scope", REGULATION)
        unit, line, side = d.get("unit"), d.get("line"), d.get("side")
        # -0.0 a +0.0 majú rovnaký kľúč, ale rozdielny zápis na drôte.
        if (type(way) is int and way in (2, 3)
                and (line is None or type(line) is float and line != 0 and math.isfinite(line))
                and all(v is None or type(v) is str and len(v) <= 96
                        for v in (family, period, scope, unit, side))):
            return _shared_semantics(family, way, period, scope, unit, line, side)
        return Semantics(_text(family), way, _text(period), _text(scope), _text(unit), line, _text(side))
    parts = d.get("parts") if _as_map(d) is not None else None
    if parts is not None and not isinstance(parts, list):
        raise ContractError("Semantics: parts musí byť zoznam")
    return _pick(Semantics, d, parts=tuple(_sem_in(p, _depth + 1) for p in parts or ()))


def _market_out(m: Market, compact: bool) -> dict:
    # Len dohodnutý NDJSON: chýbajúce voliteľné polia číta aj starý _pick cez defaulty kontraktu.
    selections = []
    for s in m.selections:
        item = {"id": s.id, "name": s.name, "price": s.price}
        if not compact or s.status != OPEN:
            item["status"] = s.status
        if not compact or s.role is not None:
            item["role"] = s.role
        if not compact or type(s.extra) is not dict or s.extra:
            item["extra"] = s.extra if compact and type(s.extra) is dict else dict(s.extra)
        selections.append(item)
    out = {"id": m.id, "name": m.name}
    if not compact or m.type_id is not None:
        out["type_id"] = m.type_id
    if not compact or m.status != OPEN:
        out["status"] = m.status
    if not compact or m.semantics is not None:
        out["semantics"] = _sem_out(m.semantics, compact)
    if not compact or m.note is not None:
        out["note"] = m.note
    out["observed_at"] = m.observed_at
    if not compact or m.source_ts is not None:
        out["source_ts"] = m.source_ts
    out["transport"] = m.transport
    if not compact or m.confirmed_at is not None:
        out["confirmed_at"] = m.confirmed_at
    if not compact or m.max_age is not None:
        out["max_age"] = m.max_age
    if not compact or type(m.extra) is not dict or m.extra:
        out["extra"] = m.extra if compact and type(m.extra) is dict else dict(m.extra)
    out["selections"] = selections
    return out


def _fixture_out(f: Fixture, *, compact: bool = False, markets: bool = True) -> dict:
    # markets=False kľúč vynechá; delta ho hneď doplní. Chýbajúci kľúč decode odmietne namiesto prázdneho zoznamu.
    return {"id": f.id, "name": f.name, "sport_raw": f.sport_raw, "sport": f.sport, "competition": f.competition,
            "competition_id": f.competition_id, "home": f.home, "away": f.away, "start": f.start, "live": f.live,
            "status": f.status, "complete": f.complete, "declared_markets": f.declared_markets,
            "confirmed_at": f.confirmed_at, "max_age": f.max_age, "observed_at": f.observed_at,
            "source_ts": f.source_ts, "url": f.url, "score": f.score, "clock": f.clock,
            "refs": dict(f.refs), "squad": _squad_out(f.squad), "extra": dict(f.extra),
            **({"identity_conflict": True} if f.identity_conflict else {}),
            **({"participant_ids": list(f.participant_ids)} if f.participant_ids else {}),
            **({"identity_extra_refs": [list(ref) for ref in f.identity_extra_refs]}
               if f.identity_extra_refs else {}),
            **({"identity_extra_headers": [list(row) for row in f.identity_extra_headers]}
               if f.identity_extra_headers else {}),
            **({"markets": [_market_out(m, compact) for m in f.markets]} if markets else {})}


def _batch_out(b: Batch) -> dict:
    return {"schema": b.schema, "bookmaker": b.bookmaker, "source": b.source, "epoch": b.epoch, "seq": b.seq,
            "kind": b.kind, "after": b.after, "at": b.at,
            "health": {"usable": b.health.usable, "state": b.health.state, "reasons": list(b.health.reasons),
                       "ttl": b.health.ttl},
            "coverage": None if b.coverage is None else {
                "declared": dict(b.coverage.declared), "pending": dict(b.coverage.pending),
                "complete": b.coverage.complete, "gaps": list(b.coverage.gaps)},
            "removed": list(b.removed),
            "confirmed": [[i, t] for i, t in b.confirmed],
            **({"selection_confirmed": [list(x) for x in b.selection_confirmed]} if b.selection_confirmed else {}),
            **({"market_confirmed": [list(x) for x in b.market_confirmed]} if b.market_confirmed else {})}


def to_json(b: Batch) -> dict:
    return {**_batch_out(b), "fixtures": [_fixture_out(f) for f in b.fixtures]}


# V 3.11 zdieľa JSON limit rekurzie s volajúcim (vrátane C rámcov).
# Vyskúšame ho na malej nemennej hodnote hlbšej než všetky povolené riadky:
# zápas/trhy/trh/výbery/výber/extra + najviac 16 vnorených kontajnerov.
_JSON_STACK_PROBE = ()
if sys.version_info < (3, 12):
    for _ in range(24):
        _JSON_STACK_PROBE = (_JSON_STACK_PROBE,)


class _JsonGuard:
    """Kontrola jedného riadka. Pôvodnú projekciu potrebujeme aj po neskorej chybe.

    Počas exportu sa dáta nemajú meniť. Kópie chránia overené hodnoty pred
    zmenou pred dumps; netvoria atómovú snímku viacerých rôznych objektov.
    """

    def __init__(self, framed):
        self.framed = framed
        self.seen = set()
        self.undo = []
        self.nested = 0

    def prepare(self, obj, level=0, private=False):
        # level 0: súkromné obaly _fixture_out, _market_out a _sem_out.
        # level 1+: natívne dáta, aj keď náhodou používajú rovnaké názvy polí.
        if level and not private:
            if type(obj) is not dict and type(obj) is not list and type(obj) is not tuple:
                if obj is None or type(obj) is str or type(obj) is bool:
                    return obj
                if type(obj) is int and -(2**63) <= obj < 2**64:
                    return obj
                if type(obj) is float and (1e-4 <= abs(obj) < 1e16 or obj == 0.0):
                    return obj
                raise ValueError
            # Pri opakovanom odkaze by dve kópie mohli zachytiť rôzne okamihy.
            if len(obj) > 64 or id(obj) in self.seen:
                raise ValueError
            self.seen.add(id(obj))
            if level > 1:
                self.nested += 1
                if self.nested > 16:
                    raise ValueError
            if type(obj) is not dict:
                return [self.prepare(v, level + 1) for v in tuple(obj)]
            obj = obj.copy()
        for key, value in obj.items():
            if level and type(key) is not str:
                raise ValueError
            if type(value) is str or value is None:
                continue
            # orjson mení NaN/Inf na null a inak píše exponenty.
            if type(value) is float and (1e-4 <= abs(value) < 1e16 or value == 0.0):
                continue
            if type(value) is bool or type(value) is int and -(2**63) <= value < 2**64:
                continue
            if level:
                # Kopírovanie natívnych máp v extra je drahšie než pôvodný JSON.
                if level == 1 and type(value) is dict:
                    raise ValueError
                copy = self.prepare(value, level + 1)
                if private:
                    self.undo.append((obj, key, value))
                obj[key] = copy
            elif key in ("markets", "selections"):
                # Obmedz počet kópií extra aj pri jedinom nevhodnom kurze na konci.
                if key == "selections" and len(value) > 16:
                    raise ValueError
                for child in value:
                    self.prepare(child)
            elif key == "parts":
                raise ValueError  # rekurzívne kombinácie necháme pôvodnému enkodéru
            elif key == "semantics":
                self.prepare(value)
            elif (key == "extra" and (not self.framed or private)) or key in ("refs", "squad"):
                # Hlavička aj plný JSON majú vlastné slovníky už z _fixture_out.
                if value:
                    self.prepare(value, 1, private=True)
            else:
                copy = self.prepare(value, 1)
                self.undo.append((obj, key, value))
                obj[key] = copy
        return obj


def _fast_json(row: dict, *, framed: bool = False) -> bytes | None:
    if orjson is None:
        return None
    guard = None
    try:
        if len(row["markets"]) > 64:
            return None
        for value in row["extra"].values():
            if type(value) is dict:
                return None
        if _JSON_STACK_PROBE:
            json.dumps(_JSON_STACK_PROBE)
        guard = _JsonGuard(framed)
        guard.prepare(row, private=True)
        return orjson.dumps(row, option=orjson.OPT_APPEND_NEWLINE if framed else 0)
    except (ValueError, orjson.JSONEncodeError, RecursionError):
        # Aj pri hlbokom zásobníku rozhoduje pôvodný enkodér v generátore.
        return None
    finally:
        # Vektorový generátor drží projekciu aj počas yield.
        if guard is not None:
            for obj, key, value in guard.undo:
                obj[key] = value


def iter_json(b: Batch, *, framed: bool = False):
    """JSON dávka po zápasoch, voliteľne s oddelenými riadkami pre čítačku."""
    encode = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode
    header = encode(_batch_out(b))
    yield (header + "\n" if framed else header[:-1] + ',"fixtures":[').encode()
    sep = ""
    for f in b.fixtures:
        row = _fixture_out(f, compact=framed)
        body = _fast_json(row, framed=framed)
        if body is None:
            # Priame volanie zachová hranicu rekurzie v 3.11. Veľkú projekciu
            # uvoľníme pred skladaním textu a UTF-8 rovnako ako pri encode(_fixture_out(...)).
            text = encode(row)
            del row
            text = sep + text + ("\n" if framed else "")
            body = text.encode()
            del text
        else:
            del row
            if sep:
                body = b"," + body
        yield body
        del body
        sep = "" if framed else ","
    yield b"null\n" if framed else b"]}"


def _pick(cls, data: Mapping, **override):
    """Známe polia triedy z JSON objektu; neznáme kľúče sa ignorujú (dopredná kompatibilita v rámci majoru)."""
    if _as_map(data) is None:
        raise ContractError(f"{cls.__name__}: očakávaný objekt")
    names = cls.__dataclass_fields__
    try:
        return cls(**{k: _text(v) if k in _REPEATED_TEXT else v
                     for k, v in data.items() if k in names and k not in override}, **override)
    except TypeError as e:
        raise ContractError(f"{cls.__name__}: {e}") from None


def _extra_in(extra, texts: dict[str, str], label: str = ""):
    if extra is None:
        return {}
    if _as_map(extra) is None:
        raise ContractError(f"{label or 'Object'}: extra musí byť objekt")
    # Zdieľame iba krátke reťazce jedného zápasu, nie slovníky, ceny či vnorené objekty.
    if type(extra) is not dict or not extra or len(texts) + len(extra) > 4096:
        return extra
    return {k: texts.setdefault(v, v) if type(v) is str and len(v) <= 96 else v for k, v in extra.items()}


def _selection_in(s: Mapping, texts: dict[str, str]) -> Selection:
    if type(s) is not dict:
        if _as_map(s) is None:
            raise ContractError("Selection: očakávaný objekt")
        extra = _extra_in(s.get("extra"), texts, "Selection") if "extra" in s else {}
        return _pick(Selection, s, extra=extra)
    extra = _extra_in(s["extra"], texts, "Selection") if "extra" in s else {}
    try:
        return Selection(s["id"], _text(s["name"]), s["price"], _text(s.get("status", OPEN)),
                         _text(s.get("role")), extra)
    except KeyError:
        return _pick(Selection, s, extra=extra)


def _market_in(d: Mapping, texts: dict[str, str]) -> Market:
    sels = d.get("selections") if _as_map(d) is not None else None
    if not isinstance(sels, list):
        raise ContractError("Market: chýba selections")
    if isinstance(d.get("id"), (list, dict)):
        raise ContractError("Market: ID nesmie byť zložená hodnota")
    extra = _extra_in(d["extra"], texts, "Market") if "extra" in d else {}
    sem = d.get("semantics")
    semantics = None if sem is None else _sem_in(sem)
    selections = tuple(_selection_in(s, texts) for s in sels)
    if type(d) is not dict or "id" not in d or "name" not in d:
        return _pick(Market, d, semantics=semantics, selections=selections, extra=extra)
    return Market(d["id"], _text(d["name"]), selections, type_id=_text(d.get("type_id")),
                  status=_text(d.get("status", OPEN)), semantics=semantics, note=_text(d.get("note")),
                  observed_at=d.get("observed_at", 0.0), source_ts=d.get("source_ts"),
                  transport=_text(d.get("transport", "")), confirmed_at=d.get("confirmed_at"),
                  max_age=d.get("max_age"), extra=extra)


def _fixture_in(f: Mapping) -> Fixture:
    markets = f.get("markets", []) if (type(f) is dict or isinstance(f, Mapping)) else None
    if not isinstance(markets, list):
        raise ContractError("Fixture: chýba markets")
    if isinstance(f.get("id"), (list, dict)):
        raise ContractError("Fixture: ID nesmie byť zložená hodnota")
    raw_refs, raw_squad = f.get("refs"), f.get("squad")
    if raw_refs is not None and type(raw_refs) is not dict and not isinstance(raw_refs, Mapping):
        raise ContractError("Fixture: refs musí byť objekt")
    if raw_squad is not None and type(raw_squad) is not dict and not isinstance(raw_squad, Mapping):
        raise ContractError("Fixture: squad musí byť objekt")
    raw_extra = f.get("extra")
    if raw_extra is not None and type(raw_extra) is not dict and not isinstance(raw_extra, Mapping):
        raise ContractError("Fixture: extra musí byť objekt")
    texts = {}
    return _pick(Fixture, f, markets=tuple(_market_in(m, texts) for m in markets), refs=raw_refs or {},
                 squad=_squad_in(raw_squad), extra=raw_extra or {})


def _parse_ts(val: Any) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ContractError("Batch: neplatný čas v confirmed/market_confirmed")
    try:
        out = float(val)
    except OverflowError:
        raise ContractError("Batch: neplatný čas v confirmed/market_confirmed") from None
    if not math.isfinite(out) or out <= 0:
        raise ContractError("Batch: neplatný čas v confirmed/market_confirmed")
    return out


def from_json(d: Mapping, *, fixture_stream=None, _consume_header=False) -> Batch:
    """JSON -> Batch. ContractError pri nekompatibilnej schéme alebo chýbajúcej povinnej časti obálky."""
    is_map = type(d) is dict or isinstance(d, Mapping)
    if not is_map or not compatible(d.get("schema")):
        raise ContractError(f"nepodporovaná schéma {d.get('schema') if is_map else d!r}")
    if fixture_stream is not None and "fixtures" in d:
        raise ContractError("Batch: stream nesmie obsahovať fixtures v obálke")
    fixtures = d.get("fixtures", [])
    confirmed = d.get("confirmed", [])
    market_confirmed = d.get("market_confirmed", [])
    removed_raw = d.get("removed", [])
    if (not isinstance(fixtures, list) or not isinstance(confirmed, list) or not isinstance(market_confirmed, list)
            or not isinstance(removed_raw, list)):
        raise ContractError("Batch: fixtures/removed/confirmed/market_confirmed musia byť zoznamy")
    try:
        pairs_list = []
        for entry in confirmed:
            if not isinstance(entry, (list, tuple)) or len(entry) != 2:
                raise ContractError("Batch: neplatné confirmed/market_confirmed")
            i, t = entry
            if not isinstance(i, str) or not i:
                raise ContractError("Batch: neplatné confirmed/market_confirmed")
            pairs_list.append((i, _parse_ts(t)))
        pairs = tuple(pairs_list)
        if _consume_header:
            # Len súkromná hlavička čítača: uvoľni riadok JSON hneď pri tvorbe trojice.
            for idx, entry in enumerate(market_confirmed):
                if not isinstance(entry, (list, tuple)) or len(entry) != 3:
                    raise ContractError("Batch: neplatné confirmed/market_confirmed")
                f, m, t = entry
                if not isinstance(f, str) or not f or not isinstance(m, str) or not m:
                    raise ContractError("Batch: neplatné confirmed/market_confirmed")
                market_confirmed[idx] = (f, m, _parse_ts(t))
            triples = tuple(market_confirmed)
        else:
            triples_list = []
            for entry in market_confirmed:
                if not isinstance(entry, (list, tuple)) or len(entry) != 3:
                    raise ContractError("Batch: neplatné confirmed/market_confirmed")
                f, m, t = entry
                if not isinstance(f, str) or not f or not isinstance(m, str) or not m:
                    raise ContractError("Batch: neplatné confirmed/market_confirmed")
                triples_list.append((f, m, _parse_ts(t)))
            triples = tuple(triples_list)
    except (TypeError, ValueError) as exc:
        if isinstance(exc, ContractError):
            raise
        raise ContractError("Batch: neplatné confirmed/market_confirmed") from None
    out = tuple(_fixture_in(f) for f in (fixtures if fixture_stream is None else fixture_stream))
    cov, health = d.get("coverage"), d.get("health")
    if (type(health) is not dict and not isinstance(health, Mapping)) or (
            cov is not None and type(cov) is not dict and not isinstance(cov, Mapping)):
        raise ContractError("Batch: chýba health alebo neplatné coverage")
    reasons = health.get("reasons", ())
    if not isinstance(reasons, (list, tuple)):
        raise ContractError("Batch: health.reasons musí byť zoznam")
    cov_obj = None
    if cov is not None:
        gaps = cov.get("gaps", ())
        declared = cov.get("declared", {})
        pending = cov.get("pending", {})
        if (not isinstance(gaps, (list, tuple))
                or (type(declared) is not dict and not isinstance(declared, Mapping))
                or (type(pending) is not dict and not isinstance(pending, Mapping))):
            raise ContractError("Batch: neplatné coverage polia")
        cov_obj = _pick(Coverage, cov, gaps=tuple(gaps), declared=declared, pending=pending)
    if any(not isinstance(i, str) or not i for i in removed_raw):
        raise ContractError("Batch: removed musí obsahovať neprázdne reťazce")
    receipts = d.get("selection_confirmed", ())
    if not isinstance(receipts, (list, tuple)) or any(not isinstance(r, (list, tuple)) for r in receipts):
        raise ContractError("Batch: neplatné selection_confirmed")
    receipts = tuple(map(tuple, receipts))
    if receipts and not _check_receipts(receipts):
        raise ContractError("Batch: neplatné selection_confirmed")
    return _pick(Batch, d, health=_pick(Health, health, reasons=tuple(reasons)),
                 coverage=cov_obj,
                 fixtures=out, removed=tuple(removed_raw), confirmed=pairs,
                 market_confirmed=triples, selection_confirmed=receipts)


def _as_map(val: Any) -> Mapping[str, Any] | None:
    return val if type(val) is dict else (val if isinstance(val, Mapping) else None)


def is_srl_fixture(fx: Fixture) -> bool:
    """True, ak je udalosť označená ako SRL / virtuálna simulácia (schválená výnimka z Collect all)."""
    extra = _as_map(fx.extra)
    return bool(extra and extra.get("srl") is True)


def _positive_int_extra(extra: Any, key: str, default: int = 1) -> int:
    if type(extra) is dict:
        if not extra:
            return default
        val = extra.get(key)
    else:
        m = _as_map(extra)
        if m is None or not m:
            return default
        val = m.get(key)
    if val is None or type(val) is bool:
        return default
    if type(val) is int:
        return val if val >= 1 else default
    try:
        iv = int(val)
    except (TypeError, ValueError):
        return default
    return iv if iv >= 1 else default


def market_min_multiple(m: Market) -> int:
    """Minimálny počet príležitostí na tikete pre trh (>1 = len do AKO/kombinácie)."""
    return _positive_int_extra(m.extra, "min_multiple", 1)


def selection_min_multiple(s: Selection) -> int:
    """Minimálny počet príležitostí na tikete pre výber (>1 = len do AKO/kombinácie)."""
    return _positive_int_extra(s.extra, "min_multiple", 1)


def market_confirmed_at(fx: Fixture, m: Market, *, strict: bool = False) -> tuple[float | None, str]:
    """Efektívny čas potvrdenia jedného trhu a jeho pôvod: `(timestamp | None, provenance)`.

    Pravidlo (Wave 0 §5):
      - Ak má trh vlastný konečný `m.confirmed_at > 0`, použije sa vždy (`"market"`).
      - Fallback na `fx.confirmed_at` je zakázaný pri `m.extra["confirmed_by_fixture"] is False`,
        `m.extra["unconfirmed"] is True`, alebo `fx.extra["header_only_confirm"] is True` (hlavičkový
        update alebo nesúvisiaci parciálny prehľad nesmie obnoviť čerstvosť iného trhu).
        V strict PREMATCH režime blokuje dedenie aj `m.extra["header_only_confirm"] is True`,
        vrátane protirečivého `confirmed_by_fixture=True`.
      - V režime `strict=True` (verifikovaná publikácia) sa fallback na `fx.confirmed_at` povolí iba pri
        explicitnom dôkaze (`m.extra["confirmed_by_fixture"] is True`, alebo úplná snímka `fx.complete=True`
        bez `partial_source` a so zhodným `observed_at`), inak vráti `(None, "unconfirmed")`.
    """
    mc = m.confirmed_at
    if mc is not None:
        if type(mc) is float:
            return (mc, "market") if 0.0 < mc < _INF else (None, "unconfirmed")
        if _finite(mc) and mc > 0:
            return float(mc), "market"
        return None, "unconfirmed"
    m_extra = m.extra
    if type(m_extra) is not dict:
        m_extra = _as_map(m_extra) or {}
    f_extra = fx.extra
    if type(f_extra) is not dict:
        f_extra = _as_map(f_extra) or {}
    if m_extra and (m_extra.get("confirmed_by_fixture") is False or m_extra.get("unconfirmed") is True):
        return None, "unconfirmed"
    if strict and not fx.live and m_extra.get("header_only_confirm") is True:
        return None, "unconfirmed"
    if f_extra and f_extra.get("header_only_confirm") is True:
        return None, "unconfirmed"
    fc = fx.confirmed_at
    if type(fc) is float:
        if not (0.0 < fc < _INF):
            return None, "unconfirmed"
        fc_f = fc
    elif _finite(fc) and fc > 0:
        fc_f = float(fc)
    else:
        return None, "unconfirmed"
    if m_extra and m_extra.get("confirmed_by_fixture") is True:
        return fc_f, "fixture_explicit"
    if (fx.complete and m_extra.get("partial_source") is None
            and f_extra.get("partial_overview") is not True
            and (m.observed_at == 0.0 or fx.observed_at == 0.0 or m.observed_at == fx.observed_at)):
        return fc_f, "fixture_explicit"
    if strict:
        return None, "unconfirmed"
    if f_extra.get("partial_overview") is True:
        obs = m.observed_at
        if not ((_NEG_INF < obs < _INF) if type(obs) is float else _finite(obs)) or (obs > 0 and fc_f > obs):
            return None, "unconfirmed"
    return fc_f, "fixture_legacy"


def market_confirmation_trusted(fx: Fixture, m: Market) -> bool:
    """True, len ak má trh dôveryhodný čas potvrdenia pre verifikovanú publikáciu."""
    at, prov = market_confirmed_at(fx, m, strict=True)
    return at is not None and prov in ("market", "fixture_explicit")
