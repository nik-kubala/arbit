# Fortuna SK — HP 000884/2025 + Dodatok 000741/2026: §13–15, D+1 kotva, RT default (§15.2), skreč §13.1 a) vs §14.6, chýbajúce športové klauzuly

Evidencia pre R38 astra-settlement. Stiahnuté a overené 23. 12. 2026. Ide o verejné oficiálne dokumenty; žiadne osobné údaje, účty, živé kurzy ani stávkové/produkčné dotazy. Citáty sú doslovné z textovej vrstvy PDF (pdftotext -layout) alebo z raw HTML oficiálnej stránky.

## Zdroj, verzia, hash

- **Dokument:** HERNÝ PLÁN FORTUNA SK, a.s. pre kurzové stávky v herniach, prevádzkach a v internetovej herni.
- **Číslo rozhodnutia:** 000884/2025 · **schválený:** 23. 12. 2025 · **účinný:** 03. 01. 2026.
- **PDF:** https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6
- **SHA-256 stiahnutého PDF:** df81dfd621eee049483e821898b5c85717d9726e7cbf2f9f87395c0e3445e27d (776,8 KiB, PDF 1.6, textová vrstva OK).
- **Aktuálna oficiálna stránka s plným znením (HP + Dodatok + VP):** https://casino.ifortuna.sk/novinky/herny-plan-tablet — raw HTML stiahnuté 23. 12. 2026, SHA-256 67e988577462325453d547bce86017de0ad6b0368b51294331ecaf9b3f7968d1 (1 573 152 B). Stránka uvádza „Číslo rozhodnutia o schválení dodatku k hernému plánu: 000741/2026 · Dátum schválenia dodatku k hernému plánu: 14. 10. 2026 · Dátum účinnosti dodatku k hernému plánu: 20. 10. 2026“ a obsahuje plné texty HP, dodatku aj Všeobecných podmienok (VP, „Účinnosť od: 16.11.2026“). Podľa HP 1.1.2 je HP sprístupnený aj na www.ifortuna.sk „v sekcii Pre stávkarov – Herný plán“.
- **Dodatok 000741/2026 (účinný 20. 10. 2026) — dopad na §13–15:** 12 bodov. Bod 10 vkladá do §13.1 nové písm. **t)** (potvrdená manipulácia prepojená na IBIA → stávka neplatná, vrátenie Vkladu) a **u)** (min. 1 neplatná/zrušená Príležitosť v BetBuilder → celý BetBuilder zrušený a vrátený). Body 1–9 a 11–12 menia §1.3 (definícia IBIA), §3.1.4 (registrácia/AML), §11 (čiastočný Cashout 11.12–11.13, IBIA pozastavenie 11.17) a §17.5–17.6. **§14 a §15 sa nemenia** — bod II dodatku: „Ostatné ustanovenia herného plánu ostávajú nezmenené.“
- **Staršie verzie HP** (identifikované len cez HTTP HEAD na api.ifortuna.sk/cms-client/file/<id>; obsah neporovnávaný): 67726778ef9b2117736154af („HERNÝ PLÁN FORTUNA SK kurzové stávky v herniach, prevádzkach a v internetovej herni.pdf“, last-modified 30. 12. 2024) · 68e758985e1eab0ee639e5ec (herny_plan_09_10_2025.pdf, 09. 10. 2025) · 5f181965fb5b6300014a9470 (FORTUNASK_HP_22072020.pdf, 22. 07. 2020). K 23. 12. 2026 je aktuálna konsolidovaná verzia **HP 000884/2025 + Dodatok 000741/2026**; novší HP sa v indexe nenašiel.
- **Neoverené zdroje:** https://hry.ifortuna.sk/library/CASINO/files/FortunaSK_HP_dodatok_c1_27032025_web.pdf — 62 MB, last-modified 24. 11. 2026, názov naznačuje starší dodatok č. 1 z 27. 03. 2025; nestiahnuté (veľkosť, pravdepodobne sken bez textovej vrstvy), obsah neoverený. https://napoveda.ifortuna.sk/article/401 a /383 (repo klíč „Fortuna nápoveda 401“ pre basketbal 2-way v settlement_tiers.py) — Next.js/Yellow.ai chatbot shell bez statického textu článku; obsah sa nepodarilo získať, **NEOVERENÉ**, nič z neho neodvodzujeme.
- **Stránky PDF (pre #page= kotvy):** def 1.3 bod 39 s. 6 · 1.4.1 s. 7 · §8 s. 16 · §9.1 s. 18–19 · §11.4 s. 21 · §13.1 a)–h) s. 24 · §13.1 i)–s) + §13.2 s. 25 · §14.1–14.6 s. 26 · §14.7–14.18 s. 27 · §14.19–14.23 + §15.1–15.2 s. 28 · §15.3–15.9 s. 29.

## 1. Hierarchia a overrides

_Citácia: [HP §1.3 bod 39](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=6), [§1.4.1](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=7), [§13.1 b)](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=24), [§14.7](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=27), [§14.11](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=27), [§15.3](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=29), [§15.6–15.9](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=29), [§9.1 záver](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=19)._

