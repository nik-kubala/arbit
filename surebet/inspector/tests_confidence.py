"""Offline adversarial checks over the Inspector's native identity graph."""
from dataclasses import replace
from datetime import timedelta

from ..identity_evaluation import BASELINE_NOW, event_of
from ..match_store import EvidenceSnapshot
from ..matcher import resolve_verified
from .confidence import candidates, for_legs


def test_identity_graph():
    now = BASELINE_NOW
    empty = EvidenceSnapshot(now, True, (), frozenset())

    def event(book, fid, home, away, **kw):
        return event_of(dict(book=book, fixture=fid, home=home, away=away,
                             start=now + 3600, league="England National League North", **kw), now)

    def groups(events, evidence=empty, *, witnesses=()):
        sources = [[event] for event in events]
        resolved = resolve_verified(sources, evidence=evidence)
        return candidates(sources, evidence, resolved, {e.identity_source[0]: e.identity_source[0] for e in events},
                          now, witnesses=witnesses)

    telford = event("A", "t", "Telford", "South Shields")
    oxford = event("B", "o", "Oxford City", "Southport")
    correct = event("B", "t", "South Shields", "Telford")
    assert not groups([telford, oxford]).groups
    matched = groups([telford, correct]).groups
    ((members, pairs),) = matched
    assert members == (telford.id, correct.id) and pairs[0].orientation == "swapped"
    assert 80 <= pairs[0].score < 100
    assert groups([correct, telford]).groups == matched
    assert not groups([telford, correct, replace(correct, id="B:dup")]).groups
    assert not groups([telford, correct], EvidenceSnapshot(now, True, (), frozenset({"A:t|B:t"}))).groups
    assert not groups([telford, correct], EvidenceSnapshot(now, False, (), frozenset())).groups
    assert not groups([telford, replace(correct, identity_conflict=True)]).groups
    third = event("C", "t", "Telford FC", "South Shields")
    ((ids, all_pairs),) = groups([telford, correct, third]).groups
    changed = (*all_pairs[:-1], replace(all_pairs[-1], score=70))
    assert for_legs(changed, set(ids))[0] == 70
    assert for_legs(changed, {telford.id, correct.id})[0] == pairs[0].score

    left = event("A", "s", "Stoke City Athletic Eagles", "Stoke City Athletic Bruins")
    right = event("B", "s", left.home, left.away)
    ambiguous = event("B", "s2", "Stoke City Athletic", "Stoke City Athletic FC")
    assert groups([left, right]).groups
    assert not groups([left, right], witnesses=(ambiguous,)).groups

    left, right = (replace(e, live=True, score="0:0") for e in (left, right))
    missing = replace(right, id="B:s3", score="", start=right.start + timedelta(seconds=30))
    assert groups([left, right]).groups
    assert not groups([left, right], witnesses=(missing,)).groups


def test_candidates_reach_threshold():
    """Pravé dvojice z produkcie 29. 11. 2026 sa nesmú vyradiť pred prahom istoty; rozpor ostáva vyradený."""
    now = BASELINE_NOW
    empty = EvidenceSnapshot(now, True, (), frozenset())

    def event(book, fid, home, away, **kw):
        kw.setdefault("league", "Anglicko / Premier League")
        kw.setdefault("start", now + 3600)
        return event_of(dict(book=book, fixture=fid, home=home, away=away, **kw), now)

    def groups(events, *, witnesses=()):
        sources = [[event] for event in events]
        resolved = resolve_verified(sources, evidence=empty)
        fam = {e.identity_source[0]: e.identity_source[0] for e in (*events, *witnesses)}
        return resolved, candidates(sources, empty, resolved, fam, now, witnesses=witnesses)

    # Rovnaké auditované sportradar ID, mená zapísané inak: nie rozsudok „iný zápas“, ale diagnostická skupina.
    hull = event("FortunaSK", "h", "Hull", "Nottingham", refs={"sportradar": "72221446"})
    hull_t = event("Tipos", "h", "Hull City", "Nottingham Forest", refs={"sportradar": "72221446"})
    resolved, plan = groups([hull, hull_t])
    assert not [d for d in resolved.decisions if d["outcome"] == "distinct"], resolved.decisions
    ((ids, pairs),) = plan.groups
    assert ids == (hull.id, hull_t.id) and 0 < pairs[0].score < 100 and pairs[0].orientation == "same"
    # Iný výkop pri tej istej kotve ostáva konfliktom.
    shifted = event("Tipos", "h", "Hull City", "Nottingham Forest", refs={"sportradar": "72221446"},
                    start=now + 3660)
    resolved, plan = groups([hull, shifted])
    assert any(d["outcome"] == "distinct" for d in resolved.decisions) and not plan.groups

    # Skrátený zápis klubu je slabší dôkaz, nie nula; iná značka družstva (B-tím) pri slabej zhode nikdy.
    full = event("Synottip", "m", "Olympique Marseille", "OGC Nice", league="Francúzsko / Ligue 1")
    short = event("FortunaSK", "m", "Marseille", "Nice", league="1. Francúzsko")
    ((_ids, (pair,)),) = groups([full, short])[1].groups
    assert 0 < pair.score < 80, pair
    assert not groups([full, event("FortunaSK", "mb", "Marseille B", "Nice B", league="1. Francúzsko")])[1].groups

    # Kotva nahradí chýbajúcu zhodu jedného mena (nízke skóre), nie rozpor oboch mien.
    inter = event("FortunaSK", "i", "Inter", "Lazio", refs={"sportradar": "71945427"}, league="1. Taliansko")
    inter_t = event("Tipos", "i", "Internazionale Miláno", "Lazio Rím", refs={"sportradar": "71945427"},
                    league="Taliansko / Serie A")
    ((_ids, (pair,)),) = groups([inter, inter_t])[1].groups
    assert pair.score < 50 and pair.home == 0, pair
    resolved, plan = groups([inter, event("Tipos", "i", "Ružomberok", "Košice", refs={"sportradar": "71945427"})])
    assert any(d["outcome"] == "distinct" for d in resolved.decisions) and not plan.groups

    # Hlavička tretej rodiny bez exportovaných kurzov zápas potvrdzuje, nezamietne ho.
    a, b = event("A", "w", "Chelsea", "Crystal Palace"), event("B", "w", "Chelsea", "Crystal Palace")
    resolved, plan = groups([a, b], witnesses=(event("C", "w", "Chelsea", "Crystal Palace"),))
    assert [ids for ids, _ in plan.groups] == [(a.id, b.id)], plan.counts
    assert not groups([a, b], witnesses=(event("B", "w2", "Chelsea", "Crystal Palace"),))[1].groups


def run():
    test_identity_graph()
    test_candidates_reach_threshold()


if __name__ == "__main__":
    run()
    print("Inspector confidence tests OK")
