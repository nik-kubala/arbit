# Stake – pokrytie

Posledné meranie: 24. 11. 2026 · zdroj čísel: syntetické záznamy vo `fixtures/` (žiadny reálny beh)

## Zhrnutie

Adaptér prevedie všetko, čo zberač `tools/bet365-cdp/stake.mjs` pošle: šesť zápasov v štyroch športoch,
24 trhov a 52 výberov, z toho 21 trhov s doloženým významom. Žiadne číslo nie je z reálnej ponuky
stake.com – všetky záznamy sú syntetické (`fixtures/README.md`), takže meranie dokazuje mapovanie a
bezstratový prenos kontraktom, nie pokrytie ponuky. Úplnosť ponuky nie je overená vôbec: zberač číta len
štyri športy a len šablóny z `KEEP`, navyše s limitom 50 zápasov na turnaj.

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

Capy: `categoryList(limit: 200)`, `tournamentList(limit: 100)` (discovery sa nestránkuje),
`fixtureList(limit: 50)` po stránkach s `offset` – prechod turnaja najviac `stake_pages` (default 4 = 200
zápasov), odpoveď väčšia než 6 MB sa zahodí. Ručne otvorené karty nie sú komplexné pokrytie; rozsah výnimky je automatický
zber v automate.

## PREMATCH a LIVE

PREMATCH: objavuje automaticky zberač – najprv `Q_DISCOVER` pre šport, potom ľahký zoznam turnajov,
potom plné kurzy: turnaje z plánu (`wanted`) každých `stake_full_sec` (20 s) a **všetky ostatné objavené
turnaje vlastnou rotáciou** (najstaršie prvé, najviac `stake_full_batch` turnajov za okno `stake_all_sec`).
Plán je teda len priorita – bez peerov sa plné kurzy nezastavia. Obnova turnaja =
`max(stake_full_sec, ceil(N / stake_full_batch) × stake_all_sec)` pre N objavených turnajov.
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
  (`max(stake_full_sec, ceil(N / stake_full_batch) × stake_all_sec)`); zvyšok času sa do arbitráže dostane
  len jeho katalóg bez cien.
- `resync` → ďalšia dávka je snapshot (`test_resync_returns_snapshot`).
- Obnova po medzere a správanie pri výpadku sú overené offline cez `check_inspector.py`
  (gap → unusable → snapshot, restart → snapshot); reálny výpadok siete NEOVERENÉ.

## Sémantika trhov

Klasifikovaných 21 trhov (21 typov šablón) – tabuľka v `INTEGRATION.md`. Dôkaz: legacy
`surebet/providers/stake.py market_of` a jeho tabuľky rolí; vlastné pravidlá stake.com NEOVERENÉ.

Neklasifikované: `202` so `setnr=2` (legacy mapuje len `setnr=1`) a šablóna `9` (nie je v `WANTED_TPL`).
Na overenie by bolo treba pravidlá vyhodnotenia stake.com a dôkaz, čo ktoré číslo šablóny znamená.

## Neznáme, medzery a nepodporované

- Skutočné tvary GraphQL odpovedí (mená polí, `status`, `specifiers`) – v repozitári len zberač, ktorý
  ich číta; zmena na strane stake.com sa prejaví ako prázdny zoznam, nie ako chyba.
- Reálne tempo a čerstvosť (koľko trvá plný cyklus, aké staré kurzy reálne prichádzajú).
- Či `KEEP` šablóny pokrývajú to, čo scanner potrebuje pre porovnanie so slovenskými stávkovkami.
- Správanie pri 401/403/429 (STOP na 30 min) je v zberači, nie v Pythone – z pohľadu adaptéra je to
  `Health.usable=False` z brány; reálne NEOVERENÉ.

## Ako meranie zopakovať

```
venv/bin/python -m surebet.bookmakers.stake.tests
venv/bin/python -m surebet.ingestion evidence stake
venv/bin/python .omp/skills/bookmaker-integration/scripts/check_integration.py stake --inspector .
```

Reálne meranie by vyžadovalo beh automatu s otvorenou kartou stake.com a uloženie odpovedí do
`fixtures/` (dnes tam nie sú, dôvod: zákaz prevádzky na stake.com v tejto úlohe).
