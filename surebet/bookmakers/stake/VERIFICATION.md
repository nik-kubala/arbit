# Stake – správa o overení integrácie

Dátum: 24. 11. 2026 · Adaptér: `surebet/bookmakers/stake/` · Kontrakt: `surebet-odds/1`

## Rozsah a vstupy

Zadaná stávkovka: stake.com, prematch ponuka. Vstupom bol existujúci zberač
`tools/bet365-cdp/stake.mjs` (GraphQL v karte) a legacy provider `surebet/providers/stake.py`
(mapovanie trhov). Reálne dáta stake.com sa v tejto práci nezbierali (zákaz prevádzky na stake.com),
preto sú všetky záznamy vo `fixtures/prematch.json` syntetické a kopírujú presne tvar, ktorý zberač
posiela (`stake.mjs fixtures()`).

## Spôsob objavovania

Autonómne, z repozitára: čítal sa zberač `stake.mjs` (dotazy, `GROUPS`, `KEEP`, tvar uploadu), legacy
provider `stake.py` (tabuľky šablón a rolí) a kontrakt `surebet/ingestion/*`. Proti stake.com sa
neuskutočnila ani jedna požiadavka. Browser-assisted výskum nebol – karta stake.com sa neotvárala.
Nedalo sa preskúmať: skutočné tvary GraphQL odpovedí, reálne tempo a čerstvosť, správanie pri blokovaní.

## Spustené overenia

| Príkaz | Interpret | Výsledok (posledný riadok výstupu, návratový kód) |
|---|---|---|
| `python -m surebet.bookmakers.stake.tests` | 3.11 (venv) | `Stake adaptér: OK – 15 testov` (rc 0) |
| `python -m surebet.bookmakers.stake.tests` | 3.14 (venv314) | `Stake adaptér: OK – 15 testov` (rc 0) |
| `python -m surebet.tests` | 3.11 | `Všetky testy prešli ✅` (rc 0, 25. 11. 2026) |
| `python -m surebet.tests` | 3.14 | `Všetky testy prešli ✅` (rc 0, 25. 11. 2026) |
| `python -m surebet.cdp_gateway.e2e --chance` | 3.11 | `E2E OK`: `stake.mjs` (Chrome for Testing) proti syntetickému GraphQL mocku → brána → Inspector → scanner; 6 uploadov, 3 zápasy v exporte, 27 výberov s cenou, 1 zápas pre arbitráž (plán žiadal 1 turnaj) |
| `python -m surebet.ingestion evidence stake` | 3.11 | tabuľka 1 záznamu, 6 zápasov / 24 trhov / 52 výberov (rc 0) |
| `python .omp/skills/bookmaker-integration/scripts/check_integration.py stake --inspector .` | 3.11 | `OK: surebet/bookmakers/stake passes the integration gate (still required: python -m surebet.tests on 3.11 and 3.14, isolated demo)` (rc 0, 8,1 s) |
| `python .omp/skills/bookmaker-integration/scripts/check_inspector.py stake --inspector .` | 3.11 | `stake passes the Odds Inspector compatibility check (contract + inspector E2E)` |
| izolované demo (`README.md`) | – | NEPOUŽITÉ – adaptér nemá vlastný server, číta z CDP brány |

### Zmena 25. 11. 2026 – autonómna rotácia plných kurzov a stránkovanie `fixtureList`

Nové overenia (spustené v tejto zmene, offline, bez siete):

