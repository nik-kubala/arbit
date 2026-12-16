#!/usr/bin/env bash
# On-demand Xvfb pre Surebet Phase B (displej :99, náhodný MIT-MAGIC-COOKIE-1, bez TCP, bez -ac).
# Nezasahuje do displejov existujúcich surebet-server profilov (:91, :92, :93).
# Podporuje aj --wait-ready (ExecStartPost) na odstránenie startup race medzi Xvfb a VNC.
set -euo pipefail

PY="${PHASE_B_PYTHON:-python3}"
DRY_RUN=0
WAIT_READY=0
WAIT_TIMEOUT=15
DISPLAY_NUM="${PHASE_B_XVFB_DISPLAY:-99}"
SCREEN_SPEC="${PHASE_B_XVFB_SCREEN:-1280x1024x24}"
STATE_DIR="${PHASE_B_STATE_DIR:-/var/lib/surebet-phase-b}"
SOCKET_PATH=""
RESERVED_DISPLAYS=(91 92 93)

usage() {
  cat >&2 <<'EOF'
Použitie: phase-b-xvfb-run.sh [--dry-run] [--wait-ready] [--timeout SEC] [--display N] [--screen WxHxD] [--state-dir DIR] [--socket-path PATH]
  --dry-run            Overí parametre a vypíše príkaz bez spustenia Xvfb.
  --wait-ready         Ohraničene čaká na UNIX socket /tmp/.X11-unix/X<N> aj neprázdny phase-b.xauth (ExecStartPost).
  --timeout SEC        Max. čas čakania pre --wait-ready v sekundách (1..60; predvolene 15).
  --display N          Číslo X displeja (zakázané 91-93; predvolene 99).
  --screen WxHxD       Rozlíšenie (predvolene 1280x1024x24).
  --state-dir DIR      Stavový adresár Phase B (predvolene /var/lib/surebet-phase-b).
  --socket-path PATH   Voliteľná cesta k X11 socketu (pre offline testy --wait-ready).
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --wait-ready) WAIT_READY=1; shift ;;
    --timeout)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --timeout." >&2; exit 2; }
      WAIT_TIMEOUT="$2"; shift 2 ;;
    --timeout=*) WAIT_TIMEOUT="${1#*=}"; shift ;;
    --display)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --display." >&2; exit 2; }
      DISPLAY_NUM="$2"; shift 2 ;;
    --display=*) DISPLAY_NUM="${1#*=}"; shift ;;
    --screen)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --screen." >&2; exit 2; }
      SCREEN_SPEC="$2"; shift 2 ;;
    --screen=*) SCREEN_SPEC="${1#*=}"; shift ;;
    --state-dir)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --state-dir." >&2; exit 2; }
      STATE_DIR="$2"; shift 2 ;;
    --state-dir=*) STATE_DIR="${1#*=}"; shift ;;
    --socket-path)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --socket-path." >&2; exit 2; }
      SOCKET_PATH="$2"; shift 2 ;;
    --socket-path=*) SOCKET_PATH="${1#*=}"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Neznámy argument: $1" >&2; usage; exit 2 ;;
  esac
done

if [[ ! "$DISPLAY_NUM" =~ ^[1-9][0-9]{0,2}$ ]]; then
  echo "XVFB FAIL-CLOSED: neplatné číslo displeja '$DISPLAY_NUM'" >&2
  exit 2
fi
for r in "${RESERVED_DISPLAYS[@]}"; do
  if [ "$DISPLAY_NUM" = "$r" ]; then
    echo "XVFB FAIL-CLOSED: displej :$DISPLAY_NUM patrí produkčnému surebet-serveru (rezervované: ${RESERVED_DISPLAYS[*]})." >&2
    exit 3
  fi
done
if [[ ! "$SCREEN_SPEC" =~ ^[0-9]{3,4}x[0-9]{3,4}x(16|24|32)$ ]]; then
  echo "XVFB FAIL-CLOSED: neplatný formát rozlíšenia '$SCREEN_SPEC' (očakávané WxHx24)" >&2
  exit 2
fi

AUTH_FILE="${STATE_DIR}/x11/phase-b.xauth"
EFFECTIVE_SOCKET="${SOCKET_PATH:-/tmp/.X11-unix/X${DISPLAY_NUM}}"

if [ "$WAIT_READY" = "1" ]; then
  if [[ ! "$WAIT_TIMEOUT" =~ ^[0-9]+$ ]] || [ "$WAIT_TIMEOUT" -lt 1 ] || [ "$WAIT_TIMEOUT" -gt 60 ]; then
    echo "XVFB FAIL-CLOSED: --timeout musí byť v rozsahu 1..60 s (zadané '$WAIT_TIMEOUT')." >&2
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
        print(f"XVFB READY: socket={sock_path} xauth={auth_path}")
        raise SystemExit(0)
    if time.monotonic() >= deadline:
        print(
            f"XVFB WAIT-READY TIMEOUT ({timeout_s}s): socket_ready={s_ok} ({sock_path}) xauth_ready={a_ok} ({auth_path})",
            file=sys.stderr,
        )
        raise SystemExit(12)
    time.sleep(0.05)
PYEOF
fi

CMD=(Xvfb ":${DISPLAY_NUM}" -screen 0 "${SCREEN_SPEC}" -nolisten tcp -auth "${AUTH_FILE}")

if [ "$DRY_RUN" = "1" ]; then
  printf '[DRY-RUN] auth_file=%s (umask 077, atomic MIT-MAGIC-COOKIE-1)\n' "$AUTH_FILE"
  printf '[DRY-RUN] cmd: '
  printf '%q ' "${CMD[@]}"
  printf '\n'
  exit 0
fi

umask 077
auth_tmp="${AUTH_FILE}.tmp.$$"
rm -f "$auth_tmp"
cookie="$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
printf 'add %s . %s\n' ":${DISPLAY_NUM}" "$cookie" | xauth -q -f "$auth_tmp" source -
unset cookie
mv -f "$auth_tmp" "$AUTH_FILE"
exec "${CMD[@]}"
