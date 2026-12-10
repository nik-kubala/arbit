# Porovnávacia analýza párovania udalostí a riešenia identity: `surebettester` vs `surebet-scanner`

**Dátum:** 2026-12-04 · **Rozsah:** výskumná (strictly read-only) analýza párovania udalostí, cross-bookmaker identity a učenia mapovaní · **Podrobné benchmarkové dáta:** [`BENCHMARK_EVIDENCE.md`](./BENCHMARK_EVIDENCE.md)

---

## 1. Executive summary

**Hlavný záver:** Kamarátov systém (`surebettester`) nachádza výrazne viac surebetov z **dvoch oddelených dôvodov**, pričom samotný algoritmus párovania je až druhý v poradí:

1. **Procesné a pokryvné faktory (dominujú absolútnym číslam dnes):**
   - Náš produkčný `surebet-scanner` (`proxmox2`, commit `6776d710485e`) má aktuálne **overený matching recall presne 0,0 % (0 potvrdených párov a 0 publikovaných surebetov za posledných ~23 h / 18 880 vstupov)**. Príčina nie je zlý algoritmus, ale **kombinácia prázdneho registra identity** (`/var/lib/surebet-server/identity/match_registry.sqlite3` má 0 riadkov vo všetkých obsahových tabuľkách) **a výpadku Tiposu** (ACCESS-STOP od 30.11. 12:28) — jediná auditovaná externá kotva bez registra je `sportradar` pre `FortunaSK ↔ Tipos`.
   - Navyše **84,8 % kamarátových surebetov (263 z 310 za posledných ~5 dní) obsahuje stávkovku, ktorá u nás nie je aktívna** (Thunderpick 48,4 %, Tipsport 35,5 %, Tipos 33,5 %). Z trojice spoločných kníh `{Fortuna, Niké, Synottip}` v prematch režime pochádza len **35 z 310 (11,3 %)** kamarátových surebetov.
2. **Skutočný rozdiel v párovaní (po odfiltrovaní kníh, live a prázdneho registra):**
   - Na **identickom živom vstupe 5 734 reálnych prematch udalostí** (FortunaSK + NikeSK + Synottip) kamarátov `mergeBooks()` s 619 aliasmi spáruje **4 002 párov (1 908 skupín)** vs náš diagnostický matcher (`inspector/confidence.py`, profil `10b6b7e`) **3 161 párov (1 601 skupín)** — kamarát má o **+26,6 % vyšší recall (+872 overených TRUE párov, 0 FP vo vzorke)**, kým náš diagnostický engine zachytí **31 TRUE párov**, ktoré kamarát zahodí (najmä esports a false-marker veto).
   - Na **adversariálnom benchmarku 71 nezávisle overených prípadov (13 ťažkých kategórií)** dosahuje kamarát **98,6 % precision / 97,3 % recall (F1 0,979, 1 FP)** oproti našej diagnostike **87,8 % precision / 58,9 % recall (F1 0,705, 6 FP)** a nášmu produkčnému `resolve_verified` **0,0 % recall**.
3. **Mýtus o adaptívnom učení:**
   - **Ani jeden zo systémov nemá v produkcii fungujúce automatické adaptívne učenie.** Kamarátov „learning“ nie je strojové učenie ani runtime self-learning — je to **rýchla externá kurátorská slučka** (človek + Claude Code session sledujúca `not paired` logy a `pairing_doubts`, overujúca zmeny lokálnym A/B replayom a hot-reloadujúca globálny slovník `data/aliases.json`, ktorý za 12 dní narástol z ~8 na **619 záznamov**).
4. **Kľúčový objav pre okamžité odblokovanie nášho systému:**
   - Priama kontrola živých snapshotov na `proxmox2` preukázala, že **Fortuna `sportradar`, Niké `nike-betradar`/`nike-statistics` a Synottip `synottip-statistics` zdieľajú ten istý 8-miestny Sportradar/Betradar priestor: 4 386 spoločných cross-book ID, 0/4 386 konfliktov športu, 98,1–99,5 % zhoda presného času výkopu (`dt=0 s`), pokrývajúcich 85–96 % futbalu, hokeja, basketbalu, hádzanej a volejbalu.** Tento priestor dodnes nebol auditovaný ani zapojený v `identity.py`. Naopak **stolný tenis (100 %) a esports (100 %) nemajú žiadne externé kotvy** — tam rozhoduje normalizácia, vetá a kurátorovaný register.
5. **Strategické odporúčanie:**
   - Nekopírovať kamarátov bezstavový globálny aliasový model (ktorý má reálne FP riziká — globálne presakovanie medzi športmi, reťazené aliasy, vypnutý `pairingDoubts` gate od 3.12.).
   - **Spojiť naše silné jadro** (typovaný a rozsahovo viazaný SQLite register `match_store.py`, kompletné kliky s XOR-orientáciou, priebežná re-verifikácia v `publication.validate` a continuity tokeny) **s kamarátovou špičkovou menovou normalizáciou, lexikálnymi/štrukturálnymi vetami a rýchlou A/B-overenou kurátorskou slučkou** — a doplniť auditované Sportradar/Betradar kotvy + tvrdý favorite-agreement gate priamo do publikácie. **Nikdy nepovoliť auto-publish fast-path pre nikdy nevidených účastníkov bez registra/kotvy.**

---

## 2. Ako funguje párovací systém kamaráta (`surebettester`)

Overené na lokálnom archíve `assets/surebettester/` a živej produkcii (`ssh surebet_miro`, Mac-mini `/Users/richdotcom/surebet/surebettester`, `http://127.0.0.1:8080`). Z 81 `.js` súborov v `src/` bolo 79 zhodných; počas dňa 4.12. bol na produkcii live-editovaný aj `match.js` (pridané `linkGame()`, `leagueGender()` a doplnené ženské/rezervné markery) — produkcia beží z neverzionovaného working tree.

### Dátový tok

```mermaid
flowchart LR
  A["5 aktívnych browser kolektorov<br/>(Fortuna, Niké, Synottip, Tipos, Tipsport)<br/>raw mená, bez normalizácie"] --> B["cleanForSport()<br/>2way/3way kind filter"]
  B --> C["mergeBooks() v match.js<br/>stateless každých 5 s<br/>+ hot-reload data/aliases.json (619)"]
  C --> D["addDetails()<br/>detail trhy + swapSides()"]
  D --> E["findSurebets() v arb.js<br/>incoherent / ladder / stale / cross-line"]
  E --> F["scanner.js → SQLite + Telegram + CDP auto-bettor<br/>(pairing_doubts od 3.12. len diagnostika)"]
```

### Kľúčové mechanizmy a presné parametre

- **Vstup a zber (`src/providers/browser/<book>.js`, `browser/index.js:175-290`):** Kolektory emitujú surové mená zo stránky bez normalizácie. Športy mapujú na 16 kľúčov (`sports.js`, v produkcii aktívnych 8). Natívne externé ID (Sportradar apod.) **nepoužíva na párovanie vôbec** (`nikeId`/`tiposId` slúžia len na interný detail/dedup).
- **Normalizácia mien (`src/providers/browser/names.js:7-95`, `match.js:53-94`):** Memoizovaná pipeline (cache 20 000 záznamov):
  1. `preRaw()` (`names.js:74-85`): tenis `"Surname, First"` → `"Surname F."`, slovenské markery `ž.`→`women`, `rez.`/`rezervný tím`→`reserves`, `jun.`→`U20`, Niké vekový sufix `HIFK 20`/`Island 21`→`U20`/`U21`, odstránenie country kódov v zátvorke.
  2. Špeciálne latinské znaky (`ø→o æ→ae đ→d ł→l œ→oe þ→th ß→ss`) pred NFD stripovaním diakritiky (NFD ich nerozkladá).
  3. `canon()` (`names.js:88-95`): trilingválny (SK/CZ/DE/EN) slovník krajín (`PHRASES`, `WORDS`), miest (`mnichov→munchen`, `zahreb→zagreb`, `varsava→warszawa`, `charkov→kharkiv`, …) a klubových skratiek (`CLUBS`: `man city`, `sporting l`, `un berlin`). *(Pozn.: `names.js:1` uvádza, že základ vznikol portom nášho Python matchera v novembri 2026 a ďalej sa masívne rozvíjal.)*
  4. `tokens()` (`match.js:85-91`): odstráni `STOP` (52 klubových skratiek) a marker slová; `GENERIC` (37 slov ako `city`, `united`, `real`, `hapoel`, `maccabi`) vypadne len ak zostanú ≥2 špecifické tokeny.
