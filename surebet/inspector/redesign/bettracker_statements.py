"""BetTracker Pro: offline CSV/XLSX bookmaker statement parser & preview-then-confirm reconciler.

Pure Python stdlib + SQLite only (no third-party packages).
Strictly offline: zero scraping, zero network calls, zero bookmaker logins.

Safety invariants:
- NEVER infer ticket acceptance from account balance deltas alone.
- NEVER auto-resolve ambiguous multi-candidate matches (manual selection required).
- NEVER silently discard unparseable/malformed rows (all preserved with raw values + errors).
- NEVER mutate ledger `entries`, `holds`, `attempts`, `payments`, or `tickets.submission`
  during statement confirmation — ledger conservation is strictly preserved.
"""
from __future__ import annotations

import base64
import binascii
import csv
import hashlib
import io
import json
import re
import sqlite3
import time
import unicodedata
import uuid
import xml.etree.ElementTree as ET
import xml.parsers.expat as _expat
import zipfile
import zlib
from collections import defaultdict
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, DecimalException, InvalidOperation
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .bettracker_commands import MAX_INT, _SENSITIVE
from .bettracker_journal import balances as _verify_balances, derive as _derive_op
from .bettracker_store import V2_BOOK_KEYS, BetError, _json, transaction

__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_ROWS",
    "DEFAULT_MAX_UNCOMPRESSED_BYTES",
    "DEFAULT_MAX_ZIP_ENTRIES",
    "DEFAULT_TIMESTAMP_WINDOW_S",
    "VALID_CONFIRM_ACTIONS",
    "StatementParseError",
    "apply_statement_confirmation",
    "compute_preview_id",
    "confirm_statement_bytes",
    "decode_statement_base64",
    "normalize_bookmaker",
    "parse_statement_bytes",
    "preview_statement_reconciliation",
]

DEFAULT_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_MAX_ROWS = 10_000
DEFAULT_MAX_UNCOMPRESSED_BYTES = 25 * 1024 * 1024
DEFAULT_MAX_ENTRY_BYTES = 15 * 1024 * 1024
DEFAULT_MAX_ZIP_ENTRIES = 256
DEFAULT_MAX_COLS = 256
DEFAULT_MAX_COMPRESSION_RATIO = 200
DEFAULT_TIMESTAMP_WINDOW_S = 3600

US = 1_000_000
DEFAULT_TZ = ZoneInfo("Europe/Bratislava")

VALID_CONFIRM_ACTIONS = (
    "attach_external_id",
    "flag_review",
    "acknowledge_match",
    "ignore",
)
_ACTION_ALIASES = {
    "attach_external_id": "attach_external_id",
    "flag_review": "flag_review",
    "acknowledge_match": "acknowledge_match",
    "confirm_match": "acknowledge_match",
    "ignore": "ignore",
    "acknowledge_note": "ignore",
    "skip": "ignore",
}

_BOOK_ALIASES = {
    "fortuna": "fortuna",
    "fortunask": "fortuna",
    "fortunacz": "fortuna",
    "ifortuna": "fortuna",
    "nike": "nike",
    "nikesk": "nike",
    "tipos": "tipos",
    "etipos": "tipos",
    "tipossk": "tipos",
    "synottip": "synottip",
    "synot": "synottip",
    "synottipsk": "synottip",
    "stake": "stake",
    "stakecom": "stake",
    "monacobet": "monacobet",
    "monacobetsk": "monacobet",
    "tipsport": "tipsport",
    "tipsportsk": "tipsport",
    "tipsportcz": "tipsport",
}

_CURRENCY_SYMBOLS = {
    "€": "EUR",
    "eur": "EUR",
    "$": "USD",
    "usd": "USD",
    "usdt": "USD",
    "czk": "CZK",
    "kc": "CZK",
    "kč": "CZK",
    "£": "GBP",
    "gbp": "GBP",
    "pln": "PLN",
    "zl": "PLN",
}
_CUR_RE = re.compile(r"^[A-Z]{3}$")
_UUID4_RE = re.compile(
    r"^[a-f0-9]{8}-[a-f0-9]{4}-[1-5][a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$"
)
_CELL_REF_RE = re.compile(r"^([A-Za-z]{1,3})(\d+)$")
_UNSAFE_XML_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_EMPTY_NUMERIC_TOKENS = frozenset({"", "-", "--", "—", "–", "n/a", "na", "null", "none"})
_FOOTER_TOKENS = frozenset({"spolu", "celkom", "celkem", "total", "sum", "summary", "suhrn", "souhrn"})

# Canonical header mapping (keys are NFKD diacritic-stripped lowercase snake_case).
_HEADER_ALIASES: dict[str, str] = {
    # External ticket / transaction ID
    "ticket_id": "external_ticket_id",
    "external_ticket_id": "external_ticket_id",
    "external_id": "external_ticket_id",
    "bet_id": "external_ticket_id",
    "slip_id": "external_ticket_id",
    "coupon_id": "external_ticket_id",
    "cislo_tiketu": "external_ticket_id",
    "cislo_tiketu_id": "external_ticket_id",
    "id_tiketu": "external_ticket_id",
    "tiket": "external_ticket_id",
    "ticket": "external_ticket_id",
    "ticket_no": "external_ticket_id",
    "ticket_number": "external_ticket_id",
    "kod_tiketu": "external_ticket_id",
    "cislo_stavky": "external_ticket_id",
    "id_stavky": "external_ticket_id",
    "bet_ref": "external_ticket_id",
    "receipt_id": "external_ticket_id",
    "referencia": "external_ticket_id",
    "reference": "external_ticket_id",
    "ref": "external_ticket_id",
    "transaction_id": "external_ticket_id",
    "tx_id": "external_ticket_id",
    "id_transakcie": "external_ticket_id",
    "cislo_dokladu": "external_ticket_id",
    "id": "external_ticket_id",
    # Stake
    "stake": "stake",
    "vklad": "stake",
    "bet_amount": "stake",
    "amount_staked": "stake",
    "staked": "stake",
    "vsadene": "stake",
    "vsadena_suma": "stake",
    "suma_vkladu": "stake",
    "celkovy_vklad": "stake",
    "stake_eur": "stake",
    "vklad_eur": "stake",
    "vklad_bez_mp": "stake",
    "cost": "stake",
    # Payout
    "payout": "payout",
    "vyhra": "payout",
    "vyplatene": "payout",
    "vyplata": "payout",
    "win": "payout",
    "winnings": "payout",
    "return": "payout",
    "returned": "payout",
    "credit": "payout",
    "vyhra_eur": "payout",
    "vyplatena_suma": "payout",
    "skutocna_vyhra": "payout",
    "actual_payout": "payout",
    "settled_amount": "payout",
    "celkova_vyhra": "payout",
    # Generic signed amount (for cashflow / transaction statements)
    "amount": "amount",
    "suma": "amount",
    "ciastka": "amount",
    "castka": "amount",
    "hodnota": "amount",
    "pohyb": "amount",
    "zmena": "amount",
    "delta": "amount",
    "net_amount": "amount",
    "amount_eur": "amount",
    "suma_eur": "amount",
    # Fee
    "fee": "fee",
    "poplatok": "fee",
    "manipulacny_poplatok": "fee",
    "mp": "fee",
    "commission": "fee",
    "tax": "fee",
    "dan": "fee",
    "zrazka": "fee",
    # Odds
    "odds": "odds",
    "kurz": "odds",
    "celkovy_kurz": "odds",
    "total_odds": "odds",
    "price": "odds",
    "koeficient": "odds",
    "prijaty_kurz": "odds",
    "accepted_odds": "odds",
    # Status
    "status": "status",
    "stav": "status",
    "vysledok": "status",
    "result": "status",
    "stav_tiketu": "status",
    "vyhodnotenie": "status",
    "state": "status",
    "outcome_status": "status",
    "ticket_status": "status",
    # Timestamp / Date
    "timestamp": "timestamp",
    "datum": "timestamp",
    "datum_a_cas": "timestamp",
    "datum_cas": "timestamp",
    "date": "timestamp",
    "datetime": "timestamp",
    "date_time": "timestamp",
    "created_at": "timestamp",
    "placed_at": "timestamp",
    "accepted_at": "timestamp",
    "time_placed": "timestamp",
    "datum_podania": "timestamp",
    "datum_transakcie": "timestamp",
    "cas_podania": "timestamp",
    "datum_uzavretia": "timestamp",
    # Separate time column
    "cas": "time",
    "time": "time",
    "hodina": "time",
    # Settled timestamp
    "settled_at": "settled_timestamp",
    "datum_vyhodnotenia": "settled_timestamp",
    "settled_date": "settled_timestamp",
    "payout_date": "settled_timestamp",
    "credited_at": "settled_timestamp",
    "datum_vyplatenia": "settled_timestamp",
    # Bookmaker
    "bookmaker": "bookmaker",
    "stavkova": "bookmaker",
    "stavkova_kancelaria": "bookmaker",
    "book": "bookmaker",
    "source": "bookmaker",
    "provider": "bookmaker",
    "kancelaria": "bookmaker",
    # Row type
    "type": "row_type",
    "typ": "row_type",
    "typ_pohybu": "row_type",
    "typ_transakcie": "row_type",
    "operation": "row_type",
    "operacia": "row_type",
    "transaction_type": "row_type",
    "category": "row_type",
    "kategoria": "row_type",
    "druh": "row_type",
    "druh_pohybu": "row_type",
    "popis_typu": "row_type",
    # Balance
    "balance": "balance",
    "zostatok": "balance",
    "aktualny_zostatok": "balance",
    "konecny_zostatok": "balance",
    "balance_after": "balance",
    "zostatok_po": "balance",
    "stav_uctu": "balance",
    "account_balance": "balance",
    "running_balance": "balance",
    # Balance delta
    "balance_delta": "balance_delta",
    "zmena_zostatku": "balance_delta",
    "rozdiel_zostatku": "balance_delta",
    # Currency
    "currency": "currency",
    "mena": "currency",
    "curr": "currency",
    "ccy": "currency",
    # Event / Description
    "event": "event",
    "zapas": "event",
    "udalost": "event",
    "match": "event",
    "stretnutie": "event",
    "popis": "event",
    "description": "event",
    "poznamka": "event",
    "note": "event",
    "detail": "event",
    "market": "event",
    "trh": "event",
    "tip": "event",
    "vyber": "event",
    "selection": "event",
}

_STATUS_MAP: dict[str, str] = {
    "won": "won",
    "win": "won",
    "vyherny": "won",
    "vyhra": "won",
    "vyhrany": "won",
    "vyhraty": "won",
    "vyhral": "won",
    "winning": "won",
    "paid": "won",
    "vyplateny": "won",
    "vyplatena": "won",
    "vyplatene": "won",
    "lost": "lost",
    "loss": "lost",
    "lose": "lost",
    "preherny": "lost",
    "prehra": "lost",
    "prehrany": "lost",
    "prehraty": "lost",
    "nevyherny": "lost",
    "losing": "lost",
    "void": "void",
    "voided": "void",
    "vrateny": "void",
    "vratene": "void",
    "vratenie": "void",
    "storno": "void",
    "stornovany": "void",
    "cancelled": "void",
    "canceled": "void",
    "zruseny": "void",
    "zrusene": "void",
    "refund": "void",
    "refunded": "void",
    "push": "void",
    "kurz_1": "void",
    "kurz_1_0": "void",
    "kurz_1_00": "void",
    "cash_out": "cash_out",
    "cashout": "cash_out",
    "cash_out_settled": "cash_out",
    "predcasna_vyplata": "cash_out",
    "predcasne_vyplateny": "cash_out",
    "vyplateny_predcasne": "cash_out",
    "early_payout": "cash_out",
    "open": "open",
    "pending": "open",
    "active": "open",
    "accepted": "open",
    "prijaty": "open",
    "prijata": "open",
    "otvoreny": "open",
    "nevyhodnoteny": "open",
    "caka": "open",
    "cakajuci": "open",
    "running": "open",
    "in_play": "open",
    "live": "open",
    "podany": "open",
    "rozohraty": "open",
    "rejected": "rejected",
    "declined": "rejected",
    "odmietnuty": "rejected",
    "zamietnuty": "rejected",
    "neprijaty": "rejected",
}

_TYPE_DEPOSIT = frozenset({
    "deposit", "vklad_na_ucet", "dobitie", "dotacia", "dotacia_uctu", "top_up",
    "topup", "bank_deposit", "card_deposit", "vklad_kartou", "prevod_na_ucet",
    "vklad_prevodom", "pripisanie_vkladu", "vklad_hotovosti", "opening",
    "pociatocny_vklad",
})
_TYPE_WITHDRAWAL = frozenset({
    "withdrawal", "withdraw", "vyber", "vyber_z_uctu", "payout_to_bank",
    "vyplata_na_ucet", "bank_withdrawal", "vyber_na_ucet", "vyber_prevodom",
    "odchod_prostriedkov",
})
_TYPE_FEE = frozenset({
    "fee", "poplatok", "manipulacny_poplatok", "tax", "dan", "commission",
    "charge", "zrazka", "service_fee",
})
_TYPE_ADJUSTMENT = frozenset({
    "adjustment", "oprava", "korekcia", "bonus", "promo", "cashback",
    "transfer", "prevod", "kompenzacia",
})
_TYPE_BALANCE = frozenset({
    "balance", "zostatok", "snapshot", "stav_uctu", "balance_snapshot",
    "balance_delta", "zmena_zostatku", "aktualny_zostatok", "konecny_zostatok",
})
_TYPE_BET = frozenset({
    "bet", "ticket", "stavka", "tiket", "podanie", "podanie_tiketu", "vyhra",
    "win", "payout", "vyplata_vyhry", "settlement", "vyhodnotenie", "cashout",
    "cash_out", "predcasna_vyplata", "void", "refund", "storno", "vratenie_vkladu",
    "uzavretie_stavky", "solo", "ako", "kombi", "single", "combo", "live_bet",
    "prematch",
})

_BUILTIN_EXCEL_DATE_IDS = frozenset(
    set(range(14, 23))
    | set(range(27, 37))
    | {45, 46, 47}
    | set(range(50, 59))
    | set(range(71, 82))
)
_BUILTIN_EXCEL_DATETIME_IDS = frozenset({18, 19, 20, 21, 22, 45, 46, 47})


class StatementParseError(BetError):
    """Structured parse/validation error for offline bookmaker statements."""


# --------------------------------------------------------------------------- #
# Normalization & safe parsing helpers
# --------------------------------------------------------------------------- #

def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _norm_token(text: str) -> str:
    cleaned = _strip_accents(str(text or "")).strip().lower()
    cleaned = re.sub(r"[^a-z0-9]+", "_", cleaned)
    return cleaned.strip("_")


def normalize_bookmaker(value: str | None) -> str | None:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    alpha = "".join(ch for ch in _strip_accents(raw).lower() if ch.isalnum())
    return _BOOK_ALIASES.get(alpha)


def _require_bookmaker(value: str | None) -> str:
    book = normalize_bookmaker(value)
    if book not in V2_BOOK_KEYS:
        raise BetError("invalid_request", 422, f"Neznáma stávkovka: {value!r}")
    return book


def _validate_safe_text(value: str, *, field: str, max_len: int = 512) -> str:
    if not isinstance(value, str):
        raise BetError("invalid_request", 422, f"Pole {field} musí byť text.")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > max_len:
        raise BetError("invalid_request", 422, f"Neplatná dĺžka poľa {field}.")
    if _SENSITIVE.search(cleaned):
        raise BetError("invalid_request", 422, f"Pole {field} obsahuje nepovolené znaky alebo citlivý reťazec.")
    return cleaned


def _validate_currency(currency: str) -> str:
    if not isinstance(currency, str):
        raise BetError("invalid_request", 422, "Neplatná mena.")
    cur = currency.strip().upper()
    if not _CUR_RE.match(cur):
        raise BetError("invalid_request", 422, f"Neplatný kód meny: {currency!r}")
    return cur


def _parse_currency_token(raw: str | None) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if s in _CURRENCY_SYMBOLS:
        return _CURRENCY_SYMBOLS[s]
    low = _strip_accents(s).lower()
    if low in _CURRENCY_SYMBOLS:
        return _CURRENCY_SYMBOLS[low]
    up = s.upper()
    if _CUR_RE.match(up):
        return up
    return None


def _extract_embedded_currency(text: str) -> tuple[str, str | None]:
    """Strip known currency symbols/codes from start or end of a numeric string."""
    s = text.strip()
    found: str | None = None
    # Check symbol or 3-letter code suffix/prefix
    m_suf = re.match(r"^(.*?)\s*(€|\$|£|EUR|USD|USDT|CZK|GBP|PLN|Kč|Kc|zl)\s*$", s, re.IGNORECASE)
    if m_suf and m_suf.group(1).strip():
        found = _parse_currency_token(m_suf.group(2))
        s = m_suf.group(1).strip()
    else:
        m_pre = re.match(r"^(€|\$|£|EUR|USD|USDT|CZK|GBP|PLN)\s*(.+)$", s, re.IGNORECASE)
        if m_pre and m_pre.group(2).strip():
            found = _parse_currency_token(m_pre.group(1))
            s = m_pre.group(2).strip()
    return s, found


def _parse_decimal_str(raw: str, *, prefer_comma_decimal: bool = False, is_odds: bool = False) -> tuple[Decimal | None, str | None, str | None]:
    """Parse European ('1 234,56', '1.234,56') or US ('1,234.56', '1234.56') number to Decimal.

    Returns (decimal_value, detected_currency, error_code).
    """
    s = str(raw if raw is not None else "").strip()
    if s.lower() in _EMPTY_NUMERIC_TOKENS:
        return None, None, None
    # Normalize unicode minus signs
    s = s.replace("\u2212", "-").replace("\u2013", "-").replace("\u2014", "-")
    # Accounting parentheses: (50.00) -> -50.00
    negative_parens = False
    if s.startswith("(") and s.endswith(")") and len(s) >= 3:
        inner = s[1:-1].strip()
        if inner and not inner.startswith(("+", "-")):
            negative_parens = True
            s = inner
    s, detected_cur = _extract_embedded_currency(s)
    # Remove spaces / non-breaking spaces / narrow NBSP / apostrophes used as thousands separators
    # Keep sign separate first
    sign = ""
    if s.startswith(("+", "-")):
        sign = "-" if s[0] == "-" else ""
        s = s[1:].strip()
    if negative_parens:
        sign = "-"
    # Also handle trailing currency after sign stripping if any
    s, cur2 = _extract_embedded_currency(s)
    if cur2 and not detected_cur:
        detected_cur = cur2
    if not s:
        return None, detected_cur, "invalid_number"

    # Reject scientific notation with invalid chars, allow standard scientific from Excel <v>
    compact = re.sub(r"[\s\u00a0\u202f']+", "", s)
    if not compact or len(compact) > 128:
        return None, detected_cur, "invalid_number"

    if re.fullmatch(r"\d+(?:\.\d+)?[eE][+-]?\d+", compact):
        try:
            dec = Decimal(sign + compact)
        except DecimalException:
            return None, detected_cur, "invalid_number"
        if not dec.is_finite():
            return None, detected_cur, "invalid_number"
        if dec != 0:
            adj = abs(dec.adjusted())
            if is_odds and (adj > 9 or dec > Decimal("1000000")):
                return None, detected_cur, "odds_overflow"
            if not is_odds and adj > 30:
                return None, detected_cur, "amount_overflow"
        return dec, detected_cur, None

    if not re.fullmatch(r"[0-9.,]+", compact):
        return None, detected_cur, "invalid_number"

    has_dot = "." in compact
    has_comma = "," in compact
    normalized = compact
    if has_dot and has_comma:
        last_dot = compact.rfind(".")
        last_comma = compact.rfind(",")
        if last_comma > last_dot:
            # European 1.234,56
            int_part, frac_part = compact.rsplit(",", 1)
            if "," in int_part or not _valid_thousands(int_part, "."):
                return None, detected_cur, "invalid_number"
            normalized = int_part.replace(".", "") + "." + frac_part
        else:
            # US 1,234.56
            int_part, frac_part = compact.rsplit(".", 1)
            if "." in int_part or not _valid_thousands(int_part, ","):
                return None, detected_cur, "invalid_number"
            normalized = int_part.replace(",", "") + "." + frac_part
    elif has_comma:
        parts = compact.split(",")
        if len(parts) > 2:
            if not _valid_thousands(compact, ","):
                return None, detected_cur, "invalid_number"
            normalized = compact.replace(",", "")
        else:
            left, right = parts
            if not left or not right:
                return None, detected_cur, "invalid_number"
            # Distinguish US thousands "1,250" vs EU decimal "1,25" / "0,500" / odds "2,150"
            if (
                not is_odds
                and not prefer_comma_decimal
                and len(right) == 3
                and 1 <= len(left) <= 3
                and left != "0"
            ):
                normalized = left + right
            else:
                normalized = left + "." + right
    elif has_dot:
        parts = compact.split(".")
        if len(parts) > 2:
            if not _valid_thousands(compact, "."):
                return None, detected_cur, "invalid_number"
            normalized = compact.replace(".", "")
        else:
            left, right = parts
            if not left or not right:
                return None, detected_cur, "invalid_number"
            normalized = compact

    try:
        dec = Decimal(sign + normalized)
    except DecimalException:
        return None, detected_cur, "invalid_number"
    if not dec.is_finite():
        return None, detected_cur, "invalid_number"
    if dec != 0:
        adj = abs(dec.adjusted())
        if is_odds and (adj > 9 or dec > Decimal("1000000")):
            return None, detected_cur, "odds_overflow"
        if not is_odds and adj > 30:
            return None, detected_cur, "amount_overflow"
    return dec, detected_cur, None


