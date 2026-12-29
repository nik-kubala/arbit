"""Komplexné offline regresné a kontraktové testy pre Wave 1 Matching & Arbitrage.

Overuje P1–P7, C2, C3, C4, C9, C10 a Wave 0 deep-link integráciu bez akýchkoľvek
sieťových volaní na reálne stávkovky.
"""
from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import threading
import urllib.error
import urllib.request
import zipfile
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import (
    arbitrage,
    consistency,
    identity,
    main as main_mod,
    match_profiles,
    match_store,
    matcher,
    publication,
    review_queue,
    review_xlsx,
    sister_feeds,
)
from .ingestion import bridge, contract, deeplink, freshness, overlap as overlap_contract, refresh as refresh_contract
from .inspector import arb as arb_mod, confidence, hub as hub_mod, overlap_export, server as server_mod
from .models import Event, Leg, Quote, SnapshotMarkets, Surebet


def _dt(offset_sec: float = 7200.0, base: float = 1_765_000_000.0) -> datetime:
    return datetime.fromtimestamp(base + offset_sec, tz=timezone.utc)


def _ev(
    book: str,
    sport: str,
    league: str,
    home: str,
    away: str,
    *,
    eid: str | None = None,
    offset_sec: float = 7200.0,
    ext_refs: dict[str, str] | None = None,
    markets: dict | None = None,
    now: float = 1_765_000_000.0,
    origin: str | None = None,
) -> Event:
    raw = eid or f"{home}:{away}"
    ref = raw if raw.startswith(book + ":") else f"{book}:{raw}"
    orig = origin or "prematch"
    mkts = markets if markets is not None else {
        "h2h": {
            "home": [Quote(bookmaker=book, price=2.10, updated=now, ref=ref, origin=orig, trace=f"{book}:{ref}:m1:s1", continuity="c1")],
            "away": [Quote(bookmaker=book, price=2.05, updated=now, ref=ref, origin=orig, trace=f"{book}:{ref}:m1:s2", continuity="c1")],
        }
    }
    return Event(
        id=ref,
        sport=sport,
        league=league,
        home=home,
        away=away,
        start=_dt(offset_sec, base=now),
        start_real=True,
        markets=mkts,
        refs=dict(ext_refs or {}),
        members=[ref],
        identity_source=(book, orig),
    )
def _fx(
    book: str,
    fid: str,
    sport: str,
    league: str,
    home: str,
    away: str,
    *,
    now: float = 1_765_000_000.0,
    start_offset: float = 7200.0,
    ext_refs: dict[str, str] | None = None,
    home_price: float = 2.15,
    away_price: float = 1.75,
    confirmed_at: float | None = None,
    url: str | None = None,
    mid: str = "m1",
    s1_id: str = "s1",
    s2_id: str = "s2",
    status: str = "open",
) -> contract.Fixture:
    conf = now if confirmed_at is None else confirmed_at
    sem = contract.Semantics(
        family="h2h",
        way=2,
        period="match",
        scope="full",
    )
    mkt = contract.Market(
        id=mid,
        type_id="1",
        name="Víťaz zápasu",
        status=status,
        confirmed_at=conf,
        observed_at=conf,
        selections=(
            contract.Selection(id=s1_id, name=home, price=home_price, status=status, role="home"),
            contract.Selection(id=s2_id, name=away, price=away_price, status=status, role="away"),
        ),
        semantics=sem,
    )
    return contract.Fixture(
        id=fid,
        name=f"{home} - {away}",
        sport_raw=sport,
        sport=sport,
        competition=league,
        home=home,
        away=away,
        start=now + start_offset,
        live=False,
        markets=(mkt,),
        refs=dict(ext_refs or {}),
        url=url,
        observed_at=conf,
        confirmed_at=conf,
        max_age=300.0,
    )


# ---------------------------------------------------------------------------
# 1. P1 + P5 + P6: Normalizácia, 6 FP dier, esports, trailing Z, adaptívne okná
# ---------------------------------------------------------------------------

def test_p1_p5_p6_normalization_and_fp_protections() -> None:
    # Trailing uppercase Z nie je ženský marker
    assert identity.squad_class_from_text("Earthfriends Tokyo Z") == identity.SquadClass()
    assert identity.squad_class_from_text("Boca Juniors") == identity.SquadClass()
    assert identity.squad_class_from_text("Argentinos Juniors") == identity.SquadClass()
    assert identity.squad_class_from_text("Barcelona B").reserve == "b"
    assert identity.squad_class_from_text("Ajax U21").age == "u21"
    assert identity.squad_class_from_text("Jong Ajax").reserve == "b"

    # Prísna kompatibilita triedy tímu (unknown vs b/u21/women musí zlyhať)
    assert not identity.squad_strict_compatible(identity.SquadClass(), identity.squad_class_from_text("Barcelona B"))
    assert not identity.squad_strict_compatible(identity.SquadClass(), identity.squad_class_from_text("Arsenal W"))
    assert not identity.squad_strict_compatible(identity.SquadClass(), identity.squad_class_from_text("Ajax U21"))
    assert identity.squad_strict_compatible(identity.squad_class_from_text("Jong Ajax"), identity.squad_class_from_text("Ajax U21"))
    assert identity.squad_strict_compatible(identity.squad_class_from_text("Barcelona B"), identity.squad_class_from_text("Barcelona Reserves"))
    assert identity.squad_strict_compatible(identity.SquadClass(), identity.SquadClass())

    # Esports titul z ligy
    assert identity.esport_game("ESL Pro League CS2") == "cs"
    assert identity.esport_game("LEC League of Legends") == "lol"
    assert identity.esport_game("BLAST SLAM") is None

    # 6 historických FP dier v diagnostickom engine aj v lexical_pair_score
    w1_rules = confidence.Rules.from_params(match_profiles.PRESETS["wave1"][1])
    fp_cases = [
        ("soccer", "La Liga", "Barcelona", "Sevilla", "Segunda B", "Barcelona B", "Sevilla"),
        ("icehockey", "Extraliga", "Vítkovice", "Sparta", "2. liga", "Vítkovice B", "Sparta"),
        ("soccer", "Premier League", "Manchester City", "Arsenal", "Premier League", "Manchester United", "Arsenal"),
        ("soccer", "La Liga", "Real Madrid", "Valencia", "La Liga", "Real Sociedad", "Valencia"),
        ("soccer", "Ligue 1", "PSG", "Lyon", "Ligue 1", "Paris FC", "Lyon"),
        ("esports", "ESL CS2", "Team Liquid", "G2 Esports", "LCS LoL", "Team Liquid", "G2 Esports"),
    ]
    fam_map = {"FortunaSK": "FortunaSK", "NikeSK": "NikeSK"}
    for sp, lg1, h1, a1, lg2, h2, a2 in fp_cases:
        e1 = _ev("FortunaSK", sp, lg1, h1, a1, eid=f"a:{h1}")
        e2 = _ev("NikeSK", sp, lg2, h2, a2, eid=f"b:{h2}")
        plan = confidence.candidates([[e1], [e2]], match_store.EvidenceSnapshot(0.0, True, {}, frozenset()), matcher.Resolution([]), fam_map, 1_765_000_000.0, rules=w1_rules)
        assert not plan.groups, f"FP unikol cez wave1: {h1} vs {h2}"

    # Pravé páry s viacjazyčnou normalizáciou, iniciálami a športovým oknom
    tp_cases = [
        ("soccer", "Medzinárodné", "Rakúsko", "Česko", "International", "Austria", "Czechia", 0),
        ("soccer", "La Liga", "Atl. Madrid", "FC Kodaň", "La Liga", "Atletico Madrid", "FC København", 1800),
        ("tennis", "ATP", "Novak Djokovic", "Carlos Alcaraz", "ATP", "Djokovic N.", "Alcaraz C.", 900),
        ("basketball", "B.League", "Earthfriends Tokyo Z", "Alvark Tokyo", "B.League", "Earthfriends Tokyo Z", "Alvark Tokyo", 0),
    ]
    for sp, lg1, h1, a1, lg2, h2, a2, dt in tp_cases:
        e1 = _ev("FortunaSK", sp, lg1, h1, a1, offset_sec=7200)
        e2 = _ev("NikeSK", sp, lg2, h2, a2, offset_sec=7200 + dt)
        plan = confidence.candidates([[e1], [e2]], match_store.EvidenceSnapshot(0.0, True, {}, frozenset()), matcher.Resolution([]), fam_map, 1_765_000_000.0, rules=w1_rules)
        assert len(plan.groups) == 1, f"TP nezachytený vo wave1: {h1} vs {h2}"

    # Konfliktné iniciály a tímové sufixy musia zlyhať
    assert matcher.lexical_pair_score("K. Novak", "M. Novak", kind="person")[0] == 0
    assert matcher.lexical_pair_score("Japonsko 1", "Japonsko 2")[0] == 0