- **Aliasy (`match.js:28-30, 269-285`):** `data/aliases.json` (619 záznamov živo) sa číta z disku **pri každom `mergeBooks()`**. Funkcia `al(n, league, sport)` robí presný a potom foldovaný lookup a **natvrdo prepíše** raw meno pred normalizáciou; potom doplní ligové markery (`LEAGUE_U`, `LEAGUE_RES`, `LEAGUE_W`, `WOMEN_LEAGUE`).
- **Časové okná (`match.js:15-24, 290-301`):**
  - `MAX_DT = 20 min` (default, a tvrdý strop pre `NO_WIDE = {tabletennis, esports, baseball}`),
  - `MID_DT = 75 min` (tenis, hokej, basketbal a youth/women/reserve ligy),
  - `MAX_DT_FULL = 3 h` (iba futbal a hádzaná mimo YWR líg, vyžaduje `fullMatch` oboch strán).
  - Live bez výkopu (`start == null`, napr. Bet365) páruje medzi live skupinami čisto menovo (`g.live && ev.live`, `match.js:297`).
  - Preložené zápasy nemajú osobitnú logiku (mimo okna sa nespárujú).
- **Generovanie kandidátov (`match.js:287-301`):** Sekvenčný greedy algoritmus O(E×G×M) bez invertovaného indexu; nad `MAX_DT` lacný pre-filter cez 2-písmenové transliterované prefixy oboch strán (`keysOf`, `match.js:264`). **Poradie kníh ovplyvňuje výsledok** (Tipsport ide prvý kvôli zobrazovacím menám, `browser/index.js:290`). Skupina povolí max. 1 udalosť na stávkovku (`g.books.has(ev.book)`).
- **Skórovanie a tvrdé vetá (`simHits`, `match.js:108-203`):**
  - Tvrdé veto (score 0): nesúhlas markerov (`u19/w/res/doubles/teamN/teamC/teamD`), nesúhlas `playerTag` v zátvorke (esports hráči vs country kódy `CC`), **`RIVAL` veto** (rovnaké mesto + súperiace slová `city`/`united`/`inter`/`real`), **place-word/`CITY` + `ctx` veto** (zhoda len na meste alebo slove zdieľanom oboma súpermi), v sólo športoch nezhoda iniciály s plným krstným menom (`Oracz J.` ≠ `Oracz Lukasz`) a `leagueGender` (živý patch 4.12.), v esports `gameOf()` + `linkGame()` (živý patch 4.12.).
  - Transliterácia `TR`/`TR1` (`zh→z, kh→h/k, ch→c, sh→s, ts→c, ph→f, th→t, y/j→i, w→v, c→k`), prefix ≥5 a jednopísmenový vnútorný preklep `lev1` pre slová ≥6 (`exactTok`, `match.js:126-130`).
  - **Prahy (`match.js:293, 326-349`):** tímové športy `need = 0,5` obe strany (aspoň jedna nesmie byť `thin` — jednoslovný čiastočný hit); sólo športy `need = 1,0` (všetky tokeny kratšieho mena musia sadnúť); swap vyžaduje `xh ≥ 0,8 && xa ≥ 0,8` a nesmie byť vyrovnaný so straight (`< 0,01` → `ambiguous`). Členská kontradikcia (`contra > agree` alebo `contra === agree && !agreeFull`) vetuje reťazenie A–B / B–C.
- **Orientácia (`swapSides`, `match.js:217-235`):** Otočí `home↔away`, selekcie (`1↔2`, `1X↔X2`, `H↔A`), prefixy `home_`/`away_`, zneguje handicap (`-o.point`) a uloží pôvodné `bookSel`/`bookPoint` + `swapped: true` pre klikanie v bettore.
- **Perzistentná identita a post-match poistky (`src/arb.js`, `src/db.js`):**
  - Žiadna perzistentná identita udalosti (`id = "${sport}:${home}:${away}:${start}"`, `match.js:366`).
  - Silné **cenové** filtre v `arb.js`: `dropIncoherent` (marža < 100 %), `dropLadderBreaks` + `selfLadderBreak` (monotónnosť .5 čiar), `dropStale` (double chance vs 1X2, konzistencia favorita v DNB/spreads), `crossLineDev` + `ladderShiftFit` (odlišuje posunutú celú ladder od chybne načítanej jednej čiary), `staleSister` (Tipos/Synottip zdieľaný feed), a re-verifikácia tiketu pred podaním v bettore.
  - **Kľúčové oslabenie identity od 2026-12-03 (`arb.js:13-16, 22-58`):** `pairingDoubts` (detekcia opačného favorita o >12 p.b. no-vig `P(home)` alebo zrkadlového fitu) a `flippedFavourite` sú po rozhodnutí používateľa **čisto diagnostické** — nikdy nevylúčia knihu ani nezablokujú surebet/auto-bet. Zapisujú sa len do SQLite tabuľky `pairing_doubts` (215–223 riadkov živo, 157 len 4.12., z toho 101 stolný tenis).

---

## 3. Ako funguje náš párovací systém (`surebet-scanner`)

Overené priamo na produkčnom serveri `ssh proxmox2` (4.12. ~21:00 CET) a proti byte-identickému git commitu `6776d710485e` (`fix/odds-store-continuity`, obsahujúcemu `6a67967`, `c5cc0ed`, `10b6b7e`, `4834469`).

### Nasadený runtime stav na `proxmox2`

| Služba | Efektívny kód (drop-in) | Stav | Poznámka |
|---|---|---|---|
| `surebet-server-scanner` | `6776d710485e` (`99-odds-continuity-release.conf`) | beží (PID 370875, ~0,94 core) | `MATCH_V2=0`, `MATCH_TIER3=0`, `MATCH_STORE=0`; publikuje **0 surebetov** |
| `surebet-server-inspector` | `6776d710485e` (`99-odds-continuity-release.conf`) | beží (PID 3743877, ~0,63 core, 3,2 GB RSS) | profil `Aktuálne pravidlá (10b6b7e)`, `compare.enabled=false` |
| `surebet-server-gateway` | **zmiešaný stav**: venv `94223a52ead0` + `PYTHONPATH=8055adb783da` (`99-zzzz-nike-freshness.conf`) | beží (PID 370851) | Nike/Synottip adaptéry z `8055adb783da` |
| `surebet-server-fortuna` | `5e41968d6129` | beží (`degraded`) | ~2 364 prematch fixtures |
| `surebet-server-tipos` | — | **inactive (dead)** | `ACCESS-STOP` od 30.11. 12:28 (IP blok) |

Aktívne stávkovky dodávajúce dáta sú iba **3 (všetky prematch)**: FortunaSK (~2 364 fixtures, medián veku 433 s), NikeSK (~1 695, 55 s), Synottip (~2 887, 257 s). Tipsport je `rate_limited` (429 od 27.11.), Stake a DOXXbet operátorsky vypnuté, Chance 403, Tipos mŕtvy.

### Dvojkoľajná architektúra: Publikácia vs Diagnostika

```mermaid
flowchart LR
  A["Kolektory → OddsStore (store.py)<br/>continuity tokeny + identity index"] --> B["/odds/v1/changes → bridge.py<br/>native_event (refs, participant_ids, squad)"]
  B --> C["PRODUCTION PUBLISH PATH<br/>matcher.resolve_verified()<br/>exact_name + exact float start + contexts"]
  C --> D["match_registry.sqlite3 (v28)<br/>AKTUÁLNE 0 RIADKOV"]
  C --> E["publication.validate()<br/>re-verifikácia nôh, orientácie a continuity"]
  E --> F["0 overených párov → 0 publikovaných surebetov"]
  B --> G["INSPECTOR DIAGNOSTIC PATH (nepublikuje)<br/>inspector/confidence.py (10b6b7e)<br/>fuzzy skóre + complete clique + XOR orientácia"]
  G --> H["~1 532 skupín / ~2 966 párov / vstup<br/>1 024 provisional príležitostí za 23 h"]
```

### Presné mechanizmy nasadeného kódu

1. **Aktívna publikačná cesta — `matcher.resolve_verified()` (`surebet/matcher.py:2094-2191`):**
   - Starý fuzzy matcher (`merge_sources`, tiery 0–3, statické `CLUB_ALIASES`/`COUNTRIES_CS`) je v produkcii **mŕtvy kód** (beží len v diagnostickom `_match_diff`).
   - Každý natívny zápas prejde cez `identity.fixture_evidence()` (`surebet/identity.py:263-375`): vytvorí `FixtureEvidence` s kľúčom `instance = (sport, live, exact_float_start, sorted_sides)`.
   - `exact_name()` (`identity.py:173-175`) robí iba NFC lowercase a kolaps medzier — **zachováva diakritiku, interpunkciu aj celý pôvodný pravopis, žiadna fuzzy normalizácia**.
   - **Autorizačné kontexty (`FixtureEvidence.contexts`, `identity.py:190-196`):** kohorta rovnakých inštancií sa zlúči iba ak má ≥2 členov s neprázdnym prienikom `contexts` (`_cohort_evidence`, `matcher.py:1872-1885`). Kontext vzniká iba z:
     1. **Auditovanej externej kotvy** — bez registra je to výhradne `_AUDITED_SPORTRADAR` (`identity.py:199-200`), ktorý pokrýva len `FortunaSK` a `Tipos`; alebo
     2. **Kanonickej súťaže z registra**, ale iba ak sú v `verified_binding` namapovaní **všetci účastníci aj súťaž**.
   - Výsledok pri prázdnom registri a mŕtvom Tipose: aj dva byte-identické zápasy s identickým výkopom dostanú prázdne `contexts` → rozhodnutie `identity_insufficient_or_competing`, solo event s `identity_proof=None` → **0 overených párov**.
   - **Orientácia a re-verifikácia (`matcher.py:1830-1837, 1892-1913`, `surebet/publication.py:31-90`):** presná zhoda poradia strán (`same`/`swapped`), pri publikácii sa celá skupina znova odvodí z natívnych udalostí a čerstvého registra a overí sa každá noha, jej objekt kurzu, orientácia, čerstvosť a continuity token `(bookmaker, source, rev)` proti živému `OddsStore`.
   - **Konflikty a poistky:** duplicitné ID blokujú všetky inštancie (`matcher.py:2101-2116`); `identity_extra_refs`/`identity_extra_headers` fungujú ako veto; `SquadClass` (`identity.py:74-93`) oddeľuje pohlavie/vek/rezervy s ochranou pred ligovými názvami (`Serie B` ≠ B-tím) a hráčskymi iniciálami; `spelling_tolerance=true` (`matcher.py:2131-2133`) zjemňuje kotvový nesúlad neoverených mien z `distinct` na `ambiguous` (ale pár nevytvorí); `arbitrage.py:192-199, 296-319` kontroluje `book_family`, `flipped_books` (FLIP_RATIO 1,5) a kompatibilitu vyhodnotenia (`settlement`).
