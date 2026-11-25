"""Čisté mapovanie verejných natívnych snímok; neoverený význam zostáva surový."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import math
import re
from zoneinfo import ZoneInfo

from ...ingestion.contract import (CLOSED, MATCH, OPEN, OVERTIME, SUSPENDED, TOTALS, WINNER,
                                   Fixture, Market, Selection, Semantics)

# ID a názvy z menu-prematch.json.gz; neznáme športy sa nefiltrujú.
SPORTS = {"54": "soccer", "53": "icehockey", "58": "tennis", "50": "basketball",
          "82": "tabletennis", "55": "volleyball", "52": "handball", "178": "esports"}
# Stavy z klientskej matice sportbook JS (ectStatusMatrix/oddStatusMatrix): inactive = skrytý/neponúkaný.
STATUS = {"active": OPEN, "suspended": SUSPENDED, "closed": CLOSED, "canceled": CLOSED, "inactive": CLOSED}
OVERTIME_TOOLTIP = "Konečný výsledok - Výsledok vrátane predĺženia a penált/samostatných nájazdov"
RULES = {
    "uf:406": "fixtures/detail-hockey.json.gz: EventChanceTypes.ToolTip + DUO, TipType 1/2",
    "uf:412": "fixtures/detail-hockey.json.gz: EventChanceTypes.ToolTip + DUO + ParamLimit 'ako X', TipType 1=Viac/2=Menej",
}
_LOCAL_ZONE = ZoneInfo("Europe/Bratislava")
_TOTAL_LINE = re.compile(r"^ako\s+(\d+(?:\.\d+)?)$")
_NAME_TOTAL = re.compile(r"^Počet gólov\s+(\d+(?:\.\d+)?)\s+\(Konečný výsledok\)$")


def _status(value, default: str = "active") -> str:
    try:
        return STATUS[default if value is None else value]
    except (KeyError, TypeError):
        raise ValueError("unknown_native_status") from None


def _event_status(event: dict) -> str:
    """Natívny stav udalosti: `Event.Status`, ukončenie `ActualGamePartID=ended` alebo LIVE zámok `LiveBettingView=-1`."""
    status = _status(event.get("Status"))
    if event.get("ActualGamePartID") == "ended":
        return CLOSED
    # Klientská logika (sportbook JS `lockedWhole = -1 === event.LiveBettingView`) zamyká LIVE udalosť;
    # pri PREMATCH sa -1 vyskytuje aj na otvorených tenisových zápasoch, preto nezamykáme PREMATCH bez iného signálu.
    if status == OPEN and event.get("LiveBetting") == "Y" and event.get("LiveBettingView") == -1:
        return SUSPENDED
    return status


def event_identity(event: dict) -> tuple[str, str, str]:
    return (str(event.get("SportID") or ""), str(event.get("LeagueCupID") or ""),
            " ".join(str(event.get("EventName") or "").split()))


def _parse_overtime_total(raw: dict, odds: list[dict], labels: dict) -> tuple[Semantics, dict[str, str]] | None:
    """Hokejový `uf:412` Počet gólov (Konečný výsledok): rovnaký explicitný OT tooltip a overená čiara."""
    if raw.get("BetType") != "DUO" or raw.get("ToolTip") != OVERTIME_TOOLTIP or len(odds) != 2:
        return None
    param = _TOTAL_LINE.match(str(raw.get("ParamLimit") or "").strip())
    title = _NAME_TOTAL.match(str(raw.get("ChanceTypeName") or "").strip())
    if not param or not title:
        return None
    line = float(param.group(1))
    if not math.isfinite(line) or line != float(title.group(1)):
        return None
    roles: dict[str, str] = {}
    for odd in odds:
        code = str(odd.get("TipType", ""))
        label = str(_label(labels, "TP", odd.get("TipID")).get("Name") or "")
        if code == "1" and label == "Viac":
            roles[str(odd["OddsID"])] = "over"
        elif code == "2" and label == "Menej":
            roles[str(odd["OddsID"])] = "under"
        else:
            return None
    if set(roles.values()) != {"over", "under"}:
        return None
    return Semantics(TOTALS, 2, MATCH, OVERTIME, "goals", line=line), roles

def _label(labels: dict, kind: str, native_id) -> dict:
    value = labels.get(f"{kind}_{native_id}", {})
    return value if isinstance(value, dict) else {}


def _name(labels: dict, menu: list[dict], kind: str, native_id) -> str:
    name = _label(labels, kind, native_id).get("Name")
    if name:
        return str(name)
    return next((str(row.get("Name", "")) for row in menu
                 if row.get("Typ") == kind and str(row.get("ID")) == str(native_id)), "")


def _start(value) -> float | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            first, second = parsed.replace(tzinfo=_LOCAL_ZONE, fold=0), parsed.replace(tzinfo=_LOCAL_ZONE, fold=1)
            if first.utcoffset() != second.utcoffset():
                return None
            parsed = first
        return parsed.timestamp()
    except (ValueError, TypeError, OverflowError):
        return None


def _market(raw: dict, odds: list[dict], labels: dict, sport_id: str, at: float, max_age: float) -> Market:
    type_id = raw.get("ChanceTypeID")
    codes = [str(odd.get("TipType", "")) for odd in odds]
    semantics: Semantics | None = None
    roles: dict[str, str] = {}
    evidence_key: str | None = None
    if (sport_id == "53" and type_id == "uf:406" and raw.get("BetType") == "DUO"
            and raw.get("ToolTip") == OVERTIME_TOOLTIP and len(codes) == 2 and set(codes) == {"1", "2"}):
        semantics = Semantics(WINNER, 2, MATCH, OVERTIME)
        roles = {str(odd["OddsID"]): {"1": "home", "2": "away"}[str(odd.get("TipType"))] for odd in odds}
        evidence_key = "uf:406"
    elif sport_id == "53" and type_id == "uf:412":
        parsed = _parse_overtime_total(raw, odds, labels)
        if parsed is not None:
            semantics, roles = parsed
            evidence_key = "uf:412"
    selections = []
    for odd in odds:
        status = _status(odd.get("Status"))
        value = odd.get("OddsRate")
        price = float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None
        if price is not None and (not math.isfinite(price) or price <= 1):
            price = None
        label = _label(labels, "TP", odd.get("TipID"))
        oid = str(odd["OddsID"])
        selections.append(Selection(oid, str(label.get("Name") or odd.get("TipType") or oid),
                                    price, status, roles.get(oid), {**odd, "label": label, "confirmed_at": at}))
    extra = dict(raw)
    if evidence_key is not None:
        extra["semantics_evidence"] = RULES[evidence_key]
    return Market(str(raw["EventChanceTypeID"]), str(raw.get("ChanceTypeName") or type_id or raw["EventChanceTypeID"]),
                  tuple(selections), str(type_id) if type_id is not None else None,
                  _status(raw.get("EventChanceTypeStatus")), semantics,
                  None if semantics is not None else f"settlement_unverified:{type_id or 'native_type_missing'}",
                  observed_at=at, transport="native-rest", confirmed_at=at, max_age=max_age, extra=extra)

def _declared_markets(event: dict, main_count: int) -> int | None:
    """Prehľad hlási `SideBet` (počet vedľajších trhov); spolu s hlavným trhom dáva nezávislý počet trhov udalosti."""
    side = event.get("SideBet")
    if isinstance(side, int) and not isinstance(side, bool) and side >= 0:
        return side + main_count
    return None


def _fixture(event: dict, markets: list[Market], labels: dict, menu: list[dict], at: float,
             max_age: float, complete: bool, extra: dict | None = None,
             declared_markets: int | None = None) -> Fixture:
    mode = event.get("LiveBetting")
    if mode not in ("Y", "N"):
        raise ValueError("invalid_live_betting")
    sid, cid = str(event.get("SportID", "")), event.get("LeagueCupID")
    name = str(event.get("EventName") or event["EventID"])
    participants = name.split(" vs. ", 1)
    home, away = participants if len(participants) == 2 else (None, None)
    metadata = {"event": dict(event), "sport_label": _label(labels, "SP", sid),
                "competition_label": _label(labels, "LC", cid),
                "region_label": _label(labels, "RE", event.get("RegionID"))}
    if extra:
        metadata.update(extra)
    return Fixture(str(event["EventID"]), name, _name(labels, menu, "SP", sid) or sid, at, max_age,
                   tuple(markets), sport=SPORTS.get(sid), competition=_name(labels, menu, "LC", cid),
                   competition_id=str(cid) if cid is not None else None, home=home, away=away,
                   start=_start(event.get("EventDate")), live=mode == "Y",
                   status=_event_status(event), complete=complete, declared_markets=declared_markets,
                   observed_at=at, url=None, score=event.get("Score"),
                   clock=str(event["ActualGamePartTime"]) if event.get("ActualGamePartTime") is not None else None,
                   extra=metadata)

def _odds(data: dict) -> dict[str, list[dict]]:
    grouped = defaultdict(list)
    odds = data.get("Odds")
    if not isinstance(odds, (dict, list)):
        raise ValueError("invalid_odds_collection")
    values = odds.values() if isinstance(odds, dict) else odds
    seen = set()
    for odd in values:
        native_id = str(odd["OddsID"])
        if native_id in seen:
            raise ValueError("duplicate_native_odds_id")
        seen.add(native_id)
        grouped[str(odd["EventChanceTypeID"])].append(odd)
    return grouped


def overview(data: dict, received_at: float, max_age: float, menu: list[dict] | None = None,
             *, live_max_age: float | None = None) -> list[Fixture]:
    """Celý obyčajný katalóg môže obsahovať PREMATCH aj LIVE; natívny stav aj režimové `max_age` sa zachovajú."""
    if not isinstance(data, dict) or not isinstance(data.get("EventChanceTypes"), list):
        raise ValueError("invalid_catalogue_collection")
    labels, grouped = data.get("Labels", {}), _odds(data)
    by_event: dict[str, tuple[dict, dict[str, Market]]] = {}
    owners: dict[str, str] = {}
    for raw in data["EventChanceTypes"]:
        fid, mid = str(raw["EventID"]), str(raw.get("EventChanceTypeID", 0))
        row_age = live_max_age if (live_max_age is not None and raw.get("LiveBetting") == "Y") else max_age
        if fid not in by_event:
            by_event[fid] = (raw, {})
        else:
            previous = by_event[fid][0]
            if (event_identity(previous) != event_identity(raw) or _event_status(previous) != _event_status(raw)
                    or any(previous.get(key) != raw.get(key) for key in ("LiveBetting", "RegionID"))):
                raise ValueError("conflicting_catalogue_event")
        if mid != "0":
            if owners.setdefault(mid, fid) != fid:
                raise ValueError("multiple_native_market_owners")
            market = _market(raw, grouped.get(mid, []), labels, str(raw.get("SportID", "")), received_at, row_age)
            existing = by_event[fid][1].get(mid)
            if existing is not None and existing != market:
                raise ValueError("conflicting_catalogue_market")
            by_event[fid][1][mid] = market
    if grouped.keys() - owners.keys():
        raise ValueError("orphan_native_odds")
    return [_fixture(raw, list(markets.values()), labels, menu or [], received_at,
                     live_max_age if (live_max_age is not None and raw.get("LiveBetting") == "Y") else max_age,
                     False, declared_markets=_declared_markets(raw, len(markets)))
            for raw, markets in by_event.values()]

def detail(data: dict, received_at: float, max_age: float, menu: list[dict] | None = None) -> Fixture:
    """Autoritatívny detail: každý natívny trh vrátane prázdnych a neklasifikovaných."""
    event, raw_markets = data.get("Event"), data.get("EventChanceTypes")
    if not isinstance(event, dict) or not isinstance(raw_markets, (dict, list)):
        raise ValueError("incomplete_detail")
    labels, grouped = data.get("Labels", {}), _odds(data)
    values = raw_markets.values() if isinstance(raw_markets, dict) else raw_markets
    markets = []
    seen = set()
    for raw in values:
        mid = str(raw["EventChanceTypeID"])
        if mid in seen:
            raise ValueError("duplicate_native_market_id")
        seen.add(mid)
        markets.append(_market(raw, grouped.get(mid, []), labels, str(event.get("SportID", "")), received_at, max_age))
    if grouped.keys() - seen:
        raise ValueError("orphan_native_odds")
    extra = {key: value for key, value in data.items() if key not in ("Event", "EventChanceTypes", "Odds", "Labels")}
    return _fixture(event, markets, labels, menu or [], received_at, max_age, True, extra)
