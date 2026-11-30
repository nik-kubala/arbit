# Porovnanie profilov párovania A/B v Inspectore

Voliteľný, predvolene **vypnutý** režim: Inspector počíta arbitráž dvoma profilmi párovania nad tým istým
vstupom. A je produkčný profil (ten istý číta scanner), B je tieňový experiment. Kód: `surebet/match_profiles.py`,
`surebet/inspector/arb.py`, `compare.py`, `arb_history.py`, `compare_replay.py`; testy `inspector/tests_compare.py`.

## Profily

Profil je pomenovaná sada parametrov pravidiel, ktoré už existujú v kóde. Nič sa nehádá: neznámy parameter
alebo hodnota mimo rozsahu je chyba (`match_profiles.normalize`).

| Parameter | Vrstva | Predvolené | Význam |
|---|---|---|---|
| `spelling_tolerance` | overená | áno | rovnaká dôveryhodná kotva s iným nezamapovaným zápisom mien = neoverený pár (`matcher._spelling_only`), nie rozpor |
| `diagnostic` | diagnostická | áno | neoverení kandidáti (len Inspector, nikdy sa nepublikujú) |
| `min_confidence` | diagnostická | 0 | najnižšia istota neovereného páru, ktorý profil prijme |
| `containment_tiers` | diagnostická | áno | skrátený/predĺžený názov tímu 70 %, inak 60 × podobnosť |
| `anchor_substitution` | diagnostická | áno | spoločná kotva nahradí chýbajúcu zhodu mena jednej strany |
| `orientation_dominance` | diagnostická | áno | pri oboch možných poradiach strán vyhrá jednoznačne silnejšie |
| `witness_veto` | diagnostická | nie | hlavička bez cien (svedok inej rodiny) zamietne skupinu |
| `window_sec` | diagnostická | 300 | najväčšia odchýlka výkopu porovnávaných hlavičiek |

Predvoľby: **Aktuálne pravidlá (10b6b7e)**, **Pravidlá c5cc0ed** (všetky opravy z 29. 11. vypnuté – na
uložených snímkach dáva presne pôvodné čísla c5cc0ed: 273 skupín, úplnosť 19,8 %), **Iba overené zápasy**,
**Neoverené až od istoty 90 %**.

Overená vrstva mení skupiny, z ktorých publikuje scanner. Diagnostická vrstva mení len neoverené riadky Inspectora.

## Súbor profilov a scanner

`MATCH_PROFILES_FILE` (systemd: `/var/lib/surebet-server/identity/match_profiles.json`, obe služby). Zapisuje
ho **iba Inspector**, vždy celý (dočasný súbor + `os.replace`); každá zmena zvýši revíziu. Pri štarte ho
Inspector založí s predvoleným stavom, ak chýba. Poškodený súbor: Inspector ukáže chybu a bez zmeny ho
neprepíše; scanner ponechá posledný platný profil.

Scanner pri každom resolve skontroluje mtime a použije **len produkčný profil** (overenú vrstvu); zmena platí
bez reštartu. Použitú revíziu potvrdzuje v `match_profiles.scanner.json` (aspoň raz za 60 s). Inspector ukazuje,
či scanner používa tú istú overenú vrstvu ako A; potvrdenie staršie ako 15 min je chyba. Profil B scanner nikdy
nečíta.

Pravidlá zmien:

- B sa dá meniť kedykoľvek (predvoľba alebo vlastné parametre).
- A sa dá priamo meniť len v diagnostickej vrstve. Overenú vrstvu produkcie mení iba **povýšenie** B.
- Povýšenie overí: zapnuté porovnanie, B ≠ A, aspoň 20 spoločných vstupov v aktuálnom behu, žiadna chyba
  tieňa, tieň spracoval aspoň 50 % vstupov A, overené páry B nemajú viac chybných štítkov ako A a pri zmene
  overenej vrstvy aktuálne potvrdenie scannera. B potom dostane doterajšiu produkciu (porovnanie pokračuje
  opačne). Zdôvodnenie a čísla sa uložia do histórie zmien produkcie.
- **Spätný krok** vráti produkciu pred poslednú zmenu (aj spätný krok je ďalšia zmena, dá sa vrátiť).

## Spoločný vstup a izolácia

