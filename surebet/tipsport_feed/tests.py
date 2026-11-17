"""Offline testy Tipsport live parsera: python -m surebet.tipsport_feed.tests (spúšťa ich aj python -m surebet.tests).

Používajú očistené záznamy zo surebet/tipsport_feed/fixtures (5. 11. 2026), žiadnu sieť.
"""
from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone

from .feed import TipsportFeed
from ..ingestion.transport.jsonpatch import PatchError, apply_patch
from .models import FeedMessage, SnapshotMessage
from .source import RECORDED_DIR as FIXTURES
from .source import RecordedTipsportSource, parse_socketio_frame, replay
from .stream import VersionedStream

ODDS_SNAPSHOT_AT = 1793867710.65939   # snapshot_times.json


def _raises(exc: type[Exception], fn, *args) -> bool:
    try:
        fn(*args)
    except exc:
        return True
    return False


def _snapshot(version: int, value) -> dict:
    return {"patches": [{"version": version, "value": value}]}


def _set(value) -> list[dict]:
    return [{"op": "replace", "path": "/n", "value": value}]


def _test_json_patch() -> None:
    # add: do poľa vkladá (posúva ďalšie prvky), "-" pridá na koniec; JSON Pointer escapovanie ~1 a ~0
    doc = {"a": [1, 2, 3], "o": {}}
    apply_patch(doc, [{"op": "add", "path": "/a/1", "value": 9},
                      {"op": "add", "path": "/a/-", "value": 4},
                      {"op": "add", "path": "/o/k~1x~0y", "value": True}])
    assert doc == {"a": [1, 9, 2, 3, 4], "o": {"k/x~y": True}}, doc
    # remove posúva prvky poľa, replace mení existujúcu hodnotu
    apply_patch(doc, [{"op": "remove", "path": "/a/0"},
                      {"op": "replace", "path": "/a/0", "value": 8},
                      {"op": "remove", "path": "/o/k~1x~0y"}])
    assert doc == {"a": [8, 2, 3, 4], "o": {}}, doc
    # move = remove zo zdroja a potom add na cieľ (RFC 6902) – cieľový index platí po odstránení
    doc = {"a": ["m0", "m1", "m2", "m3"], "o": {"x": 1}}
    apply_patch(doc, [{"op": "move", "from": "/a/1", "path": "/a/3"}])
    assert doc["a"] == ["m0", "m2", "m3", "m1"], doc
    apply_patch(doc, [{"op": "move", "from": "/a/3", "path": "/a/0"},
                      {"op": "move", "from": "/o/x", "path": "/o/y"}])
    assert doc == {"a": ["m1", "m0", "m2", "m3"], "o": {"y": 1}}, doc
    # copy (živý Tipsport, LE v16235 / LMEG v16585): hlboká kópia zo zdroja, cieľ ako pri add –
    # kľúč objektu sa nastaví/prepíše, do poľa sa vkladá. Kópia nezdieľa objekt so zdrojom.
    doc = {"m": [{"streamType": {"t": "VIDEO"}}, {}], "g": [{"label": "1.s"}, {"label": "x"}]}
    apply_patch(doc, [{"op": "copy", "from": "/m/0/streamType", "path": "/m/1/streamType"},
                      {"op": "copy", "from": "/g/0/label", "path": "/g/1/label"},
                      {"op": "copy", "from": "/g/0", "path": "/g/1"}])
    doc["m"][0]["streamType"]["t"] = "AUDIO"
    assert doc == {"m": [{"streamType": {"t": "AUDIO"}}, {"streamType": {"t": "VIDEO"}}],
                   "g": [{"label": "1.s"}, {"label": "1.s"}, {"label": "1.s"}]}, doc
    # Chyby nesmú prejsť potichu: chýbajúci cieľ či zdroj, index mimo poľa, úvodná nula, nepodporovaná
    # operácia (test sa nevyskytol) a presun do vlastného potomka.
    for ops in ([{"op": "replace", "path": "/missing", "value": 1}],
                [{"op": "remove", "path": "/a/1"}],
                [{"op": "add", "path": "/a/2", "value": 1}],
                [{"op": "add", "path": "/a/01", "value": 1}],
                [{"op": "copy", "from": "/missing", "path": "/b"}],
                [{"op": "test", "path": "/a/0", "value": 1}],
                [{"op": "move", "from": "/a", "path": "/a/0"}],
                [{"op": "replace", "path": "a", "value": 1}]):
        assert _raises(PatchError, apply_patch, {"a": [1]}, ops), ops
    # Hodnota z patchu sa nezdieľa so stavom: ďalší patch stavu nesmie meniť prijatú správu.
    patch = [{"op": "add", "path": "/x", "value": {"n": 1}}]
    doc = apply_patch({}, patch)
    apply_patch(doc, [{"op": "replace", "path": "/x/n", "value": 2}])
    assert patch[0]["value"] == {"n": 1} and doc == {"x": {"n": 2}}, (patch, doc)


