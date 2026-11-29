# Synottip – pokrytie

Posledné meranie: 2026-11-26 · zdroj čísel: záznamy vo fixtures

## Zhrnutie

PREMATCH kontrakt je overený na jednom historickom zázname (Bodo Glimt – LASK Linz, detail
`GetWebStandardEventExt`, 194 trhov / 754 kurzov): všetky trhy sú v kontrakte, 100 z nich nesie
doloženú sémantiku (21 pravidiel futbalu). Rozsah katalógu je zmeraný v produkcii 29. 11. 2026 (nižšie
a `VERIFICATION.md`): 24 športov, 1 365 zápasov, 99 918 trhov, 370 532 výberov, 450/450 ponúkaných typov
trhov, 1 351 zápasov s počtom trhov = `DetailCount`. Tabuľka nižšie je evidence z fixtures, nie z produkcie.

## Overené športy, súťaže, zápasy a trhy

| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
|---|---|---|---|---|---|---|---|---|
| prematch_ext_3925289.json.gz | 1 (0) | 1 | 1 | 194 | 110 | 754 (754) | 100 (21) | 1 / 100 / 331 |

### prematch_ext_3925289.json.gz

- Športy (natívny → scanner): `Futbal` → soccer
- Kľúče trhov v arbitráži: `totals` 19, `1h_totals` 9, `2h_totals` 9, `ah` 7, `1h_ah` 5, `2h_ah` 5, `eh` 5, `home_totals` 5, `1h_eh` 4, `away_totals` 4, `x:1h_h2h&h2h&totals` 4, `x:h2h&totals` 4, `2h_eh` 3, `away_2h_totals` 3, `home_1h_totals` 3, `home_2h_totals` 3, `x:1h_h2h&h2h&1h_totals` 3, `away_1h_totals` 2, `1h_h2h` 1, `2h_h2h` 1, `h2h` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 94
- Trhy bez sémantiky: 91 typov; najčastejšie (typ, počet, príklad – dôvod): `54` 4× (Dvojtip a počet gólov – kombinácia s dvojtipom – scanner dvojtip v súčine výsledkov neporovnáva), `118` 1× (Bodo Glimt vyhrá oba polčasy – typ trhu nie je overený), `163` 1× (Kedy bude strelený 1. gól (15 min. interval) – typ trhu nie je overený), `164` 1× (Kedy bude strelený 1. gól (10 min. interval) – typ trhu nie je overený), `165` 1× (10 minút - Výsledok od 1 do 10 – typ trhu nie je overený), `20` 1× (Dvojtip – dvojtip (10/12/02): herný plán SYNOTtip vyhodnotenie nedefinuje), `21` 1× (Stávka bez remízy – stávka bez remízy (1/2): herný plán menuje (čl. 8 písm. I.d), vyhodnotenie nedefinuje), `23` 1× (Víťazný rozdiel – typ trhu nie je overený), `2406` 1× (Výsledok 1. polčasu alebo výsledok zápasu – typ trhu nie je overený), `246` 1× (1. polčas - Dvojtip a obaja dajú gól – kombinácia s dvojtipom – scanner dvojtip v súčine výsledkov neporovnáva), `247` 1× (2. polčas - Výsledok a obaja dajú gól – typ trhu nie je overený), `248` 1× (2. polčas - Výsledok a počet gólov – typ trhu nie je overený)

## Dôkazy úplnosti

PREMATCH: záznam má `DetailCount=194` a 194 trhov – detail zápasu je úplný. Produkcia 29. 11. 2026:
1 351 z 1 365 zápasov zo zoznamov má počet trhov = `DetailCount`; za 7 min 255/255 dávok zoznamov
(24 športov) ukončených s presným `UnpaginatedEventCount`. `UnpaginatedEventCount` ostáva hornou hranicou.

