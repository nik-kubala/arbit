"""MonacoBet: natívne skupiny bc + celý špecifikátor sv, bez filtra športov či typov."""
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, replace
import functools
import itertools
import math

from ...ingestion.contract import (BTTS, COMBO, DOUBLE_CHANCE, DRAW_NO_BET, HANDICAP, MATCH, NOT_APPLICABLE,
                                   ODD_EVEN, OPEN, OVERTIME, RANGE, REGULATION, SUSPENDED, TOTALS, WINNER,
                                   ContractError, Fixture, Market, Selection, Semantics, valid_price)

MAX_AGE = 120.0
SPORTS = {"S": "soccer", "H": "icehockey", "T": "tennis", "TT": "tabletennis",
          "V": "volleyball", "B": "basketball", "HB": "handball"}
_LINE_LIMIT = {"goals": 100, "points": 400, "games": 80, "sets": 7, "corners": 40}
_COMBO_ROLES = {WINNER: ("home", "draw", "away"), TOTALS: ("over", "under"), BTTS: ("yes", "no")}


@dataclass(frozen=True, slots=True)
class Rule:
    """Overené pravidlo klasifikácie pre dvojicu (natívny šport, bc).

    `caption`: buď presný názov v `betMap` pri jednotnom `betCode`, alebo mapa `{betCode: caption}`
    pri trhoch, ktorých bunky v `betPickMap` odkazujú na viac konkrétnych `betCode`.
    `roles`: `{tt: (bpc, tipTypeName_alebo_None, rola)}` alebo `{tt: (bpc, tipTypeName_alebo_None, rola, pin)}`.
    Ak `tipTypeName` je text, kontroluje sa presný `pick["tipTypeName"]`; ak je `pin` zadaný, pri `tipTypeName`
    kontroluje `pick["caption"]` (napr. pri známom preklepe v slovenskom `label` alebo orientácii handicapu),
    a bez `tipTypeName` (živé pasívne vzorky bez `ttg_lang`) kontroluje `(pick["label"] or pick["caption"])`.
    """
    caption: str | Mapping[int, str]
    family: str
    way: int
    period: str
    roles: Mapping[int, tuple]
    side: str | None = None
    unit: str | None = None
    kind: str | None = None
    scope: str = REGULATION
    period_spec: tuple[str, str, frozenset[str]] | None = None
    sv_exact: str | None = None
    parts: tuple[Semantics, ...] = ()
    fixed_line: float | None = None


_W3_M = Semantics(WINNER, 3, MATCH, REGULATION)
_W3_H1 = Semantics(WINNER, 3, "half1", REGULATION)
_W3_H2 = Semantics(WINNER, 3, "half2", REGULATION)
_B_M = Semantics(BTTS, 2, MATCH, REGULATION)
_B_H1 = Semantics(BTTS, 2, "half1", REGULATION)
_B_H2 = Semantics(BTTS, 2, "half2", REGULATION)
_T_M_G = Semantics(TOTALS, 2, MATCH, REGULATION, "goals")
_T_H1_G = Semantics(TOTALS, 2, "half1", REGULATION, "goals")
_T_H2_G = Semantics(TOTALS, 2, "half2", REGULATION, "goals")

_SETS_1_5 = frozenset({"1", "2", "3", "4", "5"})
_Q_1_3 = frozenset({"1", "2", "3"})
_P_1_3 = frozenset({"1", "2", "3"})