- **HP je nadradený VP:** 1.3 bod 39: „Všeobecné podmienky hazardných hier v spoločnosti FORTUNA SK, a.s. / VP – podrobnejšie prevádzkové podmienky vydané Fortunou, ktoré sú záväzné pre Fortunu aj Hráča; **v prípade rozporu VP s týmto HP, je rozhodujúce ustanovenie tohto HP**.“ (VP účinné od 16. 11. 2026 visia na rovnakej stránke, ale sú podriadené.)
- **1.4.1:** „HP je v plnom znení schválený Úradom a je záväzný pre právny vzťah medzi Hráčmi a Fortunou.“
- **Záhlavie trhu nadradené všeobecnému času:** §14.11: „Ak pri Udalosti s vopred stanovenou hracou dobou je v názve Príležitosti uvedené „v zápase“, tak pri Vyhodnotení Stávok sa zohľadňuje iba **základná hracia doba** podľa pravidiel príslušného športu.“ §15.3: „Za vopred stanovenú hraciu dobu sa ďalej považuje aj situácia, kedy bude pri konkrétnej Udalosti **vopred Fortunou uvedený iný hrací formát**.“ §13.1 b): formát iný ako „hrací čas konkrétneho športu, resp. iný konkrétne uvedený v záhlaví stávkovej Udalosti“ → „všetky dotknuté Stávky budú vyhodnotené ako vrátené **vrátane rozhodnutých**“.
- **Safebet je aditívny, nie náhradný:** §15.6: „Fortuna je oprávnená vyhodnotiť, **nad rámec (t.j. nie namiesto)** pravidiel pre vyhodnocovanie Stávok podľa tohto článku 15 … ako výherné Stávky aj tieto situácie“; §15.8 vyžaduje označenie „Safebet“ v kurzovej ponuke; §15.9: ďalšie podmienky „budú vždy vhodne a zrozumiteľne uvedené v popise stávkovej Príležitosti“.
- **Trhovo-špecifické pravidlá mimo HP:** §9.1 záver: „Fortuna môže vyhlásiť aj iné druhy Stávok, ako sú uvedené v tomto článku, pričom ich špecifikáciu zverejní na webovom sídle www.ifortuna.sk.“ — také špecifikácie nie sú súčasťou tohto PDF a táto evidencia ich nezachytáva.
- §14.7: zmena pravidiel kompetentným orgánom → „Stávky zostávajú v platnosti (s výnimkou Príležitostí, na ktoré sa vzťahuje bod 13.1. písm. b) až d) a g) tohto HP).“

## 2. Časové kotvy — onset vs. completion (§13.1 f), §14.1–14.4)

_Citácia: [§13.1 f), g)](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=24), [§14.1](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=26), [§14.2](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=26), [§14.3](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=26), [§14.4](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=26)._

