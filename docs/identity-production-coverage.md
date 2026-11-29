# Pokrytie overenej identity na produkcii (proxmox2, 2026-11-29)

Stav: **meranie vykonané**, čísla nižšie sú z jedného konkrétneho okamihu a jedného zberu.
Nič sa nenasadzovalo, nespúšťalo ani nemenilo; žiadna požiadavka na stávkovú kanceláriu.

## 1. Prevádzkový stav (read-only, 2026-11-29T08:24–09:06Z)

| Čo | Zistenie |
|---|---|
| Host | `proxmox2` (tailnet IP redigovaná), 6 CPU, `surebet-server.target` active |
| Nasadená revízia | `53342a86c5230f126e6cd07e265ec3462d2ff71b` (`/opt/surebet-server/current`) |
| Vzťah k oprave | `2f2015ac` (overená identita) **nie je nasadená**; `53342a86..2f2015ac` = 1 commit |
| Bežiace jednotky | fortuna, tipos, gateway, scanner, inspector, collection-guard, xvfb/browser/automat@prematch (od 2026-11-28 20:13 CET) |
| Neaktívne | `bet365-receiver` a `tipsport-receiver` (disabled) → LIVE prúdy Bet365/Tipsport neexistujú |
| scanner.env | `MATCH_STORE=0`, `MATCH_V2=0`, `MATCH_TIER3=0`, `LIVE_ENABLED=0` |
| inspector.env | `LIVE_ENABLED=0`, `MATCH_V2=0`, `MATCH_TIER3=0` |
| Zber | `fortuna,tipos,tipsport,nike,synottip,stake`; `FORTUNA_LIVE=0`, `TIPOS_LIVE_SEC=0` |
| Register identity | `/var/lib/surebet-server/identity/` **neexistuje**; žiadny `MATCH_STORE_FILE` v `inspector.env` |
| Brána `sites.json` | chance `denied` (403), tipsport `rate_limited` (429), synottip `auth_required` (401), doxxbet `disabled` (operátor) |
| Trvalá história | `/var/lib/surebet-server/inspector/history/*.sqlite`: FortunaSK 265 MB, Tipos 256 MB, NikeSK 235 MB, Stake 253 MB, DOXXbet 149 MB, TipsportSK 29,8 MB, Synottip 1,1 MB, Bet365 65 KB |

Z toho vyplýva: nasadená revízia je **pred** opravou identity, takže overenú publikačnú bránu ešte
neobsahuje. `MATCH_STORE=0` ju nevypína – brána číta dôkazový register (`evidence_snapshot`) nezávisle
od `MATCH_STORE`. Na tomto hoste register neexistuje (`identity/` chýba), takže po nasadení opravy by
dôkaz nebol dostupný, kým sa register nezaloží. LIVE sa vôbec nezbiera. Toto meranie preto pokrýva
**len PREMATCH** a hodnotí, čo by overená cesta dala po nasadení opravy s prázdnym registrom.

## 2. Vstup merania (zachytené, nie žiadané od stávkoviek)

`GET /odds/v1/changes?...&after=` na producentoch (127.0.0.1) je čítanie ich pamäte – žiadna
požiadavka na stávkovú kanceláriu, žiadny zápis. Dva zbery:

- **zber 1** 08:40–08:41Z (overenie dostupnosti; zdroje 40 s od seba → väčšina cien v jednom okamihu
  expirovala, preto sa nepoužil na priced meranie),
- **zber 2** 09:05:37–09:05:45Z (tesný, 8,4 s; **použitý nižšie**).

Spôsob získavania podľa introspekcie jednotiek (nie podľa názvu prúdu):