# ---------------------------------------------------------------------------
# 2. P2: Sportradar/Betradar kotvy + 3-stavové dt pravidlo
# ---------------------------------------------------------------------------

def test_p2_sportradar_anchor_bridge_and_three_state_dt() -> None:
    assert identity.audited_external_canonical(("FortunaSK", "prematch"), "sportradar") == "sportradar"
    assert identity.audited_external_canonical(("NikeSK", "prematch"), "nike-betradar") == "sportradar"
    assert identity.audited_external_canonical(("NikeSK", "prematch"), "nike-statistics") == "sportradar"
    assert identity.audited_external_canonical(("Synottip", "prematch"), "synottip-statistics") == "sportradar"
    assert identity.audited_external_canonical(("Stake", "prematch"), "unknown-ns") is None

    ev_snap = match_store.EvidenceSnapshot(0.0, True, {}, frozenset())
    # 1) dt <= 120s -> auto-verified pri anchor_bridge=True, ale nie pri legacy anchor_bridge=False
    e_f = _ev("FortunaSK", "soccer", "Premier League", "Arsenal FC", "Chelsea FC",
              offset_sec=7200, ext_refs={"sportradar": "74000001"})
    e_n = _ev("NikeSK", "soccer", "Anglicko 1", "Arsenal", "Chelsea",
              offset_sec=7260, ext_refs={"nike-betradar": "74000001"})
    e_s = _ev("Synottip", "soccer", "Premier League", "FC Arsenal", "FC Chelsea",
              offset_sec=7200, ext_refs={"synottip-statistics": "74000001"})

    def _verified(res):
        return [g for g in res.confirmed if g.identity_proof is not None]

    res_legacy = matcher.resolve_verified([[e_f], [e_n], [e_s]], evidence=ev_snap, anchor_bridge=False)
    assert len(_verified(res_legacy)) == 0

    res_w1 = matcher.resolve_verified([[e_f], [e_n], [e_s]], evidence=ev_snap, anchor_bridge=True)
    v_w1 = _verified(res_w1)
    assert len(v_w1) == 1
    assert len(v_w1[0].members) == 3
    assert v_w1[0].identity_proof.anchor_bridge is True
    # Zhodný BR identifikátor smie urýchliť iba auditovaný prúd, nie LIVE ani cudzí namespace.
    for origin, namespace, expected in (("prematch", "sportradar", True),
                                         ("live", "sportradar", False),
                                         ("prematch", "sourceId", False)):
        perix = _ev("MonacoBetSK", "soccer", "Premier League", "Arsenal", "Chelsea",
                    eid="513778659", origin=origin, ext_refs={namespace: "74000001"})
        groups = _verified(matcher.resolve_verified([[e_f], [perix]], evidence=ev_snap, anchor_bridge=True))
        snapshot = overlap_export.OverlapProducer().build_and_publish(verified_events=groups)
        hints = overlap_contract.parse_overlap_snapshot(snapshot).books.get("MonacoBetSK", {})
        assert ("513778659" in hints) == expected
        if expected:
            assert hints["513778659"].priority_multiplier() < 1
    for origin, namespace, expected in (("prematch", "stake-betradar", True),
                                         ("live", "stake-betradar", False),
                                         ("prematch", "stake-slug", False)):
        stake = _ev("Stake", "soccer", "Premier League", "Arsenal FC", "Chelsea FC",
                    eid="fixture-uuid", origin=origin, ext_refs={namespace: "74000001"})
        groups = _verified(matcher.resolve_verified([[e_f], [stake]], evidence=ev_snap, anchor_bridge=False))
        snapshot = overlap_export.OverlapProducer().build_and_publish(verified_events=groups)
        hints = overlap_contract.parse_overlap_snapshot(snapshot).books.get("Stake", {})
        assert ("fixture-uuid" in hints) == expected

    # 2) Prehodená orientácia sa správne odhalí a opraví aj pri odlišných názvoch
    e_n_swap = _ev("NikeSK", "soccer", "Anglicko 1", "FC Chelsea", "Arsenal",
                   offset_sec=7200, ext_refs={"nike-betradar": "74000002"})
    e_f_norm = _ev("FortunaSK", "soccer", "Premier League", "Arsenal FC", "Chelsea",
                   offset_sec=7200, ext_refs={"sportradar": "74000002"})
    res_swap = matcher.resolve_verified([[e_f_norm], [e_n_swap]], evidence=ev_snap, anchor_bridge=True)
    v_swap = _verified(res_swap)
    assert len(v_swap) == 1
    assert v_swap[0].identity_proof.anchor_bridge is True
    assert "swapped" in set(v_swap[0].orient.values())
    # 3) dt medzi 120s a 900s vyžaduje silnú koroboráciu mien
    e_n_mid = _ev("NikeSK", "soccer", "PL", "Arsenal", "Chelsea",
                  offset_sec=7600, ext_refs={"nike-betradar": "74000003"})
    e_f_mid = _ev("FortunaSK", "soccer", "PL", "Arsenal", "Chelsea",
                  offset_sec=7200, ext_refs={"sportradar": "74000003"})
    res_mid = matcher.resolve_verified([[e_f_mid], [e_n_mid]], evidence=ev_snap, anchor_bridge=True)
    assert len(_verified(res_mid)) == 1

    # 4) dt > 900s (preložený zápas) -> nie auto-verified, ale identity_anchor_rescheduled (nie trvalý ban)
    e_n_late = _ev("NikeSK", "soccer", "PL", "Arsenal", "Chelsea",
                   offset_sec=7200 + 3600, ext_refs={"nike-betradar": "74000004"})
    e_f_late = _ev("FortunaSK", "soccer", "PL", "Arsenal", "Chelsea",
                   offset_sec=7200, ext_refs={"sportradar": "74000004"})
    res_late = matcher.resolve_verified([[e_f_late], [e_n_late]], evidence=ev_snap, anchor_bridge=True)
    assert len(_verified(res_late)) == 0
    assert any("identity_anchor_rescheduled" in (d.get("reasons") or ()) for d in res_late.decisions)


def test_p2_anchor_bridge_rejects_differing_sports() -> None:
    """Rovnaká externá kotva pri rôznych športoch: odmietnuť, nie spadnúť (S5A C076)."""
    ev_snap = match_store.EvidenceSnapshot(0.0, True, {}, frozenset())
    soccer = _ev("FortunaSK", "soccer", "Premier League", "Arsenal FC", "Chelsea FC",
                 ext_refs={"sportradar": "74000009"})
    basketball = _ev("NikeSK", "basketball", "Liga", "Arsenal", "Chelsea",
                     ext_refs={"nike-betradar": "74000009"})
    res = matcher.resolve_verified([[soccer], [basketball]], evidence=ev_snap, anchor_bridge=True)
    assert all(len(g.members) == 1 for g in res.confirmed), res.confirmed
    assert not any(g.identity_proof is not None and len(g.members) > 1 for g in res.confirmed)


