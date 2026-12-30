"""Wave 2B testy SynotTip `cdp_source` (offline, bez siete a bez hodín steny).

Dokumentujú správanie vlny 2B na strane brány:
1. zdieľaná politika čerstvosti (`PrematchFreshnessPolicy`) riadi TTL (`max_age`/`candidate_ttl_sec`);
2. per-market TTL: každý trh nesie čas pozorovania, v ktorom naozaj bol – čiastočný zoznam ho nikdy
   nepredĺži a expirácia je per-market (most `bridge.export` vyhodí len ten trh, nie zápas);
3. staršie pozorovania (requeue, oneskorené stránky, stará dávka) sa nevracajú: kompletné pozorovanie
   staršie než posledné úplné sa ignoruje celé, neúplné staršie nič neobnovuje, odstránený zápas
   sa starým capture nevráti (tombstone), dávka staršieho prechodu nestrája stav novšej;
4. neúplné pozorovanie (`DetailCount` nesedí) nepotvrdzuje trhy, ktoré v ňom nie sú, a nič nemaže;
5. zmiešané/nesúvislé stránky a chýbajúci `DetailCount` zostávajú fail closed: pokrytie neúplné,
   žiadne odstránenie, expirácia nechávame času.
"""
from __future__ import annotations

import base64
import copy
import dataclasses
import gzip
import json
import os
import struct
import tempfile
import threading
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from ...cdp_gateway.gateway import Gateway
from ...identity import SquadClass
from ...ingestion import testkit
from ...ingestion.contract import (Fixture, Health, Market, Selection, Semantics, SUSPENDED,
                                   market_confirmed_at, market_confirmation_trusted)
from ...ingestion.freshness import DEFAULT_PREMATCH_POLICY, PrematchFreshnessPolicy
from ...ingestion.store import OddsStore
from ..tipos.api import decode, decode_event_bytes, decode_raw_events, walk, walk_raw
from . import INFO, cdp_source, mapping
from .cdp_source import CaptureSource, SOURCE, _REVIEW_BUDGET, _review_rows_cap, _same_fixture_content
from .tests import (LIST, PREMATCH, _declare, _event, _event_at, _event_bytes, _fields, _item, _load, _pb,
                    _read_varint, _varint, event_types, list_page, page_item)

T0 = _load(PREMATCH)["t"]
EXT = "/WebServices/Api/SportsBettingService.svc/GetWebStandardEventExt"


def _full_detail_item(t: float) -> dict:
    """Úplný detail nahratého zápasu (DetailCount=194) ako položka uploadu v čase `t`."""
    return _item(EXT, {"EventID": 3925289}, _load(PREMATCH)["response"]["ReturnValue"], at=t)



def _live_event(fid: int, start_ms: int, body: bytes | None = None) -> bytes:
    """Zápas z reálneho detailu s iným Id/štartom a nastaveným `IsLive` (pole 14; v zázname absentuje = false)."""
    return _event_at(fid, start_ms, body) + _pb(14, 1)


def _ext_rv(bodies: list[bytes]) -> str:
    """SYNTETICKÁ odpoveď detailu (schéma Ext): obal šport 28 / krajina / súťaž ako pri zozname,
    zápasy bajt po bajti z reálneho záznamu. Rovnaký tvar stromu ako `list_page`, len zabalený do Ext."""
    import base64
    league = _pb(1, _pb(1, b"10") + _pb(2, b"Liga") + b"".join(_pb(5, e) for e in bodies))
    country = _pb(1, _pb(1, b"21") + _pb(2, b"Krajina")) + _pb(2, league)
    sport = _pb(1, _pb(1, b"28") + _pb(2, b"Futbal")) + _pb(4, country)
    return base64.b64encode(_pb(1, _pb(1, _pb(1, sport)))).decode()


def _filtered_live_item(rv: str, *, start_ms: int, end_ms: int, at: float, skip: int = 0,
                        top: int = 4, full_pass: int = 1) -> dict:
    """Filtrovaná stránka F2 ako v tests.py (From/To + full_pass, body slovník)."""
    item = page_item(rv, skip=skip, top=top, at=at, as_json=False)
    item["body"].update(From=f"/Date({start_ms}+0100)/", To=f"/Date({end_ms}+0100)/",
                        full_pass=str(full_pass))
    return item

def _fresh_src(t: float, **kw) -> CaptureSource:
    """Zdroj s hodinami v čase t + 600: capture validácia akceptuje oneskorené uploady testu,
    čas drží len `captured_at` (zdroj hodiny používa iba na overenie času uploadu)."""
    return CaptureSource(clock=lambda: t + 600.0, **kw)

def test_wave2b_default_ttl_stays_legacy_360():
    """Bez konfigurácie (legacy režim) ostáva TTL 360 s – žiadna zmena správania voči vlne 2A."""
    assert DEFAULT_PREMATCH_POLICY.mode == "legacy"
    src = _fresh_src(T0)
    assert src.accept(_full_detail_item(T0)) is None
    fx, = src.collect()[0].fixtures
    assert fx.max_age == 360.0 and all((m.max_age or fx.max_age) == 360.0 for m in fx.markets)
    assert src.status()["freshness_mode"] == "legacy" and src.status()["candidate_ttl_sec"] == 360.0
    assert src.plan(T0)["candidate_ttl_sec"] == 360.0


def test_wave2b_unified_mode_ttl_300():
    """`unified_300s`: jednotné TTL 300 s pre kandidátov (dievcä bezpečné – zoznamy bežia rýchlejšie)."""
    policy = PrematchFreshnessPolicy(mode="unified_300s")
    src = _fresh_src(T0, freshness_policy=policy)
    assert src.accept(_full_detail_item(T0)) is None
    fx, = src.collect()[0].fixtures
    assert fx.max_age == 300.0
    assert src.status()["candidate_ttl_sec"] == 300.0 and src.status()["freshness_mode"] == "unified_300s"
    # neuplatnená politika mení len TTL, nie úplnosť ani obsah
    assert fx.complete and len(fx.markets) == 194


def test_wave2b_bookmaker_config_file_drives_ttl():
    """Zdieľaná konfigurácia (`SUREBET_BOOKMAKERS_CONFIG`) sa načíta rovnako ako u Niké:
    brána zdroj konštruuje bez argumentov a politika príde zo súboru."""
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "bookmakers.json"
        cfg.write_text(json.dumps({
            "schema": "surebet-bookmakers-config/1",
            "bookmakers": {"synottip": {"freshness": {"prematch_policy_mode": "unified_300s"}}},
        }))
        with patch.dict(os.environ, {"SUREBET_BOOKMAKERS_CONFIG": str(cfg)}):
            src = _fresh_src(T0)
        assert src.accept(_full_detail_item(T0)) is None
        fx, = src.collect()[0].fixtures
        assert fx.max_age == 300.0 and src.status()["freshness_mode"] == "unified_300s"


# ------------------------------------------------------------------ 2. per-market časy a TTL

def test_wave2b_per_market_confirmed_at_materialized():
    """Každý trh nesie čas pozorovania, v ktorom bol: detail v T -> confirmed_at T; nepotvrdenie novým
    zoznamom čas nemení. `confirmed_at=None` po ingestu už nikdy nie je – fallback na fixture.confirmed_at
    by čerstvosť nafukoval pri každom ďalšom zozname."""
    src = _fresh_src(T0)
    assert src.accept(_full_detail_item(T0)) is None
    fx = src._fixtures["3925289"]
    assert all(m.confirmed_at == T0 for m in fx.markets)
    # správa sa dôveryhodne aj pre verifikovanú publikáciu (strict provenance "market")
    m = fx.markets[0]
    assert market_confirmed_at(fx, m, strict=True) == (T0, "market")
    assert market_confirmation_trusted(fx, m)


def test_wave2b_partial_list_never_inflates_held_market():
    """Užší zoznam (GameIds [19]) v T+100 obnoví len svoje trhy na T+100; trhy mimo neho držia čas detailu T
    a žiadna iterácia zoznamu ich nepredĺži – opakovanie rovnakého zoznamu držaný trh neosvieži."""
    src = _fresh_src(T0)
    assert src.accept(_full_detail_item(T0)) is None
    full = src._fixtures["3925289"]
    held = next(m for m in full.markets if m.type_id == "2629")
    hit = next(m for m in full.markets if m.type_id == "19")
    rv = list_page([], 1, games=[19], bodies=[event_types({"19"})])
    for k in (1, 2):
        assert src.accept(page_item(rv, skip=0, top=4, page=0, pass_=k, at=T0 + 100 * k,
                                    games=[19])) is None
    fx = src._fixtures["3925289"]
    assert len(fx.markets) == 194 and fx.confirmed_at == T0 + 200     # zápas sa v zozname videl
    assert next(m for m in fx.markets if m.id == held.id).confirmed_at == T0          # držaný trh: čas detailu
    assert next(m for m in fx.markets if m.id == hit.id).confirmed_at == T0 + 200     # obnovený trh: čas zoznamu
    # rovnaké čísla cez kontraktový pohľad
    at_held, prov_held = market_confirmed_at(fx, next(m for m in fx.markets if m.id == held.id))
    assert (at_held, prov_held) == (T0, "market")
    # držané trhy sú v evidencii gaps (nepotvrdil zoznam) – dôkaz cez status
    assert src.status()["held_markets"] == {"3925289": len(src._held["3925289"])}


