"""PREMATCH hlavička Niké: výkop z `expiration` v UTC a normalizácia metadát skóre.

Audience: agent/CI telemetria (test-only). Bez UI plochy, bez siete, bez zápisu do repa, bez hodín:
každý vstup je deterministický a očakávania sa počítajú z UTC (`calendar.timegm`), nie z lokálneho času.

Cieľ v `surebet/bookmakers/nike/mapping.py`:
  `_start`            ISO-8601 -> unix čas; offset je povinný, bez neho None.
  `_statistics_refs`  kotvy skóre-feedu: `nike-statistics` (statisticsId) / `nike-betradar` (LIVE_MATCH_TRACKER).
  `prematch_fixture`  Fixture.start/score/clock/live/status normalizácia pre PREMATCH.

Mimo rozsahu podľa zadania: scheduler (#153) a audit identity/duplikátov v parseri.

Spustenie: `python -m surebet.bookmakers.nike.tests_prematch_metadata` (alebo `main(["--list"])`
pre zoznam vlastností). Ekvivalenciu výkopu s Tipos drží `tipos/tests.py`.
"""
from __future__ import annotations

import hashlib
import math
import random
import sys
import time
from calendar import timegm

from . import mapping

SEED = 20261230
AT = 1000.0                             # injektovaný čas prijatia, žiadne reálne hodiny
# Offsety, ktoré Niké reálne posiela (+01:00/+02:00/Z) a rozumný okraj ISO-8601.
STANDARD_OFFSETS = (0, 3600, 7200, -18000, -12600, 19800, 20700, 45900, -43200)
MISSING_DATES = ("", " ", "2026-11-24", "2026-11-24T18:45", "2026-11-24T18:45:00", "24.11.2026",
                 None, 0, 1795542300, 1795542300.0, True, False, [], {}, (), b"2026-11-24T18:45:00Z")
MALFORMED = ("2024-02-30T12:00:00+01:00", "2026-11-24T25:00:00+01:00", "2026-13-01T00:00:00+01:00",
             "2026-11-24T18:45:00+24:00", "+01:00", "2026-11-24T18:45:00+01:00 ",
             "2026-11-24T18:45:00[+01:00]", "١٢٣", "2026-11-24T18:45:00+01:00Z", "T18:45:00+01:00",
             "", "not-a-date", "0", "nan")
NON_DECIMAL_IDS = ("", " 12", "12 ", "+12", "-12", "1_2", "1e5", "0x1f", "12.0", "12\n", "١٢٣", "１２",
                   True, False, 0, 12, 1.5, None, [], {})
REF_NAMESPACES = frozenset({"nike-statistics", "nike-betradar"})

CHECKS = 0
TRACE: list[str] = []


def expect(cond, detail: str) -> None:
    """Zlyhanie = AssertionError s konkrétnym prípadom; návratový kód 1."""
    global CHECKS
    CHECKS += 1
    if not cond:
        raise AssertionError(detail)


# --------------------------------------------------------------------------------------- oracle

def offset_text(seconds: int) -> str:
    sign = "+" if seconds >= 0 else "-"
    hours, rest = divmod(abs(seconds), 3600)
    return f"{sign}{hours:02d}:{rest // 60:02d}"


def oracle_epoch(year: int, month: int, day: int, hour: int, minute: int, second: int,
                 micro: int, offset: int) -> float:
    """Nezávislý unix čas: civilné polia -> `calendar.timegm`, mínus deklarovaný offset. Bez `datetime`."""
    return timegm((year, month, day, hour, minute, second)) - offset + micro / 1e6


def iso_text(instant: int, offset: int, micro: int = 0) -> tuple[str, float]:
    """(text, očakávaný unix čas) pre daný UTC okamih a deklarovaný offset – tiež bez `datetime`."""
    tm = time.gmtime(instant + offset)
    text = (f"{tm.tm_year:04d}-{tm.tm_mon:02d}-{tm.tm_mday:02d}T"
            f"{tm.tm_hour:02d}:{tm.tm_min:02d}:{tm.tm_sec:02d}")
    if micro:
        text += f".{micro:06d}"
    return text + offset_text(offset), instant + micro / 1e6


def _rng(salt: int) -> random.Random:
    return random.Random(SEED + salt)


def _instant(rng: random.Random) -> int:
    return rng.randrange(0, 4102444800)          # 1970-01-01 .. 2100-01-01


def _event(expiration=..., **over) -> dict:
    event = {"sportEventId": "900001", "sportId": "1", "participants": ["Domáci", "Hostia"],
             "matchTemplate": "H2H", "tournamentName": "Test", "betCount": 0, "isLive": False}
    if expiration is not ...:
        event["expiration"] = expiration
    event.update(over)
    return event


