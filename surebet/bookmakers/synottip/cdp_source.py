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
"""
from __future__ import annotations

import json
import re
import time
from collections import Counter
from dataclasses import replace
from collections.abc import Callable, Sequence
from typing import Any, Mapping

from ...ingestion.adapter import BatchBuilder, Item
from ...ingestion.contract import Batch, Coverage, Fixture, Health, Market
from ..tipos.api import MAX_GAME_ID, ApiError, available, decode, walk
from . import INFO, mapping

SITE = "synottip"
HOSTS = ("synottip.sk",)
SOURCE = "prematch"
SPORT = ""          # meno športu v zozname sa berie zo stromu; dočasný stav pre hlášku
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
# Dedup: zoznam športu a detail téhož zápasu; novšie potvrdenie prepíše staršie, rovnaký obsah = potvrdenie.
MAX_AGE_DETAIL = MAX_AGE

_EVENTS = "GetWebStandardEvents"
_EXT = "GetWebStandardEventExt"
_API = "/WebServices/Api/SportsBettingService.svc/"
_WCF_DATE = re.compile(r"/Date\(([0-9]{13})\+0100\)/")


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
    over = {m.id: m for m in overlay.markets
            if after is None or (m.confirmed_at if m.confirmed_at is not None else overlay.confirmed_at) > after}
    kept: set[str] = set()
    out: list[Market] = []
    for m in base.markets:
        nxt = over.pop(m.id, None)
        out.append(nxt if nxt is not None else m)
        if nxt is None:
            kept.add(m.id)
    return tuple(out) + tuple(over.values()), kept


class CaptureSource:
    """Rozhranie `cdp_source` (kontrakt): accept -> collect -> plan -> status."""

    info = INFO

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._builder = BatchBuilder(INFO.bookmaker, SOURCE, clock)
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
        self._tokens: dict[str, tuple[Fixture, Fixture]] = {}  # zápas -> (Fixture, token bez časov) pre BatchBuilder
        self._sports: Counter[str] = Counter()
        self._markets = 0
        self._selections = 0
        self._rejected: Counter[str] = Counter()
        self._accepted = 0
        self._last_accept: float | None = None
        self._last_error: str | None = None

    # ------------------------------------------------------------------ vstup
    def accept(self, item: Mapping[str, Any]) -> str | None:
        """None = spotrebované; inak krátky stabilný kód zamietnutia (nikdy nevyniká)."""
        try:
            kind = self._route(item)
            if kind is None:
                return self._reject("unknown_url")
            at = float(item.get("captured_at") or self._clock())
            if at <= 0 or at > self._clock() + 300.0:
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
        data = decode({"ReturnValue": value}, "Events")
        if data is None:
            raise ApiError("Events: chýba protobuf snímka")
        tree = data.get("EventTree")
        body = _body(item)
        cat = str(body.get("CategoryID") or "")
        if "From" in body or "To" in body:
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
        rows = list(walk(tree))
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
        state = self._page_state(cat, page)
        if state is not None and not state["pages"]:
            previous_filter = self._filtered.get(cat)
            if previous_filter and previous_filter["mode"] == "pending":
                previous_filter.update(mode="fallback", reason="nedokončená filtrovaná dávka",
                                       failed=previous_filter["failed"] + 1)
                previous_filter.pop("rows", None)
        seen: set[str] = set()
        # športy stromu: prvok cesty je šport; ten istý zápas v dvoch stránkach = duplikát (novší capture platí)
        for path, event in rows:
            fid = str(event.get("Id"))
            if state is not None and fid in state["seen"]:
                self._dupes[cat] += 1
            seen.add(fid)
            if event.get("IsLive"):
                continue
            self._ingest(path, event, at, transport="rest:event", cat=cat)
        total = data.get("UnpaginatedEventCount")
        declared = isinstance(total, int) and total >= 0
        if declared:
            self._declared_cat[cat] = total
        if state is None:
            return                       # zberač bez stránkovania: jedna odpoveď, úplnosť sa nedá potvrdiť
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
                     "count": count, "top": top, "rows": {}, "pages": 0,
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
        for fx in rows.values():
            if fx is not None and ((old := self._fixtures.get(fx.id)) is None or fx.confirmed_at > old.confirmed_at):
                self._apply(fx, cat)
        del state["rows"]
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
        Staršia (znova doručená) dávka nesmie odstrániť novšie pozorovanie: maže len zápasy potvrdené skôr."""
        for fid in [fid for fid, cats in self._cats.items()
                    if cat in cats and fid not in seen
                    and self._fixtures[fid].confirmed_at < at]:
            self._cats[fid].discard(cat)
            if not self._cats[fid]:
                del self._cats[fid]
                self._fixtures.pop(fid, None)
                self._held.pop(fid, None)

    def _detail(self, value: str, item: Mapping[str, Any], at: float) -> None:
        data = decode({"ReturnValue": value}, "Ext")
        if data is None:
            raise ApiError("Ext: chýba protobuf snímka")
        rows = list(walk((data.get("Event") or {}).get("EventTree")))
        if not rows:
            raise ApiError("Ext: prázdny strom zápasu")
        for path, event in rows:
            self._ingest(path, event, at, transport="rest:event", detail=True)

    @staticmethod
    def _map(path: tuple[Mapping[str, Any], ...], event: Mapping[str, Any], at: float) -> Fixture:
        sport_raw = str((path[0].get("Name") if path else "") or "")
        fx = mapping.prematch(sport_raw, path, event, confirmed_at=at, max_age=MAX_AGE, complete=True, observed_at=at)
        # Úplnosť trhu dokazuje výhradne zhoda DetailCount, nie existencia alebo rozsah zoznamu.
        return fx if fx.complete and fx.declared_markets == len(fx.markets) else replace(fx, complete=False)

    def _ingest(self, path: tuple[Mapping[str, Any], ...], event: Mapping[str, Any], at: float,
                transport: str, detail: bool = False, cat: str = "") -> None:
        self._apply(self._map(path, event, at), cat)

    def _apply(self, fx: Fixture, cat: str) -> None:
        at = fx.confirmed_at
        proven = fx.complete
        old = self._fixtures.get(fx.id)
        if old is not None:
            if proven:
                # Úplné pozorovanie je pre množinu trhov autoritatívne; trhy, ktoré medzitým obnovilo novšie pozorovanie, ostávajú.
                merged, _ = _merged(fx, old, after=at)
                fx = replace(fx, markets=merged, complete=True, confirmed_at=max(at, old.confirmed_at),
                             observed_at=max(at, old.observed_at))
                self._held.pop(fx.id, None)
            else:
                if at <= old.confirmed_at:
                    return                                      # staršie/rovnaké pozorovanie nič nemení
                # Čiastočné pozorovanie: zhodné trhy sa obnovia, ostatné (z detailu) ostávajú so svojimi časmi.
                merged, kept = _merged(old, fx)
                # Držaný trh si nesie vlastný čas potvrdenia, aby nedostal čerstvosť novšieho zoznamu.
                merged = tuple(replace(m, confirmed_at=m.confirmed_at if m.confirmed_at is not None else old.confirmed_at)
                               if m.id in kept else m for m in merged)
                fx = replace(fx, markets=merged, complete=old.complete,
                             declared_markets=old.declared_markets if old.declared_markets is not None
                             else fx.declared_markets, observed_at=max(at, old.observed_at))
                if kept:
                    self._held[fx.id] = kept
                else:
                    self._held.pop(fx.id, None)
        self._fixtures[fx.id] = fx
        if cat:
            self._cats.setdefault(fx.id, set()).add(cat)        # zápas patrí do kategórie zoznamu, ktorý ho priniesol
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

    def collect(self) -> list[Batch]:
        self._prune()
        # Explicitné potvrdenie držaného trhu sa musí preniesť, aj keď sa ceny nezmenili.
        items = []
        for fx in self._fixtures.values():
            cached = self._tokens.get(fx.id)
            if cached is None or cached[0] is not fx:    # token sa skladá len pre zmenený zápas (pump beží každú sekundu)
                cached = (fx, replace(fx, confirmed_at=0.0, observed_at=0.0,
                                      markets=tuple(replace(m, observed_at=0.0) for m in fx.markets)))
                self._tokens[fx.id] = cached
            items.append(Item(fx.id, cached[1], fx.confirmed_at, lambda fx=fx: fx))
        for fid in [fid for fid in self._tokens if fid not in self._fixtures]:
            del self._tokens[fid]
        health = Health(bool(self._fixtures), "ok" if self._fixtures else "syncing",
                        () if self._fixtures else ("zatiaľ žiadna spotrebovaná odpoveď",), 30.0)
        declared = {"fixtures": sum(self._declared_cat.values())} if self._declared_cat else {"fixtures": len(self._fixtures)}
        coverage = Coverage(declared, self._pending(), self._complete_flag(), self._gaps())
        return [self._builder.build(items, health, coverage)]

    def resync(self, source: str) -> None:
        if source == SOURCE:
            self._builder.reset()

    def plan(self, now: float, peers: Sequence[Any] = ()) -> dict[str, Any]:
        """{wanted, hot} v tvare tipos.mjs `ids(kind)`: plan[kind]['synottip'].
        CDP kolektor tváří detaily iba pre zápasy vo wanted/hot (plné zoznamy s GameIds
        ich nepotrebujú). Začaté zápasy sa neplánujú (štart pred `now`) – prematch detail pre ne
        nemá čo priniesť. Peers (ostatné brány) sa na poradie nemenia – poradie = čerstvosť."""
        fixtures = sorted((f for f in self._fixtures.values() if f.start is None or f.start >= now),
                          key=lambda f: -f.confirmed_at)
        # Priorita (bounded): zápas športu, ktorý v ponuke hlási typ trhu, o ktorý nežiadame, ide na detail
        # skôr (20 s pruh namiesto 60 s) – detail môže tie trhy priniesť. `hot` ostáva podľa čerstvosti
        # (zápasy blízko surebetu), takže 6 s pruh sa nemení a počet požiadaviek nerastie.
        priority = [f.id for f in fixtures
                    if any(cat in self._extra_games for cat in self._cats.get(f.id, ()))][:PRIORITY_MAX]
        front = set(priority)
        plan = {"wanted": priority + [f.id for f in fixtures if f.id not in front],
                "hot": [f.id for f in fixtures[:60]]}
        full_pass = {cat: s["pass"] for cat, s in sorted(self._passes.items()) if s["complete"] is True}
        if full_pass:
            plan["full_pass"] = full_pass
        if self._filtered:
            plan["filtered_pass"] = {cat: [s["full_pass"], s["mode"]] for cat, s in self._filtered.items()}
        return plan

    def status(self) -> dict:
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
