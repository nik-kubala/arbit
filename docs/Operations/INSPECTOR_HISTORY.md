# Inspector: čítanie histórie aktívnej dráhy

Pri obnove kariet `ArbSearch.state()` načíta z jedného pohľadu SQLite aj staršie
výskyty naprieč behmi. Štatistiky návratov hľadá podľa `group_key`, životný cyklus
podľa `key`. Obe čítania rozlišujú producenta a dráhu. Veľa výskytov toho istého
kľúča v tej istej dráhe zostáva nákladných.

**Prvé otvorenie archívu.** Inspector aj Scanner používajú `ArbHistory`. Prvý
proces s novým kódom vytvorí chýbajúce indexy `episodes_group_producer_lane`
a `episodes_key_producer_lane`. Vytvorenie potrebuje miesto na disku vrátane WAL
a počas zápisu môže zdržať ďalšieho zapisovateľa. Pred nasadením over voľné
miesto, zálohu a čas prvého otvorenia na izolovanej kópii. Čas a veľkosť závisia
od počtu epizód a dĺžky kľúčov. Ďalšie otvorenia indexy znova nebudujú.

Na prvé otvorenie naplánuj okno bez súbežných zápisov. SQLite vytvára každý
index samostatne. Pri obsadenom zámku čaká inicializácia podľa `timeout`
(najmenej 5 s) a môže zlyhať s `SQLITE_BUSY`. Ak sa stihol vytvoriť len jeden
index, po uvoľnení zámku ďalšie otvorenie doplní druhý. Stav over cez
`PRAGMA index_list(episodes)`.

**Meranie bez siete.** S nainštalovanými závislosťami spusti v prázdnom dočasnom
adresári s `PYTHONPATH` nastaveným na koreň projektu:

```sh
python -m tools.benchmarks.bench_active_context --episodes 16000 --cards 20 --repeats 21
```

Pre staršiu verziu nastav `PYTHONPATH` na jej koreň a spusti rovnaký skript
absolútnou cestou z novej verzie. Použi rovnaký Python, SQLite a parametre.

Meranie vytvorí dočasnú databázu s umelými epizódami Inspectora a Scannera (3 : 1)
a pridá aktuálne karty. Uvádza prvé čítanie po otvorení, medián a p95 ďalších
čítaní. `context` je súčasť `state+JSON`. Bez zdrojov v Hube meranie nezahŕňa
kontrolu natívnych kurzov, prenos HTTP ani vykreslenie. Pri porovnaní rovnakých
vstupov skontroluj aj odtlačok výsledného kontextu.

**Návrat.** Starší kód funguje aj s oboma indexmi. Na úplné vrátenie nákladov
zápisu ich možno po návrate všetkých používateľov archívu na pôvodný kód
odstrániť pri schválenej údržbe pomocou `DROP INDEX IF EXISTS` pre každý z nich.
Stránky zostanú SQLite na ďalšie použitie. Súbor histórie aj zálohy zachovaj.
