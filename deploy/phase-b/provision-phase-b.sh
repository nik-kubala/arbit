#!/usr/bin/env bash
# Idempotentná príprava izolovaného runtime prostredia Surebet Phase B na proxmox2.
#
# BEZPEČNOSTNÉ ZÁRUKY:
# - Predvolený režim je --dry-run (nič na hostiteľovi nemení, nevyžaduje root).
# - Skutočná aplikácia vyžaduje explicitné --apply a účet root na cieľovom Linux hostiteľovi.
# - Vytvára samostatného neprivilegovaného používateľa surebet-exec (bez sudo/docker/surebet-server).
# - Nikdy sa nedotýka /etc/surebet-server, /var/lib/surebet-server, /run/surebet-server ani /opt/surebet-server.
# - Nikdy nezapína ani nespúšťa žiadnu Phase B systemd jednotku (PHASE_B_LIVE_EXECUTION=0).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

MODE="dry-run"
PHASE_B_USER="${PHASE_B_USER:-surebet-exec}"
PHASE_B_GROUP="${PHASE_B_GROUP:-surebet-exec}"
OPT_DIR="/opt/surebet-phase-b"
STATE_DIR="/var/lib/surebet-phase-b"
RUN_DIR="/run/surebet-phase-b"
HW_RUN_DIR="/run/surebet-phase-b-hw"
ETC_DIR="/etc/surebet-phase-b"
SYSTEMD_DIR="/etc/systemd/system"
TMPFILES_CONF="/etc/tmpfiles.d/surebet-phase-b.conf"

FORBIDDEN_USERS=(root surebet-server nobody daemon www-data)
FORBIDDEN_GROUPS=(root surebet-server sudo wheel docker adm shadow disk kvm libvirt)
STATE_SUBDIRS=(journal profiles x11 vnc locks logs tmp)

usage() {
  cat >&2 <<'EOF'
Použitie: provision-phase-b.sh [--dry-run | --apply] [--user NAME] [--group NAME]
  --dry-run       Predvolený režim: len validuje plán a vypíše príkazy bez zásahu do hostiteľa.
  --apply         Aplikuje prípravu na proxmox2 (vyžaduje root; jednotky ostávajú vypnuté/disabled).
  --user NAME     Izolovaný systémový používateľ (predvolene: surebet-exec; zakázané: root, surebet-server).
  --group NAME    Izolovaná systémová skupina (predvolene: surebet-exec; zakázané: root, surebet-server, sudo, docker).
  -h, --help      Zobrazí túto nápovedu.
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --dry-run) MODE="dry-run"; shift ;;
    --apply) MODE="apply"; shift ;;
    --user)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --user." >&2; exit 2; }
      PHASE_B_USER="$2"; shift 2 ;;
    --group)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --group." >&2; exit 2; }
      PHASE_B_GROUP="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Neznámy argument: $1" >&2; usage; exit 2 ;;
  esac
done

validate_identifier() {
  local label="$1" val="$2"
  if [[ ! "$val" =~ ^[a-z_][a-z0-9_-]{1,31}$ ]]; then
    echo "CHYBA: neplatný identifikátor pre $label: '$val'" >&2
    exit 2
  fi
}

validate_identifier "user" "$PHASE_B_USER"
validate_identifier "group" "$PHASE_B_GROUP"

for bad in "${FORBIDDEN_USERS[@]}"; do
  if [ "$PHASE_B_USER" = "$bad" ]; then
    echo "STOP: zakázaný používateľ '$PHASE_B_USER' — Phase B musí bežať pod vyhradeným izolovaným účtom." >&2
    exit 3
  fi
done

for bad in "${FORBIDDEN_GROUPS[@]}"; do
  if [ "$PHASE_B_GROUP" = "$bad" ]; then
    echo "STOP: zakázaná skupina '$PHASE_B_GROUP' — Phase B nesmie zdieľať privilegované ani scraper skupiny." >&2
    exit 3
  fi
done

