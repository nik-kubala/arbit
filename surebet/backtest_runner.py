"""Backtest vetvy priamo na serveri (panel /backtest) – bez prepínania bežiaceho scannera.

Stiahne kód vetvy z GitHubu (rovnaký repozitár a token ako „Aktualizovať z GitHubu“) do backtests/<vetva>/code,
spustí v ňom `python -m surebet.replay <tap/>` nad záznamom dát a výsledok uloží. Bot ostáva na main.
"""
from __future__ import annotations

import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

from . import envfile

ROOT = Path("backtests")
TAP = Path("tap")
BRANCH_RX = re.compile(r"^[A-Za-z0-9._/-]{1,100}$")
_LOCK = threading.Lock()
_RUNNING: set[str] = set()


def safe(branch: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", branch)


def _download(branch: str, dest: Path) -> str:
    import requests
    env = envfile.read()
    repo, token = env.get("GITHUB_REPO", ""), env.get("GITHUB_TOKEN", "")
    if not repo or not token:
        raise RuntimeError("V Nastaveniach chýba GitHub repozitár alebo token.")
    r = requests.get(f"https://api.github.com/repos/{repo}/zipball/{branch}", timeout=60,
                     headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    if r.status_code != 200:
        raise RuntimeError(f"GitHub {r.status_code}: vetva neexistuje alebo nie je pushnutá")
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    commit = ""
    for info in zf.infolist():
        parts = [p for p in info.filename.replace("\\", "/").split("/") if p]
        if len(parts) < 2:
            commit = commit or (parts[0].rsplit("-", 1)[-1] if parts else "")
            continue
        commit = commit or parts[0].rsplit("-", 1)[-1]
        rel = parts[1:]
        if rel[0] != "surebet" or ".." in rel or "__pycache__" in rel or info.is_dir():
            continue
        target = dest.joinpath(*rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(info) as src, open(target, "wb") as dst:
            shutil.copyfileobj(src, dst)
    if not (dest / "surebet" / "replay.py").exists():
        raise RuntimeError("Vetva nemá surebet/replay.py (vznikla pred záznamom dát) – zlúč do nej main.")
    return commit[:7]


def _save(branch: str, data: dict) -> None:
    d = ROOT / safe(branch)
    d.mkdir(parents=True, exist_ok=True)
    (d / "result.json").write_text(json.dumps(dict(data, branch=branch), ensure_ascii=False), encoding="utf-8")


_ENV_KEEP = ("CRYPTO_", "SEND_", "MIN_", "MAX_", "LIVE_", "TAP_", "TZ", "LANG", "PYTHONPATH")


def _unit(branch: str) -> str:
    return "surebet-bt-" + safe(branch)[:40]


def _unit_active(branch: str) -> bool:
    try:
        r = subprocess.run(["systemctl", "is-active", _unit(branch)], capture_output=True, text=True, timeout=10)
        return r.stdout.strip() in ("active", "activating")
    except (OSError, subprocess.SubprocessError):
        return False


def _launch_detached(branch: str, code_dir: Path, args: list[str]) -> bool:
    """Spustí replay ako samostatnú systemd úlohu – reštart/aktualizácia panelu ju NEzabije (10. 11.: 3 backtesty
    po sebe zabil deploy počas behu). Výstup ide do out.txt/err.txt, kód skončenia do rc.txt. False = nedostupné."""
    if not shutil.which("systemd-run") or not hasattr(os, "geteuid") or os.geteuid() != 0:
        return False
    d = (ROOT / safe(branch)).resolve()
    for f in ("out.txt", "err.txt", "rc.txt"):
        (d / f).unlink(missing_ok=True)
    cmd = (f"cd {shlex.quote(str(code_dir.resolve()))} && {shlex.quote(sys.executable)} -m surebet.replay "
           f"{shlex.quote(str(TAP.resolve()))} {' '.join(shlex.quote(a) for a in args)} "
           f"> {shlex.quote(str(d / 'out.txt'))} 2> {shlex.quote(str(d / 'err.txt'))}; echo $? > {shlex.quote(str(d / 'rc.txt'))}")
    env = [f"--setenv={k}={v}" for k, v in os.environ.items() if k.startswith(_ENV_KEEP)]
    r = subprocess.run(["systemd-run", f"--unit={_unit(branch)}", "--collect", "--quiet", *env, "/bin/sh", "-c", cmd],
                       capture_output=True, text=True, timeout=30)
    return r.returncode == 0


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _finish(branch: str, started: float, commit: str, args: list[str]) -> bool:
    """Ak je hotový rc.txt, uloží výsledok (done/error) a vráti True."""
    d = ROOT / safe(branch)
    rcf = d / "rc.txt"
    try:
        if rcf.stat().st_mtime < started:                  # starý rc.txt z predchádzajúceho behu
            return False
    except OSError:
        return False
    rc = _read(rcf).strip()
    if not rc:
        return False
    out, err = _read(d / "out.txt"), _read(d / "err.txt")
    if rc == "0":
        _save(branch, {"state": "done", "started": started, "finished": time.time(), "commit": commit,
                       "args": args, "text": out[-20000:]})
    else:
        code = int(rc) if rc.lstrip("-").isdigit() else -1
        hint = "Backtest zabitý (128+signál) – pravdepodobne málo pamäte na serveri. " if code > 128 else ""
        _save(branch, {"state": "error", "started": started, "finished": time.time(), "commit": commit,
                       "text": (hint + (err or out or f"kód {rc}"))[-2000:]})
    return True


def _run(branch: str, args: list[str]) -> None:
    started = time.time()
    _save(branch, {"state": "running", "started": started})
    try:
        if not any(TAP.glob("*/*.json.gz")):
            raise RuntimeError("Záznam dát je prázdny (tap/) – počkaj aspoň 10 min po zapnutí.")
        code_dir = ROOT / safe(branch) / "code"
        commit = _download(branch, code_dir)
        _save(branch, {"state": "running", "started": started, "commit": commit, "args": args})
        if _launch_detached(branch, code_dir, args):
            # úloha beží mimo panelu; panel len čaká (ak sa reštartuje, výsledok dotiahne results())
            while time.time() - started < 3600 and not _finish(branch, started, commit, args):
                time.sleep(5)
            if not _finish(branch, started, commit, args):
                subprocess.run(["systemctl", "stop", _unit(branch)], capture_output=True, timeout=30)
                raise RuntimeError("Backtest prekročil limit 60 min.")
            return
        p = subprocess.run([sys.executable, "-m", "surebet.replay", str(TAP.resolve()), *args],
                           cwd=code_dir, capture_output=True, text=True, timeout=3600)
        if p.returncode != 0:
            if p.returncode < 0:                      # zabitý signálom (najčastejšie 9 = server nemal RAM)
                raise RuntimeError(f"Backtest zabitý signálom {-p.returncode} – pravdepodobne málo pamäte na serveri. "
                                   + (p.stderr or "")[-1000:])
            raise RuntimeError((p.stderr or p.stdout)[-1500:] or f"Backtest skončil s kódom {p.returncode}")
        _save(branch, {"state": "done", "started": started, "finished": time.time(), "commit": commit,
                       "args": args, "text": p.stdout[-20000:]})
    except Exception as e:  # noqa: BLE001
        _save(branch, {"state": "error", "started": started, "finished": time.time(), "text": str(e)[-2000:]})
    finally:
        with _LOCK:
            _RUNNING.discard(branch)


def start(branch: str, min_profit: float = 3, max_profit: float | None = None, min_duration: float = 0) -> str | None:
    """Spustí backtest na pozadí. Vráti chybu (text) alebo None."""
    if not BRANCH_RX.match(branch or "") or ".." in branch:
        return "Neplatný názov vetvy."
    with _LOCK:
        if branch in _RUNNING or _unit_active(branch):
            return "Táto vetva sa práve testuje."
        if len(_RUNNING) >= 2:
            return "Naraz bežia najviac 2 backtesty."
        _RUNNING.add(branch)
    args = [f"--min={min_profit:g}", f"--min-trvanie={min_duration:g}"]
    if max_profit:                                   # predvolene bez horného stropu (9. 11. 2026, používateľ)
        args.append(f"--max={max_profit:g}")
    threading.Thread(target=_run, args=(branch, args), daemon=True, name=f"backtest-{branch}").start()
    return None


def results() -> list[dict]:
    out = []
    for f in sorted(ROOT.glob("*/result.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            r = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        br = r.get("branch")
        if r.get("state") == "running":
            with _LOCK:
                alive = br in _RUNNING
            if not alive:                                  # panel sa medzitým reštartoval
                if br and _finish(br, r.get("started", 0), r.get("commit", ""), r.get("args", [])):
                    r = json.loads(f.read_text(encoding="utf-8"))          # úloha dobehla počas reštartu
                elif br and _unit_active(br):
                    r["running_detached"] = True                           # úloha beží ďalej mimo panelu
                else:
                    r.update(state="error", text="Prerušené (panel sa reštartoval počas behu) – spusti znova.")
        out.append(r)
    return out


PAGE = """<!doctype html><html lang="sk"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Backtest vetiev</title><style>
body{font:15px system-ui,sans-serif;margin:0;background:#0f1115;color:#e6e6e6}main{max-width:1000px;margin:0 auto;padding:16px}
h1{font-size:20px}input,button{font:inherit;padding:8px 10px;border-radius:8px;border:1px solid #333;background:#181b22;color:inherit}
button{background:#2b6cb0;border-color:#2b6cb0;cursor:pointer}.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.card{background:#181b22;border:1px solid #262a33;border-radius:12px;padding:12px;margin:12px 0}
pre{white-space:pre;overflow-x:auto;font:12px ui-monospace,monospace;margin:8px 0 0}.meta{color:#9aa0aa;font-size:13px}
a{color:#7fb3ff}</style></head><body><main>
<h1>🧪 Backtest vetiev <span class="meta">– prehratie záznamu dát kódom vetvy, bot ostáva na main</span></h1>
<div class="card"><div class="row">
<input id="b" placeholder="vetva, napr. fix/krypto-ah" size="28" value="main">
<label>min % <input id="mn" value="3" size="3"></label><label>max % <input id="mx" value="" placeholder="bez stropu" size="8"></label>
<label>min. trvanie s <input id="md" value="60" size="4"></label>
<button onclick="go()">Spustiť</button><a href="/">← panel</a></div>
<div class="meta" id="tap"></div><div class="meta" id="msg"></div></div><div id="res"></div></main>
<script>
const H={'Content-Type':'application/json','X-Panel':'1'};
const esc=s=>String(s??'').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
async function go(){const r=await fetch('/api/backtest',{method:'POST',headers:H,body:JSON.stringify({branch:b.value.trim(),
 min:+mn.value,max:mx.value?+mx.value:null,min_duration:+md.value})}).then(r=>r.json());msg.textContent=r.error||'Spustené – výsledok sa zobrazí nižšie.';load()}
async function load(){const r=await fetch('/api/backtest').then(r=>r.json());
 tap.textContent='Záznam dát: '+Object.entries(r.tap||{}).map(([k,v])=>`${k} ${v.files} súb./${v.mb} MB`).join(', ');
 res.innerHTML=(r.results||[]).map(x=>`<div class="card"><b>${esc(x.branch)}</b> <span class="meta">${esc(x.state)}
 ${x.commit?'· '+esc(x.commit):''} · ${x.started?new Date(x.started*1000).toLocaleString('sk'):''}
 ${x.finished?'· '+Math.round(x.finished-x.started)+' s':''} ${esc((x.args||[]).join(' '))}</span><pre>${esc(x.text||'beží…')}</pre></div>`).join('')}
load();setInterval(load,5000);
</script></body></html>"""
