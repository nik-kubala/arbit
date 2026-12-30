"""CDP zdroj pre Synottip – prevod uploadov `tools/bet365-cdp` (tipos.mjs, SITES.synottip)
na dávky `surebet-odds/1`. Iba PREMATCH (zdroj `prematch`).

Odovzdávky nástroja (tipos.mjs `TiposCollector`):
  zoznam   `{url: origin + API + 'GetWebStandardEvents', body: {"CategoryID": "<id>", "Skip": <od>,
            "Top": <veľkosť stránky>, "page": <index>, "pass": <ms>}, data: {ReturnValue: "<base64 protobuf>"},
            captured_at}` – stránka zoznamu športu s plnými trhmi (GameIds); `body` chodí z brány ako JSON reťazec
  detail   `{url: origin + API + 'GetWebStandardEventExt', body: {"EventID": <id>},
            data: {ReturnValue: "<base64 protobuf>"}}`

Stránkovaná dávka (`pass`) platí len ako celok: stránky sa skladajú podľa `(CategoryID, pass)`, duplikát zápasu
medzi stránkami sa počíta a platí novší capture, `Skip` musí na seba nadväzovať. Dávka je úplná len vtedy, keď
ju ukončila kratšia/prázdna stránka (alebo `Skip` dosiahol `UnpaginatedEventCount`) a nič nechýbalo – iba vtedy
sa odstránia zápasy, ktoré v nej neboli. Neukončená alebo dierovaná dávka (chýbajúca stránka, prerušenie,
maximálny počet strán, starší zberač bez `Skip`) nič neodstraňuje, hlási `complete=False` a medzeru v `gaps`.
Filtrovaná dávka potvrdzuje len doručené zápasy, až po kontrole všetkých strán proti poslednej plnej dávke.
Protobuf rozbaľuje zdieľaný dekóder `surebet.bookmakers.tipos.api` (`decode`/`walk`). Šport
(meno z katalógu) berie `mapping.prematch` z cesty kategórií v strome (prvý prvok = šport).

Identita: Synottip a Tipos zdieľajú systém ponuky aj čísla trhov, ale sú to dve rôzne
stávkovky. HOSTS berie len `synottip.sk`, takže položky z `etipos.sk`/`tipkurz.etipos.sk`
sa tu nikdy neprijmú; ID zápasov zostávajú natívne a most ich nikdy nespája s Tiposom
(jednotlivé bookmaker identity Synottip vs. Tipos).

Wave 2B správanie (fail closed; dôkazy v `surebet/bookmakers/synottip/tests_wave2b_source.py`):
  per-market časy – každý trh nesie explicitný `confirmed_at` capture pozorovania, v ktorom naozaj je
    (`_stamp`). Trh z detailu, ktorý užší zoznam nepotvrdil, drží pôvodný čas (`_held` je len diagnostika);
    expirácia je per-market (`bridge._availability_at`), takže posun čerstvosti musí propagovať telom
    zápasu – BatchBuilder vyníma z tokenu len `Fixture.confirmed_at`, teda rovnaké kurzy s novšou
    re-observáciou idú ako fixture body, nie ako `confirmed`. To je zámer kontraktu, nie regresia.
  TTL – kandidátske `max_age` berie zdieľaná politika `PrematchFreshnessPolicy` z bookmakers.json
    (legacy 360 s / unified_300s 300 s, `_ttl`); bez konfigurácie ostáva legacy.
  úplnosť trhov – dokazuje ju výhradne zhoda `DetailCount == len(markets)`; čiastočné pozorovanie
    nikdy nepotvrdí trhy iného pozorovania ani neodstráni zápas. Úplnosť zápasu drží dedičnosť
    z posledného úplného capture (`_complete_at`); staršia úplná snímka nesmie vrátiť trhy stiahnuté
    novšou úplnou snímkou ani cúvnuť časmi.
  staré/oneskorené dávky – stránka staršej dávky (menší číselný pass) pozorovania použije podľa vlastných
    časov capture, ale prechodový stav nemení: nedokončí novú dávku, neodstráni nič a nenahlási jej úplnosť.
  IsLive – zápas pozorovaný ako živý zneplatní PREMATCH kópiu okamžite v čase capture (tombstone),
    nie až po expirácii TTL; zoznam/detail/filtrované kolo rovnako. Starší PREMATCH capture ho nevráti,
    novší capture áno (stávkovka mohla zápas vrátiť). Vo filtrovanom kole je kolo atomické: zamietnutie
    nezmení nič, úspech zneplatní živé riadky v čase capture stránky.
"""
from __future__ import annotations
import hashlib
import json
import math
import re
import threading
import time
from collections import Counter, OrderedDict
from dataclasses import dataclass, replace
from collections.abc import Callable, Sequence
from typing import Any, Mapping

from ...bookmaker_config import load_bookmaker_config
from ...ingestion.adapter import BatchBuilder, Item, market_times, restamp_identical
from ...ingestion.contract import Batch, Coverage, Fixture, Health, Market, _Stamp
from ...ingestion.freshness import DEFAULT_PREMATCH_POLICY, PrematchFreshnessPolicy
from ..tipos.api import (MAX_GAME_ID, ApiError, available, decode, decode_event_bytes,
                         decode_raw_events, walk, walk_raw)
from . import INFO, mapping

SITE = "synottip"
HOSTS = ("synottip.sk",)
SOURCE = "prematch"
REQUIRES_GENERATION = True
REQUIRES_CAPTURE_EPOCH = True
STRICT_MARKET_HEALTH = True
# Natívna vetva: prematch_age = 2 × SYNOTTIP_CYCLE_SEC=180 -> 360 s (cycle_sec=180; adapter.py).
# CDP zoznam ide každých `synottip_list_sec` (~10 s) + detaily horúcich zápasov; platnosť
# 360 s je horná hranica: bránou prichádzajúce potvrdenie platí, kým nepríde nové.
MAX_AGE = 360.0
# Zápas začatý viac než 6 h pred posledným capture zdroj už nedopĺňa; horizont je čas posledného
# capture, nie hodiny steny (vzor nike/cdp_source.py).
_PRUNE_AGE = 6 * 3600.0
# Strop prioritných detailov na jeden plán: zápasy športu, ktorý v ponuke (AvailableGames) hlási typ trhu,
# o ktorý nežiadame, idú na detail skôr (20 s pruh namiesto 60 s). Filter sa nemení – nežiadané id sa neposiela.
PRIORITY_MAX = 20

_EVENTS = "GetWebStandardEvents"
_EXT = "GetWebStandardEventExt"
_API = "/WebServices/Api/SportsBettingService.svc/"
_WCF_DATE = re.compile(r"/Date\(([0-9]{13})\+0100\)/")
_RAW_CACHE_MAX = 8192
_FIXTURE_SLOTS = Fixture.__slots__
_OBJ_NEW = object.__new__
_OBJ_SET = object.__setattr__


@dataclass(frozen=True, slots=True)
class _RawEventHit:
    """Bezstratová per-event cache pre bajtovo zhodný surový protobuf `Event` (v rámci jedného `CaptureSource`)."""
    fid: str
    is_live: bool
    fixture: Fixture | None


def _path_key(path: tuple[Mapping[str, Any], ...]) -> tuple[tuple[Any, Any], ...]:
    return tuple((b.get("Id"), b.get("Name")) if isinstance(b, Mapping) else (None, None) for b in path)


