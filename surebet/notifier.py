"""Formátovanie správ a posielanie do Telegramu (formát ako BetBurger bot)."""
from __future__ import annotations

import html
import math
import threading
import time
import logging
from contextlib import contextmanager

import requests
from dataclasses import replace

from . import settlement_rules
from .ingestion.semantics import SPORTS
from .markets import MarketKey, combo_parts, format, is_half, leg_key, line_text, parse, role_interval
from .models import Surebet
from .providers import error_category

log = logging.getLogger(__name__)

OUTCOME_LABELS = {"home": "Team1 Win", "away": "Team2 Win", "draw": "Draw",
                  "over": "TO", "under": "TU", "yes": "Oba dajú gól: ÁNO", "no": "Oba dajú gól: NIE",
                  "odd": "Nepárny", "even": "Párny"}


def _book_label(label: str, bookmaker: str) -> str:
    """Názov trhu tak, ako ho nájdeš na stránke danej stávkovky (Bet365 má dva rôzne handicapy)."""
    if bookmaker == "Bet365":
        return label.replace("Handicap v zápase:", "Ázijský hendikep (Asian Handicap):")
    return label


# Pôvodné tvary kľúčov majú pinované popisy (label_golden); ostatné tvary popisuje _generic_label.
_LEGACY_PERIODS = frozenset({"match", "half1", "regtime", "sets", "set1"})
_SEGMENT = {"half1": "1. polčas", "half2": "2. polčas", **{f"quarter{i}": f"{i}. štvrtina" for i in range(1, 5)},
            **{f"period{i}": f"{i}. tretina" for i in range(1, 4)}, **{f"set{i}": f"{i}. set" for i in range(1, 8)},
            **{f"map{i}": f"{i}. mapa" for i in range(1, 6)}}
_NOUN = {"": "gólov", "pts": "bodov", "games": "gemov", "maps": "máp", "corners": "rohov"}


def _generic(mk: MarketKey) -> bool:
    """Tvar kľúča mimo pôvodných popisov: nové úseky, gemy/mapy/rohy, pár/nepár, európsky handicap, celá/štvrtinová čiara, viac predpôn."""
    if mk.way == 0:
        return False
    return (mk.family in ("eh", "range", "margin", "oddeven") or mk.unit in ("games", "maps", "corners")
            or mk.period not in _LEGACY_PERIODS
            or (mk.family in ("dc", "dnb") and mk.period != "match")
            or (mk.line is not None and not is_half(mk.line))
            or (mk.unit == "pts" and (mk.family != "totals" or mk.period != "match" or bool(mk.side)))
            or (bool(mk.side) and mk.period != "match"))


def _scope(mk: MarketKey, sport: str) -> str:
    if mk.period == "regtime":
        return " (riadny čas)"
    sp = SPORTS.get(sport)
    return " (vrátane predĺženia)" if mk.period == "match" and sp and sp.overtime else ""


def _generic_label(mk: MarketKey, outcome: str, sport: str, home: str, away: str) -> str:
    team = (home if outcome == "home" else away) or ("Domáci" if outcome == "home" else "Hostia")
    seg = _SEGMENT.get(mk.period, "")
    seg = f"{seg}: " if seg else ""
    scope = _scope(mk, sport)
    if mk.family == "totals":
        noun = "setov" if mk.period == "sets" else _NOUN.get(mk.unit, "")
        who = ""
        if mk.side:
            who = " tímu " + ((home if mk.side == "home" else away) or ("domácich" if mk.side == "home" else "hostí"))
        return (f"{seg}Počet {noun}{who}{scope}: {'Viac' if outcome == 'over' else 'Menej'} ako "
                f"{line_text(mk.line or 0)}")
    if mk.family == "ah":
        noun = "setov" if mk.period == "sets" else {"pts": "bodov", "games": "gemov", "maps": "máp", "corners": "rohov"}.get(mk.unit, "")
        line = (mk.line or 0) if outcome == "home" else -(mk.line or 0)
        return f"{seg}Handicap{' ' + noun if noun else ''}{scope}: {team} {line_text(line, True)}"
    if mk.family == "eh":
        pick = {"home": f"1 – {team}", "draw": "X – Remíza", "away": f"2 – {team}"}.get(outcome, outcome)
        noun = f" {_NOUN[mk.unit]}" if mk.unit and mk.unit in _NOUN else ""
        return f"{seg}Európsky handicap{noun} domácich {line_text(mk.line or 0, True)}{scope}: {pick}"
    if mk.family == "btts":
        return seg + OUTCOME_LABELS.get(outcome, outcome)
    if mk.family == "oddeven":
        noun = "setov" if mk.period == "sets" else _NOUN.get(mk.unit, "")
        who = ""
        if mk.side:
            who = " tímu " + ((home if mk.side == "home" else away) or ("domácich" if mk.side == "home" else "hostí"))
        return f"{seg}Pár/Nepár {noun}{who}{scope}: {OUTCOME_LABELS.get(outcome, outcome)}"
    if mk.family == "h2h":
        return f"{seg}{'Remíza' if outcome == 'draw' else 'Víťaz: ' + team}"
    if mk.family == "dnb":
        return f"{seg}Stávka bez remízy{scope}: {team} (pri remíze sa stávka vráti)"
    if mk.family == "dc":
        return f"{seg}{DC_LABELS.get(outcome, outcome)}{scope}"
    if mk.family in ("range", "margin"):
        return f"{seg}{_interval_text(mk, outcome, home, away)}{scope}"
    return seg + OUTCOME_LABELS.get(outcome, outcome)


