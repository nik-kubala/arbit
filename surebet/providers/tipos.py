"""Tipos (tipkurz.etipos.sk) – prematch kurzy z vlastného zberača (tools/bet365-cdp/tipos.mjs), 11. 11. 2026.

Stránka Tiposu si dáta berie z /WebServices/Api/SportsBettingService.svc/…; odpoveď je JSON s poľom ReturnValue
(base64, protobuf). Zberač posiela odpoveď tak, ako prišla – tu sa rozbalí na malý JSON (compact) a prečíta (parse):

  GetWebStandardEvents   {CategoryID, From, To, Top}  -> všetky zápasy športu s hlavným trhom (1 / X / 2 alebo 1 / 2)
  GetWebStandardEventExt {EventID}                    -> všetky trhy jedného zápasu

Kategórie: futbal 28, hokej 31, tenis 2, volejbal 41. Schéma správ je z kódu stránky (app.min.js): strom kategórií
(šport / krajina / súťaž) -> Event -> GameGroup -> Game (trh) -> Detail (jedna čiara) -> Odds (výber).
Trh sa pozná podľa názvu („Zápas“, „Celkový počet gólov“…), výber podľa názvu („1“, „Pod (2.5)“, „Tím 1 (-0.5)“).
Hokej: „Zápas“, „Celkový počet gólov“ a „Handicap“ sú RIADNY ČAS; s predĺžením len trhy „(vrátane predĺženia a nájazdov)“.
"""
from __future__ import annotations

import base64
import binascii
import math
import re
import struct
from datetime import datetime, timezone

from ..markets import ah_key, points_key, totals_key
from ..models import Event, Quote

BOOK = "Tipos"
LINK = "https://tipkurz.etipos.sk/zapas/{}"
SPORTS = {"Futbal": "soccer", "Hokej": "icehockey", "Tenis": "tennis", "Volejbal": "volleyball"}
MAX_EVENTS = 3000

# Trhy, ktoré vieme čítať – ostatné (strelci, rohy, karty, kombinácie…) sa pri rozbaľovaní preskočia bez čítania kurzov.
WANTED = {"Zápas", "Dvojtip", "Stávka bez remízy", "Celkový počet gólov", "Obaja dajú gól", "1. polčas - Počet gólov",
          "Handicap", "1. polčas", "Víťaz zápasu", "Víťaz (vrátane predĺženia a nájazdov)",
          "Počet gólov (vrátane predĺženia a nájazdov)", "Handicap (vrátane predĺženia a nájazdov)",
          "1. set - Víťaz", "Celkový počet bodov", "Sety - Handicap"}
_TEAM_GOALS = " celkový počet gólov"          # „<tím> celkový počet gólov“ = góly jedného tímu za celý zápas


def wanted(name: str) -> bool:
    return name in WANTED or name.endswith(_TEAM_GOALS)


# ------------------------------------------------------------------ protobuf (len čítanie drôtového formátu)

def _fields(b: bytes, pos: int, end: int):
    """(číslo poľa, typ, hodnota) pre jednu správu; vnorená správa / text = (začiatok, koniec) – číta sa až na požiadanie."""
    while pos < end:
        tag = shift = 0
        while True:
            c = b[pos]
            pos += 1
            tag |= (c & 0x7F) << shift
            if c < 0x80:
                break
            shift += 7
        f, w = tag >> 3, tag & 7
        if w == 0:
            v = shift = 0
            while True:
                c = b[pos]
                pos += 1
                v |= (c & 0x7F) << shift
                if c < 0x80:
                    break
                shift += 7
            yield f, 0, v
        elif w == 2:
            ln = shift = 0
            while True:
                c = b[pos]
                pos += 1
                ln |= (c & 0x7F) << shift
                if c < 0x80:
                    break
                shift += 7
            if pos + ln > end:
                raise ValueError("protobuf: dĺžka mimo správy")
            yield f, 2, (pos, pos + ln)
            pos += ln
        elif w == 5:
            yield f, 5, struct.unpack_from("<f", b, pos)[0]
            pos += 4
        elif w == 1:
            yield f, 1, struct.unpack_from("<d", b, pos)[0]
            pos += 8
        else:
            raise ValueError("protobuf: neznámy typ poľa")


