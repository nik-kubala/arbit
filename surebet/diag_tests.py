"""Testy diagnostík mimo skenovacieho vlákna (WP4.2, plán 10.3 bod 4): sken uverejní len snapshot,
výpočty bežia na vlastnom timere (DIAG_INTERVAL_SEC) a do state.json sa pripájajú zámkom – nikdy
nesmú spomaliť sken, ani sa navzájom vymazať so zápisom skenu. Beží: python -m surebet.tests."""
import weakref
import json
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config, main
from .models import Event, Quote


class _Src:
    name = "src"
    group = "g"
    def __init__(self, events): self.events = events
    def fetch(self): return self.events


class _Notifier:
    calc_button = False
    chat_id = "1"
    def send(self, text, message_id=None): return 1
    def edit(self, mid, text): return True


def _event(id_="e1"):
    t = datetime.now(timezone.utc) + timedelta(hours=5)
    e = Event(id_, "soccer", "Liga", "Alfa FC", "Beta United", t)
    e.add_quote("h2h", "home", Quote("Bet365", 1.5))    # nie surebet: sken nemá čo odosielať/písať do histórie
    e.add_quote("h2h", "away", Quote("TipsportCZ", 2.0))
    return e


def _scanner_profile():
    # Samostatný proces: cProfile na 3.13 zasahuje aj iné vlákna a main mení globálny stav.
    with tempfile.TemporaryDirectory() as tmp:
        env = {"PYTHONPATH": str(Path(__file__).resolve().parents[1]), "DIAG_INTERVAL_SEC": "0",
               "PYTHONPYCACHEPREFIX": str(Path(tmp) / "pyc"), "HOME": tmp, "TMPDIR": tempfile.gettempdir(),
               "PHASE_B_LIVE_EXECUTION": "0", "live_enabled": "0"}

        def cli(code, *flags):
            return subprocess.run([sys.executable, "-c", code, "--demo", *flags],
                                  cwd=tmp, env=env, capture_output=True, text=True, timeout=30)

        profile = Path(tmp) / "scan_profile.txt"
        loop = cli("""
from types import SimpleNamespace
from surebet import main
main.BackgroundFeed = lambda providers: SimpleNamespace(wait=lambda timeout: None)
main._LOOP_WAKE.set()
main._PARK.set()
calls = 0
def scan(*args, **kwargs):
    global calls
    calls += 1
    if calls == 221:
        main._QUIESCE.set()
main.scan_once = scan
main.main()
assert calls == 221
""")
        assert loop.returncode == 0, loop.stderr
        assert not profile.exists(), "Trvalý skener nesmie automaticky profilovať ani pri dlhom behu"
        rejected = cli("from surebet import main; main.main()", "--profile-scan")
        assert rejected.returncode == 2, rejected.stderr
        once = cli("from surebet import main; main.main()", "--once", "--profile-scan")
        assert once.returncode == 0, once.stderr
        saved = profile.read_bytes()
        assert b"scan_once" in saved
        failed = cli("""
import sys
from surebet import main
def active():
    if hasattr(sys, "monitoring"):
        return sys.monitoring.get_tool(sys.monitoring.PROFILER_ID) is not None
    return sys.getprofile() is not None
def fail(*args, **kwargs):
    assert active()
    raise KeyboardInterrupt
main.scan_once = fail
try:
    main.main()
except KeyboardInterrupt:
    assert not active()
else:
    raise AssertionError("Prerušenie skenu sa stratilo")
""", "--once", "--profile-scan")
        assert failed.returncode == 0, failed.stderr
        assert profile.read_bytes() == saved


