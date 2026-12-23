# TIPOS – Herný plán kurzových stávok: dôkazy k vyhodnocovaniu (R38 astra-settlement)

Dátum zberu: **23. 12. 2026** (len verejné oficiálne zdroje; žiadne prihlásenie, žiadne live kurzy, žiadne stávkové požiadavky).

## 1. Zdroj, verzia, integrita

| Údaj | Hodnota |
|---|---|
| Oficiálna stránka (plné HTML znenie HP + dodatok) | https://www.tipos.sk/stranky/spolocnost-tipos/pravne-informacie/herne-plany/kurzove-stavky |
| Základný HP | rozhodnutie ÚRHH **000350/2026**, schválené **08. 05. 2026**, účinné **11. 05. 2026** |
| Dodatok č. 1 | rozhodnutie **000632/2026**, schválený **03. 09. 2026**, účinný **08. 09. 2026** |
| PDF základného HP | https://www.tipos.sk/Media/Stranky/HernePlany/HernyPlanKS2026v2.pdf — SHA-256 `7fb69ddef8dbc290b6d14cdec563b25e25eb70f53ab6f8b084126197625f41ee` (2 169 271 B, 22 strán) |
| PDF dodatku č. 1 | https://www.tipos.sk/Media/Stranky/HernePlany/HernyPlanKS2026_dodatok01.pdf — SHA-256 `3174c9a56625ff8f2c10887f9d3659c7e1712a63ef7f3bd03757c936bdde18c9` (809 794 B, 2 strany) |
| Mirror uvádzaný v repo | https://hp.etipos.sk/kurzove-stavky – overené curl 23. 12. 2026: **HTTP 200 bez presmerovania** (odpoveď bez hlavičky `Location`); vlastná kópia stránky s rovnakými markermi rozhodnutí (000350/2026, 000632/2026) a vlastnými PDF linkmi pod `https://hp.etipos.sk/Media/Stranky/HernePlany/` (`HernyPlanKS2026v2.pdf`, `HernyPlanKS2026_dodatok01.pdf`); oba PDF **bajtovo zhodné** s kópiami na www.tipos.sk (rovnaké SHA-256 uvedené vyššie) |

