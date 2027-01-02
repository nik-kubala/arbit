# surebet-scanner

Zber PREMATCH kurzov, párovanie udalostí, normalizácia trhov, výpočet arbitráží
a nástroje Scanner, Inspector a BetTracker. Registrované zdroje vypíše
`python -m surebet.ingestion list`. Zoznam nepreukazuje povolenie ani stav zberu.

Pravidlá práce pre ľudí aj agentov sú v [AGENTS.md](AGENTS.md); ten má prednosť pred týmto súborom.

## Kde je čo

| Cesta | Obsah |
|---|---|
| `surebet/bookmakers/<key>/` | `INFO`, `adapter.build()`, mapovanie a offline testy |
| `surebet/ingestion/registry.py`, `surebet/bookmaker_registry.py` | register a odvodené pohľady pre proxy, relácie, Ledger a exekúciu |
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
- [Profilovanie Gateway, Scannera a Inspectora](tools/profiling/README.md) – `python3 -m tools.profiling --help`
- [Kooperatívny PREMATCH](docs/COOPERATIVE_PREMATCH.md) – voliteľný `surebet.coop`, Mac mini a záloha proxmox2, lokálne Scannery; predvolene vypnuté
- [Integrácia a offline dôkazy](docs/bookmakers/) podľa kľúča; niektoré balíky majú dokumenty priamo pri adaptéri. Prevádzkové poznámky sú v `docs/<Bookmaker>/`, párovanie v `docs/Matching/`.
- prevádzka: [docs/Operations/](docs/Operations/), [deploy/production/README.md](deploy/production/README.md)
  (nasadené revízie, `pull.sh`, ovládanie zberu z panelu)