# ---------------------------------------------------------------------------
# 3. P4 + P7: Persistent SQLite register v29, automatické učenie, karanténa, bootstrap
# ---------------------------------------------------------------------------

def test_p4_p7_registry_learning_quarantine_and_bootstrap() -> None:
    with tempfile.TemporaryDirectory() as td:
        db = Path(td) / "registry.sqlite3"
        match_store.MatchStore(db).close()
        with sqlite3.connect(db) as c:
            ver = int(c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0])
            assert ver == len(match_store._SCHEMA) >= 29

        # A) Automatické učenie s externou kotvou (>=2 zápasy, >=2 rôzni súperi, nezávislé feedy)
        now = 1_765_000_000.0
        f1 = _ev("FortunaSK", "soccer", "La Liga", "Atl. Madrid", "Sevilla", eid="FortunaSK:1001", offset_sec=3600, ext_refs={"sportradar": "75001001"})
        n1 = _ev("NikeSK", "soccer", "La Liga", "Atletico Madrid", "Sevilla FC", eid="NikeSK:1001", offset_sec=3600, ext_refs={"nike-betradar": "75001001"})
        f2 = _ev("FortunaSK", "soccer", "La Liga", "Atl. Madrid", "Valencia", eid="FortunaSK:1002", offset_sec=90000, ext_refs={"sportradar": "75001002"})
        n2 = _ev("NikeSK", "soccer", "La Liga", "Atletico Madrid", "Valencia CF", eid="NikeSK:1002", offset_sec=90000, ext_refs={"nike-betradar": "75001002"})
        obs1 = match_store.observe_cross_book_events(db, [[f1, f2], [n1, n2]], now=now + 95000)
        assert obs1["promoted"] >= 1, f"Očakávané automatické povýšenie: {obs1}"

        # B) Zdieľaná upstream rodina (Tipos + Synottip) NIE JE nezávislá koroborácia!
        t1 = _ev("Tipos", "soccer", "Nike Liga", "Slovan BA", "Trnava", eid="Tipos:2001", offset_sec=3600, ext_refs={"sportradar": "75002001"})
        s1 = _ev("Synottip", "soccer", "Nike Liga", "Slovan Bratislava", "Spartak Trnava", eid="Synottip:2001", offset_sec=3600, ext_refs={"synottip-statistics": "75002001"})
        t2 = _ev("Tipos", "soccer", "Nike Liga", "Slovan BA", "Zilina", eid="Tipos:2002", offset_sec=90000, ext_refs={"sportradar": "75002002"})
        s2 = _ev("Synottip", "soccer", "Nike Liga", "Slovan Bratislava", "MSK Zilina", eid="Synottip:2002", offset_sec=90000, ext_refs={"synottip-statistics": "75002002"})
        obs_sister = match_store.observe_cross_book_events(db, [[t1, t2], [s1, s2]], now=now + 95000)
        assert obs_sister["promoted"] == 0, f"Zdieľaný upstream feed nesmie povýšiť mapovanie: {obs_sister}"

        # C) Karanténa s kaskádovou revokáciou a okamžitým zneplatnením verified_binding
        verified_rows = match_store.list_mapping_states(db, state="VERIFIED")
        assert verified_rows, "Po povýšení musia existovať VERIFIED mapovania"
        target = verified_rows[0]
        qres = match_store.quarantine_mapping(
            db, target["kind"], target["bookmaker"], target["source"], target["sport"], target["native"],
            reason="detected_name_conflict", author="test", cascade=True, now=now + 100000,
        )
        assert len(qres["quarantined"]) >= 1
        snap_after_q = match_store.evidence_snapshot(db, now=now + 100001)
        rec_q = snap_after_q.lookup(target["kind"], target["bookmaker"], target["source"], target["sport"], target["native"])
        assert rec_q is None or not rec_q.active

        # Obnova z karantény opäť obnoví verified_binding
        rres = match_store.recover_mapping(
            db, target["kind"], target["bookmaker"], target["source"], target["sport"], target["native"],
            target["canonical"], author="operator", provenance="manual_review", reason="verified_manually",
            now=now + 100010,
        )
        assert rres["state"] == "VERIFIED"
        snap_after_r = match_store.evidence_snapshot(db, now=now + 100011)
        rec_r = snap_after_r.lookup(target["kind"], target["bookmaker"], target["source"], target["sport"], target["native"])
        assert rec_r is not None and rec_r.active and rec_r.canonical == target["canonical"]

        # D) Bootstrap aliasov kamaráta: detekcia reťazcov + cross-sport bleed, žiadny slepý globálny import
        aliases = {
            "a_team": "b_team",
            "b_team": "c_team",                      # reťazec!
            "novyj urengoj": "fakel",                # cross-sport bleed!
            "ath. bilbao": "athletic club bilbao",   # nové, koroborované kotvou v snímkach
        }
        fb1 = _ev("FortunaSK", "soccer", "La Liga", "Ath. Bilbao", "Getafe", eid="FortunaSK:b1", offset_sec=3600, ext_refs={"sportradar": "75003001"})
        nb1 = _ev("NikeSK", "soccer", "La Liga", "Athletic Club Bilbao", "Getafe CF", eid="NikeSK:b1", offset_sec=3600, ext_refs={"nike-betradar": "75003001"})
        fb2 = _ev("FortunaSK", "soccer", "La Liga", "Ath. Bilbao", "Osasuna", eid="FortunaSK:b2", offset_sec=90000, ext_refs={"sportradar": "75003002"})
        nb2 = _ev("NikeSK", "soccer", "La Liga", "Athletic Club Bilbao", "CA Osasuna", eid="NikeSK:b2", offset_sec=90000, ext_refs={"nike-betradar": "75003002"})
        vb1 = _ev("FortunaSK", "volleyball", "Superliga", "Novyj Urengoj", "Zenit", eid="FortunaSK:vb1", offset_sec=3600)
        sc1 = _ev("NikeSK", "soccer", "RPL", "Novyj Urengoj", "Rostov", eid="NikeSK:sc1", offset_sec=3600)
        boot = match_store.bootstrap_friend_aliases(
            db, aliases, snapshots=[[fb1, fb2, vb1], [nb1, nb2, sc1]], now=now + 100020
        )
        assert boot["chains_flagged"] >= 1, boot
        assert boot["cross_sport_flagged"] >= 1, boot
        assert boot["verified"] >= 1, boot
        assert boot["proposals"] >= 2, boot
        # E) Overené párovanie BEZ externých ID (stolný tenis cez overených účastníkov + súťaž)
        match_store.recover_mapping(db, "participant", "FortunaSK", "prematch", "table-tennis", identity.exact_name("Novak, Jan"), "p:jan_novak", author="t", provenance="manual")
        match_store.recover_mapping(db, "participant", "NikeSK", "prematch", "table-tennis", identity.exact_name("Jan Novak"), "p:jan_novak", author="t", provenance="manual")
        match_store.recover_mapping(db, "participant", "FortunaSK", "prematch", "table-tennis", identity.exact_name("Kovac, Petr"), "p:petr_kovac", author="t", provenance="manual")
        match_store.recover_mapping(db, "participant", "NikeSK", "prematch", "table-tennis", identity.exact_name("Petr Kovac"), "p:petr_kovac", author="t", provenance="manual")
        match_store.recover_mapping(db, "competition", "FortunaSK", "prematch", "table-tennis", "name:" + identity.exact_name("TT Cup"), "c:tt_cup", author="t", provenance="manual")
        match_store.recover_mapping(db, "competition", "NikeSK", "prematch", "table-tennis", "name:" + identity.exact_name("TT Cup"), "c:tt_cup", author="t", provenance="manual")
        tt_snap = match_store.evidence_snapshot(db, now=now + 100030)
        tt1 = _ev("FortunaSK", "table-tennis", "TT Cup", "Novak, Jan", "Kovac, Petr", eid="FortunaSK:tt1", offset_sec=3600)
        tt2 = _ev("NikeSK", "table-tennis", "TT Cup", "Jan Novak", "Petr Kovac", eid="NikeSK:tt1", offset_sec=3600)
        res_tt = matcher.resolve_verified([[tt1], [tt2]], evidence=tt_snap, anchor_bridge=True)
        v_tt = [g for g in res_tt.confirmed if g.identity_proof is not None]
        assert len(v_tt) == 1
        assert v_tt[0].identity_proof.anchor_bridge is False
