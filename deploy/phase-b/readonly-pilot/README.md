# Surebet Phase B — Strictly Read-Only Pilot Runbook (`proxmox2`)

> **STATUS: STRICTLY READ-ONLY PILOT (`PHASE_B_LIVE_EXECUTION=0`, `PHASE_B_READONLY_ONLY=1`).**
> - **ZERO automated bet placement, ZERO clicks, ZERO form submission, ZERO storno clicks.**
> - **ZERO `pip` or `apt` installations on `proxmox2`** — runs 100% on system `/usr/bin/python3` (3.13.5), `/usr/bin/chromium`, `/usr/bin/Xvfb`, and `/usr/bin/x11vnc` using pure-stdlib read-only CDP (`surebet/execution/readers/cdp.py`).
> - **Sole deployer:** only `AG-MAIN` provisions or executes commands on `proxmox2`, and ONLY after `AG-REVIEW GO` + `AG-OPS` confirms R19 core is `7/7 HEALTHY`.
> - **All systemd units are DISABLED/STATIC (no `[Install]`, `Restart=no`)** and hard-bound to `surebet-server-collection-guard.service`.

---

## 1. Architecture, Isolation & Collision-Free Ports

| Boundary | Production `surebet-server` | Phase B Read-Only Pilot |
|---|---|---|
| System user / group | `surebet-server:surebet-server` | `surebet-exec:surebet-exec` (`nologin`, zero supplementary groups) |
| Cgroup slice | `surebet-server*` (`CPUWeight=20`) | `surebet-phase-b.slice` (`MemoryHigh=3584M`, `MemoryMax=4G`, `MemorySwapMax=0`, `CPUWeight=10`, `IOWeight=10`, `TasksMax=1024`; **NO `CPUQuota=`**, services use `Nice=10`) |
| Xvfb display | `:91`, `:92`, `:93` | `:99` (`StopWhenUnneeded=yes`, `MemoryMax=512M`, `Nice=10`, 0 RAM when idle) |
| VNC port & bind | `5901`–`5903` | `127.0.0.1:5999` ONLY (`-localhost -listen 127.0.0.1 -rfbauth ... -forever -shared -timeout 300`, `IPAddressDeny=any`, `IPAddressAllow=localhost`, `RuntimeMaxSec=1800`, `Nice=10`) |
| Chromium CDP port | `9223` | `127.0.0.1:9299` (forbids `9222`/`9223`; closed during manual VNC login) |
| Persistent profiles | `/var/lib/surebet-server/profiles/...` (**UNTOUCHED**) | `/var/lib/surebet-phase-b/profiles/<CanonicalBookmaker>` (`0700 surebet-exec:surebet-exec`, strictly isolated) |
| Proxy config | `/var/lib/surebet-server/inspector/history/proxies.json` (**UNTOUCHED**) | `/etc/surebet-phase-b/proxy.json` (`0600 surebet-exec:surebet-exec`, `"mode": "proxy"` only) |
| Scraper filesystem access | Owned by `surebet-server` | Blocked by `InaccessiblePaths=/var/lib/surebet-server /etc/surebet-server /run/surebet-server /opt/surebet-server` |

### Live `proxmox2` Baseline & Lean-CPU Operating Envelope (`AG-OPS`)

Recorded live host baseline before pilot rollout:
- **RAM:** `MemAvailable=15.56 / 31.15 GiB`, `Swap=0`, `Mem PSI=0.00`, `surebet-server-collection-guard.service` PID alive (existing `xvfb@prematch=49.5 MiB`, `browser@prematch=891.5 MB`, peak `2,015.5 MB`).
- **CPU headroom caution:** `proxmox2` runs a **6C/6T Intel i5-8500** currently operating around **load `5.24–5.75`** and **`cpu some PSI 8.13–13.71`** (Guard STOP triggers at `cpu some avg10 >= 30%` sustained / `40%` immediate).

**Mandatory Lean-CPU Operational Rules:**
1. **Strictly 1 bookmaker / 1 tab oneshot at a time** — NEVER launch concurrent `surebet-phase-b-ro-probe@*.service` runs. `phaseb-ro-probe` also enforces a non-blocking single-flight `fcntl.flock` mutex (`/var/lib/surebet-phase-b/locks/phaseb-ro-probe.lock`, overridable via `PHASE_B_RO_LOCK_FILE` / `--lock-file` in offline tests) so any overlapping `@%i` invocation fails closed cleanly instead of racing on CDP port `9299` or doubling CPU usage.
2. **Sequence pilot smoke runs after `AG-TURBO` CPU relief** whenever possible so the 6C/6T host has comfortable scheduling margin.
3. **Fail-closed CPU PSI gate (`< 25.0`):** `phaseb-ro-probe` and `setup-readonly-pilot.sh --check-only` read `/proc/pressure/cpu` and **refuse to launch if `cpu some avg10 >= 25.0`** (configurable via `PHASE_B_RO_CPU_PSI_MAX_AVG10`, hard-capped at `25.0` — safely below the `30%` Guard STOP threshold).
4. **Lean Chromium flags:** `surebet/execution/readers/cdp.py` launches `/usr/bin/chromium` single-tab with lean CPU flags (`--disable-gpu`, `--disable-extensions`, `--disable-background-networking`, `--disable-sync`, `--metrics-recording-only`, `--no-first-run`, `--renderer-process-limit=1`) while keeping Chromium's native sandbox intact.
5. **Engage `AG-OPS` for before/after zero-impact checks** on every pilot wave (RAM, Swap, CPU/Mem PSI, Guard PID, and 7/7 collector health).