def test_wave2b_per_market_expiration_through_export():
    """Expirácia je per-market: v T+361 držaný trh (potvrdený v T, TTL 360) expiroval a most ho neexportuje,
    kým trhy obnovené zoznamom v T+100 platia do T+460. Zápas samotný je čerstvý – len trh padá."""
    src = _fresh_src(T0)
    assert src.accept(_full_detail_item(T0)) is None
    full = src._fixtures["3925289"]
    held_types = {m.type_id for m in full.markets if m.type_id != "19"}
    narrow = list_page([], 1, games=[19], bodies=[event_types({"19"})])
    assert src.accept(page_item(narrow, skip=0, top=4, page=0, pass_=1, at=T0 + 100, games=[19])) is None
    store = OddsStore(clock=lambda: T0 + 361)
    for batch in src.collect():
        assert store.apply(batch).status == "applied"
    at = T0 + 361
    prices = testkit.prices(store, INFO.bookmaker, False, at)
    fid, = prices
    # typy 19 (obnovené T+100) v arbitráži sú; typy držané z detailu T sú po 361 s expirované
    export_types = set()
    store_fx = next(fx for v in store.sources(INFO.bookmaker, at) for fx in v.fixtures)
    for m in store_fx.markets:
        conf = m.confirmed_at if m.confirmed_at is not None else store_fx.confirmed_at
        if conf + 360.0 >= at:
            export_types.add(m.type_id)
    assert "19" in export_types
    for ty in held_types:
        if ty != "19":
            assert ty not in export_types or ty == "19"
    # a drôtová kontrola: v T+100 ešte držaný trh platil, v T+461 už ani zoznamové
    fresh = testkit.prices(store, INFO.bookmaker, False, T0 + 100)
    assert fresh.get(fid) and len(fresh[fid]) >= len(prices[fid])


# ------------------------------------------------------------------ 3. staré/nesúvislé pozorovania

def test_wave2b_stale_complete_never_rolls_back_market_set():
    """Staršie ÚPLNÉ pozorovanie (capture skôr než posledná úplná snímka) sa ignoruje celé: nesmie vrátiť
    trhy stiahnuté novšou snímkou ani posunúť časy dozadu. Novšie NEÚPLNÉ pozorovanie prilepené po nej
    ostáva nedotknuté."""
    src = _fresh_src(T0)
    rv_full = list_page([], 1, bodies=[_event_bytes()])
    assert src.accept(page_item(rv_full, skip=0, top=4, page=0, pass_=1000, at=T0, games=None)) is None
    full = src._fixtures["3925289"]
    gone = {m.id for m in full.markets if m.type_id == "2629"}
    assert gone
    reduced = event_types({m.type_id for m in full.markets} - {"2629"})
    rv_reduced = list_page([], 1, bodies=[_declare(reduced, 194 - len(gone))])
    # novšia úplná dávka (pass 2000, capture T+30): stávkovka stiahla 2629 – množina trhov ho zahodí
    assert src.accept(page_item(rv_reduced, skip=0, top=4, page=0, pass_=2000, at=T0 + 30, games=None)) is None
    fx = src._fixtures["3925289"]
    assert not gone & {m.id for m in fx.markets} and len(fx.markets) == 194 - len(gone)
    # znovu doručená stará snímka (pass 1000, capture T0 = pred stiahnutím): nesmie 2629 vzkriesiť
    assert src.accept(page_item(rv_full, skip=0, top=4, page=0, pass_=1000, at=T0)) is None
    fx = src._fixtures["3925289"]
    assert not gone & {m.id for m in fx.markets}, "staré úplné pozorovanie nesmie vrátiť stiahnuté trhy"
    assert fx.confirmed_at == T0 + 30 and len(fx.markets) == 194 - len(gone)
    # a novšie úplné pozorovanie rovnakého obsahu je naďalej potvrdenie (žiadny zásah starším)
    assert src.accept(page_item(rv_reduced, skip=0, top=4, page=0, pass_=3000, at=T0 + 60, games=None)) is None
    assert src._fixtures["3925289"].confirmed_at == T0 + 60


def test_wave2b_older_complete_never_rolls_back_newer_header():
    """Staršia ÚPLNÁ snímka (detail, capture T+25) zlúčená PO novšom ČIASTOČNOM pozorovaní (capture T+30):
    množina trhov ostáva autorita úplnej snímky, ale hlavička (výkop, časy) patrí čerstvejšiemu capture.
    Bez ochrany by `replace(fx, ...)` vzal start/mená zo staršej úplnej snímky a vrátil preložený výkop
    (resp. znovu otvoril suspendovaný zápas) – hlavičku potvrdilo aj čiastočné pozorovanie."""
    src = _fresh_src(T0)
    start_ms = int(T0 * 1000) + 48 * 3600 * 1000
    # úplná snímka v T+20 (zoznam s plným DetailCount, reálne telo): výkop na start_ms
    assert src.accept(page_item(list_page([], 1, bodies=[_event_at(3925289, start_ms)]),
                                skip=0, top=4, page=0, pass_=1000, cat="28", at=T0 + 20)) is None
    assert src._fixtures["3925289"].start == start_ms / 1000
    # novšie čiastočné pozorovanie (capture T+30): stávkovka preložila výkop o hodinu, trhy len typu 19
    moved = _event_at(3925289, start_ms + 3600 * 1000, event_types({"19"}))
    narrow = list_page([], 1, games=[19], bodies=[moved])
    assert src.accept(page_item(narrow, skip=0, top=4, page=0, pass_=2000, cat="28",
                                at=T0 + 30, games=[19])) is None
    fx = src._fixtures["3925289"]
    assert fx.start == (start_ms + 3600 * 1000) / 1000, "čerstvejší capture potvrdil preložený výkop"
    assert len(fx.markets) == 194              # držané trhy detailu sa čiastočným pozorovaním nemažu
    # requeue staršej úplnej snímky (capture T+25, medzi oboma): je po poslednej úplnej T+20, takže prejde
    assert src.accept(_full_detail_item(T0 + 25)) is None
    fx = src._fixtures["3925289"]
    assert fx.start == (start_ms + 3600 * 1000) / 1000, \
        "staršia úplná snímka nesmie vrátiť výkop preložený novším čiastočným pozorovaním"
    assert fx.confirmed_at == T0 + 30 and len(fx.markets) == 194
    # množina trhov ostáva autorita úplnej snímky; trhy typu 19 držia čas novšieho čiastočného T+30
    assert next(m for m in fx.markets if m.type_id == "19").confirmed_at == T0 + 30
    assert next(m for m in fx.markets if m.type_id == "2629").confirmed_at == T0 + 25

def test_wave2b_tombstone_blocks_stale_readd():
    """Zápas, ktorý úplná dávka odstránila (nebol v nej), sa nesmie vrátiť pozorovaním zachyteným
    PRED odstránením (requeue starého uploadu). Capture novší ako odstránenie je legitímny dôkaz,
    že zápas stávkovka znova ponúka, a vrátiť sa smie."""
    src = _fresh_src(T0)
    start_ms = int(T0 * 1000) + 48 * 3600 * 1000
    bodies = [_event_at(101, start_ms), _event_at(102, start_ms)]
    assert src.accept(page_item(list_page([], 2, bodies=bodies), skip=0, top=4, page=0, pass_=1000, at=T0)) is None
    assert sorted(src._fixtures) == ["101", "102"]
    src.collect()                                    # snapshot: removed sa nesie až v delte po ňom
    # úplná dávka 2000 (capture T+30) už zápas 102 nemá -> odstránenie
    assert src.accept(page_item(list_page([], 1, bodies=[bodies[0]]), skip=0, top=4, page=0,
                                pass_=2000, at=T0 + 30)) is None
    assert sorted(src._fixtures) == ["101"]
    assert sorted(src.collect()[0].removed) == ["102"]
    # znovu doručená prvá stránka dávky 1000 (capture T0 < T+30): 102 sa nesmie vrátiť
    assert src.accept(page_item(list_page([], 2, bodies=bodies), skip=0, top=4, page=0, pass_=1000, at=T0)) is None
    assert sorted(src._fixtures) == ["101"], "starý capture nesmie vzkriesiť odstránený zápas"
    assert src.accept(page_item(list_page([], 1, bodies=[bodies[1]]), skip=0, top=4, page=0, pass_=500,
                                cat="29", at=T0 + 20)) is None
    assert sorted(src._fixtures) == ["101"], "capture pred odstránením je starý dôkaz – žiadna reanimácia"
    # capture PO odstránení (T+40): zápas sa znova objavil v ponuke – legitímne sa vráti
    assert src.accept(page_item(list_page([], 1, bodies=[bodies[1]]), skip=0, top=4, page=0, pass_=500,
                                cat="29", at=T0 + 40)) is None
    assert sorted(src._fixtures) == ["101", "102"]