# ---------------------------------------------------------------------------
# 4. P3 + C9: Cenové anomálie (20pp bez ROI capu) & Sister-feed (Tipos/Synottip)
# ---------------------------------------------------------------------------

def test_p3_c9_price_anomalies_and_sister_feeds() -> None:
    now = 1_765_000_000.0
    # 1) Favorit obrátený o >= 20pp no-vig: Fortuna 1.35 / 3.20 (home ~70.3%), Nike 2.90 / 1.40 (home ~32.6%) -> gap ~37.7pp
    ev_rev = _ev(
        "FortunaSK", "tennis", "ATP", "Alpha", "Beta", now=now,
        markets={
            "h2h": {
                "home": [
                    Quote("FortunaSK", 1.35, updated=now, ref="f1", trace="FortunaSK:f1:m1:s1", continuity="c1"),
                    Quote("NikeSK", 2.90, updated=now, ref="n1", trace="NikeSK:n1:m1:s1", continuity="c1"),
                ],
                "away": [
                    Quote("FortunaSK", 3.20, updated=now, ref="f1", trace="FortunaSK:f1:m1:s2", continuity="c1"),
                    Quote("NikeSK", 1.40, updated=now, ref="n1", trace="NikeSK:n1:m1:s2", continuity="c1"),
                ],
            }
        },
    )
    sb_rev = Surebet(
        event=ev_rev, market="h2h",
        legs=[
            Leg("home", "NikeSK", 2.90, 50.0, updated=now, quote=ev_rev.markets["h2h"]["home"][1]),
            Leg("away", "FortunaSK", 3.20, 50.0, updated=now, quote=ev_rev.markets["h2h"]["away"][0]),
        ],
        profit_pct=52.0, total_stake=100.0,
        identity_verified=True, settlement="verified", klass="confirmed",
    )
    report = consistency.evaluate_price_anomalies(sb_rev, now=now)
    assert report.requires_recheck
    assert any("favourite_disagreement" in r for r in report.reasons), report.reasons
    assert report.max_prob_diff_pp >= 20.0
    # 2) Bez pevného ROI capu: ak po re-checku prejde čerstvým potvrdením, publication.validate ho povolí!
    pol = freshness.PrematchFreshnessPolicy(mode="unified_300s")
    ev_a = _ev(
        "FortunaSK", "soccer", "Liga", "Domaci", "Hostia", eid="FortunaSK:rv1", now=now,
        ext_refs={"sportradar": "75009999"},
        markets={"h2h": {
            "home": [Quote("FortunaSK", 1.35, updated=now, ref="rv1", trace="prematch|m1|s1", continuity="c1", expires=now + 600)],
            "away": [Quote("FortunaSK", 3.20, updated=now, ref="rv1", trace="prematch|m1|s2", continuity="c1", expires=now + 600)],
        }},
    )
    ev_b = _ev(
        "NikeSK", "soccer", "Liga", "Domaci", "Hostia", eid="NikeSK:rv1", now=now,
        ext_refs={"nike-betradar": "75009999"},
        markets={"h2h": {
            "home": [Quote("NikeSK", 2.90, updated=now, ref="rv1", trace="prematch|m2|s1", continuity="c2", expires=now + 600)],
            "away": [Quote("NikeSK", 1.40, updated=now, ref="rv1", trace="prematch|m2|s2", continuity="c2", expires=now + 600)],
        }},
    )
    empty_ev = match_store.EvidenceSnapshot(now, True, (), frozenset())
    res_rv = matcher.resolve_verified([[ev_a], [ev_b]], evidence=empty_ev, anchor_bridge=True)
    merged_rv = next(g for g in res_rv.confirmed if g.identity_proof is not None)
    sb_rv_ver = Surebet(
        event=merged_rv, market="h2h",
        legs=[
            Leg("home", "NikeSK", 2.90, 50.0, updated=now, quote=ev_b.markets["h2h"]["home"][0]),
            Leg("away", "FortunaSK", 3.20, 50.0, updated=now, quote=ev_a.markets["h2h"]["away"][0]),
        ],
        profit_pct=52.0, total_stake=100.0,
        identity_verified=True, settlement="verified", klass="confirmed",
    )
    why_before = publication.validate(sb_rv_ver, empty_ev, now, policy=pol, anomaly_report=report)
    assert why_before == "pending_recheck", f"Očakávané pending_recheck, bolo: {why_before}"
    # Čerstvé potvrdenie po čase req_at (now - 1s)
    why_after = publication.validate(
        sb_rv_ver, empty_ev, now + 2.0, policy=pol, anomaly_report=report, freshly_confirmed_after=now - 1.0,
    )
    assert why_after is None, f"Vysoké ROI po čerstvom potvrdení sa nesmie zablokovať ROI capom: {why_after}"

    # 3) Sister-feed C9: novší Tipos s nižším kurzom vyvolá require_revalidation pre Synottip
    assert sister_feeds.upstream_feed_family("Tipos") == "etipos_synottip"
    assert sister_feeds.upstream_feed_family("Synottip") == "etipos_synottip"
    assert sister_feeds.upstream_feed_family("FortunaSK") == "fortuna"

    ev_sis = _ev(
        "Synottip", "soccer", "Liga", "A", "B", now=now,
        markets={
            "h2h": {
                "home": [
                    Quote("Synottip", 2.40, updated=now - 40.0, ref="sy1", trace="Synottip:sy1:m1:s1", continuity="c1"),
                    Quote("Tipos", 2.10, updated=now - 5.0, ref="ti1", trace="Tipos:ti1:m1:s1", continuity="c1"),
                ],
                "away": [
                    Quote("FortunaSK", 2.00, updated=now - 5.0, ref="fo1", trace="FortunaSK:fo1:m1:s2", continuity="c1"),
                ],
            }
        },
    )
    sb_sis = Surebet(
        event=ev_sis, market="h2h",
        legs=[
            Leg("home", "Synottip", 2.40, 50.0, updated=now - 40.0, quote=ev_sis.markets["h2h"]["home"][0]),
            Leg("away", "FortunaSK", 2.00, 50.0, updated=now - 5.0, quote=ev_sis.markets["h2h"]["away"][0]),
        ],
        profit_pct=9.0, total_stake=100.0,
        identity_verified=True, settlement="verified", klass="confirmed",
    )
    sis_res = sister_feeds.check_sister_staleness(sb_sis.event, sb_sis.legs, sb_sis.market, now=now)
    assert any(r.triggered and r.action == "require_revalidation" for r in sis_res)

    # Chýbajúca / zastavená / staršia sestra (Tipos offline) NESMIE blokovať zdravý Synottip!
    ev_no_sis = _ev(
        "Synottip", "soccer", "Liga", "A", "B", now=now,
        markets={
            "h2h": {
                "home": [Quote("Synottip", 2.40, updated=now - 5.0, ref="sy1", trace="Synottip:sy1:m1:s1", continuity="c1")],
                "away": [Quote("FortunaSK", 2.00, updated=now - 5.0, ref="fo1", trace="FortunaSK:fo1:m1:s2", continuity="c1")],
            }
        },
    )
    sb_no_sis = replace(sb_sis, event=ev_no_sis, legs=[
        Leg("home", "Synottip", 2.40, 50.0, updated=now - 5.0, quote=ev_no_sis.markets["h2h"]["home"][0]),
        Leg("away", "FortunaSK", 2.00, 50.0, updated=now - 5.0, quote=ev_no_sis.markets["h2h"]["away"][0]),
    ])
    no_sis_res = sister_feeds.check_sister_staleness(sb_no_sis.event, sb_no_sis.legs, sb_no_sis.market, now=now)
    assert not any(r.triggered for r in no_sis_res), no_sis_res

    # 4) Self-ladder break & cross-line shift
    ev_lad = _ev(
        "FortunaSK", "soccer", "Liga", "A", "B", now=now,
        markets={
            "totals_1.5": {"over": [Quote("FortunaSK", 1.30, updated=now)], "under": [Quote("FortunaSK", 3.40, updated=now)]},
            "totals_2.5": {"over": [Quote("FortunaSK", 2.40, updated=now)], "under": [Quote("FortunaSK", 1.55, updated=now)]},
            "totals_3.5": {"over": [Quote("FortunaSK", 1.70, updated=now)], "under": [Quote("FortunaSK", 2.15, updated=now)]},
        },
    )
    breaks = consistency.self_ladder_breaks(ev_lad, "totals_2.5")
    assert breaks, "Nemonotónny rebrík over 3.5 lacnejší ako over 2.5 musí byť zachytený"


