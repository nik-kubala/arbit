# Nike SK (N I K É, spol. s r.o.) — HP 000836/2026: účinnosť, §14/§15 čas, hokej OT/SO, void výnimky

Evidencia pre R38 astra-settlement. Stiahnuté a overené 23. 12. 2026. Ide o verejný oficiálny herný plán; žiadne osobné údaje, účty ani živé kurzy.

## Zdroj, verzia, hash

- **Dokument:** HERNÝ PLÁN prevádzkovateľa N I K É, spol. s r.o. pre hazardnú hru „kurzové stávky v herniach, prevádzkach a v internetovej herni“.
- **Rozhodnutie ÚRHH č. 000836/2026** · **schválený:** 18. 11. 2026 · **účinný od:** 01. 12. 2026 · 43 strán PDF (údaje z titulnej strany, s. 1).
- **URL (indexovaný oficiálny zdroj):** stránka Niké „Herný plán pre kurzové stávky“ — https://www.nike.sk/clanky/declaration-sportbook (prečítaná 23. 12. 2026) odkazuje priamo na PDF:
  https://prod-static.nike.sk/nike/cms_uploads/7cf15d42_herny_plan_nike_2026.pdf
  (zhodná URL je citovaná aj v docs/SETTLEMENT_COVERAGE_LEDGER.md:45).