Stránkovanie zoznamu: zberač pýta `Top = synottip_page_size` (predvolene 200) a posúva `Skip` o počet
zápasov stránky, najviac `synottip_max_pages` (20) strán; brána skladá stránky podľa `(CategoryID, pass)`
a odstráni zápasy len z **ukončenej** dávky. Naživo: futbal ~780 zápasov = 4 strany (odhad ~6,6 MB na stránku z 16,5 MB / 500 zápasov),
ostatné športy 1 strana. Offline testy `test_cdp_source_paged_*` (SYNTETICKÉ stránky) – dedup, diera
v `Skip`, strop strán, kratšia stránka vs. deklarovaný počet.

Športy a typy trhov (produkcia, 2026-11-29): športy z katalógu `GetWebStandardCategories` (prvá úroveň
s podkategóriami; 24 bez LIVE), `GameIds = GAME_IDS ∪ AvailableGames ∪ hlavné typy` (hlavný typ = typ v
zápasoch, ktorý filter `AvailableGames` nemá, napr. 19, 2, 13, 281). Syntetické „Zápasy“ 18446744073709551517
server v `GameIds` odmietne (HTTP 400), preto ho zberač vynechá a brána id mimo `1..2**31-1` zamietne
(`bad_game_ids`). Živý dôkaz: sonda 923 zápasov – každý presne `DetailCount` trhov, detail zápasu = zoznam
(`surebet-scanner-evidence/synottip-coverage-20261129/probe1`). Testy: `test-tipos.mjs` (katalóg, hlavné
typy, GameIds), `test_cdp_source_scoped_games_and_available`, `test_classify_supported_sports`.

Štruktúra trhov (2026-11-29): zápas je úplný, keď počet trhov = `DetailCount` (zoznam aj detail); úplné
pozorovanie nahrádza množinu trhov (stiahnutý trh zmizne), neúplné skladá (zhodné obnoví, ostatné drží
s pôvodnými časmi a `confirmed_at`). Dávka je úplná len pri presnom počte deklarovaných zápasov a staršia
dávka nesmie odstrániť novšie pozorovanie. Testy: `test_cdp_source_full_list_proves_complete_and_replaces_markets`,
`test_cdp_source_list_never_drops_detail_markets`, `test_cdp_source_exact_closing_count_and_stale_pass`,
`test_cdp_source_running_pass_keeps_last_complete_coverage`.

## Dostupné verzus zbierané

Záznam obsahuje 110 typov trhov; sémantiku nesie 100 trhov (21 typov: 19, 22, 24, 25, 27, 28, 44,
64, 68, 69, 70, 71, 81, 85, 89, 90, 91, 169, 484, 485, 487 – futbal, remíza „0“). Ostatné typy sa
zbierajú bez sémantiky, dôvod je v `note`; `mapping.KNOWN_UNMAPPED` pomenúva trvalé dôvody
(dvojtip 20 a kombinácie s ním 53/54/66/82/246/249/482/483, stávka bez remízy 21, obaja dajú gól 36,
presný výsledok 45, Safebet 2629, karty 443/445/2465, rohy 209/211/212, bez stávky na tím 478/479).

## PREMATCH a LIVE

PREMATCH: overený záznamom aj produkciou (vyššie). LIVE: nezbiera sa (`info.live=False`); pôvodný natívny
LIVE hub (`feat/synottip-ingestion`, `live_hub.py`) zostáva na vetve, v tomto W nefunguje.

## Čerstvosť a obnova

`confirmed_at = captured_at` (CDP fetch), `max_age = 360 s` (natívna vetva: 2 × 180 s
`SYNOTTIP_CYCLE_SEC`). Zoznamy idú nepretržite pri tempe regulátora; produkcia 29. 11. 2026: každý z 24
športov sa obnoví za ~45 s (27 požiadaviek, futbal 4 strany), 51 088 trhov mladších ako 30 s, 48 781 do
120 s, 22 vypršaných. Detaily sú vypnuté. Výpadky naživo (gap, resync, silent) zatiaľ nebolo možné overiť.
Dôkazy offline: `test_cdp_source_accepts_detail_and_exports_batch`, `test_cdp_source_plan_and_resync`,
`test_cdp_source_prunes_finished_match_and_not_planned` (zápas začatý 6 h+ pred najnovším capture
zmizne z cache aj z plánu, delta nesie `removed`).