| Kniha/prúd | Jednotka | Získavanie |
|---|---|---|
| FortunaSK/prematch | `surebet-server-fortuna` (`python -m surebet.ingestion serve`, `FORTUNA_LIVE=0`) | natívny HTTP REST adaptér v procese |
| Tipos/prematch | `surebet-server-tipos` (ten istý príkaz) | natívny HTTP REST adaptér v procese |
| NikeSK, Stake, DOXXbet, Synottip(prematch) | `surebet-server-gateway` (`cdp_gateway serve --sites nike,doxxbet,tipsport,synottip,stake`) + `automat@prematch` (Node `main.mjs`), `browser@prematch` | prehliadač/Chromium CDP; brána sama k stávkovkám nechodí |
| Bet365, Tipsport LIVE | receivers disabled | nezmerané |

Kontraktný `source="prematch"` je názov prúdu, nie dôkaz o ceste získavania.

| Súbor (raw2) | Kniha/prúd | `at` | fixtures | usable | sha256 (skrátené) |
|---|---|---|---|---|---|
| `FortunaSK.prematch.json.gz` | FortunaSK/prematch | 09:05:37Z | 2048 | degraded | `cb3c2ec68d4d51aa…` |
| `Tipos.prematch.json.gz` | Tipos/prematch | 09:05:41Z | 1885 | ok | `3a99cef1c8089dc6…` |
| `NikeSK.prematch.json.gz` | NikeSK/prematch | 09:05:43Z | 1226 | ok | `344a54b5763a1ffa…` |
| `Stake.prematch.json.gz` | Stake/prematch | 09:05:45Z | 957 | ok | `ea12fea3c6b579be…` |
| `DOXXbet.prematch.json.gz` | DOXXbet/prematch | 09:05:45Z | 0 | unusable (disabled) | `c30f616406ae292f…` |
| `Synottip.prematch.json.gz` | Synottip/prematch | 09:05:45Z | 0 | unusable (401) | `d35d2abb664eeda7…` |

Token `X-Odds-Token` sa rozbalil len na serveri z `odds-export.env`; do merania ani dokumentu sa
nedostal. Plné hashe a časy sú v `coverage2.json` (`meta.inputs`). Surové zachytenia sú súkromné,
mimo gitu: `/tmp/identity-production-evidence/raw2/`.

## 3. Zozbierané vs použiteľné (PREMATCH, jeden okamih)

| Kniha | fixtures | športy | súťaže | trhy | výbery | ponúkané | trhy s významom | identity events | priced events |
|---|---|---|---|---|---|---|---|---|---|
| FortunaSK | 2048 | 38 | 446 | 146 009 | 341 053 | 340 872 | 43 384 (29,7 %) | 1633 | 1528 |
| Tipos | 1885 | 30 | 479 | 124 469 | 487 137 | 487 137 | 74 396 (59,8 %) | 1492 | 1489 |
| NikeSK | 1226 | 28 | 392 | 71 748 | 163 541 | 162 324 | 16 328 (22,8 %) | 1097 | 460 |
| Stake | 957 | 4 | 242 | 13 097 | 56 878 | 56 878 | 3 908 (29,8 %) | 957 | 292 |
| DOXXbet | 0 | – | – | – | – | – | – | 0 | 0 |
| Synottip | 0 | – | – | – | – | – | – | 0 | 0 |
| **spolu** | **6116** | | | **355 323** | | | **138 016 (38,8 %)** | **5179 (84,7 %)** | **3769 (61,6 %)** |

- `identity events` = zápas s úplnou hlavičkou (namapovaný šport, obaja účastníci, začiatok) – 415
  Fortuna a 393 Tipos zápasov hlavičku nemá (najmä nenamapovaný šport).
- `priced events` = zápas, ktorý prejde do arbitráže v okamihu merania. Nike (803) a Stake (323)
  fixtures mali pri `now` už expirované potvrdenia – je to vlastnosť jedného snapshotu (max_age 120 s),
  nie pokrytia ponuky.
- `úplnosť ponuky` sa nemeria: Fortuna hlási `complete=false` (LIVE vypnuté), Tipos `declared` sedí
  okrem 4 trhov, Nike/Stake čakajú na stiahnutie (791 / 660 fixtures) a hlásia známe medzery.

## 4. Identitné vstupy

