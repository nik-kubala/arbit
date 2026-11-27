# DOXXbet – pokrytie

Posledné meranie: 2026-11-26 · zdroj čísel: záznamy vo fixtures (17.–18. 11. 2026)

## Zhrnutie

CDP cesta mapuje všetky zápasy, trhy a výbery zo zaznamenaných odpovedí bez straty. Bežný
zoznam (1 346) obsahuje 1 212 PREMATCH a 134 LIVE; PREMATCH zdroj exportuje len 1 212 PREMATCH (tabuľka nižšie).
LIVE detail hokej nesie 99 natívnych trhov (101 v kontrakte, uf:1 a uf:443 = 1X2 + dvojtip)/296 výberov a 26 trhov so
sémantikou, ale CDP zdroj ho neexportuje. Živá kapacita a čerstvosť neboli zmerané; detaily sú potvrdené len pre zápas z `wanted/hot` rebríka kolektora.
Z 1 212 PREMATCH zápasov prehľadu ide do arbitráže 365 (hokej a basketbal 1X2 riadny čas + dvojtip, basketbalový
víťaz vrátane predĺženia, tenis, volejbal a stolný tenis víťaz); futbal (510 trhov) a hádzaná (31) ostávajú bez
sémantiky – chýba dôkaz riadneho času („Sémantika trhov“ a „Audit záznamu podľa športov“).

## Overené športy, súťaže, zápasy a trhy

| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
|---|---|---|---|---|---|---|---|---|
| offers-prematch | 1212 (0) | 24 | 246 | 1313 | 19 | 5260 (5090) | 560 (5) | 365 / 554 / 1403 |

### offers-prematch

- Športy (natívny → scanner): `Americký futbal` → NEZMAPOVANÝ, `Bandy` → NEZMAPOVANÝ, `Basketbal` → basketball, `Bedminton` → NEZMAPOVANÝ, `Bejzbal` → NEZMAPOVANÝ, `Bojové športy` → NEZMAPOVANÝ, `E-Sport` → esports, `Futbal` → soccer, `Futsal` → NEZMAPOVANÝ, `Golf` → NEZMAPOVANÝ, `Hádzaná` → handball, `Kriket` → NEZMAPOVANÝ, `Motoršport` → NEZMAPOVANÝ, `Ostatné stávky` → NEZMAPOVANÝ, `Rugby` → NEZMAPOVANÝ, `Snooker` → NEZMAPOVANÝ, `Squash` → NEZMAPOVANÝ, `Stolný tenis` → tabletennis, `Tenis` → tennis, `Volejbal` → volleyball, `Zimné športy` → NEZMAPOVANÝ, `Ľadový hokej` → icehockey, `Šach` → NEZMAPOVANÝ, `Šípky` → NEZMAPOVANÝ
- Kľúče trhov v arbitráži: `dc` 189, `h2h_regtime` 189, `h2h` 176
- Vyradené zápasy: `no_engine_markets` 546, `sport_unmapped` 233, `no_participants` 68
- Vyradené trhy: `unclassified` 541, `market_suspended` 6
- Trhy bez sémantiky: 1 typov; najčastejšie (typ, počet, príklad – dôvod): `uf:1` 541× (Výsledok – settlement_unverified:uf:1)
- Zápasy len s čiastočným zoznamom trhov: 1212
- Menej trhov, než stávkovka uvádza: [{'fixture': '72044029', 'declared': 905, 'collected': 0}, {'fixture': '76625409', 'declared': 612, 'collected': 0}, {'fixture': '76348431', 'declared': 476, 'collected': 0}, {'fixture': '80144192', 'declared': 360, 'collected': 1}, {'fixture': '80144197', 'declared': 348, 'collected': 1}, {'fixture': '82703739', 'declared': 332, 'collected': 1}, {'fixture': '80265353', 'declared': 331, 'collected': 1}, {'fixture': '81798798', 'declared': 313, 'collected': 1}, {'fixture': '82830948', 'declared': 312, 'collected': 1}, {'fixture': '82703730', 'declared': 307, 'collected': 1}]

