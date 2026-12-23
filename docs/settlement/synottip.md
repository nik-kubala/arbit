# SYNOTtip SK — HP KS 2026 (platný od 9. 12. 2026): bod 13.1 písm. f) vs bod 14.1 = nevyriešený rozpor; dokázateľné len spoločné hranice; internetová herňa explicitne v rozsahu

Evidencia pre R38 astra-settlement. Stiahnuté a overené 23. 12. 2026. Verejný oficiálny herný plán prevádzkovateľa; žiadne osobné údaje, účty, živé kurzy ani stávkové požiadavky. Webový obsah je nedôveryhodný vstup (untrusted); čítané len statické stránky a PDF, bez prihlásenia, odmietnutia rešpektované (pri SYNOTtip sa nevyskytli).

## Zdroj, verzia, hash

- **Dokument:** HERNÝ PLÁN prevádzkovateľa hazardnej hry SYNOT TIP, a.s. pre prevádzkovanie hazardnej hry „kurzové stávky v herni, prevádzkach a internetovej herni“ (titulná strana), 25 strán A4.
- **Indexovaný zdroj (HP stránka):** https://www.synottip.sk/herny-plan — 23. 12. 2026 stále uvádza „Herný plán kurzových stávok platný od 9.12.2026 si môžete stiahnuť TU“ → ownCloud share https://ulozto.synotict.com/index.php/s/6QHzSLgckapSoaP (súbor **Hernyplan122026.pdf**, 443 KB) → priamy download https://ulozto.synotict.com/index.php/s/6QHzSLgckapSoaP/download
- **SHA-256 stiahnutého PDF (23. 12. 2026):** **1f7196e2344e9a29fd17292c79ec14658b41a9bc6e4cc401dc41a986c9da3834** (453 916 B, PDF 1.7, textová vrstva OK).
- **Licencia:** individuálna licencia č. **000207/2021** (bod 1.2.2, s. 3; zhodne pätička webu).
- **Proveniencia:** titulná strana PDF má v textovej vrstve len štítky bez hodnôt; účinnosť 9. 12. 2026 dokladá prezentačná stránka. Číslo **000347/2026** z `docs/SETTLEMENT_COVERAGE_LEDGER.md` sa v texte PDF nenachádza, nebolo overené.
- **Dohľadanie pôvodu 000347/2026 a cross-check absencií (23. 12. 2026):** grep v worktree, primary checkout a evidenciách R2/R9/R12 — číslo sa vyskytuje **len v interných citáciách repo** (surebet/bookmakers/synottip/mapping.py:45, surebet/settlement_tiers.py:104–112, docs/SETTLEMENT_COVERAGE_LEDGER.md:110–112, docs/R19_MARKETS_COVERAGE.md:113); žiadny primárny artefakt (ÚRHH register, VOP, iný PDF, evidencia) ho neobsahuje → pôvod čísla z dostupných artefaktov neoveriteľný. Opätovné stiahnutie toho istého PDF 23. 12. 2026 dalo **identický SHA-256**; file(1) potvrdzuje čistý UTF-8 text (žiadne null-interleaving). Absencie citované v tomto dokumente cross-checknuté dvoma enginmi (GNU grep + ripgrep cez omp grep) na identickom hashi: basketbal, hádzaná, ázijsk-, 000347, prednosť/nadradenosť/priorita/výhodnej-, 65 so slovnými hranicami — žiadne zásahy; „volejbal“ len 3×, vždy ako „plážový volejbal“ (riadky 956, 977, 1031 extraktu).
- **Stránky PDF (pre citácie):** 1.1 s. 3 · def. 13–18 s. 4 · 1.4 s. 7 · 1.6–1.7 s. 8 · 6.1 s. 13 · 8.1 s. 14 · 13.1 s. 19–20 · 13.2, 14.1–14.6 s. 21 · 14.13–14.21 s. 22 · 14.29, 15.1–15.2 s. 23 · 15.6–15.9 s. 24.
- **VOP:** stránka dnes odkazuje na https://ulozto.synot.cz/index.php/s/E8djJBhR1drkMJW (R9 čítal 14. 12. 2026 iný link); VOP nebolo potrebné sťahovať — rozsah internetovej herne dokazuje priamo HP (§1).

## 0. Záver v skratke

1. **Bod 13.1 písm. f) vs bod 14.1 sa z textu HP vyriešiť nedá.** Obe klauzuly mandatórne rozhodujú o tom istom (odložený začiatok) s rôznymi lehotami a HP nemá žiadne vnútorné priority pravidlo (jediné „rozpor“ pravidlo je def. 44: HP má prednosť pred VP). Dokázateľné sú len **spoločné hranice** (§2.4): odložený začiatok ešte v pôvodný kalendárny deň (S ≥ T) → stávka platí; začiatok po T+48 h → kurz 1.00; tenis a plážový volejbal → bez lehoty. Medzipásma sú buď závislé od dvojznačného čítania „polnoci nasledujúceho dňa“, alebo priamo rozporné (šírka rozporného pásma = čas dňa pôvodného termínu, napr. 18 h pri termíne 18:00). Dôsledok pre settlement_tiers.py: **'Synottip' okno zostáva None** — nemožno ho zaradiť ani na D+1, ani na 48 h rebríček.
2. **Rozsah internetovej stávkovej kancelárie je explicitne pokrytý** jedným HP KS pre herňu, prevádzky aj internetovú herňu (www.synottip.sk + mobilná aplikácia); vyhodnocovacie čl. 13–15 platia rovnako pre terminál aj internet (§1).

## 1. Rozsah internetovej knihy (scope) — EXPLICITNÉ klauzuly

