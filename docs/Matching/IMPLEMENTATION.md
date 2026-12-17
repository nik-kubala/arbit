# Implementácia – Matching & Arbitrage (Wave 1)

## 1. Základné údaje a stav nasadenia

- **Schválený Wave 0 základ (nemenný commit):** `5b377907e7624d69e6031f7f9f26220c5308bc7f` (`feat/shared-core-contracts`, nad zjednoteným základom `f7d4a0a397c46cf84692ece9e0dee552eee94121`)
- **Implementačná vetva:** `feat/matching-identity-review`
- **Finálny lokálny commit:** `f9eeb6e6c978e8c99e6ad3ce97003f9fbcd53b11` (`feat(matching): vlna 1 – normalizácia, Sportradar kotvy, adaptívne učenie, validácia a Review Queue`)
- **Izolovaný worktree:** `/tmp/surebet-ws-matching`
- **Stav nasadenia:** **výlučne lokálna offline implementácia a overenie**. Produkčné servery (`proxmox2`), referenčný server (`surebet_miro` / `127.0.0.1:8080`), reálne stávkovky, `main` vetva, Telegram, LIVE, automatické stávkovanie ani `Tipos ACCESS-STOP` neboli nijako menené ani kontaktované.
- **Pôvodné výskumné dokumenty:** `COMPARISON.md` a `BENCHMARK_EVIDENCE.md` ostali nezmenené.

### Vlastníctvo súborov (striktný súlad s Wave 0 maticou)

Dotknuté boli výlučne súbory pridelené workstreamu Matching & Arbitrage:

| Súbor | Stav | Účel |
|---|---|---|
| `surebet/identity.py` | upravený | `esport_game()`, prísna kompatibilita kategórií tímov (`squad_strict_compatible`, oprava trailing `Z`, `team_suffix_marker`, `Boca/Argentinos Juniors`), rozšíriteľná auditovaná tabuľka externých kotiev (`_AUDITED_EXTERNAL_NS`, `audited_external_canonical`) |
| `surebet/matcher.py` | upravený | viacjazyčná normalizácia (`pre_raw_name`, `canon_name`, `_W1_PHRASES`, `_W1_WORDS`, `tr_fold`, `tr1_fold`, `lev1`, `tok_eq`, `player_tag`), `lexical_pair_score()`, `sport_window_sec()`, 3-stavové `anchor_bridge` párovanie v `resolve_verified()`, `verify_event_group()`, `verified_orientation()`, `cohort_compatible()`, optimalizácia kopírovania `Event` |
| `surebet/match_profiles.py` | upravený | parametre `anchor_bridge`, `enhanced_normalization`, `adaptive_window` a preset `"wave1"` (predvolený profil `current` ostáva nezmenený s `anchor_bridge=False` pre spätnú kompatibilitu) |
| `surebet/match_store.py` | upravený | SQLite schéma v29 (`learning_observation`, `mapping_lifecycle`), životný cyklus (`CANDIDATE`/`VERIFIED`/`QUARANTINED`/`REJECTED`/`REVOKED`), `quarantine_mapping()` s kaskádnou invalidáciou a revokáciou, `reject_mapping()`, `recover_mapping()`, `observe_cross_book_events()` (necyklické koroborované učenie + union-find unifikácia), `bootstrap_friend_aliases()` |
| `surebet/inspector/confidence.py` | upravený | oprava 6 FP dier (unknown vs `b/u21/women`, esport titul, `RIVAL`/`CITY`/`ctx`, tímové prípony), voliteľný režim `enhanced_normalization` + `adaptive_window` v `Rules` |
| `surebet/sister_feeds.py` | nový | C9 zdieľaná vrstva sesterských feedov (`SisterFeedRelation`, `SisterCheckResult`, počiatočný pár `Tipos`↔`Synottip` / rodina `etipos_synottip`, `upstream_feed_family()`, `check_sister_staleness()`, `triggered_reasons()`) |
| `surebet/consistency.py` | upravený | zachované pôvodné `shadow()`/`exceeds()`/`ENFORCE`; pridaný `PriceAnomalyReport`, `favourite_disagreement_pp()` (konfigurovateľný prah 20 p.b. bez ROI capu), `self_ladder_breaks()`, `detect_cross_line_and_shift()`, `evaluate_price_anomalies()` + integrácia `sister_feeds` |
| `surebet/arbitrage.py` | upravený | rýchly skrat v `_event_surebets()` pre single-family eventy bez štatistík (CPU optimalizácia bez zmeny sémantiky) |
| `surebet/publication.py` | upravený | C2/P3 integrácia Wave 0 `PrematchFreshnessPolicy` (30 s / 15 s pre vysoký zisk, kontrola podpisu veku a `clock_ahead`), `anomaly_report` (`pending_recheck` bez tichého mazania, povolenie po čerstvom potvrdení) |
| `surebet/main.py` | upravený | C4 orchestrácia revalidácie `reverify_candidates()` a aktualizovaný `_verify_ingest()` (spotrebúva `RefreshRequest`/`RefreshResult` a `PrematchFreshnessPolicy`, zachováva legacy fallback) + predanie `anchor_bridge` v `_resolve()` |
| `surebet/inspector/overlap_export.py` | nový | C3 autoritatívny producent `surebet-overlap/1` (`OverlapProducer`, atómový zápis, ohraničená veľkosť 50 000, verified-first, diagnostika len ako scheduling hint, `revoke_all()`, `GET /api/overlap/v1`) |
| `surebet/review_xlsx.py` | nový | C10 čistá stdlib OOXML XLSX export/import vrstva (`export_proposals_xlsx()`, `parse_proposals_xlsx()`, ochrana proti formula injection, ZIP bombám, makrám, externým odkazom, XXE/DTD a vzorcom vrátane cached hodnôt) |
| `surebet/review_queue.py` | nový | C10 jednotná 3-kategóriová SQLite fronta (`identity`, `market_classification`, `odds_anomaly`), zoskupovanie bez navyšovania `decision_revision` pri rutinných pozorovaniach, 2-krokový `preview_import()` → transakčný idempotentný `apply_import()`, HTTP trasy `/api/review/*` + `/api/identity/learning` + `/api/review/ui.js` |
| `surebet/inspector/arb.py` | upravený | predanie `anchor_bridge`, publikovanie overlap snímok cez `OverlapProducer`, pripojenie `anomalies`/`pending_recheck` a C13 `deep_link` z Wave 0 `deeplink.resolve_deep_link()` (potlačenie akčných odkazov/vkladov pre neoverené riadky v `Lane.view()`) |
| `surebet/inspector/__main__.py` | upravený | zapojenie `RouteRegistry`, `OverlapProducer`, `ReviewQueue`, registrácia plugin trás do `make_server(..., routes=routes)` |
| `surebet/inspector/static/{index.html,app.js,review.js}` | upravený / nový | záložka **Identita & Review** (stavy učenia, karanténa, 3-kategóriová tabuľka, XLSX export a 2-krokový preview→apply import) a jednotné deep-link tlačidlá na overených nohách bez akčných odkazov pre diagnostiku |
| `surebet/inspector/tests_compare.py` | upravený | aktualizácia očakávania `ack["params"]` o default `anchor_bridge: False` |
| `surebet/wave1_matching_tests.py` | nový | komplexná offline regresná sada pokrývajúca P1–P7, C2, C3, C4, C9, C10, bezpečnosť XLSX, HTTP trasy Inspectora a C13 deep-linky |