def _test_versions() -> None:
    s = VersionedStream("T")
    # Pred snapshotom (WS sa pripája súbežne s REST) sa správy len odložia.
    assert s.offer(5, _set(5), 1.0).status == "buffered"
    assert s.offer(6, _set(6), 2.0).status == "buffered"
    assert s.stale and s.version is None
    s.load_snapshot(_snapshot(5, {"n": 0}), 0.5)
    assert [(r.version, r.status) for r in s.drain()] == [(5, "outdated"), (6, "applied")]
    assert (s.doc, s.version, s.stale, s.updated_at) == ({"n": 6}, 6, False, 2.0)
    # Duplicitná alebo staršia verzia sa ignoruje.
    assert s.offer(6, _set(99), 3.0).status == "outdated" and s.doc == {"n": 6}
    # Medzera: chýba v7 -> stav je stale, v8 ani neskoršie správy sa neaplikujú.
    r = s.offer(8, _set(8), 4.0)
    assert r.status == "gap" and s.stale and s.gaps == [(7, 8)] and (s.doc, s.version) == ({"n": 6}, 6), r
    assert "7" in s.stale_reason, s.stale_reason
    assert s.offer(9, _set(9), 5.0).status == "buffered" and s.doc == {"n": 6}
    # Čerstvý snapshot v8 obnoví stav a doplní odložené novšie správy.
    s.load_snapshot(_snapshot(8, {"n": 80}), 6.0)
    assert [(r.version, r.status) for r in s.drain()] == [(8, "outdated"), (9, "applied")]
    assert (s.doc, s.version, s.stale) == ({"n": 9}, 9, False)
    # Patch, ktorý sa nedá aplikovať, stav zneplatní.
    r = s.offer(10, [{"op": "replace", "path": "/missing", "value": 1}], 7.0)
    assert r.status == "invalid" and s.stale and "10" in s.stale_reason, (r, s.stale_reason)
    # Oneskorený snapshot nesmie zmazať chybu novšej verzie ani v stale stave.
    for version in (8, 9):
        assert s.load_snapshot(_snapshot(version, {"n": -1}), 8.0).status == "outdated"
        assert s.stale and s.version == 9 and s.doc == {"n": 9}
    assert s.load_snapshot(_snapshot(10, {"n": 10}), 9.0).status == "snapshot"
    assert not s.stale and s.doc == {"n": 10}
    # Aj správa so známou verziou, ale nečitateľným patchom, stanoví minimum pre obnovu.
    assert s.offer(12, "neplatný patch", 10.0).status == "invalid"
    assert s.load_snapshot(_snapshot(11, {"n": 11}), 11.0).status == "outdated"
    assert s.stale and s.version == 10
    assert s.load_snapshot(_snapshot(12, {"n": 12}), 12.0).status == "snapshot"
    assert not s.stale and s.doc == {"n": 12}
    # Neznámy tvar REST snapshotu (iný počet položiek v patches) sa odmietne, nehádame význam.
    assert _raises(ValueError, s.load_snapshot, {"patches": []}, None)
    assert _raises(ValueError, s.load_snapshot, {"patches": [{"version": 1, "value": {}}] * 2}, None)


