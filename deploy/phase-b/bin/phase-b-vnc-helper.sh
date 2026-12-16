#!/usr/bin/env bash
# On-demand VNC helper pre Surebet Phase B (manuálne prihlásenie / 2FA / CAPTCHA).
#
# BEZPEČNOSTNÉ ZÁRUKY:
# - VNC počúva VÝHRADNE na 127.0.0.1 (žiadny wildcard bind, žiadny LAN ani Tailscale).
# - Vyžaduje súbor s heslom (-rfbauth) s prísnymi právami 0600/0400 (nikdy bez hesla).
# - Používa -forever -shared (rieši reconnect bug macOS Screen Sharing) pri prísnom -timeout 300 a RuntimeMaxSec=1800 => po zastavení 0 RAM.
# - Prístup operátora výhradne cez SSH lokálny port-forward.
set -euo pipefail

PY="${PHASE_B_PYTHON:-python3}"
X11VNC_BIN="${PHASE_B_X11VNC_BIN:-x11vnc}"
SUBCMD="run"
DRY_RUN=0
LISTEN_ADDR="${PHASE_B_VNC_LISTEN:-127.0.0.1}"
VNC_PORT="${PHASE_B_VNC_PORT:-5999}"
DISPLAY_NUM="${PHASE_B_XVFB_DISPLAY:-99}"
STATE_DIR="${PHASE_B_STATE_DIR:-/var/lib/surebet-phase-b}"
PASSWD_FILE="${PHASE_B_VNC_PASSWD_FILE:-${STATE_DIR}/vnc/phase-b.passwd}"
XAUTH_FILE="${PHASE_B_XAUTH_FILE:-${STATE_DIR}/x11/phase-b.xauth}"
IDLE_TIMEOUT="${PHASE_B_VNC_IDLE_TIMEOUT_SEC:-300}"
SSH_USER="${PHASE_B_SSH_USER:-root}"
SSH_HOST="${PHASE_B_SSH_HOST:-proxmox2}"
OWNER_USER="${PHASE_B_USER:-surebet-exec}"
OWNER_GROUP="${PHASE_B_GROUP:-surebet-exec}"
EXPECTED_UID=""
FROM_STDIN=0
FROM_FILE=""

RESERVED_PORTS=(5901 5902 5903)
RESERVED_DISPLAYS=(91 92 93)

usage() {
  cat >&2 <<'EOF'
Použitie: phase-b-vnc-helper.sh [run|start|stop|status|init-passwd|tunnel-cmd] [voľby]
  run                 Spustí x11vnc na 127.0.0.1:5999 s -rfbauth (volá systemd jednotka).
  start               Spustí on-demand surebet-phase-b-vnc.service (vyžaduje root; s --dry-run iba vypíše).
  stop                Zastaví VNC a Xvfb (návrat na 0 RAM; s --dry-run iba vypíše).
  status              Zobrazí stav VNC/Xvfb jednotiek (s --dry-run iba vypíše príkaz).
  init-passwd         Inicializuje 0600 VNC súbor s heslom cez x11vnc -storepasswd (--from-stdin alebo --from-file; heslo sa nikdy nevypisuje).
  tunnel-cmd          Vypíše presný SSH lokálny port-forward príkaz pre operátora.

Voľby:
  --dry-run               Overí všetky bezpečnostné podmienky a vypíše presný príkaz bez spustenia.
  --passwd-file PATH      Cesta k VNC súboru s heslom (0600/0400, bez symlinku).
  --xauth-file PATH       Cesta k MIT-MAGIC-COOKIE-1 súboru Xvfb.
  --listen ADDR           Adresa počúvania (povolené VÝHRADNE 127.0.0.1).
  --port PORT             VNC port (5900..5999, zakázané 5901-5903; predvolene 5999).
  --display N             Xvfb displej (zakázané 91-93; predvolene 99).
  --timeout SEC           Idle timeout v sekundách (30..1800; predvolene 300).
  --ssh-user USER         SSH používateľ pre výpis tunela (predvolene root).
  --ssh-host HOST         SSH hostiteľ pre výpis tunela (predvolene proxmox2).
  --owner USER:GROUP      Vlastník súboru pre init-passwd (predvolene surebet-exec:surebet-exec).
  --expected-uid UID      Voliteľná kontrola vlastníka súboru s heslom.
  --from-stdin            Pre init-passwd: načíta VNC heslo zo stdin bez vypísania.
  --from-file PATH        Pre init-passwd: načíta VNC heslo z 0600/0400 súboru bez vypísania.
  -h, --help              Zobrazí túto nápovedu.
EOF
}