Žiadne súbory Shared Core (`surebet/ingestion/*`, `surebet/inspector/server.py`, `surebet/bookmaker_config.py`, `surebet/cdp_gateway/*`), žiadne bookmaker adaptéry (`surebet/bookmakers/*`, `surebet/fortuna/*`) ani centrálne dokumenty (`ARCHITECTURE.md`, `SHARED_CONTRACTS.md`, `IMPLEMENTATION_PLAN.md`) neboli upravené.

---

## 2. Implementované požiadavky a zmeny

### 2.1 Oprava 6 FP dier, viacjazyčná normalizácia a športové okná (P1, P5, P6)

1. **Oprava 6 zistených FP medzier (aj v defaultnom profile `current`, nielen vo `wave1`):**
   - **Tímové kategórie (`identity.py:squad_strict_compatible`, `confidence.py:196`):** nahradená chybná podmienka `p != UNKNOWN and q != UNKNOWN and p != q` prísnou kompatibilitou — `unknown` už nikdy nematchuje s `b`/`reserves`/`u21`/`youth`/`women` (`Barcelona × Barcelona B`, `Vítkovice × Vítkovice B` odmietnuté), pričom `Jong Ajax ↔ Ajax U21` a `b ↔ reserves` ostávajú zlučiteľné.
   - **Oprava regresie z `surebettester` (`Earthfriends Tokyo Z`):** detekcia ženského markera `Z`/`Ž` je case-sensitive a vyžaduje kontext (`(Z)`/`(Ž)`/`ženy`/`women`), nikdy slepé veľké koncové `Z`. Výnimky ako `Boca Juniors` / `Argentinos Juniors` nepadajú do `youth`.
   - **Esport titul (`identity.py:esport_game`):** rozpoznávanie CS2/LoL/Valorant/Dota/OW/R6/CoD/KoG/MLBB/RL/eFootball/eBasketball/SC2/PUBG; nejednoznačné turnaje (napr. `BLAST SLAM`) vracajú `None`. Rozdielny titul (`Team Liquid CS2 × LoL`) je tvrdé veto v `confidence.py` aj v `matcher._identity_claims_compatible()`.
   - **Mestskí rivali a generické kluby (`matcher.py`, `confidence.py`):** ochrana proti `Manchester City × Manchester United`, `Real Madrid × Real Sociedad`, `PSG × Paris FC`, `AC Milan × Inter Milan`, `Japonsko 1 × Japonsko 2` (`team_suffix_marker`) a konfliktným iniciálam (`player_tag`), bez zbytočného blokovania `Nottingham ↔ Nottingham Forest` alebo `Hull ↔ Hull City`.
