"""HTTP kontrakt ručného BetTrackera; účtovné operácie vlastní BetStore."""
from __future__ import annotations

import json
import math
import os
import stat
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

from .bettracker_store import BetError

BETS = "/api/app/bets"
BALANCES = "/api/app/balances"
_MAX_SCANNER_BYTES = 16 * 1024 * 1024


def tracker_path(path: str) -> bool:
    return path in (BETS, BALANCES) or path.startswith((BETS + "/", BALANCES + "/"))


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _read_final(path):
    from .snapshot_reader import project

    # Scanner mení súbor cez rename; celý JSON čítame z jedného deskriptora.
    flags = os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        with open(path, "rb", opener=lambda name, mode: os.open(name, mode | flags)) as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_SCANNER_BYTES:
                return None, None
            raw = file.read(_MAX_SCANNER_BYTES + 1)
            stamp = _stamp(info)
            if len(raw) != info.st_size or stamp != _stamp(os.fstat(file.fileno())):
                return None, None
        return project(json.loads(raw)), stamp
    except (OSError, ValueError, OverflowError, RecursionError):
        return None, None


def _current_snapshot(data, now):
    from .current import snapshot

    return snapshot(data, now)


def resolve_current(scanner_state_path, key, original_first_seen, now, *, classic=False):
    """Nekachovaný Scanner-final dôkaz; pri replays ho ledger vôbec nezavolá."""
    data, stamp = _read_final(scanner_state_path)
    return resolve_snapshot(data, key, original_first_seen, now, classic=classic, stamp=stamp)


def resolve_snapshot(data, key, original_first_seen, now, *, classic=False, stamp=None):
    view = _current_snapshot(data, now)
    if view["source"] != "scanner.prematch" or view["state"] != "available" or view["expires_at"] <= now:
        if classic:
            raise BetError("unavailable", 503, "Scanner nemá aktuálnu ponuku.")
        return None
    # Expirácia nesmie skryť druhý riadok s tým istým kľúčom.
    if sum(row.get("key") == key for row in data["surebets"]) != 1:
        return None
    matches = [row for row in view["opportunities"] if row.get("key") == key]
    if len(matches) != 1:
        return None
    row, = matches
    first_seen, market = row.get("first_seen"), row.get("canonical_market")
    # Len prvý výber v Classic môže zistiť epizódu zo súboru namiesto klienta.
    if classic and original_first_seen is None:
        original_first_seen = first_seen
    if (type(first_seen) not in (int, float) or not 0 < first_seen <= view["as_of"]
            or first_seen != original_first_seen or row["expires_at"] <= now
            or not isinstance(market, str) or not market.strip()):
        return None
    current = {**row, "expires_at": min(row["expires_at"], view["expires_at"])}
    return (current, stamp) if classic else current


def _history(bets, query):
    status, result = query.get("status"), query.get("result")
    if status not in (None, "all", "pending", "settled", "cancelled"):
        raise ValueError("Neplatný filter status")
    if result not in (None, "all", "won", "lost", "void", "refunded", "even"):
        raise ValueError("Neplatný filter result")
    if result == "refunded":
        result = "void"
    start = float(query["from"]) if "from" in query else 0.0
    end = float(query["to"]) if "to" in query else None
    if not math.isfinite(start) or start < 0 or (end is not None and (not math.isfinite(end) or end <= start)):
        raise ValueError("Neplatný interval from/to")
    offset = int(query.get("offset", 0))
    limit = int(query["limit"]) if "limit" in query else None
    if offset < 0 or (limit is not None and not 1 <= limit <= 500):
        raise ValueError("Neplatná stránka limit/offset")
    book, sport = query.get("book"), query.get("sport")
    search = query.get("q", "").strip().casefold()
    rows = []
    for bet in bets:
        if status not in (None, "all", bet["status"]) or result not in (None, "all", bet.get("result")):
            continue
        if bet["created_at"] < start or (end is not None and bet["created_at"] >= end):
            continue
        opp = bet["opportunity"]
        if sport and sport != opp.get("sport"):
            continue
        if book and not any(leg.get("book") == book for leg in bet["legs"]):
            continue
        if search and not any(search in str(opp.get(field) or "").casefold()
                              for field in ("label", "home", "away", "league", "market")):
            continue
        rows.append(bet)
    return {"bets": rows[offset:] if limit is None else rows[offset:offset + limit], "total": len(rows)}