def _valid_thousands(text: str, sep: str) -> bool:
    groups = text.split(sep)
    if len(groups) < 2 or not (1 <= len(groups[0]) <= 3) or not groups[0].isdigit():
        return False
    return all(len(g) == 3 and g.isdigit() for g in groups[1:])


def _decimal_to_minor(dec: Decimal, *, scale: int, allow_negative: bool) -> tuple[int | None, str | None]:
    if not dec.is_finite() or (dec != 0 and abs(dec.adjusted()) > 30):
        return None, "amount_overflow"
    try:
        factor = Decimal(10) ** scale
        scaled = dec * factor
        if scaled != scaled.to_integral_value():
            return None, "sub_minor_precision"
        minor = int(scaled)
    except (DecimalException, ValueError, OverflowError):
        return None, "amount_overflow"
    if not allow_negative and minor < 0:
        return None, "negative_amount_not_allowed"
    if abs(minor) > MAX_INT:
        return None, "amount_overflow"
    return minor, None


def _canonical_odds(dec: Decimal) -> str:
    # Normalize without scientific notation and without trailing fractional zeros
    # Matching BetTracker v2 canonical format (e.g. "2.1", "2", "1.95").
    if not dec.is_finite() or (dec != 0 and (abs(dec.adjusted()) > 9 or dec > Decimal("1000000"))):
        raise ValueError("odds_overflow")
    norm = dec.normalize()
    text = format(norm, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _localize_naive(dt: datetime, tz: ZoneInfo) -> tuple[int | None, str | None, list[str], str | None]:
    """Convert naive local datetime to (epoch_us, iso, warnings, error)."""
    local = dt.replace(tzinfo=tz, fold=0)
    back = local.astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None)
    if back != dt:
        return None, None, [], "nonexistent_dst_time"
    warnings: list[str] = []
    alt = dt.replace(tzinfo=tz, fold=1)
    if alt.utcoffset() != local.utcoffset():
        warnings.append("ambiguous_dst_time")
    ts_us = int(round(local.timestamp() * US))
    return ts_us, local.isoformat(), warnings, None


def _excel_serial_to_datetime(serial: Decimal, *, date1904: bool = False) -> datetime | None:
    if not serial.is_finite() or (serial != 0 and abs(serial.adjusted()) > 10):
        return None
    if serial < 0 or serial > Decimal("2958465"):
        return None
    try:
        days = int(serial)
        frac = serial - Decimal(days)
        seconds = int((frac * Decimal(86400)).to_integral_value())
    except (DecimalException, ValueError, OverflowError):
        return None
    extra_days, rem_seconds = divmod(seconds, 86400)
    total_days = days + extra_days
    if date1904:
        base = datetime(1904, 1, 1)
        return base + timedelta(days=total_days, seconds=rem_seconds)
    # Excel 1900 date system (Lotus 1-2-3 leap-year bug on day 60 = 1900-02-29)
    if total_days == 60:
        return None
    if total_days > 60:
        base = datetime(1899, 12, 30)
        return base + timedelta(days=total_days, seconds=rem_seconds)
    if total_days >= 1:
        base = datetime(1899, 12, 31)
        return base + timedelta(days=total_days - 1, seconds=rem_seconds)
    return None


def _parse_time_part(raw_time: str) -> tuple[int, int, int] | None:
    s = raw_time.strip()
    if not s:
        return None
    m = re.fullmatch(r"(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?", s)
    if not m:
        return None
    hh, mm, ss = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
    if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
        return None
    return hh, mm, ss


def _parse_timestamp(
    raw_val: Any,
    *,
    raw_time: str | None = None,
    tz: ZoneInfo = DEFAULT_TZ,
    date1904: bool = False,
) -> tuple[int | None, str | None, str | None, list[str], str | None]:
    """Parse date/datetime string or pre-decoded Excel tuple into (us, iso, precision, warnings, error)."""
    if raw_val is None:
        return None, None, None, [], None
    # Pre-decoded Excel date cell tuple: ("__excel_date__", datetime, "date"|"datetime")
    if isinstance(raw_val, tuple) and len(raw_val) == 3 and raw_val[0] == "__excel_date__":
        dt_obj: datetime = raw_val[1]
        precision: str = raw_val[2]
        if raw_time and precision == "date":
            tp = _parse_time_part(raw_time)
            if tp is None:
                return None, None, None, [], "invalid_time"
            dt_obj = dt_obj.replace(hour=tp[0], minute=tp[1], second=tp[2])
            precision = "datetime"
        ts_us, iso, warns, err = _localize_naive(dt_obj, tz)
        return ts_us, iso, precision if not err else None, warns, err

    s = str(raw_val).strip()
    if not s or s.lower() in _EMPTY_NUMERIC_TOKENS:
        return None, None, None, [], None

    time_str = str(raw_time).strip() if raw_time is not None else ""
    if time_str.lower() in _EMPTY_NUMERIC_TOKENS:
        time_str = ""

    # 1. Pure ISO date: YYYY-MM-DD
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        try:
            d = date.fromisoformat(s)
        except ValueError:
            return None, None, None, [], "invalid_timestamp"
        if time_str:
            tp = _parse_time_part(time_str)
            if tp is None:
                return None, None, None, [], "invalid_time"
            dt = datetime(d.year, d.month, d.day, tp[0], tp[1], tp[2])
            ts_us, iso, warns, err = _localize_naive(dt, tz)
            return ts_us, iso, "datetime" if not err else None, warns, err
        dt = datetime(d.year, d.month, d.day)
        ts_us, iso, warns, err = _localize_naive(dt, tz)
        return ts_us, iso, "date" if not err else None, warns, err

    # 2. ISO datetime (supporting lowercase t / z per R17 a56c232)
    iso_cand = re.sub(r"[zZ]$", "+00:00", s)
    if re.match(r"^\d{4}-\d{2}-\d{2}[T t]\d{1,2}:\d{2}", iso_cand):
        iso_cand = iso_cand[:10] + "T" + iso_cand[11:]
        try:
            dt = datetime.fromisoformat(iso_cand)
        except ValueError:
            return None, None, None, [], "invalid_timestamp"
        if dt.tzinfo is not None:
            ts_us = int(round(dt.timestamp() * US))
            return ts_us, dt.astimezone(tz).isoformat(), "datetime", [], None
        ts_us, iso, warns, err = _localize_naive(dt, tz)
        return ts_us, iso, "datetime" if not err else None, warns, err

    # 3. European dotted / slashed / hyphenated dates (DD.MM.YYYY, DD/MM/YYYY, DD-MM-YYYY)
    m_eu = re.fullmatch(
        r"(\d{1,2})([./-])(\d{1,2})\2(\d{2}|\d{4})(?:[\sT]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?",
        s,
    )
    if m_eu:
        day_i, _, mon_i, year_s = int(m_eu.group(1)), m_eu.group(2), int(m_eu.group(3)), m_eu.group(4)
        year_i = int(year_s)
        if len(year_s) == 2:
            year_i += 2000 if year_i <= 69 else 1900
        try:
            d = date(year_i, mon_i, day_i)
        except ValueError:
            return None, None, None, [], "invalid_timestamp"
        if m_eu.group(5) is not None:
            hh, mm, ss = int(m_eu.group(5)), int(m_eu.group(6)), int(m_eu.group(7) or 0)
            if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
                return None, None, None, [], "invalid_timestamp"
            dt = datetime(d.year, d.month, d.day, hh, mm, ss)
            ts_us, iso, warns, err = _localize_naive(dt, tz)
            return ts_us, iso, "datetime" if not err else None, warns, err
        if time_str:
            tp = _parse_time_part(time_str)
            if tp is None:
                return None, None, None, [], "invalid_time"
            dt = datetime(d.year, d.month, d.day, tp[0], tp[1], tp[2])
            ts_us, iso, warns, err = _localize_naive(dt, tz)
            return ts_us, iso, "datetime" if not err else None, warns, err
        dt = datetime(d.year, d.month, d.day)
        ts_us, iso, warns, err = _localize_naive(dt, tz)
        return ts_us, iso, "date" if not err else None, warns, err

    # 4. Unstyled Excel serial number in timestamp column (1970..2099 range)
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        try:
            serial = Decimal(s)
        except InvalidOperation:
            serial = None
        if serial is not None and Decimal("25569") <= serial <= Decimal("73050"):
            dt_obj = _excel_serial_to_datetime(serial, date1904=date1904)
            if dt_obj is not None:
                precision = "datetime" if serial != int(serial) else "date"
                if time_str and precision == "date":
                    tp = _parse_time_part(time_str)
                    if tp is None:
                        return None, None, None, [], "invalid_time"
                    dt_obj = dt_obj.replace(hour=tp[0], minute=tp[1], second=tp[2])
                    precision = "datetime"
                ts_us, iso, warns, err = _localize_naive(dt_obj, tz)
                warns.append("inferred_excel_date_serial")
                return ts_us, iso, precision if not err else None, warns, err

    return None, None, None, [], "invalid_timestamp"


def _normalize_status(raw: str | None) -> str | None:
    if raw is None:
        return None
    tok = _norm_token(raw)
    if not tok:
        return None
    if tok in _STATUS_MAP:
        return _STATUS_MAP[tok]
    # Substring fallbacks for multi-word bookmaker status texts
    if "cashout" in tok or "cash_out" in tok or "predcasn" in tok:
        return "cash_out"
    if "vyhern" in tok or "vyhrat" in tok or tok.startswith("win"):
        return "won"
    if "prehern" in tok or "prehrat" in tok or "nevyhern" in tok:
        return "lost"
    if "storno" in tok or "vraten" in tok or "refund" in tok or "void" in tok or "zrusen" in tok:
        return "void"
    if "odmiet" in tok or "zamiet" in tok or "reject" in tok:
        return "rejected"
    if "otvoren" in tok or "caka" in tok or "pending" in tok or "prijat" in tok:
        return "open"
    return None


# --------------------------------------------------------------------------- #
# Base64 & CSV / XLSX Offline Parsers
# --------------------------------------------------------------------------- #

def decode_statement_base64(content_base64: str, *, max_bytes: int = DEFAULT_MAX_BYTES) -> bytes:
    """Strictly decode base64 statement upload bytes with pre-decode size cap."""
    if not isinstance(content_base64, str) or not content_base64.strip():
        raise StatementParseError("invalid_statement", 422, "Chýba obsah súboru výpisu (base64).")
    s = content_base64.strip()
    # Allow optional data URI prefix stripped cleanly? Reject arbitrary URLs; pure base64 only.
    # Base64 expands 3 bytes -> 4 chars (+ whitespace). Quick pre-check prevents giant allocations.
    compact = re.sub(r"\s+", "", s)
    est_bytes = (len(compact) * 3) // 4
    if est_bytes > max_bytes + 4:
        raise StatementParseError(
            "statement_too_large",
            413,
            f"Súbor výpisu prekračuje maximálnu povolenú veľkosť ({max_bytes} B).",
        )
    try:
        raw = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise StatementParseError("invalid_statement", 422, "Neplatné base64 kódovanie výpisu.") from exc
    if not raw:
        raise StatementParseError("invalid_statement", 422, "Súbor výpisu je prázdny.")
    if len(raw) > max_bytes:
        raise StatementParseError(
            "statement_too_large",
            413,
            f"Súbor výpisu prekračuje maximálnu povolenú veľkosť ({max_bytes} B).",
        )
    return raw


def _decode_csv_bytes(raw_bytes: bytes) -> tuple[str, str]:
    if b"\x00" in raw_bytes:
        raise StatementParseError("invalid_csv", 422, "CSV súbor obsahuje binárne nulové bajty.")
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        try:
            return raw_bytes.decode("utf-8-sig"), "utf-8-sig"
        except UnicodeDecodeError:
            pass
    try:
        return raw_bytes.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass
    try:
        return raw_bytes.decode("cp1250"), "cp1250"
    except UnicodeDecodeError:
        pass
    return raw_bytes.decode("latin-1"), "latin-1"


def _sniff_csv_delimiter(text: str) -> str:
    sample_lines = [ln for ln in text.splitlines() if ln.strip()][:20]
    if not sample_lines:
        return ","
    candidates = (";", ",", "\t")
    best_delim = None
    best_score = (-1, -1, -1)
    for delim in candidates:
        widths: list[int] = []
        try:
            reader = csv.reader(sample_lines, delimiter=delim)
            for row in reader:
                if any(c.strip() for c in row):
                    widths.append(len(row))
        except csv.Error:
            continue
        if not widths:
            continue
        multi = [w for w in widths if w >= 2]
        if not multi:
            continue
        # Score: number of multi-column rows, consistency (inverse of unique widths), median width
        freq: dict[int, int] = defaultdict(int)
        for w in multi:
            freq[w] += 1
        mode_count = max(freq.values())
        mode_width = max(w for w, c in freq.items() if c == mode_count)
        # Prefer delimiter that yields recognized headers on any sampled line
        header_hits = 0
        for row in csv.reader(sample_lines[:10], delimiter=delim):
            hits = sum(1 for cell in row if _HEADER_ALIASES.get(_norm_token(cell)))
            if hits > header_hits:
                header_hits = hits
        score = (header_hits >= 2, header_hits, mode_count, mode_width)
        if score > best_score:
            best_score = score
            best_delim = delim
    if best_delim is not None:
        return best_delim
    try:
        dialect = csv.Sniffer().sniff("\n".join(sample_lines[:10]), delimiters=";,\t")
        if dialect.delimiter in candidates:
            return dialect.delimiter
    except csv.Error:
        pass
    return ","


def _read_csv_grid(raw_bytes: bytes, *, max_rows: int) -> tuple[list[tuple[int, list[Any]]], str, str]:
    text, encoding = _decode_csv_bytes(raw_bytes)
    delim = _sniff_csv_delimiter(text)
    rows: list[tuple[int, list[Any]]] = []
    # Track physical 1-based line numbers cleanly via reader over StringIO
    stream = io.StringIO(text, newline="")
    reader = csv.reader(stream, delimiter=delim)
    physical_row = 0
    non_empty_count = 0
    for cells in reader:
        physical_row += 1
        if not cells or not any(str(c).strip() for c in cells):
            continue
        if len(cells) > DEFAULT_MAX_COLS:
            raise StatementParseError(
                "statement_too_wide",
                422,
                f"CSV riadok {physical_row} má priveľa stĺpcov ({len(cells)} > {DEFAULT_MAX_COLS}).",
            )
        non_empty_count += 1
        if non_empty_count > max_rows + 15:
            raise StatementParseError(
                "statement_too_many_rows",
                422,
                f"Výpis prekračuje maximálny počet riadkov ({max_rows}).",
            )
        rows.append((physical_row, cells))
    return rows, encoding, delim


# --- Pure stdlib XLSX parser with zip-bomb & XXE protection ----------------- #

