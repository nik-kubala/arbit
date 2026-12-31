"""Spoločné čítanie anotácií pre offline kontrolu a hodnotenie párovania."""
from __future__ import annotations

import json
from collections.abc import Iterable, Iterator

LABELS_SAME = ("same", "same_swapped")
Pair = tuple[str, str]
Verdict = tuple[str, str]  # verdikt a jeho zdroj patria k sebe


class AnnotationError(ValueError):
    """Chyba vhodná pre CLI bez obsahu vstupných riadkov."""


def _unique_fields(fields: list[tuple]) -> dict:
    row = dict(fields)
    if len(row) != len(fields):
        raise ValueError
    return row


def jsonl_objects(lines: Iterable[bytes]) -> Iterator[tuple[int, dict]]:
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_fields)
            if not isinstance(row, dict):
                raise ValueError
        except (ValueError, RecursionError):
            raise AnnotationError(f"Neplatný záznam na riadku {number}.") from None
        yield number, row


def pair_key(row: dict) -> Pair:
    """Poradie koncov nemení orientáciu páru."""
    a, b = row.get("a"), row.get("b")
    for key in (a, b):
        if not isinstance(key, str):
            raise AnnotationError("Neplatný kľúč identity.")
        book, _, native_id = key.partition(":")
        if not book.strip() or not native_id.strip():
            raise AnnotationError("Neplatný kľúč identity.")
    if a == b:
        raise AnnotationError("Pár musí mať dve rôzne identity.")
    return min(a, b), max(a, b)


def verdict_source(row: dict) -> Verdict:
    """Chýbajúci zdroj má historicky kľúč ?."""
    label, source = row.get("label"), row.get("source", "?")
    if label not in (*LABELS_SAME, "different", "unsure"):
        raise AnnotationError("Neplatný verdikt.")
    if not isinstance(source, str) or not source.strip():
        raise AnnotationError("Neplatný zdroj anotácie.")
    return label, source
