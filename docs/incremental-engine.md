# Inkrementálny engine scannera (feat/remote-server-incremental-engine)

Stav k 27. 11. 2026. Základ: `5a8ba3e` (feat/remote-server-scalability). Cieľ: nepočítať v každom cykle
scannera znova to, čo sa od minulého cyklu nezmenilo, s výsledkom **zhodným** s plným prepočtom.

## 1. Čo sa zmenilo

| Časť | Súbor | Predvolene |
|---|---|---|
| Inkrementálna arbitráž `ArbMemo` | `surebet/incremental.py` | PREMATCH zapnutá (`ARB_INCREMENTAL=1`), LIVE vypnutá (`ARB_INCREMENTAL_LIVE=0`) |
| Inkrementálne párovanie `MatchMemo` | `surebet/incremental_match.py` | PREMATCH zapnuté (`MATCH_INCREMENTAL=1`), LIVE vždy plný `resolve` |
| Periodická kontrola proti plnému výpočtu | oba moduly | `ARB_CHECK_EVERY=50`, `MATCH_CHECK_EVERY=20` |
| Napojenie | `surebet/main.py` (`_arb_engine`, `_resolve`, `engine.sweep()`) | jedna pamäť na vlákno skenu |
| Úplný GC raz za interval | `surebet/main.py` `main()`, `GC_FULL_SEC` | 600 s; 0 = predvolené správanie Pythonu |
| Rozdelenie hľadania na časti | `surebet/arbitrage.py` (`_event_surebets`, `_fresh_view`, `engine=`) | bez zmeny výsledku |
| Matcher bez kópie kurzov pri spájaní | `surebet/matcher.py` (`_join`, `_hyp_scored` + `_hyp_select`) | bez zmeny výsledku |
| Panel | `surebet/web.py` `SETTINGS` | 5 nových volieb, intervaly kontroly ako celé číslo |
| Diferenčné testy | `surebet/incremental_tests.py` (v `python -m surebet.tests`) | — |
| Benchmark | `tools/scale_bench.py` (`--engine full\|inc\|diff`, `--fracs`, `--heartbeat`, `--advance`, `--churn`, `--shards`/`--ref`/`--rows`, `--outage-book`, `--gc-full-every`) | — |
| Výskum párovania | `tools/match_candidates.py` | iba nástroj |

Kontrakt `surebet-odds/1`, producenti, Inspector, nastavenia vyhodnotenia (settlement) ani prahy
párovania sa nemenili.

## 2. Inkrementálna arbitráž (`ArbMemo`)

Hľadanie jedného zápasu je zložené z nezávislých častí v pevnom poradí: krížové dvojice (hokej víťaz/DC,
futbal DNB/DC), každý trh zvlášť, dimenzia čiar (totals/ah bez čiary) a os (`axis_dim`). Časť číta len
svoje trhy, šport, množinu kníh s prehodenými stranami (`flipped_books` nad `h2h_regtime`/`h2h`) a z
každého kurzu stávkovku, platnú cenu a platnosť voči `now` (expirácia, známy vek, vek v limite).

- **Signatúra trhu** = kľúče výsledkov, poradie, na kurz (stávkovka, platná cena alebo None, bity
  platnosti). Pamäť je kľúčovaná obsahom, nie identitou objektu ani `fixture_id`: zápas prestavaný
  bridgeom, potvrdený heartbeatom alebo zmenený overlayom s rovnakým obsahom zasiahne pamäť.
- **Čas**: každá signatúra nesie interval `now`, v ktorom sa jej bity nemenia (najbližšia expirácia,
  hranica veku). Po jeho prekročení sa trh prepočíta, aj keď sa ceny nezmenili – „nezmenená cena“ nie je
  „nezmenená platnosť“.
- **Výsledok časti** sa pamätá ako pozície vybraných kurzov; nohy sa pri zásahu poskladajú z
  **aktuálnych** objektov (link, updated, slip, where), takže sa nevracia starý kurz.
- **Parametre** (vklad, prahy, vek, zaokrúhlenie, knihy, `exclude`=SILENT_BOOKS, rodina, MAX_LEGS,
  CROSS_OT, DNB_CROSS, FLIP_RATIO) sú súčasťou kľúča: main/near/silent behy majú vlastné hodnoty.
- **Mimo pamäte** zostáva to, čo nie je funkciou častí zápasu: zoradenie, tieň cien
  (`consistency.shadow`), politika a klasifikácia (`_finish`) – len pre zápasy s tipom.
