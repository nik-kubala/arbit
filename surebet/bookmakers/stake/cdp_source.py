"""CDP zdroj pre Stake – prevod natívnych uploadov `tools/bet365-cdp/stake.mjs` (native=true) na dávky
`surebet-odds/1`. Iba PREMATCH (zdroj `prematch`).

Vrstvy jedného zdroja (obálka `{url, host, data, started_at?, captured_at}`):

  ľahký zoznam  light=true: katalóg zápasov turnaja bez cien – aditívny, nikdy nič neodstraňuje,
                obnovuje len hlavičky (štart, mená, stav) – NEPOTVRDZUJE ceny žiadneho trhu.
  plné kurzy    light=false, detail nie: `fixtureList` turnaja po stránkach; každá stránka potvrdzuje
                len trhy, ktoré vrátila; autoritatívne odstránenie zápasu len z **úplného** prechodu
                (všetky stránky, posledná krátka, rows == len(fx), žiadny riadok zahodený) a len ak
                prechod nie je starší než predchádzajúca autorita turnaja (`started_at`).
  detail        detail=true: cielená revalidácia jedného zápasu (`slugFixture`) – striktne aditívna,
                potvrdzuje len vrátené trhy, nikdy neodstraňuje nič (C4).

Usporiadanie: každá odpoveď nesie `started_at` (štart požiadavky, Unix s) a `captured_at` (príjem).
Obsah trhu/hlavičky prepíše len pozorovanie s novším `started_at` (fallback `captured_at`) – requeue
staršej odpovede nikdy neprebije novšiu cenu ani potvrdenie. `confirmed_at` trhu = `started_at`
požiadavky, ktorá ho vrátila (konzervatívne: reálne potvrdenie nie je neskoršie). Potvrdenie hlavičky
zápasu nikdy neobnovuje čerstvosť trhov (`header_only_confirm`).

Autorita odstránenia je per (šport, turnaj); detail ani katalóg odstránenie nevyvolajú. Stránkovaný
prechod ukončený stropom strán alebo s chýbajúcou stránkou sa nespojí – nič nemaže, diera v `_gaps`.
"""
from __future__ import annotations

import math
import re
import threading
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any, Mapping

from ...bookmaker_config import load_bookmaker_config
from ...ingestion.adapter import BatchBuilder, Item, Same
from ...ingestion.contract import Batch, Coverage, Fixture, Health
from ...ingestion.freshness import DEFAULT_PREMATCH_POLICY, PrematchFreshnessPolicy
from . import INFO, mapping

SITE = "stake"
HOSTS = ("stake.com",)
SOURCE = "prematch"
REQUIRES_GENERATION = True
GENERATION_FENCED_MARKERS = True   # každá položka vrátane markerov len s generáciou udeleného grantu (CAS)
_GRAPHQL = "/_api/v1/graphql"
_MARKERS = ("__surebet_state", "__surebet_blocked")
_PATH_RE = re.compile(r"^[a-z0-9-]+/[a-z0-9-]+$")
_SLUG_RE = re.compile(r"^[a-z0-9-]{1,160}$")
_PRUNE_AGE = 6 * 3600.0      # zápasy začaté viac než 6 h dozadu už zdroj nedopĺňa; držali by len miesto
# `fixtureList(limit: 50)`: plná stránka môže byť odrezaná a nie je dôkaz konca turnaja.
_FULL_LIMIT = 50
_PAGES_MAX = 32              # strop indexu stránky jedného prechodu
_PASS_KEEP = 600.0           # neúplný prechod sa po 10 min zahodí (nikdy sa nespojí, nič nemazal)



def _ts(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value) if value > 0 else None


