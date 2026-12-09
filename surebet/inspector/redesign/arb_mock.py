"""Ukážkové (MOCK) príležitosti pre preview. Tvar vychádza z `surebet.inspector.arb.Lane.view()`; výpočet vkladov robí skutočný
engine `surebet.arbitrage.allocation_presentation`. Pole `native_event`, `alternatives`, `checks`, `fixture_verified`, `name_similarity`
sú NAVRHOVANÉ rozšírenia (v produkcii dnes nie sú) – pozri docs/redesign-handoff.md. Všetko je syntetické a deterministické."""
from __future__ import annotations

import difflib
import hashlib
import random
import time

from ...arbitrage import allocation_presentation
from ...models import CONFIRMED, PROVISIONAL
from ...notifier import market_label

BOOKS = {
    "fortuna": ("FortunaSK", "Fortuna"), "nike": ("NikeSK", "Nike"), "tipos": ("Tipos", "Tipos"),
    "synottip": ("Synottip", "Synottip"), "stake": ("Stake", "Stake"), "tipsport": ("TipsportSK", "Tipsport"),
}
MOCK_PAGE = "/preview/bookmaker-page"


def _variant(book: str, name: str) -> str:
    """Každá stávkovka píše názvy trochu inak (presne to chce používateľ vidieť v detaile)."""
    if book == "tipsport":
        return name.replace("FC ", "").replace(" Praha", "")
    if book == "synottip":
        return name.upper() if len(name) < 9 else name.replace("HC ", "")
    if book == "tipos":
        return name.replace("Slovan ", "ŠK Slovan ") if name.startswith("Slovan ") else name
    if book == "stake":
        return name.replace("ž", "z").replace("š", "s").replace("č", "c").replace("ľ", "l").replace("ť", "t")
    return name


# šport, súťaž, domáci, hostia, stávkovkové varianty súťaže
FIXTURES = [
    ("football", "Slovensko · Niké liga", "Slovan Bratislava", "Spartak Trnava"),
    ("football", "Česko · Chance liga", "Sparta Praha", "Slavia Praha"),
    ("football", "Anglicko · Premier League", "Arsenal", "Chelsea"),
    ("football", "Španielsko · La Liga", "Real Madrid", "Valencia"),
    ("football", "Taliansko · Serie A", "Inter", "Roma"),
    ("football", "Nemecko · Bundesliga", "Borussia Dortmund", "Bayer Leverkusen"),
    ("hockey", "Slovensko · Tipos extraliga", "HC Košice", "HK Nitra"),
    ("hockey", "Česko · Extraliga", "HC Sparta Praha", "Kometa Brno"),
    ("hockey", "NHL", "Winnipeg Jets", "Chicago Blackhawks"),
    ("hockey", "KHL", "Dinamo Minsk", "Jokerit"),
    ("tennis", "ATP Challenger · Brisbane", "Marek Hudák", "Lukáš Varga"),
    ("tennis", "WTA 125 · Limoges", "Anna Kollárová", "Petra Šimková"),
    ("tennis", "ATP Challenger · Helsinki", "Tomáš Oravec", "Jakub Vlk"),
    ("basketball", "Eurocup", "Hapoel Tel Aviv", "Joventut Badalona"),
    ("basketball", "Slovensko · Niké Slovak Basketball League", "BC Prievidza", "Patrioti Levice"),
    ("basketball", "Poľsko · Energa Basket Liga", "Anwil Włocławek", "Legia Warszawa"),
    ("volleyball", "Liga majstrov · muži", "Lublin", "HAOK Mladost Zagreb"),
    ("volleyball", "Taliansko · SuperLega", "Sesi Volei Bauru", "VC Zhetysu"),
    ("volleyball", "Poľsko · PlusLiga", "Resovia Rzeszów", "Jastrzębski Węgiel"),
    ("handball", "Nórsko · 1. liga", "Drammen", "Sandefjord Handball"),
    ("handball", "Maďarsko · NB I", "Veszprém", "Pick Szeged"),
    ("handball", "Poľsko · Superliga", "Industria Kielce", "Wisła Płock"),
]
TOTAL_LINES = {"football": 2.5, "hockey": 5.5, "basketball": 158.5, "volleyball": 132.5, "handball": 58.5, "tennis": 22.5}
THREE_WAY = {"football"}