| Kniha | fixtures s `refs` | menný priestor | `participant_ids` | `competition_id` | `identity_conflict` |
|---|---|---|---|---|---|
| FortunaSK | 1918 (93,6 %) | sportradar | **0** | 2048 | 0 |
| Tipos | 1534 (81,4 %) | sportradar | **0** | 1885 | 0 |
| NikeSK | 0 | – | **0** | 1226 | 0 |
| Stake | 0 | – | **0** | 957 | 0 |

`participant_ids` na nasadenej revízii neexistujú ani ako pole kontraktu, ani v exporte: mapovanie
`bookmakers/fortuna/mapping.py` ich začne emitovať až s pripravovanou zmenou (natívny model
`surebet/fortuna/model.py` ich má ako `Participant(id, name, type=HOME/AWAY)`). Prevalencia na
**nasadenom normalizovanom exporte je 0/2048 Fortuna, 0/1885 Tipos, 0/1226 NikeSK, 0/957 Stake**
(pole v kontrakte 53342a86 neexistuje; `identity_conflict` tiež chýba). Natívne zachytenia v repe
(`surebet/fortuna/fixtures/structure_tournament_matches.json` + `live_tournament_matches.json`) majú
64 fixtures, 64 HOME a 64 AWAY ID (128/128 participantov s `id`); napr. `ufo:mtch:1xo-01h` nesie
HOME `ufo:team:0w-00dg` (Třinec) a AWAY `ufo:team:0w-00dp` (Liberec), prvé surové poradie AWAY/HOME.
Je to retrospektívna vzorka, nie aktuálny produkčný export; normalizovaná cesta ID dnes zahadzuje.
Žiadna kniha v exporte nenúka rolové ID účastníka ako použiteľnú scoped väzbu.

## 5. Prienik a skupiny (prázdny register)

`matcher.resolve_verified` nad 5179 identity events, register = nový prázdny (0 záznamov, žiadne
operátorské väzby):

| Vrstva | Počet |
|---|---|
| inštancie (šport, čas, presné mená) | 4174 |
| inštancie vo ≥2 knihách (raw overlap) | **806** (651×2, 139×3, 16×4) |
| zdieľané externé ID (sportradar) | 1359 |
| z toho presne rovnaká inštancia | 287 (21,1 %) |
| z toho konflikt inštancie (mená sa líšia textom) | 920 (67,7 %) |
| z konfliktov rovnaký šport aj začiatok | **910** |
| zdieľané ID bez porovnateľného podpisu (chýba šport/čas/účastník) | 152 |
| z konfliktov s iným začiatkom | **10** (8 tenis, 2 hokej) |
| z konfliktov s iným športom | **0** |
| **overené skupiny – aktuálny vstavaný zoznam** | **284** (všetky Fortuna×Tipos, 2-členné) |
| overené skupiny – stav **bez** FortunaSK/prematch | **0** |
| overené skupiny – hypoteticky všetky scopes pre `sportradar` | 284 |
| priced skupiny (všetci členovia majú platný kurz) | 274 |
| matematické príležitosti nad priced skupinami (`min_profit=0`) | 1 |
| offline replay publikačnej brány (`validate` s `current=store.authoritative_fixture` + `current_cohort`, zamrznutý `now`) | **1** |

Definícia: `identity` skupiny = hlavičkové events (`bridge.native_event`) všetkých fixtures pri
spoločnom zamrznutom `now` (preto zahŕňajú aj fixtures s expirovaným potvrdením, napr. Nike 803);
`priced` skupiny = len events z `bridge.export`. V prvom zbere (`raw/`) sa pri spoločnom čase našlo 287 hlavičkových a 0 priced skupín: Fortuna už prekročila TTL. Pri čase každej knihy z toho istého zberu dal výkonový benchmark 277 priced skupín, nie súčasne platné kurzy. V druhom, tesnejšom zbere (`raw2/`) bolo pri spoločnom čase 284 hlavičkových a 274 priced skupín. Mení sa teda čas hodnotenia aj vstupný zber, nie pravidlo zhody.