def _xml_local(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def _xml_attr(elem: ET.Element, name: str) -> str | None:
    if name in elem.attrib:
        return elem.attrib[name]
    suffix = "}" + name
    for k, v in elem.attrib.items():
        if k.endswith(suffix):
            return v
    return None


def _col_letters_to_index(letters: str) -> int:
    idx = 0
    for ch in letters.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _safe_zip_read(
    zf: zipfile.ZipFile,
    member: str,
    *,
    budget: dict[str, int],
    max_entry_bytes: int,
    max_uncompressed_bytes: int,
) -> bytes:
    try:
        info = zf.getinfo(member)
    except KeyError as exc:
        raise StatementParseError("invalid_xlsx", 422, f"V XLSX chýba požadovaný súbor: {member}") from exc
    if info.file_size > max_entry_bytes:
        raise StatementParseError(
            "zip_bomb_detected",
            422,
            f"XLSX položka {member} prekračuje povolenú veľkosť.",
        )
    chunks: list[bytes] = []
    entry_read = 0
    try:
        with zf.open(info, "r") as fp:
            while True:
                chunk = fp.read(65536)
                if not chunk:
                    break
                entry_read += len(chunk)
                budget["total_read"] += len(chunk)
                if entry_read > max_entry_bytes or budget["total_read"] > max_uncompressed_bytes:
                    raise StatementParseError(
                        "zip_bomb_detected",
                        422,
                        "XLSX archív prekročil povolený limit dekomprimovaných dát.",
                    )
                if (
                    entry_read > 1_048_576
                    and info.compress_size > 0
                    and (entry_read / info.compress_size) > DEFAULT_MAX_COMPRESSION_RATIO
                ):
                    raise StatementParseError(
                        "zip_bomb_detected",
                        422,
                        "XLSX archív má podozrivý kompresný pomer (zip-bomb ochrana).",
                    )
                chunks.append(chunk)
    except StatementParseError:
        raise
    except (zipfile.BadZipFile, zlib.error, RuntimeError, EOFError) as exc:
        raise StatementParseError("invalid_xlsx", 422, f"Poškodený XLSX archív ({member}).") from exc
    return b"".join(chunks)


def _safe_parse_xml(raw_xml: bytes, *, context: str) -> ET.Element:
    if _UNSAFE_XML_RE.search(raw_xml):
        raise StatementParseError(
            "unsafe_xml",
            422,
            f"XLSX XML ({context}) obsahuje nepovolené DTD/ENTITY deklarácie.",
        )

    def _reject_dtd(*_args: Any) -> None:
        raise StatementParseError(
            "unsafe_xml",
            422,
            f"XLSX XML ({context}) obsahuje nepovolené DTD/ENTITY deklarácie.",
        )

    # Encoding-agnostic Expat pre-parse blocks UTF-16/UTF-32/non-ASCII DOCTYPE & ENTITY attacks
    parser = _expat.ParserCreate()
    if hasattr(parser, "SetParamEntityParsing"):
        parser.SetParamEntityParsing(_expat.XML_PARAM_ENTITY_PARSING_NEVER)
    parser.StartDoctypeDeclHandler = _reject_dtd
    parser.EntityDeclHandler = _reject_dtd
    parser.UnparsedEntityDeclHandler = _reject_dtd
    parser.NotationDeclHandler = _reject_dtd
    parser.ExternalEntityRefHandler = _reject_dtd
    try:
        parser.Parse(raw_xml, True)
    except StatementParseError:
        raise
    except _expat.ExpatError as exc:
        raise StatementParseError("invalid_xlsx_xml", 422, f"Neplatné XML v XLSX ({context}).") from exc

    try:
        return ET.fromstring(raw_xml)
    except (ET.ParseError, RecursionError) as exc:
        raise StatementParseError("invalid_xlsx_xml", 422, f"Neplatné XML v XLSX ({context}).") from exc


def _classify_excel_numfmt(format_code: str) -> str | None:
    """Return 'datetime', 'date', or None for an Excel custom number formatCode."""
    if not format_code:
        return None
    # Strip quoted text, [brackets], escaped characters
    cleaned = re.sub(r'"[^"]*"', "", format_code)
    cleaned = re.sub(r"\[[^\]]*\]", "", cleaned)
    cleaned = re.sub(r"\\.", "", cleaned)
    cleaned = re.sub(r"(?i)am/pm|a/p", "", cleaned)
    # Use first section (positive numbers) only
    section = cleaned.split(";", 1)[0].lower()
    has_date = any(ch in section for ch in ("y", "d"))
    has_time = any(ch in section for ch in ("h", "s"))
    if has_date and has_time:
        return "datetime"
    if has_date:
        return "date"
    if has_time:
        return "datetime"
    return None


def _parse_xlsx_styles(
    zf: zipfile.ZipFile,
    names: set[str],
    *,
    budget: dict[str, int],
    max_entry_bytes: int,
    max_uncompressed_bytes: int,
) -> list[str | None]:
    """Return list indexed by cell `s` style index -> None | 'date' | 'datetime'."""
    if "xl/styles.xml" not in names:
        return []
    raw = _safe_zip_read(
        zf,
        "xl/styles.xml",
        budget=budget,
        max_entry_bytes=max_entry_bytes,
        max_uncompressed_bytes=max_uncompressed_bytes,
    )
    root = _safe_parse_xml(raw, context="xl/styles.xml")
    custom_fmts: dict[int, str | None] = {}
    for el in root.iter():
        if _xml_local(el.tag) == "numFmt":
            fid_s = el.attrib.get("numFmtId")
            fcode = el.attrib.get("formatCode", "")
            if fid_s and fid_s.isdigit():
                custom_fmts[int(fid_s)] = _classify_excel_numfmt(fcode)
    xf_kinds: list[str | None] = []
    for el in root:
        if _xml_local(el.tag) == "cellXfs":
            for xf in el:
                if _xml_local(xf.tag) != "xf":
                    continue
                fid_s = xf.attrib.get("numFmtId")
                kind: str | None = None
                if fid_s and fid_s.isdigit():
                    fid = int(fid_s)
                    if fid in custom_fmts:
                        kind = custom_fmts[fid]
                    elif fid in _BUILTIN_EXCEL_DATETIME_IDS:
                        kind = "datetime"
                    elif fid in _BUILTIN_EXCEL_DATE_IDS:
                        kind = "date"
                xf_kinds.append(kind)
            break
    return xf_kinds


def _parse_xlsx_shared_strings(
    zf: zipfile.ZipFile,
    names: set[str],
    *,
    budget: dict[str, int],
    max_entry_bytes: int,
    max_uncompressed_bytes: int,
) -> list[str]:
    if "xl/sharedStrings.xml" not in names:
        return []
    raw = _safe_zip_read(
        zf,
        "xl/sharedStrings.xml",
        budget=budget,
        max_entry_bytes=max_entry_bytes,
        max_uncompressed_bytes=max_uncompressed_bytes,
    )
    root = _safe_parse_xml(raw, context="xl/sharedStrings.xml")
    strings: list[str] = []
    for child in root:
        if _xml_local(child.tag) == "si":
            parts = [t.text or "" for t in child.iter() if _xml_local(t.tag) == "t"]
            strings.append("".join(parts))
    return strings


def _normalize_zip_target(target: str) -> str:
    clean = target.replace("\\", "/").lstrip("/")
    if not clean.startswith("xl/"):
        clean = "xl/" + clean
    # Resolve any internal ./ cleanly without allowing ..
    parts: list[str] = []
    for seg in clean.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            raise StatementParseError("invalid_xlsx", 422, "XLSX obsahuje neplatnú cestu v reláciách.")
        parts.append(seg)
    return "/".join(parts)


def _resolve_xlsx_sheets(
    zf: zipfile.ZipFile,
    names: set[str],
    *,
    budget: dict[str, int],
    max_entry_bytes: int,
    max_uncompressed_bytes: int,
) -> tuple[list[tuple[str, str]], bool]:
    """Return ([(sheet_name, zip_member_path), ...], date1904)."""
    date1904 = False
    if "xl/workbook.xml" not in names:
        # Minimal fallback if workbook.xml is missing but sheet1.xml exists
        if "xl/worksheets/sheet1.xml" in names:
            return [("Sheet1", "xl/worksheets/sheet1.xml")], False
        raise StatementParseError("invalid_xlsx", 422, "XLSX neobsahuje xl/workbook.xml ani hárok.")

    wb_raw = _safe_zip_read(
        zf,
        "xl/workbook.xml",
        budget=budget,
        max_entry_bytes=max_entry_bytes,
        max_uncompressed_bytes=max_uncompressed_bytes,
    )
    wb_root = _safe_parse_xml(wb_raw, context="xl/workbook.xml")
    for el in wb_root.iter():
        if _xml_local(el.tag) == "workbookPr":
            if el.attrib.get("date1904") in ("1", "true", "True"):
                date1904 = True

    rels_map: dict[str, str] = {}
    if "xl/_rels/workbook.xml.rels" in names:
        rels_raw = _safe_zip_read(
            zf,
            "xl/_rels/workbook.xml.rels",
            budget=budget,
            max_entry_bytes=max_entry_bytes,
            max_uncompressed_bytes=max_uncompressed_bytes,
        )
        rels_root = _safe_parse_xml(rels_raw, context="xl/_rels/workbook.xml.rels")
        for rel in rels_root:
            if _xml_local(rel.tag) == "Relationship":
                rid = rel.attrib.get("Id")
                target = rel.attrib.get("Target")
                if rid and target:
                    rels_map[rid] = _normalize_zip_target(target)

    sheets: list[tuple[str, str]] = []
    sheet_idx = 0
    for el in wb_root.iter():
        if _xml_local(el.tag) == "sheet":
            sheet_idx += 1
            sname = el.attrib.get("name") or f"Sheet{sheet_idx}"
            rid = _xml_attr(el, "id")
            target = rels_map.get(rid) if rid else None
            if target is None:
                candidate = f"xl/worksheets/sheet{sheet_idx}.xml"
                if candidate in names:
                    target = candidate
            if target and target in names:
                sheets.append((sname, target))
    if not sheets:
        raise StatementParseError("invalid_xlsx", 422, "XLSX neobsahuje žiadny čitateľný hárok.")
    return sheets, date1904


def _read_xlsx_grid(
    raw_bytes: bytes,
    *,
    max_rows: int,
    max_uncompressed_bytes: int,
    max_entry_bytes: int,
    max_zip_entries: int,
    sheet: str | int | None = None,
) -> tuple[list[tuple[int, list[Any]]], str, list[str], bool, list[dict[str, Any]]]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes), "r")
    except (zipfile.BadZipFile, zlib.error, OSError) as exc:
        raise StatementParseError("invalid_xlsx", 422, "Súbor nie je platný XLSX (ZIP) archív.") from exc

    file_warnings: list[dict[str, Any]] = []
    with zf:
        infos = zf.infolist()
        if len(infos) > max_zip_entries:
            raise StatementParseError(
                "zip_bomb_detected",
                422,
                f"XLSX archív obsahuje priveľa položiek ({len(infos)} > {max_zip_entries}).",
            )
        declared_total = 0
        names: set[str] = set()
        for info in infos:
            fname = info.filename
            if fname.startswith("/") or "\\" in fname or ".." in Path(fname).parts:
                raise StatementParseError("invalid_xlsx", 422, "XLSX archív obsahuje nepovolenú cestu.")
            if info.flag_bits & 0x1:
                raise StatementParseError("invalid_xlsx", 422, "Zašifrované XLSX súbory nie sú podporované.")
            if info.file_size > max_entry_bytes:
                raise StatementParseError(
                    "zip_bomb_detected",
                    422,
                    f"XLSX položka {fname} prekračuje povolenú veľkosť.",
                )
            declared_total += info.file_size
            if declared_total > max_uncompressed_bytes:
                raise StatementParseError(
                    "zip_bomb_detected",
                    422,
                    "XLSX archív prekračuje povolenú celkovú dekomprimovanú veľkosť.",
                )
            names.add(fname)

        budget = {"total_read": 0}
        sheets, date1904 = _resolve_xlsx_sheets(
            zf,
            names,
            budget=budget,
            max_entry_bytes=max_entry_bytes,
            max_uncompressed_bytes=max_uncompressed_bytes,
        )
        sheet_names = [s[0] for s in sheets]
        selected_name: str
        selected_target: str
        if sheet is None:
            selected_name, selected_target = sheets[0]
        elif isinstance(sheet, int) and not isinstance(sheet, bool):
            if not (0 <= sheet < len(sheets)):
                raise StatementParseError("sheet_not_found", 422, f"Hárok s indexom {sheet} neexistuje.")
            selected_name, selected_target = sheets[sheet]
        elif isinstance(sheet, str):
            exact = [s for s in sheets if s[0] == sheet]
            if exact:
                selected_name, selected_target = exact[0]
            else:
                ci = [s for s in sheets if s[0].casefold() == sheet.casefold()]
                if not ci:
                    raise StatementParseError("sheet_not_found", 422, f"Hárok {sheet!r} sa nenašiel.")
                selected_name, selected_target = ci[0]
        else:
            raise StatementParseError("invalid_request", 422, "Neplatný parameter sheet.")

        shared_strings = _parse_xlsx_shared_strings(
            zf,
            names,
            budget=budget,
            max_entry_bytes=max_entry_bytes,
            max_uncompressed_bytes=max_uncompressed_bytes,
        )
        xf_kinds = _parse_xlsx_styles(
            zf,
            names,
            budget=budget,
            max_entry_bytes=max_entry_bytes,
            max_uncompressed_bytes=max_uncompressed_bytes,
        )
        ws_raw = _safe_zip_read(
            zf,
            selected_target,
            budget=budget,
            max_entry_bytes=max_entry_bytes,
            max_uncompressed_bytes=max_uncompressed_bytes,
        )
        ws_root = _safe_parse_xml(ws_raw, context=selected_target)

    sheet_data = None
    for child in ws_root:
        if _xml_local(child.tag) == "sheetData":
            sheet_data = child
            break
    if sheet_data is None:
        return [], selected_name, sheet_names, date1904, file_warnings

    grid: list[tuple[int, list[Any]]] = []
    seq_row_num = 0
    non_empty_rows = 0
    for row_el in sheet_data:
        if _xml_local(row_el.tag) != "row":
            continue
        r_attr = row_el.attrib.get("r")
        if r_attr and r_attr.isdigit():
            row_num = int(r_attr)
            seq_row_num = row_num
        else:
            seq_row_num += 1
            row_num = seq_row_num

        cells_by_col: dict[int, Any] = {}
        next_col = 0
        for c_el in row_el:
            if _xml_local(c_el.tag) != "c":
                continue
            ref = c_el.attrib.get("r")
            if ref:
                m_ref = _CELL_REF_RE.match(ref)
                if not m_ref:
                    file_warnings.append({"code": "invalid_cell_ref", "row_number": row_num, "ref": ref})
                    col_idx = next_col
                else:
                    col_idx = _col_letters_to_index(m_ref.group(1))
            else:
                col_idx = next_col
            next_col = col_idx + 1
            if col_idx >= DEFAULT_MAX_COLS:
                raise StatementParseError(
                    "statement_too_wide",
                    422,
                    f"XLSX riadok {row_num} má stĺpec mimo povolený rozsah ({col_idx + 1} > {DEFAULT_MAX_COLS}).",
                )

            ctype = c_el.attrib.get("t")
            style_s = c_el.attrib.get("s")
            style_kind = (
                xf_kinds[int(style_s)]
                if style_s and style_s.isdigit() and int(style_s) < len(xf_kinds)
                else None
            )

            val: Any = ""
            if ctype == "inlineStr":
                parts: list[str] = []
                for sub in c_el:
                    if _xml_local(sub.tag) == "is":
                        parts.extend(t.text or "" for t in sub.iter() if _xml_local(t.tag) == "t")
                val = "".join(parts)
            else:
                v_el = None
                for sub in c_el:
                    if _xml_local(sub.tag) == "v":
                        v_el = sub
                        break
                raw_text = (v_el.text or "") if v_el is not None else ""
                if ctype == "s":
                    if raw_text.strip().isdigit():
                        sidx = int(raw_text.strip())
                        if 0 <= sidx < len(shared_strings):
                            val = shared_strings[sidx]
                        else:
                            val = ""
                            file_warnings.append(
                                {"code": "shared_string_out_of_range", "row_number": row_num, "index": sidx}
                            )
                    else:
                        val = ""
                elif ctype == "str":
                    val = raw_text
                elif ctype == "b":
                    val = "TRUE" if raw_text.strip() == "1" else "FALSE" if raw_text.strip() == "0" else raw_text
                elif ctype == "e":
                    val = raw_text
                    file_warnings.append(
                        {"code": "excel_cell_error", "row_number": row_num, "value": raw_text}
                    )
                else:
                    # Numeric (or date serial if style_kind is set)
                    stripped = raw_text.strip()
                    if stripped and style_kind in ("date", "datetime"):
                        try:
                            serial = Decimal(stripped)
                        except InvalidOperation:
                            val = stripped
                        else:
                            dt_obj = _excel_serial_to_datetime(serial, date1904=date1904)
                            if dt_obj is not None:
                                eff_prec = (
                                    "datetime"
                                    if (style_kind == "datetime" or serial != int(serial))
                                    else "date"
                                )
                                val = ("__excel_date__", dt_obj, eff_prec)
                            else:
                                val = stripped
                    else:
                        val = stripped
            cells_by_col[col_idx] = val

        if not cells_by_col:
            continue
        max_col = max(cells_by_col)
        row_list = [cells_by_col.get(i, "") for i in range(max_col + 1)]
        if not any(_cell_to_display_str(c).strip() for c in row_list):
            continue
        non_empty_rows += 1
        if non_empty_rows > max_rows + 15:
            raise StatementParseError(
                "statement_too_many_rows",
                422,
                f"Výpis prekračuje maximálny počet riadkov ({max_rows}).",
            )
        grid.append((row_num, row_list))

    return grid, selected_name, sheet_names, date1904, file_warnings


def _cell_to_display_str(val: Any) -> str:
    if isinstance(val, tuple) and len(val) == 3 and val[0] == "__excel_date__":
        dt_obj: datetime = val[1]
        return dt_obj.strftime("%Y-%m-%d") if val[2] == "date" else dt_obj.strftime("%Y-%m-%d %H:%M:%S")
    if val is None:
        return ""
    return str(val)


# --------------------------------------------------------------------------- #
# Row Header Detection & Semantic Normalization
# --------------------------------------------------------------------------- #

def _find_header_index(grid: list[tuple[int, list[Any]]]) -> tuple[int, list[str], dict[int, str]]:
    """Locate header row among first 15 non-empty rows."""
    best_idx = 0
    best_hits = -1
    best_mapping: dict[int, str] = {}
    for idx, (_, cells) in enumerate(grid[:15]):
        mapping: dict[int, str] = {}
        seen_canonical: set[str] = set()
        for col_i, cell in enumerate(cells):
            tok = _norm_token(_cell_to_display_str(cell))
            canon = _HEADER_ALIASES.get(tok)
            if canon and canon not in seen_canonical:
                mapping[col_i] = canon
                seen_canonical.add(canon)
        hits = len(mapping)
        if hits >= 2:
            raw_headers = [_cell_to_display_str(c).strip() for c in cells]
            return idx, raw_headers, mapping
        if hits > best_hits:
            best_hits = hits
            best_idx = idx
            best_mapping = mapping
    raw_headers = [_cell_to_display_str(c).strip() for c in grid[best_idx][1]]
    return best_idx, raw_headers, best_mapping


def _classify_row_kind(
    *,
    raw_type: str | None,
    external_ticket_id: str | None,
    stake_minor: int | None,
    payout_minor: int | None,
    amount_minor: int | None,
    fee_minor: int | None,
    odds: str | None,
    status: str | None,
    balance_minor: int | None,
    balance_delta_minor: int | None,
    event_text: str | None,
) -> str:
    tok = _norm_token(raw_type or "")
    has_bet_fields = any(x is not None for x in (stake_minor, payout_minor, odds, status))
    has_only_balance = (
        (balance_minor is not None or balance_delta_minor is not None)
        and not has_bet_fields
        and external_ticket_id is None
        and amount_minor is None
        and fee_minor is None
    )

    if tok in _TYPE_BALANCE:
        if not has_bet_fields and external_ticket_id is None:
            return "balance_only"
    if tok in _TYPE_DEPOSIT:
        return "deposit"
    if tok in _TYPE_WITHDRAWAL:
        return "withdrawal"
    if tok in _TYPE_FEE:
        return "fee"
    if tok in _TYPE_ADJUSTMENT:
        return "adjustment"
    if tok == "vklad":
        # Slovak "Vklad" in Type column = deposit when no bet fields/odds/status exist
        if not has_bet_fields and (amount_minor is None or amount_minor >= 0):
            return "deposit"
        return "bet"
    if tok in _TYPE_BET:
        return "bet"
    # Substring checks for multi-word raw_type strings
    if tok:
        if any(k in tok for k in ("vyber", "withdraw")):
            return "withdrawal"
        if any(k in tok for k in ("dobit", "dotac", "deposit", "vklad_na", "vklad_kart")):
            return "deposit"
        if any(k in tok for k in ("poplat", "fee", "tax", "dan")):
            return "fee"
        if any(k in tok for k in ("zostatok", "balance", "snapshot")) and not has_bet_fields and external_ticket_id is None:
            return "balance_only"
        if any(k in tok for k in ("tiket", "stavk", "bet", "vyhr", "cashout", "cash_out", "storno", "refund")):
            return "bet"
        if any(k in tok for k in ("bonus", "oprava", "adjust", "korekci", "prevod", "transfer")):
            return "adjustment"

    if has_only_balance:
        return "balance_only"
    if has_bet_fields:
        return "bet"

    # Check event/description hint when Type is absent and Amount is present
    ev_tok = _norm_token(event_text or "")
    if amount_minor is not None and external_ticket_id is None:
        if any(k in ev_tok for k in ("vyber", "withdraw")):
            return "withdrawal"
        if any(k in ev_tok for k in ("dobit", "dotac", "deposit", "vklad_na", "vklad_kart")):
            return "deposit"
        if any(k in ev_tok for k in ("poplat", "fee")):
            return "fee"
        if any(k in ev_tok for k in ("zostatok", "balance")) and (balance_minor is not None or balance_delta_minor is not None):
            return "balance_only"

    if external_ticket_id is not None:
        return "bet"
    if balance_minor is not None or balance_delta_minor is not None:
        if not has_bet_fields and external_ticket_id is None and amount_minor is None:
            return "balance_only"
    return "unknown"


def _is_footer_row(raw_map: dict[str, str], parsed_ticket_id: str | None, ts_us: int | None, status: str | None) -> bool:
    if ts_us is not None or status is not None:
        return False
    first_vals = [v.strip() for v in raw_map.values() if v.strip()][:2]
    if not first_vals:
        return False
    if _norm_token(first_vals[0]) in _FOOTER_TOKENS:
        return True
    if parsed_ticket_id and _norm_token(parsed_ticket_id) in _FOOTER_TOKENS:
        return True
    return False


