# Tipsport SK — HP 000697/2025: §14.1 (12h kotva), známe výsledky, reštart vs. opakovanie, Oficiálny výsledok

Evidencia pre R38 astra-settlement. Stiahnuté a overené 23. 12. 2026. Ide o verejný oficiálny herný plán; žiadne osobné údaje, účty ani živé kurzy.

## Zdroj, verzia, hash

- **Dokument:** HERNÝ PLÁN prevádzkovateľa TIPSPORT SK, a.s. pre prevádzkovanie hazardnej hry „kurzové stávky v herniach, prevádzkach a v internetovej herni“.
- **Číslo rozhodnutia:** 000697/2025 · **schválený:** 25. 11. 2025 · **účinný:** 28. 11. 2025 · 32 strán PDF.
- **URL (indexovaný zdroj, zhodný s citáciou v docs/SETTLEMENT_COVERAGE_LEDGER.md):**
  https://minshara.tipsport.org/datafiles/herny-plan-kurzove-stavky-tssk-final-28112025-sk-1764280411.pdf
- **SHA-256 stiahnutého PDF:** `7d75cd04373b6a8f3738b2d23362ef3241c837ce499ca47b4eeab82463db334e` (460,3 KiB, PDF 1.7, textová vrstva OK; `pdftotext -layout`).
- **Proveniencia — čo sa nepodarilo overiť:** oficiálne stránky `https://www.tipsport.sk/herny-plan` a `https://www.tipsport.sk/napoveda/kategorie/407-herny-plan-pdf` vracajú HTTP 403 (Cloudflare bot protection) — rešpektované, obsah priamo z tipsport.sk neoverený. `https://home.tipsport.sk/doc_net/herni-plan-tipsport-net.pdf` je len starý sken z 31. 7. 2017 (24 strán, bez textovej vrstvy, sha256 `2c4714f07d3b1e39742c9502277f7e3b19a111b2c19c63dd7f16dc4c8b931b82`), nie aktuálna verzia. V indexe sa k 23. 12. 2026 nenašla novšia SK verzia než 28. 11. 2025 (staršie indexované: `...-zverejnene-20241213-sk-1734083512.pdf`, `...-final-20250701-sk-1751350645.pdf` účinná 1. 7. 2025).
- **Stránky PDF (pre #page= kotvy):** §13.1 s. 25–26 · §13.2 + §14.1–14.2 s. 27 · §14.2c)–§14.13 s. 28 · §14.14–§14.24 + §15.1 s. 29 · §15.2–§15.4 s. 30. (Pozn.: ledger cituje §15.2–4 s #page=28; presne je §14.12 na s. 28, §15.2–4 na s. 30.)
- Citáty §14.12 a §15.2 nižšie sa doslovne zhodujú s už overenými citátmi v SETTLEMENT_COVERAGE_LEDGER.md (R24) — konzistencia zdroja potvrdená.

## 1. §14.1 — 12h kotva odkladu začiatku (s. 27)
_Citácia: [HP Tipsport SK 000697/2025 §14.1](https://minshara.tipsport.org/datafiles/herny-plan-kurzove-stavky-tssk-final-28112025-sk-1764280411.pdf#page=27), refund dôvod [§13.1 i)](https://minshara.tipsport.org/datafiles/herny-plan-kurzove-stavky-tssk-final-28112025-sk-1764280411.pdf#page=25)._

> „14.1. V prípade, že sa Udalosť rozohrá najneskôr do 12 hodín od termínu zverejneného kompetentným orgánom ponechá Tipsport stávky v platnosti. V opačnom prípade budú stávky na takúto Udalosť vyhodnotené kurzom 1.00 a bude vrátená hodnota Stávky."

Výnimky z 12h pravidla (doslovne):
- **a)** viactímové preteky/súťaže a nešportové udalosti: „sa čaká na Oficiálny výsledok ak sa tieto udalosti rozohrali/začali najneskôr do **30 dní** od termínu zverejneného kompetentným orgánom."
- **b)** jednotlivé zápasy v **tenise a plážovom volejbale**: „v prípade, že sa Udalosť rozohrá neskôr, ako v termíne zverejnenom kompetentným orgánom, čaká sa na vyhodnotenie až do jej odohratia a ukončenia Oficiálnym výsledkom (musí ísť o zápas rovnakého kola alebo rovnakú fázu turnaja) alebo zrušenie v priebehu trvania turnaja."