- **SHA-256 stiahnutého PDF:** `1193ce68a3379660743c5ec8c19f61d6401af7d15f2b53b35b17ce026b528520` (647 153 B, PDF 1.7, 43 strán, textová vrstva OK; `pdftotext -layout`). HTTP hlavičky pri stiahnutí 23. 12. 2026: `last-modified: Mon, 23 Nov 2026 16:31:28 GMT`, `etag: "6b046a60-9dff1"`, `content-length: 647153`.
- **Proveniencia — čo sa nepodarilo overiť:** samostatný dokument rozhodnutia ÚRHH 000836/2026 sa na urhh.sk verejne nenašiel (registre úradu evidujú licencie, nie schvaľovanie herných plánov); číslo a dátumy rozhodnutia sú doložené titulnou stranou samotného HP a §1.4 bod 1 (s. 10): „Herný plán je v plnom znení schválený Úradom pre reguláciu hazardných hier a je záväzný pre právny vzťah medzi Hráčmi a NIKÉ.“ Predchádzajúci HP účinný od 01. 07. 2025 (v repo citovaný ako „HP-KS 1.7.2025“) už nie je verejne dostupný — priame porovnanie starého a nového znenia §14/§15 z verejných zdrojov nie je možné; číslovanie repo citovaných článkov (§8.2.1–2, §14.1–14.3, §14 bod 10, §15.1) sa v 000836/2026 zhoduje (overené v sekcii 9).
- **Stránky PDF (pre #page= kotvy):** titul s. 1 · §1.4 s. 10 · §7 bod 10 s. 19 · §8.2.1–8.2.3 s. 20 · §8.2.4–8.2.5 s. 21 · §8.2.6–8.2.7 s. 21–22 · §13.1–13.2 s. 32 · §13.3 + §14 bod 1–5 s. 33 · §14 bod 6–15 s. 34 · §14 bod 16–19 s. 35 · §14.1 s. 36–37 · §14.2 + §14.3 s. 37–38 · §14.4 s. 38 · §14.5–14.7 s. 39 · §15 + §15.1 s. 40–41 · §15.2 + §16 s. 41.

## 1. Účinnosť rozhodnutia ÚRHH 000836/2026

- Titulná strana (s. 1), doslovne: „Číslo rozhodnutia, ktorým bol schválený Herný plán: **000836/2026** · Dátum schválenia herného plánu: **18.11.2026** · Dátum účinnosti herného plánu: **01.12.2026**.“
- §7 bod 10 (s. 19) — zrušenie predchádzajúceho HP: „Dňom nadobudnutia účinnosti tohto Herného plánu sa ruší platnosť a účinnosť ‚Herného plánu na prevádzkovanie kurzových stávok v herni, v prevádzkach a v internetovej herni‘ spoločnosti NIKÉ, ktorý bol účinný od 01.07.2025 vrátane všetkých jeho dodatkov.“
- **Záver:** k 23. 12. 2026 je účinná verzia **000836/2026** (účinnosť 01. 12. 2026; oficiálna stránka nike.sk odkazuje práve toto PDF). Repo citácie tvaru „ÚRHH 000836/2026 / HP-KS 1.7.2025“ (surebet/settlement_tiers.py:59,63,75) miešajú nové rozhodnutie so starým HP — samotné „HP-KS 1.7.2025“ je od 01. 12. 2026 zrušené (§7 bod 10).

## 2. §15 — Oficiálny výsledok: základná hracia doba a override

- **§15.1 bod 1 (s. 40–41)** — kľúčový citát: „…je za Oficiálny výsledok považovaný ten, ktorý bol dosiahnutý na ihrisku v **základnej hracej dobe stanovenej rozhodcom alebo časomierou, teda nie výsledok konečný, dosiahnutý po predĺžení alebo penaltovom rozstrele** a pod. Vopred stanovenou hracou dobou (bez predĺženia) sa v prípade futbalu rozumie 2 x 45 min. alebo 2 x 40 min. a v prípade hokeja 3 x 20 min (v zmysle článku 14.1 bod 2…). Za vopred stanovenú hraciu dobu sa ďalej považuje aj situácia, kedy Niké pri konkrétnej Stávkovej udalosti vopred uvedie iný hrací formát. Pri Stávkovej udalosti **bez vopred stanovenej hracej doby** je za Oficiálny výsledok považovaný ten, ktorý bol dosiahnutý na ihrisku po dosiahnutí predpísaného zisku bodov, setov a pod. **Za uplynutie hracej doby vo futbale sa považuje aj ukončenie Stávkovej udalosti rozhodcom**, pokiaľ bol dosiahnutý výsledok vyhlásený ako konečný.“
- **§15.1 bod 2 (s. 41)** — override mechanizmus: „Ak nie je v podmienkach Stávkovej príležitosti iná formulácia, pre vyhodnotenie tipov sa použije výsledok určený podľa predchádzajúceho bodu.“
- §15.1 bod 3 (s. 41): baseball — Oficiálny výsledok zahŕňa predĺženie aj skrátenie (min. 5 zmien, resp. 4,5 pri vedení domácich).
- **§14 bod 6 (s. 34)** — OT/SO labely (rozhodujúce pre hokej): „Pri Stávkových príležitostiach označených **‚do rozhodnutia‘** platí, že do Vyhodnotenia tipu sa počítajú góly a body dosiahnuté v riadnom hracom čase, v predĺžení **a víťazný gól v rozstrele alebo v nájazdoch**. Pri Stávkových príležitostiach označených **‚vrátane predĺženia‘** sa do Vyhodnotenia tipov počítajú góly a body dosiahnuté v riadnom hracom čase a v prípadnom predĺžení.“
  - **Hokej:** default (bez labelu) = 3×20 min bez OT/SO (§15.1 bod 1); „vrátane predĺženia“ = RT + OT, **bez** nájazdov; „do rozhodnutia“ = RT + OT **+ víťazný nájazd/rozstrel**. Rozhodujúci nájazd sa počíta iba pri labeli „do rozhodnutia“ — explicitné znenie, nie inferencia.

## 3. §14.1 — čas: 24h okno (onset vs. completion), formáty, abandoned, replay

- **§14.1 bod 1 (s. 36)** — 24h okno: „Tip je vyhodnotený ako vrátený v prípade neuskutočnenia zvolenej Stávkovej udalosti, resp. v prípade nedohrania Stávkovej udalosti so stanoveným riadnym hracím časom. **Ak sa však Stávková udalosť uskutoční alebo dohrá maximálne do 24 hodín**, je Tip riadne vyhodnotený za predpokladu, že ešte nedošlo zo strany NIKÉ k jeho vyhodnoteniu vrátením.“
  - **Onset vs. completion:** text pripúšťa obe — „uskutoční **alebo** dohrá“ do 24 h (disjunktívne, nielen onset ako Tipsport §14.1).
  - **Kotva 24 h v HP explicitne NIE JE uvedená** (žiadne „od termínu…“; na rozdiel od Tipsport §14.1 „od termínu zverejneného kompetentným orgánom“). Neinferovať.
  - Ak Niké tip už vrátil, neskoršie odohratie ho neoživí („za predpokladu, že ešte nedošlo … k jeho vyhodnoteniu vrátením“).
  - **Výnimky:** a) turnajové športy „tenis, stolný tenis, bedminton, squash, snooker, šípky, bowls, plážový volejbal“ — Niké môže čakať do odohratia (rovnaké kolo/fáza turnaja) alebo zrušenia počas turnaja; b) tenisové dvojhry Davis Cup/Fed Cup — neodohranie úvodného hracieho dňa pre zmenu vyžrebovania → vrátenie, nečaká sa na ďalšie dni; c) exhibičné a charitatívne udalosti s neštandardným formátom/časom.