def _test_snapshot_join() -> None:
    feed = TipsportFeed()
    feed.load(RecordedTipsportSource(FIXTURES).snapshots())
    snap = feed.snapshot()
    assert (snap.entities.version, snap.odds.version) == (10365, 10655)
    assert not feed.needs_resync and len(snap.matches) == 113 and not snap.orphan_markets
    sels = list(snap.selections())
    assert len(sels) == 628 and sum(s.available for s in sels) == 572, len(sels)
    m = snap.matches[8659543]
    assert (m.name, m.competition, m.sport, m.super_sport) == (
        "Sydney Olympic FC - Oakleigh Cannons", "Australian Championship", "Futbal - muži", "Futbal"), m
    assert m.start == datetime(2026, 11, 5, 9, 30, tzinfo=timezone(timedelta(hours=1))) and m.not_started
    w = next(mk for mk in m.markets if mk.event_group_id == "WINNER_3W_2W_2W_3U")
    assert (w.event_id, w.name, w.label) == (2295591576, "Zápas", None), w
    assert [(s.label, s.name, s.odd, s.opp_id) for s in w.selections] == [
        ("1", "Sydney Olympic FC", 3.0, 2766681927), ("0", "Remíza", 3.8, 2766681928),
        ("2", "Oakleigh Cannons", 2.05, 2766681929)], w.selections
    assert all((s.match_id, s.event_id, s.updated_at, s.version) == (8659543, 2295591576, ODDS_SNAPSHOT_AT, 10655)
               for s in w.selections)
    h = next(mk for mk in m.markets if mk.event_group_id == "WINNER_HALFTIME")
    assert (h.name, h.label, h.long_label) == ("Výsledok polčasu", "1.pol", "Výsledok 1. polčasu"), h
    # Esporty majú výber trhov na úrovni súťaže, nie športu.
    e = next(mk for mk in snap.matches[8736357].markets if mk.event_group_id == "WINNER_2W_MAP")
    assert (e.name, e.label) == ("Víťaz mapy", "2.mapa"), e
    # Prázdne bunky ({}) nie sú príležitosť – zápas, ktorý má iba prázdnu skupinu 1X2, nemá trh.
    assert snap.matches[8737115].markets == ()


def _replay_messages() -> tuple[RecordedTipsportSource, list[FeedMessage]]:
    src = RecordedTipsportSource(FIXTURES)
    return src, list(src.messages())


def _test_replay_tezt() -> None:
    src, msgs = _replay_messages()
    report = replay(src)
    snap = report.snapshot
    assert [r.status for r in report.results] == ["applied"] * 65, [r.status for r in report.results]
    assert (snap.entities.version, snap.odds.version) == (10398, 10687)
    assert not (snap.entities.stale or snap.odds.stale or snap.entities.gaps or snap.odds.gaps)
    # LE a LMEG sú nezávislé streamy s pozičnými cestami; po prehratí sa musia zhodnúť na poradí
    # zápasov (overí add/remove/move nad poľami vrátane dvoch move v jednom patchi v10678).
    feed = report.feed
    assert [x["id"] for x in feed.entities.doc["matches"]] == [g["matchId"] for g in feed.odds.doc["matchEventGroups"]]
    assert len(snap.matches) == 111 and not snap.orphan_markets
    sels = list(snap.selections())
    assert len(sels) == 622 and sum(s.betting_enabled for s in sels) == 579, len(sels)
    # LE v10389 recykluje pozíciu /matches/91 (replace id/názvu) – identita sa berie z hodnoty, nie z indexu.
    lyon = snap.matches[8739447]
    assert (lyon.name, lyon.competition) == ("OL Lyonnes (Alicia) - RC Lens (Nicol)",
                                             "EA Sports FC – Valkyrie Cup (2x4 min)"), lyon
    # Prvá LMEG správa v10656; cesty overené priamo v surovom snapshote (Geelong Venom Ž - Townsville Fire Ž).
    ch = {c.opp_id: c for c in report.changes if c.version == 10656}
    assert (ch[2766517659].old_odd, ch[2766517659].new_odd) == (15.0, 11.0), ch[2766517659]
    assert (ch[2766517660].old_odd, ch[2766517660].new_odd) == (1.02, 1.04), ch[2766517660]
    sus = ch[2766523611]
    assert (sus.kind, sus.old_enabled, sus.new_enabled, sus.old_odd, sus.new_odd) == ("changed", True, False, 1.93, 1.93)
    assert all((c.match_id, c.received_at) == (8488839, 1793867711.6094892) for c in (ch[2766517659], sus))
    # v10687 server odstránil info z buniek 1X2 zápasu 8737187 -> príležitosti zmizli zo stavu.
    gone = {c.opp_id: c for c in report.changes if c.version == 10687 and c.kind == "removed"}
    assert {2768235531, 2768235533, 2768235535} <= gone.keys(), sorted(gone)
    assert (gone[2768235531].match_id, gone[2768235531].old_odd, gone[2768235531].old_enabled) == (8737187, 1.11, False)
    assert not any(s.event_id == 2296212215 for s in sels)
    # Stabilné ID: oppId nemení zápas ani udalosť, hoci server bunky presúva a recykluje (replace oppId).
    seen: dict[int, tuple[int, int]] = {}
    for c in report.changes:
        assert seen.setdefault(c.opp_id, (c.match_id, c.event_id)) == (c.match_id, c.event_id), c
    # Udalosti zmien sú chronologické; čas aktualizácie výberu = čas správy s poslednou zmenou.
    assert [c.version for c in report.changes] == sorted(c.version for c in report.changes)
    last = {}
    for c in report.changes:
        last[c.opp_id] = c
    for s in sels:
        c = last.get(s.opp_id)
        assert (s.updated_at, s.version) == ((c.received_at, c.version) if c else (ODDS_SNAPSHOT_AT, 10655)), (s, c)
        assert s.odd == (c.new_odd if c else s.odd) and s.available == s.betting_enabled