def parse_statement_bytes(
    raw_bytes: bytes,
    filename: str,
    *,
    bookmaker: str | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_rows: int = DEFAULT_MAX_ROWS,
    default_currency: str = "EUR",
    scale: int = 2,
    timezone_name: str = "Europe/Bratislava",
    sheet: str | int | None = None,
    max_uncompressed_bytes: int | None = None,
    max_zip_entries: int = DEFAULT_MAX_ZIP_ENTRIES,
) -> dict[str, Any]:
    """Parse an offline CSV or XLSX bookmaker statement into normalized StatementRows.

    Never performs network calls, never silently discards unparseable rows, and
    converts all money values via Decimal to exact integer minor units.
    """
    if not isinstance(raw_bytes, (bytes, bytearray)):
        raise StatementParseError("invalid_statement", 422, "Obsah výpisu musí byť bajtové pole.")
    raw_bytes = bytes(raw_bytes)
    if not raw_bytes:
        raise StatementParseError("invalid_statement", 422, "Súbor výpisu je prázdny.")
    if len(raw_bytes) > max_bytes:
        raise StatementParseError(
            "statement_too_large",
            413,
            f"Súbor výpisu prekračuje maximálnu povolenú veľkosť ({max_bytes} B).",
        )
    if not isinstance(filename, str) or not filename.strip():
        raise StatementParseError("invalid_statement", 422, "Chýba názov súboru výpisu.")
    clean_filename = Path(filename.strip()).name
    ext = Path(clean_filename).suffix.lower()
    if ext not in (".csv", ".xlsx"):
        raise StatementParseError(
            "unsupported_format",
            422,
            f"Nepodporovaný formát súboru {ext!r}; povolené sú iba .csv a .xlsx.",
        )

    default_book = _require_bookmaker(bookmaker) if bookmaker is not None else None
    cur_default = _validate_currency(default_currency)
    if type(scale) is not int or not (0 <= scale <= 6):
        raise StatementParseError("invalid_request", 422, "Škála musí byť celé číslo 0..6.")
    if cur_default == "EUR" and scale != 2:
        raise StatementParseError("invalid_request", 422, "EUR vyžaduje škálu 2.")
    try:
        tz = ZoneInfo(timezone_name)
    except Exception as exc:
        raise StatementParseError("invalid_request", 422, f"Neplatná časová zóna: {timezone_name!r}") from exc

    file_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    file_warnings: list[dict[str, Any]] = []
    encoding: str | None = None
    delimiter: str | None = None
    sheet_name: str | None = None
    sheets: list[str] = []
    date1904 = False

    if ext == ".csv":
        fmt = "csv"
        grid, encoding, delimiter = _read_csv_grid(raw_bytes, max_rows=max_rows)
    else:
        fmt = "xlsx"
        uncomp_limit = (
            max_uncompressed_bytes
            if max_uncompressed_bytes is not None
            else max(DEFAULT_MAX_UNCOMPRESSED_BYTES, max_bytes * 5)
        )
        entry_limit = min(uncomp_limit, max(DEFAULT_MAX_ENTRY_BYTES, max_bytes * 3))
        grid, sheet_name, sheets, date1904, xlsx_warns = _read_xlsx_grid(
            raw_bytes,
            max_rows=max_rows,
            max_uncompressed_bytes=uncomp_limit,
            max_entry_bytes=entry_limit,
            max_zip_entries=max_zip_entries,
            sheet=sheet,
        )
        file_warnings.extend(xlsx_warns)

    if not grid:
        return {
            "filename": clean_filename,
            "format": fmt,
            "encoding": encoding,
            "delimiter": delimiter,
            "sheet_name": sheet_name,
            "sheets": sheets,
            "sha256": file_sha256,
            "byte_size": len(raw_bytes),
            "bookmaker": default_book,
            "currency": cur_default,
            "scale": scale,
            "headers_raw": [],
            "header_map": {},
            "unmapped_headers": [],
            "header_row_number": None,
            "rows": [],
            "warnings": file_warnings + [{"code": "empty_statement", "message": "Výpis neobsahuje žiadne riadky."}],
            "errors": [],
            "stats": {
                "total_rows": 0,
                "valid_rows": 0,
                "error_rows": 0,
                "warning_rows": 0,
                "bet_rows": 0,
                "cashflow_rows": 0,
                "balance_only_rows": 0,
                "unknown_rows": 0,
            },
        }

    header_idx, headers_raw, col_to_canon = _find_header_index(grid)
    header_row_number = grid[header_idx][0]
    data_grid = grid[header_idx + 1:]
    if len(data_grid) > max_rows:
        raise StatementParseError(
            "statement_too_many_rows",
            422,
            f"Výpis obsahuje {len(data_grid)} riadkov (limit je {max_rows}).",
        )

    if not col_to_canon:
        file_warnings.append({
            "code": "no_recognized_headers",
            "row_number": header_row_number,
            "message": "Nenašli sa rozpoznané hlavičky stĺpcov.",
        })

    # Either label alone is a legacy placement alias. With both, match tickets
    # by placement regardless of column order. Other duplicates stay strict.
    header_tokens = [_norm_token(h) for h in headers_raw]
    timestamp_headers = [t for t in header_tokens if _HEADER_ALIASES.get(t) == "timestamp"]
    ticket_close_col = None
    if sorted(timestamp_headers) == ["datum_podania", "datum_uzavretia"]:
        ticket_close_col = header_tokens.index("datum_uzavretia")
        col_to_canon.pop(ticket_close_col, None)
        col_to_canon[header_tokens.index("datum_podania")] = "timestamp"

    # Disambiguate raw header labels so raw dict never overwrites duplicate/blank columns
    unique_headers: list[str] = []
    seen_header_counts: dict[str, int] = defaultdict(int)
    for i, h in enumerate(headers_raw):
        base = h if h else f"col_{i + 1}"
        seen_header_counts[base] += 1
        unique_headers.append(base if seen_header_counts[base] == 1 else f"{base}_{seen_header_counts[base]}")

    header_map: dict[str, str] = {}
    unmapped_headers: list[str] = []
    for i, uh in enumerate(unique_headers):
        if i in col_to_canon:
            header_map[uh] = col_to_canon[i]
        else:
            unmapped_headers.append(uh)

    prefer_comma_decimal = delimiter == ";"
    canon_to_col = {canon: col_i for col_i, canon in col_to_canon.items()}
    # Never silently discard a second populated origin, balance or observation time.
    duplicate_columns = [
        (i, canon) for i, token in enumerate(header_tokens)
        if i not in col_to_canon and (canon := _HEADER_ALIASES.get(token))
        in {"bookmaker", "currency", "balance", "timestamp", "time"}
    ]

    parsed_rows: list[dict[str, Any]] = []
    all_errors: list[dict[str, Any]] = []
    stats = {
        "total_rows": 0,
        "valid_rows": 0,
        "error_rows": 0,
        "warning_rows": 0,
        "bet_rows": 0,
        "cashflow_rows": 0,
        "balance_only_rows": 0,
        "unknown_rows": 0,
    }

    for row_number, cells in data_grid:
        row_warnings: list[str] = []
        row_errors: list[str] = []

        # Preserve every original cell value in raw dict
        raw_map: dict[str, str] = {}
        for i, uh in enumerate(unique_headers):
            raw_map[uh] = _cell_to_display_str(cells[i]).strip() if i < len(cells) else ""
        if len(cells) > len(unique_headers):
            row_warnings.append("extra_columns")
            for extra_i, extra_val in enumerate(cells[len(unique_headers):], start=1):
                raw_map[f"_extra_{extra_i}"] = _cell_to_display_str(extra_val).strip()

        def _get_cell(canon: str) -> Any:
            col_i = canon_to_col.get(canon)
            if col_i is None or col_i >= len(cells):
                return None
            return cells[col_i]

        def _get_str(canon: str) -> str | None:
            val = _get_cell(canon)
            if val is None:
                return None
            s = _cell_to_display_str(val).strip()
            return s if s else None

        # Ticket ID
        ext_id = _get_str("external_ticket_id")
        if ext_id is not None and ext_id.lower() in _EMPTY_NUMERIC_TOKENS:
            ext_id = None
        if ext_id is not None and _SENSITIVE.search(ext_id):
            row_errors.append("unsafe_external_ticket_id")
            ext_id = None

        # Bookmaker
        raw_book = _get_str("bookmaker")
        row_book = default_book
        if raw_book is not None:
            norm_b = normalize_bookmaker(raw_book)
            if norm_b is None:
                row_warnings.append(f"unknown_bookmaker:{raw_book}")
                row_book = None
            else:
                if default_book is not None and norm_b != default_book:
                    row_warnings.append(f"bookmaker_mismatch:{norm_b}!={default_book}")
                row_book = norm_b

        # Explicit currency
        raw_cur = _get_str("currency")
        row_currency = cur_default
        currency_explicit = False
        if raw_cur is not None:
            parsed_cur = _parse_currency_token(raw_cur)
            if parsed_cur is None:
                row_errors.append(f"invalid_currency:{raw_cur}")
            else:
                row_currency = parsed_cur
                currency_explicit = True

        # Money fields
        detected_currencies: set[str] = set()

        def _parse_money(canon: str, *, allow_negative: bool) -> int | None:
            s = _get_str(canon)
            if s is None:
                return None
            dec, det_cur, err = _parse_decimal_str(s, prefer_comma_decimal=prefer_comma_decimal)
            if det_cur:
                detected_currencies.add(det_cur)
            if err:
                row_errors.append(f"{canon}:{err}")
                return None
            if dec is None:
                return None
            minor, merr = _decimal_to_minor(dec, scale=scale, allow_negative=allow_negative)
            if merr:
                row_errors.append(f"{canon}:{merr}")
                return None
            return minor

        stake_raw_minor = _parse_money("stake", allow_negative=True)
        stake_minor: int | None = None
        if stake_raw_minor is not None:
            if stake_raw_minor < 0:
                # Some statements display bet stake as negative cash outflow (-50,00)
                stake_minor = abs(stake_raw_minor)
                row_warnings.append("negative_stake_normalized_to_positive")
            elif stake_raw_minor == 0:
                stake_minor = 0
                row_warnings.append("zero_stake")
            else:
                stake_minor = stake_raw_minor

        payout_minor = _parse_money("payout", allow_negative=False)
        amount_minor = _parse_money("amount", allow_negative=True)
        fee_minor = _parse_money("fee", allow_negative=False)
        balance_minor = _parse_money("balance", allow_negative=True)
        balance_delta_minor = _parse_money("balance_delta", allow_negative=True)

        if not currency_explicit and len(detected_currencies) == 1:
            row_currency = next(iter(detected_currencies))
        elif detected_currencies - {row_currency}:
            row_errors.append("mixed_currencies_in_row")

        # Odds
        odds_str: str | None = None
        raw_odds = _get_str("odds")
        if raw_odds is not None:
            dec_odds, _, oerr = _parse_decimal_str(
                raw_odds, prefer_comma_decimal=prefer_comma_decimal, is_odds=True
            )
            if oerr:
                row_errors.append(f"odds:{oerr}")
            elif dec_odds is not None:
                if dec_odds < Decimal("1"):
                    row_errors.append("odds:must_be_gt_1")
                elif dec_odds > Decimal("1000000") or abs(dec_odds.adjusted()) > 9:
                    row_errors.append("odds:odds_overflow")
                elif dec_odds == Decimal("1"):
                    odds_str = "1"
                    row_warnings.append("unit_odds")
                else:
                    try:
                        odds_str = _canonical_odds(dec_odds)
                    except (DecimalException, ValueError, OverflowError):
                        row_errors.append("odds:odds_overflow")

        # Status
        raw_status = _get_str("status")
        norm_status = _normalize_status(raw_status)
        if raw_status is not None and norm_status is None:
            row_warnings.append(f"unrecognized_status:{raw_status}")

        # Timestamps
        raw_ts_cell = _get_cell("timestamp")
        raw_time_str = _get_str("time")
        ts_us, ts_iso, ts_prec, ts_warns, ts_err = _parse_timestamp(
            raw_ts_cell, raw_time=raw_time_str, tz=tz, date1904=date1904
        )
        row_warnings.extend(ts_warns)
        if ts_err:
            row_errors.append(f"timestamp:{ts_err}")

        raw_settled_cell = _get_cell("settled_timestamp")
        settled_us, settled_iso, _, st_warns, st_err = _parse_timestamp(
            raw_settled_cell, tz=tz, date1904=date1904
        )
        row_warnings.extend(st_warns)
        if st_err:
            row_errors.append(f"settled_timestamp:{st_err}")

        raw_type = _get_str("row_type")
        event_text = _get_str("event")

        # Footer/total row detection (preserve with warning, do not treat as bet)
        if _is_footer_row(raw_map, ext_id, ts_us, norm_status):
            row_kind = "unknown"
            row_warnings.append("summary_or_footer_row")
        else:
            row_kind = _classify_row_kind(
                raw_type=raw_type,
                external_ticket_id=ext_id,
                stake_minor=stake_minor,
                payout_minor=payout_minor,
                amount_minor=amount_minor,
                fee_minor=fee_minor,
                odds=odds_str,
                status=norm_status,
                balance_minor=balance_minor,
                balance_delta_minor=balance_delta_minor,
                event_text=event_text,
            )

        for i, canon in duplicate_columns:
            value = _cell_to_display_str(cells[i]).strip() if i < len(cells) else ""
            if not value or value == _get_str(canon):
                continue
            if i == ticket_close_col and row_kind == "bet" and ts_us is not None:
                # The closing date is not proof of settlement or of the time
                # of a balance printed on the same ticket.
                closed_us, _, _, _, _ = _parse_timestamp(cells[i], tz=tz, date1904=date1904)
                if closed_us is not None:
                    if balance_minor is not None:
                        row_warnings.append("ambiguous_balance_time")
                    continue
            row_errors.append(f"conflicting_columns:{canon}")

        # For bet rows in transaction-ledger statements using a single signed `amount` column
        if row_kind == "bet" and amount_minor is not None:
            type_tok = _norm_token(raw_type or "")
            if stake_minor is None and amount_minor < 0:
                stake_minor = -amount_minor
            elif payout_minor is None and amount_minor > 0 and (
                norm_status in ("won", "void", "cash_out")
                or any(k in type_tok for k in ("vyhr", "win", "payout", "cashout", "cash_out", "refund", "storno", "vraten"))
            ):
                payout_minor = amount_minor

        # Normalize cashflow signed amount_minor if stake/payout were used on cashflow row
        if row_kind in ("deposit", "withdrawal", "fee", "adjustment") and amount_minor is None:
            if row_kind == "deposit" and stake_minor is not None:
                amount_minor = abs(stake_minor)
                stake_minor = None
            elif row_kind == "deposit" and payout_minor is not None:
                amount_minor = abs(payout_minor)
                payout_minor = None
            elif row_kind == "withdrawal" and payout_minor is not None:
                amount_minor = -abs(payout_minor)
                payout_minor = None
            elif row_kind == "withdrawal" and stake_minor is not None:
                amount_minor = -abs(stake_minor)
                stake_minor = None
            elif row_kind == "fee" and fee_minor is not None:
                amount_minor = -abs(fee_minor)

        # Normalize sign consistency on explicit cashflow kinds
        if row_kind == "deposit" and amount_minor is not None and amount_minor < 0:
            row_warnings.append("negative_deposit_amount")
        elif row_kind == "withdrawal" and amount_minor is not None and amount_minor > 0:
            amount_minor = -amount_minor

        # Stable deterministic row_id
        row_digest = hashlib.sha256(
            _json({"row_number": row_number, "raw": raw_map}).encode("utf-8")
        ).hexdigest()[:12]
        row_id = f"r{row_number}:{row_digest}"

        parse_ok = not row_errors
        row_obj: dict[str, Any] = {
            "row_number": row_number,
            "row_id": row_id,
            "row_kind": row_kind,
            "bookmaker": row_book,
            "external_ticket_id": ext_id,
            "timestamp_us": ts_us,
            "timestamp_iso": ts_iso,
            "timestamp_precision": ts_prec,
            "settled_timestamp_us": settled_us,
            "settled_timestamp_iso": settled_iso,
            "currency": row_currency,
            "scale": scale,
            "stake_minor": stake_minor,
            "payout_minor": payout_minor,
            "amount_minor": amount_minor,
            "fee_minor": fee_minor,
            "balance_minor": balance_minor,
            "balance_delta_minor": balance_delta_minor,
            "odds": odds_str,
            "status": norm_status,
            "raw_status": raw_status,
            "raw_type": raw_type,
            "event": event_text,
            "raw": raw_map,
            "warnings": row_warnings,
            "errors": row_errors,
            "parse_ok": parse_ok,
        }
        parsed_rows.append(row_obj)

        stats["total_rows"] += 1
        if parse_ok:
            stats["valid_rows"] += 1
        else:
            stats["error_rows"] += 1
            all_errors.append({"row_number": row_number, "row_id": row_id, "errors": list(row_errors)})
        if row_warnings:
            stats["warning_rows"] += 1
        if row_kind == "bet":
            stats["bet_rows"] += 1
        elif row_kind in ("deposit", "withdrawal", "fee", "adjustment"):
            stats["cashflow_rows"] += 1
        elif row_kind == "balance_only":
            stats["balance_only_rows"] += 1
        else:
            stats["unknown_rows"] += 1

    return {
        "filename": clean_filename,
        "format": fmt,
        "encoding": encoding,
        "delimiter": delimiter,
        "sheet_name": sheet_name,
        "sheets": sheets,
        "sha256": file_sha256,
        "byte_size": len(raw_bytes),
        "bookmaker": default_book,
        "currency": cur_default,
        "scale": scale,
        "headers_raw": headers_raw,
        "header_map": header_map,
        "unmapped_headers": unmapped_headers,
        "header_row_number": header_row_number,
        "rows": parsed_rows,
        "warnings": file_warnings,
        "errors": all_errors,
        "stats": stats,
    }


# --------------------------------------------------------------------------- #
# SQLite / Ledger Connection Helpers
# --------------------------------------------------------------------------- #

def _rows_as_dicts(cursor: sqlite3.Cursor) -> list[dict[str, Any]]:
    cols = [d[0] for d in cursor.description]
    return [dict(zip(cols, row)) for row in cursor.fetchall()]


def _one_as_dict(cursor: sqlite3.Cursor) -> dict[str, Any] | None:
    row = cursor.fetchone()
    if row is None:
        return None
    cols = [d[0] for d in cursor.description]
    return dict(zip(cols, row))


@contextmanager
def _read_db(store_or_conn):
    if hasattr(store_or_conn, "locked") and callable(store_or_conn.locked):
        with store_or_conn.locked(write=False) as db:
            yield db
    elif isinstance(store_or_conn, sqlite3.Connection):
        yield store_or_conn
    else:
        raise BetError("invalid_request", 422, "Nepodporovaný objekt úložiska/databázy.")


@contextmanager
def _write_db(store_or_conn):
    if hasattr(store_or_conn, "locked") and callable(store_or_conn.locked):
        with store_or_conn.locked(write=True) as db:
            yield db
    elif isinstance(store_or_conn, sqlite3.Connection):
        if store_or_conn.in_transaction:
            store_or_conn.execute("SAVEPOINT statement_confirm")
            try:
                yield store_or_conn
            except BaseException:
                store_or_conn.execute("ROLLBACK TO statement_confirm")
                store_or_conn.execute("RELEASE statement_confirm")
                raise
            else:
                store_or_conn.execute("RELEASE statement_confirm")
        else:
            with transaction(store_or_conn) as db:
                db.execute("PRAGMA foreign_keys = ON")
                db.execute("PRAGMA defer_foreign_keys = ON")
                yield db
    else:
        raise BetError("invalid_request", 422, "Nepodporovaný objekt úložiska/databázy.")


def _now_us_of(store_or_conn, now_us: int | None) -> int:
    if now_us is not None:
        if type(now_us) is not int or now_us <= 0:
            raise BetError("invalid_request", 422, "Neplatný now_us.")
        return now_us
    if hasattr(store_or_conn, "now") and callable(store_or_conn.now):
        return int(store_or_conn.now())
    return time.time_ns() // 1000


def _book_at(db: sqlite3.Connection, account_id: str, observed_us: int) -> int:
    row = db.execute(
        "SELECT COALESCE(SUM(x.cash), 0) FROM entries x JOIN events e ON e.seq = x.seq"
        " WHERE x.account = ? AND e.reverses IS NULL"
        " AND NOT EXISTS (SELECT 1 FROM events r WHERE r.reverses = e.seq)"
        " AND e.effective_us <= ?",
        (account_id, observed_us),
    ).fetchone()
    return int(row[0] or 0)


# --------------------------------------------------------------------------- #
# Ledger Read Projections for Statement Reconciliation
# --------------------------------------------------------------------------- #

def _load_target_accounts(
    db: sqlite3.Connection,
    *,
    bookmaker: str,
    currency: str,
    account_id: str | None = None,
) -> list[dict[str, Any]]:
    sql = "SELECT id, book, alias, currency, scale, status, version, reconciled_us FROM accounts WHERE book = ? AND currency = ?"
    params: list[Any] = [bookmaker, currency]
    if account_id is not None:
        sql += " AND id = ?"
        params.append(account_id)
    sql += " ORDER BY alias, id"
    return _rows_as_dicts(db.execute(sql, params))


def _account_scale(accounts):
    scales = {a["scale"] for a in accounts}
    if len(scales) > 1:
        raise BetError("invalid_request", 422, "Rôzne mierky vyžadujú výber konkrétneho účtu.")
    return next(iter(scales), 2)


def statement_scale(store_or_conn, bookmaker, currency, account_id):
    with _read_db(store_or_conn) as db:
        return _account_scale(_load_target_accounts(
            db, bookmaker=_require_bookmaker(bookmaker), currency=_validate_currency(currency), account_id=account_id))


def _same_account_origin(row, book, currency, scale):
    return (row.get("bookmaker") == book and row.get("currency") == currency
            and type(row.get("scale")) is int and row["scale"] == scale)