- **§14.1 bod 2 (s. 36)** — formát (čas): „Pri futbalových Stávkových udalostiach sú Stávky platné len v prípade, ak hrací formát … bol **2 x 45 minút alebo 2 x 40 minút**, alebo iný formát uvedený vo výpise Stávky. Pri hokejových … iba ak bol formát **3 x 20 minút**, alebo iný formát uvedený vo výpise Stávky. Uvedené formáty sú bez prípadného predĺženia. **Ak bude formát Stávkovej udalosti iný ako uvedený, všetky Tipy budú vyhodnotené ako vrátené.**“ → pri inom formáte sa rušia všetky tipy (aj už rozhodnuté) — explicitné.
- **Abandoned (napr. futbal predčasne ukončený v 65. minúte):** **žiadny minútový prah (65′) v HP neexistuje** (prehľadané „65“, „minút“ — zásahy len v číslovaní definícií). Štandardne padá pod §14.1 bod 1 (vrátenie, ak sa nedohraje do 24 h) a bod 3 nižšie; hranica je kvalitatívna, nie časová. **Nejednoznačnosť, ktorú HP explicitne nerieši:** §15.1 bod 1 (s. 40–41) uvádza „Za uplynutie hracej doby vo futbale sa považuje aj ukončenie Stávkovej udalosti rozhodcom, pokiaľ bol dosiahnutý výsledok vyhlásený ako konečný.“ — ak rozhodca zápas v 65. minúte ukončí a výsledok vyhlási za konečný, možno vetu čítať ako riadne ukončenie a vyhodnotiť tipy podľa stavu v 65. minúte namiesto vrátenia podľa §14.1 bod 1; vzťah tejto vety k §14.1 bod 1–2 (nedohranie, formát 2×45) HP doslovne neupravuje. Bez ďalšieho dôkazu netvrdiť ani „vždy sa vracia“, ani „vždy sa vyhodnotí“.
- **§14.1 bod 3 (s. 36)** — rozhodnuté vs. nerozhodnuté pri prerušení/nedohraní: tip na čiastkový výsledok (1. polčas, 1. set, 1. tretina, 1. kolo…) alebo moment je platný len ak sa daná časť riadne dohrala, alebo moment už nastal a nemôže dôjsť k zmene výsledku; „V prípade Tipov, ktoré v čase prerušenia a/alebo nedohrania (**skrečovania**) nie je možné jednoznačne vyhodnotiť (napr. **stávky na handicapy** alebo keď pri skreči v prvom sete nie je možné určiť, či by sa v zápase hrali dva alebo tri sety a pod.), je Tip vyhodnotený ako vrátený.“ Pri „kto lepšie“ sa stávka vyhodnotí, ak obaja účastníci stihli absolvovať výkon pred zrušením.
- **§14.1 bod 4 (s. 36)** — **REPLAY (explicitná klauzula existuje):** „V prípade, že sa prerušená Stávková udalosť nedohráva, ale **opakuje sa od začiatku**, všetky Vyhodnotenia tipov z prerušenej udalosti ostávajú v platnosti. Nevyhodnotené Tipy pôvodnej Stávkovej udalosti, ktorá sa nedohrala, sú vyhodnotené ako vrátené.“
- §14.1 bod 5 (s. 37): zmena pravidiel rozhodcom/riadiacou komisiou v priebehu → dosiahnutý výsledok platí (skrátenie pretekov, presun tenisového zápasu do haly); výnimka, ak zmena parametrov odporuje formátu uvedenému vo výpise Stávky → vrátenie.
- §14.1 bod 6–7 (s. 37): skrátený baseball — tipy na handicap vrátené; tipy na počet bodov len ak je možné jednoznačne určiť výhru/prehru.