def _interval_text(mk: MarketKey, outcome: str, home: str = "", away: str = "") -> str:
    """Výsledok intervalového trhu: počet („2 – 3 góly“) alebo víťazný rozdiel domáci − hostia."""
    lo, hi = role_interval(outcome) or (None, None)
    if lo is None:
        return outcome
    noun = _NOUN.get(mk.unit, "")
    if mk.family == "range":
        who = ""
        if mk.side:
            who = " tímu " + ((home if mk.side == "home" else away) or ("domácich" if mk.side == "home" else "hostí"))
        span = (f"presne {lo:g}" if lo == hi else f"{lo:g} a viac" if hi == math.inf
                else f"najviac {hi:g}" if lo == 0 else f"{lo:g} – {hi:g}")
        return f"Počet {noun}{who}: {span}"
    if lo == hi == 0:
        return "Víťazný rozdiel: remíza"
    if lo >= 1 or hi <= -1:
        team = (home or "Domáci") if lo >= 1 else (away or "Hostia")
        a, b = (lo, hi) if lo >= 1 else (-hi, -lo)
        span = f"o {a:g}" if a == b else f"o {a:g} a viac" if b == math.inf else f"o {a:g} – {b:g}"
        return f"Víťazný rozdiel: {team} vyhrá {span} {noun}"
    return f"Rozdiel {noun} domáci − hostia: {outcome}"


def _generic_market(mk: MarketKey) -> str:
    side = {"home": "Domáci ", "away": "Hostia "}.get(mk.side, "")
    noun = "Sety " if mk.period == "sets" else {"pts": "Body ", "games": "Gemy ", "maps": "Mapy ", "corners": "Rohy "}.get(mk.unit, "")
    fam = {"totals": f"O/U {line_text(mk.line or 0)}", "ah": f"AH {line_text(mk.line or 0, True)}",
           "eh": f"EH {line_text(mk.line or 0, True)}", "h2h": "víťaz", "btts": "Oba tímy dajú gól",
           "oddeven": "Pár/Nepár", "dc": "dvojtip", "dnb": "bez remízy", "range": "počet (rozpätie)",
           "margin": "víťazný rozdiel"}
    seg = _SEGMENT.get(mk.period, "")
    rt = " (riadny čas)" if mk.period == "regtime" else ""
    return f"{seg + ' ' if seg else ''}{side}{noun}{fam.get(mk.family, mk.family)}{rt}"


def _short_outcome(key: str, outcome: str) -> str:
    """Výsledok nohy v krátkom názve pokrytia osi."""
    if role_interval(outcome) is not None:
        return outcome
    return {"home": "domáci", "away": "hostia", "draw": "remíza", "over": "viac", "under": "menej"}.get(outcome, outcome)


