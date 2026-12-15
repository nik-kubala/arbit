"""MonacoBet: natívne skupiny bc + celý špecifikátor sv, bez filtra športov či typov."""
from collections import defaultdict
from collections.abc import Mapping
import math

from ...ingestion.contract import (BTTS, DOUBLE_CHANCE, DRAW_NO_BET, HANDICAP, MATCH, NOT_APPLICABLE,
                                  OPEN, OVERTIME, REGULATION, SUSPENDED, TOTALS, WINNER,
                                  ContractError, Fixture, Market, Selection, Semantics, valid_price)

MAX_AGE = 120.0
SPORTS = {"S": "soccer", "H": "icehockey", "T": "tennis", "TT": "tabletennis",
          "V": "volleyball", "B": "basketball", "HB": "handball"}
# Futbal S: bc -> (caption, rodina, počet výsledkov, obdobie, strana, druh čiary, roly {tt:(bpc, tipTypeName, rola)}).
# PERIX čl. 7 bod 3 (základná hracia doba bez predĺženia/rozstrelu; futbal 2×45) + čl. 7.1 bod 1 (xii) „v zápase“
# = len základná doba a (xv) handicap = náskok + výsledok v základnej dobe; popisy/kódy ttg_lang (fixtures/labels.json).
# Rozšírenie: nový riadok bc; druh čiary None = sv musí byť presne „NULL“, „total“/„hcp“ = sv „<druh>=<čiara>“.
RESULT = {1: (1574, "KI_1", "home"), 2: (1575, "KI_X", "draw"), 3: (1576, "KI_2", "away")}
H1TOTAL = {229: (773, "GP_PLUS", "over"), 230: (774, "GP_MINUS", "under")}
TABLE = {
    552: ("1x2", WINNER, 3, MATCH, None, None, RESULT),
    681: ("1st half - 1x2", WINNER, 3, "half1", None, None,
          {4: (2039, "P_1", "home"), 5: (2040, "P_X", "draw"), 6: (2041, "P_2", "away")}),
    287: ("2nd half - 1x2", WINNER, 3, "half2", None, None,
          {235: (855, "P2_1", "home"), 236: (856, "P2_X", "draw"), 237: (857, "P2_2", "away")}),
    581: ("Double chance", DOUBLE_CHANCE, 3, MATCH, None, None,
          {7: (1657, "DS_1X", "1X"), 8: (1658, "DS_12", "12"), 9: (1659, "DS_X2", "X2")}),
    692: ("1st half - double chance", DOUBLE_CHANCE, 3, "half1", None, None,
          {397: (2072, "P_1X", "1X"), 398: (2073, "P_12", "12"), 399: (2074, "P_X2", "X2")}),
    292: ("2nd half - double chance", DOUBLE_CHANCE, 3, "half2", None, None,
          {608: (870, "DS_DP_1X", "1X"), 609: (871, "DS_DP_12", "12"), 610: (872, "DS_DP_X2", "X2")}),
    587: ("Draw no bet", DRAW_NO_BET, 2, MATCH, None, None,
          {264: (1675, "G_W1", "home"), 265: (1676, "G_W2", "away")}),
    695: ("1st half - draw no bet", DRAW_NO_BET, 2, "half1", None, None,
          {611: (2081, "G_W1_PP", "home"), 612: (2082, "G_W2_PP", "away")}),
    294: ("2nd half - draw no bet", DRAW_NO_BET, 2, "half2", None, None,
          {613: (876, "G_W1_DP", "home"), 614: (877, "G_W2_DP", "away")}),
    636: ("Both teams to score", BTTS, 2, MATCH, None, None,
          {272: (1780, "GGG", "yes"), 273: (1781, "GNG", "no")}),
    279: ("1st half - both teams to score", BTTS, 2, "half1", None, None,
          {291: (811, "GG_1", "yes"), 292: (812, "NG_1", "no")}),
    309: ("2nd half - both teams to score", BTTS, 2, "half2", None, None,
          {299: (907, "GG2", "yes"), 300: (908, "NG2", "no")}),
    610: ("Total", TOTALS, 2, MATCH, None, "total",
          {227: (1727, "G_PLUS", "over"), 228: (1728, "G_MINUS", "under")}),
    616: ("Home total", TOTALS, 2, MATCH, "home", "total",
          {355: (1741, "GH_MINUS", "under"), 356: (1740, "GH_PLUS", "over")}),
    621: ("Away total", TOTALS, 2, MATCH, "away", "total",
          {357: (1751, "GA_MINUS", "under"), 358: (1750, "GA_PLUS", "over")}),
    260: ("1st half - total", TOTALS, 2, "half1", None, "total", H1TOTAL),
    265: ("1st half - Home total", TOTALS, 2, "half1", "home", "total",
          {371: (784, "G1H_MINUS", "under"), 372: (783, "G1H_PLUS", "over")}),
    270: ("1st half - Away total", TOTALS, 2, "half1", "away", "total",
          {373: (794, "G1A_MINUS", "under"), 374: (793, "G1A_PLUS", "over")}),
    301: ("2nd half - total", TOTALS, 2, "half2", None, "total",
          {390: (892, "OU_2P_UNDER", "under"), 392: (891, "OU_2P_OVER", "over")}),
    304: ("2nd half - Home total", TOTALS, 2, "half2", "home", "total",
          {393: (898, "OU_2PH_UNDER", "under"), 394: (897, "OU_2PH_OVER", "over")}),
    305: ("2nd half - Away total", TOTALS, 2, "half2", "away", "total",
          {395: (900, "OU_2PA_UNDER", "under"), 396: (899, "OU_2PA_OVER", "over")}),
    604: ("Handicap", HANDICAP, 2, MATCH, None, "hcp",
          {53877: (1715, "H2W_1", "home"), 53878: (1716, "H2W_2", "away")}),
}
# PERIX čl. 7 bod 3, 7.1 (xii); výnimky s predĺžením iba pri explicitnom OT v ttg_lang.
RULES = {
    "S": TABLE,
    "H": {
        562: ("1x2", WINNER, 3, MATCH, None, None,
              {1: (1604, "KI_1", "home"), 2: (1605, "KI_X", "draw"), 3: (1606, "KI_2", "away")}),
        585: ("Double chance", DOUBLE_CHANCE, 3, MATCH, None, None,
              {7: (1669, "DS_1X", "1X"), 8: (1670, "DS_12", "12"), 9: (1671, "DS_X2", "X2")}),
        592: ("Draw no bet", DRAW_NO_BET, 2, MATCH, None, None,
              {264: (1685, "G_W1", "home"), 265: (1686, "G_W2", "away")}),
        614: ("Total", TOTALS, 2, MATCH, None, "total",
              {227: (1736, "G_PLUS", "over"), 228: (1737, "G_MINUS", "under")}),
        619: ("Home total", TOTALS, 2, MATCH, "home", "total",
              {355: (1747, "GH_MINUS", "under"), 356: (1746, "GH_PLUS", "over")}),
        624: ("Away total", TOTALS, 2, MATCH, "away", "total",
              {357: (1757, "GA_MINUS", "under"), 358: (1756, "GA_PLUS", "over")}),
    },
    "B": {
        558: ("1x2", WINNER, 3, MATCH, None, None,
              {1: (1592, "KI_1", "home"), 2: (1593, "KI_X", "draw"), 3: (1594, "KI_2", "away")}),
        140: ("Winner (incl. overtime)", WINNER, 2, MATCH, None, None,
              {50291: (342, "FT_OT_1", "home"), 50293: (343, "FT_OT_2", "away")}),
        150: ("Total (incl. overtime)", TOTALS, 2, MATCH, None, "total",
              {50444: (363, "OT_UNDER", "under"), 50445: (362, "OT_OVER", "over")}),
        263: ("1st half - total", TOTALS, 2, "half1", None, "total",
              {50979: (779, "PO1P_OVER", "over"), 50980: (780, "PO1P_UNDER", "under")}),
        268: ("1st half - Home total", TOTALS, 2, "half1", "home", "total",
              {50982: (790, "PO1PH_UNDER", "under"), 50983: (789, "PO1PH_OVER", "over")}),
        273: ("1st half - Away total", TOTALS, 2, "half1", "away", "total",
              {50984: (800, "PO1PA_UNDER", "under"), 50985: (799, "PO1PA_OVER", "over")}),
        362: ("Home total (incl. overtime)", TOTALS, 2, MATCH, "home", "total",
              {50466: (1076, "OT_H_UNDER", "under"), 50467: (1075, "OT_H_OVER", "over")}),
        364: ("Away total (incl. overtime)", TOTALS, 2, MATCH, "away", "total",
              {50478: (1080, "OT_A_UNDER", "under"), 50479: (1079, "OT_A_OVER", "over")}),
        684: ("1st half - 1x2", WINNER, 3, "half1", None, None,
              {4: (2048, "P_1", "home"), 5: (2049, "P_X", "draw"), 6: (2050, "P_2", "away")}),
    },
    "HB": {
        563: ("1x2", WINNER, 3, MATCH, None, None,
              {1: (1607, "KI_1", "home"), 2: (1608, "KI_X", "draw"), 3: (1609, "KI_2", "away")}),
        586: ("Double chance", DOUBLE_CHANCE, 3, MATCH, None, None,
              {7: (1672, "DS_1X", "1X"), 8: (1673, "DS_12", "12"), 9: (1674, "DS_X2", "X2")}),
        593: ("Draw no bet", DRAW_NO_BET, 2, MATCH, None, None,
              {264: (1687, "G_W1", "home"), 265: (1688, "G_W2", "away")}),
        615: ("Total", TOTALS, 2, MATCH, None, "total",
              {227: (1738, "G_PLUS", "over"), 228: (1739, "G_MINUS", "under")}),
        620: ("Home total", TOTALS, 2, MATCH, "home", "total",
              {355: (1749, "GH_MINUS", "under"), 356: (1748, "GH_PLUS", "over")}),
        751: ("Away total", TOTALS, 2, MATCH, "away", "total",
              {357: (2148, "GA_MINUS", "under"), 358: (2147, "GA_PLUS", "over")}),
        686: ("1st half - 1x2", WINNER, 3, "half1", None, None,
              {4: (2054, "P_1", "home"), 5: (2055, "P_X", "draw"), 6: (2056, "P_2", "away")}),
    },
    "V": {
        1213: ("Winner", WINNER, 2, MATCH, None, None,
              {1: (3438, "KI_1", "home"), 3: (3439, "KI_2", "away")}),
        383: ("Total points", TOTALS, 2, MATCH, None, "total",
              {50885: (1126, "GPO_MINUS", "under"), 50887: (1125, "GPO_PLUS", "over")}),
    },
    "TT": {
        1211: ("Winner", WINNER, 2, MATCH, None, None,
              {1: (3434, "KI_1", "home"), 3: (3435, "KI_2", "away")}),
        382: ("Total points", TOTALS, 2, MATCH, None, "total",
              {50885: (1124, "GPO_MINUS", "under"), 50887: (1123, "GPO_PLUS", "over")}),
    },
}