2. **Diagnostická cesta v Inspectore — `inspector/confidence.py:165-457` (nikdy nepublikuje):**
   - Párové skóre `_assessment()` (0–99 bodov): podobnosť mien (`_name_quality`), výkop (`delta == 0` → +12, `≤60 s` → +8, `≤300 s` → +3), názov súťaže (+8/+3), `SquadClass` (+3), kotva (+5), kontrola live skóre.
   - **Štrukturálne čisté zhlukovanie (`confidence.py:401-456`):** komponent grafu sa akceptuje len ako **úplná klika** (každý s každým), s **unikátnou rodinou stávkovky** na člena, bez konfliktov inštancií/kotiev/deny-override a s **XOR-tranzitívnou konzistenciou orientácie** (`reversed[a] ^ reversed[b]`). Podporuje `witness_veto` (v produkčnom profile `10b6b7e` vypnuté = `false`; v shadow `c5cc0ed` zapnuté = `true`, shadow pruh je však vypnutý).
   - **Výpočtová cena v produkcii:** Inspector vyhodnocuje vstup za p50 **8,17 s** (CPU 6,85 s/vstup, input lag p50 11,1 s), hoci samotný teplý matching na 5 734 udalostiach trvá len **0,23 s** — väčšinu CPU spotrebúva opakované prepočítavanie arbitráží a sprievodná réžia v Inspectore.

---

## 4. Ako každý systém učí a opakovane používa mapovania

**Hlavné zistenie:** Predpoklad, že kamarátov systém má automatické adaptívne učenie, sa **nepotvrdil**. Oba systémy sú dnes v produkcii **bez automatického učenia** — líšia sa tým, že kamarát má **aktívnu externú kurátorskú slučku**, kým náš prepracovaný register je **úplne prázdny a bez UI**.

| Dimenzia | Kamarát (`surebettester`) | Náš systém (`surebet-scanner`, `6776d710485e`) |
|---|---|---|
| **Čo sa perzistuje** | `data/aliases.json` (619 záznamov živo): `raw_name → canonical_name` | `match_registry.sqlite3` (schéma v28: `entity`, `verified_binding`, `participant_alias`, `identity_candidate`, `override`, `review_item`) — **0 riadkov živo** |
| **Typ mechanizmu** | **Ručný + LLM-asistovaný (Claude Code) kurátorský slovník** + ručne dopĺňané heuristiky v `names.js` | **Navrhnutý kurátorovaný register + vypnutý koroboračný modul** (`MATCH_STORE=0`, legacy `learn_alias_from_corrob` je mŕtvy kód) |
| **Ako vznikajú nové mapovania** | V kóde **neexistuje writer**. Externá Claude Code session (`watch.sh`) číta `not paired` logy a `pairing_doubts`, validuje dávky lokálnym A/B replayom (`ab.js`) na snapshot och `data/<book>-odds.json` a dávkovo zapisuje (`apply-aliases.js`: ~8 dňa 22.11. → 543 → 551 → 587 → **619** dňa 4.12.) | CLI `identity_registry_cli.py` (vyžaduje `--provenance --author --authority --source-record --origin`) + návrhy `_identity_proposals()` (`matcher.py:2060-2091`), ktoré majú **cold-start deadlock**: vyžadujú spoločnú kotvu A už namapovaného účastníka → pri prázdnom registri nevznikne ani jeden návrh |
| **Vplyv na budúce zápasy** | **Tvrdý prepis pred normalizáciou** (`al()` v `match.js:280`), hot-reload bez reštartu. Absolútna priorita | Kanonická identita `("mapped", canonical)` v `FixtureEvidence`; spolu s namapovanou súťažou autorizuje publikáciu |
| **Rozsah (scope)** | **Globálny a symetrický** — platí pre každú stávkovku, súťaž aj **každý šport** | **Striktný scope** `(bookmaker, source, sport, kind, native) → canonical` (pri auto-learningu bez súťaže hrozí kolízia rovnomenných klubov v športe) |
| **Dôkaz, váha, expirácia** | Žiadne počítadlo pozorovaní, žiadna confidence, žiadne TTL, žiadna revokácia v kóde | Schéma má provenance, `active`, `valid_until`, `override` (deny/alias block); `learn_alias_from_corrob()` má prahy koroborácie a `_lexical_link`/`_short_subset`/`squad` filtre — **všetko neaktívne v prod** |
| **Ochrana proti kontaminácii** | **Takmer nulová:** 3 reťazené aliasy živo (`Fakel Novy Urengoy→Fakel→HK Fakeľ Jamal`), 6 historických ručných opráv `retarget` (napr. `Red Bull Hockey Juniors`, `Schio ž.`), podozrivé živé záznamy (`BO Ostrava→Vitkovice`, `ASD Geas Basket→San Giovanni`) | **Silná architektonicky** (provenance, deny override, žiadne string-to-string reťazenie), ale bez UX/bootstrapu nefunkčná v praxi |
| **Iná spätná väzba** | `live-pauses.json` (24 h) / `self-limits.json` (12 h) / `bets` blokujú len **stávkovanie**, nie párovanie; `claude-inbox` (77 súborov) posiela chyby do Claude session | Žiadna UI/API spätná väzba v Inspectore (`server.py:63-205` má len životný cyklus profilov, nie confirm/reject mapovania) |

---

## 5. Priame architektonické porovnanie

| Oblasť | `surebettester` (kamarát) | `surebet-scanner` (náš — `resolve_verified` / `confidence.py`) |
|---|---|---|
| **Filozofia** | Recall-first pragmatizmus; ochrana hlavne na cenovej vrstve a bettor tikete | Precision-first dôkazová identita; tvrdá brána pred publikáciou |
| **Perzistentná identita udalosti** | Žiadna (syntetické `sport:home:away:start` každý scan) | `verified-event:…` + `EventIdentityProof` + `match_registry.sqlite3` |
| **Externé ID (Sportradar apod.)** | Nepoužíva | Používa (`_AUDITED_SPORTRADAR`), ale len Fortuna↔Tipos (4 386 ID s Niké/Synottipom nevyužitých!) |
| **Normalizácia mien** | Špičková: SK/CZ/DE/EN krajiny a mestá, `preRaw` (`ž.`, `rez.`, `20`, `Surname, First`), `TR/TR1`, `lev1` | `resolve_verified`: **žiadna** (`exact_name`). Diagnostika: chýba slovník krajín/miest, transliterácia aj iniciály↔plné meno |
| **Lexikálne & štrukturálne vetá** | `RIVAL`, `CITY`, `ctx`, `teamN/C/D`, `playerTag`, `gameOf`+`linkGame`, `leagueGender`, hard `mk(a)!==mk(b)` | `SquadClass` + `division` strip, ale `unknown vs B` len *ambiguous* (FP!); chýba `RIVAL`/`CITY`/esports game titul |
| **Časová tolerancia** | Športovo adaptívna: 20 min / 75 min / 3 h (`fullMatch`), `NO_WIDE` pre TT/esports/baseball; live `null` = čisto menovo (riziko!) | `resolve_verified`: **presný float `start` (`dt == 0.0`)**. Diagnostika: pevné `window_sec = 300 s` |
| **Zhlukovanie viacerých kníh** | Greedy sekvenčné O(E×G×M), závislé od poradia kníh; `contra` hlasovanie | **Kompletná klika + unikátna rodina + XOR orientácia** (štrukturálne odolné proti reťazeniu) |
| **Detekcia otočeného favorita** | `pairingDoubts` / `flippedFavourite` — **vypnuté na diagnostiku od 3.12.** | `arbitrage.flipped_books` existuje, ale **chýba priamo v `publication.validate`** |
| **Čerstvosť & kontinuita** | `maxOddsAgeSec 300`, bez continuity tokenov (spolieha sa na re-read tiketu) | Per-market TTL + `OddsStore` tombstony + continuity tokeny re-overené v `publication.validate` |
| **Rýchlosť matchingu (5 734 ev.)** | 0,31–0,32 s wall (0,45 s CPU) | 0,09–0,21 s (`verified`) / 0,23–0,24 s (`diag` teplý, ~2 s studený) — **rýchlosť nie je príčina rozdielu** |

