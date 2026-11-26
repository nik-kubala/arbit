"""Bet365 -> kontrakt zbernej vrstvy: každý zápas, trh a výsledok; význam len tam, kde je doložený.

Čisté funkcie bez siete a hodín. Do kontraktu ide VŠETKO, čo stávkovka poslala. `Semantics` dostane trh
iba vtedy, keď sedí overené pravidlo aj presná sada výsledkov; inak `semantics=None` + dôvod v `note`.
Kľúče arbitrážneho enginu vznikajú výhradne v spoločnej zbernej vrstve.

Identita zápasu sa berie len z poľa, ktoré ju nesie: `FI`/`OI` na riadku udalosti (`EV`), na riadku dvojice
účastníkov (`PA` s časom začiatku `BC`) alebo na skupine zápasu (`MG SY=sgh`). Telo bez takej identity
(menu, zoznam bez udalostí, patch rámca) vráti prázdny zoznam – nič sa nedomýšľa. V zložených tabuľkách
(`MG SY=fk`) je `FI` len stĺpec riadku, preto má pri väzbe výsledku na zápas prednosť `OI`.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from ...ingestion.contract import (MATCH, OPEN, REGULATION, SUSPENDED, WINNER, Fixture, Market, Selection,
                                   Semantics)
from .zap import parse_records

SPORTS: dict[str, str] = {"1": "soccer", "13": "tennis", "17": "icehockey", "18": "basketball",
                          "78": "handball", "91": "volleyball", "92": "tabletennis", "151": "esports"}
MAX_AGE = 30.0


@dataclass(frozen=True)
class Rule:
    semantics: Semantics
    roles: Mapping[str, str] | None
    evidence: str


_SOCCER = "help.bet365.com/s/en/sportsrules/soccer/result-event-half-time"
RULES: dict[tuple[str, str], Rule] = {
    ("1", "40"): Rule(Semantics(WINNER, 3, MATCH, REGULATION), {"1": "home", "x": "draw", "2": "away"},
                      f"{_SOCCER}: 1X2 po riadnom hracom čase, predĺženie sa nepočíta"),
}
COMPETITIONS: dict[str, str] = {
    "UEFA-NAT-LGE-A": "Liga národov UEFA A (záznam /coupon, EV.CC)",
}
KNOWN_UNMAPPED: dict[str, str] = {
    "4001": "rovnaký trh 1X2 v inej cenovej hladine (Enhanced Prices); klasifikovať by znamenalo duplicitný kľúč",
    "43": "presné skóre – vyhodnotenie neoverené",
    "10540": "presné skóre 1. polčasu – vyhodnotenie neoverené",
    "177816": "rozsah gólov zápasu – vyhodnotenie neoverené",
    "177817": "rozsah gólov tímu – vyhodnotenie neoverené",
    "177819": "rozsah gólov 1. polčasu – vyhodnotenie neoverené",
    "177820": "rozsah gólov 2. polčasu – vyhodnotenie neoverené",
    "177821": "výsledok/rozsah gólov – vyhodnotenie neoverené",
    "177822": "dvojitá šanca/rozsah gólov – vyhodnotenie neoverené",
    "972": "hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené",
    "1530": "hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené",
    "973": "hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené",
    "981": "góly Over/Under: stĺpce Over a Under sú samostatné trhy jednej ponuky; vyhodnotenie (90 min / "
           "predĺženie) bet365 pre tento typ v repozitári doložené nie je",
    "10202": "alternatívne góly: viac samostatných čiar v jednom stĺpci; ani jedna čiara nie je samostatný trh",
    "10150": "oba tímy skórujú: vyhodnotenie pre bet365 nie je v repozitári doložené (rules dôkaz "
             "pokrýva len výsledok zápasu typu 40)",
    "10114": "dvojitá šanca: kódy N2 1X/X2/12 sú v zázname, ale trh je v snímke /partial bez viazania na "
             "súťaž (EV bez CC) a bez účastníkov; vyhodnotenie bez súťaže nemožno doložiť",
    "10544": "stávka bez remízy: roly domáci/hostia niesú v riadkoch kódované (N2 chýba) a vklad-pri-remíze "
             "pravidlo bet365 nie je v repozitári doložené",
    "171": "handicap výsledok: tri samostatné stĺpce (domáci/remíza/hostia) s HD čiarami; konvencia čiary "
           "remízového stĺpca nie je záznamom doložená a stĺpce treba spájať do jedného trhu",
    "10204": "alternatívny handicap výsledok: viac čiar na stĺpec a rovnaký nedoložený tvar ako typ 171",
    "178002": "handicap 2 možnosti: samostatné stĺpce tímov s rôznymi čiarami; zrkadlová čiara jedného "
              "trhu nie je záznamom doložená",
    "178004": "handicap 1. polčas 2 možnosti: rovnaký nedoložený stĺpcový tvar ako typ 178002",
    "1777": "futbal LIVE: výsledok zápasu; riadky nenesú kódy výsledkov (N2) – kódy 1/X/2 sú len v registri "
            "`CL.MR` – a záznam nemá pole obdobia ani rozsahu, preto roly ani 90 minút nemožno doložiť",
    "1778": "futbal LIVE: riadky nenesú kódy výsledkov a názov sa mení s aktuálnym skóre („7. gól“); "
            "v registrovaných dátach sa ten istý typ vyskytuje vo viacerých skupinách `MR`",
}
UNVERIFIED = "typ trhu nie je overený"
ANNOUNCED = "stávkovka trh ohlásila, ale neposlala k nemu výsledky (doplní sa v /partial)"


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _fixture_id(value: Any) -> str | None:
    text = _text(value)
    return text if text and text != "0" else None


def _stamp(value: Any) -> float | None:
    """„YYYYMMDDHHMMSS“ z poľa `BC` (UTC podľa stávkovky). `TU` je len čas rámca, nie začiatok zápasu."""
    text = _text(value)
    if len(text) != 14 or not text.isdigit():
        return None
    try:
        return datetime(int(text[:4]), int(text[4:6]), int(text[6:8]), int(text[8:10]), int(text[10:12]),
                        int(text[12:]), tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def _status(value: Any) -> str:
    """`SU` = 0 otvorené, 1 pozastavené; neznáma hodnota = pozastavené."""
    text = _text(value)
    if text == "0":
        return OPEN
    return SUSPENDED if text else OPEN


def decimal_price(raw: Mapping[str, Any] | str) -> float | None:
    """„21/50“ -> desatinný kurz 1.42; „0/0“, prázdna a nezmyselná hodnota = kurz nie je v ponuke.

    Jediný zdroj ceny je `OD` (zlomok). `DO` sa v záznamoch vyskytuje len na riadkoch PM snímok
    (tie mapovanie nevidí – hub volá túto funkciu priamo) a vždy s `OD` súhlasí, preto sa nepoužíva.
    """
    text = _text(raw.get("OD")) if isinstance(raw, Mapping) else _text(raw)
    left, sep, right = text.partition("/")
    if not sep or not left.isdigit() or not right.isdigit() or int(right) == 0:
        return None
    price = int(left) / int(right) + 1.0
    return price if price > 1.0 and math.isfinite(price) else None


def classify(sport_id, raw):
    """-> (význam, ID výsledku -> rola, dôvod chýbajúceho významu). Pri každej pochybnosti vráť dôvod.

    `raw` = natívny trh: `type_id`, `competition`, `rows` (už bez placeholderov) a `reported`
    (stávkovka trh ohlásila bez výsledkov).
    """
    type_id = _text(raw.get("type_id"))
    if raw.get("co", {}).get("BI"):
        return None, {}, "kombinovaná ponuka alebo jej zložka; samostatné vyhodnotenie nie je doložené"
    if raw.get("reported"):
        return None, {}, ANNOUNCED
    rule = RULES.get((_text(sport_id), type_id))
    if rule is None:
        return None, {}, KNOWN_UNMAPPED.get(type_id, UNVERIFIED)
    if _text(raw.get("competition")) not in COMPETITIONS:
        return None, {}, f"súťaž {_text(raw.get('competition')) or '—'} nemá doložené vyhodnotenie výsledku"
    codes = [_text(row.get("N2")).casefold() for row in raw.get("rows", ())]
    if len(codes) != rule.semantics.way or set(codes) != set(rule.roles or {}):
        return None, {}, f"výsledky {codes or '—'} nezodpovedajú {rule.semantics.way} výsledkom typu {type_id}"
    return rule.semantics, {code: rule.roles[code] for code in codes}, None


def selection(raw, role, names=None, inherited=None):
    """Kurz mimo ponuky: price=None alebo status SUSPENDED; pôvodné hodnoty ostanú v `extra`.

    `names` = mená z placeholderov `PC<ID>` (stávkovka ich posiela v samostatnom riadku tabuľky),
    `inherited` = `SU` z nadradeného `MA`/`MG`, keď ho riadok sám neuvádza.
    """
    ident = _text(raw.get("ID") or raw.get("BI"))
    name = _text(raw.get("NA")) or (names or {}).get(ident) or _text(raw.get("N2")) or _text(raw.get("HD"))
    status = SUSPENDED if _status(inherited) != OPEN else _status(raw.get("SU"))
    return Selection(ident, name, decimal_price(raw), status, role, {"native": dict(raw)})


def market(fixture_raw, raw, observed_at, transport):
    """Jeden trh: ID, názov, natívny typ, stav; význam z classify().

    `raw` = stĺpec tabuľky stávkovky (`mg`, `ma`, `co`, `rows`, `type_id`, `name`, `line`, `su`, `names`).
    Opakovaná ponuka v tom istom trhu (napr. dve CO skupiny) sa berie raz.
    """
    semantics, roles, reason = classify(fixture_raw.get("sport_raw"), raw)
    selections, seen = [], set()
    for row in raw.get("rows", ()):
        ident = _text(row.get("ID") or row.get("BI"))
        if ident in seen:
            continue
        seen.add(ident)
        code = _text(row.get("N2")).casefold()
        selections.append(selection(row, roles.get(code) if semantics else None, raw.get("names"), raw.get("su")))
    status = SUSPENDED if selections and all(s.status == SUSPENDED for s in selections) else OPEN
    extra = {"native": {key: dict(value) for key, value in (("mg", raw.get("mg")), ("ma", raw.get("ma")),
                                                             ("co", raw.get("co"))) if value}}
    if raw.get("combined"):
        extra["native"]["components"] = [dict(row) for row in raw.get("components", ())]
    if raw.get("line"):
        extra["line_raw"] = raw["line"]
    return Market(_text(raw.get("market_id")), _text(raw.get("name")), tuple(selections),
                  _text(raw.get("type_id")) or None, status, semantics,
                  None if semantics else (reason or UNVERIFIED), observed_at, None, transport, None, None, extra)


def fixture(raw, markets, *, live, confirmed_at, max_age, complete, observed_at, transport):
    """`confirmed_at` = kedy zdroj naposledy potvrdil, že stav platí (čas odpovede/rámca, nie čas mapovania).
    `max_age` = ako dlho potom smie scanner kurzy použiť. `complete=False`, ak `markets` nie je celý zoznam
    trhov zápasu. `declared_markets` vyplň, ak stávkovka počet trhov sama uvádza.
    """
    built = tuple(market(raw, item, observed_at, transport) for item in markets)
    return Fixture(_text(raw.get("id")), _text(raw.get("name")), _text(raw.get("sport_raw")), confirmed_at,
                   max_age, built, raw.get("sport"), _text(raw.get("competition")), raw.get("competition_id"),
                   raw.get("home"), raw.get("away"), raw.get("start"), live, raw.get("status", OPEN), complete, None,
                   observed_at, None, None, raw.get("score"), None, dict(raw.get("extra") or {}))


def _contexts(rows):
    """Riadok + kontext, ktorý mu v ZAP strome patrí (posledný `CL`/`EV`/`MG`/`MA`/`CO` nad ním)."""
    cl: Mapping[str, Any] = {}
    ev: Mapping[str, Any] = {}
    mg: Mapping[str, Any] = {}
    ma: Mapping[str, Any] = {}
    co: Mapping[str, Any] = {}
    for kind, row in rows:
        if kind == "CL":
            cl, ev, mg, ma, co = row, {}, {}, {}, {}
        elif kind == "EV":
            ev, mg, ma, co = row, {}, {}, {}
        elif kind == "MG":
            mg, ma, co = row, {}, {}
        elif kind == "MA":
            ma, co = row, {}
        elif kind == "CO":
            co = row
        yield kind, row, (cl, ev, mg, ma, co)


def _is_result(row):
    """Riadok, ktorý je ponukou výsledku: má ID a nie je to placeholder dvojice/hrača (`PC…`).

    Placeholdery nesú len mená (hráči, dvojice tímov) alebo čiaru trhu, ponuka to nie je.
    """
    ident = _text(row.get("ID") or row.get("BI"))
    return bool(ident) and not ident.startswith("PC")


def _columns(items):
    """Stĺpce trhov = výsledky pod tou istou skupinou (`MG` blok, `MA` riadok, `CO` skupina, typ v riadku).

    `MA.ID` sa v jednom tele opakuje a môže byť prázdne, preto je stĺpec daný svojím miestom v tabuľke.
    """
    columns: list[dict] = []
    lookup: dict[tuple, dict] = {}
    blocks: list[tuple[Mapping[str, Any], list[dict]]] = []
    combos: dict[int, dict] = {}
    for kind, row, (cl, ev, mg, ma, co) in items:
        if kind == "MG":
            blocks.append((row, []))
        elif kind == "PA" or (kind == "CO" and row.get("BI") and row.get("OD")):
            key = (id(mg), id(ma), id(co), _text(row.get("MA")), kind)
            column = lookup.get(key)
            if column is None:
                column = lookup[key] = {"cl": cl, "ev": ev, "mg": mg, "ma": ma, "co": co, "rows": [],
                                       "combined": kind == "CO", "components": []}
                columns.append(column)
                if blocks:
                    blocks[-1][1].append(column)
            column["rows"].append(row)
            if kind == "CO":
                combos[id(co)] = column
            elif id(co) in combos:
                combos[id(co)]["components"].append(row)
    return columns, blocks


def _offer_key(row, mg, ma, ev):
    """ID zápasu, na ktorý sa výsledok viaže. `OI` je id ponuky a sedí na zápas; `FI` v zložených
    tabuľkách (Total, Money Line) býva len stĺpec, preto má `OI` prednosť."""
    for value in (row.get("OI"), row.get("FI"), mg.get("OI"), mg.get("FI"), ma.get("OI"), ma.get("FI"),
                  ev.get("OI"), ev.get("FI")):
        found = _fixture_id(value)
        if found:
            return found
    return None


def _event_anchor(row, cl):
    """Zapas z riadku udalosti (`EV`): ID, sutaz, zaciatok; ucastnikov doplni `TE`/`N2`/`N3`."""
    ident = _fixture_id(row.get("FI") or row.get("OI"))
    if ident is None:
        return None
    alias = _fixture_id(row.get("OI"))
    sport_raw = _text(cl.get("ID")) or _text(row.get("CL"))
    return {"id": ident, "aliases": [alias] if alias else [], "name": _text(row.get("NA")),
            "home": _text(row.get("N2")) or None, "away": _text(row.get("N3")) or None,
            "start": _stamp(row.get("BC")),
            "competition": _text(row.get("CC")) or _text(row.get("CT")) or _text(row.get("L3")),
            "competition_id": _text(row.get("CC")) or _text(row.get("L3")) or None, "sport_raw": sport_raw,
            "sport": SPORTS.get(sport_raw), "score": _text(row.get("SS")) or None,
            "live": bool(_text(row.get("SS")) or _text(row.get("TU"))),
            "status": _status(row.get("SU")), "extra": {"identity": "EV", "native": dict(row)}}


def _participants_anchor(row, mg, ev, cl):
    """Zapas z riadku dvojice ucastnikov (`PA` s menami a casom `BC`) - tak hlasi hokej a splashpody."""
    if not (_text(row.get("BC")) and _text(row.get("NA")) and _text(row.get("N2"))):
        return None
    ident = _fixture_id(row.get("FI") or row.get("OI"))
    if ident is None:
        return None
    sport_raw = _text(row.get("CL")) or _text(cl.get("ID")) or _text(mg.get("CL")) or _text(ev.get("CL"))
    home, away = _text(row.get("NA")) or None, _text(row.get("N2")) or None
    if " @ " in _text(row.get("FD")):
        home, away = away, home
    return {"id": ident, "aliases": [],
            "name": _text(row.get("FD")) or f"{_text(row.get('NA'))} - {_text(row.get('N2'))}",
            "home": home, "away": away,
            "start": _stamp(row.get("BC")),
            "competition": _text(row.get("L3")) or _text(mg.get("NA")) or _text(mg.get("L3")),
            "competition_id": _text(row.get("L3")) or _text(mg.get("L3")) or None, "sport_raw": sport_raw,
            "sport": SPORTS.get(sport_raw), "score": None, "live": False, "extra": {"identity": "PA"}}


def _group_anchor(row, ev, cl):
    """Zapas zo skupiny zapasu (`MG` s `FI`): nazov skupiny nesie oba timy (`A @ B` / `A vs B`)."""
    ident = _fixture_id(row.get("FI"))
    if ident is None:
        return None
    name = _text(row.get("NA"))
    for token in (" @ ", " vs "):
        if token in name:
            home, away = name.split(token, 1)
            if token == " @ ":
                home, away = away, home
            break
    else:
        home, away = None, None
    sport_raw = _text(row.get("CL")) or _text(cl.get("ID")) or _text(ev.get("CL"))
    return {"id": ident, "aliases": [], "name": name, "home": home, "away": away,
            "start": _stamp(row.get("BC")),
            "competition": _text(row.get("L3")) or name, "competition_id": _text(row.get("L3")) or None,
            "sport_raw": sport_raw, "sport": SPORTS.get(sport_raw), "score": None, "live": False,
            "extra": {"identity": "MG"}}


def _remember(fixtures, aliases, anchor):
    """Zapas si pamataj raz; dalsi vyskyt doplni, co prvy nemal (nazov, ucastnici, zaciatok)."""
    for alias in anchor["aliases"]:
        if alias != anchor["id"] and alias not in fixtures:
            aliases[alias] = anchor["id"]
    known = fixtures.get(anchor["id"])
    if known is None:
        fixtures[anchor["id"]] = anchor
        return
    for field in ("name", "home", "away", "start", "competition", "competition_id", "sport_raw", "sport",
                  "score"):
        if not known.get(field) and anchor.get(field):
            known[field] = anchor[field]
    known["live"] = known["live"] or anchor["live"]


def _type_of(ma, co, first, mg):
    """Typ trhu: kandidati z riadkov, prednost ma ciselna hodnota (M170240/170240 = instancia vs typ).

    `CN` (pocet stlpcov) deklaruje iba hlavicka trhu, preto je `MA.ID` typom len s nou: hlavicky stlpcov
    (`MA` s ciselnym ID a bez `CN`, napr. `ID=1;NA=Singapur`) su mena vysledkov, nie typy. Snimka InPlay
    `MG` nema, takze bez tohto pravidla sa natívny typ trhu stratil.
    """
    values = [_text(ma.get("MA")), _text(co.get("MA")), _text(first.get("MA")), _text(mg.get("MA")),
              _text(mg.get("ID")), _text(ma.get("ID")) if _text(ma.get("CN")) else ""]
    return next((value for value in values if value.isdigit()), next((v for v in values if v), ""))


def _column_market(column, rows, ordinal):
    """Trh zo stlpca: typ (typ trhu v riadku vysledku, inak `MG`), nazov a ciara z hlavicky stlpca."""
    mg, ma, co = column["mg"], column["ma"], column["co"]
    first = rows[0]
    type_id = _type_of(ma, co, first, mg)
    names = [name for name in (_text(mg.get("NA")), _text(ma.get("NA")), _text(co.get("NA"))) if name]
    header = next((row for row in column["rows"] if not _text(row.get("ID")) and _text(row.get("NA"))), None)
    ev = column["ev"]
    names_by_id = column.get("names")
    if column.get("combined"):
        names_by_id = {_text(co.get("BI")): " + ".join(_text(row.get("NA")) for row in column["components"])}
    return {"market_id": f"{type_id}#{ordinal}", "type_id": type_id, "name": " | ".join(names),
            "competition": _text(ev.get("CC")) or _text(ev.get("CT")) or _text(ev.get("L3")) or _text(mg.get("L3")),
            "line": _text(header.get("NA")) if header else "",
            "su": "1" if any(_status(parent.get("SU")) != OPEN for parent in (ev, mg, ma, co)) else "0",
            "rows": rows, "mg": mg, "ma": ma, "co": co, "names": names_by_id,
            "combined": column.get("combined", False), "components": column.get("components", ())}


def _implicit_fixture(ident, column):
    """Zapas, ktory telo pomenuva len polom `FI` na svojich riadkoch (snimka /partial nesie len trhy).

    Chyba mu vsetko, co v takej snimke nie je (nazov, ucastnici, zaciatok) - nedomysla sa.
    """
    ev, cl = column["ev"], column["cl"]
    sport_raw = _text(cl.get("ID")) or _text(ev.get("CL"))
    return {"id": ident, "aliases": [], "name": "", "home": None, "away": None, "start": None,
            "competition": _text(ev.get("CC")) or _text(ev.get("CT")) or _text(ev.get("L3")) or _text(cl.get("L3")),
            "competition_id": _text(ev.get("CC")) or _text(ev.get("L3")) or None, "sport_raw": sport_raw,
            "sport": SPORTS.get(sport_raw), "score": None, "live": False,
            "extra": {"identity": "FI riadkov snimky"}}


def map_snapshot(body, confirmed_at, *, transport="http", path=""):
    """Nativne telo snimky -> zapasy s trhmi. Prazdny zoznam = telo nema dolozene identitu zapasu.

    `confirmed_at` = cas prijatia (odpoved HTTP / ramec snimky), `transport` = odkial telo je;
    `path` len hovori volajucemu, odkial snimka je - mapovanie z neho nic nevyvodzuje.
    """
    items = list(_contexts(parse_records(body)))
    columns, blocks = _columns(items)
    fixtures: dict[str, dict] = {}
    aliases: dict[str, str] = {}
    teams: dict[str, list[tuple[float, str]]] = {}
    names: dict[str, str] = {}
    for kind, row, (cl, ev, mg, ma, co) in items:
        anchor = None
        if kind == "EV":
            anchor = _event_anchor(row, cl)
        elif kind == "PA":
            anchor = _participants_anchor(row, mg, ev, cl)
            ident = _text(row.get("ID"))
            if ident.startswith("PC") and _text(row.get("NA")):
                names[ident[2:]] = _text(row.get("NA"))
        elif kind == "MG":
            anchor = _group_anchor(row, ev, cl)
        elif kind == "TE" and _fixture_id(ev.get("FI")):
            order = _text(row.get("OR"))
            teams.setdefault(ev["FI"], []).append((float(order) if order.isdigit() else 0.0,
                                                    _text(row.get("NA"))))
        if anchor:
            _remember(fixtures, aliases, anchor)
    pending: dict[str, list[dict]] = {}
    for column in columns:
        column["names"] = names
        grouped: dict[str, list] = {}
        for row in column["rows"]:
            if not _is_result(row):
                continue
            key = _offer_key(row, column["mg"], column["ma"], column["ev"])
            ident = aliases.get(key, key) if key else None
            if ident not in fixtures:
                if ident is None:
                    continue
                fixtures[ident] = _implicit_fixture(ident, column)
            grouped.setdefault(ident, []).append(row)
        for ident, rows in grouped.items():
            column["used"] = True
            pending.setdefault(ident, []).append(_column_market(column, rows, len(pending.get(ident, ()))))
    for row, own in blocks:
        # Trh, ktory stavkovka ohlasila (ma typ aj nazov) a neposlala k nemu vysledky, zapiseme bez vysledkov.
        if len(fixtures) != 1 or any(column.get("used") for column in own):
            continue
        if not (_text(row.get("ID")).isdigit() and _text(row.get("NA"))):
            continue
        ident = next(iter(fixtures))
        pending.setdefault(ident, []).append(
            {"market_id": f"{row['ID']}#{len(pending[ident])}", "type_id": _text(row.get("ID")),
             "name": _text(row.get("NA")), "competition": _text(fixtures[ident].get("competition")),
             "reported": True, "su": _text(row.get("SU")), "rows": [], "mg": row, "ma": {}, "co": {}})
    out = []
    for ident, anchor in fixtures.items():
        markets = pending.get(ident)
        if not markets:
            continue
        ordered = [name for _, name in sorted(teams.get(ident, ())) if name]
        if len(ordered) >= 2:
            anchor["home"], anchor["away"] = ordered[0], ordered[1]
        # Stavkovka nikde neuvadza, ze poslala vsetky trhy zapasu -> complete=False.
        out.append(fixture(anchor, markets, live=anchor["live"] or transport == "ws", confirmed_at=confirmed_at,
                           max_age=MAX_AGE, complete=False, observed_at=confirmed_at, transport=transport))
    return out