def run():
    _scanner_profile()
    diag_saved = main._DIAG, main.STATE_FILE, main._NEAR, main._MDIFF
    cfg_saved = config.DIAG_INTERVAL_SEC, config.SEEN_LOG, config.CRYPTO_BOOKS
    d = Path(tempfile.mkdtemp())
    main.STATE_FILE = d / "state.json"
    config.DIAG_INTERVAL_SEC = 300
    config.SEEN_LOG = False                       # záznam seen/nekrypto zbytočnosti do pracovného adresára
    config.CRYPTO_BOOKS = []
    stubs, orig = {}, {}

    def _stub(name):
        orig[name] = getattr(main, name)
        calls = {"n": 0}

        def fn(*a, **kw):
            calls["n"] += 1
            time.sleep(0.05)
            return None
        stubs[name] = calls
        setattr(main, name, fn)

    names = ("_match_diff", "_near_misses", "_pair_stats", "_coverage", "_pair_audit",
             "_league_gaps", "_market_families", "_ext_check", "_b365_budget", "_research")
    try:
        for n in names:
            _stub(n)
        main._DIAG = {"snaps": {"pre": None, "live": None}, "last_pre": 0.0, "last_live": 0.0}
        main._NEAR = {"at": 0.0, "rows": []}
        main._MDIFF = {"at": 0.0, "data": {"other": "v1"}}
        # 1) sken diagnostiky volá? ani nie – aj keby áno (10× 0,05 s sleep), musí sken trvať málo
        t0 = time.time()
        main.scan_once([_Src([_event()])], _Notifier(), {}, {})
        scan_sec = time.time() - t0
        assert sum(s["n"] for s in stubs.values()) == 0, f"sken volá diagnostiky synchronne: {stubs}"
        assert scan_sec < 0.2, f"sken trval {scan_sec:.2f} s – diagnostiky (10× 0,05 s) bežia mimo skenu (WP4.2)"
        st = json.loads(main.STATE_FILE.read_text(encoding="utf-8"))
        assert st.get("books") and "timing" in st and st.get("updated"), "kľúče panelu zo skenu musia ostať"
        assert not any(k in st for k in ("near_misses", "match_diff", "pairs")), \
            "diagnostiky do state.json patrí až z timeru, nie zo skenu"
        # 2) timer: snapshot z prebratia -> výsledky pribudnú do state.json (zámok, bez machania kľúčov skenu)
        assert main._diag_tick() is True, "prvý tick po skene musí prebehnúť"
        assert sum(stubs[n]["n"] for n in names if n != "_research") == 9, stubs
        st = json.loads(main.STATE_FILE.read_text(encoding="utf-8"))
        for k in ("pairs", "coverage", "pair_audit", "league_gaps", "market_families", "near_misses",
                  "match_diff", "ext_check", "b365_budget", "diag", "books", "timing", "updated", "settings"):
            assert k in st, f"state.json po timeri nemá {k}"
        assert st["match_diff"] == {"other": "v1"} and st["diag"]["sec"] >= 0.44, st["diag"]
        assert stubs["_research"]["n"] == 0, "LIVE research nepatrí do prematch behu"
        # 3) interval: ten istý snapshot dvakrát nie; nový až po DIAG_INTERVAL_SEC
        assert main._diag_tick() is False, "už prebratý snapshot sa nesmie počítať znova"
        consumed = _event()
        ref = weakref.ref(consumed)
        main._diag_publish([consumed], [[consumed]], continuous=True)
        del consumed
        assert ref() is None, "medzi intervalmi netreba držať starú ponuku trvalého skenera"
        queued = _event()
        ref = weakref.ref(queued)
        main._diag_publish([queued])
        del queued
        assert main._diag_tick(now=time.time() + 100) is False, "pred uplynutím intervalu nič"
        assert main._diag_tick(now=time.time() + 301) is True, "nový snapshot po intervale prebehnúť má"
        assert ref() is None, "po prebratí nesmie diagnostika vlastniť celý sken"
        # 4) LIVE snapshot: _research beží v timeri (nie v skene)
        assert main._diag_publish([_event("l")], live=True) is None
        assert main._diag_tick(now=time.time() + 999) is True
        assert stubs["_research"]["n"] == 1, f"live research beží v tickeri: {stubs}"
    finally:
        main._DIAG, main.STATE_FILE, main._NEAR, main._MDIFF = diag_saved
        config.DIAG_INTERVAL_SEC, config.SEEN_LOG, config.CRYPTO_BOOKS = cfg_saved
        for n, f in orig.items():
            setattr(main, n, f)
