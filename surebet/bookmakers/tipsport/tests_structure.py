"""Adversariálne regresie štrukturálneho manifestu Tipsportu – offline, bez siete.

Manifest (`structure_manifest.py`) je hints-only scheduling/diagnostická pamäť: nikdy nesmie
ovplyvniť emisiu, klasifikáciu, ceny, pečiatky ani dostupnosť. Tieto testy dokazujú:

  * reštart-neutrálna emisia: zdroj s načítaným manifestom emituje bitovo rovnaké trhy ako
    studená kontrola (žiadne vstreknuté labely/roly/perióda/sémantika);
  * rovnaké (matchId, eventId, oppId) po zmene skrytej sémantiky je štrukturálne nerozoznateľné
    – a práve preto zostáva neklasifikované; manifest nikdy nepovýši pohľad na detail;
  * tombstony pri protirečení zloženia (presun oppId, neznáme oppId) a pri úplnom detaile,
    vrátane anti-loop pravidla `mk` a oneskoreného dôkazu, ktorý nič neprotirečí;
  * generačné/verzijné oplotenie načítania, žiadny zápis pri otvorení, korupcia = prázdny stav;
  * zlyhanie disku nerozbije zber; ohraničené zápisy (single-pass eviction, bajtový limit);
  * výkon: reprezentatívnych 855 zápasov / ~3400 trhov sa zmestí do limitu a teplý flush
    ani reload nie je hradlový stall.

Spúšťa ich `python -m surebet.tests` (registry) aj samostatne.
"""
from __future__ import annotations

import json
import os
import tempfile
import time

from ...ingestion.contract import Fixture
from .cdp_source import CaptureSource
from .structure_manifest import (CLASSIFIER_VERSION, MAX_FILE_BYTES, MAX_FIXTURES, SCHEMA,
                                 StructureManifest)
from .tests_cdp_source import (CAPTURE_AT, EID, WIN_EVENT, WIN_OPPS, _detail, _fx,
                               _load, _rebase)

ORIGIN = "https://www.tipsport.sk"
BULK_URL = f"{ORIGIN}/rest/offer/v3/offer?limit=3000"
HALF_EVENT = 2295367310                       # Výsledok 1. polčasu 1X2 (NAMED)
HALF_OPPS = [2766116544, 2766116545, 2766116546]
DC_HALF_EVENT = 2295367311                    # Výsledok 1. polčasu dvojitá šanca
COMPETITION_ID = 9703
SUPER_SPORT_ID = 20
HOME, AWAY = "Viborg Ž", "Esbjerg Ž"
WHEN = "2026-11-05T20:00:00.000+01:00"


def _envelope(payload, *, started: float, captured: float, kind: str, scope: dict) -> str:
    return json.dumps({"schema": "tipsport-cdp-upload/1", "request_started_at": started,
                       "captured_at": captured, "kind": kind, "scope": scope, "payload": payload})


def _view(at: float, *, started: float, cells: list[dict], view: str = "WINNER_FIRST_GAME_PART",
          start: float | None = None, match: int = int(EID)) -> dict:
    """Syntetický v3 pohľad s plnou hlavičkou zápasu (identita je dosvedčiteľná z pohľadu)."""
    from datetime import datetime, timedelta, timezone
    when = (datetime.fromtimestamp(start, tz=timezone(timedelta(hours=1))).strftime("%Y-%m-%dT%H:%M:%S.000+01:00")
            if start is not None else WHEN)
    data = {"offerSuperSports": [{"id": {"superSportId": SUPER_SPORT_ID}, "name": "Hádzaná", "tabs": [{
        "matchView": view, "offerCompetitionAnnuals": [{"name": "Liga", "competitionId": COMPETITION_ID,
            "matches": [{"id": match, "url": f"/kurzy/zapas/a-b/{match}", "dateClosed": when,
                         "inLive": False, "ended": False,
                         "competitionId": COMPETITION_ID, "superSportId": SUPER_SPORT_ID,
                         "participantHome": HOME, "participantVisiting": AWAY,
                         "oppRows": [{"oppsTab": cells}]}]}]}]}]}
    payload = {"filterByDate": False, "results": False, "limit": 3000,
               "matchViewFilters": [{"matchView": view, "id": {"superSportId": SUPER_SPORT_ID}}]}
    return {"url": BULK_URL, "host": "www.tipsport.sk",
            "body": _envelope(payload, started=started, captured=at, kind="view",
                              scope={"op": "v3/offer", "match_view": view, "super_sport_ids": [SUPER_SPORT_ID]}),
            "data": data, "captured_at": at, "via": None}