2. **Viacjazyčná normalizácia a adaptívne okná (`wave1`):**
   - Portované SK/CZ/EN/DE/PL/ES/IT/FR preklady krajín a miest (`_W1_PHRASES`, `_W1_WORDS`), transliterácia cyriliky a digrafov (`tr_fold`, `tr1_fold`, napr. `kh↔ch`, `sh↔š`, `ov↔ow`), `lev1` pre dlhšie mená, zoskupenie iniciál a skratiek osôb, podpora štvorhier (`/`).
   - Športovo-špecifické okná (`matcher.sport_window_sec`): stolný tenis/esport/baseball ≤ 1 200 s, tenis/bedminton/mládež/ženy 4 500 s, hokej/basketbal 3 600 s, futbal/hádzaná/volejbal do 10 800 s iba pri silnej zhode oboch strán (`strong_both=True`) a bez rozšírenia pre `rev=True` (prehodené strany obmedzené na `window_sec`). Široké okná slúžia len na generovanie kandidátov, nikdy samy osebe neoverujú identitu.

### 2.2 Audit a rozšírenie Sportradar/Betradar externých kotiev (P2)

Rozšírený audit nad historickými zachyteniami z **2026-11-29** (`~/Projekty/surebet-scanner-evidence/arb-confidence-20261129/series/arb-capture-*`) a **2026-12-04** (`/tmp/match-eval/snapshots/`):

| Zdroj / rozsah auditu | Párové zdieľané ID | Konflikty športu | `dt = 0 s` | Opakované použitie H2H ID |
|---|---:|---:|---:|---:|
| 2026-11-29 (3 historické zachytenia, Fortuna/Nike/Synottip/Tipos) | 11 985 | 0 | 99,8 % | 0 |
| 2026-12-04 (Fortuna `sportradar` ∩ Nike `nike-betradar`/`nike-statistics` ∩ Synottip `synottip-statistics`) | 4 512 | 0 | 98,8 % | 0 (1 preložený: `73068264` Real Madrid Castilla, +19,5 h; 1 otočený: `74476662` TalTech/TTU KK vs Pärnu) |
| Krížový audit 2026-11-29 ↔ 2026-12-04 | 622 zdieľaných ID | 0 | – | 0 H2H konfliktov (30 outrightov `ufo:otrt` bez strán, 17 preložených H2H zápasov) |

Na základe tohto auditu bolo do `surebet/identity.py` (`_AUDITED_EXTERNAL_NS`) doplnené rozšíriteľné mapovanie na kanonický namespace `"sportradar"` pre:
- `FortunaSK` / `Tipos` → `sportradar`
- `NikeSK` → `nike-betradar`, `nike-statistics`
- `Synottip` → `synottip-statistics`

V `surebet/matcher.py` (`resolve_verified(..., anchor_bridge=True, anchor_auto_dt=120.0, anchor_max_dt=900.0)`) platí **3-stavové časové pravidlo** nad spoločnou auditovanou kotvou:
- `dt ≤ 120 s`: overené pri jednoznačnej orientácii (`_anchor_bridge_orientation`), kompatibilnom športe/esport titule a nekonfliktných menách (kotva sama osebe **nikdy** nedokazuje orientáciu ani settlement).
- `120 s < dt ≤ 900 s`: vyžaduje silnú lexikálnu koroboráciu oboch strán (`min_corrob ≥ 75`).
- `dt > 900 s`: nevydá sa ako overené ani natrvalo nezamietne — zapíše sa rozhodnutie `identity_anchor_rescheduled` (ambiguous) na preverenie preloženého zápasu.
- Monotónne rozširovanie kohort v 2. priechode (`matcher.py:2838-2898`) zaručuje, že 2-stávková klika overená v 1. priechode sa korektne rozšíri na 3-stávkovú, ak 3. stávkovka zdieľa rovnakú auditovanú kotvu a orientáciu.
- `verify_event_group()`, `verified_orientation()` a `cohort_compatible()` overujú `anchor_bridge` dôkazy konzistentne naprieč `matcher.py` aj `publication.py`.

### 2.3 Perzistentný SQLite register (v29), adaptívne učenie a bootstrap ~619 aliasov (P4, P7)

- **Migrácia schémy `match_store.py` v28 → v29:** doplnené tabuľky `learning_observation` a `mapping_lifecycle` s plnou spätnou kompatibilitou existujúceho registra.
- **Životný cyklus mapovaní:** `CANDIDATE`, `VERIFIED`, `QUARANTINED`, `REJECTED`, `REVOKED` s auditným logom, revíziami, pôvodom (`provenance`) a perzistenciou cez reštarty.
- **Necyklické adaptívne učenie (`observe_cross_book_events`):**
  - Zbiera pozorovania výlučne z nezávislých upstream rodín (`sister_feeds.upstream_feed_family`: `Tipos` a `Synottip` tvoria jednu rodinu `etipos_synottip`, preto nikdy samy osebe nekoroborujú).
  - Podmienky automatického povýšenia:
    - s auditovanou externou kotvou: ≥ 2 odlišné zápasy a ≥ 2 odlišní súperi;
    - bez externej kotvy (TT, tenis, esport): ≥ 3 odlišné zápasy, ≥ 2 odlišní súperi a časový rozostup ≥ 3 600 s pri prísnej transliteračnej/exact zhode (`≥ 95`) a `dt ≤ 300 s`.
  - Union-find zoskupenie komponentov (limit ≤ 20 uzlov) pred priradením kanonického ID zabraňuje falošným seba-konfliktom medzi 2-stávkovými podzápasmi, pričom reálne konflikty voči DB alebo medzi komponentmi spúšťajú okamžitú karanténu.
  - **Karanténa a kaskádna invalidácia (`quarantine_mapping`):** pri konflikte prepne mapovanie do `QUARANTINED`, okamžite revokuje príslušný `verified_binding`, inkrementuje revíziu registra (zneplatní cache overení) a kaskádne zakaranténuje závislé mapovania; podporuje ručné `reject_mapping()` a `recover_mapping()`.
