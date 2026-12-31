"""Kontrola rozporov v anonymizovaných anotáciách pre surebet.match_eval.

    python -m tools.pair_consistency pairs.jsonl [--identities identities.jsonl]
    python -m tools.pair_consistency - < pairs.jsonl

Každý riadok JSONL obsahuje a, b (zdroj:ID), label a voliteľný source.
Opakovanie rovnakého verdiktu aj zdroja sa počíta ako duplikát. Pri zmene
verdiktu alebo zdroja treba pár posúdiť ručne, aj keď je verdikt „unsure“.
„same“ spája identity v rovnakej orientácii, „same_swapped“ otáča strany,
„different“ spojenie vylučuje. „unsure“ do grafu nevstupuje.

Kontrola zahŕňa celý súbor. --identities navyše spočíta páry mimo hodnotenia
a chýbajúce identity. JSON uvádza najviac desať príkladov každého druhu
s číslami riadkov od 1. Počet logických rozporov sa vzťahuje na jednu
kostru grafu. Nástroj neurčuje správnosť párovania ani nemení anotácie.

Návratový kód je 0 bez rozporov, 1 pri rozpore alebo nejednoznačnosti,
2 pri neplatnom alebo nečitateľnom vstupe.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict, deque
from collections.abc import Iterable
from contextlib import nullcontext
from pathlib import Path

from surebet.pair_annotations import (
    LABELS_SAME, AnnotationError, Pair, Verdict, jsonl_objects, pair_key, verdict_source,
)


def _identity_keys(path: Path) -> set[str]:
    keys = set()
    with path.open("rb") as stream:
        for number, row in jsonl_objects(stream):
            book, native_id = row.get("bookmaker"), row.get("fixture_id")
            if (not isinstance(book, str) or not book.strip() or type(native_id) not in (str, int)
                    or not str(native_id).strip()):
                raise AnnotationError(f"Neplatná identita na riadku {number}.")
            keys.add(f"{book}:{native_id}")
    return keys


def analyze(lines: Iterable[bytes], identities: set[str] | None = None) -> dict:
    variants: dict[Pair, dict[Verdict, int]] = defaultdict(dict)
    rows = unsure = 0
    for number, row in jsonl_objects(lines):
        try:
            key, value = pair_key(row), verdict_source(row)
        except AnnotationError:
            raise AnnotationError(f"Neplatná anotácia na riadku {number}.") from None
        rows += 1
        unsure += value[0] == "unsure"
        variants[key].setdefault(value, number)
    if not rows:
        raise AnnotationError("Chýbajú anotácie.")

    ambiguous = mixed_unsure = multiple_sources = 0
    annotation_examples = []
    first = {}
    # Zdroj rozlišuje anotácie, ale do grafu patrí každý verdikt páru len raz.
    # Pevné poradie hrán zachová rovnakú kostru aj po premiešaní riadkov.
    for (a, b), values in sorted(variants.items()):
        labels = {}
        for (label, _), line in values.items():
            labels.setdefault(label, line)
        if len(values) > 1:
            ambiguous += 1
            mixed_unsure += "unsure" in labels and len(labels) > 1
            multiple_sources += len({source for _, source in values}) > 1
            if len(annotation_examples) < 10:
                annotation_examples.append(sorted(values.values()))
        for label, line in sorted(labels.items()):
            first[a, b, label] = line

    out_of_scope = unknown_endpoints = None
    if identities is not None:
        missing = {key for pair in variants for key in pair if key not in identities}
        unknown_endpoints = len(missing)
        out_of_scope = sum(a in missing or b in missing for a, b in variants)

    conflicts, examples = _graph_conflicts(first)
    return {"rows": rows, "duplicates": rows - sum(map(len, variants.values())), "unsure": unsure,
            "ambiguous_pairs": ambiguous, "mixed_unsure": mixed_unsure, "multiple_sources": multiple_sources,
            "annotation_examples": annotation_examples, "out_of_scope": out_of_scope,
            "unknown_endpoints": unknown_endpoints, "conflicts": conflicts, "examples": examples}


def _graph_conflicts(first: dict[tuple[str, str, str], int]) -> tuple[int, list[dict]]:
    graph = defaultdict(list)
    for (a, b, label), number in first.items():
        if label in LABELS_SAME:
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
    return conflicts, examples


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("pairs", help="Súbor JSONL alebo - pre štandardný vstup")
    parser.add_argument("--identities", type=Path, help="Identity JSONL z match_eval")
    args = parser.parse_args()
    try:
        keys = _identity_keys(args.identities) if args.identities is not None else None
        source = nullcontext(sys.stdin.buffer) if args.pairs == "-" else Path(args.pairs).open("rb")
        with source as stream:
            report = analyze(stream, keys)
    except OSError:
        parser.error("Vstup sa nedá prečítať.")
    except AnnotationError as exc:
        parser.error(str(exc))
    print(json.dumps(report))
    return int(report["conflicts"] > 0 or report["ambiguous_pairs"] > 0)


if __name__ == "__main__":
    sys.exit(main())
