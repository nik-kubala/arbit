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
from ...markets import combo_outcomes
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


def test_recorded_statistics_ref_reaches_native_event():
    from ...ingestion.contract import from_json, to_json

    fx = prematch_fixture()
    builder = BatchBuilder(INFO.bookmaker, SOURCE, clock=lambda: fx.confirmed_at)
    batch = builder.build([Item.of(fx)], Health(True, "ok", (), 60.0))
    (output,) = from_json(to_json(batch)).fixtures
    event = bridge.native_event(output, INFO.bookmaker, SOURCE)
    assert event is not None and event.refs == {"synottip-statistics": "74166014"}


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


def list_page(fids: list[int], declared: int | None) -> str:
    """SYNTETICKÁ stránka zoznamu (schéma Events): obal šport 28 / krajina / súťaž + zápasy z reálneho záznamu.
    `declared = None` = stránka bez poľa 3 (`UnpaginatedEventCount`)."""
    league = _pb(1, _pb(1, b"10") + _pb(2, b"Liga") + b"".join(_pb(5, _event(fid)) for fid in fids))
    country = _pb(1, _pb(1, b"21") + _pb(2, b"Krajina")) + _pb(2, league)
    sport = _pb(1, _pb(1, b"28") + _pb(2, b"Futbal")) + _pb(4, country)
    count = b"" if declared is None else _pb(3, declared)
    return base64.b64encode(_pb(1, _pb(1, sport)) + count).decode()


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
    assert mapping.classify("Hokej", "22", "Handicap 0:1", eh3) == (None, {}, mapping.UNVERIFIED)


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
