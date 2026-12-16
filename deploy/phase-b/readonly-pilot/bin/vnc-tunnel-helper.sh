#!/usr/bin/env bash
# Loopback-only SSH-tunnel VNC helper for Surebet Phase B Read-Only Pilot on proxmox2.
#
# SECURITY GUARANTEES:
# - Strictly 127.0.0.1 bind (forbids wildcard, LAN, WAN, or Tailscale listening).
# - Strictly password-protected (-rfbauth) with 0600/0400 regular file (never passwordless).
# - Zero websockify / noVNC / tigervnc dependencies (uses /usr/bin/x11vnc + owner SSH tunnel).
# - Verifies live listener bindings via ss/netstat (fail-closed on any non-127.0.0.1 bind).
# - Never prints or passes plaintext VNC passwords on CLI argv.
set -euo pipefail

PY="${PHASE_B_PYTHON:-python3}"
X11VNC_BIN="${PHASE_B_X11VNC_BIN:-/usr/bin/x11vnc}"
SUBCMD="tunnel-cmd"
DRY_RUN=0
LISTEN_ADDR="${PHASE_B_RO_VNC_BIND:-127.0.0.1}"
VNC_PORT="${PHASE_B_RO_VNC_PORT:-5999}"
DISPLAY_RAW="${PHASE_B_RO_DISPLAY:-:99}"
STATE_DIR="${PHASE_B_RO_STATE_DIR:-/var/lib/surebet-phase-b}"
PASSWD_FILE="${PHASE_B_RO_VNC_PASSWD_FILE:-${STATE_DIR}/vnc/phase-b-ro.passwd}"
XAUTH_FILE="${PHASE_B_RO_XAUTH_FILE:-${STATE_DIR}/x11/phase-b-ro.xauth}"
IDLE_TIMEOUT="${PHASE_B_RO_VNC_IDLE_TIMEOUT_SEC:-300}"
SSH_TARGET="${PHASE_B_RO_SSH_TARGET:-proxmox2}"
OWNER_USER="${PHASE_B_RO_USER:-surebet-exec}"
OWNER_GROUP="${PHASE_B_RO_GROUP:-surebet-exec}"
EXPECTED_UID=""
FROM_STDIN=0
FROM_FILE=""
SOCKET_DUMP=""
ALLOW_STOPPED=0

RESERVED_PORTS=(5901 5902 5903)
RESERVED_DISPLAYS=(91 92 93)

usage() {
  cat >&2 <<'EOF'
Usage: vnc-tunnel-helper.sh [tunnel-cmd|validate|check-bind|init-passwd|start|stop|status] [options]
  tunnel-cmd          Print exact owner SSH port-forward command (127.0.0.1-only).
  validate            Fail-closed check of 127.0.0.1 bind, non-colliding port/display, and 0600/0400 passwd file.
  check-bind          Verify ss/netstat listener on VNC port is strictly 127.0.0.1-only (no wildcard/LAN bind).
  init-passwd         Initialize 0600 VNC password file via x11vnc -storepasswd (from --from-stdin or --from-file; never printed).
  start               Validate 0600 passwd file, then start surebet-phase-b-ro-vnc.service (requires root unless --dry-run).
  stop                Stop surebet-phase-b-ro-vnc.service and surebet-phase-b-ro-xvfb.service (0 RAM).
  status              Show systemd unit status and print owner SSH tunnel command.

Options:
  --dry-run               Validate preconditions and print commands without mutating host.
  --passwd-file PATH      Path to x11vnc -rfbauth password file (must be regular file, 0600 or 0400).
  --xauth-file PATH       Path to Xvfb MIT-MAGIC-COOKIE-1 file.
  --listen ADDR           Listen address (ONLY 127.0.0.1 is permitted).
  --port PORT             VNC port (5900..5999; forbids production 5901-5903; default 5999).
  --display :N|N          Xvfb display (forbids production :91-:93; default :99).
  --timeout SEC           Idle timeout seconds (30..1800; default 300).
  --ssh-target HOST       SSH host or user@host for tunnel command (default proxmox2).
  --owner USER:GROUP      Owner for init-passwd file (default surebet-exec:surebet-exec).
  --expected-uid UID      Optional strict UID owner check for validate.
  --from-stdin            For init-passwd: read VNC password from stdin without echoing.
  --from-file PATH        For init-passwd: read VNC password from a 0600/0400 file without echoing.
  --socket-dump PATH      For check-bind offline testing: parse saved ss/netstat output file.
  --allow-stopped         For check-bind: allow zero listeners (still fails on any non-127.0.0.1 listener).
  -h, --help              Show this help.
EOF
}