# ---------------------------------------------------------------------------
# 5. C2 + C4: Revalidácia kandidátov (fresh-enough shortcut, anomaly force_fresh, dedup, stale/mismatch)
# ---------------------------------------------------------------------------

class _FakeRunner:
    def __init__(self, book: str, handler):
        self.book = book
        self.handler = handler
        self.calls: list[refresh_contract.RefreshRequest] = []

    def refresh(self, req: refresh_contract.RefreshRequest) -> refresh_contract.RefreshResult:
        self.calls.append(req)
        return self.handler(req)


def test_c2_c4_revalidation_orchestration() -> None:
    now = 1_765_000_000.0
    pol = freshness.PrematchFreshnessPolicy(mode="unified_300s")
    empty_ev = match_store.EvidenceSnapshot(now, True, (), frozenset())

    def _make_sb(age_a: float, age_b: float, price_a: float = 2.15, price_b: float = 2.15,
                 home_b_price: float = 1.75, away_a_price: float = 1.75, profit_pct: float = 7.5):
        qa = Quote("FortunaSK", price_a, updated=now - age_a, ref="f1", trace="prematch|m1|s1", continuity="c1", expires=now + 600)
        qb = Quote("NikeSK", price_b, updated=now - age_b, ref="n1", trace="prematch|m2|s2", continuity="c2", expires=now + 600)
        ea = _ev(
            "FortunaSK", "soccer", "PL", "Alpha", "Beta", eid="FortunaSK:f1", now=now,
            ext_refs={"sportradar": "75100001"},
            markets={"h2h": {
                "home": [qa],
                "away": [Quote("FortunaSK", away_a_price, updated=now - age_a, ref="f1", trace="prematch|m1|s2", continuity="c1", expires=now + 600)],
            }},
        )
        eb = _ev(
            "NikeSK", "soccer", "PL", "Alpha", "Beta", eid="NikeSK:n1", now=now,
            ext_refs={"nike-betradar": "75100001"},
            markets={"h2h": {
                "home": [Quote("NikeSK", home_b_price, updated=now - age_b, ref="n1", trace="prematch|m2|s1", continuity="c2", expires=now + 600)],
                "away": [qb],
            }},
        )
        res = matcher.resolve_verified([[ea], [eb]], evidence=empty_ev, anchor_bridge=True)
        merged = next(g for g in res.confirmed if g.identity_proof is not None)
        return Surebet(
            event=merged, market="h2h",
            legs=[Leg("home", "FortunaSK", price_a, 50.0, updated=now - age_a, quote=qa),
                  Leg("away", "NikeSK", price_b, 50.0, updated=now - age_b, quote=qb)],
            profit_pct=profit_pct, total_stake=100.0,
            identity_verified=True, settlement="verified", klass="confirmed",
        )

    def _mk_res(r, status="refreshed", confirmed_at=None, matched_m=True, matched_s=True):
        ts = (now + 0.1) if confirmed_at is None else confirmed_at
        return refresh_contract.RefreshResult(
            request_id=r.request_id, candidate_id=r.candidate_id,
            bookmaker=r.bookmaker, fixture_id=r.fixture_id, status=status,
            fixture_confirmed_at=ts,
            markets={mid: {"confirmed_at": ts} for mid in r.market_ids},
            matched_requested_markets=matched_m, matched_requested_selections=matched_s,
        )

    # A) Fresh-enough (<=15s) bez anomálie -> shortcut bez volania runner.refresh!
    rf = _FakeRunner("FortunaSK", lambda r: _mk_res(r))
    rn = _FakeRunner("NikeSK", lambda r: _mk_res(r))
    sb_fresh = _make_sb(5.0, 6.0)
    ver_fast, diag_fast = main_mod.reverify_candidates(
        [sb_fresh], evidence=empty_ev, runners={"FortunaSK": rf, "NikeSK": rn},
        policy=pol, now_fn=lambda: now,
    )
    assert len(ver_fast) == 1, f"Fresh-enough mal prejsť: {diag_fast}"
    assert len(rf.calls) == 0 and len(rn.calls) == 0, "Čerstvý kandidát bez anomálie nesmie spustiť zbytočný refresh"

    # B) Anomália (>=20pp) VYNÚTI force_fresh aj keď vek je 5s (<15s) + po čerstvom potvrdení a recompute prejde!
    sb_anom = _make_sb(5.0, 5.0, price_a=2.90, price_b=3.20, home_b_price=1.35, away_a_price=1.40, profit_pct=52.0)
    sb_anom_fresh = _make_sb(-0.1, -0.1, price_a=2.90, price_b=3.20, home_b_price=1.35, away_a_price=1.40, profit_pct=52.0)
    ver_anom, diag_anom = main_mod.reverify_candidates(
        [sb_anom], evidence=empty_ev, runners={"FortunaSK": rf, "NikeSK": rn},
        policy=pol, now_fn=lambda: now + 0.2, recompute=lambda: [sb_anom_fresh],
    )
    assert len(rf.calls) == 1 and rf.calls[0].force_fresh is True
    assert len(rn.calls) == 1 and rn.calls[0].force_fresh is True
    assert len(ver_anom) == 1, f"Po čerstvom re-checku mal prejsť: {diag_anom}"

    # C) Stale odpoveď (confirmed_at starší než predchádzajúce pozorovanie pri force_fresh) zablokuje publikáciu!
    rf_stale = _FakeRunner("FortunaSK", lambda r: _mk_res(r, confirmed_at=now - 50.0))
    ver_stale, diag_stale = main_mod.reverify_candidates(
        [sb_anom], evidence=empty_ev, runners={"FortunaSK": rf_stale, "NikeSK": rn},
        policy=pol, now_fn=lambda: now, recompute=lambda: [sb_anom_fresh],
    )
    assert len(ver_stale) == 0
    assert any("refresh_stale_reply" in str(v) for v in diag_stale.values()), f"Diag: {diag_stale}"

    # D) Mismatched selection ID alebo clock skew -> blokované s dôvodovým kódom
    rf_bad_sel = _FakeRunner("FortunaSK", lambda r: _mk_res(r, matched_s=False))
    sb_old = _make_sb(45.0, 45.0)
    ver_mis, diag_mis = main_mod.reverify_candidates(
        [sb_old], evidence=empty_ev, runners={"FortunaSK": rf_bad_sel, "NikeSK": rn},
        policy=pol, now_fn=lambda: now,
    )
    assert len(ver_mis) == 0
    assert any("refresh_selection_mismatch" in str(v) for v in diag_mis.values()), f"Diag: {diag_mis}"

    rf_skew = _FakeRunner("FortunaSK", lambda r: _mk_res(r, confirmed_at=now + 60.0))
    ver_skew, diag_skew = main_mod.reverify_candidates(
        [sb_old], evidence=empty_ev, runners={"FortunaSK": rf_skew, "NikeSK": rn},
        policy=pol, now_fn=lambda: now,
    )
    assert len(ver_skew) == 0
    assert any("refresh_clock_skew" in str(v) for v in diag_skew.values()), f"Diag: {diag_skew}"

    # E) Deduplikácia pri dvoch simultánnych kandidátoch na ten istý zápas
    rf.calls.clear()
    rn.calls.clear()
    sb_old_fresh = _make_sb(0.0, 0.0)
    ver_dedup, diag_dedup = main_mod.reverify_candidates(
        [sb_old, sb_old], evidence=empty_ev, runners={"FortunaSK": rf, "NikeSK": rn},
        policy=pol, now_fn=lambda: now + 0.2, recompute=lambda: [sb_old_fresh],
    )
    assert len(rf.calls) == 1 and len(rn.calls) == 1, f"Očakávaná deduplikácia na 1 request/book, bolo {len(rf.calls)}, {len(rn.calls)}"
    assert len(ver_dedup) == 2, f"Diag: {diag_dedup}"


