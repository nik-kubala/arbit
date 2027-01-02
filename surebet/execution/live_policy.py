"""LIVE-only limits and position identity; never change DRY-RUN sizing.

L7: net_allocation → check_net on the approved vector → net_fixed_hedge_cents
with actual first fill and fresh second terms → check_net again. These functions
only certify economics. The caller must bind selections, fees, settlement,
approvals, timestamps and limits. Legacy gross quotes are not net evidence.
"""
from fractions import Fraction
from math import isfinite
from .calculator import CapSpec, NetVeto, _fraction_floor_decimal_4, _net_price, completed_outcomes
from .pilot_contracts import LIVE_CAPABILITIES, PILOT_V2_LIMITS, PilotLimits, permits_leg
from .policy import OpenExposure, same_event, extract_direction, _is_swapped_orientation, _align_dir, _norm_team


def open_first_leg(tickets, attempt, op, ticket, book, external, cents, odds):
    # A supervisor may have reversed the accepted ticket before the hedge.
    return any(t['ticket_id'] == ticket and t['attempt_id'] == attempt and t['op_id'] == op
               and t['book'] == book and t['external_id'] == external
               and t['submission'] == 'accepted' and t['result'] == 'open'
               and not t['hold_kind'] and t['open_cost_cents'] == t['accepted_minor'] == cents
               and Fraction(t['accepted_odds']) == Fraction(odds) for t in tickets)


def episode_id(key, since):
    from hashlib import blake2s
    stamp = float(since) if type(since) in (float, int) and isfinite(since) else None
    return blake2s(f"{key}|{stamp}".encode(), digest_size=16).hexdigest()


def observation(outcome, confirmed_at, since):
    """Keep ordered direction and source times; never copy native labels."""
    def stamp(value):
        return value if type(value) in (float, int) and 0 < value < float("inf") else None
    direction = outcome.lower() if type(outcome) is str else ""
    if direction not in ("over", "under", "home", "away", "draw", "yes", "no", "1", "2", "x", "1x", "x2", "12"):
        direction = "unknown"
    return dict(direction=direction, confirmed_at=stamp(confirmed_at), episode_since=stamp(since))


def valid_pair(pair, mode):
    from .pilot_contracts import PILOT_DRY_PAIRS
    return (len(pair) == 2 and pair[0] != pair[1]
            and permits_leg(pair[0], first=True) and permits_leg(pair[1], first=False)
            and (mode != 'DRY_RUN' or pair in PILOT_DRY_PAIRS))


def pilot_pairs_from_wire(rows):
    """Ordered broker capabilities. A partial or contradictory report grants nothing."""
    if type(rows) is not list or len(rows) > len(LIVE_CAPABILITIES) ** 2:
        return ()
    pairs = []
    for row in rows:
        if (type(row) is not list or not all(type(b) is str for b in row)
                or not valid_pair(row, "LIVE") or tuple(row) in pairs):
            return ()
        pairs.append(tuple(row))
    return tuple(pairs)


def default_policy():
    return dict(min_roi_bp=100, global_eur=400, books={
        b: dict(enabled=b in ('FortunaSK', 'NikeSK'), daily=5, max_eur=25, exposure_eur=125)
        for b in LIVE_CAPABILITIES})


def validate_policy(p):
    def bounded(x, lo, hi):
        return type(x) is int and lo <= x <= hi
    if (not isinstance(p, dict) or set(p) != {'min_roi_bp', 'global_eur', 'books'}
            or not bounded(p['min_roi_bp'], 100, 10000) or not bounded(p['global_eur'], 0, 10000)
            or not isinstance(p['books'], dict) or p['books'].keys() != LIVE_CAPABILITIES.keys()):
        raise ValueError('invalid_live_policy')
    for row in p['books'].values():
        if (not isinstance(row, dict) or set(row) != {'enabled', 'daily', 'max_eur', 'exposure_eur'}
                or type(row['enabled']) is not bool or not bounded(row['daily'], 1, 100)
                or not bounded(row['max_eur'], 2, 45) or not bounded(row['exposure_eur'], 0, 4500)):
            raise ValueError('invalid_book_policy')
    return p


def enabled(p):
    return tuple(b for b, row in p['books'].items() if row['enabled'])


def cap(p, pair):
    return min((p['books'][b]['max_eur'] if b in enabled(p) else 0 for b in pair), default=0)