def _fixture(expiration=..., **over):
    return mapping.prematch_fixture(_event(expiration, **over), (), AT, "/futbal", keep_markets=False)


def _betradar(stream_id, **over) -> dict:
    stream = {"providerName": "Betradar", "streamType": "LIVE_MATCH_TRACKER",
              "streamId": stream_id, "id": stream_id, "streamParamId": stream_id}
    stream.update(over)
    return stream


# ------------------------------------------------------------------------------------ properties

def prop_oracle_selfcheck():
    """Kontrola samotného oracle – pokazený oracle nesmie potichu prepustiť zelený beh."""
    expect(oracle_epoch(2026, 11, 24, 18, 45, 0, 0, 0) == 1795545900, "oracle UTC 2026-11-24T18:45")
    expect(oracle_epoch(2026, 11, 24, 18, 45, 0, 0, 3600) == 1795542300, "oracle +01:00")
    expect(iso_text(1795542300, 3600) == ("2026-11-24T18:45:00+01:00", 1795542300.0), "iso_text")
    expect(iso_text(1795545900, 0) == ("2026-11-24T18:45:00+00:00", 1795545900.0), "iso_text Z")
    expect(mapping._start("2026-11-24T18:45:00+01:00") == 1795542300.0, "kotva _start +01:00")
    expect(mapping._start("2026-11-24T18:45:00Z") == 1795545900.0, "kotva _start Z")


def prop_utc_offsets_normalize_to_instant():
    """Každý deklarovaný offset sa prepočíta na ten istý UTC okamih (mapping.py:413-423)."""
    rng = _rng(1)
    for _ in range(40):
        instant = _instant(rng)
        for offset in STANDARD_OFFSETS:
            text, want = iso_text(instant, offset)
            got = mapping._start(text)
            expect(got == want, f"_start({text!r}) = {got!r}, očakávané {want!r}")
            TRACE.append(f"{text}={got!r}")


def prop_zulu_equals_explicit_zero_offset():
    """`Z` a `+00:00` sú ten istý okamih – žiadna dvojitá konverzia."""
    rng = _rng(2)
    for _ in range(15):
        instant = _instant(rng)
        text, want = iso_text(instant, 0)
        zulu = mapping._start(text[:-6] + "Z")
        explicit = mapping._start(text)
        expect(zulu == explicit == want, f"{text!r}: Z={zulu!r} explicit={explicit!r} want={want!r}")


def prop_offset_delta_is_exact():
    """Ten istý civilný text s offsetmi o1/o2 sa líši presne o o1-o2 (vrátane prechodu DST)."""
    rng = _rng(3)
    pairs = ((0, 3600), (3600, 7200), (0, -18000), (3600, 19800), (7200, 20700), (-43200, 45900))
    for _ in range(25):
        instant = _instant(rng)
        tm = time.gmtime(instant)
        civil = (f"{tm.tm_year:04d}-{tm.tm_mon:02d}-{tm.tm_mday:02d}T"
                 f"{tm.tm_hour:02d}:{tm.tm_min:02d}:{tm.tm_sec:02d}")
        for first, second in pairs:
            a, b = mapping._start(civil + offset_text(first)), mapping._start(civil + offset_text(second))
            expect(a is not None and b is not None, f"{civil!r} {first}/{second} nesparsované: {a!r} {b!r}")
            # Ten istý civilný text: neskorší deklarovaný offset = skorší okamih, teda delta = second - first.
            expect(abs((a - b) - (second - first)) < 1e-6,
                   f"{civil!r} {first}/{second}: delta {a - b!r} != {second - first}")


def prop_dst_wall_clock_is_offset_driven():
    """Kolmá stena počas prepnutia času (29. 3. a 25. 10. 2026) nesmie závisieť od lokálnej zóny hostiteľa."""
    cases = (("2026-03-29T02:30:00+01:00", oracle_epoch(2026, 3, 29, 2, 30, 0, 0, 3600)),
             ("2026-03-29T02:30:00+02:00", oracle_epoch(2026, 3, 29, 2, 30, 0, 0, 7200)),
             ("2026-10-25T02:30:00+02:00", oracle_epoch(2026, 10, 25, 2, 30, 0, 0, 7200)),
             ("2026-10-25T02:30:00+01:00", oracle_epoch(2026, 10, 25, 2, 30, 0, 0, 3600)))
    for text, want in cases:
        got = mapping._start(text)
        expect(got == want, f"{text!r} = {got!r}, očakávané {want!r}")
        TRACE.append(f"{text}={got!r}")


