"""Spustenie scannera.

    python -m surebet.main --demo --once     # ukážka bez API kľúča
    python -m surebet.main --once            # jedno skenovanie s The Odds API
    python -m surebet.main                   # beží dookola každých INTERVAL_SEC
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config
from .hybrid import stats as hybrid_stats
from .bet365_chrome import stats as bet365_chrome_stats, tennis_comps as _bc_tennis_comps
from .arbitrage import alternative, book_ok, find_surebets
from .matcher import merge_sources
from .notifier import ConsoleNotifier, TelegramNotifier, format_alt, format_message, format_others, market_label
from .tracker import TipTracker

log = logging.getLogger("surebet")
STATE_FILE = Path("state.json")            # posledný sken – číta ho webový panel
LIVE_STATE_FILE = Path("live_state.json")  # posledný live sken
HISTORY_FILE = Path("surebets_history.jsonl")  # každý odoslaný surebet (1 riadok = 1 JSON)
SENT_FILE = Path("sent.json")              # čo už bolo odoslané – prežije reštart
TRACKER = TipTracker()                     # ako dlho odoslané tipy ešte platia (tips_tracking.jsonl)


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
    return {
        "key": sb.key, "profit": sb.profit_pct, "sport": ev.sport, "league": ev.league,
        "live": ev.live, "score": ev.score, "clock": ev.clock,
        "home": ev.home, "away": ev.away, "start": ev.start.isoformat(),
        "market": market_label(sb.market), "total_stake": sb.total_stake,
        "legs": [{"bookmaker": l.bookmaker, "outcome": l.outcome, "price": l.price,
                  "stake": l.stake, "link": l.link, "updated": l.updated, "slip": l.slip} for l in sb.legs],
        "first_seen": first_seen,
    }


def _write_json_atomic(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def build_providers(demo: bool, once: bool = False):
    if demo:
        from .providers.demo import DemoSourceA, DemoSourceB
        return [DemoSourceA(), DemoSourceB()]
    from .ingestion import registry, runtime
    owned = registry.replaced(config.BOOKMAKERS)   # staršie zdroje stávkovky, ktorú dodáva adaptér z BOOKMAKERS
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
    if "tipsport" in config.PROVIDERS:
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
            if f"ext:{book}" in owned:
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
    if ps_on and ("pulsescore" in config.PROVIDERS or config.HYBRID_ENABLED or config.HYBRID_SHADOW):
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
            if f"pulsescore:{book}" in owned:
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
    owned = registry.replaced(config.BOOKMAKERS)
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
            books = [b for b in config.LIVE_BOOKS if f"pulsescore:{b}" not in owned]
            if len(books) != len(config.LIVE_BOOKS):
                log.info("LIVE_BOOKS: %s preskočené – stávkovku dodáva adaptér z BOOKMAKERS",
                         ", ".join(b for b in config.LIVE_BOOKS if b not in books))
            providers.append(TipsportLiveWS(config.PULSESCORE_KEY, config.LIVE_SPORTS))
            if "pulsescore:bet365" not in owned:
                providers.append(Bet365LiveWS(config.PULSESCORE_KEY, config.LIVE_SPORTS))
            providers += [BookLiveWS(config.PULSESCORE_KEY, b, config.LIVE_SPORTS) for b in books]
        except ImportError:
            log.warning("Chýba balík websocket-client – LIVE ide cez pomalšie REST API")
            from .providers.live import Bet365Live, TipsportLive
            providers.append(TipsportLive(config.PULSESCORE_KEY, config.LIVE_SPORTS))
            if "pulsescore:bet365" not in owned:
                providers.append(Bet365Live(config.PULSESCORE_KEY, config.LIVE_SPORTS))
    # posledné: pri zlúčení má prednosť skóre z ostatných zdrojov (adaptér ho nemusí mať pre každý šport)
    providers += runtime.providers(config.BOOKMAKERS, live=True, sports=config.LIVE_SPORTS,
                                   ready_timeout=config.INGEST_LIVE_ONCE_SEC if once else 0)
    return providers


def live_loop(providers, notifier, sent) -> None:
    first_seen: dict[str, float] = {}
    log.info("LIVE scanner spustený (každých %d s): %s", config.LIVE_INTERVAL_SEC, ", ".join(config.LIVE_SPORTS))
    while True:
        started = time.time()
        try:
            scan_once(providers, notifier, sent, first_seen, live=True)
        except Exception:
            log.exception("LIVE skenovanie zlyhalo")
        time.sleep(max(1, config.LIVE_INTERVAL_SEC - (time.time() - started)))


def _calc_register(notifier, res, parts, best, live: bool = False, silent: bool = False) -> None:
    """Zapamätá tip pre tlačidlá kalkulačky (prepočet na sumu chatu). Chyba nesmie zhodiť odosielanie."""
    if silent or parts is None or not getattr(notifier, "calc_button", False):
        return
    try:
        from . import telegram_calc
        telegram_calc.register(notifier.chat_id, res, parts, getattr(notifier, "bot", ""),
                               None if live else best.event.start.timestamp())
    except Exception:  # noqa: BLE001
        log.exception("Registrácia tipu pre kalkulačku zlyhala")


def build_notifier(live: bool = False):
    if live and config.TELEGRAM_LIVE_TOKEN:
        log.info("LIVE surebety idú samostatnému Telegram botovi")
        return TelegramNotifier(config.TELEGRAM_LIVE_TOKEN, config.TELEGRAM_LIVE_CHAT_ID or config.TELEGRAM_CHAT_ID)
    if config.TELEGRAM_TOKEN and config.TELEGRAM_CHAT_ID:
        return TelegramNotifier(config.TELEGRAM_TOKEN, config.TELEGRAM_CHAT_ID)
    log.info("Telegram nie je nastavený – výpis do konzoly.")
    return ConsoleNotifier()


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
            except Exception:
                log.exception("Zdroj %s zlyhal", getattr(providers[i], "name", i))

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
        self.changed = threading.Event()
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
            self.changed.set()

    def _run(self, g, indices):
        while True:
            started = time.time()
            for i in indices:
                try:
                    self._publish(i, self.providers[i].fetch())
                except Exception:
                    log.exception("Zdroj %s zlyhal", getattr(self.providers[i], "name", i))
            self._done[g].set()
            # Throttled si interval stráži sám; ostatné zdroje max. raz za INTERVAL_SEC
            throttled = all(type(self.providers[i]).__name__ == "Throttled" for i in indices)
            time.sleep(2 if throttled else max(5, config.INTERVAL_SEC - (time.time() - started)))

    def fetch_all(self) -> list:
        # prvý sken po štarte počká, kým každý zdroj raz dobehne – najviac FIRST_SCAN_WAIT s; pomalé
        # zdroje (Bet365 detail ~67 líg = niekoľko minút) sa doplnia v ďalších skenoch priebežne
        own = [g for g in self._done if str(g).startswith("ext-")]
        for g, ev in self._done.items():
            # keď bežia vlastné zberače (ext-…), na ostatné zdroje sa čaká len krátko – doplnia sa v ďalších skenoch
            limit = FIRST_SCAN_WAIT_OTHER if own and g not in own else FIRST_SCAN_WAIT
            ev.wait(timeout=max(0, self._born + limit - time.time()))
        self.changed.clear()
        return list(self.results)

    def wait(self, timeout: float) -> None:
        """Počká na nové dáta (najviac timeout sekúnd)."""
        self.changed.wait(timeout)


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
    is_tracked = lambda sb: f"{sb.event.sport}|{sb.event.home}|{sb.event.away}" in tracked  # noqa: E731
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
                    _FEED.changed.set()        # čerstvý kurz -> sken hneď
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
                    _FEED.changed.set()        # nový čerstvý kurz -> sken hneď
    for i in range(n):
        threading.Thread(target=work, daemon=True, name=f"b365-verify-{i}").start()


_ps_verifier = None


def _replace_quotes(ev, fresh, bookmaker: str) -> None:
    """Vymení kurzy jednej stávkovky v zlúčenom zápase za čerstvé (fresh=None = stávkovka už nič neponúka)."""
    from .matcher import _copy, _swap_sides, similarity
    for outs in ev.markets.values():
        for o in list(outs):
            outs[o] = [q for q in outs[o] if q.bookmaker != bookmaker]
    if fresh is None:
        return
    fresh = _copy(fresh)
    if similarity(fresh.home, ev.away) > similarity(fresh.home, ev.home):
        _swap_sides(fresh)
    for market, outs in fresh.markets.items():
        for o, qs in outs.items():
            for q in qs:
                ev.add_quote(market, o, q)


def _ingest_owned(bookmaker: str) -> bool:
    from .ingestion import runtime
    return runtime.find(bookmaker) is not None


def _verify_ingest(surebets: list, recompute) -> list:
    """Prematch, stávkovky z BOOKMAKERS: vzdialené zápasy adaptér obnovuje zriedka. Zápasy so surebetom na chvíľu
    uprednostní (boost). Pred odoslaním surebetu s kurzom starším ako INGEST_VERIFY_AGE_SEC si adaptér zápas znovu
    overí u stávkovky (refresh), jej kurzy sa vymenia a surebety sa prepočítajú. Max. INGEST_VERIFY_MAX zápasov za sken."""
    from .ingestion import runtime
    if not surebets or not config.BOOKMAKERS:
        return surebets
    now = time.time()
    boost: dict[str, set] = {}
    todo, seen = [], set()
    for sb in sorted(surebets, key=lambda x: -x.profit_pct):
        for leg in sb.legs:
            runner = runtime.find(leg.bookmaker)
            fid = runner and next((q.ref for outs in sb.event.markets.values() for qs in outs.values() for q in qs
                                   if q.bookmaker == leg.bookmaker and q.ref), None)
            if not fid:
                continue
            boost.setdefault(leg.bookmaker, set()).add(fid)
            if (sb.event.id, leg.bookmaker) in seen or len(todo) >= config.INGEST_VERIFY_MAX \
                    or not config.INGEST_VERIFY_AGE_SEC \
                    or (leg.updated and now - leg.updated < config.INGEST_VERIFY_AGE_SEC):
                continue
            seen.add((sb.event.id, leg.bookmaker))
            todo.append((sb.event, leg.bookmaker, fid, runner))
    for book, ids in boost.items():
        runtime.find(book).adapter.boost(ids)
    changed = 0
    for ev, book, fid, runner in todo:
        ok, fresh = runner.refreshed(fid)
        if ok:                      # neúspešné overenie: kurzy ostanú staré a odoslanie zablokuje vek
            _replace_quotes(ev, fresh, book)
            changed += 1
    if todo:
        log.info("Overenie adaptérov: %d/%d zápasov s čerstvými trhmi", changed, len(todo))
    # prepočet aj po neúspešných pokusoch: overovanie trvá a kurz medzitým mohol prekročiť svoju platnosť
    return recompute() if todo else surebets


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
    """Diagnostika: koľko kurzov má každá stávkovka v každom druhu trhu a športe (napr. icehockey rt_totals)."""
    from .markets import split_prefix
    out: dict = {}
    for ev in events:
        for key, outs in ev.markets.items():
            pre, base = split_prefix(key)
            fam = pre + base.split("_")[0]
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
    from .matcher import similarity
    if time.time() - _NEAR["at"] < 300:
        return _NEAR["rows"]
    _NEAR["at"] = time.time()
    lim = datetime.now(timezone.utc) + timedelta(hours=24)
    by: dict = {}
    for ev in events:
        if ev.start <= lim and not ev.live:
            books = frozenset(q.bookmaker for outs in ev.markets.values() for qs in outs.values() for q in qs)
            by.setdefault(ev.sport, []).append((ev, books))
    rows = []
    for sport, lst in by.items():
        win = 8 * 3600 if sport == "tennis" else 3 * 3600
        lst.sort(key=lambda x: x[0].start)
        for i, (a, ba) in enumerate(lst):
            for b, bb in lst[i + 1:]:
                dt = (b.start - a.start).total_seconds()
                if dt > win:
                    break
                if ba & bb:
                    continue
                s1, s2 = similarity(a.home, b.home), similarity(a.away, b.away)
                t1, t2 = similarity(a.home, b.away), similarity(a.away, b.home)
                if s1 + s2 < t1 + t2:
                    s1, s2 = t1, t2
                if max(s1, s2) >= 0.8 and min(s1, s2) >= 0.3 or (s1 + s2) / 2 >= 0.6:
                    rows.append({"sport": sport, "score": round((s1 + s2) / 2, 2), "dt_min": round(dt / 60),
                                 "a": f"{a.home} – {a.away}", "a_books": sorted(ba)[:4],
                                 "b": f"{b.home} – {b.away}", "b_books": sorted(bb)[:4]})
    rows.sort(key=lambda r: -r["score"])
    _NEAR["rows"] = rows[:80]
    return _NEAR["rows"]


def _league_gaps(events: list) -> dict:
    """Futbal: ligy Bet365, kde Tipsport má góly (totals) a Bet365 nie (nie je v detaile líg) – kandidáti
    na BET365_DETAIL_LEAGUES. Plus využitie líg, ktoré v detaile sú."""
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
        has = lambda b: any(q.bookmaker == b for k, outs in ev.markets.items() if k.startswith("totals_")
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
    o = {"home": "away", "away": "home", "1X": "X2", "X2": "1X"}.get(out, out)
    from .markets import swapped_key
    key = swapped_key(key)    # ah_, rt_ah_, sets_ah_ aj home_/away_totals_
    return key, o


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


def _stable_ekey(ev, live: bool = False) -> str:
    """Kľúč zápasu nezávislý od poradia zdrojov: ID zápasu u Bet365 (FI) a Tipsportu (z odkazu)."""
    refs = set()
    for outs in ev.markets.values():
        for qs in outs.values():
            for q in qs:
                if q.bookmaker == "Bet365" and q.ref:
                    refs.add(f"b365:{q.ref}")
                elif q.bookmaker == "TipsportCZ" and q.link:
                    mid = _ts_mid(q.link)
                    if mid:
                        refs.add(f"ts:{mid}")
    if not refs:
        return ""
    return ("live|" if live else "") + f"{ev.sport}|" + "|".join(sorted(refs))


_REF_PREFIX = ("b365:", "ts:")


def _prev_by_refs(sent: dict, ekey: str):
    """Už odoslaný tip, ktorého stabilný kľúč má aspoň jedno rovnaké ID zápasu (Bet365 FI / Tipsport).
    11. 11. 2026: Sun F. – Harris B. 7,97 % prišiel 2× (23:17 a 01:02). Kľúč je MNOŽINA ID zo všetkých zdrojov
    („tennis|b365:X|ts:Y“); keď Tipsport vypadol (PulseScore kľúč) a vrátil sa, kľúč sa zmenil a tip sa
    nenašiel medzi odoslanými. Rovnaký zápas = rovnaké niektoré ID pri rovnakom druhu kľúča (šport, live, tichý)."""
    parts = ekey.split("|")
    refs = {x for x in parts if x.startswith(_REF_PREFIX)}
    if not refs:
        return None
    head = [x for x in parts if not x.startswith(_REF_PREFIX)]
    best = None
    for k, v in sent.items():
        if not isinstance(v, dict) or not any(r in k for r in refs):
            continue
        kp = k.split("|")
        if [x for x in kp if not x.startswith(_REF_PREFIX)] != head or not refs & set(kp):
            continue
        if best is None or v.get("at", 0) > best.get("at", 0):
            best = v
    return best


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
    e2 = Event(ev.id, ev.sport, ev.league, ev.home, ev.away, ev.start, live=ev.live, score=ev.score, clock=ev.clock)
    for m, d in mk.items():
        for o, qs in d.items():
            for q in qs:
                e2.add_quote(m, o, q)
    return replace(best, event=e2)


def _extras_data(best, live: bool) -> list:
    """Záložná kombinácia a lepší surebet mimo mojich stávkoviek (MY_BOOKS) – doplnok k správe, ako dáta [(nadpis, surebet)]."""
    out = []
    best = _with_leg_prices(best)
    age = (config.LIVE_MAX_AGE_SEC if live else config.MAX_ODDS_AGE_MIN * 60) or None
    my = config.MY_BOOKS or None
    try:
        if config.SHOW_BACKUP:
            alt = alternative(best, config.TOTAL_STAKE, age, config.STAKE_ROUND, my)
            if alt and config.SILENT_BOOKS and any(book_ok(l.bookmaker, config.SILENT_BOOKS) for l in alt.legs):
                alt = None                     # záloha so "silent" stávkovkou nejde do Telegramu
            if alt:
                out.append(("🔁 Záloha", alt))
        if my:
            better = [x for x in find_surebets([best.event], config.TOTAL_STAKE, best.profit_pct + 0.2,
                                               config.MAX_PROFIT, age, config.STAKE_ROUND)
                      if any(not book_ok(l.bookmaker, my) for l in x.legs)
                      and not (config.SILENT_BOOKS and any(book_ok(l.bookmaker, config.SILENT_BOOKS) for l in x.legs))]
            if better:
                out.append(("💡 Mimo tvojich stávkoviek", better[0]))
    except Exception:  # noqa: BLE001 – doplnok nesmie zastaviť odoslanie tipu
        log.exception("Záloha/porovnanie zlyhalo")
    return out


def _extras(best, live: bool) -> str:
    """Text doplnku (záloha / lepší surebet mimo mojich stávkoviek)."""
    return "".join("\n\n" + format_alt(sb, title, config.CURRENCY) for title, sb in _extras_data(best, live))


def _build_tip(best, group, live: bool, notes: str, notifier, tag: str = "", prefix: str = "", alts=None,
               tail: bool = True):
    """Zloží správu tipu. Vráti (text, parts): parts sú dáta na neskorší prepočet vkladov (tlačidlá v Telegrame).
    Ak chat má nastavenú vlastnú sumu, správa je rovno s ňou. Chyba kalkulačky nesmie zastaviť odoslanie tipu."""
    try:
        from . import telegram_calc as tc
        parts = tc.make_parts(best, group, notes=notes, alts=alts or [], tag=tag, prefix=prefix, tail=tail)
        amount = tc.chat_amount(notifier.chat_id) if getattr(notifier, "calc_button", False) else None
        return tc.render(parts, amount), parts
    except Exception:  # noqa: BLE001
        log.exception("Zloženie tipu cez kalkulačku zlyhalo – posielam pôvodný text")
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
        key = f"{best.event.sport}|{best.event.home}|{best.event.away}|{best.event.start.isoformat()}|{best.market}"
        prev = _PRIV_SENT.get(key)
        if prev and net < prev["net"] + config.RESEND_DELTA and now - prev["at"] < 6 * 3600:
            return
        _PRIV_SENT[key] = {"net": net, "at": now}
        for k in [k for k, v in _PRIV_SENT.items() if now - v["at"] > 24 * 3600]:
            _PRIV_SENT.pop(k, None)
        _priv_save()
        notes = "\n\n🔒 <b>Súkromný tip (Stake)</b> – neposiela sa do skupiny."
        for cid in config.ALERT_CHAT_IDS:
            n = _PRIV_NOTIFIERS.get(cid)
            if n is None:
                n = _PRIV_NOTIFIERS[cid] = TelegramNotifier(config.TELEGRAM_TOKEN, cid)
            text, parts = _build_tip(best, [best], False, notes, n)
            res = n.send(text)
            if res not in (False, None):
                _calc_register(n, res, parts, best, False, False)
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


def _crypto_scan(events: list, notifier, sent: dict, first_seen: dict) -> int:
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
    found = find_surebets(events, config.TOTAL_STAKE, min_p, config.MAX_PROFIT,
                          max_age_sec=config.CRYPTO_MAX_AGE_MIN * 60 or None, round_to=config.STAKE_ROUND,
                          books=config.CRYPTO_NAMES)
    by_event: dict[str, list] = {}
    for sb in found:
        by_event.setdefault(sb.event.id, []).append(sb)
    out = _crypto_notifier(notifier)
    new = 0
    for group in by_event.values():
        group.sort(key=lambda x: x.profit_pct, reverse=True)
        best = group[0]
        ekey = f"crypto|{best.event.sport}|{best.event.home}|{best.event.away}|{best.event.start.isoformat()}"
        with _sent_lock:
            prev = sent.get(ekey)
        if prev is not None and best.profit_pct < prev.get("profit", 0) + config.RESEND_DELTA:
            continue
        text, tip_parts = _build_tip(best, group, False, "", out, tag="🪙 <b>KRYPTO</b>\n", tail=False)
        res = out.send(text)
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


def _hybrid_shadow_run(events, pair_sources, shadow_events) -> None:
    """Porovná ostrý sken s hybridom spočítaným z rovnakých dát (nič sa neposiela)."""
    from . import hybrid_shadow

    def find(evs):
        return _with_silent(lambda **kw: find_surebets(
            evs, config.TOTAL_STAKE, config.MIN_PROFIT, config.MAX_PROFIT,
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


def scan_once(providers, notifier, sent: dict[str, dict],
              first_seen: dict[str, float] | None = None, live: bool = False, feed=None) -> int:
    started = time.time()
    first_seen = first_seen if first_seen is not None else {}
    native_bet365 = _ingest_owned("Bet365")
    sources = feed.fetch_all() if feed else fetch_all(providers)
    t_fetch = time.time()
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
    events = merge_sources(pair_sources)
    if not live and feed is not None:
        _safe(_match_diff, pair_sources, events)    # porovnanie párovania v1/v2 (diagnostika, raz za 5 min)
    _tipsport_prefer_web(events)
    market_events = None
    if not live and config.MARKET_DEFS:          # regionálne trhy: vlastný sken; ich stávkovky nejdú do hlavného
        from . import regional
        market_events = events
        events = regional.strip_market_only(events)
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
            _hybrid_shadow_run(events, pair_sources, shadow_events)
        except Exception:  # noqa: BLE001 – tieň nesmie zhodiť ostrý sken
            log.exception("Hybrid tieň zlyhal")
    if live:
        _research(events)                      # pred filtrom: zapíše aj kandidátov, ktorých ochrany zahodia
        _safe(_track, events, True)
        events = _live_filter(events)
        surebets = _with_silent(lambda **kw: find_surebets(
            events, config.TOTAL_STAKE, config.LIVE_MIN_PROFIT, config.LIVE_MAX_PROFIT,
            max_age_sec=config.LIVE_MAX_AGE_SEC or None, round_to=config.STAKE_ROUND,
            books=config.MY_BOOKS or None, **kw))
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

        def compute():
            return _with_silent(lambda **kw: find_surebets(
                events, config.TOTAL_STAKE, config.MIN_PROFIT, config.MAX_PROFIT,
                max_age_sec=config.MAX_ODDS_AGE_MIN * 60 or None, round_to=config.STAKE_ROUND,
                books=config.MY_BOOKS or None, **kw))
        surebets = compute()
        if feed is not None:                   # bežiaci scanner (nie --once/demo): over kurzy Bet365
            # aj "takmer surebety": starý kurz Bet365 môže skrývať surebet, ktorý čerstvý kurz odhalí
            near = find_surebets(events, config.TOTAL_STAKE, config.BET365_VERIFY_NEAR, config.MAX_PROFIT,
                                 max_age_sec=config.MAX_ODDS_AGE_MIN * 60 or None, books=config.MY_BOOKS or None)
            surebets = _verify_bet365(events, surebets + [x for x in near if x.profit_pct < config.MIN_PROFIT],
                                      compute) if near else surebets
            if surebets:                       # posledná kontrola: čerstvý kurz Tipsportu (a ďalších) pre zápas
                surebets = _verify_books(surebets, compute)
            if config.TIPSPORT_WEB_VERIFY and "extension" in config.PROVIDERS:
                try:                           # takmer surebety s Tipsportom: dotiahnuť čerstvý kurz z tipsport.sk
                    if not config.HYBRID_ENABLED:
                        _tipsport_near(near)
                except Exception:  # noqa: BLE001
                    log.exception("Tipsport near zlyhal")
        if surebets:                           # stávkovky z BOOKMAKERS (aj pri --once): čerstvý stav priamo z adaptéra
            surebets = _verify_ingest(surebets, compute)
        _safe(_track, events, False)                  # po overení Bet365 = najčerstvejšie kurzy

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
        # Deduplikácia podľa zápasu (nie čiary): znova poslať len keď zisk vzrastie o RESEND_DELTA
        if live:
            ekey = f"live|{best.event.sport}|{best.event.home}|{best.event.away}|{best.event.start.date()}"
        else:
            ekey = f"{best.event.sport}|{best.event.home}|{best.event.away}|{best.event.start.isoformat()}"
        if silent:
            ekey = "silent|" + ekey
        # Mená a čas zlúčeného zápasu berie prvý zdroj – keď Niké/DOXX zápas raz má a raz nie, mení sa
        # („Jasika O.“ / „Jasika Omar“) a ten istý tip šiel 2× (8. 11.). Stabilný kľúč = ID zápasu na Bet365/Tipsporte.
        # Bez ID z Bet365/Tipsportu (napr. Pinnacle vs. Fortuna) ostáva pôvodný kľúč – predtým tiché tipy
        # dostali všetky spoločný kľúč "silent|" a do histórie sa zapísal len jeden naraz.
        stable = _stable_ekey(best.event, live)
        old_key, ekey = ekey, (("silent|" if silent else "") + stable) if stable else ekey
        with _sent_lock:
            prev = sent.get(ekey) or sent.get(old_key) or (_prev_by_refs(sent, ekey) if stable else None)
        # Už odoslaný tip: znova len pri zlepšení o RESEND_DELTA (malé -> úprava správy, veľké RESEND_BIG -> nová správa);
        # 10. 11. 2026 (používateľ): keď tip stále platí, ale zisk klesol -> prepísať pôvodnú správu na nový zisk a vklady.
        what = _resend_decision(prev, best.profit_pct, live, silent, time.time())
        if what == "skip":
            continue
        drop_edit, edit_mid = what == "drop", (prev["mid"] if what in ("drop", "edit") else None)
        # LIVE: poslať až keď surebet vydrží aspoň LIVE_CONFIRM_SEC (2 skeny) – nie kurz, čo len zablikal
        if live and time.time() - first_seen.get(best.key, time.time()) < config.LIVE_CONFIRM_SEC:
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
                _HIGH_SKIP["age|" + best.key] = time.time()
                age = max(time.time() - l.updated for l in best.legs if l.bookmaker == "Bet365" and l.updated)
                log.info("Starý Bet365: %s – %s %s %.2f %% neodoslaný (kurz %.0f min)",
                         best.event.home, best.event.away, best.market, best.profit_pct, age / 60)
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
        alts = _extras_data(best, live)
        header = ""
        if not silent and edit_mid and hasattr(notifier, "edit"):
            header = (f"🔻 <i>zisk klesol {datetime.now().strftime('%H:%M')} – kurz sa zmenil (predtým {prev['profit']:.2f} %), "
                      f"vklady sú prepočítané</i>\n" if drop_edit else
                      f"🔄 <i>aktualizované {datetime.now().strftime('%H:%M')} (predtým {prev['profit']:.2f} %)</i>\n")
        text, tip_parts = _build_tip(best, group, live, notes, notifier, prefix=header, alts=alts)
        if silent:
            res = True                 # len história a sledovanie, bez Telegramu
        elif edit_mid and hasattr(notifier, "edit"):
            res = notifier.edit(edit_mid, text) and edit_mid
            if not res and drop_edit:
                continue                   # pokles sa novou správou neposiela
            if not res:                    # pôvodná správa zmazaná / nedá sa upraviť -> poslať novú
                log.warning("Úprava správy %s zlyhala – posielam novú", edit_mid)
                edit_mid = None
                res = notifier.send(text)
        else:
            res = notifier.send(text)
        ok = res is not False and res is not None
        if not ok:
            log.error("Notifikácia sa NEodoslala: %s – %s", best.event.home, best.event.away)
            continue               # nezapísať ako odoslané – skúsi sa znova v ďalšom skene
        _calc_register(notifier, res, tip_parts, best, live, silent)
        with _sent_lock:
            sent[ekey] = {"profit": best.profit_pct, "at": time.time(),
                          "first_at": prev.get("first_at", prev.get("at")) if (edit_mid and prev) else time.time(),
                          "start": (time.time() + 3 * 3600) if live else best.event.start.timestamp(),
                          "mid": res if isinstance(res, int) and not isinstance(res, bool) else None}
            # Uložiť aj pod záložným kľúčom (mená + čas). 9. 11. Barrientos/Gomez prišiel 2× (22:19 a 22:49, 3,52 %):
            # prvý raz mal Bet365 ID zápasu (stabilný kľúč), po reštarte servera ešte nie (detail Bet365 nenačítaný) ->
            # hľadal sa len záložný kľúč, ktorý uložený nebol.
            if old_key != ekey:
                sent[old_key] = sent[ekey]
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
    if not live and config.CRYPTO_BOOKS:
        try:
            new += _crypto_scan(events, notifier, sent, first_seen)
        except Exception:  # noqa: BLE001 – krypto doplnok nesmie zastaviť hlavný sken
            log.exception("Krypto sken zlyhal")
    if market_events is not None:
        try:
            from . import regional
            new += regional.scan(market_events, notifier, sent, _sent_lock)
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
    current = {sb.key for sb in surebets}
    for k in [k for k in first_seen if k not in current]:   # zmiznuté surebety zabudni (pamäť)
        del first_seen[k]
    for sb in surebets:
        first_seen.setdefault(sb.key, now)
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
        _write_json_atomic(LIVE_STATE_FILE if live else STATE_FILE, {
            "updated": now, "scan_seconds": round(now - started, 1),
            "timing": {"fetch": round(t_fetch - started, 1), "merge": round(t_merge - t_fetch, 1),
                       "rest": round(now - t_merge, 1)},
            "events": len(events), "surebets_count": len(surebets), "new_messages": new,
            "hybrid": _safe(hybrid_stats) if not live else {"enabled": False},
            "bet365_chrome": _safe(bet365_chrome_stats) if not live else {"enabled": False},
            "sources": [{"name": getattr(p, "name", type(p).__name__), "events": len(src)}
                        for p, src in zip(providers, sources)],
            "surebets": [dict(_sb_dict(sb, first_seen.get(sb.key)), b365_fair=_safe(_b365_fair_info, sb))
                         for sb in surebets[:200]],
            "settings": {"min_profit": config.LIVE_MIN_PROFIT if live else config.MIN_PROFIT,
                         "max_profit": None,          # bez stropu (inf nie je platné JSON)
                         "total_stake": config.TOTAL_STAKE, "currency": config.CURRENCY,
                         "live_max_age": config.LIVE_MAX_AGE_SEC},
            # pre kontrolu v paneli: čo scanner naozaj používa a aké čerstvé má kurzy jednotlivých stávkoviek
            "effective": {"silent_books": config.SILENT_BOOKS, "my_books": config.MY_BOOKS,
                          "max_hours_ahead": config.MAX_HOURS_AHEAD, "stake_round": config.STAKE_ROUND,
                          "pulsescore_books": config.PULSESCORE_BOOKS, "tipsport_sports": config.PULSESCORE_SPORTS,
                          "pulsescore_interval": config.PULSESCORE_INTERVAL_SEC,
                          "books_interval": config.PULSESCORE_BOOKS_INTERVAL_SEC},
            "books": _safe(_book_stats, events),
            "b365_budget": _safe(_b365_budget),
            "pairs": _safe(_pair_stats, events) if not live else None,
            "coverage": _safe(_coverage, events) if not live else None,
            "pair_audit": _safe(_pair_audit, events) if not live else None,
            "league_gaps": _safe(_league_gaps, events) if not live else None,
            "market_families": _safe(_market_families, events) if not live else None,
            "near_misses": _safe(_near_misses, events) if not live else None,
            "match_diff": _MDIFF["data"] if not live else None,
            "ext_check": _safe(_ext_check, events) if not live else None,
        })
    except OSError:
        log.exception("Zápis stavu zlyhal")
    return new


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true", help="ukážkové dáta, bez API")
    ap.add_argument("--once", action="store_true", help="jedno skenovanie a koniec")
    ap.add_argument("--live-once", action="store_true", help="jeden LIVE sken a koniec")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    notifier = build_notifier()
    if not (args.demo or args.once or args.live_once):
        try:
            from . import telegram_calc
            telegram_calc.start()
        except Exception:  # noqa: BLE001
            log.exception("Telegram kalkulačka vkladov sa nespustila")
    if args.live_once:
        scan_once(build_live_providers(once=True), notifier, load_sent(), live=True)
        return
    providers = build_providers(args.demo, once=args.once)
    sent = {} if args.demo else load_sent()
    log.info("Načítaných %d už odoslaných zápasov (neposielajú sa znova)", len(sent))
    first_seen: dict[str, float] = {}

    live = [] if (args.demo or args.once) else build_live_providers()
    if live:
        threading.Thread(target=live_loop, args=(live, build_notifier(live=True), sent), daemon=True,
                         name="live").start()
    if config.INGEST_SERVE and config.BOOKMAKERS and not (args.demo or args.once):
        from .ingestion import runtime, wire     # ladenie (`python -m surebet.ingestion explain`) a ďalší čitatelia
        wire.serve(runtime.STORE, config.INGEST_HOST, config.INGEST_PORT, config.INGEST_REMOTE_TOKEN)

    global _FEED
    feed = None if args.once else BackgroundFeed(providers)
    _FEED = feed
    while True:
        started = time.time()
        try:
            n_scan = globals().get("_N_SCAN", 0) + 1
            globals()["_N_SCAN"] = n_scan
            if n_scan % 100 == 20:               # občas profil jedného skenu (panel: /api/profile)
                import cProfile
                import io
                import pstats
                pr = cProfile.Profile()
                pr.enable()
                scan_once(providers, notifier, sent, first_seen, feed=feed)
                pr.disable()
                buf = io.StringIO()
                pstats.Stats(pr, stream=buf).sort_stats("cumulative").print_stats(45)
                Path("scan_profile.txt").write_text(buf.getvalue(), encoding="utf-8")
            else:
                scan_once(providers, notifier, sent, first_seen, feed=feed)
        except Exception:
            log.exception("Skenovanie zlyhalo")
        if args.once:
            break
        elapsed = time.time() - started
        (log.warning if elapsed > 60 else log.debug)("Sken trval %.1f s", elapsed)
        time.sleep(max(0, 3 - elapsed))           # najviac 1 sken za 3 s
        feed.wait(max(0, config.INTERVAL_SEC - (time.time() - started)))   # nové dáta = sken hneď


if __name__ == "__main__":
    main()