- **Odklad (onset), kotva D+1:** §13.1 f): „Ak sa Udalosť koná od pôvodne zverejneného termínu neskôr ako **do polnoci nasledujúceho dňa (platí pre všetky športy s výnimkou tenisu a plážového volejbalu)**.“ → vrátenie; „Fortuna je oprávnená Stávku zrušiť aj pred uplynutím dňa nasledujúceho po pôvodnom oficiálnom termíne za predpokladu, že v momente zrušenia Stávky je zjavné, že stanovená lehota nebude dodržaná.“ Zhoda so settlement_tiers.py _BOOKS["FortunaSK"] = ("Fortuna", "D+1").
- **Onset §14.1:** „V prípade, že sa Udalosť **rozohrá najneskôr do polnoci nasledujúceho dňa** termínu zverejneného kompetentným orgánom ponechá Fortuna Stávky v platnosti. V opačnom prípade budú Stávky na takúto Udalosť **vyhodnotené Kurzom 1.00** a bude vrátená hodnota Stávky.“ Výnimky: a) preteky/súťaže viac ako dvoch účastníkov a nešportové udalosti — čaká sa na Oficiálny výsledok, „ak sa tieto udalosti rozohrali/začali a to výhradne za predpokladu, že k vyhodnoteniu dôjde v lehote maximálne **šiestich mesiacov** od pôvodne zverejneného termínu“; b) „pre jednotlivé zápasy v **tenise a plážovom volejbale** platí: v prípade, že sa Udalosť rozohrá neskôr, ako v termíne zverejnenom kompetentným orgánom, **čaká sa na vyhodnotenie až do jej odohratia** a ukončenia Oficiálnym výsledkom.“
- **Prerušenie (completion) §14.2:** „Stávky na prerušenú Udalosť sú platné až do ukončenia Udalosti a zverejnenia Oficiálneho výsledku **s výnimkou situácie, kedy je Udalosť prerušená najneskôr do polnoci nasledujúceho dňa od posledného prerušenia**. V takomto prípade bude za Stávky na **nerozhodnuté Príležitosti vrátená hodnota Stávky** s výnimkou nasledujúcich prípadov: a) … preteky a súťaže viac ako dvoch účastníkov …, b) … nešportových Udalostí … kedy sa vždy čaká na Oficiálny výsledok, c) pre jednotlivé zápasy v **tenise** sa čaká na vyhodnotenie až do ich odohrania alebo zrušenia v priebehu turnaja.“
  - **Wording poznámka:** doslovné „prerušená najneskôr do polnoci nasledujúceho dňa od posledného prerušenia“ je gramaticky nejednoznačné (pravdepodobne myslené „neukončená/neobnovená do polnoci …“); citát je doslovný, výklad neodvodzujeme.
- **Ukončená bez vyhláseného výsledku §14.3:** „Fortuna ponechá Stávky v platnosti. Pokiaľ bude výsledok Udalosti vyhlásený **najneskôr do polnoci nasledujúceho dňa od termínu začatia Udalosti** zverejneného kompetentným orgánom …“ (výnimka: viactímové/nešportové — „kedy sa vždy čaká na Oficiálny výsledok“).
- **Skorší začiatok §14.4:** „zostávajú v platnosti iba Stávky uzatvorené **do skutočného začiatku** tejto Udalosti, a to vrátane Stávok, u ktorých bol využitý Cashout, Čiastočný Cashout alebo Zatvorenie Príležitosti. Tento postup neplatí pre Stávky LIVE.“
- §13.1 g): „Udalosť nebola oficiálne ukončená, resp. bola zrušená.“ → vrátenie.

## 3. Predčasné ukončenie (abandoned) — žiadny prah „65. minúta“

_Citácia: [§13.1 a)](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=24), [§14.12](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=27), [§13.1 g)](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=24)._

- **V HP sa nenachádza žiadny minutový prah** (prehľadané celé textové vydanie: „65“, „65. minúta“ — žiadny výskyt); hranica je kvalitatívna.
- §13.1 a): ak Udalosť s vopred stanovenou hracou dobou „príp. s iným vopred stanoveným kritériom (napr. **počet víťazných setov**) nebude odohraná, nebude ukončená oficiálnym výrokom o výsledku alebo bude **predčasne ukončená**, najmä z dôvodu nepredvídateľných okolností ako hmla, výpadok elektrickej energie, neprístojnosti divákov, **z dôvodu skreču alebo diskvalifikácie (a to výhradne v rámci zápasov v tenise, v stolnom tenise, v bedmintone a v plážovom volejbale)**. V tejto súvislosti sa rušia aj Stávky na Príležitosti s daným zápasom súvisiace (napr. **handicapy, presný výsledok**), v prípade, že predmetné Príležitosti už nie sú ukončené Oficiálnym výsledkom.“
- §14.12: „V prípade, že Udalosť nebude dohraná, budú vyhodnotené iba tie s touto Udalosťou súvisiace Príležitosti, ktorých výsledok je v okamihu predčasného ukončenia Udalosti **jednoznačne stanovený** s ohľadom na pravidlá daného športu.“
- Rozhodnuté vs. nerozhodnuté teda delí „jednoznačne stanovený“ (§14.12) a „už ukončené Oficiálnym výsledkom“ (§13.1 a)), nie časodohratia.

## 4. Opakovanie (replay)

_Citácia: [§13.1 r)](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=25)._

