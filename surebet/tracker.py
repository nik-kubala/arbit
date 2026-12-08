"""Sledovanie odoslaných tipov: ako dlho surebet po odoslaní do Telegramu ešte platí.

Po odoslaní sa pri každom ďalšom skene pozrieme na TIE ISTÉ kurzy (rovnaký zápas, trh, výsledok
a stávkovka) a prepočítame zisk. Keď klesne pod 0 % alebo kurz zmizne, surebet "skončil".
Výsledok (1 riadok = 1 tip) ide do tips_tracking.jsonl:

    python -m surebet.tracker            # textová správa: koľko času je na podanie oboch stávok

Presnosť = interval skenu (prematch ~15 s, live ~3 s).
"""
from __future__ import annotations

import json
import logging
import sys
import threading
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from .arbitrage import calc_stakes, leg_market as _leg_market, valid_price

log = logging.getLogger(__name__)
TRACK_FILE = Path("tips_tracking.jsonl")
CHECKPOINTS = (30, 60, 120, 300, 600)          # s po odoslaní: platí ešte?
MAX_TRACK = {False: 6 * 3600, True: 15 * 60}  # prematch / live: dlhšie už nesledovať ("vydržal")
MISSING_SCANS = 2                              # kurz chýba v toľkých skenoch za sebou = zmizol
EVENT_MISSING_SEC = 300                        # celý zápas chýba v dátach (výpadok zdroja)




def _ev_key(ev) -> str:
    proof = ev.identity_proof
    return proof.instance if proof is not None else ev.canonical_id or f"{ev.sport}|{ev.home}|{ev.away}"


def _native_quote(ev, leg, token, now):
    native = ev.identity_proof.native.get(f"{leg['book']}:{leg['fixture']}")
    if native is None:
        return None
    found = [q for outcomes in native.markets.values() for quotes in outcomes.values() for q in quotes
             if q.bookmaker == leg["book"] and q.ref == leg["fixture"] and q.trace == leg["trace"]
             and q.continuity == token and valid_price(q.price) and (q.expires is None or q.expires > now)]
    return found[0] if len(found) == 1 else None


def _best_valid(quotes):
    """Najlepší PLATNÝ kurz: neplatný (nan/inf/≤1) nesmie max() prekryť platný ani rozbiť výpočet."""
    return max((q for q in quotes if valid_price(q.price)), key=lambda x: x.price, default=None)


