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
