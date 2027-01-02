"""Strict, read-only session cash evidence shared by Phase B scripts and adapters."""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any


# A free-form qualifier is never an ownership proof, even before a cash label.
_LABEL = r"(?:Zostatok|Dostupný zostatok|Available balance|Balance)"
_PREFIX = re.compile(
    rf"(?i:{_LABEL}): *|"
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
    if any(ch.isspace() and ch not in " \u00a0\u202f" for ch in text):
        return None
    clean = " ".join(text.split())
    prefix = _PREFIX.match(clean)
    if prefix:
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


BALANCE_ATTRIBUTES = ("data-currency", "data-currency-code", "data-unit", "data-balance-unit",
                      "aria-label", "title", "aria-hidden", "class", "data-logged-in",
                      "data-balance-type", "data-test-role", "data-testid", "data-atid", "data-test")
# The DOM contract supplies neither account binding nor a trusted per-field clock.
# Check presence only; never include values in a snapshot.
UNBOUND_ATTRIBUTES = ("data-account-id", "data-account-key", "data-owner", "data-user-id", "data-bookmaker",
                      "data-observed-at", "data-checked-at", "data-as-of", "data-timestamp", "data-demo")
MAX_SESSION_NODES = 32
_MONEY = ("#user-box .money", "#user-box-view .money", "button#my-account-button .money")
_DEPOSIT = '[data-atid="infobox-deposit"]'
_VALUE = '[data-atid="infobox-deposit-value"]'
_NIKE_HEADER = 'header[data-atid="header-container"]'
_WRAPPERS = {
    "#user-box-view": _MONEY,
    "#user-box .money-container": _MONEY,
    "#my-account-app": ('[data-test="header-balance"]', '[data-test="user-balance"]'),
    _DEPOSIT: (_VALUE, f"{_NIKE_HEADER} {_VALUE}"),
    f"{_NIKE_HEADER} {_DEPOSIT}": (_VALUE, f"{_NIKE_HEADER} {_VALUE}"),
}
_ROOTS = ("header", "div#user-box", "div#user-box-view", "div#my-account-app", _NIKE_HEADER)
_DENIED = '[data-logged-in="false" i]'
SESSION_DENIAL_SELECTORS = (_DENIED, *_ROOTS)
_Balance = tuple[int | None, str | None, str | None]
_EMPTY = (None, None, None)


def display_balance(raw: Mapping[str, Any], unit: str) -> _Balance:
    """Reconcile legacy display aliases. Formatting alone conveys no account authority."""
    claims = set()
    display = None
    for source in (raw, *(raw.get(k, {}) for k in ("metadata", "session", "account"))):
        if not isinstance(source, Mapping):
            return _EMPTY
        if any(source.get(k, "EUR") != "EUR" for k in ("currency", "unit", "balance_currency", "balance_unit")):
            return _EMPTY
        if source is not raw and any(k in source for k in (
                "bookmaker", "account_id", "checked_at", "observed_at", "last_checked_at", "metadata", "session", "account")):
            return _EMPTY
        for key in ("balance_minor", "balance_cents"):
            val = source.get(key)
            if val is not None:
                if type(val) is not int or not 0 <= val <= 10**12:
                    return _EMPTY
                claims.add(val)
        eur = source.get("balance_eur")
        if eur is not None:
            if type(eur) is int and 0 <= eur <= 10**10:
                eur = str(eur)
            # The legacy helper's decimal wire format is narrower than DOM text.
            if not isinstance(eur, str) or not re.fullmatch(r"[0-9]{1,11}(?:\.[0-9]{1,2})?", eur):
                return _EMPTY
            whole, _, frac = eur.partition(".")
            claims.add(int(whole) * 100 + int(frac.ljust(2, "0")))
        label = source.get("balance_display")
        if label is not None:
            amount = parse_session_eur(label)
            if amount is None or (display is not None and display != amount):
                return _EMPTY
            display = amount
    if len(claims) != 1:
        return _EMPTY
    amount = claims.pop()
    if amount > 10**12 or (display is not None and amount != display):
        return _EMPTY
    return balance_fields(amount, unit)


def _consistent(evidence: list, cents: int) -> bool:
    for attrs in evidence:
        if not isinstance(attrs, dict):
            return False
        for key, value in attrs.items():
            if value is None:
                continue
            if not isinstance(value, str) or key not in BALANCE_ATTRIBUTES:
                return False
            if key in ("data-currency", "data-currency-code", "data-unit", "data-balance-unit"):
                if value.upper() not in ("EUR", "€"):
                    return False
            elif key == "data-balance-type":
                if value.lower() not in ("cash", "money", "real", "available"):
                    return False
            elif key == "aria-hidden" and value.lower() != "false":
                return False
            elif key == "data-logged-in" and value.lower() != "true":
                return False
            elif key in ("aria-label", "title") and value.strip():
                if not re.fullmatch(_LABEL + ":?", value, re.I) and parse_session_eur(value) != cents:
                    return False
            elif _NONCASH.search(value):
                return False
    return True


def resolve_session_balance(rows: Iterable) -> _Balance:
    """IDs belong to one observation. Only proven structural mirrors may differ in ID."""
    seen = set()
    fields = []
    for row in rows:
        if not isinstance(row, (tuple, list)) or len(row) != 5 or len(fields) >= MAX_SESSION_NODES:
            return _EMPTY
        sel, text, evidence, node_id, children = row
        if (not isinstance(sel, str) or sel in seen or type(node_id) is not int
                or not isinstance(children, list) or not isinstance(evidence, list) or not evidence):
            return _EMPTY
        seen.add(sel)
        cents = parse_session_eur(text)
        if cents is None or not _consistent(evidence, cents):
            return _EMPTY
        fields.append((sel, text, cents, node_id, children))
    for sel, text, cents, node_id, _ in fields:
        if all(amount == cents and (other == node_id or
               (sel in _WRAPPERS.get(parent, ()) and node_id in children))
               for parent, _, amount, other, children in fields):
            clean = " ".join(text.split())
            prefix = _PREFIX.match(clean)
            return cents, clean[prefix.end():] if prefix else clean, sel
    return _EMPTY


def cdp_session_attributes(values: list) -> dict:
    """Project a single DOM.getAttributes result; discard unrelated and unbound values."""
    if not isinstance(values, list) or len(values) % 2:
        raise ValueError("unreadable session attributes")
    result = {}
    for i in range(0, len(values), 2):
        key = values[i].lower()
        if key in UNBOUND_ATTRIBUTES or key in result:
            raise ValueError("unbound session claim")
        if key in BALANCE_ATTRIBUTES:
            result[key] = values[i + 1]
    return result


def _attributes(node: Any) -> dict:
    collect = getattr(node, "session_attributes", None)
    if collect:
        return collect()
    getter = node.get_attribute
    if any(getter(key) is not None for key in UNBOUND_ATTRIBUTES):
        raise ValueError("unbound session claim")
    return {key: value for key in BALANCE_ATTRIBUTES if (value := getter(key)) is not None}


def _identity(node: Any):
    identity = getattr(node, "session_identity", None)
    return identity() if identity else id(node)


def _session_query(query_all):
    # CDP session lookups must distinguish a failed read from a successful empty result.
    return getattr(getattr(query_all, "__self__", None), "session_nodes", query_all)


def _visible(nodes: Iterable[Any]):
    for index, node in enumerate(nodes):
        if index >= MAX_SESSION_NODES:
            raise ValueError("too many session nodes")
        visible = node.is_visible()
        if visible is False:
            hidden = getattr(node, "is_proven_hidden", None)
            if hidden is None or hidden() is True:
                continue
        if visible is not True:
            raise ValueError("unconfirmed visibility")
        yield node


def session_denied(query_all: Callable[[str], Iterable[Any]], *, bookmaker: str = "") -> bool:
    """Contradictory header evidence cannot prove login or justify automatic relogin."""
    try:
        query_all = _session_query(query_all)
        for sel in SESSION_DENIAL_SELECTORS:
            # Fortuna sports sections also use <header>. Only a login flag
            # can deny access here; cash still checks every ancestor in _ROOTS.
            if bookmaker == "FortunaSK" and sel == "header":
                sel = "header[data-logged-in]"
            for index, node in enumerate(query_all(sel)):
                if index >= MAX_SESSION_NODES:
                    return True
                flag = node.get_attribute("data-logged-in")
                if sel == _DENIED or (isinstance(flag, str) and flag.strip().lower() == "false"):
                    if any(_visible((node,))):
                        return True
    except Exception:
        return True
    return False


def _wrapper_text(node: Any, sel: str, text: str) -> str:
    # Strip only a *separate* verified sibling. The whole remainder must still parse.
    if sel == "#user-box-view":
        names = list(_visible(_session_query(node.query_all)("#user-box .username")))
        if len(names) == 1:
            name = names[0].inner_text()
            if re.fullmatch(r"[A-Za-z_]{1,48}", name):
                return text.removeprefix(name).lstrip(" \r\n")
    if sel == "#my-account-app":
        links = list(_visible(_session_query(node.query_all)('a[href="/my-account/deposit"]')))
        if len(links) == 1 and links[0].inner_text() == "Vklad":
            return text.removesuffix("Vklad").rstrip(" \r\n")
    return text


def read_session_balance(query_all: Callable[[str], Iterable[Any]], selectors: Sequence[str],
                         *, scope: Any = None) -> _Balance:
    """Incomplete evidence invalidates cash, leaving login independent."""
    try:
        query_all = _session_query(query_all)
        hits = {}
        identities = {}
        for sel in selectors:
            for node in _visible(query_all(sel)):
                if sel in hits or len(hits) >= MAX_SESSION_NODES:
                    return _EMPTY
                key = _identity(node)
                hits[sel] = (node, identities.setdefault(key, len(identities)))
        if not hits:
            return _EMPTY

        # Also inspect unmatched ancestors. Narrow the set before reading attributes.
        markers = ",".join(f"[{key}]" for key in (*BALANCE_ATTRIBUTES, *UNBOUND_ATTRIBUTES))
        ancestors = f":is({markers}):has(:is({','.join(hits)}))"
        parents = {}
        for sel in (*_ROOTS, ancestors):
            for parent in _visible(query_all(sel)):
                parents[_identity(parent)] = parent
        context = [_attributes(scope)] if scope is not None else []
        rows = []
        for sel, (node, index) in hits.items():
            evidence = [*context, _attributes(node)]
            for parent in parents.values():
                query = _session_query(getattr(parent, "query_all", None))
                if query and any(_identity(child) == _identity(node) for child in _visible(query(sel))):
                    evidence.append(_attributes(parent))
            children = []
            if sel in _WRAPPERS:
                for child_sel in _WRAPPERS[sel]:
                    if child_sel in hits:
                        for child in _visible(_session_query(node.query_all)(child_sel)):
                            if _identity(child) == _identity(hits[child_sel][0]):
                                children.append(hits[child_sel][1])
            text = node.inner_text()
            if children:
                text = _wrapper_text(node, sel, text)
            if identities.get(_identity(node)) != index:
                return _EMPTY
            rows.append((sel, text, evidence, index, children))
        return resolve_session_balance(rows)
    except Exception:
        # A detached element / incomplete optional selector invalidates the entire read.
        return _EMPTY