def _row_matches_account(row, book, currency, scale):
    return (_same_account_origin(row, book, currency, scale)
            and row.get("parse_ok") is True and not row.get("errors"))


def _snapshot_time(row):
    ts = row.get("timestamp_us")
    if (type(ts) is not int or not 0 < ts <= MAX_INT or type(row.get("balance_minor")) is not int
            or {"ambiguous_dst_time", "ambiguous_balance_time", "summary_or_footer_row"}.intersection(
                row.get("warnings") or [])):
        return None
    if row.get("timestamp_precision") == "date":
        return _local_day_bounds(ts)[1] - 1
    return ts if row.get("timestamp_precision") == "datetime" else None


_NON_BALANCE_FIELDS = frozenset({
    "odds", "stake", "payout", "amount", "fee", "balance_delta", "settled_timestamp",
    "unsafe_external_ticket_id",
})


def _observation_time(row, book, currency, scale):
    """A readable balance can contradict another row without qualifying for confirmation."""
    if not _same_account_origin(row, book, currency, scale):
        return None
    # Only errors unrelated to the observation are safe to ignore. In particular,
    # an invalid currency may leave the default currency in the parsed row.
    for error in row.get("errors") or ():
        if not isinstance(error, str) or error.partition(":")[0] not in _NON_BALANCE_FIELDS:
            return None
    return _snapshot_time(row)


def _conflicting_snapshot_times(rows, book, currency, scale):
    """Compare readable observations at the same ledger cutoff, independent of row order."""
    first = {}
    conflicts = set()
    for row in rows:
        when = _observation_time(row, book, currency, scale)
        if when is not None and first.setdefault(when, row["balance_minor"]) != row["balance_minor"]:
            conflicts.add(when)
    return conflicts


def _load_ledger_tickets(db: sqlite3.Connection, account_ids: list[str]) -> list[dict[str, Any]]:
    if not account_ids:
        return []
    ph = ",".join("?" for _ in account_ids)
    t_rows = _rows_as_dicts(
        db.execute(
            f"""
            SELECT t.id, t.op, t.ordinal, t.account, t.plan_rev, t.native,
                   t.planned_minor, t.planned_odds, t.submission, t.result,
                   t.external_id, t.submitted_us, t.accepted_us, t.accepted_minor,
                   t.accepted_odds, t.decided_us, t.version,
                   a.book, a.alias AS account_alias, a.currency, a.scale,
                   o.origin AS op_origin, o.state AS op_state, o.created_us AS op_created_us,
                   o.snapshot AS op_snapshot
            FROM tickets t
            JOIN accounts a ON a.id = t.account
            JOIN operations o ON o.id = t.op
            WHERE t.account IN ({ph})
            ORDER BY COALESCE(t.accepted_us, t.submitted_us, o.created_us), t.id
            """,
            account_ids,
        )
    )
    if not t_rows:
        return []

    tids = [r["id"] for r in t_rows]
    tph = ",".join("?" for _ in tids)

    attempts = {
        r["ticket"]: r
        for r in _rows_as_dicts(
            db.execute(f"SELECT * FROM attempts WHERE ticket IN ({tph})", tids)
        )
    }
    holds = {
        r["ticket"]: int(r["amount"])
        for r in _rows_as_dicts(
            db.execute(f"SELECT ticket, amount FROM holds WHERE ticket IN ({tph})", tids)
        )
    }
    entry_sums = {
        r["ticket"]: r
        for r in _rows_as_dicts(
            db.execute(
                f"""
                SELECT x.ticket,
                       COALESCE(SUM(x.open_cost), 0) AS open_cost,
                       COALESCE(SUM(x.settled_cost), 0) AS settled_cost,
                       COALESCE(SUM(x.turnover), 0) AS turnover,
                       COALESCE(SUM(x.pnl), 0) AS pnl
                FROM entries x
                JOIN events e ON e.seq = x.seq
                WHERE x.ticket IN ({tph})
                  AND e.reverses IS NULL
                  AND NOT EXISTS (SELECT 1 FROM events r WHERE r.reverses = e.seq)
                GROUP BY x.ticket
                """,
                tids,
            )
        )
    }

    # Load active events for these tickets to reconstruct exact gross/fee payouts & legacy stake
    ev_rows = _rows_as_dicts(
        db.execute(
            f"""
            SELECT seq, ticket, kind, effective_us, data
            FROM events e
            WHERE e.ticket IN ({tph})
              AND e.reverses IS NULL
              AND NOT EXISTS (SELECT 1 FROM events r WHERE r.reverses = e.seq)
            ORDER BY seq
            """,
            tids,
        )
    )
    evs_by_ticket: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for ev in ev_rows:
        ev["data"] = json.loads(ev["data"]) if isinstance(ev["data"], str) else (ev["data"] or {})
        evs_by_ticket[ev["ticket"]].append(ev)

    tickets_out: list[dict[str, Any]] = []
    for r in t_rows:
        tid = r["id"]
        att = attempts.get(tid) or {}
        es = entry_sums.get(tid) or {}
        tevs = evs_by_ticket.get(tid, [])

        # Find superseded credits (full reopen)
        reopened_seqs = {
            ev["data"].get("reopens_seq")
            for ev in tevs
            if ev["kind"] == "decision"
            and ev["data"].get("reopens_seq") is not None
            and not ev["data"].get("reopen_pending")
        }
        active_credits = [
            ev for ev in tevs if ev["kind"] == "credit" and ev["seq"] not in reopened_seqs
        ]
        legacy_imp = next((ev["data"] for ev in tevs if ev["kind"] == "legacy_import"), None)

        gross_minor = sum(int(ev["data"].get("gross_minor") or 0) for ev in active_credits)
        fee_minor = sum(int(ev["data"].get("fee_minor") or 0) for ev in active_credits)
        open_cost = int(es.get("open_cost") or 0)
        settled_cost = int(es.get("settled_cost") or 0)
        pnl_minor = int(es.get("pnl") or 0)

        # Effective payout net/gross: None if still open/unsettled, 0 if settled lost
        payout_gross_minor: int | None
        payout_net_minor: int | None
        payout_fee_minor: int | None
        if active_credits:
            payout_gross_minor = gross_minor
            payout_fee_minor = fee_minor
            payout_net_minor = gross_minor - fee_minor
        elif r["submission"] == "accepted" and r["result"] == "lost" and settled_cost > 0:
            payout_gross_minor = 0
            payout_fee_minor = 0
            payout_net_minor = 0
        else:
            payout_gross_minor = None
            payout_fee_minor = None
            payout_net_minor = None

        # Effective stake & odds
        if r["submission"] == "accepted":
            eff_stake = r["accepted_minor"]
            eff_odds = r["accepted_odds"]
            eff_ts = r["accepted_us"]
        else:
            eff_stake = (
                att.get("attempted_minor")
                or att.get("declared_minor")
                or r["planned_minor"]
                or (legacy_imp.get("stake_minor") if legacy_imp else None)
            )
            eff_odds = att.get("declared_odds") or r["planned_odds"] or (legacy_imp.get("odds") if legacy_imp else None)
            verdict_ev_us = next(
                (
                    ev["effective_us"]
                    for ev in tevs
                    if ev["kind"] in ("unknown", "reject", "record_external", "legacy_import")
                    and ev.get("effective_us") is not None
                ),
                None,
            )
            eff_ts = (
                r["submitted_us"]
                or att.get("submitted_us")
                or att.get("decided_us")
                or verdict_ev_us
                or att.get("intent_us")
                or r["op_created_us"]
            )

        # Canonical status for comparison against statement status
        sub = r["submission"]
        res = r["result"]
        if sub == "accepted":
            if res in ("open", "none"):
                canon_status = "open"
            elif res in ("void", "cancelled", "refunded"):
                canon_status = "void"
            else:
                canon_status = res  # won, lost, cash_out, mixed
        elif sub == "rejected":
            canon_status = "rejected"
        elif sub in ("not_submitted", "prepare_failed"):
            canon_status = "not_submitted"
        else:
            canon_status = "unconfirmed"

        snap = json.loads(r["op_snapshot"]) if isinstance(r["op_snapshot"], str) else (r["op_snapshot"] or {})
        native = json.loads(r["native"]) if isinstance(r["native"], str) else (r["native"] or {})
        home = snap.get("home") or ""
        away = snap.get("away") or ""
        event_label = snap.get("label") or (f"{home} - {away}" if home and away else native.get("event_name") or native.get("description") or "")

        tickets_out.append({
            "ticket_id": tid,
            "leg_id": tid,
            "op_id": r["op"],
            "ordinal": r["ordinal"],
            "account_id": r["account"],
            "account_alias": r["account_alias"],
            "bookmaker": r["book"],
            "currency": r["currency"],
            "scale": r["scale"],
            "external_ticket_id": r["external_id"],
            "submission": sub,
            "result": res,
            "canonical_status": canon_status,
            "planned_minor": r["planned_minor"],
            "planned_odds": r["planned_odds"],
            "accepted_minor": r["accepted_minor"],
            "accepted_odds": r["accepted_odds"],
            "stake_minor": eff_stake,
            "odds": eff_odds,
            "payout_gross_minor": payout_gross_minor,
            "payout_net_minor": payout_net_minor,
            "fee_minor": payout_fee_minor,
            "open_minor": open_cost,
            "settled_cost_minor": settled_cost,
            "pnl_minor": pnl_minor,
            "hold_minor": holds.get(tid, 0),
            "timestamp_us": eff_ts,
            "submitted_us": r["submitted_us"],
            "accepted_us": r["accepted_us"],
            "decided_us": r["decided_us"],
            "op_state": r["op_state"],
            "op_origin": r["op_origin"],
            "event_label": event_label,
            "version": r["version"],
        })
    return tickets_out


def _load_ledger_cashflows(db: sqlite3.Connection, account_ids: list[str]) -> list[dict[str, Any]]:
    if not account_ids:
        return []
    ph = ",".join("?" for _ in account_ids)
    rows = _rows_as_dicts(
        db.execute(
            f"""
            SELECT e.seq, e.event_id, e.kind, e.account, e.effective_us, e.evidence, e.data,
                   x.cash AS amount_minor, p.reference AS payment_reference,
                   a.book, a.alias AS account_alias, a.currency, a.scale
            FROM events e
            JOIN entries x ON x.seq = e.seq AND x.account = e.account
            JOIN accounts a ON a.id = e.account
            LEFT JOIN payments p ON p.event_seq = e.seq
            WHERE e.account IN ({ph})
              AND e.kind IN ('cash', 'adjust', 'legacy_opening')
              AND e.reverses IS NULL
              AND NOT EXISTS (SELECT 1 FROM events r WHERE r.reverses = e.seq)
            ORDER BY e.effective_us, e.seq
            """,
            account_ids,
        )
    )
    out: list[dict[str, Any]] = []
    for r in rows:
        data = json.loads(r["data"]) if isinstance(r["data"], str) else (r["data"] or {})
        evd = json.loads(r["evidence"]) if isinstance(r["evidence"], str) else (r["evidence"] or {})
        if r["kind"] == "cash":
            cf_kind = data.get("kind") or ("deposit" if r["amount_minor"] >= 0 else "withdrawal")
        elif r["kind"] == "adjust":
            cf_kind = "adjustment"
        else:
            cf_kind = "opening"
        out.append({
            "seq": r["seq"],
            "event_id": r["event_id"],
            "account_id": r["account"],
            "account_alias": r["account_alias"],
            "bookmaker": r["book"],
            "currency": r["currency"],
            "scale": r["scale"],
            "cashflow_kind": cf_kind,
            "amount_minor": int(r["amount_minor"]),
            "reference": r["payment_reference"] or evd.get("reference"),
            "timestamp_us": int(r["effective_us"]),
            "reason": data.get("reason") or "",
        })
    return out


# --------------------------------------------------------------------------- #
# Reconciliation Preview Engine (Strictly Read-Only)
# --------------------------------------------------------------------------- #

def _local_day_bounds(ts_us: int, tz: ZoneInfo = DEFAULT_TZ) -> tuple[int, int]:
    d = datetime.fromtimestamp(ts_us / US, tz).date()
    start = int(datetime(d.year, d.month, d.day, tzinfo=tz).timestamp() * US)
    nxt = d + timedelta(days=1)
    end = int(datetime(nxt.year, nxt.month, nxt.day, tzinfo=tz).timestamp() * US)
    return start, end


def _timestamps_within_window(
    stmt_ts_us: int | None,
    stmt_prec: str | None,
    ledger_ts_us: int | None,
    window_us: int,
) -> bool:
    if stmt_ts_us is None or ledger_ts_us is None:
        return False
    if stmt_prec == "date":
        lo, hi = _local_day_bounds(stmt_ts_us)
        return lo <= ledger_ts_us < hi
    return abs(stmt_ts_us - ledger_ts_us) <= window_us


def _compare_ticket_fields(
    row: dict[str, Any],
    ticket: dict[str, Any],
    *,
    timestamp_diff_threshold_us: int,
) -> list[dict[str, Any]]:
    diffs: list[dict[str, Any]] = []

    if not row.get("parse_ok") and row.get("errors"):
        diffs.append({
            "field": "parse_error",
            "statement": list(row["errors"]),
            "ledger": None,
        })

    # Safety guard: unconfirmed ledger submission is NEVER an exact_match
    if ticket["submission"] != "accepted":
        if not (ticket["submission"] == "rejected" and row.get("status") == "rejected"):
            diffs.append({
                "field": "submission",
                "statement": row.get("status") or "present_in_statement",
                "ledger": ticket["submission"],
                "note": "Tiket v evidencii ešte nemá potvrdené prijatie (vyžaduje štandardný doklad prijatia).",
            })

    # Stake comparison (exact integer minor units)
    if row.get("stake_minor") is not None and ticket.get("stake_minor") is not None:
        if row["stake_minor"] != ticket["stake_minor"]:
            diffs.append({
                "field": "stake_minor",
                "statement": row["stake_minor"],
                "ledger": ticket["stake_minor"],
                "delta_minor": row["stake_minor"] - ticket["stake_minor"],
            })

    # Payout & fee comparison (exact integer minor units)
    row_payout = row.get("payout_minor")
    row_fee = row.get("fee_minor")
    if row_payout is not None:
        if ticket["payout_net_minor"] is None:
            # Ledger ticket is still open/unsettled
            if row_payout > 0 or row.get("status") in ("won", "lost", "void", "cash_out"):
                diffs.append({
                    "field": "payout_minor",
                    "statement": row_payout,
                    "ledger": None,
                    "delta_minor": row_payout,
                })
        else:
            expected = (
                ticket["payout_gross_minor"]
                if (row_fee is not None and ticket["payout_gross_minor"] is not None)
                else ticket["payout_net_minor"]
            )
            if row_payout != expected:
                diffs.append({
                    "field": "payout_minor",
                    "statement": row_payout,
                    "ledger": expected,
                    "delta_minor": row_payout - expected,
                })

    if row_fee is not None and ticket["fee_minor"] is not None:
        if row_fee != ticket["fee_minor"]:
            diffs.append({
                "field": "fee_minor",
                "statement": row_fee,
                "ledger": ticket["fee_minor"],
                "delta_minor": row_fee - ticket["fee_minor"],
            })

    # Odds comparison (exact Decimal)
    if row.get("odds") is not None and ticket.get("odds") is not None:
        try:
            d_stmt = Decimal(str(row["odds"]))
            d_led = Decimal(str(ticket["odds"]))
            # Allow unit odds "1" on voided bets without spurious odds mismatch if status is void
            if d_stmt != d_led and not (
                d_stmt == Decimal("1")
                and row.get("status") == "void"
                and ticket["canonical_status"] == "void"
            ):
                diffs.append({
                    "field": "odds",
                    "statement": str(row["odds"]),
                    "ledger": str(ticket["odds"]),
                    "delta": format((d_stmt - d_led).normalize(), "f"),
                })
        except InvalidOperation:
            if str(row["odds"]) != str(ticket["odds"]):
                diffs.append({
                    "field": "odds",
                    "statement": str(row["odds"]),
                    "ledger": str(ticket["odds"]),
                })

    # Status comparison
    if row.get("status") is not None and ticket["canonical_status"] != "unconfirmed":
        if row["status"] != ticket["canonical_status"]:
            diffs.append({
                "field": "status",
                "statement": row["status"],
                "ledger": ticket["canonical_status"],
                "statement_raw": row.get("raw_status"),
                "ledger_submission": ticket["submission"],
                "ledger_result": ticket["result"],
            })

    # Timestamp comparison
    row_ts = row.get("timestamp_us")
    led_ts = ticket.get("timestamp_us")
    if row_ts is not None and led_ts is not None:
        if row.get("timestamp_precision") == "date":
            lo, hi = _local_day_bounds(row_ts)
            if not (lo <= led_ts < hi):
                diffs.append({
                    "field": "timestamp_us",
                    "statement": row_ts,
                    "ledger": led_ts,
                    "delta_seconds": (row_ts - led_ts) // US,
                })
        elif abs(row_ts - led_ts) > timestamp_diff_threshold_us:
            diffs.append({
                "field": "timestamp_us",
                "statement": row_ts,
                "ledger": led_ts,
                "delta_seconds": (row_ts - led_ts) // US,
            })

    return diffs


def _compare_cashflow_fields(
    row: dict[str, Any],
    cf: dict[str, Any],
    *,
    timestamp_diff_threshold_us: int,
) -> list[dict[str, Any]]:
    diffs: list[dict[str, Any]] = []
    if not row.get("parse_ok") and row.get("errors"):
        diffs.append({"field": "parse_error", "statement": list(row["errors"]), "ledger": None})
    row_amt = row.get("amount_minor")
    if row_amt is not None and row_amt != cf["amount_minor"]:
        diffs.append({
            "field": "amount_minor",
            "statement": row_amt,
            "ledger": cf["amount_minor"],
            "delta_minor": row_amt - cf["amount_minor"],
        })
    stmt_kind = row.get("row_kind")
    led_kind = cf["cashflow_kind"]
    kind_compat = (
        stmt_kind == led_kind
        or (stmt_kind == "deposit" and led_kind == "opening")
        or (stmt_kind == "fee" and led_kind == "adjustment")
    )
    if stmt_kind and not kind_compat:
        diffs.append({"field": "cashflow_kind", "statement": stmt_kind, "ledger": led_kind})
    row_ts = row.get("timestamp_us")
    led_ts = cf.get("timestamp_us")
    if row_ts is not None and led_ts is not None:
        if not _timestamps_within_window(row_ts, row.get("timestamp_precision"), led_ts, max(timestamp_diff_threshold_us, 86400 * US)):
            diffs.append({
                "field": "timestamp_us",
                "statement": row_ts,
                "ledger": led_ts,
                "delta_seconds": (row_ts - led_ts) // US,
            })
    return diffs


def _ticket_brief(ticket: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": "ticket",
        "ticket_id": ticket["ticket_id"],
        "leg_id": ticket["leg_id"],
        "op_id": ticket["op_id"],
        "account_id": ticket["account_id"],
        "account_alias": ticket["account_alias"],
        "bookmaker": ticket["bookmaker"],
        "external_ticket_id": ticket["external_ticket_id"],
        "submission": ticket["submission"],
        "result": ticket["result"],
        "canonical_status": ticket["canonical_status"],
        "stake_minor": ticket["stake_minor"],
        "odds": ticket["odds"],
        "payout_net_minor": ticket["payout_net_minor"],
        "payout_gross_minor": ticket["payout_gross_minor"],
        "fee_minor": ticket["fee_minor"],
        "timestamp_us": ticket["timestamp_us"],
        "event_label": ticket["event_label"],
        "version": ticket["version"],
    }


def _cashflow_brief(cf: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": "cashflow",
        "seq": cf["seq"],
        "event_id": cf["event_id"],
        "account_id": cf["account_id"],
        "account_alias": cf["account_alias"],
        "bookmaker": cf["bookmaker"],
        "cashflow_kind": cf["cashflow_kind"],
        "amount_minor": cf["amount_minor"],
        "reference": cf["reference"],
        "timestamp_us": cf["timestamp_us"],
        "reason": cf["reason"],
    }