# ---------------------------------------------------------------------------
# 6. C3: Autoritatívny overlap producent (`surebet-overlap/1`) + revokácia
# ---------------------------------------------------------------------------

def _c3_part(book, prices, *, compact=True):
    now = 1_765_000_000.0
    token = (book, 1, 1)
    meta = (book, "", book, "prematch", token) if compact else None
    data = {
        key: tuple((role, price, 0, key, role) if compact else (role, book, price, "", 0, book, "", token)
                   for role, price in offers)
        for key, offers in prices.items()
    }
    return SnapshotMarkets.native(data, None, 1, (now + 60,), (now,), meta=meta)


def test_c3_market_families_follow_quote_books() -> None:
    from .markets import parse

    def part(book, key, price, *, compact=True):
        return _c3_part(book, {key: (("over", price),), "h2h": ()}, compact=compact)

    # Starý riadok nesie vlastnú knihu aj v časti s metadátami pre iné trhy.
    mixed = SnapshotMarkets.native({
        "totals_2.5": (("over", 2., 0, "m", "s"),),
        "totals_3.5": (("over", "NikeSK", 2., "", 0, "n", "", None),),
    }, None, 1, (None,), (1_765_000_000.,), meta=("FortunaSK", "", "f", "prematch", None))

    # Obe stávkovky zdieľajú dve línie aj viac výsledkov, stále ide o jednu rodinu.
    totals = {"totals_2.5": (("over", 2.), ("under", 2.)), "totals_3.5": (("over", 2.),)}
    # Každý vstup má vlastnú snímku. Verejný pohľad smie vytvoriť Quote až po výpočte C3.
    cases = [
        ("single", _c3_part("FortunaSK", {"h2h": (("home", 1.8), ("away", 2.2))}), 0),
        ("mixed single", mixed, 1),
        ("equal", _c3_part("FortunaSK", totals).join(_c3_part("NikeSK", totals), False), 1),
        ("siblings", part("TipsportSK", "totals_2.5", 1.8).join(part("Chance", "totals_3.5", 2.2), False), 0),
        ("mixed", part("Chance", "totals_2.5", 1.8, compact=False).join(
            part("TipsportSK", "totals_3.5", 1.9), False), 0),
        ("legacy", part("FortunaSK", "totals_2.5", 2., compact=False).join(
            part("NikeSK", "totals_3.5", 2., compact=False), False), 1),
        ("nested swapped", part("FortunaSK", "home_totals_2.5", 2.).join(
            part("NikeSK", "away_totals_2.5", 2.).join(part("NikeSK", "totals_3.5", 1.8, compact=False), True),
            True), 1),
    ]
    for label, markets, expected in cases:
        ev = _ev("FortunaSK", "soccer", "PL", "Arsenal", "Chelsea", markets=markets)
        count = overlap_export._compatible_market_families(ev)
        assert markets._view is None and markets._mcache is None, label
        assert all(src._view is None and src._mcache is None for src, _ in markets._flat_parts()), label
        public = markets.mutable()
        families = {}
        for key, outcomes in public.items():
            for quotes in outcomes.values():
                for quote in quotes:
                    families.setdefault(parse(key).family, set()).add(arbitrage.book_family(quote.bookmaker))
        oracle = sum(len(books) >= 2 for books in families.values())
        assert count == oracle == expected, (label, count, oracle, expected)
        assert overlap_export._compatible_market_families(replace(ev, markets=public)) == oracle, label


def test_c3_compact_family_threshold_reaches_consumer() -> None:
    now = 1_765_000_000.0
    common = {"h2h": "home", "dc": "1X", "btts": "yes", "dnb": "home", "totals_2.5": "over"}
    prices = {k: ((role, 2.),) for k, role in common.items()}
    a = _ev("FortunaSK", "soccer", "PL", "Arsenal", "Chelsea", eid="f", ext_refs={"sportradar": "74111111"})
    b = _ev("NikeSK", "soccer", "PL", "Arsenal", "Chelsea", eid="n", ext_refs={"nike-betradar": "74111111"})
    evidence = match_store.EvidenceSnapshot(0.0, True, {}, frozenset())
    producer = overlap_export.OverlapProducer(clock=lambda: now)
    consumer = overlap_contract.OverlapConsumer(clock=lambda: now)
    for count, multiplier in ((5, 0.595), (4, 0.70)):
        a.markets = _c3_part("FortunaSK", prices)
        b.markets = _c3_part("NikeSK", dict(list(prices.items())[:count]))
        event, = matcher.resolve_verified([[a], [b]], evidence=evidence, anchor_bridge=True).confirmed
        assert isinstance(event.markets, SnapshotMarkets)
        payload = producer.build_and_publish(verified_events=[event])
        assert consumer.apply(payload)
        assert payload["stats"]["verified_entries"] == 2 and not payload["revoked_ids"]
        for book, fid in (("FortunaSK", "f"), ("NikeSK", "n")):
            entry = consumer.entry(book, fid)
            assert entry.bookmaker_count == 2 and entry.identity_provenance == "verified_anchor"
            assert entry.compatible_market_families == count, (entry, count)
            assert entry.priority_multiplier() == multiplier