if [ "$#" -gt 0 ]; then
  case "$1" in
    tunnel-cmd|validate|check-bind|init-passwd|start|stop|status)
      SUBCMD="$1"; shift ;;
  esac
fi

while [ "$#" -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --passwd-file)
      [ "$#" -ge 2 ] || { echo "Missing value for --passwd-file." >&2; exit 2; }
      PASSWD_FILE="$2"; shift 2 ;;
    --passwd-file=*) PASSWD_FILE="${1#*=}"; shift ;;
    --xauth-file)
      [ "$#" -ge 2 ] || { echo "Missing value for --xauth-file." >&2; exit 2; }
      XAUTH_FILE="$2"; shift 2 ;;
    --xauth-file=*) XAUTH_FILE="${1#*=}"; shift ;;
    --listen)
      [ "$#" -ge 2 ] || { echo "Missing value for --listen." >&2; exit 2; }
      LISTEN_ADDR="$2"; shift 2 ;;
    --listen=*) LISTEN_ADDR="${1#*=}"; shift ;;
    --port)
      [ "$#" -ge 2 ] || { echo "Missing value for --port." >&2; exit 2; }
      VNC_PORT="$2"; shift 2 ;;
    --port=*) VNC_PORT="${1#*=}"; shift ;;
    --display)
      [ "$#" -ge 2 ] || { echo "Missing value for --display." >&2; exit 2; }
      DISPLAY_RAW="$2"; shift 2 ;;
    --display=*) DISPLAY_RAW="${1#*=}"; shift ;;
    --timeout)
      [ "$#" -ge 2 ] || { echo "Missing value for --timeout." >&2; exit 2; }
      IDLE_TIMEOUT="$2"; shift 2 ;;
    --timeout=*) IDLE_TIMEOUT="${1#*=}"; shift ;;
    --ssh-target)
      [ "$#" -ge 2 ] || { echo "Missing value for --ssh-target." >&2; exit 2; }
      SSH_TARGET="$2"; shift 2 ;;
    --ssh-target=*) SSH_TARGET="${1#*=}"; shift ;;
    --owner)
      [ "$#" -ge 2 ] || { echo "Missing value for --owner." >&2; exit 2; }
      OWNER_USER="${2%%:*}"
      OWNER_GROUP="${2#*:}"
      shift 2 ;;
    --owner=*)
      val="${1#*=}"
      OWNER_USER="${val%%:*}"
      OWNER_GROUP="${val#*:}"
      shift ;;
    --expected-uid)
      [ "$#" -ge 2 ] || { echo "Missing value for --expected-uid." >&2; exit 2; }
      EXPECTED_UID="$2"; shift 2 ;;
    --expected-uid=*) EXPECTED_UID="${1#*=}"; shift ;;
    --from-stdin) FROM_STDIN=1; shift ;;
    --from-file)
      [ "$#" -ge 2 ] || { echo "Missing value for --from-file." >&2; exit 2; }
      FROM_FILE="$2"; shift 2 ;;
    --from-file=*) FROM_FILE="${1#*=}"; shift ;;
    --socket-dump)
      [ "$#" -ge 2 ] || { echo "Missing value for --socket-dump." >&2; exit 2; }
      SOCKET_DUMP="$2"; shift 2 ;;
    --socket-dump=*) SOCKET_DUMP="${1#*=}"; shift ;;
    --allow-stopped) ALLOW_STOPPED=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage; exit 2 ;;
  esac
done

DISPLAY_NUM="${DISPLAY_RAW#:}"

