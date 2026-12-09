# Kontrakty — zdieľaný wire, sémantika, čerstvosť

Jediný zdroj pravdy je kód; tento súbor naň len odkazuje.

## Wire: `surebet-odds/1`

- `surebet/ingestion/contract.py`: `Batch`/`Fixture`/`Market`/`Selection`/
  `Health`, `SNAPSHOT` vs delta, `CLOCK_AHEAD_SEC`, `market_confirmed_at()` /
  `market_confirmation_trusted()`. Adaptéry odosielajú dávky; nikdy
  neskladajú `markets.py` kľúče (kľúče vznikajú v `ingestion/semantics.py`).
- Transport: `ingestion/wire.py` (`RemoteAdapter`, klient `/odds/v1`),
  `ingestion/publish.py` (NDJSON/delta export), `ingestion/locks.py`.
  Epoch/seq ostávajú natívne per producent; dostupnosť producenta je
  samostatná vrstva — nikdy syntetické dávky.
- Store: `ingestion/store.py` `OddsStore.apply()` (L166) stráži kontinuitu:
  medzera alebo ticho ⇒ zdroj nepoužiteľný, kým nepríde čerstvý snapshot
  (`Adapter.resync`). Použiteľnosť per trh používa vlastné `confirmed_at`
  trhu + effective TTL; hodinami fixture sa nesmie pochovať čerstvý trh
  (viď pravidlo kontinuity v AGENTS.md). Rovnaká trieda store beží v bráne,
  scanner runtime (`ingestion/runtime.py`, `IngestProvider` L186)
  a inspectore (`hub.Lane`).

## Sémantika

- `ingestion/semantics.py`: `Semantics`/`SPORTS` — trh dostane význam len
  s dokázanými pravidlami vyhodnotenia; inak nesie `note` (zbieraj všetko,
  klasifikuj málo — nikdy nepublikuj nepotvrdené ako overené).
- `surebet/markets.py`: gramatika kľúča (`h2h → home`, čiary `.5`
  samostatne, celé/štvrť čiary len cez konzervatívne páry/axis covers).
- Výnimky vyhodnotenia per stávkovka: `surebet/settlement_rules.py`
  (90 minút vs predĺženie, znamienko/poradie, `REFERENCE_ONLY_BOOKS`,
  predvolene `bet365` v `config.py:345`).
- Identita: `surebet/identity*.py` + `match_store.py` (overený register).
  Scanner/inspector vydávajú akčné tipy len pre overenú identitu;
  `matcher.merge_sources` (L1495) / `resolve` ju rešpektujú. Globálny
  `BOOK_FAMILY` nikdy nemení fleet merge (`inspector/fleet.py`).

## Čerstvosť / publikácia

- `Quote.expires` vždy filtruje v `arbitrage._fresh`, aj pri vypnutom limitu
  veku; presná revalidácia výberu + ceny pred alertom; stupne čerstvosti
  15 s/30 s/300 s (AGENTS.md). Správanie pripájajú
  `ingestion/freshness.py` + `publication_freshness_tests.py`.
- Rate rozpočty: `surebet/source_budgets.json` (schéma
  `surebet-source-budgets/1`) + 5-vrstvová konfigurácia `bookmaker_config.py`
  (operátorské `bookmakers.json` → rozpočty → legacy env → tajomstvá →
  runtime stav). Šesť autorizovaných stropov 20/20/10/10/10/10; chance
  `denied_403`, bet365 `reference_only` (viď flows.md). Strop nie je
  prevádzkové tempo a nikdy neprebíja runtime ACCESS-STOP / 401 / 403 / 429
  (fail-closed; STOPPED odstraňuje len človek, SYNOTtip `auth_required`
  potrebuje operátora).