def test_c3_overlap_producer_and_consumer_contract() -> None:
    now = 1_765_000_000.0
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "overlap.json"
        prod = overlap_export.OverlapProducer(output_path=out, clock=lambda: now)

        e_f = _ev("FortunaSK", "soccer", "PL", "Arsenal", "Chelsea", eid="f10", offset_sec=7200, ext_refs={"sportradar": "74111111"})
        e_n = _ev("NikeSK", "soccer", "PL", "Arsenal", "Chelsea", eid="n10", offset_sec=7200, ext_refs={"nike-betradar": "74111111"})
        resolved = matcher.resolve_verified([[e_f], [e_n]], evidence=match_store.EvidenceSnapshot(0.0, True, {}, frozenset()), anchor_bridge=True)
        verified_evs = [g for g in resolved.confirmed if g.identity_proof is not None]
        assert len(verified_evs) == 1
        payload = prod.build_and_publish(verified_events=verified_evs, now=now)
        assert payload["schema"] == overlap_contract.SCHEMA
        assert out.exists()
        # Wave 0 consumer musí snapshot úspešne naparsovať bez chýb!
        snap = overlap_contract.parse_overlap_snapshot(json.loads(out.read_text("utf-8")))
        assert snap.is_fresh(now)
        assert snap.books["FortunaSK"]["f10"].identity_provenance in overlap_contract.PROVENANCE_VERIFIED
        assert snap.books["NikeSK"]["n10"].identity_provenance in overlap_contract.PROVENANCE_VERIFIED
        assert snap.books["FortunaSK"]["f10"].priority_multiplier() < 1.0

        def part(book, line):
            row = ("over", book, 2.0, "", 0, book, "", (book, 1, 1))
            return SnapshotMarkets.native({line: (row,), "h2h": ()}, None, 1, (now + 60,), (now,))

        ev = verified_evs[0]
        siblings = part("TipsportSK", "totals_2.5").join(part("Chance", "totals_3.5"), False)
        ev.markets = siblings
        assert overlap_export._compatible_market_families(ev) == 0
        ev.markets = siblings.join(part("NikeSK", "totals_4.5"), False)
        assert overlap_export._compatible_market_families(ev) == 1
        assert ev.markets._view is None  # čítanie priorít nesmie zostrojiť kurzy celého zápasu
        ev.markets = ev.markets.mutable()
        assert overlap_export._compatible_market_families(ev) == 1

        # Revokácia zmiznutých zápasov
        payload2 = prod.build_and_publish(verified_events=[], now=now + 10.0)
        assert payload2["version"] == payload["version"] + 1
        assert set(payload2["revoked_ids"]) == {"FortunaSK:f10", "NikeSK:n10"}
        assert payload2["books"] == {}


# ---------------------------------------------------------------------------
# 7. C10: 3-kategóriová Review Queue + bezpečný XLSX round-trip + Inspector HTTP + Deep Links
# ---------------------------------------------------------------------------

def test_review_kickoff_views() -> None:
    import tempfile
    from pathlib import Path
    from . import review_queue, review_xlsx

    with tempfile.TemporaryDirectory() as td:
        q = review_queue.ReviewQueue(Path(td) / "review.db")
        now = 1735689600  # 2025-01-01 00:00 UTC
        future = "2025-01-01T01:01:00+01:00"
        for key, native in (
            ("past", {"members": [{"start": "2024-12-31T23:59:59Z"}]}),
            ("now", {"members": [{"start": future}, {"start": "2025-01-01T00:00:00Z"}]}),
            ("legacy", {"tipsport": {"start_epoch": now - 60}}),
            ("unknown", {"members": [{"start": future}, {}]}),
            ("future", {"members": [{"start": future}]}),
        ):
            q.submit(category="identity", entity_type="event_match", native_identifiers=native,
                     bookmaker="TipsportSK", source="prematch-cdp", dedup_key=key,
                     impact_score=1 if key == "future" else 10)
        q.submit(category="odds_anomaly", entity_type="price", bookmaker="Tipos", source="prematch",
                 dedup_key="price")
        stats = q.stats(as_of=now)
        assert (stats["pending"], stats["archived"], stats["undated"], stats["unresolved"]) == (2, 3, 1, 6)
        assert stats["by_category"]["identity"]["pending"] == 1
        rows = q.list_proposals(category="identity", status="pending", limit=1, as_of=now)
        assert [r["dedup_key"] for r in rows] == ["future"]
        old = q.list_proposals(status="archived", as_of=now)
        assert {r["dedup_key"] for r in old} == {"past", "now", "legacy"}
        assert all(r["status"] == "pending" and r["decision_revision"] == 1 for r in old)
        cells = review_xlsx.parse_proposals_xlsx(q.export_xlsx(category="identity", as_of=now))
        assert [r["proposal_id"] for r in cells] == [rows[0]["proposal_id"]]
        assert q.stats(as_of=now + 60)["archived"] == 5
        assert q.stats()["pending"] == 6 and not q.audit_log()