if [ "$#" -gt 0 ]; then
  case "$1" in
    run|start|stop|status|init-passwd|tunnel-cmd)
      SUBCMD="$1"; shift ;;
  esac
fi

while [ "$#" -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --passwd-file)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --passwd-file." >&2; exit 2; }
      PASSWD_FILE="$2"; shift 2 ;;
    --passwd-file=*) PASSWD_FILE="${1#*=}"; shift ;;
    --xauth-file)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --xauth-file." >&2; exit 2; }
      XAUTH_FILE="$2"; shift 2 ;;
    --xauth-file=*) XAUTH_FILE="${1#*=}"; shift ;;
    --listen)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --listen." >&2; exit 2; }
      LISTEN_ADDR="$2"; shift 2 ;;
    --listen=*) LISTEN_ADDR="${1#*=}"; shift ;;
    --port)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --port." >&2; exit 2; }
      VNC_PORT="$2"; shift 2 ;;
    --port=*) VNC_PORT="${1#*=}"; shift ;;
    --display)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --display." >&2; exit 2; }
      DISPLAY_NUM="$2"; shift 2 ;;
    --display=*) DISPLAY_NUM="${1#*=}"; shift ;;
    --timeout)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --timeout." >&2; exit 2; }
      IDLE_TIMEOUT="$2"; shift 2 ;;
    --timeout=*) IDLE_TIMEOUT="${1#*=}"; shift ;;
    --ssh-user)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --ssh-user." >&2; exit 2; }
      SSH_USER="$2"; shift 2 ;;
    --ssh-user=*) SSH_USER="${1#*=}"; shift ;;
    --ssh-host)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --ssh-host." >&2; exit 2; }
      SSH_HOST="$2"; shift 2 ;;
    --ssh-host=*) SSH_HOST="${1#*=}"; shift ;;
    --owner)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --owner." >&2; exit 2; }
      OWNER_USER="${2%%:*}"
      OWNER_GROUP="${2#*:}"
      shift 2 ;;
    --owner=*)
      val="${1#*=}"
      OWNER_USER="${val%%:*}"
      OWNER_GROUP="${val#*:}"
      shift ;;
    --expected-uid)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --expected-uid." >&2; exit 2; }
      EXPECTED_UID="$2"; shift 2 ;;
    --expected-uid=*) EXPECTED_UID="${1#*=}"; shift ;;
    --from-stdin) FROM_STDIN=1; shift ;;
    --from-file)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --from-file." >&2; exit 2; }
      FROM_FILE="$2"; shift 2 ;;
    --from-file=*) FROM_FILE="${1#*=}"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Neznámy argument: $1" >&2; usage; exit 2 ;;
  esac
done

validate_network_and_display() {
  # Prísny allowlist: VNC smie počúvať výhradne na loopback 127.0.0.1.
  if [ "$LISTEN_ADDR" != "127.0.0.1" ]; then
    echo "VNC FAIL-CLOSED: zakázaná adresa počúvania '${LISTEN_ADDR}' (povolené výhradne 127.0.0.1)." >&2
    exit 10
  fi
  if [[ ! "$VNC_PORT" =~ ^[0-9]+$ ]] || [ "$VNC_PORT" -lt 5900 ] || [ "$VNC_PORT" -gt 5999 ]; then
    echo "VNC FAIL-CLOSED: port '${VNC_PORT}' musí byť v rozsahu 5900..5999." >&2
    exit 10
  fi
  for rp in "${RESERVED_PORTS[@]}"; do
    if [ "$VNC_PORT" = "$rp" ]; then
      echo "VNC FAIL-CLOSED: port ${VNC_PORT} patrí produkčnému surebet-serveru (rezervované: ${RESERVED_PORTS[*]})." >&2
      exit 10
    fi
  done
  if [[ ! "$DISPLAY_NUM" =~ ^[1-9][0-9]{0,2}$ ]]; then
    echo "VNC FAIL-CLOSED: neplatné číslo displeja '${DISPLAY_NUM}'." >&2
    exit 10
  fi
  for rd in "${RESERVED_DISPLAYS[@]}"; do
    if [ "$DISPLAY_NUM" = "$rd" ]; then
      echo "VNC FAIL-CLOSED: displej :${DISPLAY_NUM} patrí produkčnému surebet-serveru (rezervované: ${RESERVED_DISPLAYS[*]})." >&2
      exit 10
    fi
  done
  if [[ ! "$IDLE_TIMEOUT" =~ ^[0-9]+$ ]] || [ "$IDLE_TIMEOUT" -lt 30 ] || [ "$IDLE_TIMEOUT" -gt 1800 ]; then
    echo "VNC FAIL-CLOSED: idle timeout '${IDLE_TIMEOUT}' musí byť v rozsahu 30..1800 s." >&2
    exit 10
  fi
}

