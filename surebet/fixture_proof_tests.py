"""Fixture-scoped overené väzby (fxv1): aditívny druhý priechod nad legacy skupinami.

Kľúč `fxv1|<role>|<zápas>|<výkop>|<domáci>|<hostia>|<fingerprint>` viaže jedného
konkrétneho člena (kniha+zdroj+šport+zápas) na presnú hlavičku a presný výkop.
Legacy cesta (`fixture_proof=False`) fx riadky nikdy nečíta: skupina A+B ostáva
v lige. Fx sa uplatní len medzi udalosťami mimo legacy skupín; celú legacy
skupinu môže nahradiť len úplný fx dôkaz vrátane každého jej člena.

Beží offline s dočasným registrom cez python -m surebet.tests.
"""
from __future__ import annotations
import json
import tempfile
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from . import identity, matcher
from .match_store import MatchStore, evidence_snapshot, import_verified_bindings
from .models import Event

START = 1_900_000_000.0
NOW = START - 3600.0
CANON_H = "tipsport:team:111"
CANON_A = "tipsport:team:222"
CANON_C = "tipsport:comp:9001"
FILE_SHA = "sha256:" + "a" * 64
LINEAGE = {"authority": "owner checklist", "source_record": FILE_SHA + "#rq_x",
           "origins": ["owner-provided event list", "native header capture"],
           "attested_by": "test", "subject": "fixture_proof_tests"}
PROV = json.dumps({"file": FILE_SHA, "proposal": "rq_x"}, sort_keys=True)


def _ev(book, fid, home, away, *, source="prematch", sport="soccer", league="Liga X",
        comp=None, pids=None, refs=None, live=False):
    return Event(f"{book}:{fid}", sport, league, home, away,
                 datetime.fromtimestamp(START, tz=timezone.utc), live=live,
                 competition_id=comp, participant_ids=pids, refs=dict(refs or {}),
                 start_real=True, identity_source=(book, source))


def _tips(pids=("team:111", "team:222")):
    return _ev("TipsportSK", "9000001", "Alpha FC", "Beta FC", source="prematch-cdp",
               comp="9001", pids=pids, refs={"sportradar": "55"})


def _peer(fid="b1", home="Alpha FC", away="Beta FC", **kw):
    return _ev("BookB", fid, home, away, comp="BX", refs={"sportradar": "55"}, **kw)


def _row(kind, book, source, sport, native, canonical, valid_until=None, provenance="test"):
    return dict(kind=kind, book=book, source=source, sport=sport, native=native,
                canonical=canonical, valid_until=valid_until, provenance=provenance)


def _tips_rows():
    return [_row("participant_id", "TipsportSK", "prematch-cdp", "soccer", "team:111", CANON_H),
            _row("participant_id", "TipsportSK", "prematch-cdp", "soccer", "team:222", CANON_A),
            _row("competition", "TipsportSK", "prematch-cdp", "soccer", "9001", CANON_C)]


def _fx_rows(book="BookB", source="prematch", sport="soccer", fid="b1", home="Alpha FC",
             away="Beta FC", league="Liga X", comp="BX", refs=None, pids=None,
             canon_h=CANON_H, canon_a=CANON_A, canon_c=CANON_C, valid_until=START,
             provenance=PROV):
    kw = dict(fixture_id=fid, start=START, home=home, away=away, sport=sport,
              league=league, competition_id=comp, refs=refs or {"sportradar": "55"},
              participant_ids=pids)
    return [_row("participant", book, source, sport,
                 identity.fixture_proof_native("home", **kw), canon_h, valid_until, provenance),
            _row("participant", book, source, sport,
                 identity.fixture_proof_native("away", **kw), canon_a, valid_until, provenance),
            _row("competition", book, source, sport,
                 identity.fixture_proof_native("comp", **kw), canon_c, valid_until, provenance)]