Jeden cyklus (`ArbSearch.run_once`): Inspector zostaví nemenný vstup `Input` (exporty všetkých stávkoviek,
snímka registra identít, rodiny, svedkovia hlavičiek, čas `now`, revízia vstupu = poradové číslo + verzie
stromov stávkoviek + revízia registra). Dráha A z neho počíta, potom sa zostaví spoločná kontrola `Check`
(čas, register a snímka hubu). B počíta z toho istého `Input` a kontroluje v tej istej `Check` – rovnaký čas
výpočtu aj kontroly. Jediný živý údaj pri kontrole je novšie stiahnutie trhu, ktoré môže príležitosť len vyradiť.

Zdieľa sa iba to, čo nezávisí od profilu: export, normalizácia, register, svedkovia, pečiatky hlavičiek a
štítky. Každá dráha má vlastnú pamäť párovania (`MatchMemo`), kandidátov (`CandidateMemo`), životné cykly
príležitostí a históriu. Cache čistých funkcií posudzovania má každá sada pravidiel vlastnú
(`confidence._fns`), takže iný profil nevytlačí cudzie výsledky. Inspector (A ani B) nič neposiela a nezapisuje
do registra identít; chyba B je zapísaná ako medzera a na A nemá vplyv.

Rovnaké profily v oboch dráhach dávajú rovnaké výsledky (test aj tri produkčné snímky: 316 príležitostí,
7 990 párov, 0 rozdielov).

## Čo Inspector ukazuje

Pre každú dráhu: spracované vstupy a podiel z A, posledná revízia vstupu, oneskorenie (od snímky po výsledok),
trvanie a CPU výpočtu (`thread_time`), zmena RSS procesu počas výpočtu (približné, len s `/proc`), stav,
kandidátske páry, overené a neoverené páry, aktívni kandidáti arbitráže, rozlíšené príležitosti (overené/
diagnostické), životnosti (p50/p90/max; prerušené pauzou alebo zmenou profilu sa nepočítajú), zamietnutia a
dôvody zániku. Zoznamy príležitostí A a B sú vedľa seba s rovnakými filtrami; štítok „oba profily / len A /
len B“ porovnáva presné natívne nohy (nie kľúč skupiny).

Porovnanie sa počíta **len na vstupoch, ktoré spracovali obe dráhy**. Ak B spracoval menej vstupov, Inspector to
povie výslovne a súčty dráh neporovnáva. Pre posledný spoločný vstup sú konkrétne rozdiely príležitostí a párov
s príčinou. Príčina páru sa určuje kontrafaktuálne: posúdenie páru s pravidlami A, s pravidlami B a s
pravidlami A, v ktorých sa zmení jediný parameter na hodnotu B. Rozdiel overenej vrstvy pomenúva rozsudok
`identity_anchor_conflict` proti `identity_anchor_unverified_names`. „Iné zloženie skupiny“ znamená nepriamy
dôsledok (pár je posúdený rovnako, ale skupinu zamietol iný jej člen). Príležitosti sa vysvetľujú vždy,
páry len vzorkou do 300 na vstup.

### Štítky správnosti

Nezávislý štítok je rovnaké Betradar ID v natívnych referenciách: FortunaSK a Tipos `sportradar`, NikeSK
`nike-betradar`, Synottip `synottip-statistics`. Páry s NikeSK alebo Synottip sú nezávislé aj od overenej cesty
(ich ID nie sú dôveryhodné kotvy), páry FortunaSK–Tipos môže overená cesta použiť ako kotvu – preto sa
vykazujú zvlášť („nezávislé“). Vyšší počet príležitostí ani párov nie je lepšia presnosť.

## História

`arb_history.sqlite3` v `--history-dir` (rovnaké limity `--retain-days`, `--retain-mb`, `--min-free-mb`).
Riadok = jeden výskyt príležitosti dráhy s verziou a odtlačkom profilu, revíziou konfigurácie, revíziou vstupu,
časom zistenia a kontroly. Zápis len pri zmene. Mazanie histórie A, B alebo oboch nezastaví výpočet ani
nezmení aktívne príležitosti; aktívny výskyt sa pri ďalšej zmene zapíše znova. Štatistiky behov (`runs`) mazanie
nemení. Beh = pevné profily a nastavenie počas hľadania; zmena profilu alebo porovnania začne nový beh.
Po reštarte sa nedokončený beh uzavrie poslednou aktualizáciou a aktívne výskyty dostanú stav `interrupted`.