def _cell(opp: int, event: int, *, label: str, ctype: str, odd: float = 1.9,
          enabled: bool = True) -> dict:
    return {"id": opp, "eventId": event, "type": ctype, "label": label, "odd": odd,
            "bettingEnabled": enabled, "dateClosed": WHEN}


def _half_cells(*, odd: float = 2.1) -> list[dict]:
    """Bunky polčasového 1X2 v tvare pohľadu WINNER_FIRST_GAME_PART: label = meno, type = rola."""
    return [_cell(HALF_OPPS[0], HALF_EVENT, label=HOME, ctype="1", odd=odd),
            _cell(HALF_OPPS[1], HALF_EVENT, label="Remíza", ctype="x", odd=3.1),
            _cell(HALF_OPPS[2], HALF_EVENT, label=AWAY, ctype="2", odd=3.4)]


def _win_cells() -> list[dict]:
    return [_cell(WIN_OPPS["1"], WIN_EVENT, label="1", ctype="1", odd=1.8),
            _cell(WIN_OPPS["0"], WIN_EVENT, label="0", ctype="x", odd=3.5),
            _cell(WIN_OPPS["2"], WIN_EVENT, label="2", ctype="2", odd=4.2)]


def _drop_tables(data: dict, event_ids: set[int]) -> None:
    """Mutácia detailu: vyhodí tabuľky nesúce dané eventId aj z GROUP_ALL (detail ostane úplný)."""
    match = data["match"]
    victim_tables = set()
    kept = []
    for table in match.get("eventTables") or []:
        ids = {cell.get("eventId") for box in table.get("boxes") or []
               for cell in box.get("cells") or []}
        if ids & event_ids:
            victim_tables.add(str(table.get("id")))
        else:
            kept.append(table)
    match["eventTables"] = kept
    for group in match.get("eventTableGroups") or []:
        if isinstance(group.get("tableIds"), list):
            group["tableIds"] = [tid for tid in group["tableIds"] if str(tid) not in victim_tables]


def _clock_box(at: float):
    return [at]


def _feed_detail(src, at: float, start: float, mutate=None) -> None:
    assert src.accept(_detail(at, started=at, start=start, mutate=mutate)) is None


def _collect_all(src) -> dict[str, Fixture]:
    """Plný stav cez skutočné dávky (kumulatívny pohľad ako store)."""
    out: dict[str, Fixture] = {}
    for batch in src.collect():
        for fixture in batch.fixtures:
            out[fixture.id] = fixture
        for removed in batch.removed:
            out.pop(removed, None)
    return out


def _assert_same_fixture(a: Fixture, b: Fixture) -> None:
    if a == b:
        return
    ma, mb = {m.id: m for m in a.markets}, {m.id: m for m in b.markets}
    raise AssertionError(
        f"emisia sa líši: A-only={sorted(set(ma) - set(mb))} B-only={sorted(set(mb) - set(ma))} "
        f"diff={[k for k in sorted(set(ma) & set(mb)) if ma[k] != mb[k]]} "
        f"status {a.status}/{b.status} confirmed {a.confirmed_at}/{b.confirmed_at}")


# ---------------------------------------------------------------------- reštart a neutralita
def test_restart_emission_is_identical_to_cold_control():
    """Po reštarte s načítaným manifestom musí byť emisia bitovo rovnaká ako bez manifestu:
    žiadne vstreknuté periódy/roly/labely/sémantika, žiadne oživené pečiatky."""
    t0, start = CAPTURE_AT + 1000.0, CAPTURE_AT + 8200.0
    with tempfile.TemporaryDirectory() as td:
        # PRE: detail naučí manifest a zapíše ho na disk.
        warm = CaptureSource(clock=lambda: t0 + 5, state_dir=td, generation=1)
        _feed_detail(warm, t0, start)
        warm.collect()
        assert os.path.exists(os.path.join(td, "tipsport-structure.json"))
        # POST-restart arm B: nová inštancia, rovnaká generácia – manifest sa načíta.
        afterB = CaptureSource(clock=lambda: t0 + 100, state_dir=td, generation=1)
        assert afterB._manifest.stats()["markets"] >= 3, "manifest sa musí načítať z disku"
        # POST-restart arm A: studená kontrola (žiadna perzistencia).
        afterA = CaptureSource(clock=lambda: t0 + 100)
        # Identický čerstvý pohľadový vstup pre obe armády: polčasový 1X2 + výsledok zápasu.
        cells = _half_cells() + _win_cells()
        for src in (afterA, afterB):
            assert src.accept(_view(t0 + 60, started=t0 + 60, cells=cells, start=start)) is None
        fxA = _collect_all(afterA)[EID]
        fxB = _collect_all(afterB)[EID]
        assert len(fxA.markets) > 0, "kontrola nie je prázdna – test nie je vakuový"
        _assert_same_fixture(fxA, fxB)


