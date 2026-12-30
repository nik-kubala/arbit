"""Aktívna cesta `resolve_verified`: zákaz operátora prebíja anchor bridge a memo nesmie prehrať cudziu revíziu dôkazu.

Dve vlastnosti, ktoré baseline `verified_identity_tests` ani `wave1_matching_tests` nekombinujú:

- **Zákaz prebíja bridge.** Dvojica s auditovanou kotvou a dt ≤ `anchor_auto_dt` sa pri
  `anchor_bridge=True` bez zákazu zlúči (kontrola); s operátorským zákazom páru
  (`evidence.denied` aj explicitný override `different`) sa nesmie zlúčiť ani so silnými
  menami a dt 60 s. Zákaz je trvalý rozsudok „iný zápas“ (`distinct`), nie neistota.
- **Memo nereplayuje inú revíziu.** Teplé `MatchMemo` nesie v `opts_key` `evidence.revision`:
  nový snapshot, ktorý overenú väzbu pridá alebo jej stratí platnosť, musí prepočítať
  v oboch smeroch. Replay nad tou istou revíziou ostáva funkčný (kontrola).

Obe kontroly sú súčasťou testu: bez nich by zelený výsledok neznamenal, že tvrdenie žije.
"""
from __future__ import annotations

import gc
import tempfile
import weakref
from pathlib import Path

from . import matcher
from .incremental_match import MatchMemo, resolution_view
from .match_store import EvidenceSnapshot
from .verified_identity_tests import Binding, Native, Registry, STALE, _event, _groups, _participant_bindings

ANCHOR = "74000001"
BRIDGE_PAIR = ("FortunaSK:b1", "NikeSK:b1")
BRIDGE_KEY = "|".join(BRIDGE_PAIR)


def _bridge_natives() -> tuple[Native, ...]:
    """Dve stávkovky, tá istá auditovaná kotva, dt 60 s ≤ anchor_auto_dt; rôzne inštancie."""
    return (Native("FortunaSK", "b1", "Arsenal FC", "Chelsea FC", STALE, "I:ars",
                   league="League-L", refs=(("sportradar", ANCHOR),)),
            Native("NikeSK", "b1", "Arsenal", "Chelsea", STALE + 60, "I:ars",
                   league="League-L", refs=(("nike-betradar", ANCHOR),)))


def _sources(natives: tuple[Native, ...]) -> list[list]:
    return [[_event(n) for n in natives if n.book == book]
            for book in dict.fromkeys(n.book for n in natives)]


def deny_beats_anchor_bridge() -> dict:
    """Operátorský zákaz páru prebíja anchor bridge aj pri dt ≤ `anchor_auto_dt`."""
    sources = _sources(_bridge_natives())
    with tempfile.TemporaryDirectory(prefix="vi-deny-") as td:
        reg = Registry(Path(td))
        try:
            open_snap = reg.snapshot(now=STALE)
            assert open_snap.available and not open_snap.denied
            # Kontrola 1: bez zákazu sa pár zlúči práve cez bridge (nie cez spoločnú inštanciu).
            merged = matcher.resolve_verified(sources, evidence=open_snap, anchor_bridge=True)
            assert set(_groups(merged).values()) == {BRIDGE_PAIR}, _groups(merged)
            group, = (ev for ev in merged.confirmed if len(ev.members) > 1)
            assert group.identity_proof.anchor_bridge is True
            assert group.identity_proof.anchor_dt_sec == 60.0
            # Kontrola 2: bez bridge sa ten istý pár nezlúči ani bez zákazu.
            assert not _groups(matcher.resolve_verified(sources, evidence=open_snap))
            # Zákaz páru: register (`denied`) aj explicitný override musia prebiť bridge.
            reg.deny((BRIDGE_KEY,))
            denied = reg.snapshot(now=STALE)
            assert denied.denied == frozenset({BRIDGE_KEY})
            assert denied.revision != open_snap.revision
            for overrides in ({BRIDGE_KEY: "different"}, None):
                res = matcher.resolve_verified(sources, evidence=denied, overrides=overrides,
                                               anchor_bridge=True)
                assert not _groups(res), (overrides, _groups(res))
                assert [ev.members for ev in res.confirmed] == [[mid] for mid in BRIDGE_PAIR]
                assert all(ev.identity_proof is None for ev in res.confirmed)
                assert any(d["outcome"] == "distinct" for d in res.decisions), res.decisions
            return {"bridge_groups": len(_groups(merged)), "denied_groups": 0}
        finally:
            reg.close()