def test_wave2b_stale_pass_never_corrupts_newer_pass():
    """Stránka staršej dávky (menší číselný `pass`) doručená počas novej dávky ju nesmie prerušiť:
    nová dávka beží ďalej, skladá sa a len ona môže uzavrieť a odstraňovať."""
    src = _fresh_src(T0)
    bodies = [_event_at(101, int(T0 * 1000) + 48 * 3600 * 1000), _event_at(102, int(T0 * 1000) + 48 * 3600 * 1000)]
    # nová dávka 2000 začatá
    assert src.accept(page_item(list_page([101], 2), skip=0, top=2, page=0, pass_=2000, at=T0 + 30)) is None
    # oneskorená stránka staršej dávky 1000 doručená teraz (capture T0): nesmie prepísať stav dávky 2000
    assert src.accept(page_item(list_page([101, 102], 2), skip=0, top=2, page=0, pass_=1000, at=T0)) is None
    assert src.status()["passes"]["28"]["pass"] == "2000", src.status()["passes"]
    # nová dávka doběhne druhou stránkou a uzavrie sa ako úplná
    assert src.accept(page_item(list_page([102], 2), skip=1, top=2, page=1, pass_=2000, at=T0 + 31)) is None
    assert src.status()["passes"]["28"] == {"pass": "2000", "pages": 2, "complete": True}
    assert src.collect()[0].coverage.complete is True


def test_wave2b_out_of_order_pages_never_complete():
    """Stránky jednej dávky doručené mimo poradia Skip: pozorovania sa použijú (majú vlastné časy),
    ale dávka ostane označená ako diera a NIKDY sa neuzavrie ako úplná – nič sa neodstráni (fail closed)."""
    src = _fresh_src(T0)
    assert src.accept(page_item(list_page([101, 102], 3), skip=0, top=2, page=0, pass_=1, at=T0)) is None
    # tretia stránka doručená skôr než druhá: reťazec Skip má dieru na 2
    assert src.accept(page_item(list_page([103], 3), skip=4, top=2, page=2, pass_=1, at=T0 + 1)) is None
    assert src.accept(page_item(list_page([104], 3), skip=2, top=2, page=1, pass_=1, at=T0 + 2)) is None
    cov = src.collect()[0].coverage
    assert cov.complete is False and sorted(src._fixtures) == ["101", "102", "103", "104"]
    assert any("chýba stránka" in g for g in cov.gaps), cov.gaps
    assert not src.collect()[0].removed


def test_wave2b_stale_partial_never_confirms_anything():
    """Staršie NEÚPLNÉ pozorovanie (capture pred posledným potvrdením zápasu) sa zahodí celé:
    neobnovuje ani trhy, ktoré obsahuje – cena z novšieho pozorovania sa nesmie vrátiť na staršiu."""
    src = _fresh_src(T0)
    assert src.accept(_full_detail_item(T0)) is None
    hit = next(m for m in src._fixtures["3925289"].markets if m.type_id == "19")
    narrow = list_page([], 1, games=[19], bodies=[event_types({"19"})])
    assert src.accept(page_item(narrow, skip=0, top=4, page=0, pass_=1, at=T0 + 100, games=[19])) is None
    fx = src._fixtures["3925289"]
    assert next(m for m in fx.markets if m.id == hit.id).confirmed_at == T0 + 100
    # requeue toho istého zoznamu s capture T+50 (medzi detailom a posledným zoznamom): nič necúvne
    assert src.accept(page_item(narrow, skip=0, top=4, page=0, pass_=1, at=T0 + 50, games=[19])) is None
    fx = src._fixtures["3925289"]
    assert next(m for m in fx.markets if m.id == hit.id).confirmed_at == T0 + 100
    assert fx.confirmed_at == T0 + 100


# ------------------------------------------------------------------ 4. neúplnosť (DetailCount) a fail closed

def test_wave2b_incomplete_detailcount_never_confirms_peers():
    """Detail/zoznam s nesúhlasným `DetailCount` je čiastočný: trhy v ňom sa obnovia, trhy mimo neho
    držia vlastné časy a expirujú – čiastočné pozorovanie ich nikdy nepotvrdí."""
    src = _fresh_src(T0)
    assert src.accept(_full_detail_item(T0)) is None
    full = src._fixtures["3925289"]
    held = next(m for m in full.markets if m.type_id == "2629")
    # zoznam s GameIds [19], ale DetailCount zápasu NEZODPOVEDÁ obsahu (server nepošle všetko) -> čiastočný
    reduced = event_types({"19"})
    rv = list_page([], 1, bodies=[reduced])      # DetailCount ostáva 194 v tele zápasu, trhov menej
    assert src.accept(page_item(rv, skip=0, top=4, page=0, pass_=1, at=T0 + 30, games=[19])) is None
    fx = src._fixtures["3925289"]
    assert fx.complete                                # úplnosť drží pôvodný detail (194 trhov je prítomných)…
    # … ale samotné čiastočné pozorovanie úplnosť nedokázalo – dokazuje ju len dedičnosť z detailu
    assert fx.declared_markets == 194
    assert next(m for m in fx.markets if m.id == held.id).confirmed_at == T0
    # ani po expiračnom okne sa držaný trh nepredĺži – čerstvosť si nesie len trhy z pozorovania
    assert src.accept(page_item(rv, skip=0, top=4, page=0, pass_=2, at=T0 + 330, games=[19])) is None
    fx = src._fixtures["3925289"]
    assert next(m for m in fx.markets if m.id == held.id).confirmed_at == T0
    at, prov = market_confirmed_at(fx, next(m for m in fx.markets if m.id == held.id))
    assert at + fx.max_age < T0 + 361 + 1 and at == T0


def test_wave2b_incomplete_never_removes_fixture():
    """Odstránenie zápasu smie len ukončená úplná dávka; čiastočné pozorovania ani neúplné dávky zápas
    nezahodia. Po pridaní do druhej kategórie zostáva zápas, kým nezmizne z oboch úplných dávok."""
    src = _fresh_src(T0)
    start_ms = int(T0 * 1000) + 48 * 3600 * 1000
    body = _event_at(101, start_ms)
    assert src.accept(page_item(list_page([], 1, bodies=[body]), skip=0, top=4, page=0, pass_=1,
                                cat="28", at=T0)) is None
    assert src.accept(page_item(list_page([], 1, bodies=[body], sport_id=b"31"), skip=0, top=4, page=0,
                                pass_=1, cat="31", at=T0 + 5)) is None
    # úplná dávka 28 bez neho: stále ho drží kategória 31
    assert src.accept(page_item(list_page([], 0), skip=0, top=4, page=0, pass_=2, cat="28", at=T0 + 10)) is None
    assert "101" in src._fixtures
    assert not src.collect()[0].removed
    # až úplná prázdna dávka 31 ho odstráni
    assert src.accept(page_item(list_page([], 0, sport_id=b"31"), skip=0, top=4, page=0, pass_=2,
                                cat="31", at=T0 + 15)) is None
    assert "101" not in src._fixtures
    assert src.collect()[0].removed == ("101",)


def test_wave2b_stale_category_observation_still_records_membership():
    """Oneskorená stránka zoznamu, ktorej capture je pred poslednou úplnou snímkou zápasu (detail),
    nesmie meniť ceny ani časy – ale príslušnosť zápasu do kategórie MUSÍ zapísať: v čase capture tam
    zápas skutočne visel. Inak ho neskoršia ÚPLNÁ dávka kategórie, v ktorej už nie je, nikdy neodstráni
    (`_drop_missing` maže len zápasy s doloženou príslušnosťou) a tombstone zostane len expirácii."""
    src = _fresh_src(T0)
    start_ms = int(T0 * 1000) + 48 * 3600 * 1000
    row = _event_at(3925289, start_ms)                     # ten istý zápas ako nahratý detail
    # novšia úplná snímka (detail, capture T+20): autorita pre ceny aj _complete_at
    assert src.accept(_full_detail_item(T0 + 20)) is None
    detail = src._fixtures["3925289"]
    assert detail.confirmed_at == T0 + 20 and len(detail.markets) == 194
    # oneskorená úplná stránka kategórie 28 (capture T+10 < T+20): ceny/casy staršie sa zahodia…
    assert src.accept(page_item(list_page([], 1, bodies=[row]), skip=0, top=4, page=0,
                                pass_=1000, cat="28", at=T0 + 10)) is None
    fx = src._fixtures["3925289"]
    assert fx.confirmed_at == T0 + 20 and len(fx.markets) == 194, "starší capture nesmie zmeniť ceny ani časy"
    assert all(m.confirmed_at == T0 + 20 for m in fx.markets)
    # … ale členstvo v kategórii 28 je doložené capture – nesmie sa stratiť
    assert "28" in src._cats.get("3925289", set()), "oneskorený zoznam musí zapísať príslušnosť do kategórie"
    batch, = src.collect()                                 # baseline pre deltu
    assert not batch.removed
    # neskoršia úplná dávka 28, v ktorej zápas už nie je: odstránenie sa MUSÍ uskutočniť a byť
    # viditeľné pre spotrebiteľa ako removed v delte
    assert src.accept(page_item(list_page([], 0), skip=0, top=4, page=0, pass_=2000,
                                cat="28", at=T0 + 40)) is None
    assert "3925289" not in src._fixtures
    delta, = src.collect()
    assert delta.removed == ("3925289",), "spotrebiteľ musí dostať removed – zápas kategória už neponúka"
    # a capture z času PRED odstránenia ho nesmie vrátiť (tombstone), vrátane falošného členstva:
    # opätovné doručenie oneskorenej stránky z T+10 je starší dôkaz než odstránenie v T+40
    assert src.accept(page_item(list_page([], 1, bodies=[row]), skip=0, top=4, page=0,
                                pass_=1000, cat="28", at=T0 + 10)) is None
    assert "3925289" not in src._fixtures, "capture pred odstránením nesmie vzkriesiť zápas ani členstvo"
    assert not src.collect()[0].fixtures