- **Bootstrap ~619 aliasov z `surebettester` (`bootstrap_friend_aliases`):**
  - Spustené nad reálnym `/tmp/match-eval/live_aliases.json` (619 položiek) a snímkou z 2026-12-04:
    - 619 vstupných → 602 normalizovaných → **707 kontextových návrhov** (rozdelených podľa bookmakera, zdroja a športu),
    - **2 odhalené aliasové reťazce** (`chains_flagged`),
    - **12 odhalených cross-sport kontaminácií** (`cross_sport_flagged`, vrátane známeho prípadu `Novyj Urengoj → Fakel`),
    - iba **1** priamo povýšený záznam (pretože jediný splnil prísnu anchor koroboráciu ≥ 2 zápasy & ≥ 2 súperi), ostatné smerujú do Review Queue.

### 2.4 Audit matematiky `arb.js` a zdieľaná cenová validácia (P3, C2, C4, C9)

Audit mechanizmov z `assets/surebettester/src/arb.js` oproti našej architektúre (`consistency.py`, `arbitrage.py`, `publication.py`, `sister_feeds.py`):

| Mechanizmus v `arb.js` | Matematický základ v `arb.js` | Rozhodnutie | Zdôvodnenie a implementácia |
|---|---|---|---|
| `pairingDoubts` (`PAIR_DOUBT_PP=0.12`) | Rozdiel surových/normalizovaných pravdepodobností nad 12 p.b. (od 2026-12-03 len diagnostika) | **Adaptované** | Nahradené schváleným konfigurovateľným spúšťačom `favourite_disagreement_pp()` s prahom **20 p.b.** v porovnateľnej de-vigovanej implicitnej pravdepodobnosti (`consistency.py`); stav `pending_recheck` + nútené čerstvé potvrdenie (`force_fresh=True`), nikdy auto-reject ani ROI cap. |
| `flippedFavourite` | Opačný favorit medzi stávkovkami | **Adaptované ako diagnostika + recheck** | Samotný otočený favorit nie je dôkaz zlej identity; zachytáva ho `favourite_disagreement_pp()` a loguje diagnózu (`reversed_favourite`), neblokuje po čerstvom potvrdení. |
| `dropIncoherent` | Vyhadzovanie trhu pri nezhode s ostatnými | **Zamietnuté pre tiché mazanie** | Tiché zahadzovanie skrýva chyby mapovania. Zachované naše leave-one-out `consistency.shadow()` + `PriceAnomalyReport` (vždy viditeľné, bez tichého mazania). |
| `selfLadderBreak` / `dropLadderBreaks` | Porušenie monotónnosti kurzov v rámci jedného rebríka jednej stávkovky (napr. Over 2.5 < Over 3.5) | **Adaptované** | Deterministická kontrola `self_ladder_breaks()` pre `totals` a `ah` v `consistency.py` → `requires_recheck` + diagnóza `self_ladder_break`. |
| `crossLineDev` | Odchýlka mediánu/pravdepodobnosti cez susedné čiary | **Adaptované** | `detect_cross_line_and_shift()` (prah `DEFAULT_CROSS_LINE_DEV_PP = 18.0`) → `cross_line_anomaly` signál pre revalidáciu. |
| `ladderShiftFit` (`SHIFT_ERR=0.02`, `SHIFT_OFF=0.04`, `SHIFT_PROFIT_MAX=10`) | Hľadanie posunu čiary medzi stávkovkami (napr. +0.5/-0.5) | **Adaptované bez profit capu** | `detect_cross_line_and_shift()` deteguje posun čiary (`shifted_line`) bez akéhokoľvek stropu na ROI. |
| `dropStale` + `staleSister` (`>1.05x` pri novšej sestre) | Zahadzovanie staršej ceny alebo podozrivej ceny voči sesterskej stávkovke | **Nahradené C2 + C9** | Čerstvosť riadi Wave 0 `PrematchFreshnessPolicy` (300 s kandidát, 30 s publikácia / 15 s pre profit ≥ 10 %, 15 s fresh-enough) v `publication.py` + `main.reverify_candidates()`. Sesterské feedy rieši `surebet/sister_feeds.py` (C9, `Tipos`↔`Synottip`, `min_lead_sec=10`, `max_sister_age_sec=120`, `price_ratio_threshold=1.05`, `min_prob_diff=0.03`, `action="require_revalidation"`): chýbajúca/zastavená/staršia sestra **nikdy** neblokuje zdravý zdroj. |

