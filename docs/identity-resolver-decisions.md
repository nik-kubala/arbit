# Rozhodnutia resolvera overenej identity

Stav k základu `2f2015ac` (vetva `feat/identity-evidence-incremental`). Tento dokument
vysvetľuje, čo resolver autorizuje, ktoré zámerné miss zostávajú a prečo. Očakávania
testov sú literálne a nezávislé od resolvera; Evaluation ich skóruje zvlášť proti ručne
označeným inštanciám (`surebet/fixtures/identity_evaluation/`).

## Architektúra

1. **Hlavička → `FixtureEvidence`** (`identity.fixture_evidence`). Číta len natívnu
   hlavičku: presný zdroj `(bookmaker, source)`, šport, fázu, presný čas, obe strany po
   registrových väzbách (meno / pár / overené participant ID), triedu tímu, overenú
   súťaž, deklarované externé ID a dôveryhodné kotvy. `instance` je
   `(sport, live, presný_start, zoradené_strany_s_triedou)`; `contexts` sú spoločné
   dôkazy (kotva alebo overená súťaž, len ak sú obe strany mapované).
2. **Kandidatúra** (`_verified_candidates`). Inštancie sú presné bloky; kotvy sú
   globálny index konfliktov; neoveriteľné hlavičky a rozporné participant-ID možnosti
   (`identity.conflicting_instances`) blokujú len svoje presné inštancie. Fuzzy
   predpony sú výhradne diagnostika.
3. **Autorizácia skupiny** (`_cohort_evidence`, `resolve_verified`). Skupina musí mať
   práve jedného člena na knihu, kompatibilné tvrdenia (orientácia, krajina súťaže,
   menný priestor refs, najviac jedna overená súťaž, LIVE skóre) a neprázdny prienik
   `contexts` všetkých členov, ktorí dôkaz prinášajú. Člen bez dôkazu sa **nikdy**
   nezlučuje, ale jeho tvrdenia sa kontrolujú; člen s dôkazom mimo prieniku alebo
   druhá hlavička tej istej knihy v tej istej inštancii blokuje. Zákazy a `different`
   override ostávajú veto.
4. **Publikácia** (`verify_event_group`, `current_cohort`, `cohort_compatible`).
   Overenie sa znovu odvodí z natívnych riadkov a čerstvého registra; každý člen
   dôkazu musí mať neprázdne `contexts` (inak by sa dala podvrhnúť skupina s členom
   bez dôkazu). `current_cohort` zužuje kandidátov nutným menom účastníka (inverzný
   zoznam scoped väzieb), vždy však pridá refs a natívne ID/zrkadlá a nakoniec
   vyžaduje presnú zhodu `instance`. Žiadny index nesmie nahradiť tento finálny filter.
5. **Identita príležitosti**. Kľúč skupiny vychádza z presnej inštancie, nie z poradia
   zdrojov ani z ceny. Opakovaný zápas v iný deň je iná inštancia. Nepoužívame časovú
   toleranciu ani fuzzy podobnosť ako dôkaz.

## Čiastočná kohorta (nové pravidlo)

Ak A a B majú vlastný spoločný dôkaz (napr. obe overenú súťaž `X`) a C nemá žiadny
dôkaz, autorizuje sa len A+B; C ostáva singleton a jeho kurzy sa nepoužijú. C sa však
stále kontroluje: sporový ref, iná overená súťaž, krajina, skóre alebo druhá hlavička
tej istej knihy skupinu zablokuje. Toto nie je tranzitivita: A–B a B–C nestačí.

Testy: `surebet/identity_resolver_tests.py` (`partial_cohort_only_evidenced_pair`,
`conflicting_third_evidence_blocks`, `same_book_blank_member_blocks`,
`blank_member_ref_conflict_blocks`) a upravený prípad
`transitive_missing_third_evidence` v `verified_identity_tests.py` (očakáva A+B).

## Nutný index mien