---

## 2. Files in `deploy/phase-b/readonly-pilot/`

| File | Purpose |
|---|---|
| `systemd/surebet-phase-b.slice` | Shared isolated cgroup ceiling (`MemoryHigh=3584M`, `MemoryMax=4G`, `MemorySwapMax=0`, `CPUWeight=10`, `IOWeight=10`, `TasksMax=1024`; **NO `CPUQuota=`** — cgroup v2 CFS throttling inflated CPU PSI to 40.06% and triggered Guard STOP). |
| `systemd/surebet-phase-b-ro-xvfb.service` | On-demand `Xvfb :99` bound to `surebet-server-collection-guard.service` with `StopWhenUnneeded=yes`, `Nice=10` (`MemoryMax=512M`, `MemorySwapMax=0`, `Restart=no`, no `[Install]`, no `CPUQuota=`). |
| `systemd/surebet-phase-b-ro-vnc.service` | On-demand password-protected `/usr/bin/x11vnc` bound strictly to `127.0.0.1:5999` (`-localhost -listen 127.0.0.1 -rfbauth ... -forever -shared -timeout 300`, fixes macOS Screen Sharing disconnect bug), `IPAddressDeny=any` + `IPAddressAllow=localhost`, `RuntimeMaxSec=1800`, `Nice=10`, no `[Install]`, no `CPUQuota=`. |
| `systemd/surebet-phase-b-ro-probe@.service` | Templated oneshot read-only probe per bookmaker (`%i`), runs `--headed` on Xvfb `:99` against canonical `/var/lib/surebet-phase-b/profiles/<CanonicalBookmaker>`, `MemoryMax=2G`, `MemorySwapMax=0`, `CPUWeight=10`, `IOWeight=10`, `Nice=10` (no `CPUQuota=`), `KillSignal=SIGTERM`, immutable `PHASE_B_LIVE_EXECUTION=0`, `PHASE_B_READONLY_ONLY=1`, `SUREBET_PHASE_B_ALLOW_DIRECT=0`, `PREFILL_PROXY_FAIL_CLOSED=1` placed **after** `EnvironmentFile=`. |
| `systemd/surebet-phase-b-ro-login@.service` | Templated manual owner VNC login session per bookmaker (`%i`), `Slice=surebet-phase-b.slice`, `User=surebet-exec`, `JoinsNamespaceOf=surebet-phase-b-ro-xvfb.service`, `BindsTo=ro-vnc + ro-xvfb + collection-guard`, `MemoryMax=2G`, `MemorySwapMax=0`, `CPUWeight=10`, `IOWeight=10`, `Nice=10` (no `CPUQuota=`), `RuntimeMaxSec=1800`, `KillSignal=SIGTERM`, NO `[Install]`, NO `--remote-debugging-port`. |
| `env/readonly-pilot.env.example` | Host configuration template for `/etc/surebet-phase-b/readonly-pilot.env` (zero secrets; includes `PHASE_B_RO_PROFILES_DIR=/var/lib/surebet-phase-b/profiles`). |
| `env/proxy-7bookmakers.json.example` | All-7 bookmaker proxy template (`FortunaSK`, `NikeSK`, `Tipos`, `Synottip`, `TipsportSK`, `Stake`, `MonacoBetSK`), `"mode": "proxy"` only, `<redacted_*>` placeholders. |
| `bin/setup-readonly-pilot.sh` | Idempotent root provisioning & preflight script (`--dry-run`, `--check-only`, `--apply`). Pre-creates `0700 surebet-exec:surebet-exec` profile dirs for all 7 bookmakers and links `/usr/local/bin/{vnc-login-profile,logout-profile,check-session}`. Never enables or starts units. |
| `bin/phaseb-ro-probe` | One-command pure-stdlib Python read-only smoke probe CLI (locks + `MemAvailable >= 11 GiB` + `CPU PSI < 25.0` + strict `0600` proxy JSON + upstream TCP preflight + canonical persistent profile resolution + verified-stale `Singleton*` cleanup + delegates to `python3 -m surebet.execution.readers.cli`). |
| `bin/phaseb-session-probe` | Strictly read-only, zero-click live-DOM session probe CLI (pure stdlib + frozen `surebet.execution.readers.cdp` + `tools.prefill_proxy.relay`) used by `check-session --mode probe`. Bound to verified live FortunaSK & NikeSK DOM markers (safely ignores FortunaSK dormant hidden password modal while failing closed on visible login modals and guest/expired markers; extracts display-only EUR balance only when authenticated). |
| `bin/vnc-login-profile` | 1-command owner VNC login & session management CLI (`start`/`stop`/`status`/`init-passwd`/`logout-profile`/`check-session`, `--json` support across `start`/`stop`/`status`/`logout-profile`/`check-session`). Starts isolated `surebet-phase-b-ro-login@<bookmaker>.service` (`127.0.0.1:5999` only, fail-closed `tools.prefill_proxy.relay`, persistent `0700` profile anchored via `O_NOFOLLOW`/`dir_fd`, shared single-flight `flock`, verified-stale `Singleton*` cleanup, graceful `SIGTERM` cookie flush -> 0 RAM on stop). |
| `bin/logout-profile` | Dedicated per-bookmaker logout wrapper (`logout-profile <Bookmaker>`) delegating to `vnc-login-profile logout-profile`. Safely wipes only allowlisted Chromium cookie/session storage targets (incl. `Cookies-wal`/`Cookies-shm`) via `dir_fd` (`O_DIRECTORY\|O_NOFOLLOW`), refuses active locks/units/symlinks (`exit_code=14/15`, `error="profile_locked"`), preserves `0700` dir via `fchmod`/`fchown` & sibling profiles, and emits structured JSON. |
| `bin/check-session` | `check-session <Bookmaker>` volá `vnc-login-profile check-session`. Podporuje `--mode offline` (predvolené, bez siete), `--probe-report PATH` a `--mode probe` (cez `phaseb-session-probe` s izolovaným dočasným reportom). Vracia stav relácie a voliteľný zostatok podľa pravidiel ručnej synchronizácie. |
| `bin/xvfb-ro-run.sh` | Atomic `MIT-MAGIC-COOKIE-1` `Xvfb :99` launcher (`-nolisten tcp`) + `--wait-ready` startup-race guard. |
| `bin/vnc-tunnel-helper.sh` | Prints owner SSH tunnel command, validates `0600` password file, initializes hashed VNC password via `x11vnc -storepasswd` without printing it, and checks `ss`/`netstat` for `127.0.0.1`-only binding. |
| `verify-readonly-pilot.sh` & `test_readonly_pilot.py` | Full offline lint (`bash -n`, optional `shellcheck`, Python AST check, systemd structural lint), static safety audit, and behavioral subprocess test suite. |

