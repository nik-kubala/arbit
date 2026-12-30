"""Kontraktové testy dt hraníc anchor bridge na aktívnej ceste `resolve_verified`.

Pokrývajú iba medzery vytipované v `5-kickoff-review.md` (R1-R5). Nič z
`surebet/wave1_matching_tests.py:201` sa neopakuje: dt=60/400/3600, swap orientácie
a vypnutý bridge tam už sú, tu sa testujú presné hranice a reprezentácie času.

Dokumentované pravidlo (`docs/Matching/IMPLEMENTATION.md:69-74`):
  dt <= 900 s ... overené (pri dt > 120 s iba so silnou lexikálnou koroboráciou),
  dt > 900 s .... nikdy neoverené, rozhodnutie `identity_anchor_rescheduled` (ambiguous).

Úmyslne sa netestuje kohorta so span > 900 s (freezes nezdokumentovanej suppressie)
ani `anchor_max_dt` mimo defaultu (freezes nekonzistenciu resolve/verify).

Sada je registrovaná v `_manifest()` (`surebet/tests.py`) vedľa `wave1_matching_tests`, takže
ju spúšťa `python -m surebet.tests`; `run()` je vstupný bod, ktorý `_worker` volá.
Samostatne: `python -m unittest surebet.anchor_bridge_dt_tests`.
"""
from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import matcher
from .match_store import EvidenceSnapshot
from .models import Event

T = 1784052000.0                                    # 2026-07-14T18:00:00Z
HOME, AWAY = "Zilina United", "MSK Kosice City"
SNAPSHOT = EvidenceSnapshot(0.0, True, (), frozenset())


def _tz(hours: int, minutes: int = 0) -> timezone:
    return timezone(timedelta(hours=hours, minutes=minutes))


def _event(book: str, epoch: float, *, ref: str = "7701", tz=None, native: float | None = None,
           aware: bool = True) -> Event:
    if aware:
        start = datetime.fromtimestamp(epoch, tz=timezone.utc).astimezone(tz or timezone.utc)
    else:
        start = datetime.fromtimestamp(epoch, tz=timezone.utc).replace(tzinfo=None)
    return Event(id=f"{book}:n{ref}", sport="soccer", league="Liga", home=HOME, away=AWAY,
                 start=start, start_real=True, native_start=native,
                 refs={"sportradar": ref}, identity_source=(book, "prematch"))


def _resolve(sources: list[list[Event]], **kw) -> matcher.Resolution:
    return matcher.resolve_verified(sources, evidence=SNAPSHOT, anchor_bridge=True, **kw)


def _pair(dt: float, *, tz=None, ref: str = "7701", **kw) -> list[list[Event]]:
    return [[_event("FortunaSK", T, ref=ref, tz=tz, **kw)],
            [_event("Tipos", T + dt, ref=ref, tz=tz, **kw)]]


def _multi(res) -> list:
    return [g for g in res.confirmed if len(g.members) > 1]


def _reasons(res) -> set[str]:
    return {r for d in res.decisions for r in d.get("reasons", ())}


def _view(res):
    """Poradie-nezávislý výsledok rozlíšenia na porovnanie reprezentácií času."""
    groups = tuple(sorted(
        (tuple(sorted(g.members)), g.canonical_id,
         bool(g.identity_proof.anchor_bridge) if g.identity_proof is not None else False,
         None if g.identity_proof is None else round(g.identity_proof.anchor_dt_sec, 9))
        for g in res.confirmed))
    decisions = tuple(sorted(
        (tuple(d["members"]), d["outcome"], tuple(sorted(d.get("reasons", ()))))
        for d in res.decisions))
    return groups, decisions