@contextmanager
def _reg(rows, now=NOW):
    with tempfile.TemporaryDirectory(prefix="fxproof-") as td:
        path = Path(td) / "r.sqlite3"
        MatchStore(path=str(path)).close()
        import_verified_bindings(path, [_entry(r) for r in rows], author="test")
        yield evidence_snapshot(path=path, now=now), path


def _resolve(events, snap):
    return matcher.resolve_verified([[e] for e in events], evidence=snap, anchor_bridge=False)


def _groups(res):
    return sorted(tuple(sorted(g.members)) for g in res.confirmed if len(g.members) >= 2)


def _group(res):
    groups = [g for g in res.confirmed if len(g.members) >= 2]
    assert len(groups) == 1, [g.members for g in res.confirmed]
    return groups[0]


def _tips_fx_rows(pids=("team:111", "team:222")):
    return _fx_rows(book="TipsportSK", source="prematch-cdp", fid="9000001",
                    comp="9001", pids=pids)


def fx_join_and_verify() -> None:
    rows = _tips_rows() + _tips_fx_rows() + _fx_rows()
    with _reg(rows) as (snap, _):
        tips, peer = _tips(), _peer()
        res = _resolve([tips, peer], snap)
        assert _groups(res) == [("BookB:b1", "TipsportSK:9000001")], _groups(res)
        group = _group(res)
        assert group.identity_proof.fixture_scoped
        assert matcher.verify_event_group(group, snap)
        for mid in ("BookB:b1", "TipsportSK:9000001"):
            sig = group.identity_proof.signatures[mid]
            assert any(r.native.startswith("fxv1|") for r in sig.records), sig.records
        # Legacy re-derivácia (fixture_proof=False) fx skupinu nesmie potvrdiť:
        # Tipsport strana ostáva "name", inštancia sa rozpadne.
        forged = matcher._copy(group)
        forged.identity_proof = replace(group.identity_proof, fixture_scoped=False)
        assert not matcher.verify_event_group(forged, snap)
        # Zmena participant_ids pod rovnakou hlavičkou rozbije fx dôkaz (fingerprint):
        # fx records zmiznú, legacy derivácia ostáva.
        sig2 = identity.fixture_evidence(_tips(pids=("team:111", "team:999")), snap,
                                         fixture_proof=True)
        assert sig2 is not None
        assert not any(r.native.startswith("fxv1|") for r in sig2.records), sig2.records


def fx_requires_tipsport_participant_ids() -> None:
    """Tipsport bez natívnych ID (overview): fx riadky sú naviazané na pids=None,
    ale bez všeobecných participant_id väzieb Tipsport nemá contexts -> žiadna skupina."""
    rows = _tips_fx_rows(pids=None) + _fx_rows()
    with _reg(rows) as (snap, _):
        res = _resolve([_tips(pids=None), _peer()], snap)
        assert _groups(res) == [], _groups(res)

def _legacy_ab_rows():
    return [_row("participant", "BookA", "prematch", "soccer", "alpha fc", CANON_H),
            _row("participant", "BookA", "prematch", "soccer", "beta fc", CANON_A),
            _row("participant", "BookB", "prematch", "soccer", "alpha fc", CANON_H),
            _row("participant", "BookB", "prematch", "soccer", "beta fc", CANON_A),
            _row("competition", "BookA", "prematch", "soccer", "CA", CANON_C),
            _row("competition", "BookB", "prematch", "soccer", "CB", CANON_C)]


