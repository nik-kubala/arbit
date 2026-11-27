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
2. Sledovať `incremental` v PREMATCH `state.json`: počty kontrol, rozdielov, výnimiek, evikcií a návratov na plný výpočet. Pri rozdiele, výnimke alebo prekročení limitu sa dotknutá pamäť vyprázdni a použije sa plný výsledok. Limity cache nie sú limitom RSS procesu.
3. Rollback enginu bez zmeny vydania: `ARB_INCREMENTAL=0`, `MATCH_INCREMENTAL=0`, `GC_FULL_SEC=0` (panel alebo `.env`, reštart scannera) → plný PREMATCH výpočet aktuálneho releasu a predvolené GC Pythonu.
4. `MATCH_STORE=1` alebo `MATCH_TIER3*=1` vypínajú inkrementálne párovanie automaticky.
5. Pamäť: peak RSS +63 MiB (8 kníh) až +1,98 GiB (100 kníh) oproti plnému prepočtu (tabuľka vyššie) –
   zohľadniť `MemoryHigh` jednotky scannera.
6. `GC_FULL_SEC=600` je predvolený; návrat k správaniu Pythonu `GC_FULL_SEC=0`. Log `Úplný GC: …` raz za
   10 minút ukazuje počet nájdeného cyklického odpadu a trvanie zberu.

### Overenie integrácie na proxmox2

`ff761e3` zlúčil vetvy `de554bb` a `13b095a` bez konfliktov. Nasadený
`2019b5475fd9d0bf9b0f1a00deef6b06e052e3cd` navyše obmedzuje rast memo tabuliek a grafu párovania,
porovnáva samostatne jednotlivé režimy arbitráže a počíta kurzy bez času potvrdenia aj ich expiráciu
rovnako ako plný výpočet. GC používa monotónny čas. Testy pokrývajú nezhodu, výnimku a dosiahnutie limitu:
plný výpočet rozhodne v rovnakom cykle, ďalšie cykly môžu memo znovu naplniť.

Debian 13.7, Python 3.13.5, izolovaná sieť, CPUQuota=100 %, bez swapu. V oboch režimoch 26 rovnakých
cyklov vrátane heartbeatov, cenovej zmeny, expirácie zdroja, resynchronizácie a zmeny identity.
Rovnaký úplný GC po každom desiatom cykle oddeľuje porovnanie enginov od nastavenia GC.
`tools/native_engine_bench.py`: spustiť `--book fortuna|tipos --engine full|inc --cycles 26 --gc-full-every 10`,
potom porovnať uložené JSON cez `--compare FULL INC`. Vzorky sú škálované z fixture, nie nameraná živá ponuka.

| Zdroj | Zápasy / trhy / výbery | CPU prvý cyklus (ms) | CPU cenová zmena (ms) | CPU opakovaný cyklus (ms) | Latencia opakovaného cyklu (ms) | Peak cgroup (MiB) |
|---|---:|---:|---:|---:|---:|---:|
| Fortuna | 1 486 / 139 964 / 368 748 | 357,2 → 333,9 | 50,7 → 31,8 | 44,7 → 27,1 | 44,8 → 27,2 | 125,58 → 125,95 |
| Tipos | 1 713 / 146 886 / 1 106 695 | 998,7 → 733,3 | 633,0 → 311,9 | 628,3 → 314,9 | 628,5 → 314,9 | 262,91 → 327,42 |

CPU v tabuľke zahŕňa export z `OddsStore` do scannera, párovanie a arbitráž. Nenačítava pri tom HTTP
snímku; príprava a import fixture trvali samostatne ~2,8–2,9 s Fortuna a ~5,4–5,5 s Tipos. Opakovaný
CPU klesol o 39 % a 50 %, ale Tipos potreboval o 65 MiB viac v cgroup (RSS opakovaného cyklu
270 → 293 MiB). Všetkých 26 cyklov pre každý zdroj malo identické výstupy bez fallbacku; pozitívne
príležitosti a zmeny pri párovaní overil samostatný diferenciálny beh s ôsmimi zdrojmi. Jeden živý
zdroj sám osebe neoveruje krížové stávky. Lokálnych 300 menších cyklov na zdroj vrátane 30 úplných
GC tiež zachovalo zhodu. Nie je to dôkaz pamäťového stropu pri dlhom spoločnom behu.

