"""Instant per-step Telegram reporting for the R21 micro-pilot engine.

Reuses the existing stdlib-only Inspector Telegram transport
(`surebet.inspector.telegram_alerts.TelegramAlerter.from_env` + `send_message`)
WITHOUT touching `/etc/surebet-server/inspector-telegram.env`, WITHOUT using
`requests`, and WITHOUT allowing opportunity-alert quiet hours, 1h cooldowns,
or daily arb-alert limits to suppress urgent execution / storno / STOP alerts.

Transport is 100% injectable/mockable (`sender`, `transport`, or `from_env(opener=...)`)
so tests make ZERO real network calls. Transport exceptions NEVER raise into the
execution engine and NEVER log tokens, chat IDs, cookies, or raw exception payloads.
"""
from __future__ import annotations

import html
import logging
import math
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Protocol, runtime_checkable

from ..inspector.telegram_alerts import BETTRACKER_URL, TelegramAlerter
from .pilot_contracts import session_reason_code

__all__ = [
    "DIAGNOSTIC_IDENTITY_WARNING_SK",
    "NotificationResult",
    "PilotTelegramNotifier",
    "TelegramSenderProtocol",
    "UNVERIFIED_OVERRIDE_WARNING_SK",
    "format_eur_exact",
    "format_odds_display",
    "sanitize_telegram_text",
]

log = logging.getLogger("surebet.execution.pilot_telegram")

MAX_TELEGRAM_CHARS = 4000
UNVERIFIED_OVERRIDE_WARNING_SK = "⚠️ Neoverený settlement — skontroluj v okne storna (5–10 min)"
DIAGNOSTIC_IDENTITY_WARNING_SK = "⚠️ Diagnostická identita — skontroluj tímy v okne storna (5–10 min)"

_HTML_INPUT_TAG_RE = re.compile(r"(?i)<input\b[^>]*>")
_HTML_INPUT_SECRET_ATTR_RE = re.compile(
    r"(?i)\b(?:type\s*=\s*[\"']?password\b|(?:name|id|data-test|data-testid|data-atid|autocomplete)\s*=\s*[\"']?[^\"'\s>]*"
    r"(?:password|passwd|pwd|secret|token|csrf|xsrf|auth|otp|pin|iban|session|cookie|api[-_]?key|login[-_]?token))"
)
_HTML_INPUT_VALUE_RE = re.compile(r"(?i)\b(value\s*=\s*)(?:\"[^\"]*\"|'[^']*'|[^\s>]+)")


def _redact_html_secret_inputs(text: str, replacement: str = "[REDACTED]") -> str:
    """Redact `value=...` on HTML `<input>` tags with password/secret/token/data-test/data-atid markers."""
    def _sub_tag(match: re.Match[str]) -> str:
        tag = match.group(0)
        if not _HTML_INPUT_SECRET_ATTR_RE.search(tag):
            return tag
        return _HTML_INPUT_VALUE_RE.sub(rf'\1"{replacement}"', tag)

    return _HTML_INPUT_TAG_RE.sub(_sub_tag, text)


_SECRET_PATTERNS = (
    # URLs carrying credentials (http/https/socks4/socks5/ftp/ws/vnc)
    re.compile(r"(?i)(?:https?|socks5h?|socks4a?|socks5|socks4|ftp|wss?|vnc)://[^\s/@]+@[^\s\"'<>]+"),
    # Telegram Bot API URLs
    re.compile(r"(?i)https?://api\.telegram\.org/bot[^\s\"'<>]+"),
    # Raw JWT tokens (3 base64url segments starting with eyJ)
    re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?![A-Za-z0-9_-])"),
    # Telegram Bot tokens (including trailing '-' or '_')
    re.compile(r"(?<![A-Za-z0-9_-])(?:bot)?\d{6,14}:[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])"),
    # Multi-pair Cookie / Set-Cookie headers
    re.compile(r"(?i)\b(?:set-)?cookie\s*[:=]\s*[^;\r\n]+(?:\s*;\s*[^;\r\n]+)*"),
    # Authorization & Proxy-Authorization headers (Basic/Bearer/Digest/bare)
    re.compile(r"(?i)\b(?:proxy-)?authorization\s*[:=]\s*(?:(?:basic|bearer|digest|negotiate|ntlm)\s+)?[^\s,;]+"),
    # Standalone Bearer / Basic credentials
    re.compile(r"(?i)\bbearer\s+[^\s,;]+"),
    re.compile(r"(?i)\bbasic\s+[A-Za-z0-9+/=_-]{8,}"),
    # API keys, tokens, passwords, session IDs
    re.compile(
        r"(?i)\b(?:x-api-key|x-auth-token|x-access-token|api[-_]?key|auth[-_]?key|private[-_]?key|"
        r"access[-_]?token|refresh[-_]?token|bot[-_]?token|csrf[-_]?token|session[-_]?id|"
        r"token|password|passwd|pwd|secret)\s*[:=]\s*[^\s,;\"'<>}\]]+"
    ),
    # 64-hex keys/digests
    re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])"),
)
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_HTML_TOKEN_RE = re.compile(r"</?[A-Za-z][^>]*>|&(?:#\d+|#x[0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]+);|[^<&]+|[<&]")
_OPEN_TAG_RE = re.compile(r"^<([A-Za-z][A-Za-z0-9]*)(?:\s[^>]*)?>$")
_CLOSE_TAG_RE = re.compile(r"^</([A-Za-z][A-Za-z0-9]*)\s*>$")

