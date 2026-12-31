"""CDP brána: smerovanie uploadov, trvalé stavy stránok, generácie kolekcie, plán zberu a export /odds/v1.

Zásady:
- Kurz sa do exportu dostane len cez balík `cdp_source` danej stávkovky (fail closed): Fortuna a Tipos
  majú vlastných natívnych producentov (`owned_by_native_producer`), DOM riadky Bet365 sú len telemetria
  (ceny bez potvrdenia), neznámy hostiteľ sa len počíta.
- Odmietnutie prístupu (403), limit (429), prihlásenie (401/407) a výzva (captcha/bot stránka) zastavia
  stránku trvalo: je v `plan.disabled` (automat ju nechá tak), jej zdroj sa exportuje s nepoužiteľným
  zdravím a stav prežije reštart, kým ho operátor výslovne neobnoví (`sites resume`). Nič sa neobchádza.
- Vypnutie/re-enable je nová inkarnácia kolekcie: `generation` v `sites.json` rastie pri každom prechode
  do enabled, export aj pamäť balíka sa zahodí (`drop_source` + nový `CaptureSource`), capture položky
  zberača sa pečiatkujú generáciou z posledného plánu a nesúlad brána odmietne (`stale_generation`).
  Stop/zlyhanie zberača hlási zberač sám cez `lifecycle` v `__surebet_state`; brána ho len relayuje
  aj počas vypnutia – ticho nie je dôkaz zastavenia.
- Revalidácia (C4) je dokázaná, nie hlásená: `ok` od zberača stačí iba spolu s tým, že požadované
  `market_ids`/`selection_ids` sú v store potvrdené capture prijatým až po dispatchi požiadavky
  a generácia stránky sa medzitým nezmenila. Inak `not_found`/`error`, nikdy `refreshed`.
- Bežiaca brána ani čerstvý heartbeat nie sú dôkazom zberu: použiteľnosť určuje zdroj v store
  (snapshot, kontinuita, ttl) a čerstvosť jednotlivých kurzov (`confirmed_at` + `max_age`).
"""
from __future__ import annotations

import gzip
import hmac
import importlib
import itertools
import json
import logging
import math
import os
import re
import threading
import time
import zlib
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Iterable
from urllib.parse import parse_qs, urlparse
from weakref import WeakSet

from ..bookmaker_config import load_bookmaker_config
from ..ingestion import locks, registry, wire
from ..ingestion.contract import (CLOCK_AHEAD_SEC, SNAPSHOT, Health, Market, bad_markets, batch_problems,
                                  fixture_problems, market_confirmed_at, market_confirmation_trusted)
from ..ingestion.refresh import (RefreshCoordinator, RefreshRequest, RefreshResult,
                                 STATUS_ERROR, STATUS_NOT_FOUND, STATUS_REFRESHED,
                                 STATUS_SOURCE_UNAVAILABLE, STATUS_TIMEOUT, parse_boost_payload)
from ..ingestion.store import APPLIED, OddsStore, _clone_fixture
log = logging.getLogger("surebet.cdp_gateway")

SCHEMA = "surebet-collector-status/1"
ENABLED, DISABLED, SILENT = "enabled", "disabled", "silent"
DENIALS = ("denied", "rate_limited", "auth_required", "challenge")     # zmaže ich iba `sites resume`
STATES = (ENABLED, DISABLED) + DENIALS
def _known_sites() -> tuple[str, ...]:
    """Kanonický register namiesto duplicitného zoznamu (AGENTS §2): adaptéry z registry.infos(),
    ktoré majú balík cdp_source. Natívni producenti (fortuna, tipos), monacobet a reference_only
    bet365 cdp_source nemajú, takže sa správanie existujúcich zdrojov nemení. Chance je first-class
    stránka (identita ChanceSK podľa source_budgets.json); v centrálnom režime ju registruje len
    explicitné povolenie – veto active_restriction "denied_403" enabled=true neprebije (default OFF)."""
    from importlib.util import find_spec

    sites = []
    for key in sorted(registry.infos()):
        try:
            if find_spec(f"surebet.bookmakers.{key}.cdp_source") is not None:
                sites.append(key)
        except (Exception, SystemExit) as exc:
            log.error("%s: CDP discovery failed (%s)", key, type(exc).__name__)
    return tuple(sites)


KNOWN_SITES = _known_sites()
# Hlásenie zberača `__surebet_blocked` {status} -> stav; čokoľvek iné = odmietnutý prístup (fail closed).
BLOCKED = {"403": "denied", "429": "rate_limited", "401": "auth_required", "407": "auth_required",
           "login": "auth_required", "auth": "auth_required", "challenge": "challenge", "captcha": "challenge",
           "redirect": "denied"}       # presmerovanie API (údržba/prihlásenie) = odmietnutie trasy, nie ponuka
SILENT_SEC = 120.0              # povolená stránka bez jediného uploadu/stavu = zberač nebeží
PUMP_SEC = 1.0
PLAN_CACHE_SEC = 5.0
MAX_BODY = 32 * 1024 * 1024     # prijaté (zabalené) telo; 30× najväčšia položka ≈ 17 MiB gzip
MAX_JSON = 96 * 1024 * 1024     # rozbalené telo (gzip bomba); 30× najväčšia položka ≈ 70 MiB JSON
MAX_NODES = 2_000_000           # JSON uzly (čiarky+zátvorky): najhustejšie dáta ~96 B/uzol → ~190 MB na parsovanie
MAX_ITEMS = 200
READ_TIMEOUT_SEC = 30.0         # pomalý/nedokončený upload nedrží vlákno donekonečna
MAX_UPLOADS = 8                 # globálny strop súbežných POST (2× pre každú aktívnu stávkovku + rezerva)
MAX_UPLOADS_PER_SITE = 2        # per-bookmaker strop súbežných POST: jeden zdroj nevyčerpá sloty ostatných
MAX_PARSE = 2                   # strop súbežných ŤAŽKÝCH parsovaní (pamäťová poistka: 2 × ~310 MB < 1 GiB)
MAX_NORMAL_PARSE_PER_SITE = 1   # garantovaný parse slot na stávkovku pre bežné/malé dávky (0 hladovania)
HEAVY_BODY_BYTES = 512 * 1024   # zabalené telo > 512 KiB = ťažká dávka pod MAX_PARSE
HEAVY_DECOMPRESSED_BYTES = 4 * 1024 * 1024  # rozbalené telo > 4 MiB = ťažká dávka pod MAX_PARSE (gzip bomba)
MARKER_BYPASS_BYTES = 4096      # malé kontrolné hlásenia (<= 4 KiB, napr. __surebet_blocked) majú vlastnú rezervu
FUTURE_SEC = 5.0
MAX_STATE_BYTES = 16384
NATIVE = {"ifortuna.sk": "fortuna", "etipos.sk": "tipos"}           # vlastní natívni producenti
GEN_KEY = "generation"          # kľúč na ROOT uploadu aj v pláne: inkarnácia kolekcie stránky
MAX_REVIEW_ROWS = 25            # market_review dôkazy v /api/status (Review Queue sync v Inspectore)
MAX_REVIEW_BYTES = 8192
MAX_VERIFY_PER_SITE = 5         # strop čakajúcich revalidácií doručených zberačovi naraz (C4 §3c)
TELEMETRY = {"bet365.com": "bet365_dom", "365365104.com": "bet365_dom"}
TELEMETRY_SITE = "bet365"      # DOM automatu Bet365 sa neexportuje, ale jeho odmietnutie prístupu sa ukladá trvalo
# Pomocný kanál -> stránka, ktorej slúži (legacy mechanizmus; testy ho cvičia na „chance“). Chance.sk
# je OD tohto PR first-class stránka v KNOWN_SITES: keď je registrovaná, aux záznam sa neregistruje
# (inač by meno „chance“ kolidovalo so stránkou v sites.json a disabled() by via rodiča Tipsport
# vypínal aj Chance – pozri registráciu AUX a disabled()). Kým Chance stránka nie je povolená, legacy
# aux kanál funguje ako doteraz (data na host chance.sk odmieta aux_not_exported – fail closed).
AUX = {"chance.sk": ("chance", "tipsport")}
MARKERS = ("/__surebet_blocked", "/__surebet_state", "/__surebet_traffic")
MAX_TRAFFIC_AUTOMATS = 4        # počítadlá prenosu (traffic.mjs) na stránku a automat
MAX_AUTOMATS = 64
MAX_HOST_CACHE = 256
_MISSING = object()
STALE_LIFECYCLE_PHASES = ("paused", "recovering", "reconnecting", "lost")   # nike_lifecycle mimo aktívneho zberu
_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,32}\Z")
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z")
_REVOKE_PREFIX = "revoke:"


def _is_finite_number(v: Any) -> bool:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return False
    try:
        return math.isfinite(v)
    except OverflowError:
        return False


def _reject_json_constant(val: str) -> Any:
    raise ValueError(f"neplatná JSON konštanta {val!r}")


def _strict_json_loads(raw: bytes | str) -> Any:
    return json.loads(raw, parse_constant=_reject_json_constant)


def _generation_fenced(mod: ModuleType) -> bool:
    """Data and current collector markers require a grant for this producer episode."""
    return bool(getattr(mod, "GENERATION_FENCED_MARKERS", False))


def _fixture_market_expiry(fx: Any, now: float, moves: dict[str, float] | None = None) -> float:
    """Najneskoršia expirácia čerstvého ponúkaného trhu zápasu (0 = žiadny použiteľný dôkaz).
    Len predzápasové otvorené zápasy a len skutočné pečiatky trhov: kurzy začatého/zatvoreného
    zápasu prematch zdroj neozdravujú, expirácia je capovaná štartom udalosti."""
    if fx.status != "open" or fx.live or (fx.start is not None and fx.start <= now):
        return 0.0
    expiry = 0.0
    for m in fx.markets:
        if m.status != "open" or not any(s.offered for s in m.selections):
            continue
        at, _prov = market_confirmed_at(fx, m, strict=True)
        if moves is not None:
            # Ako OddsStore: iba vopred známy trh s vlastnou pečiatkou a posun dopredu.
            stamp = moves.get(m.id)
            if stamp is None or m.confirmed_at is None or at is None or stamp <= at:
                continue
            at = stamp
        if at is not None and at <= now + CLOCK_AHEAD_SEC:
            expiry = max(expiry, at + (m.max_age if m.max_age is not None else fx.max_age))
    if expiry and fx.start is not None:
        expiry = min(expiry, fx.start)
    return expiry


def _parse_http_url(url_str: str) -> tuple[str, str] | None:
    """Rýchle rozdelenie bežnej http(s) URL na `(host, path)` s pádom na `urlparse` pre okrajové tvary."""
    scheme, sep, rest = url_str.partition("://")
    if (sep and (scheme == "https" or scheme == "http") and url_str.isascii()
            and ";" not in rest and " " not in url_str and "\t" not in url_str
            and "\n" not in url_str and "\r" not in url_str):
        slash = rest.find("/")
        netloc = rest if slash < 0 else rest[:slash]
        if (netloc and ":" not in netloc and "@" not in netloc and "[" not in netloc
                and "]" not in netloc and "?" not in netloc and "#" not in netloc):
            path = "" if slash < 0 else rest[slash:]
            if "?" in path:
                path = path.split("?", 1)[0]
            if "#" in path:
                path = path.split("#", 1)[0]
            return netloc.lower(), path
    try:
        url = urlparse(url_str)
        url.port        # neplatný port vyhodí ValueError
    except ValueError:
        return None
    host = (url.hostname or "").lower()
    if url.scheme not in ("http", "https") or not host:
        return None
    return host, url.path


def _host_in(host: str, suffixes: Iterable[str]) -> str | None:
    for s in suffixes:
        if host == s or host.endswith("." + s):
            return s
    return None


def _bounded(data: Any) -> Any:
    """Stav/heartbeat zberača do statusu – nanajvýš MAX_STATE_BYTES, inak len značka."""
    try:
        return data if len(json.dumps(data, ensure_ascii=False, allow_nan=False, default=str)) <= MAX_STATE_BYTES \
            else {"_truncated": True}
    except (TypeError, ValueError, RecursionError):
        return {"_invalid": True}

def _bounded_package(pkg: Any) -> Any:
    """`CaptureSource.status()` do /api/status. Dôkazy `market_review`/`review_evidence` musia prejsť
    aj keby zvyšok statusu presiahol strop: Review Queue sync v Inspectore ich číta z `package` a celkové
    `_truncated` by ich potichu zahodilo. Riadky sa orezávajú z konca (dôkazy sú zoradené podľa dopadu)
    a počet zahodených je viditeľný; ostatné kľúče drží bežná hranica MAX_STATE_BYTES nezávisle."""
    if not isinstance(pkg, dict):
        return _bounded(pkg)
    rows = pkg.get("market_review") or pkg.get("review_evidence")
    rest = _bounded({k: v for k, v in pkg.items() if k not in ("market_review", "review_evidence")})
    out = dict(rest) if isinstance(rest, dict) else {}
    if isinstance(rows, list) and rows:
        kept, used = [], 0
        for row in rows:
            try:
                cell = json.dumps(row, ensure_ascii=False, allow_nan=False, default=str)
            except (TypeError, ValueError, RecursionError):
                continue
            if len(kept) >= MAX_REVIEW_ROWS or used + len(cell) > MAX_REVIEW_BYTES:
                break
            kept.append(row)
            used += len(cell)
        out["market_review"] = kept                   # jediný kľúč: sync číta market_review
        if len(rows) > len(kept):
            out["market_review_dropped"] = len(rows) - len(kept)
    return out


def _keep_traffic(store: dict, automat: str, at: float, data: Any) -> None:
    """Najnovšie kumulatívne počítadlá prenosu automatu (história a prírastky sú v Inspectore)."""
    if not isinstance(data, dict):
        return
    prev = store.get(automat)
    if prev is None or prev[0] <= at:
        store[automat] = (at, _bounded(data))
    while len(store) > MAX_TRAFFIC_AUTOMATS:
        del store[min(store, key=lambda k: store[k][0])]


def _traffic_view(store: dict) -> dict:
    return {a: d for a, (_, d) in store.items()}


class StatesCorrupt(ValueError):
    """`sites.json` sa nedá platne načítať – nič sa do neho nezapisuje, kým ho operátor neopraví."""