def _page(book: str, fid: str) -> str:
    return f"{MOCK_PAGE}?book={book}&event={fid}"


def _leg(opp_key: str, ev: dict, idx: int, book: str, outcome: str, price: float, market: str,
         now: float, age: float, sim: dict, name_override: dict | None = None, link: bool = True) -> dict:
    bk, family = BOOKS[book]
    fid = hashlib.sha1(f"{opp_key}|{book}".encode()).hexdigest()[:8]
    home = (name_override or {}).get("home") or _variant(book, ev["home"])
    away = (name_override or {}).get("away") or _variant(book, ev["away"])
    comp = (name_override or {}).get("competition") or ev["league"]
    title = _market_title(market, ev["sport"])
    sel = _selection_name(market, outcome, ev["sport"])
    url = _page(book, fid) if link else None
    return {
        "outcome": outcome, "bookmaker": bk, "family": family, "book": book, "price": price, "stake": None, "link": None,
        "updated": now - age, "quote_age_sec": round(age, 1), "quote_updated_at": now - age,
        "event_link": url, "source": "prematch", "fixture": fid, "market_id": f"{market}#{fid}", "selection_id": f"{outcome}#{fid}",
        "trace": f"{book}|{market}|{outcome}", "event_name": f"{home} - {away}", "market_name": title, "selection_name": sel,
        "type_id": None, "semantics": None, "fixture_verified": True,
        "native_event": {"home": home, "away": away, "competition": comp, "start_at": ev["start"] + (name_override or {}).get("start_shift", 0)},
        "name_similarity": sim,
        "deep_link": {"schema": "surebet-deeplink/1", "bookmaker": bk, "native_event_id": fid, "native_market_id": f"{market}#{fid}",
                      "native_selection_id": f"{outcome}#{fid}", "event_url": url, "market_url": None, "betslip_url": None,
                      "prefill_params": {}, "best_navigation_url": url, "capabilities": None,
                      "limitations": [] if url else ["event_url_unavailable"]},
        "path": [title, sel],
    }


UNIT = {"football": "gólov", "hockey": "gólov", "handball": "gólov", "basketball": "bodov", "volleyball": "bodov", "tennis": "gemov"}


def _market_title(market: str, sport: str) -> str:
    if market == "h2h":
        return "Výsledok zápasu" if sport in THREE_WAY else "Víťaz zápasu"
    if market.startswith("totals_"):
        return f"Počet {UNIT.get(sport, 'bodov')} v zápase {market.split('_', 1)[1]}"
    return {"btts": "Oba tímy dajú gól", "dnb": "Stávka bez remízy", "dc": "Dvojitá šanca"}.get(market, market_label(market))


def _selection_name(market: str, outcome: str, sport: str) -> str:
    if market.startswith("totals_"):
        line = market.split("_", 1)[1]
        return f"{'Viac' if outcome == 'over' else 'Menej'} ako {line}"
    return {"home": "Domáci", "away": "Hostia", "draw": "Remíza", "yes": "Áno", "no": "Nie"}.get(outcome, outcome)