- **Snímka signatúr**: signatúra trhu sa prepočíta, keď sa zmení zoznam objektov Quote (identita) alebo
  čas prekročí hranicu. Predpoklad: atribúty existujúceho `Quote` sa na mieste nemenia (produkčný kód kurz
  vždy nahradí: bridge, overlay, overenie; grep potvrdil). Stráži to `ARB_CHECK_EVERY`.
- **Životnosť**: `sweep()` raz za sken zahodí kľúče, ktoré sken nepoužil. Počtový strop
  `max_entries=4 000 000` zahŕňa kľúče, hodnoty a snímky zápasov. Ďalší zápis nad strop pamäť
  vyprázdni a aktuálne volanie prejde na plný výpočet. Nie je to limit RSS.
- **Fallback**: akákoľvek výnimka pamäte → log, vyprázdnenie, plný výpočet toho istého volania. Zmena
  `BOOK_FAMILY` za behu pamäť vyprázdni; vlastná funkcia `family` a počítadlá lievika (`stats`) idú vždy
  plným výpočtom.

### Nelokálne závislosti – ako sú pokryté

| Závislosť | Riešenie |
|---|---|
| SILENT_BOOKS (druhý beh classify s `exclude`) | samostatný kľúč parametrov |
| `flipped_books` (h2h vs h2h_regtime) | vlastný záznam `("flip", sig h2h_regtime, sig h2h)` + parametre |
| tieň cien (`consistency.shadow`) | počíta sa vždy znova, len pre zápasy s tipom (čistá funkcia zápasu) |
| zmena členstva skupiny / prepárovanie | kľúč signatúr = `(ev.id, *members)`, obsah = trhy zlúčenej skupiny |
| overovanie (`compute()` v `_verify_*`) | tá istá pamäť; zmenené kurzy = iná signatúra |
| expirácia bez nových cien | časové hranice signatúry |
| výpadok zdroja / odobratý trh / suspendácia | iný obsah zápasu = iná signatúra; suspendácia = neplatná cena |
| neisté (provizórne) skupiny | rovnaká pamäť; každé hľadanie berie vlastný čas, ak `now` nie je daný |

## 3. Inkrementálne párovanie (`MatchMemo`)

Párovanie číta zo zápasu iba identitu (id, šport, liga, mená, začiatok vrátane `fold`/offsetu, fáza,
skóre, refs, …), nikdy kurzy. Kandidátov hľadá `merge_sources` aj `_hyp_scored` výhradne cez kľúče
(šport, časový blok ±1, predpona mena; rovnaké mená bez ohľadu na čas; široké okno LOOSE_TIME; kotvy).

- **Graf**: hrana = kandidátsky pár, ktorý niečo môže zmeniť (v PREMATCH pár bez tvrdého veta; vždy
  `gender_ambiguous`, kotvy, override). Komponent súvislosti sa spáruje sám presne ako v celku.
- **Trvalosť**: pri zmene identity zápasu sa prepočítajú len jeho hrany; komponent s rovnakými členmi,
  poradím a zdrojmi sa nepáruje – skupiny sa poskladajú z aktuálnych zápasov tými istými krokmi
  (`_copy`, `_promote`, `_join`) a neisté páry prejdú spoločným výberom `_hyp_select`.
- **Politika** v kľúči: threshold, time_tol, v2, `FAR_TIME`, overrides. Plný resolve ostáva pri
  `MATCH_STORE`, `MATCH_TIER3`, `MATCH_TIER3_SHADOW`, duplicitných id a v LIVE.
- **Strop grafu**: 250 000 hrán. Kontrola pred ďalším rozšírením chráni aj vstup s chybnou spoločnou
  kotvou. Po prekročení sa graf zahodí a platí plný `resolve`; vzťahy v rámci jednej knihy musia
  zostať v grafe, lebo vyradenie duplicity môže znovu povoliť kotvu.
- **LIVE** zostáva plný: konflikt skóre robí hypotézu aj z vetovaného páru, takže všetky LIVE páry v okne
  sú hranami a komponent je celý šport; skóre sa mení každý cyklus.

## 4. Záruky a hranice