---

## 3. Step-by-Step `proxmox2` Runbook (`AG-MAIN` + `AG-OPS`)

### Step 1 — Preflight Check (`AG-MAIN`, read-only)

Verify host RAM headroom (`MemAvailable >= 11 GiB` = `8 GiB` Guard STOP + `3 GiB` slice), active `surebet-server-collection-guard.service`, and system binaries (`/usr/bin/python3`, `/usr/bin/chromium`, `/usr/bin/Xvfb`, `/usr/bin/x11vnc`):

```bash
# Dry-run plan (zero host mutations):
bash deploy/phase-b/readonly-pilot/bin/setup-readonly-pilot.sh --dry-run

# Live host preflight check (read-only):
bash deploy/phase-b/readonly-pilot/bin/setup-readonly-pilot.sh --check-only
```

Before running any pilot probe, `AG-OPS` captures the baseline snapshot:

```bash
free -h
awk '/^MemAvailable:/ {printf "MemAvailable: %.2f GiB\n", $2/1024/1024}' /proc/meminfo
grep -E '^(pswpin|pswpout) ' /proc/vmstat
cat /proc/pressure/cpu /proc/pressure/memory
systemctl is-active surebet-server-collection-guard.service
```

### Step 2 — Idempotent Root Provisioning (`AG-MAIN`, as `root`)

```bash
# Deploy code tree to /opt/surebet-phase-b/current (read-only root:root 0755)
# Then run idempotent setup (installs dirs, helpers, templates, units; NEVER enables auto-start):
sudo bash /opt/surebet-phase-b/current/deploy/phase-b/readonly-pilot/bin/setup-readonly-pilot.sh --apply
```

Verify that zero pilot units are enabled or active after setup:

```bash
systemctl is-enabled surebet-phase-b-ro-xvfb.service surebet-phase-b-ro-vnc.service 2>&1 || true
systemctl is-active surebet-phase-b-ro-xvfb.service surebet-phase-b-ro-vnc.service 2>&1 || true
```

### Step 3 — Configure Isolated Proxy JSON (`AG-MAIN`, NEVER commit secrets)

Edit `/etc/surebet-phase-b/proxy.json` (`0600 surebet-exec:surebet-exec`) with real per-bookmaker proxy entries for all 7 bookmakers (`FortunaSK`, `NikeSK`, `Tipos`, `Synottip`, `TipsportSK`, `Stake`, `MonacoBetSK`).
- Every entry MUST have `"mode": "proxy"`, `"type": "http"` or `"https"`, non-empty `username` and `password`, and a public non-loopback / non-RFC1918 / non-link-local / non-unspecified upstream proxy host (NEVER `"direct"`, `null`, unauthenticated, wildcard `default`/`_default`, loopback, or private RFC1918 endpoints in production).
- NEVER read, symlink, or modify `/var/lib/surebet-server/inspector/history/proxies.json`.
- Enforce strict permissions before proceeding:

```bash
sudo chown surebet-exec:surebet-exec /etc/surebet-phase-b/proxy.json
sudo chmod 0600 /etc/surebet-phase-b/proxy.json
```

Run an offline/preflight validation (checks all locks, `MemAvailable >= 11 GiB`, `0600` perms, all 7 routes, and upstream proxy TCP reachability without launching Chromium or printing credentials):