## 4. Dejisko (venue) — §14 bod 1–3 (s. 33)

- **bod 1:** ak sa Stávková udalosť neuskutočnila tak, ako bolo uvedené vo výpise v Kurzovej ponuke → „všetky Tipy sú považované za neplatné a vyhodnotia sa ako vrátené“; tipy **ostávajú v platnosti** v prípadoch: a) „ak sa hralo na neutrálnej pôde“, b) „ak sa hralo na dopredu určenom mieste turnaja (Majstrovstvá Sveta, Európy a pod.)“, c) „ak prišlo k dobrovoľnému výberu miesta konania“, d) „ak riadiaci orgán alebo komisia súťaže určil súperove alebo iné ihrisko ako miesto konania (napr. rekonštrukcia domovského štadióna…)“.
- **bod 2:** zmena miesta konania alebo uzavretie domáceho ihriska „nemajú vplyv na Tipy na tabuľkové umiestnenie a postup“.
- **bod 3:** malá chyba v označení družstva/jednotlivca (La Coruňa–Le Coruňa, Hamilton–Hemilton) nemá vplyv, pokiaľ nemení podstatu tipu; inak tip neplatný/vrátený (Hamburg–Homburg).

## 5. Void 1.00 a vrátenie — §14 bod 9–11, §14.3, §13.2–13.3

- **§14 bod 9–11 (s. 34)** — DNB / „stávka bez…“: vylúčený výsledok sa vyhodnotí ako **výherný tip s kurzom 1,00, NIE ako vrátený**. Bod 10 (DNB), doslovne: „Tipy na Stávkovú príležitosť ‚Stávka bez remízy‘ sú v prípade remízy vyhodnotené ako výherné a Výherný kurz tipu je rovný 1,00.“ (bod 9 „bez domáceho“ pri výhre súpera 1; bod 11 „bez hosťa“ pri výhre súpera 2 — rovnaká konštrukcia.) Výplatne ekvivalentné vráteniu vkladu, ale **settling trieda = výherný@1,00**, nie „vrátený“.
- **§14.3 (s. 37–38)** — ázijský handicap/počet: parametre P/R (handicap) a H/S (počet) v bodoch 1 a 4; **push**: „ak R+P = 0, Tip je vyhodnotený ako výherný a Výherný kurz Tipu = 1“ (bod 2 c), analogicky S−H = 0 v bode 5 c); **štvrťové čiary**: R+P = +0,25 → kurz (1+K)/2; R+P = −0,25 → „výherný a Výherný kurz Tipu = 0,5“ (polovičná prehra settle-ovaná ako výhra@0,5); pre totals analogicky body 5–6. Pozn.: R je doslovne definovaný ako „**gólový** rozdiel“ — aplikácia na body (basketbal) v texte explicitne nie je.
- **Bežný (neázijský) handicap §8.2.5 bod 1 (s. 21):** fiktívny náskok sa pripočíta „k Oficiálnemu výsledku dosiahnutému v príslušnom podujatí“ — **push/void pri celom čísle NIE JE explicitne upravený** (medzera; ázijská varianta ho má v §14.3). Rovnako pri neázijských totals §8.2.3 chýba explicitný push pri celom čísle.
- **§13.2 (s. 32):** stávka sa vráti, ak sú všetky tipy na tikete vyhodnotené ako vrátené; Niké môže vrátiť stávku aj pri závažnej technickej chybe pri uzatváraní.
- **§13.3 (s. 33)** — vrátenie tipu: live tip technicky nerozhodnuteľný / uzavretý po preukázateľnom rozhodnutí / s kurzom nezodpovedajúcim reálnemu stavu (napr. padol gól) → vrátený; bod 4: „Tip sa vyhodnocuje ako vrátený aj v prípade, že nebolo možné určiť, či je výherný alebo nevýherný.“; bod 5: kurzy v pomere umožňujúcom istú výhru (surebet) → vrátený; bod 6: predzápasový tip uzavretý v priebehu udalosti → vrátený; bod 7: dôvodné podozrenie z manipulácie → tip neplatný/vrátený.