- Jediná explicitná „opakovacia“ klauzula je pre zvieracie dostihy — §13.1 r): „Ak rozhodne kompetentný orgán v priebehu zvieracieho dostihu o jeho zastavení, anulovaní a **opakovaní s iným štartovným poľom**, za všetky s ním súvisiace Stávky sa vráti hodnota Stávky.“
- **Pre tímové športy HP neobsahuje žiadnu replay/restart klauzulu** (prehľadané: opakov-, reštart, znovu, náhradný — mimo §13.1 r) nič). Odložený/dohrávaný zápas spadá pod hodiny §13.1 f)/§14.1–14.2. **Medzera.**

## 5. Rozhodnuté/nerozhodnuté totals a handicapy; push

_Citácia: [§13.1 j)](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=25), [§13.2](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=25), [§14.14](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=27), [§13.1 k), n)](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=25)._

- §13.1 j): „Pri Stávkach na celkový počet gólov (alebo inej súvisiacej Udalosti) v danom časovom intervale sa neuskutočnia všetky zápasy v danom časovom intervale. V prípade, ak výsledok neodohraného zápasu nemôže mať vplyv na výsledok Udalosti, Fortuna vyhodnocuje Tikety a vypláca Výhry.“
- §13.2: „Vyššie uvedený postup sa týka SOLO stávok. Za AKO stávku sa vracia Stávka, ak nastala jedna zo situácií v bode 13.1. tohto HP **pri všetkých Príležitostiach** v nej obsiahnutých. Príležitosti, ktoré by v prípade SOLO stávky viedli k vráteniu Stávky, budú v prípade AKO Stávok **vyhodnotené Kurzom 1.00**.“
- §14.14 (handicap): „Oficiálny výsledok pre „handicapy“ sa stanovuje tak, že sa **náskok uvedený v zadaní pripočítava k výsledku dosiahnutému na ihrisku vo vopred stanovenej hracej dobe**.“
- **Push na linke (totals/handicap → kurz 1.00) v HP explicitne NEUPRAVENÝ** — výraz „push“ sa v HP nevyskytuje; ázijský handicap sa v HP nevyskytuje. Súvisiace explicitné klauzuly: §13.1 k): „Pri Stávkach na **víťaza zápasu do rozhodnutia** v prípade, že po jeho ukončení je stav **nerozhodný**.“ → vrátenie; §13.1 n): „Pri športových Udalostiach (na lepšieho z dvojice účastníkov alebo tímov), v prípade, že sú súťažiaci **vyradení v rovnakej fáze súťaže alebo sa umiestnia na rovnakom mieste a zároveň nebol v ponuke Príležitostí na túto Udalosť vypísaný Kurz na remízu**.“ → vrátenie.

## 6. Venue (dejisko)

_Citácia: [§13.1 c)](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=24), [§14.8](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=27), [§11.4](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=21)._

- §13.1 c): „Bude **chybne určený domáci** (t. j. výhodu domáceho prostredia mal tím uvedený v záhlaví stávkovej Udalosti ako hosťujúci). V tomto prípade bude vrátená Stávka **bez ohľadu na výsledok**. Toto ustanovenie sa nevzťahuje na Stávky na zápas na **neutrálnej pôde**, turnajové zápasy, na tabuľkové umiestnenie, na Stávky na Udalosti dlhodobého charakteru a na prípady, kedy dôjde k dobrovoľnému (alebo kompetentným orgánom nariadenému) výberu súperovho alebo iného ihriska ako miesta konania zápasu.“
- §14.8: „V prípade akejkoľvek **zmeny kurtu** (vonkajší kurt za halu alebo opačne) **alebo povrchu** (pred alebo počas zápasu) **zostávajú všetky Stávky v platnosti**.“
- §11.4: Fortuna „nie je povinná Hráčom poskytovať doplnkové informácie o Udalostiach (napr. informácie o **neutrálnom ihrisku**, zraneniach hráčov, uzatvorení hľadiska a pod.).“
- **Všeobecná klauzula „zmena dejiska → refund“ neexistuje**; existuje len chyba v označení domáceho tímu (§13.1 c)).

## 7. Void 1.00