def test_indistinguishable_payload_after_hidden_semantics_change_stays_unclassified():
    """Regresia same-ID semantic change: server zmení vyhodnotenie trhu bez zmeny ID/zloženia
    (napr. „Výsledok 1. polčasu“ znamená odteraz niečo iné). Pohľad to štrukturálne nemôže
    rozoznať – preto emisia MUSÍ ostať neklasifikovaná presne ako u studenej kontroly.
    Manifest nesmie povýšiť pohľad na detail-level sémantiku ani v tomto nepriaznivom prípade."""
    t0, start = CAPTURE_AT + 2000.0, CAPTURE_AT + 9200.0
    with tempfile.TemporaryDirectory() as td:
        warm = CaptureSource(clock=lambda: t0 + 5, state_dir=td, generation=1)
        _feed_detail(warm, t0, start)
        warm.collect()
        learned = warm._manifest.fixtures.get(EID, {}).get("markets", {})
        assert str(HALF_EVENT) in learned or HALF_EVENT in learned, "polčasový trh sa musel naučiť"
        # Reštart; skrytá zmena sémantiky na serveri sa nikdy nedozvieme – príde len pohľad,
        # ktorý je pre oba svety (zmenený aj nezmenený) bitovo rovnaký.
        afterB = CaptureSource(clock=lambda: t0 + 100, state_dir=td, generation=1)
        afterA = CaptureSource(clock=lambda: t0 + 100)
        cells = _half_cells()
        for src in (afterA, afterB):
            assert src.accept(_view(t0 + 60, started=t0 + 60, cells=cells,
                                    view="DOUBLE_CHANCE_FIRST_GAME_PART", start=start)) is None
        fxA, fxB = _collect_all(afterA)[EID], _collect_all(afterB)[EID]
        _assert_same_fixture(fxA, fxB)
        halfA = next((m for m in fxA.markets if m.id == str(HALF_EVENT)), None)
        halfB = next((m for m in fxB.markets if m.id == str(HALF_EVENT)), None)
        assert halfA is not None and halfB is not None, "trh je emitovaný z čerstvých buniek v oboch armádach"
        assert halfA.semantics is None and halfB.semantics is None, \
            "bez čerstvého detailu zostáva trh neklasifikovaný – manifest sémantiku nikdy neinjektne"
        assert all(sel.role is None for sel in halfB.selections), \
            "žiadna rola sa nesmie obnoviť z manifestu"
        # Pečiatky sú výhradne z čerstvých buniek, nikdy z witnessu detailu.
        assert halfB.confirmed_at is not None and halfB.confirmed_at >= t0 + 60 - 1e-9, \
            "potvrdenie trhu je z čerstvého pohľadu, nie z detailu pred reštartom"


# ---------------------------------------------------------------------- tombstony a stráž
def _seeded(td: str, t0: float, start: float):
    warm = CaptureSource(clock=lambda: t0 + 5, state_dir=td, generation=1)
    _feed_detail(warm, t0, start)
    warm.collect()
    return CaptureSource(clock=lambda: t0 + 100, state_dir=td, generation=1)


