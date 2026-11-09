# Report kapacity Tipsport merania

> **Iba lokálna funkčná skúška, nie kapacitný benchmark Tipsportu.** Chrome for Testing
> komunikoval výhradne s `devmock.py` na localhoste. HTTP 403, odmietnutý upgrade a nepokrytá
> zmena ceny boli zámerné podnety mocku; pri skutočnom Tipsporte sa pri odmietnutí test pozastaví.
> Receiver v tejto skúške zdieľal proces s mockom a ovládaním prehliadača. Chrome metriky zahŕňali
> aj ostatné zhodné Chrome procesy; samy nevyjadrujú nároky Tipsportu ani rozšírenia.
> Monitor bol pri vizuálnej kontrole reštartovaný a jeho dátový kanál bol lokálne zablokovaný
> na overenie chyby a obnovy UI. Celkové trvanie nie je dôkaz neprerušenej kontinuity detailov.
> Záznam aj séria zostávajú mimo repozitára; tento súbor je dokumentačný výstup, nie runtime fixture.

- Záznam: /var/folders/xk/8qln7z4d6qz4tdg5bdhxggp40000gn/T/tipsport-capacity-probe-wlg02squ/capture.jsonl (3531 riadkov, 0 preskočených)
- Séria: /var/folders/xk/8qln7z4d6qz4tdg5bdhxggp40000gn/T/tipsport-capacity-probe-wlg02squ/series.jsonl
- Fáza: MOCK – funkčná skúška, nie limit Tipsportu (parameter --phase)

## Súhrn

- Fáza: MOCK – funkčná skúška, nie limit Tipsportu (parameter --phase)
- Trvanie: 569.4 s (zdroj: séria); záznam 606.3 s
- Vzorky série: 250
- Receiver status: CONNECTED 250×
- Zápasy: discovered 111 (séria (maximum zo vzoriek)), loaded 81 (séria (maximum zo vzoriek))
- Testovacie zápasy (záznam): úplná snímka 1×, preukázateľne úplné a bez protidôkazu 0× z 1
- Testovacie zápasy (séria maximum): úplná 1, preukázateľne aktuálna 0

## Zápasy

- discovered_matches: 111 (zdroj: séria (maximum zo vzoriek))
- loaded_matches: 81 (zdroj: séria (maximum zo vzoriek))
- Posledné REST telá v zázname: entities 111 zápasov, odds 81 s aspoň jednou cenovou bunkou
- Séria maximum: discovered 111, loaded 81

## WebSocket odbery a miestnosti

| Zdroj | Generácie | Namespace triedy | Pripojenia | rx/tx (ns) | JOIN_ROOM | frames rx/tx |
|---|---|---|---|---|---|---|
| karta 441858704 – /live (live) | 1 | live 2 | 0 | 1255/0 | 0 | 1255/0 |
| karta 441858705 – /live/zapas/mock-test/8736661 (live) | 1 | live 2, bus 1, lmjpid 1, lmsid 1, mid 1, session 1 | 36 | 1255/21 | 3 | 1255/21 |
| karta 441858706 – /live (live) | 1 | live 2, bus 1, session 1 | 6 | 67/3 | 0 | 67/3 |

- Spolu: 3 zdroje, pripojenia 42, join_requested 3, distinct_join_namespaces 1, duplicitné odbery 2, distinct_match_rooms 1, rooms_with_observed_updates 2
- Rozdiel: žiadané odbery (JOIN_ROOM/ns_seen) 3 (ns_seen správ 42) vs pozorované prijaté aktualizácie: 2 namespace tried mid/lmsid/lmjpid/fmatch s prijatou udalosťou, frames rx 2577, ws_test rámcov 3
- JOIN_ROOM podľa miestnosti: ODDS 3
- rx/tx sa plnia len z heartbeatov; prázdne hodnoty znamenajú, že heartbeat pre daný namespace rx/tx neposlal.

## Aktualizácie a aktuálnosť