```bash
sudo -u surebet-exec env \
  PHASE_B_LIVE_EXECUTION=0 \
  PHASE_B_READONLY_ONLY=1 \
  SUREBET_PHASE_B_ALLOW_DIRECT=0 \
  PREFILL_PROXY_FAIL_CLOSED=1 \
  /usr/bin/python3 /opt/surebet-phase-b/readonly-pilot/bin/phaseb-ro-probe \
    --bookmaker FortunaSK \
    --proxy-config /etc/surebet-phase-b/proxy.json \
    --require-all-bookmakers \
    --dry-run-preflight
```

### Step 4 — 1-Command Owner Manual VNC Login (`vnc-login-profile <bookmaker>`)

#### Bežné prihlásenie v BetTrackeri na Macu

Pred prvým použitím presuň [BetTracker-VNC.command](../../../tools/BetTracker-VNC.command) z overenej kópie projektu
do pravej časti Docku. Potrebuješ existujúci profil `ssh proxmox2` s overeným kľúčom servera, prístup bez
interaktívnej výzvy a bez ďalších presmerovaní v SSH konfigurácii. VNC musí používať predvolený port 5999.

1. V **BetTracker → Automat → Relácie** vyber účet a klikni na **Prihlásiť**. Počkaj na potvrdenie pripravenosti VNC.
2. Klikni na skratku v Docku. Po vytvorení lokálneho tunela sa otvorí Zdieľanie obrazovky.
3. Zadaj VNC heslo až v klientovi. Over stav účtu v otvorenom prehliadači a prihlás sa len v prípade potreby.
   Pri výzve na dodatočné overenie pokračuj iba podporovaným postupom poskytovateľa.
4. V BetTrackeri klikni na **Hotovo / Skontrolovať**. Server ukončí VNC a pri platnej rezervácii a povolenom prístupe
   overí reláciu. Rovnako postupuje pri zrušení VNC alebo po potvrdení neaktívnej služby. Zatvorenie okna na Macu nestačí.
   `login-stop` vracia stav VNC, `dry_run` a výsledok pre zvolený účet. `check_completed: false` znamená, že chýba nový
   verdikt. BetTracker obnoví stav cez autorizovaný `GET /api/pilot/status` bez ďalšej kontroly u poskytovateľa.
   Pri ACCESS-STOP môžeš ukončiť vlastné aktívne VNC; prístup k účtu zostáva zablokovaný.

Pri obsadenom porte alebo odmietnutí SSH skratka VNC neotvorí. Bez pripojeného klienta nový tunel skončí približne po 300 sekundách.
Pri inom porte použi **Ručné pripojenie cez SSH a VNC**. Odkaz otvor až po overení vlastného tunela.
Heslá ani cookies sa do príkazu nevkladajú.

#### Ako sa overuje prihlásenie

Každý účet má vlastný trvalý profil Chromium na serveri. Kontrola používa pripravený prehliadač alebo samostatné čítanie cez session broker.
Pri nastavených 20 minútach a platnosti overenia 15 minút je cieľový interval 10 minút (najviac dve tretiny platnosti).
Pravidelné kontroly sú postupné, štandardne s 25-sekundovým odstupom. Zaťaženie alebo aktívne VNC môžu kontrolu odložiť.

- **MonacoBetSK: ACCESS-STOP.** Zber PREMATCH ostáva oddelený. Zákaz v registri platí aj bez keepera,
  pri uloženom prihlásení a otvorenom slote. Blokuje kontrolu účtu, prihlásenie, WARM, prípravu DRY aj LIVE
  a uloženie či obnovenie trasy celej dotknutej skupiny. Stav, validácia trasy a ukončenie VNC či slotu
  zostávajú dostupné. Zákaz kontrolujú aj priame CLI pred otvorením profilu a navigáciou. Platí pre
  vlastníka profilu aj pre zadaný cieľ. ChanceSK zostáva vypnutý (`denied_403`).
- Ďalší zákaz účtu počas behu: existencia `/etc/surebet-account-stops/<kľúč z INFO.key>` na spoločnom
  hostiteľovi. Adresár je voliteľný; symbolický odkaz namiesto adresára alebo chyba prístupu blokuje akciu.
  Neprítomnosť markera neruší zákaz z registra. Prehliadač môže presmerovanie nasledovať automaticky,
  ešte pred doručením udalosti CDP. Čítacia sonda pri zistenom STOP nepokračuje v čítaní a WARM
  nepoužije stránku s nepovoleným cieľom alebo medzikrokom. Tieto kontroly už odoslanú požiadavku nezastavia.
- Stav **Neoverené** alebo **Vyžaduje kontrolu** znamená, že chýba jednoznačný dôkaz. Rozporné znaky hosťa a účtu,
  cudzia doména ani samotné presmerovanie neoprávňujú na prihlásenie.
- Ak dialóg oznámi vypršanie relácie bez potvrdenej HTTP odpovede, kontrola vráti `session_expiry_unconfirmed`.
  Keeper zruší stav prihlásenia, upozorní operátora a zablokuje automatické prihlásenie. Prednosť má dôkaz blokovania prístupu.
