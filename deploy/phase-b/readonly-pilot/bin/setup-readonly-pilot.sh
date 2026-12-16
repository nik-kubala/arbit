#!/usr/bin/env bash
# Idempotent root provisioning script for Surebet Phase B Read-Only Pilot on proxmox2.
#
# SECURITY GUARANTEES:
# - Default mode is --dry-run (safe offline; mutates nothing; no root required).
# - Supports --check-only for preflight verification (MemAvailable >= 11 GiB, Guard service active, binaries).
# - --apply requires root on Linux (proxmox2); installs units WITHOUT enabling or starting auto-start.
# - Default isolated account: surebet-exec:surebet-exec (aligned with proxmox2 Phase B baseline).
# - Rejects root, surebet-server, nobody, daemon, www-data and privileged/scraper groups.
# - NEVER touches /var/lib/surebet-server, /etc/surebet-server, /run/surebet-server, /opt/surebet-server.
# - Zero pip/apt installations (uses system /usr/bin/python3, /usr/bin/chromium, /usr/bin/Xvfb, /usr/bin/x11vnc).
set -euo pipefail

BIN_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PILOT_DIR="$(cd "${BIN_DIR}/.." && pwd)"
PY="${PHASE_B_PYTHON:-python3}"

MODE="dry-run"
RO_USER="${PHASE_B_RO_USER:-surebet-exec}"
RO_GROUP="${PHASE_B_RO_GROUP:-surebet-exec}"
OPT_DIR="${PHASE_B_RO_OPT_DIR:-/opt/surebet-phase-b}"
RO_OPT_DIR="${OPT_DIR}/readonly-pilot"
STATE_DIR="${PHASE_B_RO_STATE_DIR:-/var/lib/surebet-phase-b}"
ETC_DIR="${PHASE_B_RO_ETC_DIR:-/etc/surebet-phase-b}"
SYSTEMD_DIR="/etc/systemd/system"
MEMINFO_PATH="${PHASE_B_RO_MEMINFO_PATH:-/proc/meminfo}"
MIN_MEM_GIB="${PHASE_B_RO_MEM_MIN_GIB:-11}"
CPU_PSI_PATH="${PHASE_B_RO_CPU_PSI_PATH:-/proc/pressure/cpu}"
MAX_CPU_PSI_AVG10="${PHASE_B_RO_CPU_PSI_MAX_AVG10:-35.0}"
SKIP_GUARD_CHECK=0
SKIP_BIN_CHECK=0
VNC_PASSWD_FROM_STDIN=0
VNC_PASSWD_FROM_FILE=""

FORBIDDEN_USERS=(root surebet-server nobody daemon www-data)
FORBIDDEN_GROUPS=(root surebet-server sudo wheel docker adm shadow disk kvm libvirt)
STATE_SUBDIRS=(profiles reports x11 vnc locks tmp)
CANONICAL_BOOKMAKERS=(FortunaSK NikeSK Tipos Synottip TipsportSK Stake MonacoBetSK)