def _alternatives(rng: random.Random, opp_key: str, ev: dict, legs: list[dict], market: str, now: float) -> list[dict]:
    """Rovnaký trh/výber u ostatných stávkovkách (iba ukážka; v produkcii treba nový read-only kontrakt)."""
    out = []
    used = {l["book"] for l in legs}
    for i, leg in enumerate(legs):
        rows = []
        for book in BOOKS:
            if book == leg["book"]:
                continue
            price = round(leg["price"] * rng.uniform(0.86, 1.04), 2)
            uncertain = (not used.issuperset({book})) and rng.random() < 0.18
            rows.append({
                "book": book, "bookmaker": BOOKS[book][0], "price": max(1.01, price), "age_sec": round(rng.uniform(3, 240), 1),
                "market_name": _market_title(market, ev["sport"]), "selection_name": leg["selection_name"],
                "compat": "uncertain" if uncertain else "compatible",
                "note": "Pravidlá vyhodnotenia (predĺženie/riadny čas) nie sú pre túto stávkovku overené." if uncertain else None,
                "event_link": _page(book, hashlib.sha1(f"{opp_key}|{book}|alt".encode()).hexdigest()[:8]),
            })
        rows.sort(key=lambda r: -r["price"])
        out.append({"leg": i, "outcome": leg["outcome"], "rows": rows})
    return out


def _alloc(legs, market: str, sport: str, settlement: str, klass: str, total: float = 100.0) -> dict | None:
    src = [{"outcome": l["outcome"], "bookmaker": l["bookmaker"], "price": l["price"], "market": market} for l in legs]
    a = allocation_presentation(src, total, round_to=1.0, min_profit_pct=0.0, sport=sport, settlement=settlement, klass=klass, market=market)
    return a if a.get("valid") else None