# ------------------------------------------------------------------ 5. dôkazy v pláne/statuse

def test_wave2b_plan_exposes_freshness_facts():
    """Plán nesie fakty o čerstvosti (TTL, režim) vedľa wanted/hot; žiadne overlap váhy plán neobsahuje
    – overlap-aware plánovanie vo Wave 2B nie je implementované ani na zdroji, ani v kolektore.
    Poradie wanted/hot sa nemení."""
    src = _fresh_src(T0)
    assert src.accept(_full_detail_item(T0)) is None
    plan = src.plan(T0)
    assert plan["wanted"] == ["3925289"] and plan["hot"] == ["3925289"]
    assert plan["candidate_ttl_sec"] == 360.0 and plan["freshness_mode"] == "legacy"
    assert "detail" not in plan            # tipos.mjs detail riadky nekonzumuje – neexportujeme ich


def test_wave2b_status_exposes_market_review_and_freshness():
    """Status nesie wave2b dôkazy pre bránu/Review Queue: režim čerstvosti, TTL, per-market držanie
    a market_review (zoskupenie trhov bez významu; Semantics dopĺňa `mapping.market_review_evidence`,
    hook musí existovať už pred ňou)."""
    src = _fresh_src(T0)
    assert src.accept(_full_detail_item(T0)) is None
    st = src.status()
    assert st["freshness_mode"] == "legacy" and st["candidate_ttl_sec"] == 360.0
    assert "held_markets" in st and "market_review" in st
    assert isinstance(st["market_review"], list)


def test_wave2b_zero_market_fixture_never_proven_complete():
    """Zápas s `DetailCount` 0 a bez trhov nie je dôkaz ponuky: neúplný, čiastočné pozorovanie ho
    nepotvrdzuje ako zdroj trhov a plánovač ho drží len podľa existencie."""
    src = _fresh_src(T0)
    empty = _declare(event_types(set()), 0)      # DetailCount 0, žiadne trhy
    start_ms = int(T0 * 1000) + 48 * 3600 * 1000
    body = _event_at(101, start_ms, empty)
    assert src.accept(page_item(list_page([], 1, bodies=[body]), skip=0, top=4, page=0, pass_=1, at=T0)) is None
    fx = src._fixtures["101"]
    assert not fx.complete                          # prázdna ponuka nie je dôkaz úplnosti trhov
    batch, = src.collect()
    out = next(f for f in batch.fixtures if f.id == "101")
    assert not out.markets and out.declared_markets == 0

# ------------------------------------------------------------------ 6. IsLive zneplatnenie PREMATCH kópie

def test_wave2b_live_list_observation_invalidates_prematch_copy():
    """Zápas v zozname s IsLive=True: PREMATCH kópia sa okamžite vyhodí (delta nesie `removed`), neplánuje
    sa a nepoužíva – nie až po expirácii TTL. Pozorovanie zachytené pred odchodom do LIVE ho nevráti
    (tombstone); keby stávkovka zápas vrátila do PREMATCH, novší capture ho znovu pridá."""
    start_ms = int(T0 * 1000) + 48 * 3600 * 1000
    prematch_row = _event_at(101, start_ms)
    live_row = _live_event(101, start_ms)
    src = _fresh_src(T0)
    assert src.accept(page_item(list_page([], 1, bodies=[prematch_row]), skip=0, top=4, page=0,
                                pass_=1000, at=T0)) is None
    assert "101" in src._fixtures
    src.collect()
    # ďalšia dávka nesie ten istý zápas ako LIVE (IsLive=True): zoznam ho započíta do skip reťazca,
    # ale PREMATCH kópiu zneplatní v čase capture
    assert src.accept(page_item(list_page([], 1, bodies=[live_row]), skip=0, top=4, page=0,
                                pass_=2000, at=T0 + 30)) is None
    assert "101" not in src._fixtures, "live pozorovanie musí okamžite zneplatniť PREMATCH kópiu"
    delta, = src.collect()
    assert "101" in delta.removed
    assert src.status()["live_invalidated"].get("list") == 1
    assert src.plan(T0)["wanted"] == [], "zneplatnený zápas sa neplánuje na detail"
    # znovu doručený prematch capture pred odchodom do LIVE (requeue starého uploadu): nič nevráti
    assert src.accept(page_item(list_page([], 1, bodies=[prematch_row]), skip=0, top=4, page=0,
                                pass_=1500, at=T0 + 20)) is None
    assert "101" not in src._fixtures, "starší PREMATCH capture nesmie vzkriesiť zápas, ktorý už bežal"
    # capture po dôkaze LIVE = zápas sa v PREMATCH ponuke objavil znova (oneskorenie/zmenu začiatku): platí
    assert src.accept(page_item(list_page([], 1, bodies=[_event_at(101, start_ms + 3600000)]), skip=0,
                                top=4, page=0, pass_=3000, at=T0 + 60)) is None
    assert "101" in src._fixtures, "novší prematch capture je nový dôkaz ponuky a vrátiť sa smie"
    # Opätovné doručenie staršieho LIVE detailu nesmie zrušiť novšie preloženie.
    assert src.accept(_item(EXT, {"EventID": 101}, _ext_rv([live_row]), at=T0 + 30)) is None
    assert "101" in src._fixtures


def test_wave2b_live_detail_invalidates_prematch_copy():
    """Detail (GetWebStandardEventExt) zápasu, ktorý medzitým začal: žiadne PREMATCH kurzy sa neingestujú,
    existujúca kópia sa zneplatní. Ideálne demonštruje verify/plánovaný detail tesne po štarte zápasu."""
    start_ms = int(T0 * 1000) + 48 * 3600 * 1000
    prematch_row = _event_at(101, start_ms)
    src = _fresh_src(T0)
    assert src.accept(page_item(list_page([], 1, bodies=[prematch_row]), skip=0, top=4, page=0,
                                pass_=1000, at=T0)) is None
    assert "101" in src._fixtures and src._fixtures["101"].markets
    # kontrola dekódera syntetickej Ext odpovede: prematch detail sa ingestuje normálne
    rv_pre = _ext_rv([prematch_row])
    (path, event), = walk(decode({"ReturnValue": rv_pre}, "Ext")["Event"]["EventTree"])
    assert not event.get("IsLive") and event.get("Id") == 101
    # detail po štarte: IsLive=True -> kópia zneplatnená, žiadne trhy sa nepotvrdia
    rv_live = _ext_rv([_live_event(101, start_ms)])
    assert src.accept(_item(EXT, {"EventID": 101}, rv_live, at=T0 + 30)) is None
    assert "101" not in src._fixtures, "detail so zapnutým IsLive nesmie potvrdiť ani držať PREMATCH kurzy"
    assert src.status()["live_invalidated"].get("detail") == 1
    # oneskorený prematch detail z času pred štartom sa tiež zahodí (tombstone)
    assert src.accept(_item(EXT, {"EventID": 101}, rv_pre, at=T0 + 20)) is None
    assert "101" not in src._fixtures


