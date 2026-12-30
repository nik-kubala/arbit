"""Offline testy extrakcie názvu zápasu, účastníkov a športu Fortuny pre PREMATCH kontrakt.

Rozsah: `surebet/fortuna/parse.parse_fixture` (názov zápasu, `clean`, účastníci) a
`bookmakers/fortuna/mapping.fixture` (šport, e-športová hra, domáci/hostia, názov) nad syntetickými
fixture v pamäti. Deterministické vlastnostné a metamorfné testy, bez siete, bez vlákien a bez hodín.

Mimo rozsah zámerne: klasifikácia a zoskupovanie trhov (`market`, `classify`, `previous`) a odvodzovanie
`participant_ids`/`identity_conflict` – tie pokrýva `tests.py` a audit identity.

    venv/bin/python -m surebet.bookmakers.fortuna.tests_prematch_event_sport

Registrácia je automatická: `ingestion.registry.test_modules()` berie každý `tests_*.py` s `run()`, takže
zoznam v `surebet/tests.py` sa needituje.
"""
from __future__ import annotations

import copy
import itertools
import re

from ...fortuna import model as fm
from ...fortuna import normalize
from ...fortuna.parse import clean, parse_fixture
from ...ingestion import semantics
from ...providers import fortuna as legacy
from . import mapping

RECEIVED_AT, MAX_AGE = 1794585600.0, 30.0
HOME, AWAY = "Severní Tým", "Jižní Tým"
EVENT = "Severní Tým – Jižní Tým"
_TOKEN = re.compile(r"^[a-z]{2,10}$")

# Syntetický zápas: tvar polí podľa `parse.FIXTURE_KEYS`, hodnoty vymyslené (žiadna produkčná snímka).
RAW = {
    "id": "ufo:mtch:case-01", "sportId": "ufo:sprt:0w", "categoryId": "ufo:cat:case",
    "tournamentId": "ufo:tour:case", "kind": "PREMATCH", "name": EVENT,
    "participants": [{"id": "p-home", "name": HOME, "type": "HOME"},
                     {"id": "p-away", "name": AWAY, "type": "AWAY"}],
    "startDatetime": 1794585600000, "status": "ACTIVE", "hasMarkets": True, "totalMarketCount": 1,
    "sportSeoName": "hokej", "categorySeoName": "kategorie-case", "tournamentSeoName": "turnaj-case",
    "seoName": "case-01", "features": [], "marketTypeIds": [], "sportradarIds": [],
}


def _raw(**over) -> dict:
    d = copy.deepcopy(RAW)
    d.update(over)
    return d


def _parsed(**over) -> fm.Fixture:
    fx = parse_fixture(_raw(**over), fm.REST, RECEIVED_AT)
    assert fx is not None, over.get("id")
    return fx


def _mapped(*, live: bool = False, **over) -> object:
    """Zápas s prázdnym zoznamom trhov: testuje sa len názov, účastníci a šport."""
    return mapping.fixture(_parsed(**over), None, (), live=live, confirmed_at=RECEIVED_AT, max_age=MAX_AGE)


def _roles(fx: fm.Fixture) -> tuple:
    return tuple((p.type, p.name) for p in fx.participants)


# ------------------------------------------------------------------- šport: tabuľky a krížové kontrakty
def test_sport_tables_agree() -> None:
    """Mapovanie športu musí pokryť obe nezávislé orákulá a na ich kľúčoch s nimi sedieť.

    Chýbajúci kľúč orákula je RED: bez toho by odstránenie dvojice z `SPORTS` zmazalo aj testovaný
    riadok a šport by ticho vypadol z PREMATCH kontraktu. Podmnožinový smer zámerne nezmrazuje nové
    športy; odobratie športu musí v tom istom commite upraviť aj orákulum.
    """
    assert mapping.SPORTS, "prázdna tabuľka SPORTS"
    assert set(mapping.SPORTS.values()) <= set(semantics.SPORTS), \
        sorted(set(mapping.SPORTS.values()) - set(semantics.SPORTS))
    assert mapping.SCORE_SPORTS <= set(mapping.SPORTS.values()), sorted(mapping.SCORE_SPORTS)
    for key, value in mapping.SPORTS.items():
        assert key.startswith("ufo:sprt:"), key
        assert isinstance(value, str) and value, key
    for oracle in (normalize.SPORTS, legacy.SPORTS):
        assert oracle, "prázdne orákulum"
        missing = set(oracle) - set(mapping.SPORTS)
        assert not missing, (sorted(missing), sorted(mapping.SPORTS))
        wrong = {k: (oracle[k], mapping.SPORTS[k]) for k in oracle if oracle[k] != mapping.SPORTS[k]}
        assert not wrong, wrong