- **C4 revalidácia v `surebet/main.py` (`reverify_candidates`, `_verify_ingest`):**
  - Používa Wave 0 `RefreshRequest` / `RefreshResult` a `PrematchFreshnessPolicy`.
  - Pre kandidátov mladších než 15 s bez anomálie využíva fresh-enough skratku; pri akejkoľvek cenovej/sesterskej anomálii vynúti `force_fresh=True`.
  - Deduplikuje požiadavky v rámci zdieľaného deadline (`refresh_timeout_ms=4000`), rešpektuje cooldown, overuje zhodu požadovaných `market_ids`/`selection_ids`, otvoreného stavu, `confirmed_at` a záporného veku (`clock_ahead`), odčerpá reálne delty (`runner.pump()`), prepočíta príležitosť a overí cez `publication.validate()`. Samotný status `"ok"` bez overenej delty a kontinuity nestačí.

### 2.5 Autoritatívny Overlap Producent (C3), Unified Review Queue + XLSX (C10) a Deep-linky (C13)

- **C3 (`surebet/inspector/overlap_export.py`):** `OverlapProducer` vytvára `surebet-overlap/1` s prioritizáciou overených skupín (`verified_anchor`, `verified_registry`) pred obmedzenými diagnostickými hintmi (`diagnostic_candidate`), garantuje limit 50 000 záznamov, atómový zápis súboru cez temp+`os.replace`, `revoke_all()`, samo-validáciu cez Wave 0 `parse_overlap_snapshot()` a read-only endpoint `GET /api/overlap/v1`.
- **C10 (`surebet/review_queue.py`, `surebet/review_xlsx.py`, `surebet/inspector/static/review.js`):**
  - Jednotná SQLite tabuľka pokrývajúca všetky 3 schválené kategórie: `identity`, `market_classification`, `odds_anomaly`.
  - Zoskupovanie podľa `dedup_key` (preferencia natívnych identifikátorov): rutinné pozorovania zvyšujú `observation_count`, **nezvyšujú** `decision_revision` (exportovaný XLSX ostáva platný).
  - Čistý stdlib XLSX (bez `openpyxl` závislosti): hárky `Review_Queue` + `Navod`, vizuálne oddelené nemenné a editovateľné stĺpce, escapovanie formula injection (`=`, `+`, `-`, `@`, `\t`, `\r` → `'`).
  - Prísny import nedôveryhodných súborov: blokuje ZIP bomby (>10 MiB komprimované / >32 MiB rozbalené / >100 položiek / pomer >100×), makrá (`vbaProject`, `activeX`), externé odkazy (`externalLinks`, `TargetMode="External"`), DTD/XXE (`<!DOCTYPE`, `<!ENTITY`) a akékoľvek vzorce (`<f>` vrátane cached hodnôt a buniek začínajúcich `=`).
  - 2-krokový workflow: `POST /api/review/import/preview` (bez mutácie, deteguje konflikty, stale revízie, duplikáty, už vyriešené riadky) → explicitný `POST /api/review/import/apply` (transakčný, idempotentný, s auditným logom, bez možnosti prepisovať pozorované kurzy).
- **C13 (`surebet/inspector/arb.py`, `surebet/inspector/static/app.js`):** konzumuje výlučne Wave 0 `deeplink.resolve_deep_link(fx, bookmaker, market=m, selection=s, verified=is_verified)`. Pre neoverené/diagnostické riadky `Lane.view()` natvrdo vymaže `stake`, `link` aj všetky URL v `deep_link` (`limitations=["unverified_or_not_actionable"]`). Žiadna generácia bookmaker URL v Matchingu, žiadny autobetter.

---

## 3. Merania pred/po (identické vstupy a adversariálny korpus)

### R24 – XLSX: návrhy z pending bez importu (17. 12. 2026)

Uložená Review Queue: `pending/deferred` identita 1 760/484, klasifikácia 138/573,
anomálie 183/237. PROX potvrdil v troch pároch futbalu **rovnakú neprázdnu**
kotvu `prematch` (`FortunaSK:sportradar` ↔ `NikeSK:nike-betradar`) a rozdiel
štartov 0 s. Ide o výber, nie odhad úspešnosti celej fronty. Desať výskytov
`diagnostic_identity` s účasťou oboch kníh nepreukazuje, že chybu spôsobili
práve tieto knihy. Opakované názvy dvojíc NBA bez súťaže a času nestačia.