## Sémantika trhov

Klasifikované (podľa herného plánu SYNOTtip 2026, č. 000347/2026 a záznamu 17. 11. 2026): futbal 19
(Zápas 1/0/2, remíza „0“), 24 (handicap), 25 (celkový počet gólov), 27/28 (tímové gólové totals),
64 (1. polčas), 69 (góly 1. polčasu) a nové rodiny nižšie; hokej 19/24/25/100; basketbal 19/13/182;
hádzaná 19/24/25; tenis/volejbal/stolný tenis 2 (víťaz po setoch, 2-way). Celkovo 34 pravidiel
`(šport, typ)` – v zázname overených 21 futbalových typov / 100 trhov. Neklasifikovaných ostáva
91 typov (najmä neoverené) – zbierané však bez porovnania, dôvod v `note`.

Nové futbalové rodiny (2026-11-26), každá s dôkazom v `mapping.py` (`evidence` stĺpec pravidla)
a s testom; čísla sú z tohto záznamu, nie z legacy kódu:

| typ | význam (kľúč scannera) | dôkaz |
|---|---|---|
| 22, 169, 487 | trojcestný (európsky) handicap `eh_*`, `1h_eh_*`, `2h_eh_*`; čiara domácich = a − b z názvu typu („Handicap 0:1“ = −1), remíza = nerozhodný stav po čiare | HP 2026 čl. 14.16 (náskok z názvu sa pripočítava); implied „domáci + remíza/2“ sedí s dvojcestným handicapom 24/68/85 na tej istej čiare na ≤ 5 p. b. (4 trhy), opačné znamienko b − a nesedí o 31,6–60,3 p. b. (4 trhy); test `test_eu_handicap_line_and_price_coherence` |
| 68, 85 | dvojcestný handicap 1. a 2. polčasu `1h_ah_*`, `2h_ah_*` | HP 14.16 + natívny typ a presný názov typu („1./2. polčas - Handicap“); test `test_half_period_markets_never_get_the_match_key` |
| 89 | góly 2. polčasu `2h_totals_*` (9 čiar) | HP čl. 8 písm. I.d (dielčia časť zápasu) + samostatný typ vedľa zápasového 25 s inými kurzami (2.5: 1.48/2.46 vs 1.29/3.49) |
| 81 | víťaz 2. polčasu `2h_h2h` | to isté ako 89 vedľa 19; 1. polčas 64 už doložený |
| 70, 71, 90, 91 | góly tímu v 1./2. polčase `home_1h_totals_*`, `away_1h_totals_*`, `home_2h_totals_*`, `away_2h_totals_*` | obdobie ako 89; „Tím1/Tím2“ sú tie isté strany ako v 27/28 – kurz „Nad (0.5)“ Tím1 < Tím2 v zápase (1.05 vs 1.28), v 1. polčase (1.37 vs 2.02) aj v 2. polčase (1.27 vs 1.74) |
| 44 | `x:h2h&totals_*` (1X2 × počet gólov, 4 čiary) | výsledky trhu = tokeny už doložených 19 a 25; marginály implied pravdepodobností sedia s 19 (≤ 2,3 p. b.) aj s 25 na tej istej čiare (≤ 1,3 p. b.); test `test_combo_markets_decompose_into_proven_parts` |
| 484, 485 | `x:1h_h2h&h2h&totals_*`, `x:1h_h2h&h2h&1h_totals_*` (polčas/zápas + góly) | marginály sedia s 64 (≤ 2,0 p. b.) a s 25/69 (≤ 2,0 p. b.); ponúkaná sada výsledkov = presne dosiahnuteľné kombinácie (484 pri 1.5 = 14, 2.5 = 16, 485 pri 0.5 = 12) – nezávislý výpočet `markets.combo_outcomes` na tom istom kľúči dá tú istú sadu |

