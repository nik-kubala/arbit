#!/usr/bin/env bash
# On-demand Xvfb runner for Surebet Phase B Read-Only Pilot (display :99, zero RAM when idle).
# Strictly forbids production surebet-server displays (:91, :92, :93) and enforces
# random MIT-MAGIC-COOKIE-1 auth with -nolisten tcp (never -ac).
set -euo pipefail

PY="${PHASE_B_PYTHON:-python3}"
XVFB_BIN="${PHASE_B_XVFB_BIN:-/usr/bin/Xvfb}"
DRY_RUN=0
WAIT_READY=0
WAIT_TIMEOUT=15
DISPLAY_RAW="${PHASE_B_RO_DISPLAY:-:99}"
SCREEN_SPEC="${PHASE_B_RO_XVFB_SCREEN:-1280x1024x24}"
STATE_DIR="${PHASE_B_RO_STATE_DIR:-/var/lib/surebet-phase-b}"
AUTH_FILE="${PHASE_B_RO_XAUTH_FILE:-}"
SOCKET_PATH=""
RESERVED_DISPLAYS=(91 92 93)

usage() {
  cat >&2 <<'EOF'
Usage: xvfb-ro-run.sh [--dry-run] [--wait-ready] [--timeout SEC] [--display :N|N] [--screen WxHxD] [--state-dir DIR] [--xauth-file PATH] [--socket-path PATH]
  --dry-run            Validate settings and print the exact Xvfb command without starting.
  --wait-ready         Wait boundedly for /tmp/.X11-unix/X<N> socket and non-empty xauth cookie.
  --timeout SEC        Max wait seconds for --wait-ready (1..60; default 15).
  --display :N|N       X display number (default :99; forbids production :91-:93).
  --screen WxHxD       Virtual framebuffer geometry (default 1280x1024x24).
  --state-dir DIR      Isolated Phase B state dir (default /var/lib/surebet-phase-b).
  --xauth-file PATH    Path to MIT-MAGIC-COOKIE-1 auth file.
  --socket-path PATH   Override X11 UNIX socket path (for offline tests).
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --wait-ready) WAIT_READY=1; shift ;;
    --timeout)
      [ "$#" -ge 2 ] || { echo "Missing value for --timeout." >&2; exit 2; }
      WAIT_TIMEOUT="$2"; shift 2 ;;
    --timeout=*) WAIT_TIMEOUT="${1#*=}"; shift ;;
    --display)
      [ "$#" -ge 2 ] || { echo "Missing value for --display." >&2; exit 2; }
      DISPLAY_RAW="$2"; shift 2 ;;
    --display=*) DISPLAY_RAW="${1#*=}"; shift ;;
    --screen)
      [ "$#" -ge 2 ] || { echo "Missing value for --screen." >&2; exit 2; }
      SCREEN_SPEC="$2"; shift 2 ;;
    --screen=*) SCREEN_SPEC="${1#*=}"; shift ;;
    --state-dir)
      [ "$#" -ge 2 ] || { echo "Missing value for --state-dir." >&2; exit 2; }
      STATE_DIR="$2"; shift 2 ;;
    --state-dir=*) STATE_DIR="${1#*=}"; shift ;;
    --xauth-file)
      [ "$#" -ge 2 ] || { echo "Missing value for --xauth-file." >&2; exit 2; }
      AUTH_FILE="$2"; shift 2 ;;
    --xauth-file=*) AUTH_FILE="${1#*=}"; shift ;;
    --socket-path)
      [ "$#" -ge 2 ] || { echo "Missing value for --socket-path." >&2; exit 2; }
      SOCKET_PATH="$2"; shift 2 ;;
    --socket-path=*) SOCKET_PATH="${1#*=}"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage; exit 2 ;;
  esac
done

DISPLAY_NUM="${DISPLAY_RAW#:}"
if [[ ! "$DISPLAY_NUM" =~ ^[1-9][0-9]{0,2}$ ]]; then
  echo "XVFB-RO FAIL-CLOSED: invalid display '${DISPLAY_RAW}'" >&2
  exit 2
