# Výkon overenej identity

Benchmark `python -m surebet.verified_identity_bench` meria cestu overenej identity
(`matcher.resolve_verified`, `arbitrage.classify_opportunities`, `publication.validate_current`)
v izolovaných procesoch. Porovnáva base a candidate tým istým driverom bez kopírovania
modulov: `--archive DIR` naimportuje `surebet` z exportovaného archívu.

Toto nie je kapacitný test ani meranie produkčnej záťaže: žiadna sieť, žiadny Telegram,
žiadne reálne stávky. Synthetic a incident používajú umelý demonštračný register
(`provenance=bench synthetic demonstration`), production beží s prázdnym inicializovaným
registrom. Ten nepovolí meno bez dôkazu, ale umožní použiť vstavanú auditovanú kotvu aj bez operátorského importu. Hlavičková zhoda neznamená výhodnú ani publikovateľnú príležitosť.

## Metodológia

- Každý scenár je samostatný proces (`--worker`). Wall (`perf_counter`), CPU
  (`process_time`, worker je jednovláknový) a špička RSS (`ru_maxrss`) patria len
  tomuto behu; HWM iných scenárov doň nevstupuje.
- Setup (register, kurzy, export, snímka registra) je meraný po krokoch a do wall času
  operácií nevstupuje. `setup_peak_rss_mb` je maximum po setupe, `peak_rss_mb` maximum
  procesu; per-operácia RSS sa spoľahlivo zmerať nedá, preto sa neuvádza.
- Počítadlá práce (`fixture_evidence`, `native_event`, `identity_candidates`, …) sú
  obaly zapnuté len v samostatnom counts passe; časovanie sa berie z passu bez obalov.
  `counts_outputs_match` potvrdzuje, že oba passy dali rovnaké kartinality.
- Synthetic `now` je celá sekunda (`int(time.time())`). V základnej verzii môže zaokrúhlenie `Event.start` na mikrosekundy skryť inak presný časový blok z natívneho indexu. Vetva zachováva aj pôvodný Unix čas (`native_start`); benchmark nepoužíva chybu základu ako zrýchlenie.
- `PYTHONHASHSEED=0` je pre workery pripnutý. Po oprave času seed výsledok nemení
  (seed 1: base gate 2,594 s CPU, candidate 0,218 s; seed 0: 2,625 / 0,206).
- Python 3.14.10 cez `uv run --offline --no-project --python 3.14 --with-requirements
  requirements.txt`. Base aj candidate musia bežať na tej istej verzii.
- Hostiteľ musí byť pokojný: wall čas je citlivý na súbežnú záťaž, CPU čas je primárne
  porovnateľné číslo. Obe matice nižšie boli zmerané bezprostredne po sebe.

## Workloady

| workload | obsah | register | brána |
|---|---|---|---|
| `synthetic` | 100 kníh × 200 zápasov, 60 000 kurzov; 10 dvojíc v jednej časovej skupine (kohorta 10 zápasov × 100 kníh = 1000 natívnych hlavičiek) | umelý demonštračný, 2 100 väzieb | áno, 200 tipov |
| `incident` | 4 normalizované natívne zápasy incidentu 28. 11. 2026 (FortunaSK + NikeSK), bajtová kópia z `surebet/fixtures/verified_identity/incident_20261128_replay.json` | umelý demonštračný | nie (historické kurzy, `validate_current` číta skutočný čas) |
| `production` | skutočné PREMATCH snímky, `--production DIR`, bez umelých väzieb a bez zmien kurzov/poradia | prázdny inicializovaný | nie (0 overených tipov, očakávané) |

Production sa nespúšťa implicitne; vyžaduje `--workload production --production DIR`.
Exportuje každú knihu v čase vlastnej dávky (`at`) — sken spracúva dávky po príchode a
spoločný `now` by staršie zdroje oprávnene vyhodil ako stale. `--production-cap N`
zapne deterministický výber (sha256 poradie v rámci športu, max N na knihu) a do
výstupu zapíše `sample_sha256`; pri `0` (predvolené) sa použije celá snímka.

