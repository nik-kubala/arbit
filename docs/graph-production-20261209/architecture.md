# Architektúra — kanonický produkčný strom `d28d5c5` (runtime `2abee9d5`)

Merge inspector-live `cf8aed4e` + automat-last-run `97023a90`
(merge-base `c476e06f`, disjunktné súbory, žiadne syntetické bajty —
`PRODUCTION_PINS.md`). Korekcia `d28d5c5` je len dokumentačná (formulácia
pins). Bindy diag88 mieria na neaktívne rooty (290a769d / e5ae4804) mimo
akejkoľvek import cesty — preukázane **nevykonané**; brána vykonala bd2dc7ed
a automat 97023a90. Konfigurovaný zdroj sa rovná last-run effective zdroju
pre každú jednotku; meškajú len piny interpretr device ExecStart. Viď
dokument o vlastníctve.

## Mapa systému

```
PREMATCH zber (zbieraj všetko, klasifikuj málo)
  natívne (vlastné procesy, export /odds/v1)
    Fortuna   surebet-server-fortuna  :8770  surebet.ingestion serve (BOOKMAKERS=fortuna)
    Tipos     surebet-server-tipos    :8772  surebet.ingestion serve (BOOKMAKERS=tipos)
  CDP (prehliadačový automat → brána :8780 → /odds/v1)
    automat@prematch  node tools/bet365-cdp/main.mjs (+stake.mjs, tipos.mjs, …)
    gateway           surebet.cdp_gateway serve   KNOWN_SITES=nike,doxxbet,tipsport,synottip,stake
                      AUX chance.sk → chance kanál tipsportu (nie samostatná lokalita)
    Tipsport LIVE     tipsport-receiver :8765 (surebet.tipsport_feed) — pri snapshot vypnutý

Zdieľané jadro (jeden kontrakt, tri nezávislé store)
  surebet/ingestion/  contract.py surebet-odds/1 · store.OddsStore (kontinuita)
                      bridge.py Semantics→markets kľúče · runtime.IngestProvider
                      registry.py auto-objavuje surebet/bookmakers/*
  scanner proces      OddStore (remote) → bridge.export → matcher.merge_sources
                      → arbitrage.find_surebets → publikačný guard → Telegram/panel
  inspector proces    vlastný OddsStore per lane (hub.Lane) → tracker/history SQLite
                      → arb search (arb.py) → SSE UI :8790
  gateway proces      vlastný OddsStore → /odds/v1/{snapshot,changes} pre scanner+inspector

Jadro párovania/arbitráže
  surebet/models.py Event/Quote · markets.py gramatika kľúčov · ingestion/semantics.py SPORTS
  surebet/matcher.py merge_sources/resolve · arbitrage.py find_surebets/family guard
  surebet/identity*.py + match_store.py overená identita (bez nej žiadny akčný tip)
```

Šablóna prematch lokalít ≠ aktívna prevádzka: zamýšľaných je šesť zdrojov
a po guard STOPe 9. 12. 2026 boli všetky zberové procesy zastavené (viď
flows.md). Mapa vyššie opisuje spôsobilosť kódu, nie živý stav.

Kľúčový invariant (AGENTS.md): každý proces prijíma `/odds/v1/changes` do
**vlastného** `OddsStore`; chybu store treba skontrolovať v bráne, scanner
runtime aj inspector hube — oprava jednej delty neopraví ostatné dve.

## Dôkazy z grafu

Postavené 9. 12. 2026 z commitu `2abee9d5`, len AST nad kódom, 513 code
súborov: **15 172 uzlov · 48 229 hrán · 334 komunít** (graph.json:
`directed:false, multigraph:false`). Extrakcia 91 % EXTRACTED / 9 % INFERRED,
token cost 0. God nodes: `Event` 454, `Fixture` 276, `OddsStore` 259,
`Quote` 249, `ArbHistory` 195, `run()` 163, `Health` 159, `MatchStore` 157.

Počty uzlov per balík (prefix source_file):
fortuna 308/6 súborov, nike 306/7, tipos 380/6, synottip 395/13, stake 167/5,
tipsport 589/15, doxxbet 117/5, bet365 300/13; ingestion 902, inspector 2277,
cdp_gateway 339, tools/bet365-cdp 1202, root extension/ 241.

Reprezentatívne overené traversály (viď `verify_graph.py`):
`def FortunaAdapter → surebet/bookmakers/fortuna/adapter.py:75`;
`chain main.main → scan_once → classify_opportunities → find_surebets`;
`callers merge_sources` (30+ miest vrátane testov fortuna/nike);
`importers surebet/ingestion/store.py` (všetky test moduly adaptérov + hub_source);
`explain OddsStore` (259 spojení). Cykly importov: 4 (všetky dĺžky 2;
napr. `ingestion/coverage ↔ ingestion/store` — známe, tolerované).

## Limity (čítať pred citovaním grafu)

- **Dynamický dispatch nie je AST hrana.** `registry.py` importuje adaptéry
  reťazcom (`importlib.import_module(f"{PACKAGE}.{mod.name}")`); smerovanie
  lokalít brány (`KNOWN_SITES`, `NATIVE`, `AUX`) a zoznamy lokalít
  `deploy/automat/prematch.json` sú reťazce/konštanty. „Ktoré lokality
  bežia pod prematch“ treba citovať z týchto riadkov, nie z ciest grafu.
  `chain FortunaAdapter → OddsStore` správne vracia *žiadnu cestu*
  (natívny adaptér → store ide cez dávkový kontrakt serve, nie priamym
  volaním).
- **Markdown nie je sémanticky extrahovaný** (build len nad kódom).
  Dôvodové smerovanie per adaptér v `INTEGRATION.md`/`COVERAGE.md` žije
  mimo grafu.
- **systemd unity Graphify detect neklasifikuje** (`.service` ∉ prípony
  code/doc). Vstupné body modulov ExecStart sú v grafe ako `.py`;
  spojenie unit→modul→lokality dokumentuje entry-points.md, nie graf.
- **Zdravotné varovania:** 3 779 dangling-endpoint hrán (volaní bez uzla,
  väčšinou stdlib/externé), 65 self-loopov, ~3,7 tis. same-endpoint
  collapsed hrán (nepriame uloženie spája paralelné relácie). `graph.json`
  je post-build; strata producenta v raw extrakcii je väčšia. Nepoužívaj
  počty hrán ako počty volaní.
- **Zámerne vylúčené:** payloady fixtures/testdata, balíkové kópie
  rozšírení, `.omp` agent scaffolding, shots. Citovaný fixture dôkaz ostáva
  na disku; graf dokazuje štruktúru, nie zaznamenané ceny.
