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
50 %, nastaviteľné v Inspectore). Vynechaný vstup je medzera s dôvodom (`pause`, `budget`, `error`); pri pauze sa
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

## Offline náhrada

Keď server nemá kapacitu na nepretržité porovnanie:

```
python -m surebet.inspector.compare_replay capture --export http://127.0.0.1:8770 --export http://127.0.0.1:8772 \
    --export http://127.0.0.1:8780 --registry /var/lib/surebet-server/identity/match_registry.sqlite3 --out /tmp/cap1
python -m surebet.inspector.compare_replay run --capture /tmp/cap1 --a current --b c5cc0ed --min-profit -3
```

`capture` číta len lokálne exporty a kópiu registra (strop `--max-mb`). `run` je ohraničený počtom snímok
(`--max-captures`, predvolene 5) a časom (`--max-seconds`, predvolene 1 800 s) a nič nezapisuje do produkcie.