## Zdroje a stráž

Tieň beží až po A, v čase, ktorý by A inak čakala (A sa oneskorí len o to, čo B presiahne interval). Pred každým
vstupom rozhodne `compare.ShadowGuard`, prísnejšia ako STOP prevádzkového zberu (`server/collection_guard.py`):

| Meranie | Pauza tieňa | Obnova (60 s súvisle) | STOP zberu |
|---|---|---|---|
| CPU PSI some avg10 | ≥ 10 % | < 5 % | ≥ 20 % |
| pamäťový PSI some avg10 | ≥ 0,5 % | < 0,1 % | ≥ 1 % |
| MemAvailable | < 14 GiB | ≥ 15 GiB | < 12 GiB |
| swap-out | akýkoľvek nový | – | akýkoľvek |
| RSS Inspectora | > 3 072 MB | – | – |
| oneskorenie A | > 60 s | – | – |

Chýbajúca metrika je pauza, nie nula. Rozpočet CPU tieňa je podiel jedného jadra v 5-min okne (predvolene
20 %, nastaviteľné v Inspectore). Vynechaný vstup je medzera s dôvodom (`pause`, `budget`, `error`); pri pauze sa
aktívne príležitosti B ukončia ako prerušené. Fronta nie je: B po pauze spracuje najnovší vstup.

## Overenie na uložených produkčných snímkach

Tri snímky proxmox2 z 29. 11. 2026 (`compare_replay run`, min. zisk −3 %, súčet za snímky; A = aktuálne pravidlá):

| B | Príležitosti oba / len A / len B | Páry oba / len A / len B | Príčiny rozdielov príležitostí | Overené páry A / B (TP/FP) | Úplnosť neoverených A / B |
|---|---|---|---|---|---|
| rovnaký profil | 316 / 0 / 0 | 7 990 / 0 / 0 | – | 490/0 / 490/0 | 69,8 % / 69,8 % |
| c5cc0ed | 137 / 179 / 5 | 2 205 / 5 785 / 9 | iný zápis mien 171, skrátený názov 152, zloženie skupiny 57, kotva 6, poradie strán 1 | 490/0 / 490/0 | 69,8 % / 19,6 % |
| len `spelling_tolerance` vypnuté | 145 / 171 / 0 | 2 946 / 5 044 / 0 | iný zápis mien 171, zloženie skupiny 93 | 490/0 / 490/0 | 69,8 % / 27,0 % |
| neoverené od 90 % | 98 / 218 / 0 | 493 / 7 497 / 0 | prah istoty 218 | 490/0 / 490/0 | 69,8 % / 6,0 % |

Overené skupiny (169/161/160) sú vo všetkých variantoch rovnaké: na týchto snímkach `spelling_tolerance`
nemení skupiny, z ktorých publikuje scanner. Žiadny variant nemal chybný štítok (všetky FP = 0), takže presnosť
tu profily nerozlišuje; líšia sa úplnosťou. Výsledky: `surebet-scanner-evidence/arb-ab-compare-20261130/replay/`.

## Meranie na proxmox2 (30. 11. 2026)

Okná po 10 min (vzorka každých 10 s; `ab-measure.py` v `surebet-scanner-evidence/arb-ab-compare-20261130/`),
hľadanie arbitráže beží, 6 jadier. Od 12:19 Tipos vracal `invalid_json` (výpadok na strane stávkovky, nie
zmena tohto vydania), preto sú merania v dvoch skupinách a porovnávajú sa len v rámci skupiny.