usage() {
  cat >&2 <<'EOF'
Usage: setup-readonly-pilot.sh [--dry-run | --check-only | --apply] [options]
  --dry-run                    Default: validate templates/flags and print planned actions (no host changes).
  --check-only                 Run preflight checks (user/group policy, MemAvailable >= 11 GiB, Guard active on Linux).
  --apply                      Provision directories, scripts, templates, and systemd units on proxmox2 (requires root on Linux; never enables auto-start).
  --user NAME                  Isolated system user (default: surebet-exec; forbids root, surebet-server).
  --group NAME                 Isolated system group (default: surebet-exec; forbids root, surebet-server, sudo, docker).
  --meminfo PATH               Override /proc/meminfo path (for offline testing).
  --min-mem-gib N              Minimum MemAvailable in GiB (hard floor: 11 GiB = 8 GiB Guard STOP + 3 GiB slice).
  --cpu-psi PATH               Override /proc/pressure/cpu path (for offline testing).
  --max-cpu-psi-avg10 N        Maximum allowed CPU PSI some avg10 (hard ceiling: 35.0, below calibrated 42%x8 Guard STOP).
  --skip-guard-check           Skip systemctl is-active surebet-server-collection-guard.service (offline test only).
  --skip-bin-check             Skip proxmox2 binary presence check in --check-only (offline test only).
  --init-vnc-passwd-stdin      During --apply: initialize 0600 VNC password from stdin via x11vnc -storepasswd (never printed).
  --init-vnc-passwd-file PATH  During --apply: initialize 0600 VNC password from a 0600 file (never printed).
  -h, --help                   Show this help.
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --dry-run) MODE="dry-run"; shift ;;
    --check-only) MODE="check-only"; shift ;;
    --apply) MODE="apply"; shift ;;
    --user)
      [ "$#" -ge 2 ] || { echo "Missing value for --user." >&2; exit 2; }
      RO_USER="$2"; shift 2 ;;
    --user=*) RO_USER="${1#*=}"; shift ;;
    --group)
      [ "$#" -ge 2 ] || { echo "Missing value for --group." >&2; exit 2; }
      RO_GROUP="$2"; shift 2 ;;
    --group=*) RO_GROUP="${1#*=}"; shift ;;
    --meminfo)
      [ "$#" -ge 2 ] || { echo "Missing value for --meminfo." >&2; exit 2; }
      MEMINFO_PATH="$2"; shift 2 ;;
    --meminfo=*) MEMINFO_PATH="${1#*=}"; shift ;;
    --min-mem-gib)
      [ "$#" -ge 2 ] || { echo "Missing value for --min-mem-gib." >&2; exit 2; }
      MIN_MEM_GIB="$2"; shift 2 ;;
    --min-mem-gib=*) MIN_MEM_GIB="${1#*=}"; shift ;;
    --cpu-psi)
      [ "$#" -ge 2 ] || { echo "Missing value for --cpu-psi." >&2; exit 2; }
      CPU_PSI_PATH="$2"; shift 2 ;;
    --cpu-psi=*) CPU_PSI_PATH="${1#*=}"; shift ;;
    --max-cpu-psi-avg10)
      [ "$#" -ge 2 ] || { echo "Missing value for --max-cpu-psi-avg10." >&2; exit 2; }
      MAX_CPU_PSI_AVG10="$2"; shift 2 ;;
    --max-cpu-psi-avg10=*) MAX_CPU_PSI_AVG10="${1#*=}"; shift ;;
    --skip-guard-check) SKIP_GUARD_CHECK=1; shift ;;
    --skip-bin-check) SKIP_BIN_CHECK=1; shift ;;
    --init-vnc-passwd-stdin) VNC_PASSWD_FROM_STDIN=1; shift ;;
    --init-vnc-passwd-file)
      [ "$#" -ge 2 ] || { echo "Missing value for --init-vnc-passwd-file." >&2; exit 2; }
      VNC_PASSWD_FROM_FILE="$2"; shift 2 ;;
    --init-vnc-passwd-file=*) VNC_PASSWD_FROM_FILE="${1#*=}"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage; exit 2 ;;
  esac
done

validate_identifier() {
  local label="$1" val="$2"
  if [[ ! "$val" =~ ^[a-z_][a-z0-9_-]{1,31}$ ]]; then
    echo "SETUP-RO FAIL-CLOSED: invalid identifier for ${label}: '${val}'" >&2
    exit 2
  fi
}

validate_identifier "user" "$RO_USER"
validate_identifier "group" "$RO_GROUP"

for bad in "${FORBIDDEN_USERS[@]}"; do
  if [ "$RO_USER" = "$bad" ]; then
    echo "STOP: forbidden user '${RO_USER}' — Read-Only Pilot must run under an isolated non-scraper account." >&2
    exit 3
  fi
done

for bad in "${FORBIDDEN_GROUPS[@]}"; do
  if [ "$RO_GROUP" = "$bad" ]; then
    echo "STOP: forbidden group '${RO_GROUP}' — Read-Only Pilot must not share privileged or scraper groups." >&2
    exit 3
  fi
done

if [ "$VNC_PASSWD_FROM_STDIN" = "1" ] && [ -n "$VNC_PASSWD_FROM_FILE" ]; then
  echo "SETUP-RO FAIL-CLOSED: choose only one of --init-vnc-passwd-stdin or --init-vnc-passwd-file." >&2
  exit 2
fi

