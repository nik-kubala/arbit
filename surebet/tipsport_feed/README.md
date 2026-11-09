# Tipsport.sk – LIVE feed a predzápasové snímky

Rekonštruuje stav live kurzov Tipsport.sk z REST snapshotov a Socket.IO udalostí `LE` (zápasy) a
`LMEG` (kurzy) s verzionovanými JSON Patch zmenami. Dáta prichádzajú dvoma cestami:

- **offline:** zachytené záznamy v `fixtures/` (testy, analýza),
- **živo:** Chrome rozšírenie číta otvorenú kartu Tipsportu v bežnom Chrome a posiela dáta lokálnemu
  receiveru. Receiver ich spracuje rovnakým parserom a sprístupní scanneru len potvrdene aktuálne kurzy.

Predzápasová vetva pasívne zbiera REST ponuku `/kurzy`, dynamický katalóg a detailné trhy
výslovne vybraných zápasov. Je to **SNAPSHOT_ONLY**, nie potvrdený realtime feed:
kurzy zobrazí, ale scanner ich nepoužíva na arbitráž.

Dokumentácia: [architektúra a protokol](../../docs/tipsport-live-feed.md) ·
[zistenia](../../docs/tipsport-observations.md) · [známe problémy](../../docs/tipsport-known-issues.md) ·
[predzápasový katalóg a dôkazy](../../docs/tipsport-prematch-discovery.md) ·
[merací režim a postup T1–T4](../../docs/tipsport-capacity-test.md) ·
[PRE-MATCH experiment športová karta → detailné kurzy](../../docs/tipsport-prematch-sport-experiment.md).

## Čo je overené

