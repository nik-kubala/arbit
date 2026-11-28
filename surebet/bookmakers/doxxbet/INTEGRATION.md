# DOXXbet – integrácia

Adaptér: `surebet/bookmakers/doxxbet/` · identita kurzov `DOXXbet` (rodina `Doxxbet`) · web https://www.doxxbet.sk/
Stav: overené na záznamoch · posledné overenie 2026-11-24
Samostatné prevádzkové verdikty a ich rozsah: `VERIFICATION.md` (súhrnný stav ich nenahrádza).

## Čo adaptér zbiera

CDP cesta (browser-dependent, zdroj `prematch`): zoznamy `GetOfferList(live=0, TD/TM)` s predmetnými
trhmi `Výsledok` a detaily `GetOfferEventDetail(prematch)` pre zápasy z `wanted/hot`. Zbierajú sa všetky
zápasy, trhy a výbery, ktoré odpoveď nesie; filter športov/typov je len na strane zberača
(`doxx.mjs` trim, športy 1/4/5/23), nie v tomto balíku. LIVE (`LiveBetting=Y`) sa z CDP cesty neexportuje;
`INFO.live=False`. Natívny hybrid (REST + SignalR) existuje na vetve `feat/doxxbet-ingestion`, lokálne
overený, ne合并ovaný – nie je to táto cesta.

## Objavovanie zápasov a trhov

Reťazec: `GetOfferList` (denné zoznamy `TD`/`TM`, voliteľne `YYYY-MM-DD` nad 48 h) → `EventChanceTypes`
zoznam s jedným hlavným trhom na zápas (`Výsledok`, `complete=False`, `declared_markets = SideBet + 1`) →
`GetOfferEventDetail(eventId)` (plný detail, `complete=True`). Stránkovanie nie je – zoznam je jeden
POST na deň. Koniec zoznamu = prázdna/ABSENT odpoveď. Nové zápasy = nové `EventID` v ďalšom zozname;
zrušené = chýbajúci zápas v ďalšej snímke (store/pending). Trvalosť je ohraničená: zápas začatý viac než
6 h pred najnovším capture sa zo stavu odreže (`removed`) a začaté zápasy sa neplánujú na detail
(`cdp_source._prune`/`plan`; horizont = čas posledného capture, nie hodiny steny). Statusy sú natívne
`active/suspended/closed/canceled/inactive` (`mapping.STATUS`); zámok live `LiveBettingView=-1` platí len
pre LIVE, PREMATCH ostáva open bez iného signálu.

## Transport a protokoly

Dva procesy: (1) `tools/bet365-cdp/main.mjs` (automat, `SUREBET_NAME=prematch`, Chrome for Testing)
prezerá doxxbet.sk a cez CDP fetch vykonáva POST `GetOfferList`/`GetOfferEventDetail` v kontexte stránky;
platí tempo stropu **1,5/s** (predvolene **1,2/s**, `doxx_rps`), jeden request naraz (`K=1`), pri 403/429
zber 30 min stojí a tempo klesne na 75 %. Upload: `POST /api/ingest` (gzip, `X-Ingest-Token`) s predmetmi
`{url, body, data, captured_at}`. (2) `surebet.cdp_gateway` (127.0.0.1:8780) routuje upload podľa
`surebet.bookmakers.doxxbet.cdp_source.CaptureSource` a vystavuje `/odds/v1` z jedného `OddsStore`.
Scanner číta cez `wire.RemoteAdapter(INFO, INGEST_REMOTE doxxbet|CDP_GATEWAY_URL)`. Bez PulsScore,
bez prihlásenia, bez cookies. STOP pri 401/403/429/challenge: brána označí `auth_required`/`denied`/
`rate_limited`/`challenge`, zdroj je nepoužiteľný, retry nie je.

## Úvodný stav a priebežné aktualizácie

