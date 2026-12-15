"""JSON Pointer (RFC 6901) a JSON Patch (RFC 6902): operácie add, remove, replace, move, copy.

Tipsport posiela v udalostiach LE/LMEG patch nad JSON stromom snapshotu. Číselné segmenty
cesty sú pozície v poli (menia sa pri add/remove/move/copy), nie identifikátory zápasov či kurzov.
copy sa v zázname z HAR nevyskytol, prišiel až v živom prúde (LE v16235, LMEG v16585, 5. 11. 2026).
Operácia test sa nevyskytla – zámerne sa odmietne, nehádame jej použitie.
"""
from __future__ import annotations

import copy
import re
from typing import Any

_BAD_ESCAPE = re.compile(r"~(?![01])")


class PatchError(ValueError):
    """Patch sa nedá aplikovať: neplatná cesta, index mimo poľa alebo nepodporovaná operácia."""


def parse_pointer(pointer: Any) -> list[str]:
    """'/a/b~1c' -> ['a', 'b/c']; prázdny reťazec je koreň dokumentu."""
    if not isinstance(pointer, str):
        raise PatchError(f"cesta nie je reťazec: {pointer!r}")
    if pointer == "":
        return []
    if not pointer.startswith("/"):
        raise PatchError(f"cesta musí začínať '/': {pointer!r}")
    if _BAD_ESCAPE.search(pointer):
        raise PatchError(f"neplatné escapovanie v ceste: {pointer!r}")
    return [t.replace("~1", "/").replace("~0", "~") for t in pointer[1:].split("/")]


def _index(token: str, size: int, insert: bool) -> int:
    """Index poľa podľa RFC 6901: bez úvodných núl; '-' a index == size len pri vkladaní."""
    if insert and token == "-":
        return size
    if not (token.isascii() and token.isdigit()) or (len(token) > 1 and token[0] == "0"):
        raise PatchError(f"neplatný index poľa {token!r}")
    i = int(token)
    if i > size or (i == size and not insert):
        raise PatchError(f"index {i} mimo poľa dĺžky {size}")
    return i


def _parent(doc: Any, tokens: list[str]) -> Any:
    cur = doc
    for t in tokens[:-1]:
        if isinstance(cur, dict):
            if t not in cur:
                raise PatchError(f"kľúč {t!r} neexistuje")
            cur = cur[t]
        elif isinstance(cur, list):
            cur = cur[_index(t, len(cur), insert=False)]
        else:
            raise PatchError(f"segment {t!r} ukazuje do skalárnej hodnoty")
    return cur


def _add(doc: Any, tokens: list[str], value: Any) -> Any:
    if not tokens:
        return value
    parent, key = _parent(doc, tokens), tokens[-1]
    if isinstance(parent, dict):
        parent[key] = value
    elif isinstance(parent, list):
        parent.insert(_index(key, len(parent), insert=True), value)
    else:
        raise PatchError("cieľ nie je objekt ani pole")
    return doc


def _remove(doc: Any, tokens: list[str]) -> Any:
    """Odstráni a vráti hodnotu (move ju potom vloží inam)."""
    if not tokens:
        raise PatchError("koreň dokumentu nemožno odstrániť")
    parent, key = _parent(doc, tokens), tokens[-1]
    if isinstance(parent, dict):
        if key not in parent:
            raise PatchError(f"kľúč {key!r} neexistuje")
        return parent.pop(key)
    if isinstance(parent, list):
        return parent.pop(_index(key, len(parent), insert=False))
    raise PatchError("cieľ nie je objekt ani pole")


def _replace(doc: Any, tokens: list[str], value: Any) -> Any:
    if not tokens:
        return value
    parent, key = _parent(doc, tokens), tokens[-1]
    if isinstance(parent, dict):
        if key not in parent:
            raise PatchError(f"kľúč {key!r} neexistuje")
        parent[key] = value
    elif isinstance(parent, list):
        parent[_index(key, len(parent), insert=False)] = value
    else:
        raise PatchError("cieľ nie je objekt ani pole")
    return doc


def _value(op: dict) -> Any:
    if "value" not in op:
        raise PatchError("chýba 'value'")
    value = op["value"]
    # kópia: stav sa ďalej patchuje a nesmie meniť prijatú správu (ani naopak)
    if not isinstance(value, (dict, list)):
        return value
    try:
        return copy.deepcopy(value)
    except RecursionError:
        raise PatchError("príliš hlboké vnorenie hodnoty") from None


def _get(doc: Any, tokens: list[str]) -> Any:
    """Hodnota na ceste (zdroj pre copy); chýbajúci kľúč alebo index je chyba."""
    if not tokens:
        return doc
    parent, key = _parent(doc, tokens), tokens[-1]
    if isinstance(parent, dict):
        if key not in parent:
            raise PatchError(f"kľúč {key!r} neexistuje")
        return parent[key]
    if isinstance(parent, list):
        return parent[_index(key, len(parent), insert=False)]
    raise PatchError("zdroj nie je objekt ani pole")


def apply_patch(doc: Any, ops: Any) -> Any:
    """Aplikuje operácie postupne na `doc` (mení ho na mieste) a vráti výsledný dokument.

    Pri chybe vyhodí PatchError; dokument môže ostať čiastočne zmenený, volajúci ho má
    považovať za neplatný (stream sa označí ako stale a čaká na nový snapshot).
    """
    if not isinstance(ops, list):
        raise PatchError("patch nie je pole operácií")
    for n, op in enumerate(ops):
        kind = op.get("op") if isinstance(op, dict) else None
        try:
            if not isinstance(op, dict):
                raise PatchError("operácia nie je objekt")
            path = parse_pointer(op.get("path"))
            if kind == "add":
                doc = _add(doc, path, _value(op))
            elif kind == "replace":
                doc = _replace(doc, path, _value(op))
            elif kind == "remove":
                _remove(doc, path)
            elif kind == "move":
                src = parse_pointer(op.get("from"))
                if len(path) > len(src) and path[:len(src)] == src:
                    raise PatchError("nemožno presunúť hodnotu do vlastného potomka")
                if src != path:
                    doc = _add(doc, path, _remove(doc, src))
            elif kind == "copy":
                src = parse_pointer(op.get("from"))
                try:
                    copied = copy.deepcopy(_get(doc, src))
                except RecursionError:
                    raise PatchError("príliš hlboké vnorenie hodnoty") from None
                doc = _add(doc, path, copied)
            else:
                raise PatchError(f"nepodporovaná operácia {kind!r}")
        except PatchError as e:
            where = op.get("path") if isinstance(op, dict) else None
            raise PatchError(f"operácia #{n} {kind} {where}: {e}") from None
    return doc
