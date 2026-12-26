"""CDP zdroj pre Chance – prevod uploadov kolektora `tools/bet365-cdp/chance.mjs` na dávky `surebet-odds/1`.
Iba PREMATCH (zdroj `prematch`, INFO.live=False).

Chance.sk je druhý kanál rovnakej platformy ako Tipsport (rodina `Tipsport`): používa zhodnú
štruktúru odpovedí (vzorka z 25. 12. 2026 – VERIFICATION.md), preto parsovanie a klasifikáciu
významu zdieľa s balíkom `surebet.bookmakers.tipsport` cez `mapping.py`. Identita je vlastná
(`ChanceSK`): produkčný Tipsport zdroj zámerne odmieta cudzie originy
(`third_party_origin` – „Chance je len rodina, nie nezávislý svedok“); engine rodinu deduplikuje
(`_top_families`), takže Chance a TipsportSK sa nikdy nespária a čerstvé kurzy Chance držia
rodinný slot, keď zber Tipsportu nestíha.

Odovzdávky kolektora (item brány: `url`, `host`, `body`, `data`, `captured_at`, nepovinné `started_at`):
  zoznam  `POST https://www.chance.sk/rest/offer/v2/offer?limit=3000` – objavenie zápasov + čiastočné
          ceny (bunky `oppRows[].oppsTab[]`); trhy bez `eventStatId` ostanú bez významu do detailu
  detail  `GET  https://www.chance.sk/rest/offer/v3/matches/<id>?fromResults=false` – úplná štruktúra
          trhov zápasu; ID v ceste sa musí zhodovať s `match.id` v tele

Routing: podľa hostu (presne chance.sk alebo jeho poddoména) a URL path. `via` iné než prázdne je
odmietnutie `third_party_origin` – rovnaké natívne ID u inej značky nedokazuje rovnaké ceny ani
oprávnenie. Cloudflare challenge (`cf-mitigated: challenge`, pozorovaný intermitentne na detaile
25. 12. 2026) kolektor hlási ako blok (`/__surebet_blocked`) a zber stojí; challenge sa neobchádza.

Zlučovanie (dva druhy pozorovaní): detail je autoritatívny pre **množinu** trhov len s dôkazom
úplnosti (`complete=True`, GROUP_ALL – viď `mapping._complete_detail`); bez neho sa trhy len
dopĺňajú a nič nemaže. Zhodné trhy (rovnaké natívne ID) sa zlučujú **po výberoch** (rovnaké natívne
ID výberu – `opp_id` bunky je v zozname aj detaile totožné): cenu a stav nesie novšie pozorovanie,
sémantiku/role/mená štrukturálna strana (detail) – zoznam ich nenesie, nesmú sa stratiť. Výber
chýbajúci v novšom detaile toho istého trhu si ponechá natívne dáta, ale stratí rolu.
Čas potvrdenia je na trhu (`Market.confirmed_at`),
preto sa pri čiastočnom pokrytí výberov zachováva starší čas – neprítomný výber sa nepotvrdzuje
(AGENTS.md §8). Hlavičku zápasu (štart, stav) nesie novšie pozorovanie; oneskorený starší detail
(requeue) ju nesmie vrátiť dozadu. Čas potvrdenia je `started_at` (začiatok požiadavky –
konzervatívnejší kotva), inak `captured_at`; started_at len ak je konzistentný (<= captured_at, inak
odmietnutie) a žiadny čas nepredbieha hodiny o > CLOCK_AHEAD_SEC (kanonická konstanta
ingestion.contract). `observed_at` je lokálny čas prijatia – oddelený od kotvy. Detail s kotvou
staršou než posledné pozorovanie zápasu sa celý ignoruje (poradie sa pri čase na trhu nedá bezpečne
zlúčiť – starý detail by vrátil späť novšiu cenu). Plán (`plan`) chce detail aj pre zápasy bez detailu
pri čerstvom prehľade (prvé stiahnutie pre sémantiku) a pri exspirácii trhov (obnova aj mimo top 60).
"""
from __future__ import annotations

import math
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any, Mapping
from urllib.parse import urlparse

from ...ingestion.adapter import BatchBuilder, Item
from ...ingestion.contract import (CLOCK_AHEAD_SEC, OPEN, Batch, Coverage, Fixture, Health, Market,
                                   Selection)
from ..tipsport.mapping import market_status
from . import INFO, mapping