Na serveri bol reštartovaný iba štandardný Inspector. Pôvodný `0c25c45795093463d74fb1a5e94ec85aca984856`
zostal cieľom rollbacku. V izolovanom procese na Debiane bola overená kombinácia
`ARB_INCREMENTAL=0 MATCH_INCREMENTAL=0 GC_FULL_SEC=0`: oba výpočty PREMATCH plné, LIVE plné a normálne
GC Pythonu. Bežné migračné blokácie, prístupy a produkčné limity zostali nedotknuté.

### Živý Fortuna PREMATCH, 27. novembra 2026

Oddelený watchdog pustil scanner až po zbere deklarovanej ponuky s detailmi. Katalóg a prvý úplný
zber trvali 1 719 s podľa enginu, štart scannera pri t+1 753,7 s: 2 685/2 685 detailov. Posledná
vzorka: 36 športov, 494 súťaží, 2 717/2 717 detailov, 212 220 trhov, 481 554 ponúkaných kurzov.
Test sa zastavil na vlastnom časovom limite t+3 550,7 s, bez odmietnutia prístupu.

Snímka pre scanner: 200 197 235 B NDJSON, čítanie/dekódovanie 5,64 s, prvý sken po 10,51 s.
595 skenov, typické trvanie 0,9 s (p95 1,1 s v 178 vzorkách), typický odstup 3,01 s. Po prvej minúte
scanner použil 0,446 jadra; cgroup peak 1 218 MiB, RSS peak 1 225 MiB. Producent 0,128 jadra/713 MiB,
izolovaný Inspector 0,022 jadra/737 MiB (priemer za beh/peak cgroup). Host priemer CPU 6,66 %, CPU PSI
max 15,09 %, memory PSI 0, swap-out 0, najmenej 26,46 GiB dostupnej RAM.

Posledný stav scannera: 2 030 424 zásahov / 3 890 missov arbitráže a 923 398 / 1 650 párovania.
22 kontrol arbitráže a 29 kontrol párovania: bez nezhody, výnimky, evikcie alebo fallbacku. Dva úplné
GC trvali 0,77 a 0,79 s. Pri `MemoryHigh=2G` / `MemoryMax=3G` nenastal `memory.high`; starý živý
beh s úplným enginom a menšou ponukou mal 16 zásahov pri 1 GiB / 1,5 GiB. Tam spotreba scannera dosiahla
1,00 jadra, medián skenu 5,0 s a peak cgroup 1 028 MiB. Ide o dve živé vzorky, nie kontrolované A/B.

**Obnova detailov:** 13 827 požiadaviek (3,90/s vrátane štartu, posledná minúta 3,93/s), z toho
11 115 úspešných detailov. Starý pokles na 0,63/s sa nezopakoval; v starom behu neboli na konci úlohy
po termíne, režim `balanced` vtedy čakal na splatnosť. Tu kapacita 4/s nestačila na konečný dopyt
4,77/s, vrátane štruktúry ponuky. Bez zvýšenia limitu, zmeny priorít alebo posúvania potvrdení.
Kurzy na konci 886/2 858 s (medián/p95, posledná cenová vzorka), najstarší detail 3 394 s,
134 detailov po plánovanom termíne. Druhá úplná obnova sa nepreukázala: vzdialené zápasy majú
interval až 3 600 s od prvého detailu. Prvý úplný zber nie je dôkaz čerstvosti celého katalógu.

### Živý Tipos PREMATCH, 27. novembra 2026

Spustené až po úplnom vypnutí Fortuny a odobratí jej povolenia. Watchdog zastavil test pri t+56,2 s:
host CPU PSI (some avg10) 22,61 % prekročil 20 %. CPU hosta pritom v priemere 4,96 %, memory PSI 0,
swap-out 0, dostupná RAM najmenej 28,24 GiB. Bez automatického reštartu a bez odmietnutia prístupu.

Posledná stavová vzorka: objavených 29 športov, 31 úspešných požiadaviek, nastavený minimálny odstup
1 s. Žiadny potvrdený úplný prechod, žiadne použiteľné publikované dáta v poslednej vzorke a štart
scannera správne zablokovaný. Zberač spotreboval 13,09 CPU-s, peak cgroup 613 MiB / RSS 617 MiB.
Nie je to rovnocenné meranie proti historickému peaku 5,4 GB pri plnej ponuke. Vek cien, opakovaný
zber a živú spotrebu inkrementálneho scannera tento pokus nedokázal zmerať.