_Citácia: [§14.1](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=26), [§13.2](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=25), [§9.1 b)](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=18), [§15.6 c), §15.8](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=29), [Dodatok 000741/2026 bod 7](https://casino.ifortuna.sk/novinky/herny-plan-tablet)._

- §14.1: nesplnenie onset kotvy → „vyhodnotené Kurzom 1.00 a bude vrátená hodnota Stávky“.
- §13.2: v AKO sa vracajúca Príležitosť vyhodnotí „Kurzom 1.00“ (citát v sekcii 5).
- §9.1 b) (AKO, podporujúce sa Príležitosti): „bude pri výpočte Výhry započítaný len prvý Kurz v poradí, všetky ostatné podporujúce sa stávkové Príležitosti budú vyhodnotené **Kurzom 1,0**.“
- §15.6 c) (Safebet 90+): „**90+: Vyhodnotenie stávkovej Udalosti s kurzom 1.00 ak sa výsledok futbalového zápasu zmení počas nadstaveného času**.“ (označenie Safebet podľa §15.8: „bude v kurzovej ponuke vopred vhodným spôsobom označená ako Safebet (napr. ako „Safebet 2+“ alebo len „2+“, „Safebet 90+“ a pod.).“)
- Dodatok 000741/2026 bod 7 (nové §11.12–11.13, čiastočný Cashout): zostávajúca časť stávky „zostáva naďalej v platnosti a bude vyhodnotená v súlade s týmto HP … Ak zostávajúca časť stávky bude obsahovať Príležitosť, ktorá bude v súlade s týmto HP vyhodnotená s Kurzom 1.00, bude Vyhodnotenie tejto zostávajúcej časti stávky túto skutočnosť zohľadňovať.“

## 8. Tenis — skreč/retirement: §13.1 a) vs. §14.6

_Citácia: [§13.1 a)](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=24), [§14.6](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=26), [§14.1 b), §14.2 c)](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=26), [§14.15](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=27)._

- §13.1 a) (citát v sekcii 3): skreč/diskvalifikácia ako dôvod predčasného ukončenia → **vrátenie**, a to „výhradne v rámci zápasov v tenise, v stolnom tenise, v bedmintone a v plážovom volejbale“.
- §14.6: „**Odstúpenie alebo diskvalifikácia** vypísaného súťažiaceho Udalosti pri uskutočnenej alebo rozohranej Udalosti **robí Stávku na víťaza zápasu, víťazstvo alebo umiestnenie takéhoto súťažiaceho prehrávajúcou**. Naopak Stávky na prehru v zápase, Stávky proti víťazstvu alebo Stávky na neumiestnenie takéhoto súťažiaceho budú považované za **vyhrávajúce**. V tejto súvislosti budú súčasne vyhodnotené všetky rozhodnuté Príležitosti. Pri **neúčasti** vypísaného súťažiaceho pri uskutočnenej alebo rozohranej Udalosti bude za Stávky na víťazstvo alebo umiestnenie takéhoto súťažiaceho **vrátená hodnota Stávky**.“
- **Napätie/konflikt:** pre tenisový zápas ukončený skrečom po začatí §13.1 a) hovorí o vrátení a §14.6 o prehre odstupujúceho; HP explicitne **nerozlišuje prednosť** týchto ustanovení. Repo to eviduje ako predpoklad fortuna_retirement (surebet/settlement_rules.py: „herný plán Fortuny pri skreči v tenise uvádza vrátenie (13.1.a) aj prehru odstupujúceho (14.6)“). Víťaza tohto konfliktu neodvodzujeme.
- Ďalšie tenisové klauzuly: §14.1 b) a výnimka v §13.1 f) (tenis + plážový volejbal mimo D+1 — čaká sa do odohrania); §14.2 c) (tenis — čaká sa „až do ich odohrania alebo zrušenia v priebehu turnaja“); §14.15: „Pre Vyhodnotenie Stávok na tenisové Príležitosti sa **tiebreak alebo super tiebreak počíta ako jeden game**. **Super tiebreak sa zároveň počíta ako jeden set.** Ak sa v prípade nerozhodného stavu na sety hrá namiesto rozhodujúceho setu super tiebreak, počíta sa tento super tiebreak ako jeden set.“

## 9. Futbal

_Citácia: [§8 I.a, b, d)](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=16), [§15.2](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=28), [§14.16–14.18](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=27), [§14.19](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=28), [§13.1 s)](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=25), [§15.6 c)](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=29)._