REQUIRED_FILES=(
  "env/readonly-pilot.env.example"
  "env/proxy-7bookmakers.json.example"
  "bin/phaseb-ro-probe"
  "bin/phaseb-session-probe"
  "bin/vnc-login-profile"
  "bin/logout-profile"
  "bin/check-session"
  "bin/xvfb-ro-run.sh"
  "bin/vnc-tunnel-helper.sh"
  "systemd/surebet-phase-b.slice"
  "systemd/surebet-phase-b-ro-xvfb.service"
  "systemd/surebet-phase-b-ro-vnc.service"
  "systemd/surebet-phase-b-ro-probe@.service"
  "systemd/surebet-phase-b-ro-login@.service"
)
for rel in "${REQUIRED_FILES[@]}"; do
  if [ ! -f "${PILOT_DIR}/${rel}" ]; then
    echo "SETUP-RO FAIL-CLOSED: missing pilot artifact: ${PILOT_DIR}/${rel}" >&2
    exit 4
  fi
done

check_memavailable() {
  "$PY" - "$MEMINFO_PATH" "$MIN_MEM_GIB" <<'PYEOF'
import os
import stat
import sys

path, min_gib_raw = sys.argv[1:3]
HARD_MIN_GIB = 11

if not (min_gib_raw.isascii() and min_gib_raw.isdigit()):
    print(f"SETUP-RO FAIL-CLOSED: invalid --min-mem-gib={min_gib_raw!r}", file=sys.stderr)
    raise SystemExit(10)
min_gib = int(min_gib_raw)
if min_gib < HARD_MIN_GIB:
    print(
        f"SETUP-RO FAIL-CLOSED: --min-mem-gib={min_gib} below hard floor {HARD_MIN_GIB} GiB (8 GiB Guard STOP + 3 GiB slice)",
        file=sys.stderr,
    )
    raise SystemExit(10)

flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
try:
    fd = os.open(path, flags)
except OSError as exc:
    print(f"SETUP-RO FAIL-CLOSED: cannot read meminfo '{path}': {exc.strerror}", file=sys.stderr)
    raise SystemExit(10)
try:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        print(f"SETUP-RO FAIL-CLOSED: meminfo '{path}' is not a regular file", file=sys.stderr)
        raise SystemExit(10)
    with os.fdopen(fd, "rb") as fh:
        fd = -1
        raw = fh.read(65537)
    if len(raw) > 65536:
        print(f"SETUP-RO FAIL-CLOSED: meminfo '{path}' exceeds 64 KiB safety cap", file=sys.stderr)
        raise SystemExit(10)
    content = raw.decode("utf-8", errors="strict")
finally:
    if fd >= 0:
        os.close(fd)

vals = []
for line in content.splitlines():
    if line.startswith("MemAvailable:"):
        parts = line.split()
        if len(parts) != 3 or parts[0] != "MemAvailable:" or not (parts[1].isascii() and parts[1].isdigit()) or parts[2] != "kB":
            print(f"SETUP-RO FAIL-CLOSED: malformed MemAvailable line in '{path}'", file=sys.stderr)
            raise SystemExit(10)
        vals.append(int(parts[1]))
if len(vals) != 1:
    print(f"SETUP-RO FAIL-CLOSED: missing unambiguous MemAvailable in '{path}'", file=sys.stderr)
    raise SystemExit(10)

avail_kib = vals[0]
avail_gib = avail_kib / (1024.0 * 1024.0)
req_kib = min_gib * 1024 * 1024
if avail_kib < req_kib:
    print(
        f"SETUP-RO FAIL-CLOSED: MemAvailable {avail_gib:.2f} GiB < required {min_gib} GiB (8 GiB Guard STOP + 3 GiB slice)",
        file=sys.stderr,
    )
    raise SystemExit(10)
print(f"PREFLIGHT MEM OK: MemAvailable={avail_gib:.2f} GiB >= {min_gib} GiB")
PYEOF
}