class TipTracker:
    def __init__(self, path: Path = TRACK_FILE):
        self.path = path
        self.active: dict[str, dict] = {}
        self._lock = threading.Lock()

    def add(self, sb, live: bool, sent_at: float | None = None) -> None:
        from .models import CONFIRMED
        from .publication import native_fields
        if getattr(sb, "klass", CONFIRMED) != CONFIRMED:
            return                      # neisté tipy (D2) sa medzi odoslanými nesledujú
        now = sent_at or time.time()
        ev = sb.event
        verified = sb.identity_verified and ev.identity_proof is not None
        rec = {
            "id": f"{'L' if live else 'P'}|{sb.key}", "live": live, "sport": ev.sport, "league": ev.league,
            "home": ev.home, "away": ev.away, "start": ev.start.isoformat(), "market": sb.market,
            "sent_at": round(now, 1), "p0": sb.profit_pct, "score": ev.score,
            **({"key": sb.key, "identity_verified_at_send": True,
                "_tokens": tuple(l.quote.continuity for l in sb.legs)} if verified else {}),
            "legs": [{"mk": _leg_market(sb.market, l.outcome), "o": l.outcome, "book": l.bookmaker,
                      "price": l.price, "age": round(now - l.updated) if l.updated else None,
                      "ts": l.updated, **(native_fields(l) if verified else {})} for l in sb.legs],
            "_ek": _ev_key(ev), "_members": list(getattr(ev, "members", None) or []),
            "_start_ts": ev.start.timestamp(), "_seen": now, "_miss": 0,
            "pmax": sb.profit_pct, "pmin": sb.profit_pct, "checks": {}, "changes": [],
        }
        with self._lock:
            if rec["id"] not in self.active:       # opätovná správa o tom istom = sledujeme pôvodný
                self.active[rec["id"]] = rec

    def tracked(self, live: bool) -> set[str]:
        """Identity sledovaných zápasov (kanonické ID / mená) AJ ID členov ich skupín (#13) –
        verifikátor (is_tracked) tak pozná tip aj po tom, čo sa skupine zmení canonical_id."""
        with self._lock:
            out = {r["_ek"] for r in self.active.values() if r["live"] == live}
            out.update(str(m) for r in self.active.values() if r["live"] == live
                       for m in r.get("_members") or [])
            return out

    def update(self, events: list, live: bool) -> None:
        now = time.time()
        index = {_ev_key(e): e for e in events}
        by_member: dict[str, list] = {}
        for e in events:                        # identita cez ID členov: tretí zdroj do skupiny nič nepokazí (13. 11.)
            for m in getattr(e, "members", None) or []:
                by_member.setdefault(str(m), []).append(e)
        with self._lock:
            recs = [r for r in self.active.values() if r["live"] == live]
        for r in recs:
            age = now - r["sent_at"]
            ev = index.get(r["_ek"])
            if ev is None and r["_members"] and not r.get("identity_verified_at_send"):
                cand = [e for m in r["_members"] for e in by_member.get(m, [])
                         if e.sport == r["sport"] and abs(e.start.timestamp() - r["_start_ts"]) < 3600]
                if len(cand) == 1 or (cand and all(c.start == cand[0].start and c.home == cand[0].home
                                                 and c.away == cand[0].away for c in cand[1:])):
                    ev = cand[0]
            if r.get("identity_verified_at_send") and (ev is None or ev.identity_proof is None):
                self._finish(r, r["_seen"], "aktuálna identita už nie je doložená", alive=None)
                continue
            if not live and now >= r["_start_ts"]:
                self._finish(r, now, "zápas začal (stále platil)", alive=True)
                continue
            if ev is None:
                if now - r["_seen"] > EVENT_MISSING_SEC:
                    self._finish(r, r["_seen"], "zápas zmizol z dát", alive=None)
                continue
            if live and r.get("score") is not None and ev.score != r["score"]:
                self._finish(r, now, "zmena skóre", alive=False)
                continue
            r["_seen"] = now
            prices, changed, missing = [], [], []
            for i, leg in enumerate(r["legs"]):
                if r.get("identity_verified_at_send"):
                    q = _native_quote(ev, leg, r["_tokens"][i], now)
                else:
                    q = _best_valid(q for q in ev.markets.get(leg["mk"], {}).get(leg["o"], [])
                                    if q.bookmaker == leg["book"])
                if q is None:
                    missing.append(leg["book"])
                    continue
                if q.updated and leg.get("ts") and q.updated < leg["ts"] - 1:
                    # starší kurz ako ten, ktorý už poznáme (napr. starý výpis ligy Bet365 po overení
                    # čerstvým detailom) – nie je to zmena, nechaj posledný známy
                    if valid_price(leg.get("now", leg["price"])):
                        prices.append(leg.get("now", leg["price"]))
                    else:
                        missing.append(leg["book"])
                    continue
                p = q.price
                if q.updated:
                    leg["ts"] = q.updated
                prices.append(p)
                if abs(p - leg.get("now", leg["price"])) > 1e-9:
                    changed.append(f"{leg['book']} {leg.get('now', leg['price'])}→{p}")
                leg["now"] = p
            if missing or len(r["legs"]) < 2 or len(prices) != len(r["legs"]) or not all(valid_price(p) for p in prices):
                r["_miss"] += 1
                if r["_miss"] >= MISSING_SCANS:
                    self._finish(r, now, "kurz zmizol: " + ", ".join(sorted(set(missing))), alive=False)
                continue
            try:
                profit, _ = calc_stakes(prices, 100)
            except ValueError:
                r["_miss"] += 1
                if r["_miss"] >= MISSING_SCANS:
                    self._finish(r, now, "neplatný kurz: " + ", ".join(repr(p) for p in prices if not valid_price(p)),
                                 alive=False)
                continue
            r["_miss"] = 0        # #11: reset AŽ po úspešnom calc — predtým sa pult nikdy nedosiahol
            profit = round(profit, 2)
            r["pmax"], r["pmin"] = max(r["pmax"], profit), min(r["pmin"], profit)
            if profit >= 0:
                r["plast"] = profit
            if changed:
                r["changes"].append([round(age), profit, changed])
            for c in CHECKPOINTS:
                if age >= c and str(c) not in r["checks"]:
                    r["checks"][str(c)] = profit if profit >= 0 else None
            if profit < 0:
                self._finish(r, now, ("zmenil sa kurz: " + ", ".join(changed)) if changed else "zisk < 0",
                             alive=False)
            elif age >= MAX_TRACK[live]:
                self._finish(r, now, "stále platí (koniec sledovania)", alive=True)

    def _finish(self, r: dict, end: float, reason: str, alive: bool | None) -> None:
        with self._lock:
            if self.active.pop(r["id"], None) is None:
                return
        life = max(0.0, end - r["sent_at"])
        for c in CHECKPOINTS:                       # čo sme nestihli zmerať, doplniť podľa konca
            if str(c) not in r["checks"] and alive is not None:
                # do konca platil -> aj v tomto čase; skončil skôr -> už neplatil
                r["checks"][str(c)] = r.get("plast", r["p0"]) if (alive or life >= c) else None
        out = {k: v for k, v in r.items() if not k.startswith("_")}
        out.update(end_at=round(end, 1), life=round(life), reason=reason, alive_end=alive)
        try:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(out, ensure_ascii=False) + "\n")
        except OSError:
            log.exception("Zápis sledovania tipov zlyhal")