def compute_preview_id(preview: dict[str, Any]) -> str:
    """Deterministic content hash binding preview metadata + classified items + candidates."""
    canonical = {
        "v": 1,
        "bookmaker": preview.get("bookmaker"),
        "account": preview.get("account"),
        "account_ids": preview.get("account_ids"),
        "currency": preview.get("currency"),
        "scale": preview.get("scale"),
        "statement_sha256": preview.get("statement_sha256"),
        "filename": preview.get("filename"),
        "rows": [
            {
                "row_id": item.get("row_id"),
                "row_number": item.get("row_number"),
                "classification": item.get("classification"),
                "row_kind": item.get("row_kind"),
                "match_rule": item.get("match_rule"),
                "ledger_match_id": (
                    (item.get("ledger_match") or {}).get("ticket_id")
                    or (item.get("ledger_match") or {}).get("seq")
                ),
                "ledger_match_version": (item.get("ledger_match") or {}).get("version"),
                "candidate_ids": [
                    c.get("ticket_id") or c.get("seq") for c in (item.get("candidates") or [])
                ],
                "diffs": item.get("diffs") or [],
                "suggested_attach_external_id": item.get("suggested_attach_external_id"),
                "statement_ext": (item.get("statement") or {}).get("external_ticket_id"),
                "statement_stake": (item.get("statement") or {}).get("stake_minor"),
                "statement_payout": (item.get("statement") or {}).get("payout_minor"),
                "statement_balance": (item.get("statement") or {}).get("balance_minor"),
            }
            for item in (preview.get("rows") or [])
        ],
        "unmatched_ledger_tickets": [
            {
                "row_id": u.get("row_id"),
                "ticket_id": u.get("ticket_id"),
                "version": u.get("version"),
                "external_ticket_id": u.get("external_ticket_id"),
            }
            for u in (preview.get("unmatched_ledger_tickets") or [])
        ],
        "balance_snapshots": [
            {
                "row_id": b.get("row_id"),
                "account_id": b.get("account_id"),
                "statement_minor": b.get("statement_minor"),
                "observed_us": b.get("observed_us"),
                "book_minor": b.get("book_minor"),
            }
            for b in (preview.get("balance_snapshots") or [])
        ],
    }
    return hashlib.sha256(_json(canonical).encode("utf-8")).hexdigest()


def preview_statement_reconciliation(
    store_or_conn,
    *,
    bookmaker: str,
    rows: list[dict[str, Any]] | dict[str, Any],
    currency: str = "EUR",
    account_id: str | None = None,
    statement_sha256: str | None = None,
    filename: str | None = None,
    timestamp_window_s: int = DEFAULT_TIMESTAMP_WINDOW_S,
    timestamp_diff_threshold_s: int = DEFAULT_TIMESTAMP_WINDOW_S,
    date_from_us: int | None = None,
    date_to_us: int | None = None,
    include_unsubmitted_ledger: bool = False,
    now_us: int | None = None,
) -> dict[str, Any]:
    """Read-only reconciliation preview matching parsed statement rows against ledger records.

    Classifies every row into:
      - exact_match
      - discrepancy
      - ambiguous (NEVER auto-resolved; requires explicit operator selection)
      - unmatched_statement
      - unmatched_ledger (in unmatched_ledger_tickets)
      - balance_only_row (informational only; NEVER infers bet acceptance)
    """
    parse_warnings: list[Any] = []
    if isinstance(rows, dict) and "rows" in rows:
        parsed = rows
        row_list = list(parsed["rows"])
        if statement_sha256 is None:
            statement_sha256 = parsed.get("sha256")
        if filename is None:
            filename = parsed.get("filename")
        parse_warnings = list(parsed.get("warnings") or []) + list(parsed.get("errors") or [])
        if not bookmaker and parsed.get("bookmaker"):
            bookmaker = parsed["bookmaker"]
    elif isinstance(rows, list):
        row_list = list(rows)
    else:
        raise BetError("invalid_request", 422, "Parameter rows musí byť zoznam riadkov alebo výstup parsera.")

    book = _require_bookmaker(bookmaker)
    cur = _validate_currency(currency)
    if type(timestamp_window_s) is not int or timestamp_window_s < 0:
        raise BetError("invalid_request", 422, "Neplatné časové okno.")
    if type(timestamp_diff_threshold_s) is not int or timestamp_diff_threshold_s < 0:
        raise BetError("invalid_request", 422, "Neplatný prah časového rozdielu.")

    window_us = timestamp_window_s * US
    diff_ts_us = timestamp_diff_threshold_s * US

    with _read_db(store_or_conn) as db:
        target_accounts = _load_target_accounts(db, bookmaker=book, currency=cur, account_id=account_id)
        account_ids = [a["id"] for a in target_accounts]
        scale = _account_scale(target_accounts)
        ledger_tickets = _load_ledger_tickets(db, account_ids)
        ledger_cashflows = _load_ledger_cashflows(db, account_ids)

        # Balance snapshots book comparison (strictly read-only informational)
        single_account_id = account_ids[0] if len(account_ids) == 1 else None
        balance_snapshots: list[dict[str, Any]] = []
        now = _now_us_of(store_or_conn, now_us)
        conflicts = _conflicting_snapshot_times(row_list, book, cur, scale)
        for row in row_list:
            if not single_account_id or not _row_matches_account(row, book, cur, scale):
                continue
            obs_us = _snapshot_time(row)
            if obs_us is not None and obs_us <= now and obs_us not in conflicts:
                book_bal = _book_at(db, single_account_id, obs_us)
                diff_bal = row["balance_minor"] - book_bal
                balance_snapshots.append({
                    "row_id": row["row_id"],
                    "row_number": row["row_number"],
                    "account_id": single_account_id,
                    "statement_minor": row["balance_minor"],
                    "observed_us": obs_us,
                    "observed_iso": row.get("timestamp_iso"),
                    "book_minor": book_bal,
                    "difference_minor": diff_bal,
                    "matched": diff_bal == 0,
                    "informational_only": True,
                    "can_infer_acceptance": False,
                })

    warnings: list[str] = []
    if not account_ids:
        warnings.append("no_matching_account")
    if conflicts:
        warnings.append("conflicting_balance_snapshots")

    # Index ledger tickets by external_id (trimmed)
    tickets_by_ext: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in ledger_tickets:
        ext = (t.get("external_ticket_id") or "").strip()
        if ext:
            tickets_by_ext[ext].append(t)

    # Detect duplicate external_ticket_ids within the uploaded statement itself
    stmt_ext_counts: dict[str, int] = defaultdict(int)
    for r in row_list:
        if r.get("row_kind") == "bet" and r.get("external_ticket_id"):
            stmt_ext_counts[r["external_ticket_id"].strip()] += 1

    # Index ledger cashflows by reference
    cfs_by_ref: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for cf in ledger_cashflows:
        ref = (cf.get("reference") or "").strip()
        if ref:
            cfs_by_ref[ref].append(cf)

    # Two-pass matching so exact ID matches always claim first and never collide with heuristics
    results_by_idx: dict[int, dict[str, Any]] = {}
    claimed_ticket_ids: set[str] = set()
    ambiguous_ticket_ids: set[str] = set()
    claimed_cf_seqs: set[int] = set()

    def _make_item(
        row: dict[str, Any],
        *,
        classification: str,
        match_rule: str | None = None,
        confidence: str = "none",
        ledger_match: dict[str, Any] | None = None,
        candidates: list[dict[str, Any]] | None = None,
        diffs: list[dict[str, Any]] | None = None,
        notes: list[str] | None = None,
    ) -> dict[str, Any]:
        cands = candidates or []
        diff_list = diffs or []
        note_list = list(notes or [])
        if conflicts and _observation_time(row, book, cur, scale) in conflicts:
            note_list.append("Výpis uvádza pre rovnaký čas rôzne zostatky. Overte poradie pohybov.")
        is_balance_only = classification == "balance_only_row"
        is_ambiguous = classification == "ambiguous"
        manual_req = classification in ("discrepancy", "ambiguous", "unmatched_statement")
        auto_res = classification == "exact_match"

        suggested_attach = None
        if (
            not is_balance_only
            and row.get("external_ticket_id")
            and ledger_match
            and ledger_match.get("kind") == "ticket"
            and ledger_match.get("submission") == "accepted"
            and not ledger_match.get("external_ticket_id")
        ):
            suggested_attach = row["external_ticket_id"]

        if is_balance_only:
            allowed_actions = ["ignore"]
        elif classification == "exact_match":
            allowed_actions = ["acknowledge_match", "ignore"]
            if suggested_attach:
                allowed_actions.insert(0, "attach_external_id")
        elif classification == "discrepancy":
            allowed_actions = ["flag_review", "acknowledge_match", "ignore"]
            if suggested_attach:
                allowed_actions.insert(0, "attach_external_id")
        elif is_ambiguous:
            allowed_actions = ["flag_review", "acknowledge_match", "ignore"]
            if row.get("external_ticket_id") and any(
                c.get("kind") == "ticket"
                and c.get("submission") == "accepted"
                and not c.get("external_ticket_id")
                for c in cands
            ):
                allowed_actions.insert(0, "attach_external_id")
        else:
            # unmatched_statement
            allowed_actions = ["flag_review", "ignore"]

        return {
            "row_id": row["row_id"],
            "item_id": row["row_id"],
            "row_number": row["row_number"],
            "classification": classification,
            "row_kind": row.get("row_kind"),
            "confidence": confidence,
            "match_rule": match_rule,
            "statement": row,
            "ledger_match": ledger_match,
            "candidates": cands,
            "diffs": diff_list,
            "manual_confirmation_required": manual_req,
            "auto_resolvable": auto_res,
            "informational_only": is_balance_only,
            "can_infer_acceptance": False,
            "suggested_attach_external_id": suggested_attach,
            "allowed_actions": allowed_actions,
            "note": "; ".join(note_list) if note_list else "",
            "notes": note_list,
        }

    # --- Pass 0: Balance-only rows, bookmaker-mismatch rows, footer/unclassified rows
    bet_pass_b_indices: list[int] = []
    cf_pass_b_indices: list[int] = []

    for idx, row in enumerate(row_list):
        rkind = row.get("row_kind")
        if not _row_matches_account(row, book, cur, scale):
            results_by_idx[idx] = _make_item(
                row, classification="unmatched_statement",
                notes=["Neplatný riadok alebo nesúhlasí stávkovka, mena či mierka účtu."],
            )
            continue
        if rkind == "balance_only":
            results_by_idx[idx] = _make_item(
                row,
                classification="balance_only_row",
                notes=[
                    "Riadok obsahuje iba zostatok alebo zmenu zostatku; je čisto informačný a nikdy neodvodzuje prijatie tiketu."
                ],
            )
            continue

        # Footer / summary row
        if "summary_or_footer_row" in (row.get("warnings") or []):
            results_by_idx[idx] = _make_item(
                row,
                classification="unmatched_statement",
                notes=["Súhrnný/pätičkový riadok výpisu."],
            )
            continue

        # Cashflows Pass A (exact reference match)
        if rkind in ("deposit", "withdrawal", "fee", "adjustment"):
            ref = (row.get("external_ticket_id") or "").strip()
            if ref and ref in cfs_by_ref:
                cands = cfs_by_ref[ref]
                if len(cands) == 1:
                    cf = cands[0]
                    claimed_cf_seqs.add(cf["seq"])
                    diffs = _compare_cashflow_fields(row, cf, timestamp_diff_threshold_us=diff_ts_us)
                    results_by_idx[idx] = _make_item(
                        row,
                        classification="discrepancy" if diffs else "exact_match",
                        match_rule="cashflow_reference",
                        confidence="high",
                        ledger_match=_cashflow_brief(cf),
                        diffs=diffs,
                    )
                else:
                    results_by_idx[idx] = _make_item(
                        row,
                        classification="ambiguous",
                        match_rule="cashflow_reference_multiple",
                        confidence="low",
                        candidates=[_cashflow_brief(c) for c in cands],
                        notes=["Referencia hotovostného pohybu zodpovedá viacerým záznamom v knihe."],
                    )
            else:
                cf_pass_b_indices.append(idx)
            continue

        # Bet rows Pass A (exact external_ticket_id match)
        if rkind == "bet":
            ext = (row.get("external_ticket_id") or "").strip()
            if ext and ext in tickets_by_ext:
                cands = tickets_by_ext[ext]
                if stmt_ext_counts[ext] > 1:
                    for t in cands:
                        ambiguous_ticket_ids.add(t["ticket_id"])
                    results_by_idx[idx] = _make_item(
                        row,
                        classification="ambiguous",
                        match_rule="duplicate_external_ticket_id_in_statement",
                        confidence="low",
                        candidates=[_ticket_brief(t) for t in cands],
                        notes=["Rovnaké číslo tiketu sa vo výpise vyskytuje viackrát; nutné ručné potvrdenie."],
                    )
                elif len(cands) == 1:
                    ticket = cands[0]
                    claimed_ticket_ids.add(ticket["ticket_id"])
                    diffs = _compare_ticket_fields(row, ticket, timestamp_diff_threshold_us=diff_ts_us)
                    results_by_idx[idx] = _make_item(
                        row,
                        classification="discrepancy" if diffs else "exact_match",
                        match_rule="external_ticket_id",
                        confidence="high",
                        ledger_match=_ticket_brief(ticket),
                        diffs=diffs,
                    )
                else:
                    for t in cands:
                        ambiguous_ticket_ids.add(t["ticket_id"])
                    results_by_idx[idx] = _make_item(
                        row,
                        classification="ambiguous",
                        match_rule="external_ticket_id_multi_account",
                        confidence="low",
                        candidates=[_ticket_brief(t) for t in cands],
                        notes=["Externé ID tiketu zodpovedá viacerým účtom; vyberte cieľový tiket ručne."],
                    )
            else:
                bet_pass_b_indices.append(idx)
            continue

        # Unknown row kind
        note = "Riadok sa nepodarilo spoľahlivo klasifikovať"
        if not row.get("parse_ok"):
            note += f" (chyby parsovania: {', '.join(row.get('errors') or [])})"
        results_by_idx[idx] = _make_item(
            row,
            classification="unmatched_statement",
            notes=[note + "."],
        )

    # --- Pass B: Heuristic Bet Matching (when external_id is absent in ledger or statement)
    pass_b_proposals: dict[int, tuple[dict[str, Any], str, str, list[dict[str, Any]]]] = {}
    ticket_to_pass_b_rows: dict[str, list[int]] = defaultdict(list)

    for idx in bet_pass_b_indices:
        row = row_list[idx]
        stmt_ext = (row.get("external_ticket_id") or "").strip() or None
        stmt_stake = row.get("stake_minor")
        stmt_ts = row.get("timestamp_us")
        stmt_prec = row.get("timestamp_precision")
        stmt_odds = row.get("odds")
        stmt_payout = row.get("payout_minor")

        if stmt_stake is None:
            notes = ["Chýba vklad pre spárovanie bez zhody externého ID."]
            if not row.get("parse_ok"):
                notes.append(f"Chyby parsovania: {', '.join(row.get('errors') or [])}")
            results_by_idx[idx] = _make_item(row, classification="unmatched_statement", notes=notes)
            continue

        # Candidate tickets: unclaimed, and if statement has an explicit external_ticket_id,
        # only consider ledger tickets that do NOT already have a different external_id.
        eligible_tickets = [
            t
            for t in ledger_tickets
            if t["ticket_id"] not in claimed_ticket_ids
            and (stmt_ext is None or not t.get("external_ticket_id"))
        ]

        stake_time_cands = [
            t
            for t in eligible_tickets
            if t.get("stake_minor") == stmt_stake
            and _timestamps_within_window(stmt_ts, stmt_prec, t.get("timestamp_us"), window_us)
        ]

        if not stake_time_cands:
            # If statement has NO timestamp at all, check stake+odds weak candidates -> ALWAYS ambiguous
            if stmt_ts is None:
                weak = [
                    t
                    for t in eligible_tickets
                    if t.get("stake_minor") == stmt_stake
                    and stmt_odds is not None
                    and t.get("odds") is not None
                    and Decimal(str(stmt_odds)) == Decimal(str(t["odds"]))
                ]
                if weak:
                    for t in weak:
                        ambiguous_ticket_ids.add(t["ticket_id"])
                    results_by_idx[idx] = _make_item(
                        row,
                        classification="ambiguous",
                        match_rule="weak_stake_odds_no_timestamp",
                        confidence="low",
                        candidates=[_ticket_brief(t) for t in weak],
                        notes=["Chýba časová pečiatka; zhoda iba podľa vkladu a kurzu vyžaduje ručné potvrdenie."],
                    )
                    continue
            results_by_idx[idx] = _make_item(
                row,
                classification="unmatched_statement",
                notes=["Stávka vo výpise nemá náprotivok v evidencii."],
            )
            continue

        # Refine candidates by corroborating odds / payout when available
        def _odds_eq(t: dict[str, Any]) -> bool:
            if stmt_odds is None or t.get("odds") is None:
                return False
            try:
                return Decimal(str(stmt_odds)) == Decimal(str(t["odds"]))
            except InvalidOperation:
                return False

        def _payout_eq(t: dict[str, Any]) -> bool:
            if stmt_payout is None or t.get("payout_net_minor") is None:
                return False
            return stmt_payout == t["payout_net_minor"]

        corroborated = [t for t in stake_time_cands if _odds_eq(t) or _payout_eq(t)]

        if len(corroborated) == 1:
            t = corroborated[0]
            rule = "stake_time_odds_payout_unique" if (_odds_eq(t) and _payout_eq(t)) else (
                "stake_time_odds_unique" if _odds_eq(t) else "stake_time_payout_unique"
            )
            pass_b_proposals[idx] = (t, rule, "medium", stake_time_cands)
            ticket_to_pass_b_rows[t["ticket_id"]].append(idx)
        elif len(corroborated) > 1:
            for t in corroborated:
                ambiguous_ticket_ids.add(t["ticket_id"])
            results_by_idx[idx] = _make_item(
                row,
                classification="ambiguous",
                match_rule="multiple_stake_time_candidates",
                confidence="low",
                candidates=[_ticket_brief(t) for t in corroborated],
                notes=[f"Viaceré kandidátske tikety ({len(corroborated)}) spĺňajú vklad, čas aj kurz/výhru; nutné ručné potvrdenie."],
            )
        elif len(stake_time_cands) == 1:
            # Single (stake, time) candidate, but no corroborating odds/payout match
            t = stake_time_cands[0]
            has_odds_or_payout_in_stmt = (stmt_odds is not None or stmt_payout is not None)
            if has_odds_or_payout_in_stmt:
                # Statement HAS odds/payout and they disagree -> unique candidate with discrepancy?
                # Wait: without external_id, a stake+time match with disagreeing odds/payout is a weak match -> ambiguous!
                ambiguous_ticket_ids.add(t["ticket_id"])
                results_by_idx[idx] = _make_item(
                    row,
                    classification="ambiguous",
                    match_rule="weak_stake_time_only",
                    confidence="low",
                    candidates=[_ticket_brief(t)],
                    diffs=_compare_ticket_fields(row, t, timestamp_diff_threshold_us=diff_ts_us),
                    notes=["Bez zhody externého ID sa zhoduje len vklad a časové okno (kurz/výhra nesedia); nutné ručné potvrdenie."],
                )
            else:
                # Statement omitted both odds & payout -> weak match -> require manual confirmation
                ambiguous_ticket_ids.add(t["ticket_id"])
                results_by_idx[idx] = _make_item(
                    row,
                    classification="ambiguous",
                    match_rule="weak_stake_time_only",
                    confidence="low",
                    candidates=[_ticket_brief(t)],
                    notes=["Zhoda iba podľa vkladu a času bez kurzu/výhry aj externého ID; nutné ručné potvrdenie."],
                )
        else:
            for t in stake_time_cands:
                ambiguous_ticket_ids.add(t["ticket_id"])
            results_by_idx[idx] = _make_item(
                row,
                classification="ambiguous",
                match_rule="multiple_stake_time_candidates",
                confidence="low",
                candidates=[_ticket_brief(t) for t in stake_time_cands],
                notes=[f"Viaceré kandidátske tikety ({len(stake_time_cands)}) v časovom okne s rovnakým vkladom; nutné ručné potvrdenie."],
            )

    # Resolve Pass B proposals (demote 2+ statement rows pointing to the SAME ticket to ambiguous!)
    for idx, (ticket, rule, conf, all_cands) in pass_b_proposals.items():
        row = row_list[idx]
        tid = ticket["ticket_id"]
        if len(ticket_to_pass_b_rows[tid]) > 1:
            ambiguous_ticket_ids.add(tid)
            results_by_idx[idx] = _make_item(
                row,
                classification="ambiguous",
                match_rule="multiple_statement_rows_same_ticket",
                confidence="low",
                candidates=[_ticket_brief(t) for t in all_cands],
                notes=["Viac riadkov výpisu ukazuje na rovnaký tiket bez externého ID; nutné ručné potvrdenie."],
            )
        else:
            claimed_ticket_ids.add(tid)
            diffs = _compare_ticket_fields(row, ticket, timestamp_diff_threshold_us=diff_ts_us)
            notes = []
            if (
                row.get("external_ticket_id")
                and not ticket.get("external_ticket_id")
                and ticket.get("submission") == "accepted"
            ):
                notes.append(f"Jednoznačná zhoda ({rule}); možno priradiť externé ID {row['external_ticket_id']}.")
            results_by_idx[idx] = _make_item(
                row,
                classification="discrepancy" if diffs else "exact_match",
                match_rule=rule,
                confidence=conf,
                ledger_match=_ticket_brief(ticket),
                diffs=diffs,
                notes=notes,
            )

    # --- Pass B for Cashflows (amount + kind + timestamp window when reference absent)
    cf_proposals: dict[int, dict[str, Any]] = {}
    cf_to_rows: dict[int, list[int]] = defaultdict(list)

    for idx in cf_pass_b_indices:
        row = row_list[idx]
        row_amt = row.get("amount_minor")
        row_ts = row.get("timestamp_us")
        stmt_kind = row.get("row_kind")
        if row_amt is None or row_ts is None:
            results_by_idx[idx] = _make_item(
                row,
                classification="unmatched_statement",
                notes=[f"Hotovostný pohyb ({stmt_kind}) bez protizáznamu v knihe."],
            )
            continue
        cf_cands = [
            cf
            for cf in ledger_cashflows
            if cf["seq"] not in claimed_cf_seqs
            and cf["amount_minor"] == row_amt
            and _timestamps_within_window(row_ts, row.get("timestamp_precision"), cf["timestamp_us"], max(window_us, 86400 * US))
        ]
        if len(cf_cands) == 1:
            cf = cf_cands[0]
            cf_proposals[idx] = cf
            cf_to_rows[cf["seq"]].append(idx)
        elif len(cf_cands) > 1:
            results_by_idx[idx] = _make_item(
                row,
                classification="ambiguous",
                match_rule="multiple_cashflow_candidates",
                confidence="low",
                candidates=[_cashflow_brief(c) for c in cf_cands],
                notes=["Viaceré hotovostné pohyby v knihe zodpovedajú sume a času."],
            )
        else:
            results_by_idx[idx] = _make_item(
                row,
                classification="unmatched_statement",
                notes=[f"Hotovostný pohyb ({stmt_kind}) nemá náprotivok v evidencii."],
            )

    for idx, cf in cf_proposals.items():
        row = row_list[idx]
        if len(cf_to_rows[cf["seq"]]) > 1:
            results_by_idx[idx] = _make_item(
                row,
                classification="ambiguous",
                match_rule="multiple_statement_rows_same_cashflow",
                confidence="low",
                candidates=[_cashflow_brief(cf)],
                notes=["Viac riadkov výpisu ukazuje na rovnaký hotovostný pohyb."],
            )
        else:
            claimed_cf_seqs.add(cf["seq"])
            diffs = _compare_cashflow_fields(row, cf, timestamp_diff_threshold_us=diff_ts_us)
            results_by_idx[idx] = _make_item(
                row,
                classification="discrepancy" if diffs else "exact_match",
                match_rule="cashflow_amount_time_unique",
                confidence="medium",
                ledger_match=_cashflow_brief(cf),
                diffs=diffs,
            )

    reconciled_rows = [results_by_idx[i] for i in range(len(row_list))]

    # --- Statement date range & Unmatched Ledger Tickets
    range_starts: list[int] = []
    range_ends: list[int] = []
    for row in row_list:
        ts = row.get("timestamp_us")
        if ts is None:
            continue
        if row.get("timestamp_precision") == "date":
            lo, hi = _local_day_bounds(ts)
            range_starts.append(lo)
            range_ends.append(hi - 1)
        else:
            range_starts.append(ts)
            range_ends.append(ts)

    eff_from_us = date_from_us if date_from_us is not None else (min(range_starts) if range_starts else None)
    eff_to_us = date_to_us if date_to_us is not None else (max(range_ends) if range_ends else None)

    unmatched_ledger_tickets: list[dict[str, Any]] = []
    if eff_from_us is not None and eff_to_us is not None:
        for t in ledger_tickets:
            tid = t["ticket_id"]
            if tid in claimed_ticket_ids or tid in ambiguous_ticket_ids:
                continue
            if not include_unsubmitted_ledger and t["submission"] in ("planned", "preparing", "prepared", "awaiting_manual", "not_submitted", "prepare_failed"):
                continue
            tts = t.get("timestamp_us")
            if tts is None:
                continue
            if eff_from_us <= tts <= eff_to_us:
                item_id = f"ledger:{tid}"
                unmatched_ledger_tickets.append({
                    "row_id": item_id,
                    "item_id": item_id,
                    "classification": "unmatched_ledger",
                    **_ticket_brief(t),
                    "manual_confirmation_required": True,
                    "auto_resolvable": False,
                    "informational_only": False,
                    "can_infer_acceptance": False,
                    "allowed_actions": ["flag_review", "ignore"],
                    "note": "Tiket z evidencie v období výpisu chýba v nahranom výpise.",
                })

    summary = {
        "total_statement_rows": len(reconciled_rows),
        "exact_match": sum(1 for r in reconciled_rows if r["classification"] == "exact_match"),
        "discrepancy": sum(1 for r in reconciled_rows if r["classification"] == "discrepancy"),
        "ambiguous": sum(1 for r in reconciled_rows if r["classification"] == "ambiguous"),
        "unmatched_statement": sum(1 for r in reconciled_rows if r["classification"] == "unmatched_statement"),
        "unmatched_ledger": len(unmatched_ledger_tickets),
        "balance_only_row": sum(1 for r in reconciled_rows if r["classification"] == "balance_only_row"),
    }
    summary["auto_confirmable"] = summary["exact_match"]
    summary["manual_review_required"] = (
        summary["discrepancy"]
        + summary["ambiguous"]
        + summary["unmatched_statement"]
        + summary["unmatched_ledger"]
    )

    preview: dict[str, Any] = {
        "preview_id": "",
        "bookmaker": book,
        "account": single_account_id if single_account_id in account_ids else None,
        "account_ids": account_ids,
        "currency": cur,
        "scale": scale,
        "filename": filename,
        "statement_sha256": statement_sha256,
        "row_count": len(reconciled_rows),
        "parse_warnings": parse_warnings,
        "date_range": {
            "from_us": eff_from_us,
            "to_us": eff_to_us,
            "from_iso": datetime.fromtimestamp(eff_from_us / US, DEFAULT_TZ).isoformat() if eff_from_us is not None else None,
            "to_iso": datetime.fromtimestamp(eff_to_us / US, DEFAULT_TZ).isoformat() if eff_to_us is not None else None,
        },
        "summary": summary,
        "rows": reconciled_rows,
        "unmatched_ledger_tickets": unmatched_ledger_tickets,
        "balance_snapshots": balance_snapshots,
        "warnings": warnings,
        "policy": {
            "offline_only": True,
            "infer_acceptance_from_balance_delta": False,
            "auto_resolve_ambiguous": False,
            "mutates_ledger_on_preview": False,
        },
    }
    preview["preview_id"] = compute_preview_id(preview)
    return preview