check_cpu_psi() {
  "$PY" - "$CPU_PSI_PATH" "$MAX_CPU_PSI_AVG10" <<'PYEOF'
import os
import re
import stat
import sys

path, max_raw = sys.argv[1:3]
HARD_MAX = 35.0

if not re.match(r"^[0-9]+(?:\.[0-9]+)?$", max_raw.strip()):
    print(f"SETUP-RO FAIL-CLOSED: invalid --max-cpu-psi-avg10={max_raw!r}", file=sys.stderr)
    raise SystemExit(10)
max_avg10 = float(max_raw.strip())
if max_avg10 <= 0.0 or max_avg10 > HARD_MAX:
    print(
        f"SETUP-RO FAIL-CLOSED: --max-cpu-psi-avg10={max_avg10} outside (0, {HARD_MAX}] (below 30% Guard STOP)",
        file=sys.stderr,
    )
    raise SystemExit(10)

if not sys.platform.startswith("linux") and path == "/proc/pressure/cpu":
    print(f"PREFLIGHT CPU-PSI: non-Linux host without --cpu-psi override (ceiling={max_avg10:.2f})")
    raise SystemExit(0)

flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
try:
    fd = os.open(path, flags)
except OSError as exc:
    print(f"SETUP-RO FAIL-CLOSED: cannot read CPU PSI '{path}': {exc.strerror}", file=sys.stderr)
    raise SystemExit(10)
try:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        print(f"SETUP-RO FAIL-CLOSED: CPU PSI '{path}' is not a regular file", file=sys.stderr)
        raise SystemExit(10)
    with os.fdopen(fd, "rb") as fh:
        fd = -1
        raw = fh.read(65537)
    if len(raw) > 65536:
        print(f"SETUP-RO FAIL-CLOSED: CPU PSI '{path}' exceeds 64 KiB safety cap", file=sys.stderr)
        raise SystemExit(10)
    content = raw.decode("utf-8", errors="strict")
finally:
    if fd >= 0:
        os.close(fd)

vals = []
for line in content.splitlines():
    parts = line.split()
    if parts and parts[0] == "some":
        toks = [t for t in parts[1:] if t.startswith("avg10=")]
        if len(toks) != 1:
            print(f"SETUP-RO FAIL-CLOSED: malformed 'some' line in CPU PSI '{path}'", file=sys.stderr)
            raise SystemExit(10)
        m = re.match(r"^avg10=([0-9]+(?:\.[0-9]+)?)$", toks[0])
        if not m:
            print(f"SETUP-RO FAIL-CLOSED: malformed avg10 value in CPU PSI '{path}'", file=sys.stderr)
            raise SystemExit(10)
        vals.append(float(m.group(1)))
if len(vals) != 1:
    print(f"SETUP-RO FAIL-CLOSED: missing unambiguous 'some avg10=' in CPU PSI '{path}'", file=sys.stderr)
    raise SystemExit(10)
avg10 = vals[0]
if avg10 >= max_avg10:
    print(
        f"SETUP-RO FAIL-CLOSED: CPU PSI some avg10={avg10:.2f} >= ceiling {max_avg10:.2f} (30% Guard STOP protection)",
        file=sys.stderr,
    )
    raise SystemExit(10)
print(f"PREFLIGHT CPU-PSI OK: some avg10={avg10:.2f} < {max_avg10:.2f}")
PYEOF
}

check_guard_active() {
  if [ "$SKIP_GUARD_CHECK" = "1" ]; then
    echo "PREFLIGHT GUARD: skipped (--skip-guard-check)"
    return 0
  fi
  if ! command -v systemctl >/dev/null 2>&1; then
    echo "SETUP-RO FAIL-CLOSED: systemctl not found; cannot verify surebet-server-collection-guard.service." >&2
    exit 11
  fi
  if ! systemctl is-active --quiet surebet-server-collection-guard.service; then
    echo "SETUP-RO FAIL-CLOSED: surebet-server-collection-guard.service is NOT active! Refusing to proceed." >&2
    exit 11
  fi
  echo "PREFLIGHT GUARD OK: surebet-server-collection-guard.service is active"
}

check_host_binaries() {
  if [ "$SKIP_BIN_CHECK" = "1" ]; then
    echo "PREFLIGHT BINARIES: skipped (--skip-bin-check)"
    return 0
  fi
  local missing=0
  for b in /usr/bin/python3 /usr/bin/chromium /usr/bin/Xvfb /usr/bin/x11vnc; do
    if [ ! -x "$b" ]; then
      echo "SETUP-RO FAIL-CLOSED: required proxmox2 binary missing or not executable: ${b}" >&2
      missing=1
    fi
  done
  if [ "$missing" -ne 0 ]; then
    exit 12
  fi
  echo "PREFLIGHT BINARIES OK: /usr/bin/python3, /usr/bin/chromium, /usr/bin/Xvfb, /usr/bin/x11vnc"
}

