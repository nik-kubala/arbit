"""Nezávislý E2E: duplicitná top kombinácia v Inspectore dostane distinct alternatívu
cez bežnú overenú cestu (resolve_verified -> classify -> publication.validate), bez kolízie kľúča."""
from __future__ import annotations

import tempfile
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from .. import config
from ..identity import exact_name
from ..match_store import MatchStore
from .arb import ArbSearch
from .devsource import A, B, Demo, DevSource, _x12
from .tests import _hub

C = "DemoBetC"


def test_duplicate_top_gets_distinct_alternative() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = str(Path(directory) / "registry.sqlite3")
        store = MatchStore(path)
        try:
            for book in (A, B, C):
                store.record_verified_binding("competition", book, "prematch", "soccer",
                                              "demo-liga", "demo-league",
                                              provenance="Offline demo fixture", author="test")
                for name in ("Alfa FC", "Beta United"):
                    native = exact_name(name)
                    store.record_verified_binding("participant", book, "prematch", "soccer",
                                                  native, native, provenance="Offline demo fixture", author="test")
        finally:
            store.close()
        with patch.object(config, "MATCH_STORE_FILE", path):
            dev = DevSource()
            demo = Demo(port=0, events=20)
            state = demo.state(demo.t0)
            fa = [f for f in state[(A, "prematch")][0] if f.id == "A-1001"][0]
            fb = [f for f in state[(B, "prematch")][0] if f.id == "B-77"][0]
            # C: rovnaká hlavička ako A, vlastné ID a ceny; najlepší home je C (2.60),
            # takže top = C home + B draw + B away (duplicitný B) a distinct alt existuje.
            fc = replace(fa, id="C-1", markets=(_x12(2.60, 3.40, 3.95),),
                         confirmed_at=demo.t0, observed_at=demo.t0)
            dev.publish(A, "prematch", [fa])
            dev.publish(B, "prematch", [fb])
            dev.publish(C, "prematch", [fc])
            hub, ep = _hub(time.time, dev, families={A: A, B: B, C: C})
            hub.poll(ep)
            arb = ArbSearch(hub)
            ok, _ = arb.start(min_profit=0.5)
            assert ok
            try:
                arb.run_once()
                opps = arb.state()["opportunities"]
                assert opps, opps
                # originál ostáva nedotknutý: duplicitný top, overený vlastnou validate cestou
                dup = [o for o in opps if len({l["bookmaker"] for l in o["legs"]}) < len(o["legs"])]
                assert dup, [(o["key"], [l["bookmaker"] for l in o["legs"]]) for o in opps]
                assert dup[0].get("identity_verified") and dup[0].get("state") == "active", dup[0]
                legs = {(l["bookmaker"], l["outcome"]): l["price"] for l in dup[0]["legs"]}
                assert legs == {(C, "home"): 2.60, (B, "draw"): 3.70, (B, "away"): 4.60}, legs
                # alternatíva: 3 rôzni bookmakeri, overená, vlastný kľúč
                alts = [o for o in opps if len({l["bookmaker"] for l in o["legs"]}) == 3
                        and o.get("identity_verified") and o.get("state") == "active"]
                assert alts, opps
                alt_legs = {(l["bookmaker"], l["outcome"]): l["price"] for l in alts[0]["legs"]}
                assert alt_legs == {(C, "home"): 2.60, (A, "draw"): 3.60, (B, "away"): 4.60}, alt_legs
                assert len({o["key"] for o in opps}) == len(opps), "kolízia kľúčov"
            finally:
                arb.stop()


def run() -> None:
    test_duplicate_top_gets_distinct_alternative()
    print("tests_alt_duplicate: OK")


if __name__ == "__main__":
    run()
