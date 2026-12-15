"""Testy jedného priechodu hľadania (WP4.3, plán 10.3 bod 5): find_split vracia main
identický samostatnému behu find_surebets a near identický celému starému near behu
(filter < main robí voliteľ – scan). Beží: python -m surebet.tests."""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from .arbitrage import calc_stakes, find_split, find_surebets
from .models import Event, Quote
from .providers.demo import DemoSourceA, DemoSourceB
from .matcher import resolve

T0 = datetime(2030, 1, 1, 18, 0, tzinfo=timezone.utc)
NOW = time.time()


def _row(sb):
    return (sb.event.id, sb.market, sb.profit_pct, sb.total_stake,
            [(l.outcome, l.bookmaker, l.price, l.stake) for l in sb.legs])


def _rng_events(seed: int = 7) -> list[Event]:
    """Syntetické zápasy viacerých stávkoviek: isté surebety, takmer-surebety aj mrtvé trhy,
    s prahmi PRESNE na hranici zaokrúhlenia vkladov (round_to uberá zisk pod minimum)."""
    import random
    rng = random.Random(seed)
    out = []
    for i in range(60):
        sport = rng.choice(("soccer", "tennis", "icehockey"))
        ev = Event(f"e{i}", sport, "Liga", f"A{i}", f"B{i}", T0 + timedelta(hours=rng.randint(1, 40)))
        # margin: inv_sum 0.93..1.06 -> zisk od +7% po -6% (nad aj pod oboma prahmi)
        target = rng.uniform(0.93, 1.06)
        for m in (("h2h", ("home", "away")) if sport != "soccer" else ("h2h", ("home", "draw", "away")),
                  ("totals_2.5", ("over", "under")), ("ah_-1.5", ("home", "away"))):
            n = len(m[1])
            shares = [rng.uniform(0.2, 0.8) for _ in range(n)]
            inv = sum(shares)
            for o, sh in zip(m[1], shares):
                price = 1 / (sh / inv * target)
                ev.add_quote(m[0], o, Quote(rng.choice(("Bet365", "TipsportCZ", "Pinnacle", "FortunaSK")),
                                           round(price, 3), updated=NOW))
        out.append(ev)
    return out


def _line_round_parity_events() -> list[Event]:
    """Viac dvojíc v jednej dimenzii čiar: round_to=0 vyberie pár, ktorý po round_to>0
    klesne pod main_min (alebo pod alternatívny pár), no iný pár dimenzie ostáva v main."""
    ev = Event("lr1", "soccer", "Liga", "Domaci", "Hostia", T0 + timedelta(hours=2))
    ev.add_quote("totals_1.5", "over", Quote("Bet365", 1.52, updated=NOW))
    ev.add_quote("totals_2.5", "under", Quote("TipsportCZ", 3.35, updated=NOW))
    ev.add_quote("totals_3.5", "over", Quote("Bet365", 2.08, updated=NOW))
    ev.add_quote("totals_4.5", "under", Quote("TipsportCZ", 2.08, updated=NOW))

    ev2 = Event("lr2", "soccer", "Liga", "Domaci2", "Hostia2", T0 + timedelta(hours=3))
    ev2.add_quote("totals_1.5", "over", Quote("Bet365", 1.5333, updated=NOW))
    ev2.add_quote("totals_2.5", "under", Quote("TipsportCZ", 3.35, updated=NOW))
    ev2.add_quote("totals_3.5", "over", Quote("Bet365", 2.09, updated=NOW))
    ev2.add_quote("totals_4.5", "under", Quote("TipsportCZ", 2.09, updated=NOW))
    return [ev, ev2]


def run() -> None:
    events = _rng_events()
    cases = [
        ("demo", resolve([DemoSourceA().fetch(), DemoSourceB().fetch()]).confirmed, 1.0, -1.5, 1),
        ("synthetic", events, 1.0, -1.5, 1),
        ("Bez zaokrúhlenia", events, 2.0, -3.0, 0),
        ("near nad main", events, -2.0, -1.5, 1),     # obrátené prahy: near_min > main_min
        ("prah zhodný", events, 1.0, 1.0, 1),
    ]
    for name, evs, main_min, near_min, round_to in cases:
        main, near = find_split(evs, 100, main_min, near_min, float("inf"), None, round_to, None)
        old_main = find_surebets(evs, 100, main_min, float("inf"), None, round_to, None)
        old_near = find_surebets(evs, 100, near_min, float("inf"), None, 0, None)  # celý starý beh
        assert sorted(map(_row, main)) == sorted(map(_row, old_main)), f"{name}: main seta sa líši"
        assert sorted(map(_row, near)) == sorted(map(_row, old_near)), f"{name}: near seta sa líši"
        # scan ako kedysi pred overením Bet365 z near berie len zisk < main (parita konzumentov)
        to_verify = [x for x in near if x.profit_pct < main_min]
        assert not ({_row(s)[:2] for s in main} & {_row(s)[:2] for s in to_verify}), name
        print(f"find_split {name}: main={len(main)} near={len(near)} OK")

    # Regresia parity line_best pri round_to > 0 (vrátane prípadu z #9 a ArbMemo)
    from .incremental import ArbMemo
    lr_evs = _line_round_parity_events()
    for stake, main_min, near_min, max_profit, round_to in (
        (25.0, 3.5, 1.0, float("inf"), 1.0),
        (100.0, 3.5, 1.0, float("inf"), 1.0),
        (25.0, 3.5, 1.0, 4.4, 1.0),
    ):
        old_main = find_surebets(lr_evs, stake, main_min, max_profit, None, round_to, None, now=NOW)
        old_near = find_surebets(lr_evs, stake, near_min, max_profit, None, 0, None, now=NOW)
        eng = ArbMemo()
        for label, kw in (("direct", {}), ("memo-cold", {"engine": eng}), ("memo-warm", {"engine": eng})):
            main, near = find_split(lr_evs, stake, main_min, near_min, max_profit, None, round_to, None,
                                    now=NOW, **kw)
            assert sorted(map(_row, main)) == sorted(map(_row, old_main)), (label, stake, main, old_main)
            assert sorted(map(_row, near)) == sorted(map(_row, old_near)), (label, stake, near, old_near)
            if kw:
                eng.sweep()


if __name__ == "__main__":
    run()
