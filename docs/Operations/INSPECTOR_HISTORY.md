# Inspector: čítanie histórie aktívnej dráhy

Pri obnove kariet `ArbSearch.state()` načíta z jedného pohľadu SQLite aj staršie
výskyty naprieč behmi. Štatistiky návratov hľadá podľa `group_key`, životný cyklus
podľa `key`. Obe čítania rozlišujú producenta a dráhu. Veľa výskytov toho istého
kľúča v tej istej dráhe zostáva nákladných.

## Interné meranie zápisov Scannera a Inspectora

`arb_history_write` vzorkuje vonkajšie zápisy od vstupu pred `RLock` po uvoľnenie
zámku transakcie (úspechy od 50 ms a chyby). `items` je počet vstupov.
`rlock_ms` meria vstup do zámku, `begin_ms` následný `BEGIN`. `transaction_ms`
a CPU čas vlákna `thread_cpu_ms` začínajú po úspešnom `BEGIN`, `commit_ms` pred
`COMMIT`. Tieto tri intervaly končia po uprataní vrátane prípadného rollbacku;
pri zlyhaní `BEGIN` sú `null`. `phase` označuje poslednú fázu, neznámy údaj je `null`.
Pri neistom výsledku `COMMIT` alebo neúspešnom rollbacku sa vzorka vynechá.
Čítanie, vnorené volania a samostatný `save_run` bez explicitného `BEGIN` sa nemerajú.

Proces drží najviac poslednú chybu a posledný pomalý úspech, pre každý výsledok
vypíše najviac jednu vzorku za 10 s. Výpis prebehne až v cykle diagnostík Scannera
alebo po cykle replayu Inspectora (`age_ms` je oneskorenie od konca merania).
Pri výpadku, zastavení či vypnutých diagnostikách Scannera môžu vzorky chýbať.
Záznam nepotvrdzuje replay ani neurčuje držiteľa zámku, vplyv GIL alebo disku.

## Indexy

**Nový archív.** `ArbHistory` vytvorí indexy `episodes_key_producer_lane`
a `episodes_lane_group_producer` iba v prázdnej schéme pri dostupnej diskovej
rezerve. Existujúci archív vrátane prázdnej tabuľky alebo čiastočnej inštalácie
sa pri štarte o tieto indexy nedopĺňa. **Bez údržby existujúca databáza
nezíska plné zrýchlenie.**

Pri čítaní skupín z jednej dráhy sa využije prefix `(lane, group_key)`.
Pre čakajúce karty `active_records()` vyberá aktívne epizódy Scannera cez
`episodes_prod_lane_state_last`. Pred limitom 200 vylúči skupiny z pamäte dráhy A
aj skupiny známe Inspectoru v TTL naprieč dráhami. Na kontrolu histórie slúži
`episodes_group_last` (`group_key`, `last`); samostatný výpis `recent_groups()`
sa pri obnove kariet nenačítava.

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

### Ak bol na kópii vyskúšaný prototyp

Kontrola aj inštalácia odmietnu pôvodný `episodes_group_producer_lane`
alebo index s rovnakým poradím stĺpcov pod iným menom. Pridanie nového
indexu vedľa starého by ponechalo rizikový plán dostupný. Pri štarte sa
prototyp automaticky nemení ani neodstraňuje.

1. Uprednostni čistú kópiu spred experimentu. Ak ju nemožno použiť, pokračuj
   iba pri schválenej odstávke všetkých zapisovateľov s overenou obnoviteľnou
   zálohou vrátane WAL. Over `PRAGMA integrity_check` a ulož schému.
2. Skontroluj `sqlite_master`, `PRAGMA index_list(episodes)` a
   `PRAGMA index_xinfo(episodes_group_producer_lane)`. Vyžaduj pôvodný názov,
   tabuľku `episodes`, samostatný neunikátny index bez podmienky a presne tri
   kľúčové stĺpce `(group_key, producer, lane)` vzostupne s koláciou `BINARY`.
   Pri neznámom pôvode, inom mene alebo rozdieloch zastav postup.
3. Iba po potvrdení pôvodu a definície môže správca v samostatnej transakcii
   odstrániť presne tento prototyp (`DROP INDEX main.episodes_group_producer_lane`).
   Over schému a integritu, potom začni štandardnou kontrolou z bodu 2 vyššie.
   Pri chybe vráť otvorenú transakciu; pred ďalšími zásahmi prever zálohu.

## Náklady a overenie

Indexy zväčšujú archív a WAL pri vkladaní nových epizód. Aktualizácia
samotného `last` nemení kľúče týchto dvoch indexov. Pri časovaní oddeľ
tvorbu indexov počas odstávky od priebežných zápisov a čítania kariet.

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