- `check-session --probe-report` vyžaduje zhodný čas `observed_at` alebo `checked_at` v sekundách od epochy.
  Potvrdenie účtu alebo hosťa platí najviac 15 minút. Rozporné údaje vrátane vnorených dôvodov alebo neplatný
  čas ukončia import s kódom 12. Čas smie chýbať iba pri priamom synchrónnom čítaní.
- Automatické prihlásenie zostáva vypnuté. Ak ho vlastník osobitne povolí, vyžaduje jednoznačne overeného hosťa bez prekážok.
  Platí jeden pokus na udalosť, odstup aspoň 20 minút a najviac 12 odoslaní za 24 hodín na účet. Stake vyžaduje ručné prihlásenie.
- Pri Cloudflare, CAPTCHA, 2FA, `logout-rg`, neznámom dôvode alebo ručnom odhlásení sa automatické prihlásenie trvalo pozastaví
  (`pilot_sessions.auto_login_hold`). Blokovanie prežije reštart. Zruší ho potvrdené prihlásenie. Pri odmietnutí prístupu
  ani po ručnom odhlásení neprebiehajú periodické kontroly. Ochranu stránky neobchádzaj.
- Po neistom pokuse, vyčerpaní limitu, chýbajúcom automatickom vyplnení alebo neoverenom VNC môže pri zapnutých
  kontrolách prebehnúť najviac raz za hodinu čítanie bez prihlásenia. Neúspešné doručenie upozornenia cez Telegram
  sa zopakuje najskôr po minúte a potom po ďalších piatich minútach, aj po reštarte. Neznámy dôvod sa pri uložení
  aj opakovanom odoslaní nahradí kódom `session_unconfirmed`. Potvrdené prihlásenie alebo odhlásenie sériu ukončí.

#### Zostatok pri ručnej synchronizácii účtov v BetTrackeri

Prihlásenie a zostatok sa overujú samostatne. `currency: "EUR"` označuje jednotku rozhrania.
Na synchronizáciu treba aj čerstvý `balance_minor` s výslovným EUR alebo € pri peňažnej sume.
Ak si viditeľné údaje odporujú, čítanie zlyhá alebo ide o bonus či nejasnú sumu, zostatok
zostane neznámy. Pri nezávislom dôkaze prihlásenia relácia zostáva prihlásená.

V hlavičke Tiposu a v účtovom menu MonacoBetu samotný selektor nerozlíši meno od názvu
akcie. Za menom preto musí nasledovať oddeľovač `·` a výslovný popis zostatku. Samostatne
označené body sa nezapočítajú. Neoverené popisy môžu znížiť pokrytie; živý DOM sa pri
offline overení nekontroluje. Pred synchronizáciou po aktualizácii znovu overte reláciu:
staré pozorovania ani už zapísané účty sa spätne nemenia.

#### Prerušená ručná akcia

Aktivuj **STOP**, skontroluj vypnutie LIVE aj DRY-RUN a over zánik pôvodného procesu aj jeho pomocného procesu.
Nesmie bežať pokus ani VNC. V **Reláciách** zvoľ **Uvoľniť po prerušení**, skontroluj čas a potvrď iba pôvodnú akciu.
Autorizovaný `POST /api/pilot/sessions/recover-action` vyžaduje presný `expected_started_at` zo stavu
a `operator_confirmed: true`. Pri zmene akcie alebo držanom zámku sa obnova odmietne. Zámok ani databázu nemaž.
Úspešná obnova vráti iba `{"ok":true}`. STOP zostane zapnutý. Pred ďalšou prácou over stav účtu.

#### Manuálne spustenie cez CLI pre správcu

Each of the 7 bookmakers has a dedicated, persistent, isolated Chromium profile at:
`/var/lib/surebet-phase-b/profiles/<CanonicalBookmaker>` (`0700 surebet-exec:surebet-exec`, strictly isolated from production `/var/lib/surebet-server` profiles; aliases like `tipsport` or `synottip` normalize automatically to `TipsportSK` / `Synottip`).

No `websockify`, `noVNC`, or `tigervnc` is used. Access is strictly owner-only over an SSH local port-forward (`127.0.0.1:5999` ONLY, password-protected `-rfbauth`, fail-closed proxy via `/etc/surebet-phase-b/proxy.json`, CDP port `9299` closed during login).

1. **One-time: initialize `0600` hashed VNC password (read silently from stdin; never passed on argv, never printed/logged):**
   ```bash
   read -r -s -p "VNC password (classic RFB DES uses first 8 chars): " VNC_PW; echo
   printf '%s\n' "$VNC_PW" | sudo vnc-login-profile init-passwd --from-stdin
   unset VNC_PW
   ```
2. **1-command start on `proxmox2` (launches Xvfb `:99` + `127.0.0.1:5999` VNC + proxied Chromium against `/var/lib/surebet-phase-b/profiles/<Bookmaker>` inside `surebet-phase-b.slice`):**
   ```bash
   sudo vnc-login-profile TipsportSK
   ```
   *(Works for any of the 7 bookmakers: `FortunaSK`, `NikeSK`, `Tipos`, `Synottip`, `TipsportSK`, `Stake`, `MonacoBetSK`, or aliases like `tipsport`, `fortuna`, `synottip`. Add `--wait` to auto-stop on `Ctrl+C`.)*
