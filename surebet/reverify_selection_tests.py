"""Nezávislý dôkaz pre dva výbery z toho istého zápasu a trhu v reverify_candidates.

Runner potvrdí len prvý Fortuna výber (s1) a odmietne druhý (s2).
Druhý kandidát nesmie zdediť dôkaz prvého cez dedup ani cooldown kľúč.
Beží samostatne: python -m surebet.reverify_selection_tests
(v hlavnej sade je modul registrovaný cez surebet/tests.py)."""
from __future__ import annotations

from datetime import datetime, timezone

from . import main as main_mod, match_store, matcher
from .ingestion import freshness, refresh as refresh_contract
from .models import Event, Leg, Quote, Surebet

NOW = 1_765_000_000.0
START = datetime.fromtimestamp(NOW + 7200, tz=timezone.utc)


def _event(book: str) -> Event:
    fid = "f1" if book == "FortunaSK" else "n1"
    ref = f"{book}:{fid}"
    anchor = {"sportradar": "75100001"} if book == "FortunaSK" else {"nike-betradar": "75100001"}
    mid = "m1" if book == "FortunaSK" else "m2"
    updated = NOW - 45.0
    markets = {
        "h2h": {
            "home": [Quote(book, 2.15, updated=updated, ref=fid,
                           trace=f"prematch|{mid}|s1", continuity="c1", expires=NOW + 600)],
            "away": [Quote(book, 1.85, updated=updated, ref=fid,
                           trace=f"prematch|{mid}|s2", continuity="c1", expires=NOW + 600)],
        }
    }
    return Event(
        id=ref, sport="soccer", league="PL", home="Alpha", away="Beta",
        start=START, start_real=True, markets=markets,
        refs=anchor, members=[ref],
        identity_source=(book, "prematch"),
    )

def _sb(selection: str, *, age: float = 45.0) -> Surebet:
    ea, eb = _event("FortunaSK"), _event("NikeSK")
    evidence = match_store.EvidenceSnapshot(NOW, True, (), frozenset())
    merged = next(
        g for g in matcher.resolve_verified([[ea], [eb]], evidence=evidence, anchor_bridge=True).confirmed
        if g.identity_proof is not None
    )
    outcome = "home" if selection == "s1" else "away"
    other = "away" if outcome == "home" else "home"
    quotes = merged.markets["h2h"]
    fortuna_q = quotes[outcome][0]
    if age != 45.0:
        fortuna_q.updated = NOW - age
    leg = Leg(outcome, "FortunaSK", fortuna_q.price, 50.0,
              updated=NOW - age, quote=fortuna_q)
    nike_q = next(q for q in quotes[other] if q.bookmaker == "NikeSK")
    return Surebet(
        event=merged, market="h2h",
        legs=[leg, Leg(other, "NikeSK", nike_q.price, 50.0, updated=nike_q.updated, quote=nike_q)],
        profit_pct=7.5, total_stake=100.0,
        identity_verified=True, settlement="verified", klass="confirmed",
    )



class _Runner:
    """Fortuna: potvrdí iba s1. Nike: vždy potvrdí svoj vlastný výber."""

    def __init__(self, book: str):
        self.book = book
        self.calls: list[refresh_contract.RefreshRequest] = []

    def refresh(self, req: refresh_contract.RefreshRequest) -> refresh_contract.RefreshResult:
        self.calls.append(req)
        ok_s = self.book == "NikeSK" or tuple(req.selection_ids) == ("s1",)
        return refresh_contract.RefreshResult(
            request_id=req.request_id, candidate_id=req.candidate_id,
            bookmaker=req.bookmaker, fixture_id=req.fixture_id,
            status="refreshed", fixture_confirmed_at=NOW + 0.1,
            markets={mid: {"confirmed_at": NOW + 0.1} for mid in req.market_ids},
            matched_requested_markets=True, matched_requested_selections=ok_s,
            error=None if ok_s else "requested_selection_missing",
        )


def _two_distinct_selections_require_independent_outcomes() -> None:
    pol = freshness.PrematchFreshnessPolicy(mode="unified_300s")
    evidence = match_store.EvidenceSnapshot(NOW, True, (), frozenset())
    rf, rn = _Runner("FortunaSK"), _Runner("NikeSK")
    cooldown: dict = {}
    runners = {"FortunaSK": rf, "NikeSK": rn}

    sb_s1, sb_s2 = _sb("s1"), _sb("s2")
    # Recompute vracia ten istý objekt; čerstvotnosť nastaví až callback po refreshi.
    def _recompute_fresh():
        for leg in sb_s1.legs:
            leg.quote.updated = NOW + 0.1
            leg.updated = NOW + 0.1
        return [sb_s1]
    verified, diag = main_mod.reverify_candidates(
        [sb_s1, sb_s2], evidence=evidence, runners=runners, policy=pol,
        now_fn=lambda: NOW + 0.2, cooldown_state=cooldown,
        recompute=_recompute_fresh,
        max_candidates=10,
    )
    assert [req.selection_ids for req in rf.calls] == [("s1",), ("s2",)], (
        f"každý výber musí dostať vlastný refresh, bolo: {[r.selection_ids for r in rf.calls]}"
    )
    assert verified == [sb_s1], f"prešiel len kandidát so s1: {diag}"
    # cand_id je zdieľané; rozhodujúci je samostatný refresh pre s2 a jeho mismatch.
    assert any("refresh_selection_mismatch" in str(v) for v in diag.values()), diag
    s_keys = [k for k in cooldown if k[0] == "FortunaSK"]
    assert len(s_keys) == 2 and {k[3] for k in s_keys} == {("s1",), ("s2",)}, cooldown

    # Druhá fáza: cooldown pre s1 blokuje len s1; po odstránení cooldownu s2
    # dostane vlastný (mismatch) výsledok a stále neprejde.
    for k in [k for k in cooldown if k[0] == "FortunaSK" and k[3] == ("s2",)]:
        del cooldown[k]
    verified2, diag2 = main_mod.reverify_candidates(
        [_sb("s1"), _sb("s2")], evidence=evidence, runners=runners, policy=pol,
        now_fn=lambda: NOW + 0.3, cooldown_state=cooldown,
        recompute=_recompute_fresh,
        max_candidates=10,
    )
    assert verified2 == [], diag2
    assert len(rf.calls) == 3 and rf.calls[-1].selection_ids == ("s2",), [
        r.selection_ids for r in rf.calls
    ]
    assert any("refresh_cooldown" in str(v) or "refresh_selection_mismatch" in str(v) for v in diag2.values()), diag2
    print("reverify_selection_tests: nezávislé výbery s1/s2 OK")


def run() -> None:
    _two_distinct_selections_require_independent_outcomes()


if __name__ == "__main__":
    run()