_ANOMALY_LABELS_SK: dict[str, str] = {
    "LOGGED_OUT": "Neočakávané odhlásenie zo stávkovky",
    "CHALLENGE_2FA_CAPTCHA": "Vyžadované 2FA / CAPTCHA / anti-bot overenie",
    "ACCESS_DENIED_WAF": "Prístup zamietnutý (403 / WAF)",
    "PROXY_ERROR": "Chyba proxy spojenia",
    "UNCERTAIN": "Neistý výsledok podania (UNCERTAIN — zákaz opakovaného podania)",
    "LEG1_SUBMIT_UNCERTAIN": "Neistý výsledok podania 1. nohy (UNCERTAIN)",
    "LEG2_SUBMIT_UNCERTAIN": "Neistý výsledok podania 2. nohy (UNCERTAIN)",
    "LEG2_UNHEDGED_PARTIAL": "Nezabezpečená otvorená 1. noha po zlyhaní 2. nohy",
    "STORNO_FAILED": "Online storno 1. nohy zlyhalo",
    "STORNO_UNCERTAIN": "Neistý stav online storna 1. nohy (UNCERTAIN)",
    "STORNO_UNVERIFIED": "Storno 1. nohy bez dvojitého dôkazu (unverified)",
    "STORNO_WINDOW_EXPIRED": "Okno online storna vypršalo",
    "INSUFFICIENT_BALANCE": "Nedostatočný zostatok na účte",
    "DOM_SELECTOR_MISSING": "Chýbajúci alebo zmenený DOM prvok stávkovky",
    "UNHANDLED_EXCEPTION": "Neočakávaná interná výnimka motora",
    "DRIVER_CONNECTION_LOST_REPEATED": "Opakovaná strata spojenia s prehliadačom v DRY-RUN (3× za hodinu)",
    "OPERATOR_EMERGENCY_STOP": "Núdzové zastavenie operátorom (Emergency STOP)",
}

_VNC_REQUIRED_REASONS_SK: dict[str, str] = {
    "session_unconfirmed": "Stav účtu sa nepodarilo overiť",
    "auto_relogin_outcome_unknown": "Výsledok posledného automatického prihlásenia sa nepodarilo zistiť",
    "auto_relogin_daily_limit": "Denný limit automatických prihlásení je vyčerpaný",
    "vnc_unverified": "Po ukončení VNC sa prihlásenie nepodarilo overiť",
    "vnc_guest": "Po ukončení VNC je účet odhlásený",
    "conflicting_session": "Stránka zobrazuje súčasne prihlásenie aj znaky aktívneho účtu",
    "probe_inconclusive": "Stav účtu sa nepodarilo overiť",
    "autofill_empty": "Chrome Password Manager nevyplnil prihlasovacie údaje (prázdne polia)",
    "http_redirect_302": "Stávkovka presmerovala kontrolu na inú stránku",
    "access_denied_waf": "Prístup zastavila ochrana stránky",
    "logout_rg": "Stávkovka ukončila reláciu cez logout-rg. Automatické prihlásenie je pozastavené.",
    "login_form_not_found": "Prihlasovací formulár sa na stránke nenašiel",
    "login_failed": "Automatické prihlásenie zlyhalo (účet ostal odhlásený)",
    "challenge_2fa": "Vyžadované 2FA / SMS overenie",
    "captcha": "Vyžadovaná CAPTCHA / anti-bot výzva",
    "waf_blocked": "Prístup zablokovaný WAF / Cloudflare",
    "cloudflare_waf": "Prístup zablokovaný WAF / Cloudflare",
    "http_403_forbidden": "Prístup zamietnutý (HTTP 403)",
    "http_429_rate_limit": "Obmedzenie požiadaviek (HTTP 429)",
    "http_407_proxy_auth": "Chyba autentifikácie proxy (HTTP 407)",
    "session_logged_out": "Relácia vypršala — vyžaduje sa opätovné prihlásenie",
    "relogin_timeout": "Časový limit automatického prihlásenia vypršal",
    "relogin_error": "Chyba pri pokuse o automatické prihlásenie",
}

_SHORT_BOOK: dict[str, str] = {
    "FortunaSK": "Fortuna",
    "NikeSK": "Niké",
    "fortuna": "Fortuna",
    "nike": "Niké",
}


