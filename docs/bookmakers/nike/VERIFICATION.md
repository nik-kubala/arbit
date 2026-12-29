# Niké – správa o overení integrácie

26. 12. 2026 · [`nike`](../../../surebet/bookmakers/nike/) · `surebet-odds/1` · `906539cd`

## Rozsah a vstupy

Overený bol priechod zoznamov a detailov Niké cez `CaptureSource` do jednej dávky PREMATCH vrátane mapovania
mriežky tipov. Počty sú výsledkom zlúčenia.

## Spôsob objavovania

Vstupy sa prehrali s pevnými hodinami podľa `tests.recorded()`. Kroky vyhľadávania v NikeOne vychádzajú zo
zdrojového kódu; prehliadač sa nespúšťal.

## Spustené overenia

Python 3.13, izolovaný pracovný adresár, `PYTHONPATH` nastavený na koreň repozitára.

- `python -m surebet.ingestion evidence nike`: úspech (kód 0), [tabuľka výsledkov](COVERAGE.md).
- Východiskový beh `check_integration.py nike --root "$PYTHONPATH"`: kód 1, chýbali všetky tri dokumenty. Kontrakt aj Inspector E2E prešli.
- Po obnove `check_integration.py --all`: kód 0 vrátane Inspectora E2E, 1 riadok dôkazov pre Niké.
- `surebet.ingestion.tests_adapter_parity` na 3.11, 3.13 a 3.15: prechod na `BaseChromeAdapter`
  zachoval oproti `906539cd` všetky polia 4 zápasov, 178 trhov, 575 výberov a 3 dávok PREMATCH.
  Lokálny export má pevné hodiny, epocha producenta je konštantná, zápasy a trhy zoradené podľa ID.

### Rozlíšenie `parse_error` v Gateway

Na `56e8152f` prešli cez `NikeCollector.get()` s lokálnou náhradou siete a cez Gateway katalóg,
štyri zaznamenané detaily a štyri z nich odvodené zoznamy (9/9 v každom režime `collect_all`).
Gateway prijala aj 24/24 položiek rekonštruovaných z 12 zápasov `prematch-extra.json.gz`.
Tieto záznamy neobsahujú odmietnutú produkčnú odpoveď.

Prázdny detail, chýbajúca či viacnásobná zhoda zápasu, chýbajúci šport, cudzia stávka a menu bez
koreňa dali rovnaké `parse_error`. `test_parse_error_gateway_keeps_ack_identity_and_confirmation`
overuje na syntetických mutáciách šesť rôznych kódov pri zachovaní odpovede Gateway, identity
a časov potvrdenia. Tri testy `test_parse_error_*` na Pythone 3.13: 0/3 → 3/3 (kód 1 → 0).

### Lokálna diagnostika prázdnych detailov

`node tools/bet365-cdp/test-nike.mjs` a `node tools/bet365-cdp/test-main-nike-lifecycle.mjs`
overujú orezanie, opakovanie, neskoršiu zhodu, súbeh s C4, odmietnutie, časové hrany, strop a izoláciu
generácií. Voči `14287b0c` v oboch režimoch `collect_all` prešlo zhodne po 547 požiadaviek,
541 položiek na upload a 15 dávok. Vstupy: katalóg, štyri odvodené zoznamy, štyri pôvodné detaily,
12 rekonštrukcií a nepriaznivé prípady. Pri úmyselnom zadržaní fronty do 400 položiek oba behy
zhodne zahodili 140 položiek; C4 s odmietnutým príjmom vrátilo `fetch_failed`.

Pri 89 rovnomerne rozložených prázdnych odpovediach za 618 s pripadlo na tri okná 26, 43 a 20
zachytení. Jedno ID dalo 25, 42 a 19 opakovaní; 89 rôznych ID dalo v každom okne nulu.
Oba syntetické scenáre zachovali volania hodín, časy, požiadavky aj obsah uploadov.

Node 22.23.4, bez siete, medián 9 behov `detail()` po zahriatí: pri 400 pôvodných detailoch
navyše 0,58 µs na detail bez orezania a 0,75 µs s orezaním; pri 6 000 zmiešaných nepriaznivých
vstupoch 0,15 a 0,14 µs. Pri 6 000 rôznych prázdnych detailoch bol rozdiel haldy po GC približne
184 KiB (2 048 sledovaných, 3 952 nad limitom), lokálny výstup s oboma oknami mal 740 bajtov navyše.
Ide o lokálne meranie, bez záveru o reálnom tempe alebo dôvode prázdnych odpovedí.

### Obmedzenie sólo stávky – syntetická kontrola

Na strome `2c00448b` (`12e18ad2` + `33a7b306`) prešlo 19 cielených testov a 22 kontrol katalógu
a spracovania odpovedí. Pri zmene samotného `min_multiple` pred kontrolnou snímkou odmietol Scanner
starý tip a `Lane.apply` v Inspectore zaznamenal `blocked:native_combo_only`. Po novšom úplnom
detaile s `1` a synchrónnej revalidácii `fresh_enough` sa obnovilo `publication_verified`.
Zmena doručená až po snímke sa prejavila pri ďalšom `ArbSearch.state()`.

