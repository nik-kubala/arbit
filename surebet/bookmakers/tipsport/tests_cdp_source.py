"""Regresné testy cell-exact zlučovania CDP zdroja Tipsportu (Vlna 2B) – offline, bez siete.

Pokryté zmluvné body zadania:
  * obálka `tipsport-cdp-upload/1` v `item.body` (aj pre GET): request_started_at vs captured_at;
    malformovaná nová obálka = fail closed; staré uploady konzervatívne (slabšia autorita);
  * cell-exact merge v2/v3/detail: čiastočná odpoveď nikdy nemaže; len autoritatívny úplný detail
    nahrádza vo svojom rozsahu; hlavička neobnovuje trhy; chýbajúci kolega výberu sa nestane
    akčným cez čerstvé razítko trhu (per-cell minimum);
  * explicitná suspensia (`active`/`bettingEnabled` false) sa prenáša presne;
  * via=chance / akýkoľvek tretí pôvod sa odmietne pre prematch-cdp (žiadna substitúcia);
  * SRL sa odfiltruje pri objavovaní; neznáme trhy ostávajú v kontrakte s note;
  * timestamps + role sú stabilné naprieč starým detailom a čerstvým bulkom;
  * review evidence hook a telemetria (native/classified/eligible, vek, expirované).

Spúšťa ich `python -m surebet.tests` (registry) aj samostatne.
"""
from __future__ import annotations

import json
import time

from ...ingestion.contract import OPEN, SUSPENDED, market_confirmed_at
from ...tipsport_feed.source import RECORDED_DIR
from .cdp_source import CaptureSource

ORIGIN = "https://www.tipsport.sk"
DETAIL_URL = f"{ORIGIN}/rest/offer/v3/matches/8424987?fromResults=false"
LIST_URL = f"{ORIGIN}/rest/offer/v2/offer?limit=1000"
BULK_URL = f"{ORIGIN}/rest/offer/v3/offer?limit=3000"
CAPTURE_AT = 1793867710.0
EID = "8424987"
# Natívne ID z reálneho detailu 8424987 (hádzaná): trh Výsledok zápasu a jeho tri bunky.
WIN_EVENT = 2295367321
WIN_OPPS = {"1": 2766116577, "0": 2766116578, "2": 2766116579}
TOTAL_EVENT = 2295367316                       # Počet gólov v zápase 59.5 (prvá čiara)
TOTAL_OPPS = {"over": 2766116567, "under": 2766116568}


def _load(*parts: str) -> dict:
    return json.loads((RECORDED_DIR.joinpath(*parts)).read_text(encoding="utf-8"))


def _clock(at: float):
    return lambda: at


def _rebase(data: dict, start: float) -> dict:
    """Záznam posunutý tak, aby zápas začínal v `start` (inak ho odreže čistenie starých).

    Syntetická fáza: archívny zápas nesie `inLive: true` aj keď je prematch – práve preto
    `inLive` fázu nedokazuje (docs/tipsport-prematch-discovery.md:194–195). Rebase preto doplní
    explicitné `inLive=false` a `ended=false`, aby mal fixture pozitívny dôkaz prematch fázy
    a mohol byť OPEN. Archívny súbor sa nemení – ide o syntetický doplnok testu."""
    from datetime import datetime, timedelta, timezone
    out = json.loads(json.dumps(data))
    stamp = datetime.fromtimestamp(start, tz=timezone(timedelta(hours=1))).strftime("%Y-%m-%dT%H:%M:%S.000+01:00")

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "dateClosed" and isinstance(value, str):
                    node[key] = stamp
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    def prematch_phase(node):
        if isinstance(node, dict):
            if isinstance(node.get("nameFull"), str) or node.get("eventTables"):
                node["inLive"] = False
                node["ended"] = False
            for value in node.values():
                prematch_phase(value)
        elif isinstance(node, list):
            for item in node:
                prematch_phase(item)
    walk(out)
    prematch_phase(out)
    return out


def _envelope(payload, *, started: float, captured: float, kind: str, scope: dict) -> str:
    return json.dumps({"schema": "tipsport-cdp-upload/1", "request_started_at": started,
                       "captured_at": captured, "kind": kind, "scope": scope, "payload": payload})


def _detail(at: float, *, started: float | None = None, start: float | None = None,
            mutate=None) -> dict:
    """Detail upload; `started` nastaví novú obálku, inak legacy tvar (body=None)."""
    data = _load("prematch", "match_detail_8424987.json")
    if start is not None:
        data = _rebase(data, start)
    if mutate:
        mutate(data)
    body = None
    if started is not None:
        body = _envelope(None, started=started, captured=at, kind="detail",
                         scope={"op": "v3/matches", "match_id": EID})
    return {"url": DETAIL_URL, "host": "www.tipsport.sk", "body": body,
            "data": data, "captured_at": at, "via": None}


def _list(at: float, *, started: float | None = None, start: float | None = None, name="supersport_20.json") -> dict:
    data = _load("prematch", "offers", name)
    if start is not None:
        data = _rebase(data, start)
    body = None
    if started is not None:
        body = _envelope({"type": "SUPERSPORT", "id": 20, "limit": 1000}, started=started, captured=at,
                         kind="discovery", scope={"op": "v2/offer", "type": "SUPERSPORT", "id": 20,
                                                  "page": 1, "limit": 1000, "continuation": False})
    return {"url": LIST_URL, "host": "www.tipsport.sk", "body": body,
            "data": data, "captured_at": at, "via": None}


def _bulk(at: float, *, started: float | None = None, view: str = "ASIAN_TOTAL_25",
          event: int = TOTAL_EVENT, opp_over: int = TOTAL_OPPS["over"], opp_under: int = TOTAL_OPPS["under"],
          odd_over: float | None = 1.9, odd_under: float | None = 2.0,
          enabled_over: bool = True, enabled_under: bool = True,
          include_under: bool = True, match: int = int(EID), start: float | None = None) -> dict:
    """Syntetický v3/offer upload zarovnaný na reálnu identitu detailu 8424987."""
    from datetime import datetime, timedelta, timezone
    when = (datetime.fromtimestamp(start, tz=timezone(timedelta(hours=1))).strftime("%Y-%m-%dT%H:%M:%S.000+01:00")
            if start is not None else "2026-11-05T20:00:00.000+01:00")
    cells = [{"id": opp_over, "eventId": event, "type": "o", "label": "Viac ako 59.5", "odd": odd_over,
              "bettingEnabled": enabled_over, "dateClosed": when}]
    if include_under:
        cells.append({"id": opp_under, "eventId": event, "type": "u", "label": "Menej ako 59.5",
                      "odd": odd_under, "bettingEnabled": enabled_under, "dateClosed": when})
    data = {"offerSuperSports": [{"id": {"superSportId": 20}, "name": "Hádzaná", "tabs": [{
        "matchView": view, "offerCompetitionAnnuals": [{"name": "Liga", "oppHeaders": ["viac", "menej"],
            "matches": [{"id": match, "url": f"/kurzy/zapas/a-b/{match}", "dateClosed": when,
                         "inLive": False, "ended": False,   # syntetický pozitívny dôkaz prematch fázy
                         "participantHome": "Viborg Ž", "participantVisiting": "Esbjerg Ž",
                         "oppRows": [{"oppsTab": cells}]}]}]}]}]}
    payload = {"filterByDate": False, "results": False, "limit": 3000,
               "matchViewFilters": [{"matchView": view, "id": {"superSportId": 20}}]}
    if started is not None:
        body = _envelope(payload, started=started, captured=at, kind="view",
                         scope={"op": "v3/offer", "match_view": view, "super_sport_ids": [20]})
    else:
        body = json.dumps(payload)                 # legacy: surové telo požiadavky bez obálky
    return {"url": BULK_URL, "host": "www.tipsport.sk", "body": body,
            "data": data, "captured_at": at, "via": None}


_VIEWS: dict[int, dict] = {}


def _fx(src: CaptureSource, eid: str = EID):
    """Kumulatívny pohľad cez skutočné dávky: kontrakt je delta-stream (nezmenené zápasy sa
    neposielajú znova), test ale potrebuje plný stav – dávky sa skladajú rovnako ako store."""
    view = _VIEWS.setdefault(id(src), {})
    for batch in src.collect():
        for fixture in batch.fixtures:
            view[fixture.id] = fixture
        for removed in batch.removed:
            view.pop(removed, None)
    return view.get(eid)


def _market(fx, event: int):
    return next((m for m in fx.markets if m.id == str(event)), None)


def _sel(market, opp: int):
    return next((s for s in market.selections if s.id == str(opp)), None)


def _evidence(sel) -> dict:
    return (sel.extra.get("cdp") or {}) if sel is not None else {}


# ------------------------------------------------------------------ obálka a časové preteky
def test_envelope_started_governs_race_against_capture_order():
    """Novšia obálka podľa captured_at, ale STARŠIA podľa request_started_at nesmie vyhrať preteky."""
    now = CAPTURE_AT + 4000.0
    src = CaptureSource(clock=_clock(now))
    start = now + 7200.0
    # Detail: pomalý request (started 100, captured 130). Bulk: rýchly (started 110, captured 112),
    # ale nahraný neskôr. Podľa capture poradia by bulk vyzeral novší; podľa started nie je jednoznačne
    # novší – pre bunku, ktorú obaja nesú, vyhráva dôkaz s neskorším started.
    assert src.accept(_detail(130.0 + CAPTURE_AT - CAPTURE_AT, started=100.0, start=start)) is None
    detail_fx = _fx(src)
    total = _market(detail_fx, TOTAL_EVENT)
    assert total is not None, "detail musí dať trh totals"
    over_before = _sel(total, TOTAL_OPPS["over"])
    assert over_before is not None and over_before.price == 1.68
    # Bulk s started 110 (novší než detail started 100): jeho cena vyhráva pre over bunku.
    assert src.accept(_bulk(112.0, started=110.0, odd_over=2.5, start=start)) is None
    fx = _fx(src)
    over = _sel(_market(fx, TOTAL_EVENT), TOTAL_OPPS["over"])
    assert over.price == 2.5, "bulk so started po detail started potvrdzuje novšiu cenu"
    # Opakovanie toho istého bulk dopytu s oneskoreným uploadom (starší started) nesmie vrátiť cenu späť.
    assert src.accept(_bulk(150.0, started=95.0, odd_over=1.01, start=start)) is None
    fx = _fx(src)
    over = _sel(_market(fx, TOTAL_EVENT), TOTAL_OPPS["over"])
    assert over.price == 2.5, "starší started nesmie prepísať novší dôkaz ani pri novšom captured_at"


def test_envelope_malformed_fails_closed():
    now = CAPTURE_AT + 100.0
    src = CaptureSource(clock=_clock(now))
    start = now + 7200.0
    for bad in (
        json.dumps({"schema": "tipsport-cdp-upload/1", "captured_at": 5.0, "payload": None}),   # bez started
        json.dumps({"schema": "tipsport-cdp-upload/1", "request_started_at": "100", "payload": None}),
        json.dumps({"schema": "tipsport-cdp-upload/1", "request_started_at": -3.0, "payload": None}),
        json.dumps({"schema": "tipsport-cdp-upload/2", "request_started_at": 100.0, "payload": None}),
        "{not json",
    ):
        code = src.accept({"url": DETAIL_URL, "host": "www.tipsport.sk", "body": bad,
                           "data": _load("prematch", "match_detail_8424987.json"),
                           "captured_at": now, "via": None})
        assert code == "bad_envelope", (bad[:60], code)
    assert src.status()["rejected"]["bad_envelope"] == 5
    assert src.collect() == [], "malformed obálka nesmie zanechať žiadny stav"