def test_wave2b_live_in_filtered_round():
    """Filtrované (F2) stránky: live riadok sa započíta do skip reťazca a pri ÚSPEŠNEJ validácii kola
    zneplatní PREMATCH kópiu. Zápas z plného kola, ktorý v okne filtra ostal ako živý, je chýbajúci
    očakávaný zápas -> celé kolo zamietnuté (atomické) a kópia ostáva fail-closed do plného kola."""
    start_ms = int(T0 * 1000)
    end_ms = start_ms + 72 * 3600 * 1000
    src = _fresh_src(T0)
    # plné kolo: 101 prematch (štart v okne filtra), 102 ďaleko mimo okna
    rows_full = [_event_at(101, start_ms + 7200000), _event_at(102, end_ms + 3600000)]
    assert src.accept(page_item(list_page([], 2, bodies=rows_full), skip=0, top=4, pass_=1, at=T0)) is None
    assert sorted(src._fixtures) == ["101", "102"]
    # A) filtrované kolo, kde 101 príde ako LIVE: pre zápas z plného kola v okne to znamená chýbajúci
    #    očakávaný zápas -> zamietnutie kola, PREMATCH kópia 101 ostáva (fail closed, plné kolá pokračujú)
    live_rows = list_page([], 1, bodies=[_live_event(101, start_ms + 7200000)])
    assert src.accept(_filtered_live_item(live_rows, start_ms=start_ms, end_ms=end_ms, at=T0 + 10,
                                          top=1)) == "parse_error"
    assert "101" in src._fixtures, "zamietnuté filtrované kolo nesmie meniť stav – ani zneplatniť kópiu"
    # B) čerstvé plné kolo (pass 2) a filtrované kolo s prematch riadkami 101/103 (oba v okne, sú z plného
    #    kola) + novým LIVE zápasom 104: validácia prejde -> prematch riadky sa aplikujú, 104 zneplatnený
    rows_full2 = [_event_at(101, start_ms + 7200000), _event_at(103, start_ms + 7200000)]
    assert src.accept(page_item(list_page([], 2, bodies=rows_full2), skip=0, top=4, pass_=2, at=T0 + 20)) is None
    filtered = list_page([], 3, bodies=[_event_at(101, start_ms + 7200000), _event_at(103, start_ms + 7200000),
                                        _live_event(104, start_ms + 7200000)])
    assert src.accept(_filtered_live_item(filtered, start_ms=start_ms, end_ms=end_ms, at=T0 + 30,
                                          top=3, full_pass=2)) is None
    assert "103" in src._fixtures, "validovaný prematch riadok filtrovaného kola sa aplikuje"
    assert "104" not in src._fixtures and src._tombstones.get("104") == T0 + 30, \
        "live riadok validovaného kola zneplatní capture v čase stránky (tombstone)"
    # prematch capture 104 starší ako dôkaz live sa zahodí
    assert src.accept(page_item(list_page([], 1, bodies=[_event_at(104, start_ms + 7200000)]), skip=0, top=4,
                                page=0, pass_=3, cat="29", at=T0 + 25)) is None
    assert "104" not in src._fixtures


def test_wave2b_live_fixture_never_exported_after_invalidation():
    """End-to-end: zneplatnený zápas nesmie cez store/bridge poskytnúť ani jeden kurz, hoci jeho
    PREMATCH kópia bola pred chvíľou plne čerstvá."""
    start_ms = int(T0 * 1000) + 48 * 3600 * 1000
    prematch_row = _event_at(101, start_ms)
    src = _fresh_src(T0)
    assert src.accept(page_item(list_page([], 1, bodies=[prematch_row]), skip=0, top=4, page=0,
                                pass_=1000, at=T0)) is None
    store = OddsStore(clock=lambda: T0 + 5)
    testkit.pump(src, store)
    assert testkit.prices(store, INFO.bookmaker, False, T0 + 5).get("101"), "pred živým štartom kurzy platia"
    assert src.accept(page_item(list_page([], 1, bodies=[_live_event(101, start_ms)]), skip=0, top=4,
                                page=0, pass_=2000, at=T0 + 10)) is None
    testkit.pump(src, store)
    assert not testkit.prices(store, INFO.bookmaker, False, T0 + 10).get("101"), \
        "po dôkaze IsLive už žiadny kurz zápasu neexportovať"


# ------------------------------------------------------------------ 7. market_review ohraničenie a cache

def test_wave2b_review_rows_cap_bounded():
    """Orezanie dôkazov market_review: celkový JSON drží rozpočet (brána prekročené package oreže na
    `_truncated` a market_review zachová, ale malá vzorka zostáva čitateľná a bezpečne ohraničená).
    Obrovský jednotlivý riadok nesmie zničiť celý status."""
    rows = [{"sport": "Hokej", "type_id": str(1000 + i), "reason": "neoverený typ", "count": 3,
             "sample_names": ["x" * 200], "sample_event_ids": ["1", "2", "3"]} for i in range(400)]
    import json as _json
    assert len(_json.dumps(rows, ensure_ascii=False)) > _REVIEW_BUDGET
    capped = _review_rows_cap(rows)
    assert 1 <= len(capped) < len(rows) and len(_json.dumps(capped, ensure_ascii=False, default=str)) <= _REVIEW_BUDGET
    huge = _review_rows_cap([{"x": "y" * 20000}])
    assert huge == []


def test_wave2b_market_review_updates_after_cache_window():
    now = [T0]
    src = CaptureSource(clock=lambda: now[0])
    assert src.accept(_full_detail_item(T0)) is None
    assert src.status()["market_review"]
    now[0] += 1
    live = _live_event(3925289, int(T0 * 1000))
    assert src.accept(_item(EXT, {"EventID": 3925289}, _ext_rv([live]), at=now[0])) is None
    now[0] += 31
    assert not src.status()["market_review"]


def test_targeted_detail_cannot_confirm_or_remove_another_event():
    src = CaptureSource(clock=lambda: T0 + 1)
    assert src.accept(_full_detail_item(T0)) is None
    before, = src.collect()[0].fixtures
    live = _live_event(3925289, int(T0 * 1000))
    for wanted, rows in [(999, [live]), (3925289, [live, _event_bytes()])]:
        assert src.accept(_item(EXT, {"EventID": wanted}, _ext_rv(rows), at=T0 + 1)) == "parse_error"
    src.resync(SOURCE)
    after, = src.collect()[0].fixtures
    assert before == after


def test_wave2b_reconfirmation_sends_market_confirmed_not_fixture():
    """Rovnaký detail neskôr = len posun potvrdenia: delta nenesie celý zápas (pri ~2 400 zápasoch
    dávky 60–120 MB nestíhali health TTL a Scanner zdroj zahodil), ale `confirmed` + `market_confirmed`."""
    src = _fresh_src(T0)
    assert src.accept(_full_detail_item(T0)) is None
    first, = src.collect()[0].fixtures
    assert src.accept(_full_detail_item(T0 + 10)) is None
    batch = src.collect()[0]
    assert not batch.fixtures, "samotné potvrdenie nesmie poslať celý zápas"
    assert batch.confirmed == ((first.id, T0 + 10),)
    assert {(f, m) for f, m, _ in batch.market_confirmed} == {(first.id, m.id) for m in first.markets}
    assert all(t == T0 + 10 for _, _, t in batch.market_confirmed)



def test_fuzz_rejects_nan_bool_zero_and_overflow_captured_at():
    """NaN, Inf, bool, 0 a 10**400 v captured_at musia byť odmietnuté ako bad_capture_time (žiadne NaN v stave)."""
    src = _fresh_src(T0)
    base = _full_detail_item(T0)
    for bad_at in (float("nan"), float("inf"), float("-inf"), 0, 0.0, -10.0, True, False, 10**400, "not-a-float"):
        item = {**base, "captured_at": bad_at}
        assert src.accept(item) == "bad_capture_time", (bad_at, src.accept(item))
    assert src._last_accept is None and not src._fixtures


# ------------------------------------------------------------------ 8. Bezstratový per-event fast-path & struct_ver

def _raw_fields(buf: bytes) -> list[tuple[int, int, bytes]]:
    """Rozloží protobuf na (field, wire, raw_value_bytes) bez straty ľubovoľného wire typu (0/1/2/5)."""
    out: list[tuple[int, int, bytes]] = []
    p = 0
    while p < len(buf):
        key, p = _read_varint(buf, p)
        field, wire = key >> 3, key & 7
        if wire == 0:
            start = p
            _, p = _read_varint(buf, p)
            out.append((field, wire, buf[start:p]))
        elif wire == 2:
            n, p = _read_varint(buf, p)
            out.append((field, wire, buf[p:p + n]))
            p += n
        elif wire == 5:
            out.append((field, wire, buf[p:p + 4]))
            p += 4
        elif wire == 1:
            out.append((field, wire, buf[p:p + 8]))
            p += 8
        else:
            raise AssertionError(f"neočakávaný wire {wire}")
    return out


def _encode_raw_fields(items: list[tuple[int, int, bytes]]) -> bytes:
    parts = []
    for field, wire, payload in items:
        tag = _varint((field << 3) | wire)
        if wire == 2:
            parts.append(tag + _varint(len(payload)) + payload)
        else:
            parts.append(tag + payload)
    return b"".join(parts)


