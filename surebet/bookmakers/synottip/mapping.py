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

from ...ingestion.contract import (CLOSED, COMBO, HANDICAP, OPEN, OVERTIME, REGULATION, SUSPENDED, TOTALS, WINNER,
                                   ContractError, Fixture, Market, Selection, Semantics, valid_price)

# Ľudské meno športu z katalógu (GetWebStandardCategories aj LIVE index menujú rovnako) -> šport scannera.
# „E-športy“ = skutočné e-športové zápasy (30. 11. 2026: Counter-Strike, Overwatch; Fortuna aj Niké dávajú CS pod
# `esports`), bez Semantics. Simulované e-varianty (eBasketbal, eFutbal …) a športy, pre ktoré scanner nemá kľúč
# (ingestion.semantics.SPORTS), sa stále zbierajú, len bez športu scannera.
SPORTS: dict[str, str] = {"Futbal": "soccer", "Hokej": "icehockey", "Tenis": "tennis", "Basketbal": "basketball",
                          "Volejbal": "volleyball", "Stolný tenis": "tabletennis", "Hádzaná": "handball",
                          "E-športy": "esports"}
SCORE_SPORTS = {"soccer"}       # skóre „1:2“ -> „1-2“ len tam, kde sa porovnáva s inými zdrojmi (matcher)
URL_LIVE = "https://sport.synottip.sk/live/live-zapas/{}"   # jediná URL doložená NAVIGÁCIOU v HAR zázname
NAMES, OVER_UNDER, LINES, EU_LINE, COMBO_SHAPE = "names", "over_under", "handicap", "eu_line", "combo"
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
          f"64/69) a ponúkaná sada výsledkov = presne dosiahnuteľné kombinácie (484 pri čiare 1.5 = 14, 485 pri " \
          f"0.5 = 12, 484 pri 2.5 = 16) – čiary sú polové, žiadna časť sa nevracia"

_1X2 = {"1": "home", "0": "draw", "2": "away"}        # synottip label remízy je „0“ (Tipos mal „x“)
_12 = {"1": "home", "2": "away"}
_W3 = {"tím 1": "home", "remíza": "draw", "tím 2": "away"}   # slovné strany: EH aj tokeny kombinácií
_OU_RE = re.compile(r"^(pod|nad) \(([+-]?\d+(?:\.\d+)?)\)$")      # „Pod (2.5)“ / „Nad (2.5)“
_HC_RE = re.compile(r"^tím ([12]) \(([+-]?\d+(?:\.\d+)?)\)$")    # „Tím 1 (-1.5)“ / „Tím 2 (+1.5)“
_EH_RE = re.compile(r"(\d+):(\d+)$")                             # „Handicap 0:1“ / „1. polčas - Handicap 1:0“
_COMBO_SPLIT = re.compile(r"\s*/\s*| a ")                         # „Tím 1 / Tím 2 a pod (1.5)“: token na časť
_SIDE = {"pod": "under", "nad": "over", "1": "home", "2": "away"}


@dataclass(frozen=True)
class Rule:
    semantics: Semantics             # bez čiary; pri totals/handicape ju doplní classify() z výsledkov
    name: str                        # presný názov typu (casefold); „{…}“ = meno tímu zo zápasu
    evidence: str                    # KDE je ohlásený význam (herný plán, pole v dátach, záznam)
    roles: Mapping[str, str] | None = None   # NAMES: názov výsledku (casefold) -> rola
    shape: str = NAMES


def _r(family: str, way: int, evidence: str, name: str, roles: Mapping[str, str] | None = None, shape: str = NAMES,
       period: str = "match", scope: str = REGULATION, unit: str | None = None, side: str | None = None) -> Rule:
    return Rule(Semantics(family, way, period, scope, unit, side=side), name, evidence, roles, shape)


def _c(evidence: str, name: str, *parts: Semantics) -> Rule:
    """Kombinovaný trh: časti v kanonickom poradí (úsek pred zápasom); čiaru počtu doplní classify()."""
    return Rule(Semantics(COMBO, math.prod(p.way for p in parts), parts=parts), name, evidence, None, COMBO_SHAPE)


