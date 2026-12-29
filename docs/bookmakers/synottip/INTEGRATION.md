# SYNOTtip – integrácia

[Balík `synottip`](../../../surebet/bookmakers/synottip/) · `INFO.bookmaker=Synottip` · rodina `Synottip` · [web](https://sport.synottip.sk/)

[Offline meranie](COVERAGE.md) a [rozsah overenia](VERIFICATION.md).

## Čo adaptér zbiera

Zdroj `prematch` preberá zoznamy zápasov s trhmi a cielené detaily. `IsLive` zneplatní predzápasovú kópiu.
In-play zdroj sa neexportuje. Pri prípadnom vykonávaní stávok smie byť SYNOTtip iba druhou nohou.

## Objavovanie zápasov a trhov

`tools/bet365-cdp/tipos.mjs` vychádza z `GetWebStandardCategories`. Pre šport načítava `GetWebStandardEvents`
s `GameIds`, `Top` a `Skip`. Cielený `GetWebStandardEventExt` dopĺňa trhy konkrétnej udalosti.

## Transport a protokoly

Zberač v Chrome posiela Gateway odpovede s dátami protobuf v poli `ReturnValue`. `cdp_source.py` rozlišuje
stránky podľa `CategoryID` a identifikátora prechodu `pass`.

Pre každý zoznam aj detail vrátane generácie 0 platí:

- Pred požiadavkou zberač prečíta z jedného plánu `/api/ingest-wanted` dvojicu `generation.synottip`
  a `capture_epoch.synottip` (epocha `BatchBuilder`). Odpoveď aj pri opakovaní uploadu odovzdá
  s pôvodnými poľami `generation`, `capture_epoch` a `captured_at`.
- Ak dvojica chýba alebo je neplatná, neblokovaný zberač v `/api/status` hlási
  `collector_state.waiting_for_current_plan=true`. Po obnove plánu ďalšie hlásenie vráti `false`.
  Hlásenie obnovuje `contact_at` bez potvrdenia čerstvosti kurzov. Príznak neprepisuje chyby ani STOP.
- `captured_at` je čas prijatia z CDP v unixových sekundách. Gateway normalizuje aj milisekundy.
  Hodiny musia byť zosúladené: platí `vznik zdroja ≤ captured_at ≤ príjem v Gateway`.
  Čas príjmu nenahrádza chýbajúci čas pozorovania.
- Reštart Gateway a výmena zdroja po opätovnom povolení menia epochu; `resync` ju zachováva.
  Pri zlyhaní výmeny sa starý zdroj nepoužije. Brána odmieta neplatné položky samostatne.
  Prevádzkové hlásenia vrátane STOP majú pôvodné pravidlá.

## Úvodný stav a priebežné aktualizácie

Krátka stránka alebo dosiahnutie deklarovaného počtu ukončí zoznam. Odstránenie chýbajúcich zápasov vyžaduje
súvislý prechod so stabilným počtom. Deklarácia na poslednej strane musí súhlasiť s počtom rôznych zápasov
celej dávky. Filtrované stránky potvrdzujú len prítomné údaje.

`TiposCollector.next()` najprv chráni splatné plné kolo po filtri F2, potom obnovuje katalóg.
Zo splatných kategórií čakajúcich aspoň 150 s (polovicu TTL F2) vyberie najdlhšie čakajúcu,
inak rozhoduje priorita a vek. Čakanie sa počíta od začiatku pokusu aj po neúplnej dávke.
Čas pokusu nepotvrdzuje kurzy. [Offline meranie](VERIFICATION.md#poradie-kategórií).

### Plné pokusy v automate

Lokálny `status.json` → `budgets.synottip.full_attempts` počíta posledný **plný** pokus každej
aktívnej kategórie aj mimo filtra F2. `collector_state.f2` ukazuje len nastavené kategórie F2
z prvých 64 podľa ID; `last_full_at` a `ack` patria dočasnému základu filtra.

- `confirmed`: lokálne ukončená dávka a presný `full_pass` v aktuálnom pláne tej istej generácie a epochy.
- `unfinished`: pokus stále beží alebo sa lokálne nedokončil.
- `unknown`: lokálne ukončený pokus bez jednoznačného potvrdenia. Ticho nerozlíši oneskorenie,
  nedoručenie a odmietnutie. Neskorý dôkaz platí len pre zhodný pokus.
- `untracked`: kategórie bez pokusu alebo nad limitom 64 záznamov v RAM. Vyradením kategórie jej záznam zaniká.

Bez aktuálnej väzby alebo pripojeného zberača je súhrn `null`. Výmena generácie, epochy alebo zberača
začína odznova. Čas poslednej úplnej dávky vedie Gateway v `package.f2` ako `full_at`.
Počty neurčujú čerstvosť výberov, príčinu výpadku ani ďalší postup zberu.

## Prečo táto stratégia

Zoznam s viacerými `GameIds` pokryje veľa trhov jednou požiadavkou. Rozdiel medzi požadovanými typmi a
`AvailableGames` ukáže, kde môže byť potrebný ďalší detail.

## Znovupoužité spoločné komponenty

Dekódovanie stromu využíva `surebet.bookmakers.tipos.api`. Vlastné `mapping.py` však určuje význam podľa
športu SYNOTtipu. `BatchBuilder` a `PrematchFreshnessPolicy` sú spoločné. Scanner používa
`BaseChromeAdapter` pre Gateway aj pre explicitný export.

## Mapovanie na kontrakt

V `mapping.prematch()` je udalosť `Id`, trh `Detail.ID` a výber `TipID`. Typ vychádza z `Game.ID` a šport z
názvu v strome kategórií. Hodnoty `Rate` 0 a 1 nezakladajú ponúkaný kurz. Pri `Detail.State=3` zostáva
kladná cena v zázname, ale pozastavený trh sa do výpočtu nedostane.

## Konfigurácia, spustenie, testy

Bez `INGEST_REMOTE` pre `synottip` číta Scanner `/odds/v1` z `CDP_GATEWAY_URL`. Pri explicitnom exporte
použije register `REMOTE_ADAPTER` a Runner prázdnu adresu odmietne. Zber vyžaduje
samostatný automat v Chrome a Gateway; `serve` ich nespustí. Offline test z dočasného adresára s `PYTHONPATH`
nastaveným na koreň repozitára: `python -m surebet.bookmakers.synottip.tests`.

### Spoločný prechod a návrat

Pri schválenom prechode ponechaj zber SYNOTtip zastavený. Odstav starého producenta a izoluj jeho
rozpracované požiadavky, dátový front aj staré snímky. Zachovaj hlásenia zákazov, konfiguráciu a naučený stav.
Najprv vymeň Gateway, potom zberač. Pri samostatne povolenom štarte vyžaduj nový plán a nové pozorovanie.
Nová Gateway odmietne staré dáta bez dvojice; nový zberač so starou Gateway nedostane epochu.
Pri návrate zastav zber, znova izoluj dáta a vráť obe súčasti spolu. Starý front neprehrávaj ani
nepreznačuj. SYNOTtip nechaj vypnutý: pôvodná dvojica verzií nechráni pred prehratím po reštarte.

## Ladenie

V `CaptureSource.status()` porovnaj `requested_games`, `available_games` a `held_markets`. Ak chýbajú zápasy,
`Coverage.gaps` odlíši chýbajúcu stránku od zmeny počtu počas prechodu.
Pri `stale_generation` alebo `stale_epoch` skontroluj verzie a pôvod plánu, pri `bad_captured_at`
alebo `future_capture` čas pozorovania, jeho jednotky a hodiny oboch procesov.

## Známe obmedzenia

Úplnosť prechodu športom a úplnosť trhov zápasu sa vyhodnocujú oddelene. Aj po úspešnom prechode môže byť
`DetailCount` vyšší než počet doručených trhov.