Súvisiaci dôvod vrátenia **§13.1 i)** (s. 25): „Ak sa Udalosť koná o viac ako 12 hodín neskôr po termíne zverejnenom kompetentným orgánom s ohľadom na postup podľa bodu 14.1. tohto HP. V prípade zápasov a súťaží pre viac ako dvoch účastníkov a nešportových udalostí odložených o viac ako 30 dní."

Kľúčové vlastnosti kotvy:
- Spúšťačom je **rozohratie (onset)**, nie dohratie; hodiny sa počítajú od „termínu zverejneného **kompetentným orgánom**“ (nie od termínu uvedeného Tipsportom v ponuke).
- Dôsledok: kurz **1.00** + vrátenie hodnoty; pri AKU podľa §13.2 sa dotknutá Príležitosť vyhodnotí kurzom 1.00 (AKU sa vracia len ak všetky jej Príležitosti spadnú pod §13.1).
- **§14.5** (s. 28) rieši opačný smer: ak sa Udalosť uskutoční **skôr** ako v zverejnenom termíne, platia len stávky uzatvorené do skutočného začiatku (neplatí pre LIVE).

## 2. Prerušenie a hodiny — onset vs. completion (§14.2, §14.3)
_Citácia: [HP Tipsport SK 000697/2025 §14.2](https://minshara.tipsport.org/datafiles/herny-plan-kurzove-stavky-tssk-final-28112025-sk-1764280411.pdf#page=27), [§14.3](https://minshara.tipsport.org/datafiles/herny-plan-kurzove-stavky-tssk-final-28112025-sk-1764280411.pdf#page=28)._

Tipsport má **tri samostatné časové kotvy**, nie jednu:

- **§14.2 (s. 27) — prerušenie, 48 h:** „Stávky na prerušenú Udalosť sú platné až do ukončenia Udalosti a zverejnenia Oficiálneho výsledku s výnimkou situácie, kedy je Udalosť prerušená na viac ako **48 hodín od posledného prerušenia**. V takomto prípade bude za stávky na nerozhodnuté Príležitosti vrátená hodnota Stávky“ — výnimky z výnimky: a) viactímové súťaže, b) nešportové udalosti (vždy sa čaká na Oficiálny výsledok), c) jednotlivé tenisové zápasy (čaká sa do odohrania alebo zrušenia v priebehu turnaja).
- **§14.3 (s. 28) — ukončená Udalosť bez vyhláseného výsledku, 12 h:** „Tipsport ponechá stávky v platnosti, pokiaľ bude Výsledok Udalosti vyhlásený najneskôr do **12 hodín od termínu začatia Udalosti** zverejneného kompetentným orgánom“ — výnimka: viactímové/nešportové, kde sa vždy čaká. (Druhá 12h kotva, ale meraná od termínu **začatia** pre **vyhlásenie výsledku** — iný clock než §14.1.)
- **§14.1 — 12 h na rozohratie** + **30 dní** pre viactímové/nešportové (§14.1 a).

