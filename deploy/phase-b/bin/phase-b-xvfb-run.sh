#!/usr/bin/env bash
# On-demand Xvfb pre Surebet Phase B (displej :99, náhodný MIT-MAGIC-COOKIE-1, bez TCP, bez -ac).
# Nezasahuje do displejov existujúcich surebet-server profilov (:91, :92, :93).
set -euo pipefail

DRY_RUN=0
DISPLAY_NUM="${PHASE_B_XVFB_DISPLAY:-99}"
SCREEN_SPEC="${PHASE_B_XVFB_SCREEN:-1280x1024x24}"
STATE_DIR="${PHASE_B_STATE_DIR:-/var/lib/surebet-phase-b}"
RESERVED_DISPLAYS=(91 92 93)

usage() {
  cat >&2 <<'EOF'
Použitie: phase-b-xvfb-run.sh [--dry-run] [--display N] [--screen WxHxD] [--state-dir DIR]
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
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
CMD=(Xvfb ":${DISPLAY_NUM}" -screen 0 "${SCREEN_SPEC}" -nolisten tcp -auth "${AUTH_FILE}")

if [ "$DRY_RUN" = "1" ]; then
  printf '[DRY-RUN] auth_file=%s (umask 077, MIT-MAGIC-COOKIE-1)\n' "$AUTH_FILE"
  printf '[DRY-RUN] cmd: '
  printf '%q ' "${CMD[@]}"
  printf '\n'
  exit 0
fi

umask 077
rm -f "$AUTH_FILE"
xauth -q -f "$AUTH_FILE" add ":${DISPLAY_NUM}" MIT-MAGIC-COOKIE-1 "$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
exec "${CMD[@]}"
