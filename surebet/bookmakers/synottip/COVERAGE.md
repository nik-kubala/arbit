## Zhrnutie

PREMATCH kontrakt je overený na piatich záznamoch (Wave 2B, 5. 12. 2026): historický futbalový
detail 17. 11. 2026 (Bodo Glimt – LASK Linz, `GetWebStandardEventExt`, 194 trhov / 754 kurzov, 100 trhov
so sémantikou z 21 futbalových typov) a štyri detaily produkčnej sondy 29. 11. 2026 (hokej, futbal,
basketbal, tenis – `probe_ext_*`, fixtures/README.md). Všetky trhy všetkých záznamov sú v kontrakte;
sémantiku nesú len pravidlá s písomným dôkazom vyhodnotenia (herný plán SYNOTtip 2026, č. 000347/2026) –
zhoda cien alebo názvov nie je dôkaz (rozhodnutie Wave 2B). Rozsah katalógu je zmeraný v produkcii 29. 11. 2026 (nižšie
a `VERIFICATION.md`): 24 športov, 1 365 zápasov, 99 918 trhov, 370 532 výberov, 450/450 ponúkaných typov
trhov, 1 351 zápasov s počtom trhov = `DetailCount`. Tabuľka nižšie je evidence z fixtures, nie z produkcie.

## Overené športy, súťaže, zápasy a trhy

| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
|---|---|---|---|---|---|---|---|---|
| prematch_ext_3925289.json.gz | 1 (0) | 1 | 1 | 194 | 110 | 754 (754) | 100 (21) | 1 / 100 / 331 |
| probe_ext_3906268.json.gz | 1 (0) | 1 | 1 | 74 | 34 | 202 (202) | 12 (4) | 1 / 12 / 25 |
| probe_ext_3966550.json.gz | 1 (0) | 1 | 1 | 72 | 54 | 185 (185) | 31 (13) | 1 / 31 / 65 |
| probe_ext_3990278.json.gz | 1 (0) | 1 | 1 | 65 | 29 | 141 (141) | 7 (3) | 1 / 7 / 15 |
| probe_ext_3993929.json.gz | 1 (0) | 1 | 1 | 12 | 12 | 28 (28) | 1 (1) | 1 / 1 / 2 |

### prematch_ext_3925289.json.gz

- Športy (natívny → scanner): `Futbal` → soccer
- Kľúče trhov v arbitráži: `totals` 19, `1h_totals` 9, `2h_totals` 9, `ah` 7, `1h_ah` 5, `2h_ah` 5, `eh` 5, `home_totals` 5, `1h_eh` 4, `away_totals` 4, `x:1h_h2h&h2h&totals` 4, `x:h2h&totals` 4, `2h_eh` 3, `away_2h_totals` 3, `home_1h_totals` 3, `home_2h_totals` 3, `x:1h_h2h&h2h&1h_totals` 3, `away_1h_totals` 2, `1h_h2h` 1, `2h_h2h` 1, `h2h` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 94
- Trhy bez sémantiky: 91 typov; najčastejšie (typ, počet, príklad – dôvod): `54` 4× (Dvojtip a počet gólov – kombinácia s dvojtipom – scanner dvojtip v súčine výsledkov neporovnáva), `118` 1× (Bodo Glimt vyhrá oba polčasy – typ trhu nie je overený), `163` 1× (Kedy bude strelený 1. gól (15 min. interval) – typ trhu nie je overený), `164` 1× (Kedy bude strelený 1. gól (10 min. interval) – typ trhu nie je overený), `165` 1× (10 minút - Výsledok od 1 do 10 – typ trhu nie je overený), `20` 1× (Dvojtip – dvojtip (10/12/02): herný plán SYNOTtip vyhodnotenie nedefinuje), `21` 1× (Stávka bez remízy – stávka bez remízy (1/2): herný plán menuje (čl. 8 písm. I.d), vyhodnotenie nedefinuje), `23` 1× (Víťazný rozdiel – typ trhu nie je overený), `2406` 1× (Výsledok 1. polčasu alebo výsledok zápasu – typ trhu nie je overený), `246` 1× (1. polčas - Dvojtip a obaja dajú gól – kombinácia s dvojtipom – scanner dvojtip v súčine výsledkov neporovnáva), `247` 1× (2. polčas - Výsledok a obaja dajú gól – typ trhu nie je overený), `248` 1× (2. polčas - Výsledok a počet gólov – typ trhu nie je overený)

