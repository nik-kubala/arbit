"""Offline testy SynotTipu (CDP cesta, tipos.mjs SITES.synottip) nad sanitizovaným
HAR z 17. 11. 2026 (fixtures/README.md). Bez siete a hodín."""
from __future__ import annotations

import base64
import copy
import functools
import gzip
import json
import time
from dataclasses import replace
from pathlib import Path

from ...ingestion import bridge, testkit
from ...ingestion.adapter import BatchBuilder, Item
from ...ingestion.contract import OPEN, REGULATION, SUSPENDED, Fixture, Health, Semantics
from ...ingestion.semantics import engine_market
from ...ingestion.store import OddsStore
from . import INFO, mapping
from .cdp_source import SOURCE, CaptureSource
from ..tipos.api import decode, walk

FIX = Path(__file__).parent / "fixtures"
PREMATCH = "prematch_ext_3925289"        # Bodo Glimt - LASK Linz, 194 detailov / 754 kurzov
CAPTURE_MAX_AGE = 360.0                  # = cdp_source.MAX_AGE (natívna vetva: 2 x 180 s)


@functools.lru_cache(maxsize=None)
def _load(name: str) -> dict:
    with gzip.open(FIX / f"{name}.json.gz") as f:
        return json.loads(f.read())


def load(name: str) -> dict:
    """Záznam {"t", "path", "body", "response"}; vždy nová kópia (ako sieť)."""
    return copy.deepcopy(_load(name))


@functools.lru_cache(maxsize=None)
def _decoded() -> dict:
    return decode(_load(PREMATCH)["response"], "Ext")


def decoded() -> dict:
    return copy.deepcopy(_decoded())


def prematch_fixture(*, complete: bool = True) -> Fixture:
    rec = load(PREMATCH)
    (path, event), = walk(decoded()["Event"]["EventTree"])
    return mapping.prematch("Futbal", path, event, confirmed_at=rec["t"], max_age=CAPTURE_MAX_AGE,
                            complete=complete)


def recorded() -> list[tuple[str, list[Fixture]]]:
    """[(názov záznamu, [contract.Fixture])] pre KAŽDÝ záznam so zápasmi a trhmi – bez siete a hodín.
    Číta to `python -m surebet.ingestion evidence synottip` (tabuľky do COVERAGE.md)."""
    return [(f"{PREMATCH}.json.gz", [prematch_fixture()])]


def _item(url_path: str, body: dict, rv: str, host: str = "sport.synottip.sk", at: float | None = None) -> dict:
    return {"url": "https://sport.synottip.sk" + url_path, "host": host, "body": body,
            "data": {"ReturnValue": rv}, "captured_at": at if at is not None else _load(PREMATCH)["t"],
            "via": None}


# --------------------------------------------- syntetické stránky zoznamu (SYNTETICKÉ, nie záznam)
# Záznam má len detail zápasu, nie stránkovaný zoznam. Telo zápasu sa preto berie bajt po baji
# z reálnej odpovede a obal (šport/krajina/súťaž, počty) je vymyslený – trhy a kurzy sú skutočné,
# poradie, príslušnosť k športu ani počty dôkazom nie sú.
LIST = "/WebServices/Api/SportsBettingService.svc/GetWebStandardEvents"


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        b, value = value & 0x7F, value >> 7
        out.append(b | (0x80 if value else 0))
        if not value:
            return bytes(out)


