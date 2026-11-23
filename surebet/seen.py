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
            if sb.get("klass") not in (None, "confirmed"):
                continue           # neisté príležitosti (D2) idú do vlastného súboru, nie medzi nájdené surebety
            cur = self.open.get(k)
            if cur is None:
                self.open[k] = {"key": k, "home": sb.get("home"), "away": sb.get("away"), "sport": sb.get("sport"),
                                "league": sb.get("league"), "market": sb.get("market"), "start": sb.get("start"),
                                "first": now, "last": now, "max": p, "min": p, "scans": 1, "legs": _legs(sb, now)}
            else:
                cur["last"], cur["scans"] = now, cur["scans"] + 1
                cur["min"] = min(cur["min"], p)
                if p >= cur["max"]:
                    cur["max"] = p
                    if sb.get("legs"):
                        cur["legs"] = _legs(sb, now)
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


PAGE = """<!doctype html><html lang="sk"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Surebety – záznam</title><style>
body{font:15px system-ui,sans-serif;margin:0;background:#0f1115;color:#e6e6e6}main{max-width:1100px;margin:0 auto;padding:16px}
h1{font-size:20px}h2{font-size:15px;margin:0 0 8px;color:#9aa0aa;font-weight:600}
input,select,button{font:inherit;padding:7px 9px;border-radius:8px;border:1px solid #333;background:#181b22;color:inherit}
button{background:#2b6cb0;border-color:#2b6cb0;cursor:pointer}.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.card{background:#181b22;border:1px solid #262a33;border-radius:12px;padding:12px;margin:12px 0}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px}.tile{background:#11141a;border-radius:10px;padding:10px}
.tile b{display:block;font-size:24px}.meta{color:#9aa0aa;font-size:13px}a{color:#7fb3ff}
table{border-collapse:collapse;width:100%;font-size:13px}td,th{padding:6px 8px;border-bottom:1px solid #262a33;text-align:left;vertical-align:top}
th{color:#9aa0aa;font-weight:600}.num{text-align:right;font-variant-numeric:tabular-nums}.ok{color:#6fcf97}.old{color:#f2994a}
.wrap{overflow-x:auto}.cols{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:12px}</style></head><body><main>
<h1>📊 Surebety z našich zberačov <span class="meta">– všetky nájdené, aj tie, čo nešli do Telegramu</span></h1>
<div class="card"><div class="row">
<label>Obdobie <select id="h"><option value="1">1 hodina</option><option value="3">3 hodiny</option><option value="6">6 hodín</option>
<option value="24" selected>24 hodín</option><option value="72">3 dni</option><option value="168">7 dní</option></select></label>
<label>Zisk od <input id="mn" value="1" size="3"> %</label><label>Trval aspoň <input id="d" value="0" size="4"> s</label>
<button onclick="load()">Zobraziť</button><a href="/">← panel</a><span class="meta" id="msg"></span></div></div>
<div class="card"><div class="tiles" id="tiles"></div></div>
<div class="cols"><div class="card"><h2>Dvojice stávkoviek</h2><div id="pairs"></div></div>
<div class="card"><h2>Športy</h2><div id="sports"></div></div><div class="card"><h2>Trhy</h2><div id="markets"></div></div>
<div class="card"><h2>Po hodinách</h2><div id="hours"></div></div></div>
<div class="card"><h2>Surebety (od najvyššieho zisku, najviac 200)</h2><div class="wrap"><table id="rows"></table></div>
<div class="meta">Vek = ako starý bol kurz stávkovky vo chvíli najvyššieho zisku. Oranžový vek (nad 2 min) = pozor, kurz mohol byť už neplatný.</div></div></main>
<script>
const esc=s=>String(s??'').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
const dur=s=>s<90?s+' s':s<5400?Math.round(s/60)+' min':(s/3600).toFixed(1)+' h';
const tbl=o=>{const e=Object.entries(o||{});return e.length?'<table>'+e.map(([k,v])=>`<tr><td>${esc(k)}</td><td class="num">${v}</td></tr>`).join('')+'</table>':'<span class="meta">nič</span>'};
async function load(){msg.textContent='načítavam…';
 let r;try{r=await fetch(`/api/seen?hours=${h.value}&min=${+mn.value||0}&dur=${+d.value||0}&limit=200`).then(r=>r.json())}catch(e){msg.textContent='chyba načítania';return}
 msg.textContent='stav k '+new Date().toLocaleTimeString('sk');
 tiles.innerHTML=[['Spolu',r.count],['Od 3 %',r.ge3],['Od 5 %',r.ge5],['Od 10 %',r.ge10],['Práve žije',r.alive],['Stredné trvanie',dur(r.median_dur||0)],['So starým kurzom',r.old_leg]]
  .map(([k,v])=>`<div class="tile"><span class="meta">${k}</span><b>${v}</b></div>`).join('');
 pairs.innerHTML=tbl(r.pairs);sports.innerHTML=tbl(r.sports);markets.innerHTML=tbl(r.markets);hours.innerHTML=tbl(r.by_hour);
 rows.innerHTML='<tr><th class="num">Max %</th><th class="num">Min %</th><th>Trval</th><th>Od</th><th>Zápas</th><th>Trh</th><th>Stávkovky (výsledok @ kurz, vek)</th></tr>'+
  (r.rows||[]).map(x=>`<tr><td class="num"><b>${(+x.max).toFixed(2)}</b></td><td class="num">${(+x.min).toFixed(2)}</td>
   <td>${dur(x.dur||0)}${x.alive?' <span class="ok">žije</span>':''}</td><td>${new Date(x.first*1000).toLocaleString('sk',{day:'numeric',month:'numeric',hour:'2-digit',minute:'2-digit'})}</td>
   <td>${esc(x.home)} – ${esc(x.away)}<div class="meta">${esc(x.sport)}</div></td><td>${esc(x.market)}</td>
   <td>${(x.legs||[]).map(l=>`${esc(l.b)} ${esc(l.o)} @ ${l.p} <span class="${l.age>120?'old':'meta'}">(${l.age==null?'?':l.age+' s'})</span>`).join('<br>')}</td></tr>`).join('')}
load();setInterval(load,30000);
</script></body></html>"""