def test_legacy_upload_has_weaker_authority_but_is_accepted():
    """Legacy upload (bez obálky) sa prijme; jeho neznámy started nesmie vyhrať proti kotvenému dôkazu."""
    now = CAPTURE_AT + 4000.0
    src = CaptureSource(clock=_clock(now))
    start = now + 7200.0
    assert src.accept(_detail(200.0, started=200.0, start=start)) is None
    assert src.accept(_bulk(210.0, started=210.0, odd_over=2.5, start=start)) is None
    fx = _fx(src)
    assert _sel(_market(fx, TOTAL_EVENT), TOTAL_OPPS["over"]).price == 2.5
    # Legacy bulk (bez started) s novším captured_at: nevie sa kotviť, cenu nemení…
    assert src.accept(_bulk(300.0, odd_over=1.01, start=start)) is None
    fx = _fx(src)
    over = _sel(_market(fx, TOTAL_EVENT), TOTAL_OPPS["over"])
    assert over.price == 1.01, "bez konfliktu kotvených dôkazov je legacy najnovšie pozorovanie"
    ev = _evidence(over)
    assert ev.get("request_started_at") is None and ev.get("legacy") is True, \
        "legacy dôkaz sa označí, aby ho shared validator nečítal ako kotvený"
    # …ale kotvený dôkaz so started pred legacy captured ho zasa legálne prehrá.
    assert src.accept(_bulk(320.0, started=250.0, odd_over=2.7, start=start)) is None
    fx = _fx(src)
    # Kotvený dôkaz, ktorého started je PRED legacy captured, je v nejednoznačnom poradí
    # (jeho interval [250, 320] sa prekrýva s hranicou ~300 legacy dôkazu) – nesmie ho nahradiť.
    assert src.accept(_bulk(320.0, started=250.0, odd_over=2.7, start=start)) is None
    fx = _fx(src)
    assert _sel(_market(fx, TOTAL_EVENT), TOTAL_OPPS["over"]).price == 1.01, \
        "nejednoznačné poradie: existujúci dôkaz ostáva (obaja scenáre sú konzistentné)"
    # Až prísne novší started (po legacy captured) dokazuje poradie a legálne prehráva.
    assert src.accept(_bulk(340.0, started=305.0, odd_over=2.7, start=start)) is None
    fx = _fx(src)
    assert _sel(_market(fx, TOTAL_EVENT), TOTAL_OPPS["over"]).price == 2.7


def test_confirmed_at_is_request_started_not_captured():
    now = CAPTURE_AT + 4000.0
    src = CaptureSource(clock=_clock(now))
    start = now + 7200.0
    assert src.accept(_detail(1130.0, started=1000.0, start=start)) is None
    fx = _fx(src)
    total = _market(fx, TOTAL_EVENT)
    at, prov = market_confirmed_at(fx, total)
    assert at == 1000.0 and prov == "market", (at, prov)
    ev = _evidence(_sel(total, TOTAL_OPPS["over"]))
    assert ev["confirmed_at"] == 1000.0 and ev["captured_at"] == 1130.0


# ------------------------------------------------------------------ per-cell minimum a chýbajúci kolega
def test_partial_row_never_confirms_missing_peer():
    """Bulk vráti len over bunku: trh sa neomladi cez razítko odpovede; leg under ostáva starý."""
    now = CAPTURE_AT + 4000.0
    src = CaptureSource(clock=_clock(now))
    start = now + 7200.0
    assert src.accept(_detail(1000.0, started=1000.0, start=start)) is None
    # Čiastočný bulk (bez under) o 200 s neskôr.
    assert src.accept(_bulk(1200.0, started=1200.0, include_under=False, odd_over=2.9, start=start)) is None
    fx = _fx(src)
    total = _market(fx, TOTAL_EVENT)
    over, under = _sel(total, TOTAL_OPPS["over"]), _sel(total, TOTAL_OPPS["under"])
    assert over.price == 2.9, "vrátená bunka sa aktualizuje"
    assert _evidence(over)["confirmed_at"] == 1200.0
    assert _evidence(under)["confirmed_at"] == 1000.0, "nevrátený kolega si drží staré potvrdenie"
    at, _ = market_confirmed_at(fx, total)
    assert at == 1000.0, "trh je čerstvý len tak, ako jeho najstaršia ponúkaná bunka"


def test_full_row_refreshes_whole_market():
    now = CAPTURE_AT + 4000.0
    src = CaptureSource(clock=_clock(now))
    start = now + 7200.0
    assert src.accept(_detail(1000.0, started=1000.0, start=start)) is None
    assert src.accept(_bulk(1200.0, started=1200.0, odd_over=2.9, odd_under=2.1, start=start)) is None
    fx = _fx(src)
    at, _ = market_confirmed_at(fx, _market(fx, TOTAL_EVENT))
    assert at == 1200.0, "riadok s oboma explicitnými bunkami obnoví celý trh"


def test_header_without_cells_does_not_renew_any_market():
    """Zoznam, ktorý zápas len objaví (trimmed bez cien), nesmie omladiť žiadny trh."""
    now = CAPTURE_AT + 4000.0
    src = CaptureSource(clock=_clock(now))
    start = now + 7200.0
    assert src.accept(_detail(1000.0, started=1000.0, start=start)) is None
    fx = _fx(src)
    before = {m.id: market_confirmed_at(fx, m)[0] for m in fx.markets}
    assert before, "detail musí dať trhy"
    # Novší trimmed zoznam (bez buniek = bez cien) pre ten istý zápas.
    trimmed = _list(1500.0, started=1500.0, start=start)
    def strip_cells(node):
        if isinstance(node, dict):
            node.pop("oppRows", None)
            for value in node.values():
                strip_cells(value)
        elif isinstance(node, list):
            for item in node:
                strip_cells(item)
    strip_cells(trimmed["data"])
    assert src.accept(trimmed) is None
    fx = _fx(src)
    after = {m.id: market_confirmed_at(fx, m)[0] for m in fx.markets}
    assert after == before, "hlavičková aktualizácia nesmie zmeniť potvrdenie žiadneho trhu"


# ------------------------------------------------------------------ čiastočné nikdy nemaže, detail áno
def test_newer_partial_reply_without_row_never_deletes_market():
    now = CAPTURE_AT + 4000.0
    src = CaptureSource(clock=_clock(now))
    start = now + 7200.0
    assert src.accept(_detail(1000.0, started=1000.0, start=start)) is None
    assert src.accept(_bulk(1100.0, started=1100.0, start=start)) is None
    fx = _fx(src)
    assert _market(fx, TOTAL_EVENT) is not None
    # Novšia odpoveď pohľadu, v ktorej zápas vôbec nie je: nič sa nemaže.
    empty = _bulk(1200.0, started=1200.0, start=start)
    empty["data"]["offerSuperSports"][0]["tabs"][0]["offerCompetitionAnnuals"][0]["matches"] = []
    assert src.accept(empty) is None
    fx = _fx(src)
    assert _market(fx, TOTAL_EVENT) is not None, "čiastočný pohľad nikdy nemaže trhy"
    at, _ = market_confirmed_at(fx, _market(fx, TOTAL_EVENT))
    assert at == 1100.0, "ani potvrdenie sa nehýbe"


def test_complete_detail_replaces_in_scope_and_drops_absent_market():
    """Novší úplný detail je autorita: trh, ktorý v ňom nie je (a nemá novší view dôkaz), zaniká."""
    now = CAPTURE_AT + 4000.0
    src = CaptureSource(clock=_clock(now))
    start = now + 7200.0
    assert src.accept(_detail(1000.0, started=1000.0, start=start)) is None
    fx = _fx(src)
    assert _market(fx, TOTAL_EVENT) is not None
    # Novší detail bez totals tabulky (zápas ich prestáva ponúkať).
    def drop_totals(data):
        tables = data["match"]["eventTables"]
        data["match"]["eventTables"] = [t for t in tables if t.get("eventStatId") != "ASIAN_TOTAL-1/1"]
        for group in data["match"].get("eventTableGroups") or []:
            group["tableIds"] = [tid for tid in group.get("tableIds") or () if tid != "ttotal_2w_gp1-1"]
    assert src.accept(_detail(2000.0, started=2000.0, start=start, mutate=drop_totals)) is None
    fx = _fx(src)
    assert _market(fx, TOTAL_EVENT) is None, "autoritatívny úplný detail nahradil rozsah"
    winner = _market(fx, WIN_EVENT)
    assert winner is not None and market_confirmed_at(fx, winner)[0] == 2000.0


def test_incomplete_detail_never_replaces_scope():
    """Detail, ktorý nespĺňa dôkaz úplnosti (GROUP_ALL chýba), zlúči bunky, ale nemaže nič."""
    now = CAPTURE_AT + 4000.0
    src = CaptureSource(clock=_clock(now))
    start = now + 7200.0
    assert src.accept(_detail(1000.0, started=1000.0, start=start)) is None
    def break_complete(data):
        tables = data["match"]["eventTables"]
        data["match"]["eventTables"] = [t for t in tables if t.get("eventStatId") != "ASIAN_TOTAL-1/1"]
        # GROUP_ALL zostáva nedotknutý -> tableIds už nepokrývajú eventTables len čiastočne;
        # úplnosť tu znemožní vynechanie tabuľky z GROUP_ALL tableIds… preto tableIds rozšírime
        # o neexistujúcu tabuľku: GROUP_ALL ⊄ eventTables => neúplný.
        for group in data["match"].get("eventTableGroups") or []:
            if group.get("groupId") == "GROUP_ALL":
                group["tableIds"] = list(group.get("tableIds") or ()) + ["tid_missing_1"]
    assert src.accept(_detail(2000.0, started=2000.0, start=start, mutate=break_complete)) is None
    fx = _fx(src)
    assert _market(fx, TOTAL_EVENT) is not None, "neúplný detail nesmie vymazať trh"
    assert fx.complete is False, "zápas bez dôkazu úplnosti nemôže tvrdiť complete"


def test_late_detail_started_before_newer_view_preserves_view_cells():
    """C5 poradie: detail so started pred čerstvým bulkom zachová bulk potvrdené bunky."""
    now = CAPTURE_AT + 4000.0
    src = CaptureSource(clock=_clock(now))
    start = now + 7200.0
    assert src.accept(_bulk(1100.0, started=1100.0, odd_over=2.9, include_under=False, start=start)) is None
    # Detail oneskorený: started 1000 < bulk started 1100, captured až 1200.
    assert src.accept(_detail(1200.0, started=1000.0, start=start)) is None
    fx = _fx(src)
    over = _sel(_market(fx, TOTAL_EVENT), TOTAL_OPPS["over"])
    assert over.price == 2.9, "novšie potvrdený čiastkový prehľad sa zachováva"
    assert _evidence(over)["confirmed_at"] == 1100.0
    # Cena v detaile (1.68) prehrala, ale druhá bunka z detailu, ktorú bulk nemal, ostáva z detailu.
    under = _sel(_market(fx, TOTAL_EVENT), TOTAL_OPPS["under"])
    assert under.price == 2.06 and _evidence(under)["confirmed_at"] == 1000.0


def test_failed_or_unsupported_never_deletes():
    """Odmietnuté uploady (parse chyba, orezaný detail) nemenia zozbieraný stav."""
    now = CAPTURE_AT + 4000.0
    src = CaptureSource(clock=_clock(now))
    start = now + 7200.0
    assert src.accept(_detail(1000.0, started=1000.0, start=start)) is None
    markets_before = len(_fx(src).markets)
    broken = _detail(1100.0, started=1100.0, start=start)
    broken["data"] = {"match": {"id": 8424987}}          # neúplné telo
    code = src.accept(broken)
    assert code is not None, "neúplný detail sa odmietne"
    trimmed = _detail(1200.0, started=1200.0, start=start)
    for key in ("superSportId", "competitionId"):
        trimmed["data"]["match"].pop(key, None)
    assert src.accept(trimmed) == "trimmed_detail"
    fx = _fx(src)
    assert len(fx.markets) == markets_before, "zlyhanie nikdy nemaže ani nemení trhy"


# ------------------------------------------------------------------ explicitná suspensia a stabilita
def test_explicit_suspension_is_exact_not_padded():
    now = CAPTURE_AT + 4000.0
    src = CaptureSource(clock=_clock(now))
    start = now + 7200.0
    assert src.accept(_detail(1000.0, started=1000.0, start=start)) is None
    assert src.accept(_bulk(1100.0, started=1100.0, enabled_over=False, odd_over=None, start=start)) is None
    fx = _fx(src)
    total = _market(fx, TOTAL_EVENT)
    over = _sel(total, TOTAL_OPPS["over"])
    assert over.status == SUSPENDED and not over.offered, "explicitne zamknutá bunka sa neponúka"
    under = _sel(total, TOTAL_OPPS["under"])
    assert under.status == OPEN and under.offered, "susedná bunka ostáva otvorená"


