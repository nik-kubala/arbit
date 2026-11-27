# Stake – pokrytie

Posledné meranie: 24. 11. 2026 · zdroj čísel: syntetické záznamy vo `fixtures/` (žiadny reálny beh)

## Zhrnutie

Adaptér prevedie všetko, čo zberač `tools/bet365-cdp/stake.mjs` pošle: šesť zápasov v štyroch športoch,
24 trhov a 52 výberov, z toho 21 trhov s doloženým významom. Žiadne číslo nie je z reálnej ponuky
stake.com – všetky záznamy sú syntetické (`fixtures/README.md`), takže meranie dokazuje mapovanie a
bezstratový prenos kontraktom, nie pokrytie ponuky. Úplnosť ponuky nie je overená vôbec: zberač číta len
štyri športy a len šablóny z `KEEP`, navyše s limitom 50 zápasov na turnaj.

Jediné meranie na reálnej ponuke je z živého testu 25. 11. 2026 (`docs/remote-server-deployment.md:450`):
467 zápasov / ~10 tis. trhov, z toho 197 zápasov pre arbitráž, 0 neúplných prechodov. Menovateľ (koľko
ponuka stake.com má) ostáva neznámy a dôvod, prečo 270 zápasov do arbitráže nešlo, sa z toho čísla
nedá rozložiť – kandidáti sú čerstvosť (`max_age` 120 s medzi obnovami rotácie), katalógové zápasy bez
cien a trhy bez významu.

## Overené športy, súťaže, zápasy a trhy

| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
|---|---|---|---|---|---|---|---|---|
| prematch.json (zberač stake.mjs, syntetické) | 6 (0) | 4 | 5 | 24 | 23 | 52 (52) | 21 (21) | 4 / 21 / 46 |

### prematch.json (zberač stake.mjs, syntetické)

- Športy (natívny → scanner): `ice-hockey` → icehockey, `soccer` → soccer, `tennis` → tennis, `volleyball` → volleyball
- Kľúče trhov v arbitráži: `h2h` 4, `ah` 2, `set1_h2h` 2, `totals` 2, `1h_h2h` 1, `1h_totals` 1, `away_totals` 1, `btts` 1, `dc` 1, `dnb` 1, `h2h_regtime` 1, `home_totals` 1, `pts_totals` 1, `sets_ah` 1, `sets_totals` 1
- Vyradené zápasy: `no_engine_markets` 2
- Vyradené trhy: `unclassified` 3
- Trhy bez sémantiky: 2 typov; najčastejšie (typ, počet, príklad – dôvod): `202` 2× (šablóna 202 – šablóna trhu nie je doložená v legacy providerovi), `9` 1× (šablóna 9 – šablóna trhu nie je doložená v legacy providerovi)
- Zápasy len s čiastočným zoznamom trhov: 6

## Dôkazy úplnosti

PREMATCH: deklarovaný rozsah stake.com NEOVERENÉ – nemáme záznam skutočnej odpovede `slugSport` ani
`slugTournament`, takže nevieme, koľko kategórií, turnajov, zápasov a trhov stake.com má. Zozbierané
(na syntetickom zázname): 4 športy, 5 turnajov, 6 zápasov, 24 trhov, 52 výberov. Menovateľ chýba.

Dôkazy, ktoré existujú: (1) zberač posiela všetko, čo `fixtures()` prejde (`stake.mjs`), (2) adaptér
nezahodí ani jeden trh alebo výber – test `test_recorded_is_valid_and_keeps_everything` porovnáva počty
trhov s počtami v surovom zázname, (3) most prejde 21 trhov s významom, ostatné vykáže ako `unclassified`.

LIVE: nezbiera sa vôbec (`INFO.live=False`).

## Dostupné verzus zbierané

Stake ponúka omnoho viac než štyri športy (basketbal, MMA, esporty, hokejbal…). Zberač číta len
`soccer`, `ice-hockey`, `tennis`, `volleyball` a v rámci nich len skupiny `GROUPS` a šablóny `KEEP`:

- `soccer`: main, goals, 1st2ndhalfmarkets → 1, 10, 11, 29, 18, 16, 19, 20, 60, 68
- `ice-hockey`: main, goals → 406, 1, 412, 410
- `tennis`: main, sets → 186, 202
- `volleyball`: main, sets → 186, 202, 314, 188, 238