# Overenie, že všetky požadované šablóny, skripty a systemd jednotky existujú v repozitári.
REQUIRED_FILES=(
  "env/phase-b.env.example"
  "env/proxy.json.example"
  "bin/phase-b-proxy-guard.sh"
  "bin/phase-b-kill-switch-check.sh"
  "bin/phase-b-exec-entrypoint.sh"
  "bin/phase-b-xvfb-run.sh"
  "bin/phase-b-vnc-helper.sh"
  "systemd/surebet-phase-b.slice"
  "systemd/surebet-phase-b-exec.service"
  "systemd/surebet-phase-b-xvfb.service"
  "systemd/surebet-phase-b-vnc.service"
)
for rel in "${REQUIRED_FILES[@]}"; do
  if [ ! -f "$SCRIPT_DIR/$rel" ]; then
    echo "CHYBA: chýba súbor blueprintu: $SCRIPT_DIR/$rel" >&2
    exit 4
  fi
done

run_cmd() {
  if [ "$MODE" = "dry-run" ]; then
    printf '[DRY-RUN] '
    printf '%q ' "$@"
    printf '\n'
  else
    "$@"
  fi
}

echo "=== Surebet Phase B Provisioning (mode=${MODE}) ==="
echo "Izolovaný používateľ/skupina : ${PHASE_B_USER}:${PHASE_B_GROUP}"
echo "Zakázané skupiny             : ${FORBIDDEN_GROUPS[*]}"
echo "Adresáre                     : ${OPT_DIR}, ${STATE_DIR}, ${RUN_DIR}, ${HW_RUN_DIR}, ${ETC_DIR}"
echo "Ochrana existujúcich služieb : /etc/surebet-server, /var/lib/surebet-server, /run/surebet-server a /opt/surebet-server ostávajú NEDOTKNUTÉ."
echo "Stav live exekúcie           : PHASE_B_LIVE_EXECUTION=0 (jednotky ostávajú DISABLED a INACTIVE)"

if [ "$MODE" = "apply" ]; then
  if [ "$(id -u)" -ne 0 ]; then
    echo "STOP: režim --apply vyžaduje root oprávnenia (použi --dry-run pre offline overenie)." >&2
    exit 1
  fi
  if [ "$(uname -s)" != "Linux" ]; then
    echo "STOP: režim --apply je určený iba pre cieľový Linux hostiteľ (proxmox2)." >&2
    exit 1
  fi
fi

# 1. Izolovaný systémový používateľ a skupina (bez prihlasovacieho shellu, bez doplnkových skupín).
if [ "$MODE" = "dry-run" ]; then
  echo "[DRY-RUN] getent group ${PHASE_B_GROUP} >/dev/null || groupadd --system ${PHASE_B_GROUP}"
  echo "[DRY-RUN] id -u ${PHASE_B_USER} >/dev/null 2>&1 || useradd --system --gid ${PHASE_B_GROUP} --home-dir ${STATE_DIR} --no-create-home --shell /usr/sbin/nologin --comment 'Surebet Phase B isolated execution runtime' ${PHASE_B_USER}"
  echo "[DRY-RUN] verify_user_groups ${PHASE_B_USER} == '${PHASE_B_GROUP}' (zero membership in: ${FORBIDDEN_GROUPS[*]})"
else
  if ! getent group "$PHASE_B_GROUP" >/dev/null 2>&1; then
    groupadd --system "$PHASE_B_GROUP"
  fi
  if ! id -u "$PHASE_B_USER" >/dev/null 2>&1; then
    useradd --system \
      --gid "$PHASE_B_GROUP" \
      --home-dir "$STATE_DIR" \
      --no-create-home \
      --shell /usr/sbin/nologin \
      --comment "Surebet Phase B isolated execution runtime" \
      "$PHASE_B_USER"
  fi
  # Tvrdá kontrola izolácie skupín: surebet-exec nesmie byť v žiadnej zakázanej skupine.
  user_groups="$(id -Gn "$PHASE_B_USER")"
  for g in $user_groups; do
    for bad in "${FORBIDDEN_GROUPS[@]}"; do
      if [ "$g" = "$bad" ]; then
        echo "STOP: používateľ $PHASE_B_USER patrí do zakázanej skupiny '$g'!" >&2
        exit 5
      fi
    done
  done
  if [ "$user_groups" != "$PHASE_B_GROUP" ]; then
    echo "STOP: používateľ $PHASE_B_USER má neočakávané doplnkové skupiny: '$user_groups' (očakávané iba '$PHASE_B_GROUP')." >&2
    exit 5
  fi
fi

