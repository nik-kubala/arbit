"""Synthetic inputs for downstream guards only, never Inspector publication or mapping."""


def synthetic_pair(row, stamp):
    """Independent selection observation supplied by the test, not a detection timestamp."""
    episode = row.get("active_since", stamp - 2)
    legs = [dict(leg, source="prematch", selection_stamped=True, confirmed_at=stamp, quote_updated_at=stamp)
            for leg in row["legs"]]
    proofs = [dict(leg, fixture_id=leg["fixture"], status="refreshed",
                   selection_confirmed_at=stamp, pilot_confirmed_at=stamp) for leg in legs]
    rv = dict(row.get("revalidation") or dict(status="confirmed", quotes_fresh=True, guarantee_verified=True),
              pilot=True, episode_since=episode, generation=1, legs=proofs)
    return dict(row, active_since=episode, legs=legs, revalidation=rv)


def dispatch_row(now):
    from .tests_pilot_warm_parallel import _make_arb_opp
    return synthetic_pair(_make_arb_opp(now), now - 1)