def _label(market: str, outcome: str, sport: str = "", home: str = "", away: str = "") -> str:
    """Popis výsledku do správy. Štruktúru kľúča (predpony, rodina, čiara) rozoberá jediný
    kodek markets.parse/format (WP3.2); h2h_regtime je výnimočný kľúč bez rt_ predpony,
    takže ide chvostom, rovnako ako v pôvodnej reťazcovej verzii."""
    parts = combo_parts(market)           # kombinovaný trh: popis po častiach „Team1 Win + Počet gólov: …“
    if parts and len(outcome.split("+")) == len(parts):
        return " + ".join(_label(p, t, sport, home, away) for p, t in zip(parts, outcome.split("+")))
    mk = parse(leg_key(market, outcome))   # pár čiar `a~b`: popis nohy v jej vlastnom trhu
    if _generic(mk):
        return _generic_label(mk, outcome, sport, home, away)
    market = leg_key(market, outcome)
    base = format(replace(mk, period="match", unit="", side=""))   # trh bez predpôn obdobia/jednotky/strany
    team = (home if outcome == "home" else away) or ("Domáci" if outcome == "home" else "Hostia")
    if mk.unit == "pts":                    # volejbal: počet bodov v celom zápase
        return (f"Počet bodov v zápase: {'Viac' if outcome == 'over' else 'Menej'} ako {mk.line or 0}"
                + _scope(mk, sport))
    if mk.period == "set1":                 # tenis, volejbal: víťaz 1. setu
        return f"Víťaz 1. setu: {team}"
    if mk.period == "half1":
        return "1. polčas – " + _label(base, outcome, sport, home, away)
    if mk.period == "regtime" and mk.family != "h2h":   # hokej, riadny čas (bez predĺženia)
        if mk.family == "ah":
            line = (mk.line or 0) if outcome == "home" else -(mk.line or 0)
            return f"Handicap (riadny čas): {team} {line:+.1f}"
        if mk.family == "totals":
            return f"Počet gólov (riadny čas): {'Viac' if outcome == 'over' else 'Menej'} ako {mk.line or 0}"
        return _label(base, outcome, sport, home, away) + " (riadny čas)"
    if mk.side:                             # góly len jedného tímu (prežije len totals, inak padá nižšie)
        who = (home if mk.side == "home" else away) or ("domácich" if mk.side == "home" else "hostí")
        if mk.family == "totals":
            return f"Počet gólov tímu {who}: {'Viac' if outcome == 'over' else 'Menej'} ako {mk.line or 0}"
    if mk.period == "sets":                 # volejbal: sety
        if mk.family == "ah":
            line = (mk.line or 0) if outcome == "home" else -(mk.line or 0)
            return f"Handicap setov: {team} {line:+.1f}"
        if mk.family == "totals":
            return f"Počet setov: {'Viac' if outcome == 'over' else 'Menej'} ako {mk.line or 0}"
    if mk.family in ("dnb_home", "dnb_away") and outcome in ("home", "away"):
        return f"Stávka bez remízy: {team} (pri remíze sa stávka vráti)"
    if outcome in DC_LABELS:
        return DC_LABELS[outcome] + (" – riadny čas" if mk.family.startswith("crossot_") else "")
    if mk.family.startswith("crossot_"):
        return f"{'Team1' if outcome == 'home' else 'Team2'} Win (vrátane predĺženia)"
    if mk.family == "ah":
        line = (mk.line or 0) if outcome == "home" else -(mk.line or 0)
        return f"Handicap v zápase: {team} {line:+.1f}"
    if mk.family == "totals":
        label = f"Počet gólov: {'Viac' if outcome == 'over' else 'Menej'} ako {mk.line or 0}"
        if sport == "icehockey":
            label += " – do rozhodnutia (vrátane predĺženia)"
        return label
    if sport == "soccer" and market == "h2h":
        return {"home": f"1 – Domáci: {home}", "draw": "X – Remíza", "away": f"2 – Hostia: {away}"}.get(outcome, outcome)
    label = OUTCOME_LABELS.get(outcome, outcome)
    if sport == "icehockey" and market == "h2h":
        label += " – do rozhodnutia (vrátane predĺženia a nájazdov)"
    if market == "h2h_regtime":
        label += " (riadny čas)"
    return label


SPORT_NAMES = {"soccer": "Futbal", "tennis": "Tenis", "icehockey": "Hokej", "tabletennis": "Stolný tenis",
               "volleyball": "Volejbal", "esports": "Esporty", "basketball": "Basketbal", "handball": "Hádzaná"}
DC_LABELS = {"1X": "1X (domáci/remíza)", "X2": "X2 (remíza/hostia)", "12": "12 (bez remízy)"}