def legacy_group_upgraded_only_by_complete_fx_proof() -> None:
    """A+B legacy; úplné fx na A, B aj Tipsporte + Tipsport PID -> upgrade A+B+Tipsport."""
    rows = _legacy_ab_rows() + _tips_fx_rows() \
        + _fx_rows(book="BookA", fid="a1", comp="CA") \
        + _fx_rows(book="BookB", fid="b1", comp="CB")
    a = _ev("BookA", "a1", "Alpha FC", "Beta FC", comp="CA", refs={"sportradar": "55"})
    b = _ev("BookB", "b1", "Alpha FC", "Beta FC", comp="CB", refs={"sportradar": "55"})
    with _reg(rows) as (snap, _):
        res = _resolve([a, b, _tips()], snap)
        assert _groups(res) == [("BookA:a1", "BookB:b1", "TipsportSK:9000001")], _groups(res)
        group = _group(res)
        assert group.identity_proof.fixture_scoped
        assert matcher.verify_event_group(group, snap)


def legacy_group_kept_when_fx_missing_on_one_member() -> None:
    """Chýba fx na B: A+B legacy ostáva, Tipsport ostáva singleton (žiadny čiastočný upgrade)."""
    rows = _legacy_ab_rows() + _tips_fx_rows() \
        + _fx_rows(book="BookA", fid="a1", comp="CA")
    a = _ev("BookA", "a1", "Alpha FC", "Beta FC", comp="CA")
    b = _ev("BookB", "b1", "Alpha FC", "Beta FC", comp="CB")
    with _reg(rows) as (snap, _):
        res = _resolve([a, b, _tips()], snap)
        assert _groups(res) == [("BookA:a1", "BookB:b1")], _groups(res)
        assert any(g.members == ["TipsportSK:9000001"] for g in res.confirmed)
        assert matcher.verify_event_group(_group(res), snap)


def legacy_group_unchanged_by_peer_fx() -> None:
    """A+B cez všeobecné väzby; A má aktívne fx na INÉ kanonické identity.

    Legacy priechod fx riadky nečíta: skupina, podpisy aj dôkaz ostanú presne
    legacy – žiadne fx records, žiadne veto, žiadna zmena inštancie."""
    rows = [_row("participant", "BookA", "prematch", "soccer", "alpha fc", "canon:a"),
            _row("participant", "BookA", "prematch", "soccer", "beta fc", "canon:b"),
            _row("participant", "BookB", "prematch", "soccer", "alpha fc", "canon:a"),
            _row("participant", "BookB", "prematch", "soccer", "beta fc", "canon:b"),
            _row("competition", "BookA", "prematch", "soccer", "CA", "L"),
            _row("competition", "BookB", "prematch", "soccer", "CB", "L")]
    rows += _fx_rows(book="BookA", fid="a1", comp="CA")
    a = _ev("BookA", "a1", "Alpha FC", "Beta FC", comp="CA")
    # B bez fx a s driftovanou ligou (legacy súťaž ide cez competition_id, nie text).
    b = _ev("BookB", "b1", "Alpha FC", "Beta FC", league="Iná liga", comp="CB")
    with _reg(rows) as (snap, _):
        res = _resolve([a, b], snap)
        assert _groups(res) == [("BookA:a1", "BookB:b1")], _groups(res)
        group = _group(res)
        assert not group.identity_proof.fixture_scoped
        assert matcher.verify_event_group(group, snap)
        for sig in group.identity_proof.signatures.values():
            assert not any(r.native.startswith("fxv1|") for r in sig.records), sig.records