def prop_overlong_fraction_is_not_fabricated():
    """Nadbytočné číslice zlomku sekundy: žiadny vymyslený čas, odchýlka najviac 1 µs."""
    text = "2026-11-24T18:45:00.1234567+01:00"
    want = oracle_epoch(2026, 11, 24, 18, 45, 0, 123456, 3600)
    got = mapping._start(text)
    expect(got is None or abs(got - want) <= 1e-6, f"{text!r} = {got!r}, očakávané {want!r} alebo None")


def prop_microseconds_preserved():
    """Milisekundy/mikrosekundy z `expiration` sa nestratia ani nezaokrúhlia na sekundy."""
    rng = _rng(4)
    for _ in range(30):
        instant, micro, offset = _instant(rng), rng.randrange(1, 1000000), rng.choice(STANDARD_OFFSETS)
        text, want = iso_text(instant, offset, micro)
        got = mapping._start(text)
        expect(got is not None and abs(got - want) <= 1e-6, f"{text!r} = {got!r}, očakávané {want!r}")


def prop_missing_date_fields_are_unknown():
    """Chýbajúce alebo bezoffsetové dátumy nesmú vyrobiť výkop (mapping.py:413-423)."""
    expect(mapping._start(None) is None, "_start(None) musí byť None")
    for value in MISSING_DATES:
        got = mapping._start(value)
        expect(got is None, f"chýbajúci/bezoffsetový dátum {value!r} -> {got!r}, očakávané None")


def prop_malformed_never_raises_and_never_fabricates():
    """Poškodený text = None, nikdy výnimka a nikdy vymyslený čas."""
    rng = _rng(5)
    alphabet = "0123456789TZ:+-. tz\u0661\u06f5xX/[]"
    values = list(MALFORMED) + ["".join(rng.choice(alphabet) for _ in range(rng.randrange(0, 30)))
                                for _ in range(400)]
    for value in values:
        try:
            got = mapping._start(value)
        except Exception as exc:                      # noqa: BLE001 – presne toto je RED
            raise AssertionError(f"_start({value!r}) vyhodil {type(exc).__name__}: {exc}")
        expect(got is None or (type(got) is float and math.isfinite(got)),
               f"_start({value!r}) = {got!r}, očakávané None alebo konečný float")


def prop_result_is_float_or_none():
    """Návratový typ je presne `float` alebo `None`; bool/int sa nesmie prepašovať."""
    for seconds in (0, 1, 1795542300, 253402300799):
        text, _ = iso_text(seconds, 0)
        got = mapping._start(text)
        expect(type(got) is float, f"{text!r} -> typ {type(got).__name__}")
    for value in MISSING_DATES + MALFORMED:
        expect(mapping._start(value) is None, f"{value!r} musí byť None")


def prop_deterministic_repeat():
    """Opakované volanie nad tým istým vstupom dáva ten istý čas (žiadny skrytý stav/hodiny)."""
    rng = _rng(6)
    for _ in range(20):
        text, _ = iso_text(_instant(rng), rng.choice(STANDARD_OFFSETS))
        expect(mapping._start(text) == mapping._start(text), f"{text!r} nie je deterministické")


def prop_calendar_extremes_are_exact():
    """Hranice kalendára a priestupný deň: presná hodnota alebo nič, nikdy výnimka."""
    cases = (("0001-01-01T00:00:00+00:00", oracle_epoch(1, 1, 1, 0, 0, 0, 0, 0)),
             ("9999-12-31T23:59:59+00:00", oracle_epoch(9999, 12, 31, 23, 59, 59, 0, 0)),
             ("9999-12-31T23:59:59+14:00", oracle_epoch(9999, 12, 31, 23, 59, 59, 0, 50400)),
             ("9999-12-31T23:59:59-12:00", oracle_epoch(9999, 12, 31, 23, 59, 59, 0, -43200)),
             ("2024-02-29T12:00:00+01:00", oracle_epoch(2024, 2, 29, 12, 0, 0, 0, 3600)))
    for text, want in cases:
        got = mapping._start(text)
        expect(got == want, f"{text!r} = {got!r}, očakávané {want!r}")


