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
from ...ingestion.contract import OPEN, OVERTIME, REGULATION, SUSPENDED, Fixture, Health, Semantics
from ...ingestion.semantics import engine_market
from ...markets import combo_outcomes
from ...ingestion.store import OddsStore
from . import INFO, mapping
from . import cdp_source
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
    out = [(f"{PREMATCH}.json.gz", [prematch_fixture()])]
    for probe, sport in (("probe_ext_3906268", "Hokej"), ("probe_ext_3966550", "Futbal"),
                         ("probe_ext_3990278", "Basketbal"), ("probe_ext_3993929", "Tenis")):
        rec = load(probe)
        (path, event), = walk(decode(rec["response"], "Ext")["Event"]["EventTree"])
        out.append((f"{probe}.json.gz", [mapping.prematch(sport, path, event, confirmed_at=rec["t"],
                                                          max_age=CAPTURE_MAX_AGE, complete=True)]))
    return out


def test_recorded_statistics_ref_reaches_native_event():
    from unittest.mock import patch
    from ... import config
    from ...ingestion import registry, wire
    from ...ingestion.contract import from_json, to_json
    from ...ingestion.tests import Loopback

    fx = prematch_fixture()
    builder = BatchBuilder(INFO.bookmaker, SOURCE, clock=lambda: fx.confirmed_at)
    batch = builder.build([Item.of(fx)], Health(True, "ok", (), 60.0))
    (output,) = from_json(to_json(batch)).fixtures
    event = bridge.native_event(output, INFO.bookmaker, SOURCE)
    assert event is not None and event.refs == {"synottip-statistics": "74166014"}

    store = OddsStore(clock=lambda: fx.confirmed_at)
    assert store.apply(batch).status == "applied"
    with patch.object(config, "INGEST_REMOTE", {}), patch.object(config, "CDP_GATEWAY_URL", "https://gateway.invalid"):
        gateway = registry.build(INFO.key)
    remote = registry.build_remote(INFO.key, "https://export.invalid", "")
    assert (gateway.url, remote.url) == ("https://gateway.invalid", "https://export.invalid")
    for reader in (gateway, remote):
        assert isinstance(reader, wire.BaseChromeAdapter)
        reader._http, reader._clock = Loopback(store), lambda: fx.confirmed_at
        snapshot, = reader.collect()
        restored, = snapshot.fixtures
        assert snapshot.health.usable and restored.refs == event.refs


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


def _event_at(fid: int, start_ms: int, body: bytes | None = None) -> bytes:
    return b"".join(_pb(1, fid) if f == 1 else _pb(4, _pb(1, start_ms)) if f == 4 else _pb(f, v)
                    for f, v in _fields(_event_bytes() if body is None else body))


def list_page(fids: list[int], declared: int | None, *, games: list[int] | None = None,
              bodies: list[bytes] | None = None, sport_id: bytes = b"28") -> str:
    """SYNTETICKÁ stránka zoznamu (schéma Events): obal šport 28 / krajina / súťaž + zápasy z reálneho záznamu.
    `declared = None` = stránka bez poľa 3 (`UnpaginatedEventCount`); `games` = pole 2 (`AvailableGames`);
    `bodies` = hotové bajty zápasov (napr. len trhy filtrované ako GameIds) namiesto `fids`."""
    events = list(bodies) if bodies is not None else [_event(fid) for fid in fids]
    league = _pb(1, _pb(1, b"10") + _pb(2, b"Liga") + b"".join(_pb(5, e) for e in events))
    country = _pb(1, _pb(1, b"21") + _pb(2, b"Krajina")) + _pb(2, league)
    sport = _pb(1, _pb(1, sport_id) + _pb(2, b"Futbal")) + _pb(4, country)
    count = b"" if declared is None else _pb(3, declared)
    filt = b"".join(_pb(2, _pb(1, gid)) for gid in (games or ()))
    return base64.b64encode(_pb(1, _pb(1, sport)) + count + filt).decode()


def event_types(types: set[str]) -> bytes:
    """Zápas z reálneho detailu, ale len trhy daných typov – presne to, čo vráti zoznam s `GameIds`."""
    out = []
    for f, v in _fields(_event_bytes()):
        if f != 6:                                   # Id, názov, dátum … ostávajú bajt po baji
            out.append(_pb(f, v))
            continue
        group, kept = [], False
        for gf, gv in _fields(v):
            if gf == 3:                              # Game (trh): ID nesie natívny typ pred „d“
                gid = next(val for ff, val in _fields(gv) if ff == 1).decode()
                if gid.split("d", 1)[0] not in types:
                    continue
                kept = True
            group.append(_pb(gf, gv))
        if kept:
            out.append(_pb(6, b"".join(group)))
    return b"".join(out)


def page_item(rv: str, *, skip: int, top: int, page: int = 0, pass_: int = 1, cat: str = "28",
              at: float | None = None, as_json: bool = True, games: list[int] | None = None) -> dict:
    """Položka, ako ju na bránu posiela tipos.mjs (body = JSON reťazec; `as_json=False` = slovník)."""
    body = {"CategoryID": cat, "Skip": skip, "Top": top, "page": page, "pass": pass_}
    if games is not None:
        body["GameIds"] = games
    return _item(LIST, json.dumps(body) if as_json else body, rv, at=at)


def _filtered_page(rv: str, *, start_ms: int, end_ms: int, at: float, skip: int = 0,
                   top: int = 2, full_pass: int = 1, games: list[int] | None = None) -> dict:
    item = page_item(rv, skip=skip, top=top, at=at, as_json=False, games=games)
    item["body"].update(From=f"/Date({start_ms}+0100)/", To=f"/Date({end_ms}+0100)/",
                        full_pass=str(full_pass))
    return item


# ------------------------------------------------------------------------------------------ mapovanie
RECORDED = {PREMATCH: (1, 194, 754),
            "probe_ext_3906268": (1, 74, 202),      # hokej, detail produkčnej sondy 29. 11. 2026
            "probe_ext_3966550": (1, 72, 185),      # futbal
            "probe_ext_3990278": (1, 65, 141),      # basketbal
            "probe_ext_3993929": (1, 12, 28)}       # tenis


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
    # Dvojtip 20 sa v R19 klasifikuje pri natívnych synottip labeloch 10/12/02 (Tipos 1X/X2 sa odmietnu!)
    dc_sem, dc_roles, dc_note = cls("Futbal", "20", "Dvojtip",
                                    [{"TipID": "a", "Name": "10"}, {"TipID": "b", "Name": "12"},
                                     {"TipID": "c", "Name": "02"}])
    assert dc_note is None and dc_sem == Semantics("double_chance", 3, "match", REGULATION)
    assert dc_roles == {"a": "1X", "b": "12", "c": "X2"}
    bad = [
        (cls("Futbal", "19", "Zápas", odds19[:2]), "neočakávaná sada výsledkov"),
        (cls("Futbal", "19", "Zápas (vrátane predlženia)", odds19), "názov typu trhu nesedí s pravidlom"),
        (cls("Futbal", "20", "Dvojtip", [{"TipID": "a", "Name": "1X"}, {"TipID": "b", "Name": "12"},
                                         {"TipID": "c", "Name": "X2"}]), "neočakávaná sada výsledkov"),
        (cls("Futbal", "55", "Multigóly", [{"TipID": "a", "Name": "1-2"}, {"TipID": "b", "Name": "1-3"}]),
         mapping.KNOWN_UNMAPPED["55"]),
        (cls("Futbal", "455", "Čokoľvek", odds19), mapping.UNVERIFIED),
    ]
    for (sem, roles, note), why in bad:
        assert sem is None and roles == {} and note == why, (note, why)
    safe = next((m for m in prematch_fixture().markets if m.type_id == "2629"), None)
    if safe is not None:
        assert safe.semantics is None and safe.note == mapping.KNOWN_UNMAPPED["2629"]


def test_classify_supported_sports():
    """Športy a typy trhov, ktoré zberač pre Synottip žiada (tipos.mjs `SITE_SPORTS`/`GAME_IDS`), majú pravidlo
    všade, kde ho `mapping.RULES` doloží: hádzaná 19/25, basketbal 13 (víťaz s predĺžením), stolný tenis 2."""
    def cls(sport, type_id, name, odds):
        return mapping.classify(sport, type_id, name, odds)

    def odds(*pairs):
        return [{"TipID": tip, "Name": name} for tip, name in pairs]

    sem, roles, note = cls("Hádzaná", "19", "Zápas", odds(("1", "1"), ("0", "0"), ("2", "2")))
    assert note is None and sem == Semantics("winner", 3, "match", REGULATION)
    assert sorted(roles.values()) == ["away", "draw", "home"]
    sem, roles, note = cls("Basketbal", "13", "Víťaz (vrátane predĺženia)", odds(("11", "1"), ("12", "2")))
    assert note is None and sem == Semantics("winner", 2, "match", OVERTIME)
    sem, roles, note = cls("Stolný tenis", "2", "Víťaz zápasu", odds(("21", "1"), ("22", "2")))
    assert note is None and sem == Semantics("winner", 2, "match", "na") and sorted(roles.values()) == ["away", "home"]
    sem, roles, note = cls("Hádzaná", "25", "Celkový počet gólov",
                           odds(("31", "Nad (27.5)"), ("32", "Pod (27.5)")))
    assert note is None and sem is not None and (sem.family, sem.unit, sem.line) == ("totals", "goals", 27.5)
    # typ, ktorý pre šport doložený nie je, sa zbiera bez významu (nie je dôkaz vyhodnotenia)
    sem, roles, note = cls("Basketbal", "24", "Handicap", odds(("41", "Tím 1 (-4.5)"), ("42", "Tím 2 (+4.5)")))
    assert sem is None and roles == {} and note == mapping.UNVERIFIED


def _engine(fx: Fixture) -> dict[str, list[tuple[str, str, Semantics, dict[str, float]]]]:
    """typ -> [(názov, kľúč scannera, význam, {rola: kurz})] pre trhy s významom (engine-visible výstup)."""
    out: dict[str, list] = {}
    for m in fx.markets:
        if m.semantics is None:
            continue
        key, why = engine_market(fx.sport, m.semantics)
        assert why is None, (m.type_id, m.name, why)
        out.setdefault(m.type_id, []).append(
            (m.name, key, m.semantics, {s.role: s.price for s in m.selections if s.role}))
    return out


def _probs(prices: dict[str, float]) -> dict[str, float]:
    inv = {role: 1 / price for role, price in prices.items()}
    total = sum(inv.values())
    return {role: v / total for role, v in inv.items()}


