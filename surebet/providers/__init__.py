"""Zdroje kurzov. Každý provider má metódu fetch() -> list[Event].

Nový zdroj pridáš tak, že napíšeš triedu s rovnakou metódou fetch()
a zaregistruješ ju v build_providers() v main.py.
"""
from __future__ import annotations

import logging
import sqlite3
import sys
import threading
import time
from types import ModuleType

try:
    import requests as _requests
except ImportError:
    _requests = None

from ..ingestion.registry import infos as _bookmaker_infos

log = logging.getLogger(__name__)
_ROOT_PKG = __package__.rpartition(".")[0] or "surebet"

# Poradie je dôležité: ConnectTimeout je aj ConnectionError a chyby requests sú OSError.
_ERROR_CATEGORIES = (
    *(((_requests.Timeout, "requests.Timeout"),
       (_requests.ConnectionError, "requests.ConnectionError"),
       (_requests.HTTPError, "requests.HTTPError")) if _requests is not None else ()),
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


def error_category(exc: BaseException) -> str:
    """Do logu patrí len známa kategória, nie vstup, názov vlastnej výnimky ani reťaz príčin."""
    for category, label in _ERROR_CATEGORIES:
        if issubclass(type(exc), category):
            return label
    return "Exception"


# Statické INFO z registra, nie názvy z bežiacich adaptérov. Pri chybe nespúšťaj discovery.
_INGEST_LABELS = {key: info.bookmaker for key, info in _bookmaker_infos().items()
                  if type(key) is str and type(info.bookmaker) is str}


def provider_label(provider, index: int | None = None) -> str:
    """Bezpečný názov zdroja z už načítaných modulov bez čítania provider.name alebo importov."""
    fallback = f"#{index}" if index is not None else "neznámy"
    try:
        if type(provider) is Throttled:
            provider = provider.provider
    except Exception:  # noqa: BLE001 – pokazený obal nesmie prekryť pôvodnú chybu zdroja
        return fallback

    def matches(module, cls):
        loaded = sys.modules.get(f"{_ROOT_PKG}.{module}")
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
        ("fortuna", "Fortuna", "Fortuna"),
        ("oddspapi", "OddsPapi", "OddsPapi"),
        ("pulsescore", "PulseScoreTipsport", "PulseScore"),
        ("bet365_pulsescore", "Bet365Main", "Bet365"),
        ("bet365_pulsescore", "Bet365HockeyDetail", "Bet365 hokej detail"),
        ("bet365_pulsescore", "Bet365Detail", "Bet365 detail"),
        ("polymarket", "Polymarket", "Polymarket"),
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
            pulse = sys.modules.get(f"{_ROOT_PKG}.providers.pulsescore")
            names = vars(pulse).get("BOOK_NAMES") if type(pulse) is ModuleType else None
            if type(slug) is str and type(names) is dict:
                label = names.get(slug)
                if type(label) is str:
                    return label + " LIVE (WS)"
        elif matches("providers.pulsescore", "PulseScoreBook"):
            slug = provider.book
            pulse = sys.modules.get(f"{_ROOT_PKG}.providers.pulsescore")
            names = vars(pulse).get("BOOK_NAMES") if type(pulse) is ModuleType else None
            if type(slug) is str and type(names) is dict:
                label = names.get(slug)
                if type(label) is str:
                    return label
        elif matches("providers.extension", "ExtensionFeed"):
            book = provider.book
            ext = sys.modules.get(f"{_ROOT_PKG}.providers.extension")
            names = vars(ext).get("BOOKS") if type(ext) is ModuleType else None
            if type(book) is str and type(names) is dict:
                label = names.get(book)
                if type(label) is str:
                    return label + " (rozšírenie)"
    except Exception:  # noqa: BLE001 – neúplné metadáta nesmú prekryť pôvodnú chybu zdroja
        pass
    return fallback


# Rodiny stávkoviek LEGACY zdrojov (WP3.4/K9): zdroje tej istej rodiny nesmú tvoriť surebet
# medzi sebou. Adaptéry deklarujú rodinu samy (INFO.family, ingestion..registry); tu žijú len
# legacy identity. Chance beží na rovnakej platforme ako Tipsport (K9) – adaptér na
# feat/chance-ingestion deklaruje rodinu Tipsport tiež.
def unmapped_status() -> dict[str, int]:
    """Súčet WP3.1 počítadiel UNMAPPED (významy, ktoré scanner neporovnáva – K1/K6) naprieč
    legacy providermi; volá to hlavný proces pri zápise ingest_status.json (WP3.4)."""
    from collections import Counter
    import importlib
    out: Counter = Counter()
    for mod, holder in (("surebet.providers.pulsescore", None),
                        ("surebet.providers.stake", None),
                        ("surebet.providers.the_odds_api", None),
                        ("surebet.providers.oddspapi", "OddsPapi"),
                        ("surebet.providers.live", None)):
        try:
            m = importlib.import_module(mod)
        except Exception:  # noqa: BLE001 – diagnostika nesmie zlyhať na chýbajúcom module
            continue
        counter = getattr(getattr(m, holder, m) if holder else m, "BOOK_UNMAPPED"
                          if mod.endswith("live") else "UNMAPPED", None)
        if isinstance(counter, Counter):
            out.update(counter)
    return dict(out)


LEGACY_FAMILIES = {
    "TipsportCZ": "Tipsport",   # PulseScore (cz)
    "TipsportSK": "Tipsport",   # web / tipsport_sk_live
    "Chance": "Tipsport",       # rovnaká platforma ako Tipsport (K9)
}


class Throttled:
    """Obal pre platené/free API s limitom: reálne sa pýta najviac raz za `interval` sekúnd,
    medzitým vracia posledné stiahnuté dáta. Šetrí mesačné requesty."""

    def __init__(self, provider, interval: int, name: str, group: str | None = None):
        self.provider, self.interval, self.name = provider, interval, name
        # Zdroje s rovnakou skupinou zdieľajú limit (napr. 1 req/s na Bet365) -> idú za sebou
        self.group = group or name
        self._last = 0.0
        self._cache: list = []

    def fetch(self):
        if time.time() - self._last >= self.interval:
            try:
                self._cache = self.provider.fetch()
            except Exception as exc:  # noqa: BLE001
                log.error(
                    "Zdroj %s: sťahovanie zlyhalo (%s) – skúsim znova o 60 s",
                    provider_label(self),
                    error_category(exc),
                )
                self._last = time.time() - self.interval + 60
                return self._cache
            # Keď nič neprišlo (chyba), skús znova o 5 min namiesto čakania na celý interval
            interval = self.interval
            if hasattr(self.provider, "next_interval"):      # zdroj si vie pauzu skrátiť (voľný limit)
                interval = self.provider.next_interval(interval)
            wait = interval if self._cache else min(interval, 300)
            self._last = time.time() - (self.interval - wait)
            log.info("%s: stiahnuté %d zápasov (ďalšie o %d s)", self.name, len(self._cache), wait)
        return self._cache


class RateLimiter:
    """Zdieľaný limit requestov na stávkovku (PulseScore: 1 request/s na stávkovku).
    Používajú ho prematch aj live sťahovanie naraz, takže sa navzájom nepredbiehajú."""
    _locks: dict[str, threading.Lock] = {}
    _last: dict[str, float] = {}
    _hist: dict[str, list] = {}           # časy posledných requestov (využitie limitu)
    _guard = threading.Lock()

    @classmethod
    def wait(cls, key: str, min_interval: float = 1.05) -> None:
        with cls._guard:
            lock = cls._locks.setdefault(key, threading.Lock())
        with lock:
            delay = cls._last.get(key, 0) + min_interval - time.time()
            if delay > 0:
                time.sleep(delay)
            cls._last[key] = time.time()
            h = cls._hist.setdefault(key, [])
            h.append(cls._last[key])
            if len(h) > 400:
                del h[:200]

    @classmethod
    def exclusive(cls, key: str) -> threading.Lock:
        """Zámok na celý request: PulseScore ráta aj súbežné requesty (veľká liga sa sťahuje niekoľko s
        a medzitým začal ďalší request -> 429). Drží sa počas sťahovania, takže requesty sa neprekrývajú."""
        with cls._guard:
            return cls._locks.setdefault(key + "#x", threading.Lock())

    @classmethod
    def used(cls, key: str, sec: float = 60) -> int:
        """Koľko requestov na stávkovku išlo za posledných `sec` sekúnd (koľko limitu je voľného)."""
        now = time.time()
        return sum(1 for t in cls._hist.get(key, ()) if now - t < sec)

    @classmethod
    def done(cls, key: str) -> None:
        """Request DOKONČENÝ: ďalší sa smie začať až interval po jeho KONCI (nie po začiatku). 10. 11.: veľké ligy Bet365
        sa sťahujú niekoľko sekúnd, ďalší request potom išiel hneď po skončení predchádzajúceho a PulseScore vracal 429
        (~20 % requestov, ~270 × 429 za hodinu aj v noci)."""
        with cls._guard:
            cls._last[key] = max(cls._last.get(key, 0), time.time())

    @classmethod
    def backoff(cls, key: str, sec: float) -> None:
        """Po 429 (limit) pribrzdí VŠETKY vlákna danej stávkovky, nielen to, ktoré 429 dostalo."""
        with cls._guard:
            cls._last[key] = max(cls._last.get(key, 0), time.time() + sec)


class PulseScorePause:
    """11. 11. 2026: PulseScore po opakovanom prekročení limitu POZASTAVÍ CELÝ KĽÚČ (všetky stávkovky) na ~50 s:
    429 „Rate limit exceeded repeatedly: this key is paused for 48s“, v tele retryAfterSec. Každý zdroj (Tipsport,
    Orbit, Chance, Bet365, live) sa však pokúšal ďalej každé 2–6 s a pauza sa tým stále predlžovala – kľúč bol
    zablokovaný natrvalo (0 zápasov zo všetkých stávkoviek). Teraz: po takom 429 nikto nič neposiela až do konca pauzy."""
    until = 0.0
    hits = 0                              # koľkokrát bol kľúč pozastavený (diagnostika)
    _logged_until = 0.0
    _guard = threading.Lock()
    # 11. 11. 2026 10:30: po konci pauzy sa VŠETKY zdroje zobudili v tej istej chvíli (Chance, Tipsport, Bet365 hokej… v jednej
    # stotine sekundy) -> hneď ďalšie 429 -> nová pauza 60 s; od 06:45 do 10:30 slučka bez jediného úspešného requestu.
    # Preto postupný nábeh: malá rezerva po pauze a potom počas NÁBEHU len jeden request PulseScore naraz s odstupom.
    # Pri opakovaných pauzách za sebou (streak) je nábeh pomalší a dlhší.
    MARGIN_SEC = 3.0
    RAMP_GAP_SEC = 3.0
    RAMP_SEC = 60.0
    streak = 0                            # pauzy tesne za sebou (nová do 3 min od konca predošlej)
    _slot = 0.0                           # čas posledného prideleného miesta v nábehu

    @classmethod
    def wait(cls) -> None:
        while True:
            with cls._guard:
                now, k = time.time(), max(1, min(cls.streak, 4))
                end = cls.until + cls.MARGIN_SEC if cls.until else 0.0
                if now < end:
                    delay, slot = end - now, False
                elif cls.until and now < end + cls.RAMP_SEC * k:
                    start = max(now, cls._slot + cls.RAMP_GAP_SEC * k)
                    cls._slot = start
                    delay, slot = start - now, True
                else:
                    return
            if delay > 0:
                time.sleep(delay)
            if slot and time.time() >= cls.until + cls.MARGIN_SEC:      # medzitým neprišla nová pauza
                return

    @classmethod
    def note(cls, resp) -> float:
        """Spracuje odpoveď 429. Ak PulseScore hlási pozastavenie kľúča (retryAfterSec / Retry-After), nastaví spoločnú
        pauzu pre všetky zdroje a vráti jej dĺžku v s; obyčajné 429 bez údaja vráti 0 (rieši ho bežný backoff)."""
        sec = 0.0
        try:
            body = resp.json()
            sec = float((body or {}).get("retryAfterSec") or 0) if isinstance(body, dict) else 0.0
        except Exception:  # noqa: BLE001 – telo nemusí byť JSON
            pass
        if not sec:
            try:
                sec = float((getattr(resp, "headers", None) or {}).get("Retry-After") or 0)
            except (TypeError, ValueError):
                sec = 0.0
        if sec <= 0:
            return 0.0
        sec = min(sec, 300.0) + 1.0
        with cls._guard:
            new_until = time.time() + sec
            if new_until > cls.until + 5:          # nová pauza (nie ďalšie hlásenie tej istej)
                cls.streak = cls.streak + 1 if time.time() - cls.until < 180 else 1
            if new_until > cls.until:
                cls.until = new_until
            if cls.until - cls._logged_until > 5:
                cls.hits += 1
                cls._logged_until = cls.until
                logging.getLogger("surebet.pulsescore").warning(
                    "PulseScore pozastavil kľúč na %.0f s (prekročený limit) – všetky zdroje PulseScore čakajú", sec)
        return sec


try:                                    # orjson je 3–5× rýchlejší – veľké odpovede (Bet365 ligy 8–15 MB)
    import orjson as _orjson

    def fast_json(resp):
        return _orjson.loads(resp.content)
except ImportError:                     # bez knižnice obyčajný json
    def fast_json(resp):
        return resp.json()
