"""Stake (stake.com) -> kontrakt zbernej vrstvy: každý zápas, trh a výber; význam len tam, kde je doložený.

Vstup = skrátený JSON zberača `tools/bet365-cdp/stake.mjs` (`fixtures()`), ktorý posiela už len
`{slug, start (ms), h, a, m: [[šablóna, špecifikátory, [[extId, kurz], …]], …]}`. Natívne `extId`
trhu sa v skrátenom tele nestratilo, ale **číslo šablóny a špecifikátory áno** – preto identita trhu
je `"<šablóna>|<špecifikátory>"` a výbery nesú natívne `extId`.

Dôkaz klasifikácie: legacy provider `surebet/providers/stake.py` (`market_of`, tabuľky rolí) – ten istý
skrátený tvar a tie isté čísla šablón. Vlastné pravidlá vyhodnotenia stake.com sú **NEOVERENÉ**
(herný plán stake.com sa v repozitári nenachádza); mapujeme preto len to, čo legacy tabuľka doložila,
a každý iný trh ostáva bez významu s dôvodom (`semantics=None`, `note`). Zber sa tým nezužuje – bez
významu ostáva aj trh, ktorého špecifikátory nesedia presne na doložený tvar (neznámy špecifikátor =
neznáma varianta trhu), takže ho arbitráž neporovná.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from ...ingestion.contract import (BTTS, DOUBLE_CHANCE, DRAW_NO_BET, HANDICAP, MATCH, NOT_APPLICABLE, OVERTIME,
                                   REGULATION, TOTALS, WINNER, Fixture, Market, Selection, Semantics)

# Natívne meno športu v GraphQL (`slugSport(sport:)`) -> šport scannera. Športy mimo tabuľky sa
# nezberajú vôbec (zberač posiela len tie štyri).
SPORTS: dict[str, str] = {"soccer": "soccer", "ice-hockey": "icehockey", "tennis": "tennis",
                          "volleyball": "volleyball"}
# Platnosť kurzu: legacy STAKE_MAX_AGE_SEC=120 (surebet/config.py); plný cyklus `stake_full_sec` = 20 s,
# takže 120 s je 6× rezerva. Kurz starší než to most vyhodí (`stale`).
MAX_AGE = 120.0
LINK = "https://stake.com/sports/{sport}/{path}/{slug}"

# Tabuľky rolí z legacy `_map()`: extId výberu -> rola, ktorú arbitráž porovnáva.
_X12 = {1: "home", 2: "draw", 3: "away"}
_DC = {9: "1X", 10: "12", 11: "X2"}
_HA = {4: "home", 5: "away"}
_OU = {12: "over", 13: "under"}
_AH = {1714: "home", 1715: "away"}
_YN = {74: "yes", 76: "no"}

_E = ("legacy: surebet/providers/stake.py:89-142 (market_of, tabuľky rolí), unverified – "
      "pravidlá vyhodnotenia stake.com nie sú v repozitári")


@dataclass(frozen=True)
class Rule:
    semantics: Semantics                  # bez čiary a strany – tie dopĺňa classify() zo špecifikátorov
    name: str                             # ľudské meno trhu (prevzaté z legacy, NEOVERENÉ)
    roles: Mapping[int, str]              # extId výberu -> rola
    line: str | None = None               # kľúč špecifikátora s čiarou ("total"/"hcp")
    spec: Mapping[str, str] | None = None  # požadované hodnoty špecifikátorov (napr. setnr="1")


def _r(family: str, way: int, name: str, roles: Mapping[int, str], *, period: str = MATCH,
       scope: str = REGULATION, unit: str | None = None, side: str | None = None,
       line: str | None = None, spec: Mapping[str, str] | None = None) -> Rule:
    return Rule(Semantics(family, way, period, scope, unit, side=side), name, roles, line, spec)


# (šport scannera, číslo šablóny) -> pravidlo. Zdroj: legacy `market_of` – každý riadok má tam
# svoju vetvu; nič iné sa netvrdí.
RULES: dict[tuple[str, int], Rule] = {}
for _sport, _tpl, _rule in (
        ("soccer", 1, _r(WINNER, 3, "Víťaz zápasu (1X2)", _X12)),
        ("soccer", 60, _r(WINNER, 3, "Víťaz 1. polčasu (1X2)", _X12, period="half1")),
        ("soccer", 10, _r(DOUBLE_CHANCE, 3, "Dvojitá šanca", _DC)),
        ("soccer", 11, _r(DRAW_NO_BET, 2, "Stávka bez remízy", _HA)),
        ("soccer", 29, _r(BTTS, 2, "Oba tímy skórujú", _YN)),
        ("soccer", 18, _r(TOTALS, 2, "Počet gólov", _OU, unit="goals", line="total")),
        ("soccer", 68, _r(TOTALS, 2, "Počet gólov 1. polčasu", _OU, period="half1", unit="goals",
                          line="total")),
        ("soccer", 19, _r(TOTALS, 2, "Počet gólov domácich", _OU, unit="goals", side="home",
                          line="total")),
        ("soccer", 20, _r(TOTALS, 2, "Počet gólov hostí", _OU, unit="goals", side="away",
                          line="total")),
        ("soccer", 16, _r(HANDICAP, 2, "Handicap", _AH, unit="goals", line="hcp")),
        ("icehockey", 406, _r(WINNER, 2, "Víťaz zápasu (vrátane predĺženia)", _HA, scope=OVERTIME)),
        ("icehockey", 1, _r(WINNER, 3, "Víťaz zápasu (1X2, riadny čas)", _X12)),
        ("icehockey", 412, _r(TOTALS, 2, "Počet gólov (vrátane predĺženia)", _OU, scope=OVERTIME,
                              unit="goals", line="total")),
        ("icehockey", 410, _r(HANDICAP, 2, "Handicap (vrátane predĺženia)", _AH, scope=OVERTIME,
                              unit="goals", line="hcp")),
        ("tennis", 186, _r(WINNER, 2, "Víťaz zápasu", _HA, scope=NOT_APPLICABLE)),
        ("tennis", 202, _r(WINNER, 2, "Víťaz 1. setu", _HA, period="set1", scope=NOT_APPLICABLE,
                           spec={"setnr": "1"})),
        ("volleyball", 186, _r(WINNER, 2, "Víťaz zápasu", _HA, scope=NOT_APPLICABLE)),
        ("volleyball", 202, _r(WINNER, 2, "Víťaz 1. setu", _HA, period="set1", scope=NOT_APPLICABLE,
                               spec={"setnr": "1"})),
        ("volleyball", 314, _r(TOTALS, 2, "Počet setov", _OU, scope=NOT_APPLICABLE, unit="sets",
                               line="total")),
        ("volleyball", 188, _r(HANDICAP, 2, "Handicap setov", _AH, scope=NOT_APPLICABLE, unit="sets",
                               line="hcp")),
        ("volleyball", 238, _r(TOTALS, 2, "Počet bodov", _OU, scope=NOT_APPLICABLE, unit="points",
                               line="total")),
):
    RULES[(_sport, _tpl)] = _rule

UNKNOWN_TPL = "šablóna trhu nie je doložená v legacy providerovi"
BAD_OUTCOMES = "neočakávaná sada výberov pre túto šablónu"
MISSING_LINE = "chýba čiara (total/hcp) v špecifikátoroch"
BAD_SPEC = "špecifikátory nezodpovedajú doloženému tvaru trhu"
UNKNOWN_SPEC = "neznámy špecifikátor – varianta trhu nie je doložená:"

_SPEC_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=([^|]*)")


def specifiers(text: Any) -> dict[str, str]:
    """`"total=2.5|setnr=1"` -> {"total": "2.5", "setnr": "1"} (legacy `_spec`)."""
    return {m.group(1): m.group(2) for m in _SPEC_RE.finditer(str(text or ""))}


def _num(value: str | None) -> float | None:
    """Čiara ako konečné číslo; `+0.0` prevedie -0.0 na 0.0 (inak by kľúč trhu nebol stabilný)."""
    try:
        x = float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None
    return x + 0.0 if math.isfinite(x) else None


def classify(sport: str, tpl: int, spec: Mapping[str, str],
             outcomes: Iterable[tuple[int, float]]) -> tuple[Semantics | None, dict[int, str], str | None]:
    """-> (význam, extId -> rola, dôvod chýbajúceho významu). Pri akejkoľvek pochybnosti vráť dôvod."""
    rule = RULES.get((sport, tpl))
    if rule is None:
        return None, {}, UNKNOWN_TPL
    for key, want in (rule.spec or {}).items():
        if spec.get(key) != want:
            return None, {}, BAD_SPEC
    documented = set(rule.spec or ()) | ({rule.line} if rule.line else set())
    extra = sorted(set(spec) - documented)
    if extra:
        # Neznámy špecifikátor = možná iná varianta trhu (boost, hráč, iné obdobie) – bez významu.
        return None, {}, f"{UNKNOWN_SPEC} {', '.join(extra)}"
    ids = [oid for oid, _ in outcomes]
    if not ids or len(set(ids)) != len(ids) or any(oid not in rule.roles for oid in ids):
        return None, {}, BAD_OUTCOMES
    line = None
    if rule.line is not None:
        line = _num(spec.get(rule.line))
        if line is None:
            return None, {}, MISSING_LINE
    sem = rule.semantics if line is None else Semantics(rule.semantics.family, rule.semantics.way,
                                                        rule.semantics.period, rule.semantics.scope,
                                                        rule.semantics.unit, line, rule.semantics.side)
    return sem, {oid: rule.roles[oid] for oid in ids}, None


def _ext(v: Any) -> int | str:
    """extId Stake: číslo → int; iné (text, null zo staršieho zberača) → text. Pravidlá poznajú len čísla, takže
    nečíselná šablóna/výber ostane trhom bez významu (UNKNOWN_TPL/BAD_OUTCOMES), nie odmietnutou stránkou."""
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return str(v).replace("|", "/")             # „|“ je oddeľovač v trace „zdroj|trh|výber“


def market(sport: str, row: Iterable[Any], transport: str, uid: str = "") -> Market:
    """Jedna položka `m` zberača -> trh; neklasifikovaný trh ostáva so `semantics=None` a dôvodom.
    `uid` = identita zápasu v ID trhu: `trace` kurzu je „zdroj|trh|výber“, takže ID trhu musí byť
    v rámci zdroja jedinečné (číslo šablóny sa medzi zápasmi opakuje)."""
    tpl_raw, spec_raw, outs_raw = row
    tpl = _ext(tpl_raw)
    spec_text = str(spec_raw or "")
    outcomes = [(_ext(oid), float(odds)) for oid, odds in outs_raw]
    sem, roles, note = classify(sport, tpl, specifiers(spec_text), outcomes)
    rule = RULES.get((sport, tpl))
    name = f"{rule.name} ({spec_text})" if rule and spec_text else (rule.name if rule else f"šablóna {tpl}")
    selections = tuple(Selection(str(oid), str(oid), price, role=(roles.get(oid) if sem else None))
                       for oid, price in outcomes)
    # ID nesmie obsahovať „|“ – `trace` pre inšpektor/historické trasy je „zdroj|trh|výber“.
    return Market(f"{uid}:{tpl}:{spec_text}", name, selections, type_id=str(tpl), semantics=sem, note=note,
                  transport=transport, extra={"specifiers": spec_text, "evidence": _E})


def _markets(sport: str, rows: Iterable[Iterable[Any]], transport: str, uid: str) -> tuple[Market, ...]:
    """Trhy odpovede; rovnaké (šablóna, špecifikátory) dvakrát = prvý výskyt (identita trhu)."""
    out: dict[str, Market] = {}
    for row in rows:
        m = market(sport, row, transport, uid)
        out.setdefault(m.id, m)
    return tuple(out.values())


def fixture(sport: str, path: str, item: Mapping[str, Any], *, captured_at: float, max_age: float,
            transport: str) -> Fixture:
    """Zápas zo skráteného tela zberača. `m` prázdne = ľahký zoznam (katalóg bez cien).
    `sport` = natívne meno športu; tabuľky pravidiel kľúčujú športom scannera."""
    slug = str(item["slug"])
    rows = list(item.get("m") or ())
    scanner = SPORTS.get(sport)
    return Fixture(id=slug, name=f"{item['h']} - {item['a']}", sport_raw=sport,
                   sport=scanner, confirmed_at=captured_at, max_age=max_age,
                   markets=_markets(scanner or sport, rows, transport, slug) if rows else (),
                   competition=path, competition_id=path, home=str(item["h"]), away=str(item["a"]),
                   start=float(item["start"]) / 1000.0, complete=False,
                   declared_markets=len(rows) or None,
                   url=LINK.format(sport=sport, path=path, slug=slug),
                   extra={"template": "stake.mjs fixtures()"})
