"""Testy overeného scoped registra identít (evidence_snapshot + verified_binding).

Všetko offline v temp adresári: migrácia, presné menné priestory bez legacy
aliasov, tombstony, expirácia cez now=, deterministická revízia, fail-closed
pri poškodenom/novejšom registri, kandidáti bez auto-promotion a audit.
"""
from __future__ import annotations

import sqlite3
import tempfile
from pathlib import Path

from . import match_store as MS
from .match_store import MatchStore, evidence_snapshot

KIND = "participant"


def _store(tmp: Path) -> MatchStore:
    return MatchStore(path=str(tmp / "registry.sqlite3"))


def _verify(st: MatchStore, native: str = "slovan bratislava", canonical: str = "team:1",
            **kw) -> None:
    kw.setdefault("provenance", "review: club page + league roster 2026-11-28")
    kw.setdefault("author", "reviewer:test")
    st.record_verified_binding(KIND, "Fortuna", "fortuna_prematch", "soccer", native,
                               canonical, **kw)


def run() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="verified-registry-tests-"))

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

    # ---------- 6. re-verifikácia po revokácii obnoví platnosť ----------
    _verify(st, confidence=0.9)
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

    print("Overený register identít: všetky testy prešli ✅")