def prop_fixture_prematch_metadata_is_pure():
    """PREMATCH Fixture nesie výkop z `expiration`, žiadne skóre ani hodiny (mapping.py:1310-1315)."""
    rng = _rng(7)
    for _ in range(40):
        instant, offset = _instant(rng), rng.choice(STANDARD_OFFSETS)
        text, want = iso_text(instant, offset)
        for live in (False, True):
            fx = _fixture(text, isLive=live)
            expect(fx.score is None, f"PREMATCH fixture nesie skóre {fx.score!r} pre {text!r}")
            expect(fx.clock is None, f"PREMATCH fixture nesie hodiny {fx.clock!r} pre {text!r}")
            expect(fx.live is False, f"PREMATCH fixture je live pre {text!r}")
            expect(fx.observed_at == AT, f"observed_at {fx.observed_at!r} != {AT!r}")
            expect(fx.start == want, f"fixture.start {fx.start!r} != {want!r} pre {text!r}")
            expect(fx.status == (mapping.CLOSED if live is True else mapping.OPEN),
                   f"stav {fx.status!r} pre isLive={live!r}")
            TRACE.append(f"fx:{text}:{live}={fx.start!r}")


def prop_fixture_missing_start_stays_unknown():
    """Bez použiteľného dátumu zostáva `Fixture.start` None – nesmie sa dopočítať."""
    for value in MISSING_DATES:
        fx = _fixture(value)
        expect(fx.start is None, f"fixture.start {fx.start!r} pre expiration={value!r}")
        expect(fx.score is None and fx.clock is None, f"fixture nesie skóre/hodiny pre {value!r}")


def prop_fixture_start_agrees_with_helper():
    """`prematch_fixture` a `_start` nesmú normalizovať čas rozdielne."""
    rng = _rng(8)
    for _ in range(25):
        text, want = iso_text(_instant(rng), rng.choice(STANDARD_OFFSETS))
        expect(_fixture(text).start == mapping._start(text) == want, f"nezhoda pre {text!r}")


def prop_statistics_digits_survive():
    """Číselné `statisticsId` sa prenáša doslovne vrátane vedúcich núl (mapping.py:1258-1262)."""
    rng = _rng(9)
    ids = ["0", "000", "7", "51", "76511414", "9" * 18]
    ids += ["".join(rng.choice("0123456789") for _ in range(rng.randrange(1, 19))) for _ in range(34)]
    for raw in ids:
        refs, alternatives = mapping._statistics_refs({"statisticsId": raw})
        expect(refs == {"nike-statistics": raw}, f"statisticsId {raw!r} -> {refs!r}")
        expect(alternatives == (), f"samotné statisticsId {raw!r} nesmie vyrobiť alternatívy {alternatives!r}")
        expect(all(type(v) is str for v in refs.values()), f"nehodnota ne-string v {refs!r}")


def prop_statistics_non_decimal_rejected():
    """Neznáma/nečíselná kotva skóre sa nezapíše ako referencia."""
    for raw in NON_DECIMAL_IDS:
        refs, alternatives = mapping._statistics_refs({"statisticsId": raw})
        expect(refs == {}, f"statisticsId {raw!r} -> {refs!r}, očakávané {{}}")
        expect(alternatives == (), f"statisticsId {raw!r} -> alternatívy {alternatives!r}")


def prop_single_tracker_stream_is_the_anchor():
    """Jediný platný Betradar LIVE_MATCH_TRACKER stream sa stane kotvou `nike-betradar`."""
    for stream_id in ("0", "7", "51", "76511414"):
        refs, alternatives = mapping._statistics_refs({"streams": [_betradar(stream_id)]})
        expect(refs == {"nike-betradar": stream_id}, f"stream {stream_id!r} -> {refs!r}")
        expect(alternatives == (), f"stream {stream_id!r} -> alternatívy {alternatives!r}")
    duplicated = [_betradar("7"), _betradar("7"), _betradar("7")]
    expect(mapping._statistics_refs({"streams": duplicated}) == ({"nike-betradar": "7"}, ()),
           "duplikovaný ten istý stream nesmie vyrobiť alternatívy")


def prop_stream_conflict_keeps_all_candidates():
    """Dva rôzne streamy = konflikt: statisticsId zostane a všetky kandidáti idú do alternatív."""
    cases = (("51", ("51", "52")), ("76511414", ("76511414", "76511415")), (None, ("7", "8", "9")))
    for raw, ids in cases:
        event = {"streams": [_betradar(i) for i in ids]}
        if raw is not None:
            event["statisticsId"] = raw
        refs, alternatives = mapping._statistics_refs(event)
        want_refs = {"nike-statistics": raw} if raw is not None else {}
        want_alternatives = tuple(sorted(("nike-betradar", i) for i in ids))
        expect(refs == want_refs, f"{ids!r} statisticsId={raw!r} -> refs {refs!r}, očakávané {want_refs!r}")
        expect(alternatives == want_alternatives,
               f"{ids!r} -> alternatívy {alternatives!r}, očakávané {want_alternatives!r}")


