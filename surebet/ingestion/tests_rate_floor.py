"""Deterministický replay: 0,25 req/s, lacné kategórie a pomalé udalosti."""
from .transport.rate import AdaptiveRate


def run():
    now = [1000.]
    rate = AdaptiveRate('tipos', 'prematch', 1., initial_rps=1., clock=lambda: now[0])
    for _ in range(3):
        now[0] += 1
        rate.observe(now[0] - .1, 'transient', 'refresh')
        rate.note_pause(now[0] + 30)
        now[0] += 30
    assert rate.current == .75 and rate.adjustments[-1]['reason'] == 'transient_errors'
    now = [1000.]
    rate = AdaptiveRate('tipos', 'prematch', 1., initial_rps=1., window_sec=120., clock=lambda: now[0])
    rate.current, rate.baseline, rate.strikes = .25, 300., 7
    for _ in range(24):
        now[0] += 5.
        rate.observe(now[0] - 5, 'ok', 'refresh')
    assert rate.paused() and rate.backoff == now[0] + 300
    now[0] = rate.backoff + 4
    rate.observe(now[0] - .26, 'ok', 'refresh')
    assert rate.stats()['utilization'] == 1
    assert abs(rate.stats()['latency_ms']['p95'] - 260) < .001
    for source, lane, current, bad in (
        ('tipos', 'prematch', .25, None), ('tipos', 'prematch', .5, None),
        ('tipos', 'live', .25, None), ('other', 'prematch', .25, None),
        *(('tipos', 'prematch', .25, outcome) for outcome in ('invalid', 'restricted', 'transient')),
    ):
        now = [1000.]
        rate = AdaptiveRate(source, lane, 1., initial_rps=1., window_sec=120., clock=lambda: now[0])
        rate.current, rate.baseline, rate.strikes = current, 299., 7
        hold = (source, lane, current, bad) == ('tipos', 'prematch', .25, None)
        for _ in range(4 if hold else 1):
            for i in range(30):
                now[0] += 4.
                rate.observe(now[0] - (.072 if i % 10 == 0 else 1.527), bad if bad and i == 1 else 'ok', 'refresh')
            assert abs(rate._last_window['latency_ms']['p95'] - 1527) < .001
            if hold:
                assert not rate.paused() and rate.current == .25
                assert rate.baseline > 299
            else:
                assert rate.paused() and rate.backoff == now[0] + 300 and rate.adjustments[-1]['reason'] == 'latency'
        if hold:
            for _ in range(30):
                now[0] += 4.
                rate.observe(now[0] - 1.527, 'ok', 'refresh', demand=True)
            assert rate.current > .25 and rate.adjustments[-1]['reason'] == 'healthy_recovery'
            rate.observe(now[0] - .1, 'transient', 'refresh', retry=420.)
            assert rate.paused() and rate.backoff == now[0] + 420 and rate.adjustments[-1]['reason'] == 'retry_after'
            now[0] = rate.backoff
            for _ in range(30):
                now[0] += 4.
                rate.observe(now[0] - .072, 'ok', 'refresh', demand=True)
            assert not rate.paused() and rate.current > .25 and rate.adjustments[-1]['reason'] == 'healthy_recovery'
    print('AdaptiveRate: floor, above floor, mixed/error, Retry-After, recovery, isolation OK')


if __name__ == '__main__':
    run()