Podľa športu (identity skupiny / členovia): futbal 144 / 288, basketbal 74 / 148, hokej 41 / 82,
volejbal 15 / 30, hádzaná 9 / 18, tenis 1 / 2.
Nespárované single: 4611 (futbal 2381, hokej 505, tenis 466, volejbal 363, basketbal 342,
stolný tenis 341, hádzaná 185, e-šport 28).
Príležitosti: 1 matematická (vklad 100, `min_profit=0`, `max_age_sec=360`) a tú istú 1 pustí aj
offline replay brány so store autoritou a `current_cohort`. Produkčné marže/limity nie sú súčasťou
merania; môžu výsledok len znížiť. Ide o **offline replay tvaru brány pri zamrznutom čase**, nie
publikovanie.

Nerozhodnuté: 1645 `identity_unverified_candidate` (kandidát bez spoločného dôkazu), 133
`identity_partial_cohort_unverified_member`, 59 `identity_insufficient_or_competing`.

Skupiny vznikajú **výhradne** cez vstavanú dôveru priestoru `sportradar` (Fortuna natívny
prematch × Tipos). Bez nej je výsledok 0, hoci obe knihy majú zhodné presné mená – samotné meno
a čas nie sú dôkaz. Nike/Stake nemajú žiadne externé ID, preto sa cez kotvy nikdy nespárujú; 517 z
806 viacknižných inštancií (64 %) zahŕňa knihu bez externých ID.

## 6. Bootstrap a jeho hranice

- **Dnes (prázdny register, vstavané priestory): 284 hlavičkových skupín; pri priced event sete 274**
  a z nich 1 skupina s príležitosťou, ktorú pustí offline replay brány. To je celý prínos „bez
  importu" – trieda „identity-only" (hlavičky + vstavané kotvy), nie trieda produkčných marží.
- **Bez rozšírenia dôvery na FortunaSK/prematch: 0 skupín.** Toto je „pred/po" pre daný scope; rozdiel
  je celý bootstrap efekt vstavanej dôvery.
- **Hranica kandidátskych ID** (nie dôkaz, nie globálny strop importu): 287 + 910 = **1197** zdieľaných
  ID má zhodný šport aj začiatok a obe hlavičky sa dajú preložiť; je to počet ID, pri ktorých by
  overená väzba účastníkov mohla teoreticky vzniknúť – nie počet skupín, ktoré vzniknú, ani strop
  všetkých možných importov naprieč knihami. Ďalších 10 porovnateľných ID má iný výkop; pre 152 ID porovnateľný podpis chýba. Orientácia strán, trieda družstva či revokácia môžu spojenie zablokovať aj pri zhodnom čase.
- **`participant_ids` dnes neprinášajú nič**: v exporte sú 0, takže ich bootstrapová hodnota je zatiaľ
  len potenciál (po nasadení mapovania). Rovnaké natívne ID v dvoch knihách nie je spoločný priestor;
  bez overenej väzby `participant_id → canonical` nezoskupujú.
- **Slepé miesto bootstrapu**: 10 z 920 konfliktov má iný začiatok (8 tenisových s rozdielom 300–600 s,
  2 hokejové NHL s 420 s) a žiadny nemá iný šport. Dôvera priestoru ich nezoskupí – presne preto musí
  platiť presný čas. Ďalších 152 zdieľaných ID nemá porovnateľný podpis (chýba šport, čas alebo
  účastník aspoň na jednej strane), takže sa nedajú overiť ani odmietnuť.

## 7. Nezávislá kontrola prípadu Niké/Fortuna (odlišná od otázky scope)

Replay incidentu (`surebet/fixtures/verified_identity/incident_20261128_replay.json`):

| Register | skupiny | false positive | false negative |
|---|---|---|---|
| inicializovaný lokálny register bez väzieb (nie chýbajúca produkčná DB) | 0 | 0 | **2** |
| testovací register z incidentu (`_incident_bindings`: competition `eng-six-north` + self-väzby účastníkov) | 2 | 0 | 0 |

