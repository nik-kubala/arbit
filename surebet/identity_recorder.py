"""Záznam identít zápasov na validáciu párovania (WP0.7, plán sekcia 11.3).

identity_records/<YYYYmmdd-HH>.jsonl.gz = gzip JSONL, jeden riadok na zmenu jedného zápasu
(bookmaker, family, fixture, fáza, šport, súťaž, mená, štart, refs, skóre, ceny hlavného trhu).
Používa LEN už stiahnuté dáta (žiadny request na stávkovku ani PulseScore), beží na vlastnom
vlákne s vlastnou kadenciou a jeho chyby sa len logujú – nikdy nespomalia ani nezastavia sken.
Vypnuté predvolene (IDENTITY_RECORDER=0); zapína ho majiteľ servera.

Stav pre state.json: surebet.identity_recorder.status(). Export: zip_bytes().
"""
from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import queue
import re
import threading
import time
import zipfile
from io import BytesIO
from pathlib import Path

from . import config
from .arbitrage import book_family
from .models import Event

log = logging.getLogger(__name__)
# Hlavný trh na D7: riadny čas (h2h_regtime), inak víťaz zápasu (h2h). Nič iné sa nezapisuje.
MAIN_MARKETS = ("h2h_regtime", "h2h")


def _fixture_record(ev: Event, phase: str, at: float) -> dict:
    """Bezpečné polia jedného zápasu. Vylúčené: odkazy, tikety, where, trace, headers, cookies,
    sid, tokeny, URL s query (AGENTS.md – záznamy chodia na validáciu aj mimo server)."""
    market = next((m for m in MAIN_MARKETS if m in ev.markets), "")
    quotes = [(out, q) for out, qs in ev.markets.get(market, {}).items() for q in qs] if market else []
    book = quotes[0][1].bookmaker if quotes else ev.id.split(":", 1)[0]
    fxid = ev.id.split(":", 1)[1] if ":" in ev.id else ev.id   # holé ID zdroja; identitu
    return {                                                    # skladá evaluator ako bookmaker:fixture_id (#17)
        "phase": phase,
        "bookmaker": book,
        "family": book_family(book),
        "fixture_id": fxid,                 # ID zápasu u zdroja (schéma match_eval, recenzia #17)
        "sport": ev.sport,
        "league": ev.league,
        "competition_id": ev.competition_id,
        "home": ev.home,
        "away": ev.away,
        "start": ev.start.timestamp(),         # unix: číta ho event_from_identity (schéma match_eval)
        "start_real": ev.start_real,
        "refs": dict(ev.refs),                  # ID tretích strán (menný priestor -> ID)
        "score": ev.score,                      # LIVE
        "clock": ev.clock,                      # LIVE
        "prices": [{"outcome": out, "bookmaker": q.bookmaker, "price": q.price,
                    "age": round(at - q.updated, 1) if q.updated is not None else None} for out, q in quotes],
    }


def _content_hash(rec: dict) -> str:
    """Hash bez veku kurzov – vek sa mení pri každom kole, zmena by zapísala riadok aj bez zmeny dát."""
    core = {**rec, "prices": [{k: v for k, v in p.items() if k != "age"} for p in rec["prices"]]}
    return hashlib.sha1(json.dumps(core, sort_keys=True, ensure_ascii=False,
                                   separators=(",", ":")).encode("utf-8")).hexdigest()


