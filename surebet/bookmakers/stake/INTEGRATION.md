# Stake – integrácia

Adaptér: `surebet/bookmakers/stake/` · identita kurzov `Stake` (rodina `Stake`) · web https://stake.com/
Stav: overené na syntetických záznamoch · posledné overenie 24. 11. 2026
Samostatné prevádzkové verdikty a ich rozsah: `VERIFICATION.md` (súhrnný stav ich nenahrádza).

## Čo adaptér zbiera

PREMATCH, štyri športy, ktoré zberač `tools/bet365-cdp/stake.mjs` vôbec číta (`SPORTS`): futbal, hokej,
tenis, volejbal. LIVE sa nezbiera (`INFO.live=False`) – zberač je prematch automat a GraphQL dotazy
`fixtureList(type: active)` vracajú prematch ponuku.

Dva režimy jedného zdroja `prematch`:

- **ľahký zoznam** (`|l`, raz za ~5 min): všetky turnaje športu a ich zápasy – slug, začiatok, mená.
  Vznikne katalóg bez kurzov (`markets=()`, `complete=False`).
- **plné kurzy** (`|f`): trhy a kurzy tých istých zápasov. Turnaje z plánu (`wanted.stake`) sa obnovujú
  každých ~20 s (`stake_full_sec`); ostatné objavené turnaje číta zberač **sám** vlastnou rotáciou
  (najstaršie prvé, najviac `stake_full_batch` turnajov za okno `stake_all_sec`, turnaje z plánu sa do
  rotácie nepočítajú) – plán je priorita, nie
  podmienka. Zberač
  posiela len skupiny a šablóny z `GROUPS`/`KEEP` (rovnaké čísla ako `WANTED_TPL` v legacy
  `surebet/providers/stake.py`), preto je odpoveď **podmnožina** ponuky – `complete=False` aj tu.

Výbery nemajú v skrátenom tele mená, len natívne `extId` a kurz, takže `Selection.name` = `extId`
(nevymýšľame názov). Trhy bez doloženého vyhodnotenia sa zbierajú, ale ostávajú bez `semantics` a s
`note` – arbitráž ich neporovnáva.

## Objavovanie zápasov a trhov

Reťazec je v zberači, nie v Pythone (adaptér dostáva hotové odpovede):

1. `Q_DISCOVER`: `slugSport(sport){categoryList(type:active,limit:200){slug tournamentList(type:active,limit:100){slug fixtureCount}}}`
   – zoznam turnajov; stránkovanie nie je, koniec = prázdny `categoryList`/`tournamentList`.
2. `Q_LIGHT`/`Q_FULL`: `slugTournament(sport,category,tournament){fixtureList(type:active,limit:50,offset:N){…}}`
   – zápasy turnaja. Prechod stránkuje po 50 (`offset`), koniec = stránka kratšia než 50 alebo strop
   `stake_pages` (default 4 = 200 zápasov/turnaj); strop ukončený plnou stránkou znamená **neúplný
   prechod** (nič sa nemaže, diera v `Coverage.gaps`). Každá stránka ide do brány s `{page, more, pass}`;
   ceny každej stránky `cdp_source` prevezme hneď (najnovšie capture vyhráva), ale **odstránenia** (nahradenie
   turnaja) urobí až po celom prechode 0..page (`_page`/`_merge`). Panel (bez plánu brány) posiela dnešný tvar:
   jedna požiadavka, bez `offset`.
   Aj v bráne ide **prvá stránka overeným dotazom bez `offset`** (`Q_LIGHT`/`Q_FULL`); `offset` sa pridá až od
   druhej stránky (`Q_*_P`). Ak by schéma `offset` pri `slugTournament.fixtureList` odmietla, zlyhajú len ďalšie
   stránky – prechod sa nespojí a nič sa nemaže, prvých 50 zápasov sa zbiera ako doteraz.
3. `Q_FULL`: to isté plus `groups(groups:$groups){name templates(includeEmpty:false){extId markets{extId specifiers
   status outcomes{extId odds active}}}}` – trhy a kurzy.

