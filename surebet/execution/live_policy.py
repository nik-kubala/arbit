"""LIVE-only limits and position identity; never change DRY-RUN sizing."""
from fractions import Fraction
from math import isfinite
from .pilot_contracts import LIVE_CAPABILITIES, permits_leg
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


def valid_pair(pair, mode):
    from .pilot_contracts import PILOT_DRY_PAIRS
    return (len(pair) == 2 and pair[0] != pair[1]
            and permits_leg(pair[0], first=True) and permits_leg(pair[1], first=False)
            and (mode != 'DRY_RUN' or pair in PILOT_DRY_PAIRS))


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


def fresh_hedge(accepted, confirmed, now, kickoff):
    # After the first fill, only the re-read of the hedge can prove its price.
    return (all(type(t) in (float, int) and isfinite(t) for t in (accepted, confirmed, now, kickoff))
            and 0 < accepted <= confirmed <= now < min(confirmed + 15, kickoff))


def eligible(net, total, bp):
    return net is not None and total > 0 and net * 10000 >= bp * total


def fixed_hedge_cents(first, accepted_odds, hedge_odds, cap, bp):
    """Rank only feasible second stakes, with the same exact ROI/net priority as allocation."""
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
    # For a fixed left stake the ROI peaks at equal payout, or at the right cap.
    from .pilot_engine import parse_price_fraction
    x, y = parse_price_fraction(a), parse_price_fraction(b)
    if not x or not y or x <= 1 or y <= 1 or x+y >= x*y:
        return None
    best = None
    for i in range(1, min(45, limit, left+1 if left is not None else limit)):
        ceiling = min(limit-i, right if right is not None else limit)
        j = i*x//y
        for k in {min(ceiling,j), min(ceiling,j+1)}:
            if k < 1:
                continue
            total = (i+k)*100
            net = int(min(i*x,k*y)*100)-total
            if eligible(net, total, bp):
                rank = Fraction(net, total), net, -i
                if best is None or rank > best[0]:
                    best = rank, i*100, k*100, net
    if best:
        from .pilot_engine import actual_roi_pct
        _, s1, s2, net = best
        return s1, s2, net, actual_roi_pct(s1, x, s2, y)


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