@runtime_checkable
class TelegramSenderProtocol(Protocol):
    """Minimal sender interface satisfied by `TelegramAlerter` and test mocks."""

    @property
    def enabled(self) -> bool: ...

    def send_message(self, text: str) -> tuple[str, bool]: ...


@dataclass(frozen=True)
class NotificationResult:
    """Structured non-raising outcome of one instant Telegram notification."""

    ok: bool
    kind: str  # "successes" | "http_errors" | "errors" | "disabled"
    alert_type: str
    sent_at: float
    text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "kind": self.kind,
            "alert_type": self.alert_type,
            "sent_at": self.sent_at,
            "text": self.text,
        }

    def __getitem__(self, key: str) -> Any:
        d = self.to_dict()
        if key not in d:
            raise KeyError(key)
        return d[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)


def _unwrap_enum(value: Any) -> Any:
    """Extract `.value` from `Enum` (prevents Python 3.11+ `str(StrEnum)` -> `'Cls.VAL'`)."""
    return value.value if isinstance(value, Enum) else value


def sanitize_telegram_text(value: Any, *, max_len: int = 300, fallback: str = "?") -> str:
    """Redact secrets/control chars and HTML-escape untrusted values, bounded POST-escape to `<= max_len`."""
    value = _unwrap_enum(value)
    raw = str(value if value is not None else "").strip()
    raw = _CTRL_RE.sub(" ", raw)
    raw = _redact_html_secret_inputs(raw, replacement="[REDACTED]")
    for pat in _SECRET_PATTERNS:
        raw = pat.sub("[REDACTED]", raw)
    raw = " ".join(raw.split())
    if not raw:
        raw = fallback
    escaped = html.escape(raw, quote=True)
    if len(escaped) <= max_len:
        return escaped
    # Shrink unescaped prefix so post-escape result + ellipsis strictly fits <= max_len without splitting entities
    lo, hi = 0, len(raw)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        cand = html.escape(raw[:mid].rstrip(), quote=True) + "…"
        if len(cand) <= max_len:
            lo = mid
        else:
            hi = mid - 1
    if lo == 0:
        return html.escape(fallback, quote=True)[:max_len]
    return html.escape(raw[:lo].rstrip(), quote=True) + "…"


def _resolve_cents(*, eur: int | None = None, cents: int | None = None, name: str = "amount") -> int:
    if cents is not None:
        if isinstance(cents, bool) or not isinstance(cents, int):
            raise TypeError(f"{name}_cents must be a strict int")
        if eur is not None:
            if isinstance(eur, bool) or not isinstance(eur, int):
                raise TypeError(f"{name}_eur must be a strict int")
            if eur * 100 != cents:
                raise ValueError(f"{name}_eur ({eur}) does not match {name}_cents ({cents})")
        return cents
    if eur is not None:
        if isinstance(eur, bool) or not isinstance(eur, int):
            raise TypeError(f"{name}_eur must be a strict int")
        return eur * 100
    raise ValueError(f"Either {name}_eur or {name}_cents must be provided")


def format_eur_exact(cents: int, *, signed: bool = False, compact_whole: bool = True) -> str:
    """Format exact integer EUR cents without float drift (`700 -> '7 €'`, `413 -> '4.13 €'`, `45 signed -> '+0.45 €'`)."""
    if isinstance(cents, bool) or not isinstance(cents, int):
        raise TypeError("cents must be a strict int")
    sign = ("-" if cents < 0 else "+") if signed else ("-" if cents < 0 else "")
    mag = abs(cents)
    if compact_whole and not signed and mag % 100 == 0:
        return f"{sign}{mag // 100} €"
    return f"{sign}{mag // 100}.{mag % 100:02d} €"


def format_odds_display(odds: Decimal | str | int | float) -> str:
    """Format decimal odds cleanly (`2.2 -> '2.20'`, `2.125 -> '2.125'`), bounded against huge exponents."""
    if isinstance(odds, bool) or odds is None:
        return "?"
    try:
        dec = odds if isinstance(odds, Decimal) else Decimal(str(odds).strip())
    except InvalidOperation:
        return sanitize_telegram_text(odds, max_len=24)
    if not dec.is_finite() or dec <= 0 or dec.adjusted() >= 9 or dec.adjusted() < -6:
        return "?"
    norm = format(dec.normalize(), "f")
    if "." not in norm:
        return f"{norm}.00"
    whole, frac = norm.split(".", 1)
    if len(frac) < 2:
        return f"{whole}.{frac.ljust(2, '0')}"
    return norm


def _format_roi_badge(roi_pct_str: str | None) -> str:
    """Normalize optional ROI string (`'2.66'`, `'+2.66%'`, `'-0.50%'`) into `' (+2.66 %)'` / `' (-0.50 %)'`."""
    if roi_pct_str is None:
        return ""
    raw = str(roi_pct_str).strip()
    if not raw:
        return ""
    if raw.endswith("%"):
        raw = raw[:-1].strip()
    if not raw:
        return ""
    if raw.startswith("+"):
        sign, body = "+", raw[1:].strip()
    elif raw.startswith("-"):
        sign, body = "-", raw[1:].strip()
    else:
        sign, body = "+", raw
    if not body:
        return ""
    return f" ({sign}{sanitize_telegram_text(body, max_len=20)} %)"


