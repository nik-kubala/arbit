"""Tipos -> kontrakt zbernej vrstvy: každý zápas, trh a výsledok; význam len tam, kde je doložený.

Čisté funkcie bez siete a hodín. Do kontraktu ide VŠETKO, čo stávkovka poslala. `Semantics` dostane trh
iba vtedy, keď sedí overené pravidlo (natívny typ + presný názov typu) aj presná sada výsledkov; inak
`semantics=None` + dôvod v `note`. Kľúče scannera vznikajú až v surebet/ingestion/semantics.py.

Jeden trh kontraktu = jeden `Detail` Tiposu (jedna čiara typu, ID detailu je unikátne naprieč ponukou);
natívny typ je číslo pred „d“ v `Game.ID` („19d429529976“ -> 19, viacčiarové typy majú holé „25“).
Pravidlá vyhodnotenia: herný plán kurzových stávok (https://hp.etipos.sk/kurzove-stavky), čl. 11 a 14.
"""
from __future__ import annotations

import math
import re
import sys
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Iterable, Mapping

from ...ingestion.contract import (BTTS, CLOSED, COMBO, DOUBLE_CHANCE, DRAW_NO_BET, HANDICAP, MARGIN, MATCH,
                                   NOT_APPLICABLE, ODD_EVEN, OPEN, OVERTIME, RANGE, REGULATION, SUSPENDED, TOTALS,
                                   WINNER, ContractError, Fixture, Market, Selection, Semantics, interval_role,
                                   valid_price)
from ...ingestion.deeplink import (DEFAULT_CAPABILITIES, DeepLinkCapabilities, DeepLinkTarget,
                                   resolve_deep_link, validate_bookmaker_url)

DEEP_LINK_CAPABILITIES: DeepLinkCapabilities = replace(
    DEFAULT_CAPABILITIES["Tipos"],
    limitations=("offline_verified_only", "market_link_unverified", "prefill_betslip_unverified"),
)
# Overené vzory SRL zo záznamov Tiposu (live_1..3.json.gz: „Simulovaná realita liga“, „Simulovaná realita, ženy“,
# mená účastníkov „… SRL“ / „… (Srl)“). Nikdy nefiltruje holé „SRL“ v názve súťaže (napr. slovinská hádzaná „1. SRL“).
_SRL_CATEGORY_TOKENS = ("simulovaná realita", "simulovana realita", "simulated reality")
_SRL_PARTICIPANT_RE = re.compile(r"(?:\s+\(?srl\)?)$")
# ID športu z katalógu GetWebStandardCategories (= DisciplineID v LIVE). 164 Elektronický futbal zámerne nie.
SPORTS: dict[str, str] = {"28": "soccer", "31": "icehockey", "2": "tennis", "5": "basketball", "41": "volleyball",
                          "43": "tabletennis", "54": "handball"}
SCORE_SPORTS = {"soccer"}       # skóre „1:2“ -> „1-2“ len tam, kde sa porovnáva s inými zdrojmi (matcher)
URL = "https://tipkurz.etipos.sk/zapas/{}"
NAMES, OVER_UNDER, LINES, EU_LINE = "names", "over_under", "handicap", "handicap_3"
INTERVALS = "intervals"       # intervalový trh: rolu výsledku nesie parser „od:do“; zvyšok = bez roly
# OfferItemState z app.min.js: 0 None, 1 Created, 2 Opened, 3 Suspended, 4 Closed (zápas, typ, detail aj kurz)
_OPEN_STATES, _CLOSED_STATE = (0, 2), 4

_HP = "herný plán KS (hp.etipos.sk/kurzove-stavky)"
E_3WAY = f"{_HP} čl. 11: 1/X/2 platí pre riadny hrací čas, ak ponuka neuvádza inak; čl. 14 písm. a"
E_DC = f"{_HP} čl. 11: dvojtip 1X/X2/12 k stávke s troma výsledkami (riadny čas)"
E_2WAY = f"{_HP} čl. 11: dva výsledky, tip 1/2 = víťazstvo prvého/druhého; čl. 14 písm. b (body/sety)"
E_COUNT = f"{_HP} čl. 14: góly/body len v riadnom čase, ak ponuka výslovne neuvádza inak"
E_HANDICAP = f"{_HP} čl. 11 písm. c/d: handicap (čiara domácich so znamienkom); čl. 14: riadny čas"
E_PART = f"{_HP} čl. 11 písm. e: výsledok časti zápasu (1. polčas, 1. set)"
E_BTTS = f"{_HP} čl. 11 písm. h: gól oboch súperov; čl. 14: riadny čas"
E_OT = (f"názov typu výslovne „vrátane predĺženia (a nájazdov)“ = výnimka podľa {_HP} čl. 11/14; "
        f"z nájazdov sa počíta len rozhodujúci gól (čl. 14 písm. g)")
E_SETS = f"{_HP} čl. 14 písm. b: šport bez pevného času – po predpísanom počte setov/bodov"
E_DNB = ("herný plán „Stávku bez remízy“ nedefinuje (čl. 11/6 hovorí len o 1/X/2 a dvojtype); pre scanner sú "
         "rozhodujúce stavy plnej výhry = víťazstvo tímu v riadnom čase (čl. 14/2a + 14/7; trhy s predĺžením "
         "má Tipos v názve výslovne „vrátane predĺženia“, tu taký nie je); legacy "
         "surebet/providers/tipos.py:299; záznamy 17. 11. 2026: kurz DNB < kurz 1/X/2 tej istej strany "
         "v 104/104 prípadoch; hokej 19 zápasov: DNB kurzy konzistentné s kurzmami 1/X/2 tej istej "
         "stávkovky po odčítaní remízy (±2,5 %; obe strany zdieľajú remízovú nohu – kontrola "
         "konzistencie ponuky, nie nezávislé vyhodnotenie)")
E_MARGIN = (f"{_HP} čl. 11/8/a (víťazný rozdiel: o minimálne alebo presne N gólov), čl. 14/2a + 14/7 (riadny "
            f"čas); „Tím1/Tím2“ = domáci/hostia (E_TIM nižšie); záznamy 17. 11. 2026: lacnejšia strana "
            f"„o 1“/„o 1-5“ sedí s favoritom 1/X/2 v 53/53 kontextoch; kurz „X“ sa od „X“ typu 19 "
            f"neodlišuje viac než o 0,45")
E_MARGIN_OT = (f"{_HP} čl. 11/8/a; názov typu výslovne „vrátane predlženia“ (ako typy 13/182/183); záznamy "
               f"17. 11. 2026: lacnejšia strana „o 1-5“/„o 6+“ sedí s favoritom typu 19 v 10/10 basketbalových "
               f"zápasoch")
E_RANGE = (f"{_HP} čl. 11/8/h (stávky na počet gólov), čl. 14/7 (riadny čas); záznamy 17. 11. 2026: kurz "
           f"„Presný počet gólov“ „0“ == kurz „Celkový počet gólov“ „Pod (0.5)“ v 57/57 trhoch, "
           f"„Rozpätie gólov“ „0-1“ == „Pod (1.5)“ v 38/38")
E_RANGE_TEAM = (f"{_HP} čl. 11/8/h; názov typu = presné meno tímu zo zápasu (ako typy 27/28); záznamy "
                f"17. 11. 2026: kurz „0“ == kurz „<tím> celkový počet gólov“ „Pod (0.5)“ v 19 domácich "
                f"+ 19 hosťujúcich trhoch")
E_TEAM = f"{E_COUNT}; názov typu = presné meno tímu zo zápasu (legacy surebet/providers/tipos.py:312)"
# Tímový počet gólov/bodov v úseku: úsek z predpony názvu typu, tím = presné meno zo zápasu (ako 27/28).
# Záznamy 17. 11. 2026: hokej 430 = prvý uvedený tím (domáci) v 11/11 trhoch, 431 = druhý, 438/439 = 2. tretina,
# 441/442 = 3. tretina; basketbal 194 = prvý uvedený tím v 33/33 trhoch, 195 = druhý.
E_PERIOD_TEAM = f"{E_PART}; {E_TEAM}; záznamy 17. 11. 2026: 430/438/441 = domáci, 431/439/442 = hostia" \
                f" (11/11 trhov na typ), 194 = domáci, 195 = hostia (33/33 trhov)"
E_PERIOD_TEAM_Q3 = (f"{E_PART}; {E_TEAM}; štvrtina nemá predĺženie; záznam hub_stream 17. 11. 2026 basketbal "
                    f"3025507 (Ukrajina - Francúzsko): 755 = domáci (Ukrajina), 756 = hostia (Francúzsko)")
# 170 = prvý uvedený hráč v 27/27 trhoch, 171 = druhý; čiara hráča A + hráča B leží v rozsahu čiar
# „Celkový počet gemov“ (typ 4) v 11/11 zápasoch.
E_PLAYER_GAMES = (f"{E_COUNT}; názov typu = presné meno hráča zo zápasu (ako tímové typy 27/28); záznamy "
                  f"17. 11. 2026: 170 = prvý uvedený hráč (27/27 trhov), 171 = druhý, čiara A + B v rozsahu "
                  f"čiar „Celkový počet gemov“ (typ 4) v 11/11 zápasoch")
E_HTFT = (f"{_HP} čl. 11 písm. e (výsledok časti zápasu) + čl. 11 (dva/tri výsledky): 9 výsledkov = výsledok"
          f" 1. polčasu × výsledok zápasu; záznamy 17. 11. 2026: marginály 9 kombinácií sa rovnajú samostatnému"
          f" 1. polčasu (typ 64) a zápasu (typ 19) do 3,0 p. b. v 34/34 trhoch (19 futbal, 15 hádzaná)")
E_MARGIN_QUARTER = (f"{E_PART}; {E_MARGIN}; štvrtina nemôže mať predĺženie; záznamy 17. 11. 2026: kurz"
                    f" „Tím 1 o 3+“ je lacnejší než „Tím 2 o 3+“ presne vtedy, keď je domáci favorit typu 19"
                    f" (11/11 trhov)")