def build(now: float | None = None, seed: int = 20261209) -> list[dict]:
    now = now or time.time()
    rng = random.Random(seed)
    opps: list[dict] = []
    book_keys = list(BOOKS)
    day0 = now - (now % 86400) + 0  # UTC polnoc; začiatky zápasov rozložené od "teraz" dopredu

    def start_at(i: int) -> float:
        return now + 600 + (i * 5400 + rng.randint(0, 3000)) % (3 * 86400)

    plan = [  # (fixture idx, market, roi %, special)
        (16, "totals_132.5", 0.48, None), (19, "h2h", 0.61, None), (17, "h2h", 0.46, "names"), (0, "h2h", 4.62, None),
        (1, "totals_2.5", 2.35, None), (2, "btts", 1.88, None), (3, "h2h", 1.12, "three"), (4, "h2h", 3.05, "three"),
        (5, "totals_2.5", 0.93, None), (6, "h2h", 0.74, None), (7, "totals_5.5", 1.41, None), (8, "h2h", 0.17, None),
        (9, "totals_5.5", 0.55, "stale"), (10, "h2h", 2.74, None), (11, "h2h", 1.66, "nolink"), (12, "h2h", 0.88, "comp"),
        (13, "h2h", 1.27, None), (14, "totals_158.5", 0.64, None), (15, "totals_158.5", 2.1, "unverified"), (18, "h2h", 0.52, None),
        (20, "totals_58.5", 1.03, None), (21, "h2h", 0.33, "settle"), (0, "totals_2.5", 0.21, None), (3, "btts", 0.12, None),
        (16, "h2h", -0.20, None), (8, "totals_5.5", -0.22, None), (19, "totals_58.5", 0.79, None), (13, "totals_158.5", 1.55, None),
    ]
    for n, (fi, market, roi, special) in enumerate(plan):
        sport, league, home, away = FIXTURES[fi]
        ev = {"id": f"mock-{fi}", "sport": sport, "league": league, "home": home, "away": away, "start": start_at(n), "live": False, "score": None, "clock": None}
        key = f"{ev['id']}|{market}|{n}"
        outs = (["home", "draw", "away"] if special == "three" or (market == "h2h" and sport in THREE_WAY)
                else ["over", "under"] if market.startswith("totals_") else ["yes", "no"] if market == "btts" else ["home", "away"])
        # ceny so zadaným teoretickým ROI: Σ 1/p = 1/(1+roi)
        s = 1 / (1 + roi / 100)
        shares = [rng.uniform(0.8, 1.25) for _ in outs]
        tot = sum(shares)
        shares = [x / tot for x in shares]
        prices = [round(max(1.05, 1 / (sh * s)), 2) for sh in shares]
        chosen = rng.sample(book_keys, len(outs))
        age = rng.uniform(2, 55)
        sims = {"home": 100, "away": 100}
        name_over: dict[int, dict] = {}
        if special == "names":
            sims = {"home": 64, "away": 65}
        if special == "comp":
            name_over[1] = {"competition": "Challenger Series 2026"}
        if special == "stale":
            age = 132.0
        legs = [_leg(key, ev, i, b, o, p, market, now, age + rng.uniform(0, 8), sims, name_over.get(i), link=not (special == "nolink" and i == 1))
                for i, (b, o, p) in enumerate(zip(chosen, outs, prices))]
        if special == "names":
            legs[0]["native_event"] = {**legs[0]["native_event"], "away": "VC Zhetysu Ž."}
            legs[0]["event_name"] = f"{legs[0]['native_event']['home']} - {legs[0]['native_event']['away']}"
        inv = sum(1 / p for p in prices)
        profit = round((1 / inv - 1) * 100, 3)
        verified = special != "unverified"
        settlement = "verified" if special != "settle" else "unknown"
        klass = CONFIRMED if verified else PROVISIONAL
        alloc = _alloc(legs, market, sport, settlement, klass) if profit > 0 else None
        reval_status = "confirmed" if verified and special not in ("stale", "settle") else "estimated"
        actionable = bool(verified and settlement == "verified" and special != "stale" and profit > 0 and alloc and alloc.get("guarantee_safe"))
        first_seen = now - rng.uniform(40, 18000)
        row = {
            "key": key, "live": False, "market": market, "label": market_label(market), "identity_verified": verified,
            "identity_provisional": not verified, "settlement": settlement, "klass": klass,
            "settlement_status": "compatible" if settlement == "verified" else "unknown",
            "settlement_warning": None if settlement == "verified" else "Potentially incompatible settlement rules",
            "settlement_warning_reason": None if settlement == "verified" else "kompatibilita vyhodnotenia medzi stávkovkami zatiaľ nie je overená",
            "high_roi_review": profit > 4.0, "revalidation": {"status": reval_status},
            "match_confidence": {"score": min(sims.values()) if verified else None,
                                 "pairs": [{"a": legs[0]["bookmaker"], "b": legs[1]["bookmaker"], "score": min(sims.values()), "orient": "same"}] if verified else []},
            "profit": profit, "best_profit": profit, "stake": 100.0 if actionable else None,
            "event": ev, "legs": legs, "max_age": 120, "first_seen": first_seen, "active_since": first_seen,
            "last_seen": now - age, "last_check": now - age, "state": "active", "reason": None, "changes": 0,
            "checks": int((now - first_seen) / 9) + rng.randint(0, 6),
            "allocation": alloc if actionable else None, "actionable": actionable,
            "actionable_until": now + 90 if actionable else None, "confirmed_profit": profit if reval_status == "confirmed" else None,
            "payout_basis": (alloc or {}).get("payout_basis", "market_outcomes"),
            "alternatives": _alternatives(rng, key, ev, legs, market, now),
            "mock": True,
        }
        if not actionable:
            row["legs"] = [dict(l, stake=None, link=None, event_link=None,
                                deep_link={**l["deep_link"], "event_url": None, "best_navigation_url": None, "limitations": ["unverified_or_not_actionable"]})
                           for l in legs]
            if alloc:
                row["preliminary_allocation"] = {**alloc, "preliminary": True}
        else:
            by = {(l["bookmaker"], l["outcome"]): l for l in alloc["legs"]}
            for l in row["legs"]:
                a = by.get((l["bookmaker"], l["outcome"]))
                if a:
                    l["stake"], l["payout"] = a["stake"], a["payout"]
        opps.append(row)
    return opps