SITE = "chance"
HOSTS = ("chance.sk",)
SOURCE = "prematch"
# Kandidátsky TTL PREMATCH 300 s (zdieľaná politika čerstvosti, surebet/bookmakers/AGENTS.md §8);
# publikácia má vlastné prísnejšie limity v moste.
MAX_AGE = 300.0
HEALTH_TTL = 30.0            # dávky chodia priebežne; po tomto čase bez potvrdenia je zdroj v store stale
_PRUNE_AGE = 6 * 3600.0      # zápasy so štartom viac než 6 h pred posledným capture sa už nedopĺňajú
_PLAN_LEAD_SEC = 120.0       # plánovač obnovuje skôr, než kurz prekročí max_age (nie nová platnosť)
# CLOCK_AHEAD_SEC (5 s) je kanonická konstanta ingestion.contract – časy v položke nesmú predbehnúť
# lokálne hodiny o viac (fail closed; rovnako ju používa brána, store aj bridge).

_LIST_PATH = "/rest/offer/v2/offer"
_DETAIL_MARK = "/rest/offer/v3/matches/"

# Každé známe obmedzenie zberu slovne (Coverage.gaps):
GAPS = (
    "SRL sa filtruje v zozname aj detaile (filtered_srl_events); výplňové bunky bez kladného "
    "natívneho ID výberu a trhu sa vynechávajú",
    "CDP cesta: zoznam POST /rest/offer/v2/offer + detaily GET /rest/offer/v3/matches/<id> len pre "
    "zápasy z plánu brány; tempo a pokrytie detailov riadi kolektor chance.mjs a centrálny rozpočet "
    "(bookmakers.json), nie tento zdroj",
    "Cloudflare challenge (cf-mitigated: challenge) sa na chance.sk detaile objavuje intermitentne "
    "(merané 25. 12. 2026: ~5 z 8 pokusov naprieč čerstvými reláciami; zoznam nebol challenge-ovany); "
    "kolektor ho hlási ako blok a zber stojí – challenge sa neobchádza",
    "Trhy známe len zo zoznamu (bez detailu) nemajú eventStatId ani mená – ostanú bez významu "
    "(semantics=None + note) až do príchodu detailu",
    "Úplnosť detailu (complete=True) sa tvrdí len s dôkazom GROUP_ALL; detail s prázdnym layout boxom "
    "ju netvrdí – jeho trhy sa len dopĺňajú a odchod trhu z ponuky sa neaplikuje (staré kurzy "
    "expirujú cez max_age)",
    "LIVE sa touto cestou nezbiera (INFO.live=False); príznak inLive v zozname nie je dôkaz LIVE "
    "stavu (môže označovať budúci prenos) – ukladá sa len do extra",
    "v3 pohľady (POST /rest/offer/v3/offer) nie sú zatiaľ zachytené vo fixtures – cesta ich "
    "neprijíma (fail closed na neznáme path)",
)

# Hlavička zápasu (všetko okrem trhov): nesie ju novšie pozorovanie, starší requeue ju nesmie vrátiť.
HEAD = ("name", "sport_raw", "sport", "competition", "competition_id", "home", "away",
        "start", "live", "status", "score", "clock", "extra")


