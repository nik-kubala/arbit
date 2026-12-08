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

Natívne `fixture.id` je identita, slug je adresa pre dotaz a Level 1 odkaz. Súťažná identita je natívne `tournament.id` v scope zdroja (`competition_id`); oboje je naživo opaque UUID. Slugová cesta `kategória/turnaj` je len navigačný údaj (`extra["tournament_path"]`, URL) a bez natívneho id sa `competition_id` neodvodzuje z textu. `market.extId` identifikuje inštanciu v zápase, `template.extId + specifiers` význam, `outcome.extId` výber v danej inštancii. Duplicitná ponuka v rôznych skupinách sa zlúči len na rovnakej identite; konfliktná dostupnosť/kurz alebo variant nedokazujú cenu. Neznámy údaj nie je wildcard. `mapping.RULES` vychádza z `providers/stake.py:market_of`: futbal (výsledok, DC, DNB, BTTS, polčas, polovičné totály/hendikepy), hokej (riadny čas oddelene od OT), tenis a volejbal (setové varianty, odlišné jednotky). Nie je to oficiálny settlement profil. Neznáme šablóny/varianty idú do Review Queue; bez dôkazu sa nepridáva pravidlo vyhodnotenia.

## Identita udalostí, súťaží a účastníkov – dôkazy (7. 12. 2026)

Preskúmané bez kontaktu so stávkovkou: syntetická fixture `fixtures/prematch.json` (vymyslené ID – nedokazuje reálnu prítomnosť), checked-in dotazy `tools/bet365-cdp/stake.mjs`, Mirov referenčný zdroj `assets/surebettester` (provider, `compare.js`, `stake-explore.js`, `stake-markets.js`, testovacie tvary „copied from live Stake 16. 11. 2026“), širší archív `assets/scrapery-porovnavac-20261124` a produkčné exporty z 2. a 7. 12. 2026. Záver pre každú úroveň:

**Zápas (`fixture.id`).** Reálne pozorovaný: produkčný export 7. 12. 2026 (vzorka 12:46 CET) mal vo všetkých 704/704 zápasoch natívne `fixture.id` v tvare opaque UUID (napr. `e7aaddcc-9d96-43ea-8a7c-ed7af6594fee`) – prítomnosť poľa v reálnych odpovediach je tým doložená. Tvar je **opaque**: nesmie sa predpokladať číselnosť ani poradie. Čo zostáva nedoložené: stabilita `id` naprieč časom a pri preložení zápasu (slug s kickoff ms sa mení) a nezávislé potvrdenie väzby `id`↔`slug` – interná kontrola `execDetail` prijme detail len pri zhode oboch, čo je konzistencia implementácie, nie nezávislý zdroj. Export z 2. 12. niesol slug ako identitu, lebo starý zberač `id` neodosielal; ani Mirov zberač ani archív `id` zápasu funkčne nepoužívajú (zlúčenie upcoming/live robia podľa `link` = slug cesty). Bez `id` sa riadok zahodí (fail-closed), takže exportovaná identita je vždy natívna.

**Súťaž (`tournament.id`).** Reálne pozorovaný: v tej istej vzorke 704/704 zápasov malo `extra.tournament_id` v tvare opaque UUID (napr. `656ef645-5872-4645-ae8c-001d74d9ce58` pre `spain/la-liga`), celkovo 156 dvojíc (šport, turnaj). Konzistenciu v rámci stránkovaného inventára koroborujú aj dvaja nezávislí zberači (Mirov `fetchSport`, archív A), ktoré zlučujú stránkové odpovede `tournamentList` výlučne kľúčom `t.id` – to je dôkaz použiteľnosti v rámci inventára za minúty až hodiny, **nie** dôkaz dlhodobej stability ani identity voči iným zdrojom. Implementované: `competition_id` nesie toto id ako text (opaque, bez normalizácie tvaru), vždy len v scope (`Stake`, `prematch`) – nie je to globálne ID ani ID inej stávkovky. Bez natívneho id je `competition_id` prázdne (žiadny fallback na slug).