def _safe_truncate_html(text: str, limit: int = MAX_TELEGRAM_CHARS) -> str:
    """Truncate Telegram HTML to `<= limit` chars without ever splitting tags/entities or leaving unclosed tags."""
    if len(text) <= limit:
        return text
    if limit <= 1:
        return "…"[:limit]

    def _close_overhead(stack: list[str]) -> int:
        return sum(len(tag) + 3 for tag in stack)

    budget = limit - 1  # reserve 1 char for '…'
    out: list[str] = []
    cur_len = 0
    stack: list[str] = []

    for match in _HTML_TOKEN_RE.finditer(text):
        tok = match.group(0)
        cm = _CLOSE_TAG_RE.fullmatch(tok)
        if cm:
            tag = cm.group(1)
            if stack and stack[-1] == tag:
                out.append(tok)
                cur_len += len(tok)
                stack.pop()
            continue
        om = _OPEN_TAG_RE.fullmatch(tok)
        if om:
            tag = om.group(1)
            new_stack = stack + [tag]
            if cur_len + len(tok) + _close_overhead(new_stack) <= budget:
                out.append(tok)
                cur_len += len(tok)
                stack.append(tag)
                continue
            break
        if tok.startswith("&") and tok.endswith(";"):
            if cur_len + len(tok) + _close_overhead(stack) <= budget:
                out.append(tok)
                cur_len += len(tok)
                continue
            break
        avail = budget - cur_len - _close_overhead(stack)
        if avail <= 0:
            break
        if len(tok) <= avail:
            out.append(tok)
            cur_len += len(tok)
        else:
            out.append(tok[:avail])
            cur_len += avail
            break

    # Drop any trailing empty opening tags directly before the ellipsis
    while out and stack:
        om_last = _OPEN_TAG_RE.fullmatch(out[-1])
        if om_last and om_last.group(1) == stack[-1]:
            out.pop()
            stack.pop()
        else:
            break

    out.append("…")
    for tag in reversed(stack):
        out.append(f"</{tag}>")
    return "".join(out)


def _format_remaining_minutes(minutes: float | Decimal | int | None) -> str:
    if minutes is None or isinstance(minutes, bool):
        return "neznámy (okamžite skontroluj na Fortune!)"
    if isinstance(minutes, float) and not math.isfinite(minutes):
        return "neznámy (okamžite skontroluj na Fortune!)"
    try:
        dec = minutes if isinstance(minutes, Decimal) else Decimal(str(minutes))
    except InvalidOperation:
        return "neznámy (okamžite skontroluj na Fortune!)"
    if not dec.is_finite():
        return "neznámy (okamžite skontroluj na Fortune!)"
    if dec <= 0:
        return "0.0 min (okno pravdepodobne vypršalo!)"
    return f"{dec:.1f} min"


def _book_display(bookmaker: str | None) -> str:
    bookmaker = _unwrap_enum(bookmaker)
    if not bookmaker:
        return "?"
    return _SHORT_BOOK.get(str(bookmaker).strip(), sanitize_telegram_text(bookmaker, max_len=40))


def _clip_message(lines: list[str]) -> str:
    text = "\n".join(line for line in lines if line is not None)
    return _safe_truncate_html(text, MAX_TELEGRAM_CHARS)