S `collect_all: true` v konfigurácii automatu zberač pošle všetky šablóny a `mapping` ich zobrazí, ale
bez významu (dôvod v `note`) – zámerne, lebo vyhodnotenie iných šablón nemáme doložené.

Capy: `categoryList(limit: 200)`, `tournamentList(limit: 100)` (discovery sa nestránkuje, plný zoznam
sa prizná v `disc_capped` a v logu – odrezané turnaje sa neobjavia),
`fixtureList(limit: 50)` po stránkach s `offset` – prechod turnaja najviac `stake_pages` (default 4 = 200
zápasov), odpoveď väčšia než 6 MB sa zahodí. Ručne otvorené karty nie sú komplexné pokrytie; rozsah výnimky je automatický
zber v automate.

## PREMATCH a LIVE

PREMATCH: objavuje automaticky zberač – najprv `Q_DISCOVER` pre šport, potom ľahký zoznam turnajov,
potom plné kurzy: turnaje z plánu (`wanted`) každých `stake_full_sec` (20 s) a **všetky ostatné objavené
turnaje vlastnou rotáciou** (najstaršie prvé, najviac `stake_full_batch` turnajov za okno `stake_all_sec`,
turnaje z plánu sa vynechávajú a rotácia sa s ľahkými zoznamami strieda – inak sa pri 169 turnajoch
a tempe 1/s nespustí ani raz). Plán je teda len priorita – bez peerov sa plné kurzy nezastavia. Obnova
turnaja mimo plánu = `ceil(M / stake_full_batch) × stake_all_sec` pre M turnajov mimo plánu; obnova
turnaja z plánu = `stake_full_sec` len dovtedy, kým sa plán zmestí do tempa (pri 1/s a 20 turnajoch
v pláne namerané 40 s, pri 60 turnajoch 100 s – simulácia `test-stake.mjs` test 6 a 8).
Dôkaz na zázname: `test_cdp_source_light_then_full` (katalóg bez cien → ocenené zápasy),
`test_plan_ranks_tournaments_by_peer_overlap` (poradie priority zo zhody s iným zdrojom) a node test
`tools/bet365-cdp/test-stake.mjs` (rotácia bez `wanted`, strop `stake_full_batch` za okno). Reálny beh:
NEOVERENÉ (žiadne dáta zo stake.com).

LIVE: nie je podporované. Zberač je prematch automat; `INFO.live=False`, v inšpektorovi sa LIVE zdroj
nezobrazí.

## Čerstvosť a obnova

- `max_age = 120.0 s` pre ocenené zápasy (legacy `STAKE_MAX_AGE_SEC`); plný cyklus `stake_full_sec` = 20 s.
- Katalógový zápas nemá ceny, takže jeho vek je irelevantný – po expirácii cien sa vráti katalóg
  (`cdp_source._fixtures`).
- Najnovšie capture vyhráva: starší `captured_at` pre tú istú dvojicu (šport, turnaj) sa zahodí
  (`test_newest_capture_wins`).
- Úspešná plná snímka turnaja nahradí jeho ocenený stav: chýbajúci zápas zmizne (`removed`), prázdna
  snímka je úplný výmaz a cudzí turnaj ostáva (`test_full_snapshot_replaces_tournament_state`);
  ľahký katalóg nič neodstraňuje (`test_light_list_never_removes_fixtures`) a snímka na strope 50 zápasov
  ani snímka so zahodeným či odrezaným riadkom sa za úplnú nepovažuje (`test_full_snapshot_at_cap_does_not_remove`,
  `test_partial_full_snapshot_does_not_remove`, `test_truncated_page_does_not_remove`). Úplnosť dokazuje
  surový počet riadkov `rows`, ktorý zberač posiela pred filtrovaním; bez neho sa stav turnaja nenahrádza.
- Stránkovaný prechod: stránky jedného prechodu (`page`/`more`/`pass`) sa spoja do jednej snímky len
  vtedy, keď prišli všetky a posledná bola krátka (`< 50`); chýbajúca stránka alebo prechod ukončený
  stropom `stake_pages` = žiadne odstránenia a otvorený prechod v `status.partial_passes`
  (`test_paginated_pass_merges_into_one_snapshot`, `test_partial_paginated_pass_never_removes`,
  `test_paginated_light_pass_merges_catalogue`, `test_paginated_metadata_must_be_sane`).
- Mimo plánu platí `max_age` 120 s, takže turnaj z rotácie je ocenený len 120 s po každej obnove
  (`ceil(M / stake_full_batch) × stake_all_sec`, M = turnaje mimo plánu); zvyšok času sa do arbitráže
  dostane len jeho katalóg bez cien.