Snímka = prvý `collect()` po štarte/resync (`builder.reset()` → snapshot). Delta = rozdiel `Item` tokenov
(`BatchBuilder`). Kontinuita = epoch/seq store; strata dávky = zdroj nepoužiteľný do ďalšej snímky.
Konfirmácia ceny = `captured_at` odpovede, ktorá ju niesla (`confirmed_at = captured_at`, `max_age=600 s`
PREMATCH). Detaily sa porovnávajú medzi sebou a sú autoritatívne pre **množinu** trhov, novší zoznam pre
**ceny** trhov, ktoré nesie. Prehľad preto **neodoberá trhy detailu**: obnoví ceny trhov, ktoré nesie
(prehľad má len 'Výsledok' + dvojtip), ostatné trhy si držia svoj `confirmed_at` (`_merged_markets`).
Bez toho každý cyklus prehľad/detail vyrobil `market_removed` + `market_new` pre každý hlboký trh –
25. 11. 2026 to bolo 149 520 odstránení za 7 h (96 % trhov re-created). Detail z requeue, ktorý prišiel
po novšom prehľade, sa nezahodí: prekryje ním množinu trhov (trh, ktorý ním stávkovka prestala ponúkať,
zmizne) a ceny novšieho prehľadu ostávajú. Hlavičku zápasu (štart, stav, skóre) nesie novšie
pozorovanie – requeue staršieho detailu ju nesmie vrátiť dozadu (inak by most podal už začatý zápas ako
PREMATCH). Stav natívneho trhu sa prenáša aj na odvodený trh `<id>/double`, ale len ako
suspendácia/zatvorenie: prehľad nesie len hlavné trhy (1/X/2), takže OPEN natívneho trhu dvojtip
nepotvrdzuje a neotvára ho – inak by dvojtip ostal otvorený s pôvodnými kurzami až do expirácie. Staré
ceny sa nikdy znova nepotvrdzujú (`confirmed_at` trhu, ktoré dané pozorovanie neprinieslo, sa nemení).
Zdroj je `usable=True` len keď je aspoň jeden zápas; inak `syncing`. Nikdy sa neberie posledná cena po
vypršaní – most ju odmietne.

## Prečo táto stratégia

Natívny hybrid (REST + SignalR na `feat/doxxbet-ingestion`) existuje a je **lokálne overený** (jeden
`E_` odber s REST kontrolou PASS, dva rebríky STOP pre nejednoznačný ownership/sync). CDP zvolené
podľa cieľa tejto vetvy (jednotný server, jeden typ zberu, žiadny vlastný HTTP klient do stávkovky,
žiťa z main.mjs infra). Porovnanie: natívna cesta = lepšia čerstvosť a multiplexing, ale vlastný
plánovač, WS klines, SignalR negotiate a horší fail-closed pri synchronizácii; CDP = jednoduchší
fail-closed (zdroj je nepoužiteľný bez uploadu), jednotný plán (`wanted/hot`), ale čerstvosť limituje
strop 1,5/s. Dôvod voľby: dodržať cieľ „adaptovať main CDP kolektory na surebet-odds/1 + /odds/v1 +
Inspector"; prepnutie späť = `INGEST_REMOTE=doxxbet=<natívny server>` bez zmeny scanneru.

## Znovupoužité spoločné komponenty

Kontrakt `surebet-odds/1`, `BatchBuilder`, `Health`, `Coverage`, `OddsStore`, `wire.respond`,
`wire.RemoteAdapter`, most `bridge.export`, párovanie/arbitráž. Vlastné: `cdp_source.CaptureSource`
(routing podľa tvaru dát, LIVE filter, merge pravidlá, `plan()` wanted/hot), `mapping.overview/detail`
z vetvy (semantics s dôkazom zo záznamov, `mapping.RULES`). Žiadny `os.getenv`, žiadne `surebet.markets`.

## Mapovanie na kontrakt