Dokumentované **14/0/14** (TP/FP/FN) je výsledok **označeného 29-prípadového baseline** v
`verified_identity_tests`, nie incidentu samého. Incident má len 2 správne dvojice: s testovacím
registrom z incidentu 2/0/0, s prázdnym 0/0/2. Na produkcii Nike nemá žiadne externé ID a Fortuna má
len `sportradar` voči Tiposu, takže bez operátorských väzieb sú obe skutočné dvojice nedostupné
(0 skupín); oprava zabráni falošnému spojeniu tým, že žiadne nevznikne. To nie je chyba opravy, ale
hranica dôkazu: incidentový test ani 29-prípadový baseline nesmú byť čítané ako produkčné pokrytie.

## 8. Čo sa z týchto čísel nesmie vyvodiť

- **Nie je to recall.** Menovateľ sú zápasy, ktoré zberače práve mali; ponuka stávkoviek nie je
  overená (Nike/Stake pending, Fortuna `complete=false`, LIVE sa nezbiera).
- **Nie je to úplnosť.** Jedna snímka, jeden okamih; skupiny závisia od presných mien v tom okamihu.
- **LIVE nie je zmerané** (LIVE_ENABLED=0, receivers disabled, `FORTUNA_LIVE=0`, `TIPOS_LIVE_SEC=0`).
- **Chýbajúca hlavička/ref nie je dôkaz neexistencie zápasu.**
- **Prázdny register nie je register s revokáciami.** Budúce revokácie znížia počet skupín.
- 1 príležitosť je výsledok jedného okamihu pri `min_profit=0`; produkčná konfigurácia marží a
  limity ju môžu vyradiť. Nie je to očakávaná frekvencia.

## 9. Reprodukcia

```sh
PYTHONPATH=. venv/bin/python tools/identity_coverage.py --self-check   # syntetické asserts, oba poradia variantov
PYTHONPATH=. venv/bin/python tools/identity_coverage.py \
    --input /tmp/identity-production-evidence/raw2 \
    --json  /tmp/identity-production-evidence/coverage2.json \
    --compact /tmp/identity-production-evidence/compact2.json
```

`--input` = snapshoty `surebet-odds/1` (`kind=snapshot`, jeden prúd na knihu – duplicita zlyhá
hlasno). `--registry` = kópia registra (read-only); bez neho prázdny dočasný register. Výstup
`coverage2.json` obsahuje `meta.inputs` (sha256, `at`, health), `meta.limits`, po knihách
`collected/declared/pending`, `variants.{current,base,all_sportradar}.{identity,priced,publishable}`
a `overlap`. `compact2.json` je sanitizovaný vstup bez cien (hlavičky, refs, počty trhov) pre ďalšie
meranie.

Meranie trvá ~20 s, najviac pamäte berie Fortuna snapshot (138 MB JSON). Nástroj nemá sieťové volania.
`--self-check` prešiel na projekte `venv` aj na `uv run --no-project --python 3.11 --with-requirements
requirements.txt` (oba poradia variantov dávajú current=1, base=0).

## 10. Zachovanie dôkazov nad základom `6a67967`

**Menovatele.** 6116 sú zdrojové záznamy, nie 6116 známych reálnych zápasov; 5179 majú porovnateľnú hlavičku a 3769 aj použiteľný kurz. 4174 je počet presných hlavičkových kohort, nie nezávisle potvrdených inštancií. 1359 je počet zdieľaných hodnôt `(namespace, id)`, nie párov. Z toho **1197** je kandidátov s rovnakým športom a časom (287 s rovnakými stranami po normalizácii + 910 s odlišným zápisom strán). Ďalších 10 má rozporný čas a 152 nemá úplné hlavičky. Až resolver autorizoval 284 dvojčlenných skupín, teda 284 párov a 568 zdrojových členov. Skupina so štyrmi knihami by bola jedna skupina a najviac šesť párov. Bez auditovaného Fortuna scope nevznikla ani jedna skupina. Prienik hlavičiek ani ID nie je produkčný recall.

