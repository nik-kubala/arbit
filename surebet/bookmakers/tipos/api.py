"""Tipos (tipkurz.etipos.sk) – verejné API ponuky: HTTP klient a dekóder odpovedí.

Všetko sú POST požiadavky s JSON telom bez cookies; anonymný token vydá `GetLiveInitData` (reCAPTCHA je
v nastaveniach webu vypnutá, token server pri čítaní ponuky nekontroluje, len ho vyžaduje). Odpoveď má obálku
`{Result, Token, ReturnValue}`; PREMATCH metódy nesú v `ReturnValue` base64 protobuf (schéma z app.min.js webu),
LIVE zoznam je čistý JSON. Server nekomprimuje – bajty na drôte = telo. Postup objavenia: INTEGRATION.md.
"""
from __future__ import annotations

import base64
import binascii
import importlib.util
import logging
import struct
import threading
from typing import Any, Iterator

log = logging.getLogger("surebet.bookmakers.tipos")

BASE = "https://tipkurz.etipos.sk/WebServices"
INIT = "/ApiSession/SportsBettingSessionService.svc/GetLiveInitData"
CATEGORIES = "/Api/SportsBettingService.svc/GetWebStandardCategories"
EVENTS = "/Api/SportsBettingService.svc/GetWebStandardEvents"
EVENT = "/Api/SportsBettingService.svc/GetWebStandardEventExt"
LIVE = "/Api/webapi/GetLiveEventsWL"
_HAS_BROTLI = any(importlib.util.find_spec(m) is not None for m in ("brotli", "brotlicffi"))
ACCEPT_ENCODING = "gzip, deflate, br" if _HAS_BROTLI else "gzip, deflate"
# bez Accept vracia server XML; Accept-Encoding inzeruje len lokálne podporované kódovania (IIS 10 historicky
# nekomprimoval – živé správanie po obnove prístupu ostáva neoverené)
HEADERS = {"Accept": "application/json, text/plain, */*", "Accept-Encoding": ACCEPT_ENCODING}
LANGUAGE = 17                                                   # slovenčina
PREMATCH_APP, LIVE_APP = 1, 0                                   # AppType tokenu (web ich rozlišuje)
FAILED, SUCCESS, NO_CHANGE, SESSION_EXPIRED = 0, 1, 2, 3        # enum Result z app.min.js
# AvailableGames obsahuje syntetické „Zápasy“ 18446744073709551517 (uint64); server ho v GameIds odmietne (HTTP 400)
MAX_GAME_ID = 2**31 - 1

# Podmnožina protobuf schémy webu: pole -> (meno, podsúčasť). "s" = reťazec, None = číslo, "*" = opakované.
_SCHEMA: dict[str, dict[int, tuple[str, str | None]]] = {
    "Cats": {1: ("Categories", "L1"), 2: ("TimeStamp", None)},
    "Events": {1: ("EventTree", "L1"), 2: ("AvailableGames*", "GameFilter"), 3: ("UnpaginatedEventCount", None)},
    "Ext": {1: ("Event", "EventResp"), 2: ("IsLiveAvailable", None)},
    "EventResp": {1: ("EventTree", "L1"), 2: ("TimeStamp", None)},
    "L1": {1: ("Categories*", "L2")},
    "L2": {1: ("Base", "Base"), 4: ("Categories*", "L3"), 5: ("IsVirtual", None)},
    "L3": {1: ("Base", "Base"), 2: ("Categories*", "L4")},
    "L4": {1: ("Base", "Base")},
    "Base": {1: ("Id", "s"), 2: ("Name", "s"), 5: ("Events*", "Event")},
    "Event": {1: ("Id", None), 2: ("Name", "s"), 4: ("Date", "Timestamp"), 5: ("StatisticsExternalId", "s"),
              6: ("GameGroups*", "GameGroup"), 7: ("CategoryId", "s"), 10: ("DetailCount", None),
              13: ("CategoryPath", "s"), 14: ("IsLive", None)},
    "Timestamp": {1: ("Value", None)},
    "GameGroup": {1: ("ID", None), 2: ("Name", "s"), 3: ("Games*", "Game")},
    # Pole 13 ("Info") v Game je dlhý popisný text pravidiel; adaptér ani mapovanie ho nepoužívajú (~154 KB/155 zápasov)
    "Game": {1: ("ID", "s"), 2: ("Name", "s"), 6: ("Details*", "Detail"), 7: ("TemplateID", None)},
    "Detail": {1: ("ID", None), 2: ("Name", "s"), 3: ("LineNumber", None), 4: ("OddsList*", "Odds"),
               9: ("State", None), 10: ("Suspended", None)},
    "Odds": {1: ("TipID", "s"), 2: ("Name", "s"), 3: ("Rate", None), 6: ("State", None)},
    "GameFilter": {1: ("Id", None), 2: ("Name", "s")},
}