def _clone_fixture_times(fx: Fixture, confirmed_at: float, observed_at: float,
                         markets: tuple[Market, ...]) -> Fixture:
    if type(fx) is not Fixture:
        return replace(fx, confirmed_at=confirmed_at, observed_at=observed_at, markets=markets)
    out = _OBJ_NEW(Fixture)
    for slot in _FIXTURE_SLOTS:
        _OBJ_SET(out, slot, getattr(fx, slot))
    _OBJ_SET(out, "confirmed_at", confirmed_at)
    _OBJ_SET(out, "observed_at", observed_at)
    _OBJ_SET(out, "markets", markets)
    return out


def _restamp_markets(markets: tuple[Market, ...], at: float) -> tuple[Market, ...]:
    # Nemenná časová značka patrí jedinému pozorovaniu zhodného obsahu.
    stamp = _Stamp(at)
    return tuple(
        Market(m.id, m.name, restamp_identical(m, at, share=True, stamp=stamp), m.type_id, m.status, m.semantics, m.note,
               at, m.source_ts, m.transport, at, m.max_age, m.extra)
        if type(m) is Market else replace(m, confirmed_at=at, observed_at=at,
                                          selections=restamp_identical(m, at, share=True, stamp=stamp))
        for m in markets
    )


def _restamp_fixture(fx: Fixture, at: float) -> Fixture:
    return _clone_fixture_times(fx, at, at, _restamp_markets(fx.markets, at))


def _same_fixture_content(a: Fixture, b: Fixture) -> bool:
    """Porovnanie štruktúry a cien `Fixture` okrem `confirmed_at`/`observed_at` (bez alokácie kópií)."""
    if a is b:
        return True
    if (a.id != b.id or a.name != b.name or a.sport_raw != b.sport_raw or a.max_age != b.max_age
            or a.sport != b.sport or a.competition != b.competition or a.competition_id != b.competition_id
            or a.home != b.home or a.away != b.away or a.start != b.start or a.live != b.live
            or a.status != b.status or a.complete != b.complete or a.declared_markets != b.declared_markets
            or a.source_ts != b.source_ts or a.url != b.url or a.score != b.score or a.clock != b.clock
            or a.refs != b.refs or a.squad != b.squad or a.identity_conflict != b.identity_conflict
            or a.participant_ids != b.participant_ids or a.identity_extra_refs != b.identity_extra_refs
            or a.identity_extra_headers != b.identity_extra_headers):
        return False
    am, bm = a.markets, b.markets
    if am is bm:
        return True
    if len(am) != len(bm):
        return False
    for ma, mb in zip(am, bm):
        if ma is mb:
            continue
        if (ma.id != mb.id or ma.name != mb.name or ma.type_id != mb.type_id or ma.status != mb.status
                or ma.semantics != mb.semantics or ma.note != mb.note or ma.source_ts != mb.source_ts
                or ma.transport != mb.transport or ma.max_age != mb.max_age
                or (ma.selections is not mb.selections and ma.selections != mb.selections)):
            return False
    return True


def _stamp(fx: Fixture) -> Fixture:
    """Per-market `confirmed_at` = čas capture pozorovania, v ktorom trh naozaj je (Wave 2B).
    Bez explicitného času by trh po merge spadol na fixture.confirmed_at novšieho pozorovania a jeho
    čerstvosť by sa nafukovala každým zoznamom, v ktorom nie je. Trh sa v capture potvrdil svojou
    prítomnosťou – čas je doložený, nie vymyslený."""
    at = fx.confirmed_at
    mkts = tuple(
        Market(m.id, m.name, m.selections, m.type_id, m.status, m.semantics, m.note,
               m.observed_at, m.source_ts, m.transport,
               m.confirmed_at if m.confirmed_at is not None else at, m.max_age, m.extra)
        if type(m) is Market else replace(m, confirmed_at=m.confirmed_at if m.confirmed_at is not None else at)
        for m in fx.markets
    )
    return _clone_fixture_times(fx, fx.confirmed_at, fx.observed_at, mkts)


_REVIEW_BUDGET = 8192          # strop JSON `market_review` v status: rozpočet drží dôkazy malé aj bez brány;
                               # prekročené package brána oreže na `_truncated` + zachová `market_review` (gateway.py)
_REVIEW_REFRESH_SEC = 30.0     # recompute market_review najviac 1×/30 s (full scan trhov pod zámkom brány)


def _review_rows_cap(rows: list, budget: int = _REVIEW_BUDGET) -> list:
    """Orezanie dôkazov `market_review` na rozpočet JSON znakov. Prekročené package už brána nezahodí celé
    (zachová `_truncated` + market_review), ale rozpočet drží vzorku malú, zhora ohraničenú a čitateľnú."""
    result = []
    size = 2  # []
    for row in rows:
        added = len(json.dumps(row, ensure_ascii=False)) + (2 if result else 0)
        if size + added <= budget:
            result.append(row)
            size += added
    return result


def _body(item: Mapping[str, Any]) -> Mapping[str, Any]:
    """`body` položky: brána ho doručuje ako reťazec (JSON, ktorý zberač odoslal), offline testy ako slovník."""
    raw = item.get("body")
    if isinstance(raw, Mapping):
        return raw
    if isinstance(raw, str) and raw:
        try:
            value = json.loads(raw)
        except ValueError:
            return {}
        return value if isinstance(value, Mapping) else {}
    return {}


def _int(value: Any) -> int | None:
    return value if type(value) is int else None


def _page(body: Mapping[str, Any]) -> dict[str, Any] | None:
    """Stránka stránkovanej dávky: `{CategoryID, Skip, Top, page, pass}` v `body` zberača (tipos.mjs `list`)."""
    skip, top, page = _int(body.get("Skip")), _int(body.get("Top")), _int(body.get("page"))
    passed = body.get("pass")
    if skip is None or top is None or top <= 0 or passed is None:
        return None
    return {"skip": skip, "top": top, "page": page if page is not None else 0, "pass": str(passed)}


def _scope(body: Mapping[str, Any]) -> tuple[tuple[int, ...] | None, str | None]:
    """Typy trhov, o ktoré zberač žiadal (`GameIds` v tele stránkovanej dávky; starší zberač ich neposiela).
    Mimo rozsahu 1..MAX_GAME_ID (napr. syntetické „Zápasy“ 18446744073709551517) server odmietne (HTTP 400),
    preto sa taká dávka zamietne tu – zberač sa nesmie dostať do 30-minútového stopu kvôli zlému id."""
    ids = body.get("GameIds")
    if ids is None:
        return None, None
    if not isinstance(ids, list) or not ids or any(type(g) is not int or not 0 < g <= MAX_GAME_ID for g in ids):
        return None, f"GameIds mimo rozsahu 1..{MAX_GAME_ID}"
    return tuple(ids), None


def _date_window(body: Mapping[str, Any]) -> tuple[int, int]:
    # Rovnaký drôtový formát ako listBody: epoch ms; suffix posun k epoch ms nepripočítava.
    bounds = [int(m[1]) for key in ("From", "To") if isinstance(value := body.get(key), str)
              and (m := _WCF_DATE.fullmatch(value))]
    if len(bounds) != 2 or bounds[1] - bounds[0] != 72 * 3600 * 1000:
        raise ApiError("Events: neplatné okno filtrovaného zoznamu")
    return bounds[0], bounds[1]