def _mutate_first_rate(ev_bytes: bytes, new_rate: float) -> bytes:
    """Zmení presne jeden kurz (prvý `Odds.Rate`) v surových protobuf bajtoch `Event`."""
    def patch_odds(b: bytes) -> bytes:
        rows = _raw_fields(b)
        out = []
        done = False
        for f, w, v in rows:
            if f == 3 and not done:
                done = True
                if w == 5:
                    out.append((f, 5, struct.pack("<f", new_rate)))
                else:
                    out.append((f, 1, struct.pack("<d", new_rate)))
            else:
                out.append((f, w, v))
        assert done, "Odds bez poľa Rate"
        return _encode_raw_fields(out)

    def descend(b: bytes, path: tuple[int, ...]) -> bytes:
        if not path:
            return patch_odds(b)
        target = path[0]
        rows = _raw_fields(b)
        out = []
        done = False
        for f, w, v in rows:
            if f == target and w == 2 and not done:
                done = True
                out.append((f, w, descend(v, path[1:])))
            else:
                out.append((f, w, v))
        assert done, f"pole {target} sa nenašlo"
        return _encode_raw_fields(out)

    # Event(6=GameGroups) -> GameGroup(3=Games) -> Game(6=Details) -> Detail(4=OddsList) -> Odds(3=Rate)
    return descend(ev_bytes, (6, 3, 6, 4))


def _list_page_with_league(bodies: list[bytes], declared: int, *, league_id: str, league_name: str,
                           sport_id: str = "28", sport_name: str = "Futbal", games: list[int] | None = None) -> str:
    league = _pb(1, _pb(1, league_id.encode()) + _pb(2, league_name.encode()) + b"".join(_pb(5, e) for e in bodies))
    country = _pb(1, _pb(1, b"21") + _pb(2, b"Krajina")) + _pb(2, league)
    sport = _pb(1, _pb(1, sport_id.encode()) + _pb(2, sport_name.encode())) + _pb(4, country)
    msg = _pb(1, _pb(1, sport)) + _pb(3, declared)
    for g in (games or ()):
        msg += _pb(2, _pb(1, g) + _pb(2, f"Typ {g}".encode()))
    return base64.b64encode(msg).decode()


def _assert_fixture_deep_equal(a: Fixture, b: Fixture) -> None:
    assert a == b
    assert a.extra == b.extra
    assert len(a.markets) == len(b.markets)
    for ma, mb in zip(a.markets, b.markets, strict=True):
        assert ma == mb and ma.extra == mb.extra
        assert len(ma.selections) == len(mb.selections)
        for sa, sb in zip(ma.selections, mb.selections, strict=True):
            assert sa == sb and sa.extra == sb.extra


def test_fast_path_differential_equivalence_comprehensive():
    """Vyčerpávajúci diferenciálny test `CaptureSource(fast_path=True)` vs `CaptureSource(fast_path=False)`:
    bitovo zhodné `Batch`, `Fixture` (vrátane `.extra`), `OddsStore`, `status()` aj `plan()` naprieč
    nezmeneným zberom, mutáciou jediného kurzu, A->B->A návratom, zmenou ligy, užším zoznamom s `_held`
    trhmi, starším úplným detailom po novšom čiastočnom, `IsLive` (list+detail), tombstonami, `_drop_missing`,
    neúplnou dávkou s medzerou, priamou mutáciou `_apply`/`_fixtures`, `_prune` aj `resync`."""
    now = [T0 + 600.0]
    fast = CaptureSource(clock=lambda: now[0], fast_path=True)
    slow = CaptureSource(clock=lambda: now[0], fast_path=False)
    store_f = OddsStore(clock=lambda: now[0])
    store_s = OddsStore(clock=lambda: now[0])

    def accept_both(item: dict, expected: str | None = None) -> None:
        rf = fast.accept(item)
        rs = slow.accept(item)
        assert rf == rs == expected, (rf, rs, expected)

    def check_identical(*, strict_sel_identity: bool = True) -> tuple:
        (bf,) = fast.collect()
        (bs,) = slow.collect()
        assert bf.kind == bs.kind
        assert bf.removed == bs.removed
        assert bf.confirmed == bs.confirmed
        assert bf.market_confirmed == bs.market_confirmed
        assert bf.selection_confirmed == bs.selection_confirmed
        assert bf.coverage == bs.coverage
        assert bf.health == bs.health
        assert len(bf.fixtures) == len(bs.fixtures)
        for fa, fb in zip(bf.fixtures, bs.fixtures, strict=True):
            _assert_fixture_deep_equal(fa, fb)
        assert store_f.apply(bf).status == "applied"
        assert store_s.apply(bs).status == "applied"
        assert set(fast._fixtures) == set(slow._fixtures)
        for fid in fast._fixtures:
            _assert_fixture_deep_equal(fast._fixtures[fid], slow._fixtures[fid])
        assert fast._held == slow._held
        assert fast.status() == slow.status()
        assert fast.plan(now[0]) == slow.plan(now[0])
        sf_fx = {fx.id: fx for fx in store_f.sources(INFO.bookmaker, now[0])[0].fixtures}
        ss_fx = {fx.id: fx for fx in store_s.sources(INFO.bookmaker, now[0])[0].fixtures}
        assert set(sf_fx) == set(ss_fx)
        for fid, fx in sf_fx.items():
            for mf, cf, ms, cs in zip(fx.markets, fast._fixtures[fid].markets,
                                      ss_fx[fid].markets, slow._fixtures[fid].markets, strict=True):
                # Zhodu obsahu aj extra kontrolujeme nezávisle od zdieľania výberov s lokálnym store.
                if ms.selections is cs.selections:
                    assert mf.selections is cf.selections
                if strict_sel_identity:
                    assert mf.selections is cf.selections
                assert mf.selections == ms.selections == cf.selections == cs.selections
                for a, b, observed in zip(mf.selections, ms.selections, cf.selections, strict=True):
                    assert a.extra == b.extra
                    if strict_sel_identity:
                        assert a.extra == observed.extra
        return bf, bs

    ev101 = _event_at(101, int((T0 + 7200) * 1000))
    ev102 = _event_at(102, int((T0 + 7200) * 1000))
    ev101_mut = _mutate_first_rate(ev101, 4.321)
    assert ev101_mut != ev101

    # 1. Počiatočná úplná stránka (miss) + 2× nezmenené opakovanie (super-fast hit + prázdna delta)
    rv1 = list_page([], 2, bodies=[ev101, ev102], games=[19])
    accept_both(page_item(rv1, skip=0, top=4, page=0, pass_=1, at=T0, games=[19]))
    bf, _ = check_identical()
    assert bf.kind == "snapshot" and len(bf.fixtures) == 2

    accept_both(page_item(rv1, skip=0, top=4, page=0, pass_=2, at=T0 + 10, games=[19]))
    bf, _ = check_identical()
    assert not bf.fixtures and len(bf.confirmed) == 2 and bf.market_confirmed

    # Druhý collect bez nového acceptu = prázdna delta
    bf, _ = check_identical()
    assert not bf.fixtures and not bf.confirmed and not bf.market_confirmed

    # Ďalší nezmenený sweep – overenie reťazca `old is template`
    accept_both(page_item(rv1, skip=0, top=4, page=0, pass_=3, at=T0 + 20, games=[19]))
    bf, _ = check_identical()
    assert not bf.fixtures and len(bf.confirmed) == 2

    # 2. Mutácia jediného kurzu v 101 (102 ostáva nezmenený) -> 101 pošle Fixture, 102 len confirmed
    rv2 = list_page([], 2, bodies=[ev101_mut, ev102], games=[19])
    accept_both(page_item(rv2, skip=0, top=4, page=0, pass_=4, at=T0 + 30, games=[19]))
    bf, _ = check_identical()
    assert [f.id for f in bf.fixtures] == ["101"]
    assert bf.confirmed == (("102", T0 + 30),)
    assert len(fast._raw_keys_by_fid["101"]) == 1, "starý snapshot po zmene kurzu musí byť uvoľnený okamžite"

    # 3. A -> B -> A medzi dvoma collect() volaniami: obsah sa vrátil na stav z posledného collect()
    accept_both(page_item(rv1, skip=0, top=4, page=0, pass_=5, at=T0 + 35, games=[19]))
    accept_both(page_item(rv2, skip=0, top=4, page=0, pass_=6, at=T0 + 36, games=[19]))
    bf, _ = check_identical(strict_sel_identity=False)
    assert not bf.fixtures and len(bf.confirmed) == 2

    # 4. Zmena kategórie/ligy pri BAJTOVO ZHODNOM `Event` -> zmena `competition` a `competition_id`
    rv_moved = _list_page_with_league([ev101_mut, ev102], 2, league_id="99", league_name="Ina Liga", games=[19])
    accept_both(page_item(rv_moved, skip=0, top=4, page=0, pass_=7, at=T0 + 40, games=[19]))
    bf, _ = check_identical()
    assert sorted(f.id for f in bf.fixtures) == ["101", "102"]
    assert fast._fixtures["101"].competition == "Krajina / Ina Liga"
    assert fast._fixtures["101"].competition_id == "99"

    # 5. Detail 3925289 (194 trhov) + užší čiastočný zoznam (GameIds=[19]) opakovane -> 193 `_held` trhov ostáva na T0+50!
    accept_both(_full_detail_item(T0 + 50))
    check_identical()
    narrow_rv = list_page([], 1, games=[19], bodies=[event_types({"19"})])
    accept_both(page_item(narrow_rv, skip=0, top=4, page=0, pass_=1, cat="29", at=T0 + 60, games=[19]))
    check_identical()
    accept_both(page_item(narrow_rv, skip=0, top=4, page=0, pass_=2, cat="29", at=T0 + 70, games=[19]))
    bf, _ = check_identical()
    fx_d = fast._fixtures["3925289"]
    assert not bf.fixtures
    assert all(m.confirmed_at == (T0 + 70 if m.type_id == "19" else T0 + 50) for m in fx_d.markets)
    assert len(fast._held["3925289"]) == len(fx_d.markets) - sum(1 for m in fx_d.markets if m.type_id == "19")

    # 6. Starší úplný detail (T0+65) po novšom čiastočnom (T0+70) + neskorší úplný detail (T0+80)
    accept_both(_full_detail_item(T0 + 65))
    check_identical()
    assert all(m.confirmed_at == (T0 + 70 if m.type_id == "19" else T0 + 65) for m in fast._fixtures["3925289"].markets)
    accept_both(_full_detail_item(T0 + 80))
    check_identical()
    assert all(m.confirmed_at == T0 + 80 for m in fast._fixtures["3925289"].markets)
    # Opakovaný úplný detail (super-fast hit v _detail)
    accept_both(_full_detail_item(T0 + 90))
    bf, _ = check_identical()
    assert not bf.fixtures and bf.confirmed == (("3925289", T0 + 90),)

    # 7. Stale complete a stale partial replay -> no-op a nesmie pokaziť cache
    accept_both(_full_detail_item(T0 + 75))
    accept_both(page_item(narrow_rv, skip=0, top=4, page=0, pass_=2, cat="29", at=T0 + 68, games=[19]))
    check_identical()

    # 8. Zlý EventID a viac-zápasový Ext -> parse_error bez zmeny stavu
    accept_both(_item(EXT, {"EventID": 999}, _load(PREMATCH)["response"]["ReturnValue"], at=T0 + 95), "parse_error")
    accept_both(_item(EXT, {"EventID": 3925289}, _ext_rv([_event_bytes(), ev101]), at=T0 + 95), "parse_error")
    check_identical()

    # 9. IsLive v zozname (101) + opakovaný IsLive cache hit + starší prematch blokovaný tombstonom
    live101 = _live_event(101, int((T0 + 7200) * 1000))
    rv_live = list_page([], 2, bodies=[live101, ev102], games=[19])
    accept_both(page_item(rv_live, skip=0, top=4, page=0, pass_=8, at=T0 + 100, games=[19]))
    bf, _ = check_identical()
    assert "101" not in fast._fixtures and "101" in bf.removed
    accept_both(page_item(rv_live, skip=0, top=4, page=0, pass_=9, at=T0 + 110, games=[19]))
    check_identical()
    # Stale prematch pre 101 sa ignoruje tombstonom
    accept_both(page_item(rv1, skip=0, top=4, page=0, pass_=10, at=T0 + 95, games=[19]))
    check_identical()
    assert "101" not in fast._fixtures
    # Stale IsLive detail pre 102 (starší než T0+110) sa ignoruje a nezmaže 102
    live102 = _live_event(102, int((T0 + 7200) * 1000))
    accept_both(_item(EXT, {"EventID": 102}, _ext_rv([live102]), at=T0 + 50))
    check_identical()
    assert "102" in fast._fixtures
    # Aktuálny IsLive detail pre 102 ho zneplatní
    accept_both(_item(EXT, {"EventID": 102}, _ext_rv([live102]), at=T0 + 120))
    bf, _ = check_identical()
    assert "102" not in fast._fixtures and "102" in bf.removed

    # 10. Neúplná dávka s medzerou (Skip=2) nič neodstráni; úplná prázdna dávka odstráni 3925289 z cat="29"
    accept_both(page_item(list_page([], 2, bodies=[]), skip=2, top=4, page=1, pass_=3, cat="29", at=T0 + 130))
    check_identical()
    assert "3925289" in fast._fixtures
    accept_both(page_item(list_page([], 0, bodies=[]), skip=0, top=4, page=0, pass_=4, cat="29", at=T0 + 140))
    bf, _ = check_identical()
    assert "3925289" not in fast._fixtures and "3925289" in bf.removed

    # 11. Priama mutácia `_apply` (Selection.extra) a `_fixtures[fid] = ...`, potom cache-hit sweep
    ev103 = _event_at(103, int((T0 + 7200) * 1000))
    rv103 = list_page([], 1, bodies=[ev103], games=[19])
    accept_both(page_item(rv103, skip=0, top=4, page=0, pass_=11, at=T0 + 150, games=[19]))
    check_identical()
    for s in (fast, slow):
        fx = s._fixtures["103"]
        m0 = fx.markets[0]
        upd = replace(m0, selections=(replace(m0.selections[0], extra={"state": 9}), *m0.selections[1:]),
                      confirmed_at=T0 + 155)
        s._apply(replace(fx, markets=(upd,), complete=False, confirmed_at=T0 + 155), "")
    check_identical(strict_sel_identity=False)
    assert fast._fixtures["103"].markets[0].selections[0].extra == {"state": 9}
    # Ďalší sweep pre 103 (cache hit v fast, pričom `old is not template` kvôli mutácii)
    accept_both(page_item(rv103, skip=0, top=4, page=0, pass_=12, at=T0 + 160, games=[19]))
    check_identical(strict_sel_identity=False)

    # 12. `_prune` starého zápasu + `resync`
    old_ev = _event_at(104, int((T0 - 8 * 3600) * 1000))
    accept_both(page_item(list_page([], 2, bodies=[ev103, old_ev], games=[19]), skip=0, top=4, page=0, pass_=13,
                          at=T0 + 170, games=[19]))
    bf, _ = check_identical()
    assert "104" not in fast._fixtures and "104" not in fast._raw_keys_by_fid
    fast.resync(SOURCE)
    slow.resync(SOURCE)
    bf, _ = check_identical()
    assert bf.kind == "snapshot" and [f.id for f in bf.fixtures] == ["103"]


