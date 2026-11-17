"""PRE-MATCH a LIVE experiment: uchované snímky a pokrytie UO jednou viazanou kartou.

Merací kanál ``/ingest-measure`` nesie anotácie životného cyklu jedného vybraného zápasu
(``pm_*`` pre PRE-MATCH športovú kartu, ``live_*`` pre LIVE hlavný prehľad) a telá UO iba
preň. Tento modul je čistý Python bez siete: zbiera surové riadky záznamu, uchová celú natívnu
úvodnú aj kontrolnú snímku (aj po zániku detailovej karty) a vyhodnotí, ktoré zmeny cien v okne
zavretého detailu viedlo prirodzené UO viazanej karty. Nikdy netvrdí úplnú kontinuitu:
``continuity.proven`` je vždy ``False``.

Kľúčové pravidlá:
- Predikciu môžu meniť iba UO presnej MID triedy zvoleného zápasu z viazanej karty,
  v okne od fyzického zavretia detailu po explicitný koniec intervalu.
- UO pred zavretím je iba warmup počiatočnej ceny intervalu (nikdy dôkaz odberu); UO z detailu,
  z inej karty a po konci je vylúčený protidôkazný materiál.
- Poradie doručenia riadkov nesmie zmeniť priradenie: rozhodujú časy zachytenia (``at``)
  a explicitné značky, nie poradie v zázname.
- LIVE režim skladá zoznam hlavného prehľadu z pôvodných ``rest`` ``entities``/``odds``
  a ``ws_event`` rámcov ``LE``/``LMEG`` presne viazaného zdroja (existujúci verzionovaný
  stav); telá detailu sú iba natívne obálky ``matchPatches`` (hodnota a nadväzujúce patche
  v jednej odpovedi). Neexistuje engine neznámych LM WebSocket patchov.
"""
from __future__ import annotations

import copy
import json
import math
from typing import Any

from .capacity import parse_uo_entries
from ..ingestion.transport.jsonpatch import PatchError, apply_patch
from .prematch import PrematchFeed, _parse_offer
from .stream import VersionedStream

__all__ = ["MatchExperimentStore", "analyze_record"]

_LIST_ENDPOINTS = ("top", "offer")
_LIVE_LIST_ENDPOINTS = ("entities", "odds")
_MEASURE_KINDS = frozenset({
    "measure_start", "measure_stop", "ns_seen", "ns_join", "rest_status", "ws_refused",
    "rest_measure", "ws_test", "pm_socket", "live_socket", "_sequence",
})
# Ohraničený prefix prehľadu LIVE karty: najnovšia snímka na endpoint a najviac toľkoto udalostí.
_MAX_LIVE_LISTING_EVENTS = 3000
# Režim sa určuje z typu úvodnej značky; v rámci experimentu sa režimy nikdy nemiešajú.
_MODES = {
    "prematch": {
        "start": "pm_start", "snapshot": "pm_snapshot", "closed": "pm_detail_closed",
        "window_end": "pm_window_end", "detail_open": "pm_detail_open", "uo": "pm_uo",
        "pause": "pm_pause", "socket": "pm_socket",
        "capture_field": "sport_capture_from_navigation",
        "tab_field": "sport_tab_id", "path_field": "sport_path",
        "gen_field": "sport_generation", "binding_code": "SPORT_BINDING_INCOMPLETE",
        "source_key": "sport_source",
        "list_label": "TOP/offer viazanej športovej karty",
    },
    "live": {
        "start": "live_start", "snapshot": "live_snapshot", "closed": "live_detail_closed",
        "window_end": "live_window_end", "detail_open": "live_detail_open",
        "uo": "live_uo", "pause": "live_pause", "socket": "live_socket",
        "capture_field": "overview_capture_from_navigation",
        "tab_field": "overview_tab_id", "path_field": "overview_path",
        "gen_field": "overview_generation", "binding_code": "OVERVIEW_BINDING_INCOMPLETE",
        "source_key": "overview_source",
        "list_label": "LE/LMEG viazanej LIVE prehľadovej karty",
    },
}


def _mode_labels(mode: str) -> dict:
    """Slovenské väzby pre správu výsledku; PRE-MATCH texty ostávajú nezmenené."""
    if mode == "live":
        return {"table_gen": "viazanej LIVE prehľadovej karty",
                "table_loc": "viazanej LIVE prehľadovej karte",
                "table_nom": "viazaná LIVE prehľadová karta",
                "table_acc": "LIVE prehľadovú kartu",
                "short_gen": "LIVE prehľadovej karty",
                "uo": "prehľadové UO",
                "uo_gen": "prehľadového UO"}
    return {"table_gen": "viazanej športovej karty",
            "table_loc": "viazanej športovej karte",
            "table_nom": "viazaná športová karta",
            "table_acc": "športovú kartu",
            "short_gen": "športovej karty",
            "uo": "športové UO",
            "uo_gen": "športového UO"}


_LIVE_KINDS = frozenset({
    "detached", "attached", "page_load", "navigated", "heartbeat", "resync_reload",
})
# Rovnaká prahová hodnota ako receiver.CONTACT_TIMEOUT_SEC (heartbeat každých 5 s).
_CONTACT_TIMEOUT_SEC = 15.0
# Pred pm_start drž iba ľahký ohraničený audit; orezaná história nikdy nedokazuje absenciu odberu.
_MAX_PRETEST_RECEIPTS = 3000
_ROLE_ORDER = {"sport": 0, "detail": 1, "other": 2}
_BASE_LIMITATION = ("Meranie je pasívne: dokazuje iba pozorované správy, nikdy úplnú kontinuitu "
                    "ani všetky zmeny cien.")


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _num(value: Any, default: float | None = None) -> float | None:
    if not _is_number(value):
        return default
    number = float(value)
    return number if math.isfinite(number) else default


def _odd(value: Any) -> float | None:
    """Cena je iba konečná číselná hodnota; vypnutá bunka s číslom cenou ostáva."""
    return _num(value)


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _pos_int(value: Any) -> int | None:
    number = _int(value)
    return number if number is not None and number > 0 else None


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _matches_bound_source(row: dict, bound: dict, instance: str | None, mode: str) -> bool:
    """Presná zhoda obálky zdroja (tab/generácia/cesta/režim) a známej inštancie."""
    source = row["source"]
    return (_text(instance) is not None and row["instance"] == instance
            and _pos_int(bound.get("tab_id")) is not None
            and _pos_int(bound.get("generation")) is not None
            and _text(bound.get("path")) is not None
            and source.get("mode") == mode
            and source.get("tab_id") == bound["tab_id"]
            and source.get("generation") == bound["generation"]
            and source.get("path") == bound["path"])