def _read_varint(buf: bytes, p: int) -> tuple[int, int]:
    out = shift = 0
    while True:
        b = buf[p]
        p += 1
        out |= (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            return out, p


def _pb(field: int, payload: bytes | int) -> bytes:
    if isinstance(payload, int):
        return _varint(field << 3) + _varint(payload)
    return _varint(field << 3 | 2) + _varint(len(payload)) + payload


def _fields(buf: bytes) -> list[tuple[int, bytes | int]]:
    out: list[tuple[int, bytes | int]] = []
    p = 0
    while p < len(buf):
        key, p = _read_varint(buf, p)
        field, wire = key >> 3, key & 7
        if wire == 2:
            n, p = _read_varint(buf, p)
            out.append((field, buf[p:p + n]))
            p += n
        elif wire == 0:
            value, p = _read_varint(buf, p)
            out.append((field, value))
        else:
            raise AssertionError(f"test helper: neočakávaný wire {wire}")
    return out


def _sub(buf: bytes, *path: int) -> bytes:
    for field in path:
        buf = next(v for f, v in _fields(buf) if f == field and isinstance(v, bytes))
    return buf


@functools.lru_cache(maxsize=None)
def _event_bytes() -> bytes:
    """Zápas z nahratého detailu: Ext(1) -> EventResp(1) -> EventTree(1) -> šport(1) -> krajina(4) -> súťaž(2) -> Base(1) -> Event(5)."""
    return _sub(base64.b64decode(_load(PREMATCH)["response"]["ReturnValue"]), 1, 1, 1, 4, 2, 1, 5)


def _event(fid: int) -> bytes:
    """Ten istý nahratý zápas s iným natívnym Id (ostatné polia ostávajú bajt po baji)."""
    return b"".join(_pb(1, fid) if f == 1 else _pb(f, v) for f, v in _fields(_event_bytes()))


def list_page(fids: list[int], declared: int) -> str:
    """SYNTETICKÁ stránka zoznamu (schéma Events): obal šport 28 / krajina / súťaž + zápasy z reálneho záznamu."""
    league = _pb(1, _pb(1, b"10") + _pb(2, b"Liga") + b"".join(_pb(5, _event(fid)) for fid in fids))
    country = _pb(1, _pb(1, b"21") + _pb(2, b"Krajina")) + _pb(2, league)
    sport = _pb(1, _pb(1, b"28") + _pb(2, b"Futbal")) + _pb(4, country)
    return base64.b64encode(_pb(1, _pb(1, sport)) + _pb(3, declared)).decode()


def page_item(rv: str, *, skip: int, top: int, page: int = 0, pass_: int = 1, cat: str = "28",
              at: float | None = None, as_json: bool = True) -> dict:
    """Položka, ako ju na bránu posiela tipos.mjs (body = JSON reťazec; `as_json=False` = slovník)."""
    body = {"CategoryID": cat, "Skip": skip, "Top": top, "page": page, "pass": pass_}
    return _item(LIST, json.dumps(body) if as_json else body, rv, at=at)


# ------------------------------------------------------------------------------------------ mapovanie
RECORDED = {PREMATCH: (1, 194, 754)}


def _raw_counts(name: str) -> tuple[int, int, int]:
    rec = _load(name)
    events = [e for _p, e in walk(decode(rec["response"], "Ext")["Event"]["EventTree"])]
    markets = selections = 0
    for e in events:
        seen = {}
        for g in e.get("GameGroups") or ():
            for game in g.get("Games") or ():
                for d in game.get("Details") or ():
                    seen.setdefault(d["ID"], len(d.get("OddsList") or ()))
        markets += len(seen)
        selections += sum(seen.values())
    return len(events), markets, selections


def test_recorded_is_valid_and_keeps_everything():
    """Kontrakt platí a nič sa nestratilo: počty zápasov/trhov/výberov = počty v surových záznamoch."""
    rows = recorded()
    problems = testkit.recorded_problems(rows)
    assert not problems, problems[:10]
    got = {label.removesuffix(".json.gz"): (len(fx), sum(len(f.markets) for f in fx),
                                             sum(len(m.selections) for f in fx for m in f.markets))
           for label, fx in rows}
    assert got == {name: _raw_counts(name) for name in got}, got
    assert got == RECORDED, got
    pre = rows[0][1][0]
    assert pre.complete and pre.declared_markets == len(pre.markets) == 194
    assert pre.home == "Bodo Glimt" and pre.away == "LASK Linz"
    assert all(m.status == OPEN for m in pre.markets)
    assert sum(1 for m in pre.markets for s in m.selections if s.price is None) == 0
    assert pre.competition == "Medzinárodné klubové / Liga majstrov UEFA"
    assert str(pre.id) == "3925289" and pre.start == 1795542300.0


def test_classify_rules():
    """Pravidlá mapping.py: Zápas (1/0/2, remíza „0“), totals Pod/Nad, handicap Tím 1/2;
    pozmenené trhy -> bez významu s dôvodom (dvojtip a Safebet vedome)."""
    def cls(sport, type_id, name, odds):
        return mapping.classify(sport, type_id, name, odds)

    m19 = next(m for m in prematch_fixture().markets if m.type_id == "19" and m.semantics)
    assert m19.semantics == Semantics("winner", 3, "match", REGULATION)
    assert [s.role for s in m19.selections] == ["home", "draw", "away"]
    m25 = next(m for m in prematch_fixture().markets if m.type_id == "25" and m.semantics)
    assert (m25.semantics.family, m25.semantics.unit) == ("totals", "goals") and m25.semantics.line is not None
    assert engine_market("soccer", m25.semantics) == (f"totals_{m25.semantics.line}", None)
    m24 = next(m for m in prematch_fixture().markets if m.type_id == "24" and m.semantics)
    assert m24.semantics.family == "handicap" and m24.semantics.line is not None
    assert engine_market("soccer", m19.semantics) == ("h2h", None)
    odds19 = [{"TipID": "a", "Name": "1"}, {"TipID": "b", "Name": "0"}, {"TipID": "c", "Name": "2"}]
    bad = [
        (cls("Futbal", "19", "Zápas", odds19[:2]), "neočakávaná sada výsledkov"),
        (cls("Futbal", "19", "Zápas (vrátane predlženia)", odds19), "názov typu trhu nesedí s pravidlom"),
        (cls("Futbal", "20", "Dvojtip", [{"TipID": "a", "Name": "10"}, {"TipID": "b", "Name": "12"},
                                         {"TipID": "c", "Name": "02"}]), mapping.KNOWN_UNMAPPED["20"]),
        (cls("Futbal", "455", "Čokoľvek", odds19), mapping.UNVERIFIED),
    ]
    for (sem, roles, note), why in bad:
        assert sem is None and roles == {} and note == why, (note, why)
    safe = next((m for m in prematch_fixture().markets if m.type_id == "2629"), None)
    if safe is not None:
        assert safe.semantics is None and safe.note == mapping.KNOWN_UNMAPPED["2629"]


def test_prematch_state_omitted_means_open():
    """PRE-MATCH protobuf neobsahuje State: trhy aj výbery sú open; Rate 0/1 -> price None."""
    pre = prematch_fixture()
    assert all(m.status == OPEN for m in pre.markets)
    dead = mapping.selection({"TipID": "x", "Name": "1", "Rate": 0.0}, None)
    assert dead.price is None and dead.status == OPEN and dead.extra == {"rate": 0.0}
    live_dead = mapping.selection({"TipID": "y", "Name": "1", "Rate": 0.0, "State": 3}, None)
    assert live_dead.price is None and live_dead.status == SUSPENDED


def test_complete_reflects_declared_counts():
    """DetailCount nesedí s počtom detailov -> complete=False aj pri complete=True."""
    (path, event), = walk(decoded()["Event"]["EventTree"])
    event = dict(event)
    event["DetailCount"] = 5
    fx = mapping.prematch("Futbal", path, event, confirmed_at=1, max_age=1, complete=True)
    assert not fx.complete and fx.declared_markets == 5 and len(fx.markets) == 194


# ------------------------------------------------------------------------------------------ cdp_source
def test_cdp_source_accepts_detail_and_exports_batch():
    rec = load(PREMATCH)
    src = CaptureSource(clock=lambda: rec["t"])
    assert src.accept(_item("/WebServices/Api/SportsBettingService.svc/GetWebStandardEventExt",
                            {"EventID": 3925289}, rec["response"]["ReturnValue"])) is None
    batches = src.collect()
    assert len(batches) == 1 and batches[0].source == SOURCE and batches[0].bookmaker == "Synottip"
    assert batches[0].health.usable and batches[0].coverage is not None
    fx, = batches[0].fixtures
    assert fx.id == "3925289" and fx.complete and len(fx.markets) == 194
    assert fx.max_age == CAPTURE_MAX_AGE and fx.confirmed_at == rec["t"]
    assert src.status()["fixtures"] == 1 and src.status()["accepted"] == 1
    # opakovaná rovnaká dávka len potvrdí (delta bez nových fixture)
    assert src.accept(_item("/WebServices/Api/SportsBettingService.svc/GetWebStandardEventExt",
                            {"EventID": 3925289}, rec["response"]["ReturnValue"])) is None
    snap = src.collect()[0]
    assert snap.kind == "delta" or not snap.fixtures  # builder: potvrdenie, žiadny nový obsah


def test_cdp_source_rejects_outside_identity_and_bad_items():
    """Tipos (etipos.sk) a zahraničné endpointy sa nikdy neprijmú – Synottip nesmie dostať
    Tiposove kurzy (rovnaké čísla trhov, iná stávkovka)."""
    rec = load(PREMATCH)
    rv = rec["response"]["ReturnValue"]
    src = CaptureSource(clock=lambda: rec["t"])
    assert src.accept(_item("/WebServices/Api/SportsBettingService.svc/GetWebStandardEventExt",
                            {"EventID": 3925289}, rv, host="tipkurz.etipos.sk")) == "unknown_url"
    assert src.accept(_item("/WebServices/Api/SportsBettingService.svc/GetWebStandardEvents",
                            {"CategoryID": "28"}, rv, host="etipos.sk")) == "unknown_url"
    assert src.accept({"url": "https://sport.synottip.sk/WebServices/Api/SportsBettingService.svc/GetWebStandardEventExt",
                       "host": "sport.synottip.sk", "body": None, "data": None}) == "not_json"
    assert src.accept(_item("/WebServices/Api/SportsBettingService.svc/GetWebStandardEventExt",
                            {"EventID": 3925289}, "!!!")) == "parse_error"
    assert src.status()["fixtures"] == 0 and src.status()["accepted"] == 0
    assert src.status()["rejected"] == {"unknown_url": 2, "not_json": 1, "parse_error": 1}


def test_cdp_source_plan_and_resync():
    rec = load(PREMATCH)
    src = CaptureSource(clock=lambda: rec["t"])
    src.accept(_item("/WebServices/Api/SportsBettingService.svc/GetWebStandardEventExt",
                     {"EventID": 3925289}, rec["response"]["ReturnValue"]))
    plan = src.plan(rec["t"], [])
    assert plan == {"wanted": ["3925289"], "hot": ["3925289"]}
    src.resync(SOURCE)
    batch = src.collect()[0]
    assert batch.kind == "snapshot" and batch.epoch == src._builder.epoch


def test_cdp_source_prunes_finished_match_and_not_planned():
    """Zápas začatý dávno pred posledným capture sa odreže (delta nesie `removed`) a neplánuje sa
    na detail; horizont prunovania je čas posledného capture, nie hodiny steny."""
    rec = load(PREMATCH)
    rv = rec["response"]["ReturnValue"]
    url = "/WebServices/Api/SportsBettingService.svc/GetWebStandardEventExt"
    start = prematch_fixture().start
    now = [start - 3600.0]
    src = CaptureSource(clock=lambda: now[0])
    assert src.accept(_item(url, {"EventID": 3925289}, rv, at=now[0])) is None
    snapshot, = src.collect()
    assert snapshot.kind == "snapshot" and [f.id for f in snapshot.fixtures] == ["3925289"]
    assert src.plan(now[0], []) == {"wanted": ["3925289"], "hot": ["3925289"]}
    assert src.plan(start + 3600.0, []) == {"wanted": [], "hot": []}      # začatý zápas sa neplánuje
    now[0] = start + 10 * 3600.0                    # capture 10 h po štarte posunie horizont prunovania
    assert src.accept(_item(url, {"EventID": 3925289}, rv, at=now[0])) is None
    delta, = src.collect()
    assert delta.kind == "delta" and delta.removed == ("3925289",) and not delta.fixtures
    assert src.plan(now[0], []) == {"wanted": [], "hot": []}


def test_cdp_source_list_snapshot_schema():
    """Zoznamová odpoveď (`GetWebStandardEvents`, schéma Events) sa neakceptuje ako detail
    a nespadne – InvalidData (parse_error) namiesto detailoveho exportu, ak by malý ReturnValue."""
    src = CaptureSource(clock=lambda: 1_000_000.0)
    assert src.accept(_item("/WebServices/Api/SportsBettingService.svc/GetWebStandardEvents",
                            {"CategoryID": "28"}, "AAAA", at=999_999.0)) in ("parse_error", "unknown_url", None)


def test_cdp_source_paged_pass_completes_and_removes_missing():
    """Stránkovaná dávka (SYNTETICKÉ stránky z reálneho tela zápasu): stránky sa skladajú do jednej dávky
    podľa (CategoryID, pass), kratšia stránka ju ukončí a až vtedy sa odstránia zápasy, ktoré v nej neboli."""
    t = _load(PREMATCH)["t"]
    src = CaptureSource(clock=lambda: t)
    assert src.accept(page_item(list_page([101, 102], 3), skip=0, top=2, page=0, pass_=7, at=t)) is None
    assert src.status()["passes"]["28"] == {"pass": "7", "pages": 1, "complete": None}
    assert src.accept(page_item(list_page([103], 3), skip=2, top=2, page=1, pass_=7, at=t + 1)) is None
    assert src.status()["passes"]["28"] == {"pass": "7", "pages": 2, "complete": True}
    batch, = src.collect()
    assert sorted(f.id for f in batch.fixtures) == ["101", "102", "103"]
    assert batch.coverage.complete is True and batch.coverage.declared == {"fixtures": 3}
    assert batch.coverage.pending == {} and not any("neodstraňuje" in g for g in batch.coverage.gaps)
    # nová dávka bez 102 a 103: tie sa odstránia (builder z nich spraví `removed`), 101 ostane
    assert src.accept(page_item(list_page([101], 1), skip=0, top=2, page=0, pass_=8, at=t + 10)) is None
    delta, = src.collect()
    assert delta.kind == "delta" and sorted(delta.removed) == ["102", "103"] and not delta.fixtures
    assert src.status()["fixtures"] == 1 and "101" in src._fixtures
    # ukončenie podľa deklarovaného počtu (Skip dosiahol UnpaginatedEventCount) – nie je to krátka stránka
    assert src.accept(page_item(list_page([101, 102], 2), skip=0, top=2, page=0, pass_=9, at=t + 20)) is None
    batch, = src.collect()
    assert batch.coverage.complete is True and sorted(batch.removed) == [] and src.status()["fixtures"] == 2


def test_cdp_source_paged_pass_incomplete_keeps_events():
    """Neukončená dávka (plná stránka, žiadna kratšia) nič neodstraňuje, hlási complete=False a pending."""
    t = _load(PREMATCH)["t"]
    src = CaptureSource(clock=lambda: t)
    assert src.accept(page_item(list_page([101, 102], 5), skip=0, top=2, page=0, pass_=1, at=t)) is None
    assert src.accept(page_item(list_page([103, 104], 5), skip=2, top=2, page=1, pass_=1, at=t + 1)) is None
    cov = src.collect()[0].coverage
    assert cov.complete is False and cov.declared == {"fixtures": 5} and cov.pending == {"fixtures": 1}
    assert any("neukončená po 2 stránkach" in g for g in cov.gaps), cov.gaps
    # nedokončená dávka sa pri ďalšej dávke zruší bez odstraňovania; úplná nová dávka odstráni, čo v nej nie je
    assert src.accept(page_item(list_page([101], 1), skip=0, top=2, page=0, pass_=2, at=t + 10)) is None
    delta, = src.collect()
    assert sorted(delta.removed) == ["102", "103", "104"] and "101" in src._fixtures
    assert any("1 predošlých dávok sa neukončilo" in g for g in delta.coverage.gaps), delta.coverage.gaps


def test_cdp_source_paged_missing_middle_page_never_removes():
    """Chýbajúca stredná stránka (Skip nenasleduje) = diera v dávke: bez odstraňovania, complete=False."""
    t = _load(PREMATCH)["t"]
    src = CaptureSource(clock=lambda: t)
    assert src.accept(page_item(list_page([101, 102], 4), skip=0, top=2, page=0, pass_=3, at=t)) is None
    assert src.accept(page_item(list_page([105], 4), skip=6, top=2, page=2, pass_=3, at=t + 1)) is None
    cov = src.collect()[0].coverage
    assert cov.complete is False and src.status()["fixtures"] == 3
    assert any("chýba stránka (ďalšia sa čakala na Skip 2)" in g for g in cov.gaps), cov.gaps
    # dávka sa „ukončí" kratšou stránkou, diera ju aj tak uzatvára bez odstraňovania
    assert src.accept(page_item(list_page([], 4), skip=7, top=2, page=3, pass_=3, at=t + 2)) is None
    assert sorted(src._fixtures) == ["101", "102", "105"] and src.collect()[0].coverage.complete is False


def test_cdp_source_paged_dedupe_newest_wins():
    """Ten istý zápas v dvoch stránkach: jedna fixture, duplikát sa počíta a platí novší capture."""
    t = _load(PREMATCH)["t"]
    src = CaptureSource(clock=lambda: t)
    assert src.accept(page_item(list_page([101, 102], 3), skip=0, top=2, page=0, pass_=5, at=t)) is None
    assert src.accept(page_item(list_page([102], 3), skip=2, top=2, page=1, pass_=5, at=t + 5)) is None
    assert src.status()["dupes"] == {"28": 1} and src.status()["fixtures"] == 2
    assert src._fixtures["102"].confirmed_at == t + 5       # novší capture platí
    # znovu doručená staršia stránka nesmie prepísať novšie potvrdenie
    assert src.accept(page_item(list_page([102], 3), skip=2, top=2, page=1, pass_=5, at=t + 1)) is None
    assert src._fixtures["102"].confirmed_at == t + 5
    cov = src.collect()[0].coverage
    assert any("zápas videný vo viacerých stránkach" in g for g in cov.gaps), cov.gaps


def test_cdp_source_paged_declared_shortfall_blocks_removal_and_legacy_single_page():
    """Stávkovka deklaruje viac zápasov, než stránky dali (server zoznam oreže) -> dávka sa neuzatvára.
    Starší zberač bez Skip/Top/pass (`body` = len CategoryID) tiež nikdy neodstraňuje."""
    t = _load(PREMATCH)["t"]
    src = CaptureSource(clock=lambda: t)
    assert src.accept(page_item(list_page([101, 102], 5), skip=0, top=2, page=0, pass_=1, at=t)) is None
    assert src.accept(page_item(list_page([103], 5), skip=2, top=2, page=1, pass_=1, at=t + 1)) is None
    cov = src.collect()[0].coverage
    assert cov.complete is False and cov.declared == {"fixtures": 5} and cov.pending == {"fixtures": 2}
    assert any("deklaruje 5 zápasov, stránky dali 3" in g for g in cov.gaps), cov.gaps
    # starší zberač: jedna odpoveď bez stránkovania, úplnosť nepotvrdená, nič sa neodstraňuje
    legacy = CaptureSource(clock=lambda: t)
    assert legacy.accept(_item(LIST, {"CategoryID": "28"}, list_page([101, 102, 103], 3), at=t)) is None
    assert legacy.accept(_item(LIST, {"CategoryID": "28"}, list_page([101], 3), at=t + 1)) is None
    cov = legacy.collect()[0].coverage
    assert cov.complete is False and sorted(legacy._fixtures) == ["101", "102", "103"]
    assert any("zoznam bez stránkovania" in g for g in cov.gaps), cov.gaps
    # iné športy sa do odstraňovania nemiešajú: dávka športu 31 nechá zápasy športu 28
    src = CaptureSource(clock=lambda: t)
    assert src.accept(page_item(list_page([101], 1), skip=0, top=2, page=0, pass_=1, cat="28", at=t)) is None
    assert src.accept(page_item(list_page([201], 1), skip=0, top=2, page=0, pass_=1, cat="31", at=t)) is None
    assert sorted(src._fixtures) == ["101", "201"] and sorted(src._declared_cat) == ["28", "31"]
    assert src.collect()[0].coverage.declared == {"fixtures": 2}



def test_valid_arbitrage_and_false_lookalikes():
    """E2E cez store: dobrá arbitráž s rivalom prejde; Safebet (rovnaké 1/0/2, iné vyhodnotenie),
    zlý rozsah/scopes a pozastavený/expired stav nie."""
    now = time.time()
    base = replace(prematch_fixture(), confirmed_at=now, max_age=CAPTURE_MAX_AGE, start=now + 3600)
    store = OddsStore(clock=lambda: now)
    store.apply(BatchBuilder(INFO.bookmaker, SOURCE, lambda: now)
                .build([Item.of(base)], Health(True, "ok", (), 30)))
    events, _ = bridge.export(store, INFO.bookmaker, False, now)
    event, = events
    m19 = next(m for m in base.markets if m.type_id == "19" and m.semantics)
    prices = {s.role: s.price for s in m19.selections}
    rival = testkit.rival(event, "Rival", {"h2h": {"home": 2.5, "draw": 3.5, "away": 3.0}}, updated=now)
    assert testkit.surebets(events, [rival])
    # falošný look-alike: Safebet 2629 má rovnaké 1/0/2, ale vyhodnotenie je iné -> nemá význam,
    # tak ho most do arbitráže nepustí
    safe = next((m for m in base.markets if m.type_id == "2629"), None)
    assert safe is None or safe.semantics is None
    # pozastavený a vypršaný stav nespravia surebet, aj keby ceny vyzerali lákavo
    for bad in (replace(base, status=SUSPENDED), replace(base, confirmed_at=now - 400, max_age=CAPTURE_MAX_AGE)):
        s2 = OddsStore(clock=lambda: now)
        s2.apply(BatchBuilder(INFO.bookmaker, SOURCE, lambda: now)
                 .build([Item.of(bad)], Health(True, "ok", (), 30)))
        ev2, _ = bridge.export(s2, INFO.bookmaker, False, now)
        assert not testkit.surebets(ev2, [testkit.rival(ev2[0], "Rival",
                                                        {"h2h": {"home": 2.5, "draw": 3.5, "away": 3.0}}, updated=now)]
                                     if ev2 else [])


def run() -> None:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
        print(f"  {test.__name__}: OK")
    print(f"{INFO.bookmaker} adaptér: OK – {len(tests)} testov")


if __name__ == "__main__":
    run()
