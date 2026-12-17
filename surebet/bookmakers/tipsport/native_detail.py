"""Natívny parser detailu zápasu Tipsport SK (`GET /rest/offer/v3/matches/{id}`) so zachovaním
všetkých dôkazových polí.

Prečo existuje: `surebet/tipsport_feed/prematch._parse_detail` normalizuje detail do rovnakého
tvaru riadku, ale zahodí natívne polia, ktoré sú jediným dokladom významu a vyhodnotenia trhu:
`table.id` (nechá len `eventStatId`), `box.id`, podmienku v `box.name`, jej pozíciu/viditeľnosť,
príznak split-stake čiary `box.quarterLine` a z buniek `dateClosed` a `winning`. Core feed sa v tejto
vlne nemení, preto semanticky bohatšiu cestu ponúka tento modul – `cdp_source` ho môže použiť
namiesto feed parsera pre detail (rovnaký výstupný tvar riadku + navyše dôkazy).

Výstupný riadok je spätne kompatibilný s `PrematchFeed.snapshot_json()` (`mapping.fixture` ho číta
beze zmien) a navyše nesie:
  zápas:  `event_stat_ids`, `event_table_groups` (surové natívne polia z `match`)
  trh:    `table_id`, `table_name`, `event_stat_id`, `box_id`, `box_name` (podmienka/účastník boxu,
          nie vždy prítomné), `box_name_position`, `box_name_visible`, `quarter_line` (True/None –
          nikdy sa nehádá), `count_active_opp`, `event_note_id` (ak je)
  bunka:  `opp_number` (natívne poradové číslo/kód výsledku), `date_closed`, `winning`

Pravidlá správania: chýbajúce povinné pole je chyba (ValueError), ID v ceste sa má zhodovať s telom.
Bunka bez číselného `odd` sa ZACHOVÁ s `odd=None` (kurz mimo ponuky nie je dôvod zahodiť dôkaz).
Nič sa nedomýšľa: chýbajúce nepovinné pole je None, nie vymyslená hodnota.
"""
from __future__ import annotations

import math
from typing import Any, Mapping


def _int(value: object, what: str) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and abs(value) < 10**30:
        return value
    raise ValueError(f"{what} musi byt cele cislo")


def _safe_odd(odd: object) -> float | None:
    if isinstance(odd, bool) or not isinstance(odd, (int, float)):
        return None
    try:
        f = float(odd)
    except OverflowError:
        return None
    return f if math.isfinite(f) else None


def _opt_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _opt_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _team(match: Mapping[str, Any], key: str) -> tuple[str, str | None] | None:
    """`homeParticipants`/`visitingParticipants`: presne jedna položka s menom; ID je `team:<entityTeamId>`."""
    items = match.get(key)
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], Mapping):
        return None
    name = _opt_str(items[0].get("name"))
    native = _opt_int(items[0].get("entityTeamId"))
    return (name.strip(), f"team:{native}" if native is not None and native > 0 else None) if name else None


def _meta(match: Mapping[str, Any], match_id: int) -> dict:
    """Meta zápasu v tvare `prematch._match_meta` + natívne doklady detailu navyše."""
    home, away = _team(match, "homeParticipants"), _team(match, "visitingParticipants")
    stat_ids = match.get("eventStatIds")
    groups = match.get("eventTableGroups")
    return {
        "match_id": match_id,
        "name": _text(match.get("nameFull")),
        "competition": _opt_str(match.get("competition")),
        "competition_id": _opt_int(match.get("competitionId")),
        "competition_annual_id": _opt_int(match.get("competitionAnnualId")),
        "super_sport_id": _opt_int(match.get("superSportId")),
        "sport_id": _opt_int(match.get("sportId")),
        "sport": _opt_str(match.get("sport")),
        "super_sport": _opt_str(match.get("superSport")),
        "date_closed": _opt_str(match.get("dateClosed")),
        "url": _opt_str(match.get("url")),
        "declared_markets": _opt_int(match.get("countEventTables")),
        "event_stat_ids": list(stat_ids) if isinstance(stat_ids, list) else [],
        "event_table_groups": [dict(group) for group in groups if isinstance(group, Mapping)]
        if isinstance(groups, list) else [],
        **({"native_teams": (home, away)} if home or away else {}),
    }


