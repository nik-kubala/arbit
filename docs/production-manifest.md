# Produkčný manifest — skutočne spustený kód na proxmox2

Inventúra 2026-12-11 (len čítanie, žiadny reštart ani zápis na serveri zo strany tejto úlohy).
Strojový formát: `deploy/production/manifest.json`. Táto vetva: `sync/production-20261211`
z `reconciliation/production-20261209` (`14c9ef4a…`), worktree
`/Users/nkubala/Projekty/surebet-scanner-worktrees/sync-prod-20261211`.
Hlavný checkout (`feat/tipsport-dashboard`, necommitnutý) sa nedotkol.

Kľúčové pravidlo čítania: **výkonný kód neurčuje ExecStart interpretér, ale `PYTHONPATH`
 (+ WorkingDirectory pri automat-e).** Viaceré unity majú starý venv pin — venvy nenesú
balík `surebet`, preto je to inertné. Overené aj cez `/proc/<pid>/environ` živých procesov
po reštarte 2026-12-11 00:03–00:07 (guard `d92c2319…`, gateway, fortuna, tipos,
xvfb/browser/automat@prematch, scanner `352fcb08…` PID 3357799) a starších monitor/inspector.

## Tabuľka komponentov

| Komponent | Unit | Nasadená revízia (výkonná) | Git lokálne | Stav syncu |
|---|---|---|---|---|
| collection guard | `surebet-server-collection-guard` | `d92c2319832380c4dddc34cca5c19be5692f28ba` | commit | identical |
| monitor | `surebet-server-monitor` | `53342a86c523…` cez `current` + patch 10.12. 20:06 | commit | synced (patchovaná verzia) |
| inspector/API/UI + identity | `surebet-server-inspector` | `cf8aed4e0248…` + patch 10.12. 20:07 (10 súborov) | commit | synced; `arb_history.py` z cf8a |
| gateway (nike/doxxbet/tipsport/synottip/stake) | `surebet-server-gateway` | PYTHONPATH `5c504a2b0026-synottip-mc` (= bd2d + Synottip hotfix `5c504a2b`, od 11. 12. 00:40), venv `290a769d…` | commit | identical (bd2d + 5c504a2b) |
| scanner/arb (`surebet.main`) | `surebet-server-scanner` | `352fcb08d35c…` (+contract patch) | commit, nie predok bázy | synced (novšia zdieľaná verzia) |
| fortuna PREMATCH | `surebet-server-fortuna` | PYTHONPATH `c476e06f…`, venv `65d0a4ef…` | commit | bookmaker identical; ingestion novšia |
| tipos PREMATCH | `surebet-server-tipos` | PYTHONPATH `c476e06f…`, venv `4d406aaa…` | commit | bookmaker identical; ingestion novšia |
| tipsport PREMATCH | gateway (`--sites …tipsport…`) | `bd2dc7ed…` + automat `97023a90…` | commit | synced |
| automat (node) | `surebet-server-automat@prematch` | `97023a901356…/tools/bet365-cdp`, node `current` v22.21.1 | commit | identical |
| browser/xvfb/vnc | `browser@prematch`, `xvfb@prematch`, `vnc@prematch` | browser `95ab32cb…`, xvfb/vnc `current` | commit | synced |
| tipsport-live/bet365 receivery | `tipsport-receiver`, `bet365-receiver` (disabled) | `53342a86…` cez `current` | commit | identical |
| housekeeping | `surebet-server-housekeeping[.timer]` | `53342a86…` cez `current` | commit | identical |
| collection-ops broker | — (žiadny nainštalovaný unit) | len súbory v stagingu `344b762e…` | tree-only | súbory synced, **nebeží** |
| surebetctl/surebet-release | CLI cez `/usr/local/sbin/` | ctl→`c476e06f…` (9431e340…), release→`current` (835f737b…) | commit | worktree = 344b; exact kópie v `deploy/production/` |
| systemd unity/drop-iny | `surebet-server-*`, `surebet-ro-*` | `/etc/systemd/system` ako nájdené | — | synced redigovane (137 súborov) |
| ro-access | `surebet-ro-*` | `/usr/local/lib/surebet-ro` (1.12.) | — | synced bez kľúčov |
| firewall | `surebet-server-firewall` (disabled) | `/etc/surebet-server/firewall.nft` | — | not-synced (disabled) |

Chýbajúce revízie lokálne: **žiadna** z výkonných revízií nechýba — všetkých 14 kontrolovaných
je lokálne commit, okrem `344b762ebf07…`, ktorý je lokálne len **strom (tree), nie commit**.
Five `fortuna-*` variant adresárov a `.build-*` nie sú výkonné revízie (REVISION = placeholder/
variant mená) — nepatria do runtime tabuľky.

