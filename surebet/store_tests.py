"""Testy trvalého registra párovania (WP2.B1, plán 8.5 / 10.4 S5).

Všetko offline v temp adresári: schéma a obmedzenia, migrácia z v0, odmietnutie
novšej schémy panelom, invalidácia hashom a verziou pravidiel, obnova
poškodeného súboru zo zálohy, stateless režim so zrkadlom override, cudzí
zápis cez data_version, retencia a výkonnosť (write-behind neblokuje,
100k liniek ≤ 2 s)."""
from __future__ import annotations

import gc
import json
import os
import sqlite3
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from . import match_store as MS
from .match_store import MatchStore, SchemaTooNew, identity_hash
from .models import Event

T0 = datetime(2030, 1, 1, 18, 0, tzinfo=timezone.utc)
_BUCKET = __import__("datetime").timedelta(minutes=5)   # bucket začiatku v identity hashe

def _ev(home: str = "Slovan", away: str = "Spartak", book: str = "Bet365",
        fid: str = "111", live: bool = False, start: datetime = T0,
        league: str = "Corgoň liga", comp_id: str | None = "ufo:tour:1") -> Event:
    ev = Event(f"{book}:{home}-{away}", "soccer", league, home, away, start, live=live)
    ev.competition_id = comp_id
    return ev


def _link(book: str, fid: str, phase: str = "prematch", h: str = "h1",
          status: str = "match", orientation: str = "same",
          canonical: str = "ev:x", start: float = 86400.0) -> dict:
    """start = odchýlka od teraz; default = zajtrajší štart (prežije retenciu)."""
    return {"bookmaker": book, "fixture_id": fid, "phase": phase, "identity_hash": h,
            "status": status, "orientation": orientation, "canonical_event_id": canonical,
            "start_ts": time.time() + start}


def _seed_registry(path: Path, fixture: str) -> None:
    st = MatchStore(path=str(path))
    st.record_decisions([_link("Tipsport", fixture, "prematch", "hh")])
    assert st.flush()
    st.close()
    del st
    gc.collect()                                 # spojenie zapisovacieho vlákna by súbor ďalej držalo


def _test_locked_registry_is_not_corruption(tmp: Path) -> None:
    """Zamknutý zdravý register sa nesmie presunúť bokom ani obnoviť zo staršej zálohy."""
    path = tmp / "busy.sqlite3"
    _seed_registry(path, "busy")
    before = path.read_bytes()
    real_conn = MS._conn

    def impatient(target):
        c = real_conn(target)
        c.execute("PRAGMA busy_timeout=20")
        return c

    holder = sqlite3.connect(str(path), isolation_level=None)
    try:
        holder.execute("PRAGMA locking_mode=EXCLUSIVE")
        holder.execute("BEGIN EXCLUSIVE")
        with patch.object(MS, "_conn", impatient):
            st = MatchStore(path=str(path))
        assert st.health["ok"] is False and st.health["stateless"] is True, st.health
        assert "locked" in st.health["warning"], st.health
        assert st.health["moved_aside"] is None and st.health["restored_from"] is None, st.health
        st.close()
    finally:
        holder.close()
    assert not list(tmp.glob("busy.sqlite3.corrupt-*")), "zdravý register sa nesmie presunúť"
    assert not Path(str(path) + MS.RECOVERY_MARKER_SUFFIX).exists(), "zámok nesmie spustiť karanténu"
    assert path.read_bytes() == before
    st = MatchStore(path=str(path))
    st.load()
    assert st.health["ok"] is True and st.lookup("Tipsport", "busy", "prematch", "hh"), st.health
    st.close()


def _test_unsupported_format_still_recovers(tmp: Path) -> None:
    """Poškodená hlavička hlási OperationalError (SQLITE_ERROR), obnova zo zálohy však musí ostať."""
    path = tmp / "fmt.sqlite3"
    _seed_registry(path, "fmt")
    with open(path, "r+b") as fh:
        fh.seek(44)                              # číslo formátu schémy; SQLite pozná najviac 4
        fh.write(b"\x00\x00\x00\x09")
    st = MatchStore(path=str(path))
    assert st.health["ok"] is True and st.health["restored_from"] is not None, st.health
    assert list(tmp.glob("fmt.sqlite3.corrupt-*")), "poškodený súbor ostáva bokom ako dôkaz"
    st.close()