def _s(b: bytes, span) -> str:
    return b[span[0]:span[1]].decode("utf-8", "replace")


def _game(b: bytes, span):
    """Game: 2 = názov, 6 = Detail[]. Detail: 4 = Odds[], 9 = stav, 10 = pozastavené. Odds: 2 = názov, 3 = kurz, 6 = stav.
    Stav: 0 = neuvedený, 2 = otvorený (dá sa staviť); 3 = pozastavený, 4 = zatvorený."""
    name, details = None, []
    for f, w, v in _fields(b, *span):
        if w != 2:
            continue
        if f == 2:
            name = _s(b, v)
        elif f == 6:
            details.append(v)
    if not name or not wanted(name):
        return None
    rows = []
    for d in details:
        odds, closed = [], False
        for f, w, v in _fields(b, *d):
            if f == 4 and w == 2:
                n = r = None
                st = 0
                for f2, w2, v2 in _fields(b, *v):
                    if f2 == 2 and w2 == 2:
                        n = _s(b, v2)
                    elif f2 == 3 and w2 == 5:
                        r = v2
                    elif f2 == 6 and w2 == 0:
                        st = v2
                if n is not None and r is not None and st in (0, 2) and math.isfinite(r) and r > 1:
                    odds.append([n, round(r, 2)])
            elif (f == 9 and w == 0 and v in (3, 4)) or (f == 10 and w == 0 and v):
                closed = True
        if odds and not closed:
            rows.append(odds)
    return [name, rows] if rows else None


def _event(b: bytes, span, path: list[str]) -> dict:
    """Event: 1 = ID, 2 = „domáci - hostia“, 4 = začiatok {1: ms}, 6 = GameGroup[] {3: Game[]}, 14 = live."""
    e = {"id": 0, "name": "", "start": 0, "live": False, "path": path, "games": []}
    for f, w, v in _fields(b, *span):
        if f == 1 and w == 0:
            e["id"] = v
        elif f == 2 and w == 2:
            e["name"] = _s(b, v)
        elif f == 4 and w == 2:
            for f2, w2, v2 in _fields(b, *v):
                if f2 == 1 and w2 == 0:
                    e["start"] = v2
        elif f == 6 and w == 2:
            for f2, w2, v2 in _fields(b, *v):
                if f2 == 3 and w2 == 2:
                    g = _game(b, v2)
                    if g:
                        e["games"].append(g)
        elif f == 14 and w == 0:
            e["live"] = bool(v)
    return e


def _category(b: bytes, span, path: list[str], out: list, depth: int) -> None:
    """Kategória 2.–4. úrovne: 1 = základ {2: názov, 5: Event[]}; podkategórie: 2. úroveň pole 4, 3. úroveň pole 2."""
    child = {0: 4, 1: 2}.get(depth)
    base, kids = None, []
    for f, w, v in _fields(b, *span):
        if w != 2:
            continue
        if f == 1:
            base = v
        elif f == child:
            kids.append(v)
    name, events = "", []
    if base:
        for f, w, v in _fields(b, *base):
            if w != 2:
                continue
            if f == 2:
                name = _s(b, v)
            elif f == 5:
                events.append(v)
    here = path + [name]
    for ev in events:
        if len(out) < MAX_EVENTS:
            out.append(_event(b, ev, here))
    for k in kids:
        _category(b, k, here, out, depth + 1)


