# Niké: 317 dvojíc v historickom inventári a 25 športov v novšej snímke

Snímka: `market-inventory-production.json` @1796145279.0471754 (1. 12. 2026 18:14 CET).
Zámerne bez nových sieťových požiadaviek; všetko z existujúcich dôkazov.

## Pravidlá (finálny stav po review)

- Futbal: 17 typov (`RULES`) + `109` (osobitný, engine_unsupported). Bez zmien.
- `SPORT_RULES`: **69** kľúčov `(sport, type)` v `mapping.py` — hokej 24, basketbal 18, tenis 11,
  hádzaná 11, volejbal 4, stolný tenis 1. Počet pokrytých dvojíc historického inventára: **87 zo 317**
  (pred review 97; basketbal 174/178/183/422 a 6 volejbalových typov vypadli — OT/golden-set bez dôkazu).
- Partial double (`double="partial"`): neúplná dvojtipová sada (bez „12“) ide ako surový
  neklasifikovaný `<id>/double` (výbery sa nezahodia, nič neexportuje); plná trojica vysiela
  klasifikovaný dvojtip. V replayi sa 400 dvojtipov zachovalo bez sémantiky.
- Celé čiary nových športov bez dôkazu push-vrátenia sa zamietajú (`half_only`), dôvod
  „nepodporovaná čiara alebo nesúlad parametrov a tipov“ (merané 2 349 trhov).

## Merané same-input replay (capture classification-input-NikeSK.ndjson @1796150322, 1. 12. 19:38 CET)

Definitívne čísla z loopback replayu (`replay-loopback-audit.json/.md` v evidence; populácia
49 093 natívnych stávok / 1 049 zápasov / 25 športov / 358 dvojíc šport-typ; replay výstup
50 686 trhov vrátane 1 593 emitovaných /double). Oracle = production (všetky trhy capture majú
doklad detailu). Žiadna extrapolácia — menovateľ je celá populácia.

| Šport (id) | Natívne stávky | Typy | Natívne klasifikované pred → po | Výstupné klasifikované po | Engine kľúč po |
|---|---:|---:|---:|---:|---:|
| Futbal (1) | 28 675 | 112 | 10 466 → 10 466 | 11 083 | 11 032 |
| Hokej (3) | 13 874 | 66 | 0 → 6 692 | 7 204 | 7 204 |
| Basketbal (5) | 3 121 | 43 | 0 → 1 851 | 1 851 | 1 851 |
| Tenis (7) | 1 639 | 18 | 0 → 1 310 | 1 310 | 1 310 |
| Volejbal (13) | 615 | 15 | 0 → 122 | 122 | 122 |
| Hádzaná (11) | 488 | 20 | 0 → 331 | 395 | 395 |
| Stolný tenis (61) | 28 | 1 | 0 → 28 | 28 | 28 |
| Esporty (174/175) | 255 | 16 | 0 → 0 | 0 | 0 |
| Biatlon (59) | 36 | 7 | 0 → 0 | 0 | 0 |
| Ostatné nepodporované | 362 | 60 | 0 → 0 | 0 | 0 |
| **Spolu** | **49 093** | **358** | **10 466 → 20 800** | **21 993** | **21 942** |

Z 50 686 výstupných trhov má 21 993 sémantiku a 21 942 aj kanonický kľúč;
21 588 má otvorený trh a platné otvorené výbery **pred** kontrolou čerstvosti, identity a vyrovnania.
Zvyšných 28 693 nemá sémantiku. Dôvody: typ bez pravidla 25 024; čiara alebo nesúlad 2 349;
promo 422; neúplná dvojtipová sada 400; nevyriešený zlatý set 360; OT v 2. polčase alebo Q4 138.
Kľúč enginu nemá 51 klasifikovaných futbalových `109` (OT víťaz). Mapovanie celého vstupu v
audite trvalo 416 ms na jednom vlákne. Peer prekryv kľúčov je samostatný výsledok, nie settlement dôkaz.

## Historický inventár (snímka 18:14, pred review — len kontext, nie cieľové čísla)

| Sport | Typy inventára | Typy s pravidlom (po review) | Trhy inventára | Zvyšok bez pravidla |
|---|---:|---:|---:|---:|
| Futbal (1) | 108 | 18 | 9843 | 4681+ |
| Hokej (3) | 67 | 24 | 6688 | zvyšok |
| Basketbal (5) | 43 | 18 | 1783 | zvyšok |
| Tenis (7) | 18 | 11 | 1605 | zvyšok |
| Hádzaná (11) | 20 | 11 | 504 | zvyšok |
| Volejbal (13) | 15 | 4 | 351 | zvyšok |
| Stolný tenis (61) | 1 | 1 | 32 | 0 |
| Esporty + ostatné | 45 | 0 | 562 | všetko |
| **Spolu** | **317** | **87** | **21 263** | — |