# ---------------------------------------------------------------------- vyhodnotenie

def load(path: str | Path = TRACK_FILE) -> list[dict]:
    rows = []
    p = Path(path)
    if p.exists():
        with p.open(encoding="utf-8") as fh:
            for line in fh:
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    return rows


def _fmt(sec: float) -> str:
    sec = int(sec)
    if sec < 60:
        return f"{sec} s"
    if sec < 3600:
        return f"{sec // 60} min {sec % 60:02d} s"
    return f"{sec // 3600} h {sec % 3600 // 60:02d} min"


def _pair(r: dict) -> str:
    return " + ".join(sorted({("Tipsport" if l["book"] == "TipsportCZ" else l["book"]) for l in r["legs"]}))


def _block(title: str, rows: list[dict]) -> list[str]:
    rows = [r for r in rows if r.get("alive_end") is not None]
    if not rows:
        return []
    lines = [f"\n{title}  ({len(rows)} tipov)"]
    life = sorted(r["life"] for r in rows)
    lines.append(f"  medián: vydržal {_fmt(life[len(life) // 2])}")
    stat = []
    for c in CHECKPOINTS:
        ok = sum(1 for r in rows if r["checks"].get(str(c)) is not None)
        stat.append(f"{_fmt(c)}: {ok / len(rows) * 100:.0f} %")
    lines.append("  ešte platil po  " + " · ".join(stat))
    groups = defaultdict(list)
    for r in rows:
        groups[_pair(r)].append(r)
    lines.append(f"  {'stávkovky':34s} {'tipov':>5s} {'medián':>12s} {'po 30 s':>8s} {'po 60 s':>8s}")
    for g, rs in sorted(groups.items(), key=lambda x: -len(x[1])):
        d = sorted(r["life"] for r in rs)
        a30 = sum(1 for r in rs if r["checks"].get("30") is not None) / len(rs) * 100
        a60 = sum(1 for r in rs if r["checks"].get("60") is not None) / len(rs) * 100
        lines.append(f"  {g[:34]:34s} {len(rs):5d} {_fmt(d[len(d) // 2]):>12s} {a30:7.0f} % {a60:7.0f} %")
    ends = defaultdict(int)
    for r in rows:
        reason = r["reason"].split(":")[0]
        if reason.startswith("zmenil sa kurz"):
            first = {c.split(" ")[0] for c in r["reason"].split(":", 1)[1].split(",")} if ":" in r["reason"] else set()
            reason = "zmenil kurz: " + "/".join(sorted(first))
        ends[reason] += 1
    lines.append("  prečo skončil:")
    for k, v in sorted(ends.items(), key=lambda x: -x[1])[:8]:
        lines.append(f"    {k[:44]:44s} {v:4d}  ({v / len(rows) * 100:.0f} %)")
    return lines


def report(path: str | Path = TRACK_FILE, active: int = 0) -> str:
    rows = load(path)
    if not rows:
        return ("Zatiaľ žiadne vyhodnotené tipy. Každý odoslaný tip sa sleduje, kým neprestane platiť "
                f"– výsledky budú po prvých tipoch.{f' Práve sa sleduje: {active}.' if active else ''}")
    first = datetime.fromtimestamp(min(r["sent_at"] for r in rows)).strftime("%d. %m. %H:%M")
    lines = [f"Ako dlho tipy po odoslaní platili – {len(rows)} tipov od {first}"
             + (f", práve sa sleduje {active}" if active else ""),
             "„Platí“ = s tými istými kurzmi u tých istých stávkoviek je zisk stále ≥ 0 %.",
             "Presnosť: prematch ~15 s, live ~3 s."]
    lines += _block("PREMATCH", [r for r in rows if not r["live"]])
    lines += _block("LIVE", [r for r in rows if r["live"]])
    recent = sorted(rows, key=lambda r: -r["sent_at"])[:15]
    lines.append("\nPosledné tipy")
    for r in recent:
        t = datetime.fromtimestamp(r["sent_at"]).strftime("%d.%m. %H:%M")
        lines.append(f"  {t}  {'LIVE ' if r['live'] else ''}{r['home']} – {r['away']} · {r['market']} · "
                     f"{r['p0']:.2f} % · {_pair(r)} → vydržal {_fmt(r['life'])} ({r['reason']})")
    return "\n".join(lines)


if __name__ == "__main__":
    print(report(sys.argv[1] if len(sys.argv) > 1 else TRACK_FILE))