# (meno športu, natívny typ) -> pravidlo. Len kombináce s doloženým vyhodnotením v HP 2026 a presnou
# názvovou sadou výsledkov v záznamoch; všetko ostatné ostáva bez významu s dôvodom (KNOWN_UNMAPPED/UNVERIFIED).
RULES: dict[tuple[str, str], Rule] = {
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
    ("Futbal", "484"): _c(E_COMBO, "1. polčas / zápas a celkový počet gólov", Semantics(WINNER, 3, "half1"),
                          Semantics(WINNER, 3), Semantics(TOTALS, 2, unit="goals")),
    ("Futbal", "485"): _c(E_COMBO, "1. polčas / zápas a počet gólov v 1. polčase", Semantics(WINNER, 3, "half1"),
                          Semantics(WINNER, 3), Semantics(TOTALS, 2, "half1", unit="goals")),
    ("Hokej", "19"): _r(WINNER, 3, f"{E_REG}; záznam: Zápas 1/0/2 (tri výsledky, lebo remíza po 60 min)", "zápas", _1X2),
    ("Hokej", "24"): _r(HANDICAP, 2, f"{E_HC} (hokej: góly, 60 min)", "handicap", shape=LINES, unit="goals"),
    ("Hokej", "25"): _r(TOTALS, 2, f"{E_REG}; góly v 60 min (variant „vrátane predĺženia“ je iný typ)",
                        "celkový počet gólov", shape=OVER_UNDER, unit="goals"),
    ("Hokej", "100"): _r(WINNER, 2, E_OT, "víťaz (vrátane predĺženia a nájazdov)", _12, scope=OVERTIME),
    ("Basketbal", "19"): _r(WINNER, 3, f"{E_REG}; basketbal: remíza po predĺžení nie je možná, „Zápas“ je 40 min",
                            "zápas", _1X2),
    ("Basketbal", "13"): _r(WINNER, 2, E_OT, "víťaz (vrátane predĺženia)", _12, scope=OVERTIME),
    ("Basketbal", "182"): _r(HANDICAP, 2, f"{E_OT} (basketbal: body)", "handicap (vrátane predĺženia)",
                             shape=LINES, scope=OVERTIME, unit="points"),
    ("Hádzaná", "19"): _r(WINNER, 3, f"{E_REG}; hádzaná: riadny čas", "zápas", _1X2),
    ("Hádzaná", "24"): _r(HANDICAP, 2, f"{E_HC} (hádzaná: góly)", "handicap", shape=LINES, unit="goals"),
    ("Hádzaná", "25"): _r(TOTALS, 2, f"{E_REG}; hádzaná: góly", "celkový počet gólov", shape=OVER_UNDER,
                          unit="goals"),
    ("Tenis", "2"): _r(WINNER, 2, f"{E_2WAY}; víťaz zápasu po predpísaných setoch", "víťaz zápasu", _12,
                       scope="na"),
    ("Volejbal", "2"): _r(WINNER, 2, f"{E_2WAY}; víťaz zápasu po setoch", "víťaz zápasu", _12, scope="na"),
    ("Stolný tenis", "2"): _r(WINNER, 2, f"{E_2WAY}; víťaz zápasu po setoch", "víťaz zápasu", _12, scope="na"),
}
# Typy, ktoré poznáme, ale zámerne neklasifikujeme – dôvod sa objaví v prehľade pokrytia a v Review Queue.
# Wave 2B zásada: sémantika len z písomného pravidla vyhodnotenia v HP SYNOTtip 2026. Zhoda cien/názvov
# s inou stávkovkou ani cenová konzistencia voči inému trhu nie sú dôkaz vyhodnotenia.
KNOWN_UNMAPPED: dict[str, str] = {
    "20": "dvojtip (10/12/02): herný plán SYNOTtip vyhodnotenie nedefinuje",
    "21": "stávka bez remízy (1/2): herný plán menuje (čl. 8 písm. I.d), vyhodnotenie nedefinuje",
    "36": "obaja dajú gól (Áno/Nie): herný plán vyhodnotenie nedefinuje",
    "45": "presný výsledok – scanner neporovnáva",
    "2629": "Safebet 2+ (herný plán čl. 15.6/15.8): rieši sa aj predčasne, nie je porovnateľný",
    "478": "bez stávky na tím (Remíza/Tím X): vyhodnotenie nedefinované",
    "479": "bez stávky na tím (Remíza/Tím X): vyhodnotenie nedefinované",
    "443": "karty (ŽK=1, ŽK/ČK=2, ČK=2 podle HP čl. 14.17): scanner karty neporovnáva",
    "445": "karty (ŽK=1, ŽK/ČK=2, ČK=2 podle HP čl. 14.17): scanner karty neporovnáva",
    "2465": "karty - handicap (HP čl. 14.17): scanner karty neporovnáva",
    "209": "rohy: scanner neporovnáva",
    "212": "rohy: scanner neporovnáva",
    "211": "rohy - handicap: scanner neporovnáva",
    "53": "kombinácia s dvojtipom – scanner dvojtip v súčine výsledkov neporovnáva",
    "54": "kombinácia s dvojtipom – scanner dvojtip v súčine výsledkov neporovnáva",
    "66": "kombinácia s dvojtipom – scanner dvojtip v súčine výsledkov neporovnáva",
    "82": "kombinácia s dvojtipom – scanner dvojtip v súčine výsledkov neporovnáva",
    "246": "kombinácia s dvojtipom – scanner dvojtip v súčine výsledkov neporovnáva",
    "249": "kombinácia s dvojtipom – scanner dvojtip v súčine výsledkov neporovnáva",
    "482": "kombinácia s dvojtipom – scanner dvojtip v súčine výsledkov neporovnáva",
    "483": "kombinácia s dvojtipom – scanner dvojtip v súčine výsledkov neporovnáva",
    # Wave 2B (5. 12. 2026) – doložené v produkčnej sonde probe1, bez písomného pravidla HP:
    "67": "stávka bez remízy v časti zápasu: HP vyhodnotenie nedefinuje (ako typ 21)",
    "83": "stávka bez remízy v časti zápasu: HP vyhodnotenie nedefinuje (ako typ 21)",
    "112": "stávka bez remízy v tretine: HP vyhodnotenie nedefinuje (ako typ 21)",
    "117": "dvojtip v tretine: HP vyhodnotenie nedefinuje (ako typ 20)",
    "188": "stávka bez remízy vo štvrtine: HP vyhodnotenie nedefinuje (ako typ 21)",
    "74": "obaja dajú gól v 1. polčase: HP vyhodnotenie nedefinuje (ako typ 36)",
    "94": "obaja dajú gól v 2. polčase: HP vyhodnotenie nedefinuje (ako typ 36)",
    "110": "obaja dajú gól v tretine: HP vyhodnotenie nedefinuje (ako typ 36)",
    "101": "handicap vrátane predĺženia a nájazdov: či sa nájazdový gól počíta do náskoku HP nedoložuje",
    "102": "počet gólov vrátane predĺženia a nájazdov: či sa nájazdový gól počíta do počtu HP nedoložuje",
    "105": "výsledok tretiny: HP čl. 8 písm. I.d menuje len „1. polčas“ – tretina/štvrtina/set v texte nedoložené",
    "187": "výsledok štvrtiny: HP čl. 8 písm. I.d menuje len „1. polčas“ – štvrtina v texte nedoložená",
    "183": "počet bodov vrátane predĺženia: rozsah z názvu, ale klauzula HP o počítaní bodov predĺženia nedoložená",
    "184": "počet bodov tímu vrátane predĺženia: ako typ 183",
    "185": "počet bodov tímu vrátane predĺženia: ako typ 183",
    "23": "víťazný rozdiel (intervaly): klauzula HP o rozdielových/intervalových trhoch nedoložená",
    "29": "presný počet gólov (intervaly): klauzula HP o intervalových trhoch nedoložená",
    "32": "rozpätie gólov (intervaly): klauzula HP o intervalových trhoch nedoložená",
    "55": "multigóly: pásma sa prekrývajú (1-2, 1-3, 2-3…) – nie sú rozkladom jedného počtu, scanner neporovnáva",
    "72": "presný počet gólov v polčase (intervaly): ako typ 29",
    "92": "presný počet gólov v polčase (intervaly): ako typ 29",
    "42": "výsledok a obaja dajú gól: kombinácia s BTTS, jeho vyhodnotenie HP nedefinuje",
    "43": "počet gólov a obaja dajú gól: kombinácia s BTTS, jeho vyhodnotenie HP nedefinuje",
    "77": "výsledok a obaja dajú gól v časti: kombinácia s BTTS, jeho vyhodnotenie HP nedefinuje",
    "247": "výsledok a obaja dajú gól v časti: kombinácia s BTTS, jeho vyhodnotenie HP nedefinuje",
    "57": "obaja dajú gól v oboch polčasoch: kombinácia s BTTS, jeho vyhodnotenie HP nedefinuje",
    "3": "gemy - handicap (tenis): klauzula HP o gemoch nedoložená",
    "4": "celkový počet gemov (tenis): klauzula HP o gemoch nedoložená",
    "6": "víťaz setu: HP čl. 8 písm. I.d menuje len polčas – set v texte nedoložený",
    "7": "počet gemov v sete: ako typ 6 a 4",
    "9": "sety - handicap: klauzula HP o setoch nedoložená",
    "196": "body - handicap (volejbal/stolný tenis): klauzula HP o bodoch/setoch nedoložená",
    "197": "celkový počet bodov: klauzula HP o bodoch volejbalu/stolného tenisu nedoložená",
    "265": "handicap bodov v sete: ako typ 6 a 196",
    "266": "počet bodov v sete: ako typ 6 a 197",
    "277": "víťaz setu (stolný tenis): ako typ 6",
    "279": "handicap bodov v sete (stolný tenis): ako typ 265",
    "280": "počet bodov v sete (stolný tenis): ako typ 266",
    "350": "počet setov: klauzula HP o setoch nedoložená",
    "170": "počet gemov hráča: HP hráčske trhy nedefinuje",
    "171": "počet gemov hráča: HP hráčske trhy nedefinuje",
    "430": "počet gólov tímu v tretine: ako typ 105 (tretina nedoložená)",
    "431": "počet gólov tímu v tretine: ako typ 105 (tretina nedoložená)",
    "438": "počet gólov tímu v tretine: ako typ 105 (tretina nedoložená)",
    "439": "počet gólov tímu v tretine: ako typ 105 (tretina nedoložená)",
    "441": "počet gólov tímu v tretine: ako typ 105 (tretina nedoložená)",
    "442": "počet gólov tímu v tretine: ako typ 105 (tretina nedoložená)",
    "189": "handicap štvrtiny: ako typ 187 (štvrtina nedoložená)",
    "190": "handicap štvrtiny: ako typ 187 (štvrtina nedoložená)",
    "191": "handicap štvrtiny: ako typ 187 (štvrtina nedoložená)",
    "192": "handicap štvrtiny: ako typ 187 (štvrtina nedoložená)",
    "243": "počet bodov štvrtiny: ako typ 187 (štvrtina nedoložená)",
    "244": "počet bodov štvrtiny: ako typ 187 (štvrtina nedoložená)",
    "245": "počet bodov štvrtiny: ako typ 187 (štvrtina nedoložená)",
    "427": "počet bodov štvrtiny: ako typ 187 (štvrtina nedoložená)",
    "194": "počet bodov tímu vo štvrtine: ako typ 187 (štvrtina nedoložená)",
    "195": "počet bodov tímu vo štvrtine: ako typ 187 (štvrtina nedoložená)",
    "2370": "výsledok a počet bodov štvrtiny: kombinácia nedoložených častí (štvrtina)",
    "2372": "výsledok a počet bodov polčasu basketbalu: kombinácia; rozsah počtu (riadny čas/s predĺžením) nedoložený",
    "107": "počet gólov v tretine: ako typ 105 (tretina nedoložená)",
    "108": "počet gólov v tretine: ako typ 105 (tretina nedoložená)",
    "109": "počet gólov v tretine: ako typ 105 (tretina nedoložená)",
    "113": "handicap tretiny: ako typ 105 (tretina nedoložená)",
    "114": "handicap tretiny: ako typ 105 (tretina nedoložená)",
    "115": "handicap tretiny: ako typ 105 (tretina nedoložená)",
    "175": "handicap gemov v sete: ako typ 6 a 3",
}
UNVERIFIED = "typ trhu nie je overený"