def _test_gap_and_resync() -> None:
    src, msgs = _replay_messages()
    bundle = src.snapshots()
    feed = TipsportFeed()
    feed.load(bundle)
    results = [feed.handle(m) for m in msgs if not (m.event == "LMEG" and m.payload["version"] == 10670)]
    assert [(r.stream, r.version) for r in results if r.status == "gap"] == [("LMEG", 10671)]
    assert all(r.status == "buffered" for r in results if r.stream == "LMEG" and r.version > 10671)
    snap = feed.snapshot()
    assert snap.odds.stale and snap.odds.version == 10669 and snap.odds.gaps == ((10670, 10671),), snap.odds
    assert not snap.entities.stale and snap.entities.version == 10398 and feed.needs_resync
    # Posledný platný stav kurzov ostáva viditeľný, ale nič nie je dostupné na stávku.
    assert len(list(snap.selections())) > 0 and not any(s.available for s in snap.selections())
    # Resync: čerstvý snapshot v10670 (tu zrekonštruovaný úplným prehratím) + odložené v10671–10687.
    full = TipsportFeed()
    full.load(bundle)
    full_changes, fresh, fresh_at = [], None, None
    for m in msgs:
        full_changes += full.handle(m).changes
        if m.event == "LMEG" and m.payload["version"] == 10670:
            fresh, fresh_at = _snapshot(10670, copy.deepcopy(full.odds.doc)), m.received_at
    results = feed.load_odds(fresh, fresh_at)
    assert [r.status for r in results] == ["snapshot"] + ["applied"] * 17, [r.status for r in results]
    assert not feed.needs_resync and feed.snapshot().odds.version == 10687

    def key(c):
        return c.kind, c.opp_id, c.old_odd, c.new_odd, c.old_enabled, c.new_enabled

    # Rozdiel 10669 -> snapshot 10670 sú presne zmeny, ktoré priniesla vynechaná správa.
    assert sorted(map(key, results[0].changes)) == sorted(key(c) for c in full_changes if c.version == 10670)
    state = {s.opp_id: (s.odd, s.betting_enabled, s.available) for s in feed.snapshot().selections()}
    assert state == {s.opp_id: (s.odd, s.betting_enabled, s.available) for s in full.snapshot().selections()}
    # Snapshot, ktorý nie je novší ako zdravý stav (pomalé getResponseBody v prehliadači), sa ignoruje –
    # inak by stav cúvol a ďalšia udalosť by vyzerala ako medzera.
    before = feed.snapshot()
    assert [(r.stream, r.version, r.status) for r in feed.load_odds(bundle.odds, 1.0)] == [("LMEG", 10655, "outdated")]
    assert feed.snapshot() == before
    # Snapshot zachytený uprostred prúdu (obnovenie stránky) ide cez ingest() ako SnapshotMessage.
    fresh_feed = TipsportFeed()
    statuses = [r.status for item in (SnapshotMessage("catalog", bundle.catalog, 1.0), msgs[0],
                                      SnapshotMessage("entities", bundle.entities, 2.0),
                                      SnapshotMessage("odds", bundle.odds, 3.0)) for r in fresh_feed.ingest(item)]
    assert statuses == ["snapshot", "buffered", "snapshot", "applied", "snapshot"], statuses
    assert not fresh_feed.needs_resync and fresh_feed.snapshot().entities.version == 10366
    # Neznámy tvar REST odpovede sa nahlási, ale zdravý stav potvrdený cez WebSocket nezhodí.
    assert fresh_feed.ingest(SnapshotMessage("odds", {"patches": []}, 4.0))[0].status == "invalid"
    assert not fresh_feed.needs_resync