Zaručené (diferenčne testované): rovnaké skupiny, provizórne skupiny, rozhodnutia, surebety (nohy,
vklady, zisk, poradie, klasifikácia, dôvody), počítadlá INVALID ako plný prepočet po každom prechode:
nezmenené snímky, malé a veľké zmeny kurzov, nové a odobraté zápasy, suspendácia a návrat, expirácia
bez nových cien, heartbeaty, odpojenie a návrat producenta, zmena identity zápasu, výpadok delt / plný
resync, neisté párovanie, prechod PREMATCH→LIVE, zmena rodín, DST fold, zmena FAR_TIME, kurz typu
`Decimal`, neplatná cena s nečitateľnou expiráciou, strop pamäte.

Hranice:
- In-place zmena atribútu existujúceho `Quote` nie je detegovaná snímkou (stráži `ARB_CHECK_EVERY`).
- Exaktnosť je voči `5a8ba3e`. Orezania z `5a8ba3e` (`_top_families`, os) môžu pri zhode ceny na úrovni
  ULP pri extrémnych kurzoch vybrať inú rovnocennú nohu (nezmenené v tejto vetve).
- Kontrola `*_CHECK_EVERY` je vzorková, nie dôkaz; pri rozdiele platí plný výsledok a chyba v logu.
- Arbitráž kontroluje `find_split`, ďalšie hľadania a počet nedatovaných kurzov nezávisle; pravidelné
  volanie jedného kroku nemôže odsunúť porovnanie druhého. PREMATCH `state.json` obsahuje počítadlá
  zásahov, pádov, nezhôd a dosiahnutia stropu. Pri návrate na plný režim nastav
  `ARB_INCREMENTAL=0`, `MATCH_INCREMENTAL=0`, `GC_FULL_SEC=0`; LIVE ponechaj `ARB_INCREMENTAL_LIVE=0`.

## 5. Výsledky benchmarku (namerané)

Prostredie: Apple M4, Python 3.11, `PYTHONHASHSEED=0`, syntetická heterogénna záťaž
(`tools/scale_bench.py`, `--scale 0.25`), PREMATCH cyklus ako `scan_once`: resolve → `find_split` →
classify (2× kvôli SILENT_BOOKS) → 2× `compute()` overovania. Zmena: 30 % nezmenených zápasov
potvrdených heartbeatom, posun hodín 20 s/cyklus, 0,1 % zmien identity.

| Knihy | Reprezentácie | Trhy | Kurzy |
|---|---|---|---|
| 8 | 2 239 | 52 696 | 108 831 |
| 25 | 11 388 | 242 411 | 502 414 |
| 50 | 34 265 | 712 026 | 1 477 795 |
| 100 | 121 282 | 2 482 457 | 5 159 622 |

Celý cyklus v ms, plný prepočet `5a8ba3e` → inkrementálny `f938d57` (behy postupne, nie súbežne; zhoda
všetkých výstupov v každom cykle; predvolený GC Pythonu):

| Cyklus | 8 | 25 | 50 | 100 |
|---|---|---|---|---|
| studený štart | 2 308 → 2 661 | 9 203 → 9 021 | 25 815 → 26 133 | 109 741 → 132 739 |
| 0 % zmien | 2 237 → 375 | 9 354 → 1 409 | 27 855 → 4 004 | 111 525 → 22 800 |
| 1 % | 2 668 → 493 | 9 049 → 2 118 | 25 756 → 6 824 | 111 092 → 39 994 |
| 5 % | 2 490 → 826 | 11 226 → 3 640 | 25 208 → 13 186 | 117 206 → 65 880 |
| 20 % | 2 500 → 1 300 | 8 806 → 5 849 | 25 551 → 16 946 | 116 420 → 73 236 |
| 100 % | 2 484 → 1 881 | 9 429 → 7 303 | 27 908 → 24 012 | 124 588 → 90 690 |
| 0 % po 100 % | 2 450 → 418 | 9 572 → 1 951 | 26 280 → 5 520 | 130 285 → 30 880 |
| peak RSS (MiB) | 142 → 205 | 561 → 780 | 1 622 → 2 129 | 5 251 → 7 233 |

100 kníh, 0 % zmien po fázach: resolve 23,8 → 7,3 s, `find_split` 35,5 → 7,8 s, classify 11,8 → 2,1 s,
overovanie (`compute()` 2×) 40,5 → 5,1 s. Ustálený resolve pri 100 knihách 7,3–15,2 s (plný 22,5–28,8 s):
komponenty grafu pri tejto hustote zrastajú (≈100–130 zmenených komponentov za cyklus prepáruje 25–28 tis.
reprezentácií, sekcia 6).

