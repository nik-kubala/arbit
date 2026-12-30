# Niké – integrácia

[Balík `nike`](../../../surebet/bookmakers/nike/) · `INFO.bookmaker=NikeSK` · rodina `Nike` · [web](https://www.nike.sk/)

Stav k 26. 12. 2026: [offline meranie](COVERAGE.md) a [rozsah overenia](VERIFICATION.md).

## Čo adaptér zbiera

Zdroj `prematch` v `cdp_source.py` spája menu NikeOne, zoznamy zápasov a detaily s kurzami. Simulované
udalosti rozpoznané cez `is_srl_event()` vynechá; začiatok in-play uzavrie predzápasovú ponuku.

## Objavovanie zápasov a trhov

`tools/bet365-cdp/nike.mjs` načíta športy z `init-data/portal`, prechádza `boxes/search/portal` pomocou
kurzora a vyžiada `boxes/extended/sport-event-id` pre vybrané zápasy. Každý reťazec strán má vlastný koniec.

## Transport a protokoly

Zberač v Chrome odovzdáva cez Gateway odpovede JSON z NikeOne spolu s časom prijatia a údajmi o priebehu
stránkovania. `NikeAdapter` číta iba export cez `RemoteAdapter`.

## Úvodný stav a priebežné aktualizácie

Zoznam objaví zápas, detail dodá význam trhov. Novší prehľad môže potvrdiť len vrátené trhy. Pri neúplnom
prechode sa zápas neodstráni. Ak v úplnom prehľade prvýkrát chýba, `_settle()` pozastaví jeho detail.
Odstránenie vyžaduje ďalší úplný prechod po uplynutí platnosti.

## Prečo táto stratégia

Oddelené plánovanie zoznamov a detailov umožňuje zohľadniť čas štartu a vek cien.
`adapter.build()` vytvorí čítač Gateway. Pri explicitnom exporte používa Runner priamo
`REMOTE_ADAPTER = NikeAdapter`, aby zachoval odkazy na zápasy bez spustenia zberača.

## Znovupoužité spoločné komponenty

`BatchBuilder` prenáša zmeny obsahu aj potvrdenia jednotlivých trhov. `PrematchFreshnessPolicy` určuje ich
platnosť. Spracovanie boxov a tipov ostáva v `mapping.py` a `cdp_source.py`.

## Mapovanie na kontrakt

`sportEventId` označuje zápas, `betId` trh a `marketId` jeho typ. Výber určuje `tip` v bunke `selectionGrid`.
Opakované kódy tipov nepreukazujú presný výber. Účastníci sa priradia pri šablóne `H2H` s dvojicou mien.

`validationRules.minMultiple > 1` vylúči sólo stávku (`combo_only`). `NativeLimits` eviduje časy
pravidiel oddelene od cien, najprv pri zozname, potom pri detaile zápasu. Aj oneskorený zoznam
alebo detail môže doložiť zákaz. Sám tým nevráti odstránený trh ani neobnoví kurz. `extra.min_multiple_at`
uvádza čas posledného zákazu, ak sa líši od času ceny. `detail_confirmed_at` označuje pôvod detailu.

Zákaz platí pre obe časti 1X2/dvojtip pri zhode `betId`, typu, parametrov, variantu a rozsahu.
Stačí zhodná podmnožina tipov vrátane názvov. Každý zákaz ruší iba striktne novší úplný detail
s celočíselným `minMultiple=1`, jednoznačnou stávkou, zhodným zápasom, tímami, štartom a overenou
mriežkou pokrývajúcou obmedzené tipy. Nezaradená časť dvojtipu taký dôkaz neumožňuje.
Pri rovnakom `captured_at` musí byť daná mriežka vo všetkých úplných súpisoch vrátane oneskorených.
Prázdny súpis teda spochybní jednotku z toho istého času. Kratší zoznam ani čiastočný detail
do porovnania nevstupujú. Rozpor sám zákaz nevytvára. Zostáva najvyššie nezrušené minimum.
Význam nuly nie je doložený. Hodnota minima sa podľa [C1](../../SHARED_CONTRACTS.md) exportuje iba
v `extra.min_multiple`; pri nule chýba rovnako ako pri chýbajúcom pravidle.
Účinné minimum sa uplatní až pri exporte. Po uvoľnení zostane pri cene výslovná `1`, ak ju
niesla pôvodná odpoveď. Pri rovnakom čase a zhodnej mriežke má uzamknutý tip prednosť
pred otvoreným v oboch poradiach. Jeho potvrdenie obnoví až novšia otvorená ponuka.
Nula, chýbajúce pravidlo, zoznam ani neúplný detail zákaz nezrušia. Bez známeho zákazu zostáva
v platnosti pôvodný výpočet spoločného mosta.

## Konfigurácia, spustenie, testy

Pri povolenom zdroji číta Scanner `/odds/v1` z `INGEST_REMOTE` alebo `CDP_GATEWAY_URL`. Zber vyžaduje
samostatný automat v Chrome a Gateway; `serve` ich nespustí. Offline test z dočasného adresára s `PYTHONPATH`
nastaveným na koreň repozitára: `python -m surebet.bookmakers.nike.tests`.

## Ladenie

Pri chýbajúcich zápasoch porovnaj `chains_open` a `Coverage.gaps` s katalógom menu. Pri starých kurzoch
skontroluj `overview_reconfirmed_markets` a čas detailu.

V `GET /api/status` sleduj prírastky `sites.nike.package.parse_error_counts` v rámci jednej generácie.
Každý odmietnutý `parse_error` má jeden pevný kód `operácia.dôvod`. Súčet hodnôt zodpovedá
`package.rejected.parse_error`. `sites.nike.rejected` už tieto odmietnutia zahŕňa a môže prežiť
výmenu zdroja, preto počty nesčítavaj. Nový zdroj začína s `{}`; pri staršej verzii môže pole chýbať.

- `detail.empty_events`: prázdny zoznam zápasov. `detail.event_mismatch`: neprázdny zoznam bez zhody
  so žiadaným zápasom. `detail.duplicate_event`: viac zhôd. `detail.missing_requested_id` a
  `detail.missing_sport_id` odlišujú chýbajúce ID. `detail.invalid_bet` označuje neplatný objekt stávky,
  `detail.bet_event_mismatch` nezhodu príslušnosti stávky k zápasu.
- `list` a `detail`: `invalid_events` alebo `invalid_bets` pri chýbajúcom poli či nesprávnom type.
  `catalogue.invalid_menu_items` označuje chybný tvar menu, `catalogue.no_root_menu` chýbajúci platný koreň.
- `upload.invalid_item` znamená neplatnú položku pred určením operácie. `invalid_captured_at` označuje
  chybný čas, `exception` zachytenú výnimku. `last_error` nesie iba pôvodný kód odmietnutia.

### Prázdne detaily v automate

Iba pre agentov: z čerstvej lokálnej snímky `status.json` automatu čítaj iba `budgets.nike.empty_details`.
Snímka sa nahrádza každých 30 s. `current` a `previous` sú počty za prebiehajúce a bezprostredne
predchádzajúce pevné okno `[k × 300, (k + 1) × 300)` podľa sekúnd Unixu pri zachytení odpovede.
`partial_window=1` označuje začiatok merania uprostred okna. `null` alebo chýbajúce pole znamená
nedostupnosť (napr. zmena generácie, skok hodín späť, vynechané okno). Snímky nesčítavaj.

- `total` ráta detaily s platným tvarom polí a prázdnym výstupným `sportEvents` pred uploadom.
  `raw_empty` bolo prázdne už na vstupe, `trim_only` vzniklo až orezaním. `with_bets`,
  `with_markets`, `with_boxes` rátajú neprázdne vstupné polia, `more_bets` len doslovné `true`.
- Pôvod požiadavky podľa vybraného riadka: `first` bez predošlého detailu, `recheck` opätovná
  kontrola so zachovaným časom, `partial` opakovanie neúplného detailu, `refresh` obnova vrátane
  voľného slotu. Ďalšie možnosti: `hot`, `legacy`, `c4`, `unknown`. Pripojenie C4 k rozbehnutému
  detailu nemení jeho pôvod ani počet.
- `total = distinct + repeat + overflow + untracked`. V RAM je najviac 2 048 rôznych žiadaných
  ID (1–32 číslic) za okno a generáciu. `overflow` ráta ďalšie nezaradené pozorovania po naplnení,
  `untracked` nevhodný formát. Pri oboch je `distinct` len dolná hranica. `gap_*` delia opakovania
  podľa odstupu zachytení toho istého ID s hranicami 10, 60 a 90 s. Prvý výskyt v ďalšom okne ide
  opäť do `distinct`. Naprieč oknami sa totožnosť nedá určiť.
- `later_single_match` ráta každé sledované ID najviac raz, keď v tom istom okne príde neskôr
  jediná zhodná hlavička. Nedokazuje úplnosť, prijatie Gateway ani obnovu kurzov. Asynchrónna
  fronta môže položku zahodiť alebo doručiť neskôr; `detail.empty_events` meria až odmietnutia.
- Okno naozaj prázdneho detailu (`#102`) žije iba v RAM generácie: brána taký detail odmietne ako
  `detail.empty_events` a nezapamätá si ho, takže riadok plánu ostáva „missing“ a lane `first` by ho
  skúšala v každom kole. Po `raw_empty` sa ďalší pokus odloží o `EMPTY_PROBE_SEC` = polovica
  `REFRESH_SEC` (30 s) a okno sa **nepredlžuje**; nové kurzy preto objaví najbližší pokus (najviac
  30 s), aj keď sa riadok plánu nezmení. Zmena riadka (kľúče, potvrdenie, začiatok, single-market) ho
  ruší okamžite, kľúče v pláne ho obchádzajú, každá neprázdna odpoveď ho vyčistí a C4 overenie ani hot
  lane sa ním neriadia. Nejasný čas alebo spätný skok hodín okno ruší (fail-open, žiadne predĺženie),
  dopredný skok ho normálne ukončí. Starší plán bez polí riadka má vlastnú obnovu `REFRESH_SEC`, takže
  okno doň nezasahuje. Snímka stavu nesie `empty_cooldowns` (`active`, `tracked`, `probe_sec`),
  `empty_cooldowns_recorded` a `empty_cooldown_skips` (počet vyhodnotení riadka, ktoré okno v priority
  vetve preskočilo, nie unikátne požiadavky); do fronty, `status.json` ani perzistentného stavu sa nič
  nepridáva.

## Známe obmedzenia

Menu sa striedajú po častiach. Zastavenie na limite strán, chýbajúci kurzor alebo opakovanie strany nedokazuje
koniec ponuky. Ani úplný detail jedného zápasu nepotvrdzuje celé menu.

Na aktuálnu mriežku sa ráta jeden záznam. Ďalšie minimá a chýbajúce mriežky majú spolu limit
64 záznamov na zápas, 32 tipov na kľúč, 16 parametrov a 256 znakov na textovú zložku kľúča.
Pri prekročení sa výstup detailu pozastaví bez vytvorenia konfliktu identity.

Na porovnanie súpisov si zápas drží prieniky identít bez cien, najviac 64 časov a štyri rôzne
množiny. Zhodné množiny zdieľajú pamäť. Pri prekročení sa vyradia najdlhšie nepoužité časy
podľa doručenia. Súpis starší alebo súčasný s vyradeným časom už nezaloží nový dôkaz jednotky,
môže však vyvrátiť poslednú uchovanú.

Pravidlá sa vedú osobitne pre každý doložený štart zápasu; návrat na pôvodný termín obnoví jeho zákazy.
Pri zhodnom ID zápasu, športe a tímoch môže zákaz z nového termínu čakať aj bez spoločnej
referencie či ID súťaže. Ak pôvodnej hlavičke niektorý identifikátor chýba, zákaz si ho uchová
z prichádzajúcej odpovede. Keď sa nový termín stane aktívnym, rozpor s jeho hlavičkou
vyradí čakajúci zákaz. Ceny a časy pôvodného termínu
sa nemenia, kým presun nepotvrdí úplný detail. Pri prekročení limitu 64 sa pozastaví iba dotknutý
termín; ak ho nemožno určiť alebo pribudne druhý, zápas ostane pozastavený až do vymazania.
Vymazaním zápasu pamäť zaniká.
