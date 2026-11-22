"""Oprávnení producenti (scraper servery) pre príjem dávok dashboardu: `dashboard_producers.json`.

  {"version": 1,
   "producers": {"srv-a": {"token_sha256": "…", "bookmakers": ["FortunaSK"], "priority": 0, "created": 1.7e9}},
   "families": {"NovaBet": "NovaBet"}}

Token sa ukladá len ako SHA-256 (porovnanie konštantným časom), súbor má práva 0600 a zapisuje sa atómovo.
`bookmakers` = povolené stávkovky (["*"] = ľubovoľná); `priority` rozhoduje len pri rovnako čerstvých
kópiách trhu. `families` = autoritatívne rodiny stávkoviek, ktoré register nepozná (spravuje ich prevádzkovateľ
dashboardu, nie producent). Súbor sa pri zmene načíta znova bez reštartu.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import tempfile
import threading
import time

log = logging.getLogger("surebet.inspector")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,47}$")
BOOKMAKER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
VERSION = 1


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _validate(data) -> dict:
    if not isinstance(data, dict) or data.get("version") != VERSION:
        raise ValueError(f"očakávaná verzia {VERSION}")
    producers, families = data.get("producers", {}), data.get("families", {})
    if not isinstance(producers, dict) or not isinstance(families, dict):
        raise ValueError("producers a families musia byť objekty")
    for name, p in producers.items():
        if not NAME_RE.match(name) or not isinstance(p, dict):
            raise ValueError(f"neplatný producent {name!r}")
        if not re.fullmatch(r"[0-9a-f]{64}", str(p.get("token_sha256", ""))):
            raise ValueError(f"{name}: token_sha256 musí byť SHA-256 hex")
        bks = p.get("bookmakers")
        if not isinstance(bks, list) or not all(b == "*" or (isinstance(b, str) and BOOKMAKER_RE.match(b))
                                                for b in bks):
            raise ValueError(f"{name}: bookmakers musí byť zoznam mien stávkoviek alebo [\"*\"]")
        if not isinstance(p.get("priority", 0), int) or isinstance(p.get("priority", 0), bool):
            raise ValueError(f"{name}: priority musí byť celé číslo")
    for bk, fam in families.items():
        if not BOOKMAKER_RE.match(bk) or not isinstance(fam, str) or not BOOKMAKER_RE.match(fam):
            raise ValueError(f"neplatná rodina {bk!r}: {fam!r}")
    return {"version": VERSION, "producers": producers, "families": families}


class ProducersFile:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._mtime: float | None = None
        self._data = {"version": VERSION, "producers": {}, "families": {}}
        self.error: str | None = None

    def _load(self) -> dict:
        """Aktuálny obsah; pri chybe súboru ostáva posledný platný stav (a chyba je v `error`)."""
        with self._lock:
            try:
                mtime = os.stat(self.path).st_mtime_ns
            except FileNotFoundError:
                self._mtime, self._data, self.error = None, {"version": VERSION, "producers": {}, "families": {}}, None
                return self._data
            if mtime != self._mtime:
                try:
                    with open(self.path, encoding="utf-8") as f:
                        self._data, self.error = _validate(json.load(f)), None
                except (OSError, ValueError) as e:
                    self.error = f"{type(e).__name__}: {e}"
                    log.error("%s: %s – platí posledný načítaný stav", self.path, self.error)
                self._mtime = mtime
            return self._data

    def producers(self) -> dict[str, dict]:
        return self._load()["producers"]

    def families(self) -> dict[str, str]:
        return self._load()["families"]

    def auth(self, token: str) -> str | None:
        """Meno producenta pre token (porovnanie digestov konštantným časom, bez skratky pri zhode)."""
        if not token:
            return None
        want, hit = _digest(token), None
        for name, p in self.producers().items():
            if hmac.compare_digest(want, p["token_sha256"]):
                hit = name
        return hit

    def allowed(self, producer: str, bookmaker: str) -> bool:
        p = self.producers().get(producer)
        return p is not None and ("*" in p["bookmakers"] or bookmaker in p["bookmakers"])

    def priority(self, producer: str) -> int:
        p = self.producers().get(producer)
        return int(p.get("priority", 0)) if p else 0

    # ------------------------------------------------------------------ správa (CLI)

    def _save(self, data: dict) -> None:
        data = _validate(data)
        folder = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".producers-", dir=folder)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, sort_keys=True)
                f.write("\n")
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise
        with self._lock:
            self._mtime = None

    def _current(self) -> dict:
        data = self._load()
        if self.error:
            raise SystemExit(f"{self.path}: {self.error} – oprav súbor ručne, správa ho neprepíše")
        return json.loads(json.dumps(data))

    def add(self, name: str, bookmakers: list[str], priority: int = 0) -> str:
        data = self._current()
        if name in data["producers"]:
            raise SystemExit(f"producent {name} už existuje (rotate = nový token)")
        token = secrets.token_urlsafe(32)
        data["producers"][name] = {"token_sha256": _digest(token), "bookmakers": list(bookmakers),
                                   "priority": priority, "created": round(time.time())}
        self._save(data)
        return token

    def rotate(self, name: str) -> str:
        data = self._current()
        if name not in data["producers"]:
            raise SystemExit(f"neznámy producent {name}")
        token = secrets.token_urlsafe(32)
        data["producers"][name]["token_sha256"] = _digest(token)
        self._save(data)
        return token

    def update(self, name: str, bookmakers: list[str] | None = None, priority: int | None = None) -> None:
        data = self._current()
        if name not in data["producers"]:
            raise SystemExit(f"neznámy producent {name}")
        if bookmakers is not None:
            data["producers"][name]["bookmakers"] = list(bookmakers)
        if priority is not None:
            data["producers"][name]["priority"] = priority
        self._save(data)

    def remove(self, name: str) -> None:
        data = self._current()
        if data["producers"].pop(name, None) is None:
            raise SystemExit(f"neznámy producent {name}")
        self._save(data)

    def set_family(self, bookmaker: str, family: str | None) -> None:
        data = self._current()
        if family:
            data["families"][bookmaker] = family
        else:
            data["families"].pop(bookmaker, None)
        self._save(data)
