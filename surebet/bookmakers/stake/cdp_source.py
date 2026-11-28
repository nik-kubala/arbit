"""CDP zdroj pre Stake – prevod uploadov `tools/bet365-cdp/stake.mjs` na dávky `surebet-odds/1`.
Iba PREMATCH (zdroj `prematch`).

Odovzdávky zberača (GraphQL `POST https://stake.com/_api/v1/graphql`, odpoveď `{data:{slugTournament}}`):

  ľahký zoznam  `{url, body: "<šport>|<kategória>/<turnaj>|l",
                  data: {sport, path, light: true, rows: <počet riadkov fixtureList>,
                         fx: [{slug, start(ms), h, a, m: []}]}, captured_at}`
  plné kurzy    to isté s `|f` a `m: [[šablóna, špecifikátory, [[extId, kurz], …]], …]`
  stav/stop     `/__surebet_state`, `/__surebet_blocked` – brána ich obsluhuje sama (`_route` skôr než accept)

`rows` je surový počet riadkov odpovede **pred** filtrovaním zberača. Plná snímka nahrádza stav turnaja
len vtedy, keď je stránka preukázateľne úplná: `rows < 50`, `rows` sa rovná počtu odoslaných riadkov
a všetky riadky prešli validáciou. Bez `rows` (starý zberač) sa nenahrádza nič.

Stránkovaný prechod (brána): zberač posiela `fixtureList(limit: 50, offset: N)` po stránkach a každá
odovzdávka nesie `{page: <index od 0>, more: <stránka bola plná>, pass: <id prechodu>}`. Stavy turnaja sa
nahrádzajú až keď prišli **všetky** stránky jedného prechodu (0..page, posledná krátka a každá s `rows`
rovným počtu riadkov): vtedy sa stránky spoja do jednej snímky. Chýbajúca stránka alebo prechod ukončený
stropom strán = neúplný prechod: nič sa nenahrádza (žiadne odstránenia) a rozdiel je priznaná diera
v `_gaps`. Ľahký zoznam sa stránkuje rovnako, ale nikdy nič neodstraňuje.

Ľahký zoznam robí katalóg (zápas bez cien, `complete=False`), plné kurzy ho zaplatia. Odpoveď s `groups`
a `KEEP` je vždy **podmnožina** ponuky, preto ani plný zápas nie je `complete` – diera sa priznáva v `_gaps`.

Najnovšie capture vyhráva: staršie `captured_at` (requeue po reštarte fronty) neprepíše novšie kurzy,
a to samostatne pre ľahký zoznam a pre plné kurzy každej dvojice (šport, turnaj).
Úspešná plná snímka turnaja (nie ľahký katalóg, nie zlyhaná odpoveď) nahradí ocenený stav toho turnaja:
zápas, ktorý v nej nie je, stávkovka stiahla – jeho ceny zmiznú (katalóg si drží vlastnú snímku).
"""
from __future__ import annotations

import bisect
import functools
import math
import re
import threading
import time
import unicodedata
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any, Mapping

from ...ingestion.adapter import BatchBuilder, Item
from ...ingestion.contract import Batch, Coverage, Fixture, Health
from . import INFO, mapping

SITE = "stake"
HOSTS = ("stake.com",)
SOURCE = "prematch"
_GRAPHQL = "/_api/v1/graphql"
_MARKERS = ("__surebet_state", "__surebet_blocked")
_PATH_RE = re.compile(r"^[a-z0-9-]+/[a-z0-9-]+$")
_SLUG_RE = re.compile(r"^[a-z0-9-]{1,120}$")
_WANTED_LIMIT = 120          # strop turnajov v pláne (zberač ich číta po jednom)
_PRUNE_AGE = 6 * 3600.0      # zápasy začaté viac než 6 h dozadu už zdroj nedopĺňa; držali by len miesto
_NEAR = 3 * 3600.0           # legacy `targets()` prefilter ±3 h
# Q_LIGHT/Q_FULL zberača: `fixtureList(type: active, limit: 50)`. Plná snímka s týmto počtom môže byť
# odrezaná a riadok, ktorý server zahodil, nie je dôkaz stiahnutia – vtedy sa stav turnaja nenahrádza.
_FULL_LIMIT = 50
_PAGES_MAX = 32              # strop indexu stránky jedného prechodu (zberač posiela najviac 20)
_PASS_KEEP = 600.0           # neúplný prechod sa po 10 min zahodí (nikdy sa nespojí, nič nemazal)