| Fáza | Tipos | Inspector CPU / RSS max | Perióda dráhy A | B: pokrytie, CPU | CPU PSI priemer / max | Scanner cyklus p50 / p95 |
|---|---|---|---|---|---|---|
| P0 starý kód (10b6b7e), len A | áno | 90,4 % / 2 000 MiB | – | – | 5,23 / 8,72 % | 4,58 / 7,46 s |
| P1 nový kód, porovnanie vypnuté | áno | 88,5 % / 1 588 MiB | 11,2 s | – | 5,06 / 10,33 % | 3,51 / 4,71 s |
| P2 A + B rovnaký profil, strop 50 % | áno | 104,0 % / 1 668 MiB | 15,8 s | 98 %, 0,35 jadra | 5,66 / 10,01 % | 3,81 / 5,68 s |
| P3 A + B c5cc0ed, strop 50 %, min. −3 % | áno | 104,0 % / 1 877 MiB | 17 s | 0,30 jadra | 5,84 / 10,08 % | 3,96 / 5,72 s |
| P6 nový kód, porovnanie vypnuté | nie | 72,3 % / 1 380 MiB | 8,3 s | – | 3,99 / 6,49 % | 2,98 / 4,04 s |
| P5 A + B c5cc0ed, strop 20 %, min. −3 % | nie | 96,5 % / 1 384 MiB | 9,2 s | 56 %, 0,19 jadra | 4,39 / 6,90 % | 3,01 / 3,85 s |
| P4 A + B c5cc0ed, strop 50 %, min. −3 % | nie | 104,6 % / 1 262 MiB | 9,5 s | 99 %, 0,34 jadra | 4,74 / 7,35 % | 3,07 / 3,92 s |

Vo všetkých fázach: MemAvailable ≥ 18,1 GiB, pamäťový PSI 0, swap 0, žiadny reštart služieb, stráž tieňa
nepozastavila B ani raz (pauzu overujú len testy). RSS Inspectora rastie s dobou behu od reštartu, porovnateľná je
zmena RSS počas výpočtu B: p95 13–16 MB. Scanner beží na jednom jadre (~98 %, s výpadkom Tiposu ~81 %) a jeho
cyklus kolísal medzi oknami viac (P0 vs. P1 bez zmeny záťaže: p95 7,46 vs. 4,71 s) ako rozdiel s tieňom.

- **Réžia:** strop 20 % = B spracuje ~55 % vstupov za ~0,2 jadra, perióda A +11 %. Strop 50 % = B takmer každý
  vstup za ~0,35 jadra, perióda A +15 % pri ľahšej záťaži a +41 % pri plnej (A sa nespomalí, len sa obnovuje
  zriedkavejšie, lebo B beží v tom istom vlákne po A). Oneskorenie výsledku A od snímky sa nemení.
- **Rovnaké profily naživo (P2):** 43 spoločných vstupov, 2 936 párov zápasov v oboch, 0 rozdielov.
- **c5cc0ed naživo (P4, priemer na spoločný vstup):** príležitosti oba 15,1 / len A 7,5 / len B 2,1; páry oba 771 /
  len A 702 / len B 13. Úplnosť proti štítkom A 67,7 % vs. B 31,5 %, presnosť oboch 100 % (0 chybných párov).
  Príčiny rozdielov príležitostí: skrátený názov tímu, svedok blokuje skupinu, nepriamo zloženie skupiny; žiadny
  nevysvetlený rozdiel.
- **História:** pri min. zisku −3 % a Tipose ~1 600 výskytov za 23 min; textový záznam 3,5 KB, komprimovaný 1,5 KB
  (≈ 6 MB/h). Pri predvolenom min. zisku vznikali len štatistiky behov. Strop 256 MB a 7 dní platí.

Záver: nepretržité porovnanie je na proxmox2 prakticky použiteľné so stropom **0,2 jadra** (predvolené po zapnutí).
Strop 0,5 sa hodí na krátke cielené porovnania. Pri vyššej záťaži stráž tieň pozastaví, ešte pred STOP zberu.
Merané počas dňa, spolu ~70 min a počas výpadku Tiposu; dlhodobý (hodiny/dni) beh overený nie je.

## Offline náhrada

Keď server nemá kapacitu na nepretržité porovnanie:

```
python -m surebet.inspector.compare_replay capture --export http://127.0.0.1:8770 --export http://127.0.0.1:8772 \
    --export http://127.0.0.1:8780 --registry /var/lib/surebet-server/identity/match_registry.sqlite3 --out /tmp/cap1
python -m surebet.inspector.compare_replay run --capture /tmp/cap1 --a current --b c5cc0ed --min-profit -3
```

`capture` číta len lokálne exporty a kópiu registra (strop `--max-mb`). `run` je ohraničený počtom snímok
(`--max-captures`, predvolene 5) a časom (`--max-seconds`, predvolene 1 800 s) a nič nezapisuje do produkcie.