### probe_ext_3906268.json.gz

- Športy (natívny → scanner): `Hokej` → icehockey
- Kľúče trhov v arbitráži: `rt_totals` 7, `rt_ah` 3, `h2h` 1, `h2h_regtime` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 62
- Trhy bez sémantiky: 30 typov; najčastejšie (typ, počet, príklad – dôvod): `27` 5× (Tím1 celkový počet gólov – typ trhu nie je overený), `28` 5× (Tím2 celkový počet gólov – typ trhu nie je overený), `102` 3× (Počet gólov (vrátane predĺženia a nájazdov) – počet gólov vrátane predĺženia a nájazdov: či sa nájazdový gól počíta do počtu HP nedoložuje), `105` 3× (1. tretina – výsledok tretiny: HP čl. 8 písm. I.d menuje len „1. polčas“ – tretina/štvrtina/set v texte nedoložené), `110` 3× (1. tretina - Obaja dajú gól – obaja dajú gól v tretine: HP vyhodnotenie nedefinuje (ako typ 36)), `112` 3× (1. tretina - Stávka bez remízy – stávka bez remízy v tretine: HP vyhodnotenie nedefinuje (ako typ 21)), `116` 3× (1. tretina - Nepár/Pár (počet gólov) – typ trhu nie je overený), `117` 3× (1. tretina - Dvojtip – dvojtip v tretine: HP vyhodnotenie nedefinuje (ako typ 20)), `430` 3× (1. tretina - Toronto Marlies počet gólov – počet gólov tímu v tretine: ako typ 105 (tretina nedoložená)), `431` 3× (1. tretina - Rochester Americans počet gólov – počet gólov tímu v tretine: ako typ 105 (tretina nedoložená)), `438` 3× (2. tretina - Toronto Marlies počet gólov – počet gólov tímu v tretine: ako typ 105 (tretina nedoložená)), `439` 3× (2. tretina - Rochester Americans počet gólov – počet gólov tímu v tretine: ako typ 105 (tretina nedoložená))

### probe_ext_3966550.json.gz

- Športy (natívny → scanner): `Futbal` → soccer
- Kľúče trhov v arbitráži: `totals` 7, `ah` 5, `1h_totals` 3, `2h_totals` 3, `away_totals` 3, `home_totals` 3, `1h_h2h` 1, `2h_h2h` 1, `away_1h_totals` 1, `away_2h_totals` 1, `h2h` 1, `home_1h_totals` 1, `home_2h_totals` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 41
- Trhy bez sémantiky: 41 typov; najčastejšie (typ, počet, príklad – dôvod): `118` 1× (Deportes Concepcion vyhrá oba polčasy – typ trhu nie je overený), `20` 1× (Dvojtip – dvojtip (10/12/02): herný plán SYNOTtip vyhodnotenie nedefinuje), `21` 1× (Stávka bez remízy – stávka bez remízy (1/2): herný plán menuje (čl. 8 písm. I.d), vyhodnotenie nedefinuje), `252` 1× (2. polčas - 1. gól – typ trhu nie je overený), `253` 1× (Deportes Concepcion zvíťazí alebo nad 2.5 gólu v zápase – typ trhu nie je overený), `254` 1× (Deportes Concepcion zvíťazí alebo pod 2.5 gólu v zápase – typ trhu nie je overený), `255` 1× (Remíza alebo nad 2.5 gólu v zápase – typ trhu nie je overený), `256` 1× (Remíza alebo pod 2.5 gólu v zápase – typ trhu nie je overený), `257` 1× (Universidad de Chile zvíťazí alebo nad 2.5 gólu v zápase – typ trhu nie je overený), `258` 1× (Universidad de Chile zvíťazí alebo pod 2.5 gólu v zápase – typ trhu nie je overený), `259` 1× (Deportes Concepcion zvíťazí alebo obaja dajú gól – typ trhu nie je overený), `260` 1× (Remíza alebo obaja dajú gól – typ trhu nie je overený)

### probe_ext_3990278.json.gz

