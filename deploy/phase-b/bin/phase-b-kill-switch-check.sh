#!/usr/bin/env bash
# Viacnásobná fail-closed kontrola master kill-switchu a rezervy 8 GiB Guard STOP pre Surebet Phase B.
#
# Predvolený režim je --mode=live (bez explicitného viacnásobného ozbrojenia vždy odmietne spustenie!).
# Režim --mode=dry-run overí, že PHASE_B_LIVE_EXECUTION=0 a povolí offline diagnostiku.
#
# Podmienky pre povolenie --mode=live (VŠETKY musia platiť naraz):
# 1. PHASE_B_LIVE_EXECUTION=1 (a PHASE_B_EXECUTION_MODE, ak je nastavené, musí byť 'live').
# 2. Súbor kill-switchu (/etc/surebet-phase-b/kill-switch/live-armed) existuje, nie je symlink ani FIFO,
#    vlastní ho root (uid 0) v root-owned adresári bez g+w/o+w, má práva 0400/0600/0440/0640
#    a obsahuje PHASE_B_ARMED=1, ARMED_BY=..., ARMED_REASON=... a EXPIRES_AT_EPOCH > teraz.
# 3. Hardvérový sentinel (/run/surebet-phase-b-hw/hw-killswitch-present) existuje v samostatnom
#    root-owned adresári (oddelenom od RuntimeDirectory=surebet-phase-b) s prísnymi právami
#    a obsahom HW_SENTINEL_PRESENT=1. Výnimka nie je prípustná.
# 4. MemAvailable z /proc/meminfo (jednotka kB) >= 12 GiB (8 GiB prah Guard STOP na proxmox2 + 4 GiB strop Phase B).
set -euo pipefail

PY="${PHASE_B_PYTHON:-python3}"
MODE="live"
ARM_FILE="${PHASE_B_KILL_SWITCH_FILE:-/etc/surebet-phase-b/kill-switch/live-armed}"
HW_SENTINEL="${PHASE_B_HW_SENTINEL_PATH:-/run/surebet-phase-b-hw/hw-killswitch-present}"
MEMINFO_PATH="/proc/meminfo"
ARM_FILE_EXPLICIT="0"
TEST_EXPECTED_UID=""

usage() {
  cat >&2 <<'EOF'
Použitie: phase-b-kill-switch-check.sh [--mode live|dry-run|status] [--arm-file PATH] [--hw-sentinel PATH] [--meminfo PATH]
  --mode=live            Predvolené: vyžaduje úplné viacnásobné ozbrojenie + 12 GiB MemAvailable (inak fail-closed).
  --mode=dry-run         Povolí offline beh iba keď PHASE_B_LIVE_EXECUTION=0 (alebo nenastavené).
  --mode=status          Vypíše diagnostický stav všetkých faktorov bez chyby pri odzbrojenom stave.
  --arm-file PATH        Cesta k arm súboru kill-switchu.
  --hw-sentinel PATH     Cesta k hardvérovému sentinelu (USB token / udev marker v /run/surebet-phase-b-hw).
  --meminfo PATH         Cesta k /proc/meminfo (pre offline testy).
  --test-expected-uid ID Iba pre offline testy spolu s --arm-file (nikdy z env premenných).
  -h, --help             Zobrazí túto nápovedu.
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --mode)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --mode." >&2; exit 2; }
      MODE="$2"; shift 2 ;;
    --mode=*)
      MODE="${1#*=}"; shift ;;
    --arm-file)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --arm-file." >&2; exit 2; }
      ARM_FILE="$2"; ARM_FILE_EXPLICIT="1"; shift 2 ;;
    --arm-file=*)
      ARM_FILE="${1#*=}"; ARM_FILE_EXPLICIT="1"; shift ;;
    --hw-sentinel)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --hw-sentinel." >&2; exit 2; }
      HW_SENTINEL="$2"; shift 2 ;;
    --hw-sentinel=*)
      HW_SENTINEL="${1#*=}"; shift ;;
    --meminfo)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --meminfo." >&2; exit 2; }
      MEMINFO_PATH="$2"; shift 2 ;;
    --meminfo=*)
      MEMINFO_PATH="${1#*=}"; shift ;;
    --test-expected-uid)
      [ "$#" -ge 2 ] || { echo "Chýba hodnota pre --test-expected-uid." >&2; exit 2; }
      TEST_EXPECTED_UID="$2"; shift 2 ;;
    --test-expected-uid=*)
      TEST_EXPECTED_UID="${1#*=}"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Neznámy argument." >&2; usage; exit 2 ;;
  esac
done