def test_roles_and_timestamps_stable_across_old_detail_and_fresh_bulk():
    """Roly sa počítajú zo štruktúry detailu; čerstvý bulk mení len cenu a čas, nie rolu ani názov."""
    now = CAPTURE_AT + 4000.0
    src = CaptureSource(clock=_clock(now))
    start = now + 7200.0
    assert src.accept(_detail(1000.0, started=1000.0, start=start)) is None
    fx0 = _fx(src)
    win0 = _market(fx0, WIN_EVENT)
    roles0 = {s.id: s.role for s in win0.selections}
    names0 = {s.id: s.name for s in win0.selections}
    assert roles0[str(WIN_OPPS["1"])] == "home" and roles0[str(WIN_OPPS["0"])] == "draw"
    # Čerstvý bulk nesúci iné labely pre tie isté bunky (napr. zobrazené meno tímu).
    assert src.accept(_bulk(2000.0, started=2000.0, odd_over=2.9, odd_under=2.1, start=start)) is None
    fx = _fx(src)
    win = _market(fx, WIN_EVENT)
    assert win is not None, "bulk iného trhu nesmie zahodiť víťazný trh"
    roles1 = {s.id: s.role for s in win.selections}
    names1 = {s.id: s.name for s in win.selections}
    assert roles1 == roles0 and names1 == names0, "roly ani názvy sa bulkom nepreklasifikujú"
    total = _market(fx, TOTAL_EVENT)
    assert total is not None and _sel(total, TOTAL_OPPS["over"]).price == 2.9


def test_cell_evidence_in_selection_extra_for_shared_validator():
    now = CAPTURE_AT + 4000.0
    src = CaptureSource(clock=_clock(now))
    start = now + 7200.0
    assert src.accept(_detail(1000.0, started=1000.0, start=start)) is None
    assert src.accept(_bulk(1100.0, started=1100.0, odd_over=2.9, include_under=False, start=start)) is None
    fx = _fx(src)
    over = _sel(_market(fx, TOTAL_EVENT), TOTAL_OPPS["over"])
    ev = _evidence(over)
    assert ev["confirmed_at"] == 1100.0 and ev["captured_at"] == 1100.0
    assert ev["request_started_at"] == 1100.0 and ev["channel"] == "v3/offer"
    assert "changed_at" in ev and ev["changed_at"] <= ev["confirmed_at"]
    under = _sel(_market(fx, TOTAL_EVENT), TOTAL_OPPS["under"])
    assert _evidence(under)["channel"] == "v3/matches", "nevrátená bunka drží pôvod dôkazu detailu"


# ------------------------------------------------------------------ third party a SRL
def test_chance_and_any_third_party_rejected():
    now = CAPTURE_AT + 100.0
    src = CaptureSource(clock=_clock(now))
    start = now + 7200.0
    for item in (
        dict(_detail(1.0, started=1.0, start=start), via="chance"),
        dict(_list(2.0, started=2.0, start=start), via="chance"),
        dict(_bulk(3.0, started=3.0, start=start), via="chance"),
        dict(_detail(4.0, started=4.0, start=start), via="other-brand"),
    ):
        assert src.accept(item) == "third_party_origin", item["via"]
    assert src.status()["rejected"]["third_party_origin"] == 4
    assert src.collect() == [], "žiadna substitúcia: tretia strana nevytvára ani nepotvrdzuje ceny"


def test_srl_filtered_at_discovery():
    now = CAPTURE_AT + 100.0
    src = CaptureSource(clock=_clock(now))
    start = now + 7200.0
    data = _rebase(_load("prematch", "offers", "supersport_20.json"), start)
    first = data["offerSuperSports"][0]["tabs"][0]["offerCompetitionAnnuals"][0]
    first["matches"][0]["competition"] = "Futbal SRL - Simulated Reality League"
    srl_id = str(first["matches"][0]["id"])
    item = {"url": LIST_URL, "host": "www.tipsport.sk", "body": None, "data": data,
            "captured_at": 10.0, "via": None}
    assert src.accept(item) is None
    batch, = src.collect()
    ids = {fx.id for fx in batch.fixtures}
    assert srl_id not in ids, "SRL zápas sa odfiltruje pri objavovaní"
    assert len(ids) >= 1, "ostatné zápasy ostávajú"
    assert src.status()["filtered_srl_events"] == 1


# ------------------------------------------------------------------ neznáme zostávajú, telemetria, review
def test_unknown_view_only_market_is_retained_unclassified():
    now = CAPTURE_AT + 4000.0
    src = CaptureSource(clock=_clock(now))
    start = now + 7200.0
    assert src.accept(_detail(1000.0, started=1000.0, start=start)) is None
    # Bulk nesie eventId, ktorý detail nepozná (iný, neznámy trh).
    assert src.accept(_bulk(1100.0, started=1100.0, event=999000001, opp_over=999000002,
                            opp_under=999000003, start=start)) is None
    fx = _fx(src)
    unknown = _market(fx, 999000001)
    assert unknown is not None, "neznámy trh zo view ostáva v kontrakte"
    assert unknown.semantics is None and unknown.note, "bez dôkazu nemá význam, ale má dôvod"
    known = _market(fx, WIN_EVENT)
    assert known is not None and market_confirmed_at(fx, known)[0] == 1000.0, \
        "cudzí trh neomladiť nemôže"


def test_telemetry_native_classified_eligible_and_expired():
    now = CAPTURE_AT + 4000.0
    src = CaptureSource(clock=_clock(now))
    start = now + 7200.0
    assert src.accept(_detail(1000.0, started=1000.0, start=start)) is None
    st = src.status()
    tel = st.get("telemetry") or {}
    for key in ("native_markets_count", "native_selections_count", "classified_markets_count",
                    "eligible_markets_count", "eligible_selections_count", "market_confirmed_age_sec",
                    "expired_markets_count", "filtered_srl_events_count"):
        assert key in tel, key
    assert tel["native_markets_count"] > 0 and tel["native_selections_count"] > 0
    ages = tel["market_confirmed_age_sec"]
    assert ages["p50"] >= 0 and ages["max"] >= ages["p50"]
    # Po 400 s od detailu je všetko expirované.
    src2 = CaptureSource(clock=_clock(now + 400.0))
    assert src2.accept(_detail(1000.0, started=1000.0, start=start)) is None
    tel2 = src2.status()["telemetry"]
    assert tel2["expired_markets_count"] == tel2["native_markets_count"] > 0
    assert tel2["eligible_markets_count"] == 0, "expirované nie je eligible"


def test_review_evidence_groups_unclassified_with_native_ids():
    now = CAPTURE_AT + 4000.0
    src = CaptureSource(clock=_clock(now))
    start = now + 7200.0
    assert src.accept(_detail(1000.0, started=1000.0, start=start)) is None
    assert src.accept(_bulk(1100.0, started=1100.0, event=999000001, opp_over=999000002,
                            opp_under=999000003, start=start)) is None
    evidence = src.review_evidence()
    assert evidence, "neklasifikované trhy musia mať review záznam"
    row = next((r for r in evidence if str(r.get("native_market_id")) == "999000001"), None)
    assert row is not None, evidence
    assert row["bookmaker"] == "TipsportSK" and row["category"] == "market_classification"
    assert row.get("sample_selections") and row.get("reason")
    assert str(row.get("native_event_id")) == EID


def test_archive_group_all_covers_tables_with_real_boxes_and_cells():
    """Archívny detail 8424987 musí mať GROUP_ALL presne nad eventTables a každá tabuľka
    reálne boxy s bunkami s natívnymi ID – inak testy zlučovania nedokazujú nič o reálnych dátach."""
    match = _load("prematch", "match_detail_8424987.json")["match"]
    tables = match["eventTables"]
    table_ids = {str(t["id"]) for t in tables}
    assert len(table_ids) == len(tables) > 0, "tabuľky majú jednoznačné ID"
    group_all = next((g for g in match["eventTableGroups"] if g.get("groupId") == "GROUP_ALL"), None)
    assert group_all is not None, "archív nemá GROUP_ALL – úplnosť detailu by nebola overiteľná"
    declared = {str(tid) for tid in group_all["tableIds"]}
    assert declared and declared == table_ids, (declared - table_ids, table_ids - declared)
    cells = 0
    for table in tables:
        assert table.get("boxes"), f"tabuľka {table['id']} nemá boxy"
        for box in table["boxes"]:
            assert box.get("cells"), f"box {box.get('id')} nemá bunky"
            for cell in box["cells"]:
                assert isinstance(cell.get("id"), int) and isinstance(cell.get("eventId"), int), cell
                cells += 1
    assert cells == 40, f"archívny detail má mať 40 buniek, nie {cells}"



# ------------------------------------------------------------------ fáza zápasu (fail closed)
def test_archive_prematch_truth_is_ambiguous_inlive_true():
    """Archívny detail aj v2 riadky nesú `inLive: true` na prematch zápasoch – dôkaz, že
    `inLive` samotné fázu nedokazuje. Tento invariant drží zdroj fail-closed."""
    detail = _load("prematch", "match_detail_8424987.json")["match"]
    assert detail.get("inLive") is True, "archívny prematch detail má inLive=true (dôkaz nejednoznačnosti)"
    rows = []
    def walk(node):
        if isinstance(node, dict):
            if isinstance(node.get("nameFull"), str) and "oppRows" in node:
                rows.append(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)
    walk(_load("prematch", "offers", "supersport_20.json"))
    assert rows and any(row.get("inLive") is True for row in rows), \
        "aspoň jeden prematch riadok archívu má inLive=true"


def test_ambiguous_phase_is_not_open_but_still_collected():
    """Detail z archívu (inLive=true, bez ended) je diagnostický: trhy sa zozbierajú,
    ale zápas NIE je OPEN – nevojde do arbitráže ani verifikácie."""
    now = CAPTURE_AT + 100.0
    src = CaptureSource(clock=_clock(now))
    start = now + 7200.0
    item = _detail(1000.0, started=1000.0, start=start)
    def strip_phase(data):
        data["match"]["inLive"] = True
        data["match"].pop("ended", None)
    item["data"] = _rebase(item["data"], start)
    strip_phase(item["data"])
    assert src.accept(item) is None
    fx = _fx(src)
    assert fx is not None and fx.markets, "diagnostický zber beží aj pri nejednoznačnej fáze"
    assert fx.status == "suspended", f"nejednoznačná fáza nesmie byť OPEN: {fx.status}"
    assert fx.extra.get("phase_evidence"), "dôvod fázy je viditeľný pre diagnostiku"


def test_explicit_prematch_phase_is_open():
    now = CAPTURE_AT + 100.0
    src = CaptureSource(clock=_clock(now))
    start = now + 7200.0
    assert src.accept(_detail(1000.0, started=1000.0, start=start)) is None
    fx = _fx(src)
    assert fx.status == "open", f"explicitné inLive=false + nezačatý = OPEN: {fx.status}"


def test_started_fixture_closes_and_leaves_plan():
    """Zápas, ktorého začiatok už prebehol, je CLOSED (receiverova doména) a vypadne z fronty detailov."""
    now = CAPTURE_AT + 100.0
    src = CaptureSource(clock=_clock(now))
    past = now - 1200.0
    item = _detail(1000.0, started=1000.0, start=past)
    assert src.accept(item) is None
    fx = _fx(src)
    assert fx.status == "closed", f"začatý zápas musí byť CLOSED: {fx.status}"
    assert EID not in src.plan(now)["wanted"], "začatý zápas sa v prematch pláne nepýta"


def test_ended_fixture_closes_without_deleting_markets():
    now = CAPTURE_AT + 100.0
    src = CaptureSource(clock=_clock(now))
    start = now + 7200.0
    def ended(data):
        data["match"]["ended"] = True
    assert src.accept(_detail(1000.0, started=1000.0, start=start, mutate=ended)) is None
    fx = _fx(src)
    assert fx.status == "closed", f"ended=true = CLOSED: {fx.status}"
    assert len(fx.markets) == 14, "fáza mení open stav, nie mazanie trhov"
    assert EID not in src.plan(now)["wanted"]

def test_newer_header_changes_phase_without_touching_older_markets():
    now = CAPTURE_AT
    src = CaptureSource(clock=_clock(now))
    src.accept(_detail(now - 10, started=now - 11, start=now + 7200))
    item = _bulk(now, started=now - 1, start=now + 7200)
    match = item["data"]["offerSuperSports"][0]["tabs"][0]["offerCompetitionAnnuals"][0]["matches"][0]
    match["postponed"] = True
    match["oppRows"] = []
    src.accept(item)
    fx = _fx(src)
    assert fx.status == SUSPENDED and _market(fx, WIN_EVENT).confirmed_at == now - 11


