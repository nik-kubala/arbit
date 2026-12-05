# Stake – integrácia PREMATCH

`BOOKMAKERS=stake` · `INFO.bookmaker=Stake` · `INFO.family=Stake` · `surebet-odds/1`.

## Čo adaptér zbiera

PREMATCH. Z každej získanej odpovede sa uchovajú natívne inštancie trhov a výbery vrátane neklasifikovaných a pozastavených. SRL/simulácie sú výnimka. Outright nemá sémantiku priameho zápasu. LIVE sa nespracúva.

## Objavovanie zápasov a trhov

`tools/bet365-cdp/stake.mjs`: katalóg športov a turnajov → stránky `fixtureList` po 50 zápasov → `groups → templates → markets → outcomes`. Bez filtra `winner`. Plán zohľadňuje spoločný signál prekrytia **podľa ID** a necháva časť požiadaviek na zápasy mimo prekrytia. Identita sa neučí z podobných cien ani z poradia výsledkov. Menovateľ všetkých športov a trhov nie je potvrdený.

## Transport a protokoly

Anonymná karta, rovnaký pôvod, `POST /_api/v1/graphql`, JSON `{query, variables}`. WS stránky sa meria, nie je zdrojom kurzov. Rozpoznaná výzva, zamietnutie, potreba prihlásenia alebo aktívny ACCESS-STOP nie sú podnetom na zmenu transportu ani proxy. Zber vlastní svoj BrowserContext; stav plánu a dôkaz jeho uzavretia sú oddelené.

## Úvodný stav a priebežné aktualizácie

`cdp_source.CaptureSource.accept()` → nemenné trhy s vlastným `confirmed_at` → `BatchBuilder` → `OddsStore`. Čas ceny je začiatok úspešnej požiadavky, čas prijatia je samostatný. Krátky detail neodstraňuje súrodencov. Vynechaný zápas sa odstráni až po preukázateľne kompletnom novšom turnaji; neskorý starý detail ho nevzkriesi. Neaktívne, expirované ani už začaté zápasy nedokazujú otvorenú prematch ponuku.

## Prečo táto stratégia

Existujúci kód dokladá neprihlásenú reláciu v prehliadači, nie autorizované sessionless Python HTTP s rovnakou ponukou. Natívny HTTP klient sa nezavádza naslepo. Jedna turnajová stránka vie amortizovať objavovanie a obnovu viacerých zápasov; `slugFixture(fixture:$f)` zúži revalidáciu na jediný zápas. Užší serverový filter inštancie alebo selekcie nie je preukázaný.

## Znovupoužité spoločné komponenty

CDP gateway, `OddsStore`, `BatchBuilder`, `wire`, identita a `overlap`, worker pool, `AdaptiveRate`, `RefreshCoordinator`, proxy register, politika PREMATCH, Inspector, Review Queue s XLSX, settlement a high-ROI workflow. Žiadny druhý matcher ani registrácia vlastnej proxy služby. Pri revalidácii sa vyžaduje otvorený zápas, presný trh a aktívny natívny výber; až potom sa prepočíta zisk.

## Mapovanie na kontrakt

Natívne `fixture.id` je identita, slug je adresa pre dotaz a Level 1 odkaz. `market.extId` identifikuje inštanciu v zápase, `template.extId + specifiers` význam, `outcome.extId` výber v danej inštancii. Duplicitná ponuka v rôznych skupinách sa zlúči len na rovnakej identite; konfliktná dostupnosť/kurz alebo variant nedokazujú cenu. Neznámy údaj nie je wildcard. `mapping.RULES` vychádza z `providers/stake.py:market_of`: futbal (výsledok, DC, DNB, BTTS, polčas, polovičné totály/hendikepy), hokej (riadny čas oddelene od OT), tenis a volejbal (setové varianty, odlišné jednotky). Nie je to oficiálny settlement profil. Neznáme šablóny/varianty idú do Review Queue; bez dôkazu sa nepridáva pravidlo vyhodnotenia.

## Konfigurácia, spustenie, testy

V `bookmakers.stake` centrálneho súboru `SUREBET_BOOKMAKERS_CONFIG`: `enabled:false`, `mode:"cdp"`, `desired_max_rps:10`, `workers:2`, `freshness.prematch_policy_mode:"unified_300s"`. V produkčnom základe `d92c231` je povolené aj technické maximum **10 HTTP/s**. Naposledy uložené adaptívne tempo/strop bolo **1/1**, nie skutočné tempo vypnutého procesu. Kandidátske TTL 300 s nemení podmienky publikovania. Vlastný `proxy` zo spoločného registra sa uplatňuje iba na Stake, tajomstvá odkazom `credentials_ref`. Overenie bez internetu: `python -m surebet.bookmakers.stake.tests`, `python -m surebet.cdp_gateway.tests`, `python -m surebet.ingestion evidence stake`.

## Ladenie

V Inspectore rozlišovať natívne/klasifikované/použiteľné trhy, vek potvrdení, kurzové operácie verzus ostatné HTTP a WS, stav vlastníka verzus požadovaný stav brány. `disabled` sám nedokazuje STOP. Generácia uploadu musí zodpovedať grantu; stará alebo neprítomná generácia neobnoví ponuku.

## Známe obmedzenia

Kurzy a schému na živom Stake sme v tejto zmene netestovali. Žiadny garantovaný trhový deeplink, prefill tiketu, natívne HTTP, prevádzkový benchmark ani potvrdenie úplnosti. Koordinovať s vetvami SYNOTtip/Tipsport; neaktivovať starú a novú verziu naraz. Pri návrate najprv zastaviť vlastníka, preukázať nulový prenos, ponechať odmietnutia a nové dáta znova získať. Čísla a hranice dôkazu sú v [COVERAGE.md](COVERAGE.md) a [VERIFICATION.md](VERIFICATION.md).

V produkčnej kontrole po `d92c231` zostal Stake vypnutý a Chrome nebežal. Test 180 sekúnd bez HTTP a WS po STOP dokazuje vypnutie, nie rozpočet aktívneho kontextu. Pred zapnutím treba porovnať priznania jediného regulátora s požiadavkami prijatými serverom aj pri aktívnych workeroch a rámcoch. Úspech GraphQL bez presnej vrátenej trojice udalosti, trhu a výberu s cenou nie je potvrdenie.