## Staging `344b762e…` a patch na mieste (10.12. 20:06–20:07)

`344b762ebf07ec58c0882862e9463852e808ec07` je 10.12. 19:27 extrahovaný balík (prematch-ops).
Žiadna živá unit ho nemá v PYTHONPATH ani ExecStart. Jeho strom je superset cf8a
(+ `PRODUCTION_PINS.md`, collection-ops unity, tipsport `structure_*.py`, …) a pre väčšinu
súborov sa zhoduje s patchmi na mieste. Preto sa stal základom overlayu, ale **nie slepo**:
vlastnícke výkonné verzie majú prednosť (viď konflikty).

Patch na mieste vo vnútri pinutých release adresárov (nie je v zodpovedajúcich commitoch):

- `current (53342a86)`: `server/monitor.py`, `server/memory_monitor.py`
- `cf8aed4e (inspector)`: contract, collection_ops, memory_monitor, inspector
  `__main__/hub/server/tracker/collection_routes`, static `app.js/app.css`
- `bd2dc7ed (gateway PYTHONPATH)` a `352fcb08 (scanner)`: len `ingestion/contract.py`

## Konflikty a ich riešenie (namiesto tichého výberu)

1. **`ingestion/contract.py`** — patchovaná verzia `be8e5cc5…` (cf8a+bd2d+352f+344b) vs.
   `c476…` `c48c731f…` (fortuna/tipos PYTHONPATH) vs. `current` `b20fb048…` vs. `d92c` `1ac09f1f…`.
   **Vybrané `be8e…`** (najnovšia, štyrikrát rovnaká). Dôsledok: lokálny strom je novší než
   kontrakt, ktorý fortuna/tipos skutočne spúšťajú. Netvrdiť opak.
2. **`ingestion/runtime.py` + `bridge/store/wire` + `main.py`** — scanner `352fcb08`
   (runtime `c867bf0e…`, main `b16994c9…`, nový `am01.py`) vs. 344b/inspector verzie
   (`1dd3c3c1…`/`58ba5b1a…`) vs. gateway bd2d verzia. **Vybrané `352fcb08`** (vlastník
   `surebet.main`, env `SUREBET_AM01_UNTIL`, commit 9.12. 15:52).
   Riziko: inspector cf8a bol prevádzkovaný so svojím runtime; kompatibilitu ukazuje až test.
3. **`inspector/arb_history.py`** — cf8a patch `75442a73…` vs. 344b staging `ca64c1ee…`.
   **Vybraná cf8a** (vlastník inspector, bežiaci proces).
4. **`server/monitor.py`** — patchovaná `c44bbecc…` (current+344b) vs. ostatné `5e0f3b45…`.
   **Vybraná patchovaná** (vlastník monitor).
5. **`deploy/bin/surebetctl|releases`** — vykonané kópie (c476/current) vs. 344b staging.
   Worktree má **344b**; presné vykonané kópie sú v `deploy/production/surebetctl` a
   `deploy/production/surebet-release` (hashy 9431e340…/835f737b…).
6. **Diagnostické bindy diag88** (`gateway.py 90eb45f8…`, `tipos.mjs 05a0558b…`) cielené na
   neaktívne korene (`290a769d…`, `e5ae4804…`) — nie sú na import ceste, **neboli** prekryté.
   Vykonané súbory zostávajú bd2d `gateway.py 15dabd06…` a automat 97023 `tipos.mjs 8a0c6048…`.
   Bind review-xlsx je obsahovo no-op (hash `2f61f788…` rovnaký ako cf8a/worktree).
7. **Tipsport cdp_source** — 344b staging verzia sa líši od bd2d/cf8a. Ponechaná **344b**
   (staging-najnovšia); bd2d gateway stále spúšťa staršiu — označené, nie skryté.

## Čo nie je synchronizované a prečo

- **Všetky `*.md`** (110 súborov v 344b strome vrátane `PRODUCTION_PINS.md`, `docs/**`):
  tvrdé pravidlo — žiadny Markdown v lokálnom projekte neprepísať/zmazať. „not synced: markdown“.
- `venv/`, `__pycache__/`, `.omp/skills/**` kópie, `*.zip` artefakt — nie runtime.
- Hodnoty z `/etc/surebet-server/*.env`, `secrets.env`, `wave2b-bookmakers.json`, `sources.conf`:
  len názvy kľúčov/štruktúra v `deploy/production/etc-surebet-server/*.env.example`
  (hodnota vždy `<redacted>`). `monitor.env` na serveri neexistuje (voliteľný) — príklad to hovorí.
- `authorized_keys`, SSH host kľúč, DB/stav/logy, profily prehliadača, `firewall.nft` (disabled unit).
- Collection-ops broker: súbory sú v strome (staging), ale unit na serveri **nenainštalovaný**,
  socket nepočúva. Inspector má len `SUREBET_COLLECTION_SOCKET` env z drop-inu.

