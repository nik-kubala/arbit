"""BetTracker: perzistentné úložisko stávok a ručných zostatkov (preview server).

Účtovné zostatky a pohyby sú v eurocentoch. Rezervácia, tiket aj log
sa zapisujú v jednej transakcii. Nevytvára ani neposiela skutočné stávky.

BetStore (v1) a Ledger (v2) zdieľajú transakciu, nikdy nie databázu.
V2 otvára len existujúcu súkromnú knihu po úspešnej migrácii.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import time
import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from urllib.parse import quote

from ...arbitrage import allocation_presentation
from ...bookmaker_registry import BOOK_KEYS as REGISTRY_KEYS, DISPLAY_NAMES, LEDGER_V1, LEGACY_ALIASES
from ...models import CONFIRMED

# V1 import requires exactly its original six balances, including Stake.
BOOK_KEYS = tuple(i.key for i in LEDGER_V1)
# Keep the persisted V2 ordering append-only for CHECK migrations.
V2_BOOK_KEYS = tuple(dict.fromkeys((*BOOK_KEYS, *REGISTRY_KEYS.values())))

_BOOK_ALIASES = {alias: REGISTRY_KEYS[book] for alias, book in LEGACY_ALIASES.items()
                 if REGISTRY_KEYS[book] in BOOK_KEYS}
_MAX_EUR = 1_000_000_000
_RESULTS = ("won", "lost", "void")


class BetError(Exception):
    """Chyba úložiska s kódom a HTTP statusom pre preview server."""

    def __init__(self, code: str, status: int, message: str, **extra):
        super().__init__(message)
        self.code = code
        self.status = status
        self.message = message
        self.extra = extra


def _cents(value) -> int:
    if not _is_num(value) or abs(value) > _MAX_EUR:
        raise _invalid("Neplatná suma v EUR")
    return int((Decimal(str(value)) * 100).to_integral_value(rounding=ROUND_HALF_UP))


def _eur(cents: int) -> float:
    return cents / 100


def _exact_cents(value, *, signed=False) -> int:
    cents = _cents(value)
    if (not signed and cents < 0) or Decimal(str(value)) != Decimal(cents).scaleb(-2):
        requirement = "celé eurocenty" if signed else "nezáporné celé eurocenty"
        raise _invalid(f"Suma musí byť uvedená ako {requirement}")
    return cents


def _legacy_float(token: str) -> float:
    value = float(token)
    # Pôvodný writer zapisoval floaty; nepovoľ stratu presnosti ešte pred kontrolou centov.
    if not math.isfinite(value) or Decimal(token) != Decimal(str(value)):
        raise ValueError("Pôvodný JSON obsahuje číslo, ktoré nemožno načítať bez straty presnosti")
    return value


def _is_num(value) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _start_at(value):
    if _is_num(value):
        return value
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value)
            if dt.utcoffset() is not None:
                return dt.timestamp()
        except (ValueError, OverflowError):
            pass
    return None


def _invalid(message: str) -> BetError:
    return BetError("invalid_payload", 422, message)


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)

def _uri(path: Path, mode: str) -> str:
    return f"file:{quote(str(path), safe='/')}?mode={mode}"


def _check_private(path: Path, *, is_dir: bool) -> None:
    st = path.stat()
    if st.st_uid != os.getuid():
        raise BetError("invalid_path", 422, f"Vlastník cesty BetTrackera {path} musí byť aktuálny používateľ")
    mode = st.st_mode
    if is_dir:
        if mode & 0o777 != 0o700:
            raise BetError("invalid_path", 422, f"Adresár BetTrackera {path} musí mať práva presne 0700")
    elif mode & 0o777 != 0o600:
        raise BetError("invalid_path", 422, f"Súbor BetTrackera {path} musí mať práva presne 0600")


def check_writer_path(path) -> Path:
    """Kontrola cesty, vlastníka a presných práv PRED otvorením DB/lock súboru (v2).

    Bez symlinkov, súkromný adresár 0700 a súbor 0600 vo vlastníctve
    procesu. Nič nevytvára. Volá sa pred flock.
    """
    target = Path(path).absolute()
    parts = [target]
    cur = target.parent
    while True:
        parts.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    for component in reversed(parts):
        if component.is_symlink() and component != Path("/tmp"):
            raise BetError("invalid_path", 422, f"Komponent cesty BetTrackera {component} nesmie byť symlink")
    parent = target.parent
    if not parent.is_dir():
        raise BetError("invalid_path", 422, "Adresár BetTrackera musí existovať")
    _check_private(parent, is_dir=True)
    for suffix in ("", "-wal", "-shm", "-journal"):
        part = Path(str(target) + suffix)
        if part.is_symlink() or part.exists() and not part.is_file():
            raise BetError("invalid_path", 422, "Databáza aj pomocné súbory musia byť regulárne súbory")
        if part.exists():
            _check_private(part, is_dir=False)
    return target


def _connect_rw(target: Path, *, timeout=2, check_same_thread=True) -> sqlite3.Connection:
    db = sqlite3.connect(_uri(Path(target), "rw"), uri=True, isolation_level=None,
                         timeout=timeout, check_same_thread=check_same_thread)
    db.row_factory = sqlite3.Row
    return db


def open_writer(path) -> sqlite3.Connection:
    """Jediný writer v2: WAL, FULL, FK, timeout 2 s; nikdy nevytvára DB.

    Vyžaduje existujúci súbor (mode=rw) s právami 0600 v adresári 0700
    (pozri ``check_writer_path`` — volať pred flock/open). Spojenie má
    ``check_same_thread=False``; volajúci (Ledger) serializuje prístup
    vlastným RLock. Nikdy neinicializuje v1.
    """
    target = check_writer_path(path)
    if not target.exists():
        raise BetError("not_found", 404, f"Databáza BetTrackera sa nenašla: {target.name}")
    db = _connect_rw(target, timeout=2, check_same_thread=False)
    try:
        from .bettracker_schema import _read_v2_receipt
        # Aj PRAGMA journal_mode mení súbor. Over verziu ešte pred zápisom.
        if _read_v2_receipt(db) is None:
            raise BetError("unavailable", 503, "Chýba platný záznam migrácie v2")
        db.execute("PRAGMA busy_timeout = 2000")
        if db.execute("PRAGMA journal_mode = WAL").fetchone()[0].lower() != "wal":
            raise BetError("unavailable", 503, "Databáza nepodporuje požadovaný režim WAL.")
        db.execute("PRAGMA synchronous = FULL")
        db.execute("PRAGMA foreign_keys = ON")
    except BaseException:
        db.close()
        raise
    return db


@contextmanager
def transaction(db):
    """BEGIN IMMEDIATE nad existujúcim writer spojením; rollback pri chybe.

    Rollback sa vydá len keď je transakcia skutočne otvorená, aby
    zlyhanie COMMIT-u nenechalo spojenie v neznámom stave.
    """
    # Prerušenie môže prísť po získaní zámku, ešte pred návratom z execute().
    already_open = db.in_transaction
    try:
        db.execute("BEGIN IMMEDIATE")
        yield db
    except BaseException:
        if not already_open and db.in_transaction:
            db.execute("ROLLBACK")
        raise
    else:
        try:
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise


def _adjusted_calc(row: dict, stakes: list[int]) -> dict:
    event = row.get("event") or row
    market = row.get("canonical_market")
    if not isinstance(market, str) or not market:
        raise BetError("unsupported_payout_basis", 422, "Chýba serverom preukázaný kľúč trhu")
    legs = [{**leg, "stake": _eur(stake)} for leg, stake in zip(row["legs"], stakes)]
    allocation = allocation_presentation(
        legs, total_stake=None, market=market, sport=event["sport"],
        settlement=row["settlement"], klass=row["klass"],
    )
    if allocation["payout_basis"] != "market_outcomes":
        raise BetError("unsupported_payout_basis", 422, "Výplatný model príležitosti nie je preukázaný alebo podporovaný")
    if not allocation["guarantee_safe"]:
        raise BetError("not_profitable", 422, "Pri týchto sumách nie je zaručený zisk aspoň jeden cent")
    total = sum(stakes)
    return {"basis": allocation["payout_basis"],
            "payouts_eur": [leg["payout"] for leg in allocation["legs"]],
            "total_eur": _eur(total), "worst_eur": allocation["worst_payout"],
            "profit_eur": allocation["profit_eur"], "roi_pct": allocation["profit_pct"]}


def _book_of(leg: dict):
    book = leg.get("book")
    if book in BOOK_KEYS:
        return book
    raw = str(leg.get("bookmaker") or leg.get("family") or "")
    return _BOOK_ALIASES.get("".join(c for c in raw.lower() if c.isalpha()))


def _check_ui_calc(ui, calc: dict) -> None:
    """UI výpočet je len audit: pri odchýlke > 0,02 € (ROI > 0,05 p.b.) je payload neplatný."""
    if not isinstance(ui, dict) or ui.get("basis") not in (None, "market_outcomes"):
        return

    def exceeds(name, mine, tol=0.02):
        value = ui.get(name)
        if _is_num(value) and abs(float(value) - mine) > tol + 1e-9:
            raise _invalid(f"ui_calc.{name} nezodpovedá prepočtu servera")

    payouts = ui.get("payouts_eur")
    if isinstance(payouts, list) and len(payouts) == len(calc["payouts_eur"]):
        for value, mine in zip(payouts, calc["payouts_eur"]):
            if _is_num(value) and abs(float(value) - mine) > 0.02 + 1e-9:
                raise _invalid("ui_calc.payouts_eur nezodpovedá prepočtu servera")
    for name in ("total_eur", "worst_eur", "profit_eur"):
        exceeds(name, calc[name])
    exceeds("roi_pct", calc["roi_pct"], 0.05)


_SCHEMA = (
    """CREATE TABLE balances (
        book TEXT PRIMARY KEY, balance_cents INTEGER NOT NULL,
        reserved_cents INTEGER NOT NULL CHECK (reserved_cents >= 0), updated_at REAL NOT NULL)""",
    """CREATE TABLE bets (
        seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE,
        request_id TEXT, request_hash TEXT, key TEXT NOT NULL, episode REAL,
        data TEXT NOT NULL)""",
    "CREATE INDEX bets_request ON bets(request_id)",
    "CREATE INDEX bets_episode ON bets(key, episode)",
    """CREATE TABLE ledger_log (
        seq INTEGER PRIMARY KEY, ts REAL NOT NULL, book TEXT NOT NULL REFERENCES balances(book),
        kind TEXT NOT NULL, delta_cents INTEGER NOT NULL, reserved_delta_cents INTEGER NOT NULL,
        balance_after_cents INTEGER NOT NULL, bet_id TEXT, note TEXT)""",
    "CREATE TABLE migrations (id TEXT PRIMARY KEY, sha256 TEXT NOT NULL)",
)
_MIGRATION = "tracker-json-v0"
_NATIVE_FIELDS = ("source", "fixture", "market_id", "selection_id", "trace")
_APPLICATION_ID = {False: 0x42545452, True: 0x4254444D}  # BTTR / BTDM


class BetStore:
    """SQLite ledger. `resolve` pod write lockom číta iba ohraničený lokálny finálny snapshot."""

    def __init__(self, path, now=time.time, *, resolve=None, legacy_path=None, demo=False):
        self._path = Path(path)
        if self._path.is_symlink():
            raise ValueError("BetTracker nesmie používať symlinkovú cestu")
        if self._path.suffix == ".json":
            raise ValueError("SQLite BetTrackera nesmie používať cestu pôvodného JSON")
        legacy = Path(legacy_path) if legacy_path is not None else None
        if legacy is not None and self._path.exists() and self._path.samefile(legacy):
            raise ValueError("Zdrojový JSON a cieľová SQLite databáza musia byť odlišné súbory")
        self._now = now
        self._resolve = resolve
        self._demo = demo
        self._path.parent.mkdir(parents=True, exist_ok=True)
        if self._path.is_symlink():
            raise ValueError("BetTracker nesmie používať symlinkovú cestu")
        # Nemaj BEGIN IMMEDIATE otvorený počas čítania pôvodného JSON.
        # Zhodu digestu, prázdnosť a samotný import stále overuje jediná transakcia.
        legacy_raw = legacy.read_bytes() if legacy is not None else None
        with self._transaction(write=True) as db:
            version, = db.execute("PRAGMA user_version").fetchone()
            if version == 2:
                raise ValueError("Databázu BetTrackera v2 tento store neotvára")
            if version == 0:
                for sql in _SCHEMA:
                    db.execute(sql)
                db.executemany("INSERT INTO balances VALUES (?, 0, 0, ?)",
                               ((key, now()) for key in BOOK_KEYS))
                db.execute("PRAGMA user_version = 1")
                db.execute(f"PRAGMA application_id = {_APPLICATION_ID[demo]}")
            elif version != 1:
                raise ValueError(f"Nepodporovaná verzia BetTrackera: {version}")
            app_id, = db.execute("PRAGMA application_id").fetchone()
            if app_id != _APPLICATION_ID[demo]:
                raise ValueError("Demo a osobná databáza BetTrackera sa nesmú zameniť")
            if legacy_raw is not None:
                try:
                    self._import_json(db, legacy_raw)
                except BetError as exc:
                    raise ValueError(f"Neplatná suma v pôvodnom JSON BetTrackera: {exc.message}") from exc

    @contextmanager
    def _transaction(self, *, write=False):
        # Zdieľané s v2 cez `transaction()` nad existujúcim spojením;
        # v1 si drží vlastné spojenie (timeout 10 s, bez WAL prepisu).
        if self._path.exists():
            db = _connect_rw(self._path, timeout=10)
        else:
            db = sqlite3.connect(self._path, isolation_level=None, timeout=10)
            db.row_factory = None
        try:
            db.execute("PRAGMA foreign_keys = ON")
            if write:
                with transaction(db):
                    yield db
            else:
                db.execute("BEGIN")
                try:
                    yield db
                except BaseException:
                    if db.in_transaction:
                        db.execute("ROLLBACK")
                    raise
                else:
                    if db.in_transaction:
                        db.execute("COMMIT")
        finally:
            db.close()

    def _import_json(self, db, raw: bytes) -> None:
        digest = hashlib.sha256(raw).hexdigest()
        previous = db.execute("SELECT sha256 FROM migrations WHERE id = ?", (_MIGRATION,)).fetchone()
        if previous is not None:
            if previous[0] != digest:
                raise ValueError("Zdrojový JSON BetTrackera sa po importe zmenil")
            return
        if db.execute("SELECT 1 FROM ledger_log UNION ALL SELECT 1 FROM bets LIMIT 1").fetchone():
            raise ValueError("JSON možno importovať iba do prázdneho BetTrackera")
        data = json.loads(raw, parse_float=_legacy_float)
        balances, bets, log = data["balances"], data["bets"], data["log"]
        if set(balances) != set(BOOK_KEYS) or not isinstance(bets, list) or not isinstance(log, list):
            raise ValueError("Neplatný formát pôvodného BetTrackera")
        if not self._demo and any(
            bet.get("source") == "preview-demo" or (bet["opportunity"].get("raw") or {}).get("mock")
            for bet in bets
        ):
            raise ValueError("Ukážkovú evidenciu možno importovať iba do demo databázy")
        reserved = dict.fromkeys(BOOK_KEYS, 0)
        expected = {}
        for bet in bets:
            bet_id, status = bet["id"], bet["status"]
            if status not in ("pending", "settled", "cancelled"):
                raise ValueError("Neznámy stav tiketu v pôvodnom JSON")
            by_leg = {}
            net = {}
            for leg in bet["legs"]:
                book = leg["book"]
                stake = _exact_cents(leg["stake_eur"])
                if book not in reserved or stake == 0:
                    raise ValueError("Neplatný vklad nohy v pôvodnom JSON")
                by_leg[book] = by_leg.get(book, 0) + stake
                payout = _exact_cents(leg["payout_eur"])
                result, actual = leg["result"], leg["actual_payout_eur"]
                if status == "settled":
                    if result not in _RESULTS:
                        raise ValueError("Neplatný výsledok nohy v pôvodnom JSON")
                    actual = _exact_cents(actual)
                    expected_payout = {"won": payout, "void": stake, "lost": 0}[result]
                    if actual != expected_payout and not (
                        result == "won" and leg.get("actual_payout_manual") is True
                    ):
                        raise ValueError("Skutočná výplata nezodpovedá výsledku nohy v pôvodnom JSON")
                    net[book] = net.get(book, 0) + actual - stake
                elif result is not None or actual is not None:
                    raise ValueError("Nevyhodnotený tiket má výsledok nohy v pôvodnom JSON")
            if by_leg != {k: _exact_cents(v) for k, v in bet["reserved"].items()}:
                raise ValueError("Rezervácia tiketu nezodpovedá vkladom v pôvodnom JSON")
            if not by_leg or sum(by_leg.values()) != _exact_cents(bet["total_stake_eur"]):
                raise ValueError("Celkový vklad tiketu nezodpovedá nohám v pôvodnom JSON")
            if status == "settled":
                profit = sum(net.values())
                result = ("void" if all(leg["result"] == "void" for leg in bet["legs"])
                          else "won" if profit > 0 else "lost" if profit < 0 else "even")
                if _exact_cents(bet["actual_profit_eur"], signed=True) != profit or bet["result"] != result:
                    raise ValueError("Výsledok tiketu nezodpovedá nohám v pôvodnom JSON")
            elif any(bet[name] is not None for name in ("settled_at", "actual_profit_eur", "result")):
                raise ValueError("Nevyhodnotený tiket má výsledok v pôvodnom JSON")
            for book, stake in by_leg.items():
                expected[bet_id, book, "reserve"] = (0, stake, bet["created_at"])
                if status == "pending":
                    reserved[book] += stake
                elif status == "settled":
                    expected[bet_id, book, "settle"] = (net[book], -stake, bet["settled_at"])
                else:
                    expected[bet_id, book, "cancel"] = (0, -stake, bet["cancelled_at"])
            self._insert_bet(db, bet, None)
        totals = {}
        for book, bal in balances.items():
            total = totals[book] = _exact_cents(bal["balance_eur"], signed=True)
            held = _exact_cents(bal["reserved_eur"])
            if reserved[book] != held or total - held != _exact_cents(bal["available_eur"], signed=True):
                raise ValueError(f"Nesedia rezervácie v pôvodnom JSON: {book}")
            db.execute("UPDATE balances SET balance_cents=?, reserved_cents=?, updated_at=? WHERE book=?",
                       (total, held, bal["updated_at"], book))
        running = dict.fromkeys(BOOK_KEYS, 0)
        held_by_log = running.copy()
        for item in log:
            book, kind, bet_id, ts = item["book"], item["kind"], item["bet_id"], item["ts"]
            if book not in running:
                raise ValueError("Neznáma stávkovka v pôvodnom audite")
            delta = _exact_cents(item["delta_eur"], signed=True)
            held_delta = _exact_cents(item["reserved_delta_eur"], signed=True)
            if kind == "manual":
                if bet_id is not None or held_delta != 0:
                    raise ValueError("Ručný pohyb v pôvodnom audite nesmie zasiahnuť rezerváciu")
            elif ((kind != "reserve" and (bet_id, book, "reserve") in expected)
                  or expected.pop((bet_id, book, kind), None) != (delta, held_delta, ts)):
                raise ValueError(f"Pohyb v pôvodnom audite nezodpovedá tiketu: {bet_id}, {book}, {kind}")
            running[book] += delta
            held_by_log[book] += held_delta
            if running[book] != _exact_cents(item["balance_after"], signed=True) or held_by_log[book] < 0:
                raise ValueError(f"Nesedí pôvodný audit zostatku: {book}")
            db.execute("""INSERT INTO ledger_log
                       (ts,book,kind,delta_cents,reserved_delta_cents,balance_after_cents,bet_id,note)
                       VALUES (?,?,?,?,?,?,?,?)""",
                       (ts, book, kind, delta, held_delta, running[book], bet_id, item["note"]))
        if expected:
            raise ValueError("V pôvodnom audite chýbajú pohyby tiketu")
        if held_by_log != reserved or running != totals:
            raise ValueError("Saldo pôvodného auditu nesedí so zostatkami")
        db.execute("INSERT INTO migrations VALUES (?, ?)", (_MIGRATION, digest))

    @staticmethod
    def _balances_view(db) -> dict:
        balances = {book: {"balance_eur": _eur(total), "reserved_eur": _eur(held),
                           "available_eur": _eur(total - held), "updated_at": ts}
                    for book, total, held, ts in db.execute("SELECT * FROM balances")}
        log = [{"ts": ts, "book": book, "kind": kind, "delta_eur": _eur(delta),
                "reserved_delta_eur": _eur(held), "balance_after": _eur(total),
                "bet_id": bet_id, "note": note}
               for ts, book, kind, delta, held, total, bet_id, note in db.execute("""
                   SELECT ts,book,kind,delta_cents,reserved_delta_cents,balance_after_cents,bet_id,note
                   FROM ledger_log ORDER BY seq DESC""")]
        return {"balances": balances, "log": log}

    def balances(self) -> dict:
        with self._transaction() as db:
            return self._balances_view(db)

    def snapshot(self) -> dict:
        with self._transaction() as db:
            return {**self._balances_view(db),
                    "bets": [json.loads(data) for data, in db.execute("SELECT data FROM bets ORDER BY seq DESC")]}

    @staticmethod
    def _post(db, ts, book, kind, delta, reserved_delta, bet_id=None, note=None):
        db.execute("""UPDATE balances SET balance_cents=balance_cents+?,
                   reserved_cents=reserved_cents+?, updated_at=? WHERE book=?""",
                   (delta, reserved_delta, ts, book))
        db.execute("""INSERT INTO ledger_log
                   (ts,book,kind,delta_cents,reserved_delta_cents,balance_after_cents,bet_id,note)
                   SELECT ?,book,?,?,?,balance_cents,?,? FROM balances WHERE book=?""",
                   (ts, kind, delta, reserved_delta, bet_id, note, book))

    def set_available(self, book: str, eur, note=None) -> dict:
        with self._transaction(write=True) as db:
            self._set_available(db, book, eur, note, float(self._now()))
            return self._balances_view(db)

    def _set_available(self, db, book, eur, note, ts):
        if book not in BOOK_KEYS:
            raise _invalid(f"Neznáma stávkovka: {book!r}")
        cents = _exact_cents(eur)
        if note is not None and not isinstance(note, str):
            raise _invalid("Poznámka musí byť text")
        available, = db.execute("SELECT balance_cents-reserved_cents FROM balances WHERE book=?",
                                (book,)).fetchone()
        self._post(db, ts, book, "manual", cents - available, 0, note=note)

    def _authority(self, expected: dict, key: str, episode) -> dict:
        row = self._resolve(key, episode, float(self._now())) if self._resolve else None
        now = float(self._now())
        not_actionable = BetError("not_actionable", 422, "Aktuálna overená príležitosť nie je dostupná")
        if not isinstance(row, dict):
            raise not_actionable
        event = row.get("event") or row
        deadline = row.get("expires_at")
        start = _start_at(event.get("start"))
        if (row.get("key") != key or row.get("first_seen") != episode
                or row.get("live") is not False or row.get("identity_verified") is not True
                or row.get("klass") != CONFIRMED or row.get("settlement") != "verified"
                or not _is_num(row.get("profit")) or row["profit"] <= 0
                or not _is_num(deadline) or deadline <= now
                or start is None or start <= now
                or not event.get("sport") or not row.get("market")):
            raise not_actionable
        legs = row.get("legs")
        if not isinstance(legs, list) or len(legs) < 2:
            raise not_actionable
        raw = expected.get("raw")
        expected_legs = raw.get("legs") if isinstance(raw, dict) else None
        visible_legs = expected.get("legs")
        changed = BetError("opportunity_changed", 409, "Príležitosť sa zmenila. Obnov kurzy a potvrď vklady znova.")
        if (not isinstance(expected_legs, list) or not isinstance(visible_legs, list)
                or len(expected_legs) != len(legs) or len(visible_legs) != len(legs)
                or raw.get("market") != row["market"] or expected.get("market") != row["market"]
                or _start_at(expected.get("start")) != start):
            raise changed
        fields = (*_NATIVE_FIELDS, "bookmaker", "outcome", "price", "market")
        seen_native = set()
        for leg, old, visible in zip(legs, expected_legs, visible_legs):
            if (not isinstance(leg, dict)
                    or not all(isinstance(leg.get(name), str) and leg[name] for name in _NATIVE_FIELDS)
                    or leg["trace"] != "|".join(leg[name] for name in ("source", "market_id", "selection_id"))
                    or not _is_num(leg.get("expires")) or leg["expires"] <= now
                    or not _is_num(leg.get("updated")) or not 0 < leg["updated"] <= now):
                raise not_actionable
            native = tuple(leg[name] for name in _NATIVE_FIELDS)
            if native in seen_native:
                raise not_actionable
            seen_native.add(native)
            if (not isinstance(old, dict) or not isinstance(visible, dict)
                    or any(old.get(name) != leg.get(name) for name in fields)
                    or any(visible.get(name) != leg.get(name) for name in ("bookmaker", "outcome", "price"))):
                raise changed
        return row

    @staticmethod
    def _insert_bet(db, bet, digest):
        opp = bet["opportunity"]
        db.execute("INSERT INTO bets (id,request_id,request_hash,key,episode,data) VALUES (?,?,?,?,?,?)",
                   (bet["id"], bet.get("client_request_id"), digest, opp["key"], opp.get("episode"), _json(bet)))

    def add_bet(self, payload):
        with self._transaction(write=True) as db:
            return self._add(db, payload)

    def _add(self, db, payload, *, demo_row=None, ts=None):
        if not isinstance(payload, dict):
            raise _invalid("Telo požiadavky musí byť objekt")
        request_id = payload.get("client_request_id")
        if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 256:
            raise _invalid("client_request_id musí byť neprázdny text (najviac 256 znakov)")
        try:
            digest = hashlib.sha256(_json(payload).encode()).hexdigest()
        except (ValueError, TypeError, UnicodeError):
            raise _invalid("Neplatný JSON požiadavky") from None
        hits = db.execute("SELECT request_hash,data FROM bets WHERE request_id=? LIMIT 2", (request_id,)).fetchall()
        if hits:
            if len(hits) != 1 or hits[0][0] != digest:
                raise BetError("idempotency_conflict", 409, "Tento kľúč už patrí inej alebo historickej požiadavke")
            return json.loads(hits[0][1]), False
        if payload.get("currency", "EUR") != "EUR":
            raise _invalid("BetTracker podporuje iba EUR")
        if type(payload.get("allow_overdraw", False)) is not bool:
            raise _invalid("allow_overdraw musí byť pravdivostná hodnota")
        expected = payload.get("opportunity")
        if not isinstance(expected, dict):
            raise _invalid("Chýba opportunity")
        key, episode = expected.get("key"), expected.get("episode")
        if not isinstance(key, str) or not key or not _is_num(episode) or not 0 < episode < 1e12:
            raise _invalid("Chýba kľúč alebo pôvodný čas epizódy")
        stakes_in = payload.get("stakes_eur")
        if not isinstance(stakes_in, list) or len(stakes_in) < 2:
            raise _invalid("Chýbajú vklady nôh")
        stakes = [_exact_cents(s) for s in stakes_in]
        if any(s == 0 for s in stakes):
            raise _invalid("Vklady musia byť kladné")
        row = demo_row if demo_row is not None else self._authority(expected, key, episode)
        if len(stakes) != len(row["legs"]):
            raise _invalid("Počet vkladov nezodpovedá počtu nôh")
        for data, in db.execute("SELECT data FROM bets WHERE key=? AND episode=?", (key, episode)):
            prior = json.loads(data)
            if prior["status"] != "cancelled":
                raise BetError("already_tracked", 409, "Táto epizóda už je v BetTrackeri evidovaná", bet=prior)

        needed: dict[str, int] = {}
        legs = []
        for raw, stake in zip(row["legs"], stakes):
            book = _book_of(raw)
            if book not in BOOK_KEYS:
                raise _invalid(f"Neznáma stávkovka v nohe: {raw.get('book')!r}")
            price = raw.get("price")
            if not _is_num(price) or price <= 1:
                raise _invalid("Kurz nohy musí byť číslo väčšie než 1")
            needed[book] = needed.get(book, 0) + stake
            legs.append({**raw, "book": book, "stake_eur": _eur(stake),
                         "result": None, "actual_payout_eur": None})
        calc = _adjusted_calc(row, stakes)
        _check_ui_calc(payload.get("calc"), calc)
        for leg, payout in zip(legs, calc["payouts_eur"]):
            _cents(payout)  # zaručí účtovateľnú výplatu aj pri budúcom vyhodnotení
            leg["payout_eur"] = payout
        if not (self._demo and payload.get("allow_overdraw")):
            shortfalls = []
            for book, need in needed.items():
                available, = db.execute("SELECT balance_cents-reserved_cents FROM balances WHERE book=?",
                                        (book,)).fetchone()
                if need > available:
                    shortfalls.append({"book": book, "needed_eur": _eur(need), "available_eur": _eur(available)})
            if shortfalls:
                raise BetError("insufficient_balance", 422, "Nedostatočný zostatok u stávkovky", shortfalls=shortfalls)
        ts = float(self._now()) if ts is None else ts
        if demo_row is None and (ts >= row["expires_at"] or ts >= _start_at((row.get("event") or row)["start"])
                                 or any(ts >= leg["expires"] for leg in legs)):
            raise BetError("not_actionable", 422, "Platnosť príležitosti uplynula pred rezerváciou")
        event = row.get("event") or row
        snapshot = {name: event.get(name) for name in ("sport", "league", "home", "away", "start")}
        snapshot.update({"key": key, "episode": episode, "market": row["market"],
                         "label": row.get("label") or row["market"], "first_seen": row["first_seen"],
                         "profit_pct": row.get("profit"), "identity_verified": True,
                         "settlement_status": row.get("settlement_status") or row["settlement"],
                         "legs": row["legs"], "raw": row})
        bet = {"id": f"bt_{uuid.uuid4().hex}", "status": "pending", "created_at": ts,
               "settled_at": None, "opportunity": snapshot, "legs": legs, "currency": "EUR",
               "total_stake_eur": calc["total_eur"], "worst_payout_eur": calc["worst_eur"],
               "expected_profit_eur": calc["profit_eur"], "expected_roi_pct": calc["roi_pct"],
               "ui_calc": payload.get("calc"), "actual_profit_eur": None, "result": None,
               "client_request_id": request_id, "reserved": {bk: _eur(n) for bk, n in needed.items()},
               "source": "preview-demo" if self._demo else "tracker"}
        self._insert_bet(db, bet, digest)
        for book, amount in needed.items():
            self._post(db, ts, book, "reserve", 0, amount, bet["id"])
        return bet, True

    @staticmethod
    def _find(db, bet_id) -> dict:
        row = db.execute("SELECT data FROM bets WHERE id=?", (bet_id,)).fetchone()
        if row is None:
            raise BetError("not_found", 404, "Záznam sa nenašiel")
        return json.loads(row[0])

    @staticmethod
    def _update(db, bet):
        db.execute("UPDATE bets SET data=? WHERE id=?", (_json(bet), bet["id"]))

    def settle(self, bet_id: str, legs, confirmed) -> dict:
        with self._transaction(write=True) as db:
            return self._settle(db, bet_id, legs, confirmed, float(self._now()))

    def _settle(self, db, bet_id, legs_in, confirmed, ts):
        if confirmed is not True:
            raise BetError("confirmation_required", 422, "Vyhodnotenie treba potvrdiť (confirmed=true)")
        bet = self._find(db, bet_id)
        if not isinstance(legs_in, list) or len(legs_in) != len(bet["legs"]):
            raise _invalid("Počet výsledkov nôh nezodpovedá počtu nôh záznamu")
        resolved = []
        for leg, item in zip(bet["legs"], legs_in):
            result = item.get("result") if isinstance(item, dict) else item
            if result == "refunded":
                result = "void"
            if result not in _RESULTS:
                raise _invalid("Výsledok nohy musí byť won, lost, void alebo refunded")
            stake = _cents(leg["stake_eur"])
            expected = _cents(leg["payout_eur"]) if result == "won" else stake if result == "void" else 0
            manual = isinstance(item, dict) and "actual_payout_eur" in item
            actual = _exact_cents(item["actual_payout_eur"]) if manual else expected
            if result != "won" and actual != expected:
                raise _invalid("Prehra musí mať nulovú výplatu; pri vrátení musí výplata zodpovedať vkladu")
            resolved.append((result, stake, actual, manual))
        if bet["status"] != "pending":
            if bet["status"] == "settled" and all(
                result == leg["result"] and actual == _cents(leg["actual_payout_eur"])
                for leg, (result, _, actual, _) in zip(bet["legs"], resolved)
            ):
                return bet
            raise BetError("already_settled", 409, "Záznam už bol vyhodnotený inak alebo zrušený")
        deltas: dict[str, int] = {}
        for leg, (result, stake, actual, manual) in zip(bet["legs"], resolved):
            leg.update(result=result, actual_payout_eur=_eur(actual), actual_payout_manual=manual)
            deltas[leg["book"]] = deltas.get(leg["book"], 0) + actual - stake
        for book, delta in deltas.items():
            self._post(db, ts, book, "settle", delta, -_cents(bet["reserved"][book]), bet_id)
        profit = sum(deltas.values())
        result = ("void" if all(r == "void" for r, *_ in resolved)
                  else "won" if profit > 0 else "lost" if profit < 0 else "even")
        bet.update(status="settled", settled_at=ts, actual_profit_eur=_eur(profit), result=result)
        self._update(db, bet)
        return bet

    def cancel(self, bet_id: str, reason=None) -> dict:
        if reason is not None and not isinstance(reason, str):
            raise _invalid("Dôvod zrušenia musí byť text")
        with self._transaction(write=True) as db:
            bet = self._find(db, bet_id)
            if bet["status"] != "pending":
                if bet["status"] == "cancelled" and bet.get("cancel_reason") == reason:
                    return bet
                raise BetError("not_pending", 409, "Zrušiť možno len čakajúci záznam")
            ts = float(self._now())
            for book, amount in bet["reserved"].items():
                self._post(db, ts, book, "cancel", 0, -_cents(amount), bet_id, reason)
            bet.update(status="cancelled", cancelled_at=ts, cancel_reason=reason)
            self._update(db, bet)
            return bet


# ---------------------------------------------------------------------- demo dáta
_BOOK_NAMES = {i.key: i.session.short_name + "SK" if i.session.short_name else DISPLAY_NAMES[i.bookmaker]
               for i in LEDGER_V1}
_DEMO_PAIRS = [("fortuna", "tipsport"), ("nike", "fortuna"), ("tipos", "stake"),
               ("synottip", "nike"), ("stake", "tipsport"), ("fortuna", "nike"),
               ("tipsport", "tipos"), ("stake", "synottip")]
# (dní dozadu, šport, liga, domáci, hosťujúci, trh, výber1, kurz1, vklad1, výber2, kurz2, vzor)
_DEMO_ROWS = [
    (58, "football", "Niké liga", "ŠK Slovan Bratislava", "MŠK Žilina", "Počet gólov – Over/Under 2.5", "Over 2.5", 2.05, 40, "Under 2.5", 2.05, "1W"),
    (55, "football", "Chance liga", "AC Sparta Praha", "SK Slavia Praha", "Oba tímy dajú gól", "Áno", 2.15, 30, "Nie", 1.95, "2W"),
    (52, "hockey", "Tipos extraliga", "HC Slovan Bratislava", "HC Košice", "Víťaz zápasu", "Domáci", 2.20, 40, "Hostia", 1.95, "1W"),
    (49, "tennis", "ATP Finals", "Carlos Alcaraz", "Jannik Sinner", "Víťaz zápasu", "Alcaraz", 2.15, 20, "Sinner", 1.98, "1W"),
    (46, "football", "Bundesliga", "Bayern Mníchov", "Borussia Dortmund", "Počet gólov – Over/Under 3.5", "Over 3.5", 2.25, 50, "Under 3.5", 1.85, "2W"),
    (43, "basketball", "Euroliga", "Real Madrid BC", "FC Barcelona", "Počet bodov – Over/Under 164.5", "Over 164.5", 2.05, 30, "Under 164.5", 2.05, "VOID2"),
    (40, "football", "LaLiga", "Real Madrid", "FC Barcelona", "Oba tímy dajú gól", "Áno", 2.15, 35, "Nie", 1.95, "1W"),
    (37, "hockey", "Tipsport extraliga", "HC Sparta Praha", "HC Oceláři Třinec", "Počet gólov – Over/Under 5.5", "Over 5.5", 2.10, 30, "Under 5.5", 2.00, "2W"),
    (34, "volleyball", "Majstrovstvá Európy", "Slovensko", "Česko", "Víťaz zápasu", "Slovensko", 2.10, 20, "Česko", 2.00, "1W"),
    (31, "football", "Serie A", "Inter Miláno", "Juventus Turín", "Počet gólov – Over/Under 2.5", "Over 2.5", 2.12, 45, "Under 2.5", 1.98, "1W2V"),
    (28, "tennis", "WTA Finals", "Iga Świąteková", "Aryna Sabalenková", "Víťaz zápasu", "Świąteková", 1.95, 20, "Sabalenková", 2.15, "2W"),
    (26, "handball", "Európsky pohár", "Tatran Prešov", "CS Minaur Baia Mare", "Víťaz zápasu", "Tatran Prešov", 2.25, 20, "Baia Mare", 1.85, "1W"),
    (24, "hockey", "SHL", "Färjestad BK", "Frölunda HC", "Víťaz zápasu", "Domáci", 1.90, 35, "Hostia", 2.25, "2W"),
    (21, "football", "Premier League", "Arsenal FC", "Chelsea FC", "Oba tímy dajú gól", "Áno", 1.95, 25, "Nie", 2.15, "2W"),
    (19, "basketball", "NBA", "Golden State Warriors", "Los Angeles Lakers", "Víťaz zápasu", "Warriors", 2.20, 40, "Lakers", 1.95, "1W"),
    (16, "football", "Ekstraklasa", "Lech Poznaň", "Wisła Krakov", "Počet gólov – Over/Under 2.5", "Over 2.5", 1.95, 30, "Under 2.5", 2.20, "VOID2"),
    (14, "hockey", "Liiga", "Ilves Tampere", "Tappara Tampere", "Počet gólov – Over/Under 5.5", "Over 5.5", 2.18, 25, "Under 5.5", 1.92, "1W"),
    (11, "tennis", "ATP Paríž", "Taylor Fritz", "Alexander Zverev", "Počet gemov – Over/Under 22.5", "Over 22.5", 2.05, 15, "Under 22.5", 2.05, "ALLVOID"),
    (9, "football", "Primeira Liga", "FC Porto", "SL Benfica", "Počet gólov – Over/Under 2.5", "Over 2.5", 2.08, 55, "Under 2.5", 2.02, "1W"),
    (7, "basketball", "Euroliga", "Fenerbahçe Istanbul", "Olympiacos Pireus", "Počet bodov – Over/Under 158.5", "Over 158.5", 1.98, 25, "Under 158.5", 2.12, "2W"),
    (5, "hockey", "DEL", "Adler Mannheim", "EHC Red Bull Mníchov", "Víťaz zápasu", "Domáci", 2.05, 45, "Hostia", 2.05, "1W"),
    (3, "volleyball", "Serie A1", "Sir Safety Perugia", "Vero Volley Monza", "Počet setov – Over/Under 3.5", "Over 3.5", 1.90, 20, "Under 3.5", 2.20, "2W"),
    (2, "handball", "Bundesliga", "THW Kiel", "SG Flensburg-Handewitt", "Počet gólov – Over/Under 55.5", "Over 55.5", 2.02, 25, "Under 55.5", 2.08, "VOID2"),
    (1, "tennis", "WTA Dauha", "Karolína Muchová", "Elena Rybakina", "Víťaz zápasu", "Muchová", 2.25, 15, "Rybakina", 1.85, "1W"),
]
_DEMO_PENDING = [
    (1, "football", "Niké liga", "ŠK Slovan Bratislava", "FC DAC 1904 Dunajská Streda", "Počet gólov – Over/Under 2.5", "Over 2.5", 2.08, 35, "Under 2.5", 2.02),
    (2, "tennis", "ATP Londýn", "Carlos Alcaraz", "Daniil Medvedev", "Víťaz zápasu", "Alcaraz", 1.90, 20, "Medvedev", 2.20),
    (3, "hockey", "Tipos extraliga", "HC Košice", "HK Dukla Trenčín", "Víťaz zápasu", "Domáci", 2.12, 30, "Hostia", 1.98),
]
_DEMO_RESULTS = {
    "1W": ["won", "lost"], "2W": ["lost", "won"], "VOID2": ["void", "lost"],
    "1W2V": ["won", "void"], "ALLVOID": ["void", "void"],
}
_DEMO_BALANCES = {"fortuna": 900.0, "nike": 650.0, "tipos": 500.0,
                 "synottip": 400.0, "stake": 1300.0, "tipsport": 800.0}


def _demo_payload(index, row, start_ts, created_ts, pair):
    (_, sport, league, home, away, market, sel1, price1, stake1, sel2, price2, *_) = row
    stake2 = math.floor(stake1 * price1 / price2 * 2 + 0.5) / 2
    if sel1.startswith("Over "):
        canonical, outcomes = f"totals_{sel1.split()[-1]}", ("over", "under")
    elif sel1 == "Áno":
        canonical, outcomes = "btts", ("yes", "no")
    else:
        canonical, outcomes = "h2h", ("home", "away")
    legs = [
        {"bookmaker": _BOOK_NAMES[book], "family": _BOOK_NAMES[book], "book": book,
         "outcome": outcome, "price": price, "event_name": f"{home} – {away}",
         "home": home, "away": away, "competition": league, "start_at": start_ts,
         "market_name": market, "selection_name": selection, "url": None}
        for book, outcome, selection, price in zip(pair, outcomes, (sel1, sel2), (price1, price2))
    ]
    key = f"preview-demo-{index:02d}"
    demo_row = {
        "key": key, "first_seen": created_ts, "market": market, "canonical_market": canonical,
        "label": f"{home} – {away}", "sport": "soccer" if sport == "football" else sport,
        "league": league, "home": home, "away": away, "start": start_ts,
        "identity_verified": True, "settlement": "verified", "klass": CONFIRMED,
        "legs": legs, "mock": True,
    }
    return {"client_request_id": key, "allow_overdraw": True, "stakes_eur": [stake1, stake2],
            "opportunity": {"key": key, "episode": created_ts}}, demo_row


def seed_demo(store: BetStore) -> int:
    """Deterministické ukážkové záznamy (source preview-demo) cez bežné účtovníctvo."""
    if not store._demo:
        raise ValueError("Ukážkové záznamy patria len do demo databázy")
    with store._transaction(write=True) as db:
        if db.execute("SELECT 1 FROM ledger_log UNION ALL SELECT 1 FROM bets LIMIT 1").fetchone():
            return 0
        base = int(store._now())
        seed_ts = float(base - 60 * 86400)
        for book, eur in _DEMO_BALANCES.items():
            store._set_available(db, book, eur, "Začiatočné demo zostatky", seed_ts)
        for i, row in enumerate(_DEMO_ROWS):
            start_ts = float(base - row[0] * 86400 + (i % 5) * 3600)
            created_ts = start_ts - 5400
            payload, authority = _demo_payload(i + 1, row, start_ts, created_ts, _DEMO_PAIRS[i % len(_DEMO_PAIRS)])
            bet, _ = store._add(db, payload, demo_row=authority, ts=created_ts)
            store._settle(db, bet["id"], _DEMO_RESULTS[row[11]], True, ts=start_ts + 10800)
        for j, row in enumerate(_DEMO_PENDING):
            start_ts = float(base + row[0] * 86400)
            created_ts = float(base - 3600)
            payload, authority = _demo_payload(25 + j, row, start_ts, created_ts,
                                               _DEMO_PAIRS[(j + 3) % len(_DEMO_PAIRS)])
            store._add(db, payload, demo_row=authority, ts=created_ts)
        return len(_DEMO_ROWS) + len(_DEMO_PENDING)


class Ledger:
    """Osobná v2. Jediný writer, krátke transakcie bez prístupu k zberačom."""

    def __init__(self, path, *, now=lambda: time.time_ns() // 1000, backup_dir=None):
        import threading
        from .bettracker_backup_limits import ledger_writer
        from .bettracker_journal import unavailable, verify

        self._lock = threading.RLock()
        self._locks = ExitStack()
        self._db = None
        self.now = now
        self.path = Path(path).absolute()
        self.backup_dir = Path(backup_dir) if backup_dir else None
        self._day = None
        self._retry_after = 0
        self._backup = None
        self._backup_created = 0
        self._generation = self._failed_generation = None
        try:
            check_writer_path(self.path)
            self._locks.enter_context(ledger_writer(self.path))
            self._source = self.path.lstat()
            self._db = open_writer(self.path)
            verify(self._db)
            from .bettracker_schema import _upgrade_account_books
            _upgrade_account_books(self._db)
        except BaseException as exc:
            self.close()
            if isinstance(exc, Exception):
                raise unavailable() from exc
            raise

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    def close(self):
        with self._lock:
            try:
                if self._db is not None:
                    self._db.close()
            finally:
                self._db = None
                self._locks.close()

    @contextmanager
    def locked(self, *, write=False):
        from .bettracker_journal import unavailable
        with self._lock:
            db = self._db
            if db is None:
                raise unavailable()
            try:
                if write:
                    with transaction(db):
                        db.execute('PRAGMA defer_foreign_keys=ON')
                        yield db
                else:
                    yield db
            except sqlite3.IntegrityError as e:
                if e.sqlite_errorname == 'SQLITE_CONSTRAINT_UNIQUE':
                    raise BetError('external_conflict', 409, 'Záznam už existuje.') from e
                raise unavailable() from e
            except (sqlite3.Error, OSError, OverflowError) as e:
                raise unavailable() from e

    @staticmethod
    def _backup_stamp(target):
        # Aj nový WAL/SHM/žurnál zneplatní dôkaz bez zmeny súboru či digestu.
        from .bettracker_backup import (
            SQLITE_SIDECAR_SUFFIXES, STAGING_PREFIXES, _reject_symlinks, manifest_path_for, meta_path_for,
        )
        _reject_symlinks(target)
        _check_private(target.parent, is_dir=True)
        if any(p.name.endswith(SQLITE_SIDECAR_SUFFIXES) or p.name.startswith(STAGING_PREFIXES)
               for p in target.parent.iterdir()):
            raise BetError("invalid_path", 422, "Neoverené sidecary alebo nedokončená záloha.")
        return tuple((s.st_dev, s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
                     for s in (target.lstat(), manifest_path_for(target).lstat(), meta_path_for(target).lstat()))

    def _proof_generation(self):
        state = Path(str(self.path) + '.backup.json').lstat()
        dest = self.backup_dir.lstat()
        return (state.st_dev, state.st_ino, state.st_ctime_ns, state.st_mtime_ns, dest.st_dev, dest.st_ino)

    def _accept_daily(self, now, *, recheck_only):
        from .bettracker_backup import _locked_snapshot
        from .bettracker_reports import boundaries
        with _locked_snapshot(self.path, self.backup_dir, now, scheduled=True, recheck_only=recheck_only) as report:
            if report['schema_version'] != 2 or not os.path.samestat(self.path.lstat(), self._source):
                return False
            target = Path(report['backup_path'])
            stamp = self._backup_stamp(target)
            self._generation = self._proof_generation()
            self._stamp, self._backup = stamp, target
            self._backup_created = report['created_us']
            self._day = boundaries(now, 'day')[0]
            self._failed_generation = None
            self._retry_after = 0
            return True

    def backed_up(self, now):
        from .bettracker_reports import boundaries
        try:
            with self._lock:
                if not self.backup_dir or self._db is None:
                    return False
                generation = self._proof_generation()
                if generation == self._generation:
                    return (self._day == boundaries(now, 'day')[0] and self._backup_created <= now
                            and os.path.samestat(self.path.lstat(), self._source)
                            and self._backup_stamp(self._backup) == self._stamp)
                # Predeploy atomically replaces the receipt before retiring the old
                # file. Reads may recheck it immediately, never reserve or publish.
                if generation == self._failed_generation:
                    return False
                try:
                    return self._accept_daily(now, recheck_only=True)
                except BetError as exc:
                    if exc.code not in ('backup_busy', 'backup_clock'):
                        self._failed_generation = generation
                    return False
        except (OSError, BetError, sqlite3.Error, ValueError):
            return False

    def daily_backup(self, now):
        with self._lock:
            if not self.backup_dir or self.backed_up(now) or now < self._retry_after:
                return
            self._retry_after = now + 60_000_000
            try:
                if (self._db is not None and self.backup_dir.is_dir()
                        and os.path.samestat(self.path.lstat(), self._source)):
                    self._accept_daily(now, recheck_only=False)
            except BetError as exc:
                # A rejected preflight can be retried on the next maintenance tick.
                if exc.code in ('backup_busy', 'insecure_permissions'):
                    self._retry_after = 0
            except (OSError, sqlite3.Error, ValueError):
                # Neistá záloha blokuje nové riziko, nie príjem dokladov.
                return

    def report(self, filters: dict, *, as_of_us: int) -> dict:
        from .bettracker_reports import report
        with self.locked() as db, db:
            db.execute('BEGIN')
            return report(db, filters, as_of_us)

    def read(self, resource, filters=None):
        from .bettracker_views import read
        if resource == 'report':
            return self.report(filters or {}, as_of_us=self.now())
        with self.locked() as db:
            now = self.now()
            return read(
                db, resource, filters or {}, now, self.backed_up(now),
                backup_dir=self.backup_dir, active_backup=self._backup, db_path=self.path,
            )

    def lookup(self, actor, command):
        from .bettracker_commands import validate
        from .bettracker_views import replay
        digest = validate(actor, command, self.now())
        with self.locked() as db:
            return digest, replay(db, command['request_id'], digest)

    def apply(self, actor: str, command: dict, *, proof: dict | None = None) -> dict:
        from .bettracker_commands import ACCOUNT, AUTHORITY, FACT
        from .bettracker_journal import Transaction, conflict
        from .bettracker_views import replay
        from . import bettracker_recovery as recovery

        digest, result = self.lookup(actor, command)
        if result is not None:
            return result
        action, data = command['action'], command['data']
        proof = proof or {}
        error = None
        with self.locked(write=True) as db:
            authorize = proof.get('authorize')
            if authorize:
                authorize()
            result = replay(db, command['request_id'], digest)
            if result is not None:
                return result
            tx = Transaction(db, actor, command, self.now())
            tx.preflight(data)
            if action in AUTHORITY:
                from .bettracker_guided import guided, failure, check_deadline
                conflict(proof.get('request') == digest and proof.get('op') == tx.op)
                conflict(not tx.get('control', 1)['stopped'], 'stale_version')
                db.execute('SAVEPOINT authorization')
                try:
                    if not self.backed_up(tx.now):
                        raise BetError('not_actionable', 422, 'Chýba záloha.', reasons=[{'field': 'backup'}])
                    if 'error' in proof:
                        raise proof['error']
                    check_deadline(proof, tx.now)
                    detail = guided(tx, data, proof)
                    tx.finish()
                    result = self._reply(tx, detail)
                    check_deadline(proof, self.now())
                except BetError as exc:
                    db.execute('ROLLBACK TO authorization')
                    tx = Transaction(db, actor, command, tx.now)
                    tx.preflight(data)
                    failure(tx, data, exc)
                    tx.finish()
                    result = {'error': exc.code, 'status': exc.status, 'extra': exc.extra}
                    error = exc
                db.execute('RELEASE authorization')
            else:
                if action in ACCOUNT:
                    from .bettracker_accounts import apply
                    detail = apply(tx, action, data)
                elif action in FACT:
                    from .bettracker_receipts import apply
                    detail = apply(tx, action, data)
                    if tx.op and action in ('unknown', 'reject', 'not_submitted', 'correct', 'record_external', 'decision', 'accept'):
                        op = tx.get('operations', tx.op)
                        if op['origin'] == 'scanner' and (action != 'accept' or db.execute(
                              "SELECT 1 FROM tickets WHERE op=? AND submission='accepted' AND "
                              '(accepted_odds<>planned_odds OR accepted_minor<>planned_minor)', (tx.op,)).fetchone()):
                            recovery.revoke(tx, tx.op, action)
                elif action in ('stop', 'resume'):
                    detail = recovery.control(tx, data)
                elif action == 'resolve_review':
                    detail = recovery.resolve(tx, data)
                elif action == 'close':
                    detail = recovery.close(tx)
                else:
                    from .bettracker_guided import prepared
                    detail = prepared(tx, data)
                tx.finish()
                result = self._reply(tx, detail)
            db.execute('INSERT INTO commands VALUES(?,?,?,?,?)', (tx.request_id, actor, digest, tx.now, _json(result)))
            if authorize:
                authorize()
        if error:
            raise error
        return result

    def _reply(self, tx, detail):
        from .bettracker_views import operation, last_seq
        ctl = tx.get('control', 1)
        versions = {'control': ctl['version'], 'accounts': {}}
        detail = dict(detail or {})
        for name, table, ident in [('op', 'operations', tx.op), ('ticket', 'tickets', tx.ticket), ('account', 'accounts', tx.account)]:
            if ident:
                detail[name] = ident
                if name != 'account':
                    versions[name] = tx.get(table, ident)['version']
        for acc in tx.touched['accounts'] | ({tx.account} if tx.account else set()):
            versions['accounts'][acc] = tx.get('accounts', acc)['version']
        summary = {'last_seq': last_seq(tx.db)}
        state, actions = None, []
        if tx.op:
            op = operation(tx.db, tx.op, tx.now, ctl['stopped'] or not self.backed_up(tx.now))
            state, actions = op['state'], op['allowed_actions']
            summary.update(exposure=op['exposure'], reviews=op['reviews'])
        return dict(request_id=tx.request_id, duplicate=False, versions=versions, state=state,
                    allowed_actions=actions, summary=summary, detail=detail)