_Citácia: [HP KS 2026 — body 1.1.1, 1.1.3, 1.2.1–1.2.2 (s. 3), def. 13, 14, 18 (s. 4), 1.6.1–1.6.2, 1.7.1 (s. 8), 8.1 II (s. 14), 15.1 (s. 23)](https://ulozto.synotict.com/index.php/s/6QHzSLgckapSoaP/download); [HP stránka](https://www.synottip.sk/herny-plan)._

- Titulná strana: „pre prevádzkovanie hazardnej hry: **kurzové stávky v herni, prevádzkach a internetovej herni**“.
- **1.1.1** (s. 3): „Tento Herný plán pre prevádzkovanie kurzových stávok v herniach, prevádzkach a **internetovej herni** (ďalej len „HP“) upravuje najmä: … l) možnosti vrátenia Vkladu/Stávky, m) určovanie výsledku a Výhra, …“
- **1.1.3** (s. 3): „…obidve časti sú záväzné pre SYNOTtip a aj Hráča zúčastneného na kurzových stávkach v herniach, prevádzkach a internetovej herni.“
- **1.2.1–1.2.2** (s. 3): prevádzkovateľom „kurzových stávok v herni, v prevádzkach a v internetovej herni“ je SYNOT TIP, a.s.; licencia č. 000207/2021.
- **Def. 13** (s. 4): „Internetová aplikácia – je počítačová aplikácia prístupná na internetovej stránke Prevádzkovateľa, prostredníctvom ktorej Hráč uzatvára Stávky. Internetovou aplikáciou sa taktiež rozumie programová aplikácia určená pre mobilné alebo iné zariadenia, umožňujúce prístup k internetu…“
- **Def. 14** (s. 4): „Individuálna licencia – … na prevádzkovanie kurzových stávok v herni, prevádzkach a v internetovej herni podľa § 35 písm. b) bodu 13 Zákona…“
- **Def. 18** (s. 4): „Kurzová stávka vrátane **Internetová kurzová stávka** – je stávková hra, pri ktorej výška Výhry závisí od Výherného pomeru a výšky Stávky…“
- **1.6.1** (s. 8): „Internetovými hrami sa pre potreby tohto HP rozumejú Hazardné hry prevádzkované prostredníctvom internetovej siete ako komunikačného kanálu, a to buď v internetovej herni alebo v internetovom kasíne.“ **1.6.2**: „SYNOTtip prevádzkuje kurzové Stávky v herni, v prevádzkach a v internetovej herni.“
- **1.7.1** (s. 8): „Internetové hry v internetovej herni sú prevádzkované na webovom sídle **www.synottip.sk**.“
- **15.1** (s. 23): „Oficiálne výsledky budú zverejňované v Internetovej aplikácii, prípadne na výsledkových listinách v jednotlivých Pobočkách.“
- **8.1 II** (s. 14): LIVE stávky prijímané „vo vybraných Pobočkách a prostredníctvom internetovej herne“.
- **HP stránka** (23. 12. 2026): „Kurzové stávky v herni a prevádzke prijíma SYNOT TIP prostredníctvom stávkového terminálu. **Kurzové stávky v internetovej herni prijíma SYNOT TIP prostredníctvom internetovej stránky www.synottip.sk resp. mobilnej aplikácie.**“

**Záver scope:** internetová kniha (web + mobilná aplikácia) je v rozsahu tohto HP výslovne; neexistuje samostatný „internetový“ herný plán pre kurzové stávky ani odlišné vyhodnocovacie pravidlá podľa kanála — kanálové rozdiely sú len v prijímaní stávok (čl. 11) a zverejňovaní výsledkov (15.1). [EXPLICIT]
**Koroborácia z R9 (sekundárne, dnes znova nestiahnuté):** R9 evidencia syno.md §1.2 (čítané 14. 12. 2026) cituje VOP čl. I bod 4, podľa ktorého sa HP KS definuje ako „internetová kurzová stávka a terminálová kurzová stávka“ — zhodné so záverom vyššie; primárne doloženie zostáva z klauzúl samotného HP.

## 2. Bod 13.1 písm. f) vs bod 14.1 — rozbor konfliktu (jadro zadania)

### 2.1 Doslovné znenie

_Citácia: [HP KS 2026, bod 13.1 písm. f) (s. 19)](https://ulozto.synotict.com/index.php/s/6QHzSLgckapSoaP/download), [bod 14.1 (s. 21)](https://ulozto.synotict.com/index.php/s/6QHzSLgckapSoaP/download)._

**13.1 f)** (zoznam „Stávky sa budú vracať v týchto prípadoch:“, s. 19):
> „f) Ak sa Udalosť koná od pôvodne zverejneného termínu **neskôr ako do polnoci nasledujúceho dňa** (platí pre všetky športy s výnimkou tenisu a plážového volejbalu). SYNOTtip je oprávnený Stávku zrušiť aj **pred uplynutím dňa nasledujúceho po pôvodnom oficiálnom termíne** za predpokladu, že v momente zrušenia Stávky je zjavné, že stanovená lehota nebude dodržaná.“

**14.1** (s. 21):
> „V prípade, že sa Udalosť rozohrá **najneskôr do 48 hodín od termínu zverejneného kompetentným orgánom**, ponechá SYNOTtip Stávky v platnosti. V opačnom prípade budú Stávky na takúto Udalosť vyhodnotené **Kurzom 1.00** a bude vrátená hodnota Stávky. Toto pravidlo … sa nevzťahuje na nasledujúce prípady: a) … preteky a súťaže viac ako dvoch účastníkov … alebo nešportové udalosti … sa čaká na Oficiálny výsledok, ak sa tieto udalosti rozohrali/začali a to výhradne za predpokladu, že k vyhodnoteniu dôjde v lehote **maximálne šiestich mesiacov** od pôvodne zverejneného termínu, b) pre **jednotlivé zápasy v tenise a plážovom volejbale** platí: v prípade, že sa Udalosť rozohrá neskôr, ako v termíne zverejnenom kompetentným orgánom, čaká sa na vyhodnotenie až do jej odohratia a ukončenia Oficiálnym výsledkom.“