| Príkaz | Interpret | Výsledok |
|---|---|---|
| `python -m surebet.bookmakers.stake.tests` (venv 3.14 v `review/other-scrapers`) | 3.14 (2026-11-27) | `Stake adaptér: OK – 28 testov` (rc 0) – nové: `test_plan_sees_fixtures_from_full_pass_not_only_light_catalogue` (plán vidí aj zápasy len z `_full`; pred opravou prázdny plán). Pôvodný riadok s 21 testami (3.11) je z 25. 11. |
| `venv/bin/python -m surebet.bookmakers.stake.tests` | 3.11 | `Stake adaptér: OK – 21 testov` (rc 0); nové: `test_paginated_pass_merges_into_one_snapshot`, `test_partial_paginated_pass_never_removes`, `test_paginated_light_pass_merges_catalogue`, `test_paginated_metadata_must_be_sane`, `test_paginated_pass_end_to_end_arbitrage` |
| `venv314/bin/python -m surebet.bookmakers.stake.tests` | 3.14 | `Stake adaptér: OK – 21 testov` (rc 0) |
| `node tools/bet365-cdp/test-flush.mjs` | node 22 | `test-flush.mjs: OK` (rc 0) – staré správanie zberača v zásobníku/flushi nezmenené |
| `node --check tools/bet365-cdp/stake.mjs` + `node --check tools/bet365-cdp/test-stake.mjs` | node 22 | syntakticky OK (rc 0) |
| `node tools/bet365-cdp/test-stake.mjs` | node 22 | `stake: všetky testy prešli ✅` (rc 0) – rotácia bez plánu, strop `stake_full_batch` za okno `stake_all_sec`, `offset` stránky, strop `stake_pages`, dnešný tvar odovzdávky pre panel; test 7 (plný prechod = obnova katalógu, ľahký zoznam sa nečíta znova), test 8 (rotácia sa pri 169 turnajoch a tempe 1/s dostane na rad aj pri stále splatnom ľahkom zozname, tempo ≤ 1/s), test 9 (rotácia obchádza turnaje z plánu), test 10 (plný zoznam turnajov = priznané odrezanie `disc_capped`) a test 11 (poradie vybraných jobov nižšej triedy `L,R,L,R…`; pred opravou `R,R,R…`) |
| `venv/bin/python .omp/skills/bookmaker-integration/scripts/check_integration.py stake --inspector .` | 3.11 | `OK: surebet/bookmakers/stake passes the integration gate` (rc 0, 8,0 s) |

Syntetické je všetko: stránky GraphQL odpovedí v node teste aj v `fixtures/prematch.json`; žiadna
požiadavka na stake.com neprebehla. Celý `python -m surebet.tests` aj bránový E2E (Chrome + mock) spúšťa vedúci
vetvy – v tejto zmene sa nespúšťali.

### Zmena 26. 11. 2026 – audit pokrytia, fail-closed špecifikátory, dôkaz po riadkoch

Žiadne nové pravidlo trhu sa nepridalo: v repozitári nie je ani jeden záznam reálnej odpovede stake.com
(`fixtures/prematch.json` je syntetický, `fixtures/README.md`) a legacy `market_of` ani kolegový archív
nie sú dôkaz o význame šablóny (`.omp/skills/bookmaker-integration/references/semantics.md`). Zmeny sú
preto fail-closed a evidenčné:

- `mapping.UNKNOWN_SPEC` – trh, ktorého špecifikátory nie sú presne tie doložené (`total`/`hcp` podľa
  pravidla, `setnr=1`), ostáva bez významu (`semantics=None`), zozbieraný a viditeľný v Inšpektorovi.
- `mapping._E` nesie presný odkaz `legacy: surebet/providers/stake.py:89-142 … unverified` a putuje do
  `Market.extra["evidence"]`.
- Ekvivalenčný test s legacy orákulom (`test_mapping_is_equivalent_to_the_legacy_oracle`): na každom
  zaznamenanom trhu musí nové mapovanie dať ten istý kľúč a tie isté roly ako `market_of`; nové pravidlá
  smú byť len prísnejšie.
- COVERAGE.md „Sémantika trhov“ má dôkaz po riadkoch; INTEGRATION.md dopĺňa riadky `Market.status` a
  `Fixture.home/away` (odkiaľ je `OPEN` a poradie domáci/hostia) a chýbajúci settlement profil.