class AnchorBridgeDtBoundaryTests(unittest.TestCase):
    """R1-R5: hranice dt anchor bridge, reprezentácie času a bezpečnostná sieť."""

    def assert_single_bridge_group(self, res, members: tuple[str, ...]):
        multi = _multi(res)
        self.assertEqual(1, len(multi), f"čakal 1 overenú skupinu, dostal {_view(res)}")
        group = multi[0]
        self.assertEqual(sorted(members), sorted(group.members))
        self.assertTrue(group.identity_proof.anchor_bridge)
        self.assertAlmostEqual(900.0, group.identity_proof.anchor_dt_sec, places=6)
        return group

    def assert_rescheduled(self, res) -> None:
        self.assertEqual([], _multi(res), f"nečakaná overená skupina: {_view(res)}")
        self.assertEqual(2, len(res.confirmed), "fail-closed nesmie stratiť pokrytie")
        self.assertIn("identity_anchor_rescheduled", _reasons(res))
        outcomes = {d["outcome"] for d in res.decisions
                    if "identity_anchor_rescheduled" in d.get("reasons", ())}
        self.assertEqual({"ambiguous"}, outcomes)

    def test_dt_900_inclusive_and_above_900_exclusive(self):
        """R1: presná inkluzívna hranica 900 s a prvá hodnota nad ňou."""
        self.assert_single_bridge_group(_resolve(_pair(900.0)),
                                        ("FortunaSK:n7701", "Tipos:n7701"))
        self.assert_rescheduled(_resolve(_pair(900.000001)))

    def test_representation_invariance_utc_fixed_and_named_zone(self):
        """R2: rovnaký okamih v UTC, +05:45 a Europe/Bratislava dá identický výsledok.

        Zmiešaná reprezentácia (+05:45 proti UTC) je kontrola, že dt je rozdiel okamihov,
        nie nástenného času.
        """
        reps = (("UTC/UTC", timezone.utc, timezone.utc),
                ("+05:45/+05:45", _tz(5, 45), _tz(5, 45)),
                ("Europe/Bratislava", ZoneInfo("Europe/Bratislava"), ZoneInfo("Europe/Bratislava")),
                ("+05:45/UTC", _tz(5, 45), timezone.utc))
        views = {}
        for name, zone_a, zone_b in reps:
            res = _resolve([[_event("FortunaSK", T, tz=zone_a)],
                            [_event("Tipos", T + 900.0, tz=zone_b)]])
            self.assert_single_bridge_group(res, ("FortunaSK:n7701", "Tipos:n7701"))
            views[name] = _view(res)
        self.assertEqual(1, len(set(views.values())), f"reprezentácie sa rozchádzajú: {views}")

    def test_cohort_span_900_is_inclusive(self):
        """R3: kohorta 3 kníh so span presne 900 s sa ešte overí."""
        self.assert_single_bridge_group(
            _resolve([[_event("FortunaSK", T, ref="7710")],
                      [_event("Tipos", T + 120.0, ref="7710")],
                      [_event("MonacoBetSK", T + 900.0, ref="7710")]]),
            ("FortunaSK:n7710", "Tipos:n7710", "MonacoBetSK:n7710"))

    def test_native_start_and_naive_start_fail_closed(self):
        """R4: konzistentný native_start drží dôkaz, tz-slip aj naive start sú fail-closed."""
        self.assert_single_bridge_group(
            _resolve([[_event("FortunaSK", T, ref="7720", native=T)],
                      [_event("Tipos", T + 900.0, ref="7720", tz=_tz(5, 45), native=T + 900.0)]]),
            ("FortunaSK:n7720", "Tipos:n7720"))

        slip = _resolve([[_event("FortunaSK", T, ref="7721", native=T)],
                         [_event("Tipos", T + 120.0, ref="7721", tz=_tz(2, 0),
                                 native=T + 120.0 - 7200.0)]])
        self.assertEqual([], _multi(slip), f"tz-slip sa zlúčil: {_view(slip)}")
        self.assertEqual(2, len(slip.confirmed))

        naive = _resolve([[_event("FortunaSK", T, ref="7722", aware=False)],
                          [_event("Tipos", T, ref="7722", aware=False)]])
        self.assertEqual([], _multi(naive), f"naive štart sa zlúčil: {_view(naive)}")
        self.assertEqual(2, len(naive.confirmed))

    def test_float_reconstruction_does_not_move_the_boundary(self):
        """R5: `start.timestamp()` (identity.py:492) nesmie posunúť hranicu naprieč epochami."""
        bases = ((T, "stred dňa 18:00Z"),
                 (1795911540.0, "00:19Z tesne po polnoci"),
                 (1835394600.0, "28. 2. 23:50Z; +900 s = 29. 2. 00:05Z"))
        for index, (base, label) in enumerate(bases):
            ref = f"775{index}"
            with self.subTest(base=base, dt=900.0, label=label):
                self.assert_single_bridge_group(
                    _resolve([[_event("FortunaSK", base, ref=ref)],
                              [_event("Tipos", base + 900.0, ref=ref)]]),
                    (f"FortunaSK:n{ref}", f"Tipos:n{ref}"))
            with self.subTest(base=base, dt=900.000001, label=label):
                res = _resolve([[_event("FortunaSK", base, ref=ref)],
                                [_event("Tipos", base + 900.000001, ref=ref)]])
                self.assertEqual([], _multi(res), f"float šum posunul hranicu: {_view(res)}")
                self.assertIn("identity_anchor_rescheduled", _reasons(res))


def run() -> None:
    """Vstupný bod pre `python -m surebet.tests` – `_worker` čaká výnimku pri zlyhaní."""
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner().run(suite)
    assert result.wasSuccessful(), "anchor bridge dt hranice: regresia kontraktu"


if __name__ == "__main__":
    unittest.main()
