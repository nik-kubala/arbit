# Nezávislé vyhodnotenie identity zápasov

Tento dokument je report k `python -m surebet.identity_evaluation` a
`python -m surebet.identity_evaluation_tests`. Hodnotí **overenú identitu** (aktívna cesta
`matcher.resolve_verified`) proti historickej ceste `matcher.merge_sources` na rovnakom vstupe.
Pravda sú natívne ID a ručne označená inštancia zápasu; výstup resolvera nie je label.

## Nezávislosť a zdroje

| Zdroj | Súbor | Pôvod a hranica |
|---|---|---|
| Zamrznutý korpus 30 prípadov | `surebet/fixtures/identity_evaluation/baseline_corpus_20261129.json` | Bajtová kópia labelov z `verified_identity_tests.py` v commite `2f2015ac` (`source_sha256=dfc2e8ed…20cdd7b`). Súbor má vlastný `sha256=bdf064d1…266e19`, ktorý test pripína; neskoršie úpravy živého testu menia len drift, nie orákulum. |
| Holdout | `surebet/fixtures/identity_evaluation/holdout_20261129.json` | 12 nových prípadov napísaných z požiadaviek `docs/verified-event-identity.md`, bez väzby na resolver, bootstrap, návrhy či produkčnú vzorku. `instance` = pravda, `expect.groups` = požadované povolenie, `expect.abstain` = zámerné zadržanie pravej dvojice. |
| Produkčný incident | `incident_oracle.json` + `fixtures/verified_identity/incident_20261128_replay.json` | Štyri natívne riadky (dve reálne udalosti) a členstvo overené v `surebet-scanner-evidence/nike-arbitrage-identity-20261128/REPORT.md` podľa natívnych ID. Replay telá majú `sha256=3ec1dc47…f44a4db7`; orákulum nestojí na externej kotve (iba participant/competition väzby). |

`--freeze` sa neexportuje: zamrznutý súbor je hotový artefakt s pevným SHA. Ak by sa mal
korpus obnoviť, musí sa vygenerovať z čistého commitu, nie z pracovného stromu s cudzími zmenami.

### Kotvy vs nezávislé labely

Externá kotva je **dôkaz**, nie pravda. Preto sa metriky delia:

- `independent` – prípady bez externej kotvy v dôkaze; labely sú len ručné mapovania účastníkov/súťaže.
- `anchored` – prípady, kde vstupe je registrovaný externý menný priestor a natívne `refs`
  (v zamrznutom korpuse `trusted_ref_shared`, `ref_conflict_same_names`, `ref_cross_instance_veto`).

Kotva sa nikdy nepočíta zároveň ako dôkaz aj ako gold. Kvalifikácia menného priestoru
(napr. `FortunaSK/prematch` z 23. 11.) môže rozšíriť **anchored** dôkaz; nemení labely ani
holdout. Produkčný incident je vedený mimo oboch skupín a jeho dôkaz neobsahuje externú kotvu.

## Metriky (dvojice natívnych ID)

`TP` = spoločná skupina dvoch ID, ktoré patria tej istej inštancii; `FP` = skupina naprieč
inštanciami (tvrdá chyba); `FN` = pravá dvojica bez spoločnej skupiny. `precision = TP/(TP+FP)`,
`recall = TP/(TP+FN)`. `expected` je recall voči kurátorským `expect_groups`; `abstain` počíta
každú nepotvrdenú pravú dvojicu s dôvodom. `legacy` je `merge_sources` na tom istom vstupe.

### Zamrznutý korpus 30 prípadov

| Cesta | TP | FP | FN | Precision | Recall | Expected | Abstencie |
|---|---:|---:|---:|---:|---:|---:|---:|
| `resolve_verified` predchodca `2f2015ac` | 14 | 0 | 15 | 1.000 | 0.483 | 14/14 = 1.000 | 15 |
| `resolve_verified` kandidát (iba členovia s vlastným spoločným dôkazom) | 15 | 0 | 14 | 1.000 | 0.517 | 14/14 = 1.000 | 14 |
| `merge_sources` (legacy, nezmenený) | 26 | 10 | 2 | 0.722 | 0.929 | — | — |

Na **29 prípadoch, ktoré vie spracovať aj legacy** (prípad `unknown_start` nemá legacy výsledok):
predchodca 14/0/14, integrovaný kandidát 15/0/13, legacy 26/10/2; `expected` 14/14 u oboch.
Rozdelenie predchodcu: `independent` 27 prípadov TP 13 / FP 0 / FN 12 (legacy 23/8/1);
`anchored` 3 prípady TP 1 / FP 0 / FN 3 (legacy 3/2/1). Pätnásť (predchodca) resp. štrnásť
(kandidát) FN sú zámerné straty (neoveriteľná alebo chýbajúca väzba), nie prehliadnuté zhody:
každá má dôvod.