`identity.candidate_names(sig, registry)` vráti pre mapovanú stranu **úplný inverz**
scoped participant väzieb na daný canonical vrátane tombstonov; pre nemapovanú stranu
presný natívny kľúč. Každý skutočný peer musel získať canonical lookupom práve z
niektorého z týchto kľúčov, takže index nemôže vynechať platnú dvojicu. Index je len
zúženie: refs a natívne ID/zrkadlá sa pridávajú vždy a finálny filter je presná
`instance`. Ak nutné meno nemožno preukázať, použije sa celý štartový blok.

## Zámerné miss a dôkazy

V 30 prípadoch základu ostalo na tejto vetve **14 nepotvrdených pravých dvojíc v 12 prípadoch** (na `2f2015ac` to bolo 15 dvojíc). A+B z `transitive_missing_third_evidence` sa teraz potvrdí; A–C a B–C nie, lebo C nemá kladný dôkaz. `ref_cross_instance_veto` zablokuje ďalšie dve pravé dvojice; v každom zo zvyšných desiatich prípadov ostáva jedna.

| Prípad | Prečo nie | Aký dôkaz by ho oprávnil |
|---|---|---|
| `alias_one_sided_not_confirmed` | po registri sa strany nerovnajú | overená väzba chýbajúcej strany |
| `ref_conflict_same_names` | rovnaký menný priestor, iné ID | oprava/revokácia konfliktných refs |
| `unexpected_source_ref_not_trusted` | neauditovaný prúd, žiadna explicitná kotva | explicitná externá väzba |
| `ref_cross_instance_veto` | tá istá kotva v dvoch inštanciách | odstránenie/oprava jednej väzby |
| `unknown_start` / `missing_identity_source` | chýba povinný vstup hlavičky | doplnenie zdroja/času |
| `exact_names_without_context` | presné mená samy nie sú dôkaz | kotva alebo overená súťaž |
| `operator_denied_pair` | operátorský zákaz | zrušenie zákazu človekom |
| `transliteration_without_mapping` | mená sa po registri nerovnajú | overená participant väzba |
| `low_margin_does_not_confirm` | cena nie je identita | kotva/overená súťaž |
| `competing_fixtures_same_start` | dve hlavičky tej istej knihy v jednej inštancii | odstránenie duplicity alebo jej oprava |
| `transitive_missing_third_evidence` A–C/B–C | C nemá dôkaz | C musí mať vlastnú kotvu/súťaž |

Holdout triedy (start-shift, duplicitná kniha, rozporné LIVE skóre, nenapromovaný
návrh, krajina, iný šport) majú rovnaké pravidlo: chýbajúci alebo rozporný dôkaz
nevyrábame. Evaluation skóruje aj surové TP/FP/FN proti ručným inštanciám, takže úprava
`expect_groups` nemôže skryť stratu skutočnej dvojice.

Holdout (`holdout_20261129.json`) potvrdené abstencie a ich dôkaz:

| Prípad | Dôkaz, prečo nie |
|---|---|
| `country_conflict_exact_participants` | iná krajina/súťaž v hlavičkách, presné mená to neprebijú |
| `start_shifted_60s` | iný presný výkop = iná inštancia; žiadna tolerancia |
| `anchor_conflict_different_participants` | spoločná kotva, ale iní účastníci = `identity_anchor_conflict` |
| `duplicate_native_same_book_instance` | dve natívne hlavičky tej istej knihy v jednej inštancii |
| `proposal_not_promoted` | kotva bez overeného menného priestoru + iné mená; návrh nie je dôkaz |
| `live_score_conflict` | rozdielne LIVE skóre v tej istej inštancii |
| `partial_cohort_c_unevidenced` | C nemá dôkaz; A+B áno (recall), A–C/B–C zámerne nie |
| `wrong_stream_binding` | väzba patrí inému prúdu, nie tomuto zdroju |

`cross_sport_same_names` nemá skutočnú dvojicu (šport je súčasť inštancie), takže nie je
recall miss. Holdout očakávané skupiny 5/5 a baseline `expect_groups` 14/14 prešli;
precision 1,00, žiadne FP.

Nezávislý evaluator (`python -m surebet.identity_evaluation`) nameral: baseline
`TP=15 FP=0 FN=14 expected=14/14` (legacy 26/10/2), holdout `TP=5 FP=0 FN=9 expected=5/5`
(legacy 11/1/3), incident `candidate tips=0 cross=0` (legacy 16/16 cross). Všetkých 14
baseline a 9 holdout FN sú zámerné abstencie vysvetlené vyššie; žiadna očakávaná dvojica
nechýba.