def legacy_group_unchanged_when_peer_fx_revoked() -> None:
    """Revokované fx nesmie legacy skupinu rozbiť ani vetovať (na rozdiel od všeobecných väzieb)."""
    rows = [_row("participant", "BookA", "prematch", "soccer", "alpha fc", "canon:a"),
            _row("participant", "BookA", "prematch", "soccer", "beta fc", "canon:b"),
            _row("participant", "BookB", "prematch", "soccer", "alpha fc", "canon:a"),
            _row("participant", "BookB", "prematch", "soccer", "beta fc", "canon:b"),
            _row("competition", "BookA", "prematch", "soccer", "CA", "L"),
            _row("competition", "BookB", "prematch", "soccer", "CB", "L")]
    fx = _fx_rows(book="BookA", fid="a1", comp="CA")
    a = _ev("BookA", "a1", "Alpha FC", "Beta FC", comp="CA")
    b = _ev("BookB", "b1", "Alpha FC", "Beta FC", comp="CB")
    with tempfile.TemporaryDirectory(prefix="fxproof-") as td:
        path = Path(td) / "r.sqlite3"
        store = MatchStore(path=str(path))
        try:
            import_verified_bindings(path, [_entry(r) for r in rows + fx], author="test")
            for r in fx:
                assert store.revoke_verified_binding(r["kind"], r["book"], r["source"],
                                                     r["sport"], r["native"], author="test")
        finally:
            store.close()
        snap = evidence_snapshot(path=path, now=NOW)
        res = _resolve([a, b], snap)
        assert _groups(res) == [("BookA:a1", "BookB:b1")], _groups(res)
        assert matcher.verify_event_group(_group(res), snap)


def fx_inert_on_peer_name_drift() -> None:
    rows = _tips_rows() + _tips_fx_rows() + _fx_rows()
    with _reg(rows) as (snap, _):
        res = _resolve([_tips(), _peer(away="Beta United")], snap)
        assert _groups(res) == [], _groups(res)


def fx_inert_on_swapped_orientation() -> None:
    rows = _tips_rows() + _tips_fx_rows() + _fx_rows()
    with _reg(rows) as (snap, _):
        res = _resolve([_tips(), _peer(home="Beta FC", away="Alpha FC")], snap)
        assert _groups(res) == [], _groups(res)


def fx_does_not_leak_to_other_fixture() -> None:
    rows = _tips_rows() + _tips_fx_rows() + _fx_rows()
    with _reg(rows) as (snap, _):
        res = _resolve([_tips(), _peer(), _peer(fid="b2")], snap)
        assert _groups(res) == [("BookB:b1", "TipsportSK:9000001")], _groups(res)
        assert any(g.members == ["BookB:b2"] for g in res.confirmed)


def competing_fixture_of_same_book_blocks_fx_group() -> None:
    """Druhý zápas tej istej knihy s vlastným fx na tie isté identity = konkurencia."""
    rows = _tips_rows() + _tips_fx_rows() + _fx_rows() + _fx_rows(fid="b2")
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "registry"
        MatchStore(path=str(path)).close()
        assert _raises(lambda: import_verified_bindings(path, [_entry(r) for r in rows], author="test"))


def general_binding_wins_over_fx_on_disagreement() -> None:
    """Nesúlad všeobecného mapovania s tripletom vetuje LEN fx cestu:
    fixture_proof=True -> None, legacy derivácia ostáva nedotknutá."""
    rows = _tips_rows() + _tips_fx_rows() + _fx_rows() + [
        _row("participant", "BookB", "prematch", "soccer", "alpha fc", "canon:other-a"),
        _row("participant", "BookB", "prematch", "soccer", "beta fc", "canon:other-b"),
        _row("competition", "BookB", "prematch", "soccer", "BX", CANON_C)]
    with _reg(rows) as (snap, _):
        peer = _peer()
        assert identity.fixture_evidence(peer, snap, fixture_proof=True) is None
        legacy = identity.fixture_evidence(peer, snap)
        assert legacy is not None and legacy.sides[0][0] == ("mapped", "canon:other-a"), legacy
        res = _resolve([_tips(), peer], snap)
        assert _groups(res) == [], _groups(res)


