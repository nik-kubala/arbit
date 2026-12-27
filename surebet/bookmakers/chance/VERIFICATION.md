# Chance – správa o overení integrácie

Záznamy: 25. 12. 2026 · Offline overenie: 27. 12. 2026 · Adaptér: `ChanceSK` · Kontrakt: `surebet-odds/1`

## Rozsah a vstupy

Zadané: stávkovka Chance, web https://www.chance.sk, hypotéza „1:1 klon Tipsportu (rovnaké kurzy)“ a požiadavka
scraperu podľa skillu bookmaker-integration s tým, že Chance nahradí Tipsport, keď ten nestíha; overovanie
cez ssh proxmox2 len read-only (na bežiacom serveri sa nič nemenilo). Použité vstupy: živé diagnostické
fetche z vlastnej izolovanej Chrome inštancie na MacBooku (25. 12. 2026), história repozitára (vetvy
`feat/chance-ingestion`, `chance-scraper-review` – legacy overenie 12. 11. 2026: 701/701 zápasov,
112/112 kurzov detailu) a referenčný adaptér `surebet/bookmakers/tipsport/` + `doxxbet/`.

## Spôsob objavovania

Autonómne: vlastná Chrome inštancia (čerstvý profil, CDP porty 9333–9337, repo klient
`tools/bet365-cdp/cdp.mjs`), karty `chance.sk/kurzy` a `tipsport.sk/kurzy`, `fetch()` v kontexte stránky.
Reálne požiadavky 25. 12. 2026 (cca 22:00–22:10 UTC, MacBook): 2× zoznam (POST /rest/offer/v2/offer?limit=3000,
po jednom na kanál), 2× párový detail 8834443 (chance potom tipsport o 5 s), 1× detail 8834445 (chance),
2× detail 8834443/44 (tipsport), ~6 diagnostických pokusov o detail chance.sk (z toho ~5 CF challenge).
Žiadne prihlásenie, žiadne obchádzanie challenge, žiadne zásahy do proxmox2 (len read-only diagnostika:
curl status kódy, systemd unit list, cat gateway.service). Čo sa NEDALO preskúmať: v3 pohľady
(POST /rest/offer/v3/offer) neboli capture-nuté; stránkovanie nextPage=true sa v capture nevyskytlo;
pasívny update stream pre PREMATCH neoverený.

**Porovnanie s Tipsportom:** zoznam chance.sk vs tipsport.sk: 1043/1043 zhodných ID zápasov
(0 unikátnych na oboch stranách), tri rozdielne kurzy pri odstupe asi 15 s; ID výberov zhodné.
Párový detail 8834443 (5 s od seba): 923/923 buniek
zhodných (ID bunky + eventId + kurz), 65/65 tabuliek, zhodné nameFull. Štruktúra detailu 8834444: zhodné
competitionId 159229, competitionAnnualId 272730, table id `t-1gp1-1`, eventStatId `WINNER_3W-1/1`,
box id `b2312819103`. Vzorka podporuje spoločné mapovanie. Z časovo posunutých odpovedí sa nedá
určiť príčina troch rozdielov ani zaručiť trvalá zhoda cien.

## Spustené overenia