Pôvodná projekcia 11 890 (55,9 %) je ZASTARANÁ — počítala pre-review pravidlá a hornú hranicu
ordinary variantov; nenahradzujeme ju inou projekciou, lebo same-input replay už meria priamo
(vyššie). Inventárna snímka bola navyše sparsovaná o neúplné detaily (21 263 vs 49 093 natívnych
stávok warm capture) — percentá z nej by boli zavádzajúce.

## Typy za športom (hold = bez pravidla; dôvod je blok)

### Hokej (hold 43 typov)
Hráčske trhy 5323/11237/10879/11235 (1763 trhov — kontrakt nemá hráča/účast);
`2510` 297 (OT vs SO nerozlíšené kanonickým `overtime`); presný výsledok 3115/3116/3121;
kombinácie 3134; interval 3185; umiestnenia 3182/3184/4131/4132/4133/4134 (oba-tímy/tretina
forma, nerozoznaná v pravidlách); góly BTTS-tretiny 3184+; 327–334/349/357/358/404/632–634/
10448/5650–5652/816/817/2476/2553/326 (strely, tresty, presilovkové góly, pár/nepár, 1./posledný
gól, trestné strieľanie); 326/5660/3091/10330/3091 (pár, promo, postup, celkovo).

### Basketbal (25 typov bez pravidla)
Hráčske 4095/3837/3836/5362/9966/9965 (453 trhov); 188/5239 (polčas a zápas);
10321/656/10324/10320 DNB — 100% `special` variant v snímke (auto-hold, nie pravidlo);
kombinácie 10323/10328/10329; margin 10432; maximá 10433–10435; najvyššia štvrtina 10429;
174/183 (2. polčas) a 178/422 (Q4) bez dôkazu, či daný natívny trh pripisuje OT; 5663 promo.

### Tenis (hold 7 typov)
238 presný výsledok; 416 1.set a zápas / 4399 zápas+gemov (kombiná); 649/650 vyhrať aspoň set;
5409 prvý set alebo zápas; 746 kanár.

### Hádzaná (hold 9 typov)
5241 bez remízy (18× `special`); 203 1.polčas a zápas; 5238 1.polčas alebo zápas; 10594
celkový víťaz (dlhodobá); 10316/10342 výsledok+góly/víťazný rozdiel; 208 pár/nepár; 215
polčas s viac gólmi; 5661 Superšanca.

### Volejbal (11 typov bez pravidla)
220 presný výsledok; 11077 1.set a zápas; 11078/11079 aspoň set; 234 alternatívny počet setov
(3/4/5 bez čiary). Setové a bodové počty aj handicapy zostávajú bez pravidla, kým chýba doklad,
ako sa na nich účtuje zlatý set.

### Futbal (hold 90 typov, bez zmeny)
Hráčske (5232/10391/11919/11931/11906–11929…), presné výsledky (117/118/3099/9982/9983),
kombinácie (115/116/810/3128/3731), rohy/karty (2403/4109/751/4110–4112/4164–65/4167–68/
4113–4117/4124/4127/137/4113…), góly/podmienky (113/120/121/123/124/126/168/169/376/379/
380/381/4419–4424/747–749/765–767/152/153/146/114/131/375/3725/3726/3729/11854–55/4149/
5659). Futbalové správanie nezmenené — dostatočný dôkaz nového typového pravidla nie je.

### Esporty (hold: všet 19 typov)
11486/11502 víťaz zápasu NEklasifikovaná: BO formát, walkover/mapa, súpiska, zrušené mapy
bez dôkazu (uzavretá výskumná poznámka). Valorant 11849 bez mapovania športu.

### Ostatné športy (hold 40 typov / 299 trhov)
Snooker 373/316/453/4877; šípky 2560; vodné pólo 5667/5669; bandy 2770/2772; futsal
2780/2781; florbal 2747; rugby 371; bojové 3166; box 4516; kriket 2777; squash 3049; šach
4445; spoločenské 12062/10360; americký futbal 369/10657/10658/10819/11706; šťastné
DLHODOBÉ A NESTANDARDNÉ PNUKY.

### 25. šport = 59 `/biatlon` (meraný v capture 19:38)
Šport 59 je v loopback capture 19:38: 36 natívnych stávok / 7 typov (368/254/255/2582/3782/3816/3817).
Baseline 19:48 hlási 3 zápasy / 33 trhov. Slug `/biatlon` nie je v `SPORTS` a žiadne `(sport, typ)`
pravidlo ho nepokrýva — replay zmeral 0 klasifikovaných, dôvody presne podľa mappera:
poznámka „natívny typ pre tento šport nemá overený význam“, engine „šport None nemá pravidlá trhov“.
Pasívne: žiadne nové pravidlo, žiadna zmena zberu; trhy sa zbierajú a ostávajú bez sémantiky
(fail-closed). Per-trh stavy a ceny sú v `replay-loopback-audit.json` (`rows` so `sport: null`,
typy 59|*).