def market_label(market: str) -> str:
    """Krátky názov trhu (panel, história, „ďalšie čiary“). Kľúč rozoberá markets.parse (WP3.2);
    kombinované trhy (cross_home…) nesú celý kľúč v family – slovníky zostávajú bez zmeny."""
    if combo_parts(market):
        return " + ".join(market_label(p) for p in combo_parts(market))
    if "=" in market:                # pokrytie osi: noha po nohe „kľúč=výsledok~…“
        return " + ".join(f"{market_label(k)} {_short_outcome(k, o)}"
                          for k, _, o in (p.rpartition("=") for p in market.split("~")))
    if "~" in market:                # pár čiar: horná noha (over/domáci) + dolná noha (under/hostia)
        upper, lower = market.split("~", 1)
        hi, lo = ("viac", "menej") if parse(upper).family == "totals" else ("domáci", "hostia")
        return f"{market_label(upper)} {hi} + {market_label(lower)} {lo}"
    mk = parse(market)
    if _generic(mk):
        return _generic_market(mk)
    base = format(replace(mk, period="match", unit="", side=""))   # trh bez predpôn ako kedysi rekurzia
    if mk.family == "h2h" and mk.period == "regtime":
        return "1X2 riadny čas"          # kľúč bez rt_ predpony – ako kedysi koniec reťazca
    if mk.period == "half1":
        return "1. polčas " + market_label(base)
    if mk.period == "regtime":
        return market_label(base) + " (riadny čas)"
    if mk.period == "set1":
        return "1. set víťaz"
    if mk.unit == "pts":
        return f"Body O/U {mk.line or 0}"
    if mk.period == "sets":
        return "Sety " + market_label(base)
    if mk.side:
        return ("Domáci " if mk.side == "home" else "Hostia ") + market_label(base)
    if mk.family.startswith("dnb_"):
        return {"dnb_home": "Bez remízy 1 vs X2", "dnb_away": "Bez remízy 2 vs 1X"}.get(market, market)
    if mk.family.startswith("crossot_"):
        return {"crossot_home": "1 (s predĺž.) vs X2", "crossot_away": "2 (s predĺž.) vs 1X"}[market]
    if mk.family.startswith("cross_"):
        return {"cross_home": "1 vs X2", "cross_away": "2 vs 1X", "cross_draw": "X vs 12"}[market]
    if mk.family == "totals":
        return f"O/U {mk.line or 0}"
    if mk.family == "ah":
        return f"AH {(mk.line or 0):+.1f}"
    return {"h2h": "1X2/víťaz", "h2h_regtime": "1X2 riadny čas", "btts": "Oba tímy dajú gól"}.get(market, market)


# Dôvody neistoty / neplatnosti po slovensky (D2, plán 8.3) – do správy operátorovi a do panelu
REASON_SK = {
    "ambiguous_event": "možno iný zápas (párovanie si nie isté)",
    "ambiguous_orientation": "neznáme poradie strán (možno prehodení domáci/hostia)",
    "override_conflict": "ručné rozhodnutie odporuje dátam",
    "price_inconsistent": "kurzy medzi stávkovkami nie sú konzistentné",
    "settlement_unverified": "pravidlá vyhodnotenia stávky neboli overené",
    "settlement_incompatible": "pravidlá vyhodnotenia stávky sa líšia",
    "distinct": "istý iný zápas",
    "same_family": "obe stávkovky sú jedna stávkovka",
    "stale": "kurz bez známeho veku / starý",
    "suspended": "kurz pozastavený",
    "duplicate_key": "trh sa mapuje na jeden kľúč dvakrát",
    "settlement_assumption": "zisk platí len za predpokladu o pravidlách vyhodnotenia",
    "reference_only": "stávkovka len na porovnanie (nie je na zozname legálnych webov ÚRHH)",
}
_BASIS_SK = {"strict": "herné plány stávkoviek výplatu potvrdzujú v každom výsledku",
             "conditional": "herné plány: zisk platí len za predpokladov",
             "unknown": "herný plán niektorej stávkovky nie je overený"}


def reason_sk(code: str) -> str:
    return REASON_SK.get(code) or settlement_rules.text(code) or code


def settlement_line(sb: Surebet) -> str:
    """Riadok o vyhodnotení stávky (D5, stage 1). „Overená arbitráž / zaručený zisk“ len pri verified."""
    if sb.settlement == "verified":
        return ("✅ <i>Overená arbitráž – pravidlá vyhodnotenia stávkoviek sú kompatibilné, "
                "zaručený zisk pri kurzoch z tipu.</i>")
    risks = " · ".join(reason_sk(r) for r in (sb.risks or []))
    # Dnes nič nie je verified (D5 stage 1) – každý potvrdený tip nesie krátke varovanie o vyhodnotení
    return ("⚠️ <i>Pravidlá vyhodnotenia neboli overené (odstúpenie, Skonto, predĺženie x riadny čas) – "
            "pri rozdielnych pravidlách stávkoviek zisk nemusí byť zaručený.</i>"
            + (f" Otvorené riziká: {html.escape(risks)}." if risks else "") + _basis_line(sb))