## 3. Nedohranie / predčasné ukončenie (abandoned) — rozhodnuté vs. nerozhodnuté
_Citácia: [HP Tipsport SK 000697/2025 §13.1 a), j), b)–e)](https://minshara.tipsport.org/datafiles/herny-plan-kurzove-stavky-tssk-final-28112025-sk-1764280411.pdf#page=25), [§14.13](https://minshara.tipsport.org/datafiles/herny-plan-kurzove-stavky-tssk-final-28112025-sk-1764280411.pdf#page=28)._

- **§13.1 a)** (s. 25): ak Udalosť s vopred stanovenou hracou dobou „nebude odohraná, nebude ukončená oficiálnym výrokom o výsledku alebo bude predčasne ukončená, najmä z dôvodu nepredvídateľných okolností ako hmla, výpadok elektrickej energie, neprístojnosti divákov, alebo z dôvodu **skreču, okrem diskvalifikácie**. V tejto súvislosti sa rušia aj stávky na Príležitosti s daným zápasom súvisiace (napr. handicapy, presný výsledok), v prípade, že predmetné Príležitosti už nie sú ukončené Oficiálnym výsledkom."
- **§14.13** (s. 28): „V prípade, že Udalosť nebude dohraná, budú Oficiálnym výsledkom vyhodnotené iba tie s touto Udalosťou súvisiace Príležitosti, ktorých výsledok je v okamihu predčasného ukončenia Udalosti **jednoznačne stanovený** s ohľadom na pravidlá daného športu."
- **§13.1 j)** (s. 25): „Udalosť nebola oficiálne ukončená, resp. bola zrušená.“ → vrátenie.
- **Žiadny časový prah (napr. „65. minúta“) v HP neexistuje** — hranica je kvalitatívna („jednoznačne stanovený“). Rozhodnuté Príležitosti sa vyhodnotia, nerozhodnuté sa vracajú (§13.1 a).
- **Zmena formátu — §13.1 b) až d)** (s. 25): iný formát ako v zadaní (všeobecne; futbal iný ako 2×45/2×40; hokej iný ako 3×20) → „zrušia sa **všetky** stávky v rámci Udalosti, **vrátane rozhodnutých**“. **§13.1 e)**: diskvalifikácia v priebehu → súvisiace Príležitosti sa vracajú, ak už nie sú ukončené Oficiálnym výsledkom.

## 4. Reštart vs. opakovanie (replay)
_Citácia: [HP Tipsport SK 000697/2025 §13.1 y), s)](https://minshara.tipsport.org/datafiles/herny-plan-kurzove-stavky-tssk-final-28112025-sk-1764280411.pdf#page=26), [§14.9](https://minshara.tipsport.org/datafiles/herny-plan-kurzove-stavky-tssk-final-28112025-sk-1764280411.pdf#page=28)._

- **Jediná explicitná „opakovacia“ klauzula je pre zvieracie dostihy — §13.1 y)** (s. 26): „Ak rozhodne kompetentný orgán v priebehu zvieracieho dostihu o jeho zastavení, anulovaní a **opakovaní s iným štartovným poľom**, za všetky s ním súvisiace stávky sa vráti hodnota Stávky."
- **Baseball — §13.1 s)** (s. 26): nerozhodnuté Príležitosti prerušeného zápasu sa vracajú, „pokiaľ aspoň jeden z tímov začal iný zápas skôr ako je prerušený zápas **znovu začatý**“; odložený zápas sa vracia podľa §14.1, „ak zápas nebude začatý v kalendárnom dni pôvodne zverejneného termínu, pričom rozhodujúci je čas v mieste konania. Toto ustanovenie sa nevzťahuje na zápasy play-off.“
- **Pre tímové športy (futbal, hokej, basketbal, hádzaná, volejbal) HP neobsahuje žiadnu explicitnú klauzulu o reštarte/opakovaní zápasu** (prehľadané: reštart/restart/opakovan/repriz/znovu/náhradný/odložený/presun/dejisko — mimo vyššie uvedeného nič). Prerušenie rieši len §14.2 (48 h) a §13.1 a)/j). **Medzera:** chýba explicitné pravidlo pre prípad, že sa zápas dohrá/zopakuje v inom termíne alebo na inom mieste.
- **§14.9** (s. 28): „V prípade akejkoľvek zmeny kurtu (vonkajší kurt za halu alebo opačne) alebo povrchu (pred alebo počas zápasu) zostávajú všetky Stávky v platnosti."