def _norm(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "").replace("\xa0", " ")).strip().casefold()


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


def classify(sport: str, type_id: str, name: str, odds: list[Mapping[str, Any]]
             ) -> tuple[Semantics | None, dict[str, str], str | None]:
    """-> (význam, TipID -> rola, dôvod chýbajúceho významu). Pri každej pochybnosti vráť dôvod."""
    rule = RULES.get((sport, type_id))
    if rule is None:
        return None, {}, KNOWN_UNMAPPED.get(type_id, UNVERIFIED)
    want, fill = rule.name, ()
    if "{a}" in want:                     # európsky handicap: čiara je v názve typu („Handicap 0:2“)
        hit = _EH_RE.search(_norm(name))
        if hit is None or len(hit.group(1)) > 9 or len(hit.group(2)) > 9:
            return None, {}, "názov typu trhu nesedí s pravidlom"
        fill = hit.groups()
        want = want.format(a=fill[0], b=fill[1])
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
        return rule.semantics, {i: rule.roles[n] for i, n in zip(ids, names)}, None
    if rule.shape == EU_LINE:             # „Tím 1/Remíza/Tím 2“; čiara domácich = a − b
        if set(names) != set(_W3):
            return None, {}, "neočakávaná sada výsledkov"
        line = float(int(fill[0]) - int(fill[1]))
        return replace(rule.semantics, line=line + 0.0), {i: _W3[n] for i, n in zip(ids, names)}, None
    if rule.shape == COMBO_SHAPE:         # „Tím 1 / Tím 2 a pod (1.5)“: jeden token na časť, v poradí častí
        parts, out, lines = rule.semantics.parts, {}, set()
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
                elif token not in _W3:
                    return None, {}, "neočakávané výsledky"
                else:
                    role.append(_W3[token])
            if "+".join(role) in out.values():
                return None, {}, "duplicitné výsledky"
            out[tip] = "+".join(role)
        if len(lines) != 1:
            return None, {}, "rôzne čiary alebo nie polová čiara"
        line = next(iter(lines))
        if not math.isfinite(line) or line < 0 or (2 * line) % 2 != 1:
            return None, {}, "rôzne čiary alebo nie polová čiara"
        return replace(rule.semantics, parts=tuple(replace(p, line=line) if p.family == TOTALS else p
                                                   for p in parts)), out, None
    pattern = _OU_RE if rule.shape == OVER_UNDER else _HC_RE
    roles: dict[str, str] = {}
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
        return replace(rule.semantics, line=lines["over"]), roles, None
    if set(lines) != {"home", "away"} or lines["home"] != -lines["away"]:
        return None, {}, "handicap strán nie je zrkadlový"
    return replace(rule.semantics, line=lines["home"] + 0.0), roles, None      # + 0.0: -0.0 -> 0.0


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


