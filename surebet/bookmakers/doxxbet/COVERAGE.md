# DOXXbet – pokrytie

Posledné meranie: 2026-11-25 · zdroj čísel: záznamy vo fixtures (17.–18. 11. 2026)

## Zhrnutie

CDP cesta mapuje všetky zápasy, trhy a výbery zo zaznamenaných odpovedí bez straty. Bežný
zoznam (1 346) obsahuje 1 212 PREMATCH a 134 LIVE; PREMATCH zdroj exportuje len 1 212 PREMATCH (tabuľka nižšie).
LIVE detail hokej nesie 99 natívnych trhov (100 v kontrakte, uf:1 = 1X2 + dvojtip)/296 výberov a 20 trhov so sémantikou, ale CDP zdroj
ho neexportuje. Živá kapacita a čerstvosť neboli zmerané; detaily sú potvrdené len pre zápas z `wanted/hot` rebríka kolektora.
Z 1 212 PREMATCH zápasov prehľadu ide do arbitráže 365 (hokej a basketbal 1X2 riadny čas + dvojtip, tenis,
volejbal a stolný tenis víťaz); futbal (510) a hádzaná (31) ostávajú bez sémantiky – chýba dôkaz riadneho času.

## Overené športy, súťaže, zápasy a trhy

| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
|---|---|---|---|---|---|---|---|---|
| offers-prematch | 1212 (0) | 24 | 246 | 1313 | 19 | 5260 (5090) | 560 (5) | 365 / 554 / 1403 |

### offers-prematch

- Športy (natívny → scanner): `Americký futbal` → NEZMAPOVANÝ, `Bandy` → NEZMAPOVANÝ, `Basketbal` → basketball, `Bedminton` → NEZMAPOVANÝ, `Bejzbal` → NEZMAPOVANÝ, `Bojové športy` → NEZMAPOVANÝ, `E-Sport` → esports, `Futbal` → soccer, `Futsal` → NEZMAPOVANÝ, `Golf` → NEZMAPOVANÝ, `Hádzaná` → handball, `Kriket` → NEZMAPOVANÝ, `Motoršport` → NEZMAPOVANÝ, `Ostatné stávky` → NEZMAPOVANÝ, `Rugby` → NEZMAPOVANÝ, `Snooker` → NEZMAPOVANÝ, `Squash` → NEZMAPOVANÝ, `Stolný tenis` → tabletennis, `Tenis` → tennis, `Volejbal` → volleyball, `Zimné športy` → NEZMAPOVANÝ, `Ľadový hokej` → icehockey, `Šach` → NEZMAPOVANÝ, `Šípky` → NEZMAPOVANÝ
- Kľúče trhov v arbitráži: `dc` 189, `h2h_regtime` 189, `h2h` 176
- Vyradené zápasy: `no_engine_markets` 546, `sport_unmapped` 233, `no_participants` 68
- Vyradené trhy: `unclassified` 541, `market_suspended` 6
- Trhy bez sémantiky: 1 typov; najčastejšie (typ, počet, príklad – dôvod): `uf:1` 541× (Výsledok – settlement_unverified:uf:1)
- Zápasy len s čiastočným zoznamom trhov: 1212
- Menej trhov, než stávkovka uvádza: [{'fixture': '72044029', 'declared': 905, 'collected': 0}, {'fixture': '76625409', 'declared': 612, 'collected': 0}, {'fixture': '76348431', 'declared': 476, 'collected': 0}, {'fixture': '80144192', 'declared': 360, 'collected': 1}, {'fixture': '80144197', 'declared': 348, 'collected': 1}, {'fixture': '82703739', 'declared': 332, 'collected': 1}, {'fixture': '80265353', 'declared': 331, 'collected': 1}, {'fixture': '81798798', 'declared': 313, 'collected': 1}, {'fixture': '82830948', 'declared': 312, 'collected': 1}, {'fixture': '82703730', 'declared': 307, 'collected': 1}]

`no_participants` 68 = dlhodobé stávky bez dvojice tímov (názov ligy, napr. „Liga majstrov UEFA 26/27“);
`sport_unmapped` 233 = športy, ktoré scanner nepozná (bojové športy, bedminton, kriket, šípky…). Obe sú správne.

Hokejové detaily (`detail-hockey*`) sú LIVE zápasy: CDP zdroj ich nezverejňuje (INFO.live=False), mapovanie
overujú testy `test_recorded_counts` a `test_detail_semantics_uf406_uf412` (rovnaký kód platí pre PREMATCH detail).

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

Každé pravidlo má dôkaz zo záznamu v `mapping.RULES` (a v `Market.extra.semantics_evidence`):

| Natívny typ | Šport | Význam | Dôkaz |
|---|---|---|---|
| `uf:406` | hokej | víťaz vrátane predĺženia a nájazdov | ToolTip „Konečný výsledok - … vrátane predĺženia“ |
| `uf:412` | hokej | počet gólov vrátane predĺženia | rovnaký ToolTip + ParamLimit = názov |
| `uf:1` | hokej, basketbal | 1X2 riadny čas + dvojtip (rozdelené, dvojtip `<id>/double`) | tip X: v týchto športoch remíza vzniká len po riadnom čase; v hokeji navyše samostatný uf:406 s predĺžením v tom istom detaile |
| `uf:186` | tenis, volejbal, stolný tenis | víťaz zápasu | DUO 1/2 bez predpony úseku (úseky majú vlastné typy, napr. uf:443) v športe bez remízy |
| `uf:11` | hokej | stávka bez remízy, riadny čas | ToolTip „Ak udalosť skončí remízou, stávky sú anulované“ + remíza len po riadnom čase |
| `uf:18` | hokej | počet gólov riadny čas | bez ToolTip vedľa uf:412 s rovnakými čiarami a ToolTip predĺženia |

Overené orákulom: `test_legacy_equivalence_main_markets` – starý parser `providers/extension.parse_doxx`
vydá pre hokej 1X2 riadny čas a víťaza tenis/volejbal rovnaké ceny (≥ 250 porovnaných trhov).

**Neklasifikované:** futbal a hádzaná `uf:1` (remíza vzniká aj po predĺžení v pohári – záznam riadny čas
nedokazuje; starý parser futbal mapoval bez dôkazu), ostatné typy detailu (handicapy uf:14/uf:16, tímové
počty uf:19/uf:20, kombinácie, úseky…). Na futbal treba článok herného plánu DOXXbetu o riadnom hracom čase
(dokument v repozitári nie je; stiahnutie z doxxbet.sk je prevádzka voči stávkovke a čaká na súhlas).

## Neznáme, medzery a nepodporované

Živá kapacita/čerstvosť; trimDoxx vs. collect_all v produkcii; virtuálne športy 153 a Golden League;
outright menovateľ; LIVE vetva na CDP.

## Ako meranie zopakovať

`W/venv/bin/python -m surebet.ingestion evidence doxxbet` · `W/venv/bin/python -m surebet.bookmakers.doxxbet.tests`