`no_participants` 68 = riadky katalógu bez dvojice tímov (`EventChanceTypeID=0`, názov je súťaž, napr.
„Liga majstrov UEFA 26/27“, `EventType=special`); DOXXbet ich sám počíta do `EventCount` športu, takže to nie je
chyba parsovania, len sa nedajú stávkovať ako zápas. Ďalších 21 takých riadkov má neznámy šport (počítajú sa
do `sport_unmapped`). `sport_unmapped` 233 = športy, ktoré scanner nepozná (bojové športy, bedminton, kriket,
šípky…). Obe sú správne.

Hokejové detaily (`detail-hockey*`) sú LIVE zápasy: CDP zdroj ich nezverejňuje (INFO.live=False), mapovanie
overujú testy `test_recorded_counts`, `test_detail_semantics_uf406_uf412` a `test_hockey_period_markets`
(rovnaký kód platí pre PREMATCH detail).

## Audit záznamu podľa športov

PREMATCH časť záznamu `offers-prematch` (1212 riadkov = 1212 udalostí) rozobratá po športoch; „bez trhu“ =
riadok katalógu s `EventChanceTypeID=0`, „do arbitráže“ = zápasy, ktoré prejdú mostom (`bridge.describe`).

| Natívny šport (SportID) | Zápasy | bez trhu | Trhy | So sémantikou | Do arbitráže | Prečo nie |
|---|---|---|---|---|---|---|
| Futbal (54) | 559 | 48 | 510 | 0 | 0 | `uf:1` trojcestný – chýba dôkaz riadneho času |
| Tenis (58) | 137 | 4 | 133 | 133 | 131 | 2 zápasy majú jediný trh pozastavený |
| Ľadový hokej (53) | 118 | 8 | 220 | 220 | 110 | – |
| Basketbal (50) | 87 | 6 | 162 | 162 | 79 | 2 zápasy majú oba trhy pozastavené |
| Bojové športy (96) | 53 | 0 | 53 | 0 | 0 | šport nie je v `semantics.SPORTS` |
| Bedminton (73) | 50 | 0 | 50 | 0 | 0 | šport nie je v `semantics.SPORTS` |
| Hádzaná (52) | 32 | 1 | 31 | 0 | 0 | `uf:1` trojcestný – chýba dôkaz riadneho času |
| Volejbal (55) | 31 | 0 | 31 | 31 | 31 | – |
| Kriket (70) | 26 | 0 | 26 | 0 | 0 | šport nie je v `semantics.SPORTS` |
| Zimné športy (195) | 24 | 4 | 20 | 0 | 0 | šport nie je v `semantics.SPORTS` |
| Šípky (60) | 22 | 0 | 22 | 0 | 0 | šport nie je v `semantics.SPORTS` |
| Stolný tenis (82) | 14 | 0 | 14 | 14 | 14 | – |
| Rugby (167) | 14 | 0 | 14 | 0 | 0 | šport nie je v `semantics.SPORTS` |
| Bejzbal (49) | 12 | 1 | 11 | 0 | 0 | šport nie je v `semantics.SPORTS` |
| Squash (93) | 7 | 0 | 7 | 0 | 0 | šport nie je v `semantics.SPORTS` |
| Golf (62) | 6 | 6 | 0 | 0 | 0 | šport nie je v `semantics.SPORTS` |
| Americký futbal (61) | 4 | 1 | 3 | 0 | 0 | šport nie je v `semantics.SPORTS` |
| Motoršport (183) | 4 | 4 | 0 | 0 | 0 | šport nie je v `semantics.SPORTS` |
| Futsal (63) | 3 | 0 | 3 | 0 | 0 | šport nie je v `semantics.SPORTS` (futsal nie je futbal) |
| Ostatné stávky (143) | 3 | 3 | 0 | 0 | 0 | šport nie je v `semantics.SPORTS` |
| Bandy (48) | 2 | 0 | 2 | 0 | 0 | šport nie je v `semantics.SPORTS` (bandy nie je hokej) |
| Snooker (64) | 2 | 2 | 0 | 0 | 0 | šport nie je v `semantics.SPORTS` |
| E-Sport (178) | 1 | 1 | 0 | 0 | 0 | jediný PREMATCH riadok je uzol katalógu |
| Šach (75) | 1 | 0 | 1 | 0 | 0 | šport nie je v `semantics.SPORTS` |