3. **Trvalý tunel v samostatnom termináli na Macu** (ak nepoužívaš skratku)
   ```bash
   ssh -N -L 127.0.0.1:5999:127.0.0.1:5999 proxmox2
   ```
4. V druhom termináli spusti `open vnc://127.0.0.1:5999`. Po kontrole účtu zatvor klienta a tunel ukonči cez Ctrl+C.
5. **1-command clean teardown (graceful `SIGTERM` flushes cookies/SQLite cleanly -> 0 RAM / 0 processes / port 5999 closed):**
   ```bash
   sudo vnc-login-profile stop
   ```
   *(Run `sudo vnc-login-profile stop` when finished to immediately return to 0 RAM; `-forever -shared` keeps macOS Screen Sharing connected across auth reconnects while `-timeout 300` and `RuntimeMaxSec=1800` cap idle/total lifetime.)*

### Step 4b — Per-Bookmaker Session Check & Clean Logout CLIs (`check-session`, `logout-profile`)

Installed at `/opt/surebet-phase-b/readonly-pilot/bin/{check-session,logout-profile}` (symlinked into `/usr/local/bin/` and also available as `vnc-login-profile check-session|logout-profile <Bookmaker>`):

```bash
# Offline profile/session inspection (ZERO network calls, emits structured JSON):
check-session FortunaSK
check-session NikeSK --probe-report /var/lib/surebet-phase-b/reports/ro-probe-NikeSK-<UTC>.json

# Probe-backed live read-only DOM check (enforces immutable read-only locks + fail-closed proxy):
sudo -u surebet-exec check-session FortunaSK --mode probe

# Safe per-bookmaker cookie/storage wipe (refuses running Chromium/systemd session; preserves 0700 dir & sibling profiles):
sudo logout-profile FortunaSK --dry-run
sudo logout-profile FortunaSK

# Structured JSON VNC login control (used by Pilot API / UI):
sudo vnc-login-profile start FortunaSK --json
vnc-login-profile status FortunaSK --json
sudo vnc-login-profile stop FortunaSK --json
```

Pri `check-session --probe-report` skontroluj návratový kód, `ok` aj `status`. Chybný import (napríklad duplicitné
polia, neznámy typ prekážky alebo HTTP kód mimo 100–599) skončí s kódom 12. Platné hlásenie o zablokovaní prístupu
môže mať `ok: true` a `status: needs_attention`; prihlásenie tým nie je potvrdené.

**JSON contracts (`ZERO` cookies/tokens/passwords ever read or emitted):**
- `check-session` (`schema: "surebet.phase_b.check_session.v1"`): `ok`, `bookmaker`, `profile_exists`, `perms_ok`, `permissions_ok`, `status` (`"logged_in" | "logged_out" | "needs_attention" | "login_in_progress"`), `logged_in` (strict `bool`), `guest_detected` (`bool`), `needs_attention` (`bool`), `attention_reason`, `balance_minor` (eurocenty; `null` bez prihlásenia alebo jednoznačného dôkazu o zostatku), `balance_eur`, `balance_display`, `currency: "EUR"`, `observed_at` / `checked_at` (epoch float), `last_checked_at` (UTC ISO-8601), `detail`.
- `logout-profile` (`schema: "surebet.phase_b.logout_profile.v1"`): `ok`, `bookmaker`, `cookies_wiped`, `already_clean`, `status` (`"logged_out"` or `"dry_run_ok"`), `logged_in: false`, `checked_at`, `last_checked_at`, `removed_targets`, `removed_count`, `profile_mode`, `perms_ok`, `detail` (on active lock exit `14`/`15`: `ok: false`, `exit_code`, `error_code`, `error: "profile_locked"`, sanitized `detail`).
- `vnc-login-profile start|stop|status --json`: `ok`, `bookmaker`, `active`, `bind: "127.0.0.1:5999"`, `port: 5999`, `vnc_url: "vnc://127.0.0.1:5999"`, `ssh_tunnel_cmd: "ssh -N -L 127.0.0.1:5999:127.0.0.1:5999 proxmox2"`, `started_at`, `idle_timeout_sec: 300`.

*(Lower-level VNC-only inspection without launching a browser remains available via `sudo /opt/surebet-phase-b/readonly-pilot/bin/vnc-tunnel-helper.sh start|check-bind|stop`.)*

### Step 5 — Exact `AG-MAIN` Live Read-Only Test Runbook (7/7 Readiness: `Synottip`, `FortunaSK`, `TipsportSK`)

Run **strictly 1 bookmaker / 1 tab oneshot at a time** (NEVER concurrent probes on the 6C/6T i5-8500 host; ideally sequenced after `AG-TURBO` CPU relief). Before each bookmaker, check `/proc/pressure/cpu` (`some avg10 < 25.0`, also enforced fail-closed by `phaseb-ro-probe` — R19 saw 4× safe exit-11 pre-launch pauses whenever host `avg10 >= 25.0`). Both `phaseb-ro-probe` and `vnc-login-profile` share the non-blocking single-flight `flock` (`/var/lib/surebet-phase-b/locks/phaseb-ro-probe.lock`) and clean only verified-stale `Singleton*` locks without clobbering active sessions.