def test_contradiction_moved_opp_tombstones_entry_and_delayed_evidence_does_not():
    t0, start = CAPTURE_AT + 3000.0, CAPTURE_AT + 10200.0
    with tempfile.TemporaryDirectory() as td:
        src = _seeded(td, t0, start)
        record = src._manifest.fixtures[EID]
        assert WIN_EVENT in record["markets"], "víťazný trh je naučený"
        # Oneskorený dôkaz (key ≤ witness detailu): presun oppId NESMIE tombstonovať.
        delayed = _view(t0 + 20, started=t0 - 10, start=start, cells=[
            _cell(WIN_OPPS["1"], HALF_EVENT, label=HOME, ctype="1")])
        assert src.accept(delayed) is None
        assert WIN_EVENT in src._manifest.fixtures[EID]["markets"], \
            "oneskorený presunutý dôkaz tombstone neurobí"
        # Čerstvý dôkaz: oppId víťazného trhu sa objaví pod cudzím eventId -> tombstone.
        fresh = _view(t0 + 70, started=t0 + 70, start=start, cells=[
            _cell(WIN_OPPS["1"], HALF_EVENT, label=HOME, ctype="1")])
        assert src.accept(fresh) is None
        record = src._manifest.fixtures.get(EID)
        assert record is None or WIN_EVENT not in record["markets"], "presun oppId tombstone záznam"
        src.collect()
        saved = json.load(open(os.path.join(td, "tipsport-structure.json")))
        fixture = saved["fixtures"].get(EID, {})
        assert str(WIN_EVENT) in fixture.get("tombstones", {}) or str(WIN_EVENT) not in fixture.get("markets", {}), \
            "tombstone/odstránenie sa perzistuje – reštart trh nevzkriesi"


def test_contradiction_unknown_opp_under_cached_event_tombstones():
    t0, start = CAPTURE_AT + 3500.0, CAPTURE_AT + 10700.0
    with tempfile.TemporaryDirectory() as td:
        src = _seeded(td, t0, start)
        assert WIN_EVENT in src._manifest.fixtures[EID]["markets"]
        fresh = _view(t0 + 70, started=t0 + 70, start=start, cells=[
            _cell(999999999, WIN_EVENT, label="1", ctype="1")])
        assert src.accept(fresh) is None
        record = src._manifest.fixtures.get(EID)
        assert record is None or WIN_EVENT not in record["markets"], \
            "neznáme oppId pod zaznamenaným eventId = zmenené zloženie mimo detailu"


def test_complete_detail_drop_tombstones_and_first_detail_spends_mk():
    """Úplný detail, z ktorého trh vypadol, ho v manifeste tombstonuje. Anti-loop: prvé
    detailne prečítanie v procese vynuluje mk bez ohľadu na to, či trhy vráti."""
    t0, start = CAPTURE_AT + 4000.0, CAPTURE_AT + 11200.0
    with tempfile.TemporaryDirectory() as td:
        warm = CaptureSource(clock=lambda: t0 + 5, state_dir=td, generation=1)
        _feed_detail(warm, t0, start)
        warm.collect()
        # Reštart: mk = všetky naučené trhy, kým neprebehol prvý detail v tomto procese.
        src = CaptureSource(clock=lambda: t0 + 100, state_dir=td, generation=1)
        assert src.accept(_view(t0 + 60, started=t0 + 60, start=start, cells=_half_cells())) is None
        plan = src.plan(t0 + 100)
        row = plan["scheduling"]["rows"].get(EID)
        assert row is not None and len(row) == 6 and row[5] >= 3, f"mk po reštarte: {row}"
        assert plan["structure"][EID]["detail_since_restart"] is False
        assert EID in plan["wanted"], "manifest nikdy neodoberá zápas z wanted"
        # Čerstvý detail BEZ polčasových tabuliek (úplný – GROUP_ALL upravený): trhy vypadli.
        def drop_half(data):
            _drop_tables(data, {HALF_EVENT, DC_HALF_EVENT})
        _feed_detail(src, t0 + 120, start, mutate=drop_half)
        record = src._manifest.fixtures[EID]
        assert HALF_EVENT not in record["markets"] and DC_HALF_EVENT not in record["markets"], \
            "úplny detail tombstonuje vypadnuté trhy aj v manifeste"
        assert record["tombstones"].get(HALF_EVENT), "tombstone je zaznamenaný s order-kľúčom"
        plan2 = src.plan(t0 + 200)
        row2 = plan2["scheduling"]["rows"].get(EID)
        assert row2 is None or len(row2) == 6 and row2[5] == 0, \
            f"po prvom detaile v procese mk=0 bez ohľadu na výsledok: {row2}"
        assert plan2["structure"][EID]["detail_since_restart"] is True