Vedome neklasifikované (dôvod v `KNOWN_UNMAPPED`, nie „neoverené“): kombinácie s dvojtipom
53/54/66/82/246/249/482/483 (dvojtip sám nemá doložené vyhodnotenie a súčin výsledkov ho nepozná),
presný výsledok 45, Safebet 2629, karty 443/445/2465, rohy 209/211/212, bez stávky na tím 478/479.

### Medzery sémantiky (čo chýba a odkiaľ)

- 36 obaja dajú gól + kombinácie s BTTS (42/43/77/247): chýba veta herného plánu o vyhodnotení
  „obaja dajú gól“ (zdroj: HP 2026, kapitola o trhoch) – bez nej sa BTTS neklasifikuje ani v súčine.
- 20 dvojtip, 21 stávka bez remízy, 66/67/82/83 polčasové varianty: chýba klauzula HP o dvojtipe
  a o vrátení vkladu pri remíze.
- 23 víťazný rozdiel, 29/30/31/32/72/92 presný a rozpätý počet gólov: chýba klauzula HP
  o intervalových trhoch (a cenová konzistencia intervalov, ktorú treba zmerať na viac zápasoch).
- 46 „1. polčas / zápas“, 2406 „Výsledok 1. polčasu alebo výsledok zápasu“, 481/486/78 presné skóre
  v kombinácii: engine ich dnes nepozná (`markets.combo_parts` nemá časť „presné skóre“) – návrh
  pre lead, nie implementácia v adaptéri.
- 47/48/49/50/51/52/57/60/61/62/63/118 „oba polčasy“: potrebuje novú slovnú zásobu (dve obdobia
  v jednom trhu).
- Iné športy (hokej, basketbal, tenis, volejbal, hádzaná, stolný tenis): v zázname nie je ani jeden
  trh, takže pravidlá pre ne ostávajú zdedené z natívnej vetvy (19/24/25/100/13/182/2) a ich
  pokrytie je NEOVERENÉ. Chýba záznam detailu zápasu každého športu (GetWebStandardEventExt).

## Neznáme, medzery a nepodporované

- Plné zoznamy s GameIds: CDP automat číta športy 28, 31, 2, 41 (`tipos.mjs` SPORTS); záznam
  dokladá len kategóriu `28` = `Futbal` (uzol stromu kategórií v `GetWebStandardEventExt`), takže
  mapovanie ID 28 → futbal je overené, kým 31/2/41 (hokej/tenis/volejbal) a ostatné športy katalógu
  NEOVERENÉ – chýba čo i len jedna zaznamenaná odpoveď pre ne.
- Stránkovanie `GetWebStandardEvents` je implementované (Top/Skip/pass, dedup, koniec dávky), ale
  skutočná veľkosť stránky a počet zápasov športu naživo NEOVERENÉ; `UnpaginatedEventCount` je
  horná hranica. Ak stránky s deklarovaným počtom nesedia, zdroj hlási `complete=False`, `pending`
  a medzeru v `gaps` a nič neodstraňuje (fail closed).
- Strop `synottip_max_pages` (6) × `synottip_page_size` (500) = 3 000 zápasov na šport a dávku;
  väčší katalóg sa nedovezie a prejaví sa ako neukončená dávka (medzera v `gaps`), nie ako tiché
  chýbajúce zápasy.
- Proporcie zoznam vs. detail: plné GameIds nahradzujú detaily, takže `DetailCount` denníkovky
  nie je dostupný pre každý zápas; `complete=False` u zoznamových zápasov je možné.
- Synottip vs. Tipos identita: rôzne stávkovky, zdieľaný systém – most ich nikdy nespája;
  overené offline (host `synottip.sk` vs. `etipos.sk`).

## Ako meranie zopakovať

```sh
W/venv/bin/python -m surebet.ingestion evidence synottip
W/venv/bin/python -m surebet.bookmakers.synottip.tests
```
