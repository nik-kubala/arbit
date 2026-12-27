"""Spustenie scannera.

    python -m surebet.main --demo --once     # ukážka bez API kľúča
    python -m surebet.main --once            # jedno skenovanie s The Odds API
    python -m surebet.main                   # beží dookola každých INTERVAL_SEC
"""
from __future__ import annotations

import argparse
import gc
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType

import requests

from . import config, match_profiles, publication
from .owner_stake import total_stake
from .hybrid import stats as hybrid_stats
from .bet365_chrome import stats as bet365_chrome_stats, tennis_comps as _bc_tennis_comps
from dataclasses import replace

from .arbitrage import alternative, book_ok, classify_opportunities, find_split, find_surebets
from .ingestion.registry import infos as _bookmaker_infos
from .scanner_arb_history import (begin_quiesce, detected, decided, drain_history, interrupt_run_history, quiesced,
                                  scan_admissible)
from .matcher import member_orientation, merge_sources, resolve, resolve_verified
from .match_store import evidence_snapshot, note_candidate
from .models import SnapshotMarkets
from .publication import delivery_id, native_fields, validate_current
from .notifier import ConsoleNotifier, TelegramNotifier, format_alt, format_message, format_others, format_provisional, market_label, reason_sk, send_checked
from .tracker import TipTracker
from .incremental import ArbMemo
from .incremental_match import MatchMemo

log = logging.getLogger("surebet")
STATE_FILE = Path("state.json")            # posledný sken – číta ho webový panel
LIVE_STATE_FILE = Path("live_state.json")  # posledný live sken
HISTORY_FILE = Path("surebets_history.jsonl")      # každý odoslaný surebet (1 riadok = 1 JSON)
SENT_FILE = Path("sent.json")              # čo už bolo odoslané – prežije reštart
PROV_SENT_FILE = Path("provisional_sent.json")      # neisté tipy (D2): vlastný dedup, nikdy nezmiešaný s confirmed
PROV_HISTORY_FILE = Path("surebets_provisional.jsonl")   # história neistých tipov – vidí ju len operátor/panel
TRACKER = TipTracker()                     # ako dlho odoslané tipy ešte platia (tips_tracking.jsonl)

MATCH_STORE = None            # trvalý register párovania (WP2.B1/B2); None = vypnutý
_STORE_WARNED = [False]      # chorý register: upozornenie operátorovi LEN RAZ
_ARB_ENGINES: dict[bool, ArbMemo] = {}   # inkrementálna arbitráž: jedna pamäť na vlákno skenu (prematch / LIVE)
_QUIESCE = threading.Event()          # pre-stop handshake: po nastavení producenti dobehnú aktívny sken a nový už neadmitujú
_LOOP_WAKE = threading.Event()       # preruší prematch pacing/idle sleep; feed.wait rieši feed.wake()
_PREMATCH_QUIESCED = threading.Event()  # main thread opustil prematch slučku a parkuje (živý PID)
_PARK = threading.Event()            # nikdy nenastavená: park main threadu do normálneho SIGINT/SIGTERM
_MATCH_MEMO: list[MatchMemo] = []       # inkrementálne párovanie prematch (vlákno prematch skenu)


def _arb_engine(live: bool) -> ArbMemo | None:
    """Pamäť hľadania pre daný sken; None = plný prepočet (ARB_INCREMENTAL / ARB_INCREMENTAL_LIVE = 0)."""
    if not (config.ARB_INCREMENTAL_LIVE if live else config.ARB_INCREMENTAL):
        return None
    eng = _ARB_ENGINES.get(live)
    if eng is None:
        eng = _ARB_ENGINES[live] = ArbMemo(check_every=config.ARB_CHECK_EVERY)
    return eng


def _resolve(sources, live: bool, overrides, evidence):
    # Overená vrstva produkčného profilu (tá istá ako dráha A v Inspectore); profil B scanner nikdy nečíta.
    prod = match_profiles.scanner_production()
    spelling = prod["spelling_tolerance"]
    anchor_bridge = prod.get("anchor_bridge", False)
    if live or not config.MATCH_INCREMENTAL:
        return resolve_verified(sources, overrides=overrides, evidence=evidence, propose=note_candidate,
                                spelling=spelling, anchor_bridge=anchor_bridge)
    if not _MATCH_MEMO:
        _MATCH_MEMO.append(MatchMemo(check_every=config.MATCH_CHECK_EVERY))
    return resolve_verified(sources, overrides=overrides, evidence=evidence, memo=_MATCH_MEMO[0],
                            propose=note_candidate, spelling=spelling, anchor_bridge=anchor_bridge)

def _publication_guard(max_age, refresh_proofs=None):
    """Čítaj iba lokálny store: odobratie/prerušenie zdroja musí platiť aj pred odoslaním.
    PREMATCH navyše cez publikačnú politiku čerstvosti (`publication.prematch_policy`: max. 30 s,
    15 s pri zisku ≥ 10 %) a cez trvalú vynútenú revalidáciu: zisk ≥ 20 % (a ostatné anomálie
    `consistency`) musí od svojho prvého spozorovania obstáť s čerstvo potvrdenými nohami
    (`pending_recheck`), inak sa tip nepublikuje ani neupravuje."""
    from .ingestion.runtime import STORE

    def anomalies(cand_key):
        hit = _ANOMALY_RECHECK.get(cand_key)
        return (hit[0], hit[1]) if hit is not None else None

    def allowed(*bets):
        now = time.time()
        for sb in bets:
            if sb.event.live:
                continue                       # LIVE politika čerstvosti je mimo tejto vrstvy
            if refresh_proofs and not _refresh_proven(sb, refresh_proofs):
                return False
            key = f"{sb.event.id}|{sb.market}"
            if key in _ANOMALY_RECHECK:
                continue                       # vynútená revalidácia trvá, kým nohy neobstoja v bráne
            hit = _publish_anomaly(sb, now)
            if hit is not None:
                _ANOMALY_RECHECK[key] = (hit, now)
        return validate_current(bets, evidence_snapshot(), max_age, STORE,
                                policy=publication.prematch_policy(), anomalies=anomalies)

    return allowed


_ANOMALY_RECHECK: dict[str, tuple] = {}     # cand_key -> (PriceAnomalyReport, čas prvého spozorovania)


def _publish_anomaly(sb, now: float):
    """Cenová anomália vyžadujúca revalidáciu pred publikáciou. Spočíta sa len pre zisk ≥ 20 %
    (povinná revízia) – lacnejšie kandidáty kryje per-nohová čerstvosť publikačnej politiky."""
    from . import consistency
    pol = publication.prematch_policy()
    if not pol.requires_high_roi_review(sb.profit_pct):
        return None
    report = consistency.evaluate_price_anomalies(sb, now=now, policy=pol)
    return report if report.requires_recheck else None


def _prune_anomaly_recheck(now: float | None = None) -> None:
    """Uložené revalidácie staršie ako jeden deň patria kandidátom dávno mimo publikácie."""
    t = now or time.time()
    for key in [k for k, (_, first) in _ANOMALY_RECHECK.items() if t - first > 86400]:
        _ANOMALY_RECHECK.pop(key, None)


def store_open() -> None:
    """Otvorí register podľa MATCH_STORE (WP2.B2): pri chybe jeden operátorský alert a fallback."""
    global MATCH_STORE
    from . import match_store
    try:
        MATCH_STORE = match_store.open_default()
        if MATCH_STORE is None:
            return
        MATCH_STORE.load()
        if not MATCH_STORE.health["ok"] or MATCH_STORE.health["stateless"]:
            _store_warn()
    except Exception:  # noqa: BLE001 – register nikdy nesmie zrútiť štart scannera
        log.exception("Register párovania sa neotvoril – bežím stateless")
        MATCH_STORE = None
        try:
            from .match_store import MatchStore
            MATCH_STORE = MatchStore()   # stateless inštancia: aspoň zrkadlo override
            MATCH_STORE.load()
        except Exception:  # noqa: BLE001
            MATCH_STORE = None
        _store_warn()

def _store_warn() -> None:
    global MATCH_STORE
    if _STORE_WARNED[0] or MATCH_STORE is None:
        return
    _STORE_WARNED[0] = True
    log.error("Register párovania nedostupný: %s", MATCH_STORE.health)
    try:
        from .alerts import _targets
        for n in _targets():
            n.send("⚠️ <b>Register párovania nedostupný</b> – bežím bez neho "
                   f"({MATCH_STORE.status().get('warning') or 'chyba'}). "
                   "Párovanie beží z pamäte, verdikty prežijú v JSON zrkadle.")
    except Exception:  # noqa: BLE001
        pass

def store_close() -> None:
    global MATCH_STORE
    if MATCH_STORE is not None:
        try:
            MATCH_STORE.flush(5)
            MATCH_STORE.close()
        except Exception:  # noqa: BLE001
            log.exception("Zatvorenie registra zlyhalo")
        MATCH_STORE = None