case "$MODE" in
  live|dry-run|status) ;;
  *) echo "Neplatný režim --mode (povolené: live, dry-run, status)." >&2; exit 2 ;;
esac

if [ -n "$TEST_EXPECTED_UID" ] && [ "$ARM_FILE_EXPLICIT" != "1" ]; then
  echo "KILL-SWITCH FAIL-CLOSED: --test-expected-uid vyžaduje explicitný --arm-file (iba pre offline testy)." >&2
  exit 2
fi

exec "$PY" -IB - "$MODE" "$ARM_FILE" "$HW_SENTINEL" "$MEMINFO_PATH" "$TEST_EXPECTED_UID" <<'PYEOF'
import os
import stat
import sys
import time

mode, arm_file, hw_sentinel, meminfo_path, test_uid_raw = sys.argv[1:6]

GUARD_STOP_GIB = 8
PHASE_B_HEADROOM_GIB = 4
HARD_MIN_GIB = GUARD_STOP_GIB + PHASE_B_HEADROOM_GIB  # 12 GiB
MAX_ARM_BYTES = 16384
MAX_HW_BYTES = 4096
MAX_MEMINFO_BYTES = 65536
ALLOWED_FILE_MODES = frozenset({0o400, 0o600, 0o440, 0o640})


def is_ascii_uint(val: str) -> bool:
    return 0 < len(val) <= 20 and val.isascii() and val.isdigit()


if test_uid_raw:
    if not is_ascii_uint(test_uid_raw):
        print("KILL-SWITCH FAIL-CLOSED: neplatné --test-expected-uid", file=sys.stderr)
        raise SystemExit(2)
    expected_uid = int(test_uid_raw)
    print("[TEST-OVERRIDE] kontrola vlastníka v izolácii", file=sys.stderr)
else:
    expected_uid = 0

live_env = os.environ.get("PHASE_B_LIVE_EXECUTION", "0")
exec_mode_env = os.environ.get("PHASE_B_EXECUTION_MODE")
require_hw_raw = os.environ.get("PHASE_B_REQUIRE_HW_SENTINEL", "1")
min_mem_raw = os.environ.get("PHASE_B_MIN_MEM_AVAILABLE_GIB", str(HARD_MIN_GIB))


def parse_kv(text: str) -> tuple[dict[str, str], list[str]]:
    kv: dict[str, str] = {}
    errs: list[str] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            errs.append(f"neplatný riadok {lineno}")
            continue
        k, _, v = line.partition("=")
        if raw != line or k != k.strip() or v != v.strip():
            errs.append(f"nejednoznačný riadok {lineno}")
        if k in kv:
            errs.append(f"duplicitný kľúč na riadku {lineno}")
            continue
        kv[k] = v
    return kv, errs


def check_parent_dir(path: str, label: str) -> list[str]:
    parent = os.path.dirname(os.path.abspath(path))
    try:
        st = os.lstat(parent)
    except OSError:
        return [f"{label}: rodičovský adresár nedostupný"]
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return [f"{label}: rodič nie je priamy adresár"]
    errs: list[str] = []
    if st.st_uid != expected_uid:
        errs.append(f"{label}: rodičovský adresár má nesprávneho vlastníka, vyžadované UID {expected_uid}")
    dmode = stat.S_IMODE(st.st_mode)
    if dmode & 0o022:
        errs.append(
            f"{label}: rodičovský adresár je group/world-writable ({oct(dmode)}; zakázané g+w a o+w)"
        )
    return errs