# --------------------------------------------------------------------------- #
# Explicit Idempotent Confirmation Step
# --------------------------------------------------------------------------- #

def _normalize_selections(selections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(selections, list):
        raise BetError("invalid_request", 422, "selections musí byť zoznam.")
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for raw_sel in selections:
        if not isinstance(raw_sel, dict):
            raise BetError("invalid_request", 422, "Každý výber v selections musí byť objekt.")
        item_id = raw_sel.get("row_id") or raw_sel.get("item_id")
        if not isinstance(item_id, str) or not item_id.strip():
            raise BetError("invalid_request", 422, "Výber vyžaduje row_id.")
        item_id = item_id.strip()
        if item_id in seen_ids:
            raise BetError("invalid_request", 422, f"Duplicitný výber pre riadok {item_id}.")
        seen_ids.add(item_id)

        raw_action = raw_sel.get("action")
        if not isinstance(raw_action, str) or raw_action not in _ACTION_ALIASES:
            raise BetError("invalid_request", 422, f"Neplatná akcia potvrdenia: {raw_action!r}")
        action = _ACTION_ALIASES[raw_action]

        ticket_id = raw_sel.get("ticket_id")
        if ticket_id is not None:
            if not isinstance(ticket_id, str) or not ticket_id.strip():
                raise BetError("invalid_request", 422, "Neplatné ticket_id.")
            ticket_id = ticket_id.strip()

        event_seq = raw_sel.get("event_seq")
        if event_seq is not None and (isinstance(event_seq, bool) or not isinstance(event_seq, int) or event_seq <= 0):
            raise BetError("invalid_request", 422, "Neplatné event_seq.")

        note = raw_sel.get("note")
        if note is not None:
            if isinstance(note, str) and not note.strip():
                note = None
            else:
                note = _validate_safe_text(note, field="note", max_len=512)

        review_reason = raw_sel.get("review_reason")
        if review_reason is not None:
            review_reason = _validate_safe_text(review_reason, field="review_reason", max_len=64)
            if not review_reason.startswith("statement_"):
                raise BetError("invalid_request", 422, "review_reason musí začínať prefixom 'statement_'.")

        attach_flag = bool(raw_sel.get("attach_external_id", False))
        if action == "attach_external_id":
            attach_flag = True

        out.append({
            "row_id": item_id,
            "action": action,
            "attach_external_id": attach_flag,
            "ticket_id": ticket_id,
            "event_seq": event_seq,
            "note": note,
            "review_reason": review_reason,
        })
    return out


def _normalize_balance_reconcile(
    confirm_balance_reconcile: Any,
    preview: dict[str, Any],
) -> dict[str, Any] | None:
    if confirm_balance_reconcile is None:
        return None
    if not isinstance(confirm_balance_reconcile, dict):
        raise BetError("invalid_request", 422, "confirm_balance_reconcile musí byť objekt.")
    if confirm_balance_reconcile.get("confirmed") is not True:
        raise BetError("confirmation_required", 422, "Zosúladenie zostatku vyžaduje confirmed=true.")
    bal_acc = confirm_balance_reconcile.get("account_id") or preview.get("account")
    if not isinstance(bal_acc, str) or bal_acc not in (preview.get("account_ids") or []):
        raise BetError("invalid_request", 422, "Zosúladenie zostatku vyžaduje jednoznačný účet z preview.")
    snap_row_id = confirm_balance_reconcile.get("row_id")
    if snap_row_id is not None:
        if not isinstance(snap_row_id, str) or not snap_row_id.strip():
            raise BetError("invalid_request", 422, "Neplatné row_id pre snapshot zostatku.")
        snaps = [s for s in preview["balance_snapshots"] if s["row_id"] == snap_row_id]
        rows = [item["statement"] for item in preview["rows"] if item["row_id"] == snap_row_id]
        if len(snaps) != 1 or len(rows) != 1 or preview["account_ids"] != [bal_acc]:
            raise BetError("invalid_request", 422, "Chýba jednoznačná snímka zostatku pre tento účet.")
        snap, row = snaps[0], rows[0]
        if (snap["account_id"] != bal_acc or row.get("row_id") != snap_row_id
                or not _row_matches_account(row, preview["bookmaker"], preview["currency"], preview["scale"])
                or _snapshot_time(row) != snap["observed_us"] or row.get("balance_minor") != snap["statement_minor"]):
            raise BetError("invalid_request", 422, "Snímka nesúhlasí s riadkom výpisu.")
        stmt_minor = snap["statement_minor"]
        obs_us = snap["observed_us"]
    else:
        stmt_minor = confirm_balance_reconcile.get("statement_minor")
        obs_us = confirm_balance_reconcile.get("observed_us")
    if type(stmt_minor) is not int or abs(stmt_minor) > MAX_INT:
        raise BetError("invalid_request", 422, "statement_minor musí byť celé číslo minor.")
    if type(obs_us) is not int or obs_us <= 0:
        raise BetError("invalid_request", 422, "observed_us musí byť platný čas v mikrosekundách.")
    # Recheck source rows even if an earlier preview omitted a competing snapshot.
    if obs_us in _conflicting_snapshot_times(
            (item["statement"] for item in preview["rows"]),
            preview["bookmaker"], preview["currency"], preview["scale"]):
        raise BetError("invalid_request", 422, "Výpis uvádza pre rovnaký čas rôzne zostatky.")
    reason_raw = confirm_balance_reconcile.get("reason")
    if reason_raw is None or (isinstance(reason_raw, str) and not reason_raw.strip()):
        reason_clean = "výpis z účtu"
    else:
        reason_clean = _validate_safe_text(reason_raw, field="reason", max_len=256)
    return {
        "account_id": bal_acc,
        "statement_minor": stmt_minor,
        "observed_us": obs_us,
        "row_id": snap_row_id,
        "reason": reason_clean,
    }


def _confirmation_digest(
    preview_id: str,
    bookmaker: str,
    account_id: str | None,
    selections: list[dict[str, Any]],
    confirm_balance_reconcile: dict[str, Any] | None,
) -> str:
    payload = {
        "op": "statement_confirm",
        "preview_id": preview_id,
        "bookmaker": bookmaker,
        "account_id": account_id,
        "selections": selections,
        "confirm_balance_reconcile": confirm_balance_reconcile,
    }
    return hashlib.sha256(_json(payload).encode("utf-8")).hexdigest()


def _lookup_existing_command(db: sqlite3.Connection, request_id: str, digest: str) -> dict[str, Any] | None:
    row = db.execute(
        "SELECT digest, reply FROM commands WHERE request_id = ?",
        (request_id,),
    ).fetchone()
    if row is None:
        return None
    stored_digest, stored_reply = row[0], row[1]
    if stored_digest != digest:
        raise BetError(
            "idempotency_conflict",
            409,
            "Tento request_id už patrí inému potvrdeniu výpisu.",
        )
    reply = json.loads(stored_reply)
    reply["duplicate"] = True
    return reply


def _make_evidence(preview: dict[str, Any], suffix: str, at_us: int) -> dict[str, Any]:
    ev: dict[str, Any] = {
        "type": "account_statement",
        "reference": f"stmt:{preview['preview_id'][:16]}:{suffix}",
        "at_us": at_us,
    }
    sha = preview.get("statement_sha256")
    if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha):
        ev["sha256"] = sha
    return ev


def _table_exists(db: sqlite3.Connection, name: str) -> bool:
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone()
    return row is not None