| Oblasť | Overenie |
|---|---|
| Parser, verzie, JSON Patch (vrátane `copy`), resync | offline testy + prehratie záznamov |
| Receiver: stav, kontinuita, bezpečnosť HTTP, provider | `tests_live.py` (simulované rozšírenie) + výrez skutočného živého prúdu |
| Rozšírenie end-to-end | `e2e.py` v Chrome for Testing proti napodobenine, bez Tipsportu; LIVE kontinuita, filtre, súbežné karty, výber detailov a generačná izolácia |
| Skutočný Tipsport v bežnom Chrome 156 | snapshoty a aktualizácie aj s rozšírením 0.1.2; F5, zatvorenie karty, strata verzií + resync, reštart receivera, vizuálna zhoda kurzov s 0.1.0 (5. 11. 2026) |
| Predzápasové `/kurzy` s 0.2.0 | používateľov screenshot v bežnom Chrome: 26 zápasov, 52 trhov, 130 výberov; iba zachytená ponuka, nie potvrdená úplnosť ani priebežné aktualizácie |
| Florbal a ešporty zo záznamu 5. 11. 2026 | všetky skutočné cenové bunky overené replayom: florbal 8 zápasov / 16 trhov / 40 výberov; ešporty 54 zápasov (vrátane dvoch bez kurzov) / 52 trhov / 104 výberov |
| Neoverené na Tipsporte | sieťový výpadok WebSocketu, auto-resync, konkrétne SPA odhlásenie namespace a binárna udalosť – pozri known-issues |
| Merací režim kapacity 0.3.0 | offline testy a localhost Chrome E2E: predvolene vypnutý, explicitné UO/LM, samostatné seq, drift, HTTP/WS odmietnutia; reálna kapacita nezmeraná |
| PRE-MATCH športový experiment 0.3.1 | offline regresie + `e2e_prematch_experiment.py`: 40 natívnych cien, zatvorený detail, športové/cudzie/neskoré UO, pokrytý totals a nepokrytý handicap, tichý trh, fronta pri zatvorení, výpadok a 403; reálne pokrytie športovej karty nezistené |
| Automatický PRE-MATCH test 0.3.2 | localhost Chrome: jeden odkaz/Start, fyzické zatvorenie, aj plný 900-sekundový interval, vlastná kontrola a automatický export; chýbajúci zápas v športovej ponuke končí pred baseline, zrušenie vrátane predštartu, tichý trh, HTTP 403 bez retry; nejde o dôkaz reálneho športového odberu |
| PRE-MATCH dôkazy 0.3.3 | offline receiver API rozlišuje `COVERED` / `MISSED` / `NO_SUBSCRIPTION` / `AMBIGUOUS_NO_CHANGES`; metadáta po socketoch/MID, `active`/chýbajúce ceny a prenosný export; nejde o dôkaz reálneho Tipsport pokrytia |
| Automatický LIVE test 0.4.0 | offline a localhost Chrome: plná natívna LM snímka, vlastný `/live`, fyzicky zatvorený detail, MID/UO len z viazaného prehľadu, štyri výsledky a kontrola dostupnosti; reálne pokrytie LIVE ani PRE-MATCH sa tým nedokazuje |
| Príprava LIVE 0.4.1 | localhost Chrome RED→GREEN: úvodný prechod `/live` na športovú URL počas rozčítaného LMEG; nový vlastný prehľad získa obe čerstvé snímky bez preznačenia starej generácie |
| Reálny LIVE beh 8. 11. 2026 | Hoffenheim – Schalke: 210 číselných detail-only rozdielov, bez MID/ODDS a bez prehľadového UO; `NO_SUBSCRIPTION`, nezávisle potvrdené prenosným JSON ([zistenie 45](../../docs/tipsport-observations.md#45-prvý-rozhodujúci-reálny-live-beh-hoffenheim--schalke-bez-miduo-odberu-prehľadu)); nie dôkaz o PRE-MATCH alebo ostatných LIVE kanáloch |
| Ručný LIVE LMJPID 0.4.2 | reálny Tjen – Linette: natívny `LM {patch, version}`, 12 verzií 94–105 vytvorilo celý kontrolný REST stav (`COVERED`); po zatvorení detailu viazaný tenisový prehľad bez cieľového LMJPID/MID (`NO_SUBSCRIPTION`); platí pre tento interval, nie všetky športy a budúcu kontinuitu (zistenie 47) |
| Reálny PRE-MATCH beh 9. 11. 2026 | Reco – Carboni: športová karta má MID ACK aj JOIN_ROOM ODDS, ale 140 cien a dostupnosť zostali rovnaké, bez cieľového UO; `AMBIGUOUS_NO_CHANGES`, detail-only pokrytie ostáva otvorené (zistenie 47) |

## Spustenie na Macu (bežný Google Chrome)

**1. Receiver** (v koreni projektu, nechaj bežať v samostatnom okne Terminálu):

```bash
cd ~/Projekty/surebet-scanner
source venv/bin/activate
python -m surebet.tipsport_feed.receiver
```

Stav: http://127.0.0.1:8765/ · LIVE: http://127.0.0.1:8765/odds ·
predzápasové snímky: http://127.0.0.1:8765/prematch · katalóg: `/catalog`.

Popup má hore automatický test **LIVE/PRE-MATCH** podľa odkazu; **Stav a ručné ovládanie** oddeľuje kontakt rozšírenia, **LIVE** a **PRE-MATCH**. Pri sledovaní iba `/kurzy`
má LIVE hodnotu **nesleduje sa** a predzápasová vetva po načítaní **SNAPSHOT_ONLY**.
Nulové LIVE počítadlá nie sú nulové predzápasové počítadlá. Ak sa LIVE karta sleduje,
jej skutočný výpadok zostane označený **DISCONNECTED** aj s dôvodom.
Hlavný `status` v JSON `/status` a úvodný stav terminálového logu naďalej patria LIVE,
nie celému receiveru; scanner sa nemení.

**2. Rozšírenie** (raz):

1. V Chrome otvor `chrome://extensions` a vpravo hore zapni **Režim pre vývojárov**.
2. **Načítať rozbalené** → vyber priečinok `surebet/tipsport_feed/chrome_extension` v projekte.
3. Pri rozšírení „Surebet – Tipsport LIVE“ si skopíruj **ID** (32 písmen). Odporúčané: receiver spúšťaj
   s `--extension-id TO_ID`, potom prijme dáta len z tohto rozšírenia.
4. Po zmene kódu rozšírenia klikni pri ňom na šípku **obnovenia**.
   Pre aktuálny merací režim používaj verziu **0.4.2**. Pri zmene Python časti reštartuj aj receiver;
   samotná obnova panela nenahradí bežiaci starý Python proces ani service worker.
5. Pri prechode z 0.1.2 na 0.2.0 reštartuj aj receiver. Nové rozšírenie používa protokol 2;
   starý receiver a nové rozšírenie (ani opačne) spolu nefungujú.

**3. Tipsport:** otvor https://www.tipsport.sk/live a obnov stránku cez **Cmd+R** (alebo F5).
Lištu „…začal ladiť tento prehliadač“ nezatváraj. Kartu nechaj otvorenú, ideálne samostatnú
(nie tú, kde vypĺňaš tiket).

**4. Kontrola:** http://127.0.0.1:8765/odds má zelený pruh **CONNECTED** a kurzy sa pri zmene žlto
zvýraznia. Na http://127.0.0.1:8765/status musí byť `usable: true`, `streams.LE.stale: false` aj
`streams.LMEG.stale: false`. Sleduj rast `updates_received` a verzií oboch streamov; `socket.data_age`
je vek posledného rámca zo stránky, nie vek poslednej zmeny ceny.
Pri **STALE** obnov kartu Tipsportu cez Cmd+R alebo v popupe rozšírenia **Obnoviť kartu**.
Pri **DISCONNECTED** skontroluj, či je karta otvorená a lišta ladenia nezrušená.

**5. Scanner** (na tom istom Macu) – do `.env`:

```
TIPSPORT_SK_LIVE=1
TIPSPORT_SK_LIVE_URL=http://127.0.0.1:8765
```

Scanner použije Tipsport SK kurzy len pri stave CONNECTED (`python -m surebet.main`; LIVE musí byť
zapnuté, `LIVE_ENABLED=1`). Server s Linuxom sa na receiver Macu nepripojí (len 127.0.0.1).

Mapujú sa iba hlavné winner trhy (`h2h`, `h2h_regtime`). Ostatné kurzy ostávajú v parseri a na `/odds`,
ale nepoužívajú sa na arbitráž, kým nie sú potvrdené pravidlá ich vyhodnotenia.

## Predzápasová ponuka a vybrané detaily

1. S bežiacim receiverom a obnoveným rozšírením otvor v bežnom Chrome
   **https://www.tipsport.sk/kurzy**. Prehľad, stránky športov a súťaží sa sledujú automaticky.
   Ak už bola stránka načítaná pred pripojením rozšírenia, obnov ju cez **Cmd+R**.
2. Športy a súťaže vyberaj na stránke manuálne. Rozšírenie zachytí odpovede, ktoré si stránka
   skutočne stiahne; neprechádza automaticky všetky URL z katalógu.
3. Vybraný zápas otvor v samostatnej karte. V popupe rozšírenia klikni
   **Sledovať aktívnu kartu (pridať)** a potom **Obnoviť aktívnu kartu (nový snapshot)**.
   Pridanie detailu neodpojí prehľad, LIVE ani ostatné vybrané zápasy.
   Fungujú aj detailové podstránky, napr. `/kurzy/zapas/<názov>/<id>/co-sa-tipuje`.
   Načítané detailové tabuľky sa zachovajú celé vrátane ostatných trhov a podmienok.
4. Na http://127.0.0.1:8765/prematch vyber v poli **Karta** konkrétnu kartu alebo zlúčený prehľad.
   Každá karta má vlastné zápasy, ceny, natívne trhy, podmienky, časy a REST pôvod. Cena z inej
   karty neprepíše jej samostatný pohľad. Prečiarknutý výber je v snímke neaktívny.
   Pozorovaný zápas bez prijatých kurzov sa zobrazí bez vymysleného trhu.
   `/prematch/snapshot?tab_id=<ID>` je JSON vybranej karty; bez parametra je zlúčený prehľad.
   `/catalog` obsahuje typované ID a pôvodné URL.
5. **Prestať sledovať aktívnu** vypne iba danú kartu. Iný zápas vyžaduje nový výber;
   podstránka toho istého zápasu výber zachová. Zmena cesty stále vytvorí novú generáciu
   a nepreberie staré kurzy; ak stránka použije už načítané dáta bez novej REST odpovede,
   stlač **Obnoviť aktívnu kartu**.
   Zatvorená karta alebo chýbajúci vlastný heartbeat odstráni jej kurzy z agregovaného prehľadu.

V prehľade použi filter **Šport**; možnosti aj počty pochádzajú z prijatých zápasov,
nie zo zoznamu športov v kóde alebo z čísla v URL. Skutočné detailové trhy a ponuky športov
sa zobrazujú pred TOP výberom. Vybraný šport zostáva zvolený aj pri novom načítaní snímky;
ak z prijatých dát zmizne, filter sa vráti na všetky športy.

Prehľad má štruktúru **zápas → skupina trhu → variant → jednotlivé kurzy**. Kontext športu,
súťaže a zápasu je len v hlavičke, nie pri každom kurze. Každá skupina ukazuje počty variantov
a kurzov. Variant je pôvodný `eventId`, nie box či celá skupina: kombinovaný trh môže mať šesť
variantov so štyrmi cenami, iný jediný variant s deviatimi cenami.

**Prijatá snímka** počíta údaje aktuálnej karty/zlúčeného pohľadu pred športovým a textovým
filtrom. **Výsledok filtra** počíta iba zvolené zápasy, skupiny, celé varianty a kurzy.
Zbalenie cez názov skupiny alebo **Zbaliť všetky trhy** tieto počty nemení; **Rozbaliť všetky
trhy** ceny znova odkryje. Stav skupín aj technických detailov zostáva pri obnove dát oddelený
pre každý zápas. Nezmenený polling nepresúva obsah ani klávesnicový fokus.

Vyhľadávanie názvu, napr. `Víťaz 2. mapy a počet kôl v 2. mape`, ponechá prijaté varianty
celého trhu. Hľadanie podmienky alebo výberu (napr. `MOUZ a Menej ako 17.5`) vyberie zodpovedajúce
celé varianty so **všetkými ich výsledkami**, nie len nájdený výber. Tímové či yes/no podmienky
ostávajú nad cenami. Vypnuté ceny sa nevymazávajú: majú označenie **vypnuté** a prečiarknutú
hodnotu. Dlaždice sú iba na čítanie, nie tlačidlá na stávkovanie.

Zoskupenie používa natívny názov aj ID skupiny; samotné ID nemusí rozlíšiť všetky trhy.
Radenie je iba prezentačné: nemení ceny, eventId, oppId ani pôvod a nepovažuje popis za
potvrdené pravidlá vyhodnotenia stávky. Počty nepotvrdzujú úplnosť celej ponuky Tipsportu.

Rozbaľ **Pozorované REST odpovede a ich pôvod**: samostatne ukazuje TOP, natívnu ponuku
športu/súťaže a detail, ich počty, stránku, čas a kartu. Počty jednotlivých odpovedí sa môžu
prekrývať, preto sa nesčítavajú do prijatej snímky. **Technické údaje** v skupine uvádzajú
pri každom variante pôvodné ID, REST endpoint, kartu, generáciu, čas a scope.
Adresa karty `/kurzy/florbal-14` sama osebe neznamená, že každý zachytený kurz patrí florbalu.
Ak zatiaľ prišiel iba TOP, prehľad to výslovne označí a nevydáva ho za ponuku vybraného športu.
Pri výpadku načítania skryje aj športové počty; po obnove spojenia obnoví zachovaný výber,
pokiaľ je tento šport v novej snímke stále prítomný.
Výber karty zruší vnorený športový/textový filter, aby ukázal celú prijatú ponuku tejto karty.
Zatvorená alebo chybná vybraná karta sa neprepne potichu na údaje inej karty; jej stav a dôvod
ostanú viditeľné. Dobehnutá odpoveď predchádzajúcej voľby sa zahodí a pomalé načítanie
nezablokuje polling stále tej istej karty.

Karty majú oddelené poradie správ, generácie navigácie a stav. Nie je potrebný ďalší `.env`
prepínač. `TIPSPORT_SK_LIVE` naďalej zapína iba existujúce potvrdené LIVE kurzy v scanneri.
Predzápasové snímky majú vždy `usable: false`; pingy ani nový katalóg ich neoznačia za aktuálne.
Neoverené zostávajú predzápasové WebSocket aktualizácie, fáza zápasu a všeobecná úplnosť
ponuky pri stránkovaní či nenačítaných záložkách. Auto-resync obnovuje iba LIVE karty.


## Meranie kapacity (voliteľné, predvolene vypnuté)

Rozšírenie 0.3.0 pridáva **Merací režim kapacity**. Meria verejné namespaces, žiadosti o miestnosti,
prijaté udalosti a chyby bez zmien parsera alebo scannera. Session identitu anonymizuje.
Obsahy **iba UO/LM** a natívnu LM REST odpoveď zbiera len pre výslovne zvolené testovacie ID
(najviac päť): na LIVE detaile klikni **Sledovať testovací zápas (meranie)** a raz obnov kartu.

Priprav nový záznam receivera, potom v druhom termináli spusti monitor:

```bash
python -m surebet.tipsport_feed.receiver --record /tmp/tipsport-T1-capture.jsonl
```

```bash
python -m surebet.tipsport_feed.monitor --phase T1 --out /tmp/tipsport-T1-series.jsonl
```

Grafy: **http://127.0.0.1:8767/**. JSON merania: `/status` → `capacity`.
Auto-resync nechaj vypnutý. Pri 403/429, odmietnutom WS alebo degradácii pozastav test,
ulož okolnosti a nezvyšuj záťaž. T1–T4 zostávajú ručné; výnimkou nie je rotátor, ale jeden nižšie uvedený test.

Po ukončení vytvor report:

```bash
python -m surebet.tipsport_feed.capacity_report --record /tmp/tipsport-T1-capture.jsonl \
  --series /tmp/tipsport-T1-series.jsonl --phase T1 --out /tmp/tipsport-T1-report.md \
  --json /tmp/tipsport-T1-report.json
```

Nerecykluj existujúce súbory pre nový beh. [Presný postup T1–T4](../../docs/tipsport-capacity-test.md)
oddeľuje žiadané odbery, skutočné aktualizácie a kontrolované intervaly úplnosti.
LM snímka ani JOIN_ROOM nepotvrdzujú aktuálnosť všetkých detailových trhov.
Monitor počíta LIVE zápasy vybraného zdroja; pri samotnom `/kurzy` sú jeho LIVE počty nulové.
RAM/CPU sú agregáty Chrome a receivera, nie profil samotného rozšírenia.
Meracie výsledky nemenia `usable` ani nepovoľujú nové trhy v scanneri.

## PRE-MATCH detail iba cez športovú kartu (0.3.3)

S bežiacim receiverom vlož do popupu jeden odkaz `/kurzy/zapas/.../<id>` a klikni
**Spustiť 15-minútový test**. Zatvor iba už otvorené karty toho istého zápasu; ostatných sa automat nedotkne.
Meranie zapne sám, z natívneho katalógu vyberie športovú stránku, zachytí celý detail,
fyzicky ho zatvorí a odmeria 15 minút iba cez športovú kartu. Pred novou vlastnou kontrolou
ukončí interval. Načítanie pred intervalom a finálna kontrola sú navyše.

Netreba monitor, `--record` ani reportovací príkaz. Na konci sa otvorí lokálny report a receiver
uloží `report.md`, `report.json`, `capture.jsonl` a statický HTML report do nového dočasného priečinka.
**Stiahni skutočný `report.json` ako prílohu**, nie iba localhost URL. Obsahuje aj pôvodné sanitizované
dôkazy pre nezávislé prehratie bez receivera. Cesty sú v popupe aj reporte.
Chrome a receiver nechaj počas testu bežať, počítač neuspi; popup môžeš zavrieť.
**Zastaviť test** preruší aj prípravu. Pri odmietnutí, strate merania alebo reštarte sa nepokračuje.

`subscription` oddeľuje prijatý MID connect, odoslaný `JOIN_ROOM ODDS` na tom istom sockete
a skutočné športové UO. `capacity.prematch_experiments` vylučuje detailové/cudzie/neskoré aktualizácie
a porovnáva všetky identifikované bunky: ceny, natívne `active`, prítomnosť aj chýbajúcu cenu.
Detail-only identita sa nestratí ani pri zoznamovej bunke bez kurzu. `UNKNOWN` má konkrétne
`missing_evidence` a `diagnostics`; chýbajúce údaje nie sú dôkazom chýbajúceho odberu.
`COVERED` vyžaduje aspoň jednu skutočnú číselnú detail-only zmenu; samotný pohyb hlavného kurzu
ani zhodné snímky nestačia. Bez kontroly sú porovnania `null`.
`continuity.proven` je vždy `false`; `usable` ani scanner sa nemenia. Nesúlad cez medzeru
kontrolného zberu sám neurčuje okamih straty odberu.

[Postup, interpretácia a voliteľný ručný variant](../../docs/tipsport-prematch-sport-experiment.md).
Ide iba o výslovne spustený test jedného odkazu v bežnom Chrome. Žiadne uchovávanie socketov,
ďalšie zápasy, rotátor, priame Tipsport REST ani umelé subscriptions. Vývojárske overovanie je len localhost.

## Ručný LIVE LMJPID test (0.4.2)

Na skúmanie aktualizácií **pri otvorenom detaile** nepouži horný 15-minútový automat:
ten naďalej meria MID/UO a úvodný detail zatvára. Ručný LMJPID test používa rovnaké
ovládanie a uloží dva nezávislé intervaly: otvorený detail a iba viazaný prehľad.
[Presný postup v Chrome a význam výsledkov](../../docs/tipsport-capacity-test.md#ručný-live-lmjpid-test-otvorený-detail-a-potom-iba-prehľad-042).
Vyžaduje obnovené rozšírenie **aj reštart receivera**; starý proces sa nenaučí nový dekóder.
Neznámy natívny LM rámec zostane v prenosnom JSON a označí sa `UNKNOWN`, nikdy ako potvrdené pokrytie.

## Automatický LIVE MID/UO test iba cez hlavný prehľad

1. Reštartuj receiver podľa návodu vyššie a v `chrome://extensions` obnov rozšírenie na **0.4.2**.
   Nové LMJPID meranie má aj Python časť; nestačí iba obnova rozšírenia.
2. V bežnom Chrome skopíruj odkaz `/live/zapas/.../<id>` na zápas, ktorý už beží a má pred sebou
   aspoň približne 15 minút. Pred štartom zatvor ostatné detaily toho istého zápasu.
3. V popupe vlož odkaz a klikni **Spustiť 15-minútový test**. Označenie režimu je **LIVE**.
4. Ďalej nič neovládaj; Chrome/receiver nechaj bežať a počítač neuspi. Po príprave sa odpočet
   spustí až fyzickým zatvorením úvodného detailu. Jedna kontrola a načítanie sú navyše k 15 minútam.
5. V záverečnom lokálnom reporte stiahni **report.json** a pošli tento súbor, nie localhost URL.
   JSON obsahuje aj pôvodné dôkazy a funguje s rovnakým offline reportovacím príkazom ako PRE-MATCH.

Na Macu môžeš pre bezobslužné meranie spustiť receiver s dočasným blokovaním uspania:

```bash
cd ~/Projekty/surebet-scanner
caffeinate -is ./venv/bin/python -m surebet.tipsport_feed.receiver
```

Zastavením receivera cez Ctrl+C sa blokovanie uvoľní; nemení trvalé nastavenia napájania.
Zákaz systémového spánku `-s` platí na napájaní zo siete, `-i` bráni nečinnému uspatiu.
Veko nezatváraj a počítač výslovne neuspávaj — strata kontaktu musí test ukončiť, nie zakryť.

Automat si vytvorí vlastný hlavný prehľad `/live`. Musí v ňom doložiť prítomnosť zápasu,
`not_started:false` a neskončený stav; nepoužije globálny náhradný zdroj receivera.
Ak sa úvodné `/live` ešte pred meraním natívne prepne na športovú cestu (napr. `/live/futbal-16`),
0.4.1 prípravný prehľad zatvorí a raz vytvorí nový na tejto skutočne pozorovanej URL. Má čistú
kartu/generáciu a musí sám dodať celé LE aj LMEG; staré rozčítané odpovede sa nepreznačujú.
Ďalšia zmena, odmietnutie či strata dát nie sú dôvodom na ďalšie otváranie alebo retry.
Pri čakaní popup uvedie konkrétny dôvod receivera (napr. `LMEG: čaká na snapshot`).
Z vlastných detailov zachytí celé natívne LM REST odpovede; do predikcie po zatvorení vstupujú iba
oprávnené MID/UO presne viazaného prehľadu. LE/LMEG určujú rozsah zoznamu, skóre ani LM websocketové
správy nenahrádzajú dôkaz detailných UO. Ich počet je iba diagnostika.
`capacity.live_experiments` je oddelené od `prematch_experiments`; spoločné polia `sport_*`
a `covered_by_sport` pri LIVE znamenajú viazaný hlavný prehľad.

Zmena detail-only ceny musí byť skutočná: nezmenené snímky zostanú `AMBIGUOUS_NO_CHANGES`.
`COVERED` znamená zhodu celého porovnaného stavu a aspoň jednu číselnú detail-only zmenu,
nie úplnú kontinuitu a nie dôkaz PRE-MATCH hypotézy. Pri skončení zápasu, chýbajúcej plnej LM,
strate merania alebo 403/429 sa test ukončí bez retry či náhradného zápasu.
Auto-resync sa potlačí iba vo vlastných kartách testu; ostatný LIVE feed a jeho stale pravidlá sa nemenia.
[Presné hranice a interpretácia](../../docs/tipsport-capacity-test.md).




## Príkazy pre vývoj

```bash
python -m surebet.tests                          # všetky offline testy vrátane kapacity, monitora a reportu
python -m surebet.tipsport_feed                  # offline prehratie fixtures/updates_tezt.jsonl
python -m surebet.tipsport_feed.receiver --record /tmp/tipsport-capture.jsonl   # živý záznam na analýzu
python -m surebet.tipsport_feed.e2e              # E2E rozšírenia proti napodobenine (Chrome for Testing)
python -m surebet.tipsport_feed.e2e_prematch_experiment  # športová karta, zatvorený detail, kontrolná snímka; iba localhost
python -m surebet.tipsport_feed.e2e_auto_prematch # jeden odkaz/Start, odpočet, kontrola, export; iba localhost
python -m surebet.tipsport_feed.e2e_auto_live     # jednoklikový LIVE variant, zdrojové hranice a chyby; iba localhost
python -m surebet.tipsport_feed.capacity_report --experiment-json "$HOME/Downloads/report.json" --out /tmp/tipsport-PM-offline-report.md
python -m surebet.tipsport_feed.devmock          # samotná napodobenina na http://127.0.0.1:8790/live
```

E2E potrebuje Chrome for Testing (bežný Chrome nevie `--load-extension`). Ak chýba:
`npx @puppeteer/browsers install chrome@stable` alebo `--chrome CESTA`. Proti skutočnému Tipsportu sa
nespúšťa žiadny automatizovaný prehliadač.

## Moduly

| Modul | Úloha |
|---|---|
| `jsonpatch.py` | JSON Pointer a JSON Patch: `add`, `remove`, `replace`, `move`, `copy` |
| `stream.py` | verzia, medzery, stale stav, odkladanie správ pred snapshotom, ignorovanie starších snapshotov |
| `feed.py` | spojenie LE a LMEG cez ID, normalizácia, zmeny kurzov, katalóg názvov trhov, `ingest()` |
| `models.py` | normalizované dataclasses, `FeedMessage`, `SnapshotMessage`, `TransportEvent` |
| `source.py` | rozhranie `TipsportFeedSource`, `follow()`, `replay()`, `parse_socketio_frame()`, offline záznam |
| `receiver.py` | živý zdroj z rozšírenia (`ExtensionFeedSource`), stav, HTTP server, CLI |
| `hub.py` | izolácia kariet/generácií, protokol 2, výber potvrdeného LIVE zdroja a agregácia predzápasových snímok |
| `prematch.py` | dynamický REST katalóg a snímky TOP, ponuky športu/súťaže a detailných trhov |
| `capacity.py` | rozklad meracích UO/LM, pokrytie buniek a drift; nezávislé od LIVE parsera |
| `match_experiment.py` | celé natívne PRE-MATCH/LM snímky, UO predikcia viazaného prehľadu a zdrojovo/časovo oddelený drift |
| `experiment_export.py` | atomické Markdown/JSON/JSONL artefakty mimo projektu a bezpečný lokálny prehliadač reportu |
| `monitor.py` | vzorky `/status` + `ps`, JSONL časové rady a localhost grafy |
| `capacity_report.py` | offline Markdown/JSON report, nezávislé kontrolné porovnanie snímok |
| `chrome_extension/` | MV3 rozšírenie (iba čítanie, `chrome.debugger` + CDP Network) |
| `devmock.py`, `e2e.py`, `e2e_prematch_experiment.py`, `e2e_auto_prematch.py`, `e2e_auto_live.py` | napodobenina Tipsportu a localhost E2E rozšírenia |
| `../providers/tipsport_sk_live.py` | LIVE provider scannera (`TIPSPORT_SK_LIVE=1`) |

## Rozhranie zdroja

`TipsportFeedSource` (`source.py`) oddeľuje transport od stavu: `snapshots()` vráti REST stavy,
`messages()` udalosti v poradí prijatia. Živý zdroj v prúde posiela aj `SnapshotMessage` (stránka
stiahla nový snapshot) a `TransportEvent` (stav spojenia). `follow(source, feed)` ich spracuje.
Oprávnený zdroj (oficiálne alebo partnerské API) sa dá napojiť tým istým rozhraním bez zmeny parsera.