def test_eu_handicap_line_and_price_coherence():
    """Trojcestný handicap 22/169/487: čiara domácich = a − b z názvu typu, remíza = nerozhodný stav po čiare.
    Dôkaz z cien (nie z názvu): implied EH „domáci + remíza/2“ sa zhoduje s dvojcestným handicapom tej istej
    čiary na ≤ 5 p. b., opačné znamienko nesedí o viac než 20 p. b. – prehodená čiara by bola falošná arbitráž."""
    fx = prematch_fixture()
    eng = _engine(fx)
    lines = {(t, name): sem.line for t in ("22", "169", "487") for name, _k, sem, _p in eng.get(t, [])}
    assert lines == {
        ("22", "Handicap 0:1"): -1.0, ("22", "Handicap 0:2"): -2.0, ("22", "Handicap 0:3"): -3.0,
        ("22", "Handicap 1:0"): 1.0, ("22", "Handicap 2:0"): 2.0,
        ("169", "1. polčas - Handicap 0:1"): -1.0, ("169", "1. polčas - Handicap 0:2"): -2.0,
        ("169", "1. polčas - Handicap 0:3"): -3.0, ("169", "1. polčas - Handicap 1:0"): 1.0,
        ("487", "2. polčas - Handicap 0:1"): -1.0, ("487", "2. polčas - Handicap 0:2"): -2.0,
        ("487", "2. polčas - Handicap 1:0"): 1.0,
    }, lines
    keys = {key for t in ("22", "169", "487") for _n, key, _s, _p in eng[t]}
    assert keys == {"eh_-1.0", "eh_-2.0", "eh_-3.0", "eh_+1.0", "eh_+2.0",
                    "1h_eh_-1.0", "1h_eh_-2.0", "1h_eh_-3.0", "1h_eh_+1.0",
                    "2h_eh_-1.0", "2h_eh_-2.0", "2h_eh_+1.0"}, keys
    prices = next(p for name, _k, _s, p in eng["22"] if name == "Handicap 0:1")
    assert prices == {"home": 2.17, "draw": 4.32, "away": 2.45}       # ponuka, nie dopočítané
    two = {(t, sem.line): p for t in ("24", "68", "85") for _n, _k, sem, p in eng.get(t, [])}
    checked = crossed = 0
    for t, ref in (("22", "24"), ("169", "68"), ("487", "85")):
        for name, _key, sem, prices in eng[t]:
            eh = _probs(prices)
            same = two.get((ref, sem.line))
            if same:
                ah = _probs(same)
                assert abs(eh["home"] + eh["draw"] / 2 - ah["home"]) <= 0.05, (t, name, ah, eh)
                checked += 1
            flipped = two.get((ref, -sem.line))
            if flipped and sem.line > 0:      # kladná čiara domácich: opačné znamienko je ďaleko
                ah = _probs(flipped)
                assert abs(eh["home"] + eh["draw"] / 2 - ah["home"]) > 0.2, (t, name, ah, eh)
                crossed += 1
    assert (checked, crossed) == (4, 4), (checked, crossed)
    eh3 = [{"TipID": "a", "Name": "Tím 1"}, {"TipID": "b", "Name": "Remíza"}, {"TipID": "c", "Name": "Tím 2"}]
    assert mapping.classify("Futbal", "22", "Handicap 0:1", eh3[:2]) == (None, {}, "neočakávaná sada výsledkov")
    assert mapping.classify("Futbal", "22", "Handicap", eh3) == (None, {}, "názov typu trhu nesedí s pravidlom")
    assert mapping.classify("Futbal", "22", "Handicap 0:1",
                            [{"TipID": "a", "Name": "Tím 1"}, {"TipID": "b", "Name": "Tím 2"}]) == \
        (None, {}, "neočakávaná sada výsledkov")
    assert mapping.classify("Futbal", "22", "Handicap 1.5:0", eh3) == (None, {}, "názov typu trhu nesedí s pravidlom")
    hk_eh = mapping.classify("Hokej", "22", "Handicap 0:1", eh3)
    assert hk_eh[2] is None and engine_market("icehockey", hk_eh[0]) == ("rt_eh_-1.0", None)
    assert mapping.classify("Basketbal", "22", "Handicap 0:1", eh3) == (None, {}, mapping.UNVERIFIED)


def test_half_period_markets_never_get_the_match_key():
    """Polčasové trhy (81/89/68/85/70/71/90/91) berú obdobie z natívneho typu a presného názvu typu;
    zápasový typ toho istého trhu dostane iný kľúč, takže 2. polčas sa nikdy neporovná so zápasom."""
    fx = prematch_fixture()
    eng = _engine(fx)

    def keys(type_id: str) -> set[str]:
        return {key for _n, key, _s, _p in eng.get(type_id, [])}

    assert keys("89") == {f"2h_totals_{x}" for x in
                          ("1.0", "1.25", "1.5", "1.75", "2.0", "2.25", "2.5", "2.75", "3.0")}
    assert "totals_2.5" in keys("25") and not keys("25") & keys("89")
    assert keys("81") == {"2h_h2h"} and keys("19") == {"h2h"} and keys("64") == {"1h_h2h"}
    assert keys("68") == {f"1h_ah_{x}" for x in ("-1.5", "-1.0", "-0.5", "0.0", "+0.5")}
    assert keys("85") == {f"2h_ah_{x}" for x in ("-1.5", "-1.0", "-0.5", "0.0", "+0.5")}
    assert not keys("24") & (keys("68") | keys("85"))
    assert keys("70") == {f"home_1h_totals_{x}" for x in ("0.5", "1.5", "2.5")}
    assert keys("71") == {"away_1h_totals_0.5", "away_1h_totals_1.5"}     # 2.5 bez „Pod“ = trh bez strany
    assert keys("90") == {f"home_2h_totals_{x}" for x in ("0.5", "1.5", "2.5")}
    assert keys("91") == {f"away_2h_totals_{x}" for x in ("0.5", "1.5", "2.5")}
    ou = [{"TipID": "a", "Name": "Pod (2.5)", "Rate": 1.5}, {"TipID": "b", "Name": "Nad (2.5)", "Rate": 2.5}]
    half = mapping.classify("Futbal", "89", "2. polčas - Počet gólov", ou)
    match = mapping.classify("Futbal", "25", "Celkový počet gólov", ou)
    assert engine_market("soccer", half[0]) == ("2h_totals_2.5", None)
    assert engine_market("soccer", match[0]) == ("totals_2.5", None)
    for type_id, name in (("89", "1. polčas - Počet gólov"), ("25", "2. polčas - Počet gólov"),
                          ("68", "2. polčas - Handicap"), ("85", "1. polčas - Handicap")):
        assert mapping.classify("Futbal", type_id, name, ou) == (None, {}, "názov typu trhu nesedí s pravidlom")
    assert mapping.classify("Futbal", "71", "1. polčas - Tím2 počet gólov",
                            [{"TipID": "a", "Name": "Nad (2.5)"}]) == (None, {}, "chýba strana alebo rôzne čiary")
    assert mapping.classify("Futbal", "89", "2. polčas - Počet gólov",
                            [{"TipID": "a", "Name": "Pod (2.5), nad (2.5)"}]) == (None, {}, "neočakávané výsledky")

    def over(type_id: str) -> float:
        return next(p["over"] for _n, _k, _s, p in eng[type_id] if "over" in p)

    # označenie Tím1/Tím2 sa medzi obdobiami nemení (dôkaz E_TEAM_HALF): poradie kurzov „Nad“ je rovnaké
    assert over("27") < over("28") and over("70") < over("71") and over("90") < over("91")


def test_combo_markets_decompose_into_proven_parts():
    """Kombinácie 44/484/485: kľúč = súčin už doložených častí, ponúkaná sada výsledkov = presne
    dosiahnuteľné kombinácie a marginály implied pravdepodobností sedia so samostatnými trhmi (≤ 3 p. b.).
    Kombinácia s dvojtipom (54) ostáva bez významu s dôvodom."""
    fx = prematch_fixture()
    eng = _engine(fx)
    def line_of(sem: Semantics) -> float:          # čiara je v časti počtu, nie na kombinácii
        return next(p.line for p in sem.parts if p.family == "totals")

    got = {(t, line_of(sem)) for t in ("44", "484", "485") for _n, _k, sem, _p in eng[t]}
    assert got == {("44", x) for x in (1.5, 2.5, 3.5, 4.5)} | {("484", x) for x in (1.5, 2.5, 3.5, 4.5)} | \
        {("485", x) for x in (0.5, 1.5, 2.5)}, got
    for t in ("44", "484", "485"):
        for _n, key, sem, prices in eng[t]:
            assert key.startswith("x:") and set(prices) <= set(sem.roles()), (t, key)
            assert set(prices) == set(combo_outcomes(key)), (t, key)     # ponuka = dosiahnuteľné kombinácie
    assert next(p for n, _k, _s, p in eng["44"] if n.endswith("počet gólov")
                and _k == "x:h2h&totals_2.5") == {
        "home+under": 6.65, "home+over": 1.69, "draw+under": 7.89, "draw+over": 8.14,
        "away+under": 16.78, "away+over": 5.55}

    def solo(type_id: str, line: float | None = None) -> dict[str, float]:
        return _probs(next(p for _n, _k, sem, p in eng[type_id] if line is None or sem.line == line))

    for t, first in (("44", solo("19")), ("484", solo("64")), ("485", solo("64"))):
        for _n, key, sem, prices in eng[t]:
            head, tail = {}, {}
            for role, prob in _probs(prices).items():
                parts = role.split("+")
                head[parts[0]] = head.get(parts[0], 0.0) + prob
                tail[parts[-1]] = tail.get(parts[-1], 0.0) + prob
            assert max(abs(head[k] - first[k]) for k in first) <= 0.03, (key, head)
            ref = solo("69" if t == "485" else "25", line_of(sem))
            assert max(abs(tail[k] - ref[k]) for k in ref) <= 0.03, (key, tail)
    mixed = [{"TipID": "a", "Name": "Tím 1 / pod (2.5)"}, {"TipID": "b", "Name": "Tím 1 / nad (3.5)"}]
    assert mapping.classify("Futbal", "44", "1x2 a celkový počet gólov", mixed) == \
        (None, {}, "rôzne čiary alebo nie polová čiara")
    whole = [{"TipID": "a", "Name": "Tím 1 / pod (2)"}, {"TipID": "b", "Name": "Tím 1 / nad (2)"}]
    assert mapping.classify("Futbal", "44", "1x2 a celkový počet gólov", whole) == \
        (None, {}, "rôzne čiary alebo nie polová čiara")
    assert mapping.classify("Futbal", "44", "1x2 a celkový počet gólov",
                            [{"TipID": "a", "Name": "Tím 1"}]) == (None, {}, "neočakávané výsledky")
    assert mapping.classify("Futbal", "44", "1x2 a celkový počet gólov",
                            [{"TipID": "a", "Name": "X / pod (2.5)"}]) == (None, {}, "neočakávané výsledky")
    assert mapping.classify("Futbal", "44", "1x2 a počet gólov",
                            mixed) == (None, {}, "názov typu trhu nesedí s pravidlom")
    assert mapping.classify("Futbal", "54", "Dvojtip a počet gólov",
                            [{"TipID": "a", "Name": "10 / pod (1.5)"}]) == (None, {}, mapping.KNOWN_UNMAPPED["54"])