Pri opätovnom použití `betId` medzi typmi `122` a `361` nový regresný test na tomto strome zlyhal.
Po oddelení tipov podľa definície prešlo 20/20 cielených testov. V deväťkrokovom prehratí cez obe
čítačky zostali po zákaze len na dvojtipe dva kurzy typu `122`; po zákaze aj na `122` nezostal žiadny.
Išlo o prenos v pamäti bez externého zberu, používateľského rozhrania a odoslania.

Na `943d98fd` po vynechaní trhu zlyhalo 36 zo 73 syntetických prípadov a 3 zo 16 krokov
publikácie. Po oprave samostatne aj v spojení s `12e18ad2` prešlo 25/25 cielených testov,
73/73 prípadov a 16/16 krokov. V štyroch ďalších prípadoch ostal výpočet rozpracovaný
cez celý výpadok: Scanner ho zamietol a `Lane.apply` vrátil `blocked:native_combo_only`.
Po vymazaní celého zápasu pri TTL 120 s nový detail bez pravidla opäť vydal dva kurzy.
Zákaz prijatý až medzi `_check` a `apply` stále umožnil dočasné `publication_verified`;
nasledujúce čítanie stavu príležitosť zneplatnilo. Doručenie mimo procesu sa netestovalo.

### Poradie pravidiel – izolované overenie na základe `64a3874b`

Python 3.13.17, sériovo a bez siete. Po zozname t0 a úplnom detaile s `1` v t1 nasledovali
v oboch poradiach zákaz `2` z t3 a cena z t4 (bez minima, `0` alebo `1`). Každý vstup bol
zoznam, čiastočný alebo úplný detail. V ceste `CaptureSource` → pamäťový `OddsStore` →
`bridge.export` sa na základe líšilo 21/27 dvojíc (kód 1), po oprave 0/27 (kód 0).
Všetkých 54 prehratí zachovalo novšiu cenu a potvrdenie; iba úplná `1` z t4 zrušila zákaz.

- Nové testy `test_min_multiple_order_*`: 1/11 → 11/11 (kód 1 → 0). Navyše pokrývajú zhodu
  časov, výpadok, zámenu ID a tipov, stav pred prvým detailom a 24 poradí štyroch správ.
- `python -m surebet.bookmakers.nike.tests`: základ 73/73, upravená sada 84/84 (kód 0).
  Pôvodný súbor na novom kóde: 72/73 (kód 1). V `test_min_multiple_gap_keeps_new_barriers_and_capture_order`
  záviselo očakávané `3` od poradia: úplná `1` v t4 alebo t5 ruší `3` z t2, ostáva `2` z t5.
  Druhý prípad používal dvakrát `betId=92`; jeho vlastný zákaz platí aj po čiastočnej `1`.
  Skutočne odlišné ID sa testuje osobitne.
- `tests_selection_evidence` 6/6 a `tests_prematch` 27/27 (kód 0). Po 32 výpadkoch a návratoch
  tej istej stávky ostal jeden záznam. Graf objektov pri 1/64 skrytých zákazoch: 1 774/58 238 B
  (`sys.getsizeof`, každý objekt raz). Pri 65. zákaze alebo 33 tipoch sa výstup pozastavil
  bez `identity_conflict`. Ide o syntetické dáta, nie meranie prevádzkovej spotreby.

### Súčasné úplné súpisy – základ `df446173`

Pri oneskorení sa jednotka porovnávala so zlúčenou cenovou mriežkou alebo sa uzavrela hneď.
Python 3.13.17, sériovo bez siete: `test_min_multiple_roster_*` 0/4 → 4/4 (kód 1 → 0),
`tests.run()` 84/84 → 88/88, `tests_selection_evidence` 6/6, `tests_prematch` 27/27 (kód 0).
Syntetické dávky prešli cez `OddsStore`, vektory, Scanner a Hub v pamäti:

- Po zákaze `3` v t2: úplná `1` a prázdny úplný súpis z t3, čiastočný návrat `0` z t4.
  V troch zo šiestich poradí vznikla overená príležitosť. Po oprave v žiadnom; aj po detaile
  bez minima z t5 zostalo `combo_only`, nula kurzov a dve prázdne čítania `state()`.
- Po výpadku v t3: jednotipový zoznam z t5 a úplná `1` z t4 v oboch poradiach, potom detail
  z t6 bez minima, s `0` alebo `1`. Stratené príležitosti 2/6 → 0/6. Všetkých šesť vrátilo
  dva kurzy a overenú použiteľnú príležitosť. Matica 273/273 na oboch verziách zachovala
  ceny a časy trhov aj výberov vo všetkých 692 krokoch po úvode.
- Po 256 zhodných súpisoch zostalo 64 časov a jedna množina identít, po 256 rôznych štyri
  množiny. Graf `NativeLimits` pri siedmich prehratiach štyroch zápasov zo záznamu: 200 688 B
  (`sys.getsizeof`, každý objekt raz). Po 64 skrytých zákazoch 72 774 B, pri 65. pozastavenie.

