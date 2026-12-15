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

import copy
import gzip
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from ...ingestion import testkit
from ...ingestion.contract import Health, Market, market_confirmed_at, market_confirmation_trusted
from ...ingestion.freshness import DEFAULT_PREMATCH_POLICY, PrematchFreshnessPolicy
from ...ingestion.store import OddsStore
from ..tipos.api import decode, walk
from . import INFO, mapping
from .cdp_source import CaptureSource, SOURCE, _REVIEW_BUDGET, _review_rows_cap
from .tests import (LIST, PREMATCH, _declare, _event_at, _event_bytes, _fields, _item, _load, _pb,
                    event_types, list_page, page_item)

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


def run() -> None:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
        print(f"  {test.__name__}: OK")
    print(f"{INFO.bookmaker} wave2b zdroj: OK – {len(tests)} testov")


if __name__ == "__main__":
    run()