Meraná snímka (2026-11-29, `/tmp/identity-production-evidence/raw`):

| súbor | fixtures | trhy | stav | exportované events |
|---|---|---|---|---|
| DOXXbet.prematch.json.gz | 0 | 0 | unusable | 0 |
| FortunaSK.prematch.json.gz | 2 059 | 145 194 | degraded | 1 536 |
| NikeSK.prematch.json.gz | 1 247 | 72 027 | ok | 463 |
| Stake.prematch.json.gz | 957 | 11 671 | ok | 250 |
| Synottip.prematch.json.gz | 0 | 0 | unusable | 0 |
| Tipos.prematch.json.gz | 1 896 | 124 430 | ok | 1 493 |

Zdroje unusable (auth 401 / vypnuté) sa aplikujú, ale export ich vynechá — to je
produkčné správanie, nie chyba benchmarku. Presné sha256 súborov a výberu sú
v `meta.manifest` JSON výstupu, ktorý zostáva lokálny.

## Scenáre

| scenár | čo meria |
|---|---|
| `cold` | čerstvé `MatchMemo`/`ArbMemo`: match + classify (+ brána) |
| `warm` | tie isté memo a snímky po predhriatí: opakovaný cyklus |
| `full` | `resolve_verified`/`classify_opportunities` bez memo (`memo=None`, `engine=None`) + brána |
| `legacy` | historické `matcher.merge_sources` + classify; tipy nemajú `identity_proof`, brána sa nemeria (`—`) |
| `partial_odds` | delta zmena ceny 200 fixtures v 10 knihách, export dotknutých kníh, warm match |
| `new_event` | 10 nových natívnych zápasov (jeden na knihu) + nové participant väzby a nová snímka registra, warm match |
| `metadata` | zmena `start` 5 fixtures o +900 s (zmena identity), warm match |
| `registry` | odvolanie competition väzby, nová snímka registra, match + brána; staré tipy sa už nesmú overiť |
| `source_removal_reappearance` | `drop_source` jednej knihy, export/match/classify/brána, potom znovuobjavenie snapshotu a rovnaký cyklus |
| `publication` | iba brána nad 200 čerstvými tipmi (po predhriatí) |
| `cache_invalidation` | brána znovu po zmene cien (identita rovnaká), opätovné použitie snímky registra, memo štatistiky |

Mutácie kurzov/poradia existujú len v synthetic scenároch a sú v kóde označené;
production sa nemutuje.

## Výsledky (base 2f2015ac vs candidate, seed 0)

`×` = base CPU / candidate CPU; wall je z rovnakého behu, peak v MiB.

| scenár | base CPU s | cand CPU s | × | base/cand peak | conf base/cand | multi base/cand | members | tips/active |
|---|---|---|---|---|---|---|---|---|
| synthetic/cold | 3,550 | 0,896 | 3,96 | 176/214 | 200/200 | 200/200 | 20 000 | 200/200 |
| synthetic/warm | 3,375 | 0,396 | 8,52 | 207/224 | 200/200 | 200/200 | 20 000 | 200/200 |
| synthetic/full | 3,291 | 0,801 | 4,11 | 166/202 | 200/200 | 200/200 | 20 000 | 200/200 |
| synthetic/legacy | 0,786 | 0,509 | 1,54 | 142/146 | 200/200 | 200/200 | 20 000 | 200/— |
| synthetic/partial_odds | 3,378 | 0,432 | 7,82 | 214/230 | 200/200 | 200/200 | 20 000 | 200/200 |
| synthetic/new_event | 3,472 | 0,482 | 7,21 | 214/235 | 201/201 | 201/201 | 20 010 | 200/200 |
| synthetic/metadata | 3,424 | 0,432 | 7,93 | 212/227 | 304/304 | 199/199 | 20 000 | 199/199 |
| synthetic/registry | 0,697 | 0,684 | 1,02 | 266/303 | 20 000/20 000 | 0/0 | 20 000 | 0/0 |
| synthetic/source_removal_reappearance | 6,979 | 1,008 | 6,93 | 254/250 | 200/200 | 200/200 | 20 000 | 200/200 |
| synthetic/publication | 2,625 | 0,206 | 12,71 | 175/211 | 200/200 | 200/200 | 20 000 | 200/200 |
| synthetic/cache_invalidation | 8,700 | 0,876 | 9,93 | 214/228 | 200/200 | 200/200 | 20 000 | 200/200 |
| incident/cold | 0,001 | 0,001 | — | 37/37 | 2/2 | 2/2 | 4 | 0/— |
| incident/warm | <0,001 | <0,001 | — | 38/37 | 2/2 | 2/2 | 4 | 0/— |
| incident/registry | 0,001 | 0,001 | — | 37/37 | 4/4 | 0/0 | 4 | 0/— |
| incident/source_removal_reappearance | 0,001 | 0,001 | — | 37/37 | 2/2 | 2/2 | 4 | 0/— |
| production/cold | 3,606 | 2,618 | 1,38 | 2 069/2 063 | 3 742/3 465 | 0/277 | 3 742 | 0/— |
| production/warm | 0,316 | 0,307 | 1,03 | 2 132/2 123 | 3 742/3 465 | 0/277 | 3 742 | 0/— |