def pilot_limits(p, pair):
    """Intersect the owner's policy with the fixed v2 ceilings; never widen either."""
    top = PILOT_V2_LIMITS
    total = min(cap(p, pair) * 100, top.total_cents)
    return PilotLimits(total, max(0, min(top.leg_cents, total - 100)),
                       min(top.daily_tickets, *(p['books'][b]['daily'] for b in pair)),
                       top.attempt_loss_cents, top.daily_loss_cents, max(p['min_roi_bp'], top.min_roi_bp))


def check_pilot_stakes(stakes, costs, limits=PILOT_V2_LIMITS):
    """Whole euros, both ceilings and the full loss of the attempt including costs."""
    if (len(stakes) != 2 or any(type(s) is not int or s < 100 or s % 100 or s > limits.leg_cents for s in stakes)
            or sum(stakes) > limits.total_cents):
        raise NetVeto("stake_limit")
    if len(costs) != 2 or any(type(c) is not int or c < 0 for c in costs):
        raise NetVeto("fees_unknown")
    if sum(stakes) + sum(costs) > limits.attempt_loss_cents:
        raise NetVeto("attempt_loss_limit")


def fresh_hedge(accepted, confirmed, now, kickoff, *, pilot_v2=False):
    # After the first fill, only the re-read of the hedge can prove its price.
    return (all(type(t) in (float, int) and isfinite(t) for t in (accepted, confirmed, now, kickoff))
            and 0 < accepted <= confirmed <= now < kickoff
            and (pilot_v2 is True or now < confirmed + 15))


def eligible(net, total, bp):
    return (type(net) is int and net > 0 and type(total) is int and total > 0
            and type(bp) is int and 100 <= bp <= 10000 and net * 10000 >= bp * total)


def check_net(first, price1, second, price2, bp, *, outcomes=None, fees=None):
    """Return the worst result of this exact vector, or veto with a stable code."""
    if (type(bp) is not int or not 100 <= bp <= 10000
            or type(first) is not int or type(second) is not int or first + second > 4500):
        raise NetVeto("schema_invalid")
    rows = completed_outcomes(first, price1, second, price2, outcomes=outcomes, fees=fees)
    worst = min(rows, key=lambda row: row.net_cents)
    if worst.net_cents <= 0:
        raise NetVeto("net_nonpositive")
    if not eligible(worst.net_cents, worst.total_stake_cents, bp):
        raise NetVeto("net_roi_below_floor")
    return worst


def _grid(limit, left, right, min_left, min_right):
    """All permitted pairs in cents; leg bounds and total limit in whole euros."""
    if (type(limit) is not int or not 2 <= limit <= 45
            or any(type(n) is not int or n < 1 for n in (min_left, min_right))
            or any(n is not None and (type(n) is not int or n < 0) for n in (left, right))):
        raise NetVeto("schema_invalid")
    for i in range(min_left, min(limit - min_right, left if left is not None else limit) + 1):
        for j in range(min_right, min(limit - i, right if right is not None else limit) + 1):
            yield i * 100, j * 100


def net_allocation(a, b, limit, bp, left=None, right=None, *, min_left=1, min_right=1,
                   outcomes=None, fees=None):
    """Exhaustive search: exact ROI, then net cents, then smaller first stake.

    Only a known economic miss excludes an individual vector. Incomplete
    terms invalidate the entire search, even after an apparently good fit.
    """
    x, y = _net_price(a), _net_price(b)
    best = None
    reason = "no_profitable_whole_euro_allocation"
    for first, second in _grid(limit, left, right, min_left, min_right):
        try:
            row = check_net(first, x, second, y, bp, outcomes=outcomes, fees=fees)
        except NetVeto as exc:
            if exc.reason_code not in ("net_nonpositive", "net_roi_below_floor"):
                raise
            if reason != "net_roi_below_floor":
                reason = exc.reason_code
            continue
        rank = Fraction(row.net_cents, row.total_stake_cents), row.net_cents, -first
        if best is None or rank > best[0]:
            best = rank, first, second
    if best is None:
        raise NetVeto(reason)
    rank, first, second = best
    return first, second, rank[1], _fraction_floor_decimal_4(rank[0] * 100)


