"""BetTracker: perzistentné úložisko stávok a ručných zostatkov (preview server).

Účtovníctvo: pending záznam rezervuje vklady (zostatok klesá o rezerváciu),
vyhodnotenie pripíše/odpíše skutočný rozdiel a rezerváciu uvoľní, zrušenie
rezerváciu len uvoľní. Každá zmena sa zapisuje do logu. Zápis je atómový
(dočasný súbor + os.replace), všetky operácie drží zámok vlákna.
"""
from __future__ import annotations

import copy
import json
import math
import os
import threading
import time
import uuid
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

BOOK_KEYS = ("fortuna", "nike", "tipos", "synottip", "stake", "tipsport")

_BOOK_ALIASES = {
    "fortuna": "fortuna", "fortunask": "fortuna",
    "nike": "nike", "nikesk": "nike",
    "tipos": "tipos", "etipos": "tipos",
    "synottip": "synottip",
    "stake": "stake",
    "tipsport": "tipsport", "tipsportsk": "tipsport", "tipsportcz": "tipsport",
}
_CENT = Decimal("0.01")
_RESULTS = ("won", "lost", "void")


class BetError(Exception):
    """Chyba úložiska s kódom a HTTP statusom pre preview server."""

    def __init__(self, code: str, status: int, message: str, **extra):
        super().__init__(message)
        self.code = code
        self.status = status
        self.message = message
        self.extra = extra


def _money(value) -> float:
    """Zaokrúhlenie na centy (half-up, bez plávajúcich chýb pri súčtoch)."""
    return float(Decimal(str(value)).quantize(_CENT, rounding=ROUND_HALF_UP))