class ApiError(Exception):
    """Odpoveď sa nedá použiť; `blocked` = server odmietol prístup (401/403) – zber sa zastaví,
    `paused` = pruh je v pauze (429/503) – prechod sa nesmie hnať ďalšími požiadavkami."""

    def __init__(self, message: str, blocked: bool = False, paused: bool = False):
        super().__init__(message)
        self.blocked, self.paused = blocked, paused


def _varint(b: bytes, pos: int) -> tuple[int, int]:
    out = shift = 0
    while True:
        if shift >= 70:
            raise ValueError("protobuf: príliš dlhý varint")
        byte = b[pos]
        pos += 1
        out |= (byte & 0x7F) << shift
        if byte < 0x80:
            return out, pos
        shift += 7


def _message(b: bytes, msg: str, pos: int, end: int, _depth: int = 0, *, raw_events: bool = False) -> dict:
    if _depth > 32:
        raise ValueError("protobuf: príliš hlboké vnorenie")
    schema, out = _SCHEMA[msg], {}
    while pos < end:
        key, pos = _varint(b, pos)
        field, wire = key >> 3, key & 7
        if wire == 0:
            value, pos = _varint(b, pos)
        elif wire == 2:
            size, pos = _varint(b, pos)
            value, pos = (pos, pos + size), pos + size
        elif wire == 5:
            value, pos = struct.unpack_from("<f", b, pos)[0], pos + 4
        elif wire == 1:
            value, pos = struct.unpack_from("<d", b, pos)[0], pos + 8
        else:
            raise ValueError(f"protobuf: neznámy typ poľa {wire}")
        if pos > end:
            raise ValueError("protobuf: useknutá správa")
        spec = schema.get(field)
        if spec is None:
            continue
        name, sub = spec
        if sub == "s":
            if wire != 2:
                raise ValueError(f"protobuf: pole {name} očakáva reťazec")
            start, stop = value
            value = b[start:stop].decode("utf-8")
        elif sub is not None:
            if wire != 2:
                raise ValueError(f"protobuf: pole {name} očakáva podsprávu {sub}")
            start, stop = value
            if raw_events and sub == "Event":
                if _depth + 1 > 32:
                    raise ValueError("protobuf: príliš hlboké vnorenie")
                value = b[start:stop]
            else:
                value = _message(b, sub, start, stop, _depth + 1, raw_events=raw_events)
        elif wire == 2:
            raise ValueError(f"protobuf: pole {name} očakáva číslo")
        if name.endswith("*"):
            out.setdefault(name[:-1], []).append(value)
        else:
            out[name] = value
    return out


def decode_with_size(data: dict, msg: str) -> tuple[dict | None, int]:
    """`ReturnValue` obálky (base64 protobuf) -> (slovník podľa schémy | None, dekódované protobuf bajty)."""
    raw = data.get("ReturnValue")
    if raw is None:
        return None, 0
    try:
        b = base64.b64decode(raw, validate=True)
        return _message(b, msg, 0, len(b)), len(b)
    except (binascii.Error, ValueError, IndexError, struct.error, TypeError, RecursionError) as e:
        raise ApiError(f"nečitateľný protobuf {msg}: {type(e).__name__}") from e