**Plán je priorita, nie podmienka.** `GET /api/ingest-wanted?source=cdp` posiela
`{"wanted": ["<šport>|<kategória>/<turnaj>", …]}`: turnaj sa doň dostane, keď obsahuje zápas, ktorý má iný
zdroj (peers) s rovnakými domácimi a hosťami a začiatkom do ±3 h (`cdp_source.plan`, normalizácia mien bez
diakritiky). Plán porovnáva obe vrstvy stavu – katalóg `_light` aj ocenené zápasy `_full` – lebo celý plný
prechod je aj obnovou katalógu; keby čítal len `_light`, nový zápas turnaja (v katalógu ešte nie je) by do
priority nikdy nevstúpil. Poradie = najskorší začiatok, strop 120 turnajov. Turnaje z plánu sa obnovujú každých
`stake_full_sec` (20 s). Ostatné objavené turnaje (mimo plánu) číta zberač bez plánu: najstaršie prvé,
najviac `stake_full_batch` (default 12) turnajov za okno `stake_all_sec` (default 600 s), takže obnova
turnaja mimo plánu je `ceil(M / stake_full_batch) × stake_all_sec` pre M objavených turnajov mimo plánu –
ak sa naň v tempe zberača vôbec dostane. Rotácia sa s ľahkými zoznamami **strieda** a turnaje z plánu
vynecháva: bez toho je pri reálnej ponuke (169 turnajov, `stake_rps` 1) ľahký zoznam splatný stále a
rotácia nedostane ani jednu požiadavku (simulácia `test-stake.mjs` test 8). Príznaky striedania sa
prepínajú len pre **vybraný** job (`dueLow` je čistý výber), inak sa striedanie posúva naprázdno a celé
okno dostane jedna trieda (test 11 kontroluje poradie `L,R,L,R…`).
Prázdny plán (žiadni peeri) teda plné kurzy nezastaví – len sa obnovujú pomalšie.

Merané (simulácia, 169 turnajov, `stake_rps` 1, 1 h): pri 20 turnajoch v pláne sa tempo delí ~50/50
(plán 40 s namiesto cieľových 20 s, ľahké zoznamy ~1711 požiadaviek, rotácia 72 turnajov/h);
pri 60 turnajoch v pláne je obnova z plánu ~100 s a rotácia stále 72 turnajov/h.

Zrušený zápas alebo trh: úspešná (úplná) plná snímka turnaja je jeho nový ocenený stav – zápas, ktorý v nej
nie je, zmizne (`BatchBuilder` z chýbajúceho zápasu odvodí `removed`; `cdp_source._replace_tournament`).
Ľahký katalóg nič neodstraňuje, snímka na strope `limit: 50` tiež nie a neúplný stránkovaný prechod
(chýbajúca stránka alebo strop `stake_pages`) sa do snímky nespája vôbec.

## Transport a protokoly

GraphQL `POST https://stake.com/_api/v1/graphql` s `{query, variables}`, vykonávaný **vo fille otvorenej
neprihlásenej karty** stake.com (`fetch` v kontexte karty, `credentials: 'include'`). Adaptér v Pythone
žiadnu požiadavku nerobí – číta uploady zberača cez CDP bránu.

Legitímna relácia: žiadne prihlásenie, žiadny token v repozitári. Zberač drží tempo 2 požiadavky/s
(strop 5/s), vždy jednu požiadavku naraz. Pri 401/403/407/429 (aj pri ochrannej HTML stránke namiesto
JSON) sa zber na 30 min zastaví, tempo klesne na 75 % a stav ide do brány (`__surebet_blocked`); brána
potom zdroj vykáže ako nepoužiteľný. To isté pre `plan.disabled`.

Odpoveď väčšia než 6 MB sa zahodí (`{s:-3}`) – nad limit sa nič neposiela.

## Úvodný stav a priebežné aktualizácie

`collect()` vždy vráti celý známy stav ako `Item`, `BatchBuilder` z neho odvodí snapshot (prvé volanie
alebo po `resync`) a potom delty. Kontinuita je epoch + seq, ktoré spravuje builder; adaptér do nej
nezasahuje.

Najnovšie capture vyhráva: pre každú dvojicu (šport, turnaj) sa pamätá najnovší `captured_at` zvlášť pre
ľahký zoznam a pre plné kurzy, a staršie capture (requeue po reštarte fronty) sa zahodí bez chyby.
Ocenený zápas vyhráva nad katalógovým, kým je čerstvý (`now - captured_at <= MAX_AGE`); po expirácii sa
vráti katalóg bez cien, takže kurz nikdy neprežije svoju platnosť.

`Health(True, "ok", ttl=30)` len keď existuje aspoň jeden ocenený zápas; inak `Health(False, "syncing")`
a zdroj sa do arbitráže nepustí. `Health.usable=False` z brány (denied/rate_limited/auth_required/
challenge/silent) je nadradené.

## Prečo táto stratégia

Natívna cesta (Python klient na verejné API) neexistuje: stake.com nemá verejné REST/WS API pre ponuku,
celá ponuka ide cez GraphQL `/_api/v1/graphql`, ktorý vyžaduje reláciu prehliadača na stake.com (rovnaké
obmedzenie ako legacy `surebet/providers/stake.py`, ktorý bol napojený na `tools/bet365-cdp`).