class IdentityRecorder:
    """Ohraničená fronta + zapisovacie vlákno. capture() len vloží dáta (plná fronta = zahodiť
    a spočítať), všetku prácu robí vlákno. Dávka, ktorá príde pred uplynutím kadencie, sa nechá
    v _pending – zapíše sa tá posledná v najbližšom kolo, kedy je fáza na rade."""

    def __init__(self, root: str | Path | None = None, queue_max: int = 8) -> None:
        self.root = Path(root if root is not None else config.IDENTITY_RECORDER_DIR)
        self._q: queue.Queue = queue.Queue(maxsize=queue_max)
        self._pending: dict[str, tuple[float, list] | None] = {}   # fáza -> (čas, zdroje) čakajúce na kadenciu
        self._last_flush: dict[str, float] = {}                    # kedy bola fáza naposledy zapísaná
        self._hashes: dict[str, str] = {}      # fáza|fixture -> hash posledného zapísaného záznamu
        self._hour = ""
        self._lines: list[str] = []           # riadky súboru aktuálnej hodiny (po reštarte sa dotiahnu z disku)
        self.records = 0                      # zapísané riadky
        self.dropped = 0                      # zahodené dávky (plná fronta)
        self.stopped: str | None = None       # None = beží; "max_mb" = dosiahnutý limit veľkosti
        self._thread: threading.Thread | None = None

    # --- skenovacie vlákno (jediné volanie zvonku) --------------------------------

    def capture(self, sources: list[list[Event]], phase: str) -> None:
        """Zapíše už stiahnuté dáta (zdroje, každý je list Eventov). Nesmie vyhodiť chybu."""
        try:
            if self.stopped:
                return
            self._q.put_nowait((phase, time.time(), sources))
        except queue.Full:
            self.dropped += 1

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, daemon=True, name="identity-recorder")
            self._thread.start()

    # --- zapisovacie vlákno --------------------------------------------------------

    def _interval(self, phase: str) -> float:
        return config.IDENTITY_RECORDER_LIVE_SEC if phase == "live" else config.IDENTITY_RECORDER_PREMATCH_SEC

    def _loop(self) -> None:
        while True:
            try:
                self._step()
            except Exception:  # noqa: BLE001 – záznam identít nesmime nijako ovplyvniť sken
                log.exception("Záznam identít zlyhal")

    def _step(self) -> None:
        """Spracuje jednu položku z fronty. Blokuje, kým niečo príde (vlákno); volané synchrónne
        len v testoch, keď je vo fronte niečo isté."""
        phase, at, sources = self._q.get()
        now = time.time()
        if now - self._last_flush.get(phase, 0) < self._interval(phase):
            self._pending[phase] = (at, sources)     # ešte nie je čas – posledná dávka sa zapíše neskôr
            return
        self._flush(phase, (at, sources), now)

    def _flush(self, phase: str, at_sources: tuple[float, list], now: float) -> None:
        at, sources = at_sources
        self._last_flush[phase] = now
        self._pending.pop(phase, None)
        self._enforce_limits()
        if self.stopped:
            self._pending.clear()
            return
        hour = time.strftime("%Y%m%d-%H", time.gmtime(now))
        path = self.root / (hour + ".jsonl.gz")
        if hour != self._hour:                       # nová hodina = nový súbor; hash rámcuje jeden súbor
            self._hour, self._lines = hour, self._existing_lines(path)
            self._hashes.clear()
            for line in self._lines:                   # reštart: hashy sa dotiahnu zo súboru, aby sa nezmenený zápas duplikoval
                try:
                    rec = json.loads(line)
                    rec.pop("at", None)
                    self._hashes[f"{rec.get('phase')}|{rec.get('bookmaker')}|{rec.get('fixture_id')}"] = _content_hash(rec)
                except ValueError:
                    continue
        added, prev_hashes = 0, dict(self._hashes)   # dávka: počet nových riadkov a hashy pred ňou (#16)
        for src in sources:
            for ev in src:
                rec = _fixture_record(ev, phase, at)
                key = f"{phase}|{rec['bookmaker']}|{rec['fixture_id']}"   # holé ID koliduje medzi stávkovkami
                h = _content_hash(rec)
                if h == self._hashes.get(key):
                    continue                         # bez zmeny proti poslednej snímke – nezapisuj
                self._hashes[key] = h
                self._lines.append(json.dumps({"at": round(at, 3), **rec},
                                              ensure_ascii=False, separators=(",", ":")))
                self.records += 1
                added += 1
        if not self._write(path):
            # nadlimitná dávka (#16): kandidát alebo súčet adresára presahuje limit po zápisu,
            # preto sa nezverejní – dávka sa zahodí a záznam sa zastaví s dôvodom
            del self._lines[len(self._lines) - added:]
            self._hashes = prev_hashes
            self.records -= added
            self.stopped = "max_mb"
            self._pending.clear()
            log.warning("Záznam identít zastavený: dávka by presiahla limit "
                        "IDENTITY_RECORDER_MAX_MB=%s MB, zahodených %d riadkov",
                        config.IDENTITY_RECORDER_MAX_MB, added)
        self._prune(now)

    @staticmethod
    def _existing_lines(path: Path) -> list[str]:
        """Reštart uprostred hodiny: dotiahnuť riadky už zapísané v súbore, aby os.replace nič neprepisoval."""
        if not path.exists():                     # nová hodina – súbor ešte neexistuje, to je normálne
            return []
        try:
            with gzip.open(path, "rt", encoding="utf-8") as fh:
                return [line.rstrip("\n") for line in fh]
        except (OSError, EOFError, ValueError):
            log.warning("Záznam identít %s sa nepodarilo prečítať – hodina začína od nuly", path.name)
            return []

    def _write(self, path: Path) -> bool:
        """Atómový zápis: celý hodinový súbor sa zapíše do dočasného súboru a presunie os.replace
        (ako ostatné stavové súbory). Čitateľ nikdy nevidí polovicu súboru. Pred os.replace sa
        skontroluje skutočná veľkosť kandidáta a súčet adresára (#16): False = dávka nad limit."""
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=6) as fh:
                fh.writelines(line + "\n" for line in self._lines)
            limit = config.IDENTITY_RECORDER_MAX_MB * 1e6
            size = tmp.stat().st_size
            others = sum(f.stat().st_size for f in self.root.glob("*.jsonl.gz") if f != path)
            if size >= limit or others + size >= limit:
                tmp.unlink(missing_ok=True)       # kandidát sa nezverejní, adresár ostáva bez zmeny
                return False
            os.replace(tmp, path)
            return True
        except OSError:
            log.exception("Zápis záznamu identít %s zlyhal", path)
            return True                             # chyba zápisu nie je dôvod na zastavenie záznamu

    def _dir_bytes(self) -> int:
        try:
            return sum(f.stat().st_size for f in self.root.glob("*.jsonl.gz"))
        except OSError:
            return 0

    def _enforce_limits(self) -> None:
        """IDENTITY_RECORDER_MAX_MB = súhrn adresára aj jeden súbor; dosiahnutie limitu zastaví
        záznam so zdôvodnením (O-6). Vlákno beží ďalej, capture() už len počíta zahodené."""
        if self.stopped:
            return
        limit = config.IDENTITY_RECORDER_MAX_MB * 1e6
        if self._dir_bytes() >= limit or sum(len(l.encode("utf-8")) for l in self._lines) >= limit:
            self.stopped = "max_mb"
            log.warning("Záznam identít zastavený: dosiahnutý limit IDENTITY_RECORDER_MAX_MB=%s MB",
                        config.IDENTITY_RECORDER_MAX_MB)

    def _prune(self, now: float) -> None:
        keep = config.IDENTITY_RECORDER_KEEP_DAYS * 86400
        try:
            for f in list(self.root.glob("*.jsonl.gz")) + list(self.root.glob("*.tmp")):
                if now - f.stat().st_mtime > keep:
                    f.unlink()
        except OSError:
            log.exception("Údržba záznamov identít zlyhala")

    def status(self) -> dict:
        """Stav pre state.json: enabled / records (zapísané) / dropped / disk_mb / stopped."""
        return {"enabled": bool(config.IDENTITY_RECORDER), "records": self.records, "dropped": self.dropped,
                "disk_mb": round(self._dir_bytes() / 1e6, 1), "stopped": self.stopped}


