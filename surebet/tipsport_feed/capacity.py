"""Pomôcky meracieho režimu kapacity: klasifikácia namespaces a rozklad LM/UO rámcov.

Merací režim rozšírenia posiela len mená a počty; obsahy UO/LM prichádzajú výhradne pre
explicitne vybrané testovacie zápasy. Tento modul nič nezapisuje ani neodosiela – len
bezpečne rozkladá pozorované merané údaje. Bežný parser (feed.py, stream.py, jsonpatch.py)
na ňom nezávisí.
"""
from __future__ import annotations

import json
import re
from typing import Any

from ..ingestion.transport.jsonpatch import apply_patch

# Pozorované názvy: LEIsk/LMEGIsk (zoznam), MID<id>sk (kurzy zápasu), LMSID<id>sk (skóre),
# LMJPID<id>sk (live detail), F_MATCH<id> (live zápas), S<uuid> (session), B (bus).
_CLASS_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^LE[A-Za-z]*$"), "live"),
    (re.compile(r"^LMEG[A-Za-z]*$"), "live"),
    (re.compile(r"^MID(\d+)[A-Za-z]*$"), "mid"),
    (re.compile(r"^LMSID(\d+)[A-Za-z]*$"), "lmsid"),
    (re.compile(r"^LMJPID(\d+)[A-Za-z]*$"), "lmjpid"),
    (re.compile(r"^F_MATCH(\d+)$"), "fmatch"),
    (re.compile(r"^S[0-9A-Za-z_-]{8,}$"), "session"),
    (re.compile(r"^B$"), "bus"),
)
MATCH_CLASSES = frozenset({"mid", "lmsid", "lmjpid", "fmatch"})   # per-zápasové „miestnosti“
ROOM_CLASSES = MATCH_CLASSES


def namespace_class(namespace: str) -> str:
    """Trieda namespace podľa pozorovaných názvov; neznámy tvar je 'other'."""
    for pattern, kind in _CLASS_PATTERNS:
        if pattern.fullmatch(namespace):
            return kind
    return "other"


def namespace_match_id(namespace: str) -> int | None:
    """ID zápasu z názvu per-zápasového namespace (MID/LMSID/LMJPID/F_MATCH); inak None."""
    for pattern, kind in _CLASS_PATTERNS:
        if kind in MATCH_CLASSES:
            match = pattern.fullmatch(namespace)
            if match is not None:
                return int(match.group(1))
    return None


def parse_frame_event(frame: str) -> str | None:
    """Názov aplikovanej udalosti z textového rámca `42[...]`/`42/ns,[...]`; inak None."""
    if not frame.startswith("42"):
        return None
    start = frame.find("[")
    if start < 0:
        return None
    try:
        payload = json.loads(frame[start:])
    except ValueError:
        return None
    if isinstance(payload, list) and payload and isinstance(payload[0], str):
        return payload[0]
    return None


def parse_uo_entries(frame: str) -> list[dict] | None:
    """Text rámca UO -> bunky s cenou a prípadným explicitným príznakom ``active``.

    Chýbajúci `odd` je aktivita bez novej ceny, nie odstránenie. Voliteľné polia nenahrádzajú
    pôvodnú cenu ani dostupnosť, ak v správe chýbajú.
    """
    start = frame.find("[")
    if start < 0:
        return None
    try:
        payload = json.loads(frame[start:])
    except ValueError:
        return None
    if not (isinstance(payload, list) and len(payload) >= 2 and payload[0] == "UO"
            and isinstance(payload[1], list)):
        return None
    entries: list[dict] = []
    for item in payload[1]:
        if not isinstance(item, dict) or not isinstance(item.get("oppId"), int) or isinstance(item.get("oppId"), bool):
            continue
        odd = item.get("odd")
        if isinstance(odd, bool) or not isinstance(odd, (int, float)):
            odd = None
        entry = {"opp_id": item["oppId"], "odd": float(odd) if odd is not None else None}
        if "odd" in item and item["odd"] is None:
            entry["odd_is_null"] = True
        if isinstance(item.get("active"), bool):
            entry["betting_enabled"] = item["active"]
        entries.append(entry)
    return entries


