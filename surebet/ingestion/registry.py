"""Zoznam adaptérov = balíky v surebet/bookmakers. Nová stávkovka sa neregistruje nikde inde:
balík má v `__init__.py` konštantu `INFO` (BookmakerInfo) a v `adapter.py` funkciu `build() -> Adapter`."""
from __future__ import annotations

import importlib
import pkgutil
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING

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


PACKAGE = "surebet.bookmakers"


@lru_cache(maxsize=1)
def infos() -> dict[str, BookmakerInfo]:
    pkg = importlib.import_module(PACKAGE)
    out = {}
    for mod in pkgutil.iter_modules(pkg.__path__):
        if mod.ispkg and not mod.name.startswith("_"):
            info = importlib.import_module(f"{PACKAGE}.{mod.name}").INFO
            if info.key != mod.name:
                raise RuntimeError(f"{PACKAGE}.{mod.name}: INFO.key musí byť {mod.name!r}, je {info.key!r}")
            out[mod.name] = info
    return out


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
    return {r for k in keys for r in _info(k).replaces}


def _info(key: str) -> BookmakerInfo:
    if key not in infos():
        raise SystemExit(f"BOOKMAKERS: neznámy adaptér {key!r} (dostupné: {', '.join(sorted(infos())) or 'žiadne'})")
    return infos()[key]


def build(key: str) -> Adapter:
    _info(key)
    return importlib.import_module(f"{PACKAGE}.{key}.adapter").build()


def test_modules() -> list[str]:
    """Testovacie moduly všetkých adaptérov (`tests.py`, `tests_*.py`, každý s `run()`); spúšťa ich surebet.tests."""
    out = []
    for key in sorted(infos()):
        pkg = importlib.import_module(f"{PACKAGE}.{key}")
        names = sorted(m.name for m in pkgutil.iter_modules(pkg.__path__) if m.name == "tests" or m.name.startswith("tests_"))
        out += [f"{PACKAGE}.{key}.{name}" for name in names]
    return out
