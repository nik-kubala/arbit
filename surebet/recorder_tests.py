"""Testy záznamu identít zápasov (WP0.7, plán 11.3): žiadny request na sieť, vylúčené polia,
atómový zápis, kadencia a len zmeny, retencia, limity, výnimka nezastaví sken, vypnutý záznam."""
from __future__ import annotations

import gzip
import json
import os
import queue
import sys
import tempfile
import time
import threading
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from . import identity_recorder as IR
from .models import Event, Quote

T0 = datetime(2030, 1, 1, 18, 0, tzinfo=timezone.utc)
NOW = time.time()   # vek kurzov = at - updated, musí byť reálny čas


def _ev(away: str = "Spartak", live: bool = False) -> Event:
    ev = Event(f"Bet365:Slovan-{away}", "soccer", "Corgoň liga", "Slovan", away, T0, live=live)
    ev.competition_id = "ufo:tour:0w-123"
    ev.start_real = True
    ev.refs = {"sportradar": "68932630"}
    ev.add_quote("h2h", "home", Quote("Bet365", 2.1, updated=NOW,
                                      link="https://bet365.com/#/AS/1/?sid=XYZ",
                                      slip="https://b365.slip/af?token=abc",
                                      where="Hlavné trhy", trace="ps|h2h|sr:1", expires=NOW + 600))
    ev.add_quote("h2h", "draw", Quote("TipsportCZ", 3.3, updated=NOW))
    ev.add_quote("h2h", "away", Quote("TipsportCZ", 3.6, updated=NOW))
    ev.add_quote("totals_2.5", "over", Quote("Bet365", 1.9, updated=NOW))   # vedľajší trh: nezapisuje sa
    if live:
        ev.score, ev.clock = "1-0", "67'"
    return ev


def _lines(path: Path) -> list[dict]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def _drain(rec: IR.IdentityRecorder, timeout: float = 5.0) -> None:
    """Synchrónne spracuje frontu aj čakajúce dávky; kadenciu (voliteľné) _interval
    si test prepisuje na ~0, aby čakanie nebolo potrebné."""
    deadline = time.time() + timeout
    while True:
        while not rec._q.empty():
            rec._step()
        if not rec._pending:
            return
        assert time.time() < deadline, "rekordér čaká na kadenciu, ktorú test neprepísal"


def _write_gz(path: Path, text: str) -> None:
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        fh.write(text)


class _TestQueue(queue.Queue):
    def get(self, *args, **kwargs):
        batch = super().get(*args, **kwargs)
        if batch is None:
            raise SystemExit
        return batch


