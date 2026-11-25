# DOXXbet – pokrytie

Posledné meranie: 2026-11-24 · zdroj čísel: záznamy vo fixtures (17.–18. 11. 2026)

## Zhrnutie

CDP cesta mapuje všetky zápasy, trhy a výbery zo zaznamenaných odpovedí bez straty. Bežný
zoznam (1 346) obsahuje 1 212 PREMATCH a 134 LIVE; PREMATCH zdroj exportuje len 1 212 PREMATCH (tabuľka nižšie).
LIVE detail hokej nesie 99 trhov/296 výberov a 8 trhov so sémantikou (uf:406, uf:412), ale CDP zdroj ho neexportuje. Živá kapacita a čerstvosť
neboli zmerané; detaily sú potvrdené len pre zápas z `wanted/hot` rebríka kolektora.

## Overené športy, súťaže, zápasy a trhy

| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
|---|---|---|---|---|---|---|---|---|
| offers-prematch | 1212 (0) | 24 | 246 | 1122 | 19 | 5260 (5090) | 0 (0) | 0 / 0 / 0 |

### offers-prematch

- Športy (natívny → scanner): `Americký futbal` → NEZMAPOVANÝ, `Bandy` → NEZMAPOVANÝ, `Basketbal` → basketball, `Bedminton` → NEZMAPOVANÝ, `Bejzbal` → NEZMAPOVANÝ, `Bojové športy` → NEZMAPOVANÝ, `E-Sport` → esports, `Futbal` → soccer, `Futsal` → NEZMAPOVANÝ, `Golf` → NEZMAPOVANÝ, `Hádzaná` → handball, `Kriket` → NEZMAPOVANÝ, `Motoršport` → NEZMAPOVANÝ, `Ostatné stávky` → NEZMAPOVANÝ, `Rugby` → NEZMAPOVANÝ, `Snooker` → NEZMAPOVANÝ, `Squash` → NEZMAPOVANÝ, `Stolný tenis` → tabletennis, `Tenis` → tennis, `Volejbal` → volleyball, `Zimné športy` → NEZMAPOVANÝ, `Ľadový hokej` → icehockey, `Šach` → NEZMAPOVANÝ, `Šípky` → NEZMAPOVANÝ
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_engine_markets` 911, `sport_unmapped` 233, `no_participants` 68
- Vyradené trhy: `unclassified` 910
- Trhy bez sémantiky: 2 typov; najčastejšie (typ, počet, príklad – dôvod): `uf:1` 732× (Výsledok – settlement_unverified:uf:1), `uf:186` 178× (Výsledok – settlement_unverified:uf:186)
- Zápasy len s čiastočným zoznamom trhov: 1212
- Menej trhov, než stávkovka uvádza: [{'fixture': '72044029', 'declared': 905, 'collected': 0}, {'fixture': '76625409', 'declared': 612, 'collected': 0}, {'fixture': '76348431', 'declared': 476, 'collected': 0}, {'fixture': '80144192', 'declared': 360, 'collected': 1}, {'fixture': '80144197', 'declared': 348, 'collected': 1}, {'fixture': '82703739', 'declared': 332, 'collected': 1}, {'fixture': '80265353', 'declared': 331, 'collected': 1}, {'fixture': '81798798', 'declared': 313, 'collected': 1}, {'fixture': '82830948', 'declared': 312, 'collected': 1}, {'fixture': '82703730', 'declared': 307, 'collected': 1}]

Hokejové detaily (`detail-hockey*`, 99/94 trhov, uf:406/uf:412 so sémantikou) sú LIVE zápasy: CDP zdroj ich
nezverejňuje (INFO.live=False), mapovanie overujú len testy `test_recorded_counts` a `test_detail_semantics_uf406_uf412`.

## Dôkazy úplnosti

PREMATCH: bežný zoznam 1 346 (1 212 PREMATCH + 134 LIVE) a detail-hokej 99 trhov; zoznamy nie sú
detailné pokrytie (len hlavný trh). LIVE: CDP nezbiera (`live=0` + PREMATCH filter). Dôkaz úplnosti
 Katalógu nie je; `Coverage.complete=False`. Živý rebrík doxx.mjs (40 min simulácia, 200 zápasov)
dokázal udržiavať hot ≤20 s a ostatné ≤10 min pri 1,2/s, ale to je simulovaná, nie živá kapacita.

## Dostupné verzus zbierané

Kolektor trimDoxx necháva zoznam na športy 1/4/5/23 a trh `Výsledok`; collect_all=true je nutný
pre plný raw tvar (bez neho detail nemá SportID/LiveBetting a odmieta sa). Detaily len pre
`wanted/hot` (plán brány). Cap 1,5/s limituje potvrdenie; branch nameral potrebu 4,36–22 HTTP/s
pre plné potvrdenie – nedostatok sa priznáva, nie kryje. Coverage.gaps to uvádza.

## PREMATCH a LIVE

PREMATCH: zoznamy + detaily z `wanted/hot`, overené na záznamoch (pre-match hokej detail 99 trhov).
LIVE: CDP nezbiera; natívna vetva by mohla, ale nie je na tejto ceste (`INFO.live=False`).

## Čerstvosť a obnova

`max_age=600 s` (PREMATCH vetva branchu). Zoznamy ~15 s, hot detaily 15 s, ďalší 45 s/4 min/6 min
(doxx.mjs rebrík). Obnova pri výpadku: nová snímka (resync), staršia capture neprepíše novšiu.
Testy: `test_cdp_stale_capture_does_not_overwrite_newer`, `test_cdp_plan_wanted_hot_and_resync`,
`test_cdp_finished_matches_pruned_and_not_planned` (zápas začatý 6 h+ pred najnovším capture zmizne
z cache aj z plánu, delta nesie `removed`).

## Sémantika trhov

Klasifikované: `uf:406` WINNER OVERTIME (DUO + OT tooltip), `uf:412` TOTALS OVERTIME goals
(+ ParamLimit). Neklasifikované (48 typov, detail-hokej): uf:1, uf:186, uf:16, uf:14, uf:18, uf:20,
uf:7, uf:19, uf:37, uf:445… – všetky `semantics=None` + `settlement_unverified`. Na overenie treba
settlement dôkaz per typ.

## Neznáme, medzery a nepodporované

Živá kapacita/čerstvosť; trimDoxx vs. collect_all v produkcii; virtuálne športy 153 a Golden League;
outright menovateľ; LIVE vetva na CDP.

## Ako meranie zopakovať

`W/venv/bin/python -m surebet.ingestion evidence doxxbet` · `W/venv/bin/python -m surebet.bookmakers.doxxbet.tests`
