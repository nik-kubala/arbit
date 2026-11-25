# NikeSK – pokrytie

Posledné meranie: 24. 11. 2026 · zdroj čísel: záznamy vo `fixtures/prematch.json.gz` (HAR z 18. 11. 2026)

## Zhrnutie

Meranie je z **jedného záznamu** (18. 11. 2026, 4 futbalové zápasy), nie z reálneho behu na serveri.
Zozbieraných je 172 trhov a 575 výberov, z toho 21 trhov (5 typov) má overenú sémantiku; do arbitráže ide
3 zápasy / 18 trhov / 47 kurzov. Jeden zápas (`1015894699`, promo box `superchance`) sa síce zozbiera
(92 trhov), ale nemá sémantiku, takže sa neporovnáva; druhý zápas vypadol ako `no_engine_markets`.
Úplnosť ponuky Niké **nie je dokázaná** – `Coverage.complete=False` a nikdy nebolo zmerané, koľko trhov
stávkovka v danom čase reálne ponúkala. LIVE sa v tejto ceste nezbiera vôbec.

## Overené športy, súťaže, zápasy a trhy

Čísla nižšie sú presný výstup `python -m surebet.ingestion evidence nike` (bez ručných úprav):

| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
|---|---|---|---|---|---|---|---|---|
| prematch | 4 (0) | 1 | 2 | 172 | 54 | 575 (573) | 21 (5) | 3 / 18 / 47 |

### prematch

- Športy (natívny → scanner): `1` → soccer
- Kľúče trhov v arbitráži: `1h_dc` 3, `1h_h2h` 3, `btts` 3, `dc` 3, `dnb` 3, `h2h` 3
- Vyradené zápasy: `no_engine_markets` 1
- Vyradené trhy: `unclassified` 151, `engine_unsupported` 3
- So sémantikou, ale scanner ich neporovnáva: `soccer: winner/2 match overtime scanner neporovnáva` 3
- Trhy bez sémantiky: 53 typov; najčastejšie (typ, počet, príklad – dôvod): `3675` 9× (CR Flamengo RJ - Atlético PR  Počet gólov – špeciál/variant nemá overené pravidlá), `4393` 5× (1.polčas počet gólov CR Flamengo RJ – špeciál/variant nemá overené pravidlá), `4395` 5× (2.polčas počet gólov CR Flamengo RJ – špeciál/variant nemá overené pravidlá), `458` 5× (Handicap – špeciál/variant nemá overené pravidlá), `507` 5× (CR Flamengo RJ - Atlético PR : 1. polčas počet gólov – špeciál/variant nemá overené pravidlá), `508` 5× (CR Flamengo RJ - Atlético PR : 2. polčas počet gólov – špeciál/variant nemá overené pravidlá), `623` 5× (CR Flamengo RJ - Atlético PR : CR Flamengo RJ počet gólov – špeciál/variant nemá overené pravidlá), `113` 4× (1. gól – natívny typ pre tento šport nemá overený význam), `115` 4× (Wimborne Town - Bradford City 1.polčas a zápas – natívny typ pre tento šport nemá overený význam), `116` 4× (1.polčas alebo zápas – natívny typ pre tento šport nemá overený význam), `117` 4× (Wimborne Town - Bradford City: Presný výsledok – natívny typ pre tento šport nemá overený význam), `118` 4× (Wimborne Town - Bradford City: Presný výsledok – natívny typ pre tento šport nemá overený význam)

## Dôkazy úplnosti

- **PREMATCH – deklarované počty Niké:** NEOVERENÉ. `betCount` je v odpovediach API a detail sa publikuje
  ako `complete=True` len pri zhode `betCount == len(bets)`, čo dokazuje úplnosť **jednej odpovede**
  detailu, nie úplnosť ponuky (koľko zápasov a trhov Niké celkovo má).
