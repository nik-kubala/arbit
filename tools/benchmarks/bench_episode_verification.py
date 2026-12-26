"""Offline meranie výpočtu a celého zápisu jednej syntetickej epizódy.

Z prázdneho dočasného adresára spusti ten istý súbor s PYTHONPATH nastaveným
postupne na základnú a upravenú verziu: python3.13 /cesta/bench_episode_verification.py
Časy sú mediány 11 vzoriek po 2 zahrievacích. Príprava, obnova vstupu a kontrola
výsledku sú mimo merania. Nejde o odhad početnosti epizód v produkcii.
"""
from contextlib import closing
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from surebet.inspector.arb_history import ArbHistory, _compute_episode_verification


def _record(i, mixed):
    # 5 s medzi zmenami. V zmiešanom behu každá ôsma zmena ruší overenie,
    # každá 64. nasleduje po výpadku dlhšom ako TTL.
    at = 100 + 5 * i + (40 * (i // 64) if mixed else 0)
    phase = i % 8 if mixed else 0
    profit = 4.0 + (i % 2) * 0.1
    rec = dict(key="synthetic", market="h2h", active_since=100, last_seen=at, profit=profit,
               event=dict(sport="soccer", home="A", away="B"), live=mixed,
               settlement="verified", identity_verified=phase != 7,
               publication_verified=phase < 5 if phase != 6 else None,
               legs=[dict(bookmaker=book, source="live" if mixed else "prematch", outcome=side,
                          fixture="f", market_id="m", selection_id=side, price=price)
                     for book, side, price in (("x", "home", 2.08), ("y", "away", 2.09))])
    if phase < 3 or phase == 7:
        rec["revalidation"] = dict(status="invalidated" if phase == 7 else "confirmed",
                                   completed_at=at, confirmed_profit=profit)
    return rec


def _measure(seed, target, rec, count):
    writes, computes = [], []
    batch = [("A", "run", rec, {})]
    for _ in range(13):
        seed._con.backup(target._con)
        start = perf_counter_ns()
        applied = target.write(batch)
        writes.append(perf_counter_ns() - start)
        if not applied:
            raise RuntimeError("Zápis sa neaplikoval")
        rows = target._con.execute(
            "SELECT at, kind, state, profit, verified, reval_status, reval_profit, reval_at,"
            " publication_verified, identity_verified FROM transitions ORDER BY at, id"
        ).fetchall()
        if len(rows) != count:
            raise RuntimeError(f"Očakávaných {count} prechodov, nájdených {len(rows)}")
        args = (rec.get("state", "active"), 100, rec["last_seen"], rec.get("invalid_at"),
                rec["live"], rec["profit"], rows)
        start = perf_counter_ns()
        result = _compute_episode_verification(*args, settlement_verified=True)
        computes.append(perf_counter_ns() - start)
        stored = target._con.execute(
            "SELECT was_verified, valid_verification_sec, confirmed_at FROM episodes"
        ).fetchone()
        if result != stored:
            raise RuntimeError("Nezhoda uložených intervalov")
    print(f"{count:4d}  {median(computes[2:]) / 1e6:9.5f}  {median(writes[2:]) / 1e6:9.5f}  {result}")


def main():
    print("workload          rows    calc_ms   write_ms  verification")
    for mixed, n in ((False, 1), (False, 21), (False, 101), (False, 501), (False, 1001), (True, 1001)):
        with TemporaryDirectory() as tmp, closing(ArbHistory(str(Path(tmp) / "seed.db"))) as seed, \
                closing(ArbHistory(str(Path(tmp) / "target.db"))) as target:
            if target._con.execute("PRAGMA journal_mode").fetchone() != ("wal",):
                raise RuntimeError("WAL nie je aktívny")
            seed.write([("A", "run", _record(i, mixed), {}) for i in range(n)])
            stable = _record(n - 1, mixed)
            stable["last_seen"] += 1
            if n == 1:  # 1000 opakovaní bez významnej zmeny
                seed.write([("A", "run", stable, {})] * 1000)
            changed = _record(n, mixed)
            cases = [("dedup", stable, n), ("append", changed, n + 1)]
            if n == 1001:
                cases.append(("interrupt", dict(stable, state="interrupted", invalid_at=stable["last_seen"]), n + 1))
            for name, rec, count in cases:
                print(f"{'mixed' if mixed else 'steady'} {name:9s}", end=" ")
                _measure(seed, target, rec, count)


if __name__ == "__main__":
    main()