_EHC = re.compile(r"^(tím 1|tím 2) ?\((\d+):(\d+)\)$|^x \((\d+):(\d+)\)$")  # „Tím 1(0:1)“/„X (0:1)“/„Tím 2 (0:1)“
E_EH = "európsky handicap: herný plán čl. 11 písm. c; záznamy 17. 11. 2026 – kurz „Tím 1(a:b)“ je" \
       " lacnejší než 1X2 „1“ vždy, keď a > b (domáci dostáva −(b−a)), a drahší, keď a < b;" \
       " 0 proti-príkladov (126 futbal + 99 hokej trhov „Handicap a:b“, 66+74 polčasových)"
E_HC_MONO = "záznamy 17. 11. 2026: kurzy „Tím 1 (x)“ všetkých 2-stranových handicapov klesajú s rastúcou" \
            " čiarou x v rámci jedného zápasu a typu; čiary oboch strán vždy zrkadlové"
E_TIM = "„Tím1/Tím2“ = domáci/hostia: záznamy 17. 11. 2026 futbal – nižší kurz „Nad“ pri Tím1 vs. Tím2 (typy" \
        " 70/71, 90/91) sedí s nižším kurzom „Nad“ pomenovaného tímu domácich vs. hostí (27/28) v 38 z 38 zápasov"
_1X2 = {"1": "home", "x": "draw", "2": "away"}
_12 = {"1": "home", "2": "away"}
_DC = {"1x": "1X", "x2": "X2", "12": "12"}
_YN = {"áno": "yes", "nie": "no"}
_OE = {"nepár": "odd", "pár": "even"}
_BB_Q4_NOTE = "2. polčas / 4. štvrtina basketbalu: započítanie predĺženia nie je v HP doložené – zámerne neklasifikované"
E_OE = f"{_HP} čl. 14: párny/nepárny súčet v riadnom čase (alebo úseku/sete); labely Nepár=odd, Pár=even (záznamy 17. 11. 2026)"
E_CORNERS = (f"{_HP} čl. 14: futbalové rohové kopy v riadnom hracom čase; záznamy events_28 / hub_stream "
             "(211/321 Tím 1 (-0.5) == 209/217 '1' v 9/9 zápasoch; 213 '0-8' == 212 Pod (8.5) v 8/8 zápasoch)")
_OU_RE = re.compile(r"^(pod|nad) \(([+-]?\d+(?:\.\d+)?)\)$")      # „Pod (5.5)“ / „Nad (5.5)“
_HC_RE = re.compile(r"^tím ([12]) \(([+-]?\d+(?:\.\d+)?)\)$")    # „Tím 1 (-1.5)“ / „Tím 2 (+1.5)“
_SIDE = {"pod": "under", "nad": "over", "1": "home", "2": "away"}
_SEGMENT_RE = re.compile(r"^(\d+)\. ")      # „1. tretina“, „2. set - Víťaz“: poradové číslo úseku na začiatku názvu
_MARGIN_RE = re.compile(r"^tím ([12]) o (\d+)(?:-(\d+))?\+?$")   # „Tím 1 o 1“ / „Tím 2 o 1-5“ / „Tím 1 o 11+“
_COUNT_RE = re.compile(r"^(\d+)(?:-(\d+))?\+?$")                 # „0“ / „2-3“ / „5+“ intervalového počtu gólov
_RESIDUAL = ("iný", "iné")        # zvyškové doplnenie („Iný“/„Iné“): bez roly; iný neznámy tvar = odmietnutý trh
# Kombinované trhy (combo): názov výsledku = tokeny častí v poradí častí, oddelené „/“ alebo „ a “
# („Tím 1 a pod (1.5)“, „Tím 1 / áno“, „Nad (2.5) a áno“, „X / Tím 1 a pod (1.5)“); čiara jedna a polová.
COMBO_SHAPE = "combo"
_W3 = {"tím 1": "home", "x": "draw", "tím 2": "away"}
_YN_ROLE = {"áno": "yes", "nie": "no"}
_COMBO_SPLIT = re.compile(r"\s*/\s*| a ")
E_COMBO = (f"{_HP} čl. 11: opis ponuky; {E_3WAY}; {E_COUNT}; kombinovaný trh = jeden trh ponuky (nie "
           "BetBuilder), kombinácie sú jeho výsledky (čl. 14/2a, 14/7)")
E_COMBO_BTTS = f"{E_COMBO}; {E_BTTS}"
E_COMBO_PART = f"{E_COMBO}; {E_PART}"
E_COMBO_BTTS_HALVES = (f"{E_COMBO_BTTS}; {E_PART}; záznamy 17. 11. 2026 futbal (19/19 zápasov): 4 výsledky "
                       f"Áno/Nie × Áno/Nie, marginály sa zhodujú so samostatnými typmi 74 (1. polčas BTTS) a 94 "
                       f"(2. polčas BTTS) do 1,43 p. b.")
E_COMBO_PART_POINTS = (f"{E_COMBO_PART}; záznamy 17. 11. 2026 basketbal: marginály 6 kombinácií („Tím 1 a pod"
                       f" (43.5)“ …) sa rovnajú samostatnému „1. štvrtina“ (typ 187) do 1,9 p. b. a „1. štvrtina -"
                       f" Počet bodov“ (243–246) pri tej istej čiare do 0,2 p. b. v 20/20 trhoch")
# Kurzová konzistencia záznamov (tests.test_combo_price_consistency): marginála normalizovaných implied
# pravdepodobností kombinovaného trhu = samostatný trh toho istého zápasu (1/X/2, počet gólov pri tej istej čiare,
# BTTS, polčasy) do 3,1 p. b. vo všetkých zaznamenaných trhoch; prehodené strany alebo nad/pod dajú 87–89 p. b.
INFTY = float("inf")


def _interval_of(text: str, family: str) -> str | None:
    """Názov výsledku intervalového trhu -> rola „od:do“; None = reziduálny/neznámy výber (bez roly).
    Rozdiel: „X“ = remíza, „Tím 1 o 2“ = domáci o presne 2, „Tím 2 o 1-5“ = hostia o 1 až 5, „Tím 1 o 3+“
    = domáci o 3 a viac, „Tím 2 o 3+“ = hostia o 3 a viac (od -∞). Počet: „0“/„2-3“/„5+“."""
    if family == MARGIN:
        if text == "x":
            return interval_role(0, 0)
        hit = _MARGIN_RE.match(text)
        if hit is None or len(hit.group(2)) > 9 or (hit.group(3) is not None and len(hit.group(3)) > 9):
            return None
        side, lo, hi = hit.group(1), int(hit.group(2)), int(hit.group(3) or hit.group(2))
        if lo > hi:
            return None
        if text.endswith("+"):
            return interval_role(lo, INFTY) if side == "1" else interval_role(-INFTY, -lo)
        return interval_role(lo, hi) if side == "1" else interval_role(-hi, -lo)
    hit = _COUNT_RE.match(text)
    if hit is None or len(hit.group(1)) > 9 or (hit.group(2) is not None and len(hit.group(2)) > 9):
        return None
    lo, hi = int(hit.group(1)), int(hit.group(2) or hit.group(1))
    if lo > hi:
        return None
    return interval_role(lo, INFTY if text.endswith("+") else hi)

@dataclass(frozen=True)
class Rule:
    semantics: Semantics             # bez čiary; pri totals/handicape ju doplní classify() z výsledkov
    name: str                        # presný názov typu (casefold); „{home}“/„{away}“ = meno tímu zo zápasu
    evidence: str                    # KDE je doložené vyhodnotenie
    roles: Mapping[str, str] | None = None   # NAMES: názov výsledku (casefold) -> rola
    shape: str = NAMES
    periods: tuple[int, ...] | None = None   # povolené čísla úsekov pre {p} (napr. (1, 2, 3) blokuje Q4)


def _r(family: str, way: int, evidence: str, name: str, roles: Mapping[str, str] | None = None, shape: str = NAMES,
       period: str = MATCH, scope: str = REGULATION, unit: str | None = None, side: str | None = None,
       line: float | None = None, periods: tuple[int, ...] | None = None) -> Rule:
    return Rule(Semantics(family, way, period, scope, unit, line=line, side=side), name, evidence, roles, shape,
                periods)


def _c(evidence: str, name: str, *parts: Semantics) -> Rule:
    """Kombinovaný trh: časti v kanonickom poradí (víťaz, počet, BTTS; úsek pred zápasom); čiaru počtu doplní classify()."""
    return Rule(Semantics(COMBO, 0, parts=parts), name, evidence, None, COMBO_SHAPE)


def _w(period: str = MATCH) -> Semantics:
    return Semantics(WINNER, 3, period)


def _t(unit: str, period: str = MATCH) -> Semantics:
    return Semantics(TOTALS, 2, period, unit=unit)


def _b(period: str = MATCH) -> Semantics:
    return Semantics(BTTS, 2, period)