**Účastníci.** Žiadne natívne ID v žiadnom doloženom tvare: všetky dotazy žiadajú len `teams{name qualifier}` a `competitors{name}`; žiadna zachytená odpoveď s `id` tímu/hráča neexistuje a introspekcia schémy sa nikdy nezaznamenala. Adaptér preto `participant_ids` nevypĺňa; účastníci sú mená s orientáciou podľa `qualifier`, pozičný fallback je označený `identity_conflict`. Presne chýbajúci dôkaz: zachytená odpoveď obsahujúca `id` v `teams`/`competitors` (pasívny záznam skutočného UI dotazu; vlastné sondy na nedokumentované polia sa neposielajú).

**Externé ID (napr. Sportradar).** V skúmaných odpovediach nie je doložené externé ID udalosti, súťaže ani účastníka. Tvar `variant=sr:correct_score:bestof:3` označuje variant trhu, nie udalosť; nepatrí do `refs`.

Dotazy sa nezmenili. Mapujeme už získavané `tournament.id`; pre ďalšie identifikačné polia nemáme doloženú schému ani odpoveď.

[Dokumentácia samostatného Stake Odds Data API](https://docs-odds-data.stake.com/) ukazuje v REST dátach dvojicu `provider` a `extId` (napr. `oddin`, `od:match:457818`) aj identitu súťaže a športu. Toto rozhranie používa API kľúč. Príklad nedokladá rovnaké polia v prehliadačovom GraphQL ani väzbu na konkrétne UUID v našej ponuke. Bez sanitized odpovede s preukázaným menným priestorom a väzbou ich nepridávať do registra. Nejednoznačné páry zostávajú v spoločnom review; názvy, čas a slug nie sú overená identita.

**Čo stačí na overenie páru.** UUID sú lokálne pre Stake. Spoločný register potrebuje buď zhodný identifikátor zápasu v auditovanom externom mennom priestore, alebo nezávisle overené väzby súťaže a oboch účastníkov. Zdrojové ID účastníka nie je nutné: overená väzba môže priradiť aj presný názov účastníka v danom zdroji a športe ku kanonickému účastníkovi (`identity.py`, `_derive_fixture`). Podobnosť mien, rovnaký čas ani samotné UUID súťaže takú väzbu nevytvoria.

## Konfigurácia, spustenie, testy

V `bookmakers.stake` centrálneho súboru `SUREBET_BOOKMAKERS_CONFIG`: `enabled:false`, `mode:"cdp"`, `desired_max_rps:10`, `workers:2`, `freshness.prematch_policy_mode:"unified_300s"`. V produkčnom základe `d92c231` je povolené aj technické maximum **10 HTTP/s**. Naposledy uložené adaptívne tempo/strop bolo **1/1**, nie skutočné tempo vypnutého procesu. Kandidátske TTL 300 s nemení podmienky publikovania. Vlastný `proxy` zo spoločného registra sa uplatňuje iba na Stake, tajomstvá odkazom `credentials_ref`. Overenie bez internetu: `python -m surebet.bookmakers.stake.tests`, `python -m surebet.cdp_gateway.tests`, `python -m surebet.ingestion evidence stake`.

### Ako čítať čerstvosť

Discovery hľadá turnaje; nepotvrdzuje tým ich trhy. Prechod turnaja môže jednou odpoveďou potvrdiť viac zápasov, ale vždy len skutočne vrátené trhy. Ak je turnaj splatný, posledný prechod mal jednu stránku a obsahuje viac zápasov, plánovač použije prechod namiesto rýchleho detailu jedného zápasu. Výslovná požiadavka Scanneru na konkrétny výber má naďalej vlastné overenie. Neúspešný prvý list má prestávku 5 až 60 s; nejde o nové potvrdenie.

Pri nedostatku rozpočtu rozhoduje aj počet naposledy vrátených otvorených trhov s použiteľným kurzom na stránku. Je to pomocný odhad, nie filter ponuky: zostáva rotácia športov, rezerva pre pozadie aj priorita zhody s inými zdrojmi. Hodnotiť počet rôznych zápasov a trhov potvrdených za posledných 300 s aj podiel do 30 s; samotný počet požiadaviek, rýchlosť prehľadávania katalógu ani jedno úspešné meranie na archíve nedokazujú lepšiu produkčnú čerstvosť.

Ak nie je splatná žiadna bežná práca, voľný worker bez fronty môže obnoviť výnosnú stránku skôr. Použije len počet otvorených trhov s aktívnou cenou z posledného **úplného jednostránkového** prechodu budúcich udalostí. Pri 16 trhoch je predčasný interval 180 s; štvornásobná výťažnosť ho skracuje na polovicu, nikdy pod 30 s. Chybný, prázdny alebo viacstránkový prechod odhad vynuluje. Počítadlo `collector_state.lanes.spare` eviduje dokončené predčasné prechody, nie počet potvrdených trhov. Nejde o nový rozpočet, vyšší hard limit ani o skrátenie povinného intervalu ostatných turnajov.

## Ladenie

V Inspectore rozlišovať natívne/klasifikované/použiteľné trhy, vek potvrdení, kurzové operácie verzus ostatné HTTP a WS, stav vlastníka verzus požadovaný stav brány. `disabled` sám nedokazuje STOP. Generácia uploadu musí zodpovedať grantu; stará alebo neprítomná generácia neobnoví ponuku.

**Pred zmenou grantu.** Skontrolovať `generation` a stav Stake v Gateway, čerstvosť plánu, generáciu a fázu producenta v `automat/prematch/status.json`, jeho STOP dôkaz a skutočný zoznam kariet. Lokálny token karty, serverový grant a posledné hlásenie v Inspectore nie sú zameniteľné. Ak Gateway hlási `silent`, ale worker a karta sú aktívne, grant naslepo neodvolávať. `sites.json` neupravovať editorom ani starým `surebetctl`: staré vydania pri zápise jednej stránky strácali generácie ostatných. V rozdelenom nasadení sa kód brány určuje podľa `PYTHONPATH` procesu; `ExecStart` môže určovať iba starší venv.

**Koordinovaná výmena.** Jediný vlastník výmeny spoločného workera. Počas migrácie neplatného grantu držať Stake vypnutý. Pred obnovením overiť guard, zhodu oboch nasadených revízií, konkrétny operátorský zákaz a neprítomnosť nového odmietnutia. Obnova musí dostať nový grant; po nej overiť skutočne prijaté trhy a vek ich vlastných potvrdení, nie iba otvorenú kartu. Pri regresii zastaviť iba Stake a overiť zánik jeho kontextu aj uploadov. **Neobnovovať starý `sites.json` ani token workera zo zálohy** – tým by sa mohol vrátiť odvolaný producent. Návrat spoločného softvéru koordinovať pri trvajúcom zákaze Stake.

## Známe obmedzenia

Kurzy a schému na živom Stake sme v tejto zmene netestovali. Žiadny garantovaný trhový deeplink, prefill tiketu, natívne HTTP, prevádzkový benchmark ani potvrdenie úplnosti. Koordinovať s vetvami SYNOTtip/Tipsport; neaktivovať starú a novú verziu naraz. Pri návrate najprv zastaviť vlastníka, preukázať nulový prenos, ponechať odmietnutia a nové dáta znova získať. Čísla a hranice dôkazu sú v [COVERAGE.md](COVERAGE.md) a [VERIFICATION.md](VERIFICATION.md).

V produkčnej kontrole po `d92c231` zostal Stake vypnutý a Chrome nebežal. Test 180 sekúnd bez HTTP a WS po STOP dokazuje vypnutie, nie rozpočet aktívneho kontextu. Pred zapnutím treba porovnať priznania jediného regulátora s požiadavkami prijatými serverom aj pri aktívnych workeroch a rámcoch. Úspech GraphQL bez presnej vrátenej trojice udalosti, trhu a výberu s cenou nie je potvrdenie.