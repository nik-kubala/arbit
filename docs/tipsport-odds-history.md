# História kurzov

Dokument opisuje spoločný denník zmien kurzov v receiveri a stránku `/changes` na jeho
prezeranie. Nič z toho nemení pravidlá aktuálnosti ani parser; je to iba ďalší čitateľ už
overených dát. Automatický zber všetkých kurzov (`collector`, `/overview`) do histórie
nezapisuje; opisuje ho `docs/tipsport-coverage.md`.

## Prečo

Kurz sa doteraz zmenil a zmizol: `feed._index_odds` vráti `OddsChange` presne raz a
`hub` si pamätal iba čas poslednej zmeny. História drží tieto zmeny bokom od scannera,
aby sa dali prezerať („ako sa kurz hýbal“) a neskôr analyzovať.

## Kde to je

| Časť | Modul | Úloha |
|---|---|---|
| denník zmien + časové rady | `surebet/tipsport_feed/odds_history.py` | `OddsHistory`: ohraničený denník v pamäti, voliteľný JSONL zápis na disk |
| napojenie na LIVE feed a PRE-MATCH | `surebet/tipsport_feed/hub.py` | `_on_live_change`, `_live_snapshot_history`, `_prematch_history` |
| HTTP a stránka | `surebet/tipsport_feed/receiver.py` | `GET /history`, `GET /changes` |

`OddsHistory` je čistý Python bez siete a drží vlastný `RLock`; NIKDY nesmie siahať na
zámok hubu (volá sa zvnútra `FeedReceiver.accept`, ktorý už beží pod jeho zámkom).
Kľúč identity výberu je `(source, match_id, event_id, opp_id)` — nikdy pozícia v poli
(server bunky recykluje).

## Zdroje zmien

| `source` | Odkiaľ | `usable` | `state` |
|---|---|---|---|
| `live` | LIVE feed z rozšírenia (prehľadová karta) | podľa `feed.needs_resync` | `CURRENT` / `STALE` |
| `prematch` | predzápasová REST snímka (`PrematchFeed`) | vždy `False` | `SNAPSHOT_ONLY` |

Prvá použiteľná LIVE snímka sa zapíše celá (`added`) — bez východiskového bodu by séria
nemala začiatok. Predzápasová snímka sa zapisuje ako `added` s `usable=False`; pravidlá
aktuálnosti sa nezmäkčujú, iba sa zaznamenávajú. Zmena iba čerstvosti (`usable`/`state`)
je bod série, nie zmena ceny: jeden výpadok zdroja by inak zaplavil denník zmien a
vytlačil skutočné pohyby cien. Čerstvosť ostáva viditeľná v tabuľke výberov (stav
posledného bodu série).

Mená (`match`, `market`, `label`, `name`) sa nikdy nedomýšľajú. LIVE položky ich berú z
prehľadovej karty; keď ich zdroj nezná, ostanú `null` (stránka potom ukáže ID).

## HTTP

| Rota | Význam |
|---|---|
| `GET /history?limit=200&since=0&match_id=&source=&usable=1` | najnovšie zmeny (najnovšia prvá), `head` je kurzor pre ďalšie volanie |
| `GET /history?...&series=1` | navyše `selections`: časové rady per výber (`points`, `latest`, `delta`, `usable`) |
| `GET /changes` | stránka: tabuľka výberov so sparkline, tabuľka zmien, filtre (zdroj, `match_id`, len zmeny, len použiteľné, hľadanie) |

`/history` vracia najviac 2000 výberov a `limit` má rozsah 1–2000 (predvolene 200, stránka
žiada 300); pri veľkom počte výberov preto filtruj `match_id`. Stránka obnovuje `/history?limit=300&series=1` a `/coverage` (stav zberača v hlavičke) každé 2 s.

## Spustenie

```bash
# 1) dashboard s pasívnym feedom a históriou; --history pripája zmeny do JSONL
python -m surebet.tipsport_dashboard --record /tmp/tipsport-capture.jsonl \
    --history /tmp/tipsport-odds-history.jsonl

# 2) prezeranie kurzov a ich zmien
open http://127.0.0.1:8765/changes
```

Pred príjmom dát spáruj rozšírenie tokenom podľa [návodu](tipsport-spustenie.md).
Stránka `/changes` je pod Diagnostikou; história pasívneho feedu zostáva oddelená od
aktívneho CoverageStore. Samotný Start zberača neplní pasívny denník.

`--history` je iba doplnkový zápis: keď sa do súboru nedá písať, história v pamäti
funguje ďalej a chyba sa raz zaloguje. Súbor sa pripája (`append`), takže prežije
reštart receivera; formát je jeden JSON objekt na riadok s tými istými poľami ako
`OddsHistory.record`.

## Limity

- História je ohraničená: `max_changes` (20 000), `max_points_per_selection` (200) a
  `max_selections` (5 000); `stats()` hlási `changes_dropped`/`selections_dropped`.
- V pamäti prežije iba počas behu receivera; na trvalé dáta použi `--history`.
- Časové rady sú podľa pozorovaných cien, nie podľa otváracích kurzov; súbor `--history`
  je surový denník zmien, nie štatistika.

## Overenie

```bash
python -m surebet.tests                                    # offline sada (aj tests_odds_history)
python -m surebet.tipsport_feed.tests_odds_history         # história a routy
```

Zmena stránky `/changes` sa overuje v prehliadači: otvor `http://127.0.0.1:8765/changes`
počas bežiaceho LIVE feedu a skontroluj tabuľky, filtre a to, že konzola nemá chybu
(`tab.errors()`); testy JS neparsujú.