def test_esport_tables_agree() -> None:
    """`ESPORT_GAMES`, `model.ESPORT_SPORT_IDS` a e-športové ID v `SPORTS` sú jedna množina; tokeny sú kanonické."""
    esports = {k for k, v in mapping.SPORTS.items() if v == "esports"}
    assert set(mapping.ESPORT_GAMES) == esports == set(fm.ESPORT_SPORT_IDS), \
        (sorted(set(mapping.ESPORT_GAMES)), sorted(esports), sorted(fm.ESPORT_SPORT_IDS))
    games = [mapping.ESPORT_GAMES[k] for k in sorted(mapping.ESPORT_GAMES)]
    assert all(_TOKEN.match(g) for g in games), games
    assert len(set(games)) == len(games), games


def test_sport_extraction_by_id_for_every_known_sport() -> None:
    """Každé známe ID dá práve svoj šport; zmena SEO, `kind`, `status` ani `hasMarkets` ho nezmení."""
    for sid, want in sorted(mapping.SPORTS.items()):
        m = _mapped(sportId=sid)
        assert (m.sport, m.sport_raw) == (want, sid), (sid, m.sport, m.sport_raw)
        assert m.extra.get("esport_game") == mapping.ESPORT_GAMES.get(sid), (sid, m.extra.get("esport_game"))
        assert (m.name, m.home, m.away) == (EVENT, HOME, AWAY), (sid, m.name, m.home, m.away)
        # metamorfné: šport sa vyberá podľa ID, nie podľa `sportSeoName`/turnaja/kanála
        other = _mapped(sportId=sid, sportSeoName="efutbal", categorySeoName="x", tournamentSeoName="y",
                        seoName="z", kind="LIVE", status="SUSPENDED", hasMarkets=False, totalMarketCount=0)
        assert (other.sport, other.sport_raw) == (want, sid), (sid, other.sport, other.sport_raw)


def test_unmapped_sport_stays_unmapped() -> None:
    """Virtuálne/e-varianty a neznáme ID ostávajú bez športu (fail-closed) a nesú svoje ID ako `sport_raw`."""
    for sid in ("ufo:sprt:35", "ufo:sprt:0c", "ufo:sprt:0k", "ufo:sprt:0u", "ufo:sprt:99", ""):
        raw = _raw(sportId=sid) if sid else {k: v for k, v in _raw().items() if k != "sportId"}
        fx = parse_fixture(raw, fm.REST, RECEIVED_AT)
        assert fx is not None
        m = mapping.fixture(fx, None, (), live=False, confirmed_at=RECEIVED_AT, max_age=MAX_AGE)
        assert m.sport is None, (sid, m.sport)
        assert m.sport_raw == (sid or "hokej"), (sid, m.sport_raw)
        assert m.extra.get("esport_game") is None, sid
        assert (m.name, m.home, m.away) == (EVENT, HOME, AWAY), (sid, m.name, m.home, m.away)
    absent = mapping.fixture(parse_fixture({k: v for k, v in _raw().items() if k != "sportId"}, fm.REST, RECEIVED_AT),
                             None, (), live=False, confirmed_at=RECEIVED_AT, max_age=MAX_AGE)
    assert (absent.sport, absent.sport_raw) == (None, "hokej"), (absent.sport, absent.sport_raw)
    seo_only = mapping.fixture(parse_fixture({k: v for k, v in _raw(sportSeoName="efutbal").items()
                                             if k != "sportId"}, fm.REST, RECEIVED_AT),
                               None, (), live=False, confirmed_at=RECEIVED_AT, max_age=MAX_AGE)
    assert (seo_only.sport, seo_only.sport_raw) == (None, "efutbal"), (seo_only.sport, seo_only.sport_raw)


