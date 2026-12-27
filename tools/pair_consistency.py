"""Kontrola rozporov v anonymizovaných anotáciách pre surebet.match_eval.

    python -m tools.pair_consistency pairs.jsonl
    python -m tools.pair_consistency - < pairs.jsonl

Každý riadok JSONL obsahuje a, b (zdroj:ID) a label. „same“ spája identity,
„same_swapped“ navyše otáča strany, „different“ spojenie vylučuje. „unsure“
sa len počíta. Na kontrolu sa použije prvý výskyt každej odlišnej anotácie.
„same“ predpokladá rovnakú orientáciu ako pri hodnotení v match_eval;
pri automatických anotáciách ju treba overiť ručne.

Výstup JSON: počet rozporov voči jednej kostre grafu a najviac desať
príkladov s číslami riadkov od 1. Pri viacerých rozporných cykloch môže
výber kostry ovplyvniť počet a príklady. Riadky patria na spoločné
preskúmanie; nástroj neurčuje, ktorý verdikt je chybný. Nekontroluje
správnosť samotného párovania ani nemení dáta.

Návratový kód: 0 bez rozporov, 1 rozpor, 2 neplatný alebo nečitateľný vstup.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict, deque
from collections.abc import Iterable
from pathlib import Path


def _unique_fields(fields: list[tuple]) -> dict:
    row = dict(fields)
    if len(row) != len(fields):
        raise ValueError
    return row


def _read_pairs(lines: Iterable[bytes]) -> tuple[dict[tuple[str, str, str], int], int, int]:
    first = {}
    rows = unsure = 0
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_fields)
            a, b, label = row["a"], row["b"], row["label"]
            for key in (a, b):
                if not isinstance(key, str):
                    raise ValueError
                source, _, native_id = key.partition(":")
                if not source.strip() or not native_id.strip():
                    raise ValueError
            if a == b or label not in ("same", "same_swapped", "different", "unsure"):
                raise ValueError
        except (ValueError, KeyError, TypeError, RecursionError):
            raise ValueError(f"Neplatná anotácia na riadku {number}.") from None
        rows += 1
        unsure += label == "unsure"
        first.setdefault((min(a, b), max(a, b), label), number)
    if not rows:
        raise ValueError("Chýbajú anotácie.")
    return first, rows, unsure


def analyze(lines: Iterable[bytes]) -> dict:
    first, rows, unsure = _read_pairs(lines)
    graph = defaultdict(list)
    for (a, b, label), number in first.items():
        if label in ("same", "same_swapped"):
            flip = label == "same_swapped"
            graph[a].append((b, flip, number))
            graph[b].append((a, flip, number))

    # Každá zložka má vlastnú referenčnú orientáciu. Dve otočenia sa rušia.
    root, side, parent = {}, {}, {}
    for start in graph:
        if start in root:
            continue
        root[start], side[start] = start, False
        queue = deque([start])
        while queue:
            node = queue.popleft()
            for other, flip, number in graph[node]:
                if other not in root:
                    root[other] = start
                    side[other] = side[node] ^ flip
                    parent[other] = (node, number)
                    queue.append(other)

    def path(node: str) -> set[int]:
        edges = set()
        while node in parent:
            node, line = parent[node]
            edges.add(line)
        return edges

    conflicts = 0
    examples = []
    for (a, b, label), number in first.items():
        if label == "unsure" or a not in root or root[a] != root.get(b):
            continue
        if label == "different":
            kind = "identity"
        elif (side[a] != side[b]) != (label == "same_swapped"):
            kind = "orientation"
        else:
            continue
        conflicts += 1
        if len(examples) < 10:
            # Spoločný úsek ciest ku koreňu do dôkazu rozporu nepatrí.
            examples.append({"kind": kind, "lines": sorted((path(a) ^ path(b)) | {number})})
    return {"rows": rows, "duplicates": rows - len(first), "unsure": unsure,
            "conflicts": conflicts, "examples": examples}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("pairs", help="Súbor JSONL alebo - pre štandardný vstup")
    args = parser.parse_args()
    try:
        if args.pairs == "-":
            report = analyze(sys.stdin.buffer)
        else:
            with Path(args.pairs).open("rb") as stream:
                report = analyze(stream)
    except OSError:
        parser.error("Vstup sa nedá prečítať.")
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(report))
    return int(report["conflicts"] > 0)


if __name__ == "__main__":
    sys.exit(main())
