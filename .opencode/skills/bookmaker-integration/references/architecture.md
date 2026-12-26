# Rozhranie kolektora

`INFO → registry.infos() → registry.build(key) → runtime.Runner → OddsStore`.
Pri samostatnom zberači alebo Gateway číta `RemoteAdapter` export `/odds/v1`.
Inspector číta ponuku, stavy a históriu; Scanner používa spoločný bridge, matcher,
revalidáciu a publikačné brány. Zdieľané kontrakty C1–C10 sú v `docs/SHARED_CONTRACTS.md`.

## Registrácia bez vedľajších účinkov

V `__init__.py` importuj `BookmakerInfo` a prípadne `SessionInfo` iba z
`surebet.ingestion.registry`. `key` je názov balíka, `bookmaker` unikátna
identita `Quote.bookmaker`, `family` spoločná pre príbuzné kanály, `site`
verejný web. Uveď `prematch`, `live`, `collector_mode` (`native` alebo `cdp`)
a `replaces` (`provider:…`, `ext:…`, `pulsescore:…`) podľa dôkazov.

`SessionInfo` je explicitné zaradenie do session, proxy a účtovných pohľadov.
Bez neho zberač nedostane exekučné oprávnenia. Jedinečné poradie, aliasy, názov,
obmedzenie `leg2_only` a výnimku `allow_explicit_direct` nastav iba v povolenom
rozsahu. `sk=True` samo nič neodomyká. Stav `FORBIDDEN` je predvolený,
Stake nesmie do LIVE a SYNOTtip smie byť iba druhá noha. Samostatne platí
overené storno, politika, limity, HALT a súhlas operátora.

`BOOKMAKERS` vyberá zdroje. `bookmakers.json` má prednosť pred predvoleným
režimom v INFO; vyžaduje sa rozpočet v `surebet/source_budgets.json`.
Pre nový zdroj uveď explicitne `enabled=false`. Zákaz zdroja, STOP, guard
ani povinnú trasu nesmie prelomiť explicitný štart či uložený stav.

## Výber a implementácia

| Režim | Vzor | Zodpovednosť |
|---|---|---|
| `native` | `surebet/bookmakers/fortuna/adapter.py` | `BaseHttpAdapter` v `ingestion.adapter`: `super().__init__(effective_info, clock=clock)` poskytne `_prematch`, voliteľný `_live_batches` a oddelené `resync(source)`. Adaptér riadi klienta, vlastné vlákna, pacing, zdravie a mapovanie. |
| `cdp` | `surebet/bookmakers/nike/adapter.py`, `cdp_source.py` | `BaseChromeAdapter` v `ingestion.wire`: `build()` vráti `MyAdapter.from_config(INFO)`. Číta explicitný export alebo Gateway. Izolovaný prehliadač vlastní kolektor. Doplň jeho povolené zapojenie a preklad dávok na strane Gateway. |

Pri explicitnom `INGEST_REMOTE` Runner preskočí `build()` a použije `RemoteAdapter`.
Ak čítač potrebuje vlastné schopnosti, v `adapter.py` deklaruj triedu s pôvodným
konštruktorom, napríklad `REMOTE_ADAPTER = NikeAdapter` pre odkazy na zápasy.
Over schopnosti cez `runtime.runner(key)` a odmietnutie prázdneho exportu.

Pri oboch režimoch zdokumentuj spôsob spustenia, prístupové predpoklady,
alternatívy, stránkovanie, aktualizácie, kapacitu, obmedzenia, obnovu a dôvod
voľby. Pri Chrome odlíš automatický rozsah od manuálne otvorených stránok,
izoluj profil, sleduj handshaky, rámce a bajty. Zastav iba vlastné zdroje.
Ak podporovaný prístup chýba, zdokumentuj medzeru a pozastav príslušný tok.

## Hranica a kontinuita

- `build()` je bez sieťovej prevádzky. Vráti `Adapter` s rovnakou identitou;
  konfigurácia môže zúžiť režimy. Zápas mimo nich zneplatní celú dávku.
  `start()` spustí zber, `stop()` uvoľní zdroje aj po čiastočnom štarte.
- `collect()` odovzdá pripravené dávky `surebet-odds/1`. Pre každý prúd drž
  samostatný `BatchBuilder`, `Health` a `Coverage`. Pri lokálnom zbere nečakaj
  v `collect()` na sieť. `Item.of(fx)` je vhodné pre malý stav; `Same` iba pri
  nemenných objektoch a presnom tokene obsahu.
- Nová epocha alebo strata kontinuity vyžaduje snímku. `resync(source)` resetuje
  len daný prúd. Pri chybe deklaruj nepoužiteľný stav a príčinu bez citlivých dát.
- `ready(live)` signalizuje prvý dokončený prechod. Voliteľné `refresh`,
  `boost`, `capabilities`, `deep_link_capabilities`, `review_evidence`, `status`
  majú podpisy v `surebet/ingestion/adapter.py`.
- Zachovaj ID udalosti, trhu, výberu, typy, orientáciu, čiary, jednotky, periódy,
  dostupnosť a časy. Ceny potvrdzuje presná odpoveď pre daný výber.
  `refresh` musí nájsť všetky požadované výbery samostatne. Po uložení Scanner
  prepočíta príležitosť a overí čerstvosť aj vyhodnotenie.