## 6. Tenis — retirement / skreč

- **§14 bod 5 (s. 33):** „Pre Vyhodnotenie stávok na tenisové Stávkové príležitosti sa tiebreak alebo supertiebreak počíta ako jeden gem. Supertiebreak sa zároveň počíta ako jeden set.“
- **§14 bod 18 (s. 35)** — turnajové fázy: hráč/tím, ktorý sa zúčastnil ľubovoľnej fázy turnaja → tipy riadne vyhodnotené; postúpil do fázy, ale do nej nenastúpil → tipy na túto a každú nasledujúcu fázu prijaté **po** ukončení pôsobenia → vrátené (prijaté pred → riadne vyhodnotené); bez akejkoľvek účasti → vrátené. (S príkladmi 1–2.)
- §14.1 bod 1 a) — tenis je v zozname turnajových športov, pri ktorých Niké môže čakať do odohratia/zrušenia turnaja; b) Davis Cup/Fed Cup výnimka (vyššie).
- §14.1 bod 3 — skreč v prvom sete (nemožnosť určiť 2 vs. 3 sety) → vrátenie.
- **Medzera:** explicitná klauzula „odstúpenie v priebehu zápasu = prehra odstupujúceho“ (ako Tipsport §14.7) v HP Niké **nie je** — mid-match retirement sa rieši len cez §14.1 bod 1/3 (nedohranie → vrátenie, ak sa nedohraje do 24 h; turnajová výnimka môže čakať). Walkover na jednotlivý zápas explicitne tiež nie je upravený (len turnajové fázy, bod 18). Zhodu s inými bookmakermi neinferovať.

## 7. Športová matica trhov — explicitné vs. chýbajúce v HP 000836/2026

| Trh / šport | Explicitné v HP | Chýba / nejednoznačné |
|---|---|---|
| h2h 3-way + double chance | §8.2.1 bod 1 (s. 20): 1/X/2, 1X, X2, 12 „pričom ak nie je uvedené inak“ | — |
| h2h 2-way | §8.2.1 bod 2 (s. 20): 1/2 „ak nie je uvedené inak“ | — |
| dnb | §14 bod 9–11 (s. 34): kurz 1,00 ako **výherný** | settling trieda ≠ „vrátený“ |
| totals (menej/viac) | §8.2.3 bod 1 (s. 20): „Počty gólov, bodov, rohov, kariet, a iných udalostí… ak nie je uvedené inak“; hodiny cez §15.1 bod 1–2 | push pri celom čísle pri neázijskom totale nie je explicitný |
| ázijské totals / AH | §14.3 bod 1–6 (s. 37–38): P/R, H/S, štvrťčiary, push@1 | R doslovne „gólový rozdiel“ (body nie sú menované) |
| team totals | §8.2.3 všeobecne („počty gólov, bodov…“) | tímové súčty menovite nezmieňované |
| btts | — | **žiadna klauzula v texte HP** (prehľadané: skóruj, oba tímy, obaja, gól v oboch — zásahy nesúvisia); podmienky trhu len na tikete |
| futbal — formát/čas | §14.1 bod 2, §15.1 bod 1: 2×45/2×40; záverečný hvizd rozhodcu = koniec hracej doby | prah 65′ neexistuje; vzťah hvizdu rozhodcu k §14.1 bod 1 nejednoznačný (sekcia 3) |
| hokej — OT/SO | §15.1 bod 1 (3×20 default), §14 bod 6 („vrátane predĺženia“ vs. „do rozhodnutia“ + víťazný nájazd), §8.2.4 bod 3 (s. 21: strelec + kanadské body v hokeji/florbale „vo vopred stanovenej hracej dobe alebo … vrátane predĺženia“) | — |
| basketbal — OT | §8.2.4 bod 4 (s. 21): hráčske štatistiky „vo vopred stanovenej hracej dobe **vrátane predĺženia**“ (explicitne S OT); tímové trhy default §15.1 bod 1 (základná doba), OT len cez label §14 bod 6 | formát (4×10/4×12) v HP nie je uvedený |
| hádzaná | — | **šport v HP menovite neexistuje** (grep „hádzan“ = 0 zásahov); len všeobecné pravidlá + „iný formát uvedený vo výpise Stávky“ (§14.1 bod 2 menuje len futbal a hokej) |
| volejbal | §15.1 bod 1 (udalosť bez stanovenej doby → predpísaný zisk bodov/setov); §14.1 bod 1 a) „plážový volejbal“ v turnajovom čakaní; čiastkové výsledky §8.2.2 bod 4 (set) + §14.1 bod 3 | **zlatý set v HP nie je** (repo: typy 228/229/4289/5492 neklasifikované — konzistentné); halový volejbal menovite nezmieňovaný |