# (ID športu, natívny typ) -> pravidlo. Len kombinácie, ktoré scanner porovnáva a majú doložené vyhodnotenie.
RULES: dict[tuple[str, str], Rule] = {
    ("28", "19"): _r(WINNER, 3, E_3WAY, "zápas", _1X2),
    ("28", "20"): _r(DOUBLE_CHANCE, 3, E_DC, "dvojtip", _DC),
    ("28", "21"): _r(DRAW_NO_BET, 2, E_DNB, "stávka bez remízy", _12),
    ("28", "24"): _r(HANDICAP, 2, E_HANDICAP, "handicap", shape=LINES, unit="goals"),
    ("28", "25"): _r(TOTALS, 2, E_COUNT, "celkový počet gólov", shape=OVER_UNDER, unit="goals"),
    ("28", "27"): _r(TOTALS, 2, E_TEAM, "{home} celkový počet gólov", shape=OVER_UNDER, unit="goals", side="home"),
    ("28", "28"): _r(TOTALS, 2, E_TEAM, "{away} celkový počet gólov", shape=OVER_UNDER, unit="goals", side="away"),
    ("28", "36"): _r(BTTS, 2, E_BTTS, "obaja dajú gól", _YN),
    ("28", "74"):  _r(BTTS, 2, f"{E_PART}; {E_BTTS}", "1. polčas - obaja dajú gól", _YN, period="half1"),
    ("28", "94"):  _r(BTTS, 2, f"{E_PART}; {E_BTTS}", "2. polčas - obaja dajú gól", _YN, period="half2"),
    ("28", "81"):  _r(WINNER, 3, E_PART, "2. polčas", _1X2, period="half2"),
    ("28", "64"): _r(WINNER, 3, E_PART, "1. polčas", _1X2, period="half1"),
    ("28", "69"): _r(TOTALS, 2, f"{E_PART}; {E_COUNT}", "1. polčas - počet gólov", shape=OVER_UNDER,
                     period="half1", unit="goals"),
    ("31", "19"): _r(WINNER, 3, E_3WAY, "zápas", _1X2),
    ("31", "20"): _r(DOUBLE_CHANCE, 3, E_DC, "dvojtip", _DC),
    ("31", "24"): _r(HANDICAP, 2, E_HANDICAP, "handicap", shape=LINES, unit="goals"),
    ("31", "25"): _r(TOTALS, 2, E_COUNT, "celkový počet gólov", shape=OVER_UNDER, unit="goals"),
    ("31", "100"): _r(WINNER, 2, E_OT, "víťaz (vrátane predĺženia a nájazdov)", _12, scope=OVERTIME),
    ("31", "101"): _r(HANDICAP, 2, E_OT, "handicap (vrátane predĺženia a nájazdov)", shape=LINES, scope=OVERTIME,
                      unit="goals"),
    ("31", "102"): _r(TOTALS, 2, E_OT, "počet gólov (vrátane predĺženia a nájazdov)", shape=OVER_UNDER,
                      scope=OVERTIME, unit="goals"),
    ("5", "19"): _r(WINNER, 3, E_3WAY, "zápas", _1X2),
    ("5", "13"): _r(WINNER, 2, E_OT, "víťaz (vrátane predĺženia)", _12, scope=OVERTIME),
    ("54", "19"): _r(WINNER, 3, E_3WAY, "zápas", _1X2),
    ("2", "2"): _r(WINNER, 2, E_2WAY, "víťaz zápasu", _12, scope=NOT_APPLICABLE),
    ("2", "6"): _r(WINNER, 2, E_PART, "{p}. set - víťaz", _12, period="set{p}", scope=NOT_APPLICABLE),
    ("43", "2"): _r(WINNER, 2, E_2WAY, "víťaz zápasu", _12, scope=NOT_APPLICABLE),
    ("41", "2"): _r(WINNER, 2, E_2WAY, "víťaz zápasu", _12, scope=NOT_APPLICABLE),
    ("41", "6"): _r(WINNER, 2, E_PART, "{p}. set - víťaz", _12, period="set{p}", scope=NOT_APPLICABLE),
    ("41", "9"): _r(HANDICAP, 2, f"{E_HANDICAP}; {E_SETS}", "sety - handicap", shape=LINES, scope=NOT_APPLICABLE,
                    unit="sets"),
    ("41", "197"): _r(TOTALS, 2, E_SETS, "celkový počet bodov", shape=OVER_UNDER, scope=NOT_APPLICABLE,
                      unit="points"),
    ("41", "350"): _r(TOTALS, 2, E_SETS, "počet setov", shape=OVER_UNDER, scope=NOT_APPLICABLE, unit="sets"),
    # --- nové: futbal 2. polčas / polčasové AH a európske handicapy (čiaru nesie názov typu aj výsledku)
    ("28", "89"): _r(TOTALS, 2, f"{E_PART}; {E_COUNT}", "2. polčas - počet gólov", shape=OVER_UNDER,
                     period="half2", unit="goals"),
    ("28", "68"): _r(HANDICAP, 2, f"{E_PART}; {E_HC_MONO}", "1. polčas - handicap", shape=LINES,
                     period="half1", unit="goals"),
    ("28", "85"): _r(HANDICAP, 2, f"{E_PART}; {E_HC_MONO}", "2. polčas - handicap", shape=LINES,
                     period="half2", unit="goals"),
    ("28", "22"): _r(HANDICAP, 3, E_EH, "handicap {a}:{b}", shape=EU_LINE, unit="goals"),
    ("28", "169"): _r(HANDICAP, 3, f"{E_EH}; {E_PART}", "1. polčas - handicap {a}:{b}", shape=EU_LINE,
                     period="half1", unit="goals"),
    ("28", "487"): _r(HANDICAP, 3, f"{E_EH}; {E_PART}", "2. polčas - handicap {a}:{b}", shape=EU_LINE,
                     period="half2", unit="goals"),
    ("28", "70"): _r(TOTALS, 2, f"{E_PART}; {E_COUNT}; {E_TIM}", "1. polčas - tím1 počet gólov",
                     shape=OVER_UNDER, period="half1", unit="goals", side="home"),
    ("28", "71"): _r(TOTALS, 2, f"{E_PART}; {E_COUNT}; {E_TIM}", "1. polčas - tím2 počet gólov",
                     shape=OVER_UNDER, period="half1", unit="goals", side="away"),
    ("28", "90"): _r(TOTALS, 2, f"{E_PART}; {E_COUNT}; {E_TIM}", "2. polčas - tím1 počet gólov",
                     shape=OVER_UNDER, period="half2", unit="goals", side="home"),
    ("28", "91"): _r(TOTALS, 2, f"{E_PART}; {E_COUNT}; {E_TIM}", "2. polčas - tím2 počet gólov",
                     shape=OVER_UNDER, period="half2", unit="goals", side="away"),
    # --- nové: hokej tretiny a tímové góly
    ("31", "105"): _r(WINNER, 3, E_PART, "{p}. tretina", _1X2, period="period{p}"),
    ("31", "107"): _r(TOTALS, 2, f"{E_PART}; {E_COUNT}", "1. tretina - počet gólov", shape=OVER_UNDER,
                     period="period1", unit="goals"),
    ("31", "108"): _r(TOTALS, 2, f"{E_PART}; {E_COUNT}", "2. tretina - počet gólov", shape=OVER_UNDER,
                     period="period2", unit="goals"),
    ("31", "109"): _r(TOTALS, 2, f"{E_PART}; {E_COUNT}", "3. tretina - počet gólov", shape=OVER_UNDER,
                     period="period3", unit="goals"),
    ("31", "110"): _r(BTTS, 2, f"{E_PART}; {E_BTTS}", "{p}. tretina - obaja dajú gól", _YN, period="period{p}"),
    ("31", "113"): _r(HANDICAP, 2, f"{E_PART}; {E_HC_MONO}", "1. tretina - handicap", shape=LINES,
                     period="period1", unit="goals"),
    ("31", "114"): _r(HANDICAP, 2, f"{E_PART}; {E_HC_MONO}", "2. tretina - handicap", shape=LINES,
                     period="period2", unit="goals"),
    ("31", "115"): _r(HANDICAP, 2, f"{E_PART}; {E_HC_MONO}", "3. tretina - handicap", shape=LINES,
                     period="period3", unit="goals"),
    ("31", "36"):  _r(BTTS, 2, E_BTTS, "obaja dajú gól", _YN),
    ("31", "22"):  _r(HANDICAP, 3, E_EH, "handicap {a}:{b}", shape=EU_LINE, unit="goals"),
    ("31", "27"):  _r(TOTALS, 2, E_TEAM, "{home} celkový počet gólov", shape=OVER_UNDER, unit="goals",
                      side="home"),
    ("31", "28"):  _r(TOTALS, 2, E_TEAM, "{away} celkový počet gólov", shape=OVER_UNDER, unit="goals",
                      side="away"),
    # --- nové: basketbal (body; predĺženie len pri výslovnom názve, inak riadny čas podľa čl. 14)
    ("5", "25"):  _r(TOTALS, 2, E_COUNT, "celkový počet bodov", shape=OVER_UNDER, unit="points"),
    ("5", "27"):  _r(TOTALS, 2, E_TEAM, "{home} celkový počet bodov", shape=OVER_UNDER, unit="points", side="home"),
    ("5", "28"):  _r(TOTALS, 2, E_TEAM, "{away} celkový počet bodov", shape=OVER_UNDER, unit="points", side="away"),
    ("5", "24"):  _r(HANDICAP, 2, E_HANDICAP, "handicap", shape=LINES, unit="points"),
    ("5", "182"): _r(HANDICAP, 2, E_OT, "handicap (vrátane predĺženia)", shape=LINES, scope=OVERTIME,
                     unit="points"),
    ("5", "183"): _r(TOTALS, 2, E_OT, "počet bodov (vrátane predĺženia)", shape=OVER_UNDER, scope=OVERTIME,
                     unit="points"),
    ("5", "184"): _r(TOTALS, 2, f"{E_TEAM}; {E_OT}", "{home} počet bodov (vrátane predĺženia)",
                     shape=OVER_UNDER, scope=OVERTIME, unit="points", side="home"),
    ("5", "185"): _r(TOTALS, 2, f"{E_TEAM}; {E_OT}", "{away} počet bodov (vrátane predĺženia)",
                     shape=OVER_UNDER, scope=OVERTIME, unit="points", side="away"),
    ("5", "64"):  _r(WINNER, 3, E_PART, "1. polčas", _1X2, period="half1"),
    ("5", "81"):  _r(WINNER, 3, E_PART, "2. polčas", _1X2, period="half2"),
    ("5", "68"):  _r(HANDICAP, 2, f"{E_PART}; {E_HC_MONO}", "1. polčas - handicap", shape=LINES,
                     period="half1", unit="points"),
    ("5", "85"):  _r(HANDICAP, 2, f"{E_PART}; {E_HC_MONO}", "2. polčas - handicap", shape=LINES,
                     period="half2", unit="points"),
    ("5", "69"):  _r(TOTALS, 2, f"{E_PART}; {E_COUNT}", "1. polčas - počet bodov", shape=OVER_UNDER,
                     period="half1", unit="points"),
    ("5", "89"):  _r(TOTALS, 2, f"{E_PART}; {E_COUNT}", "2. polčas - počet bodov", shape=OVER_UNDER,
                     period="half2", unit="points"),
    # Tím1 = domáci aj v basketbale: vyššia čiara Tím1 vs. Tím2 sedí s vyššou čiarou pomenovaného tímu 184/185
    # v 9 z 9 zaznamenaných zápasov (17. 11. 2026)
    ("5", "70"):  _r(TOTALS, 2, f"{E_PART}; {E_COUNT}; {E_TIM}", "1. polčas - tím1 počet bodov", shape=OVER_UNDER,
                     period="half1", unit="points", side="home"),
    ("5", "71"):  _r(TOTALS, 2, f"{E_PART}; {E_COUNT}; {E_TIM}", "1. polčas - tím2 počet bodov", shape=OVER_UNDER,
                     period="half1", unit="points", side="away"),
    ("5", "187"): _r(WINNER, 3, E_PART, "{p}. štvrtina", _1X2, period="quarter{p}"),
    ("5", "243"): _r(TOTALS, 2, f"{E_PART}; {E_COUNT}", "1. štvrtina - počet bodov", shape=OVER_UNDER,
                     period="quarter1", unit="points"),
    ("5", "244"): _r(TOTALS, 2, f"{E_PART}; {E_COUNT}", "2. štvrtina - počet bodov", shape=OVER_UNDER,
                     period="quarter2", unit="points"),
    ("5", "245"): _r(TOTALS, 2, f"{E_PART}; {E_COUNT}", "3. štvrtina - počet bodov", shape=OVER_UNDER,
                     period="quarter3", unit="points"),
    ("5", "246"): _r(TOTALS, 2, f"{E_PART}; {E_COUNT}", "4. štvrtina - počet bodov", shape=OVER_UNDER,
                     period="quarter4", unit="points"),
    ("5", "189"): _r(HANDICAP, 2, f"{E_PART}; {E_HC_MONO}", "1. štvrtina - handicap", shape=LINES,
                     period="quarter1", unit="points"),
    ("5", "190"): _r(HANDICAP, 2, f"{E_PART}; {E_HC_MONO}", "2. štvrtina - handicap", shape=LINES,
                     period="quarter2", unit="points"),
    ("5", "191"): _r(HANDICAP, 2, f"{E_PART}; {E_HC_MONO}", "3. štvrtina - handicap", shape=LINES,
                     period="quarter3", unit="points"),
    ("5", "192"): _r(HANDICAP, 2, f"{E_PART}; {E_HC_MONO}", "4. štvrtina - handicap", shape=LINES,
                     period="quarter4", unit="points"),
    ("5", "22"):  _r(HANDICAP, 3, E_EH, "handicap {a}:{b}", shape=EU_LINE, unit="points"),
    # --- nové: hádzaná
    ("54", "24"): _r(HANDICAP, 2, E_HANDICAP, "handicap", shape=LINES, unit="goals"),
    ("54", "25"): _r(TOTALS, 2, E_COUNT, "celkový počet gólov", shape=OVER_UNDER, unit="goals"),
    ("54", "64"): _r(WINNER, 3, E_PART, "1. polčas", _1X2, period="half1"),
    ("54", "81"): _r(WINNER, 3, E_PART, "2. polčas", _1X2, period="half2"),
    ("54", "68"): _r(HANDICAP, 2, f"{E_PART}; {E_HC_MONO}", "1. polčas - handicap", shape=LINES,
                     period="half1", unit="goals"),
    ("54", "69"): _r(TOTALS, 2, f"{E_PART}; {E_COUNT}", "1. polčas - počet gólov", shape=OVER_UNDER,
                     period="half1", unit="goals"),
    ("54", "27"): _r(TOTALS, 2, E_TEAM, "{home} celkový počet gólov", shape=OVER_UNDER, unit="goals",
                     side="home"),
    ("54", "28"): _r(TOTALS, 2, E_TEAM, "{away} celkový počet gólov", shape=OVER_UNDER, unit="goals",
                     side="away"),
    # --- nové: tenis (gemy, sety)
    ("2", "3"):   _r(HANDICAP, 2, f"{E_HC_MONO}", "gemy - handicap", shape=LINES, scope=NOT_APPLICABLE,
                     unit="games"),
    ("2", "4"):   _r(TOTALS, 2, E_2WAY, "celkový počet gemov", shape=OVER_UNDER, scope=NOT_APPLICABLE,
                     unit="games"),
    ("2", "7"):   _r(TOTALS, 2, f"{E_PART}", "1. set - počet gemov", shape=OVER_UNDER, period="set1",
                     scope=NOT_APPLICABLE, unit="games"),
    ("2", "175"): _r(HANDICAP, 2, f"{E_PART}; {E_HC_MONO}", "1. set - gemy handicap", shape=LINES,
                     period="set1", scope=NOT_APPLICABLE, unit="games"),
    ("2", "9"):   _r(HANDICAP, 2, f"{E_HANDICAP}; {E_SETS}", "sety - handicap", shape=LINES,
                     scope=NOT_APPLICABLE, unit="sets"),

    # --- nové: volejbal / stolný tenis (body, sety)
    ("41", "196"): _r(HANDICAP, 2, E_HC_MONO, "body - handicap", shape=LINES, scope=NOT_APPLICABLE,
                     unit="points"),
    ("41", "265"): _r(HANDICAP, 2, f"{E_PART}; {E_HC_MONO}", "{p}. set - body handicap", shape=LINES,
                     period="set{p}", scope=NOT_APPLICABLE, unit="points"),
    ("41", "266"): _r(TOTALS, 2, f"{E_PART}; {E_SETS}", "{p}. set - počet bodov", shape=OVER_UNDER,
                     period="set{p}", scope=NOT_APPLICABLE, unit="points"),
    ("41", "27"): _r(TOTALS, 2, E_TEAM, "{home} celkový počet bodov", shape=OVER_UNDER, scope=NOT_APPLICABLE,
                     unit="points", side="home"),
    ("41", "28"): _r(TOTALS, 2, E_TEAM, "{away} celkový počet bodov", shape=OVER_UNDER, scope=NOT_APPLICABLE,
                     unit="points", side="away"),
    ("43", "196"): _r(HANDICAP, 2, E_HC_MONO, "body - handicap", shape=LINES, scope=NOT_APPLICABLE,
                     unit="points"),
    ("43", "197"): _r(TOTALS, 2, E_SETS, "celkový počet bodov", shape=OVER_UNDER, scope=NOT_APPLICABLE,
                      unit="points"),
    ("43", "277"): _r(WINNER, 2, E_PART, "{p}. set", _12, period="set{p}", scope=NOT_APPLICABLE),
    ("43", "279"): _r(HANDICAP, 2, f"{E_PART}; {E_HC_MONO}", "{p}. set - body handicap", shape=LINES,
                     period="set{p}", scope=NOT_APPLICABLE, unit="points"),
    ("43", "280"): _r(TOTALS, 2, f"{E_PART}; {E_SETS}", "{p}. set - počet bodov", shape=OVER_UNDER,
                     period="set{p}", scope=NOT_APPLICABLE, unit="points"),
    # --- nové: intervalové trhy (počet/rozdiel gólov; basketbal rozdiel bodov vrátane predĺženia)
    ("28", "23"):  _r(MARGIN, 1, E_MARGIN, "víťazný rozdiel", shape=INTERVALS, unit="goals"),
    ("31", "23"):  _r(MARGIN, 1, E_MARGIN, "víťazný rozdiel", shape=INTERVALS, unit="goals"),
    ("54", "23"):  _r(MARGIN, 1, E_MARGIN, "víťazný rozdiel", shape=INTERVALS, unit="goals"),
    ("5", "495"):  _r(MARGIN, 1, E_MARGIN_OT, "víťazný rozdiel (vrátane predĺženia)", shape=INTERVALS,
                     scope=OVERTIME, unit="points"),
    ("28", "29"):  _r(RANGE, 1, E_RANGE, "presný počet gólov", shape=INTERVALS, unit="goals"),
    ("28", "32"):  _r(RANGE, 1, E_RANGE, "rozpätie gólov", shape=INTERVALS, unit="goals"),
    ("28", "72"):  _r(RANGE, 1, f"{E_PART}; {E_RANGE}", "1. polčas - presný počet gólov", shape=INTERVALS,
                     period="half1", unit="goals"),
    ("28", "92"):  _r(RANGE, 1, f"{E_PART}; {E_RANGE}", "2. polčas - presný počet gólov", shape=INTERVALS,
                     period="half2", unit="goals"),
    ("28", "30"):  _r(RANGE, 1, E_RANGE_TEAM, "{home} presný počet gólov", shape=INTERVALS, unit="goals",
                     side="home"),
    ("28", "31"):  _r(RANGE, 1, E_RANGE_TEAM, "{away} presný počet gólov", shape=INTERVALS, unit="goals",
                     side="away"),
    # --- nové: stávka bez remízy a dvojtip vo všetkých športoch s remízou (riadny čas)
    ("31", "21"):  _r(DRAW_NO_BET, 2, E_DNB, "stávka bez remízy", _12),
    ("54", "21"):  _r(DRAW_NO_BET, 2, E_DNB, "stávka bez remízy", _12),
    ("31", "112"): _r(DRAW_NO_BET, 2, f"{E_PART}; {E_DNB}", "{p}. tretina - stávka bez remízy", _12,
                     period="period{p}"),
    ("31", "117"): _r(DOUBLE_CHANCE, 3, f"{E_PART}; {E_DC}", "{p}. tretina - dvojtip", _DC, period="period{p}"),
    ("54", "20"):  _r(DOUBLE_CHANCE, 3, E_DC, "dvojtip", _DC),
    ("28", "66"):  _r(DOUBLE_CHANCE, 3, f"{E_PART}; {E_DC}", "1. polčas - dvojtip", _DC, period="half1"),
    ("28", "82"):  _r(DOUBLE_CHANCE, 3, f"{E_PART}; {E_DC}", "2. polčas - dvojtip", _DC, period="half2"),
    ("28", "67"):  _r(DRAW_NO_BET, 2, f"{E_PART}; {E_DNB}", "1. polčas - stávka bez remízy", _12, period="half1"),
    ("28", "83"):  _r(DRAW_NO_BET, 2, f"{E_PART}; {E_DNB}", "2. polčas - stávka bez remízy", _12, period="half2"),
    ("54", "66"):  _r(DOUBLE_CHANCE, 3, f"{E_PART}; {E_DC}", "1. polčas - dvojtip", _DC, period="half1"),
    ("54", "82"):  _r(DOUBLE_CHANCE, 3, f"{E_PART}; {E_DC}", "2. polčas - dvojtip", _DC, period="half2"),
    ("54", "67"):  _r(DRAW_NO_BET, 2, f"{E_PART}; {E_DNB}", "1. polčas - stávka bez remízy", _12, period="half1"),
    ("54", "83"):  _r(DRAW_NO_BET, 2, f"{E_PART}; {E_DNB}", "2. polčas - stávka bez remízy", _12, period="half2"),
    ("5", "67"):   _r(DRAW_NO_BET, 2, f"{E_PART}; {E_DNB}", "1. polčas - stávka bez remízy", _12, period="half1"),
    ("5", "83"):   _r(DRAW_NO_BET, 2, f"{E_PART}; {E_DNB}", "2. polčas - stávka bez remízy", _12, period="half2"),
    ("5", "188"):  _r(DRAW_NO_BET, 2, f"{E_PART}; {E_DNB}", "{p}. štvrtina - stávka bez remízy", _12,
                     period="quarter{p}"),
    # --- nové: kombinované trhy (súčin 1/X/2, počtu gólov/bodov a BTTS; polčas/zápas), riadny čas
    ("28", "44"): _c(E_COMBO, "1x2 a celkový počet gólov", _w(), _t("goals")),
    ("31", "44"): _c(E_COMBO, "1x2 a celkový počet gólov", _w(), _t("goals")),
    ("54", "44"): _c(E_COMBO, "1x2 a celkový počet gólov", _w(), _t("goals")),
    ("5", "44"):  _c(E_COMBO, "1x2 a celkový počet bodov", _w(), _t("points")),
    ("28", "78"): _c(E_COMBO_PART, "1. polčas - výsledok a počet gólov", _w("half1"), _t("goals", "half1")),
    ("28", "248"): _c(E_COMBO_PART, "2. polčas - výsledok a počet gólov", _w("half2"), _t("goals", "half2")),
    ("28", "42"): _c(E_COMBO_BTTS, "výsledok a obaja dajú gól", _w(), _b()),
    ("28", "77"): _c(f"{E_COMBO_BTTS}; {E_PART}", "1. polčas - výsledok a obaja dajú gól", _w("half1"), _b("half1")),
    ("28", "247"): _c(f"{E_COMBO_BTTS}; {E_PART}", "2. polčas - výsledok a obaja dajú gól", _w("half2"), _b("half2")),
    ("28", "43"): _c(E_COMBO_BTTS, "počet gólov v zápase a obaja dajú gól", _t("goals"), _b()),
    ("28", "484"): _c(E_COMBO_PART, "1. polčas / zápas a počet gólov", _w("half1"), _w(), _t("goals")),
    ("28", "485"): _c(E_COMBO_PART, "1. polčas / zápas a počet gólov v 1. polčase", _w("half1"), _w(),
                      _t("goals", "half1")),
    # --- nové 2026-11-26: tímové počty v úseku, hráčske gemy, počet setov, polčas/zápas, rozdiel štvrtiny
    ("31", "430"): _r(TOTALS, 2, E_PERIOD_TEAM, "{p}. tretina - {home} počet gólov", shape=OVER_UNDER,
                      period="period{p}", unit="goals", side="home"),
    ("31", "431"): _r(TOTALS, 2, E_PERIOD_TEAM, "{p}. tretina - {away} počet gólov", shape=OVER_UNDER,
                      period="period{p}", unit="goals", side="away"),
    ("31", "438"): _r(TOTALS, 2, E_PERIOD_TEAM, "{p}. tretina - {home} počet gólov", shape=OVER_UNDER,
                      period="period{p}", unit="goals", side="home"),
    ("31", "439"): _r(TOTALS, 2, E_PERIOD_TEAM, "{p}. tretina - {away} počet gólov", shape=OVER_UNDER,
                      period="period{p}", unit="goals", side="away"),
    ("31", "441"): _r(TOTALS, 2, E_PERIOD_TEAM, "{p}. tretina - {home} počet gólov", shape=OVER_UNDER,
                      period="period{p}", unit="goals", side="home"),
    ("31", "442"): _r(TOTALS, 2, E_PERIOD_TEAM, "{p}. tretina - {away} počet gólov", shape=OVER_UNDER,
                      period="period{p}", unit="goals", side="away"),
    ("5", "194"):  _r(TOTALS, 2, E_PERIOD_TEAM, "{p}. štvrtina - {home} počet bodov", shape=OVER_UNDER,
                      period="quarter{p}", unit="points", side="home"),
    ("5", "195"):  _r(TOTALS, 2, E_PERIOD_TEAM, "{p}. štvrtina - {away} počet bodov", shape=OVER_UNDER,
                      period="quarter{p}", unit="points", side="away"),
    ("5", "497"):  _r(MARGIN, 1, E_MARGIN_QUARTER, "1. štvrtina - víťazný rozdiel", shape=INTERVALS,
                      period="quarter1", unit="points"),
    ("2", "170"):  _r(TOTALS, 2, E_PLAYER_GAMES, "{home} počet gemov", shape=OVER_UNDER, scope=NOT_APPLICABLE,
                      unit="games", side="home"),
    ("2", "171"):  _r(TOTALS, 2, E_PLAYER_GAMES, "{away} počet gemov", shape=OVER_UNDER, scope=NOT_APPLICABLE,
                      unit="games", side="away"),
    ("2", "350"):  _r(TOTALS, 2, f"{E_SETS}; rovnaký natívny typ 350 ako volejbal „Počet setov“",
                      "počet setov", shape=OVER_UNDER, scope=NOT_APPLICABLE, unit="sets"),
    ("5", "2370"): _c(E_COMBO_PART_POINTS, "1. štvrtina - výsledok a počet bodov", _w("quarter1"),
                      _t("points", "quarter1")),
    ("5", "2372"): _c(E_COMBO_PART_POINTS, "1. polčas - výsledok a počet bodov", _w("half1"),
                      _t("points", "half1")),
    ("28", "46"):  _c(E_HTFT, "1. polčas / zápas", _w("half1"), _w()),
    ("54", "46"):  _c(E_HTFT, "1. polčas / zápas", _w("half1"), _w()),
    # --- nové 2026-12-05: doložené zo záznamov 17. 11. 2026 (events_28, hub_stream, live_1..3)
    ("28", "57"):  _c(E_COMBO_BTTS_HALVES, "oba tímy skórujú v 1. polčase / 2. polčase", _b("half1"), _b("half2")),
    ("5", "755"):  _r(TOTALS, 2, E_PERIOD_TEAM_Q3, "3. štvrtina - {home} počet bodov", shape=OVER_UNDER,
                      period="quarter3", unit="points", side="home"),
    ("5", "756"):  _r(TOTALS, 2, E_PERIOD_TEAM_Q3, "3. štvrtina - {away} počet bodov", shape=OVER_UNDER,
                      period="quarter3", unit="points", side="away"),
    ("43", "692"): _r(HANDICAP, 2, f"{E_PART}; {E_HC_MONO}; záznamy live_1..3 17. 11. 2026 (stolný tenis 5. set)",
                      "5. set - body handicap", shape=LINES, period="set5", scope=NOT_APPLICABLE, unit="points"),
    # --- nové (Wave 2B): párny/nepárny súčet naprieč športmi (bez hokej OT+SO 103 a bez basketbal 2H/Q4!) ---
    ("28", "33"):  _r(ODD_EVEN, 2, E_OE, "nepár/pár (počet gólov)", _OE, unit="goals"),
    ("28", "34"):  _r(ODD_EVEN, 2, f"{E_OE}; {E_TEAM}", "{home} nepár/pár (počet gólov)", _OE,
                      unit="goals", side="home"),
    ("28", "35"):  _r(ODD_EVEN, 2, f"{E_OE}; {E_TEAM}", "{away} nepár/pár (počet gólov)", _OE,
                      unit="goals", side="away"),
    ("28", "73"):  _r(ODD_EVEN, 2, f"{E_PART}; {E_OE}", "1. polčas - nepár/pár (počet gólov)", _OE,
                      period="half1", unit="goals"),
    ("28", "93"):  _r(ODD_EVEN, 2, f"{E_PART}; {E_OE}", "2. polčas - nepár/pár (počet gólov)", _OE,
                      period="half2", unit="goals"),
    ("31", "33"):  _r(ODD_EVEN, 2, E_OE, "nepár/pár (počet gólov)", _OE, unit="goals"),
    ("31", "116"): _r(ODD_EVEN, 2, f"{E_PART}; {E_OE}", "{p}. tretina - nepár/pár (počet gólov)", _OE,
                      period="period{p}", unit="goals", periods=(1, 2, 3)),
    ("5", "33"):   _r(ODD_EVEN, 2, E_OE, "nepár/pár (počet bodov)", _OE, unit="points"),
    ("5", "73"):   _r(ODD_EVEN, 2, f"{E_PART}; {E_OE}", "1. polčas - nepár/pár (počet bodov)", _OE,
                      period="half1", unit="points"),
    ("5", "193"):  _r(ODD_EVEN, 2, f"{E_PART}; {E_OE}", "{p}. štvrtina - nepár/pár (počet bodov)", _OE,
                      period="quarter{p}", unit="points", periods=(1, 2, 3)),
    ("54", "33"):  _r(ODD_EVEN, 2, E_OE, "nepár/pár (počet gólov)", _OE, unit="goals"),
    ("54", "73"):  _r(ODD_EVEN, 2, f"{E_PART}; {E_OE}", "1. polčas - nepár/pár (počet gólov)", _OE,
                      period="half1", unit="goals"),
    ("54", "93"):  _r(ODD_EVEN, 2, f"{E_PART}; {E_OE}", "2. polčas - nepár/pár (počet gólov)", _OE,
                      period="half2", unit="goals"),
    ("2", "174"):  _r(ODD_EVEN, 2, f"{E_2WAY}; {E_OE}", "gemy - nepár/pár", _OE,
                      scope=NOT_APPLICABLE, unit="games"),
    ("2", "347"):  _r(ODD_EVEN, 2, f"{E_PART}; {E_OE}", "1. set - gemy nepár/pár", _OE,
                      period="set1", scope=NOT_APPLICABLE, unit="games"),
    ("41", "33"):  _r(ODD_EVEN, 2, f"{E_SETS}; {E_OE}", "nepár/pár (počet bodov)", _OE,
                      scope=NOT_APPLICABLE, unit="points"),
    ("41", "267"): _r(ODD_EVEN, 2, f"{E_PART}; {E_SETS}; {E_OE}", "{p}. set - nepár/pár (počet bodov)", _OE,
                      period="set{p}", scope=NOT_APPLICABLE, unit="points", periods=(1, 2, 3, 4, 5)),
    ("43", "278"): _r(ODD_EVEN, 2, f"{E_PART}; {E_SETS}; {E_OE}", "{p}. set - nepár/pár (počet bodov)", _OE,
                      period="set{p}", scope=NOT_APPLICABLE, unit="points", periods=(1, 2, 3, 4, 5, 6, 7)),
    # --- nové (Wave 2B): futbalové rohové kopy (len futbal 28, riadny hrací čas; karty zámerne neklasifikované) ---
    ("28", "209"): _r(HANDICAP, 3, E_CORNERS, "viac rohov", _1X2, unit="corners", line=0.0),
    ("28", "211"): _r(HANDICAP, 2, f"{E_CORNERS}; {E_HC_MONO}", "rohy - handicap", shape=LINES, unit="corners"),
    ("28", "212"): _r(TOTALS, 2, E_CORNERS, "počet rohov", shape=OVER_UNDER, unit="corners"),
    ("28", "213"): _r(RANGE, 1, E_CORNERS, "rozpätie rohov", shape=INTERVALS, unit="corners"),
    ("28", "214"): _r(RANGE, 1, f"{E_CORNERS}; {E_TEAM}", "{home} rozpätie rohov", shape=INTERVALS,
                      unit="corners", side="home"),
    ("28", "215"): _r(RANGE, 1, f"{E_CORNERS}; {E_TEAM}", "{away} rozpätie rohov", shape=INTERVALS,
                      unit="corners", side="away"),
    ("28", "216"): _r(ODD_EVEN, 2, f"{E_CORNERS}; {E_OE}", "rohy - nepár/pár", _OE, unit="corners"),
    ("28", "217"): _r(HANDICAP, 3, f"{E_PART}; {E_CORNERS}", "1. polčas - viac rohov", _1X2,
                      period="half1", unit="corners", line=0.0),
    ("28", "219"): _r(TOTALS, 2, f"{E_PART}; {E_CORNERS}", "1. polčas - počet rohov", shape=OVER_UNDER,
                      period="half1", unit="corners"),
    ("28", "220"): _r(RANGE, 1, f"{E_PART}; {E_CORNERS}; {E_TEAM}", "1. polčas - {home} presný počet rohov",
                      shape=INTERVALS, period="half1", unit="corners", side="home"),
    ("28", "221"): _r(RANGE, 1, f"{E_PART}; {E_CORNERS}; {E_TEAM}", "1. polčas - {away} presný počet rohov",
                      shape=INTERVALS, period="half1", unit="corners", side="away"),
    ("28", "222"): _r(RANGE, 1, f"{E_PART}; {E_CORNERS}", "1. polčas - rozpätie rohov", shape=INTERVALS,
                      period="half1", unit="corners"),
    ("28", "223"): _r(ODD_EVEN, 2, f"{E_PART}; {E_CORNERS}; {E_OE}", "1. polčas - rohy nepár/pár", _OE,
                      period="half1", unit="corners"),
    ("28", "321"): _r(HANDICAP, 2, f"{E_PART}; {E_CORNERS}; {E_HC_MONO}", "1. polčas - rohy handicap",
                      shape=LINES, period="half1", unit="corners"),
    ("28", "519"): _r(TOTALS, 2, f"{E_CORNERS}; {E_TEAM}", "{home} počet rohov", shape=OVER_UNDER,
                      unit="corners", side="home"),
    ("28", "520"): _r(TOTALS, 2, f"{E_CORNERS}; {E_TEAM}", "{away} počet rohov", shape=OVER_UNDER,
                      unit="corners", side="away"),
}
SPORT_UNMAPPED: dict[tuple[str, str], str] = {
    ("5", "93"): _BB_Q4_NOTE,
}
KNOWN_UNMAPPED: dict[str, str] = {
    "53": "kombinovaný trh s dvojtipom – scanner dvojtip v súčine výsledkov neporovnáva",
    "54": "kombinovaný trh s dvojtipom – scanner dvojtip v súčine výsledkov neporovnáva",
    "246": "kombinovaný trh s dvojtipom – scanner dvojtip v súčine výsledkov neporovnáva",
    "249": "kombinovaný trh s dvojtipom – scanner dvojtip v súčine výsledkov neporovnáva",
    "482": "kombinovaný trh s dvojtipom – scanner dvojtip v súčine výsledkov neporovnáva",
    "483": "kombinovaný trh s dvojtipom – scanner dvojtip v súčine výsledkov neporovnáva",
    "55": "multigóly: cenová konzistencia NEPREŠLA – intervaly „a-b“ nie sú súčtom implied kurzov "
          "presných gólov typu 29 (záznamy 17. 11. 2026: 19 zápasov, odchýlka až 96 %, priemer 70 %; "
          "„7+“ lacnejší než „5-6“, takže pásma nie sú intervaly jedného rozdelenia počtu gólov)",
    "486": "presný počet gólov v kombinácii – scanner presné skóre v súčine výsledkov neporovnáva",
    "481": "presný výsledok polčasu/zápasu v kombinácii – scanner presné skóre neporovnáva",
    "26": "prvý gól a výsledok – scanner poradie gólov neporovnáva",
    "45": "presný výsledok – scanner presné skóre neporovnáva",
    "103": "nepár/pár vrátane predĺženia a nájazdov: či sa nájazdový gól počíta do párnosti HP nedoložuje",
    "173": "presný počet setov – interval v setoch scanner neporovnáva (2-rozmerný výsledok)",
    "496": "bodový medzník („N. bod“) – scanner ho neporovnáva",
    "12": "2-cestná kombinácia (1. set a zápas) – scanner kombinácie bez 1X2 s remízou neporovnáva",
    "276": "2-cestná kombinácia (víťaz a počet gemov) – scanner kombinácie bez 1X2 s remízou neporovnáva",
    "319": "bodové rozpätie v basketbale – nejednoznačný rozsah (názov bez predĺženia, kurzy sedia na OT 183)",
}
UNVERIFIED = "typ trhu nie je overený"


