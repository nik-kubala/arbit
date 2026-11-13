"""Fortuna(SK) z PulseScore: rovnaká stávkovka FortunaSK ako vlastný zber.

Schéma: https://api.pulsescore.net/api/fortuna-sk/doc
Hokej REGULAR_TIME = 60 min; FULL_TIME = do rozhodnutia.
Volejbalové body sa nesmú zameniť za sety.
"""
from __future__ import annotations

from dataclasses import replace
from math import isfinite

from .pulsescore import PulseScoreTipsport


def parse_fortuna(raw: dict, sport: str):
    return parse_ps_sk(raw, sport, "FortunaSK", "ps-fortuna-sk", event_link)


def parse_doxxbet(raw: dict, sport: str):
    """DOXXbet(SK) z PulseScore (`doxxbet-sk`) má rovnakú schému ako Fortuna: canonicalMarket, period, line z pohľadu domácich."""
    return parse_ps_sk(raw, sport, "DOXXbet", "ps-doxxbet-sk", doxx_link)


def parse_nike(raw: dict, sport: str):
    """Niké(SK) z PulseScore (`nike-sk`, 13. 11. 2026): rovnaká schéma ako Fortuna/DOXXbet (canonicalMarket, period, line z pohľadu domácich).
    Európsky handicap (EUROPEAN_HANDICAP, 3-cestný) sa nečíta (používateľ ho 10. 11. zamietol)."""
    return parse_ps_sk(raw, sport, "NikeSK", "ps-nike-sk", nike_link)


_NUM = __import__("re").compile(r"\d+(?:[.,]\d+)?")


def _team_total_sel(x: dict, market: dict):
    """Výber trhu 'góly jedného tímu' v tvare, ktorý číta spoločný parser (canonicalOutcome OVER/UNDER + line).
    Čiara z `line` (na výbere alebo na trhu), inak z textu; smer z canonicalOutcome, inak z názvu (+/Viac, -/Menej)."""
    out = str(x.get("canonicalOutcome") or "").upper()
    label = str(x.get("name") or x.get("runner") or x.get("label") or "").strip()
    if out not in ("OVER", "UNDER"):
        low = label.lower()
        out = "OVER" if low.startswith(("+", "viac", "over")) else "UNDER" if low.startswith(("-", "menej", "under")) else ""
    line = x.get("line", market.get("line"))
    if line is None:
        found = _NUM.search(label)
        line = found.group(0).replace(",", ".") if found else None
    if not out or line is None:
        return None
    return dict(x, canonicalOutcome=out, line=line)


def parse_ps_sk(raw: dict, sport: str, book: str, tag: str, link):
    if raw.get("live") or not all(raw.get(k) for k in ("home", "away", "startTime")):
        return None
    result = None
    for market in raw.get("markets") or []:
        if not market.get("isActive", True) or market.get("suspended"):
            continue
        canon = (market.get("canonicalMarket") or "").upper()
        period = (market.get("period") or "").upper()
        parser_sport, prefix = sport, ""
        m = dict(market)
        if sport == "soccer":
            if period == "FIRST_HALF":
                canon = {"HALF_TIME_RESULT": "MATCH_RESULT", "HALF_TIME_OVER_UNDER": "OVER_UNDER"}.get(canon, canon)
                if canon not in ("MATCH_RESULT", "OVER_UNDER"):
                    continue
            elif period != "FULL_TIME":
                continue
            elif canon in ("HOME_OVER_UNDER", "AWAY_OVER_UNDER"):
                # góly len jedného tímu (celý zápas): home_totals_X / away_totals_X
                prefix = "home_" if canon.startswith("HOME") else "away_"
                canon = "OVER_UNDER"
                m["selections"] = [s2 for s2 in (_team_total_sel(x, market) for x in market.get("selections") or []) if s2]
        elif sport == "icehockey":
            if period not in ("REGULAR_TIME", "FULL_TIME"):
                continue
            if canon in ("MATCH_RESULT", "MATCH_WINNER", "MONEYLINE"):
                if period == "REGULAR_TIME":
                    parser_sport = "soccer"   # trojcestný výsledok, nižšie h2h -> h2h_regtime
            elif canon in ("OVER_UNDER", "ASIAN_HANDICAP"):
                parser_sport = "soccer"       # rovnaká matematika, oddelené kľúče riadneho času
                prefix = "rt_" if period == "REGULAR_TIME" else ""
            elif canon == "DOUBLE_CHANCE" and period == "REGULAR_TIME":
                parser_sport = "soccer"
            else:
                continue
            m["period"] = "FULL_TIME"
        elif sport == "volleyball":
            if period != "FULL_TIME":
                continue
            if canon in ("TOTAL_SETS", "SET_HANDICAP"):
                canon = {"TOTAL_SETS": "OVER_UNDER", "SET_HANDICAP": "ASIAN_HANDICAP"}[canon]
                parser_sport, prefix = "soccer", "sets_"
            elif canon not in ("MATCH_RESULT", "MATCH_WINNER", "MONEYLINE"):
                continue
        elif sport == "tennis":
            if period == "FIRST_SET" and canon == "SET_WINNER":     # víťaz 1. setu -> set1_h2h
                canon, prefix = "MATCH_RESULT", "set1_"
                m["period"] = "FULL_TIME"
            elif period != "FULL_TIME" or canon not in ("MATCH_RESULT", "MATCH_WINNER", "MONEYLINE"):
                continue
        else:
            continue
        m["canonicalMarket"] = canon
        sels = []
        for selection in market.get("selections") or []:
            if selection.get("suspended") or not selection.get("isActive", True):
                continue
            try:
                price = float(selection.get("odds") or 0)
                if isfinite(price) and price > 1:
                    sels.append(selection)
            except (TypeError, ValueError):
                continue
        m["selections"] = sels
        # Hokej REGULAR_TIME bez remízy nie je trh do rozhodnutia.
        if sport == "icehockey" and canon in ("MATCH_RESULT", "MATCH_WINNER", "MONEYLINE"):
            outcomes = {s.get("canonicalOutcome") for s in sels}
            if outcomes != ({"HOME", "DRAW", "AWAY"} if period == "REGULAR_TIME" else {"HOME", "AWAY"}):
                continue
        part = PulseScoreTipsport._parse(dict(raw, markets=[m]), parser_sport, book, tag)
        if not part:
            continue
        if result is None:
            result = replace(part, sport=sport, markets={})
        for key, outcomes in part.markets.items():
            for quotes in outcomes.values():
                for quote in quotes:
                    quote.link = link(raw)
            if sport == "icehockey" and period == "REGULAR_TIME" and key == "h2h":
                key = "h2h_regtime"
            result.markets.setdefault(prefix + key, {}).update(outcomes)
    return result


def event_link(raw: dict) -> str:
    slug = raw.get("slug")
    return "https://www.ifortuna.sk" + slug if isinstance(slug, str) and slug.startswith("/stavkovanie/") \
        else "https://www.ifortuna.sk/stavkovanie"


def doxx_link(raw: dict) -> str:
    slug = raw.get("slug")
    return "https://www.doxxbet.sk" + slug if isinstance(slug, str) and slug.startswith("/") \
        else "https://www.doxxbet.sk"


def nike_link(raw: dict) -> str:
    slug = raw.get("slug")
    return "https://www.nike.sk" + slug if isinstance(slug, str) and slug.startswith("/") \
        else "https://www.nike.sk/tipovanie"