Pozn. k docs/Nike/README.md:77 — „11 nových doložených pravidiel (Herný plán 000836/2026): futbal 168/169 (1H/2H BTTS), hokej 3184/4131/4132 (P1/P2/P3 BTTS), …“: v **texte HP** sa žiadna BTTS-špecifická klauzula nenašla; ak je doloženie viazané na HP, dôkaz musí pochádzať z ponuky/fixtures, nie z citovateľného článku HP. Overiť u hlavného agenta.

## 8. Zmena oficiálneho výsledku — §15.2 (s. 41)

- **bod 1:** ak sa zistí, že zverejnený Oficiálny výsledok je chybný (technická chyba, ľudský faktor), „bude bezodkladne zverejnený správny výsledok a vykonaná zodpovedajúca úprava Vyhodnotenia dotknutých stávok“ — **bez časového limitu** pre bežné zápasové trhy.
- **bod 2:** „Po uplynutí lehoty **24 hodín od prvého vyhodnotenia** Stávkových udalostí, ako sú napríklad: a) preteky a súťaže v športoch motorizmus, atletika, cyklistika, plávanie, vodný slalom a zimné športy…, b) celkové štatistiky a umiestnenia (futbalové ligy, majstrovstvá, olympijské hry…), c) nešportové Stávkové Udalosti…; **nebude** … braný ohľad na dodatočné zmeny výsledkov (napr. odobranie medailí, dopingové kontroly, penalizácia a podobne).“ → 24h imunita sa **nevzťahuje na bežné zápasové trhy**; je to completion-side clock (od prvého vyhodnotenia), odlišný od §14.1 24h okna.

## 9. Cross-check repo citácií (surebet/settlement_tiers.py) voči HP 000836/2026

