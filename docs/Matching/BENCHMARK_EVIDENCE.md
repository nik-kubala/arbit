# Benchmark párovania udalostí: surebettester (kamarát) vs surebet-scanner (náš, commit `6776d710485e`)

**Dátum:** 2026-12-04 · **Metóda:** read-only produkčné dáta + lokálna replikácia oboch párovacích enginov na identickom vstupe + nezávisle ground-truthnutý adversariálny korpus 71 prípadov · **Zero secrets:** žiadne tokeny/cookies/credentials v tomto dokumente ani v artefaktoch.

Artefakty reprodukcie: `/tmp/match-eval/` (harness, snapshoty, výsledky). Zdrojový kód: náš `git archive 6776d710485e` → `/tmp/match-eval/ours/`; kamarátov produkčný `match.js`/`names.js`/`config.js` skopírovaný živo zo servera (md5 sa líši od lokálneho archívu — použitá **produkčná** verzia) → `/tmp/match-eval/friend_src/`.

---

## 1. Rozdelenie confounderov: koľko z kamarátovej výhody NIE JE párovanie

### 1.1 Knižná stopa (z 310 surebetov v `surebets` tabuľke kamarátovej DB, posledných ~5 dní)

| Kohorta surebetov | Počet | Podiel |
|---|---|---|
| Všetky surebety | 310 | 100 % |
| Zahŕňa **thunderpick** (krypto book, ktorý náš systém vôbec nemá) | 150 | **48,4 %** |
| Zahŕňa **tipsport** (u nás offline — 429) | 110 | 35,5 % |
| Zahŕňa **tipos** (u nás offline — ACCESS-STOP) | 104 | 33,5 % |
| **Iba z trojice {fortuna, nike, synottip}** (zdieľané knihy) | **47** | **15,2 %** |
| — z toho iba trojica + **prematch** (náš teoretický maximálny priestor) | **35** | 11,3 % |
| — z tých 35 pod kamarátovým 3 % prematch gateom | 0 (všetky ≥ 3 %) | — |
| Live surebety (náš prod je prematch-only) | 19 | 6,1 % |
| Prematch surebety | 291 | 93,9 % |

Top kombinácie: thunderpick+tipos 34, thunderpick+tipsport 32, fortuna+thunderpick 28, fortuna+nike 25, nike+thunderpick 23. → **Fortuna+Nike (najväčší zdieľaný pár) je len 25/310 = 8,1 %** kamarátových surebetov.

### 1.2 Prahové a procesné rozdiely

| Parameter | Kamarát (živé `/api/settings`) | Náš prod |
|---|---|---|
| Prematch profit gate | **min 3,0 %** / max 100 % | scanner `min_profit` 1,0 % (ale publikuje 0 — nižšie) |
| Live profit gate | 1 % / 999 % (auto 4 %) | live nezbierame |
| Scan frekvencia | 5 s prematch / 15 s live | scan_seconds 2,1 (export), inspector lag p50 ~11 s |
| Freshness | maxOddsAgeSec 300, liveMaxAgeSec 20 | per-market TTL z adaptérov (Nike 120 s), inspector max_age |
| Pokryté športy scanu | 8 (football tennis hockey basketball tabletennis esports volleyball handball) | všetky kanonické (futbal dominantný) |
| Publikácia | každý scan, mergeBooks stateless | **0 verified surebetov** — prázdny `match_registry.sqlite3` (12 tabuliek, 0 riadkov, len schema v28) |

**Kľúčový procesný fakt:** náš produkčný `resolve_verified` s prázdnym registrom potvrdí **0 cross-book párov** — replikované lokálne na produkčnej snímke: 0 proven groups, 2 921 rozhodnutí, všetky `ambiguous` s dôvodmi `identity_unverified_candidate` (2 197) / `identity_insufficient_or_competing` (724). Dokonca aj byte-identické mená sa nepotvrdia (`identity_insufficient_or_competing` — bez overených bindings nemajú cohorts žiadny spoločný dôkaz). Produkčná výhoda kamaráta teda v absolútnom čísle nezávisí od kvality nášho menového matchera, kým je registr prázdny.