## Testy (worktree, offline)

- Python 3.11: `uv run --no-project --python 3.11 --with-requirements requirements.txt python -m surebet.tests` — **PASS** („Všetky testy prešli ✅“, exit 0).
- Python 3.14: rovnaký príkaz s `--python 3.14` — **PASS** (exit 0).
- Poznámka ku koherencii: samotný 344b staging nestačí — chýbali scanner-owner súbory z `352fcb08`
  (`scanner_control.py`, `tests_scanner_control_smoke.py`, 352f verzia `tests_scanner_spool.py`,
  `scanner_arb_history.py` s `begin_quiesce`). Doplnené zo scanner revízie; bez nich test padal
  na importoch. To je súčasť riešenia konfliktu č. 2 vyššie.

## Overenie hashmi (lokálne == server)

Kľúčové súbory overené sha256 proti výkonnej ceste na serveri (vybrané):

- `contract.py be8e5cc523a6d453…` = cf8a/bd2d/352f/344b patch
- `monitor.py c44bbecc…`, `memory_monitor.py 390c5035…` = current patch = 344b
- inspector `hub.py 10e40e9b…`, `arb_history.py 75442a73…`, `app.js 103e1d49…`, `app.css 865b0ec0…` = cf8a patch
- gateway `gateway.py 15dabd06…` = bd2d = 344b; automat `main.mjs eb6800d4…`, `tipos.mjs 8a0c6048…` = 97023 = 344b
- receiver-y `ff0a716a…`/`ccd0aad8…` = current = 344b; `collection_guard.py 3bef7d24…` = d92c = 344b
- `surebet-browser 23f40205…` = 95ab (výkonná) = 344b; `review_xlsx.py 2f61f788…` = cf8a = overlay

Plný zoznam (cca 200 zmenených/nových súborov vrátane `deploy/production/**` a scanner-owner doplnení) je v `git diff`
voči `reconciliation/production-20261209`, hash každého súboru je reprodukovateľný
`sha256sum` na uvedenej serverovej výkonnej ceste.

## Hlavný checkout: 22 untracked súborov (odporúčanie pre rozhodnutie)

Zdroj: `surebet-scanner-quarantine/20261211/untracked-vs-recon.json`, kľúč `differs_from_recon`.
Porovnané s výkonnými bajtmi na serveri (nie s 344b stagingom):

- **Identické s produkciou (1)**: `surebet/inspector/arb_history.py` = cf8a patch `75442a73…`
  (zhodné aj s touto vetvou).
- **Odlišné od produkcie — hlavný checkout má vlastnú, nikde inde na serveri nevyskytujúcu sa
  verziu (8)**: `cdp_gateway/gateway.py` (`8a36ff5c…`, produkcia bd2d `15dabd06…`),
  `inspector/static/app.css` (`bca1b0a3…` vs. cf8a `865b0ec0…`),
  `inspector/static/app.js` (`06a2ecd8…` vs. `103e1d49…`),
  `inspector/test_arbview_dom.mjs`, `inspector/tests_arb_history.py`,
  `tools/bet365-cdp/main.mjs` (`101f0179…` vs. 97023 `eb6800d4…`),
  `tools/bet365-cdp/tipsport.mjs` (`5aa17c20…` vs. 97023 `1c248ec3…`).
  (Počítané vrátane gateway/test súborov nižšie — presný zoznam v manifeste/finálnom reporte.)
- **Odlišné od produkcie — hlavný checkout = cf8a revízia (inspector pin), produkcia gateway/automat
  beží na inej revízii (zvyšok)**: napr. `tipsport/cdp_source.py` v hlavnom checkoute = cf8a,
  produkcia gateway = bd2d (`15041516…`, = aj 344b); automat `stake*.mjs/tipsport-plan.mjs` v hlavnom
  = cf8a, produkcia automat = 97023.
- **MD dokumentácia (3× `INTEGRATION.md`)**: hlavný checkout = cf8a bajty, produkcia 344b má novšie;
  produkcia ich nespúšťa — podľa pravidla „*.md neprepisovať“ rozhodnutie patrí vlastníkovi.

Zhrnutie pre rozhodnutie: **iba `arb_history.py` z týchto 22 je produkčne zhodný**; zvyšok
je buď cf8a-starý (produkcia beží na bd2d/97023/cf8a-patchi) alebo lokálne unikátny nenasa‑
dený. Žiaden z 22 nebol touto úlohou kopírovaný do sync-vetvy — sync-vetva berie serverové bajty.

`modified_ne_recon: ['AGENTS.md']` — tiež nedotknuté (Markdown pravidlo).