def fx_refused_for_pair() -> None:
    rows = _tips_rows() + _fx_rows(sport="tennis", home="Krawietz K./Puetz T.",
                                   away="Diaz P./Perez R.", league="ATP")
    # Tipsport riadky prepisujeme na tenisový šport.
    rows = [dict(r, sport="tennis") if r["book"] == "TipsportSK" else r for r in rows]
    tips = _ev("TipsportSK", "9000001", "Krawietz K./Puetz T.", "Diaz P./Perez R.",
               source="prematch-cdp", sport="tennis", league="ATP", comp="9001",
               pids=("team:111", "team:222"))
    peer = _ev("BookB", "b1", "Krawietz K./Puetz T.", "Diaz P./Perez R.",
               sport="tennis", league="ATP", comp="BX")
    with _reg(rows) as (snap, _):
        sig = identity.fixture_evidence(peer, snap, fixture_proof=True)
        assert sig is not None and sig.sides[0][0][0] == "pair", sig
        assert not any(r.native.startswith("fxv1|") for r in sig.records)
        res = _resolve([tips, peer], snap)
        assert _groups(res) == [], _groups(res)


def fx_never_applies_live() -> None:
    rows = _tips_rows() + _tips_fx_rows() + _fx_rows()
    with _reg(rows) as (snap, _):
        res = _resolve([_tips(), _peer(live=True)], snap)
        assert _groups(res) == [], _groups(res)


def fx_expiry_is_exact_kickoff() -> None:
    rows = _tips_rows() + _tips_fx_rows() + _fx_rows()
    with _reg(rows, now=START - 1.0) as (snap, _):
        assert _groups(_resolve([_tips(), _peer()], snap)) == [("BookB:b1", "TipsportSK:9000001")]
    with _reg(rows, now=START) as (snap, _):
        assert _groups(_resolve([_tips(), _peer()], snap)) == []


def candidate_names_include_fx_embedded_names() -> None:
    """Inverzný lookup: snapshot registruje vložené mená fx riadkov, nie surový kľúč.

    Existujúci candidate_names -> candidate_index_keys tak nájde schválený aj
    konkurenčný fx zápas podľa jeho natívnych mien a času bez zmeny store/hub."""
    rows = _tips_rows() + _fx_rows()
    with _reg(rows) as (snap, _):
        sig = identity.fixture_evidence(_peer(), snap, fixture_proof=True)
        assert sig is not None
        names = set(identity.candidate_names(sig, snap))
        assert ("participant", "alpha fc") in names, names
        assert not any(v.startswith("fxv1|") for _, v in names), names


def competing_fixture_blocks_cohort_at_publication() -> None:
    rows = _tips_rows() + _tips_fx_rows() + _fx_rows() + [
        _row("participant", "BookB", "prematch", "soccer", "alpha fc", CANON_H),
        _row("participant", "BookB", "prematch", "soccer", "beta fc", CANON_A)]
    with _reg(rows) as (snap, _):
        group = _group(_resolve([_tips(), _peer()], snap))
        candidates = [_tips(), _peer()]
        assert matcher.cohort_compatible(group, snap, candidates)
        # Konkurenčný b9 (iný zápas tej istej knihy v tej istej inštancii)
        # cohort_compatible odmietne: rovnaká kniha dvakrát v koherentnej kohorte.
        assert not matcher.cohort_compatible(group, snap, candidates + [_peer(fid="b9")])


def _entry(row, *, valid_until="keep", provenance=None):
    e = dict(kind=row["kind"], bookmaker=row["book"], source=row["source"],
             sport=row["sport"], native=row["native"], canonical=row["canonical"],
             provenance=row.get("provenance", "test") if provenance is None else provenance,
             valid_until=row["valid_until"] if valid_until == "keep" else valid_until,
             lineage=dict(LINEAGE))
    return e


def _raises(fn) -> bool:
    try:
        fn()
    except ValueError:
        return True
    return False


