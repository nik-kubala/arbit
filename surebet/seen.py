"""Trvalý záznam VŠETKÝCH nájdených prematch surebetov (aj tých, čo nešli do Telegramu) – podklad na vyhodnotenie
vlastných zberačov (11. 11. 2026). Scanner po každom skene zavolá Observer.update; surebet, ktorý 20 s nikto nevidel,
sa zapíše do surebets_seen.jsonl (prvý/posledný výskyt, max./min. zisk, počet skenov, nohy pri max. zisku s vekom kurzu).
Práve žijúce sú v surebets_seen_open.json (panel beží v inom procese). Report: summary() / GET /api/seen."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

FILE = Path("surebets_seen.jsonl")
OPEN_FILE = Path("surebets_seen_open.json")
GRACE_SEC = 20          # surebet zmizol, keď ho toľko sekúnd žiadny sken nenašiel
MAX_BYTES = 30_000_000  # potom sa súbor skráti na novšiu polovicu


def _legs(sb: dict, now: float) -> list[dict]:
    return [{"b": l.get("bookmaker"), "o": l.get("outcome"), "p": l.get("price"),
             "age": round(now - l["updated"]) if l.get("updated") else None} for l in sb.get("legs") or []]


class Observer:
    def __init__(self, path: Path = FILE, open_path: Path = OPEN_FILE):
        self.path, self.open_path = path, open_path
        self.open: dict[str, dict] = {}
        self._saved = 0.0

    def update(self, surebets: list[dict], now: float | None = None) -> int:
        """surebets = slovníky ako v state.json (key, profit, home, away, sport, market, start, legs). Vráti počet uzavretých."""
        now = now or time.time()
        for sb in surebets:
            k, p = sb.get("key"), sb.get("profit")
            if not k or p is None or sb.get("live"):
                continue
            cur = self.open.get(k)
            if cur is None:
                self.open[k] = {"key": k, "home": sb.get("home"), "away": sb.get("away"), "sport": sb.get("sport"),
                                "league": sb.get("league"), "market": sb.get("market"), "start": sb.get("start"),
                                "first": now, "last": now, "max": p, "min": p, "scans": 1, "legs": _legs(sb, now)}
            else:
                cur["last"], cur["scans"] = now, cur["scans"] + 1
                cur["min"] = min(cur["min"], p)
                if p >= cur["max"]:
                    cur["max"], cur["legs"] = p, _legs(sb, now)
        done = [k for k, v in self.open.items() if now - v["last"] > GRACE_SEC]
        if done:
            try:
                if self.path.exists() and self.path.stat().st_size > MAX_BYTES:
                    lines = self.path.read_text(encoding="utf-8").splitlines()
                    self.path.write_text("\n".join(lines[len(lines) // 2:]) + "\n", encoding="utf-8")
                with self.path.open("a", encoding="utf-8") as fh:
                    for k in done:
                        v = self.open.pop(k)
                        v["dur"] = round(v["last"] - v["first"])
                        fh.write(json.dumps(v, ensure_ascii=False) + "\n")
            except OSError:
                for k in done:
                    self.open.pop(k, None)
        if done or now - self._saved >= 15:
            self._saved = now
            try:
                tmp = self.open_path.with_suffix(".tmp")
                tmp.write_text(json.dumps({"at": now, "open": list(self.open.values())}, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, self.open_path)
            except OSError:
                pass
        return len(done)


def load(path: Path = FILE, open_path: Path = OPEN_FILE, now: float | None = None) -> list[dict]:
    now = now or time.time()
    rows = []
    try:
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except FileNotFoundError:
        pass
    try:
        cur = json.loads(open_path.read_text(encoding="utf-8"))
        if now - cur.get("at", 0) < 120:
            for v in cur.get("open") or []:
                rows.append(dict(v, dur=round(v["last"] - v["first"]), alive=True))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return rows


def _median(xs: list) -> float:
    xs = sorted(xs)
    return xs[len(xs) // 2] if xs else 0


def summary(rows: list[dict], hours: float = 24, min_profit: float = 0, min_dur: float = 0, now: float | None = None,
            limit: int = 100) -> dict:
    now = now or time.time()
    rows = [r for r in rows if now - r.get("last", 0) <= hours * 3600 and r.get("max", 0) >= min_profit and r.get("dur", 0) >= min_dur]
    pairs, sports, markets, hours_ = {}, {}, {}, {}
    for r in rows:
        pair = "+".join(sorted({str(l.get("b")) for l in r.get("legs") or []}))
        pairs[pair] = pairs.get(pair, 0) + 1
        sports[r.get("sport")] = sports.get(r.get("sport"), 0) + 1
        mk = str(r.get("market") or "").split(" ")[0]
        markets[mk] = markets.get(mk, 0) + 1
        h = time.strftime("%d.%m. %H:00", time.localtime(r.get("first", 0)))
        hours_[h] = hours_.get(h, 0) + 1
    old = [r for r in rows if any((l.get("age") or 0) > 120 for l in r.get("legs") or [])]
    return {"hours": hours, "min_profit": min_profit, "min_dur": min_dur, "count": len(rows),
            "ge3": sum(1 for r in rows if r.get("max", 0) >= 3), "ge5": sum(1 for r in rows if r.get("max", 0) >= 5),
            "ge10": sum(1 for r in rows if r.get("max", 0) >= 10), "alive": sum(1 for r in rows if r.get("alive")),
            "median_dur": _median([r.get("dur", 0) for r in rows]), "old_leg": len(old),
            "pairs": dict(sorted(pairs.items(), key=lambda x: -x[1])), "sports": sports, "markets": markets, "by_hour": hours_,
            "rows": sorted(rows, key=lambda r: -r.get("max", 0))[:limit]}