def _norm(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "").replace("\xa0", " ")).strip().casefold()


def type_of(game: Mapping[str, Any]) -> str:
    """Natívny typ trhu: „19d429529976“ -> „19“, „25“ -> „25“."""
    return str(game.get("ID") or "").split("d", 1)[0]



def classified_game_ids(sport_id: str | None = None) -> tuple[int, ...]:
    """Dynamicky odvodené natívne GameIds z `RULES` pre rýchlu vrstvu (žiadny napevno zadaný zoznam).
    Každé nové pravidlo pridané do `RULES` sa automaticky stane kandidátom rýchlej vrstvy."""
    out: set[int] = set()
    for sid, tid in RULES:
        if sport_id is not None and sid != sport_id:
            continue
        if tid.isdigit():
            gid = int(tid)
            if 0 < gid <= 2**31 - 1:
                out.add(gid)
    return tuple(sorted(out))


def is_srl_category(text: Any) -> bool:
    """True iba pri explicitnom označení simulovanej reality; chráni skutočné ligy ako slovinská „1. SRL“."""
    norm = _norm(text)
    return any(tok in norm for tok in _SRL_CATEGORY_TOKENS)


def is_srl_event(event: Mapping[str, Any], path: tuple[Mapping[str, Any], ...] = ()) -> bool:
    """Doložená detekcia SRL udalostí (Simulated Reality League) bez falošného vylúčenia e-športu alebo „1. SRL“."""
    for node in path:
        if isinstance(node, Mapping) and is_srl_category(node.get("Name")):
            return True
    if is_srl_category(event.get("CategoryPath")):
        return True
    home, away = _teams(str(event.get("Name") or ""))
    if home and away:
        nh, na = _norm(home), _norm(away)
        if _SRL_PARTICIPANT_RE.search(nh) and _SRL_PARTICIPANT_RE.search(na):
            return True
    return False