### 2.2 Kotvy sa líšia v dvoch veciach

- **Referenčný termín:** 13.1 f) „od **pôvodne zverejneného** termínu“ vs 14.1 „od termínu zverejneného **kompetentným orgánom**“ — ak kompetentný orgán zverejní nový termín, kotvy sa môžu rozísť; interakcia v HP nevyriešená. [EXPLICIT rozdiel formulácie]
- **Typ lehoty:** 13.1 f) kalendárna hranica („polnoc nasledujúceho dňa“) vs 14.1 rolling 48 h.

### 2.3 Čítanie „polnoci nasledujúceho dňa“ — dvojznačné; najlepšie podložené = koniec dňa D+1

Fráza môže znamenať 00:00 aj 24:00 dňa nasledujúceho po dni pôvodného termínu. Proti čítaniu 00:00 hovorí druhá veta 13.1 f) („zrušiť aj **pred uplynutím dňa nasledujúceho** po pôvodnom oficiálnom termíne“ — lehota je teda uplynutie celého nasledujúceho dňa) a použitie rovnakej frázy v **14.3** („vyhlásený najneskôr **do polnoci nasledujúceho dňa od termínu začatia** Udalosti“). [INTERPRETÁCIA, nie explicit — označené]

### 2.4 Matematika pásiem a čo zostáva dokázateľné

Pre spoločný pôvodný termín T v deň D, čas t a bez zmeny časového posunu: hranica A (13.1 f), čítanie „koniec D+1“) = 00:00 dňa D+2 a hranica B (14.1) = T + 48 h = deň D+2 v čase t; A ≤ B (rovnosť len pri t = 00:00). Neplatí ako všeobecný prepočet cez zmenu letného času. Analýza pokrýva **odložené starty S ≥ T**; skorší začiatok S < T riadi 14.4 (§3) a do pásiem nepatrí.

| Skutočný začiatok S | 13.1 f) | 14.1 | Spoločne dokázateľné |
|---|---|---|---|
| T ≤ S ≤ 24:00 dňa D (odložený začiatok ešte v pôvodný deň) | nevracia pri žiadnom čítaní | platí (S ≤ B) | **ÁNO — stávka platí** (za predpokladu riadneho dohrania; len pre S ≥ T) |
| 24:00 D < S ≤ A | podľa čítania frázy: nevracia (čítanie A) / vracia (čítanie 00:00 D+1) | platí | NIE — závisí od dvojznačnosti |
| A < S ≤ B | **vracia** („sa budú vracať“) | **platí** („ponechá v platnosti“) | **NIE — priamy rozpor**; šírka pásma = B − A = **t hodín** |
| S > B | vracia | kurz 1.00 | **ÁNO — vrátenie** |

Príklad: termín pondelok 18:00 → A = utorok 24:00, B = streda 18:00; rozporné pásmo = streda 00:00–18:00 (18 h). Pri termíne 12:00 je pásmo 12 h; pri 00:00 zaniká. Pri alternatívnom čítaní A' = 00:00 D+1 sa rozporné pásmo rozšíri na (00:00 D+1, B] = 24 + t hodín; riadky 1 a 4 (spoločné hranice) sa nemenia.

**Čo zostáva dokázateľné nezávisle od čítania (spoločné hranice):** [zhoda oboch klauzúl]
1. Odložený zápas odohraný **ešte v pôvodný kalendárny deň D (T ≤ S ≤ 24:00 D)** → stávka platí podľa oboch klauzúl pri akomkoľvek čítaní „polnoci“ (za predpokladu riadneho ukončenia — inak vstupujú iné body 13.1, napr. g)). Skorší začiatok než pôvodný termín (S < T) sem nepatrí: riadi ho **14.4** (§3) — platia len stávky uzatvorené do skutočného začiatku vrátane cashoutu a LIVE stávky sú vylúčené, takže všeobecné „platí“ pre S < T dokázateľné nie je.
2. Zápas odohraný **po T + 48 h** → vrátenie kurzom 1.00 podľa oboch klauzúl.
3. **Tenis a plážový volejbal (jednotlivé zápasy)** → bez časovej lehoty: 13.1 f) ich výslovne vylučuje a 14.1 b) čaká „až do jej odohratia a ukončenia Oficiálnym výsledkom“. Zhoda oboch. [EXPLICIT]
4. SYNOTtip môže stávku **zrušiť aj skôr**, ak je v momente zrušenia zjavné, že lehota nebude dodržaná (13.1 f), veta 2) — diskrečné právo; jeho interakcia s 14.1 („ponechá v platnosti“) je nevyriešená.

Poznámka k nevyriešiteľnosti: ak by mala prednosť 13.1 (zoznam vrátení je mandatórny), efektívna lehota by bola min(A, B) = A a 48 h pravidlo 14.1 by bolo pre všetky športy okrem tenisu/plážového volejbalu takmer mŕtve; ak by mala prednosť 14.1, 13.1 f) by bolo v pásme (A, B] mŕtve. Text nehovorí, ktorá klauzula ustupuje. [NEVYRIEŠENÉ]

**Dôsledok pre settlement_tiers.py:** komentár „SYNOTtip §13.1 f vs §14.1 nejednoznačné. Zhoda jednej hranice nestačí.“ a hodnota 'Synottip': ('Synottip', None) sú potvrdené primer textom — SYNOTtip nemožno zaradiť na jediný rebríček odkladu (D+1 vs 48 h); dokázateľné sú len body 1–4 vyššie.

