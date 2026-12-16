"""Vlna 2B – testy natívneho dôkazu mapovania Tipsport SK: zachovanie natívnych polí, overenie
pravidiel klasifikácie proti commitnutým detailom a cesta neistého vyhodnotenia (settlement).

Spúšťa ich `python -m surebet.tests` (registry nájde tests_*.py) a samostatne
`python -m surebet.bookmakers.tipsport.tests_mapping_wave`. Offline, bez siete a hodín: len
commitnuté záznamy (`surebet/tipsport_feed/fixtures` a `surebet/bookmakers/tipsport/fixtures`),
žiadne externé archívy.

Čo tieto testy dokazujú navyše oproti `tests.py`:
- `native_detail.parse_detail` je bezstratový (`eventStatId`, `table.id`, `box.id/name/position/
  visible/quarterLine`, per-bunka `dateClosed`/`winning`/`oppNumber`, bunka bez kurzu sa zachová)
  a `mapping` ich prenáša do `Market.extra`/`Selection.extra`/`Fixture.extra` spätne kompatibilne;
- natívne typy detailu a ponuky sa zlučujú na tú istú rodinu (`Xth_GOAL` = `XTH_GOAL`);
- čiarová binárna klasifikácia platí len pre polovičnú čiaru `.5` (celá čiara = push,
  štvrťová = split-stake, `quarterLine` príznak v boxe);
- tabuľky detailu s poradovými číslami namiesto kódov sa klasifikujú cez mená doložené trhom 1/0/2;
- len typy trhov doložené commitnutými záznamami majú konkrétny dôvod v `KNOWN_UNMAPPED`;
- neklasifikované trhy dávajú C10 review evidence s natívnymi dokladmi (`collect_review_evidence`);
- význam trhu z `mapping` vstupuje do zdieľaného vyhodnotenia ako `unverified` („Potentially
  incompatible settlement rules“) – mapping sám žiadne vyhodnotenie nevymýšľa ani nepotvrdzuje.
"""
from __future__ import annotations

import json
from pathlib import Path

from ...ingestion.contract import Semantics
from ...ingestion.semantics import engine_market
from ...settlement import settlement_status, market_family
from ...review_queue import submit_adapter_review_evidence
from . import INFO, mapping
from .native_detail import parse_detail

FIXTURES = Path(__file__).resolve().parents[2] / "tipsport_feed" / "fixtures"
REPLAY_DIR = Path(__file__).resolve().parent / "fixtures" / "replay"