| Príkaz | Interpret | Výsledok (posledný riadok výstupu, návratový kód) |
|---|---|---|
| `python -m surebet.bookmakers.chance.tests` | 3.11, 3.13, 3.15 | `ChanceSK kontrakt a arbitráž: OK – 34 testov`, rc 0 |
| `python -m surebet.cdp_gateway.tests_chance` | 3.13 | `cdp_gateway chance: OK – 5 testov`, rc 0 |
| `node tools/bet365-cdp/test-chance.mjs` | Node 22 | 14 skupín kontrol a 3 regresie vrátane 4200 krokov pri 1/s, rc 0 |
| `node tools/bet365-cdp/test-tipsport-main-session.mjs` | Node 22 | pripravenosť relácie ChanceSK, vypnutie, zamietnutie, RPS, rc 0 |
| `python -m surebet.tests` | 3.11 | `Všetky testy prešli`, rc 0 |
| `python -m surebet.tests` | 3.14 | `Všetky testy prešli`, rc 0 |
| `python -m surebet.ingestion evidence chance` | 3.13 | tabuľka 3 záznamov (1043/1/1 zápasov), rc 0 |
| `check_integration.py --all` na základe `b008fb73` | 3.13 | `OK: surebet/bookmakers/chance passes the integration gate` vrátane Inspector E2E. `TOTAL 9/10 passed`, rc 1 iba pre Stake. |
| `python .opencode/skills/bookmaker-integration/scripts/check_inspector.py chance` | 3.11 | `OK: chance passes the Odds Inspector compatibility check (contract + inspector E2E)`, rc 0 |
| izolované demo (`python -m surebet.main --demo --once`, mktemp + PYTHONPATH) | 3.11 | `Zápasov: 1, surebetov: 0, nových správ: 0`, rc 0 |
| `capture_summary.py fixtures/*.json.gz --strict` | 3.11 | `nothing credential-like found`, rc 0 |

Oproti `aadd8eda` sa zhoduje všetkých 2 965 845 B z 3 záznamov (1 045 zápasov vrátane opakovaných
ID medzi záznamami) aj 2 096 680 B zo 6 dávok čítačov. Test porovnáva `contract.iter_json` s pevnou
epochou a hodinami. Predvolená brána aj explicitný export čítajú lokálnu snímku, prázdnu deltu
a snímku po resyncu. Runner odmietne obe cesty pri `denied_403` aj s `enabled=true` v skúšobnej konfigurácii.

## Pokrytie

| Oblasť | Verdikt | Dôkaz, rozsah a medzery |
|---|---|---|
| Natívna prevádzková pripravenosť | NEPOUŽITÉ | Natívna cesta je nedostupná: anonymný curl 403 na oboch kanáloch platformy (25. 12. 2026, proxmox2 aj MacBook); detail chance.sk intermitentne za CF challenge. Zámerne sa nepoužíva – browser výnimka nižšie. |
| Browser-dependent prevádzková pripravenosť | NEOVERENÉ | Kolektor `tools/bet365-cdp/chance.mjs` je implementovaný a offline otestovaný (`node tools/bet365-cdp/test-chance.mjs`: origin-check, stránkovanie, id poistka, blok 403/429/challenge/redirect/401 so STOP s Retry-After aj >30 min + `__surebet_blocked`, 200-HTML challenge, backoff pred dispatchom pri 503/malformed/štruktúre, wrongHost/pageFail fail-closed, explicitný rozpočet bez legacy fallbackov = žiadne fetche/navigácia, observe feedback, hot/wanted interleaving, beh discovery+detail zo plánu – všetko OK) a zapojený do `main.mjs` (site `chance` cez `siteLoop` s gate povolenej centrály, BUDGET_SITES izolácia, ORIGINS, SELF, telemetria). Gateway zapojenie je v tomto PR hotové a offline overené reálnym ingest→plan→export (`cdp_gateway/tests_chance.py`); živý beh zatiaľ nebežal a zber je default OFF (veto `denied_403` v `source_budgets.json`) – viď Obmedzenia. Live diagnostické fetche dokazujú dostupnosť endpointov z karty, nie prevádzku adaptéra. |
| Offline implementačná správnosť | OVERENÉ | 34/34 testov adaptéra vrátane veta, pozastavenej remízy, stavu zápasu, SRL, URL, výplní a času potvrdenia. Pri chýbajúcej remíze, `quarterLine` aj náhrade ID zostávajú trhy v OddsStore bez odmietnutí; do arbitráže prechádzajú iba aktuálne roly. Rozsah: záznamy vo fixtures + syntetické mutácie. |
| Reálny PREMATCH zber | NEOVERENÉ | Live fetche overili identitu kanála a tvary odpovedí (1043/1043, 923/923); adaptér v živom behu nebežal (gateway aktivácia čaká). Tempo, pokrytie detailov v čase a obnova po bloku nie sú zmerané. |
| Reálny LIVE zber | NEPOUŽITÉ | INFO.live=False – LIVE sa touto cestou zámerne nezbiera. |
| Komplexné pokrytie dostupnej ponuky | NEOVERENÉ | Overený je len rozsah capture (1043 zápasov v 1 stránke, nextPage=false; 2 detaily). Celá ponuka v čase, stránkovanie nextPage=true a v3 pohľady nie sú overené. Čísla: COVERAGE.md. |
| Zostávajúce neoverené správanie | živý beh a obnova; nextPage stránkovanie; v3 pohľady; CF challenge frekvencia v čase; vyhodnotenie neklasifikovaných typov | Overiť nasadením za schválených podmienok (meranie ingest_status.json + evidence zo živého behu); settlement dôkazy od stávkovky pre neklasifikované typy. Dopad: kurzy bez sémantiky sa neporovnávajú (fail closed), challenge zastaví zber (fail closed). |