def prop_mismatched_single_stream_is_preserved_as_alternative():
    """Jediný stream odlišný od `statisticsId` sa nesmie zahodiť ani prepísať kotvu."""
    refs, alternatives = mapping._statistics_refs({"statisticsId": "51", "streams": [_betradar("52")]})
    expect(refs == {"nike-statistics": "51"}, f"refs {refs!r}")
    expect(alternatives == (("nike-betradar", "52"),), f"alternatívy {alternatives!r}")


def prop_refs_never_raise_and_stay_in_namespace():
    """Štruktúrovaný odpad v `streams`/`statisticsId` = prázdne alebo platné referencie, nikdy výnimka."""
    rng = _rng(10)
    junk = [None, 1, "x", [], {}, True, 1.5, {"providerName": "Betradar"}, _betradar("7"),
            {"providerName": "Betradar", "streamType": "LIVE_MATCH_TRACKER", "streamId": "7"},
            _betradar("7", streamType="OTHER"), _betradar(7, id=7, streamParamId=7),
            _betradar("7", id="8", streamParamId="7"), b"7"]
    for _ in range(200):
        event: dict = {}
        if rng.random() < 0.8:
            event["statisticsId"] = rng.choice(junk)
        if rng.random() < 0.8:
            event["streams"] = rng.choice([rng.choice(junk), [rng.choice(junk) for _ in range(rng.randrange(0, 4))]])
        try:
            refs, alternatives = mapping._statistics_refs(event)
        except Exception as exc:                      # noqa: BLE001
            raise AssertionError(f"_statistics_refs({event!r}) vyhodil {type(exc).__name__}: {exc}")
        expect(isinstance(refs, dict) and isinstance(alternatives, tuple),
               f"typy refs/alternatives pre {event!r}: {type(refs).__name__}/{type(alternatives).__name__}")
        expect(set(refs) <= REF_NAMESPACES, f"neznámy namespace v {refs!r} pre {event!r}")
        expect(all(type(k) is str and type(v) is str and v.isascii() and v.isdecimal()
                   for k, v in refs.items()), f"nehodnota referencia {refs!r} pre {event!r}")
        expect(len(refs) <= 1, f"refs musí mať najviac jednu kotvu: {refs!r} pre {event!r}")
        expect(alternatives == tuple(sorted(alternatives)), f"alternatívy nie sú zoradené: {alternatives!r}")
        expect(all(isinstance(a, tuple) and len(a) == 2 and a[0] == "nike-betradar"
                   and a[1].isascii() and a[1].isdecimal() for a in alternatives),
               f"nehodnota alternatíva {alternatives!r} pre {event!r}")


def prop_fixture_refs_follow_score_metadata():
    """`Fixture.refs` preberá práve overené kotvy skóre – nie surové nevalidné polia."""
    expect(_fixture("2026-11-24T18:45:00+01:00", statisticsId="76511414").refs
           == {"nike-statistics": "76511414"}, "numeric statisticsId musí byť v refs")
    expect(_fixture("2026-11-24T18:45:00+01:00", streams=[_betradar("76511414")]).refs
           == {"nike-betradar": "76511414"}, "tracker stream musí byť v refs")
    for junk in ("", " 51", "51.0", True, 51, "١٢", None):
        refs = _fixture("2026-11-24T18:45:00+01:00", statisticsId=junk).refs
        expect(refs == {}, f"statisticsId {junk!r} -> refs {refs!r}, očakávané {{}}")
    expect(_fixture("2026-11-24T18:45:00+01:00", streams=[{"providerName": "Betradar"}]).refs == {},
           "neúplný stream nesmie vyrobiť kotvu")


def prop_targets_exist():
    """Kontrakt testovaných čistých funkcií – refaktor musí test vedome upraviť."""
    for name in ("_start", "_statistics_refs", "prematch_fixture"):
        expect(callable(getattr(mapping, name, None)), f"mapping.{name} chýba")


PROPERTIES = tuple(value for name, value in sorted(globals().items()) if name.startswith("prop_"))


def digest() -> str:
    return hashlib.sha256("\n".join(TRACE).encode()).hexdigest()[:16]


def run() -> None:
    for prop in PROPERTIES:
        prop()
    print(f"NikeSK prematch metadata: OK – {len(PROPERTIES)} vlastností, {CHECKS} kontrol, digest {digest()}")


def main(argv: list[str]) -> int:
    if "--list" in argv:
        for prop in PROPERTIES:
            print(f"{prop.__name__}: {(prop.__doc__ or '').splitlines()[0]}")
        return 0
    try:
        run()
    except AssertionError as failure:
        print(f"RED: {failure}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