def load_sent() -> dict[str, dict]:
    try:
        data = json.loads(SENT_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_sent(sent: dict[str, dict]) -> None:
    now = time.time()
    # zápasy, ktoré už začali (s rezervou 3 h), zabudni
    keep = {k: v for k, v in sent.items() if isinstance(v, dict) and v.get("start", now) > now - 3 * 3600}
    sent.clear()
    sent.update(keep)
    try:
        _write_json_atomic(SENT_FILE, sent)
    except OSError:
        log.exception("Zápis sent.json zlyhal")


def _sb_dict(sb, first_seen: float | None = None) -> dict:
    ev = sb.event
    d = {
        "key": sb.key, "profit": sb.profit_pct, "sport": ev.sport, "league": ev.league,
        "live": ev.live, "score": ev.score, "clock": ev.clock,
        "home": ev.home, "away": ev.away, "start": ev.start.isoformat(),
        "market": market_label(sb.market), "total_stake": sb.total_stake,
        "canonical_market": sb.market,
        "klass": getattr(sb, "klass", "confirmed"),
        "reasons": [reason_sk(r) for r in (getattr(sb, "reasons", None) or [])],
        "settlement": getattr(sb, "settlement", "unverified"),
        "risks": [reason_sk(r) for r in (getattr(sb, "risks", None) or [])],
        "basis": getattr(sb, "basis", "unknown"),
        "assumptions": [reason_sk(a) for a in (getattr(sb, "assumptions", None) or [])],
        "canonical_id": getattr(ev, "canonical_id", None),
        "identity_verified": sb.identity_verified,
        "identity_valid_until": sb.identity_valid_until,
        "legs": [{"bookmaker": l.bookmaker, "outcome": l.outcome, "price": l.price,
                  "stake": l.stake, "link": l.link, "updated": l.updated, "slip": l.slip,
                  **native_fields(l)} for l in sb.legs],
        "first_seen": first_seen,
    }
    if getattr(sb, "klass", "confirmed") != "confirmed":
        # neistý tip: dôvody aj v pôvodných kódoch (panel rozhranie / testy) a zdrojové zápasy skupiny
        d["reason_codes"] = list(getattr(sb, "reasons", None) or [])
        g = getattr(sb, "prov_group", None)
        if g is not None:
            d["members"] = list(getattr(g, "members", None) or [])
            d["evidence"] = getattr(g, "evidence", None) or {}
            d["orientation_free"] = bool(getattr(g, "orientation_free", False))
    return d


def _write_json_atomic(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


# WP4.2 (plán 10.3 bod 4): diagnostiky mimo skenovacieho vlákna – sken len uverejní snapshot (odkazy; objekty
# sa po skene už nijako nemenia), vlastné vlákno ich raz za DIAG_INTERVAL_SEC prepočíta a pripojí do state.json.
# Sken tak nestrávi čas drahými preskúmaniami (P5: druhé celé zlúčenie v _match_diff, _near_misses, audity).
_DIAG_LOCK = threading.Lock()
_DIAG: dict = {"snaps": {"pre": None, "live": None}, "last_pre": 0.0, "last_live": 0.0}


def _state_write(path: Path, payload: dict) -> None:
    """Jediný zapisovateľ state.json (pod _DIAG_LOCK): k existujúcemu obsahu pripojí payload – kľúče
    diagnostík z ich vlákna tak sken nesmaže a naopak (inak by sa navzájom prepisovali, WP4.2)."""
    with _DIAG_LOCK:
        try:
            current = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):        # neexistuje / porušený JSON -> čistý zápis payloadu
            current = {}
        current.update(payload)
        _write_json_atomic(path, current)


def _diag_publish(events: list, pair_sources: list | None = None, live: bool = False, *,
                  continuous: bool = False) -> None:
    """Sken odovzdá výsledok diagnostikám (WP4.2) – len odkazy (kontrakt scanneru: zdroje ani
    spárované zápasy sa po skene nijako nemenia, kurzy sú immutable objekty)."""
    if not config.DIAG_INTERVAL_SEC:
        return
    with _DIAG_LOCK:
        kind = "live" if live else "pre"
        now = time.time()
        # Trvalý skener dodá čerstvý sken po intervale; medzičasom netreba držať celú ponuku.
        if continuous and now - _DIAG[f"last_{kind}"] < config.DIAG_INTERVAL_SEC:
            return
        _DIAG["snaps"][kind] = (now, pair_sources, events, live)


def _diag_run(snapshot) -> dict:
    """Čisto diagnostické výpočty nad snapshotom skenu (WP4.2) – bežia mimo skenovacieho vlákna.
    Vráti patch do state.json; LIVE snapshot zapisuje live_research.jsonl (štúdia live surebetov)."""
    _, pair_sources, events, live = snapshot
    if live:
        _research(events)
        return {}
    t0 = time.time()
    _safe(_match_diff, pair_sources, events)    # naplní _MDIFF (vnútorná cache raz za 5 min)
    out = {"pairs": _safe(_pair_stats, events), "coverage": _safe(_coverage, events),
           "pair_audit": _safe(_pair_audit, events), "league_gaps": _safe(_league_gaps, events),
           "market_families": _safe(_market_families, events), "near_misses": _safe(_near_misses, events),
           "match_diff": _MDIFF["data"], "ext_check": _safe(_ext_check, events),
           "b365_budget": _safe(_b365_budget),
           "diag": {"at": time.time(), "sec": round(time.time() - t0, 1)}}
    log.info("Diagnostiky: %d zápasov za %.1f s", len(events), time.time() - t0)
    return out


def _diag_tick(now: float | None = None) -> bool:
    """Jedno kolo diagnostík (prematch aj LIVE majú vlastný snapshot aj interval). Vráti True, ak sa niečo počítalo."""
    now = now if now is not None else time.time()
    ran = False
    for kind in ("pre", "live"):
        with _DIAG_LOCK:
            snap = _DIAG["snaps"][kind]
            if (snap is None or snap[0] <= _DIAG[f"last_{kind}"]
                    or now - _DIAG[f"last_{kind}"] < config.DIAG_INTERVAL_SEC):
                continue
            _DIAG[f"last_{kind}"] = now     # nárok sa berie pred behom: po chybe sa kolo nezacyklí
            _DIAG["snaps"][kind] = None
        ran = True
        try:
            patch = _diag_run(snap)
            if patch:
                _state_write(STATE_FILE, patch)
        except Exception:  # noqa: BLE001 – diagnostiky nesmú zhodiť scanner
            log.exception("Diagnostiky zlyhali")
    return ran


def diag_loop() -> None:
    log.info("Diagnostiky na vlastnom vlákne (raz za %.0f s)", config.DIAG_INTERVAL_SEC)
    while not _QUIESCE.is_set():
        _QUIESCE.wait(2)
        if not _QUIESCE.is_set():
            _diag_tick()

def build_providers(demo: bool, once: bool = False):
    if demo:
        from .providers.demo import DemoSourceA, DemoSourceB
        return [DemoSourceA(), DemoSourceB()]
    from .ingestion import registry, runtime
    from .bookmaker_config import load_bookmaker_config
    disabled = load_bookmaker_config().disabled_keys()
    owned = registry.replaced(set(config.BOOKMAKERS) | disabled)
    providers = []
    if config.BET365_CHROME_HYBRID and "pulsescore:bet365" not in owned and (
            "extension" not in config.PROVIDERS or not config.PULSESCORE_KEY
            or not {"bet365", "bet365detail"}.intersection(config.PROVIDERS)):
        raise SystemExit("Bet365 Chrome hybrid vyžaduje extension, bet365/bet365detail a PULSESCORE_KEY.")
    if config.HYBRID_ENABLED and ("extension" not in config.PROVIDERS or not config.PULSESCORE_KEY):
        raise SystemExit("Hybrid vyžaduje extension v PROVIDERS a PULSESCORE_KEY.")
    ps_books = list(config.PULSESCORE_BOOKS)
    ps_books += [b for b in config.CRYPTO_BOOKS if b not in ps_books]   # krypto režim: vlastný limit každej stávkovky
    ps_real = list(ps_books)       # zdroje, ktoré naozaj nahrádzajú Chrome (bez tieňových)
    ps_books += [b for b in config.MARKET_FETCH if b not in ps_books]   # regionálne trhy (regional.py)
    if config.HYBRID_ENABLED or config.HYBRID_SHADOW:
        for _b in ("fortuna-sk", "doxxbet-sk"):     # 10. 11.: hybrid aj pre DOXXbet (je na PulseScore)
            if _b not in ps_books:
                ps_books.append(_b)
    if config.HYBRID_ENABLED:
        ps_real = list(ps_books)
    if "tipsport" in config.PROVIDERS and "tipsport" not in disabled:
        from .providers.tipsport import Tipsport
        providers.append(Tipsport())
    if "extension" in config.PROVIDERS:          # kurzy z Chrome rozšírenia (Fortuna, Niké, DOXXbet)
        from .providers import Throttled
        from .providers.extension import ExtensionFeed
        extension_books = list(config.EXTENSION_BOOKS)
        for _b in (("fortuna", "doxxbet") if config.HYBRID_ENABLED else ()):
            if _b not in extension_books:
                extension_books.append(_b)
        if config.TIPSPORT_WEB_FEED and "tipsport" not in extension_books:
            extension_books.append("tipsport")   # 11. 11. 2026: zoznamy tipsport.sk zo samostatného zberača
        if config.TIPOS_FEED and "tipos" not in extension_books:
            extension_books.append("tipos")      # 11. 11. 2026: Tipos zo samostatného zberača
        if config.SYNOTTIP_FEED and "synottip" not in extension_books:
            extension_books.append("synottip")   # 12. 11. 2026: Synottip (rovnaký systém ako Tipos)
        if config.STAKE_FEED and "stake" not in extension_books:
            extension_books.append("stake")      # 13. 11. 2026: Stake zo samostatného zberača (tipy len súkromne)
        for book in extension_books:
            if book in disabled or f"ext:{book}" in owned:
                log.info("Chrome zdroj %s preskočený – stávkovku dodáva adaptér z BOOKMAKERS", book)
                continue
            if config.PULSESCORE_KEY and not config.HYBRID_ENABLED and (
                    (book == "fortuna" and "fortuna-sk" in ps_real) or (book == "doxxbet" and "doxxbet-sk" in ps_real)
                    or (book == "nike" and "nike-sk" in ps_real)):
                continue   # jeden aktívny zdroj stávkovky; nemiešať staré a nové kurzy tej istej stávkovky
            f = ExtensionFeed(book, config.INGEST_MAX_AGE_MIN, config.MAX_HOURS_AHEAD)
            providers.append(Throttled(f, 2, f.name, group=f.group))   # 9. 11.: 5 -> 2 s (tipy zo SK o ~3 s skôr)
    if "provider:fortuna" in owned and "fortuna" in config.PROVIDERS:
        log.info("Starý zdroj Fortuna preskočený – stávkovku dodáva adaptér z BOOKMAKERS")
    elif "fortuna" in config.PROVIDERS and not ("fortuna-sk" in ps_real and config.PULSESCORE_KEY):
        from .providers import Throttled
        from .providers.fortuna import Fortuna
        providers.append(Throttled(Fortuna(max_hours=config.MAX_HOURS_AHEAD, detail_max=config.FORTUNA_DETAIL_MAX),
                                   config.FORTUNA_INTERVAL_SEC, "Fortuna", group="fortuna"))
    from .providers import Throttled
    if "oddspapi" in config.PROVIDERS:
        if not config.ODDSPAPI_KEY:
            raise SystemExit("Chýba ODDSPAPI_KEY v .env.")
        from .providers.oddspapi import OddsPapi
        providers.append(Throttled(OddsPapi(config.ODDSPAPI_KEY, config.ODDSPAPI_TOURNAMENTS,
                                            config.ODDSPAPI_BOOKMAKERS),
                                   config.ODDSPAPI_INTERVAL_SEC, "OddsPapi"))
    # 11. 11. 2026 (používateľ: „vypni, nech sa ich nepýta“): PULSESCORE_OFF=1 = žiadny zdroj PulseScore sa nevytvorí
    # (Tipsport, Bet365, ďalšie stávkovky) – zber ide len z vlastných zberačov. PROVIDERS ostáva (Bet365 z Chrome ho potrebuje).
    ps_on = not config.PULSESCORE_OFF
    if not ps_on:
        ps_books = []
        log.info("PulseScore vypnutý (PULSESCORE_OFF=1) – zdroje PulseScore sa nesťahujú")
    if ps_on and "tipsport" not in disabled and ("pulsescore" in config.PROVIDERS or config.HYBRID_ENABLED or config.HYBRID_SHADOW):
        if not config.PULSESCORE_KEY:
            raise SystemExit("Chýba PULSESCORE_KEY v .env.")
        from .providers.pulsescore import PulseScoreBook, PulseScoreTipsport
        if config.TIPSPORT_EVENTS_API:
            # /events: všetky zápasy so všetkými trhmi (~50 s na všetky športy), nie ligy + 70 detailov
            p = PulseScoreBook(config.PULSESCORE_KEY, "tipsport", config.PULSESCORE_SPORTS,
                               near_hours=config.TIPSPORT_NEAR_HOURS, far_every=config.TIPSPORT_FAR_EVERY,
                               far_interval_sec=config.PULSESCORE_FAR_INTERVAL_SEC,
                               max_hours=config.MAX_HOURS_AHEAD)
            providers.append(Throttled(p, config.PULSESCORE_INTERVAL_SEC, "PulseScore", group="pulsescore"))
        else:
            providers.append(Throttled(PulseScoreTipsport(config.PULSESCORE_KEY, config.PULSESCORE_SPORTS,
                                                          max_pages=config.PULSESCORE_MAX_PAGES,
                                                          detail_leagues=config.PULSESCORE_DETAIL_LEAGUES),
                                       config.PULSESCORE_INTERVAL_SEC, "PulseScore"))
    if ps_on and "pulsescore:bet365" not in owned and (
            "bet365" in config.PROVIDERS or "bet365detail" in config.PROVIDERS):
        if not config.PULSESCORE_KEY:
            raise SystemExit("Chýba PULSESCORE_KEY v .env (Bet365 ide cez PulseScore).")
        from .providers.bet365_pulsescore import Bet365Detail, Bet365Main
        if "bet365" in config.PROVIDERS:
            providers.append(Throttled(Bet365Main(config.PULSESCORE_KEY, config.BET365_SPORTS),
                                       config.BET365_INTERVAL_SEC, "Bet365", group="bet365"))
        if "bet365" in config.PROVIDERS and config.BET365_HOCKEY_DETAIL and "ice-hockey" in config.BET365_SPORTS:
            from .providers.bet365_pulsescore import Bet365HockeyDetail
            providers.append(Throttled(Bet365HockeyDetail(config.PULSESCORE_KEY, max_hours=config.MAX_HOURS_AHEAD),
                                       60, "Bet365 hokej detail", group="bet365-hockey"))
        if "bet365detail" in config.PROVIDERS and config.BET365_DETAIL_LEAGUES:
            providers.append(Throttled(Bet365Detail(config.PULSESCORE_KEY, config.BET365_DETAIL_LEAGUES,
                                                    max_hours=config.MAX_HOURS_AHEAD,
                                                    hot_hours=config.BET365_DETAIL_HOT_HOURS,
                                                    warm_recheck_sec=config.BET365_DETAIL_WARM_SEC),
                                       config.BET365_DETAIL_INTERVAL_SEC, "Bet365 detail", group="bet365"))
    if ps_books and config.PULSESCORE_KEY:
        from .providers.pulsescore import PulseScoreBook
        for book in ps_books:
            if book in disabled or f"pulsescore:{book}" in owned:
                log.info("PulseScore %s preskočený – stávkovku dodáva adaptér z BOOKMAKERS", book)
                continue
            _mkt = book in config.MARKET_FETCH
            p = PulseScoreBook(config.PULSESCORE_KEY, book,
                               config.MARKET_SPORTS if _mkt else config.PULSESCORE_BOOKS_SPORTS,
                               near_hours=config.PULSESCORE_NEAR_HOURS,
                               far_interval_sec=config.PULSESCORE_FAR_INTERVAL_SEC,
                               max_hours=config.MAX_HOURS_AHEAD)
            # 🪙 krypto stávkovky (mimo PULSESCORE_BOOKS) vlastným, pomalším tempom – 10. 11.: zaťaženie kľúča od 7 krypto
            # stávkoviek každé 2 s je podozrivé z 429 na Bet365 (prvé 429 hneď po zapnutí krypto zberu)
            iv = config.CRYPTO_INTERVAL_SEC if (book in config.CRYPTO_BOOKS and book not in config.PULSESCORE_BOOKS) \
                else config.PULSESCORE_BOOKS_INTERVAL_SEC
            if _mkt:
                iv = config.MARKET_INTERVAL_SEC
            providers.append(Throttled(p, iv, p.name, group=p.group))
    if "polymarket" in config.PROVIDERS:
        from .providers.polymarket import Polymarket
        providers.append(Throttled(Polymarket(days=config.POLYMARKET_DAYS, min_usd=config.POLYMARKET_MIN_USD),
                                   config.POLYMARKET_INTERVAL_SEC, "Polymarket"))
    if "theoddsapi" in config.PROVIDERS:
        if not config.ODDS_API_KEY:
            raise SystemExit("Chýba ODDS_API_KEY v .env.")
        from .providers.the_odds_api import TheOddsAPI
        providers.append(TheOddsAPI(config.ODDS_API_KEY, config.SPORTS, config.REGIONS, config.MARKETS))
    # stávkovky cez spoločnú ingestion vrstvu (surebet/bookmakers/<kľúč>); pri --once počkajú na prvý úplný zber
    providers += [Throttled(p, 2, p.name, group=p.group) for p in runtime.providers(
        config.BOOKMAKERS, live=False, ready_timeout=config.INGEST_ONCE_SEC if once else 0)]
    if not providers:
        raise SystemExit("Žiadny zdroj v PROVIDERS (alebo spusti s --demo).")
    return providers


def build_live_providers(once: bool = False):
    if not config.LIVE_ENABLED:
        return []
    from .ingestion import registry, runtime
    from .bookmaker_config import load_bookmaker_config
    disabled = load_bookmaker_config().disabled_keys()
    owned = registry.replaced(set(config.BOOKMAKERS) | disabled)
    providers = []
    if config.TIPSPORT_SK_LIVE and "provider:tipsport-sk-live" in owned:
        log.info("Starý zdroj Tipsport SK LIVE preskočený – stávkovku dodáva adaptér z BOOKMAKERS")
    elif config.TIPSPORT_SK_LIVE:
        from .providers.tipsport_sk_live import TipsportSKLive
        providers.append(TipsportSKLive(config.TIPSPORT_SK_LIVE_URL, config.LIVE_SPORTS))
    if config.PULSESCORE_KEY:
        try:
            import websocket  # noqa: F401 – WebSocket = čerstvé dáta každú sekundu
            from .providers.live_ws import Bet365LiveWS, BookLiveWS, TipsportLiveWS
            log.info("LIVE cez WebSocket")
            books = [b for b in config.LIVE_BOOKS if b not in disabled and f"pulsescore:{b}" not in owned]
            if len(books) != len(config.LIVE_BOOKS):
                log.info("LIVE_BOOKS: %s preskočené – stávkovku dodáva adaptér z BOOKMAKERS",
                         ", ".join(b for b in config.LIVE_BOOKS if b not in books))
            if "tipsport" not in disabled:
                providers.append(TipsportLiveWS(config.PULSESCORE_KEY, config.LIVE_SPORTS))
            if "pulsescore:bet365" not in owned:
                providers.append(Bet365LiveWS(config.PULSESCORE_KEY, config.LIVE_SPORTS))
            providers += [BookLiveWS(config.PULSESCORE_KEY, b, config.LIVE_SPORTS) for b in books]
        except ImportError:
            log.warning("Chýba balík websocket-client – LIVE ide cez pomalšie REST API")
            from .providers.live import Bet365Live, TipsportLive
            if "tipsport" not in disabled:
                providers.append(TipsportLive(config.PULSESCORE_KEY, config.LIVE_SPORTS))
            if "pulsescore:bet365" not in owned:
                providers.append(Bet365Live(config.PULSESCORE_KEY, config.LIVE_SPORTS))
    # posledné: pri zlúčení má prednosť skóre z ostatných zdrojov (adaptér ho nemusí mať pre každý šport)
    providers += runtime.providers(config.BOOKMAKERS, live=True, sports=config.LIVE_SPORTS,
                                   ready_timeout=config.INGEST_LIVE_ONCE_SEC if once else 0)
    return providers


def _quiesce_and_drain(timeout):
    """Handshake v živom PID: zamrzne admisju, prebudí idle slučky, počká na dobeh
    producentov (prematch park + LIVE join) a až potom drainuje históriu. Chyba =
    (False, reason, extra), proces ostáva živý a quiesced — retry bez znovuadmisie."""
    deadline = time.monotonic() + timeout
    begin_quiesce()
    _QUIESCE.set()
    _LOOP_WAKE.set()
    if _FEED is not None:
        _FEED.wake()
    extra = {"prematch_quiesced": _PREMATCH_QUIESCED.is_set()}
    if not _PREMATCH_QUIESCED.wait(max(0.0, deadline - time.monotonic())):
        return False, "producer_timeout", {**extra, "prematch_quiesced": False}
    extra["prematch_quiesced"] = True
    live_thread = globals().get("_LIVE_THREAD")
    if live_thread is not None and live_thread.is_alive():
        live_thread.join(max(0.0, deadline - time.monotonic()))
        if live_thread.is_alive():
            return False, "producer_timeout", {**extra, "live_alive": True}
    extra["live_alive"] = live_thread.is_alive() if live_thread is not None else False
    drained = drain_history(deadline)
    if drained is True:
        try:   # riadne zastavenie: aktívne (aj čakajúce) epizódy tohto behu → interrupted
            if time.monotonic() >= deadline or interrupt_run_history() is not True:
                return False, "interrupt_failed", extra
            if time.monotonic() >= deadline:
                return False, "interrupt_timeout", extra
        except Exception as exc:
            log.exception("HISTÓRIA: prerušenie aktívnych epizód pri quiesce zlyhalo")
            return False, "interrupt_failed", {**extra, "error": str(exc)}
        return True, None, extra
    return False, ("history_unconfigured" if drained is None else "drain_failed"), extra


def live_loop(providers, notifier, sent) -> None:
    first_seen: dict[str, float] = {}
    log.info("LIVE scanner spustený (každých %d s): %s", config.LIVE_INTERVAL_SEC, ", ".join(config.LIVE_SPORTS))
    while not _QUIESCE.is_set():
        started = time.time()
        try:
            scan_once(providers, notifier, sent, first_seen, live=True)
        except Exception:
            log.exception("LIVE skenovanie zlyhalo")
        _QUIESCE.wait(max(1, config.LIVE_INTERVAL_SEC - (time.time() - started)))


# Poradie je dôležité: ConnectTimeout je aj ConnectionError a chyby requests sú OSError.
_ERROR_CATEGORIES = (
    (requests.Timeout, "requests.Timeout"),
    (requests.ConnectionError, "requests.ConnectionError"),
    (requests.HTTPError, "requests.HTTPError"),
    (sqlite3.OperationalError, "sqlite3.OperationalError"),
    (sqlite3.IntegrityError, "sqlite3.IntegrityError"),
    (sqlite3.DatabaseError, "sqlite3.DatabaseError"),
    (sqlite3.Error, "sqlite3.Error"),
    (ValueError, "ValueError"),
    (TypeError, "TypeError"),
    (AttributeError, "AttributeError"),
    (LookupError, "LookupError"),
    (TimeoutError, "TimeoutError"),
    (ConnectionError, "ConnectionError"),
    (OSError, "OSError"),
    (RuntimeError, "RuntimeError"),
)


def _error_category(exc: Exception) -> str:
    """Do logu patrí len známa kategória, nie vstup, názov vlastnej výnimky ani reťaz príčin."""
    for category, label in _ERROR_CATEGORIES:
        if issubclass(type(exc), category):
            return label
    return "Exception"


def _calc_register(notifier, res, parts, best, live: bool = False, silent: bool = False) -> None:
    """Zapamätá tip pre tlačidlá kalkulačky (prepočet na sumu chatu). Chyba nesmie zhodiť odosielanie."""
    if silent or parts is None or not getattr(notifier, "calc_button", False):
        return
    try:
        from . import telegram_calc
        telegram_calc.register(notifier.chat_id, res, parts, getattr(notifier, "bot", ""),
                               None if live else best.event.start.timestamp())
    except Exception as exc:  # noqa: BLE001
        log.error("Registrácia tipu pre kalkulačku zlyhala (%s)", _error_category(exc))


def build_notifier(live: bool = False):
    if live and config.TELEGRAM_LIVE_TOKEN:
        log.info("LIVE surebety idú samostatnému Telegram botovi")
        return TelegramNotifier(config.TELEGRAM_LIVE_TOKEN, config.TELEGRAM_LIVE_CHAT_ID or config.TELEGRAM_CHAT_ID)
    if config.TELEGRAM_TOKEN and config.TELEGRAM_CHAT_ID:
        return TelegramNotifier(config.TELEGRAM_TOKEN, config.TELEGRAM_CHAT_ID)
    log.info("Telegram nie je nastavený – výpis do konzoly.")
    return ConsoleNotifier()


# Statické INFO z registra, nie názvy z bežiacich adaptérov. Pri chybe nespúšťaj discovery.
_INGEST_LABELS = {key: info.bookmaker for key, info in _bookmaker_infos().items()
                  if type(key) is str and type(info.bookmaker) is str}


def _provider_label(provider, index: int) -> str:
    # Iba presná trieda z už načítaného modulu. Nečítaj provider.name ani provider.label.
    def matches(module, cls):
        loaded = sys.modules.get(f"{__package__}.{module}")
        return type(loaded) is ModuleType and type(provider) is vars(loaded).get(cls)

    for module, cls, label in (
        ("demo", "DemoSourceA", "Demo A"),
        ("demo", "DemoSourceB", "Demo B"),
        ("live", "TipsportLive", "Tipsport LIVE"),
        ("live", "Bet365Live", "Bet365 LIVE"),
        ("live_ws", "TipsportLiveWS", "Tipsport LIVE (WS)"),
        ("live_ws", "Bet365LiveWS", "Bet365 LIVE (WS)"),
        ("tipsport_sk_live", "TipsportSKLive", "Tipsport SK LIVE"),
        ("tipsport", "Tipsport", "Tipsport"),
        ("the_odds_api", "TheOddsAPI", "The Odds API"),
    ):
        if matches(f"providers.{module}", cls):
            return label
    try:
        if matches("ingestion.runtime", "IngestProvider"):
            key, live = provider.runner.adapter.info.key, provider.live
            if type(key) is str and type(live) is bool and key in _INGEST_LABELS:
                return _INGEST_LABELS[key] + (" LIVE" if live else " PREMATCH")
        elif matches("providers.live_ws", "BookLiveWS"):
            slug = provider.book
            pulse = sys.modules.get(f"{__package__}.providers.pulsescore")
            names = vars(pulse).get("BOOK_NAMES") if type(pulse) is ModuleType else None
            if type(slug) is str and type(names) is dict:
                label = names.get(slug)
                if type(label) is str:
                    return label + " LIVE (WS)"
    except Exception:  # noqa: BLE001 – neúplné metadáta nesmú prekryť pôvodnú chybu zdroja
        pass
    return f"#{index}"


def fetch_all(providers) -> list:
    """Sťahuje rôzne stávkovky paralelne; zdroje jednej stávkovky (rovnaká skupina) za sebou,
    aby sa neprekročil jej limit requestov."""
    from concurrent.futures import ThreadPoolExecutor
    groups: dict[str, list[int]] = {}
    for i, p in enumerate(providers):
        groups.setdefault(getattr(p, "group", str(i)), []).append(i)
    results: list = [[] for _ in providers]

    def run(indices):
        for i in indices:
            try:
                results[i] = providers[i].fetch()
            except Exception as exc:
                log.error("Zdroj %s: sťahovanie zlyhalo (%s)", _provider_label(providers[i], i), _error_category(exc))

    with ThreadPoolExecutor(max_workers=len(groups) or 1) as pool:
        list(pool.map(run, groups.values()))
    return results


FIRST_SCAN_WAIT = 90
FIRST_SCAN_WAIT_OTHER = 15     # 11. 11. 2026: zdroje mimo vlastných zberačov (PulseScore bez dát) nesmú zdržať prvý sken o 90 s
_SEEN = None


class BackgroundFeed:
    """Prematch zdroje sa sťahujú na pozadí (každá stávkovka vo vlastnom vlákne, limity ostávajú).
    Keď príde čokoľvek nové (aj priebežne po ligách), sken sa spustí hneď – nečaká sa na celú minútu."""

    def __init__(self, providers):
        self.providers = providers
        self.results: list = [[] for _ in providers]
        self._cond = threading.Condition()
        self._changed = False
        self._woken = False
        groups: dict[str, list[int]] = {}
        for i, p in enumerate(providers):
            groups.setdefault(getattr(p, "group", str(i)), []).append(i)
            inner = getattr(p, "provider", p)          # Throttled obaľuje skutočný zdroj
            if hasattr(inner, "on_partial"):
                inner.on_partial = lambda evs, i=i: self._publish(i, evs)
        self._done = {g: threading.Event() for g in groups}
        self._born = time.time()
        for g, idx in groups.items():
            threading.Thread(target=self._run, args=(g, idx), daemon=True, name=f"feed-{g}").start()

    def _publish(self, i, events):
        if events is not self.results[i]:
            self.results[i] = events
            with self._cond:
                self._changed = True
                self._cond.notify_all()

    def wake(self):
        """Prebudí wait()/fetch_all() okamžite (quiesce handshake nesmie visieť na idle)."""
        with self._cond:
            self._woken = True
            self._cond.notify_all()

    def signal_changed(self):
        """Externý signál 'čerstvý kurz' (b365 verify): prebudí wait() ako _publish."""
        with self._cond:
            self._changed = True
            self._cond.notify_all()

    def _run(self, g, indices):
        while True:
            started = time.time()
            for i in indices:
                try:
                    self._publish(i, self.providers[i].fetch())
                except Exception as exc:
                    log.error("Zdroj %s: sťahovanie na pozadí zlyhalo (%s)",
                              _provider_label(self.providers[i], i), _error_category(exc))
            self._done[g].set()
            with self._cond:
                self._cond.notify_all()
            # Throttled si interval stráži sám; ostatné zdroje max. raz za INTERVAL_SEC
            throttled = all(type(self.providers[i]).__name__ == "Throttled" for i in indices)
            time.sleep(2 if throttled else max(5, config.INTERVAL_SEC - (time.time() - started)))

    def fetch_all(self) -> list:
        # prvý sken po štarte počká, kým každý zdroj raz dobehne – najviac FIRST_SCAN_WAIT s; pomalé
        # zdroje (Bet365 detail ~67 líg = niekoľko minút) sa doplnia v ďalších skenoch priebežne
        own = [g for g in self._done if str(g).startswith("ext-")]
        for g, ev in self._done.items():
            limit = FIRST_SCAN_WAIT_OTHER if own and g not in own else FIRST_SCAN_WAIT
            deadline = self._born + limit
            with self._cond:
                self._cond.wait_for(lambda ev=ev: ev.is_set() or self._woken,
                                    timeout=max(0, deadline - time.time()))
        with self._cond:
            self._changed = False
        return list(self.results)

    def wait(self, timeout: float) -> None:
        """Počká na nové dáta (najviac timeout sekúnd); wake() ho preruší okamžite."""
        with self._cond:
            self._cond.wait_for(lambda: self._changed or self._woken, timeout=timeout)


_sent_lock = threading.Lock()
_live_scores: dict[str, tuple[str, float]] = {}   # live zápas -> (posledné skóre, kedy sa zmenilo)


_b365_verifier = None


def _verify_bet365(events: list, surebets: list, recompute) -> list:
    """Prematch: výpis ligy Bet365 v PulseScore býva starý 20–45 min. Pred odoslaním surebetu stiahni
    čerstvý detail daného zápasu (/events/{fi}, pár minút starý), vymeň kurzy Bet365 a prepočítaj."""
    global _b365_verifier
    # vstup obsahuje aj "takmer surebety" (zisk pod MIN_PROFIT) – bez overenia sa NIKDY nesmú vrátiť ďalej
    # (9. 11. 11:03 chyba: tip so ziskom -1,33 % išiel do Telegramu)
    real = [sb for sb in surebets if sb.profit_pct >= config.MIN_PROFIT]
    if _ingest_owned("Bet365") or not config.BET365_VERIFY or not config.PULSESCORE_KEY:
        return real
    if not config.BET365_VERIFY_FETCH or config.PULSESCORE_OFF:
        # 9. 11. (používateľ): žiadne požiadavky na overovanie Bet365 – kurz sa kontroluje porovnaním s trhom
        # (Pinnacle/Betfair/Stake, mäkké SK) a vekom kurzu; celý limit ide na detail líg
        return real
    if _b365_verifier is None:
        from .providers.bet365_pulsescore import Bet365Event
        _b365_verifier = Bet365Event(config.PULSESCORE_KEY)
    from .matcher import _copy, _swap_sides, similarity
    now = time.time()
    todo, seen = [], set()
    # odoslané tipy, ktoré sa práve sledujú, majú prednosť a overujú sa častejšie (BET365_TRACK_SEC)
    tracked = TRACKER.tracked(False) if config.BET365_TRACK_SEC else set()   # 0 = bez prednosti (ako pred 5. 11.)
    is_tracked = lambda sb: (getattr(sb.event, "canonical_id", None) or sb.event.id) in tracked \
        or any(str(m) in tracked for m in getattr(sb.event, "members", None) or []) \
        or f"{sb.event.sport}|{sb.event.home}|{sb.event.away}" in tracked    # noqa: E731 – kanonické ID (WP1.7) alias mená
    # Poradie: sledované tipy -> tipy do Telegramu (Tipsport/Bet365) -> tiché (Pinnacle, Fortuna…);
    # v rámci skupiny najprv skutočné surebety, potom takmer surebety, od najvyššieho zisku.
    # Tiché dostanú len zvyšok minútového limitu.
    for sb in sorted(surebets, key=lambda x: (not is_tracked(x), _is_silent(x),
                                              x.profit_pct < config.MIN_PROFIT, -x.profit_pct)):
        leg = next((l for l in sb.legs if l.bookmaker == "Bet365"), None)
        if (sb.event.sport not in ("soccer", "tennis", "icehockey") or not leg or sb.event.id in seen
                or (leg.updated and now - leg.updated < config.BET365_VERIFY_AGE_SEC)):
            continue
        # 8. 11. (používateľ): menej požiadaviek na overovanie. Kurz Bet365, ktorý sedí s trhom Pinnacle/Betfair/Stake
        # (nie je nad férovým kurzom), netreba sťahovať znova – starý kurz je nebezpečný len nad trhom.
        # Tiché tipy (len história) sa neoverujú vôbec.
        if not is_tracked(sb) and ((config.BET365_VERIFY_SKIP_SILENT and _is_silent(sb))
                                   or (config.BET365_VERIFY_SKIP_AT_FAIR and _b365_at_fair(sb))):
            _VSKIP["n"] += 1
            continue
        fi = next((q.ref for outs in sb.event.markets.values() for qs in outs.values() for q in qs
                   if q.bookmaker == "Bet365" and q.ref), None)
        if fi:
            seen.add(sb.event.id)
            max_age = config.BET365_TRACK_SEC if is_tracked(sb) else None
            cached = _b365_verifier.is_cached(fi, sb.event.sport, max_age)
            # z pamäte (overené za poslednú minútu) zadarmo; nové sťahovania max. BET365_VERIFY_MAX
            budget = min(config.BET365_VERIFY_MAX,
                         config.BET365_VERIFY_PER_MIN - _b365_verifier.fetched_last_minute())
            if cached or sum(1 for t in todo if not t[3]) < budget:
                todo.append((sb.event, fi, sb.event.sport, cached, max_age))
        if len(todo) >= 60:
            break
    # Sťahovanie čerstvých detailov beží NA POZADÍ (nebrzdí sken): čo je už v pamäti, použije sa hneď;
    # ostatné sa zaradia do fronty a surebet sa pošle v ďalšom skene, keď detail dorazí.
    _start_b365_workers()
    waiting, cached_todo = set(), []
    for ev, fi, sport, cached, max_age in todo:
        if cached:
            cached_todo.append((ev, fi, sport, max_age))
            continue
        key = (sport, fi)
        with _b365_lock:
            if key not in _b365_pending:
                _b365_pending.add(key)
                _b365_queue.put((fi, sport, max_age))
        waiting.add(ev.id)
    changed = 0
    for ev, fi, sport, max_age in cached_todo:
        fresh = _b365_verifier.get(fi, sport, max_age)     # z pamäte – bez requestu
        if fresh is None:
            continue
        _apply_b365(ev, fresh)
        changed += 1
    if waiting or changed:
        log.info("Bet365 overenie: %d z pamäte, %d čaká na čerstvý detail (na pozadí)", changed, len(waiting))
    out = recompute() if changed else [sb for sb in surebets if sb.profit_pct >= config.MIN_PROFIT]
    # zápas, ktorého Bet365 kurz sa práve overuje, počká na ďalší sken (s čerstvým kurzom)
    return [sb for sb in out if sb.event.id not in waiting]


def _apply_b365(ev, fresh, partial: bool = False) -> None:
    """Kurzy Bet365 v spárovanom zápase nahradí čerstvým detailom zápasu (/events/{fi}).
    partial: nahradí len trhy, ktoré čerstvý detail má (ostatné kurzy Bet365 ostanú – napr. hokej 1X2 z iného zdroja)."""
    from .matcher import _copy, _swap_sides, similarity
    fresh = _copy(fresh)
    if similarity(fresh.home, ev.away) > similarity(fresh.home, ev.home):
        _swap_sides(fresh)
    ev.detach_markets()
    for key, outs in ev.markets.items():
        if partial and key not in fresh.markets:
            continue
        for o in list(outs):
            outs[o] = [q for q in outs[o] if q.bookmaker != "Bet365"]
    for market, outs in fresh.markets.items():
        for o, qs in outs.items():
            for q in qs:
                ev.add_quote(market, o, q)


def _b365_fi(ev) -> str | None:
    return next((q.ref for outs in ev.markets.values() for qs in outs.values() for q in qs
                 if q.bookmaker == "Bet365" and q.ref), None)


_B365_OVERLAY = {"n": 0}


def _b365_overlay(events: list) -> None:
    """9. 11.: čerstvý detail zápasu Bet365 z pamäte (overenie alebo predstih, max. 3 min starý) sa použije
    už pri hľadaní surebetov – nie len pri overení. Len keď je novší ako kurzy z výpisu ligy."""
    if _ingest_owned("Bet365") or _b365_verifier is None or not config.BET365_OVERLAY:
        return
    now, n = time.time(), 0
    for ev in events:
        if ev.sport not in Bet365Event_SPORTS:
            continue
        fi = _b365_fi(ev)
        hit = fi and _b365_verifier.cached(fi, ev.sport)
        if not hit or not hit[1] or now - hit[0] > 180:
            continue
        old = max((q.updated or 0 for outs in ev.markets.values() for qs in outs.values() for q in qs
                   if q.bookmaker == "Bet365"), default=0)
        new = max((q.updated or 0 for outs in hit[1].markets.values() for qs in outs.values() for q in qs), default=0)
        if new and new >= old:
            _apply_b365(ev, hit[1], partial=True)
            n += 1
    _B365_OVERLAY["n"] = n


Bet365Event_SPORTS = ("soccer", "tennis", "icehockey")
_B365_NEAR: dict = {"targets": [], "at": 0.0, "done": {}, "started": False, "n": 0}


def _b365_near_update(events: list) -> None:
    """Zoznam zápasov blízko surebetu (pre predstih) – raz za 10 s. Bez requestov."""
    if _ingest_owned("Bet365") or not (config.BET365_NEAR_PREFETCH and config.PULSESCORE_KEY and config.BET365_VERIFY):
        return
    now = time.time()
    if now - _B365_NEAR["at"] < 10:
        return
    _B365_NEAR["at"] = now
    rows = []
    for ev in events:
        if ev.sport not in Bet365Event_SPORTS or ev.start.timestamp() < now:
            continue
        fi = _b365_fi(ev)
        if not fi:
            continue
        c = _closeness(ev)
        if c >= config.BET365_NEAR_PCT:
            rows.append((-c, fi, ev.sport))
    rows.sort()
    _B365_NEAR["targets"] = [(fi, sport) for _, fi, sport in rows[:60]]
    if not _B365_NEAR["started"]:
        _B365_NEAR["started"] = True
        threading.Thread(target=_b365_near_loop, daemon=True, name="b365-near").start()


def _b365_budget() -> dict:
    """Využitie limitu Bet365 (60 req/min) – diagnostika v state.json."""
    from .providers import RateLimiter
    v = _b365_verifier
    from .providers.bet365_pulsescore import stats_429
    return {"used_last_min": RateLimiter.used("bet365"), "pulsescore_10min": stats_429(),
            "verify_last_min": v.fetched_last_minute() if v else 0,
            "near_last_min": v.fetched_last_minute("near") if v else 0,
            "near_targets": len(_B365_NEAR["targets"]), "overlay_events": _B365_OVERLAY["n"]}


def _b365_near_loop() -> None:
    """Na pozadí: čerstvý detail zápasov blízko surebetu, len z voľného limitu Bet365 (overenie tipov má prednosť)."""
    global _b365_verifier
    from .providers import RateLimiter
    from .providers.bet365_pulsescore import Bet365Event
    if _b365_verifier is None:
        _b365_verifier = Bet365Event(config.PULSESCORE_KEY)
    while True:
        time.sleep(1.5)
        try:
            if (RateLimiter.used("bet365") >= config.BET365_NEAR_BELOW
                    or _b365_verifier.fetched_last_minute("near") >= config.BET365_NEAR_PER_MIN
                    or (_b365_queue is not None and not _b365_queue.empty())):
                continue
            now = time.time()
            done = _B365_NEAR["done"]
            todo = next(((fi, sp) for fi, sp in _B365_NEAR["targets"]
                         if now - done.get(fi, 0) >= config.BET365_NEAR_REFRESH_SEC
                         and not _b365_verifier.is_cached(fi, sp, config.BET365_NEAR_REFRESH_SEC)), None)
            if not todo:
                continue
            done[todo[0]] = now
            if len(done) > 2000:
                _B365_NEAR["done"] = {k: v for k, v in done.items() if now - v < 600}
            if _b365_verifier.get(todo[0], todo[1], config.BET365_NEAR_REFRESH_SEC, kind="near") is not None:
                _B365_NEAR["n"] += 1
                if _FEED is not None:
                    _FEED.signal_changed()        # čerstvý kurz -> sken hneď
        except Exception:  # noqa: BLE001
            log.exception("Predstih Bet365 zlyhal")
            time.sleep(10)


_b365_queue: "queue.Queue" = None
_b365_pending: set = set()
_b365_lock = threading.Lock()
_FEED = None


def _start_b365_workers(n: int = 2) -> None:
    global _b365_queue
    if _b365_queue is not None:
        return
    import queue
    _b365_queue = queue.Queue()

    def work():
        while True:
            fi, sport, max_age = _b365_queue.get()
            try:
                while _b365_verifier.fetched_last_minute() >= config.BET365_VERIFY_PER_MIN:
                    time.sleep(2)              # limit overení za minútu
                _b365_verifier.get(fi, sport, max_age)
            except Exception:  # noqa: BLE001
                log.exception("Overenie Bet365 %s zlyhalo", fi)
            finally:
                with _b365_lock:
                    _b365_pending.discard((sport, fi))
                if _FEED is not None:
                    _FEED.signal_changed()        # nový čerstvý kurz -> sken hneď
    for i in range(n):
        threading.Thread(target=work, daemon=True, name=f"b365-verify-{i}").start()


_ps_verifier = None


def _replace_quotes(ev, fresh, bookmaker: str) -> None:
    """Vymení kurzy jednej stávkovky v zlúčenom zápase za čerstvé (fresh=None = stávkovka už nič neponúka).
    Orientáciu strán berie z párovania (WP1.1/K8) – nededukuje sa znova z mien; neznáme (None) = záchrana.
    #2 (11. 11.): ak zdroj v čerstvom výpise vymenil poradie účastníkov, uložená orientácia
    už neplatí – kurzy so stranami sa zahodia (zostanú len bezstranné), kým párovanie nerozhodne znova."""
    from .matcher import _copy, _swap_sides
    ev.detach_markets()
    for outs in ev.markets.values():
        for o in list(outs):
            outs[o] = [q for q in outs[o] if q.bookmaker != bookmaker]
    if fresh is None:
        if ev.identity_proof is not None:
            ev.identity_proof = None
        return
    proof = ev.identity_proof
    if proof is not None:
        from .identity import fixture_evidence
        sig = fixture_evidence(fresh, evidence_snapshot(), fixture_proof=proof.fixture_scoped)
        if sig is None or proof.signatures.get(fresh.id) != sig:
            ev.identity_proof = None
            return
        ev.identity_proof = replace(proof, native=proof.native | {fresh.id: fresh})
    fresh = _copy(fresh)
    rel = member_orientation(ev, fresh.id)
    if rel is not None:
        sig = (getattr(ev, "orient_sig", None) or {}).get(fresh.id)
        if sig is not None and (fresh.home, fresh.away) != sig:
            rel = None               # #2: ID sedí, ale zápas v ňom je iný (prehorené mená) – orientácia neplatí
    if rel == "swapped":
        _swap_sides(fresh)
    elif rel is None:
        # člen s neznámou orientáciou: kurzy so stranami nesmieme vložiť otočene ani naraz – len bezstranné
        from .markets import side_free
        fresh.markets = {k: o for k, o in fresh.markets.items() if side_free(k)}
    for market, outs in fresh.markets.items():
        for o, qs in outs.items():
            for q in qs:
                ev.add_quote(market, o, q)


def _ingest_owned(bookmaker: str) -> bool:
    from .ingestion import runtime
    return runtime.find(bookmaker) is not None


def reverify_candidates(
    surebets: list,
    *,
    evidence,
    runners: dict,
    store=None,
    recompute=None,
    policy=None,
    now_fn=None,
    max_candidates: int | None = None,
    cooldown_sec: float = 2.0,
    cooldown_state: dict | None = None,
    sister_relations=None,
    suspended_observations=None,
) -> tuple[list, dict[str, dict]]:
    """Wave 1 (C4): Orchestrácia cielenej revalidácie arbitrážnych kandidátov.

    Pre každého nového dôveryhodného kandidáta vyhodnotí cenové anomálie (`consistency` + `sister_feeds`)
    a čerstvosť (`PrematchFreshnessPolicy`: 15 s fresh-enough, 30 s max publish age, 15 s pre zisk ≥ 10 %,
    4 s initial timeout).
    - Ak sú všetky nohy čerstvé (≤ 15 s) a bez anomálie: skratka bez refreshu, stále prechádza plným
      `publication.validate()`.
    - Ak treba refresh alebo anomália vynúti `force_fresh=True`: odošle `RefreshRequest` na každú
      potrebnú nohu s deduplikáciou, cooldownom a spoločným deadlinom, skontroluje zhodu `market_id`,
      `selection_id`, `status`, `confirmed_at` (pri `force_fresh` prísne novší ako pôvodný čas
      pozorovania) a prítomnosť v aktuálnom `store` (`continuity`), prepumpuje delty do zlúčeného
      zápasu a prepočíta identitu, orientáciu, settlement a zisk.
    - Zlyhanie, timeout, nepodporovaný adaptér, nesúlad nohy, posun hodín alebo revokácia zabráni
      verifikovanej publikácii a vráti explicitné dôvodové kódy (kandidát ostáva viditeľný v diagnostike).
    """
    from . import consistency, publication, sister_feeds as _sf
    from .ingestion.freshness import PrematchFreshnessPolicy
    from .ingestion.refresh import (
        RefreshRequest,
        STATUS_FRESH_ENOUGH,
        STATUS_REFRESHED,
    )

    clock = now_fn or time.time
    pol = policy or PrematchFreshnessPolicy()
    rels = _sf.DEFAULT_RELATIONS if sister_relations is None else sister_relations
    cd = cooldown_state if cooldown_state is not None else {}
    limit = max_candidates if max_candidates is not None else max(1, int(getattr(config, "INGEST_VERIFY_MAX", 8)))
    diagnostics: dict[str, dict] = {}
    if not surebets:
        return [], diagnostics

    verified_out: list = []
    dedup_results: dict[tuple[str, str, tuple[str, ...], tuple[str, ...], bool], object] = {}
    checked = 0

    for sb in sorted(surebets, key=lambda x: -x.profit_pct):
        now = float(clock())
        cand_id = f"{sb.event.id}|{sb.market}"
        anom = consistency.evaluate_price_anomalies(
            sb, now=now, policy=pol, sister_relations=rels,
            suspended_observations=suspended_observations,
        )
        leg_meta: list[tuple] = []
        leg_ages: list[float] = []
        leg_updated: list[float] = []
        for leg in sb.legs:
            nf = publication.native_fields(leg)
            q = leg.quote
            upd = float(q.updated) if (q is not None and isinstance(q.updated, (int, float))) else None
            if upd is not None:
                leg_ages.append(now - upd)
                leg_updated.append(upd)
            leg_meta.append((leg, nf, upd))

        anom_reasons = anom.reasons if anom.requires_recheck else ()
        need_refresh = (
            len(leg_ages) != len(sb.legs)
            or any(
                pol.requires_fresh_confirmation(
                    age_sec=age,
                    force_fresh=bool(anom.requires_recheck),
                    anomaly_reasons=anom_reasons,
                    profit_pct=sb.profit_pct,
                )
                for age in leg_ages
            )
        ) if not sb.event.live else False
        force_fresh = bool(anom.requires_recheck)
        anomaly_ts = max(leg_updated) if (force_fresh and leg_updated) else None

        if not need_refresh:
            why = publication.validate(
                sb, evidence, now,
                current=store.authoritative_fixture if store is not None else None,
                policy=pol, anomaly_report=anom,
            )
            if why is None and (store is None or matcher.current_cohort(
                    sb.event, evidence, now, store.identity_candidates)):
                verified_out.append(sb)
                diagnostics[cand_id] = {"status": "verified", "shortcut": "fresh_enough",
                                        "reasons": [], "anomalies": anom.to_dict()}
            else:
                sb.identity_verified = False
                diagnostics[cand_id] = {"status": "blocked", "shortcut": "fresh_enough",
                                        "reasons": [why or "cohort_changed"],
                                        "anomalies": anom.to_dict()}
            continue

        if checked >= limit:
            sb.identity_verified = False
            diagnostics[cand_id] = {"status": "deferred", "reasons": ["refresh_budget_exhausted"],
                                    "anomalies": anom.to_dict()}
            continue
        checked += 1

        deadline_ts = now + pol.refresh_timeout_ms / 1000.0
        leg_blockers: list[str] = []
        refreshed_any = False
        min_confirmed_after: float | None = None

        for leg, nf, prior_upd in leg_meta:
            book = leg.bookmaker
            fid = nf.get("fixture") or (leg.quote.ref if leg.quote is not None else None)
            mid = nf.get("market_id")
            sid = nf.get("selection_id")
            runner = runners.get(book)
            if runner is None or not fid:
                leg_blockers.append(f"runner_unavailable:{book}")
                continue
            # Ak noha nepotrebuje force_fresh a je už dostatočne čerstvá, nemusíme ju refreshovať
            if not force_fresh and prior_upd is not None and (now - prior_upd) <= pol.publish_fresh_without_reval_sec:
                continue
            rem_ms = int(max(1.0, (deadline_ts - float(clock())) * 1000.0))
            if float(clock()) >= deadline_ts:
                leg_blockers.append(f"refresh_timeout:{book}")
                continue
            mids = (mid,) if mid else ()
            sids = (sid,) if sid else ()
            dedup_key = (book, fid, mids, sids, force_fresh)
            res = dedup_results.get(dedup_key)
            if res is None:
                last_cd = cd.get(dedup_key)
                if last_cd is not None and (float(clock()) - last_cd) < cooldown_sec and not force_fresh:
                    leg_blockers.append(f"refresh_cooldown:{book}")
                    continue
                req = RefreshRequest(
                    candidate_id=cand_id,
                    bookmaker=book,
                    fixture_id=fid,
                    market_ids=mids,
                    selection_ids=sids,
                    reason="anomaly_recheck" if force_fresh else "pre_publish_verify",
                    force_fresh=force_fresh,
                    anomaly_reasons=anom.reasons if force_fresh else (),
                    deadline_ms=rem_ms,
                    max_confirmed_age_sec=pol.publish_age_limit(sb.profit_pct),
                )
                cd[dedup_key] = float(clock())
                if hasattr(runner, "refresh"):
                    res = runner.refresh(req)
                elif hasattr(runner, "refreshed"):
                    ok, fresh_ev = runner.refreshed(fid)
                    res = ("legacy", ok, fresh_ev)
                else:
                    leg_blockers.append(f"refresh_unsupported:{book}")
                    continue
                dedup_results[dedup_key] = res

            # Vyhodnotenie výsledku RefreshResult alebo legacy tuple
            if isinstance(res, tuple) and len(res) == 3 and res[0] == "legacy":
                ok, fresh_ev = res[1], res[2]
                if not ok or fresh_ev is None:
                    leg_blockers.append(f"refresh_failed:{book}")
                    continue
                _replace_quotes(sb.event, fresh_ev, book)
                refreshed_any = True
                continue

            status = getattr(res, "status", None)
            if status not in (STATUS_REFRESHED, STATUS_FRESH_ENOUGH):
                leg_blockers.append(f"refresh_{status or 'failed'}:{book}")
                continue
            if force_fresh and status != STATUS_REFRESHED:
                leg_blockers.append(f"refresh_not_forced_fresh:{book}")
                continue
            if mid and not getattr(res, "matched_requested_markets", False):
                leg_blockers.append(f"refresh_market_mismatch:{book}")
                continue
            if sid and not getattr(res, "matched_requested_selections", False):
                leg_blockers.append(f"refresh_selection_mismatch:{book}")
                continue
            confirmed_at = getattr(res, "fixture_confirmed_at", None)
            # Zistíme presný čas potvrdenia požadovaného trhu ak je v `res.markets` (Wave 0: dict[mid, {...}])
            res_markets = getattr(res, "markets", None)
            if mid and res_markets:
                if isinstance(res_markets, dict) or hasattr(res_markets, "get"):
                    m_info = res_markets.get(mid)
                    if isinstance(m_info, dict) and m_info.get("confirmed_at") is not None:
                        confirmed_at = float(m_info["confirmed_at"])
                else:
                    for m in res_markets:
                        if getattr(m, "id", None) == mid and getattr(m, "confirmed_at", None) is not None:
                            confirmed_at = float(m.confirmed_at)
                            break
            t_after = float(clock())
            if confirmed_at is None or not isinstance(confirmed_at, (int, float)):
                leg_blockers.append(f"refresh_undated:{book}")
                continue
            if confirmed_at > t_after + 5.0:
                leg_blockers.append(f"refresh_clock_skew:{book}")
                continue
            if force_fresh and prior_upd is not None and confirmed_at <= prior_upd:
                leg_blockers.append(f"refresh_stale_reply:{book}")
                continue
            max_pub = pol.publish_age_limit(sb.profit_pct)
            if (t_after - confirmed_at) > max_pub:
                leg_blockers.append(f"refresh_expired_reply:{book}")
                continue
            if min_confirmed_after is None or confirmed_at < min_confirmed_after:
                min_confirmed_after = confirmed_at
            refreshed_any = True
            # Ak odpoveď nesie delty / pumpovací callback, prepumpuj stav do store / eventu
            if hasattr(runner, "pump_deltas"):
                runner.pump_deltas()

        if leg_blockers:
            sb.identity_verified = False
            diagnostics[cand_id] = {"status": "blocked", "reasons": leg_blockers,
                                    "anomalies": anom.to_dict()}
            continue

        # Re-evaluácia po prepumpovaní deliet: ak volajúci dodal `recompute`, prepočíta príležitosti
        # na aktuálnych kurzoch a potom každú znova overí cez `publication.validate()`.
        post_now = float(clock())
        candidates_after = recompute() if (refreshed_any and recompute is not None) else [sb]
        matched_after = [c for c in candidates_after if c.event.id == sb.event.id and c.market == sb.market]
        if not matched_after:
            diagnostics[cand_id] = {"status": "gone_after_refresh", "reasons": ["opportunity_disappeared"],
                                    "anomalies": anom.to_dict()}
            continue
        for fresh_sb in matched_after:
            why = publication.validate(
                fresh_sb, evidence, post_now,
                current=store.authoritative_fixture if store is not None else None,
                policy=pol,
                anomaly_report=anom,
                freshly_confirmed_after=anomaly_ts,
            )
            if why is None and (store is None or matcher.current_cohort(
                    fresh_sb.event, evidence, post_now, store.identity_candidates)):
                verified_out.append(fresh_sb)
                diagnostics[cand_id] = {"status": "verified", "refreshed": refreshed_any,
                                        "reasons": [], "anomalies": anom.to_dict()}
            else:
                fresh_sb.identity_verified = False
                diagnostics[cand_id] = {"status": "blocked", "refreshed": refreshed_any,
                                        "reasons": [why or "cohort_changed"],
                                        "anomalies": anom.to_dict()}

    return verified_out, diagnostics


_INGEST_VERIFY_COOLDOWN: dict[tuple[str, str, str], tuple[float, float]] = {}


def _refresh_key(leg):
    q = leg.quote
    return (leg.bookmaker, q.ref, q.trace) if q else None


def _refresh_proven(sb, proofs):
    """Zlyhanie alebo vyčerpaný rozpočet sa nesmú po prepočte zmeniť na úspech susedného výberu."""
    for leg in sb.legs:
        key = _refresh_key(leg)
        if key not in proofs:
            continue
        proof = proofs[key]
        if proof is None or leg.updated is None or not (
                leg.updated > proof[0] or (leg.updated == proof[0] and leg.price == proof[1])):
            return False
    return True


def _verify_ingest(surebets: list, recompute, refresh_proofs=None, outcomes=None) -> list:
    """Prematch, stávkovky z BOOKMAKERS: vzdialené zápasy adaptér obnovuje zriedka. Zápasy so surebetom na chvíľu
    uprednostní (boost). Pred odoslaním surebetu vyhodnotí cenové anomálie (vrátane ROI >= 20 %) a politiku
    čerstvosti, vyžiada cielené potvrdenie cez C4 `runner.refresh(RefreshRequest)` (deduplikované, bez
    zdvojeného `runner.refreshed()` a s cooldown ochranou proti slučkám), vymení kurzy a prepočíta surebety."""
    from . import consistency, publication
    from .ingestion import bridge, runtime
    from .ingestion.contract import valid_price
    from .ingestion.refresh import RefreshRequest, STATUS_NOT_FOUND, STATUS_REFRESHED

    if not surebets or not config.BOOKMAKERS:
        return surebets
    now = time.time()
    policy = publication.prematch_policy()
    boost: dict[str, set] = {}
    todo = []
    proofs = {} if refresh_proofs is None else refresh_proofs
    for key in [k for k, (t, _) in _INGEST_VERIFY_COOLDOWN.items() if now - t >= 15]:
        del _INGEST_VERIFY_COOLDOWN[key]
    for sb in sorted(surebets, key=lambda x: -x.profit_pct):
        anom = consistency.evaluate_price_anomalies(sb, now=now, policy=policy)
        force_fresh = bool(anom.requires_recheck)
        candidate = f"{sb.event.id}|{sb.market}"
        if force_fresh and policy.requires_high_roi_review(sb.profit_pct):
            _ANOMALY_RECHECK.setdefault(candidate, (anom, now))
        latched = _ANOMALY_RECHECK.get(candidate)
        detected_at = latched[1] if latched else None
        for leg in sb.legs:
            runner = runtime.find(leg.bookmaker)
            fields = publication.native_fields(leg)
            fid = fields.get("fixture")
            if not runner or not fid:
                continue
            boost.setdefault(leg.bookmaker, set()).add(fid)
            age = (now - leg.updated) if leg.updated else None
            if not config.INGEST_VERIFY_AGE_SEC:
                continue
            if age is not None and 0 <= age and (detected_at is None or leg.updated > detected_at) and (
                    age < 5.0 if force_fresh else age <= min(config.INGEST_VERIFY_AGE_SEC,
                    policy.publish_fresh_without_reval_sec, policy.publish_age_limit(sb.profit_pct))):
                continue
            key = _refresh_key(leg)
            if key in proofs:
                continue
            proofs[key] = None
            if len(todo) >= config.INGEST_VERIFY_MAX:
                continue
            prev = _INGEST_VERIFY_COOLDOWN.get(key)
            if prev is not None and prev[1] == leg.updated:
                continue
            todo.append((sb, fields, key, runner, force_fresh, anom.reasons))
    for book, ids in boost.items():
        runtime.find(book).adapter.boost(ids)
    changed = 0
    for sb, nf, key, runner, force_fresh, anomaly_reasons in todo:
        book, fid, _ = key
        ev = sb.event
        mid, sid = nf["market_id"], nf["selection_id"]
        req = RefreshRequest(bookmaker=book, fixture_id=fid, market_ids=(mid,), selection_ids=(sid,),
                             candidate_id=f"{ev.id}|{sb.market}", force_fresh=True,
                             reason="anomaly_recheck" if force_fresh else "pre_publish_verify",
                             deadline_ms=policy.refresh_timeout_ms, max_confirmed_age_sec=policy.publish_age_limit(sb.profit_pct),
                             anomaly_reasons=tuple(anomaly_reasons))
        started = time.time()
        res = runner.refresh(req)
        matched = (res.request_id, res.bookmaker, res.fixture_id) == (req.request_id, book, fid)
        if outcomes is not None:
            outcomes[key] = dict(started_at=started, completed_at=time.time(),
                                 status=res.status if matched else 'response_mismatch')
        if not matched:
            continue
        if res.status not in (STATUS_REFRESHED, STATUS_NOT_FOUND):
            continue
        fresh = bridge.one(runner.store, book, fid, False, runner.store.now())
        _replace_quotes(ev, fresh, book)
        market = res.markets.get(mid, {})
        prices = market.get("prices")
        at, price = market.get("confirmed_at"), prices.get(sid) if isinstance(prices, dict) else None
        trusted = (res.status == STATUS_REFRESHED and res.matched_requested_markets
                   and res.matched_requested_selections and market.get("confirmation_trusted") is True
                   and market.get("status") == "open" and valid_price(price) and type(at) in (int, float))
        if trusted and started <= at <= time.time():
            proofs[key] = (at, price)
            _INGEST_VERIFY_COOLDOWN[key] = (now, at)
            changed += 1
            if outcomes is not None:
                outcomes[key].update(updated=at, price=price)
        elif outcomes is not None and res.status == STATUS_REFRESHED:
            outcomes[key]['status'] = 'stale' if trusted and at < started else 'proof_invalid'
    if todo:
        log.info("Overenie adaptérov: %d/%d potvrdených výberov", changed, len(todo))
    # prepočet aj po neúspešných pokusoch: overovanie trvá a kurz medzitým mohol prekročiť svoju platnosť
    result = recompute() if todo else surebets
    return [sb for sb in result if _refresh_proven(sb, proofs)] if proofs else result

def _verify_books(surebets: list, recompute) -> list:
    """Prematch, tesne pred odoslaním: stiahni čerstvý detail zápasu zo stávkoviek v VERIFY_BOOKS
    (napr. Tipsport – výpis všetkých strán trvá ~1 min, kurz v správe býval 2–3 min starý). Kurzy
    tej stávkovky v zápase sa vymenia a surebety sa prepočítajú. Max. VERIFY_BOOKS_MAX zápasov za sken."""
    global _ps_verifier
    if not config.VERIFY_BOOKS or not config.PULSESCORE_KEY:
        return surebets
    if _ps_verifier is None:
        from .providers.pulsescore import PulseScoreEventDetail
        _ps_verifier = PulseScoreEventDetail(config.PULSESCORE_KEY)
    from .matcher import _copy, _swap_sides, similarity
    now = time.time()
    todo, seen = [], set()
    for sb in sorted(surebets, key=lambda x: -x.profit_pct):
        if sb.event.id in seen:
            continue
        for leg in sb.legs:
            if not book_ok(leg.bookmaker, config.VERIFY_BOOKS) or leg.bookmaker == "Bet365":
                continue
            if leg.updated and now - leg.updated < config.VERIFY_BOOKS_AGE_SEC:
                continue
            ref = next((q.ref for outs in sb.event.markets.values() for qs in outs.values() for q in qs
                        if q.bookmaker == leg.bookmaker and q.ref), None)
            if ref and (leg.bookmaker, sb.event.id) not in {(t[1], t[0].id) for t in todo}:
                todo.append((sb.event, leg.bookmaker, ref))
        seen.add(sb.event.id)
        if len(todo) >= config.VERIFY_BOOKS_MAX:
            break
    if not todo:
        return surebets
    from concurrent.futures import ThreadPoolExecutor
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=min(len(todo), 4)) as pool:
        fresh_list = list(pool.map(lambda t: _ps_verifier.get(t[1], t[0].sport, t[2]), todo))
    changed = 0
    for (ev, book, _ref), fresh in zip(todo, fresh_list):
        if fresh is False:
            continue
        ev.detach_markets()
        for outs in ev.markets.values():           # žiadny detail (zápas zrušený/začal) = kurz preč
            for o in list(outs):
                outs[o] = [q for q in outs[o] if q.bookmaker != book]
        if fresh is not None:
            fresh = _copy(fresh)
            if similarity(fresh.home, ev.away) > similarity(fresh.home, ev.home):
                _swap_sides(fresh)
            for market, outs in fresh.markets.items():
                for o, qs in outs.items():
                    for q in qs:
                        ev.add_quote(market, o, q)
        changed += 1
    log.info("Overenie %s: %d zápasov za %.1f s", ",".join(config.VERIFY_BOOKS), changed, time.time() - t0)
    return recompute()


