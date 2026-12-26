# Inspector: čítanie histórie aktívnej dráhy

Pri obnove kariet `ArbSearch.state()` načíta z jedného pohľadu SQLite aj staršie
výskyty naprieč behmi. Štatistiky návratov hľadá podľa `group_key`, životný cyklus
podľa `key`. Obe čítania rozlišujú producenta a dráhu. Veľa výskytov toho istého
kľúča v tej istej dráhe zostáva nákladných.

**Nový archív.** `ArbHistory` vytvorí indexy `episodes_key_producer_lane`
a `episodes_group_producer_lane` iba v prázdnej schéme pri dostupnej diskovej
rezerve. Existujúci archív vrátane prázdnej tabuľky alebo čiastočnej inštalácie
sa pri štarte o tieto indexy nedopĺňa. **Bez údržby existujúca databáza
nezíska plné zrýchlenie.**

## Jednorazová údržba existujúceho archívu

1. Najprv vyskúšaj postup na izolovanej kópii. Potrebuješ aktuálny archív
   `ArbHistory` vo WAL. Za `ARCHÍV` dosaď konkrétnu cestu, za `REZERVA`
   najvyššiu nastavenú rezervu všetkých zapisovateľov v MiB, najmenej 5120.
2. Skontroluj stav bez pridania indexov:

   ```sh
   python -m surebet.inspector.history_indexes ARCHÍV --min-free-mb REZERVA
   ```

3. Len počas schválenej údržby, po zastavení všetkých zapisovateľov vrátane
   Scannera a Inspectora a overení konzistentnej zálohy vrátane obsahu WAL:

   ```sh
   python -m surebet.inspector.history_indexes ARCHÍV --min-free-mb REZERVA --apply-offline
   ```

4. Odlož zoznam vytvorených indexov pre prípad návratu. Zopakuj kontrolu
   z bodu 2; očakávaný výstup je `Chýbajúce: žiadne`.

Príkaz vyžaduje nad rezervou ešte šesťnásobok logickej veľkosti databázy
a 16 MiB na indexy, WAL a triedenie. Ide o konzervatívny odhad kontrolovaný
pred tvorbou aj pred commitom. Čas a skutočný priestor závisia od počtu
epizód a dĺžky kľúčov. Vyhni sa súbežným operáciám na disku.

`BEGIN IMMEDIATE` pri obsadenom zapisovacom zámku hneď zlyhá. Konflikt definícií
indexov, málo miesta alebo chyba SQLite ukončí údržbu s chybou. Oba nové indexy
patria do jednej transakcie; pri zlyhaní sa zachová pôvodný stav. Pred opakovaním
over miesto a stav archívu. Správne existujúce indexy sa ponechajú.

**Meranie bez siete.** S nainštalovanými závislosťami spusti v prázdnom dočasnom
adresári s `PYTHONPATH` nastaveným na koreň projektu:

```sh
python -m tools.benchmarks.bench_active_context --episodes 16000 --cards 20 --repeats 21 --compare-existing
```

Meranie vytvorí dočasnú databázu s umelými epizódami Inspectora a Scannera (3 : 1)
a pridá aktuálne karty. Porovná stav pred údržbou a po nej vrátane odtlačku
kontextu. Bez `--compare-existing` meria nový archív. Uvádza prvé čítanie po
otvorení, medián a p95 ďalších čítaní. `context` je súčasť `state+JSON`.
Bez zdrojov v Hube meranie nezahŕňa kontrolu natívnych kurzov, HTTP ani vykreslenie.

**Návrat.** Starší kód funguje aj s oboma indexmi. Na vrátenie nákladov zápisu
možno počas schválenej údržby po zálohe a zastavení zapisovateľov odstrániť
pomocou `DROP INDEX IF EXISTS` iba indexy pridané v danom kroku.
Stránky zostanú SQLite na ďalšie použitie. Súbor histórie aj zálohy zachovaj.