| Zdroj | Najsilnejší zachovaný identitný dôkaz a jeho obmedzenie |
|---|---|
| FortunaSK | Natívne fixture/tournament ID, explicitné HOME/AWAY ID (`ufo:team:*`), auditovaný event ref Sportradar v presných prúdoch. Novšia vetva už rolové ID mapuje; archívny export na `53342a86` ich ešte nemá. Raw vzorka má 128/128 natívnych ID; bez scoped väzby sa nedajú porovnať s inou knihou. |
| Tipos | Natívne `Id`, `CategoryPath` a auditovaný `StatisticsExternalId`/`ExternalID` podľa prúdu. Hlavička nesie mená, nie duálne rolové participant ID. Rozdielne názvy vyžadujú autoritatívnu väzbu, spoločný upstream nenahrádza overenie oboch strán. |
| NikeSK | `sportEventId` a `tournamentId`; novozachované `nike-betradar` iba pri menovite označenom trackeri s konzistentnými ID, inak `nike-statistics` pri dostupnom `statisticsId`. `externalReference` v HAR opakuje vlastné event ID. `betParticipants` obsahuje `team`/`player` ID bez spoľahlivej rolovej väzby, preto len diagnostický zoznam. Plné CDP odpovede dáta mali; historický export ich stratil pri mapovaní. Orezaný kompatibilný zber ich nemusí mať už na vstupe. |
| Stake | V dotazoch a retencii je `slug`, čas, mená/qualifier a cesta súťaže. Žiadny rolový participant ID, ani auditovateľný upstream event ID. GraphQL `markets.extId` sa zahadzuje pri skrátení a je identitou trhu, nie zápasu. URL prefix nie je doložený natívny participant/event identifikátor. Zber a trhový kontrakt Stake sa v tejto zmene nemenia. |
| Synottip | Natívne `Event.Id`/`CategoryPath`, `StatisticsExternalId` a `ExternalID` pôvodne len v `extra`; teraz deklarované v oddelených priestoroch `synottip-statistics` a `synottip-live-external`. Starých 25 číselných prienikov bolo naprieč fázami; nie sú auditom PREMATCH namespace. Archivovaný produkčný zdroj `401`, bez použiteľných dát. |
| TipsportSK / Chance | `matchId` a natívna súťaž; natívny detail Tipsportu môže poskytnúť `homeParticipants` / `visitingParticipants` s `entityTeamId`. PREMATCH plný detail ich prenesie, len pri zhodnej explicitnej role a mene. `8424987`: Viborg Ž `36207`, Esbjerg Ž `45703`. Orezaný detail ich neposkytuje; Chance je zrkadlo trhu, nie druhá autorita a jeho participant ID nie sú autorizované ako Tipsport ID. LIVE sa týmto nemení. |
| DOXXbet | Natívne `EventID`, `LeagueCupID` a názvy; v detaile aj surové `competitors`, bez doloženej väzby oboch rolí. `BetradarSportID` je šport, nie zápas. Archivovaný produkčný zdroj vypnutý. |
| Bet365 | `FI`/`OI` sú natívne identifikátory/aliasy zápasu, `CC`/`L3` súťaž, `N2`/`N3` mená. Zachované natívne záznamy nepreukazujú participant ID ani externý event namespace; produkčný receiver nie je v tejto snímke. |

**Niké offline doloženie.** Súkromný HAR z 18. 11. má 475 riadkov zápasov, 298 rôznych natívnych ID; v 280 riadkoch je `statisticsId` spolu s menovite označeným Betradar streamom s rovnakým `streamId`. Ani jeden riadok sa netýka dvoch incidentových ID. Pri presnom spojení s `raw2` podľa natívneho ID, športu, oboch názvov v poradí, času, súťaže a stavu je možné doplniť šesť historických hlavičiek:

| Natívny Niké zápas | Lokálne uložený `nike-betradar` |
|---|---:|
| `1016241339` Everton – FC Liverpool | `72221418` |
| `1016241345` Sunderland – Tottenham | `72221430` |
| `1016241337` Brighton & Hove – Newcastle Utd. | `72221414` |
| `1016241336` Arsenal FC – Manchester City | `72221412` |
| `1016241340` Fulham FC – Bournemouth | `72221420` |
| `1016241338` Crystal Palace – Hull City | `72221416` |

