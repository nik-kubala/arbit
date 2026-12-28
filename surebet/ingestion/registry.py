"""Zoznam adaptérov = balíky v surebet/bookmakers. Nová stávkovka sa neregistruje nikde inde:
balík má v `__init__.py` konštantu `INFO` (BookmakerInfo) a v `adapter.py` funkciu `build() -> Adapter`."""
from __future__ import annotations

import importlib
import logging
import pkgutil
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from .adapter import Adapter


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionInfo:
    """Explicit proxy/session opt-in. SK membership alone grants no execution privileges."""
    order: int
    sk: bool = False
    adapter_approved: bool = False
    allow_explicit_direct: bool = False
    headed_linux: bool = False
    top_origin_hosts: tuple[str, ...] = ()
    label: str = ""
    short_name: str = ""
    aliases: tuple[str, ...] = ()
    chrome_aliases: tuple[str, ...] = ()
    legacy_aliases: tuple[str, ...] = ()
    ledger_v1_order: int | None = None
    login_url: str = ""
    probe_url: str = ""
    broker_url: str = ""
    warm_order: int | None = None
    warm_shell_url: str = ""
    leg2_only: bool = False
    account_access_stopped: bool = False
    # Deny-only: never extend the allowed top-level session origins with these.
    account_stop_domains: tuple[str, ...] = ()

    @property
    def execution_role(self) -> str:
        """Maximum role; verified cancellation and the execution policy can narrow it."""
        if not (self.sk and self.adapter_approved):
            return "FORBIDDEN"
        return "LEG2_ONLY" if self.leg2_only else "EITHER"


@dataclass(frozen=True, slots=True)
class BookmakerInfo:
    key: str                        # názov balíka v surebet/bookmakers a hodnota v BOOKMAKERS
    bookmaker: str                  # identita v scanneri (Quote.bookmaker), napr. FortunaSK
    family: str                     # rovnaká rodina = tá istá stávkovka, arbitráž ich nikdy nedá proti sebe
    site: str
    prematch: bool = True
    live: bool = True
    replaces: tuple[str, ...] = ()  # staršie zdroje tej istej identity, ktoré adaptér nahrádza
                                    # ("provider:fortuna", "ext:fortuna", "pulsescore:fortuna-sk")
    session: SessionInfo | None = None
    collector_mode: Literal["native", "cdp"] = "cdp"


PACKAGE = "surebet.bookmakers"
log = logging.getLogger(__name__)


class AdapterUnavailable(RuntimeError):
    """Redacted, per-package configuration/import failure; never a request to retry."""