Prehľadané alternatívy a dôkazy:

- **Priame HTTP z Pythonu** – NEOVERENÉ ako funkčné; legacy cesta to nikdy nerobila a GraphQL vyžaduje
  hlavičky a cookies relácie karty. Bez relácie hrozí ochranná stránka, teda práve to, čo zberač rieši STOPom.
- **Verejné JSON endpointy** (ako Nike/Tipos) – stake.com ich v repozitári nemá doložené.
- **Oficiálne API/partner program** – bez dôkazu o dostupnosti pre náš prípad.

Zvolená cesta je preto browser-dependent: zberač `stake.mjs` v automate (Xvfb + CDP 9223) číta GraphQL
v karte a posiela už skrátený JSON; Python adaptér je len prevod na kontrakt. Rozsah výnimky: automatický
zber (nie ručne otvorené karty), neprihlásená karta, len prematch, len štyri športy a len šablóny z KEEP.
Cena: runtime závislosť na Chrome a na tom, že karta stake.com ostane otvorená.

## Znovupoužité spoločné komponenty

`surebet/ingestion/adapter.py` (`BookmakerInfo`, `Item`, `BatchBuilder`), `contract.py` (Fixture/Market/
Selection/Semantics, `Coverage`, `Health`), `semantics.py` (`engine_market` – kľúč trhu a odmietnutie
neporovnateľných kombinácií), `store.py`/`bridge.py` (stav, čerstvosť, export do arbitráže), `wire.py`
(`RemoteAdapter` na strane scannera). Špecifické pre Stake ostáva: GraphQL tvar zberača, tabuľka šablón
a rolí, plán turnajov z peerov a pravidlo najnovšieho capture.

## Mapovanie na kontrakt

| Prvok | Hodnota | Zdroj |
|---|---|---|
| `Fixture.id` | natívny slug, napr. `47005898-alpha-beta` | `stake.mjs fixtures()` (`f.slug`) |
| `Fixture.name` | `"<h> - <a>"` | `stake.mjs` (mená tímov z GraphQL) |
| `Fixture.start` | `start` v ms / 1000 | `stake.mjs` (`Date.parse(startTime)`) |
| `Fixture.sport_raw` / `sport` | natívne meno športu / šport scannera | `mapping.SPORTS` |
| `Fixture.competition(_id)` | `"<kategória>/<turnaj>"` (path z uploadu) | `stake.mjs` |
| `Fixture.url` | `https://stake.com/sports/<šport>/<path>/<slug>` | legacy `LINK` v `stake.py` |
| `Fixture.confirmed_at` | `captured_at` odpovede s kurzmi | kontrakt (CDP čas) |
| `Fixture.max_age` | `120.0` | legacy `STAKE_MAX_AGE_SEC` (config.py) |
| `Market.id` | `"<slug>:<šablóna>:<špecifikátory>"` | jedinečné v rámci zdroja (trace „zdroj\|trh\|výber“) |
| `Market.type_id` | číslo šablóny | `stake.mjs` (`t.extId`) |
| `Market.status` | vždy `OPEN` | `stake.mjs:56` posiela len trhy `active` so všetkými výbermi `active` a kurzom > 1 |
| `Fixture.home/away` | podľa `teams{qualifier}` (nie poradie v zozname) | `stake.mjs:47` |
| `Selection.id/name` | natívne `extId` | `stake.mjs` (payload nemá mená) |

Tabuľka klasifikovaných trhov (`mapping.RULES`). Dôkaz je **len** legacy provider
`surebet/providers/stake.py market_of` + jeho tabuľky rolí; vlastné pravidlá vyhodnotenia stake.com
**NEOVERENÉ** (herný plán stake.com v repozitári nie je). Stĺpec „legacy“ = riadok `market_of`, ktorý
ten istý `Semantics` priradí; role sú z tabuliek `stake.py:34-39`.

