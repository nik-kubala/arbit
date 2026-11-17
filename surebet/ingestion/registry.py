"""Zoznam adaptérov = balíky v surebet/bookmakers. Nová stávkovka sa neregistruje nikde inde:
balík má v `__init__.py` konštantu `INFO` (BookmakerInfo) a v `adapter.py` funkciu `build() -> Adapter`."""
from __future__ import annotations

import importlib
import pkgutil
from functools import lru_cache

from .adapter import Adapter, BookmakerInfo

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