def _basis_line(sb: Surebet) -> str:
    """Posúdenie podľa herných plánov (settlement_rules) – nikdy netvrdí zaručený zisk."""
    basis = getattr(sb, "basis", "unknown")
    if basis not in _BASIS_SK:
        return ""
    assumptions = " · ".join(reason_sk(a) for a in (getattr(sb, "assumptions", None) or []))
    return f" <i>{_BASIS_SK[basis]}{html.escape(': ' + assumptions) if assumptions else ''}.</i>"


DAYS = ("po", "ut", "st", "št", "pi", "so", "ne")


def _local(dt) -> str:
    """Čas začiatku v našom časovom pásme, napr. 'so 8. 11. 18:00'."""
    from . import config
    try:
        from zoneinfo import ZoneInfo
        dt = dt.astimezone(ZoneInfo(config.TIMEZONE))
        return f"{DAYS[dt.weekday()]} {dt.day}. {dt.month}. {dt:%H:%M}"
    except Exception:  # noqa: BLE001 – chýbajúce pásmo v systéme
        return f"{dt:%d. %m. %H:%M} UTC"


# Poradie stávkoviek v správe – vždy rovnaké. Tipsport prvý: jediný sa dá do 1 min stornovať,
# takže sa podáva ako prvý (keď druhá strana nevyjde, Tipsport zrušíš).
BOOK_ORDER = ("TipsportCZ", "Bet365", "FortunaSK", "Pinnacle", "Orbit", "Stake")


def _ordered(legs):
    if len(legs) == 3 and {l.outcome for l in legs} == {"home", "draw", "away"}:
        return sorted(legs, key=lambda l: ("home", "draw", "away").index(l.outcome))
    def rank(l):
        return next((i for i, b in enumerate(BOOK_ORDER) if l.bookmaker.startswith(b)), len(BOOK_ORDER))
    return sorted(legs, key=lambda l: (rank(l), l.bookmaker))


def format_message(sb: Surebet, currency: str = "€", warn_above: float = 10.0) -> str:
    e = html.escape
    ev = sb.event
    lines = []
    if sb.profit_pct > warn_above:
        lines.append("⚠️ <b>Podozrivo vysoký zisk – over kurzy ručne, môže ísť o chybu!</b>")
    if ev.live:
        info = " · ".join(x for x in (ev.score, ev.clock) if x)
        lines += ["🔴 <b>LIVE surebet</b>" + (f" ({e(info)})" if info else "") + " – kurzy sa menia rýchlo, over pred stávkou!"]
    lines += [
        "💰 <b>New surebet found!</b>",
        f"<b>Profit:</b> {sb.profit_pct:.2f}%",
        f"<b>Sport:</b> {e(SPORT_NAMES.get(ev.sport, ev.sport.title()))}",
        f"<b>League:</b> {e(ev.league)}",
        f"<b>Event:</b> {e(ev.home)} - {e(ev.away)}",
        ("<b>Stav:</b> LIVE" if ev.live else f"<b>Začiatok:</b> {_local(ev.start)}"),
        "",
    ]
    for leg in _ordered(sb.legs):
        place = f' <a href="{e(leg.link)}">Zápas</a>' if leg.link else ""
        if leg.slip:
            place += (" ·" if place else "") + f' <a href="{e(leg.slip)}">🎫 Tiket</a>'

        age = ""
        if leg.updated:
            secs = max(0, int(time.time() - leg.updated))
            if ev.live:
                age = f" <i>(kurz starý {secs} s)</i>"
            else:
                mins = secs // 60
                age = f" <i>(kurz starý {mins} min{' ⚠️' if mins >= 15 else ''})</i>"
        name = "Tipsport" if leg.bookmaker in ("TipsportCZ", "TipsportSK") else leg.bookmaker   # .cz = .sk (overené)
        lines += [
            f"<b>{e(name)}:</b>{age}",
            f"▪️ {_book_label(_label(sb.market, leg.outcome, ev.sport, ev.home, ev.away), leg.bookmaker)} → {leg.price}",
            f"▪️ Stake: <code>{leg.stake:.2f}</code> {currency}{place}",
        ] + ([f"📍 <i>{e(leg.where)}</i>"] if getattr(leg, "where", None) else [])
    books = {l.bookmaker for l in sb.legs}
    if "Bet365" in books and len(books) > 1:       # Bet365 nemá storno (len cash out) a kurz sa mení najrýchlejšie
        lines += ["", "👉 <b>Najprv Bet365</b> (🎫 Tiket), až po prijatí stávky ostatné."]
    payout = min(l.stake * l.price for l in sb.legs)     # garantovaná výplata (aj po zaokrúhlení)
    lines += ["", f"Vklad spolu: {sb.total_stake:.2f} {currency} → výplata min. {payout:.2f} {currency}"
                  f" (zisk {payout - sb.total_stake:+.2f} {currency})"]
    lines.append(settlement_line(sb))      # stav vyhodnotenia stávky (D5 stage 1, WP1.8)
    return "\n".join(lines)