| Šport | Šablóna | `Semantics` | Role (extId) | legacy |
|---|---|---|---|---|
| soccer | 1 | winner/3/match/regulation | 1 home, 2 draw, 3 away | `stake.py:94` |
| soccer | 60 | winner/3/half1/regulation | 1/2/3 | `stake.py:96` |
| soccer | 10 | double_chance/3 | 9 1X, 10 12, 11 X2 | `stake.py:98` |
| soccer | 11 | draw_no_bet/2 | 4 home, 5 away | `stake.py:100` |
| soccer | 29 | btts/2 | 74 yes, 76 no | `stake.py:102` |
| soccer | 18 | totals/2/match/goals, `total` | 12 over, 13 under | `stake.py:104-108` |
| soccer | 68 | totals/2/half1/goals, `total` | 12/13 | `stake.py:104-108` |
| soccer | 19 | totals/2/match/goals side=home, `total` | 12/13 | `stake.py:104-108` |
| soccer | 20 | totals/2/match/goals side=away, `total` | 12/13 | `stake.py:104-108` |
| soccer | 16 | handicap/2/match/goals, `hcp` | 1714 home, 1715 away | `stake.py:110` |
| ice-hockey | 406 | winner/2/match/overtime | 4 home, 5 away | `stake.py:113` |
| ice-hockey | 1 | winner/3/match/regulation | 1/2/3 | `stake.py:115` |
| ice-hockey | 412 | totals/2/match/overtime/goals, `total` | 12/13 | `stake.py:117` |
| ice-hockey | 410 | handicap/2/match/overtime/goals, `hcp` | 1714/1715 | `stake.py:119` |
| tennis | 186 | winner/2/match/na | 4 home, 5 away | `stake.py:122` |
| tennis | 202 | winner/2/set1/na, len `setnr=1` | 4/5 | `stake.py:124` |
| volleyball | 186 | winner/2/match/na | 4/5 | `stake.py:122` |
| volleyball | 202 | winner/2/set1/na, len `setnr=1` | 4/5 | `stake.py:124` |
| volleyball | 314 | totals/2/match/na/sets, `total` | 12/13 | `stake.py:127` |
| volleyball | 188 | handicap/2/match/na/sets, `hcp` | 1714/1715 | `stake.py:129` |
| volleyball | 238 | totals/2/match/na/points, `total` | 12/13 | `stake.py:131` |

Sada `(šport, šablóna)` sa musí presne zhodovať s tabuľkou `KEEP` zberača (`stake.mjs`) – stráži to test
`test_rules_cover_exactly_the_collectors_template_table`; pravidlo pre šablónu, ktorú zberač neposiela,
je mŕtvy riadok a naopak. Zhoda s legacy je overená orákulom: `test_mapping_is_equivalent_to_the_legacy_oracle`
pustí `market_of` na každý zaznamenaný trh a žiada ten istý kľúč a tie isté roly; nové mapovanie smie byť
len prísnejšie (neznámy špecifikátor), nikdy iné.

Všetko ostatné (napr. `202` so `setnr=2`, iné šablóny s `collect_all`) sa zberie s `semantics=None` a
dôvodom: `šablóna trhu nie je doložená v legacy providerovi`, `neočakávaná sada výberov pre túto šablónu`,
`chýba čiara (total/hcp) v špecifikátoroch`, `špecifikátory nezodpovedajú doloženému tvaru trhu`,
`neznámy špecifikátor – varianta trhu nie je doložená` (špecifikátory musia byť presne tie doložené:
`total`/`hcp` podľa pravidla alebo `setnr=1`; čokoľvek navyše = neznáma varianta).
Čiara sa nepredfiltruje – neplatnú čiara odmietne `semantics.engine_market` (rovnaké správanie ako legacy).

## Konfigurácia, spustenie, testy

Runtime závislosti: CDP brána `127.0.0.1:8780` + prematch automat `tools/bet365-cdp/main.mjs` so
`stake` v `sites`, Chrome for Testing na Xvfb `:92` s CDP `9223` a otvorenou kartou `https://stake.com/sports/home`.
Bez Chrome karty adaptér nič nedostane (katalóg ani kurzy) – to je vedomá cena browser-dependent cesty.

```
BOOKMAKERS=stake python -m surebet.ingestion serve            # /odds/v1 na 127.0.0.1:8770
INGEST_REMOTE=stake=http://127.0.0.1:8780 python -m surebet.main
python -m surebet.bookmakers.stake.tests
python -m surebet.ingestion evidence stake
python .omp/skills/bookmaker-integration/scripts/check_integration.py stake --inspector .
```

`BOOKMAKERS=stake` so `serve` je pre adaptér zbytočné (adaptér nemá vlastný server); v produkcii ho číta
scanner cez `RemoteAdapter` z brány. Zberateľskú stranu spúšťa brána: `python -m surebet.cdp_gateway serve
--sites nike,doxxbet,tipsport,synottip,stake`.

## Ladenie