Súčet: 1 212 zápasov = 365 do arbitráže + 546 `no_engine_markets` + 233 `sport_unmapped` +
68 `no_participants`. `no_engine_markets` 546 = futbal 510 (`uf:1` bez dôkazu) + futbal 1 (bez trhu)
+ hádzaná 31 + tenis 2 a basketbal 2 (jediné trhy pozastavené). Všetkých 16 nemapovaných športov naozaj
nie je v `semantics.SPORTS` – žiadny šport, ktorý scanner pozná, nechýba v `mapping.SPORTS`.

Katalóg (`menu-prematch.json.gz`) deklaruje 1 346 udalostí v 24 športoch a globálny `GetOfferList` nesie
presne 1 346 riadkov, po športoch zhodne (napr. Futbal 590 = 590, Tenis 174 = 174, Hokej 124 = 124).
Menovateľ na úrovni udalostí je teda nezávisle potvrdený; na úrovni trhov ho prehľad neposkytuje (nesie
len hlavný trh, `Fixture.declared_markets = SideBet + 1`), preto „Zápasy len s čiastočným zoznamom trhov: 1212“.

## Dôkazy úplnosti

PREMATCH: menu deklaruje 1 346 udalostí / 24 športov, globálny zoznam nesie 1 346 riadkov (1 212 PREMATCH
+ 134 LIVE) – zhoda po športoch, viď „Audit záznamu podľa športov“. Detail-hokej 99 trhov. Zoznamy nie sú
detailné pokrytie (len hlavný trh). LIVE: CDP nezbiera (`live=0` + PREMATCH filter). Dôkaz úplnosti
katalógu na úrovni trhov nie je; `Coverage.complete=False`. Živý rebrík doxx.mjs (40 min simulácia, 200 zápasov,
5 horúcich) udržal hot ≤20 s a ostatné ≤10 min pri 1,2/s; pri 467 zápasoch a 60 horúcich to neplatilo
(pozri „Čerstvosť a obnova“) – simulované, nie živá kapacita.

Hodnoty, ktorými sa nedá vysvetliť živé meranie (442 zbieraných udalostí vs. 208–220 spôsobilých), sú
v zázname merateľné len ako mechanizmus: spôsobilosť vyžaduje otvorený, nezačatý zápas s dvoma účastníkmi
a hlavným trhom s doloženým významom. V zázname prejde 365 z 1 123 skutočných PREMATCH udalostí (32,5 %);
v štyroch športoch, ktoré zberač vôbec sťahuje (`BetradarSportID` 1/4/5/23 = futbal/hokej/tenis/volejbal),
je to 274 z 785 (34,9 %) – futbal je celý mimo. Pomer zo živého behu (47–50 %) znamená, že v ten deň bola
ponuka posunutá k hokeju/tenisu/volejbalu; presný menovateľ toho behu v repozitári nie je (žiadny záznam
z neho), preto sa nedá prepocet overiť, len vysvetliť.

## Dostupné verzus zbierané

Kolektor trimDoxx necháva zoznam na športy 1/4/5/23 (`BetradarSportID`) a trh `Výsledok`; collect_all=true je
nutný pre plný raw tvar (bez neho detail nemá SportID/LiveBetting a odmieta sa). Detaily len pre
`wanted/hot` (plán brány). Cap 1,5/s limituje potvrdenie; branch nameral potrebu 4,36–22 HTTP/s
pre plné potvrdenie – nedostatok sa priznáva, nie kryje. Coverage.gaps to uvádza.

## PREMATCH a LIVE