### Zmena štartu a uchovanie dôkazov – základ `86e34d3b`

Python 3.13.17 a 3.15.1, sériovo bez siete. Zákaz doručený pred potvrdením nového štartu sa strácal
a rozpor mimo okna súpisov sa nerozpoznal. `test_min_multiple_retained_*`: 0/6 → 6/6 (kód 1 → 0),
`tests` 88/88 → 94/94 bez zmeny pôvodných testov, `tests_selection_evidence` 6/6, `tests_prematch` 27/27.

**Hranica TTL:** na `64a3874b`, `df446173` aj po oprave prvý úplný prechod bez zápasu s úplným
detailom pozastavil ponuku. Ďalší úplný prechod rovnakého rozsahu so začiatkom 119 s od
`missing_at` ju ponechal pozastavenú, pri 120 a 121 s ju odstránil cez `Batch.removed`
(`legacy`, 3/3 na verziu, kód 0). Návrat rovnakého ID bez minima vydal 0/2/2 kurzy.
[C1](../../SHARED_CONTRACTS.md) vyžaduje dokončený autoritatívny prechod, nevyžaduje uchovanie
minima po odstránení zápasu. Neúplný prechod nemaže. TTL sa riadi politikou čerstvosti.

**HOLD:** strata histórie po výmaze a súbeh `_check` → `Lane.apply` ostávajú bez zmeny.
Inspector E2E, spoločná testovacia sada, produkcia ani aktivácia sa v tomto kroku neoverovali.

### Nula mimo verejného exportu – základ `8ca49f05`

Python 3.11.15, 3.13.17 a 3.15.1, bez siete. Pole `native_min_multiple=0` nepozná [C1](../../SHARED_CONTRACTS.md)
ani žiadny konzument a menilo referenčný výstup `ReferenceParity` (kód 1). Po jeho odstránení sa výstup
záznamu zhoduje s pôvodnou referenciou z `906539cd` bez jej zmeny (kód 0). Nula dáva rovnaké `extra` ako
chýbajúce pravidlo a zákaz neruší ani zo zoznamu, čiastočného či úplného detailu:
`test_min_multiple_order_before_first_detail_and_unknown_zero`,
`test_min_multiple_zero_never_releases_a_ban_in_export` (kód 1 → 0).

## Pokrytie

| Oblasť | Verdikt | Dôkaz, rozsah a medzery |
|---|---|---|
| Natívna prevádzková pripravenosť | NEPOUŽITÉ | `build()` nezapája priame načítanie z `prematch.py`. |
| Browser-dependent prevádzková pripravenosť | NEOVERENÉ | Automat v Chrome a otáčanie menu sa netestovali. |
| Offline implementačná správnosť | OVERENÉ | Zlúčenie vstupov PREMATCH, kontrakt a lokálny Inspector. |
| Reálny PREMATCH zber | NEOVERENÉ | Nemerala sa rotácia katalógu ani čakanie na detail. |
| Reálny LIVE zber | NEPOUŽITÉ | Balík deklaruje `INFO.live=False`; in-play nie je súčasťou zberu. |
| Komplexné pokrytie dostupnej ponuky | NEOVERENÉ | Chýba nezávislé porovnanie s ponukou v rovnakom čase. |
| Zostávajúce neoverené správanie | — | Overiť zmenu času štartu, výpadok menu a následné potvrdenie rovnakého trhu. |

## Kompatibilita s inšpektorom kurzov

Východiskový výsledok `check_inspector.py nike`: **OK (kontrakt + Inspector E2E)**. Overený bol PREMATCH;
in-play zdroj balík nedeklaruje.

- Kontrakt: prenos ID, názvov, `extra`, trhov aj výberov cez `/odds/v1`; neklasifikované trhy ostali mimo exportu do arbitráže. Duplicita a staršia dávka sa ignorovali, po strate dávky bola potrebná snímka.
- Lokálny E2E: karta `NikeSK`, rodina `Nike`, strom a detail. Simulované zmeny cien, pozastavenie, obnovenie, zmena definície, expirácia a odstránenie sa overovali oddelene.
- Test zahŕňal aj nepoužiteľný zdroj, sériu zmien, výpadok a reštarty. História ostala oddelená a zachovala sa po reštarte; Inspector nenadviazal externé spojenie. Prevádzkové počty `Coverage` ani správanie webu tým overené nie sú.

## Neoverené predpoklady

Ak sa zmení štruktúra `selectionGrid`, treba znovu porovnať roly a stav tipov s pravidlami. Frekvenciu
obnovenia možno zistiť až z postupnosti potvrdení konkrétneho výberu.

## Obmedzenia a zostávajúca práca

Pri zmene mapovania overiť odlíšenie periód a jednotiek v
`test_extra_sports_negative_scope_and_units_do_not_cross` a obnovu v
`tests.py::test_freshness_stale_and_resync`. Kontrolu integrácie možno zopakovať z dočasného adresára:

```sh
python "$PYTHONPATH/.opencode/skills/bookmaker-integration/scripts/check_integration.py" nike --root "$PYTHONPATH"
```
