"""Dôkaz publikácie na výberoch Synottip (R39): `mapping.prematch` pečiatkuje
`Selection.extra["confirmed_at"]` časom capture len pre presný natívny OPEN výber s cenou;
LIVE mapping pečiatku nedáva. Pečiatka prežije kontraktný drôt a je zhodná s časom potvrdenia trhu."""
from __future__ import annotations

import gzip
import json
from copy import deepcopy

from ...ingestion.adapter import BatchBuilder, Item
from ...ingestion.contract import OPEN, Fixture, Health, from_json, market_confirmed_at, to_json
from ..tipos.api import decode, walk
from . import INFO, mapping
from .tests import FIX

PROBE = "probe_ext_3966550"      # Futbal, Deportes Concepcion - Universidad de Chile (72/72)


def _event():
    with gzip.open(FIX / f"{PROBE}.json.gz") as f:
        rec = json.loads(f.read())
    (path, event), = walk(decode(rec["response"], "Ext")["Event"]["EventTree"])
    return rec, path, event


def _map(at: float, event, path, sport: str = "Futbal") -> Fixture:
    return mapping.prematch(sport, path, event, confirmed_at=at, max_age=360.0, complete=True)


def _open(fx: Fixture):
    return [(m, s) for m in fx.markets for s in m.selections if s.status == OPEN and s.price is not None]


def _first_odd(event):
    """Prvý natívny kurz, ktorý sa namapuje na OPEN výber s cenou: (detail, odd)."""
    for group in event.get("GameGroups") or ():
        for game in group.get("Games") or ():
            for detail in game.get("Details") or ():
                for odd in detail.get("OddsList") or ():
                    rate, state = odd.get("Rate"), odd.get("State")
                    if (isinstance(rate, (int, float)) and not isinstance(rate, bool) and rate > 1
                            and state in (None, 0, 2) and mapping._clean_id(odd.get("TipID")) is not None):
                        return detail, odd
    raise AssertionError("záznam nemá OPEN kurz")


def test_prematch_stamps_exact_open_selections_at_capture():
    rec, path, event = _event()
    t = rec["t"]
    fx = _map(t, event, path)
    assert fx.complete, "probe je úplný detail"
    open_sels = _open(fx)
    assert open_sels, "probe má OPEN výbery s cenou"
    for m, s in open_sels:
        assert s.extra.get("confirmed_at") == t, (m.id, s.id, s.extra)
        assert market_confirmed_at(fx, m, strict=True)[0] == t, (m.id, "trh a výber sa rozchádzajú")
    for m in fx.markets:
        for s in m.selections:
            if s.status != OPEN or s.price is None:
                assert "confirmed_at" not in s.extra, (m.id, s.id, s.extra)


def test_stamp_survives_contract_wire():
    rec, path, event = _event()
    t = rec["t"]
    fx = _map(t, event, path)
    builder = BatchBuilder(INFO.bookmaker, "prematch", lambda: t)
    batch = builder.build([Item.of(fx)], Health(True, "ok", (), 7200.0))
    (back,) = from_json(to_json(batch)).fixtures
    assert _open(back), "drôt zachoval OPEN výbery"
    for m, s in _open(back):
        assert s.extra.get("confirmed_at") == t, (m.id, s.id, s.extra)
        assert market_confirmed_at(back, m, strict=True)[0] == s.extra["confirmed_at"], m.id


def test_live_mapping_carries_no_evidence():
    rec, path, event = _event()
    t = rec["t"]
    live_event = {"ID": event.get("Id"), "Name": event.get("Name"), "GameGroups": event.get("GameGroups")}
    fx = mapping.live("Futbal", path, live_event, confirmed_at=t, max_age=60.0, complete=True)
    assert fx.live and _open(fx), "LIVE mapping má OPEN výbery s cenou"
    assert all("confirmed_at" not in s.extra for m in fx.markets for s in m.selections)


def test_observation_boundary_times_no_clock_no_revival():
    rec, path, event = _event()
    t = rec["t"]
    full = _map(t, event, path)
    # nezmenené znovupozorovanie neskôr: pečiatka je čas TOHO capture, nie «teraz»
    later = _map(t + 60, event, path)
    for m, s in _open(later):
        assert s.extra.get("confirmed_at") == t + 60, (m.id, s.id)
    # čiastočný capture: pečiatku dostanú len trhy, ktoré v ňom naozaj sú
    partial = deepcopy(event)
    partial["GameGroups"] = partial["GameGroups"][:1]
    fx_partial = _map(t + 60, partial, path)
    assert 0 < len(fx_partial.markets) < len(full.markets)
    for m, s in _open(fx_partial):
        assert s.extra.get("confirmed_at") == t + 60, (m.id, s.id)
    # oneskorený starý capture: pečiatka ostáva jeho vlastný čas (žiadna revitalizácia)
    old = _map(t - 60, event, path)
    for m, s in _open(old):
        assert s.extra.get("confirmed_at") == t - 60, (m.id, s.id)
    # repriced: zmenený kurz dostane čas nového capture
    changed = deepcopy(event)
    detail, odd = _first_odd(changed)
    odd["Rate"] = float(odd["Rate"]) + 0.5
    repriced = _map(t + 120, changed, path)
    market = next(m for m in repriced.markets if m.id == mapping._clean_id(detail.get("ID")))
    sel = next(s for s in market.selections if s.id == mapping._clean_id(odd.get("TipID")))
    assert sel.price == round(float(odd["Rate"]), 3), (sel.price, odd["Rate"])
    assert sel.extra.get("confirmed_at") == t + 120, sel.extra
    # suspended: State 3 -> bez dôkazu
    suspended = deepcopy(event)
    detail2, odd2 = _first_odd(suspended)
    odd2["State"] = 3
    fx_susp = _map(t + 180, suspended, path)
    market2 = next(m for m in fx_susp.markets if m.id == mapping._clean_id(detail2.get("ID")))
    sel2 = next(s for s in market2.selections if s.id == mapping._clean_id(odd2.get("TipID")))
    assert sel2.status == "suspended" and "confirmed_at" not in sel2.extra, sel2.extra


def run():
    test_prematch_stamps_exact_open_selections_at_capture()
    test_stamp_survives_contract_wire()
    test_live_mapping_carries_no_evidence()
    test_observation_boundary_times_no_clock_no_revival()
    print("synottip selection evidence: OK – 4 testy")


if __name__ == "__main__":
    run()