**Profitová štruktúra diagnostických príležitostí:** z 136 aktívnych záznamov v `/api/arb/history` (lane A) je medián profitu **0,34 %**, p90 = 1,5 %; **131/136 (96 %) je pod kamarátovým 3 % prematch gateom**. Teda aj keby verifikácia existovala, pri kamarátových prahoch by z našich aktuálnych kandidátov prešlo len ~5. To je arbitrážno-cenový confounder, nie párovací.

### 1.3 Vstupný lievik (prematch, 3 zdieľané knihy, snapshot 2026-12-04T20:26–20:27Z)

| Kniha | Fixtures | Export events (prod pipeline) | Počasie vstupu do párovania |
|---|---|---|---|
| FortunaSK | 2 368 | 1 744 | degradovaná, ale usable |
| NikeSK | 1 701 | 1 429 | ok |
| Synottip | 2 884 | 2 361 | ok |

Hlavné dôvody vyradenia z exportu: `sport_unmapped` (Fortuna 464, Nike 249, Synottip 399 — nekánonické sporty), `no_engine_markets` (57–122), `no_participants` (futures outrighty). Synottip listuje výrazne viac futbalu (1 414) než Nike (606) — strop párovateľnosti futbalu je menšia strana.

---

## 2. Identický vstup, živá produkčná snímka (3 knihy, prematch)

**Vstup:** všetky prematch fixtures s platnou hlavičkou a výkopom v budúcnosti z produkčných snapshotov — **1 866 + 1 450 + 2 418 = 5 734 eventov**. Náš input cez produkčný `bridge.native_event` (zachováva refs/participant_ids/squad); kamarátov input = surové mená/liga/start z tých istých fixtures + produkčný `link` (Fortuna URL nesie hru v ceste, Nike generická — ako v produkcii). Čas hodnotenia `now` = max batch.at. Registry evidence = bitová kópia produkčného prázdna registra (`available`, 0 records).

### 2.1 Výsledková tabuľka

| Konfig | Skupiny (≥2 knihy) | Cross-book páry | Wall (teplý) | CPU (teplý) | Wall (studený štart) |
|---|---|---|---|---|---|
| **A** verified (prod) | **0** | **0** | 0,09–0,21 s | ~rovnako | — |
| **B** diagnostika 10b6b7e | 1 601 | 3 161 | **0,23–0,24 s** | ~rovnako | 1,9–2,2 s |
| **C** shadow c5cc0ed | 1 601 (identické) | 3 161 (identické) | 0,23 s | ~rovnako | 1,9 s |
| **D** mergeBooks + aliasy (619) | **1 908** | **4 002** | **0,31–0,32 s** | 0,45 s | 0,42 s |
| **E** mergeBooks bez aliasov | 1 894 | 3 938 | 0,32 s | 0,42–0,46 s | 0,43 s |

Poznámky: C je na tomto vstupe bitovo identické s B (žiadne witness-only kohorty — každá kniha má jeden prematch prúd; witness_veto sa neprejaví). Kamarátova cpu > wall lebo Node meria user+sys; porovnateľné wall-clocky sú prakticky zhodné (0,23 vs 0,32 s) — **rýchlosť nie je diferenciátor**. Studený štart nášho enginu (prázdne LRU cachení `_words`/`_name_quality`) je ~2 s, v produkcii beží nepretržite teplý.

### 2.2 Overlap párov (B vs D)

| Metrika | Hodnota |
|---|---|
| Páry v oboch (B∩D) | **3 130** |
| Iba kamarát D (nám chýbajú) | **872** |
| Iba náš B (kamarátovi chýbajú) | **31** |
| Alias zisk (D − E) | 75 párov |
| Alias strata (E − D) | 11 párov |

Štruktúra skupín: B má 821 dvojknižných + 780 trojknižných; D má 854 dvoj- + 1 038 trojknižných (+16 skupín naviac celkovo). D-only páry podľa časového rozostupu: **828/872 dt = 0 s** (minúta-presná zhoda — čas nie je dôvod), 40× 301–1 200 s, 4× > 1 200 s.

### 2.3 Nezávislá verifikácia divergentných párov (ručne + web, detail v `/tmp/match-eval/verification/`)