# 2. Prísna adresárová štruktúra (0755 kód root, 0750 korene stavu/run/etc, 0700 súkromné podadresáre).
run_cmd install -d -m 0755 -o root -g root "$OPT_DIR" "$OPT_DIR/releases" "$OPT_DIR/bin"
run_cmd install -d -m 0750 -o "$PHASE_B_USER" -g "$PHASE_B_GROUP" "$STATE_DIR"
for sub in "${STATE_SUBDIRS[@]}"; do
  run_cmd install -d -m 0700 -o "$PHASE_B_USER" -g "$PHASE_B_GROUP" "$STATE_DIR/$sub"
done
run_cmd install -d -m 0750 -o "$PHASE_B_USER" -g "$PHASE_B_GROUP" "$RUN_DIR"
# Samostatný root-owned adresár pre hardvérový sentinel (0750 root:surebet-exec; oddelený od RuntimeDirectory).
run_cmd install -d -m 0750 -o root -g "$PHASE_B_GROUP" "$HW_RUN_DIR"
run_cmd install -d -m 0750 -o root -g "$PHASE_B_GROUP" "$ETC_DIR"
# Kill-switch adresár vlastní root (0750 root:surebet-exec), takže surebet-exec nemôže arm súbor vytvoriť ani upraviť.
run_cmd install -d -m 0750 -o root -g "$PHASE_B_GROUP" "$ETC_DIR/kill-switch"

# Trvalá definícia /run/surebet-phase-b-hw cez systemd-tmpfiles (prežije reštart hostiteľa bez zásahu surebet-exec).
if [ "$MODE" = "dry-run" ]; then
  echo "[DRY-RUN] write ${TMPFILES_CONF} (0644 root:root): d ${HW_RUN_DIR} 0750 root ${PHASE_B_GROUP} -"
else
  printf 'd %s 0750 root %s -\n' "$HW_RUN_DIR" "$PHASE_B_GROUP" > "${TMPFILES_CONF}.tmp"
  chown root:root "${TMPFILES_CONF}.tmp"
  chmod 0644 "${TMPFILES_CONF}.tmp"
  mv -f "${TMPFILES_CONF}.tmp" "$TMPFILES_CONF"
fi

# 3. Inštalácia pomocných skriptov (nemenné pre surebet-exec: root:root 0755).
for script in \
  bin/phase-b-proxy-guard.sh \
  bin/phase-b-kill-switch-check.sh \
  bin/phase-b-exec-entrypoint.sh \
  bin/phase-b-xvfb-run.sh \
  bin/phase-b-vnc-helper.sh; do
  run_cmd install -m 0755 -o root -g root "$SCRIPT_DIR/$script" "$OPT_DIR/$script"
done

# 4. Inštalácia konfiguračných šablón iba ak chýbajú (existujúce súbory sa nikdy neprepisujú).
if [ "$MODE" = "dry-run" ] || [ ! -e "$ETC_DIR/phase-b.env" ]; then
  run_cmd install -m 0600 -o root -g root "$SCRIPT_DIR/env/phase-b.env.example" "$ETC_DIR/phase-b.env"
fi
if [ "$MODE" = "dry-run" ] || [ ! -e "$ETC_DIR/proxy.json" ]; then
  run_cmd install -m 0600 -o "$PHASE_B_USER" -g "$PHASE_B_GROUP" "$SCRIPT_DIR/env/proxy.json.example" "$ETC_DIR/proxy.json"
fi

# 5. Inštalácia systemd slice a jednotiek (VÝHRADNE bez enable a bez start!).
for unit in \
  surebet-phase-b.slice \
  surebet-phase-b-exec.service \
  surebet-phase-b-xvfb.service \
  surebet-phase-b-vnc.service; do
  run_cmd install -m 0644 -o root -g root "$SCRIPT_DIR/systemd/$unit" "$SYSTEMD_DIR/$unit"
done

if [ "$MODE" = "dry-run" ]; then
  echo "[DRY-RUN] systemctl daemon-reload"
  echo "[DRY-RUN] POZNÁMKA: Žiadna jednotka surebet-phase-b-* sa NEZAPÍNA ani NESPÚŠŤA."
else
  systemctl daemon-reload
  for unit in surebet-phase-b-exec.service surebet-phase-b-xvfb.service surebet-phase-b-vnc.service; do
    if systemctl is-active --quiet "$unit"; then
      echo "UPOZORNENIE: jednotka $unit bola aktívna pred provisioningom — ponechaná bez zmeny." >&2
    fi
  done
fi

echo "=== Provisioning dokončený (mode=${MODE}; všetky Phase B jednotky ostávajú DISABLED/OFFLINE) ==="