def test_empty_group_or_partial_detail_cannot_erase_sibling():
    now = CAPTURE_AT
    src = CaptureSource(clock=_clock(now))
    src.accept(_detail(now - 10, started=now - 11, start=now + 7200))
    item = _detail(now, started=now - 1, start=now + 7200)
    match = item["data"]["match"]
    match["eventTables"] = match["eventTables"][:1]
    match["eventTables"][0]["boxes"][0]["cells"] = match["eventTables"][0]["boxes"][0]["cells"][:1]
    match["eventTableGroups"] = [{"groupId": "GROUP_ALL", "tableIds": []}]
    src.accept(item)
    fx = _fx(src)
    assert not fx.complete and len(fx.markets) == 14 and len(_market(fx, WIN_EVENT).selections) == 3


def test_broken_padding_does_not_hide_valid_view_cells():
    src = CaptureSource(clock=_clock(CAPTURE_AT))
    item = _bulk(CAPTURE_AT, started=CAPTURE_AT - 1)
    annual = item["data"]["offerSuperSports"][0]["tabs"][0]["offerCompetitionAnnuals"][0]
    annual["matches"][0]["oppRows"][0]["oppsTab"].append({"label": "–"})
    assert src.accept(item) is None
    assert _sel(_market(_fx(src), TOTAL_EVENT), TOTAL_OPPS["over"]).price == 1.9


def test_future_envelope_or_foreign_url_never_becomes_price():
    now = CAPTURE_AT
    src = CaptureSource(clock=_clock(now))
    item = _detail(now, started=now - 1)
    env = json.loads(item["body"])
    env["captured_at"] = env["request_started_at"] = now + 86400
    bad = {**item, "body": json.dumps(env)}
    assert src.accept(bad) and not src.collect()
    assert src.accept({**item, "url": DETAIL_URL.replace("www.tipsport.sk", "example.invalid")}) and not src.collect()


def test_explicit_offer_participants_survive_without_detail():
    # Syntetická ponuka s natívnymi poliami z archívu; zoznam bez týchto polí nie je vyvrátením.
    now = CAPTURE_AT
    src = CaptureSource(clock=_clock(now))
    match = _detail(now)["data"]["match"]
    item = _bulk(now, started=now - 1, start=now + 7200)
    row = item["data"]["offerSuperSports"][0]["tabs"][0]["offerCompetitionAnnuals"][0]["matches"][0]
    for key in ("nameFull", "homeParticipants", "visitingParticipants"):
        row[key] = match[key]
    assert src.accept(item) is None
    assert _fx(src).participant_ids == ("team:36207", "team:45703")


def test_detail_teams_survive_lost_header_race():
    """Preteky hlavičiek: zoznam s novším kľúčom aplikovaný pred pomalým detailom získa hlavičku,
    ale účastnícke ID (nesie ich len detail) sa nesmú stratiť – držia sa v zázname detailu.
    Pred opravou: `participant_ids` bolo None presne podľa poradia uploadov."""
    now = CAPTURE_AT + 4000.0
    start = now + 7200.0
    # Najprv dôkaz, že rovnaké uploady v priamom poradí ID nesú (záznam detailu ich má).
    src = CaptureSource(clock=_clock(now))
    assert src.accept(_detail(100.0, started=99.5, start=start)) is None
    assert src.accept(_list(200.0, started=199.5, start=start)) is None
    fx = _fx(src)
    assert fx.participant_ids == ("team:36207", "team:45703")
    # Preteky: zoznam s novším started sa aplikuje skôr, pomalý detail (starší started) príde po ňom.
    src2 = CaptureSource(clock=_clock(now))
    assert src2.accept(_list(200.0, started=199.5, start=start)) is None
    assert src2.accept(_detail(150.0, started=100.0, start=start)) is None
    fx2 = _fx(src2)
    assert fx2 is not None and len(fx2.markets) == 14, "štruktúra detailu sa aplikuje aj po prehranej hlavičke"
    assert fx2.participant_ids == ("team:36207", "team:45703"), \
        "účastnícke ID detailu nesmú závisieť od poradia uploadov hlavičiek"
    assert not fx2.identity_conflict


def test_newer_detail_without_participants_clears_stale_ids():
    """Detail je jediná autorita účastníckych ID: najnovší detail bez nich znamená žiadne ID,
    nie zdedené staré (tie by vyzerali ako aktuálny doklad, ktorý natívna odpoveď už nepotvrdzuje)."""
    now = CAPTURE_AT + 4000.0
    start = now + 7200.0
    src = CaptureSource(clock=_clock(now))
    assert src.accept(_detail(100.0, started=99.5, start=start)) is None
    assert _fx(src).participant_ids == ("team:36207", "team:45703")

    def strip(data):
        data["match"].pop("homeParticipants", None)
        data["match"].pop("visitingParticipants", None)
    assert src.accept(_detail(200.0, started=199.5, start=start, mutate=strip)) is None
    fx = _fx(src)
    assert fx.participant_ids is None and not fx.identity_conflict, \
        "novší detail bez účastníkov zahodí zastarané ID, nenechá ich visieť"


def _soccer_detail(at, *, mutate=None):
    from pathlib import Path
    raw = json.loads((Path(__file__).parent / "fixtures/replay/detail_control_8485447.trim.json").read_text())
    data = _rebase(raw["body"], CAPTURE_AT + 7200)
    table = next(t for t in data["match"]["eventTables"] if t["eventStatId"] == "ASIAN_TOTAL-1/1")
    box = next(b for b in table["boxes"] if b["id"] == "b2296183812")
    if mutate:
        mutate(data["match"], table, box)
    return {"url": ORIGIN + raw["path"], "host": "www.tipsport.sk", "data": data, "captured_at": at,
            "body": _envelope(None, started=at, captured=at, kind="detail",
                              scope={"op": "v3/matches", "match_id": "8485447"}), "via": None}


def _replay_upload(stem, started, captured):
    from pathlib import Path
    raw = json.loads((Path(__file__).parent / "fixtures/replay" / (stem + ".trim.json")).read_text())
    detail = "match" in raw["body"]
    scope = {"op": "v3/matches", "match_id": "8485447"} if detail else {"op": "v2/offer"}
    return {"url": ORIGIN + raw["path"], "host": "www.tipsport.sk", "data": raw["body"],
            "captured_at": captured, "body": _envelope(None, started=started, captured=captured,
                                                       kind="detail" if detail else "discovery", scope=scope)}


_REPLAY_AT = 1794841497.0
_EARLY = "detail_probe_8485447_early"
_LIST = "offer_default_competition3108"
_TOTAL = "offer_view_asian_total_25"


def _replay_row(item):
    from .cdp_source import _grid
    return next(m for m, *_ in _grid(item["data"]) if m["id"] == 8485447)


def _replay_steps(*items):
    """Reálne dávky vrátane deltových potvrdení, s hodinami v čase záznamu."""
    from ...ingestion import testkit
    from ...ingestion.contract import batch_problems
    from ...ingestion.store import OddsStore
    now = _REPLAY_AT + 20
    src = CaptureSource(clock=lambda: now)
    store = OddsStore(clock=lambda: now)
    for item in items:
        assert src.accept(item) is None
        batch, = src.collect()
        assert not batch_problems(batch) and store.apply(batch).status == "applied"
        fx = next(f for f in store.changes("TipsportSK", "prematch-cdp").fixtures if f.id == "8485447")
        yield fx, testkit.prices(store, "TipsportSK", False, now).get(fx.id, {}), src


def test_replay_late_winner_detail_preserves_all_cells_and_dependent_roles():
    n = _REPLAY_AT
    detail = _replay_upload(_EARLY, n, n + 3)
    view = _replay_upload(_LIST, n + 1, n + 2)
    offered = [s for row in _replay_row(view)["oppRows"] for s in row["oppsTab"] if s]
    next(s for s in offered if s["label"] == "1")["odd"] = 2.71
    originals = {(str(s["eventId"]), str(s["id"])): s for t in detail["data"]["match"]["eventTables"]
                 for b in t["boxes"] for s in b["cells"]}
    updates = {(str(s["eventId"]), str(s["id"])): s for s in offered}
    assert len(originals) == 413 and len(updates) == 5
    results = []
    for items in ((detail, view), (view, detail)):
        _, (fx, prices, _) = _replay_steps(*items)
        assert fx.complete and not fx.identity_conflict and all(fx.participant_ids)
        assert len(fx.markets) == 131 and sum(m.semantics is not None for m in fx.markets) == 54
        assert len(prices) == 53 and sum(map(len, prices.values())) == 171
        assert prices["h2h"]["home"] == 2.71 and "home_totals_0.5" in prices
        cells = {(m.id, s.id): s for m in fx.markets for s in m.selections}
        assert cells.keys() == originals.keys()
        results.append((prices, {m.id: m.semantics for m in fx.markets}, {k: s.role for k, s in cells.items()}))
        for key, s in cells.items():
            native = originals[key]
            latest = updates.get(key, native)
            assert s.name == native["name"] and s.price == (latest["odd"] if latest["odd"] > 1 else None)
            assert s.offered == latest.get("bettingEnabled", latest.get("active"))
            evidence = _evidence(s)
            assert evidence["channel"] == ("v2/offer" if key in updates else "v3/matches")
            assert evidence["confirmed_at"] == evidence["request_started_at"] == (n + 1 if key in updates else n)
            assert evidence["captured_at"] == (n + 2 if key in updates else n + 3)
    assert results[0] == results[1]

    # Bez bunky vo filtrovanom pohľade zostáva jej jediným dôkazom starší detail.
    row = _replay_row(view)["oppRows"][0]
    removed = next(s for s in row["oppsTab"] if s["label"] == "1")
    row["oppsTab"].remove(removed)
    for items in ((detail, view), (view, detail)):
        _, (fx, prices, _) = _replay_steps(*items)
        sel = _sel(_market(fx, removed["eventId"]), removed["id"])
        assert _evidence(sel)["confirmed_at"] == n and _evidence(sel)["channel"] == "v3/matches"
        assert prices["h2h"]["home"] == originals[(str(removed["eventId"]), str(removed["id"]))]["odd"]


def test_replay_late_total_pair_and_followup_suspension():
    n = _REPLAY_AT
    detail = _replay_upload(_EARLY, n, n + 3)
    view = _replay_upload(_TOTAL, n + 1, n + 2)
    stop = _replay_upload(_TOTAL, n + 4, n + 5)
    cell = _replay_row(stop)["oppRows"][0]["oppsTab"][0]
    cell["bettingEnabled"] = False
    for items in ((detail, view), (view, detail)):
        _, (fx, prices, _), (locked, after, _) = _replay_steps(*items, stop)
        assert _market(fx, 2296183812).extra.get("tipsport_total_pair") is True
        assert "totals_2.5" in prices and "totals_2.5" not in after
        assert _sel(_market(locked, 2296183812), cell["id"]).status == SUSPENDED


def test_replay_late_detail_requires_consistent_binding():
    n = _REPLAY_AT
    for change in ("sport", "competition", "annual", "time", "team", "unknown", "suspended",
                   "partial", "collision", "missing", "extra", "duplicate", "label"):
        detail = _replay_upload(_EARLY, n, n + 3)
        view = _replay_upload(_LIST, n + 1, n + 2)
        match = _replay_row(view)
        cells = match["oppRows"][0]["oppsTab"]
        first = next(s for s in cells if s["label"] == "1")
        if change == "sport":
            match["superSportId"] = 20
        elif change == "competition":
            match["competitionId"] += 1
        elif change == "annual":
            match["competitionAnnualId"] += 1
        elif change == "time":
            match["dateClosed"] = "2026-12-01T20:00:00+01:00"
        elif change == "team":
            match["nameFull"] = "Alpha - Beta"
        elif change == "unknown":
            first.pop("bettingEnabled")
        elif change == "suspended":
            first["bettingEnabled"] = False
        elif change == "partial":
            detail["data"]["match"].pop("eventTableGroups")
        elif change == "collision":
            first["eventId"] += 1000000
        elif change == "missing":
            first["id"] += 1000000
        elif change == "extra":
            cells.append(dict(first, id=first["id"] + 1000000))
        elif change == "duplicate":
            cells.append(dict(first, bettingEnabled=False))
        else:
            first["label"] = "2"
        _, (fx, prices, _) = _replay_steps(view, detail)
        assert "home_totals_0.5" not in prices and "away_totals_0.5" not in prices, change
        assert not any(m.semantics for m in fx.markets if m.type_id == "TOTAL_PARTICIPANT-1/1"), change
        assert all(s.extra["event_id"] == int(m.id) for m in fx.markets for s in m.selections)
        assert sum(s.id == str(first["id"]) for m in fx.markets for s in m.selections) == 1, change