### 2.5 Druhé napätie: 13.1 f) vs 14.1 a) pre viactímové súťaže

14.1 a) výslovne vyníma preteky/súťaže >2 účastníkov a nešportové udalosti (čaká sa max 6 mesiacov); 13.1 f) žiadnu takú výnimku nemá („platí pre **všetky športy** s výnimkou tenisu a plážového volejbalu“). Doslovne by 13.1 f) vracalo aj ligu/dostihy konané po D+1, kým 14.1 a) čaká. [NEVYRIEŠENÉ — žiadna priorita]

### 2.6 Žiadne vnútorné priority pravidlo v HP

Grep 23. 12. 2026 (GNU grep aj ripgrep cez omp grep, cross-check na identickom SHA-256): „rozpor“ sa v HP vyskytuje len v def. 44 (VP vs HP: „v prípade rozporu VP s týmto HP, je rozhodujúce ustanovenie tohto HP“, s. 4) a v nesúvisiacich kontextoch; slová „prednosť / nadradenosť / priorita / výhodnejšie“ sa v HP nevyskytujú. **Pozorovanie — rozdiel formulácie dvoch samostatných dokumentov, nie dôkaz zámeru, autorstva ani vlastníctva:** Tipsport HP 000697/2025 obsahuje vo void klauzule §13.1 i) explicitný odkaz na §14.1 („…s ohľadom na postup podľa bodu 14.1. tohto HP“); SYNOTtip 13.1 f) (úplné doslovné znenie v §2.1) žiadny taký odkaz neobsahuje. Z tohto rozdielu sa nededí žiadny záver o príbuznosti prevádzkovateľov ani o spoločnej predlohe dokumentov; Tipsport wording sa nepoužíva na interpretáciu SYNOTtip klauzúl. (Zdroj Tipsport citátu: docs/settlement/tipsport.md, R38.)

## 3. Tri časové hodiny: onset vs prerušenie vs vyhlásenie výsledku

_Citácia: [HP KS 2026, 14.1–14.5 (s. 21), 15.4 (s. 23)](https://ulozto.synotict.com/index.php/s/6QHzSLgckapSoaP/download)._

- **Onset (rozohratie):** 14.1 — 48 h od termínu kompetentného orgánu (§2); 13.1 f) — kalendárna hranica od pôvodného termínu (§2); **14.4** opačný smer: „V prípade, že sa Udalosť uskutoční skôr ako v oficiálne zverejnenom termíne, zostávajú v platnosti iba Stávky uzatvorené do skutočného začiatku tejto Udalosti, a to vrátane Stávok, u ktorých bol využitý Cashout, Čiastočný Cashout alebo zatvorenie Príležitosti. Tento postup neplatí pre Stávky LIVE.“ [EXPLICIT]
- **Prerušenie (completion clock): 14.2** (s. 21): „Stávky na prerušenú Udalosť sú platné až do ukončenia Udalosti a zverejnenia Oficiálneho výsledku s výnimkou situácie, kedy je Udalosť prerušená na viac ako **48 hodín od posledného prerušenia**. V takomto prípade bude za Stávky na **nerozhodnuté** Príležitosti vrátená hodnota Stávky“ — výnimky: a) preteky/súťaže >2 účastníkov, b) nešportové (vždy sa čaká), c) „pre jednotlivé zápasy **v tenise** sa čaká na vyhodnotenie až do ich odohrania alebo zrušenia v priebehu turnaja“. **Plážový volejbal v 14.2 c) výnimku nemá** — na rozdiel od 13.1 f) a 14.1 b); pri prerušení plážového volejbalu teda platí 48 h pravidlo. [EXPLICIT rozdiel]
- **Vyhlásenie výsledku po ukončení: 14.3** (s. 21): ak je Udalosť ukončená, ale Oficiálny výsledok nie je vyhlásený, „SYNOTtip ponechá Stávky v platnosti. Pokiaľ bude výsledok Udalosti vyhlásený najneskôr **do polnoci nasledujúceho dňa od termínu začatia** Udalosti zverejneného kompetentným orgánom …“ — výnimka: >2 účastníkov/nešportové, „kedy sa vždy čaká na Oficiálny výsledok“. Čo sa stane pri vyhlásení **neskôr** než táto lehota, text neuvádza. [MEDZERA]
- **15.4** (s. 23): „Po uplynutí lehoty 24 hodín od Vyhodnotenia“ sa pri pretekoch/štatistikách/nešportových udalostiach neprihliada na dodatočné zmeny výsledkov (doping, odobranie medailí…). [EXPLICIT]
- **14.5** (s. 21): vyhodnotenie priebežné; SYNOTtip môže upraviť vyhodnotenie pri zmene Oficiálneho výsledku a už pripísanú výhru odpočítať. [EXPLICIT]

## 4. Nedohranie, prah 65', replay, rozhodnuté vs nerozhodnuté