def _finite(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _market_time(m: Market, fx: Fixture) -> float:
    """Čas potvrdenia trhu; `None` na trhu znamená čas zápasu (kontrakt)."""
    return m.confirmed_at if m.confirmed_at is not None else fx.confirmed_at


def _merge_selection(base: Selection, over: Selection, struct_base: bool) -> Selection:
    """Zhodný výber (rovnaké natívne ID) z dvoch pozorovaní: cenu a stav nesie novšie (`over`),
    rolu určuje rovnaký detail ako význam trhu, aj keď ju zrušil (`None`).
    `extra` sa zloží po kľúčoch s prednosťou novšieho pozorovania."""
    src, dst = (base, over) if struct_base else (over, base)
    return replace(base, name=src.name or dst.name, price=over.price, status=over.status, role=src.role,
                   extra={**base.extra, **over.extra})


def _merge_market(base: Market, over: Market, base_time: float, over_time: float,
                  struct_base: bool) -> Market:
    """Zhodný trh (rovnaké natívne ID) z dvoch pozorovaní zlúčený **po výberoch**. Výbery chýbajúce
    v novšom pozorovaní si ponechajú cenu aj čas, nové výbery sa pridajú. Sémantika, roly, názov,
    typ a poznámka idú zo štrukturálnej strany (detail). Čas trhu (`confirmed_at` – jediná kotva
    čerstvosti výberov) sa posunie na novšie pozorovanie len pri PLNOM pokrytí výberov základne;
    pri čiastočnom ostáva starší čas (konzervatívne – neprítomný výber sa nepotvrdzuje)."""
    over_sels = {s.id: s for s in over.selections}
    full = all(s.id in over_sels for s in base.selections)
    sels = []
    for s in base.selections:
        o = over_sels.pop(s.id, None)
        if o is not None:
            sels.append(_merge_selection(s, o, struct_base))
        else:
            # Prehľad roly nemení. Novší detail môže tú istú rolu prideliť inému ID.
            sels.append(s if struct_base else replace(s, role=None))
    sels.extend(over_sels.values())
    src, dst = (base, over) if struct_base else (over, base)
    selections = tuple(sels)
    return replace(base, name=src.name or dst.name, selections=selections,
                   type_id=src.type_id or dst.type_id,
                   semantics=src.semantics, note=src.note, extra={**dst.extra, **src.extra},
                   status=market_status(src.semantics, selections),
                   observed_at=max(base.observed_at, over.observed_at),
                   source_ts=over.source_ts if over.source_ts is not None else base.source_ts,
                   confirmed_at=max(base_time, over_time) if full else min(base_time, over_time),
                   max_age=base.max_age if base.max_age is not None else over.max_age)


def _merged_markets(base: Fixture, overlay: Fixture, after: float | None = None,
                    struct_base: bool = True) -> tuple:
    """Zlúčenie trhov dvoch pozorovaní **po výberoch** (nie prepísanie celých trhov): `overlay` je
    novšie pozorovanie (filter `after` na čas trhu), `base` starší stav. Zhodné trhy sa zlúčia cez
    `_merge_market`; trhy len v `base` ostanú aj so starým časom, trhy len v `overlay` sa pridajú.
    `struct_base` určuje stranu so štrukturálnymi metadátami (detail): True = `base`, False = `overlay`."""
    over = {m.id: m for m in overlay.markets
            if after is None or _market_time(m, overlay) > after}
    out = []
    for m in base.markets:
        o = over.pop(m.id, None)
        out.append(_merge_market(m, o, _market_time(m, base), _market_time(o, overlay), struct_base)
                   if o is not None else m)
    return tuple(out) + tuple(over.values())


class CaptureSource:
    """Rozhranie `cdp_source` (kontrakt brány): accept -> collect -> plan -> status."""

    info = INFO

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._builder = BatchBuilder(INFO.bookmaker, SOURCE, clock)
        # fixture_id -> [seen_at, fixture, detail_at, detail_complete]
        self._fixtures: dict[str, list] = {}
        self._declared: dict[str, int] = {}
        self._filtered_srl = 0
        self._srl: dict[str, float] = {}
        self._rejected: Counter[str] = Counter()
        self._accepted = 0
        self._last_accept: float | None = None
        self._last_error: str | None = None

    def accept(self, item: Mapping[str, Any]) -> str | None:
        """None = spotrebované; inak krátky stabilný kód zamietnutia (nikdy nevyniká)."""
        try:
            route = self._route(item)
            if route is None:
                return self._reject("unknown_url")
            kind, data, path_id = route
            if item.get("via"):
                return self._reject("third_party_origin")
            anchor = self._confirmed_at(item)
            if anchor is None:
                return self._reject("bad_capture_time")
            at, observed = anchor
            if not isinstance(data, Mapping):
                return self._reject("not_json")
            excluded: set[str] = set()
            if kind == "detail":
                body_id = data.get("match", {}).get("id") if isinstance(data.get("match"), Mapping) else None
                if path_id is not None and str(body_id) != path_id:
                    return self._reject("id_mismatch")
                fx = mapping.detail(data, at, MAX_AGE, observed_at=observed)
                if fx is None:
                    excluded.add(str(body_id))
                fixtures = [fx] if fx is not None else []
            else:
                fixtures = mapping.overview(data, at, MAX_AGE, observed_at=observed, filtered_srl=excluded)
            # SRL môže odhaliť až detail. BatchBuilder musí stiahnuť aj už exportovaný zápas;
            # prehľad bez názvu súťaže ani oneskorený upload ho nesmú vrátiť.
            self._filtered_srl += len(excluded)
            for fid in excluded:
                old = self._fixtures.get(fid)
                if old is None or at >= old[0]:
                    self._fixtures.pop(fid, None)
                    self._srl[fid] = max(at, self._srl.get(fid, 0))
            self._merge(fixtures, at, observed, is_detail=kind == "detail")
            self._accepted += 1
            self._last_accept = at if self._last_accept is None else max(self._last_accept, at)
            return None
        except Exception as exc:  # noqa: BLE001 – zlá dávka nespadne
            # Do statusu ide len stabilný TYP chyby, nie str(exc) – správa výnimky môže obsahovať
            # vstupné dáta (review PR #13).
            return self._reject("parse_error", type(exc).__name__[:40])

    # ------------------------------------------------------------------ routing a časy
    def _route(self, item: Mapping[str, Any]):
        """Host presne chance.sk alebo poddoména (bodkou oddelená) + URL path; inak None."""
        host = str(item.get("host") or "")
        if host != HOSTS[0] and not host.endswith("." + HOSTS[0]):
            return None
        url = str(item.get("url") or "")
        try:
            path = urlparse(url).path
        except ValueError:
            return None
        if path == _LIST_PATH:
            return "overview", item.get("data"), None
        if path.startswith(_DETAIL_MARK):
            rest = path[len(_DETAIL_MARK):].split("/", 1)[0]
            return ("detail", item.get("data"), rest) if rest else None
        return None

    def _time_field(self, item: Mapping[str, Any], key: str) -> float | None:
        """Časové pole v sekundách (ms sa normalizujú); None = chýba, neplatné alebo predbehlo
        lokálne hodiny o viac než CLOCK_AHEAD_SEC."""
        v = item.get(key)
        if not _finite(v) or not 0 < v < 1e15:
            return None
        at = float(v)
        at = at / 1000.0 if at > 1e11 else at
        return at if at <= self._clock() + CLOCK_AHEAD_SEC else None

    def _confirmed_at(self, item: Mapping[str, Any]) -> tuple[float, float] | None:
        """(confirmed_at, observed_at) alebo None = odmietnutie záznamu.

        confirmed_at je kotva potvrdenia: `started_at` (začiatok požiadavky – konzervatívnejší) má
        prednosť pred `captured_at`, ale LEN ak je prítomný a konzistentný (started_at <= captured_at).
        Prítomné a chybné started_at záznam ODMIETA – žiadny tichý fallback na captured_at, inak by
        oneskorený requeue s ľubovoľným started_at (pozorované +559 s po captured_at) falošne obnovil
        čerstvosť. Oba časy nesmú predbehnúť lokálne hodiny o viac než CLOCK_AHEAD_SEC.
        observed_at je LOKÁLNY čas prijatia zdrojom (self._clock()) – oddelený od kotvy potvrdenia,
        aby sa lokálne prijatie nezamieňalo s potvrdením stavu stávkovky."""
        captured = self._time_field(item, "captured_at")
        if captured is None:
            return None
        if item.get("started_at") is not None:
            started = self._time_field(item, "started_at")
            if started is None or started > captured:
                return None
            return started, self._clock()
        return captured, self._clock()

    def _reject(self, code: str, error: str | None = None) -> str:
        self._rejected[code] += 1
        if error:
            self._last_error = error
        return code

    # ------------------------------------------------------------------ zlučovanie
    def _merge(self, fixtures: list[Fixture], at: float, observed: float, is_detail: bool) -> None:
        for fx in fixtures:
            if fx.id in self._srl:
                self._srl[fx.id] = max(at, self._srl[fx.id])
                continue
            if fx.live:
                continue                     # PREMATCH zdroj LIVE neexportuje (INFO.live=False)
            old = self._fixtures.get(fx.id)
            if old is None:
                self._fixtures[fx.id] = [at, fx, at if is_detail else None, bool(fx.complete) if is_detail else False]
                continue
            seen_at, old_fx, detail_at, detail_complete = old
            if at <= seen_at:
                # Čas trhu môže byť starší než čiastočná zmena konkrétneho výberu.
                # Oneskorený detail ani prehľad preto nesmú prepísať novšiu cenu alebo stav.
                continue
            fx = mapping.merge_header(old_fx, fx)
            if is_detail:
                if fx.complete:
                    # Autoritatívny rozsah: detail je najnovšie pozorovanie (at > seen_at), jeho
                    # trhy aj hlavička platia. Filter after=at je poistka – trhy staršieho stavu
                    # majú čas <= seen_at < at, takže sa neuplatní. Štruktúru nesie základ (detail).
                    new = replace(fx, markets=_merged_markets(fx, old_fx, after=at, struct_base=True),
                                 confirmed_at=max(at, old_fx.confirmed_at),
                                 observed_at=max(observed, old_fx.observed_at))
                    self._fixtures[fx.id] = [at, new, at, True]
                else:
                    # Detail bez dôkazu úplnosti sa len dopĺňa (at > seen_at): nič nemaže,
                    # hlavičku nesie novšie pozorovanie (tu detail). Štruktúru nesie overlay
                    # (detail) – struct_base=False.
                    new = replace(fx, markets=_merged_markets(old_fx, fx, after=seen_at, struct_base=False),
                                 confirmed_at=max(at, old_fx.confirmed_at),
                                 observed_at=max(observed, old_fx.observed_at))
                    self._fixtures[fx.id] = [at, new, at, False]
            else:
                # Zoznam nesie len čiastočné trhy: nesmie odobrať trhy detailu ani obnoviť ich confirmed_at.
                # Štruktúru (ak existuje) nesie základ – struct_base=True; zoznam ju nikdy nenesie.
                head = {n: getattr(fx, n) for n in HEAD}
                new = replace(old_fx, url=fx.url, markets=_merged_markets(old_fx, fx, after=seen_at, struct_base=True),
                             confirmed_at=max(at, old_fx.confirmed_at),
                             observed_at=max(observed, old_fx.observed_at), **head)
                self._fixtures[fx.id] = [at, new, detail_at, detail_complete]
        if not is_detail and fixtures:
            self._declared["fixtures"] = max(self._declared.get("fixtures", 0), len(self._fixtures))

    # ------------------------------------------------------------------ výstup
    def _prune(self) -> None:
        horizon = (self._last_accept or 0.0) - _PRUNE_AGE
        self._srl = {fid: seen for fid, seen in self._srl.items() if seen >= horizon}
        for fid in [fid for fid, (seen, fx, _d, _c) in self._fixtures.items()
                    if fx.start is not None and fx.start < horizon]:
            del self._fixtures[fid]

    def collect(self) -> list[Batch]:
        self._prune()
        items = [Item.of(fx) for _seen, fx, _d, _c in self._fixtures.values()]
        health = Health(bool(self._fixtures), "ok" if self._fixtures else "syncing",
                        () if self._fixtures else ("zatiaľ žiadna spotrebovaná odpoveď",), HEALTH_TTL)
        declared = dict(self._declared) or {"fixtures": len(self._fixtures)}
        coverage = Coverage(declared, {}, False, GAPS)
        return [self._builder.build(items, health, coverage)]

    def resync(self, source: str) -> None:
        if source == SOURCE:
            self._builder.reset()

    def plan(self, now: float, peers: Sequence[Any] = ()) -> dict[str, list]:
        """{wanted, hot} pre kolektor. wanted = nerozbehnuté zápasy, ktoré potrebujú DETAIL:
        buď ho ešte žiadny nemajú (prvé stiahnutie pre sémantiku/štruktúru – čerstvý prehľad
        cien ho nenahradí, inak by po opakovanom overview wanted zostal trvalo prázdny a JS
        plánovač by sa k zvyšku nikdy nedostal), alebo ich najstaršie potvrdenie trhu dojde do
        exspirácie v horizonte `_PLAN_LEAD_SEC` (obnova aj mimo top 60). Zoradené podľa štartu;
        hot = prvých 60 podľa štartu (najbližší kandidáti surebetu). Začaté zápasy sa neplánujú.
        Časy kurzov sa plánovaním nemenia (MAX_AGE/confirmed_at ostávajú)."""
        due, upcoming = [], []
        for _seen, fx, detail_at, _c in self._fixtures.values():
            if fx.status != OPEN or (fx.start is not None and fx.start <= now):
                continue
            times = [m.confirmed_at for m in fx.markets if m.confirmed_at is not None]
            oldest = min(times) if times else fx.confirmed_at
            expired = oldest is not None and oldest + MAX_AGE <= now + _PLAN_LEAD_SEC
            if detail_at is None or expired:
                due.append(fx)
            upcoming.append(fx)
        key = lambda f: (f.start is None, f.start or 0.0, -f.confirmed_at)
        due.sort(key=key)
        upcoming.sort(key=key)
        return {"wanted": [f.id for f in due], "hot": [f.id for f in upcoming[:60]]}

    def status(self) -> dict:
        sports = Counter(fx.sport_raw for _s, fx, _d, _c in self._fixtures.values())
        return {"accepted": self._accepted, "rejected": dict(self._rejected),
                "last_accept_at": self._last_accept, "fixtures": len(self._fixtures),
                "markets": sum(len(fx.markets) for _s, fx, _d, _c in self._fixtures.values()),
                "selections": sum(len(m.selections) for _s, fx, _d, _c in self._fixtures.values()
                                  for m in fx.markets),
                "detail_fixtures": sum(1 for _s, _f, d, _c in self._fixtures.values() if d is not None),
                "complete_details": sum(1 for _s, _f, _d, c in self._fixtures.values() if c),
                "sports": dict(sports.most_common()), "filtered_srl_events": self._filtered_srl,
                "last_error": self._last_error, "site": SITE, "source": SOURCE,
                "bookmaker": INFO.bookmaker}