- §8 I.b: trojcestné Udalosti — „napríklad **futbalové a hokejové** stretnutia - „výhra“, „remíza“, „prehra“ a pod“; §8 I.a: dvojcestné „napríklad tenisové stretnutia, postup v súťaži, Stávky „kto lepší)“.
- §15.2 (RT default): „Pri Udalosti s vopred stanovenou hracou dobou, pokiaľ bola riadne odohraná v základnej stanovenej hracej dobe a pokiaľ bola riadne ukončená, je za Oficiálny výsledok považovaný ten, ktorý bol dosiahnutý na ihrisku v základnej hracej dobe stanovenej rozhodcom alebo časomierou, **teda nie výsledok konečný, dosiahnutý po predĺžení alebo penaltovom rozstreli a pod.** Pokiaľ je Udalosť … riadne ukončená a potom je **kontumovaná, platí konečný výsledok dosiahnutý na ihrisku, nie výsledok kontumovaný**.“
- §14.18 (časové intervaly): „interval „medzi 46. a 60. minútou“ sa počíta od času 45:00 do času 59:59. Čas 60:00 je už prvou sekundou ďalšieho intervalu. Vo futbale sa interval „medzi 31. a 45. minútou“ počíta od času 30:00 do času 45:00 **vrátane nastaveného času 1. polčasu** a obdobne interval „medzi 76. a 90. minútou“ počíta od času 75:00 do času 90:00 **vrátane nastaveného času 2. polčasu**.“
- §14.16: „Pre Vyhodnotenie strelca gólov v zápase sa **nepočítajú ako vyhrávajúce vlastné góly**.“ §14.17: pri „Padne gól hlavou v zápase“ sa nepočítajú „vlastné góly strelené hlavou“.
- §14.19: prvé striedanie/karty — vyhrávajúca Príležitosť „Obaja naraz“ „ak dôjde k striedaniu oboch tímov v jednom prerušení hry“.
- §13.1 s) (wincasty): ak „je jedna z častí Príležitosti už pri uzatvorenej Stávke rozhodnutá. Napr. hráč dá gól, ale za strelca je označený oficiálne až následne; v takomto prípade sa zrušia všetky Stávky na túto Príležitosť, ktoré boli uzatvorené od okamihu strelenia takéhoto gólu.“
- §15.6 c) 90+ (citát v sekcii 7).
- **btts** („oba tímy dajú gól“): výraz sa v HP **nevyskytuje**. **double chance** (1X/X2/„dvojitá šanca“): žiadny výskyt. **dnb:** pomenovaná len ako typ Udalosti v §8 I.d — „Stávku na **zápas bez remízy**“ — **vyhodnocovacie pravidlo pre remízu v HP chýba** (či remíza → vrátenie/kurz 1.00, HP nehovorí).

## 10. Ľadový hokej

_Citácia: [§8 I.b](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=16), [§15.2](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=28), [§14.19](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=28), [§13.1 k)](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=25)._

- §8 I.b: hokej uvedený ako príklad **trojcestnej** Udalosti (výhra/remíza/prehra) — h2h vrátane remízy v riadnom čase.
- §15.2: predĺženie a „penaltový rozstrel“ sa do Oficiálneho výsledku **nezapočítavajú** (default RT); pojem „nájazdy“/shootout sa v HP **nevyskytuje**.
- §14.19: „… alebo v **ľadovom hokeji** pre príležitosti kto bude skôr vylúčený, pokiaľ sú vylúčení v rovnakom čase.“
- §13.1 k): „víťaz zápasu **do rozhodnutia**“ pri nerozhodnom stave po ukončení → vrátenie.
- OT inklúzia len ak je výslovne v záhlaví trhu (§14.11/§15.3); **hokejovo-špecifická OT klauzula v HP chýba**.

## 11. Basketbal

- Slovo „**basketbal**“ sa v celom texte HP **nevyskytuje vôbec** — žiadna športovo-špecifická klauzula (OT, štvrťiny, 2-way remíza, body).
- Platí všeobecné: §15.2 (RT default), §14.11 („v zápase“ = len základná hracia doba), §15.3 (iný formát len ak vopred Fortunou uvedený). „**Vrátane predĺženia**“ sa v HP nevyskytuje; v repo mapovaniach (settlement_tiers.py) je to text z **názvov trhov v kolekcii** („Počet bodov (vrátane predĺženia)“), nie z HP.
- **2-way h2h pri konečnej remíze bez OT:** HP explicitne neupravuje. §13.1 n) sa týka „vyradenia v rovnakej fáze súťaže alebo rovnakého miesta“ bez kurzu na remízu — či pokrýva aj remízu v jednotlivom basketbalovom zápase, HP nehovorí. Repo klíč „Fortuna nápoveda 401“ (komentár v settlement_tiers.py: „Basketbal 2-way: chýba pravidlo pri konečnej remíze bez OT“) **nebolo možné overiť** — napoveda.ifortuna.sk je JS chatbot bez statického obsahu. **Medzera.**
- **pts_ah/push:** jediná klauzula je §14.14 (definícia handicapu, citát v sekcii 5); push/half-win ázijské vyhodnotenie v HP **chýba**.