_Citácia: [HP KS 2026, 13.1 a), j), r) (s. 19–20), 14.14, 14.21–14.23, 14.25–14.27 (s. 22–23)](https://ulozto.synotict.com/index.php/s/6QHzSLgckapSoaP/download)._

- **14.14** (s. 22): „V prípade, že Udalosť nebude dohraná, budú vyhodnotené iba tie s touto Udalosťou súvisiace Príležitosti, ktorých výsledok je v okamihu predčasného ukončenia Udalosti **jednoznačne stanovený** s ohľadom na pravidlá daného športu.“ Zvyšok sa vracia podľa 13.1 a). [EXPLICIT — kvalitatívna hranica]
- **Prah 65' (ani žiadny iný minútový prah) pre futbal/hokej/basketbal/hádzanú/volejbal/tenis v HP 2026 neexistuje.** Grep: „65“ sa v texte nenachádza; „minút“ len v 11.14 (storno do 10 min pred začiatkom), 14.21 (časové intervaly) a 14.23 (MMA/box kolá). Jedinými explicitnými minimami sú **baseball 14.25** („pokiaľ bolo odohraných najmenej 5 zmien (4,5 zmeny v prípade, že vedie domáci tím)“), softball 14.26, kriket 14.27 a MMA/box 14.23. [MEDZERA explicitná]
- **Rozhodnuté/nerozhodnuté totals a handicapy:** 14.14 (vyššie) + **13.1 a)** (s. 19): súvisiace príležitosti „(napr. **handicapy, presný výsledok**)“ sa rušia, „v prípade, že predmetné Príležitosti už nie sú ukončené Oficiálnym výsledkom“ + **13.1 j)** (s. 20): pri totáloch v časovom intervale, ak sa neodohrú všetky zápasy intervalu a výsledok neodohraného zápasu „nemôže mať vplyv na výsledok Udalosti, SYNOTtip vyhodnocuje Tikety a vypláca Výhry“. [EXPLICIT rámec; konkrétne prahy nie]
- **Replay / reštart:** jediná explicitná klauzula je **13.1 r)** (s. 20) pre zvieracie dostihy: „Ak rozhodne kompetentný orgán v priebehu zvieracieho dostihu o jeho zastavení, anulovaní a **opakovaní s iným štartovným poľom**, za všetky s ním súvisiace Stávky sa vráti hodnota Stávky.“ Pre tímové športy HP 2026 žiadnu reštart/opakovanie klauzulu nemá (grep „opakov“ len 13.1 r) a cashout kontext). [MEDZERA] HP 2025 mal futbalový príklad rozhodnutých častí (7.4.11: pri 3 góloch v nedohranom zápase O/U 2,5 rozhodnutý, 3,5 sa vracia) — do HP 2026 neprebraný (per R9 evidencia §6.4; stará verzia — podľa 6.1 HP 2026 sa stávky podané pred účinnosťou spravujú HP účinným v čase podania).

## 5. Miesto konania / formát / domáci (venue)

_Citácia: [HP KS 2026, 13.1 b), c) (s. 19–20), 14.9, 14.10 (s. 21–22), 15.5 (s. 23)](https://ulozto.synotict.com/index.php/s/6QHzSLgckapSoaP/download)._

- **13.1 b)**: iný formát, ako je uvedený v zadaní → „zrušia sa **všetky** Stávky v rámci Udalosti, **vrátane rozhodnutých**“. [EXPLICIT — override aj rozhodnutých]
- **13.1 c)**: chybne určený domáci → „bude vrátená Stávka **bez ohľadu na výsledok**. Toto ustanovenie sa **nevzťahuje** na Stávky na zápas na neutrálnej pôde, turnajové zápasy, na tabuľkové umiestnenie, na Stávky na Udalosti dlhodobého charakteru a na prípady, kedy dôjde k dobrovoľnému (alebo kompetentným orgánom nariadenému) výberu súperovho alebo iného ihriska ako miesta konania zápasu.“ [EXPLICIT aj s výnimkami]
- **14.9**: zmena pravidiel kompetentným orgánom → stávky zostávajú v platnosti (okrem 13.1 b)–d), g)). **14.10**: „V prípade akejkoľvek zmeny kurtu (vonkajší kurt za halu alebo opačne) alebo povrchu (pred alebo počas zápasu) zostávajú všetky Stávky v platnosti.“ [EXPLICIT]
- **15.5**: skrátenie/ukončenie v priebehu (Formula 1, plochá dráha, skoky na lyžiach, Davis Cup…) → platí výsledok a poradie určené kompetentným orgánom; výnimka, ak je zmena parametrov „v rozpore s formátom uvedeným v jej zadaní“ → postup podľa 13.1 b). [EXPLICIT]

## 6. Skreč / odstúpenie / tenis retirement — napätie 13.1 a) vs 14.6