validate_network_and_display() {
  if [ "$LISTEN_ADDR" != "127.0.0.1" ]; then
    echo "VNC-RO FAIL-CLOSED: forbidden listen address '${LISTEN_ADDR}' (ONLY 127.0.0.1 allowed)." >&2
    exit 10
  fi
  if [[ ! "$VNC_PORT" =~ ^[0-9]+$ ]] || [ "$VNC_PORT" -lt 5900 ] || [ "$VNC_PORT" -gt 5999 ]; then
    echo "VNC-RO FAIL-CLOSED: VNC port '${VNC_PORT}' must be in 5900..5999." >&2
    exit 10
  fi
  for rp in "${RESERVED_PORTS[@]}"; do
    if [ "$VNC_PORT" = "$rp" ]; then
      echo "VNC-RO FAIL-CLOSED: port ${VNC_PORT} is reserved for production surebet-server (${RESERVED_PORTS[*]})." >&2
      exit 10
    fi
  done
  if [[ ! "$DISPLAY_NUM" =~ ^[1-9][0-9]{0,2}$ ]]; then
    echo "VNC-RO FAIL-CLOSED: invalid Xvfb display '${DISPLAY_RAW}'." >&2
    exit 10
  fi
  for rd in "${RESERVED_DISPLAYS[@]}"; do
    if [ "$DISPLAY_NUM" = "$rd" ]; then
      echo "VNC-RO FAIL-CLOSED: display :${DISPLAY_NUM} is reserved for production surebet-server (${RESERVED_DISPLAYS[*]})." >&2
      exit 10
    fi
  done
  if [[ ! "$IDLE_TIMEOUT" =~ ^[0-9]+$ ]] || [ "$IDLE_TIMEOUT" -lt 30 ] || [ "$IDLE_TIMEOUT" -gt 1800 ]; then
    echo "VNC-RO FAIL-CLOSED: idle timeout '${IDLE_TIMEOUT}' must be in 30..1800 seconds." >&2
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
    print("VNC-RO FAIL-CLOSED: missing VNC password file path", file=sys.stderr)
    raise SystemExit(11)

flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
try:
    fd = os.open(path, flags)
except OSError as exc:
    print(f"VNC-RO FAIL-CLOSED: password file '{path}' missing, symlink, or unreadable ({exc.strerror})", file=sys.stderr)
    raise SystemExit(11)

try:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        print(f"VNC-RO FAIL-CLOSED: '{path}' is not a regular file", file=sys.stderr)
        raise SystemExit(11)
    mode = stat.S_IMODE(st.st_mode)
    if mode not in (0o600, 0o400):
        print(f"VNC-RO FAIL-CLOSED: unsafe mode on '{path}': {oct(mode)} (must be 0600 or 0400)", file=sys.stderr)
        raise SystemExit(11)
    if st.st_size == 0:
        print(f"VNC-RO FAIL-CLOSED: password file '{path}' is empty", file=sys.stderr)
        raise SystemExit(11)
    if expected_uid_raw:
        if not (expected_uid_raw.isascii() and expected_uid_raw.isdigit()):
            print("VNC-RO FAIL-CLOSED: invalid --expected-uid", file=sys.stderr)
            raise SystemExit(2)
        if st.st_uid != int(expected_uid_raw):
            print(f"VNC-RO FAIL-CLOSED: owner UID {st.st_uid} != expected UID {expected_uid_raw}", file=sys.stderr)
            raise SystemExit(11)
finally:
    os.close(fd)
PYEOF
}

print_tunnel_cmd() {
  echo "Owner SSH tunnel (short form)    : ssh -N -L ${VNC_PORT}:127.0.0.1:${VNC_PORT} ${SSH_TARGET}"
  echo "Owner SSH tunnel (loopback-exact): ssh -N -L 127.0.0.1:${VNC_PORT}:127.0.0.1:${VNC_PORT} ${SSH_TARGET}"
  echo "Local VNC client URL             : vnc://127.0.0.1:${VNC_PORT}  (password required; close when finished for 0 RAM)"
}