run_cmd() {
  if [ "$MODE" = "dry-run" ]; then
    printf '[DRY-RUN] '
    printf '%q ' "$@"
    printf '\n'
  else
    "$@"
  fi
}

echo "=== Surebet Phase B Read-Only Pilot Setup (mode=${MODE}) ==="
echo "Isolated user/group : ${RO_USER}:${RO_GROUP}"
echo "Forbidden groups    : ${FORBIDDEN_GROUPS[*]}"
echo "Directories         : ${RO_OPT_DIR}, ${STATE_DIR}/{profiles,reports,x11,vnc,locks,tmp}, ${ETC_DIR}"
echo "Scraper protection  : /var/lib/surebet-server, /etc/surebet-server, /run/surebet-server, /opt/surebet-server UNTOUCHED"
echo "Safety locks        : PHASE_B_LIVE_EXECUTION=0 PHASE_B_READONLY_ONLY=1 SUREBET_PHASE_B_ALLOW_DIRECT=0 PREFILL_PROXY_FAIL_CLOSED=1"
echo "Auto-start policy   : ALL units remain DISABLED/STATIC (never auto-enabled or auto-started)"

if [ "$MODE" = "check-only" ]; then
  check_memavailable
  check_cpu_psi
  check_guard_active
  check_host_binaries
  echo "=== Read-Only Pilot Preflight CHECK-ONLY PASSED ==="
  exit 0
fi

if [ "$MODE" = "apply" ]; then
  if [ "$(id -u)" -ne 0 ]; then
    echo "STOP: --apply requires root privileges (use --dry-run or --check-only for offline checks)." >&2
    exit 1
  fi
  if [ "$(uname -s)" != "Linux" ]; then
    echo "STOP: --apply is intended only for the target Linux host (proxmox2)." >&2
    exit 1
  fi
  check_memavailable
  check_cpu_psi
  check_guard_active
  check_host_binaries
fi

# 1. Isolated system user & group (zero supplementary groups; never root/surebet-server/sudo/docker).
if [ "$MODE" = "dry-run" ]; then
  echo "[DRY-RUN] getent group ${RO_GROUP} >/dev/null || groupadd --system ${RO_GROUP}"
  echo "[DRY-RUN] id -u ${RO_USER} >/dev/null 2>&1 || useradd --system --gid ${RO_GROUP} --home-dir ${STATE_DIR} --no-create-home --shell /usr/sbin/nologin --comment 'Surebet Phase B isolated runtime' ${RO_USER}"
  echo "[DRY-RUN] verify_user_groups ${RO_USER} == '${RO_GROUP}' (zero membership in: ${FORBIDDEN_GROUPS[*]})"
else
  if ! getent group "$RO_GROUP" >/dev/null 2>&1; then
    groupadd --system "$RO_GROUP"
  fi
  if ! id -u "$RO_USER" >/dev/null 2>&1; then
    useradd --system \
      --gid "$RO_GROUP" \
      --home-dir "$STATE_DIR" \
      --no-create-home \
      --shell /usr/sbin/nologin \
      --comment "Surebet Phase B isolated runtime" \
      "$RO_USER"
  fi
  user_groups="$(id -Gn "$RO_USER")"
  for g in $user_groups; do
    for bad in "${FORBIDDEN_GROUPS[@]}"; do
      if [ "$g" = "$bad" ]; then
        echo "STOP: user ${RO_USER} belongs to forbidden group '${g}'!" >&2
        exit 5
      fi
    done
  done
  if [ "$user_groups" != "$RO_GROUP" ]; then
    echo "STOP: user ${RO_USER} has unexpected supplementary groups: '${user_groups}' (expected only '${RO_GROUP}')." >&2
    exit 5
  fi
fi

# 2. Isolated directory layout (0755 code root, 0750 state/etc roots, 0700 private subdirs + per-bookmaker profiles).
run_cmd install -d -m 0755 -o root -g root "$OPT_DIR" "$RO_OPT_DIR" "$RO_OPT_DIR/bin"
run_cmd install -d -m 0750 -o "$RO_USER" -g "$RO_GROUP" "$STATE_DIR"
for sub in "${STATE_SUBDIRS[@]}"; do
  run_cmd install -d -m 0700 -o "$RO_USER" -g "$RO_GROUP" "${STATE_DIR}/${sub}"