#### Targeted R20 Verification Wave (`Synottip` -> `FortunaSK` -> `TipsportSK`)

```bash
# Wait until CPU PSI some avg10 < 25.0 before each probe, and confirm no VNC login session is active:
sudo vnc-login-profile stop
cat /proc/pressure/cpu

# 1. SYNOTtip (disaggregated gate detection: header input[type="password"] -> has_login_input=true, gate.blocked=false; real walls/CAPTCHAs still fail closed):
sudo systemctl start surebet-phase-b-ro-probe@Synottip.service
sudo systemctl status --no-pager surebet-phase-b-ro-probe@Synottip.service || true

# 2. FortunaSK (main-document-scoped Network.loadingFailed fixes child-iframe ERR_BLOCKED_BY_RESPONSE false positive; probes https://www.ifortuna.sk/stavkovanie):
cat /proc/pressure/cpu
sudo systemctl start surebet-phase-b-ro-probe@FortunaSK.service
sudo systemctl status --no-pager surebet-phase-b-ro-probe@FortunaSK.service || true

# 3. TipsportSK (now runs --headed on Xvfb :99 with persistent profile /var/lib/surebet-phase-b/profiles/TipsportSK):
cat /proc/pressure/cpu
sudo systemctl start surebet-phase-b-ro-probe@TipsportSK.service
sudo systemctl status --no-pager surebet-phase-b-ro-probe@TipsportSK.service || true
```

**TipsportSK Escalation Path (Zero WAF Bypass, Fail-Closed Proxy Preserved):**
1. If `TipsportSK` passes on `--headed` + persistent profile (`gate.blocked=false`, `http_status=200`), 7/7 is GREEN!
2. If `TipsportSK` returns `HTTP 403` (`Tipsport.sk | Chyba`) on a fresh profile, perform the one-time owner manual VNC login (Step 4: `sudo vnc-login-profile TipsportSK` -> `ssh -L 5999:127.0.0.1:5999 proxmox2` -> log in -> `sudo vnc-login-profile stop`), then re-run `sudo systemctl start surebet-phase-b-ro-probe@TipsportSK.service`.
3. **Upstream Proxy IP Note (`AG-OPS` Forensic Finding):** If `TipsportSK` STILL returns `HTTP 403` (`Tipsport.sk | Chyba`) after `--headed` + manual VNC login over the current shared proxy endpoint (`EP-1`), the cause is upstream proxy IP rejection by TipsportSK (consistent with why prematch disabled `EP-1` for `tipsport`). **NEVER** enable direct fallback (`SUREBET_PHASE_B_ALLOW_DIRECT=0` stays immutable); instead update **ONLY** the `"TipsportSK"` entry in `/etc/surebet-phase-b/proxy.json` (`0600 surebet-exec:surebet-exec`) to an authorized non-blocked SK/CZ residential proxy endpoint, re-run `sudo vnc-login-profile TipsportSK` once, stop VNC, and re-run `surebet-phase-b-ro-probe@TipsportSK.service`.

#### Full 7/7 Sequential Smoke Sweep

```bash
for bk in FortunaSK NikeSK Tipos Synottip TipsportSK Stake MonacoBetSK; do
  echo "=== Read-only smoke probe: ${bk} ==="
  cat /proc/pressure/cpu
  sudo systemctl start "surebet-phase-b-ro-probe@${bk}.service"
  sudo systemctl status --no-pager "surebet-phase-b-ro-probe@${bk}.service" || true
done
```

Do `/var/lib/surebet-phase-b/reports/ro-probe-<Bookmaker>-<UTC>.json` sa ukladá sanitizovaný report (`0600`).
Pri bežnom čítaní `phaseb-ro-probe` neposiela čítačke cestu k PNG. Aj samotná čítačka ignoruje
`--screenshot-out` mimo režimu `--offline-fixture`.

`--offline-fixture` používaj iba s dôveryhodnou syntetickou stránkou a čistým dočasným profilom.
Kontrola vstupnej adresy overuje len loopback. Nepotvrdzuje pôvod ani bezpečnosť obsahu stránky.
Nikdy nepoužívaj skutočné používateľské údaje, relácie ani profily (vrátane `PHASE_B_RO_PROFILES_DIR`).
PNG sa nerediguje. V tomto režime ho wrapper vyžiada aj pri samotnom `--output-dir`, ak nezadáš
`--no-screenshot`. Čítačka snímku uloží len pri `blocked=false` a `kind=none`.

Direct one-command headless CLI invocation from the host shell (runs inside the same `surebet-exec` user with canonical persistent profile `/var/lib/surebet-phase-b/profiles/MonacoBetSK`):

> **PrivateTmp Note for `--headed` on `:99`:** `surebet-phase-b-ro-xvfb.service` runs with `PrivateTmp=yes`, so `/tmp/.X11-unix/X99` exists **only** inside Xvfb's private `/tmp` mount namespace shared via `JoinsNamespaceOf=surebet-phase-b-ro-xvfb.service`. Therefore, **headed** probes on `:99` MUST run via `sudo systemctl start surebet-phase-b-ro-probe@<Bookmaker>.service` (and manual VNC logins via `sudo vnc-login-profile <Bookmaker>`), while direct host-shell `phaseb-ro-probe` invocations run headless without `DISPLAY`/`--headed`:

```bash
sudo -u surebet-exec env \
  PHASE_B_LIVE_EXECUTION=0 \
  PHASE_B_READONLY_ONLY=1 \
  SUREBET_PHASE_B_ALLOW_DIRECT=0 \
  PREFILL_PROXY_FAIL_CLOSED=1 \
  PYTHONPATH=/opt/surebet-phase-b/current \
  /usr/bin/python3 /opt/surebet-phase-b/readonly-pilot/bin/phaseb-ro-probe \
    --bookmaker MonacoBetSK \
    --proxy-config /etc/surebet-phase-b/proxy.json \
    --output-dir /var/lib/surebet-phase-b/reports \
    --chrome-bin /usr/bin/chromium \
    --cdp-port 9299 \
    --profiles-root /var/lib/surebet-phase-b/profiles
```

> **Access Gate / WAF / CAPTCHA / Login STOP:** If any bookmaker returns Cloudflare WAF, CAPTCHA, HTTP 403/401/407/429, genuine blocking login wall / 302 login redirect, maintenance/geo-block, or MonacoBet cross-origin iframe mismatch (`FRAME_MISSING`/`FRAME_AMBIGUOUS`), the probe stops fail-closed, records sanitized diagnostics in the JSON report, and NEVER attempts to bypass or click through.

### Step 6 — RAM / PSI / Guard STOP Monitoring (`AG-OPS`)

Monitor during and immediately after each probe:

```bash
# Cgroup memory & CPU usage of the pilot slice (must stay <= 4G RAM, 0 swap):
systemctl show surebet-phase-b.slice -p MemoryCurrent -p MemoryPeak -p MemorySwapCurrent -p CPUUsageNSec

# proxmox2 Guard STOP thresholds (STOP triggers at MemAvailable < 8 GiB, pswpout > 0, CPU PSI >= 30%, Mem PSI >= 3%):
awk '/^MemAvailable:/ {printf "MemAvailable: %.2f GiB (floor=11 GiB, Guard STOP=8 GiB)\n", $2/1024/1024}' /proc/meminfo
grep -E '^(pswpin|pswpout) ' /proc/vmstat
cat /proc/pressure/cpu /proc/pressure/memory

# Confirm VNC is stopped or bound strictly to 127.0.0.1:
/opt/surebet-phase-b/readonly-pilot/bin/vnc-tunnel-helper.sh check-bind --allow-stopped
```

**Hard abort rule:** If `MemAvailable` approaches `11 GiB`, ANY swap-out (`pswpout`) increments, `/proc/pressure/cpu` `some avg10 >= 25.0`, or Memory PSI `some avg10 >= 2%`, immediately run the emergency kill procedure below and notify `AG-OPS`.

---

## 4. Emergency Kill & Complete Teardown / Rollback

### Immediate Emergency Kill (0 RAM in seconds; zero impact on `surebet-server*`)

```bash
sudo systemctl stop \
  'surebet-phase-b-ro-probe@*.service' \
  'surebet-phase-b-ro-login@*.service' \
  surebet-phase-b-ro-vnc.service \
  surebet-phase-b-ro-xvfb.service
sudo systemctl kill --signal=SIGKILL surebet-phase-b.slice 2>/dev/null || true
```

### Complete Removal of Read-Only Pilot Units & Files

```bash
# 1. Stop all read-only pilot units
sudo systemctl stop \
  'surebet-phase-b-ro-probe@*.service' \
  'surebet-phase-b-ro-login@*.service' \
  surebet-phase-b-ro-vnc.service \
  surebet-phase-b-ro-xvfb.service 2>/dev/null || true

# 2. Remove read-only pilot systemd units (keep surebet-phase-b.slice if baseline Phase B uses it, or remove too)
sudo rm -f \
  /etc/systemd/system/surebet-phase-b-ro-probe@.service \
  /etc/systemd/system/surebet-phase-b-ro-login@.service \
  /etc/systemd/system/surebet-phase-b-ro-vnc.service \
  /etc/systemd/system/surebet-phase-b-ro-xvfb.service \
  /usr/local/bin/vnc-login-profile \
  /usr/local/bin/logout-profile \
  /usr/local/bin/check-session
sudo systemctl daemon-reload

# 3. Remove read-only pilot scripts, env, VNC password, sanitized reports, and persistent profiles (never touches surebet-server)
sudo rm -rf /opt/surebet-phase-b/readonly-pilot
sudo rm -f /etc/surebet-phase-b/readonly-pilot.env \
           /var/lib/surebet-phase-b/vnc/phase-b-ro.passwd \
           /var/lib/surebet-phase-b/x11/phase-b-ro.xauth
sudo rm -rf /var/lib/surebet-phase-b/reports /var/lib/surebet-phase-b/profiles/*
```

---

## 5. Offline Verification (No Root, No SSH, No Network)

```bash
# Standalone Read-Only Pilot verifier:
bash deploy/phase-b/readonly-pilot/verify-readonly-pilot.sh

# Full Phase B baseline verifier (keeps all 36 baseline offline assertions + systemd/shell lint green):
bash deploy/phase-b/verify-offline.sh
```