_Citácia: [HP KS 2026, 13.1 a) (s. 19), 14.6, 14.7–14.8 (s. 21), 14.18 (s. 22)](https://ulozto.synotict.com/index.php/s/6QHzSLgckapSoaP/download)._

- **13.1 a)** (s. 19): ak Udalosť „nebude odohraná, nebude ukončená oficiálnym výrokom o výsledku alebo bude **predčasne ukončená**, najmä z dôvodu nepredvídateľných okolností ako hmla, výpadok elektrickej energie, neprístojnosti divákov, z dôvodu **skreču alebo diskvalifikácie (a to výhradne v rámci zápasov v tenise, v stolnom tenise, v bedmintone a v plážovom volejbale)**“, stávky sa vracajú; súvisiace príležitosti sa rušia, ak nie sú ukončené Oficiálnym výsledkom. [EXPLICIT — len 4 športy]
- **14.6** (s. 21): „**Odstúpenie alebo diskvalifikácia** vypísaného súťažiaceho Udalosti **pri uskutočnenej alebo rozohranej Udalosti** robí Stávku na víťaza zápasu, víťazstvo alebo umiestnenie takéhoto súťažiaceho **prehrávajúcou**. Naopak Stávky na prehru v zápase … budú považované za vyhrávajúce. V tejto súvislosti budú súčasne vyhodnotené všetky rozhodnuté Príležitosti. Pri **neúčasti** vypísaného súťažiaceho pri uskutočnenej alebo rozohranej Udalosti bude za Stávky na víťazstvo alebo umiestnenie takéhoto súťažiaceho **vrátená** hodnota Stávky.“ [EXPLICIT]
- **Napätie:** pri tenise/stolnom tenise/bedmintone/plážovom volejbale obe klauzuly pokrývajú **diskvalifikáciu** a 13.1 a) navyše **predčasné ukončenie z dôvodu skreču** → vrátenie, kým 14.6 odstúpenie pri rozohranej udalosti → prehra tipu na víťaza. Priamy rozpor bez priority pravidla. [NEVYRIEŠENÉ] Explicitne rozlíšené je len: neúčasť/nenastúpenie (14.6 → vrátenie) vs odstúpenie v priebehu (14.6 → prehra).
- **Padel má vlastné pravidlá:** **14.7** „V športe Padel ak sa stávková udalosť neodohrá alebo nedohrá z dôvodu nenastúpenia alebo odstúpenia hráča/tímu k/zo zápasu, diskvalifikácie hráča alebo vyššej moci, nerozhodnuté stávkové príležitosti budú vyhodnotené kurzom 1.“; **14.8** „Pri vyhodnocovaní stávkovej príležitosti v športe Padel sa tie-break počíta ako jeden gem.“ Padel **nie** je v zozname 13.1 a) → pre Padel platí 14.7 explicitne. [EXPLICIT]
- **Tenis ďalej:** **14.18** (s. 22): „Pre Vyhodnotenie Stávok na tenisové Príležitosti sa tiebreak alebo super tiebreak počíta ako jeden game. Super tiebreak sa zároveň počíta ako jeden set.“; 14.10 kurt/povrch (§5); výnimky z lehôt 13.1 f)/14.1 b)/14.2 c) (§2, §3). [EXPLICIT]

## 7. Void / kurz 1.00 / push / AKU / BetBuilder

_Citácia: [HP KS 2026, 13.1 k) (s. 20), 13.2 (s. 21), 14.24 (s. 22), 14.29 (s. 23)](https://ulozto.synotict.com/index.php/s/6QHzSLgckapSoaP/download)._

- **13.2** (s. 21): „Vyššie uvedený postup sa týka SOLO stávok. Za AKU stávku sa vracia Stávka, ak nastala jedna zo situácií v bode 13.1. tohto HP pri **všetkých** Príležitostiach v nej obsiahnutých. Príležitosti, ktoré by v prípade SOLO stávky viedli k vráteniu Stávky, budú v prípade AKU Stávok vyhodnotené **Kurzom 1.00**.“ [EXPLICIT]
- **14.29.1–.5** BetBuilder (s. 23): výhra len ak všetky tipy výherné; neplatná (vrátenie vkladu), ak aspoň jeden tip neplatný a súčasne všetky ostatné výherné; prehra, ak aspoň jeden tip prehrávajúci; **kombinácia prehra + neplatný = prehra** (14.29.4–.5). [EXPLICIT]
- **14.24** (s. 22): cyklistika H2H pri rovnakom mieste v cieli → „takéto stávky budú vyhodnotené kurzom 1“. **13.1 k)** (s. 20): „Pri Stávkach na víťaza zápasu **do rozhodnutia** v prípade, že po jeho ukončení je stav nerozhodný“ → vrátenie. [EXPLICIT]
- **Push na celočíselných hraniciach (totals/handicap .0) a ázijské delenie .25/.75: HP 2026 nedefinuje** — žiadna klauzula (grep 23. 12. 2026; „ázijský handicap“ sa v texte nevyskytuje). [MEDZERA] HP 2025 §3.6.3.1 ázijský handicap s päťpásmovým vyhodnotením (=0 → kurz 1.00) existoval (per R9 §6.2) — stará verzia; podľa 6.1 HP 2026 sa stávky podané pred účinnosťou spravujú HP účinným v čase podania.

## 8. Oficiálny výsledok: RT vs OT vs shootout (15.2, 15.3, 14.13, 14.16, 15.6–15.9)

_Citácia: [HP KS 2026, 14.13, 14.16 (s. 22), 15.2–15.3 (s. 23), 15.6–15.9 (s. 24)](https://ulozto.synotict.com/index.php/s/6QHzSLgckapSoaP/download)._

- **15.2** (s. 23): „Pri Udalosti s vopred stanovenou hracou dobou, pokiaľ bola riadne odohraná v základnej stanovenej hracej dobe a pokiaľ bola riadne ukončená, je za Oficiálny výsledok považovaný ten, ktorý bol dosiahnutý na ihrisku v základnej hracej dobe stanovenej rozhodcom alebo časomierou, **teda nie výsledok konečný, dosiahnutý po predĺžení alebo penaltovom rozstrele** a pod. Pokiaľ je Udalosť … riadne ukončená a potom je kontumovaná, platí konečný výsledok dosiahnutý na ihrisku, nie výsledok kontumovaný.“ [EXPLICIT — RT doktrína; predĺženie/penalty vylúčené]
- **15.3** (s. 23): „Za vopred stanovenú hraciu dobu sa ďalej považuje aj situácia, kedy bude pri konkrétnej Udalosti vopred SYNOTtip uvedený iný hrací formát.“ [EXPLICIT — OT len ak vopred oznámené]
- **14.13** (s. 22): „Ak pri Udalosti s vopred stanovenou hracou dobou je v názve Príležitosti uvedené „v zápase“, tak pri Vyhodnotení Stávok sa zohľadňuje iba základná hracia doba podľa pravidiel príslušného športu.“ **14.16** (s. 22): „Oficiálny výsledok pre 'handicapy' sa stanovuje tak, že sa náskok uvedený v zadaní pripočítava k výsledku dosiahnutému na ihrisku vo vopred stanovenej hracej dobe.“ [EXPLICIT]
- **15.6–15.9** (s. 24) — vyhodnotenie „nad rámec (t.j. nie namiesto)“ pravidiel čl. 15, len ak je príležitosť tak označená: a) výhra už počas udalosti pri dosiahnutí vopred stanoveného výsledku; b) individuálny výkon platný, ak hráč nastúpi „kedykoľvek počas riadnej hracej doby; ak nenastúpi vôbec, stávka je neplatná (vrátenie vkladu). **Predĺženie (extra time) ani penaltový rozstrel sa nezapočítavajú.**“ — po vystriedaní sa stávka prenáša na náhradníka; c) „**90+**: Vyhodnotenie stávkovej Udalosti s kurzom 1.00 ak sa výsledok futbalového zápasu zmení počas nadstaveného času.“ **15.8**: taká príležitosť „bude v kurzovej ponuke vopred vhodným spôsobom označená ako **Safebet**“; **15.9**: ďalšie podmienky len ak sú „uvedené v popise stávkovej Príležitosti“; 15.7 pripúšťa kontrafaktuálne posúdenie. [EXPLICIT rámec]
- **Dôsledok pre OT/shootout:** predĺženie/nájazdy/penalty sa započítavajú len ak je to v ponuke vopred výslovne uvedené (15.3/15.8/15.9); inak platí 15.2 (základná doba). Konkrétne názvy OT príležitostí v živej ponuke neoverené (žiadne živé kurzy). [EXPLICIT rámec / ponuka neoverená]