## 5. Dejisko (venue)
_Citácia: [HP Tipsport SK 000697/2025 §13.1 f)](https://minshara.tipsport.org/datafiles/herny-plan-kurzove-stavky-tssk-final-28112025-sk-1764280411.pdf#page=25)._

- **§13.1 f)** (s. 25): „Bude chybne určený domáci (t. j. výhodu domáceho prostredia mal tím uvedený v záhlaví stávkovej Udalosti ako hosťujúci). V tomto prípade bude vrátená Stávka bez ohľadu na výsledok. Toto ustanovenie sa nevzťahuje na stávky na zápas na neutrálnej pôde, turnajové zápasy, na tabuľkové umiestnenie, na stávky na Udalosti dlhodobého charakteru a na prípady, kedy dôjde k dobrovoľnému (alebo kompetentným orgánom nariadenému) výberu súperovho alebo iného ihriska ako miesta konania zápasu."
- **Všeobecná klauzula „zmena dejiska → refund“ v HP NEEXISTUJE**; existuje len chyba v označení domáceho tímu. **§11.4** (s. ~21): Tipsport „nie je povinný Hráčom poskytovať doplnkové informácie o Udalostiach (napr. informácie o neutrálnom ihrisku…)“.

## 6. Známe výsledky (known outcomes)
_Citácia: [HP Tipsport SK 000697/2025 §13.1 k), l)](https://minshara.tipsport.org/datafiles/herny-plan-kurzove-stavky-tssk-final-28112025-sk-1764280411.pdf#page=25), [§13.1 z)](https://minshara.tipsport.org/datafiles/herny-plan-kurzove-stavky-tssk-final-28112025-sk-1764280411.pdf#page=26)._

- **Zákonná definícia** (Všeobecná časť, s. 3): „Výsledok okolnosti alebo udalosti, ktorá určuje výsledok hazardnej hry, **nesmie byť vopred nikomu známy** a nesmie byť nikým ovplyvniteľný…“ — podmienka hazardnej hry, nie stávkové pravidlo.
- **§13.1 k)** (s. 25): „Ak je stávka uzatvorená evidentne **po odohranom zápase**, respektíve v jeho priebehu (okrem Stávok LIVE).“ → vrátenie.
- **§13.1 l)** (s. 25): LIVE stávka „na Príležitosť, ktorá bola v dobe uzatvorenia tejto stávky už **preukázateľne rozhodnutá** alebo bola chybne zadaná Tipsportom“ → vrátenie.
- **§13.1 z)** (s. 26, wincasty): ak „je jedna z častí Príležitosti už pri uzatvorenej stávke rozhodnutá… sa zrušia všetky stávky na túto Príležitosť, ktoré boli uzatvorené od okamihu“ rozhodnutia.
- Doplnkovo: Cashout / Zatvorenie Príležitosti využité v čase, keď „už mohlo byť známe, že stávka na takúto Príležitosť je nevýherná“, Tipsport následne zruší (body 12.x).
- **Všeobecná klauzula „stávky na Udalosť s vopred známym výsledkom sa rušia“ v HP NIE JE** — len vyššie uvedené konkrétne prípady.