- Športy (natívny → scanner): `Basketbal` → basketball
- Kľúče trhov v arbitráži: `pts_ah` 5, `h2h` 1, `h2h_regtime` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 58
- Trhy bez sémantiky: 26 typov; najčastejšie (typ, počet, príklad – dôvod): `183` 9× (Počet bodov (vrátane predĺženia) – počet bodov vrátane predĺženia: rozsah z názvu, ale klauzula HP o počítaní bodov predĺženia nedoložená), `184` 3× (SL Benfica B počet bodov (vrátane predĺženia) – počet bodov tímu vrátane predĺženia: ako typ 183), `185` 3× (SC Lusitania počet bodov (vrátane predĺženia) – počet bodov tímu vrátane predĺženia: ako typ 183), `189` 3× (1. štvrtina - Handicap – handicap štvrtiny: ako typ 187 (štvrtina nedoložená)), `194` 3× (1. štvrtina - SL Benfica B počet bodov – počet bodov tímu vo štvrtine: ako typ 187 (štvrtina nedoložená)), `195` 3× (1. štvrtina - SC Lusitania počet bodov – počet bodov tímu vo štvrtine: ako typ 187 (štvrtina nedoložená)), `243` 3× (1. štvrtina - Počet bodov – počet bodov štvrtiny: ako typ 187 (štvrtina nedoložená)), `68` 3× (1. polčas - Handicap – typ trhu nie je overený), `69` 3× (1. polčas - Počet bodov – typ trhu nie je overený), `70` 3× (1. polčas - Tím1 počet bodov – typ trhu nie je overený), `71` 3× (1. polčas - Tím2 počet bodov – typ trhu nie je overený), `85` 3× (2. polčas - Handicap – typ trhu nie je overený)

### probe_ext_3993929.json.gz

- Športy (natívny → scanner): `Tenis` → tennis
- Kľúče trhov v arbitráži: `h2h` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 11
- Trhy bez sémantiky: 11 typov; najčastejšie (typ, počet, príklad – dôvod): `10` 1× (Bataljin, Lawrence vyhrá set – typ trhu nie je overený), `11` 1× (Becerra Otarola, Ignacio Antonio vyhrá set – typ trhu nie je overený), `12` 1× (1. set a zápas – typ trhu nie je overený), `170` 1× (Bataljin, Lawrence počet gemov – počet gemov hráča: HP hráčske trhy nedefinuje), `171` 1× (Becerra Otarola, Ignacio Antonio počet gemov – počet gemov hráča: HP hráčske trhy nedefinuje), `174` 1× (Gemy - Nepár/Pár – typ trhu nie je overený), `3` 1× (Gemy - Handicap – gemy - handicap (tenis): klauzula HP o gemoch nedoložená), `350` 1× (Počet setov – počet setov: klauzula HP o setoch nedoložená), `4` 1× (Celkový počet gemov – celkový počet gemov (tenis): klauzula HP o gemoch nedoložená), `5` 1× (Presný výsledok – typ trhu nie je overený), `6` 1× (1. set - Víťaz – víťaz setu: HP čl. 8 písm. I.d menuje len polčas – set v texte nedoložený)

## Dôkazy úplnosti

PREMATCH: záznam má `DetailCount=194` a 194 trhov – detail zápasu je úplný. Produkcia 29. 11. 2026:
1 351 z 1 365 zápasov zo zoznamov má počet trhov = `DetailCount`; za 7 min 255/255 dávok zoznamov
(24 športov) ukončených s presným `UnpaginatedEventCount`. `UnpaginatedEventCount` ostáva hornou hranicou.

Stránkovanie zoznamu: zberač pýta `Top = synottip_page_size` (predvolene 100) a posúva `Skip` o počet
zápasov stránky, najviac `synottip_max_pages` (20) strán; brána skladá stránky podľa `(CategoryID, pass)`
a odstráni zápasy len z **ukončenej** dávky. Naživo: futbal ~780 zápasov = 8 strán po 100 (pri 200 mala stránka 6,7–7,3 MB a 2,6–3,6 s),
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
športov sa obnoví za ~45 s (27 požiadaviek, futbal 4 strany); snímok 23:5x: 1 349 zápasov, 1 349 so
stariem potvrdenia < 120 s. Detaily sú vypnuté. Výpadky naživo (gap, resync, silent) zatiaľ nebolo možné overiť.
Dôkazy offline: `test_cdp_source_accepts_detail_and_exports_batch`, `test_cdp_source_plan_and_resync`,
`test_cdp_source_prunes_finished_match_and_not_planned` (zápas začatý 6 h+ pred najnovším capture
zmizne z cache aj z plánu, delta nesie `removed`).

## Sémantika trhov

