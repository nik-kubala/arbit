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
| Cgroup slice | `surebet-server*` (`CPUWeight=20`) | `surebet-phase-b.slice` (`MemoryHigh=2560M`, `MemoryMax=3G`, `MemorySwapMax=0`, `CPUQuota=100%`, `CPUWeight=10`, `IOWeight=10`, `TasksMax=512`) |
| Xvfb display | `:91`, `:92`, `:93` | `:99` (`StopWhenUnneeded=yes`, `MemoryMax=512M`, 0 RAM when idle) |
| VNC port & bind | `5901`–`5903` | `127.0.0.1:5999` ONLY (`-localhost -listen 127.0.0.1 -rfbauth`, `IPAddressDeny=any`, `IPAddressAllow=localhost`, `RuntimeMaxSec=1800`) |
| Chromium CDP port | `9223` | `127.0.0.1:9299` (forbids `9222`/`9223`) |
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
| `systemd/surebet-phase-b.slice` | Shared isolated cgroup ceiling (`MemoryHigh=2560M`, `MemoryMax=3G`, `MemorySwapMax=0`, `CPUQuota=100%`, `CPUWeight=10`, `IOWeight=10`, `TasksMax=512`). |
| `systemd/surebet-phase-b-ro-xvfb.service` | On-demand `Xvfb :99` bound to `surebet-server-collection-guard.service` with `StopWhenUnneeded=yes` (`MemoryMax=512M`, `MemorySwapMax=0`, `Restart=no`, no `[Install]`). |
| `systemd/surebet-phase-b-ro-vnc.service` | On-demand password-protected `/usr/bin/x11vnc` bound strictly to `127.0.0.1:5999` (`-localhost -listen 127.0.0.1 -rfbauth`), `IPAddressDeny=any` + `IPAddressAllow=localhost`, `RuntimeMaxSec=1800`, no `[Install]`. |
| `systemd/surebet-phase-b-ro-probe@.service` | Templated oneshot read-only probe per bookmaker (`%i`), `MemoryMax=2G`, `MemorySwapMax=0`, `CPUQuota=100%`, immutable `PHASE_B_LIVE_EXECUTION=0`, `PHASE_B_READONLY_ONLY=1`, `SUREBET_PHASE_B_ALLOW_DIRECT=0`, `PREFILL_PROXY_FAIL_CLOSED=1` placed **after** `EnvironmentFile=`. |
| `env/readonly-pilot.env.example` | Host configuration template for `/etc/surebet-phase-b/readonly-pilot.env` (zero secrets). |
| `env/proxy-7bookmakers.json.example` | All-7 bookmaker proxy template (`FortunaSK`, `NikeSK`, `Tipos`, `Synottip`, `TipsportSK`, `Stake`, `MonacoBetSK`), `"mode": "proxy"` only, `<redacted_*>` placeholders. |
| `bin/setup-readonly-pilot.sh` | Idempotent root provisioning & preflight script (`--dry-run`, `--check-only`, `--apply`). Never enables or starts units. |
| `bin/phaseb-ro-probe` | One-command pure-stdlib Python read-only smoke probe CLI (locks + `MemAvailable >= 11 GiB` + strict `0600` proxy JSON + upstream TCP preflight + delegates to `python3 -m surebet.execution.readers.cli`). |
| `bin/xvfb-ro-run.sh` | Atomic `MIT-MAGIC-COOKIE-1` `Xvfb :99` launcher (`-nolisten tcp`) + `--wait-ready` startup-race guard. |
| `bin/vnc-tunnel-helper.sh` | Prints owner SSH tunnel command, validates `0600` password file, initializes hashed VNC password via `x11vnc -storepasswd` without printing it, and checks `ss`/`netstat` for `127.0.0.1`-only binding. |
| `verify-readonly-pilot.sh` & `test_readonly_pilot.py` | Full offline lint (`bash -n`, `py_compile`, optional `shellcheck`), static systemd/AST audit, and behavioral subprocess test suite. |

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

### Step 4 — On-Demand `127.0.0.1`-Only Password-Protected VNC (Optional Visual / Manual Login)

No `websockify`, `noVNC`, or `tigervnc` is used. Access is strictly owner-only over an SSH local port-forward.

1. **Initialize `0600` hashed VNC password (from stdin; never passed on CLI argv, never printed):**
   ```bash
   # Prompts silently or reads one line from stdin -> x11vnc -storepasswd -> 0600 surebet-exec:surebet-exec
   read -r -s -p "VNC password (classic RFB DES uses first 8 chars): " VNC_PW; echo
   printf '%s\n' "$VNC_PW" | sudo /opt/surebet-phase-b/readonly-pilot/bin/vnc-tunnel-helper.sh init-passwd --from-stdin
   unset VNC_PW
   ```
2. **Start on-demand VNC (automatically starts Xvfb `:99` and verifies `127.0.0.1`-only binding):**
   ```bash
   sudo /opt/surebet-phase-b/readonly-pilot/bin/vnc-tunnel-helper.sh start
   sudo /opt/surebet-phase-b/readonly-pilot/bin/vnc-tunnel-helper.sh check-bind
   ```