done
for bk in "${CANONICAL_BOOKMAKERS[@]}"; do
  run_cmd install -d -m 0700 -o "$RO_USER" -g "$RO_GROUP" "${STATE_DIR}/profiles/${bk}"
done
run_cmd install -d -m 0750 -o root -g "$RO_GROUP" "$ETC_DIR"

# 3. Install executable helper scripts and CLIs (immutable to surebet-exec: root:root 0755).
for script in \
  bin/phaseb-ro-probe \
  bin/phaseb-session-probe \
  bin/vnc-login-profile \
  bin/logout-profile \
  bin/check-session \
  bin/xvfb-ro-run.sh \
  bin/vnc-tunnel-helper.sh; do
  run_cmd install -m 0755 -o root -g root "${PILOT_DIR}/${script}" "${RO_OPT_DIR}/${script}"
done
# Install 1-command PATH symlinks for owner VNC login & session CLIs (root-owned targets).
run_cmd ln -sfn "${RO_OPT_DIR}/bin/vnc-login-profile" /usr/local/bin/vnc-login-profile
run_cmd ln -sfn "${RO_OPT_DIR}/bin/logout-profile" /usr/local/bin/logout-profile
run_cmd ln -sfn "${RO_OPT_DIR}/bin/check-session" /usr/local/bin/check-session

# 4. Install config templates only if absent (never overwrite live operator files).
if [ "$MODE" = "dry-run" ] || [ ! -e "${ETC_DIR}/readonly-pilot.env" ]; then
  run_cmd install -m 0640 -o root -g "$RO_GROUP" "${PILOT_DIR}/env/readonly-pilot.env.example" "${ETC_DIR}/readonly-pilot.env"
fi
if [ "$MODE" = "dry-run" ] || [ ! -e "${ETC_DIR}/proxy.json" ]; then
  run_cmd install -m 0600 -o "$RO_USER" -g "$RO_GROUP" "${PILOT_DIR}/env/proxy-7bookmakers.json.example" "${ETC_DIR}/proxy.json"
fi

# 5. Install systemd slice and read-only pilot units WITHOUT enabling or starting them.
for unit in \
  surebet-phase-b.slice \
  surebet-phase-b-ro-xvfb.service \
  surebet-phase-b-ro-vnc.service \
  surebet-phase-b-ro-probe@.service \
  surebet-phase-b-ro-login@.service; do
  run_cmd install -m 0644 -o root -g root "${PILOT_DIR}/systemd/${unit}" "${SYSTEMD_DIR}/${unit}"
done

if [ "$MODE" = "dry-run" ]; then
  echo "[DRY-RUN] systemctl daemon-reload"
  if [ "$VNC_PASSWD_FROM_STDIN" = "1" ]; then
    echo "[DRY-RUN] ${RO_OPT_DIR}/bin/vnc-tunnel-helper.sh init-passwd --from-stdin --owner ${RO_USER}:${RO_GROUP} --passwd-file ${STATE_DIR}/vnc/phase-b-ro.passwd"
  elif [ -n "$VNC_PASSWD_FROM_FILE" ]; then
    echo "[DRY-RUN] ${RO_OPT_DIR}/bin/vnc-tunnel-helper.sh init-passwd --from-file ${VNC_PASSWD_FROM_FILE} --owner ${RO_USER}:${RO_GROUP} --passwd-file ${STATE_DIR}/vnc/phase-b-ro.passwd"
  fi
  echo "[DRY-RUN] NOTE: Zero units are enabled or started."
else
  systemctl daemon-reload
  if [ "$VNC_PASSWD_FROM_STDIN" = "1" ]; then
    "${RO_OPT_DIR}/bin/vnc-tunnel-helper.sh" init-passwd --from-stdin \
      --owner "${RO_USER}:${RO_GROUP}" \
      --passwd-file "${STATE_DIR}/vnc/phase-b-ro.passwd"
  elif [ -n "$VNC_PASSWD_FROM_FILE" ]; then
    "${RO_OPT_DIR}/bin/vnc-tunnel-helper.sh" init-passwd --from-file "$VNC_PASSWD_FROM_FILE" \
      --owner "${RO_USER}:${RO_GROUP}" \
      --passwd-file "${STATE_DIR}/vnc/phase-b-ro.passwd"
  fi
fi

echo "=== Read-Only Pilot Setup Complete (mode=${MODE}; all units remain DISABLED/INACTIVE) ==="
