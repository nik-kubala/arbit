"""Offline adversarial checks over the Inspector's native identity graph."""
from contextlib import closing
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


def test_review_routing_is_bounded_and_preserves_existing_items():
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from types import SimpleNamespace
    from ..review_queue import ReviewQueue
    from .arb import ArbSearch

    now = BASELINE_NOW
    evidence = EvidenceSnapshot(now, True, (), frozenset())
    books = ("TipsportSK", "FortunaSK")
    sources = [[event_of(dict(book=book, source="prematch-cdp" if idx == 0 else "prematch",
                              fixture=str(i), home="Telford", away="South Shields", league="National League",
                              start=now + 7200 * (i + 1)), now) for i in range(10)] for idx, book in enumerate(books)]
    plan = candidates(sources, evidence, resolve_verified(sources, evidence=evidence), {b: b for b in books}, now)
    assert len(plan.groups) == 10
    inp = SimpleNamespace(now=now, phases={False: SimpleNamespace(exports=sources)})
    comp = SimpleNamespace(plans={False: plan})
    with TemporaryDirectory() as tmp:
        queue = ReviewQueue(Path(tmp) / "queue.sqlite3")
        route = SimpleNamespace(review_queue=queue, _next_identity_review=0.0)
        ArbSearch._route_tipsport_review(route, comp, inp)
        first = queue.list_proposals()
        assert len(first) == 8, len(first)
        assert all(p["bookmaker"] == "TipsportSK" and p["source"] == "prematch-cdp"
                   and p["status"] == "pending" and p["native_identifiers"]["pairs"] for p in first)
        import sqlite3
        with closing(sqlite3.connect(Path(tmp) / "queue.sqlite3")) as db, db:
            db.execute("UPDATE review_proposal SET status='rejected',decision_revision=2 WHERE proposal_id=?",
                       (first[0]["proposal_id"],))
        inp.now += 1
        ArbSearch._route_tipsport_review(route, comp, inp)
        assert len(queue.list_proposals()) == 8
        inp.now += 60
        ArbSearch._route_tipsport_review(route, comp, inp)
        final = queue.list_proposals()
        assert len(final) == 10 and all(p["observation_count"] == 1 for p in final)
        reviewed, = [p for p in final if p["proposal_id"] == first[0]["proposal_id"]]
        assert (reviewed["status"], reviewed["decision_revision"]) == ("rejected", 2)
        # Reštart procesu: nová inštancia smerovača (bez pamäte) nesmie nad tou istou databázou
        # nič znovu odoslať – dedup je trvalý v tabuľke, nie v procese.
        restarted = SimpleNamespace(review_queue=queue, _next_identity_review=0.0)
        ArbSearch._route_tipsport_review(restarted, comp, inp)
        persisted = queue.list_proposals()
        assert len(persisted) == 10 and all(p["observation_count"] == 1 for p in persisted)
        # Prehodené poradie účastníkov len u jednej strany (swapped) sa prenesie do dôkazu návrhu.
        flipped = [list(book_events) for book_events in sources]
        flipped[1] = [replace(ev, home=ev.away, away=ev.home) for ev in flipped[1]]
        flip_plan = candidates(flipped, evidence, resolve_verified(flipped, evidence=evidence),
                               {b: b for b in books}, now)
        assert len(flip_plan.groups) == 10
        flip_inp = SimpleNamespace(now=inp.now + 120, phases={False: SimpleNamespace(exports=flipped)})
        flip_comp = SimpleNamespace(plans={False: flip_plan})
        with TemporaryDirectory() as tmp2:
            queue2 = ReviewQueue(Path(tmp2) / "queue.sqlite3")
            route2 = SimpleNamespace(review_queue=queue2, _next_identity_review=0.0)
            ArbSearch._route_tipsport_review(route2, flip_comp, flip_inp)
            rows = queue2.list_proposals()
            assert rows and all(p["native_identifiers"]["pairs"][0]["orientation"] == "swapped" for p in rows), rows
        # Konfliktný zápas sa nevypočíta; na posúdenie ostanú obaja priami súperi.
        rival = event_of(dict(book="FortunaSK", source="prematch", fixture="rival", home="Telford",
                              away="South Shields", league="National League", start=now + 7200 + 240), now)
        conflicted = [list(sources[0]), list(sources[1]) + [rival]]
        con_plan = candidates(conflicted, evidence, resolve_verified(conflicted, evidence=evidence),
                              {b: b for b in books}, now)
        assert len(con_plan.groups) == 9, len(con_plan.groups)   # kolízny zápas vypadne, zvyšných 9 ostáva
        con_inp = SimpleNamespace(now=inp.now + 120, phases={False: SimpleNamespace(exports=conflicted)})
        con_comp = SimpleNamespace(plans={False: con_plan})
        with TemporaryDirectory() as tmp3:
            queue3 = ReviewQueue(Path(tmp3) / "queue.sqlite3")
            route3 = SimpleNamespace(review_queue=queue3, _next_identity_review=0.0)
            ArbSearch._route_tipsport_review(route3, con_comp, con_inp)
            rows3 = queue3.list_proposals()
            hit, = [p for p in rows3 if p["native_identifiers"]["tipsport_fixture_id"] == "0"]
            assert hit["status"] == "pending" and hit["existing_evidence"]["verified"] is False
            assert set(hit["alternative_candidates"]) == {"FortunaSK:0", "FortunaSK:rival"}


def test_comparisons_counted_and_max_comparisons_truncates():
    from unittest.mock import patch
    from . import confidence

    now = BASELINE_NOW
    empty = EvidenceSnapshot(now, True, (), frozenset())

    def make(book, fid):
        return event_of(dict(book=book, fixture=fid, home="Telford", away="South Shields",
                             start=now + 3600, league="National League"), now)

    evs = [make("A", "1"), make("B", "1"), make("C", "1"), make("D", "1")]
    sources = [[e] for e in evs]
    resolved = resolve_verified(sources, evidence=empty)
    fam = {e.identity_source[0]: e.identity_source[0] for e in evs}
    full = candidates(sources, empty, resolved, fam, now)
    assert full.counts["comparisons"] == 6 and full.counts["truncated"] is False, full.counts

    with patch.object(confidence, "MAX_COMPARISONS", 2):
        capped = candidates(sources, empty, resolved, fam, now)
    assert capped.counts["truncated"] is True, capped.counts
    assert capped.counts["comparisons"] == 2, capped.counts
    assert capped.groups == [] and capped.counts["pairs"] <= 2, capped


def run():
    test_identity_graph()
    test_candidates_reach_threshold()
    test_review_routing_is_bounded_and_preserves_existing_items()
    test_comparisons_counted_and_max_comparisons_truncates()


if __name__ == "__main__":
    run()
    print("Inspector confidence tests OK")