Vzostup CPU PSI sa časovo zhodoval s tlmením testovacieho Inspectora na jeho kvóte 35 %: avg10 až
32,55 %, 5,08 s kumulatívneho throttlingu do stopu. Zberač mal pritom PSI 0 % a len 18 ms tlmenia.
Inspectora treba preveriť na rovnakej Tipos snímke offline (najprv bez neho, potom s jeho importom);
z tejto korelácie sa nedá odôvodniť zmena prahu watchdogu ani nový živý štart.

Obe povolenia boli odobraté, jednorazové záznamy pokusov ostali. Bežné migračné blokácie bez
`/run/surebet-server/live-approved` ostali účinné. Vtedy chýbal úplný živý Tipos prechod a ustálené
meranie scannera; Fortuna nezopakovala kompletný refresh.

### Tipos: overenie CPU kvóty Inspectora na `proxmox2`

Rovnaké vydanie `2019b5475fd9d0bf9b0f1a00deef6b06e052e3cd`, bez sieťových volaní.
Pri pôvodnom živom stope stúpol CPU PSI hosta v posledných 6 s z 3,27 % na 22,61 %.
CPU PSI Inspectora stúpol z 7,45 % na 32,55 %. Kumulatívne tlmenie Inspectora
5,08 s vs. 18 ms u zberača s PSI 0 %. Priemer CPU hosta 4,96 %: nie bežná saturácia hosta.

Replay použil zmrazené fixture z `tools/remote_deployment_bench.py`, profil Tipos:
1 713 udalostí, 146 886 trhov, 1 106 695 výberov, snímka NDJSON 162 541 931 B, tri delty
po 20 udalostiach s cenovou zmenou. Išlo o skutočné `decode_changes` a `Hub._apply`
s dočasnou SQLite históriou, nie HTTP ani syntetickú CPU slučku. Systemd `PrivateNetwork=yes`,
iba `AF_UNIX`, perioda kvóty 100 ms; pred každou variantou návrat CPU PSI na východiskovú úroveň
(do 0,10 percentuálneho bodu päť meraní po sebe) a nezmenené prahy watchdogu.

| Kvóta jedného jadra | Host CPU PSI max | Cgroup CPU PSI max | Tlmené periódy / všetky | Tlmenie | Snímka a delty |
|---|---:|---:|---:|---:|---|
| 35 % | 23,12 % | 20,93 % | 50/51 | 3,249 s | stop pred dokončením snímky |
| 50 % | 20,73 % | 15,84 % | 55/55 | 2,702 s | stop pred dokončením snímky |
| 100 % | 0,00 % | 0,00 % | 0/80 | 0 s | všetky štyri dávky aplikované |

Pri 100 %: snímka 7,422 s (dekódovanie 6,790 s, aplikácia 0,633 s), delty 224/48/46 ms,
peak cgroup 601,78 MiB. Dva dokončené importy pri 100 % mali rovnaký kontrolný súčet
poradia a veľkostí dávok, stavu `APPLIED` a počtu uložených udalostí; nejde o hash každej ceny.
Prvý kontrolér po úspechu workera skúsil zastaviť už zrušenú jednotku a nezapísal konečné počítadlá.
Opravený offline kontrolér zopakoval len 100 %, vrátane merania tlmenia (`surebet-tipos-inspector-quota-verify-100.service`).

Aj pri nevyťaženom hoste dokázala nízka kvóta sama prekročiť ochranný prah. Pre izolovaný Inspector
odporúčame 100 % jedného jadra ako strop, nie rezerváciu. Produkčný Inspector sa nemenil.

### Tipos PREMATCH: úplný živý retest pri 100 %

`proxmox2`, rovnaké vydanie `2019b5475fd9d0bf9b0f1a00deef6b06e052e3cd`.
Izolovaný watchdog `surebet-tipos-retest-2019b54-quota100-guard.service`, InvocationID
`8bc72e3c51224a8b8abf37322e8d2524`. Oproti prvému pokusu iba izolovaný Inspector dostal vyššiu
kvótu (100 %/100 ms; nastavenie kvóty zberača a scannera ostalo 100 %/100 ms). CPU PSI/memory PSI
stop 20 %/1 %, dostupná RAM najmenej 12 GiB, žiadny swap-out. Povinná úplná vstupná ponuka pred
štartom scannera; bez LIVE, Fortuny, ostatných kníh, PulseScore, Tier 3 ani notifikácií.