validate_passwd_file() {
  "$PY" - "$PASSWD_FILE" "$EXPECTED_UID" <<'PYEOF'
import os
import stat
import sys

path, expected_uid_raw = sys.argv[1:3]
if not path:
    print("VNC FAIL-CLOSED: chýba cesta k VNC súboru s heslom", file=sys.stderr)
    raise SystemExit(11)

flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
try:
    fd = os.open(path, flags)
except OSError as exc:
    print(f"VNC FAIL-CLOSED: súbor s heslom '{path}' neexistuje, je symlink alebo sa nedá otvoriť ({exc.strerror})", file=sys.stderr)
    raise SystemExit(11)

try:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        print(f"VNC FAIL-CLOSED: '{path}' nie je obyčajný súbor", file=sys.stderr)
        raise SystemExit(11)
    mode = stat.S_IMODE(st.st_mode)
    if mode not in (0o600, 0o400):
        print(f"VNC FAIL-CLOSED: nebezpečné práva '{path}': {oct(mode)} (vyžadované výhradne 0600 alebo 0400)", file=sys.stderr)
        raise SystemExit(11)
    if st.st_size == 0:
        print(f"VNC FAIL-CLOSED: súbor s heslom '{path}' je prázdny", file=sys.stderr)
        raise SystemExit(11)
    if expected_uid_raw:
        if not (expected_uid_raw.isascii() and expected_uid_raw.isdigit()):
            print("VNC FAIL-CLOSED: neplatné --expected-uid", file=sys.stderr)
            raise SystemExit(2)
        if st.st_uid != int(expected_uid_raw):
            print(f"VNC FAIL-CLOSED: vlastník '{path}' je UID {st.st_uid}, očakávané UID {expected_uid_raw}", file=sys.stderr)
            raise SystemExit(11)
finally:
    os.close(fd)
PYEOF
}

print_tunnel_cmd() {
  echo "SSH tunel: ssh -N -L 127.0.0.1:${VNC_PORT}:127.0.0.1:${VNC_PORT} ${SSH_USER}@${SSH_HOST}"
  echo "VNC klient: vnc://127.0.0.1:${VNC_PORT}  (výhradne cez SSH tunel, po ukončení zavrieť pre 0 RAM)"
}

validate_network_and_display