Setup je na oboch stranách rovnaký (synthetic: register 0,34 s, apply 0,06 s, export
0,18 s, snímka 0,02 s; production: apply 0,65 s, export 1,66 s, snímka 0,02 s).
Production HWM 1,5–2,1 GiB vzniká v setupe (353 000 trhov z reálnych snímok; horná
hranica závisí od pamäťového stavu hostiteľa), nie v operáciách — preto sa peak číta
spolu so `setup_peak_rss_mb`.

`cold` je memoizovaná cesta scannera s novou pamäťou, `full` je tá istá cesta celkom
bez `MatchMemo`/`ArbMemo` a `legacy` historické `merge_sources` bez dokladu identity
(preto sa naň brána nemeria). Nezávislé meranie `full` na tom istom driveri dalo
200 groups / 20 000 members / 200 overených: base match/classify/gate
0,258/0,386/2,676 s CPU, candidate 0,295/0,134/0,438 s CPU — s riadkami tabuľky sa
zhoduje do ~10 % (nezávislý beh, rovnaký driver a verzia).

### Práca, nie čas

Jeden priechod brány nad 200 tipmi (counts pass, rovnaké kartinality):

| volanie | base | candidate |
|---|---|---|
| `identity.fixture_evidence` | 422 600 | 62 600 |
| `bridge.native_event` | 200 600 | 20 600 |
| `OddsStore.identity_candidates` | 200 | 200 |
| `matcher.current_cohort` | 200 | 200 |
| `matcher.cohort_compatible` | 200 | 200 |
| `publication.validate` | 200 | 200 |
| `OddsStore.authoritative_fixture` | 600 | 600 |

Tabuľka platí pre `cold`/`warm`/`full`/`partial_odds`/`publication`; `new_event` je
422 800 / 62 600 a `metadata` 420 472 / 62 272 (mierne iné kohorty po mutácii).
V základe sa `fixture_evidence` volá 200 000-krát pri získavaní kandidátov a 200 000-krát pri kontrole kohorty (1 000 kandidátov × 200 tipov v každom kroku). Ďalších 20 000 kontroluje vlastných členov, 200 zakladateľov, 1 200 orientácie vybraných nôh a 1 200 aktuálnych nosičov. Po zúžení indexu klesol počet volaní na 62 600; zásah cache podpis znovu nepočíta. Samotný studený matcher zavolal `fixture_evidence` 20 000-krát na oboch vetvách. Klasifikácia dôkazy nepočíta.

`registry` po odvolaní competition väzby zmení zoskupenie (200 viacčlenných skupín
→ 0, 20 000 samostatných záznamov) a staré tipy sa už neoveria: 0/200 prijatých na
oboch stranách (`decision_changed = old_tips_rejected = true`).

Po precenení zostalo z 200 starých tipov platných 180. Nezávislé porovnanie vybraných cien našlo 60 zmenených nôh zo 600; tie patrili 20 tipom. Brána odmietla všetkých 20 a ostatné pustila. Snímku nezmeneného registra nebolo treba nahradiť. Nové tipy prešli 200/200 na oboch stranách.

