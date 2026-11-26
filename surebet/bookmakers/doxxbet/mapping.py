"""Čisté mapovanie verejných natívnych snímok; neoverený význam zostáva surový."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import math
import re
from zoneinfo import ZoneInfo

from ...ingestion.contract import (BTTS, CLOSED, DOUBLE_CHANCE, DRAW_NO_BET, MATCH, NOT_APPLICABLE, OPEN, OVERTIME,
                                   REGULATION, SUSPENDED, TOTALS, WINNER, Fixture, Market, Selection, Semantics)

# ID a názvy z menu-prematch.json.gz; neznáme športy sa nefiltrujú.
SPORTS = {"54": "soccer", "53": "icehockey", "58": "tennis", "50": "basketball",
          "82": "tabletennis", "55": "volleyball", "52": "handball", "178": "esports"}
# Stavy z klientskej matice sportbook JS (ectStatusMatrix/oddStatusMatrix): inactive = skrytý/neponúkaný.
STATUS = {"active": OPEN, "suspended": SUSPENDED, "closed": CLOSED, "canceled": CLOSED, "inactive": CLOSED}
OVERTIME_TOOLTIP = "Konečný výsledok - Výsledok vrátane predĺženia a penált/samostatných nájazdov"
# Dôkazy: len zo záznamov v fixtures/ (README.md). Kľúč = natívny typ (uf:<n>) a natívne SportID.
# Futbal/hádzaná uf:1 zámerne chýba: remíza v nich vzniká aj po riadnom čase aj po predĺžení (pohár),
# záznamy riadny čas nedokážu a herný plán DOXXbetu v repozitári nie je (COVERAGE.md „Sémantika trhov“).
RULES = {
    "uf:406": "fixtures/detail-hockey.json.gz: EventChanceTypes.ToolTip + DUO, TipType 1/2",
    "uf:412": "fixtures/detail-hockey.json.gz: EventChanceTypes.ToolTip + DUO + ParamLimit 'ako X', TipType 1=Viac/2=Menej",
    "uf:1@53": ("fixtures/detail-hockey.json.gz + offers-prematch.json.gz (110 riadkov): hokejový uf:1 TRIO s tipom X "
                "a dvojtipmi 1X/12/X2; remíza v hokeji existuje len po riadnom čase a predĺženie nesie samostatný "
                "uf:406 s ToolTip „vrátane predĺženia“ v tom istom detaile"),
    "uf:1@50": ("fixtures/offers-prematch.json.gz (81 riadkov): basketbalový uf:1 TRIO s tipom X a dvojtipmi; "
                "basketbalové predĺženie trvá do rozhodnutia, remíza existuje len po riadnom čase"),
    "uf:186": ("fixtures/offers-prematch.json.gz: uf:186 DUO s tipmi presne 1/2 bez predpony úseku (úseky majú "
               "vlastné typy s predponou, napr. uf:443 „3. Tretina - Výsledok“) v športe bez remízy a predĺženia: "
               "tenis 133, volejbal 31, stolný tenis 14 riadkov"),
    "uf:11@53": ("fixtures/detail-hockey.json.gz: uf:11 ToolTip „Ak udalosť skončí remízou, stávky sú anulované“; "
                 "remíza v hokeji je len po riadnom čase (predĺženie má uf:406)"),
    "uf:18@53": ("fixtures/detail-hockey.json.gz: uf:18 „Počet gólov X“ bez ToolTip vedľa uf:412 „Počet gólov X "
                 "(Konečný výsledok)“ s ToolTip vrátane predĺženia pre tie isté čiary; ParamLimit 'ako X' = názov, "
                 "TipType 1=Viac/2=Menej"),
    "uf:219@50": ("fixtures/offers-prematch.json.gz + offers-live.json.gz: uf:219 DUO s názvom „Výsledok (Vrátane "
                  "predĺženia)“ a tipmi 1/2; v tom istom zázname nesie ten istý zápas riadny čas osobitným uf:1 TRIO "
                  "s tipom X, takže predĺženie je práve uf:219 (basketbalový víťaz vrátane predĺženia)"),
    "uf:443@53": ("fixtures/detail-hockey.json.gz: uf:443 TRIO „3. Tretina - Výsledok“ s tipmi 1/X/2 a 1X/12/X2; "
                  "obdobie je v názve trhu a ten istý detail nesie zápasové uf:1 aj predĺženie uf:406"),
    "uf:459@53": ("fixtures/detail-hockey.json.gz: uf:459 DUO „3. Tretina - Výsledok bez remízy“ s ToolTip „Ak "
                  "udalosť skončí remízou, stávky sú anulované“ a tipmi 1/2"),
    "uf:446@53": ("fixtures/detail-hockey.json.gz: uf:446 DUO „3. Tretina - Počet gólov 1“/„… 2“ s ParamLimit "
                  "„ako 1“/„ako 2“ rovným čiare z názvu, TipType 1=Viac/2=Menej"),
    "uf:452@53": ("fixtures/detail-hockey.json.gz: uf:452 DUO „3. Tretina - Oba tímy dajú gól“, TipType 1=Áno/2=Nie"),
}
_SET_SPORTS = frozenset(("58", "55", "82"))        # tenis, volejbal, stolný tenis: bez remízy aj predĺženia
_TRIO = {"1": "home", "X": "draw", "2": "away"}
_DOUBLE = {"1X": "1X", "12": "12", "X2": "X2"}
_DUO = {"1": "home", "2": "away"}
_DNB_TOOLTIP = "Ak udalosť skončí remízou, stávky sú anulované"
# Úsek hokeja: obdobie je v názve trhu („3. Tretina - …“). Záznam má len 3. tretinu, vzor je pre 1.–3. rovnaký;
# typ musí sedieť s názvom, inak trh ostáva bez významu.
_SEGMENT = re.compile(r"^([123])\. Tretina - (.+)$")
_PERIODS = {"1": "period1", "2": "period2", "3": "period3"}
_LOCAL_ZONE = ZoneInfo("Europe/Bratislava")
_TOTAL_LINE = re.compile(r"^ako\s+(\d+(?:\.\d+)?)$")
_NAME_TOTAL = re.compile(r"^Počet gólov\s+(\d+(?:\.\d+)?)\s+\(Konečný výsledok\)$")
_NAME_TOTAL_RT = re.compile(r"^Počet gólov\s+(\d+(?:\.\d+)?)$")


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


def _labelled(odds: list[dict], labels: dict, table: dict[str, str]) -> dict[str, str] | None:
    """OddsID -> rola podľa dvojice (natívny kód, názov tipu), presne dva výbery."""
    if len(odds) != 2:
        return None
    roles: dict[str, str] = {}
    for odd in odds:
        pair = (str(odd.get("TipType", "")), str(_label(labels, "TP", odd.get("TipID")).get("Name") or ""))
        role = table.get(pair)
        if role is None:
            return None
        roles[str(odd["OddsID"])] = role
    return roles if set(roles.values()) == set(table.values()) else None


def _parse_total(raw: dict, odds: list[dict], labels: dict, scope: str) -> tuple[Semantics, dict[str, str]] | None:
    """Hokejové počty gólov: uf:412 s explicitným OT tooltipom (predĺženie), uf:18 bez neho (riadny čas).
    Čiara z ParamLimit sa musí zhodovať s názvom a tipy musia byť presne 1=Viac / 2=Menej."""
    tooltip, title_re = (OVERTIME_TOOLTIP, _NAME_TOTAL) if scope == OVERTIME else (None, _NAME_TOTAL_RT)
    if raw.get("BetType") != "DUO" or (raw.get("ToolTip") or None) != tooltip:
        return None
    param = _TOTAL_LINE.match(str(raw.get("ParamLimit") or "").strip())
    title = title_re.match(str(raw.get("ChanceTypeName") or "").strip())
    if not param or not title:
        return None
    line = float(param.group(1))
    if not math.isfinite(line) or line != float(title.group(1)):
        return None
    roles = _labelled(odds, labels, {("1", "Viac"): "over", ("2", "Menej"): "under"})
    return (Semantics(TOTALS, 2, MATCH, scope, "goals", line=line), roles) if roles else None


def _coded(odds: list[dict], table: dict[str, str]) -> dict[str, str] | None:
    """OddsID -> rola, ak sú natívne kódy tipov presne kľúče `table` (nič navyše, nič chýbajúce, bez opakovania)."""
    codes = [str(odd.get("TipType", "")) for odd in odds]
    if len(codes) != len(table) or set(codes) != table.keys():
        return None
    return {str(odd["OddsID"]): table[str(odd.get("TipType"))] for odd in odds}


def _result_split(odds: list[dict], period: str) -> list[tuple[Semantics, dict[str, str]]] | None:
    """1X2 TRIO -> víťaz (presne 1/X/2) a dvojtip (presne 1X/12/X2) ako dva významy.
    Chýbajúce dvojtipy (dve LIVE basketbalové udalosti v zázname) význam víťaza nezrušia; neznámy kód áno."""
    codes = [str(odd.get("TipType", "")) for odd in odds]
    if len(codes) != len(set(codes)) or not _TRIO.keys() <= set(codes) or set(codes) - {*_TRIO, *_DOUBLE}:
        return None
    winner = {str(odd["OddsID"]): _TRIO[str(odd["TipType"])] for odd in odds if str(odd["TipType"]) in _TRIO}
    double = {str(odd["OddsID"]): _DOUBLE[str(odd["TipType"])] for odd in odds if str(odd["TipType"]) in _DOUBLE}
    out = [(Semantics(WINNER, 3, period, REGULATION), winner)]
    if len(double) == len(_DOUBLE):
        out.append((Semantics(DOUBLE_CHANCE, 3, period, REGULATION), double))
    return out


def _segment(raw: dict, odds: list[dict], labels: dict) -> list[tuple[str, Semantics, dict[str, str]]]:
    """Hokejový úsek („N. Tretina - …“): obdobie z názvu, natívny typ sa musí zhodovať s názvom trhu."""
    match = _SEGMENT.match(str(raw.get("ChanceTypeName") or "").strip())
    if not match:
        return []
    period, rest = _PERIODS[match.group(1)], match.group(2)
    type_id, bet, quiet = raw.get("ChanceTypeID"), raw.get("BetType"), not raw.get("ToolTip")
    if type_id == "uf:443" and rest == "Výsledok" and bet == "TRIO" and quiet:
        parts = _result_split(odds, period)
        return [("uf:443@53", *part) for part in parts] if parts else []
    if type_id == "uf:459" and rest == "Výsledok bez remízy" and bet == "DUO" \
            and raw.get("ToolTip") == _DNB_TOOLTIP and (roles := _coded(odds, _DUO)):
        return [("uf:459@53", Semantics(DRAW_NO_BET, 2, period, REGULATION), roles)]
    if type_id == "uf:452" and rest == "Oba tímy dajú gól" and bet == "DUO" and quiet:
        roles = _labelled(odds, labels, {("1", "Áno"): "yes", ("2", "Nie"): "no"})
        return [("uf:452@53", Semantics(BTTS, 2, period, REGULATION), roles)] if roles else []
    if type_id == "uf:446" and bet == "DUO" and quiet and (title := _NAME_TOTAL_RT.match(rest)):
        param = _TOTAL_LINE.match(str(raw.get("ParamLimit") or "").strip())
        line = float(title.group(1))
        roles = _labelled(odds, labels, {("1", "Viac"): "over", ("2", "Menej"): "under"})
        if param and roles and float(param.group(1)) == line:
            return [("uf:446@53", Semantics(TOTALS, 2, period, REGULATION, "goals", line=line), roles)]
    return []


def _classify(raw: dict, odds: list[dict], labels: dict, sport_id: str) -> list[tuple[str, Semantics, dict[str, str]]]:
    """(kľúč dôkazu, význam, OddsID -> rola) pre každý doložený význam natívneho trhu; [] = neklasifikovaný.
    Spojený 1X2 + dvojtip (uf:1) dá dva významy nad disjunktnými výbermi."""
    type_id, bet = raw.get("ChanceTypeID"), raw.get("BetType")
    if sport_id == "53" and _SEGMENT.match(str(raw.get("ChanceTypeName") or "").strip()):
        return _segment(raw, odds, labels)          # názov hlási úsek: zápasové pravidlá sa nesmú uplatniť
    if raw.get("ParamLimit") and type_id not in ("uf:18", "uf:412"):
        return []
    if sport_id == "53" and type_id == "uf:406" and bet == "DUO" and raw.get("ToolTip") == OVERTIME_TOOLTIP:
        roles = _coded(odds, _DUO)
        return [("uf:406", Semantics(WINNER, 2, MATCH, OVERTIME), roles)] if roles else []
    if sport_id == "53" and type_id in ("uf:412", "uf:18"):
        parsed = _parse_total(raw, odds, labels, OVERTIME if type_id == "uf:412" else REGULATION)
        return [(f"{type_id}@53" if type_id == "uf:18" else type_id, *parsed)] if parsed else []
    if sport_id == "53" and type_id == "uf:11" and bet == "DUO" and not raw.get("ParamLimit") \
            and str(raw.get("ToolTip") or "").startswith(_DNB_TOOLTIP):
        roles = _coded(odds, _DUO)
        return [("uf:11@53", Semantics(DRAW_NO_BET, 2, MATCH, REGULATION), roles)] if roles else []
    if sport_id in ("53", "50") and type_id == "uf:1" and bet == "TRIO" and not raw.get("ToolTip"):
        parts = _result_split(odds, MATCH)
        return [(f"uf:1@{sport_id}", *part) for part in parts] if parts else []
    if sport_id == "50" and type_id == "uf:219" and bet == "DUO" and not raw.get("ToolTip") \
            and str(raw.get("ChanceTypeName") or "").strip() == "Výsledok (Vrátane predĺženia)" \
            and (roles := _coded(odds, _DUO)):
        return [("uf:219@50", Semantics(WINNER, 2, MATCH, OVERTIME), roles)]
    if sport_id in _SET_SPORTS and type_id == "uf:186" and bet == "DUO" and not raw.get("ToolTip"):
        roles = _coded(odds, _DUO)
        return [("uf:186", Semantics(WINNER, 2, MATCH, NOT_APPLICABLE), roles)] if roles else []
    return []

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


def _market(raw: dict, odds: list[dict], labels: dict, sport_id: str, at: float, max_age: float) -> list[Market]:
    """Natívny trh -> jeden trh kontraktu; spojený 1X2 + dvojtip -> dva (dvojtip s ID `<id>/double`).
    Neklasifikovaný trh ostáva celý s poznámkou, žiadny výber sa nestratí."""
    type_id = raw.get("ChanceTypeID")
    meanings = _classify(raw, odds, labels, sport_id)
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
                                    price, status, None, {**odd, "label": label, "confirmed_at": at}))
    mid = str(raw["EventChanceTypeID"])
    name = str(raw.get("ChanceTypeName") or type_id or mid)
    base = Market(mid, name, tuple(selections), str(type_id) if type_id is not None else None,
                  _status(raw.get("EventChanceTypeStatus")), None,
                  f"settlement_unverified:{type_id or 'native_type_missing'}",
                  observed_at=at, transport="native-rest", confirmed_at=at, max_age=max_age, extra=dict(raw))
    if not meanings:
        return [base]
    out = []
    for i, (key, sem, roles) in enumerate(meanings):
        out.append(Market(f"{mid}/double" if sem.family == DOUBLE_CHANCE else mid,
                          f"{name} – dvojtip" if sem.family == DOUBLE_CHANCE else name,
                          tuple(Selection(s.id, s.name, s.price, s.status, roles[s.id], s.extra)
                                for s in selections if s.id in roles),
                          base.type_id, base.status, sem, None, observed_at=at, transport=base.transport,
                          confirmed_at=at, max_age=max_age, extra={**base.extra, "semantics_evidence": RULES[key]}))
    return out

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
    by_event: dict[str, tuple[dict, dict[str, list[Market]]]] = {}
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
    return [_fixture(raw, [m for split in markets.values() for m in split], labels, menu or [], received_at,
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
        markets.extend(_market(raw, grouped.get(mid, []), labels, str(event.get("SportID", "")), received_at, max_age))
    if grouped.keys() - seen:
        raise ValueError("orphan_native_odds")
    extra = {key: value for key, value in data.items() if key not in ("Event", "EventChanceTypes", "Odds", "Labels")}
    return _fixture(event, markets, labels, menu or [], received_at, max_age, True, extra)
