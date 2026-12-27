"""Strict, read-only session cash evidence shared by Phase B scripts and adapters."""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from typing import Any


# Account widgets can include points, a name or a promotion. Require a field
# boundary before the cash label so a qualifier cannot be mistaken for a name.
_LABEL = r"(?:Zostatok|Dostupný zostatok|Available balance|Balance)"
_PREFIX = re.compile(
    rf"(?:(?P<name>[A-Za-z]{{4,32}}) · )?(?i:{_LABEL}): *|"
    r"(?i:Účet · |Môj účet: )|[0-9]+ b\. "
)
_NONCASH = re.compile(
    r"bonus|free[ _-]?(?:bet|spin)|promo|cashback|reward|points|body|bodov|kredit|credit|"
    r"voucher|locked|pending|reserved|crypto|bitcoin|dollar|dolar|usdt|usdc|"
    r"demo|virtual|practice|non[ _-]?cash|token|loyalty|spins|previous|expired|gift|frozen",
    re.IGNORECASE,
)
# Never collapse separate DOM lines or columns into one thousands group.
_AMBIGUOUS_GAP = re.compile(r"[0-9](?![ \u00a0\u202f][0-9])\s+[0-9]")
# A single separator followed by three digits could also be excess precision.
# Punctuation grouping therefore needs a distinct decimal separator.
_AMOUNT = re.compile(
    r"(?P<prefix>€|EUR)? *"
    r"(?P<whole>0|[1-9][0-9]*|[1-9][0-9]{0,2}(?: [0-9]{3})+|"
    r"[1-9][0-9]{0,2}(?:\.[0-9]{3})+(?=,)|[1-9][0-9]{0,2}(?:,[0-9]{3})+(?=\.))"
    r"(?:[.,](?P<frac>[0-9]{1,2}))? *(?(prefix)|(?:€|EUR))",
    re.IGNORECASE,
)


def parse_session_eur(text: str) -> int | None:
    """Prove one explicit nonnegative EUR amount; never search for a usable substring."""
    if not isinstance(text, str) or len(text) > 160 or _AMBIGUOUS_GAP.search(text):
        return None
    clean = " ".join(text.split())
    prefix = _PREFIX.match(clean)
    if prefix:
        name = prefix["name"]
        if name and (name.isupper() or _NONCASH.search(name) or name.lower() in {"deposit", "vklad", "free"}):
            return None
        clean = clean[prefix.end():]
    match = _AMOUNT.fullmatch(clean)
    if not match:
        return None
    whole = re.sub(r"[ .,]", "", match["whole"])
    cents = int(whole) * 100 + int((match["frac"] or "").ljust(2, "0"))
    return cents if cents < 2**53 else None  # BetTracker exact-integer bound


def balance_fields(cents: int | None, unit: str) -> tuple[int | None, str | None, str | None]:
    if cents is None:
        return None, None, None
    amount = f"{cents // 100}.{cents % 100:02d}"
    return cents, amount, f"{amount} {unit}"


BALANCE_ATTRIBUTES = ("data-currency", "data-currency-code", "aria-label", "title", "aria-hidden", "class",
                      "data-balance-type", "data-test-role", "data-testid", "data-atid", "data-test")
_Balance = tuple[int | None, str | None, str | None]
_EMPTY = (None, None, None)


def resolve_session_balance(rows: Iterable) -> _Balance:
    """Selectors can overlap. Require one visible node per hit and agreement across hits."""
    found = _EMPTY
    seen = set()
    for row in rows:
        if not isinstance(row, (tuple, list)) or len(row) != 3:
            return _EMPTY
        selector, text, attrs = row
        if not isinstance(selector, str) or not isinstance(attrs, dict):
            return _EMPTY
        cents = parse_session_eur(text)
        if cents is None or selector in seen or (seen and cents != found[0]):
            return _EMPTY
        seen.add(selector)
        for key, value in attrs.items():
            if value is None:
                continue
            if not isinstance(value, str):
                return _EMPTY
            if key in ("data-currency", "data-currency-code"):
                if value.strip().upper() not in ("EUR", "€"):
                    return _EMPTY
            elif key == "data-balance-type":
                if value.strip().lower() not in ("cash", "money", "real", "available"):
                    return _EMPTY
            elif key == "aria-hidden" and value.lower() != "false":
                return _EMPTY
            elif key in ("aria-label", "title") and value.strip():
                if not re.fullmatch(_LABEL + ":?", value.strip(), re.I) and parse_session_eur(value) != cents:
                    return _EMPTY
            elif _NONCASH.search(value):
                return _EMPTY
        if found[0] is None:
            # Do not carry account names or points into the adapter result.
            clean = " ".join(text.split())
            prefix = _PREFIX.match(clean)
            found = cents, clean[prefix.end():] if prefix else clean, selector
    return found


def read_session_balance(query_all: Callable[[str], Iterable[Any]], selectors: Sequence[str]) -> _Balance:
    """Keep the independent login proof on incomplete reads. Never skip to another price."""
    def rows():
        for selector in selectors:
            for node in query_all(selector):
                visible = node.is_visible()
                if visible is False:
                    hidden = getattr(node, "is_proven_hidden", None)
                    if hidden is None or hidden() is True:
                        continue
                if visible is not True:
                    raise ValueError("unconfirmed visibility")
                getter = getattr(node, "get_attribute", None)
                attrs = {key: getter(key) for key in BALANCE_ATTRIBUTES} if getter else {}
                yield selector, node.inner_text(), attrs

    try:
        return resolve_session_balance(rows())
    except Exception:
        # A detached element / incomplete optional selector invalidates the entire read.
        return _EMPTY