- **PREMATCH – zozbierané:** 4 zápasy / 172 trhov / 575 výberov z jedného záznamu; šport `1` → `soccer`,
  2 súťaže (`/futbal`). Dátum záznamu 18. 11. 2026, trvanie nezmerané (HAR), konfigurácia:
  `collect_all=true`, menu z katalógu stránky (`init-data/portal`, v zázname 32 koreňových menu),
  stránkovanie po `maxBoxOrder` s `limit=100`.
- **Automatická enumerácia od katalógu:** OVERENÉ OFFLINE – zberač číta koreňové menu z
  `init-data/portal` (záznam: 32 menu, `init-data` časť `fixtures/prematch.json.gz`; `menuSlugs`
  v `tools/bet365-cdp/test-nike.mjs`, `test_catalogue_declares_menus` v `tests.py`); pri výpadku
  katalógu platí záložný zoznam. Reálna ponuka Niké sa s ním NEPOROVNALA – deklarované menu sú tie,
  ktoré uvádza sám web.
- **Stránkovanie do konca:** OVERENÉ OFFLINE na tvaroch (`hasMoreBets`, kurzor `maxBoxOrder`, konce
  `done`/`no-cursor`/`repeat`/`cap`, strop 40 strán) – testy `test-nike.mjs`; NEOVERENÉ naživo.
- **Nové/zrušené udalosti:** OVERENÉ OFFLINE na syntetických stranách – zápas, ktorý v úplnom prechode
  menu chýba, sa odošle ako `removed`; neúplný prechod nemaže (`test_incomplete_pass_no_removals`).
  NEOVERENÉ naživo (dvoch rezov v čase z reálnej ponuky niet).
- **Nezávislý zdroj:** NEOVERENÉ – nebolo porovnané s webom Niké ani s inou stávkovkou.
- **LIVE:** NEPOUŽITÉ – CDP cesta LIVE nezbiera.

Úplnosť záznamu nie je úplnosť ponuky; meranie platí len pre uvedený rozsah.

## Dostupné verzus zbierané

- **Zbierané všetko z odpovede:** `cdp_source.py` nefiltruje trhy podľa `KEEP` zoznamu `nike.mjs`;
  s `collect_all: true` ide do brány surové telo API. Preto 151 trhov (`unclassified`) a 3
  (`engine_unsupported`) ostávajú v kontrakte a len sa neporovnávajú.
- **Nezbierané – LIVE:** `INFO.live=False`; LIVE push/REST endpointy sa odmietajú ako `unknown_url`.
- **Menu:** zberač otvára menu z katalógu stránky (v zázname 32 koreňových: futbal, hokej, tenis,
  basketbal, hádzaná, volejbal, stolný tenis, šípky, šach, esport hry…), otáčanie po `ceil(rate)`
  menu za kolo. Menu mimo katalógu ani ligy sa neotvárajú; mapovanie pozná 13 slugov, ostatné sa
  zbierajú so `sport=None` (bez porovnávania).
- **Ručne otvorené pohľady:** žiadne – zberač otvára stránky sám podľa plánu.
- **`Coverage.gaps`:** „úplnosť katalógu nie je overená…“, „LIVE sa nezameriava (INFO.live=False)“
  a dynamicky menu, ktoré v poslednom prechode chýbali, plus reťazce, ktoré nedobehli celé.

## PREMATCH a LIVE

**PREMATCH** – objavuje sa automaticky: zoznam `boxes/search/portal` (menu × dni, stránkovanie) dá
zápasy a ich bety, detail `boxes/extended/sport-event-id` dá ceny. Na zázname je dôkaz cien: 575 výberov
so kurzom, `h2h` pre `1019828022` = 3,55 / 3,55 / 1,89 (`test_accept_list_then_detail_confirmed_at`).
Zmena ceny medzi dvoma capture nie je v zázname – NEOVERENÉ.