def test_incomplete_detail_without_market_still_spends_mk():
    """Nekompletný detail (bez dôkazu úplnosti) netombstonuje, ale anti-loop platí aj preň:
    mk po ňom vypadne – plánovač sa nesmie zacykliť na horúcich detailoch."""
    t0, start = CAPTURE_AT + 4500.0, CAPTURE_AT + 11700.0
    with tempfile.TemporaryDirectory() as td:
        src = _seeded(td, t0, start)
        assert src.accept(_view(t0 + 60, started=t0 + 60, start=start, cells=_half_cells())) is None
        # Detail bez GROUP_ALL dôkazu: orežeme celú skupinu -> complete=False.
        def strip_groups(data):
            data["match"]["eventTableGroups"] = []
        _feed_detail(src, t0 + 120, start, mutate=strip_groups)
        plan = src.plan(t0 + 200)
        row = plan["scheduling"]["rows"].get(EID)
        assert row is None or row[5] == 0, f"anti-loop bez tombstonovania: {row}"
        record = src._manifest.fixtures.get(EID, {})
        # Trhy sa nerewitnessli ani netombstonovali; záznam ostáva, len mk je spotrebované.
        assert record.get("markets"), "nekompletný detail nič netombstonuje"


def test_identity_mismatch_kills_fixture_records():
    """Rovnaké matchId, ale zamenené/iné usporiadanie účastníkov (recycling): záznam zahodený."""
    t0, start = CAPTURE_AT + 5000.0, CAPTURE_AT + 12200.0
    with tempfile.TemporaryDirectory() as td:
        src = _seeded(td, t0, start)
        assert src._manifest.fixtures.get(EID)
        flipped = _view(t0 + 60, started=t0 + 60, start=start, cells=[])
        match = flipped["data"]["offerSuperSports"][0]["tabs"][0]["offerCompetitionAnnuals"][0]["matches"][0]
        match["participantHome"], match["participantVisiting"] = AWAY, HOME   # zamenené strany
        assert src.accept(flipped) is None
        assert not src._manifest.fixtures.get(EID), "zmenená usporiadaná identita zahodí záznam"


def test_detail_relearn_clears_tombstone():
    """Detail je jediná autorita, ktorá tombstone zruší – novým učením, nie obnovou."""
    t0, start = CAPTURE_AT + 5500.0, CAPTURE_AT + 12700.0
    with tempfile.TemporaryDirectory() as td:
        src = _seeded(td, t0, start)
        fresh = _view(t0 + 70, started=t0 + 70, start=start, cells=[
            _cell(999999999, WIN_EVENT, label="1", ctype="1")])
        assert src.accept(fresh) is None
        assert WIN_EVENT not in (src._manifest.fixtures.get(EID) or {}).get("markets", {})
        # Oneskvorený dôkaz „napravy“ tombstone nezruší…
        late = _view(t0 + 80, started=t0 + 80, start=start, cells=[
            _cell(WIN_OPPS["1"], WIN_EVENT, label="1", ctype="1")])
        assert src.accept(late) is None
        assert WIN_EVENT not in (src._manifest.fixtures.get(EID) or {}).get("markets", {})
        # …len čerstvý detail trh naučí znova.
        _feed_detail(src, t0 + 150, start)
        assert WIN_EVENT in src._manifest.fixtures[EID]["markets"], "detail rewitness obnoví záznam"


# ---------------------------------------------------------------------- oplotenie a odolnosť
def test_generation_and_schema_fence():
    """Iná generácia/verzia na disku sa nikdy neoživí; konštruktor nikdy nezapisuje."""
    t0, start = CAPTURE_AT + 6000.0, CAPTURE_AT + 13200.0
    with tempfile.TemporaryDirectory() as td:
        warm = CaptureSource(clock=lambda: t0 + 5, state_dir=td, generation=1)
        _feed_detail(warm, t0, start)
        warm.collect()
        path = os.path.join(td, "tipsport-structure.json")
        before = open(path, "rb").read()
        # Re-enable = nová generácia: diskový stav sa nenačíta.
        other = CaptureSource(clock=lambda: t0 + 100, state_dir=td, generation=2)
        assert other._manifest.stats()["fixtures"] == 0, "iná generácia je prázdny manifest"
        assert open(path, "rb").read() == before, "konštruktor do súboru nikdy nezapisuje"
        # Žiadny zápis za behu bez dôkazu: samotné odmietnutia manifest nešpinia.
        assert other.accept({"url": "https://evil.example/x", "host": "evil.example",
                             "body": None, "data": {}, "captured_at": t0 + 110, "via": None}) is not None
        other.collect()
        assert open(path, "rb").read() == before, "bez prijatého dôkazu sa nezapisuje"
        # Rovnaká generácia = reštart procesu: načíta sa.
        same = CaptureSource(clock=lambda: t0 + 100, state_dir=td, generation=1)
        assert same._manifest.stats()["fixtures"] == 1
        # Poškodená schéma/verzia: prázdne, bez výnimky.
        broken = json.loads(before)

        broken["classifier_version"] = CLASSIFIER_VERSION + 999
        open(path, "w").write(json.dumps(broken))
        mismatched = CaptureSource(clock=lambda: t0 + 100, state_dir=td, generation=1)
        assert mismatched._manifest.stats()["fixtures"] == 0


