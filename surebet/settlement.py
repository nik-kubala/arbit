"""Vyhodnotenie stávok (D5): status kamkoľvek stávkovky vyrovnajú, plus otvorené riziká.

Fáza 1 (WP1.8): status je predvolene „unverified“, riziká z taxonómie RISKS.
Fáza 2 (WP3.3): statusy prichádzajú z tabuľky EVIDENCE, deterministicky odvodenej z profilov
(`settlement_profiles.py`): zhodné dôkazy + schválenie recenzenta (APPROVALS) = „verified“,
rozdielne doložené hodnoty faktora = „incompatible“, neznáme faktory = „unverified“.
Fáza 3 (WP3.5): vynútenie per rozsah ENFORCED_SCOPES z config.SETTLEMENT_ENFORCED („šport:rodina“).
Rozsah bez potvrdenia vlastníka (settlement_profiles.SIGNOFFS) sa odmietne – NEVYNUCUJE SA.
V rámci vynúteného rozsahu:
  verified    -> status zostáva, trieda sa nemení (môže byť CONFIRMED)
  unverified  -> PROVISIONAL (settlement_unverified)
  incompatible -> INVALID    (settlement_incompatible)
Zber trhov to nikdy neobmedzuje – triediť, nie nesbírať („collect all, classify few“).
"""
from __future__ import annotations

import itertools
import logging

from .markets import combo_parts, leg_key, parse
from .settlement_profiles import POSTPONEMENT, TEAM_SPORTS, exception_risk_codes

log = logging.getLogger("surebet.settlement")

VERIFIED, UNVERIFIED, INCOMPATIBLE = "verified", "unverified", "incompatible"

# Taxonómia rizík vyhodnotenia (D5): kód -> slovenský text do správy. Kódy idú do sb.risks.
RISKS = {
    "retirement": "odstúpenie/walkover – stávkovky to riešia rôzne",
    "postponement": "odloženie/neukončenie zápasu – stávka sa vracia len u niektorých",
    "regulation_vs_overtime": "riadny čas vs. vrátane predĺženia",
    "dead_heat": "remíza viacerých (dead heat)",
    "player_not_starting": "hráč nezačne hrať – stávka sa vracia len u niektorých",
    "min_duration": "minimálne odohraná doba (napr. 1 set) – inak stávka void",
    "palpable_error": "zjavný preklep kurzu – stávkovka ho anuluje",
    "result_correction": "oprava výsledku: PERIX 7/2 uvádza 24 h od zverejnenia, Tipsport §15.1 bez rovnakej lehoty",
    **{f"postponement_{book}": rule.citation for book, rule in POSTPONEMENT.items()},
}

# Dvojcestné trhy jednotlivých športov, kde rozhoduje odstúpenie súpera (tenis a pod.)
RETIREMENT_SPORTS = frozenset({"tennis", "tabletennis"})
# Športy, kde „víťaz“ môže znamenať riadny čas aj vrátane predĺženia (K5)
_EXTENSION = frozenset({"icehockey", "basketball", "handball", "esports"})


def market_families(market: str) -> list[str]:
    """Rodiny nôh: crossot_home -> [crossot], h2h_regtime -> [h2h], rt_ah_-1.5 -> [ah], 2h_totals_1.5 ->
    [totals], totals_2.0~totals_3.0 -> [totals] (pár čiar), pokrytie osi `dc=X2~rt_margin=1:1~…` -> [dc, margin],
    kombinovaný trh `x:h2h&totals_2.5` -> [combo, h2h, totals] (vrátane rodín častí)."""
    parts = market.split("~") if "=" in market else [leg_key(market, "over")]
    out: set[str] = set()
    for p in parts:
        key = p.rpartition("=")[0] or p
        fam = parse(key).family
        if fam.startswith("x:"):
            out.add("combo")
            sub = combo_parts(key)
            if sub:
                for sp in sub:
                    out.add(parse(sp).family.split("_", 1)[0])
        else:
            out.add(fam.split("_", 1)[0])
    return sorted(out)


def market_family(market: str) -> str:
    """Rodina trhu pre rozsahy D5 (tabuľka dôkazov, riziká); pokrytie osi z viacerých rodín = „dc+margin“."""
    return "+".join(market_families(market))