- Plný prechod turnaja, ktorý prešiel celý (posledná stránka kratšia než 50), je aj obnovou katalógu –
  ľahký zoznam toho istého turnaja sa nečíta znova (node test 7 v `test-stake.mjs`), lebo
  `Q_FULL` nesie ten istý `fixtureList`. Prechod ukončený stropom strán katalóg neobnovuje.
- `resync` → ďalšia dávka je snapshot (`test_resync_returns_snapshot`).
- Obnova po medzere a správanie pri výpadku sú overené offline cez `check_inspector.py`
  (gap → unusable → snapshot, restart → snapshot); reálny výpadok siete NEOVERENÉ.

## Sémantika trhov

Klasifikovaných 21 trhov (21 dvojíc šport × šablóna) – pravidlá `mapping.RULES`. Dôkaz každého riadka je
**len** legacy `surebet/providers/stake.py market_of` (riadok nižšie) a jeho tabuľky rolí; vlastné pravidlá
vyhodnotenia stake.com v repozitári **nie sú**, preto je celá tabuľka NEOVERENÁ (`mapping._E` to nesie v
`Market.extra["evidence"]`, takže to vidí aj Inšpektor). Stĺpec „legacy“ = riadok, kde legacy priradí ten
istý `Semantics`; role sú z tabuliek na `stake.py:34-39`.

| Šport | Šablóna | Význam | Dôkaz (legacy `market_of`) |
|---|---|---|---|
| soccer | 1 | 1X2 riadny čas | `stake.py:94` |
| soccer | 60 | 1X2 1. polčas | `stake.py:96` |
| soccer | 10 | dvojitá šanca | `stake.py:98` |
| soccer | 11 | stávka bez remízy | `stake.py:100` |
| soccer | 29 | oba tímy skórujú | `stake.py:102` |
| soccer | 18 / 68 | počet gólov zápas / 1. polčas | `stake.py:104-108` |
| soccer | 19 / 20 | počet gólov domácich / hostí | `stake.py:104-108` |
| soccer | 16 | handicap (čiara domácich) | `stake.py:110` |
| icehockey | 406 | víťaz vrátane predĺženia | `stake.py:113` |
| icehockey | 1 | 1X2 riadny čas | `stake.py:115` |
| icehockey | 412 | počet gólov vrátane predĺženia | `stake.py:117` |
| icehockey | 410 | handicap vrátane predĺženia | `stake.py:119` |
| tennis | 186 | víťaz zápasu | `stake.py:122` |
| tennis | 202 | víťaz 1. setu, len `setnr=1` | `stake.py:124` |
| volleyball | 186 | víťaz zápasu | `stake.py:122` |
| volleyball | 202 | víťaz 1. setu, len `setnr=1` | `stake.py:124` |
| volleyball | 314 | počet setov | `stake.py:127` |
| volleyball | 188 | handicap setov | `stake.py:129` |
| volleyball | 238 | počet bodov | `stake.py:131` |

Špecifikátory sa berú z natívneho poľa `specifiers`: čiara z `total=`/`hcp=` (podľa pravidla), obdobie
setu z `setnr=`. Trh, ktorý má iný špecifikátor, než pravidlo doloží (`total` pri 1X2, `setnr` pri
totals, čokoľvek navyše – boost, hráč, iné obdobie), ostáva bez významu s dôvodom
`neznámy špecifikátor – varianta trhu nie je doložená` (`mapping.UNKNOWN_SPEC`, fail-closed); zber sa
tým nezužuje, trh aj výbery ostávajú v kontrakte a v Inšpektorovi.

Tabuľka je voči legacy **ekvivalentná, nie voľnejšia**: `test_mapping_is_equivalent_to_the_legacy_oracle`
pustí legacy `market_of` na každý zaznamenaný trh a žiada ten istý kľúč a tie isté roly (21 trhov);
`test_rules_cover_exactly_the_collectors_template_table` žiada presnú zhodu sady so `KEEP` zberača.

Nepriamy náznak (NIE dôkaz o stake.com): čísla `406`/`412`/`18` sú v tomto repozitári aj v Doxxbete, kde
`uf:412` nesie explicitný tooltip „vrátane predĺženia a penált“ a `uf:18` je bez neho
(`surebet/bookmakers/doxxbet/mapping.py:103,174-178` s dôkazom vo fixture), a legacy sám tvrdí, že
šablóny Stake sú Betradar (`surebet/providers/stake.py:13`). Zhoda čísel a významov dvoch stávkoviek
robí tabuľku uveriteľnou, ale dôkaz o vyhodnotení stake.com to nie je – chýba odpoveď stake.com s menami
a pravidlá stake.com.