def _merged(base: Fixture, overlay: Fixture, after: float | None = None) -> tuple[tuple[Market, ...], set[str]]:
    """Trhy `overlay` (novšie pozorovanie) prepíšu zhodné trhy `base`; zvyšok `base` ostáva nezmenený
    aj so svojimi časmi (staré ceny sa novým časom nepotvrdzujú). `after` obmedzí `overlay` na trhy
    potvrdené neskôr než `after` (novší zoznam obnovil len svoje trhy, zvyšok je z detailu).
    -> (trhy, id trhov `base`, ktoré overlay nepotvrdil)."""
    over = {m.id: m for m in overlay.markets}
    newer = None if after is None else {
        m.id for m in overlay.markets
        if (m.confirmed_at if m.confirmed_at is not None else overlay.confirmed_at) > after}
    kept: set[str] = set()
    out: list[Market] = []
    for m in base.markets:
        nxt = over.pop(m.id, None)
        if nxt is None:
            kept.add(m.id)
            out.append(m)
            continue
        if newer is not None and m.id in newer:
            out.append(nxt)
            continue
        if newer is not None:
            kept.add(m.id)
        old, fresh = (m, nxt) if after is None else (nxt, m)
        # Pri potvrdení OddsStore ponechá pôvodné výbery. Porovnanie Selection vynecháva extra.
        if fresh.selections == old.selections and all(
                a.extra == b.extra for a, b in zip(fresh.selections, old.selections)):
            fresh = replace(fresh, selections=old.selections)
        out.append(fresh)
    out.extend(m for m in over.values() if newer is None or m.id in newer)
    return tuple(out), kept