def risk_lines(market: str, sport: str) -> list[str]:
    """Kódy rizík, ktoré sa otvárajú pri kombinácii dvoch stávkoviek na jednej rodine trhu."""
    fams = set(market_families(market))
    if sport in RETIREMENT_SPORTS:                          # odstúpenie: víťaz, sety, gemy aj body
        return ["retirement", "player_not_starting", "min_duration"]
    if fams & {"crossot", "cross", "dnb"}:                  # kríž: hokej OT vs. futbal DNB (aj v osovom trhu)
        return ["regulation_vs_overtime", "postponement"]
    if sport in _EXTENSION and "h2h" in fams:               # h2h bez rt_ = víťaz aj s OT, podľa stávkovky
        return ["regulation_vs_overtime"]
    return []


def publication_risks(verdict: str, tiers: dict[str, str], risks: list[str]) -> list[str]:
    """PREMATCH: dve staré vrstvy sú iba čiastkové dôkazy, nikdy settlement_proof/v1."""
    statuses = {"completion": verdict, "postponement": tiers.get("postponement")}
    if "retirement" in risks:
        statuses.update(retirement=UNVERIFIED, walkover=UNVERIFIED, minimum_duration=UNVERIFIED)
    if "regulation_vs_overtime" in risks:
        statuses["overtime"] = UNVERIFIED
    if "result_correction" in risks:
        statuses["correction"] = UNVERIFIED
    return ["settlement_proof_missing", *exception_risk_codes(statuses)]


# --- Fáza 2 (WP3.3): tabuľka odvodená z profilov --------------------------------------------------
from .settlement_profiles import compatibility_table as _compatibility_table  # noqa: E402 – po risk_lines

# Dôkazová tabuľka: (šport, rodina, rodiny stávkoviek utriedené) -> status. Deterministicky
# odvodená z PROFILU (test: znovu odvodená tabuľka musí byť rovnaká). Testy fázy 3 do nej
# dočasne pridávajú vlastné záznamy a v finally ich vracajú (ako doteraz).
EVIDENCE: dict[tuple[str, str, tuple[str, ...]], str] = dict(_compatibility_table())


# --- Fáza 3 (WP3.5): vynútenie per rozsah ---------------------------------------------------------


def enforced_scopes() -> frozenset[tuple[str, str]]:
    """Rozsahy z config.SETTLEMENT_ENFORCED, pre ktoré vlastník potvrdil vynútenie (SIGNOFFS).

    Rozsah bez schválenia (v configu je „šport:rodina“, ale v SIGNOFFS nie je záznam s
    approved_by/approved_at) sa ODMIETNE s varovaním do logu a nevynucuje sa. Tvar bez „:“
    alebo prázdna rodina sa tiež odmietne. Varovanie raz za proces hlási settlement_profiles
    (jedna inštancia modulu aj pri `python -m`, ktorý vykoná settlement.py dvakrát).
    """
    from . import config
    from .settlement_profiles import signoff_ok, warn_scope

    scopes: list[tuple[str, str]] = []
    for item in config.SETTLEMENT_ENFORCED:
        sport, _, family = item.partition(":")
        scope = (sport.strip().lower(), family.strip().lower())
        if not all(scope):
            warn_scope(scope, f"nerozpoznaný rozsah {item!r} (tvar „šport:rodina“)")
            continue
        if signoff_ok(scope):
            scopes.append(scope)
    return frozenset(scopes)



# (šport, rodina trhu): kam sa fáza 3 uplatňuje. Testy fázy 3 túto hodnotu dočasne prepisujú.
ENFORCED_SCOPES: frozenset[tuple[str, str]] = enforced_scopes()


def settlement_status(market: str, sport: str, bookmakers) -> tuple[str, list[str]]:
    """(status, riziká) pre kombináciu trhu, športu a zúčastnených rodín stávkoviek."""
    fams = tuple(sorted(set(bookmakers)))
    mkt_fams = market_families(market)
    fam = "+".join(mkt_fams)
    status = EVIDENCE.get((sport, fam, fams), UNVERIFIED)
    if status != INCOMPATIBLE and len(fams) >= 2:
        check_fams = (fam,) if len(mkt_fams) == 1 else (fam, *mkt_fams)
        if any(
            EVIDENCE.get((sport, cf, sub)) == INCOMPATIBLE
            for cf in check_fams
            for k in range(2, len(fams) + 1)
            for sub in itertools.combinations(fams, k)
        ):
            status = INCOMPATIBLE
    risks = risk_lines(market, sport) if status != VERIFIED else []
    if status != VERIFIED and sport in TEAM_SPORTS:
        known = [book for book in fams if book in POSTPONEMENT]
        if len(known) >= 2:
            if "postponement" in risks:
                risks.remove("postponement")
            risks.extend(f"postponement_{book}" for book in known)
            if "PERIX" in known and "Tipsport" in known:
                risks.append("result_correction")
    return status, risks