class _Entry:
    """Stav jedného zápasu: hlavička z najnovšieho pozorovania + trhy per-market z najnovších pozorovaní."""

    __slots__ = ("fid", "sport", "path", "header_key", "header_at", "raw", "tournament", "transport",
                 "markets", "tour_key", "fixture", "betradar_ids", "foreign", "page_conflict")

    def __init__(self, fid: str, sport: str, path: str, tour_key: tuple[str, str]) -> None:
        self.fid = fid
        self.sport = sport
        self.path = path
        self.header_key = -math.inf          # ordering kľúč najnovšieho pozorovania hlavičky
        self.header_at = 0.0                 # capture čas toho pozorovania
        self.raw: Mapping[str, Any] | None = None
        self.tournament: Mapping[str, Any] | None = None
        self.transport = ""
        self.markets: dict[str, tuple[float, Any]] = {}   # market_key -> (ordering kľúč, contract Market)
        self.fixture: Fixture | None = None
        self.tour_key = tour_key
        self.betradar_ids: set[tuple[str, str]] = set()
        self.foreign = False
        self.page_conflict = False

    @property
    def conflicting(self) -> bool:
        return len(self.betradar_ids) > 1 or (self.foreign and bool(self.betradar_ids))

    def veto(self, fx: Fixture) -> Fixture:
        return replace(fx, identity_conflict=True,
                       refs={k: v for k, v in fx.refs.items() if k != "stake-betradar"},
                       identity_extra_refs=tuple((s, "stake-betradar", r) for s, r in self.betradar_ids))

    def observe_identity(self, sport: str, row: Mapping[str, Any]) -> None:
        # Veto patrí UUID až do odstránenia, nie poslednej stránke, stavu ani ceste turnaja.
        ref = mapping.betradar_id(sport, row)
        if ref and (sport, ref) not in self.betradar_ids:
            self.betradar_ids.add((sport, ref))
            self.fixture = None
        elif not ref and not self.foreign and (
                row.get("provider") not in (None, "", "betradar")
                or (row.get("provider") == "betradar" and row.get("extId") not in (None, "")
                    and sport in ("soccer", "basketball") and row["data"].get("isOutright") is not None)):
            self.foreign = True
            self.fixture = None
        else:
            return
        if self.conflicting:
            # Po oneskorenom rozpore poznáme pôvod len pri trhoch z aktuálnej odpovede.
            self.markets = {key: pair for key, pair in self.markets.items() if pair[0] == self.header_key}