---

## 6. Konkrétne príklady rozdielnych výsledkov párovania

Všetky príklady sú nezávisle overené (zdrojový kód + živé produkčné snapshoty z 4.12. + adversariálny korpus v [`BENCHMARK_EVIDENCE.md`](./BENCHMARK_EVIDENCE.md)):

| Kategória výsledku | Konkrétny príklad | Výsledok (Kamarát vs Náš) | Presný mechanizmus |
|---|---|---|---|
| **Obaja správne spárujú** | `ŠK Slovan Bratislava` (Fortuna) × `Slovan Bratislava` (Niké, Synottip) | Kamarát: MATCH · Náš diag: MATCH *(verified: 0 kvôli prázdnemu registru)* | Zhodné jadro tokenov, `dt = 0 s`, bez konfliktu triedy (3 130 spoločných párov živo). |
| **Kamarát správne spáruje, my nie (jazyky/exonymá)** | `Severné Macedónsko` × `North Macedonia`; `1. FC Köln` × `FC Cologne` | Kamarát: **TRUE MATCH** · Náš diag: **MISS** (`nq = 0`) | `names.js` má trilingválnu tabuľku `PHRASES`/`WORDS`; náš `_name_quality` nemá slovník krajín/miest. |
| **Kamarát správne spáruje, my nie (iniciály/formát)** | `Velebil L.` × `Velebil, Lukas` (TT Czech Liga Pro, živý pár) | Kamarát: **TRUE MATCH** · Náš diag: **MISS** (`nq = 0`) | `preRaw` prekonvertuje `Surname, First` → `Surname F.` a overí zhodu iniciály; náš engine nevie spárovať iniciálu s celým krstným menom. |
| **Kamarát správne spáruje, my nie (čas/markery)** | `Carolina Hurricanes – Toronto` (`dt = 420 s`, identické mená); `Dinamo Moskva ž.` × `Dinamo Moskva [Superliga, ženy]` | Kamarát: **TRUE MATCH** · Náš diag: **MISS** | Náš pevný gate `window_sec = 300 s` zahodí 420 s; ženský marker v mene vs v lige nesadne do `_name_quality` (197/872 stratených živých párov má `ž.`-marker). |
| **My spárujeme (diag), kamarát minie** | `T1 – Movistar KOI` (`[RB League of Its Own]` × `[League of Legends]`); `Earthfriends Tokyo` × `Earthfriends Tokyo Z`; `Hap.Haifa – Mac.Haifa` × `Hapoel Haifa – Maccabi Haifa` | Náš diag: **TRUE MATCH** (31 živých párov, 0 FP) · Kamarát: **MISS** | (1) Kamarátov `GAMES` regex nepozná turnaj → titleless veto; (2) trailing `Z` v mene japonského klubu vyvolá falošný women-marker; (3) `ctx` veto na spoločnom slove `haifa` + krátka skratka `hap`. |
| **Kamarát vytvorí FP (adversariál)** | `Novyj Urengoj` × `FC Fakel Voronezh` (futbal, `ali6`) | Kamarát: **FP MATCH** · Náš: **REJECT** | Globálny alias `Novyj Urengoj → Fakel` (kurátorovaný pre volejbal) presiakne do futbalu, kde `fakel` je podmnožina `fc fakel voronezh`. |
| **Náš systém vytvorí FP (diagnostika)** | `Team Liquid` (CS2) × `Team Liquid` (LoL, score 79); `FC Barcelona` × `FC Barcelona B` (73); `Man City` × `Man United` (46); `Real Madrid` × `Real Sociedad` (37); `PSG` × `Paris FC` (60) | Náš diag: **6 FP** *(nepublikované len preto, že verified je 0 %)* · Kamarát: **0 FP** (všetky správne zamietol) | Náš engine: (1) nepozná herný titul esports; (2) `unknown vs b` v `SquadClass` je len *ambiguous* a fuzzy skóre (`ratio ≥ 0,84`) ho prehlasuje; (3) chýba `RIVAL`/`CITY` veto. |
| **Náš historický produkčný FP** | `Telford – South Shields` (+30 %), `Oxford City – Southport` (+29–33 %, FortunaSK + NikeSK, 28.11. v `surebets_history.jsonl`) | Publikované pred `6a67967` | Chýbajúca verifikácia identity a príliš voľné párovanie/orientácia pred zavedením `resolve_verified`. |
| **Obaja správne zamietnu ambiguitu** | TT rematch 45 min, MLB doubleheader 3 h, `Plíšková Ka.` vs `Kr.`, `Wang X.` vs `Y.`, `Oracz J.` vs `Lukasz`, `Japonsko 1` vs `2`, `NaVi` vs `NaVi Junior`, `Chelsea (Hurricane)` vs `(Holis)` | Obaja: **CORRECT REJECT** | Obaja držia prísne pravidlá pre iniciály, dvojhry, tímové čísla a rematche v rámci okna. |
| **Kurátorský alias výrazne pomôže** | `Singida Black Stars` = `Ihefu SC` (klub premenovaný 2024); `Celta Fortuna` = `Celta Vigo B`; `Red Bull Hockey Juniors` = `Red Bull Salzburg II`; `JYP` = `Jyväskylä` | Kamarát + aliasy: **+75 TRUE živých párov** (+7 TP v korpuse) | Stringovo neprepojiteľné názvy vyrieši kurátorovaný záznam v `aliases.json` (78/78 overených ako TRUE). |
| **Zlý / asymetrický alias škodí** | Živé straty **11 TRUE párov** (`Sporting CP → Sporting Lisbon` zničí `Sporting CP ž.`, `EK Zeller Eisbaren → EK Zell am See` zmaže token `zeller`, `Young Violets → Austria Wien II` zmení squad na rezervu) + 3 reťaze (`Fakel Novy Urengoy → Fakel → HK Fakeľ Jamal`) | Kamarát bez aliasov: **MATCH** · S aliasmi: **MISS** alebo **FP** | Jednopriechodový string-to-string prepis bez entity ID a bez scope zničí symetriu, ak druhá strana obsahuje sufix (`ž.`) alebo diakritiku. |
| **Živý `pairing_doubts` alarm bez blokovania** | `Pigossi L. – Oz I.` (WTA Quito): Fortuna výkop `+60 min` oproti 3 knihám, `P(home)` Fortuna 0,611 vs medián 0,485 | Kamarát: **zlúčené cez `MID_DT = 75 min`, neblokované** | `pairingDoubts` od 3.12. len loguje (`arb.js:13`), takže nekonzistentný výkop a favorit prejdú až do surebetu/bettora. |

---

## 7. Porovnanie presnosti, recallu a správnosti

### 7.1 Separácia confounderov (prečo kamarát publikuje viac surebetov)

Z **310 produkčných surebetov** v kamarátovej DB (posledných ~5 dní):

| Filter / Kohorta | Počet | Podiel | Vplyv na rozdiel oproti nám |
|---|---:|---:|---|
| Všetky kamarátove surebety | 310 | 100,0 % | — |
| Obsahujú **Thunderpick** (krypto, nemáme) | 150 | **48,4 %** | čisto pokrytie kníh |
| Obsahujú **Tipsport** (u nás 429 od 27.11.) | 110 | **35,5 %** | dostupnosť zberu |
| Obsahujú **Tipos** (u nás ACCESS-STOP od 30.11.) | 104 | **33,5 %** | dostupnosť zberu |
| **Iba spoločná trojica `{Fortuna, Niké, Synottip}`** | **47** | **15,2 %** | z toho **35 (11,3 %)** prematch |
| Live surebety (náš prod je prematch-only) | 19 | 6,1 % | chýbajúci live zber |
| Profit gate (kamarát prematch ≥ 3,0 %) | 35/35 | — | 96 % (131/136) našich diag. príležitostí má profit < 3 % (medián **0,34 %**, p90 1,5 %) |
| **Náš prázdny register (`verified_binding = 0`)** | **0** | **0,0 %** | blokuje **100 %** publikácie aj na spoločnej trojici |

### 7.2 Identický vstup — živá produkčná snímka (5 734 prematch udalostí, 3 zdieľané knihy)

Snapshot 2026-12-04T20:26–20:27Z (FortunaSK 1 866 + NikeSK 1 450 + Synottip 2 418), spustené lokálne na produkčnom kóde oboch systémov:

| Konfigurácia | Skupiny (≥2 knihy) | Cross-book páry | Wall čas (teplý) | Poznámka |
|---|---:|---:|---:|---|
| **A.** Náš `resolve_verified` (prod, prázdny register) | **0** | **0** | 0,09–0,21 s | 2 921 `ambiguous` rozhodnutí (`2 197` candidate + `724` insufficient) |
| **B.** Náš Inspector diag `10b6b7e` (`witness_veto=false`) | 1 601 | 3 161 | **0,23–0,24 s** | studený štart ~2,0 s |
| **C.** Náš Inspector shadow `c5cc0ed` (`witness_veto=true`) | 1 601 | 3 161 | 0,23 s | bitovo zhodné s B (1 prúd/kniha) |
| **D.** Kamarát `mergeBooks` + **619 live aliasov** | **1 908** | **4 002** | **0,31–0,32 s** | 0,45 s CPU; +872 TRUE nad B, −31 oproti B |
| **E.** Kamarát `mergeBooks` **bez aliasov** (0 záznamov) | 1 894 | 3 938 | 0,32 s | delta aliasov: **+75 TRUE zisk, −11 TRUE strata** |

- **Nezávislá verifikácia vzoriek:** 25/25 `D-only` = TRUE (0 FP), 61/61 `B-only` = TRUE (0 FP), 78/78 alias zisk = TRUE (0 FP), 11/11 alias strata = TRUE poškodené aliasom.
- **95 % z 872 `D-only` párov (828/872) malo `dt = 0 s`** — naša strata recallu na reálnych dátach je z **95 % normalizácia mien/aliasy** a iba z **5 % (44/872) časové okno 300 s**.

### 7.3 Adversariálny benchmark — 71 nezávisle overených prípadov (13 ťažkých kategórií)

| Engine | TP | FN | FP | TN | Precision | Recall | F1 | Correct Rejection |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **A.** Náš `resolve_verified` (prod) | 0 | 73 | 0 | 34 | — | **0,0 %** | — | 100,0 % *(triviálne)* |
| **B/C.** Náš Inspector diag (`10b6b7e` / `c5cc0ed`) | 43 | 30 | **6** | 28 | 87,8 % | **58,9 %** | 0,705 | 82,4 % |
| **D.** Kamarát `mergeBooks` + aliasy (619) | 71 | 2 | **1** | 33 | **98,6 %** | **97,3 %** | **0,979** | **97,1 %** |
| **E.** Kamarát `mergeBooks` bez aliasov | 64 | 9 | **1** | 33 | 98,5 % | **87,7 %** | 0,928 | 97,1 % |

*Rozdiel D vs E potvrdzuje prínos známych aliasov (+9,6 p.b. recallu na ťažkých prípadoch), ale zároveň ukazuje, že samotná kamarátova normalizácia + vetá bez jediného aliasu (E: 98,5 % precision / 87,7 % recall) drvivo poráža náš súčasný diagnostický scorer (B: 87,8 % / 58,9 %).*

### 7.4 Nevyužitý potenciál externých kotiev v našej produkcii (živý snapshot 4.12.)

| Pár externých namespaces | Zdieľaných ID | Konflikt športu | `dt = 0 s` | ≥2 spoločné tokeny |
|---|---:|---:|---:|---:|
| Fortuna `sportradar` ∩ Niké `nike-betradar` | **1 191** | **0 / 1 191** | 98,1 % | 95,5 % |
| Fortuna `sportradar` ∩ Synottip `synottip-statistics` | **1 818** | **0 / 1 818** | 98,7 % | 95,9 % |
| Niké `nike-betradar` ∩ Synottip `synottip-statistics` | **1 377** | **0 / 1 377** | 99,5 % | 96,7 % |
| **Spolu (vrátane `nike-statistics`)** | **4 386** | **0 / 4 386** | **98,8 %** | **95,5–96,7 %** |

*Pokrytie kotvami: 85 % futbal, 92 % basketbal/hádzaná, 96 % hokej, 89 % volejbal, 51 % tenis — ale **0 % stolný tenis (151/151)** a **0 % esports (98/98)**. V 53/4 386 prípadoch (1,21 %) je `dt ≠ 0`, vrátane jednej 19,5 h anomálie (ref `73068264`, Real Madrid Castilla – Real Jaen = preložený zápas so zachovaným ID). Participant ID (`ufo:team:*` vs `team:*`) sa neprekrývajú (0 zhôd).*

---

## 8. Silné a slabé stránky oboch systémov

### Kamarátov systém (`surebettester`)

| Silné stránky | Slabé stránky a riziká správnosti |
|---|---|
| **Vynikajúca menová normalizácia** (`names.js` + `TR/TR1`/`lev1` + `preRaw`): 87,7 % adversariálny recall aj s 0 aliasmi, +27 % živých párov oproti našej diagnostike. | **Globálny nescopovaný `aliases.json` bez entity ID**: cross-sport FP (`Novyj Urengoj→Fakel`), 3 reťazené aliasy, 11 stratených TRUE párov asymetriou, mutácia squad triedy (`Young Violets→Austria Wien II`). |
| **Tvrdé doménové vetá** (`RIVAL`, `CITY`, `ctx`, `teamN/C/D`, `playerTag`, `gameOf`/`linkGame`, `leagueGender`, striktné `mk(a)!==mk(b)`): 0 z našich 6 adversariálnych FP. | **Oslabená ochrana identity od 3.12.**: `pairingDoubts`/`flippedFavourite` sú len diagnostika (`arb.js:13`), 157 alarmov/deň neblokuje auto-bet (napr. Pigossi–Oz s +60 min posunom). |
| **Rýchla kurátorská slučka s A/B replayom**: nárast 8 → 619 aliasov za 12 dní, okamžitý hot-reload bez reštartu. | **Bezstavové greedy zhlukovanie O(E×G×M)**: závislé od poradia kníh, náchylné na prvotné zachytenie zlým členom bez re-splitu; live `start == null` páruje čisto menovo (riziko TT rematchov). |
| **Silná cenová validácia (`arb.js`)**: ladder monotónnosť, `crossLineDev` + `ladderShiftFit`, `dropIncoherent`, re-read tiketu pred podaním. | **Žiadna perzistentná identita, žiadne externé ID, neverzionovaný live-editovaný kód**: krehká dlhodobá údržba (desiatky `.bak-*` súborov, `Earthfriends Tokyo Z` false marker). |

### Náš systém (`surebet-scanner`, `6776d710485e`)

| Silné stránky | Slabé stránky a úzke hrdlá recallu |
|---|---|
| **Architektonicky čistá dôkazová identita**: striktné oddelenie *candidate similarity* vs *verified identity* vs *settlement compatibility*; priebežná re-verifikácia a continuity tokeny v `publication.validate`. | **0,0 % overený recall v produkcii (cold-start deadlock)**: prázdny `match_registry.sqlite3` + neauditované Nike/Synottip kotvy + chýbajúce UI pre schvaľovanie + návrhy vyžadujúce už namapovaného účastníka. |
| **Kompletná klika + unikátna rodina + XOR orientácia** (`inspector/confidence.py:401-456`): štrukturálne bráni reťazeniu A–B / B–C a order-dependence. | **6 vážnych FP v diagnostickom scoreri (`confidence.py`)**: chýba esports herný titul, `unknown vs B` squad je len *ambiguous* (Barcelona×Barcelona B = 73), chýba `RIVAL`/`CITY` veto. |
| **Typovaný, verzovaný a revokovateľný register** (`match_store.py` schéma v28, provenance, deny overrides, lineage kontrola) — pripravený na bezpečný rast. | **Chudobná menová vrstva**: `resolve_verified` používa holé `exact_name`; diagnostike chýbajú krajiny/mestá, transliterácia aj iniciály↔celé mená (strata 828 živých párov s `dt=0 s`). |
| **Kvalitné infraštruktúrne poistky**: per-market TTL (oprava 6776d71), `book_family`, `OddsStore` tombstony, čistá git história a testy. | **Príliš krehký presný float `start` a tvrdý `anchor_conflict`**: 1,21 % zdieľaných kotiev s `dt≠0` (vrátane preložených zápasov) navždy zablokuje skupinu ako `distinct`; chýba favorite-agreement gate v `publication.validate`; Inspector má p50 compute 8,17 s. |

---

## 9. Odporúčaná kombinovaná architektúra

Cieľ: dosiahnuť **recall porovnateľný alebo vyšší ako `surebettester`**, ale pri **striktnom zachovaní našej dôkazovej správnosti** a bez kontaminačných pascí globálnych aliasov.

