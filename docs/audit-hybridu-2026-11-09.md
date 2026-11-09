# Kontrola hybridu Fortuna/Tipsport – 9. 11. 2026

Kontrola vetvy `codex/hybrid-fortuna-tipsport`. Opravy nie sú nasadené na server ani v main.
Rozšírenie pre túto revíziu: **1.16.1**. Hybrid ostáva predvolene vypnutý.

## Opravené chyby

- **Oneskorený upload vyzeral čerstvo.** Rozšírenie teraz prenesie čas zachytenia cez content aj background.
  Server ho zachová a odlíši od času prijatia. Staršie opakovanie nesmie prepísať novšiu snímku,
  ani cez alternatívnu URL Tipsportu. Zápis chráni zámok a atómová výmena súboru.
  Neplatné časy, čas viac než 60 s v budúcnosti a snímky staršie než 10 min sa odmietnu.
  Menší rozdiel hodín sa ohraničí časom prijatia. Starší klient bez času ostáva kompatibilný, preto
  úplná ochrana potrebuje aktualizáciu servera aj rozšírenia, s primerane zosúladenými hodinami.
- **Uzavretý zápas PulseScore mohol zostať v cache pri chybe ďalšej strany.** Už pozorované uzavretie,
  prechod do live alebo mimo horizont odstráni starú položku aj pri neúplnom kole. Zmena sa publikuje
  priebežne hneď pri odstránení. Pri chybe siete sa ostatné, nepozorované záznamy zachovajú ako doteraz.
- **Jeden chybný záznam mohol prerušiť dávku.** PulseScore spracúva chybné riadky oddelene;
  poškodená/prázdna stránka s ďalším stránkovaním nevyčerpáva zvyšný rozpočet. Tipsport ignoruje
  neplatnú cenu jednotlivého výberu a zachová ostatné platné výbery.
- **Novší uzamknutý trh Fortuny mohol dostať späť starý otvorený detail.** Rovnaké ID trhu berie len
  najnovšiu snímku aj pri uzavretí. Parser rešpektuje príznaky uzamknutia a `displayType` výberov.
  Živá kontrolná vzorka mala 680 výberov OPEN; uzamknuté stavy overujú regresné vstupy, nie pozorované
  živé uzavretie počas tejto kontroly.
- **Duplicitný starý kurz mohol skresliť vek PulseScore.** Pred výberom zdroja zostane najnovší platný
  kurz pre daný výber, stávkovku a pôvod. Provider cache sa nemení.
- **Nekonečné, nečíselné alebo nulové ceny mohli poškodiť výpočet.** Hybrid a výpočet surebetu filtrujú
  neplatné ceny; jeden chybný kurz nesmie skryť platný surebet iných stávkoviek.
- **Súbeh uploadov pred načítaním nastavení.** Zámok sa nastaví pred asynchrónnym čítaním úložiska
  a uvoľní aj po jeho chybe. Neúspešné čítanie nezablokuje ďalší upload.
- **Čakajúci request mohol pokračovať po blokovaní 403/429.** Stav blokovania sa preverí znovu po
  čakaní na tempo. Nepridáva sa ďalšia požiadavka už čakajúca v rade.

## Zlepšenie pokrytia

Detailná slučka Fortuny uprednostňuje pomer veku detailu a jeho cieľového intervalu. Zachová prioritu
blízkych zápasov, ale dovolí postupovať aj za prvých 60 ID, ktoré sa inak pri pomalej slučke mohli
neustále dostávať dopredu. Limity tempa a veľkosti dávok ostávajú. Nejde o meranie zrýchlenia v produkcii.
Celý predchádzajúci experiment 1.14.0 sa týmto nepreberá.

## Overenie

- 37 Python testov: `python -m unittest surebet.test_audit surebet.test_hybrid surebet.test_horizon surebet.test_fortuna_pulsescore`.
  Zahŕňa 10 nových regresií tejto kontroly. Počiatočné reprodukcie pred opravou odhalili konkrétne zlyhania.
- Pôvodná sada: `python -m surebet.tests`.
- Demo: `python -m surebet.main --demo --once` – 4 udalosti, 4 surebety, výpis do konzoly bez Telegramu.
- Rozšírenie: `extension/test-audit.mjs`, `extension/test-hybrid.mjs`, `extension/test-horizon.mjs`.
  Spustené cez Node runtime nástroja. Testy používajú izolované VM a simulované odpovede/úložisko;
  nekontaktujú stávkovky a test prenosu nemeria skutočnú kompresiu ani sieť.

Testy prešli. Táto kontrola nepridávala requesty PulseScore a nemenila živý server, nastavenia ani Chrome.
Predchádzajúce živé overenie Tipsportu je opísané v dokumente hybridu. Celý nový hybrid vrátane
plánovania na serveri a doručenia do Telegramu stále potrebuje skúšobnú prevádzku po schválení nasadenia.
Výsledok nie je záruka nulového počtu chýb ani potvrdenie vyššej rýchlosti v produkcii.