| 19. 12. CET | Súťaž F ↔ N | FortunaSK doma – vonku | NikeSK doma – vonku | Kontrola programu |
|---|---|---|---|---|
| 17:00 | 1. Izrael ↔ Izrael I. liga | Mac.Petah Tikva – Bnei Sakhnin | Maccabi Petah Tikva – Bnei Sakhnin | [Flashscore](https://www.flashscore.com/match/football/maccabi-petah-tikva-tzLcThTm/sakhnin-jHv2BXr7) |
| 17:00 | 1. Izrael ↔ Izrael I. liga | Ironi Tiberias – Kir.Shmona | Ironi Tiberias – Ironi Kiryat Shmona | [Flashscore](https://www.flashscore.com/match/football/ironi-tiberias-EsnkB6qC/shmona-QN0gwBSC) |
| 16:30 | 3. Nemecko ↔ Nemecko III. liga | Meppen – Ingolstadt | SV Meppen – FC Ingolstadt | [DFB](https://datencenter.dfb.de/en/data-center/3-liga/2026-2027/18-matchday/2424053) |

`matching_tests.PendingSoccerAliases` porovnáva rovnaké hlavičky s prázdnym
registrom a s dočasnými presnými väzbami odlišných mien (`exact_name`, oba
zdroje, iba v pamäti do výkopu). Test zachováva rovnosť SR, nie skutočné ID.
Pri `anchor_bridge=False` ide o 0/3 → 3/3 znovu overiteľných skupín v pôvodnom
poradí. Nie sú to publikované arbitráže ani dôkaz zhodného vyhodnotenia stávok.

**Návrh len na kontrolu konkrétnych zápasov.** Súťaž nie je súčasťou kľúča
`verified_binding`. Žiadne trvalé ani globálne aliasy. Pred akýmkoľvek použitím
treba overiť kolízie (najmä ženy a rezervy Meppenu/Ingolstadtu), aktuálny SR,
obe strany, ligu, čas, revokácie a nezávislé zdroje s ľudským potvrdením.
Len po schválení kontrolovať cez `identity_registry_cli import --dry-run`,
bez `replace`/`revive`, nie cez XLSX apply. `Kir.Shmona` má nezávislú kontrolu
zhody tímov v PilotGate; tento replay ju neobchádza ani neposudzuje.

Všetky merania nižšie sú **lokálne offline merania** nad identickými zachytenými vstupmi z fázy 0 (3 prematch stávkovky: FortunaSK 2 368 / NikeSK 1 701 / Synottip 2 884 surových zápasov = **5 534 exportovaných prematch eventov** z 2026-12-04 v `/tmp/match-eval/snapshots/`). Historické produkčné pozorovania z `proxmox2` sú explicitne označené.

### 3.1 Identický živý vstup 2026-12-04 (5 534 exportovaných prematch eventov)

| Konfigurácia | Overené skupiny | Overené páry | Diagnostické skupiny | Diagnostické páry | Spolu skupiny / páry | Warm `Lane.compute` | Poznámka |
|---|---:|---:|---:|---:|---:|---:|---|
| Historická produkcia `proxmox2` @ `6776d710485e` *(pozorovanie 2026-12-04, prázdny register)* | 0 | 0 | ~1 532 | ~2 966 | 1 532 / 2 966 | 0,23 s *(match only)* / 8,17 s *(full p50)* | 0 % verified recall; Tipos `ACCESS-STOP` |
| Referencia `surebettester` bez aliasov *(Phase 0 meranie E)* | – *(neoddeľuje)* | – | 1 894 | 3 938 | 1 894 / 3 938 | 0,32 s *(Node)* | bez verified dôkazov |
| Referencia `surebettester` + 619 aliasov *(Phase 0 meranie D)* | – *(neoddeľuje)* | – | 1 908 | 4 002 | 1 908 / 4 002 | 0,32 s *(Node)* | +75 TP / -11 TP, cross-sport bleed |
| **Wave 1 `current`** *(prázdny register, `anchor_bridge=False`, auditované Sportradar NS + oprava 6 FP)* | 649 | 855 | 1 426 | 3 098 | 2 075 / 3 953 | 0,942 s | spätná kompatibilita zachovaná |
| **Wave 1 `wave1`** *(prázdny register, `anchor_bridge=True`)* | **1 717** *(736×2 + 981×3)* | **3 679** | 111 | 119 | 1 828 / 3 798 | 0,820 s | **0 → 1 717 overených skupín** (981 3-stávkových klík) |
| **Wave 1 `wave1` + naučený register + 619 aliasov bootstrap** | **1 717** *(736×2 + 981×3)* | **3 679** | 111 | 119 | 1 828 / 3 798 | **0,788 s** | striktne monotónne (0 stratených párov); 1 394 auto-povýšených, 0 falošných seba-konfliktov; 707 scoped návrhov z aliasov |

Rozdelenie 1 717 overených skupín podľa športu: `soccer: 980`, `basketball: 344`, `icehockey: 181`, `volleyball: 116`, `handball: 60`, `tennis: 36`. Stolný tenis a esport v tejto jednorazovej snímke nemajú externé kotvy — na ich overenie bez kotiev slúži viac-zápasová koroborácia (`≥ 3` zápasy, `≥ 2` súperi, `≥ 3 600 s`), overená v `wave1_matching_tests.py`.

### 3.2 Adversariálny ground-truth korpus (71 prípadov, 13 kategórií, `/tmp/match-eval/harness/adversarial_cases.py`)

| Konfigurácia | TP | FP | TN | FN | Precision | Recall | Známe FP |
|---|---:|---:|---:|---:|---:|---:|---|
| Stará produkcia A *(empty registry)* | 0 | 0 | 34 | 73 | 100,0 % | 0,0 % | 0 |
| Stará diagnostika B/C (`10b6b7e` / `c5cc0ed`) | 43 | **6** | 28 | 30 | 87,8 % | 58,9 % | Team Liquid CS2×LoL, Barcelona×B, Vítkovice×B, Man City×Utd, Real Madrid×Sociedad, PSG×Paris FC |
| Referencia E (`surebettester`, 0 aliasov) | 64 | **1** | 33 | 9 | 98,5 % | 87,7 % | 1 |
| Referencia D (`surebettester` + 619 aliasov) | 71 | **1** | 33 | 2 | 98,6 % | 97,3 % | `Novyj Urengoj → Fakel` cross-sport |
| **Wave 1 `current`** *(oprava 6 FP, 0 aliasov)* | 31 | **0** | 34 | 42 | **100,00 %** | 42,47 % | **0** (všetkých 6 starých FP odstránených) |
| **Wave 1 `wave1`** *(0 aliasov)* | **65** | **0** | **34** | **8** | **100,00 %** | **89,04 %** | **0** *(prekonáva referenciu bez aliasov v precision aj recall)* |

Zostávajúcich 8 FN v bez-aliasovom `wave1` je zámerných: 3 alias-závislé (`ali1`, `ali3`, `ali4`), 3 zámerné odmietnutia nejednoznačnosti (`amb2`), 1 bez-titulový esport (`esp2`) a 1 prísna ochrana otočenej orientácie (`swap1`).

### 3.3 Lokálne CPU profilovanie Inspectora (`cProfile` nad 5 534 prematch eventami)

1. **`ArbSearch._input()` (export z `OddsStore`):** 2,45–2,63 s bez profilera (4,66 s pod `cProfile`, 19,08 mil. volaní). **98,6 % času** spotrebúva Shared Core `surebet/ingestion/bridge.py:179(_event)` → `_static` (2,29 s), `_availability` (0,84 s), `contract.py:544(_positive_int_extra)` (0,80 s) a 913 468 volaní `typing.__instancecheck__` (`isinstance(..., Mapping)` — 0,66 s). Keďže `surebet/ingestion/*` patrí Shared Core, ide o konkrétny Change Request nižšie.
2. **`Lane.compute()` (vlastnený Matchingu):** po optimalizácii kopírovania `Event` (`copy.copy` namiesto `dataclasses.replace` v `matcher.py:873`, úspora 1,64 s) a skrate pre jedno-rodinné eventy v `arbitrage.py:669` klesol warm čas na **0,788–0,820 s** (cold ~2,7 s).
3. **`observe_cross_book_events()` (učenie registra):** po zlúčení na jedno SQLite spojenie namiesto 7 671 otváraní klesol čas na 5 534 eventoch zo **17,04 s → 1,46 s** (**11,7× zrýchlenie**).

---

## 4. Spotrebované kontrakty a Change Requesty pre Shared Core

### Spotrebované Wave 0 kontrakty (bez úpravy Shared Core súborov)
- `surebet/ingestion/freshness.py` (`PrematchFreshnessPolicy`, `requires_fresh_confirmation`, `check_publish_freshness`, `favourite_disagreement_is_anomaly`)
- `surebet/ingestion/overlap.py` (`SCHEMA="surebet-overlap/1"`, `OverlapEntry`, `OverlapSnapshot`, `parse_overlap_snapshot`, `OverlapConsumer`)
- `surebet/ingestion/refresh.py` (`RefreshRequest`, `RefreshResult`, `RefreshCoordinator`)
- `surebet/ingestion/deeplink.py` (`SCHEMA="surebet-deeplink/1"`, `DeepLinkTarget`, `resolve_deep_link`)
- `surebet/inspector/server.py` (`RouteRegistry.add_get`, `add_post(..., raw_body=True)`, `make_server(..., routes=routes)`)

### Change Requesty a architektonický návrh pre Shared Core (integračný vlastník)

1. **CR-1 (Výkon `surebet/ingestion/bridge.py` + `contract.py`):** V `_static()` / `_positive_int_extra()` nahradiť opakované `isinstance(x, Mapping)` (ABC `typing.__instancecheck__`, 913K volaní/export = 0,66 s) rýchlou kontrolou `type(x) is dict or isinstance(x, Mapping)` a cachovať statické projekcie nezmenených fixture verzií. Očakávané skrátenie `ArbSearch._input()` o ~50–70 % (priamo znižuje p50 lag Inspectora na `proxmox2`).
2. **CR-2 (Registrácia testov v `surebet/tests.py`):** Pri integrácii doplniť volanie `wave1_matching_tests.run()` do centrálneho `surebet/tests.py` (počas Wave 1 sme `surebet/tests.py` zámerne nemodifikovali kvôli čistému vlastníctvu).
3. **CR-3 (Statický súbor `/review.js` v `surebet/inspector/server.py`):** Wave 0 `FILES` v `server.py` obsluhuje len `/`, `/app.js`, `/bandwidth.js`, `/app.css`. Dočasne je `review.js` bezpečne obsluhovaný cez `RouteRegistry` na `/api/review/ui.js`; integračný vlastník môže voliteľne pridať `"/review.js"` do `FILES`.
4. **CR-4 (End-to-end zapojenie `RefreshCoordinator` a `OverlapConsumer` na bráne/kolektoroch):** Wave 1 overil producent `OverlapProducer` (C3) aj spotrebiteľ revalidácie `main.reverify_candidates()` (C4) proti Wave 0 kontraktom a testovacím dvojníkom. Reálne napojenie kolektorov Fortuna/Nike/Tipos cez bránu na `/api/overlap/v1` (alebo zdieľaný súbor) a live `RefreshCoordinator` je predmetom integračnej vlny Shared Core + Bookmakers.
5. **CR-5 (Voliteľná aktivácia profilu `wave1` a `unified_300s`):** Predvolený profil (`current`) aj politika čerstvosti (`legacy`) ostávajú po integrácii nezmenené až do explicitného schválenia prevádzkovej aktivácie.

---

## 5. Overenie a spustené testy

Všetky príkazy spustené priamo vo worktree `/tmp/surebet-ws-matching`:

| Príkaz | Runtime | Výsledok |
|---|---|---|
| `uv run --no-project --python 3.11 --with-requirements requirements.txt python -m surebet.wave1_matching_tests` | Python 3.11.15 | **PASS** (`všetky testy prešli ✅`) |
| `uv run --no-project --python 3.11 --with-requirements requirements.txt python -m surebet.ingestion.tests_shared_contracts` | Python 3.11.15 | **PASS** (`11 konformančných scenárov offline`) |
| `uv run --no-project --python 3.11 --with-requirements requirements.txt python -m surebet.inspector.tests_compare` | Python 3.11.15 | **PASS** (`Inspector A/B comparison tests OK`) |
| `uv run --no-project --python 3.11 --with-requirements requirements.txt python -m surebet.inspector.tests_confidence` | Python 3.11.15 | **PASS** (`Inspector confidence tests OK`) |
| `uv run --no-project --python 3.11 --with-requirements requirements.txt python -m surebet.tests` | Python 3.11.15 | **PASS** *(plná offline regresná sada)* |
| `uv run --no-project --python 3.14 --with-requirements requirements.txt python -m surebet.wave1_matching_tests` | Python 3.14.10 | **PASS** (`všetky testy prešli ✅`) |
| `uv run --no-project --python 3.14 --with-requirements requirements.txt python -m surebet.ingestion.tests_shared_contracts` | Python 3.14.10 | **PASS** (`11 konformančných scenárov offline`) |
| `uv run --no-project --python 3.14 --with-requirements requirements.txt python -m surebet.inspector.tests_compare` | Python 3.14.10 | **PASS** (`Inspector A/B comparison tests OK`) |
| `uv run --no-project --python 3.14 --with-requirements requirements.txt python -m surebet.inspector.tests_confidence` | Python 3.14.10 | **PASS** (`Inspector confidence tests OK`) |
| `uv run --no-project --python 3.14 --with-requirements requirements.txt python -m surebet.tests` | Python 3.14.10 | **PASS** *(plná offline regresná sada)* |
| `node --check surebet/inspector/static/app.js && node --check surebet/inspector/static/review.js` | Node.js | **PASS** (`NODE_JS_CHECK_OK`) |
| Izolované `python -m surebet.main --demo --once` s prázdnymi `TELEGRAM_*` v `mktemp -d` | Python 3.14.10 | **PASS** (`state.json`: `events=1, surebets=[]`) |

### Známe obmedzenia a čo ešte nie je overené (čaká na integráciu)
- End-to-end revalidácia C4 a `OverlapConsumer` cez reálny gateway + reálne bookmaker adaptéry (Fortuna/Nike/Tipos) zatiaľ neprebehli — overené sú zatiaľ len zmluvné rozhrania s testovacími dvojníkmi.
- Reálne viac-dňové bez-kotvové učenie pre stolný tenis a esport nebolo možné merať nad jednorazovou snímkou (overené deterministickými offline testami v `wave1_matching_tests.py`).
- Reálne deep-linky (najmä Level 2/3) neboli testované proti živým webom stávkoviek (v súlade s pravidlom žiadnych požiadaviek na reálne stávkovky).
- Pri 0 nájdených kladných arbitrážach v jednorazovej snímke z 2026-12-04 (kľudný okamih; za 23 h bolo v Phase 0 celkovo 35 zdieľaných 3-stávkových surebetov) nie je štatisticky merateľný reálny podiel `pending_recheck` vs schválených príležitostí bez integračného behu.

---

## 6. Integračný postup, migrácia stavu a rollback pre Shared Core

1. **Poradie integrácie:**
   1. Zlúčiť `feat/matching-identity-review` na `feat/shared-core-contracts` (žiadne konflikty mimo vlastnených súborov).
   2. Zapracovať CR-1..CR-4 podľa rozhodnutia Shared Core, zlúčiť bookmaker vetvy (Fortuna/Nike/Tipos) a spustiť kompletné integračné testy.
   3. V produkcii najprv nasadiť kód v predvolenom režime (`current` + `legacy`), overiť stabilitu bez zmeny správania.
   4. Následne cez Inspector A/B porovnanie aktivovať profil `wave1` a bootstrapnúť SQLite register (zálohovať `/var/lib/surebet-server/identity/match_registry.sqlite3` pred migráciou v28 → v29).
2. **Dotknuté služby:** `surebet-server-inspector`, `surebet-server-scanner` (a po CR-4 konzumenti overlapu na bráne/kolektoroch). `Tipos` ostáva s nezmeneným `ACCESS-STOP`.
3. **Migrácia stavu:** `MatchStore` automaticky a idempotentne pridá tabuľky `learning_observation` a `mapping_lifecycle` (schéma v29) bez deštrukcie existujúcich tabuliek v28. Nová databáza Review Queue (`review_queue.sqlite3`) sa vytvára vedľa registra pri štarte Inspectora.
4. **Rollback:** prepnúť profil späť na `current` (alebo vrátiť systemd drop-in na predchádzajúci release) a v prípade potreby obnoviť zálohu `match_registry.sqlite3` (tabuľky v29 sú čisto aditívne, starší kód v28 ich nečíta, no pre čistý návrat sa odporúča záloha pred migráciou).