class _TwoBatches(IR.IdentityRecorder):
    """Skutočný _loop aj _step; pri treťom čakaní už obe dávky prešli spracovaním."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._q = _TestQueue(self._q.maxsize)
        self.drained = threading.Event()
        self.remaining = 2

    def _step(self):
        if self._thread is not None:
            if not self.remaining:
                self.drained.set()
            self.remaining -= 1
        super()._step()

    def close(self):
        if self._thread is None:
            return
        self._q.put_nowait(None)  # zobudí aj prvé či druhé čakanie pri predčasnej chybe
        self._thread.join(2)
        if self._thread.is_alive():
            if (exc := sys.exception()) is not None:
                exc.add_note("Vlákno rekordéra sa neukončilo")
            else:
                raise AssertionError("Vlákno rekordéra sa neukončilo")


def run() -> None:
    import surebet.config as cfg

    # 1. Záznam ide z obyčajných listov Eventov; requests.request nesmie byť zavolaný.
    import requests
    import requests.sessions
    _orig = requests.sessions.Session.request
    requests.sessions.Session.request = \
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("rekordér volá sieť"))
    try:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rec = IR.IdentityRecorder(root=tmp)
            rec._interval = lambda phase: 0      # test nestríhá kadenciu reálneho času
            rec.capture([[_ev()]], "prematch")
            assert rec._thread is None            # bez start() nič nebeží na pozadí
            _drain(rec)
            f = next(tmp.glob("*.jsonl.gz"))
            lines = _lines(f)
            assert len(lines) == 1, lines
            r = lines[0]
            # polia podľa plánu 11.3
            # fixture_id = holé ID zdroja; identitu skladá evaluator ako bookmaker:fixture_id (#17)
            assert r["fixture_id"] == "Slovan-Spartak", r
            assert f"{r['bookmaker']}:{r['fixture_id']}" == "Bet365:Slovan-Spartak" == _ev().id, r
            assert r["phase"] == "prematch" and r["bookmaker"] == "Bet365", r
            assert r["family"] in ("Tipsport", "Bet365"), r   # rodinu určuje arbitrage.book_family
            assert r["sport"] == "soccer" and r["league"] == "Corgoň liga", r
            assert r["competition_id"] == "ufo:tour:0w-123", r
            assert r["home"] == "Slovan" and r["away"] == "Spartak", r
            assert abs(r["start"] - T0.timestamp()) < 1, r
            assert r["start_real"] is True and r["refs"] == {"sportradar": "68932630"}, r
            assert r["score"] is None and r["clock"] is None, r
            assert len(r["prices"]) == 3, r                       # len hlavný trh (h2h)
            assert {p["outcome"] for p in r["prices"]} == {"home", "draw", "away"}, r["prices"]
            assert r["prices"][0]["bookmaker"] == "Bet365" and 0 <= r["prices"][0]["age"] < 60, r["prices"]
            # vylúčené polia: odkazy, tikety, where, trace, sid, tokeny, cookie, URL s query
            raw = next(tmp.glob("*.jsonl.gz")).read_bytes()
            text = gzip.decompress(raw).decode("utf-8")
            for bad in ("bet365.com", "slip", "token", "sid", "cookie", "trace", "where",
                        "Hlavné trhy", "XYZ", "abc", "?"):
                assert bad not in text, f"vylúčené pole {bad!r} v zázname: {text}"
    finally:
        requests.sessions.Session.request = _orig

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        rec = IR.IdentityRecorder(root=tmp)
        rec._interval = lambda phase: 0
        # 2. LIVE fáza: skóre/clock sa zapíšu; h2h_regtime má prednosť pred h2h
        ev = _ev(live=True)
        for out in ("home", "draw", "away"):
            ev.add_quote("h2h_regtime", out, Quote("Tipos", 2.5, updated=NOW))
        rec.capture([[ev]], "live")
        _drain(rec)
        r = _lines(next(tmp.glob("*.jsonl.gz")))[0]
        assert r["phase"] == "live" and r["score"] == "1-0" and r["clock"] == "67'", r
        assert all(p["bookmaker"] == "Tipos" for p in r["prices"]) and len(r["prices"]) == 3, r
        assert {p["outcome"] for p in r["prices"]} == {"home", "draw", "away"}, r["prices"]

        # 3. Zmeny: nezmenený fixture sa druhýkrát nezapisuje, zmenený áno (hash per fixture)
        rec.capture([[_ev()]], "prematch")                    # iný fixture (iné away) = nový riadok
        _drain(rec)
        rec.capture([[_ev(away="Spartak")]], "live")         # tá istá identita v inej fáze = nový riadok
        _drain(rec)
        rec.capture([[_ev(away="Spartak")]], "live")         # identická snímka = nič
        _drain(rec)
        f = next(tmp.glob("*.jsonl.gz"))
        rs = _lines(f)
        assert len(rs) == 3, rs
        assert {r["away"] for r in rs} == {"Spartak"}, rs
        # vek kurzu sa mení, dáta nie -> žiadny riadok (hash bez veku)
        ev2 = _ev(away="Spartak")
        ev2.markets["h2h"]["draw"][0].updated = NOW + 5
        rec.capture([[ev2]], "live")
        _drain(rec)
        assert len(_lines(f)) == 3, "zmena veku kurzu zapísala zbytočný riadok"

        # 4. Atómovosť: po flushi nezostáva .tmp a súbor je celý parsovateľný
        assert not list(tmp.glob("*.tmp")), "zostal dočasný súbor"

    # 5. Plná fronta: dávka sa zahodí a spočíta, nič nespadne
    rec = IR.IdentityRecorder(root=Path(tempfile.mkdtemp()), queue_max=1)
    rec._q.put_nowait(("prematch", time.time(), []))
    rec.capture([[_ev()]], "prematch")                       # fronta plná -> drop
    assert rec.dropped == 1, rec.dropped
    rec._step()
    assert rec._q.empty()

    # 6. Reštart uprostred hodiny: existujúci súbor sa dotiahne a nové riadky sa pripoja
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        first = IR.IdentityRecorder(root=tmp)
        first._interval = lambda phase: 0
        first.capture([[_ev(away="A")]], "prematch")
        _drain(first)
        second = IR.IdentityRecorder(root=tmp)               # nová inštancia pred koncom hodiny
        second._interval = lambda phase: 0
        second.capture([[_ev(away="B")]], "prematch")
        _drain(second)
        assert len(_lines(next(tmp.glob("*.jsonl.gz")))) == 2, "po reštarte sa zapísané riadky stratili"
        # rovnaký fixture znova = bez zmeny (hashy dotiahnuté z nového zapisu druhej inštancie)
        second.capture([[_ev(away="A")]], "prematch")
        _drain(second)
        assert len(_lines(next(tmp.glob("*.jsonl.gz")))) == 2, "po reštarte sa ten istý zápas duplikoval"

    # 7. Retencia: starší než IDENTITY_RECORDER_KEEP_DAYS sa zmaže, aktuálny ostáva
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        old = tmp / "20200101-00.jsonl.gz"
        _write_gz(old, '{"x": 1}\n')
        os.utime(old, (time.time() - 30 * 86400,) * 2)
        rec = IR.IdentityRecorder(root=tmp)
        rec._interval = lambda phase: 0
        rec.capture([[_ev()]], "prematch")
        _drain(rec)
        assert not old.exists(), "starý záznam sa nezmazal"
        assert list(tmp.glob("*.jsonl.gz")), "aktuálny záznam zmizol"

    # 8. Limit veľkosti: IDENTITY_RECORDER_MAX_MB=0 zastaví záznam; capture potom už nič nepridá
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        rec = IR.IdentityRecorder(root=tmp)
        rec._interval = lambda phase: 0
        _mb = cfg.IDENTITY_RECORDER_MAX_MB
        cfg.IDENTITY_RECORDER_MAX_MB = 0
        try:
            rec.capture([[_ev()]], "prematch")
            _drain(rec)
            assert rec.stopped == "max_mb", rec.stopped
            assert rec.status()["stopped"] == "max_mb"
            n = rec.records
            rec.capture([[_ev(away="ines")]], "prematch")     # zastavený: hneď zahodené vo frontě
            _drain(rec) if not rec._q.empty() else None
            assert rec.records == n, "po zastavení sa ešte zapisovalo"
        finally:
            cfg.IDENTITY_RECORDER_MAX_MB = _mb

    # 9. Výnimka: nečistý vstup nezabije rekordér a ďalšie kolo funguje
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        rec = _TwoBatches(root=tmp)
        rec._interval = lambda phase: 0
        rec.capture([[_ev(away="A")]], "prematch")
        _drain(rec)
        rec._last_flush.pop("prematch", None)                 # kadencia: flush hneď, bez reálneho čakania
        rec._q.put(("prematch", time.time(), "nie-zoznam"))   # str namiesto listu -> výnimka
        rec.start()
        try:
            rec.capture([[_ev(away="B")]], "prematch")
            assert rec.drained.wait(10) and rec.records >= 2 and rec._thread.is_alive(), \
                f"výnimka zabila vlákno alebo nezapisuje; records={rec.records}"
            assert any(r["away"] == "B" for file in tmp.glob("*.jsonl.gz") for r in _lines(file))
        finally:
            rec.close()

    # 10. Vypnutý záznam: hook nič nevytvorí, nič nezapíše, status hlási vypnuté
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _old, cfg.IDENTITY_RECORDER = cfg.IDENTITY_RECORDER, False
        IR._RECORDER = None
        try:
            IR.capture([[_ev()]], "prematch")
            assert IR._RECORDER is None, "vypnutý záznam vytvoril rekordér"
            st = IR.status()
            assert st == {"enabled": False, "records": 0, "dropped": 0, "disk_mb": 0.0, "stopped": None}, st
            assert not list(tmp.glob("*.jsonl.gz"))
        finally:
            cfg.IDENTITY_RECORDER = _old
            IR._RECORDER = None

    # 11. Status a zip pre panel
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        rec = IR.IdentityRecorder(root=tmp)
        rec._interval = lambda phase: 0
        rec.capture([[_ev()]], "prematch")
        _drain(rec)
        st = rec.status()
        assert st["records"] == 1 and st["dropped"] == 0 and st["stopped"] is None \
            and st["disk_mb"] >= 0 and list(tmp.glob("*.jsonl.gz")), st
        import io
        import zipfile
        with zipfile.ZipFile(io.BytesIO(IR.zip_bytes(root=tmp))) as zf:
            names = [n for n in zf.namelist() if n.endswith(".jsonl.gz")]
            assert names and len(zipf_n := zf.read(names[0])) > 0, zf.namelist()
            assert gzip.decompress(zipf_n).decode("utf-8").startswith("{")        # obsah sedí

    # 12. scan_for_secrets: vlastný záznam čistý; token, sid, URL s query sa nájdu
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        rec = IR.IdentityRecorder(root=tmp)
        rec._interval = lambda phase: 0
        rec.capture([[_ev()]], "prematch")
        _drain(rec)
        clean = next(tmp.glob("*.jsonl.gz"))
        assert IR.scan_for_secrets(clean) == [], IR.scan_for_secrets(clean)
        bad = tmp / "bad.jsonl.gz"
        _write_gz(bad, '{"sid": "XYZ12345", "url": "https://x.sk/a?b=c"}\n' + '{"event_id": "e1"}\n')
        hits = IR.scan_for_secrets(bad)
        assert len(hits) == 2 and any("seden" in h for h in hits) and any("query" in h for h in hits), hits
        plain = tmp / "plain.txt"
        plain.write_text('{"token": "eyJhbGciOiJIUzI1NiJ9.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"}\n',
                         encoding="utf-8")
        hits2 = IR.scan_for_secrets(plain)
        assert hits2 and any("JWT" in h for h in hits2), hits2

    # 13. Zapnutý modulový hook vytvorí spoločnú inštanciu; zapisuje do dočasného adresára testu
    _old = cfg.IDENTITY_RECORDER
    _oldd = cfg.IDENTITY_RECORDER_DIR
    with tempfile.TemporaryDirectory() as td, patch.object(IR, "IdentityRecorder", _TwoBatches):
        cfg.IDENTITY_RECORDER, cfg.IDENTITY_RECORDER_DIR = True, str(Path(td) / "ir")
        try:
            IR._RECORDER = None
            IR.capture([[_ev()]], "prematch")
            _first = IR._RECORDER
            IR.capture([[_ev(away="X")]], "prematch")
            assert IR._RECORDER is _first and IR.status()["enabled"] is True
            assert _first.drained.wait(10)
            _first.stopped = "max_mb"
            assert IR.status()["stopped"] == "max_mb"
        finally:
            cfg.IDENTITY_RECORDER, cfg.IDENTITY_RECORDER_DIR = _old, _oldd
            if IR._RECORDER is not None:
                IR._RECORDER.close()
            IR._RECORDER = None

    # 14. Chyba vnútri hooku sa nikdy nedostane do skenovacieho vlákna
    class _Broken:
        def capture(self, sources, phase):
            raise RuntimeError("rozbil som sa")
    _oldr = IR._RECORDER
    IR._RECORDER = _Broken()
    try:
        IR.capture([[_ev()]], "prematch")             # nesmie vyhodiť
    except Exception as exc:  # noqa: BLE001 – práve to testujeme
        raise AssertionError(f"hook záznamu identít hodil výnimku do skenu: {exc}")
    finally:
        IR._RECORDER = _oldr

    # 15. Nadlimitná dávka (recenzia #16): veľkosť kandidáta a súčet adresára sa kontrolujú
    # PRED os.replace; presahujú -> dávka sa zahodí, záznam sa zastaví s dôvodom, nič sa nezverejní
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        rec = IR.IdentityRecorder(root=tmp)
        rec._interval = lambda phase: 0
        _mb = cfg.IDENTITY_RECORDER_MAX_MB
        cfg.IDENTITY_RECORDER_MAX_MB = 0.0002            # 200 B – jedna dávka ~336 B gzip
        try:
            rec.capture([[_ev()]], "prematch")
            _drain(rec)
            assert rec.stopped == "max_mb", f"dávka nad limit nezastavila záznam: {rec.stopped}"
            assert rec.records == 0, "nadlimitná dávka sa započítala do records"
            assert not list(tmp.glob("*.jsonl.gz")), "nadlimitná dávka bola zverejnená"
            assert not list(tmp.glob("*.tmp")), "zostal dočasný súbor nadlimitnej dávky"
            assert rec.status()["stopped"] == "max_mb"
        finally:
            cfg.IDENTITY_RECORDER_MAX_MB = _mb
        # súčet adresára: dávka sama limit nepresahuje, ale existujúci súbor v adresári áno
        with gzip.open(tmp / "20200101-00.jsonl.gz", "wt", encoding="utf-8", compresslevel=0) as fh:
            fh.write("x" * 150 + "\n")                  # bez kompresie ~166 B na disku
        os.utime(tmp / "20200101-00.jsonl.gz", (time.time(),) * 2)
        rec2 = IR.IdentityRecorder(root=tmp)
        rec2._interval = lambda phase: 0
        cfg.IDENTITY_RECORDER_MAX_MB = 0.0004           # 400 B: kandidát ~336 B OK, adresár ~502 B nie
        try:
            rec2.capture([[_ev(away="B")]], "prematch")
            _drain(rec2)
            assert rec2.stopped == "max_mb", f"súčet adresára nezastavil záznam: {rec2.stopped}"
            assert rec2.records == 0 and not list(tmp.glob("*.tmp"))
            assert (tmp / "20200101-00.jsonl.gz").exists(), "zahodenie dávky zmazalo cudzí súbor"
            assert not [f for f in tmp.glob("*.jsonl.gz") if f.name != "20200101-00.jsonl.gz"], \
                "nadlimitná dávka sa zverejnila aj cez súhrn adresára"
        finally:
            cfg.IDENTITY_RECORDER_MAX_MB = _mb
    print("identity_recorder: OK")