def _table_cells(table: dict) -> list[dict]:
    cells: list[dict] = []
    boxes = table.get("boxes")
    if isinstance(boxes, list):
        for box in boxes:
            if not isinstance(box, dict):
                continue
            box_name = box.get("name")
            raw_cells = box.get("cells")
            if not isinstance(raw_cells, list):
                continue
            for cell in raw_cells:
                if not isinstance(cell, dict):
                    continue
                opp_id = cell.get("id")
                if not isinstance(opp_id, int) or isinstance(opp_id, bool) or opp_id <= 0:
                    continue
                odd = cell.get("odd")
                if isinstance(odd, bool) or not isinstance(odd, (int, float)):
                    odd = None
                cells.append({"opp_id": opp_id, "odd": float(odd) if odd is not None else None,
                              "active": bool(cell.get("active")),
                              "box": box_name if isinstance(box_name, str) else None})
    direct = table.get("cells")                     # defenzívna vetva: bunky priamo v tabuľke
    if isinstance(direct, list):
        for cell in direct:
            if not isinstance(cell, dict):
                continue
            opp_id = cell.get("id")
            if not isinstance(opp_id, int) or isinstance(opp_id, bool) or opp_id <= 0:
                continue
            odd = cell.get("odd")
            if isinstance(odd, bool) or not isinstance(odd, (int, float)):
                odd = None
            cells.append({"opp_id": opp_id, "odd": float(odd) if odd is not None else None,
                          "active": bool(cell.get("active")), "box": None})
    return cells


def parse_lm_body(body: Any) -> dict | None:
    """LM telo (``matchPatches``) -> {'version', 'tables': [{'id','name','cells':[...]}]}; inak None.

    Prijíma len pozorované tvary: verzie s `value`, alebo naväzujúce `patch` aplikované
    existujúcim JSON Patch; neznámy tvar odmietne (nič sa nedomýšľa).
    """
    if not isinstance(body, dict):
        return None
    match_patches = body.get("matchPatches")
    if not isinstance(match_patches, dict):
        return None
    patches = match_patches.get("patches")
    if not isinstance(patches, list) or not patches:
        return None
    state: Any = None
    version: int | None = None
    for entry in patches:
        if not isinstance(entry, dict):
            return None
        if isinstance(entry.get("version"), int) and not isinstance(entry.get("version"), bool):
            version = entry["version"]
        if "value" in entry:
            state = entry["value"]
        elif "patch" in entry:
            if state is None or not isinstance(entry["patch"], list):
                return None
            try:
                state = apply_patch(state, entry["patch"])
            except (ValueError, KeyError, IndexError, TypeError):
                return None
        else:
            return None
    if not isinstance(state, dict):
        return None
    tables: list[dict] = []
    event_tables = state.get("eventTables")
    if not isinstance(event_tables, list):
        return None
    for table in event_tables:
        if not isinstance(table, dict):
            continue
        name = table.get("name")
        tables.append({"id": str(table.get("id")),
                       "name": name if isinstance(name, str) else None,
                       "cells": _table_cells(table)})
    return {"version": version, "tables": tables}


def snapshot_summary(snapshot: dict) -> dict:
    """Súhrn snímky pre /status: verzia, počty tabuliek a buniek."""
    cells = [cell for table in snapshot["tables"] for cell in table["cells"]]
    return {"version": snapshot.get("version"), "tables": len(snapshot["tables"]),
            "cells": len(cells), "active_cells": sum(1 for cell in cells if cell["active"])}


def snapshot_odds(snapshot: dict) -> dict[int, float | None]:
    return {cell["opp_id"]: cell["odd"] for table in snapshot["tables"] for cell in table["cells"]}


def table_coverage(snapshot: dict, updated: set[int]) -> list[dict]:
    """Pokrytie tabuliek aktualizáciami: koľko buniek tabuľky má pozorovanú UO aktualizáciu."""
    coverage = []
    for table in snapshot["tables"]:
        cells = table["cells"]
        coverage.append({"name": table["name"], "id": table["id"], "cells": len(cells),
                         "active": sum(1 for cell in cells if cell["active"]),
                         "updated": sum(1 for cell in cells if cell["opp_id"] in updated)})
    return coverage


def drift_between(first: dict, control: dict, seen_odds: dict[int, float | None]) -> dict:
    """Zmeny medzi počiatočnou a kontrolnou snímkou a ich pokrytie pozorovanými UO cenami.

    `covered` = posledná pozorovaná UO cena sa rovná kontrolnej cene. Neznáma cena (None)
    sa nikdy nevyhlasuje za pokrytú; chýbajúce oppId v kontrolnej snímke je tiež zmena.
    """
    before, after = snapshot_odds(first), snapshot_odds(control)
    changed: list[int] = []
    covered: list[int] = []
    missed: list[int] = []
    for opp_id in sorted(set(before) | set(after)):
        old, new = before.get(opp_id), after.get(opp_id)
        if old == new:
            continue
        changed.append(opp_id)
        seen = seen_odds.get(opp_id)
        if seen is not None and new is not None and abs(seen - new) < 1e-9:
            covered.append(opp_id)
        else:
            missed.append(opp_id)
    return {"changed": len(changed), "covered": len(covered), "missed_count": len(missed),
            "missed": missed[:10]}