@functools.lru_cache(maxsize=4096)      # tie isté mená sa porovnávajú pre každý zápas plánu znova
def _norm(text: Any) -> frozenset[str]:
    """Meno tímu na tokeny bez diakritiky a interpunkcie (rovnaký zápas v dvoch zdrojoch)."""
    plain = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode()
    return frozenset(re.sub(r"[^a-z0-9]+", " ", plain.casefold()).split())


def _same_teams(fx: Fixture, peer: Fixture) -> bool:
    """Zhodné dvojice domáci/hostia; prázdne tokeny (meno bez písmen) sa nezhodujú."""
    home, away, ph, pa = _norm(fx.home), _norm(fx.away), _norm(peer.home), _norm(peer.away)
    return bool(home and away and ph and pa) and home == ph and away == pa


class CaptureSource:
    """Rozhranie `cdp_source` (kontrakt): accept -> collect -> plan -> status; vlákna riadi brána."""

    info = INFO

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._builder = BatchBuilder(INFO.bookmaker, SOURCE, clock)
        self._light: dict[str, tuple[float, Fixture]] = {}   # slug -> (captured_at, katalóg)
        self._full: dict[str, tuple[float, Fixture]] = {}    # slug -> (captured_at, ocenený zápas)
        self._light_at: dict[tuple[str, str], float] = {}    # (šport, turnaj) -> najnovšie capture
        self._full_at: dict[tuple[str, str], float] = {}
        self._pages: dict[tuple[str, str, bool, float], list[Any]] = {}   # prechod -> [prvé capture, {stránka: …}]
        self._rejected: Counter[str] = Counter()
        self._accepted = 0
        self._last_accept: float | None = None
        self._last_error: str | None = None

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
            at = item.get("captured_at")
            if not (isinstance(at, (int, float)) and not isinstance(at, bool)
                    and math.isfinite(at) and at > 0):
                return self._reject("bad_capture_time")
            at = float(at)
            data = item.get("data")
            if not isinstance(data, Mapping):
                return self._reject("not_json")
            sport = str(data.get("sport") or "")
            path = str(data.get("path") or "")
            if sport not in mapping.SPORTS:
                return self._reject("unknown_sport")
            if not _PATH_RE.match(path):
                return self._reject("unknown_url")
            rows = data.get("fx")
            if not isinstance(rows, list):
                return self._reject("parse_error")
            light = data.get("light")
            if not isinstance(light, bool):
                return self._reject("parse_error")
            # Surový počet riadkov `fixtureList` pred filtrovaním zberača. Chýba alebo nie je celé číslo
            # (starý zberač) → úplnosť stránky nie je dokázaná, preto sa stav turnaja nenahrádza.
            total = data.get("rows")
            if isinstance(total, bool) or not isinstance(total, int) or total < 0:
                total = None
            # Stránkovaný prechod: `page`/`more`/`pass` chýbajú pri starom zberači aj pri paneli (jedna stránka).
            page, more, token = data.get("page"), data.get("more"), data.get("pass")
            if page is None and more is None and token is None:
                with self._lock:
                    self._ingest(sport, path, rows, at, light, total)
                return self._ok(at)
            if (isinstance(page, bool) or not isinstance(page, int) or not 0 <= page < _PAGES_MAX
                    or not isinstance(more, bool)
                    or isinstance(token, bool) or not isinstance(token, (int, float))
                    or not math.isfinite(token) or token <= 0):
                return self._reject("parse_error")
            with self._lock:
                self._page(sport, path, rows, at, light, total, page, more, float(token))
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

    def _ingest(self, sport: str, path: str, rows: Sequence[Any], at: float, light: bool,
                total: int | None = None) -> None:
        key = (sport, path)
        seen = self._light_at if light else self._full_at
        if seen.get(key, 0.0) > at:
            return                                      # staršie capture neprepíše novšie kurzy
        seen[key] = max(seen.get(key, 0.0), at)
        kept = self._add_rows(sport, path, rows, at, light)
        # Snímka je úplná len ak: stránka nebola na strope (total < _FULL_LIMIT), zberač poslal presne toľko
        # riadkov, koľko ich `fixtureList` vrátil (total == len(rows)), a každý riadok prešel filtrom.
        complete = (total is not None and total == len(rows) and total < _FULL_LIMIT
                    and len(kept) == len(rows))
        if not light and complete:
            self._replace_tournament(sport, path, kept)

    def _add_rows(self, sport: str, path: str, rows: Sequence[Any], at: float, light: bool) -> set[str]:
        """Riadky jednej odpovede do stavu (najnovšie capture vyhráva); vráti id prijatých zápasov."""
        target = self._light if light else self._full
        transport = "cdp:graphql-light" if light else "cdp:graphql"
        kept: set[str] = set()
        for item in rows:
            if not isinstance(item, Mapping) or not _SLUG_RE.match(str(item.get("slug") or "")):
                continue
            if not str(item.get("h") or "") or not str(item.get("a") or ""):
                continue
            start = item.get("start")
            if not (isinstance(start, (int, float)) and not isinstance(start, bool) and math.isfinite(start)
                    and start > 0):
                continue
            fx = mapping.fixture(sport, path, item, captured_at=at, max_age=mapping.MAX_AGE, transport=transport)
            if light:
                fx = replace(fx, markets=(), declared_markets=None)
            old = target.get(fx.id)
            if old is None or old[0] <= at:
                target[fx.id] = (at, fx)
            kept.add(fx.id)
        return kept

    def _page(self, sport: str, path: str, rows: Sequence[Any], at: float, light: bool,
              total: int | None, page: int, more: bool, token: float) -> None:
        """Jedna stránka prechodu. Ceny stránky platia hneď (najnovšie capture vyhráva) – inak by pri
        neúplnom prechode (chýbajúca ďalšia stránka, strop strán) zmizlo aj prvých 50 zápasov, ktoré jedna
        požiadavka zbierala doteraz. Odstránenia (nahradenie turnaja) až po celom prechode 0..page: chýbajúca
        stránka, chýbajúce `rows` alebo posledná plná stránka (strop strán) = neúplný prechod, nič sa nemaže."""
        kept = self._add_rows(sport, path, rows, at, light)
        slot = self._pages.setdefault((sport, path, light, token), [at, {}])
        slot[0] = min(slot[0], at)
        slot[1][page] = (at, rows, total, kept)
        if more:
            return
        parts = [slot[1].get(i) for i in range(page + 1)]
        if (any(p is None for p in parts) or any(p[2] is None for p in parts)
                or any(p[2] != len(p[1]) for p in parts) or parts[-1][2] >= _FULL_LIMIT):
            return                                      # prechod neúplný: stránka chýba/odrezaná, bez odstránení
        del self._pages[(sport, path, light, token)]
        self._merge(sport, path, parts, light)

    def _merge(self, sport: str, path: str, parts: Sequence[tuple[float, Sequence[Any], int, set[str]]],
               light: bool) -> None:
        """Celý prechod: ak všetky riadky prešli filtrom a prechod je najnovší, je to plná snímka turnaja
        (odstránenia povolené); ceny jednotlivých stránok už pridal `_page`."""
        at = max(p[0] for p in parts)
        key = (sport, path)
        seen = self._light_at if light else self._full_at
        if seen.get(key, 0.0) > at:
            return
        seen[key] = max(seen.get(key, 0.0), at)
        kept: set[str] = set().union(*(p[3] for p in parts))
        total = sum(p[2] for p in parts)
        if not light and len(kept) == total:
            self._replace_tournament(sport, path, kept)

    def _replace_tournament(self, sport: str, path: str, kept: set[str]) -> None:
        """Úspešná plná snímka turnaja nahradí jeho ocenený stav: zápas, ktorý v nej nie je, stávkovka
        stiahla (ceny zmiznú, builder pošle `removed`). Katalóg `_light` má vlastnú snímku a ostáva."""
        for slug in [s for s, (_t, fx) in self._full.items()
                     if fx.sport_raw == sport and fx.competition_id == path and s not in kept]:
            del self._full[slug]

    # ------------------------------------------------------------------ výstup
    def _fixtures(self, now: float) -> dict[str, Fixture]:
        out: dict[str, Fixture] = {slug: fx for slug, (_at, fx) in self._light.items()}
        for slug, (at, fx) in self._full.items():
            light = self._light.get(slug)
            # Ocenený zápas vyhrá, kým je čerstvý; inak sa vráti katalóg bez cien (kurz aj tak expiroval).
            if light is None or at >= light[0]:
                out[slug] = fx
            elif now - at <= mapping.MAX_AGE:
                # Ceny platia, ale začiatok je vlastnosť zápasu, nie kurzu: novší ľahký zoznam ho mohol
                # posunúť (napr. +6 h -> +1 h), takže plán aj dávka použijú jeho čas z najnovšieho zoznamu.
                out[slug] = replace(fx, start=light[1].start)
        return out

    def _prune(self, now: float) -> None:
        for store in (self._light, self._full):
            for slug in [s for s, (_at, fx) in store.items() if fx.start is not None and fx.start < now - _PRUNE_AGE]:
                del store[slug]
        for key in [k for k, (first, _pages) in self._pages.items() if now - first > _PASS_KEEP]:
            del self._pages[key]                        # neúplný prechod: nikdy sa nespojí, nič nemazal

    def collect(self) -> list[Batch]:
        with self._lock:
            now = self._clock()
            self._prune(now)
            fixtures = self._fixtures(now)
            if not fixtures and not self._accepted:
                return []                       # zdroj ešte nič neprijal: prázdna snímka by tvrdila známy zdroj
            priced = {slug: fx for slug, fx in fixtures.items() if fx.markets}
            pending = sum(1 for fx in fixtures.values() if not fx.markets or fx.confirmed_at <= now - mapping.MAX_AGE)
            # `markets` sa neuvádza: zozbierané trhy sú už prefiltrované (KEEP) a store ich počíta sám;
            # menovateľ trhov na strane stake.com nepoznáme, takže by to nebol deklarovaný rozsah.
            declared = {"sports": len({fx.sport_raw for fx in fixtures.values()}),
                        "competitions": len({fx.competition_id for fx in fixtures.values()}),
                        "fixtures": len(fixtures)}
            coverage = Coverage(declared, {"fixtures": pending}, False, self._gaps())
            items = [Item.of(fx) for fx in fixtures.values()]
            health = Health(bool(priced), "ok" if priced else "syncing",
                            () if priced else ("zatiaľ žiadne plné kurzy, len katalóg",), 30.0)
            return [self._builder.build(items, health, coverage)]

    def resync(self, source: str) -> None:
        with self._lock:
            if source == SOURCE:
                self._builder.reset()

    def plan(self, now: float, peers: Sequence[Fixture] = ()) -> dict[str, list]:
        """Priorita obnovy plných kurzov: `"<šport>|<kategória>/<turnaj>"`. Poradie = najskorší začiatok
        zápasu, ktorý sa zhoduje so zápasom iného zdroja (rovnaké domáce/hostia, začiatok do ±3 h). Číta obe
        vrstvy stavu (`_light` katalóg aj `_full` ocenené zápasy), lebo plný prechod je aj obnovou katalógu. Plán je
        len **priorita**: zberač číta plné kurzy aj bez neho vlastnou rotáciou (`stake_all_sec`), takže prázdny
        plán (žiadni peeri) nezastaví plné kurzy, len sa obnovujú pomalšie."""
        with self._lock:
            # Index peerov raz za plán: šport + zoradené začiatky, takže kandidáti na zhodu sa hľadajú
            # binárne v okne ±3 h (predtým každý zápas prešiel všetkých peerov všetkých kníh).
            starts: dict[str, list[float]] = {}
            peers_of: dict[str, list[Fixture]] = {}
            for p in peers:
                if p.home and p.away and p.start is not None and p.sport:
                    starts.setdefault(p.sport, []).append(p.start)
                    peers_of.setdefault(p.sport, []).append(p)
            for sport, xs in starts.items():
                order = sorted(range(len(xs)), key=xs.__getitem__)
                starts[sport] = [xs[i] for i in order]
                peers_of[sport] = [peers_of[sport][i] for i in order]
            if not starts:
                return {}
            scored: dict[str, tuple[float, int]] = {}
            # Katalóg (`_light`) aj ocenený stav (`_full`): celý plný prechod je aj obnovou katalógu zberača
            # (ten istý `fixtureList`), takže nový zápas turnaja je len v `_full` a plán ho musí vidieť –
            # inak turnaj vypadne z priority, hoci zberač jeho nový zápas pozná.
            for fx in self._fixtures(now).values():
                if fx.start is None or not fx.sport:
                    continue
                xs, ps = starts.get(fx.sport) or (), peers_of.get(fx.sport) or ()
                lo = bisect.bisect_left(xs, fx.start - _NEAR)
                hi = bisect.bisect_right(xs, fx.start + _NEAR)
                hits = sum(1 for i in range(lo, hi) if _same_teams(fx, ps[i]))
                if not hits:
                    continue
                key = f"{fx.sport_raw}|{fx.competition_id}"
                first, total = scored.get(key, (fx.start, 0))
                scored[key] = (min(first, fx.start), total + hits)
            ranked = sorted(scored.items(), key=lambda kv: (kv[1][0], -kv[1][1]))
            return {"wanted": [key for key, _ in ranked[:_WANTED_LIMIT]]} if ranked else {}

    def status(self) -> dict:
        with self._lock:
            fixtures = self._fixtures(self._clock())
            return {"accepted": self._accepted, "rejected": dict(self._rejected),
                    "last_accept_at": self._last_accept, "fixtures": len(fixtures),
                    "markets": sum(len(fx.markets) for fx in fixtures.values()),
                    "selections": sum(len(m.selections) for fx in fixtures.values() for m in fx.markets),
                    "sports": {k: v for k, v in Counter(fx.sport_raw for fx in fixtures.values()).most_common()},
                    "last_error": self._last_error, "site": SITE, "source": SOURCE,
                    "bookmaker": INFO.bookmaker, "light": len(self._light), "full": len(self._full),
                    "partial_passes": len(self._pages)}

    def _gaps(self) -> tuple[str, ...]:
        gaps = ["plné kurzy sú podmnožina ponuky (skupiny a KEEP zberača), preto complete=False",
                "ľahký zoznam má len katalóg zápasov bez cien",
                # Obnova turnaja z plánu = stake_full_sec len do stropu tempa (pri 1/s a 20 turnajoch v pláne
                # namerané 40 s); turnaj mimo plánu = ceil(M / stake_full_batch) × stake_all_sec pre M turnajov
                # mimo plánu. Rotácia sa s ľahkými zoznamami strieda a turnaje z plánu vynecháva – bez toho
                # sa pri stále splatnom ľahkom zozname nespustí ani raz.
                "plné kurzy: autonómna rotácia zberača (turnaje z plánu vynecháva, s ľahkými zoznamami sa"
                " strieda), obnova turnaja mimo plánu ≈ ceil(M / stake_full_batch) × stake_all_sec pre"
                " M objavených turnajov mimo plánu – v medziach tempa zberača",
                "prechod ukončený stropom strán (stake_pages) alebo s chýbajúcou stránkou sa nespojí:"
                " turnaj bez odstránení, kým nepríde celý prechod",
                "LIVE sa nezbiera (INFO.live=False)"]
        return tuple(gaps)