check_bind() {
  local raw_dump=""
  if [ -n "$SOCKET_DUMP" ]; then
    if [ ! -f "$SOCKET_DUMP" ]; then
      echo "VNC-RO FAIL-CLOSED: socket dump file not found: ${SOCKET_DUMP}" >&2
      exit 12
    fi
    raw_dump="$(cat "$SOCKET_DUMP")"
  elif command -v ss >/dev/null 2>&1; then
    raw_dump="$(ss -ltnH 2>/dev/null || ss -ltn 2>/dev/null)"
  elif command -v netstat >/dev/null 2>&1; then
    raw_dump="$(netstat -ltn 2>/dev/null || netstat -anp tcp 2>/dev/null)"
  else
    echo "VNC-RO FAIL-CLOSED: neither ss nor netstat available to verify 127.0.0.1-only VNC binding." >&2
    exit 12
  fi

  local py_check_bind
  py_check_bind='
import re
import sys

target_port = sys.argv[1]
allow_stopped = sys.argv[2] == "1"
lines = sys.stdin.read().splitlines()

port_re = re.compile(rf"(?:^|\s)([^\s]+)[:.]{re.escape(target_port)}(?:\s|$)")

matched_addrs = []
for raw in lines:
    line = raw.strip()
    if not line:
        continue
    low = line.lower()
    if line.startswith(("State", "Proto", "Active")):
        continue
    if "listen" not in low:
        continue
    tokens = line.split()
    local_token = None
    for tok in tokens[:5]:
        m = re.match(rf"^(.+)[:.]{re.escape(target_port)}$", tok)
        if m:
            local_token = m.group(1)
            break
    if local_token is None:
        m2 = port_re.search(line)
        if m2:
            local_token = m2.group(1)
    if local_token is not None:
        matched_addrs.append(local_token)

if not matched_addrs:
    if allow_stopped:
        print(f"VNC-RO BIND OK: port {target_port} has no active listeners (stopped; 0 RAM)")
        raise SystemExit(0)
    print(f"VNC-RO BIND FAIL-CLOSED: no listener found on 127.0.0.1:{target_port}", file=sys.stderr)
    raise SystemExit(13)

bad = [addr for addr in matched_addrs if addr != "127.0.0.1"]
if bad:
    print(
        f"VNC-RO BIND FAIL-CLOSED: port {target_port} is bound to forbidden non-loopback address(es): {bad} (ONLY 127.0.0.1 allowed!)",
        file=sys.stderr,
    )
    raise SystemExit(14)

print(f"VNC-RO BIND OK: port {target_port} is listening strictly on 127.0.0.1 ({len(matched_addrs)} socket(s))")
'
  printf '%s\n' "$raw_dump" | "$PY" -c "$py_check_bind" "$VNC_PORT" "$ALLOW_STOPPED"
}

validate_network_and_display

case "$SUBCMD" in
  tunnel-cmd)
    print_tunnel_cmd
    exit 0
    ;;
  validate)
    validate_passwd_file
    echo "VNC-RO VALIDATE OK: listen=127.0.0.1 port=${VNC_PORT} display=:${DISPLAY_NUM} passwd_file=${PASSWD_FILE} (mode 0600/0400)"
    exit 0
    ;;
  check-bind)
    check_bind
    exit 0
    ;;
  init-passwd)
    if [ "$FROM_STDIN" = "1" ] && [ -n "$FROM_FILE" ]; then
      echo "VNC-RO FAIL-CLOSED: specify at most one of --from-stdin or --from-file." >&2
      exit 2
    fi
    if [ "$DRY_RUN" = "1" ]; then
      echo "[DRY-RUN] umask 077"
      if [ -n "$FROM_FILE" ]; then
        echo "[DRY-RUN] read secret from 0600 file '${FROM_FILE}' -> PTY/stdin to: ${X11VNC_BIN} -storepasswd ${PASSWD_FILE} (password never printed)"
      elif [ "$FROM_STDIN" = "1" ]; then
        echo "[DRY-RUN] read secret from stdin -> PTY/stdin to: ${X11VNC_BIN} -storepasswd ${PASSWD_FILE} (password never printed)"
      else
        echo "[DRY-RUN] interactive/generated secret -> PTY/stdin to: ${X11VNC_BIN} -storepasswd ${PASSWD_FILE} (password never printed to logs)"
      fi
      echo "[DRY-RUN] chown ${OWNER_USER}:${OWNER_GROUP} ${PASSWD_FILE} && chmod 0600 ${PASSWD_FILE}"
      exit 0
    fi
    if [ "$(id -u)" -ne 0 ]; then
      echo "VNC-RO FAIL-CLOSED: init-passwd (without --dry-run) requires root." >&2
      exit 1
    fi
    if [ ! -x "$X11VNC_BIN" ]; then
      echo "VNC-RO FAIL-CLOSED: x11vnc binary not executable: ${X11VNC_BIN}" >&2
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
    print("VNC-RO FAIL-CLOSED: target password file must not be a symlink", file=sys.stderr)
    raise SystemExit(11)

if from_file:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(from_file, flags)
    except OSError as exc:
        print(f"VNC-RO FAIL-CLOSED: --from-file cannot be opened or is a symlink ({exc.strerror})", file=sys.stderr)
        raise SystemExit(11)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            print("VNC-RO FAIL-CLOSED: --from-file must be a regular file", file=sys.stderr)
            raise SystemExit(11)
        if stat.S_IMODE(st.st_mode) not in (0o600, 0o400):
            print("VNC-RO FAIL-CLOSED: --from-file must have mode 0600 or 0400", file=sys.stderr)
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
    print("VNC-RO FAIL-CLOSED: pass --from-stdin or --from-file PATH (never pass passwords on CLI argv)", file=sys.stderr)
    raise SystemExit(2)