```mermaid
flowchart TB
  subgraph S1["1. Zber & Normalizácia kandidátov (inšpirované kamarátom, adaptované)"]
    N1["Natívne eventy + extrakcia esports game titulu v adaptéroch"] --> N2["Normalizácia pre kandidátov:<br/>preRaw + canon (SK/CZ/DE/EN) + TR/TR1 + lev1"]
    N2 --> N3["Tvrdé vetá kandidátov:<br/>Squad hard-veto (unknown vs B/U/W) · RIVAL · CITY/ctx · gameOf · solo initials"]
  end
  subgraph S2["2. Dvojvrstvová rezolúcia identity (naše jadro + oprava deadlocku)"]
    N3 --> I1["A. Auditované externé kotvy<br/>sportradar ≡ nike-betradar ≡ nike-statistics ≡ synottip-statistics<br/>(tri-way: dt≤120s+mená = kotva · malý dt = neutrálne · veľký+rozpor = distinct)"]
    N3 --> I2["B. Typovaný SQLite register (v28)<br/>(bookmaker, source, sport, [game], kind, native) → canonical_entity_id<br/>(žiadne string-to-string reťazenie, valid_until pre participant_id)"]
    N3 --> I3["C. Kompletná klika + unikátna rodina + XOR orientácia<br/>+ bucket časová tolerancia (športovo viazaná)"]
  end
  subgraph S3["3. Riadené učenie & kurátorovanie (bez kaskádových chýb)"]
    I1 --> L1["Corroborated auto-learning:<br/>K≥2 rôzni súperi + časový odstup + nezávislá kotva/kurátorovaný partner<br/>→ shadow okno N použití → promotion (quarantine pri 1. rozpore)"]
    I3 --> L2["Inspector Review Queue UI + offline A/B replay gate<br/>(1-klik Approve/Reject/Deny s náhľadom získaných/stratených párov)"]
    L1 --> I2
    L2 --> I2
  end
  subgraph S4["4. Publikačná & arbitrážna brána (tvrdá, oddelená od podobnosti)"]
    I1 & I2 & I3 --> P1["publication.validate():<br/>1) Verified identity (register ALEBO auditovaná kotva)<br/>2) Kickoff-span konzistencia v klike<br/>3) Prematch timestamp-aligned favorite-agreement (|ΔP|≤0.12 / no flip)<br/>4) Continuity tokeny + čerstvosť + book_family"]
    P1 --> P2["Settlement compatibility (samostatná vrstva) → Publikácia"]
  end
```

### Rozhodovacia matica: prevziať / adaptovať / vyhnúť sa / zachovať

| Zdroj | Rozhodnutie | Konkrétne mechanizmy |
|---|---|---|
| **Z nášho systému ZACHOVAŤ** | Zachovať bez zmeny filozofie | Oddelenie *candidate similarity* / *verified identity* / *settlement compatibility*; typovaná SQLite schéma v28 (`verified_binding`, `override`, provenance); kompletná klika + unikátna rodina + XOR orientácia (`inspector/confidence.py`); `publication.validate` s continuity tokenmi a per-market TTL; `book_family`. |
| **Z nášho systému OPRAVIŤ** | Opraviť úzke hrdlá a FP diery | Rozšíriť `_AUDITED_SPORTRADAR` o NikeSK/Synottip s trojstavovým `dt` pravidlom; pridať tvrdé vetá do `_name_quality`/assessment (esports titul, `unknown vs B` pre tímy, `RIVAL`/`CITY`); nahradiť krehký exact-float `start` stupňovanou časovou toleranciou; pridať favorite-agreement + kickoff-span gate priamo do `publication.validate`; odblokovať `_identity_proposals` a vybudovať Review UI. |
| **Od kamaráta PREVZIAŤ A ADAPTOVAŤ** | Prevziať ako feature do kandidátovej/návrhovej vrstvy | `preRaw` + `canon` (SK/CZ/DE/EN krajiny a mestá) + `TR/TR1` + `lev1` (opraviť false-marker na trailing `Z` typu `Earthfriends Tokyo Z`); `RIVAL`, `CITY`, `ctx`, `teamN/C/D`, `playerTag`, `leagueGender`, `gameOf`+`linkGame`; športovo adaptívne časové okná (len pre kandidátov a kotvy s kontrolou konzistencie v klike); **kurátorský workflow s povinným offline A/B replayom** pred zápisom dávky. |
| **Od kamaráta VYHNÚŤ SA** | Nikdy nepreberať | Globálny nescopovaný `aliases.json` (string-to-string prepis bez športu/knihy/entity ID); vypnutie `pairingDoubts` / favorite-flip blokovania; bezstavové greedy zhlukovanie bez kliky; live `start == null` čisto menové párovanie; neverzionované live-edity produkcie. |

### Kľúčové bezpečnostné pravidlá proti kaskádovým chybám

1. **Verdikt k unseen-participant fast-pathu: NIE auto-publish. Nikdy.**
   - Nezávislá adversariálna revízia potvrdila, že „3 knihy s rovnakým normalizovaným menom + bez veta + zhoda favorita“ **nie sú 3 nezávislé dôkazy**, ale často 3 transliterácie toho istého upstream feedu. Pri nováčikoch v TT Liga Pro (2–4 rematche denne), Challenger tenise (60-min rozptyl výkopov ako Pigossi–Oz) alebo novopostúpenom B-tíme bez označenia by fast-path publikoval falošné arbitráže.
   - **Správne riešenie pre neznámych účastníkov:** smerovať ich do (a) **auditovanej kotvy** (pokryje ~85–96 % hlavných tímových športov okamžite aj bez predošlého mena v registri), (b) **koroborovaného učenia** (`K ≥ 2` časovo oddelených zápasov proti rôznym súperom + shadow okno), alebo (c) **rýchlej operátorskej fronty v Inspectore** (1-klik potvrdenie s A/B replay kontrolou).
2. **Ochrana koroborovaného učenia pred seba-otravou:**
   - Naučený `participant` binding nesie vždy kontext `(bookmaker, source, sport, competition)` (globálne naprieč súťažami v športe len ručne kurátorované) a **nesmie použiť iný auto-learned binding ako svedka** (zabráni cyklickému bootstrapu).
   - Prvých `N` použití / dní beží v **shadow režime** (neautorizuje publikáciu); prvý konflikt (kotva, squad, favorite-flip) okamžite prepne binding do karantény.
   - Pre `participant_id` (napr. Niké `team:NNNNN`) povinné `valid_until` a re-check proti menu pri každom použití kvôli možnému reuse ID.
3. **Naučené mapovanie nikdy neprehlasuje protichodný dôkaz:**
   - Konflikt v auditovanej kotve, `SquadClass`, esports hernom titule, krajine ligy alebo timestamp-aligned favorite-flip (`|ΔP| > 0,12` a zmena favorita v prematch) **vždy degraduje kohortu na nepublikovateľnú**, aj keby oba tímy boli v registri.

---

## 10. Prioritizovaná implementačná roadmapa

Poradie je zoradené podľa pravidla **najprv tvrdé FP poistky a okamžité odblokovanie recallu z auditovaných kotiev, až potom rozširovanie menového recallu a automatizácia učenia**:

### P1 — Oprava 6 diagnostických FP dier v `inspector/confidence.py` a `identity.py`
- **Čo zmeniť:** (a) Sprísniť `SquadClass` pre `kind == "team"` tak, aby `unknown vs B/reserve/youth/women` pri zhode mena bola tvrdá nekompatibilita (a zaradiť pred `ratio ≥ 0,84` cestu v `_name_quality`); (b) pridať `RIVAL` a `CITY`/`ctx` vetá; (c) pridať extrakciu esports herného titulu (`game` v adaptéroch + `gameOf`/`linkGame` v matcher/confidence) ako tvrdú dimenziu identity (mismatch = 0, `unknown+unknown` nikdy nepublikovať).
- **Inšpirácia:** `surebettester` (`match.js:33-42, 134-168, 245-261`) + naša adversariálna analýza.
- **Prečo zlepší systém:** Zatvorí všetkých 6 nameraných FP našej diagnostickej vrstvy skôr, než z nej začneme kŕmiť návrhy do registra.
- **Dôkaz:** Adversariálny benchmark (§7.3): `confidence.py` mal 6 FP (`Team Liquid CS2×LoL`, `Barcelona×Barcelona B`, `Vítkovice×Vítkovice B`, `Man City×Man United`, `Real Madrid×Real Sociedad`, `PSG×Paris FC`), precision len 87,8 %.
- **Očakávaný prínos:** Zvýšenie diagnostickej precision z ~87,8 % na >98 % bez straty 31 `B-only` TRUE párov.
- **Riziká správnosti:** Príliš agresívne `unknown vs women` môže stratiť páry typu `Dinamo Moskva ž.` vs `[Superliga, ženy]` — preto treba najprv vytiahnuť ligové markery pred porovnaním triedy; vyhnúť sa kamarátovmu false-markeru na trailing `Z` (`Earthfriends Tokyo Z`).
- **Zložitosť:** Nízka–stredná (~1–2 dni).
- **Povinné regresné testy:** Všetkých 6 FP prípadov z korpusu musia dať skóre 0; `T1 – Movistar KOI`, `Hap.Haifa – Mac.Haifa`, `Earthfriends Tokyo Z`, `Dinamo Moskva ž.` musia zostať spárované.
- **Závislosti:** Žiadne (predpoklad pre P4, P5, P7).