def test_replay_opposite_winner_never_assigns_team_totals_or_handicaps():
    n = _REPLAY_AT
    for change in ("codes", "names", "header", "duplicate_id", "double_chance"):
        detail = _replay_upload(_EARLY, n, n + 1)
        match = detail["data"]["match"]
        win = next(t for t in match["eventTables"] if t["eventStatId"] == "WINNER_3W-1/1")
        cells = {s["oppNumber"]: s for b in win["boxes"] for s in b["cells"]}
        if change == "header":
            match["homeParticipants"], match["visitingParticipants"] = (
                match["visitingParticipants"], match["homeParticipants"])
        elif change == "duplicate_id":
            match["homeParticipants"][0]["entityTeamId"] = match["visitingParticipants"][0]["entityTeamId"]
        elif change == "double_chance":
            cells["10"]["oppNumber"], cells["02"]["oppNumber"] = "02", "10"
        else:
            field = "name" if change == "names" else "oppNumber"
            cells["1"][field], cells["2"][field] = cells["2"][field], cells["1"][field]
        price_update = _replay_upload(_TOTAL, n + 2, n + 3)
        good = _replay_upload(_EARLY, n + 4, n + 5)
        steps = _replay_steps(detail, price_update, good)
        for _ in range(2):
            fx, prices, src = next(steps)
            assert fx.identity_conflict and fx.participant_ids is None
            assert len(fx.markets) == 131 and sum(len(m.selections) for m in fx.markets) == 413
            assert not any(key.startswith(("home_", "away_", "ah_", "h2h")) for key in prices)
            unsafe = [m for m in fx.markets if m.type_id in (
                "WINNER_3W-1/1", "TOTAL_PARTICIPANT-1/1", "ASIAN_HANDICAP_2W_HOME-1/1")]
            assert unsafe and all(m.semantics is None and m.note and
                                  all(s.role is None for s in m.selections) for m in unsafe)
            assert any(r["type_id"] == "TOTAL_PARTICIPANT-1/1" for r in src.review_evidence())
        fx, prices, _ = next(steps)
        assert not fx.identity_conflict and "home_totals_0.5" in prices
        # Novšie kódy pohľadu nesmú prekryť rozpor v samotnom detaile.
        view = _replay_upload(_LIST, n + 1, n + 2)
        _, (fx, prices, _) = _replay_steps(view, detail)
        assert fx.identity_conflict and not prices, change


def test_replay_conflicting_native_team_ids_in_either_order():
    n = _REPLAY_AT
    detail = _replay_upload(_EARLY, n, n + 3)
    view = _replay_upload(_LIST, n + 1, n + 2)
    row = _replay_row(view)
    for field in ("homeParticipants", "visitingParticipants"):
        row[field] = [dict(detail["data"]["match"][field][0])]
    row["homeParticipants"][0]["entityTeamId"] += 1
    for items in ((detail, view), (view, detail)):
        _, (fx, prices, _) = _replay_steps(*items)
        assert fx.identity_conflict and fx.participant_ids is None and not prices
        assert sum(len(m.selections) for m in fx.markets) == 413


def _three_responses(order, change, tied):
    """Čas začiatku patrí žiadosti, poradie prijatia určuje oneskorenie odpovede."""
    n = _REPLAY_AT
    items = [_replay_upload(stem, n if tied else n + i, n + 3 + order.index(i))
             for i, stem in enumerate((_EARLY, _LIST, _TOTAL))]
    detail, view, total = items
    match, row = detail["data"]["match"], _replay_row(view)
    pick = next(s for s in row["oppRows"][0]["oppsTab"] if s["label"] == "1")
    pick["odd"] = 2.71
    if change == "name":
        row["participantVisiting"] = "Other"
    elif change == "ids":
        for field in ("homeParticipants", "visitingParticipants"):
            row[field] = [dict(match[field][0])]
            _replay_row(total)[field] = [dict(match[field][0])]
        row["homeParticipants"][0]["entityTeamId"] += 1
    elif change == "competition":
        row["competitionId"] += 1
    elif change == "live":
        row["inLive"] = True
    elif change == "missing":
        row.pop("competitionAnnualId")
    elif change == "suspended":
        pick["bettingEnabled"] = False
    elif change == "label":
        pick["label"] = "2"
    return [items[i] for i in order], pick


def _assert_unconfirmed(fx, pick):
    from types import SimpleNamespace
    from ...cdp_gateway.gateway import Gateway
    from ...ingestion.contract import market_confirmation_trusted, selection_stamp
    from ...ingestion.refresh import RefreshRequest, extract_market_confirmations, fixture_satisfies_fresh_enough

    n = _REPLAY_AT
    market = _market(fx, pick["eventId"])
    sel = _sel(market, pick["id"])
    req = RefreshRequest("TipsportSK", fx.id, market_ids=(market.id,), selection_ids=(sel.id,),
                         max_confirmed_age_sec=60)
    assert not market_confirmation_trusted(fx, market)
    assert not fixture_satisfies_fresh_enough(fx, req, n + 20)
    assert Gateway._verify_proof(SimpleNamespace(_clock=lambda: n + 20), fx, req, n) is not None
    evidence, found, available = extract_market_confirmations(
        fx, market_ids=req.market_ids, selection_ids=req.selection_ids)
    assert found and not available and not evidence[market.id].get("selection_confirmed_at")
    if fx.identity_conflict:
        assert sel.price is None and not sel.offered and selection_stamp(sel) is None
        assert "raw_odds" in sel.extra and "request_started_at" in _evidence(sel)


def test_replay_three_responses_conflict_survives_unrelated_headers():
    from itertools import permutations

    n = _REPLAY_AT
    for tied in (False, True):
        for order in permutations(range(3)):
            for change in ("name", "ids", "competition", "live"):
                uploads, pick = _three_responses(order, change, tied)
                partial = _replay_upload(_EARLY, n + 6, n + 7)
                partial["data"]["match"].pop("eventTableGroups")
                good = _replay_upload(_EARLY, n + 8, n + 9)
                seen = set()
                steps = _replay_steps(*uploads, partial, good)
                for i in (*order, 3):
                    fx, prices, src = next(steps)
                    seen.add(i)
                    rows = src.plan(n + 20)["scheduling"]["rows"]  # aj s predhriatou cache
                    if 1 not in seen or (seen == {1} and change in ("competition", "ids")):
                        continue
                    assert not prices and fx.status != OPEN, (change, order, tied, i)
                    assert not any(m.semantics for m in fx.markets)
                    assert fx.id not in rows and fx.id not in src._manifest.fixtures
                    _assert_unconfirmed(fx, pick)
                    if 0 in seen:
                        assert fx.identity_conflict and fx.participant_ids is None
                        assert sum(len(m.selections) for m in fx.markets) == 413
                        assert any(r["type_id"] == "TOTAL_PARTICIPANT-1/1" for r in src.review_evidence())
                fx, prices, src = next(steps)
                assert not fx.identity_conflict and fx.status == OPEN and fx.id in src._manifest.fixtures
                assert "home_totals_0.5" in prices and sum(map(len, prices.values())) == 171
                sel = _sel(_market(fx, pick["eventId"]), pick["id"])
                assert _evidence(sel)["confirmed_at"] == n + 8 and sel.price != pick["odd"]


def test_replay_three_responses_matching_and_incomplete_bindings():
    from itertools import permutations, product

    for order, tied in product(permutations(range(3)), (False, True)):
        for change in ("matching", "missing", "suspended", "label"):
            uploads, pick = _three_responses(order, change, tied)
            for i, (fx, prices, src) in enumerate(_replay_steps(*uploads)):
                if not {0, 1}.issubset(order[:i + 1]):
                    continue
                assert sum(len(m.selections) for m in fx.markets) == 413
                if change != "matching":
                    assert "h2h" not in prices and "home_totals_0.5" not in prices, (order, change, tied)
                    _assert_unconfirmed(fx, pick)
                    assert pick["eventId"] not in src._manifest.fixtures.get(fx.id, {}).get("markets", {})
                    sel = _sel(_market(fx, pick["eventId"]), pick["id"])
                    assert not sel.offered and sel.price is None and _evidence(sel)["confirmed_at"] is None
                    assert sel.extra["raw_odds"] == pick["odd"]
                else:
                    assert "h2h" in prices and "home_totals_0.5" in prices
                    assert sum(map(len, prices.values())) == 171
                    sel = _sel(_market(fx, pick["eventId"]), pick["id"])
                    assert _evidence(sel)["confirmed_at"] == _REPLAY_AT + (0 if tied else 1)
                    assert prices["h2h"]["home"] == pick["odd"]


def test_replay_header_only_conflict_and_equal_start_cannot_restore():
    n = _REPLAY_AT
    for change in ("ids", "competition", "live"):
        uploads, pick = _three_responses((0, 1, 2), change, False)
        _replay_row(uploads[1])["oppRows"] = []
        tied = _replay_upload(_EARLY, n + 1, n + 7)
        steps = _replay_steps(*uploads, tied)
        assert "h2h" in next(steps)[1]
        for fx, prices, src in steps:
            assert fx.identity_conflict and not prices and fx.id not in src._manifest.fixtures, change
            _assert_unconfirmed(fx, pick)


def test_replay_late_wrong_phase_never_supplies_identity():
    n = _REPLAY_AT
    for field in ("inLive", "ended", "postponed"):
        detail = _replay_upload(_EARLY, n, n + 3)
        detail["data"]["match"][field] = True
        view = _replay_upload(_LIST, n + 1, n + 2)
        _, (fx, prices, _) = _replay_steps(view, detail)
        assert "home_totals_0.5" not in prices and "totals_2.5" not in prices
        assert sum(len(m.selections) for m in fx.markets) == 413


def test_replay_partial_detail_cannot_clear_conflict_or_restore_suspended_winner():
    n = _REPLAY_AT
    for change in ("suspended", "unknown", "date", "view", "identity"):
        detail = _replay_upload(_EARLY, n, n + 3)
        view = _replay_upload(_LIST, n + 1, n + 2)
        follow = _replay_upload(_LIST, n + 4, n + 5)
        row = _replay_row(follow)
        pick = next(s for s in row["oppRows"][0]["oppsTab"] if s["label"] == "1")
        if change == "suspended":
            pick["bettingEnabled"] = False
        elif change == "unknown":
            pick.pop("bettingEnabled")
        elif change == "date":
            pick["dateClosed"] = "2026-12-01T20:00:00+01:00"
        elif change == "view":
            for sport in follow["data"]["offerSuperSports"]:
                for tab in sport["tabs"]:
                    tab["matchView"] = "WINNER_FIRST_GAME_PART"
        else:
            row["participantVisiting"] = "Other"
        partial = _replay_upload(_EARLY, n + 6, n + 7)
        match = partial["data"]["match"]
        match.pop("eventTableGroups")
        match["eventTables"] = [t for t in match["eventTables"] if t["eventStatId"] == "ASIAN_TOTAL-1/1"]
        good = _replay_upload(_EARLY, n + 8, n + 9)
        _, _, changed, repeated, restored = _replay_steps(view, detail, follow, partial, good)
        for fx, prices, _ in (changed, repeated):
            assert "home_totals_0.5" not in prices and "h2h" not in prices, change
            sel = _sel(_market(fx, pick["eventId"]), pick["id"])
            assert _evidence(sel)["request_started_at"] == n + 4
            assert _evidence(sel)["confirmed_at"] is None
            _assert_unconfirmed(fx, pick)
            if change == "identity":
                assert fx.identity_conflict
            if change in ("suspended", "unknown"):
                assert sel.status == SUSPENDED and not sel.offered
        assert "home_totals_0.5" in restored[1]