case "$SUBCMD" in
  tunnel-cmd)
    print_tunnel_cmd
    exit 0
    ;;
  init-passwd)
    # Klasický RFB/VNC DES formát (-rfbauth) používa prvých 8 znakov hesla;
    # heslo sa načítava výhradne cez --from-stdin alebo --from-file (0600/0400),
    # odovzdáva cez PTY/stdin do x11vnc -storepasswd a NIKDY sa nevypisuje do stdout ani stderr.
    if [ "$FROM_STDIN" = "1" ] && [ -n "$FROM_FILE" ]; then
      echo "VNC FAIL-CLOSED: zadaj nanajvýš jedno z --from-stdin alebo --from-file." >&2
      exit 2
    fi
    if [ "$DRY_RUN" = "1" ]; then
      echo "[DRY-RUN] umask 077"
      if [ -n "$FROM_FILE" ]; then
        echo "[DRY-RUN] read VNC password from 0600/0400 file '${FROM_FILE}' (classic VNC DES 8-char limit) -> PTY/stdin to: ${X11VNC_BIN} -storepasswd ${PASSWD_FILE} (password never printed)"
      elif [ "$FROM_STDIN" = "1" ]; then
        echo "[DRY-RUN] read VNC password from stdin (classic VNC DES 8-char limit) -> PTY/stdin to: ${X11VNC_BIN} -storepasswd ${PASSWD_FILE} (password never printed)"
      else
        echo "[DRY-RUN] require --from-stdin or --from-file (classic VNC DES 8-char limit) -> PTY/stdin to: ${X11VNC_BIN} -storepasswd ${PASSWD_FILE} (password never printed)"
      fi
      echo "[DRY-RUN] chown ${OWNER_USER}:${OWNER_GROUP} ${PASSWD_FILE} && chmod 0600 ${PASSWD_FILE}"
      exit 0
    fi
    if [ "$(id -u)" -ne 0 ] && [ "$(id -un)" != "$OWNER_USER" ]; then
      echo "VNC FAIL-CLOSED: init-passwd (bez --dry-run) vyžaduje root (alebo spustenie ako vlastník '${OWNER_USER}')." >&2
      exit 1
    fi
    if [ ! -x "$X11VNC_BIN" ] && ! command -v "$X11VNC_BIN" >/dev/null 2>&1; then
      echo "VNC FAIL-CLOSED: binárka x11vnc neexistuje alebo nie je spustiteľná: ${X11VNC_BIN}" >&2
      exit 12
    fi
    umask 077
    py_init_passwd="$(cat <<'PYEOF'
import fcntl
import os
import pty
import select
import stat
import subprocess
import sys
import termios
import time

x11vnc_bin, passwd_file, from_stdin_raw, from_file = sys.argv[1:5]
from_stdin = from_stdin_raw == "1"

if os.path.islink(passwd_file):
    print("VNC FAIL-CLOSED: cieľový súbor s heslom nesmie byť symlink", file=sys.stderr)
    raise SystemExit(11)

if from_file:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(from_file, flags)
    except OSError as exc:
        print(f"VNC FAIL-CLOSED: --from-file sa nedá otvoriť alebo je symlink ({exc.strerror})", file=sys.stderr)
        raise SystemExit(11)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            print("VNC FAIL-CLOSED: --from-file musí byť obyčajný súbor", file=sys.stderr)
            raise SystemExit(11)
        if stat.S_IMODE(st.st_mode) not in (0o600, 0o400):
            print("VNC FAIL-CLOSED: --from-file musí mať práva 0600 alebo 0400", file=sys.stderr)
            raise SystemExit(11)
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            pw = fh.readline().rstrip("\r\n")
    finally:
        if fd >= 0:
            os.close(fd)
elif from_stdin:
    pw = sys.stdin.readline().rstrip("\r\n")
else:
    print("VNC FAIL-CLOSED: zadaj --from-stdin alebo --from-file PATH (heslo nikdy nepatrí do CLI argumentov ani výstupu)", file=sys.stderr)
    raise SystemExit(2)

if len(pw) < 6 or any(ord(c) < 32 or ord(c) == 127 for c in pw):
    print("VNC FAIL-CLOSED: VNC heslo musí mať aspoň 6 tlačiteľných znakov (klasický RFB DES používa prvých 8 znakov)", file=sys.stderr)
    raise SystemExit(11)

