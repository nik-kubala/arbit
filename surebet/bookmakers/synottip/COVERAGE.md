# Synottip – pokrytie

Posledné meranie: 2026-11-24 · zdroj čísel: záznamy vo fixtures

## Zhrnutie

PREMATCH kontrakt je overený na jednom historickom zázname (Bodo Glimt – LASK Linz, detail
`GetWebStandardEventExt`, 194 trhov / 754 kurzov): všetky trhy sú v kontrakte, 46 z nich nesie
doloženú sémantiku (7 pravidiel futbalu). Rozsah katalógu (športy, zápasy, úplnosť stránkovania
zoznamov, čerstvosť CDP cesty) je NEOVERENÝ – záznam je jeden detail jedného zápasu.

## Overené športy, súťaže, zápasy a trhy

| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
|---|---|---|---|---|---|---|---|---|
| prematch_ext_3925289.json.gz | 1 (0) | 1 | 1 | 194 | 110 | 754 (754) | 46 (7) | 1 / 46 / 94 |

### prematch_ext_3925289.json.gz

- Športy (natívny → scanner): `Futbal` → soccer
- Kľúče trhov v arbitráži: `totals` 19, `1h_totals` 9, `ah` 7, `home_totals` 5, `away_totals` 4, `1h_h2h` 1, `h2h` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 148
- Trhy bez sémantiky: 104 typov; najčastejšie (typ, počet, príklad – dôvod): `89` 9× (2. polčas - Počet gólov – typ trhu nie je overený), `22` 5× (Handicap 0:1 – jednočiarový trojcestný handicap (Tím 1/Remíza/Tím 2): scanner ho neporovnáva), `68` 5× (1. polčas - Handicap – typ trhu nie je overený), `85` 5× (2. polčas - Handicap – typ trhu nie je overený), `169` 4× (1. polčas - Handicap 0:1 – typ trhu nie je overený), `44` 4× (1x2 a celkový počet gólov – 1x2 a celkový počet gólov – kombinovaný trh, scanner neporovnáva)

## Dôkazy úplnosti

PREMATCH: záznam má `DetailCount=194` a 194 trhov – detail zápasu je úplný. Počet športov,
súťaží a zápasov katalógu, stránkovanie zoznamov do konca a existencia nového/zrušeného zápasu
sú NEOVERENÉ (jeden záznam). CDP `UnpaginatedEventCount` je horná hranica, nie dôkaz.

Stránkovanie zoznamu (offline, 2026-11-25): zberač pýta `Top = synottip_page_size` (predvolene 500)
a posúva `Skip` o počet zápasov stránky, najviac `synottip_max_pages` (6) strán; brána skladá
stránky podľa `(CategoryID, pass)` a odstráni zápasy len z **ukončenej** dávky. Overené testami
`test_cdp_source_paged_*` (SYNTETICKÉ stránky: telo zápasu z reálneho záznamu, obal a počty
vymyslené) – 1 dávka = 2 strany, dedup, diera v `Skip`, strop strán, kratšia stránka vs.
deklarovaný počet. **Skutočné veľkosti stránok a počty zápasov športu naživo zmerané nie sú**
(požiadavka: `GetWebStandardEvents {CategoryID, From, To, Top: 500, Skip: 0, IncludeLiveCategories:
false, GameIds}` v karte SynotTipu; sledovať `UnpaginatedEventCount` a počet zápasov v odpovedi).

## Dostupné verzus zbierané

Záznam obsahuje 110 typov trhov; sémantiku nesie 46 trhov (typy 19, 24, 25, 27, 28, 64, 69 –
futbal, remíza „0“). `mapping.KNOWN_UNMAPPED` (dvojtip 20, stávka bez remízy 21, handicap
22, obaja dajú gól 36, kombinácia 44, presný výsledok 45, Safebet 2629, karty 443/445/2465,
rohy 209/211/212, bez stávky na tím 478/479) sa zbiera bez sémantiky – dôvod je v `note`.

## PREMATCH a LIVE

PREMATCH: overený záznamom (vyššie). LIVE: nezbiera sa (`info.live=False`); pôvodný natívny
LIVE hub (`feat/synottip-ingestion`, `live_hub.py`) zostáva na vetve, v tomto W nefunguje.

## Čerstvosť a obnova

`confirmed_at = captured_at` (CDP fetch), `max_age = 360 s` (natívna vetva: 2 × 180 s
`SYNOTTIP_CYCLE_SEC`). Zoznamy idú každých ~10 s (`synottip_list_sec`), detaily hot každých
6–60 s podľa plánu. Obnovu a výpadky naživo (gap, resync, silent) zatiaľ nebolo možné overiť.
Dôkazy offline: `test_cdp_source_accepts_detail_and_exports_batch`, `test_cdp_source_plan_and_resync`,
`test_cdp_source_prunes_finished_match_and_not_planned` (zápas začatý 6 h+ pred najnovším capture
zmizne z cache aj z plánu, delta nesie `removed`).

## Sémantika trhov

Klasifikované (podľa herného plánu SYNOTtip 2026, č. 000347/2026): futbal 19 (Zápas 1/0/2,
remíza „0“), 24 (handicap), 25 (celkový počet gólov), 27/28 (tímové gólové totals), 64
(1. polčas), 69 ( góly 1. polčasu); hokej 19/24/25/100; basketbal 19/13/182; hádzaná 19/24/25;
tenis/volejbal/stolný tenis 2 (víťaz po setoch, 2-way). Celkovo 20 pravidiel `(šport, typ)` –
v zázname overených 7 futbalových. Neklasifikované: 104 typov (najmä neoverené) – zbierané
však bez porovnania, dôvod v `note`.

## Neznáme, medzery a nepodporované

- Plné zoznamy s GameIds: CDP automat číta športy 28, 31, 2, 41 (`tipos.mjs` SPORTS); ostatné
  športy katalógu sú do zberu vstupujú, keď ich automat žiada – NEOVERENÉ.
- Stránkovanie `GetWebStandardEvents` je implementované (Top/Skip/pass, dedup, koniec dávky), ale
  skutočná veľkosť stránky a počet zápasov športu naživo NEOVERENÉ; `UnpaginatedEventCount` je
  horná hranica. Ak stránky s deklarovaným počtom nesedia, zdroj hlási `complete=False`, `pending`
  a medzeru v `gaps` a nič neodstraňuje (fail closed).
- Strop `synottip_max_pages` (6) × `synottip_page_size` (500) = 3 000 zápasov na šport a dávku;
  väčší katalóg sa nedovezie a prejaví sa ako neukončená dávka (medzera v `gaps`), nie ako tiché
  chýbajúce zápasy.
- Proporcie zoznam vs. detail: plné GameIds nahradzujú detaily, takže `DetailCount` denníkovky
  nie je dostupný pre každý zápas; `complete=False` u zoznamových zápasov je možné.
- Synottip vs. Tipos identita: rôzne stávkovky, zdieľaný systém – most ich nikdy nespája;
  overené offline (host `synottip.sk` vs. `etipos.sk`).

## Ako meranie zopakovať

```sh
W/venv/bin/python -m surebet.ingestion evidence synottip
W/venv/bin/python -m surebet.bookmakers.synottip.tests
```
