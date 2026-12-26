"""Offline: Tracker.page + telo /api/feed v bajtoch, bez siete a zápisu v pozadí.

Z prázdneho dočasného adresára s PYTHONPATH=<koreň projektu>:
python -m tools.benchmarks.bench_history_page
Na porovnanie spusti ten istý súbor priamo s PYTHONPATH=<koreň druhej revízie>
a --expect-sha256 <odtlačok prvého behu>. Časy v ms, 3 zahriatia, 21 meraní.
"""
import argparse
import hashlib
import json
import math
import statistics
import tempfile
import time
from contextlib import closing
from pathlib import Path

from surebet.inspector.history import History
from surebet.inspector.tests import _Clock, _fx, _x12
from surebet.inspector.tracker import Tracker

CASES = {
    "one": (None, 1, {}),
    "default": (None, 200, {}),
    "legacy": (None, 300, {}),
    "dense": (None, 200, {"live": True}),
    "sparse": (None, 200, {"fixture": "1"}),
    "absent": (None, 200, {"fixture": "absent"}),
    "older": (601, 200, {}),
}


def _body(tracker, before, limit, filters):
    rows = tracker.page(before, limit, **filters)
    head = json.dumps({"epoch": tracker.epoch, "seq": tracker.seq})[:-1]
    return (head + ',"entries":[' + ",".join(rows) + "]}").encode()


def _measure(tracker, case):
    expected = _body(tracker, *case)
    for _ in range(2):
        assert _body(tracker, *case) == expected
    ms = []
    for _ in range(21):
        start = time.perf_counter_ns()
        body = _body(tracker, *case)
        ms.append((time.perf_counter_ns() - start) / 1e6)
        assert body == expected
    return expected, statistics.median(ms), sorted(ms)[math.ceil(len(ms) * 0.95) - 1]


def run(history):
    clock = _Clock()
    history.epoch = "000000000001"
    tracker = Tracker(history, clock)
    market = _x12(2.0, 3.0, 4.0)
    fixtures = [_fx(str(i), [market], clock(), live=i % 2 == 0) for i in range(1000)]

    def append_until(seq):
        with tracker.lock:
            while tracker.seq < seq:
                if tracker.seq % 101 == 0:
                    tracker._emit("src_resync", clock(), "Synthetic", "prematch", msg="Resync")
                else:
                    fx = fixtures[tracker.seq % len(fixtures)]
                    tracker._emit("price_up", clock(), "Synthetic", "prematch", fx, market,
                                  market.selections[0], 1.9, 2.0)

    append_until(600)
    written = history.flush()
    assert written == 600
    digest = hashlib.sha256()
    print("pending case bytes median_ms p95_ms")
    for pending in (0, 20, 300, 1000, 5000, 16000, 100000):
        append_until(600 + pending)
        assert history.queue_view()["pending"] == pending and not history.dropped
        for name, case in CASES.items():
            body, median, p95 = _measure(tracker, case)
            digest.update(body)
            print(pending, name, len(body), f"{median:.6f}", f"{p95:.6f}")
    return digest.hexdigest()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expect-sha256")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp, closing(History(str(Path(tmp) / "synthetic.sqlite"),
                                                             min_free_mb=0)) as history:
        actual = run(history)
    print("sha256", actual)
    if args.expect_sha256 is not None and actual != args.expect_sha256:
        raise SystemExit("Nezhodné telá odpovedí /api/feed")
