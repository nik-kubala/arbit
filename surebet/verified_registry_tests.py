"""Testy overeného scoped registra identít (evidence_snapshot + verified_binding).

Všetko offline v temp adresári: migrácia, presné menné priestory bez legacy
aliasov, tombstony, expirácia cez now=, deterministická revízia, fail-closed
pri poškodenom/novejšom registri, kandidáti bez auto-promotion a audit.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

from . import match_store as MS
from .match_store import MatchStore, evidence_snapshot

KIND = "participant"


def _lineage(attested_by: str = "operator", **kw) -> dict:
    out = {"authority": "SFZ", "source_record": "doc:supiska-2026-11-28",
           "origins": ["klubová stránka", "ligová súpiska"],
           "subject": "Alfa FC – A-tím", "attested_by": attested_by}
    out.update(kw)
    return out


def _entry(**kw) -> dict:
    e = {"kind": KIND, "bookmaker": "Fortuna", "source": "bulk_prematch",
         "sport": "soccer", "native": "alfa fc", "canonical": "team:1",
         "provenance": "review: SFZ súpiska + klubová stránka", "valid_until": None,
         "lineage": _lineage()}
    e.update(kw)
    return e


def _store(tmp: Path) -> MatchStore:
    return MatchStore(path=str(tmp / "registry.sqlite3"))


def _verify(st: MatchStore, native: str = "slovan bratislava", canonical: str = "team:1",
            **kw) -> None:
    kw.setdefault("provenance", "review: club page + league roster 2026-11-28")
    kw.setdefault("author", "reviewer:test")
    st.record_verified_binding(KIND, "Fortuna", "fortuna_prematch", "soccer", native,
                               canonical, **kw)


def test_worker_exit_closes_cached_readers(tmp: Path) -> None:
    folder = tmp / "worker-readers"
    folder.mkdir()
    with closing(_store(folder)) as store:
        path = store._file
    ready = Barrier(4)

    def read():
        first = evidence_snapshot(path)
        assert first.available, first
        ready.wait(timeout=10)
        assert evidence_snapshot(path) is first
        return MS._EVIDENCE_READERS.reader.db

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(read) for _ in range(4)]
        connections = [future.result() for future in futures]
    assert len(set(connections)) == 4
    for db in connections:
        try:
            db.execute("SELECT 1")
        except sqlite3.ProgrammingError as e:
            assert "closed" in str(e), e
        else:
            raise AssertionError("spojenie ukončeného vlákna ostalo otvorené")


def test_corroboration(tmp: Path) -> None:
    from datetime import datetime, timezone
    from hashlib import sha256

    from . import matcher
    from .incremental_match import MatchMemo, resolution_view
    from .identity_registry_cli import main
    from .models import Event

    def save(name, data):
        file = tmp / name
        file.write_text(json.dumps(data))
        return sha256(file.read_bytes()).hexdigest()

    def source(name, group, claims, *, record=None):
        record = record or f"doc:{name}"
        return {"path": name, "origin": group, "record": record,
                "sha256": save(name, {"schema": 1, "record": record, "claims": claims})}

    db = tmp / "corroboration.sqlite3"
    MatchStore(path=str(db)).close()
    claim = {k: v for k, v in _entry(kind="participant_id", native="team:17").items()
             if k not in ("lineage", "provenance")}
    pending = {**claim, "native": "team:99"}
    first = source("first.json", "league", [claim, pending])
    mirror = source("mirror.json", "league", [claim])
    second = source("second.json", "club", [claim])

    def command(sources):
        digest = save("approved.json", {"schema": 1, "author": "operator", "sources": sources})
        return ["--store", str(db), "corroborate", str(tmp / "approved.json"), "--sha256", digest]

    def bindings():
        return evidence_snapshot(db).records

    assert main(command([first, mirror])) == 0 and not bindings()
    copy = tmp / "copy.json"
    copy.write_bytes((tmp / first["path"]).read_bytes())
    assert main(command([first, {**first, "path": copy.name, "origin": "club"}])) != 0
    copy.write_text(json.dumps(json.loads(copy.read_text()), indent=2))
    assert main(command([first, {**first, "path": copy.name, "origin": "club",
                                 "sha256": sha256(copy.read_bytes()).hexdigest()}])) != 0
    assert main(command([first, {**second, "sha256": "0" * 64}])) != 0
    assert main(command([source("overflow.json", "club", [{**claim, "valid_until": 10**309}])])) == 2
    duplicate = (tmp / second["path"]).read_text().replace('"canonical":', '"canonical":"wrong", "canonical":')
    copy.write_text(duplicate)
    assert main(command([{**second, "path": copy.name,
                          "sha256": sha256(copy.read_bytes()).hexdigest()}])) == 2
    assert main(command([first, source("wrong.json", "club", [{**claim, "canonical": "team:bad"}])])) != 0
    def binding(book, kind, native, canonical):
        return {**claim, "bookmaker": book, "kind": kind, "native": native, "canonical": canonical}

    extras = [
        binding("Fortuna", "participant_id", "team:18", "team:2"),
        binding("NikeSK", "participant_id", "team:17", "team:2"),
        binding("NikeSK", "participant_id", "team:23", "team:1"),
        binding("Fortuna", "competition", "F:1", "league:1"),
        binding("NikeSK", "competition", "N:1", "league:1"),
    ]
    args = command([source("league-bulk.json", "league", [claim, pending, *extras]),
                    source("club-bulk.json", "club", [claim, *extras])])
    start = datetime(2026, 11, 29, 15, tzinfo=timezone.utc)
    left = Event("Fortuna:a", "soccer", "League", "Alfa FC", "Bravo FC", start, competition_id="F:1",
                 start_real=True, identity_source=("Fortuna", claim["source"]), participant_ids=("team:17", "team:18"))
    right = Event("NikeSK:b", "soccer", "Liga", "Modrá rieka", "Červené hviezdy", start, competition_id="N:1",
                  start_real=True, identity_source=("NikeSK", claim["source"]), participant_ids=("team:17", "team:23"))
    memo = MatchMemo()

    def resolve(cached=True):
        return matcher.resolve_verified([[left], [right]], evidence=evidence_snapshot(db),
                                        memo=memo if cached else None)

    assert not any(len(e.members) > 1 for e in resolve().confirmed)
    assert main(args + ["--dry-run"]) == 0 and not bindings()
    assert main(args) == 0
    rows = bindings()
    assert len(rows) == 6 and all(row.active and row.native != "team:99" for row in rows)
    assert all(json.loads(row.lineage)["origins"] == ["club", "league"] for row in rows)
    resolved = resolve()
    (joined,) = [e for e in resolved.confirmed if len(e.members) > 1]
    assert joined.members == ["Fortuna:a", "NikeSK:b"] and joined.orient["NikeSK:b"] == "swapped"
    assert resolution_view(resolved) == resolution_view(resolve(False))
    assert resolution_view(resolved) == resolution_view(resolve()) and memo.hits > 0
    assert main(args) == 0 and bindings() == rows
    assert main([*args[:-1], "0" * 64]) != 0
    assert MS.revoke_verified_binding(db, claim["kind"], claim["bookmaker"], claim["source"],
                                      claim["sport"], claim["native"], author="operator")
    assert main(args) != 0 and not any(len(e.members) > 1 for e in resolve().confirmed)
    assert resolution_view(resolve()) == resolution_view(resolve(False))


def run() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="verified-registry-tests-"))
    test_corroboration(tmp)
    test_worker_exit_closes_cached_readers(tmp)

    # ---------- 1. migrácia a schéma ----------
    st = _store(tmp)
    ver = st._conn.execute("PRAGMA user_version").fetchone()[0]
    assert ver == len(MS._SCHEMA) >= MS._REGISTRY_VER, (ver, len(MS._SCHEMA), MS._REGISTRY_VER)
    tables = {r[0] for r in st._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"verified_binding", "identity_candidate"} <= tables, tables

    # ---------- 2. chýbajúci register: fail closed (explicitný init/migrácia nutná) ----------
    missing = tmp / "missing.sqlite3"
    snap = evidence_snapshot(path=missing)
    assert snap.available is False and snap.records == () and snap.denied == frozenset(), snap
    assert not missing.exists()
    assert snap.lookup(KIND, "Fortuna", "fortuna_prematch", "soccer", "slovan bratislava") is None
    assert isinstance(snap.at, float) and snap.revision == MS._UNAVAILABLE_REV
    empty_rev = snap.revision

    # ---------- 3. overené scoped viazanie: presný lookup, verzia, hashovateľnosť ----------
    _verify(st)
    db = st._file
    snap = evidence_snapshot(path=db)
    assert snap.available is True, snap
    rec = snap.lookup(KIND, "Fortuna", "fortuna_prematch", "soccer", "slovan bratislava")
    assert rec is not None and rec.canonical == "team:1" and rec.active is True, rec
    assert rec.confidence == 1.0 and rec.valid_until is None and rec.revoked_at is None, rec
    assert rec.provenance.startswith("review:") and rec.author == "reviewer:test", rec
    assert rec.kind == KIND and rec.bookmaker == "Fortuna" and rec.source == "fortuna_prematch"
    assert rec in {rec} and hash(rec) == hash(rec)          # frozen + hashable
    assert rec.version == snap.lookup(KIND, "Fortuna", "fortuna_prematch", "soccer",
                                      "slovan bratislava").version
    # presné menné priestory: žiadna normalizácia, žiadny fallback na legacy aliasy
    for args in ((KIND, "Fortuna", "fortuna_prematch", "soccer", "Slovan Bratislava"),
                 (KIND, "Fortuna", "fortuna_prematch", "soccer", "slovan  bratislava"),
                 (KIND, "Fortuna", "other_stream", "soccer", "slovan bratislava"),
                 (KIND, "Tipsport", "fortuna_prematch", "soccer", "slovan bratislava"),
                 (KIND, "Fortuna", "fortuna_prematch", "hockey", "slovan bratislava"),
                 ("unknown", "Fortuna", "fortuna_prematch", "soccer", "slovan bratislava")):
        assert snap.lookup(*args) is None, args
    # legacy alias v participant_alias sa do overeného snapshotu nikdy nedostane
    st.add_alias("soccer", "legacy one", "legacy two")
    assert evidence_snapshot(path=db).lookup(KIND, "Fortuna", "fortuna_prematch", "soccer",
                                             "legacy one") is None

    # ---------- 4. revízia: stabilná, mení sa na verify/revoke/expiry/denied, nie na kandidátoch ----------
    rev1 = evidence_snapshot(path=db, now=1000.0).revision
    assert rev1 == evidence_snapshot(path=db, now=2000.0).revision, "revision must not include .at"
    assert rev1 != empty_rev
    st.note_identity_candidate(KIND, "Fortuna", "fortuna_prematch", "soccer",
                               "slovan bratislava", "team:2", evidence={"why": "proposal"})
    assert evidence_snapshot(path=db, now=1000.0).revision == rev1, "candidates must not move revision"
    _verify(st, valid_until=1500.0)
    rev_exp = evidence_snapshot(path=db, now=1000.0).revision
    assert rev_exp != rev1, "valid_until change must move revision"
    assert evidence_snapshot(path=db, now=1000.0).lookup(
        KIND, "Fortuna", "fortuna_prematch", "soccer", "slovan bratislava").active is True
    expired = evidence_snapshot(path=db, now=2000.0)
    assert expired.lookup(KIND, "Fortuna", "fortuna_prematch", "soccer",
                          "slovan bratislava").active is False
    assert expired.revision != rev_exp, "expiry must move revision"
    assert evidence_snapshot(path=db, now=1000.0).revision == rev_exp, "revision deterministic per DB+now"

    # ---------- 5. revokácia = viditeľný tombstone, verzia sa zmení ----------
    old = evidence_snapshot(path=db, now=1000.0).lookup(
        KIND, "Fortuna", "fortuna_prematch", "soccer", "slovan bratislava")
    assert st.revoke_verified_binding(KIND, "Fortuna", "fortuna_prematch", "soccer",
                                      "slovan bratislava", author="reviewer:test",
                                      reason="wrong club") is True
    dead = evidence_snapshot(path=db, now=1000.0).lookup(
        KIND, "Fortuna", "fortuna_prematch", "soccer", "slovan bratislava")
    assert dead is not None and dead.active is False and dead.revoked_at is not None, dead
    assert dead.version != old.version and hash(dead) != hash(old)
    assert dead in evidence_snapshot(path=db, now=1000.0).records, "tombstone must stay visible"
    assert st.revoke_verified_binding(KIND, "Fortuna", "fortuna_prematch", "soccer",
                                      "slovan bratislava", author="reviewer:test") is False

    # ---------- 6. revokované viazanie sa nesmie ticho vzkriesiť; revive je samostatný krok ----------
    try:
        _verify(st, confidence=0.9)
    except MS.RegistryConflict:
        pass
    else:
        raise AssertionError("revokované viazanie sa nesmie ticho vzkriesiť")
    assert evidence_snapshot(path=db, now=1000.0).lookup(
        KIND, "Fortuna", "fortuna_prematch", "soccer", "slovan bratislava").active is False
    _verify(st, confidence=0.9, valid_until=1500.0, revive=True)  # samostatný krok; expirácia ostáva
    live = evidence_snapshot(path=db, now=1000.0).lookup(
        KIND, "Fortuna", "fortuna_prematch", "soccer", "slovan bratislava")
    assert live.active is True and live.revoked_at is None and live.confidence == 0.9, live
    assert live.version != dead.version

    # ---------- 7. iné druhy: competition a external s presnými názvovými priestormi ----------
    st.record_verified_binding("competition", "Fortuna", "fortuna_prematch", "soccer",
                               "6021", "comp:sk:1", provenance="review: Fortuna competition page",
                               author="reviewer:test")
    st.record_verified_binding("external", "Fortuna", "fortuna_prematch", "soccer",
                               "sportradar:12345", "sr:match:12345",
                               provenance="review: sportradar match detail", author="reviewer:test")
    snap = evidence_snapshot(path=db)
    assert snap.lookup("competition", "Fortuna", "fortuna_prematch", "soccer", "6021").canonical == "comp:sk:1"
    assert snap.lookup("external", "Fortuna", "fortuna_prematch", "soccer",
                       "sportradar:12345").canonical == "sr:match:12345"
    assert snap.lookup("external", "Fortuna", "fortuna_prematch", "soccer", "12345") is None

    # ---------- 8. kandidáti: dedup, reštart, bez zmeny overených riadkov ----------
    cand_key = (KIND, "Fortuna", "fortuna_prematch", "soccer", "kand", "team:9")
    assert st.note_identity_candidate(*cand_key, evidence={"src": "co-occurrence"}) == 1
    assert st.note_identity_candidate(*cand_key, evidence={"src": "co-occurrence"}) == 0  # v procese už videné
    verified_version = evidence_snapshot(path=db).revision
    st.note_identity_candidate(KIND, "Fortuna", "fortuna_prematch", "soccer", "slovan bratislava",
                               "team:evil", evidence={"src": "proposal"})
    assert evidence_snapshot(path=db).revision == verified_version, "candidate must never touch verified rows"
    MS._CAND_SEEN.clear()                   # simulácia reštartu procesu
    st2 = MatchStore(path=str(db))
    assert st2.note_identity_candidate(*cand_key, evidence={"src": "co-occurrence"}) == 2
    cands = {c["canonical"]: c for c in st2.identity_candidates()}
    assert cands["team:9"]["hits"] == 2 and cands["team:9"]["first_seen"] <= cands["team:9"]["last_seen"], cands
    assert "team:evil" in cands and "verified" not in cands["team:evil"]
    assert evidence_snapshot(path=db).lookup(KIND, "Fortuna", "fortuna_prematch", "soccer",
                                             "slovan bratislava").canonical == "team:1"
    # ľahký zapisovač návrhov: bez súboru nič nevytvorí, so súborom funguje aj bez MatchStore
    ghost = tmp / "ghost.sqlite3"
    assert MS.note_candidate(ghost, kind=KIND, bookmaker="Fortuna", source="s",
                             sport="soccer", native="n", canonical="c") == 0
    assert not ghost.exists()
    assert MS.note_candidate(db, kind=KIND, bookmaker="Fortuna", source="s",
                             sport="soccer", native="n", canonical="c") == 1
    st2.close()

    # ---------- 9. denied: aktívne pair 'different' override, revoked/same vylúčené ----------
    ban = "Fortuna:1|Tipsport:2"
    same = "Fortuna:3|Tipsport:4"
    revoked = "Fortuna:5|Tipsport:6"
    st.add_override("pair", ban, "different", author="operator", reason="different clubs")
    st.add_override("pair", same, "same", author="operator", reason="same")
    st.add_override("pair", revoked, "different", author="operator", reason="oops")
    st.revoke_override("pair", revoked, author="operator")
    denied = evidence_snapshot(path=db).denied
    assert denied == frozenset({ban}), denied
    assert evidence_snapshot(path=db, now=10.0).denied == denied

    # ---------- 10. fail-closed: poškodený / novší / neplatný register ----------
    corrupt = tmp / "corrupt.sqlite3"
    corrupt.write_bytes(b"this is not a sqlite database")
    bad = evidence_snapshot(path=corrupt)
    assert bad.available is False and bad.records == () and bad.denied == frozenset(), bad
    assert bad.revision != evidence_snapshot(path=db).revision
    future = tmp / "future.sqlite3"
    st.close()
    future.write_bytes(db.read_bytes())
    c = sqlite3.connect(str(future))
    c.execute(f"PRAGMA user_version = {len(MS._SCHEMA) + 1}")
    c.commit()
    c.close()
    fut = evidence_snapshot(path=future)
    assert fut.available is False and fut.lookup(KIND, "Fortuna", "fortuna_prematch", "soccer",
                                                 "slovan bratislava") is None, fut
    partial = tmp / "partial.sqlite3"
    c = sqlite3.connect(str(partial))
    c.execute(f"PRAGMA user_version = {len(MS._SCHEMA)}")   # tvrdí aktuálnu schému, tabuľky chýbajú
    c.commit()
    c.close()
    inv = evidence_snapshot(path=partial)
    assert inv.available is False and inv.records == (), inv
    # pred-registračná schéma: nedostupné (žiadny tichý fallback na statické kotvy)
    legacy = tmp / "legacy.sqlite3"
    c = sqlite3.connect(str(legacy))
    for stmt in MS._SCHEMA[:MS._REGISTRY_VER]:
        c.execute(stmt)
    c.execute(f"PRAGMA user_version = {MS._REGISTRY_VER}")
    c.execute("INSERT INTO override(scope, scope_key, verdict, created_at) "
              "VALUES('pair', 'A:1|B:2', 'different', 1.0)")
    c.commit()
    c.close()
    leg = evidence_snapshot(path=legacy)
    assert leg.available is False and leg.denied == frozenset(), leg
    assert MS.note_candidate(legacy, kind=KIND, bookmaker="Fortuna", source="s",
                             sport="soccer", native="n2", canonical="c2") == 0
    assert MS.note_candidate(legacy, kind=KIND, bookmaker="Fortuna", source="s",
                             sport="soccer", native="n2", canonical="c2") == 0
    raw = sqlite3.connect(str(legacy))
    assert raw.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='identity_candidate'").fetchone()[0] == 0
    raw.close()
    # poškodený riadok (nečíselná confidence) = unavailable, nie výnimka
    malformed = tmp / "malformed.sqlite3"
    st5 = MatchStore(path=str(malformed))
    st5.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", "c",
                                provenance="review: explicit", author="reviewer:test")
    st5.close()
    raw = sqlite3.connect(str(malformed))
    raw.execute("UPDATE verified_binding SET confidence='nan-text'")
    raw.commit()
    raw.close()
    bad_rec = evidence_snapshot(path=malformed)
    assert bad_rec.available is False and bad_rec.records == (), bad_rec

    # ---------- 11. mode=ro zachová obsah DB; SQLite môže vytvoriť WAL/SHM sidecary ----------
    ro = tmp / "ro.sqlite3"
    st3 = MatchStore(path=str(ro))
    st3.record_verified_binding(KIND, "Tipsport", "tipsport_prematch", "soccer", "x", "team:x",
                                provenance="review: explicit", author="reviewer:test")
    st3.close()
    before = ro.read_bytes()
    assert evidence_snapshot(path=ro).available is True
    assert ro.read_bytes() == before

    # ---------- 12. validácia vstupov, audit v jednej transakcii ----------
    st4 = MatchStore(path=str(tmp / "audit.sqlite3"))
    for kind in ("team", "", None):
        try:
            st4.record_verified_binding(kind, "Fortuna", "s", "soccer", "n", "c",
                                        provenance="p", author="a")
        except ValueError:
            pass
        else:
            raise AssertionError(f"invalid kind accepted: {kind!r}")
    for kw in ({"provenance": "", "author": "a"}, {"provenance": "p", "author": ""}):
        try:
            st4.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", "c", **kw)
        except ValueError:
            pass
        else:
            raise AssertionError(f"empty provenance/author accepted: {kw}")
    _audit = lambda: [tuple(r) for r in st4._conn.execute(
        "SELECT subject, action FROM audit ORDER BY id")]
    base = len(_audit())
    st4.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", "c",
                                provenance="review: explicit", author="reviewer:test")
    st4.revoke_verified_binding(KIND, "Fortuna", "s", "soccer", "n", author="reviewer:test")
    st4.note_identity_candidate(KIND, "Fortuna", "s", "soccer", "n", "c2")
    actions = [a for _, a in _audit()[base:]]
    assert actions == ["verify", "revoke", "candidate"], actions
    st4.close()
    assert evidence_snapshot(path=tmp / "audit.sqlite3").available is True

    # ---------- 13. nezávislosť od MATCH_STORE flagu ----------
    from . import config as cfg
    flag = cfg.MATCH_STORE
    try:
        cfg.MATCH_STORE = False
        assert evidence_snapshot(path=db).available is True
        assert evidence_snapshot(path=db).denied == frozenset({ban})
    finally:
        cfg.MATCH_STORE = flag

    # ---------- 14. obnova poškodeného registra: marker pred obnovou + auditované potvrdenie ----------
    rdir = tmp / "recover"
    rdir.mkdir()
    rpath = rdir / "reg.sqlite3"
    rst = MatchStore(path=str(rpath))
    rst.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", "team:n",
                                provenance="review: explicit", author="reviewer:test")
    rst.add_override("pair", ban, "different", author="operator")
    rst.close()
    rst = MatchStore(path=str(rpath))       # štart = čerstvá záloha aktuálneho stavu
    rst.close()
    marker = MS.recovery_marker(rpath)
    assert not marker.exists() and evidence_snapshot(path=rpath).available is True
    for side in (Path(str(rpath) + "-wal"), Path(str(rpath) + "-shm")):
        side.unlink(missing_ok=True)
    rpath.write_bytes(b"this is not a sqlite database")     # poškodenie až PO zálobe
    rec = MatchStore(path=str(rpath))       # spustí _recover (posun + obnova zo zálohy)
    assert marker.exists(), "marker obnovy musí existovať pred/po obnove"
    assert rec.health["stateless"] is False and rec.status()["recovery_required"] is True, rec.health
    assert evidence_snapshot(path=rpath).available is False
    rec.close()
    rst = MatchStore(path=str(rpath))       # reštart ho nikdy ticho nezruší
    rst.close()
    assert marker.exists() and evidence_snapshot(path=rpath).available is False
    # explicitné auditované potvrdenie (init ani štart ho nerobia)
    assert MS.acknowledge_recovery(rpath, author="operator",
                                   reason="obnovené zo zálohy, skontrolované") is True
    assert not marker.exists()
    snap = evidence_snapshot(path=rpath)
    assert snap.available is True, snap
    assert snap.lookup(KIND, "Fortuna", "s", "soccer", "n").canonical == "team:n"
    assert snap.denied == frozenset({ban})
    c = sqlite3.connect(str(rpath))
    acts = [r[0] for r in c.execute("SELECT action FROM audit ORDER BY id")]
    c.close()
    assert "moved_aside" in acts and "recovery_ack" in acts, acts
    assert MS.acknowledge_recovery(rpath, author="operator", reason="x") is False
    try:
        MS.acknowledge_recovery(rpath, author="", reason="x")
    except ValueError:
        pass
    else:
        raise AssertionError("ack-recovery prijal prázdneho autora")
    ghost_marker = MS.recovery_marker(tmp / "gone.sqlite3")
    ghost_marker.write_text("{}")
    try:
        MS.acknowledge_recovery(tmp / "gone.sqlite3", author="operator", reason="x")
    except RuntimeError:
        pass
    else:
        raise AssertionError("ack-recovery prijal neexistujúci register")
    ghost_marker.unlink(missing_ok=True)

    # ---------- 15. konflikt canonical: tichý prepis neprejde, replace je samostatný krok ----------
    cpath = tmp / "conflict.sqlite3"
    cst = MatchStore(path=str(cpath))
    assert cst.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", "team:a",
                                       provenance="review: doc", author="reviewer:test") == "inserted"
    try:
        cst.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", "team:b",
                                    provenance="review: doc2", author="reviewer:test")
    except MS.RegistryConflict as e:
        assert e.conflicts and "canonical" in e.conflicts[0]["reason"], e.conflicts
    else:
        raise AssertionError("iný canonical sa nesmie ticho prepísať")
    assert evidence_snapshot(path=cpath).lookup(KIND, "Fortuna", "s", "soccer",
                                                "n").canonical == "team:a"
    assert cst.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", "team:b",
                                       provenance="review: doc2", author="reviewer:test",
                                       replace=True) == "replaced"
    assert cst.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", "team:b",
                                       provenance="review: doc2", author="reviewer:test") == "unchanged"
    acts = [r[0] for r in cst._conn.execute("SELECT action FROM audit ORDER BY id")]
    assert acts.count("verify") == 1 and "replace" in acts, acts
    # revive samo o sebe neprepíše canonical: obe schválenia sú nezávislé
    assert cst.revoke_verified_binding(KIND, "Fortuna", "s", "soccer", "n",
                                       author="reviewer:test") is True
    try:
        cst.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", "team:c",
                                    provenance="review: doc3", author="reviewer:test",
                                    revive=True)
    except MS.RegistryConflict as e:
        assert "canonical" in e.conflicts[0]["reason"], e.conflicts
    else:
        raise AssertionError("revive bez replace nesmie zmeniť canonical")
    assert cst.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", "team:c",
                                       provenance="review: doc3", author="reviewer:test",
                                       revive=True, replace=True) == "revived"
    assert cst.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", "team:c",
                                       provenance="review: doc3", author="reviewer:test") == "unchanged"
    # aj revokovaný riadok s expiráciou: revive bez replace nesmie odstrániť deadline
    assert cst.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", "team:c",
                                       provenance="review: doc3", author="reviewer:test",
                                       valid_until=time.time() + 3600) == "updated"
    assert cst.revoke_verified_binding(KIND, "Fortuna", "s", "soccer", "n",
                                       author="reviewer:test") is True
    try:
        cst.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", "team:c",
                                    provenance="review: doc3", author="reviewer:test",
                                    revive=True)
    except MS.RegistryConflict as e:
        assert "expirácie" in e.conflicts[0]["reason"], e.conflicts
    else:
        raise AssertionError("revive odstránil expiráciu bez --replace")
    assert cst.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", "team:c",
                                       provenance="review: doc3", author="reviewer:test",
                                       revive=True, replace=True) == "revived"
    # dlhé nové provenance nesmie z auditu vytlačiť presnú predošlú lineage
    line = {"authority": "SFZ", "source_record": "doc:dlha-" + "y" * 120,
            "origins": ["klubová stránka", "ligová súpiska"], "subject": "tím C",
            "attested_by": "reviewer:test"}
    assert cst.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", "team:c",
                                       provenance="review: doc3", author="reviewer:test",
                                       lineage=line) == "updated"
    old_lineage = cst._conn.execute("SELECT lineage FROM verified_binding").fetchone()[0]
    assert old_lineage
    long_prov = "review: " + "x" * 1500
    assert cst.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", "team:c",
                                       provenance=long_prov, author="reviewer:test") == "updated"
    meta = json.loads(cst._conn.execute("SELECT detail FROM audit WHERE action='supersede' "
                                        "ORDER BY id DESC LIMIT 1").fetchone()[0])
    assert meta["action"] == "updated"
    assert meta["before"]["lineage"] == json.loads(old_lineage), meta["before"]
    assert meta["after"]["provenance"] == long_prov, len(meta["after"]["provenance"])
    # identity audit sa NEskracuje: 4200-znakový revoke_reason nesmie vytlačiť lineage
    line2 = {"authority": "SFZ", "source_record": "doc:druha", "origins": ["a origin", "b origin"],
             "subject": "tím C", "attested_by": "reviewer:test"}
    assert cst.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", "team:c",
                                       provenance="review: doc4", author="reviewer:test",
                                       lineage=line2) == "updated"
    old_lineage2 = cst._conn.execute("SELECT lineage FROM verified_binding").fetchone()[0]
    assert cst.revoke_verified_binding(KIND, "Fortuna", "s", "soccer", "n",
                                       author="reviewer:test", reason="r" * 4200) is True
    assert cst.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", "team:c",
                                       provenance="review: doc4", author="reviewer:test",
                                       lineage=line2, revive=True) == "revived"
    meta = json.loads(cst._conn.execute("SELECT detail FROM audit WHERE action='supersede' "
                                        "ORDER BY id DESC LIMIT 1").fetchone()[0])
    assert meta["action"] == "revived"
    assert meta["before"]["revoke_reason"] == "r" * 4200 and len(meta["before"]["revoke_reason"]) == 4200
    assert meta["before"]["lineage"] == json.loads(old_lineage2)
    assert meta["after"]["lineage"] == line2
    # dlhý canonical sa v supersede zázname tiež nesmie orezať
    long_canonical = "club:" + "c" * 2000
    assert cst.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", long_canonical,
                                       provenance="review: doc4", author="reviewer:test",
                                       lineage=line2, replace=True) == "replaced"
    meta = json.loads(cst._conn.execute("SELECT detail FROM audit WHERE action='supersede' "
                                        "ORDER BY id DESC LIMIT 1").fetchone()[0])
    assert meta["after"]["canonical"] == long_canonical
    assert meta["before"]["canonical"] == "team:c"
    cst.close()

    # ---------- 16. idempotencia verify: presný no-op neposunie verified_at ani revíziu ----------
    ipath = tmp / "idem.sqlite3"
    ist = MatchStore(path=str(ipath))
    assert ist.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", "team:a",
                                       provenance="review: doc",
                                       author="reviewer:test") == "inserted"
    row_at = ist._conn.execute("SELECT verified_at FROM verified_binding").fetchone()[0]
    rev = evidence_snapshot(path=ipath).revision
    assert ist.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", "team:a",
                                       provenance="review: doc",
                                       author="reviewer:test") == "unchanged"
    assert ist._conn.execute("SELECT verified_at FROM verified_binding").fetchone()[0] == row_at
    assert evidence_snapshot(path=ipath).revision == rev
    # odstránenie expirácie vyžaduje --replace (inak by z presnej zhody vznikla večná platnosť)
    assert ist.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", "team:a",
                                       provenance="review: doc", author="reviewer:test",
                                       valid_until=time.time() + 3600) == "updated"
    try:
        ist.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", "team:a",
                                    provenance="review: doc", author="reviewer:test")
    except MS.RegistryConflict as e:
        assert "expirácie" in e.conflicts[0]["reason"], e.conflicts
    else:
        raise AssertionError("odstránenie expirácie prešlo bez --replace")
    assert ist.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", "team:a",
                                       provenance="review: doc", author="reviewer:test",
                                       replace=True) == "replaced"
    # NaN/inf sa v SQLite viaže ako NULL = večná platnosť, preto musí zlyhať
    for bad in (float("nan"), float("inf"), float("-inf")):
        try:
            ist.record_verified_binding(KIND, "Fortuna", "s", "soccer", "nan", "team:nan",
                                        provenance="review: doc", author="reviewer:test",
                                        valid_until=bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"nekonеčná valid_until prijatá: {bad}")
    assert evidence_snapshot(path=ipath).lookup(KIND, "Fortuna", "s", "soccer",
                                                "nan") is None

    # ---------- 17. pôvod: echo/URL nie je nezávislosť, treba dve rôzne menované origins ----------
    for bad in ({"origins": ["feed:sportradar", "klubová stránka"]},
                {"origins": ["https://a.example/x", "https://b.example/y"]},
                {"origins": ["doc:a", "ligová súpiska"]},
                {"origins": ["klubová stránka"]},
                {"origins": ["Klubová stránka", "klubová  STRÁNKA"]},
                {"origins": ["a" * 200, "ligová súpiska"]},
                {"source_record": "doc:" + "z" * 300},
                {"attested_by": "someone-else"},
                {"subject": "  "},
                {"authority": ""}):
        try:
            ist.import_verified_bindings([_entry(native="echo", lineage=_lineage(**bad))],
                                         author="operator")
        except ValueError:
            pass
        else:
            raise AssertionError(f"neplatný pôvod prijatý: {bad}")
    for bad_key in ("verified_at", "author", "confidence_note"):
        entry = _entry(native="future")
        entry[bad_key] = 9e9
        try:
            ist.import_verified_bindings([entry], author="operator")
        except ValueError:
            pass
        else:
            raise AssertionError(f"import prijal neznámy kľúč {bad_key}")
    for bad in (float("nan"), float("inf"), float("-inf")):
        try:
            ist.import_verified_bindings([_entry(native="nan", valid_until=bad)],
                                         author="operator")
        except ValueError:
            pass
        else:
            raise AssertionError(f"import prijal nekonеčnú valid_until: {bad}")
    # presný tvar návrhu resolvera (externý anchor + natívne eventy, žiadny nezávislý
    # doklad) sa nesmie dať premeniť na overenie: echo nie je pôvod
    witness = {"external": ["sportradar", "123"], "native_events": ["a", "b"],
               "sources": [["Fortuna", "prematch"], ["Tipsport", "prematch"]], "start": 1.0}
    try:
        ist.import_verified_bindings([_entry(native="witness", lineage=witness)],
                                     author="operator")
    except ValueError:
        pass
    else:
        raise AssertionError("echo witness sa nesmie stať overením")
    assert evidence_snapshot(path=ipath).lookup(KIND, "Fortuna", "bulk_prematch", "soccer",
                                                "witness") is None
    assert evidence_snapshot(path=ipath).lookup(KIND, "Fortuna", "bulk_prematch", "soccer",
                                                "echo") is None

    # ---------- 18. import: dry-run, zápis, idempotencia, lineage, verified_at = čas zápisu ----------
    dry = ist.import_verified_bindings([_entry()], author="operator", dry_run=True)
    assert dry["dry_run"] is True and dry["written"] == 0, dry
    assert dry["actions"][0]["action"] == "inserted", dry
    assert ist._conn.execute("SELECT COUNT(*) FROM verified_binding").fetchone()[0] == 1
    before_rev = evidence_snapshot(path=ipath).revision
    real = ist.import_verified_bindings([_entry()], author="operator")
    assert real["written"] == 1 and not real["dry_run"], real
    snap = evidence_snapshot(path=ipath)
    assert snap.revision != before_rev
    rec = snap.lookup(KIND, "Fortuna", "bulk_prematch", "soccer", "alfa fc")
    assert rec.canonical == "team:1" and json.loads(rec.lineage)["authority"] == "SFZ", rec
    assert abs(rec.verified_at - time.time()) < 120, "verified_at musí byť čas zápisu"
    rev = snap.revision
    again = ist.import_verified_bindings([_entry()], author="operator")
    assert again["actions"][0]["action"] == "unchanged" and again["written"] == 0, again
    assert evidence_snapshot(path=ipath).revision == rev, "idempotentný import nesmie meniť revíziu"
    # presný duplicitný kľúč v súbore = jedna položka; rozdielny obsah = chyba bez zápisu
    dup = ist.import_verified_bindings([_entry(native="dup"), _entry(native="dup")],
                                       author="operator")
    assert dup["written"] == 1, dup
    count = ist._conn.execute("SELECT COUNT(*) FROM verified_binding").fetchone()[0]
    try:
        ist.import_verified_bindings([_entry(native="dup2"),
                                      _entry(native="dup3"),
                                      _entry(native="dup3", canonical="team:x")], author="operator")
    except ValueError as e:
        assert "duplicit" in str(e), e
    else:
        raise AssertionError("duplicitný kľúč s iným obsahom prešiel")
    dup_snap = evidence_snapshot(path=ipath)
    assert dup_snap.lookup(KIND, "Fortuna", "bulk_prematch", "soccer", "dup2") is None
    assert dup_snap.lookup(KIND, "Fortuna", "bulk_prematch", "soccer", "dup3") is None
    assert ist._conn.execute("SELECT COUNT(*) FROM verified_binding").fetchone()[0] == count

    # ---------- 19. konflikt v dávke = rollback celého importu (žiadne čiastočné zápisy) ----------
    rev = evidence_snapshot(path=ipath).revision
    audit_before = ist._conn.execute("SELECT COUNT(*) FROM audit").fetchone()[0]
    try:
        ist.import_verified_bindings([_entry(native="new one", canonical="team:new"),
                                      _entry(native="alfa fc", canonical="team:evil")],
                                     author="operator")
    except MS.RegistryConflict as e:
        assert e.conflicts[0]["action"] == "conflict", e.conflicts
    else:
        raise AssertionError("konflikt v dávke musí zrušiť celý import")
    now_snap = evidence_snapshot(path=ipath)
    assert now_snap.revision == rev
    assert now_snap.lookup(KIND, "Fortuna", "bulk_prematch", "soccer", "new one") is None
    assert ist._conn.execute("SELECT COUNT(*) FROM audit").fetchone()[0] == audit_before
    dry = ist.import_verified_bindings([_entry(native="alfa fc", canonical="team:evil")],
                                       author="operator", dry_run=True)
    assert dry["actions"][0]["action"] == "conflict" and dry["written"] == 0, dry

    # ---------- 20. revokované viazanie import nikdy nevzkriesi; reader vidí revokáciu hneď ----------
    assert evidence_snapshot(path=ipath).lookup(KIND, "Fortuna", "bulk_prematch", "soccer",
                                                "dup").active is True
    assert ist.revoke_verified_binding(KIND, "Fortuna", "bulk_prematch", "soccer", "dup",
                                       author="operator", reason="zlé družstvo") is True
    tomb = evidence_snapshot(path=ipath).lookup(KIND, "Fortuna", "bulk_prematch", "soccer", "dup")
    assert tomb is not None and tomb.active is False and tomb.revoked_at is not None, tomb
    try:
        ist.import_verified_bindings([_entry(native="dup")], author="operator")
    except MS.RegistryConflict as e:
        assert e.conflicts[0]["action"] == "revoked", e.conflicts
    else:
        raise AssertionError("import vzkriesil revokované viazanie")
    assert evidence_snapshot(path=ipath).lookup(KIND, "Fortuna", "bulk_prematch", "soccer",
                                                "dup").active is False

    # ---------- 21. participant_id: presné natívne ID, rovnaká validácia a idempotencia ----------
    pid = ist.import_verified_bindings([_entry(kind="participant_id", native="12345",
                                               canonical="team:1", provenance="review: roster")],
                                       author="operator")
    assert pid["written"] == 1, pid
    pid_rec = evidence_snapshot(path=ipath).lookup("participant_id", "Fortuna", "bulk_prematch",
                                                   "soccer", "12345")
    assert pid_rec is not None and pid_rec.canonical == "team:1", pid_rec
    assert ist.import_verified_bindings([_entry(kind="participant_id", native="12345",
                                                canonical="team:1",
                                                provenance="review: roster")],
                                        author="operator")["written"] == 0
    ist.close()

    # ---------- 22. migrácia: starý 3-druhový register čitateľný, po migrácii prijme participant_id ----------
    old_len = len(MS._SCHEMA) - (len(MS._REGISTRY_SCHEMA) - 2)   # stav pred ALTER/rebuildom
    mpath = tmp / "migrate.sqlite3"
    c = sqlite3.connect(str(mpath))
    for stmt in MS._SCHEMA[:old_len]:
        c.execute(stmt)
    c.execute(f"PRAGMA user_version = {old_len}")
    c.execute("INSERT INTO verified_binding(kind, bookmaker, source, sport, native, canonical, "
              "confidence, provenance, author, verified_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
              (KIND, "Fortuna", "s", "soccer", "n", "team:a", 1.0, "review: doc", "op", 1.0))
    c.commit()
    c.close()
    old = evidence_snapshot(path=mpath)          # starý register = fail closed, nie prázdny
    assert old.available is False and old.records == (), old
    mst = MatchStore(path=str(mpath))
    assert mst.health["schema"] == len(MS._SCHEMA), mst.health
    assert evidence_snapshot(path=mpath).lookup(KIND, "Fortuna", "s", "soccer",
                                                "n").canonical == "team:a"
    assert mst.record_verified_binding("participant_id", "Fortuna", "s", "soccer", "9",
                                       "team:a", provenance="review: doc",
                                       author="op") == "inserted"
    cols = [r[1] for r in mst._conn.execute("PRAGMA table_info(verified_binding)")]
    assert "lineage" in cols, cols
    mst.close()
    mst2 = MatchStore(path=str(mpath))           # druhá inicializácia nesmie zopakovať DDL
    assert mst2.health["schema"] == len(MS._SCHEMA) and mst2.health["stateless"] is False
    assert evidence_snapshot(path=mpath).lookup("participant_id", "Fortuna", "s", "soccer",
                                                "9").canonical == "team:a"
    mst2.close()

    # ---------- 23. CLI: import dry-run/rerun/konflikt, verify vyžaduje lineage, revoke blokuje ----------
    from . import identity_registry_cli as CLI
    clp = tmp / "cli.sqlite3"
    doc = {"schema": 1, "author": "operator",
           "entries": [_entry(native="cli one", canonical="team:cli")]}
    f = tmp / "import.json"
    f.write_text(json.dumps(doc), encoding="utf-8")
    assert CLI.main(["--store", str(clp), "init"]) == 0
    assert CLI.main(["--store", str(clp), "import", str(f), "--dry-run"]) == 0
    assert evidence_snapshot(path=clp).lookup(KIND, "Fortuna", "bulk_prematch", "soccer",
                                              "cli one") is None
    assert CLI.main(["--store", str(clp), "import", str(f)]) == 0
    assert evidence_snapshot(path=clp).lookup(KIND, "Fortuna", "bulk_prematch", "soccer",
                                              "cli one").canonical == "team:cli"
    assert CLI.main(["--store", str(clp), "import", str(f)]) == 0      # idempotentný rerun
    badf = tmp / "bad.json"
    badf.write_text(json.dumps({"schema": 1, "author": "operator",
                                "entries": [_entry(native="cli one", canonical="team:other")]}),
                    encoding="utf-8")
    assert CLI.main(["--store", str(clp), "import", str(badf)]) == 1
    assert evidence_snapshot(path=clp).lookup(KIND, "Fortuna", "bulk_prematch", "soccer",
                                              "cli one").canonical == "team:cli"
    verify = ["--store", str(clp), "verify", "--kind", KIND, "--bookmaker", "Fortuna",
              "--source", "cli_verify", "--sport", "soccer", "--native", "n",
              "--canonical", "team:n", "--provenance", "review: doc", "--author", "operator",
              "--authority", "SFZ", "--source-record", "doc:x",
              "--origin", "klubová stránka", "--origin", "ligová súpiska",
              "--subject", "tím N"]
    assert CLI.main(verify) == 0
    assert CLI.main(verify) == 0                                        # presný no-op
    assert CLI.main(["--store", str(clp), "revoke", "--kind", KIND, "--bookmaker", "Fortuna",
                     "--source", "cli_verify", "--sport", "soccer", "--native", "n",
                     "--author", "operator", "--reason", "test"]) == 0
    assert CLI.main(verify) == 1                                        # bez --revive sa neobnoví
    assert CLI.main(verify + ["--revive", "--dry-run"]) == 0
    cli_rec = evidence_snapshot(path=clp).lookup(KIND, "Fortuna", "cli_verify", "soccer", "n")
    assert cli_rec.active is False and json.loads(cli_rec.lineage)["subject"] == "tím N", cli_rec
    mismatch = {"schema": 1, "author": "operator",
                "entries": [_entry(native="x", lineage=_lineage(attested_by="other"))]}
    mf = tmp / "mismatch.json"
    mf.write_text(json.dumps(mismatch), encoding="utf-8")
    assert CLI.main(["--store", str(clp), "import", str(mf)]) == 2      # cudzie potvrdenie
    nanf = tmp / "nan.json"
    nanf.write_text(json.dumps({"schema": 1, "author": "operator",
                                "entries": [_entry(native="nan", valid_until=float("nan"))]}),
                    encoding="utf-8")
    assert CLI.main(["--store", str(clp), "import", str(nanf)]) == 2     # NaN expirácia

    # ---------- 24. import/dry-run nesmie meniť FS: chýbajúci, starý, poškodený, recovery ----------
    from .match_store import import_verified_bindings as run_import
    absent = tmp / "absent" / "reg.sqlite3"
    absent.parent.mkdir()
    for dry in (True, False):
        try:
            run_import(absent, [_entry()], author="operator", dry_run=dry)
        except ValueError as e:
            assert "neexistuje" in str(e), e
        else:
            raise AssertionError("import na chýbajúci register musí zlyhať")
    assert not absent.exists() and not list(absent.parent.iterdir())
    verify_absent = ["--store", str(absent), "verify", "--kind", KIND, "--bookmaker", "Fortuna",
                     "--source", "s", "--sport", "soccer", "--native", "n",
                     "--canonical", "team:n", "--provenance", "review: doc",
                     "--author", "operator", "--authority", "SFZ", "--source-record", "doc:x",
                     "--origin", "a", "--origin", "b", "--subject", "x", "--dry-run"]
    assert CLI.main(verify_absent) == 2 and not absent.exists()
    assert CLI.main(verify_absent + ["--valid-until", "nan"]) == 2
    # stará schéma: import ani dry-run nesmú migrovať ani zapísať
    lpath = tmp / "legacy_import.sqlite3"
    c = sqlite3.connect(str(lpath))
    for stmt in MS._SCHEMA[:old_len]:
        c.execute(stmt)
    c.execute(f"PRAGMA user_version = {old_len}")
    c.commit()
    c.close()
    before = (lpath.read_bytes(), sorted(p.name for p in tmp.iterdir()))
    for dry in (True, False):
        try:
            run_import(lpath, [_entry()], author="operator", dry_run=dry)
        except ValueError as e:
            assert "schému" in str(e), e
        else:
            raise AssertionError("import do starej schémy musí zlyhať")
    assert lpath.read_bytes() == before[0] and sorted(p.name for p in tmp.iterdir()) == before[1]
    legacy_cli = [x.replace(str(absent), str(lpath)) for x in verify_absent]
    assert CLI.main(legacy_cli) == 2                 # verify sa starej schémy nedotkne
    assert lpath.read_bytes() == before[0]
    # chýbajúca tabuľka pri klamlivom user_version = nedostupný register (fail closed)
    dpath = tmp / "dropped.sqlite3"
    dst = MatchStore(path=str(dpath))
    dst.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", "team:a",
                                provenance="review: doc", author="operator")
    dst.close()
    raw = sqlite3.connect(str(dpath))
    raw.execute("DROP TABLE identity_candidate")
    raw.commit()
    raw.close()
    assert evidence_snapshot(path=dpath).available is False
    for dry in (True, False):
        try:
            run_import(dpath, [_entry()], author="operator", dry_run=dry)
        except ValueError as e:
            assert "schému" in str(e), e
        else:
            raise AssertionError("import prijal register s chýbajúcou tabuľkou")
    body = dpath.read_bytes()
    assert CLI.main([x.replace(str(absent), str(dpath)) for x in verify_absent]) == 2
    assert dpath.read_bytes() == body
    # poškodený súbor: žiadna karanténa, marker ani záloha
    xpath = tmp / "corrupt_import.sqlite3"
    xpath.write_bytes(b"this is not a sqlite database")
    before = (xpath.read_bytes(), sorted(p.name for p in tmp.iterdir()))
    for dry in (True, False):
        try:
            run_import(xpath, [_entry()], author="operator", dry_run=dry)
        except ValueError:
            pass
        else:
            raise AssertionError("import do poškodeného registra musí zlyhať")
    assert xpath.read_bytes() == before[0] and sorted(p.name for p in tmp.iterdir()) == before[1]
    # recovery marker: import ho nikdy nepotvrdí ani nezruší
    mpath2 = tmp / "marked_import.sqlite3"
    mk = MatchStore(path=str(mpath2))
    mk.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", "team:a",
                               provenance="review: doc", author="operator")
    mk.close()
    marker = MS.recovery_marker(mpath2)
    marker.write_text("{}")
    body = mpath2.read_bytes()
    names = sorted(p.name for p in tmp.iterdir())
    for dry in (True, False):
        try:
            run_import(mpath2, [_entry()], author="operator", dry_run=dry)
        except ValueError as e:
            assert "obnovu" in str(e), e
        else:
            raise AssertionError("import cez recovery marker musí zlyhať")
    assert marker.exists() and mpath2.read_bytes() == body
    assert sorted(p.name for p in tmp.iterdir()) == names
    # verify/import/náhľad ostávajú pri markri zablokované
    try:
        MS.preview_verified_binding(mpath2, KIND, "Fortuna", "s", "soccer", "n", "team:a",
                                    provenance="review: doc", author="operator")
    except ValueError as e:
        assert "obnovu" in str(e), e
    else:
        raise AssertionError("preview cez recovery marker musí zlyhať")
    # auditovaná revokácia je povolená aj počas karantény (reaplikácia pred ack)
    assert MS.revoke_verified_binding(mpath2, KIND, "Fortuna", "s", "soccer", "n",
                                      author="operator",
                                      reason="reaplikácia novšej revokácie") is True
    assert marker.exists(), "revoke nesmie potvrdiť obnovu"
    assert evidence_snapshot(path=mpath2).available is False
    assert MS.acknowledge_recovery(mpath2, author="operator",
                                   reason="porovnané, revokácia reaplikovaná") is True
    snap = evidence_snapshot(path=mpath2)
    assert snap.available is True
    rec = snap.lookup(KIND, "Fortuna", "s", "soccer", "n")
    assert rec is not None and rec.active is False, rec
    ac = sqlite3.connect(str(mpath2))
    acts = [r[0] for r in ac.execute("SELECT action FROM audit ORDER BY id")]
    ac.close()
    assert "revoke" in acts and "recovery_ack" in acts, acts
    # chýbajúci stĺpec (DROP COLUMN verified_at) pri klamlivom user_version = fail closed
    colpath = tmp / "missing_col.sqlite3"
    c = sqlite3.connect(str(colpath))
    for stmt in MS._SCHEMA:
        if "verified_at REAL NOT NULL, " in stmt:
            stmt = stmt.replace("verified_at REAL NOT NULL, ", "")
        c.execute(stmt)
    c.execute(f"PRAGMA user_version = {len(MS._SCHEMA)}")
    c.commit()
    c.close()
    assert evidence_snapshot(path=colpath).available is False
    try:
        run_import(colpath, [_entry()], author="operator", dry_run=True)
    except ValueError as e:
        assert "schému" in str(e), e
    else:
        raise AssertionError("import prijal register bez verified_at")
    # zdravý register: dry-run nič nezmení
    hp = tmp / "healthy_import.sqlite3"
    hst = MatchStore(path=str(hp))
    hst.record_verified_binding(KIND, "Fortuna", "s", "soccer", "n", "team:a",
                                provenance="review: doc", author="operator")
    hst.close()
    body = hp.read_bytes()
    names = sorted(p.name for p in tmp.iterdir())
    plan = run_import(hp, [_entry()], author="operator", dry_run=True)
    assert plan["dry_run"] is True and plan["written"] == 0, plan
    assert hp.read_bytes() == body
    # preview na WAL registri smie nechať len SQLite sidecary, nikdy zmenu registra
    extra = set(p.name for p in tmp.iterdir()) - set(names)
    assert extra <= {hp.name + "-wal", hp.name + "-shm"}, extra

    print("Overený register identít: všetky testy prešli ✅")


if __name__ == "__main__":
    run()