Klasifikované (podľa herného plánu SYNOTtip 2026, č. 000347/2026 a záznamu 17. 11. 2026): futbal 19
(Zápas 1/0/2, remíza „0“), 24 (handicap), 25 (celkový počet gólov), 27/28 (tímové gólové totals),
64 (1. polčas), 69 (góly 1. polčasu) a nové rodiny nižšie; hokej 19/24/25/100; basketbal 19/13/182;
hádzaná 19/24/25; tenis/volejbal/stolný tenis 2 (víťaz po setoch, 2-way). Celkovo 34 pravidiel
`(šport, typ)` – v zázname overených 21 futbalových typov / 100 trhov. Neklasifikované typy sa zbierajú bez porovnania, dôvod v `note` – v historickom
futbalovom zázname 91 typov, v sonde naprieč športmi desiatky ďalších (tabuľky vyššie).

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
- Iné športy – rozbor Wave 2B (5. 12. 2026) na sondových detailoch hokeja/futbalu/basketbalu/tenisu
  (`tests_wave2b_mapping`): NIČ nové sa neklasifikuje, lebo text herného plánu nie je k dispozícii
  a cenová konzistencia nie je dôkaz vyhodnotenia. Konkrétne zistenia na produkčných trhoch:
  - hokej tímové totals 27/28 (10 trhov v sonde): orientácia strán sa nezhoduje s futbalom – „Tím1/Tím2“
    v názve výsledku sedí na „Tím1“/„Tím2“ z názvu trhu, ale bez klauzuly HP o stranách tímových totals
    v hokeji nie je doložené, či je Tím1 domáci ako vo futbale → ostáva neoverené.
  - hokej 101/102 „vrátane predĺženia a nájazdov“: či sa nájazdový gól počíta do náskoku/počtu
    HP nedoložuje (Tipos ho oceňuje ako pol gólu – prenášať sa nedá).
  - hokej tretiny 105/107/108/109/113/114/115/430/431/438/439/441/442 a basketbal štvrtiny/polčasy
    187/189–195/243/244/245/427/2370/2372, tenis/volejbal/stolný tenis sety/gemy/body
    3/4/6/7/9/175/196/197/265/266/277/279/280/350: HP čl. 8 písm. I.d v zistenej podobe menuje
    výslovne len „1. polčas“ – či formulácia pokrýva tretiny/štvrtiny/sety a či sa do nich počíta
    nadstavenie/predĺženie, v texte nedoložené.
  - basketbal OT totals 183/184/185: rozsah (predĺženie) z názvu, ale klauzula HP o počítaní bodov
    predĺženia do súčtov nedoložená (E_OT sa používa len pre víťazov a handicap, nie pre totals).
  - dvojtip/stávka bez remízy v častiach 66/67/82/83/112/117/188 a BTTS v častiach 74/94/110:
    dedukcia „základný trh je neoverený ⇒ časť tiež“; dôvod v `KNOWN_UNMAPPED`.
  - kombinácie s BTTS 42/43/77/247/57: engine `combo_parts` nepozná časť „obaja dajú gól“;
    návrh pre lead (nie implementácia v adaptéri).
  - margin/rozpätie/presné počty 23/29/32/72/92: klauzula HP o intervalových trhoch nedoložená.
  - volejbal/hádzaná/stolný tenis: v sonde bez detailov – trhy existujúce len pre ne ostávajú
    zdedené z natívnej vetvy (hádzaná 19/24/25, volejbal/stolný tenis 2) s neovereným pokrytím.
  Združená natívna evidencia neklasifikovaných trhov ide cez `mapping.market_review_evidence` do
  zdieľanej Review Queue (kategória `market_classification`) – pripravené pre rozhodnutie operátora
  alebo doplnenie textu HP.
- Nové športy (29. 11. 2026): pravidlá marketov sa nepridávajú – settlement by nemal dôkaz.
  Pozri „Športy scannera: 8 z 24“ nižšie.

## Neznáme, medzery a nepodporované

- Plné zoznamy s GameIds: CDP automat číta športy 28, 31, 2, 41 (`tipos.mjs` SPORTS); záznam
  dokladá len kategóriu `28` = `Futbal` (uzol stromu kategórií v `GetWebStandardEventExt`), takže
  mapovanie ID 28 → futbal je overené, kým 31/2/41 (hokej/tenis/volejbal) a ostatné športy katalógu
  NEOVERENÉ – chýba čo i len jedna zaznamenaná odpoveď pre ne.