def import_requires_complete_triplet_and_exact_expiry() -> None:
    with tempfile.TemporaryDirectory(prefix="fxproof-") as td:
        path = Path(td) / "r.sqlite3"
        MatchStore(path=str(path)).close()
        fx = _fx_rows()
        # Chýba comp riadok -> celý import sa odmietne.
        assert _raises(lambda: import_verified_bindings(
            path, [_entry(r) for r in fx[:2]], author="test"))
        # valid_until != presný výkop -> odmietnuté už pri príprave položky.
        assert _raises(lambda: import_verified_bindings(
            path, [_entry(r) for r in fx[:2]] + [_entry(fx[2], valid_until=START + 60)],
            author="test"))
        # Rovnaká kanonická identita pre home aj away -> odmietnuté.
        bad = [_entry(r) for r in fx]
        bad[1] = dict(bad[1], canonical=CANON_H)
        assert _raises(lambda: import_verified_bindings(path, bad, author="test"))
        result = import_verified_bindings(path, [_entry(r) for r in fx], author="test")
        assert result["written"] == 3, result
        # Presný re-import = no-op.
        again = import_verified_bindings(path, [_entry(r) for r in fx], author="test")
        assert again["written"] == 0, again


def fx_group_requires_one_tipsport_and_shared_proposal() -> None:
    """Bez Tipsportu žiadna fx skupina; rôzne proposal v provenance -> žiadna skupina."""
    rows = _tips_rows() + _tips_fx_rows() + _fx_rows()
    with _reg(rows) as (snap, _):
        res = _resolve([_peer()], snap)
        assert _groups(res) == []
    other = json.dumps({"file": FILE_SHA, "proposal": "rq_other"}, sort_keys=True)
    rows = _tips_rows() + _tips_fx_rows() + _fx_rows(provenance=other)
    with _reg(rows) as (snap, _):
        res = _resolve([_tips(), _peer()], snap)
        assert _groups(res) == [], _groups(res)
    # Import: fx riadky bez JSON provenance file/proposal sa odmietnu.
    with tempfile.TemporaryDirectory(prefix="fxproof-") as td:
        path = Path(td) / "r.sqlite3"
        MatchStore(path=str(path)).close()
        fx = _fx_rows(provenance="plain text")
        assert _raises(lambda: import_verified_bindings(
            path, [_entry(r) for r in fx], author="test"))


def import_rejects_tweaked_fingerprint_for_same_fixture_role() -> None:
    with tempfile.TemporaryDirectory(prefix="fxproof-") as td:
        path = Path(td) / "r.sqlite3"
        MatchStore(path=str(path)).close()
        fx = _fx_rows()
        import_verified_bindings(path, [_entry(r) for r in fx], author="test")
        # Iný fingerprint (iné refs) pre ten istý zápas+rolu: PK to neodchytí,
        # prefix-kontrola v transakcii musí – aj po revokácii home riadku.
        tweaked = _fx_rows(refs={"sportradar": "999"})
        assert _raises(lambda: import_verified_bindings(
            path, [_entry(r) for r in tweaked + fx], author="test"))
        preview = import_verified_bindings(path, [_entry(r) for r in tweaked], author="test", dry_run=True)
        assert all(row["action"] == "conflict" for row in preview["actions"])
        assert _raises(lambda: import_verified_bindings(
            path, [_entry(r) for r in tweaked], author="test"))
        store = MatchStore(path=str(path))
        try:
            store.revoke_verified_binding("participant", "BookB", "prematch", "soccer",
                                          fx[0]["native"], author="test")
        finally:
            store.close()
        assert _raises(lambda: import_verified_bindings(
            path, [_entry(r) for r in tweaked], author="test"))
        # Pôvodné riadky ostávajú nedotknuté (away/comp stále aktívne).
        snap = evidence_snapshot(path=path, now=NOW)
        assert snap.lookup("participant", "BookB", "prematch", "soccer", fx[1]["native"]) is not None
        assert snap.lookup("participant", "BookB", "prematch", "soccer", fx[1]["native"]).active