## 7. Oficiálny výsledok — §15 (s. 29–30)
_Citácia: [HP Tipsport SK 000697/2025 §15.1](https://minshara.tipsport.org/datafiles/herny-plan-kurzove-stavky-tssk-final-28112025-sk-1764280411.pdf#page=29), [§15.2–15.4](https://minshara.tipsport.org/datafiles/herny-plan-kurzove-stavky-tssk-final-28112025-sk-1764280411.pdf#page=30)._

- **§15.1** (s. 29): „Oficiálne výsledky budú zverejňované v Internetovej aplikácii, prípadne tiež na výsledkových listinách v jednotlivých Pobočkách. V prípade, že bude zistené, že zverejnený Oficiálny výsledok je chybný (napr. technická chyba, ľudský faktor), bude bezodkladne zverejnený správny výsledok a vykonaná zodpovedajúca úprava Vyhodnotenia dotknutých stávok."
- **§15.2** (s. 30): „Pri Udalosti s vopred stanovenou hracou dobou, pokiaľ bola riadne odohraná v základnej stanovenej hracej dobe a pokiaľ bola riadne ukončená, je za Oficiálny výsledok považovaný ten, ktorý bol dosiahnutý na ihrisku v základnej hracej dobe stanovenej rozhodcom alebo časomierou, **teda nie výsledok konečný, dosiahnutý po predĺžení alebo penaltovom rozstrele** a pod. Pokiaľ je Udalosť… riadne ukončená a potom je **kontumovaná, platí konečný výsledok dosiahnutý na ihrisku, nie výsledok kontumovaný**. Vopred stanovenou hracou dobou (bez predĺženia) sa v prípade futbalu rozumie 2 x 45 min. alebo 2 x 40 min. a v prípade hokeja 3 x 20 min.“
- **§15.3** (s. 30): po **24 h** od Vyhodnotenia sa pri viactímových súťažiach, celkových štatistikách/umiestneniach, boxe/MMA a nešportových Udalostiach „nebude… brať ohľad na dodatočné zmeny výsledkov (napr. odobranie medailí, dopingové kontroly, penalizácia a pod.)“.
- **§15.4** (s. 30): pri skrátení/ukončení Udalosti (F1, plochá dráha, skoky na lyžiach, Davis Cup) „platí dosiahnutý výsledok aj celkové poradie tak, ako ho určil kompetentný orgán“; výnimka, ak zmena parametrov odporuje formátu v zadaní → §13.1 b).
- Súvisiace: **§14.12** (s. 28) „v zápase“ = iba základná hracia doba; **§14.15** handicapy = náskok pripočítaný „k výsledku dosiahnutému na ihrisku vo vopred stanovenej hracej dobe“; **§14.16** tenis: tiebreak/super tiebreak = 1 game, super tiebreak zároveň 1 set; **§14.4** postup do ďalšej fázy (futbal, hokej, basketbal, hádzaná, volejbal, florbal, futsal, baseball) podľa Oficiálneho výsledku dosiahnutého na ihrisku.

## 8. Tenis — odstúpenie (retirement) vs. skreč
_Citácia: [HP Tipsport SK 000697/2025 §14.7](https://minshara.tipsport.org/datafiles/herny-plan-kurzove-stavky-tssk-final-28112025-sk-1764280411.pdf#page=28), [§13.1 a)](https://minshara.tipsport.org/datafiles/herny-plan-kurzove-stavky-tssk-final-28112025-sk-1764280411.pdf#page=25)._

- **§14.7** (s. 28): „Odstúpenie alebo diskvalifikácia vypísaného súťažiaceho Udalosti pri uskutočnenej alebo rozohranej Udalosti robí stávku na víťaza zápasu, víťazstvo alebo umiestnenie takéhoto súťažiaceho **prehrávajúcou**. Naopak stávky na prehru v zápase, stávky proti víťazstvu alebo stávky na neumiestnenie takéhoto súťažiaceho budú považované za vyhrávajúce. V tejto súvislosti budú súčasne vyhodnotené všetky rozhodnuté Príležitosti. Pri **neúčasti** vypísaného súťažiaceho… bude za stávky na víťazstvo alebo umiestnenie takéhoto súťažiaceho **vrátená hodnota stávky**."
- **§13.1 a)** pritom uvádza predčasné ukončenie „z dôvodu **skreču**, okrem diskvalifikácie“ ako dôvod na vrátenie stávok.
- **Napätie, ktoré HP explicitne nerieši:** §13.1 a) (skreč → vrátenie) vs. §14.7 (odstúpenie pri rozohranej Udalosti → stávka na odstupujúceho prehráva). Vzájomný vzťah/prednosť týchto dvoch ustanovení pre tenis HP doslovne neupravuje — obe citované vyššie, bez inferencie zhody.