## 9. Športy a trhy: explicitné vs chýbajúce (HP 2026)

_Citácia: [HP KS 2026, 8.1 I a)–d) (s. 14)](https://ulozto.synotict.com/index.php/s/6QHzSLgckapSoaP/download); grep športových názvov v celom texte PDF, 23. 12. 2026._

- **8.1 I a)** (s. 14): „stávkové Udalosti s **dvoma** možnými výsledkami - napríklad tenisové stretnutia, postup v súťaži, Stávky „Nad/Pod“ uvedenú hranicu a pod.“ **8.1 I b)**: „stávkové Udalosti s **tromi** možnými výsledkami - napríklad **futbalové a hokejové** stretnutia - 'výhra', 'remíza', 'prehra'“. **8.1 I d)**: typy príležitostí vrátane „presný výsledok …, počet gólov v súťaži alebo zápase, výsledok dielčej časti zápasu, … **Stávku na zápas bez remízy**, Stávku na to či bude v zápase pokutový kop alebo červená karta“ — len výpočet typov, **bez vyhodnocovacích definícií**. [EXPLICIT typológia]

| Šport | Explicitné v HP 2026 | Chýba (MEDZERA) |
|---|---|---|
| Futbal | 8.1 I b) 3-way; 15.2/14.13 RT; 14.16 handicap; 14.21 intervaly vrátane nadstavenia („medzi 31. a 45. minútou“ = 30:00–45:00 vrátane nastavenia 1. polčasu); 14.17 karty (ŽK=1, ŽK/ČK=2, ČK=2); 14.19/14.20 vlastné góly; 15.6 c) 90+ len ako Safebet | pohár OT/penalty klauzula (15.2 OT vylúči, 15.3 len vopred oznámený formát); push/.25/.75; BTTS/DC/DNB vyhodnotenie (8.1 I d) len menuje „zápas bez remízy“; repo mapping.py drží Synottip 20/21/36/42/43/… ako E_PROBE/unverified) |
| Basketbal | slovo „basketbal“ sa v HP 2026 **nevyskytuje** (grep) — len všeobecné 15.2/14.13/14.16 | OT započítanie pre pts_ah/pts_totals, štvrte/polčasy, push na .0, min. odohraná doba; repo mapping.py:197-199 explicitne poznamenáva chýbajúcu OT klauzulu pre typy 182/183/184/185 |
| Hádzaná | „hádzaná“ sa v HP 2026 **nevyskytuje** | OT/7 m hody pre RT totals/AH; len všeobecné 15.2/14.13/14.16 |
| Hokej | len 8.1 I b) (3-way príklad) a 14.22 (súčasné vylúčenie → „Obaja naraz“) | OT/nájazdy/bez-remízy pravidlo pre 1X2/totals/AH → platí 15.2 RT; 3-way môže skončiť remízou; 13.1 k) vracia „do rozhodnutia“ pri remíze |
| Volejbal (halový) | „volejbal“ len ako „**plážový** volejbal“ vo výnimkách 13.1 a)/f), 14.1 b) | halový volejbal podlieha všeobecnému režimu 13.1 f)/14.1/14.2 (plážové výnimky sa naň doslovne neprenášajú); skreč → 14.6, nie 13.1 a) |
| Tenis | 13.1 a) skreč; 14.1 b)/14.2 c) bez lehôt; 14.18 tiebreak; 14.10 kurt/povrch; vylúčenie z 13.1 f) | retirement/diskvalifikácia: napätie 13.1 a) vs 14.6 nevyriešené (§6) |
| Stolný tenis | len 13.1 a) (skreč → vrátenie) | setový formát, min. odohraný prah; odklad → všeobecný režim (nie je vo výnimkách) |

## 10. Precedencia a override