def check_arm_file(path: str) -> tuple[dict[str, str], list[str]]:
    errs: list[str] = []
    kv: dict[str, str] = {}
    if not path:
        return kv, ["arm súbor: prázdna cesta"]
    errs.extend(check_parent_dir(path, "arm súbor"))
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return kv, errs + ["arm súbor neexistuje, je symlink alebo sa nedá otvoriť"]
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return kv, errs + ["arm súbor nie je samostatný obyčajný súbor"]
        if st.st_uid != expected_uid:
            errs.append(f"arm súbor: vyžadované UID {expected_uid}")
        fmode = stat.S_IMODE(st.st_mode)
        if fmode not in ALLOWED_FILE_MODES:
            errs.append(f"nebezpečné práva arm súboru: {oct(fmode)} (povolené: 0400, 0600, 0440, 0640)")
        if st.st_size == 0 or st.st_size > MAX_ARM_BYTES:
            errs.append(f"neplatná veľkosť arm súboru ({st.st_size} B)")
        with os.fdopen(fd, "rb") as f:
            fd = -1
            raw = f.read(MAX_ARM_BYTES + 1)
        if len(raw) == 0 or len(raw) > MAX_ARM_BYTES:
            errs.append(f"arm súbor prekročil povolenú veľkosť ({len(raw)} B, max {MAX_ARM_BYTES} B)")
            return kv, errs
    finally:
        if fd >= 0:
            os.close(fd)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return kv, errs + ["arm súbor nie je platné UTF-8"]
    kv, parse_errs = parse_kv(text)
    errs.extend(f"arm súbor: {e}" for e in parse_errs)
    if kv.get("PHASE_B_ARMED") != "1":
        errs.append("arm súbor neobsahuje PHASE_B_ARMED=1")
    if not kv.get("ARMED_BY"):
        errs.append("arm súbor neobsahuje neprázdne ARMED_BY")
    if not kv.get("ARMED_REASON"):
        errs.append("arm súbor neobsahuje neprázdne ARMED_REASON")
    if set(kv) != {"PHASE_B_ARMED", "ARMED_BY", "ARMED_REASON", "EXPIRES_AT_EPOCH"}:
        errs.append("arm súbor: neúplné alebo neznáme polia")
    if not is_ascii_uint(kv.get("EXPIRES_AT_EPOCH", "")):
        errs.append("arm súbor: neplatný formát EXPIRES_AT_EPOCH")
    return kv, errs


def check_hw_sentinel(path: str) -> list[str]:
    if require_hw_raw != "1":
        return ["PHASE_B_REQUIRE_HW_SENTINEL musí byť 1"]
    if not path:
        return ["hardvérový sentinel: prázdna cesta"]
    errs = check_parent_dir(path, "hardvérový sentinel")
    # Najprv lstat len pre detekciu symlinku alebo blokového/znakového zariadenia (ktoré neotvárame).
    try:
        lst = os.lstat(path)
    except OSError:
        return errs + ["hardvérový sentinel chýba"]
    if stat.S_ISLNK(lst.st_mode):
        return errs + ["hardvérový sentinel nesmie byť symlink"]
    if stat.S_ISCHR(lst.st_mode) or stat.S_ISBLK(lst.st_mode):
        if lst.st_uid != expected_uid:
            errs.append(f"hardvérový sentinel: vyžadované UID {expected_uid}")
        dmode = stat.S_IMODE(lst.st_mode)
        if dmode & 0o027:
            errs.append(f"nebezpečné práva hardvérového sentinelu: {oct(dmode)} (zakázané g+w alebo o+rwx)")
        return errs

    # Pre obyčajný súbor jediné otvorenie s O_NOFOLLOW|O_NONBLOCK + fstat(fd) bez TOCTOU.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return errs + ["hardvérový sentinel sa nedá otvoriť"]
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return errs + ["hardvérový sentinel musí byť samostatný obyčajný súbor alebo zariadenie"]
        if st.st_uid != expected_uid:
            errs.append(f"hardvérový sentinel: vyžadované UID {expected_uid}")
        fmode = stat.S_IMODE(st.st_mode)
        if fmode & 0o027:
            errs.append(f"nebezpečné práva hardvérového sentinelu: {oct(fmode)} (zakázané g+w alebo o+rwx)")
        if st.st_size == 0 or st.st_size > MAX_HW_BYTES:
            errs.append(f"neplatná veľkosť hardvérového sentinelu ({st.st_size} B, max {MAX_HW_BYTES} B)")
        with os.fdopen(fd, "rb") as f:
            fd = -1
            raw = f.read(MAX_HW_BYTES + 1)
        if len(raw) == 0 or len(raw) > MAX_HW_BYTES:
            errs.append(f"hardvérový sentinel prekročil povolenú veľkosť ({len(raw)} B, max {MAX_HW_BYTES} B)")
            return errs
    finally:
        if fd >= 0:
            os.close(fd)
    try:
        data = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return errs + ["hardvérový sentinel nie je platné UTF-8"]
    kv, parse_errs = parse_kv(data)
    errs.extend(f"hardvérový sentinel: {e}" for e in parse_errs)
    if kv != {"HW_SENTINEL_PRESENT": "1"}:
        errs.append("hardvérový sentinel neobsahuje HW_SENTINEL_PRESENT=1")
    return errs


