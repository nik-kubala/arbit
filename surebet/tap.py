"""Záznam surových dát PulseScore na backtest (bez vplyvu na sken).

Súbor tap/<kniha>/<YYYYmmdd-HHMMSS>.json.gz = jedno kolo sťahovania: {"book", "name", "at", "full", "pages":
[[šport, strana, odpoveď API], …]}. Prehráva ho `surebet.replay` kódom z ľubovoľnej vetvy.
"""
from __future__ import annotations

import gzip
import io
import json
import logging
import time
import zipfile
from pathlib import Path

from . import config

log = logging.getLogger(__name__)
ROOT = Path("tap")
_LAST: dict[str, float] = {}


def due(book: str, now: float | None = None) -> bool:
    if book not in config.TAP_BOOKS:
        return False
    now = now or time.time()
    return now - _LAST.get(book, 0) >= config.TAP_EVERY_SEC


def save(book: str, name: str, at: float, pages: list, full: bool, complete: bool = False) -> Path | None:
    _LAST[book] = at
    d = ROOT / book
    try:
        d.mkdir(parents=True, exist_ok=True)
        path = d / (time.strftime("%Y%m%d-%H%M%S", time.gmtime(at)) + ".json.gz")
        tmp = path.with_suffix(".tmp")          # najprv dočasný súbor, potom premenovať – reštart uprostred
        with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=6) as fh:   # zápisu nenechá poškodený .json.gz
            json.dump({"book": book, "name": name, "at": at, "full": full, "complete": complete, "pages": pages}, fh, separators=(",", ":"))
        tmp.replace(path)
        prune(d, at)
        return path
    except OSError:
        log.exception("Záznam dát %s zlyhal", book)
        return None


def prune(d: Path, now: float) -> None:
    for f in list(d.glob("*.json.gz")) + list(d.glob("*.tmp")):
        try:
            if now - f.stat().st_mtime > config.TAP_KEEP_HOURS * 3600:
                f.unlink()
        except OSError:
            pass


def listing() -> dict:
    out = {}
    for d in sorted(p for p in ROOT.glob("*") if p.is_dir()):
        files = sorted(d.glob("*.json.gz"))
        out[d.name] = {"files": len(files), "mb": round(sum(f.stat().st_size for f in files) / 1e6, 1),
                       "od": files[0].name[:15] if files else None, "do": files[-1].name[:15] if files else None}
    return out


def zip_bytes(hours: float = 24, books: list[str] | None = None) -> bytes:
    """Zip posledných X hodín (súbory sú už gzip – ukladajú sa bez ďalšej kompresie)."""
    now, buf = time.time(), io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for f in sorted(ROOT.glob("*/*.json.gz")):
            if books and f.parent.name not in books:
                continue
            if now - f.stat().st_mtime <= hours * 3600:
                z.write(f, f"{f.parent.name}/{f.name}")
    return buf.getvalue()