if len(pw) < 6 or any(ord(c) < 32 or ord(c) == 127 for c in pw):
    print("VNC-RO FAIL-CLOSED: VNC password must be >= 6 printable characters (classic RFB DES uses first 8 chars)", file=sys.stderr)
    raise SystemExit(11)

master_fd, slave_fd = pty.openpty()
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
        print("VNC-RO FAIL-CLOSED: x11vnc -storepasswd timed out", file=sys.stderr)
        raise SystemExit(1)
    if rc != 0:
        print(f"VNC-RO FAIL-CLOSED: x11vnc -storepasswd exited {rc}", file=sys.stderr)
        raise SystemExit(1)
finally:
    if slave_fd >= 0:
        os.close(slave_fd)
    os.close(master_fd)
PYEOF
)"
    "$PY" -c "$py_init_passwd" "$X11VNC_BIN" "$PASSWD_FILE" "$FROM_STDIN" "$FROM_FILE"
    chown "${OWNER_USER}:${OWNER_GROUP}" "$PASSWD_FILE"
    chmod 0600 "$PASSWD_FILE"
    echo "VNC-RO INIT-PASSWD OK: stored hashed VNC password in ${PASSWD_FILE} (mode 0600, owner ${OWNER_USER}:${OWNER_GROUP}; password not printed)."
    exit 0
    ;;
  start)
    validate_passwd_file
    if [ "$DRY_RUN" = "1" ]; then
      echo "[DRY-RUN] systemctl start surebet-phase-b-ro-vnc.service"
      print_tunnel_cmd
      exit 0
    fi
    if [ "$(id -u)" -ne 0 ]; then
      echo "VNC-RO FAIL-CLOSED: start (without --dry-run) requires root." >&2
      exit 1
    fi
    systemctl start surebet-phase-b-ro-vnc.service
    check_bind
    print_tunnel_cmd
    exit 0
    ;;
  stop)
    active_probes=""
    sc_bin="${PHASE_B_RO_SYSTEMCTL_BIN:-systemctl}"
    if [ -x "$sc_bin" ] || command -v "$sc_bin" >/dev/null 2>&1; then
      if sc_out="$("$sc_bin" list-units --type=service --state=activating,active,reloading,deactivating --plain --no-legend --no-pager 'surebet-phase-b-ro-probe@*.service' 2>/dev/null)"; then
        active_probes="$(printf '%s\n' "$sc_out" | awk '$1 ~ /^surebet-phase-b-ro-probe@.*\.service$/ {print $1}')"
      fi
    fi
    if [ "$DRY_RUN" = "1" ]; then
      if [ -n "$active_probes" ]; then
        echo "[DRY-RUN] Active read-only probe(s) detected: ${active_probes//$'\n'/, }"
        echo "[DRY-RUN] systemctl stop 'surebet-phase-b-ro-login@*.service' surebet-phase-b-ro-vnc.service (preserving surebet-phase-b-ro-xvfb.service for active probe; StopWhenUnneeded=yes cleans up after probe exits)"
      else
        echo "[DRY-RUN] systemctl stop 'surebet-phase-b-ro-login@*.service' surebet-phase-b-ro-vnc.service surebet-phase-b-ro-xvfb.service"
        echo "[DRY-RUN] Login Chromium + VNC + Xvfb stopped -> 0 RAM."
      fi
      exit 0
    fi
    if [ "$(id -u)" -ne 0 ]; then
      echo "VNC-RO FAIL-CLOSED: stop (without --dry-run) requires root." >&2
      exit 1
    fi
    if [ -n "$active_probes" ]; then
      echo "VNC-RO STOP: active read-only probe(s) detected (${active_probes//$'\n'/, }) — stopping login + VNC only (preserving surebet-phase-b-ro-xvfb.service; StopWhenUnneeded=yes cleans up once probe finishes)."
      "$sc_bin" stop 'surebet-phase-b-ro-login@*.service' surebet-phase-b-ro-vnc.service
    else
      "$sc_bin" stop 'surebet-phase-b-ro-login@*.service' surebet-phase-b-ro-vnc.service surebet-phase-b-ro-xvfb.service
    fi
    exit 0
    ;;
  status)
    if [ "$DRY_RUN" = "1" ]; then
      echo "[DRY-RUN] systemctl status --no-pager surebet-phase-b-ro-vnc.service surebet-phase-b-ro-xvfb.service"
      print_tunnel_cmd
      exit 0
    fi
    systemctl status --no-pager surebet-phase-b-ro-vnc.service surebet-phase-b-ro-xvfb.service || true
    print_tunnel_cmd
    exit 0
    ;;
esac