def _stats(bets, now):
    """Agregácia už zaúčtovaných hodnôt, nie prepočet vkladov/výplat."""
    total, rolling = [0, Decimal(0), Decimal(0)], [0, Decimal(0), Decimal(0)]
    periods = {"daily": {}, "weekly": {}, "monthly": {}}

    def add(bucket, stake, profit):
        bucket[0] += 1
        bucket[1] += stake
        bucket[2] += profit

    def present(bucket):
        count, stake, profit = bucket
        roi = (100 * profit / stake).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if stake else None
        return {"settled_count": count, "stake_eur": float(stake), "profit_eur": float(profit),
                "roi_pct": float(roi) if roi is not None else None}

    for bet in bets:
        if bet["status"] != "settled":
            continue
        stake = Decimal(str(bet["total_stake_eur"]))
        profit = Decimal(str(bet["actual_profit_eur"]))
        ts = bet["settled_at"]
        add(total, stake, profit)
        if now - 30 * 86400 <= ts <= now:
            add(rolling, stake, profit)
        date = datetime.fromtimestamp(ts, timezone.utc).date()
        for name, start in (("daily", date), ("weekly", date - timedelta(days=date.weekday())),
                            ("monthly", date.replace(day=1))):
            add(periods[name].setdefault(start, [0, Decimal(0), Decimal(0)]), stake, profit)
    return {"timezone": "UTC", "as_of": now, "total": present(total), "last_30_days": present(rolling),
            **{name: [{"start_date": day.isoformat(), **present(buckets[day])} for day in sorted(buckets)]
               for name, buckets in periods.items()}}


class BetTrackerAPI:
    def __init__(self, store, *, scanner_state_path=None):
        self.store = store
        self.scanner_state_path = scanner_state_path

    def dispatch(self, method, path, query, body):
        if self.scanner_state_path is not None and path == "/api/app/current" and method == "GET":
            data, _ = _read_final(self.scanner_state_path)
            return 200, _current_snapshot(data, time.time())
        if not tracker_path(path):
            return None
        store = self.store
        try:
            if method == "GET":
                if path == BALANCES:
                    return 200, store.balances()
                if path == BETS:
                    try:
                        return 200, _history(store.snapshot()["bets"], query)
                    except ValueError as exc:
                        return 400, {"error": "invalid_query", "message": str(exc)}
                if path == BETS + "/stats":
                    return 200, _stats(store.snapshot()["bets"], time.time())
            if method == "PUT" and path.startswith(BALANCES + "/"):
                book = path[len(BALANCES) + 1:]
                if book and "/" not in book:
                    return 200, store.set_available(book, body.get("available_eur"), note=body.get("note"))
            if method == "POST":
                if path == BETS:
                    bet, created = store.add_bet(body)
                    return (201 if created else 200), {"bet": bet, "balances": store.balances()["balances"],
                                                        "duplicate": not created}
                bet_id, sep, action = path[len(BETS) + 1:].partition("/")
                if path.startswith(BETS + "/") and bet_id and sep and action in ("settle", "cancel"):
                    if action == "settle":
                        bet = store.settle(bet_id, body.get("legs"), confirmed=body.get("confirmed"))
                    else:
                        bet = store.cancel(bet_id, body.get("reason"))
                    return 200, {"bet": bet, "balances": store.balances()["balances"]}
        except BetError as exc:
            return exc.status, {"error": exc.code, "message": str(exc), **exc.extra}
        return 404, {"error": "not_found"}