class PilotTelegramNotifier:
    """Instant per-step Telegram notifier for micro-pilot execution.

    Inject either:
    - `sender`: an existing `TelegramAlerter` (or mock implementing `.send_message(text)`), OR
    - `transport`: a callable `(text: str) -> tuple[str, bool] | bool`, OR
    - call `PilotTelegramNotifier.from_env(opener=...)` which reads ONLY `TELEGRAM_BOT_TOKEN`
      and `TELEGRAM_CHAT_ID` from `os.environ` via `TelegramAlerter.from_env`.
    """

    def __init__(
        self,
        *,
        sender: TelegramSenderProtocol | Any | None = None,
        transport: Callable[[str], Any] | None = None,
        clock: Callable[[], float] = time.time,
        include_links: bool = True,
    ) -> None:
        if sender is not None and transport is not None:
            raise ValueError("Specify at most one of 'sender' or 'transport'")
        self._sender = sender
        self._transport = transport
        self._clock = clock
        self._include_links = bool(include_links)
        self._lock = threading.Lock()
        self._stats: dict[str, int] = {
            "attempted": 0,
            "successes": 0,
            "http_errors": 0,
            "errors": 0,
            "disabled": 0,
        }
        self._by_type: dict[str, int] = {}

    @classmethod
    def from_env(
        cls,
        *,
        opener: Any = None,
        clock: Callable[[], float] = time.time,
        include_links: bool = True,
    ) -> "PilotTelegramNotifier":
        """Build notifier from `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` env vars (never touches env files)."""
        alerter = TelegramAlerter.from_env(opener=opener, clock=clock, background=False)
        return cls(sender=alerter, clock=clock, include_links=include_links)

    @property
    def enabled(self) -> bool:
        if self._transport is not None:
            return True
        if self._sender is not None:
            return bool(getattr(self._sender, "enabled", True))
        return False

    def stats_snapshot(self) -> dict[str, Any]:
        """Thread-safe non-secret delivery counters."""
        with self._lock:
            return {
                **self._stats,
                "enabled": self.enabled,
                "by_type": dict(self._by_type),
            }

    def _record_stat(self, alert_type: str, kind: str) -> None:
        with self._lock:
            if kind != "disabled":
                self._stats["attempted"] += 1
            if kind in self._stats:
                self._stats[kind] += 1
            else:
                self._stats["errors"] += 1
            self._by_type[alert_type] = self._by_type.get(alert_type, 0) + 1

    def _send(self, alert_type: str, text: str) -> NotificationResult:
        now_ts = float(self._clock())
        clipped = _safe_truncate_html(text, MAX_TELEGRAM_CHARS)
        if not self.enabled:
            self._record_stat(alert_type, "disabled")
            return NotificationResult(ok=False, kind="disabled", alert_type=alert_type, sent_at=now_ts, text=clipped)
        try:
            if self._transport is not None:
                res = self._transport(clipped)
                if isinstance(res, tuple) and len(res) == 2:
                    kind, ok = str(res[0]), bool(res[1])
                else:
                    ok = bool(res)
                    kind = "successes" if ok else "errors"
            else:
                kind, ok = self._sender.send_message(clipped)
                kind, ok = str(kind), bool(ok)
        except Exception as exc:  # noqa: BLE001 — never propagate alert failures into execution or log secrets
            log.warning("Pilot Telegram alert (%s) zlyhal: %s", alert_type, type(exc).__name__)
            kind, ok = "errors", False
        self._record_stat(alert_type, kind)
        return NotificationResult(ok=ok, kind=kind, alert_type=alert_type, sent_at=now_ts, text=clipped)

    def _footer(self, audit_attempt_id: str | None) -> list[str]:
        out: list[str] = []
        if audit_attempt_id:
            out.append(f"<b>Forenzný audit ID:</b> <code>{sanitize_telegram_text(audit_attempt_id, max_len=128)}</code>")
        if self._include_links:
            out.append(f'<a href="{BETTRACKER_URL}">Otvoriť BetTracker</a>')
        return out

    def _override_warning_lines(
        self,
        *,
        unverified_pilot_override: bool = False,
        diagnostic_identity_override: bool = False,
        unverified_override_reasons: Any = None,
    ) -> list[str]:
        reasons = {
            str(r).strip().lower()
            for r in (unverified_override_reasons or ())
            if str(r).strip()
        }
        has_diag = bool(diagnostic_identity_override) or ("diagnostic_identity" in reasons)
        has_unver_sett = ("settlement_unverified" in reasons) or (
            bool(unverified_pilot_override) and not has_diag and not reasons
        )
        out: list[str] = []
        if has_diag:
            out.append(DIAGNOSTIC_IDENTITY_WARNING_SK)
        if has_unver_sett:
            out.append(UNVERIFIED_OVERRIDE_WARNING_SK)
        return out

    # -- Alert #1: Leg 1 placed ----------------------------------------------

    def notify_leg1_placed(
        self,
        match: str,
        market: str,
        selection: str,
        odds: Decimal | str | int,
        stake_eur: int | None = None,
        ticket_id: str = "",
        *,
        stake_cents: int | None = None,
        bookmaker: str = "FortunaSK",
        unverified_pilot_override: bool = False,
        diagnostic_identity_override: bool = False,
        unverified_override_reasons: Any = None,
        audit_attempt_id: str | None = None,
        capped: bool = False,
    ) -> NotificationResult:
        """Alert #1 immediately after Leg 1 (FortunaSK) placement."""
        cents = _resolve_cents(eur=stake_eur, cents=stake_cents, name="stake")
        stake_txt = format_eur_exact(cents, signed=False, compact_whole=True)
        cap_note = " (krátený vklad)" if capped else ""
        lines: list[str] = [
            f"🟡 <b>PILOT · 1. noha podaná ({_book_display(bookmaker)})</b>",
            f"<b>Zápas:</b> {sanitize_telegram_text(match, max_len=200)}",
            f"<b>Trh:</b> {sanitize_telegram_text(market, max_len=160)}",
            f"<b>Výber:</b> {sanitize_telegram_text(selection, max_len=160)}",
            f"<b>Kurz:</b> <b>{format_odds_display(odds)}</b> · <b>Vklad:</b> <code>{stake_txt}</code>{cap_note}",
            f"<b>Tiket ID ({_book_display(bookmaker)}):</b> <code>{sanitize_telegram_text(ticket_id, max_len=128)}</code>",
        ]
        lines.extend(
            self._override_warning_lines(
                unverified_pilot_override=unverified_pilot_override,
                diagnostic_identity_override=diagnostic_identity_override,
                unverified_override_reasons=unverified_override_reasons,
            )
        )
        lines.extend(self._footer(audit_attempt_id))
        return self._send("leg1_placed", _clip_message(lines))

    # -- Alert #2: Leg 2 placed / complete 2-leg arb -------------------------

    def notify_leg2_complete(
        self,
        match: str,
        leg1_ticket_id: str,
        leg2_ticket_id: str,
        guaranteed_net_profit_cents: int,
        daily_count: int,
        daily_limit: int = 3,
        *,
        leg1_stake_eur: int | None = None,
        leg2_stake_eur: int | None = None,
        leg1_stake_cents: int | None = None,
        leg2_stake_cents: int | None = None,
        leg1_odds: Decimal | str | int | None = None,
        leg2_odds: Decimal | str | int | None = None,
        market: str | None = None,
        roi_pct_str: str | None = None,
        unverified_pilot_override: bool = False,
        diagnostic_identity_override: bool = False,
        unverified_override_reasons: Any = None,
        audit_attempt_id: str | None = None,
    ) -> NotificationResult:
        """Alert #2 immediately after Leg 2 (NikeSK) placement completing the 2-leg arb."""
        if isinstance(guaranteed_net_profit_cents, bool) or not isinstance(guaranteed_net_profit_cents, int):
            raise TypeError("guaranteed_net_profit_cents must be a strict int")
        if isinstance(daily_count, bool) or not isinstance(daily_count, int):
            raise TypeError("daily_count must be a strict int")
        if isinstance(daily_limit, bool) or not isinstance(daily_limit, int) or daily_limit <= 0:
            raise TypeError("daily_limit must be a positive int")

        l1_stake_txt = (
            f" · {format_eur_exact(_resolve_cents(eur=leg1_stake_eur, cents=leg1_stake_cents, name='leg1_stake'))}"
            if (leg1_stake_eur is not None or leg1_stake_cents is not None)
            else ""
        )
        l2_stake_txt = (
            f" · {format_eur_exact(_resolve_cents(eur=leg2_stake_eur, cents=leg2_stake_cents, name='leg2_stake'))}"
            if (leg2_stake_eur is not None or leg2_stake_cents is not None)
            else ""
        )
        l1_odds_txt = f" @ {format_odds_display(leg1_odds)}" if leg1_odds is not None else ""
        l2_odds_txt = f" @ {format_odds_display(leg2_odds)}" if leg2_odds is not None else ""

        profit_txt = format_eur_exact(guaranteed_net_profit_cents, signed=True, compact_whole=False)
        roi_suffix = _format_roi_badge(roi_pct_str)

        lines: list[str] = [
            "✅ <b>PILOT · Arbitráž dokončená (2/2 nohy)</b>",
            f"<b>Zápas:</b> {sanitize_telegram_text(match, max_len=200)}",
        ]
        if market:
            lines.append(f"<b>Trh:</b> {sanitize_telegram_text(market, max_len=160)}")
        lines.extend([
            f"1. <b>Fortuna</b>: <code>{sanitize_telegram_text(leg1_ticket_id, max_len=128)}</code>{l1_stake_txt}{l1_odds_txt}",
            f"2. <b>Niké</b>: <code>{sanitize_telegram_text(leg2_ticket_id, max_len=128)}</code>{l2_stake_txt}{l2_odds_txt}",
            f"<b>Garantovaný čistý zisk:</b> <b>{profit_txt}</b>{roi_suffix}",
            f"<b>Denný limit pilota:</b> <b>{daily_count} / {daily_limit}</b>",
        ])
        lines.extend(
            self._override_warning_lines(
                unverified_pilot_override=unverified_pilot_override,
                diagnostic_identity_override=diagnostic_identity_override,
                unverified_override_reasons=unverified_override_reasons,
            )
        )
        lines.extend(self._footer(audit_attempt_id))
        return self._send("leg2_complete", _clip_message(lines))

    # -- Alert #3: Storno starting -------------------------------------------

    def notify_storno_starting(
        self,
        match: str,
        leg1_ticket_id: str,
        reason: str,
        *,
        bookmaker: str = "FortunaSK",
        audit_attempt_id: str | None = None,
    ) -> NotificationResult:
        """Instant alert when automatic online storno of Leg 1 Fortuna begins."""
        lines: list[str] = [
            "⏳ <b>Spúšťam online storno 1. nohy Fortuna...</b>",
            f"<b>Zápas:</b> {sanitize_telegram_text(match, max_len=200)}",
            f"<b>Tiket ID ({_book_display(bookmaker)}):</b> <code>{sanitize_telegram_text(leg1_ticket_id, max_len=128)}</code>",
            f"<b>Dôvod:</b> {sanitize_telegram_text(reason, max_len=240)}",
        ]
        lines.extend(self._footer(audit_attempt_id))
        return self._send("storno_starting", _clip_message(lines))

    # -- Alert #4: Storno confirmed ------------------------------------------

    def notify_storno_confirmed(
        self,
        match: str,
        leg1_ticket_id: str,
        refunded_eur: int | None = None,
        *,
        refunded_cents: int | None = None,
        cancellation_ref: str | None = None,
        ledger_refund_ref: str | None = None,
        audit_attempt_id: str | None = None,
    ) -> NotificationResult:
        """Instant alert when Leg 1 online storno dual-proof is CONFIRMED."""
        refund_line: str | None = None
        if refunded_eur is not None or refunded_cents is not None:
            cents = _resolve_cents(eur=refunded_eur, cents=refunded_cents, name="refunded")
            refund_line = f"<b>Vrátený vklad:</b> <code>{format_eur_exact(cents, signed=False, compact_whole=True)}</code>"
        lines: list[str] = [
            "✅ <b>Storno 1. nohy potvrdené</b>",
            f"<b>Zápas:</b> {sanitize_telegram_text(match, max_len=200)}",
            f"<b>Tiket ID (Fortuna):</b> <code>{sanitize_telegram_text(leg1_ticket_id, max_len=128)}</code>",
        ]
        if refund_line:
            lines.append(refund_line)
        if cancellation_ref:
            lines.append(f"<b>Doklad storna:</b> <code>{sanitize_telegram_text(cancellation_ref, max_len=128)}</code>")
        if ledger_refund_ref:
            lines.append(f"<b>Kredit účtu:</b> <code>{sanitize_telegram_text(ledger_refund_ref, max_len=128)}</code>")
        lines.extend(self._footer(audit_attempt_id))
        return self._send("storno_confirmed", _clip_message(lines))

    # -- Alert #5: Storno failed / UNCERTAIN urgent STOP ---------------------

    def notify_storno_failed(
        self,
        match: str,
        leg1_ticket_id: str,
        remaining_storno_minutes: float | Decimal | int | None,
        audit_attempt_id: str,
        reason: str,
        *,
        status: str = "FAILED",
        stake_eur: int | None = None,
        stake_cents: int | None = None,
    ) -> NotificationResult:
        """URGENT STOP alert when Leg 1 storno FAILS or is UNCERTAIN/UNVERIFIED."""
        rem_txt = _format_remaining_minutes(remaining_storno_minutes)
        status_clean = sanitize_telegram_text(status, max_len=40)
        lines: list[str] = [
            "🚨 <b>STOP — storno 1. nohy ZLYHALO, nutný okamžitý ručný zásah!</b>",
            f"<b>Stav storna:</b> <code>{status_clean}</code>",
            f"<b>Zápas:</b> {sanitize_telegram_text(match, max_len=200)}",
            f"<b>Tiket ID (Fortuna):</b> <code>{sanitize_telegram_text(leg1_ticket_id, max_len=128)}</code>",
            f"<b>Zostávajúce okno storna:</b> <b>{rem_txt}</b>",
        ]
        if stake_eur is not None or stake_cents is not None:
            cents = _resolve_cents(eur=stake_eur, cents=stake_cents, name="stake")
            lines.append(f"<b>Otvorené riziko (1. noha):</b> <code>{format_eur_exact(cents, signed=False, compact_whole=True)}</code>")
        lines.append(f"<b>Dôvod:</b> {sanitize_telegram_text(reason, max_len=240)}")
        lines.append("⛔ <b>Pilot bol automaticky zastavený (HALTED) — žiadne ďalšie automatické pokusy.</b>")
        lines.extend(self._footer(audit_attempt_id))
        return self._send("storno_failed", _clip_message(lines))

    # -- Alert #6: Anomaly / circuit-breaker STOP ----------------------------

    def notify_anomaly_stop(
        self,
        anomaly_kind: str,
        reason: str,
        *,
        bookmaker: str | None = None,
        ticket_id: str | None = None,
        secondary_bookmaker: str | None = None,
        secondary_ticket_id: str | None = None,
        match: str | None = None,
        audit_attempt_id: str | None = None,
        remaining_storno_minutes: float | Decimal | int | None = None,
    ) -> NotificationResult:
        """URGENT circuit-breaker STOP alert (logout, 2FA/CAPTCHA, UNCERTAIN submit, exception, emergency stop)."""
        unwrapped_kind = _unwrap_enum(anomaly_kind)
        code = str(unwrapped_kind or "UNHANDLED_EXCEPTION").strip().upper()
        label_sk = _ANOMALY_LABELS_SK.get(code, sanitize_telegram_text(unwrapped_kind, max_len=120))
        lines: list[str] = [
            "🚨 <b>STOP — Pilot okamžite zastavený (circuit-breaker)!</b>",
            f"<b>Anomália:</b> {label_sk} (<code>{sanitize_telegram_text(code, max_len=64)}</code>)",
        ]
        if bookmaker:
            if secondary_bookmaker:
                lines.append(f"<b>Stávkovky:</b> {_book_display(bookmaker)} × {_book_display(secondary_bookmaker)}")
            else:
                lines.append(f"<b>Stávkovka:</b> {_book_display(bookmaker)}")
        elif secondary_bookmaker:
            lines.append(f"<b>Stávkovka:</b> {_book_display(secondary_bookmaker)}")
        if match:
            lines.append(f"<b>Zápas:</b> {sanitize_telegram_text(match, max_len=200)}")
        if ticket_id:
            if bookmaker:
                lines.append(
                    f"<b>Tiket ID ({_book_display(bookmaker)}):</b> "
                    f"<code>{sanitize_telegram_text(ticket_id, max_len=128)}</code>"
                )
            else:
                lines.append(f"<b>Tiket ID:</b> <code>{sanitize_telegram_text(ticket_id, max_len=128)}</code>")
        if secondary_ticket_id:
            if secondary_bookmaker:
                lines.append(
                    f"<b>Tiket ID ({_book_display(secondary_bookmaker)}):</b> "
                    f"<code>{sanitize_telegram_text(secondary_ticket_id, max_len=128)}</code>"
                )
            else:
                lines.append(f"<b>2. Tiket ID:</b> <code>{sanitize_telegram_text(secondary_ticket_id, max_len=128)}</code>")
        elif secondary_bookmaker:
            lines.append(
                f"<b>Tiket ID ({_book_display(secondary_bookmaker)}):</b> neznáme — okamžite over ručne!"
            )
        if remaining_storno_minutes is not None:
            lines.append(f"<b>Zostávajúce okno storna:</b> <b>{_format_remaining_minutes(remaining_storno_minutes)}</b>")
        if code in ("LOGGED_OUT", "CHALLENGE_2FA_CAPTCHA", "ACCESS_DENIED_WAF"):
            reason = session_reason_code(reason)
        lines.append(f"<b>Detail:</b> {sanitize_telegram_text(reason, max_len=260)}")
        lines.append("⛔ <b>Žiadne automatické opakovanie. Pred opätovným spustením skontroluj účet a potvrď stav v BetTrackeri.</b>")
        lines.extend(self._footer(audit_attempt_id))
        return self._send("anomaly_stop", _clip_message(lines))

    # -- Alert #7: Session requires manual VNC login -------------------------

    def notify_session_vnc_required(
        self,
        bookmaker: str,
        reason: str,
        *,
        auto_relogin_attempted: bool = False,
        pilot_halted: bool = False,
        cooldown_minutes: int | None = None,
    ) -> NotificationResult:
        """Single Slovak alert when auto-relogin fails or 2FA/CAPTCHA/WAF requires manual VNC login."""
        bm_disp = _book_display(bookmaker)
        supplied = _unwrap_enum(reason)
        code = session_reason_code(supplied)
        code_low = code.removeprefix("relogin_not_submitted:").removeprefix("access_gate_blocked:")
        reason_label = _VNC_REQUIRED_REASONS_SK.get(code_low, "Relácia vyžaduje kontrolu")
        if code != supplied:
            reason_label += " [REDACTED]"
        blocked_check = not auto_relogin_attempted and code_low in (
            "cloudflare_waf", "waf_blocked", "access_denied_waf", "http_redirect_302", "captcha", "http_403_forbidden", "http_403")
        headline = "Kontrola relácie bola zastavená" if blocked_check else "Skontroluj účet cez VNC"
        lines: list[str] = [
            f"🔐 <b>PILOT · {headline} ({bm_disp})</b>",
            f"<b>Stávkovka:</b> {bm_disp}",
            f"<b>Dôvod:</b> {reason_label} (<code>{code}</code>)",
        ]
        if blocked_check:
            lines.append("Odhlásenie sa nepotvrdilo. Automatické prihlásenie sa neodoslalo.")
        if auto_relogin_attempted:
            lines.append("<b>Auto-relogin:</b> Prihlásenie sa nepotvrdilo. Ďalší pokus je zablokovaný do overenia účtu.")
            if cooldown_minutes is not None and cooldown_minutes > 0:
                lines.append(f"Minimálny odstup pokusov je {int(cooldown_minutes)} min. Jeho uplynutie blokovanie nezruší.")
        if pilot_halted:
            lines.append("⛔ <b>Živý pilot bol automaticky zastavený (HALTED) a odzbrojený.</b>")
        lines.append(
            f"👉 Otvor BetTracker → Automat → Relácie → {bm_disp} → <b>Prihlásiť</b>. "
            "Skontroluj účet cez VNC a klikni na <b>Hotovo / Skontrolovať</b>."
        )
        lines.extend(self._footer(None))
        return self._send("session_vnc_required", _clip_message(lines))