| Prípad | Pravé dvojice | TP/FP/FN | Neistota | Dôvod zadržania |
|---|---:|---:|---:|---|
| prefix_neighbours | 0 | 0/0/0 | 1 | — |
| same_league_concurrent_swapped | 2 | 2/0/0 | 0 | — |
| alias_both_sides_verified | 1 | 1/0/0 | 0 | — |
| alias_one_sided_not_confirmed | 1 | 0/0/1 | 1 | identity_unverified_candidate |
| trusted_ref_shared | 1 | 1/0/0 | 0 | — |
| ref_conflict_same_names | 1 | 0/0/1 | 1 | identity_insufficient_or_competing |
| unexpected_source_ref_not_trusted | 1 | 0/0/1 | 1 | identity_insufficient_or_competing |
| ref_cross_instance_veto | 2 | 0/0/2 | 0 | identity_competing_or_conflicting_instance; identity_anchor_conflict |
| squad_class_u19 | 0 | 0/0/0 | 1 | — |
| squad_women_in_league | 0 | 0/0/0 | 1 | — |
| transitive_missing_third_evidence | 3 | 0/0/3 | 1 | identity_insufficient_or_competing |
| transitive_complete_cohort | 3 | 3/0/0 | 0 | — |
| unrelated_addition | 1 | 1/0/0 | 0 | — |
| pre_live_separation | 0 | 0/0/0 | 0 | — |
| live_same_score_group | 1 | 1/0/0 | 0 | — |
| live_same_score_different_participants | 0 | 0/0/0 | 0 | — |
| unknown_start | 1 | 0/0/1 | 0 | missing_or_naive_start (oba členy) |
| missing_identity_source | 1 | 0/0/1 | 0 | druhý člen bez identity_source |
| exact_names_without_context | 1 | 0/0/1 | 1 | identity_insufficient_or_competing |
| homonyms_same_verified_competition | 0 | 0/0/0 | 1 | — |
| operator_denied_pair | 1 | 0/0/1 | 0 | identity_override_conflict |
| reserves_b_team | 0 | 0/0/0 | 1 | — |
| transliteration_without_mapping | 1 | 0/0/1 | 1 | identity_unverified_candidate |
| transliteration_verified_mapping | 1 | 1/0/0 | 0 | — |
| tennis_doubles_order | 1 | 1/0/0 | 0 | — |
| repeat_same_names_other_day | 2 | 2/0/0 | 0 | — |
| low_margin_does_not_confirm | 1 | 0/0/1 | 1 | identity_insufficient_or_competing |
| esports_exact_and_other_team | 1 | 1/0/0 | 0 | — |
| external_ref_conflicting_country | 0 | 0/0/0 | 1 | — |
| competing_fixtures_same_start | 1 | 0/0/1 | 1 | identity_insufficient_or_competing |

Každý prípad má `coverage_complete=true` (každé natívne ID práve raz medzi potvrdenými)
a `orientation_errors=0`. Legacy na tom istom korpuse vytvoril 10 falošných hrán; kandidát 0.

Tabuľka riadkov je meranie commitu `2f2015ac` (predchodca). V integrovanom strome
sa potvrdí iba podskupina A+B s vlastným spoločným dôkazom, C zostáva mimo. Pribudne tak pravá
dvojica v `transitive_missing_third_evidence`: namerané TP 15 / FP 0 / FN 14, `expected` zostáva
14/14. Test preto vyžaduje `expected_fn=0`, `tp >= 14` a žiadne FP; zlepšenie je povolené a viditeľné.

### Holdout (nezávislé labely)

| Prípad | Pravé dvojice | TP/FP/FN | Dôvod zadržania |
|---|---:|---:|---|
| country_conflict_exact_participants | 0 | 0/0/0 | — (konflikt krajiny, žiadna pravá dvojica) |
| start_shifted_60s | 1 | 0/0/1 | identity_unverified_candidate (rôzna inštancia) |
| anchor_conflict_different_participants | 0 | 0/0/0 | — (spoločná kotva, nezlúčiteľní účastníci) |
| duplicate_native_same_book_instance | 3 | 0/0/3 | identity_insufficient_or_competing |
| proposal_not_promoted | 1 | 0/0/1 | identity_anchor_conflict; návrh vznikol, register bez zápisu |
| live_score_conflict | 1 | 0/0/1 | identity_insufficient_or_competing (skóre) |
| partial_cohort_c_unevidenced | 3 | 1/0/2 | A+B potvrdené, C bez spoločného dôkazu (rôzna inštancia) |
| cross_sport_same_names | 0 | 0/0/0 | — (šport je súčasť dôkazu) |
| wrong_stream_binding | 1 | 0/0/1 | identity_insufficient_or_competing (iný prúd) |
| same_names_other_day | 2 | 2/0/0 | — |
| swapped_side_arbitrage_native_leg_ids | 1 | 1/0/0 | — (orientácia `swapped`) |
| revoked_participant_binding | 1 | 1/0/0 | pred revokáciou; po revokácii skupina aj brána zlyhajú |