def decode(data: dict, msg: str) -> dict | None:
    """`ReturnValue` obálky (base64 protobuf) -> slovník podľa schémy; None = server nič neposlal (NoChange)."""
    out, _size = decode_with_size(data, msg)
    return out


def decode_raw_events(data: dict, msg: str) -> dict | None:
    """Dekóduje obálku a strom kategórií ako `decode()`, ale každú podsprávu `Event` ponechá ako
    surové protobuf bajty (`bytes`), aby volajúci mohol preskočiť plný rozbor pre bajtovo zhodné zápasy."""
    raw = data.get("ReturnValue")
    if raw is None:
        return None
    try:
        b = base64.b64decode(raw, validate=True)
        return _message(b, msg, 0, len(b), raw_events=True)
    except (binascii.Error, ValueError, IndexError, struct.error, TypeError, RecursionError) as e:
        raise ApiError(f"nečitateľný protobuf {msg}: {type(e).__name__}") from e


def decode_event_bytes(raw: bytes, *, depth: int = 6) -> dict:
    """Dekóduje jeden surový protobuf `Event` z `decode_raw_events()` rovnakými pravidlami ako `decode()`."""
    try:
        return _message(raw, "Event", 0, len(raw), _depth=depth)
    except (ValueError, IndexError, struct.error, TypeError, RecursionError) as e:
        raise ApiError(f"nečitateľný protobuf Event: {type(e).__name__}") from e


def walk(tree: dict | None) -> Iterator[tuple[tuple[dict, ...], dict]]:
    """Strom kategórií -> (cesta kategórií [šport, krajina, súťaž …], zápas). Zápasy môžu visieť na ktorejkoľvek úrovni."""
    if not isinstance(tree, dict):
        return

    def rec(node: Any, path: tuple[dict, ...], depth: int):
        if not isinstance(node, dict) or depth > 32:
            return
        raw_base = node.get("Base")
        base = raw_base if isinstance(raw_base, dict) else {}
        here = path + (base,)
        events = base.get("Events")
        if isinstance(events, (list, tuple)):
            for event in events:
                if isinstance(event, dict):
                    yield here, event
        children = node.get("Categories")
        if isinstance(children, (list, tuple)):
            for child in children:
                yield from rec(child, here, depth + 1)

    cats = tree.get("Categories")
    if isinstance(cats, (list, tuple)):
        for sport in cats:
            yield from rec(sport, (), 0)


def walk_raw(tree: dict | None) -> Iterator[tuple[tuple[dict, ...], bytes]]:
    """Strom kategórií z `decode_raw_events()` -> (cesta kategórií, surové protobuf bajty `Event`)."""
    if not isinstance(tree, dict):
        return

    def rec(node: Any, path: tuple[dict, ...], depth: int):
        if not isinstance(node, dict) or depth > 32:
            return
        raw_base = node.get("Base")
        base = raw_base if isinstance(raw_base, dict) else {}
        here = path + (base,)
        events = base.get("Events")
        if isinstance(events, (list, tuple)):
            for event in events:
                if isinstance(event, bytes):
                    yield here, event
        children = node.get("Categories")
        if isinstance(children, (list, tuple)):
            for child in children:
                yield from rec(child, here, depth + 1)

    cats = tree.get("Categories")
    if isinstance(cats, (list, tuple)):
        for sport in cats:
            yield from rec(sport, (), 0)


def _pos_game_id(raw: Any) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if 0 < raw <= MAX_GAME_ID else None
    if isinstance(raw, str) and raw.isascii() and raw.isdecimal() and len(raw) <= 10:
        val = int(raw)
        return val if 0 < val <= MAX_GAME_ID else None
    return None


