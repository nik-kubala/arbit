#!/usr/bin/env bash
# Vstupný bod služby surebet-phase-b-exec.service (fail-closed, offline-by-default).
#
# V aktuálnom Phase B blueprinte je live podávanie stávok NATVRDO ZAKÁZANÉ:
# - Režim --dry-run overí proxy guard a kill-switch (PHASE_B_LIVE_EXECUTION=0) a skončí kódom 0.
# - --preflight-only overí brány a skončí. Tento skript nespúšťa exec broker.
set -euo pipefail

BIN_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DRY_RUN=0
PREFLIGHT_ONLY=0
PROXY_CONFIG="${PREFILL_PROXY_CONFIG:-${PHASE_B_PROXY_CONFIG:-}}"
ALLOW_LOOPBACK_PROXY_FOR_TEST=0

usage() {
  cat >&2 <<'EOF'
Použitie: phase-b-exec-entrypoint.sh (--dry-run | --preflight-only) [--proxy-config PATH] [--allow-loopback-proxy-for-test]
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --preflight-only) PREFLIGHT_ONLY=1; shift ;;
    --proxy-config)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --proxy-config." >&2; exit 2; }
      PROXY_CONFIG="$2"; shift 2 ;;
    --proxy-config=*) PROXY_CONFIG="${1#*=}"; shift ;;
    --allow-loopback-proxy-for-test) ALLOW_LOOPBACK_PROXY_FOR_TEST=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Neznámy argument: $1" >&2; usage; exit 2 ;;
  esac
done

run_proxy_guard() {
  if [ -n "$PROXY_CONFIG" ]; then
    if [ "$ALLOW_LOOPBACK_PROXY_FOR_TEST" = "1" ]; then
      "$BIN_DIR/phase-b-proxy-guard.sh" --allow-loopback-proxy-for-test --config "$PROXY_CONFIG"
    else
      "$BIN_DIR/phase-b-proxy-guard.sh" --config "$PROXY_CONFIG"
    fi
  else
    if [ "$ALLOW_LOOPBACK_PROXY_FOR_TEST" = "1" ]; then
      "$BIN_DIR/phase-b-proxy-guard.sh" --allow-loopback-proxy-for-test
    else
      "$BIN_DIR/phase-b-proxy-guard.sh"
    fi
  fi
}

if [ "$PREFLIGHT_ONLY" = "1" ] && { [ "$DRY_RUN" = "1" ] || [ "$ALLOW_LOOPBACK_PROXY_FOR_TEST" = "1" ]; }; then
  usage
  exit 2
fi

if [ "$DRY_RUN" = "1" ]; then
  if [ "${SUREBET_PHASE_B_ALLOW_DIRECT:-0}" != "0" ]; then
    echo "PHASE-B ENTRYPOINT FAIL-CLOSED: SUREBET_PHASE_B_ALLOW_DIRECT musí byť 0 aj v dry-run režime." >&2
    exit 10
  fi
  if [ "${PREFILL_PROXY_FAIL_CLOSED:-1}" != "1" ]; then
    echo "PHASE-B ENTRYPOINT FAIL-CLOSED: PREFILL_PROXY_FAIL_CLOSED musí byť 1 aj v dry-run režime." >&2
    exit 10
  fi
  "$BIN_DIR/phase-b-kill-switch-check.sh" --mode=dry-run
  # Aj v --dry-run režime je kontrola proxy guard POVINNÁ (fail-closed ak chýba proxy config aj PREFILL_PROXY_URL).
  run_proxy_guard
  echo "PHASE-B ENTRYPOINT DRY-RUN OK: PHASE_B_LIVE_EXECUTION=0, live podávanie stávok je zablokované."
  exit 0
fi

# Non-dry-run: povinná kontrola proxy aj viacnásobného kill-switchu.
run_proxy_guard
"$BIN_DIR/phase-b-kill-switch-check.sh" --mode=live

if [ "$PREFLIGHT_ONLY" != "1" ]; then
  usage
  exit 2
fi
echo "PHASE-B PREFLIGHT OK: len kontrola, exekúcia sa nespustila."