fi
for r in "${RESERVED_DISPLAYS[@]}"; do
  if [ "$DISPLAY_NUM" = "$r" ]; then
    echo "XVFB-RO FAIL-CLOSED: display :${DISPLAY_NUM} is reserved for production surebet-server (${RESERVED_DISPLAYS[*]})." >&2
    exit 3
  fi
done
if [[ ! "$SCREEN_SPEC" =~ ^[0-9]{3,4}x[0-9]{3,4}x(16|24|32)$ ]]; then
  echo "XVFB-RO FAIL-CLOSED: invalid screen spec '${SCREEN_SPEC}' (expected WxHx24)" >&2
  exit 2
fi

if [ -z "$AUTH_FILE" ]; then
  AUTH_FILE="${STATE_DIR}/x11/phase-b-ro.xauth"
fi
EFFECTIVE_SOCKET="${SOCKET_PATH:-/tmp/.X11-unix/X${DISPLAY_NUM}}"

if [ "$WAIT_READY" = "1" ]; then
  if [[ ! "$WAIT_TIMEOUT" =~ ^[0-9]+$ ]] || [ "$WAIT_TIMEOUT" -lt 1 ] || [ "$WAIT_TIMEOUT" -gt 60 ]; then
    echo "XVFB-RO FAIL-CLOSED: --timeout must be in 1..60s (got '${WAIT_TIMEOUT}')." >&2
    exit 2
  fi
  if [ "$DRY_RUN" = "1" ]; then
    printf '[DRY-RUN] wait-ready socket=%s xauth=%s timeout=%ss\n' "$EFFECTIVE_SOCKET" "$AUTH_FILE" "$WAIT_TIMEOUT"
    exit 0
  fi
  exec "$PY" - "$EFFECTIVE_SOCKET" "$AUTH_FILE" "$WAIT_TIMEOUT" <<'PYEOF'
import os
import stat
import sys
import time

sock_path, auth_path, timeout_s = sys.argv[1], sys.argv[2], int(sys.argv[3])
deadline = time.monotonic() + timeout_s


def socket_ready() -> bool:
    try:
        st = os.lstat(sock_path)
    except OSError:
        return False
    return stat.S_ISSOCK(st.st_mode)


def xauth_ready() -> bool:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(auth_path, flags)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        return stat.S_ISREG(st.st_mode) and st.st_size > 0
    finally:
        os.close(fd)


while True:
    s_ok = socket_ready()
    a_ok = xauth_ready()
    if s_ok and a_ok:
        print(f"XVFB-RO READY: socket={sock_path} xauth={auth_path}")
        raise SystemExit(0)
    if time.monotonic() >= deadline:
        print(
            f"XVFB-RO WAIT-READY TIMEOUT ({timeout_s}s): socket_ready={s_ok} ({sock_path}) xauth_ready={a_ok} ({auth_path})",
            file=sys.stderr,
        )
        raise SystemExit(12)
    time.sleep(0.05)
PYEOF
fi

CMD=("$XVFB_BIN" ":${DISPLAY_NUM}" -screen 0 "${SCREEN_SPEC}" -nolisten tcp -auth "${AUTH_FILE}")

if [ "$DRY_RUN" = "1" ]; then
  printf '[DRY-RUN] auth_file=%s (umask 077, atomic MIT-MAGIC-COOKIE-1)\n' "$AUTH_FILE"
  printf '[DRY-RUN] cmd: '
  printf '%q ' "${CMD[@]}"
  printf '\n'
  exit 0
fi

if [ ! -x "$XVFB_BIN" ]; then
  echo "XVFB-RO FAIL-CLOSED: Xvfb binary not executable: ${XVFB_BIN}" >&2
  exit 12
fi

umask 077
auth_tmp="${AUTH_FILE}.tmp.$$"
rm -f "$auth_tmp"
cookie="$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
printf 'add %s . %s\n' ":${DISPLAY_NUM}" "$cookie" | xauth -q -f "$auth_tmp" source -
unset cookie
mv -f "$auth_tmp" "$AUTH_FILE"
exec "${CMD[@]}"