## 9. Void 1.00 a AKU — §13.2 (s. 27)
_Citácia: [HP Tipsport SK 000697/2025 §13.2](https://minshara.tipsport.org/datafiles/herny-plan-kurzove-stavky-tssk-final-28112025-sk-1764280411.pdf#page=27)._

> „Vyššie uvedený postup sa týka Sólo stávok. Za AKU stávku sa vracia Stávka, ak nastala jedna zo situácií v bode 13.1. tohto HP pri **všetkých** Príležitostiach v nej obsiahnutých. Príležitosti, ktoré by v prípade Sólo stávky viedli k vráteniu Stávky, budú v prípade AKU stávok vyhodnotené **kurzom 1.00**."

## 10. Kľúčové body pre porovnanie s PERIX (MonacoBetSK, HP PERIX čl. 7.1, 12 h)
_PERIX strana v repo: `surebet/bookmakers/monacobet/INTEGRATION.md:51-57` (HP PERIX ÚRHH 2026 + dod. č. 2; čl. 2.1.8 ods. 2, čl. 7 bod 3, čl. 7.1 bod 1 (xii), (xv); priame PDF na info.monacobet.sk) a ledger citácie `_C_PERIX_*`. PERIX dokumentácia výslovne dokladá len význam trhov, **nie** zhodu pravidiel pri predčasnom ukončení s iným prevádzkovateľom (relevantné sú čl. 6 a 7.1) — porovnanie preto rámcuj cez body 3–8 nižšie (restart/replay, známe výsledky, dejisko, Oficiálny výsledok), nie cez zhodu 12 h okien._

Repo kontext: `surebet/settlement_tiers.py:32-47` (_BOOKS: TipsportSK = ('Tipsport','12h'), MonacoBetSK = ('PERIX','12h')) a SETTLEMENT_COVERAGE_LEDGER.md §4 — zhoda jednej hranice 12 h **nepostačuje** na `postponement='verified'`.

1. **Kotva:** Tipsport §14.1 meria 12 h od „termínu zverejneného kompetentným orgánom“ a spúšťa sa **rozohratím**; dôsledok kurz 1.00 + vrátenie. Treba porovnať s presným znením PERIX čl. 7.1 (od koho termínu, od akého okamihu, aký dôsledok).
2. **Výnimky z 12 h:** Tipsport má 30 dní (viactímové/nešportové, §14.1 a) a tenis + plážový volejbal (čaká sa do odohratia v rovnakom kole/fáze alebo zrušenia v turnaji, §14.1 b). Ak PERIX také výnimky nemá, 12 h nie je ekvivalentných.
3. **Ďalšie hodiny:** Tipsport má navyše 48 h prerušenie (§14.2) a 12 h na vyhlásenie výsledku po ukončení (§14.3) — samostatné clocky, ktoré PERIX môže mať inak.
4. **Reštart/replay:** Tipsport pre tímové športy **nemá žiadnu explicitnú klauzulu** (len dostihy §13.1 y), baseball §13.1 s)). Ak PERIX má explicitné replay/restart pravidlo, je to zásadný rozdiel.
5. **Známy výsledok:** Tipsport nemá všeobecnú klauzulu; len §13.1 k), l), z) (+ zákonná definícia).
6. **Oficiálny výsledok:** §15.2 = základná hracia doba bez predĺženia/penált; kontumácia po riadnom dohraní výsledok nemení; §15.3 24 h imunita voči dodatočným zmenám len pre vymenované typy Udalostí.
7. **Dejisko:** len §13.1 f) (chyba domáceho); zmena kurtu/povrchu §14.9 = stávky platné; všeobecná klauzula zmeny dejiska chýba.
8. **Nedohranie:** §14.13 „jednoznačne stanovený“ — žiadny časový prah; rozhodnuté sa vyhodnotia, nerozhodnuté vracajú; zmena formátu §13.1 b)–d) ruší aj rozhodnuté.

## Repo cross-referencie

- `surebet/settlement_tiers.py:32-47` — `_BOOKS` postponement okná (TipsportSK 12 h podľa §14.1).
- `docs/SETTLEMENT_COVERAGE_LEDGER.md` §4 (tabuľka postponement okien) a R24 (citáty §14.12, §15.2–4 — zhodné s týmto dokumentom).
- Negatívum ledgeru: `Tipsport_remaining_unproven` (93 párov) — mimo výsledku riadneho času a doložených futbalových totalít ostáva väčšina trhov neoverená; tento dokument dopĺňa dôkazy len pre os odklad/prerušenie/oficiálny výsledok, nie pre jednotlivé trhy.