# --------------------------------------------------------------------------------- účastníci: poradie a junk
def test_participant_roles_ignore_field_order() -> None:
    """Roly idú podľa `type`, nie podľa polohy v `participants` – každé poradie dá rovnakého domáceho/hosťa."""
    entries = [{"id": "p-home", "name": HOME, "type": "HOME"}, {"id": "p-draw", "name": "Remíza", "type": "DRAW"},
               {"id": "p-away", "name": AWAY, "type": "AWAY"}]
    for order in itertools.permutations(entries):
        m = _mapped(participants=[dict(e) for e in order])
        assert (m.home, m.away) == (HOME, AWAY), ([e["type"] for e in order], m.home, m.away)
        assert m.name == EVENT, ([e["type"] for e in order], m.name)


def test_participant_ids_do_not_change_roles() -> None:
    """Prítomnosť alebo typ ID účastníka nemení domáceho/hosťa ani názov zápasu."""
    without = _mapped(participants=[{"name": HOME, "type": "HOME"}, {"name": AWAY, "type": "AWAY"}])
    flaky = _mapped(participants=[{"id": 7, "name": HOME, "type": "HOME"},
                                  {"id": "", "name": AWAY, "type": "AWAY"}])
    for m in (_mapped(), without, flaky):
        assert (m.name, m.home, m.away) == (EVENT, HOME, AWAY), (m.name, m.home, m.away)


def test_participant_junk_dropped_without_changing_roles() -> None:
    """Neplatné položky sa zahodia, poradie platných ostane a roly sa nezmenia."""
    junk = [None, "nie je dict", 42, {}, {"id": "x"}, {"name": ""}, {"name": "   "}, {"name": "\u00a0"},
            {"name": 5}, {"id": "x", "name": "Bez typu"}]
    home, away = {"id": "p-home", "name": HOME, "type": "HOME"}, {"id": "p-away", "name": AWAY, "type": "AWAY"}
    parts = [junk[0], home, junk[1], junk[2], junk[5], junk[6], junk[7], junk[8], away, junk[9], junk[3], junk[4]]
    fx = _parsed(participants=parts)
    # platné položky v pôvodnom poradí; položka bez `type` ostane, ale rolou sa nestane
    assert _roles(fx) == (("HOME", HOME), ("AWAY", AWAY), (None, "Bez typu")), _roles(fx)
    m = _mapped(participants=parts)
    assert (m.home, m.away) == (HOME, AWAY), (m.home, m.away)
    # `participants` mimo listu nesmie spadnúť ani vymyslieť rolu
    for broken in (None, {}, "x", 1, ["nie dict"]):
        m2 = _mapped(participants=broken)
        assert (m2.home, m2.away) == (None, None), (broken, m2.home, m2.away)
        assert m2.name == EVENT, (broken, m2.name)


# ------------------------------------------------------------------------- názvy: normalizácia a nezávislosť
def test_clean_properties() -> None:
    """`clean`: idempotentný, NBSP/medzery -> jedna, orezané okraje, pôvodný objekt keď sa nič nemení."""
    cases = ("a b", " a  b ", "a\u00a0\u00a0b", "a\tb", "a\n b", "", "   ", "\u00a0", None, 5, 1.5, "Žilina")
    for text in cases:
        once = clean(text)
        assert isinstance(once, str), (text, type(once))
        assert clean(once) == once, (text, once, clean(once))
        assert once == once.strip(), (text, repr(once))
        assert "\xa0" not in once and "  " not in once, (text, repr(once))
    for text in ("a b", "Žilina", ""):
        assert clean(text) is text, text              # bez zmeny = ten istý objekt (pool)
    assert clean("a\u00a0\u00a0b") == "a b" and clean(None) == "" and clean(5) == "5"