def test_tombstone_survives_restart_and_never_resurrects():
    """Round-trip: tombstone zapísaný pred reštartom prežije reštart a trh sa bez detailu
    nevráti – ani keby prišli čerstvé bunky súhlasiace so starým zložením."""
    t0, start = CAPTURE_AT + 4700.0, CAPTURE_AT + 11900.0
    with tempfile.TemporaryDirectory() as td:
        now = [t0 + 5]
        warm = CaptureSource(clock=lambda: now[0], state_dir=td, generation=1)
        _feed_detail(warm, t0, start)
        warm.collect()
        assert WIN_EVENT in warm._manifest.fixtures[EID]["markets"]
        # Protirečenie pred reštartom: neznáme oppId pod cached eventId -> tombstone.
        fresh = _view(t0 + 70, started=t0 + 70, start=start, cells=[
            _cell(999999999, WIN_EVENT, label="1", ctype="1")])
        assert warm.accept(fresh) is None
        assert WIN_EVENT not in (warm._manifest.fixtures.get(EID) or {}).get("markets", {})
        # Flush má throttle WRITE_THROTTLE_SEC: v rámci okna sa tombstone zapíše až po ňom.
        now[0] = t0 + 100.0
        warm.collect()
        saved = json.load(open(os.path.join(td, "tipsport-structure.json")))
        stones = saved["fixtures"].get(EID, {}).get("tombstones", {})
        assert str(WIN_EVENT) in stones, "tombstone je na disku po uplynutí throttle okna"
        # Reštart: tombstone sa načíta…
        src = CaptureSource(clock=lambda: t0 + 200, state_dir=td, generation=1)
        record = src._manifest.fixtures.get(EID) or {}
        assert WIN_EVENT not in record.get("markets", {}), "reštart tombstonovaný trh nevzkriesi"
        assert record.get("tombstones", {}).get(WIN_EVENT), "tombstone prežil reštart"
        # …a čerstvé bunky so starým zložením ho nezrušia – len detail môže.
        revive = _view(t0 + 210, started=t0 + 210, start=start, cells=_win_cells())
        assert src.accept(revive) is None
        first = src.collect()
        emitted = {f.id: f for batch in first for f in batch.fixtures}
        fx_first = emitted.get(EID)
        record = src._manifest.fixtures.get(EID) or {}
        assert WIN_EVENT not in record.get("markets", {}), \
            "súhlasné bunky tombstone nezrušia – trh čaká na detail"
        plan = src.plan(t0 + 220)
        stats = plan["structure"].get(EID) or {}
        assert stats.get("tombstoned", 0) >= 1, "tombstone je viditeľný v diagnostike"
        # Emisia z čerstvých buniek beží nezávisle (bez sémantiky z manifestu) – neutrálna cesta.
        assert fx_first is not None, "zápas sa emituje z čerstvých buniek"
        winner = [m for m in fx_first.markets if m.id == str(WIN_EVENT)]
        assert winner and all(m.semantics is None for m in winner), \
            "tombstonovaný trh je emitovaný bez sémantiky – nič nevykazuje z manifestu"