- `python -m surebet.ingestion status` – stav zdrojov (usable, state, reasons, vek).
- `python -m surebet.ingestion explain <bookmaker> <fixture_id>` – prečo zápas/trh (ne)ide do arbitráže.
- `CaptureSource.status()` v bráne (`/api/status`, `sites.stake.package`): `accepted`, `rejected` po kódoch,
  `light`, `full`, `fixtures`, `markets`, `selections`.
- Typické poruchy: `unknown_url` = upload z iného hosta/cesty (zberač posiela aj markery, tie sú `ok`);
  `unknown_sport` = šport mimo štyroch; `bad_capture_time` = chýbajúci/neplatný `captured_at`;
  `Health "syncing"` = zatiaľ len katalóg bez kurzov (turnaj ešte nebol na rade v rotácii, alebo zberač čaká);
  prázdny plán = žiadny peer zápas sa nezhoduje (mená/čas) – plné kurzy sa potom obnovujú len rotáciou
  (`stake_all_sec`), skontroluj `plan` v `/api/ingest-wanted` a `all_batch`/`tours`/`disc_capped` v `__surebet_state`.

## Známe obmedzenia

- Browser-dependent: bez otvorenej karty stake.com v automate niet dát; karta musí ostať na `stake.com`.
- Plné kurzy sú podmnožina ponuky (`GROUPS` + `KEEP`), `complete=False` vždy.
- Capy zberača: `categoryList(limit: 200)`, `tournamentList(limit: 100)`, stránka `fixtureList(limit: 50)`,
  prechod najviac `stake_pages` (default 4) strán; discovery sa nestránkuje (koniec = prázdny zoznam),
  a keďže plný zoznam (`categoryList` 200 / `tournamentList` 100) môže byť odrezaný, zberač to prizná:
  `disc_capped` v `__surebet_state` a jedna hláška do logu (turnaje nad strop sa neobjavia).
- Autonómna rotácia má strop: obnova turnaja mimo plánu `ceil(M / stake_full_batch) × stake_all_sec`
  (M = turnaje mimo plánu; pri 149 turnajoch a defaultoch ~2 h 10 min) a turnaj s viac než
  `stake_pages × 50` zápasmi sa nikdy nespojí do snímky (bez odstránení).
- Kurz mimo plánu platí `max_age` = 120 s, takže turnaj obnovený raz za 2 h je „ocenený“ len 120 s z toho
  okna (duty cycle ~1,7 %). Pre arbitráž to znamená: mimo plánu sa zápas porovná len v okne po
  obnove; plán (peers) ostáva najhustejšia cesta. Zrýchliť sa to dá `stake_all_sec`/`stake_full_batch`,
  ale len do stropu tempa (na serveri `stake_rps` 1 – pri 169 turnajoch je tempo vyčerpané už
  ľahkými zoznamami a plánom, pozri meranie vyššie).
- Len štyri športy; ostatné ponuky stake.com (basketbal, MMA, esporty…) sa nezbierajú.
- Výbery nemajú mená (skrátené telo), takže `Selection.name` = `extId`; identita výberu je číselná.
- Vyhodnotenie trhov je doložené len legacy tabuľkou; vlastné pravidlá stake.com NEOVERENÉ.
- **Profil vyhodnotenia pre Stake chýba** (`docs/settlement-profiles.md` – 31 profilov bez Stake), takže
  `settlement.pair_status` je pre každý pár so Stake `unverified` a tip nesie varovanie „Pravidlá
  vyhodnotenia neboli overené“. Doplniť ho znamená doložiť v repozitári riadky pravidiel stake.com pre
  riadny čas vs. predĺženie (hokej), skreč/odstúpenie (tenis), odloženie/zrušenie a push na celých
  a štvrťových čiarach – dnes tam nie je ani jeden z nich, preto sa profil nevymýšľa.
- Trh bez doložených špecifikátorov ostáva bez významu: pravidlá poznajú presne `total`/`hcp`/`setnr=1`.
  Ak by reálne telo posielalo pri týchto šablónach ešte iný špecifikátor, trh sa nezahodí, len sa
  neporovná (vidieť v `note` a v počtoch `unclassified`) – prvý reálny záznam to ukáže.
- Čerstvosť je prevzatá z legacy konfigurácie (`stake_full_sec` 20 s, `max_age` 120 s, nové `stake_all_sec`
  600 s / `stake_full_batch` 12 / `stake_pages` 4 sú náš odhad); reálne intervaly a či `slugTournament.fixtureList`
  prijíma `offset` naživo NEOVERENÉ.
- `pulsescore:stake` sa nepridáva (iba ak ho operátor zapne cez `PULSESCORE_BOOKS`); `ext:stake` je
  nahradený týmto adaptérom (`INFO.replaces`).