## 12. Hádzaná

- Slovo „**hádzaná**“ sa v HP **nevyskytuje** — žiadna špecifická klauzula; platia všeobecné §15.2/§14.11/§14.12. (Repo mapovanie Fortuna hádzaných trhov na rt_* v settlement_tiers.py je interpretácia kolekcie, nie text HP.)

## 13. Volejbal

_Citácia: [§13.1 a), f)](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=24), [§14.1 b)](https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6#page=26)._

- Explicitne len **plážový volejbal**: §13.1 a) (skreč/diskvalifikácia → vrátenie aj pre plážový volejbal), §14.1 b) (čaká sa do odohrania), §13.1 f) výnimka (mimo D+1).
- **Halový volejbal sa v HP nevyskytuje** → všeobecné pravidlá vrátane D+1 podľa §13.1 f).
- **Golden set / rozhodujúci set:** v HP žiadna klauzula (výraz „golden“ bez výskytu); §13.1 a) pozná „vopred stanoveným kritériom (napr. **počet víťazných setov**)“ len ako príklad vopred stanoveného kritéria. Setové h2h (set 1/2/3) v HP neupravené. **Medzera.**

## 14. Dodatok 000741/2026 — čo mení v §13–15

_Citácia: [https://casino.ifortuna.sk/novinky/herny-plan-tablet](https://casino.ifortuna.sk/novinky/herny-plan-tablet) — sekcia „Herný plán kurzových stávok v herniach, prevádzkach a v internetovej herni sa mení a dopĺňa nasledovne:“._

- Bod 10: „V bode 13.1. sa za písm. s) vkladajú nové písm. **t)** a písm. **u)**“: t) potvrdená manipulácia priebehu alebo výsledku Udalosti vo vzťahu k Stávke uzatvorenej osobou, ktorú IBIA identifikovala ako osobu disponujúcu informáciami súvisiacimi s touto manipuláciou, alebo osobou preukázateľne prepojenou → „Stávka sa vyhlasuje za neplatnú a Hráčovi sa vracia hodnota Vkladu“; u) „Ak bude minimálne 1 z Príležitostí zo Stávky BetBuilder neplatná či považovaná za zrušenú. V takom prípade sa **celá Stávka BetBuilder zruší** a Hráčovi sa Stávka vráti.“
- Body 1–9, 11–12: §1.3 (definícia IBIA), §3.1.4 (registračné/AML údaje), §11.12–11.13 (čiastočný Cashout), §11.17 (IBIA pozastavenie príjmu stávok „najviac však po dobu 6 mesiacov od dátumu konania Udalosti“), §17.5–17.6 (pozastavenie/odpočítanie už pripísanej Výhry pri podozrení z manipulácie).
- Bod II: „**Ostatné ustanovenia herného plánu ostávajú nezmenené.**“ → **§14 a §15 platia v znení PDF z 03. 01. 2026 aj po 20. 10. 2026**; §13.1 je len rozšírený o písm. t)/u).

## 15. Rozdiel voči R9 (14. 12. 2026)