def selection(raw: Mapping[str, Any], role: str | None) -> Selection:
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
    sid = _clean_id(raw.get("TipID")) or str(raw.get("TipID"))
    return Selection(sid, str(raw.get("Name") or ""), price, _status(state), role, extra)


def market(sport: str, group: Mapping[str, Any], game: Mapping[str, Any], detail: Mapping[str, Any],
           transport: str, observed_at: float = 0.0) -> Market:
    type_id, name = type_of(game), str(game.get("Name") or detail.get("Name") or "")
    raw_odds = detail.get("OddsList")
    odds = [o for o in raw_odds if isinstance(o, Mapping)] if isinstance(raw_odds, (list, tuple)) else []
    sem, roles, note = classify(sport, type_id, name, odds)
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
        sels.append(selection(o, roles.get(sid) if sem else None))
    mid = _clean_id(detail.get("ID")) or str(detail.get("ID"))
    return Market(mid, name, tuple(sels),
                  type_id=type_id, status=status, semantics=sem, note=note, transport=transport, extra=extra,
                  observed_at=observed_at)


def _markets(sport: str, event: Mapping[str, Any], transport: str, observed_at: float = 0.0) -> tuple[Market, ...]:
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
                out.append(market(sport, group, game, detail, transport, observed_at))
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
    markets = _markets(sport, event, "rest:event", stamp)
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
    markets = _markets(sport, event, transport)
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