def test_corrupt_oversized_and_garbage_files_never_raise():
    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "tipsport-structure.json")
        open(path, "w").write("{not json at all")
        src = CaptureSource(clock=lambda: 1.0, state_dir=td, generation=1)
        assert src._manifest.stats()["fixtures"] == 0 and src._manifest.stats()["load_error"]
        open(path, "wb").write(b"x" * (MAX_FILE_BYTES + 1))
        src2 = CaptureSource(clock=lambda: 1.0, state_dir=td, generation=1)
        assert src2._manifest.stats()["fixtures"] == 0
        assert "file_too_large" in (src2._manifest.stats()["load_error"] or "")
        for malformed in ("[" * 2000 + "]" * 2000,
                          json.dumps({"schema": "tipsport-structure/1", "generation": 1,
                                      "classifier_version": 1, "fixtures": {"²": {}}}),
                          json.dumps({"schema": "tipsport-structure/1", "generation": 1,
                                      "classifier_version": 1, "fixtures": {"1": {"detail_witness": 10**400}}})):
            with open(path, "w") as handle:
                handle.write(malformed)
            assert not CaptureSource(clock=lambda: 1.0, state_dir=td, generation=1)._manifest.fixtures
        # Schema z iného sveta: validné JSON, zlá schéma.
        open(path, "w").write(json.dumps({"schema": "other/9", "fixtures": {}}))
        src3 = CaptureSource(clock=lambda: 1.0, state_dir=td, generation=1)
        # Zber beží ďalej bez ohľadu na stav disku (hodiny zodpovedajú času uploadu).
        t0, start = CAPTURE_AT + 6500.0, CAPTURE_AT + 13700.0
        src4 = CaptureSource(clock=lambda: t0 + 5, state_dir=td, generation=1)
        _feed_detail(src4, t0, start)
        assert src4.collect(), "čerstvý zber nie je diskom zablokovaný"


def test_disk_write_failure_does_not_break_collection():
    """Nezapísateľný disk: flush zlyhá ticho, zber pokračuje, žiadna výnimka neunikne."""
    t0, start = CAPTURE_AT + 7000.0, CAPTURE_AT + 14200.0
    missing = os.path.join(tempfile.gettempdir(), "surebet-no-such-dir-9f3b2", "sub")
    src = CaptureSource(clock=lambda: t0 + 5, state_dir=missing, generation=1)
    _feed_detail(src, t0, start)
    batches = src.collect()
    assert batches and batches[0].fixtures, "zber beží aj bez funkčného disku"
    assert src._manifest.write_enabled is False, "zápis sa vypne, pamäť nie"
    assert src._manifest.stats()["markets"] >= 3, "in-memory manifest funguje ďalej"
    plan = src.plan(t0 + 50)
    assert EID in plan["wanted"] or plan["scheduling"]["rows"].get(EID) is not None


# ---------------------------------------------------------------------- ohraničenie a výkon
def _synthetic_record(manifest: StructureManifest, index: int, witness: float) -> None:
    eid = str(8000000 + index)
    meta = {"name": f"Team{index}A - Team{index}B", "competition_id": 100 + (index % 50),
            "super_sport_id": 16}
    structure = {}
    fresh = {}
    verdicts = {}
    for m in range(4):
        event_id = 2290000000 + index * 10 + m
        structure[event_id] = {"name": "Výsledok zápasu", "event_stat_id": "WINNER_3W-1/1",
                               "event_group_id": "WINNER_3W-1/1"}
        fresh[event_id] = [2760000000 + index * 30 + m * 3 + k for k in range(3)]
        verdicts[event_id] = True
    manifest.learn(eid, meta, structure, fresh, verdicts, witness, True)


def test_bounds_eviction_and_representative_flush_performance():
    """855 zápasov (~3400 trhov, produkčná mierka) sa zmestí do limitu; teplý flush a reload
    sú rádovo milisekundy až desiatky ms, nie hradlový stall; eviction je ohraničená."""
    with tempfile.TemporaryDirectory() as td:
        manifest = StructureManifest(td, 1)
        base = CAPTURE_AT + 20000.0
        for i in range(855):
            _synthetic_record(manifest, i, base + i)
        data = manifest._serialize()
        assert len(data) <= MAX_FILE_BYTES, \
            f"reprezentatívna mierka {len(data)} B presahuje limit {MAX_FILE_BYTES} B – formát je príliš ťažký"
        t0 = time.monotonic()
        assert manifest.flush(force=True, now=base + 1000)
        warm_ms = (time.monotonic() - t0) * 1000
        assert warm_ms < 500, f"teplý flush {warm_ms:.1f} ms je hradlový stall"
        t1 = time.monotonic()
        reloaded = StructureManifest(td, 1)
        reload_ms = (time.monotonic() - t1) * 1000
        assert reload_ms < 500, f"reload {reload_ms:.1f} ms je hradlový stall"
        assert len(reloaded.fixtures) == 855 and reloaded.stats()["markets"] == 855 * 4
        # Eviction: naplnenie nad limit zahodí najstaršie, single-pass, bez serializačnej slučky.
        for i in range(855, MAX_FIXTURES + 130):
            _synthetic_record(manifest, i, base + i)
        assert len(manifest.fixtures) <= MAX_FIXTURES + 130   # počet sa drží až do flushu
        assert manifest.flush(force=True, now=base + 2000)
        assert len(manifest.fixtures) <= MAX_FIXTURES
        assert manifest.stats()["evicted"] > 0
        size = os.path.getsize(os.path.join(td, "tipsport-structure.json"))
        assert size <= MAX_FILE_BYTES, "zapísaný súbor nikdy nepresiahne limit"
        # Najnovšie prežijú, najstaršie nie.
        assert str(8000000 + MAX_FIXTURES + 129) in manifest.fixtures
        assert str(8000000) not in manifest.fixtures