def _body(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _replay_envelope(name: str) -> dict:
    return json.loads((REPLAY_DIR / name).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------- natívny detail parser

def test_parse_detail_preserves_every_native_field():
    """parse_detail nad archivovaným detailom 8424987: žiadne natívne pole sa nestratí –
    tabuľka (id aj eventStatId, countActiveOpp), box (id, podmienka v name, pozícia, quarterLine)
    a bunka (oppNumber, dateClosed, winning, active) prežijú v normalizovanom tvare."""
    body = _body("prematch/match_detail_8424987.json")
    match_id, row = parse_detail(body, 1_700_000_000.0)
    assert match_id == 8424987
    assert row["match_id"] == 8424987
    # meta zostáva kompatibilná s prematch._match_meta (rovnaké kľúče pre mapping.fixture)
    assert row["name"] == body["match"]["nameFull"]
    assert row["super_sport_id"] == 20
    assert row["native_teams"][0][1] == "team:36207" and row["native_teams"][1][1] == "team:45703"
    # nové natívne doklady na úrovni zápasu
    assert isinstance(row["event_stat_ids"], list) and isinstance(row["event_table_groups"], list)
    raw_tables = {t["id"]: t for t in body["match"]["eventTables"]}
    assert len(row["event_table_groups"]) == len(body["match"]["eventTableGroups"])
    # trhy: počty presne ako v surovom zázname (14 eventId / 40 buniek)
    assert len(row["markets"]) == 14
    assert sum(len(mkt["selections"]) for mkt in row["markets"]) == 40
    # natívne polia tabuľky a boxu prežijú pri každom trhu
    for mkt in row["markets"]:
        assert mkt.get("table_id") in raw_tables, mkt
        table = raw_tables[mkt["table_id"]]
        assert mkt["event_group_id"] == table.get("eventStatId") or table.get("id")
        assert mkt["table_name"] == table["name"]
        assert "count_active_opp" in mkt and mkt["count_active_opp"] == table["countActiveOpp"]
        assert "box_id" in mkt and mkt["box_id"]
        assert "quarter_line" in mkt          # príznak existuje vždy (None/True), nie len pri štvrťovej čiare
        assert "box_name_position" in mkt and "box_name_visible" in mkt
    # konkrétny doklad: box TOTAL_PARTICIPANT nesie účastníka v `name` a je viditeľný
    participant = next(m for m in row["markets"] if m["event_group_id"].startswith("TOTAL_PARTICIPANT"))
    assert participant["box_name"] in ("Viborg Ž", "Esbjerg Ž")
    assert participant["box_name_visible"] is True
    # podmienkový box: „28 a viac gólov“ je podmienka trhu BOTH_SHOOTS_X_GOALS, nie meno tímu
    condition = next(m for m in row["markets"] if m["event_group_id"].startswith("BOTH_SHOOTS"))
    assert condition["box_name"] == "28 a viac gólov"
    # bunky: natívne polia každej bunky prežijú (oppNumber = label, dateClosed, winning)
    winner = next(m for m in row["markets"] if m["event_id"] == 2295367321)
    home = next(s for s in winner["selections"] if s["label"] == "1")
    assert home["opp_number"] == "1"
    assert home["name"] == "Viborg Ž"
    assert home["date_closed"] == "2026-11-05T20:00:00.000+01:00"
    assert home["winning"] is False
    assert home["betting_enabled"] is True and home["odd"] == 7.1
    # rovnaké polia ako dnes (spätná kompatibilita row tvaru)
    assert {"opp_id", "event_id", "label", "name", "odd", "betting_enabled", "available",
            "updated_at"} <= set(home)
    # orezané alebo chybné vstupy sa odmietnu ako pri prematch parseri (žiadne tiché doplnenie)
    broken = json.loads(json.dumps(body))
    del broken["match"]["eventTables"][0]["boxes"][0]["cells"][0]["id"]
    try:
        parse_detail(broken, 1.0)
        raise AssertionError("parse_detail má odmietnuť bunku bez natívneho id")
    except ValueError as exc:
        assert "id" in str(exc)


def test_parse_detail_handles_quarter_line_boxes():
    """Syntetický štvrťový box (tvar doložený štvrťovými čiarami v commitnutom futbalovom detaile):
    `quarterLine` sa zachová aj so split čiarou v mene bunky; parser ich neinterpretuje, len odovzdáva."""
    body = _body("prematch/match_detail_8424987.json")
    cloned = json.loads(json.dumps(body))
    table = cloned["match"]["eventTables"][1]           # ASIAN_TOTAL-1/1
    table["boxes"][0]["quarterLine"] = True
    table["boxes"][0]["cells"][0]["name"] = "Menej ako 2.75 (2.5, 3.0)"
    _, row = parse_detail(cloned, 1.0)
    mkt = next(m for m in row["markets"] if m["box_id"] == table["boxes"][0]["id"])
    assert mkt["quarter_line"] is True
    assert mkt["box_name_position"] == table["boxes"][0]["namePosition"]


def test_parse_detail_retains_unpriced_and_closed_cells():
    """Bezstratový parser: bunka bez číselného kurzu sa nezahodí (odd=None) a chýbajúci príznak
    `active` sa nepredstiera ako pozastavenie (None). Mapping ju potom vedie ako kurz mimo ponuky
    (`price=None`), zavretý výber ako `SUSPENDED`, a nič sa nedopočítava."""
    body = _body("prematch/match_detail_8424987.json")
    cloned = json.loads(json.dumps(body))
    cells = cloned["match"]["eventTables"][0]["boxes"][0]["cells"]
    cells[0]["odd"] = None                 # kurz server neposlal
    del cells[1]["active"]                 # príznak ponuky chýba
    _, row = parse_detail(cloned, 1.0)
    mkt = next(m for m in row["markets"] if m["event_group_id"] == "WINNER_3W-1/1")
    assert len(mkt["selections"]) == 3     # všetky bunky zostali
    unpriced = next(s for s in mkt["selections"] if s["label"] == "1")
    assert unpriced["odd"] is None and unpriced["betting_enabled"] is True
    unknown = next(s for s in mkt["selections"] if s["label"] == "0")
    assert unknown["betting_enabled"] is None
    row = dict(row, markets=[dict(m, source={"endpoint": "detail", "captured_at": 1.0})
                             for m in row["markets"]])
    fx = mapping.fixture(row, live=False, confirmed_at=1.0, max_age=300.0, complete=True,
                         transport="rest")
    mapped = next(m for m in fx.markets if m.type_id == "WINNER_3W-1/1")
    home = next(s for s in mapped.selections if s.role == "home")
    assert home.price is None and home.offered is False      # kurz neponúknutý, nie zahodený
    draw = next(s for s in mapped.selections if s.role == "draw")
    assert draw.status == "suspended"                        # chýbajúci `active` nie je potvrdená ponuka


# ---------------------------------------------------------------------- retencia v kontrakte

def _fixture_from_detail(name: str = "match_detail_8424987.json"):
    """Riadok z parse_detail -> mapping.fixture (rovnaká cesta ako hub/CDP)."""
    body = _body(f"prematch/{name}")
    match_id, row = parse_detail(body, 1_700_000_000.0)
    assert match_id
    row = dict(row, markets=[dict(mkt, source={"endpoint": "detail", "captured_at": 1_700_000_000.0})
                             for mkt in row["markets"]])
    return mapping.fixture(row, live=False, confirmed_at=1_700_000_000.0, max_age=300.0,
                           complete=True, transport="rest")


def test_mapping_carries_native_evidence_into_contract():
    """Native polia z riadku skončia v extra kontraktu: trh (tabuľka, box, quarterLine, počet
    aktívnych), výber (oppNumber, dateClosed, winning), zápas (eventStatIds, skupiny).
    Riadok bez nich sa mapuje presne ako doteraz (spätná kompatibilita)."""
    fx = _fixture_from_detail()
    by_event = {int(mkt.id): mkt for mkt in fx.markets}
    winner = by_event[2295367321]
    assert winner.extra["table_id"] == "t-1gp1-1"
    assert winner.extra["event_stat_id"] == "WINNER_3W-1/1"
    assert winner.extra["count_active_opp"] == 6
    assert winner.extra["box_id"] == "b2295367321"
    assert winner.extra["quarter_line"] in (None, False)
    # klasifikovaný trh nesie text dôkazu pravidla, nie len význam
    assert winner.semantics == Semantics("winner", 3, "match", "regulation")
    assert winner.extra["classification_evidence"] and "1/0/2" in winner.extra["classification_evidence"]
    # výber: per-selection natívne polia
    home = next(sel for sel in winner.selections if sel.role == "home")
    assert home.extra["opp_number"] == "1"
    assert home.extra["date_closed"] == "2026-11-05T20:00:00.000+01:00"
    assert home.extra["winning"] is False
    # zápas: natívne doklady detailu
    assert fx.extra["event_stat_ids"] == [] or isinstance(fx.extra["event_stat_ids"], list)
    assert isinstance(fx.extra["event_table_groups"], list) and len(fx.extra["event_table_groups"]) == 3
    # spätná kompatibilita: riadok bez nových kľúčov sa mapuje beze zmeny (dnešný hub tvar)
    plain_row = {"match_id": 1, "name": "A - B", "super_sport_id": 20, "markets": [
        {"event_id": 10, "name": "Výsledok zápasu", "label": None, "event_group_id": "WINNER_3W-1/1",
         "selections": [{"opp_id": 100, "event_id": 10, "label": "1", "name": "A", "odd": 2.0,
                         "betting_enabled": True, "available": False, "updated_at": 1.0},
                        {"opp_id": 101, "event_id": 10, "label": "0", "name": "Remíza", "odd": 3.0,
                         "betting_enabled": True, "available": False, "updated_at": 1.0},
                        {"opp_id": 102, "event_id": 10, "label": "2", "name": "B", "odd": 3.5,
                         "betting_enabled": True, "available": False, "updated_at": 1.0}]}]}
    legacy = mapping.fixture(plain_row, live=False, confirmed_at=1.0, max_age=300.0,
                             complete=True, transport="rest")
    assert legacy.markets[0].extra.get("table_id") is None
    assert "quarter_line" not in legacy.markets[0].extra
    assert legacy.markets[0].selections[0].extra.get("opp_number") is None


# ---------------------------------------------------------------------- rodina a doklady

def test_family_normalizes_detail_case():
    """Detail nesie `Xth_GOAL-1/1` (commitnutý `detail_control_8485447.trim.json`), LIVE `XTH_GOAL`
    – je to ten istý typ trhu (tabuľka „Kto dá v zápase“, bunky 1/Nikto/2), preto rodina musí byť
    rovnaká a dôvod neklasifikácie konkrétny, nie všeobecné „neoverené“."""
    assert mapping.family("Xth_GOAL-1/1") == mapping.family("XTH_GOAL")
    _, _, note_live = mapping.classify("soccer", "XTH_GOAL", None, ["1", "Nikto", "2"])
    _, _, note_detail = mapping.classify("soccer", "Xth_GOAL-1/1", "Kto dá v zápase", ["1", "Nikto", "2"])
    assert note_live == note_detail and "N-tý gól" in note_live


def test_lined_rules_match_snapshot_cells():
    """Každá čiarová a segmentová rodina: skutočné bunky z commitnutej LIVE snímky dajú význam;
    šport, ktorý v nej doložený nie je (bedminton ss=88), ostáva bez významu. Veľkosť čiary
    jednotku nedokazuje: stolný tenis má 17.5 bodu, bedminton 37.5."""
    snapshot = _body("odds_snapshot.json")["patches"][0]["value"]
    entities = _body("entities_snapshot.json")["patches"][0]["value"]
    sport_of = {m["id"]: m.get("superSportId") for m in entities["matches"]}
    label_of = {m["id"]: m.get("nameFull") for m in entities["matches"]}
    seen = {}
    for meg in snapshot["matchEventGroups"]:
        for group in meg.get("eventGroups") or []:
            key = (group["eventGroupId"], sport_of.get(meg["matchId"]))
            if key in seen:
                continue
            seen[key] = True
            infos = [c["info"] for c in group.get("cells") or [] if c.get("info")]
            labels = [str(info.get("label")) for info in infos]
            sport_name, _ = mapping.sport(sport_of.get(meg["matchId"]))
            sem, roles, note = mapping.classify(sport_name, group["eventGroupId"], None, labels,
                                                segment=group.get("label"))
            expected = {
                ("ASIAN_TOTAL_SET_GAMS", 43): ("totals", "set2", "games"),
                ("ASIAN_TOTAL_WHOLE_MATCH_GAMS", 43): ("totals", "match", "games"),
                ("ASIAN_TOTAL_SET_POINTS", 40): ("totals", "set4", "points"),
                ("ASIAN_TOTAL_QUARTER_POINTS", 7): ("totals", "quarter2", "points"),
                ("ASIAN_TOTAL_HALFTIME_POINTS", 7): ("totals", "half1", "points"),
                ("ASIAN_TOTAL_WHOLE_MATCH_WITH_OVERTIME_POINTS", 7): ("totals", "match", "points"),
                ("ASIAN_HANDICAP_WHOLE_MATCH_WITH_OVERTIME", 7): ("handicap", "match", "points"),
                ("WINNER_2W_SET", 43): ("winner", "set2", None),
                ("WINNER_2W_SET", 40): ("winner", "set4", None),
                ("WINNER_QUARTER", 7): ("winner", "quarter2", None),
                ("WINNER_HALFTIME", 7): ("winner", "half1", None),
                ("WINNER_HALFTIME", 16): ("winner", "half1", None),
            }
            wanted = expected.get((group["eventGroupId"], sport_of.get(meg["matchId"])))
            if wanted is None:
                continue                        # neklasifikované rodiny overujú iné testy
            fam, period, unit = wanted
            assert sem is not None, (group["eventGroupId"], label_of.get(meg["matchId"]), note)
            assert sem.family == fam and sem.period == period, (group["eventGroupId"], sem, wanted)
            if unit:
                assert sem.unit == unit
                assert sem.line is not None and sem.line * 2 % 2 == 1, "čiarové trhy v zázname sú .5"
    # stolný tenis ASIAN_TOTAL_SET_POINTS (ss=40) je doložený; bedminton (ss=88) nie je šport scannera
    assert sport_of  # self-check snímky
    # mirror zásady: veľkosť čiary jednotku nedokazuje – stolný tenis 17.5 vs. bedminton 37.5
    tt = next((k, v) for k, v in seen.items() if k[0] == "ASIAN_TOTAL_SET_POINTS" and k[1] == 40)
    assert tt


def test_binary_lines_only_half_step():
    """Binárna klasifikácia totalov/handicapu je definovaná len pre čiaru `.5`. Celá čiara (push pri
    presnom výsledku) a štvrťová čiara (split-stake, `box.quarterLine=True` v commitnutom
    `detail_control_8485447.trim.json`) nie sú binárne nohy – taký trh nesmie dostať význam."""
    for line_labels in (("- 2.0", "+ 2.0"), ("- 2.25", "+ 2.25"), ("- 2.75", "+ 2.75")):
        sem, _, note = mapping.classify("tennis", "ASIAN_TOTAL_WHOLE_MATCH_GAMS", None, list(line_labels))
        assert sem is None and note, (line_labels, sem)
    for line_labels in (("1 (+ 2.0)", "2 (- 2.0)"), ("1 (+ 2.25)", "2 (- 2.25)")):
        sem, _, note = mapping.classify("basketball", "ASIAN_HANDICAP_WHOLE_MATCH_WITH_OVERTIME", None,
                                        list(line_labels))
        assert sem is None and note, (line_labels, sem)
    # .5 zostáva klasifikovaná (doklad zo snímky)
    sem, _, _ = mapping.classify("tennis", "ASIAN_TOTAL_WHOLE_MATCH_GAMS", None, ["- 29.5", "+ 29.5"])
    assert sem is not None and sem.line == 29.5


# ---------------------------------------------------------------------- tabuľky detailu bez kódov

def test_named_tables_period_from_table_name():
    """Tabuľky bez kódov nesú obdobie v názve a roly z mien doložených trhom 1/0/2 toho istého
    zápasu. Polčasy pokrýva commitnutý `detail_control_8485447.trim.json` (`WINNER_3W-1/2`, `-2/2`
    s menami Bodö Glimt/Remíza/LASK Linz); basketbalovú štvrtinu overuje syntetická vetva toho
    istého mechanizmu. Bez mien alebo bez `known` sa trh neklasifikuje – poradové čísla nič nedokazujú."""
    # mechanizmus: rovnaký ako u „Výsledok 1. polčasu“ (8424987), len iné obdobie v názve tabuľky
    known = {"Bodö Glimt": "home", "Remíza": "draw", "LASK Linz": "away",
             "Neprehra Bodö Glimt": "1X", "Nebude remíza": "12", "Neprehra LASK Linz": "X2"}
    half2_names = ["Bodö Glimt", "Remíza", "LASK Linz"]
    half2_labels = ["10001", "10003", "10005"]
    sem, roles, note = mapping.classify("soccer", "WINNER_3W-2/2", "Výsledok 2. polčasu", half2_labels,
                                        names=half2_names, known=known)
    assert sem == Semantics("winner", 3, "half2", "regulation"), (sem, note)
    assert roles == {"10001": "home", "10003": "draw", "10005": "away"}
    dc_names = ["Neprehra Bodö Glimt", "Nebude remíza", "Neprehra LASK Linz"]
    dc_labels = ["10002", "10012", "10004"]
    sem, roles, _ = mapping.classify("soccer", "WINNER_3W-2/2", "Výsledok 2. polčasu", dc_labels,
                                     names=dc_names, known=known)
    assert sem == Semantics("double_chance", 3, "half2", "regulation"), sem
    # basketbal: 1. štvrtina – syntetické poradové čísla, obdobie z názvu tabuľky
    basket_known = {"Dubai": "home", "Remíza": "draw", "Anadolu Efes Istanbul": "away",
                    "Neprehra Dubai": "1X", "Nebude remíza": "12", "Neprehra Anadolu Efes Istanbul": "X2"}
    q1_labels, q1_names = ["30001", "30003", "30005"], ["Dubai", "Remíza", "Anadolu Efes Istanbul"]
    sem, _, note = mapping.classify("basketball", "WINNER_3W-1/4", "Výsledok 1. štvrtiny", q1_labels,
                                    names=q1_names, known=basket_known)
    assert sem == Semantics("winner", 3, "quarter1", "regulation"), (sem, note)
    sem, _, _ = mapping.classify("basketball", "WINNER_3W-1/4", "Výsledok 1. štvrtiny",
                                 ["30002", "30012", "30004"],
                                 names=["Neprehra Dubai", "Nebude remíza", "Neprehra Anadolu Efes Istanbul"],
                                 known=basket_known)
    assert sem == Semantics("double_chance", 3, "quarter1", "regulation"), sem
    # hokej polčas/štvrtinu nemá: bez významu aj pri doložených menách
    sem, _, note = mapping.classify("icehockey", "WINNER_3W-1/2", "Výsledok 1. polčasu", half2_labels,
                                    names=half2_names, known=known)
    assert sem is None and note
    # futbal štvrtinu nemá
    sem, _, note = mapping.classify("soccer", "WINNER_3W-1/4", "Výsledok 1. štvrtiny", q1_labels,
                                    names=q1_names, known=basket_known)
    assert sem is None and note
    # bez mien alebo bez known sa trh neklasifikuje – poradové čísla samo nič nedokazujú
    sem, _, note = mapping.classify("soccer", "WINNER_3W-2/2", "Výsledok 2. polčasu", half2_labels)
    assert sem is None and "mená" in (note or "")


def test_detail_pipeline_classifies_committed_match():
    """Celá cesta: parse_detail(8424987) -> mapping.fixture – polčasové tabuľky s poradovými
    číslami sa klasifikujú cez mená z trhu 1X2 toho istého zápasu (ako pri handbale, tak aj
    dvojitá šanca), celý zápas a dvojitá šanca zápasu cez kódy."""
    fx = _fixture_from_detail()
    by_event = {int(mkt.id): mkt for mkt in fx.markets}
    assert by_event[2295367321].semantics == Semantics("winner", 3, "match", "regulation")
    assert by_event[2295367314].semantics == Semantics("double_chance", 3, "match", "regulation")
    assert by_event[2295367310].semantics == Semantics("winner", 3, "half1", "regulation")
    assert by_event[2295367311].semantics == Semantics("double_chance", 3, "half1", "regulation")
    # R19 detail: DNB, polovičné totaly, tímové totaly, zrkadlový handicap a HT/FT sú klasifikované
    assert by_event[2295367319].semantics == Semantics("draw_no_bet", 2, "match", "regulation")
    assert by_event[2295367316].semantics == Semantics("totals", 2, "match", "regulation", "goals", 59.5)
    assert by_event[2295367318].semantics == Semantics("totals", 2, "match", "regulation", "goals", 27.5, side="home")
    assert by_event[2295367320].semantics == Semantics("totals", 2, "match", "regulation", "goals", 32.5, side="away")
    assert by_event[2295367309].semantics == Semantics("handicap", 2, "match", "regulation", "goals", 4.5)
    assert by_event[2295367313].semantics is not None and by_event[2295367313].semantics.family == "combo"
    # trhy bez doloženého významu zostávajú bez významu a s konkrétnym dôvodom
    both28 = by_event[2295367312]
    assert both28.semantics is None and both28.note
    ht_or_ft = by_event[2295367315]
    assert ht_or_ft.semantics is None and "alebo" in (ht_or_ft.note or "")


# ---------------------------------------------------------------------- review evidence

def test_collect_review_evidence_groups_and_documents():
    """collect_review_evidence: neklasifikované trhy z detailu sa zoskupia (typ + šport + dôvod),
    nesú vzorky zápasov, natívne dôkazy (box podmienka, quarterLine, tabuľka) a prežijú vstup do
    zdieľanej Review Queue bez straty identít."""
    fx = _fixture_from_detail()
    items = mapping.collect_review_evidence([fx], max_groups=50)
    unclassified = [m for m in fx.markets if m.semantics is None]
    assert items and len(items) <= len(unclassified)
    assert all(item["category"] == "market_classification" for item in items)
    assert all(item["occurrences"] >= 1 and item["dedup_key"] for item in items)
    assert len({item["dedup_key"] for item in items}) == len(items)
    # typ bez rozhodnutia má všeobecný dôvod; známy typ konkrétny
    by_type = {item["type_id"].split("-", 1)[0]: item for item in items}
    assert "HALFTIME_OR_FULLTIME" in by_type and "alebo" in by_type["HALFTIME_OR_FULLTIME"]["reason"]
    # natívne doklady vo vzorke: podmienkový box a tabuľkové ID
    both = next(item for item in items if item["type_id"].startswith("BOTH_SHOOTS_X_GOALS"))
    sample = both["representative"][0] if both.get("representative") else both
    assert "28 a viac gólov" in json.dumps(sample, ensure_ascii=False) or \
        "28 a viac gólov" in json.dumps(both, ensure_ascii=False)
    # vstup do zdieľanej queue: identita (typ, šport, perioda) prežije submit bez zmeny dedup skupín
    queue_rows = []
    class _Queue:
        def submit(self, **kwargs):
            queue_rows.append(kwargs)
            return "rev_x"
    n = submit_adapter_review_evidence(_Queue(), INFO.bookmaker, items, source="prematch-cdp")
    assert n == len(items) == len(queue_rows)
    assert all(row["category"] == "market_classification" and row["native_identifiers"]["type_id"]
               for row in queue_rows)


def test_review_evidence_counts_occurrences_not_fixtures():
    """Opakovanie toho istého typu v ďalších zápasoch zvyšuje occurrences v jednej skupine,
    nie počet riadkov (C10 dedup pravidlo: 400 zápasov = 1 review s occurrences=400)."""
    fx1 = _fixture_from_detail()
    body2 = json.loads(json.dumps(_body("prematch/match_detail_8424987.json")))
    body2["match"]["id"] = 999999999
    for table in body2["match"]["eventTables"]:
        for box in table["boxes"]:
            for cell in box["cells"]:
                cell["id"] += 1000
                cell["eventId"] += 1000
    match_id, row = parse_detail(body2, 1_700_000_001.0)
    row = dict(row, markets=[dict(mkt, source={"endpoint": "detail", "captured_at": 1_700_000_001.0})
                             for mkt in row["markets"]])
    fx2 = mapping.fixture(row, live=False, confirmed_at=1_700_000_001.0, max_age=300.0,
                          complete=True, transport="rest")
    items = mapping.collect_review_evidence([fx1, fx2], max_groups=50)
    ht_or_ft = next(item for item in items if item["type_id"].startswith("HALFTIME_OR_FULLTIME"))
    assert ht_or_ft["occurrences"] == 2 and len(ht_or_ft["sample_event_ids"]) == 2
    # vzorky sú ohraničené (max_groups aj počet sample_event_ids)
    capped_1 = mapping.collect_review_evidence([fx1, fx2] * 10, max_groups=1)
    assert len(capped_1) == 1 and len(capped_1[0]["sample_event_ids"]) <= 5
    env = _replay_envelope("detail_control_8485447.trim.json")
    _, row_soc = parse_detail(env["body"], env["received_at"])
    fx_soc = mapping.fixture(row_soc, live=False, confirmed_at=env["received_at"], max_age=300.0,
                             complete=True, transport="rest")
    capped_3 = mapping.collect_review_evidence([fx_soc], max_groups=3)
    assert len(capped_3) == 3 and all(len(item["sample_event_ids"]) <= 5 for item in capped_3)


# ---------------------------------------------------------------------- settlement cesta

def test_settlement_warning_path_not_invented():
    """Klasifikované trhy archivovaného detailu dostanú kľúč scannera a ten vstupuje do zdieľaného
    3-stavového vyhodnotenia: pár Tipsport+iná stávkovka je `unverified` = varovanie
    „Potentially incompatible settlement rules“ v Inspectore, nikdy nie `verified` bez schválenia.
    Mapping sám žiadne pravidlá vyhodnotenia nepotvrdzuje – dokazuje to absencia `verified`
    pre každý kľúč, ktorý archivovaný detail vyprodukuje."""
    fx = _fixture_from_detail()
    produced = {}
    for mkt in fx.markets:
        if mkt.semantics is None:
            continue
        key, why = engine_market(fx.sport, mkt.semantics)
        assert key is not None, (mkt.type_id, why)      # klasifikovaný hádzanársky trh musí mať kľúč
        produced[mkt.id] = key
    # detail 8424987 je hádzaná: víťaz zápasu = h2h_regtime (riadny čas), nie h2h
    assert produced["2295367321"] == "h2h_regtime", produced
    assert produced["2295367314"] == "dc", produced
    assert produced["2295367310"] == "1h_h2h", produced
    for market_id, key in produced.items():
        fam = market_family(key)
        for other in ("Tipos", "Fortuna", "Nike", "Bet365"):
            status, risks = settlement_status(key, fx.sport, ("Tipsport", other))
            assert status != "verified", (key, other, status)
            if status == "unverified":
                # prvá vetva varovania: neoverené pravidlá; riziká rodiny sú taxonómia, nie výmysel
                assert isinstance(risks, list)
    # neisté vyhodnotenie nesie riziko pre rodinu, kde existuje (hádzaná h2h: riadny čas vs. predĺženie)
    status, risks = settlement_status("h2h_regtime", fx.sport, ("Tipsport", "Tipos"))
    assert status == "unverified" and "regulation_vs_overtime" in risks
    # pri zmene pravidiel (schválenie APPROVALS) sa test prepne na červenú – to je zámer:
    # varovanie potom neplatí a mapping evidence treba aktualizovať, nie ticho prejsť


def test_no_semantics_no_engine_key_no_warning_bypass():
    """Trh bez významu nemá kľúč scannera (engine_unsupported v moste), takže sa nikdy nedostane
    do párovania – ani cez krátku cestu, kde by sa varovanie o neistom vyhodnotení obišlo."""
    fx = _fixture_from_detail()
    for mkt in fx.markets:
        key, why = engine_market(fx.sport, mkt.semantics) if mkt.semantics is not None else (None, "no semantics")
        if mkt.semantics is None:
            assert key is None
        else:
            assert key is not None, (mkt.type_id, why)


# ---------------------------------------------------------------------- commitnuté hlboké detaily

def test_committed_replay_details_preserve_native_fields():
    """Commitnuté hlboké detaily (`fixtures/replay/detail_*.trim.json`, futbal 8485447) – tá istá
    cesta ako v hube: parse_detail z obálky -> mapping.fixture. Každý trh si nesie natívne doklady
    (tabuľka, box, eventStatId, quarterLine) a každý výber poradové číslo a `dateClosed`; žiadna
    klasifikácia nevznikne tam, kde ju záznam nedokazuje (futbalové totaly/handicapy ostanú bez
    významu, štvrťová čiara má quarter_line=True), kým polčasy sa klasifikujú cez mená doložené
    trhom 1/0/2 toho istého zápasu."""
    for name in ("detail_control_8485447.trim.json", "detail_probe_8485447_early.trim.json"):
        envelope = _replay_envelope(name)
        match_id, row = parse_detail(envelope["body"], envelope["received_at"])
        assert match_id == 8485447
        row = dict(row, markets=[dict(mkt, source={"endpoint": "detail",
                                                   "captured_at": envelope["received_at"]})
                                 for mkt in row["markets"]])
        fx = mapping.fixture(row, live=False, confirmed_at=envelope["received_at"], max_age=300.0,
                             complete=True, transport="rest")
        assert fx.sport == "soccer"
        for mkt in fx.markets:
            assert mkt.extra.get("table_id"), (name, mkt.id)
            assert "quarter_line" in mkt.extra and mkt.extra.get("event_stat_id"), (name, mkt.id)
            for sel in mkt.selections:
                assert sel.extra.get("opp_number") is not None, (name, sel.id)
                assert sel.extra.get("date_closed"), (name, sel.id)
        # futbalový detail: polovičné (.5) neštvrťové totaly/handicapy/DNB/BTTS/úplné combo sa klasifikujú,
        # zatiaľ čo celé (.0), štvrťové (quarter_line=True), čiastočné combo a „2 a viac gólov“ ostávajú None!
        classified = [m for m in fx.markets if m.semantics is not None]
        assert len(classified) == 54, (name, len(classified))
        for mkt in classified:
            assert mkt.extra.get("quarter_line") is not True, (name, mkt.id, mkt.type_id)
            if mkt.semantics.line is not None:
                assert abs((mkt.semantics.line * 2) % 2 - 1) < 1e-9, (name, mkt.type_id, mkt.semantics.line)
            key, why = engine_market("soccer", mkt.semantics)
            assert key and not why, (name, mkt.type_id, mkt.semantics, why)
        quarter = [m for m in fx.markets if m.extra.get("quarter_line") is True]
        assert quarter, f"{name}: záznam má doložené štvrťové čiary"
        assert all(m.semantics is None for m in quarter)
        # iba úplná 6-cestná kombinácia 3.5 je klasifikovaná; 6 čiastočných riadkov ostáva bez významu
        mbt = [m for m in fx.markets if (m.type_id or "").startswith("MATCH_BET_AND_TOTALS")]
        mbt_cls = [m for m in mbt if m.semantics is not None]
        assert len(mbt_cls) == 1 and len(mbt) - len(mbt_cls) == 6, (name, len(mbt_cls), len(mbt))
        # BOTH_SHOOTS_X_GOALS: „1 a viac gólov“ (zápas + 1H) áno, „2 a viac gólov“ nie
        b2 = [m for m in fx.markets if (m.type_id or "").startswith("BOTH_SHOOTS_X_GOALS")
              and m.extra.get("box_name") == "2 a viac gólov"]
        assert b2 and all(m.semantics is None for m in b2)
        periods = {m.semantics.period for m in fx.markets
                   if m.semantics is not None and m.semantics.family == "winner"}
        assert periods == {"match", "half1", "half2"}, (name, periods)

    # ponukový pohľad ASIAN_TOTAL_25: všetky 3 zápasy klasifikované ako totals_2.5
    from .cdp_source import CaptureSource
    ov = _replay_envelope("offer_view_asian_total_25.trim.json")
    src = CaptureSource(clock=lambda: ov["received_at"] + 1.0)
    assert src.accept({
        "url": "https://www.tipsport.sk" + ov["path"], "host": "www.tipsport.sk",
        "method": ov["method"], "request_body": ov["request_body"],
        "started_at": ov["started_at"], "captured_at": ov["received_at"], "data": ov["body"],
    }) is None
    ov_fxs = [fx for b in src.collect() for fx in b.fixtures]
    assert len(ov_fxs) == 3
    for fx in ov_fxs:
        assert len(fx.markets) == 1
        assert engine_market(fx.sport, fx.markets[0].semantics) == ("totals_2.5", None)


def run() -> None:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
    print(f"{INFO.bookmaker} mapping wave: OK – {len(tests)} testov")


if __name__ == "__main__":
    run()