def _safe_price(price):
    if isinstance(price, bool) or not isinstance(price, (int, float)):
        return None
    try:
        f = float(price)
    except OverflowError:
        return None
    return f if valid_price(f) else None


def _clean_id(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    if isinstance(value, int) and abs(value) >= 10**30:
        return None
    s = str(value).strip()
    return s or None


def _ms_to_sec(value, field):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ContractError(f"MonacoBet: neplatný čas {field}")
    try:
        sec = value / 1000
    except OverflowError:
        raise ContractError(f"MonacoBet: pretečenie času {field}") from None
    if not math.isfinite(sec):
        raise ContractError(f"MonacoBet: nekonečný čas {field}")
    return sec


def _semantics(sport, row, sv, cells, descriptions, meta):
    if not row or not isinstance(sv, str):
        return None
    caption, family, way, period, side, kind, roles = row
    if (meta.get("sport") != sport or meta.get("caption") != caption
            or {c["tt"] for c in cells} != roles.keys()):
        return None
    for cell, pick in zip(cells, descriptions):
        tt = cell["tt"]
        if pick.get("tipTypeCode") != tt or (cell.get("bpc"), pick.get("tipTypeName")) != roles[tt][:2]:
            return None
        if family == HANDICAP and pick.get("caption") != ("HC 1 {+hcp}" if tt == 53877 else "HC 2 {-hcp}"):
            return None
    line = unit = None
    if kind:
        # Bez dôkazu o vrátení/rozdelení vkladu nepreberáme celé ani štvrťové čiary.
        head, _, tail = sv.partition("=")
        if head != kind or not tail.endswith(".5") or not tail.removeprefix("-")[:-2].isascii() \
                or not tail.removeprefix("-")[:-2].isdigit():
            return None
        line = float(tail)
        if not math.isfinite(line):
            return None
        unit = "points" if sport in ("B", "V", "TT") else "goals"
        if tail != str(line) or abs(line) > (400 if unit == "points" else 100) or (family == TOTALS and line <= 0):
            return None
    elif sv != "NULL":
        return None
    scope = NOT_APPLICABLE if sport in ("V", "TT") else REGULATION
    if sport == "B" and "(incl. overtime)" in caption:
        scope = OVERTIME
    return Semantics(family, way, period, scope, unit, line=line, side=side)


def _market(sport, bc, sv, cells, labels, at):
    picks = labels["betPickMap"]
    bet_map = labels["betMap"]
    descriptions = [p if isinstance((p := picks.get(f"{c['tt']}_{sport}")), Mapping) else {} for c in cells]
    codes = {p.get("betCode") for p in descriptions}
    raw_meta = bet_map.get(str(next(iter(codes)))) if len(codes) == 1 else None
    meta = raw_meta if isinstance(raw_meta, Mapping) else {}
    row = RULES.get(sport, {}).get(bc)
    semantics = _semantics(sport, row, sv, cells, descriptions, meta)

    selections = []
    seen_sids = set()
    for c, pick in zip(cells, descriptions):
        tt = c["tt"]
        sid = str(tt)
        if sid in seen_sids:
            continue
        seen_sids.add(sid)
        raw_label = pick.get("label") if isinstance(pick.get("label"), str) and pick.get("label") else None
        raw_cap = pick.get("caption") if isinstance(pick.get("caption"), str) and pick.get("caption") else None
        selections.append(Selection(
            sid, raw_label or raw_cap or sid,
            _safe_price(c.get("ov")), OPEN if c.get("s") == "U" else SUSPENDED,
            row[6][tt][2] if semantics else None, extra=c))
    mkt_cap = meta.get("caption")
    mkt_name = mkt_cap if isinstance(mkt_cap, str) and mkt_cap else str(bc)
    return Market(f"{bc}:{sv}", mkt_name, tuple(selections), type_id=str(bc),
                  semantics=semantics,
                  note=None if semantics else "neoverený typ, variant alebo zostava výsledkov",
                  observed_at=at, confirmed_at=at, transport="rest", extra={"sv": sv})


def fixture(raw, labels, at, detail):
    if not isinstance(raw, Mapping):
        raise ContractError("MonacoBet: zápas musí byť objekt")
    if (not isinstance(labels, Mapping)
            or not isinstance(labels.get("betPickMap"), Mapping)
            or not isinstance(labels.get("betMap"), Mapping)):
        raise ContractError("MonacoBet: chýbajúce alebo neplatné labels")
    fid = _clean_id(raw.get("id"))
    if fid is None:
        raise ContractError("MonacoBet: chýba platné id zápasu")
    sport = raw.get("sport")
    if not isinstance(sport, str) or not sport.strip():
        raise ContractError("MonacoBet: chýba platný šport")
    home, away = raw.get("home"), raw.get("away")
    if not isinstance(home, str) or not isinstance(away, str):
        raise ContractError("MonacoBet: chýbajú účastníci zápasu")
    league_name = raw.get("leagueName")
    if not isinstance(league_name, str):
        raise ContractError("MonacoBet: neplatný názov ligy")
    league_id = _clean_id(raw.get("leagueId"))
    if league_id is None:
        raise ContractError("MonacoBet: chýba platné leagueId")
    if "status" not in raw or not isinstance(raw.get("blocked"), bool):
        raise ContractError("MonacoBet: chýba status alebo blocked")
    start = _ms_to_sec(raw.get("kickOffTime"), "kickOffTime")
    source_ts = _ms_to_sec(raw.get("tmstmp"), "tmstmp")
    bet_map = raw.get("betMap")
    if not isinstance(bet_map, Mapping):
        raise ContractError("MonacoBet: betMap musí byť objekt")
    groups = defaultdict(list)
    for tip, variants in bet_map.items():
        if not isinstance(variants, Mapping):
            raise ContractError("MonacoBet: betMap[] musí byť objekt")
        for spec, cell in variants.items():
            if not isinstance(cell, Mapping):
                raise ContractError("MonacoBet: bunka betMap musí byť objekt")
            tt, sv, bc = cell.get("tt"), cell.get("sv"), cell.get("bc")
            if (isinstance(tt, bool) or not isinstance(tt, int) or abs(tt) >= 10**30
                    or isinstance(bc, bool) or not isinstance(bc, int) or abs(bc) >= 10**30
                    or not isinstance(sv, str)):
                raise ContractError("MonacoBet: neplatná identita bunky (tt/bc/sv)")
            if str(tt) != tip or sv != spec:
                raise ValueError("nejednoznačná identita výberu")
            groups[bc, spec].append(cell)
    markets = tuple(_market(sport, bc, sv, cells, labels, at) for (bc, sv), cells in groups.items())
    br, source = raw.get("brMatchId"), raw.get("sourceId")
    paired = type(br) is int and 0 < br < 10**18 and source == f"BR_{br}"
    claimed = br is not None or (isinstance(source, str) and source.startswith("BR_"))
    return Fixture(fid, f"{home} – {away}", sport, at, MAX_AGE, markets,
                   sport=SPORTS.get(sport), competition=league_name,
                   refs={"sportradar": str(br)} if paired else {}, identity_conflict=claimed and not paired,
                   competition_id=league_id, home=home, away=away,
                   start=start, observed_at=at, source_ts=source_ts,
                   status=OPEN if raw["status"] == 0 and raw["blocked"] is False else SUSPENDED,
                   complete=detail, extra={k: v for k, v in raw.items() if k != "betMap"})