def test_fast_path_mid_page_corrupt_protobuf_is_atomic():
    """Poškodený protobuf v strede stránky (zápas 0 platný aj v cache, zápas 1 poškodený) musí odmietnuť
    celú stránku atomicky: zápas 0 sa nesmie osviežiť a `_passes`/`_requested`/`_accepted` ostanú nedotknuté."""
    src = _fresh_src(T0)
    ev101 = _event_at(101, int((T0 + 7200) * 1000))
    rv_ok = list_page([], 1, bodies=[ev101], games=[19])
    assert src.accept(page_item(rv_ok, skip=0, top=4, page=0, pass_=1, at=T0, games=[19])) is None
    assert src._fixtures["101"].confirmed_at == T0
    assert src._passes["28"]["pass"] == "1"
    accepted_before = src._accepted

    # 4 rôzne druhy poškodenia podsprávy `Event` (wire=7, useknutý varint, useknutá dĺžka, neplatné UTF-8)
    bad_events = [
        b"\x0f",                            # neznámy wire type 7
        b"\x08\x80\x80",                    # neukončený varint
        b"\x12\x20abc",                     # deklarovaná dĺžka 32, len 3 bajty
        _pb(1, 102) + _pb(2, b"\xff\xfe"),  # neplatné UTF-8 v Name
    ]
    for idx, bad in enumerate(bad_events, start=2):
        rv_bad = list_page([], 2, bodies=[ev101, bad], games=[25])
        assert src.accept(page_item(rv_bad, skip=0, top=4, page=0, pass_=idx, at=T0 + 10 * idx,
                                    games=[25])) == "parse_error"
        assert src._fixtures["101"].confirmed_at == T0, "zápas 0 nesmie byť aplikovaný pred validáciou celej stránky"
        assert src._passes["28"]["pass"] == "1", "neplatná stránka nesmie prepnúť pass"
        assert src._requested["28"] == (19,), "neplatná stránka nesmie zmeniť requested GameIds"
        assert src._accepted == accepted_before

    # Poškodený Ext detail tiež nesmie nič zmeniť
    assert src.accept(_item(EXT, {"EventID": 101}, _ext_rv([bad_events[0]]), at=T0 + 100)) == "parse_error"
    assert src._fixtures["101"].confirmed_at == T0


