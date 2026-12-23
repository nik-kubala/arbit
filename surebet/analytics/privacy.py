"""Strict zero-PII and zero-balance redaction helpers for ``surebet.analytics``.

Ensures no real account balances, credentials, cookies, tokens, emails, proxy URLs,
ticket IDs, match names, or forensic audit directory paths can ever enter analytics
snapshots, stdout, JSON outputs, or generated Markdown reports.
"""
from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import asdict, is_dataclass
from enum import Enum
from typing import Any

from surebet.execution.pilot_contracts import sanitize_pilot_text

FORBIDDEN_KEYS: frozenset[str] = frozenset(
    {
        "balance",
        "balance_minor",
        "balance_eur",
        "balance_cents",
        "wallet",
        "username",
        "user",
        "email",
        "cookie",
        "cookies",
        "set_cookie",
        "token",
        "password",
        "passwd",
        "secret",
        "authorization",
        "proxy_url",
        "proxy_password",
        "ticket_id",
        "external_ticket_id",
        "leg1_ticket_id",
        "leg2_ticket_id",
        "match_name",
        "home",
        "away",
        "audit_dir",
        "owner_key",
        "chat_id",
        "client_ip",
    }
)

_INSUFFICIENT_BALANCE_NUM_RE = re.compile(
    r"(?i)\binsufficient_balance\s*:\s*[\d.,]+\s*[<>=]+\s*[\d.,]+"
)
_BALANCE_KV_RE = re.compile(
    r"(?i)\b(balance(?:_[a-z0-9]+)*)\s*([:=])\s*[\d.,]+(?:\s*(?:EUR|eur|€|cents))?"
)
_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9.-])"
)
_VNC_URL_RE = re.compile(r"(?i)\bvnc://[^\s\"'<>]+")
_PROXY_AUTH_URL_RE = re.compile(
    r"(?i)\b(?:https?|socks5h?|socks4a?|socks5|socks4|ftp|wss?)://[^\s/@\"'<>]+:[^\s/@\"'<>]+@[^\s\"'<>]+"
)
_AUDIT_DIR_PATH_RE = re.compile(r"/var/lib/surebet-phase-b/audit/[A-Za-z0-9_.-]+")

# Detection patterns for assert_zero_pii_text (strict audit gate)
_AUDIT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("email_address", _EMAIL_RE),
    (
        "jwt_token",
        re.compile(
            r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}(?![A-Za-z0-9_-])"
        ),
    ),
    (
        "telegram_bot_token",
        re.compile(r"(?<![A-Za-z0-9_-])(?:bot)?\d{6,15}:[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])"),
    ),
    (
        "auth_header",
        re.compile(r"(?i)\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{6,}"),
    ),
    (
        "cookie_header",
        re.compile(r"(?i)\b(?:set-)?cookie\s*[:=]\s*(?!<REDACTED>)[^\r\n;<\"']+"),
    ),
    (
        "insufficient_balance_numeric",
        re.compile(r"(?i)\binsufficient_balance\s*:\s*\d+"),
    ),
    (
        "balance_minor_numeric",
        re.compile(r"(?i)\bbalance_minor\s*[:=]\s*\d+"),
    ),
    (
        "balance_eur_numeric",
        re.compile(r"(?i)\bbalance_eur\s*[:=]\s*[\d.,]+"),
    ),
    (
        "balance_cents_numeric",
        re.compile(r"(?i)\bbalance_cents\s*[:=]\s*\d+"),
    ),
    (
        "audit_dir_key",
        re.compile(r"(?i)\baudit_dir\b"),
    ),
    (
        "audit_dir_instance_path",
        _AUDIT_DIR_PATH_RE,
    ),
    (
        "proxy_credentials_url",
        re.compile(r"(?i)[a-z][a-z0-9+.-]*://(?!<REDACTED>@)[^\s/@]+:[^\s/@]+@"),
    ),
    (
        "hex64_secret_key",
        re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])"),
    ),
    (
        "vnc_url",
        _VNC_URL_RE,
    ),
)


def _norm_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", key.strip().lower()).strip("_")


def sanitize_analytics_text(text: str) -> str:
    """Redact secrets, proxy auth, emails, VNC URLs, audit paths, and numeric balances."""
    if not isinstance(text, str) or not text:
        return text if isinstance(text, str) else str(text)
    out = _PROXY_AUTH_URL_RE.sub("<REDACTED_PROXY_URL>", text)
    out = _VNC_URL_RE.sub("<REDACTED_VNC_URL>", out)
    out = sanitize_pilot_text(out)
    out = _AUDIT_DIR_PATH_RE.sub("<REDACTED_AUDIT_PATH>", out)
    out = _INSUFFICIENT_BALANCE_NUM_RE.sub("insufficient_balance:<REDACTED>", out)
    out = _BALANCE_KV_RE.sub(r"\1\2<REDACTED>", out)
    out = _EMAIL_RE.sub("<REDACTED_EMAIL>", out)
    return out


def sanitize_analytics_mapping(obj: Any, *, _depth: int = 0) -> Any:
    """Recursively redact forbidden keys and sanitize all string values."""
    if _depth > 24:
        return "<TRUNCATED>"
    if obj is None or isinstance(obj, (bool, int)):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, Enum):
        return sanitize_analytics_mapping(obj.value, _depth=_depth + 1)
    if isinstance(obj, str):
        return sanitize_analytics_text(obj)
    if isinstance(obj, (bytes, bytearray)):
        return "<REDACTED_BYTES>"
    if is_dataclass(obj) and not isinstance(obj, type):
        return sanitize_analytics_mapping(asdict(obj), _depth=_depth + 1)
    if isinstance(obj, Mapping):
        clean: dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if _norm_key(ks) in FORBIDDEN_KEYS:
                clean[ks] = "<REDACTED>"
            else:
                clean[ks] = sanitize_analytics_mapping(v, _depth=_depth + 1)
        return clean
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [sanitize_analytics_mapping(item, _depth=_depth + 1) for item in obj]
    return sanitize_analytics_text(str(obj))


def assert_zero_pii_text(text: str) -> list[str]:
    """Return list of privacy violation labels detected in ``text`` (empty == clean)."""
    if not isinstance(text, str) or not text:
        return []
    violations: list[str] = []
    for label, pattern in _AUDIT_PATTERNS:
        if pattern.search(text):
            violations.append(label)
    return violations


def require_zero_pii_text(text: str, *, context: str = "output") -> None:
    """Raise ``ValueError`` if any privacy/balance violation is detected in ``text``."""
    violations = assert_zero_pii_text(text)
    if violations:
        raise ValueError(
            f"Privacy invariant violation in {context}: detected {', '.join(violations)}"
        )


__all__ = [
    "FORBIDDEN_KEYS",
    "assert_zero_pii_text",
    "require_zero_pii_text",
    "sanitize_analytics_mapping",
    "sanitize_analytics_text",
]