def event_url(event_id: Any) -> str | None:
    """Validovaná Level 1 URL zápasu podľa C13; neznámy alebo neplatný identifikátor -> None (nikdy neháda)."""
    eid = str(event_id or "").strip()
    if not eid or not eid.isdigit():
        return None
    candidate = URL.format(eid)
    ok, _reason = validate_bookmaker_url(candidate, DEEP_LINK_CAPABILITIES.allowed_domains)
    return candidate if ok else None


def resolve_event_link(fx: Fixture, market: Market | None = None, selection: Selection | None = None,
                       *, verified: bool = False) -> DeepLinkTarget:
    """Vyrieši zdieľaný C13 deep-link kontrakt nad uloženým Tipos zápasom (Level 1 iba z validovaného ID)."""
    return resolve_deep_link(
        fx, "Tipos",
        market=market,
        selection=selection,
        verified=verified,
        capabilities=DEEP_LINK_CAPABILITIES,
    )


def collect_review_evidence(fixtures: Iterable[Fixture], *, max_groups: int = 200) -> list[dict[str, Any]]:
    """Zoskupí neklasifikované alebo odmietnuté trhy do ohraničených C10-kompatibilných záznamov (nie 1 riadok/zápas)."""
    groups: dict[tuple[str, str | None, str, str], dict[str, Any]] = {}
    for fx in fixtures:
        for m in fx.markets:
            if m.semantics is not None:
                continue
            tid = str(m.type_id or "")
            reason = str(m.note or UNVERIFIED)
            key = (fx.sport_raw, fx.sport, tid, reason)
            g = groups.get(key)
            if g is None:
                period_hint = ""
                m_seg = _SEGMENT_RE.match(_norm(m.name))
                if m_seg:
                    period_hint = m_seg.group(0).strip()
                elif "polčas" in _norm(m.name):
                    period_hint = "half"
                elif "tretina" in _norm(m.name):
                    period_hint = "period"
                elif "štvrtina" in _norm(m.name):
                    period_hint = "quarter"
                elif "set" in _norm(m.name):
                    period_hint = "set"
                g = {
                    "category": "market_classification",
                    "bookmaker": "Tipos",
                    "dedup_key": f"market_classification:Tipos:{fx.sport_raw}:{tid}:{reason}",
                    "sport_raw": fx.sport_raw,
                    "sport": fx.sport,
                    "type_id": tid,
                    "period_hint": period_hint or None,
                    "raw_name": m.name,
                    "raw_labels": [s.name for s in m.selections[:12]],
                    "representative_odds": [
                        {"id": s.id, "name": s.name, "price": s.price, "status": s.status}
                        for s in m.selections[:6]
                    ],
                    "reason": reason,
                    "occurrences": 0,
                    "sample_event_ids": [],
                }
                groups[key] = g
            g["occurrences"] += 1
            if len(g["sample_event_ids"]) < 5 and fx.id not in g["sample_event_ids"]:
                g["sample_event_ids"].append(fx.id)
    ordered = sorted(groups.values(), key=lambda x: (-x["occurrences"], x["sport_raw"], x["type_id"]))
    return ordered[:max(0, int(max_groups))]