class CaptureSource:
    """Rozhranie `cdp_source` (kontrakt): accept -> collect -> plan -> status; vlákna riadi brána."""

    info = INFO

    def __init__(self, clock: Callable[[], float] = time.time,
                 freshness_policy: PrematchFreshnessPolicy | None = None) -> None:
        self._clock = clock
        if freshness_policy is None:
            cfg = load_bookmaker_config().get(SITE)
            freshness_policy = cfg.freshness if cfg is not None else DEFAULT_PREMATCH_POLICY
        self._freshness = freshness_policy
        self._lock = threading.Lock()
        self._builder = BatchBuilder(INFO.bookmaker, SOURCE, clock)
        self._fx: dict[str, _Entry] = {}
        self._exit_order: dict[str, float] = {}
        self._tour_auth: dict[tuple[str, str], float] = {}   # (šport, turnaj) -> ordering poslednej autority
        self._counts: dict[tuple[str, str], tuple[float, int]] = {}
        self._pages: dict[tuple[str, str, bool, float], list[Any]] = {}   # prechod -> [prvý capture, {stránka: …}]
        self._rejected: Counter[str] = Counter()
        self._accepted = 0
        self._last_accept: float | None = None
        self._last_error: str | None = None
        self._dropped_rows = 0
        self._filtered_srl = 0
        self._live_exits = 0

    # ------------------------------------------------------------------ vstup
    def accept(self, item: Mapping[str, Any]) -> str | None:
        """None = spotrebované; inak krátky stabilný kód zamietnutia (nikdy nevyniká)."""
        try:
            if not isinstance(item, Mapping):
                return self._reject("not_json")
            url = str(item.get("url") or "")
            if any(mark in url for mark in _MARKERS):
                return self._ok()                       # stavové markery brána odchytí skôr; nič sa neberie
            host = str(item.get("host") or "")
            if not (host == HOSTS[0] or host.endswith("." + HOSTS[0])):
                return self._reject("unknown_url")
            if not url.split("?", 1)[0].endswith(_GRAPHQL):
                return self._reject("unknown_url")
            at = _ts(item.get("captured_at"))
            order = _ts(item.get("started_at"))
            if at is None or order is None or order > at:
                return self._reject("bad_capture_time")
            data = item.get("data")
            if not isinstance(data, Mapping):
                return self._reject("not_json")
            if data.get("native") is not True:
                return self._reject("unsupported_wire")
            sport = str(data.get("sport") or "")
            if not sport:
                return self._reject("unknown_sport")
            path = str(data.get("path") or "")
            if not _PATH_RE.match(path):
                return self._reject("unknown_url")
            rows = data.get("fx")
            if not isinstance(rows, list):
                return self._reject("parse_error")
            light = data.get("light")
            if not isinstance(light, bool):
                return self._reject("parse_error")
            detail = data.get("detail") is True
            tournament = data.get("tournament") if isinstance(data.get("tournament"), Mapping) else None
            total = data.get("rows")
            if isinstance(total, bool) or not isinstance(total, int) or total < 0:
                total = None
            page, more, token = data.get("page"), data.get("more"), data.get("pass")
            with self._lock:
                bad = None
                if page is None and more is None and token is None:
                    self._ingest(sport, path, tournament, rows, at, order, light, detail, total)
                elif (isinstance(page, bool) or not isinstance(page, int) or not 0 <= page < _PAGES_MAX
                        or not isinstance(more, bool)
                        or isinstance(token, bool) or not isinstance(token, (int, float))
                        or not math.isfinite(token) or token <= 0):
                    bad = "parse_error"
                else:
                    self._page(sport, path, tournament, rows, at, order, light, total, page, more, float(token))
                count = (tournament or {}).get("fixtureCount")
                if bad is None and type(count) is int and count >= 0 and not detail:
                    old_count = self._counts.get((sport, path))
                    if old_count is None or order >= old_count[0]:
                        self._counts[sport, path] = (order, count)
            if bad is not None:
                return self._reject(bad)
            return self._ok(at)
        except Exception as exc:                        # noqa: BLE001 – zlá dávka nespadne
            return self._reject("parse_error", f"{type(exc).__name__}: {exc}"[:120])

    def _ok(self, at: float | None = None) -> None:
        with self._lock:
            self._accepted += 1
            if at is not None:
                self._last_accept = at
        return None

    def _reject(self, code: str, error: str | None = None) -> str:
        with self._lock:
            self._rejected[code] += 1
            self._last_error = error or code
        return code

    # ------------------------------------------------------------------ ingest
    def _row_valid(self, row: Any) -> tuple[str, Mapping[str, Any]] | None:
        """Natívny riadok zápasu -> (fid, row) alebo None (zahodený, priznaný v počítadlách)."""
        if not isinstance(row, Mapping):
            self._dropped_rows += 1
            return None
        fid_raw = row.get("id")
        if (isinstance(fid_raw, bool) or not isinstance(fid_raw, (int, str))
                or not str(fid_raw).strip() or "|" in str(fid_raw) or isinstance(fid_raw, int) and fid_raw <= 0):
            self._dropped_rows += 1
            return None
        slug = str(row.get("slug") or "")
        if not _SLUG_RE.match(slug):
            self._dropped_rows += 1
            return None
        data = row.get("data")
        if not isinstance(data, Mapping) or not data.get("__typename"):
            self._dropped_rows += 1
            return None
        return str(fid_raw), row

    def _apply_row(self, fid: str, sport: str, path: str, tournament: Mapping[str, Any] | None,
                   row: Mapping[str, Any], at: float, order: float, light: bool, detail: bool,
                   duplicate: bool, *, live: bool = False) -> None:
        """Jeden natívny riadok do stavu. Novšie `started_at` vyhráva zvlášť pre hlavičku a pre každý trh."""
        tour_key = (sport, path)
        entry = self._fx.get(fid)
        if (order <= self._exit_order.get(fid, -math.inf)
                or entry is None and order < self._tour_auth.get(tour_key, -math.inf)):
            return
        if duplicate:
            # Druhý riadok na jednej stránke je len dôkaz, nikdy hlavička, ceny ani LIVE prechod.
            if entry is not None:
                entry.observe_identity(sport, row)
                if order == entry.header_key and entry.raw and (
                        entry.raw.get("status") != row.get("status")
                        or entry.raw["data"].get("isOutright") != row["data"].get("isOutright")
                        or entry.raw["data"]["__typename"] != row["data"]["__typename"]):
                    entry.page_conflict = True
                    entry.markets.clear()
                    entry.fixture = None
            return
        if live:
            if entry and order < entry.header_key:
                entry.observe_identity(sport, row)
                return
            self._exit_order[fid] = order
            # Začatý zápas nepatrí do PREMATCH: jeho prematch život končí (builder odošle removed).
            if self._fx.pop(fid, None) is not None:
                self._live_exits += 1
            return
        if entry is None:
            entry = _Entry(fid, sport, path, tour_key)
            self._fx[fid] = entry
        entry.observe_identity(sport, row)
        if order <= entry.header_key and (entry.conflicting or entry.page_conflict or entry.tour_key != tour_key):
            return
        if entry.tour_key != tour_key:
            entry.sport, entry.path, entry.tour_key = sport, path, tour_key
            entry.tournament = None
            entry.markets.clear()
        elif entry.conflicting:
            entry.markets.clear()  # V karanténe nikdy neskladáme ceny z rôznych odpovedí.
        if order >= entry.header_key:
            entry.page_conflict = False
            entry.fixture = None
            entry.header_key = order
            entry.header_at = at
            entry.raw = {k: v for k, v in row.items() if k != "group"}
            if tournament is not None:
                entry.tournament = {**(entry.tournament or {}),
                                    **{k: v for k, v in tournament.items() if v is not None}}
            entry.transport = "cdp:graphql-light" if light else ("cdp:graphql-detail" if detail else "cdp:graphql")
        if light:
            return                                      # katalóg: žiadne ceny, žiadne potvrdenie trhov
        ttl = mapping.effective_max_age(self._freshness)
        scanner = mapping.SPORTS.get(sport) or ("esports" if sport in mapping.ESPORT_GAMES else None)
        if row["data"].get("isOutright") or row["data"].get("__typename") != "SportFixtureDataMatch":
            scanner = None
        built = mapping.fixture_markets(fid, scanner, row, confirmed_at=order, observed_at=at,
                                        transport=entry.transport or "cdp:graphql", max_age=ttl)
        for m in built:
            mkey = m.id
            old = entry.markets.get(mkey)
            if old is not None and old[0] > order:
                continue                                # staršie pozorovanie neprebije novšiu cenu/potvrdenie
            entry.fixture = None
            entry.markets[mkey] = (order, m)

    def _apply_rows(self, sport: str, path: str, tournament: Mapping[str, Any] | None,
                    rows: Sequence[Any], at: float, order: float, light: bool, detail: bool) -> tuple[set[str], int]:
        # Zmiešaná stránka live + prematch nie je dôkaz výstupu, nezávisle od poradia.
        live_rows = []
        kept: set[str] = set()
        invalid = 0
        for row in rows:
            if isinstance(row, Mapping) and mapping.is_srl(sport, path, tournament, str(row.get("name") or "")):
                self._filtered_srl += 1
                continue
            parsed = self._row_valid(row)
            if parsed is None:
                invalid += 1
                continue
            fid, raw = parsed
            if mapping.fixture_status(raw.get("status"))[1]:
                live_rows.append(parsed)
                continue
            self._apply_row(fid, sport, path, tournament, raw, at, order, light, detail, fid in kept)
            kept.add(fid)
        for fid, raw in live_rows:
            self._apply_row(fid, sport, path, tournament, raw, at, order, light, detail, fid in kept, live=True)
            kept.add(fid)
        return kept, invalid

    def _ingest(self, sport: str, path: str, tournament: Mapping[str, Any] | None, rows: Sequence[Any],
                at: float, order: float, light: bool, detail: bool, total: int | None) -> None:
        kept, invalid = self._apply_rows(sport, path, tournament, rows, at, order, light, detail)
        # Autoritatívna náhrada: len plný (nie ľahký, nie detail) preukázateľne úplný prechod, ktorý
        # nie je starší než predchádzajúca autorita turnaja. detail je vždy len aditívny (C4).
        if light or detail:
            return
        declared = (tournament or {}).get("fixtureCount")
        complete = (type(declared) is int and declared == total == len(rows) and total < _FULL_LIMIT
                    and invalid == 0 and len(kept) == len(rows))
        if complete:
            self._authorize_removal(sport, path, kept, order)

    def _authorize_removal(self, sport: str, path: str, kept: set[str], order: float) -> None:
        """Úplný novší plný prechod turnaja: zápas turnaja, ktorý v ňom nie je, stávkovka stiahla."""
        key = (sport, path)
        if self._tour_auth.get(key, -math.inf) > order:
            return                                      # oneskorený starší prechod nikdy nemaže
        self._tour_auth[key] = order
        for fid in [fid for fid, e in self._fx.items() if e.tour_key == key and e.header_key <= order and fid not in kept]:
            self._exit_order[fid] = order
            del self._fx[fid]

    def _page(self, sport: str, path: str, tournament: Mapping[str, Any] | None, rows: Sequence[Any],
              at: float, order: float, light: bool, total: int | None, page: int, more: bool,
              token: float) -> None:
        """Jedna stránka stránkovaného prechodu. Ceny stránky platia hneď (per-market ordering) – inak
        by pri neúplnom prechode zmizlo aj prvých 50 zápasov. Autorita odstránenia až po celom prechode
        0..page: chýbajúca stránka, chýbajúce rows alebo posledná plná stránka = nič sa nemaže."""
        kept, invalid = self._apply_rows(sport, path, tournament, rows, at, order, light, False)
        if light:
            return
        slot = self._pages.setdefault((sport, path, light, token), [order, {}])
        slot[0] = min(slot[0], order)
        # Na dôkaz úplnosti stačia identity a počty, nie ďalšia kópia celých GraphQL stránok.
        slot[1][page] = (len(rows), kept, invalid == 0 and total == len(rows))
        if more:
            return
        parts = [slot[1].get(i) for i in range(page + 1)]
        if any(p is None or not p[2] for p in parts) or parts[-1][0] >= _FULL_LIMIT:
            return                                      # prechod neúplný: stránka chýba/odrezaná, bez odstránení
        del self._pages[(sport, path, light, token)]
        all_kept: set[str] = set().union(*(p[1] for p in parts))
        declared = (tournament or {}).get("fixtureCount")
        if type(declared) is not int or declared != len(all_kept) or len(all_kept) != sum(p[0] for p in parts):
            return
        self._authorize_removal(sport, path, all_kept, slot[0])

    # ------------------------------------------------------------------ výstup
    def _build(self, entry: _Entry) -> Fixture | None:
        if entry.fixture is not None:
            return entry.fixture
        if entry.raw is None:
            return None
        ttl = mapping.effective_max_age(self._freshness)
        fx = mapping.fixture_header(entry.fid, entry.sport, entry.path, entry.raw,
                                    tournament=entry.tournament, confirmed_at=entry.header_key,
                                    max_age=ttl, transport=entry.transport or "cdp:graphql")
        if entry.conflicting or entry.page_conflict or (fx.identity_conflict and entry.betradar_ids):
            fx = entry.veto(fx)
        markets = tuple(m for _, m in entry.markets.values())
        extra = dict(fx.extra or {})
        extra["header_only_confirm"] = True             # hlavička/katalóg nikdy nepotvrdzuje trhy
        entry.fixture = replace(fx, markets=markets, declared_markets=None, complete=False, extra=extra)
        return entry.fixture

    def _built(self) -> dict[str, Fixture]:
        built = {fid: fx for fid, e in self._fx.items() if (fx := self._build(e)) is not None}
        counts = Counter(ref for e in self._fx.values() for _, ref in e.betradar_ids)
        for fid, fx in built.items():
            entry = self._fx[fid]
            if not fx.identity_conflict and any(counts[ref] > 1 for _, ref in entry.betradar_ids):
                built[fid] = entry.veto(fx)
        return built

    def _prune(self, now: float) -> None:
        for fid in [fid for fid, e in self._fx.items()
                    if (fx := self._build(e)) is not None and fx.start is not None and fx.start <= now]:
            self._exit_order[fid] = self._fx[fid].header_key
            del self._fx[fid]
        for key in [k for k, (first, _p) in self._pages.items() if now - first > _PASS_KEEP]:
            del self._pages[key]                        # neúplný prechod: nikdy sa nespojí, nič nemazal
        self._exit_order = {fid: at for fid, at in self._exit_order.items() if now - at <= _PRUNE_AGE}

    def collect(self) -> list[Batch]:
        with self._lock:
            now = self._clock()
            self._prune(now)
            built = self._built()
            if not built and not self._accepted:
                return []                       # zdroj ešte nič neprijal: prázdna snímka by tvrdila známy zdroj
            ttl = mapping.effective_max_age(self._freshness)
            usable = any(fx.status == "open" and m.status == "open" and m.confirmed_at is not None
                         and 0 <= now - m.confirmed_at < ttl and any(s.offered for s in m.selections)
                         for fx in built.values() for m in fx.markets)
            pending = 0
            for fx in built.values():
                if not any(m.confirmed_at is not None and 0 <= now - m.confirmed_at < ttl for m in fx.markets):
                    pending += 1
            declared = {"fixtures": sum(n for _, n in self._counts.values())} if self._counts else {}
            coverage = Coverage(declared, {"fixtures": pending}, False, self._gaps())
            # Veto duplikátu závisí aj od ostatných UUID, nie len od zmeny vlastnej hlavičky.
            items = [Item(fid, Same((self._fx[fid].fixture,), fx.identity_conflict), fx.confirmed_at, lambda fx=fx: fx)
                     for fid, fx in built.items()]
            health = Health(usable, "ok" if usable else "syncing",
                            () if usable else ("žiadny otvorený trh s čerstvou cenou",), 30.0)
            return [self._builder.build(items, health, coverage)]

    def resync(self, source: str) -> None:
        with self._lock:
            if source == SOURCE:
                self._builder.reset()

    def plan(self, now: float, peers: Sequence[Fixture] = ()) -> dict[str, list]:
        # C3 prichádza cez spoločný Gateway.overlap; mená a podobný výkop nie sú dôkaz prekrytia.
        return {}

    def status(self) -> dict:
        with self._lock:
            now = self._clock()
            ttl = mapping.effective_max_age(self._freshness)
            built = self._built()
            fixtures = list(built.values())
            n_markets = sum(len(fx.markets) for fx in fixtures)
            n_selections = sum(len(m.selections) for fx in fixtures for m in fx.markets)
            classified_m = classified_s = eligible_m = eligible_s = 0
            for fx in fixtures:
                for m in fx.markets:
                    if m.semantics is not None:
                        classified_m += 1
                        classified_s += len(m.selections)
                    if (fx.sport and not fx.identity_conflict and fx.status == "open" and fx.start and fx.start > now
                            and m.semantics is not None and m.status == "open"
                            and m.confirmed_at is not None and 0 <= now - m.confirmed_at < ttl
                            and any(s.offered for s in m.selections)):
                        eligible_m += 1
                        eligible_s += sum(1 for s in m.selections if s.offered)
            return {"accepted": self._accepted, "rejected": dict(self._rejected),
                    "last_accept_at": self._last_accept, "last_error": self._last_error,
                    "site": SITE, "source": SOURCE, "bookmaker": INFO.bookmaker,
                    "dropped_rows": self._dropped_rows,
                    "filtered_srl_events": self._filtered_srl,
                    "live_exits": self._live_exits,
                    "fixtures": len(fixtures),
                    "native_sports_count": len({fx.sport_raw for fx in fixtures}),
                    "native_competitions_count": len({fx.competition_id for fx in fixtures}),
                    "native_fixtures_count": len(fixtures),
                    "native_markets_count": n_markets,
                    "native_selections_count": n_selections,
                    "classified_markets_count": classified_m,
                    "classified_selections_count": classified_s,
                    "eligible_markets_count": eligible_m,
                    "eligible_selections_count": eligible_s,
                    "declared_fixtures": sum(n for _, n in self._counts.values()) if self._counts else None,
                    "freshness_mode": self._freshness.mode,
                    "candidate_ttl_sec": ttl,
                    "partial_passes": len(self._pages),
                    "sports": dict(Counter(fx.sport_raw for fx in fixtures)),
                    "market_review": mapping.market_review_evidence(fixtures, limit=25)}

    def _gaps(self) -> tuple[str, ...]:
        gaps = ["plné kurzy čítajú všetky skupiny, ale capy šablón/trhov v dotaze (150/40) môžu odrezať"
                " ponuku – preto complete=False vždy",
                "ľahký zoznam má len katalóg zápasov bez cien a hlavička nikdy nepotvrdzuje trhy",
                "detail (slugFixture) je striktne aditívny – nepotvrdzuje nevrátené trhy a nikdy neodstraňuje",
                "prechod ukončený stropom strán alebo s chýbajúcou stránkou sa nespojí: turnaj bez"
                " odstránení, kým nepríde celý prechod",
                "úplnosť pokrytia voči celej ponuke stake.com nie je overená: complete=False",
                "LIVE sa nezbiera (INFO.live=False)"]
        return tuple(gaps)