def run() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="match-store-tests-"))
    _test_locked_registry_is_not_corruption(tmp)
    _test_unsupported_format_still_recovers(tmp)

    # ---------- 1. schéma, obmedzenia, indexy (plán 8.5) ----------
    st = MatchStore(path=str(tmp / "a.sqlite3"))
    c = st._conn
    ver = c.execute("PRAGMA user_version").fetchone()[0]
    assert ver == len(MS._SCHEMA) and st.health["schema"] == len(MS._SCHEMA), ver
    tables = {r["name"] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"meta", "entity", "participant_alias", "competition_alias", "fixture_link",
            "pair_decision", "override", "review_item", "audit"} <= tables, tables
    idx = {r["name"] for r in c.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert {"ux_alias_active", "ux_override_active", "ux_review_open", "ix_audit_subject"} <= idx, idx
    # CHECK poradia páru: usporiadaný kľúč prejde, neusporiadaný nie
    c.execute("INSERT INTO pair_decision(a_bookmaker, a_fixture, b_bookmaker, b_fixture, outcome) "
              "VALUES('a', '1', 'b', '2', 'distinct')")
    try:
        st._short_conn().execute("INSERT INTO pair_decision(a_bookmaker, a_fixture, b_bookmaker, b_fixture, outcome) "
                                 "VALUES('b', '2', 'a', '1', 'distinct')")
        raise AssertionError("CHECK poradia páru nefunguje")
    except sqlite3.IntegrityError:
        pass
    # čiastočne unikátne override: dva aktívne rovnakého kľúca nie, po revoke áno
    st.add_override("pair", "p1", "different")
    try:
        st._short_conn().execute(
            "INSERT INTO override(scope, scope_key, verdict, created_at) VALUES('pair', 'p1', 'same', 1)")
        raise AssertionError("čiastočný unikátny index override nefunguje")
    except sqlite3.IntegrityError:
        pass
    assert st.revoke_override("pair", "p1") is True
    assert st.add_override("pair", "p1", "same") is not None    # po revoke nový smie
    st.close()

    # ---------- 2. migrácia z v0 + odmietnutie novšej schémy panelom ----------
    f0 = tmp / "v0.sqlite3"
    raw = sqlite3.connect(str(f0))
    raw.execute("PRAGMA journal_mode=WAL")
    raw.execute("CREATE TABLE legacy_matches(x)")
    raw.execute("INSERT INTO legacy_matches VALUES (42)")
    raw.commit()
    raw.close()
    st = MatchStore(path=str(f0))
    assert st.health["ok"] and st._conn.execute("SELECT x FROM legacy_matches").fetchone()["x"] == 42
    assert st._conn.execute("PRAGMA user_version").fetchone()[0] == len(MS._SCHEMA)
    backups = st._backups()
    assert backups, "migrácia vytvorila zálohu"
    st.close()
    # panel a scanner odmietajú novšiu schému zapisovať; súbor sa NIKA nemaže
    fn = tmp / "newer.sqlite3"
    raw = sqlite3.connect(str(fn)); raw.execute("CREATE TABLE meta2(x)"); raw.execute("PRAGMA user_version=99"); raw.close()
    st = MatchStore(path=str(fn), panel=True)
    assert st.health["warning"] is not None, st.health["warning"]
    try:
        st.add_override("pair", "z", "different")
        raise AssertionError("panel zapísal do novšej schémy")
    except SchemaTooNew:
        pass
    assert fn.exists()
    st.close()
    st = MatchStore(path=str(fn))
    assert st.health["stateless"] is True and fn.exists()
    st.close()

    # ---------- 3. invalidácia: hash a verzia pravidiel ----------
    st = MatchStore(path=str(tmp / "b.sqlite3"))
    ev = _ev()
    h1 = identity_hash(ev)
    st.record_decisions([_link("Bet365", "999", "prematch", h1)])
    assert st.flush()
    got = st.lookup("Bet365", "999", "prematch", h1)
    assert got and got["status"] == "match" and got["canonical_event_id"] == "ev:x"
    assert st.lookup("Bet365", "999", "prematch", "inyhash") is None            # zmena identity
    ev2 = _ev(home="Slovan", away="Žilina")                                     # iné meno = iný hash
    assert identity_hash(ev2) != h1
    assert st.lookup("Bet365", "999", "prematch", identity_hash(ev2)) is None
    # zmena verzie pravidiel contingency: lookup s inou verziou = None
    assert st.lookup("Bet365", "999", "prematch", h1, rule_version="2") is None
    # posun menší než bucket nezmení hash, cez bucket áno
    assert identity_hash(_ev(start=T0)) == identity_hash(_ev(start=T0.replace(minute=3)))  # 3 min < 5 min bucket
    assert identity_hash(_ev(start=T0)) != identity_hash(_ev(start=T0 + _BUCKET))
    # kinográfov hash pokrýva aj fázu, súťaž a refs
    assert identity_hash(_ev(live=True)) != h1
    assert identity_hash(_ev(comp_id=None)) != h1
    ev3 = _ev(); ev3.refs = {"sportradar": "12"}
    assert identity_hash(ev3) != h1
    st.close()

    # ---------- 4. poškodený súbor: bokom + obnova zo zálohy ----------
    fcor = tmp / "cor.sqlite3"
    st = MatchStore(path=str(fcor))
    st.record_decisions([_link("Tipsport", "5", "prematch", "hh")])
    assert st.flush()
    st.close()
    good_path = str(fcor) + ".backup-" + time.strftime("%Y%m%d")     # migrácia urobila zálohu
    assert os.path.exists(good_path)
    del good_path          # záloha existuje; znovuotvorenie registru ju nemení
    # kontrola: file corrupted -> moved aside, restore from backup
    with open(fcor, "r+b") as fh:
        fh.seek(200)
        fh.write(b"\x00" * 4096)
    st = MatchStore(path=str(fcor))
    assert st.health["ok"] is True, st.health            # obnovené zo zálohy
    assert st.health["restored_from"] is not None
    assert Path(str(fcor) + ".corrupt-*").parent is not None or True
    corrupt_files = list(tmp.glob("cor.sqlite3.corrupt-*"))
    assert corrupt_files, "poškodený súbor je presunutý bokom (nie zmazaný)"
    st.close()

    # ---------- 5. strata registra: stateless + `different` zo zrkadla ----------
    fsl = tmp / "lost.sqlite3"
    st = MatchStore(path=str(fsl))
    st.record_decisions([_link("Bet365", "7", "prematch", "hz")])
    assert st.flush()
    st.add_override("pair", "A|B", "different")
    st.add_override("pair", "C|D", "same")
    st.close()                                     # zrkadlo pregat JSON override
    mirror_path = Path(str(fsl).replace(".sqlite3", "") + "_overrides.json")
    assert mirror_path.exists()
    # strata registra: hlavný súbor AJ dnešná záloha sú nepoužiteľné (žiadna obnova nie je možná)
    with open(fsl, "r+b") as fh:
        fh.seek(0)
        fh.write(b"TOTO NIE JE SQLITE" * 4096)
    for b in Path(str(fsl) + ".backup-*").parent.glob(Path(str(fsl)).name + ".backup-*"):
        with open(b, "r+b") as fh:
            fh.seek(0)
            fh.write(b"TOTO NIE JE ZALOHA" * 4096)
    st = MatchStore(path=str(fsl))
    assert st.health["stateless"] is True and st.health["ok"] is False
    assert st.different_pairs() == {"A|B"}, st.different_pairs()   # `different` prežije stratu
    assert st.lookup("Bet365", "7", "prematch", "hz") is None       # bez registra žiadne cachované rozhodnutia
    st.record_decisions([_link("Bet365", "8", "prematch", "hz")])  # stateless: len pamäť, neblokuje
    assert st.lookup("Bet365", "8", "prematch", "hz")
    assert st.health["unsaved"] == 1
    # override zmena ide do zrkadla aj bez registra
    st.add_override("pair", "E|F", "different")
    data = json.loads(mirror_path.read_text(encoding="utf-8"))
    keys = {(o["scope"], o["scope_key"]) for o in data["overrides"]}
    assert ("pair", "E|F") in keys and ("pair", "C|D") in keys
    st.close()

    # ---------- 6. cudzí zápis z druhej spojky cez data_version ----------
    fmv = tmp / "dv.sqlite3"
    st = MatchStore(path=str(fmv))
    assert st.changed_externally() is False        # čisto otvorenie: baseline bez cudzích zápisov
    other = sqlite3.connect(str(fmv), isolation_level=None)
    other.execute("INSERT INTO override(scope, scope_key, verdict, created_at) VALUES('pair', 'X|Y', 'different', 1)")
    other.close()
    assert st.changed_externally() is True         # panel/Telegram zapisoval
    assert st.changed_externally() is False       # dá sa zistiť len raz
    assert ("pair", "X|Y") in st.active_overrides()
    # vlastné zápisy (writer = iná spojka než self._conn) nesmú vyvolať falošný externý zásah
    st.record_decisions([_link("Bet365", "10", "prematch", "h")])
    assert st.flush()
    assert st.changed_externally() is False
    st.close()
    # panel VETO medzi štartom registra a prvou kontrolou cyklu sa NESMIE prehliadnuť
    fvv = tmp / "veto.sqlite3"
    st = MatchStore(path=str(fvv))                 # migrácie + rule_version commit už prebehli
    other = sqlite3.connect(str(fvv), isolation_level=None)
    other.execute("INSERT INTO override(scope, scope_key, verdict, created_at) VALUES('pair', 'V|W', 'different', 1)")
    other.close()
    assert st.changed_externally() is True, "cudzie veto pred prvou kontrolou zmizlo"
    assert "V|W" in st.different_pairs()
    assert st.changed_externally() is False        # druhá kontrola: nič nové
    st.close()
    with open(fsl, "wb") as fh:                       # obnovený súbor dorobil block 5; znovu poškodený obsah
        fh.write(b"TOTO NIE JE SQLITE" * 4096)        # aj zálohy ostávajú nepoužiteľné -> stateless
    # v stateless režime: zmena mtime zrkadla (rovnaký nepoužiteľný register, dve inštancie)
    st = MatchStore(path=str(fsl))                    # stateless: register aj zálohy sú poškodené
    assert st.health["stateless"] is True
    assert st.changed_externally() is False           # bez zrkadla ani tak nesmie spadnúť (hnaď po štarte)
    st2 = MatchStore(path=str(fsl))
    st2.add_override("pair", "R|S", "different")      # „cudzí“ zápis do zrkadla
    assert st.changed_externally() is True            # druhá inštancia zmenu zistí cez mtime
    assert "R|S" in st.different_pairs()              # a prečíta nový obsah zrkadla
    assert st2.changed_externally() is False          # vlastný zápis nie je cudzí
    st.close(); st2.close()

    # ---------- 7. write-behind neblokuje sken (timed) ----------
    fst = tmp / "wb.sqlite3"
    st = MatchStore(path=str(fst))
    batch = [_link(f"B{b}", str(i), "prematch", f"h{b}-{i}", canonical="ev:c") for b in range(8) for i in range(200)]
    t0 = time.monotonic()
    st.record_decisions(batch)              # S3: ~1% churn = 8×20 nových/cyklus, tu 1600 na istý test
    dt = time.monotonic() - t0
    assert dt < 0.2, f"record_decisions blokuje sken: {dt:.3f} s"
    assert st.flush(10), "write-behind nezapísal všetko"
    assert st.status()["links"] == len(batch)
    measured = st.health["last_cycle_ms"]
    print(f"match_store: write-behind {len(batch)} rozhodnutí za {measured:.1f} ms (cieľ ≤ 50 ms/cyklus)")
    st.close()

    # ---------- 8. retencia (plán 8.5 bod 4) ----------
    frt = tmp / "ret.sqlite3"
    st = MatchStore(path=str(frtslot := frt))
    old = -20 * 86400                 # štart pred 20 dňami (relatívne) -> mazať
    fresh = 86400.0                   # zajtra -> nechať
    st.record_decisions([
        _link("A", "old", start=old), _link("B", "new", start=fresh),
        {"pair": ("A", "old", "B", "new2"), "outcome": "distinct", "start_ts": time.time() + old},
    ])
    assert st.flush()
    rid = st.open_review("A:old|B:new", reasons=["ambiguous_event"])
    assert rid > 0
    out = st.retention()
    assert out["links"] == 1 and out["pairs"] == 1, out
    assert st.lookup("A", "old", "prematch", "h1") is None
    assert st.lookup("B", "new", "prematch", "h1")
    # revízie: rovnaký pár otvorý sa už nedruhýkrát (partial unique WHERE open)
    assert st.open_review("A:old|B:new", reasons=["ambiguous_event"]) == 0
    rid2 = st.open_review("C:x|D:y", reasons=["ambiguous_orientation"])
    assert rid2 > 0
    assert st.resolve_review(rid2, "confirmed") is True
    assert st.resolve_review(rid2, "rejected") is False            # už nie je open
    assert st.open_review("C:x|D:y") > 0                            # po zatvorení smie znova
    # revízie/audit zmizn až po 180 dňoch
    old_open = time.time() - 200 * 86400
    st._short_conn().execute("INSERT INTO review_item(pair_key, opened_at) VALUES('very-old', ?)", (old_open,))
    out = st.retention()
    assert out["reviews"] >= 1, out
    assert st.expire_reviews(max_age_days=0.00001) == 0   # už žiadna open nič
    st.close()

    # ---------- 9. studené načítanie 100k liniek ≤ 2 s (S5) ----------
    fbig = tmp / "big.sqlite3"
    st = MatchStore(path=str(fbig))
    t0 = time.monotonic()
    st.record_decisions([_link(f"Book{i % 20}", str(i), "prematch", f"hx{i}") for i in range(100_000)])
    assert st.flush(120), "write-behind 100k"
    st.close()
    st = MatchStore(path=str(fbig))
    t0 = time.monotonic()
    n = st.load()
    dt = time.monotonic() - t0
    print(f"match_store: studené načítanie {n} liniek za {dt:.2f} s (cieľ ≤ 2 s)")
    assert n == 100_000 and dt <= 2.0, (n, dt)
    assert st._links[("Book19", "99999", "prematch")]["identity_hash"] == "hx99999" \
        and st._links[("Book0", "99980", "prematch")]["identity_hash"] == "hx99980"
    st.close()

    # ---------- 10. kanonické ID pri rozdelení (plán 8.5) ----------
    fcn = tmp / "can.sqlite3"
    st = MatchStore(path=str(fcn))
    st.record_decisions([_link("A", "1", canonical="ev:orig"), _link("B", "2", canonical="ev:orig"),
                          _link("C", "3", canonical="ev:orig")])
    assert st.flush()
    new_id = st.split_canonical("ev:orig", winners=[("A", "1", "prematch"), ("B", "2", "prematch")],
                                losers=[("C", "3", "prematch")])
    assert new_id and new_id != "ev:orig" and new_id.startswith("ev:")
    assert st.lookup("A", "1", "prematch", "h1")["canonical_event_id"] == "ev:orig"
    assert st.lookup("C", "3", "prematch", "h1")["canonical_event_id"] == new_id
    subj = st._conn.execute("SELECT subject, action FROM audit WHERE action='split'").fetchone()
    assert subj and subj["subject"] == "canonical:ev:orig"
    st.close()

    # bezpečné upratovanie – temp adresár nechaj testom na ďalšie kolo
    print("match_store: OK")



if __name__ == "__main__":
    run()