- [Pilot v2](deploy/phase-b/README.md#pilot-v2): DRY-RUN, obmedzenia LIVE a postup nasadenia.
  [Kontroly pred zlúčením](surebet/execution/AGENTS.md#3-required-checks) bežia offline.
- graf architektúry: `graphify update .` → `graphify-out/` (lokálne, mimo gitu)

## Vývoj

```bash
uv venv --python 3.13
uv pip install -r requirements.txt
source .venv/bin/activate
export PYTHONPATH="$PWD"
cd "$(mktemp -d)"  # izolovaný pracovný adresár bez produkčnej konfigurácie
python -m surebet.ingestion list
python -m unittest surebet.ingestion.tests_registry surebet.ingestion.tests_adapter_parity
python -m unittest tests.analytics.test_registry_roles surebet.execution.tests_r45_live surebet.execution.tests_pilot_ledger
python "$PYTHONPATH/.opencode/skills/bookmaker-integration/scripts/test_gate.py"
python "$PYTHONPATH/.opencode/skills/bookmaker-integration/scripts/check_integration.py" --all
python -m surebet.tests           # celá offline sada, predvolene najviac 6 súbežných sád
python -m unittest surebet.tests_runner  # izolácia, návratové kódy a ukončenie spúšťača
node "$PYTHONPATH/tools/bet365-cdp/test-tipos.mjs"
```

`python -m surebet.tests --list` vypíše vstupné body vrátane adaptérov z registra.
`--jobs 1` ich spustí sériovo v uvedenom poradí, `--jobs 2` až `--jobs 12` súbežne.
`--match PATTERN` (`-k`, možno opakovať) vyberie cielené sady podreťazcom alebo
vzorom (`*`, `?`, `[]`), `--fail-fast` po prvom zlyhaní už nezačína nové sady.
Na macOS a Linuxe dostane každá sada vlastný proces, pracovný adresár, `HOME` a krátky
súrodenecký `TMPDIR`. Spúšťač použije bezpečný absolútny `TMPDIR` do 40 bajtov,
inak `/tmp`. Po ukončení skupiny procesov vypíše výstup a zmaže dáta sady. Cache `.pyc`
sa zdieľa iba počas jedného behu. Neúplný register, chyba, predčasný koniec alebo
ponechaný podproces znamenajú neúspech. `surebet-release` testuje balík vždy sériovo;
platí to aj pri staršom skripte vďaka rozpoznaniu adresára `releases/.build-REV`.
`check_integration.py --all` spúšťa kľúče súbežne (`--jobs`, predvolene min(4, CPU)).

CI na každom PR spúšťa aj `surebet.arbitrage_calc_tests`, `surebet.arbitrage_alt_tests` a testy v `tests/analytics/`.
Pri zmene výpočtov spusti tieto moduly aj lokálne z dočasného adresára.

Podporované Pythony: 3.11, 3.13 a 3.15. Tajomstvá nikdy necommituj; vzor je `.env.example`.
Pri pridávaní zdroja postupuj podľa [bookmaker-integration](.opencode/skills/bookmaker-integration/SKILL.md).
Namiesto `--all` možno zadať jeden kľúč. Kontrola používa záznamy a lokálny Inspector.

Scanner v bežnej prevádzke nezapína `cProfile`: na Pythone 3.13 spomaľuje aj súbežné čítanie dávok.
Časy pomalých skenov a ich fáz zostávajú v logu. Na jednorazové profilovanie spusti v prázdnom
dočasnom adresári s nastaveným `PYTHONPATH` a izolovanou konfiguráciou
`python -m surebet.main --demo --once --profile-scan`. Iné kombinácie s `--profile-scan` nie sú povolené.
Demo nemení produkčný súbor, ak beží v oddelenom adresári.

### Offline kontrola anotácií párovania

Pred `surebet.match_eval report` spusti nad anonymizovanými súbormi
`python -m tools.pair_consistency pairs.jsonl --identities identities.jsonl`.
Použi samostatné riadky párov ako z `silver`. Výstup `curated` je spoločný objekt, jeho polia
`pairs` a `identities` treba najprv zapísať do samostatných súborov JSONL.
Kontrola prejde celý graf. Voliteľné `--identities` doplní počty chýbajúcich identít
a párov mimo hodnotenia. Kód 1 znamená rozpor alebo nejednoznačnosť, 2 chybný vstup.

Podľa čísel riadkov prever rozpory identity a orientácie aj kombinácie `unsure` s rozhodným
verdiktom a viac zdrojov pre jeden pár. Spoločné externé ID samo nepotvrdzuje orientáciu.
Pre každý hodnotený pár ponechaj po ručnom posúdení jedinú kombináciu `label` a `source`
(chýbajúci zdroj je `?`). Zhodné opakovania aj v opačnom poradí sa rátajú raz.
Pri nejednoznačnosti hodnotenie skončí bez prepísania reportu.

### Offline rozklad podielu overených identít

Analytici a agenti môžu porovnať dve anonymizované snímky príkazom
`python -m tools.identity_mix pred.json potom.json`. Vstupom je `TelemetrySnapshot`,
balík s poľom `snapshot` alebo výsledok s `bundle.snapshot`. Stačí aj samotné `sport_stats`.
Ak je prítomný `filter_funnel`, súčty `n_all_2leg` a `n_identity_verified` za všetky športy
musia sedieť s `strict_2leg_sk_episodes` a `identity_verified_2leg`. Chybný vstup vráti kód 2.

Menovateľ tvoria epizódy Inspectora s dvoma slovenskými stávkovkami a dvoma zodpovedajúcimi
nohami. Do čitateľa vstupuje len `identity_verified=1`. Chýbajúci príznak nemení menovateľ,
chýbajúci šport producent označí ako `unknown`. Scanner, publikácia a overenie pravidiel
vyhodnotenia majú samostatné počty. Podiel nemeria presnosť ani úplnosť párovania.

`all_group` opisuje celok. Rozklad zahŕňa iba športy s kladnými menovateľmi v oboch
snímkach (`common_group`). Pokrytie je ich podiel na počte epizód každej snímky.
Bez spoločných športov je `decomposition` rovné `null`. Na prieniku označme pôvodný podiel P,
nový N a priemer nových podielov vážený pôvodnými počtami epizód A. Zmena v športoch
(`within_sport_pp`, A − P) a vplyv skladby (`sport_mix_pp`, N − A) spolu pred zaokrúhlením
dávajú N − P v percentuálnych bodoch. `sign_reversal` porovnáva znamienka N − P a A − P,
aj keď sa jednotlivé športy menia rôznym smerom. `sign_reversal_all_group` porovnáva
zmenu celku s A − P. Pri porovnaní znamienok sa zmeny do 10⁻¹² bodu považujú za nulové.
V syntetickom príklade P = 82 %, A = 92 % a N = 28 % dáva zmena v športoch +10 bodov
a zmena skladby −64 bodov, spolu −54 bodov.

Ku každej snímke dolož definíciu kohorty, čas extrakcie, skutočné časové okno a prekryv
epizód s druhou snímkou. Extrakcia číta históriu bez časového filtra a tá istá epizóda
môže zmeniť stav overenia. Pokrytie športov neurčuje prekryv epizód. Pri neznámom prekryve
opisuj iba snímky. Z rozkladu nemožno odvodiť príčinu zmeny.

## Prevádzka

Produkcia beží na proxmox2 ako systemd jednotky `surebet-server-*` ovládané cez `surebetctl` (root).
Zdroje sa spúšťajú/zastavujú a odmietnutia obnovujú aj z Inspectora (Prevádzka → Ovládanie PREMATCH zberu) cez
SSH tunel; obnova ide len cez `surebetctl resume` s review incidentu a nikdy neobchádza guard ani odmietnutie
upstreamu. Postup je v [deploy/production/README.md](deploy/production/README.md).
BetTracker: [denné zálohy, kontrola obnovy a postup pred nasadením](docs/redesign-bettracker-api.md#zálohy-pred-nasadením).

V operátorskom Inspectore otvor **Server** (`#server`) pre rezervu RAM do STOP, grafy zdrojov,
RSS/PSS a revízie služieb, počty HTTP 403 a 429 podľa zberača, stav záloh a uložené profily.
Pomlčka označuje chýbajúce meranie. [Zdroje a obmedzenia meraní](docs/SHARED_CONTRACTS.md#diagnostika-servera).