Production s prázdnym registrom: base potvrdí 3 742 samostatných záznamov (0 skupín),
candidate 3 465 záznamov, z toho 277 viacčlenných skupín — candidate prijal identity,
ktoré base nevedel zložiť. Tipy zostávajú 0 na oboch stranách (bez väzieb sa neoverujú
kurzy), takže brána sa na production nemeria.

### Produkčné hodiny a snímka

Počet skupín na production závisí od dvoch vecí a treba ich čítať spolu:

- **Hodiny exportu.** Benchmark exportuje každú knihu v čase jej dávky (`at`), takže
  všetky štyri použiteľné zdroje sú čerstvé a priced (3 742 events). Pri jednom
  spoločnom okamihu (maximum `at`) je FortunaSK po 39 s nad TTL 30 s → priced export
  z nej je 0; hlavičkový replay na tej istej snímke `raw/` dá 287 identity skupín,
  0 priced (meranie Coverage, `tools/identity_coverage.py`).
- **Snímka.** Druhá synchronizovaná cache snímka `raw2/` (09:05) má pri spoločnom
  okamihu 274 priced / 284 hlavičkových skupín. Čísla 277/287/274/284 teda patria
  rôznym kombináciám hodín a snímky, nie rôznym verziám resolvery.

Tento dokument používa `raw/` (08:40:40–08:41:20) a per-source hodiny; manifest so
sha256 je v JSON výstupe.

## Reprodukcia

```sh
# base: čerstvý export commitu do vlastného scratch adresára (nikdy iný worktree)
rm -rf /tmp/vi-base-2f2015ac && mkdir -p /tmp/vi-base-2f2015ac
git -C /Users/nkubala/Projekty/surebet-scanner archive 2f2015ac | tar -x -C /tmp/vi-base-2f2015ac

# base matica (synthetic + incident)
uv run --offline --no-project --python 3.14 --with-requirements requirements.txt \
  python -m surebet.verified_identity_bench --archive /tmp/vi-base-2f2015ac \
  --json /tmp/vi-bench-base-seed0.json

# candidate matica
uv run --offline --no-project --python 3.14 --with-requirements requirements.txt \
  python -m surebet.verified_identity_bench --json /tmp/vi-bench-candidate-seed0.json

# production (len explicitne; privátna cesta sa nepredpokladá)
uv run --offline --no-project --python 3.14 --with-requirements requirements.txt \
  python -m surebet.verified_identity_bench --workload production \
  --production /tmp/identity-production-evidence/raw --json /tmp/vi-bench-production.json
```

Predvolené workloady sú `synthetic` a `incident`; `--list` vypíše scenáre.
`PYTHONHASHSEED=0` je predvolený (`--hash-seed N|random`); `--no-counts` vynechá
druhý pass s počítadlami. Raw JSON
výstupy ostávajú lokálne a necommitujú sa. Tabuľky vyššie sú z behov
`/tmp/vi-bench-base-seed0.json` a `/tmp/vi-bench-candidate-seed0.json`
(2026-11-29, Python 3.14.10, seed 0, celosekundový synthetic čas). Pri ďalších
zmenách hot paths spusti obe matice znova a prepíš tabuľky; metodológia a scenáre
sa nemenia.

## Obmedzenia

- Synthetic hustota je umelá (10 dvojíc v jednej časovej skupine); production má
  reálne mená a časy, ale s prázdnym registrom nemá overené tipy, takže brána na
  reálnej hustote zmeraná nie je.
- Incident má 4 zápasy: je to korektnostná a latenčná kotva retained vstupu, nie
  odhad produkčnej chybovosti ani frekvencie.
- Každý scenár sa meria raz; wall je citlivý na súbežnú záťaž hostiteľa, preto sa
  interpretuje CPU a `peak`/`setup_peak` samostatne.
- Register pre synthetic/incident je umelý a v produkcii ho nahrádzajú skutočne
  overené väzby; čísla nehovoria, aké pokrytie produkcia dosiahne.