| Pokrytie | Prvý úplný prechod | Posledný úplný prechod |
|---|---:|---:|
| Čas od začiatku meraného behu | 79,09 s | 3 468,68 s |
| Športy / súťaže | 29 / 514 | 30 / 514 |
| Zozbierané / deklarované udalosti | 2 416 / 2 416 | 2 349 / 2 349 |
| Unikátne / deklarované trhy | 168 439 / 168 441 | 164 947 / 164 948 |
| Ponúkané výbery | 667 208 | 658 675 |

Všetkých 20 prechodov bez chýbajúcej udalosti, čakajúceho športu alebo čiastočného detailu.
Ďalších 19 prechodov malo odstup medián 180,17 s (149,13–184,40 s). `GetEvents` nesie detaily
po stránkach športu, bez samostatného dotazu pre každý zápas. Rozdiel 1–2 trhov je oproti surovému
`DetailCount`; mapovanie deduplikuje detaily s rovnakým ID a preskakuje chýbajúce ID, no jednotlivé
rozdielne záznamy sa nezachytili. Scanner štartoval v t+100,27 s, prvý sken dokončil o 10,61 s.
Koniec na plánovanom termíne t+3 550,0 s, nie na ochrannej hranici.

972 úspešných volaní: 1 session, 20 katalógov, 951 stránok udalostí. Priemer 0,274/s, medián/p95
60-sekundových okien 0,166/0,783/s, pozorované maximum 0,999/s. Minimálny odstup nezmenený (1 s).
Vek ponúkaných výberov podľa potvrdenia trhu, inak udalosti: posledná vzorka 70/74 s (medián/p95;
t+3 498,5 s), p95 naprieč minútovými vzorkami od prvého úplného prechodu 57–189 s.

| Rola | Priemer jadier | Peak cgroup / RSS (MiB) | Tlmené periódy / všetky | Tlmenie |
|---|---:|---:|---:|---:|
| Zberač | 0,040 | 950 / 957 | 131 / 16 040 | 0,111 s |
| Inspector | 0,016 | 576 / 583 | 68 / 16 176 | 0,055 s |
| Scanner | 0,557 | 1 122 / 1 128 | 4 181 / 21 458 | 2,686 s |

CPU hosta priemer 10,36 %, dostupná RAM min. 26,49 GiB. Host CPU a memory PSI (avg10), CPU PSI
všetkých troch cgroups, swap-out aj `memory.high`/OOM udalosti: 0 v meraniach. Samostatný cgroup
memory PSI sa nezaznamenával. Peak zberača ~1,00 GB je približne o 82 % nižší než historických
5,4 GB v kombinovanom behu na pôvodnom hoste; porovnanie je orientačné, nie kontrolované A/B.

| Príjemca | Prvá dátová snímka | Neprázdne delty | Dekódovanie p50/p95 pri delte |
|---|---|---:|---:|
| Inspector | 95,33 MiB · 1 039 udalostí · 4,60 s načítanie + 587 ms aplikácia | 222 | 2,70 / 879 ms |
| Scanner | 124,25 MiB · 2 416 udalostí · 4,77 s načítanie | 148 | 32,02 / 1 274 ms |

Inspector pred prvou dátovou snímkou prijal 236 prázdnych štartovacích snímok, po nej už žiadny
resync. Všetkých 222 neprázdnych delt aplikovaných (p50/p95 2,42/308 ms). Obe dátové snímky NDJSON.
Čas načítania zahŕňa čítanie tela, nie iba JSON parser. Scanner apply sa nemeral oddelene.
Scanner: 1 135 skenov, odstup p50/p95 3,001/3,611 s. Čas skenu p50/p95 1,2/1,4 s (343 vzoriek).
Konečný bridge 1 759 udalostí / 89 877 exportovaných trhov / 261 479 kurzov.
Zásahy memo: párovanie 99,90 % (1 766 530 / 1 768 225), arbitráž 99,85 %
(3 788 830 / 3 794 700). Porovnanie s plným výpočtom: 56 kontrol párovania a 44 arbitráže,
bez rozdielu, výnimky, fallbacku či vyhodenia z cache. Jeden bookmaker netestuje súbeh zdrojov.