def classify(sport_id: str, type_id: str, name: str, odds: list[Mapping[str, Any]], home: str | None,
             away: str | None) -> tuple[Semantics | None, dict[str, str], str | None]:
    """-> (význam, TipID -> rola, dôvod chýbajúceho významu). Pri každej pochybnosti vráť dôvod."""
    rule = RULES.get((sport_id, type_id))
    if rule is None:
        return None, {}, SPORT_UNMAPPED.get((sport_id, type_id), KNOWN_UNMAPPED.get(type_id, UNVERIFIED))
    want, fill = rule.name, {}
    if "{" in want:
        if "{home}" in want or "{away}" in want:
            teams = _norm(home), _norm(away)
            if not all(teams) or teams[0] == teams[1]:
                return None, {}, "tímy zápasu sa nedajú rozlíšiť"
            fill["home"], fill["away"] = teams
        if "{p}" in want:                     # obdobie podľa názvu („1.–3. tretina“, „1.–5. set“), max. 7
            hit = _SEGMENT_RE.match(_norm(name) or "")
            if hit is None or len(hit.group(1)) > 2 or not 1 <= int(hit.group(1)) <= 7:
                return None, {}, "názov typu trhu nesedí s pravidlom"
            pnum = int(hit.group(1))
            if rule.periods is not None and pnum not in rule.periods:
                if sport_id == "5" and pnum == 4:
                    return None, {}, _BB_Q4_NOTE
                return None, {}, "názov typu trhu nesedí s pravidlom"
            fill["p"] = hit.group(1)
        if "{a}" in want:                     # európsky handicap: čiaru nesie názov typu („Handicap 0:2“)
            hit = re.search(r"(\d+):(\d+)$", _norm(name) or "")
            if hit is None or len(hit.group(1)) > 9 or len(hit.group(2)) > 9:
                return None, {}, "názov typu trhu nesedí s pravidlom"
            fill["a"], fill["b"] = hit.group(1), hit.group(2)
        want = want.format(**fill)
    sem = rule.semantics
    if "{" in sem.period:                       # obdobie („period2“, „set3“…) podľa názvu typu
        if "p" not in fill:
            return None, {}, "názov typu trhu nesedí s pravidlom"
        sem = replace(sem, period=sem.period.format(p=fill["p"]))
    if _norm(name) != want:
        return None, {}, "názov typu trhu nesedí s pravidlom"
    if any(not isinstance(o, Mapping) for o in odds):
        return None, {}, "neočakávané výsledky"
    ids = [_clean_id(o.get("TipID")) for o in odds]
    names = [_norm(o.get("Name")) for o in odds]
    if any(i is None for i in ids) or len(set(ids)) != len(ids) or len(set(names)) != len(names):
        return None, {}, "duplicitné výsledky"
    if rule.shape == NAMES:
        if set(names) != set(rule.roles or ()):
            return None, {}, "neočakávaná sada výsledkov"
        return sem, {i: rule.roles[n] for i, n in zip(ids, names)}, None
    if rule.shape == INTERVALS:                 # roly podľa názvov výsledkov; zvyšok = bez roly
        roles: dict[str, str] = {}
        for tip, text in zip(ids, names):
            role = _interval_of(text, sem.family)
            if role is None:
                if text not in _RESIDUAL:        # len reziduálne „iný“ smie ostať bez roly;
                    return None, {}, "neočakávané výsledky"    # neznámy tvar = neznáma varianta celého trhu
                continue
            if role in roles.values():
                return None, {}, "duplicitné výsledky"
            roles[tip] = role
        if not roles:
            return None, {}, "neočakávané výsledky"
        return sem, roles, None
    if rule.shape == COMBO_SHAPE:               # „X / Tím 1 a pod (1.5)“: jeden token na časť, v poradí častí
        roles: dict[str, str] = {}
        lines: set[float] = set()
        for tip, text in zip(ids, names):
            tokens = _COMBO_SPLIT.split(text)
            if len(tokens) != len(sem.parts):
                return None, {}, "neočakávané výsledky"
            role = []
            for tok, part in zip(tokens, sem.parts):
                if part.family == TOTALS:
                    hit = _OU_RE.match(tok)
                    if hit is None:
                        return None, {}, "neočakávané výsledky"
                    val = float(hit.group(2))
                    if not math.isfinite(val) or val < 0:
                        return None, {}, "rôzne čiary alebo nie polová čiara"
                    role.append(_SIDE[hit.group(1)])
                    lines.add(val)
                elif (r := (_W3 if part.family == WINNER else _YN_ROLE).get(tok)) is None:
                    return None, {}, "neočakávané výsledky"
                else:
                    role.append(r)
            if "+".join(role) in roles.values():
                return None, {}, "duplicitné výsledky"
            roles[tip] = "+".join(role)
        has_line = any(p.family == TOTALS for p in sem.parts)
        if has_line:
            if len(lines) != 1:
                return None, {}, "rôzne čiary alebo nie polová čiara"
            sole = next(iter(lines))
            if not math.isfinite(sole) or sole < 0 or (2 * sole) % 2 != 1:
                return None, {}, "rôzne čiary alebo nie polová čiara"
            line: float | None = sole
        else:
            line = None
        parts = tuple(replace(p, line=line) if p.family == TOTALS else p for p in sem.parts)
        return replace(sem, way=math.prod(p.way for p in parts), parts=parts), roles, None
    if rule.shape == EU_LINE:
        roles: dict[str, str] = {}
        for tip, text in zip(ids, names):
            hit = _EHC.match(text)
            if hit is None or (hit.group(2), hit.group(3)) != (fill.get("a"), fill.get("b")) \
                    and (hit.group(4), hit.group(5)) != (fill.get("a"), fill.get("b")):
                return None, {}, "neočakávané výsledky"
            side = "draw" if hit.group(4) is not None else "home" if hit.group(1) == "tím 1" else "away"
            if side in roles.values():
                return None, {}, "neočakávané výsledky"
            roles[tip] = side
        if set(roles.values()) != {"home", "draw", "away"}:
            return None, {}, "európsky handicap: chýba výsledok"
        return replace(sem, line=float(int(fill["a"]) - int(fill["b"]))), roles, None
    roles: dict[str, str] = {}
    pattern = _OU_RE if rule.shape == OVER_UNDER else _HC_RE
    lines: dict[str, float] = {}
    for tip, text in zip(ids, names):
        hit = pattern.match(text)
        if hit is None or _SIDE[hit.group(1)] in lines:
            return None, {}, "neočakávané výsledky"
        val = float(hit.group(2))
        if not math.isfinite(val):
            return None, {}, "neočakávané výsledky"
        roles[tip] = _SIDE[hit.group(1)]
        lines[roles[tip]] = val
    if rule.shape == OVER_UNDER:
        if set(lines) != {"over", "under"} or lines["over"] != lines["under"] or lines["over"] < 0:
            return None, {}, "chýba strana alebo rôzne čiary"
        return replace(sem, line=lines["over"]), roles, None
    if set(lines) != {"home", "away"} or lines["home"] != -lines["away"]:
        return None, {}, "handicap strán nie je zrkadlový"
    return replace(sem, line=lines["home"] + 0.0), roles, None      # + 0.0: -0.0 -> 0.0


