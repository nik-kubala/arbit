"""Jeden aktívny producent na stávkovku a režim zberu (prematch/live) na tomto stroji.

Zámok je `flock` na súbore `<adresár>/<stávkovka>-<režim>.lock`: drží ho proces, ktorý dávky vyrába
(`ingestion serve`, CDP brána, receiver rozšírenia, scanner s adaptérom v procese). Jadro ho uvoľní aj pri
páde procesu, takže reštart cez systemd nič neblokuje. Druhý producent tej istej dvojice skončí hneď pri
štarte – dve epochy toho istého zdroja by sa inak striedali a čitateľ by videl len medzery.

Producentov na rôznych strojoch zámok nevidí; tam platí kontrola `duplicate_producer` v `wire.RemoteAdapter`.
"""
from __future__ import annotations

import fcntl
import os
import re
from pathlib import Path

MODES = ("prematch", "live")
_HELD: dict[Path, int] = {}


def _path(lock_dir: str, bookmaker: str, mode: str) -> Path:
    if mode not in MODES:
        raise ValueError(f"neznámy režim zberu {mode!r}")
    return Path(lock_dir) / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', bookmaker)}-{mode}.lock"


def hold(bookmaker: str, mode: str, lock_dir: str | None = None) -> Path | None:
    """Zamkne (stávkovka, režim) do konca procesu. `lock_dir` None = config.INGEST_LOCK_DIR; prázdne = bez zámku.
    Obsadený zámok = SystemExit s PID držiteľa (kód 1; nekonečné reštarty systemd zastaví StartLimitBurst jednotky)."""
    if lock_dir is None:
        from .. import config
        lock_dir = config.INGEST_LOCK_DIR
    if not lock_dir:
        return None
    path = _path(lock_dir, bookmaker, mode)
    if path in _HELD:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o640)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        owner = os.read(fd, 64).decode(errors="replace").strip() or "?"
        os.close(fd)
        raise SystemExit(f"{bookmaker} {mode}: producent už beží (PID {owner}, zámok {path}) – "
                         "druhý by vyrábal duplicitný zdroj") from None
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode())
    _HELD[path] = fd                # deskriptor ostáva otvorený = zámok platí do konca procesu
    return path


def release_all() -> None:
    """Len pre testy: uvoľní zámky tohto procesu."""
    for fd in _HELD.values():
        os.close(fd)
    _HELD.clear()