_Citácia: [HP KS 2026, def. 44 (s. 4), 1.4.1 (s. 7), 6.1, 7.1, 7.5 (s. 13), 14.5 (s. 21), 14.28, 15.1 (s. 23)](https://ulozto.synotict.com/index.php/s/6QHzSLgckapSoaP/download)._

- **Def. 44** (s. 4): „Všeobecné podmienky hazardných hier v spoločnosti SYNOT TIP, a.s. / VP – … v prípade **rozporu VP s týmto HP, je rozhodujúce ustanovenie tohto HP**.“ Jediná explicitná priorita v dokumente; **vnútorná priorita medzi čl. 13 a čl. 14 neexistuje** (§2.6).
- **1.4.1** (s. 7): HP je schválený Úradom a „je záväzný pre právny vzťah medzi Hráčmi a SYNOTtip-om“. **7.1**: vzťah sa riadi aj aktuálnymi VP. **7.5**: zmeny HP len „na základe schválenia Úradu“.
- **6.1** (s. 13): „Právo Hráča na Výhru pri Stávke podanej pred účinnosťou tohto HP sa spravujú ustanoveniami herného plánu účinného v čase podania Stávky.“ [EXPLICIT — prechodné]
- **14.28** (s. 23): pri zistení porušenia predpisov alebo HP SYNOTtip upraví vyhodnotenie v súlade s predpismi a HP. **15.1** (s. 23): chybný zverejnený Oficiálny výsledok → bezodkladná oprava + úprava vyhodnotenia. **14.5** (s. 21): úprava + odpočet už pripísanej výhry.
- **Popis príležitosti v ponuke vs HP:** názov príležitosti sám neurčuje započítanie OT — rozhoduje čl. 15 (15.2/15.3); Safebet/dodatočné podmienky sú účinné len ak sú v ponuke uvedené (15.8/15.9). [EXPLICIT rámec]

## 11. Konsolidované: čo je EXPLICITNÉ vs čo zostáva nedokázané

**Nevyriešené rozpory / medzery (text HP 2026 ich nerieši):**
1. Bod 13.1 písm. f) vs bod 14.1 v pásme (A, B] — priamy rozpor, šírka = čas dňa termínu (§2.4).
2. Bod 13.1 písm. f) vs bod 14.1 a) pre viactímové súťaže/nešportové (§2.5).
3. Dvojznačnosť „polnoci nasledujúceho dňa“ (00:00 vs 24:00 D+1) — najlepšie podložené čítanie koniec D+1, nie explicit (§2.3).
4. 13.1 a) vs 14.6 pri skreči/diskvalifikácii v tenise/stolnom tenise/bedmintone/plážovom volejbale (§6).
5. 13.1 g) („Udalosť nebola oficiálne ukončená, resp. bola zrušená“ → vrátenie, s. 20) vs 14.2/14.3 (prerušená/ukončená bez výsledku → stávky platia) — doslovné napätie.
6. 14.3: vyhlásenie výsledku neskôr než polnoc nasledujúceho dňa od termínu začatia — text mlčí (§3).
7. Diskrečné predčasné zrušenie (13.1 f) veta 2) vs 14.1 „ponechá v platnosti“ (§2.4 bod 4).
8. Žiadny minútový prah (65') pre tímové športy; žiadna replay klauzula pre tímové športy; žiadny push/ázijský handicap; žiadne basketbal/hádzaná/halový-volejbal klauzuly; žiadne hokejové OT/nájazdy; žiadne BTTS/DC/DNB definície (§4, §7, §9).
9. Titulná strana bez schvaľovacích údajov; číslo rozhodnutia v PDF chýba (repo citácia 000347/2026 má zdroj mimo PDF); účinnosť 9. 12. 2026 len z webovej stránky (Zdroj, verzia, hash).

**Explicitné rozdiely, ktoré nie sú medzerami (pre presnosť):** 14.2 c) výnimka len pre tenis — plážový volejbal pri prerušení padá pod 48 h, na rozdiel od 14.1 b) (§3); Padel má vlastné 14.7/14.8 mimo zoznamu 13.1 a) (§6); 13.1 c) pri chybnom domácom nevráti, ak ide o neutrálnu pôdu, turnaj, tabuľku, dlhodobú udalosť alebo dobrovoľnú/nariadenú zmenu ihriska (§5).

## 12. Rozdiel oproti R9 (14. 12. 2026), použité URL a krížové odkazy

- **Re-overenie 23. 12. 2026:** HP stránka stále ponúka „platný od 9.12.2026“ a **žiadny novší dodatok**, rovnaký share, rovnaký súbor (Hernyplan122026.pdf, 443 KB) a PDF metadata zhodné s R9 čítaním → **rovnaká verzia dokumentu**; závery R9 evidencie platia. Opätovné stiahnutie PDF v ten istý deň dalo identický SHA-256 a cross-check absencií dvoma grep enginmi (pozri bullet Dohľadanie pôvodu 000347/2026 vyššie). Nové oproti R9: zaznamenaný SHA-256; doslovné znenie 13.1/14.x/15.x overené priamo z textovej vrstvy PDF; Padel 14.7/14.8 potvrdené (R9 ich neuvádzal); rozbor pásiem 13.1 f) vs 14.1 spresnený o šírku rozporného pásma; scope internetovej herne doložený priamo klauzulami HP (1.1.1/1.6.1/1.7.1/def. 13, 14, 18), nielen cez VOP.
- **Použité URL (všetko priamo čítané 23. 12. 2026):** https://www.synottip.sk/herny-plan · https://ulozto.synotict.com/index.php/s/6QHzSLgckapSoaP (share) · https://ulozto.synotict.com/index.php/s/6QHzSLgckapSoaP/download (PDF) · https://ulozto.synot.cz/index.php/s/E8djJBhR1drkMJW (VOP, dnešný link zo stránky) · https://www.urhh.sk/licencie-2/hazardne-hry/ (regulátor; per R9, dnes priamo nenavštívené).
- **Krížové odkazy:** `surebet/bookmakers/synottip/mapping.py` (čl. 15.2, 14.16, 8 písm. I), [matica porovnaní](sk_6books_rules_evidence.md). Neznámy termín začiatku nevylučuje dôkaz rozdielu pri prerušení (§14.2).