### P2 — Audit a ekvivalencia Sportradar/Betradar kotiev (`FortunaSK ↔ NikeSK ↔ Synottip`) + trojstavová časová logika kotvy
- **Čo zmeniť:** (a) Formálne verifikovať (viacdenný read-only audit) a pridať `NikeSK` (`nike-betradar`, `nike-statistics`) a `Synottip` (`synottip-statistics`) do kanonickej `sportradar` rodiny v `identity.py:_AUDITED_SPORTRADAR` s per-pair podmienkou (rovnaký šport + tokenová/normalizovaná konzistencia mien + `dt ≤ 120 s`); (b) zmeniť tvrdý `identity_anchor_conflict` na trojstavový: `dt ≤ 120 s` + mená bez rozporu → kotva platí; malý `dt` (120 s – 20 min) → kotva neutrálna (neblokuje menový/registračný match); veľký `dt` (napr. 19,5 h Castilla) → `ambiguous/unverified` (nie permanentné `distinct`, pokiaľ mená sedia).
- **Inšpirácia:** Náš vlastný `_AUDITED_SPORTRADAR` (`identity.py:199-203`) + empirický nález z živých snapshotov.
- **Prečo zlepší systém:** Okamžite prelomí **0,0 % overený recall** v produkcii aj pri dnešných 3 stávkovkách, bez zníženia dôkazovej latky.
- **Dôkaz:** Živé snapshoty 4.12. (§7.4): **4 386 zdieľaných ID**, 0/4 386 konfliktov športu, 98,8 % `dt = 0 s`, pokrýva 85–96 % hlavných tímových športov.
- **Očakávaný prínos:** Skok z **0** na ~1 200–1 500 okamžite overiteľných cross-book skupín v produkcii (futbal, hokej, basketbal, hádzaná, volejbal).
- **Riziká správnosti:** Upstream môže zachovať rovnaké ID pri preloženom zápase (dokázané: ref `73068264` Castilla, `dt = 19,5 h`) alebo pri neskorej zmene výkopu v jednej knihe — rieši per-pair `dt` brána a P3.
- **Zložitosť:** Nízka (~1–2 dni + 24–48 h pasívny audit log).
- **Povinné regresné testy:** Replay živých snapshotov (4 386 párov): `dt = 0 s` verified-eligible; `Castilla 19,5 h` degradovaná na unverified; syntetický konflikt športu alebo protichodných mien pod rovnakým ref → tvrdý `distinct`.
- **Závislosti:** Žiadne (odporúčané nasadiť spolu s P3).

### P3 — Tvrdý `favorite-agreement` a `kickoff-span` gate priamo v `publication.validate()`
- **Čo zmeniť:** Do `surebet/publication.py:46-90` pridať dve nezávislé publikačné brány: (a) maximálny rozptyl výkopov v publikovanej klike `max(start) - min(start) ≤ sport_publish_dt` (napr. 120–300 s prematch); (b) prematch timestamp-aligned `favorite-agreement` (ak no-vig `P(home)` z čerstvých časovo zarovnaných 1/2 cien kníh nesúhlasí v jasnom favoritovi o `> 0,12`, degradovať príležitosť na nepublikovateľnú + zalogovať auditný riadok).
- **Inšpirácia:** Pôvodný kamarátov `pairingDoubts` (`arb.js:22-42`, pred jeho oslabením 3.12.) + náš `arbitrage.flipped_books`.
- **Prečo zlepší systém:** Pridá cenovo-ortogonálnu obranu proti cross-event FP, preloženým listingom a tichým chybám v registri/kotvách.
- **Dôkaz:** Kamarátov produkčný prípad `Pigossi L. – Oz I.` (výkop +60 min, `P(home)` 0,611 vs 0,485); náš `publication.validate` dnes cenovú konzistenciu v skupine nekontroluje vôbec.
- **Očakávaný prínos:** Zachytenie najnebezpečnejšej triedy FP (rozdielny zápas alebo neaktualizovaný preložený listing) ešte pred odoslaním upozornenia.
- **Riziká správnosti:** Falošné odmietnutia pri prudkom steam pohybe alebo nezarovnaných cenách — mitigácia: uplatňovať len prematch, len keď sú referenčné H2H ceny oboch kníh čerstvé a časovo blízke, a degradovať na `unverified` (nie `distinct`).
- **Zložitosť:** Nízka (~1 deň).
- **Povinné regresné testy:** `Pigossi–Oz` scenár (dt +60 min) → reject; syntetický cross-event FP s otočeným favoritom → reject; bežný steam pohyb bez zmeny favorita (napr. `P(home)` 0,55 vs 0,62) → pass; live zápas → vynechané z prematch flip-gatu.
- **Závislosti:** Žiadne (tvrdý predpoklad pred povolením publikácie z P2/P4/P7).

### P4 — Bootstrap `match_registry.sqlite3` z auditovaných kotiev + odomknutie `_identity_proposals`
- **Čo zmeniť:** Zapnúť `MATCH_STORE=1` (po overení výkonu), jednorazovo vygenerovať a ľudsky zreviewovať počiatočnú dávku `verified_binding` zo živých 4 386 Sportradar/Betradar zhôd cez existujúci `identity_registry_cli.py`, a upraviť `_identity_proposals()` (`matcher.py:2060-2091`) tak, aby navrhoval mapovania aj pre nenamapované dvojice s auditovanou kotvou (nie iba keď jedna strana už je v registri).
- **Inšpirácia:** Náš existujúci `match_store.py` (v28) + kamarátova prax dávkového seedovania s A/B kontrolou.
- **Prečo zlepší systém:** Odstráni cold-start deadlock — register začne držať trvalé identity klubov a súťaží a prenášať ich aj na zápasy/knihy bez Sportradar ID (napr. tenis, chýbajúce refy, budúci Tipsport).
- **Dôkaz:** Aktuálne 0 riadkov vo všetkých 12 tabuľkách registra na `proxmox2`; `_identity_proposals` pri prázdnom registri nevyprodukuje 0 návrhov.
- **Očakávaný prínos:** Prvý reálny rast typovaného registra a prenos identity na ~15 % futbalu a ~49 % tenisu bez kotiev.
- **Riziká správnosti:** Neoverený seed by zabetónoval chyby — mitigácia: prvá dávka iba z `dt = 0 s` + silnej lexikálnej zhody + povinný human review + offline A/B replay.
- **Zložitosť:** Stredná (~2 dni).
- **Povinné regresné testy:** Seeded registry na adversariálnom korpuse a replay živého snapshotu → nenulový verified recall, 0 FP, `override=different` spoľahlivo ruší binding.
- **Závislosti:** P1, P2, P3.

### P5 — Port viacjazyčnej normalizácie (`preRaw` + `canon` + `TR/TR1` + `lev1`) do kandidátovej a návrhovej vrstvy
- **Čo zmeniť:** Zjednotiť a doplniť do nášho `matcher.py` / `inspector/confidence.py` (kandidátový a návrhový scorer, nie priama náhrada `exact_name` v `verified_binding`): trilingválnu SK/CZ/DE/EN tabuľku krajín/miest, `preRaw` (`ž.`, `rez.`, `jun.`, `HIFK 20`→`U20`, `Surname, First`→`Surname F.`, `ø/æ/đ/ł/œ/þ/ß`), `TR/TR1` transliteráciu, `lev1` pre slová ≥6 a iniciálovú zhodu v sólo športoch.
- **Inšpirácia:** `surebettester` (`src/providers/browser/names.js`, `match.js:53-130`).
- **Prečo zlepší systém:** Uzavrie hlavný dôvod 872 stratených živých párov (95 % z nich má `dt = 0 s`, stratené čisto na menách).
- **Dôkaz:** Identický živý vstup (§7.2): 828/872 `D-only` párov malo `dt = 0 s` (krajiny, `Velebil L.` vs `Velebil, Lukas`, `ž.`-markery, transliterácia); adversariál (§7.3): kamarát bez jediného aliasu dosahuje **87,7 % recall / 98,5 % precision** vs našich **58,9 % / 87,8 %**.
- **Očakávaný prínos:** Zvýšenie kandidátového/návrhového recallu z ~59 % na ~88–92 % ešte pred kurátorovanými aliasmi.
- **Riziká správnosti:** Príliš voľná normalizácia môže zliať podobné kluby (napr. `Lokomotiv` vs `Lokomotiva`, `Sparta` vs `Spartak`, `Kolín` mesto vs `Köln`) — zachovať kamarátovu explicitnú výnimku `kolin`, zákaz `lev1` na konci slova a tvrdé P1 vetá.
- **Zložitosť:** Stredná (~2–3 dni).
- **Povinné regresné testy:** Kategórie `lang1–7`, `abbr`, `conv`, `ten1–8`, `squad` z nášho 71-prípadového korpusu (cieľ recall ≥ 90 %, 0 nových FP); negatívne testy `Lokomotiv≠Lokomotiva`, `Sparta≠Spartak`, `Oracz J.≠Oracz Lukasz`, `Kolín≠Köln`.
- **Závislosti:** P1 (musí mať P1 vetá, aby vyššia normalizácia nevytvorila nové FP).