RESEARCH_FILE = Path("live_research.jsonl")   # všetci live kandidáti (aj zahodení) – na vyhodnotenie nastavení


def _research(events: list) -> None:
    """Zapíše každého live kandidáta na surebet (zisk ≥ −1 %, kurzy do 90 s) s vekom kurzov a časom
    od zmeny skóre. Z toho sa dá zistiť, ako dlho surebety vydržia a aké nastavenia sú optimálne."""
    if not config.LIVE_RESEARCH:
        return
    now = time.time()
    try:
        cands = find_surebets(events, 100, -1.0, 30, max_age_sec=90)
        if not cands:
            return
        if RESEARCH_FILE.exists() and RESEARCH_FILE.stat().st_size > 80_000_000:
            os.replace(RESEARCH_FILE, RESEARCH_FILE.with_suffix(".old.jsonl"))
        with RESEARCH_FILE.open("a", encoding="utf-8") as fh:
            for sb in cands:
                ev = sb.event
                last = _live_scores.get(f"{ev.sport}|{ev.home}|{ev.away}")
                since = None
                if last and last[0] == ev.score and last[1] > _first_match_seen.get(f"{ev.sport}|{ev.home}|{ev.away}", 0):
                    since = round(now - last[1])          # skutočná zmena skóre, ktorú sme videli
                fh.write(json.dumps({
                    "t": round(now, 1), "k": sb.key, "ev": f"{ev.home} – {ev.away}", "sp": ev.sport,
                    "lg": ev.league, "mk": sb.market, "p": sb.profit_pct, "sc": ev.score, "clk": ev.clock,
                    "since": since,
                    "legs": [[l.bookmaker, l.outcome, l.price, round(now - l.updated, 1) if l.updated else None]
                             for l in sb.legs]}, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 – výskum nesmie zhodiť scanner
        log.exception("Zápis live výskumu zlyhal")


_first_match_seen: dict[str, float] = {}


def _track(events: list, live: bool) -> None:
    try:
        TRACKER.update(events, live)
    except Exception:  # noqa: BLE001 – sledovanie nesmie zhodiť scanner
        log.exception("Sledovanie tipov zlyhalo")


def _live_filter(events: list) -> list:
    """LIVE ochrany: (1) po zmene skóre chvíľu nič neposielať – jedna stávkovka má ešte kurz spred gólu,
    (2) kurz Tipsportu starší ako LIVE_TIPSPORT_MAX_AGE_SEC vyhodiť (Tipsport live mešká 10–25 s),
    (3) kde je potvrdený kurz Tipsport SK priamo z prehliadača, oneskorený Tipsport CZ sa nepoužije."""
    now = time.time()
    out = []
    for ev in events:
        key = f"{ev.sport}|{ev.home}|{ev.away}"
        if ev.score:
            last = _live_scores.get(key)
            if last is None:
                # zápas vidíme prvýkrát – nevieme, kedy padol posledný gól, tak radšej počkať
                _live_scores[key] = (ev.score, now)
                _first_match_seen[key] = now
            elif last[0] != ev.score:
                _live_scores[key] = (ev.score, now)
            if now - _live_scores[key][1] < config.LIVE_GOAL_COOLDOWN_SEC:
                continue
        for outcomes in ev.markets.values():
            for o, quotes in outcomes.items():
                if any(q.bookmaker == "TipsportSK" for q in quotes):
                    outcomes[o] = [q for q in quotes if q.bookmaker != "TipsportCZ"]
        if config.LIVE_TIPSPORT_MAX_AGE_SEC:
            for outcomes in ev.markets.values():
                for o, quotes in outcomes.items():
                    outcomes[o] = [q for q in quotes if q.bookmaker != "TipsportCZ" or q.updated is None
                                   or now - q.updated <= config.LIVE_TIPSPORT_MAX_AGE_SEC]
        out.append(ev)
    if len(_live_scores) > 5000:          # staré zápasy zabudni
        for k in [k for k, (_, t) in _live_scores.items() if now - t > 4 * 3600]:
            del _live_scores[k]
            _first_match_seen.pop(k, None)
    return out


def _book_stats(events: list) -> dict:
    """Počet kurzov a vek (medián, 90 %) podľa stávkovky – na kontrolu, či zdroje idú a sú čerstvé."""
    now, ages, cnt = time.time(), {}, {}
    for ev in events:
        if type(ev.markets) is SnapshotMarkets and ev.markets.collect_book_ages(now, cnt, ages):
            continue
        for outs in ev.markets.values():
            for qs in outs.values():
                for q in qs:
                    cnt[q.bookmaker] = cnt.get(q.bookmaker, 0) + 1
                    if q.updated:
                        ages.setdefault(q.bookmaker, []).append(now - q.updated)
    out = {}
    for b, n in cnt.items():
        a = sorted(ages.get(b, []))
        out[b] = {"quotes": n, "age_med": round(a[len(a) // 2]) if a else None,
                  "age_p90": round(a[int(len(a) * 0.9)]) if a else None}
    return out


def _pair_stats(events: list, a: str = "TipsportCZ", b: str = "Bet365") -> dict:
    """Diagnostika: koľko zápasov majú obe stávkovky (a, b) a na ktorých trhoch majú obe kurz (podľa športu)."""
    out: dict[str, dict] = {}
    for ev in events:
        books = {q.bookmaker for outs in ev.markets.values() for qs in outs.values() for q in qs}
        s = out.setdefault(ev.sport, {"events": 0, "both": 0, "markets": {}, "only_a": {}, "only_b": {}})
        s["events"] += 1
        if a not in books or b not in books:
            continue
        s["both"] += 1
        for key, outs in ev.markets.items():
            mk = key.split("_")[0] if key.startswith(("totals_", "ah_", "1h_")) else key
            ha = any(q.bookmaker == a for qs in outs.values() for q in qs)
            hb = any(q.bookmaker == b for qs in outs.values() for q in qs)
            tgt = "markets" if ha and hb else "only_a" if ha else "only_b" if hb else None
            if tgt:
                s[tgt][mk] = s[tgt].get(mk, 0) + 1
    return out


def _coverage(events: list, book: str = "Bet365", now: float | None = None, samples: int = 12) -> dict:
    """Diagnostika pokrytia (11. 11. 2026): v koľkých spárovaných zápasoch `book` je, kde je sám (ostatní zápas nemajú alebo sa
    nespároval podľa mien) a kde chýba (zápas majú len ostatní). Podľa športu a času do začiatku; ukážky = najbližšie zápasy."""
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Europe/Bratislava")
    now = time.time() if now is None else now
    out: dict[str, dict] = {}
    for ev in events:
        if getattr(ev, "live", False):
            continue
        books = {q.bookmaker for outs in ev.markets.values() for qs in outs.values() for q in qs}
        if not books:
            continue
        start = ev.start.timestamp()
        s = out.setdefault(ev.sport, {"events": 0, "with": 0, "only": 0, "missing": 0, "missing_2plus": 0, "by_book": {},
                                      "missing_by_hours": {}, "_only": [], "_missing": []})
        s["events"] += 1
        has = book in books
        others = sorted(books - {book})
        for b in others:
            row = s["by_book"].setdefault(b, {"events": 0, "with": 0})
            row["events"] += 1
            row["with"] += int(has)
        label = f"{ev.start.astimezone(tz):%d.%m %H:%M} {ev.home} – {ev.away} · {ev.league}"[:150]
        if has and not others:
            s["only"] += 1
            s["_only"].append((start, label))
        elif has:
            s["with"] += 1
        else:
            s["missing"] += 1
            s["missing_2plus"] += int(len(others) >= 2)
            h = (start - now) / 3600
            bucket = "do 3 h" if h < 3 else "3–12 h" if h < 12 else "12–24 h" if h < 24 else "nad 24 h"
            s["missing_by_hours"][bucket] = s["missing_by_hours"].get(bucket, 0) + 1
            s["_missing"].append((start, f"{label} [{', '.join(others)}]"[:200]))
    for s in out.values():
        s["only_samples"] = [x for _, x in sorted(s.pop("_only"))[:samples]]
        s["missing_samples"] = [x for _, x in sorted(s.pop("_missing"))[:samples]]
    return out


def _pair_audit(events: list, book: str = "Bet365", limit: int = 120) -> dict:
    """Audit párovania (12. 11. 2026): ku každému zápasu, ktorý má LEN `book`, najpodobnejší zápas bez `book` v rovnakom čase
    (futbal/hokej/volejbal ±65 min, tenis ±8 h). Vysoké skóre = takmer isto ten istý zápas, ktorý sa nespároval kvôli zápisu mena;
    `leagues` = v ktorých súťažiach `book` ostáva sám (s počtom) – kandidáti na chýbajúci preklad alebo iný názov."""
    from zoneinfo import ZoneInfo
    from .matcher import similarity
    tz = ZoneInfo("Europe/Bratislava")
    alone: dict[str, list] = {}
    rest: dict[str, list] = {}
    for ev in events:
        if getattr(ev, "live", False):
            continue
        books = {q.bookmaker for outs in ev.markets.values() for qs in outs.values() for q in qs}
        if not books:
            continue
        if books == {book}:
            alone.setdefault(ev.sport, []).append(ev)
        elif book not in books:
            rest.setdefault(ev.sport, []).append((ev, sorted(books)))
    out: dict[str, dict] = {}
    for sport, evs in alone.items():
        tol = 8 * 3600 if sport == "tennis" else 65 * 60
        rows, leagues = [], {}
        for ev in evs:
            leagues[ev.league] = leagues.get(ev.league, 0) + 1
            t = ev.start.timestamp()
            best = None
            for other, books in rest.get(sport, []):
                if abs(other.start.timestamp() - t) > tol:
                    continue
                direct = min(similarity(ev.home, other.home), similarity(ev.away, other.away))
                swapped = min(similarity(ev.home, other.away), similarity(ev.away, other.home))
                one = max(similarity(ev.home, other.home), similarity(ev.away, other.away),
                          similarity(ev.home, other.away), similarity(ev.away, other.home))
                score = max(direct, swapped, 0.5 * one)      # jedno meno sedí úplne = polovičné skóre (druhé je zapísané inak)
                if best is None or score > best[0]:
                    best = score, other, books, swapped > direct
            if best and best[0] >= 0.45:
                score, other, books, sw = best
                rows.append((round(score, 2), f"{ev.start.astimezone(tz):%d.%m %H:%M} {ev.home} – {ev.away} · {ev.league}"[:130],
                             f"{other.start.astimezone(tz):%d.%m %H:%M} {other.home} – {other.away} · {other.league} [{', '.join(books)}]"[:170],
                             "opačné poradie" if sw else ""))
        rows.sort(key=lambda r: -r[0])
        out[sport] = {"alone": len(evs), "candidates": len(rows), "rows": [list(r) for r in rows[:limit]],
                      "leagues": dict(sorted(leagues.items(), key=lambda x: -x[1])[:40])}
    return out


def _market_families(events: list) -> dict:
    """Diagnostika: koľko kurzov má každá stávkovka v každom druhu trhu a športe (napr. icehockey rt_totals).
    Rodina cez typový kľúč (markets.parse, WP3.2) – kombinované trhy (cross_home, dnb_home…) po prvom
    tokene ako kedysi reťazcové delenie; h2h_regtime patrí do rodiny h2h."""
    from .markets import parse, prefix
    out: dict = {}
    for ev in events:
        for key, outs in ev.markets.items():
            mk = parse(key)
            fam = "h2h" if (mk.family == "h2h" and mk.period == "regtime") else \
                "combo" if mk.family.startswith("x:") else prefix(mk) + mk.family.split("_")[0]
            for qs in outs.values():
                for q in qs:
                    d = out.setdefault(q.bookmaker, {}).setdefault(ev.sport, {})
                    d[fam] = d.get(fam, 0) + 1
    return out


_NEAR = {"at": 0.0, "rows": []}
_MDIFF = {"at": 0.0, "data": None}
try:
    from zoneinfo import ZoneInfo as _ZI
    _BA_TZ = _ZI("Europe/Bratislava")
except Exception:  # noqa: BLE001
    _BA_TZ = timezone.utc


def _match_diff(pair_sources: list, events: list) -> dict | None:
    """Párovanie v2 naživo bez rizika (11. 11. 2026): raz za 5 min zlúči tie isté zdroje aj druhou verziou pravidiel
    (MATCH_V2 opačne) a vypíše rozdiel – zápasy, ktoré by druhá verzia spojila navyše / rozdelila. Členstvo podľa
    objektov kurzov (Quote sa pri zlučovaní nekopíruje)."""
    if time.time() - _MDIFF["at"] < 300:
        return _MDIFF["data"]
    _MDIFF["at"] = time.time()
    other = merge_sources(pair_sources, v2=not config.MATCH_V2)

    def groups(evs):
        g = {}
        for i, ev in enumerate(evs):
            for outs in ev.markets.values():
                for qs in outs.values():
                    for q in qs:
                        g[id(q)] = i
        return g

    def label(ev):
        books = sorted({q.bookmaker for outs in ev.markets.values() for qs in outs.values() for q in qs})
        t = ev.start.astimezone(_BA_TZ) if ev.start.tzinfo else ev.start     # zdroje majú rôzne pásma (UTC / +01:00)
        return f"{ev.sport} {t.strftime('%d.%m %H:%M')} {ev.home} – {ev.away} [{', '.join(books[:5])}]"

    def joins(a_evs, b_evs):
        ga = groups(a_evs)
        rows = []
        for ev in b_evs:
            parts = sorted({ga[id(q)] for outs in ev.markets.values() for qs in outs.values() for q in qs if id(q) in ga})
            if len(parts) > 1:
                rows.append([label(a_evs[i]) for i in parts])
        return rows

    cur, alt = ("v2", "v1") if config.MATCH_V2 else ("v1", "v2")
    _MDIFF["data"] = {"active": cur, "other": alt, "at": time.time(), "events_active": len(events), "events_other": len(other),
                      "other_joins": joins(events, other)[:150],   # druhá verzia SPOJÍ navyše (tieto skupiny)
                      "other_splits": joins(other, events)[:150]}  # druhá verzia ROZDELÍ (aktívna ich spája)
    return _MDIFF["data"]


def _near_misses(events: list) -> list:
    """Diagnostika chýb v názvoch: dvojice zlúčených zápasov (rovnaký šport, blízky čas, žiadna spoločná stávkovka),
    ktoré sa menami podobajú, ale párovanie ich NEspojilo. Počíta sa raz za 5 min (je to drahšie)."""
    from . import matcher
    if time.time() - _NEAR["at"] < 300:
        return _NEAR["rows"]
    _NEAR["at"] = time.time()
    lim = datetime.now(timezone.utc) + timedelta(hours=24)
    by: dict = {}
    for ev in events:
        if ev.start <= lim and not ev.live:
            books = frozenset(q.bookmaker for outs in ev.markets.values() for qs in outs.values() for q in qs)
            by.setdefault(ev.sport, []).append((ev, books))
    v2 = matcher._v2(None)
    norm = matcher._normalize
    sim_n = matcher._sim_normed
    rows = []
    for sport, lst in by.items():
        if not lst:
            continue
        win = 8 * 3600 if sport == "tennis" else 3 * 3600
        lst.sort(key=lambda x: x[0].start)
        t0 = lst[0][0].start
        pre = [(ev, (ev.start - t0).total_seconds(), bk, norm(ev.home, v2), norm(ev.away, v2))
               for ev, bk in lst]
        for i, (a, at, ba, ah, aa) in enumerate(pre):
            lim_t = at + win
            for b, bt, bb, bh, ba_n in pre[i + 1:]:
                if bt > lim_t:
                    break
                if ba & bb:
                    continue
                # Pri s1 < 0.2 (resp. t1 < 0.2) nemôže orientácia prejsť (min < 0.3 aj priemer < 0.6).
                s1 = sim_n(ah, bh, v2, False)
                s2 = sim_n(aa, ba_n, v2, False) if s1 >= 0.2 else None
                t1 = sim_n(ah, ba_n, v2, False)
                t2 = sim_n(aa, bh, v2, False) if t1 >= 0.2 else None
                ok_s = s2 is not None and (max(s1, s2) >= 0.8 and min(s1, s2) >= 0.3 or (s1 + s2) / 2 >= 0.6)
                ok_t = t2 is not None and (max(t1, t2) >= 0.8 and min(t1, t2) >= 0.3 or (t1 + t2) / 2 >= 0.6)
                if not ok_s and not ok_t:
                    continue
                if s2 is None:
                    s2 = sim_n(aa, ba_n, v2, False)
                if t2 is None:
                    t2 = sim_n(aa, bh, v2, False)
                if s1 + s2 < t1 + t2:
                    s1, s2 = t1, t2
                if max(s1, s2) >= 0.8 and min(s1, s2) >= 0.3 or (s1 + s2) / 2 >= 0.6:
                    rows.append({"sport": sport, "score": round((s1 + s2) / 2, 2), "dt_min": round((bt - at) / 60),
                                 "a": f"{a.home} – {a.away}", "a_books": sorted(ba)[:4],
                                 "b": f"{b.home} – {b.away}", "b_books": sorted(bb)[:4]})
    rows.sort(key=lambda r: -r["score"])
    _NEAR["rows"] = rows[:80]
    return _NEAR["rows"]


def _league_gaps(events: list) -> dict:
    """Futbal: ligy Bet365, kde Tipsport má góly (totals) a Bet365 nie (nie je v detaile líg) – kandidáti
    na BET365_DETAIL_LEAGUES. Plus využitie líg, ktoré v detaile sú."""
    from .markets import parse             # jediný kodek kľúča (WP3.2)
    from .providers.bet365_pulsescore import LEAGUE_OF_FI
    detail = set(config.BET365_DETAIL_LEAGUES)
    gaps: dict[str, int] = {}
    used: dict[str, int] = {}
    for ev in events:
        if ev.sport != "soccer":
            continue
        fis = {q.ref for outs in ev.markets.get("h2h", {}).values() for q in outs if q.bookmaker == "Bet365" and q.ref}
        lg = next((LEAGUE_OF_FI.get(str(f)) for f in fis if LEAGUE_OF_FI.get(str(f))), None)
        if not lg:
            continue
        # len holé totals_ (bez 1h_/home_/pts_ predpôn) – presne ako kedysi startswith("totals_")
        has = lambda b: any(q.bookmaker == b for k, outs in ev.markets.items()
                            if (mk := parse(k)).family == "totals" and mk.period == "match"
                            and not mk.side and not mk.unit
                            for qs in outs.values() for q in qs)
        tip, b365 = has("TipsportCZ"), has("Bet365")
        if tip and not b365:
            gaps[lg] = gaps.get(lg, 0) + 1
        if lg in detail and tip and b365:
            used[lg] = used.get(lg, 0) + 1
    top = sorted(gaps.items(), key=lambda x: -x[1])
    return {"gaps": top[:60], "detail_used": sorted(used.items(), key=lambda x: -x[1]),
            "detail_unused": sorted(detail - set(used))}


def _ext_check(events: list) -> dict:
    """Kontrola správnosti nových stávkoviek: kurz vs. Pinnacle na tom istom trhu a výsledku.
    Prehodené strany / zlý trh by dali veľké rozdiely (kurz 1,5 vs. 3,0)."""
    out: dict = {}
    for ev in events:
        if ev.sport != "soccer":
            continue
        for key, outs in ev.markets.items():
            mk = key.split("_")[0] if key.startswith(("totals_", "ah_", "1h_")) else key
            for o, qs in outs.items():
                pin = [q.price for q in qs if q.bookmaker.startswith("Pinnacle")] or \
                      [q.price for q in qs if q.bookmaker == "TipsportCZ"]        # btts / 1. polčas Pinnacle nemá
                if not pin:
                    continue
                ref_tip = not any(q.bookmaker.startswith("Pinnacle") for q in qs)
                for q in qs:
                    if ref_tip and q.bookmaker == "TipsportCZ":
                        continue
                    if q.bookmaker in ("FortunaSK", "NikeSK", "DOXXbet", "TipsportCZ", "Bet365"):
                        r = q.price / pin[0]
                        s_ = out.setdefault(q.bookmaker, {}).setdefault(mk, {"n": 0, "bad": 0, "ratios": [], "ex": []})
                        s_["n"] += 1
                        s_["ratios"].append(r)
                        if r > 1.3 or r < 0.7:
                            s_["bad"] += 1
                            if len(s_["ex"]) < 3:
                                s_["ex"].append(f"{ev.home} – {ev.away} {key} {o}: {q.price} vs Pinnacle {pin[0]}")
    for b in out.values():
        for s_ in b.values():
            rs = sorted(s_.pop("ratios"))
            s_["median"] = round(rs[len(rs) // 2], 3) if rs else None
    return out


def _closeness(ev) -> float:
    """Najlepší možný zisk v % na trhoch zápasu (najlepšie kurzy zo všetkých stávkoviek) – čím bližšie
    k nule alebo nad nulou, tým skôr sa oplatí obnoviť detail."""
    from .arbitrage import _quick_profit, required_outcomes
    best = -100.0
    for key, outs in ev.markets.items():
        need = required_outcomes(key, outs)
        if not need or any(not outs.get(o) for o in need):
            continue
        best = max(best, _quick_profit([max(q.price for q in outs[o]) for o in need]))
    return best


_TS_PEND: dict[str, float] = {}       # Tipsport ID zápasu -> kedy sme žiadali overenie z tipsport.sk
_TS_FAMILIES = ("h2h", "dc", "totals_", "1h_totals_", "ah_", "btts", "dnb", "1h_h2h", "home_totals_", "away_totals_", "set1_h2h")


def _swap_leg(key: str, out: str) -> tuple[str, str]:
    """Kľúč a výsledok z pohľadu stávkovky, ktorá má domácich a hostí naopak."""
    from .markets import swapped_key, swapped_outcome
    # ah_, rt_ah_, sets_ah_ aj home_/away_totals_; víťazný rozdiel „1:2“ -> „-2:-1“
    return swapped_key(key), swapped_outcome(key, out)


def _tipsport_web_check(best):
    """("wait"|"reject"|"ok", surebet, poznámka). Tipsport noha sa overí kurzom priamo z tipsport.sk
    (rozšírenie v Chrome používateľa stiahne 1 zápas). Bez odpovede do TIPSPORT_WEB_WAIT s -> ok s poznámkou."""
    from dataclasses import replace
    from .arbitrage import calc_stakes, leg_market
    from .matcher import orientation, similarity
    from .providers import extension as ext
    legs = [l for l in best.legs if l.bookmaker == "TipsportCZ"]
    mid = _ts_mid(legs[0].link) if legs else None
    if not mid:
        return "ok", best, ""
    now = time.time()
    if not ext.verify_online():                # Chrome s rozšírením nebeží – nečakať zbytočne 8 s
        return "ok", best, "\n⚠️ <i>Tipsport neoverený priamo (Chrome s rozšírením je vypnutý)</i>"
    asked = _TS_PEND.get(mid)
    if not asked or now - asked > 20:          # kurz z tipsport.sk max. ~20 s starý
        _TS_PEND[mid] = now
        ext.request_verify("tipsport", mid)
        return "wait", best, ""
    fresh = ext.tipsport_fresh(mid, asked)
    if fresh is None:
        if now - asked < config.TIPSPORT_WEB_WAIT:
            return "wait", best, ""
        return "ok", best, "\n⚠️ <i>Tipsport neoverený priamo (Chrome s rozšírením neodpovedal)</i>"
    data, ts = fresh
    ev = best.event
    home, away, mk = ext.tipsport_markets(data, ev.sport)
    side = orientation(home, away, ev.home, ev.away)
    if side is None:
        log.info("Tipsport web: %s – %s vs. %s – %s – nejasné, kto je domáci – tip neodoslaný", ev.home, ev.away, home, away)
        return "reject", best, ""
    swapped = side == "swapped"
    prices, new_legs, changed = [], [], []
    for l in best.legs:
        if l.bookmaker != "TipsportCZ":
            prices.append(l.price)
            new_legs.append(l)
            continue
        key, out = leg_market(best.market, l.outcome), l.outcome
        if swapped:
            key, out = _swap_leg(key, out)
        price = mk.get(key, {}).get(out)
        if price is None:
            if key.startswith(_TS_FAMILIES):
                log.info("Tipsport web: %s – %s %s %s už nie je v ponuke – tip neodoslaný", ev.home, ev.away, key, out)
                return "reject", best, ""
            return "ok", best, "\n⚠️ <i>Tipsport neoverený priamo (tento trh neviem overiť)</i>"
        if abs(price - l.price) > 1e-9:
            changed.append(f"{l.price}→{price}")
        prices.append(price)
        new_legs.append(replace(l, price=price, updated=ts))
    profit, stakes = calc_stakes(prices, best.total_stake, config.STAKE_ROUND)
    if profit < config.MIN_PROFIT:
        log.info("Tipsport web: %s – %s kurz %s, surebet už neplatí (%.2f %%) – neodoslaný",
                 ev.home, ev.away, ", ".join(changed) or "?", profit)
        return "reject", best, ""
    new_legs = [replace(l, stake=st) for l, st in zip(new_legs, stakes)]
    note = f"\n✅ <i>Tipsport overený priamo na tipsport.sk (pred {max(0, int(now - ts))} s)"
    note += f", kurz {', '.join(changed)}</i>" if changed else "</i>"
    return "ok", replace(best, legs=new_legs, profit_pct=round(profit, 2)), note


_STARTED = time.time()
_B365_NORUN: dict[str, float] = {}    # Bet365 ID zápasu -> odkedy čakáme na automat, ktorý práve nebeží
_B365_PEND: dict[str, float] = {}     # Bet365 ID zápasu -> kedy sme žiadali overenie v Chrome


_B365_RETRY: set = set()        # zápasy, pre ktoré sa po „stránka nesedí“ už žiadal druhý záber


def _bet365_web_check(best):
    """("wait"|"reject"|"ok"|"skip", surebet, poznámka). Bet365 noha sa overí kurzom priamo zo stránky Bet365:
    automat v Chrome otvorí detail zápasu prednostne. "skip" = overenie sa nedá použiť (iný šport, automat nebeží)."""
    from dataclasses import replace
    from .arbitrage import calc_stakes, leg_market
    from .matcher import similarity
    from . import bet365_chrome as bc
    ev = best.event
    legs = [l for l in best.legs if l.bookmaker == "Bet365"]
    keys = {leg_market(best.market, l.outcome) for l in legs}
    comp = ""
    if ev.sport in ("tennis", "volleyball"):    # len víťaz zápasu; adresa potrebuje aj číslo súťaže
        tr = next((bc.tennis_route(l.link) for l in legs if bc.route_sport(l.link) == ev.sport), None)
        if not tr or keys != {"h2h"}:
            return "skip", best, ""
        comp, fi = tr
    else:
        fi = next((bc.route_id(l.link) for l in legs if bc.route_id(l.link)), None)
        if not legs or not fi or ev.sport != "soccer":
            return "skip", best, ""
        if not all(k == "h2h" or k.startswith(("ah_", "totals_")) for k in keys):
            return "skip", best, ""             # dvojitá šanca, polčasy… detail v Chrome zatiaľ nečíta
    now = time.time()
    if not bc.runner_alive(now):
        # 10. 11. 2026 22:18: tip (volejbal Hillstate – GS Caltex, starý kurz 1.80) odišiel neoverený hneď po reštarte
        # scannera a rozšírenia – automat sa práve načítaval. Ak automat bežal pred chvíľou (alebo scanner práve
        # naštartoval), počkať na neho; až po BET365_RUNNER_GRACE_SEC poslať s varovaním.
        first = _B365_NORUN.setdefault(fi, now)
        recent = bc.runner_alive(now, max_age=900) or now - _STARTED < 180
        if recent and now - first < config.BET365_RUNNER_GRACE_SEC:
            return "wait", best, ""
        return "skip", best, "\n⚠️ <i>Bet365 neoverený v Chrome (automat Bet365 nebeží)</i>"
    _B365_NORUN.pop(fi, None)
    asked = _B365_PEND.get(fi)
    if not asked or now - asked > 60:
        _B365_PEND[fi] = now
        bc.request_verify(fi, ev.home, ev.away, ev.start.timestamp(), keys, now, ev.sport, comp)
        return "wait", best, ""
    cap = bc.fresh_capture(fi, asked, now)
    if cap is None:
        if now - asked < config.BET365_WEB_WAIT:
            return "wait", best, ""
        return "skip", best, "\n⚠️ <i>Bet365 neoverený v Chrome (automat nestihol odpovedať)</i>"
    if cap == "unavailable":
        if config.BET365_UNAVAILABLE_REJECT:
            log.info("Bet365 Chrome: %s – %s – stránka zápasu na Bet365 nie je k dispozícii – tip neodoslaný", ev.home, ev.away)
            return "reject", best, ""
        return "skip", best, ("\n⚠️ <i>Bet365 neoverený: odkaz na zápas neotvoril stránku zápasu – nájdi ho na Bet365 ručne "
                              "a skontroluj kurz</i>")
    mk, ts, head = cap
    sh, sa = similarity(head["home"], ev.home), similarity(head["away"], ev.away)
    swapped = False
    if ev.sport in ("tennis", "volleyball") and max(sh, sa) < 0.9:      # tenis: stávkovky mávajú hráčov v opačnom poradí
        xh, xa = similarity(head["home"], ev.away), similarity(head["away"], ev.home)
        if min(xh, xa) >= 0.9:
            swapped, sh, sa = True, xh, xa
    # Tenis: čas začiatku sa medzi stávkovkami líši (program dňa vs. odhad) -> rozhodujú obe mená; futbal: dátum + strana.
    if (min(sh, sa) < 0.9) if ev.sport == "tennis" else (not bc.date_matches(head["date_label"], ev.start) or max(sh, sa) < 0.9):
        # 10. 11. 2026 23:10: volejbal Hillstate – GS Caltex po úspešnom overení o 4 min znova „stránka nesedí“ bez stopy v logu.
        # Zapísať, čo sa porovnávalo, a raz požiadať automat o nový záber (mohol zachytiť stránku počas prechodu).
        log.info("Bet365 Chrome: stránka nesedí – čakané %s – %s %s, na stránke %s – %s %s (podobnosť %.2f/%.2f)",
                 ev.home, ev.away, bc._date_label(ev.start), head.get("home"), head.get("away"),
                 head.get("date_label"), sh, sa)
        if fi not in _B365_RETRY:
            _B365_RETRY.add(fi)
            _B365_PEND.pop(fi, None)
            return "wait", best, ""
        return "skip", best, "\n⚠️ <i>Bet365 neoverený v Chrome (stránka nesedí so zápasom)</i>"
    _B365_RETRY.discard(fi)
    prices, new_legs, changed = [], [], []
    for l in best.legs:
        if l.bookmaker != "Bet365":
            prices.append(l.price)
            new_legs.append(l)
            continue
        price = mk.get(leg_market(best.market, l.outcome), {}).get(
            {"home": "away", "away": "home"}.get(l.outcome, l.outcome) if swapped else l.outcome)
        if price is None:
            log.info("Bet365 Chrome: %s – %s %s %s na stránke nie je – tip neodoslaný", ev.home, ev.away, best.market, l.outcome)
            return "reject", best, ""
        if abs(price - l.price) > 1e-9:
            changed.append(f"{l.price}→{price}")
        prices.append(price)
        new_legs.append(replace(l, price=price, updated=ts))
    profit, stakes = calc_stakes(prices, best.total_stake, config.STAKE_ROUND)
    if profit < max(config.MIN_PROFIT, config.SEND_MIN_PROFIT):
        log.info("Bet365 Chrome: %s – %s kurz %s, surebet už neplatí (%.2f %%) – neodoslaný",
                 ev.home, ev.away, ", ".join(changed) or "?", profit)
        return "reject", best, ""
    new_legs = [replace(l, stake=st) for l, st in zip(new_legs, stakes)]
    note = f"\n✅ <i>Bet365 overený priamo na stránke (pred {max(0, int(now - ts))} s)"
    note += f", kurz {', '.join(changed)}</i>" if changed else "</i>"
    return "ok", replace(best, legs=new_legs, profit_pct=round(profit, 2)), note


def _fair_price(ev, key: str, out: str, max_age: float = 900, books=None) -> float | None:
    """Férový kurz výsledku podľa ostrých stávkoviek (FAIR_BOOKS: Pinnacle, Betfair) bez ich marže.
    Dvojtip sa počíta z 1X2. Z viacerých stávkoviek berie VYŠŠÍ férový kurz (miernejšia kontrola)."""
    now, best = time.time(), None
    src_key = "h2h" if key == "dc" else key
    m = ev.markets.get(src_key) or {}
    for book in (books or config.FAIR_BOOKS):
        probs = {}
        for o, qs in m.items():
            q = next((q for q in qs if q.bookmaker.startswith(book) and q.price > 1
                      and (not q.updated or now - q.updated < max_age)), None)
            if q:
                probs[o] = 1 / q.price
        need = {"home", "draw", "away"} if src_key == "h2h" and ev.sport == "soccer" else None
        if len(probs) < 2 or (need and not need <= set(probs)):
            continue
        tot = sum(probs.values())
        if key == "dc":
            parts = {"1X": ("home", "draw"), "X2": ("draw", "away"), "12": ("home", "away")}.get(out)
            # 10. 11. 2026: dvojtip mimo futbalu (hokej…) bez remízy v 1X2 ostrej stávkovky -> KeyError 'draw' zhodil
            # CELÝ sken (10:48–11:12 žiadne skeny). Chýbajúci výsledok = férový kurz z tejto stávkovky nepoznáme.
            if not parts or any(x not in probs for x in parts):
                continue
            p = sum(probs[x] for x in parts) / tot
        else:
            p = probs.get(out, 0) / tot
        if p and 0 < p < 1:
            best = max(best or 0, 1 / p)
    return best


def _b365_event_stale(ev) -> str | None:
    """Starý zápas na Bet365: hocijaký iný kurz Bet365 v tomto zápase je o viac ako BET365_EVENT_STALE_PCT nad
    férovým kurzom Pinnacle/Betfair/Stake (8. 11.: Villarreal B pod 2.5 +18 % -> aj pod 3.5 bol starý;
    Maledivy AH +0.5 +23 % -> aj AH +1.5). Bet365 má maržu, normálne je pod férovým kurzom."""
    if not config.BET365_EVENT_STALE_PCT:
        return None
    worst = None
    for key, outs in ev.markets.items():
        for out, qs in outs.items():
            q = next((q for q in qs if q.bookmaker == "Bet365"), None)
            if not q:
                continue
            fair = _fair_price(ev, key, out)
            if fair and q.price > fair * (1 + config.BET365_EVENT_STALE_PCT / 100):
                r = q.price / fair - 1
                if not worst or r > worst[0]:
                    worst = (r, f"{key} {out} {q.price} vs. férový {fair:.3f} (+{r * 100:.0f} %)")
    return worst[1] if worst else None


def _b365_at_fair(sb) -> bool:
    """Kurz Bet365 nie je nad férovým kurzom ostrých stávkoviek (Pinnacle/Betfair/Stake) – surebet vzniká na druhej
    stávkovke, Bet365 sedí s trhom. Taký kurz môže byť aj starší (BET365_FAIR_OK_MAX_AGE_MIN): starý kurz je nebezpečný,
    len keď je NAD trhom (8. 11. tenis Halys: Bet365 2.25 = -3 % pod Pinnacle, zastavený len pre vek 6 min)."""
    from .arbitrage import leg_market
    if not config.BET365_FAIR_OK_MAX_AGE_MIN:
        return False
    legs = [l for l in sb.legs if l.bookmaker == "Bet365"]
    if not legs or _b365_event_stale(sb.event):
        return False
    for l in legs:
        fair = _fair_price(sb.event, leg_market(sb.market, l.outcome), l.outcome, max_age=600)
        if not fair or l.price > fair:
            return False
    return True


def _b365_off_market(sb) -> str | None:
    """Popis, ak je kurz Bet365 v surebete výrazne nad férovým kurzom trhu (starý kurz), inak None."""
    info = _b365_off_market_info(sb)
    return info[1] if info else None


def _b365_off_market_info(sb) -> tuple[str, str] | None:
    """("warn" | "block", popis) alebo None. 9. 11. (používateľ overil ručne, Mijas – Real Jaén: Bet365 5.0 bol
    skutočný, hoci +5,3 % nad Pinnacle): mierna odchýlka = tip ide s ⚠️, zastaví sa až veľká (BET365_OFFMARKET_BLOCK_PCT)
    alebo keď je starý celý zápas (iný kurz Bet365 > BET365_EVENT_STALE_PCT)."""
    from .arbitrage import leg_market
    if not config.BET365_OFFMARKET_PCT:
        return None
    others = {l.bookmaker for l in sb.legs if l.bookmaker != "Bet365"}
    for l in sb.legs:
        if l.bookmaker != "Bet365":
            continue
        key = leg_market(sb.market, l.outcome)
        fair, pct, src = _fair_price(sb.event, key, l.outcome), config.BET365_OFFMARKET_PCT, "Pinnacle/Betfair/Stake"
        if not fair and config.BET365_OFFMARKET_SOFT_PCT:
            # bez ostrej stávkovky: porovnanie s Tipsportom/Fortunou/Niké/DOXX, ktoré NIE SÚ druhou nohou surebetu
            # (proti druhej nohe je surebet vždy o jej maržu nad jej férovým kurzom) – vyšší prah, mäkké kurzy
            soft = tuple(b for b in SOFT_FAIR_BOOKS if b not in others)
            fair, pct, src = (_fair_price(sb.event, key, l.outcome, books=soft) if soft else None,
                              config.BET365_OFFMARKET_SOFT_PCT, "/".join(soft))
        if fair and l.price > fair * (1 + pct / 100):
            dev = (l.price / fair - 1) * 100
            block = config.BET365_OFFMARKET_BLOCK_PCT if src.startswith("Pinnacle") else config.BET365_OFFMARKET_SOFT_BLOCK_PCT
            text = f"{l.outcome} {l.price} vs. férový {fair:.3f} podľa {src} (+{dev:.1f} %)"
            if src.startswith("Pinnacle"):
                return ("block" if not block or dev > block else "warn"), text
            return ("block" if block and dev > block else "warn"), text        # mäkké: 0 = nikdy nezastaviť
        stale = _b365_event_stale(sb.event)
        if stale:
            return "block", "iný kurz Bet365 v zápase je starý: " + stale
    return None


SOFT_FAIR_BOOKS = ("TipsportCZ", "FortunaSK", "NikeSK", "DOXXbet")   # len diagnostika – porovnanie s mäkkými stávkovkami


_SAFE_LOGGED: dict = {}


def _safe(fn, *args, default=None):
    """Pomocná kontrola (férový kurz, Bet365 mimo trhu, diagnostika) nesmie zhodiť celý sken – 10. 11. jedna chyba
    v _fair_price zastavila skenovanie na 25 min. Pri chybe vráti default a zaloguje ju najviac raz za 10 min."""
    try:
        return fn(*args)
    except Exception:  # noqa: BLE001
        now = time.time()
        if now - _SAFE_LOGGED.get(fn.__name__, 0) > 600:
            _SAFE_LOGGED[fn.__name__] = now
            log.exception("Kontrola %s zlyhala – preskočená, sken pokračuje", fn.__name__)
        return default


def _b365_fair_info(sb) -> str | None:
    """Diagnostika do state.json: kurz Bet365 vs. férový kurz trhu (alebo prečo sa nedá porovnať)."""
    from .arbitrage import leg_market
    try:
        for l in sb.legs:
            if l.bookmaker == "Bet365":
                key = leg_market(sb.market, l.outcome)
                fair = _fair_price(sb.event, key, l.outcome)
                soft = _fair_price(sb.event, key, l.outcome, books=SOFT_FAIR_BOOKS)
                out = f"{(l.price / fair - 1) * 100:+.1f} % (férový {fair:.3f})" if fair else "bez Pinnacle/Betfair/Stake"
                ev_st = _b365_event_stale(sb.event)
                return out + (f"; mäkké {(l.price / soft - 1) * 100:+.1f} % ({soft:.3f})" if soft else "") + \
                    (f"; zápas starý: {ev_st}" if ev_st else "")
    except Exception:  # noqa: BLE001 – len diagnostika
        return None
    return None


_BLOCK = {"start": time.time(), "sent": 0, "why": {}}
_VSKIP = {"n": 0}            # koľko overení Bet365 sa ušetrilo (kurz sedí s trhom / tichý tip)
BLOCK_FILE = Path("blocked_stats.jsonl")


def _blocked(reason: str, sb) -> None:
    """Zapamätá si, že tip do Telegramu bol zastavený (rôzne tipy, nie skeny) – súhrn každých 10 min."""
    _BLOCK["why"].setdefault(reason, {})[sb.key] = f"{sb.event.home} – {sb.event.away} {sb.market} {sb.profit_pct:.2f} %"


def _block_report(new: int) -> None:
    _BLOCK["sent"] += new
    if time.time() - _BLOCK["start"] < 600:
        return
    why = {k: len(v) for k, v in _BLOCK["why"].items()}
    fetched = _b365_verifier.fetched_last_minute() if _b365_verifier else 0
    log.info("Za 10 min: do Telegramu %d tipov (+ tiché %d); zastavené: %s; Bet365 overenie: posledná minúta %d stiahnutí, "
             "ušetrené %d", _BLOCK.get("tg", 0), _BLOCK["sent"] - _BLOCK.get("tg", 0),
             ", ".join(f"{k} {n}" for k, n in sorted(why.items(), key=lambda x: -x[1])) or "nič", fetched, _VSKIP["n"])
    from .providers import RateLimiter
    why["_b365_verify_last_min"], why["_b365_verify_skipped"] = fetched, _VSKIP["n"]
    why["_b365_used_last_min"], why["_b365_near_10min"] = RateLimiter.used("bet365"), _B365_NEAR["n"]
    why["_b365_overlay_events"] = _B365_OVERLAY["n"]
    log.info("Bet365 limit: posledná minúta %d/60 requestov, predstih za 10 min %d zápasov, čerstvý detail v %d zápasoch",
             why["_b365_used_last_min"], _B365_NEAR["n"], _B365_OVERLAY["n"])
    from .providers.bet365_pulsescore import stats_429
    st = stats_429()
    why["_b365_req_10min"], why["_b365_429_10min"] = st["requests"], st["n429"]
    log.info("Bet365 PulseScore za 10 min: %d requestov, %d× 429 (%.1f %%), priemer %.1f s/request; %s",
             st["requests"], st["n429"], st["pct429"], st["avg_sec"],
             ", ".join(f"{k} {v['requests']}/{v['n429']}" for k, v in st["by_kind"].items()))
    _VSKIP["n"] = 0
    _B365_NEAR["n"] = 0
    try:
        with BLOCK_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": time.time(), "sent": _BLOCK["sent"], "why": why,
                                 "ex": {k: list(v.values())[:5] for k, v in _BLOCK["why"].items()}},
                                ensure_ascii=False) + "\n")
    except OSError:
        pass
    _BLOCK.update(start=time.time(), sent=0, tg=0, why={})
    _prune_caches()


def _prune_caches(now: float | None = None) -> None:
    """Pomocné mapy (zápas -> čas) inak rastú, kým server beží (dni = desaťtisíce zápasov).
    Volá sa raz za 10 min zo súhrnu."""
    now = now or time.time()
    for k in [k for k, t in _HIGH_SKIP.items() if now - t > 900]:       # logovanie sa opakuje po 5 min
        del _HIGH_SKIP[k]
    for k in [k for k, t in _B365_PEND.items() if now - t > 3600]:
        del _B365_PEND[k]
    for k in [k for k, t in _B365_NORUN.items() if now - t > 3600]:
        del _B365_NORUN[k]
    for k in [k for k, t in _TS_PEND.items() if now - t > 3600]:        # overenie Tipsportu platí ~20 s
        del _TS_PEND[k]
    for k in [k for k, v in _TS_MARKETS.items() if now - v[0] > 600]:   # čítajú sa len súbory ≤ 45 s
        del _TS_MARKETS[k]
    _prune_anomaly_recheck(now)              # uložené vynútené revalidácie publikácie (jeden deň)


_HIGH_SKIP: dict[str, float] = {}                    # surebet -> kedy naposledy zalogované "vysoký zisk, starý kurz"
_TS_MARKETS: dict[str, tuple[float, tuple]] = {}     # mid -> (mtime, rozparsovaný zápas z tipsport.sk)
_TS_NEAR: list[float] = []                            # časy požiadaviek "takmer surebet" (limit za minútu)


def _ts_mid(link: str | None) -> str | None:
    m = re.search(r"/kurzy/zapas/[^/]+/(\d+)", link or "")
    return m.group(1) if m else None


def _tipsport_prefer_web(events: list) -> None:
    """Zápas, ktorý má Tipsport priamo z tipsport.sk (samostatný zberač, origin chrome), nepoužije kurzy Tipsportu
    z PulseScore – jedna stávkovka = jeden zdroj, starý kurz z PulseScore nesmie prebiť čerstvý z webu."""
    for ev in events:
        if type(ev.markets) is SnapshotMarkets:   # PREMATCH bridge nikdy neposiela origin=chrome
            continue
        if not any(q.bookmaker == "TipsportCZ" and q.origin == "chrome"
                   for outs in ev.markets.values() for qs in outs.values() for q in qs):
            continue
        for key in list(ev.markets):
            outs = ev.markets[key]
            for o in list(outs):
                outs[o] = [q for q in outs[o] if q.bookmaker != "TipsportCZ" or q.origin == "chrome"]
                if not outs[o]:
                    del outs[o]
            if not outs:
                del ev.markets[key]


def _tipsport_overlay(events: list) -> None:
    """Ak rozšírenie nedávno (≤ 45 s) stiahlo zápas z tipsport.sk, nahradiť ním kurzy TipsportCZ z PulseScore
    (tie bývajú 1–2 min staré). Nové objekty Quote – zdroje si svoje dáta cachujú."""
    from dataclasses import replace
    from .matcher import orientation
    from .providers import extension as ext
    d = ext.ROOT / "tipsport"
    if not d.exists():
        return
    now = time.time()
    fresh = {}
    for f in d.glob("m*.json"):
        mt = ext._mtime(f)              # 11. 11.: súbor zmazaný medzi glob a stat zhodil celý overlay
        if not mt or now - mt > 45:
            continue
        mid = f.stem[1:]
        hit = _TS_MARKETS.get(mid)
        if not hit or hit[0] != mt:
            try:
                j = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            hit = (mt, (j.get("ts", mt), j.get("data")), {})
            _TS_MARKETS[mid] = hit
        fresh[mid] = hit
    if not fresh:
        return
    for ev in events:
        mid = next((_ts_mid(q.link) for outs in ev.markets.values() for qs in outs.values() for q in qs
                    if q.bookmaker == "TipsportCZ" and _ts_mid(q.link)), None)
        if mid not in fresh:
            continue
        _, (ts, raw), parsed = fresh[mid]
        if ev.sport not in parsed:           # trhy podľa športu (hokej: riadny čas ≠ do rozhodnutia)
            parsed[ev.sport] = ext.tipsport_markets(raw, ev.sport)
        home, away, mk = parsed[ev.sport]
        side = orientation(home, away, ev.home, ev.away)
        if side is None:                     # nejasné poradie strán -> čerstvé kurzy nepoužiť (radšej žiadne ako prehodené)
            continue
        swapped = side == "swapped"
        ev.detach_markets()
        for key, outs in ev.markets.items():
            for o, qs in outs.items():
                for i, q in enumerate(qs):
                    if q.bookmaker != "TipsportCZ":
                        continue
                    k2, o2 = _swap_leg(key, o) if swapped else (key, o)
                    if k2 not in mk:
                        continue
                    price = mk[k2].get(o2)
                    if price is None:          # na tipsport.sk už výsledok nie je (stiahnutý) – kurz zahodiť
                        qs[i] = replace(q, price=1.0, updated=ts)
                    else:
                        qs[i] = replace(q, price=price, updated=ts)


def _tipsport_near(near: list) -> None:
    """Takmer surebety (do BET365_VERIFY_NEAR) s Tipsportom: požiadať rozšírenie o čerstvý zápas z tipsport.sk
    – ak sa kurz pohol, surebet sa nájde hneď a nie až o 1–2 min z PulseScore. Max. TIPSPORT_NEAR_PER_MIN za minútu."""
    from .providers import extension as ext
    now = time.time()
    _TS_NEAR[:] = [t for t in _TS_NEAR if now - t < 60]
    for sb in sorted(near, key=lambda x: -x.profit_pct):
        if len(_TS_NEAR) >= config.TIPSPORT_NEAR_PER_MIN:
            break
        mid = next((_ts_mid(l.link) for l in sb.legs if l.bookmaker == "TipsportCZ"), None)
        if not mid or now - _TS_PEND.get(mid, 0) < 30:
            continue
        _TS_PEND[mid] = now
        _TS_NEAR.append(now)
        ext.request_verify("tipsport", mid)


_WANTED_AT = [0.0]


def _ext_wanted(events: list) -> None:
    """Pre Chrome rozšírenie: zápasy Fortuny/Niké/DOXXbetu, ktoré má aj Tipsport alebo Bet365 – rozšírenie
    si k nim sťahuje detail (góly, handicap), najbližšie zápasy prvé. Zápis max. raz za 30 s."""
    if time.time() - _WANTED_AT[0] < 10:          # 9. 11.: 30 -> 10 s (horúci zoznam musí byť čerstvý)
        return
    _WANTED_AT[0] = time.time()
    bookmap = {"FortunaSK": "fortuna", "NikeSK": "nike", "DOXXbet": "doxxbet", "Tipos": "tipos", "Synottip": "synottip", "Stake": "stake"}
    rows = []
    for ev in events:
        # 9. 11.: aj hokej a volejbal – inak Niké/DOXXbet k nim nesťahovali detail (góly, handicap, sety)
        if ev.sport not in ("soccer", "icehockey", "volleyball"):
            continue
        refs, main, books = {}, False, set()
        for outs in ev.markets.values():
            for qs in outs.values():
                for q in qs:
                    books.add(q.bookmaker)
                    if q.bookmaker in ("TipsportCZ", "Bet365"):
                        main = True
                    elif q.bookmaker in bookmap and q.ref:
                        refs[bookmap[q.bookmaker]] = str(q.ref)
                    if q.bookmaker == "TipsportCZ" and q.origin == "chrome" and q.ref and config.TIPSPORT_WEB_FEED:
                        refs["tipsport"] = str(q.ref)     # samostatný zberač: detail (góly, handicap…) k spárovaným zápasom
        # 11. 11. 2026: bez PulseScore (Tipsport/Bet365 nechodia) by zoznam ostal prázdny a Niké/Fortuna/DOXXbet by nesťahovali
        # detaily (góly, handicap…) k ničomu -> stačí, že zápas majú aspoň dve stávkovky (surebet sa dá nájsť aj medzi nimi).
        if len(books) < 2:
            refs.pop("tipsport", None)          # Tipsport sám: detail netreba (nie je s čím porovnať)
        if (main or len(books) >= 2) and refs:
            rows.append((-_closeness(ev), ev.start, refs))
    # najprv zápasy blízko surebetu (najlepšie kurzy dávajú zisk nad -3 %), potom podľa začiatku
    rows.sort(key=lambda x: (0 if x[0] < 3 else 1, x[0] if x[0] < 3 else 0, x[1]))
    want: dict[str, list] = {b: [] for b in [*bookmap.values(), "tipsport"]}
    for _, start, refs in rows:
        for b, r in refs.items():
            if len(want[b]) < 300 and r not in want[b]:
                want[b].append(r)
    if config.STAKE_FEED:
        try:                                   # Stake: plné kurzy len pre turnaje, kde je zápas aj u slovenských stávkoviek
            from .providers import stake as _stake
            want["stake"] = _stake.targets(events)[:120]
        except Exception:  # noqa: BLE001
            log.exception("Stake: výber turnajov zlyhal")
    # 9. 11.: "horúce" zápasy (najlepšie kurzy dávajú zisk od EXT_HOT_PCT %, t. j. blízko surebetu) – rozšírenie
    # ich obnovuje každých ~6 s mimo bežného kola, aby sa pohyb kurzu na SK stávkovke prejavil hneď
    hot: dict[str, list] = {b: [] for b in [*bookmap.values(), "tipsport"]}
    cap = {"doxxbet": config.EXT_HOT_MAX_DOXX}
    for negc, start, refs in rows:
        if -negc < config.EXT_HOT_PCT:
            break
        for b, r in refs.items():
            if len(hot[b]) < cap.get(b, config.EXT_HOT_MAX) and r not in hot[b]:
                hot[b].append(r)
    try:
        Path("ingest").mkdir(exist_ok=True)
        tmp = Path("ingest/wanted.json.tmp")
        from .hybrid import plan
        from .bet365_crawl import plan as bet365_plan, update_known
        b365_hybrid = config.BET365_CHROME_HYBRID and not _ingest_owned("Bet365")
        known = update_known(events, time.time()) if b365_hybrid else None
        tmp.write_text(json.dumps({"at": time.time(), "wanted": want, "hot": hot, "hybrid": plan(), "bet365": bet365_plan(events, time.time(), b365_hybrid, config.MAX_HOURS_AHEAD, _closeness, known, config.BET365_CHROME_LISTS + ([] if "tennis" in config._OFF else _bc_tennis_comps(events, time.time(), config.BET365_TENNIS_COMPS)), config.BET365_LIST_PERIOD, config.BET365_LIST_SEC)}), encoding="utf-8")
        tmp.replace("ingest/wanted.json")
    except OSError:
        log.exception("Zápis wanted.json zlyhal")


def _is_silent(sb) -> bool:
    return bool(config.SILENT_BOOKS) and any(book_ok(l.bookmaker, config.SILENT_BOOKS) for l in sb.legs)


def _with_silent(find) -> list:
    """Surebety bez SILENT_BOOKS (idú do Telegramu) + navyše tie so SILENT_BOOKS (len história).
    Dva výpočty, aby "tichá" stávkovka s lepším kurzom nezakryla surebet medzi ostatnými."""
    if not config.SILENT_BOOKS:
        return find()
    return find(exclude=config.SILENT_BOOKS) + [x for x in find() if _is_silent(x)]


def _with_leg_prices(best):
    """Kópia surebetu, ktorej zápas nesie kurzy z nôh hlavného tipu (po overení v Chrome/Tipsporte sa kurz nohy
    zmenil, ale `best.event` má ešte pôvodný kurz z PulseScore). 10. 11. 2026: záloha ukazovala Bet365 1.8 pri tipe 1.66."""
    from dataclasses import replace
    from .arbitrage import leg_market
    from .models import Event
    ev = best.event
    changed = False
    mk = {m: {o: list(qs) for o, qs in d.items()} for m, d in ev.markets.items()}
    for l in best.legs:
        qs = mk.get(leg_market(best.market, l.outcome), {}).get(l.outcome)
        for i, q in enumerate(qs or []):
            if q.bookmaker == l.bookmaker and abs(q.price - l.price) > 1e-9:
                qs[i] = replace(q, price=l.price, updated=l.updated or q.updated)
                changed = True
    if not changed:
        return best
    e2 = replace(ev, markets={})
    for m, d in mk.items():
        for o, qs in d.items():
            for q in qs:
                e2.add_quote(m, o, q)
    return replace(best, event=e2)


def _extras_data(best, live: bool, budget: float) -> list:
    """Záložná kombinácia a lepší surebet mimo mojich stávkoviek (MY_BOOKS) – doplnok k správe, ako dáta [(nadpis, surebet)]."""
    out = []
    best = _with_leg_prices(best)
    age = (config.LIVE_MAX_AGE_SEC if live else config.MAX_ODDS_AGE_MIN * 60) or None
    my = config.MY_BOOKS or None
    try:
        if config.SHOW_BACKUP:
            alt = alternative(best, budget, age, config.STAKE_ROUND, my)
            if alt and config.SILENT_BOOKS and any(book_ok(l.bookmaker, config.SILENT_BOOKS) for l in alt.legs):
                alt = None                     # záloha so "silent" stávkovkou nejde do Telegramu
            if alt:
                ok = classify_opportunities([alt.event], confirmed_raw=[alt]).confirmed
                out.extend(("🔁 Záloha", sb) for sb in ok)
        if my:
            better = [x for x in classify_opportunities(
                [best.event], total_stake=budget, min_profit=best.profit_pct + 0.2,
                max_profit=config.MAX_PROFIT, max_age_sec=age, round_to=config.STAKE_ROUND).confirmed
                      if any(not book_ok(l.bookmaker, my) for l in x.legs)
                      and not (config.SILENT_BOOKS and any(book_ok(l.bookmaker, config.SILENT_BOOKS) for l in x.legs))]
            if better:
                out.append(("💡 Mimo tvojich stávkoviek", better[0]))
    except Exception:  # noqa: BLE001 – doplnok nesmie zastaviť odoslanie tipu
        log.exception("Záloha/porovnanie zlyhalo")
    return out


def _build_tip(best, group, live: bool, notes: str, notifier, tag: str = "", prefix: str = "", alts=None,
               tail: bool = True):
    """Zloží správu tipu. Vráti (text, parts): parts sú dáta na neskorší prepočet vkladov (tlačidlá v Telegrame).
    Ak chat má nastavenú vlastnú sumu, správa je rovno s ňou. Chyba kalkulačky nesmie zastaviť odoslanie tipu."""
    try:
        from . import telegram_calc as tc
        parts = tc.make_parts(best, group, notes=notes, alts=alts or [], tag=tag, prefix=prefix, tail=tail)
        amount = tc.chat_amount(notifier.chat_id) if getattr(notifier, "calc_button", False) else None
        return tc.render(parts, amount), parts
    except Exception as exc:  # noqa: BLE001
        log.error("Zloženie tipu cez kalkulačku zlyhalo (%s) – posielam pôvodný text", _error_category(exc))
    # Mimo except: prípadná chyba formátovania nesmie zdediť citlivý kontext kalkulačky.
    text = prefix + tag + format_message(best, config.CURRENCY, config.WARN_ABOVE) + notes
    text += "".join("\n\n" + format_alt(sb, t, config.CURRENCY) for t, sb in (alts or []))
    if len(group) > 1:
        text += format_others(group[1:4], config.CURRENCY)
    return text, None


def _has_private(sb) -> bool:
    return bool(config.PRIVATE_BOOKS) and any(book_ok(l.bookmaker, config.PRIVATE_BOOKS) for l in sb.legs)


_PRIV_SENT: dict = {}
_PRIV_NOTIFIERS: dict = {}
PRIV_FILE = Path("private_sent.json")     # čo už išlo súkromne – prežije reštart servera (inak by tipy prišli znova)
_PRIV_LOADED = [False]


def _priv_load() -> None:
    if _PRIV_LOADED[0]:
        return
    _PRIV_LOADED[0] = True
    try:
        data = json.loads(PRIV_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            _PRIV_SENT.update({k: v for k, v in data.items() if isinstance(v, dict) and "net" in v and "at" in v})
    except (OSError, ValueError):
        pass


def _priv_save() -> None:
    try:
        tmp = PRIV_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(_PRIV_SENT), encoding="utf-8")
        tmp.replace(PRIV_FILE)
    except OSError:
        log.exception("Zápis private_sent.json zlyhal")


def _private_send(group: list, live: bool) -> None:
    """Tipy so Stake idú LEN súkromne (ALERT_CHAT_IDS) – klienti Stake nemusia mať. Podmienky: kurz Stake z vlastného zberača
    nie starší ako STAKE_MAX_AGE_SEC a zisk aspoň STAKE_MIN_PROFIT (Stake beží v EUR, bez prepočtov). Chyba nesmie zastaviť sken."""
    try:
        if live or not config.ALERT_CHAT_IDS or not config.TELEGRAM_TOKEN:
            return
        _priv_load()
        now = time.time()
        cands = []
        for sb in group:
            if not _has_private(sb) or any(book_ok(l.bookmaker, config.PRIVATE_BOOKS) and not (
                    l.updated and now - l.updated <= config.STAKE_MAX_AGE_SEC) for l in sb.legs):
                continue
            net = sb.profit_pct
            if net >= config.STAKE_MIN_PROFIT and net <= config.MAX_PROFIT:
                cands.append((net, sb))
        if not cands:
            return
        net, best = max(cands, key=lambda x: x[0])
        key = best.key
        prev = _PRIV_SENT.get(key)
        if prev and net < prev["net"] + config.RESEND_DELTA and now - prev["at"] < 6 * 3600:
            return
        delivered = False
        notes = "\n\n🔒 <b>Súkromný tip (Stake)</b> – neposiela sa do skupiny."
        def allowed():
            age = min(config.MAX_ODDS_AGE_MIN * 60 or float("inf"), config.STAKE_MAX_AGE_SEC)
            return _publication_guard(age)(best)

        for cid in config.ALERT_CHAT_IDS:
            n = _PRIV_NOTIFIERS.get(cid)
            if n is None:
                n = _PRIV_NOTIFIERS[cid] = TelegramNotifier(config.TELEGRAM_TOKEN, cid)
            text, parts = _build_tip(best, [best], False, notes, n)
            res = send_checked(n, text, allowed)
            if res not in (False, None):
                delivered = True
                _calc_register(n, res, parts, best, False, False)
        if not delivered:
            return
        _PRIV_SENT[key] = {"net": net, "at": now}
        for k in [k for k, v in _PRIV_SENT.items() if now - v["at"] > 24 * 3600]:
            _PRIV_SENT.pop(k, None)
        _priv_save()
        log.info("Súkromný tip Stake: %s – %s %s zisk %.2f %%", best.event.home, best.event.away,
                 best.market, best.profit_pct)
    except Exception:  # noqa: BLE001
        log.exception("Súkromný tip Stake zlyhal")


def _all_crypto(sb) -> bool:
    return bool(config.CRYPTO_NAMES) and all(book_ok(l.bookmaker, config.CRYPTO_NAMES) for l in sb.legs)


_CRYPTO_NOTIFIER: list = []
_CRYPTO_OBS: list = []


def _crypto_notifier(fallback):
    if not _CRYPTO_NOTIFIER:
        tok = config.TELEGRAM_CRYPTO_TOKEN or config.TELEGRAM_TOKEN
        chat = config.TELEGRAM_CRYPTO_CHAT_ID or config.TELEGRAM_CHAT_ID
        _CRYPTO_NOTIFIER.append(TelegramNotifier(tok, chat) if tok and chat and (
            config.TELEGRAM_CRYPTO_TOKEN or config.TELEGRAM_CRYPTO_CHAT_ID) else fallback)
    return _CRYPTO_NOTIFIER[0]


def _crypto_scan(events: list, notifier, sent: dict, first_seen: dict, budget: float) -> int:
    """KRYPTO režim: surebety len medzi CRYPTO_BOOKS (Stake, BC.Game, Melbet, Thunderpick…), vlastný kanál 🪙.
    Filtre Bet365/Tipsport sa tu nepoužijú; vek kurzu stráži CRYPTO_MAX_AGE_MIN."""
    min_p = max(config.CRYPTO_MIN_PROFIT, config.SEND_MIN_PROFIT)
    try:                                        # backtest: všetky kombinácie krypto stávkoviek (nie len najlepšia)
        from .crypto_backtest import Observer, find_all
        if not _CRYPTO_OBS:
            _CRYPTO_OBS.append(Observer())
        _CRYPTO_OBS[0].update(find_all(events, config.CRYPTO_NAMES, min_p, config.MAX_PROFIT,
                                       config.CRYPTO_MAX_AGE_MIN * 60 or None))
    except Exception:  # noqa: BLE001 – zber nesmie zastaviť sken
        log.exception("Krypto backtest zlyhal")
    if not config.CRYPTO_SEND:
        return 0
    age = config.CRYPTO_MAX_AGE_MIN * 60 or None
    ops = classify_opportunities(events, total_stake=budget, min_profit=min_p,
                                 max_profit=config.MAX_PROFIT, max_age_sec=age,
                                 round_to=config.STAKE_ROUND, books=config.CRYPTO_NAMES)
    allowed = _publication_guard(age)
    found = list(filter(allowed, ops.confirmed))
    by_event: dict[str, list] = {}
    for sb in found:
        by_event.setdefault(sb.event.id, []).append(sb)
    out = _crypto_notifier(notifier)
    new = 0
    for group in by_event.values():
        group.sort(key=lambda x: x.profit_pct, reverse=True)
        best = group[0]
        ekey = f"crypto|{delivery_id(best)}"
        with _sent_lock:
            prev = sent.get(ekey)
        if prev is not None and best.profit_pct < prev.get("profit", 0) + config.RESEND_DELTA:
            continue
        if not allowed(best):
            continue
        group = [sb for sb in group if sb is best or allowed(sb)]
        text, tip_parts = _build_tip(best, group, False, "", out, tag="🪙 <b>KRYPTO</b>\n", tail=False)
        res = send_checked(out, text, lambda: allowed(*group))
        if res is False or res is None:
            log.error("Krypto tip sa NEodoslal: %s – %s", best.event.home, best.event.away)
            continue
        _calc_register(out, res, tip_parts, best)
        with _sent_lock:
            sent[ekey] = {"profit": best.profit_pct, "at": time.time(), "first_at": time.time(),
                          "start": best.event.start.timestamp(), "mid": None}
        new += 1
        TRACKER.add(best, False)
        try:
            with HISTORY_FILE.open("a", encoding="utf-8") as fh:
                rec = _sb_dict(best, first_seen.get(best.key) or time.time())
                rec.update(sent_at=time.time(), crypto=True,
                           others=[{"market": market_label(x.market), "profit": x.profit_pct} for x in group[1:]])
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            log.exception("Zápis histórie zlyhal")
    return new


def _hybrid_shadow_run(events, pair_sources, shadow_events, budget) -> None:
    """Porovná ostrý sken s hybridom spočítaným z rovnakých dát (nič sa neposiela)."""
    from . import hybrid_shadow

    def find(evs):
        return _with_silent(lambda **kw: find_surebets(
            evs, budget, config.MIN_PROFIT, config.MAX_PROFIT,
            max_age_sec=config.MAX_ODDS_AGE_MIN * 60 or None, round_to=config.STAKE_ROUND,
            books=config.MY_BOOKS or None, **kw))
    row = hybrid_shadow.run(events, pair_sources, shadow_events, find, priority=_closeness)
    if row and time.time() - _SHADOW_LOG[0] > 600:
        _SHADOW_LOG[0] = time.time()
        s = hybrid_shadow.summary(hours=1)
        log.info("Hybrid tieň (1 h): surebetov ostrý %s / hybrid %s v priemere, navyše %d, chýba %d; vek Fortuna %s -> %s s, DOXX %s -> %s s",
                 s["avg_prod"], s["avg_hybrid"], s["unique_only_hybrid"], s["unique_only_prod"],
                 s["age_med_prod"]["FortunaSK"], s["age_med_hybrid"]["FortunaSK"],
                 s["age_med_prod"]["DOXXbet"], s["age_med_hybrid"]["DOXXbet"])


_SHADOW_LOG = [0.0]


def _resend_decision(prev, profit, live, silent, now):
    """Čo s tipom, ktorý už (možno) odišiel: "new" = nová správa, "edit" = prepísať pôvodnú (malé zlepšenie),
    "drop" = prepísať pôvodnú na nižší zisk, "skip" = nič."""
    if prev is None:
        return "new"
    old, first = prev.get("profit", 0), prev.get("first_at", prev.get("at", 0))
    if profit < old + config.RESEND_DELTA:
        if (not live and not silent and config.RESEND_DROP_DELTA > 0 and prev.get("mid")
                and profit <= old - config.RESEND_DROP_DELTA and now - prev.get("at", 0) >= 30
                and now - first < config.DROP_EDIT_WINDOW_SEC):
            return "drop"
        return "skip"
    if prev.get("mid") and profit < old + config.RESEND_BIG and now - first < config.EDIT_WINDOW_SEC:
        return "edit"
    return "new"

def _store_cycle() -> dict:
    """Vrstva 0 do resolve() (WP2.B2): aktívne pair-overrides; cudzí zápis (panel/Telegram)
    sa zistí cez data_version a prečíta NOVÝ – verdikt platí od najbližšieho cyklu."""
    if MATCH_STORE is None:
        return {}
    try:
        if MATCH_STORE.changed_externally():
            MATCH_STORE.load()            # cudzí zásah: overrides aj cache linkov znova do pamäti
            log.info("Register: cudzí zápis (panel/Telegram) – verdikty sa aplikujú")
        return {k: o.get("verdict") for (scope, k), o in MATCH_STORE.active_overrides().items()
                if scope == "pair" and o.get("verdict")}
    except Exception:  # noqa: BLE001 – register nesmie zrútiť sken
        log.exception("Overrides sa nepodarilo prečítať – sken beží bez vrstvy 0")
        _store_warn()
        return {}


def _review_source(ev) -> dict:
    """Snapshot jedného zdroja hypotézy do dôkazov revízie (meno, súťaž, začiatok, ID)."""
    return {"book": (ev.id or "").split(":", 1)[0], "home": ev.home, "away": ev.away,
            "league": ev.league, "start": ev.start.isoformat() if getattr(ev, "start", None) else None,
            "live": bool(getattr(ev, "live", False)), "id": ev.id}


def _pair_ids(ida: str, idb: str) -> tuple:
    """Dve ID ('kniha:fixtures') -> 4-tica pre pair_decision: (knihaA, fixturesA, knihaB, fixturesB).
    ID sa delí na POSLEDNEJ dvojbode – fixtures môže obsahovať ':' (kniha nikdy nie)."""
    ab, _, af = str(ida).rpartition(":")
    bb, _, bf = str(idb).rpartition(":")
    return ab, af, bb, bf


def _store_record(resolution, events_reg: dict | None = None) -> dict:
    """Zápis rozhodnutí cyklu write-behind (jedna transakcia za cyklus, plán 8.5) a otvorenie
    revízií (plán 8.8): pár s neistou hypotézou alebo override_conflict; páry bez príležitosti
    sa len počítajú (diagnostika, do state.json). Vráti diagnostiku {'opened','counted_only'}."""
    diag = {"opened": 0, "counted_only": 0}
    if MATCH_STORE is None or not resolution:
        return diag
    events_reg = events_reg or {}
    try:
        batch = [{"pair": _pair_ids(str(d.get("a")), str(d.get("b"))), "outcome": "ambiguous",
                  "reasons": list(d.get("reasons") or []), "evidence": dict(d.get("evidence") or {})}
                 for d in resolution.decisions or []]
        batch += [{"pair": _pair_ids(*sorted(g.members or [])), "outcome": "ambiguous",
                   "reasons": list(g.reasons or []),
                   "evidence": dict(getattr(g, "evidence", None) or {})}
                  for g in resolution.provisional or [] if len(g.members or []) == 2]
        if batch:
            MATCH_STORE.record_decisions(batch)
    except Exception:  # noqa: BLE001
        log.exception("Zápis rozhodnutí registra zlyhal")
        _store_warn()
        return diag
    seen: set[str] = set()
    for g in resolution.provisional or []:
        if len(g.members or []) != 2:
            continue
        key = "|".join(sorted(g.members))
        seen.add(key)
        evid = dict(getattr(g, "evidence", None) or {})
        for m in g.members:
            ev = events_reg.get(m)
            if ev is not None:
                evid.setdefault("sources", {})[m] = _review_source(ev)
        diag["opened" if _open_review(key, list(g.reasons or []), evid) else "counted_only"] += 1
    for d in resolution.decisions or []:
        if not isinstance(d, dict):
            continue
        key = "|".join(sorted((str(d.get("a")), str(d.get("b")))))
        if key in seen:
            continue
        reasons = [r for r in (d.get("reasons") or []) if r]
        if "override_conflict" in reasons:
            seen.add(key)
            evid = dict(d.get("evidence") or {})
            for m in key.split("|"):
                ev = events_reg.get(m)
                if ev is not None:
                    evid.setdefault("sources", {})[m] = _review_source(ev)
            diag["opened" if _open_review(key, reasons or ["ambiguous_event"], evid) else "counted_only"] += 1
        else:
            diag["counted_only"] += 1      # 8.8: páry bez príležitosti sa len počítajú
    return diag


def _store_expire(events_reg: dict, live: bool) -> None:
    """Expirácia revízií (plán 8.8): prematch expiruje, keď zápas začal;
    LIVE, keď člen z feedu zmizol (zápas skončil)."""
    if MATCH_STORE is None:
        return
    try:
        MATCH_STORE.expire_stale_reviews(list(events_reg.values()), live)
    except Exception:  # noqa: BLE001
        log.exception("Expirácia revízií zlyhala")


def _open_review(key: str, reasons: list[str], evidence: dict | None = None) -> bool:
    """False = revízia nie je v registri (chýba, beží bez súboru alebo zápis zlyhal)."""
    if MATCH_STORE is None or not key or "|" not in key:
        return False
    try:
        MATCH_STORE.open_review(key, reasons=list(reasons or ["ambiguous_event"]),
                                evidence=evidence or {}, opp={}, resolver="scanner")
        return not MATCH_STORE.health["stateless"]
    except Exception:  # noqa: BLE001 – revízia nesmie zhodiť sken
        log.exception("Otvorenie revízie %s zlyhalo", key)
        return False


def _match_invalid_counts(decisions, events) -> dict:
    """Počty odmietavých rozhodnutí párovania (D2 diagnostika): `distinct` sa ráta len,
    keď aspoň jeden z jeho zápasov v tomto skene ostáva (inak ide o odpad po filtroch).
    `ambiguous` je hypotéza tohto skenu – jej členovia nie sú v potvrdených zápasoch,
    preto sa počíta vždy a nesie svoj konkrétny dôvod (nielen „ambiguous_event“)."""
    ids = {getattr(e, "id", None) for e in events}
    out: dict[str, int] = {}
    for d in decisions or []:
        if not isinstance(d, dict):
            continue
        if d.get("outcome") == "distinct":
            if not ({str(d.get("a")), str(d.get("b"))} & ids):
                continue
            key = (d.get("reasons") or ["distinct"])[0] or "distinct"
            out[key] = out.get(key, 0) + 1
        elif d.get("outcome") == "ambiguous":
            key = (d.get("reasons") or ["ambiguous_event"])[0] or "ambiguous_event"
            out[key] = out.get(key, 0) + 1
    return out


def _prov_groups_live(groups, events) -> list:
    """LIVE: hypotéza prežije ochrany, až keď ich prežije KAŽDÝ člen (nie len jeden, #12) a jej
    kurzy sú filtrované rovnako ako v potvrdenom skene (_live_filter: vek, skóre, Tipsport CZ);
    zápas, ktorý už začal (prematch strih), v LIVE hypotéze nerozhoduje."""
    kept = {e.id: e for e in events}
    out = []
    for g in groups or []:
        members = getattr(g, "members", None) or []
        if not members or not all(m in kept for m in members):
            continue                     # #12: vyhodený člen = celá hypotéza mimo (jeho kurz by bol nepravý)
        src = [_PROV_EVENTS.get(m) for m in members]
        rebuilt = g if all(kept[m] is s for m, s in zip(members, src)) else _prov_group_rebuild(g, [kept[m] for m in members])
        if rebuilt is not None:
            out.append(rebuilt)
    return out


def _prov_group_rebuild(g, member_events: list) -> object:
    """Kópia hypotézy postavená ZNOVU z filtrovaných členov (#12): kurzy odfiltrované stávkovky
    sa do výpočtu nedostanú z neprefiltrovanej kópie."""
    from .matcher import _copy
    from .markets import side_free
    from .models import ProvisionalGroup
    ev = _copy(member_events[0])
    ev.members, ev.canonical_id = list(g.members), None
    if getattr(g, "orientation_free", False):
        ev.markets = {m: outs for m, outs in ev.markets.items() if side_free(m)}
    for e2 in member_events[1:]:
        for market, outs in e2.markets.items():
            if getattr(g, "orientation_free", False) and not side_free(market):
                continue
            for o, qs in outs.items():
                for q in qs:
                    ev.add_quote(market, o, q)
    if not ev.markets:
        return None
    return ProvisionalGroup(event=ev, reasons=list(g.reasons), members=list(g.members),
                            evidence=dict(getattr(g, "evidence", None) or {}),
                            orientation_free=bool(getattr(g, "orientation_free", False)))


def _prov_key(sb) -> str:
    """Kľúč neistého tipu (D2, plán 8.6): členovia hypotézy + trh + nohy – nikdy sa nesmie
    zhodovať s kľúčom potvrdeného tipu (confirmed nikdy nezahradí provisional a naopak)."""
    if sb.event.identity_proof is not None:
        return "prov|" + sb.key
    g = getattr(sb, "prov_group", None)
    members = "+".join(sorted(getattr(g, "members", None) or [sb.event.id])) if g is not None else sb.event.id
    parts = "|".join(f"{l.outcome}@{l.bookmaker}" for l in sb.legs)
    return f"prov|{'live|' if sb.event.live else ''}{members}|{sb.market}|{parts}"

def _timer_key(sb) -> str:
    """#5: oneskorenie LIVE potvrdenia kľúčované PRÍLEŽITOSTI (zápas+trh+nohy), nielen zápasu –
    nová čiara na starom zápase čaká svojich LIVE_CONFIRM_SEC; triedy majú oddelený priestor."""
    if sb.event.identity_proof is not None:
        return ("prov|" if sb.klass != "confirmed" else "c|") + sb.key
    ev = sb.event
    base = getattr(ev, "canonical_id", None) or f"{ev.sport}|{ev.home}|{ev.away}|{ev.start.isoformat()}"
    legs = "|".join(f"{l.outcome}@{l.bookmaker}" for l in sb.legs)
    pre = "prov|" if getattr(sb, "klass", "confirmed") != "confirmed" else "c|"
    return f"{pre}{base}|{sb.market}|{legs}"

def _is_private_chat(cid) -> bool:
    """#8: existujúce pravidlo súkromných chatov (telegram_calc.is_private): kladné ID = súkromný,
    záporné = skupina/kanál – neisté tipy do spoločných chatov nepatria (O-2)."""
    try:
        from .telegram_calc import is_private
        return bool(is_private(cid))
    except Exception:  # noqa: BLE001 – telegram_calc nemusí byť použiteľný
        try:
            return int(str(cid).strip()) > 0
        except (TypeError, ValueError):
            return False


def _prov_chat_ids() -> list:
    """#8: len SÚKROMNÉ chaty operátorov; platená skupina/kanál zo zoznamu vypadne."""
    return [cid for cid in config.ALERT_CHAT_IDS if _is_private_chat(cid)]


def _prov_notifier(cid):
    n = _PROV_NOTIFIERS.get(cid)
    if n is None:
        n = _PROV_NOTIFIERS[cid] = TelegramNotifier(config.TELEGRAM_TOKEN, cid)
    return n


def load_prov_sent() -> dict:
    try:
        return json.loads(PROV_SENT_FILE.read_text(encoding="utf-8")) or {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


_PROV_SENT: dict[str, dict] = {}
_PROV_NOTIFIERS: dict = {}
_PROV_EVENTS: dict[str, object] = {}   # member id -> zdrojový Event hypotézy (na zobrazenie oboch zápasov)
_PROV_LOADED = False


def _prov_send(provisional: list, first_seen: dict, live: bool) -> int:
    """Neisté tipy (D2): len SÚKROMNÉ chaty operátorov (ALERT_CHAT_IDS, #8), nikdy platená skupina
    (O-2). Vlastná história (surebets_provisional.jsonl) a vlastný dedup (provisional_sent.json);
    jedna správa na skupinu+trh, ďalšie zmeny sú úpravy – zvlášť v každom chate (#8). Bez
    overovania kurzov (žiadny rozpočet INGEST_VERIFY_* / _verify_*). #7: samotné doručenie a jeho
    retrí bežia na ohraničenej fronte na pozadí – potvrdené tipy na neistých nikdy nečakajú."""
    global _PROV_LOADED
    if not _PROV_LOADED:
        _PROV_SENT.update(load_prov_sent())
        _PROV_LOADED = True
    if not provisional:
        return 0
    now = time.time()
    min_send = max(config.LIVE_MIN_PROFIT if live else config.MIN_PROFIT, config.SEND_MIN_PROFIT)
    chats = _prov_chat_ids()
    changed = 0
    for sb in provisional:
        if sb.profit_pct < min_send:
            continue
        max_age = (config.LIVE_MAX_AGE_SEC if live else config.MAX_ODDS_AGE_MIN * 60) or None
        if not _publication_guard(max_age)(sb):
            continue
        key = _prov_key(sb)
        # #5: LIVE oneskorenie kľúčované PRÍLEŽITOSTI (zápas+trh+nohy), nielen zápasu – nová čiara
        # na starom zápase čaká svojich LIVE_CONFIRM_SEC; kľúč sa zasieťuje aj pred odoslaním.
        tkey = _timer_key(sb)
        first_seen.setdefault(tkey, now)
        if live and now - first_seen[tkey] < config.LIVE_CONFIRM_SEC:
            continue
        prev = _PROV_SENT.get(key) or {}
        first = prev.get("first_at") or now
        mids = {c: m for c, m in (prev.get("mids") or {}).items() if c in chats and m}
        if mids and sb.profit_pct < prev.get("profit", 0) + config.RESEND_DELTA:
            continue                    # flood control: zmena pod RESEND_DELTA sa neposiela
        text = format_provisional(sb, config.CURRENCY)
        if not (config.TELEGRAM_TOKEN and chats):
            if mids:
                _PROV_SENT.pop(key, None)      # chaty sa zmenili – záznam by odkazoval do nikde
            continue                     # kamene pre operátora nie sú nastavené – nič neposielať
        job = ("send" if not mids else "edit", key, mids or {c: None for c in chats}, text,
               sb.profit_pct, first, (now + 3 * 3600) if live else sb.event.start.timestamp(), sb, max_age)
        if not _prov_enqueue(job):
            continue                    # fronta odmietla (plná) – neposlané sa neoznačí ako poslané
        changed += 1
    return changed


def _prov_reconcile(provisional: list, live: bool) -> None:
    """Zaniknutý neistý tip zatvor. Historický záznam nie je dôkaz povýšenia."""
    if not _PROV_LOADED:
        return
    now = time.time()
    active = {_prov_key(sb) for sb in provisional or []}
    chats = _prov_chat_ids()
    for key, rec in list(_PROV_SENT.items()):
        if not isinstance(rec, dict) or rec.get("closed") or key in active:
            continue
        if rec.get("live", key.startswith("prov|live|")) != live:
            continue
        mids = {c: m for c, m in (rec.get("mids") or {}).items() if m}
        if not mids:
            _PROV_SENT.pop(key, None)      # bez ID správ niet čo zatvárať
            continue
        note = (f"🏁 <i>Neistý tip už neplatí ({datetime.now().strftime('%H:%M')}) – historický záznam, "
                "nestávkuj podľa neho.</i>\n\n")
        if not (config.TELEGRAM_TOKEN and chats):
            _PROV_SENT.pop(key, None)
            continue
        body = note + (rec.get("text") or "")
        if not rec.get("text"):
            # bez uloženého textu by úprava vymazala správu – nemažeme, len zatvoríme záznam
            log.warning("Záver neistého tipu %s bez pôvodného textu – správa ostáva bez zmeny", key)
        else:
            job = ("edit", "close|" + key, mids, body, rec.get("profit", 0), rec.get("first_at"), rec.get("start"))
            _prov_enqueue(job)               # #7: žiadne volanie Telegramu na vlákne skenu
        rec["closed"], rec["closed_at"] = True, now
        rec["closing"] = "gone"
    save_prov_sent(_PROV_SENT)

_PROV_DELIVERY = None


def _prov_enqueue(job) -> bool:
    """#7: práca doručenia ide na ohraničenú frontu pozadného vlákna; sken nikdy nespí na
    Telegram retrí. Vráti False, keď je fronta plná (staršie nedoručené práce zahodíme)."""
    import queue
    global _PROV_DELIVERY
    if _PROV_DELIVERY is None:
        q = queue.Queue()
        _PROV_DELIVERY = q
        threading.Thread(target=_prov_delivery_worker, args=(q,), daemon=True, name="prov-delivery").start()
    dropped = 0
    while _PROV_DELIVERY.qsize() >= config.PROV_QUEUE_MAX:
        _PROV_DELIVERY.get_nowait()
        dropped += 1
    if dropped:
        log.warning("Fronta neistých tipov plná – zahodených %d najstarších", dropped)
    _PROV_DELIVERY.put(job)
    return True


def _prov_delivery_worker(q):
    while True:
        *job, = q.get()
        kind, key, m, text, profit, first, start = job[:7]
        sb, max_age = job[7:] if len(job) == 9 else (None, None)

        def allowed():
            return key.startswith("close|") or (sb is not None and _publication_guard(max_age)(sb))
        try:
            closing = key.startswith("close|")
            mids = dict(m) if kind == "edit" else {}
            delivered = False
            for cid, mid in m.items():
                if not allowed():
                    break
                result = _prov_deliver_chat(cid, text, mid, allowed)
                if mid:
                    delivered |= result is not False and result is not None
                    if result is False:
                        mids.pop(cid, None)
                elif isinstance(result, int) and not isinstance(result, bool):
                    mids[cid] = result
                    delivered = True
            if delivered and not closing:
                with _sent_lock:
                    _PROV_SENT[key] = {"profit": profit, "at": time.time(), "first_at": first,
                                       "start": start, "live": sb.event.live, "mids": mids, "text": text}
                    save_prov_sent(_PROV_SENT)
                with PROV_HISTORY_FILE.open("a", encoding="utf-8") as fh:
                    rec = _sb_dict(sb, first)
                    rec.update(sent_at=time.time(), reason_codes=list(sb.reasons))
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception as exc:  # noqa: BLE001 – doručenie nesmie zhodiť nič
            log.error("Doručenie neistého tipu vo fronte zlyhalo (%s)", _error_category(exc))


def _prov_deliver_chat(cid, text, mid, allowed):
    """Pošli alebo uprav správu v jednom súkromnom chate."""
    n = _prov_notifier(cid)
    try:
        return send_checked(n, text, allowed, mid)
    except Exception as exc:  # noqa: BLE001 – doručenie nesmie zhodiť sken
        log.error("Doručenie neistého tipu v chate zlyhalo (%s)", _error_category(exc))
        return False


def _prov_rows(sb) -> list:
    """Oba zápasy hypotézy tak, ako ich vidia zdroje (správa operátorovi + panel, plán 8.7)."""
    g = getattr(sb, "prov_group", None)
    if g is None:
        return []
    rows = []
    for m in getattr(g, "members", None) or []:
        book, _, _fid = str(m).partition(":")
        ev2 = _PROV_EVENTS.get(str(m))
        rows.append({"book": book or str(m), "event": ev2} if ev2 is not None else {"book": book or str(m)})
    return rows


def save_prov_sent(prov_sent: dict) -> None:
    now = time.time()
    keep = {k: v for k, v in prov_sent.items() if isinstance(v, dict) and v.get("start", now) > now - 3 * 3600}
    prov_sent.clear()
    prov_sent.update(keep)
    try:
        _write_json_atomic(PROV_SENT_FILE, prov_sent)
    except OSError:
        log.exception("Zápis provisional_sent.json zlyhal")


def _prov_sources(sb) -> list[dict]:
    """Oba zápasy neistej hypotézy vedľa seba (panel): meno, súťaž, začiatok, ID zdroja."""
    out = []
    for m in sorted(set(getattr(getattr(sb, "prov_group", None), "members", None) or [sb.event.id])):
        ev2 = _PROV_EVENTS.get(str(m))
        out.append({"id": m,
                    "home": ev2.home if ev2 is not None else None,
                    "away": ev2.away if ev2 is not None else None,
                    "league": ev2.league if ev2 is not None else None,
                    "start": ev2.start.isoformat() if ev2 is not None else None,
                    "live": bool(ev2.live) if ev2 is not None else None})
    return out


def _close_stale_sent(sent: dict, notifier, live: bool, active_keys: set | None = None) -> None:
    """L2 (plán 8.6): odoslaný tip, ktorého príležitosť v tomto skene už neplatí (zisk preč, noha
    zmizla, zápas začal/foot), sa JEDENKRÁT upraví záverečnou poznámkou – nikdy sa nemaže potichu.
    active_keys = kľúče tipov, ktoré v tomto skene stále platí. Poistka `closed` bráni opakovaniu;
    neúspešná úprava sa zaloguje a viac sa neskúša. #3: fáza a cieľ sú súčasť záznamu – LIVE sken
    nikdy nezatvára prematch správu; identické záznamy pod aliasmi (old_key aj nový kľúč) sa
    rátajú raz – aliasy sa zhltnú NAJPRV a úprava ide do pôvodnej destinácie."""
    now = time.time()
    with _sent_lock:
        # #3: old_key alias ukazuje na TEN ISTÝ záznam – kľúče aliasu zhltneme pred testom aktivity,
        # aby jeden tip (jeden mid) nekončil dvakrát; prov záznamy tu nemajú čo hľadať.
        aliases: dict[int, list[str]] = {}
        recs: dict[int, dict] = {}
        for k, v in list(sent.items()):
            if not isinstance(v, dict) or k.startswith("prov|"):
                continue
            recs.setdefault(id(v), v)
            aliases.setdefault(id(v), []).append(k)
    dest = getattr(notifier, "chat_id", None) or "console"
    done: set = set()
    for rec in recs.values():
        mid = rec.get("mid")
        if rec.get("closed") or not mid or mid in done:
            continue
        if bool(rec.get("live")) != bool(live):
            continue                     # #3: LIVE sken zatvára len LIVE správy, prematch len prematch
        if rec.get("dest") not in (None, dest):
            continue                     # #3/#14: úprava ide len do pôvodnej destinácie správy
        if active_keys is not None and any(k in active_keys for k in aliases.get(id(rec), ())):
            continue                   # príležitosť v tomto skene stále existuje (podľa akéhokoľvek aliasu)
        if now - rec.get("at", 0) > (3 * 3600 if live else 6 * 3600):
            continue                     # staré správy nechaj na pokoji (LIVE 3 h, prematch 6 h)
        # Telegram edit nahradí CELÝ text – pôvodný tip musí ostať, poznámka sa pripojí za neho
        body = rec.get("text")
        if not body or not hasattr(notifier, "edit"):
            continue                     # bez pôvodného textu (starý záznam) nezatváraj – nemaž tip
        note = (f"🏁 <i>TIP UŽ NEPLATÍ ({datetime.now().strftime('%H:%M')}) – historický záznam, "
                "nestávkuj podľa neho.</i>\n\n")
        with _sent_lock:
            if rec.get("closed"):
                continue
            rec["closed"], rec["closed_at"] = True, now
        if notifier.edit(mid, note + body) is False:
            log.warning("Záverečná úprava tipu %s sa nepodarila – viac to neskúšam", mid)
        done.add(mid)                    # #3: jedna záverečná úprava na jedno ID správy (aj po JSON round-trip)


def scan_once(providers, notifier, sent: dict[str, dict],
              first_seen: dict[str, float] | None = None, live: bool = False, feed=None) -> int:
    budget = config.TOTAL_STAKE if live else total_stake()
    if not scan_admissible():
        log.warning("Sken odložený: predchádzajúca dávka histórie ešte nie je trvalo uložená.")
        return 0
    started = time.time()
    first_seen = first_seen if first_seen is not None else {}
    store_diag: dict = {}
    native_bet365 = _ingest_owned("Bet365")
    sources = feed.fetch_all() if feed else fetch_all(providers)
    if _QUIESCE.is_set():
        return 0   # skoré prebudenie počas FIRST_SCAN_WAIT: žiadny čiastočný/prázdny sken
    t_fetch = time.time()
    from . import identity_recorder
    identity_recorder.capture(sources, "live" if live else "prematch")   # WP0.7: už stiahnuté dáta, žiadny request
    if config._OFF:                              # vypnuté športy (napr. hokej) aj z ostatných zdrojov
        sources = [[e for e in src if e.sport.replace("-", "") not in config._OFF] for src in sources]
    shadow_events = None
    if not live and config.HYBRID_SHADOW and not config.HYBRID_ENABLED:
        from .hybrid_shadow import split as _shadow_split
        sources, shadow_events = _shadow_split(sources)   # tieňové zdroje (PS Fortuna/DOXX) ostrý sken nevidí
    if not live and config.MAX_HOURS_AHEAD:      # vzdialené zápasy (Bet365 ligy) vyhodiť ešte pred párovaním
        lim = datetime.now(timezone.utc) + timedelta(hours=config.MAX_HOURS_AHEAD)
        pair_sources = [[e for e in src if e.start <= lim] for src in sources]
    else:
        pair_sources = sources
    b365_lists = False
    if not live and not native_bet365 and feed is not None and config.BET365_CHROME_HYBRID and config.BET365_CHROME_LISTS \
            and "extension" in config.PROVIDERS and "soccer" not in config._OFF:
        try:                                     # Bet365 1/X/2 zo zoznamov v Chrome – ďalší zdroj do párovania
            from .bet365_chrome import list_events
            pair_sources = pair_sources + [list_events()]
            b365_lists = True
        except Exception:  # noqa: BLE001
            log.exception("Bet365 zoznamy z Chrome zlyhali")
    if not live:
        from . import scan_capture
        scan_capture.capture(pair_sources, time.time(), budget=budget)   # len po jednorazovej lokálnej žiadosti operátora
    _PROV_EVENTS.clear()
    for src in pair_sources:
        for e in src:
            _PROV_EVENTS[e.id] = e           # zdrojové zápasy – na zobrazenie oboch strán neistej hypotézy
    if MATCH_STORE:
        _safe(_store_expire, _PROV_EVENTS, live)
    ov = _store_cycle()
    evidence = evidence_snapshot()
    resolution = _resolve(pair_sources, live, ov, evidence)
    age = (config.LIVE_MAX_AGE_SEC if live else config.MAX_ODDS_AGE_MIN * 60) or None
    refresh_proofs = {}
    outcomes = {}
    publishable = _publication_guard(age, refresh_proofs)
    events, prov_groups = resolution.confirmed, resolution.provisional
    _tipsport_prefer_web(events)
    market_events = None
    if not live and config.MARKET_DEFS:          # regionálne trhy: vlastný sken; ich stávkovky nejdú do hlavného
        from . import regional
        market_events = events
        events = regional.strip_market_only(events)
    if b365_lists or (not live and (config.HYBRID_ENABLED or
                                    (config.BET365_CHROME_HYBRID and not native_bet365))):
        for ev in events:
            ev.detach_markets()
    if b365_lists:
        from .bet365_chrome import prefer_lists
        prefer_lists(events)                     # v 1/X/2 ostane jeden zdroj Bet365 (čerstvé PS, inak novší)
    if not live and config.HYBRID_ENABLED:
        from .hybrid import apply
        _safe(lambda: apply(events, priority=_closeness))   # čerstvý Tipsport najprv pre zápasy blízko surebetu; chyba nezastaví sken
    t_merge = time.time()
    if not live and "extension" in config.PROVIDERS:
        try:
            _ext_wanted(events)
        except Exception:  # noqa: BLE001
            log.exception("wanted zlyhalo")
    if not live:
        # zápas už začal, ale zdroj ho ešte má v prematch (staré dáta) -> kurzy neplatia
        now_dt = datetime.now(timezone.utc)
        horizon = now_dt + timedelta(hours=config.MAX_HOURS_AHEAD) if config.MAX_HOURS_AHEAD else None
        events = [e for e in events if e.start > now_dt and (horizon is None or e.start <= horizon)]
    if shadow_events is not None:
        try:
            _hybrid_shadow_run(events, pair_sources, shadow_events, budget)
        except Exception:  # noqa: BLE001 – tieň nesmie zhodiť ostrý sken
            log.exception("Hybrid tieň zlyhal")
    invalid_counts: dict[str, int] = {}
    engine = _arb_engine(live)

    def classify(pair_events, groups, count=False, **kw):
        """Klasifikácia (D2, plán 8.3) s dnešným rozdelením tichých stávkoviek (_with_silent):
        dve behy – bez SILENT_BOOKS (do Telegramu) + plný (z neho len varianty so silent stávkovkou).
        count=True len pri prvom (hlavnom) behu skenu – prepočty počas overovania (compute) nesmú
        počítadlá INVALID sčítať viackrát."""
        ops = classify_opportunities(pair_events, groups, budget, engine=engine, **kw)
        if config.SILENT_BOOKS:
            # quiet beh si prepočítava sám: confirmed_raw z find_split je BEZ exclude (WP4.3)
            kw.pop("confirmed_raw", None)
            # Z druhého PREMATCH behu čítame len confirmed. Samotné hľadanie vždy znova overí vek.
            quiet = classify_opportunities(pair_events, groups if live else None, budget,
                                           exclude=config.SILENT_BOOKS, engine=engine, count_stale=live, **kw)
            # Opportunities je (zmrazená) dataclass – nový objekt cez replace, žiadne priradenie atribútu
            ops = replace(ops, confirmed=quiet.confirmed + [x for x in ops.confirmed if _is_silent(x)])
        if count:
            ops.invalid.update(_match_invalid_counts(resolution.decisions, pair_events))
            for reason, n in ops.invalid.items():
                invalid_counts[reason] = invalid_counts.get(reason, 0) + n
        return ops

    if live:
        _diag_publish(events, live=True)    # WP4.2: _research beží v diag vlákne; sem patria aj kandidáti, ktorých ochrany zahodia
        _safe(_track, events, True)
        events = _live_filter(events)
        live_groups = _prov_groups_live(prov_groups, events)
        ops = classify(events, live_groups, count=True, min_profit=config.LIVE_MIN_PROFIT,
                       max_profit=config.LIVE_MAX_PROFIT,
                       max_age_sec=config.LIVE_MAX_AGE_SEC or None, round_to=config.STAKE_ROUND,
                       books=config.MY_BOOKS or None)
        detected(live, ops.confirmed, ops.provisional)
        surebets = ops.confirmed
        store_diag = _store_record(resolution, _PROV_EVENTS)   # WP2.B2: revízie + write-behind (PRED odoslaním – prvé tlačidlá)
        ops.provisional[:] = [sb for sb in ops.provisional if publishable(sb)]
        _prov_send(ops.provisional, first_seen, True)
    else:
        if feed is not None:
            try:                               # čerstvé detaily zápasov Bet365 (overenie / predstih)
                _b365_overlay(events)
                _b365_near_update(events)
            except Exception:  # noqa: BLE001
                log.exception("Bet365 overlay zlyhal")
        if feed is not None and config.TIPSPORT_WEB_VERIFY and "extension" in config.PROVIDERS and not config.HYBRID_ENABLED:
            try:
                _tipsport_overlay(events)      # čerstvé kurzy Tipsportu z tipsport.sk (ak ich rozšírenie stiahlo)
            except Exception:  # noqa: BLE001
                log.exception("Tipsport overlay zlyhal")

        if config.BET365_CHROME_HYBRID and not native_bet365:
            from .bet365_chrome import apply as apply_bet365_chrome
            apply_bet365_chrome(events)

        # WP4.3: jeden priechod hľadania pre hlavné aj takmer-surebety (BET365_VERIFY_NEAR);
        # klasifikácia preberá hotový main, near ide len na overenie Bet365
        found_main, near = find_split(events, budget, config.MIN_PROFIT,
                                      config.BET365_VERIFY_NEAR, config.MAX_PROFIT,
                                      config.MAX_ODDS_AGE_MIN * 60 or None, config.STAKE_ROUND,
                                      config.MY_BOOKS or None, engine=engine)
        ops = classify(events, prov_groups, count=True, min_profit=config.MIN_PROFIT,
                       max_profit=config.MAX_PROFIT,
                       max_age_sec=config.MAX_ODDS_AGE_MIN * 60 or None, round_to=config.STAKE_ROUND,
                       books=config.MY_BOOKS or None, confirmed_raw=found_main)
        detected(live, ops.confirmed, ops.provisional)

        def compute(**kw):
            return classify(events, prov_groups, min_profit=config.MIN_PROFIT, max_profit=config.MAX_PROFIT,
                            max_age_sec=config.MAX_ODDS_AGE_MIN * 60 or None, round_to=config.STAKE_ROUND,
                            books=config.MY_BOOKS or None, **kw).confirmed
        surebets = ops.confirmed
        if feed is not None:                   # bežiaci scanner (nie --once/demo): over kurzy Bet365
            # aj "takmer surebety" (z find_split): starý kurz Bet365 môže skrývať surebet
            # near z find_split je celý starý beh (aj ≥ MIN): do overovania ide ako kedysi len < MIN
            surebets = _verify_bet365(events, surebets + [x for x in near if x.profit_pct < config.MIN_PROFIT],
                                      lambda: compute()) if near else surebets
            if surebets:                       # posledná kontrola: čerstvý kurz Tipsportu (a ďalších) pre zápas
                surebets = _verify_books(surebets, lambda: compute())
            if config.TIPSPORT_WEB_VERIFY and "extension" in config.PROVIDERS:
                try:                           # takmer surebety s Tipsportom: dotiahnuť čerstvý kurz z tipsport.sk
                    if not config.HYBRID_ENABLED:
                        _tipsport_near(near)
                except Exception:  # noqa: BLE001
                    log.exception("Tipsport near zlyhal")
        if surebets:                           # stávkovky z BOOKMAKERS (aj pri --once): čerstvý stav priamo z adaptéra
            surebets = _verify_ingest(surebets, lambda: compute(), refresh_proofs, outcomes)
        _safe(_track, events, False)                  # po overení Bet365 = najčerstvejšie kurzy
        store_diag = _store_record(resolution, _PROV_EVENTS)   # WP2.B2: revízie + write-behind (PRED odoslaním – prvé tlačidlá)
        ops.provisional[:] = [sb for sb in ops.provisional if publishable(sb)]
        _prov_send(ops.provisional, first_seen, False)
    if engine is not None:
        engine.sweep()                         # zápasy, ktoré tento sken nepoužil, z pamäte von
    surebets = [sb for sb in surebets if publishable(sb)]
    decided(live, surebets, ops.provisional, outcomes=(outcomes if not live else None))

    # Na jeden zápas jedna správa: najlepší surebet + zoznam ďalších čiar
    by_event: dict[str, list] = {}
    for sb in surebets:
        if not live and _all_crypto(sb):
            continue                           # čisto krypto surebet patrí do 🪙 kanála (_crypto_scan)
        by_event.setdefault(sb.event.id, []).append(sb)

    # SILENT_BOOKS (napr. Pinnacle, Orbit): surebety s nimi sa do Telegramu neposielajú, len sa zapíšu
    # do histórie a sledujú (ako dlho platili) – na vyhodnotenie predtým, než ich pustíme ľuďom
    groups = []
    for g in by_event.values():
        loud = [x for x in g if not _is_silent(x)]
        quiet = [x for x in g if _is_silent(x)]
        if loud:
            groups.append((loud, False))
        if quiet:
            groups.append((quiet, True))

    new = 0
    active_ekeys: set = set()      # L2: kľúče tipov, ktoré v tomto skene stále platia
    for group, silent in groups:
        group = [x for x in group if x.profit_pct >= (config.LIVE_MIN_PROFIT if live else config.MIN_PROFIT)]
        if not silent:                     # do Telegramu len od SEND_MIN_PROFIT (3 %) – prematch aj LIVE; tiché od MIN_PROFIT
            group = [x for x in group if x.profit_pct >= max(config.SEND_MIN_PROFIT, config.MIN_PROFIT)]
        if not group:                      # poistka: nikdy neposlať tip so ziskom pod minimom (9. 11. -1,33 %)
            continue
        group.sort(key=lambda x: x.profit_pct, reverse=True)
        best = group[0]
        if silent and config.PRIVATE_BOOKS:
            _private_send(group, live)         # 13. 11.: Stake len súkromne (vlastná deduplikácia)
        ekey = ("silent|" if silent else "") + ("live|" if live else "") + delivery_id(best)
        # Staré (neoverené) kľúče nesmú oživiť alebo aktualizovať pôvodný tip.
        active_ekeys.add(ekey)
        with _sent_lock:
            prev = sent.get(ekey)
        # Už odoslaný tip: znova len pri zlepšení o RESEND_DELTA (malé -> úprava správy, veľké RESEND_BIG -> nová správa);
        # 10. 11. 2026 (používateľ): keď tip stále platí, ale zisk klesol -> prepísať pôvodnú správu na nový zisk a vklady.
        what = _resend_decision(prev, best.profit_pct, live, silent, time.time())
        if what == "skip":
            continue
        drop_edit, edit_mid = what == "drop", (prev["mid"] if what in ("drop", "edit") else None)
        # LIVE: poslať až keď surebet vydrží aspoň LIVE_CONFIRM_SEC (2 skeny) – nie kurz, čo len zablikal
        if live and time.time() - first_seen.get(_timer_key(best), time.time()) < config.LIVE_CONFIRM_SEC:
            continue
        # PREMATCH: kurz stávkovky z BOOKMAKERS starší ako INGEST_MAX_SEND_AGE_SEC neposielať – overí ho ďalší sken
        if not live and config.INGEST_MAX_SEND_AGE_SEC and config.BOOKMAKERS and any(
                _ingest_owned(l.bookmaker) and (not l.updated or time.time() - l.updated > config.INGEST_MAX_SEND_AGE_SEC)
                for l in best.legs):
            if not silent:
                _blocked("starý kurz adaptéra", best)
            continue
        # PREMATCH: kurz Bet365 starší ako BET365_MAX_SEND_AGE_MIN neposielať – počkať na overenie čerstvým
        # detailom v ďalšom skene (overuje sa max. pár zápasov za sken, tento sa dostane na rad)
        fair_ok = not live and feed is not None and bool(_safe(_b365_at_fair, best))
        b365_note = ""
        if not live and not native_bet365 and feed is not None and config.BET365_VERIFY and config.BET365_MAX_SEND_AGE_MIN and any(
                l.bookmaker == "Bet365" and l.updated and time.time() - l.updated > (
                    config.BET365_FAIR_OK_MAX_AGE_MIN if fair_ok else config.BET365_MAX_SEND_AGE_MIN) * 60
                for l in best.legs):
            if not silent:
                _blocked("starý Bet365", best)
            if not silent and _HIGH_SKIP.get("age|" + best.key, 0) < time.time() - 300:
                _HIGH_SKIP["age|" + best.key, 0] = time.time()
                age_min = max(time.time() - l.updated for l in best.legs if l.bookmaker == "Bet365" and l.updated)
                log.info("Starý Bet365: %s – %s %s %.2f %% neodoslaný (kurz %.0f min)",
                         best.event.home, best.event.away, age_min)
            continue
        # Bet365 kurz, ktorý nevieme overiť čerstvým detailom (volejbal, chýba vek kurzu) býva z výpisu líg
        # 20–40 min starý – 8. 11. volejbal Himeji: v tipe 1.7273, na Bet365 už 1.44. Taký tip neposielať.
        if not live and not native_bet365 and not silent and feed is not None and config.BET365_VERIFY and not fair_ok and any(
                l.bookmaker == "Bet365" and (l.updated is None or best.event.sport not in ("soccer", "tennis"))
                for l in best.legs):
            if config.BET365_SEND_UNVERIFIED:
                # 9. 11. 14:33 (používateľ): „kľudne nech posiela aj neoverené, overím si ich sám“ – ide s ⚠️
                b365_note = ("\n⚠️ <b>Bet365 kurz neoverený</b> – nie je s čím porovnať (bez Pinnacle/Betfair/Stake, "
                             "chýba čas kurzu). Pred stávkou over kurz na Bet365.")
            else:
                _blocked("neoverený Bet365", best)
                if _HIGH_SKIP.get("unv|" + best.key, 0) < time.time() - 300:
                    _HIGH_SKIP["unv|" + best.key] = time.time()
                    log.info("Neoverený Bet365 (%s): %s – %s %.2f %% neodoslaný",
                             best.event.sport, best.event.home, best.event.away, best.profit_pct)
                continue
        # Bet365 nad férovým kurzom trhu (Pinnacle/Betfair) = takmer isto starý kurz, ktorý Bet365 už zmenil
        if not live and not native_bet365 and not silent and feed is not None:
            off_info = _safe(_b365_off_market_info, best)
            off = off_info[1] if off_info else None
            if off_info and off_info[0] == "warn":
                b365_note += (f"\n⚠️ <b>Bet365 nad trhom:</b> {off}. Kurz môže byť starý – pred stávkou ho over na Bet365.")
                off = None
            if off:
                _blocked("starý zápas Bet365" if off.startswith("iný kurz") else "Bet365 mimo trhu", best)
                if _HIGH_SKIP.get("off|" + best.key, 0) < time.time() - 300:
                    _HIGH_SKIP["off|" + best.key] = time.time()
                    log.info("Bet365 mimo trhu: %s – %s %s %.2f %% neodoslaný (%s)",
                             best.event.home, best.event.away, best.market, best.profit_pct, off)
                continue
        verify_note = ""
        b365_web = ""
        pre_profit = best.profit_pct
        if not live and not native_bet365 and not silent and feed is not None and config.BET365_WEB_VERIFY and config.BET365_CHROME_HYBRID \
                and "extension" in config.PROVIDERS and any(l.bookmaker == "Bet365" for l in best.legs):
            st, best, b365_web = _bet365_web_check(best)
            if st in ("wait", "reject"):
                if st == "reject":
                    _blocked("Bet365 kurz už neplatí (Chrome)", best)
                continue           # čaká sa na stránku Bet365 (ďalší sken) / tip už neplatí
            if st == "ok":
                b365_note = ""     # kurz je zo stránky – varovania o neoverenom/starom kurze už neplatia
        if not live and not silent and feed is not None and config.TIPSPORT_WEB_VERIFY \
                and "extension" in config.PROVIDERS and (not config.HYBRID_ENABLED or any(
                    l.bookmaker == "TipsportCZ" and (not l.updated or time.time() - l.updated > config.HYBRID_PS_MAX_AGE_SEC)
                    for l in best.legs)):
            st, best, verify_note = _tipsport_web_check(best)
            if st != "ok":
                if st == "reject":
                    _blocked("Tipsport kurz už neplatí", best)
                continue           # čaká sa na čerstvý kurz z tipsport.sk (ďalší sken) / tip už neplatí
        # Podozrivo vysoký zisk (nad WARN_ABOVE) býva zamrznutý kurz jednej stávkovky (7. 11. salvadorská liga:
        # Tipsport 2.38 -> 2.91, Bet365 X2 stále 2.1, 5 min starý) – poslať len keď sú všetky kurzy čerstvé
        # 10. 11. 2026: overenie na stránke (Bet365 v Chrome, tipsport.sk) mení kurz aj zisk. Rozhodnutie „už odoslané?“
        # hore sa robilo so ziskom PRED overením (starý kurz PulseScore, napr. 6,2 %), do pamäte sa ale ukladá zisk
        # PO overení (3,5 %) -> každý sken to vyzeralo ako zlepšenie a ten istý tip šiel znova. Rozhodnúť ešte raz
        # so skutočným ziskom.
        if prev is not None and best.profit_pct != pre_profit:
            what = _resend_decision(prev, best.profit_pct, live, silent, time.time())
            if what == "skip":
                continue                   # skutočný zisk sa oproti odoslanému nezmenil – nič neposielať
            drop_edit, edit_mid = what == "drop", (prev["mid"] if what in ("drop", "edit") else None)
        if not live and not silent and config.HIGH_PROFIT_MAX_AGE_SEC and best.profit_pct > config.WARN_ABOVE:
            stale = [l.bookmaker for l in best.legs
                     if l.updated and time.time() - l.updated > config.HIGH_PROFIT_MAX_AGE_SEC]
            if stale:
                _blocked("vysoký zisk + starý kurz", best)
                if _HIGH_SKIP.get(best.key, 0) < time.time() - 300:
                    _HIGH_SKIP[best.key] = time.time()
                    log.info("Vysoký zisk %.1f %% %s – %s neodoslaný: starý kurz %s",
                             best.profit_pct, best.event.home, best.event.away, ", ".join(stale))
                continue
        notes = verify_note + b365_note + b365_web
        alts = _extras_data(best, live, budget)
        if not publishable(best):
            active_ekeys.discard(ekey)
            continue
        group = [best] + [sb for sb in group[1:] if publishable(sb)]
        alts = [(title, sb) for title, sb in alts if publishable(sb)]
        header = ""
        if not silent and edit_mid and hasattr(notifier, "edit"):
            header = (f"🔻 <i>zisk klesol {datetime.now().strftime('%H:%M')} – kurz sa zmenil (predtým {prev['profit']:.2f} %), "
                      f"vklady sú prepočítané</i>\n" if drop_edit else
                      f"🔄 <i>aktualizované {datetime.now().strftime('%H:%M')} (predtým {prev['profit']:.2f} %)</i>\n")
        text, tip_parts = _build_tip(best, group, live, notes, notifier, prefix=header, alts=alts)
        def allowed():
            return publishable(*group, *(sb for _, sb in alts))

        if silent:
            res = allowed()            # len história a sledovanie, bez Telegramu
        elif edit_mid and hasattr(notifier, "edit"):
            res = send_checked(notifier, text, allowed, edit_mid) and edit_mid
            if not res and drop_edit:
                continue                   # pokles sa novou správou neposiela
            if not res:                    # pôvodná správa zmazaná / nedá sa upraviť -> poslať novú
                log.warning("Úprava správy %s zlyhala – posielam novú", edit_mid)
                edit_mid = None
                res = send_checked(notifier, text, allowed)
        else:
            res = send_checked(notifier, text, allowed)
        ok = res is not False and res is not None
        if not ok:
            if not allowed():
                active_ekeys.discard(ekey)
            log.error("Notifikácia sa NEodoslala: %s – %s", best.event.home, best.event.away)
            continue               # nezapísať ako odoslané – skúsi sa znova v ďalšom skene
        _calc_register(notifier, res, tip_parts, best, live, silent)
        with _sent_lock:
            sent[ekey] = {"profit": best.profit_pct, "at": time.time(),
                          "first_at": prev.get("first_at", prev.get("at")) if (edit_mid and prev) else time.time(),
                          "start": (time.time() + 3 * 3600) if live else best.event.start.timestamp(),
                          "mid": res if isinstance(res, int) and not isinstance(res, bool) else None,
                          "text": text,
                          "live": bool(live),                 # #3: fáza+cieľ patria do záznamu,
                          "dest": getattr(notifier, "chat_id", None) or "console"}
            # Historické záznamy zostávajú v súbore, ale nededia novú identitu.
        new += 1
        if not silent:
            _BLOCK["tg"] = _BLOCK.get("tg", 0) + 1     # do Telegramu naozaj (bez tichých)
        TRACKER.add(best, live)                # rovnaký tip 2× = sleduje sa ten prvý
        try:
            with HISTORY_FILE.open("a", encoding="utf-8") as fh:
                rec = _sb_dict(best, first_seen.get(best.key) or time.time())
                rec["sent_at"] = time.time()
                rec["others"] = [{"market": market_label(x.market), "profit": x.profit_pct} for x in group[1:]]
                if silent:
                    rec["silent"] = True
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            log.exception("Zápis histórie zlyhal")
    # Zatvor príležitosti, ktoré už bránou publikovania neprejdú.
    try:
        _prov_reconcile(ops.provisional, live)
    except Exception:  # noqa: BLE001 – zosúlaženie nesmie zhodiť sken
        log.exception("Zosúlaženie neistých tipov zlyhalo")
    # L2: odoslaný tip, ktorého príležitosť skončila (zisk preč / noha zmizla / zápas začal) –
    # jedna záverečná úprava pôvodnej správy; poistka `closed` zabraňuje opakovaniu.
    try:
        _close_stale_sent(sent, notifier, live, active_ekeys)
    except Exception:  # noqa: BLE001 – zatváranie nesmie zhodiť sken
        log.exception("Zatváranie odoslaných tipov zlyhalo")
    if not live and config.CRYPTO_BOOKS:
        try:
            new += _crypto_scan(events, notifier, sent, first_seen, budget)
        except Exception:  # noqa: BLE001 – krypto doplnok nesmie zastaviť hlavný sken
            log.exception("Krypto sken zlyhal")
    if market_events is not None:
        try:
            from . import regional
            new += regional.scan(market_events, notifier, sent, _sent_lock, publication_guard=_publication_guard, budget=budget)
        except Exception:  # noqa: BLE001 – trhy nesmú zastaviť hlavný sken
            log.exception("Sken regionálnych trhov zlyhal")
    log.info("%sZápasov: %d, surebetov: %d, nových správ: %d", "LIVE " if live else "",
             len(events), len(surebets), new)
    if not live:
        _block_report(new)
    if time.time() - started > 30:
        log.warning("%sPomalý sken %.0f s: čakanie na dáta %.0f s, párovanie %.0f s, výpočet+overenie+odoslanie %.0f s",
                    "LIVE " if live else "", time.time() - started, t_fetch - started, t_merge - t_fetch,
                    time.time() - t_merge)
    if new:
        with _sent_lock:
            save_sent(sent)

    now = time.time()
    surebets = [sb for sb in surebets if publishable(sb)]
    ops.provisional[:] = [sb for sb in ops.provisional if publishable(sb)]
    current = {sb.key for sb in surebets}
    # #5: časovače LIVE potvrdenia sa SEJÚ a UCHOVÁVAJÚ pre aktívne príležitosti oboch tried
    # (prov aj confirmed) – kľúčované príležitosti (zápas+trh+nohy), nielen zápasu.
    timer_keys = {_timer_key(sb) for sb in surebets} | {_timer_key(sb) for sb in (ops.provisional or [])}
    for k in [k for k in first_seen if k not in current and k not in timer_keys]:
        del first_seen[k]  # zmiznuté príležitosti zabudni (pamäť), aktívne časovače ostaňú
    for sb in surebets:
        first_seen.setdefault(sb.key, now)
        first_seen.setdefault(_timer_key(sb), now)          # #5: aj confirmed časovač príležitosti
    for sb in ops.provisional or []:
        first_seen.setdefault(_timer_key(sb), now)          # #5: prov časovač sa drží, kým je príležitosť aktívna
    if not live and feed is not None:          # 11. 11.: denný prehľad do verejného uvítacieho kanála
        try:
            from . import info_channel
            info_channel.maybe_daily()
        except Exception:  # noqa: BLE001
            log.exception("Denný prehľad do uvítacieho kanála zlyhal")
    if not live:                               # upozornenie, keď zberač nepošle dáta / stávkovka blokuje
        try:
            from . import alerts
            alerts.check(notifier, config.ALERT_STALE_MIN, now)
        except Exception:  # noqa: BLE001
            log.exception("Upozornenia zberačov zlyhali")
    if not live and config.SEEN_LOG:           # trvalý záznam všetkých nájdených surebetov (aj neodoslaných) – /api/seen
        try:
            global _SEEN
            if _SEEN is None:
                from .seen import Observer as _SeenObserver
                _SEEN = _SeenObserver()
            _SEEN.update([_sb_dict(sb, first_seen.get(sb.key)) for sb in surebets[:300]], now)
        except Exception:  # noqa: BLE001 – záznam nesmie zhodiť sken
            log.exception("Záznam surebetov zlyhal")
    try:
        _state_write(LIVE_STATE_FILE if live else STATE_FILE, {
            "updated": now, "scan_seconds": round(now - started, 1),
            "timing": {"fetch": round(t_fetch - started, 1), "merge": round(t_merge - t_fetch, 1),
                       "rest": round(now - t_merge, 1)},
            "incremental": {
                "arbitrage": {k: getattr(engine, k) for k in (
                    "hits", "misses", "unit_hits", "unit_misses", "find_calls", "undated_calls",
                    "check_every", "checks", "mismatches", "failures", "evictions")} if engine else None,
                "match": {k: getattr(_MATCH_MEMO[0], k) for k in (
                    "hits", "misses", "calls", "check_every", "checks", "fallbacks", "mismatches", "evictions")}
                if not live and config.MATCH_INCREMENTAL and _MATCH_MEMO else None,
            },
            "events": len(events), "surebets_count": len(surebets), "new_messages": new,
            "identity_registry_revision": evidence.revision,
            "identity_decisions": resolution.decisions[:200],
            "hybrid": _safe(hybrid_stats) if not live else {"enabled": False},
            "bet365_chrome": _safe(bet365_chrome_stats) if not live else {"enabled": False},
            "sources": [{"name": getattr(p, "name", type(p).__name__), "events": len(src)}
                        for p, src in zip(providers, sources)],
            "surebets": [dict(_sb_dict(sb, first_seen.get(sb.key)), b365_fair=_safe(_b365_fair_info, sb))
                         for sb in surebets[:200]],
            # D2: neisté príležitosti (vlastná sekcia panelu) + počty INVALID podľa dôvodu (diagnostika)
            "provisional": [dict(_sb_dict(sb), sources=_prov_sources(sb)) for sb in (ops.provisional or [])[:100]],
            "invalid_counts": invalid_counts,
            "match_store": (_safe(MATCH_STORE.status) if MATCH_STORE else {"enabled": False}),
            "store_diag": store_diag,
            "ambiguous_counts": {k: v for k, v in invalid_counts.items() if k.startswith("ambiguous")},
            "settings": {"min_profit": config.LIVE_MIN_PROFIT if live else config.MIN_PROFIT,
                         "max_profit": None,          # bez stropu (inf nie je platné JSON)
                         "total_stake": budget, "currency": config.CURRENCY,
                         "live_max_age": config.LIVE_MAX_AGE_SEC},
            # pre kontrolu v paneli: čo scanner naozaj používa a aké čerstvé má kurzy jednotlivých stávkoviek
            "effective": {"silent_books": config.SILENT_BOOKS, "my_books": config.MY_BOOKS,
                          "max_hours_ahead": config.MAX_HOURS_AHEAD, "stake_round": config.STAKE_ROUND,
                          "pulsescore_books": config.PULSESCORE_BOOKS, "tipsport_sports": config.PULSESCORE_SPORTS,
                          "pulsescore_interval": config.PULSESCORE_INTERVAL_SEC,
                          "books_interval": config.PULSESCORE_BOOKS_INTERVAL_SEC},
            "books": _safe(_book_stats, events),   # čerstvo zo skenu (panel + alerty); zvyšné diagnostiky pripája _diag_tick (WP4.2)
        })
    except OSError:
        log.exception("Zápis stavu zlyhal")
    if not live:
        _diag_publish(events, pair_sources, continuous=feed is not None)
    return new


def main():
    ap = argparse.ArgumentParser()
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--demo", action="store_true", help="ukážkové dáta, bez API")
    ap.add_argument("--once", action="store_true", help="jedno skenovanie a koniec")
    ap.add_argument("--profile-scan", action="store_true", help="CPU profil jedného skenu (iba --demo --once)")
    mode.add_argument("--live-once", action="store_true", help="jeden LIVE sken a koniec")
    args = ap.parse_args()
    if args.profile_scan and not (args.demo and args.once):
        ap.error("--profile-scan vyžaduje --demo --once")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    demo_dir = None
    if args.demo:
        from tempfile import TemporaryDirectory
        from .providers.demo import configure_registry

        demo_dir = TemporaryDirectory(prefix="surebet-demo-registry-")
        config.MATCH_STORE_FILE = configure_registry(demo_dir.name)
    notifier = ConsoleNotifier() if args.demo else build_notifier()
    store_open()   # WP2.B2: register podľa MATCH_STORE (health do state.json)
    if not (args.demo or args.once or args.live_once):
        try:
            from . import telegram_calc
            telegram_calc.start()
        except Exception:  # noqa: BLE001
            log.exception("Telegram kalkulačka vkladov sa nespustila")
    if args.live_once:
        scan_once(build_live_providers(once=True), notifier, load_sent(), live=True)
        _diag_tick()   # jednorazový beh: diagnostiky hneď (v trvalom režime bežia na vlastnom vlákne)
        store_close()
        return
    providers = build_providers(args.demo, once=args.once)
    sent = {} if args.demo else load_sent()
    log.info("Načítaných %d už odoslaných zápasov (neposielajú sa znova)", len(sent))
    first_seen: dict[str, float] = {}

    live = [] if (args.demo or args.once) else build_live_providers()
    if live:
        live_thread = threading.Thread(target=live_loop, args=(live, build_notifier(live=True), sent), daemon=True,
                                       name="live")
        live_thread.start()
        globals()["_LIVE_THREAD"] = live_thread
    if config.DIAG_INTERVAL_SEC:
        threading.Thread(target=diag_loop, daemon=True, name="diag").start()  # WP4.2: diagnostiky mimo skenovacieho vlákna
    if config.INGEST_SERVE and config.BOOKMAKERS and not (args.demo or args.once):
        from .ingestion import runtime, wire     # ladenie (`python -m surebet.ingestion explain`) a ďalší čitatelia
        wire.serve(runtime.STORE, config.INGEST_HOST, config.INGEST_PORT, config.INGEST_REMOTE_TOKEN,
                   boost=runtime.boost_local)
    if config.INGEST_REQUIRE_REMOTE and not (args.demo or args.once or args.live_once):
        try:
            from .ingestion import reader_memory, runtime as _rt

            def _rm_stores():
                return [_rt.STORE]

            _rm_path = reader_memory.default_output_path("scanner")
            if _rm_path is not None:
                _rm_reporter = reader_memory.Reporter(
                    _rm_stores, vector_caches_fn=reader_memory.scanner_vector_caches,
                    path=_rm_path)
                _rm_reporter.start()
        except Exception:
            log.exception("reader-memory telemetria sa nespustila")
    global _FEED
    feed = None if args.once else BackgroundFeed(providers)
    _FEED = feed
    if os.environ.get("SUREBET_CONTROL_SOCKET") and not (args.once or args.live_once):
        import atexit as _atexit
        from .scanner_control import ControlServer
        _atexit.register(ControlServer(os.environ["SUREBET_CONTROL_SOCKET"], _quiesce_and_drain).start().close)
    if config.GC_FULL_SEC:
        gc.set_threshold(*gc.get_threshold()[:2], 1_000_000)   # gen2 automaticky prakticky nikdy, ručne nižšie
        if config.INGEST_REQUIRE_REMOTE and gc.get_threshold()[0] == 700:
            # Krátkodobé objekty dekodéra nechaj zaniknúť pred prechodom mladej generácie.
            gc.set_threshold(500_000, *gc.get_threshold()[1:])
    last_gc = time.monotonic()
    while not _QUIESCE.is_set():
        started = time.time()
        try:
            # Na Pythone 3.13 cProfile spomaľuje aj súbežné čítanie dávok v iných vláknach.
            if args.profile_scan:
                import cProfile
                import io
                import pstats
                log.info("Profilujem jednorazový demo sken (cProfile)")
                with cProfile.Profile() as pr:
                    scan_once(providers, notifier, sent, first_seen, feed=feed)
                buf = io.StringIO()
                pstats.Stats(pr, stream=buf).sort_stats("cumulative").print_stats(45)
                profile = Path("scan_profile.txt")
                tmp = profile.with_suffix(".tmp")
                tmp.write_text(buf.getvalue(), encoding="utf-8")
                tmp.replace(profile)
                log.info("Profil skenu uložený do %s", profile)
            else:
                scan_once(providers, notifier, sent, first_seen, feed=feed)
        except Exception:
            log.exception("Skenovanie zlyhalo")
        if args.once:
            break
        elapsed = time.time() - started
        (log.warning if elapsed > 60 else log.debug)("Sken trval %.1f s", elapsed)
        if _QUIESCE.is_set():
            break
        if config.GC_FULL_SEC and time.monotonic() - last_gc >= config.GC_FULL_SEC:
            t0 = time.perf_counter()
            found = gc.collect()
            last_gc = time.monotonic()
            log.info("Úplný GC: %d nedosiahnuteľných objektov, %.2f s", found, time.perf_counter() - t0)
        _LOOP_WAKE.wait(max(0.0, 3 - elapsed))           # najviac 1 sken za 3 s (cbbf015 pacing, bez +1 s); quiesce preruší
        if _QUIESCE.is_set():
            break
        feed.wait(max(0, config.INTERVAL_SEC - (time.time() - started)))   # nové dáta = sken hneď
    if _QUIESCE.is_set():
        _PREMATCH_QUIESCED.set()   # LEN normálne dokončenie slučky; prerušený sken (SIGINT) sem nikdy nepríde
        _PARK.wait()   # živý PID: normálne zastavenie príde až SIGINT/SIGTERM (atexit close)
    if args.once:
        _diag_tick()   # jednorazový beh: diagnostiky hneď (trvalý režim: vlastné vlákno, WP4.2)
    store_close()   # jednorazový beh: register sa korektne zavrie (flush WAL)
    if demo_dir is not None:
        demo_dir.cleanup()


if __name__ == "__main__":
    main()