Po JSON roundtripe, `OddsStore`, `bridge`, resolveri a offline publikačnej bráne je výsledok **pred = po**:

| Overený pár | Šport | Hlavičkové skupiny | Skupiny s použiteľnými kurzmi |
|---|---|---:|---:|
| FortunaSK × Tipos | Futbal | 144 | 143 |
| FortunaSK × Tipos | Basketbal | 74 | 74 |
| FortunaSK × Tipos | Hokej | 41 | 41 |
| FortunaSK × Tipos | Volejbal | 15 | 15 |
| FortunaSK × Tipos | Hádzaná | 9 | 0 |
| FortunaSK × Tipos | Tenis | 1 | 1 |
| Všetky ostatné páry vrátane Niké a Stake | Všetky | 0 | 0 |
| **Spolu** | | **284** | **274** |

Offline bránou prešiel 1 tip. Negatívny experiment, ktorý dočasne povolil spoločný namespace iba pre týchto šesť Niké ID, obnovil **0** a vetoval dva páry s rozporným spoločným anchorom (`ufo:mtch:1y4-09j`/`3010452`, `ufo:mtch:1y4-09k`/`3010455`). Pravidlo sa nepridalo. Širší historický prienik 16 odlišných Niké ID s Fortunou (z toho 8 aj s Tiposom, len 13/16 s menovitým trackerom) je signál na audit. Jeden spoločný anchor mal posun 187 200 s. Ani dva výstupy toho istého upstreamu nie sú dva nezávislé doklady.

**Prečo nič nebolo bezpečne obnovené na reálnom vstupe.** V exporte neboli kladné dôkazy Niké/Stake; raw obnova zachová pole, ale nedokladá nezávislú mapu rolí ani dôveryhodnosť celého namespace. Kvalifikovaný import testom obnovil syntetický zápas so zamenenými stranami a rozdielnymi menami použitím šiestich scoped záznamov; po revokácii zanikol aj v teplej cache. To je overenie mechanizmu, nie dodatočný produkčný pár.

**Ďalší autorizovaný vstup.** Pre Niké: oficiálny crosswalk schémy trackera a nezávislý rozpis so stabilnými ID oboch účastníkov a súťaže, dočasne len konkrétne doložené kotvy. Pre Stake: zmluvný export alebo súkromná autorizovaná natívna vzorka detailu a katalógu s rolovými participant ID, event ID, súťažou a prípadným upstream mappingom; názvy a URL samy nestačia. Pre konfliktné výkopy: autoritatívna revízia rozpisu naviazaná na jednu nemennú inštanciu, jej predchádzajúci termín a oba natívne záznamy. Pre Tipos/Synottip: oddelené mapovania podľa fázy/prúdu, bez opakovania odmietnutého prístupu. Žiadna z týchto požiadaviek sa v tejto práci neposielala.

**Výkon na rovnakom `raw2`, Python 3.11.15, jeden beh na variant.** Časy zahŕňajú len merané operácie, RSS zahŕňa načítanie snapshotu. Obe revízie: 3769 priced zdrojových zápasov, 274 dvojíc a 1 vypočítaný tip.

| Scenár | `6a67967` wall / CPU / peak RSS | Kandidát wall / CPU / peak RSS |
|---|---|---|
| Cold | 4,337 s / 3,988 s / 1894,6 MiB | 2,868 s / 2,867 s / 1759,3 MiB |
| Warm | 0,340 s / 0,340 s / 1769,0 MiB | 0,347 s / 0,347 s / 1737,1 MiB |

Rozdiel približne 7 ms pri warm je jedno meranie, nie garantovaná regresia ani zlepšenie. Bootstrap sa nerobí v slučke scannera a doplnkové konfliktné polia sa vyhodnocujú len pri rozpore. Toto meranie neobsahuje sieť, browser ani zaťaženie produkčných služieb.