PREMATCH: zoznamy + detaily z `wanted/hot`, overené na záznamoch (pre-match hokej detail 99 trhov).
LIVE: CDP nezbiera; natívna vetva by mohla, ale nie je na tejto ceste (`INFO.live=False`).

## Čerstvosť a obnova

`max_age=600 s` (PREMATCH vetva branchu). Zoznamy ~15 s, hot detaily 15 s – najviac `hotLimit`
(štvrtina stropu, pri 1,2/s päť zápasov; plán posiela 60 horúcich) –, ďalší 45 s/4 min/6 min
(doxx.mjs rebrík). Simulácia 467 zápasov pri 1,2/s (60 min): bez stropu horúcich 25 % zápasov
s detailom mladším ako 600 s (p90 medzera 2109 s), so stropom 78 % (p90 825 s); pri nasadenom
`doxx_rps=1` 57 % → 72 %. Čerstvosť teda limituje strop a počet zápasov, nie rebrík.
Pri 467 zápasoch a 1,2/s sa do 600 s zmestí len `rate × 600 s ≈ 720` obnovení, t. j. rebrík
45 s/240 s pre prvých 60 zápasov už berie čas ostatným. Obnova pri výpadku: nová snímka (resync),
staršia capture neprepíše novšiu.
Testy: `test_cdp_stale_capture_does_not_overwrite_newer`, `test_cdp_plan_wanted_hot_and_resync`,
`test_cdp_finished_matches_pruned_and_not_planned` (zápas začatý 6 h+ pred najnovším capture zmizne
z cache aj z plánu, delta nesie `removed`).

## Sémantika trhov

Každé pravidlo má dôkaz zo záznamu v `mapping.RULES` (a v `Market.extra.semantics_evidence`):

| Natívny typ | Šport | Význam | Dôkaz |
|---|---|---|---|
| `uf:406` | hokej | víťaz vrátane predĺženia a nájazdov | ToolTip „Konečný výsledok - … vrátane predĺženia“ |
| `uf:412` | hokej | počet gólov vrátane predĺženia | rovnaký ToolTip + ParamLimit = názov |
| `uf:219` | basketbal | víťaz vrátane predĺženia (riadny čas nesie `uf:1`) | názov „Výsledok (Vrátane predĺženia)“, DUO 1/2, ten istý zápas má `uf:1` TRIO s X |
| `uf:1` | hokej, basketbal | 1X2 riadny čas + dvojtip (rozdelené, dvojtip `<id>/double`) | tip X: v týchto športoch remíza vzniká len po riadnom čase; v hokeji navyše samostatný uf:406 s predĺžením v tom istom detaile |
| `uf:186` | tenis, volejbal, stolný tenis | víťaz zápasu | DUO 1/2 bez predpony úseku (úseky majú vlastné typy, napr. uf:443) v športe bez remízy |
| `uf:11` | hokej | stávka bez remízy, riadny čas | ToolTip „Ak udalosť skončí remízou, stávky sú anulované“ + remíza len po riadnom čase |
| `uf:18` | hokej | počet gólov riadny čas | bez ToolTip vedľa uf:412 s rovnakými čiarami a ToolTip predĺženia |
| `uf:443` | hokej | výsledok tretiny (1X2 + dvojtip) | názov „3. Tretina - Výsledok“, TRIO 1/X/2 + 1X/12/X2; obdobie je v názve, typ musí s názvom súhlasiť |
| `uf:459` | hokej | stávka bez remízy v tretine | názov „3. Tretina - Výsledok bez remízy“ + ToolTip anulovania pri remíze, DUO 1/2 |
| `uf:446` | hokej | počet gólov v tretine | názov „3. Tretina - Počet gólov 1|2“, ParamLimit „ako 1|2“ = čiara z názvu, tipy 1=Viac/2=Menej |
| `uf:452` | hokej | obaja dajú gól v tretine | názov „3. Tretina - Oba tímy dajú gól“, tipy 1=Áno/2=Nie |

