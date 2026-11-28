"""LIVE Fortuna: synchronizácia WebSocket (SockJS/STOMP) + REST snímky.

``LiveSync`` je čistý stavový automat (lock, žiadne I/O): prijíma správy z topicov ``/topic/offer/sk/fixtures``,
``/topic/offer/sk/market.{fixtureId}`` a ``/topic/offer/v2/sk/miniscoreboard``, mieša ich s REST snímkami
trhov a vydáva iba trhy bezpečné na použitie (``views()``).
``FortunaLive`` je runtime: WS vlákno (jediné píše do socketu) + REST vlákno (objavovanie LIVE zápasov
a snímky trhov). ``clock``, ``sleep``, ``ws_factory`` aj ``http`` sú injektovateľné – testy bežia offline.

Prečo konzervatívne: broker nemá poradové číslo na trh, takže sa nedá zistiť, či símka REST je novšia
než posledná WS správa. Preto:
- trh je identifikovaný ``market.id``; MARKET UPDATE = celá nová verzia trhu, DELETE = zrušenie (tombstone),
- pri zlúčení so snímkou vyhráva WS verzia, ak prišla v okne ``[t_req - margin, t_resp + margin]``;
  ak sa obsah líši od snímky, trh je AMBIGUOUS a do ``views()`` sa nepustí, kým nepríde WS správa
až po okne alebo ďalšia snímka nepotvrdí zhodu (zmazania nejednoznačnosť nepotrebujú),
- zápas je použiteľný len ak: session beží, je synchronizovaný v TEJTO session, kind LIVE, status ACTIVE,
  ``hasMarkets is not False``, nie je zmazaný a spojenie nie je vypršané (STALE),
- po výpadku session sa všetko resubskribuje (``wanted_topics``) a každý zápas potrebuje Čerstvú snímku.

Súbežnosť: snímky robí jeden obmedzený pool vlákien (``snapshot_workers``), plánovač (REST vlákno) drží
súbežnosť aj deduplikáciu (``snapshot_started`` -> ``snapshot_due`` rozbehnutú snímku preskočí). Poradie
snímok: prvá synchronizácia (prioritné športy, potom čas SUBSCRIBE), následne obnova od najstaršej.
Pod stropom ``max_fixtures`` platí stabilný výber odberov: už odoberané topicy zostávajú (žiadny churn),
voľné miesta sa dopĺňajú podľa ``priority_sports``, času štartu zápasu a id.
Metriky v ``status()['metrics']`` používajú kĺzavé okná s pevnou pamäťou (pamäť nerastie s počtom správ).
"""
from __future__ import annotations

import json
import logging
import math
import random
import threading
import time
from collections import Counter, deque
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Iterable, Sequence

from ..ingestion.transport import stomp
from ..ingestion.transport.http import Result
from .api import FortunaHTTP
from .model import Fixture, Market, Outcome, REST, Tournament, WS
from .parse import Issues, parse_fixture, parse_market, parse_markets, parse_sport, parse_tournament

try:                                       # websocket-client je voliteľný (injektovaný ws_factory ho nepotrebuje)
    import websocket as _websocket
    _RECV_TIMEOUTS: tuple = (TimeoutError, _websocket.WebSocketTimeoutException)
except ImportError:                        # pragma: no cover
    _websocket = None
    _RECV_TIMEOUTS = (TimeoutError,)

log = logging.getLogger(__name__)

TOPIC_FIXTURES = "/topic/offer/sk/fixtures"
TOPIC_MINISCOREBOARD = "/topic/offer/v2/sk/miniscoreboard"
PREFIX_MARKET = "/topic/offer/sk/market."
PREFIX_SCOREBOARD = "/topic/offer/v2/sk/scoreboard."
GLOBAL_TOPICS = (TOPIC_FIXTURES, TOPIC_MINISCOREBOARD)
ACTIVE = "ACTIVE"
LIVE = "LIVE"
METRIC_KINDS = ("market_update", "market_delete", "fixture_update", "fixture_delete")


def percentile(values: Sequence[float], q: float) -> float | None:
    """Percentil (0–100) z malého vzorku; lineárna interpolácia, bez závislostí."""
    data = sorted(float(v) for v in values)
    if not data:
        return None
    if len(data) == 1:
        return data[0]
    pos = (len(data) - 1) * (float(q) / 100.0)
    low = int(math.floor(pos))
    high = min(low + 1, len(data) - 1)
    return data[low] + (data[high] - data[low]) * (pos - low)


def latency_stats(values: Sequence[float]) -> dict:
    """Súhrn latencií v ms: {"n", "p50", "p95", "max"} (JSON-serializovateľné)."""
    data = [float(v) for v in values]
    if not data:
        return {"n": 0, "p50": None, "p95": None, "max": None}
    p50, p95 = percentile(data, 50.0), percentile(data, 95.0)
    return {"n": len(data), "p50": None if p50 is None else round(p50, 3),
            "p95": None if p95 is None else round(p95, 3), "max": round(max(data), 3)}


class _Window:
    """Kĺzavé okno hodnôt: staré sa zahadzujú podľa veku aj počtu (pamäť je vždy obmedzená)."""

    def __init__(self, window: float = 300.0, maxlen: int = 512):
        self.window = float(window)
        self.maxlen = int(maxlen)
        self._items: deque = deque()

    def add(self, t: float, value: float) -> None:
        self._items.append((float(t), float(value)))
        self._prune(t)

    def _prune(self, now: float) -> None:
        cut = now - self.window
        while self._items and self._items[0][0] < cut:
            self._items.popleft()
        while len(self._items) > self.maxlen:
            self._items.popleft()

    def stats(self, now: float) -> dict:
        self._prune(now)
        return latency_stats([value for _t, value in self._items])


class _MsgRate:
    """Počty správ za poslednú minútu po druhoch (buckety po sekunde = O(1) pamäte na sekundu)."""

    def __init__(self, window: float = 60.0):
        self.window = float(window)
        self._buckets: dict[int, Counter] = {}

    def add(self, kind: str, t: float) -> None:
        self._buckets.setdefault(int(t), Counter())[kind] += 1
        self._prune(t)

    def _cut(self, t: float) -> int:
        return int(t) - int(self.window)

    def _prune(self, t: float) -> None:
        cut = self._cut(t)
        for key in [key for key in self._buckets if key < cut]:
            del self._buckets[key]

    def counts(self, t: float) -> dict[str, int]:
        self._prune(t)
        cut = self._cut(t)
        out: Counter = Counter()
        for key, bucket in self._buckets.items():
            if key >= cut:
                out.update(bucket)
        return dict(out)


@dataclass(frozen=True)
class LiveView:
    """Použiteľný LIVE zápas: trhy už bez nejednoznačných (vhodné na normalizáciu)."""

    fixture: Fixture
    league: str | None
    markets: tuple[Market, ...]
    confirmed_at: float              # čas posledného prijatého rámu = kedy bolo spojenie overené (údaj 'updated')
    score: str | None                # 'home-away' z miniscoreboardu / scoreboardu
    clock: str | None                # gameTime z overview


@dataclass
class _Fx:
    """Vnútorný stav jedného zápasu (mení sa len pod zámkom LiveSync)."""

    fixture: Fixture
    league: str | None = None
    from_discovery: bool = False     # prišiel z REST objavovania (complete=True ho smie odstrániť)
    deleted: bool = False
    subscribed: bool = False         # SUBSCRIBE na market.{id} odoslaný v tejto session
    subscribed_at: float = 0.0
    synced_session: int | None = None  # číslo session, v ktorej bola prijatá snímka
    synced_at: float = 0.0
    detail_result: str = "unconfirmed"
    window_until: float = 0.0        # t_resp + margin poslednej snímky (okno spoľahlivosti)
    markets: dict[str, Market] = field(default_factory=dict)
    last_ws: dict[str, float] = field(default_factory=dict)
    tombstones: dict[str, float] = field(default_factory=dict)
    ambiguous: dict[str, float] = field(default_factory=dict)   # market id -> čas, od ktorého je zas potvrdený
    score: str | None = None
    game_time: str | None = None
    snapshot_error: str | None = None
    snapshot_fail_at: float = 0.0
    snapshot_fail_count: int = 0
    in_flight: tuple[float, object] | None = None  # čas a vlastník rezervácie