def reserved_namespace_is_closed() -> None:
    with tempfile.TemporaryDirectory(prefix="fxproof-") as td:
        path = Path(td) / "r.sqlite3"
        store = MatchStore(path=str(path))
        try:
            assert _raises(lambda: store.record_verified_binding(
                "participant", "BookB", "prematch", "soccer", "fxv1|bogus", "canon:x",
                provenance="test", author="test"))
            assert _raises(lambda: store.record_verified_binding(
                "participant_id", "BookB", "prematch", "soccer",
                identity.fixture_proof_native("home", fixture_id="b1", start=START,
                                              home="Alpha FC", away="Beta FC", sport="soccer"),
                CANON_H, provenance="test", author="test", valid_until=START))
            fx = _fx_rows()[0]
            assert _raises(lambda: store.record_verified_binding(
                fx["kind"], fx["book"], fx["source"], fx["sport"], fx["native"], fx["canonical"],
                provenance="test", author="test", valid_until=None))
            assert _raises(lambda: store.record_verified_binding(
                fx["kind"], fx["book"], fx["source"], fx["sport"], fx["native"], fx["canonical"],
                provenance="test", author="test", valid_until=START + 1))
        finally:
            store.close()


def subset_proposal_verifies_when_peer_offline_and_blocks_drift() -> None:
    """Podmnožinové overenie (R13): offline schválený člen (BookC) nezruší
    nedotknutú schválenú dvojicu; singleton, výkop aj drift prítomného BookC fail-closed."""
    rows = _tips_rows() + _tips_fx_rows() + _fx_rows()
    with _reg(rows) as (snap, path):
        tips, peer = _tips(), _peer()
        group = _group(_resolve([tips, peer], snap))
        assert matcher.verify_event_group(group, snap)
        assert all(g.identity_proof is None for g in _resolve([tips], snap).confirmed)
        assert not matcher.current_cohort(group, snap, START, None)
        other = _fx_rows(book="BookC", fid="c1")
        import_verified_bindings(path, [_entry(r) for r in other], author="test")
        newer = evidence_snapshot(path, now=NOW)
        # BookC:c1 je schválený, ale offline -> nedotknutá podmnožina (Tipsport + BookB) ostáva overená.
        assert matcher.verify_event_group(group, newer)
        assert _groups(_resolve([tips, peer], newer)) == [("BookB:b1", "TipsportSK:9000001")]
        # Prítomný BookC:c1 so zmenenou hlavičkou (drift) -> fail-closed!
        drifted_c = _ev("BookC", "c1", "Alpha FC", "Other FC", comp="BX", refs={"sportradar": "55"})
        assert not _groups(_resolve([tips, peer, drifted_c], newer))
        assert not matcher.cohort_compatible(group, newer, [tips, peer, drifted_c])


def run() -> None:
    fx_join_and_verify()
    subset_proposal_verifies_when_peer_offline_and_blocks_drift()
    fx_requires_tipsport_participant_ids()
    legacy_group_upgraded_only_by_complete_fx_proof()
    legacy_group_kept_when_fx_missing_on_one_member()
    legacy_group_unchanged_by_peer_fx()
    legacy_group_unchanged_when_peer_fx_revoked()
    fx_inert_on_peer_name_drift()
    fx_inert_on_swapped_orientation()
    fx_does_not_leak_to_other_fixture()
    competing_fixture_of_same_book_blocks_fx_group()
    general_binding_wins_over_fx_on_disagreement()
    fx_refused_for_pair()
    fx_never_applies_live()
    fx_expiry_is_exact_kickoff()
    candidate_names_include_fx_embedded_names()
    competing_fixture_blocks_cohort_at_publication()
    import_requires_complete_triplet_and_exact_expiry()
    fx_group_requires_one_tipsport_and_shared_proposal()
    import_rejects_tweaked_fingerprint_for_same_fixture_role()
    reserved_namespace_is_closed()
    from .identity_r13_fragility_tests import run as run_r13_fragility
    run_r13_fragility()
    print("fixture proof tests: additive fxv1 join, subset verification, legacy preservation, upgrade, expiry/import OK")


if __name__ == "__main__":
    run()