def test_new_families_pair_only_with_the_same_meaning():
    """E2E: rovnaká cena v inom význame arbitráž nevyrobí – opačná čiara EH ani iné zloženie kombinácie
    sa nepárujú; rovnaký kľúč áno."""
    now = time.time()
    base = replace(prematch_fixture(), confirmed_at=now, max_age=CAPTURE_MAX_AGE, start=now + 3600)
    store = OddsStore(clock=lambda: now)
    store.apply(BatchBuilder(INFO.bookmaker, SOURCE, lambda: now)
                .build([Item.of(base)], Health(True, "ok", (), 30)))
    events, _ = bridge.export(store, INFO.bookmaker, False, now)
    assert [sb.market for sb in testkit.surebets(events, [])] == []       # jediný zdroj: žiadna arbitráž
    good = testkit.rival(events[0], "Rival", {"eh_-1.0": {"home": 3.0, "draw": 5.0, "away": 3.0}}, updated=now)
    assert [sb.market for sb in testkit.surebets(events, [good])] == ["eh_-1.0"]
    # tie isté čísla na opačnej čiare: iný význam, takže žiadna arbitráž (a bola by 40 % „falošná“)
    flipped = testkit.rival(events[0], "Rival", {"eh_+1.0": {"home": 1.1, "draw": 6.0, "away": 9.0}}, updated=now)
    assert [sb.market for sb in testkit.surebets(events, [flipped])] == []
    # kombinácia, ktorú Synottip neponúka (zápasové 1X2 a góly 1. polčasu) sa s ničím nepáruje
    roles = ("home+over", "home+under", "draw+over", "draw+under", "away+over", "away+under")
    naive = testkit.rival(events[0], "Rival", {"x:h2h&1h_totals_2.5": {r: 3.0 for r in roles}}, updated=now)
    assert [sb.market for sb in testkit.surebets(events, [naive])] == []
    real = testkit.rival(events[0], "Rival", {"x:h2h&totals_2.5": {r: 3.0 for r in roles}}, updated=now)
    assert [sb.market for sb in testkit.surebets(events, [real])] == ["x:h2h&totals_2.5"]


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
    assert plan["wanted"] == ["3925289"] and plan["hot"] == ["3925289"]
    assert plan["freshness_mode"] == "legacy" and plan["candidate_ttl_sec"] == 360.0  # wave2b dôkazy v pláne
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
    assert src.plan(now[0], [])["wanted"] == ["3925289"]
    assert src.plan(start + 3600.0, [])["wanted"] == []      # začatý zápas sa neplánuje
    now[0] = start + 10 * 3600.0                    # capture 10 h po štarte posunie horizont prunovania
    assert src.accept(_item(url, {"EventID": 3925289}, rv, at=now[0])) is None
    delta, = src.collect()
    assert delta.kind == "delta" and delta.removed == ("3925289",) and not delta.fixtures
    assert src.plan(now[0], [])["wanted"] == [] and src.plan(now[0], [])["hot"] == []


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
    assert "full_pass" not in src.plan(t)
    assert src.accept(page_item(list_page([103], 3), skip=2, top=2, page=1, pass_=7, at=t + 1)) is None
    assert src.status()["passes"]["28"] == {"pass": "7", "pages": 2, "complete": True}
    assert src.plan(t)["full_pass"] == {"28": "7"}
    batch, = src.collect()
    assert sorted(f.id for f in batch.fixtures) == ["101", "102", "103"]
    assert batch.coverage.complete is True and batch.coverage.declared == {"fixtures": 3}
    assert batch.coverage.pending == {} and not any("neodstraňuje" in g for g in batch.coverage.gaps)
    # nová dávka bez 102 a 103: tie sa odstránia (builder z nich spraví `removed`), 101 ostane
    assert src.accept(page_item(list_page([101], 1), skip=0, top=2, page=0, pass_=8, at=t + 10)) is None
    delta, = src.collect()
    assert delta.kind == "delta" and sorted(delta.removed) == ["102", "103"]
    assert not delta.fixtures and delta.confirmed == (("101", t + 10),)  # re-observácia: len posun časov (market_confirmed)
    assert src.status()["fixtures"] == 1 and "101" in src._fixtures
    # ukončenie podľa deklarovaného počtu (Skip dosiahol UnpaginatedEventCount) – nie je to krátka stránka
    assert src.accept(page_item(list_page([101, 102], 2), skip=0, top=2, page=0, pass_=9, at=t + 20)) is None
    batch, = src.collect()
    assert batch.coverage.complete is True and sorted(batch.removed) == [] and src.status()["fixtures"] == 2


def test_filtered_pages_refresh_present_only_and_full_pass_still_removes():
    t = _load(PREMATCH)["t"]
    start = int(t * 1000)
    end = start + 72 * 3600 * 1000
    near, far, crossing = (_event_at(101, start), _event_at(102, end), _event_at(103, end + 1000))
    src = CaptureSource(clock=lambda: t + 60)
    full = list_page([], 3, bodies=[near, far, crossing], games=[19, 2629])
    assert src.accept(page_item(full, skip=0, top=4, at=t)) is None
    snap, = src.collect()
    full_pass = src.status()["passes"]

    # Obe stránky sú nutné. Nový zápas vojde do okna; vzdialené sa nevymažú ani nezdedia čerstvosť.
    for skip, page in enumerate(([near], [_event_at(104, start + 1)])):
        rv = list_page([], 2, bodies=page)
        assert src.accept(_filtered_page(rv, start_ms=start, end_ms=end, at=t + 10 + skip,
                                         skip=skip, top=1)) is None
        if not skip:
            assert src.status()["fixtures"] == 3 and src._fixtures["101"].confirmed_at == t
    delta, = src.collect()
    assert not delta.removed
    assert {fx.id: fx.start for fx in delta.fixtures if fx.id != "101"} == {"104": (start + 1) / 1000}
    assert delta.coverage.declared == snap.coverage.declared == {"fixtures": 3}
    assert src.status()["passes"] == full_pass
    assert {src._fixtures[fid].confirmed_at for fid in ("102", "103")} == {t}

    full = list_page([], 2, bodies=[_event_at(103, end - 1), _event_at(104, start + 1)])
    assert src.accept(page_item(full, skip=0, top=3, at=t + 20, pass_=10)) is None
    removed, = src.collect()
    assert set(removed.removed) == {"101", "102"}
    # Oneskorená filtrovaná stránka po plnom kole nesmie vzkriesiť už odstránený zápas.
    stale = list_page([], 1, bodies=[near])
    assert src.accept(_filtered_page(stale, start_ms=start, end_ms=end, at=t + 15)) is None
    assert src.status()["fixtures"] == 2


def test_filtered_pages_all_categories_independent_and_full_pass_per_category():
    t = _load(PREMATCH)["t"]
    start = int(t * 1000)
    end = start + 72 * 3600 * 1000
    src = CaptureSource(clock=lambda: t + 60)
    # plné kolá pre 28 aj 31: plan nesie full_pass pre každú zvlášť
    assert src.accept(page_item(list_page([], 1, bodies=[_event_at(101, start)], sport_id=b"28"),
                                skip=0, top=4, pass_=1, cat="28", at=t)) is None
    assert src.accept(page_item(list_page([], 1, bodies=[_event_at(201, start)], sport_id=b"31"),
                                skip=0, top=4, pass_=1, cat="31", at=t)) is None
    assert src.plan(t)["full_pass"] == {"28": "1", "31": "1"}
    snapshot, = src.collect()
    assert {fx.id for fx in snapshot.fixtures} == {"101", "201"}
    # filtrovaná stránka 31 obnoví len 31; 28 ostáva nedotknutý, žiadne removed
    rv = _filtered_page(list_page([], 1, bodies=[_event_at(201, end - 1)], sport_id=b"31"),
                        start_ms=start, end_ms=end, at=t + 10)
    rv["body"]["CategoryID"] = "31"
    assert src.accept(rv) is None
    delta, = src.collect()
    assert not delta.removed
    assert {fx.id for fx in delta.fixtures} == {"201"}
    assert {src._fixtures[fid].confirmed_at for fid in ("101",)} == {t}
    # filtrovaná stránka pre kategóriu bez plného kola nesmie nič odstrániť a neplatí preto potvrdenie
    fresh = CaptureSource(clock=lambda: t)
    rv2 = _filtered_page(list_page([], 1, bodies=[_event_at(301, start + 1)], sport_id=b"31"),
                         start_ms=start, end_ms=end, at=t)
    rv2["body"]["CategoryID"] = "31"
    assert fresh.accept(rv2) == "parse_error"
    assert "full_pass" not in fresh.plan(t)


def test_filtered_page_with_unverified_date_is_atomic():
    t = _load(PREMATCH)["t"]
    start = int(t * 1000)
    end = start + 72 * 3600 * 1000
    src = CaptureSource(clock=lambda: t)
    for date in (start - 1, end):
        rv = list_page([], 2, bodies=[_event_at(101, start), _event_at(102, date)])
        assert src.accept(_filtered_page(rv, start_ms=start, end_ms=end, at=t)) == "parse_error"
    rv = list_page([], 1, bodies=[_event_at(101, start)])
    item = _filtered_page(rv, start_ms=start, end_ms=end, at=t)
    del item["body"]["To"]
    assert src.accept(item) == "parse_error"
    for rejected in (
        _filtered_page(list_page([], 1, bodies=[_event_at(101, start)], sport_id=b"31"),
                       start_ms=start, end_ms=end, at=t),
        _filtered_page(list_page([], 1, bodies=[_event_at(0, start)]),
                       start_ms=start, end_ms=end, at=t),
        _filtered_page(list_page([], 1, bodies=[b"".join(_pb(f, v) for f, v in
                       _fields(_event_at(101, start)) if f != 1)]), start_ms=start, end_ms=end, at=t),
        _filtered_page(list_page([], 2, bodies=[_event_at(101, start)] * 2),
                       start_ms=start, end_ms=end, at=t),
    ):
        assert src.accept(rejected) == "parse_error"
    item = _filtered_page(rv, start_ms=start, end_ms=end, at=t)
    item["body"]["CategoryID"] = "31"
    assert src.accept(item) == "parse_error"
    assert src.status()["fixtures"] == 0 and not src.status()["passes"]