Fail-closed a falošné arbitráže: test `test_valid_arbitrage_and_false_lookalikes` dokazuje platnú arbitráž,
vylúčenie páru rovnakej rodiny (TipsportSK vs ChanceSK), vyradenie expirovanej
snímky a pozastavených trhov. Inspector E2E dokazuje stale/suspend/removal/unusable ako vlastné stavy.
Offline testy obnovy nie sú prezentované ako reálne overenie obnovy.

## Kompatibilita s inšpektorom kurzov

`check_inspector.py chance` (26. 12. 2026, 3.13): **OK – contract + inspector E2E** (inspector nájdený
v tomto worktree; výstup: `prematch: 1043 fixtures, 2652 markets (2576 unclassified) lossless over /odds/v1`;
`inspector E2E: tab/family/sources/tree/event (446 markets, 408 unclassified) ok; price move, suspend,
reopen, redefine, stale, removal, unusable, burst, outage, collector restart, inspector restart with
history, 0 outbound connections`; poznámky: `identity ChanceSK family=Tipsport shared with ['TipsportSK']
(never arbitraged together)`, `live not supported (INFO.live=False)`). Inspector E2E: PERFORMED.

Checklist (references/inspector.md):
1. Tab sa objaví automaticky; `INFO.bookmaker`=`ChanceSK` (kanonické meno zo `source_budgets.json`) unikátne, `INFO.family`=`Tipsport` = firma – OVERENÉ (E2E tab + family; script note o zdieľanej rodine).
2. PREMATCH/LIVE ako samostatné zdroje; nepodporovaný režim sa hlási, nie je „prázdny-a-fajn“ – OVERENÉ (INFO.live=False + script note `live not supported`; Coverage.gaps).
3. Športy/súťaže/zápasy/trhy/výbery/ceny/natívne ID/extra/url len zo zdroja – OVERENÉ (contract lossless + E2E tree/event; url sa prepíše na chance.sk origin).
4. Coverage declared/pending/complete a Health per zdroj – OVERENÉ (test `test_health_fail_closed_and_coverage`; inspector Diagnostics v E2E).
5. Snapshot → delty → epoch/seq → resync – OVERENÉ (contract no-op delta, duplicate/out-of-order ignored, gap → unusable → snapshot, restart → snapshot; E2E outage/restart).
6. Pohyb ceny s previous/current a časom; žiadna umelá zmena – OVERENÉ (E2E price move; contract no-op delta empty).
7. Suspencia, znovuotvorenie, redefinícia, odstránenie, stale ako vlastné stavy – OVERENÉ (E2E suspend/reopen/redefine/removal/stale; adaptér: `test_complete_detail_authoritative_for_market_set`).
8. Status zdroja oddelený od inferovanej čerstvosti – OVERENÉ (E2E stale vs suspended; confirmed_at+max_age v mapping).
9. Nezávislé stávkovky a viac zdrojov jednej rodiny oddelene; rovnaká rodina sa nespári – OVERENÉ (E2E control bookmaker; script note family; arb test same-family).
10. Každý zozbieraný typ trhu zachovaný, neklasifikované s note – OVERENÉ (contract lossless + `recorded_problems` = 0 problémov).
11. Trhy bez overenej sémantiky sa nedostanú do arbitráže – OVERENÉ (contract bridge check + E2E; evidence: overview 0/0/0 do arbitráže).
12. Per-bookmaker streamy a perzistentná história (restart zachová históriu) – OVERENÉ (E2E inspector restart with history, control lane untouched).
13. Inspector nespôsobí žiadnu požiadavku stávkovke – OVERENÉ (E2E: 0 odchádzajúcich spojení; `build()` vytvára iba čítač exportu `BaseChromeAdapter`).
14. Vysoký objem, výpadky, reconnecty: žiadne stratené/vymyslené zmeny – OVERENÉ (E2E burst 40 rounds x 1033 fixtures, outage src_unreachable/src_reachable).
15. Táto tabuľka a výstup skriptu sú vo VERIFICATION.md – OVERENÉ (tento súbor; `check_integration.py` rc 0).