def decode(raw: bytes, ext: bool) -> list[dict]:
    """Zápasy z odpovede GetWebStandardEvents (ext=False) alebo GetWebStandardEventExt (ext=True)."""
    pos, end = 0, len(raw)
    if ext:                                    # {1: GetWebStandardEventResponse}
        inner = next((v for f, w, v in _fields(raw, pos, end) if f == 1 and w == 2), None)
        if inner is None:
            return []
        pos, end = inner
    out: list[dict] = []
    for f, w, v in _fields(raw, pos, end):      # {1: strom kategórií {1: kategórie 2. úrovne (šport)}}
        if f == 1 and w == 2:
            for f2, w2, v2 in _fields(raw, *v):
                if f2 == 1 and w2 == 2:
                    _category(raw, v2, [], out, 0)
    return out


def compact(url: str, data):
    """Odpoveď API ({"ReturnValue": base64}) -> {"events": [...]} len s trhmi, ktoré vieme čítať. Zlé dáta -> None."""
    if isinstance(data, dict) and isinstance(data.get("events"), list):
        return data                              # už rozbalené (opakované uloženie, prehratie záznamu)
    if not isinstance(data, dict) or not isinstance(data.get("ReturnValue"), str):
        return None
    try:
        raw = base64.b64decode(data["ReturnValue"], validate=True)
        events = decode(raw, url.split("?")[0].endswith("GetWebStandardEventExt"))
    except (binascii.Error, ValueError, IndexError, struct.error, RecursionError):
        return None
    return {"events": [e for e in events if e["id"] and e["name"] and e["start"]]}


def safe_body(body):
    """Z tela požiadavky sa ukladá len to, čo rozlišuje súbory: šport (CategoryID) alebo číslo zápasu (EventID).
    Nič iné (napr. kľúč relácie stránky) sa na serveri neukladá."""
    import json
    try:
        d = json.loads(body) if isinstance(body, str) else body
    except ValueError:
        return None
    if not isinstance(d, dict):
        return None
    if str(d.get("EventID", "")).isdigit():
        return json.dumps({"EventID": int(d["EventID"])})
    if str(d.get("CategoryID", "")).isdigit():
        return json.dumps({"CategoryID": str(d["CategoryID"])})
    return None


# ------------------------------------------------------------------ trhy

_NUM = re.compile(r"\(\s*([+-]?\d+(?:[.,]\d+)?)\s*\)\s*$")
# Synottip (rovnaký systém ako Tipos) označuje remízu „0“: tipy 1 / 0 / 2 (12. 11. 2026, overené na stránke).
# Dvojtip 10 / 02 je predpoklad podľa toho istého označenia; iný tvar = trh sa nepoužije (ako doteraz).
_X12 = {"1": "home", "X": "draw", "0": "draw", "2": "away"}
_DC = {"1X": "1X", "X2": "X2", "12": "12", "10": "1X", "02": "X2"}


def _line(name: str):
    m = _NUM.search(name or "")
    return float(m.group(1).replace(",", ".")) if m else None


def _named(row: list, names: dict) -> dict:
    """{výsledok: kurz} pre výbery s presným názvom (napr. {"1": "home", …}); neznámy názov = trh sa nepoužije."""
    out = {}
    for n, r in row:
        o = names.get(n.strip())
        if o is None or o in out:
            return {}
        out[o] = r
    return out


def _over_under(rows: list, key_of) -> dict:
    """Trh s čiarami: každý riadok je [Pod (X), Nad (X)] -> {kľúč: {under, over}} (len úplné riadky a čiary .5)."""
    out = {}
    for row in rows:
        under = [(n, r) for n, r in row if n.strip().startswith("Pod")]
        over = [(n, r) for n, r in row if n.strip().startswith("Nad")]
        if len(row) != 2 or len(under) != 1 or len(over) != 1:
            continue
        lu, lo = _line(under[0][0]), _line(over[0][0])
        key = key_of(lu) if lu is not None and lu == lo else None
        if key and key not in out:
            out[key] = {"under": under[0][1], "over": over[0][1]}
    return out