# --- Tienová správa fázy 3 (WP3.5): koľko by odoslaných tipov z histórie uplynulo demotion ----------
_CANONICAL_MARKET = {"h2h": "h2h", "dc": "dc", "dnb": "dnb_home", "btts": "btts", "totals": "totals_2.5",
                     "ah": "ah_1.5", "cross": "cross_home", "crossot": "crossot_home"}


def _family_by_label() -> dict[str, str]:
    """Označenie trhu z histórie (notifier.market_label) -> rodina trhu (market_family).

    História (`main._sb_dict`) ukladá označenie, nie kľúč; viaceré kľúče zdieľajú označenie
    (napr. `AH +1.5` = ah_1.5 aj rt_ah_1.5). Rodina je pre obe predpony rovnaká (`ah`), takže
    demapping na rodinu je jednoznačný tam, kde na vyhodnotenie záleží (rodina určuje riziká).
    Neznáme označenie (budúce trhy) sa nevyhodnocuje a spočíta sa osobitne (`unknown_market`).
    Záver: nič sa nezahodí („collect all, classify few“).
    """
    from .notifier import market_label

    # história ukladá označenia týchto trhov; setdefault = prvé (bez predpony) vyhráva
    markets = ("h2h", "h2h_regtime", "1h_h2h", "set1_h2h", "dc", "dnb_home", "dnb_away", "btts",
               "crossot_home", "crossot_away", "cross_home", "cross_away", "cross_draw",
               "totals_2.5", "rt_totals_2.5", "1h_totals_2.5", "home_totals_2.5", "away_totals_2.5",
               "pts_totals_2.5", "sets_totals_2.5", "ah_1.5", "rt_ah_1.5", "ah_-1.5", "ah_0.5",
               # aj iné čiary histórie (O/U 3.5, AH +2.5 …) – označenie nesie číslo,
               # ktoré mapy nadobúdajúcpresne tá istá rodina
               "totals_3.5", "rt_totals_3.5", "ah_2.5", "rt_ah_2.5", "ah_-2.5",
               "1h_totals_3.5", "home_totals_3.5", "away_totals_3.5", "sets_totals_3.5",
               "pts_totals_180.5", "1h_ah_1.5", "home_ah_1.5")
    out: dict[str, str] = {}
    for m in markets:
        out.setdefault(market_label(m), market_family(m))
    return out


def shadow_report(history: list[dict]) -> dict:
    """Koľko tipov z potvrdenej histórie (surebets_history.jsonl) by zmenilo triedu, keby sa
    fáza 3 (ENFORCED_SCOPES) vynútila dnes. Nič neposiela, nič nemení – len počíta.

    Vstup: zoznam JSON riadkov histórie (každý = jeden odoslaný tip, main._sb_dict).
    Výstup: {scope: {status: n, demoted: n}} pre každý rozsah z ENFORCED_SCOPES a zvlášť
    súhrn mimo vynútených rozsahov (tam sa nič nemení – kontrola, že tien nič nerozbíja).
    """
    label_fam = _family_by_label()
    scopes = _scopes_from_config_or_module()
    per_scope: dict[tuple[str, str], dict[str, int]] = {
        s: {"tips": 0, VERIFIED: 0, UNVERIFIED: 0, INCOMPATIBLE: 0} for s in scopes}
    outside = {"tips": 0}
    unknown = 0
    for rec in history:
        sport = str(rec.get("sport", "")).lower()
        family = label_fam.get(rec.get("market", ""))
        if not family or not sport:
            unknown += 1
            continue
        scope = (sport, family)
        if scope in scopes:
            status, _ = settlement_status(_CANONICAL_MARKET[family], sport, _fams_from_legs(rec))
            per_scope[scope][status] += 1
            per_scope[scope]["tips"] += 1
        else:
            outside["tips"] += 1
    return {"per_scope": per_scope, "outside": outside, "unknown_market": unknown}


