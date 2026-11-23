"""Kontrola regresií: každých pár minút zapíše kľúčové čísla (podľa verzie kódu) a porovná verzie medzi sebou,
aby bolo vidieť, či nová úprava nezhoršila to, čo už fungovalo. Len číta stav scannera, nič v ňom nemení."""
from __future__ import annotations

import json
import statistics
import time
from pathlib import Path

HIST = Path("regression_history.jsonl")
BASE = Path("regression_baseline.json")
EVERY_SEC = 300
KEEP_DAYS = 14


def _load(name):
    try:
        return json.loads(Path(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def commit() -> str:
    return (_load("VERSION.json").get("commit") or "")[:7] or "neznáma"


def _tips(now: float, since: float) -> tuple[int, int]:
    """(do Telegramu, tiché) odoslané od `since`."""
    loud = silent = 0
    try:
        with Path("surebets_history.jsonl").open(encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("klass") not in (None, "confirmed"):
                    continue      # neisté tipy (D2) sa do štatistiky potvrdených nerátajú
                if since <= r.get("sent_at", 0) <= now:
                    silent += 1 if r.get("silent") else 0
                    loud += 0 if r.get("silent") else 1
        return loud, silent
    except OSError:
        return 0, 0


def take_snapshot(errors: int | None = None, now: float | None = None) -> dict | None:
    """Jeden záznam; None, keď scanner nemá čerstvý stav."""
    now = now or time.time()
    st = _load("state.json")
    if not st.get("updated") or now - st["updated"] > 900:
        return None
    bk = st.get("books") or {}
    ps = ((st.get("b365_budget") or {}).get("pulsescore_10min")) or {}
    loud, silent = _tips(now, now - 3600)
    return {"ts": round(now), "commit": commit(), "scan_s": st.get("scan_seconds"),
            "age": {b: round(v["age_med"]) for b, v in bk.items() if v.get("age_med") is not None},
            "quotes": sum(v.get("quotes", 0) for v in bk.values()), "books": sorted(bk),
            "p429": ps.get("pct429"), "ps_req": ps.get("requests"), "events": st.get("events"),
            "tips_1h": loud, "silent_1h": silent, "errors": errors}


def record(errors: int | None = None, now: float | None = None) -> dict | None:
    """Zapíše snímku, ak od poslednej uplynulo EVERY_SEC; stará história sa po KEEP_DAYS orezáva."""
    now = now or time.time()
    rows = read()
    if rows and now - rows[-1]["ts"] < EVERY_SEC - 5:
        return None
    s = take_snapshot(errors, now)
    if not s:
        return None
    keep = [r for r in rows if r["ts"] > now - KEEP_DAYS * 86400]
    keep.append(s)
    tmp = HIST.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in keep), encoding="utf-8")
    tmp.replace(HIST)
    return s


def read() -> list[dict]:
    try:
        out = []
        for line in HIST.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
        return out
    except OSError:
        return []


def _med(xs):
    xs = [x for x in xs if x is not None]
    return round(statistics.median(xs), 1) if xs else None


def summarize(rows: list[dict]) -> list[dict]:
    """Po jednej položke na verziu kódu (v poradí, ako sa nasadzovali)."""
    out: dict[str, list[dict]] = {}
    for r in rows:
        out.setdefault(r["commit"], []).append(r)
    res = []
    for c, rs in out.items():
        hours = (rs[-1]["ts"] - rs[0]["ts"]) / 3600 + EVERY_SEC / 3600
        loud, _ = _tips(rs[-1]["ts"], rs[0]["ts"] - EVERY_SEC)
        ages: dict[str, list] = {}
        for r in rs:
            for b, a in (r.get("age") or {}).items():
                ages.setdefault(b, []).append(a)
        res.append({"commit": c, "from": rs[0]["ts"], "to": rs[-1]["ts"], "snaps": len(rs), "hours": round(hours, 1),
                    "tips_per_h": round(loud / hours, 2) if hours >= 0.5 else None,
                    "p429": _med([r.get("p429") for r in rs]), "scan_s": _med([r.get("scan_s") for r in rs]),
                    "quotes": _med([r.get("quotes") for r in rs]), "errors": _med([r.get("errors") for r in rs]),
                    "age": {b: _med(a) for b, a in ages.items()}})
    return sorted(res, key=lambda x: x["from"])


# (kľúč, názov, menšie je lepšie, tolerancia: relatívna)
_WATCH = [("p429", "Odmietnutia 429 Bet365 (%)", True, 0.5), ("scan_s", "Trvanie skenu (s)", True, 0.5),
          ("errors", "Chyby v logu", True, 1.0), ("tips_per_h", "Tipov do Telegramu za hodinu", False, 0.4),
          ("quotes", "Počet kurzov", False, 0.25)]


def compare(cur: dict, base: dict) -> list[dict]:
    """Čo je v `cur` horšie než v `base` (podľa tolerancie), vrátane čerstvosti kurzov podľa stávkovky."""
    res = []
    for k, name, lower_better, tol in _WATCH:
        a, b = cur.get(k), base.get(k)
        if a is None or b is None:
            continue
        worse = (a > b * (1 + tol) + 0.5) if lower_better else (a < b * (1 - tol) - 0.2)
        res.append({"metric": name, "now": a, "base": b, "worse": worse})
    for bk, a in (cur.get("age") or {}).items():
        b = (base.get("age") or {}).get(bk)
        if a is not None and b is not None:
            res.append({"metric": f"Vek kurzov {bk} (s)", "now": a, "base": b, "worse": a > b * 1.5 + 30})
    return res


def baseline() -> str:
    return _load(BASE).get("commit", "")


def set_baseline(c: str) -> None:
    BASE.write_text(json.dumps({"commit": c[:7], "set": round(time.time())}), encoding="utf-8")


def report() -> dict:
    sums = summarize(read())
    base_c = baseline()
    cur = sums[-1] if sums else None
    base = next((s for s in sums if s["commit"] == base_c), None) or (sums[-2] if len(sums) > 1 else None)
    diff = compare(cur, base) if cur and base and cur["commit"] != base["commit"] else []
    return {"now": time.time(), "versions": sums, "current": cur["commit"] if cur else None,
            "baseline": base["commit"] if base else None, "baseline_set": bool(base_c), "diff": diff,
            "worse": [d["metric"] for d in diff if d["worse"]]}


PAGE = r'''<!doctype html><html lang="sk"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kontrola verzií – Surebet</title><style>
:root{color-scheme:dark}*{box-sizing:border-box}body{font:15px system-ui;background:#101827;color:#e5eaf3;margin:0}main{max-width:1100px;margin:auto;padding:16px}
h1{font-size:24px;margin:14px 0}.card{background:#182236;border-radius:12px;padding:14px;margin:12px 0;overflow-x:auto}table{border-collapse:collapse;width:100%}
td,th{padding:6px 8px;text-align:right;border-bottom:1px solid #26344f;white-space:nowrap}td:first-child,th:first-child{text-align:left}
.bad{color:#ff7b7b}.ok{color:#6fdc8c}.muted{color:#93a0b8;font-size:13px}button{background:#2d4a8a;color:#fff;border:0;border-radius:8px;padding:7px 12px;cursor:pointer}a{color:#8ab4ff}
</style><main><a href="/">← Surebet panel</a><h1>Kontrola verzií</h1>
<div class="card" id="sum">Načítavam…</div><div class="card"><b>Porovnanie s dobrou verziou</b><div id="diff"></div></div>
<div class="card"><b>Verzie kódu (od najstaršej)</b><div id="ver"></div>
<p class="muted">Čísla sa zapisujú každých 5 min podľa verzie, ktorá práve beží. Verzia musí bežať aspoň ~1 h, aby boli čísla vypovedajúce. „Dobrá verzia“ = tá, ktorú si označíš ako fungujúcu; ak žiadnu, porovnáva sa s predchádzajúcou.</p></div></main><script>
const $=id=>document.getElementById(id),esc=x=>String(x??'–').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function call(p,o){const r=await fetch(p,o);if(r.status===401){location.href='/login';throw Error('login')}return r.json()}
async function mark(c){await call('/api/regression/baseline',{method:'POST',headers:{'X-Panel':'1','Content-Type':'application/json'},body:JSON.stringify({commit:c})});draw()}
async function draw(){const j=await call('/api/regression');const t=x=>new Date(x*1000).toLocaleString('sk-SK',{day:'numeric',month:'numeric',hour:'2-digit',minute:'2-digit'});
$('sum').innerHTML=!j.current?'Zatiaľ nie sú zapísané žiadne snímky (prvá do ~5 min po štarte panela).':j.baseline&&j.baseline!==j.current?
 (j.worse.length?'<b class="bad">⚠️ Verzia '+esc(j.current)+' je horšia než '+esc(j.baseline)+' v: '+esc(j.worse.join(', '))+'</b>':'<b class="ok">✅ Verzia '+esc(j.current)+' nie je horšia než '+esc(j.baseline)+'</b>'):
 '<b>Beží verzia '+esc(j.current)+'.</b> Zatiaľ nie je s čím porovnať.';
$('diff').innerHTML=j.diff.length?'<table><tr><th>Ukazovateľ</th><th>Teraz</th><th>Dobrá verzia</th><th></th></tr>'+j.diff.map(d=>'<tr><td>'+esc(d.metric)+'</td><td>'+esc(d.now)+'</td><td>'+esc(d.base)+'</td><td class="'+(d.worse?'bad':'ok')+'">'+(d.worse?'horšie':'ok')+'</td></tr>').join('')+'</table>':'<span class="muted">Nie je čo porovnať.</span>';
$('ver').innerHTML='<table><tr><th>Verzia</th><th>Od</th><th>Hodín</th><th>Tipov/h</th><th>429 %</th><th>Sken s</th><th>Kurzov</th><th>Chyby</th><th></th></tr>'+j.versions.map(v=>'<tr><td>'+esc(v.commit)+(v.commit===j.baseline?' ⭐':'')+'</td><td>'+t(v.from)+'</td><td>'+esc(v.hours)+'</td><td>'+esc(v.tips_per_h)+'</td><td>'+esc(v.p429)+'</td><td>'+esc(v.scan_s)+'</td><td>'+esc(v.quotes)+'</td><td>'+esc(v.errors)+'</td><td><button onclick="mark(\''+esc(v.commit)+'\')">Označiť ako dobrú</button></td></tr>').join('')+'</table>'}
draw();setInterval(draw,30000)
</script></html>'''