## Oddelenie: klasifikácia vs overené príležitosti — presné dôvody (eligibility ladder)

Ladder implementovaný a meraný v `replay_nike_classification.py` (evidence):

1. **R1 nazbierané** — trh je v kontrakte (všetko sa zbierá, nič sa nefiltruje).
2. **R2 sémantika rozpoznaná** — pravidlo existuje a záznam prešiel kontrolami mappera.
   Dôvody vyradenia medzi R1→R2 (presný text poznámky mappera):
   - „špeciál/variant nemá overené pravidlá“ — promo/boost variant sa nikdy nepreklápa na obyčajný trh;
   - „neúplný natívny detail“ — zápas bez úplného detailu nemá doklad obsahu trhu;
   - „natívny typ pre tento šport nemá overený význam“ — dvojica (šport, typ) bez pravidla
     (hold bloky vyššie + šport 59 + všetky esporty);
   - „neočakávané natívne výbery“ — sada tipov nesedí s rolou pravidla (súborové sady sa môžu
     po review zmeniť — presný stav znie vždy podľa aktuálneho `mapping.py`, nie podľa tohto textu);
   - „nepodporovaná čiara alebo nesúlad parametrov a tipov“ — čiara mimo polovej/celej množiny,
     betParams ≠ popisy tipov, zlá orientácia handicapu alebo tímový trh menujúci iný tím.
3. **R3 (medzikrok)** — natívne rozpoznanie neznamená engine kľúč: `engine_market` odmietne
   s presným dôvodom (napr. futbalový 109 „soccer: winner/2 match overtime scanner neporovnáva“,
   neplatná čiara jednotky, kombinácia obdobia/rozsahu mimo pravidiel športu).
4. **R4 kanonický kľúč** — trh má kľúč scannera; stále ide len o porovnateľnosť významu.
5. **R5 diagnosticky použiteľný** — trh `open` a všetky výbery `open` s platným kurzom; osobitne
   sa rátajú výbery bez kurzu vôbec (`price_none`) a výbery/trhy so stavom suspended/closed.
   Bez ohľadu na to stále platia continuity/identity/freshness brány enginu.
6. **R6 overená príležitosť s Niké: 0 v replayi.** Páry Niké nemajú schválený strict
   settlement profil (`surebet/settlement_rules.py`); podobná sémantika ani kľúč túto bránu
   nenahrádza. Samostatná neistota: §13.3 bod 5 HP 000836/2026 obsahuje ustanovenie o
   kombináciách zaručujúcich výhru. Nie je doložené, či zahŕňa samostatné stávky v rôznych
   stávkovkách. To nie je dôkaz zákazu a aplikácia podľa tejto klauzuly nerozhoduje.

Merané finálne čísla (loopback replay): 50 686 → 21 993 → 21 942 → 21 588.
Detailné tabuľky jednotlivých typov a trhov:
per-market riadky: `replay-loopback-audit.md/.json` v evidence adresári. Oracle aj production
ladder sú v tomto capture identické (všetky trhy majú doklad detailu); pri chladnom stave by sa
production ladder od oracle líšil o trhy bez detailu.

- Prekryv peer kľúčov: hokej `h2h_regtime` Fortuna 76/Synot 155/Stake 83; tenis výhra
  Fortuna 281/Synot 80/Stake 62; basketbal `h2h_regtime` 65/134; volejbal/tabletennis RT
  kľúče existujú; detailný per-kľúč prekryv z replayu je v `replay-inventory-audit.md`.
  Prekryv kľúča NIE JE zhoda udalostí ani dôkaz surebetu.
- Žiadne identity/čerstvosť/settlement zmeny.

## Súbory a replay

- `surebet/bookmakers/nike/mapping.py` (SPORT_RULES, scope/unit, partial double)
- `surebet/bookmakers/nike/tests.py` (`test_extra_sports_*` ×3)
- `surebet/bookmakers/nike/fixtures/prematch-extra.json.gz`: 12 zápasov, 91 výstupných
  trhov, 76 klasifikovaných. `python -m surebet.bookmakers.nike.tests` overuje aj rozsah,
  výbery, orientáciu tímu, čiary, zachovanie neznámych trhov a nezmenený futbal.
- Same-input replay nad produkčnými snímkami (evidence adresár
  `surebet-scanner-evidence/nike-changes-20261201/`, návod `REPLAY-README.md`):
  `PYTHONPATH=<worktree> python3 replay_nike_classification.py inventory` (offline, vzorky);
  po schválenom loopback výbere `bash capture_loopback_snapshot.sh` a režim `loopback`
  s `--peer` pre Fortuna/Synottip/Stake — plná populácia, žiadna extrapolácia.

## Prostredie

Implementácia je v samostatnej vetve `feat/nike-market-classification`. Vstup replayu bol
jednorazovo načítaný z interných PREMATCH exportov; testy neposielali požiadavky stávkovkám.