class SiteStates:
    """Trvalé stavy stránok `<state-dir>/sites.json` (atómový zápis, flock, načítanie pri zmene mtime).

    Zapisuje brána (blokovanie hlásené zberačom, CAS registrácia epizód) aj operátor (CLI `sites`);
    chýbajúca stránka = enabled. Každá zmena je kontrola-a-zápis pod zámkom súboru (`allowed_from`,
    CAS `claim_generation`), aby sa súbežné rozhodnutia neprepísali. Autorita generácií je tu:
    `generation` rastie pri prechode DO enabled a pri každom novom udelení epizódy; `claims` viaže
    aktuálnu generáciu na token epizódy, ktorá si ho vyziadala – len položky s generáciou udeleného
    grantu prejdú striktným fencingom. Zápis je read-modify-write surového súboru: nedotknuté stránky,
    neznáme polia aj nevalidné položky sekcií ostávajú doslova. Starší zápis môže prísť o
    generácie; opravujú sa iba čísla starších stránok, nikdy nie hlavy ani granty Niké/Stake."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time):
        self.path, self._clock = Path(path), clock
        self._lock = threading.RLock()
        self._mtime: int | None = None
        self._sites: dict[str, dict] = {}
        self._gen: dict[str, int] = {}
        self._claims: dict[str, dict] = {}      # site -> {"generation", "claim"}: grant epizódy z CAS registrácie
        self._extra: dict = {}                  # neznáme top-level kľúče súboru (cudzie rozšírenia) – zapisujú sa späť
        self._gen_raw: dict = {}                # surové položky generations/claims, ktoré neprešli validáciou
        self._claims_raw: dict = {}             # (zapisujú sa späť nezmenené – žiadna cesta nesmie zahodiť cudzie dáta)
        self._volatile: dict[str, dict] = {}    # odmietnutia, ktoré sa nepodarilo uložiť (platia do reštartu)
        self._bad_mtime: int | None = None
        self._raw_sites: dict = {}
        try:
            self.reload(strict=True)
        except StatesCorrupt as e:
            raise SystemExit(f"{self.path}: poškodený súbor stavov ({e}) – oprav ho alebo zmaž") from None


    def reload(self, strict: bool = False, *, force: bool = False) -> None:
        with self._lock:
            try:
                mtime = self.path.stat().st_mtime_ns
            except FileNotFoundError:
                self._raw_sites, self._sites, self._mtime = {}, {}, None
                self._gen = {k: g for k, g in self._gen.items() if k not in ("stake", "nike") and k not in self._claims}
                self._claims = {}
                self._extra, self._gen_raw, self._claims_raw = {}, {}, {}
                return
            if not force and mtime == self._mtime:
                return
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("sites"), dict):
                    raise ValueError("očakávam {\"version\": 1, \"sites\": {...}}")
            except (OSError, ValueError) as e:
                if strict:
                    raise StatesCorrupt(str(e)) from None
                if mtime != self._bad_mtime:     # raz na verziu súboru, nie každú sekundu
                    self._bad_mtime = mtime
                    log.error("%s: poškodený súbor stavov (%s), ponechávam predošlé stavy", self.path, e)
                return
            sites = {}
            for name, s in data["sites"].items():
                s = s if isinstance(s, dict) else {}
                if s.get("state") not in STATES:        # neznámy stav nikdy neznamená „povolené"
                    s = {**s, "state": DISABLED, "reason": f"neznámy stav {s.get('state')!r} v súbore"}
                sites[str(name)] = s
            gen: dict[str, int] = {}
            gens = data.get("generations") or {}
            gen_raw: dict = {}
            if isinstance(gens, dict):                      # rozbitá generácia jednej stránky nie je corrupt,
                for name, g in gens.items():                # len sa ignoruje (nová stránka by chybala tiež) –
                    if isinstance(g, int) and not isinstance(g, bool) and g >= 0:   # surová hodnota sa zapisuje späť
                        gen[str(name)] = g
                    else:
                        gen_raw[str(name)] = g
            claims: dict[str, dict] = {}
            raw_claims = data.get("claims") or {}
            claims_raw: dict = {}
            if isinstance(raw_claims, dict):                # rozbitý grant sa ignoruje: replikované CAS sa tak
                for name, c in raw_claims.items():          # nesmie spárovať – zlyhá konfliktom, nie zápisom
                    if isinstance(c, dict) and isinstance(c.get("generation"), int) \
                            and not isinstance(c.get("generation"), bool) and c["generation"] >= 1 \
                            and isinstance(c.get("claim"), str):
                        claims[str(name)] = dict(c)     # celý záznam vrátane neznámych polí – píše sa späť nezmenený
                    else:
                        claims_raw[str(name)] = c
            extra = {k: v for k, v in data.items() if k not in ("version", "sites", "generations", "claims")}
            lost = {k: g for k, g in self._gen.items()
                    if k not in ("stake", "nike") and k not in self._claims and k not in claims
                    and k not in gen_raw and g > gen.get(k, 0)}
            gen.update(lost)
            self._raw_sites = data["sites"]
            self._sites, self._mtime, self._gen, self._claims = sites, mtime, gen, claims
            self._extra, self._gen_raw, self._claims_raw = extra, gen_raw, claims_raw
            if lost and not strict:
                # Pod zámkom znova čítaj súbor: medzi detekciou straty a opravou mohol pribudnúť cudzí zákaz.
                import fcntl
                try:
                    with open(self.path.with_suffix(".lock"), "a") as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX)
                        self.reload(strict=True, force=True)
                        self._write_locked(self._raw_sites, self._gen, self._claims, lock)
                        self.reload(force=True)
                except (StatesCorrupt, OSError) as e:
                    log.error("%s: oprava stratených generácií zlyhala (%s), ponechávam stavy v pamäti",
                              self.path, e)

    def generation(self, site: str) -> int:
        """Aktuálna inkarnácia kolekcie stránky; nikdy neklesá (0 pre stránku bez záznamu)."""
        with self._lock:
            return self._gen.get(site, 0)

    def claimed(self, site: str) -> bool:
        """Je aktuálna generácia udelená epizóde cez CAS registráciu? Bez grantu (počiatočná 0 ani bump
        z re-enable operátora ho nemajú) položky striktným stránkam neprejdú – taká generácia nemá producenta."""
        with self._lock:
            c = self._claims.get(site)
            return c is not None and c["generation"] == self._gen.get(site, 0)

    def claim_generation(self, site: str, previous: int, claim: str) -> tuple[str, int]:
        """Compare-and-swap registrácia epizódy pod zámkom súboru (perzistovaný grant +1).

        Výsledok: ("advanced", g) – táto požiadavka udelila grant previous+1 (atomicky, raz);
        ("replayed", g) – identický replay vlastníka (rovnaké previous aj claim), nič sa nezapisuje;
        ("conflict", g) / ("not_enabled", g) / ("inconsistent", g) – nič sa nezapisuje: iný
        nárokovateľ, nesediacie previous, nepovolená/odmietnutá stránka (vrátane neuloženého
        odmietnutia v pamäti – žiadne vzkriesenie disable ani denial epizódy, ani replay) alebo
        rozbité generačné sekcie pri existujúcom grante. Číta sa vždy čerstvo pod flock –
        žiadna rotácia z pred-refresh pamäte; zápisom sa nenormalizuje nič z cudzích sekcií."""
        import fcntl
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            with open(self.path.with_suffix(".lock"), "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                self.reload(strict=True, force=True)
                cur = self._gen.get(site, 0)
                receipt = self._claims.get(site)
                if self.get(site)["state"] != ENABLED:   # volatile-aware: neuložené denial blokuje aj replay
                    return "not_enabled", cur            # vypnutá/zamietnutá stránka nemá živú epizódu – grant sa neudelí
                # Nečitateľný stav nie je prvý štart: opätovné vydanie čísla by pustilo starú kartu.
                if site in self._gen_raw or site in self._claims_raw or (receipt and receipt["generation"] > cur):
                    return "inconsistent", cur
                if receipt is not None and receipt["generation"] == cur \
                        and receipt["generation"] == previous + 1 and receipt["claim"] == claim:
                    return "replayed", cur           # stratená odpoveď vlastníka: potvrdzuje sa, nikdy sa neprepisuje
                if cur != previous:
                    return "conflict", cur           # stale/mismatch: iný nárokovateľ nikdy nepokračuje v cudzej epizóde
                active = receipt is not None and receipt["generation"] == cur
                if site == "nike":
                    # Niké rotates directly on target replacement; Stake first revokes its owned head.
                    if claim.startswith(_REVOKE_PREFIX):
                        return "conflict", cur
                elif claim.startswith(_REVOKE_PREFIX):
                    # Revokácia je viazaná na vlastníctvo: token nesie grant, ktorý odvoláva (revoke:<claim>).
                    # Bez zhody s udeleným grantom hlavy nezasiahne – cudzia revokácia nikdy nezabije epizódu.
                    if not (active and receipt["claim"] == claim[len("revoke:"):]):
                        return "conflict", cur
                elif active:
                    # Hlava nesie cudzí živý grant: posunúť ju bootstrapom = ukradnúť epizódu víťazovi
                    # (zberateľ so strateným/malformed záznamom by inak strčil víťaza len čerstvým plánom).
                    return "conflict", cur
                elif cur == 0 and site not in self._gen:
                    # Chýbajúci súbor, chýbajúca položka generácie ani zmazaná sekcia NIE JE prvý štart:
                    # tichý bootstrap 0→1 by vzkriesil historicky odvolanú generáciu 1. Inicializáciu píše
                    # výlučne operátor cez `sites enable` (explicitná 0 v sekcii), nie klient.
                    return "inconsistent", cur
                gens = dict(self._gen)
                gens[site] = previous + 1
                claims = dict(self._claims)
                if claim.startswith("revoke:"):
                    # Revokačný posun hlavy NIE JE grant epizódy: hlava zostane NEUDELENÁ, aby sa zberateľ
                    # po vlastnom odvolaní obnovil bootstrapom (nie trvalým konfliktom). Replay revokácie je
                    # moot conflict – generácia je mŕtva tak či tak, čo je jediná potrebná záruka.
                    claims.pop(site, None)
                else:
                    claims[site] = {"generation": previous + 1, "claim": claim}
                self._write_locked(self._raw_sites, gens, claims, lock)
                self.reload(force=True)
                return "advanced", previous + 1

    def get(self, site: str) -> dict:
        with self._lock:
            s = self._volatile.get(site) or self._sites.get(site) or {}
            return {"state": s.get("state", ENABLED), "reason": s.get("reason"), "since": s.get("since"), "by": s.get("by")}

    def state_value(self, site: str) -> str:
        with self._lock:
            s = self._volatile.get(site) or self._sites.get(site)
            return s.get("state", ENABLED) if s is not None else ENABLED

    def state_and_reason(self, site: str) -> tuple[str, str | None]:
        with self._lock:
            s = self._volatile.get(site) or self._sites.get(site)
            return (s.get("state", ENABLED), s.get("reason")) if s is not None else (ENABLED, None)

    def gate_check(self, site: str) -> tuple[int, bool, str]:
        with self._lock:
            gen = self._gen.get(site, 0)
            c = self._claims.get(site)
            is_claimed = c is not None and c["generation"] == gen
            s = self._volatile.get(site) or self._sites.get(site)
            st = s.get("state", ENABLED) if s is not None else ENABLED
            return gen, is_claimed, st

    def all(self) -> dict[str, dict]:
        with self._lock:
            return {k: self.get(k) for k in {**self._sites, **self._volatile}}

    def hold(self, site: str, state: str, reason: str | None, by: str) -> None:
        """Odmietnutie len v pamäti (súbor sa nedá zapíť): stránka ostane zastavená aspoň do reštartu.

        Prvé neuložené odmietnutie sa neprepisuje (neskoršie 429 neprepíše prvé 403). Rozhoduje pamäť, nie
        posledný načítaný obsah poškodeného súboru: obnova zálohy bez stránky ho inak potichu zrušila."""
        with self._lock:
            if site not in self._volatile:
                self._volatile[site] = {"state": state, "reason": f"{reason} (neuložené – sites.json)", "raw": reason,
                                        "since": round(self._clock(), 3), "by": by}

    def unsaved(self, site: str) -> tuple[str, str | None, str] | None:
        """Podržané neuložené odmietnutie (stav, pôvodný dôvod, autor) – po oprave súboru sa uloží práve ono."""
        with self._lock:
            v = self._volatile.get(site)
            return (v["state"], v["raw"], v["by"]) if v else None

    def persisted_block(self, site: str) -> bool:
        """Drží súbor odmietnutie (nie enabled/disabled)? Potom je pamäťový `hold` zbytočný a zahodí sa."""
        with self._lock:
            if (self._sites.get(site) or {}).get("state", ENABLED) in (ENABLED, DISABLED):
                return False
            self._volatile.pop(site, None)
            return True

    def _write_locked(self, sites: dict, gens: dict, claims: dict, lock) -> None:
        """Atómový prepis sites.json pod držaným flock zámkom; všetky sekcie sa zapisujú naraz,
        aby ich žiadna cesta neprepla (generácie a granty musia prežiť aj operátorský sites enable).
        Neznáme top-level kľúče a surové nevalidné položky sekcií sa zapisujú späť nezmenené –
        zapisovacia cesta nikdy nezahodí dáta, ktoré sama nečíta. fsync súboru + fsync adresára po
        os.replace: atomický (rename) aj trvalý (prežije pád hosta) zápis."""
        payload = dict(self._extra)
        payload.update({"version": 1, "sites": sites,
                        "generations": {**self._gen_raw, **gens},
                        "claims": {**self._claims_raw, **claims}})
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(json.dumps(payload, ensure_ascii=False, indent=1))
                f.flush()
                os.fsync(f.fileno())
            if os.geteuid() == 0:   # operátor ako root: súbor musí ostať čitateľný pre používateľa brány
                owner = os.stat(self.path.parent)
                os.chown(tmp, owner.st_uid, owner.st_gid)
                os.chown(lock.name, owner.st_uid, owner.st_gid)
            os.replace(tmp, self.path)
            dirfd = os.open(self.path.parent, os.O_RDONLY)      # rename je atomický; fsync adresára ho robí trvalým
            try:
                os.fsync(dirfd)
            finally:
                os.close(dirfd)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def set(self, site: str, state: str, reason: str | None, by: str,
            allowed_from: Iterable[str] | None = None, *, expected_row: dict | None = None,
            expected_generation: int | None = None) -> bool:
        """Zapíše stav, ak je terajší stav v `allowed_from` (None = z ľubovoľného); inak vráti False.

        Pod zámkom sa súbor načíta striktne: poškodený súbor vyhodí `StatesCorrupt` a nič sa neprepíše."""
        if state not in STATES:
            raise ValueError(f"neznámy stav {state!r}")
        import fcntl
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            with open(self.path.with_suffix(".lock"), "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                self.reload(strict=True, force=True)
                # Rozhoduje stav v súbore (ten sa prepisuje), nie neuložený `hold` v pamäti: po oprave súboru sa tak
                # zopakované odmietnutie uloží bez reštartu brány.
                prev_state = (self._sites.get(site) or {}).get("state", ENABLED)
                if expected_row is not None and self._raw_sites.get(site) != expected_row:
                    return False
                if expected_generation is not None and self._gen.get(site) != expected_generation:
                    return False
                if allowed_from is not None and prev_state not in tuple(allowed_from):
                    return False
                sites = dict(self._raw_sites)
                if state == ENABLED:
                    sites.pop(site, None)
                else:
                    sites[site] = {"state": state, "reason": reason, "since": round(self._clock(), 3), "by": by}
                # Generácia rastie iba pri prechode DO enabled: počas nepovolenej epizódy capture neprejde
                # stavovou bránou a po re-enable sa pre-revoke položky odlíšia od novej inkarnácie. Počas
                # vypnutej epizódy je tak aktuálna generácia == generácia ukončenej kolekcie (korelácia stop ACK).
                # Bump z re-enable NIE je grant: epizóda si ho musí vyziadať CAS registráciou (generácia sa posunie znovu).
                gens = dict(self._gen)
                if state == ENABLED and site not in gens:
                    # Explicitná inicializácia operátorom: súbor nesie dôkaz prvého použitia (0, neudelená),
                    # chýbajúca položka by bola neodlíšiteľná od straty sekcie – CAS z nej odmietne bootstrap.
                    # Zápis ide pred prípadným bumpom prechodu: prvý disable+enable cyklus panenskej stránky
                    # tak stále zmení generáciu (0→1) a invalidate zostane zachovaná.
                    gens[site] = 0
                if state == ENABLED and prev_state != ENABLED:
                    gens[site] = gens.get(site, 0) + 1
                self._write_locked(sites, gens, dict(self._claims), lock)
                self._volatile.pop(site, None)
                self.reload(force=True)
        return True

@dataclass
class _Site:
    name: str
    module: ModuleType
    source: Any                         # cdp_source.CaptureSource
    contact_at: float | None = None
    accepted: int = 0
    rejected: Counter = field(default_factory=Counter)
    last_accept_at: float | None = None
    collector_state: Any = None
    collector_state_at: float | None = None
    lifecycle: dict | None = None          # posledný hlásený cyklus zberača (phase/generation/at), relay pre Inspector
    disabled_contacts: int = 0             # data uploady prijaté počas aktuálnej nepovolenej epizódy (leak signal)
    disabled_contact_at: float | None = None
    enabled_seen: bool | None = None       # posledná známa povolenosť zo súboru stavov (detekcia prechodov)
    gen_seen: int = -1                     # posledná známa generácia zo súboru stavov (detekcia inkarnácie)
    capture_blocked: bool = False           # zlyhala výmena zdroja s povinnou epochou
    collector_state_gen: int | None = None  # root generácia uploadu posledného prijatého __surebet_state
    last_accepted_capture_at: float | None = None  # captured_at poslednej prijatej položky (len telemetria)
    fresh_exp: dict = field(default_factory=dict)      # fixture_id -> najneskoršia expirácia čerstvého trhu
    fresh_fixtures: dict = field(default_factory=dict)  # odkazy na validované zápasy aj počas pauzy
    fresh_smax: float = 0.0                            # max(fresh_exp.values()) – strop čerstvosti zdroja
    fresh_min_exp: float = math.inf                    # min(fresh_exp.values()) – rýchly test expirácie
    traffic: dict = field(default_factory=dict)     # automat -> (captured_at, surebet-traffic/1)
    error: str | None = None
    # Per-site zámok a cache plánu (R20 Objective 1): ťažký accept/collect/plan jednej stávkovky
    # nikdy neblokuje ostatné. Striktné poradie zámkov: site.lock -> source._lock (a site.lock -> _lock -> _control_lock).
    lock: threading.RLock = field(default_factory=threading.RLock)
    plan_gen: int = 0
    plan_at: float = -math.inf
    plan_built_at: float = -math.inf
    plan_frag: dict[str, Any] | None = None
    plan_overlap_key: tuple[str | None, int | None] | None = None


@dataclass
class _Aux:
    """Pomocný kanál (Chance): nie je samostatná stávkovka, jeho položky idú pod rodičovskú stránku."""
    host: str
    parent: str
    contact_at: float | None = None
    items: int = 0
    rejected: Counter = field(default_factory=Counter)
    collector_state: Any = None
    collector_state_at: float | None = None
    traffic: dict = field(default_factory=dict)


@dataclass
class _Automat:
    last_contact_at: float | None = None
    last_upload_at: float | None = None
    uploads: int = 0
    items: int = 0
    heartbeat: Any = None
    version: str | None = None


_LIFECYCLE_PHASES = ("running", "stopping", "stopped", "incomplete")


def _lifecycle_report(site: str, data: Any, now: float) -> dict | None:
    """`data.lifecycle` z `__surebet_state` -> relay pre Inspector; None = žiadne/neplatné hlásenie."""
    if not isinstance(data, dict):
        return None
    rep = data.get("lifecycle")
    if not isinstance(rep, dict):
        return None
    phase = rep.get("phase")
    gen, at = rep.get("generation"), rep.get("at")
    if rep.get("site") != site or phase not in _LIFECYCLE_PHASES:
        return None
    if gen is not None and (isinstance(gen, bool) or not isinstance(gen, int) or gen < 0):
        return None
    if not _is_finite_number(at):
        return None
    out = {"site": site, "phase": phase, "generation": gen, "at": float(at), "reported_at": round(now, 3)}
    detail = rep.get("detail")
    if isinstance(detail, str) and detail:
        out["detail"] = detail[:120]
    return out


@dataclass(slots=True)
class _RefreshBudget:
    end: float
    phase: str = "gateway"

    def remaining(self) -> float:
        return max(0.0, self.end - time.monotonic())

    def wait_inflight(self, event: threading.Event) -> bool:
        self.phase = "inflight"
        return event.wait(self.remaining())


class _PeerFixtures(Sequence):
    """Bez-kopírový pohľad cudzích zápasov pre CaptureSource.plan."""
    __slots__ = ("_groups", "_len")

    def __init__(self, groups: tuple[tuple[Any, ...], ...]) -> None:
        self._groups = groups
        self._len = sum(len(g) for g in groups)

    def __len__(self) -> int:
        return self._len

    def __iter__(self):
        return itertools.chain.from_iterable(self._groups)

    def __getitem__(self, idx):
        if isinstance(idx, slice):
            return [f for g in self._groups for f in g][idx]
        n = self._len
        if idx < 0:
            idx += n
        if not 0 <= idx < n:
            raise IndexError(idx)
        for g in self._groups:
            lg = len(g)
            if idx < lg:
                return g[idx]
            idx -= lg
        raise IndexError(idx)


class Gateway:
    def __init__(self, sites: Iterable[str], state_dir: str | Path, clock: Callable[[], float] = time.time,
                 lock_dir: str | None = None, modules: dict[str, ModuleType] | None = None,
                 overlap: Any = None):
        self._clock = clock
        self.started_at = clock()
        self.store = OddsStore(clock)
        self.states = SiteStates(Path(state_dir) / "sites.json", clock)
        self._lock = threading.RLock()
        # Krátka priechodná brána pre pump (kompatibilita s testami, nikdy sa nedrží cez site.source.*).
        self._data_gate = threading.Lock()
        self._automats_lock = threading.Lock()  # touch pri verify nesmie čakať na accept/collect
        self._plan_lock = threading.Lock()      # iba prijatie do spoločného výpočtu; nikdy počas čakania
        self._planning: Future[dict] | None = None
        self._control_lock = threading.RLock()  # verify načítava sites.json aj bez zámku brány
        self._boosts_lock = threading.Lock()    # listový zámok pre _boosts (nikdy neblokuje inú stávkovku)
        self.sites: dict[str, _Site] = {}
        self._bookmaker_to_site: dict[str, str] = {}
        self.aux: dict[str, _Aux] = {}              # chance: kontakt a stav pomocného kanála
        self.automats: dict[str, _Automat] = {}
        self.telemetry: dict[str, dict] = {}
        self.unrouted: Counter = Counter()
        self._disconnect_lock = threading.Lock()
        self._refresh_disconnects = 0
        self._admission: _UploadAdmission | None = None
        self.overlap = overlap
        self._host_site: dict[str, str | None] = {}
        self._overlap_cached_snap: Any = None
        self._overlap_cached: dict[str, dict[str, Any]] = {}
        self._boosts: dict[str, dict[str, float]] = {}
        self._verify_cond = threading.Condition()
        self._pending_verifies: dict[str, dict[str, Any]] = {}
        self._refresh_coordinator = RefreshCoordinator(clock=clock)
        self._plan: dict | None = None
        self._plan_disabled: list[str] = []
        self._plan_at = -math.inf
        self._plan_built_at = -math.inf
        self._plan_overlap: dict = {}
        self._plan_gen = 0                          # zvýši ho ingest/odmietnutie: plán zložený popri ňom nie je aktuálny
        central = load_bookmaker_config()
        self._centrally_disabled = central.disabled_keys()
        # A missing package also disappears from KNOWN_SITES. Keep its collector
        # disabled in the plan; passive telemetry has no CaptureSource by design.
        self._missing_sites = {
            name for name, book in central.bookmakers.items()
            if book.mode == "cdp" and name not in KNOWN_SITES and name != TELEMETRY_SITE
        }
        # Chance (nový zdroj) sa spustí LEN s výslovne povolenou centrálou: legacy permits() vráti
        # True aj pre chance napriek statickému veto "denied_403" v source_budgets.json, preto
        # legacy režim chance NIKDY neregistruje (ani pri --sites chance). Politika existujúcich
        # zdrojov sa nemení; veto denied_403 sa neuvoľňuje.
        chance_permitted = (central.authoritative_source == "bookmakers.json"
                            and "chance" in central.bookmakers and central.permits("chance")
                            and central.get("chance").mode == "cdp")
        if central.authoritative_source == "bookmakers.json":
            self._bookmakers = {name: central.get(name).bookmaker for name in KNOWN_SITES
                                if name in central.bookmakers}
            sites = KNOWN_SITES
        else:
            self._bookmakers = {}
        for name in sites:
            if name == "chance" and not chance_permitted:
                continue                 # bez povolenej centrály sa Chance nespustí (fail closed)
            mod = (modules or {}).get(name)
            info = registry.infos().get(name)
            # Injected standalone sources have no registry or budget. Never let
            # module injection override the policy for a real bookmaker.
            standalone = (mod is not None and info is None and name not in KNOWN_SITES
                          and name not in central.bookmakers and name not in registry.discovery_errors())
            if not standalone:
                if name not in KNOWN_SITES or info is None or name not in central.bookmakers:
                    log.error("%s: missing CDP package or budget", name)
                    continue
                if not central.permits_adapter(name) or central.get(name).mode != "cdp":
                    continue
            try:
                if mod is None:
                    mod = importlib.import_module(f"surebet.bookmakers.{name}.cdp_source")
                if mod.SITE != name or not isinstance(mod.SOURCE, str) or not mod.SOURCE:
                    raise ValueError
                src = self._new_source(mod)
                bookmaker = src.info.bookmaker
                if not isinstance(bookmaker, str) or not bookmaker:
                    raise ValueError
                if not standalone and (
                        not isinstance(mod.HOSTS, (tuple, list)) or not mod.HOSTS
                        or not all(isinstance(host, str) and host for host in mod.HOSTS)
                        or not all(callable(getattr(src, method, None))
                                   for method in ("accept", "collect", "resync", "plan", "status"))):
                    raise ValueError
                if name not in (modules or {}) and (src.info != info or bookmaker != central.get(name).bookmaker):
                    raise ValueError
            except (Exception, SystemExit) as exc:
                log.error("%s: CDP source unavailable (%s)", name, type(exc).__name__)
                continue
            locks.hold(bookmaker, "prematch", lock_dir)
            self.sites[name] = _Site(name, mod, src)
            self._bookmaker_to_site[name] = name
            self._bookmaker_to_site[bookmaker] = name
            if getattr(mod, "PERSIST_STRUCTURE", False) or getattr(mod, "REQUIRES_CAPTURE_EPOCH", False):
                self.sites[name].gen_seen = self.states.generation(name)
        for host, (aux, parent) in AUX.items():
            # First-class stránka s rovnakým menom má prednosť: legacy aux kanál sa neregistruje,
            # inak by zdieľal riadok sites.json so stránkou a via rodiča by ovplyvňoval jej stav
            # (izolácia Chance od Tipsportu). Kým stránka nie je registrovaná, aux funguje ako doteraz.
            if aux in self.sites:
                continue
            if parent in self.sites and aux not in self._centrally_disabled:
                self.aux[aux] = _Aux(host, parent)
        # Najviac jeden C4 worker na stránku. Po timeoute smie zaniknúť čakateľ,
        # posledný ACK však držíme aj bez neho, aby sa prijatá dávka vždy spracovala.
        self._refresh_workers = ThreadPoolExecutor(
            max_workers=max(4, len(self.sites) or 1),
            thread_name_prefix="cdp-refresh",
        )
        self._pump_lock = threading.Lock()
        self._refresh_pumps: dict[str, Future[None]] = {}
        self._pump_waiters: dict[str, WeakSet[Future[None]]] = {}

    def _new_source(self, mod: ModuleType) -> Any:
        if getattr(mod, "PERSIST_STRUCTURE", False) and self.states.get(mod.SITE)["state"] == ENABLED:
            return mod.CaptureSource(clock=self._clock, state_dir=self.states.path.parent,
                                     generation=self.states.generation(mod.SITE))
        return mod.CaptureSource(clock=self._clock)

    # ------------------------------------------------------------------ stav stránok

    def _sync_site_locked(self, site: _Site, *, reload_states: bool = True) -> None:
        """Synchronizuje jednu stránku voči sites.json; volajúci drží `site.lock` (a NIKDY nie `self._lock`)."""
        with self._control_lock:
            if reload_states:
                self.states.reload()
            enabled = self.states.state_value(site.name) == ENABLED
            gen = self.states.generation(site.name)
            if site.enabled_seen is not None and enabled != site.enabled_seen:
                site.disabled_contacts, site.disabled_contact_at = 0, None
            base = site.gen_seen if site.gen_seen >= 0 else gen
            if gen != base:
                site.lifecycle = None  # potvrdenie STOP sa neprenáša do novej epizódy
                if enabled:
                    self._invalidate_site_locked(site)
            site.enabled_seen, site.gen_seen = enabled, gen

    def _sync_site(self, site: _Site, *, reload_states: bool = True) -> None:
        """Rýchla cesta bez `site.lock`, ak sa stav ani generácia stránky nezmenili (99.99 % volaní).
        Pri skutočnej zmene získa `site.lock` (striktný poriadok: site.lock -> _control_lock)."""
        with self._control_lock:
            if reload_states:
                self.states.reload()
            enabled = self.states.state_value(site.name) == ENABLED
            gen = self.states.generation(site.name)
            if site.enabled_seen == enabled and site.gen_seen == gen:
                return
        with site.lock:
            self._sync_site_locked(site, reload_states=False)

    def _sync_states(self, site_names: Iterable[str] | None = None) -> None:
        """Načíta sites.json a reaguje na prechody bez držania globálneho zámku cez cudzie stránky.

        Prechod stránky DO enabled znamená novú inkarnáciu kolekcie: celý pohľad zdroja v store sa zahodí
        (`drop_source` – čitateľské kurzory dostanú novú snímku) a `CaptureSource` sa vytvorí znova (čerstvý
        epoch/seq, žiadna obnova cache). Volá sa vždy MIMO `self._lock` (poriadok: site.lock -> _control_lock)."""
        with self._control_lock:
            self.states.reload()
        names = tuple(self.sites) if site_names is None else tuple(site_names)
        for name in names:
            site = self.sites.get(name)
            if site is not None:
                self._sync_site(site, reload_states=False)

    def _invalidate_site_locked(self, site: _Site) -> None:
        """Volá sa pod `site.lock` a `self._control_lock`."""
        site.fresh_exp, site.fresh_smax, site.fresh_min_exp = {}, 0.0, math.inf      # čerstvosť novej epizódy sa dokazuje znova
        site.fresh_fixtures.clear()
        self.store.drop_source(site.source.info.bookmaker, site.module.SOURCE)
        try:
            site.source = self._new_source(site.module)
            if site.capture_blocked:
                site.capture_blocked, site.error = False, None
        except Exception as e:      # konštruktor je triviálny; aj tak fail closed log, nie tiché staré dáta
            log.exception("%s: reinštalácia zdroja po re-enable zlyhala", site.name)
            site.error = f"{type(e).__name__}: {e}"
            if getattr(site.module, "REQUIRES_CAPTURE_EPOCH", False):
                # Starý zdroj nesmie po drop_source znovu vystaviť trhy pod novou generáciou.
                site.capture_blocked = True
        with self._boosts_lock:
            self._boosts.pop(site.name, None)
        site.plan_frag = None
        site.plan_at = -math.inf
        site.plan_gen += 1
        if site.capture_blocked:
            return
        log.info("%s: prechod do enabled – nová inkarnácia kolekcie (generácia %d), export zahodený",
                 site.name, self.states.generation(site.name))

    def _claim_site_generation(self, site: str, previous: int, claim: str) -> dict:
        """Spoločné jadro CAS registrácie epizódy. Odpoveď vždy nesie autoritatívnu generáciu
        brány (nikdy nie claim token); `ok` len pre vlastníka grantu – čerstvo udeleného
        (advanced) aj replikovaného (replayed, advanced=False). Posun generácie invaliduje
        export hneď (nie až pri ďalšom ingest/pumpe): pre-epizóda dáta sa neoživia."""
        site_obj = self.sites.get(site)
        if site_obj is None:
            return {"ok": False, "error": "unknown_site", "generation": 0, "advanced": False}
        with site_obj.lock, self._control_lock:
            try:
                outcome, generation = self.states.claim_generation(site, previous, claim)
            except (StatesCorrupt, OSError) as e:
                log.error("%s: CAS registrácia epizódy zlyhala (%s) – nič sa nezapísalo", site, e)
                return {"ok": False, "error": "state_store_error", "generation": 0, "advanced": False}
            if outcome == "advanced":
                self._sync_site_locked(site_obj, reload_states=False)     # rotácia z invaliduje export a balík hneď
                site_obj.plan_at = -math.inf
                site_obj.plan_gen += 1
                log.info("%s: udelená epizóda generácie %d (CAS)", site, generation)
            ok = outcome in ("advanced", "replayed")
            # `claimed` rozlišuje konflikty: hlava bez udeleného grantu (operátorský bump po disable)
            # je legitímne obnoviteľná bootstrapon; udelená hlava patrí inému producentovi (vytlačenie).
            result = {"ok": ok, "generation": generation, "advanced": outcome == "advanced",
                      "error": None if ok else outcome}
            if site != "nike":
                result["claimed"] = self.states.claimed(site)
            return result

    def claim_stake_generation(self, previous: int, claim: str) -> dict:
        """HTTP brána CAS registrácie epizódy Stake (POST /api/ingest-stake-generation)."""
        return self._claim_site_generation("stake", previous, claim)


    def site_state(self, name: str, now: float) -> tuple[str, str | None]:
        st, reason = self.states.state_and_reason(name)
        if st != ENABLED:
            return st, reason
        site = self.sites.get(name)
        if site is not None:
            quiet = now - (site.contact_at or self.started_at)
            if quiet > SILENT_SEC:
                return SILENT, f"zberač {quiet:.0f} s bez uploadu ({'nikdy' if site.contact_at is None else 'naposledy'})"
        return ENABLED, None

    def claim_nike_generation(self, previous: int, claim: str) -> dict:
        return self._claim_site_generation("nike", previous, claim)

    def disabled(self) -> list[str]:
        """Stránky, ktoré automat nesmie zbierať: nie povolené, nenakonfigurované alebo s natívnym producentom."""
        out = set(NATIVE.values()) | (set(KNOWN_SITES) - set(self.sites)) | self._centrally_disabled | self._missing_sites
        for name in self.sites:
            if self.states.state_value(name) != ENABLED:
                out.add(name)
        for aux in (a for a, _ in AUX.values()):
            if aux in KNOWN_SITES or aux in self.sites:
                # O registrovanom zdroji už rozhodol jeho vlastný stav vyššie. Legacy AUX
                # bez samostatného zdroja zostáva v disabled aj pri povolenom rodičovi.
                continue
            if aux not in self.aux or self.states.state_value(aux) != ENABLED \
                    or self.states.state_value(self.aux[aux].parent) != ENABLED:
                out.add(aux)
        if self.states.state_value(TELEMETRY_SITE) != ENABLED:     # automat Bet365 po odmietnutí nič nenavštívi
            out.add(TELEMETRY_SITE)
        return sorted(out)

    def _block(self, site: str, data: Any, automat: str) -> bool:
        """Zastaví stránku; vráti True len keď je odmietnutie v súbore (inak platí len v pamäti do reštartu)."""
        status = str((data or {}).get("status", "")).strip().lower() if isinstance(data, dict) else ""
        state = BLOCKED.get(status, "denied")
        reason, by = f"zberač hlási {status or 'neznámy stav'}", f"automat:{automat}"
        if site == "synottip" and status == "401":
            reason = "Upstream HTTP 401 — príčina nepotvrdená"
            if data.get("threshold") == 10:
                reason += "; STOP: 10 odpovedí v 300 s"
            elif data.get("operation") == "main_document":
                reason += "; hlavný dokument odmietnutý (samostatná ochrana transportu)"
            operation, category = data.get("operation"), data.get("category")
            if operation in ("GetWebStandardEvents", "GetWebStandardCategories", "GetWebStandardEventExt", "GetLiveInitData"):
                reason += f"; {operation}"
            if type(category) is int and 0 <= category <= 2147483647:
                reason += f"; kategória {category}"
        with self._control_lock:
            held = self.states.unsaved(site)
            if held:    # prvé odmietnutie čakajúce na zápis má prednosť pred neskorším hlásením (429 po 403)
                state, reason, by = held
            try:    # aj zo stavu disabled: inak by hlásenie doručené po `disable` zmizlo a `enable` by bez `resume`
                    # obnovil zber stránky, ktorá odmietla prístup; existujúce odmietnutie sa neprepisuje
                changed = self.states.set(site, state, reason, by, allowed_from=(ENABLED, DISABLED))
            except (StatesCorrupt, OSError) as e:    # neuložené odmietnutie aj tak platí – v pamäti do reštartu
                log.error("%s: odmietnutie %s sa nedá uložiť (%s) – drží sa len v pamäti; oprav sites.json "
                          "(automat hlásenie zopakuje)", site, state, e)
                self.states.hold(site, state, reason, by)
                if site in self.sites:
                    self.sites[site].plan_at = -math.inf
                    self.sites[site].plan_gen += 1
                self._plan_at, self._plan_gen = -math.inf, self._plan_gen + 1
                return False
            if changed:
                log.warning("%s: %s (HTTP/stav %s) – stránka zastavená do obnovenia operátorom", site, state, status)
                if site in self.sites:
                    self.sites[site].plan_at = -math.inf
                    self.sites[site].plan_gen += 1
                self._plan_at, self._plan_gen = -math.inf, self._plan_gen + 1
            return self.states.persisted_block(site)

    # ------------------------------------------------------------------ príjem

    def _automat(self, automat: str) -> _Automat:
        a = self.automats.get(automat)
        if a is None:
            if len(self.automats) >= MAX_AUTOMATS:
                oldest = min(self.automats, key=lambda k: self.automats[k].last_contact_at or 0.0)
                del self.automats[oldest]
            a = self.automats[automat] = _Automat()
        return a

    def _site_for_host(self, host: str) -> str | None:
        name = self._host_site.get(host, _MISSING)
        if name is not _MISSING:
            return name
        with self._lock:
            name = self._host_site.get(host, _MISSING)
            if name is not _MISSING:
                return name
            name = next((n for n, s in self.sites.items() if _host_in(host, s.module.HOSTS)), None)
            if len(self._host_site) < MAX_HOST_CACHE:
                self._host_site[host] = name
            return name

    def ingest(self, items: list, automat: str = "unknown") -> dict:
        with self._automats_lock:
            now = self._clock()
            a = self._automat(automat)
            a.last_contact_at = a.last_upload_at = now
            a.uploads += 1
            a.items += len(items)
        out: Counter = Counter()
        # Jedno rýchle načítanie sites.json (kontrola mtime) bez globálneho blokovania: každá položka
        # uzamyká len vlastnú stávkovku (`site.lock`), takže ťažký SYNOTtip nikdy nebrzdí Niké/Stake/Tipsport.
        with self._control_lock:
            self.states.reload()
        rejected_indices = []
        for i, raw in enumerate(items):
            try:
                code = self._route(raw, now, automat)
            except Exception:       # jedna chybná položka nesmie prerušiť zvyšok uploadu
                log.exception("chybná položka uploadu")
                code = "bad_item"
            if code:
                rejected_indices.append(i)
            out[code or "accepted"] += 1
        reply = {"ok": True, "accepted": out.pop("accepted", 0), "rejected": dict(out)}
        if rejected_indices:
            reply["rejected_indices"] = rejected_indices
        return reply

    def _route(self, raw: Any, now: float, automat: str) -> str | None:
        if not isinstance(raw, dict):
            return "bad_item"
        url_str = raw.get("url")
        if not isinstance(url_str, str):
            return "bad_item"
        via = raw.get("via")
        if via is not None and not isinstance(via, str):
            return "bad_item"
        parsed = _parse_http_url(url_str)
        if parsed is None:
            return "bad_url"
        host, path = parsed
        marker = next((m for m in MARKERS if path.endswith(m)), None) if "/__surebet_" in path else None
        at = raw.get("captured_at", now)
        if marker != "/__surebet_blocked":     # zákaz platí aj pri chybnom čase (fail closed)
            if not _is_finite_number(at) or not 0 < at < 1e15:
                return "bad_captured_at"
            at = at / 1000.0 if at > 1e11 else float(at)            # zberač posiela s, staršie verzie ms
            if at > now + FUTURE_SEC:
                return "future_capture"
        if name := self._site_for_host(host):
            site = self.sites[name]
            with site.lock:
                epoch_required = not marker and getattr(site.module, "REQUIRES_CAPTURE_EPOCH", False)
                self._sync_site_locked(site, reload_states=epoch_required)
                strict = _generation_fenced(site.module)
                gen = raw.get(GEN_KEY)
                if not epoch_required and isinstance(gen, float) and gen.is_integer():
                    gen = int(gen)                  # JSON serializácia niektorých klientov posiela integrály ako float
                current, is_claimed, site_st = self.states.gate_check(name)
                # Striktná stránka (GENERATION_FENCED_MARKERS): jediná platná generácia je generácia aktuálne
                # udeleného grantu (CAS registrácia epizódy). Číselná zhoda bez grantu (počiatočná 0, bump
                # z re-enable operátora) nestačí – taká generácia nemá žiadneho producenta. Všetko ostatné
                # vrátane markerov sa odmietne BEZ vedľajšieho efektu: zastaralý producent nesmie vymysleným
                # odmietnutím zablokovať novší zdroj (dôkaz odmietnutia hlási epizóda, ktorá naň doplatí).
                granted = type(gen) is int and gen == current and (not strict or is_claimed)
                if via is not None and (strict or via not in self.aux or self.aux[via].parent != name):
                    site.rejected["unknown_via"] += 1
                    return "unknown_via"
                if marker:      # hlásenie Chance (via) patrí pomocnému kanálu, nie celej stránke Tipsportu
                    data = raw.get("data")
                    if strict and not granted:
                        # Stop/incomplete ACK je retrospektíva epizódy, ktorá práve zhasla: revoke posunie hlavu
                        # PRED zatvorením karty, takže prísny fence by ho vždy zahodil a dôkaz zastavenia by
                        # nikdy nedošiel. Lifecycle-only hlásenie prejde oklieštené len o `lifecycle` – žiadne
                        # deny (kradnuteľné) ani collector_state/dáta mŕtvej epizódy sa nezaznamenajú.
                        if (name != "nike" and marker == "/__surebet_state" and isinstance(data, dict)
                                and _lifecycle_report(name, data, now) is not None):
                            return self._marker(via if via in self.aux else name, marker,
                                                {"lifecycle": data["lifecycle"]}, now, automat, at, gen,
                                                stripped=True)
                        site.rejected["stale_generation"] += 1
                        return "stale_generation"   # ani deny: bez stopy, bez potvrdenia – zákaz drží zberač lokálne
                    target = via if via in self.aux else name
                    if target in self.aux:
                        with self._lock:
                            return self._marker(target, marker, data, now, automat, at, gen)
                    return self._marker(target, marker, data, now, automat, at, gen)
                if site_st != ENABLED or (via is not None and self.states.state_value(via) != ENABLED):
                    if via:
                        with self._lock:
                            self.aux[via].rejected["site_disabled"] += 1
                    else:
                        site.rejected["site_disabled"] += 1
                    site.disabled_contacts += 1           # epizodický leak signál: upload napriek zákazu zberu
                    site.disabled_contact_at = now
                    return "site_disabled"
                # Dáta bez generácie pripúšťajú iba zdroje, ktoré ju nevyžadujú.
                # Striktné stránky vyžadujú aj grant; SYNOTtip kontroluje epochu zdroja.
                has_gen = GEN_KEY in raw and raw[GEN_KEY] is not None
                if strict:
                    ok = granted
                else:
                    ok = not ((getattr(site.module, "REQUIRES_GENERATION", False) and type(gen) is not int)
                              or (has_gen and (type(gen) is not int or gen != current)))
                if not ok:
                    site.rejected["stale_generation"] += 1
                    return "stale_generation"
                if epoch_required:
                    # Iba dáta. Markery vrátane STOP majú vyššie vlastný kontrakt.
                    source = site.source
                    if (site.capture_blocked or gen != site.gen_seen
                            or raw.get("capture_epoch") != source.capture_epoch):
                        site.rejected["stale_epoch"] += 1
                        return "stale_epoch"
                    if "captured_at" not in raw or not source.capture_started_at <= at <= now:
                        site.rejected["bad_captured_at"] += 1
                        return "bad_captured_at"
                else:
                    site.contact_at = now
                if via:
                    with self._lock:
                        self.aux[via].contact_at = now
                        self.aux[via].items += 1
                item = {"url": url_str, "host": host, "body": raw.get("body"), "data": raw.get("data"),
                        "captured_at": at, "via": via}
                if "started_at" in raw:
                    item["started_at"] = raw["started_at"]
                try:
                    code = site.source.accept(item)
                except Exception as e:      # balík nesmie zhodiť bránu; položka sa počíta ako odmietnutá
                    log.exception("%s: accept zlyhal", name)
                    site.error, code = f"{type(e).__name__}: {e}", "package_error"
                if epoch_required:
                    # Počas dekódovania mohol operátor zmeniť sites.json mimo procesu.
                    # Rotácia zahodí starý zdroj ešte pod site.lock, pred pumpou a ACK.
                    self._sync_site_locked(site)
                    head, _, state = self.states.gate_check(name)
                    if state != ENABLED:
                        code = "site_disabled"
                    elif head != gen or site.source is not source:
                        code = "stale_generation"
                    elif not code:
                        site.contact_at = now
                if code:
                    site.rejected[str(code)] += 1
                    return str(code)
                site.accepted += 1
                site.last_accept_at = now
                site.last_accepted_capture_at = at    # len telemetria: odozva capture -> brána vrátane fronty
                site.plan_at = min(site.plan_at, now - PLAN_CACHE_SEC + 1)    # nové dáta -> iba plán tejto stávkovky čoskoro znova
                site.plan_gen += 1
                return None
        if aux := next((a for h, (a, _) in AUX.items() if _host_in(host, (h,))), None):
            if aux not in self.aux:
                return "site_not_configured"
            with self._lock:
                if marker:
                    return self._marker(aux, marker, raw.get("data"), now, automat, at)
                self.aux[aux].rejected["aux_not_exported"] += 1
                return "aux_not_exported"
        if key := next((k for h, k in TELEMETRY.items() if _host_in(host, (h,))), None):
            with self._lock:
                t = self.telemetry.setdefault(key, {"items": 0, "last_at": None, "blocked": None})
                if marker == "/__surebet_traffic":
                    _keep_traffic(t.setdefault("traffic", {}), automat, at, raw.get("data"))
                    return None
                t["items"] += 1
                t["last_at"] = now
                if marker == "/__surebet_blocked":       # odmietnutie Bet365 platí trvalo, ako pri stránkach brány
                    t["blocked"] = _bounded(raw.get("data"))
                    return None if self._block(TELEMETRY_SITE, raw.get("data"), automat) else "denial_not_persisted"
                return "telemetry"
        if _host_in(host, NATIVE):
            return "owned_by_native_producer"
        with self._lock:
            if len(self.unrouted) < 64 or host in self.unrouted:
                self.unrouted[host] += 1
        return "unrouted"

    def _marker(self, name: str, marker: str, data: Any, now: float, automat: str, at: float,
                gen: Any = None, stripped: bool = False) -> str | None:
        """`__surebet_blocked` zastaví stránku (trvalo), `__surebet_state` je len prevádzkový stav zberača,
        `__surebet_traffic` kumulatívne počítadlá prenosu karty (nie je kontakt zberača – posiela sa aj pri vypnutej stránke).
        Striktné stránky sem vstúpia len s udeleným grantom (`_route` fence): všetko, čo sa tu zaznamená,
        patrí epizóde, ktorá generáciu vlastní."""
        rec = self.sites.get(name) or self.aux[name]
        if marker == "/__surebet_traffic":
            _keep_traffic(rec.traffic, automat, at, data)
            return None
        if not stripped:
            rec.contact_at = now
        if marker == "/__surebet_blocked":
            return None if self._block(name, data, automat) else "denial_not_persisted"
        # Ok lieštené lifecycle-only hlásenie (striktný fence pustil len dôkaz zastavenia mŕtvej epizódy)
        # nie je stav zberača: ukladalo by sa ako falošný collector_state. Ukladá sa len plné hlásenie.
        if stripped:
            pass
        elif rec.collector_state_at is None or rec.collector_state_at <= at:
            rec.collector_state, rec.collector_state_at = _bounded(data), at
            if isinstance(rec, _Site):
                rec.collector_state_gen = gen if type(gen) is int else None
        # Cyklus zberača (stop ACK aj zlyhanie disposalu) sa relayuje aj počas vypnutej stránky a nikdy sa
        # nefence-uje generáciou: koreláciu robí Inspector cez `generation` v samotnom hlásení. Brána len
        # validuje tvar a posúva ďalej – nikdy sama nevymyslí fázu (ticho nie je dôkaz zastavenia).
        rep = _lifecycle_report(name, data, now) if isinstance(rec, _Site) else None
        # Korelácia je v hlásení samotnom (`generation` nesie epizódu, ktorej hlásenie patrí): striktná
        # stránka hlási stop/epizódu aj po posune hlavy (revoke/re-enable), preto sa generácia hlásenia
        # neporovnáva s aktuálnou hlavou. Inspector vie podľa nej spárovať zastavenie s epizódou.
        if (rep is not None
                and (name != "nike" or rep["generation"] == self.states.generation(name))
                and rep["at"] <= now + FUTURE_SEC
                and (rec.lifecycle is None or rep["at"] >= rec.lifecycle.get("at", 0.0))):
            rec.lifecycle = rep
        return None


    def heartbeat(self, automat: str, data: Any) -> None:
        with self._automats_lock:
            a = self._automat(automat)
            a.last_contact_at = self._clock()
            a.heartbeat = _bounded(data)
            if isinstance(data, dict) and isinstance(data.get("version"), str):
                a.version = data["version"][:40]

    def touch(self, automat: str) -> None:
        with self._automats_lock:
            self._automat(automat).last_contact_at = self._clock()


    def _strict_health(self, name: str, site: _Site, now: float,
                       fresh_smax: float | None = None) -> tuple[str, str] | None:
        """Zdravotný verdikt striktnej stránky; None = zdravie balíka platí.

        1. nike_lifecycle z collector_state (generačne autentifikovaný fencem): paused/recovering/
           reconnecting/lost = epizóda nepotvrdzuje čerstvé kurzy. 'ingesting'/chýba = bez verdiktu.
        2. čerstvosť trhov: zdroj bez neexpirovaného potvrdeného trhu je stale. Dôkaz sa udržiava
           inkrementálne z obsahu dávok v `_freshness_update` – žiadny periodický scan store."""
        phase = None
        if name == "nike" and site.collector_state_gen == self.states.generation(name):
            state = site.collector_state
            if isinstance(state, dict):
                phase = state.get("nike_lifecycle")
        if phase in STALE_LIFECYCLE_PHASES:
            return str(phase), f"nike_lifecycle {phase}: epizóda nepotvrdzuje čerstvé kurzy"
        smax = site.fresh_smax if fresh_smax is None else fresh_smax
        if smax <= now:
            return "stale", "žiadny čerstvý potvrdený trh – heartbeat ani katalóg zdravie nedokazujú"
        return None

    @staticmethod
    def _clean_fixture_for_freshness(fx: Any) -> Any:
        if fixture_problems(fx):
            return None
        bad = bad_markets(fx)
        if bad:
            return _clone_fixture(fx, markets=tuple(m for m in fx.markets if isinstance(m, Market) and str(m.id) not in bad))
        return fx

    def _freshness_update(self, site: _Site, batch: Any, now: float, *,
                          validated: dict[str, Any] | None = None, commit: bool = True) -> float:
        """Inkrementálny watermark čerstvosti trhov z jednej dávky (overuje len zápasy prijaté
        do OddsStore). S `commit=False` vypočíta náhľad stropu bez zápisu do stavu stránky."""
        if not commit and batch_problems(batch):
            return site.fresh_smax
        bm, src_name = site.source.info.bookmaker, site.module.SOURCE
        if batch.kind == SNAPSHOT:
            exp: dict[str, float] = {}
            smax = 0.0
            min_exp = math.inf
            fixtures_view: dict[str, Any] = {}
            if commit:
                site.fresh_exp, site.fresh_smax, site.fresh_min_exp = exp, smax, min_exp
                site.fresh_fixtures.clear()
            overrides = None
        else:
            smax = site.fresh_smax
            min_exp = site.fresh_min_exp
            fixtures_view = site.fresh_fixtures
            if commit:
                exp = site.fresh_exp
                overrides = None
            else:
                exp = site.fresh_exp
                overrides: dict[str, float | None] | None = {}
        shrink = False
        for fid in batch.removed:
            if commit:
                site.fresh_fixtures.pop(fid, None)
            if overrides is None:
                if exp.pop(fid, None) == smax:
                    shrink = True
            else:
                old = overrides.get(fid, _MISSING)
                if old is _MISSING:
                    old = exp.get(fid)
                if old is not None:
                    overrides[fid] = None
                    if old == smax:
                        shrink = True
        # Pred apply musí byť známe zdravie. Bodové store.fixture() počas pauzy nevracia nič.
        moves: dict[str, dict[str, float]] = {}
        for fid, mid, at in batch.market_confirmed:
            moves.setdefault(fid, {})[mid] = at
        for fid, times in moves.items():
            fx = fixtures_view.get(fid)
            if fx is not None:
                expiry = _fixture_market_expiry(fx, now, times)
            elif commit:
                # Fallback when pruned earlier: store.apply already applied `moves` to this fixture.
                fx = self.store.entry_fixture(bm, src_name, fid)
                expiry = _fixture_market_expiry(fx, now) if fx is not None else 0.0
            else:
                fx = self.store.entry_fixture(bm, src_name, fid)
                expiry = _fixture_market_expiry(fx, now, times) if fx is not None else 0.0
            if fx is not None:
                cur = (overrides[fid] if (overrides is not None and fid in overrides) else exp.get(fid)) or 0.0
                if expiry > cur:
                    if overrides is None:
                        exp[fid] = expiry
                    else:
                        overrides[fid] = expiry
                    smax = max(smax, expiry)
                    if expiry < min_exp:
                        min_exp = expiry
        for fx in batch.fixtures:
            fid = getattr(fx, "id", None)
            if validated is not None:
                clean = validated.get(fid) if isinstance(fid, str) else None
            else:
                clean = self._clean_fixture_for_freshness(fx)
            if clean is None:
                if isinstance(fid, str):
                    if overrides is None:
                        old = exp.pop(fid, None)
                    else:
                        old = overrides.get(fid, _MISSING)
                        if old is _MISSING:
                            old = exp.get(fid)
                        if old is not None:
                            overrides[fid] = None
                    if old is not None and old >= smax:
                        shrink = True
                continue
            expiry = _fixture_market_expiry(clean, now)
            if overrides is None:
                old = exp.get(clean.id)
                if expiry:
                    exp[clean.id] = expiry
                    if expiry < min_exp:
                        min_exp = expiry
                else:
                    exp.pop(clean.id, None)
            else:
                old = overrides.get(clean.id, _MISSING)
                if old is _MISSING:
                    old = exp.get(clean.id)
                if expiry:
                    overrides[clean.id] = expiry
                elif old is not None:
                    overrides[clean.id] = None
            if old is not None and old >= smax and expiry < old:
                shrink = True                    # stale/pre-starý capture znížil doterajší strop
            smax = max(smax, expiry)
        if shrink:
            if overrides is None:
                smax = max(exp.values(), default=0.0)   # len pri znížení/vymazaní stropu, nie periodicky
            else:
                smax = max(
                    max((v for v in overrides.values() if v is not None), default=0.0),
                    max((v for k, v in exp.items() if k not in overrides), default=0.0),
                )
        if commit:
            fresh_fx = site.fresh_fixtures
            if batch.confirmed and fresh_fx:
                for fid, _ in batch.confirmed:
                    if fid in fresh_fx:
                        updated = self.store.entry_fixture(bm, src_name, fid)
                        if updated is not None:
                            fresh_fx[fid] = updated
            if validated is not None:
                for fid, stored in validated.items():
                    if stored is None or stored.status != "open" or stored.live or (
                            stored.start is not None and stored.start <= now):
                        fresh_fx.pop(fid, None)
                    else:
                        fresh_fx[fid] = stored
            if exp and now >= min_exp:
                expired = [fid for fid, exp_at in exp.items() if exp_at <= now]
                if expired:
                    for fid in expired:
                        del exp[fid]
                        fresh_fx.pop(fid, None)
                    if smax <= now:
                        smax = 0.0
                min_exp = min(exp.values(), default=math.inf)
            site.fresh_exp, site.fresh_smax, site.fresh_min_exp = exp, smax, min_exp
        return smax

    def _pump_site_locked(self, name: str, site: _Site, now: float) -> None:
        """Zozbiera dávky jednej stránky do store; volajúci drží `site.lock` (bez globálneho `_lock`)."""
        if site.capture_blocked:
            return
        state, reason = self.site_state(name, now)
        strict_health = name == "nike" or getattr(site.module, "STRICT_MARKET_HEALTH", False)
        try:
            for _ in range(2):                  # strata dávky -> resync -> hneď nová snímka
                lost = []
                for b in site.source.collect():
                    if state != ENABLED:
                        b = wire._with_health(b, Health(False, state, (f"{state}: {reason or name}",), b.health.ttl))
                    elif strict_health and b.health.usable:
                        preview_smax = self._freshness_update(site, b, now, commit=False)
                        verdict = self._strict_health(name, site, now, fresh_smax=preview_smax)
                        if verdict is not None:
                            why, detail = verdict
                            health = Health(False, why, (f"{why}: {detail}",), b.health.ttl)
                            if why == "paused":
                                from ..coop.health import nike_pause
                                health = nike_pause(health, site.collector_state, site.collector_state_at)
                            b = wire._with_health(b, health)
                    validated = {} if strict_health else None
                    applied = self.store.apply(b, validated=validated)
                    if applied.resync:
                        lost.append(b.source)
                    elif strict_health and applied.status == APPLIED:
                        self._freshness_update(site, b, now, validated=validated, commit=True)
                if not lost:
                    break
                for s in lost:
                    site.source.resync(s)
        except Exception as e:
            log.exception("%s: collect zlyhal", name)
            site.error = f"{type(e).__name__}: {e}"

    def pump(self, site_name: str | None = None) -> None:
        """Zozbiera dávky balíkov do store; nepovolenej/mlčiacej stránke prekryje zdravie nepoužiteľným.

        S `site_name` pumpuje iba jedinú požadovanú stránku (cielený C4 refresh/verify).
        Každá stránka beží pod vlastným `site.lock`, takže pomalý zber jednej stávkovky neblokuje ostatné.
        """
        names: tuple[str, ...] = (site_name,) if site_name is not None else tuple(self.sites)
        if not names:
            with self._data_gate:
                pass
            self._sync_states()
        else:
            for name in names:
                with self._data_gate:
                    pass
                site = self.sites.get(name)
                if site is None:
                    continue
                with site.lock:
                    self._sync_site_locked(site, reload_states=True)
                    self._pump_site_locked(name, site, self._clock())
        with self._verify_cond:
            self._verify_cond.notify_all()

    def _queue_refresh_pump(self, name: str) -> Future[None]:
        """Každý ACK dostane vlastný nezrušiteľný lístok v spoločnom zbere stránky."""
        with self._pump_lock:
            if name not in self._pump_waiters:
                self._refresh_workers.submit(self._drain_refresh_pumps, name)
                self._pump_waiters[name] = WeakSet()
            ticket = Future()
            ticket.set_running_or_notify_cancel()
            self._refresh_pumps[name] = ticket
            self._pump_waiters[name].add(ticket)
            return ticket

    def _drain_refresh_pumps(self, name: str) -> None:
        while True:
            with self._pump_lock:
                waiters = self._pump_waiters[name]
                if not waiters:
                    del self._pump_waiters[name]
                    return
                # Rozbehnutý zber už mohol minúť nový upload. Všetky ďalšie ACK
                # preto patria do nasledujúceho spoločného prechodu.
                self._pump_waiters[name] = WeakSet()
            try:
                self.pump(name)
            except BaseException as exc:
                for ticket in waiters:
                    ticket.set_exception(exc)
            else:
                for ticket in waiters:
                    ticket.set_result(None)

    def plan(self, *, site_filter: str | None = None) -> dict:
        """Súbežné polly dostanú tú istú odpoveď aj čas. Pomalý plán nevytvorí rad ďalších výpočtov.
        Voliteľný `site_filter` postaví/vráti len fragment jednej stávkovky bez čakania na ostatné."""
        if site_filter is not None:
            return self._compose_plan(site_filter=site_filter)
        with self._plan_lock:
            pending = self._planning
            if pending is None:
                self._planning = current = Future()
        if pending is not None:
            return pending.result()
        try:
            result = self._compose_plan(site_filter=None)
        except BaseException as exc:
            with self._plan_lock:
                if self._planning is current:
                    self._planning = None
            current.set_exception(exc)
            raise
        current.set_result(result)
        return result

    def _compose_plan(self, *, site_filter: str | None = None) -> dict:
        sync_names = (site_filter,) if site_filter is not None and site_filter in self.sites else None
        self._sync_states(sync_names)
        with self._control_lock:
            disabled = self.disabled()
            generations = {
                name: (site.gen_seen if (site_filter is None or name == site_filter) else self.states.generation(name))
                for name, site in self.sites.items()
            }
            now = self._clock()
        target_names = [
            name for name in self.sites
            if name not in disabled and (site_filter is None or name == site_filter)
        ]

        if site_filter is None:
            all_cached = (
                self._plan_built_at > -math.inf
                and disabled == self._plan_disabled
                and now - self._plan_at < PLAN_CACHE_SEC
                and all(
                    self.sites[n].plan_frag is not None and now - self.sites[n].plan_at < PLAN_CACHE_SEC
                    for n in target_names
                )
            )
            if all_cached:
                return self._finish_plan(self._plan_built_at, generations, self._plan_overlap, site_filter=None)
        else:
            s_only = self.sites.get(site_filter)
            if (s_only is not None and site_filter not in disabled
                    and s_only.plan_frag is not None and now - s_only.plan_at < PLAN_CACHE_SEC):
                return self._finish_plan(s_only.plan_built_at, generations, self._plan_overlap, site_filter=site_filter)

        overlap: dict[str, dict[str, Any]] = {}
        overlap_epoch = None
        overlap_ver = None
        if self.overlap is not None:
            self.overlap.reload()              # I/O mimo zámku brány, iba pri cache miss
            overlap_at = self._clock()
            snap = self.overlap.active_snapshot(overlap_at)
            if snap is not None:
                overlap_epoch, overlap_ver = snap.epoch, snap.version
                with self._lock:
                    if snap is self._overlap_cached_snap:
                        overlap = self._overlap_cached
                    else:
                        for name, site in self.sites.items():
                            entries = self.overlap.book_entries(site.source.info.bookmaker, overlap_at)
                            if entries:
                                overlap[name] = {"signal_version": snap.version, "stale": False, "fixtures": entries}
                        self._overlap_cached_snap = snap
                        self._overlap_cached = overlap
            else:
                with self._lock:
                    if self._overlap_cached_snap is not None:
                        self._overlap_cached_snap = None
                        self._overlap_cached = {}
        overlap_key = (overlap_epoch, overlap_ver)

        dirty_names = [
            name for name in target_names
            if (
                self.sites[name].plan_frag is None
                or now - self.sites[name].plan_at >= PLAN_CACHE_SEC
                or self.sites[name].plan_overlap_key != overlap_key
            )
        ]

        peers: dict[str, Any] = {}
        if dirty_names:
            by_book: dict[str, list[tuple[Any, ...]]] = {}
            for bm, fx_tuple in self.store.fixtures_by_bookmaker():
                by_book.setdefault(bm, []).append(fx_tuple)
            for name in dirty_names:
                own = self.sites[name].source.info.bookmaker
                peers[name] = _PeerFixtures(tuple(g for bm, groups in by_book.items() if bm != own for g in groups))

        overlap_cache = (overlap_epoch, overlap_ver, overlap) if overlap_ver is not None else None
        build_now = self._clock()
        skipped_busy = False
        if dirty_names:
            skipped_busy = self._build_site_plans(
                build_now,
                dirty_names,
                peers,
                overlap_cache=overlap_cache,
                overlap_key=overlap_key,
                allow_skip_busy=(site_filter is None),
            )
        if site_filter is None:
            with self._lock:
                self._plan_disabled = disabled
                self._plan_built_at = build_now
                self._plan_overlap = overlap
                self._plan_at = build_now - PLAN_CACHE_SEC + 1 if skipped_busy else build_now
        else:
            with self._lock:
                self._plan_overlap = overlap
        return self._finish_plan(build_now, generations, overlap, site_filter=site_filter)

    def _finish_plan(self, now: float, generations: dict, overlap: dict, *,
                     site_filter: str | None = None) -> dict:
        """Uzavrie skupinu pollov, overí čerstvé zákazy a generácie a zloží odpoveď z per-site cache."""
        if site_filter is None:
            with self._plan_lock:
                self._planning = None
        self._sync_states((site_filter,) if site_filter is not None and site_filter in self.sites else None)
        with self._control_lock:
            disabled = self.disabled()
            sites = [name for name in self.sites if name not in disabled]
            heads = {
                name: (site.gen_seen if (site_filter is None or name == site_filter) else self.states.generation(name))
                for name, site in self.sites.items()
            }
            claimed = {name: self.states.claimed(name) for name in self.sites}
        plan: dict[str, Any] = {"at": now, "disabled": disabled, "sites": sites, GEN_KEY: heads,
                                "generation_claimed": claimed}
        valid = {
            name for name in sites
            if generations.get(name) == heads.get(name) and (site_filter is None or name == site_filter)
        }
        for name in sites:
            if generations.get(name) != heads.get(name):
                self.sites[name].plan_at = -math.inf   # nový grant nikdy neprevezme fragment predošlej epizódy
                if site_filter is None:
                    self._plan_at = -math.inf
        for name in valid:
            site = self.sites[name]
            if getattr(site.module, "REQUIRES_CAPTURE_EPOCH", False):
                # Fragment a epochu odčítaj spolu pod zámkom výmeny zdroja.
                with self._control_lock:
                    frag = site.plan_frag
                    if site.capture_blocked or site.gen_seen != heads[name] or not frag:
                        continue
                    plan.setdefault("capture_epoch", {})[name] = site.source.capture_epoch
            else:
                frag = site.plan_frag
            if not frag:
                continue
            for kind, value in frag.items():
                plan.setdefault(kind, {})[name] = value
        at = self._clock()
        boost_sites = [site_filter] if (site_filter is not None and site_filter in sites) else sites
        boosts = {name: ids for name in boost_sites if (ids := self.active_boosts(name, at))}
        if boosts:
            plan["boost"] = boosts
        entries = {name: row for name, row in overlap.items() if name in valid}
        if entries:
            plan["overlap"] = entries
        return plan

    # ------------------------------------------------------------------ boost & refresh (C4)

    def site_for_bookmaker(self, bookmaker: str) -> str | None:
        return self._bookmaker_to_site.get(bookmaker)

    def accept_boost(self, bookmaker: str, ids: list[str], ttl_sec: float = 120.0) -> int:
        site_name = self.site_for_bookmaker(bookmaker)
        if site_name is None:
            return 0
        clean_ids = [fid for fid in ids if isinstance(fid, str) and fid]
        if not clean_ids:
            return 0
        ttl = float(ttl_sec) if _is_finite_number(ttl_sec) else 120.0
        now = self._clock()
        if self.states.state_value(site_name) != ENABLED:
            return 0
        with self._boosts_lock:
            bucket = self._boosts.get(site_name)
            if bucket is None:
                bucket = self._boosts[site_name] = {}
            elif len(bucket) > 64:
                bucket = self._boosts[site_name] = {k: v for k, v in bucket.items() if v > now}
            exp = now + max(5.0, ttl)
            for fid in clean_ids:
                bucket[fid] = max(bucket.get(fid, 0.0), exp)
        site = self.sites[site_name]
        site.plan_gen += 1
        site.plan_at = -math.inf
        return len(clean_ids)

    def active_boosts(self, site_name: str, now: float) -> list[str]:
        with self._boosts_lock:
            bucket = self._boosts.get(site_name)
            if not bucket:
                return []
            for exp in bucket.values():
                if exp <= now:
                    alive = {fid: e for fid, e in bucket.items() if e > now}
                    self._boosts[site_name] = alive
                    return sorted(alive)
            return sorted(bucket)


    MAX_VERIFY_PER_SITE = 5          # strop čakajúcich revalidácií doručených zberačovi naraz (C4 §3c)

    def _verify_proof(self, fx: Any, r_req: RefreshRequest, started_at: float) -> str | None:
        """Dôkaz presnej revalidácie voči store po dokončení verify; None = dôkaz je v poriadku.

        `ok` od zberača nikdy nestačí: potvrdenie musí patriť presne požadovaným `market_ids`/`selection_ids`
        (identita podľa ID, nikdy nie podľa podobnej ceny v inom trhu) a musí vzniknúť z capture prijatého
        až po odoslaní požiadavky (`confirmed_at >= started_at` – zberač aj brána zdieľajú hodiny hosta;
        odpoveď capture-ovaná po dispatchi má vždy neskorší čas). Staršie potvrdenie z beznej rotácie
        alebo zo stale capture zo zrevokovanej generácie revalidáciu nedokazuje."""
        if fx is None:
            return "fixture_not_in_store_after_verify"
        if fx.status != "open":
            return "fixture_not_open"
        now = self._clock()
        if fx.live or (fx.start is not None and fx.start <= now):
            return "fixture_not_prematch"         # spustený/živý zápas nemá čo dokazovať PREMATCH revalidáciu
        want_m = set(r_req.market_ids)
        want_s = set(r_req.selection_ids)
        if not want_m:
            if not fx.markets or fx.confirmed_at is None or fx.confirmed_at < started_at:
                return "verify_proof_not_fresh"
            return None
        found_s: set[str] = set()
        for m in fx.markets:
            if m.id not in want_m:
                continue
            if m.status != "open":
                return "requested_market_unavailable"
            at, _prov = market_confirmed_at(fx, m)
            if not market_confirmation_trusted(fx, m) or at is None or at < started_at:
                return "verify_proof_not_fresh"
            # Dôkaz nesmie stáť na potvrdení, ktoré je už za vlastnou efektívnou expiráciou trhu:
            # také kurzy by export ani tak nepoužil (`min` vekovej hranice volajúceho a `max_age` trhu/zápasu).
            eff_age = m.max_age if m.max_age is not None else fx.max_age
            if self._clock() - at > min(r_req.max_confirmed_age_sec, eff_age):
                return "verify_proof_not_fresh"
            found_s.update(s.id for s in m.selections if s.offered)
            want_m.discard(m.id)
        if want_m:
            return "requested_market_missing"
        if not want_s <= found_s:
            return "requested_selection_missing"
        return None

    def _reload_for_verify(self) -> None:
        with self._control_lock:
            self.states.reload()

    def pending_verifications(self) -> dict[str, Any]:
        now = self._clock()
        items: list[dict[str, Any]] = []
        by_site: dict[str, list[dict[str, Any]]] = {}
        self._reload_for_verify()
        with self._verify_cond:
            dead: list[tuple[str, str]] = []    # (rid, error) – už nikdy nedokázateľné, ukonči ich hneď
            for rid, rec in self._pending_verifies.items():
                if now > rec["deadline_at"]:
                    dead.append((rid, "deadline_exceeded"))
                elif self.states.generation(rec["site"]) != rec["generation"]:
                    dead.append((rid, "generation_changed_during_verify"))
                elif self.states.state_value(rec["site"]) != ENABLED:
                    dead.append((rid, "site_disabled_during_verify"))
            for rid, why in dead:
                rec = self._pending_verifies.pop(rid)
                rec["done"] = True
                rec["status"] = STATUS_TIMEOUT if why == "deadline_exceeded" else STATUS_ERROR
                rec["error"] = why
            if dead:
                self._verify_cond.notify_all()
            for rec in self._pending_verifies.values():
                if len(by_site.get(rec["site"], [])) >= MAX_VERIFY_PER_SITE:
                    continue                # nad strop sa zberačovi nedoručí; čaká, kým sa fronta uvoľní
                if self.states.state_value(rec["site"]) != ENABLED:
                    continue                # zastavenej stránke sa práca nikdy nedoručuje
                row = {
                    "request_id": rec["req"].request_id,
                    "site": rec["site"],
                    "bookmaker": rec["req"].bookmaker,
                    "fixture_id": rec["req"].fixture_id,
                    "market_ids": list(rec["req"].market_ids),
                    "selection_ids": list(rec["req"].selection_ids),
                    "priority": rec["req"].priority,
                    "reason": rec["req"].reason,
                    "deadline_at": rec["deadline_at"],
                    "force_fresh": rec["req"].requires_new_source_confirmation,
                }
                if _generation_fenced(self.sites[rec["site"]].module):
                    row["generation"] = rec["generation"]   # zberač ho vracia v ACK; inak sa lístok neodovzdá
                items.append(row)
                by_site.setdefault(rec["site"], []).append(row)
        return {"at": now, "items": items, "by_site": by_site}

    def submit_verify_result(self, request_id: str, *, ok_flag: bool, error: str | None = None,
                             generation: Any = None) -> bool | str:
        """Dokončí čakajúci lístok. Striktnej stránke ho smie odovzdať len producent s generáciou
        zhodnou s dispatchom aj s aktuálne udeleným grantom – stale ACK lístok nespotrebuje ("stale_generation").
        Neprísné stránky: správanie beze zmien (True/False)."""
        with self._verify_cond:
            rec = self._pending_verifies.get(request_id)
            if rec is None:
                return False
            if _generation_fenced(self.sites[rec["site"]].module):
                gen = generation
                if isinstance(gen, float) and gen.is_integer():
                    gen = int(gen)
                self._reload_for_verify()
                if type(gen) is not int or gen != rec["generation"] \
                        or gen != self.states.generation(rec["site"]) or not self.states.claimed(rec["site"]):
                    return "stale_generation"
            rec = self._pending_verifies.pop(request_id, None)
            if rec is None:
                return False
            rec["done"] = True
            rec["status"] = STATUS_REFRESHED if ok_flag else STATUS_ERROR
            rec["error"] = error
            self._verify_cond.notify_all()
            return True


    def request_refresh(self, req: RefreshRequest, *, received_at: float | None = None) -> RefreshResult:
        """Jeden termín vrátane čakania na zámky, koalescencie a exportu po ACK."""
        start = time.monotonic() if received_at is None else received_at
        budget = _RefreshBudget(start + req.deadline_ms / 1000)
        result = self._refresh(req, budget)
        return RefreshResult(
            request_id=result.request_id, candidate_id=result.candidate_id,
            bookmaker=result.bookmaker, fixture_id=result.fixture_id, status=result.status,
            source_state=result.source_state, deduplicated=result.deduplicated,
            elapsed_ms=int((time.monotonic() - start) * 1000),
            fixture_confirmed_at=result.fixture_confirmed_at, markets=result.markets,
            matched_requested_markets=result.matched_requested_markets,
            matched_requested_selections=result.matched_requested_selections,
            error=result.error, schema=result.schema,
        )

    def _refresh(self, req: RefreshRequest, budget: _RefreshBudget) -> RefreshResult:
        if not self._lock.acquire(timeout=budget.remaining()):
            return RefreshResult(req.request_id, req.candidate_id, req.bookmaker, req.fixture_id,
                                 STATUS_TIMEOUT, source_state="UNKNOWN", error="gateway_deadline_exceeded")
        try:
            site_name = self.site_for_bookmaker(req.bookmaker)
        finally:
            self._lock.release()
        if not budget.remaining():
            return RefreshResult(req.request_id, req.candidate_id, req.bookmaker, req.fixture_id,
                                 STATUS_TIMEOUT, source_state="UNKNOWN", error="gateway_deadline_exceeded")
        if site_name is None:
            return RefreshResult(
                request_id=req.request_id, candidate_id=req.candidate_id,
                bookmaker=req.bookmaker, fixture_id=req.fixture_id,
                status=STATUS_SOURCE_UNAVAILABLE, source_state="DISABLED", error="unknown_site",
            )
        site = self.sites[site_name]
        bookmaker = site.source.info.bookmaker

        def _current():
            return self.store.find_fixture(bookmaker, req.fixture_id, self._clock())

        def _source_state() -> tuple[str, bool]:
            self._reload_for_verify()
            st = self.states.state_value(site_name)
            if st in DENIALS:
                return ("ACCESS_STOP" if st == "denied" else "BLOCKED"), False
            if st != ENABLED:
                return "DISABLED", False
            now = self._clock()
            if self.site_state(site_name, now)[0] == SILENT:
                return "SILENT", False
            health = self.store.source_health(bookmaker, now)
            if health is None:
                return "HEALTHY", True
            usable, st_name = health
            return ("HEALTHY" if usable else st_name), usable

        def _perform(r_req: RefreshRequest):
            budget.phase = "gateway"
            if not self._verify_cond.acquire(timeout=budget.remaining()):
                return None
            try:
                self._reload_for_verify()
                generation = self.states.generation(site_name)
                started_at = self._clock()     # dôkaz až od dispatchu, nie od začiatku čakania na zámok
                remaining = budget.remaining()
                if not remaining:
                    return None
                if r_req.request_id in self._pending_verifies:
                    return STATUS_ERROR, None, "duplicate_request_id"
                budget.phase = "verify"
                rec = {
                    "site": site_name,
                    "req": r_req,
                    "generation": generation,
                    "deadline_at": started_at + remaining,
                    "done": False,
                    "status": STATUS_TIMEOUT,
                    "error": "deadline_exceeded",
                }
                self._pending_verifies[r_req.request_id] = rec
                try:
                    disabled_wakes = 0
                    while not rec["done"]:
                        rem = budget.remaining()
                        if rem <= 0:
                            return STATUS_TIMEOUT, None, "verify_deadline_exceeded"
                        self._verify_cond.wait(timeout=min(0.2, rem))
                        if rec["done"]:
                            break
                        # Enable/resume (nová generácia) alebo vypnutie počas čakania zneplatní revalidáciu hneď:
                        # nikdy sa nečaká na deadline. Vypnutie sa vyžaduje dvakrát po sebe, aby krátky blik
                        # disable+enable (kde platí generation zmena) nevrátil site_disabled namiesto generation.
                        self._reload_for_verify()
                        if self.states.generation(site_name) != rec["generation"]:
                            return STATUS_ERROR, None, "generation_changed_during_verify"
                        if self.states.state_value(site_name) != ENABLED:
                            disabled_wakes += 1
                            if disabled_wakes >= 2:
                                return STATUS_ERROR, None, "site_disabled_during_verify"
                        else:
                            disabled_wakes = 0
                finally:
                    if not rec["done"] and self._pending_verifies.get(r_req.request_id) is rec:
                        self._pending_verifies.pop(r_req.request_id, None)
            finally:
                self._verify_cond.release()
            if rec["status"] == STATUS_TIMEOUT:
                return STATUS_TIMEOUT, None, "verify_deadline_exceeded"
            budget.phase = "pump"
            pump = self._queue_refresh_pump(site_name)
            done, _ = wait([pump], timeout=budget.remaining())
            if not done or not budget.remaining():
                return STATUS_TIMEOUT, None, "pump_deadline_exceeded"
            pump.result()
            fx = _current()
            if rec["status"] != STATUS_REFRESHED:
                return rec["status"], fx, rec["error"]
            # Kontext revalidácie po ceste nezanikol: enable/resume (nová generácia) alebo vypnutie počas
            # čakania znehodnotí výsledok, aj keby oneskorený verify-result POST dorazil až potom.
            self._reload_for_verify()
            if self.states.generation(site_name) != rec["generation"]:
                return STATUS_ERROR, None, "generation_changed_during_verify"
            if self.states.state_value(site_name) != ENABLED:
                return STATUS_SOURCE_UNAVAILABLE, None, "site_disabled_during_verify"
            now_after = self._clock()
            if self.site_state(site_name, now_after)[0] == SILENT:
                return STATUS_SOURCE_UNAVAILABLE, None, "source_unavailable:SILENT"
            if fx is None:
                health = self.store.source_health(bookmaker, now_after)
                if health is not None and not health[0]:
                    return STATUS_SOURCE_UNAVAILABLE, None, f"source_unavailable:{health[1]}"
            bad = self._verify_proof(fx, r_req, started_at)
            if bad is not None:
                # Fixture v store vôbec nie je = dôkaz chýba (error, nie `not_found`): chýbajúci capture sa
                # nesmie zamieňať za potvrdenú neprítomnosť ponuky. Len preukázateľne chýbajúci trh/výber je not_found.
                missing = bad in ("requested_market_missing", "requested_selection_missing")
                return (STATUS_NOT_FOUND if missing else STATUS_ERROR), None, bad
            return STATUS_REFRESHED, fx, None

        while True:
            result = self._refresh_coordinator.execute(
                req, get_current=_current, get_source_state=_source_state, perform_refresh=_perform,
                wait_inflight=budget.wait_inflight,
            )
            # Vlastníkovi vypršal čas pred odoslaním lístka. Pre čakateľa ešte neprebehol žiaden zber.
            if not (result.deduplicated and result.status == STATUS_TIMEOUT
                    and result.error == "gateway_deadline_exceeded" and budget.remaining()):
                return result

    def _build_site_plans(self, now: float, names: list[str], peers: dict[str, Any], *,
                          overlap_cache: tuple[str | None, int, dict[str, Any]] | None = None,
                          overlap_key: tuple[str | None, int | None] = (None, None),
                          allow_skip_busy: bool = False) -> bool:
        """Stavia plán len pre znečistené stránky pod vlastným `site.lock` (nikdy globálny `_lock`).
        Pri kombinovanom pláne a zaneprázdnenej inej stránke s existujúcou cache neblokuje – vráti True."""
        overlap_snap = self.overlap.active_snapshot(now) if self.overlap is not None else None
        cached_entries = (
            overlap_cache[2]
            if (overlap_snap is not None and overlap_cache is not None
                and overlap_snap.epoch == overlap_cache[0] and overlap_snap.version == overlap_cache[1])
            else None
        )
        skipped_busy = False
        for name in names:
            site = self.sites[name]
            foreign = peers[name]
            if allow_skip_busy and site.plan_frag is not None:
                if not site.lock.acquire(blocking=False):
                    skipped_busy = True
                    continue
            else:
                site.lock.acquire()
            try:
                gen_before = site.plan_gen
                set_overlap = getattr(site.source, "set_overlap", None)
                if set_overlap is not None:
                    if overlap_snap is None:
                        entries = None
                    elif cached_entries is not None:
                        row = cached_entries.get(name)
                        entries = row["fixtures"] if row is not None else {}
                    else:
                        entries = self.overlap.book_entries(site.source.info.bookmaker, now)
                    set_overlap(entries)
                try:
                    frag = site.source.plan(now, foreign) or {}
                except Exception as e:
                    log.exception("%s: plan zlyhal", name)
                    site.error, frag = f"{type(e).__name__}: {e}", {}
                site.plan_frag = {
                    kind: value for kind, value in frag.items()
                    if kind not in ("at", "disabled", "sites", GEN_KEY, "generation_claimed")
                }
                site.plan_built_at = now
                site.plan_overlap_key = overlap_key
                site.plan_at = now if site.plan_gen == gen_before else now - PLAN_CACHE_SEC + 1
            finally:
                site.lock.release()
        return skipped_busy

    def record_refresh_disconnect(self) -> None:
        with self._disconnect_lock:
            self._refresh_disconnects += 1

    # ------------------------------------------------------------------ status

    @staticmethod
    def _has_internal_lock(source: Any) -> bool:
        """True len ak zdroj priamo vlastní vlastný threading zámok (nike/stake/tipsport)."""
        d = getattr(source, "__dict__", None)
        if not isinstance(d, dict) or "_lock" not in d:
            return False
        lock = d["_lock"]
        return (callable(getattr(lock, "acquire", None))
                and callable(getattr(lock, "release", None))
                and hasattr(lock, "__enter__"))

    def status(self, *, _timing: _StatusTiming | None = None) -> dict:
        # Rotácia pod _control_lock mení naraz export aj zdroj. Samotné status()
        # ani sumarizácia nesmú držať tento zámok; skontroluj až hotovú snímku.
        for attempt in range(2):
            result, sources = self._status_snapshot(_timing)
            with self._control_lock:
                sites = result["sites"]
                changed = {name for name, site in self.sites.items()
                           if site.source is not sources[name]
                           or site.gen_seen != sites[name]["generation"]
                           or site.gen_seen != self.states.generation(name)}
                if changed and attempt == 0:
                    continue
                if changed:
                    result["disabled"] = self.disabled()
                # Pri zlyhaní výmeny zostane starý objekt aj pod novou generáciou.
                # Blokáciu over aj po čítaní balíka, pod tým istým zámkom ako výmenu.
                for name, site in self.sites.items():
                    if not site.capture_blocked and name not in changed:
                        continue
                    error = "capture_blocked" if site.capture_blocked else "generation_changed"
                    sites[name].update(self._status_control(name, result["at"]), lifecycle=None,
                                       package={"error": error},
                                       source=_source_summary(site.module.SOURCE, None, result["at"]))
                break
        return result

    def _status_control(self, name: str, now: float) -> dict:
        state, reason = self.site_state(name, now)
        st = self.states.get(name)
        return {"state": state, "reason": reason, "since": st["since"], "by": st["by"],
                "generation": self.states.generation(name)}

    def _status_snapshot(self, _timing: _StatusTiming | None) -> tuple[dict, dict[str, Any]]:
        now = self._clock()
        sites = {}
        site_sources = {}
        # Rýchly sync mimo globálneho `_lock` (poriadok zámkov: site.lock -> _control_lock).
        if _timing is not None:
            start = time.monotonic_ns()
        try:
            self._sync_states()
        finally:
            if _timing is not None:
                _timing.sync_ns += time.monotonic_ns() - start
        for name, site in self.sites.items():
            src = site_sources[name] = site.source
            lc = site.lifecycle
            sites[name] = {
                "bookmaker": src.info.bookmaker, **self._status_control(name, now),
                "lifecycle": dict(lc) if lc else None,
                "disabled_contacts": site.disabled_contacts,
                "disabled_contact_at": site.disabled_contact_at,
                "collector_state": site.collector_state, "collector_state_at": site.collector_state_at,
                "traffic": _traffic_view(dict(site.traffic)),
                "contact_at": site.contact_at, "accepted": site.accepted, "rejected": dict(site.rejected),
                "last_accept_at": site.last_accept_at, "error": site.error,
                "last_accepted_capture_at": site.last_accepted_capture_at,
            }
        with self._lock:
            for name in self._bookmakers.keys() - self.sites.keys():
                persisted = self.states.get(name)
                state = persisted["state"] if persisted["state"] in DENIALS else DISABLED
                sites[name] = {**persisted, "bookmaker": self._bookmakers[name], "state": state,
                               "reason": persisted["reason"] if state != DISABLED else "bookmakers.json"}
            aux = {}
            for name, a in self.aux.items():
                st = self.states.get(name)
                aux[name] = {"parent": a.parent, "state": st["state"], "reason": st["reason"],
                             "since": st["since"], "contact_at": a.contact_at, "items": a.items,
                             "rejected": dict(a.rejected), "collector_state": a.collector_state,
                             "collector_state_at": a.collector_state_at, "traffic": _traffic_view(dict(a.traffic))}
            with self._automats_lock:
                automats = {k: vars(a).copy() for k, a in self.automats.items()}
            with self._disconnect_lock:
                broken_pipe = self._refresh_disconnects
            result = {"schema": SCHEMA, "role": "cdp-gateway", "at": now, "started_at": self.started_at,
                      "automats": automats,
                      "sites": sites, "aux": aux, "disabled": self.disabled(),
                      "telemetry": {k: {**{f: v for f, v in t.items() if f != "traffic"},
                                        "traffic": _traffic_view(dict(t.get("traffic") or {})),
                                        "state": self.states.get(TELEMETRY_SITE)["state"],
                                        "reason": self.states.get(TELEMETRY_SITE)["reason"]}
                                    for k, t in self.telemetry.items()},
                      "unrouted": dict(self.unrouted), "broken_pipe": broken_pipe,
                      "admission": self._admission.stats() if self._admission is not None else None}
        # Snímka store, package status a sumarizácia bežia mimo `_data_gate` a `_lock`:
        # self-locked zdroje (nike/stake/tipsport/synottip) používajú len vlastný `source._lock`;
        # nezamknuté zdroje používajú len vlastný `site.lock` (striktný poriadok site.lock -> source._lock).
        if _timing is not None:
            start = time.monotonic_ns()
        try:
            views = {(v.bookmaker, v.source): v for v in self.store.sources(now=now)}
        finally:
            if _timing is not None:
                _timing.store_ns += time.monotonic_ns() - start
        for name, src in site_sources.items():
            site = self.sites[name]
            if site.capture_blocked or site.source is not src:
                continue  # status() uzavrie snímku bez čakania na vyradený zdroj
            bookmaker, source_name = src.info.bookmaker, site.module.SOURCE
            if _timing is not None:
                start = time.monotonic_ns()
            try:
                if self._has_internal_lock(src):
                    pkg = src.status()
                else:
                    with site.lock:
                        pkg = site.source.status()
            except Exception as e:
                pkg = {"error": f"{type(e).__name__}: {e}"}
            if _timing is not None:
                fetched = time.monotonic_ns()
            sites[name]["package"] = _bounded_package(pkg)
            if _timing is not None:
                bounded = time.monotonic_ns()
            sites[name]["source"] = _source_summary(source_name, views.get((bookmaker, source_name)), now)
            if _timing is not None:
                _timing.observe(name, start, fetched, bounded, time.monotonic_ns())
        return result, site_sources


def _source_summary(name: str, v, now: float) -> dict:
    """Čo naozaj je v exporte: použiteľnosť, vek poslednej dávky a čerstvosť samotných kurzov."""
    if v is None:
        return {"name": name, "usable": False, "state": "no_data", "reasons": [], "age": None, "fixtures": 0,
                "fresh_fixtures": 0, "markets": 0, "selections": 0, "priced": 0, "newest_confirmed_at": None,
                "sports": {}}
    markets = selections = priced = fresh = 0
    newest = None
    sports: Counter = Counter()
    for f in v.fixtures:
        sports[f.sport or f.sport_raw or "?"] += 1
        newest = f.confirmed_at if newest is None else max(newest, f.confirmed_at)
        if f.confirmed_at + f.max_age >= now:
            fresh += 1
        markets += len(f.markets)
        for m in f.markets:
            selections += len(m.selections)
            for selection in m.selections:
                if selection.offered:
                    priced += 1
    return {"name": name, "usable": v.usable, "state": v.state, "reasons": list(v.reasons),
            "age": None if v.age is None else round(v.age, 1), "fixtures": len(v.fixtures), "fresh_fixtures": fresh,
            "markets": markets, "selections": selections, "priced": priced, "newest_confirmed_at": newest,
            "sports": dict(sports), "counters": v.counters, "rejects": [list(r) for r in v.rejects[-10:]]}


# ---------------------------------------------------------------------- HTTP

_LOOPBACK = ("127.0.0.1", "localhost", "::1")
GATEWAY_LISTEN_BACKLOG = 128


@dataclass(slots=True)
class _StatusTiming:
    """Len počas jednej odpovede. Trvanie získania statusu zahŕňa aj možné čakanie na zámky."""

    started_ns: int
    built_ns: int | None = None
    encoded_ns: int | None = None
    sync_ns: int = 0
    store_ns: int = 0
    slowest_site: str = "none"
    site_ns: int = 0
    source_status_ns: int = 0
    bound_ns: int = 0
    summary_ns: int = 0

    def observe(self, name: str, start: int, fetched: int, bounded: int, end: int) -> None:
        if self.slowest_site != "none" and end - start <= self.site_ns:
            return
        known = type(name) is str and name in KNOWN_SITES and _NAME.fullmatch(name)
        self.slowest_site = name if known else "other"
        self.site_ns = end - start
        self.source_status_ns = fetched - start
        self.bound_ns = bounded - fetched
        self.summary_ns = end - bounded


class _StatusLogWindow:
    """Samostatný limit pre pomalý úspech, odpojenie a ostatné chyby. Bez čakania na iný status."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next_ns = 0

    def report(self, t: _StatusTiming, outcome: str) -> None:
        end = time.monotonic_ns()
        total = end - t.started_ns
        if outcome == "ok" and total < 500_000_000:
            return
        if not self._lock.acquire(blocking=False):
            return
        try:
            if end < self._next_ns:
                return
            self._next_ns = end + 30_000_000_000
        finally:
            self._lock.release()
        built = end if t.built_ns is None else t.built_ns
        encoded = end if t.encoded_ns is None else t.encoded_ns
        ms = 1_000_000
        try:
            log.warning("gateway_status outcome=%s total_ms=%d status_ms=%d sync_ms=%d store_ms=%d "
                        "slowest_site=%s site_ms=%d source_status_ms=%d bound_ms=%d summary_ms=%d "
                        "serialize_ms=%d write_ms=%d",
                        outcome, total // ms, (built - t.started_ns) // ms, t.sync_ns // ms, t.store_ns // ms,
                        t.slowest_site, t.site_ns // ms, t.source_status_ns // ms, t.bound_ns // ms,
                        t.summary_ns // ms, (encoded - built) // ms, (end - encoded) // ms)
        except Exception:
            pass  # Porucha výlučne v loggeri nesmie zmeniť výsledok HTTP ani nahradiť pôvodnú výnimku.


class GatewayHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer s produkčným listen backlogom (predvolených 5 v stdlib preteká pri špičkách)."""

    request_queue_size = GATEWAY_LISTEN_BACKLOG


class _UploadAdmission:
    """Per-bookmaker upload a parse brána s globálnou pamäťovou poistkou (R20 Objective 1).

    Každá stávkovka má vlastný strop súbežných uploadov (`per_site_uploads`) a garantovaný
    normálny parse slot pre bežné dávky (`<= HEAVY_BODY_BYTES` / `<= HEAVY_DECOMPRESSED_BYTES`),
    takže ťažké dávky jedného zdroja (napr. SYNOTtip) nikdy nespôsobia HTTP 503 pre ostatné.
    Ťažké dávky zdieľajú globálny strop `max_heavy_parse` (`MAX_PARSE = 2`, < 1 GiB RAM).
    Malé kontrolné hlásenia (`<= MARKER_BYPASS_BYTES`, napr. `__surebet_blocked`) majú vyhradenú rezervu.
    """

    def __init__(self, *, site_count: int = 4, max_uploads: int | None = None,
                 max_uploads_per_site: int = MAX_UPLOADS_PER_SITE,
                 max_heavy_parse: int = MAX_PARSE,
                 max_normal_per_site: int = MAX_NORMAL_PARSE_PER_SITE) -> None:
        n = max(1, int(site_count))
        self._cond = threading.Condition()
        self._max_uploads_per_site = max(1, int(max_uploads_per_site))
        self._max_uploads = max(MAX_UPLOADS, self._max_uploads_per_site * n + 2) if max_uploads is None else max(1, int(max_uploads))
        self._max_control_uploads = max(4, n + 2)
        self._max_heavy_parse = max(1, int(max_heavy_parse))
        self._max_normal_per_site = max(1, int(max_normal_per_site))
        self._max_total_normal = max(6, n + 2)
        self._total_uploads = 0
        self._site_uploads: Counter[str] = Counter()
        self._control_uploads = 0
        self._site_control: Counter[str] = Counter()
        self._heavy_parses = 0
        self._total_normal_parses = 0
        self._site_normal_parses: Counter[str] = Counter()
        self._busy_503: Counter[str] = Counter()
        self._busy_503_by_site: Counter[str] = Counter()
        self._upload_disconnects = 0

    def record_503(self, stage: str, bucket: str) -> None:
        with self._cond:
            self._busy_503[stage] += 1
            if bucket in self._busy_503_by_site or len(self._busy_503_by_site) < 32:
                self._busy_503_by_site[bucket] += 1

    def record_upload_disconnect(self) -> None:
        with self._cond:
            self._upload_disconnects += 1

    def stats(self) -> dict[str, Any]:
        with self._cond:
            return {
                "busy_503": dict(self._busy_503),
                "busy_503_by_site": dict(self._busy_503_by_site),
                "upload_broken_pipe": self._upload_disconnects,
                "heavy_parses": self._heavy_parses,
                "normal_parses": self._total_normal_parses,
                "uploads": self._total_uploads,
            }

    def _wait_for(self, pred: Callable[[], bool], timeout: float) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        while not pred():
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                return False
            self._cond.wait(timeout=rem)
        return True

    def acquire_upload(self, bucket: str, size: int, timeout: float = 2.0, *,
                       is_control: bool | None = None) -> str | None:
        use_control = (
            (size <= MARKER_BYPASS_BYTES) if is_control is None
            else (bool(is_control) and size <= MARKER_BYPASS_BYTES)
        )
        with self._cond:
            if use_control:
                if not self._wait_for(
                    lambda: self._control_uploads < self._max_control_uploads and self._site_control[bucket] < 2,
                    timeout,
                ):
                    return None
                self._control_uploads += 1
                self._site_control[bucket] += 1
                return "control"
            if not self._wait_for(
                lambda: self._site_uploads[bucket] < self._max_uploads_per_site and self._total_uploads < self._max_uploads,
                timeout,
            ):
                return None
            self._total_uploads += 1
            self._site_uploads[bucket] += 1
            return "data"

    def release_upload(self, bucket: str, kind: str) -> None:
        with self._cond:
            if kind == "control":
                self._control_uploads = max(0, self._control_uploads - 1)
                self._site_control[bucket] = max(0, self._site_control[bucket] - 1)
                if not self._site_control[bucket]:
                    self._site_control.pop(bucket, None)
            else:
                self._total_uploads = max(0, self._total_uploads - 1)
                self._site_uploads[bucket] = max(0, self._site_uploads[bucket] - 1)
                if not self._site_uploads[bucket]:
                    self._site_uploads.pop(bucket, None)
            self._cond.notify_all()

    def acquire_parse(self, bucket: str, size: int, timeout: float = 2.0, *,
                      is_control: bool | None = None) -> str | None:
        use_control = (
            (size <= MARKER_BYPASS_BYTES) if is_control is None
            else (bool(is_control) and size <= MARKER_BYPASS_BYTES)
        )
        if use_control:
            return "control"
        with self._cond:
            if size > HEAVY_BODY_BYTES:
                if not self._wait_for(lambda: self._heavy_parses < self._max_heavy_parse, timeout):
                    return None
                self._heavy_parses += 1
                return "heavy"
            # Garantovaný 1 normálny slot na stávkovku (+ burst do max_uploads_per_site, ak je voľný globálny priestor).
            if not self._wait_for(
                lambda: (
                    self._site_normal_parses[bucket] < self._max_normal_per_site
                    or (
                        self._site_normal_parses[bucket] < self._max_uploads_per_site
                        and self._total_normal_parses < self._max_total_normal
                    )
                ),
                timeout,
            ):
                return None
            self._total_normal_parses += 1
            self._site_normal_parses[bucket] += 1
            return "normal"

    def upgrade_to_heavy(self, bucket: str, current_kind: str, timeout: float = 2.0) -> str | None:
        """Povýšenie po dekompresii nad HEAVY_DECOMPRESSED_BYTES (ochrana pred vysoko-komprimovanou dávkou)."""
        if current_kind == "heavy":
            return "heavy"
        with self._cond:
            if not self._wait_for(lambda: self._heavy_parses < self._max_heavy_parse, timeout):
                return None
            if current_kind == "normal":
                self._total_normal_parses = max(0, self._total_normal_parses - 1)
                self._site_normal_parses[bucket] = max(0, self._site_normal_parses[bucket] - 1)
                if not self._site_normal_parses[bucket]:
                    self._site_normal_parses.pop(bucket, None)
            self._heavy_parses += 1
            self._cond.notify_all()
            return "heavy"

    def release_parse(self, bucket: str, kind: str) -> None:
        if kind == "control":
            return
        with self._cond:
            if kind == "heavy":
                self._heavy_parses = max(0, self._heavy_parses - 1)
            elif kind == "normal":
                self._total_normal_parses = max(0, self._total_normal_parses - 1)
                self._site_normal_parses[bucket] = max(0, self._site_normal_parses[bucket] - 1)
                if not self._site_normal_parses[bucket]:
                    self._site_normal_parses.pop(bucket, None)
            self._cond.notify_all()


def make_server(gw: Gateway, host: str = "127.0.0.1", port: int = 8780, ingest_token: str = "",
                odds_token: str = "") -> ThreadingHTTPServer:
    """HTTP rozhranie brány. Upload/plán vyžadujú `X-Ingest-Token` vždy: automatizovaný prehliadač
    navštevuje cudzie stránky a tie by inak mohli na localhost podstrčiť vymyslené kurzy."""
    if not ingest_token:
        raise SystemExit("CDP_INGEST_TOKEN je povinný (zberač posiela X-Ingest-Token).")
    if host not in _LOOPBACK and not odds_token:
        raise SystemExit("Brána mimo localhost vyžaduje INGEST_REMOTE_TOKEN.")

    def ok(given: str | None, want: str) -> bool:
        return not want or hmac.compare_digest((given or "").encode(), want.encode())

    admission = _UploadAdmission(
        site_count=max(1, len(gw.sites)),
        max_uploads_per_site=MAX_UPLOADS_PER_SITE,
        max_heavy_parse=MAX_PARSE,
        max_normal_per_site=MAX_NORMAL_PARSE_PER_SITE,
    )
    gw._admission = admission
    allowed_site_buckets = set(gw.sites) | set(KNOWN_SITES) | {a for a, _ in AUX.values()} | {TELEMETRY_SITE, "other"}
    slow_status = _StatusLogWindow()
    status_disconnect = _StatusLogWindow()
    status_error = _StatusLogWindow()

    class Handler(BaseHTTPRequestHandler):
        server_version = "surebet-cdp-gateway"
        timeout = READ_TIMEOUT_SEC          # socket: hlavičky aj každé čítanie tela

        def log_message(self, *a):
            pass

        def _body(self, size: int) -> bytes | None:
            """Telo presne `size` bajtov do celkového limitu READ_TIMEOUT_SEC; inak None (neúplné/pomalé)."""
            deadline, chunks, left = time.monotonic() + READ_TIMEOUT_SEC, [], size
            try:
                while left > 0:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    # každé čítanie dostane len zvyšok času – inak sa dá limit prekročiť o celý timeout
                    self.connection.settimeout(remaining)
                    try:
                        chunk = self.rfile.read1(min(left, 1 << 16))
                    except OSError:     # vrátane socket timeoutu
                        return None
                    if not chunk:
                        return None
                    chunks.append(chunk)
                    left -= len(chunk)
                return b"".join(chunks) if time.monotonic() <= deadline else None
            finally:
                self.connection.settimeout(self.timeout)    # odpoveď sa nesmie odosielať so zvyškom limitu

        def _send(self, code: int, data: Any, *, timing: _StatusTiming | None = None) -> None:
            body = json.dumps(data, ensure_ascii=False, allow_nan=False, default=str).encode()
            if timing is not None:
                timing.encoded_ns = time.monotonic_ns()
            self._write_response(code, body)

        def _send_status(self) -> None:
            timing = _StatusTiming(time.monotonic_ns())
            try:
                data = gw.status(_timing=timing)
                timing.built_ns = time.monotonic_ns()
                self._send(200, data, timing=timing)
            except Exception as exc:
                if timing.built_ns is None:
                    status_error.report(timing, "status_error")
                elif timing.encoded_ns is None:
                    status_error.report(timing, "serialize_error")
                elif isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
                    status_disconnect.report(timing, "disconnected")
                else:
                    status_error.report(timing, "write_error")
                raise
            slow_status.report(timing, "ok")

        def _write_response(self, code: int, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _automat(self) -> str:
            name = self.headers.get("X-Surebet-Automat", "")
            return name if _NAME.match(name) else "unknown"

        def _site_bucket(self, path: str) -> str:
            if path == "/api/extension-heartbeat":
                return "heartbeat"
            raw = (self.headers.get("X-Surebet-Site") or "").strip().lower()
            return raw if raw in allowed_site_buckets else "shared"

        def _collector(self) -> bool:
            if ok(self.headers.get("X-Ingest-Token"), ingest_token):
                return True
            self._send(403, {"error": "Zlý token"})
            return False

        def _parse_url(self):
            try:
                return urlparse(self.path)
            except ValueError:
                self._send(400, {"error": "bad_request"})
                return None

        def do_GET(self):
            url = self._parse_url()
            if url is None:
                return
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            if url.path == "/healthz":
                return self._send(200, {"ok": True, "role": "cdp-gateway", "note": "readiness, nie dôkaz zberu"})
            if url.path in ("/api/ingest-wanted", "/api/ingest-verify"):
                if self._collector():
                    gw.touch(self._automat())
                    if url.path == "/api/ingest-wanted":
                        site_q = (q.get("site") or "").strip().lower()
                        sf = site_q if site_q in gw.sites else None
                        return self._send(200, gw.plan(site_filter=sf))
                    return self._send(200, gw.pending_verifications())
                return
            if not ok(self.headers.get(wire.TOKEN_HEADER), odds_token):
                return self._send(403, {"error": "forbidden"})
            if url.path == "/api/status":
                return self._send_status()
            wire.respond_http(self, gw.store, url.path, q)

        def do_POST(self):
            received_at = time.monotonic()
            url = self._parse_url()
            if url is None:
                return
            path = url.path
            if path in (wire.PREFIX + "boost", wire.PREFIX + "refresh"):
                if not ok(self.headers.get(wire.TOKEN_HEADER), odds_token):
                    return self._send(403, {"error": "forbidden"})
                try:
                    size = int(self.headers.get("Content-Length") or "0")
                    if not 0 < size <= wire.MAX_BOOST_BODY:
                        raise ValueError("size")
                    raw = self._body(size)
                    if raw is None:
                        raise ValueError("body")
                    body = _strict_json_loads(raw)
                except (ValueError, KeyError, TypeError, RecursionError):
                    return self._send(400, {"error": "bad_request"})
                if path == wire.PREFIX + "boost":
                    try:
                        book, ids, items = parse_boost_payload(body, max_ids=wire.MAX_BOOST_IDS)
                    except ValueError:
                        return self._send(400, {"error": "bad_request"})
                    ttl = min((it.ttl_sec for it in items), default=120.0)
                    accepted = gw.accept_boost(book, ids, ttl_sec=ttl)
                    return self._send(200, {"ok": True, "accepted": accepted})
                try:
                    req = RefreshRequest.from_json(body)
                except ValueError:
                    return self._send(400, {"error": "bad_request"})
                res = gw.request_refresh(req, received_at=received_at)
                payload = json.dumps(res.to_json(), ensure_ascii=False, allow_nan=False, default=str).encode()
                try:
                    return self._write_response(200, payload)
                except (BrokenPipeError, ConnectionResetError):
                    self.close_connection = True
                    gw.record_refresh_disconnect()
                    log.warning("refresh_client_disconnected port=%d status=%s elapsed_ms=%d",
                                self.client_address[1], res.status, res.elapsed_ms)
                    return
            if path in ("/api/ingest-nike-generation", "/api/ingest-stake-generation"):
                stake = path == "/api/ingest-stake-generation"
                if not self._collector():
                    return
                try:
                    size = int(self.headers.get("Content-Length") or "0")
                    if not 0 < size <= wire.MAX_BOOST_BODY:
                        raise ValueError("size")
                    raw = self._body(size)
                    if raw is None:
                        raise ValueError("body")
                    body = _strict_json_loads(raw)
                    if not isinstance(body, dict):
                        raise ValueError("shape")
                    previous, claim = body["previous"], body["claim"]
                    if isinstance(previous, float) and previous.is_integer():
                        previous = int(previous)            # integrálny float ako v ingest fencingu
                    if isinstance(previous, bool) or not isinstance(previous, int) or previous < 0:
                        raise ValueError("previous")
                    if not isinstance(claim, str) or (
                            not _UUID.match(claim)
                            and not (stake and claim.startswith(_REVOKE_PREFIX)
                                     and _UUID.match(claim[len(_REVOKE_PREFIX):]))):
                        raise ValueError("claim")
                except (ValueError, KeyError, TypeError, RecursionError):
                    return self._send(400, {"error": "bad_request"})
                gw.touch(self._automat())
                register = gw.claim_stake_generation if stake else gw.claim_nike_generation
                out = register(previous, claim)
                if out["error"] == "unknown_site":
                    return self._send(404, {"error": "unknown_site", "generation": out["generation"]})
                if out["error"] == "state_store_error":
                    return self._send(500, {"error": "state_store_error"})
                if not out["ok"]:
                    return self._send(409, {"generation": out["generation"], "advanced": False,
                                            **({"claimed": out["claimed"]} if stake else {}), "error": out["error"]})
                return self._send(200, {"generation": out["generation"], "advanced": out["advanced"], "ok": True})
            if path == "/api/ingest-verify-result":
                if not self._collector():
                    return
                try:
                    size = int(self.headers.get("Content-Length") or "0")
                    if not 0 < size <= wire.MAX_BOOST_BODY:
                        raise ValueError("size")
                    raw = self._body(size)
                    if raw is None:
                        raise ValueError("body")
                    body = _strict_json_loads(raw)
                    if not isinstance(body, dict):
                        raise ValueError("shape")
                    raw_rid = body["request_id"]
                    if not isinstance(raw_rid, str) or not raw_rid:
                        raise ValueError("request_id")
                    raw_ok = body.get("ok", False)
                    if not isinstance(raw_ok, bool):
                        raise ValueError("ok")
                    raw_err = body.get("error")
                    if raw_err is not None and not isinstance(raw_err, str):
                        raise ValueError("error")
                    rid, ok_flag, err = raw_rid, raw_ok, raw_err
                except (ValueError, KeyError, TypeError, RecursionError):
                    return self._send(400, {"error": "bad_request"})
                found = gw.submit_verify_result(rid, ok_flag=ok_flag, error=err, generation=body.get("generation"))
                if found == "stale_generation":
                    return self._send(409, {"ok": False, "error": "stale_generation"})
                return self._send(200 if found else 404, {"ok": bool(found)})
            if path not in ("/api/ingest", "/api/extension-heartbeat"):
                return self._send(404, {"error": "not_found"})
            if not self._collector():
                return
            try:
                size = int(self.headers.get("Content-Length") or "-1")
            except ValueError:
                size = -1
            if size < 0 or size > MAX_BODY:
                self.close_connection = True
                return self._send(413 if size > MAX_BODY else 411, {"error": "size"})
            is_gzip = self.headers.get("X-Gzip") == "1" or self.headers.get("Content-Encoding") == "gzip"
            # Kontrolná rezerva patrí len nekomprimovaným malým markerom (<= 4 KiB: heartbeat / __surebet_blocked),
            # nikdy nie komprimovaným dátovým dávkam, ktoré sa stlačili pod 4 KiB.
            is_control = (not is_gzip) and size <= MARKER_BYPASS_BYTES
            bucket = self._site_bucket(path)
            upload_kind = admission.acquire_upload(bucket, size, timeout=2.0, is_control=is_control)
            if upload_kind is None:    # preťaženie: automat dávku zopakuje, nič sa nestratí
                admission.record_503("upload", bucket)
                log.warning("upload_busy_503 stage=upload site=%s size=%d gzip=%s", bucket, size, is_gzip)
                self.close_connection = True
                try:
                    return self._send(503, {"error": "busy"})
                except (BrokenPipeError, ConnectionResetError):
                    admission.record_upload_disconnect()
                    return
            try:
                self._upload(path, size, bucket, is_gzip=is_gzip, is_control=is_control)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
                admission.record_upload_disconnect()
                log.warning("upload_client_disconnected site=%s size=%d gzip=%s elapsed_ms=%d",
                            bucket, size, is_gzip, int((time.monotonic() - received_at) * 1000))
            finally:
                admission.release_upload(bucket, upload_kind)

        def _upload(self, path: str, size: int, bucket: str, *, is_gzip: bool = False,
                    is_control: bool = False) -> None:
            raw = self._body(size)
            if raw is None:
                self.close_connection = True
                return self._send(400, {"error": "incomplete_body"})
            parse_kind = admission.acquire_parse(bucket, size, timeout=2.0, is_control=is_control)
            if parse_kind is None:     # pamäť viazaná počtom súbežných spracovaní, nie len týmto telom
                admission.record_503("parse", bucket)
                log.warning("upload_busy_503 stage=parse site=%s size=%d gzip=%s", bucket, size, is_gzip)
                self.close_connection = True
                return self._send(503, {"error": "busy"})
            try:    # povolenie platí až do odpovede: `body` žije aj počas čakania na zámok v `gw.ingest`
                try:
                    if is_gzip:
                        d = zlib.decompressobj(16 + zlib.MAX_WBITS)
                        if parse_kind == "heavy":
                            raw = d.decompress(raw, MAX_JSON)
                            if d.unconsumed_tail:
                                return self._send(413, {"error": "decompressed_size"})
                            if not d.eof or d.unused_data:      # useknutý alebo zlepený gzip = neúplný upload
                                return self._send(400, {"error": "incomplete_gzip"})
                        else:
                            # Ohraničená 1. fáza gunzip (<= HEAVY_DECOMPRESSED_BYTES + 1 B) PRED upgrade_to_heavy(),
                            # aby čakajúca gzip bomba nikdy nedržala v RAM až MAX_JSON (96 MiB) pred pridelením slotu.
                            first_limit = min(MAX_JSON, HEAVY_DECOMPRESSED_BYTES + 1)
                            head = d.decompress(raw, first_limit)
                            del raw
                            if d.unconsumed_tail or len(head) > HEAVY_DECOMPRESSED_BYTES:
                                upgraded = admission.upgrade_to_heavy(bucket, parse_kind, timeout=2.0)
                                if upgraded is None:
                                    admission.record_503("upgrade_heavy", bucket)
                                    log.warning("upload_busy_503 stage=upgrade_heavy site=%s size=%d gzip=%s", bucket, size, is_gzip)
                                    self.close_connection = True
                                    return self._send(503, {"error": "busy"})
                                parse_kind = upgraded
                                tail_limit = MAX_JSON - len(head)
                                if d.unconsumed_tail and tail_limit <= 0:
                                    return self._send(413, {"error": "decompressed_size"})
                                tail = d.decompress(d.unconsumed_tail, tail_limit) if d.unconsumed_tail else b""
                                if d.unconsumed_tail:
                                    return self._send(413, {"error": "decompressed_size"})
                                if not d.eof or d.unused_data:      # useknutý alebo zlepený gzip = neúplný upload
                                    return self._send(400, {"error": "incomplete_gzip"})
                                raw = head + tail if tail else head
                                del head, tail
                            else:
                                if not d.eof or d.unused_data:      # useknutý alebo zlepený gzip = neúplný upload
                                    return self._send(400, {"error": "incomplete_gzip"})
                                raw = head
                                del head
                    elif parse_kind != "heavy" and len(raw) > HEAVY_DECOMPRESSED_BYTES:
                        upgraded = admission.upgrade_to_heavy(bucket, parse_kind, timeout=2.0)
                        if upgraded is None:
                            admission.record_503("upgrade_heavy", bucket)
                            log.warning("upload_busy_503 stage=upgrade_heavy site=%s size=%d gzip=%s", bucket, size, is_gzip)
                            self.close_connection = True
                            return self._send(503, {"error": "busy"})
                        parse_kind = upgraded
                    nodes = raw.count(b",") + raw.count(b"[") + raw.count(b"{")
                    if nodes > MAX_NODES:   # bajtový strop nestačí: husté malé hodnoty žerú pamäť násobne
                        return self._send(413, {"error": "too_many_nodes", "max": MAX_NODES})
                    body = _strict_json_loads(raw)
                except (zlib.error, gzip.BadGzipFile, ValueError, UnicodeDecodeError, RecursionError):
                    return self._send(400, {"error": "bad_body"})
                del raw     # surové (aj rozbalené) bajty počas spracovania položiek netreba
                automat = self._automat()
                if path == "/api/extension-heartbeat":
                    gw.heartbeat(automat, body)
                    return self._send(200, {"ok": True})
                items = body["items"] if isinstance(body, dict) and isinstance(body.get("items"), list) else [body]
                if len(items) > MAX_ITEMS:      # starý panel by zvyšok ticho zahodil; tu je strata viditeľná
                    return self._send(413, {"error": "too_many_items", "max": MAX_ITEMS})
                res = gw.ingest(items, automat)
                del body, items
                if res["rejected"].get("denial_not_persisted"):     # 2xx by automatovi dovolilo zmazať záznam
                    res["ok"] = False
                    return self._send(503, {"error": "denial_not_persisted", **res})
                self._send(200, res)
            finally:
                admission.release_parse(bucket, parse_kind)

    return GatewayHTTPServer((host, port), Handler)


def run_pump(gw: Gateway, stop: threading.Event, every: float = PUMP_SEC) -> threading.Thread:
    def loop():
        while not stop.wait(every):
            gw.pump()

    t = threading.Thread(target=loop, daemon=True, name="cdp-gateway-pump")
    t.start()
    return t