Identita: `EventID` str(mapping) = natívne ID; trh = `EventChanceTypeID`, výber = `OddsID`; šport
`SportID` → scanner (`54` soccer, `53` icehockey, `58` tennis, `50` basketball, `82` tabletennis,
`55` volleyball, `52` handball, `178` esports; neznáme = `None`, stále sa zbierajú).
`confirmed_at = captured_at`, `max_age=600 s` (PREMATCH). Stavy `active/suspended/closed/canceled/
inactive` nezávisle na zápas/trh/výber. Sémantika len s dôkazom zo záznamov (tabuľka v COVERAGE.md „Sémantika
trhov“): hokej `uf:406`/`uf:412` predĺženie, `uf:1` (hokej, basketbal) 1X2 riadny čas + dvojtip ako dva trhy
(`<id>` a `<id>/double`, výbery sa nestrácajú), `uf:11`/`uf:18` hokej riadny čas, basketbal `uf:219`
„Výsledok (Vrátane predĺženia)“ víťaz vrátane predĺženia, hokejové úseky `uf:443`/`uf:459`/`uf:446`/`uf:452`
(výsledok, bez remízy, počet gólov, obaja dajú gól – obdobie z názvu trhu „N. Tretina - …“), `uf:186` (tenis, volejbal,
stolný tenis) víťaz. Pri `uf:1`/`uf:443` sa víťaz klasifikuje aj bez dvojtipov (LIVE záznam má také riadky),
dvojtip len pri úplnej sade 1X/12/X2. Futbal a hádzaná `uf:1` ostávajú `semantics=None` (remíza nedokazuje
riadny čas pri pohárovom predĺžení, herný plán v repozitári nie je); ostatné `settlement_unverified:<type_id>`
s presným dôvodom v COVERAGE.md „Neklasifikované a čo presne chýba“. Audit záznamu po športoch (počty
zápasov, trhov a dôvodov vyradenia) je v COVERAGE.md „Audit záznamu podľa športov“.
`declared_markets = SideBet + 1` z prehľadu.

## Konfigurácia, spustenie, testy

Server (brána): `python -m surebet.cdp_gateway serve --host 127.0.0.1 --port 8780 --state-dir DIR
--sites doxxbet`. Automat `tools/bet365-cdp/main.mjs` so `sites=[doxxbet]`, `collect_all=true`.
Scanner: `BOOKMAKERS=doxxbet python -m surebet.ingestion serve --host 127.0.0.1 --port 8774` —
`INGEST_REMOTE=doxxbet=http://127.0.0.1:8780` alebo `CDP_GATEWAY_URL=http://127.0.0.1:8780`.
Testy: `W/venv/bin/python -m surebet.bookmakers.doxxbet.tests` · brána:
`W/venv/bin/python .omp/skills/bookmaker-integration/scripts/check_integration.py doxxbet --inspector W`.
Inspector: `--export http://127.0.0.1:8780` (port 8790). Runtime závislosti: Node main.mjs +
Chrome for Testing; Python bez siete.

## Ladenie

`GET /api/status` (schema `surebet-collector-status/1`): stav doxxbet `enabled|denied|rate_limited|
auth_required|challenge|silent`, `accepted/rejected/last_accept_at`, `source.usable`, `collector_state`
(goals/round). Selektivne lomky: ticho >120 s = `silent`; `unusable` zdroj a dôvod v `source.reasons`.
`python -m surebet.ingestion status|explain` pre export. Typické poruchy: 403/429 (tempo 1,5/s prekročené)
→ 30 min stop; chýbajúci `collect_all` → detail odmietnutý `parse_error` (trimDoxx bez SportID).

## Známe obmedzenia

Detail pokrytie = strop 1,5/s kolektora; pri súmernej ponuke (branch dokázal 4,36–22 HTTP/s pre plné
potvrdenie) balancuje zoznam vs. detaily podľa plánu, ale hlboká ponuka sa potvrdí pomalšie než 600 s
a z arbitráže vypadne (fail-closed). TrimDoxx ochudobní zoznam na 4 športy/1 trh (nutný `collect_all`).
Virtuálne športy (153), Golden League, outright vetvy a LIVE mimo `live=0` CDP neochráva.
Kapacita a čerstvosť naživo NEOVERENÉ; len zaznamenané fixture.
