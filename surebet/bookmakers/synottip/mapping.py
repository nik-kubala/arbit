"""Synottip (sport.synottip.sk) -> kontrakt zbernej vrstvy: každý zápas, trh a výsledok; význam len tam, kde je doložený.

Čisté funkcie bez siete a hodín. Vstup sú rovnaké tvary ako u Tiposu (`surebet.bookmakers.tipos.api`
`decode`/`walk`): protobuf strom kategórií + GameGroups (PRE-MATCH) a JSON (LIVE index aj LIVE detail).
Semantika Tiposu (športové ID, tipové názvy) sa prenášať nesmie – kľúčom je ľudské meno športu
z natívneho katalógu (LanguageID=17: `Futbal`, `Hokej`, …), ktoré volajúci dodáva.

Natívny tvar (doložené v fixtures 2026-11-17 a app.min.js):
- jeden trh kontraktu = jeden `Detail`; natívny typ = číslo pred „d“ v `Game.ID` („19d480270854“ -> „19“);
  viacčiarové typy majú holé „25“ a viac detailov;
- `OfferItemState`: None=0, Created=1, Opened=2, Suspended=3, Closed=4 (app.min.js). PRE-MATCH protobuf
  `State` neobsahuje vôbec – v ponuke je kurz podľa `Rate` (UI kreslí tlačidlo len pri `Rate > 1`), stav
  „open“ predvolený. LIVE JSON má `State` na zápase, trhu (game) aj výsledku;
- kurz mimo ponuky = `Rate` 0/1 (a v LIVE aj `State` 3): Selection so statusom suspended a price None,
  pôvodná hodnota v `extra` – kurz sa nikdy nestráca a nikdy sa nedáva do arbitráže.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Iterable, Mapping

from ...ingestion.contract import (BTTS, CLOSED, COMBO, DOUBLE_CHANCE, DRAW_NO_BET, HANDICAP, MARGIN, MATCH,
                                   NOT_APPLICABLE, ODD_EVEN, OPEN, OVERTIME, RANGE, REGULATION, SUSPENDED, TOTALS,
                                   WINNER, ContractError, Fixture, Market, Selection, Semantics, interval_role,
                                   valid_price)

# Ľudské meno športu z katalógu (GetWebStandardCategories aj LIVE index menujú rovnako) -> šport scannera.
# „E-športy“ = skutočné e-športové zápasy (30. 11. 2026: Counter-Strike, Overwatch; Fortuna aj Niké dávajú CS pod
# `esports`), bez Semantics. Simulované e-varianty (eBasketbal, eFutbal …) a športy, pre ktoré scanner nemá kľúč
# (ingestion.semantics.SPORTS), sa stále zbierajú, len bez športu scannera.
SPORTS: dict[str, str] = {"Futbal": "soccer", "Hokej": "icehockey", "Tenis": "tennis", "Basketbal": "basketball",
                          "Volejbal": "volleyball", "Stolný tenis": "tabletennis", "Hádzaná": "handball",
                          "E-športy": "esports"}
SCORE_SPORTS = {"soccer"}       # skóre „1:2“ -> „1-2“ len tam, kde sa porovnáva s inými zdrojmi (matcher)
URL_LIVE = "https://sport.synottip.sk/live/live-zapas/{}"   # jediná URL doložená NAVIGÁCIOU v HAR zázname
NAMES, OVER_UNDER, LINES, EU_LINE, COMBO_SHAPE, INTERVALS = (
    "names", "over_under", "handicap", "eu_line", "combo", "intervals")
# OfferItemState z app.min.js: 0 None, 1 Created, 2 Opened, 3 Suspended, 4 Closed (LIVE game aj kurz).
# Created (1) sa správa ako pozastavený – kurzy ešte nie sú v predaji; PRE-MATCH proto stav ne posiela.
_OPEN_STATES, _CLOSED_STATE = (0, 2), 4

_HP = "herný plán SYNOTtip 2026 (č. 000347/2026, synottip.sk/herny-plan)"
E_REG = f"{_HP} čl. 15.2: oficiálny výsledok = dosiahnutý na ihrisku v základnej hracej dobe (bez predĺženia)"
E_HC = f"{_HP} čl. 14.16: náskok z názvu sa pripočítava k výsledku dosiahnutému na ihrisku " \
        f"vo vopred stanovenej hracej dobe"
E_OT = f"názov typu výslovne „vrátane predĺženia (a nájazdov)“ – jediné vyhodnotenie, ktoré počíta aj " \
       f"predĺženie (výnimka z {_HP} čl. 15.2); dvojcestný 1/2"
E_2WAY = f"{_HP} čl. 8 písm. I.a: stávková udalosť s dvoma možnými výsledkami (tenis, sety; bez remízy)"
E_PART = f"{_HP} čl. 8 písm. I.d: výsledok dielčej časti zápasu („1. polčas“)"
# Polčasové trhy: obdobie nesie natívny typ („2. polčas - …“ je iný typ než zápasový, oba v tom istom zápase)
# a presný názov typu; záznam 17. 11. 2026 – ten istý trh v 1. aj 2. polčase má iné kurzy než zápasový
# (2. polčas 2.5 „Pod“ 1.48 vs zápas 2.5 „Pod“ 3.49) a 1. polčas 69/64 už doložené.
E_HALF = f"{E_PART}; záznam: samostatný natívny typ predpony „1./2. polčas“ s presným názvom typu – iné kurzy " \
         f"než ten istý trh zápasu (2. polčas 2.5 Pod 1.48 vs zápas 2.5 Pod 3.49)"
# Tímové polčasy: „Tím1/Tím2“ sú tie isté strany ako v 27/28 (domáci/hostia) – poradie kurzov „Nad (0.5)“
# Tím1 < Tím2 je rovnaké vo všetkých troch obdobiach (1.05 vs 1.28 zápas, 1.37 vs 2.02 a 1.27 vs 1.74 polčasy).
E_TEAM_HALF = f"{E_HALF}; „Tím1/Tím2“ = tie isté strany ako 27/28 – „Nad (0.5)“ Tím1 je lacnejšie než Tím2 v zápase " \
              f"(1.05 vs 1.28), v 1. polčase (1.37 vs 2.02) aj v 2. polčase (1.27 vs 1.74), takže označenie tímu " \
              f"sa medzi obdobiami nemení"
# Európsky (trojcestný) handicap „Handicap a:b“: čiara = a − b pre domácich, remíza = nerozhodný stav po čiare.
E_EH = f"{E_HC}; záznam 17. 11. 2026 – „Tím 1/Remíza/Tím 2“ pri „Handicap a:b“ s čiarou domácich a − b sedí s " \
       f"dvojcestným handicapom (24/68/85) na tej istej čiare (implied: domáci + remíza/2 = ah domáci, max. " \
       f"odchýlka 4,3 p. b., 4 trhy); opačné znamienko b − a nesedie o 31,6–60,3 p. b. (4 trhy) a „1:0“/„2:0“ " \
       f"(kladná čiara domácich) je lacnejšie než „0:1“/„0:2“, takže čiara patrí domácim"
E_COMBO = f"{E_REG}; záznam 17. 11. 2026 – výsledok kombinácie = tokeny už doložených trhov zápasu " \
          f"(19 „Tím 1/Remíza/Tím 2“, 25 „Nad/Pod (x)“, 64, 69), marginály implied pravdepodobností sedia s " \
          f"doloženými trhmi (44 do 2,3 p. b. proti 19/25, 484 do 2,0 p. b. proti 64/25, 485 do 2,0 p. b. proti " \
          f"64/69, 46 do 1,2 p. b. proti 64/19, 248 do 0,4 p. b. proti 81/89) a ponúkaná sada výsledkov = presne " \
          f"dosiahnuteľné kombinácie – čiary sú polové, žiadna časť sa nevracia"
# R19 dvojúrovňová politika: kanonická sémantika z jednoznačných natívnych záznamov sondy (probe_ext_*),
# pričom písomné pravidlo vyhodnotenia riadneho dohrania stráži `settlement_tiers.py` (tieto rodiny ostávajú
# `completed='unverified'`, kým ich nepokryje explicitný článok HP 2026).
E_PROBE = "R19 dvojúrovňová politika: jednoznačný natívny tvar a konzistencia kurzov overené na sondách " \
          "(prematch_ext_3925289, probe_ext_3906268/3966550/3990278/3993929); vyhodnotenie v settlement_tiers ostáva neoverené"
E_HOKEJ_TEAM = f"{E_REG}; probe_ext_3906268 (Toronto Marlies - Rochester Americans): Tím1=domáci, Tím2=hostia " \
               f"(favorit 19 2,29 < 2,49 sedí s Tím1 Nad 2.5 1,64 < Tím2 Nad 2.5 1,72 na všetkých 5 čiarach)"
_BB_Q4_NOTE = "2. polčas / 4. štvrtina basketbalu: započítanie predĺženia nie je v HP doložené – zámerne neklasifikované"

_1X2 = {"1": "home", "0": "draw", "2": "away"}        # synottip label remízy je „0“ (Tipos mal „x“)
_12 = {"1": "home", "2": "away"}
_DC = {"10": "1X", "02": "X2", "12": "12"}            # synottip dvojtip: 10/02/12 (nie Tipos 1x/x2)
_YN = {"áno": "yes", "nie": "no"}
_OE = {"nepár": "odd", "pár": "even"}                 # sondy: presné slovenské labely Nepár=odd, Pár=even
_W3 = {"tím 1": "home", "remíza": "draw", "tím 2": "away"}   # slovné strany: EH aj tokeny kombinácií
_OU_RE = re.compile(r"^(pod|nad) \(([+-]?\d+(?:\.\d+)?)\)$")      # „Pod (2.5)“ / „Nad (2.5)“
_HC_RE = re.compile(r"^tím ([12]) \(([+-]?\d+(?:\.\d+)?)\)$")    # „Tím 1 (-1.5)“ / „Tím 2 (+1.5)“
_EH_RE = re.compile(r"(\d+):(\d+)$")                             # „Handicap 0:1“ / „1. polčas - Handicap 1:0“
_PERIOD_NUM_RE = re.compile(r"^(\d+)\. ")                        # „1. tretina“, „2. štvrtina“, „1. set - Víťaz“
_COMBO_SPLIT = re.compile(r"\s*/\s*| a ")                         # „Tím 1 / Tím 2 a pod (1.5)“: token na časť
_MARGIN_RE = re.compile(r"^tím ([12]) o (\d+)(?:-(\d+))?\+?$")   # „Tím 1 o 1“ / „Tím 2 o 3+“
_COUNT_RE = re.compile(r"^(\d+)(?:-(\d+))?\+?$")                 # „0“ / „2-3“ / „5+“
_RESIDUAL = ("iný", "iné")
_SIDE = {"pod": "under", "nad": "over", "1": "home", "2": "away"}
_INF = float("inf")


def _interval_of(text: str, family: str) -> tuple[str, int | float, int | float] | None:
    """Názov výsledku intervalového trhu -> (rola „od:do“, lo, hi); None = neznámy/reziduálny výber."""
    if family == MARGIN:
        if text == "remíza":
            return interval_role(0, 0), 0, 0
        hit = _MARGIN_RE.match(text)
        if hit is None or len(hit.group(2)) > 9 or (hit.group(3) is not None and len(hit.group(3)) > 9):
            return None
        side, lo, hi = hit.group(1), int(hit.group(2)), int(hit.group(3) or hit.group(2))
        if lo > hi:
            return None
        if text.endswith("+"):
            if side == "1":
                return interval_role(lo, _INF), lo, _INF
            return interval_role(-_INF, -lo), -_INF, -lo
        if side == "1":
            return interval_role(lo, hi), lo, hi
        return interval_role(-hi, -lo), -hi, -lo
    hit = _COUNT_RE.match(text)
    if hit is None or len(hit.group(1)) > 9 or (hit.group(2) is not None and len(hit.group(2)) > 9):
        return None
    lo, hi = int(hit.group(1)), int(hit.group(2) or hit.group(1))
    if lo > hi:
        return None
    hi_v: int | float = _INF if text.endswith("+") else hi
    return interval_role(lo, hi_v), lo, hi_v


@dataclass(frozen=True)
class Rule:
    semantics: Semantics             # bez čiary; pri totals/handicape ju doplní classify() z výsledkov
    name: str                        # presný názov typu (casefold); „{…}“ = meno tímu/úsek/čiara
    evidence: str                    # KDE je ohlásený význam (herný plán, pole v dátach, záznam)
    roles: Mapping[str, str] | None = None   # NAMES: názov výsledku (casefold) -> rola
    shape: str = NAMES
    periods: tuple[int, ...] | None = None   # povolené čísla úsekov pre {p} (napr. (1, 2, 3) blokuje Q4!)


def _r(family: str, way: int, evidence: str, name: str, roles: Mapping[str, str] | None = None, shape: str = NAMES,
       period: str = MATCH, scope: str = REGULATION, unit: str | None = None, side: str | None = None,
       periods: tuple[int, ...] | None = None) -> Rule:
    return Rule(Semantics(family, way, period, scope, unit, side=side), name, evidence, roles, shape, periods)


def _c(evidence: str, name: str, *parts: Semantics) -> Rule:
    """Kombinovaný trh: časti v kanonickom poradí (úsek pred zápasom); čiaru počtu doplní classify()."""
    return Rule(Semantics(COMBO, math.prod(p.way for p in parts), parts=parts), name, evidence, None, COMBO_SHAPE)


# (meno športu, natívny typ) -> pravidlo. Dvojúrovňová politika R19: kanonická sémantika len pre
# jednoznačné, na sondách overené trhy; vyhodnotenie riadneho dohrania stráži `settlement_tiers.py`.
# Nejednoznačné/nekompatibilné trhy (Safebet 2629, hokej OT+SO 101/102, basketbal 2H/Q4, multigóly 55,
# dvojtipové kombinácie 53/54) ostávajú zámerne bez významu s dôvodom v SPORT_UNMAPPED / KNOWN_UNMAPPED.
RULES: dict[tuple[str, str], Rule] = {
    # --- Futbal: HP 2026 doložené ---
    ("Futbal", "19"): _r(WINNER, 3, f"{E_REG}; záznam: Zápas 1/0/2", "zápas", _1X2),
    ("Futbal", "24"): _r(HANDICAP, 2, f"{E_HC} (futbal: góly)", "handicap", shape=LINES, unit="goals"),
    ("Futbal", "25"): _r(TOTALS, 2, f"{E_REG}; záznam: Pod (x)/Nad (x) počtu gólov", "celkový počet gólov",
                         shape=OVER_UNDER, unit="goals"),
    ("Futbal", "27"): _r(TOTALS, 2, f"{E_REG}; tím1 = domáci („ - “ v názve zápasu)", "tím1 celkový počet gólov",
                         shape=OVER_UNDER, unit="goals", side="home"),
    ("Futbal", "28"): _r(TOTALS, 2, f"{E_REG}; tím2 = hostia", "tím2 celkový počet gólov", shape=OVER_UNDER,
                         unit="goals", side="away"),
    ("Futbal", "64"): _r(WINNER, 3, f"{E_PART}; záznam: 1/0/2", "1. polčas", _1X2, period="half1"),
    ("Futbal", "69"): _r(TOTALS, 2, f"{E_PART}: góly 1. polčasu (bez nadstavenia)", "1. polčas - počet gólov",
                         shape=OVER_UNDER, period="half1", unit="goals"),
    ("Futbal", "70"): _r(TOTALS, 2, E_TEAM_HALF, "1. polčas - tím1 počet gólov",
                         shape=OVER_UNDER, period="half1", unit="goals", side="home"),
    ("Futbal", "71"): _r(TOTALS, 2, E_TEAM_HALF, "1. polčas - tím2 počet gólov",
                         shape=OVER_UNDER, period="half1", unit="goals", side="away"),
    ("Futbal", "90"): _r(TOTALS, 2, E_TEAM_HALF, "2. polčas - tím1 počet gólov",
                         shape=OVER_UNDER, period="half2", unit="goals", side="home"),
    ("Futbal", "91"): _r(TOTALS, 2, E_TEAM_HALF, "2. polčas - tím2 počet gólov",
                         shape=OVER_UNDER, period="half2", unit="goals", side="away"),
    ("Futbal", "81"): _r(WINNER, 3, E_HALF, "2. polčas", _1X2, period="half2"),
    ("Futbal", "89"): _r(TOTALS, 2, E_HALF, "2. polčas - počet gólov", shape=OVER_UNDER, period="half2",
                         unit="goals"),
    ("Futbal", "68"): _r(HANDICAP, 2, f"{E_HALF}; {E_HC}", "1. polčas - handicap", shape=LINES, period="half1",
                         unit="goals"),
    ("Futbal", "85"): _r(HANDICAP, 2, f"{E_HALF}; {E_HC}", "2. polčas - handicap", shape=LINES, period="half2",
                         unit="goals"),
    ("Futbal", "22"): _r(HANDICAP, 3, E_EH, "handicap {a}:{b}", shape=EU_LINE, unit="goals"),
    ("Futbal", "169"): _r(HANDICAP, 3, f"{E_EH}; {E_PART}", "1. polčas - handicap {a}:{b}", shape=EU_LINE,
                          period="half1", unit="goals"),
    ("Futbal", "487"): _r(HANDICAP, 3, f"{E_EH}; {E_HALF}", "2. polčas - handicap {a}:{b}", shape=EU_LINE,
                          period="half2", unit="goals"),
    ("Futbal", "44"): _c(E_COMBO, "1x2 a celkový počet gólov", Semantics(WINNER, 3),
                         Semantics(TOTALS, 2, unit="goals")),
    ("Futbal", "46"): _c(f"{E_COMBO}; {E_PART}", "1. polčas / zápas", Semantics(WINNER, 3, "half1"),
                         Semantics(WINNER, 3)),
    ("Futbal", "78"): _c(f"{E_COMBO}; {E_PART}", "1. polčas - výsledok a počet gólov",
                         Semantics(WINNER, 3, "half1"), Semantics(TOTALS, 2, "half1", unit="goals")),
    ("Futbal", "248"): _c(f"{E_COMBO}; {E_HALF}", "2. polčas - výsledok a počet gólov",
                          Semantics(WINNER, 3, "half2"), Semantics(TOTALS, 2, "half2", unit="goals")),
    ("Futbal", "484"): _c(E_COMBO, "1. polčas / zápas a celkový počet gólov", Semantics(WINNER, 3, "half1"),
                          Semantics(WINNER, 3), Semantics(TOTALS, 2, unit="goals")),
    ("Futbal", "485"): _c(E_COMBO, "1. polčas / zápas a počet gólov v 1. polčase", Semantics(WINNER, 3, "half1"),
                          Semantics(WINNER, 3), Semantics(TOTALS, 2, "half1", unit="goals")),
    # --- Futbal: R19 jednoznačná kanonická sémantika (settlement_tiers: unverified) ---
    ("Futbal", "20"): _r(DOUBLE_CHANCE, 3, E_PROBE, "dvojtip", _DC),
    ("Futbal", "66"): _r(DOUBLE_CHANCE, 3, E_PROBE, "1. polčas - dvojtip", _DC, period="half1"),
    ("Futbal", "82"): _r(DOUBLE_CHANCE, 3, E_PROBE, "2. polčas - dvojtip", _DC, period="half2"),
    ("Futbal", "21"): _r(DRAW_NO_BET, 2, E_PROBE, "stávka bez remízy", _12),
    ("Futbal", "67"): _r(DRAW_NO_BET, 2, E_PROBE, "1. polčas - stávka bez remízy", _12, period="half1"),
    ("Futbal", "83"): _r(DRAW_NO_BET, 2, E_PROBE, "2. polčas - stávka bez remízy", _12, period="half2"),
    ("Futbal", "36"): _r(BTTS, 2, E_PROBE, "obaja dajú gól", _YN),
    ("Futbal", "74"): _r(BTTS, 2, E_PROBE, "1. polčas - obaja dajú gól", _YN, period="half1"),
    ("Futbal", "94"): _r(BTTS, 2, E_PROBE, "2. polčas - obaja dajú gól", _YN, period="half2"),
    ("Futbal", "42"): _c(E_PROBE, "výsledok a obaja dajú gól", Semantics(WINNER, 3), Semantics(BTTS, 2)),
    ("Futbal", "43"): _c(E_PROBE, "počet gólov v zápase a obaja dajú gól",
                         Semantics(TOTALS, 2, unit="goals"), Semantics(BTTS, 2)),
    ("Futbal", "77"): _c(E_PROBE, "1. polčas - výsledok a obaja dajú gól",
                         Semantics(WINNER, 3, "half1"), Semantics(BTTS, 2, "half1")),
    ("Futbal", "247"): _c(E_PROBE, "2. polčas - výsledok a obaja dajú gól",
                          Semantics(WINNER, 3, "half2"), Semantics(BTTS, 2, "half2")),
    ("Futbal", "57"): _c(E_PROBE, "obaja dajú gól v 1. polčase / 2. polčase",
                         Semantics(BTTS, 2, "half1"), Semantics(BTTS, 2, "half2")),
    ("Futbal", "23"): _r(MARGIN, 1, E_PROBE, "víťazný rozdiel", shape=INTERVALS, unit="goals"),
    ("Futbal", "29"): _r(RANGE, 1, E_PROBE, "presný počet gólov", shape=INTERVALS, unit="goals"),
    ("Futbal", "30"): _r(RANGE, 1, E_PROBE, "{home} presný počet gólov", shape=INTERVALS, unit="goals", side="home"),
    ("Futbal", "31"): _r(RANGE, 1, E_PROBE, "{away} presný počet gólov", shape=INTERVALS, unit="goals", side="away"),
    ("Futbal", "32"): _r(RANGE, 1, E_PROBE, "rozpätie gólov", shape=INTERVALS, unit="goals"),
    ("Futbal", "72"): _r(RANGE, 1, E_PROBE, "1. polčas - presný počet gólov", shape=INTERVALS,
                         period="half1", unit="goals"),
    ("Futbal", "92"): _r(RANGE, 1, E_PROBE, "2. polčas - presný počet gólov", shape=INTERVALS,
                         period="half2", unit="goals"),
    ("Futbal", "33"): _r(ODD_EVEN, 2, E_PROBE, "nepár/pár (počet gólov)", _OE, unit="goals"),
    ("Futbal", "34"): _r(ODD_EVEN, 2, E_PROBE, "{home} nepár/pár (počet gólov)", _OE, unit="goals", side="home"),
    ("Futbal", "35"): _r(ODD_EVEN, 2, E_PROBE, "{away} nepár/pár (počet gólov)", _OE, unit="goals", side="away"),
    ("Futbal", "73"): _r(ODD_EVEN, 2, E_PROBE, "1. polčas - nepár/pár (počet gólov)", _OE, period="half1", unit="goals"),
    ("Futbal", "93"): _r(ODD_EVEN, 2, E_PROBE, "2. polčas - nepár/pár (počet gólov)", _OE, period="half2", unit="goals"),
    # --- Hokej: riadny čas 60 min + 1.-3. tretina (bez OT/SO 101/102!) ---
    ("Hokej", "19"): _r(WINNER, 3, f"{E_REG}; záznam: Zápas 1/0/2 (tri výsledky, lebo remíza po 60 min)", "zápas", _1X2),
    ("Hokej", "24"): _r(HANDICAP, 2, f"{E_HC} (hokej: góly, 60 min)", "handicap", shape=LINES, unit="goals"),
    ("Hokej", "25"): _r(TOTALS, 2, f"{E_REG}; góly v 60 min (variant „vrátane predĺženia“ je iný typ)",
                        "celkový počet gólov", shape=OVER_UNDER, unit="goals"),
    ("Hokej", "27"): _r(TOTALS, 2, E_HOKEJ_TEAM, "tím1 celkový počet gólov", shape=OVER_UNDER,
                        unit="goals", side="home"),
    ("Hokej", "28"): _r(TOTALS, 2, E_HOKEJ_TEAM, "tím2 celkový počet gólov", shape=OVER_UNDER,
                        unit="goals", side="away"),
    ("Hokej", "100"): _r(WINNER, 2, E_OT, "víťaz (vrátane predĺženia a nájazdov)", _12, scope=OVERTIME),
    ("Hokej", "20"): _r(DOUBLE_CHANCE, 3, E_PROBE, "dvojtip", _DC),
    ("Hokej", "21"): _r(DRAW_NO_BET, 2, E_PROBE, "stávka bez remízy", _12),
    ("Hokej", "36"): _r(BTTS, 2, E_PROBE, "obaja dajú gól", _YN),
    ("Hokej", "22"): _r(HANDICAP, 3, E_PROBE, "handicap {a}:{b}", shape=EU_LINE, unit="goals"),
    ("Hokej", "23"): _r(MARGIN, 1, E_PROBE, "víťazný rozdiel", shape=INTERVALS, unit="goals"),
    ("Hokej", "44"): _c(E_PROBE, "1x2 a celkový počet gólov", Semantics(WINNER, 3),
                        Semantics(TOTALS, 2, unit="goals")),
    ("Hokej", "105"): _r(WINNER, 3, E_PROBE, "{p}. tretina", _1X2, period="period{p}", periods=(1, 2, 3)),
    ("Hokej", "107"): _r(TOTALS, 2, E_PROBE, "1. tretina - počet gólov", shape=OVER_UNDER,
                         period="period1", unit="goals"),
    ("Hokej", "108"): _r(TOTALS, 2, E_PROBE, "2. tretina - počet gólov", shape=OVER_UNDER,
                         period="period2", unit="goals"),
    ("Hokej", "109"): _r(TOTALS, 2, E_PROBE, "3. tretina - počet gólov", shape=OVER_UNDER,
                         period="period3", unit="goals"),
    ("Hokej", "110"): _r(BTTS, 2, E_PROBE, "{p}. tretina - obaja dajú gól", _YN,
                         period="period{p}", periods=(1, 2, 3)),
    ("Hokej", "112"): _r(DRAW_NO_BET, 2, E_PROBE, "{p}. tretina - stávka bez remízy", _12,
                         period="period{p}", periods=(1, 2, 3)),
    ("Hokej", "113"): _r(HANDICAP, 2, E_PROBE, "1. tretina - handicap", shape=LINES, period="period1", unit="goals"),
    ("Hokej", "114"): _r(HANDICAP, 2, E_PROBE, "2. tretina - handicap", shape=LINES, period="period2", unit="goals"),
    ("Hokej", "115"): _r(HANDICAP, 2, E_PROBE, "3. tretina - handicap", shape=LINES, period="period3", unit="goals"),
    ("Hokej", "117"): _r(DOUBLE_CHANCE, 3, E_PROBE, "{p}. tretina - dvojtip", _DC,
                         period="period{p}", periods=(1, 2, 3)),
    ("Hokej", "430"): _r(TOTALS, 2, E_PROBE, "1. tretina - {home} počet gólov", shape=OVER_UNDER,
                         period="period1", unit="goals", side="home"),
    ("Hokej", "431"): _r(TOTALS, 2, E_PROBE, "1. tretina - {away} počet gólov", shape=OVER_UNDER,
                         period="period1", unit="goals", side="away"),
    ("Hokej", "438"): _r(TOTALS, 2, E_PROBE, "2. tretina - {home} počet gólov", shape=OVER_UNDER,
                         period="period2", unit="goals", side="home"),
    ("Hokej", "439"): _r(TOTALS, 2, E_PROBE, "2. tretina - {away} počet gólov", shape=OVER_UNDER,
                         period="period2", unit="goals", side="away"),
    ("Hokej", "441"): _r(TOTALS, 2, E_PROBE, "3. tretina - {home} počet gólov", shape=OVER_UNDER,
                         period="period3", unit="goals", side="home"),
    ("Hokej", "442"): _r(TOTALS, 2, E_PROBE, "3. tretina - {away} počet gólov", shape=OVER_UNDER,
                         period="period3", unit="goals", side="away"),
    ("Hokej", "33"): _r(ODD_EVEN, 2, E_PROBE, "nepár/pár (počet gólov)", _OE, unit="goals"),
    ("Hokej", "116"): _r(ODD_EVEN, 2, E_PROBE, "{p}. tretina - nepár/pár (počet gólov)", _OE,
                         period="period{p}", unit="goals", periods=(1, 2, 3)),
    # --- Basketbal: výslovné OT zápasu (13/182/183/184/185) + jednoznačný 1H a Q1-Q3 (BEZ 2H a Q4!) ---
    ("Basketbal", "19"): _r(WINNER, 3, f"{E_REG}; basketbal: remíza po predĺžení nie je možná, „Zápas“ je 40 min",
                            "zápas", _1X2),
    ("Basketbal", "13"): _r(WINNER, 2, E_OT, "víťaz (vrátane predĺženia)", _12, scope=OVERTIME),
    ("Basketbal", "182"): _r(HANDICAP, 2, f"{E_OT} (basketbal: body)", "handicap (vrátane predĺženia)",
                             shape=LINES, scope=OVERTIME, unit="points"),
    ("Basketbal", "183"): _r(TOTALS, 2, f"{E_OT}; {E_PROBE}", "počet bodov (vrátane predĺženia)",
                             shape=OVER_UNDER, scope=OVERTIME, unit="points"),
    ("Basketbal", "184"): _r(TOTALS, 2, f"{E_OT}; {E_PROBE}", "{home} počet bodov (vrátane predĺženia)",
                             shape=OVER_UNDER, scope=OVERTIME, unit="points", side="home"),
    ("Basketbal", "185"): _r(TOTALS, 2, f"{E_OT}; {E_PROBE}", "{away} počet bodov (vrátane predĺženia)",
                             shape=OVER_UNDER, scope=OVERTIME, unit="points", side="away"),
    ("Basketbal", "64"): _r(WINNER, 3, E_PROBE, "1. polčas", _1X2, period="half1"),
    ("Basketbal", "67"): _r(DRAW_NO_BET, 2, E_PROBE, "1. polčas - stávka bez remízy", _12, period="half1"),
    ("Basketbal", "68"): _r(HANDICAP, 2, E_PROBE, "1. polčas - handicap", shape=LINES, period="half1", unit="points"),
    ("Basketbal", "69"): _r(TOTALS, 2, E_PROBE, "1. polčas - počet bodov", shape=OVER_UNDER,
                            period="half1", unit="points"),
    ("Basketbal", "70"): _r(TOTALS, 2, E_PROBE, "1. polčas - tím1 počet bodov", shape=OVER_UNDER,
                            period="half1", unit="points", side="home"),
    ("Basketbal", "71"): _r(TOTALS, 2, E_PROBE, "1. polčas - tím2 počet bodov", shape=OVER_UNDER,
                            period="half1", unit="points", side="away"),
    ("Basketbal", "187"): _r(WINNER, 3, E_PROBE, "{p}. štvrtina", _1X2, period="quarter{p}", periods=(1, 2, 3)),
    ("Basketbal", "188"): _r(DRAW_NO_BET, 2, E_PROBE, "{p}. štvrtina - stávka bez remízy", _12,
                             period="quarter{p}", periods=(1, 2, 3)),
    ("Basketbal", "189"): _r(HANDICAP, 2, E_PROBE, "1. štvrtina - handicap", shape=LINES,
                             period="quarter1", unit="points"),
    ("Basketbal", "190"): _r(HANDICAP, 2, E_PROBE, "2. štvrtina - handicap", shape=LINES,
                             period="quarter2", unit="points"),
    ("Basketbal", "191"): _r(HANDICAP, 2, E_PROBE, "3. štvrtina - handicap", shape=LINES,
                             period="quarter3", unit="points"),
    ("Basketbal", "194"): _r(TOTALS, 2, E_PROBE, "{p}. štvrtina - {home} počet bodov", shape=OVER_UNDER,
                             period="quarter{p}", unit="points", side="home", periods=(1, 2, 3)),
    ("Basketbal", "195"): _r(TOTALS, 2, E_PROBE, "{p}. štvrtina - {away} počet bodov", shape=OVER_UNDER,
                             period="quarter{p}", unit="points", side="away", periods=(1, 2, 3)),
    ("Basketbal", "243"): _r(TOTALS, 2, E_PROBE, "1. štvrtina - počet bodov", shape=OVER_UNDER,
                             period="quarter1", unit="points"),
    ("Basketbal", "244"): _r(TOTALS, 2, E_PROBE, "2. štvrtina - počet bodov", shape=OVER_UNDER,
                             period="quarter2", unit="points"),
    ("Basketbal", "245"): _r(TOTALS, 2, E_PROBE, "3. štvrtina - počet bodov", shape=OVER_UNDER,
                             period="quarter3", unit="points"),
    ("Basketbal", "186"): _r(ODD_EVEN, 2, f"{E_OT}; {E_PROBE}", "nepár/pár - počet bodov (vrátane predĺženia)", _OE,
                             scope=OVERTIME, unit="points"),
    ("Basketbal", "73"): _r(ODD_EVEN, 2, E_PROBE, "1. polčas - nepár/pár (počet bodov)", _OE,
                            period="half1", unit="points"),
    ("Basketbal", "193"): _r(ODD_EVEN, 2, E_PROBE, "{p}. štvrtina - nepár/pár (počet bodov)", _OE,
                             period="quarter{p}", unit="points", periods=(1, 2, 3)),
    # --- Hádzaná ---
    ("Hádzaná", "19"): _r(WINNER, 3, f"{E_REG}; hádzaná: riadny čas", "zápas", _1X2),
    ("Hádzaná", "24"): _r(HANDICAP, 2, f"{E_HC} (hádzaná: góly)", "handicap", shape=LINES, unit="goals"),
    ("Hádzaná", "25"): _r(TOTALS, 2, f"{E_REG}; hádzaná: góly", "celkový počet gólov", shape=OVER_UNDER,
                          unit="goals"),
    # --- Tenis (scope=na) ---
    ("Tenis", "2"): _r(WINNER, 2, f"{E_2WAY}; víťaz zápasu po predpísaných setoch", "víťaz zápasu", _12,
                       scope=NOT_APPLICABLE),
    ("Tenis", "3"): _r(HANDICAP, 2, E_PROBE, "gemy - handicap", shape=LINES, scope=NOT_APPLICABLE, unit="games"),
    ("Tenis", "4"): _r(TOTALS, 2, E_PROBE, "celkový počet gemov", shape=OVER_UNDER, scope=NOT_APPLICABLE, unit="games"),
    ("Tenis", "6"): _r(WINNER, 2, E_PROBE, "{p}. set - víťaz", _12, period="set{p}",
                       scope=NOT_APPLICABLE, periods=(1, 2, 3, 4, 5)),
    ("Tenis", "7"): _r(TOTALS, 2, E_PROBE, "1. set - počet gemov", shape=OVER_UNDER,
                       period="set1", scope=NOT_APPLICABLE, unit="games"),
    ("Tenis", "9"): _r(HANDICAP, 2, E_PROBE, "sety - handicap", shape=LINES, scope=NOT_APPLICABLE, unit="sets"),
    ("Tenis", "170"): _r(TOTALS, 2, E_PROBE, "{home} počet gemov", shape=OVER_UNDER,
                         scope=NOT_APPLICABLE, unit="games", side="home"),
    ("Tenis", "171"): _r(TOTALS, 2, E_PROBE, "{away} počet gemov", shape=OVER_UNDER,
                         scope=NOT_APPLICABLE, unit="games", side="away"),
    ("Tenis", "175"): _r(HANDICAP, 2, E_PROBE, "1. set - gemy handicap", shape=LINES,
                         period="set1", scope=NOT_APPLICABLE, unit="games"),
    ("Tenis", "350"): _r(TOTALS, 2, E_PROBE, "počet setov", shape=OVER_UNDER, scope=NOT_APPLICABLE, unit="sets"),
    ("Tenis", "174"): _r(ODD_EVEN, 2, E_PROBE, "gemy - nepár/pár", _OE, scope=NOT_APPLICABLE, unit="games"),
    # --- Volejbal & Stolný tenis ---
    ("Volejbal", "2"): _r(WINNER, 2, f"{E_2WAY}; víťaz zápasu po setoch", "víťaz zápasu", _12, scope=NOT_APPLICABLE),
    ("Stolný tenis", "2"): _r(WINNER, 2, f"{E_2WAY}; víťaz zápasu po setoch", "víťaz zápasu", _12, scope=NOT_APPLICABLE),
}
# Športovo špecifické zámerné vylúčenia (prednosť pred KNOWN_UNMAPPED): napr. basketbal 2. polčas / 4. štvrtina.
SPORT_UNMAPPED: dict[tuple[str, str], str] = {
    ("Basketbal", "81"): _BB_Q4_NOTE,
    ("Basketbal", "83"): _BB_Q4_NOTE,
    ("Basketbal", "85"): _BB_Q4_NOTE,
    ("Basketbal", "89"): _BB_Q4_NOTE,
    ("Basketbal", "93"): _BB_Q4_NOTE,
    ("Basketbal", "192"): _BB_Q4_NOTE,
    ("Basketbal", "246"): _BB_Q4_NOTE,
}
# Typy, ktoré poznáme, ale zámerne neklasifikujeme (globálne alebo pre iný šport) – dôvod ide do Review Queue.
KNOWN_UNMAPPED: dict[str, str] = {
    "45": "presný výsledok – scanner neporovnáva",
    "2629": "Safebet 2+ (herný plán čl. 15.6/15.8): rieši sa aj predčasne, nie je porovnateľný",
    "478": "bez stávky na tím (Remíza/Tím X): vyhodnotenie nedefinované",
    "479": "bez stávky na tím (Remíza/Tím X): vyhodnotenie nedefinované",
    "443": "karty (ŽK=1, ŽK/ČK=2, ČK=2 podle HP čl. 14.17): scanner karty neporovnáva",
    "445": "karty (ŽK=1, ŽK/ČK=2, ČK=2 podle HP čl. 14.17): scanner karty neporovnáva",
    "2465": "karty - handicap (HP čl. 14.17): scanner karty neporovnáva",
    "209": "rohy: neoverené bez sondy (chýba vzorka natívnych výberov)",
    "212": "rohy: neoverené bez sondy (chýba vzorka natívnych výberov)",
    "211": "rohy - handicap: neoverené bez sondy (chýba vzorka natívnych výberov)",
    "53": "kombinácia s dvojtipom – scanner dvojtip v súčine výsledkov neporovnáva",
    "54": "kombinácia s dvojtipom – scanner dvojtip v súčine výsledkov neporovnáva",
    "246": "kombinácia s dvojtipom – scanner dvojtip v súčine výsledkov neporovnáva",
    "249": "kombinácia s dvojtipom – scanner dvojtip v súčine výsledkov neporovnáva",
    "482": "kombinácia s dvojtipom – scanner dvojtip v súčine výsledkov neporovnáva",
    "483": "kombinácia s dvojtipom – scanner dvojtip v súčine výsledkov neporovnáva",
    "101": "handicap vrátane predĺženia a nájazdov: či sa nájazdový gól počíta do náskoku HP nedoložuje",
    "102": "počet gólov vrátane predĺženia a nájazdov: či sa nájazdový gól počíta do počtu HP nedoložuje",
    "103": "nepár/pár vrátane predĺženia a nájazdov: či sa nájazdový gól počíta do párnosti HP nedoložuje",
    "55": "multigóly: pásma sa prekrývajú (1-2, 1-3, 2-3…) – nie sú rozkladom jedného počtu, scanner neporovnáva",
    "192": _BB_Q4_NOTE,
    "196": "body - handicap (volejbal/stolný tenis): neoverené bez sondy",
    "197": "celkový počet bodov (volejbal/stolný tenis): neoverené bez sondy",
    "265": "handicap bodov v sete (volejbal): neoverené bez sondy",
    "266": "počet bodov v sete (volejbal): neoverené bez sondy",
    "277": "víťaz setu (stolný tenis): neoverené bez sondy",
    "279": "handicap bodov v sete (stolný tenis): neoverené bez sondy",
    "280": "počet bodov v sete (stolný tenis): neoverené bez sondy",
    "427": "počet bodov štvrtiny: neoverený variant",
    "2370": "výsledok a počet bodov štvrtiny: neoverené bez sondy",
    "2372": "výsledok a počet bodov polčasu basketbalu: neoverené bez sondy",
}
UNVERIFIED = "typ trhu nie je overený"


def _norm(text: Any) -> str:
    return " ".join(str(text or "").split()).casefold()


def type_of(game: Mapping[str, Any]) -> str:
    """Natívny typ trhu: „19d480270854“ -> „19“, „25“ -> „25“ (viacriadkový typ bez variantu)."""
    return str(game.get("ID") or "").split("d", 1)[0]


def _clean_id(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    if isinstance(value, int) and abs(value) >= 10**30:
        return None
    s = str(value).strip()
    return s or None


def classify(sport: str, type_id: str, name: str, odds: list[Mapping[str, Any]],
             home: str | None = None, away: str | None = None
             ) -> tuple[Semantics | None, dict[str, str], str | None]:
    """-> (význam, TipID -> rola, dôvod chýbajúceho významu). Pri každej pochybnosti vráť dôvod."""
    rule = RULES.get((sport, type_id))
    if rule is None:
        return None, {}, SPORT_UNMAPPED.get((sport, type_id), KNOWN_UNMAPPED.get(type_id, UNVERIFIED))
    want, fill = rule.name, {}
    norm_name = _norm(name)
    if "{" in want:
        if "{home}" in want or "{away}" in want:
            teams = _norm(home), _norm(away)
            if not all(teams) or teams[0] == teams[1]:
                return None, {}, "tímy zápasu sa nedajú rozlíšiť"
            fill["home"], fill["away"] = teams
        if "{p}" in want:                     # obdobie podľa názvu („1.–3. tretina“, „1.–3. štvrtina“, „1.–5. set“)
            hit = _PERIOD_NUM_RE.match(norm_name)
            if hit is None or len(hit.group(1)) > 2:
                return None, {}, "názov typu trhu nesedí s pravidlom"
            pnum = int(hit.group(1))
            if rule.periods is not None and pnum not in rule.periods:
                if sport == "Basketbal" and pnum == 4:
                    return None, {}, _BB_Q4_NOTE
                return None, {}, "názov typu trhu nesedí s pravidlom"
            fill["p"] = hit.group(1)
        if "{a}" in want:                     # európsky handicap: čiara je v názve typu („Handicap 0:2“)
            hit = _EH_RE.search(norm_name)
            if hit is None or len(hit.group(1)) > 9 or len(hit.group(2)) > 9:
                return None, {}, "názov typu trhu nesedí s pravidlom"
            fill["a"], fill["b"] = hit.group(1), hit.group(2)
        want = want.format(**fill)
    sem = rule.semantics
    if "{" in sem.period:
        if "p" not in fill:
            return None, {}, "názov typu trhu nesedí s pravidlom"
        sem = replace(sem, period=sem.period.format(p=fill["p"]))
    if norm_name != want:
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
    if rule.shape == INTERVALS:
        # prematch_ext_3925289: pri tímových počtoch je doložený len tento úplný rozklad.
        if sem.side and set(names) != {"0", "1", "2", "3+"}:
            return None, {}, "neočakávaná sada výsledkov"
        roles: dict[str, str] = {}
        bounds: list[tuple[int | float, int | float]] = []
        for tip, text in zip(ids, names):
            parsed = _interval_of(text, sem.family)
            if parsed is None:
                if text not in _RESIDUAL:
                    return None, {}, "neočakávané výsledky"
                continue
            role, lo, hi = parsed
            if role in roles.values():
                return None, {}, "duplicitné výsledky"
            roles[tip] = role
            bounds.append((lo, hi))
        if not roles:
            return None, {}, "neočakávané výsledky"
        if sem.family == RANGE:
            bounds.sort()
            for (_, prev_hi), (next_lo, _) in zip(bounds, bounds[1:]):
                if not (prev_hi < next_lo):
                    return None, {}, "neočakávané výsledky"
        return sem, roles, None
    if rule.shape == EU_LINE:             # „Tím 1/Remíza/Tím 2“; čiara domácich = a − b
        if set(names) != set(_W3):
            return None, {}, "neočakávaná sada výsledkov"
        line = float(int(fill["a"]) - int(fill["b"]))
        return replace(sem, line=line + 0.0), {i: _W3[n] for i, n in zip(ids, names)}, None
    if rule.shape == COMBO_SHAPE:         # „Tím 1 / Tím 2 a pod (1.5)“: jeden token na časť, v poradí častí
        parts, out, lines = sem.parts, {}, set()
        for tip, text in zip(ids, names):
            tokens = _COMBO_SPLIT.split(text)
            if len(tokens) != len(parts):
                return None, {}, "neočakávané výsledky"
            role = []
            for token, part in zip(tokens, parts):
                if part.family == TOTALS:
                    hit_ou = _OU_RE.match(token)
                    if hit_ou is None:
                        return None, {}, "neočakávané výsledky"
                    val = float(hit_ou.group(2))
                    if not math.isfinite(val) or val < 0:
                        return None, {}, "rôzne čiary alebo nie polová čiara"
                    role.append(_SIDE[hit_ou.group(1)])
                    lines.add(val)
                elif part.family == BTTS:
                    if token not in _YN:
                        return None, {}, "neočakávané výsledky"
                    role.append(_YN[token])
                elif token not in _W3:
                    return None, {}, "neočakávané výsledky"
                else:
                    role.append(_W3[token])
            if "+".join(role) in out.values():
                return None, {}, "duplicitné výsledky"
            out[tip] = "+".join(role)
        if not out:
            return None, {}, "neočakávané výsledky"
        if any(p.family == TOTALS for p in parts):
            if len(lines) != 1:
                return None, {}, "rôzne čiary alebo nie polová čiara"
            line = next(iter(lines))
            if not math.isfinite(line) or line < 0 or (2 * line) % 2 != 1:
                return None, {}, "rôzne čiary alebo nie polová čiara"
            parts = tuple(replace(p, line=line) if p.family == TOTALS else p for p in parts)
        return replace(sem, parts=parts), out, None
    pattern = _OU_RE if rule.shape == OVER_UNDER else _HC_RE
    roles = {}
    lines_map: dict[str, float] = {}
    for tip, text in zip(ids, names):
        hit = pattern.match(text)
        if hit is None or _SIDE[hit.group(1)] in lines_map:
            return None, {}, "neočakávané výsledky"
        val = float(hit.group(2))
        if not math.isfinite(val):
            return None, {}, "neočakávané výsledky"
        roles[tip] = _SIDE[hit.group(1)]
        lines_map[roles[tip]] = val
    if rule.shape == OVER_UNDER:
        if set(lines_map) != {"over", "under"} or lines_map["over"] != lines_map["under"] or lines_map["over"] < 0:
            return None, {}, "chýba strana alebo rôzne čiary"
        return replace(sem, line=lines_map["over"]), roles, None
    if set(lines_map) != {"home", "away"} or lines_map["home"] != -lines_map["away"]:
        return None, {}, "handicap strán nie je zrkadlový"
    return replace(sem, line=lines_map["home"] + 0.0), roles, None      # + 0.0: -0.0 -> 0.0


def _status(*states: Any) -> str:
    """Najhorší zo stavov OfferItemState; nezadaný stav (PRE-MATCH ho neposiela) = None = open.
    Closed víťazí nad Suspension; neznámy stav > 4 sa správa ako pozastavený."""
    out = OPEN
    for s in states:
        s = 0 if s is None else s
        if s == _CLOSED_STATE:
            return CLOSED
        if s not in _OPEN_STATES:
            out = SUSPENDED
    return out


def selection(raw: Mapping[str, Any], role: str | None, evidence_at: float | None = None) -> Selection:
    """Kurz mimo ponuky (Rate 0/1, v LIVE aj State 3) = price None, originál v extra."""
    rate, state = raw.get("Rate"), raw.get("State")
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
    extra = {k: v for k, v in (("state", None if state is None or state in _OPEN_STATES else state),
                               ("rate", None if ok else rate)) if v is not None}
    native = _clean_id(raw.get("TipID"))
    sid = native or str(raw.get("TipID"))
    status = _status(state)
    if evidence_at is not None and ok and status == OPEN and native is not None:
        # Dôkaz publikácie: presný natívny OPEN výber s cenou z tohto capture (čas prijatia, nie mapovania).
        extra["confirmed_at"] = evidence_at
    return Selection(sid, str(raw.get("Name") or ""), price, status, role, extra)


def market(sport: str, group: Mapping[str, Any], game: Mapping[str, Any], detail: Mapping[str, Any],
           transport: str, observed_at: float = 0.0, *, home: str | None = None, away: str | None = None,
           evidence_at: float | None = None) -> Market:
    type_id, name = type_of(game), str(game.get("Name") or detail.get("Name") or "")
    raw_odds = detail.get("OddsList")
    odds = [o for o in raw_odds if isinstance(o, Mapping)] if isinstance(raw_odds, (list, tuple)) else []
    sem, roles, note = classify(sport, type_id, name, odds, home=home, away=away)
    pairs = [("game", game.get("ID")), ("group", group.get("Name")), ("line_number", detail.get("LineNumber")),
             ("suspended", detail.get("Suspended"))]
    pairs += [(k + "_state", v) for k, v in (("game", game.get("State")), ("detail", detail.get("State")))
              if v not in (None, 2)]
    extra = {k: v for k, v in pairs if v}
    status = _status(game.get("State"), detail.get("State"), 3 if detail.get("Suspended") else 0)
    seen_sids: set[str] = set()
    sels: list[Selection] = []
    for o in odds:
        sid = _clean_id(o.get("TipID"))
        if sid is None or sid in seen_sids:
            continue
        seen_sids.add(sid)
        sels.append(selection(o, roles.get(sid) if sem else None, evidence_at))
    mid = _clean_id(detail.get("ID")) or str(detail.get("ID"))
    return Market(mid, name, tuple(sels),
                  type_id=type_id, status=status, semantics=sem, note=note, transport=transport, extra=extra,
                  observed_at=observed_at)


def _markets(sport: str, event: Mapping[str, Any], transport: str, observed_at: float = 0.0, *,
             home: str | None = None, away: str | None = None,
             evidence_at: float | None = None) -> tuple[Market, ...]:
    """Všetky detaily zápasu; opakované detaily (rovnaké ID v Skupine NOVÉ) sa berie prvý výskyt."""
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
                out.append(market(sport, group, game, detail, transport, observed_at, home=home, away=away,
                                  evidence_at=evidence_at))
    return tuple(out)


def _teams(name: str) -> tuple[str | None, str | None]:
    """„Domáci - Hostia“; dlhodobé stávky (bez „ - “) a pseudo riadky (prázdne meno) nemajú tímy."""
    parts = name.split(" - ")
    if len(parts) != 2 or not all(p.strip() for p in parts):
        return None, None
    return parts[0].strip(), parts[1].strip()


def _start(raw: Any) -> float | None:
    """PRE-MATCH `Date` je protobuf {Value: ms}; LIVE má ISO reťazec s offsetom."""
    if isinstance(raw, Mapping):
        value = raw.get("Value")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        try:
            sec = value / 1000
        except OverflowError:
            return None
        return sec if math.isfinite(sec) else None
    if not isinstance(raw, str) or not raw:
        return None
    try:
        ts = datetime.fromisoformat(raw).timestamp()
    except (ValueError, OverflowError, OSError):
        return None
    return ts if math.isfinite(ts) else None


def _ref(namespace: str, value: object) -> dict[str, str]:
    if type(value) is int and 0 < value < 10**18:
        value = str(value)
    return {namespace: value} if isinstance(value, str) and value.isascii() and value.isdecimal() else {}


def prematch(sport: str, path: tuple[Mapping[str, Any], ...], event: Mapping[str, Any], *, confirmed_at: float,
             max_age: float, complete: bool = True, observed_at: float | None = None) -> Fixture:
    """Zápas z protobuf stromu (zoznam alebo plný detail, dekóder volá adaptér). `path` = kategórie
    [šport, krajina, súťaž …] z `walk()`; `sport` = ľudské meno športu z katalógu/sport root (nie ID).
    Úplnosť vypočíta z `DetailCount`: ak ho stávkovka deklaruje a počet detailov nesedí, complete=False.
    PRE-MATCH URL pattern nie je v HAR doložený – nevyhovuje zavádzať guess, url=None."""
    if not isinstance(event, Mapping):
        raise ContractError("Synottip event musí byť objekt")
    fid = _clean_id(event.get("Id"))
    if fid is None:
        raise ContractError("Synottip event bez platného Id")
    name = str(event.get("Name") or "")
    home, away = _teams(name)
    stamp = confirmed_at if observed_at is None else observed_at     # čas prijatia obsahu (nie vymyslená čerstvosť)
    # Dôkaz publikácie viaže výber na capture, ktorý ho potvrdil – zhodný s confirmed_at trhu aj zápasu.
    markets = _markets(sport, event, "rest:event", stamp, home=home, away=away, evidence_at=confirmed_at)
    league = [b for b in (path[1:] if isinstance(path, (list, tuple)) else ()) if isinstance(b, Mapping)]
    raw_declared = event.get("DetailCount")
    declared = raw_declared if type(raw_declared) is int and raw_declared >= 0 else None
    # syntetický riadok bez trhov (pseudo „Zápasy“): DetailCount chýba -> úplnosť ponechaj volajúcemu.
    # (LIVE zrkadlí ten istý vzorec: deklarované 0 pri doručených 0 trhoch nie je dôkaz ponuky.)
    complete = complete and (raw_declared is None or (declared is not None and declared > 0 and declared == len(markets)))
    extra = {k: v for k, v in (("category_id", event.get("CategoryId")), ("is_live", event.get("IsLive")),
                               ("statistics_id", event.get("StatisticsExternalId"))) if v}
    comp_id = _clean_id(league[-1].get("Id")) if league else None
    return Fixture(
        id=fid, name=name, sport_raw=str(sport), confirmed_at=confirmed_at, max_age=max_age,
        markets=markets, sport=SPORTS.get(sport),
        competition=" / ".join(str(b.get("Name")) for b in league if b.get("Name")),
        competition_id=comp_id,
        home=home, away=away, start=_start(event.get("Date")), live=False, complete=complete,
        declared_markets=declared, status=OPEN, url=None, extra=extra,
        refs=_ref("synottip-statistics", event.get("StatisticsExternalId")), observed_at=stamp)


def live(sport: str, path: tuple[Mapping[str, Any], ...], event: Mapping[str, Any], *, confirmed_at: float,
         max_age: float, complete: bool, transport: str = "rest:live") -> Fixture:
    """LIVE index alebo SignalR snímka; transport dodáva volajúci, nie obsah správy."""
    if not isinstance(event, Mapping):
        raise ContractError("Synottip LIVE event musí byť objekt")
    fid = _clean_id(event.get("ID"))
    if fid is None:
        raise ContractError("Synottip LIVE event bez platného ID")
    name = str(event.get("Name") or "")
    home, away = _teams(name)
    scanner_sport = SPORTS.get(sport)
    markets = _markets(sport, event, transport, home=home, away=away)
    raw_declared = event.get("DetailsCount")
    declared = raw_declared if type(raw_declared) is int and raw_declared >= 0 else None
    # 0 deklarovaných aj 0 doručených trhov v LIVE indexe = medzera dát (HAR: prázdne GameGroups
    # znamenalo zmiznutý zoznam trhov bežiaceho zápasu, nie zápas bez ponuky) -> nie je úplný.
    complete = complete and declared is not None and declared > 0 and declared == len(markets)
    raw_results = event.get("Results")
    main = next((r for r in (raw_results if isinstance(raw_results, (list, tuple)) else ())
                 if isinstance(r, dict) and r.get("MainResult")), {})
    score = main.get("Score")
    score = score.replace(":", "-", 1) if scanner_sport in SCORE_SPORTS and isinstance(score, str) and ":" in score \
        else (score if isinstance(score, str) else None)
    extra = {k: v for k, v in (("state", event.get("State")), ("state_name", event.get("StateName")),
                               ("score", main.get("Score")), ("external_id", event.get("ExternalID")),
                               ("sport_ext_id", event.get("SportExtId")), ("region_ext_id", event.get("RegionExtId")),
                               ("tournament_ext_id", event.get("TournamentExtId")),
                               ("cat_ids", event.get("CatIds")), ("discipline_id", event.get("DisciplineID")))
              if v is not None and v != []}
    nodes = [b for b in (path if isinstance(path, (list, tuple)) else ()) if isinstance(b, Mapping)]
    return Fixture(
        id=fid, name=name, sport_raw=str(sport), confirmed_at=confirmed_at, max_age=max_age,
        markets=markets, sport=scanner_sport, competition=" / ".join(str(b.get("Name")) for b in nodes
                                                                    if b.get("Name")) or str(event.get("CategoryPath") or ""), home=home,
        away=away, start=_start(event.get("Date")), live=True, status=_status(event.get("State")),
        complete=complete, declared_markets=declared, url=URL_LIVE.format(fid), score=score,
        clock=str(event.get("StateName") or "") or None, extra=extra,
        refs=_ref("synottip-live-external", event.get("ExternalID")))


_SEGMENT_RE = re.compile(r"^(\d+)\.\s*(tretina|polčas|štvrtina|set|mapa)")    # natívny prefix obdobia v názve typu


def market_review_evidence(fixtures: Iterable[Fixture], *, limit: int = 40) -> list[dict]:
    """Zoskupená natívna evidencia neklasifikovaných trhov pre zdieľanú Review Queue (C10).

    Len trhy s `semantics=None` – review potrebuje natívny kontext (meno typu, labely, ceny,
    TipID, ID zápasov), nie rozhodnutie. Združuje podľa (šport, natívny typ, dôvod), nie podľa
    zápasu: jedna skupina na typ, ohraničené vzorky. `period_hint` je len natívny prefix názvu
    typu (nie klasifikácia)."""
    groups: dict[tuple[str, str | None, str, str], dict] = {}
    for fx in fixtures:
        for m in fx.markets:
            if m.semantics is not None:
                continue
            reason = m.note or UNVERIFIED
            key = (fx.sport_raw, fx.sport, m.type_id or "", reason)
            g = groups.get(key)
            if g is None:
                seg = _SEGMENT_RE.match(_norm(m.name))
                g = {
                    "category": "market_classification",
                    "bookmaker": "Synottip",
                    "sport_raw": fx.sport_raw,
                    "sport": fx.sport,
                    "type_id": m.type_id,
                    "period_hint": seg.group(2) if seg else None,
                    "reason": reason,
                    "count": 0,
                    "examples": [],
                    "sample_names": [],
                    "sample_selections": [],
                    "sample_odds": [],
                    "_fixtures": set(),
                }
                groups[key] = g
            g["count"] += 1
            g["_fixtures"].add(fx.id)
            if m.name and m.name not in g["sample_names"] and len(g["sample_names"]) < 3:
                g["sample_names"].append(m.name)
            if not g["sample_selections"] and m.selections:
                g["sample_selections"] = [f"{s.id}:{s.name}" for s in m.selections[:6]]
                g["sample_odds"] = [s.price for s in m.selections[:6] if s.price is not None]
            if len(g["examples"]) < 3 and not any(e.get("fixture_id") == fx.id for e in g["examples"]):
                g["examples"].append({"fixture_id": fx.id, "event": fx.name, "competition": fx.competition,
                                      "market_id": m.id, "market": m.name})
    ranked = sorted(groups.values(), key=lambda x: (-x["count"], str(x["sport_raw"]), str(x["type_id"])))[:limit]
    out = []
    for g in ranked:
        row = {k: v for k, v in g.items() if k != "_fixtures"}
        row["fixture_count"] = len(g["_fixtures"])
        row["occurrences"] = row["count"]
        out.append(row)
    return out