def _test_other_session_and_errors() -> None:
    src = RecordedTipsportSource(FIXTURES)
    feed = TipsportFeed()
    feed.load(src.snapshots())
    before = feed.snapshot()
    # Záznam "asi" je iná relácia so staršími verziami – nesmie sa aplikovať na snapshot "tezt".
    other = RecordedTipsportSource(FIXTURES, updates="updates_asi_separate_session.jsonl")
    results = [feed.handle(m) for m in other.messages()]
    assert len(results) == 72 and {r.status for r in results} == {"outdated"}
    assert feed.snapshot() == before
    # Neaplikovateľný patch zneplatní kurzy; posledný platný stav ostane, no nie je dostupný.
    r = feed.handle(FeedMessage("LMEG", {"version": 10656, "patch": [
        {"op": "replace", "path": "/matchEventGroups/999/matchId", "value": 1}]}, 9.0))
    assert r.status == "invalid" and feed.snapshot().odds.stale and len(list(feed.snapshot().selections())) == 628
    assert not any(s.available for s in feed.snapshot().selections())
    # Bunka bez povinných polí (oppId…) je neznámy tvar – stav sa zneplatní, nič sa nedomýšľa.
    feed = TipsportFeed()
    feed.load(src.snapshots())
    r = feed.handle(FeedMessage("LMEG", {"version": 10656, "patch": [
        {"op": "replace", "path": "/matchEventGroups/0/eventGroups/0/cells/0/info", "value": {"odd": 2.0}}]}, 9.0))
    assert r.status == "invalid" and feed.snapshot().odds.stale and "oppId" in feed.snapshot().odds.stale_reason
    # Správa bez verzie alebo patchu je neplatná. Neplatné entity zneplatnia celý stav:
    # kurzy sú síce v poriadku, ale bez potvrdeného zápasu ich nesmie nikto považovať za aktuálne.
    feed = TipsportFeed()
    feed.load(src.snapshots())
    assert feed.handle(FeedMessage("LE", {"patch": []}, 9.0)).status == "invalid" and feed.snapshot().entities.stale
    assert not feed.snapshot().odds.stale and not any(s.available for s in feed.snapshot().selections())


def _test_socketio_frames() -> None:
    msg = parse_socketio_frame('42/LMEGIsk,["LMEG",{"version":1,"patch":[]}]', 5.0)
    assert (msg.namespace, msg.event, msg.payload, msg.received_at) == ("LMEGIsk", "LMEG", {"version": 1, "patch": []}, 5.0)
    msg = parse_socketio_frame('42/B,17["I","skp-wt6 4.4"]')   # s ack id
    assert (msg.namespace, msg.event, msg.payload) == ("B", "I", "skp-wt6 4.4"), msg
    # Riadiace rámce Engine.IO/Socket.IO nie sú udalosti.
    for frame in ('0{"sid":"x","pingInterval":25000}', "2", "3", "40/LEIsk,", '40/LEIsk,{"sid":"y"}', "41/LEIsk,"):
        assert parse_socketio_frame(frame) is None, frame
    # Binárne udalosti v zázname nie sú a bez príloh sa nedajú dekódovať.
    assert _raises(ValueError, parse_socketio_frame, '451-/X,["E",{"_placeholder":true,"num":0}]')
    assert _raises(ValueError, parse_socketio_frame, '42/LEIsk,["LE",{"version":1')
    # Prehratie surových rámcov "42/<namespace>,[event, payload]" dá rovnaký stav ako JSONL.
    src, msgs = _replay_messages()
    feed = TipsportFeed()
    feed.load(src.snapshots())
    for m in msgs:
        frame = f"42/{m.namespace}," + json.dumps([m.event, m.payload], ensure_ascii=False)
        assert feed.handle(parse_socketio_frame(frame, m.received_at)).status == "applied"
    assert feed.snapshot() == replay(src).snapshot
    # Ostatné udalosti (LEDC, LM, LSCBE…) parser nepodporuje a nemenia stav.
    ledc = parse_socketio_frame('42/LEIsk,["LEDC",{"entityAddedOrRemoved":true,"filterDataChanged":false}]')
    assert feed.handle(ledc).status == "ignored" and not feed.needs_resync


def run() -> None:
    _test_json_patch()
    _test_versions()
    _test_snapshot_join()
    _test_replay_tezt()
    _test_gap_and_resync()
    _test_other_session_and_errors()
    _test_socketio_frames()
    print("Tipsport live parser: testy prešli ✅")


if __name__ == "__main__":
    run()