def _unique(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _row_key(row: dict) -> tuple[float, int]:
    return (row["key_at"], row["order"])


def _before(left: dict, right: dict) -> bool:
    """Seq rozlíši rovnaký čas iba na tom istom meracom zdroji."""
    left_seq = _int(left["message"].get("seq"))
    right_seq = _int(right["message"].get("seq"))
    if (left["key_at"] == right["key_at"] and left["channel"] == right["channel"] == "measure"
            and left["source"] == right["source"] and left["instance"] == right["instance"]
            and left_seq is not None and right_seq is not None):
        return left_seq < right_seq
    return left["key_at"] < right["key_at"]


def _causal_rows(rows: list[dict]) -> list[dict]:
    """Stabilné časové poradie; pri zhode času oprav iba poradie tej istej source/seq vetvy."""
    ordered = sorted(rows, key=_row_key)
    positions: dict[tuple, list[int]] = {}
    for index, row in enumerate(ordered):
        if row["channel"] != "measure" or _int(row["message"].get("seq")) is None:
            continue
        source = row["source"]
        group = (row["key_at"], row["instance"], source.get("tab_id"), source.get("generation"),
                 source.get("path"), source.get("mode"))
        positions.setdefault(group, []).append(index)
    for indices in positions.values():
        if len(indices) < 2:
            continue
        same_source = sorted((ordered[index] for index in indices),
                             key=lambda row: (row["message"]["seq"], row["order"]))
        for index, row in zip(indices, same_source):
            ordered[index] = row
    return ordered


def _in_window(row: dict, start: dict | None, end: dict | None) -> bool:
    """Odlišný čas zachytenia má prednosť pred neskôr pridelenou seq."""
    return start is not None and not _before(row, start) and (end is None or _before(row, end))


def _source_identity(source: Any) -> dict:
    """Identita zdroja z obálky; neznáme časti ostávajú ``None`` (nikdy sa nedopĺňajú)."""
    if not isinstance(source, dict):
        return {"tab_id": None, "generation": None, "path": None, "mode": None}
    return {"tab_id": _pos_int(source.get("tab_id")),
            "generation": _pos_int(source.get("generation")),
            "path": _text(source.get("path")),
            "mode": _text(source.get("mode"))}


def _lm_state(body: Any) -> dict | None:
    """Finálny natívny stav z LM obálky ``matchPatches`` (hodnota a nadväzujúce patche).

    Rovnaké tvary ako ``capacity.parse_lm_body``; navyše sa vyžaduje celočíselná verzia
    každého kroku a rastúce poradie (inak sa telo neuzná). Stav bez ``eventTables`` nie je
    úspešná prázdna snímka.
    """
    if not isinstance(body, dict):
        return None
    envelope = body.get("matchPatches")
    patches = envelope.get("patches") if isinstance(envelope, dict) else None
    if not isinstance(patches, list) or not patches:
        return None
    state: Any = None
    previous: int | None = None
    for entry in patches:
        if not isinstance(entry, dict):
            return None
        version = _int(entry.get("version"))
        if version is None or (previous is not None and version <= previous):
            return None
        previous = version
        if "value" in entry:
            state = copy.deepcopy(entry["value"])
        elif "patch" in entry:
            if state is None or not isinstance(entry["patch"], list):
                return None
            try:
                state = apply_patch(state, entry["patch"])
            except (PatchError, ValueError, KeyError, IndexError, TypeError):
                return None
        else:
            return None
    if not isinstance(state, dict) or not isinstance(state.get("eventTables"), list):
        return None
    return state


def _detail_node(mode: str, body: Any) -> dict | None:
    """Uzol s ``eventTables`` natívneho tela detailu; neznámy tvar je neplatná snímka."""
    if mode == "live":
        return _lm_state(body)
    match = body.get("match") if isinstance(body, dict) else None
    return match if isinstance(match, dict) else None


def _body_counts(node: Any) -> dict:
    table_count = box_count = cell_count = priced_count = 0
    tables = node.get("eventTables") if isinstance(node, dict) else None
    if isinstance(tables, list):
        for table in tables:
            if not isinstance(table, dict):
                continue
            table_count += 1
            boxes = table.get("boxes")
            if not isinstance(boxes, list):
                continue
            for box in boxes:
                if not isinstance(box, dict):
                    continue
                box_count += 1
                cells = box.get("cells")
                if not isinstance(cells, list):
                    continue
                for cell in cells:
                    if not isinstance(cell, dict):
                        continue
                    cell_count += 1
                    if _odd(cell.get("odd")) is not None:
                        priced_count += 1
    return {"table_count": table_count, "box_count": box_count,
            "cell_count": cell_count, "priced_count": priced_count}


def _opportunity_map(node: Any) -> tuple[dict, int]:
    """Všetky identifikované bunky; cena ``None`` nie je zmiznutie príležitosti."""
    prices: dict[int, dict] = {}
    duplicates = 0
    tables = node.get("eventTables") if isinstance(node, dict) else None
    if not isinstance(tables, list):
        return prices, duplicates
    for table in tables:
        if not isinstance(table, dict):
            continue
        table_id = _text(table.get("id"))
        table_name = _text(table.get("name"))
        boxes = table.get("boxes")
        if not isinstance(boxes, list):
            continue
        for box in boxes:
            if not isinstance(box, dict):
                continue
            box_id = _text(box.get("id"))
            box_name = _text(box.get("name"))
            cells = box.get("cells")
            if not isinstance(cells, list):
                continue
            for cell in cells:
                if not isinstance(cell, dict):
                    continue
                opp_id = _pos_int(cell.get("id"))
                if opp_id is None:
                    continue
                odd = _odd(cell.get("odd"))
                enabled = cell.get("active")
                if opp_id in prices:
                    duplicates += 1
                    continue
                prices[opp_id] = {"event_id": _int(cell.get("eventId")), "table_id": table_id,
                                  "table_name": table_name, "box_id": box_id, "box_name": box_name,
                                  "name": _text(cell.get("name")), "label": _text(cell.get("oppNumber")),
                                  "odd": odd, "betting_enabled": enabled if isinstance(enabled, bool) else None}
    return prices, duplicates


def _price_changed(before: float | None, after: float | None) -> bool:
    if before is None or after is None:
        return (before is None) != (after is None)
    return before != after


def _snapshot_dict(row: dict, mode: str) -> dict:
    message = row["message"]
    return {"tab_id": row["source"].get("tab_id"), "generation": row["source"].get("generation"),
            "path": row["source"].get("path"), "at": row["key_at"],
            "started_at": _num(message.get("started_at")),
            **_body_counts(_detail_node(mode, message.get("body"))),
            "body": message.get("body")}


def _role_for(tab: int | None, sport_tab: int | None, detail_tab: int | None,
              control_tabs: set[int]) -> str:
    if tab is not None and tab == sport_tab:
        return "sport"
    if tab is not None and (tab == detail_tab or tab in control_tabs):
        return "detail"
    return "other"


def _list_opps(source_rows: list[dict], sport: dict, cutoff: float | None,
               match_id: int, instance: str | None) -> tuple[bool, set[int], list[str]]:
    """Príležitosti zoznamu (TOP/offer) viazanej športovej karty zmrazené k úvodnej snímke.

    Vracia ``(známe, opp_ids, problémy)``; prázdne ``opp_ids`` so ``známe=True`` znamená, že
    zoznam bol zachytený, ale zápas sa v ňom nenachádza.
    """
    problems: list[str] = []
    rows = [row for row in source_rows
            if row["kind"] == "rest" and row["message"].get("endpoint") in _LIST_ENDPOINTS
            and _matches_bound_source(row, sport, instance, "prematch")]
    if cutoff is not None:
        rows = [row for row in rows if row["key_at"] <= cutoff]
    if not rows:
        return False, set(), problems
    feed = PrematchFeed()
    rows.sort(key=_row_key)
    decoded = 0
    for row in rows:
        message = row["message"]
        if message.get("status") != 200 or not isinstance(message.get("body"), dict):
            problems.append(f"zoznamovú odpoveď {message.get('endpoint')} s HTTP "
                            f"{message.get('status')} nemožno použiť")
            continue
        try:
            feed.ingest(message["endpoint"], message["body"], row["key_at"],
                        message.get("request_path") or "")
        except Exception as error:                      # poškodená odpoveď sa nepočíta
            problems.append(f"zoznamovú odpoveď nemožno dekódovať: {type(error).__name__}")
            continue
        decoded += 1
    if decoded == 0:
        return False, set(), problems
    snapshot = feed.snapshot_json(cutoff if cutoff is not None else rows[-1]["key_at"])
    opps = feed.listed_opportunity_ids(match_id)
    found = any(match.get("match_id") == match_id for match in snapshot.get("matches", []))
    if not found:
        problems.append("zvolený zápas sa v zachytenom zozname športovej karty nenachádza")
    return True, opps, problems


def _live_stream_event(frame: Any) -> tuple[str, int, list] | None:
    """(stream, version, patch) z rámca ``42/<ns>,[event,{version,patch}]``; inak ``None``."""
    if not isinstance(frame, str) or not frame.startswith("42/"):
        return None
    marker = frame.find("[")
    if marker < 0:
        return None
    head = frame[3:marker]
    if not head.endswith(","):
        return None
    namespace = head[:-1]
    try:
        payload = json.loads(frame[marker:])
    except ValueError:
        return None
    if not (isinstance(payload, list) and len(payload) == 2 and isinstance(payload[0], str)):
        return None
    event, body = payload
    if event == "LE" and namespace.startswith("LE"):
        stream = "entities"
    elif event == "LMEG" and namespace.startswith("LMEG"):
        stream = "odds"
    else:
        return None
    if not isinstance(body, dict):
        return None
    version = _int(body.get("version"))
    patch = body.get("patch")
    if version is None or not isinstance(patch, list):
        return None
    return stream, version, patch


def _live_listing_frame(frame: Any) -> bool:
    """Rámec ``LE``/``LMEG`` pre ohraničenú cache prehľadu; inak ``False``."""
    return _live_stream_event(frame) is not None


def _live_request_ok(path: Any, match_id: int) -> bool:
    """Presne odpoveď detailu tohto zápasu; parametre za ``?`` sú prípustné."""
    if not isinstance(path, str):
        return False
    expected = f"/rest/offer/v3/live/matches/{match_id}/patches"
    return path == expected or path.startswith(expected + "?")


def _live_listing(source_rows: list[dict], overview: dict, cutoff: float | None, match_id: int,
                  instance: str | None, problems: list[str]) -> tuple[bool, set[int]]:
    """Príležitosti zoznamu hlavného prehľadu zmrazené k času úvodnej snímky.

    Prehrá iba pôvodné ``rest`` ``entities``/``odds`` a ``ws_event`` rámce ``LE``/``LMEG``
    presne viazaného zdroja a inštancie; neúplný reťazec alebo chýbajúci zápas znamená
    neznámu klasifikáciu, nikdy odhad.
    """
    rows = [row for row in source_rows
            if row["kind"] in ("rest", "ws_event")
            and (row["kind"] == "ws_event"
                 or row["message"].get("endpoint") in _LIVE_LIST_ENDPOINTS)
            and _matches_bound_source(row, overview, instance, "live")]
    if cutoff is not None:
        rows = [row for row in rows if row["key_at"] <= cutoff]
    if not rows:
        return False, set()
    streams = {"entities": VersionedStream("entities"), "odds": VersionedStream("odds")}
    decoded = 0
    rows.sort(key=_row_key)
    for row in rows:
        message = row["message"]
        if row["kind"] == "rest":
            endpoint = message.get("endpoint")
            if message.get("status") != 200 or not isinstance(message.get("body"), dict):
                problems.append(f"prehľadovú odpoveď {endpoint} s HTTP "
                                f"{message.get('status')} nemožno použiť")
                continue
            try:
                streams[endpoint].load_snapshot(message["body"], row["key_at"])
            except ValueError:
                problems.append(f"prehľadovú odpoveď {endpoint} nemožno dekódovať")
                continue
            list(streams[endpoint].drain())
            decoded += 1
            continue
        event = _live_stream_event(message.get("frame"))
        if event is not None:
            stream, version, patch = event
            streams[stream].offer(version, patch, row["key_at"])
    if decoded == 0:
        return False, set()
    for name, stream in streams.items():
        if stream.version is None or stream.stale:
            problems.append(f"stav prehľadu ({name}) nie je pri úvodnej snímke úplný")
            return False, set()
    entities_doc = streams["entities"].doc
    matches = entities_doc.get("matches") if isinstance(entities_doc, dict) else None
    listed = isinstance(matches, list) and any(
        isinstance(item, dict) and _int(item.get("id")) == match_id for item in matches)
    odds_doc = streams["odds"].doc
    groups = odds_doc.get("matchEventGroups") if isinstance(odds_doc, dict) else None
    group = next((item for item in (groups if isinstance(groups, list) else [])
                  if isinstance(item, dict) and _int(item.get("matchId")) == match_id), None)
    if not listed or group is None:
        problems.append("zvolený zápas sa v zachytenom prehľade LIVE karty nenachádza")
        return False, set()
    opps: set[int] = set()
    event_groups = group.get("eventGroups")
    if isinstance(event_groups, list):
        for event_group in event_groups:
            cells = event_group.get("cells") if isinstance(event_group, dict) else None
            if not isinstance(cells, list):
                continue
            for cell in cells:
                info = cell.get("info") if isinstance(cell, dict) else None
                opp_id = _pos_int(info.get("oppId")) if isinstance(info, dict) else None
                if opp_id is not None:
                    opps.add(opp_id)
    return True, opps


def _quote_reason(structural: bool, covered: bool, changed: bool, matched: bool,
                  predicted: float | None, initial: float | None, final: float | None,
                  changed_since_baseline: bool, labels: dict) -> str:
    if structural:
        return "identita alebo trh sa zmenili; neuznané ako pokryté"
    if covered:
        return f"pozorovanú zmenu viedlo {labels['uo']}"
    if changed and initial is None and final is not None:
        return f"pridaná cena bez {labels['uo_gen']}"
    if changed and initial is not None and final is None:
        return "odstránená cena"
    if changed and predicted is not None:
        return "UO z okna nezodpovedá konečnej cene"
    if changed:
        return f"nepokrytá zmena; {labels['uo']} v okne ju neviedlo (čas zmeny neznámy)"
    if not matched:
        return "UO z okna nezodpovedá konečnej cene (cena sa nezmenila)"
    if changed_since_baseline:
        return "zmena nastala pred oknom (warmup), hodnota v okne nezmenená"
    return "bez zmeny počas okna"


_MISSING_EVIDENCE = {
    "CAPTURE_COMPLETENESS_NOT_ESTABLISHED": "Zber celej navigácie bez straty meracích správ nie je doložený.",
    "CLIENT_INSTANCE_NOT_OBSERVED": "Chýba známa inštancia rozšírenia; rovnosť dvoch neznámych identít nie je proveniencia.",
    "SPORT_BINDING_INCOMPLETE": "Chýba úplné viazanie športovej karty, generácie, cesty alebo inštancie.",
    "UO_SOURCE_NOT_VERIFIED": "UO nemá doloženú zhodnú športovú cestu, generáciu alebo skoršie metadáta svojho socketu; nezapočítalo sa.",
    "SOCKET_OPEN_NOT_OBSERVED": "Chýba zachytenie vytvorenia športového WebSocketu.",
    "SOCKET_HANDSHAKE_NOT_OBSERVED": "Chýba prijatý Engine.IO handshake športového socketu; pokus o spojenie nestačí.",
    "SUBSCRIPTION_CAPTURE_SEQUENCE_INCOMPLETE": "Nie je doložená súvislá meracia sekvencia od začiatku navigácie; mohol chýbať MID connect alebo ODDS JOIN.",
    "SOCKET_ACTIVITY_NOT_OBSERVED": "V okne chýba doložená aktivita socketu s cieľovým MID/ODDS odberom.",
    "MID_CONNECT_NOT_OBSERVED": "Chýba prijaté potvrdenie pripojenia konkrétneho MID na športovom sockete.",
    "ODDS_JOIN_NOT_OBSERVED": "Chýba odoslaný JOIN_ROOM ODDS na tom istom športovom sockete a MID.",
    "TARGET_UO_NOT_OBSERVED": "Po zatvorení detailu neprišlo oprávnené športové UO tohto zápasu.",
    "DETAIL_ONLY_PRICE_CHANGE_NOT_OBSERVED": "Snímky neposkytli rozhodujúcu číselnú zmenu detail-only kurzu.",
}
_MISSING_EVIDENCE_LIVE = {
    **_MISSING_EVIDENCE,
    "OVERVIEW_BINDING_INCOMPLETE": "Chýba úplné viazanie LIVE prehľadovej karty, generácie, cesty alebo inštancie.",
    "UO_SOURCE_NOT_VERIFIED": "UO nemá doloženú zhodnú cestu LIVE prehľadovej karty, generáciu alebo skoršie metadáta svojho socketu; nezapočítalo sa.",
    "SOCKET_OPEN_NOT_OBSERVED": "Chýba zachytenie vytvorenia WebSocketu LIVE prehľadovej karty.",
    "SOCKET_HANDSHAKE_NOT_OBSERVED": "Chýba prijatý Engine.IO handshake socketu LIVE prehľadovej karty; pokus o spojenie nestačí.",
    "TARGET_UO_NOT_OBSERVED": "Po zatvorení detailu neprišlo oprávnené prehľadové UO tohto zápasu.",
}


def _missing_evidence(mode: str) -> dict:
    return _MISSING_EVIDENCE if mode == "prematch" else _MISSING_EVIDENCE_LIVE


def _subscription_evidence(source_rows: list[dict], bound: dict, match_id: int | None,
                           binding: dict | None, closed_row: dict | None, end_row: dict | None,
                           instance: str | None, observed_uo: int, broken: bool,
                           mode: str = "prematch") -> dict:
    """Oddelené natívne dôkazy: prijatý connect, odoslaný ODDS JOIN a skutočné UO."""
    cfg = _MODES[mode]
    namespace = f"MID{match_id}sk" if match_id is not None else None
    sockets: dict[str, dict] = {}
    starts = []
    sequence_numbers: set[int] = set()
    for row in source_rows:
        if (not _matches_bound_source(row, bound, instance, mode)
                or (end_row is not None and _in_window(row, end_row, None))):
            continue
        message = row["message"]
        if row["kind"] == "measure_start":
            starts.append(row)
            continue
        if row["kind"] == "_sequence":
            seq = _pos_int(message.get("seq"))
            if seq is not None:
                sequence_numbers.add(seq)
            continue
        socket = _text(message.get("socket"))
        if socket is None or row["kind"] not in (cfg["socket"], "ns_seen", "ns_join"):
            continue
        item = sockets.setdefault(socket, {
            "socket_id": socket, "opened_at": None, "handshake_at": None,
            "namespace_connect_at": None, "join_room_odds_at": None, "last_activity_at": None,
            "namespace_connected": None, "join_room_odds_requested": None, "active": None})
        if row["kind"] == cfg["socket"]:
            state = message.get("state")
            if state == "open":
                item["opened_at"] = row["key_at"]
                item["active"] = True
            elif state == "handshake":
                item["handshake_at"] = row["key_at"]
                item["active"] = True
            elif state in ("closed", "error"):
                item["active"] = False
                item["namespace_connected"] = False
                item["join_room_odds_requested"] = False
            if state in ("handshake", "ping"):
                item["last_activity_at"] = row["key_at"]
            continue
        if message.get("namespace") != namespace:
            continue
        if row["kind"] == "ns_seen":
            if message.get("kind") == "connect" and message.get("direction") == "received":
                item["namespace_connected"] = True
                item["namespace_connect_at"] = row["key_at"]
            elif message.get("kind") == "disconnect":
                item["namespace_connected"] = False
                item["join_room_odds_requested"] = False
        elif message.get("room") == "ODDS":
            if message.get("event") == "JOIN_ROOM":
                item["join_room_odds_requested"] = True
                item["join_room_odds_at"] = row["key_at"]
            elif message.get("event") == "LEAVE_ROOM":
                item["join_room_odds_requested"] = False

    capture_start = starts[-1] if starts else None
    first_seq = _pos_int(capture_start["message"].get("seq")) if capture_start else None
    last_seq = _pos_int(end_row["message"].get("seq")) if end_row else None
    if last_seq is not None:
        sequence_numbers.add(last_seq)  # skutočná prijatá pm_window_end, nie vymyslený receipt
    audited = ([seq for seq in sequence_numbers if first_seq <= seq <= last_seq]
               if first_seq is not None and last_seq is not None and last_seq >= first_seq else [])
    sequence_complete = (bool(audited) and len(audited) == last_seq - first_seq + 1)
    active = [item for item in sockets.values() if item["active"] is not False]
    captured = (binding is not None and binding.get(cfg["capture_field"]) is True
                and end_row is not None and _int(end_row["message"].get("measure_dropped")) == 0
                and bool(active) and capture_start is not None and sequence_complete and not broken
                and all(item["opened_at"] is not None and item["handshake_at"] is not None
                        and capture_start["key_at"] <= item["opened_at"] for item in active))
    paired = any(item["namespace_connected"] is True
                 and item["join_room_odds_requested"] is True for item in active)
    connected = any(item["namespace_connected"] is True for item in active)
    requested = any(item["join_room_odds_requested"] is True for item in active)
    activity = (observed_uo > 0 or (closed_row is not None and any(
        item["namespace_connected"] is True and item["join_room_odds_requested"] is True
        and item["last_activity_at"] is not None and item["last_activity_at"] >= closed_row["key_at"]
        for item in active)))
    missing = []
    if instance is None:
        missing.append("CLIENT_INSTANCE_NOT_OBSERVED")
    if not sequence_complete:
        missing.append("SUBSCRIPTION_CAPTURE_SEQUENCE_INCOMPLETE")
    if not captured:
        missing.append("CAPTURE_COMPLETENESS_NOT_ESTABLISHED")
    if not any(item["opened_at"] is not None for item in active):
        missing.append("SOCKET_OPEN_NOT_OBSERVED")
    if not any(item["handshake_at"] is not None for item in active):
        missing.append("SOCKET_HANDSHAKE_NOT_OBSERVED")
    if not activity:
        missing.append("SOCKET_ACTIVITY_NOT_OBSERVED")
    if not connected:
        missing.append("MID_CONNECT_NOT_OBSERVED")
    if not paired:
        missing.append("ODDS_JOIN_NOT_OBSERVED")
    if not observed_uo:
        missing.append("TARGET_UO_NOT_OBSERVED")
    if observed_uo:
        status = "OBSERVED_UPDATES"
    elif paired:
        status = "REQUESTED"
    elif captured:
        status = "NO_SUBSCRIPTION"
    else:
        status = "UNKNOWN"
    return {"namespace": namespace, "status": status,
            "namespace_connected": True if connected else (False if captured else None),
            "join_room_odds_requested": True if requested else (False if captured else None),
            "observed_uo_messages": observed_uo, "capture_complete": captured, "window_activity": activity,
            "sockets": sorted(sockets.values(), key=lambda item: item["socket_id"]),
            "missing_evidence": missing, "reasons": [_missing_evidence(mode)[code] for code in missing]}


def _export_row(row: dict) -> dict:
    """Pôvodná správa alebo výslovné potvrdenie prijatej seq bez cudzieho payloadu."""
    exported = {"received_at": row.get("received_at"),
                "channel": row["channel"],
                "client": {"instance": row.get("instance")},
                "source": dict(row["source"])}
    if row["kind"] == "_sequence":
        exported["channel"] = "measure_receipt"
        exported["receipt"] = dict(row["message"])
    else:
        exported["message"] = row["message"]
    return exported


class _Experiment:
    __slots__ = ("experiment_id", "messages", "problems", "mode", "mode_conflict")

    def __init__(self, experiment_id: str) -> None:
        self.experiment_id = experiment_id
        self.messages: list[dict] = []
        self.problems: list[str] = []
        self.mode: str | None = None
        self.mode_conflict = False

    def first_key(self) -> float:
        keys = [row["key_at"] for row in self.messages]
        return min(keys) if keys else 0.0


class MatchExperimentStore:
    """Zber surových riadkov a vyhodnotenie PRE-MATCH aj LIVE experimentov.

    ``observe`` nikdy nevyhadzuje výnimku a nič nemení na vstupe; ``results`` je deterministické
    a nezávislé od poradia doručenia (rozhoduje čas zachytenia ``at`` a explicitné značky).
    """

    def __init__(self) -> None:
        self._experiments: dict[str, _Experiment] = {}
        self._source_rows: dict[tuple, list[dict]] = {}
        self._by_tab: dict[tuple, set[int]] = {}
        # None chráni rozbehnutý zber; číslo je najskoršia hranica zavretia detailu.
        self._listing_cutoff: dict[tuple, float | None] = {}
        self._order = 0

    # ------------------------------------------------------------------ zber
    def observe(self, source: dict, message: dict, *, channel: str = "measure",
                received_at: float | None = None, instance: str | None = None) -> None:
        """Zapíše jednu prijatú správu; poškodené vstupy sa iba zaznamenajú."""
        try:
            self._observe(source, message, channel=channel, received_at=received_at,
                          instance=instance)
        except Exception as error:                     # diagnostika nesmie zhodiť zber
            experiment_id = _text(message.get("experiment_id")) if isinstance(message, dict) else None
            experiment = self._experiments.get(experiment_id) if experiment_id else None
            if experiment is not None:
                experiment.problems.append(f"vnútorná chyba spracovania správy "
                                           f"{message.get('type')!r}: {type(error).__name__}")

    def _observe(self, source: dict, message: dict, *, channel: str,
                 received_at: float | None, instance: str | None) -> None:
        if not isinstance(message, dict):
            return
        kind = message.get("type")
        if not isinstance(kind, str) or not kind:
            return
        chan = channel if isinstance(channel, str) and channel else "live"
        instance = _text(instance)
        received = _num(received_at)
        at = _num(message.get("at"))
        key_at = at if at is not None else (received if received is not None else 0.0)
        identity = _source_identity(source)
        self._order += 1
        order = self._order
        if chan == "measure":
            self._store_source_row(identity, instance, chan, "_sequence",
                                   {"seq": message.get("seq"), "at": at}, key_at, order, received)
        if kind == "live_socket":                       # zdrojová stopa bez experiment_id
            self._store_source_row(identity, instance, chan, kind, message, key_at, order, received)
            return
        if kind.startswith("pm_") or kind.startswith("live_"):
            experiment_id = _text(message.get("experiment_id"))
            if experiment_id is not None:
                experiment = self._experiments.get(experiment_id)
                if experiment is None:
                    experiment = _Experiment(experiment_id)
                    self._experiments[experiment_id] = experiment
                self._note_mode(experiment, kind)
                stored = copy.copy(message)
                if kind in ("pm_snapshot", "live_snapshot") and "body" in stored:
                    stored["body"] = copy.deepcopy(message.get("body"))
                experiment.messages.append({"order": order, "at": at, "key_at": key_at,
                                            "received_at": received, "channel": chan, "kind": kind,
                                            "instance": instance, "source": identity,
                                            "message": stored})
                if kind == "live_start":
                    source_key = self._source_key(instance, identity)
                    if source_key is not None:
                        self._listing_cutoff.setdefault(source_key, None)
                if kind in ("live_detail_closed", "live_window_end"):
                    self._freeze_live_listing(experiment, identity, instance, key_at)
                return
            if kind == "pm_socket":                       # zdrojová stopa bez experiment_id
                self._store_source_row(identity, instance, chan, kind, message, key_at, order, received)
            return
        self._store_source_row(identity, instance, chan, kind, message, key_at, order, received)

    @staticmethod
    def _note_mode(experiment: _Experiment, kind: str) -> None:
        """Režim sa určuje z typu značky; miešanie režimov v experimente je protidôkaz."""
        mode = "prematch" if kind.startswith("pm_") else "live"
        if experiment.mode is None:
            experiment.mode = mode
        elif experiment.mode != mode:
            experiment.mode_conflict = True

    def _freeze_live_listing(self, experiment: _Experiment, identity: dict,
                             instance: str | None, key_at: float) -> None:
        """Po fyzickom zavretí detailu sa nové udalosti prehľadu už nedržia v pamäti."""
        keys = [self._source_key(instance, identity)]
        for row in experiment.messages:
            if row["kind"] == "live_start":
                keys.append(self._source_key(row["instance"], row["source"]))
                break
        for key in keys:
            if key is not None:
                previous = self._listing_cutoff.get(key)
                if previous is None or key_at < previous:
                    self._listing_cutoff[key] = key_at
                cutoff = self._listing_cutoff[key]
                rows = self._source_rows.get(key)
                if rows is not None:
                    rows[:] = [row for row in rows if row["kind"] not in ("rest", "ws_event")
                               or row["key_at"] <= cutoff]

    @staticmethod
    def _source_key(instance: str | None, identity: dict) -> tuple | None:
        tab_id, generation = identity.get("tab_id"), identity.get("generation")
        if tab_id is None or generation is None:
            return None
        return (instance or "", tab_id, generation)

    def observe_receipt(self, source: dict, receipt: dict, *,
                        received_at: float | None = None, instance: str | None = None) -> None:
        """Len exportovaný fakt prijatia meracej seq; nevytvára správu ani cenovú udalosť."""
        if not isinstance(receipt, dict) or _int(receipt.get("seq")) is None:
            return
        received, at = _num(received_at), _num(receipt.get("at"))
        key_at = at if at is not None else (received if received is not None else 0.0)
        self._order += 1
        self._store_source_row(_source_identity(source), _text(instance), "measure", "_sequence",
                               {"seq": receipt["seq"], "at": at}, key_at, self._order, received)

    def _store_source_row(self, identity: dict, instance: str | None, channel: str, kind: str,
                          message: dict, key_at: float, order: int,
                          received: float | None = None) -> None:
        mode = identity.get("mode")
        if mode not in ("prematch", "live"):            # LIVE aj PRE-MATCH zdroje nesú experiment
            return
        tab_id, generation = identity.get("tab_id"), identity.get("generation")
        if tab_id is None or generation is None:
            return
        listing = False
        if kind == "rest":
            if message.get("endpoint") not in (_LIST_ENDPOINTS if mode == "prematch"
                                               else _LIVE_LIST_ENDPOINTS):
                return
            listing = mode == "live"
        elif kind == "ws_event":
            if mode != "live" or not _live_listing_frame(message.get("frame")):
                return
            listing = True
        elif kind == "pm_socket":
            if mode != "prematch":
                return
        elif kind == "live_socket":
            if mode != "live":
                return
        elif channel == "measure":
            if kind not in _MEASURE_KINDS:
                return
        elif kind not in _LIVE_KINDS:
            return
        source_key = (instance or "", tab_id, generation)
        if (kind == "live_socket" and message.get("state") == "capture_start"
                and source_key in self._listing_cutoff):
            # Nové explicitné načítanie musí dostať vlastný zoznam; staré riadky ostávajú
            # pre už skončený experiment a jeho pôvodnú časovú hranicu.
            self._listing_cutoff[source_key] = None
        if not self._experiments:
            # Pri vypnutom/nepoužitom meraní nezhromažďuj celý prevádzkový heartbeat/REST log.
            for old_key in list(self._source_rows):
                if (old_key[0] != source_key[0] or (old_key[1] == tab_id and old_key[2] != generation)
                        or (kind == "detached" and old_key == source_key)):
                    del self._source_rows[old_key]
                    tab_key = old_key[:2]
                    self._by_tab[tab_key].discard(old_key[2])
                    if not self._by_tab[tab_key]:
                        del self._by_tab[tab_key]
            if kind == "detached":
                return
        stored = copy.copy(message)
        if kind == "rest" and isinstance(message.get("body"), dict):
            stored["body"] = copy.deepcopy(message.get("body"))
        elif kind in ("rest_measure", "ws_test"):
            stored.pop("body", None)                   # veľké LM telá tu netreba
        row = {"order": order, "key_at": key_at, "received_at": received, "channel": channel,
               "kind": kind, "instance": instance, "source": identity, "message": stored}
        rows = self._source_rows.setdefault(source_key, [])
        if listing:
            if not self._keep_listing_row(rows, row, message, kind, source_key):
                return
        elif not self._experiments:
            if kind == "_sequence":
                receipts = [previous for previous in rows if previous["kind"] == "_sequence"]
                if len(receipts) >= _MAX_PRETEST_RECEIPTS:
                    rows.remove(min(receipts, key=_row_key))
            else:
                cache_key = (kind, message.get("endpoint"))
                if kind in ("pm_socket", "live_socket", "ns_seen", "ns_join"):
                    cache_key = (kind, message.get("socket"), message.get("namespace"),
                                 message.get("state"), message.get("direction"), message.get("kind"),
                                 message.get("event"), message.get("room"))
                if kind == "rest" and message.get("endpoint") == "offer" and isinstance(message.get("body"), dict):
                    try:
                        # Stránka/rozsah musia byť rovnaké ako v bežnom parseri ponuky.
                        cache_key = (kind, _parse_offer(message["body"], key_at, message.get("request_path") or "")[0])
                    except (ValueError, TypeError):
                        cache_key = (kind, "invalid-offer")
                row["cache_key"] = cache_key
                if any(previous.get("cache_key") == cache_key and _before(row, previous) for previous in rows):
                    return
                rows[:] = [previous for previous in rows if previous.get("cache_key") != cache_key]
        rows.append(row)
        self._by_tab.setdefault((instance or "", tab_id), set()).add(generation)

    def _keep_listing_row(self, rows: list[dict], row: dict, message: dict, kind: str,
                          source_key: tuple) -> bool:
        """Pred experimentom drž najnovšie snímky; počas neho chráň pôvodný prefix.

        Po fyzickom zavretí detailu už novšie REST ani WS nemôžu prepísať históriu
        použitú na klasifikáciu detail-only. Neskoré doručenie značky hranicu spätne zúži.
        """
        cutoff = self._listing_cutoff.get(source_key)
        if cutoff is not None and row["key_at"] > cutoff:
            return False
        if kind == "rest" and source_key not in self._listing_cutoff:
            endpoint = message.get("endpoint")
            previous_rows = [previous for previous in rows
                             if previous["kind"] == "rest"
                             and previous["message"].get("endpoint") == endpoint]
            if any(_before(row, previous) for previous in previous_rows):
                return False        # staršia snímka neprepíše novšiu pred registráciou
            rows[:] = [previous for previous in rows if previous not in previous_rows]
        events = [previous for previous in rows if previous["kind"] == "ws_event"]
        while len(events) >= _MAX_LIVE_LISTING_EVENTS:
            oldest = min(events, key=_row_key)
            rows.remove(oldest)
            events.remove(oldest)
        return True

    # ------------------------------------------------------------------ výsledky
    def results(self) -> list[dict]:
        """Deterministický zoznam výsledkov v poradí prvého zachytenia."""
        experiments = sorted(self._experiments.values(),
                             key=lambda item: (item.first_key(), item.experiment_id))
        results: list[dict] = []
        for experiment in experiments:
            try:
                results.append(self._build(experiment))
            except Exception as error:                  # report musí dostať použiteľný výsledok
                results.append(self._failed_result(experiment, error))
        return results

    def result(self, experiment_id: str) -> dict | None:
        """Výsledok jedného experimentu rovnakým analyzátorom, alebo ``None``."""
        experiment = self._experiments.get(experiment_id)
        if experiment is None:
            return None
        try:
            return self._build(experiment)
        except Exception as error:                      # report musí dostať použiteľný výsledok
            return self._failed_result(experiment, error)

    def _referenced_tabs(self, messages: list[dict]) -> set[int]:
        """Karty, ktorých kontextové riadky patria k tomuto experimentu (rovnako ako v ``_build``)."""
        bound_tab = detail_tab = None
        for row in messages:
            if row["kind"] in ("pm_start", "live_start"):
                bound_tab = _pos_int(row["message"].get("sport_tab_id"))
                if bound_tab is None:
                    bound_tab = _pos_int(row["message"].get("overview_tab_id"))
                detail_tab = _pos_int(row["message"].get("detail_tab_id"))
                break
        tabs: set[int] = {tab for tab in (bound_tab, detail_tab) if tab is not None}
        for row in messages:
            if row["kind"] in ("pm_detail_open", "live_detail_open"):
                tab = _pos_int(row["message"].get("detail_tab_id"))
                if tab is not None and tab != detail_tab:
                    tabs.add(tab)
            elif row["kind"] in ("pm_snapshot", "live_snapshot"):
                tab = _pos_int(row["source"].get("tab_id"))
                if tab is not None and tab != detail_tab:
                    tabs.add(tab)
        return tabs

    def export_record(self, experiment_id: str) -> list[dict]:
        """Verný záznam experimentu v pôvodnom poradí prijatia.

        Obsahuje prijaté správy tohto experimentu a autentický kontext kariet.
        Vynechaný cudzí payload nahrádza samostatný ``measure_receipt``: skutočná seq/čas
        prijatia, nie syntetická wire správa. Interné ``_sequence``/``order`` sa neexportujú.
        """
        experiment = self._experiments.get(experiment_id)
        if experiment is None:
            raise KeyError(experiment_id)
        messages = sorted(experiment.messages, key=lambda row: row["order"])
        start_kind = _MODES[experiment.mode or "prematch"]["start"]
        match_id = next((_pos_int(row["message"].get("match_id")) for row in messages
                         if row["kind"] == start_kind), None)
        referenced = self._referenced_tabs(messages)
        skip = ("rest_measure",) if experiment.mode == "live" else ("rest_measure", "ws_test")
        rows = {row["order"]: row for row in messages}
        receipts = {}
        for (instance_key, tab), generations in self._by_tab.items():
            if tab not in referenced:
                continue
            for generation in sorted(generations):
                for row in self._source_rows.get((instance_key, tab, generation), []):
                    if row["kind"] == "_sequence":
                        if _int(row["message"].get("seq")) is not None:
                            receipts[row["order"]] = row
                    elif row["kind"] not in skip:
                        if (row["kind"] == "ws_test"
                                and _pos_int(row["message"].get("match_id")) != match_id):
                            continue  # cudzia LM cena nepatrí do tohto experimentu; zostane receipt
                        rows.setdefault(row["order"], row)
        for order, row in receipts.items():
            rows.setdefault(order, row)  # plná pôvodná správa má prednosť; seq sa nezdvojuje
        return [_export_row(rows[order]) for order in sorted(rows)]

    def _failed_result(self, experiment: _Experiment, error: Exception) -> dict:
        mode = experiment.mode or "prematch"
        summary = dict.fromkeys((
            "baseline_opps", "final_opps", "changed_opps", "covered_changes", "uncovered_changes",
            "all_prices_match", "all_states_match", "availability_changed_opps",
            "detail_only_opps", "detail_only_changed", "detail_only_covered",
            "detail_only_price_changed", "detail_only_missed", "sport_uo_messages",
            "sport_uo_entries", "ignored_detail_uo_messages", "ignored_other_uo_messages",
            "ignored_outside_window_uo_messages", "warmup_uo_messages", "warmup_uo_entries",
            "ignored_malformed_uo_messages", "mismatched_opps", "uo_entries_outside_snapshots"))
        if mode == "live":
            summary["observed_lm_messages"] = None
        result = {
            "experiment_id": experiment.experiment_id, "match_id": None, "mode": mode,
            "instance": None,
            "baseline": None, "final": None,
            "interval": {"closed_at": None, "end_at": None, "seconds": None,
                         "ended_explicitly": False, "control_gap_seconds": None},
            "outcome": "INVALID_EVIDENCE",
            "summary": summary,
            "sources": [], "opportunities": [], "markets": [],
            "continuity": {"proven": False, "status": "UNKNOWN",
                           "reasons": ["analýzu nebolo možné dokončiť"],
                           "missing_evidence": ["ANALYSIS_FAILED"],
                           "diagnostics": [f"Analýza zlyhala: {type(error).__name__}: {error}"]},
            "limitations": _unique([_BASE_LIMITATION,
                                     f"Analýza zlyhala: {type(error).__name__}: {error}"]
                                    + [f"Interná chyba merania: {item}" for item in experiment.problems]),
        }
        result[_MODES[mode]["source_key"]] = {"tab_id": None, "path": None, "generation": None}
        return result

    def _build(self, experiment: _Experiment) -> dict:
        mode = experiment.mode or "prematch"
        cfg = _MODES[mode]
        labels = _mode_labels(mode)
        messages = _causal_rows(experiment.messages)
        start = next((row for row in messages if row["kind"] == cfg["start"]), None)
        if mode == "live" and start is not None and start["message"].get("mechanism") == "lmjpid":
            from .lmjpid import build_experiment
            problems = list(experiment.problems)
            if experiment.mode_conflict:
                problems.append("V jednom experimente sa zmiešali LIVE a PRE-MATCH značky.")
            return build_experiment(experiment.experiment_id,
                                    self.export_record(experiment.experiment_id), problems=problems)
        problems: list[str] = []
        invalid: list[str] = []
        breaks: list[str] = []
        limitations: list[str] = []

        # --- viazanie a explicitné značky -------------------------------------
        binding = None
        binding_conflict = False
        for row in messages:
            if row["kind"] != cfg["start"]:
                continue
            candidate = {
                "tab_id": _pos_int(row["message"].get(cfg["tab_field"])),
                "path": _text(row["message"].get(cfg["path_field"])),
                "generation": _pos_int(row["message"].get(cfg["gen_field"])),
                "detail_tab_id": _pos_int(row["message"].get("detail_tab_id")),
                "match_id": _int(row["message"].get("match_id")),
            }
            if binding is None:
                binding = (candidate, row)
            elif candidate != binding[0]:
                binding_conflict = True
        match_id = binding[0]["match_id"] if binding else None
        if match_id is None:
            for row in messages:
                candidate = _int(row["message"].get("match_id"))
                if candidate is not None:
                    match_id = candidate
                    break
        bound = {"tab_id": None, "path": None, "generation": None}
        detail_tab = None
        start_at = None
        binding_ok = False
        if binding is not None:
            candidate, row = binding
            bound = {"tab_id": candidate["tab_id"], "path": candidate["path"],
                     "generation": candidate["generation"]}
            detail_tab = candidate["detail_tab_id"]
            start_at = row["key_at"]
            binding_ok = (candidate["detail_tab_id"] is not None and match_id is not None
                          and _matches_bound_source(row, bound, row["instance"], mode))
        if binding_conflict:
            invalid.append(f"protichodné viazanie {cfg['start']}")
        if experiment.mode_conflict:
            invalid.append("experiment mieša režimy pm_*/live_*")
        if binding is not None and binding[1]["instance"] is None:
            invalid.append(f"{cfg['start']} nemá doloženú inštanciu rozšírenia")

        # --- zavretie detailu a koniec intervalu -------------------------------
        closed_at = None
        end_at = None
        closed_row = end_row = None
        for row in messages:
            if row["kind"] == cfg["closed"]:
                close_tab = _pos_int(row["message"].get("detail_tab_id"))
                if closed_at is None:
                    if detail_tab is not None and close_tab is not None and close_tab != detail_tab:
                        invalid.append(f"zavretie inej karty ({close_tab}) než počiatočný detail "
                                       f"({detail_tab})")
                    else:
                        closed_at = row["key_at"]
                        closed_row = row
                elif close_tab is not None and detail_tab is not None and close_tab != detail_tab:
                    invalid.append(f"ďalšie zavretie inej karty ({close_tab})")
            elif row["kind"] == cfg["window_end"] and end_at is None:
                end_at = row["key_at"]
                end_row = row
        if end_at is not None and closed_at is None:
            invalid.append("explicitný koniec intervalu bez zavretého počiatočného detailu")
        if closed_at is not None and start_at is not None and closed_at < start_at:
            invalid.append("detail zavretý pred začiatkom experimentu")
        if end_at is not None and closed_at is not None and end_at < closed_at:
            invalid.append("koniec intervalu pred zavretím detailu")

        # --- kontrolné karty a pozastavenie ------------------------------------
        control_tabs: set[int] = set()
        for row in messages:
            if row["kind"] != cfg["detail_open"]:
                continue
            control_tab = _pos_int(row["message"].get("detail_tab_id"))
            if control_tab is None or control_tab == detail_tab:
                continue
            control_tabs.add(control_tab)
            if end_at is None or row["key_at"] < end_at:
                invalid.append("kontrolný detail otvorený pred explicitným ukončením intervalu")
        abort_reason = None
        for row in messages:
            if row["kind"] != cfg["pause"]:
                continue
            reason = _text(row["message"].get("reason")) or "bez uvedeného dôvodu"
            if end_at is not None and row["key_at"] >= end_at:
                problems.append(f"{cfg['pause']} po skončení okna ({reason}) – okno ostáva ako pozorované")
            else:
                if abort_reason is None:
                    abort_reason = reason
                breaks.append(f"experiment pozastavený: {reason}")

        # --- snímky detailu ----------------------------------------------------
        snapshot_rows = [row for row in messages if row["kind"] == cfg["snapshot"]]
        observed_tabs = set(control_tabs)
        for row in snapshot_rows:
            snapshot_tab = _pos_int(row["source"].get("tab_id"))
            if snapshot_tab is not None and snapshot_tab != detail_tab:
                observed_tabs.add(snapshot_tab)
        referenced = {tab for tab in (bound.get("tab_id"), detail_tab) if tab is not None}
        referenced |= observed_tabs
        source_rows: list[dict] = []
        for (instance_key, tab), generations in self._by_tab.items():
            if tab not in referenced:
                continue
            for generation in sorted(generations):
                source_rows.extend(self._source_rows.get((instance_key, tab, generation), []))
        source_rows = _causal_rows(source_rows)
        events = _causal_rows(messages + source_rows)

        def usable_body(message: dict) -> bool:
            if mode == "prematch":
                return isinstance(message.get("body"), dict)
            return _detail_node(mode, message.get("body")) is not None

        baseline = None
        baseline_row = None
        if binding_ok:
            candidates = []
            for row in snapshot_rows:
                message = row["message"]
                if _pos_int(row["source"].get("tab_id")) != detail_tab:
                    continue
                if message.get("status") != 200:
                    problems.append(f"úvodná snímka s HTTP {message.get('status')} sa neuznáva")
                    continue
                if mode == "live" and not _live_request_ok(message.get("request_path"), match_id):
                    problems.append("úvodná snímka nevznikla z presnej požiadavky detailu "
                                    "tohto zápasu")
                    continue
                if mode == "live" and _text(message.get("error")) is not None:
                    problems.append("úvodná snímka hlási chybu čítania tela")
                    continue
                node = _detail_node(mode, message.get("body"))
                if node is None or _int(node.get("id")) is None:
                    problems.append("úvodná snímka bez použiteľného natívneho tela sa neuznáva")
                    continue
                if _int(node.get("id")) != match_id:
                    problems.append("úvodná snímka je pre iný zápas")
                    continue
                requested = _num(message.get("started_at"), row["key_at"])
                if closed_at is not None and (requested > closed_at or row["key_at"] > closed_at):
                    problems.append("oneskorená úvodná snímka (vyžiadaná po zavretí detailu) "
                                    "sa neuznáva")
                    continue
                candidates.append(row)
            if candidates:
                baseline_row = _causal_rows(candidates)[-1]
                baseline = _snapshot_dict(baseline_row, mode)

        final = None
        if binding_ok and end_at is not None:
            candidates = []
            for row in snapshot_rows:
                message = row["message"]
                tab = _pos_int(row["source"].get("tab_id"))
                if tab is None or tab == detail_tab:
                    if tab == detail_tab:
                        requested = _num(message.get("started_at"), row["key_at"])
                        if (requested is not None and requested >= end_at
                                and message.get("status") == 200 and usable_body(message)):
                            problems.append("kontrolná snímka znovuotvoreného pôvodného detailu "
                                            "sa neuznáva (žiada sa nová karta)")
                    continue
                if message.get("status") != 200:
                    problems.append(f"kontrolná snímka s HTTP {message.get('status')} sa neuznáva")
                    continue
                if mode == "live" and not _live_request_ok(message.get("request_path"), match_id):
                    problems.append("kontrolná snímka nevznikla z presnej požiadavky detailu "
                                    "tohto zápasu")
                    continue
                if mode == "live" and _text(message.get("error")) is not None:
                    problems.append("kontrolná snímka hlási chybu čítania tela")
                    continue
                node = _detail_node(mode, message.get("body"))
                if node is None:
                    problems.append(f"kontrolná snímka s HTTP {message.get('status')} sa neuznáva")
                    continue
                if _int(node.get("id")) != match_id:
                    problems.append("kontrolná snímka je pre iný zápas")
                    continue
                requested = _num(message.get("started_at"), row["key_at"])
                if requested is None or requested < end_at or row["key_at"] < end_at:
                    problems.append("kontrolná snímka vyžiadaná pred koncom intervalu sa neuznáva")
                    continue
                candidates.append(row)
            if candidates:
                chosen = _causal_rows(candidates)[0]
                final = _snapshot_dict(chosen, mode)
                if _pos_int(chosen["source"].get("tab_id")) not in control_tabs:
                    problems.append(f"kontrolná karta nebola ohlásená značkou {cfg['detail_open']}; "
                                    "prijatá podľa identity detailového requestu")
        if binding_ok and end_at is None and closed_at is not None:
            for row in snapshot_rows:
                snapshot_tab = _pos_int(row["source"].get("tab_id"))
                if snapshot_tab is not None and snapshot_tab != detail_tab and row["key_at"] >= closed_at:
                    invalid.append("kontrolná snímka nového detailu pred explicitným koncom "
                                   "intervalu")
                    break
        if binding_ok and baseline is None and closed_at is not None:
            invalid.append("detail zavretý bez použiteľnej úvodnej snímky")

        # --- UO: warmup, okno a predikcia --------------------------------------
        warmup_odds: dict[int, float | None] = {}
        predicted: dict[int, float | None] = {}
        warmup_enabled: dict[int, bool] = {}
        predicted_enabled: dict[int, bool] = {}
        counters = {"sport_msgs": 0, "sport_entries": 0, "detail_msgs": 0, "other_msgs": 0,
                    "outside_msgs": 0, "malformed_msgs": 0, "warmup_msgs": 0,
                    "warmup_entries": 0}
        uo_entry_opps: list[int] = []
        source_stats: dict[tuple, dict] = {}
        unverified_sport_uo = False
        bound_instance = binding[1]["instance"] if binding else None
        bound_socket_rows = [
            row for row in source_rows
            if row["kind"] in (cfg["socket"], "ns_seen", "ns_join")
            and _text(row["message"].get("socket")) is not None
            and _matches_bound_source(row, bound, bound_instance, mode)]
        socket_cursor = 0
        known_bound_sockets: set[str] = set()

        def stats_for(tab, socket, namespace):
            key = (tab, socket, namespace)
            entry = source_stats.get(key)
            if entry is None:
                entry = {"tab_id": tab, "socket_id": socket, "namespace": namespace,
                         "eligible_messages": 0, "eligible_entries": 0, "excluded_messages": 0}
                source_stats[key] = entry
            return entry

        for row in messages:
            if row["kind"] != cfg["uo"]:
                continue
            message = row["message"]
            frame = message.get("frame")
            entries = parse_uo_entries(frame) if isinstance(frame, str) else None
            if entries is None:
                counters["malformed_msgs"] += 1
                problems.append(f"nečitateľný rám {cfg['uo']} sa nehodnotí")
                continue
            tab = _pos_int(row["source"].get("tab_id"))
            socket = _text(message.get("socket"))
            namespace = _text(message.get("namespace"))
            key = row["key_at"]
            field_match = _int(message.get("match_id"))
            expected_namespace = f"MID{match_id}sk"
            mid_ok = (namespace == expected_namespace and frame.startswith(f"42/{expected_namespace},")
                      and field_match in (None, match_id) and bound_instance is not None
                      and row["instance"] == bound_instance)
            bound_ok = _matches_bound_source(row, bound, bound_instance, mode)
            inside_window = _in_window(row, closed_row, end_row)
            uo_entry_opps.extend(item["opp_id"] for item in entries)
            if bound_ok:
                while socket_cursor < len(bound_socket_rows) and not _before(row, bound_socket_rows[socket_cursor]):
                    known_bound_sockets.add(bound_socket_rows[socket_cursor]["message"]["socket"])
                    socket_cursor += 1
            socket_ok = socket is not None and socket in known_bound_sockets
            if inside_window and mid_ok and tab == bound.get("tab_id") and not (bound_ok and socket_ok):
                unverified_sport_uo = True
            if inside_window and bound_ok and mid_ok and socket_ok:
                stats = stats_for(tab, socket, namespace)
                stats["eligible_messages"] += 1
                stats["eligible_entries"] += len(entries)
                counters["sport_msgs"] += 1
                counters["sport_entries"] += len(entries)
                for item in entries:
                    if item["odd"] is not None or item.get("odd_is_null"):
                        predicted[item["opp_id"]] = _odd(item["odd"])
                    if "betting_enabled" in item:
                        predicted_enabled[item["opp_id"]] = item["betting_enabled"]
                continue
            stats = stats_for(tab, socket, namespace)
            stats["excluded_messages"] += 1
            if not inside_window:
                counters["outside_msgs"] += 1
                if (_in_window(row, baseline_row, closed_row) and mid_ok and socket is not None
                        and ((bound_ok and socket_ok) or (tab is not None and tab == detail_tab))):
                    counters["warmup_msgs"] += 1
                    counters["warmup_entries"] += len(entries)
                    for item in entries:
                        if item["odd"] is not None or item.get("odd_is_null"):
                            warmup_odds[item["opp_id"]] = _odd(item["odd"])
                        if "betting_enabled" in item:
                            warmup_enabled[item["opp_id"]] = item["betting_enabled"]
            elif tab is not None and (tab == detail_tab or tab in control_tabs):
                counters["detail_msgs"] += 1
            else:
                counters["other_msgs"] += 1
        # --- porovnanie všetkých buniek, cien aj dostupnosti --------------------
        baseline_prices, baseline_dups = (_opportunity_map(_detail_node(mode, baseline["body"]))
                                          if baseline else ({}, 0))
        final_prices, final_dups = (_opportunity_map(_detail_node(mode, final["body"]))
                                    if final else ({}, 0))
        comparison_ready = baseline is not None and final is not None
        if baseline_dups:
            invalid.append(f"úvodná snímka má duplicitné oppId ({baseline_dups}×)")
        if final_dups:
            invalid.append(f"kontrolná snímka má duplicitné oppId ({final_dups}×)")
        list_known = False
        list_opps: set[int] = set()
        if baseline is not None and binding_ok and match_id is not None:
            if mode == "prematch":
                list_known, list_opps, list_problems = _list_opps(
                    source_rows, bound, baseline["at"], match_id, binding[1]["instance"])
                problems.extend(list_problems)
            else:
                list_known, list_opps = _live_listing(
                    source_rows, bound, baseline["at"], match_id, binding[1]["instance"], problems)
        if baseline is not None and not list_known:
            limitations.append(f"Chýba použiteľná zoznamová snímka ({cfg['list_label']}) "
                               "v čase úvodnej snímky: rozlíšenie detail-only je neznáme.")

        quotes: list[dict] = []
        market_index: dict[tuple, dict] = {}
        changed_total = covered_total = uncovered_total = mismatched_total = 0
        mismatch_unchanged = price_mismatches = availability_changes = 0
        for opp_id in sorted(set(baseline_prices) | set(final_prices)):
            base = baseline_prices.get(opp_id)
            fare = final_prices.get(opp_id)
            initial = base["odd"] if base else None
            interval_initial = warmup_odds.get(opp_id, initial)
            final_odd = fare["odd"] if fare else None
            predicted_odd = predicted.get(opp_id, interval_initial)
            structural = comparison_ready and (base is None or fare is None
                                               or base["event_id"] != fare["event_id"]
                                               or base["table_id"] != fare["table_id"])
            initial_enabled = base["betting_enabled"] if base else None
            interval_enabled = warmup_enabled.get(opp_id, initial_enabled)
            final_enabled = fare["betting_enabled"] if fare else None
            predicted_active = predicted_enabled.get(opp_id, interval_enabled)
            price_changed = _price_changed(interval_initial, final_odd) if comparison_ready else None
            availability_changed = ((base is None or fare is None or interval_enabled != final_enabled
                                     or (interval_initial is None) != (final_odd is None))
                                    if comparison_ready else None)
            changed = (price_changed or availability_changed or structural) if comparison_ready else None
            changed_since_baseline = ((_price_changed(initial, final_odd) or structural
                                       or initial_enabled != final_enabled)
                                      if comparison_ready else None)
            matched_price = (not structural and predicted_odd == final_odd) if comparison_ready else None
            matched = (matched_price and predicted_active == final_enabled) if comparison_ready else None
            covered = (bool(changed and matched)) if comparison_ready else None
            info = base if base is not None else fare
            quote = {"opp_id": opp_id, "event_id": info.get("event_id"),
                     "table_id": info.get("table_id"), "table_name": info.get("table_name"),
                     "box_id": info.get("box_id"), "box_name": info.get("box_name"),
                     "name": info.get("name"), "label": info.get("label"),
                     "initial_odd": initial, "interval_initial_odd": interval_initial,
                     "predicted_odd": predicted_odd, "final_odd": final_odd,
                     "initial_present": base is not None, "final_present": fare is not None if final else None,
                     "initial_betting_enabled": initial_enabled,
                     "interval_initial_betting_enabled": interval_enabled,
                     "predicted_betting_enabled": predicted_active, "final_betting_enabled": final_enabled,
                     "price_changed": price_changed, "availability_changed": availability_changed,
                     "detail_only": (opp_id not in list_opps) if list_known else None,
                     "changed": changed, "changed_since_baseline": changed_since_baseline,
                     "matched": matched, "covered_by_sport": covered,
                     "outcome": ("UNKNOWN" if not comparison_ready else
                                 "COVERED" if covered else "MISSED" if changed or not matched else "UNCHANGED"),
                     "reason": ((f"dostupnosť sa zmenila bez zodpovedajúceho {labels['uo_gen']}" if availability_changed
                                 and not matched and not structural else
                                 f"dostupnosť pokrylo explicitné {labels['uo']}" if availability_changed and covered else
                                 _quote_reason(structural, covered, changed, matched, predicted.get(opp_id),
                                               interval_initial, final_odd, changed_since_baseline, labels))
                                if comparison_ready else "bez oboch snímok sa drift nedá vyhodnotiť")}
            quotes.append(quote)
            market = market_index.get((quote["table_id"], quote["table_name"]))
            if market is None:
                market = {"table_id": quote["table_id"], "name": quote["table_name"],
                          "cells": 0, "changed": 0, "covered": 0, "uncovered": 0,
                          "mismatched": 0}
                market_index[(quote["table_id"], quote["table_name"])] = market
            market["cells"] += 1
            if availability_changed:
                availability_changes += 1
            if comparison_ready and not matched_price:
                price_mismatches += 1
            if changed:
                market["changed"] += 1
                changed_total += 1
            if covered:
                market["covered"] += 1
                covered_total += 1
            elif changed:
                market["uncovered"] += 1
                uncovered_total += 1
            if comparison_ready and not matched:
                market["mismatched"] += 1
                mismatched_total += 1
                if not changed:
                    mismatch_unchanged += 1
        if mismatch_unchanged:
            limitations.append(f"Nezhoda ceny bez pozorovanej zmeny: {mismatch_unchanged} "
                               "príležitostí (UO z okna nesúhlasí s konečnou hodnotou).")
        if counters["warmup_msgs"]:
            limitations.append("Pred zavretím detailu prišli UO aktualizácie (warmup); použité "
                               "iba ako počiatočný stav intervalu, nie ako dôkaz odberu "
                               f"{labels['short_gen']} v okne.")
        uo_outside = sum(1 for opp in uo_entry_opps
                         if opp not in baseline_prices and opp not in final_prices)
        if uo_outside:
            limitations.append(f"UO niesli {uo_outside} vstupov mimo úvodnej a konečnej snímky; "
                               "nedajú sa porovnať.")
        if list_known:
            detail_only_opps = sum(1 for quote in quotes if quote["detail_only"])
            detail_only_changed = sum(1 for quote in quotes if quote["changed"] and quote["detail_only"])
            detail_only_covered = sum(1 for quote in quotes if quote["covered_by_sport"] and quote["detail_only"])
            detail_only_price_changed = sum(
                1 for quote in quotes if quote["detail_only"] and quote["price_changed"]
                and quote["interval_initial_odd"] is not None and quote["final_odd"] is not None
                and quote["initial_present"] and quote["final_present"])
            detail_only_missed = sum(1 for quote in quotes if quote["detail_only"] and quote["outcome"] == "MISSED")
        else:
            detail_only_opps = detail_only_changed = detail_only_covered = None
            detail_only_price_changed = detail_only_missed = None
        if not comparison_ready:
            detail_only_changed = detail_only_covered = detail_only_price_changed = detail_only_missed = None
        # --- zdroje a socketové stavy ------------------------------------------
        socket_states: dict[tuple, list[dict]] = {}
        for row in source_rows:
            tab = _pos_int(row["source"].get("tab_id"))
            socket = _text(row["message"].get("socket"))
            if tab is None or socket is None:
                continue
            if (row["instance"] == bound_instance and row["kind"] in ("ns_seen", "ns_join")
                    and row["message"].get("namespace") == f"MID{match_id}sk"):
                stats_for(tab, socket, row["message"]["namespace"])
            if row["kind"] != cfg["socket"]:
                continue
            socket_states.setdefault((tab, socket), []).append(
                {"at": row["key_at"], "state": _text(row["message"].get("state"))})
        sources: list[dict] = []
        for (tab, socket, namespace), entry in source_stats.items():
            item = {"tab_id": tab, "socket_id": socket, "namespace": namespace,
                    "role": _role_for(tab, bound.get("tab_id"), detail_tab, control_tabs),
                    "sport_only_messages": entry["eligible_messages"],
                    "entries": entry["eligible_entries"],
                    "excluded_messages": entry["excluded_messages"]}
            states = socket_states.get((tab, socket))
            if states:
                item["socket_messages"] = len(states)
                item["states"] = [dict(state) for state in states]
            sources.append(item)
        for (tab, socket), states in socket_states.items():
            if any(key[0] == tab and key[1] == socket for key in source_stats):
                continue
            sources.append({"tab_id": tab, "socket_id": socket, "namespace": None,
                            "role": _role_for(tab, bound.get("tab_id"), detail_tab, control_tabs),
                            "sport_only_messages": 0, "entries": 0, "excluded_messages": 0,
                            "socket_messages": len(states),
                            "states": [dict(state) for state in states]})
        sources.sort(key=lambda item: (_ROLE_ORDER.get(item["role"], 3), item["tab_id"] or 0,
                                       item["socket_id"] or "", item["namespace"] or ""))
        # --- kontinuita: protidokazy v okne ------------------------------------
        primary_instance = binding[1]["instance"] if binding else None
        if primary_instance is None:
            primary_instance = next((row["instance"] for row in messages if row["instance"] is not None), None)
        restart_after = start_at if start_at is not None else float("-inf")

        def window_hit(row: dict) -> bool:
            return _in_window(row, closed_row, end_row)

        instance_note = False
        generation_note = False
        for row in events:
            kind = row["kind"]
            tab = _pos_int(row["source"].get("tab_id"))
            generation = _pos_int(row["source"].get("generation"))
            key = row["key_at"]
            if (row["instance"] is not None and primary_instance is not None
                    and row["instance"] != primary_instance and key >= restart_after
                    and (end_at is None or key < end_at)):
                if not instance_note:
                    instance_note = True
                    invalid.append("zmena inštancie rozšírenia počas merania (možný reštart "
                                   "workera)")
                    breaks.append("inštancia rozšírenia sa zmenila")
                continue
            if (tab is not None and bound.get("tab_id") is not None
                    and tab == bound.get("tab_id") and generation is not None
                    and bound.get("generation") is not None
                    and generation != bound.get("generation") and key >= restart_after
                    and (end_at is None or key < end_at)):
                if not generation_note:
                    generation_note = True
                    invalid.append(f"generácia {labels['table_gen']} sa zmenila")
                    breaks.append(f"generácia {labels['table_gen']} sa obnovila")
                continue
            bound_tab = tab is not None and tab == bound.get("tab_id")
            bound_generation = (bound.get("generation") is None
                                or generation == bound.get("generation"))
            if kind == cfg["socket"] and bound_tab and bound_generation and window_hit(row):
                state = row["message"].get("state")
                if state in ("closed", "error"):
                    breaks.append(f"WebSocket {labels['table_gen']}: {state}")
                elif state == "open" and key > closed_at:
                    breaks.append(f"nové pripojenie socketu {labels['table_gen']} v okne")
            elif kind == "ns_seen" and bound_tab and bound_generation and window_hit(row):
                namespace = _text(row["message"].get("namespace"))
                if (row["message"].get("kind") == "disconnect"
                        and namespace == f"MID{match_id}sk"):
                    breaks.append(f"MID namespace {labels['table_gen']} sa v okne odhlásil")
            elif kind == "ns_join" and bound_tab and bound_generation and window_hit(row):
                namespace = _text(row["message"].get("namespace"))
                if (row["message"].get("event") == "LEAVE_ROOM"
                        and row["message"].get("room") == "ODDS" and namespace == f"MID{match_id}sk"):
                    breaks.append(f"LEAVE_ROOM MID miestnosti z {labels['table_gen']} v okne")
            elif kind == "rest_status" and bound_tab and window_hit(row):
                status = row["message"].get("status")
                if status in (401, 403, 429):
                    breaks.append(f"HTTP {status} na {labels['table_loc']} v okne")
            elif kind == "ws_refused" and bound_tab and window_hit(row):
                breaks.append(f"odmietnuté WebSocket pripojenie {labels['table_gen']} v okne")
            elif kind == "measure_start" and bound_tab and window_hit(row):
                breaks.append("meranie sa počas okna znovu inicializovalo")
            elif kind == "measure_stop" and bound_tab and window_hit(row):
                breaks.append("meranie sa počas okna vypnulo")
            elif kind == "detached" and bound_tab and window_hit(row):
                breaks.append(f"{labels['table_nom']} sa v okne odpojila")
            elif kind == "page_load" and bound_tab and window_hit(row):
                breaks.append(f"{labels['table_nom']} sa v okne znovu načítala")
            elif kind == "resync_reload" and bound_tab and window_hit(row):
                breaks.append("rozšírenie obnovilo kartu počas okna")
            elif kind == "heartbeat" and bound_tab and window_hit(row):
                if row["message"].get("attached") is False:
                    breaks.append(f"heartbeat hlási odpojenú {labels['table_acc']} v okne")
                measure_block = row["message"].get("measure")
                if isinstance(measure_block, dict) and measure_block.get("active") is False:
                    breaks.append("heartbeat hlási vypnuté meranie v okne")

        heartbeats = sorted(row["key_at"] for row in events
                            if row["kind"] == "heartbeat"
                            and _pos_int(row["source"].get("tab_id")) == bound.get("tab_id")
                            and (bound.get("generation") is None
                                 or row["source"].get("generation") == bound.get("generation")))
        for previous, current in zip(heartbeats, heartbeats[1:]):
            if (current - previous > _CONTACT_TIMEOUT_SEC and closed_at is not None
                    and max(previous + _CONTACT_TIMEOUT_SEC, closed_at)
                    < min(current, end_at if end_at is not None else current)):
                breaks.append(f"kontakt {labels['table_gen']} vypadol na "
                              f"{current - previous:.1f} s (heartbeat)")
                break

        sequencer = [row for row in source_rows
                     if row["channel"] == "measure" and row["kind"] == "_sequence"
                     and _pos_int(row["source"].get("tab_id")) == bound.get("tab_id")
                     and (bound.get("generation") is None
                          or row["source"].get("generation") == bound.get("generation"))]
        sequencer.sort(key=lambda row: (row["key_at"], _int(row["message"].get("seq")) or row["order"]))
        previous_seq = None
        for row in sequencer:
            seq = _int(row["message"].get("seq"))
            if seq is None:
                continue
            if previous_seq is not None:
                previous_number, previous_row = previous_seq
                overlaps = (closed_at is not None and row["key_at"] >= closed_at
                            and (end_at is None or previous_row["key_at"] < end_at))
                first_seq = _int(closed_row["message"].get("seq")) if closed_row else None
                last_seq = _int(end_row["message"].get("seq")) if end_row else None
                if first_seq is not None and seq > previous_number + 1:
                    last_missing = min(seq - 1, last_seq - 1) if last_seq is not None else seq - 1
                    overlaps = max(previous_number + 1, first_seq + 1) <= last_missing
                if overlaps and seq > previous_number + 1:
                    breaks.append(f"medzera v meracích správach {labels['short_gen']} "
                                  f"({previous_number + 1}-{seq - 1})")
                    invalid.append("stratené meracie správy počas okna")
                elif (closed_at is not None and closed_at <= row["key_at"]
                      and (end_at is None or row["key_at"] < end_at) and seq <= previous_number):
                    breaks.append(f"poradie meracích správ {labels['short_gen']} sa vrátilo späť "
                                  "(reštart merania)")
                    invalid.append("reštart meracích správ počas okna")
            previous_seq = (seq, row)

        # --- kontinuita a konkrétne chýbajúce dôkazy ----------------------------
        subscription = _subscription_evidence(
            source_rows, bound, match_id, binding[1]["message"] if binding else None,
            closed_row, end_row, primary_instance, counters["sport_msgs"], bool(breaks or invalid),
            mode)
        if breaks:
            status = "OBSERVED_BREAK"
        elif closed_at is not None and (counters["sport_msgs"] > 0
                                       or (subscription["status"] == "REQUESTED" and subscription["window_activity"])):
            status = "NO_OBSERVED_BREAK"
        else:
            status = "UNKNOWN"
        missing = list(subscription["missing_evidence"])
        if not binding_ok:
            missing.append(cfg["binding_code"])
        if unverified_sport_uo:
            missing.append("UO_SOURCE_NOT_VERIFIED")
        if not detail_only_price_changed:
            missing.append("DETAIL_ONLY_PRICE_CHANGE_NOT_OBSERVED")
        diagnostics = [_missing_evidence(mode)[code] for code in missing]
        continuity = {"proven": False, "status": status,
                      "reasons": _unique(breaks) if breaks else (diagnostics if status == "UNKNOWN" else []),
                      "missing_evidence": missing, "diagnostics": diagnostics}
        if status == "UNKNOWN":
            limitations.extend(diagnostics)

        interval = {"closed_at": closed_at, "end_at": end_at,
                    "seconds": round(end_at - closed_at, 3)
                    if (closed_at is not None and end_at is not None) else None,
                    "ended_explicitly": end_at is not None,
                    "control_gap_seconds": None}
        if final is not None and end_at is not None:
            requested = _num(final.get("started_at"))
            if requested is not None:
                gap = round(requested - end_at, 3)
                interval["control_gap_seconds"] = gap
                limitations.append(f"Kontrolná snímka bola vyžiadaná {gap:g} s po explicitnom "
                                   "konci intervalu; zmeny v tejto medzere sa nedajú časovo "
                                   "priradiť a neznamenajú preukázanú stratu odberu.")
            else:
                limitations.append("Kontrolná snímka nemá started_at; časová medzera po konci "
                                   "intervalu je neznáma.")
        lm_messages = 0
        if mode == "live":
            lm_messages = sum(1 for row in source_rows
                              if row["kind"] == "ws_test"
                              and row["message"].get("event") == "LM"
                              and _int(row["message"].get("match_id")) == match_id)
        summary = {
            "baseline_opps": len(baseline_prices) if baseline is not None else None,
            "final_opps": len(final_prices) if final is not None else None,
            "changed_opps": changed_total if comparison_ready else None,
            "covered_changes": covered_total if comparison_ready else None,
            "uncovered_changes": uncovered_total if comparison_ready else None,
            "all_prices_match": (price_mismatches == 0) if comparison_ready else None,
            "all_states_match": (mismatched_total == 0) if comparison_ready else None,
            "availability_changed_opps": availability_changes if comparison_ready else None,
            "detail_only_opps": detail_only_opps,
            "detail_only_changed": detail_only_changed,
            "detail_only_covered": detail_only_covered,
            "detail_only_price_changed": detail_only_price_changed,
            "detail_only_missed": detail_only_missed,
            "sport_uo_messages": counters["sport_msgs"],
            "sport_uo_entries": counters["sport_entries"],
            "ignored_detail_uo_messages": counters["detail_msgs"],
            "ignored_other_uo_messages": counters["other_msgs"],
            "ignored_outside_window_uo_messages": counters["outside_msgs"],
            "warmup_uo_messages": counters["warmup_msgs"],
            "warmup_uo_entries": counters["warmup_entries"],
            "ignored_malformed_uo_messages": counters["malformed_msgs"],
            "mismatched_opps": mismatched_total if comparison_ready else None,
            "uo_entries_outside_snapshots": uo_outside,
        }
        if mode == "live":
            summary["observed_lm_messages"] = lm_messages
        if abort_reason is not None:
            outcome = "ABORTED"
        elif invalid:
            outcome = "INVALID_EVIDENCE"
        elif not binding_ok:
            evidence = bool(snapshot_rows) or closed_at is not None or end_at is not None
            outcome = "INVALID_EVIDENCE" if evidence else "WAITING_BASELINE"
        elif baseline is None:
            outcome = "INVALID_EVIDENCE" if closed_at is not None else "WAITING_BASELINE"
        elif closed_at is None:
            outcome = "WAITING_DETAIL_CLOSE"
        elif end_at is None:
            outcome = "INVALID_EVIDENCE" if breaks else "SPORT_ONLY"
        elif final is None:
            outcome = "INVALID_EVIDENCE" if breaks else "WAITING_FINAL"
        elif breaks:
            outcome = "INVALID_EVIDENCE"
        elif subscription["status"] == "NO_SUBSCRIPTION":
            outcome = "NO_SUBSCRIPTION"
        elif uncovered_total or mismatched_total:
            outcome = "MISSED"
        elif detail_only_price_changed:
            outcome = "COVERED"
        else:
            outcome = "AMBIGUOUS_NO_CHANGES"
        if outcome == "COVERED":
            limitations.append(f"{labels['uo'].capitalize()} pokrylo pozorované zmeny vrátane aspoň jedného "
                               "detail-only kurzu; nejde o dôkaz úplnej ani budúcej kontinuity.")
        final_limitations = _unique(
            [_BASE_LIMITATION]
            + [f"Interná chyba merania: {item}" for item in experiment.problems]
            + limitations
            + [f"Neplatné meranie: {reason}" for reason in invalid]
            + problems)
        return {
            "experiment_id": experiment.experiment_id,
            "match_id": match_id,
            "mode": mode,
            "instance": primary_instance,
            cfg["source_key"]: {"tab_id": bound.get("tab_id"), "path": bound.get("path"),
                                "generation": bound.get("generation")},
            "baseline": baseline,
            "final": final,
            "interval": interval,
            "outcome": outcome,
            "summary": summary,
            "sources": sources,
            "opportunities": quotes,
            "markets": (sorted(market_index.values(),
                               key=lambda item: (str(item["table_id"]), item["name"] or ""))
                        if comparison_ready else []),
            "continuity": continuity,
            "subscription": subscription,
            "limitations": final_limitations,
        }


def analyze_record(rows: list[dict]) -> list[dict]:
    """Zrekonštruuje výsledky experimentov zo surových riadkov záznamu.

    ``channel`` sa berie z riadku (inak ``live``), inštancia z ``client.instance``.
    Nikdy nevyhadzuje výnimku a vstup nemení; poradie výsledkov je deterministické.
    """
    store = MatchExperimentStore()
    if not isinstance(rows, list):
        return []
    for row in rows:
        if not isinstance(row, dict):
            continue
        source = row.get("source")
        client = row.get("client")
        channel = row.get("channel")
        if channel == "measure_receipt":
            store.observe_receipt(source if isinstance(source, dict) else {}, row.get("receipt"),
                                  received_at=_num(row.get("received_at")),
                                  instance=client.get("instance") if isinstance(client, dict) else None)
            continue
        message = row.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("type"), str):
            continue
        store.observe(source if isinstance(source, dict) else {},
                      message,
                      channel=channel if isinstance(channel, str) and channel else "live",
                      received_at=_num(row.get("received_at")),
                      instance=client.get("instance") if isinstance(client, dict) else None)
    return store.results()