Súhrn kandidáta: TP 5 / FP 0 / FN 9, precision 1.000, recall 5/14 = 0.357,
`expected` 5/5 = 1.000; 9 abstinencií má dôvod. Legacy: TP 11 / FP 1 / FN 3.

Holdout bol zmeraný tým istým kódom na čistom `2f2015ac` (`TP 5 / FP 0 / FN 9`) a po integrácii
znovu spustený s identickým výsledkom; rozdiel je len v pôvodnom korpuse, v prípade s neutrálnym tretím členom.

## Príležitosti a publikačná brána

Príležitosť sa **neoznačuje za publikovateľnú** podľa toho, že nohy patria jednej inštancii.
`opportunity_facts` rozlišuje:

1. matematického kandidáta (`find_surebets` na potvrdených skupinách),
2. `identity_valid` – všetky nohy majú natívny zdroj, zápas, trh a výber a patria jednej
   inštancii (diagnostika, nie pravda o trhu),
3. `snapshot_valid` – offline `publication.validate` so zamrznutou snímkou dôkazu vráti `None`.
   Overuje skupinu a objekt kurzu v natívnej snímke, ale **nie** aktuálny stav zdroja ani
   `market_id`/`selection_id` z `trace` (audit #6),
4. `current_identity_verified` – iba `publication.validate_current` s reálnym `OddsStore`,
   tokenom spojitosti, per-leg kontrolou a `current_cohort`. Ani to nie je tvrdenie o vyrovnaní
   stávky, doručení tipu alebo akceptácii tiketu.

### Produkčný incident (4 natívne riadky = dve reálne udalosti, 8 poradí)

Štyri riadky sú dva reálne zápasy: Telford – South Shields a Oxford City – Southport,
každý raz z FortunaSK a raz z NikeSK. Pravda sú dve dvojice natívnych ID, nie štyri udalosti.

| Cesta | Tipy (8 behov) | Identity-valid | Cross-instance | Snapshot-valid |
|---|---:|---:|---:|---:|
| `resolve_verified` (predchodca aj kandidát) | 0 | 0 | 0 | 0 |
| `merge_sources` (legacy) | 16 | 0 | 16 | 0 |

`current_identity_verified` sa pre incident neuvádza: na jeho overenie by bol potrebný
aktuálny `OddsStore` s týmito prúdmi, ktorý zachovaná vzorka nemá.

Kandidát nespraví ani jednu skupinu naprieč inštanciami; každý legacy tip má
`publish_reason=identity_unverified`. Vo zachovanej produkčnej vzorke nie je **žiadna**
skutočná príležitosť v správnych skupinách (ceny 1,76–7,20 nedajú súčet 1/kurz < 1), preto sa
pre ňu neuvádza recall ani „pokrytie“: 0 labellovaných pravých príležitostí nie je odhad úplnosti.
Ide o vzorku dvoch udalostí (štyri natívne riadky), nie o populačnú chybovosť.

### Holdout kontrola s natívnymi ID nôh

Prípad `swapped_side_arbitrage_native_leg_ids`: dve knihy, Nike má prehodené strany.

- výsledná skupina má `orient[NikeSK]=swapped`;
- jediné kolo 1X2 (výhra 17,8 % po zaokrúhlení vkladov) má presne tri nohy:
  `NikeSK:sa-n1`/`N:arb:m:h2h`/`N:arb:s:away` (zlúčený `home`),
  `FortunaSK:sa-f1`/`F:arb:m:h2h`/`F:arb:s:draw`,
  `FortunaSK:sa-f1`/`F:arb:m:h2h`/`F:arb:s:away`;
- `legs_match` proti nezávislým labelom prejde; zámena `selection_id` zlyhá;
- `publication.validate` = `None` (offline `snapshot_valid`) a `identity_verified=True`; presné
  tri natívne (zápas, trh, výber) overuje `legs_match`, nie podreťazec kľúča;
- `validate_current` s reálnym `OddsStore` (vrátane tokenu spojitosti) a zamrznutým časom
  = `True` (`current_identity_verified=True`);
- po zmene hlavičky Nike po skene („oprava strán“) je stará skupina odmietnutá
  (`identity_group_unverified`) a `verify_event_group` zlyhá;
- novšia dávka v tom istom `OddsStore` zmení token spojitosti; `validate` ju odmietne ako
  `continuity_changed` (alebo `native_header`). To je kontrola spojitosti zdroja, **nie** dôkaz
  orientačného veta – ten drží `legs_match` a nezávislý label strán;
- po revokácii účastníckej väzby sa skupina nerozpozná a `verify_event_group` zlyhá.

## Audit pôvodných hodnotiacich predpokladov (skryté tautológie)

1. `verified_identity_tests._check` tvrdí `resolution.provisional == 0`. Aktívna cesta
   `resolve_verified` `provisional` nikdy nevytvára, takže tvrdenie nemôže zlyhať. Test to
   explicitne dokumentuje; provisional má zmysel len pre legacy `resolve`.
2. `_check` porovnáva `set(groups) == set(expect_groups)`. Po úprave `expect_groups` sa mení
   aj „expected recall“; strata pravej dvojice sa tým môže presunúť do vyzerajúcej abstencie.
   Preto sa skóre počíta z natívnych `instance` dvojíc a zamrznuté labely sú oddelené.
3. `incident_legacy_baseline.correct_groups` počíta skupinu bez krížovej hrany ako „správnu“,
   aj keď je neúplná (2 z 3 členov). Pair-level TP/FN to odhalí.
4. Pôvodná kontrola príležitostí (`opportunity_identity_control`) je syntetická „1/1“ s rovnakými
   cenami a bez natívnych ID trhu/výberu; nedokazuje vlastníctvo nohy. Tento report ju nahrádza
   labelmi `(book, fixture, market_id, selection_id, outcome)` a publikačnou bránou.
5. Pomôcka `_participant_bindings` odvodzuje testovacie väzby z mien a `side_keys`; labely
   a dôkaz sú v nej zdvojené. Holdout ich drží oddelene: `instance`/`expect` sú pravda,
   `bindings` sú samostatné testovacie dôkazy s pôvodom.
6. `publication._leg` s `current=None` overuje objekt kurzu v natívnej snímke a význam trhu,
   ale **nie** `market_id`/`selection_id` z `trace`; tie sa overujú až cez `validate_current`
   s aktuálnym stavom zdroja. Preto sa offline výsledok volá `snapshot_valid`, nie `actionable`;
   `current_identity_verified` je vyhradené pre reálny `OddsStore` a `current_cohort`.
7. Diakritika a poradie strán: `legs_match` porovnáva aj `outcome` v zlúčenej orientácii, takže
   správny kurz na zlej strane neprejde, hoci `(book, fixture, market, selection)` sedia.

## Opakovanie

```sh
# celý hodnotiaci report (tabuľky hore)
python -m surebet.identity_evaluation

# strojový JSON pre ďalšie spracovanie
python -m surebet.identity_evaluation --json /tmp/identity-evaluation.json

# samostatné testy: korpus, holdout, incident, publikačná brána, negatívne kontroly
python -m surebet.identity_evaluation_tests

# plná sada (teraz volá aj identity evaluation)
python -m surebet.tests
```

Overené na Pythone 3.15.1 (projektový `venv`) a 3.11.1: samostatné testy prešli na čistom
`2f2015ac` aj v integrovanom strome (1,07 s), plná sada na `2f2015ac` prešla (`85,50 s`).
Čísla sú deterministické pre zamrznutý `now` a bajtové fixtures. Beží iba offline: žiadne
požiadavky stávkovkám, žiadny Telegram, žiadne produkčné služby a žiadne tvrdenie o vyrovnaní
alebo odoslaní tipu.

## Hranice

- Holdout je **syntetické pokrytie požiadaviek**, nie odhad produkčnej chybovosti; prípady boli
  navrhnuté tak, aby zlyhali pri porušení pravidla, nie aby reprezentovali hustotu trhu.
- Incident má štyri zápasy a jednu udalosť; nedáva recall, precision ani frekvenciu na populácii.
- Zamrznutý korpus vyjadruje pôvodné kurátorské očakávania; jeho pravda sú natívne `instance`
  labely, nie dnešné rozhodnutia resolvera.
- Kvalifikácia externého menného priestoru (`FortunaSK/prematch`) mení dôkaz, nie gold;
  anchored pokrytie sa preto reportuje oddelene od nezávislých prípadov.
- V zdieľanom pracovnom strome môžu súbežné zmeny ingestion/registra zmeniť čísla; pred
  integráciou znovu spustiť oba príkazy a porovnať so zamrznutým SHA.