def check_memavailable(path: str) -> tuple[float | None, list[str]]:
    errs: list[str] = []
    if not is_ascii_uint(min_mem_raw):
        return None, ["neplatné PHASE_B_MIN_MEM_AVAILABLE_GIB"]
    min_gib = int(min_mem_raw)
    if min_gib < HARD_MIN_GIB:
        return None, [
            f"PHASE_B_MIN_MEM_AVAILABLE_GIB={min_gib} pod tvrdým minimom {HARD_MIN_GIB} GiB "
            f"({GUARD_STOP_GIB} GiB Guard STOP + {PHASE_B_HEADROOM_GIB} GiB Phase B)"
        ]
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError:
        return None, ["nedá sa prečítať meminfo (chýbajúca metrika je STOP)"]
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, ["meminfo nie je obyčajný súbor (chýbajúca metrika je STOP)"]
        with os.fdopen(fd, "rb") as f:
            fd = -1
            raw = f.read(MAX_MEMINFO_BYTES + 1)
        if len(raw) > MAX_MEMINFO_BYTES:
            return None, [f"meminfo prekračuje limit {MAX_MEMINFO_BYTES} B"]
        content = raw.decode("utf-8", errors="strict")
    except (OSError, UnicodeDecodeError):
        return None, ["nedá sa prečítať meminfo (chýbajúca metrika je STOP)"]
    finally:
        if fd >= 0:
            os.close(fd)

    avail_values: list[int] = []
    for line in content.splitlines():
        if line.lstrip().startswith("MemAvailable"):
            parts = line.split()
            if len(parts) != 3 or parts[0] != "MemAvailable:" or not is_ascii_uint(parts[1]) or parts[2] != "kB":
                return None, [
                    "neplatný formát riadku MemAvailable (vyžadované '<ASCII-int> kB'; chýbajúca metrika je STOP)"
                ]
            avail_values.append(int(parts[1]))
    if len(avail_values) != 1:
        return None, [f"chýba jednoznačný riadok MemAvailable: (nájdené: {len(avail_values)})"]
    avail_kib = avail_values[0]
    avail_gib = avail_kib / (1024.0 * 1024.0)
    required_kib = min_gib * 1024 * 1024
    if avail_kib < required_kib:
        errs.append(
            f"MemAvailable {avail_gib:.2f} GiB < požadované {min_gib} GiB "
            f"({GUARD_STOP_GIB} GiB Guard STOP + {PHASE_B_HEADROOM_GIB} GiB Phase B rezerva)"
        )
    return avail_gib, errs


if mode == "dry-run":
    if live_env != "0":
        print(
            "KILL-SWITCH FAIL-CLOSED: --mode=dry-run vyžaduje PHASE_B_LIVE_EXECUTION=0",
            file=sys.stderr,
        )
        raise SystemExit(11)
    if exec_mode_env not in (None, "dry-run"):
        print(
            "KILL-SWITCH FAIL-CLOSED: nesúlad PHASE_B_EXECUTION_MODE",
            file=sys.stderr,
        )
        raise SystemExit(11)
    print("KILL-SWITCH DRY-RUN OK: PHASE_B_LIVE_EXECUTION=0 (live exekúcia je natvrdo VYPNUTÁ)")
    raise SystemExit(0)

reasons: list[str] = []
if live_env != "1":
    reasons.append("PHASE_B_LIVE_EXECUTION (vyžadované 1)")
if exec_mode_env not in (None, "live"):
    reasons.append("PHASE_B_EXECUTION_MODE (vyžadované 'live')")
if os.environ.get("PHASE_B_KILL_SWITCH", "0") != "0":
    reasons.append("STOP: PHASE_B_KILL_SWITCH")

arm_kv, arm_errs = check_arm_file(arm_file)
reasons.extend(arm_errs)
reasons.extend(check_hw_sentinel(hw_sentinel))
avail_gib, mem_errs = check_memavailable(meminfo_path)
reasons.extend(mem_errs)
if not arm_errs and int(arm_kv["EXPIRES_AT_EPOCH"]) <= time.time():
    reasons.append("arm súbor vypršal")

mem_str = f"{avail_gib:.2f}GiB" if avail_gib is not None else "UNKNOWN"

if mode == "status":
    allowed = 1 if not reasons else 0
    print(
        f"KILL-SWITCH STATUS: LIVE_ALLOWED={allowed} PHASE_B_LIVE_EXECUTION={int(live_env == '1')} "
        f"MEM_AVAILABLE={mem_str} FAILURES={len(reasons)}"
    )
    for r in reasons:
        print(f"  - {r}")
    raise SystemExit(0)

if reasons:
    print("KILL-SWITCH DENIED (fail-closed — live exekúcia BLOKOVANÁ):", file=sys.stderr)
    for r in reasons:
        print(f"  - {r}", file=sys.stderr)
    raise SystemExit(10)

print(
    "KILL-SWITCH LIVE ARMED OK: "
    f"mem_available={mem_str} (min={min_mem_raw}GiB)"
)
PYEOF
