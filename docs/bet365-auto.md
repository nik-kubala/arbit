# Bet365 automat 1.19.0

Základ main 97caa1f; obsahuje aj opravu obnovovania detailu 1.18.2. Iba futbalový PREMATCH, hlavné 1/X/2 a podporované góly x.5, hlavný a alternatívny ázijský handicap ±x.5. Bez rohov, polčasov, delených/celých čiar, ostatných športov a LIVE.

Scanner zapisuje cez existujúci `/api/ingest-wanted` plán verzie 2: iba ID, mená, čas, podporované staré PS trhy. Bez nových PulseScore požiadaviek. Horizont max. 168 h, najviac 500 cieľov. Čerstvé PS trhy do 120 s nevyvolajú návštevu. Prednosť majú takmer surebety a zápasy s druhou stávkovkou; každá štvrtá dokončená návšteva uprednostní najdlhšie nenavštívené ciele proti hladovaniu vzdialených zápasov.

## Ovládanie

V popupe existujúceho rozšírenia **Spustiť Bet365 / Stop Bet365**. Server musí mať `BET365_CHROME_HYBRID=1`, platný token a aktívny scanner. Jedno vlastné neminimalizované okno s jednou kartou; ostatné ručne otvorené karty automat neprepína. Spustenie vyžaduje čerstvý plán do 30 s a zapnutý zber.

Na stránke zotrvá najmenej 4 s. Podľa starých PS trhov prejde hlavný detail a/alebo kartu Ázijské stávky. Alternatívny AH rozbalí iba kliknutím na nadpis trhu. Každá navigácia urobí skutočný reload. Nikdy nekliká na kurz, tiket, účet ani vklad. Cieľové URL tvorí z číselného ID na pevnej overenej doméne; žiadne ľubovoľné URL z plánu.

Nezmenené ceny zo starého DOM sa neomladzujú. Nové pozorovanie vzniká až v novom dokumente alebo zmenou celého trhu. Najnovšie snímky hlavnej a ázijskej sekcie sa kombinujú, každá s vlastnými časmi; prázdna nová snímka ruší starú v tej istej sekcii. PS prednosť, 120 s čerstvosť, presné ID, dátum a konzervatívne mená zostávajú zachované. Nepridávajú sa trhy, ktoré PS vôbec nemá.

Stop, vypnutie zberu, zatvorenie alebo ručná zmena vlastnej karty automat zastaví. Starý plán pozastaví navigáciu. Po reštarte rozšírenia treba znova stlačiť Spustiť. Blokácia/CAPTCHA alebo neznáma stránka s timeoutom automat zastaví, bez retry/obchádzania. Čitateľný detail s nezhodnými menami/dátumom sa vynechá a počíta osobitne; ochrany párovania sa neznižujú.

## Kapacita a dôkazy

Navštívené zápasy v popupe nie sú počet platných kurzov. Panel ukazuje skutočne použité Chrome trhy a čerstvé zachytené zápasy. Veľká ponuka sa nestihne celá obnoviť do 120 s jednou kartou; rýchlosť závisí od načítania stránok a počtu sekcií. Čerstvosť sa preto nesľubuje celej ponuke.

Offline testy pokrývajú poradie stránok, vlastníctvo karty/generáciu, ID/mená/dátum, čerstvosť plánu, ručný zásah, Stop, blokáciu, zatvorenie a plánovanie budúcich starých PS trhov. Reálne overenie sa zaznamená zvlášť po nasadení.

## Zoznamy zápasov 1.21.0 (10. 11. 2026, vetva `feature/bet365-samostatny`)

Príčina: 10. 11. PulseScore vracal pre Bet365 62 % chýb 429 -> plán automatu bol prázdny (0 cieľov) a Chrome nič nezbieral.
Automat bol len doplnok PulseScore. Teraz vie zbierať aj sám:

- **Zoznamy (1/X/2):** automat otvára prehľady „Upcoming Matches“ podľa oblasti
  (`#/AC/B1/C1/D1002/G40/J<kód>/Q1/F^<obdobie>/`; J99 top ligy, J1 UK, J3 UEFA, J8 Španielsko, J15 Francúzsko,
  J5 reprezentácie, J17 Európa, J13 zvyšok sveta, J12 Amerika) a stránky jednej ligy (`#/AC/B1/C1/D1002/E<číslo>/G40/`).
  Číta ligu, mená, čas a tri kurzy. ID zápasu v zozname nie je – server zápas páruje podľa mien a času ako každú inú stávkovku.
  Nastavenie `BET365_CHROME_LISTS` (panel), `BET365_LIST_SEC` (180 s), `BET365_LIST_MAX_AGE_SEC` (300 s).
- **Obmedzenie – zbalené ligy:** prehľad oblasti má otvorených len prvých 5 líg. Rozbaľovanie ďalších skriptom Bet365
  po pár kliknutiach celý zoznam zhodí (ochrana proti nadmerným požiadavkám, overené naživo). NEobchádzať, nerozbaľovať.
  Úplné pokrytie ligy dá jej vlastná stránka (E-číslo z adresy) – pridať do `BET365_CHROME_LISTS`.
- **Obdobie:** `F^2002` bolo 10. 11. „Midweek“. Bez F alebo s vymysleným číslom je stránka „už nie je k dispozícii“.
  Ak sa cez víkend kód zmení, automat zoznam vynechá (stav „nie je dostupný (iné obdobie?)“) – zmeniť `BET365_LIST_PERIOD`.
- **Čas zápasu:** z nápisu („Ut 18:45“, alebo riadok dátumu „Ut 10 nov“ + „19:00“), čas Bratislava. Iba hodina bez dňa:
  riadky ligy idú za sebou, skok späť = ďalší deň.
- **Jeden zdroj na trh:** keď má 1/X/2 aj PulseScore, čerstvý PS (≤ 120 s) má prednosť, inak novší z dvojice. Nikdy podľa vyššej ceny.
- **Detail bez PulseScore** (`BET365_CHROME_STANDALONE=1`): keď PS zápas Bet365 vôbec nemá, detail z Chrome smie doplniť
  1/X/2, góly a AH, ak sedia obe mená (rovnaké strany) a presný dátum a čas. Pri zápase, ktorý PS pozná, platí pôvodné pravidlo.
- **Zapamätané ID** (`ingest/bet365_known.json`): ID zápasov z kurzov, ktoré raz prišli; pri výpadku PS z nich server robí ciele detailov.
- Zoznam nikdy nezastaví automat (okrem blokácie/CAPTCHA – tá zastaví vždy, bez obchádzania).

Testy: `python -m unittest surebet.test_bet365_lists surebet.test_bet365_chrome`, `node extension/test-bet365-dom.mjs`,
`node extension/test-bet365-runner.mjs`. Naživo overené len čítanie stránky (36/36 riadkov UK, 9/9 Európa); celý reťazec
Chrome → server → tip ešte nie.