# Futbal S: PERIX čl. 7 bod 3 (základná hracia doba bez predĺženia/rozstrelu; futbal 2×45) + čl. 7.1
# bod 1 (xii) „v zápase“ = len základná doba a (xv) handicap = náskok + výsledok v základnej dobe;
# popisy/kódy z ttg_lang (`fixtures/labels.json`) a živých pasívnych snímok.
RESULT = {1: (1574, "KI_1", "home"), 2: (1575, "KI_X", "draw"), 3: (1576, "KI_2", "away")}
H1TOTAL = {229: (773, "GP_PLUS", "over"), 230: (774, "GP_MINUS", "under")}
TABLE: dict[int, Rule] = {
    552: Rule("1x2", WINNER, 3, MATCH, RESULT),
    681: Rule("1st half - 1x2", WINNER, 3, "half1",
              {4: (2039, "P_1", "home"), 5: (2040, "P_X", "draw"), 6: (2041, "P_2", "away")}),
    287: Rule("2nd half - 1x2", WINNER, 3, "half2",
              {235: (855, "P2_1", "home"), 236: (856, "P2_X", "draw"), 237: (857, "P2_2", "away")}),
    581: Rule("Double chance", DOUBLE_CHANCE, 3, MATCH,
              {7: (1657, "DS_1X", "1X"), 8: (1658, "DS_12", "12"), 9: (1659, "DS_X2", "X2")}),
    692: Rule("1st half - double chance", DOUBLE_CHANCE, 3, "half1",
              {397: (2072, "P_1X", "1X"), 398: (2073, "P_12", "12"), 399: (2074, "P_X2", "X2")}),
    292: Rule("2nd half - double chance", DOUBLE_CHANCE, 3, "half2",
              {608: (870, "DS_DP_1X", "1X"), 609: (871, "DS_DP_12", "12"), 610: (872, "DS_DP_X2", "X2")}),
    587: Rule("Draw no bet", DRAW_NO_BET, 2, MATCH,
              {264: (1675, "G_W1", "home"), 265: (1676, "G_W2", "away")}),
    695: Rule("1st half - draw no bet", DRAW_NO_BET, 2, "half1",
              {611: (2081, "G_W1_PP", "home"), 612: (2082, "G_W2_PP", "away")}),
    294: Rule("2nd half - draw no bet", DRAW_NO_BET, 2, "half2",
              {613: (876, "G_W1_DP", "home"), 614: (877, "G_W2_DP", "away")}),
    636: Rule("Both teams to score", BTTS, 2, MATCH,
              {272: (1780, "GGG", "yes"), 273: (1781, "GNG", "no")}),
    279: Rule("1st half - both teams to score", BTTS, 2, "half1",
              {291: (811, "GG_1", "yes"), 292: (812, "NG_1", "no")}),
    309: Rule("2nd half - both teams to score", BTTS, 2, "half2",
              {299: (907, "GG2", "yes"), 300: (908, "NG2", "no")}),
    610: Rule("Total", TOTALS, 2, MATCH,
              {227: (1727, "G_PLUS", "over"), 228: (1728, "G_MINUS", "under")}, unit="goals", kind="total"),
    616: Rule("Home total", TOTALS, 2, MATCH,
              {355: (1741, "GH_MINUS", "under"), 356: (1740, "GH_PLUS", "over")},
              side="home", unit="goals", kind="total"),
    621: Rule("Away total", TOTALS, 2, MATCH,
              {357: (1751, "GA_MINUS", "under"), 358: (1750, "GA_PLUS", "over")},
              side="away", unit="goals", kind="total"),
    260: Rule("1st half - total", TOTALS, 2, "half1", H1TOTAL, unit="goals", kind="total"),
    265: Rule("1st half - Home total", TOTALS, 2, "half1",
              {371: (784, "G1H_MINUS", "under"), 372: (783, "G1H_PLUS", "over")},
              side="home", unit="goals", kind="total"),
    270: Rule("1st half - Away total", TOTALS, 2, "half1",
              {373: (794, "G1A_MINUS", "under"), 374: (793, "G1A_PLUS", "over")},
              side="away", unit="goals", kind="total"),
    301: Rule("2nd half - total", TOTALS, 2, "half2",
              {390: (892, "OU_2P_UNDER", "under"), 392: (891, "OU_2P_OVER", "over")}, unit="goals", kind="total"),
    304: Rule("2nd half - Home total", TOTALS, 2, "half2",
              {393: (898, "OU_2PH_UNDER", "under"), 394: (897, "OU_2PH_OVER", "over")},
              side="home", unit="goals", kind="total"),
    305: Rule("2nd half - Away total", TOTALS, 2, "half2",
              {395: (900, "OU_2PA_UNDER", "under"), 396: (899, "OU_2PA_OVER", "over")},
              side="away", unit="goals", kind="total"),
    604: Rule("Handicap", HANDICAP, 2, MATCH,
              {53877: (1715, "H2W_1", "home", "HC 1 {+hcp}"),
               53878: (1716, "H2W_2", "away", "HC 2 {-hcp}")},
              unit="goals", kind="hcp"),
    # Kombinované trhy (všetky overené v `fixtures/detail.json` + `labels.json`, iba .5 čiary)
    650: Rule("1x2 & total", COMBO, 6, MATCH,
              {359: (1822, "K1_MINUS", "home+under"), 360: (1823, "K1_PLUS", "home+over"),
               50611: (1824, "KX_MINUS", "draw+under"), 50612: (1825, "KX_PLUS", "draw+over"),
               361: (1826, "K2_MINUS", "away+under"), 362: (1827, "K2_PLUS", "away+over")},
              unit="goals", kind="total", parts=(_W3_M, _T_M_G)),
    647: Rule("1x2 & both teams to score", COMBO, 6, MATCH,
              {365: (1806, "K1_GG", "home+yes"), 282: (1807, "SW_1", "home+no"),
               512: (1808, "KI_X_GG", "draw+yes"), 513: (1809, "KI_X_NG", "draw+no"),
               366: (1810, "K2_GG", "away+yes"), 283: (1811, "SW_2", "away+no")},
              parts=(_W3_M, _B_M)),
    # Kanonické poradie častí v kontrakte: (TOTALS, BTTS) -> roly over+yes / under+yes / over+no / under+no.
    649: Rule("Total & both teams to score", COMBO, 4, MATCH,
              {50904: (1818, "GG_OVER", "over+yes"), 50903: (1819, "GG_UNDER", "under+yes"),
               51623: (1820, "NG_OVER", "over+no"), 51622: (1821, "NG_UNDER", "under+no")},
              unit="goals", kind="total", parts=(_T_M_G, _B_M)),
    658: Rule("Halftime/fulltime", COMBO, 9, MATCH,
              {10: (1947, "PK_1_1", "home+home"), 11: (1948, "PK_1_X", "home+draw"),
               12: (1949, "PK_1_2", "home+away"), 13: (1950, "PK_X_1", "draw+home"),
               14: (1951, "PK_X_X", "draw+draw"), 15: (1952, "PK_X_2", "draw+away"),
               16: (1953, "PK_2_1", "away+home"), 17: (1954, "PK_2_X", "away+draw"),
               18: (1955, "PK_2_2", "away+away")},
              parts=(_W3_H1, _W3_M)),
    873: Rule("Halftime/fulltime & total", COMBO, 18, MATCH,
              {51226: (2542, "PK_1_1_UNDER", "home+home+under"), 51227: (2551, "PK_1_1_OVER", "home+home+over"),
               51228: (2543, "PK_1_X_UNDER", "home+draw+under"), 51229: (2552, "PK_1_X_OVER", "home+draw+over"),
               51230: (2544, "PK_1_2_UNDER", "home+away+under"), 51231: (2553, "PK_1_2_OVER", "home+away+over"),
               51232: (2545, "PK_X_1_UNDER", "draw+home+under"), 51233: (2554, "PK_X_1_OVER", "draw+home+over"),
               51234: (2546, "PK_X_X_UNDER", "draw+draw+under"), 51235: (2555, "PK_X_X_OVER", "draw+draw+over"),
               51236: (2547, "PK_X_2_UNDER", "draw+away+under"), 51237: (2556, "PK_X_2_OVER", "draw+away+over"),
               51238: (2548, "PK_2_1_UNDER", "away+home+under"), 51239: (2557, "PK_2_1_OVER", "away+home+over"),
               51240: (2549, "PK_2_X_UNDER", "away+draw+under"), 51241: (2558, "PK_2_X_OVER", "away+draw+over"),
               51242: (2550, "PK_2_2_UNDER", "away+away+under"), 51243: (2559, "PK_2_2_OVER", "away+away+over")},
              unit="goals", kind="total", parts=(_W3_H1, _W3_M, _T_M_G)),
    874: Rule("Halftime/fulltime & 1st half total", COMBO, 18, MATCH,
              {51298: (2560, "PK_1_1_P1UNDER", "home+home+under"), 51299: (2569, "PK_1_1_P1OVER", "home+home+over"),
               51300: (2561, "PK_1_X_P1UNDER", "home+draw+under"), 51301: (2570, "PK_1_X_P1OVER", "home+draw+over"),
               51302: (2562, "PK_1_2_P1UNDER", "home+away+under"), 51303: (2571, "PK_1_2_P1OVER", "home+away+over"),
               51304: (2563, "PK_X_1_P1UNDER", "draw+home+under"), 51305: (2572, "PK_X_1_P1OVER", "draw+home+over"),
               51306: (2564, "PK_X_X_P1UNDER", "draw+draw+under"), 51307: (2573, "PK_X_X_P1OVER", "draw+draw+over"),
               51308: (2565, "PK_X_2_P1UNDER", "draw+away+under"), 51309: (2574, "PK_X_2_P1OVER", "draw+away+over"),
               51310: (2566, "PK_2_1_P1UNDER", "away+home+under"), 51311: (2575, "PK_2_1_P1OVER", "away+home+over"),
               51312: (2567, "PK_2_X_P1UNDER", "away+draw+under"), 51313: (2576, "PK_2_X_P1OVER", "away+draw+over"),
               51314: (2568, "PK_2_2_P1UNDER", "away+away+under"), 51315: (2577, "PK_2_2_P1OVER", "away+away+over")},
              unit="goals", kind="total", parts=(_W3_H1, _W3_M, _T_H1_G)),
    283: Rule("1st half - 1x2 & total", COMBO, 6, MATCH,
              {51140: (823, "MBTP1_1_1_UNDER", "home+under"), 51143: (824, "MBTP1_1_1_OVER", "home+over"),
               51141: (825, "MBTP1_1_X_UNDER", "draw+under"), 51144: (826, "MBTP1_1_X_OVER", "draw+over"),
               51142: (827, "MBTP1_1_2_UNDER", "away+under"), 51145: (828, "MBTP1_1_2_OVER", "away+over")},
              unit="goals", kind="total", parts=(_W3_H1, _T_H1_G)),
    220: Rule("2nd half - 1x2 & total", COMBO, 6, MATCH,
              {50872: (635, "G2P1_2P_UNDER", "home+under"), 50873: (636, "G2P1_2P_OVER", "home+over"),
               202685: (637, "S_2ndhalf1x2Andtotal_XAndTotal", "draw+under"),
               202686: (632, "S_2ndhalf1x2Andtotal_XAndOver", "draw+over"),
               50874: (633, "G2P2_2P_UNDER", "away+under"), 50875: (634, "G2P2_2P_OVER", "away+over")},
              unit="goals", kind="total", parts=(_W3_H2, _T_H2_G)),
    282: Rule("1st half - 1x2 & both teams to score", COMBO, 6, MATCH,
              {635: (817, "P1_PGG", "home+yes"), 638: (818, "P1_PNG", "home+no"),
               636: (819, "PX_PGG", "draw+yes"), 639: (820, "PX_PNG", "draw+no"),
               637: (821, "P2_PGG", "away+yes"), 640: (822, "P2_PNG", "away+no")},
              parts=(_W3_H1, _B_H1)),
    219: Rule("2nd half - 1x2 & both teams to score", COMBO, 6, MATCH,
              {654: (626, "D1_DGG", "home+yes"), 657: (627, "D1_DNG", "home+no"),
               655: (628, "DX_DGG", "draw+yes"), 658: (629, "DX_DNG", "draw+no"),
               656: (630, "D2_DGG", "away+yes"), 659: (631, "D2_DNG", "away+no")},
              parts=(_W3_H2, _B_H2)),
    # Intervalové počty gólov (presný počet a multigóly; `bridge.py` zlučuje spoločné intervaly).
    154: Rule("Exact goals", RANGE, 1, MATCH,
              {319: (376, "G0", "0:0", "0"), 320: (377, "G1", "1:1", "1"),
               221: (378, "G2", "2:2", "2"), 222: (379, "G3", "3:3", "3"),
               321: (380, "G4", "4:4", "4")},
              unit="goals", sv_exact="variant=sr:exact_goals:6+"),
    156: Rule("Home exact goals", RANGE, 1, MATCH,
              {239: (403, "G_NEDAJE_DOMACIN", "0:0", "0"), 323: (404, "H1", "1:1", "1"),
               324: (405, "H2", "2:2", "2"), 276: (406, "H3_PLUS", "3:", "3+")},
              side="home", unit="goals", sv_exact="variant=sr:exact_goals:3+"),
    158: Rule("Away exact goals", RANGE, 1, MATCH,
              {241: (416, "G_NEDAJE_GOST", "0:0", "0"), 325: (417, "A1", "1:1", "1"),
               326: (418, "A2", "2:2", "2"), 277: (419, "A3_PLUS", "3:", "3+")},
              side="away", unit="goals", sv_exact="variant=sr:exact_goals:3+"),
    532: Rule("1st half - exact goals", RANGE, 1, "half1",
              {267: (1476, "G1P0", "0:0", "0"), 268: (1477, "G1P1", "1:1", "1"),
               777: (1478, "G1P2", "2:2", "2"), 209: (1479, "G1P3_PLUS", "3:", "3+")},
              unit="goals", sv_exact="variant=sr:exact_goals:3+"),
    # Pozor: DualSoft `214_S.label` má preklep „1. polčase“, no `betMap[540].caption`, `tipTypeName='G2P2_PLUS'`
    # aj `caption='2+'` dokazujú 2. polčas – viažeme sa na `tipTypeName` a `caption`, nie na slovenský `label`.
    540: Rule("2nd half - exact goals", RANGE, 1, "half2",
              {269: (1514, "G2P0", "0:0", "0"), 270: (1515, "G2P1", "1:1", "1"),
               214: (1516, "G2P2_PLUS", "2:", "2+")},
              unit="goals", sv_exact="variant=sr:exact_goals:2+"),
    224: Rule({224: "Multigoals", 1658: "Multigoals"}, RANGE, 1, MATCH,
              {807: (672, "PG_PX", "0:0", "Nikto"), 278: (656, "G1_2", "1:2", "1-2"),
               279: (657, "G1_3", "1:3", "1-3"), 280: (658, "G1_4", "1:4", "1-4"),
               380: (659, "G1_5", "1:5", "1-5"), 381: (660, "G1_6", "1:6", "1-6"),
               23: (661, "G2_3", "2:3", "2-3"), 243: (662, "G2_4", "2:4", "2-4"),
               333: (663, "G2_5", "2:5", "2-5"), 220: (664, "G2_6", "2:6", "2-6"),
               244: (665, "G3_4", "3:4", "3-4"), 281: (666, "G3_5", "3:5", "3-5"),
               382: (667, "G3_6", "3:6", "3-6"), 379: (668, "G4_5", "4:5", "4-5"),
               26: (669, "G4_6", "4:6", "4-6"), 383: (670, "G5_6", "5:6", "5-6"),
               28: (671, "G7_PLUS", "7:", "7+")},
              unit="goals"),
    228: Rule({228: "1st half - multigoals", 1932: "1st Half - First Team to Score"}, RANGE, 1, "half1",
              {793: (698, "PG_P1_X", "0:0", "Nikto"), 476: (694, "G1P1_2", "1:2", "1-2"),
               477: (695, "G1P1_3", "1:3", "1-3"), 212: (696, "G1P2_3", "2:3", "2-3")},
              unit="goals"),
    229: Rule({229: "2nd half - multigoals", 1933: "2nd Half - First Team to Score"}, RANGE, 1, "half2",
              {800: (703, "PG_P2_X", "0:0", "Nikto"), 606: (699, "G2P1_2", "1:2", "1-2"),
               607: (700, "G2P1_3", "1:3", "1-3"), 218: (701, "G2P2_3", "2:3", "2-3")},
              unit="goals"),
    # Pár/Nepár gólov (overené v `fixtures/detail.json` + `labels.json`; Párny=even, Nepárny=odd).
    625: Rule("Odd/even", ODD_EVEN, 2, MATCH,
              {231: (1759, "G_PAR", "even", "Párny"), 232: (1758, "G_NEPAR", "odd", "Nepárny")},
              unit="goals"),
    274: Rule("1st half - odd/even", ODD_EVEN, 2, "half1",
              {50051: (802, "G_PAR_1P", "even", "Párny"), 50052: (801, "G_NEPAR_1P", "odd", "Nepárny")},
              unit="goals"),
    306: Rule("2nd half - odd/even", ODD_EVEN, 2, "half2",
              {50200: (902, "G_2P_PAR", "even", "Párny"), 50201: (901, "G_2P_NEPAR", "odd", "Nepárny")},
              unit="goals"),
    632: Rule("Home odd/even", ODD_EVEN, 2, MATCH,
              {486: (1773, "H_G_PAR", "even", "Párny"), 487: (1772, "H_G_NEPAR", "odd", "Nepárny")},
              side="home", unit="goals"),
    634: Rule("Away odd/even", ODD_EVEN, 2, MATCH,
              {488: (1777, "A_G_PAR", "even", "Párny"), 489: (1776, "A_G_NEPAR", "odd", "Nepárny")},
              side="away", unit="goals"),
    # Futbalové rohy v riadnom čase (overené v `fixtures/detail.json` + `labels.json`; karty 1164..1187
    # a posledný roh 1190/1198 ostávajú zámerne bez pravidla).
    1192: Rule("Total corners", TOTALS, 2, MATCH,
               {51667: (3379, "CR_2WAY_OVER", "over", "Viac"),
                51666: (3380, "CR_2WAY_UNDER", "under", "Menej")},
               unit="corners", kind="total"),
    1193: Rule("Home total corners", TOTALS, 2, MATCH,
               {50073: (3381, "HOME_OVER_CORNERS", "over", "Viac"),
                50072: (3382, "HOME_UNDER_CORNERS", "under", "Menej")},
               side="home", unit="corners", kind="total"),
    1194: Rule("Away total corners", TOTALS, 2, MATCH,
               {50075: (3383, "AWAY_OVER_CORNERS", "over", "Viac"),
                50074: (3384, "AWAY_UNDER_CORNERS", "under", "Menej")},
               side="away", unit="corners", kind="total"),
    1200: Rule("1st half - total corners", TOTALS, 2, "half1",
               {51669: (3398, "CR_P1_2WAY_OVER", "over", "viac"),
                51668: (3399, "CR_P1_2WAY_UNDER", "under", "menej")},
               unit="corners", kind="total"),
    1195: Rule("Odd/even corners", ODD_EVEN, 2, MATCH,
               {51108: (3386, "CR_EVEN", "even", "Párny"),
                51109: (3385, "CR_ODD", "odd", "Nepárny")},
               unit="corners"),
    1205: Rule("1st half - odd/even corners", ODD_EVEN, 2, "half1",
               {51110: (3413, "CR_P1_EVEN", "even", "Párny"),
                51111: (3412, "CR_P1_ODD", "odd", "Nepárny")},
               unit="corners"),
    1188: Rule("Corner 1x2", HANDICAP, 3, MATCH,
               {51102: (3368, "CR_DUEL_1", "home", "1"),
                51103: (3369, "CR_DUEL_X", "draw", "X"),
                51104: (3370, "CR_DUEL_2", "away", "2")},
               unit="corners", fixed_line=0.0),
    1196: Rule("1st half - corner 1x2", HANDICAP, 3, "half1",
               {51105: (3387, "CR_DUEL_P1_1", "home", "1"),
                51106: (3388, "CR_DUEL_P1_X", "draw", "X"),
                51107: (3389, "CR_DUEL_P1_2", "away", "2")},
               unit="corners", fixed_line=0.0),
    534: Rule("Corner range", RANGE, 1, MATCH,
              {52902: (1492, "CR_0_8", "0:8", "0-8"),
               52903: (1493, "CR_9_11", "9:11", "9-11"),
               52904: (1494, "CR_12PLUS", "12:", "12+")},
              unit="corners", sv_exact="variant=sr:point_range:12+"),
    535: Rule("Home corner range", RANGE, 1, MATCH,
              {51118: (1495, "CRH0_2", "0:2", "0-2"),
               51119: (1496, "CRH3_4", "3:4", "3-4"),
               51120: (1497, "CRH5_6", "5:6", "5-6"),
               51121: (1498, "CRH7PLUS", "7:", "7+")},
              side="home", unit="corners", sv_exact="variant=sr:point_range:7+"),
    536: Rule("Away corner range", RANGE, 1, MATCH,
              {51122: (1499, "CRA0_2", "0:2", "0-2"),
               51123: (1500, "CRA3_4", "3:4", "3-4"),
               51124: (1501, "CRA5_6", "5:6", "5-6"),
               51125: (1502, "CRA7PLUS", "7:", "7+")},
              side="away", unit="corners", sv_exact="variant=sr:point_range:7+"),
    537: Rule("1st half - corner range", RANGE, 1, "half1",
              {52905: (1503, "CR1P_0_4", "0:4", "0-4"),
               52906: (1504, "CR1P_5_6", "5:6", "5-6"),
               52907: (1505, "CR1P_7PLUS", "7:", "7+")},
              unit="corners", sv_exact="variant=sr:point_range:7+_2"),
    1203: Rule("1st half - Home exact corners", RANGE, 1, "half1",
               {51126: (3404, "CRHP1_0_1", "0:1", "0-1"),
                51127: (3405, "CRHP1_2", "2:2", "2"),
                51128: (3406, "CRHP1_3", "3:3", "3"),
                51129: (3407, "CRHP1_4PLUS", "4:", "4+")},
               side="home", unit="corners"),
    1204: Rule("1st half - Away exact corners", RANGE, 1, "half1",
               {51130: (3408, "CRAP1_0_1", "0:1", "0-1"),
                51131: (3409, "CRAP1_2", "2:2", "2"),
                51132: (3410, "CRAP1_3", "3:3", "3"),
                51133: (3411, "CRAP1_4PLUS", "4:", "4+")},
               side="away", unit="corners"),
}