### P6 — Stupňovaná časová tolerancia v `FixtureEvidence` / kandidátoch (náhrada krehkého `exact_float_start`)
- **Čo zmeniť:** Nahradiť presný `start` float v `FixtureEvidence.instance` (`identity.py:374`) bucketovaným kľúčom s eskalačným pravidlom: v `resolve_verified` povoliť `dt ≤ 120–300 s` pre plne overené entity/kotvy (s kontrolou maximálneho rozpätia kliky v P3); v kandidátoch použiť športovo adaptívne okná (`20 min` pre `NO_WIDE` = TT/esports/baseball; `75 min` tenis/hokej/basket/YWR; `3 h` futbal/hádzaná len pri plnej zhode). Nikdy nekopírovať `start == null` bezčasové live párovanie.
- **Inšpirácia:** `surebettester` (`match.js:15-24, 290-301`) + náš existujúci `START_BUCKET_SEC=300`.
- **Prečo zlepší systém:** Odstráni zbytočnú stratu čistých párov pri malých odchýlkach výkopu (napr. `Carolina – Toronto` 420 s, 1,21 % zdieľaných kotiev s `dt ≠ 0`, a budúce knihy ako Tipsport/Bet365).
- **Dôkaz:** 44/872 `D-only` živých párov a 53/4 386 Sportradar zhôd malo `dt ≠ 0`; kategória 8 korpusu (časové rozdiely): náš recall bol len 17 % vs kamarátových 100 %.
- **Očakávaný prínos:** +5 % recallu na dnešných 3 knihách a násobne viac po návrate Tipsportu/Tiposu/ďalších kníh.
- **Riziká správnosti:** Široké okno bez kontroly konzistencie zlučuje rematche a preložené zápasy (vektor A/B z revízie) — mitigácia: prísne `NO_WIDE` pre TT/esports/baseball a tvrdý `kickoff-span` gate v P3 (publikovať len pri malom `dt`, širšie okno slúži len na diagnostiku/návrh).
- **Zložitosť:** Stredná (~2 dni).
- **Povinné regresné testy:** `Carolina–Toronto` (420 s) v kandidátoch, `dt = 60–120 s` pri overených entitách verified-eligible, TT rematch 45 min + MLB doubleheader 3 h + `Pigossi–Oz` +60 min → blokované pre publikáciu.
- **Závislosti:** P2, P3.

### P7 — Bezpečné koroborované učenie (`learn_alias_from_corrob` v2) s karanténou a TTL
- **Čo zmeniť:** Aktivovať a sprísniť `match_store.learn_alias_from_corrob()` (`match_store.py:1551-1584`): automatická promócia `(bookmaker, source, sport, competition, native) → canonical_entity_id` iba po `K ≥ 2` **časovo oddelených zápasoch proti rôznym súperom**, podložených nezávislou auditovanou kotvou alebo ľudsky kurátorovaným partnerom (nikdy cyklicky cez iný auto-binding!), povinne cez **shadow okno `N` použití/dní** pred povolením publikácie, s automatickou karanténou pri prvom konflikte/favorite-flipe a povinným `valid_until` pre `participant_id`.
- **Inšpirácia:** Náš existujúci `match_store.py:1551-1584` + obrana proti kaskádnym chybám z adversariálnej revízie.
- **Prečo zlepší systém:** Systém sa bude skutočne a bezpečne učiť nové kluby/skratky v čase bez ručného klikania každého známeho tímu — pričom zostane odolný proti seba-otrave.
- **Dôkaz:** Kamarát získal z aliasov +75 TRUE živých párov (vrátane premenovaní ako `Singida Black Stars = Ihefu SC`), ale bez scope/karantény stratil 11 TRUE párov a vytvoril 1 FP.
- **Očakávaný prínos:** Postupný automatický rast pokrytia registra bez manuálnej údržby pri bežných ligách.
- **Riziká správnosti:** Opakované kolá tej istej ligy môžu nasimulovať `K = 2` (rieši rotácia súperov + časový odstup); rebranding tímu môže zanechať starý binding (rieši `valid_until` + konflikt-karanténa).
- **Zložitosť:** Vysoká (~3–5 dní).
- **Povinné regresné testy:** Opakovaný rovnaký súper v 2 kolách = len 1 dôkaz (nepromuje); cyklický dôkaz cez auto-learned partnera odmietnutý; konflikt po shadow okne okamžite dáva binding do karantény; `participant_id` po `valid_until` alebo pri spore s menom neaktívny.
- **Závislosti:** P3, P4, P5.

### P8 — Operátorská Review Queue v Inspector UI + povinný offline A/B replay gate + profilovanie CPU Inspectora
- **Čo zmeniť:** (a) Pridať do Inspectora (`surebet/inspector/server.py` + UI) obrazovku pre `identity_candidate` / `review_item` zoradenú podľa dopadu (počet dotknutých zápasov a provisional príležitostí) s 1-klik akciami Approve / Reject / Deny (`override`) + **automatický dry-run A/B replay** nad posledným snapshotom (ukáže získané a stratené páry pred uložením, presne ako kamarátov `ab.js`); (b) ako samostatný výkonnostný krok preprofilovať, prečo Inspector spotrebúva ~8,17 s/vstup, keď teplý matching trvá len 0,23 s.
- **Inšpirácia:** Kamarátova rýchla kurátorská slučka (`watch.sh` + `ab.js`) prenesená do bezpečného, auditovaného UI nad naším registrom.
- **Prečo zlepší systém:** Umožní vyčistiť najdôležitejšie chýbajúce mapovania (najmä tenis, TT, esports a rebrandingy bez kotiev) za minúty týždenne — so 100 % auditnou stopou.
- **Dôkaz:** Kamarát dokázal ručne/Claude-asistovane vybudovať 619 vysoko prínosných mapovaní za 12 dní práve vďaka krátkej spätnej väzbe a A/B replayu; náš Inspector má dnes 0 endpointov na správu mapovaní.
- **Očakávaný prínos:** Udržateľný recall >95 % aj v 100 %-ne nepokrytých športoch (tenis, esports, TT) bez kompromisov na presnosti.
- **Riziká správnosti:** Ľudská chyba pri schvaľovaní — mitigácia: dry-run A/B diff pred commitom + scope obmedzenie + detekcia reťazenia (cieľ je vždy `canonical_entity_id`, nie iný raw string) + 1-klik revokácia.
- **Zložitosť:** Stredná (~3–4 dni).
- **Povinné regresné testy:** E2E test approve/reject/revoke cez API na izolovanej DB, blokovanie cyklických/reťazených väzieb, deterministický výstup A/B dry-run diffu.
- **Závislosti:** P4 (a optimálne P5).

---

## 11. Zostávajúce neistoty

1. **Viacdenná stabilita Sportradar/Betradar ekvivalencie:** Empirický audit 4 386 zdieľaných ID (0 konfliktov športu, 1,21 % `dt ≠ 0`) pochádza z **jednej 15-sekundovej snapshot vlny zo 4.12.**. Pred trvalým zapnutím v P2 je nutný 24–48 h pasívny zber, aby sa vylúčili dávkové chyby upstreamu (napr. hromadné preloženia alebo reuse ID po týždňoch).
2. **Kolektorový efekt na názvoch:** Identický-vstup benchmark (§7.2) bežal na raw názvoch z *našich* adaptérov (FortunaSK, NikeSK, Synottip), pretože kamarátovo `/api/odds` neexponuje pre-merge zoznamy po knihách. Kamarátove vlastné kolektory produkujú miestami iné tvary mien (napr. Tipsport `"Surname, First"`), takže jeho skutočný recall na vlastných zberačoch sa môže mierne líšiť.
3. **Offline stávkovky (Tipsport, Tipos, Stake, DOXXbet):** Keďže v našej produkcii 4.12. nedodávali dáta, nebolo možné zmerať ich aktuálny overlap externých ID ani reálny podiel chýb párovania s nimi. Tipsport (429) a Tipos (ACCESS-STOP) pritom tvoria veľkú časť kamarátových surebetov (35,5 % a 33,5 %).
4. **Reálny dopad `witness_veto` a live režimu:** Na prematch snímke s jedným prúdom na stávkovku boli profily `10b6b7e` (`witness_veto=false`) a `c5cc0ed` (`witness_veto=true`) bitovo zhodné; náš produkčný server momentálne nezbiera live kurzy, preto sme nemohli zmerať live matching presnosť nášho systému proti kamarátovmu live prúdu.
5. **Príčina 8,17 s latencie v Inspectore:** Izolovaný teplý matching nášho diagnostického enginu trvá iba 0,23 s na 5 734 udalostiach; zvyšných ~7,9 s v produkčnom Inspectore pochádza mimo jadra matchingu (pravdepodobne arbitrážna slučka, serializácia alebo GIL/SQLite réžia) a nebolo predmetom tohto výskumu.
6. **Neverzionovaná evolúcia `surebettester`:** Kamarát upravuje produkčný kód priamo na serveri (počas 4.12. pribudli do `match.js` funkcie `linkGame()` a `leagueGender()`), preto sa detaily jeho produkčného správania môžu v čase meniť bez git histórie.