def test_filtered_pass_rejects_missing_expected_ids_and_incomplete_markets():
    t = _load(PREMATCH)["t"]
    start = int(t * 1000)
    end = start + 72 * 3600 * 1000
    initial = _event_at(101, start + 7200000)
    src = CaptureSource(clock=lambda: t + 60)
    assert src.accept(page_item(list_page([], 1, bodies=[initial]), skip=0, top=4, at=t)) is None
    original, = src.collect()[0].fixtures
    reduced = event_types({m.type_id for m in original.markets} - {"2629"})
    assert len({m.type_id for m in original.markets}) > 1
    for offset, fid, body in ((10, 104, _event_bytes()), (20, 101, reduced)):
        page = list_page([], 1, bodies=[_event_at(fid, start + 7200000, body)])
        assert src.accept(_filtered_page(page, start_ms=start + offset, end_ms=end + offset,
                                        full_pass=offset // 10, at=t + offset)) == "parse_error"
        delta, = src.collect()
        assert not delta.removed and not delta.fixtures and not delta.confirmed
        assert src._fixtures["101"] == original
        retry_pass = offset // 10 + 1
        assert src.accept(page_item(list_page([], 1, bodies=[initial]), skip=0, top=4,
                                    pass_=retry_pass, at=t + offset + 1)) is None
        src.collect()
        original = src._fixtures["101"]
    # Zmena deklarovaného, úplného trhu smie odstrániť tento trh; neprítomný zápas nie je autoritatívny.
    kept = {m.id for m in original.markets if m.type_id == "2629"}
    page = list_page([], 1, bodies=[_event_at(101, start + 7200000, _declare(reduced, len(original.markets) - len(kept)))])
    assert src.accept(_filtered_page(page, start_ms=start + 30, end_ms=end + 30,
                                    full_pass=3, at=t + 30)) is None
    delta, = src.collect()
    fx, = delta.fixtures
    assert not delta.removed and {m.id for m in fx.markets} == {m.id for m in original.markets} - kept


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



def test_cdp_source_page_without_declared_count_never_removes():
    """Stránka bez `UnpaginatedEventCount` nie je dôkaz úplnosti: dávka sa neuzavrie a zápasy, ktoré v nej
    nie sú, sa neodstraňujú. Explicitná nula je naopak úplná prázdna snímka – odstrániť sa smie."""
    t = _load(PREMATCH)["t"]
    src = CaptureSource(clock=lambda: t)
    assert src.accept(page_item(list_page([101, 102, 103], 3), skip=0, top=4, page=0, pass_=1, at=t)) is None
    batch, = src.collect()
    assert batch.coverage.complete is True and sorted(src._fixtures) == ["101", "102", "103"]
    # bez poľa 3 a bez 102/103: nič sa neodstraňuje (chýbajúce zápasy nie sú dôkaz stiahnutia)
    assert src.accept(page_item(list_page([101], None), skip=0, top=4, page=0, pass_=2, at=t + 10)) is None
    delta, = src.collect()
    assert sorted(src._fixtures) == ["101", "102", "103"] and sorted(delta.removed) == []
    assert delta.coverage.complete is False
    assert any("nemá deklarovaný počet zápasov" in g for g in delta.coverage.gaps), delta.coverage.gaps
    # explicitná nula = stávkovka deklaruje prázdny zoznam: úplná snímka, odstráni všetko
    assert src.accept(page_item(list_page([], 0), skip=0, top=4, page=0, pass_=3, at=t + 20)) is None
    delta, = src.collect()
    assert sorted(delta.removed) == ["101", "102", "103"] and src.status()["fixtures"] == 0


def test_cdp_source_mixed_pass_needs_count_on_closing_page():
    """Zmiešaná dávka: prvá stránka s deklarovaným počtom, uzatváracia (kratšia) stránka **bez** neho.
    Úplnosť potvrdzuje len počet na stránke, ktorá dávku ukončuje – inak by sa zápasy mazali na základe
    starého počtu a bez potvrdenia poslednej stránky."""
    t = _load(PREMATCH)["t"]
    src = CaptureSource(clock=lambda: t)
    assert src.accept(page_item(list_page([101, 102, 103, 104], 4), skip=0, top=8, page=0, pass_=1, at=t)) is None
    assert sorted(src._fixtures) == ["101", "102", "103", "104"]
    assert src.collect()[0].coverage.complete is True
    # dávka 2: prvá stránka deklaruje 3 zápasy (2 ich nesie), uzatváracia stránka 1 zápas a žiadny počet
    assert src.accept(page_item(list_page([101, 102], 3), skip=0, top=2, page=0, pass_=2, at=t + 10)) is None
    assert src.accept(page_item(list_page([103], None), skip=2, top=2, page=1, pass_=2, at=t + 11)) is None
    delta, = src.collect()
    assert sorted(src._fixtures) == ["101", "102", "103", "104"] and sorted(delta.removed) == []
    assert delta.coverage.complete is False
    assert any("uzatváracia stránka" in g or "nemá deklarovaný počet" in g for g in delta.coverage.gaps), delta.coverage.gaps


def test_cdp_source_scoped_games_and_available():
    """`GameIds` v tele dávky = typy trhov, o ktoré zberač žiadal (scoped). Brána ich porovná s `AvailableGames`
    a typ, ktorý šport ponúka a zberač ho nežiada, pomenuje v medzere. Id mimo 1..MAX_GAME_ID
    (syntetické „Zápasy“ 18446744073709551517) sa zamietne – server by ho odmietol (HTTP 400) a zberač by
    zbytočne stál 30 min."""
    t = _load(PREMATCH)["t"]
    src = CaptureSource(clock=lambda: t)
    rv = list_page([101], 1, games=[19, 25, 2629])
    assert src.accept(page_item(rv, skip=0, top=4, page=0, pass_=1, at=t, games=[19, 25])) is None
    assert sorted(src._fixtures) == ["101"]
    delta, = src.collect()
    assert delta.coverage.complete is True
    gaps = [g for g in delta.coverage.gaps if "AvailableGames" in g]
    assert gaps and "2629" in gaps[0], delta.coverage.gaps
    status = src.status()
    assert status["requested_games"] == {"28": [19, 25]} and status["available_games"] == {"28": [19, 25, 2629]}
    # syntetické id alebo nula v GameIds = zamietnutá dávka, nič sa neingestuje
    before = src.status()["rejected"].get("bad_game_ids", 0)
    assert src.accept(page_item(list_page([102], 1, games=[19]), skip=0, top=4, page=0, pass_=2, at=t + 5,
                                games=[19, 18446744073709551517])) == "bad_game_ids"
    assert src.status()["rejected"]["bad_game_ids"] == before + 1
    assert src.accept(page_item(list_page([102], 1, games=[19]), skip=0, top=4, page=0, pass_=3, at=t + 6,
                                games=[0])) == "bad_game_ids"
    assert sorted(src._fixtures) == ["101"]
    # starší zberač GameIds neposiela: dôkaz ponuky sa zapíše, ale medzera sa nehlási (nič sa neporovnáva)
    old = CaptureSource(clock=lambda: t)
    assert old.accept(page_item(list_page([101], 1, games=[19, 2629]), skip=0, top=4, page=0, pass_=1, at=t)) is None
    assert not [g for g in old.collect()[0].coverage.gaps if "AvailableGames" in g]


def test_cdp_source_list_never_drops_detail_markets():
    """Záznam Ext (DetailCount=194) + neskorší užší zoznam (GameIds [19]) nesmie zahodiť trhy mimo filtra
    ani im vynoviť čas: trh mimo zoznamu ostane s pôvodným časom a kurzom, prekrytý trh sa obnoví zvlášť."""
    rec = _load(PREMATCH)
    t = rec["t"]
    src = CaptureSource(clock=lambda: t)
    ext = "/WebServices/Api/SportsBettingService.svc/GetWebStandardEventExt"
    assert src.accept(_item(ext, {"EventID": 3925289}, rec["response"]["ReturnValue"], at=t)) is None
    full = src._fixtures["3925289"]
    assert full.complete and len(full.markets) == 194
    outside = next(m for m in full.markets if m.type_id == "2629")      # typ, ktorý zoznam s GameIds nežiada
    overlap = next(m for m in full.markets if m.type_id == "19")
    assert (outside.observed_at, overlap.observed_at) == (t, t) and outside.confirmed_at == t  # wave2b: materiálny čas z detailu
    rv = list_page([], 1, games=[19], bodies=[event_types({"19"})])
    assert src.accept(page_item(rv, skip=0, top=4, page=0, pass_=2, at=t + 30, games=[19])) is None
    fx = src._fixtures["3925289"]
    assert len(fx.markets) == 194 and fx.complete and fx.confirmed_at == t + 30
    kept = next(m for m in fx.markets if m.id == outside.id)
    assert (kept.observed_at, kept.confirmed_at) == (t, t) and any(s.price and s.price > 1 for s in kept.selections)
    refreshed = next(m for m in fx.markets if m.id == overlap.id)
    assert (refreshed.observed_at, refreshed.confirmed_at) == (t + 30, t + 30)  # wave2b: per-market čas materiálny vždy
    gaps = src.collect()[0].coverage.gaps
    assert any("nepotvrdil zoznam" in g for g in gaps), gaps
    # rovnaký užší zoznam znova: obsah sa nezmenil -> fixture sa neposiela znova, len sa potvrdí
    assert src.accept(page_item(rv, skip=0, top=4, page=0, pass_=2, at=t + 60, games=[19])) is None
    delta, = src.collect()
    # per-market čas ide čitateľom cez `market_confirmed` (bridge expiruje per-market), telo zápasu nie
    assert not delta.fixtures and delta.confirmed == (("3925289", t + 60),)
    moved = {m: at for _, m, at in delta.market_confirmed}
    assert moved.get(overlap.id) == t + 60
    assert outside.id not in moved                    # mimo filtra sa neobnovilo
    # Úplný, cenovo nezmenený detail po dvoch zoznamoch musí potvrdiť aj dlho držaný trh.
    assert src.accept(_item(ext, {"EventID": 3925289}, rec["response"]["ReturnValue"], at=t + 90)) is None
    delta, = src.collect()
    restored, = delta.fixtures
    assert restored.confirmed_at == t + 90
    assert next(m for m in restored.markets if m.id == outside.id).confirmed_at == t + 90


def test_cdp_source_exact_closing_count_and_stale_pass():
    """Dávka je úplná len pri PRESNOM počte deklarovaných zápasov (viac videných = nie) a staršia
    znova doručená dávka nesmie odstrániť novšie pozorovanie."""
    t = _load(PREMATCH)["t"]
    src = CaptureSource(clock=lambda: t)
    assert src.accept(page_item(list_page([101, 102, 103], 2), skip=0, top=8, page=0, pass_=1, at=t)) is None
    assert src.collect()[0].coverage.complete is False and sorted(src._fixtures) == ["101", "102", "103"]
    assert src.accept(page_item(list_page([101], 1), skip=0, top=4, page=0, pass_=2, at=t + 20)) is None
    assert sorted(src._fixtures) == ["101"], "novšia úplná dávka odstránila 102 a 103, 101 v nej bola"

    assert src.accept(page_item(list_page([102], 1), skip=0, top=4, page=0, pass_=1, at=t + 10)) is None
    assert "101" in src._fixtures, "staršia dávka nesmie odstrániť novšie pozorovanie"
    assert src.accept(page_item(list_page([102], 1), skip=0, top=4, page=0, pass_=3, at=t + 30)) is None
    assert sorted(src._fixtures) == ["102"], "novšia úplná dávka odstráni to, čo v nej nie je"

    mismatch = CaptureSource(clock=lambda: t)
    assert mismatch.accept(page_item(list_page([101], 1), skip=0, top=4, page=0, pass_=1, at=t)) is None
    mismatch.collect()
    assert mismatch.accept(page_item(list_page([102, 103], 3), skip=0, top=2, page=0, pass_=2, at=t + 10)) is None
    assert mismatch.accept(page_item(list_page([104], 2), skip=2, top=2, page=1, pass_=2, at=t + 11)) is None
    delta, = mismatch.collect()
    assert not delta.removed and delta.coverage.complete is False, delta.coverage


def test_cdp_source_detail_priority_from_available_games():
    """AvailableGames hlási typ trhu, o ktorý nežiadame -> zápasy toho športu idú na detail skôr
    (bounded PRIORITY_MAX), ale do GameIds sa neposiela nič neznáme a 6 s pruh sa nemení."""
    t = _load(PREMATCH)["t"]
    src = CaptureSource(clock=lambda: t)
    rv = list_page([101, 102], 2, games=[19, 2629])
    assert src.accept(page_item(rv, skip=0, top=4, page=0, pass_=1, at=t, games=[19])) is None
    assert src.accept(page_item(list_page([200], 1, games=[19]), skip=0, top=4, page=0, pass_=2,
                                cat="31", at=t + 10, games=[19])) is None
    assert src._extra_games == {"28": (2629,)}
    plan = src.plan(t + 20)
    assert plan["wanted"] == ["101", "102", "200"], plan      # prioritné 20 s pruh ide pred čerstvejším zápasom
    assert plan["hot"] == ["200", "101", "102"], plan         # 6 s pruh ostáva podľa čerstvosti
    status = src.status()
    assert status["requested_games"] == {"28": [19], "31": [19]} and status["available_games"]["28"] == [19, 2629]
    assert status["detail_priority"] == {"28": [2629]}
    # strop priority: z 25 ponúkaných zápasov ide dopredu najviac PRIORITY_MAX
    many = CaptureSource(clock=lambda: t)
    ids = list(range(300, 325))
    assert many.accept(page_item(list_page(ids, len(ids), games=[19, 2629]), skip=0, top=32, page=0, pass_=1,
                                 at=t, games=[19])) is None
    assert many.accept(page_item(list_page([400], 1, games=[19]), skip=0, top=4, page=0, pass_=2,
                                 cat="31", at=t + 10, games=[19])) is None
    wanted = many.plan(t + 20)["wanted"]
    assert wanted[:cdp_source.PRIORITY_MAX] == [str(i) for i in ids[:cdp_source.PRIORITY_MAX]]
    assert len(wanted) == len(ids) + 1 and wanted[cdp_source.PRIORITY_MAX] == "400"


def _declare(event: bytes, count: int) -> bytes:
    """Zápas s iným `DetailCount` (pole 10), ostatné polia bajt po bajte."""
    return b"".join(_pb(10, count) if f == 10 else _pb(f, v) for f, v in _fields(event))


def test_cdp_source_full_list_proves_complete_and_replaces_markets():
    """Zoznam so všetkými ponúkanými typmi (GameIds = GAME_IDS ∪ AvailableGames) nesie pri každom zápase presne
    `DetailCount` trhov (naživo 29. 11. 2026: 923/923) -> zápas je úplný bez detailu a množina trhov je
    autoritatívna: trh, ktorý stávkovka stiahla, zmizne. Užší zoznam úplnosť nedokazuje a trhy drží."""
    t = _load(PREMATCH)["t"]
    src = CaptureSource(clock=lambda: t)
    narrow = list_page([], 1, bodies=[event_types({"19"})])
    assert src.accept(page_item(narrow, skip=0, top=4, page=0, pass_=1, at=t, games=[19])) is None
    fx = src._fixtures["3925289"]
    assert not fx.complete and fx.declared_markets == 194 and len(fx.markets) < 194
    assert src.accept(page_item(list_page([], 1, bodies=[_event_bytes()]), skip=0, top=4, page=0, pass_=2,
                                at=t + 30, games=[19, 2629])) is None
    fx = src._fixtures["3925289"]
    assert fx.complete and len(fx.markets) == 194 and fx.confirmed_at == t + 30
    gone = {m.id for m in fx.markets if m.type_id == "2629"}
    assert gone
    # stávkovka stiahla Safebet 2629 a DetailCount klesol: úplný zoznam ho odstráni, nič sa nedrží
    without = event_types({m.type_id for m in fx.markets} - {"2629"})
    assert src.accept(page_item(list_page([], 1, bodies=[_declare(without, 194 - len(gone))]), skip=0, top=4,
                                page=0, pass_=3, at=t + 60, games=[19])) is None
    fx = src._fixtures["3925289"]
    assert fx.complete and len(fx.markets) == 194 - len(gone) and not gone & {m.id for m in fx.markets}
    assert not src.status()["held_markets"]
    delta, = src.collect()
    assert not any("bez dôkazu úplných trhov" in g for g in delta.coverage.gaps), delta.coverage.gaps
    # rovnaký obsah znova: posiela sa len potvrdenie (token zápasu sa nemení)
    assert src.accept(page_item(list_page([], 1, bodies=[_declare(without, 194 - len(gone))]), skip=0, top=4,
                                page=0, pass_=4, at=t + 90, games=[19])) is None
    delta, = src.collect()
    # novšia re-observácia posúva per-market časy cez `market_confirmed`, telo zápasu sa neposiela
    assert not delta.fixtures and delta.confirmed == (("3925289", t + 90),)
    assert {m for _, m, at in delta.market_confirmed if at == t + 90} == {m.id for m in fx.markets}


def test_refresh_does_not_duplicate_native_inventory():
    t = _load(PREMATCH)["t"]
    src = CaptureSource(clock=lambda: t)
    store = OddsStore(lambda: t)
    page = list_page([101, 102], 2)
    for i in range(5):
        t += 1
        assert src.accept(page_item(page, skip=0, top=3, pass_=i + 1, at=t)) is None
        batch, = src.collect()
        assert store.apply(batch).status == "applied"
        for fx in store.sources(batch.bookmaker, t)[0].fixtures:
            for m, current in zip(fx.markets, src._fixtures[fx.id].markets, strict=True):
                assert m.confirmed_at == current.confirmed_at == t
                assert m.selections is current.selections, "rovnaké kurzy ostali v adaptéri aj v store dvakrát"

    # Dataclass porovnanie ignoruje extra. Aj pri nezmenenom kurze musí adaptér zachovať nové metadáta.
    fx = src._fixtures["101"]
    m = fx.markets[0]
    changed = replace(m.selections[0], extra={"state": 9})
    updated = replace(m, selections=(changed, *m.selections[1:]), confirmed_at=t + 1)
    src._apply(replace(fx, markets=(updated,), complete=False, confirmed_at=t + 1), "")
    assert src._fixtures["101"].markets[0].selections[0].extra == {"state": 9}


def test_cdp_source_running_pass_keeps_last_complete_coverage():
    """Zber beží nepretržite (24 športov, futbal 4 strany), takže dávka nejakého športu takmer vždy beží.
    Bežiaca bezchybná dávka po úplnej predošlej nesmie hlásiť neúplné pokrytie ani čakajúce zápasy; neukončená
    (prerušená) dávka áno, kým ďalšia nedobehne úplne."""
    t = _load(PREMATCH)["t"]
    src = CaptureSource(clock=lambda: t)
    assert src.accept(page_item(list_page([101, 102], 3), skip=0, top=2, page=0, pass_=1, at=t)) is None
    cov = src.collect()[0].coverage
    assert cov.complete is False and cov.pending == {"fixtures": 1}, cov       # prvá dávka ešte nedobehla
    assert src.accept(page_item(list_page([103], 3), skip=2, top=2, page=1, pass_=1, at=t + 1)) is None
    assert src.accept(page_item(list_page([101, 102], 3), skip=0, top=2, page=0, pass_=2, at=t + 10)) is None
    cov = src.collect()[0].coverage
    assert cov.complete is True and not cov.pending, cov
    assert not any("neukončená" in g for g in cov.gaps), cov.gaps
    # dávka 2 sa neukončila (zberač začal dávku 3): pokrytie športu je nepotvrdené
    assert src.accept(page_item(list_page([101, 102], 3), skip=0, top=2, page=0, pass_=3, at=t + 20)) is None
    cov = src.collect()[0].coverage
    assert cov.complete is False and cov.pending == {"fixtures": 1}, cov
    assert any("predošlých dávok sa neukončilo" in g for g in cov.gaps), cov.gaps
    assert src.accept(page_item(list_page([103], 3), skip=2, top=2, page=1, pass_=3, at=t + 21)) is None
    assert src.collect()[0].coverage.complete is True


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



# Katalógové športy (29.–30. 11. 2026, 24 športov): scanner pozná len kľúče ingestion.semantics.SPORTS;
# iné športy (Box, MMA, Šípky …) aj simulované e-varianty ostávajú bez športu scannera, ale v kontrakte.
def test_catalogue_sports_map_only_supported_scanner_sports():
    from ...ingestion import semantics as ing_sem
    assert set(mapping.SPORTS.values()) <= set(ing_sem.SPORTS)
    # skutočné e-športy (Counter-Strike) = esports ako u Fortuny/Niké; simulovaný eBasketbal nie je basketball
    assert mapping.SPORTS.get("E-športy") == "esports"
    for native in ("eBasketbal", "Box", "MMA", "Šípky", "Americký futbal", "Futsal"):
        assert mapping.SPORTS.get(native) is None, native


def test_unmapped_sports_have_no_semantics_but_are_collected():
    """Sport bez klicu scanneru: zapisuje sa so sport_raw a sport=None, a sem-Funkcia classify
    vracia SEMANTICS None (UNVERIFIED) – fail-closed, kontrakt ich drzi."""
    # prematch_fixture so sport 'Box' musi vziest
    fx = prematch_fixture()
    from dataclasses import replace as _rp
    # vlastne: mapping.prematch pri Box musi vyrabat Fixture s validade a sport=None
    # (legacy veta o semifiktivnom OK zostava dalej)
    from surebet.ingestion.contract import Fixture as Cfx
    assert fx.sport is not None  # recorded Futbal -> soccer (bezne)
    # classify pre Box neexistuje (ziadne pravidla) -> UNVERIFIED:
    sem, roles, note = mapping.classify("Box", "2", "Víťaz zápasu",
                                        [{"TipID": "a", "Name": "1"}, {"TipID": "b", "Name": "2"}])
    assert sem is None and note == mapping.UNVERIFIED


def test_started_suspended_and_removed_events_are_unusable():
    """Rozlíš štart podľa hodín, IsLive, pozastavenie trhu a odstránenie po úplnom prechode."""
    now = int(_load(PREMATCH)["t"])
    src = CaptureSource(clock=lambda: now)
    store = OddsStore(clock=lambda: now)
    winner = _declare(event_types({"19"}), 1)

    def suspend(body, path=(6, 3, 6)):
        # Event → GameGroup → Game → Detail.State = 3. Pôvodné kladné ceny ostanú.
        if not path:
            return body + _pb(9, 3)
        return b"".join(_pb(k, suspend(v, path[1:]) if k == path[0] else v) for k, v in _fields(body))

    rows = {fid: _event_at(fid, (now + 60) * 1000, winner) for fid in (102, 103, 104, 105)}
    rows[101] = _event_at(101, (now + 1) * 1000, winner)
    page = list_page([], 5, bodies=list(rows.values()))
    assert src.accept(page_item(page, skip=0, top=5, at=now)) is None
    snapshot, = src.collect()
    assert snapshot.kind == "snapshot" and store.apply(snapshot).status == "applied"
    prices = testkit.prices(store, INFO.bookmaker, False, now)
    assert set(prices) == {"101", "102", "103", "104", "105"}
    assert all("h2h" in markets for markets in prices.values())

    now += 1
    page = list_page([], 3, bodies=[rows[102] + _pb(14, 1), suspend(rows[105])])
    assert src.accept(page_item(page, skip=0, top=2, pass_=2, at=now)) is None
    delta, = src.collect()
    assert delta.kind == "delta" and delta.removed == ("102",)
    assert [f.id for f in delta.fixtures] == ["105"]
    market, = delta.fixtures[0].markets
    assert market.status == SUSPENDED
    assert {s.role: s.price for s in market.selections} == prices["105"]["h2h"]
    assert store.apply(delta).status == "applied"
    # 101 už začal, 102 prišiel ako IsLive; 103 zatiaľ chýba len na prvej strane.
    assert set(testkit.prices(store, INFO.bookmaker, False, now)) == {"103", "104"}

    now += 1
    page = list_page([], 3, bodies=[rows[104]])
    assert src.accept(page_item(page, skip=2, top=2, page=1, pass_=2, at=now)) is None
    delta, = src.collect()
    assert delta.kind == "delta" and sorted(delta.removed) == ["101", "103"]
    assert store.apply(delta).status == "applied"
    assert testkit.prices(store, INFO.bookmaker, False, now) == {"104": prices["104"]}


def test_suspended_selection_price_none_and_state_3():
    """Suspended (3) = status suspended, Rate 0/1 -> price None; Open (0,2) = price podla Rate."""
    sm = mapping.selection({"TipID": "x", "Name": "1", "Rate": 0, "State": 3}, "home")
    assert sm.price is None and sm.status == "suspended" and sm.extra.get("rate") == 0
    sm2 = mapping.selection({"TipID": "y", "Name": "1", "Rate": 1, "State": 2}, "away")
    assert sm2.price is None
    sm3 = mapping.selection({"TipID": "z", "Name": "1", "Rate": 2}, None)
    assert sm3.price == 2 and sm3.status == "open"


def test_started_match_not_exported_as_prematch():
    """IsLive=True sa v _events vynecha (cdp_source); Prune zisti stary zacaty zapas."""
    from . import cdp_source as _cs
    assert hasattr(_cs.CaptureSource, "_events")
    assert hasattr(_cs.CaptureSource, "plan")
    # plan vynechava zacaty:
    rec = load(PREMATCH)
    src = CaptureSource(clock=lambda: 2_000_000_000.0)
    src._last_accept = 2_000_000_000.0
    # rucne: vytvor Fixture so start < now, skontroluj v plan nie je:
    from dataclasses import replace as _r
    fx = prematch_fixture()
    fx2 = _r(fx, start=100.0, confirmed_at=2_000_000_000.0, observed_at=2_000_000_000.0)
    src._fixtures[fx2.id] = fx2
    plan = src.plan(2_000_000_000.0, [])
    assert fx2.id not in plan["wanted"] and fx2.id not in plan["hot"]
    assert src.collect()[0].kind in ("snapshot", "delta")



def test_fuzz_mapping_regressions():
    from ...ingestion.contract import ContractError, bad_markets, fixture_problems

    at = 1795000000.0
    # 1. Invalid odds: Inf, NaN, 10**400, 1.0004 (rounds to 1.0) must never crash or emit invalid price
    for bad_rate in (float("inf"), float("-inf"), float("nan"), 10**400, 1.0004, 1.0, 0, -1.5, True):
        sel = mapping.selection({"TipID": "s1", "Name": "1", "Rate": bad_rate}, None)
        assert sel.price is None, (bad_rate, sel.price)

    # 2. Missing/empty fixture Id raises ContractError
    path = ({"Id": "28", "Name": "Futbal"},)
    for bad_ev in ({"Name": "A - B"}, {"Id": None, "Name": "A - B"}, {"Id": "", "Name": "A - B"}):
        try:
            mapping.prematch("Futbal", path, bad_ev, confirmed_at=at, max_age=300.0, observed_at=at)
            assert False, f"expected ContractError for {bad_ev}"
        except ContractError:
            pass

    # 3. Non-int DetailCount, non-finite/bool/huge Date, huge EH digits, negative/inf totals, dup/empty IDs
    huge_num = "9" * 4500
    huge_line = "9" * 400 + ".5"
    ev = {
        "Id": 3925289, "Name": "Slovan - Trnava",
        "Date": {"Value": float("nan")},
        "DetailCount": {"bad": 1},
        "GameGroups": [
            None,
            {"ID": 1, "Name": "Main", "Games": [
                None,
                {"ID": "22", "Name": f"Handicap {huge_num}:1", "Details": [{"ID": 1, "OddsList": [
                    {"TipID": "1", "Name": "Tím 1", "Rate": 2.0},
                    {"TipID": "2", "Name": "Remíza", "Rate": 3.0},
                    {"TipID": "3", "Name": "Tím 2", "Rate": 3.5},
                ]}]},
                {"ID": "25", "Name": "Celkový počet gólov", "Details": [
                    {"ID": 2, "OddsList": [
                        {"TipID": "1", "Name": "Pod (-2.5)", "Rate": 1.9},
                        {"TipID": "2", "Name": "Nad (-2.5)", "Rate": 1.9},
                    ]},
                    {"ID": 3, "OddsList": [
                        {"TipID": "1", "Name": f"Pod ({huge_line})", "Rate": 1.9},
                        {"TipID": "2", "Name": f"Nad ({huge_line})", "Rate": 1.9},
                    ]},
                ]},
                {"ID": "44", "Name": "1x2 a celkový počet gólov", "Details": [{"ID": 4, "OddsList": [
                    {"TipID": "1", "Name": "Tím 1 a nad (-1.5)", "Rate": 2.5},
                ]}]},
                {"ID": "19d1", "Name": "Zápas", "Details": [
                    {"ID": True, "OddsList": []},
                    {"ID": "", "OddsList": []},
                    {"ID": 5, "OddsList": [
                        {"TipID": "", "Name": "1", "Rate": 2.0},
                        {"TipID": "dup", "Name": "0", "Rate": 3.0},
                        {"TipID": "dup", "Name": "2", "Rate": 3.5},
                    ]},
                ]},
            ]},
        ],
    }
    fx = mapping.prematch("Futbal", path, ev, confirmed_at=at, max_age=300.0, observed_at=at)
    assert fixture_problems(fx) == [], fixture_problems(fx)
    assert bad_markets(fx) == {}, bad_markets(fx)
    assert fx.start is None and fx.declared_markets is None
    assert all(m.semantics is None for m in fx.markets)
    # Date.Value = True / 10**400 must not emit 0.001 or raise OverflowError
    for bad_date in ({"Value": True}, {"Value": 10**400}, {"Value": float("inf")}):
        fx_d = mapping.prematch("Futbal", path, {"Id": 1, "Name": "A - B", "Date": bad_date},
                                confirmed_at=at, max_age=300.0, observed_at=at)
        assert fx_d.start is None


def test_r19_two_tier_expansion_and_settlement_tiers():
    """R19: HP-doložené (futbal 46/78/248, hokej 27/28) + jednoznačné sondové rodiny (futbal, hokej P1-P3,
    basketbal OT/1H/Q1-Q3, tenis) dostanú kanonickú sémantiku; sporné rodiny ostávajú bez sémantiky a
    samotná klasifikácia bez schválenia dvojice nestačí na overenie vyhodnotenia."""
    from ...settlement_tiers import settlement_tiers

    def odds(*pairs):
        return [{"TipID": tip, "Name": name} for tip, name in pairs]

    # 1. Futbal HP + R19 rodiny z prematch_ext_3925289
    pre = prematch_fixture()
    eng = _engine(pre)
    for tid, want_key in (
        ("46", "x:1h_h2h&h2h"), ("78", "x:1h_h2h&1h_totals_1.5"), ("248", "x:2h_h2h&2h_totals_1.5"),
        ("20", "dc"), ("66", "1h_dc"), ("82", "2h_dc"),
        ("21", "dnb"), ("67", "1h_dnb"), ("83", "2h_dnb"),
        ("36", "btts"), ("74", "1h_btts"), ("94", "2h_btts"),
        ("42", "x:h2h&btts"), ("43", "x:totals_2.5&btts"), ("77", "x:1h_h2h&1h_btts"),
        ("247", "x:2h_h2h&2h_btts"), ("57", "x:1h_btts&2h_btts"),
        ("23", "margin"), ("29", "range"), ("32", "range"), ("72", "1h_range"), ("92", "2h_range"),
    ):
        got_keys = {k for _n, k, _s, _p in eng.get(tid, [])}
        assert want_key in got_keys, (tid, want_key, got_keys)
    for tid, key, wrong in (("30", "home_range", "LASK Linz"), ("31", "away_range", "Bodo Glimt")):
        m, = (m for m in pre.markets if m.type_id == tid)
        assert {k for _, k, _, _ in eng.get(tid, [])} == {key}
        assert {s.name: s.role for s in m.selections} == {"0": "0:0", "1": "1:1", "2": "2:2", "3+": "3:"}
        tips = odds(("a", "0"), ("b", "1"), ("c", "2"), ("d", "3+"))
        for name, selections in ((wrong + " presný počet gólov", tips), (m.name, tips[:-1]),
                                 (m.name, tips + odds(("e", "4+")))):
            assert mapping.classify("Futbal", tid, name, selections, "Bodo Glimt", "LASK Linz")[0] is None
    # 23 margin: remíza = 0:0, Tím 1 o 3+ = 3:, Tím 2 o 3+ = :-3; Tipos "X" sa odmietne
    m23_roles = {s.role for m in pre.markets if m.type_id == "23" for s in m.selections if s.role}
    assert m23_roles == {"0:0", "1:1", "2:2", "3:", "-1:-1", "-2:-2", ":-3"}
    assert mapping.classify("Futbal", "23", "Víťazný rozdiel",
                            odds(("1", "X"), ("2", "Tím 1 o 1")))[0] is None
    # 32 range odmietne prekrývajúce sa pásma
    assert mapping.classify("Futbal", "32", "Rozpätie gólov",
                            odds(("1", "1-2"), ("2", "1-3")))[0] is None
    # 43 / 248 odmietnu celú aj štvrťovú čiaru
    for bad in ("2", "2.25", "2.75"):
        assert mapping.classify("Futbal", "43", "Počet gólov v zápase a obaja dajú gól",
                                odds(("1", f"Nad ({bad}) / áno"), ("2", f"Pod ({bad}) / áno")))[0] is None
        assert mapping.classify("Futbal", "248", "2. polčas - Výsledok a počet gólov",
                                odds(("1", f"Tím 1 / nad ({bad})"), ("2", f"Tím 1 / pod ({bad})")))[0] is None

    # 2. Negatívne strážne kontroly: 2629, 101/102, 53/54, 55, 478/479, basketbal 2H/Q4 a 24
    for tid in ("2629", "53", "54", "55", "478", "479"):
        ms = [m for m in pre.markets if m.type_id == tid]
        assert ms and all(m.semantics is None and m.note == mapping.KNOWN_UNMAPPED[tid] for m in ms), tid
    for tid, name in (("101", "Handicap (vrátane predĺženia a nájazdov)"),
                      ("102", "Počet gólov (vrátane predĺženia a nájazdov)")):
        assert mapping.classify("Hokej", tid, name, odds(("1", "Pod (5.5)"), ("2", "Nad (5.5)"))) == \
            (None, {}, mapping.KNOWN_UNMAPPED[tid])
    # Basketbal Q4 cez 187/188/194/195/192/246 a 2H cez 81/83/85/89 MUSIA ostať neklasifikované!
    assert mapping.classify("Basketbal", "187", "4. štvrtina", odds(("1", "1"), ("2", "0"), ("3", "2")))[0] is None
    assert mapping.classify("Basketbal", "188", "4. štvrtina - Stávka bez remízy", odds(("1", "1"), ("2", "2")))[0] is None
    assert mapping.classify("Basketbal", "194", "4. štvrtina - A počet bodov",
                            odds(("1", "Pod (18.5)"), ("2", "Nad (18.5)")), home="A", away="B")[0] is None
    assert mapping.classify("Basketbal", "195", "4. štvrtina - B počet bodov",
                            odds(("1", "Pod (18.5)"), ("2", "Nad (18.5)")), home="A", away="B")[0] is None
    for tid, name in (("81", "2. polčas"), ("83", "2. polčas - Stávka bez remízy"),
                      ("85", "2. polčas - Handicap"), ("89", "2. polčas - Počet bodov"),
                      ("192", "4. štvrtina - Handicap"), ("246", "4. štvrtina - Počet bodov")):
        sem, roles, note = mapping.classify("Basketbal", tid, name, odds(("1", "Pod (18.5)"), ("2", "Nad (18.5)")))
        assert sem is None and roles == {} and "predĺženia" in (note or ""), (tid, note)
    # Basketbal Q2/Q3 a tenis set/gemy fungujú čisto (a zámena tímu sa odmietne)
    assert engine_market("basketball", mapping.classify(
        "Basketbal", "244", "2. štvrtina - Počet bodov",
        odds(("1", "Pod (36.5)"), ("2", "Nad (36.5)")))[0]) == ("q2_pts_totals_36.5", None)
    assert engine_market("basketball", mapping.classify(
        "Basketbal", "191", "3. štvrtina - Handicap",
        odds(("1", "Tím 1 (-1.5)"), ("2", "Tím 2 (+1.5)")))[0]) == ("q3_pts_ah_-1.5", None)
    assert mapping.classify("Basketbal", "184", "B počet bodov (vrátane predĺženia)",
                            odds(("1", "Pod (70.5)"), ("2", "Nad (70.5)")), home="A", away="B")[0] is None
    assert engine_market("tennis", mapping.classify(
        "Tenis", "7", "1. set - Počet gemov",
        odds(("1", "Pod (9.5)"), ("2", "Nad (9.5)")))[0]) == ("set1_games_totals_9.5", None)
    assert engine_market("tennis", mapping.classify(
        "Tenis", "9", "Sety - Handicap",
        odds(("1", "Tím 1 (-1.5)"), ("2", "Tím 2 (+1.5)")))[0]) == ("sets_ah_-1.5", None)
    assert engine_market("tennis", mapping.classify(
        "Tenis", "175", "1. set - Gemy handicap",
        odds(("1", "Tím 1 (-1.5)"), ("2", "Tím 2 (+1.5)")))[0]) == ("set1_games_ah_-1.5", None)
    assert mapping.classify("Tenis", "170", "B počet gemov",
                            odds(("1", "Pod (9.5)"), ("2", "Nad (9.5)")), home="A", away="B")[0] is None

    # 3. R43 schvaľuje presné názvy BTTS a bodov s predĺžením, nie hokej 107 ani tenis.
    def _sem_dict(s: Semantics) -> dict:
        return {k: getattr(s, k) for k in Semantics.__dataclass_fields__}

    cases = [
        ("soccer", "btts",
         {"bookmaker": "Synottip", "source": "prematch", "family": "Synottip", "type_id": "36",
          "fixture": "1", "market_id": "m1", "selection_id": "s1", "event_name": "Bodo Glimt - LASK Linz",
          "market_name": "Obaja dajú gól", "selection_name": "Áno", "outcome": "yes",
          "semantics": _sem_dict(Semantics("btts", 2, "match", REGULATION))},
         {"bookmaker": "Tipos", "source": "prematch", "family": "Tipos", "type_id": "36",
          "fixture": "2", "market_id": "m2", "selection_id": "s2", "event_name": "Bodo Glimt - LASK Linz",
          "market_name": "Obaja dajú gól", "selection_name": "Nie", "outcome": "no",
          "semantics": _sem_dict(Semantics("btts", 2, "match", REGULATION))}),
        ("basketball", "pts_totals_145.5",
         {"bookmaker": "Synottip", "source": "prematch", "family": "Synottip", "type_id": "183",
          "fixture": "1", "market_id": "m1", "selection_id": "s1", "event_name": "SL Benfica B - SC Lusitania",
          "market_name": "Počet bodov (vrátane predĺženia)", "selection_name": "Nad (145.5)", "outcome": "over",
          "semantics": _sem_dict(Semantics("totals", 2, "match", OVERTIME, "points", 145.5))},
         {"bookmaker": "Tipos", "source": "prematch", "family": "Tipos", "type_id": "183",
          "fixture": "2", "market_id": "m2", "selection_id": "s2", "event_name": "SL Benfica B - SC Lusitania",
          "market_name": "Počet bodov (vrátane predĺženia)", "selection_name": "Pod (145.5)", "outcome": "under",
          "semantics": _sem_dict(Semantics("totals", 2, "match", OVERTIME, "points", 145.5))}),
        ("icehockey", "p1_totals_1.5",
         {"bookmaker": "Synottip", "source": "prematch", "family": "Synottip", "type_id": "107",
          "fixture": "1", "market_id": "m1", "selection_id": "s1",
          "event_name": "Toronto Marlies - Rochester Americans",
          "market_name": "1. tretina - Počet gólov", "selection_name": "Nad (1.5)", "outcome": "over",
          "semantics": _sem_dict(Semantics("totals", 2, "period1", REGULATION, "goals", 1.5))},
         {"bookmaker": "Tipos", "source": "prematch", "family": "Tipos", "type_id": "107",
          "fixture": "2", "market_id": "m2", "selection_id": "s2",
          "event_name": "Toronto Marlies - Rochester Americans",
          "market_name": "1. tretina - Počet gólov", "selection_name": "Pod (1.5)", "outcome": "under",
          "semantics": _sem_dict(Semantics("totals", 2, "period1", REGULATION, "goals", 1.5))}),
        ("tennis", "set1_h2h",
         {"bookmaker": "Synottip", "source": "prematch", "family": "Synottip", "type_id": "6",
          "fixture": "1", "market_id": "m1", "selection_id": "s1", "event_name": "A - B",
          "market_name": "1. set - Víťaz", "selection_name": "1", "outcome": "home",
          "semantics": _sem_dict(Semantics("winner", 2, "set1", "na"))},
         {"bookmaker": "Tipos", "source": "prematch", "family": "Tipos", "type_id": "6",
          "fixture": "2", "market_id": "m2", "selection_id": "s2", "event_name": "A - B",
          "market_name": "1. set - Víťaz", "selection_name": "2", "outcome": "away",
          "semantics": _sem_dict(Semantics("winner", 2, "set1", "na"))}),
    ]
    for sport, mkey, leg_a, leg_b in cases:
        res = settlement_tiers(sport, mkey, [leg_a, leg_b])
        expected = "verified" if mkey in {"btts", "pts_totals_145.5"} else "unverified"
        assert res["completed"] == expected, (sport, mkey, res)


def test_wave2b_oddeven_probes_isolation_and_unverified():
    """Wave 2B: SYNOTtip odd_even na všetkých 5 sondách (Futbal 33/34/35/73/93, Hokej 33/116, Basketbal 73/186/193,
    Tenis 174) – prísna polarita Nepár=odd/Pár=even, blokovanie basketbal 2H/Q4 a hokej OT+SO 103, neoverené rohy/karty
    bez sémantiky, izolácia rohov/gólov a completed=='unverified' v settlement_tiers."""
    from ... import arbitrage as arb
    from ...settlement_tiers import _proof, settlement_tiers

    def _sem_dict(s: Semantics) -> dict:
        return {k: getattr(s, k) for k in Semantics.__dataclass_fields__}

    def _full_leg(bk: str, tid: str, mname: str, sname: str, out: str, s: Semantics) -> dict:
        return {
            "bookmaker": bk, "source": "prematch", "family": bk, "type_id": tid,
            "fixture": f"f_{bk}", "market_id": f"m_{bk}", "selection_id": f"s_{bk}_{out}",
            "event_name": "Domáci - Hostia", "market_name": mname, "selection_name": sname,
            "outcome": out, "semantics": _sem_dict(s),
        }

    recs = dict(recorded())
    checks = [
        ("prematch_ext_3925289.json.gz", "soccer", "33", {"oddeven"}),
        ("prematch_ext_3925289.json.gz", "soccer", "34", {"home_oddeven"}),
        ("prematch_ext_3925289.json.gz", "soccer", "35", {"away_oddeven"}),
        ("prematch_ext_3925289.json.gz", "soccer", "73", {"1h_oddeven"}),
        ("prematch_ext_3925289.json.gz", "soccer", "93", {"2h_oddeven"}),
        ("probe_ext_3966550.json.gz", "soccer", "33", {"oddeven"}),
        ("probe_ext_3966550.json.gz", "soccer", "34", {"home_oddeven"}),
        ("probe_ext_3966550.json.gz", "soccer", "35", {"away_oddeven"}),
        ("probe_ext_3906268.json.gz", "icehockey", "33", {"rt_oddeven"}),
        ("probe_ext_3906268.json.gz", "icehockey", "116", {"p1_oddeven", "p2_oddeven", "p3_oddeven"}),
        ("probe_ext_3990278.json.gz", "basketball", "186", {"pts_oddeven"}),
        ("probe_ext_3990278.json.gz", "basketball", "73", {"1h_pts_oddeven"}),
        ("probe_ext_3990278.json.gz", "basketball", "193", {"q1_pts_oddeven"}),
        ("probe_ext_3993929.json.gz", "tennis", "174", {"games_oddeven"}),
    ]
    for fname, sp, tid, want_keys in checks:
        fx = recs[fname][0]
        ms = [m for m in fx.markets if m.type_id == tid]
        assert ms and all(m.semantics is not None for m in ms), (fname, tid)
        got_keys = {engine_market(sp, m.semantics)[0] for m in ms}
        assert got_keys == want_keys, (fname, tid, got_keys, want_keys)
        for m in ms:
            assert {s.name: s.role for s in m.selections} == {"Nepár": "odd", "Pár": "even"}, (fname, tid, m.selections)
            k = engine_market(sp, m.semantics)[0]
            l_a = _full_leg("Synottip", tid, m.name, "Nepár", "odd", m.semantics)
            l_b = _full_leg("Tipos", tid, m.name, "Pár", "even", m.semantics)
            assert _proof(sp, l_a) is None and settlement_tiers(sp, k, [l_a, l_b])["completed"] == "unverified"

    # Negatívne kontroly: cudzie labely, zámena tímov, basketbal 2H 93 / Q4 193, hokej OT+SO 103, neoverené rohy & karty
    oe_odds = [{"TipID": "1", "Name": "Nepár"}, {"TipID": "2", "Name": "Pár"}]
    assert mapping.classify("Futbal", "33", "Nepár/Pár (počet gólov)",
                            [{"TipID": "1", "Name": "Nepárny"}, {"TipID": "2", "Name": "Párny"}])[0] is None
    assert mapping.classify("Futbal", "34", "Hostia nepár/pár (počet gólov)", oe_odds, home="Domáci", away="Hostia")[0] is None
    sem_bb93, _, note_bb93 = mapping.classify("Basketbal", "93", "2. polčas - Nepár/Pár (počet bodov)", oe_odds)
    assert sem_bb93 is None and note_bb93 == mapping.SPORT_UNMAPPED[("Basketbal", "93")]
    sem_bbq4, _, note_bbq4 = mapping.classify("Basketbal", "193", "4. štvrtina - Nepár/Pár (počet bodov)", oe_odds)
    assert sem_bbq4 is None and "predĺženia" in (note_bbq4 or "")
    sem_hk103, _, note_hk103 = mapping.classify("Hokej", "103", "Nepár/Pár (vrátane predĺženia a nájazdov)", oe_odds)
    assert sem_hk103 is None and note_hk103 == mapping.KNOWN_UNMAPPED["103"]
    # Rohy (209/211/212 bez sondovej vzorky) a karty (443/445/2465) musia ostať neklasifikované
    for tid, mname, sample_odds in (
        ("209", "Viac rohov", [{"TipID": "1", "Name": "1"}, {"TipID": "2", "Name": "0"}, {"TipID": "3", "Name": "2"}]),
        ("211", "Rohy - Handicap", [{"TipID": "1", "Name": "Tím 1 (-1.5)"}, {"TipID": "2", "Name": "Tím 2 (+1.5)"}]),
        ("212", "Počet rohov", [{"TipID": "1", "Name": "Pod (9.5)"}, {"TipID": "2", "Name": "Nad (9.5)"}]),
        ("443", "Počet kariet", [{"TipID": "1", "Name": "Pod (4.5)"}, {"TipID": "2", "Name": "Nad (4.5)"}]),
    ):
        sem_u, _, note_u = mapping.classify("Futbal", tid, mname, sample_odds)
        assert sem_u is None and note_u == mapping.KNOWN_UNMAPPED[tid], (tid, sem_u, note_u)

    # Arbitrážna izolácia (rohy vs góly, rt vs OT, match vs 1H -> []) + pozitívny odd_even arb
    now = 1795000000.0
    ev_mix = arb.Event(
        id="e_mix", sport="soccer", league="L", home="A", away="B", start=now + 3600,
        markets={
            "corners_totals_9.5": {"over": [arb.Quote("FortunaSK", 2.5)]},
            "totals_9.5": {"under": [arb.Quote("Synottip", 2.5)]},
            "corners_ah_-1.5": {"home": [arb.Quote("FortunaSK", 2.5)]},
            "ah_-1.5": {"away": [arb.Quote("Synottip", 2.5)]},
            "oddeven": {"odd": [arb.Quote("Synottip", 2.5)]},
            "1h_oddeven": {"even": [arb.Quote("Tipos", 2.5)]},
        },
    )
    assert arb.find_surebets([ev_mix]) == []
    ev_hk_mix = arb.Event(
        id="e_hk_mix", sport="icehockey", league="AHL", home="A", away="B", start=now + 3600,
        markets={
            "rt_oddeven": {"odd": [arb.Quote("Synottip", 2.5)]},
            "oddeven": {"even": [arb.Quote("Tipos", 2.5)]},
        },
    )
    assert arb.find_surebets([ev_hk_mix]) == []
    ev_ok = arb.Event(
        id="e_ok", sport="soccer", league="L", home="A", away="B", start=now + 3600,
        markets={"oddeven": {"odd": [arb.Quote("Synottip", 2.15)], "even": [arb.Quote("FortunaSK", 2.15)]}},
    )
    assert [sb.market for sb in arb.find_surebets([ev_ok])] == ["oddeven"]


def test_decode_raw_events_parity_across_recorded_captures():
    """`decode_raw_events` + `walk_raw` + `decode_event_bytes` dáva identický výsledok ako `decode` + `walk`
    na všetkých nahratých záznamoch (detail `Ext` aj reálny 20-zápasový zoznam `Events`), a fast-path
    `CaptureSource` sa zhoduje s `fast_path=False`."""
    from pathlib import Path
    from ..tipos.api import available, decode_event_bytes, decode_raw_events, walk_raw

    for name in (PREMATCH, "probe_ext_3906268", "probe_ext_3966550", "probe_ext_3990278", "probe_ext_3993929"):
        resp = load(name)["response"]
        full = decode(resp, "Ext")
        raw = decode_raw_events(resp, "Ext")
        assert full is not None and raw is not None
        full_rows = list(walk(full["Event"]["EventTree"]))
        raw_rows = list(walk_raw(raw["Event"]["EventTree"]))
        assert len(full_rows) == len(raw_rows) == 1
        (fp, fe), (rp, rb) = full_rows[0], raw_rows[0]
        assert tuple((b.get("Id"), b.get("Name")) for b in fp) == tuple((b.get("Id"), b.get("Name")) for b in rp)
        assert decode_event_bytes(rb, depth=7) == fe

    # Reálny veľký zoznam `Events` (zdieľaná protobuf schéma): 20 zápasov, ~4 941 trhov
    ev28_path = Path(__file__).resolve().parent.parent / "tipos" / "fixtures" / "events_28.json.gz"
    with gzip.open(ev28_path, "rt", encoding="utf-8") as fh:
        ev28 = json.load(fh)
    resp28 = ev28["response"]
    full28 = decode(resp28, "Events")
    raw28 = decode_raw_events(resp28, "Events")
    assert full28 is not None and raw28 is not None
    assert available(raw28) == available(full28)
    assert raw28.get("UnpaginatedEventCount") == full28.get("UnpaginatedEventCount")
    full_rows28 = list(walk(full28["EventTree"]))
    raw_rows28 = list(walk_raw(raw28["EventTree"]))
    assert len(full_rows28) == len(raw_rows28) > 10
    for (fp, fe), (rp, rb) in zip(full_rows28, raw_rows28, strict=True):
        assert tuple((b.get("Id"), b.get("Name")) for b in fp) == tuple((b.get("Id"), b.get("Name")) for b in rp)
        assert decode_event_bytes(rb) == fe

    # End-to-end 2 po sebe idúce kolá na reálnom zozname: fast_path=True vs fast_path=False
    t0 = float(ev28.get("t") or _load(PREMATCH)["t"])
    fast = CaptureSource(clock=lambda: t0 + 100.0, fast_path=True)
    slow = CaptureSource(clock=lambda: t0 + 100.0, fast_path=False)
    rv28 = resp28["ReturnValue"]
    for idx in (1, 2):
        item = page_item(rv28, skip=0, top=50, page=0, pass_=idx, at=t0 + 10 * idx)
        assert fast.accept(item) is None and slow.accept(item) is None
        (bf,), (bs,) = fast.collect(), slow.collect()
        assert bf.kind == bs.kind and bf.fixtures == bs.fixtures
        assert bf.confirmed == bs.confirmed and bf.market_confirmed == bs.market_confirmed
        assert bf.removed == bs.removed and bf.coverage == bs.coverage


def run() -> None:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
        print(f"  {test.__name__}: OK")
    print(f"{INFO.bookmaker} adaptér: OK – {len(tests)} testov")


if __name__ == "__main__":
    run()
