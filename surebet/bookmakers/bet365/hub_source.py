"""Pasívny browser zber: neoverené HTTP ceny oddelene od natívnych PM potvrdení."""
from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Callable, Mapping

from ...ingestion import wire
from ...ingestion.adapter import BatchBuilder, Item
from ...ingestion.contract import Batch, Coverage, Fixture, Health, Market, Selection, OPEN, SUSPENDED
from ...ingestion.store import OddsStore
from . import INFO
from .mapping import decimal_price, map_snapshot
from .zap import ZapStream, parse_records

PROTOCOL = "bet365-capture/1"
MAX_AGE = 30.0
CONTACT_TTL = 15.0
MAX_VIEWS = 32
MAX_FINISHED = 256
EXPORT_GRACE = 30.0       # uvoľnený zdroj ostane v /sources ešte túto dobu, aby si ho čitateľ stihol vyzdvihnúť
MAX_MARKETS = 12000
_SUFFIXES = ("observed", "prematch", "live")
_PM = re.compile(r"PM([0-9]+)-([0-9]+)\Z")
_PRIVATE = re.compile(r"(?:^|[;|])(?:authorization|cookie|set-cookie|sid|session|token|access_token)=", re.I)
_TYPES = frozenset(("start", "navigation", "contact", "gap", "stop", "blocked", "http", "socket_open", "socket_closed", "socket_error", "ws"))
_GAPS = ("Iba používateľom otvorené verejné pohľady; úplnosť webu nie je doložená.",
         "HTTP ceny nemajú doloženú čerstvosť a nejdú do arbitráže.",
         "Natívna cenová U správa PREMATCH zatiaľ v reálnom zázname chýba.",
         "Ochranné limity: 32 kontextov kariet, 64 súbežných socketov, 12000 trhov na kontext; prekročenie zneplatní zber.",
         "Rozšírenie: 1 milión znakov na správu, fronta 1000 správ/6 MiB, 128 HTTP požiadaviek, 50000 natívnych adries.",
         "Receiver: 512 správ v dávke, 2 milióny znakov na správu, 8 MiB na HTTP dávku; žiadne tiché orezanie.")


@dataclass
class _View:
    client: str
    tab: int
    generation: int
    fence: float
    contact: float
    attached: bool = True
    reason: str = "waiting_snapshot"
    observed: dict[str, Fixture] = field(default_factory=dict)
    templates: dict[str, Fixture] = field(default_factory=dict)
    streams: dict[str, ZapStream] = field(default_factory=dict)
    opened: set[str] = field(default_factory=set)
    live_raw: dict[tuple[str, str], tuple[Fixture, ...]] = field(default_factory=dict)
    pm: tuple[Fixture, ...] = ()
    live: tuple[Fixture, ...] = ()
    declared: dict[str, int] = field(default_factory=dict)
    known: set[str] = field(default_factory=set)
    invalidations: dict[str, int] = field(default_factory=dict)


def _merge(old: Fixture | None, new: Fixture) -> Fixture:
    if old is None:
        return new
    markets = {m.id: m for m in old.markets}
    markets.update((m.id, m) for m in new.markets)
    return replace(new, markets=tuple(markets.values()), home=new.home or old.home,
                   away=new.away or old.away, start=new.start if new.start is not None else old.start,
                   name=new.name or old.name, sport_raw=new.sport_raw or old.sport_raw,
                   sport=new.sport or old.sport, competition=new.competition or old.competition,
                   competition_id=new.competition_id or old.competition_id, live=new.live or old.live,
                   extra={**old.extra, **new.extra})


def _body(records) -> str:
    return "F|" + "".join(kind + ";" + ";".join(k + "=" + v for k, v in fields.items()) + ";|"
                          for kind, fields in records)