def net_fixed_hedge_cents(first, accepted_odds, hedge_odds, cap, bp, *, min_right=1,
                          outcomes=None, fees=None):
    """Full fill only. `leg_cap_euros` here limits the unplaced leg alone."""
    if (type(first) is not int or first < 100 or first % 100
            or type(cap) is not CapSpec or type(cap.total_cap_cents) is not int
            or not 200 <= cap.total_cap_cents <= 4500
            or cap.total_cap_euros not in (None, cap.total_cap_cents // 100)):
        raise NetVeto("schema_invalid")
    fixed = first // 100
    return net_allocation(accepted_odds, hedge_odds, cap.total_cap_cents // 100, bp,
                          fixed, cap.leg_cap_euros, min_left=fixed, min_right=min_right,
                          outcomes=outcomes, fees=fees)[1]


def fixed_hedge_cents(first, accepted_odds, hedge_odds, cap, bp):
    """Legacy gross sizing/replay. Never evidence of known fees."""
    from .calculator import worst_net_cents

    if (type(first) is not int or first < 100 or first % 100
            or type(bp) is not int or not 100 <= bp <= 10000
            or cap.total_cap_cents is None or not 200 <= cap.total_cap_cents <= 4500):
        return 0
    available = cap.total_cap_cents - first
    if cap.leg_cap_euros is not None:
        available = min(available, 100 * cap.leg_cap_euros)
    # At most 44 whole euros. Enumerate after the fill; the global optimum
    # could require changing the accepted stake, and minimax ignores the floor.
    best = None
    for second in range(100, available + 1, 100):
        total = first + second
        net = worst_net_cents(first, accepted_odds, second, hedge_odds)
        if eligible(net, total, bp):
            rank = Fraction(net, total), net
            if best is None or rank > best[0]:
                best = rank, second
    return best[1] if best else 0


def allocation(a, b, limit, bp, left=None, right=None):
    """Legacy gross quote, independent of L7 cost evidence and historical replay."""
    from .calculator import parse_price_fraction
    x, y = parse_price_fraction(a), parse_price_fraction(b)
    if not x or not y or x <= 1 or y <= 1 or x+y >= x*y:
        return None
    best = None
    try:
        for s1, s2 in _grid(limit, left, right, 1, 1):
            total = s1 + s2
            net = min(s1*x.numerator//x.denominator, s2*y.numerator//y.denominator) - total
            if eligible(net, total, bp):
                rank = Fraction(net, total), net, -s1
                if best is None or rank > best[0]:
                    best = rank, s1, s2, net
    except NetVeto:
        return None
    if best:
        rank, s1, s2, net = best
        return s1, s2, net, _fraction_floor_decimal_4(rank[0] * 100)


def axis(market, sem):
    market = market.lower()
    family = (sem or {}).get('family') or market
    unit = 'corners' if 'corner' in market else 'cards' if 'card' in market else 'score'
    if 'total' in family or 'total' in market:
        kind = 'total'
    elif 'btts' in market:
        kind = 'btts'
    elif family in ('winner','handicap','double_chance','draw_no_bet') or any(
            s in market for s in ('h2h','ah_', 'handicap','dnb','winner','double_chance','1x2')):
        kind = 'result'
    else:
        return ''
    return unit + ':' + kind


def semantics(market, leg):
    key = axis(market, leg.semantics)
    return {'family': 'winner' if key.endswith(':result') else '', **(leg.semantics or {}), 'live_axis': key}


def match_record(opp):
    event = opp.event if isinstance(opp.event, dict) else {}
    return dict(canonical_id=event.get('canonical_id') or event.get('id'), sport=opp.sport,
                home=opp.home, away=opp.away, start=opp.event_start_at,
                legs=[dict(bookmaker=l.bookmaker, fixture=l.fixture, outcome=l.outcome,
                           semantics=semantics(opp.market, l)) for l in opp.legs])


def exposures(existing, event):
    return [OpenExposure(row.get('op_id',str(i)), l['bookmaker'], row, l['outcome'], l['semantics'], l['fixture'], l.get('open_cents',1))
            for i, row in enumerate(existing) if same_event(row,event) for l in row['legs']]

def risk_reason(record, existing):
    for event in (record, *existing):
        home, away = _norm_team(event.get('home')), _norm_team(event.get('away'))
        if not (event.get('sport') and home and away and home != away and event.get('start')):
            return 'missing_match_identity'
        if event is not record and same_event(event, record) and {home,away} != {
                _norm_team(record['home']), _norm_team(record['away'])}:
            return 'ambiguous_match_orientation'
    positions = exposures(existing, record)
    if len({x.op_id for x in positions}) >= 2:
        return 'match_limit'
    for pos in positions:
        for leg in record['legs']:
            if leg['bookmaker'] != pos.bookmaker:
                continue
            a, b = leg['semantics'], pos.semantics
            if a['live_axis'] and b['live_axis'] and a['live_axis'] != b['live_axis']:
                continue
            old = extract_direction(b, pos.outcome)
            new = extract_direction(a, leg['outcome'])
            if 'unknown' in (old,new):
                return 'same_direction_unknown'
            if _align_dir(old, _is_swapped_orientation(pos.event, record)) != new:
                return 'same_direction_opposite'
    return ''