def memo_never_replays_other_evidence_revision() -> dict:
    """Teplé memo prepočíta každú zmenu revízie dôkazu; replay ostáva len pre tú istú revíziu."""
    natives = (Native("FortunaSK", "m1", "Alpha", "Beta", STALE, "I:ab", competition_id="F"),
               Native("NikeSK", "m1", "Alpha", "Beta", STALE, "I:ab", competition_id="N"))
    bindings = (Binding("competition", "FortunaSK", "prematch", "soccer", "F", "L"),
                Binding("competition", "NikeSK", "prematch", "soccer", "N", "L")) + _participant_bindings(natives)
    sources = _sources(natives)
    expected = {("FortunaSK:m1", "NikeSK:m1")}
    with tempfile.TemporaryDirectory(prefix="vi-memo-rev-") as td:
        reg = Registry(Path(td))
        try:
            bare = reg.snapshot(now=STALE)                       # žiadne väzby: nič sa nedá overiť
            reg.bind(bindings, valid_until=STALE + 60)           # väzby platia do +60 s
            bound = reg.snapshot(now=STALE)                      # platný snapshot
            expired = reg.snapshot(now=STALE + 120)              # tie isté riadky po expirácii
            assert not bare.records and bound.available and expired.available
            assert len(bound.records) == len(expired.records) == 6
            assert len({bare.revision, bound.revision, expired.revision}) == 3
            cold = {"bare": matcher.resolve_verified(sources, evidence=bare),
                    "bound": matcher.resolve_verified(sources, evidence=bound),
                    "expired": matcher.resolve_verified(sources, evidence=expired)}
            assert not _groups(cold["bare"])
            assert set(_groups(cold["bound"]).values()) == expected
            assert not _groups(cold["expired"])
            memo = MatchMemo()
            first = matcher.resolve_verified(sources, evidence=bare, memo=memo)
            bound_warm = matcher.resolve_verified(sources, evidence=bound, memo=memo)
            expired_warm = matcher.resolve_verified(sources, evidence=expired, memo=memo)
            bound_again = matcher.resolve_verified(sources, evidence=bound, memo=memo)
            # Nová revízia (väzba pribudla) nesmie replayovať plán bez väzieb.
            assert not _groups(first)
            assert set(_groups(bound_warm).values()) == expected, _groups(bound_warm)
            assert resolution_view(bound_warm) == resolution_view(cold["bound"])
            # Strata platnosti tej istej väzby nesmie replayovať staré overenie.
            assert not _groups(expired_warm), _groups(expired_warm)
            assert resolution_view(expired_warm) == resolution_view(cold["expired"])
            assert resolution_view(bound_again) == resolution_view(cold["bound"])
            # Kontrola 3: nad tou istou revíziou memo replayuje a výsledok je zhodný so studeným behom.
            hits = memo.hits
            replay = matcher.resolve_verified(sources, evidence=bound, memo=memo)
            assert memo.hits > hits, memo.hits
            assert resolution_view(replay) == resolution_view(cold["bound"])
            return {"revisions": 3, "bound_groups": len(_groups(bound_warm)),
                    "expired_groups": len(_groups(expired_warm)), "replay_hits": memo.hits - hits}
        finally:
            reg.close()


def memo_releases_retired_evidence() -> None:
    """Obmena dôkazov aj pri nezmenenom ID; návrat, duplicita a zákaz oproti plnému výpočtu."""
    snap = EvidenceSnapshot(STALE, True, (), frozenset())
    denied = EvidenceSnapshot(STALE, True, (), frozenset({BRIDGE_KEY}))
    for propose in (None, lambda **kw: None):  # Inspector aj Scanner bez prehrávania plánu
        memo = MatchMemo()

        def check(fid, anchor, *, registry=snap, duplicate=False):
            pair = (Native("FortunaSK", fid, "Alpha", "Beta", STALE, None, refs=(("sportradar", anchor),)),
                    Native("NikeSK", fid, "Beta", "Alpha", STALE, None, refs=(("nike-betradar", anchor),)))
            sources = _sources(pair)
            if duplicate:
                sources[0].append(_event(pair[0]))
            full = matcher.resolve_verified(sources, evidence=registry, propose=propose)
            for _ in range(2):
                result = matcher.resolve_verified(sources, evidence=registry, memo=memo, propose=propose)
                assert resolution_view(result) == resolution_view(full)
            if duplicate or registry.denied:
                assert not _groups(result)
                return
            group, = result.confirmed
            assert group.orient[pair[1].id] == "swapped" and matcher.verify_event_group(group, registry)
            return weakref.ref(group.identity_proof.signatures[pair[0].id].anchors)

        retired = check("b1", ANCHOR)
        # Oddeľ nezávislú 1024-položkovú LRU registra od dlhodobej pamäte matchera.
        snap.bindings("FortunaSK", "prematch", "soccer").derive.cache_clear()
        assert retired() is not None
        check("b1", "74000002")
        gc.collect()
        assert retired() is None, "memo drží nahradený dôkaz pri rovnakom ID"
        for i in range(12):
            check(f"n{i}", str(74000100 + i))
            assert len(memo._ev_sigs) == 2 and len(memo._verified) == 1
        check("b1", ANCHOR, duplicate=True)
        assert set(memo._ev_sigs) == {"NikeSK:b1"}
        check("b1", ANCHOR, registry=denied)
        check("b1", ANCHOR)
        matcher.resolve_verified([], evidence=snap, memo=memo, propose=propose)
        assert not memo._ev_sigs and not memo._verified


def run() -> None:
    bridge = deny_beats_anchor_bridge()
    memo = memo_never_replays_other_evidence_revision()
    memo_releases_retired_evidence()
    print(f"verified_identity_invalidation_tests: deny+anchor_bridge groups={bridge['denied_groups']} "
          f"memo_revisions={memo['revisions']} bound={memo['bound_groups']} "
          f"expired={memo['expired_groups']} replay_hits={memo['replay_hits']}")


if __name__ == "__main__":
    run()