def parse_detail(body: Mapping[str, Any], at: float) -> tuple[int, dict]:
    """Surová odpoveď `v3/matches/{id}` -> (match_id, riadok pre `mapping.fixture`).

    Riadok = meta kľúče + `markets` (zoznam v tvare snapshot riadku, s natívnymi dokladmi).
    `at` = čas prijatia odpovede (epocha klienta); ide do `updated_at` buniek, nie do cien.
    """
    if not isinstance(body, Mapping):
        raise ValueError("detail musi byt objekt")
    match = body.get("match")
    if not isinstance(match, Mapping):
        raise ValueError("detail musi mat objekt match")
    match_id = _int(match.get("id"), "match.id")
    tables = match.get("eventTables", [])
    if not isinstance(tables, list):
        raise ValueError("eventTables musia byt pole")
    markets: dict[int, dict] = {}
    order: list[int] = []
    for table in tables:
        if not isinstance(table, Mapping):
            raise ValueError("eventTables[] musia byt objekty")
        table_id = table.get("id")
        event_stat_id = table.get("eventStatId")
        if isinstance(event_stat_id, str) and event_stat_id:
            group_id = event_stat_id
        elif isinstance(table_id, str) and table_id:
            group_id = table_id
        else:
            raise ValueError("tabulka detailu musi mat id alebo eventStatId")
        table_name = _text(table.get("name"))
        count_active = _opt_int(table.get("countActiveOpp"))
        event_note = table.get("eventNoteId")
        boxes = table.get("boxes", [])
        if not isinstance(boxes, list):
            raise ValueError("boxes musia byt pole")
        for box in boxes:
            if not isinstance(box, Mapping):
                raise ValueError("boxes[] musia byt objekty")
            box_id = _opt_str(box.get("id"))
            box_name = _opt_str(box.get("name"))
            quarter_line = box.get("quarterLine")
            quarter_line = quarter_line if isinstance(quarter_line, bool) else None
            cells = box.get("cells", [])
            if not isinstance(cells, list):
                raise ValueError("cells musia byt pole")
            for cell in cells:
                if not isinstance(cell, Mapping):
                    raise ValueError("cells[] musia byt objekty")
                opp_id = _int(cell.get("id"), "cells[].id")
                event_id = _int(cell.get("eventId"), "cells[].eventId")
                odd = cell.get("odd")
                price = _safe_odd(odd)
                active = cell.get("active")
                winning = cell.get("winning")
                selection = {
                    "opp_id": opp_id, "event_id": event_id, "label": _text(cell.get("oppNumber")),
                    "name": _text(cell.get("name")), "odd": price,
                    "betting_enabled": active if isinstance(active, bool) else None,
                    "available": False, "updated_at": at,
                    # natívne doklady bunky navyše
                    "opp_number": _text(cell.get("oppNumber")),
                    "date_closed": _opt_str(cell.get("dateClosed")),
                    "winning": winning if isinstance(winning, bool) else None,
                }
                market = markets.get(event_id)
                if market is None:
                    market = {"event_id": event_id, "name": table_name,
                              "label": box_name,
                              "event_group_id": group_id, "selections": [],
                              # natívne doklady tabuľky a boxu navyše
                              "table_id": _opt_str(table_id), "table_name": table_name,
                              "event_stat_id": _opt_str(event_stat_id),
                              "count_active_opp": count_active, "event_note_id": event_note,
                              "box_id": box_id, "box_name": box_name,
                              "box_name_position": _opt_str(box.get("namePosition")),
                              "box_name_visible": box.get("nameVisible") if isinstance(
                                  box.get("nameVisible"), bool) else None,
                              "quarter_line": quarter_line}
                    # Po zoskupení podľa eventId už nerozlíšime dve polovice z rôznych boxov.
                    if group_id == "ASIAN_TOTAL-1/1" and match.get("superSportId") == 16:
                        market["detail_total_pair"] = (
                            table_id == "ttotal_2w_gp1-1" and event_stat_id == group_id
                            and box.get("nameVisible") is False and box.get("name") in (None, "")
                            and (box.get("quarterLine") is None or box.get("quarterLine") is False)
                            and len(cells) == 2 and cell is cells[0] and isinstance(cells[1], Mapping)
                            and cells[1].get("eventId") == event_id)
                    markets[event_id] = market
                    order.append(event_id)
                market["selections"].append(selection)
    row = _meta(match, match_id)
    row["markets"] = [markets[event_id] for event_id in order]
    return match_id, row