- Stránkovanie `GetWebStandardEvents` je implementované (Top/Skip/pass, dedup, koniec dávky), ale
  skutočná veľkosť stránky a počet zápasov športu naživo NEOVERENÉ; `UnpaginatedEventCount` je
  horná hranica. Ak stránky s deklarovaným počtom nesedia, zdroj hlási `complete=False`, `pending`
  a medzeru v `gaps` a nič neodstraňuje (fail closed).
- Strop `synottip_max_pages` (20) × `synottip_page_size` (100) = 2 000 zápasov na šport a dávku;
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
## Športy scannera: 8 z 24 (2026-11-30)

Scanner pozná len kľúče `ingestion/semantics.SPORTS`: `soccer`, `icehockey`, `basketball`, `handball`, `tennis`,
`tabletennis`, `volleyball` a `esports` (len víťaz zápasu). Žiadna iná stávkovka v balíku iný kľúč nepoužíva
(Fortuna má tých istých 8). Šport bez kľúča sa preto nedá zmapovať bez zmeny enginu (otázka návrhu, nie adaptéra);
jeho zápasy a trhy ostávajú v kontrakte so `sport=None` a bez `Semantics`.

`E-športy` (97) obsahuje skutočné e-športové zápasy (30. 11. 2026: 16 Counter-Strike, 4 Overwatch; Fortuna aj Niké
dávajú Counter-Strike pod `esports`), preto `esports` – bez `Semantics`, takže sa zatiaľ nepočíta do arbitráže.
Simulovaný `eBasketbal` (215, „NextGen eBasket“) ostáva bez športu.

| Natívna ID | Natívny názov | Zápasy (29. 11.) | Šport scannera |
|---|---|---|---|
| 28 | Futbal | 776 | soccer |
| 31 | Hokej | 93 | icehockey |
| 2 | Tenis | 76 | tennis |
| 5 | Basketbal | 74 | basketball |
| 54 | Hádzaná | 29 | handball |
| 41 | Volejbal | 16 | volleyball |
| 43 | Stolný tenis | 58 | tabletennis |
| 97 | E-športy | 20 | esports |
| 215 | eBasketbal | 6 | – (simulovaný) |
| 32, 45, 33, 85, 35, 44, 59, 30, 36, 52, 34, 53, 66, 42, 63 | Baseball, Americký futbal, Austrálsky futbal, Bandy, Box, Futsal, Golf, Kriket, MMA, Plochá dráha, Rugby, Snooker, Squash, Šípky, Vodné pólo | 1, 7, 9, 16, 56, 7, 6, 17, 17, 1, 5, 9, 20, 26, 4 | – (scanner nemá kľúč) |

Golf a Squash majú `AvailableGames=0`, žiada sa len hlavný typ zistený zo zápasov.

## Neúplné zápasy (11) a neukončené futbalové dávky (29. 11. 2026)

Futbal (28): okno 22:17–22:28 malo 10/12 úplných dávok. Príčina: ojedinelá HTTP 401 v strede stránkovania
(automat.log 22:07, 22:20, 22:30) preruší dávku – brána dostane len časť stránok a dávku neuzavrie; žiadny zápas
sa neodstráni (fail closed) a ďalšia dávka je úplná. Test `test-tipos.mjs` „401 v strede stránkovanej dávky“.

Jedenásť neúplných zápasov (Inspector + snímok, 29. 11. 2026) má spoločnú príčinu: `DetailCount` počíta aj typy
trhov, ktoré šport neohlasuje v `AvailableGames`, takže ich zoznam nežiada. Neúplné pozorovanie trhy neodstraňuje;
staršie trhy zápasu ostávajú so svojimi časmi a vypršia cez `max_age` (fail closed). Ani jeden zo zápasov nemá
šport scannera, do arbitráže teda nevstupujú.

| Zápas | Natívny šport | DetailCount / trhy v zápase | Príčina |
|---|---|---|---|
| 3906236 Cleveland Browns – Las Vegas Raiders | Americký futbal | 383 / 505 | zoznam vráti menej než 383 typov; zvyšok sú držané staršie trhy |
| 3908765 Tampa Bay Buccaneers – Carolina Panthers | Americký futbal | 363 / 373 | rovnako |
| 3915956 Los Angeles Rams – Kansas City Chiefs | Americký futbal | 103 / 102 | 1 typ mimo `AvailableGames` |
| 3490289, 3869761, 3888645, 3925183, 3922310, 3907944, 3800215, 3963194 | Box (8 zápasov) | 2 / 1 | `AvailableGames` prázdne, žiada sa len hlavný typ |