def test_c10_review_queue_xlsx_security_and_inspector_http() -> None:
    now = 1_765_000_000.0
    with tempfile.TemporaryDirectory() as td:
        reg_db = Path(td) / "registry.sqlite3"
        match_store.MatchStore(reg_db).close()
        rq_db = Path(td) / "review_queue.sqlite3"
        rq = review_queue.ReviewQueue(rq_db, registry_path=reg_db)

        # 1) Submit všetkých 3 kategórií + zoskupovanie (routine observation NEZVÝŠI decision_revision!)
        r1 = rq.submit(
            category="identity", entity_type="participant", bookmaker="FortunaSK", source="fortuna",
            sport="soccer", competition="La Liga",
            native_identifiers={"kind": "participant", "native": "Atl. Madrid"},
            raw_labels={"home": "Atl. Madrid"},
            suggested_canonical="p:atletico_madrid",
            reason='=HYPERLINK("http://evil","Atl. Madrid")', impact_score=5.0,
        )
        rev0 = r1["decision_revision"]
        r1_again = rq.submit(
            category="identity", entity_type="participant", bookmaker="FortunaSK", source="fortuna",
            sport="soccer", competition="La Liga",
            native_identifiers={"kind": "participant", "native": "Atl. Madrid"},
            raw_labels={"home": "Atl. Madrid"},
            suggested_canonical="p:atletico_madrid", reason="unmapped_alias", impact_score=5.0,
        )
        assert r1_again["proposal_id"] == r1["proposal_id"]
        assert r1_again["decision_revision"] == rev0, "Rutinné pozorovanie nesmie invalidovať exportovanú revíziu"

        r2 = rq.submit(
            category="market_classification", entity_type="market_type", bookmaker="NikeSK", source="nike",
            sport="soccer", competition="PL",
            native_identifiers={"type_id": "9991", "market_name": "Special Corners"},
            raw_labels={"market": "Special Corners"}, reason="unknown_market_type", impact_score=3.0,
        )
        r3 = rq.submit(
            category="odds_anomaly", entity_type="surebet_candidate", bookmaker="Synottip", source="synottip",
            sport="tennis", competition="ATP",
            native_identifiers={"fixture_id": "sy99", "market_id": "m1"},
            raw_labels={"gap_pp": "28.4"}, reason="favourite_disagreement_pp", impact_score=4.0,
        )
        assert r2["proposal_id"] != r3["proposal_id"]

        # 2) Export XLSX + overenie úniku formula injection + round-trip import
        xlsx_bytes = rq.export_xlsx(status="pending")
        with zipfile.ZipFile(io.BytesIO(xlsx_bytes), "r") as zf:
            names = set(zf.namelist())
            assert "xl/worksheets/sheet1.xml" in names and "xl/worksheets/sheet2.xml" in names
            sheet1 = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
            # Formula injection musí byť escapovaná apostrofom!
            assert "'=HYPERLINK" in sheet1 or "&#x27;=HYPERLINK" in sheet1 or "'=HYPERLINK" in sheet1.replace("&quot;", '"')

        # Naparsujeme export a vyplníme rozhodnutie iba pre prvý riadok (čiastočný import)
        parsed = review_xlsx.parse_proposals_xlsx(xlsx_bytes)
        assert len(parsed) == 3
        filled_rows = []
        for row in parsed:
            d = dict(row)
            if d["proposal_id"] == r1["proposal_id"]:
                d["decision"] = "approve"
                d["corrected_canonical"] = "p:atletico_madrid"
                d["research_evidence"] = "Overené podľa oficiálnej súpisky La Ligy"
            filled_rows.append(d)

        def _tamper(raw: bytes, mutate) -> bytes:
            buf = io.BytesIO()
            with zipfile.ZipFile(io.BytesIO(raw), "r") as zin, zipfile.ZipFile(buf, "w") as zout:
                for info in zin.infolist():
                    data = zin.read(info.filename)
                    out_data = mutate(info.filename, data)
                    if out_data is not None:
                        zout.writestr(info, out_data)
                extra = mutate("__ADD__", b"")
                if extra:
                    for k, v in extra.items():
                        zout.writestr(k, v)
            return buf.getvalue()

        # Editory môžu uložiť ciele hárkov ako absolútne cesty od koreňa XLSX.
        edited_xlsx = _tamper(
            review_xlsx.export_proposals_xlsx(filled_rows),
            lambda n, d: d.replace(b'Target="worksheets/', b'Target="/xl/worksheets/')
            if n == "xl/_rels/workbook.xml.rels" else d,
        )

        # Preview nesmie mutovať DB
        prev = rq.preview_import(edited_xlsx)
        assert [(ch["proposal_id"], ch["decision"]) for ch in prev["valid_changes"]] == [
            (r1["proposal_id"], "approve"),
        ]
        assert rq.list_proposals(status="pending") and len(rq.list_proposals(status="pending")) == 3

        # Apply vyžaduje confirm=True
        try:
            rq.apply_import(edited_xlsx, author="operator", confirm=False)
            raise AssertionError("apply_import bez confirm=True musí zlyhať")
        except ValueError:
            pass

        # Apply transakčne + propagácia do match_store + idempotentný replay
        applied = rq.apply_import(edited_xlsx, author="operator", confirm=True)
        assert applied["applied"] == 1
        assert applied["idempotent_replay"] is False
        snap = match_store.evidence_snapshot(reg_db, now=now + 10.0)
        rec_atl = snap.lookup("participant", "FortunaSK", "fortuna", "soccer", "Atl. Madrid")
        assert rec_atl is not None and rec_atl.canonical == "p:atletico_madrid"
        replay = rq.apply_import(edited_xlsx, author="operator", confirm=True)
        assert replay["idempotent_replay"] is True

        # 3) Bezpečnostné testy untrusted XLSX: makro, externý link, XXE, formula <f>, leading '='
        # Makro
        bad_macro = _tamper(edited_xlsx, lambda n, d: {"xl/vbaProject.bin": b"MACRO"} if n == "__ADD__" else d)
        # Externý link
        bad_ext = _tamper(edited_xlsx, lambda n, d: {"xl/externalLinks/externalLink1.xml": b"<x/>"} if n == "__ADD__" else d)
        # XXE DOCTYPE
        bad_xxe = _tamper(edited_xlsx, lambda n, d: (b'<!DOCTYPE foo [<!ENTITY x "1">]>' + d) if n == "xl/worksheets/sheet1.xml" else d)
        # Formula <f>
        bad_formula = _tamper(
            edited_xlsx,
            lambda n, d: d.replace(b"</row>", b'<c r="Z1"><f>1+1</f><v>2</v></c></row>', 1) if n == "xl/worksheets/sheet1.xml" else d,
        )
        for label, payload in [("macro", bad_macro), ("ext", bad_ext), ("xxe", bad_xxe), ("formula", bad_formula)]:
            try:
                review_xlsx.parse_proposals_xlsx(payload)
                raise AssertionError(f"Bezpečnostná kontrola prepustila {label}!")
            except review_xlsx.UnsafeSpreadsheetError:
                pass

        # 4) Inspector HTTP integrácia cez Wave 0 RouteRegistry + deep links
        hub = hub_mod.Hub({}, [])
        overlap_prod = overlap_export.OverlapProducer(output_path=Path(td) / "overlap.json", clock=lambda: now)
        search = arb_mod.ArbSearch(hub, clock=lambda: now, overlap_producer=overlap_prod)
        routes = server_mod.RouteRegistry()
        overlap_export.register_overlap_route(routes, overlap_prod)
        review_queue.register_review_routes(routes, rq, registry_path=reg_db)
        srv = server_mod.make_server(hub, search, "127.0.0.1", 0, routes=routes)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/review/ui.js") as resp:
                assert resp.status == 200 and b"renderReviewView" in resp.read()
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/review/queue") as resp:
                qdata = json.loads(resp.read().decode("utf-8"))
                assert qdata["stats"]["total"] == 3
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/review/export.xlsx") as resp:
                assert resp.status == 200 and resp.headers.get("Content-Type") == review_xlsx.XLSX_MIME
                assert resp.read()[:2] == b"PK"
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/overlap/v1") as resp:
                odata = json.loads(resp.read().decode("utf-8"))
                assert odata["schema"] == overlap_contract.SCHEMA
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/identity/learning") as resp:
                ldata = json.loads(resp.read().decode("utf-8"))
                assert ldata["available"] is True
        finally:
            srv.shutdown()
            srv.server_close()
        # 5) Deep-link kontrakt v arb.py: overené vs neoverené
        fx_ok = _fx("FortunaSK", "f1", "soccer", "PL", "Alpha", "Beta", now=now, url="https://www.ifortuna.sk/zapas/1")
        dl_v = deeplink.resolve_deep_link(fx_ok, "FortunaSK", verified=True)
        assert dl_v.event_url == "https://www.ifortuna.sk/zapas/1"
        assert dl_v.best_navigation_url == "https://www.ifortuna.sk/zapas/1"
        dl_u = deeplink.resolve_deep_link(fx_ok, "FortunaSK", verified=False)
        assert dl_u.betslip_url is None  # Level 3 vždy potlačený pre neoverené

        # Overenie Lane.view() potlačenia pre neakčné (diagnostické) riadky
        lane = search.lanes["A"]
        lane.opps["k1"] = {
            "key": "k1", "state": "active", "identity_verified": False,
            "identity_provisional": True, "settlement": "exact",
            "klass": "diagnostic", "profit": 4.2, "stake": 100.0,
            "legs": [{"bookmaker": "FortunaSK", "stake": 50.0, "link": "https://www.ifortuna.sk/zapas/1",
                      "deep_link": dl_v.as_dict()}],
        }
        views = lane.view(running=True)
        assert views[0]["stake"] is None
        assert views[0]["legs"][0]["link"] is None
        assert views[0]["legs"][0]["deep_link"]["best_navigation_url"] is None
        assert views[0]["legs"][0]["deep_link"]["event_url"] is None
        assert "unverified_or_not_actionable" in views[0]["legs"][0]["deep_link"]["limitations"]

def run() -> None:
    test_p1_p5_p6_normalization_and_fp_protections()
    test_p2_sportradar_anchor_bridge_and_three_state_dt()
    test_p2_anchor_bridge_rejects_differing_sports()
    test_p4_p7_registry_learning_quarantine_and_bootstrap()
    test_p3_c9_price_anomalies_and_sister_feeds()
    test_c2_c4_revalidation_orchestration()
    test_c3_market_families_follow_quote_books()
    test_c3_compact_family_threshold_reaches_consumer()
    test_c3_overlap_producer_and_consumer_contract()
    test_review_kickoff_views()
    test_c10_review_queue_xlsx_security_and_inspector_http()
    print("wave1_matching_tests: všetky testy prešli ✅")


if __name__ == "__main__":
    run()