3. **Open SSH tunnel from owner's workstation (MacBook):**
   ```bash
   ssh -N -L 5999:127.0.0.1:5999 proxmox2
   ```
   (Loopback-locked equivalent if local `GatewayPorts` is enabled: `ssh -N -L 127.0.0.1:5999:127.0.0.1:5999 proxmox2`.)
4. **Connect local VNC client to `vnc://127.0.0.1:5999`.**
5. **Stop VNC + Xvfb immediately after inspection (returns to 0 RAM):**
   ```bash
   sudo /opt/surebet-phase-b/readonly-pilot/bin/vnc-tunnel-helper.sh stop
   ```

### Step 5 — One-Command Read-Only Smoke Probe Across All 7 Bookmakers

Run **strictly 1 bookmaker / 1 tab oneshot at a time** (NEVER concurrent probes on the 6C/6T i5-8500 host; ideally sequenced after `AG-TURBO` CPU relief). Before each bookmaker, check `/proc/pressure/cpu` (`some avg10 < 25.0`, also enforced automatically fail-closed by `phaseb-ro-probe`), and have `AG-OPS` capture before/after zero-impact telemetry:

```bash
for bk in FortunaSK NikeSK Tipos Synottip TipsportSK Stake MonacoBetSK; do
  echo "=== Read-only smoke probe: ${bk} ==="
  cat /proc/pressure/cpu
  sudo systemctl start "surebet-phase-b-ro-probe@${bk}.service"
  sudo systemctl status --no-pager "surebet-phase-b-ro-probe@${bk}.service" || true
done
```

Sanitized `0600` JSON reports and PNG screenshots are written to `/var/lib/surebet-phase-b/reports/ro-probe-<Bookmaker>-<UTC>.{json,png}`.

Direct one-command CLI invocation (runs inside the same `surebet-exec` user, e.g. with `--headed` while watching over SSH-tunneled VNC):

```bash
sudo -u surebet-exec env \
  PHASE_B_LIVE_EXECUTION=0 \
  PHASE_B_READONLY_ONLY=1 \
  SUREBET_PHASE_B_ALLOW_DIRECT=0 \
  PREFILL_PROXY_FAIL_CLOSED=1 \
  DISPLAY=:99 \
  XAUTHORITY=/var/lib/surebet-phase-b/x11/phase-b-ro.xauth \
  PYTHONPATH=/opt/surebet-phase-b/current \
  /usr/bin/python3 /opt/surebet-phase-b/readonly-pilot/bin/phaseb-ro-probe \
    --bookmaker MonacoBetSK \
    --proxy-config /etc/surebet-phase-b/proxy.json \
    --output-dir /var/lib/surebet-phase-b/reports \
    --chrome-bin /usr/bin/chromium \
    --cdp-port 9299 \
    --user-data-dir /var/lib/surebet-phase-b/profiles/ro-MonacoBetSK \
    --headed
```

> **Access Gate / WAF / CAPTCHA / Login STOP:** If any bookmaker returns Cloudflare WAF, CAPTCHA, HTTP 403/401/407/429, login redirect, or MonacoBet cross-origin iframe mismatch (`FRAME_MISSING`/`FRAME_AMBIGUOUS`), the probe stops fail-closed, records sanitized diagnostics in the JSON report, and NEVER attempts to bypass or click through.

### Step 6 — RAM / PSI / Guard STOP Monitoring (`AG-OPS`)

Monitor during and immediately after each probe:

```bash
# Cgroup memory & CPU usage of the pilot slice (must stay <= 3G RAM, 0 swap):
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
  surebet-phase-b-ro-vnc.service \
  surebet-phase-b-ro-xvfb.service
sudo systemctl kill --signal=SIGKILL surebet-phase-b.slice 2>/dev/null || true
```

### Complete Removal of Read-Only Pilot Units & Files

```bash
# 1. Stop all read-only pilot units
sudo systemctl stop \
  'surebet-phase-b-ro-probe@*.service' \
  surebet-phase-b-ro-vnc.service \
  surebet-phase-b-ro-xvfb.service 2>/dev/null || true

# 2. Remove read-only pilot systemd units (keep surebet-phase-b.slice if baseline Phase B uses it, or remove too)
sudo rm -f \
  /etc/systemd/system/surebet-phase-b-ro-probe@.service \
  /etc/systemd/system/surebet-phase-b-ro-vnc.service \
  /etc/systemd/system/surebet-phase-b-ro-xvfb.service
sudo systemctl daemon-reload

# 3. Remove read-only pilot scripts, env, VNC password, and sanitized reports (never touches surebet-server)
sudo rm -rf /opt/surebet-phase-b/readonly-pilot
sudo rm -f /etc/surebet-phase-b/readonly-pilot.env \
           /var/lib/surebet-phase-b/vnc/phase-b-ro.passwd \
           /var/lib/surebet-phase-b/x11/phase-b-ro.xauth
sudo rm -rf /var/lib/surebet-phase-b/reports /var/lib/surebet-phase-b/profiles/ro-*
```

---

## 5. Offline Verification (No Root, No SSH, No Network)

```bash
# Standalone Read-Only Pilot verifier:
bash deploy/phase-b/readonly-pilot/verify-readonly-pilot.sh

# Full Phase B baseline verifier (keeps all 31 baseline assertions green):
bash deploy/phase-b/verify-offline.sh
```
