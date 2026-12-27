"""BetTracker v2: prísna STRICT schéma, offline migrácia z v1 a overené zálohy.

Jediná zodpovednosť modulu: DDL v2, `migrate`, `backup` a `restore`.
Zámok a denné zálohovanie mimo repozitára zabezpečuje Ledger.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import uuid
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .bettracker_store import (
    BOOK_KEYS, V2_BOOK_KEYS, BetError, BetStore, _APPLICATION_ID, _MIGRATION, _connect_rw, _uri,
    _exact_cents, _invalid, _json, _legacy_float, _is_num, transaction,
)

APP_ID = _APPLICATION_ID[False]          # 0x42545452 "BTTR"
DEMO_APP_ID = _APPLICATION_ID[True]      # 0x4254444D — nikdy nemigrovať
LEGACY_TABLES = ("legacy_balances", "legacy_bets", "legacy_ledger_log", "legacy_migrations")
_HASH_RE = re.compile(r"\A[0-9a-f]{64}\Z")
# Systémové symlinky macOS; akýkoľvek iný symlink (alebo iný cieľ) sa odmieta.
_DARWIN_SYSTEM_SYMLINKS = (
    {Path("/tmp"): "private/tmp", Path("/var"): "private/var"}
    if sys.platform == "darwin"
    else {}
)


def _conflict(message):
    return BetError("migration_conflict", 409, message)


def _not_found(message):
    return BetError("not_found", 404, message)


# --------------------------------------------------------------------- DDL v2
_DDL = (
    """CREATE TABLE control (id INTEGER PRIMARY KEY CHECK (id = 1),
        stopped INTEGER NOT NULL CHECK (stopped IN (0, 1)),
        version INTEGER NOT NULL CHECK (version >= 0),
        restore_pending INTEGER NOT NULL CHECK (restore_pending IN (0, 1))) STRICT""",
    f"""CREATE TABLE accounts (id TEXT PRIMARY KEY CHECK (length(id) > 0),
        book TEXT NOT NULL CHECK (book IN ({",".join(repr(b) for b in V2_BOOK_KEYS)})),
        alias TEXT NOT NULL CHECK (length(alias) > 0), currency TEXT NOT NULL CHECK (length(currency) > 0),
        scale INTEGER NOT NULL CHECK (scale >= 0),
        status TEXT NOT NULL CHECK (status IN ('active', 'paused', 'restricted', 'reconcile', 'closed')),
        version INTEGER NOT NULL CHECK (version >= 0), reconciled_us INTEGER,
        UNIQUE (book, alias, currency)) STRICT""",
    """CREATE TABLE policies (account TEXT NOT NULL REFERENCES accounts(id) ON DELETE RESTRICT,
        rev INTEGER NOT NULL CHECK (rev >= 0), effective_us INTEGER NOT NULL,
        rules TEXT NOT NULL CHECK (json_valid(rules)), PRIMARY KEY (account, rev)) STRICT""",
    """CREATE TABLE operations (id TEXT PRIMARY KEY CHECK (length(id) > 0),
        origin TEXT NOT NULL CHECK (origin IN ('scanner', 'legacy', 'external')),
        key TEXT, scanner_first_seen REAL, inspector_since REAL,
        parent TEXT REFERENCES operations(id) ON DELETE RESTRICT, fingerprint TEXT,
        state TEXT NOT NULL CHECK (state IN ('selected', 'risk_passed', 'allocated', 'reserved',
            'preparing', 'all_prepared', 'awaiting_manual', 'submitting', 'partially_submitted',
            'all_accepted', 'submission_unknown', 'submission_rejected', 'recovery_required',
            'partially_refunded', 'fully_refunded', 'fully_settled', 'closed', 'abandoned')),
        version INTEGER NOT NULL CHECK (version >= 0), created_us INTEGER NOT NULL,
        approved_plan INTEGER, snapshot TEXT NOT NULL CHECK (json_valid(snapshot)),
        closed_us INTEGER) STRICT""",
    """CREATE TABLE plans (op TEXT NOT NULL REFERENCES operations(id) ON DELETE RESTRICT,
        rev INTEGER NOT NULL CHECK (rev >= 0), created_us INTEGER NOT NULL,
        deadline_us INTEGER NOT NULL, consent_hash TEXT NOT NULL CHECK (length(consent_hash) = 64),
        rules TEXT NOT NULL CHECK (json_valid(rules)), allocation TEXT NOT NULL CHECK (json_valid(allocation)),
        scenarios TEXT NOT NULL CHECK (json_valid(scenarios)), sequence TEXT NOT NULL CHECK (json_valid(sequence)),
        PRIMARY KEY (op, rev)) STRICT""",
    """CREATE TABLE tickets (id TEXT PRIMARY KEY CHECK (length(id) > 0),
        op TEXT NOT NULL REFERENCES operations(id) ON DELETE RESTRICT,
        ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
        account TEXT NOT NULL REFERENCES accounts(id) ON DELETE RESTRICT, plan_rev INTEGER,
        native TEXT NOT NULL CHECK (json_valid(native)),
        planned_minor INTEGER CHECK (planned_minor IS NULL OR planned_minor > 0),
        planned_odds TEXT, submission TEXT NOT NULL CHECK (submission IN ('planned', 'preparing',
            'prepared', 'awaiting_manual', 'prepare_failed', 'intent_recorded', 'attempted',
            'unknown', 'accepted', 'rejected', 'not_submitted', 'legacy_unverified')),
        result TEXT NOT NULL CHECK (result IN ('none', 'open', 'won', 'lost', 'cancelled',
            'void', 'refunded', 'cash_out', 'mixed')),
        prepare_id TEXT UNIQUE REFERENCES commands(request_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED,
        external_id TEXT, submitted_us INTEGER,
        accepted_us INTEGER, accepted_minor INTEGER CHECK (accepted_minor IS NULL OR accepted_minor > 0),
        accepted_odds TEXT, decided_us INTEGER, version INTEGER NOT NULL CHECK (version >= 0),
        UNIQUE (op, ordinal), FOREIGN KEY (op, plan_rev) REFERENCES plans(op, rev) ON DELETE RESTRICT,
        CHECK (planned_odds IS NULL OR (length(planned_odds) > 0 AND planned_odds NOT LIKE '%e%'
            AND planned_odds NOT LIKE '%E%' AND CAST(planned_odds AS REAL) > 1)),
        CHECK (accepted_odds IS NULL OR (length(accepted_odds) > 0 AND accepted_odds NOT LIKE '%e%'
            AND accepted_odds NOT LIKE '%E%' AND CAST(accepted_odds AS REAL) > 1))) STRICT""",
    """CREATE TABLE holds (ticket TEXT PRIMARY KEY REFERENCES tickets(id) ON DELETE RESTRICT,
        kind TEXT NOT NULL CHECK (kind IN ('reserved', 'visible', 'intent', 'unknown', 'unknown_upper', 'legacy_unknown')),
        amount INTEGER NOT NULL CHECK (amount > 0), created_us INTEGER NOT NULL,
        deadline_us INTEGER) STRICT""",
    """CREATE TABLE attempts (id TEXT PRIMARY KEY CHECK (length(id) > 0),
        ticket TEXT NOT NULL UNIQUE REFERENCES tickets(id) ON DELETE RESTRICT,
        intent_us INTEGER NOT NULL, submitted_us INTEGER,
        declared_minor INTEGER CHECK (declared_minor IS NULL OR declared_minor > 0),
        declared_odds TEXT, upper_minor INTEGER CHECK (upper_minor IS NULL OR upper_minor > 0),
        intent_until_us INTEGER, attempted_minor INTEGER CHECK (attempted_minor IS NULL OR attempted_minor > 0),
        decided_us INTEGER, proof_hash TEXT NOT NULL CHECK (length(proof_hash) = 64),
        provider_state TEXT) STRICT""",
    """CREATE TABLE commands (request_id TEXT PRIMARY KEY CHECK (length(request_id) > 0),
        actor TEXT NOT NULL CHECK (length(actor) > 0),
        digest TEXT NOT NULL CHECK (length(digest) = 64), committed_us INTEGER NOT NULL,
        reply TEXT NOT NULL CHECK (json_valid(reply))) STRICT""",
    """CREATE TABLE events (seq INTEGER PRIMARY KEY, event_id TEXT NOT NULL UNIQUE CHECK (length(event_id) > 0),
        request_id TEXT NOT NULL REFERENCES commands(request_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED,
        n INTEGER NOT NULL CHECK (n >= 0), kind TEXT NOT NULL CHECK (length(kind) > 0),
        actor TEXT NOT NULL CHECK (length(actor) > 0),
        op TEXT REFERENCES operations(id) ON DELETE RESTRICT,
        ticket TEXT REFERENCES tickets(id) ON DELETE RESTRICT,
        account TEXT REFERENCES accounts(id) ON DELETE RESTRICT,
        effective_us INTEGER NOT NULL, recorded_us INTEGER NOT NULL,
        evidence TEXT NOT NULL CHECK (json_valid(evidence)), data TEXT NOT NULL CHECK (json_valid(data)),
        reverses INTEGER UNIQUE REFERENCES events(seq) ON DELETE RESTRICT,
        UNIQUE (request_id, n)) STRICT""",
    """CREATE TABLE entries (seq INTEGER NOT NULL REFERENCES events(seq) ON DELETE RESTRICT,
        line INTEGER NOT NULL CHECK (line >= 0),
        account TEXT NOT NULL REFERENCES accounts(id) ON DELETE RESTRICT,
        ticket TEXT REFERENCES tickets(id) ON DELETE RESTRICT, kind TEXT NOT NULL CHECK (length(kind) > 0),
        cash INTEGER NOT NULL, held INTEGER NOT NULL, open_cost INTEGER NOT NULL,
        turnover INTEGER NOT NULL, settled_cost INTEGER NOT NULL, pnl INTEGER NOT NULL,
        PRIMARY KEY (seq, line)) STRICT""",
    """CREATE TABLE reviews (id TEXT PRIMARY KEY CHECK (length(id) > 0),
        op TEXT REFERENCES operations(id) ON DELETE RESTRICT,
        ticket TEXT REFERENCES tickets(id) ON DELETE RESTRICT,
        account TEXT REFERENCES accounts(id) ON DELETE RESTRICT,
        reason TEXT NOT NULL CHECK (length(reason) > 0),
        opened_seq INTEGER NOT NULL REFERENCES events(seq) ON DELETE RESTRICT,
        resolved_seq INTEGER REFERENCES events(seq) ON DELETE RESTRICT,
        due_us INTEGER,
        CHECK (op IS NOT NULL OR ticket IS NOT NULL OR account IS NOT NULL)) STRICT""",
    """CREATE TABLE payments (account TEXT NOT NULL REFERENCES accounts(id) ON DELETE RESTRICT,
        reference TEXT NOT NULL CHECK (length(reference) > 0),
        decision_seq INTEGER UNIQUE REFERENCES events(seq) ON DELETE RESTRICT,
        event_seq INTEGER NOT NULL UNIQUE REFERENCES events(seq) ON DELETE RESTRICT,
        PRIMARY KEY (account, reference)) STRICT""",
    """CREATE TABLE legacy_map (bet_id TEXT NOT NULL, ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
        ticket TEXT NOT NULL UNIQUE REFERENCES tickets(id) ON DELETE RESTRICT,
        status TEXT NOT NULL CHECK (status IN ('unreviewed', 'confirmed', 'excluded')),
        PRIMARY KEY (bet_id, ordinal)) STRICT""",
    """CREATE TABLE migration_receipt (id INTEGER PRIMARY KEY CHECK (id = 1),
        source_kind TEXT NOT NULL CHECK (source_kind IN ('empty', 'json', 'sqlite')),
        source_sha256 TEXT NOT NULL CHECK (length(source_sha256) = 64),
        created_us INTEGER NOT NULL, report TEXT NOT NULL CHECK (json_valid(report)),
        report_sha256 TEXT NOT NULL CHECK (length(report_sha256) = 64)) STRICT""",
    # zachované originálne tabuľky v1 (iba na čítanie) — bez STRICT, typy ako v1
    """CREATE TABLE legacy_balances (book TEXT PRIMARY KEY, balance_cents INTEGER NOT NULL,
        reserved_cents INTEGER NOT NULL CHECK (reserved_cents >= 0), updated_at REAL NOT NULL)""",
    """CREATE TABLE legacy_bets (seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE,
        request_id TEXT, request_hash TEXT, key TEXT NOT NULL, episode REAL, data TEXT NOT NULL)""",
    """CREATE TABLE legacy_ledger_log (seq INTEGER PRIMARY KEY, ts REAL NOT NULL, book TEXT NOT NULL,
        kind TEXT NOT NULL, delta_cents INTEGER NOT NULL, reserved_delta_cents INTEGER NOT NULL,
        balance_after_cents INTEGER NOT NULL, bet_id TEXT, note TEXT)""",
    "CREATE TABLE legacy_migrations (id TEXT PRIMARY KEY, sha256 TEXT NOT NULL)",
    "CREATE INDEX legacy_bets_request ON legacy_bets(request_id)",
    "CREATE INDEX legacy_bets_episode ON legacy_bets(key, episode)",
    # indexy §4
    "CREATE UNIQUE INDEX tickets_external ON tickets(account, external_id) WHERE external_id IS NOT NULL",
    "CREATE UNIQUE INDEX operations_key_episode ON operations(key, scanner_first_seen) "
    "WHERE origin = 'scanner' AND state <> 'abandoned'",
    "CREATE UNIQUE INDEX operations_fingerprint ON operations(fingerprint) "
    "WHERE origin = 'scanner' AND closed_us IS NULL",
    "CREATE INDEX tickets_account_accepted ON tickets(account, accepted_us)",
    "CREATE INDEX tickets_op_state ON tickets(op, submission, result)",
    "CREATE INDEX entries_account_seq ON entries(account, seq)",
    "CREATE INDEX events_effective_seq ON events(effective_us, seq)",
    "CREATE INDEX events_ticket_seq ON events(ticket, seq)",
    "CREATE INDEX reviews_due ON reviews(due_us) WHERE resolved_seq IS NULL",
)

_LEGACY_DDL = _DDL[14:18]
_LEGACY_INDEXES = _DDL[18:20]
_V2_DDL = _DDL[:14]
_INDEX_DDL = _DDL[20:]

# Insert-only denník (§4): žiadny UPDATE/DELETE na commitnutých riadkoch.
# legacy_map.status smie Main meniť (unreviewed->confirmed/excluded), preto
# pre legacy_map platia triggery len na DELETE a UPDATE okrem statusu.
_IMMUTABLE_TABLES = ("commands", "events", "entries", "policies", "plans",
                     "migration_receipt", "legacy_balances", "legacy_bets",
                     "legacy_ledger_log", "legacy_migrations")
_TRIGGER_DDL = tuple(
    stmt for table in _IMMUTABLE_TABLES for stmt in (
        f"CREATE TRIGGER {table}_no_update BEFORE UPDATE ON {table} "
        f"BEGIN SELECT RAISE(ABORT, '{table} je insert-only'); END",
        f"CREATE TRIGGER {table}_no_delete BEFORE DELETE ON {table} "
        f"BEGIN SELECT RAISE(ABORT, '{table} je insert-only'); END",
    )) + (
    "CREATE TRIGGER legacy_map_no_delete BEFORE DELETE ON legacy_map "
    "BEGIN SELECT RAISE(ABORT, 'legacy_map je insert-only'); END",
    "CREATE TRIGGER legacy_map_no_mutate BEFORE UPDATE ON legacy_map "
    "WHEN NEW.bet_id IS NOT OLD.bet_id OR NEW.ordinal IS NOT OLD.ordinal "
    "OR NEW.ticket IS NOT OLD.ticket "
    "BEGIN SELECT RAISE(ABORT, 'legacy_map je insert-only okrem statusu'); END",
)


def _upgrade_account_books(db):
    """Accept only exact earlier V2 schemas with a shorter bookmaker list."""
    ddl = _V2_DDL[1]
    sql, = db.execute("SELECT sql FROM sqlite_schema WHERE name='accounts'").fetchone()
    if sql == ddl:
        return
    keys = ",".join(map(repr, V2_BOOK_KEYS))
    compatible = any(sql == ddl.replace(keys, ",".join(map(repr, V2_BOOK_KEYS[:n])))
                     for n in range(len(BOOK_KEYS), len(V2_BOOK_KEYS)))
    if not compatible or db.execute(
        "SELECT 1 FROM sqlite_schema WHERE tbl_name='accounts' AND type!='table' AND sql IS NOT NULL"
    ).fetchone():
        raise _conflict("Neznáma schéma účtov BetTrackera")
    # SQLite cannot alter a CHECK in place. Keep child keys and the journal intact.
    db.execute("PRAGMA foreign_keys = OFF")
    try:
        with transaction(db):
            db.execute("CREATE TEMP TABLE saved_accounts AS SELECT * FROM accounts")
            db.execute("DROP TABLE accounts")
            db.execute(ddl)
            db.execute("INSERT INTO accounts SELECT * FROM saved_accounts")
            db.execute("DROP TABLE temp.saved_accounts")
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise _conflict("Neplatné väzby účtov BetTrackera")
    finally:
        db.execute("PRAGMA foreign_keys = ON")
    if db.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise _conflict("Kontrola väzieb účtov nie je aktívna")


def _check_sqlite():
    version = tuple(int(p) for p in sqlite3.sqlite_version.split(".")[:3])
    if version < (3, 37, 0):
        raise BetError("unavailable", 503, f"SQLite {sqlite3.sqlite_version} nepodporuje STRICT tabuľky")
    probe = sqlite3.connect(":memory:")
    try:
        probe.execute("CREATE TABLE t (x TEXT) STRICT")
    except sqlite3.Error as exc:
        raise BetError("unavailable", 503, "SQLite bez podpory STRICT/JSON") from exc
    finally:
        probe.close()

def _checkpoint_truncate(db) -> None:
    """Explicitný WAL checkpoint pred publikovaním; busy alebo nedočiarknutie = chyba."""
    busy, log, checkpointed = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if busy or log != checkpointed:
        raise _invalid(f"WAL checkpoint zlyhal (busy={busy}, log={log}, checkpointed={checkpointed})")


def _fsync_file(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _is_allowed_system_symlink(path: Path) -> bool:
    expected = _DARWIN_SYSTEM_SYMLINKS.get(path)
    if expected is None:
        return False
    try:
        return os.readlink(path) == expected
    except OSError:
        return False


def _reject_symlink_components(path: Path) -> None:
    cur = Path(path).absolute()
    while True:
        if cur.is_symlink() and not _is_allowed_system_symlink(cur):
            raise _conflict(f"Komponent cesty {cur} nesmie byť symlink")
        if cur.parent == cur:
            break
        cur = cur.parent


def _ensure_private_dir(parent: Path) -> None:
    """Vytvor adresár 0700 len pre offline tvorbu; existujúci nesmie byť voľnejší."""
    _reject_symlink_components(Path(parent))
    if parent.exists():
        if not parent.is_dir():
            raise _conflict("Adresár cieľa musí byť regulárny adresár")
        st = parent.stat()
        if st.st_uid != os.getuid() or st.st_mode & 0o777 != 0o700:
            raise _conflict(f"Adresár cieľa {parent} musí patriť používateľovi a mať práva presne 0700")
        return
    parent.mkdir(parents=True, exist_ok=True)
    os.chmod(parent, 0o700)
    _reject_symlink_components(Path(parent))


def _private_tmp(parent):
    _ensure_private_dir(Path(parent))
    fd, name = tempfile.mkstemp(prefix=".bt-migrate-", suffix=".partial", dir=parent)
    os.close(fd)
    tmp = Path(name)
    tmp.chmod(0o600)
    return tmp


def _check_target_path(target, *, create_parent=True):
    target = Path(target)
    _reject_symlink_components(target)
    if create_parent:
        _ensure_private_dir(target.parent)
    elif not target.parent.is_dir():
        raise _conflict("Adresár cieľa migrácie musí existovať bez symlinku")
    return target


def _read_v2_receipt(db):
    """Vráti (source_sha256, report_dict) ak je db platnú v2 s receiptom, inak None."""
    try:
        creds = (db.execute("PRAGMA application_id").fetchone()[0],
                 db.execute("PRAGMA user_version").fetchone()[0])
    except sqlite3.Error:
        return None
    if creds != (APP_ID, 2):
        return None
    try:
        row = db.execute("SELECT source_sha256, report, report_sha256 FROM migration_receipt WHERE id = 1").fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    source_sha, report_text, report_sha = row
    if hashlib.sha256(report_text.encode()).hexdigest() != report_sha:
        return None
    try:
        report = json.loads(report_text)
    except ValueError:
        return None
    if not isinstance(report, dict) or report.get("source_sha256") != source_sha:
        return None
    return source_sha, report


def _matching_existing(target, source_sha):
    """Existujúci cieľ: iba zhoda vstupu + platný receipt → pôvodný report."""
    if not target.exists():
        return None
    if target.is_symlink() or target.is_dir():
        raise _conflict(f"Cieľ {target.name} už existuje a nie je v2 databázou z rovnakého vstupu")
    try:
        db = sqlite3.connect(_uri(Path(target), "ro"), uri=True, timeout=2)
    except sqlite3.Error as exc:
        raise _conflict("Existujúci cieľ sa nedá otvoriť na čítanie") from exc
    try:
        db.row_factory = sqlite3.Row
        try:
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise _conflict("Existujúci cieľ nesplní integrity_check")
            if db.execute("PRAGMA foreign_key_check").fetchall():
                raise _conflict("Existujúci cieľ nesplní foreign_key_check")
        except sqlite3.Error as exc:
            raise _conflict("Existujúci cieľ nie je platná SQLite databáza") from exc
        found = _read_v2_receipt(db)
    finally:
        db.close()
    if found is None or found[0] != source_sha:
        raise _conflict("Existujúci cieľ nepochádza z rovnakého vstupu; nič neprepisujem")
    return found[1]


def _validate_decimals(value, path, errors):
    if isinstance(value, float):
        if value <= 0 or Decimal(str(value)) <= 1:
            errors.append(f"{path}: kurz musí byť > 1")
    elif isinstance(value, bool) or not isinstance(value, (int, str)):
        errors.append(f"{path}: neplatný kurz")
    else:
        try:
            dec = Decimal(str(value))
        except InvalidOperation:
            errors.append(f"{path}: neplatný kurz")
            return
        if not dec.is_finite() or dec <= 1:
            errors.append(f"{path}: kurz musí byť > 1")
        if "e" in str(value).lower():
            errors.append(f"{path}: kurz bez exponentu")


def _canonical_odds(value):
    dec = Decimal(str(value))
    text = format(dec.normalize(), "f")
    return text


def _validate_legacy(rows, *, demo=False):
    """Spoločný validátor v1 obsahu (z BetStore._import_json vyčlenená kontrola).

    rows: {"balances": {book: {balance_cents,reserved_cents,updated_at}},
           "bets": [data dict...], "log": [{ts,book,kind,delta_cents,reserved_delta_cents,
           balance_after_cents,bet_id,note}...]} — všetky sumy už v centoch.
    """
    balances, bets, log = rows["balances"], rows["bets"], rows["log"]
    if set(balances) != set(BOOK_KEYS):
        raise _invalid("Vstup neobsahuje všetkých šesť stávkoviek")
    if not demo:
        for bet in bets:
            if bet.get("source") == "preview-demo" or (bet["opportunity"].get("raw") or {}).get("mock"):
                raise _invalid("Ukážkovú evidenciu možno migrovať iba do demo databázy")
    reserved = dict.fromkeys(BOOK_KEYS, 0)
    expected = {}
    for bet in bets:
        bet_id, status = bet["id"], bet["status"]
        if status not in ("pending", "settled", "cancelled"):
            raise _invalid("Neznámy stav tiketu v pôvodnej knihe")
        by_leg, net = {}, {}
        for idx, leg in enumerate(bet["legs"]):
            book = leg["book"]
            stake = leg["_stake_cents"]
            if book not in reserved or stake == 0:
                raise _invalid("Neplatný vklad nohy v pôvodnej knihe")
            by_leg[book] = by_leg.get(book, 0) + stake
            payout = leg["_payout_cents"]
            result, actual = leg["result"], leg["_actual_cents"]
            if status == "settled":
                if result not in ("won", "lost", "void"):
                    raise _invalid("Neplatný výsledok nohy v pôvodnej knihe")
                expected_payout = {"won": payout, "void": stake, "lost": 0}[result]
                if actual != expected_payout and not (result == "won" and leg.get("actual_payout_manual") is True):
                    raise _invalid("Skutočná výplata nezodpovedá výsledku nohy v pôvodnej knihe")
                net[book] = net.get(book, 0) + actual - stake
            elif result is not None or leg.get("actual_payout_eur") is not None:
                raise _invalid("Nevyhodnotený tiket má výsledok nohy v pôvodnej knihe")
        if by_leg != {k: v for k, v in bet["_reserved_cents"].items()}:
            raise _invalid("Rezervácia tiketu nezodpovedá vkladom v pôvodnej knihe")
        if not by_leg or sum(by_leg.values()) != bet["_total_cents"]:
            raise _invalid("Celkový vklad tiketu nezodpovedá nohám v pôvodnej knihe")
        if status == "settled":
            profit = sum(net.values())
            result = ("void" if all(leg["result"] == "void" for leg in bet["legs"])
                      else "won" if profit > 0 else "lost" if profit < 0 else "even")
            if bet["_profit_cents"] != profit or bet["result"] != result:
                raise _invalid("Výsledok tiketu nezodpovedá nohám v pôvodnej knihe")
        elif any(bet[name] is not None for name in ("settled_at", "actual_profit_eur", "result")):
            raise _invalid("Nevyhodnotený tiket má výsledok v pôvodnej knihe")
        for book, stake in by_leg.items():
            expected[bet_id, book, "reserve"] = (0, stake, bet["created_at"])
            if status == "pending":
                reserved[book] += stake
            elif status == "settled":
                expected[bet_id, book, "settle"] = (net[book], -stake, bet["settled_at"])
            else:
                expected[bet_id, book, "cancel"] = (0, -stake, bet["cancelled_at"])
    totals = {}
    for book, bal in balances.items():
        total = totals[book] = bal["balance_cents"]
        held = bal["reserved_cents"]
        if reserved[book] != held or total - held != bal["_available_cents"]:
            raise _invalid(f"Nesedia rezervácie v pôvodnej knihe: {book}")
    running = dict.fromkeys(BOOK_KEYS, 0)
    held_by_log = running.copy()
    # log rekonštruovať od nuly podľa seq ASC (poradie riadkov v `log` už je seq poradie)
    for item in log:
        book, kind, bet_id, ts = item["book"], item["kind"], item["bet_id"], item["ts"]
        if book not in running:
            raise _invalid("Neznáma stávkovka v pôvodnom audite")
        delta, held_delta = item["delta_cents"], item["reserved_delta_cents"]
        if kind == "manual":
            if bet_id is not None or held_delta != 0:
                raise _invalid("Ručný pohyb v pôvodnom audite nesmie zasiahnuť rezerváciu")
        elif ((kind != "reserve" and (bet_id, book, "reserve") in expected)
              or expected.pop((bet_id, book, kind), None) != (delta, held_delta, ts)):
            raise _invalid(f"Pohyb v pôvodnom audite nezodpovedá tiketu: {bet_id}, {book}, {kind}")
        running[book] += delta
        held_by_log[book] += held_delta
        if running[book] != item["balance_after_cents"] or held_by_log[book] < 0:
            raise _invalid(f"Nesedí pôvodný audit zostatku: {book}")
    if expected:
        raise _invalid("V pôvodnom audite chýbajú pohyby tiketu")
    if held_by_log != reserved or running != totals:
        raise _invalid("Saldo pôvodného auditu nesedí so zostatkami")
    return {"reserved": reserved, "totals": totals}


def _normalize_bet(bet):
    """Doplní centové polia očakávané validátorom z EUR hodnôt (JSON cesta)."""
    out = dict(bet)
    out["_reserved_cents"] = {k: _exact_cents(v) for k, v in bet["reserved"].items()}
    out["_total_cents"] = _exact_cents(bet["total_stake_eur"])
    out["_profit_cents"] = (None if bet.get("actual_profit_eur") is None
                            else _exact_cents(bet["actual_profit_eur"], signed=True))
    legs = []
    for leg in bet["legs"]:
        item = dict(leg)
        item["_stake_cents"] = _exact_cents(leg["stake_eur"])
        item["_payout_cents"] = _exact_cents(leg["payout_eur"])
        item["_actual_cents"] = (None if leg.get("actual_payout_eur") is None
                                 else _exact_cents(leg["actual_payout_eur"]))
        legs.append(item)
    out["legs"] = legs
    return out


def _rows_from_json(data):
    balances = {}
    for book, bal in data["balances"].items():
        balances[book] = {"balance_cents": _exact_cents(bal["balance_eur"], signed=True),
                          "reserved_cents": _exact_cents(bal["reserved_eur"]),
                          "_available_cents": _exact_cents(bal["available_eur"], signed=True),
                          "updated_at": bal["updated_at"]}
    bets = [_normalize_bet(bet) for bet in data["bets"]]
    log = [{"ts": item["ts"], "book": item["book"], "kind": item["kind"],
            "delta_cents": _exact_cents(item["delta_eur"], signed=True),
            "reserved_delta_cents": _exact_cents(item["reserved_delta_eur"], signed=True),
            "balance_after_cents": _exact_cents(item["balance_after"], signed=True),
            "bet_id": item["bet_id"], "note": item["note"]} for item in data["log"]]
    return {"balances": balances, "bets": bets, "log": log}


def _rows_from_sqlite(db):
    balances = {}
    for book, total, held, updated in db.execute(
            "SELECT book,balance_cents,reserved_cents,updated_at FROM balances ORDER BY book"):
        balances[book] = {"balance_cents": total, "reserved_cents": held,
                          "_available_cents": total - held, "updated_at": updated}
    bets = []
    for bet_id_col, request_col, key_col, episode_col, data_text in db.execute(
            "SELECT id,request_id,key,episode,data FROM bets ORDER BY seq"):
        bet = json.loads(data_text)
        opp = bet.get("opportunity") or {}
        if (bet_id_col != bet.get("id") or key_col != opp.get("key")
                or episode_col != opp.get("episode")
                or (request_col is not None and request_col != bet.get("client_request_id"))):
            raise _invalid("Stĺpce bets(id,key,episode) nesedia s data JSON")
        bets.append(_normalize_bet(bet))
    log = [{"ts": ts, "book": book, "kind": kind, "delta_cents": delta,
            "reserved_delta_cents": held_delta, "balance_after_cents": after,
            "bet_id": bet_id, "note": note}
           for ts, book, kind, delta, held_delta, after, bet_id, note in db.execute(
               "SELECT ts,book,kind,delta_cents,reserved_delta_cents,balance_after_cents,bet_id,note "
               "FROM ledger_log ORDER BY seq ASC")]
    return {"balances": balances, "bets": bets, "log": log}


def _source_sha_sqlite(db):
    payload = {
        "application_id": db.execute("PRAGMA application_id").fetchone()[0],
        "user_version": db.execute("PRAGMA user_version").fetchone()[0],
        "balances": [list(r) for r in db.execute(
            "SELECT book,balance_cents,reserved_cents,updated_at FROM balances ORDER BY book")],
        "bets": [list(r) for r in db.execute(
            "SELECT seq,id,request_id,request_hash,key,episode,data FROM bets ORDER BY seq")],
        "ledger_log": [list(r) for r in db.execute(
            "SELECT seq,ts,book,kind,delta_cents,reserved_delta_cents,balance_after_cents,bet_id,note "
            "FROM ledger_log ORDER BY seq")],
        "migrations": [list(r) for r in db.execute("SELECT id,sha256 FROM migrations ORDER BY id")],
    }
    return hashlib.sha256(_json(payload).encode()).hexdigest(), payload["balances"], payload["bets"], payload["ledger_log"], payload["migrations"]


def _load_source(source, *, standalone=False):
    """Vráti (kind, sha256, rows, legacy_payload|None). Zdroj sa nikdy nemení."""
    if source is None:
        return "empty", hashlib.sha256(b"").hexdigest(), None, None
    source = Path(source)
    if source.is_symlink():
        raise _conflict("Zdroj migrácie nesmie byť symlink")
    if not source.exists() or not source.is_file():
        raise _not_found(f"Vstupný súbor migrácie sa nenašiel: {source.name}")
    if source.suffix == ".json":
        raw = source.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        try:
            data = json.loads(raw, parse_float=_legacy_float)
            if set(data["balances"]) != set(BOOK_KEYS) or not isinstance(data["bets"], list) \
                    or not isinstance(data["log"], list):
                raise ValueError("Neplatný formát pôvodného BetTrackera")
        except BetError:
            raise
        except Exception as exc:
            raise _invalid(f"Neplatný JSON vstup migrácie: {exc}") from exc
        rows = _rows_from_json(data)
        _validate_legacy(rows)
        # kontrolovaný import raz do dočasnej v1 (dôkaz parity s BetStore);
        # digest overíme priamo z dočasnej DB, nie druhým čítaním zdroja.
        with tempfile.TemporaryDirectory() as td:
            tmp_v1 = Path(td) / "v1.sqlite3"
            BetStore(tmp_v1, now=lambda: 0.0, legacy_path=source)
            chk = sqlite3.connect(_uri(tmp_v1, "ro"), uri=True, timeout=2)
            try:
                mig = chk.execute(
                    "SELECT sha256 FROM migrations WHERE id=?", (_MIGRATION,)).fetchone()
            finally:
                chk.close()
            if mig is None or mig[0] != digest:
                raise _invalid("Dočasný v1 import nesedí s digestom JSON vstupu")
        return "json", digest, rows, (raw, data)
    # SQLite cesta: otvorenie iba na čítanie, overenie identity a integrity
    uri = _uri(source, "ro")
    if standalone:
        _reject_sidecar_files(source)
        uri += "&immutable=1"
    try:
        db = sqlite3.connect(uri, uri=True, timeout=2)
    except sqlite3.Error as exc:
        raise _invalid("Vstupný súbor nie je čitateľná SQLite databáza") from exc
    try:
        try:
            app_id = db.execute("PRAGMA application_id").fetchone()[0]
            version = db.execute("PRAGMA user_version").fetchone()[0]
        except sqlite3.Error as exc:
            raise _invalid("Vstupný súbor nie je platná SQLite databáza") from exc
        if app_id == DEMO_APP_ID:
            raise _invalid("Demo databázu BetTrackera nemožno migrovať")
        if (app_id, version) != (APP_ID, 1):
            raise _invalid("Vstup nie je osobná databáza BetTrackera v1 (application_id/user_version)")
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise _invalid("Vstupný súbor nesplní integrita")
        if db.execute("PRAGMA foreign_key_check").fetchall():
            raise _invalid("Vstupný súbor porušuje cudzie kľúče")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"balances", "bets", "ledger_log", "migrations"} <= tables:
            raise _invalid("Vstupnej databáze chýbajú tabuľky v1")
        db.execute("BEGIN")
        try:
            sha, balances_raw, bets_raw, log_raw, migrations_raw = _source_sha_sqlite(db)
            rows = _rows_from_sqlite(db)
        finally:
            db.execute("ROLLBACK")
    finally:
        db.close()
    _validate_legacy(rows)
    legacy_payload = (balances_raw, bets_raw, log_raw, migrations_raw)
    return "sqlite", sha, rows, legacy_payload


def _insert_legacy(db, kind, rows, legacy_payload, source):
    if kind == "empty":
        for book in BOOK_KEYS:
            db.execute("INSERT INTO legacy_balances VALUES (?,?,?,?)", (book, 0, 0, 0.0))
        return
    if kind == "json":
        raw, data = legacy_payload
        digest = hashlib.sha256(raw).hexdigest()
        for book in BOOK_KEYS:
            bal = data["balances"][book]
            db.execute("INSERT INTO legacy_balances VALUES (?,?,?,?)",
                       (book, _exact_cents(bal["balance_eur"], signed=True),
                        _exact_cents(bal["reserved_eur"]), bal["updated_at"]))
        for bet in data["bets"]:
            opp = bet["opportunity"]
            db.execute("INSERT INTO legacy_bets (id,request_id,request_hash,key,episode,data) VALUES (?,?,?,?,?,?)",
                       (bet["id"], bet.get("client_request_id"), None, opp["key"], opp.get("episode"), _json(bet)))
        for item in data["log"]:
            db.execute("""INSERT INTO legacy_ledger_log
                       (ts,book,kind,delta_cents,reserved_delta_cents,balance_after_cents,bet_id,note)
                       VALUES (?,?,?,?,?,?,?,?)""",
                       (item["ts"], item["book"], item["kind"],
                        _exact_cents(item["delta_eur"], signed=True),
                        _exact_cents(item["reserved_delta_eur"], signed=True),
                        _exact_cents(item["balance_after"], signed=True), item["bet_id"], item["note"]))
        db.execute("INSERT INTO legacy_migrations VALUES (?,?)", (_MIGRATION, digest))
        return
    balances_raw, bets_raw, log_raw, migrations_raw = legacy_payload
    db.executemany("INSERT INTO legacy_balances VALUES (?,?,?,?)", balances_raw)
    db.executemany("INSERT INTO legacy_bets VALUES (?,?,?,?,?,?,?)", bets_raw)
    db.executemany("INSERT INTO legacy_ledger_log VALUES (?,?,?,?,?,?,?,?,?)", log_raw)
    db.executemany("INSERT INTO legacy_migrations VALUES (?,?)", migrations_raw)


def _event(db, request_id, n, kind, actor, data, *, op=None, ticket=None, account=None,
           effective_us, reverses=None):
    evidence = {"type": "legacy", "reference": "legacy-import", "at_us": effective_us}
    db.execute("""INSERT INTO events (seq,event_id,request_id,n,kind,actor,op,ticket,account,
               effective_us,recorded_us,evidence,data,reverses)
               VALUES (NULL,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
               (str(uuid.uuid4()), request_id, n, kind, actor, op, ticket, account,
                effective_us, effective_us, _json(evidence), _json(data), reverses))
    seq, = db.execute("SELECT seq FROM events WHERE request_id=? AND n=?", (request_id, n)).fetchone()
    return seq


def _entry(db, seq, line, account, ticket, kind, cash=0, held=0, open_cost=0, turnover=0,
           settled_cost=0, pnl=0):
    db.execute("INSERT INTO entries VALUES (?,?,?,?,?,?,?,?,?,?,?)",
               (seq, line, account, ticket, kind, cash, held, open_cost, turnover, settled_cost, pnl))


def _system_command(db, *, namespace: uuid.UUID, name: str, data: dict, committed_us: int) -> str:
    """Stabilné UUID5 pre interný príkaz obnovy."""
    request_id = str(uuid.uuid5(namespace, name))
    digest = hashlib.sha256(_json({"system_command": name, "data": data}).encode()).hexdigest()
    db.execute("INSERT INTO commands VALUES (?,?,?,?,?)",
               (request_id, "system", digest, committed_us, _json(data)))
    return request_id


def _convert(db, kind, rows, now):
    """Zapíše v2 projekciu z validovaných v1 riadkov. Vracia report (bez receipt polí).

    ``kind == 'empty'`` (migrate(None)) vytvorí genuinely prázdnu v2:
    žiadne účty, žiadne udalosti okrem system commandu.
    """
    if kind == "empty":
        _system_command(db, namespace=uuid.NAMESPACE_URL,
                        name=f"legacy-migration:{now}",
                        data={"kind": "legacy_import"}, committed_us=now)
        totals = {"bets": 0, "legs": 0, "pending": 0, "settled": 0, "cancelled": 0,
                  "open_minor": 0, "accounts": 0}
        return {"accounts": [], "totals": totals,
                "ledger_checksum": hashlib.sha256(b"").hexdigest()}
    request_id = _system_command(db, namespace=uuid.NAMESPACE_URL,
                                 name=f"legacy-migration:{now}",
                                 data={"kind": "legacy_import"}, committed_us=now)
    accounts = rows["balances"]
    acc_ids = {}
    order = BOOK_KEYS
    for book in order:
        balance = accounts[book]["balance_cents"]
        updated_us = int(round(accounts[book]["updated_at"] * 1_000_000))
        acc_id = str(uuid.uuid4())
        acc_ids[book] = acc_id
        db.execute("INSERT INTO accounts VALUES (?,?,?,?,?,?,?,?)",
                   (acc_id, book, "legacy", "EUR", 2, "reconcile", 1, None))
        seq = _event(db, request_id, len(acc_ids) - 1, "legacy_opening", "system",
                     {"opening_minor": balance, "kind": "legacy_opening"},
                     account=acc_id, effective_us=updated_us)
        _entry(db, seq, 0, acc_id, None, "legacy_opening", cash=balance)
    report_accounts = []
    totals = {"bets": 0, "legs": 0, "pending": 0, "settled": 0, "cancelled": 0, "open_minor": 0}
    checksum = hashlib.sha256()
    leg_n = 0
    for bet in rows["bets"]:
        opp = bet["opportunity"]
        totals["bets"] += 1
        status = bet["status"]
        totals[status] = totals.get(status, 0) + 1
        op_id = str(uuid.uuid4())
        created_us = int(round(bet["created_at"] * 1_000_000))
        if status == "pending":
            op_state, submission = "submission_unknown", "unknown"
        elif status == "settled":
            op_state, submission = "recovery_required", "legacy_unverified"
        else:
            op_state, submission = "abandoned", "not_submitted"
        snapshot = {"key": opp.get("key"), "episode": opp.get("episode"),
                    "sport": opp.get("sport"), "league": opp.get("league"),
                    "home": opp.get("home"), "away": opp.get("away"),
                    "start": opp.get("start"), "market": opp.get("market"),
                    "label": opp.get("label"),
                    "identity_unverified": True}
        db.execute("""INSERT INTO operations
                   (id,origin,key,scanner_first_seen,inspector_since,parent,fingerprint,state,
                    version,created_us,approved_plan,snapshot,closed_us)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (op_id, "legacy", opp.get("key"), opp.get("episode"), None, None, None,
                    op_state, 1, created_us, None, _json(snapshot),
                    created_us if status == "cancelled" else None))
        for ordinal, leg in enumerate(bet["legs"]):
            totals["legs"] += 1
            ticket_id = str(uuid.uuid4())
            errors = []
            _validate_decimals(leg.get("price"), f"legs[{ordinal}].price", errors)
            if errors:
                raise _invalid("; ".join(errors))
            odds = _canonical_odds(leg["price"])
            stake = leg["_stake_cents"]
            eff_us = created_us
            if status == "pending":
                eff_us = created_us
            elif status == "settled":
                eff_us = int(round(bet["settled_at"] * 1_000_000))
            else:
                eff_us = int(round(bet["cancelled_at"] * 1_000_000))
            native = {"bookmaker": leg.get("bookmaker"), "book": leg.get("book"),
                      "source": leg.get("source"), "fixture": leg.get("fixture"),
                      "market_id": leg.get("market_id"), "selection_id": leg.get("selection_id"),
                      "trace": leg.get("trace"), "outcome": leg.get("outcome"),
                      "price": odds, "market_name": leg.get("market_name"),
                      "selection_name": leg.get("selection_name"),
                      "identity_unverified": not all(
                          isinstance(leg.get(f), str) and leg.get(f) for f in
                          ("source", "fixture", "market_id", "selection_id", "trace"))}
            db.execute("""INSERT INTO tickets
                       (id,op,ordinal,account,plan_rev,native,planned_minor,planned_odds,
                        submission,result,prepare_id,external_id,submitted_us,accepted_us,
                        accepted_minor,accepted_odds,decided_us,version)
                       VALUES (?,?,?,?,NULL,?,?,?,?,?,NULL,NULL,NULL,NULL,NULL,NULL,NULL,?)""",
                       (ticket_id, op_id, ordinal, acc_ids[leg["book"]], _json(native),
                        None if status == "settled" else stake, odds,
                        submission, "none", 1))
            db.execute("INSERT INTO legacy_map VALUES (?,?,?,?)",
                       (bet["id"], ordinal, ticket_id,
                        "excluded" if status == "cancelled" else "unreviewed"))
            leg_data = {"bet_id": bet["id"], "ordinal": ordinal, "book": leg["book"],
                        "stake_minor": stake, "odds": odds, "created_us": created_us,
                        "effective_us": eff_us, "legacy_status": status,
                        "result": leg.get("result"), "actual_payout_minor": leg.get("_actual_cents"),
                        "native": native}
            seq = _event(db, request_id, 1000 + leg_n, "legacy_import", "system", leg_data,
                         op=op_id, ticket=ticket_id, account=acc_ids[leg["book"]],
                         effective_us=eff_us)
            if status == "pending":
                db.execute("INSERT INTO holds VALUES (?,?,?,?,?)",
                           (ticket_id, "legacy_unknown", stake, eff_us, None))
                _entry(db, seq, 0, acc_ids[leg["book"]], ticket_id, "legacy_unknown", held=stake)
                totals["open_minor"] += stake
            elif status == "settled":
                review_id = str(uuid.uuid4())
                db.execute("""INSERT INTO reviews (id,op,ticket,account,reason,opened_seq,resolved_seq,due_us)
                           VALUES (?,?,?,?,?,?,NULL,NULL)""",
                           (review_id, op_id, ticket_id, acc_ids[leg["book"]],
                            "recovery_required", seq))
            leg_n += 1
            checksum.update(_json(leg_data).encode())
    for book in order:
        bal = accounts[book]
        report_accounts.append({"book": book, "balance_cents": bal["balance_cents"],
                                "reserved_cents": bal["reserved_cents"],
                                "available_cents": bal["balance_cents"] - bal["reserved_cents"]})
    totals["accounts"] = len(order)
    return {"accounts": report_accounts, "totals": totals,
            "ledger_checksum": checksum.hexdigest()}


def _verify_db(db):
    if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise _invalid("Databáza nesplní integrita po migrácii")
    if db.execute("PRAGMA foreign_key_check").fetchall():
        raise _invalid("Databáza porušuje cudzie kľúče po migrácii")
    # Post-conversion parity: C, H a C-H z entries musia sedieť s legacy účtami.
    for book, balance, reserved in db.execute(
            "SELECT book,balance_cents,reserved_cents FROM legacy_balances"):
        acc = db.execute(
            "SELECT id FROM accounts WHERE book=? AND alias='legacy'", (book,)).fetchone()
        if acc is None:
            continue  # genuinely empty v2: žiadne legacy účty
        cash, held = db.execute(
            "SELECT COALESCE(SUM(cash),0), COALESCE(SUM(held),0) FROM entries WHERE account=?",
            (acc[0],)).fetchone()
        if cash != balance or cash - held != balance - reserved:
            raise _invalid(f"Nesedí parita C-H po migrácii: {book}")


def _publish_no_clobber(tmp_path, target):
    try:
        os.link(tmp_path, target)
    except FileExistsError as exc:
        raise _conflict("Cieľ migrácie už vznikol; nič neprepisujem") from exc
    except OSError as exc:
        raise _conflict(f"Cieľ migrácie nemožno zverejniť bez prepisu: {exc}") from exc
    _fsync_dir(target.parent)


def migrate(source: Path | None, target: Path, *, now: int) -> dict:
    """Offline migrácia v1 (alebo prázdna v2). Nikdy neprepíše existujúci cieľ."""
    if type(now) is not int or now < 0:
        raise _invalid("Čas migrácie musí byť nezáporný integer (µs)")
    _check_sqlite()
    target = _check_target_path(target)
    kind, source_sha, rows, legacy_payload = _load_source(source)
    existing = _matching_existing(target, source_sha)
    if existing is not None:
        return existing
    tmp_path = _private_tmp(target.parent)
    db = None
    try:
        db = _connect_rw(tmp_path, timeout=2)
        db.execute("PRAGMA busy_timeout = 2000")
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA synchronous = FULL")
        db.execute("PRAGMA foreign_keys = ON")
        with transaction(db):
            for sql in _LEGACY_DDL:
                db.execute(sql)
            for sql in _LEGACY_INDEXES:
                db.execute(sql)
            _insert_legacy(db, kind, rows, legacy_payload, source)
            for sql in _V2_DDL:
                db.execute(sql)
            db.execute("INSERT INTO control VALUES (1,0,0,0)")
            report_core = _convert(db, kind, rows, now)
            report = {"source_kind": kind, "source_sha256": source_sha,
                      "created_us": now, **report_core}
            report_text = _json(report)
            db.execute("INSERT INTO migration_receipt VALUES (1,?,?,?, ?,?)",
                       (kind, source_sha, now, report_text,
                        hashlib.sha256(report_text.encode()).hexdigest()))
            for sql in _INDEX_DDL:
                db.execute(sql)
            for sql in _TRIGGER_DDL:
                db.execute(sql)
            db.execute("PRAGMA user_version = 2")
            db.execute(f"PRAGMA application_id = {APP_ID}")
            _verify_db(db)
        _checkpoint_truncate(db)
        db.close()
        db = None
        _fsync_file(tmp_path)
        # znovuotvorenie a opätovné overenie pred zverejnením
        check = sqlite3.connect(_uri(Path(tmp_path), "ro"), uri=True, timeout=2)
        try:
            if check.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise _invalid("Dočasný cieľ nesplní integrita")
            if check.execute("PRAGMA foreign_key_check").fetchall():
                raise _invalid("Dočasný cieľ porušuje cudzie kľúče")
            if _read_v2_receipt(check) is None:
                raise _invalid("Dočasný cieľ nemá platný migration_receipt")
        finally:
            check.close()
        _publish_no_clobber(tmp_path, target)
        return report
    finally:
        if db is not None:
            db.close()
        for suffix in ("", "-wal", "-shm", "-journal"):
            try:
                Path(str(tmp_path) + suffix).unlink(missing_ok=True)
            except OSError:
                pass


# ------------------------------------------------------------------ záloha v2
def _reject_sidecar_files(path: Path) -> None:
    """Nepovoliť neoverené SQLite sidecar súbory (-wal/-shm/-journal) vedľa zálohy."""
    for suffix in ("-wal", "-shm", "-journal"):
        side = Path(str(path) + suffix)
        if side.exists() or side.is_symlink():
            raise _conflict(f"Vedľa súboru {path.name} existuje neoverený sidecar {side.name}")


def _verify_v2_file(path, *, expected_sha=None, expected_seq=None):
    path = Path(path)
    _reject_sidecar_files(path)
    if expected_sha is not None and _file_sha(path) != expected_sha:
        raise _conflict("Digest súboru nesedí s očakávaným SHA-256")
    db = sqlite3.connect(f"{_uri(path, 'ro')}&immutable=1", uri=True, timeout=2)
    try:
        db.row_factory = sqlite3.Row
        try:
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise _conflict("Súbor nesplní integrity_check")
            if db.execute("PRAGMA foreign_key_check").fetchall():
                raise _conflict("Súbor porušuje cudzie kľúče")
            app_id = db.execute("PRAGMA application_id").fetchone()[0]
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if (app_id, version) != (APP_ID, 2):
                raise _conflict("Súbor nie je databáza BetTrackera v2")
            if _read_v2_receipt(db) is None:
                raise _conflict("Súbor nemá platný migration_receipt")
            last_seq = db.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0]
            control = db.execute("SELECT stopped, version, restore_pending FROM control").fetchone()
        except sqlite3.Error as exc:
            raise _conflict(f"Súbor nie je platná databáza v2: {exc}") from exc
        if control is None:
            raise _conflict("Súbor nemá control riadok")
        if expected_seq is not None and last_seq != expected_seq:
            raise _conflict("last_seq súboru nesedí s očakávaným stavom")
        return {"last_seq": last_seq, "stopped": bool(control[0]),
                "control_version": control[1], "restore_pending": bool(control[2])}
    finally:
        db.close()


def _file_sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _sidecar_path(backup_file):
    return backup_file.with_name(backup_file.name + ".sha256")


def _write_sidecar(backup_file, report):
    sidecar = _sidecar_path(backup_file)
    if sidecar.exists() or sidecar.is_symlink():
        raise _conflict("Sidecar zálohy už existuje")
    tmp = _private_tmp(backup_file.parent)
    try:
        tmp.write_text(_json(report), encoding="utf-8")
        tmp.chmod(0o600)
        _fsync_file(tmp)
        _publish_no_clobber(tmp, sidecar)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _copy_snapshot(src, dst, *, busy_timeout_s=2.0, pages=-1):
    """Ohranič aj opakovanie BUSY/LOCKED v Python backup(), nie čas zdravej kópie."""
    last_progress = time.monotonic()

    def progress(status, remaining, total):
        nonlocal last_progress
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            if time.monotonic() - last_progress >= busy_timeout_s:
                raise sqlite3.OperationalError("SQLite: záloha čaká príliš dlho na zámok")
        else:
            last_progress = time.monotonic()

    src.backup(dst, pages=pages, progress=progress, sleep=min(0.05, busy_timeout_s))


def backup(source: Path, target: Path) -> dict:
    """Konzistentná osobná záloha v1 pred migráciou alebo denná v2 + digest.

    Cieľ zvolí operátor mimo repozitára; funkcia sama nič neplánuje.
    Vracia report so sha256, last_seq a veľkosťou; sidecar `<target>.sha256`
    obsahuje ten istý report v kanonickom JSON.
    """
    source, target = Path(source), Path(target)
    if target.is_symlink() or source.is_symlink():
        raise _conflict("Záloha ani zdroj nesmú byť symlink")
    if not source.exists():
        raise _not_found(f"Zdroj zálohy sa nenašiel: {source.name}")
    if target.exists():
        raise _conflict("Cieľ zálohy už existuje; nič neprepisujem")
    _check_target_path(target)
    _reject_sidecar_files(target)
    if _sidecar_path(target).exists() or _sidecar_path(target).is_symlink():
        raise _conflict("Sidecar zálohy už existuje")
    src_db = dst_db = tmp_path = None
    try:
        src_db = sqlite3.connect(_uri(Path(source), "ro"), uri=True, timeout=2)
        tmp_path = _private_tmp(target.parent)
        dst_db = _connect_rw(tmp_path, timeout=2)
        dst_db.execute("PRAGMA journal_mode = WAL")
        dst_db.execute("PRAGMA synchronous = FULL")
        dst_db.execute("PRAGMA foreign_keys = ON")
        _copy_snapshot(src_db, dst_db)
        version = dst_db.execute("PRAGMA user_version").fetchone()[0]
        _checkpoint_truncate(dst_db)
        # Aj mode=ro môže pri WAL hlavičke vytvoriť prázdny WAL a index SHM.
        # Režim meníme iba na pracovnej kópii, nikdy na živej DB.
        if dst_db.execute("PRAGMA journal_mode=DELETE").fetchone()[0].lower() != "delete":
            raise _conflict("Zálohu sa nepodarilo uzavrieť bez WAL")
        dst_db.close()
        dst_db = None
        src_db.close()
        src_db = None
        if version == 1:
            # Overiť aj v1 vrátane súm a väzieb, nie iba SQLite hlavičku.
            _, _, _, payload = _load_source(tmp_path, standalone=True)
            ledger_log = payload[2]
            last_seq = ledger_log[-1][0] if ledger_log else 0
        else:
            last_seq = _verify_v2_file(tmp_path)["last_seq"]
        sha = _file_sha(tmp_path)
        _fsync_file(tmp_path)
        _reject_sidecar_files(target)
        _publish_no_clobber(tmp_path, target)
        report = {"sha256": sha, "last_seq": last_seq,
                  "size": target.stat().st_size, "user_version": version,
                  "application_id": APP_ID}
        _write_sidecar(target, report)
        return report
    finally:
        if dst_db is not None:
            dst_db.close()
        if src_db is not None:
            src_db.close()
        if tmp_path is not None:
            for suffix in ("", "-wal", "-shm", "-journal"):
                try:
                    Path(str(tmp_path) + suffix).unlink(missing_ok=True)
                except OSError:
                    pass


def restore(source: Path, target: Path, now: int | None = None) -> dict:
    """Overená offline obnova zálohy do nového súboru (restore_pending=1).

    Vyžaduje sidecar `<source>.sha256` so sha256, last_seq a veľkosťou
    zodpovedajúcou súboru; inak nič nevytvorí. Zdroj sa nikdy nemení.
    Zápis do obnovenej DB okrem markeru ``restore`` (system command UUID5,
    control.version +1) nič nemení, aby Ledger mohol porovnať účty k tomuto
    bodu. ``last_seq`` v reporte = sidecar.last_seq + 1.
    """
    if now is None:
        now = time.time_ns() // 1000
    if type(now) is not int or now < 0:
        raise _invalid("Čas obnovy musí byť nezáporný integer (µs)")
    source, target = Path(source), Path(target)
    if target.is_symlink() or source.is_symlink():
        raise _conflict("Obnova ani záloha nesmú byť symlink")
    if not source.exists():
        raise _not_found(f"Záloha sa nenašla: {source.name}")
    if target.exists():
        raise _conflict("Cieľ obnovy už existuje; nič neprepisujem")
    _check_target_path(target)
    _reject_sidecar_files(target)
    _reject_sidecar_files(source)
    sidecar = _sidecar_path(source)
    if not sidecar.exists() or sidecar.is_symlink():
        raise _conflict("Zálohe chýba sidecar digest (<záloha>.sha256)")
    try:
        expected = json.loads(sidecar.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise _conflict("Sidecar digest zálohy je nečitateľný") from exc
    if not isinstance(expected, dict):
        raise _conflict("Sidecar digest zálohy má nesprávny tvar")
    if (any(type(expected.get(key)) is not int
            for key in ("last_seq", "size", "user_version", "application_id"))
            or expected["last_seq"] < 0):
        raise _conflict("Sidecar zálohy nemá platné údaje o poradí, veľkosti alebo verzii")
    sha = expected.get("sha256")
    if not isinstance(sha, str) or not _HASH_RE.match(sha):
        raise _conflict("Sidecar zálohy neobsahuje platný sha256")
    if _file_sha(source) != sha:
        raise _conflict("Digest zálohy nesedí so sidecarom; obnova zastavená")
    if expected.get("size") != source.stat().st_size:
        raise _conflict("Veľkosť zálohy nesedí so sidecarom; obnova zastavená")
    if expected.get("user_version") != 2 or expected.get("application_id") != APP_ID:
        raise _conflict("Sidecar nepochádza zo zálohy BetTrackera v2")
    info = _verify_v2_file(source, expected_sha=sha, expected_seq=expected["last_seq"])
    backup_seq = info["last_seq"]
    base_version = info["control_version"]
    src_db = dst_db = tmp_path = None
    try:
        tmp_path = _private_tmp(target.parent)
        src_db = sqlite3.connect(f"{_uri(source, 'ro')}&immutable=1", uri=True, timeout=2)
        dst_db = _connect_rw(tmp_path, timeout=2)
        dst_db.execute("PRAGMA busy_timeout = 2000")
        dst_db.execute("PRAGMA journal_mode = WAL")
        dst_db.execute("PRAGMA synchronous = FULL")
        dst_db.execute("PRAGMA foreign_keys = ON")
        _copy_snapshot(src_db, dst_db)
        with transaction(dst_db):
            marker_data = {"kind": "restore", "backup_sha256": sha,
                           "backup_last_seq": backup_seq,
                           "control_version_before": base_version}
            # Insert-only commands: finálny committed_us poznáme pred INSERTom.
            request_id = _system_command(
                dst_db, namespace=uuid.NAMESPACE_URL,
                name=f"restore:{sha}:{backup_seq}:{base_version}",
                data=marker_data, committed_us=now)
            marker_us = now
            dst_db.execute("""INSERT INTO events
                           (seq,event_id,request_id,n,kind,actor,op,ticket,account,
                            effective_us,recorded_us,evidence,data,reverses)
                           VALUES (NULL,?,?,?,?,?,NULL,NULL,NULL,?,?,?,?,NULL)""",
                           (str(uuid.uuid4()), request_id, 0, "restore", "system",
                            marker_us, marker_us,
                            _json({"type": "legacy", "reference": f"restore:{sha[:12]}",
                                   "at_us": marker_us}),
                            _json(marker_data)))
            seq, = dst_db.execute("SELECT seq FROM events WHERE request_id=? AND n=0",
                                  (request_id,)).fetchone()
            if seq != backup_seq + 1:
                raise _conflict("Restore marker nemá očakávané seq")
            dst_db.execute("UPDATE control SET stopped=1, restore_pending=1, version=version+1 WHERE id=1")
        _checkpoint_truncate(dst_db)
        dst_db.close()
        dst_db = None
        src_db.close()
        src_db = None
        info = _verify_v2_file(tmp_path)
        if info["last_seq"] != backup_seq + 1 or info["control_version"] != base_version + 1 \
                or not info["restore_pending"] or not info["stopped"]:
            raise _conflict("Obnovená databáza nemá platný restore marker")
        _fsync_file(tmp_path)
        _reject_sidecar_files(target)
        _publish_no_clobber(tmp_path, target)
        return {"sha256": sha, "backup_last_seq": backup_seq,
                "last_seq": info["last_seq"], "control_version": info["control_version"],
                "size": Path(target).stat().st_size, "user_version": 2,
                "application_id": APP_ID, "restore_pending": True, "stopped": True}
    finally:
        if dst_db is not None:
            dst_db.close()
        if src_db is not None:
            src_db.close()
        if tmp_path is not None:
            for suffix in ("", "-wal", "-shm", "-journal"):
                try:
                    Path(str(tmp_path) + suffix).unlink(missing_ok=True)
                except OSError:
                    pass
