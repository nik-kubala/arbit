"""Záznamy, retencia ponúk a skutočná arbitráž cez ingestion.testkit."""
from __future__ import annotations

from datetime import datetime, timezone
import re
import time

from ...ingestion import bridge, testkit
from ...ingestion.contract import Fixture
from ...ingestion.store import OddsStore
from .hub_source import _body
from .mapping import map_snapshot
from .tests_hub import setup, confirm
from .tests_mapping import FIX, load, response
from .zap import ZapStream

CAPTURES = ("live", "hockey-live", "prematch", "hockey-catalogue")


def recorded() -> list[tuple[str, list[Fixture]]]:
    rows = []
    for name in CAPTURES:
        seen, streams = set(), {}
        for index, record in enumerate(load(name)):
            if record["type"] == "http":
                token = (record["path"], record["data"])
                if token in seen:
                    continue
                seen.add(token)
                fixtures = map_snapshot(record["data"], record["at"], path=record["path"])
                if fixtures:
                    rows.append((f"{name}:http:{index}:{record['path'].rsplit('/', 1)[-1]}", fixtures))
            elif record["type"] == "ws_open":
                streams[record["socket"]] = ZapStream()
            elif record["type"] == "ws":
                streams.setdefault(record["socket"], ZapStream()).receive(record["data"], record["at"])
        for socket, stream in streams.items():
            for topic, snapshot in stream.snapshots.items():
                fixtures = map_snapshot(_body(snapshot.records), snapshot.confirmed_at, transport="ws")
                if fixtures:
                    rows.append((f"{name}:ws:{socket}:{topic}", fixtures))
    return rows


def test_recorded_contract_and_native_offer_retention():
    rows = recorded()
    problems = testkit.recorded_problems(rows)
    assert not problems, problems[:10]
    for name in CAPTURES:
        for record in load(name):
            if record["type"] != "http":
                continue
            expected = set()
            for kind, attrs in re.findall(r"(?:^|\|)(PA|CO);([^|]*)", record["data"]):
                fields = dict(part.split("=", 1) for part in attrs.split(";") if "=" in part)
                ident = fields.get("BI") if kind == "CO" else fields.get("ID")
                if fields.get("OD") and ident:
                    expected.add((kind, ident))
            fixtures = map_snapshot(record["data"], record["at"], path=record["path"])
            native = [s.extra.get("native", {}) for f in fixtures for m in f.markets for s in m.selections]
            actual = {("PA", row["ID"]) if row.get("ID") else ("CO", row.get("BI")) for row in native}
            assert expected <= actual, (name, record["path"], sorted(expected - actual)[:10])


def test_catalogue_declaration_is_not_collected_completeness():
    clock, hub, send = setup()
    catalogue = response("hockey-catalogue", "/competitions")
    send("http", path=catalogue["path"], data=catalogue["data"], request_at=clock.now + 0.05)
    batches = hub.collect()
    assert all(b.coverage.declared["catalogue_entries"] == 33 for b in batches)
    assert all(b.coverage.complete is None and b.coverage.gaps for b in batches)
    store = OddsStore(clock=clock)
    testkit.pump(hub, store)
    assert testkit.prices(store, "Bet365", False, clock()) == {}


def test_real_engine_valid_arbitrage_and_nonstandard_lookalike():
    for nonstandard in (False, True):
        now = time.time()
        future = datetime.fromtimestamp(now + 3600, timezone.utc).strftime("%Y%m%d%H%M%S")
        raw = response("prematch", "/coupon")["data"].replace("20261117194500", future)
        if nonstandard:
            raw = raw.replace("CC=UEFA-NAT-LGE-A", "CC=NONSTANDARD-FORMAT")
        clock, hub, send = setup(now - 2, raw)
        confirm(send)
        store = OddsStore(clock=clock)
        testkit.pump(hub, store)
        events, _ = bridge.export(store, "Bet365", False, clock())
        if nonstandard:
            assert not events
        else:
            other = testkit.rival(events[0], "OtherBook", {"h2h": {"home": 1.1, "draw": 1.1, "away": 1.6}}, updated=now)
            found = testkit.surebets(events, [other])
            assert found and all({leg.bookmaker for leg in sb.legs} == {"Bet365", "OtherBook"} for sb in found)


def run() -> None:
    tests = [fn for name, fn in sorted(globals().items()) if name.startswith("test_")]
    for fn in tests:
        fn()
    print(f"Bet365 adaptér: OK – {len(tests)} testy záznamov, ďalšie regresie v tests_*.py")


if __name__ == "__main__":
    run()