| Vzorka | TRUE (skutočne ten istý zápas) | FALSE (FP) | UNCLEAR |
|---|---|---|---|
| 25× D-only (kamarát matchol, my nie) | **25/25** | 0 | 0 |
| 61× B-only bez linkov / 31× s linkami (my matchujeme, kamarát nie) | **61/61** (všetky overené vrátane esports) | 0 | 0 |
| 78× alias-zisk (D−E) | **78/78** | 0 | 0 |
| 11× alias-strata (E−D) | 11/11 TRUE — aliasy **poškodili** správne páry | — | — |

→ Na reálnom vstupe má **kamarát recall vyšší o ~27 % párov** (872 čistých true výhier), zatiaľ čo **my máme 31 čistých true výhier** (najmä esports a špeciálne transliteračné/markerové prípady). FP produkcia: v tejto vzorke nebol nájdený ani jeden falošný pár ani u jedného — na identickom vstupe sa líši len recall, nie precision. (FP rozdiely ukazuje adversariálny benchmark v §3.)

### 2.4 Mechanizmy: prečo nám 872 párov ušlo (z verifikácie 25/25 TRUE)

| Mechanizmus | Podiel vo vzorke | Príklad |
|---|---|---|
| Skratky/prefix-drop neznáme nášmu enginu | 40 % | „Dagenham and Red." vs „Dag & Red"; „FC 08 Homburg-Saar" vs „Homburg" |
| Transliterácia/exonymá (bez alias tabuľky) | 20 % | „JYP" vs „Jyväskylä" (mesto namiesto klubu!), „Olympiakos" vs „Olympiacos Piraeus" |
| Ženské markery („ž." sufix vs liga) | 16–23 % (197/872 D-only obsahuje ž-marker) | „Dinamo Moskva ž." vs „Dinamo Moskva [Superliga, ženy]" |
| Sponzorské mená | 8 % | „Sudosa-Desto" (= Sudosa Assen), „Augsburger Panther" vs „Augsburg" |
| Klub↔mesto, inverzia formátu, U23→„23" | ~12 % | „Inter Milano U23" vs „Inter Milano 23" |
| Časové okno 300 s | ~5 % D-only (44/872) | Carolina–Toronto dt = 420 s, identické mená — náš 300 s gate zabije čistú zhodu |

Príčina koreňová: náš `_name_quality` **nemá žiadnu synonymicko-aliasovú vrstvu** — „Severné Macedónsko" vs „North Macedonia" = 0, „Velebil L." vs „Velebil, Lukas" = **0** (iniciala sa ku plnému krstnému menu nepriradí), „Dinamo Moskva" vs „Dynamo Moscow" = 0, „1. FC Köln" vs „FC Cologne" = 0. Kamarátovi tieto rieši trilingválna tabuľka krajín/miest + transliteračné tokeny + 619 kurátorských aliasov.

### 2.5 Mechanizmy: prečo kamarátovi 31 párov ušlo (z verifikácie, všetky TRUE)

| Mechanizmus | Počet | Príklad |
|---|---|---|
| Esports titleless veto (GAMES regex nepozná „ESL Challenger League SA", „RB League of Its Own"; Nike link je generický) | 4/31 párov v links-run (v no-link run až 34) | „T1 – Movistar KOI" reálny LoL zápas — kamarát ho nepáruje vôbec |
| Token similarity < 0,5 / generic-only | 14 | „Hap.Haifa" vs „Hapoel Haifa" — skratka 4 písmená neprejde exactTok; ctx veto „haifa" zdieľané oboma timami |
| Place-word veto (hit len na meste) | 3 | „Karlsruhe – Berlin Volleys" vs „SSC Karlsruhe – Berlin RV" |
| Marker false-alarm | 1–2 | „Earthfriends Tokyo **Z**" — trailing Z je súčasť mena klubu (japonská B2), kamarát ho číta ako women marker → veto |
| Witness contradiction cez zastaralé meno | 2 | „Sviluppo Sud Catania" (Fortuna zastaralé; klub sa presťahoval do Palmi) — contra veto zabije správny pár |

→ **Kamarát je konzervatívnejší tam, kde je náš dôkazový systém tolerantnejší — a naopak.** Žiadny z 31 B-only párov nebol FP.

---

## 3. Adversariálny benchmark s nezávislou ground truth (71 prípadov, 13 kategórií)

Korpus: `/tmp/match-eval/harness/adversarial_cases.py` — 39 TRUE_MATCH + 32 MUST_REJECT, labely priradené z reálneho sveta (tím/hráč/squad identity), kľúčové identity overené webom (Geas = Sesto San Giovanni ženy; Red Bull Hockey Juniors = Salzburg akadémia v AlpsHL; tt rematch okná; doubleheadery). Hodnotenie per cross-book pár; input symetrický (žiadne natívne ID — čisté mená/čas/liga; esports s produktovo-realistickými linkami).

### 3.1 Celkové skóre

| Engine | TP | FN | FP | TN | Precision | Recall | F1 | Correct rejection |
|---|---|---|---|---|---|---|---|---|
| **A** verified (prod) | 0 | 73 | 0 | 34 | — (0/0) | **0,0 %** | — | 100 % (triviálne — nič nepotvrdí) |
| **B** diagnostika 10b6b7e | 43 | 30 | 6 | 28 | 87,8 % | **58,9 %** | 0,705 | 82,4 % |
| **C** shadow c5cc0ed | 43 | 30 | 6 | 28 | 87,8 % | 58,9 % | 0,705 | 82,4 % |
| **D** friend + aliasy | 71 | 2 | 1 | 33 | **98,6 %** | **97,3 %** | **0,979** | **97,1 %** |
| **E** friend bez aliasov | 64 | 9 | 1 | 33 | 98,5 % | 87,7 % | 0,928 | 97,1 % |

Latencia na 71 prípadoch (súčet): A 19 ms, B 14 ms, C 6 ms (cache ordering), D 330 ms, E 239 ms — per-case zanedbateľné; rozhodujúce čísla sú v §2.1 na plnom vstupe.

### 3.2 Rozpad podľa kategórie (p = precision, r = recall; B vs D)

| Kategória | B: TP/FN/FP | B r | D: TP/FN/FP | D r | Poznámka |
|---|---|---|---|---|---|
| 0 baseline | 3/0/0 | 1.0 | 3/0/0 | 1.0 | obaja čistí |
| 1 jazyky/transliterácia | 10/6/0 | 0.62 | 16/0/0 | 1.0 | B nedokáže exonymá ani olympiakos/olympiacos |
| 2 skratky | 7/0/1 | 1.0 | 7/0/0 | 1.0 | B FP: PSG – Marseille × Paris FC – Marseille (containment „paris"+„marseille") |
| 3 konvencie | 6/1/0 | 0.86 | 7/0/0 | 1.0 | „1. FC Köln" vs „FC Cologne" = 0 u nás |
| 4 orientácia | 2/0/0 | 1.0 | 2/0/0 | 1.0 | obaja detegujú swap správne; D len s aliasmi (inter→Inter Miláno) |
| 5 squad (rezerva/ženy) | 0/4/1 | 0.0 | 3/1/0 | 0.75 | B FP: Barcelona × Barcelona B; squad „unknown vs b" je len ambiguous, nie veto! |
| 6 podobné tímy | 1/2/2 | 0.33 | 3/0/0 | 1.0 | B FP: Man City × Man United (46), Real Madrid × Real Sociedad (37) — žiadny rival/city veto |
| 7 súťažné mená | 4/3/0 | 0.57 | 7/0/0 | 1.0 | „Lavallois" vs „Laval" u nás neprejde |
| 8 časové rozdiely | 1/5/0 | 0.17 | 6/0/0 | 1.0 | náš 300 s gate: 15/45/120 min je pre nás neexistujúce; kamarát wide window 3 h football / 75 min mid |
| 9 postponed | 1/0/0 | 1.0 | 1/0/0 | 1.0 | obaja správne nezlúčia rôzne dátumy |
| 10 repeated (rematch/doubleheader) | 1/2/0 | 0.33 | 3/0/0 | 1.0 | TT/MLB rematche obaja správne odmietnu; ale rovnaký zápas v „Klos, Piotr" tvare nám ujde |
| 11 tenis/individuálne | 1/4/0 | 0.2 | 5/0/0 | 1.0 | inicialy plné meno nám neprejdú vôbec (0), kamarát má initial-konzistenciu; obaja správne odmietnu Oracz J./Lukasz, Plíškové, Wang X./Y., Dedek/Plachy |
| 12 esports | 1/1/1 | 0.5 | 1/1/0 | 0.5 | B FP: Team Liquid CS2 × Team Liquid LoL — náš engine nepozná herné tituly vôbec; D FN len esp3 (efootball ligy bez titulu) |
| 13 alias/ambiguita | 5/2/1 | 0.71 | 7/0/1 | 1.0 | D FP: „Novyj Urengoj" × „FC Fakel Voronezh" — alias zreťazený s hockeyovým kanon omylom spáruje futbal; B FP: „Vítkovice"×„Vítkovice B" |

### 3.3 Čo presne meria alias delta (D − E) na korpuse

- Zisk: +7 TP (swap1, esp2, ali3, ali4, amb2×3, lang7) — kurátorské aliasy reálne získavajú zápasy (napr. „Dynamo Moscow", „Natus Vincere"↔„NaVi").
- Cena: +1 FP (ali6) a zároveň 11 TRUE párov stratených v živom vstupe cez asymetrické aplikovanie aliasov (§4.8).

---

## 4. Overené reálne príklady pre každú požadovanú kategóriu

### 4.1 Obaja matchujú správne
- **„ŠK Slovan Bratislava" (Fortuna) × „Slovan Bratislava" (Nike) × „Slovan Bratislava" (Synottip)** — 3/3 párov u oboch (lang2).
- Živá produkcia: 3 130 spoločných párov; typicky byte-podobné mená + dt=0.

### 4.2 Kamarát matchuje, my nie — s mechanizmom
1. **„Severné Macedónsko" × „North Macedonia"** — nq = 0 (žiadna tabuľka krajín); kamarát canon WORDS (jazykové prípady lang1: B matchne len Fortuna×Nike variantu „Sev.Macedónsko").
2. **„Velebil L." × „Velebil, Lukas"** (TT Czech Liga Pro, reálny produkčný pár) — person-iniciala vs plné krstné meno = 0; kamarát `preRaw` „Surname, First" → „Surname F." + initial tolerance.
3. **„JYP" × „Jyväskylä"** (fínska Liiga) — klub-vs-mesto; bez aliasu neriešiteľné stringovo; kamarát to má z fuzzy+alias kombinácie (dt=0, overené webom ako TRUE).
4. **„Carolina Hurricanes – Toronto" dt=420 s** — identické mená, náš 300 s gate; kamarát MAX_DT 20 min.
5. **„Dinamo Moskva ž." × „Dinamo Moskva [Superliga, ženy]"** — ženský marker v mene vs v lige.

### 4.3 My matchujeme (diagnostika), kamarát nie — s mechanizmom
1. **„T1 – Movistar KOI" [RB League of Its Own] × [League of Legends]** — kamarátov esports game regex turnaj nepozná a Nike link je generický → titleless veto; náš engine páruje čisto menovo (TRUE, overené webom).
2. **„Kagoshima Rebnise – Earthfriends Tokyo" × „Earthfriends Tokyo Z"** — trailing „Z" je súčasť mena klubu; kamarátov `\s(w|z)$` women-marker regex spôsobí false veto.
3. **„Hap.Haifa – Mac.Haifa" × „Hapoel Haifa – Maccabi Haifa"** — ctx zdieľaný token „haifa" + 4-písmenová skratka neprejde exactTok u kamaráta; nám prejde cez containment tiers.

### 4.4 Kamarát vytvorí nesprávny pár / FP — mechanizmus
1. **Adversariál: ali6** — alias `Novyj Urengoj→Fakel` (kuriovaný pre volejbal/hokej Nový Urengoj) sa aplikuje aj vo futbale; spolu s `Fakel Voronezh→FC Fakel Voronezh` vznikne nekonzistentné kanonické meno a pár „Novyj Urengoj × FC Fakel Voronezh" sa spáruje ako FP (v korpuze jediný D FP).
2. **Živá produkcia — alias strata 11 TRUE párov**: `Sporting CP→Sporting Lisbon` zabije pár „Sporting CP ž. × Sporting CP" (generic „sporting" nulová evidence po premenovaní); `EK Zeller Eisbaren→EK Zell am See` zničí jediný spoločný token „zeller"; `Jaroslavič Jaroslavľ→Yaroslavich` — nula spoločných tokenov proti „Jaroslavl". Mechanizmus: **alias sa aplikuje asymetricky len na jeden spelling** (druhý má ženský sufix/diakritiku) a kanon je chudobnejší na evidence tokeny než surové meno.
3. **Historické incidenty dokumentované v kamarátovom kóde** (nie z tejto vzorky): „Oracz J. × Plachy Jiri"-typ fake +19 % surebet (2026-11-20), „Omaha Mavericks × Minnesota State Mankato Mavericks" fake +19 % (2026-11-21) — oba opravené pravidlami, ktoré adversariál potvrdzuje funkčné (ten2/ten8/sim-sady sú u D čisté).

### 4.5 Náš systém vytvorí nesprávny pár / FP — mechanizmus
1. **Diagnostika: „Team Liquid CS2 × Team Liquid LoL" (adversariál esp1, score 79)** — náš engine nemá pojem herného titulu; liga je len slabá evidenčná stopa. V živom vstupe: Fortuna listuje esports zápasy pod dvoma rôznymi ligovými labelmi a diagnostika ich zreťazí (B-only esports analyzované v §2.5 — paradoxne tam boli páry TRUE, ale mechanizmus je rovnaký a na cross-game vstupe produkuje FP).
2. **Diagnostika: „FC Barcelona × FC Barcelona B" (73), „Vítkovice × Vítkovice B" (73), „Man City × Man United" (46), „Real Madrid × Real Sociedad" (37), „PSG × Paris FC" (60)** — squad marker „unknown vs B" je v `identity.compat` len *ambiguous* (nie distinct) a containment scoring ho prehlasuje; chýba rival/city/generics veto. Tieto páry produkčne **nikdy nepublikuje** len preto, že verified path je mŕtvy — keby registr existoval ako návrhový zdroj, boli by to reálne FP kandidáti.
3. **Produkčná diagnostika** potvrdzuje nízko-confidence zhluk: v `/api/arb/history` sú provisional príležitosti so score 33–47 (napr. „BC Slovan Bratislava – Patrioti Levice" handicap combinations) — kontrolované, nie FP v párovaní samotnom, ale ukazujú slabú selekciu bez ďalších vrstiev.

### 4.6 Obaja správne odmietnu ambiguitu
- TT rematch 45 min (rep1), baseball doubleheader 3 h (rep3), NBA robin 2 dni (rep4), TT troj-listing 0/+25/+50 min (amb1), return leg 14 dní (swap2), women×men (squad5), „Japonsko 1 × Japonsko 2" (sim4), Plíšková Ka./Kr. (ten4), Wang X./Y. (ten7), Oracz J. vs Lukasz (ten2), doubles×singles (ten6), efootball rôzne tagy (esp4), NaVi × NaVi Junior (esp5) — **obaja enginy čisté**.

### 4.7 Kurátorský alias merateľne zlepší párovanie
- Adversariál: +7 TP (D−E) — „Dynamo Moscow" (lang7), „Red Bull Hockey Juniors ↔ Red Bull Salzburg II" (ali3, overené: tá istá Salzburg akadémia v AlpsHL), „ASD Geas Basket ↔ Sesto San Giovanni" (ali4 — alias kanon „San Giovanni" je nedokonalý, ale fuzzy zachráni), „Sporting" bez CP (amb2).
- Živý vstup: **75 čistých TRUE párov** zisk — napr. **Singida Black Stars = Ihefu SC** (klub premenovaný po presťahovaní 2024, overené webom — stringovo nespárovateľné), **Celta Fortuna = Celta Vigo B** (LaLiga2 2026-27), Azulmarino Mallorca = Fundación CB Mallorca.

### 4.8 Zlý/reťazený alias zavedie chybu alebo nekonzistenciu
- **`Novyj Urengoj→Fakel` + `Fakel→HK Fakeľ Jamal`**: mesto mapované na klub + kanon cez iný šport → futbalový pár sa buď rozbije (inconsistency) alebo FP (ali6, §4.4).
- **11 živých TRUE párov stratených** asymetriou aplikácie (zoznam v `/tmp/match-eval/verification/alias_delta_verdicts.json`): `Sporting CP→Sporting Lisbon`, `EK Zeller Eisbaren→EK Zell am See`, `Istanbul Genclik Spor→Istanbul GSK`, `Jaroslavič Jaroslavľ→Yaroslavich`, `Chernomorets Odessa→Chornomorets Odesa`, `Young Violets Viedeň→Austria Wien II` (kanon pridá res marker „II" a mení squad triedu!), `Dinamo Moskva→Dynamo Moscow`, `Derthona Basket→Tortona`.
- Produkcia kamarátovej `pairing_doubts` (223 riadkov, 69 % live): typický pravý alarm je **favorit-flip** napr. Pigossi L. – Oz I. (WTA Quito) — fortuna P(home) 0,611 vs medián ostatných 0,485; mená per book sa líšia („Pigossi L." vs „Pigossi, Laura") a zápas je spárovaný cez 4 knihy, ale fortuna uvádza výkop +60 min inde (17 964 864 000 000 vs ... 280 000) — prehliadnutie časovej nekonzistencie, nie nevyhnutne zlé párovanie. Coachella Valley Firebirds: tipsport outlier proti 4 knihám — s najväčšou pravdepodobnosťou cenový outlier, nie pairing FP (mená byte-zhodné).

---

## 5. Replikovateľnosť

1. `git archive 6776d710485e | tar -x -C /tmp/match-eval/ours/` — náš kód.
2. Kamarátov produkčný `match.js`/`names.js`/`config.js` cez read-only `cat` → `/tmp/match-eval/friend_src/`.
3. Snapshoty: `/tmp/match-eval/snapshots/{fortunask,nikesk,synottip}_prematch.json` (kontrakt formát `/odds/v1/changes`, fetch 2026-12-04T20:26:53–20:27:07Z; Fortuna cez 8770, Nike/Synottip cez CDP gateway 8780, časový rozptyl dávok ~9 s).
4. Registry: `/tmp/match-eval/match_registry.sqlite3` (bitová kópia, 0 verified bindings — produkčný stav).
5. Aliasy: `/tmp/match-eval/live_aliases.json` (619 záznamov, čisté mená — žiadne secrets).
6. Harness: `/tmp/match-eval/harness/{ourside.py,live_compare.py,adversarial_cases.py,adversarial_run.py,friend_merge.js,friend_timing.js}`.
7. Výstupy: `live_ours_results.json`, `live_friend_{D,E}.json`, `live_friend_links_{D,E}.json`, `live_overlap_links.json`, `adversarial_results.json`, `adversarial_bycat.json`, `verification/{d_only,b_only,alias_delta}_verdicts.json`.
8. Node v22.23.4, Python 3.15.1; `SUREBET_DATA_DIR` shim pre alias kontrolu.

## 6. Limity a integrity notes

- Identický vstup znamená, že kamarátov matcher bežal na **našich** názvoch (z našich natívnych adaptérov), nie na stringoch jeho vlastných kolektorov — jeho kolektory produkujú iné tvary (napr. Tipsport-style „Surname, First"). Tým je porovnanie čisté voči matcheru, ale nepokrýva collector-effect.
- Friend input nemá reálne odds; syntetická 1.95 h2h/1 — na párovanie nemá vplyv (párovanie ceny nepoužíva), membership recovery je cez `fid` v odds entries.
- Export-fidelity: produkčný export by zahodil `sport_unmapped`/`no_engine_markets` fixtures; identický-input harness ich zahrňuje — preto 1 601 grup vs produkčných ~1 459. Trendy sa tým nemenia.
- Witness kanály: každá kniha má 1 prematch prúd → B ≡ C na tomto vstupe; witness_veto sa testuje len na adversariálnom (tam tiež nezlomilo — žiadne witness-only kohorty).
- Verifikácia divergentov: 25+61+78+11 párov klasifikovaných nezávisle (ručne + web); 0 FALSE všade — vzorky D-only/alias sú 100 %-pokryté, B-only 100 % (61 no-link; 31 s linkami podmnožina).
- Žiadne bookmakerské requesty, žiadne zmeny na serveroch/repo; všetko read-only.