def test_replay_newer_detail_supersedes_delayed_structure_and_removes_ids():
    n = _REPLAY_AT
    first = _replay_upload(_LIST, n + 1, n + 2)
    delayed = _replay_upload(_EARLY, n, n + 9)
    replacement = _replay_upload(_EARLY, n + 4, n + 5)
    win = next(t for t in replacement["data"]["match"]["eventTables"] if t["eventStatId"] == "WINNER_3W-1/1")
    cell = next(s for b in win["boxes"] for s in b["cells"] if s["oppNumber"] == "1")
    old_id = cell["id"]
    cell.update(id=old_id + 1000000, odd=2.89)
    _, _, (fx, prices, _) = _replay_steps(first, replacement, delayed)
    assert prices["h2h"]["home"] == 2.89
    assert not any(s.id == str(old_id) for m in fx.markets for s in m.selections)
    assert _evidence(_sel(_market(fx, cell["eventId"]), cell["id"]))["confirmed_at"] == n + 4


def test_replay_followup_cannot_reuse_conflicting_winner_identity():
    n = _REPLAY_AT
    for change in ("code", "competition", "participant", "new", "moved", "deleted", "duplicate"):
        detail = _replay_upload(_EARLY, n, n + 3)
        first = _replay_upload(_LIST, n + 1, n + 2)
        changed = _replay_upload(_LIST, n + 4, n + 5)
        row = _replay_row(changed)
        cells = row["oppRows"][0]["oppsTab"]
        pick = next(s for s in cells if s["label"] == "1")
        if change == "code":
            pick["label"] = "2"
        elif change == "competition":
            row["competitionId"] += 1
        elif change == "participant":
            row["participantVisiting"] = "Other"
        elif change == "new":
            pick["id"] += 1000000
        elif change == "moved":
            pick["eventId"] += 1000000
        elif change == "duplicate":
            cells.append(dict(pick, label="2"))
        else:
            changed = _replay_upload(_EARLY, n + 4, n + 5)
            match = changed["data"]["match"]
            removed = next(t for t in match["eventTables"] if t["eventStatId"] == "WINNER_3W-1/1")
            match["eventTables"].remove(removed)
            for group in match["eventTableGroups"]:
                group["tableIds"] = [s for s in group["tableIds"] if s != removed["id"]]
        _, (_, before, _), (fx, after, _), (_, late, _) = _replay_steps(first, detail, changed, detail)
        assert "home_totals_0.5" in before
        assert "home_totals_0.5" not in after and "home_totals_0.5" not in late, change
        if change == "deleted":
            assert _market(fx, pick["eventId"]) is None
            # Ani keď úplný detail bez trhu prišiel ako prvý (bez lokálneho tombstonu).
            _, (dropped, _, _), (delayed, _, _) = _replay_steps(changed, first, detail)
            assert _market(dropped, pick["eventId"]) is _market(delayed, pick["eventId"]) is None
            # Ani neskoršie doručenie pri rovnakom začiatku nie je novší dôkaz než odstránenie.
            tied = _replay_upload(_LIST, n + 4, n + 6)
            for items in ((changed, tied), (tied, changed)):
                _, (deleted, prices, _) = _replay_steps(*items)
                assert _market(deleted, pick["eventId"]) is None and "h2h" not in prices
            # Z novšieho čiastkového pohľadu smie prežiť iba jeho vlastná bunka.
            one = _replay_upload(_LIST, n + 6, n + 7)
            _replay_row(one)["oppRows"] = [{"oppsTab": [pick]}]
            _, _, (kept, _, _) = _replay_steps(detail, one, changed)
            single, = _market(kept, pick["eventId"]).selections
            assert single.name == pick["label"] and _evidence(single)["confirmed_at"] == n + 6


def test_replay_partial_cannot_attach_old_markets_to_changed_fixture():
    n = _REPLAY_AT
    detail = _replay_upload(_EARLY, n, n + 3)
    view = _replay_upload(_LIST, n + 1, n + 2)
    for field in ("competitionId", "homeParticipants"):
        partial = _replay_upload(_EARLY, n + 4, n + 5)
        match = partial["data"]["match"]
        match["eventTables"] = [t for t in match["eventTables"] if t["eventStatId"] == "ASIAN_TOTAL-1/1"]
        if field == "competitionId":
            match[field] += 1
        else:
            match[field][0]["entityTeamId"] += 1
        _, _, (fx, prices, _) = _replay_steps(view, detail, partial)
        assert not fx.complete and fx.identity_conflict and not prices
        assert len(fx.markets) == 131


def test_replay_detail_id_collision_is_not_a_winner_witness():
    n = _REPLAY_AT
    detail = _replay_upload(_EARLY, n, n + 3)
    tables = detail["data"]["match"]["eventTables"]
    win = next(t for t in tables if t["eventStatId"] == "WINNER_3W-1/1")
    pick = next(s for b in win["boxes"] for s in b["cells"] if s["oppNumber"] == "1")
    other = next(s for t in tables if t["eventStatId"] == "ASIAN_TOTAL-1/1"
                 for b in t["boxes"] for s in b["cells"])
    other["id"] = pick["id"]
    for order in (tables, tables[::-1]):
        detail["data"]["match"]["eventTables"] = order
        (fx, prices, _), = _replay_steps(detail)
        assert "home_totals_0.5" not in prices and "h2h" not in prices
        assert all(m.semantics is None for m in fx.markets if int(m.id) in (pick["eventId"], other["eventId"]))


def test_soccer_total_requires_one_unconditional_detail_box():
    from . import mapping, native_detail
    for change in (
        lambda m, t, b: b.update(name="vrátane predĺženia"),
        lambda m, t, b: b.update(nameVisible=True),
        lambda m, t, b: b.update(quarterLine=True),
        lambda m, t, b: t.update(eventNoteId=0),
        lambda m, t, b: t.update(eventNoteId=123),
        lambda m, t, b: t.update(name="Počet gólov v zápase vrátane predĺženia"),
        lambda m, t, b: b["cells"][0].update(name="Menej ako 2.50"),
        lambda m, t, b: t["boxes"].append(dict(b, id="other", cells=[b["cells"].pop()])),
    ):
        _, row = native_detail.parse_detail(_soccer_detail(CAPTURE_AT, mutate=change)["data"], CAPTURE_AT)
        raw = next(x for x in row["markets"] if x["event_id"] == 2296183812)
        market = mapping.market(raw, sport_name="soccer", transport="CDP", observed_at=CAPTURE_AT)
        assert market.semantics is None and market.note and len(market.selections) == 2, market
        assert market.extra.get("tipsport_total_pair") is not True


def test_soccer_total_partial_union_and_bulk_cannot_create_pair():
    n = CAPTURE_AT
    def partial(match, table, box):
        match.pop("eventTableGroups", None)
        box["cells"].pop()

    def bulk():
        item = _bulk(n+5, started=n+5, start=n+7200, match=8485447, event=2296183812,
                     opp_under=2768163006, opp_over=2768163005, odd_over=1.42, include_under=False)
        sport = item["data"]["offerSuperSports"][0]
        sport.update(id={"superSportId": 16}, name="Futbal")
        game = sport["tabs"][0]["offerCompetitionAnnuals"][0]["matches"][0]
        game.update(participantHome="Bodö Glimt", participantVisiting="LASK Linz")
        for cell in game["oppRows"][0]["oppsTab"]:
            cell["label"] = cell["label"].replace("59.5", "2.5")
        body = json.loads(item["body"])
        body["payload"]["matchViewFilters"][0]["id"]["superSportId"] = 16
        body["scope"]["super_sport_ids"] = [16]
        item["body"] = json.dumps(body)
        return item

    for prior, incomplete in ((False, False), (False, True), (True, True)):
        src = CaptureSource(clock=_clock(n+10))
        if prior:
            assert src.accept(_soccer_detail(n-10)) is None
            assert _market(_fx(src, "8485447"), 2296183812).extra["tipsport_total_pair"] is True
        # extra_opps sa vyhodnotí pri príchode oneskoreného detailu po novšom pohľade.
        if incomplete and not prior:
            assert src.accept(bulk()) is None
        assert src.accept(_soccer_detail(n, mutate=partial if incomplete else None)) is None
        if prior or not incomplete:
            assert src.accept(bulk()) is None
        market = _market(_fx(src, "8485447"), 2296183812)
        assert len(market.selections) == 2 and _sel(market, 2768163005).price == 1.42
        if incomplete:
            assert market.semantics is None and market.extra.get("tipsport_total_pair") is not True
        else:
            assert market.semantics.line == 2.5 and market.extra["tipsport_total_pair"] is True


def test_detail_box_evidence_reaches_market_extra():
    """Natívne doklady tabuľky/boxu (`eventStatId`, viditeľnosť a pozícia mena boxu, `eventNoteId`)
    nesie parser detailu – cez štruktúru musia prejsť do `Market.extra`, kde ich číta Review Queue.
    V detaile 8424987 má `TOTAL_PARTICIPANT` box `nameVisible=True` a `namePosition='TOP'`."""
    now = CAPTURE_AT + 4000.0
    src = CaptureSource(clock=_clock(now))
    assert src.accept(_detail(100.0, started=99.5, start=now + 7200.0)) is None
    fx = _fx(src)
    participant = next((m for m in fx.markets if (m.type_id or "").startswith("TOTAL_PARTICIPANT")), None)
    assert participant is not None, "detail hádzanej má trh počtu gólov tímu"
    extra = participant.extra or {}
    assert extra.get("box_name_visible") is True and extra.get("box_name_position") == "TOP", \
        "viditeľnosť/pozícia mena boxu je doklad podmienky účastníka, nesmie sa zahodiť"
    assert extra.get("event_stat_id", "").startswith("TOTAL_PARTICIPANT")
    assert extra.get("table_id") and extra.get("box_id")
    rows = src.review_evidence()
    both_rows = [row for row in rows if str(row.get("native_type_id") or "").startswith("BOTH_SHOOTS_X_GOALS")]
    assert both_rows and both_rows[0]["representative"][0]["native"].get("box_name_visible") is True, \
        "doklad viditeľnosti boxu musí prežiť až do záznamu pre Review Queue"


def test_scheduling_uses_returned_cells_not_requested_view_or_fixture_time():
    n = CAPTURE_AT
    src = CaptureSource(clock=_clock(n))
    src.accept(_detail(n-210, started=n-210, start=n+3600))
    view = _bulk(n-1, started=n-1, start=n+3600, event=2295367321, opp_over=2766116577,
                 opp_under=2766116578, odd_over=7.1, odd_under=12.3, view="WIN")
    assert src.accept(view) is None
    sched = src.plan(n)["scheduling"]
    assert sched["rows"][EID] == [12, 12, 0, n+90, 12, 0]
    assert sched["views"]["WIN"] == [.67, .67, 0]
    # Rovnaké ceny; tretí výber práve umožnil kompaktné potvrdenie celého trhu.
    full = _bulk(n, started=n, start=n+3600, event=2295367321, opp_over=2766116577,
                 opp_under=2766116578, odd_over=7.1, odd_under=12.3, view="WIN")
    cells = full["data"]["offerSuperSports"][0]["tabs"][0]["offerCompetitionAnnuals"][0]["matches"][0]["oppRows"][0]["oppsTab"]
    cells.append(dict(cells[0], id=2766116579, odd=1.15))
    assert src.accept(full) is None
    sched = src.plan(n)["scheduling"]
    assert sched["rows"][EID] == [12, 11, 0, n+90, 11, 0]
    assert sched["views"]["WIN"] == [1, 0, 0]
    assert src.plan(n+200)["scheduling"]["rows"][EID][2] == 1
    assert EID not in sched["native_due"]
    oldest, selections = src.plan(n+200)["scheduling"]["native_due"][EID]
    assert oldest == n-210 and selections > 0


def test_sparse_rebuild_preserves_untouched_markets_and_refreshes_cell_evidence():
    now = CAPTURE_AT
    src = CaptureSource(clock=_clock(now))
    start = now + 3600
    assert src.accept(_detail(now-100, started=now-101, start=start)) is None
    before = _fx(src)
    assert src.accept(_bulk(now-30, started=now-31, start=start, odd_over=2.8)) is None
    after = _fx(src)
    assert _market(after, WIN_EVENT) is _market(before, WIN_EVENT)
    assert _sel(_market(after, TOTAL_EVENT), TOTAL_OPPS["over"]).price == 2.8
    # Samotné potvrdenie prejde cez _patch; ďalšia prestavba musí obnoviť aj jeho diagnostiku.
    assert src.accept(_bulk(now-20, started=now-21, start=start, odd_over=2.8)) is None
    src.status()
    assert src.accept(_bulk(now-10, started=now-11, start=start, odd_over=3.0, include_under=False)) is None
    last = _fx(src)
    total = _market(last, TOTAL_EVENT)
    assert total.confirmed_at == now-21 and _sel(total, TOTAL_OPPS["over"]).price == 3.0
    assert _evidence(_sel(total, TOTAL_OPPS["under"]))["confirmed_at"] == now-21


