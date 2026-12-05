"""Offline regresie replay evaluátora (`replay_eval.py`) – bez siete, bez pristupu k archívum mimo repo.

Spúšťa ich `python -m surebet.tests` (registry nájde `tests_*.py` s `run()`) aj samostatne
`python -m surebet.bookmakers.tipsport.tests_replay`. Fixtures sú orezané kópie sanitizovaných
záznamov z `surebet-scanner-evidence/tipsport-batch-rest-20261116-154531` (pôvod a pravidlá orezania:
`fixtures/replay/provenance.json`). Čísla asertov vychádzajú z offline prepočtu plného archívu,
nie z tipovania.
"""
from __future__ import annotations

import json
from pathlib import Path

FIX = Path(__file__).resolve().parent / "fixtures" / "replay"

from .replay_eval import (  # noqa: E402
    KIND_COMPETITION,
    KIND_DETAIL,
    KIND_OFFER,
    KIND_MATCHES,
    aggregate_report,
    comp_cells,
    compare_pair,
    load_artifact,
    KIND_TOP,
    offer_cells,
    detail_cells,
)

def _load(name: str):
    return load_artifact(FIX / name)


def test_replay_load_and_classify_real_shapes():
    detail = _load("detail_control_8485447.trim.json")
    assert detail.kind == KIND_DETAIL and detail.fixture_ids == {8485447}
    assert detail.endpoint.endswith("/rest/offer/v3/matches/8485447")
    assert detail.received_at and detail.captured_window
    assert detail.bytes_wire is None, "probe archív je parsed JSON – wire bajty sú nedostupné, nie nula"
    assert detail.bytes_decoded > 0 and detail.provenance["source_format"] == "bridge_probe_json"

    view = _load("offer_view_asian_total_25.trim.json")
    assert view.kind == KIND_OFFER and view.endpoint.endswith("/rest/offer/v2/offer")
    assert view.endpoint_version == "v2/offer", "v2 sa nesmie ticho považovať za v3"
    assert view.requested_views == ["ASIAN_TOTAL_25"]
    assert len(view.fixture_ids) == 3, "orezaný fixture drží 3 zápasy (plný záznam mal 18)"

    synthetic = load_artifact(FIX / "synthetic_v3_offer_shape.json")
    assert synthetic.kind == KIND_OFFER and synthetic.endpoint_version == "v3/offer"
    assert synthetic.synthetic, "syntetická schéma sa nesmie vydávať za záznam skutočnej odpovede"


def test_replay_detail_cells_match_known_counts():
    detail = _load("detail_control_8485447.trim.json")
    cells, _mid = detail_cells(detail.body)
    # plný archivový detail probe-19: 413 buniek / 131 udalostí / 40 tabuliek (REPORT-live.md sekcia B)
    assert len(cells) == 413 and len({key[1] for key in cells}) == 131
    priced = [c for c in cells.values() if c["active"] and isinstance(c["odd"], (int, float))]
    assert len(priced) == 410
    # handicapová bunka je v detaile aj v pohľade s rovnakými natívnymi ID (dôkaz stability identity)
    key = (8485447, 2296183738, 2768162781)
    assert key in cells and cells[key]["odd"] == 2.25 and cells[key]["table"] == "Handicap v zápase"


def test_replay_offer_cells_carry_tab_context():
    view = _load("offer_view_asian_total_25.trim.json")
    cells = offer_cells(view.body)
    mine = {k: v for k, v in cells.items() if k[0] == 8485447}
    assert len(mine) == 2, "jedna čiara = dva výbery pre kontrolný zápas"
    assert all(v["view"] == "ASIAN_TOTAL_25" for v in mine.values())
    # prázdne taby musia zostať v orezanom tele – discriminator schémy
    ss = view.body["offerSuperSports"][0]
    tab_names = [tab.get("matchView") for tab in ss["tabs"]]
    assert "WINNER_WHOLE_MATCH" in tab_names and len(ss["tabs"]) > 3, \
        "orezanie nesmie zahodiť prázdne taby ani subTabs štruktúru"


def test_replay_compare_pair_exact_agreement():
    detail = _load("detail_control_8485447.trim.json")
    view = _load("offer_view_asian_total_25.trim.json")
    rep = compare_pair(view, detail)
    assert rep["fixture"] == 8485447
    assert rep["view_cells"] == 2 and rep["common"] == 2 and rep["view_only"] == 0
    assert rep["odd_equal"] == 2 and rep["odd_diff"] == 0 and rep["odds_comparable"] is True
    assert rep["validated_view_events"] == 1
    # rovnaké natívne ID = rovnaká kontraktová identita; o časovej zhode rozhoduje až okno
    assert rep["comparison_type"] == "native_identity_exact"