| Príkaz | Interpret | Výsledok (posledný riadok, rc) |
|---|---|---|
| `venv/bin/python -m surebet.bookmakers.stake.tests` | 3.11 | `Stake adaptér: OK – 26 testov` (rc 0); nové: `test_mapping_is_equivalent_to_the_legacy_oracle`, `test_mapping_refuses_undocumented_specifiers`, `test_rules_cover_exactly_the_collectors_template_table`, `test_overtime_regulation_and_scope_lookalikes_never_share_a_key` |
| `venv314/bin/python -m surebet.bookmakers.stake.tests` | 3.14 | `Stake adaptér: OK – 26 testov` (rc 0) |
| `venv/bin/python -m surebet.ingestion evidence stake` | 3.11 | tabuľka 1 záznamu: 6 zápasov / 24 trhov / 52 výberov, 21 s významom, do arbitráže 4 / 21 / 46 (rc 0) – počty sa zmenou nezmenili, žiadny zaznamenaný trh nemá nedoložený špecifikátor |
| `venv/bin/python .omp/skills/bookmaker-integration/scripts/check_integration.py stake --inspector .` | 3.11 | `OK: surebet/bookmakers/stake passes the integration gate` (rc 0, 7,9 s; `evidence rows: 1, stale: 0`, `inspector: contract + inspector E2E`) |

Bez siete a bez behu proti stake.com; `python -m surebet.tests` (celý) spúšťa vedúci vetvy.

## Pokrytie

| Oblasť | Verdikt | Dôkaz, rozsah a medzery |
|---|---|---|
| Natívna prevádzková pripravenosť | NEPOUŽITÉ | stake.com nemá doložené verejné API pre ponuku; legacy cesta je GraphQL v karte. Dôkaz: `stake.mjs`, `surebet/providers/stake.py`. |
| Browser-dependent prevádzková pripravenosť | NEOVERENÉ | Zberač `stake.mjs` bežal iba proti localhost mocku so syntetickými odpoveďami (`surebet.cdp_gateway.e2e`); beh proti reálnemu stake.com chýba. |
| Offline implementačná správnosť | OVERENÉ | 21 testov (`python -m surebet.bookmakers.stake.tests`, rc 0; 25. 11. 2026) + `check_inspector.py` E2E + mock E2E: bezstratový prenos, delty, medzery, snapshot, náhrada stavu turnaja plným snapshotom, pozastavené trhy mimo arbitráže. |
| Reálny PREMATCH zber | NEOVERENÉ | Žiadne dáta zo stake.com; všetky záznamy sú syntetické. |
| Reálny LIVE zber | NEPOUŽITÉ | `INFO.live=False`, zberač je prematch automat. |
| Komplexné pokrytie dostupnej ponuky | NEOVERENÉ | Capy zberača (4 športy, `KEEP` šablóny, stránkovanie po 50 s krokom `stake_pages`, 6 MB odpoveď), obnova mimo plánu `ceil(M / stake_full_batch) × stake_all_sec` (M = turnaje mimo plánu), obnova z plánu `stake_full_sec` len do stropu tempa (simulácia pri `stake_rps` 1: 20 turnajov v pláne → 40 s); žiadny menovateľ z reálnej ponuky. |
| Zostávajúce neoverené správanie | tvary GraphQL odpovedí, či `slugTournament.fixtureList(type, limit, offset)` prijíma `offset`, reálne tempo/čerstvosť, reálny počet turnajov (N) pre rotáciu, správanie pri 401/403/429, vyhodnotenie šablón mimo legacy tabuľky | Overiť behom automatu s otvorenou kartou stake.com a uložením odpovedí do `fixtures/`; potom `python -m surebet.ingestion evidence stake` a porovnanie s legacy `stake.py`. |

## Kompatibilita s inšpektorom kurzov