def format_others(others, currency: str = "€") -> str:
    """Ďalšie surebety na tom istom zápase – s kurzami, vkladmi a odkazmi na tiket (nielen trh a %)."""
    e = html.escape
    rows = []
    for sb in others:
        ev = sb.event
        parts = []
        for leg in _ordered(sb.legs):
            name = "Tipsport" if leg.bookmaker == "TipsportCZ" else leg.bookmaker
            lab = _book_label(_label(sb.market, leg.outcome, ev.sport, ev.home, ev.away), leg.bookmaker)
            link = f' <a href="{e(leg.slip)}">🎫 Tiket</a>' if leg.slip else (
                f' <a href="{e(leg.link)}">Zápas</a>' if leg.link else "")
            parts.append(f"{e(name)} {lab} → {leg.price} (<code>{leg.stake:.2f}</code> {currency}){link}")
        rows.append(f"• <b>{e(market_label(sb.market))} {sb.profit_pct:.2f}%</b>\n   " + "\n   ".join(parts))
    return "\n\n➕ <b>Ďalšie na tomto zápase:</b>\n" + "\n".join(rows) if rows else ""


TG_LIMIT = 4096


def fit_telegram(text: str, limit: int = TG_LIMIT) -> str:
    """Telegram odmietne správu nad 4096 znakov (aj obyčajný text) – tip by sa neposlal nikdy.
    Odstrihnúť celé bloky (oddelené prázdnym riadkom) od konca, aby ostalo platné HTML."""
    if len(text) <= limit:
        return text
    blocks = text.split("\n\n")
    while len(blocks) > 1 and len("\n\n".join(blocks)) + 4 > limit:
        blocks.pop()
    out = "\n\n".join(blocks)
    return out + "\n\n…" if len(out) + 3 <= limit else out[:limit - 1] + "…"


def _calc_markup(chat_id, token: str = ""):
    from .telegram_calc import markup
    return markup(chat_id, token)


def telegram_retry_after(response: requests.Response, *, default: int = 3) -> int:
    """Neskracuj pokyn servera. Ak sa nezmestí do limitu, volajúci musí pokus ukončiť."""
    delays = []
    header = (getattr(response, "headers", None) or {}).get("Retry-After")
    if isinstance(header, str):
        try:
            if header.strip().isdecimal():
                delays.append(int(header))
            else:
                from .ingestion.transport.http import retry_after
                seconds = retry_after(header, time.time())
                if seconds is not None:
                    delays.append(math.ceil(seconds))
        except (ValueError, OverflowError, OSError):
            pass  # neplatný dátum alebo číslo; hodnotu hlavičky nelogovať
    try:
        raw = (response.json().get("parameters") or {}).get("retry_after")
        if raw is not None:
            if isinstance(raw, str):
                raw = int(raw) if raw.strip().isdecimal() else float(raw)
            if type(raw) not in (int, float) or raw < 0:
                raise ValueError
            delays.append(math.ceil(raw))  # NaN a nekonečno vyvolajú ValueError alebo OverflowError
    except (AttributeError, TypeError, ValueError, OverflowError, RecursionError) as exc:
        log.warning("Telegram HTTP 429: neplatný retry_after (%s)", error_category(exc))
    return max(delays, default=default)


# Koniec čakania po HTTP 429 podľa (ID bota, chat); spoločný pre všetky inštancie, vlákna a kalkulačku v procese.
_RETRY_AT: dict[tuple[str, str], float] = {}
_RETRY_LOCK = threading.Lock()
SEND_WAIT_SEC = 30                              # najdlhšie čakanie na súbežné odoslanie do toho istého chatu
SEND_ROUNDS = 10                                # koľkokrát smie súbežné odoslanie vynútiť nové overenie


class TelegramLimited(Exception):
    """Do chatu sa v povolenom čase nedá písať; nič sa neodoslalo."""


class _SendGate:
    __slots__ = ("lock", "sent", "users")

    def __init__(self):
        self.lock, self.sent, self.users = threading.Lock(), 0, 0


_SEND_GATES: dict[tuple[str, str], _SendGate] = {}


@contextmanager
def _send_gate(key: tuple[str, str]):
    """Spoločný zámok chatu; s posledným odosielateľom zanikne, aby zoznam nerástol s počtom chatov."""
    with _RETRY_LOCK:
        gate = _SEND_GATES.setdefault(key, _SendGate())
        gate.users += 1
    try:
        yield gate
    finally:
        with _RETRY_LOCK:
            gate.users -= 1
            if not gate.users:
                _SEND_GATES.pop(key, None)