master_fd, slave_fd = pty.openpty()
proc = None
try:
    def _attach_ctty() -> None:
        os.setsid()
        if hasattr(termios, "TIOCSCTTY"):
            fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)
        try:
            attrs = termios.tcgetattr(slave_fd)
            attrs[3] &= ~termios.ECHO
            termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)
        except OSError:
            pass

    proc = subprocess.Popen(
        [x11vnc_bin, "-storepasswd", passwd_file],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        preexec_fn=_attach_ctty,
        close_fds=True,
    )
    os.close(slave_fd)
    slave_fd = -1
    responses = [pw + "\n", pw + "\n", "y\n"]
    sent = 0
    deadline = time.monotonic() + 15.0
    while proc.poll() is None and time.monotonic() < deadline:
        r, _, _ = select.select([master_fd], [], [], 0.2)
        if r:
            try:
                chunk = os.read(master_fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            if sent < len(responses) and (b":" in chunk or b"?" in chunk or b"Write" in chunk):
                os.write(master_fd, responses[sent].encode("utf-8"))
                sent += 1
    remaining = max(0.1, deadline - time.monotonic())
    try:
        rc = proc.wait(timeout=remaining)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
        print("VNC FAIL-CLOSED: x11vnc -storepasswd vypršal (timeout)", file=sys.stderr)
        raise SystemExit(1)
    if rc != 0:
        print(f"VNC FAIL-CLOSED: x11vnc -storepasswd zlyhal (kód {rc})", file=sys.stderr)
        raise SystemExit(1)
finally:
    if slave_fd >= 0:
        os.close(slave_fd)
    os.close(master_fd)
PYEOF
)"
    "$PY" -c "$py_init_passwd" "$X11VNC_BIN" "$PASSWD_FILE" "$FROM_STDIN" "$FROM_FILE"
    if [ "$(id -u)" -eq 0 ]; then
      chown "${OWNER_USER}:${OWNER_GROUP}" "$PASSWD_FILE"
    fi
    chmod 0600 "$PASSWD_FILE"
    validate_passwd_file
    echo "VNC INIT-PASSWD OK: uložené zahashované VNC heslo v ${PASSWD_FILE} (práva 0600, vlastník ${OWNER_USER}:${OWNER_GROUP}; heslo sa nevypisuje)."
    exit 0
    ;;
  start)
    validate_passwd_file
    if [ "$DRY_RUN" = "1" ]; then
      echo "[DRY-RUN] systemctl start surebet-phase-b-vnc.service"
      print_tunnel_cmd
      exit 0
    fi
    if [ "$(id -u)" -ne 0 ]; then
      echo "VNC FAIL-CLOSED: start (bez --dry-run) vyžaduje root." >&2
      exit 1
    fi
    systemctl start surebet-phase-b-vnc.service
    print_tunnel_cmd
    exit 0
    ;;
  stop)
    if [ "$DRY_RUN" = "1" ]; then
      echo "[DRY-RUN] systemctl stop surebet-phase-b-vnc.service surebet-phase-b-xvfb.service"
      echo "[DRY-RUN] Po zastavení VNC + Xvfb spotreba = 0 RAM."
      exit 0
    fi
    if [ "$(id -u)" -ne 0 ]; then
      echo "VNC FAIL-CLOSED: stop (bez --dry-run) vyžaduje root." >&2
      exit 1
    fi
    systemctl stop surebet-phase-b-vnc.service surebet-phase-b-xvfb.service
    exit 0
    ;;
  status)
    if [ "$DRY_RUN" = "1" ]; then
      echo "[DRY-RUN] systemctl status --no-pager surebet-phase-b-vnc.service surebet-phase-b-xvfb.service"
      print_tunnel_cmd
      exit 0
    fi
    systemctl status --no-pager surebet-phase-b-vnc.service surebet-phase-b-xvfb.service || true
    print_tunnel_cmd
    exit 0
    ;;
  run)
    validate_passwd_file
    CMD=(
      "$X11VNC_BIN"
      -display ":${DISPLAY_NUM}"
      -auth "${XAUTH_FILE}"
      -localhost
      -listen 127.0.0.1
      -rfbport "${VNC_PORT}"
      -rfbauth "${PASSWD_FILE}"
      -forever
      -shared
      -timeout "${IDLE_TIMEOUT}"
      -noxdamage
      -quiet
    )
    if [ "$DRY_RUN" = "1" ]; then
      printf '[DRY-RUN] cmd: '
      printf '%q ' "${CMD[@]}"
      printf '\n'
      print_tunnel_cmd
      exit 0
    fi
    if [ ! -f "$XAUTH_FILE" ]; then
      echo "VNC FAIL-CLOSED: chýba Xvfb auth súbor '${XAUTH_FILE}' (spusti cez surebet-phase-b-vnc.service)." >&2
      exit 12
    fi
    exec "${CMD[@]}"
    ;;
esac