def _handicap(rows: list, prefix: str) -> dict:
    """[Tím 1 (-0.5), Tím 2 (+0.5)] -> {prefix + ah_-0.5: {home, away}}; čiary hostí musia byť opačné k domácim."""
    out = {}
    for row in rows:
        h = [(n, r) for n, r in row if n.strip().startswith("Tím 1")]
        a = [(n, r) for n, r in row if n.strip().startswith("Tím 2")]
        if len(row) != 2 or len(h) != 1 or len(a) != 1:
            continue
        hl, al = _line(h[0][0]), _line(a[0][0])
        key = ah_key(hl) if hl is not None and al is not None and abs(hl + al) < 1e-9 else None
        if key and prefix + key not in out:
            out[prefix + key] = {"home": h[0][1], "away": a[0][1]}
    return out


def markets_of(sport: str, home: str, away: str, games: list) -> dict:
    """{kľúč trhu: {výsledok: kurz}} z trhov jedného zápasu – len úplné trhy (všetky výsledky)."""
    out: dict[str, dict] = {}

    def put(key, prices, need):
        if key not in out and set(prices) == need:
            out[key] = prices

    for name, rows in games:
        first = rows[0] if rows else []
        if sport == "soccer":
            if name == "Zápas":
                put("h2h", _named(first, _X12), {"home", "draw", "away"})
            elif name == "Dvojtip":
                put("dc", _named(first, _DC), {"1X", "X2", "12"})
            elif name == "Stávka bez remízy":
                put("dnb", _named(first, {"1": "home", "2": "away"}), {"home", "away"})
            elif name == "Celkový počet gólov":
                out.update({k: v for k, v in _over_under(rows, totals_key).items() if k not in out})
            elif name == "1. polčas - Počet gólov":
                for k, v in _over_under(rows, totals_key).items():
                    out.setdefault("1h_" + k, v)
            elif name == "Obaja dajú gól":
                put("btts", _named(first, {"Áno": "yes", "Nie": "no"}), {"yes", "no"})
            elif name == "Handicap":
                out.update({k: v for k, v in _handicap(rows, "").items() if k not in out})
            elif name == "1. polčas":
                put("1h_h2h", _named(first, _X12), {"home", "draw", "away"})
            elif name.endswith(_TEAM_GOALS) and home != away:
                team = name[:-len(_TEAM_GOALS)].strip().casefold()
                side = "home_" if team == home.casefold() else "away_" if team == away.casefold() else None
                if side:
                    for k, v in _over_under(rows, totals_key).items():
                        out.setdefault(side + k, v)
        elif sport == "icehockey":
            if name == "Zápas":                                          # riadny čas
                put("h2h_regtime", _named(first, _X12), {"home", "draw", "away"})
            elif name == "Dvojtip":
                put("dc", _named(first, _DC), {"1X", "X2", "12"})
            elif name == "Víťaz (vrátane predĺženia a nájazdov)":
                put("h2h", _named(first, {"1": "home", "2": "away"}), {"home", "away"})
            elif name == "Celkový počet gólov":                             # riadny čas
                for k, v in _over_under(rows, totals_key).items():
                    out.setdefault("rt_" + k, v)
            elif name == "Počet gólov (vrátane predĺženia a nájazdov)":
                out.update({k: v for k, v in _over_under(rows, totals_key).items() if k not in out})
            elif name == "Handicap":                                        # riadny čas
                out.update({k: v for k, v in _handicap(rows, "rt_").items() if k not in out})
            elif name == "Handicap (vrátane predĺženia a nájazdov)":
                out.update({k: v for k, v in _handicap(rows, "").items() if k not in out})
        elif sport in ("tennis", "volleyball"):
            if name == "Víťaz zápasu":
                put("h2h", _named(first, {"1": "home", "2": "away"}), {"home", "away"})
            elif name == "1. set - Víťaz":
                put("set1_h2h", _named(first, {"1": "home", "2": "away"}), {"home", "away"})
            elif sport == "volleyball" and name == "Celkový počet bodov":
                out.update({k: v for k, v in _over_under(rows, points_key).items() if k not in out})
            elif sport == "volleyball" and name == "Sety - Handicap":
                out.update({k: v for k, v in _handicap(rows, "sets_").items() if k not in out})
    return out


