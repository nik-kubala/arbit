# surebet-scanner

Zber PREMATCH kurzov šiestich stávkoviek (Fortuna, Niké, Tipos, SYNOTtip, Stake, Tipsport), párovanie
udalostí, normalizácia trhov, výpočet arbitráží a prevádzkové nástroje Scanner/Inspector.

Pravidlá práce pre ľudí aj agentov sú v [AGENTS.md](AGENTS.md); ten má prednosť pred týmto súborom.

## Kde je čo

| Cesta | Obsah |
|---|---|
| `surebet/bookmakers/<bookmaker>/` | adaptéry stávkoviek (natívne HTTP aj CDP) |
| `surebet/fortuna/`, `surebet/ingestion/` | natívne zberače, PoliteHTTP, AdaptiveRate, OddsStore |
| `surebet/cdp_gateway/` | brána: stránky, generácie, granty, príjem dávok |
| `surebet/main.py`, `surebet/arbitrage.py` | Scanner a výpočet arbitráží |
| `surebet/inspector/` | Inspector (UI + API, panel ovládania zberu) |
| `surebet/server/` | monitor, collection guard, broker ovládania zberu |
| `tools/bet365-cdp/` | PREMATCH automat v prehliadači (Node) |
| `deploy/` | `surebetctl`, systemd jednotky, inštalácia; `deploy/production/` = manifest produkcie |
| `.opencode/skills/bookmaker-integration/` | skill pre agentov: pridanie alebo rozšírenie stávkovky |

## Dokumentácia

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) – tok dát a komponenty
- [docs/SHARED_CONTRACTS.md](docs/SHARED_CONTRACTS.md) – spoločné kontrakty adaptérov
- [Kooperatívny PREMATCH](docs/COOPERATIVE_PREMATCH.md) – voliteľný `surebet.coop`, Mac mini a záloha proxmox2, lokálne Scannery; predvolene vypnuté
- per stávkovka: `docs/<Bookmaker>/README.md` (Fortuna, Nike, Stake, Synottip, Tipos, Tipsport), párovanie v `docs/Matching/`
- prevádzka: [docs/Operations/](docs/Operations/), [deploy/production/README.md](deploy/production/README.md)
  (nasadené revízie, `pull.sh`, ovládanie zberu z panelu)
- graf architektúry: `graphify update .` → `graphify-out/` (lokálne, mimo gitu)

## Vývoj

```bash
uv venv && uv pip install -r requirements.txt
# testy (offline, zapisujú runtime JSON do aktuálneho adresára → spúšťaj z dočasného adresára)
cd "$(mktemp -d)" && PYTHONPATH=/cesta/k/surebet-scanner \
  uv run --no-project --python 3.11 --with-requirements /cesta/k/surebet-scanner/requirements.txt python -m surebet.tests
node tools/bet365-cdp/test-tipos.mjs        # testy automatu
```

CI na každom PR spúšťa aj `surebet.arbitrage_calc_tests`, `surebet.arbitrage_alt_tests` a testy v `tests/analytics/`.
Pri zmene výpočtov spusti tieto moduly aj lokálne z dočasného adresára.

Podporované Pythony: 3.11 a 3.14. Tajomstvá (`.env`, proxy, cookies) nikdy necommituj; vzor je `.env.example`.

Scanner v bežnej prevádzke nezapína `cProfile`: na Pythone 3.13 spomaľuje aj súbežné čítanie dávok.
Časy pomalých skenov a ich fáz zostávajú v logu. Na jednorazové profilovanie spusti v prázdnom
dočasnom adresári s nastaveným `PYTHONPATH` a izolovanou konfiguráciou
`python -m surebet.main --demo --once --profile-scan`. Iné kombinácie s `--profile-scan` nie sú povolené.
Demo nemení produkčný súbor, ak beží v oddelenom adresári.

## Prevádzka

Produkcia beží na proxmox2 ako systemd jednotky `surebet-server-*` ovládané cez `surebetctl` (root).
Zdroje sa spúšťajú/zastavujú a odmietnutia obnovujú aj z Inspectora (Prevádzka → Ovládanie PREMATCH zberu) cez
SSH tunel; obnova ide len cez `surebetctl resume` s review incidentu a nikdy neobchádza guard ani odmietnutie
upstreamu. Postup je v [deploy/production/README.md](deploy/production/README.md).