R9 uvádza rovnaký základný plán. Záver vychádza z aktuálnych citácií vyššie a [dodatku](https://casino.ifortuna.sk/novinky/herny-plan-tablet), nie zo staršej analýzy.
- **Dodatok 000741/2026 existoval už pri čítaní R9.** Z raw HTML oficiálnej stránky (fetch 23. 12. 2026): „Číslo rozhodnutia o schválení dodatku k hernému plánu: 000741/2026 · Dátum schválenia dodatku k hernému plánu: 14. 10. 2026 · Dátum účinnosti dodatku k hernému plánu: 20. 10. 2026“ — účinný **20. 10. 2026, t. j. pred čítaním R9 (14. 12. 2026)**. R9 ho vo Fortuna zázname neeviduje (grep „dodatok“ v R9 súboroch nájde len všeobecné varovanie settlement.md riadok 11 a dodatky TIPOS/PERIX) — presne riziko, ktoré R9 sám pomenoval („dátum účinnosti nájdeného dokumentu nie je potvrdenie, že nikdy nevyšiel ďalší dodatok“).
- **Dopad na §14/§15 citácie, od ktorých závisia komentáre settlement_tiers.py a R9: žiadny.** Dodatok (12 bodov) mení §1.3, §3.1.4, §11, §13.1 (aditívne písm. t)/u) za písm. s)) a §17.5–17.6; bod II: „Ostatné ustanovenia herného plánu ostávajú nezmenené.“ → §14.1, §14.2, §14.11, §14.14, §15.2 platia v konsolidovanom znení (HP 03.01.2026 + Dodatok 20.10.2026) nezmenené. Jediný delta v §13–15 voči R9: §13.1 navyše písm. **t)** (neplatnosť stávky pri potvrdenej manipulácii s prepojením na IBIA) a **u)** (zrušenie celého BetBuildera pri min. 1 neplatnej Príležitosti).
- **VP delta:** R9 videl VP „Účinnosť od: 30.12.2024“; aktuálna oficiálna stránka uvádza VP „Účinnosť od: 16.11.2026“ (VP znovu vydané po R9). Precedencia HP > VP (def 1.3 bod 39) sa nemení; na HP citácie bez vplyvu.
- **Nápoveda 401/383/3430:** R9 cituje z vyhľadávacieho indexu, lebo priamy fetch vracia len Next.js shell (rovnaký limit aj tu; telá článkov som nezávisle neoveril). Indexové citáty R9 k basketbalovému OT („body z predĺženia sa započítajú… neznamená to však, že predĺženie musí nastať“) sú **druhotné a mnou neoverené** — táto evidencia sa o ne neopiera.
- **Hash stránky:** opakovaný fetch 23. 12. 2026 dáva iný SHA-256 (a2c46a6ed2594a7c5fe90aae2d04d693616280c8df78fe9723d413d6e4f0d332 vs 67e988577462325453d547bce86017de0ad6b0368b51294331ecaf9b3f7968d1 pri prvom fetchi) — stránka vkladá dynamické tokeny; rozhodujúce reťazce (000741/2026, 14. 10. 2026, 20. 10. 2026) sú v oboch fetchoch zhodné.

## Kľúčové rozdiely a medzery (R38 porovnanie)

- **D+1 kotva** (polnoc nasledujúceho dňa) pre odklad (§13.1 f), §14.1) aj prerušenie (§14.2) — tenis a plážový volejbal majú výnimku (čaká sa do odohrania); viactímové/nešportové až 6 mesiacov (§14.1 a)).
- **RT default explicitný** (§15.2) vrátane vylúčenia predĺženia a penaltového rozstrelu; kontumácia po riadnom ukončení nemení výsledok na ihrisku; OT len ak v záhlaví (§14.11/§15.3).
- **Žiadny minutový prah pre abandoned** (žiadne „65‘“); rozhoduje „jednoznačne stanovený“ (§14.12).
- **Tenis:** konflikt §13.1 a) (vrátenie pri skreči) vs. §14.6 (prehra odstupujúceho) — HP prednosť nerozlišuje (repo: predpoklad fortuna_retirement).
- **Chýbajúce klauzuly v HP:** basketbal a hádzaná sa v texte nevyskytujú vôbec; halový volejbal, golden set, btts, double chance, dnb vyhodnotenie, push na linke, ázijský handicap, nájazdy/shootout, replay tímových športov — explicitne neupravené. Trhovo-špecifické pravidlá môžu byť len v záhlaví trhu/na webe (§9.1 záver, §15.9) — mimo tohto PDF.
- **Venue:** len chyba označenia domáceho (§13.1 c)); zmena kurtu/povrchu necháva stávky platiť (§14.8).
- **Napoveda články** (napr. 401) neoveriteľné bez JS — prípadné doplňujúce pravidlá mimo HP táto evidencia nezachytáva.

## Konzistencia s repo

- surebet/settlement_rules.py RULEBOOKS["Fortuna"]: 000884/2025, účinnosť 2026-01-03, URL zhodná s prideleným zdrojom; poznámky „15.2 oficiálny výsledok = základná hracia doba; 14.11 ‚v zápase‘; 14.14 handicap; 14.15 tiebreak = 1 gem“ a postponement „do polnoci nasledujúceho dňa (13.1.f, 14.1, 14.2)“ — potvrdené doslovnými citátmi vyššie.
- surebet/settlement_tiers.py _BOOKS["FortunaSK"] = ("Fortuna", "D+1") — potvrdené §13.1 f)/§14.1/§14.2.
- ASSUMPTIONS["fortuna_retirement"] — potvrdená existencia oboch klauzúl §13.1 a) a §14.6; konflikt nerušíme.