- updates_per_second: priemer 5.47, medián 1.94, p95 17.04 (séria (delta counters.updates_received), vzoriek 202)
- Aktualizácie spolu: 1260
- missed_updates: 0 = max(séria measure_lost 0, medzery seq v zázname 0) + séria lost_versions 0
- last_update_age: medián 0.27 s, p95 0.49 s, max 0.52 s (séria (metrics.update_age), n=250)
- drift_rate: 50.0 % (1 nepozorovaných zmien z 2 pokrytých+nepokrytých; kontrolných zápasov 1)

## Testovacie zápasy

- matches_with_full_snapshot: 1
- matches_with_current_full_market: 0
- Testovacie zápasy spolu: 1 (DRIFT – nepozorované zmeny 1×)

### Zápas 8736661 – DRIFT – nepozorované zmeny

- Zdroje (karty): 441858705; rámce 3, UO správy 3
| Čas | Verzia | Bunky | Aktívne bunky |
|---|---|---|---|
| +1.8 s | 100 | 9 | 8 |
| +3.4 s | 100 | 9 | 8 |
- UO oppId: 2; neznáme oppId (mimo prvej snímky) 0: žiadne
- Pokrytie tabuliek (dôkaz pre vedľajšie trhy – rohy, handicapy, polčasy):

| Tabuľka | Bunky | Aktívne | Aktualizované |
|---|---|---|---|
| Rohy - počet | 2 | 2 | 1 |
| Víťaz zápasu | 2 | 2 | 1 |
| Handicap 1. setu | 2 | 2 | 0 |
| Polčasy | 3 | 2 | 0 |

- Drift (súčet susedných kontrolných intervalov): changed 2, covered 1, missed 1; príklady missed: 2768000001

## Chyby a obmedzenia

- http_403: 4× (prvý výskyt +1.1 s, /rest/offer/v1/mock-denied)
- http_429: 0×
- ws_errors: 1× (prvý výskyt +4.3 s, Error during WebSocket handshake: Unexpected response code: 403)
- ws_refused: 1× (prvý výskyt +4.3 s, HTTP 403)
- reconnects: 3 (súčet max(0, ws.open−1) per zdroj (heartbeat))
- measure_lost: 0 (záznam medzery seq 0, séria measure_lost 0)

## Prostriedky

| Ukazovateľ | Maximum | Medián | Vzoriek |
|---|---|---|---|
| Chrome RAM (MB) | 3613.9 | 2511.4 | 250 |
| Receiver RAM (MB) | 63.2 | 37.6 | 250 |
| Receiver CPU (%) | 2.6 | 0.6 | 250 |
| Chrome CPU (%) | 50.3 | 1.9 | 250 |
- Rast chrome RAM: -1159.6 MB/h (lineárna aproximácia prvá→posledná vzorka)

## Úzke miesto (ukazovatele)

_Nasledujúce čísla sú ukazovateľ, nie dôkaz príčiny._

- Rast chrome RAM približne -1159.6 MB za hodinu (lineárna aproximácia).
- Receiver CPU pri špičke 2.6 % (maximum zo série).
- Drift nálezy: 1 nepozorovaných zmien z 2 zmien s kontrolnou snímkou.
- Odbery vs pozorované aktualizácie: 3 JOIN_ROOM, 2 namespace s prijatou udalosťou.

## Čo ešte overiť

- Nulové medzery seq v meracích dávkach nedokazujú, že merací kanál nič nestratil.
- Pripojenie LIVE kanála nie je súčasťou hodnotenia úplnosti testovacieho zápasu; stav receivera over v sérii.
- Prejdi rovnaký scenár s jednou, dvomi a tromi kartami a porovnaj odbery, rx a chyby.
- Nechaj meranie bežať dlhšie (napr. hodinu) a sleduj rast chrome RAM a measure_lost.
- Výpadky a návrat dát simuluj iba proti localhost mocku; na Tipsporte sleduj výpadky pasívne a pri odmietnutí test pozastav.
