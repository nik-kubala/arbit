"""Offline regresie výpočtu overených intervalov z histórie prechodov."""
from __future__ import annotations

import random
import unittest
from contextlib import closing

from .arb_history import (
    ArbHistory, _compute_episode_verification, _finite_ts, _merge_intervals, _policy_valid_age,
)


def _row(at, *, kind="state_changed", state="active", profit=4, status=None,
         confirmed_profit=None, completed=None, pub=None, identity=None):
    return at, kind, state, profit, identity, status, confirmed_profit, completed, pub, identity


def _forward_reference(state, last, ended, live, profit, rows, settlement, age):
    """Pôvodné hľadanie prvej nasledujúcej zarážky (906539cd), iba pre malé vstupy."""
    end = (_finite_ts(ended) if state != "active" else None) or last
    starts, intervals = [], []
    for i, (at, _, st, p, _, status, rp, rat, pub, identity) in enumerate(rows):
        if _finite_ts(at) is None:
            continue
        roi = p if p is not None else profit
        if status == "confirmed":
            start = _finite_ts(rat) or at
            ttl = _policy_valid_age(rp if rp is not None else roi)
            field, stop_value = 5, "invalidated"
        elif st == "active" and (pub == 1 or (live and settlement and identity == 1)):
            start = at
            ttl = _policy_valid_age(roi, live=bool(live), max_age=age)
            field, stop_value = (8 if pub == 1 else 9), 0
        else:
            continue
        starts.append(start)
        stop = end
        for later in rows[i + 1:]:
            if later[2] != "active" or later[1] in ("invalidated", "interrupted") or later[field] == stop_value:
                stop = _finite_ts(later[0]) or end
                break
        intervals.append((start, min(stop, end, start + ttl)))
    return int(bool(starts)), _merge_intervals(intervals), min(starts, default=None)


class TestEpisodeVerification(unittest.TestCase):
    def test_linear_row_visits_even_without_stops(self):
        class CountedRow(tuple):
            visits = 0

            def __iter__(self):
                self.visits += 1
                return super().__iter__()

            def __getitem__(self, i):
                self.visits += 1
                return super().__getitem__(i)

        for signal in (dict(status="confirmed"), dict(pub=1), dict(identity=1)):
            with self.subTest(signal=signal):
                rows = [CountedRow(_row(100 + i, **signal)) for i in range(512)]
                result = _compute_episode_verification("active", 100, 612, None, True, 4, rows,
                                                       settlement_verified=True)
                self.assertEqual(result, (1, 512.0, 100.0))
                self.assertLessEqual(sum(row.visits for row in rows), 12 * len(rows))

    def test_nearest_invalid_time_still_masks_later_stop(self):
        for bad in (None, False, 0, -1, "bad", float("nan"), float("inf")):
            rows = [_row(100, pub=1), _row(bad, pub=0), _row(102, pub=0)]
            self.assertEqual(_compute_episode_verification("active", 100, 120, None, False, 4, rows),
                             (1, 20.0, 100.0))

    def test_confirmation_wins_even_on_terminal_row_and_keeps_prematch_caps(self):
        for roi, seconds in ((9.99, 30.0), (10, 15.0), (None, 15.0)):
            rows = [_row(150, kind="interrupted", state="interrupted", status="confirmed",
                         completed=100, profit=None, confirmed_profit=roi, pub=1, identity=1)]
            self.assertEqual(_compute_episode_verification("interrupted", 90, 160, 150, True, 12, rows,
                                                           settlement_verified=True, max_age=1),
                             (1, seconds, 100.0))

    def test_zero_span_min_timestamp_and_independent_signal_stops(self):
        rows = [_row(110, status="confirmed", completed=106), _row(110, status="confirmed", completed=105)]
        self.assertEqual(_compute_episode_verification("invalid", 100, 120, 105, False, 4, rows),
                         (1, 0.0, 105.0))
        rows = [_row(100, pub=1, identity=1), _row(101, identity=0), _row(102, pub=0),
                _row(110, identity=1), _row(111, pub=0), _row(113.1236, identity=0)]
        for settlement, seconds in ((False, 2.0), (True, 5.124)):
            self.assertEqual(_compute_episode_verification("active", 100, 130, None, True, 4, rows,
                                                           settlement_verified=settlement),
                             (1, seconds, 100.0))

    def test_randomized_parity_with_forward_search(self):
        rng = random.Random(906539)
        pick = rng.choice
        bad = (None, 0, -1, True, "bad", float("inf"), float("nan"))
        flags = (None, 0, 1)
        profits = (None, 0, 9.99, 10, 11)
        for case in range(1500):
            rows, at = [], 100.0
            for _ in range(rng.randrange(35)):
                at += pick((0, 0.0004, 1, 3, 40))
                rows.append(_row(
                    at if rng.random() < .9 else pick(bad),
                    kind=pick(("invalidated", "interrupted")) if rng.random() < .1 else "revalidated",
                    state="active" if rng.random() < .9 else "invalid", profit=pick(profits),
                    status=pick((None, "detected", "confirmed", "invalidated")),
                    confirmed_profit=pick(profits), completed=pick((at - 1, at + 2, 95, pick(bad))),
                    pub=pick(flags), identity=pick(flags),
                ))
            state = pick(("active", "invalid", "interrupted"))
            last, ended = at + 5, pick((at, at - 5, at + 40, pick(bad)))
            live, settlement = pick(flags), pick((False, True))
            age, profit = pick((2, 25, pick(bad))), pick(profits)
            expected = _forward_reference(state, last, ended, live, profit, rows, settlement, age)
            actual = _compute_episode_verification(state, 100, last, ended, live, profit, rows,
                                                   settlement_verified=settlement, max_age=age)
            self.assertEqual(actual, expected, f"case {case}")

    def test_write_ties_gap_delayed_update_and_interruption(self):
        with closing(ArbHistory(":memory:")) as history:
            def write(last, published, **extra):
                rec = dict(key="synthetic", active_since=100, last_seen=last,
                           publication_verified=published, **extra)
                self.assertTrue(history.write([("A", "run", rec, {})]))

            write(100, True)
            write(100, False)  # later id, same time: first publication lasts zero seconds
            write(110, True)
            write(160, True)   # gap past TTL, deduplicated
            write(115, False)  # delayed, ignored
            write(170, False, state="interrupted", invalid_at=170)
            write(180, True)   # cannot revive a closed episode
            self.assertEqual(history._con.execute(
                "SELECT state, last, seen_count, was_verified, valid_verification_sec, confirmed_at FROM episodes"
            ).fetchall(), [("interrupted", 170, 5, 1, 30, 100)])
            self.assertEqual(history._con.execute("SELECT COUNT(*) FROM transitions").fetchone(), (4,))

    def test_write_preserves_earlier_verified_span_after_identity_becomes_ineligible(self):
        with closing(ArbHistory(":memory:")) as history:
            for last, settlement in ((100, "verified"), (120, "verified"), (130, "unverified")):
                rec = dict(key="synthetic", active_since=100, last_seen=last, live=True,
                           identity_verified=True, settlement=settlement)
                self.assertTrue(history.write([("A", "run", rec, {})]))
            self.assertEqual(history._con.execute(
                "SELECT was_verified, valid_verification_sec, confirmed_at FROM episodes"
            ).fetchall(), [(1, 15, 100)])


if __name__ == "__main__":
    unittest.main()