class LiveSync:
    """Stav LIVE ponuky: WS správy + REST snímky -> použiteľné trhy. Thread-safe, bez I/O."""

    def __init__(self, clock: Callable[[], float] = time.time, stale_after: float = 25.0,
                 margin: float = 1.0, reconcile_sec: float = 90.0, sports: tuple[str, ...] = (),
                 priority_sports: tuple[str, ...] = ()):
        self.clock = clock
        self.stale_after = float(stale_after)
        self.margin = float(margin)
        self.reconcile_sec = float(reconcile_sec)
        self.sports = tuple(sports)
        self.priority_sports = tuple(priority_sports)   # Fortuna sport id (ufo:sprt:..) s prednosťou
        self.retry_sec = 5.0                    # základ odkladu po zlyhanej snímke (rastie s počtom zlyhaní)
        self.inflight_timeout = 60.0            # po tomto čase sa nedokončená snímka uvoľní (mŕtve vlákno)
        self.metric_window = 300.0              # okno latencií (s); počet vzoriek je vždy stropovaný
        self.rate_window = 60.0                 # okno počtov správ (s)
        self._lock = threading.RLock()
        self._fx: dict[str, _Fx] = {}
        self._tournaments: dict[str, str] = {}
        self._session_id: str | None = None
        self._session_no = 0                    # poradie session (synced_session sa porovnáva s ním)
        self._sessions = 0
        self._last_frame_at = 0.0
        self._phase = "init"                    # init / active / ended
        self._end_reason: str | None = None
        self._msgs: Counter = Counter()
        self._skip: Counter = Counter()
        self._reconcile: Counter = Counter()
        self._snapshots_ok = 0
        self._snapshots_failed = 0
        self._last_snapshot_error: str | None = None
        self._issues = Issues()
        self._discovery_runs = 0
        self._discovery_removed = 0
        self._snapshot_latency = _Window(self.metric_window, 512)
        self._first_usable = _Window(self.metric_window * 2, 512)
        self._rates = _MsgRate(self.rate_window)
        self._session_starts: deque = deque(maxlen=1024)   # začiatky session za poslednú hodinu
        self._session_started_at = 0.0
        self._last_session_duration: float | None = None

    # ------------------------------------------------------------------ session
    def on_session_start(self, session_id: str, t: float) -> None:
        """Nové spojenie: všetky zápasy potrebujú čerstvú snímku, WS knihy sa čistia."""
        with self._lock:
            if self._phase == "active" and self._session_started_at:
                self._last_session_duration = t - self._session_started_at
            self._session_started_at = t
            self._session_starts.append(t)
            self._reconnects_per_hour(t)      # zahodí session staršie ako hodinu
            self._session_id = str(session_id)
            self._session_no += 1
            self._sessions += 1
            self._phase = "active"
            self._end_reason = None
            self._last_frame_at = t
            for fx in self._fx.values():
                fx.subscribed = False
                fx.subscribed_at = 0.0
                fx.synced_session = None
                fx.synced_at = 0.0
                fx.detail_result = "unconfirmed"
                fx.window_until = 0.0
                fx.last_ws.clear()
                fx.tombstones.clear()
                fx.ambiguous.clear()
                fx.snapshot_error = None
                fx.snapshot_fail_at = 0.0
                fx.snapshot_fail_count = 0
                fx.in_flight = None

    def on_session_end(self, t: float, reason: str) -> None:
        """Spojenie skončilo: nič nie je použiteľné (surové dáta zostávajú pre raw())."""
        with self._lock:
            if self._session_started_at:
                self._last_session_duration = t - self._session_started_at
            self._session_started_at = 0.0
            self._phase = "ended"
            self._end_reason = str(reason)
            for fx in self._fx.values():
                fx.subscribed = False
                fx.subscribed_at = 0.0
                fx.synced_session = None
                fx.synced_at = 0.0
                fx.detail_result = "unconfirmed"
                fx.window_until = 0.0
                fx.last_ws.clear()
                fx.tombstones.clear()
                fx.ambiguous.clear()
                fx.in_flight = None

    def on_frame(self, t: float) -> None:
        """Prijetie akéhokoľvek rámu = dôkaz života spojenia."""
        with self._lock:
            self._last_frame_at = t

    def on_subscribed(self, fixture_id: str, t: float) -> None:
        """SUBSCRIBE na market.{fixture_id} bol odoslaný v aktuálnej session (subscribe -> buffer -> snímka)."""
        with self._lock:
            if self._phase != "active":
                self._skip["subscribe_without_session"] += 1
                return
            fx = self._fx.get(fixture_id)
            if fx is None or fx.deleted:
                self._skip["subscribe_unknown_fixture"] += 1
                return
            if not fx.subscribed:
                fx.subscribed = True
                fx.subscribed_at = t

    # ------------------------------------------------------------------ správy z WS
    def on_message(self, destination: str, body: Any, t: float) -> None:
        """Jedna STOMP MESSAGE správa (telo už ako JSON objekt)."""
        with self._lock:
            if not isinstance(destination, str) or not destination:
                self._skip["missing_destination"] += 1
                return
            if destination == TOPIC_FIXTURES:
                self._fixture_message(body, t)
            elif destination.startswith(PREFIX_MARKET):
                self._market_message(destination[len(PREFIX_MARKET):], body, t)
            elif destination == TOPIC_MINISCOREBOARD:
                self._score_message(body, t, topic="miniscoreboard")
            elif destination.startswith(PREFIX_SCOREBOARD):
                self._score_message(body, t, topic="scoreboard",
                                    fixture_id=destination[len(PREFIX_SCOREBOARD):])
            elif "/overview-markets" in destination:
                # DELETE na overview topici NEznamená zatvorený trh -> stav trhov sa odtiaľto nemíňa
                self._note("overview_markets", t)
            else:
                self._note("other_topic", t)

    def _note(self, kind: str, t: float) -> None:
        """Počítadlo správ celkovo aj za poslednú minútu (kĺzavé okno s pevnou pamäťou)."""
        self._msgs[kind] += 1
        self._rates.add(kind, t)

    def _fixture_message(self, body: Any, t: float) -> None:
        if not isinstance(body, dict):
            self._skip["invalid_body"] += 1
            self._issues.note("správa fixtures bez objektu", body)
            return
        operation = body.get("operation")
        fid = body.get("id")
        if not isinstance(fid, str) or not fid:
            self._skip["fixture_without_id"] += 1
            return
        if operation == "DELETE":
            self._note("fixture_delete", t)
            fx = self._fx.get(fid)
            if fx is None:
                self._skip["fixture_delete_unknown"] += 1
                return
            fx.deleted = True
            fx.markets.clear()
            fx.last_ws.clear()
            fx.tombstones.clear()
            fx.ambiguous.clear()
            fx.synced_session = None
            fx.detail_result = "unconfirmed"
            fx.subscribed = False
            fx.window_until = 0.0
            fx.in_flight = None
            return
        if operation not in ("UPDATE", "CREATE"):
            self._skip["fixture_unknown_operation"] += 1
            return
        self._note("fixture_update", t)
        data = body.get("data")
        if not isinstance(data, dict):
            self._skip["invalid_body"] += 1
            return
        if data.get("id") not in (None, fid):
            self._skip["fixture_id_mismatch"] += 1
            return
        new = parse_fixture(data, WS, t, self._issues)
        if new is None:
            return
        if new.kind != LIVE:
            self._skip["prematch_fixture"] += 1
            return
        if self.sports and new.sport_id not in self.sports:
            self._skip["other_sport_fixture"] += 1
            return
        fx = self._fx.get(fid)
        if fx is None:
            self._fx[fid] = _Fx(fixture=new, league=self._tournaments.get(new.tournament_id))
            return                                   # nový zápas: runtime pošle SUBSCRIBE a snímku
        was_ok = not fx.deleted and self._flags_ok(fx.fixture)
        fx.deleted = False
        fx.fixture = new
        fx.league = self._tournaments.get(new.tournament_id)
        if not was_ok and self._flags_ok(new):
            # zápas je opäť dostupný -> stará snímka sa nesmie použiť
            fx.synced_session = None
            fx.detail_result = "unconfirmed"
            fx.window_until = 0.0

    def _market_message(self, fixture_id: str, body: Any, t: float) -> None:
        if not isinstance(body, dict):
            self._skip["invalid_body"] += 1
            return
        fx = self._fx.get(fixture_id)
        if fx is None or fx.deleted:
            self._skip["market_unknown_fixture"] += 1
            return
        operation = body.get("operation")
        if operation == "DELETE":
            self._note("market_delete", t)
            mid = body.get("id")
            if not isinstance(mid, str) or not mid:
                data = body.get("data")
                mid = data.get("id") if isinstance(data, dict) else None
            if not isinstance(mid, str) or not mid:
                self._skip["market_without_id"] += 1
                return
            fx.markets.pop(mid, None)
            fx.tombstones[mid] = t
            fx.last_ws[mid] = t
            fx.ambiguous.pop(mid, None)              # zmazanie nejednoznačnosť nepotrebuje
            return
        if operation not in ("UPDATE", "CREATE"):
            self._skip["market_unknown_operation"] += 1
            return
        self._note("market_update", t)
        data = body.get("data")
        if not isinstance(data, dict):
            self._skip["invalid_body"] += 1
            return
        if data.get("id") not in (None, body.get("id")):
            self._skip["market_id_mismatch"] += 1
            return
        dfid = data.get("fixtureId")
        if isinstance(dfid, str) and dfid != fixture_id:
            self._skip["market_fixture_mismatch"] += 1
            self._issues.note("trh patrí inému zápasu", f"{dfid} != {fixture_id}")
            return
        market = parse_market(data, WS, "ws-market", t, self._issues, fixture_id=fixture_id)
        if market is None:
            return
        self._apply_market(fx, market, t)

    def _apply_market(self, fx: _Fx, market: Market, t: float) -> None:
        confirm_at = fx.ambiguous.get(market.id)
        if confirm_at is not None and t >= confirm_at:
            fx.ambiguous.pop(market.id, None)        # správa po okne snímky potvrdzuje živý stav
        elif t < fx.window_until:
            current = fx.markets.get(market.id)
            if current is not None and current.content_key() != market.content_key():
                # prišlo to pred koncom okna snímky a líši sa to -> nevieme, ktorá verzia je novšia
                fx.ambiguous[market.id] = fx.window_until
        fx.markets[market.id] = market
        fx.last_ws[market.id] = t
        fx.tombstones.pop(market.id, None)

    def _score_message(self, body: Any, t: float, topic: str, fixture_id: str | None = None) -> None:
        if not isinstance(body, dict):
            self._skip["invalid_body"] += 1
            return
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        fid = fixture_id or data.get("fixtureId") or body.get("id")
        if not isinstance(fid, str) or not fid:
            self._skip["score_without_fixture"] += 1
            return
        self._note(topic, t)
        fx = self._fx.get(fid)
        if fx is None:
            self._skip["score_unknown_fixture"] += 1
            return
        home, away = _score_pair(data)
        if home is not None and away is not None:
            fx.score = f"{home}-{away}"
        game_time = _game_time(data)
        if game_time is not None:
            fx.game_time = game_time

    # ------------------------------------------------------------------ snímky
    def apply_snapshot(self, fixture_id: str, body: Any, t_req: float, t_resp: float,
                       *, reservation: object | None = None) -> None:
        """REST snímka trhov (subscribe -> buffer -> snímka) zlúčená s tým, čo prišlo cez WS."""
        with self._lock:
            fx = self._fx.get(fixture_id)
            if fx is None or fx.deleted:
                self._skip["snapshot_unknown_fixture"] += 1
                return
            if self._phase != "active" or not fx.subscribed:
                self._skip["snapshot_before_subscribe"] += 1
                return
            if reservation is not None and (fx.in_flight is None or fx.in_flight[1] is not reservation):
                self._skip["snapshot_superseded"] += 1
                return
            if isinstance(body, list):
                items: Any = body
            elif isinstance(body, dict):
                items = body.get(fixture_id)
            else:
                items = None
            if not isinstance(items, list):
                self._skip["snapshot_invalid_body"] += 1
                self.snapshot_failed(fixture_id, t_resp, "invalid_body")
                return
            markets, issues = parse_markets(items, REST, "detail", t_resp, fixture_id)
            self._issues.merge(issues)
            snap = {m.id: m for m in markets}
            first = fx.synced_session != self._session_no
            window_until = t_resp + self.margin
            window_from = t_req - self.margin
            diffs: Counter = Counter()
            for mid in set(snap) | set(fx.markets) | set(fx.tombstones):
                ws_at = fx.last_ws.get(mid)
                if mid in fx.tombstones and ws_at is not None and ws_at >= window_from:
                    continue                          # zmazanie z WS je novšie, nejednoznačnosť netreba
                if ws_at is not None and ws_at >= window_from:
                    current = fx.markets.get(mid)
                    fresh = snap.get(mid)
                    if fresh is None:
                        fx.ambiguous.pop(mid, None)   # snímka trh neobsahuje -> platí WS verzia
                    elif current is not None and current.content_key() != fresh.content_key():
                        fx.ambiguous[mid] = window_until
                    else:
                        fx.ambiguous.pop(mid, None)
                    continue
                # mimo okna -> snímka je autoritatívna
                fx.last_ws.pop(mid, None)
                fx.tombstones.pop(mid, None)
                fx.ambiguous.pop(mid, None)
                fresh = snap.get(mid)
                current = fx.markets.get(mid)
                if fresh is None:
                    if current is not None:
                        del fx.markets[mid]
                        diffs["removed"] += 1
                else:
                    if current is None:
                        diffs["added"] += 1
                    elif current.content_key() != fresh.content_key():
                        diffs["changed"] += 1
                    fx.markets[mid] = fresh
            if not first:
                self._reconcile["runs"] += 1
                self._reconcile.update(diffs)        # zmeškané WS správy = rozdiely proti snímke
            fx.synced_session = self._session_no
            fx.synced_at = t_resp
            fx.detail_result = "nonempty" if items else "empty"
            fx.window_until = window_until
            fx.snapshot_error = None
            fx.snapshot_fail_count = 0
            fx.in_flight = None
            self._snapshots_ok += 1
            self._snapshot_latency.add(t_resp, max(0.0, (t_resp - t_req) * 1000.0))
            if first and fx.subscribed_at:
                self._first_usable.add(t_resp, max(0.0, (t_resp - fx.subscribed_at) * 1000.0))

    def snapshot_failed(self, fixture_id: str, t: float, error: str, *, reservation: object | None = None) -> None:
        with self._lock:
            fx = self._fx.get(fixture_id)
            if reservation is not None and (fx is None or fx.in_flight is None or fx.in_flight[1] is not reservation):
                self._skip["snapshot_superseded"] += 1
                return
            self._snapshots_failed += 1
            self._last_snapshot_error = f"{fixture_id}: {error}"
            if fx is None:
                return
            fx.snapshot_error = str(error)
            fx.detail_result = "failed"
            fx.snapshot_fail_at = t
            fx.snapshot_fail_count += 1
            fx.in_flight = None

    def snapshot_started(self, fixture_id: str, t: float) -> object | None:
        """Rezervácia platí iba do zániku session, zápasu alebo vypršania snímky."""
        with self._lock:
            fx = self._fx.get(fixture_id)
            if fx is None or fx.deleted or not fx.subscribed or self._phase != "active":
                self._skip["snapshot_start_unavailable"] += 1
                return None
            if self._inflight(fx, t):
                self._skip["snapshot_start_duplicate"] += 1
                return None
            reservation = object()
            fx.in_flight = (t, reservation)
            return reservation

    def snapshots_in_flight(self, now: float | None = None) -> int:
        """Počet rozbehnutých (rezervovaných) snímok."""
        with self._lock:
            now = self.clock() if now is None else now
            return sum(1 for fx in self._fx.values() if self._inflight(fx, now))

    def _inflight(self, fx: _Fx, now: float) -> bool:
        """Drží zápas rezervovanú snímku? Po ``inflight_timeout`` sa rezervácia uvoľní (mŕtve vlákno)."""
        if fx.in_flight is None:
            return False
        if now - fx.in_flight[0] <= self.inflight_timeout:
            return True
        fx.in_flight = None
        self._skip["snapshot_inflight_timeout"] += 1
        return False

    def snapshot_due(self, now: float) -> list[str]:
        """Zápasy, ktoré potrebujú snímku: prvé (prioritné športy, potom čas SUBSCRIBE), potom obnova
        od najstaršej snímky. Rozbehnuté snímky sa preskakujú (žiadne duplicitné požiadavky)."""
        with self._lock:
            if self._phase != "active" or self._stale(now):
                return []                     # bez živého spojenia nemá snímka zmysel
            initial: list[tuple[tuple[int, float], str]] = []
            reconcile: list[tuple[float, str]] = []
            for fid, fx in self._fx.items():
                if fx.deleted or not fx.subscribed or self._inflight(fx, now):
                    continue
                if fx.synced_session != self._session_no:
                    if fx.snapshot_fail_at and now - fx.snapshot_fail_at < self._retry_delay(fx):
                        continue
                    initial.append(((0 if fx.fixture.sport_id in self.priority_sports else 1,
                                     fx.subscribed_at), fid))
                elif now - fx.synced_at >= self.reconcile_sec:
                    reconcile.append((fx.synced_at, fid))
            initial.sort()
            reconcile.sort()
            return [fid for _, fid in initial] + [fid for _, fid in reconcile]

    def first_sync_done(self, fixture_ids: Iterable[str], now: float | None = None) -> bool:
        """Prvá synchronizácia (--live-once): objav prebehol, spojenie žije a každý zadaný zápas (nezmazaný)
        má snímku tejto session alebo jej posledný pokus zlyhal (nečaká sa donekonečna)."""
        with self._lock:
            now = self.clock() if now is None else now
            if self._phase != "active" or self._stale(now) or self._discovery_runs == 0:
                return False
            for fid in fixture_ids:
                fx = self._fx.get(fid)
                if fx is None or fx.deleted:
                    continue
                if fx.synced_session != self._session_no and not fx.snapshot_fail_at:
                    return False
            return True

    def _retry_delay(self, fx: _Fx) -> float:
        return min(60.0, self.retry_sec * (2 ** min(fx.snapshot_fail_count - 1, 4)))

    # ------------------------------------------------------------------ objavovanie
    def apply_tournaments(self, tournaments: list[Tournament]) -> None:
        """Mená turnajov pre LiveView.league."""
        with self._lock:
            for tournament in tournaments:
                if tournament is not None and tournament.id:
                    self._tournaments[tournament.id] = tournament.name

    def apply_fixtures(self, fixtures: list[Fixture], t: float, complete: bool) -> None:
        """REST objavovanie od času t; novšiu zmenu z WS nesmie prepísať ani odstrániť."""
        with self._lock:
            self._discovery_runs += 1
            seen: set[str] = set()
            for fixture in fixtures:
                if fixture is None or not fixture.id:
                    continue
                if fixture.kind is not None and fixture.kind != LIVE:
                    self._skip["discovery_prematch"] += 1
                    continue
                if self.sports and fixture.sport_id not in self.sports:
                    self._skip["discovery_other_sport"] += 1
                    continue
                seen.add(fixture.id)
                fx = self._fx.get(fixture.id)
                if fx is None:
                    self._fx[fixture.id] = _Fx(fixture=fixture, from_discovery=True,
                                               league=self._tournaments.get(fixture.tournament_id))
                    continue
                if fx.deleted:
                    continue                          # zmazaný cez WS zostáva zmazaný
                fx.from_discovery = True
                if fx.fixture.source == WS and fx.fixture.received_at > min(t, fixture.received_at or t):
                    continue
                was_ok = self._flags_ok(fx.fixture)
                fx.fixture = fixture
                fx.league = self._tournaments.get(fixture.tournament_id)
                if not was_ok and self._flags_ok(fixture):
                    fx.synced_session = None
                    fx.detail_result = "unconfirmed"
                    fx.window_until = 0.0
            if complete:
                for fid in [fid for fid, fx in self._fx.items()
                            if fx.from_discovery and fid not in seen
                            and (fx.fixture.source != WS or fx.fixture.received_at <= t)]:
                    del self._fx[fid]
                    self._discovery_removed += 1

    def merge_issues(self, issues: Issues) -> None:
        """Zlúčenie diagnostiky parsovania (napr. z REST objavovania) do status()."""
        with self._lock:
            self._issues.merge(issues)

    # ------------------------------------------------------------------ výsledky
    def wanted_topics(self) -> set[str]:
        """Topic(y), ktoré má runtime odoberať: globálne + market.{id} sledovaných zápasov."""
        with self._lock:
            topics = set(GLOBAL_TOPICS)
            for fid, fx in self._fx.items():
                if fx.deleted:
                    continue
                if self.sports and fx.fixture.sport_id not in self.sports:
                    continue
                topics.add(PREFIX_MARKET + fid)
            return topics

    def market_topic_order(self) -> dict[str, tuple[int, float, str]]:
        """Stabilné poradie odberov pod stropom: (prioritný šport, čas štartu, id) pre každý market topic."""
        with self._lock:
            out: dict[str, tuple[int, float, str]] = {}
            for fid, fx in self._fx.items():
                if fx.deleted:
                    continue
                if self.sports and fx.fixture.sport_id not in self.sports:
                    continue
                start = fx.fixture.start_ms
                out[PREFIX_MARKET + fid] = (
                    0 if fx.fixture.sport_id in self.priority_sports else 1,
                    float(start) if isinstance(start, (int, float)) else float("inf"), fid)
            return out

    def views(self, now: float | None = None) -> list[LiveView]:
        """Použiteľné zápasy s trhmi bez nejednoznačných. Zastarané/spádnuté = prázdne."""
        with self._lock:
            now = self.clock() if now is None else now
            if self._phase != "active" or self._stale(now):
                return []
            out: list[LiveView] = []
            for _, fx in sorted(self._fx.items()):
                if self._reasons(fx, now):
                    continue
                markets = tuple(m for mid, m in fx.markets.items() if mid not in fx.ambiguous)
                out.append(LiveView(fixture=fx.fixture, league=fx.league, markets=markets,
                                    confirmed_at=self._last_frame_at, score=fx.score, clock=fx.game_time))
            return out

    def raw(self) -> dict:
        """Všetko surové (aj nepoužiteľné) vrátane príznakov – JSON-serializovateľné."""
        with self._lock:
            now = self.clock()
            return {
                "session": {"id": self._session_id, "phase": self._phase, "end_reason": self._end_reason,
                            "last_frame_at": self._last_frame_at or None, "sessions": self._sessions},
                "tournaments": dict(self._tournaments),
                "fixtures": {fid: self._fx_raw(fx, now) for fid, fx in sorted(self._fx.items())},
            }

    def status(self, now: float | None = None) -> dict:
        """Diagnostika pre panel/status súbor (JSON-serializovateľná, pamäť okien je stropovaná)."""
        with self._lock:
            now = self.clock() if now is None else now
            synced = 0
            usable = 0
            reasons: Counter = Counter()
            markets = ambiguous = tombstones = 0
            in_flight = 0
            initial_pending = 0
            detail_results = dict.fromkeys(("unconfirmed", "nonempty", "empty", "failed"), 0)
            for fx in self._fx.values():
                if not fx.deleted:
                    detail_results[fx.detail_result] += 1
                markets += len(fx.markets)
                ambiguous += len(fx.ambiguous)
                tombstones += len(fx.tombstones)
                if self._inflight(fx, now):
                    in_flight += 1
                if fx.synced_session == self._session_no and not fx.deleted:
                    synced += 1
                elif fx.subscribed and not fx.deleted:
                    initial_pending += 1
                why = self._reasons(fx, now)
                if why:
                    reasons[why[0]] += 1
                else:
                    usable += 1
            diffs = self._reconcile["changed"] + self._reconcile["added"] + self._reconcile["removed"]
            counts = self._rates.counts(now)
            per_minute = {kind: int(counts.get(kind, 0)) for kind in METRIC_KINDS}
            per_minute["total"] = sum(counts.values())
            per_minute["other"] = per_minute["total"] - sum(per_minute[kind] for kind in METRIC_KINDS)
            return {
                "state": self._state(now),
                "session": self._session_id,
                "end_reason": self._end_reason,
                "last_frame_age": round(now - self._last_frame_at, 3) if self._last_frame_at else None,
                "sessions": self._sessions,
                "reconnects": max(0, self._sessions - 1),
                "messages": dict(self._msgs),
                "ignored": dict(self._skip),
                "fixtures": {"tracked": len(self._fx), "synced": synced, "usable": usable,
                             "deleted": sum(1 for fx in self._fx.values() if fx.deleted),
                             "unusable": dict(reasons)},
                "markets": {"total": markets, "ambiguous": ambiguous, "tombstones": tombstones},
                "reconcile": {"runs": self._reconcile["runs"], "diffs": diffs,
                              "changed": self._reconcile["changed"], "added": self._reconcile["added"],
                              "removed": self._reconcile["removed"]},
                "snapshots": {"ok": self._snapshots_ok, "failed": self._snapshots_failed,
                              "in_flight": in_flight, "last_error": self._last_snapshot_error,
                              "detail_results": detail_results},
                "discovery": {"runs": self._discovery_runs, "removed": self._discovery_removed},
                "tournaments": len(self._tournaments),
                "issues": self._issues.as_dict(),
                "metrics": {
                    "snapshot_latency_ms": self._snapshot_latency.stats(now),
                    "first_usable_ms": self._first_usable.stats(now),
                    "messages_per_minute": per_minute,
                    "reconnects_per_hour": self._reconnects_per_hour(now),
                    "last_session_duration": (None if self._last_session_duration is None
                                               else round(self._last_session_duration, 3)),
                    "seconds_since_last_frame": (None if not self._last_frame_at
                                                  else round(max(0.0, now - self._last_frame_at), 3)),
                    "snapshots_in_flight": in_flight,
                    "initial_pending": initial_pending,
                    "reconcile_corrections": diffs,
                },
            }

    # ------------------------------------------------------------------ pomocné
    def _stale(self, now: float) -> bool:
        return now - self._last_frame_at > self.stale_after

    def _reconnects_per_hour(self, now: float) -> int:
        """Počet začiatkov session za poslednú hodinu (staršie záznamy sa zahadzujú)."""
        cut = now - 3600.0
        while self._session_starts and self._session_starts[0] < cut:
            self._session_starts.popleft()
        return len(self._session_starts)

    def _state(self, now: float) -> str:
        if self._phase == "init":
            return "CONNECTING"
        if self._phase == "ended":
            return "DISCONNECTED"
        return "STALE" if self._stale(now) else "CONNECTED"

    @staticmethod
    def _flags_ok(fixture: Fixture) -> bool:
        """Príznaky zápasu (bez session/času): LIVE a aktívny a hasMarkets != False."""
        if fixture.kind != LIVE:
            return False
        if fixture.status is not None and fixture.status != ACTIVE:
            return False
        return fixture.has_markets is not False

    def _reasons(self, fx: _Fx, now: float) -> list[str]:
        """Prečo zápas nie je použiteľný (prázdny zoznam = použiteľný)."""
        out: list[str] = []
        if self._phase != "active":
            out.append("no_session")
        elif self._stale(now):
            out.append("stale")
        if fx.deleted:
            out.append("deleted")
        if fx.synced_session != self._session_no:
            out.append("not_synced")
        if fx.fixture.kind != LIVE:
            out.append("kind_prematch")
        if fx.fixture.status is not None and fx.fixture.status != ACTIVE:
            out.append(f"status_{fx.fixture.status}")
        if fx.fixture.has_markets is False:
            out.append("has_markets_false")
        return out

    def _fx_raw(self, fx: _Fx, now: float) -> dict:
        reasons = self._reasons(fx, now)
        f = fx.fixture
        return {
            "fixture": asdict(f),
            "id": f.id, "name": f.name, "home": f.home, "away": f.away, "kind": f.kind,
            "status": f.status, "has_markets": f.has_markets, "total_market_count": f.total_market_count,
            "sport_id": f.sport_id, "tournament_id": f.tournament_id, "start_ms": f.start_ms,
            "seo": f.seo, "link": f.link, "source": f.source, "received_at": f.received_at,
            "league": fx.league, "from_discovery": fx.from_discovery, "deleted": fx.deleted,
            "subscribed": fx.subscribed, "subscribed_at": fx.subscribed_at or None,
            "synced": fx.synced_session == self._session_no, "synced_at": fx.synced_at or None,
            "window_until": fx.window_until or None, "usable": not reasons, "unusable": reasons,
            "score": fx.score, "clock": fx.game_time, "snapshot_error": fx.snapshot_error,
            "detail_result": fx.detail_result,
            "snapshot_fail_count": fx.snapshot_fail_count, "in_flight_at": fx.in_flight[0] if fx.in_flight else None,
            "markets": {mid: _market_raw(m) for mid, m in fx.markets.items()},
            "tombstones": dict(fx.tombstones), "ambiguous": sorted(fx.ambiguous),
            "last_ws": {mid: t for mid, t in fx.last_ws.items()},
        }