## Neoverené predpoklady

- Že sa kurzy chance.sk a tipsport.sk budú zhodovať aj v čase (bodové merania 25. 12. 2026 a 12. 11. 2026;
  priebežná zhoda by sa mala strážiť porovnaním – napr. periodickým párovým fetchom; pri rozchode by rodina
  stále bránila krížovej arbitráži, ale ceny by sa líšili).
- Že CF challenge na detaile je len intermitentný a nie trvalý blok kanála (merané ~5/8 pokusov v jeden deň;
  overiť dlhším meraním pri nasadení).
- Že `pagination.nextPage=true` sa dolistuje rovnakým telom s `page` (mechanizmus z tipsport kolektora;
  na chance.sk nebol v capture pozorovaný – overiť pri väčšej ponuke).
- Vyhodnotenie neklasifikovaných typov trhov (hráčové trhy, ázijské handicapy pre hokej, celé čiary s push):
  chýba písomný dôkaz settlement – overiť predpismi stávkovky alebo settlement evidence, dovtedy bez sémantiky.
- Limity tempa chance.sk (zdielané s tipsport? samostatný bucket?): NEOVERENÉ – centrálny rozpočet sa nastaví
  konzervatívne pri aktivácii a upraví podľa merania 429/403.

## Obmedzenia a zostávajúca práca

**Integrácia nie je pripravená na ostrú prevádzku** – zber je default OFF (kanonické veto `denied_403`) a chýba živý beh. Konkrétne kroky:
1. Kolektor `tools/bet365-cdp/chance.mjs` je hotový a offline otestovaný (`node tools/bet365-cdp/test-chance.mjs`); v `main.mjs` je zapojený cez `siteLoop` s explicitným gate (karta len s povolenou centrálou; bez nej ani navigácia). Gateway zapojenie je v tomto PR hotové: `KNOWN_SITES` odvodené z `registry.infos()` + existencia `cdp_source`, registrácia Chance len s povolenou centrálou (legacy režim ju nespustí ani pri `--sites chance`), legacy `AUX` zachovaný s guardmi izolácie, offline dôkaz ingest→plan→export v `cdp_gateway/tests_chance.py`.
2. Aktivácia (mimo scope tohto PR, koordinovane so správcom gateway): odstrániť statické veto `active_restriction: "denied_403"` pre `chance` v `surebet/source_budgets.json` revidovanou zmenou registra (doložené oprávnenie) a povoliť `chance` (enabled=true, mode=cdp) v bookmakers.json. Kým veto trvá, `enabled=true` ho neprebije a legacy `permits()`/automationSites ho obchádzajú – preto sú guardy v Node aj Gateway.
3. Nasadiť len so súhlasom majiteľa z clean merged main (proxmox2 je read-only; deploy postup
   deploy/production/README.md), potom zmerať živý beh (ingest_status.json, evidence zo živých dát)
   a doplniť verdikty REálny PREMATCH zber / komplexné pokrytie.
4. Periodicky strážiť 1:1 zhodu kanálov (párový fetch) – pri rozchode eskalovať ako design question.