class HubSource:
    """Jeden lokálny zberač; ACK je sekvencia zachytenia, nie verzia kurzov stávkovky."""

    def __init__(self, clock: Callable[[], float] = time.time):
        self.clock = clock
        self.lock = threading.RLock()
        self.views: dict[tuple[str, int], _View] = {}
        self.clients: dict[str, tuple[str, int, str]] = {}
        self.retired: dict[str, set[str]] = {}
        self.builders: dict[str, BatchBuilder] = {}
        self.fences: dict[str, float] = {}
        # Ukončené zbery (client, karta, generácia) -> dôvod. Držia sa obmedzene, aby oneskorená správa
        # uvoľneného zberu neobnovila kontext, ale nepočítajú sa do limitu MAX_VIEWS.
        self.finished: dict[tuple[str, int], tuple[float, str]] = {}
        self.released: dict[str, str] = {}          # zdroj -> dôvod záverečnej prázdnej dávky
        self.forgotten: dict[str, float] = {}       # uvoľnený zdroj -> kedy ho smie /sources zabudnúť
        # Správy, ktoré sa nikam nedostali (socket bez socket_open, stará generácia, čas pred hranicou).
        # Bez počítadla vyzerá „0 zápasov PREMATCH“ rovnako ako zlý socket ID alebo zlá generácia karty.
        self.dropped: dict[str, int] = {}

    def _drop(self, reason: str) -> None:
        self.dropped[reason] = self.dropped.get(reason, 0) + 1

    def _invalidate(self, view: _View, reason: str, at: float) -> None:
        view.fence = max(view.fence, at)
        view.reason = reason
        view.invalidations[reason] = view.invalidations.get(reason, 0) + 1
        view.templates.clear()
        view.pm = view.live = ()
        for stream in view.streams.values():
            stream.invalidate(reason)

    def _invalidate_client(self, client: str, reason: str, at: float) -> None:
        self.fences[client] = max(self.fences.get(client, 0.0), at)
        for view in self.views.values():
            if view.client == client:
                self._invalidate(view, reason, at)

    @staticmethod
    def _prefix(view: _View) -> str:
        return "capture-" + hashlib.sha256(view.client.encode()).hexdigest()[:12] + "-" + str(view.tab)

    def _release(self, view: _View, reason: str, at: float) -> None:
        """Ukončený zber uvoľní kontext karty; export dostane záverečnú prázdnu dávku so zdravím `reason`."""
        self._invalidate(view, reason, at)
        self.views.pop((view.client, view.tab), None)
        self.finished.pop((view.client, view.tab), None)   # čerstvý záznam musí byť na konci, inak ho FIFO zmaže skôr
        self.finished[(view.client, view.tab)] = (at, reason)
        while len(self.finished) > MAX_FINISHED:       # oneskorené správy starých zberov nesmú rásť donekonečna
            self.finished.pop(next(iter(self.finished)))
        for suffix in _SUFFIXES:
            name = self._prefix(view) + ":" + suffix
            if name in self.builders:                  # zdroj, ktorý sa nikdy neexportoval, netreba uvoľňovať
                self.released[name] = reason

    def _flush_released(self) -> list[Batch]:
        batches, released = [], self.released
        self.released = {}
        for name, reason in released.items():
            # záverečná prázdna dávka: BatchBuilder vyhlási všetky skôr exportované fixtures za `removed`
            batches.append(self.builders.pop(name).build([], Health(False, reason, (reason,), CONTACT_TTL)))
            self.forgotten[name] = self.clock() + EXPORT_GRACE
        return batches

    def forget_released(self, now: float) -> list[str]:
        """Zdroje, ktoré už čitateľ mal šancu vyzdvihnúť; držať ich v /odds/v1/sources je len balast."""
        gone = []
        for name, at in list(self.forgotten.items()):
            if name in self.builders:            # karta sa medzitým znova rozbehla pod tým istým menom
                del self.forgotten[name]
            elif now >= at:
                del self.forgotten[name]
                gone.append(name)
        return gone

    def accept(self, payload: object) -> dict:
        if not isinstance(payload, dict) or payload.get("protocol") != PROTOCOL:
            raise ValueError("neplatný protokol zberu")
        client, instance, messages = payload.get("client"), payload.get("instance"), payload.get("messages")
        if not all(isinstance(x, str) and 0 < len(x) <= 100 for x in (client, instance)):
            raise ValueError("chýba identita zberača")
        if not isinstance(messages, list) or not 0 < len(messages) <= 512:
            raise ValueError("neplatná veľkosť dávky")
        now = self.clock()
        try:
            self._validate_messages(messages, now)
        except ValueError:
            with self.lock:
                self._invalidate_client(client, "malformed_capture", now)
            raise
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        with self.lock:
            if instance in self.retired.get(client, set()):
                raise ValueError("správa ukončenej inštancie zberača")
            previous = self.clients.get(client)
            if previous and previous[0] != instance:
                self.retired.setdefault(client, set()).add(previous[0])
                self._invalidate_client(client, "capture_restart", now)
                previous = None
            last = previous[1] if previous else 0
            if previous and messages[-1]["seq"] == last and digest == previous[2]:
                return {"ack": last, "instance": instance}
            seqs = [m["seq"] for m in messages]
            if seqs != list(range(seqs[0], seqs[0] + len(seqs))) or seqs[0] <= last:
                self._invalidate_client(client, "capture_out_of_order", now)
                raise ValueError("neporadová alebo konfliktná sekvencia zberu")
            if seqs[0] != last + 1:
                self._invalidate_client(client, "capture_sequence_gap", max(now, *(m["at"] for m in messages)))
            for message in messages:
                self._apply(client, message, now)
            self.clients[client] = (instance, seqs[-1], digest)
            return {"ack": seqs[-1], "instance": instance}

    def _apply(self, client: str, message: dict, now: float) -> None:
        key = (client, message["tab"])
        kind, at, generation = message["type"], message["at"], message["generation"]
        view = self.views.get(key)
        if kind in ("start", "navigation"):
            if kind == "navigation" and view and generation < view.generation:
                return
            done = self.finished.get(key)
            if done and at <= done[0]:
                return                                  # oneskorený štart uvoľneného zberu nesmie obnoviť kontext
            if view is None and len(self.views) >= MAX_VIEWS:
                self._invalidate_client(client, "capture_context_limit", now)
                raise ValueError("prekročený ochranný limit kontextov kariet")
            if view:
                self._invalidate(view, "navigation", at)
            fence = max(at, self.fences.get(client, 0.0), view.fence if view else (done[0] if done else 0.0))
            self.views[key] = _View(client, message["tab"], generation, fence, now)
            return
        if view is None or generation != view.generation:
            self._drop("unknown_view" if view is None else "stale_generation")
            return
        if not 0 <= now - view.contact < CONTACT_TTL:
            self._invalidate(view, "capture_silence", max(now, at))
        view.contact = now
        if kind == "contact":
            return
        if kind in ("stop", "blocked"):
            # Generácia už je overená vyššie, takže stop starej karty nemôže uvoľniť novší zber.
            self._release(view, kind, at)
            return
        if kind == "gap":
            self._invalidate(view, kind, at)
            return
        if not view.attached or at < view.fence or (at == view.fence and kind not in ("socket_open", "socket_closed", "socket_error")):
            self._drop("below_fence")
            return
        if kind == "socket_open":
            socket = message["socket"]
            if len(view.streams) >= 64 and socket not in view.streams:
                self._invalidate(view, "socket_limit", at)
                return
            view.streams[socket] = ZapStream()
            view.opened.add(socket)
        elif kind in ("socket_closed", "socket_error"):
            socket = message["socket"]
            view.opened.discard(socket)
            stream = view.streams.pop(socket, None)
            if stream is not None:
                stream.invalidate(kind)
            for scope in [k for k in view.live_raw if k[0] == socket]:
                for fixture in view.live_raw.pop(scope):
                    view.observed[fixture.id] = _merge(view.observed.get(fixture.id), fixture)
            view.reason = kind
            view.invalidations[kind] = view.invalidations.get(kind, 0) + 1
            self._rebuild(view)
        elif kind == "http":
            if message["request_at"] <= view.fence:
                self._drop("http_below_fence")
                return
            try:
                rows = parse_records(message["data"])
                fixtures = map_snapshot(message["data"], at, path=message["path"])
            except ValueError:
                self._invalidate(view, "invalid_native_http", at)
                return
            if message["path"].endswith("/competitions"):
                view.declared["catalogue_entries"] = len({d.get("ID") for k, d in rows if k == "MG" and d.get("ID")})
            if message["path"].endswith("/allsportsmenu"):
                view.declared["sport_menu_entries"] = len({d.get("ID") for k, d in rows if k == "CL" and d.get("ID")})
            view.known.update(d.get("OI") or d.get("FI") for k, d in rows if k == "PA" and d.get("BC") and d.get("N2") and (d.get("OI") or d.get("FI")))
            for fixture in fixtures:
                view.observed[fixture.id] = _merge(view.observed.get(fixture.id), fixture)
                view.templates[fixture.id] = _merge(view.templates.get(fixture.id), fixture)
            if sum(len(f.markets) for f in view.observed.values()) > MAX_MARKETS:
                self._invalidate(view, "market_limit", at)
                view.attached = False
            self._rebuild(view)
        elif kind == "ws":
            socket = message["socket"]
            if socket not in view.opened:
                self._drop("ws_unopened_socket")
                return
            stream = view.streams[socket]
            try:
                changed = stream.receive(message["data"], at)
                for topic in changed:
                    snapshot = stream.snapshots[topic]
                    if not _PM.fullmatch(topic) and topic != "__time":
                        mapped = map_snapshot(_body(snapshot.records), snapshot.confirmed_at, transport="ws")
                        timed = []
                        for fixture in mapped:
                            markets = []
                            for market in fixture.markets:
                                times = (snapshot.price_times.get(s.extra["native"].get("IT"), snapshot.loaded_at)
                                         for s in market.selections if s.price is not None)
                                markets.append(replace(market, confirmed_at=min(times, default=snapshot.loaded_at)))
                            timed.append(replace(fixture, markets=tuple(markets)))
                        view.live_raw[(socket, topic)] = tuple(timed)
            except ValueError:
                stream.invalidate("invalid_native_ws")
                view.reason = "invalid_native_ws"
                view.invalidations[view.reason] = view.invalidations.get(view.reason, 0) + 1
            self._rebuild(view)

    def _rebuild(self, view: _View) -> None:
        confirmed = {}
        live = {}
        for socket in view.opened:
            for topic, snapshot in view.streams[socket].snapshots.items():
                if not snapshot.usable:
                    continue
                match = _PM.fullmatch(topic)
                if match:
                    for kind, raw in snapshot.records:
                        if (kind == "PA" and raw.get("ID") == match[2] and raw.get("FI") == match[1]
                                and raw.get("IT") in snapshot.record_times):
                            at = snapshot.record_times[raw["IT"]]
                            pair = (match[1], match[2])
                            previous = confirmed.get(pair)
                            if at > view.fence and (previous is None or at > previous[0]):
                                confirmed[pair] = (at, snapshot.price_times.get(raw["IT"], snapshot.loaded_at), raw)
                if topic.startswith(("InPlay", "OVInPlay", "6V")):
                    for fixture in view.live_raw.get((socket, topic), ()):
                        if fixture.live:
                            live[fixture.id] = _merge(live.get(fixture.id), fixture)
        pm = {}
        used = set()
        for fixture in view.templates.values():
            if fixture.live or (fixture.start is not None and fixture.start <= self.clock()):
                continue
            markets = []
            for market in fixture.markets:
                selections, times = [], []
                for selection in market.selections:
                    pair = (selection.extra.get("native", {}).get("FI") or fixture.id, selection.id)
                    state = confirmed.get(pair)
                    if (state is None or state[2].get("SU") not in ("0", "1")
                            or not 0 <= self.clock() - state[1] <= MAX_AGE):
                        continue
                    _, at, raw = state
                    selections.append(replace(selection, price=decimal_price(raw),
                                              status=OPEN if raw["SU"] == "0" else SUSPENDED,
                                              extra={**selection.extra, "context_native": selection.extra.get("native", {}),
                                                     "native": raw, "confirmation": "PM"}))
                    times.append(at)
                    used.add(pair)
                if selections:
                    confirmed_at = min(times)
                    max_age = min(MAX_AGE, fixture.start - confirmed_at) if fixture.start is not None else MAX_AGE
                    if max_age <= 0:
                        continue
                    markets.append(replace(market, selections=tuple(selections), confirmed_at=confirmed_at,
                                           observed_at=confirmed_at, max_age=max_age, transport="ws"))
            if markets:
                pm[fixture.id] = replace(fixture, markets=tuple(markets), confirmed_at=max(m.confirmed_at for m in markets),
                                         max_age=MAX_AGE, complete=False)
        for (fid, sid), (_, at, raw) in confirmed.items():
            if (fid, sid) in used:
                continue
            market = Market(raw["IT"], "", (Selection(sid, raw.get("NA", ""), decimal_price(raw),
                            status=SUSPENDED if raw.get("SU") == "1" else OPEN, extra={"native": raw}),),
                            note="PM neobsahuje identitu a význam nadradeného trhu; chýba zodpovedajúci detail.",
                            transport="ws", observed_at=at, confirmed_at=at, max_age=MAX_AGE)
            orphan = Fixture(fid, "", "", at, MAX_AGE, markets=(market,), complete=False)
            existing = pm.get(fid)
            pm[fid] = replace(existing, markets=existing.markets + (market,)) if existing else orphan
        view.pm, view.live = tuple(pm.values()), tuple(live.values())
        if confirmed or live:
            view.reason = "connected"

    def collect(self) -> list[Batch]:
        with self.lock:
            now, batches = self.clock(), []
            batches.extend(self._flush_released())
            for view in self.views.values():
                if (any(f.start is not None and f.start <= now for f in view.pm)
                        or any(m.semantics is not None and now - (m.confirmed_at or f.confirmed_at) > MAX_AGE
                               for f in view.pm for m in f.markets)):
                    self._rebuild(view)
                prefix = self._prefix(view)
                contact = view.attached and 0 <= now - view.contact < CONTACT_TTL
                if not contact and view.attached and view.reason != "capture_silence":
                    self._invalidate(view, "capture_silence", now)
                coverage = Coverage(declared={**view.declared, **({"fixtures": len(view.known)} if view.known else {})},
                                    pending={"without_native_pm": len(set(view.observed) - {f.id for f in view.pm})},
                                    complete=None, gaps=_GAPS)
                raw = dict(view.observed)
                for fixtures in view.live_raw.values():
                    for fixture in fixtures:
                        raw[fixture.id] = _merge(raw.get(fixture.id), fixture)
                for suffix, fixtures, allowed in (("observed", tuple(raw.values()), False),
                                                   ("prematch", view.pm, contact), ("live", view.live, contact)):
                    name = prefix + ":" + suffix
                    fresh = any(0 <= now - (m.confirmed_at or f.confirmed_at) <= min(MAX_AGE, m.max_age or f.max_age)
                                for f in fixtures for m in f.markets)
                    usable = allowed and fresh
                    if suffix == "observed":
                        reason = "unconfirmed_http"
                    elif usable:
                        reason = "connected"
                    elif view.reason not in ("connected", "capture_silence"):
                        # waiting_snapshot, blocked, stop, gap, navigation a pod. sú príčina zberača,
                        # nesmú sa maskovať ako ticho ani ako expirácia
                        reason = view.reason
                    elif not contact:
                        reason = "capture_silence"
                    else:
                        reason = "expired"
                    builder = self.builders.get(name)
                    if builder is None:
                        builder = self.builders[name] = BatchBuilder(INFO.bookmaker, name, self.clock)
                    batches.append(builder.build([Item.of(f) for f in fixtures],
                                   Health(usable, reason, () if usable else (reason,),
                                          view.contact + CONTACT_TTL - now if usable else CONTACT_TTL), coverage))
            return batches

    def resync(self, source: str | None = None) -> None:
        with self.lock:
            for name, builder in self.builders.items():
                if source is None or source == name:
                    builder.reset()

    def status(self) -> dict:
        with self.lock:
            now = self.clock()
            return {"bookmaker": INFO.bookmaker, "protocol": PROTOCOL,
                    "views": [{"tab": v.tab, "generation": v.generation, "attached": v.attached,
                               "state": v.reason, "contact_age": max(0, now - v.contact),
                               "http_fixtures": len(v.observed), "pm_fixtures": len(v.pm),
                               "live_fixtures": len(v.live), "declared": v.declared,
                               "invalidations": dict(v.invalidations)} for v in self.views.values()],
                    # ukončené zbery už nedržia kontext karty; ostávajú len ako dôkaz v /status
                    "finished": [{"tab": tab, "state": reason, "age": max(0, now - at)}
                                 for (_, tab), (at, reason) in self.finished.items()],
                    "gaps": list(_GAPS), "dropped": dict(self.dropped)}

    @staticmethod
    def _validate_messages(messages: list, now: float) -> None:
        for message in messages:
            if (not isinstance(message, dict) or not isinstance(message.get("type"), str)
                    or message["type"] not in _TYPES):
                raise ValueError("neznámy typ správy")
            for key in ("seq", "tab", "generation"):
                if type(message.get(key)) is not int or message[key] < (1 if key == "seq" else 0):
                    raise ValueError("neplatná identita alebo sekvencia správy")
            at = message.get("at")
            if type(at) not in (int, float) or not math.isfinite(at) or not 0 < at <= now + 5:
                raise ValueError("neplatný čas zachytenia alebo odchýlka hodín")
            if message["type"] in ("http", "ws"):
                data = message.get("data")
                if (not isinstance(data, str) or len(data) > 2_000_000 or _PRIVATE.search(data)
                        or re.search(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.", data)):
                    raise ValueError("neplatný alebo citlivý obsah správy")
                if message["type"] == "ws" and any(
                        frame[1:].split("\x01", 1)[0].startswith(("S_", "A_")) for frame in data.split("\x08")):
                    raise ValueError("neverejný WS kanál")
            if message["type"] in ("socket_open", "socket_closed", "socket_error", "ws"):
                if not isinstance(message.get("socket"), str) or not 0 < len(message["socket"]) <= 100:
                    raise ValueError("chýba identita fyzického socketu")
            if message["type"] == "http":
                path, started = message.get("path"), message.get("request_at")
                if (not isinstance(path, str) or len(path) > 250 or "?" in path or "contentapi/" not in path
                        or not path.startswith("/") or type(started) not in (int, float)
                        or not math.isfinite(started) or not 0 < started <= at):
                    raise ValueError("neplatná verejná odpoveď alebo čas začiatku požiadavky")


class HubExport:
    """Lokálny OddsStore obsluhuje štandardný /odds/v1 bez vlastného drôteného protokolu."""

    def __init__(self, source: HubSource, clock: Callable[[], float] = time.time):
        self.source, self.clock = source, clock
        self.store = OddsStore(clock=clock)
        self.lock = threading.Lock()
        self.at = -math.inf
        # Zdieľaný so server._vector_slots; pump aj send používajú tento istý zámok.
        self.vector_slots = {}

    def pump(self, *, force: bool = False) -> None:
        with self.lock:
            now = self.clock()
            if not force and 0 <= now - self.at < 1:
                return
            self.at = now
            lost = []
            for batch in self.source.collect():
                applied = self.store.apply(batch)
                if applied.resync:
                    lost.append(batch.source)
                if not batch.health.usable:
                    # Stop/block/expirácia ruší basis už pred grace; oneskorený send ho neobnoví.
                    self._clear_vector_slots(batch.source)
            for name in lost:
                self.source.resync(name)
                self._clear_vector_slots(name)
            if lost:
                for batch in self.source.collect():
                    self.store.apply(batch)
            with self.source.lock:                  # kontext je uvoľnený, zdroj nesmie strašiť v /odds/v1/sources
                gone = self.source.forget_released(now)
            for name in gone:
                self.store.drop_source(INFO.bookmaker, name)
                self._clear_vector_slots(name)

    def _clear_vector_slots(self, name: str) -> None:
        """Volá sa s držaným `self.lock`; oneskorený send si basis už neuloží."""
        for key in tuple(self.vector_slots):
            if key[1:] == (INFO.bookmaker, name):
                self.vector_slots.pop(key, None)

    def respond(self, path: str, query: Mapping[str, str]) -> tuple[int, object]:
        """Celý dokument v pamäti – pre volajúceho, ktorý nie je HTTP handler (testy, nástroje)."""
        self.pump()
        return wire.respond(self.store, path, dict(query))

    def respond_http(self, handler, path: str, query: Mapping[str, str],
                     extra_headers: Mapping[str, str] | None = None) -> int:
        """Prúdová odpoveď /odds/v1 priamo do HTTP odpovede; dávku so zápasmi nikdy nematerializuje."""
        self.pump()
        return wire.respond_http(handler, self.store, path, dict(query), extra_headers,
                                 vector_slots=self.vector_slots, vector_lock=self.lock,
                                 vector_store=self.store)