def _teams(sport: str, name: str):
    """„Domáci - Hostia“ -> (domáci, hostia); tenis píše „Priezvisko, Meno“ – čiarka sa vynechá."""
    if name.count(" - ") != 1:
        return None
    home, away = (x.strip() for x in name.split(" - "))
    if sport == "tennis":
        home, away = home.replace(",", ""), away.replace(",", "")
    return (home, away) if home and away else None


def parse(caps: list[dict], book: str = BOOK, link_fmt: str = LINK, prefix: str = "tipos") -> list[Event]:
    """Zápasy z uložených odpovedí. Zápas musí byť v NAJNOVŠOM zozname svojho športu (inak už nie je v ponuke);
    detail pridáva ďalšie trhy. Hlavný trh (1 / X / 2, víťaz) sa berie z novšej z oboch odpovedí – keď ho novší
    zoznam nemá, je zatvorený a nepoužije sa ani starší z detailu."""
    lists: dict[str, tuple[float, list]] = {}
    details: dict[int, tuple[float, dict]] = {}
    for c in caps:
        url, data, ts = (c.get("url") or "").split("?")[0], c.get("data"), c.get("ts")
        if not isinstance(data, dict) or not isinstance(data.get("events"), list) or not isinstance(ts, (int, float)):
            continue
        if url.endswith("/GetWebStandardEvents"):
            key = str(c.get("body"))
            if key not in lists or ts > lists[key][0]:
                lists[key] = (ts, data["events"])
        elif url.endswith("/GetWebStandardEventExt"):
            for e in data["events"]:
                if isinstance(e, dict) and (e.get("id") not in details or ts > details[e["id"]][0]):
                    details[e.get("id")] = (ts, e)
    out: dict[int, Event] = {}
    for ts_l, events in lists.values():
        for e in events:
            if not isinstance(e, dict) or e.get("live") or e.get("id") in out:
                continue
            path = e.get("path") or []
            sport = SPORTS.get(path[0] if path else "")
            teams = _teams(sport, e.get("name") or "") if sport else None
            if not teams:
                continue
            try:
                start = datetime.fromtimestamp(e["start"] / 1000, tz=timezone.utc)
            except (TypeError, ValueError, OverflowError, OSError):
                continue
            # tímy trhov „<tím> celkový počet gólov“ sa porovnávajú s pôvodnými menami zo zápasu
            raw_home, raw_away = (x.strip() for x in e["name"].split(" - "))
            final = {k: (v, ts_l) for k, v in markets_of(sport, raw_home, raw_away, e.get("games") or []).items()}
            main = "h2h_regtime" if sport == "icehockey" else "h2h"
            det = details.get(e["id"])
            if det and det[1].get("name") == e["name"]:
                ts_d = det[0]
                for k, v in markets_of(sport, raw_home, raw_away, det[1].get("games") or []).items():
                    if k == main and ts_l >= ts_d:
                        continue                              # novší zoznam rozhoduje o hlavnom trhu (aj keď ho nemá)
                    if k in final and ts_l >= ts_d:
                        continue                              # 12. 11. 2026: zoznam už nesie aj ďalšie trhy – starší detail ich neprepíše
                    final[k] = (v, ts_d)
            if not final:
                continue
            ev = Event(f"{prefix}:{e['id']}", sport, " / ".join(path[1:]), teams[0], teams[1], start)
            link, ref = link_fmt.format(e["id"]), str(e["id"])
            for key, (prices, ts) in final.items():
                for o, p in prices.items():
                    ev.add_quote(key, o, Quote(book, float(p), link, ts, None, ref, origin="chrome"))
            out[e["id"]] = ev
    return list(out.values())