def _identity(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _identities(key: str, info: BookmakerInfo):
    """Validate metadata before it can enter any global session/alias projection."""
    if (not isinstance(info, BookmakerInfo) or info.key != key
            or not all(_identity(s) for s in (key, info.bookmaker, info.family))
            or not isinstance(info.site, str) or info.collector_mode not in ("native", "cdp")
            or type(info.prematch) is not bool or type(info.live) is not bool
            or not isinstance(info.replaces, tuple) or not all(map(_identity, info.replaces))):
        raise ValueError("INFO")
    yield "bookmaker", info.bookmaker.casefold()
    session = info.session
    if session is None:
        return
    names = (key.casefold(), info.bookmaker.casefold())
    if (not isinstance(session, SessionInfo) or type(session.order) is not int
            or any(type(v) is not bool for v in (session.sk, session.adapter_approved, session.leg2_only,
                                                 session.allow_explicit_direct, session.headed_linux,
                                                 session.account_access_stopped))
            or not all(isinstance(s, str) for s in (session.label, session.short_name, session.login_url,
                                                     session.probe_url, session.broker_url, session.warm_shell_url))
            or not all(isinstance(seq, tuple) and all(map(_identity, seq))
                       for seq in (session.aliases, session.chrome_aliases, session.legacy_aliases,
                                   session.top_origin_hosts, session.account_stop_domains))
            or ("stake" in names and (session.sk or session.adapter_approved or session.allow_explicit_direct))
            or ("synottip" in names and session.execution_role == "EITHER")):
        raise ValueError("session")
    hosts = {host.casefold() for host in session.top_origin_hosts}
    if len(hosts) != len(session.top_origin_hosts):
        raise ValueError("top_origin_hosts")
    for host in hosts:
        yield "top_origin_hosts", host
    for field in ("order", "ledger_v1_order", "warm_order"):
        order = getattr(session, field)
        if order is not None:
            if type(order) is not int:
                raise ValueError(field)
            yield field, order
    for scope, extra in (("chrome", session.chrome_aliases), ("legacy", session.legacy_aliases)):
        for alias in (key, info.bookmaker, *session.aliases, *extra):
            yield scope, alias.casefold()


@lru_cache(maxsize=2)
def _discover(package: str):
    pkg = importlib.import_module(package)
    out, errors = {}, {}
    owners = defaultdict(set)
    for mod in pkgutil.iter_modules(pkg.__path__):
        if mod.ispkg and not mod.name.startswith("_"):
            try:
                info = importlib.import_module(f"{package}.{mod.name}").INFO
                identities = tuple(_identities(mod.name, info))
            except (Exception, SystemExit) as exc:
                errors[mod.name] = type(exc).__name__
                continue
            for identity in identities:
                owners[identity].add(mod.name)
            out[mod.name] = info
    # Never choose a winner by import order for an ambiguous identity or route.
    for (field, _), keys in owners.items():
        if len(keys) > 1:
            for key in keys:
                errors[key] = f"duplicate_{field}"
                out.pop(key, None)
    for key, reason in errors.items():
        log.error("%s: INFO unavailable (%s)", key, reason)
    return out, errors


def infos() -> dict[str, BookmakerInfo]:
    return _discover(PACKAGE)[0]


def discovery_errors() -> dict[str, str]:
    return dict(_discover(PACKAGE)[1])


def collector_mode(key: str) -> str:
    """Default for C7. A budget may predate its package; this grants no enablement."""
    info = infos().get(key)
    return info.collector_mode if info else "cdp"


def sessions() -> tuple[BookmakerInfo, ...]:
    """Stable order independent of package discovery. Never load adapter implementations."""
    rows = sorted((i for i in infos().values() if i.session), key=lambda i: i.session.order)
    if len({i.bookmaker for i in rows}) != len(rows) or len({i.session.order for i in rows}) != len(rows):
        raise ValueError("Duplicate session identity or order")
    return tuple(rows)


def session_aliases(*, chrome: bool = False) -> dict[str, str]:
    aliases = {}
    for info in sessions():
        session = info.session
        extra = session.chrome_aliases if chrome else session.legacy_aliases
        for alias in (info.key, info.bookmaker.lower(), *session.aliases, *extra):
            if aliases.setdefault(alias, info.bookmaker) != info.bookmaker:
                raise ValueError("Ambiguous session alias")
    return aliases


def families() -> dict[str, str]:
    """Quote.bookmaker -> rodina (pre arbitrage.BOOK_FAMILY)."""
    return {i.bookmaker: i.family for i in infos().values()}


def replaced(keys) -> set[str]:
    """Staršie zdroje, ktoré zapnuté adaptéry nahrádzajú (main.build_providers ich preskočí)."""
    out = set()
    for key in keys:
        info = infos().get(key)
        if info is not None:
            out.update(info.replaces)
        else:
            # Missing INFO must not turn a configured source back on via legacy naming conventions.
            log.error("%s: missing INFO, suppressing legacy providers", key)
            out.update((f"ext:{key}", f"provider:{key}", f"provider:{key}-sk-live",
                        f"pulsescore:{key}", f"pulsescore:{key}-sk"))
    return out


def _adapter_module(key: str):
    if key not in infos():
        raise AdapterUnavailable(f"{key}: missing INFO")
    try:
        module = importlib.import_module(f"{PACKAGE}.{key}.adapter")
        if not callable(module.build):
            raise TypeError
        return module
    except (Exception, SystemExit) as exc:
        raise AdapterUnavailable(f"{key}: adapter.build unavailable ({type(exc).__name__})") from None


def factory(key: str):
    return _adapter_module(key).build


def build_remote(key: str, url: str, token: str) -> Adapter:
    """Optional reader specialization; never call the package's producer factory."""
    from .wire import RemoteAdapter
    module = _adapter_module(key)
    try:
        reader = getattr(module, "REMOTE_ADAPTER", RemoteAdapter)
        if not issubclass(reader, RemoteAdapter) or reader.__init__ is not RemoteAdapter.__init__:
            raise TypeError
        return reader(infos()[key], url, token)
    except (Exception, SystemExit) as exc:
        raise AdapterUnavailable(f"{key}: invalid remote adapter ({type(exc).__name__})") from None


def build(key: str) -> Adapter:
    from .adapter import Adapter
    fn = factory(key)
    expected = infos()[key]
    try:
        adapter = fn()
        actual = adapter.info
        if (not isinstance(adapter, Adapter) or not isinstance(actual, BookmakerInfo)
                or (actual.key, actual.bookmaker, actual.family) != (key, expected.bookmaker, expected.family)
                or type(actual.live) is not bool or type(actual.prematch) is not bool
                or (actual.live and not expected.live) or (actual.prematch and not expected.prematch)
                or not callable(adapter.collect) or not callable(adapter.resync)
                or type(adapter).collect is Adapter.collect or type(adapter).resync is Adapter.resync):
            raise ValueError
        return adapter
    except (Exception, SystemExit) as exc:
        raise AdapterUnavailable(f"{key}: invalid adapter ({type(exc).__name__})") from None


def test_modules() -> list[str]:
    """Testovacie moduly všetkých adaptérov (`tests.py`, `tests_*.py`, každý s `run()`); spúšťa ich surebet.tests."""
    out = []
    for key in sorted(infos()):
        pkg = importlib.import_module(f"{PACKAGE}.{key}")
        names = sorted(m.name for m in pkgutil.iter_modules(pkg.__path__) if m.name == "tests" or m.name.startswith("tests_"))
        out += [f"{PACKAGE}.{key}.{name}" for name in names]
    return out