**Studený štart je pri 50–100 knihách pomalší**: `MatchMemo` najprv postaví graf (veto pre každý
kandidátsky pár v oboch smeroch, 50 kníh 555 tis. párov) a potom spáruje všetko plným behom – resolve
4,4 → 7,7 s (50) a 25,8 → 63,2 s (100), celý cyklus +21 % pri 100 knihách. Platí raz po štarte a po zmene
politiky párovania.

Diferenčný režim (`--engine diff`, plný výpočet vedľa inkrementálneho v tom istom procese, 25 kníh,
po opravách revízie): `equal_full=True` a `equal_resolve=True` vo všetkých 7 cykloch.

### Ďalšie prechody (namerané, kód `f938d57`, režim `diff` = plný a inkrementálny výpočet nad rovnakým vstupom)

| Scenár | Plný | Inkrementálny | Zhoda |
|---|---|---|---|
| Plný resync bez zmeny kurzov, 50 kníh (všetky `Quote` prestavané, `--heartbeat 1.0 --fracs 0,0`) | ≈ 22,5 s (resolve 3,5 s + arbitráž 18,9 s) | 2,7 s a 4,1 s | áno |
| Výpadok veľkej knihy, 25 kníh (zdroj prázdny v cykle 2, celý späť v cykle 3) | 6,3–7,8 s | 5,2 s (výpadok), 5,7 s (návrat), 2,1 s (potom) | áno |
| LIVE 50 kníh, 40 % zmien za cyklus (4 986 reprezentácií, 215 158 kurzov) | 1,9–2,0 s | 2,2–2,3 s | áno (4 cykly; LIVE graf = 6 komponentov, t. j. športy) |

Pri resyncu zasiahne pamäť každý zápas (43 890 zásahov), prepočítajú sa len signatúry (207 034 nových
snímok, obsah rovnaký). V LIVE je inkrementálna arbitráž o ≈12 % pomalšia (väčšina trhov sa mení
každý cyklus, réžia signatúr sa nevráti), preto `ARB_INCREMENTAL_LIVE=0`.

### Dlhý beh a GC

25 kníh, 41 cyklov (1 % zmien, posun 5 s/cyklus; čas GC cez `gc.callbacks`, v benchmarku `times_ms.gc`): počet
objektov sledovaných GC 2,114–2,118 mil. bez rastu, pamäť enginu ≈110 tis. hodnôt, RSS 680–692 MiB.
Čas cyklu 2,0–3,8 s kolíše podľa toho, či v ňom bežal 1 alebo 2 úplné zbery GC (generácia 2): 0,4–1,8 s
na cyklus, nájdený cyklický odpad **0** vo všetkých generáciách. Čas mimo GC mierne rástol
(1,4 → 1,8 s) bez rastu objektov či pamäte; príčina neurčená.

Úplný zber prechádza všetky dlhožijúce objekty (zápasy, kurzy, pamäte), a keďže každý cyklus vytvorí
veľa prežívajúcich objektov (nové zlúčené skupiny), Python ho spúšťa ≈1× za cyklus. Preto `GC_FULL_SEC`:
generácia 2 len ručne raz za 600 s, generácie 0/1 ostávajú automatické. Ustálený cyklus (benchmark
`--gc-full-every 10` = ručný zber po každom 10. cykle, zahrnutý v čase):

| Záťaž | Predvolený GC | ručný úplný zber | čas GC na cyklus |
|---|---|---|---|
| 25 kníh, Python 3.11 | 2,42 s | 1,82 s | 0,80 → 0,21 s |
| 25 kníh, Python 3.14 | 2,46 s | 1,94 s | 0,82 → 0,21 s |
| 100 kníh, Python 3.11 (3 cykly) | 42,97 s | 39,21 s | 6,26 → 1,56 s |

Pri 100 knihách trvá jeden úplný zber 3,9–5,3 s (pri studenom štarte 9,4 s) a drží GIL – zastaví aj
LIVE vlákno. Ručný zber stojí rovnako, ale raz za 10 minút namiesto ≈1× za sken. Riziko: cyklický odpad,
ktorý prežil do generácie 2, čaká na ručný zber (v meraní 0 objektov; log `Úplný GC: N nedosiahnuteľných
objektov` to ukáže v prevádzke).

## 6. Sharding

**Implementované v benchmarku, nie v produkcii.** `tools/scale_bench.py --shards n --ref <beh s --rows>`
spustí n procesov, každý páruje a hľadá len svoje športy (rozdelenie LPT podľa počtu reprezentácií) a
spojený výstup porovná riadok po riadku s behom bez shardov.