def _clean_id(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    if isinstance(value, int) and abs(value) >= 10**30:
        return None
    s = str(value).strip()
    return s or None


def _ref_sportradar(value: Any) -> dict[str, str]:
    if type(value) is int and 0 < value < 10**18:
        return {"sportradar": str(value)}
    if isinstance(value, str) and value.strip():
        return {"sportradar": value.strip()}
    return {}


def _safe_ms_to_sec(raw: Any) -> float | None:
    if type(raw) is not int:
        return None
    try:
        val = raw / 1000
    except OverflowError:
        return None
    return val if math.isfinite(val) else None


def _status(*states: Any) -> str:
    """Najhorší zo stavov OfferItemState; neznámy stav sa správa ako pozastavený."""
    out = OPEN
    for s in states:
        s = s or 0
        if s == _CLOSED_STATE:
            return CLOSED
        if s not in _OPEN_STATES:
            out = SUSPENDED
    return out


def selection(raw: Mapping[str, Any], role: str | None, confirmed_at: float | None = None) -> Selection:
    """Kurz 0/1 (LIVE „State 3, Rate 0“) = mimo ponuky: price None, pôvodná hodnota v `extra`."""
    rate, state = raw.get("Rate"), raw.get("State") or 0
    price: float | None = None
    if isinstance(rate, (int, float)) and not isinstance(rate, bool):
        try:
            f = float(rate)
        except OverflowError:
            f = math.nan
        if math.isfinite(f) and f > 1:
            rounded = round(f, 3)
            if valid_price(rounded):
                price = rounded
    ok = price is not None
    status = _status(state)
    extra = {k: v for k, v in (("state", None if state in _OPEN_STATES else state),
                               ("rate", None if ok else rate)) if v is not None}
    if confirmed_at is not None and ok and status == OPEN:
        # Dôkaz pozorovania: čas prijatia surovej odpovede nesúcej tento OPEN kurz+ID (pred merge).
        extra["confirmed_at"] = confirmed_at
    sid = _clean_id(raw.get("TipID")) or str(raw.get("TipID"))
    return Selection(sid, sys.intern(str(raw.get("Name") or "")), price, status, role, extra)


def market(sport_id: str, group: Mapping[str, Any], game: Mapping[str, Any], detail: Mapping[str, Any],
           home: str | None, away: str | None, observed_at: float, transport: str, *,
           confirmed_at: float | None = None, partial: bool = False,
           overview_request_id: str | None = None, selection_confirmed_at: float | None = None) -> Market:
    type_id = sys.intern(type_of(game))
    name = sys.intern(str(game.get("Name") or detail.get("Name") or ""))
    raw_odds = detail.get("OddsList")
    odds = [o for o in raw_odds if isinstance(o, Mapping)] if isinstance(raw_odds, (list, tuple)) else []
    sem, roles, note = classify(sport_id, type_id, name, odds, home, away)
    states = {"game_state": game.get("State"), "detail_state": detail.get("State")}
    grp = group.get("Name")
    extra: dict[str, Any] = {
        k: v for k, v in (
            ("game", game.get("ID")),
            ("group", sys.intern(str(grp)) if grp else None),
            ("line_number", detail.get("LineNumber")),
            ("suspended", detail.get("Suspended")),
            *((k, s) for k, s in states.items() if (s or 0) not in _OPEN_STATES),
        ) if v
    }
    if partial:
        extra["confirmed_by_fixture"] = False
        extra["partial_source"] = "partial_catalogue" if transport == "rest:events" else "fast_classified"
        if overview_request_id:
            extra["overview_request_id"] = overview_request_id
    status = _status(game.get("State"), detail.get("State"), 3 if detail.get("Suspended") else 0)
    seen_sids: set[str] = set()
    sels: list[Selection] = []
    for o in odds:
        sid = _clean_id(o.get("TipID"))
        if sid is None or sid in seen_sids:
            continue
        seen_sids.add(sid)
        sels.append(selection(o, roles.get(sid) if sem else None, selection_confirmed_at))
    mid = _clean_id(detail.get("ID")) or str(detail.get("ID"))
    return Market(mid, name, tuple(sels),
                  type_id=type_id, status=status, semantics=sem, note=sys.intern(note) if note else None,
                  observed_at=observed_at, transport=sys.intern(transport), confirmed_at=confirmed_at, extra=extra)


def _markets(sport_id: str, event: Mapping[str, Any], home: str | None, away: str | None, observed_at: float,
             transport: str, *, confirmed_at: float | None = None, partial: bool = False,
             overview_request_id: str | None = None, selection_confirmed_at: float | None = None) -> tuple[Market, ...]:
    """Všetky detaily zápasu. Skupina „NOVÉ“ opakuje detaily z iných skupín s rovnakým ID -> berie sa prvý."""
    seen: set[str] = set()
    out = []
    groups = event.get("GameGroups")
    if not isinstance(groups, (list, tuple)):
        return ()
    for group in groups:
        if not isinstance(group, Mapping):
            continue
        games = group.get("Games")
        if not isinstance(games, (list, tuple)):
            continue
        for game in games:
            if not isinstance(game, Mapping):
                continue
            details = game.get("Details")
            if not isinstance(details, (list, tuple)):
                continue
            for detail in details:
                if not isinstance(detail, Mapping):
                    continue
                did = _clean_id(detail.get("ID"))
                if did is None or did in seen:
                    continue
                seen.add(did)
                out.append(market(sport_id, group, game, detail, home, away, observed_at, transport,
                                  confirmed_at=confirmed_at, partial=partial,
                                  overview_request_id=overview_request_id,
                                  selection_confirmed_at=selection_confirmed_at))
    return tuple(out)

def _teams(name: str) -> tuple[str | None, str | None]:
    """„Domáci - Hostia“; dlhodobé stávky (bez „ - “) a nejednoznačné názvy účastníkov nemajú."""
    parts = name.split(" - ")
    if len(parts) != 2 or not all(p.strip() for p in parts):
        return None, None
    return parts[0].strip(), parts[1].strip()


def _start(raw: Any) -> float | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        ts = datetime.fromisoformat(raw).timestamp()
    except (ValueError, OverflowError, OSError):
        return None
    return ts if math.isfinite(ts) else None


def prematch(sport_id: str, path: tuple[Mapping[str, Any], ...], event: Mapping[str, Any], *, confirmed_at: float,
             max_age: float, observed_at: float, transport: str = "rest:events",
             complete: bool = True, market_confirmed_at: float | None = None,
             overview_request_id: str | None = None) -> Fixture:
    """Zápas z protobuf stromu (zoznam alebo detail). `path` = kategórie [šport, krajina, súťaž …]; zoznam so
    všetkými GameIds nesie celú ponuku zápasu (`complete=True`), rýchla vrstva len filtrovanú podmnožinu (`complete=False`)."""
    if not isinstance(event, Mapping):
        raise ContractError("Tipos event musí byť objekt")
    fid = _clean_id(event.get("Id"))
    if fid is None:
        raise ContractError("Tipos event bez platného Id")
    name = str(event.get("Name") or "")
    home, away = _teams(name)
    league = [b for b in (path[1:] if isinstance(path, (list, tuple)) else ()) if isinstance(b, Mapping)]
    raw_date = event.get("Date")
    date = raw_date.get("Value") if isinstance(raw_date, Mapping) else None
    srl = is_srl_event(event, tuple(b for b in (path or ()) if isinstance(b, Mapping)))
    extra: dict[str, Any] = {k: v for k, v in (("category_id", event.get("CategoryId")),
                                               ("is_live", event.get("IsLive")),
                                               ("statistics_id", event.get("StatisticsExternalId"))) if v}
    if srl:
        extra["srl"] = True
    if not complete:
        extra["header_only_confirm"] = True
        extra["partial_overview"] = True
    eff_market_ts = market_confirmed_at if market_confirmed_at is not None else (confirmed_at if not complete else None)
    selection_ts = observed_at if type(observed_at) in (int, float) and math.isfinite(observed_at) and observed_at > 0 else None
    declared = event.get("DetailCount")
    comp_id = _clean_id(league[-1].get("Id")) if league else None
    return Fixture(
        id=fid, name=name, sport_raw=sys.intern(str(sport_id)), confirmed_at=confirmed_at, max_age=max_age,
        markets=_markets(sport_id, event, home, away, observed_at, transport,
                         confirmed_at=eff_market_ts, partial=not complete,
                         overview_request_id=overview_request_id,
                         selection_confirmed_at=selection_ts),
        sport=SPORTS.get(sport_id),
        competition=" / ".join(str(b.get("Name")) for b in league if b.get("Name")),
        competition_id=comp_id,
        home=home, away=away, start=_safe_ms_to_sec(date), live=False,
        complete=complete, declared_markets=declared if type(declared) is int and declared >= 0 else None,
        observed_at=observed_at,
        # StatisticsExternalId = Sportradar match id (evidencia: events_*.json.gz, 119/155 zápasov)
        url=event_url(fid), extra=extra,
        refs=_ref_sportradar(event.get("StatisticsExternalId")))

# Polia LIVE zápasu, z ktorých fixture vzniká; StateTime/Stats/MatchTracker sa menia stále a nepoužívajú sa.
LIVE_KEYS = ("Name", "Date", "State", "StateName", "CategoryPath", "DetailsCount", "Results", "GameGroups", "ExternalID")


def live_key(event: Mapping[str, Any]) -> tuple:
    return tuple(event.get(k) for k in LIVE_KEYS)


def live_declared(event: Mapping[str, Any], detail: bool = False) -> int | None:
    """Deklarovaný počet trhov LIVE zápasu. DetailsCount SignalR detailu počíta aj opakovania toho istého detailu
    v skupine „NOVÉ“ (overené 62/62 zápasov 17. 11. 2026) -> pri detaile DetailsCount − opakovania."""
    declared = event.get("DetailsCount")
    if type(declared) is not int or declared < 0:
        return None
    if not detail:
        return declared
    ids: list[str] = []
    groups = event.get("GameGroups")
    if isinstance(groups, (list, tuple)):
        for group in groups:
            if not isinstance(group, Mapping):
                continue
            games = group.get("Games")
            if not isinstance(games, (list, tuple)):
                continue
            for game in games:
                if not isinstance(game, Mapping):
                    continue
                details = game.get("Details")
                if not isinstance(details, (list, tuple)):
                    continue
                for d in details:
                    if isinstance(d, Mapping):
                        did = _clean_id(d.get("ID"))
                        if did is not None:
                            ids.append(did)
    return max(0, declared - (len(ids) - len(set(ids))))


def live(sport_id: str, event: Mapping[str, Any], *, confirmed_at: float, max_age: float,
         observed_at: float, detail: bool = False) -> Fixture:
    """Zápas z LIVE zoznamu (JSON; len hlavné trhy, DetailsCount je viac -> complete=False) alebo zo SignalR
    detailu (`detail`: celá ponuka zápasu v rovnakom tvare -> complete=True)."""
    if not isinstance(event, Mapping):
        raise ContractError("Tipos LIVE event musí byť objekt")
    fid = _clean_id(event.get("ID"))
    if fid is None:
        raise ContractError("Tipos LIVE event bez platného ID")
    name = str(event.get("Name") or "")
    home, away = _teams(name)
    sport = SPORTS.get(sport_id)
    markets = _markets(sport_id, event, home, away, observed_at, "signalr" if detail else "rest:live")
    declared = live_declared(event, detail)
    raw_results = event.get("Results")
    main = next((r for r in (raw_results if isinstance(raw_results, (list, tuple)) else ())
                 if isinstance(r, dict) and r.get("MainResult")), {})
    score = main.get("Score")
    score = score.replace(":", "-", 1) if sport in SCORE_SPORTS and isinstance(score, str) and ":" in score else None
    extra: dict[str, Any] = {k: v for k, v in (("state", event.get("State")), ("state_name", event.get("StateName")),
                                               ("score", main.get("Score")), ("external_id", event.get("ExternalID")),
                                               ("sport_ext_id", event.get("SportExtId"))) if v is not None}
    if is_srl_event(event):
        extra["srl"] = True
    return Fixture(
        id=fid, name=name, sport_raw=sys.intern(str(sport_id)), confirmed_at=confirmed_at, max_age=max_age,
        markets=markets, sport=sport,
        competition=str(event.get("CategoryPath") or ""), home=home, away=away, start=_start(event.get("Date")),
        live=True, status=_status(event.get("State")), complete=detail, declared_markets=declared,
        observed_at=observed_at, url=event_url(fid), score=score,
        # ExternalID v LIVE = Sportradar; pozri docs/matching-baseline.md §1.
        clock=str(event.get("StateName") or "") or None, extra=extra,
        refs=_ref_sportradar(event.get("ExternalID")))