# --- vstupný bod modulu (hook z main.scan_once) -------------------------------------

_RECORDER: IdentityRecorder | None = None
_RECORDER_LOCK = threading.Lock()


def capture(sources: list[list[Event]], phase: str) -> None:
    """Hook zo scan_once: dáta sú už stiahnuté, záznam nerobí žiaden request na sieť.
    Vytvára spoločnú inštanciu a jej vlákno pri prvom použití (len pri zapnutom IDENTITY_RECORDER).
    Chyba záznamu nikdy nesmie prerušiť sken (prematch aj LIVE vlákno volajú tú istú funkciu)."""
    global _RECORDER
    if not config.IDENTITY_RECORDER:
        return
    try:
        if _RECORDER is None:                        # prematch aj LIVE vlákno môžu bežať súčasne
            with _RECORDER_LOCK:
                if _RECORDER is None:
                    _RECORDER = IdentityRecorder()
                    _RECORDER.start()
        _RECORDER.capture(sources, phase)
    except Exception:  # noqa: BLE001 – záznam identít nesmie nijako ovplyvniť sken
        log.exception("Záznam identít (hook) zlyhal")


def status() -> dict:
    """Stav záznamu identít do state.json (volá ho main pri zápase state.json)."""
    if _RECORDER is None:
        return {"enabled": bool(config.IDENTITY_RECORDER), "records": 0, "dropped": 0,
                "disk_mb": 0.0, "stopped": None}
    return _RECORDER.status()


def zip_bytes(root: str | Path | None = None) -> bytes:
    """Zip všetkých záznamov (jednotlivé súbory sú už gzip, zip ich nesklepáva) na stiahnutie."""
    buf, d = BytesIO(), Path(root if root is not None else config.IDENTITY_RECORDER_DIR)
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for f in sorted(d.glob("*.jsonl.gz")):
            try:
                z.write(f, f.name)
            except OSError:
                log.exception("Záznam %s sa nepodaril pridať do zipu", f)
    return buf.getvalue()


_SECRET_PATTERNS = [   # kontrola PRED odoslaním vzorky mimo server; falošný poplach je v poriadku
    (re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}"), "JWT token"),
    (re.compile(r"(?i)[\"']?\b(sid|sessionid|session_id|csrf|token|secret|password|authorization|"
                r"api[_-]?key|cookie)\b[\"']?\s*[:=]\s*[\"']?[A-Za-z0-9_-]{8,}"), "kľúč sedenia/autentizácie"),
    (re.compile(r"https?://[^\s\"']+?\?[^\s\"']+"), "URL s query parametrami"),
]


def scan_for_secrets(path: str | Path) -> list[str]:
    """Kontrola súboru so záznamom PRED tým, než opustí server: tokeny, cookie/sid/auth kľúče,
    URL s query. Vráti zoznam nálezov (prázdny = čisté). Podporuje .jsonl.gz aj obyčajný text."""
    p = Path(path)
    try:
        if p.suffix == ".gz":
            with gzip.open(p, "rt", encoding="utf-8") as fh:
                lines = fh.readlines()
        else:
            lines = p.read_text(encoding="utf-8").splitlines(keepends=True)
    except (OSError, EOFError, ValueError):
        return [f"{p.name}: súbor sa nepodarilo prečítať"]
    findings: list[str] = []
    for i, line in enumerate(lines, 1):
        for pat, why in _SECRET_PATTERNS:
            m = pat.search(line)
            if m:
                findings.append(f"{p.name}:{i}: {why}: {m.group(0)[:80]}")
    return findings