def test_detail_rebuild_rechecks_phase_and_intervening_prices():
    now = CAPTURE_AT
    clock = [now]
    src = CaptureSource(clock=lambda: clock[0])
    assert src.accept(_detail(now-1, started=now-2, start=now+5)) is None
    clock[0] += 10
    assert _fx(src).status == "closed"
    assert src.accept(_detail(now+10, started=now+9, start=now+500)) is None
    assert src.accept(_bulk(now+10, started=now+10, start=now+500, odd_over=3.1)) is None
    fx = _fx(src)
    assert fx.status == OPEN and _sel(_market(fx, TOTAL_EVENT), TOTAL_OPPS["over"]).price == 3.1


def test_fuzz_cdp_deep_subtabs_inf_odds_and_malformed_completeness():
    from ...ingestion.contract import bad_markets, fixture_problems
    from . import cdp_source as cs

    # 1. Deeply nested subTabs must NOT raise RecursionError
    cur = {"name": "leaf", "matchView": "WINNER_WHOLE_MATCH", "offerCompetitionAnnuals": []}
    for i in range(1200):
        cur = {"name": f"t{i}", "subTabs": [cur]}
    assert isinstance(cs._offer_nodes(cur, None, None), list)

    # 2. _detail_completeness must not crash on None/non-dict table or box
    bad_match = {
        "eventTables": [None, {"id": "t1", "boxes": [None]}],
        "eventTableGroups": [{"groupId": "GROUP_ALL", "tableIds": ["t1"]}],
    }
    ok, _reason = cs._detail_completeness(bad_match, 1)
    assert ok is False

    # 3. Inf / 10**400 odds in _offer_cell & _detail_evidence must produce price=None (never Inf or OverflowError)
    for bad_odd in (float("inf"), float("-inf"), float("nan"), 10**400, 1.0):
        cell = cs._offer_cell({"id": 1, "eventId": 2, "odd": bad_odd, "bettingEnabled": True})
        assert cell is not None and cell["price"] is None
    ev = cs._detail_evidence({"eventTables": [{"boxes": [{"cells": [
        {"id": 1, "eventId": 2, "odd": float("inf"), "active": True},
        {"id": 2, "eventId": 2, "odd": 10**400, "active": True},
    ]}]}]})
    assert ev[1]["price"] is None and ev[2]["price"] is None

    # 4. End-to-end CaptureSource with Inf odd in offer must never emit invalid price in Batch
    src = CaptureSource(clock=lambda: CAPTURE_AT)
    offer = {
        "offerSuperSports": [{
            "id": {"superSportId": 16}, "name": "Futbal",
            "tabs": [{"name": "t", "offerCompetitionAnnuals": [{
                "name": "Liga", "competitionId": 1,
                "matches": [{
                    "id": 999999, "nameFull": "A - B", "superSportId": 16,
                    "inLive": False, "ended": False, "dateClosed": "2026-12-14T18:00:00+01:00",
                    "oppRows": [{"oppsTab": [
                        {"id": 11, "eventId": 22, "label": "1", "odd": float("inf"), "bettingEnabled": True},
                        {"id": 12, "eventId": 22, "label": "2", "odd": 2.0, "bettingEnabled": True},
                    ]}],
                }],
            }]}],
        }],
    }
    assert src.accept({"url": "https://www.tipsport.sk/rest/offer/v2/offer", "host": "www.tipsport.sk",
                       "body": None, "data": offer, "captured_at": CAPTURE_AT, "via": ""}) is None
    batch, = src.collect()
    for fx in batch.fixtures:
        assert fixture_problems(fx) == [] and bad_markets(fx) == {}, bad_markets(fx)


def test_plan_wanted_excludes_unmapped_suspended_closed_started():
    """`plan()["wanted"]` prijíma iba zápasy prechádzajúce `_fixture_reason(fx, now) is None`
    (vylúči sport_unmapped, SUSPENDED, CLOSED aj už začaté zápasy)."""
    from datetime import datetime, timedelta, timezone
    now = CAPTURE_AT + 4000.0
    src = CaptureSource(clock=_clock(now))
    future = datetime.fromtimestamp(now + 7200.0, tz=timezone(timedelta(hours=1))).strftime("%Y-%m-%dT%H:%M:%S.000+01:00")
    past = datetime.fromtimestamp(now - 600.0, tz=timezone(timedelta(hours=1))).strftime("%Y-%m-%dT%H:%M:%S.000+01:00")

    def row(mid: int, *, in_live=False, ended=False, postponed=False, closed_at=future, ss_id=20):
        m = {
            "id": mid, "nameFull": f"Home{mid} - Away{mid}",
            "participantHome": f"Home{mid}", "participantVisiting": f"Away{mid}",
            "dateClosed": closed_at, "inLive": in_live, "ended": ended,
            "superSportId": ss_id, "competitionId": 100, "url": f"/kurzy/zapas/x/{mid}",
            "oppRows": [],
        }
        if postponed:
            m["postponed"] = True
        return m

    offer = {
        "offerSuperSports": [
            {
                "id": {"superSportId": 20}, "name": "Hádzaná", "matchesTotalCount": 4,
                "tabs": [{"name": "Zápas", "matchView": "WINNER_WHOLE_MATCH", "offerCompetitionAnnuals": [{
                    "name": "Liga", "competitionId": 100,
                    "matches": [
                        row(1001),                          # OPEN + mapped + future -> wanted
                        row(1002, in_live=True),            # SUSPENDED -> excluded
                        row(1003, ended=True),              # CLOSED -> excluded
                        row(1004, closed_at=past),          # started -> excluded
                        row(1005, postponed=True),          # SUSPENDED (postponed) -> excluded
                    ],
                }]}],
            },
            {
                "id": {"superSportId": 999999}, "name": "NeznámyŠportXYZ", "matchesTotalCount": 1,
                "tabs": [{"name": "Zápas", "matchView": "WINNER_WHOLE_MATCH", "offerCompetitionAnnuals": [{
                    "name": "Liga", "competitionId": 101,
                    "matches": [row(1006, ss_id=999999)],   # sport_unmapped -> excluded
                }]}],
            },
        ],
    }
    assert src.accept({"url": LIST_URL, "host": "www.tipsport.sk", "body": None,
                       "data": offer, "captured_at": now - 1.0, "via": None}) is None
    plan = src.plan(now)
    assert plan["wanted"] == ["1001"], f"do wanted patrí iba OPEN mapovaný budúci zápas: {plan['wanted']}"
    assert "1001" in plan["scheduling"]["rows"]
    for bad in ("1002", "1003", "1004", "1005", "1006"):
        assert bad not in plan["wanted"] and bad not in plan["scheduling"]["rows"]


def test_market_review_evidence_cached_with_30s_ttl():
    """`status()` kešuje `market_review` s 30 s TTL (zrkadlo synottip), takže časté status polly
    neblokujú bránu; po 30 s alebo pri priamom `review_evidence()` sa zmeny premietnu."""
    from . import mapping as ts_mapping
    clock = [CAPTURE_AT + 4000.0]
    src = CaptureSource(clock=lambda: clock[0])
    start = clock[0] + 7200.0
    assert src.accept(_detail(clock[0] - 5.0, started=clock[0] - 5.0, start=start)) is None

    calls = [0]
    orig = ts_mapping.collect_review_evidence

    def counted(*args, **kwargs):
        calls[0] += 1
        return orig(*args, **kwargs)

    ts_mapping.collect_review_evidence = counted
    try:
        st1 = src.status()
        assert calls[0] == 1 and st1["market_review_available"] is True and st1["market_review"]
        # Nový upload o 10 s neskôr: v rámci 30 s TTL `status()` znova neprechádza celú ponuku.
        clock[0] += 10.0
        assert src.accept(_bulk(clock[0], started=clock[0], view="SYNTH_FIRST_VIEW", event=999000111,
                                opp_over=999000112, opp_under=999000113, start=start)) is None
        st2 = src.status()
        assert calls[0] == 1, f"status() v 30 s TTL má použiť keš (calls={calls[0]})"
        assert st2["market_review"] == st1["market_review"]
        # Po vypršaní 30 s TTL sa prepočíta raz a obsahuje aj nový neznámy trh.
        clock[0] += 25.0
        st3 = src.status()
        assert calls[0] == 2
        assert any(str(r.get("native_market_id")) == "999000111" for r in st3["market_review"])
        # Bez ďalších mutácií sa keš nezahadzuje ani po 60 s.
        clock[0] += 60.0
        st4 = src.status()
        assert calls[0] == 2 and st4["market_review"] == st3["market_review"]
        # Priame `review_evidence()` po novej mutácii vidí zmenu okamžite.
        clock[0] += 2.0
        assert src.accept(_bulk(clock[0], started=clock[0], view="SYNTH_SECOND_VIEW", event=999000222,
                                opp_over=999000223, opp_under=999000224, start=start)) is None
        direct = src.review_evidence()
        assert calls[0] == 3
        assert any(str(r.get("native_market_id")) == "999000222" for r in direct)
    finally:
        ts_mapping.collect_review_evidence = orig


def test_market_review_cache_empty_startup_and_concurrent_out_of_order():
    """Regresia (#37): (a) prázdny štartovací `status()` nesmie zabetónovať `[]` na 30 s po prvom ingeste;
    (b) pomalý súbežný `status()` na starších mutáciách nesmie prepísať novšiu keš (non-regression);
    (c) rôzne `limit` hodnoty sa navzájom nevyhadzujú a vrátený zoznam je obranná kópia."""
    import threading
    from . import mapping as ts_mapping
    clock = [CAPTURE_AT + 5000.0]
    src = CaptureSource(clock=lambda: clock[0])
    start = clock[0] + 7200.0

    # (a) Prázdny štart -> prvý ingest o 1 s neskôr musí v `status()` okamžite ukázať review evidenciu.
    assert src.status()["market_review"] == []
    clock[0] += 1.0
    assert src.accept(_detail(clock[0], started=clock[0], start=start)) is None
    st_after = src.status()
    assert len(st_after["market_review"]) > 0, "prázdny štart nesmie zamknúť market_review=[] na 30 s"

    # Obranná kópia: mutácia vráteného zoznamu nepoškodí internú keš.
    orig_len = len(st_after["market_review"])
    st_after["market_review"].clear()
    assert len(src.status()["market_review"]) == orig_len, "status() musí vracať obrannú kópiu"

    # (c) Iný `limit` nevyhodí `limit=200` keš pre `status()`.
    small = src.review_evidence(limit=2)
    assert len(small) <= 2 and len(src.status()["market_review"]) == orig_len

    # (b) Súbežný out-of-order non-regression: vlákno A počíta starú mutáciu, medzitým príde nový upload
    # a vlákno B (alebo priamy review_evidence) uloží novšiu mutáciu; dobehnutie vlákna A keš nezhorší.
    clock[0] += 35.0
    entered_a = threading.Event()
    release_a = threading.Event()
    orig_fn = ts_mapping.collect_review_evidence
    first_call = [True]

    def gated(fixtures, *, max_groups=200):
        is_a = False
        if first_call[0] and max_groups == 200:
            first_call[0] = False
            is_a = True
        res = orig_fn(fixtures, max_groups=max_groups)
        if is_a:
            entered_a.set()
            assert release_a.wait(timeout=5.0), "timeout čakajúci na uvoľnenie vlákna A"
        return res

    ts_mapping.collect_review_evidence = gated
    try:
        # Vyžiadaj prepočet vlákna A na staršej mutácii (po vypršaní 30 s TTL + novej mutácii).
        assert src.accept(_bulk(clock[0], started=clock[0], view="SYNTH_STALE_VIEW", event=999000333,
                                opp_over=999000334, opp_under=999000335, start=start)) is None
        out_a: list = []
        t_a = threading.Thread(target=lambda: out_a.append(src.status()))
        t_a.start()
        assert entered_a.wait(timeout=5.0), "vlákno A malo vstúpiť do collect_review_evidence mimo zámku"

        # Kým vlákno A stojí mimo zámku, príde novší upload a prepočíta novšiu keš.
        clock[0] += 1.0
        assert src.accept(_bulk(clock[0], started=clock[0], view="SYNTH_FRESH_VIEW", event=999000444,
                                opp_over=999000445, opp_under=999000446, start=start)) is None
        fresh = src.review_evidence(limit=200)
        assert any(str(r.get("native_market_id")) == "999000444" for r in fresh)

        # Uvoľni pomalé vlákno A: jeho starší výsledok nesmie prepísať novšiu keš.
        release_a.set()
        t_a.join(timeout=5.0)
        assert not t_a.is_alive() and len(out_a) == 1
        after_race = src.status()["market_review"]
        assert any(str(r.get("native_market_id")) == "999000444" for r in after_race), \
            "pomalé staršie vlákno nesmie vrátiť market_review keš späť na staré dáta"
    finally:
        release_a.set()
        ts_mapping.collect_review_evidence = orig_fn