def test_event_name_normalization_applies_to_participants_too() -> None:
    """Názov zápasu aj účastníkov sa normalizuje rovnako; porovnateľné varianty dajú rovnaký výsledok."""
    variants = ("Severní Tým", " Severní Tým", "Severní Tým ", "Severní\u00a0Tým", "Severní  Tým",
                "\u00a0Severní Tým\u00a0")
    for text in variants:
        m = _mapped(name=text, participants=[{"id": "p-home", "name": text, "type": "HOME"},
                                             {"id": "p-away", "name": AWAY, "type": "AWAY"}])
        assert m.name == clean(text) == "Severní Tým", (repr(text), m.name)
        assert m.home == "Severní Tým", (repr(text), m.home)
    # veľkosť písmen sa nemení (casefold patrí až porovnávaniu tímov, nie extrakcii)
    m = _mapped(participants=[{"name": "severní tým", "type": "HOME"}, {"name": AWAY, "type": "AWAY"}])
    assert m.home == "severní tým", m.home


def test_event_name_and_participants_are_independent() -> None:
    """Zmena názvu zápasu nemení roly a zmena mien účastníkov nemení názov ani šport."""
    base = _mapped()
    for name in ("Iný názov", "", "A – B"):
        m = _mapped(name=name)
        assert (m.home, m.away, m.sport) == (base.home, base.away, base.sport), (name, m.home, m.away)
        assert m.name == clean(name), (name, m.name)
    for home, away in (("Iný domáci", AWAY), (HOME, "Iný hosť"), ("Tím", "Tím")):
        m = _mapped(participants=[{"name": home, "type": "HOME"}, {"name": away, "type": "AWAY"}])
        assert (m.name, m.sport, m.sport_raw) == (base.name, base.sport, base.sport_raw), (home, away)
        assert (m.home, m.away) == (clean(home), clean(away)), (home, away, m.home, m.away)


# ------------------------------------------------------------------------- determinizmus a čistota vstupu
def test_extraction_is_deterministic_and_input_untouched() -> None:
    """Dva behy nad tou istou kópiou dajú zhodu a vstupný dict sa nezmení."""
    for sid in sorted(mapping.SPORTS) + ["ufo:sprt:35"]:
        raw = _raw(sportId=sid)
        before = copy.deepcopy(raw)
        first = mapping.fixture(parse_fixture(raw, fm.REST, RECEIVED_AT), None, (),
                                live=False, confirmed_at=RECEIVED_AT, max_age=MAX_AGE)
        assert raw == before, ("vstup zmenený", sid)
        second = mapping.fixture(parse_fixture(copy.deepcopy(before), fm.REST, RECEIVED_AT), None, (),
                                 live=False, confirmed_at=RECEIVED_AT, max_age=MAX_AGE)
        assert (first.sport, first.sport_raw, first.name, first.home, first.away) == \
               (second.sport, second.sport_raw, second.name, second.home, second.away), sid


def test_channel_does_not_change_extraction() -> None:
    """Rovnaký zápas ako PREMATCH aj ako LIVE dá rovnaký šport, názov a roly."""
    for live_kind, live_flag in (("PREMATCH", False), ("LIVE", True)):
        m = _mapped(live=live_flag, kind=live_kind)
        assert (m.sport, m.sport_raw, m.name, m.home, m.away) == ("icehockey", "ufo:sprt:0w", EVENT, HOME, AWAY), \
            (live_kind, m.sport, m.name, m.home, m.away)
    esports = _mapped(live=True, kind="LIVE", sportId="ufo:sprt:23")
    assert (esports.sport, esports.extra.get("esport_game")) == ("esports", "valorant"), esports.extra


def run() -> None:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
    print(f"Fortuna PREMATCH názov/účastníci/šport: OK – {len(tests)} testov")


if __name__ == "__main__":
    run()