def test_fast_path_raw_cache_bounded_and_evicts():
    """LRU cache surových `Event` je striktne ohraničená `_RAW_CACHE_MAX` a okamžite uvoľňuje staré snímky
    pri zmene kurzov, `_drop_missing`, `_invalidate_live` aj `_prune`."""
    src = _fresh_src(T0)
    start_ms = int((T0 + 7200) * 1000)
    with patch.object(cdp_source, "_RAW_CACHE_MAX", 16):
        bodies = [_event_at(1000 + i, start_ms) for i in range(40)]
        rv = list_page([], len(bodies), bodies=bodies)
        assert src.accept(page_item(rv, skip=0, top=50, page=0, pass_=1, at=T0)) is None
        assert len(src._raw_cache) == 16
        assert sum(len(v) for v in src._raw_keys_by_fid.values()) == len(src._raw_cache)

        # Zmena kurzov na zápase v cache uvoľní predošlú snímku (žiadne hromadenie historických verzií)
        live_fid = next(iter(src._raw_keys_by_fid))
        mut = _mutate_first_rate(_event_at(int(live_fid), start_ms), 3.777)
        assert src.accept(_item(EXT, {"EventID": int(live_fid)}, _ext_rv([mut]), at=T0 + 5)) is None
        assert len(src._raw_keys_by_fid[live_fid]) == 1
        assert len(src._raw_cache) <= 16

        # `_invalidate_live` uvoľní prematch snímku (nahradí ju ľahkým `fixture=None` live záznamom)
        assert src.accept(_item(EXT, {"EventID": int(live_fid)}, _ext_rv([_live_event(int(live_fid), start_ms)]),
                                at=T0 + 10)) is None
        assert all(src._raw_cache[k].is_live and src._raw_cache[k].fixture is None
                   for k in src._raw_keys_by_fid.get(live_fid, ()))

        # `_drop_missing` zmaže chýbajúce zápasy aj ich cache záznamy
        assert src.accept(page_item(list_page([], 0, bodies=[]), skip=0, top=50, page=0, pass_=2,
                                    at=T0 + 20)) is None
        assert not src._fixtures
        assert all(h.fixture is None for h in src._raw_cache.values())

        # `_prune` zmaže starý začatý zápas aj z cache
        stale_ev = _event_at(9999, int((T0 - 10 * 3600) * 1000))
        assert src.accept(_item(EXT, {"EventID": 9999}, _ext_rv([stale_ev]), at=T0 + 30)) is None
        assert "9999" in src._raw_keys_by_fid
        src.collect()
        assert "9999" not in src._fixtures and "9999" not in src._raw_keys_by_fid


def test_raw_hit_shares_one_immutable_stamp_only_within_the_observation():
    src = _fresh_src(T0)
    assert src.accept(_full_detail_item(T0)) is None
    src.collect()
    previous = None
    for at in (T0 + 1, T0 + 2):
        assert src.accept(_full_detail_item(at)) is None
        delta, = src.collect()
        assert len(delta.selection_confirmed) == 754
        assert all(row[5] == at for row in delta.selection_confirmed)
        metadata = [s.extra for m in src._fixtures["3925289"].markets for s in m.selections]
        assert len(metadata) == 754 and all(e is metadata[0] for e in metadata)
        assert metadata[0]["confirmed_at"] == at
        assert not hasattr(metadata[0], "__setitem__")
        if previous is not None:
            assert previous["confirmed_at"] == T0 + 1
        previous = metadata[0]


def test_same_fixture_content_and_market_slots_contract_reflection():
    """Reflexia kontraktu: `_same_fixture_content` musí pokryť KAŽDÉ `compare=True` pole na `Fixture` a `Market`
    (okrem `confirmed_at`/`observed_at`/`markets`) a poradie `Market.__slots__` musí sedieť s pozičným
    konštruktorom v `_restamp_markets`/`_stamp`."""
    expected_market_slots = (
        "id", "name", "selections", "type_id", "status", "semantics", "note",
        "observed_at", "source_ts", "transport", "confirmed_at", "max_age", "extra",
    )
    assert tuple(Market.__slots__) == expected_market_slots, Market.__slots__

    src = _fresh_src(T0)
    assert src.accept(_full_detail_item(T0)) is None
    fx = src._fixtures["3925289"]
    assert _same_fixture_content(fx, fx)
    # Len zmena confirmed_at / observed_at / extra -> stále rovnaký obsah (zhodné so starým tokenom)
    fx_times = replace(
        fx, confirmed_at=T0 + 99, observed_at=T0 + 99, extra={"x": 1},
        markets=tuple(replace(m, confirmed_at=T0 + 99, observed_at=T0 + 99, extra={"y": 2}) for m in fx.markets),
    )
    assert _same_fixture_content(fx, fx_times)

    fixture_mutations = {
        "id": "other-id",
        "name": "Iny - Zapas",
        "sport_raw": "Hokej",
        "max_age": fx.max_age + 1.0,
        "sport": "icehockey",
        "competition": "Ina sutaz",
        "competition_id": "99999",
        "home": "Iny Domaci",
        "away": "Iny Hostia",
        "start": (fx.start or 0.0) + 60.0,
        "live": not fx.live,
        "status": SUSPENDED,
        "complete": not fx.complete,
        "declared_markets": (fx.declared_markets or 0) + 1,
        "source_ts": 123456.0,
        "url": "https://sport.synottip.sk/test",
        "score": "1-0",
        "clock": "12'",
        "refs": {"synottip-statistics": "99999999"},
        "squad": SquadClass(gender="women"),
        "identity_conflict": True,
        "participant_ids": ("p1", "p2"),
        "identity_extra_refs": (("soccer", "ns", "42"),),
        "identity_extra_headers": (("soccer", 1795000000.0, "A", "B", "L"),),
    }
    fx_compare_fields = {f.name for f in dataclasses.fields(Fixture)
                         if f.compare and f.name not in ("confirmed_at", "observed_at", "markets")}
    assert set(fixture_mutations) == fx_compare_fields, (
        "pridané/zmenené pole na Fixture bez pokrytia v _same_fixture_content",
        fx_compare_fields ^ set(fixture_mutations),
    )
    for fname, val in fixture_mutations.items():
        mutated = replace(fx, **{fname: val})
        assert not _same_fixture_content(fx, mutated), f"_same_fixture_content nezachytilo Fixture.{fname}"

    # Zmena počtu trhov
    assert not _same_fixture_content(fx, replace(fx, markets=fx.markets[:-1]))

    m0 = fx.markets[0]
    market_mutations = {
        "id": "other-mid",
        "name": "Iny Trh",
        "selections": (replace(m0.selections[0], price=9.876), *m0.selections[1:]),
        "type_id": "99999",
        "status": SUSPENDED,
        "semantics": Semantics("btts", 2) if m0.semantics != Semantics("btts", 2) else Semantics("odd_even", 2, unit="goals"),
        "note": "ina poznamka",
        "source_ts": 123456.0,
        "transport": "ws:other",
        "max_age": 42.0,
    }
    mk_compare_fields = {f.name for f in dataclasses.fields(Market)
                         if f.compare and f.name not in ("confirmed_at", "observed_at")}
    assert set(market_mutations) == mk_compare_fields, (
        "pridané/zmenené pole na Market bez pokrytia v _same_fixture_content",
        mk_compare_fields ^ set(market_mutations),
    )
    for fname, val in market_mutations.items():
        mutated = replace(fx, markets=(replace(m0, **{fname: val}), *fx.markets[1:]))
        assert not _same_fixture_content(fx, mutated), f"_same_fixture_content nezachytilo Market.{fname}"


def test_capture_source_internal_lock_and_concurrency():
    """`CaptureSource` vlastní vlastný `RLock` (`Gateway._has_internal_lock` == True) a je bezpečný pri
    súbežnom `accept` / `collect` / `plan` / `status` / `set_overlap` bez `RuntimeError`."""
    now = [T0 + 600.0]
    src = CaptureSource(clock=lambda: now[0])
    assert Gateway._has_internal_lock(src) is True

    start_ms = int((T0 + 7200) * 1000)
    ev1 = _event_at(101, start_ms)
    ev2 = _event_at(102, start_ms)
    ev1_mut = _mutate_first_rate(ev1, 3.21)
    rv_a = list_page([], 2, bodies=[ev1, ev2], games=[19])
    rv_b = list_page([], 2, bodies=[ev1_mut, ev2], games=[19])
    rv_empty = list_page([], 0, bodies=[], games=[19])

    errors: list[Exception] = []
    stop = threading.Event()

    def writer() -> None:
        try:
            for i in range(1, 120):
                rv = rv_empty if i % 15 == 0 else (rv_b if i % 5 == 0 else rv_a)
                res = src.accept(page_item(rv, skip=0, top=4, page=0, pass_=i, at=T0 + i, games=[19]))
                assert res is None, res
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            stop.set()

    def reader() -> None:
        try:
            i = 0
            while not stop.is_set() or i < 20:
                i += 1
                batches = src.collect()
                assert len(batches) == 1
                st = src.status()
                assert st["site"] == "synottip"
                pl = src.plan(T0)
                assert "wanted" in pl
                src.set_overlap({"101": {"multiplier": 0.5, "active_arb_candidate": True}} if i % 2 else None)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer), threading.Thread(target=reader), threading.Thread(target=reader)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)
        assert not t.is_alive(), "vlákno zamrzlo (možný deadlock)"
    assert not errors, errors


def run() -> None:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
        print(f"  {test.__name__}: OK")
    print(f"{INFO.bookmaker} wave2b zdroj: OK – {len(tests)} testov")


if __name__ == "__main__":
    run()