- Oba PDF sú **skeny bez textovej vrstvy** (`pdftotext -layout` dá prázdny výstup; strany rotované 270°). Citáty v tomto dokumente sú preto z **HTML znenia na oficiálnej URL**; strojové overenie zhody HTML ↔ PDF nebolo možné.
- Inventár dodatkov podľa oficiálnej stránky: sekcia „Na stiahnutie“ na URL vyššie (index https://www.tipos.sk/stranky/spolocnost-tipos/pravne-informacie/herne-plany na ňu smeruje) k 23. 12. 2026 uvádza len `HernyPlanKS2026v2.pdf` a `HernyPlanKS2026_dodatok01.pdf`. Webový vyhľadávač našiel aj `HernyPlanKS2024_dodatok01/02.pdf` (starší HP 2024) – ide len o discovery stopu, **nie dôkaz** neexistencie neskoršieho dodatku k HP 2026; absencia dodatku č. 2 nebola nezávisle preukázaná.
- Repo krížové odkazy: `surebet/settlement_rules.py:44-49` (RULEBOOKS Tipos), `surebet/settlement_tiers.py` (`_C_TIPOS_*`, `_BOOKS['Tipos']=('Tipos','D+2')`), `surebet/bookmakers/tipos/mapping.py:44-133` (`E_*` citácie).

## 2. Dodatok č. 1 (000632/2026) – čo mení a čo NIE

Mení **výlučne**:
1. **čl. 14 bod 16 písm. o** (stávky na štatistiku hráča): hráč sa nezúčastní / pri futbale nenastúpi v základnej 11-ke → neplatnosť, **„ak z kurzovej ponuky výslovne nevyplýva inak podľa bodu 20 písm. c“**.
2. **čl. 14 bod 20** – dopĺňa písm. **c**: ak ponuka výslovne uvedie, započítavajú sa aj góly/asistencie/štatistiky **náhradného hráča**; výslovne sa to nevzťahuje na dlhodobé stávky (strelec súťaže a pod.).

**Nemení** čl. 11/8/d (ázijský handicap) ani čl. 14/9–10 (odklad/prerušenie) – „Ostatné ustanovenia Herného plánu ostávajú nezmenené.“ (dodatok, bod II.1).

## 3. Riadny čas (RT) vs. predĺženie / nájazdy / penalty – predpis a override

**Explicitné:**
- **čl. 11/6 (3-way 1/X/2):** „Ak z aktuálnej kurzovej ponuky nevyplýva inak, vo všetkých prípadoch, kedy je možné uzatvoriť stávku na tri možné výsledky (1, X, 2) sa stávka vzťahuje vždy na výsledok športového podujatia **v riadnom hracom čase** (stanoveného podľa pravidiel jednotlivých športov alebo súťaží, t. j. napr. vo futbale vrátane nadstaveného času určeného rozhodcom), bez ohľadu na prípadné ďalšie pokračovanie… (predĺženie zápasu, pokutové kopy a pod.). Pre vylúčenie akýchkoľvek pochybností sa stávková udalosť **nevyhodnocuje „až do rozhodnutia“, ak z aktuálnej kurzovej ponuky výslovne nevyplýva inak**.“ Príklady 3-way: „futbal, hokej, hádzaná, vodné pólo“.
- **čl. 14/2a (oficiálny výsledok):** pri pevne určenej hracej dobe „sa za oficiálny výsledok považuje ten, ktorý bol dosiahnutý na ihrisku v základnej hracej dobe… **teda nie je výsledok konečný dosiahnutý po predĺžení, samostatných nájazdoch alebo penaltovom rozstrele**. Vopred stanovenou hracou dobou (bez predĺženia) sa v prípade **futbalu rozumie 2 x 45 min. alebo 2 x 40 min. a v prípade hokeja 3 x 20 min.**“ (minúty iných športov HP neenumeruje). Výhrada: „Ak z bodu 3 tohto článku nevyplýva inak“.
- **čl. 14/2b:** pri udalostiach **bez pevne určeného RT** (tenis, volejbal) je oficiálny výsledok „po dosiahnutí predpísaného zisku bodov, setov a pod.“ → celý zápas do rozhodnutia.
- **čl. 14/7 (totals/handicapy na body/góly):** „Ak nie je v kurzovej ponuke výslovne uvedené inak, všetky stávky na počet gólov, bodov alebo iných bodovaných jednotiek sa vyhodnocujú výlučne na základe výsledku dosiahnutého **v riadnom hracom čase**…, bez započítania predĺženia, samostatných nájazdov, penaltového rozstrelu alebo iných nadstavbových častí.“
- **čl. 14/7g:** do výsledku sa nezapočítavajú „okrem posledného gólu, góly strelené v hokeji počas samostatných nájazdov alebo vo futbale v rámci penaltového rozstrelu“ → z nájazdov/penál sa počíta **len rozhodujúci (posledný) gól**.
- **čl. 11/8/v (štatistiky hráča):** „do stávky sa zaraďujú štatistiky dosiahnuté **aj v predĺžení**; **nezaraďujú sa** penaltové rozstrely alebo samostatné nájazdy“.
- **Override mechanizmus:** výslovná ponuka v kurzovom lístku (napr. názov typu „vrátane predĺženia (a nájazdov)“) mení predpis cez výhrady v **11/6** (posledná veta), **14/2a** („ak z bodu 3…“) a **14/7** („ak nie je v kurzovej ponuke výslovne uvedené inak“); operátor môže navyše podľa **14/20** vyhodnotiť stávku ako výhernú už počas priebehu, ak to ponuka výslovne uvedie.

**Medzera:** **čl. 11/5 (2-way h2h, „napr.: tenis, volejbal a pod.“) žiadnu RT klauzulu neobsahuje** (na rozdiel od 11/6); pre 2-way športy bez pevného času sa uplatní 14/2b. Repo citácia `E_OT` (mapping.py:53-54) a `_C_TIPOS_OT` odkazujú na **„čl. 11/14“** ako základ OT override – v HTML znení je čl. 11 bod 14 o tom, že výsledok nesmie byť vopred známy; OT override v HTML stojí na 11/6 + 14/2a + 14/7. **Nesúlad číslovania** (viď §12).

## 4. Čl. 11/8/d – ázijský handicap: rozpor a medzery (verbatim)

Definícia: hranica **H = priemer hodnôt uvedených v kurzovom lístku** („2 hodnoty: + 0,5 a + 1,0, takže H=+0,75… alebo ako jedno číslo bude uvedené +0,5, t.j. H=+0,5“); rozdiel gólov domácich sa značí +/−.

**Stávky na domácich:** 1) d+H **>= +0,5** → výherná; 2) d+H **= +0,5** → „výherná, ale pôvodný kurz… sa mení na **(1 + pôvodný kurz)/2**“; 3) d+H **= 0** → „výherná s kurzom **1,00**“; 4) d+H **= −0,25** → „výherná s kurzom **0,5**“; 5) d+H **<= −0,5** → nevýherná.