| Repo citácia | Stav v 000836/2026 |
|---|---|
| `_BOOKS` NikeSK = („Nike“, „24h“) (riadky 31–41) | §14.1 bod 1 — OK; **kotva 24 h v HP nešpecifikovaná** (na rozdiel od Tipsportu) |
| `_C_NIKE_RT` „§8.2.1-2, §15.1“ (r. 58–60) | OK — doslovné znenie v sekcii 2 a 7 |
| `_C_NIKE_HC` „§14.3, §15.1“ (r. 62–64) | OK |
| `_C_NIKE_OT` / `_C_NIKE_OT_HC` „§15.1 výslovná OT ponuka“ (r. 66–72) | OK cez §15.1 bod 2 + labely §14 bod 6 |
| `_C_NIKE_DNB` „§14 bod 10 (remíza kurz 1,00), §15.1“ (r. 74–76) | OK doslovne; pozor: settling = **výherný@1,00**, nie vrátený |
| `_C_NIKE_SET` „§15.1 (bez predĺženia/zlatého setu…)“ (r. 78–80) | zlatý set v HP nie je → vylúčenie v repo je správne |
| `_C_NIKE_RANGE` „§14.2, §15.1 (celkový počet gólov v riadnom čase)“ (r. 148–150) | **DRIFT:** v 000836/2026 je §14.2 „Štatistické a hráčske Stávkové príležitosti“ (s. 37; bod 2: „do vyhodnotenia sa nerátajú strelené vlastné góly hráča. Tipy na góly a body hráča sú vyhodnotené ako vrátené iba ak hráč nezasiahne (nenastúpi) do zápasu“); klauzula „celkový počet gólov v riadnom čase“ v HP neexistuje — hodiny pre totals/range nesie §15.1 bod 1–2 + §8.2.3 + §14 bod 6. Citáciu upresniť. (Ledger:45–48 poznámka „Výnimka v §14.2 ods. 2 sa týka strelca“ sedí na nové §14.2 bod 2.) |

## 10. Kľúčové rozdiely a medzery pre R38 porovnanie

1. **24h okno §14.1 bod 1:** onset **alebo** completion do 24 h; kotva neudaná; už vrátený tip sa neoživí. (Tipsport: explicitná kotva „od termínu zverejneného kompetentným orgánom“, len onset.)
2. **Replay:** Niké **má** explicitnú klauzulu (§14.1 bod 4: vyhodnotené ostávajú, nevyhodnotené sa vracajú) — Tipsport pre tímové športy nemá.
3. **Formát:** iný formát ako vo výpise → **všetky** tipy vrátené (§14.1 bod 2), vrátane už rozhodnutých.
4. **Žiadny prah 65′**; rozhodnuté/nerozhodnuté sa posudzuje kvalitatívne (§14.1 bod 3); nejednoznačnosť voči §15.1 bod 1 (ukončenie rozhodcom s vyhláseným konečným výsledkom = uplynutie hracej doby) HP explicitne nerieši — pozri sekciu 3.
5. **Void 1.00:** DNB aj ázijský push sa settle-ujú ako **výherný kurz 1,00** (§14 bod 9–11, §14.3), nie ako „vrátený“ — pre payout ekvivalent, pre klasifikáciu rozdiel.
6. **Hokej:** rozhodujúci nájazd/rozstrel sa počíta len pri labeli „do rozhodnutia“ (§14 bod 6); default je 3×20 bez OT/SO (§15.1 bod 1).
7. **Chýba v HP:** BTTS klauzula, hádzaná (menovite), zlatý set, tenis retirement=prehra, push pri neázijských celých čiarach (handicap/totals), kotva 24h okna, formát basketbalu.
8. **§15.2:** 24h imunita voči dodatočným zmenám výsledku len pre vymenované kategórie (nie bežné zápasy); oprava chybného výsledku inak bez limitu (§15.2 bod 1).
9. **Tenis:** supertiebreak = 1 gem **a** 1 set (§14 bod 5) — explicitné pre Niké, ale cross-book rovnosť s TIPOS/Fortuna tým nie je dokázaná (repo exclusion platí naďalej).

## Repo cross-referencie

- `surebet/settlement_tiers.py:31-41` (`_BOOKS`), `:58-80` (`_C_NIKE_RT/HC/OT/OT_HC/DNB/SET`), `:148-150` (`_C_NIKE_RANGE`).
- `docs/SETTLEMENT_COVERAGE_LEDGER.md:45-48` (citát §15.1 + poznámka k §14.2 ods. 2), `:99-104` (tabuľka citácií _C_NIKE_*).
- `docs/Nike/README.md:77` (11 pravidiel viazaných na „Herný plán 000836/2026“ — BTTS/DNB typy; BTTS klauzula v texte HP sa nenašla, pozri sekciu 7).
- Extrakcia `pdftotext -layout`; v repozitári sú iba citácie, nie PDF.
