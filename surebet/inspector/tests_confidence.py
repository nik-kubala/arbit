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


def run():
    test_identity_graph()


if __name__ == "__main__":
    run()
    print("Inspector confidence tests OK")