def _fams_from_legs(rec: dict) -> tuple[str, ...]:
    """Rodiny stávkoviek nôh tipu z histórie (bookmaker z histórie = meno stávkovky v scanneri)."""
    from .arbitrage import book_family

    return tuple(sorted({book_family(str(l.get("bookmaker", ""))) for l in rec.get("legs", [])}))


def _scopes_from_config_or_module() -> frozenset[tuple[str, str]]:
    """Rozsahy z configu (aj bez SIGNOFFS) – tienová správa počíta, čo by se vynútilo, keby
    ich vlastník schváli. Pre korunotívne vynútenie platí enforced_scopes() so SIGNOFFS."""
    from . import config

    try:
        out = set()
        for item in config.SETTLEMENT_ENFORCED:
            sport, _, family = item.partition(":")
            sport, family = sport.strip().lower(), family.strip().lower()
            if sport and family:
                out.add((sport, family))
        return frozenset(out)
    except Exception:                                     # noqa: BLE001 – config nesmie zrútiť tien
        return frozenset()


def report(history_file: str, out_file: str | None = None) -> int:
    """CLI: `python -m surebet.settlement report --history <jsonl>` – tienová správa fázy 3.

    Číta potvrdenú históriu (1 riadok = 1 odoslaný tip), počíta would-be demotions per rozsah
    a výpis aj JSON atomic zapisuje (out_file s .tmp + replace, ako main._write_json_atomic).
    Nikdy nič neposiela, chodí aj mimo bežiaceho scanneru (offline).
    """
    import json as _json
    import os as _os
    import sys as _sys
    from pathlib import Path as _Path

    path = _Path(history_file)
    history: list[dict] = []
    with path.open(encoding="utf-8") as fh:   # chyba súboru = exit kód 2 (chybné použitie)
        for line in fh:
            line = line.strip()
            if line:
                try:
                    history.append(_json.loads(line))
                except ValueError:
                    print(f"VAROVANIE: preskočený neplatný riadok v {path}", file=_sys.stderr)
    data = shadow_report(history)
    text = [
        "Tienová správa vyhodnotenia stávok (D5 fáza 3 / WP3.5)",
        "=" * 60,
        f"História: {path} ({len(history)} tipov)",
    ]
    if not data["per_scope"]:
        text.append("Žiadny vynútený rozsah (SETTLEMENT_ENFORCED) – všetko zostáva bez zmeny.")
    for (sport, family), counts in sorted(data["per_scope"].items()):
        text.append(f"{sport}:{family}: tipov {counts['tips']}, "
                    f"verified {counts[VERIFIED]}, unverified {counts[UNVERIFIED]} -> PROVISIONAL, "
                    f"incompatible {counts[INCOMPATIBLE]} -> INVALID")
    text.append(f"Mimo vynútených rozsahov: {data['outside']['tips']} tipov (bez zmeny)")
    if data["unknown_market"]:
        text.append(f"Neznámy trh/šport: {data['unknown_market']} tipov (nezapočítané, nezahodené)")
    report_text = "\n".join(text)
    print(report_text)
    if out_file:
        dest = _Path(out_file)
        tmp = dest.with_suffix(".tmp")
        tmp.write_text(_json.dumps({"per_scope": {f"{s}:{f}": c for (s, f), c in data["per_scope"].items()},
                                    "outside": data["outside"], "unknown_market": data["unknown_market"]},
                                   ensure_ascii=False, indent=2), encoding="utf-8")
        _os.replace(tmp, dest)
        print(f"JSON správa zapísaná: {dest}")
    return int(bool(data["unknown_market"]))   # 0 = OK; 1 = boli aj neznáme trhy (nedôveryhodný súčet)


if __name__ == "__main__":          # python -m surebet.settlement report --history surebets_history.jsonl
    import argparse
    import sys

    ap = argparse.ArgumentParser(prog="surebet.settlement", description="Tienová správa vyhodnotenia stávok")
    ap.add_argument("cmd", choices=["report"])
    ap.add_argument("--history", required=True, help="surebets_history.jsonl (1 riadok = 1 odoslaný tip)")
    ap.add_argument("--out", default=None, help="cieľový súbor JSON správy (atomic zápis)")
    args = ap.parse_args()
    sys.exit(report(args.history, args.out))