Po termíne všetky štyri dočasné jednotky neaktívne bez reštartov, porty 18790/18793 uvoľnené,
žiadne `*approved`, obe značky `ATTEMPTED` zachované. Bežný Inspector a monitor bez reštartu;
rovnaký release a migračné blokácie. Na pôvodnom hoste sa nepracovalo.
Samostatný Tipos prešiel: vhodný na kontrolovaný kombinovaný test po samostatnom schválení, nie
na neobmedzenú prevádzku. Najprv offline preveriť súbeh dvoch veľkých importov. Živý test rozfázovať,
nechať rovnaké prahy a zapnúť spoločný scanner až po overenom úplnom zbere oboch zdrojov. Zmerať
súbežné peaky, využitie cache a čerstvosť použiteľných trhov; druhú úplnú obnovu Fortuny overiť podľa ID.

### Fortuna: čerstvosť pri 4 požiadavkách/s (offline)

V predchádzajúcom živom behu bolo za 3 547,7 s vykonaných 13 827 volaní, z toho 11 115 úspešných
detailov (3,133/s). Katalóg spotreboval 2 711 volaní (~0,764/s), prevažne 1 868 zoznamov zápasov
a 438 zoznamov súťaží. Jedna požiadavka ešte nebola v konečnom rozpise výsledkov. Latencia poslednej
minúty p50/p95 63/118 ms pri dvoch workeroch. Pri 3,90 volania/s je úzkym miestom rozpočet volaní
a rozdelenie obnovy, nie čakanie na worker.
Medzi prvou vzorkou s úplným zberom (t+1 753,7 s) a poslednou vzorkou pribudlo
5 774 úspešných detailov za 1 794 s (**3,219/s**), z 6 952 volaní. V poslednej minúte
bolo 178 detailov (2,967/s). Vysoký počet detailov sám o sebe nedokazuje druhý úplný prechod.

Plnú náhradu trhov poskytuje iba detail jedného `fixtureId`. Katalógové zoznamy neobsahujú úplné ceny
ani dôkaz, že sa detail nezmenil. Plánovač už deduplikuje rozpracované úlohy, prednostne zbiera chýbajúce
detaily a bežnú obnovu štruktúry obmedzuje žetónmi. Agregované logy nerozlíšia predčasne opakované ID
od oprávnených obnov. Zachytené dávkové `/fixtures/markets/overview` pokrýva len vybrané trhy a je
overené pre dve ID; vedľajší kanál v `balanced` má hranicu päť. Žiadny potvrdený plný PREMATCH bulk,
push ani prírastkový upstream. Interná delta do Inspectora neznižuje počet požiadaviek na Fortunu.

Pri statickej ponuke 2 717 udalostí je teoretické minimum **679 s** na úplný okruh, ak by všetky 4/s
išli na detaily. Pri pozorovanej kapacite po prvom úplnom zbere je rovnomerný okruh **844 s (14 min 4 s)**;
pri tempe poslednej minúty **916 s (15 min 16 s)**. Ide o model, nie dosiahnutý p95 ani garanciu.
Nezahŕňa zmenu ponuky, výpadky ani nerovnomerné časy štartu.
Pozorovaný p95 2 858 s nie je fyzikálna hranica. `balanced` rozdeľuje detaily do intervalov
120/300/900/3 600 s, takže vzdialené udalosti čakajú dlhšie. Odhadovaný dopyt 4,769/s vrátane katalógu
presahuje strop 4/s o 19,2 %. Všetky termíny naraz nie je možné splniť.

| Model pri 3,219 úspešných detailoch/s | Prioritná skupina | Interval ostatných |
|---|---:|---:|
| Rovnomerné poradie | – | 14 min 4 s |
| 300 udalostí každých 5 min | 1,0 detailu/s | 18 min 9 s |
| 600 udalostí každých 5 min | 2,0 detailu/s | 28 min 57 s |

Samotných 1 928 udalostí, ktoré v poslednej vzorke prešli cez bridge scannera, by pri intervale 300 s
potrebovalo 6,43 detailu/s. Priorita jednotlivého trhu v detaile neušetrí volanie; priorita podmnožiny
udalostí spomalí ostatné. Režim `max` už používa poradie od najstaršieho detailu, bez rovnakej priority
blížiaceho sa štartu. Bez stopy po ID a porovnania pri rovnakom rozpočte nemeníme plánovač.
Ďalšie rozhodnutie potrebuje zmerať p95 vek použiteľných trhov, čas do prvého úplného detailu a najdlhšie
čakanie ostatných. Pri tejto diagnostike sa na Fortunu neposlali žiadne nové požiadavky.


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