def available(data: dict) -> set[int]:
    """Typy trhov z filtra športu (AvailableGames); syntetické 18446744073709551517 „Zápasy“ server v GameIds odmietne."""
    if not isinstance(data, dict):
        return set()
    games = data.get("AvailableGames")
    if not isinstance(games, (list, tuple)):
        return set()
    out: set[int] = set()
    for g in games:
        if isinstance(g, dict):
            gid = _pos_game_id(g.get("Id"))
            if gid is not None:
                out.add(gid)
    return out


def game_ids(data: dict) -> set[int]:
    """Typy trhov, ktoré odpoveď zoznamu pozná: AvailableGames + typy trhov v zápasoch (hlavný typ športu,
    napr. 19 „Zápas“, v AvailableGames nie je a bez neho by ho server pri zadaných GameIds vynechal)."""
    if not isinstance(data, dict):
        return set()
    out = available(data)
    for _path, event in walk(data.get("EventTree")):
        groups = event.get("GameGroups")
        if not isinstance(groups, (list, tuple)):
            continue
        for group in groups:
            if not isinstance(group, dict):
                continue
            games = group.get("Games")
            if not isinstance(games, (list, tuple)):
                continue
            for game in games:
                if not isinstance(game, dict):
                    continue
                head = str(game.get("ID") or "").split("d", 1)[0]
                gid = _pos_game_id(head)
                if gid is not None:
                    out.add(gid)
    return out