def test_phase_evidence_records_passive_offer_fields_while_staying_fail_closed():
    """Pasívna diagnostika `match_offer_type`, `connect_to_live_score`, `has_live_score` sa zapíše
    do `_meta()` a `Fixture.extra['phase_evidence']`, zatiaľ čo `_phase()` ostáva prísne fail-closed."""
    from ...ingestion.contract import fixture_problems, from_json, to_json
    now = CAPTURE_AT + 100.0
    src = CaptureSource(clock=_clock(now))
    # Archív `esporty_188.json` obsahuje reálne prematch zápasy (inLive=True, matchOfferType='ODD',
    # connectToLiveScore=False) aj rozohrané LIVE zápasy (matchOfferType='LIVE', connectToLiveScore=True, liveScore={...}).
    esports = _load("prematch", "offers", "esporty_188.json")
    # Posuň dateClosed do budúcnosti BEZ prepísania inLive/matchOfferType/connectToLiveScore/liveScore.
    from datetime import datetime, timedelta, timezone
    stamp = datetime.fromtimestamp(now + 7200.0, tz=timezone(timedelta(hours=1))).strftime("%Y-%m-%dT%H:%M:%S.000+01:00")
    def shift_dates(node):
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "dateClosed" and isinstance(v, str):
                    node[k] = stamp
                else:
                    shift_dates(v)
        elif isinstance(node, list):
            for item in node:
                shift_dates(item)
    shift_dates(esports)
    assert src.accept({"url": LIST_URL, "host": "www.tipsport.sk", "body": None,
                       "data": esports, "captured_at": now - 2.0, "via": None}) is None
    batch, = src.collect()
    by_id = {fx.id: fx for fx in batch.fixtures}
    # Budúci prematch s inLive=True: fail-closed SUSPENDED + pasívny dôkaz ODD/False/False.
    future_odd = by_id["8723867"]
    assert future_odd.status == SUSPENDED, "inLive=True musí zostať prísne fail-closed SUSPENDED"
    pe_odd = future_odd.extra["phase_evidence"]
    assert isinstance(pe_odd, dict) and pe_odd["reason"]
    assert pe_odd["match_offer_type"] == "ODD"
    assert pe_odd["connect_to_live_score"] is False
    assert pe_odd["has_live_score"] is False
    assert fixture_problems(future_odd) == []

    # Reálne rozohraný zápas (inLive=True, LIVE, connectToLiveScore=True, liveScore): fail-closed + dôkaz LIVE/True/True.
    live_row = by_id["8739033"]
    assert live_row.status == SUSPENDED
    pe_live = live_row.extra["phase_evidence"]
    assert pe_live["match_offer_type"] == "LIVE"
    assert pe_live["connect_to_live_score"] is True
    assert pe_live["has_live_score"] is True

    # JSON roundtrip kontraktu zachová `phase_evidence`.
    roundtrip = {fx.id: fx for fx in from_json(to_json(batch)).fixtures}
    assert roundtrip["8723867"].extra["phase_evidence"] == pe_odd
    assert roundtrip["8739033"].extra["phase_evidence"] == pe_live

    # Detail (bez matchOfferType/connectToLiveScore/liveScore) po v2/offer zachová pasívny dôkaz a ostáva fail-closed.
    src2 = CaptureSource(clock=_clock(now))
    comp = _load("prematch", "offers", "competition_9703.json")
    shift_dates(comp)
    assert src2.accept({"url": LIST_URL, "host": "www.tipsport.sk", "body": None,
                        "data": comp, "captured_at": now - 5.0, "via": None}) is None
    det = _load("prematch", "match_detail_8424987.json")
    shift_dates(det)
    assert src2.accept({"url": DETAIL_URL, "host": "www.tipsport.sk", "body": None,
                        "data": det, "captured_at": now - 1.0, "via": None}) is None
    fx_det = _fx(src2, EID)
    assert fx_det.status == SUSPENDED, "detail s inLive=True ostáva fail-closed SUSPENDED"
    pe_det = fx_det.extra["phase_evidence"]
    assert pe_det["match_offer_type"] == "ODD"
    assert pe_det["connect_to_live_score"] is False
    assert pe_det["has_live_score"] is False


def test_started_clean_fixture_transitions_to_closed_without_new_upload():
    """R22 Root Cause B: začatý OPEN zápas s `dirty=False, content=False` (bez ďalšieho uploadu)
    musí prejsť na CLOSED okamžite po uplynutí štartu; odložený zápas necyklí prestavby."""
    from ...ingestion.contract import CLOSED
    t0 = CAPTURE_AT + 4000.0
    clock = [t0]
    src = CaptureSource(clock=lambda: clock[0])
    start = t0 + 100.0
    assert src.accept(_detail(t0 - 1.0, started=t0 - 2.0, start=start)) is None
    [snap] = src.collect()
    assert len(snap.fixtures) == 1 and snap.fixtures[0].status == OPEN
    # Stav je čistý (`dirty=False, content=False`); pred štartom nič nevychádza.
    clock[0] = t0 + 50.0
    [idle] = src.collect()
    assert idle.fixtures == () and src.status()["exports"].get("phase", 0) == 0
    # Po štarte bez akéhokoľvek nového uploadu musí `_rebuild_due()` zápas okamžite uzavrieť.
    clock[0] = t0 + 120.0
    [closed_batch] = src.collect()
    assert len(closed_batch.fixtures) == 1 and closed_batch.fixtures[0].status == CLOSED
    assert src.status()["exports"]["phase"] == 1
    assert EID not in src.plan(clock[0])["wanted"]
    # Ďalšie volania už neprestavujú (žiadna slučka).
    clock[0] = t0 + 180.0
    [quiet] = src.collect()
    assert quiet.fixtures == () and src.status()["exports"]["phase"] == 1

    # Odložený zápas po pôvodnom štarte ostáva SUSPENDED a nespúšťa opakované prestavby.
    clock2 = [t0]
    src_post = CaptureSource(clock=lambda: clock2[0])
    def mark_postponed(data):
        data["match"]["postponed"] = True
    assert src_post.accept(_detail(t0 - 1.0, started=t0 - 2.0, start=t0 + 100.0, mutate=mark_postponed)) is None
    assert src_post.collect()[0].fixtures[0].status == SUSPENDED
    clock2[0] = t0 + 200.0
    assert src_post.collect()[0].fixtures == ()
    assert src_post.status()["exports"].get("phase", 0) == 0

    # Nejednoznačný SUSPENDED (inLive=true, nie postponed) po štarte čisto prejde na CLOSED raz.
    clock3 = [t0]
    src_amb = CaptureSource(clock=lambda: clock3[0])
    def mark_ambig(data):
        data["match"]["inLive"] = True
        data["match"].pop("ended", None)
    assert src_amb.accept(_detail(t0 - 1.0, started=t0 - 2.0, start=t0 + 100.0, mutate=mark_ambig)) is None
    assert src_amb.collect()[0].fixtures[0].status == SUSPENDED
    clock3[0] = t0 + 200.0
    [amb_closed] = src_amb.collect()
    assert len(amb_closed.fixtures) == 1 and amb_closed.fixtures[0].status == CLOSED
    assert src_amb.status()["exports"]["phase"] == 1
    clock3[0] = t0 + 260.0
    assert src_amb.collect()[0].fixtures == () and src_amb.status()["exports"]["phase"] == 1


def test_v3_view_attribution_survives_detail_overwrite_and_revokes_when_dropped():
    """R22 Root Cause C: v3/offer pohľad (napr. ASIAN_HANDICAP_MOST_BALANCED_ALL) stiahnutý pred
    detailom nesmie stratiť meraný výnos, keď detail prepíše `channel='v3/matches'`. Ak novšia
    odpoveď toho istého pohľadu bunky prestane vracať, atribúcia okamžite zanikne."""
    n = CAPTURE_AT + 4000.0
    start = n + 7200.0
    ah_event = 2295367309
    ah_opp1, ah_opp2 = 2766116542, 2766116543
    view_name = "ASIAN_HANDICAP_MOST_BALANCED_ALL"
    src = CaptureSource(clock=_clock(n))
    # 1. Štartová sonda v3 pohľadu PRED detailom: view-only handicap nie je klasifikovaný -> views prázdne.
    assert src.accept(_bulk(n - 200.0, started=n - 200.0, view=view_name,
                            event=ah_event, opp_over=ah_opp1, opp_under=ah_opp2,
                            odd_over=1.91, odd_under=1.80, start=start)) is None
    assert view_name not in src.plan(n - 150.0)["scheduling"]["views"]
    # 2. Detail príde neskôr, klasifikuje handicap a prepíše channel buniek na v3/matches.
    assert src.accept(_detail(n - 100.0, started=n - 100.0, start=start)) is None
    sched = src.plan(n)["scheduling"]
    assert view_name in sched["views"], f"pohľad nesmie stratiť meraný výnos po detaile: {sched['views']}"
    assert sched["views"][view_name][0] == 1.0, sched["views"][view_name]
    # Keď je trh splatný (n + 200: expiry n+200 <= n+320) a pohľad bol nedávny (<600 s), bulk=1.
    assert src.plan(n + 200.0)["scheduling"]["rows"][EID][2] == 1
    # Ak pohľad starne (> 2*TTL = 600 s bez obnovy), views stále hlási zmeraný výnos (auto-promócia),
    # ale bulk fail-closed spadne na 0, aby detail neostal bez obnovy pri mŕtvom pohľade.
    sched_old = src.plan(n + 500.0)["scheduling"]
    assert sched_old["views"][view_name][0] == 1.0
    assert sched_old["rows"][EID][2] == 0
    # 3. Novší v3/offer pre ten istý pohľad a šport 20 už bunky 2766116542/43 neobsahuje (čiara sa posunula)
    # -> atribúcia musí okamžite zaniknúť!
    shifted = _bulk(n + 50.0, started=n + 50.0, view=view_name,
                    event=999888777, opp_over=999888778, opp_under=999888779, start=start)
    assert src.accept(shifted) is None
    sched_after = src.plan(n + 60.0)["scheduling"]
    assert view_name not in sched_after["views"], f"posunutá čiara musí zrušiť atribúciu: {sched_after['views']}"
    assert sched_after["rows"][EID][2] == 0


def test_prune_age_matches_six_hour_window():
    """R22 Root Cause B: `_PRUNE_AGE` je zarovnané na 6 h (synottip/stake/doxxbet) namiesto 24 h."""
    t0 = CAPTURE_AT + 4000.0
    clock = [t0]
    src = CaptureSource(clock=lambda: clock[0])
    start = t0 + 3600.0
    assert src.accept(_detail(t0, started=t0, start=start)) is None
    assert [fx.id for fx in src.collect()[0].fixtures] == [EID]
    # 5 h po štarte: iný zápas posunie `_last_accept_at`, začatý zápas je CLOSED ale ešte ostáva.
    clock[0] = start + 5 * 3600.0
    assert src.accept(_bulk(clock[0], started=clock[0], match=9555001, start=clock[0] + 7200.0)) is None
    b5, = src.collect()
    assert EID not in b5.removed
    assert EID in src._fixtures and src._fixtures[EID]["export"].status == "closed"
    # 6 h + 60 s po štarte: čistí sa a odchádza v `batch.removed`.
    clock[0] = start + 6 * 3600.0 + 60.0
    assert src.accept(_bulk(clock[0], started=clock[0], match=9555001, start=clock[0] + 7200.0)) is None
    b6, = src.collect()
    assert EID in b6.removed and EID not in src._fixtures


def run() -> None:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for fn in tests:
        fn()
    print(f"TipsportSK CDP source cell-merge: OK – {len(tests)} testov")


if __name__ == "__main__":
    run()