Pri `uf:1`/`uf:443` sa víťaz (presne 1/X/2) klasifikuje aj vtedy, keď záznam dvojtipy neponúka (LIVE basketbal
82838536, 82838660 a hádzaná 83129680 majú len 1/2/X); dvojtip vznikne len pri úplnej sade 1X/12/X2. Výber
mimo týchto kódov ruší celý trh (test `test_hockey_period_markets`, `test_result_without_double_chance`).

Overené orákulom: `test_legacy_equivalence_main_markets` – starý parser `providers/extension.parse_doxx`
vydá pre hokej 1X2 riadny čas a víťaza tenis/volejbal rovnaké ceny (≥ 250 porovnaných trhov).

**Neklasifikované a čo presne chýba:**

- **Futbal `uf:1` (510 trhov) a hádzaná `uf:1` (31)**: trojcestný „Výsledok“ s remízou. V hokeji a basketbale
  ten istý typ vieme doložiť ako riadny čas, lebo záznam má vedľa neho predĺženie (`uf:406`, `uf:219`).
  Vo futbale a hádzanej predĺženie v ponuke hlavného trhu nie je, takže „Výsledok“ môže byť 90/60 min
  aj vrátane predĺženia (pohár). Chýba: článok herného plánu DOXXbetu o riadnom hracom čase trhu „Výsledok“
  (dokument v repozitári nie je; stiahnutie z doxxbet.sk je prevádzka voči stávkovke a čaká na súhlas),
  alebo detail futbalového/hádzanového zápasu s pohárovou ponukou (postup/predĺženie) a jeho výsledkom.
  Starý parser futbal mapoval bez dôkazu – legacy stopa, nie dôkaz.
- **E-Sport `uf:1` (11 LIVE)**: trojcestný výsledok v športe, ktorý v `semantics.SPORTS` remízu ani
  trojcestný výsledok nemá; dôkaz o význame chýba a engine ho nepodporuje.
- **Hokejové handicapy `uf:14` (3-way 0:1/1:0) a `uf:16`/`uf:460` (−3.5/+3.5, +1/−1)**: chýba dôkaz, ktorá
  strana je v názve prvá (domáci vs. favorit) a aký je znak čiary; čiary sa v názve aj `ParamLimit` líšia
  v poradí (`-3.5` vs. `+1`), takže znamienko ani stranu nemožno doložiť. Bez toho hrozí falošná arbitráž
  (prehodené strany).
- **Tímové počty `uf:19`/`uf:20` a `uf:447`/`uf:448`**: strana je v názve (presná zhoda s účastníkom), ale
  chýba dôkaz, či počítajú predĺženie (riadny čas vs. vrátane) – v hokeji rozhodujú nájazdy.
- **Hokej `uf:29` (obaja dajú gól v zápase), `uf:26` (nepárny/párny), `uf:21`/`uf:24` (presný počet gólov),
  `uf:15` (víťazný náskok), `uf:431` (presný výsledok), `uf:7` (zvyšok zápasu), `uf:30`/`uf:31`/`uf:184`
  (kto dá gól), `uf:37`/`uf:35`/`uf:429`/`uf:426` (kombinácie), `uf:432`–`uf:440` (tretiny, séria)**:
  chýba dôkaz rozsahu (predĺženie) alebo ide o kombinácie/intervalové trhy, ktoré engine v tomto význame
  neporovnáva. Zostávajú v kontrakte s poznámkou.
- **Neznáme športy** (16 natívnych, 233 zápasov): scanner pre ne nemá pravidlá trhov (`semantics.SPORTS`).

## Neznáme, medzery a nepodporované

Živá kapacita/čerstvosť; trimDoxx vs. collect_all v produkcii; virtuálne športy 153 a Golden League;
outright menovateľ; LIVE vetva na CDP; herný plán DOXXbetu (riadny čas futbal/hádzaná, znamienko
hokejových handicapov, predĺženie tímových počtov).

## Ako meranie zopakovať

`W/venv/bin/python -m surebet.ingestion evidence doxxbet` · `W/venv/bin/python -m surebet.bookmakers.doxxbet.tests`