class TiposClient:
    """Tenká vrstva nad `PoliteHTTP` (POST): token, obálka `Result`, dekódovanie. Vlákno-bezpečná.
    `http` číta PREMATCH, `live_http` LIVE zoznam (vlastný pruh limitov, aby ho dlhý prechod neblokoval)."""

    def __init__(self, http, live_http=None):
        self.http, self.live_http = http, live_http or http
        self._tokens: dict[int, str] = {}
        self._lock = threading.Lock()
        self._decoded_bytes: dict[str, int] = {}
        self._tls = threading.local()

    def last_request_started_at(self) -> float | None:
        """Čas štartu posledného HTTP volania v aktuálnom vlákne (pre C5 ochranu proti oneskoreným odpovediam)."""
        return getattr(self._tls, "started_at", None)
    def _lane(self, app: int):
        return self.live_http if app == LIVE_APP else self.http

    @staticmethod
    def _body(r, endpoint: str) -> dict:
        if not r.ok:
            raise ApiError(f"{endpoint}: {r.error} {r.status or ''}".strip(), blocked=r.error == "blocked",
                           paused=r.error in ("paused", "rate_limited"))
        if not isinstance(r.data, dict):
            raise ApiError(f"{endpoint}: odpoveď nie je objekt")
        return r.data

    def _token(self, app: int) -> str:
        with self._lock:
            token = self._tokens.get(app)
        if token:
            return token
        r = self._lane(app).post(INIT, {"Version": "SK-I", "LanguageID": LANGUAGE, "AppType": app,
                                        "CanGetRightBanner": False, "RecaptchaResponse": None}, "session")
        data = self._body(r, "session")
        token = data.get("Token")
        if data.get("Result") != SUCCESS or not isinstance(token, str) or not token:
            raise ApiError(f"session: Result {data.get('Result')!r}, bez tokenu")
        with self._lock:
            self._tokens[app] = token
        return token

    def call(self, path: str, body: dict, endpoint: str, app: int = PREMATCH_APP, *,
             retry_session: bool = True, ticket=None, on_paid=None) -> tuple[dict, float]:
        """-> (obálka odpovede, čas prijatia). Vypršaná (Result 3) alebo odmietnutá (Result 0) session sa raz
        obnoví novým tokenom, aby token nemusel čakať na reštart procesu."""
        for attempt in (0, 1):
            token = self._token(app)
            headers = {"Verify": f"sport {token}"} if app == LIVE_APP else None   # LIVE API to vyžaduje
            r = self._lane(app).post(path, {**body, "LanguageID": LANGUAGE, "Token": token}, endpoint, headers,
                                     **({"ticket": ticket} if ticket is not None else {}))
            data = self._body(r, endpoint)
            result = data.get("Result")
            if result in (SESSION_EXPIRED, FAILED) and attempt == 0:
                with self._lock:
                    if self._tokens.get(app) == token:
                        del self._tokens[app]
                if retry_session:
                    continue
            if result not in (SUCCESS, NO_CHANGE):
                raise ApiError(f"{endpoint}: Result {result!r}")
            self._tls.started_at = getattr(r, "started_at", r.finished_at)
            if on_paid is not None and result == SUCCESS and getattr(r, "paid", None) is not None:
                on_paid(r.paid)
            return data, r.finished_at
        raise ApiError(f"{endpoint}: session opakovane neplatná")

    def _record_decoded(self, endpoint: str, size: int) -> None:
        if size > 0:
            with self._lock:
                self._decoded_bytes[endpoint] = self._decoded_bytes.get(endpoint, 0) + size

    def categories(self) -> tuple[list[dict], float]:
        """-> (športy prvej úrovne vrátane virtuálnych skratiek `IsVirtual`, čas prijatia)."""
        data, at = self.call(CATEGORIES, {}, "categories")
        decoded, size = decode_with_size(data, "Cats")
        self._record_decoded("categories", size)
        categories = ((decoded or {}).get("Categories") or {}).get("Categories", [])
        # Bez snímky by cycle() odstránil aj zápasy z posledného úspešného prechodu.
        if data["Result"] != SUCCESS or not any(not c.get("IsVirtual") and (c.get("Base") or {}).get("Id")
                                                for c in categories):
            raise ApiError("categories: chýba snímka športov")
        return categories, at

    def events(self, category: str, games: list[int] | None, top: int, skip: int,
               *, endpoint: str = "events", on_paid=None) -> tuple[dict, float]:
        body: dict[str, Any] = {"CategoryID": str(category), "Top": top, "Skip": skip, "IncludeLiveCategories": False}
        if games:
            body["GameIds"] = games
        data, at = self.call(EVENTS, body, endpoint, on_paid=on_paid)
        decoded, size = decode_with_size(data, "Events")
        self._record_decoded(endpoint, size)
        if data["Result"] != SUCCESS or not decoded or (
                not decoded.get("EventTree") and decoded.get("UnpaginatedEventCount") != 0):
            raise ApiError(f"{endpoint}: chýba snímka zápasov")
        return decoded, at

    def event(self, event_id: str, *, retry_session: bool = True, ticket=None, on_paid=None) -> tuple[dict, float]:
        data, at = self.call(EVENT, {"EventID": int(event_id), "UseLongPolling": False, "TimeStamp": 0},
                             "event", retry_session=retry_session, ticket=ticket, on_paid=on_paid)
        if data["Result"] != SUCCESS:
            raise ApiError("event: chýba snímka zápasu")
        decoded, size = decode_with_size(data, "Ext")
        self._record_decoded("event", size)
        return decoded or {}, at
    def live(self) -> tuple[list, float]:
        # ako web: TimeStamp 0 = celý zoznam; server nečaká (long-polling sa neprejavil, každá odpoveď je úplná)
        data, at = self.call(LIVE, {"ActualEvents": True, "UseLongPolling": True, "TimeStamp": 0}, "live", LIVE_APP)
        sports = data.get("ReturnValue")
        if not isinstance(sports, list):
            raise ApiError("live: ReturnValue nie je zoznam")
        return sports, at

    def live_token(self) -> str:
        """Token LIVE session (AppType 0) – web ho posiela aj v SignalR odberoch detailu."""
        return self._token(LIVE_APP)

    def stats(self) -> dict:
        with self._lock:
            decoded = dict(self._decoded_bytes)
        out: dict[str, Any] = {"prematch": self.http.stats(), "decoded_bytes": decoded}
        if self.live_http is not self.http:
            out["live"] = self.live_http.stats()
        return out