Šport je presná hranica: matcher nikdy nepáruje rôzne športy (prvé tvrdé veto) a arbitráž, tieň cien
aj klasifikácia sú funkciou jedného zápasu. `equal_ref=True` vo všetkých cykloch nižšie.

| Záťaž | Bez shardov | 2 procesy | 3 procesy | 4 procesy |
|---|---|---|---|---|
| 50 kníh, studený štart | 25 614 ms | 13 278 | – | 16 289 |
| 50 kníh, 0 % zmien | 3 771 | 2 695 | – | 2 715 |
| 50 kníh, 5 % | 12 163 | 6 167 | – | 5 839 |
| 50 kníh, 100 % | 19 050 | 10 842 | – | 10 625 |
| 100 kníh, studený štart | 120 336 | – | 87 190 | – |
| 100 kníh, 0 % | 21 241 | – | 14 162 | – |
| 100 kníh, 5 % | 58 135 | – | 31 573 | – |
| LIVE 50 kníh, 40 % | 1 943–2 039 (plný) | – | – | 1 388–1 642 |

(čas = najpomalší worker; procesy 2: futbal | zvyšok; 3: futbal | tenis+volejbal | ostatné.)

Strop je futbal (≈52 % reprezentácií): nad 2 procesy sa už nezrýchľuje. Jemnejšia presná hranica sú
komponenty grafu `MatchMemo` (nezávislé z konštrukcie). Ich veľkosť (syntetické dáta, PREMATCH):

| Knihy | Reprezentácie | Komponenty | Hrany | Najväčší komponent | 10 najväčších |
|---|---|---|---|---|---|
| 8 | 2 239 | 868 | 3 333 | 0,7 % | 4,3 % |
| 25 | 11 388 | 2 041 | 59 649 | 0,4 % | 2,9 % |
| 50 | 34 265 | 3 633 | 364 849 | 1,8 % (tenis 622) | 6,1 % |
| 100 | 121 282 | 6 674 | 2 737 452 | 9,0 % (tenis 10 946) | 16,8 % |

Hrany rastú superlineárne (3,5× reprezentácií → 7,5× hrán medzi 50 a 100 knihami). Tenis páruje
bez časového okna (LOOSE_TIME), takže pri 100 knihách sa 61 % tenisových reprezentácií spojí do jedného
komponentu; futbal má komponenty do 1 669. Zmena identity jedného zápasu v takom komponente prepáruje
tisíce reprezentácií (100 kníh: ≈130 zmenených komponentov → 25–28 tis. prepárovaných). Miera zrastania
závisí od kolízií 4-znakových predpôn mien v syntetickom generátore; na reálnych dátach nie je zmeraná.

**Prečo nie produkčné procesy po športoch dnes:** každý proces `surebet.main` má vlastných providerov,
overovanie (`_verify_bet365`, `_verify_books`, `_verify_ingest`), vlastný `RateLimiter` PulseScore
(limit 1 req/s na kľúč platí len v jednom procese), zdieľa `state.json`/`sent.json`/históriu v CWD a
deduplikáciu Telegramu. N procesov = N-násobné požiadavky na stávkovky a súbeh zápisov. Správny tvar je
jeden koordinátor (zber, overovanie, notifikácie, stav) a výpočtové procesy so stálou pamäťou pre svoju
skupinu športov, ktoré dostávajú len zmeny (posielať celý svet každý cyklus by stálo viac než výpočet).
To je ďalšia etapa; zrýchlenie je podľa merania ≈1,4–1,9× a obmedzené futbalom.

## 7. Párovanie – skupinové kandidáty a LIVE brána (`tools/match_candidates.py`)

Nemenia predvolené správanie; merané na syntetickej pravde (TRUTH) a reálnych menách.

- **Skupinové hypotézy** (porovnanie skupina–skupina namiesto všetkých surových dvojíc): 50 kníh PREMATCH
  1,56 s → 0,085 s, ale z 699 neistých párov stratí 408 (407 skutočne rovnakých zápasov, 1 rozdielny);
  LIVE 227 → 82 párov (stratí 143 pravých, 2 nepravé). Pridané páry 0. Výsledok: menej neistých tipov
  operátorovi (falošne negatívne), preto nie je predvolené.