**LIVE** – NEPOUŽITÉ. CDP zberač číta len PREMATCH endpointy a balík LIVE položky odmieta; test
`test_real_engine_through_remote_adapter` overuje, že `bridge.export(..., live=True)` je prázdny.
Nezamieňať s tvrdením, že Niké LIVE nemá – má, ale táto vetva ho nezbiera. Protokol `push.nike.sk`
(WS CBOR rámce vs. snímkovanie) a čo na LIVE chýba je v `INTEGRATION.md`.

## Čerstvosť a obnova

- `PRE_MAX_AGE = 120 s` od `captured_at`; po nej cena z arbitráže zmizne a `plan()` ju začne znovu chcieť
  (`test_freshness_stale_and_resync`: platí pri `AT + 119`, prázdne pri `AT + 121`).
- `plan()` vracia `wanted` = zápasy bez detailu alebo s detailom starším než 120 s, zoradené podľa
  začiatku; `test_plan_wanted_sorted_and_fresh_excluded` overuje poradie aj vynechanie čerstvých.
- Starší capture, ktorý príde neskôr (requeue), ceny neprepíše – `_list` aj `_detail` porovnávajú
  `at`/`confirmed_at` a starší zahodia; `test_newest_capture_wins` to overuje pre detail aj zoznam
  a kontroluje, že sa pritom neposunie horizont prunovania dozadu.
- Výpadok: keď automat neposiela, ceny po 120 s expirujú; brána pošle `resync`, balík vráti snapshot
  (`test_freshness_stale_and_resync` overuje `batch.kind == "snapshot"`).
- Interval obnovy detailu naživo (koľkokrát za 120 s sa zápas stihne obnoviť) NEOVERENÝ – závisí od
  `nike_rps` a plánu, v zázname nie je.

## Sémantika trhov

Klasifikované typy (5): `361` (1X2 celý zápas), `223` (1X2 1. polčas), `627` (výhra bez remízy),
`122` (oba tímy skórujú), `109` (výsledok do rozhodnutia – scanner ho neporovnáva). Dôkaz: Herný plán
Niké 1. 7. 2025 §8.2.1–2, §14 bod 6 a 10, §15.1 + natívne kódy tipov; pravidlá sú v `mapping.py`
(`RULES`) a testy `tests_prematch.py`.

Neklasifikovaných je 53 typov (151 trhov), najčastejšie `3675`, `4393`, `4395`, `458`, `507`, `508`,
`623`. Sú to počty gólov (aj celé čiary), handicapy, presné výsledky, prvý gól, kombinácie a promo
varianty. Na ich overenie treba pravidlá pre konkrétny typ + dôkaz v Hernom pláne alebo v popise výberov
(napr. `betParams` pri celých čiarach nestačí). Zbierajú sa, ale neporovnávajú.

## Neznáme, medzery a nepodporované

- Úplnosť katalógu (koľko zápasov/trhov Niké ponúka) – NEOVERENÉ, `complete=False` všade.
- LIVE – neimplementované v tejto ceste.
- Úplnosť jedného menu (či `hasMoreBets` naozaj znamená koniec) – NEOVERENÉ naživo.
- Mapovanie pozná 13 menu slugov; ostatné športy z katalógu sa zbierajú so `sport=None`
  (v kontrakte sú, do arbitráže nejdú) – chýba im dôkaz významu trhov.
- Čas obnovy detailu naživo a správanie pri 403/429 (zníženie `nike_rps`) – NEOVERENÉ naživo.
- Riziko vyrovnania §13.3 bod 5 (vrátenie TIP-u v kombinácii s istou výhrou) – právne otvorené,
  pozri `INTEGRATION.md`.

## Ako meranie zopakovať

```bash
venv/bin/python -m surebet.ingestion evidence nike
venv/bin/python -m surebet.bookmakers.nike.tests
venv/bin/python -m surebet.bookmakers.nike.tests_prematch
venv/bin/python .omp/skills/bookmaker-integration/scripts/check_integration.py nike --inspector .
```