def _retry_key(token: str, chat_id) -> tuple[str, str]:
    return str(token).split(":")[0], str(chat_id)


def telegram_rate_limited(token: str, chat_id, response: requests.Response, *, default: int = 3) -> None:
    """Zapíše čakanie z HTTP 429. Prebiehajúce dlhšie čakanie neskracuje."""
    delay = min(telegram_retry_after(response, default=default), 10 ** 9)   # obrovské celé číslo sa nezmestí do float
    key = _retry_key(token, chat_id)
    with _RETRY_LOCK:
        now = time.monotonic()
        for old in [k for k, until in _RETRY_AT.items() if until <= now]:
            del _RETRY_AT[old]
        _RETRY_AT[key] = max(_RETRY_AT.get(key, 0.0), now + delay)


def telegram_wait(token: str, chat_id, budget: float) -> bool:
    """Počká, kým smie bot znova písať do chatu. Ak by čakanie presiahlo `budget` sekúnd, vráti False."""
    return _wait_until(_retry_key(token, chat_id), time.monotonic() + budget)


def _wait_until(key: tuple[str, str], limit: float) -> bool:
    while True:                                 # iné vlákno môže čakanie medzitým predĺžiť
        with _RETRY_LOCK:
            until = _RETRY_AT.get(key, 0.0)
        now = time.monotonic()
        if until <= now:
            return True
        if until > limit:
            return False
        time.sleep(until - now)


def telegram_send(token: str, chat_id, budget: float, post, *, allowed=None, default: int = 3):
    """Zavolá `post()` mimo čakania po HTTP 429; do jedného chatu odosiela naraz len jedno vlákno.
    Vráti odpoveď, None pri zamietnutí cez `allowed`, alebo vyvolá TelegramLimited.
    `allowed` beží mimo zámku, aby nemohlo uviaznuť. Ak sa počas neho alebo počas čakania na zámok
    zmenilo okno alebo prebehlo iné odoslanie, všetko sa overí znova.
    Čakanie na zámok má jeden spoločný limit pre všetky kolá."""
    key = _retry_key(token, chat_id)
    start = time.monotonic()
    limit, lock_limit = start + budget, start + max(budget, SEND_WAIT_SEC)
    with _send_gate(key) as gate:
        for _ in range(SEND_ROUNDS):
            seen = gate.sent
            if not _wait_until(key, limit):
                raise TelegramLimited
            if allowed is not None and not allowed():
                return None
            if not gate.lock.acquire(timeout=max(0, lock_limit - time.monotonic())):
                raise TelegramLimited
            try:
                with _RETRY_LOCK:
                    limited = _RETRY_AT.get(key, 0.0) > time.monotonic()
                if limited or (allowed is not None and gate.sent != seen):
                    continue
                try:
                    response = post()
                finally:
                    gate.sent += 1
                if not response.ok and response.status_code == 429:
                    telegram_rate_limited(token, chat_id, response, default=default)
                return response
            finally:
                gate.lock.release()
    raise TelegramLimited