- **LIVE predponová brána** (dvojica bez spoločnej 4-znakovej predpony mien sa neposudzuje):
  0 rozdielov v skupinách aj provizórnych skupinách pri 25/50/100 knihách; resolve 0,47 → 0,19 s
  (25), 2,52 → 1,25 s (50), 25,98 → 22,01 s (100). Reálne mená: 48 zlatých pozitívnych párov a 73
  zaznamenaných párov bez disjunktných predpôn. Na dostupných dátach výstupovo zhodná, ale nie dokázaná
  pre všetky vstupy → nezapnutá.
- Kvalita súčasného matchera na syntetickej pravde LIVE (100 kníh): presnosť 0,99997, úplnosť 0,85.

## 8. Integrácia a migrácia

1. Nasadenie bez zmeny `.env`: PREMATCH inkrementálne (arbitráž aj párovanie), LIVE plné.
2. Sledovať v logu `Inkrementálna arbitráž … sa líši` / `Inkrementálne párovanie sa líši` (kontrola proti
   plnému výpočtu) a `… nad strop` (vyprázdnenie pamäte). Každá z nich znamená fallback, nie chybný tip.
3. Rollback bez nového vydania: `ARB_INCREMENTAL=0`, `MATCH_INCREMENTAL=0` (panel alebo `.env`,
   reštart scannera) → kód aj výsledky ako `5a8ba3e`.
4. `MATCH_STORE=1` alebo `MATCH_TIER3*=1` vypínajú inkrementálne párovanie automaticky.
5. Pamäť: peak RSS +63 MiB (8 kníh) až +1,98 GiB (100 kníh) oproti plnému prepočtu (tabuľka vyššie) –
   zohľadniť `MemoryHigh` jednotky scannera.
6. `GC_FULL_SEC=600` je predvolený; návrat k správaniu Pythonu `GC_FULL_SEC=0`. Log `Úplný GC: …` raz za
   10 minút ukazuje počet nájdeného cyklického odpadu a trvanie zberu.

## 9. Zostávajúce úzke miesta

1. **Studený štart a reštart pri 100 knihách**: prvý cyklus 133 s (plný prepočet 110 s; resolve 63 s
   vrátane stavby grafu), t. j. dva intervaly PREMATCH (60 s) bez tipov. Pamäť nie je perzistentná
   naprieč reštartmi.
2. **Zosilnenie zmien skupinou**: jednotkou je trh zlúčenej skupiny; zmena jednej knihy zneplatní trh
   pre všetky knihy skupiny a zmena ktorejkoľvek čiary celú dimenziu čiar. Pri 100 knihách a 5 %
   zmenených zápasov sa prepočíta veľká časť dimenzií (`find_split` 7,8 s → 27,1 s). Jemnejšie jednotky
   (dvojice čiar, najlepšia cena na výsledok) by vyžadovali nový dôkaz zhody; zatiaľ nerobené.
3. **Zrastanie komponentov párovania** (sekcia 6): pri 100 knihách tenis 10 946 reprezentácií v jednom
   komponente; každá zmena identity v ňom prepáruje celý komponent.
4. **LIVE**: plný resolve pri 100 knihách 22–26 s pri intervale 3 s – v jednom procese nerealizovateľné.
   Konflikt skóre robí hypotézu aj z vetovaného páru, takže LIVE komponent je celý šport; inkrementálne
   párovanie LIVE preto nepomáha. Rieši to až zmena pravidla hypotéz (rozhodnutie o párovaní) alebo
   rozdelenie podľa športov (≈1,4×).
5. **Hypotézy zo surových dvojíc**: kandidáti pre neisté páry sú všetky dvojice reprezentácií v okne;
   skupinová verzia je 18× rýchlejšia, ale stráca pravé páry (sekcia 7).
6. **Jedno jadro**: scanner je jeden proces s GIL; sharding je overený len v benchmarku.
7. **Pamäť**: syntetická záťaž 100 kníh potrebuje v scanneri 5,3 GiB (plný) / 7,2 GiB (inkrementálny)
   peak RSS; pamäť enginu ≈ 1,6 mil. hodnôt + 18 tis. signatúr + graf 2,7 mil. hrán.
8. **Pauza úplného GC**: pri 100 knihách 4–5 s raz za `GC_FULL_SEC` (drží GIL, zastaví aj LIVE).
9. **Syntetické dáta**: veľkosti komponentov, podiel zmien a zhoda párovania sú z generátora; reálne
   dáta zo 100 kníh neexistujú.
