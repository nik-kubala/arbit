"""Dôkaz publikácie na výberoch Niké (R39): `mapping` pečiatkuje `Selection.extra["confirmed_at"]`
časom capture len pre presný natívny OPEN výber s cenou v PREMATCH, pred akýmkoľvek merge.
Pečiatka cestuje s trhom cez `merge_catalogue`/`merge_markets` a prežije kontraktný drôt."""
from __future__ import annotations

from copy import deepcopy

from ...ingestion.adapter import BatchBuilder, Item
from ...ingestion.contract import (CLOSED, OPEN, SUSPENDED, Fixture, Health, from_json,
                                   market_confirmed_at, to_json)
from . import INFO
from .mapping import merge_catalogue, merge_markets, prematch_fixture
from .tests import AT, load

SLUG = "/futbal"


def _detail(index: int = 0) -> dict:
    return load()["details"][index]


def _map(at: float, detail: dict, *, transport: str = "CDP:detail", complete: bool = True,
         classify: bool = True) -> Fixture:
    return prematch_fixture(detail["sportEvents"][0], detail["bets"], at, SLUG,
                            complete=complete, classify=classify, transport=transport)


def _open(fx: Fixture):
    return [(m, s) for m in fx.markets for s in m.selections if s.status == OPEN and s.price is not None]


def _prices(markets) -> dict:
    return {m.id: tuple((s.id, s.price, s.status) for s in m.selections) for m in markets}


def _first_open_cell(detail: dict):
    """Prvá bunka, ktorá sa namapuje na OPEN výber s cenou (na mutácie stavu/ceny)."""
    for bet in detail["bets"]:
        if str(bet.get("bettingState") or "").lower() != "running":
            continue
        for row in bet.get("selectionGrid") or ():
            if not isinstance(row, list):
                continue
            for cell in row:
                if (isinstance(cell, dict) and cell.get("type") == "selection"
                        and cell.get("enabled") is True and cell.get("locked") is False
                        and isinstance(cell.get("odds"), (int, float)) and not isinstance(cell.get("odds"), bool)):
                    return bet, cell
    raise AssertionError("záznam nemá OPEN bunku s cenou")


def test_capture_time_stamped_only_on_exact_open_selections():
    fx = _map(AT, _detail())
    open_sels = _open(fx)
    assert open_sels, "záznam má OPEN výbery s cenou"
    for m, s in open_sels:
        assert s.extra.get("confirmed_at") == AT, (m.id, s.id, s.extra)
        assert market_confirmed_at(fx, m, strict=True)[0] == AT, (m.id, "trh a výber sa rozchádzajú")
    for m in fx.markets:
        for s in m.selections:
            if s.status != OPEN or s.price is None:
                assert "confirmed_at" not in s.extra, (m.id, s.id, s.extra)


def test_stamp_survives_contract_wire_with_market_equality():
    fx = _map(AT, _detail())
    builder = BatchBuilder(INFO.bookmaker, "prematch", lambda: AT)
    batch = builder.build([Item.of(fx)], Health(True, "ok", (), 7200.0))
    (back,) = from_json(to_json(batch)).fixtures
    assert _open(back), "drôt zachoval OPEN výbery"
    for m, s in _open(back):
        assert s.extra.get("confirmed_at") == AT, (m.id, s.id, s.extra)
        assert market_confirmed_at(back, m, strict=True)[0] == s.extra["confirmed_at"], m.id
    for m in back.markets:
        for s in m.selections:
            if s.status != OPEN or s.price is None:
                assert "confirmed_at" not in s.extra, (m.id, s.id)


def test_unchanged_partial_moves_stamp_with_its_market_only():
    detail = _detail()
    base = _map(AT, detail)
    page = deepcopy(detail)
    page["bets"] = page["bets"][:3]                      # čiastočný zoznam ako produkčný list
    later = _map(AT + 60, page, transport="CDP:list", complete=False, classify=False)
    assert 0 < len(later.markets) < len(base.markets)
    merged = merge_catalogue(base.markets, later.markets)
    times = {m.confirmed_at for m in merged}
    assert AT in times and AT + 60 in times, "partial obnovil len svoje trhy"
    assert _prices(merged) == _prices(base.markets), "nezmenený capture nemení ceny ani stavy"
    for m in merged:
        for s in m.selections:
            if s.status == OPEN and s.price is not None:
                assert s.extra.get("confirmed_at") == m.confirmed_at, (m.id, s.id, m.confirmed_at)


def test_repriced_partial_stamps_new_price_at_its_capture():
    detail = _detail()
    base = _map(AT, detail)
    page = deepcopy(detail)
    page["bets"] = page["bets"][:3]
    bet, cell = _first_open_cell(page)
    cell["odds"] = float(cell["odds"]) + 0.25
    repriced = _map(AT + 120, page, transport="CDP:list", complete=False, classify=False)
    merged = merge_catalogue(base.markets, repriced.markets)
    touched = {str(b["betId"]) for b in page["bets"]}
    found = [(m, s) for m in merged if m.extra.get("bet_id") == str(bet["betId"])
             for s in m.selections if s.price == float(cell["odds"])]
    assert found, "zmenená cena sa dostala do merge"
    m, s = found[0]
    assert s.extra.get("confirmed_at") == AT + 120 == m.confirmed_at, (m.id, s.id, m.confirmed_at)
    for m in merged:
        if m.extra.get("bet_id") in touched:
            continue
        assert m.confirmed_at == AT, (m.id, "nedotknutý trh sa nesmie omladiť")
        for s in m.selections:
            if s.status == OPEN and s.price is not None:
                assert s.extra.get("confirmed_at") == AT, (m.id, s.id)


def test_old_response_never_overrides_newer_evidence():
    detail = _detail()
    new = _map(AT + 120, detail)
    old = _map(AT, detail)                                # oneskorený starý capture
    for merge in (merge_catalogue, merge_markets):
        merged = merge(new.markets, old.markets)
        for m in merged:
            assert m.confirmed_at == AT + 120, (merge.__name__, m.id)
            for s in m.selections:
                if s.status == OPEN and s.price is not None:
                    assert s.extra.get("confirmed_at") == AT + 120, (merge.__name__, m.id, s.id)


def test_suspended_and_live_carry_no_evidence():
    detail = deepcopy(_detail())
    bet, cell = _first_open_cell(detail)
    cell["locked"] = True                                 # OPEN -> SUSPENDED v _selection
    fx = _map(AT, detail)
    market = next(m for m in fx.markets if m.extra.get("bet_id") == str(bet["betId"]))
    sel = next(s for s in market.selections if s.id == str(cell["tip"]))
    assert sel.status == SUSPENDED and "confirmed_at" not in sel.extra, sel.extra
    sibling = next(s for s in market.selections if s is not sel and s.status == OPEN and s.price is not None)
    assert sibling.extra.get("confirmed_at") == AT       # sused z toho istého capture dôkaz má
    live = deepcopy(_detail())
    live["sportEvents"][0]["isLive"] = True
    fx_live = _map(AT, live)
    assert fx_live.status == CLOSED
    assert all("confirmed_at" not in s.extra for m in fx_live.markets for s in m.selections)


def run():
    test_capture_time_stamped_only_on_exact_open_selections()
    test_stamp_survives_contract_wire_with_market_equality()
    test_unchanged_partial_moves_stamp_with_its_market_only()
    test_repriced_partial_stamps_new_price_at_its_capture()
    test_old_response_never_overrides_newer_evidence()
    test_suspended_and_live_carry_no_evidence()
    print("nike selection evidence: OK – 6 testov")


if __name__ == "__main__":
    run()