def _is_num(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _invalid(message: str) -> BetError:
    return BetError("invalid_payload", 422, message)


def calc_market_outcomes(stakes_eur, prices) -> dict:
    """Model market_outcomes: výplata nohy = stake × kurz (centy), najhoršia výplata − vklad."""
    stakes = [_money(s) for s in stakes_eur]
    payouts = [_money(s * p) for s, p in zip(stakes, prices)]
    total = _money(sum(stakes))
    worst = _money(min(payouts)) if payouts else 0.0
    profit = _money(worst - total)
    roi = round(profit / total * 100, 4) if total > 0 else 0.0
    return {"basis": "market_outcomes", "payouts_eur": payouts, "total_eur": total,
            "worst_eur": worst, "profit_eur": profit, "roi_pct": roi}


def _book_of(leg: dict):
    book = leg.get("book")
    if book in BOOK_KEYS:
        return book
    raw = str(leg.get("bookmaker") or leg.get("family") or "")
    return _BOOK_ALIASES.get("".join(c for c in raw.lower() if c.isalpha()))


def _check_ui_calc(ui, calc: dict) -> None:
    """UI výpočet je len audit: pri odchýlke > 0,02 € (ROI > 0,05 p.b.) je payload neplatný."""
    if not isinstance(ui, dict) or ui.get("basis") not in (None, "market_outcomes"):
        return

    def exceeds(name, mine, tol=0.02):
        value = ui.get(name)
        if _is_num(value) and abs(float(value) - mine) > tol + 1e-9:
            raise _invalid(f"ui_calc.{name} nezodpovedá prepočtu servera")

    payouts = ui.get("payouts_eur")
    if isinstance(payouts, list) and len(payouts) == len(calc["payouts_eur"]):
        for value, mine in zip(payouts, calc["payouts_eur"]):
            if _is_num(value) and abs(float(value) - mine) > 0.02 + 1e-9:
                raise _invalid("ui_calc.payouts_eur nezodpovedá prepočtu servera")
    for name in ("total_eur", "worst_eur", "profit_eur"):
        exceeds(name, calc[name])
    exceeds("roi_pct", calc["roi_pct"], 0.05)


class BetStore:
    """Súborové úložisko: zostatky, záznamy stávok a log zmien."""

    def __init__(self, path, now=time.time):
        self._path = Path(path)
        self._now = now
        self._lock = threading.RLock()
        self._balances = {
            key: {"balance_eur": 0.0, "reserved_eur": 0.0, "available_eur": 0.0,
                  "updated_at": float(now())}
            for key in BOOK_KEYS
        }
        self._bets: list[dict] = []
        self._log: list[dict] = []
        self._load()

    # ------------------------------------------------------------------ perzistencia
    def _load(self) -> None:
        if not self._path.exists() or self._path.stat().st_size == 0:
            return
        data = json.loads(self._path.read_text(encoding="utf-8"))
        for key, value in (data.get("balances") or {}).items():
            if key in self._balances and isinstance(value, dict):
                bal = dict(value)
                bal["balance_eur"] = _money(bal.get("balance_eur", 0.0))
                bal["reserved_eur"] = _money(bal.get("reserved_eur", 0.0))
                self._balances[key] = bal
                self._sync(key)
        self._bets = list(data.get("bets") or [])
        self._log = list(data.get("log") or [])

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(f"{self._path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
        payload = {"balances": self._balances, "bets": self._bets, "log": self._log}
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self._path)

    def _sync(self, book: str) -> None:
        bal = self._balances[book]
        bal["available_eur"] = _money(bal["balance_eur"] - bal["reserved_eur"])

    def _log_change(self, kind, book, delta_eur, reserved_delta_eur, bet_id, note, ts) -> None:
        self._log.append({
            "ts": float(ts), "book": book, "kind": kind,
            "delta_eur": _money(delta_eur), "reserved_delta_eur": _money(reserved_delta_eur),
            "balance_after": self._balances[book]["balance_eur"],
            "bet_id": bet_id, "note": note,
        })

    # ------------------------------------------------------------------ pohľady
    def balances(self) -> dict:
        with self._lock:
            return {"balances": copy.deepcopy(self._balances),
                    "log": copy.deepcopy(list(reversed(self._log)))}

    def snapshot(self) -> dict:
        with self._lock:
            view = self.balances()
            return {"balances": view["balances"], "log": view["log"],
                    "bets": copy.deepcopy(list(reversed(self._bets)))}

    # ------------------------------------------------------------------ zostatky
    def set_available(self, book: str, eur, note=None) -> dict:
        with self._lock:
            return self._set_available(book, eur, note, float(self._now()))

    def _set_available(self, book, eur, note, ts) -> dict:
        if book not in BOOK_KEYS:
            raise _invalid(f"Neznáma stávkovka: {book!r}")
        if not _is_num(eur) or float(eur) < 0:
            raise _invalid("Dostupný zostatok musí byť nezáporné číslo")
        bal = self._balances[book]
        old = bal["balance_eur"]
        # Používateľ vidí voľné eurá; skutočný zostatok = voľné + rezervované.
        bal["balance_eur"] = _money(float(eur) + bal["reserved_eur"])
        bal["updated_at"] = float(ts)
        self._sync(book)
        self._log_change("manual", book, bal["balance_eur"] - old, 0.0, None, note, ts)
        self._save()
        return self.balances()

    # ------------------------------------------------------------------ nové záznamy
    def add_bet(self, payload):
        with self._lock:
            return self._add(payload, source="preview", ts=float(self._now()))

    def _add(self, payload, source: str, ts: float):
        if not isinstance(payload, dict):
            raise _invalid("Telo požiadavky musí byť objekt")
        client_request_id = payload.get("client_request_id")
        if client_request_id is not None and not isinstance(client_request_id, str):
            raise _invalid("client_request_id musí byť text")
        if client_request_id:
            for bet in self._bets:
                if bet.get("client_request_id") == client_request_id and bet.get("status") != "cancelled":
                    if [leg["stake_eur"] for leg in bet["legs"]] != [_money(float(x)) if _is_num(x) else x for x in payload.get("stakes_eur") or []]:
                        raise _invalid("client_request_id už patrí inému záznamu (iné vklady)")
                    return copy.deepcopy(bet), False

        opportunity = payload.get("opportunity")
        if not isinstance(opportunity, dict):
            raise _invalid("Chýba opportunity")
        legs_in = opportunity.get("legs")
        if not isinstance(legs_in, list) or len(legs_in) < 2:
            raise _invalid("Príležitosť musí mať aspoň 2 nohy")
        stakes_in = payload.get("stakes_eur")
        if not isinstance(stakes_in, list) or len(stakes_in) != len(legs_in):
            raise _invalid("Počet vkladov nezodpovedá počtu nôh")
        key = opportunity.get("key")
        if not isinstance(key, str) or not key:
            raise _invalid("Chýba kľúč príležitosti")

        legs = []
        for raw, stake in zip(legs_in, stakes_in):
            if not isinstance(raw, dict):
                raise _invalid("Nohy príležitosti musia byť objekty")
            book = _book_of(raw)
            if book not in BOOK_KEYS:
                raise _invalid(f"Neznáma stávkovka v nohe: {raw.get('book')!r}")
            price = raw.get("price")
            if not _is_num(price) or float(price) <= 1:
                raise _invalid("Kurz nohy musí byť číslo väčšie než 1")
            if not _is_num(stake) or float(stake) <= 0:
                raise _invalid("Vklad nohy musí byť kladné číslo")
            stake_eur = _money(float(stake))
            if stake_eur <= 0:
                raise _invalid("Vklad nohy musí byť aspoň 0,01 €")
            price_f = float(price)
            legs.append({
                "book": book,
                "bookmaker": raw.get("bookmaker") or book,
                "outcome": raw.get("outcome"),
                "selection_name": raw.get("selection_name"),
                "market_name": raw.get("market_name"),
                "event_name": raw.get("event_name")
                or f"{raw.get('home') or ''} – {raw.get('away') or ''}".strip(" –"),
                "price": price_f,
                "stake_eur": stake_eur,
                "payout_eur": _money(stake_eur * price_f),
                "result": None,
                "actual_payout_eur": None,
            })

        episode = opportunity.get("episode")
        for bet in self._bets:
            snap = bet.get("opportunity") or {}
            if (bet.get("status") != "cancelled" and snap.get("key") == key
                    and snap.get("episode") == episode):
                raise BetError("already_tracked", 409,
                               "Táto príležitosť (epizóda) už je v BetTrackeri evidovaná",
                               bet=copy.deepcopy(bet))

        calc = calc_market_outcomes([leg["stake_eur"] for leg in legs],
                                     [leg["price"] for leg in legs])
        _check_ui_calc(payload.get("calc"), calc)
        if opportunity.get("identity_verified") is not True:
            raise BetError("not_actionable", 422, "Zhoda zápasu nie je overená – do BetTrackera sa nezapisuje")
        if calc["profit_eur"] <= 0:
            raise BetError("not_profitable", 422, "Pri týchto sumách nie je zaručený zisk – nejde o arbitráž")

        needed: dict[str, float] = {}
        for leg in legs:
            needed[leg["book"]] = _money(needed.get(leg["book"], 0.0) + leg["stake_eur"])
        if not payload.get("allow_overdraw"):
            shortfalls = []
            for book, need in needed.items():
                available = self._balances[book]["available_eur"]
                if need > available + 1e-9:
                    shortfalls.append({"book": book, "needed_eur": need, "available_eur": available})
            if shortfalls:
                raise BetError("insufficient_balance", 422,
                               "Nedostatočný zostatok u stávkovky", shortfalls=shortfalls)

        bet = {
            "id": f"bt_{uuid.uuid4().hex[:12]}",
            "status": "pending",
            "created_at": float(ts),
            "settled_at": None,
            "opportunity": copy.deepcopy(opportunity),
            "legs": legs,
            "total_stake_eur": calc["total_eur"],
            "worst_payout_eur": calc["worst_eur"],
            "expected_profit_eur": calc["profit_eur"],
            "expected_roi_pct": calc["roi_pct"],
            "ui_calc": copy.deepcopy(payload.get("calc")) if isinstance(payload.get("calc"), dict) else None,
            "actual_profit_eur": None,
            "result": None,
            "client_request_id": client_request_id,
            "reserved": dict(needed),
            "source": source,
        }
        for book, amount in needed.items():
            bal = self._balances[book]
            bal["reserved_eur"] = _money(bal["reserved_eur"] + amount)
            bal["updated_at"] = float(ts)
            self._sync(book)
            self._log_change("reserve", book, 0.0, amount, bet["id"], None, ts)
        self._bets.append(bet)
        self._save()
        return copy.deepcopy(bet), True

    # ------------------------------------------------------------------ vyhodnotenie / zrušenie
    def settle(self, bet_id: str, legs, confirmed) -> dict:
        with self._lock:
            return self._settle(bet_id, legs, confirmed, float(self._now()))

    def _find(self, bet_id) -> dict:
        for bet in self._bets:
            if bet.get("id") == bet_id:
                return bet
        raise BetError("not_found", 404, "Záznam sa nenašiel")

    def _settle(self, bet_id, legs_in, confirmed, ts) -> dict:
        if confirmed is not True:
            raise BetError("confirmation_required", 422,
                           "Vyhodnotenie treba potvrdiť (confirmed=true)")
        bet = self._find(bet_id)
        if bet.get("status") != "pending":
            raise BetError("already_settled", 409, "Záznam už bol vyhodnotený alebo zrušený")
        if not isinstance(legs_in, list) or len(legs_in) != len(bet["legs"]):
            raise _invalid("Počet výsledkov nôh nezodpovedá počtu nôh záznamu")
        results = []
        for item in legs_in:
            result = item.get("result") if isinstance(item, dict) else item
            if result not in _RESULTS:
                raise _invalid("Výsledok nohy musí byť won, lost alebo void")
            results.append(result)

        deltas: dict[str, float] = {}
        releases: dict[str, float] = {}
        total_actual = 0.0
        for leg, result in zip(bet["legs"], results):
            if result == "won":
                actual = leg["payout_eur"]
            elif result == "void":
                actual = leg["stake_eur"]
            else:
                actual = 0.0
            leg["result"] = result
            leg["actual_payout_eur"] = _money(actual)
            total_actual += actual
            deltas[leg["book"]] = _money(deltas.get(leg["book"], 0.0) + actual - leg["stake_eur"])
            releases[leg["book"]] = _money(releases.get(leg["book"], 0.0) + leg["stake_eur"])
        for book, delta in deltas.items():
            bal = self._balances[book]
            bal["balance_eur"] = _money(bal["balance_eur"] + delta)
            bal["reserved_eur"] = _money(bal["reserved_eur"] - releases[book])
            bal["updated_at"] = float(ts)
            self._sync(book)
            self._log_change("settle", book, delta, -releases[book], bet["id"], None, ts)

        profit = _money(total_actual - bet["total_stake_eur"])
        bet["actual_profit_eur"] = profit
        if all(r == "void" for r in results):
            bet["result"] = "void"
        elif profit > 0:
            bet["result"] = "won"
        elif profit < 0:
            bet["result"] = "lost"
        else:
            bet["result"] = "even"
        bet["status"] = "settled"
        bet["settled_at"] = float(ts)
        self._save()
        return copy.deepcopy(bet)

    def cancel(self, bet_id: str, reason=None) -> dict:
        with self._lock:
            return self._cancel(bet_id, reason, float(self._now()))

    def _cancel(self, bet_id, reason, ts) -> dict:
        bet = self._find(bet_id)
        if bet.get("status") != "pending":
            raise BetError("not_pending", 409, "Zrušiť možno len čakajúci záznam")
        for book, amount in (bet.get("reserved") or {}).items():
            if book not in BOOK_KEYS:
                continue
            bal = self._balances[book]
            bal["reserved_eur"] = _money(bal["reserved_eur"] - amount)
            bal["updated_at"] = float(ts)
            self._sync(book)
            self._log_change("cancel", book, 0.0, -amount, bet["id"], reason, ts)
        bet["status"] = "cancelled"
        bet["cancelled_at"] = float(ts)
        bet["cancel_reason"] = reason
        self._save()
        return copy.deepcopy(bet)


# ---------------------------------------------------------------------- demo dáta
_BOOK_NAMES = {"fortuna": "FortunaSK", "nike": "NikéSK", "tipos": "Tipos",
               "synottip": "SYNOTtip", "stake": "Stake", "tipsport": "TipsportSK"}
_DEMO_PAIRS = [("fortuna", "tipsport"), ("nike", "fortuna"), ("tipos", "stake"),
               ("synottip", "nike"), ("stake", "tipsport"), ("fortuna", "nike"),
               ("tipsport", "tipos"), ("stake", "synottip")]
# (dní dozadu, šport, liga, domáci, hosťujúci, trh, výber1, kurz1, vklad1, výber2, kurz2, vzor)
_DEMO_ROWS = [
    (58, "football", "Niké liga", "ŠK Slovan Bratislava", "MŠK Žilina", "Počet gólov – Over/Under 2.5", "Over 2.5", 2.05, 40, "Under 2.5", 2.05, "1W"),
    (55, "football", "Chance liga", "AC Sparta Praha", "SK Slavia Praha", "Oba tímy dajú gól", "Áno", 2.15, 30, "Nie", 1.95, "2W"),
    (52, "hockey", "Tipos extraliga", "HC Slovan Bratislava", "HC Košice", "Víťaz zápasu", "Domáci", 2.20, 40, "Hostia", 1.95, "1W"),
    (49, "tennis", "ATP Finals", "Carlos Alcaraz", "Jannik Sinner", "Víťaz zápasu", "Alcaraz", 2.15, 20, "Sinner", 1.98, "1W"),
    (46, "football", "Bundesliga", "Bayern Mníchov", "Borussia Dortmund", "Počet gólov – Over/Under 3.5", "Over 3.5", 2.25, 50, "Under 3.5", 1.85, "2W"),
    (43, "basketball", "Euroliga", "Real Madrid BC", "FC Barcelona", "Počet bodov – Over/Under 164.5", "Over 164.5", 2.05, 30, "Under 164.5", 2.05, "VOID2"),
    (40, "football", "LaLiga", "Real Madrid", "FC Barcelona", "Víťaz zápasu (remíza bez stávky)", "Real Madrid", 2.15, 35, "FC Barcelona", 1.95, "1W"),
    (37, "hockey", "Tipsport extraliga", "HC Sparta Praha", "HC Oceláři Třinec", "Počet gólov – Over/Under 5.5", "Over 5.5", 2.10, 30, "Under 5.5", 2.00, "2W"),
    (34, "volleyball", "Majstrovstvá Európy", "Slovensko", "Česko", "Víťaz zápasu", "Slovensko", 2.10, 20, "Česko", 2.00, "1W"),
    (31, "football", "Serie A", "Inter Miláno", "Juventus Turín", "Počet gólov – Over/Under 2.5", "Over 2.5", 2.12, 45, "Under 2.5", 1.98, "1W2V"),
    (28, "tennis", "WTA Finals", "Iga Świąteková", "Aryna Sabalenková", "Víťaz zápasu", "Świąteková", 1.95, 20, "Sabalenková", 2.15, "2W"),
    (26, "handball", "Európsky pohár", "Tatran Prešov", "CS Minaur Baia Mare", "Víťaz zápasu", "Tatran Prešov", 2.25, 20, "Baia Mare", 1.85, "1W"),
    (24, "hockey", "SHL", "Färjestad BK", "Frölunda HC", "Víťaz zápasu", "Domáci", 1.90, 35, "Hostia", 2.25, "2W"),
    (21, "football", "Premier League", "Arsenal FC", "Chelsea FC", "Oba tímy dajú gól", "Áno", 1.95, 25, "Nie", 2.15, "2W"),
    (19, "basketball", "NBA", "Golden State Warriors", "Los Angeles Lakers", "Víťaz zápasu", "Warriors", 2.20, 40, "Lakers", 1.95, "1W"),
    (16, "football", "Ekstraklasa", "Lech Poznaň", "Wisła Krakov", "Dvojitá šanca", "1X", 1.95, 30, "X2", 2.20, "VOID2"),
    (14, "hockey", "Liiga", "Ilves Tampere", "Tappara Tampere", "Počet gólov – Over/Under 5.5", "Over 5.5", 2.18, 25, "Under 5.5", 1.92, "1W"),
    (11, "tennis", "ATP Paríž", "Taylor Fritz", "Alexander Zverev", "Počet gemov – Over/Under 22.5", "Over 22.5", 2.05, 15, "Under 22.5", 2.05, "ALLVOID"),
    (9, "football", "Primeira Liga", "FC Porto", "SL Benfica", "Počet gólov – Over/Under 2.5", "Over 2.5", 2.08, 55, "Under 2.5", 2.02, "1W"),
    (7, "basketball", "Euroliga", "Fenerbahçe Istanbul", "Olympiacos Pireus", "Počet bodov – Over/Under 158.5", "Over 158.5", 1.98, 25, "Under 158.5", 2.12, "2W"),
    (5, "hockey", "DEL", "Adler Mannheim", "EHC Red Bull Mníchov", "Víťaz zápasu", "Domáci", 2.05, 45, "Hostia", 2.05, "1W"),
    (3, "volleyball", "Serie A1", "Sir Safety Perugia", "Vero Volley Monza", "Počet setov – Over/Under 3.5", "Over 3.5", 1.90, 20, "Under 3.5", 2.20, "2W"),
    (2, "handball", "Bundesliga", "THW Kiel", "SG Flensburg-Handewitt", "Počet gólov – Over/Under 55.5", "Over 55.5", 2.02, 25, "Under 55.5", 2.08, "VOID2"),
    (1, "tennis", "WTA Dauha", "Karolína Muchová", "Elena Rybakina", "Víťaz zápasu", "Muchová", 2.25, 15, "Rybakina", 1.85, "1W"),
]
_DEMO_PENDING = [
    (1, "football", "Niké liga", "ŠK Slovan Bratislava", "FC DAC 1904 Dunajská Streda", "Počet gólov – Over/Under 2.5", "Over 2.5", 2.08, 35, "Under 2.5", 2.02),
    (2, "tennis", "ATP Londýn", "Carlos Alcaraz", "Daniil Medvedev", "Víťaz zápasu", "Alcaraz", 1.90, 20, "Medvedev", 2.20),
    (3, "hockey", "Tipos extraliga", "HC Košice", "HK Dukla Trenčín", "Víťaz zápasu", "Domáci", 2.12, 30, "Hostia", 1.98),
]
_DEMO_RESULTS = {
    "1W": ["won", "lost"], "2W": ["lost", "won"], "VOID2": ["void", "lost"],
    "1W2V": ["won", "void"], "ALLVOID": ["void", "void"],
}
_DEMO_BALANCES = {"fortuna": 900.0, "nike": 650.0, "tipos": 500.0,
                 "synottip": 400.0, "stake": 1300.0, "tipsport": 800.0}


def _demo_payload(index, row, start_ts, created_ts, pair):
    (days, sport, league, home, away, market, sel1, price1, stake1, sel2, price2, *rest) = row
    stake2 = _money(math.floor(stake1 * price1 / price2 * 2 + 0.5) / 2)
    if stake2 <= 0:
        stake2 = _money(stake1)
    legs = []
    for book, selection, price, stake in ((pair[0], sel1, price1, stake1), (pair[1], sel2, price2, stake2)):
        legs.append({
            "bookmaker": _BOOK_NAMES[book], "family": _BOOK_NAMES[book], "book": book,
            "outcome": selection, "price": price,
            "event_name": f"{home} – {away}", "home": home, "away": away,
            "competition": league, "start_at": start_ts,
            "market_name": market, "selection_name": selection, "url": None,
        })
    stakes = [stake1, stake2]
    calc = calc_market_outcomes(stakes, [price1, price2])
    opportunity = {
        "key": f"preview-demo-{index:02d}", "episode": float(start_ts), "market": market,
        "label": f"{home} – {away}", "sport": sport, "league": league,
        "home": home, "away": away, "start": start_ts, "first_seen": created_ts,
        "profit_pct": calc["roi_pct"], "identity_verified": True,
        "settlement_status": "manual", "legs": legs, "raw": {"demo": True},
    }
    return {"client_request_id": f"preview-demo-{index:02d}", "allow_overdraw": True,
            "stakes_eur": stakes, "calc": calc, "opportunity": opportunity}


def seed_demo(store: BetStore) -> int:
    """Deterministické ukážkové záznamy (source preview-demo) cez bežné účtovníctvo."""
    with store._lock:
        if store._bets:
            return 0
        base = int(float(store._now()))
        seed_ts = float(base - 60 * 86400)
        for book, eur in _DEMO_BALANCES.items():
            store._set_available(book, eur, "Začiatočné demo zostatky", seed_ts)
        count = 0
        for i, row in enumerate(_DEMO_ROWS):
            start_ts = float(base - row[0] * 86400 + (i % 5) * 3600)
            created_ts = start_ts - 5400
            payload = _demo_payload(i + 1, row, start_ts, created_ts, _DEMO_PAIRS[i % len(_DEMO_PAIRS)])
            bet, _created = store._add(payload, source="preview-demo", ts=created_ts)
            store._settle(bet["id"], [{"result": r} for r in _DEMO_RESULTS[row[11]]],
                          True, ts=start_ts + 10800)
            count += 1
        for j, row in enumerate(_DEMO_PENDING):
            start_ts = float(base + row[0] * 86400)
            payload = _demo_payload(25 + j, (*row, "1W"), start_ts, float(base - 3600),
                                    _DEMO_PAIRS[(j + 3) % len(_DEMO_PAIRS)])
            store._add(payload, source="preview-demo", ts=float(base - 3600))
            count += 1
        return count