## Stabilné participant ID

Natívne ID účastníka sa používa len ako **overená scoped väzba** (`participant_id`) pre
konkrétnu stávkovku, prúd a šport. Parent nameral 64/64 reálnych Fortuna listing fixtures
s oboma natívnymi participant ID aj explicitnými rolami HOME/AWAY; prvý prvok bol AWAY
pred HOME, preto sa ID viažu na rolu, nie na poradie v poli. ID nikdy nenahrádza obe
mená (pri štvorhre ani jedného hráča) a ak overené meno a overené ID ukazujú na iných
účastníkov, hlavička sa neautorizuje. `_swap_sides` prehadzuje aj `participant_ids`,
inak by `swapped` orientácia posunula dôkaz na nesprávnu stranu.

Zmena `instance` sa tým nemení: ID vstupujú do `sides` len cez canonical z registra,
rovnako ako mená. Opakovaný zápas v iný deň ostáva iná inštancia.

## Časový posun a kotva: rozhodnutie

**Nezavádzame** zoskupenie cez rozdielny výkop, ani keď majú obe hlavičky spoločnú
dôveryhodnú kotvu. Dôvod:

- `identity_anchor_conflict` je zámerná poistka: tá istá kotva v dvoch inštanciách je
  rozpor, nie dôkaz. Uvoľnenie by zrušilo aj ochranu proti starej/duplicitnej ponuke
  po preložení zápasu.
- Kotva preukáže, že ide o ten istý zápas, ale **nie ktorý čas je skutočný výkop**.
  Bez autoritatívneho rozpisu nemožno rozhodnúť, či použiť skorší alebo neskorší čas;
  pri neskoršom by sa dali použiť kurzy po začiatku, pri skoršom zase zahodiť platné.
- Skupina má jediný `start` v `identity_proof`; publikácia podľa neho počíta lehoty.
  Viaccestná množina výkopov by mohla meniť ID príležitosti podľa toho, ktorá kotva
  práve existuje, a pri troch knihách vytvoriť cyklické členstvo.
- Bezpečné by bolo len explicitné, auditované pravidlo opravy rozpisu (autoritatívny
  zdroj výkopu viazaný na kotvu a obe natívne hlavičky, plus lehota pre každého člena).
  Taký zdroj/field dnes v kontrakte nie je; je to produktové rozhodnutie, nie tolerancia.

Negatívny test: `start_shift_with_shared_anchor_is_not_joined` v
`identity_resolver_tests.py` (rovnaké mená, spoločná kotva, +60 s → žiadna skupina a
`identity_anchor_conflict`).

## Predchádzajúca práca

- `7a49001` zaviedol resolver, `Resolution`, kotvy a vrstvy 0–3; fuzzy/legacy cesta
  ostala oddelená. Jeho ponaučenie: menný priestor a orientácia sú bezpečnostná vec,
  nie skóre.
- `f57c533` (validácia Fortuna × Tipos) overil `sportradar` menný priestor živým
  zberom 201/201 (rovnaký šport aj presný začiatok), pridal L1–L10 opravy (neznáma
  orientácia nikdy nespája kurzy, tranzitívne zlučovanie, učenie aliasov len z
  overených dôkazov) a ukázal, prečo historické legacy rozhodnutia nie sú dôkaz.
  Z toho vychádza aj pravidlo „žiadny alias ani časová podobnosť neautorizuje“.
- `2f2015ac` nahradil fuzzy publikovanie overenou identitou; tento dokument opisuje
  jeho rozšírenie o čiastočnú kohortu, konfliktné participant ID a nutný menný index.

## Overenie

```sh
python -m surebet.identity_resolver_tests
python -m surebet.verified_identity_tests
python -m surebet.tests
```

`identity_resolver_tests` pokrýva čiastočnú kohortu, podvrhnutý dôkaz bez dôkazu,
explicitné konflikty, konkurenciu tej istej knihy, úplnosť `candidate_names`, časový
posun s kotvou a zámenu `participant_ids` pri `swapped` strane.