`python .omp/skills/bookmaker-integration/scripts/check_inspector.py stake --inspector .` →
`note: prematch: 6 fixtures, 24 markets (3 unclassified) lossless over /odds/v1`,
`note: contract: no-op delta empty, duplicate/out-of-order ignored, gap -> unusable -> snapshot, restart -> snapshot,
suspended/unusable excluded from arbitrage`, verdikt OK (rc 0).

Kontrolný zoznam:

- Identita a rodina (`Stake`/`Stake`) – overené, žiadny iný adaptér ju nepoužíva.
- PREMATCH režim – overený na 6 syntetických zápasoch; LIVE nepodporované (`INFO.live=False`), v
  inšpektorovi sa nezobrazí.
- Bezstratový prenos všetkých trhov a výberov cez `/odds/v1` – overené (`_plain` porovnanie všetkých polí
  vrátane `extra`).
- Delta, duplicita, správa mimo poradia, medzera → nepoužiteľný zdroj → snapshot, reštart → snapshot –
  overené offline.
- Pozastavený trh a `Health.usable=False` sa do arbitráže nedostanú – overené.
- Reálny beh inšpektora proti živému zdroju – NEOVERENÉ (žiadny reálny Stake zdroj neexistuje).

## Neoverené predpoklady

- Tvar GraphQL odpovedí (`slugTournament.fixtureList`, `group.templates`, `specifiers`) – vychádza len zo
  zberača; zmena na strane stake.com sa prejaví prázdnym zoznamom.
- Význam šablón 202 (len `setnr=1`), 60 (1. polčas), 19/20 (tímové totals), 16/410/188 (čiara patrí
  domácim) – prevzaté z legacy providera (`stake.py:89-142`), vlastné pravidlá stake.com NEOVERENÉ.
  Skrátené telo zberača nemá mená výberov, takže čiara ani strana tímu sa z dát overiť nedajú.
- `max_age=120 s` a cyklus 20 s – z legacy konfigurácie, nie z merania.
- Zhoda turnajov s peerom cez normalizované mená a ±3 h – heuristika z legacy `targets()`; reálne
  správanie na živých menách NEOVERENÉ.
- Stabilita slugu zápasu medzi ľahkým a plným čítaním – predpoklad z tvaru `f.slug`.
- Vyhodnotenie (settlement) nemá pre Stake profil: `docs/settlement-profiles.md` ho neuvádza, preto je
  každý pár so Stake `unverified` a nič sa nevynucuje. Chýbajúci dôkaz: riadky pravidiel stake.com
  (riadny čas vs. predĺženie, skreč v tenise, odloženie, push) uložené v repozitári.
- Overené *je* (oproti minulému auditu): `Market.status=OPEN` nie je predpoklad adaptéra – zberač
  posiela len trhy `active` so všetkými aktívnymi výbermi a kurzom > 1 (`stake.mjs:56`); poradie
  domáci/hostia určuje `teams{qualifier}` (`stake.mjs:47`), nie poradie v zozname.

## Obmedzenia a zostávajúca práca

Integrácia **nie je pripravená na ostrú prevádzku**: chýba reálny beh proti stake.com (zákaz v tejto
úlohe) a tým aj dôkaz, že zberač naozaj dostane ponuku a že mapovanie sedí na živé dáta.

Ďalšie kroky: (1) spustiť prematch automat s otvorenou kartou stake.com a uložiť **surové** odpovede
(aj s `templates{name}` a `outcomes{name}`, nielen skrátené telo – práve mená sú dôkaz) do `fixtures/`,
(2) `python -m surebet.ingestion evidence stake` a porovnať počty s legacy `stake.py`, (3) zmerať reálne
intervaly a čerstvosť, (4) overiť plán turnajov proti reálnym menám tímov, (5) zvážiť rozšírenie
`KEEP`/`GROUPS` podľa toho, čo scanner potrebuje, (6) z textu pravidiel stake.com doplniť settlement
profil.