def test_replay_compare_rejects_different_fixture():
    detail = _load("detail_control_8485447.trim.json")
    view = _load("offer_view_asian_total_25.trim.json")
    other = load_artifact(FIX / "synthetic_detail_other_fixture.json")
    rep = compare_pair(view, other)
    assert rep["status"] == "no_shared_fixture" and detail is not None


def test_replay_drift_between_repeated_details_zero_in_archive():
    early = _load("detail_probe_8485447_early.trim.json")
    late = _load("detail_control_8485447.trim.json")
    rep = compare_pair(early, late)
    assert rep["comparison_type"] == "repeated_same_endpoint"
    assert rep["odd_diff"] == 0 and rep["common"] == 413, \
        "v archíve sa za 558 s nezmenila žiadna cena – drift metrika je slepá v tomto okne"


def test_replay_aggregate_report_counts_and_notes():
    paths = sorted(FIX.glob("*.trim.json")) + [FIX / "synthetic_v3_offer_shape.json"]
    rep = aggregate_report(paths)
    kinds = {a["label"]: a["kind"] for a in rep["inventory"]}
    assert any(a["kind"] == KIND_OFFER and a["endpoint_version"] == "v2/offer"
               for a in rep["inventory"])
    notes = rep["unavailable"]
    assert any("v3/offer" in n for n in notes), "chýbajúci v3/offer archív musí byť vždy pomenovaný"
    assert any("wire" in n.lower() for n in notes), "wire bajty bez HAR sú nedostupné, nie odhadované"
    eff = rep["efficiency"]
    row = next(r for r in eff["per_artifact"] if "asian_total_25" in r["label"])
    assert row["bytes_wire"] is None and row["bytes_decoded"] == reser_bytes_of(FIX / "offer_view_asian_total_25.trim.json")
    # syntetický vstup je vykázaný ako syntetický a nevstupuje do porovnaní ako reálny v3
    assert any(a.get("synthetic") for a in rep["inventory"])
    assert rep["pairs"], "aspoň jedno spárované porovnanie"
    pair = next(p for p in rep["pairs"]
                if ("asian_total_25" in p["a"] or "asian_total_25" in p["b"])
                and p["comparison_type"] == "native_identity_exact"
                and KIND_DETAIL in (p["a_kind"], p["b_kind"]))
    assert pair["odd_equal"] == pair["common"] and pair["common"] == 2
    # pohľad × v3 súťažný strom: spoločný zápas, ale žiadne spoločné natívne ID výberov – kríž
    # zoznamových endpointov sa nedá zneužiť ako náhrada detailu
    zero = next(p for p in rep["pairs"]
                if ("asian_total_25" in p["a"] or "asian_total_25" in p["b"])
                and KIND_COMPETITION in (p["a_kind"], p["b_kind"]))
    assert zero["common"] == 0


def test_replay_competition_tree_is_own_kind_not_confused():
    comp = _load("competition_3108_matches.trim.json")
    assert comp.kind == KIND_COMPETITION
    assert comp.endpoint_version == "v3/competitions"
    assert len(comp.fixture_ids) == 3, "orezaný fixture drží 3 zápasy (plný záznam mal 26)"
    cells = comp_cells(comp.body)
    mine = {k: v for k, v in cells.items() if k[0] == 8485447}
    # v3 súťažný strom nesie len default riadok víťaza (zhodný s detailom 1.51), nie tabuľky
    assert len(mine) == 5 and any(v["odd"] == 1.51 for v in mine.values())
    detail = _load("detail_control_8485447.trim.json")
    rep = compare_pair(comp, detail)
    assert rep["common"] == 5 and rep["odd_equal"] == 5 and rep["odd_diff"] == 0
    assert rep["comparison_type"] == "native_identity_exact", \
        "v3 súťažný strom ≠ v3 detail: kríž sa meria iba cez zhodu natívnych ID"


def test_replay_coverage_summary_marks_exactly_what_listings_validate():
    paths = sorted(FIX.glob("*.trim.json")) + [FIX / "synthetic_v3_offer_shape.json"]
    rep = aggregate_report(paths)
    row = next(r for r in rep["coverage"] if r["detail"] == "control-8485447")
    # orezané fixtures: 2 bunky z pohľadu + 5 zo súťažného stromu (prekryté default riadkom)
    assert row["validated_cells"] == 7 and row["detail_cells"] == 413
    assert row["validated_events"] == 3, "winner (2 eventId) + asian total 2.5 (1 eventId)"
    assert row["listing_artifacts"] == 3 and row["max_skew_s"] is not None
    # syntetický v3/offer sa do validácie nezapočítava
    assert all("synthetic" not in (r.get("detail") or "") for r in rep["coverage"])