def _score_pair(data: dict) -> tuple[str | None, str | None]:
    """(home, away) z miniscoreboard columns.TotalScore alebo scoreboard summaryScoreboards."""
    columns = data.get("columns") if isinstance(data.get("columns"), dict) else {}
    total = columns.get("TotalScore")
    if not isinstance(total, dict):
        total = data.get("summaryScoreboards") if isinstance(data.get("summaryScoreboards"), dict) else None
    if not isinstance(total, dict):
        return None, None
    home, away = total.get("Home"), total.get("Away")
    if isinstance(home, dict):
        home = home.get("score")
    if isinstance(away, dict):
        away = away.get("score")
    if home is None or away is None:
        return None, None
    return str(home), str(away)


def _game_time(data: dict) -> str | None:
    overview = data.get("overview")
    value = overview.get("gameTime") if isinstance(overview, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def _market_raw(market: Market) -> dict:
    raw = asdict(market)
    for outcome, value in zip(market.outcomes, raw["outcomes"]):
        value["available"] = outcome.available
    return raw


class FortunaLive:
    """Runtime LIVE: WS vlákno + REST vlákno (objavovanie a snímky). Vhodné párovať s FortunaHTTP(lane='live').

    Konštruktor je injektovateľný: ``http`` (FortunaHTTP alebo fake), ``sync``, ``ws_factory(url)``,
    ``clock``/``sleep``. Do socketu píše výlučne WS vlákno (subscribe/unsubscribe cez frontu ``_pending``).
    """

    def __init__(self, http: FortunaHTTP, sync: LiveSync | None = None,
                 ws_base: str = "wss://ws-offer.ifortuna.sk/stomp",
                 info_url: str | None = "https://ws-offer.ifortuna.sk/stomp/info",
                 discovery_sec: float = 120, max_fixtures: int = 500,
                 sports: tuple[str, ...] = (), heartbeat_sec: float = 10,
                 ws_factory: Callable[[str], Any] | None = None,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
                 snapshot_workers: int = 2, priority_sports: tuple[str, ...] = ()):
        self.http = http
        priority_sports = tuple(priority_sports)
        if sync is not None:
            self.sync = sync
            if priority_sports:               # voliteľný kwarg runtime je silnejší než to, čo si nesie sync
                sync.priority_sports = priority_sports
        else:
            self.sync = LiveSync(clock=clock, sports=tuple(sports), priority_sports=priority_sports)
        self.ws_base = ws_base.rstrip("/")
        self.info_url = info_url
        self.discovery_sec = float(discovery_sec)
        self.max_fixtures = int(max_fixtures)
        self.sports = tuple(sports)
        self.priority_sports = priority_sports
        self.heartbeat_sec = float(heartbeat_sec)
        self.snapshot_workers = max(1, int(snapshot_workers))
        self.clock = clock
        self.sleep = sleep
        self.tick = 1.0                       # perióda REST vlákna (objavovanie + dopĺňanie snímok)
        self.snapshot_pause = 0.1              # ako často sa v rámci ticku dopĺňa uvoľnené miesto v poole
        self.poll_pause = 0.05                # pauza po timeoute recv (aby sa stíhali heartbeaty)
        self.healthy_sec = 60.0               # session dlhšia ako toto = backoff sa resetuje
        self.wait_step = 0.25                 # dĺžka úseku pri čakaní (stop() nezablokuje na dlhom backoffe)
        self.jitter: Callable[[], float] = lambda: random.uniform(0.8, 1.2)
        self.info_fetch: Callable[[str], Any] | None = _http_info
        self.diagnostic_sec = 60.0            # ako často sa loguje súhrnný stav
        self.overflow_sample_len = 5          # koľko id zápasov nad stropom sa ukáže v status()
        self._ws_factory = ws_factory or _default_ws_factory
        self._stop = threading.Event()
        self._running = False
        self._conn: Any = None
        self._pool: ThreadPoolExecutor | None = None
        self._pending_snapshots: set[Future] = set()   # iba REST plánovač; del/session reset neuvoľní worker
        self._threads: list[threading.Thread] = []
        self._sub_lock = threading.Lock()
        self._subs: dict[str, str] = {}       # topic -> subscription id (aktuálna session)
        self._pending: list[tuple[str, str]] = []
        self._sub_counter = 0
        self._overflow = 0
        self._overflow_sample: list[str] = []
        self._stats_lock = threading.Lock()    # počítadlá zapisované aj zo snímkových vlákien
        self._current_url: str | None = None
        self._session_token: str | None = None
        self._session_end_reason: str | None = None
        self._terminal_reason: str | None = None
        self._last_frame = 0.0
        self._last_error: str | None = None
        self._handshake_failure: dict | None = None
        self._last_diag = 0.0
        self._stats: Counter = Counter()
        self._discovery: dict[str, Any] = {"runs": 0, "failed": 0, "fixtures": 0, "tournaments": 0,
                                           "complete": True, "last_error": None, "last_at": None}

    # ------------------------------------------------------------------ životný cyklus
    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._stop.clear()
        self._terminal_reason = None
        self._last_frame = self.clock()
        self._pool = ThreadPoolExecutor(max_workers=self.snapshot_workers,
                                        thread_name_prefix="fortuna-live-snap")
        self._threads = [
            threading.Thread(target=self._ws_loop, name="fortuna-live-ws", daemon=True),
            threading.Thread(target=self._worker_loop, name="fortuna-live-rest", daemon=True),
        ]
        for thread in self._threads:
            thread.start()
        log.info("Fortuna LIVE: runtime spustený (max %d zápasov, %d súbežné snímky)",
                 self.max_fixtures, self.snapshot_workers)

    def stop(self) -> None:
        self._running = False
        self._stop.set()
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:                 # pragma: no cover
                pass
        for thread in self._threads:
            thread.join(timeout=5)
        self._threads = []
        pool, self._pool = self._pool, None
        if pool is not None:
            # rozbehnuté snímky dobehnú (requests timeout), zvyšok fronty sa zruší
            pool.shutdown(wait=False, cancel_futures=True)

    def views(self) -> list[LiveView]:
        return self.sync.views()

    def status(self) -> dict:
        with self._sub_lock:
            subs = dict(self._subs)
            pending = len(self._pending)
            overflow = self._overflow
            overflow_sample = list(self._overflow_sample)
        state = self.sync.status()
        market_subs = sum(1 for topic in subs if topic.startswith(PREFIX_MARKET))
        in_flight = state["snapshots"].get("in_flight", 0)
        return {
            "running": self._running and not self._stop.is_set(),
            "ws": {
                "url": self._current_url,
                "state": state["state"],
                "last_error": self._last_error,
                "handshake_failure": self._handshake_failure,
                "terminal_reason": self._terminal_reason,
                "counters": dict(self._stats),
                "subscriptions": {"total": len(subs), "market": market_subs, "overflow": overflow,
                                  "overflow_sample": overflow_sample,
                                  "max_fixtures": self.max_fixtures, "pending": pending},
            },
            "queue": {"subscriptions_pending": pending, "snapshots_in_flight": in_flight,
                      "snapshot_workers": self.snapshot_workers},
            "discovery": dict(self._discovery),
            "snapshots": {"ok": self._stats["snapshots_ok"], "failed": self._stats["snapshots_failed"],
                          "scheduled": self._stats["snapshots_scheduled"], "in_flight": in_flight,
                          "workers": self.snapshot_workers},
            "sync": state,
            "http": self.http.stats() if hasattr(self.http, "stats") else None,
            "sports": list(self.sports),
            "priority_sports": list(self.priority_sports),
        }

    def ready(self) -> bool:
        """Všetky želané odbery odoslané a každý odoberaný zápas má snímku tejto session (alebo zlyhala)."""
        desired, _ = self._desired_topics()
        with self._sub_lock:
            if self._pending or not desired <= set(self._subs):
                return False
        ids = [topic[len(PREFIX_MARKET):] for topic in desired if topic.startswith(PREFIX_MARKET)]
        return self.sync.first_sync_done(ids)

    def wait_ready(self, timeout: float, poll: float = 0.5) -> bool:
        """Počká na prvú úplnú synchronizáciu (pre jednorazový sken); False = timeout alebo stop()."""
        deadline = self.clock() + timeout
        while not self.ready():
            if self.clock() >= deadline or self._stop.is_set():
                return False
            self.sleep(poll)
        return True

    # ------------------------------------------------------------------ WS vlákno
    def _ws_loop(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            started = self.clock()
            try:
                self._ws_session()
            except Exception as exc:
                status = getattr(exc, "status_code", None)
                # websocket-client pridáva do str(exc) hlavičky aj telo handshake odpovede.
                self._last_error = type(exc).__name__
                if isinstance(status, int) and 100 <= status <= 599:
                    self._last_error += f": HTTP {status}"
                    headers = getattr(exc, "resp_headers", None) or {}
                    allowed = {"server", "cf-ray", "cf-mitigated", "content-type"}
                    safe_headers = {key.lower(): value for key, value in headers.items()
                                    if key.lower() in allowed and isinstance(value, str)
                                    and len(value) <= 160 and value.isascii() and value.isprintable()}
                    body = getattr(exc, "resp_body", None)
                    self._handshake_failure = {
                        "status": status, "headers": safe_headers,
                        "body_bytes": len(body.encode("utf-8")) if isinstance(body, str)
                        else len(body) if isinstance(body, bytes) else None,
                    }
                    if status in (401, 403, 429):
                        self._session_end_reason = f"ws_http_{status}"
                        self._terminal_reason = self._session_end_reason
                    elif safe_headers.get("cf-mitigated", "").lower() == "challenge":
                        self._session_end_reason = "ws_challenge"
                        self._terminal_reason = self._session_end_reason
                self._stats["ws_errors"] += 1
                fails = self._stats["ws_errors"]
                if fails in (1, 5) or fails % 50 == 0:      # prvý výskyt + periodické zhrnutie
                    log.warning("Fortuna LIVE WS: %s (%d. výskyt), handshake=%s",
                                self._last_error, fails, self._handshake_failure)
            reason = self._session_end_reason or "error"
            self.sync.on_session_end(self.clock(), reason)
            self._withdraw_all()
            if self._terminal_reason:
                self._stop.set()                # zastaví aj REST worker, nie iba reconnect
                log.warning("Fortuna LIVE: zastavené (%s), ďalšie pokusy vyžadujú reštart runtime.",
                            self._terminal_reason)
            if self._stop.is_set():
                break
            healthy = self.clock() - started >= self.healthy_sec
            if healthy:
                backoff = 1.0
            wait = max(1.0, min(60.0, backoff)) * self.jitter()
            self._stats["ws_sessions_ended"] += 1
            self._stats["backoff_last"] = round(wait, 3)
            log.info("Fortuna LIVE WS: prerušené (%s), čakám %.2f s", reason, wait)
            self._wait(wait)
            backoff = min(60.0, backoff * 2.0)

    def _ws_session(self) -> None:
        self._session_end_reason: str | None = None
        self._handshake_failure = None
        if self.info_url and self.info_fetch is not None:
            try:
                info = self.info_fetch(f"{self.info_url}?t={int(self.clock() * 1000)}")
                status = info.status if isinstance(info, Result) else getattr(info, "status_code", None)
                error = info.error if isinstance(info, Result) else None
                # `Result` nesie iba bool; surová odpoveď (test/diagnostika) môže mať hlavičku.
                challenge = bool(getattr(info, "challenge", False)) or any(
                    str(key).lower() == "cf-mitigated" and str(value).strip().lower() == "challenge"
                    for key, value in (getattr(info, "headers", None) or {}).items())
                if status in (401, 403, 429) or error in ("blocked", "stopped") or challenge:
                    if error != "stopped":     # vyčerpaný rozpočet nie je neúspešný HTTP pokus
                        self._stats["info_failed"] += 1
                    self._session_end_reason = ("info_challenge" if challenge else
                                                f"info_http_{status}" if status else f"info_{error}")
                    self._terminal_reason = self._session_end_reason
                    self._last_error = ("info GET: challenge" if challenge else
                                        f"info GET: HTTP {status}" if status else f"info GET: {error}")
                    return
                if isinstance(info, Result) and not info.ok:
                    self._stats["info_failed"] += 1
                    log.debug("Fortuna LIVE info GET zlyhal: %s", error or f"HTTP {status}")
            except Exception as exc:          # informačný GET nie je kritický
                self._stats["info_failed"] += 1
                log.debug("Fortuna LIVE info GET zlyhal: %s", type(exc).__name__)
        if self._stop.is_set():
            return
        url = self._new_ws_url()
        self._current_url = url
        self._session_token = url.rsplit("/", 2)[-2]
        conn = self._ws_factory(url)
        self._conn = conn
        try:
            try:
                conn.settimeout(1.0)
            except Exception:                 # fake spojenia to nemusia podporovať
                pass
            first = conn.recv()
            self._touch()
            if stomp.decode_sockjs(first)[0] != "o":
                self._last_error = f"neočakávaný prvý rám: {str(first)[:60]!r}"
                raise RuntimeError(self._last_error)
            self._stats["ws_opens"] += 1
            beat = int(self.heartbeat_sec * 1000)
            self._send(conn, stomp.sockjs_message([
                stomp.encode_frame("CONNECT", {"accept-version": "1.2", "heart-beat": f"{beat},{beat}"})]))
            connected = False
            last_beat = self.clock()
            connect_deadline = last_beat + self.sync.stale_after
            while not self._stop.is_set():
                now = self.clock()
                if not connected and now > connect_deadline:
                    self._session_end_reason = "connect_timeout"
                    self._stats["connect_timeouts"] += 1
                    break
                if connected and now - last_beat >= self.heartbeat_sec:
                    self._send(conn, stomp.sockjs_message([stomp.HEARTBEAT]))
                    self._stats["heartbeats"] += 1
                    last_beat = now
                if connected:
                    self._sync_subscriptions(conn)
                    self._maybe_log_state(now)
                if now - self._last_frame > self.sync.stale_after:
                    self._session_end_reason = "stale"
                    self._stats["stale_disconnects"] += 1
                    break
                try:
                    raw = conn.recv()
                except _RECV_TIMEOUTS:
                    self.sleep(self.poll_pause)
                    continue
                self._touch()
                self._stats["frames"] += 1
                kind, payload = stomp.decode_sockjs(raw)
                if kind in ("o", "h"):
                    continue
                if kind == "c":
                    self._session_end_reason = "close"
                    log.info("Fortuna LIVE WS: server zatvoril spojenie %s", payload)
                    break
                if kind != "a":
                    self._stats["bad_sockjs"] += 1
                    continue
                for item in payload:
                    if self._dispatch(item, conn):
                        connected = True
                if self._session_end_reason:
                    break
        finally:
            try:
                conn.close()
            except Exception:                 # pragma: no cover
                pass
            if self._conn is conn:
                self._conn = None

    def _dispatch(self, item: str, conn: Any) -> bool:
        """Spracuje jeden prvok SockJS poľa; True = prišiel CONNECTED."""
        try:
            frames = stomp.parse_stomp(item)
        except ValueError as exc:
            self._stats["bad_frames"] += 1
            log.warning("Fortuna LIVE: poškodený rám (%s)", exc)
            return False
        connected = False
        for frame in frames:
            if frame.command == "CONNECTED":
                self.sync.on_session_start(self._session_token or "ws", self.clock())
                self._stats["ws_connected"] += 1
                connected = True
                log.info("Fortuna LIVE WS: pripojené (session %s)", self._session_token or "?")
            elif frame.command == "MESSAGE":
                destination = frame.headers.get("destination")
                if not destination:
                    self._stats["message_without_destination"] += 1
                    continue
                body: Any = None
                if frame.body.strip():
                    try:
                        body = json.loads(frame.body)
                    except ValueError:
                        self._stats["bad_json"] += 1
                        continue
                self._stats["messages"] += 1
                self.sync.on_message(destination, body, self.clock())
            elif frame.command == "ERROR":
                self._last_error = frame.headers.get("message") or "STOMP ERROR"
                self._session_end_reason = "error"
                self._stats["ws_errors"] += 1
                log.warning("Fortuna LIVE WS: ERROR %s", self._last_error)
            elif frame.command == "RECEIPT":
                self._stats["receipts"] += 1
            else:
                self._stats["other_frames"] += 1
        return connected

    def _desired_topics(self) -> tuple[set[str], int]:
        """(želané topicy: globálne + market.* pod stropom, počet zápasov nad stropom).

        Stabilný výber: už odoberané a stále želané trhy zostávajú (žiadny churn); voľné miesta sa
        dopĺňajú podľa priority – najprv ``priority_sports``, potom najskorší štart, potom id.
        """
        topics = self.sync.wanted_topics()
        global_topics = {topic for topic in topics if topic in GLOBAL_TOPICS}
        market_topics = {topic for topic in topics if topic not in GLOBAL_TOPICS}
        cap = max(0, self.max_fixtures)
        sample: list[str] = []
        if len(market_topics) <= cap:
            desired = global_topics | market_topics
        else:
            order = self.sync.market_topic_order()

            def key(topic: str) -> tuple:
                return order.get(topic, (1, float("inf"), topic))

            with self._sub_lock:
                current = [topic for topic in self._subs if topic in market_topics]
            keep = set(sorted(current, key=key)[:cap])
            rest = sorted(market_topics - keep, key=key)
            if len(keep) < cap:
                keep.update(rest[:cap - len(keep)])
            not_kept = [topic for topic in rest if topic not in keep]
            sample = [topic[len(PREFIX_MARKET):] for topic in not_kept[:self.overflow_sample_len]]
            desired = global_topics | keep
        with self._sub_lock:
            self._overflow = len(market_topics) - len(desired - global_topics)
            self._overflow_sample = sample
        return desired, self._overflow

    def _sync_subscriptions(self, conn: Any) -> None:
        """Rozdiel medzi želanými a aktálnymi odbermi -> fronta (píše len WS vlákno)."""
        desired = self._desired_topics()[0]
        with self._sub_lock:
            current = set(self._subs)
            for topic in sorted(desired - current):
                pending = ("SUBSCRIBE", topic)
                if pending not in self._pending:
                    self._pending.append(pending)
            for topic in sorted(current - desired):
                pending = ("UNSUBSCRIBE", topic)
                if pending not in self._pending:
                    self._pending.append(pending)
        self._drain_pending(conn)

    def _drain_pending(self, conn: Any) -> None:
        while self._pending and not self._stop.is_set():
            action, topic = self._pending.pop(0)
            if action == "SUBSCRIBE":
                self._sub_counter += 1
                sub_id = f"sub-{int(self.clock() * 1000)}-{self._sub_counter}"
                self._send(conn, stomp.sockjs_message([stomp.encode_frame(
                    "SUBSCRIBE", {"id": sub_id, "destination": topic})]))
                with self._sub_lock:
                    self._subs[topic] = sub_id
                self._stats["subscribes"] += 1
                if topic.startswith(PREFIX_MARKET):
                    self.sync.on_subscribed(topic[len(PREFIX_MARKET):], self.clock())
            else:
                with self._sub_lock:
                    sub_id = self._subs.pop(topic, None)
                if sub_id is None:
                    continue
                self._send(conn, stomp.sockjs_message([
                    stomp.encode_frame("UNSUBSCRIBE", {"id": sub_id})]))
                self._stats["unsubscribes"] += 1

    # ------------------------------------------------------------------ REST vlákno
    def _worker_loop(self) -> None:
        """Snímky majú pri objavovaní priestor v tom istom HTTP pruhu."""
        last_discovery: float | None = None
        while not self._stop.is_set():
            try:
                now = self.clock()
                if last_discovery is None or now - last_discovery >= self.discovery_sec:
                    last_discovery = now
                    self._discover()
                self._snapshots()
            except Exception as exc:
                self._last_error = f"worker {type(exc).__name__}: {exc}"
                log.warning("Fortuna LIVE worker: %s", self._last_error)
            self._idle()

    def _idle(self) -> None:
        """Pauza REST vlákna; kým sú snímky rozbehnuté, uvoľnené miesto v poole sa dopĺňa hneď."""
        left = self.tick
        while left > 0 and not self._stop.is_set():
            chunk = min(self.snapshot_pause, left)
            self.sleep(chunk)
            left -= chunk
            try:
                scheduled = self._snapshots()
            except Exception as exc:               # pragma: no cover - obrana proti pádu vlákna
                self._last_error = f"worker {type(exc).__name__}: {exc}"
                log.warning("Fortuna LIVE worker: %s", self._last_error)
                scheduled = 0
            if not scheduled and not self._pending_snapshots:
                break
        self._wait(left)

    def _discover_get(self, path: str, params: dict, *, endpoint: str) -> Result:
        # Jeden slot zostáva pre katalóg; pri jednom workeri sa obidve úlohy striedajú.
        self._snapshots(max_pending=max(1, self.snapshot_workers - 1))
        if self.snapshot_workers == 1 and self._pending_snapshots:
            wait(self._pending_snapshots)
        return self.http.get(path, params=params, endpoint=endpoint)

    def _discover(self) -> None:
        started = self.clock()
        result = self._discover_get("/structure/api/v1_0/live/sports", params={"timeFilter": "live"},
                                    endpoint="live-sports")
        self._discovery["runs"] += 1
        self._discovery["last_at"] = self.clock()
        if not result.ok:
            self._discovery["failed"] += 1
            self._discovery["last_error"] = f"live sports: {result.error}"
            self._discovery["complete"] = False
            return
        if not isinstance(result.data, list):
            self._discovery["failed"] += 1
            self._discovery["last_error"] = "live sports: neplatný zoznam"
            self._discovery["complete"] = False
            return
        sports = [sport for sport in (parse_sport(item) for item in result.data) if sport is not None]
        complete = len(sports) == len(result.data)
        self._discovery["last_error"] = None if complete else "live sports: neplatná položka"
        if self.sports:
            sports = [sport for sport in sports if sport.id in self.sports]
        tournaments: dict[str, Any] = {}
        for sport in sports:
            if self._stop.is_set():
                return
            if sport.fixtures_count == 0:
                continue
            listed = self._discover_get(f"/structure/api/v1_0/live/sport/{sport.id}/tournaments",
                                        params={"categories": "true", "timeFilter": "live"},
                                        endpoint="live-tournaments")
            if not listed.ok:
                complete = False
                self._discovery["last_error"] = f"turnaje {sport.id}: {listed.error}"
                continue
            data = listed.data.get("tournaments") if isinstance(listed.data, dict) else None
            if not isinstance(data, list):
                complete = False
                self._discovery["last_error"] = f"turnaje {sport.id}: neplatný zoznam"
                continue
            for item in data:
                tournament = parse_tournament(item)
                if tournament is None:
                    complete = False
                    self._discovery["last_error"] = f"turnaje {sport.id}: neplatná položka"
                else:
                    tournaments.setdefault(tournament.id, tournament)
        fixtures: list[Fixture] = []
        issues = Issues()
        for tournament in tournaments.values():
            if self._stop.is_set():
                return
            if not tournament.fixtures_count:
                continue                     # prázdne turnaje (len outrighty) sa neťahajú
            matches = self._discover_get(f"/structure/api/v1_0/live/tournament/{tournament.id}/matches",
                                         params={"timeFilter": "live"}, endpoint="live-matches")
            if matches.not_found:
                continue                     # 404 = turnaj nemá žiadny LIVE zápas
            if not matches.ok:
                complete = False
                self._discovery["last_error"] = f"zápasy {tournament.id}: {matches.error}"
                continue
            data = matches.data.get("fixtures") if isinstance(matches.data, dict) else None
            if not isinstance(data, list):
                complete = False
                self._discovery["last_error"] = f"zápasy {tournament.id}: neplatný zoznam"
                continue
            at = matches.finished_at or self.clock()
            for item in data:
                fixture = parse_fixture(item, REST, at, issues)
                if fixture is None:
                    complete = False
                    self._discovery["last_error"] = f"zápasy {tournament.id}: neplatná položka"
                else:
                    fixtures.append(fixture)
        self.sync.apply_tournaments(list(tournaments.values()))
        self.sync.apply_fixtures(fixtures, started, complete=complete)
        self.sync.merge_issues(issues)
        self._discovery.update({"fixtures": len(fixtures), "tournaments": len(tournaments), "complete": complete})
        self._stats["discovery_ok"] += 1

    def _snapshots(self, *, max_pending: int | None = None) -> int:
        """Naplánuje snímky do poolu: najviac ``snapshot_workers`` naraz a bez duplicít.

        Vracia počet naplánovaných snímok (0 = nič voľné alebo nič splatné).
        """
        pool = self._pool
        if pool is None:
            return 0
        pending = self._pending_snapshots
        pending.difference_update(tuple(job for job in pending if job.done()))
        free = (self.snapshot_workers if max_pending is None else max_pending) - len(pending)
        if free <= 0:
            return 0
        now = self.clock()
        scheduled = 0
        for fixture_id in self.sync.snapshot_due(now):
            if free <= 0 or self._stop.is_set():
                break
            reservation = self.sync.snapshot_started(fixture_id, now)
            if reservation is None:
                continue
            try:
                future = pool.submit(self._snapshot_one, fixture_id, reservation)
            except RuntimeError:              # pool už je zatvorený (stop)
                self.sync.snapshot_failed(fixture_id, now, "stopped", reservation=reservation)
                break
            pending.add(future)
            future.add_done_callback(lambda fut, fid=fixture_id, token=reservation: self._snapshot_done(fid, fut, token))
            self._count("snapshots_scheduled")
            free -= 1
            scheduled += 1
        return scheduled

    def _count(self, key: str, n: int = 1) -> None:
        """Počítadlo runtime (bezpečné aj pre snímkové vlákna)."""
        with self._stats_lock:
            self._stats[key] += n

    def _snapshot_one(self, fixture_id: str, reservation: object) -> None:
        """Jedna REST snímka (beží v poole; stav mení výlučne cez LiveSync pod jeho zámkom)."""
        result = self.http.get(f"/markets/api/v1_0/fixture/{fixture_id}/markets", endpoint="detail")
        if result.ok:
            started = result.started_at or self.clock()
            finished = result.finished_at or self.clock()
            self.sync.apply_snapshot(fixture_id, result.data, started, finished, reservation=reservation)
            self._count("snapshots_ok")
        else:
            self.sync.snapshot_failed(fixture_id, self.clock(), result.error or f"http {result.status}",
                                      reservation=reservation)
            self._count("snapshots_failed")

    def _snapshot_done(self, fixture_id: str, future: Any, reservation: object) -> None:
        """Neočakávaná chyba snímky = okamžité uvoľnenie rezervácie (inak by čakala na inflight_timeout)."""
        if future.cancelled():
            self.sync.snapshot_failed(fixture_id, self.clock(), "cancelled", reservation=reservation)
            return
        exc = future.exception()
        if exc is None:
            return
        self._count("snapshot_errors")
        log.warning("Fortuna LIVE snímka %s: %s: %s", fixture_id, type(exc).__name__, exc)
        self.sync.snapshot_failed(fixture_id, self.clock(), f"internal: {type(exc).__name__}",
                                  reservation=reservation)

    # ------------------------------------------------------------------ pomocné
    def _touch(self) -> None:
        self._last_frame = self.clock()
        self.sync.on_frame(self._last_frame)

    def _withdraw_all(self) -> None:
        """Po výpadku session sa zrušia lokálne odbery (nová session ich pošle znova)."""
        with self._sub_lock:
            self._subs.clear()
            self._pending.clear()

    def _new_ws_url(self) -> str:
        server = random.randint(100, 999)
        token = "".join(random.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(8))
        return f"{self.ws_base}/{server}/{token}/websocket"

    def _send(self, conn: Any, message: str) -> None:
        conn.send(message)
        self._stats["sends"] += 1

    def _wait(self, seconds: float) -> None:
        """Pauza po úsekoch, aby stop() nezablokoval na dlhom backoffe; rešpektuje injektovaný sleep."""
        left = float(seconds)
        while left > 0 and not self._stop.is_set():
            chunk = min(self.wait_step, left)
            self.sleep(chunk)
            left -= chunk

    def _maybe_log_state(self, now: float) -> None:
        if now - self._last_diag < self.diagnostic_sec:
            return
        self._last_diag = now
        state = self.sync.status(now)
        log.info("Fortuna LIVE: %s, zápasy %s, trhy %s, snímky %s", state["state"],
                 state["fixtures"], state["markets"], state["snapshots"])


def _default_ws_factory(url: str) -> Any:
    if _websocket is None:                    # pragma: no cover
        raise RuntimeError("chýba websocket-client (pip install websocket-client)")
    return _websocket.create_connection(
        url, timeout=10, suppress_origin=True,
        header={"User-Agent": "surebet-scanner (native Python collector)"})


def _http_info(url: str) -> Any:
    import requests
    return requests.get(url, timeout=5)