class CaptureSource:
    """Rozhranie `cdp_source` (kontrakt): accept -> collect -> plan -> status."""

    info = INFO

    @property
    def capture_epoch(self) -> str:
        """Identita zdroja pre plán Gateway. Resync mení iba ďalší typ dávky."""
        return self._builder.epoch

    def __init__(self, clock: Callable[[], float] = time.time,
                 freshness_policy: PrematchFreshnessPolicy | None = None,
                 *, fast_path: bool = True) -> None:
        self._lock = threading.RLock()
        self._clock = clock
        self._fast_path = bool(fast_path)
        if freshness_policy is None:
            cfg = load_bookmaker_config().get(SITE)
            freshness_policy = cfg.freshness if cfg is not None else DEFAULT_PREMATCH_POLICY
        self._freshness = freshness_policy
        self._builder = BatchBuilder(INFO.bookmaker, SOURCE, clock)
        self.capture_started_at = clock()
        self._fixtures: dict[str, Fixture] = {}
        self._cats: dict[str, set[str]] = {}                 # Fixture.id -> CategoryID, v ktorých bol v zozname
        self._passes: dict[str, dict[str, Any]] = {}         # CategoryID -> posledná dávka stránok zoznamu
        self._aborted: Counter[str] = Counter()              # CategoryID -> dávky, ktoré sa neukončili
        self._finished: dict[str, bool] = {}                 # CategoryID -> úplnosť poslednej ukončenej dávky
        self._full_at: dict[str, float] = {}                 # kategória -> koniec poslednej autoritatívnej dávky
        self._filtered: dict[str, dict[str, Any]] = {}
        self._full_counts: Counter[str] = Counter()
        self._partial_counts: Counter[str] = Counter()
        self._dupes: Counter[str] = Counter()                # CategoryID -> zápas videný vo viacerých stránkach
        self._declared_cat: dict[str, int] = {}              # CategoryID -> UnpaginatedEventCount
        self._requested: dict[str, tuple[int, ...]] = {}      # CategoryID -> GameIds, o ktoré zberač žiadal
        self._adv_games: dict[str, list[int]] = {}            # CategoryID -> AvailableGames (dôkaz ponuky športu)
        self._extra_games: dict[str, tuple[int, ...]] = {}    # CategoryID -> ponúkané typy, o ktoré nežiadame
        self._held: dict[str, set[str]] = {}                  # zápas -> trhy z detailu, ktoré zoznam nepotvrdil
        self._tokens: dict[str, tuple[Fixture, int, tuple[tuple[str, float], ...] | None]] = {}  # zápas -> (Fixture, struct_ver, časy trhov)
        self._ver_seq = 0
        self._raw_cache: OrderedDict[tuple[Any, int, bytes], _RawEventHit] = OrderedDict()
        self._raw_keys_by_fid: dict[str, set[tuple[Any, int, bytes]]] = {}
        self._complete_at: dict[str, float] = {}              # zápas -> capture posledného ÚPLNÉHO pozorovania
        self._tombstones: dict[str, float] = {}               # zápas -> capture odstránenia/odchodu do LIVE
        self._live_invalidated: Counter[str] = Counter()      # dôvod -> koľko zápasov zneplatnil dôkaz IsLive
        self._sports: Counter[str] = Counter()
        self._markets = 0
        self._selections = 0
        self._rejected: Counter[str] = Counter()
        self._accepted = 0
        self._last_accept: float | None = None
        self._last_error: str | None = None
        self._mutations = 0                                   # každá zmena stavu zápasov (cache market_review)
        self._review_cache: tuple[int, float, list] | None = None
        self._overlap_entries: dict[str, dict] | None = None   # výrez surebet-overlap/1 pre Synottip (None = bez signálu)

    def set_overlap(self, entries: dict | None) -> None:
        """C3 výrez z brány (`Gateway._build_plan` ho dodá pred každým `plan()`).

        Záznamy už nesú kanonický serverom vypočítaný `multiplier` (verified-only gating
        v `OverlapEntry.priority_multiplier`) – zdroj nikdy nespájva zápasy naprieč stávkovkami
        sám; nediagnostické návestie sa neuplatní, lebo diagnostic záznamy majú multiplier 1.0.
        """
        with self._lock:
            self._overlap_entries = entries if isinstance(entries, dict) else None

    def _ttl(self) -> float:
        """Kandidátske PREMATCH TTL podľa zdieľanej politiky (legacy 360 s / unified_300s 300 s)."""
        return self._freshness.effective_candidate_max_age(MAX_AGE)

    def _mutated(self) -> None:
        self._mutations += 1

    def _cache_evict_fid(self, fid: str) -> None:
        keys = self._raw_keys_by_fid.pop(fid, None)
        if keys:
            for k in keys:
                self._raw_cache.pop(k, None)

    def _cache_put(self, fid: str, key: tuple[Any, int, bytes], hit: _RawEventHit) -> None:
        mode = (hit.is_live, bool(hit.fixture is not None and hit.fixture.complete))
        fkeys = self._raw_keys_by_fid.get(fid)
        if fkeys:
            # Zmenený zápas rovnakého druhu (úplný/čiastočný/live) alebo prechod live/prematch okamžite uvoľní predošlú snímku.
            stale = [
                k for k in fkeys
                if k != key and (prev := self._raw_cache.get(k)) is not None
                and (prev.is_live != hit.is_live
                     or (prev.is_live, bool(prev.fixture is not None and prev.fixture.complete)) == mode)
            ]
            for k in stale:
                fkeys.discard(k)
                self._raw_cache.pop(k, None)
        else:
            fkeys = self._raw_keys_by_fid[fid] = set()
        fkeys.add(key)
        self._raw_cache[key] = hit
        self._raw_cache.move_to_end(key)
        while len(self._raw_cache) > _RAW_CACHE_MAX:
            old_key, old_hit = self._raw_cache.popitem(last=False)
            okeys = self._raw_keys_by_fid.get(old_hit.fid)
            if okeys is not None:
                okeys.discard(old_key)
                if not okeys:
                    del self._raw_keys_by_fid[old_hit.fid]

    # ------------------------------------------------------------------ vstup
    def accept(self, item: Mapping[str, Any]) -> str | None:
        """None = spotrebované; inak krátky stabilný kód zamietnutia (nikdy nevyniká)."""
        with self._lock:
            try:
                kind = self._route(item)
                if kind is None:
                    return self._reject("unknown_url")
                raw_at = item.get("captured_at")
                if raw_at is None:
                    at = float(self._clock())
                elif isinstance(raw_at, bool) or not isinstance(raw_at, (int, float)):
                    return self._reject("bad_capture_time")
                else:
                    try:
                        at = float(raw_at)
                    except OverflowError:
                        return self._reject("bad_capture_time")
                if not math.isfinite(at) or at <= 0 or at > self._clock() + 300.0:
                    return self._reject("bad_capture_time")
                raw = item.get("data")
                if not isinstance(raw, Mapping):
                    return self._reject("not_json")
                value = raw.get("ReturnValue")
                if not isinstance(value, str) or not value:
                    return self._reject("parse_error")
                if kind == _EVENTS:
                    scope, problem = _scope(_body(item))
                    if problem:
                        return self._reject("bad_game_ids", problem)
                    self._events(value, item, at, scope)
                else:
                    self._detail(value, item, at)
                self._accepted += 1
                # Requeued starší upload nesmie posunúť horizont prunovania dozadu.
                self._last_accept = at if self._last_accept is None else max(self._last_accept, at)
                return None
            except Exception as exc:                                    # noqa: BLE001 – zlá dávka nespadne
                return self._reject("parse_error", f"{type(exc).__name__}: {exc}"[:120])

    def _route(self, item: Mapping[str, Any]) -> str | None:
        host = str(item.get("host") or "")
        url = str(item.get("url") or "")
        if not host or not host.endswith(HOSTS[0]):
            return None
        path = url.split("?", 1)[0]
        if path.endswith(_EVENTS):
            return _EVENTS
        if path.endswith(_EXT):
            return _EXT
        return None

    def _reject(self, code: str, error: str | None = None) -> str:
        self._rejected[code] += 1
        if error:
            self._last_error = error
        return code

    def _events(self, value: str, item: Mapping[str, Any], at: float, scope: tuple[int, ...] | None = None) -> None:
        # schemas: zoznam = "Events" (EventTree pole 1), detail = "Ext" (Event pole 1)
        body = _body(item)
        cat = str(body.get("CategoryID") or "")
        if "From" in body or "To" in body:
            data = decode({"ReturnValue": value}, "Events")
            if data is None:
                raise ApiError("Events: chýba protobuf snímka")
            try:
                self._filtered_events(body, cat, data, at, scope)
            except ApiError as exc:
                if cat in self._passes:
                    prior = self._filtered.get(cat, {})
                    self._filtered[cat] = {"mode": "fallback", "start": body.get("From"),
                                           "full_pass": body.get("full_pass"), "reason": str(exc),
                                           "ok": prior.get("ok", 0), "failed": prior.get("failed", 0) + 1}
                raise
            return
        if not self._fast_path:
            data = decode({"ReturnValue": value}, "Events")
            if data is None:
                raise ApiError("Events: chýba protobuf snímka")
            rows: list[Any] = list(walk(data.get("EventTree")))
            resolved = None
        else:
            data = decode_raw_events({"ReturnValue": value}, "Events")
            if data is None:
                raise ApiError("Events: chýba protobuf snímka")
            rows = list(walk_raw(data.get("EventTree")))
            # Fáza A (atomická): dekóduj všetky cache-miss zápasy PRED mutáciou stavu stránky/dávky,
            # aby poškodený protobuf v strede stránky odmietol celú odpoveď rovnako ako plný `decode()`.
            sha256 = hashlib.sha256
            raw_cache = self._raw_cache
            resolved = []
            for path, raw_ev in rows:
                key = (_path_key(path), len(raw_ev), sha256(raw_ev).digest())
                hit = raw_cache.get(key)
                if hit is not None:
                    resolved.append((path, key, hit, None))
                else:
                    resolved.append((path, key, None, decode_event_bytes(raw_ev)))
        if scope is not None:
            self._requested[cat] = scope
        advertised = available(data)                  # dôkaz, ktoré typy trhov šport naozaj ponúka
        if advertised:
            self._adv_games[cat] = sorted(advertised)
        if scope is not None:
            extra = tuple(sorted(set(advertised) - set(scope)))
            if extra:
                self._extra_games[cat] = extra         # typy, ktoré šport ponúka a zoznam ich nežiada
            else:
                self._extra_games.pop(cat, None)
        page = _page(body)
        # Stránka staršej dávky (menší číselný pass) znova doručená počas novej: pozorovania sa použijú
        # podľa vlastných časov capture, ale stav prechodu nemení – nesmie novú dávku prerušiť, doplniť
        # jej stránky ani spôsobiť jej/niečie odstránenie. Kontrola MUSÍ byť pred `_page_state`, ktorý
        # iný pass okamžite nahradí. Pass bez číselného porovnania drží doterajšie správanie (starší zberač).
        current = self._passes.get(cat)
        stale_pass = False
        if page is not None and current is not None and current["pass"]:
            try:
                stale_pass = int(page["pass"]) < int(current["pass"])
            except (TypeError, ValueError):
                stale_pass = False
        state = None if stale_pass else self._page_state(cat, page)
        if state is not None and not state["pages"]:
            previous_filter = self._filtered.get(cat)
            if previous_filter and previous_filter["mode"] == "pending":
                previous_filter.update(mode="fallback", reason="nedokončená filtrovaná dávka",
                                       failed=previous_filter["failed"] + 1)
                previous_filter.pop("rows", None)
        seen: set[str] = set()
        # športy stromu: prvok cesty je šport; ten istý zápas v dvoch stránkach = duplikát (novší capture platí)
        if resolved is None:
            for path, event in rows:
                fid = mapping._clean_id(event.get("Id"))
                if fid is None:
                    continue
                if state is not None and fid in state["seen"]:
                    self._dupes[cat] += 1
                seen.add(fid)
                if event.get("IsLive"):
                    # Zápas už beží: PREMATCH kópia z času pred odchodom do LIVE je nepoužiteľná okamžite,
                    # nie až po expirácii TTL. Platí aj pre stránku staršej dávky – capture je doložený.
                    self._invalidate_live(fid, at, "list")
                    continue
                self._ingest(path, event, at, transport="rest:event", cat=cat)
        else:
            for path, key, hit, event in resolved:
                if hit is not None:
                    fid = hit.fid
                    if state is not None and fid in state["seen"]:
                        self._dupes[cat] += 1
                    seen.add(fid)
                    if hit.is_live:
                        self._invalidate_live(fid, at, "list")
                        if key in self._raw_cache:
                            self._raw_cache.move_to_end(key)
                        continue
                    self._apply_raw_hit(hit, key, at, cat)
                else:
                    fid = mapping._clean_id(event.get("Id"))
                    if fid is None:
                        continue
                    if state is not None and fid in state["seen"]:
                        self._dupes[cat] += 1
                    seen.add(fid)
                    if event.get("IsLive"):
                        self._invalidate_live(fid, at, "list")
                        if fid not in self._fixtures:
                            self._cache_put(fid, key, _RawEventHit(fid, True, None))
                        continue
                    self._apply_raw_miss(path, event, key, at, cat)
        total = data.get("UnpaginatedEventCount")
        declared = isinstance(total, int) and total >= 0
        if declared and not stale_pass:
            self._declared_cat[cat] = total
        if state is None:
            return                       # zberač bez stránkovania alebo stránka staršej dávky:
                                        # úplnosť sa nepotvrdzuje a nič sa neodstraňuje
        n = len(rows)                    # zápasy stránky vrátane LIVE: podľa nich sa posúva Skip (archív synottip.js:299)
        if page["skip"] != state["next"]:
            state["gap"] = True          # chýba stránka (alebo sa stratila): dávka sa nedá pokladať za úplnú
            state["gap_at"] = state["next"]
        state["seen"] |= seen
        state["pages"] = max(state["pages"], page["page"] + 1)
        state["next"] = page["skip"] + n
        if declared:
            if state["reported"] is not None and total != state["reported"]:
                state["count_changed"] = True
            state["reported"] = total
            state["declared"] = max(total, state["declared"])
        done = n < page["top"] or (state["declared"] > 0 and state["next"] >= state["declared"])
        if done:
            # Kratšia stránka je podľa archívu koniec zoznamu, ale dôkaz úplnosti je len deklarovaný počet
            # (`UnpaginatedEventCount`) **na tejto, uzatváracej stránke**: počet z predošlej stránky
            # nepotvrdzuje obsah poslednej, a bez potvrdenia nemožno tvrdiť, že zápasy, ktoré v dávke
            # neboli, stávkovka stiahla. Rovnako sa neuzatvára dávka s menej zápasmi, než stávkovka deklaruje.
            state["dekl"] = declared
            state["short"] = not declared or len(state["seen"]) != total
        state["complete"] = bool(not state["gap"] and not state["short"] and not state["count_changed"]) if done else None
        if done:
            self._finished[cat] = state["complete"]
            (self._full_counts if state["complete"] else self._partial_counts)[cat] += 1
        if state["complete"]:            # len ukončená dávka odstraňuje zápasy, ktoré v nej neboli
            self._drop_missing(cat, state["seen"], at)
            self._full_at[cat] = max(at, self._full_at.get(cat, 0.0))

    def _filtered_events(self, body: Mapping[str, Any], cat: str, data: Mapping[str, Any], at: float,
                         scope: tuple[int, ...] | None) -> None:
        start, end = _date_window(body)
        if at <= self._full_at.get(cat, 0.0):
            return  # Oneskorený upload nikdy neprepíše novšie plné kolo.
        full = self._passes.get(cat)
        if not full or full["complete"] is not True or body.get("full_pass") != full["pass"]:
            raise ApiError("Events: chýba potvrdené zdrojové plné kolo")
        previous = self._filtered.get(cat, {})
        skip, top = _int(body.get("Skip")), _int(body.get("Top"))
        count = _int(data.get("UnpaginatedEventCount"))
        if scope != self._requested.get(cat) or skip is None or top is None or not 1 <= top <= 1000 or (
                count is None or not 0 <= count <= top * 30):
            raise ApiError("Events: zmenený rozsah trhov alebo chýbajúca paginácia")
        tree = data.get("EventTree")
        if any((root.get("Base") or {}).get("Id") != cat for root in (tree or {}).get("Categories", ())):
            raise ApiError("Events: neoverená kategória filtrovaného zoznamu")
        if skip == 0:
            if previous.get("full_pass") == full["pass"]:
                raise ApiError("Events: opakované filtrované kolo bez plného kola")
            state = {"mode": "pending", "full_pass": full["pass"], "start": body["From"],
                     "count": count, "top": top, "rows": {}, "live": {}, "pages": 0,
                     "ok": previous.get("ok", 0), "failed": previous.get("failed", 0)}
            self._filtered[cat] = state
        else:
            state = previous
        if (state.get("mode") != "pending" or state["full_pass"] != full["pass"]
                or state["start"] != body["From"] or state["count"] != count or state["top"] != top
                or skip != len(state["rows"])):
            raise ApiError("Events: nekonzistentné alebo chýbajúce stránky filtrovaného kola")
        rows = state["rows"]
        added = 0
        for path, event in walk(tree):
            fid, raw = _int(event.get("Id")), event.get("Date")
            stamp = _int(raw.get("Value")) if isinstance(raw, Mapping) else None
            if fid is None or fid <= 0 or str(fid) in rows or stamp is None or not start <= stamp < end:
                raise ApiError("Events: neplatné, duplicitné alebo mimo okna ID vo filtrovanej dávke")
            if event.get("IsLive"):
                rows[str(fid)] = None   # započítaj do Skip, nikdy nepotvrď PREMATCH
                state.setdefault("live", {})[str(fid)] = at      # capture tejto stránky (zneplatnenie pri úspechu)
            else:
                fx = self._map(path, event, at)
                if not fx.complete:
                    raise ApiError("Events: DetailCount nepotvrdzuje všetky trhy filtrovaného zápasu")
                rows[fx.id] = fx
            added += 1
        state["pages"] += 1
        if added > top or len(rows) > count or (added < top and len(rows) != count):
            raise ApiError("Events: nesedí deklarovaný počet filtrovaných zápasov")
        if len(rows) != count:
            return
        for fid in full["seen"]:
            old = self._fixtures.get(fid)
            if old and (old.start is None or start <= round(old.start * 1000) < end) and rows.get(fid) is None:
                raise ApiError("Events: chýba očakávaný blízky zápas z plného kola")
        # Validácia prešla -> kolo je dôveryhodné ako celok: prematch riadky sa aplikujú a live riadky
        # zneplatnia PREMATCH kópie v čase capture stránky, na ktorej sa zápas ako živý objavil.
        for fx in rows.values():
            if fx is not None and ((old := self._fixtures.get(fx.id)) is None or fx.confirmed_at > old.confirmed_at):
                self._apply(fx, cat)
        for lfid, lat in state.get("live", {}).items():
            self._invalidate_live(lfid, lat, "filtered")
        del state["rows"]
        state.pop("live", None)
        state.update(mode="filtered", ok=state["ok"] + 1)

    def _page_state(self, cat: str, page: dict[str, Any] | None) -> dict[str, Any] | None:
        """Stav dávky `(CategoryID, pass)`; nová dávka starú neukončenú zruší (bez odstraňovania)."""
        if page is None:                 # starší zberač (Top 1000, jedna požiadavka): úplnosť nepotvrdená
            self._passes[cat] = {"pass": "", "next": 0, "seen": set(), "pages": 1, "declared": 0,
                                 "complete": False, "gap": True, "gap_at": 0, "short": False}
            self._finished[cat] = False
            return None
        state = self._passes.get(cat)
        if state is None or state["pass"] != page["pass"]:
            if state is not None and state["complete"] is not True:
                self._aborted[cat] += 1
                if state["complete"] is None:
                    self._finished[cat] = False      # neukončená dávka: úplnosť športu nepotvrdená do ďalšej úplnej
            state = {"pass": page["pass"], "next": 0, "seen": set(), "pages": 0, "declared": 0,
                     "complete": None, "gap": False, "gap_at": 0, "short": False, "dekl": False,
                     "reported": None, "count_changed": False}
            self._passes[cat] = state
        return state

    def _drop_missing(self, cat: str, seen: set[str], at: float) -> None:
        """Úplná dávka športu: zápas, ktorý v nej nebol, sa zo stavu odstráni (builder z neho spraví `removed`).
        Zápas, ktorý nikdy nebol v zozname (prišiel len detailom), sa neodstraňuje – dožije sa časového orezu.
        Staršia (znova doručená) dávka nesmie odstrániť novšie pozorovanie: maže len zápasy potvrdené skôr.
        Odstránenie zanecháva tombstone v čase capture uzatváracej stránky: pozorovanie zachytené pred alebo
        počas dôkazu odstránenia (requeue starého uploadu) už zápas nesmie vrátiť."""
        for fid in [fid for fid, cats in self._cats.items()
                    if cat in cats and fid not in seen
                    and self._fixtures[fid].confirmed_at < at]:
            self._cats[fid].discard(cat)
            if not self._cats[fid]:
                del self._cats[fid]
                self._fixtures.pop(fid, None)
                self._held.pop(fid, None)
                self._complete_at.pop(fid, None)
                self._cache_evict_fid(fid)
                self._tombstones[fid] = max(at, self._tombstones.get(fid, 0.0))
                self._mutated()

    def _invalidate_live(self, fid: str, at: float, reason: str) -> None:
        """Dôveryhodné `IsLive=True` pozorovanie (zoznam, filtrovaná stránka po úspešnej validácii, detail):
        zápas beží, PREMATCH ponuka preň skončila – staršia PREMATCH kópia sa nesmie používať ani potvrdzovať.
        Tombstone blokuje len pozorovania zachytené v čase odchodu do LIVE alebo skôr; keby stávkovka zápas
        vrátila do PREMATCH (capture neskôr), novší dôkaz platí."""
        current = self._fixtures.get(fid)
        if current is not None and current.confirmed_at > at:
            return
        if fid in self._fixtures or self._tombstones.get(fid, 0.0) < at:
            self._live_invalidated[reason] += 1
        self._tombstones[fid] = max(at, self._tombstones.get(fid, 0.0))
        if fid in self._fixtures:
            self._fixtures.pop(fid, None)
            self._cats.pop(fid, None)
            self._held.pop(fid, None)
            self._complete_at.pop(fid, None)
            self._cache_evict_fid(fid)
            self._mutated()

    def _detail(self, value: str, item: Mapping[str, Any], at: float) -> None:
        if not self._fast_path:
            data = decode({"ReturnValue": value}, "Ext")
            if data is None:
                raise ApiError("Ext: chýba protobuf snímka")
            ev_wrap = data.get("Event")
            rows = list(walk(ev_wrap.get("EventTree") if isinstance(ev_wrap, Mapping) else None))
            wanted = _body(item).get("EventID")
            if len(rows) != 1 or not str(wanted).isdecimal() or str(rows[0][1].get("Id")) != str(wanted):
                raise ApiError("Ext: odpoveď neobsahuje práve žiadaný zápas")
            path, event = rows[0]
            if event.get("IsLive"):
                self._invalidate_live(str(event["Id"]), at, "detail")
                return
            self._ingest(path, event, at, transport="rest:event", detail=True)
            return
        data = decode_raw_events({"ReturnValue": value}, "Ext")
        if data is None:
            raise ApiError("Ext: chýba protobuf snímka")
        ev_wrap = data.get("Event")
        raw_rows = list(walk_raw(ev_wrap.get("EventTree") if isinstance(ev_wrap, Mapping) else None))
        wanted = _body(item).get("EventID")
        wanted_str = str(wanted)
        if len(raw_rows) != 1 or not wanted_str.isdecimal():
            raise ApiError("Ext: odpoveď neobsahuje práve žiadaný zápas")
        path, raw_ev = raw_rows[0]
        key = (_path_key(path), len(raw_ev), hashlib.sha256(raw_ev).digest())
        hit = self._raw_cache.get(key)
        if hit is not None:
            if hit.fid != wanted_str:
                raise ApiError("Ext: odpoveď neobsahuje práve žiadaný zápas")
            if hit.is_live:
                self._invalidate_live(hit.fid, at, "detail")
                if key in self._raw_cache:
                    self._raw_cache.move_to_end(key)
                return
            self._apply_raw_hit(hit, key, at, "")
            return
        event = decode_event_bytes(raw_ev, depth=7)
        if str(event.get("Id")) != wanted_str:
            raise ApiError("Ext: odpoveď neobsahuje práve žiadaný zápas")
        if event.get("IsLive"):
            self._invalidate_live(wanted_str, at, "detail")
            fid = mapping._clean_id(event.get("Id"))
            if fid is not None and fid not in self._fixtures:
                self._cache_put(fid, key, _RawEventHit(fid, True, None))
            return
        self._apply_raw_miss(path, event, key, at, "")

    def _map(self, path: tuple[Mapping[str, Any], ...], event: Mapping[str, Any], at: float) -> Fixture:
        sport_raw = str((path[0].get("Name") if path else "") or "")
        fx = mapping.prematch(sport_raw, path, event, confirmed_at=at, max_age=self._ttl(), complete=True,
                              observed_at=at)
        # Úplnosť trhu dokazuje výhradne zhoda DetailCount, nie existencia alebo rozsah zoznamu.
        fx = fx if fx.complete and fx.declared_markets == len(fx.markets) else replace(fx, complete=False)
        return _stamp(fx)               # per-market čas capture: platí pre zoznam, detail aj filtrované stránky

    def _ingest(self, path: tuple[Mapping[str, Any], ...], event: Mapping[str, Any], at: float,
                transport: str, detail: bool = False, cat: str = "") -> None:
        self._apply(self._map(path, event, at), cat)

    def _is_pure_complete(self, fid: str, stored: Fixture | None, expected_markets: int, at: float) -> bool:
        """True len vtedy, keď `stored` je presne aktuálna úplná snímka (žiadne novšie overlay/držané trhy)."""
        return (stored is not None and stored.complete and stored.confirmed_at == at
                and stored.observed_at == at and len(stored.markets) == expected_markets
                and fid not in self._held
                and all(m.confirmed_at == at and m.observed_at == at for m in stored.markets))

    def _apply_raw_hit(self, hit: _RawEventHit, cache_key: tuple[Any, int, bytes], at: float, cat: str) -> None:
        template = hit.fixture
        assert template is not None
        fid = hit.fid
        if at <= self._tombstones.get(fid, 0.0):
            return
        if cat:
            self._cats.setdefault(fid, set()).add(cat)
        proven = template.complete
        if proven and at <= self._complete_at.get(fid, 0.0):
            return
        old = self._fixtures.get(fid)
        if old is template and proven and at > old.confirmed_at and fid not in self._held:
            # Bajtovo zhodný surový protobuf `Event` a nezmenený úplný stav: priamy restamp bez `_merged`.
            new_mkts = _restamp_markets(old.markets, at)
            new_fx = _clone_fixture_times(old, at, at, new_mkts)
            self._fixtures[fid] = new_fx
            self._complete_at[fid] = at
            self._mutated()
            self._sports[old.sport_raw] += 1
            tok = self._tokens.get(fid)
            if tok is not None and tok[0] is old:
                self._tokens[fid] = (new_fx, tok[1], None)
            if cache_key in self._raw_cache:
                self._raw_cache[cache_key] = _RawEventHit(fid, False, new_fx)
                self._raw_cache.move_to_end(cache_key)
            return
        self._apply(_restamp_fixture(template, at), cat)
        stored = self._fixtures.get(fid)
        if cache_key in self._raw_cache:
            if proven and self._is_pure_complete(fid, stored, len(template.markets), at):
                self._raw_cache[cache_key] = _RawEventHit(fid, False, stored)
            self._raw_cache.move_to_end(cache_key)

    def _apply_raw_miss(self, path: tuple[Mapping[str, Any], ...], event: Mapping[str, Any],
                        cache_key: tuple[Any, int, bytes], at: float, cat: str) -> None:
        fx = self._map(path, event, at)
        before = self._mutations
        self._apply(fx, cat)
        if self._mutations == before:
            return
        stored = self._fixtures.get(fx.id)
        tmpl = stored if (fx.complete and self._is_pure_complete(fx.id, stored, len(fx.markets), at)) else fx
        self._cache_put(fx.id, cache_key, _RawEventHit(fx.id, False, tmpl))

    def _apply(self, fx: Fixture, cat: str) -> None:
        at = fx.confirmed_at
        # Capture z doby pred/počas dôkazu odstránenia alebo odchodu do LIVE: starší PREMATCH stav sa nikdy
        # nevracia – stávkovka ho v čase capture už mohla mať stiahnutý alebo zápas už bežal.
        if at <= self._tombstones.get(fx.id, 0.0):
            return
        if cat:
            self._cats.setdefault(fx.id, set()).add(cat)    # zápas patrí do kategórie zoznamu, ktorý ho priniesol:
                                                            # platí aj pre pozorovanie, ktoré kvôli staršiu nič nepotvrdí.
                                                            # Bez neho by sa oneskorená ÚPLNÁ dávka kategórie nikdy neukončila
                                                            # odstránením – zápas by zostal naveky. Nesmie sa zaznamenať iba pri
                                                            # capture pred/počas tombstonu: taký capture je starší dôkaz než odstránenie.
        proven = fx.complete
        if proven and at <= self._complete_at.get(fx.id, 0.0):
            return                        # úplné pozorovanie staršie než posledná úplná snímka: nesmie
                                        # vrátiť trhy stiahnuté novšou snímkou ani cúvnuť časmi dozadu
        old = self._fixtures.get(fx.id)
        if old is not None:
            if proven:
                # Úplné pozorovanie je pre množinu trhov autoritatívne; trhy, ktoré medzitým obnovilo novšie pozorovanie, ostávajú.
                # Autorita sa vzťahuje LEN na trhy: hlavička (štart, status, mená, súťaž) patrí čerstvejšiemu
                # capture. Keby išla zo staršej úplnej snímky, requeue by vrátil preložený výkop alebo
                # znovu otvoril suspendovaný zápas – čiastočné pozorovanie hlavičku taktiež potvrdilo.
                merged, _ = _merged(fx, old, after=at)
                hdr, ohd = (fx, old) if at >= old.confirmed_at else (old, fx)
                fx = replace(hdr, markets=merged, complete=True, confirmed_at=max(at, old.confirmed_at),
                             observed_at=max(at, old.observed_at),
                             declared_markets=fx.declared_markets if fx.declared_markets is not None
                             else ohd.declared_markets)
                self._held.pop(fx.id, None)
                self._complete_at[fx.id] = max(at, self._complete_at.get(fx.id, 0.0))
            else:
                if at <= old.confirmed_at:
                    return                                      # staršie/rovnaké pozorovanie nič nemení
                # Čiastočné pozorovanie: zhodné trhy sa obnovia, ostatné (z detailu) ostávajú so svojimi časmi.
                merged, kept = _merged(old, fx)
                fx = replace(fx, markets=merged, complete=old.complete,
                             declared_markets=old.declared_markets if old.declared_markets is not None
                             else fx.declared_markets, observed_at=max(at, old.observed_at))
                if kept:
                    self._held[fx.id] = kept
                else:
                    self._held.pop(fx.id, None)
        elif proven:
            self._complete_at[fx.id] = max(at, self._complete_at.get(fx.id, 0.0))
        self._fixtures[fx.id] = fx
        self._mutated()
        self._sports[fx.sport_raw] += 1

    # ------------------------------------------------------------------ výstup
    def _prune(self) -> None:
        # Odrezanie podľa času posledného capture (nie hodín steny, vzor nike): zápas začatý dávno
        # pred najnovším capture zdroj už nedopĺňa; builder z chýbajúceho zápasu spraví `removed`.
        horizon = (self._last_accept or 0.0) - _PRUNE_AGE
        for fid in [fid for fid, fx in self._fixtures.items()
                    if fx.start is not None and fx.start < horizon]:
            del self._fixtures[fid]
            self._cats.pop(fid, None)
            self._held.pop(fid, None)
            self._complete_at.pop(fid, None)
            self._cache_evict_fid(fid)
            self._mutated()
        # Tombstone potrebný nie je pri capture, ktorý je sám pred horizontom: také pozorovanie by si
        # zápas pridalo len s expirovanými časmi a ďalšie koleso ho zasa odreže (bezpečné zabudnutie).
        for fid in [fid for fid, removal in self._tombstones.items() if removal < horizon]:
            del self._tombstones[fid]
        for fid in [fid for fid, done in self._complete_at.items()
                    if fid not in self._fixtures and done < horizon]:
            del self._complete_at[fid]

    def collect(self) -> list[Batch]:
        with self._lock:
            self._prune()
            # Explicitné potvrdenie držaného trhu sa musí preniesť, aj keď sa ceny nezmenili.
            items = []
            for fx in self._fixtures.values():
                cached = self._tokens.get(fx.id)
                if cached is None:
                    self._ver_seq += 1
                    cached = (fx, self._ver_seq, market_times(fx))
                    self._tokens[fx.id] = cached
                elif cached[0] is not fx:
                    # Časy potvrdenia trhov idú cez `market_confirmed` (čitatelia mc=1), nie celým zápasom:
                    # `struct_ver` sa zvýši len pri zmene štruktúry/cien (bez alokácie kópií `Fixture`/`Market`).
                    if _same_fixture_content(cached[0], fx):
                        ver = cached[1]
                    else:
                        self._ver_seq += 1
                        ver = self._ver_seq
                    cached = (fx, ver, market_times(fx))
                    self._tokens[fx.id] = cached
                elif cached[2] is None:
                    cached = (fx, cached[1], market_times(fx))
                    self._tokens[fx.id] = cached
                items.append(Item(fx.id, cached[1], fx.confirmed_at, lambda fx=fx: fx, cached[2], fx))
            for fid in [fid for fid in self._tokens if fid not in self._fixtures]:
                del self._tokens[fid]
            health = Health(bool(self._fixtures), "ok" if self._fixtures else "syncing",
                            () if self._fixtures else ("zatiaľ žiadna spotrebovaná odpoveď",), 30.0)
            declared = {"fixtures": sum(self._declared_cat.values())} if self._declared_cat else {"fixtures": len(self._fixtures)}
            coverage = Coverage(declared, self._pending(), self._complete_flag(), self._gaps())
            return [self._builder.build(items, health, coverage)]

    def resync(self, source: str) -> None:
        with self._lock:
            if source == SOURCE:
                self._builder.reset()

    def plan(self, now: float, peers: Sequence[Any] = ()) -> dict[str, Any]:
        """{wanted, hot} v tvare tipos.mjs `ids(kind)`: plan[kind]['synottip'].
        CDP kolektor tváří detaily iba pre zápasy vo wanted/hot (plné zoznamy s GameIds
        ich nepotrebujú). Začaté zápasy sa neplánujú (štart pred `now`) – prematch detail pre ne
        nemá čo priniesť. Peers (ostatné brány) sa na poradie nemenia – zdroj nikdy nespájva
        zápasy naprieč stávkovkami sám; jediný overlap dôkaz je pasívny výrez `set_overlap`
        s kanonickým multiplierom (verified-only, fuzzy/diagnostic záznamy majú multiplier 1.0
        a poradie nezmenia). Overlap mení len PORADIE v rámci rovnakého počtu plánovaných detailov
        – žiadne nové ani zrýchlené upstream požiadavky (F2 default aj rozpočet sa nemenia).
        `candidate_ttl_sec`/`freshness_mode` sú informatívne dôkazy zdieľanej politiky."""
        with self._lock:
            overlap = self._overlap_entries or {}

            def overlap_key(f: Fixture) -> tuple:
                """(0,…) pre záznamy so zrýchlením; vnútri aktívny arb, skorý štart, menší multiplier.
                (1,…) = pozadie v pôvodnom poradí čerstvosti – nespárované zápasy nikdy nehladujú,
                lebo sa len odsunú za overené, nie z fronty navždy (lateness výber v kolektore)."""
                e = overlap.get(f.id)
                if not e:
                    return (1, 0.0, 0.0, 0.0)
                mult = e.get("multiplier")
                if not isinstance(mult, (int, float)) or mult >= 1.0:
                    return (1, 0.0, 0.0, 0.0)
                start_in = (f.start - now) if f.start is not None else math.inf
                return (0, 0.0 if e.get("active_arb_candidate") else 1.0, float(mult), start_in)

            fixtures = sorted((f for f in self._fixtures.values() if f.start is None or f.start >= now),
                              key=lambda f: (overlap_key(f), -(f.confirmed_at or 0.0)))
            # Priorita (bounded): zápas športu, ktorý v ponuke hlási typ trhu, o ktorý nežiadame, ide na detail
            # skôr (20 s pruh namiesto 60 s) – detail môže tie trhy priniesť. `hot` ostáva podľa čerstvosti
            # (zápasy blízko surebetu), takže 6 s pruh sa nemení a počet požiadaviek nerastie.
            priority = [f.id for f in fixtures
                        if any(cat in self._extra_games for cat in self._cats.get(f.id, ()))][:PRIORITY_MAX]
            front = set(priority)
            plan = {"wanted": priority + [f.id for f in fixtures if f.id not in front],
                    "hot": [f.id for f in fixtures[:60]],
                    "candidate_ttl_sec": self._ttl(), "freshness_mode": self._freshness.mode}
            full_pass = {cat: s["pass"] for cat, s in sorted(self._passes.items()) if s["complete"] is True}
            if full_pass:
                plan["full_pass"] = full_pass
            if self._filtered:
                plan["filtered_pass"] = {cat: [s["full_pass"], s["mode"]] for cat, s in self._filtered.items()}
            return plan

    def _market_review(self) -> list:
        """Stavové dopyty nemajú opakovane prechádzať celú ponuku pod zámkom brány."""
        now = self._clock()
        cached = self._review_cache
        if cached is not None and (cached[0] == self._mutations or now - cached[1] < _REVIEW_REFRESH_SEC):
            return cached[2]
        rows = _review_rows_cap(mapping.market_review_evidence(self._fixtures.values(), limit=25))
        self._review_cache = (self._mutations, now, rows)
        return rows

    def status(self) -> dict:
        with self._lock:
            f2 = {}
            for cat, s in sorted(self._passes.items()):
                filtered = self._filtered.get(cat, {})
                f2[cat] = {"full_at": self._full_at.get(cat, 0.0), "full": self._full_counts[cat],
                           "partial": self._partial_counts[cat] + self._aborted[cat],
                           "filtered": filtered.get("ok", 0), "fallback": filtered.get("failed", 0),
                           "mode": filtered.get("mode", "full"), "reason": filtered.get("reason")}
            return {"accepted": self._accepted, "rejected": dict(self._rejected),
                    "last_accept_at": self._last_accept, "fixtures": len(self._fixtures),
                    "markets": sum(len(f.markets) for f in self._fixtures.values()),
                    "selections": sum(len(m.selections) for f in self._fixtures.values() for m in f.markets),
                    "sports": {k: v for k, v in self._sports.most_common()},
                    "passes": {cat: {"pass": s["pass"], "pages": s["pages"], "complete": s["complete"]}
                               for cat, s in sorted(self._passes.items())},
                    "f2": f2,
                    "dupes": dict(self._dupes),
                    "requested_games": {cat: list(ids) for cat, ids in sorted(self._requested.items())},
                    "available_games": {cat: ids for cat, ids in sorted(self._adv_games.items())},
                    "detail_priority": {cat: list(ids) for cat, ids in sorted(self._extra_games.items())},
                    "held_markets": {fid: len(ids) for fid, ids in sorted(self._held.items())},
                    "live_invalidated": dict(self._live_invalidated),
                    "tombstones": len(self._tombstones),
                    "freshness_mode": self._freshness.mode, "candidate_ttl_sec": self._ttl(),
                    "market_review": self._market_review(),
                    "last_error": self._last_error, "site": SITE, "source": SOURCE, "bookmaker": INFO.bookmaker}


    def _running(self, cat: str, s: dict[str, Any]) -> bool:
        """Bežiaca dávka bez chyby po úplnej predošlej: zápasy športu sú z úplnej dávky, nič nechýba."""
        return s["complete"] is None and not s["gap"] and not s.get("count_changed") and self._finished.get(cat) is True

    def _pending(self) -> dict[str, int]:
        """Zápasy, ktoré stávkovka deklaruje a v neukončenej dávke športu bez úplnej predošlej ešte neprišli."""
        n = sum(max(0, s["declared"] - len(s["seen"])) for cat, s in self._passes.items()
                if s["complete"] is not True and not self._running(cat, s))
        return {"fixtures": n} if n else {}

    def _complete_flag(self) -> bool | None:
        """True = posledná ukončená dávka každého športu bola úplná a bežiaca dávka zatiaľ nič nestratila;
        None = bez zoznamu."""
        if not self._passes:
            return None
        return all(s["complete"] is True or self._running(cat, s) for cat, s in self._passes.items())

    def _gaps(self) -> tuple[str, ...]:
        gaps = ["CDP cesta: zoznamy športov s GameIds = doložené typy ∪ ponuka športu, detaily len ak ich zberač zapne; LIVE sa nezbiera",
                "pokrytie z UnpaginatedEventCount je horná hranica; kompletnosť jednotlivých zápasov z DetailCount"]
        partial = sum(1 for f in self._fixtures.values() if not f.complete)
        if partial:
            gaps.append(f"{partial} zápasov bez dôkazu úplných trhov (počet trhov ≠ DetailCount)")
        for cat, s in sorted(self._passes.items()):
            if s["complete"] is True or self._running(cat, s):
                continue
            if not s["pass"]:
                gaps.append(f"šport {cat}: zoznam bez stránkovania (jedna požiadavka) – úplnosť sa nedá potvrdiť, "
                            "zápasy sa neodstraňujú")
            elif s["gap"]:
                gaps.append(f"šport {cat}: v dávke {s['pass']} chýba stránka (ďalšia sa čakala na Skip {s['gap_at']}) "
                            "– zápasy sa neodstraňujú")
            elif s["count_changed"]:
                gaps.append(f"šport {cat}: deklarovaný počet sa počas dávky {s['pass']} menil – zápasy sa neodstraňujú")
            elif s["short"] and not s["dekl"]:
                gaps.append(f"šport {cat}: uzatváracia stránka dávky {s['pass']} nemá deklarovaný počet zápasov "
                            f"(UnpaginatedEventCount) – úplnosť sa nedá potvrdiť, zápasy sa neodstraňujú")
            elif s["short"]:
                gaps.append(f"šport {cat}: stávkovka deklaruje {s['declared']} zápasov, stránky dali {len(s['seen'])} "
                            f"(dávka {s['pass']} sa ukončila kratšou stránkou) – zápasy sa neodstraňujú")
            else:
                gaps.append(f"šport {cat}: dávka {s['pass']} neukončená po {s['pages']} stránkach "
                            "(chýba kratšia/prázdna stránka) – zápasy sa neodstraňujú")
        for cat, n in sorted(self._aborted.items()):
            gaps.append(f"šport {cat}: {n} predošlých dávok sa neukončilo – zápasy z nich sa neodstraňovali")
        if self._held:
            gaps.append(f"{sum(len(v) for v in self._held.values())} trhov v {len(self._held)} zápasoch zatiaľ "
                        "nepotvrdil zoznam (GameIds) – ostávajú s pôvodnými časmi, kým nevyprší ich max_age")
        for cat, advertised in sorted(self._adv_games.items()):
            requested = self._requested.get(cat)
            extra = sorted(set(advertised) - set(requested or ()))
            if requested is None or not extra:
                continue
            gaps.append(f"šport {cat}: filter ponuky (AvailableGames) hlási typy trhov {extra}, o ktoré posledná dávka "
                        "nežiadala – zberač ich žiada od ďalšej dávky (GameIds = GAME_IDS ∪ AvailableGames ∪ hlavné typy)")
        if self._dupes:
            gaps.append("zápas videný vo viacerých stránkach tej istej dávky: "
                        + ", ".join(f"šport {c} ×{n}" for c, n in sorted(self._dupes.items())))
        return tuple(gaps)