Neklasifikované v syntetickom zázname (3 trhy / 6 výberov): `202` so `setnr=2` na tenise (pravidlo
doložené len pre `setnr=1`) a šablóna `9` (`total=10.5` – legacy ju nepozná). Čo presne by ich odkrylo:
`202` = surová odpoveď s **menom šablóny** (`{!setnr} Set - …`) alebo menami výberov; `9` = to isté
a navyše rozhodnutie, či ide o góly (engine vie) alebo inú počítanú jednotku (rohy, karty – engine
jednotku nemá, potom triediť netreba). Bez mena šablóny sa číslo `9`/`202` vysvetliť nedá.

## Neznáme, medzery a nepodporované

- Skutočné tvary GraphQL odpovedí (mená polí, `status`, `specifiers`) – v repozitári len zberač, ktorý
  ich číta; zmena na strane stake.com sa prejaví ako prázdny zoznam, nie ako chyba.
- Reálne tempo a čerstvosť (koľko trvá plný cyklus, aké staré kurzy reálne prichádzajú).
- Či `KEEP` šablóny pokrývajú to, čo scanner potrebuje pre porovnanie so slovenskými stávkovkami.
- Správanie pri 401/403/429 (STOP na 30 min) je v zberači, nie v Pythone – z pohľadu adaptéra je to
  `Health.usable=False` z brány; reálne NEOVERENÉ.
- **Profil vyhodnotenia (settlement) pre Stake neexistuje** – `docs/settlement-profiles.md` ho medzi
  31 profilmi nemá, takže každý pár so Stake je `unverified`. Doložiť treba riadky pravidiel stake.com
  pre: (a) či sa zápasové trhy (víťaz, totals, handicap) vyhodnocujú v riadnom čase alebo vrátane
  predĺženia/nájazdov (hokej), (b) skreč/odstúpenie v tenise, (c) odloženie a zrušenie zápasu (okno),
  (d) push/void pri celých a štvrťových čiarach. Zdrojom musí byť text pravidiel stake.com alebo
  odkaz naň uložený v repozitári – v ňom dnes nie je ani jeden z nich.
- **Čiara handicapu a strana tímového totals** sú tvrdené len číslom šablóny a poľom `hcp`:
  legacy tvrdí, že čiara patrí domácim a že `19`/`20` sú domáci/hostia. Skrátené telo zberača nemá
  mená výberov, takže to nemožno overiť; potrebná je surová odpoveď s `outcomes{name}` (meno ako
  „Alpha FC (-1.5)“ / „Alpha FC Over 1.5“).
- **Stav trhu**: skrátené telo `status` nenesie. `OPEN` v adaptéri znamená garanciu zberača – ten
  posiela len trhy `status === 'active'`, so všetkými výbermi aktívnymi a kurzom > 1
  (`tools/bet365-cdp/stake.mjs:56`). Pozastavený trh sa teda nezachytí ako pozastavený, ale vôbec
  nepríde (a po `max_age` zmizne).
- **Domáci/hostia**: poradie určuje pole `teams{qualifier}`, nie poradie v zozname
  (`stake.mjs:47`); pre neutrálne ihriská a športy, kde Stake domáceho určuje inak, to NEOVERENÉ.
- **Mená výberov** (skrátené telo) – `Selection.name` = `extId`; Inšpektor zobrazí číslo, nie názov.
- Režim `collect_all: true` (zberač pošle všetky šablóny) nie je na zázname vôbec pokrytý – všetky
  syntetické odovzdávky sú z `KEEP`; správanie „neznáma šablóna = bez významu“ je preto overené len
  na troch ručne pridaných prípadoch.

## Ako meranie zopakovať

```
venv/bin/python -m surebet.bookmakers.stake.tests
venv/bin/python -m surebet.ingestion evidence stake
venv/bin/python .omp/skills/bookmaker-integration/scripts/check_integration.py stake --inspector .
```

Reálne meranie by vyžadovalo beh automatu s otvorenou kartou stake.com a uloženie odpovedí do
`fixtures/` (dnes tam nie sú, dôvod: zákaz prevádzky na stake.com v tejto úlohe).