def test_replay_cdp_capture_format_reads_url_method_and_ms_times():
    capture = {
        "body": {"match": {"id": 9555999, "superSportId": 16,
                           "eventTables": [{"id": "t1", "name": "Výsledok zápasu", "boxes": [
                               {"id": "b1", "cells": [
                                   {"id": 11, "eventId": 101, "name": "Domáci", "active": True,
                                    "winning": False, "odd": 1.8, "oppNumber": "1"}]}]}]}},
        "loading_finished_cdp_timestamp": 1.0,
        "received_at_ms": 1794845461752,
        "status": 200,
        "request": {"body": None, "method": "GET", "request_id": "x",
                    "started_wall_time": 1794845461.5,
                    "url": "https://www.tipsport.sk/rest/offer/v3/matches/9555999?fromResults=false"},
    }
    art = load_artifact(capture)
    assert art.kind == KIND_DETAIL and art.fixture_ids == {9555999}
    assert art.endpoint == "/rest/offer/v3/matches/9555999"
    assert art.endpoint_version == "v3/matches"
    assert art.method == "GET" and art.http_status == 200
    assert art.started_at == 1794845461.5 and abs(art.received_at - 1794845461.752) < 0.001
    assert art.provenance["source_format"] == "cdp_capture_json", \
        "tento formát nie je bridge probe – proveniencia musí byť rozoznateľná"
    assert art.bytes_wire is None


def test_replay_top_matches_is_not_v2_matches():
    """`v1/matches/top` má iný význam (LIVE aj prematch, carousel) než POST `v2/matches` –
    zámieňať ich za jeden endpoint by spárovalo cudzie snímky ako 'drift' toho istého zdroja."""
    top = {
        "path": "/rest/offer/v1/matches/top", "method": "GET", "http_status": 200,
        "body": {"carousel": [], "superSportChips": [], "matches": [
            {"id": 8587191, "inLive": True, "oppRows": [{"oppsTab": [
                {"id": 1, "eventId": 2, "label": "1", "odd": 1.5, "bettingEnabled": True}]}]}]},
    }
    art = load_artifact(top)
    assert art.kind == KIND_TOP and art.endpoint_version == "v1/matches-top"
    batch = {
        "path": "/rest/offer/v2/matches", "method": "POST", "http_status": 200,
        "body": {"matches": [
            {"id": 8587191, "oppRows": [{"oppsTab": [
                {"id": 1, "eventId": 2, "label": "1", "odd": 1.5, "bettingEnabled": True}]}]}]},
    }
    art2 = load_artifact(batch)
    assert art2.kind == KIND_MATCHES and art2.endpoint_version == "v2/matches"
    rep = compare_pair(art, art2)
    assert rep["comparison_type"] == "native_identity_exact", \
        "v1 top × v2 matches je kríž endpointov, nie opakovaná snímka jedného zdroja"
    assert rep["common"] == 1 and rep["odd_equal"] == 1, \
        "rovnaké natívne ID sa ale stále porovnajú – zhoda identity, nie zhoda zdroja"

def reser_bytes_of(path: Path) -> int:
    body = json.loads(path.read_text(encoding="utf-8"))["body"]
    return len(json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def test_replay_wire_bytes_only_from_har():
    har_like = {
        "log": {"entries": [{
            "startedDateTime": "2026-11-05T09:00:00.000+01:00",
            "time": 120.0,
            "request": {"method": "GET", "url": "https://www.tipsport.sk/rest/offer/v3/matches/8424987?fromResults=false", "headers": []},
            "response": {"status": 200, "headers": [{"name": "content-encoding", "value": "gzip"}],
                         "bodySize": -1, "_transferSize": 4246,
                         "content": {"size": 26020, "mimeType": "application/json",
                                     "text": json.dumps({"match": {"id": 8424987, "eventTables": []}})}},
        }]}}
    art = load_artifact(har_like)
    assert art.kind == KIND_DETAIL
    assert art.bytes_wire == 4246, "_transferSize je jediný prijateľný wire údaj"
    assert art.bytes_decoded == 26020
    assert art.encoding == "gzip"
    # hlavičky sa nikdy nekopírujú do artefaktu (žiadne cookies v reporte)
    assert not hasattr(art, "headers") and "headers" not in art.provenance


def run() -> None:
    tests = [(name, fn) for name, fn in sorted(globals().items())
             if name.startswith("test_") and callable(fn)]
    for name, fn in tests:
        fn()
    print(f"tipsport tests_replay: {len(tests)} ok")


if __name__ == "__main__":
    run()