def test_first_deployment_has_no_manifest_and_behaves_as_today():
    """Prvé nasadenie: žiadny súbor -> mk=0 všade, plan má rovnaký tvar (rows len 6-prvkové),
    záznamy sa naplnia z bežných detailov počas prvej vlny."""
    t0, start = CAPTURE_AT + 8000.0, CAPTURE_AT + 15200.0
    with tempfile.TemporaryDirectory() as td:
        src = CaptureSource(clock=lambda: t0 + 5, state_dir=td, generation=1)
        assert not os.path.exists(os.path.join(td, "tipsport-structure.json"))
        assert src.accept(_view(t0 + 60, started=t0 + 60, start=start, cells=_win_cells())) is None
        plan = src.plan(t0 + 100)
        row = plan["scheduling"]["rows"].get(EID)
        if row is not None:
            assert row[5] == 0, "bez manifestu je mk vždy 0"
        assert plan["structure"].get(EID) in (None, {}), "bez záznamu žiadna fikcia"
        _feed_detail(src, t0 + 120, start)
        assert os.path.exists(os.path.join(td, "tipsport-structure.json")), \
            "záznam vzniká len z prijatého detailu – žiadne seedovanie"


def test_loaded_fixture_payloads_carry_no_prices_or_timestamps():
    """Kontrakt údajov: súbor nesmie niesť nič, z čoho by sa dala obnoviť cena, dostupnosť
    alebo čerstvosť – len identitu, watermark a štrukturálne kľúče."""
    t0, start = CAPTURE_AT + 9000.0, CAPTURE_AT + 16200.0
    with tempfile.TemporaryDirectory() as td:
        warm = CaptureSource(clock=lambda: t0 + 5, state_dir=td, generation=1)
        _feed_detail(warm, t0, start)
        warm.collect()
        raw = open(os.path.join(td, "tipsport-structure.json"), encoding="utf-8").read()
        for forbidden in ("odd", "price", "confirmed_at", "observed_at", "enabled", "bettingEnabled",
                          "active", "changed_at", "captured", "max_age"):
            assert f'"{forbidden}"' not in raw, f" súbor nesmie obsahovať {forbidden!r}"
        data = json.loads(raw)
        assert set(data) == {"schema", "classifier_version", "generation", "written_at", "fixtures"}
        fixture = data["fixtures"][EID]
        assert set(fixture) == {"identity", "detail_witness", "markets", "tombstones"}
        entry = next(iter(fixture["markets"].values()))
        assert set(entry) == {"w", "g", "opps"}, "záznam trhu je len witness+kód+zloženie"


def run() -> None:
    test_restart_emission_is_identical_to_cold_control()
    test_indistinguishable_payload_after_hidden_semantics_change_stays_unclassified()
    test_contradiction_moved_opp_tombstones_entry_and_delayed_evidence_does_not()
    test_contradiction_unknown_opp_under_cached_event_tombstones()
    test_complete_detail_drop_tombstones_and_first_detail_spends_mk()
    test_incomplete_detail_without_market_still_spends_mk()
    test_identity_mismatch_kills_fixture_records()
    test_detail_relearn_clears_tombstone()
    test_generation_and_schema_fence()
    test_tombstone_survives_restart_and_never_resurrects()
    test_corrupt_oversized_and_garbage_files_never_raise()
    test_disk_write_failure_does_not_break_collection()
    test_bounds_eviction_and_representative_flush_performance()
    test_first_deployment_has_no_manifest_and_behaves_as_today()
    test_loaded_fixture_payloads_carry_no_prices_or_timestamps()


if __name__ == "__main__":
    run()
    print("tests_structure OK")