def apply_statement_confirmation(
    store_or_conn,
    *,
    preview: dict[str, Any],
    selections: list[dict[str, Any]],
    actor: str = "owner",
    request_id: str | None = None,
    expected_preview_id: str | None = None,
    confirmed: bool = True,
    confirm_balance_reconcile: dict[str, Any] | None = None,
    now_us: int | None = None,
) -> dict[str, Any]:
    """Apply explicitly operator-confirmed statement reconciliations idempotently.

    Safety guarantees:
    - Verifies preview content hash against preview_id (rejects tampered/stale previews).
    - NEVER infers or records ticket acceptance from balance-only rows or balance deltas.
    - NEVER auto-resolves ambiguous rows (requires explicit ticket_id/event_seq from candidates).
    - NEVER inserts or modifies `entries`, `holds`, `attempts`, or `payments`.
    - Only sets `tickets.external_id` when currently NULL and explicitly requested.
    - Strictly idempotent by `request_id` (via `commands`) and item-level event guard.
    """
    if actor != "owner":
        raise BetError("forbidden", 403, "Potvrdenie výpisu vyžaduje oprávnenie vlastníka.")
    if confirmed is not True:
        raise BetError("confirmation_required", 422, "Potvrdenie výpisu vyžaduje confirmed=true.")
    if not isinstance(preview, dict) or not isinstance(preview.get("preview_id"), str):
        raise BetError("invalid_request", 422, "Chýba platný objekt preview.")

    recomputed = compute_preview_id(preview)
    preview_id = preview["preview_id"]
    if recomputed != preview_id:
        raise BetError("preview_mismatch", 409, "Obsah preview nezodpovedá jeho preview_id.")
    if expected_preview_id is not None and expected_preview_id != preview_id:
        raise BetError("preview_mismatch", 409, "Očakávané preview_id nesedí s aktuálnym preview.")

    norm_sels = _normalize_selections(selections)
    if not norm_sels and confirm_balance_reconcile is None:
        raise BetError("empty_confirmation", 422, "Nie sú vybrané žiadne položky ani zosúladenie zostatku.")

    # Normalize optional explicit statement balance freshness confirmation
    norm_bal_rec = _normalize_balance_reconcile(confirm_balance_reconcile, preview)

    # Build lookup of all preview items (statement rows + unmatched ledger tickets)
    items_by_id: dict[str, dict[str, Any]] = {}
    for item in preview.get("rows") or []:
        items_by_id[item["row_id"]] = item
    for u in preview.get("unmatched_ledger_tickets") or []:
        items_by_id[u["row_id"]] = u

    # Pre-validate every selection against preview rules BEFORE touching DB
    for sel in norm_sels:
        rid = sel["row_id"]
        item = items_by_id.get(rid)
        if item is None:
            raise BetError("invalid_request", 422, f"Neznámy row_id v selections: {rid}")
        cls = item["classification"]
        act = sel["action"]

        # Hard invariant: balance-only rows NEVER confirm or attach external IDs
        if cls == "balance_only_row":
            if act in ("attach_external_id", "acknowledge_match") or sel["attach_external_id"]:
                raise BetError(
                    "balance_only_forbidden",
                    422,
                    "Riadok obsahujúci iba zostatok/zmenu zostatku nemôže potvrdiť ani odvodiť prijatie tiketu.",
                )
            if act == "flag_review":
                raise BetError(
                    "balance_only_forbidden",
                    422,
                    "Pre zostatok použite explicitné zosúladenie zostatku alebo ignorovanie/poznámku.",
                )

        if cls in ("unmatched_statement", "unmatched_ledger"):
            if act in ("attach_external_id", "acknowledge_match") or sel["attach_external_id"]:
                raise BetError(
                    "invalid_request",
                    422,
                    f"Nespárovaný riadok ({cls}) nemožno potvrdiť ako zhodu; použite flag_review alebo ignore.",
                )

        if cls == "ambiguous" and act in ("attach_external_id", "acknowledge_match"):
            cands = item.get("candidates") or []
            cand_tids = {c["ticket_id"] for c in cands if c.get("kind") == "ticket"}
            cand_seqs = {c["seq"] for c in cands if c.get("kind") == "cashflow"}
            if cand_tids:
                if not sel["ticket_id"] or sel["ticket_id"] not in cand_tids:
                    raise BetError(
                        "manual_selection_required",
                        422,
                        "Nejednoznačný riadok vyžaduje výslovný výber ticket_id spomedzi kandidátov.",
                    )
            elif cand_seqs:
                if not sel["event_seq"] or sel["event_seq"] not in cand_seqs:
                    raise BetError(
                        "manual_selection_required",
                        422,
                        "Nejednoznačný hotovostný riadok vyžaduje výslovný výber event_seq spomedzi kandidátov.",
                    )
            else:
                raise BetError("manual_selection_required", 422, "Nejednoznačný riadok nemá platných kandidátov.")

        if cls in ("exact_match", "discrepancy") and act in ("attach_external_id", "acknowledge_match"):
            lm = item.get("ledger_match") or {}
            if lm.get("kind") == "ticket" and sel["ticket_id"] and sel["ticket_id"] != lm.get("ticket_id"):
                raise BetError("invalid_request", 422, "ticket_id nesedí so spárovaným tiketom v preview.")

        if sel["attach_external_id"]:
            stmt = item.get("statement") or {}
            ext = (stmt.get("external_ticket_id") or "").strip()
            if not ext:
                raise BetError("invalid_request", 422, f"Riadok {rid} nemá externé ID tiketu na priradenie.")
            _validate_safe_text(ext, field="external_ticket_id", max_len=128)

    digest = _confirmation_digest(
        preview_id,
        preview["bookmaker"],
        preview.get("account"),
        norm_sels,
        norm_bal_rec,
    )
    if request_id is None:
        eff_request_id = str(
            uuid.uuid5(uuid.NAMESPACE_URL, f"bettracker:statement_confirm:{preview_id}:{digest}")
        )
    else:
        if not isinstance(request_id, str) or not _UUID4_RE.fullmatch(request_id):
            raise BetError("invalid_request", 400, "request_id musí byť platné UUID.")
        eff_request_id = request_id

    ts_now = _now_us_of(store_or_conn, now_us)
    if norm_bal_rec is not None and norm_bal_rec["observed_us"] > ts_now:
        raise BetError("invalid_payload", 422, "Čas pozorovania výpisu nesmie byť v budúcnosti.")

    # Fast read-only idempotency check
    with _read_db(store_or_conn) as db:
        existing = _lookup_existing_command(db, eff_request_id, digest)
        if existing is not None:
            return existing

    # Atomic write transaction
    with _write_db(store_or_conn) as db:
        existing = _lookup_existing_command(db, eff_request_id, digest)
        if existing is not None:
            return existing

        n_counter = 0
        touched: dict[str, set[str]] = {"accounts": set(), "tickets": set(), "operations": set()}

        def _insert_event(
            kind: str,
            data: dict[str, Any],
            *,
            op: str | None = None,
            ticket: str | None = None,
            account: str | None = None,
            effective_us: int | None = None,
            evidence: dict[str, Any] | None = None,
        ) -> int:
            nonlocal n_counter
            n_counter += 1
            if op:
                touched["operations"].add(op)
            if ticket:
                touched["tickets"].add(ticket)
            if account:
                touched["accounts"].add(account)
            cur = db.execute(
                """INSERT INTO events(event_id, request_id, n, kind, actor, op, ticket, account,
                   effective_us, recorded_us, evidence, data, reverses)
                   VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)""",
                (
                    str(uuid.uuid4()),
                    eff_request_id,
                    n_counter,
                    kind,
                    actor,
                    op,
                    ticket,
                    account,
                    ts_now if effective_us is None else effective_us,
                    ts_now,
                    _json(evidence or {}),
                    _json(data),
                ),
            )
            return int(cur.lastrowid)

        def _insert_review(
            reason: str,
            seq: int,
            *,
            op: str | None = None,
            ticket: str | None = None,
            account: str | None = None,
        ) -> str:
            if not (op or ticket or account):
                raise BetError("invalid_request", 422, "Review vyžaduje aspoň jeden účet, tiket alebo operáciu.")
            rev_id = str(uuid.uuid4())
            db.execute(
                "INSERT INTO reviews(id, op, ticket, account, reason, opened_seq, resolved_seq, due_us)"
                " VALUES(?, ?, ?, ?, ?, ?, NULL, NULL)",
                (rev_id, op, ticket, account, reason, seq),
            )
            if op:
                touched["operations"].add(op)
            if ticket:
                touched["tickets"].add(ticket)
            if account:
                touched["accounts"].add(account)
            return rev_id

        allowed_account_ids = set(preview.get("account_ids") or [])
        default_acc_id = preview.get("account") if preview.get("account") in allowed_account_ids else (
            next(iter(sorted(allowed_account_ids))) if len(allowed_account_ids) == 1 else None
        )

        applied_details: list[dict[str, Any]] = []
        counts = {
            "attached_external_ids": 0,
            "reviews_opened": 0,
            "acknowledged": 0,
            "ignored": 0,
            "already_applied": 0,
        }

        for sel in norm_sels:
            rid = sel["row_id"]
            act = sel["action"]
            item = items_by_id[rid]
            cls = item["classification"]

            # Semantic item-level idempotency check (same preview_id + row_id + action already recorded)
            prev_ev = db.execute(
                """SELECT seq, data FROM events
                   WHERE kind = 'statement_reconcile'
                     AND json_extract(data, '$.preview_id') = ?
                     AND json_extract(data, '$.row_id') = ?
                     AND json_extract(data, '$.action') = ?
                     AND reverses IS NULL
                   ORDER BY seq DESC LIMIT 1""",
                (preview_id, rid, act),
            ).fetchone()
            if prev_ev is not None:
                counts["already_applied"] += 1
                applied_details.append({
                    "row_id": rid,
                    "action": act,
                    "seq": int(prev_ev[0]),
                    "already_applied": True,
                })
                continue

            # Resolve target (ticket_id, op_id, account_id) from preview + live DB
            target_ticket_id: str | None = None
            target_op_id: str | None = None
            target_account_id: str | None = None

            if cls == "unmatched_ledger":
                target_ticket_id = item["ticket_id"]
            elif cls in ("exact_match", "discrepancy"):
                lm = item.get("ledger_match") or {}
                if lm.get("kind") == "ticket":
                    target_ticket_id = lm["ticket_id"]
                elif lm.get("kind") == "cashflow":
                    target_account_id = lm["account_id"]
            elif cls == "ambiguous":
                if sel["ticket_id"]:
                    target_ticket_id = sel["ticket_id"]
                elif sel["event_seq"]:
                    cand_cf = next(
                        (c for c in (item.get("candidates") or []) if c.get("seq") == sel["event_seq"]),
                        None,
                    )
                    if cand_cf:
                        target_account_id = cand_cf["account_id"]
                elif act == "flag_review":
                    # If flagging an ambiguous row without picking one ticket, attach review to account
                    cands = item.get("candidates") or []
                    cand_accs = {c.get("account_id") for c in cands if c.get("account_id")}
                    if len(cand_accs) == 1:
                        target_account_id = next(iter(cand_accs))

            ticket_row: dict[str, Any] | None = None
            if target_ticket_id is not None:
                ticket_row = _one_as_dict(
                    db.execute("SELECT * FROM tickets WHERE id = ?", (target_ticket_id,))
                )
                if ticket_row is None:
                    raise BetError("not_found", 404, f"Tiket {target_ticket_id} neexistuje.")
                if allowed_account_ids and ticket_row["account"] not in allowed_account_ids:
                    raise BetError("invalid_request", 422, "Tiket nepatrí do účtu tohto výpisu.")
                target_op_id = ticket_row["op"]
                target_account_id = ticket_row["account"]

            if target_account_id is None:
                target_account_id = default_acc_id

            evd = _make_evidence(preview, rid, ts_now)
            stmt_obj = item.get("statement") or {}
            ev_data: dict[str, Any] = {
                "preview_id": preview_id,
                "row_id": rid,
                "row_number": item.get("row_number"),
                "classification": cls,
                "action": act,
                "match_rule": item.get("match_rule"),
                "bookmaker": preview["bookmaker"],
            }
            if sel["note"]:
                ev_data["note"] = sel["note"]
            if sel["event_seq"]:
                ev_data["matched_cashflow_seq"] = sel["event_seq"]
            if stmt_obj.get("external_ticket_id"):
                ev_data["external_ticket_id"] = stmt_obj["external_ticket_id"]
            if item.get("diffs"):
                ev_data["diffs_count"] = len(item["diffs"])

            attached_ext = False
            already_had_ext = False
            if sel["attach_external_id"]:
                if ticket_row is None:
                    raise BetError(
                        "invalid_request",
                        422,
                        f"Akcia attach_external_id pre {rid} vyžaduje spárovaný tiket.",
                    )
                if ticket_row["submission"] != "accepted":
                    raise BetError(
                        "not_accepted",
                        422,
                        f"Externé ID nemožno priradiť k neprijatému tiketu (stav {ticket_row['submission']}); "
                        "použite štandardný príkaz accept s dokladom alebo akciu flag_review.",
                    )
                ext_id = stmt_obj["external_ticket_id"].strip()
                cur_ext = ticket_row.get("external_id")
                if cur_ext is not None:
                    if cur_ext == ext_id:
                        already_had_ext = True
                    else:
                        raise BetError(
                            "external_conflict",
                            409,
                            f"Tiket {target_ticket_id} už má priradené iné externé ID ({cur_ext}).",
                        )
                else:
                    other = db.execute(
                        "SELECT id FROM tickets WHERE account = ? AND external_id = ? AND id <> ?",
                        (target_account_id, ext_id, target_ticket_id),
                    ).fetchone()
                    if other is not None:
                        raise BetError(
                            "external_conflict",
                            409,
                            f"Externé ID {ext_id} už patrí inému tiketu ({other[0]}).",
                        )
                    # Set external_id ONLY — NEVER mutate submission/accepted_minor/accepted_odds/entries!
                    db.execute(
                        "UPDATE tickets SET external_id = ? WHERE id = ?",
                        (ext_id, target_ticket_id),
                    )
                    attached_ext = True
                    ev_data["external_id_attached"] = ext_id
                    counts["attached_external_ids"] += 1

            seq = _insert_event(
                "statement_reconcile",
                ev_data,
                op=target_op_id,
                ticket=target_ticket_id,
                account=target_account_id,
                effective_us=ts_now,
                evidence=evd,
            )

            review_id: str | None = None
            if act == "flag_review":
                if not (target_op_id or target_ticket_id or target_account_id):
                    raise BetError(
                        "account_required",
                        422,
                        "Otvorenie review vyžaduje existujúci účet pre stávkovku v evidencii.",
                    )
                reason = sel["review_reason"] or f"statement_{cls}"
                review_id = _insert_review(
                    reason,
                    seq,
                    op=target_op_id,
                    ticket=target_ticket_id,
                    account=target_account_id,
                )
                counts["reviews_opened"] += 1
            elif act == "acknowledge_match":
                counts["acknowledged"] += 1
            elif act == "ignore":
                counts["ignored"] += 1

            applied_details.append({
                "row_id": rid,
                "action": act,
                "seq": seq,
                "ticket_id": target_ticket_id,
                "op_id": target_op_id,
                "account_id": target_account_id,
                "external_id_attached": attached_ext,
                "external_id_already_set": already_had_ext,
                "review_id": review_id,
                "already_applied": False,
            })

        # Optional explicit statement balance freshness reconciliation (mirrors bettracker_accounts._reconcile)
        balance_reconcile_out: dict[str, Any] | None = None
        if norm_bal_rec is not None:
            bal_acc = norm_bal_rec["account_id"]
            acc_row = _one_as_dict(db.execute("SELECT * FROM accounts WHERE id = ?", (bal_acc,)))
            if acc_row is None:
                raise BetError("not_found", 404, "Účet pre zosúladenie zostatku sa nenašiel.")
            if (acc_row["book"], acc_row["currency"], acc_row["scale"]) != (
                    preview["bookmaker"], preview["currency"], preview["scale"]):
                raise BetError("invalid_request", 422, "Výpis nezodpovedá účtu.")
            obs_us = norm_bal_rec["observed_us"]
            stmt_minor = norm_bal_rec["statement_minor"]
            last_rec_st = db.execute(
                "SELECT MAX(effective_us) FROM events WHERE account = ? AND kind = 'account_status'"
                " AND json_extract(data, '$.status') = 'reconcile'",
                (bal_acc,),
            ).fetchone()
            if last_rec_st and last_rec_st[0] is not None and obs_us < int(last_rec_st[0]):
                raise BetError(
                    "invalid_payload",
                    422,
                    "Čas pozorovania výpisu je starší než návrat účtu do režimu reconcile.",
                )
            book_minor = _book_at(db, bal_acc, obs_us)
            diff_minor = stmt_minor - book_minor
            row_id = norm_bal_rec["row_id"]
            rec_evd = (_make_evidence(preview, "balance", obs_us) if row_id else
                       {"type": "operator_attestation", "reference": f"manual:{eff_request_id}", "at_us": obs_us})
            rec_seq = _insert_event(
                "reconcile",
                {
                    "account": bal_acc,
                    "statement_minor": stmt_minor,
                    "observed_us": obs_us,
                    "reason": norm_bal_rec["reason"],
                    "matched": diff_minor == 0,
                    "difference_minor": diff_minor,
                    "book_minor": book_minor,
                    "preview_id": preview_id,
                    "source": "statement_row" if row_id else "manual",
                    "row_id": row_id,
                },
                account=bal_acc,
                effective_us=obs_us,
                evidence=rec_evd,
            )
            if diff_minor == 0:
                new_rec_us = max(obs_us, acc_row["reconciled_us"] or 0)
                db.execute("UPDATE accounts SET reconciled_us = ? WHERE id = ?", (new_rec_us, bal_acc))
                db.execute(
                    "UPDATE reviews SET resolved_seq = ? WHERE account = ? AND reason = 'reconcile_mismatch'"
                    " AND resolved_seq IS NULL AND opened_seq IN"
                    " (SELECT seq FROM events WHERE effective_us <= ?)",
                    (rec_seq, bal_acc, obs_us),
                )
                balance_reconcile_out = {
                    "account_id": bal_acc,
                    "seq": rec_seq,
                    "matched": True,
                    "statement_minor": stmt_minor,
                    "book_minor": book_minor,
                    "difference_minor": 0,
                    "reconciled_us": new_rec_us,
                    "can_infer_acceptance": False,
                }
            else:
                db.execute("UPDATE accounts SET reconciled_us = NULL WHERE id = ?", (bal_acc,))
                rev_id = _insert_review("reconcile_mismatch", rec_seq, account=bal_acc)
                balance_reconcile_out = {
                    "account_id": bal_acc,
                    "seq": rec_seq,
                    "matched": False,
                    "statement_minor": stmt_minor,
                    "book_minor": book_minor,
                    "difference_minor": diff_minor,
                    "review_id": rev_id,
                    "can_infer_acceptance": False,
                }

        # Derive open operation state if a review was added to an open operation
        for op_id in sorted(touched["operations"]):
            op_row = _one_as_dict(db.execute("SELECT * FROM operations WHERE id = ?", (op_id,)))
            if op_row is None or op_row["closed_us"] is not None:
                continue
            new_state = _derive_op(db, op_row)
            if new_state != op_row["state"]:
                _insert_event("state", {"before": op_row["state"], "after": new_state}, op=op_id)
                db.execute(
                    "UPDATE operations SET state = ?, closed_us = ? WHERE id = ?",
                    (new_state, ts_now if new_state == "abandoned" else None, op_id),
                )

        # Bump versions on touched rows & record versions event (matching Transaction.finish)
        if n_counter > 0:
            versions_changes: dict[str, dict[str, list[int]]] = {}
            for table in ("accounts", "tickets", "operations"):
                ids = sorted(touched[table])
                if not ids:
                    continue
                versions_changes[table] = {}
                for ident in ids:
                    before = int(db.execute(f"SELECT version FROM {table} WHERE id = ?", (ident,)).fetchone()[0])
                    db.execute(f"UPDATE {table} SET version = version + 1 WHERE id = ?", (ident,))
                    versions_changes[table][ident] = [before, before + 1]
            ctl_ver = 0
            if _table_exists(db, "control"):
                ctl_row = db.execute("SELECT version FROM control WHERE id = 1").fetchone()
                if ctl_row is not None:
                    ctl_ver = int(ctl_row[0])
            _insert_event("versions", {"changes": versions_changes, "control": ctl_ver})
            # Verify all ledger balance invariants before committing
            _verify_balances(db)

        last_seq = int(db.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0])

        reply_payload: dict[str, Any] = {
            "request_id": eff_request_id,
            "duplicate": False,
            "preview_id": preview_id,
            "bookmaker": preview["bookmaker"],
            "account": preview.get("account"),
            "applied": {
                **counts,
                "details": applied_details,
            },
            "balance_reconcile": balance_reconcile_out,
            "last_seq": last_seq,
            # Keep 'detail' key compatible with bettracker_views.replay() if queried via /v2/command
            "detail": {
                "preview_id": preview_id,
                "applied": counts,
                "balance_reconcile": balance_reconcile_out,
            },
        }
        db.execute(
            "INSERT INTO commands(request_id, actor, digest, committed_us, reply) VALUES(?, ?, ?, ?, ?)",
            (eff_request_id, actor, digest, ts_now, _json(reply_payload)),
        )
        return reply_payload


def confirm_statement_bytes(
    store_or_conn,
    *,
    raw_bytes: bytes,
    filename: str,
    bookmaker: str,
    preview_id: str,
    selections: list[dict[str, Any]],
    account_id: str | None = None,
    currency: str = "EUR",
    actor: str = "owner",
    request_id: str | None = None,
    confirmed: bool = True,
    confirm_balance_reconcile: dict[str, Any] | None = None,
    now_us: int | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_rows: int = DEFAULT_MAX_ROWS,
    sheet: str | int | None = None,
    timestamp_window_s: int = DEFAULT_TIMESTAMP_WINDOW_S,
) -> dict[str, Any]:
    """Stateless parse + verify preview_id + idempotent confirm wrapper for HTTP endpoints.

    Checks command idempotency FIRST so exact retries with the same request_id return
    duplicate=True even after the first call mutated tickets.external_id or opened reviews.
    """
    if actor != "owner":
        raise BetError("forbidden", 403, "Potvrdenie výpisu vyžaduje oprávnenie vlastníka.")
    if confirmed is not True:
        raise BetError("confirmation_required", 422, "Potvrdenie výpisu vyžaduje confirmed=true.")
    if not isinstance(preview_id, str) or not re.fullmatch(r"[0-9a-f]{64}", preview_id):
        raise BetError("invalid_request", 422, "Neplatné preview_id.")
    if confirm_balance_reconcile is not None:
        if not isinstance(confirm_balance_reconcile, dict):
            raise BetError("invalid_request", 422, "confirm_balance_reconcile musí byť objekt.")
        if confirm_balance_reconcile.get("confirmed") is not True:
            raise BetError("confirmation_required", 422, "Zosúladenie zostatku vyžaduje confirmed=true.")
        reason_chk = confirm_balance_reconcile.get("reason")
        if reason_chk is not None:
            _validate_safe_text(reason_chk, field="reason", max_len=256)

    book = _require_bookmaker(bookmaker)
    cur = _validate_currency(currency)
    norm_sels = _normalize_selections(selections)

    # Check idempotency BEFORE re-previewing if request_id is supplied (stateless retry safety)
    if request_id is not None:
        if not isinstance(request_id, str) or not _UUID4_RE.fullmatch(request_id):
            raise BetError("invalid_request", 400, "request_id musí byť platné UUID.")
        with _read_db(store_or_conn) as db:
            row = db.execute("SELECT digest, reply FROM commands WHERE request_id = ?", (request_id,)).fetchone()
            if row is not None and confirm_balance_reconcile is None:
                accs = _load_target_accounts(db, bookmaker=book, currency=cur, account_id=account_id)
                acc_ids = [a["id"] for a in accs]
                eff_acc = acc_ids[0] if len(acc_ids) == 1 else (account_id if account_id in acc_ids else None)
                expected_digest = _confirmation_digest(preview_id, book, eff_acc, norm_sels, None)
                if row[0] == expected_digest:
                    rep = json.loads(row[1])
                    rep["duplicate"] = True
                    return rep
                raise BetError(
                    "idempotency_conflict",
                    409,
                    "Tento request_id už patrí inému potvrdeniu výpisu.",
                )

    parsed = parse_statement_bytes(
        raw_bytes,
        filename,
        bookmaker=book,
        max_bytes=max_bytes,
        max_rows=max_rows,
        default_currency=currency,
        scale=statement_scale(store_or_conn, book, cur, account_id),
        sheet=sheet,
    )
    preview = preview_statement_reconciliation(
        store_or_conn,
        bookmaker=book,
        rows=parsed,
        currency=currency,
        account_id=account_id,
        timestamp_window_s=timestamp_window_s,
        now_us=now_us,
    )
    # If confirm_balance_reconcile was provided and request_id already existed, check replay
    # before rejecting preview_id mismatch caused by our own prior commit!
    if request_id is not None and confirm_balance_reconcile is not None:
        bal_norm = _normalize_balance_reconcile(confirm_balance_reconcile, preview)
        with _read_db(store_or_conn) as db:
            row = db.execute("SELECT digest, reply FROM commands WHERE request_id = ?", (request_id,)).fetchone()
            if row is not None:
                expected_digest = _confirmation_digest(preview_id, book, preview.get("account"), norm_sels, bal_norm)
                if row[0] == expected_digest:
                    rep = json.loads(row[1])
                    rep["duplicate"] = True
                    return rep
                raise BetError(
                    "idempotency_conflict",
                    409,
                    "Tento request_id už patrí inému potvrdeniu výpisu.",
                )

    return apply_statement_confirmation(
        store_or_conn,
        preview=preview,
        selections=selections,
        actor=actor,
        request_id=request_id,
        expected_preview_id=preview_id,
        confirmed=confirmed,
        confirm_balance_reconcile=confirm_balance_reconcile,
        now_us=now_us,
    )