# PERIX čl. 7 bod 3, 7.1 (xii); výnimky s predĺžením iba pri explicitnom OT v ttg_lang.
# Basketbal 2. polčas / 4. štvrtina a hokejové OT+nájazdy (bc 303/353/354) ostávajú zámerne bez pravidla.
RULES: dict[str, dict[int, Rule]] = {
    "S": TABLE,
    "H": {
        562: Rule("1x2", WINNER, 3, MATCH,
                  {1: (1604, "KI_1", "home"), 2: (1605, "KI_X", "draw"), 3: (1606, "KI_2", "away")}),
        585: Rule("Double chance", DOUBLE_CHANCE, 3, MATCH,
                  {7: (1669, "DS_1X", "1X"), 8: (1670, "DS_12", "12"), 9: (1671, "DS_X2", "X2")}),
        592: Rule("Draw no bet", DRAW_NO_BET, 2, MATCH,
                  {264: (1685, "G_W1", "home"), 265: (1686, "G_W2", "away")}),
        614: Rule("Total", TOTALS, 2, MATCH,
                  {227: (1736, "G_PLUS", "over"), 228: (1737, "G_MINUS", "under")}, unit="goals", kind="total"),
        619: Rule("Home total", TOTALS, 2, MATCH,
                  {355: (1747, "GH_MINUS", "under"), 356: (1746, "GH_PLUS", "over")},
                  side="home", unit="goals", kind="total"),
        624: Rule("Away total", TOTALS, 2, MATCH,
                  {357: (1757, "GA_MINUS", "under"), 358: (1756, "GA_PLUS", "over")},
                  side="away", unit="goals", kind="total"),
        638: Rule("Both teams to score {total}", BTTS, 2, MATCH,
                  {272: (1784, "GGG", "yes"), 273: (1785, "GNG", "no")}),
        652: Rule({652: "1x2 & total", 1894: "Home to win and total", 1895: "Away to win and total"},
                  COMBO, 6, MATCH,
                  {359: (1834, "K1_MINUS", "home+under"), 360: (1835, "K1_PLUS", "home+over"),
                   50611: (1836, "KX_MINUS", "draw+under"), 50612: (1837, "KX_PLUS", "draw+over"),
                   361: (1838, "K2_MINUS", "away+under"), 362: (1839, "K2_PLUS", "away+over")},
                  unit="goals", kind="total", parts=(_W3_M, _T_M_G)),
        812: Rule("{!periodnr} period - Home total", TOTALS, 2, MATCH,
                  {202484: (2379, None, "over",
                            "Celkový počet gólov $h v danej tretine bude vyšší ako stanovená hranica"),
                   202485: (2380, None, "under",
                            "Celkový počet gólov $h v danej tretine bude nižší ako stanovená hranica")},
                  side="home", unit="goals", kind="total", period_spec=("periodnr", "period", _P_1_3)),
        813: Rule("{!periodnr} period - Away total", TOTALS, 2, MATCH,
                  {202486: (2381, None, "over",
                            "Celkový počet gólov $a v danej tretine bude vyšší ako stanovená hranica"),
                   202487: (2382, None, "under",
                            "Celkový počet gólov $a v danej tretine bude nižší ako stanovená hranica")},
                  side="away", unit="goals", kind="total", period_spec=("periodnr", "period", _P_1_3)),
    },
    "B": {
        558: Rule("1x2", WINNER, 3, MATCH,
                  {1: (1592, "KI_1", "home"), 2: (1593, "KI_X", "draw"), 3: (1594, "KI_2", "away")}),
        140: Rule("Winner (incl. overtime)", WINNER, 2, MATCH,
                  {50291: (342, "FT_OT_1", "home"), 50293: (343, "FT_OT_2", "away")}, scope=OVERTIME),
        146: Rule("Handicap (incl. overtime)", HANDICAP, 2, MATCH,
                  {50430: (354, None, "home", "Handicap domáci $h vyhrá na základe handicapu"),
                   50431: (355, None, "away", "Handicap hostia $a vyhrá na základe handicapu")},
                  unit="points", kind="hcp", scope=OVERTIME),
        150: Rule("Total (incl. overtime)", TOTALS, 2, MATCH,
                  {50444: (363, "OT_UNDER", "under"), 50445: (362, "OT_OVER", "over")},
                  unit="points", kind="total", scope=OVERTIME),
        263: Rule("1st half - total", TOTALS, 2, "half1",
                  {50979: (779, "PO1P_OVER", "over"), 50980: (780, "PO1P_UNDER", "under")},
                  unit="points", kind="total"),
        268: Rule("1st half - Home total", TOTALS, 2, "half1",
                  {50982: (790, "PO1PH_UNDER", "under"), 50983: (789, "PO1PH_OVER", "over")},
                  side="home", unit="points", kind="total"),
        273: Rule("1st half - Away total", TOTALS, 2, "half1",
                  {50984: (800, "PO1PA_UNDER", "under"), 50985: (799, "PO1PA_OVER", "over")},
                  side="away", unit="points", kind="total"),
        362: Rule("Home total (incl. overtime)", TOTALS, 2, MATCH,
                  {50466: (1076, "OT_H_UNDER", "under"), 50467: (1075, "OT_H_OVER", "over")},
                  side="home", unit="points", kind="total", scope=OVERTIME),
        364: Rule("Away total (incl. overtime)", TOTALS, 2, MATCH,
                  {50478: (1080, "OT_A_UNDER", "under"), 50479: (1079, "OT_A_OVER", "over")},
                  side="away", unit="points", kind="total", scope=OVERTIME),
        684: Rule("1st half - 1x2", WINNER, 3, "half1",
                  {4: (2048, "P_1", "home"), 5: (2049, "P_X", "draw"), 6: (2050, "P_2", "away")}),
        # Štvrtiny Q1–Q3 sú jednoznačne riadny čas; Q4 ostáva bez pravidla (možné započítanie predĺženia).
        376: Rule("{!quarternr} quarter - 1x2", WINNER, 3, MATCH,
                  {201170: (1110, None, "home", "Domáci"),
                   201171: (1111, None, "draw", "Remíza"),
                   201172: (1112, None, "away", "Hostia")},
                  period_spec=("quarternr", "quarter", _Q_1_3)),
        378: Rule("{!quarternr} quarter - total", TOTALS, 2, MATCH,
                  {201175: (1115, None, "over", "{!quarternr} quarter - total_+ {total}"),
                   201176: (1116, None, "under", "{!quarternr} quarter - total_- {total}")},
                  unit="points", kind="total", period_spec=("quarternr", "quarter", _Q_1_3)),
        484: Rule("{!quarternr} quarter - draw no bet", DRAW_NO_BET, 2, MATCH,
                  {201340: (1375, None, "home", "Domáci"),
                   201341: (1376, None, "away", "Hostia")},
                  period_spec=("quarternr", "quarter", _Q_1_3)),
        871: Rule("{!quarternr} quarter - Home total", TOTALS, 2, MATCH,
                  {202963: (2538, None, "over", "{!quarternr} quarter - Home total_+ {total}"),
                   202964: (2539, None, "under", "{!quarternr} quarter - Home total_- {total}")},
                  side="home", unit="points", kind="total", period_spec=("quarternr", "quarter", _Q_1_3)),
        872: Rule("{!quarternr} quarter - Away total", TOTALS, 2, MATCH,
                  {202965: (2540, None, "over", "{!quarternr} quarter - Away total_+ {total}"),
                   202966: (2541, None, "under", "{!quarternr} quarter - Away total_- {total}")},
                  side="away", unit="points", kind="total", period_spec=("quarternr", "quarter", _Q_1_3)),
    },
    "HB": {
        563: Rule("1x2", WINNER, 3, MATCH,
                  {1: (1607, "KI_1", "home"), 2: (1608, "KI_X", "draw"), 3: (1609, "KI_2", "away")}),
        586: Rule("Double chance", DOUBLE_CHANCE, 3, MATCH,
                  {7: (1672, "DS_1X", "1X"), 8: (1673, "DS_12", "12"), 9: (1674, "DS_X2", "X2")}),
        593: Rule("Draw no bet", DRAW_NO_BET, 2, MATCH,
                  {264: (1687, "G_W1", "home"), 265: (1688, "G_W2", "away")}),
        615: Rule("Total", TOTALS, 2, MATCH,
                  {227: (1738, "G_PLUS", "over"), 228: (1739, "G_MINUS", "under")}, unit="goals", kind="total"),
        620: Rule("Home total", TOTALS, 2, MATCH,
                  {355: (1749, "GH_MINUS", "under"), 356: (1748, "GH_PLUS", "over")},
                  side="home", unit="goals", kind="total"),
        751: Rule("Away total", TOTALS, 2, MATCH,
                  {357: (2148, "GA_MINUS", "under"), 358: (2147, "GA_PLUS", "over")},
                  side="away", unit="goals", kind="total"),
        686: Rule("1st half - 1x2", WINNER, 3, "half1",
                  {4: (2054, "P_1", "home"), 5: (2055, "P_X", "draw"), 6: (2056, "P_2", "away")}),
        653: Rule({653: "1x2 & total", 1950: "Home Wins and Total", 1951: "Away Wins and Total"},
                  COMBO, 6, MATCH,
                  {359: (1843, "K1_MINUS", "home+under"), 360: (1844, "K1_PLUS", "home+over"),
                   50611: (1845, "KX_MINUS", "draw+under"), 50612: (1840, "KX_PLUS", "draw+over"),
                   361: (1841, "K2_MINUS", "away+under"), 362: (1842, "K2_PLUS", "away+over")},
                  unit="goals", kind="total", parts=(_W3_M, _T_M_G)),
    },
    "V": {
        1213: Rule("Winner", WINNER, 2, MATCH,
                   {1: (3438, "KI_1", "home"), 3: (3439, "KI_2", "away")}, scope=NOT_APPLICABLE),
        383: Rule("Total points", TOTALS, 2, MATCH,
                  {50885: (1126, "GPO_MINUS", "under"), 50887: (1125, "GPO_PLUS", "over")},
                  unit="points", kind="total", scope=NOT_APPLICABLE),
        521: Rule("{!setnr} set - winner", WINNER, 2, MATCH,
                  {201044: (1455, "V_NthSetsetwinner_1", "home"),
                   201045: (1456, "V_NthSetsetwinner_2", "away")},
                  scope=NOT_APPLICABLE, period_spec=("setnr", "set", _SETS_1_5)),
    },
    "TT": {
        1211: Rule("Winner", WINNER, 2, MATCH,
                   {1: (3434, "KI_1", "home"), 3: (3435, "KI_2", "away")}, scope=NOT_APPLICABLE),
        382: Rule("Total points", TOTALS, 2, MATCH,
                  {50885: (1124, "GPO_MINUS", "under"), 50887: (1123, "GPO_PLUS", "over")},
                  unit="points", kind="total", scope=NOT_APPLICABLE),
    },
    "T": {
        984: Rule("12", WINNER, 2, MATCH,
                  {1: (2971, None, "home", "$h vyhráva"),
                   3: (2972, None, "away", "$a vyhráva")}, scope=NOT_APPLICABLE),
        522: Rule("{!setnr} set - winner", WINNER, 2, MATCH,
                  {201046: (1457, None, "home", "$h vyhráva set"),
                   201047: (1458, None, "away", "$a vyhráva set")},
                  scope=NOT_APPLICABLE, period_spec=("setnr", "set", _SETS_1_5)),
        985: Rule("Game handicap", HANDICAP, 2, MATCH,
                  {251: (2973, None, "home", "$h gem handicap"),
                   253: (2974, None, "away", "$a gem handicap")},
                  unit="games", kind="hcp", scope=NOT_APPLICABLE),
        987: Rule("Set handicap", HANDICAP, 2, MATCH,
                  {50538: (2977, None, "home", "$h vyhráva zápas s handicapom"),
                   50539: (2978, None, "away", "$a vyhráva zápas s handicapom")},
                  unit="sets", kind="hcp", scope=NOT_APPLICABLE),
        988: Rule("Total games", TOTALS, 2, MATCH,
                  {256: (2979, None, "over", "Celkový počet gemov v zápase bude vyšší ako ponúkaný limit"),
                   254: (2980, None, "under", "Celkový počet gemov v zápase bude menší ako ponúkaný limit")},
                  unit="games", kind="total", scope=NOT_APPLICABLE),
        989: Rule("Home total games", TOTALS, 2, MATCH,
                  {50941: (2981, None, "over", "$h vyhrá viac gemov, ako je ponúkaný limit"),
                   50940: (2982, None, "under", "$h vyhrá menej gemov, ako je ponúkaný limit")},
                  side="home", unit="games", kind="total", scope=NOT_APPLICABLE),
        990: Rule("Away total games", TOTALS, 2, MATCH,
                  {50943: (2983, None, "over", "$a vyhrá viac gemov, ako je ponúkaný limit"),
                   50942: (2984, None, "under", "$a vyhrá menej gemov, ako je ponúkaný limit")},
                  side="away", unit="games", kind="total", scope=NOT_APPLICABLE),
        495: Rule("Total sets", TOTALS, 2, MATCH,
                  {51448: (1397, None, "over", "bude viac sád, ako je ponúkaný limit"),
                   51447: (1398, None, "under", "bude menej sád, ako je ponúkaný limit")},
                  unit="sets", kind="total", scope=NOT_APPLICABLE),
        524: Rule("{!setnr} set - total games", TOTALS, 2, MATCH,
                  {201050: (1461, None, "over", "Set bude obsahovať viac gemov, ako je ponúkaný limit"),
                   201051: (1462, None, "under", "Set bude obsahovať menej gemov, ako je ponúkaný limit")},
                  unit="games", kind="total", scope=NOT_APPLICABLE,
                  period_spec=("setnr", "set", _SETS_1_5)),
        518: Rule("Odd/even games", ODD_EVEN, 2, MATCH,
                  {604: (1448, None, "even", "odohrá sa párny počet gemov"),
                   605: (1447, None, "odd", "odohrá sa nepárny počet gemov")},
                  unit="games", scope=NOT_APPLICABLE),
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


def _parse_sv(sv: str) -> dict[str, str] | None:
    if sv == "NULL":
        return {}
    out: dict[str, str] = {}
    for item in sv.split(","):
        k, sep, v = item.partition("=")
        if not sep or not k or not v or k in out:
            return None
        out[k] = v
    return out


def _parse_half_line(tail: str, unit: str, positive: bool) -> float | None:
    # Bez dôkazu o vrátení/rozdelení vkladu nepreberáme celé ani štvrťové čiary.
    if (not tail.endswith(".5") or not tail.removeprefix("-")[:-2].isascii()
            or not tail.removeprefix("-")[:-2].isdigit()):
        return None
    line = float(tail)
    if not math.isfinite(line) or tail != str(line):
        return None
    if abs(line) > _LINE_LIMIT[unit] or (positive and line <= 0):
        return None
    return line


@functools.lru_cache(maxsize=256)
def _combo_possible_roles(parts: tuple[Semantics, ...]) -> frozenset[str]:
    """Možné výsledky kombinovaného trhu bez logicky nemožných buniek (rovnaký gólový model ako engine)."""
    full = tuple("+".join(c) for c in itertools.product(*(_COMBO_ROLES[p.family] for p in parts)))
    if any(p.period not in (MATCH, "half1", "half2") or p.unit not in (None, "goals")
           or (p.line or 0) > 10 for p in parts):
        return frozenset(full)
    top = int(max((p.line or 0) for p in parts)) + 4

    def tok(p: Semantics, h1: int, a1: int, h2: int, a2: int) -> str:
        h, a = (h1, a1) if p.period == "half1" else (h2, a2) if p.period == "half2" else (h1 + h2, a1 + a2)
        if p.family == WINNER:
            return "home" if h > a else "away" if h < a else "draw"
        if p.family == TOTALS:
            return "over" if h + a > (p.line or 0.0) else "under"
        return "yes" if h and a else "no"

    seen = {"+".join(tok(p, h1, a1, h2, a2) for p in parts)
            for h1, a1, h2, a2 in itertools.product(range(top), repeat=4)}
    return frozenset(o for o in full if o in seen)


def _check_captions(sport: str, rule: Rule, descriptions: list[Mapping], meta: Mapping,
                    bet_map: Mapping) -> bool:
    if isinstance(rule.caption, str):
        return meta.get("sport") == sport and meta.get("caption") == rule.caption
    for pick in descriptions:
        code = pick.get("betCode")
        want = rule.caption.get(code)
        if want is None:
            return False
        bm = bet_map.get(str(code))
        if not isinstance(bm, Mapping) or bm.get("sport") != sport or bm.get("caption") != want:
            return False
    return bool(descriptions)


def _semantics(sport: str, rule: Rule | None, sv: str, cells: list[Mapping],
               descriptions: list[Mapping], meta: Mapping, bet_map: Mapping) -> Semantics | None:
    if rule is None or not isinstance(sv, str) or not cells:
        return None
    if not _check_captions(sport, rule, descriptions, meta, bet_map):
        return None
    tts = [c["tt"] for c in cells]
    tt_set = set(tts)
    if len(tt_set) != len(tts) or not tt_set <= rule.roles.keys():
        return None
    if rule.family not in (COMBO, RANGE) and tt_set != rule.roles.keys():
        return None
    for cell, pick in zip(cells, descriptions):
        tt = cell["tt"]
        spec = rule.roles[tt]
        want_bpc, want_name, role = spec[0], spec[1], spec[2]
        want_pin = spec[3] if len(spec) > 3 else None
        if pick.get("tipTypeCode") != tt or cell.get("bpc") != want_bpc:
            return None
        if want_name is not None:
            if pick.get("tipTypeName") != want_name:
                return None
            if want_pin is not None and pick.get("caption") != want_pin:
                return None
        else:
            raw_label = pick.get("label") if isinstance(pick.get("label"), str) and pick.get("label") else None
            raw_cap = pick.get("caption") if isinstance(pick.get("caption"), str) and pick.get("caption") else None
            if want_pin is None or (raw_label or raw_cap) != want_pin:
                return None
            if rule.family == HANDICAP and raw_cap is not None:
                if (role == "home" and "{-hcp}" in raw_cap) or (role == "away" and "{+hcp}" in raw_cap):
                    return None

    period = rule.period
    line = rule.fixed_line
    if rule.sv_exact is not None:
        if sv != rule.sv_exact:
            return None
    else:
        parsed = _parse_sv(sv)
        if parsed is None:
            return None
        expected_keys: set[str] = set()
        if rule.period_spec is not None:
            pk, prefix, allowed = rule.period_spec
            expected_keys.add(pk)
            val = parsed.get(pk)
            if val not in allowed:
                return None
            period = f"{prefix}{val}"
        if rule.kind is not None:
            expected_keys.add(rule.kind)
            raw_line = parsed.get(rule.kind)
            if raw_line is None or rule.unit is None:
                return None
            line = _parse_half_line(raw_line, rule.unit, positive=rule.family in (TOTALS, COMBO))
            if line is None:
                return None
        if set(parsed) != expected_keys:
            return None

    if rule.family == COMBO:
        parts = tuple(replace(p, line=line) if p.family == TOTALS else p for p in rule.parts)
        got_roles = {rule.roles[tt][2] for tt in tt_set}
        if got_roles != _combo_possible_roles(parts):
            return None
        return Semantics(COMBO, rule.way, parts=parts)
    return Semantics(rule.family, rule.way, period, rule.scope, rule.unit, line=line, side=rule.side)


def _market(sport, bc, sv, cells, labels, at):
    picks = labels["betPickMap"]
    bet_map = labels["betMap"]
    descriptions = [p if isinstance((p := picks.get(f"{c['tt']}_{sport}")), Mapping) else {} for c in cells]
    codes = {p.get("betCode") for p in descriptions}
    raw_meta = bet_map.get(str(next(iter(codes)))) if len(codes) == 1 else None
    meta = raw_meta if isinstance(raw_meta, Mapping) else {}
    rule = RULES.get(sport, {}).get(bc)
    semantics = _semantics(sport, rule, sv, cells, descriptions, meta, bet_map)

    selections = []
    seen_sids = set()
    # Dôkaz pozorovania: čas prijatia surovej odpovede nesúcej bunky (celý balík je PREMATCH).
    stamp = at if type(at) in (int, float) and math.isfinite(at) and at > 0 else None
    for c, pick in zip(cells, descriptions):
        tt = c["tt"]
        sid = str(tt)
        if sid in seen_sids:
            continue
        seen_sids.add(sid)
        raw_label = pick.get("label") if isinstance(pick.get("label"), str) and pick.get("label") else None
        raw_cap = pick.get("caption") if isinstance(pick.get("caption"), str) and pick.get("caption") else None
        price = _safe_price(c.get("ov"))
        status = OPEN if c.get("s") == "U" else SUSPENDED
        # Pri stampe kopia extra: surová bunka sa nesmie modifikovať (adaptér ňou porovnáva tokeny riadkov).
        extra = {**c, "confirmed_at": stamp} if stamp is not None and status == OPEN and price is not None else c
        selections.append(Selection(
            sid, raw_label or raw_cap or sid, price, status,
            rule.roles[tt][2] if semantics else None, extra=extra))
    mkt_cap = meta.get("caption")
    if not (isinstance(mkt_cap, str) and mkt_cap) and bc in codes:
        bm = bet_map.get(str(bc))
        if isinstance(bm, Mapping) and bm.get("sport") == sport and isinstance(bm.get("caption"), str):
            mkt_cap = bm["caption"]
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