**Stávky na hostí:** 1) d+H **>= +0,5** → nevýherná; 2) d+H **= +0,25** → „výherná s kurzom 0,5“; 3) d+H **= 0** → „výherná s kurzom 1,00“; 4) d+H **= −0,25** → výherná, kurz → (1 + pôvodný kurz)/2; 5) d+H **<= −0,5** → výherná.

**Zistené rozpory/medzery (doslovné čítanie):**
1. **Rozpor pri +0,5 (domáci):** bod 1 (>= +0,5 → plná výhra) a bod 2 (= +0,5 → polovičný kurz) sa uplatnia na ten istý stav s rôznym výsledkom. Toto je repo predpoklad `tipos_ah_half` (settlement_rules.py: „čl. 11/8/d bod 1 a bod 2 si odporujú pri rozdiele +0,5“).
2. **Chýbajúce +0,25 pre domácich:** medzi bod 1 (>= +0,5) a bod 3 (= 0) nie je stav +0,25 upravený vôbec; pre hostí +0,25 upravené je (bod 2) – **asymetria**.
3. **Žiadny split-stake mechanizmus:** tabuľka vyhodnocuje d+H ako jediné číslo; pri H=priemer dvoch čiar (štvrťové čiary .25/.75) HP nepopisuje rozdelenie vkladu – doslovne napr. d+H=+0,75 spadá pod bod 1 (plná výhra), čo nezodpovedá bežnému AH. Repo preto vylučuje celé/štvrťové čiary a TIPOS handicapy (settlement_tiers.py „ZÁMERNÉ VYLÚČENIA“).
4. **Push je explicitný len pri d+H = 0** → kurz 1,00 (obojstranne bod 3).
5. **Ne-gólové športy (body, gemy):** „spôsob vyhodnotenia uvedený vyššie sa uplatňuje **primerane** (… **môžu byť porovnávané hodnoty pre vyhodnotenie stávky určené odlišne** než je uvedené vyššie; **bližšie informácie sú dostupné v internetovej herni**)“ → pre pts_ah/gemové AH podrobnosti **nie sú v HP**, len v herni (repo `tipos_ah_units'); offline neoveriteľné.

## 5. Hodiny odkladu / prerušenia – onset vs. completion (čl. 14/8–11 vs. 14/16a,b)

- **14/8 (skorší začiatok):** stávka platí, ak bola uzatvorená pred skutočným začiatkom.
- **14/9 (odklad – ONSET hodina):** „ak sa športová stávková udalosť neuskutoční v čase pôvodne zverejnenom…, uzatvorená stávka zostáva v platnosti… ak sa dotknutá športová stávková udalosť **uskutoční do dvoch bezprostredne nasledujúcich kalendárnych dní od pôvodne zverejneného termínu** v internetovej herni.“ → sleduje sa **uskutočnenie (začiatok)** a počíta sa od **pôvodného** termínu.
- **14/10 (prerušenie s dohrávkou – COMPLETION hodina):** „ak sa stávková udalosť preruší a dohráva sa od času prerušenia (napr. futbal, hokej), alebo od momentu prerušenia (napr. tenis), je uzatvorená stávka platná, ak sa stávková udalosť **dokončí**… **do dvoch bezprostredne nasledujúcich kalendárnych dní od posledného zverejneného termínu** v internetovej herni.“ → sleduje sa **dokončenie** a počíta sa od **posledného** (nie pôvodného) termínu.
- **14/11 (prerušenie bez dohrávky, už rozhodnutá hodnota):** ak „hodnota určujúca výsledok… je už známa… a **nemôže dôjsť ďalším vývojom k jeho zmene** (napr. (i) výsledok prvého polčasu…, (ii) prvý gól/prvá žltá karta už padli, (iii) stávka na počet gólov (2,5) a už padli 3 góly)“, stávka „sa považuje za **platne uzatvorenú a vyhodnotiteľnú**“.
- **14/16a (neplatnosť pri odklade):** ak sa neuskutoční do (i) **2 dní od pôvodne zverejneného termínu**, (ii) **3 dní** (atletika, motorizmus, zimné športy), (iii) **pôvodného hracieho kola** (americký futbal), (iv) **pôvodného času** (baseball).
- **14/16b (neplatnosť pri prerušení):** ak sa nedohrá do (i) **2 dní od pôvodne zverejneného termínu**, (ii) 3 dní (atletika/motorizmus/zimné športy), (iii) pôvodného kola (americký futbal).

**Interný rozpor hodín:** 14/10 (platnosť) počíta od **posledného** zverejneného termínu, kým 14/16b(i) (neplatnosť) od **pôvodne** zverejneného termínu. Ak bol termín prepublikovaný, obe ustanovenia môžu dať **rozporný výsledok** pre ten istý stav. Repo (`_BOOKS`, RULEBOOKS) eviduje len súhrnné „D+2“ bez tohto rozlíšenia. Výnimky 3 dní / pôvodné kolo / baseball sa týkajú len vybraných športov – pre futbal/hokej/hádzanú/basketbal/volejbal/tenis platí **D+2**.

## 6. Opustený zápas (napr. futbal v 65. min) – rozhodnuté vs. nerozhodnuté trhy

- **Dohrá sa od 65. min a dokončí do D+2 od posledného termínu** → platná (14/10); vyhodnotí sa výsledok riadne dohraného zápasu (14/2a RT).
- **Nedohrá sa:** **rozhodnuté** trhy (hodnota už nemenná – 14/11: HT výsledok, prvý gól, over 2,5 pri 3 góloch) zostávajú **platné**; **nerozhodnuté** (FT 1X2, FT total/handicap, pri ktorých hodnota ešte nie je nemenná) → po uplynutí okna **neplatnosť (14/16b)** → vrátenie podľa 14/18.
- **14/3:** oficiálnym výsledkom môže byť aj „predčasné ukončenie zápasu zo strany rozhodcu, t.j. **bez toho, aby bolo potrebné „dohrať“** dotknutý zápas“ (podľa pravidiel športu/súťaže). **Precedencia 14/3 voči 14/16b HP výslovne neupravuje** – či sa opustený zápas považuje za „oficiálne ukončený“ (14/3) alebo „prerušený“ (14/16b), je výkladová medzera.
- **14/16l:** „ukončenie stávkovej udalosti pred jej bežným uplynutím podľa pravidiel… a **nie je možné niektoré stávky vyhodnotiť** (napr. pri baseballe handicapovú stávku)“ → neplatnosť práve tých stávok (handicap môže byť nerozhodnutý aj pri známom skóre).

## 7. Replay (opakovaný/nový zápas) – medzera

HP **neobsahuje výslovnú klauzulu o opakovanom zápase**. Čl. 14/13 upravuje len „opakovanie **štartu**“ (atletika). Nový zápas po opustení HP nerozlišuje od „dohrávky od času prerušenia“ (14/10); mimo okna D+2 padá pod 14/16a neplatnosť. **Chýbajúci explicitný predpis** – neodvodzovať od iných stávkoviek.

## 8. Dejisko (venue)

- **14/12:** zmena na „neutrálnu pôdu alebo iné než pôvodne dojednané… miesto **na základe dohody súperov**“, zmena povrchu, presun outdoor→indoor v tenise „**nemá vplyv na platnosť** uzatvorených stávok“, a to „bez ohľadu na pôvodné označenie miesta konania…“.
- **14/16g:** „zmena miesta konania **spôsobí stratu možnosti výhody „domáceho“ prostredia** okrem prípadu zmeny miesta v zmysle bodu 12“ → stávka neplatná (príklad HP: oba zápasy Man Utd–Real Madrid na pôde Man Utd).
- **14/16n:** pri stávkach na štatistiku hráča (11/8/v) zmena miesta/povrchu/prostredia → neplatnosť.
- **14/16m:** iná podstatná zmena meniaca povahu/podmienky udalosti → neplatnosť.
- Hranica 14/12 vs. 14/16g je daná **len výhradou** „okrem… bodu 12“; HP ďalšie kritérium neuvádza. **14/4:** rozhodný je výsledok podľa pravidiel v mieste konania; neskoršia kontumácia/diskvalifikácia/doping po oficiálnom výsledku **nemá vplyv** na vyhodnotenie.

## 9. Void / kurz 1,00 – mechanika

- **11/9a:** neuskutočnená udalosť v jednoduchej stávke → „sa dotknutá stávková udalosť vyhodnocuje v kurze **1,00**“ (ostatné tipy platia).
- **14/17:** operátorom určená neplatnosť (chyba kurzu/handicapu, nesprávny časový údaj live – basketbal ≥ 2 min, americký futbal ≥ 89 s, futbal ≥ 5 min, technická chyba) → „vyhodnotená kurzom **1,00**“.
- **14/18 (nemožnosť vyhodnotenia):** a) sólo tip → „vypláca… **výhru vo výške jeho vkladu**“ (vrátenie vkladu); b) viactipová stávka → dotknutá udalosť kurzom **1,00**; d) systémová → kombinácie so všetkými udalosťami neplatnými → vklad za ne sa vracia.
- **14/16q (BetBuilder):** aspoň jeden prehrávajúci tip → celá prehrávajúca; tip za 1,00 + ostatné výherné → celá **1,00** (príklad HP: zápas prerušený v 80. min).

## 10. Tenis – skreč (retirement) a tiebreak

- **14/16c:** neplatnosť, ak „ktorýkoľvek súper dotknutú ‚hru‘, ktorá je predmetom športovej stávkovej udalosti **vzdá (napr. skrečuje) alebo je diskvalifikovaný**“ → dôsledok podľa 14/18 (vrátenie/1,00). HP **neobsahuje klauzulu „odstupujúci prehráva“** (na rozdiel od Fortuny).
- **Medzera:** interakcia **14/11** (už nemenná hodnota – napr. dohraný 1. set) vs. **14/16c** (skreč → neplatnosť) HP **výslovne nerieši**; či setové trhy dohraté pred skrečom zostávajú platné, nie je doložené.
- **Tiebreak:** „tajbrejk a supertajbrejk v tenise sa pri numerických stávkach (napr. handicap alebo počet gemov) **považuje za jednu hru**“ – výslovne v **11/8/a**, **11/8/c** aj **11/8/d**.
- 2-way h2h tenis: 11/5 + oficiálny výsledok po predpísanom zisku setov (14/2b).

## 11. Matica podľa športu (explicitné vs. chýbajúce)

| Šport / trh | HP predpis (článok) | Stav |
|---|---|---|
| Futbal h2h | 3-way 1/X/2 v RT vrátane nadstavenia (11/6); oficiálny výsledok 2×45/2×40 (14/2a); nie „až do rozhodnutia“ bez výslovnej ponuky | explicitné |
| Futbal double_chance | 1X/X2/12 (11/6 d–f), „vo všetkých smeroch rovnocenné“ s 1/X/2 → RT | explicitné |
| Futbal btts | „strelenie gólu oboma súpermi“ (11/8/h); RT (14/7) | explicitné |
| Futbal totals | RT bez predĺženia/penál (14/7); presný počet/rozpätie (11/8/h) | explicitné |
| Futbal team_totals | názov tímu v ponuke (repo pozorovanie, nie HP); vlastné góly (14/7a) – dosah nejednoznačný (§12.5) | čiastočné / medzera |
| Futbal handicap | EH celé čiary (11/8/c); AH (11/8/d) – rozpor +0,5, chýba +0,25 dom., bez split-stake (§4) | explicitné, ale rozporné |
| Futbal dnb | „stávka bez remízy“ HP **nedefinuje** (repo E_DNB, mapping.py:56-60) | **chýba** |
| Hokej h2h | 3-way (11/6); RT 3×20 (14/2a); predĺženie/nájazdy vylúčené (14/2a) | explicitné |
| Hokej totals/handicap | RT (14/7); góly z nájazdov okrem posledného (14/7g) | explicitné |
| Hokej OT/SO trhy | len ako výslovná ponuka „vrátane predĺženia (a nájazdov)“ (repo typy 31/100–102, 5/13); override cez 11/6+14/2a+14/7 | explicitné v ponuke; repo citácia „čl. 11/14“ nesedí s HTML (§12.1) |
| Hokej player stats | OT áno, nájazdy nie (11/8/v) | explicitné |
| Hádzaná h2h | 3-way (11/6 príklad); RT „podľa pravidiel športu“ – minúty HP neenumeruje (len futbal/hokej v 14/2a) | princíp explicitný, enumerácia chýba |
| Basketbal h2h | 2-way (11/5 vzor; HP príklady menuje tenis/volejbal); OT víťaz len ako výslovná ponuka (repo 5/13) | explicitné cez ponuku |
| Basketbal pts_totals/pts_ah | RT default (14/7) „ak ponuka výslovne neuvádza inak“; AH na body „primerane“ + odlišne určené hodnoty, podrobnosti len v herni (11/8/d) | explicitné, ale neoveriteľné offline (tipos_ah_units) |
| Basketbal 2. polčas / 4. štvrtina | započítanie predĺženia HP **nedoložené** (repo _BB_Q4_NOTE, mapping.py:108) | **chýba** |
| Basketbal push | d+H=0 → kurz 1,00 (11/8/d bod 3) | explicitné |
| Volejbal h2h | 2-way (11/5 príklad); výsledok po predpísanom zisku setov (14/2b) → celý zápas | explicitné |
| Volejbal sety/totals | set = „výsledok časti“ (11/8/e); vzťah 14/7 („riadny hrací čas“) vs. 14/2b pre šport bez pevného času HP výslovne nerieši; „zlatý set“ HP neupravuje | medzera/výklad |
| Tenis h2h | 2-way (11/5); 14/2b | explicitné |
| Tenis skreč | neplatnosť (14/16c) → vrátenie (14/18); interakcia s 14/11 pri dohraných setoch neriešená | explicitné + medzera |
| Tenis gemy/sety numerické | tiebreak+supertajbrejk = 1 gem (11/8/a,c,d); AH „primerane“ (11/8/d) | explicitné |

## 12. Kľúčové rozdiely a medzery voči repo citáciám

1. **„čl. 11/14“ pre OT override** (mapping.py:53-54 `E_OT`; settlement_tiers.py `_C_TIPOS_OT`) **nezodpovedá HTML zneniu** – čl. 11 bod 14 je o neznámom výsledku vopred. V HTML stojí override na 11/6 (posledná veta) + 14/2a + 14/7. Overiť voči PDF v2 (sken) alebo herni; do vtedy citáciu nepovažovať za overenú.
2. **Hodiny 14/10 vs. 14/16b(i):** „posledný“ vs. „pôvodne zverejnený“ termín – pri prepublikovaní rozpor; repo eviduje len „D+2“.
3. **11/8/d:** rozpor bod 1 vs. bod 2 pri +0,5 (domáci); +0,25 pre domácich neupravené; žiadny split-stake pri H=priemer dvoch čiar; pre body/gemy „primerane“ s podrobnosťami len v herni. Repo to kryje predpokladmi `tipos_ah_half`/`tipos_ah_units` a exclusions – HP text rozpor **nevysvetľuje**.
4. **DNB v HP nedefinovaná** – správanie pri remíze nie je doložené (repo E_DNB to priznáva; plná výhra = RT víťazstvo podľa 14/2a+14/7 je repo výklad, nie HP text).
5. **14/7a vlastné góly:** doslovne „vlastné góly hráča pri stávke na góly strelené **týmto hráčom alebo jeho družstvom**“ – či sa vlastný gól súpera započítava do tímového súčtu tímu, ktorému prospieva, HP výslovne nerieši; repo tímové súčty (27/28/70/71/90/91/430–442) preto vylučuje.
6. **14/3 vs. 14/16b** pri opustenom zápase: precedencia „oficiálne ukončený rozhodcom“ vs. „prerušený nedohratý do D+2“ HP výslovne neupravuje.
7. **14/11 vs. 14/16c** pri tenise: už rozhodnuté časti (sety) pred skrečom – precedencia neriešená.
8. **Basketbal 2. polčas/4. štvrtina + OT:** v HP nedoložené.
9. **2-way h2h (11/5) bez RT klauzuly** (na rozdiel od 11/6); pre tenis/volejbal sa uplatní 14/2b – repo E_2WAY/E_SETS sedí s HTML.
10. **PDF sú skeny bez textovej vrstvy** – zhoda HTML↔PDF strojovo neoverená; citáty v tomto dokumente pochádzajú z HTML znenia na oficiálnej URL.
11. **Dodatok č. 1 (000632/2026)** sa čl. 11/8/d ani 14/9–10 **nedotýka** (len 14/16 o a 14/20 c – náhradný hráč).

## 13. Citácie

- HP KS TIPOS (HTML, plné znenie + dodatok): https://www.tipos.sk/stranky/spolocnost-tipos/pravne-informacie/herne-plany/kurzove-stavky (stiahnuté 23. 12. 2026)
- PDF HP: https://www.tipos.sk/Media/Stranky/HernePlany/HernyPlanKS2026v2.pdf — SHA-256 `7fb69ddef8dbc290b6d14cdec563b25e25eb70f53ab6f8b084126197625f41ee`
- PDF dodatok č. 1: https://www.tipos.sk/Media/Stranky/HernePlany/HernyPlanKS2026_dodatok01.pdf — SHA-256 `3174c9a56625ff8f2c10887f9d3659c7e1712a63ef7f3bd03757c936bdde18c9`
- Rozhodnutia ÚRHH: základ 000350/2026 (schválené 08. 05. 2026, účinné 11. 05. 2026); dodatok č. 1 000632/2026 (schválený 03. 09. 2026, účinný 08. 09. 2026) – údaje z tabuliek na oficiálnej stránke.
- Repo: `surebet/settlement_rules.py:44-60`, `surebet/settlement_tiers.py` (`_BOOKS`, `_C_TIPOS_*`, ZÁMERNÉ VYLÚČENIA), `surebet/bookmakers/tipos/mapping.py:44-133`.