class TelegramNotifier:
    def __init__(self, token: str, chat_id: str):
        self.url = f"https://api.telegram.org/bot{token}/sendMessage"
        self.chat_id = chat_id
        self.token = token
        self.bot = str(token).split(":")[0]                 # ID bota (úpravy správ smie len ten, čo ich poslal)
        from . import config
        self.calc_button = bool(config.TELEGRAM_VKLAD)      # tlačidlo „🧮 Môj vklad“ (aj pri úprave správy, inak zmizne)

    def edit(self, message_id: int, text: str, *, allowed=None) -> bool:
        """Prepíše už odoslanú správu (bez nového upozornenia na mobile)."""
        return bool(self.send(text, message_id=message_id, allowed=allowed))

    def send(self, text: str, message_id: int | None = None, markup: dict | None = None, *, allowed=None):
        """Pošle (alebo s message_id prepíše) správu; pri chybe formátovania skúsi obyčajný text.
        markup = vlastná inline klávesnica (revízne tlačidlá, 8.7) – len pri novej správe.
        Vráti ID správy (číslo), ak ju Telegram prijal, inak False."""
        import re
        text = fit_telegram(text)
        url = self.url.replace("/sendMessage", "/editMessageText") if message_id else self.url
        extra = {"message_id": message_id} if message_id else {}

        def ready() -> bool:
            nonlocal markup
            markup = markup or ({"reply_markup": _calc_markup(self.chat_id, getattr(self, "token", ""))}
                                if getattr(self, "calc_button", False) else {})
            return allowed is None or allowed()

        for payload in ({"text": text, "parse_mode": "HTML"},
                        {"text": html.unescape(re.sub(r"<[^>]+>", "", text))}):
            # Cena alebo identita sa počas čakania po 429 môže zmeniť.
            for attempt in range(3):
                try:
                    r = telegram_send(self.token, self.chat_id, 30, lambda: requests.post(
                        url, json={"chat_id": self.chat_id, "disable_web_page_preview": True,
                                   **extra, **markup, **payload}, timeout=15), allowed=ready)
                except TelegramLimited:
                    log.warning("Telegram HTTP 429: čakanie prekračuje limit doručenia")
                    return False
                except requests.RequestException as ex:
                    # RequestException can include the complete bot URL.
                    log.error("Telegram nedostupný: %s", error_category(ex))
                    time.sleep(2)
                    continue
                if r is None:
                    return False
                if r.ok:
                    try:
                        return (r.json().get("result") or {}).get("message_id") or True
                    except ValueError:
                        return True
                if r.status_code == 429:               # Telegram limit – ďalší pokus počká, koľko povie
                    continue
                if message_id and "not modified" in r.text:
                    return True                         # rovnaký text – nič sa nezmenilo
                log.error("Telegram odmietol správu (HTTP %s)", r.status_code if type(r.status_code) is int else "–")
                break                                   # skús jednoduchý text
        return False

def send_checked(notifier, text: str, allowed, message_id=None):
    """Neopakuj doručenie už neplatného tipu ani po zlyhaní úpravy."""
    send = notifier.edit if message_id else notifier.send
    args = (message_id, text) if message_id else (text,)
    if isinstance(notifier, TelegramNotifier):
        return send(*args, allowed=allowed)
    return send(*args) if allowed() else False



class ConsoleNotifier:
    def edit(self, message_id, text: str) -> bool:
        print("[ÚPRAVA správy]")
        return self.send(text)

    def send(self, text: str, message_id=None, markup=None) -> bool:
        import re
        print(re.sub(r"<[^>]+>", "", html.unescape(text)))
        print("-" * 50)
        return True


def format_alt(sb: Surebet, title: str, currency: str = "€") -> str:
    """Krátky riadok s inou kombináciou stávkoviek (záloha / lepšia mimo mojich stávkoviek)."""
    e = html.escape
    ev = sb.event
    legs = []
    for l in _ordered(sb.legs):
        name = "Tipsport" if l.bookmaker in ("TipsportCZ", "TipsportSK") else l.bookmaker
        link = f' <a href="{e(l.link)}">↗</a>' if l.link else ""
        legs.append(f"▪️ {e(name)}: {_book_label(_label(sb.market, l.outcome, ev.sport, ev.home, ev.away), l.bookmaker)}"
                    f" → {l.price} · <code>{l.stake:.2f}</code> {currency}{link}")
    return f"<b>{title}: {sb.profit_pct:.2f}%</b>\n" + "\n".join(legs)


def format_provisional(sb: Surebet, currency: str = "€") -> str:
    """Matematická príležitosť s overenou identitou, ale bez potvrdeného vyhodnotenia."""
    e = html.escape
    ev = sb.event
    lines = ["⚠️ <b>NEOVERENÉ VYHODNOTENIE – iba matematická príležitosť</b>"]
    lines.append(f"{e(SPORT_NAMES.get(ev.sport, ev.sport.title()))} · {e(ev.league or 'súťaž nespárovaná')}")
    start = f"{ev.start:%d.%m %H:%M}" if ev.start else ""
    lines.append(f"{e(ev.home)} – {e(ev.away)} · {start}" + (" · LIVE" if ev.live else ""))
    reasons = [reason_sk(r) for r in (sb.reasons or [])]
    if reasons:
        lines.append("Prečo neisté: " + "; ".join(e(r) for r in reasons))
    lines.append(f"Trh: {e(market_label(sb.market))}")
    for leg in _ordered(sb.legs):
        name = "Tipsport" if leg.bookmaker in ("TipsportCZ", "TipsportSK") else leg.bookmaker
        lines.append(f"▪️ {e(name)}: {_book_label(_label(sb.market, leg.outcome, ev.sport, ev.home, ev.away), leg.bookmaker)}"
                     f" → {leg.price} · <code>{leg.stake:.2f}</code> {currency}")
    lines.append(f"Matematická marža {sb.profit_pct:.2f} % – <b>nestávkuj bez overenia pravidiel trhu</b>.")
    return "\n".join(lines)
