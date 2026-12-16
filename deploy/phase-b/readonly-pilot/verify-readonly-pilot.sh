#!/usr/bin/env bash
# Offline verification suite for deploy/phase-b/readonly-pilot/ (no root, no SSH, no network).
# 1) bash -n on all *.sh scripts under readonly-pilot/
# 2) shellcheck (if installed; reports [NOT-RUN] accurately if absent)
# 3) Python AST check on bin/phaseb-ro-probe, bin/phaseb-session-probe, bin/vnc-login-profile, bin/logout-profile, bin/check-session & test_readonly_pilot.py
# 4) Systemd unit structural lint (all units under systemd/, zero [Install] sections)
# 5) Comprehensive offline static + behavioral unittest suite (test_readonly_pilot.py)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PHASE_B_PYTHON:-python3}"

echo "=== [1/5] bash -n syntax check (readonly-pilot) ==="
SHELL_FILES=()
while IFS= read -r f; do
  SHELL_FILES+=("$f")
done < <(find "$SCRIPT_DIR" -type f -name '*.sh' | LC_ALL=C sort)

if [ "${#SHELL_FILES[@]}" -eq 0 ]; then
  echo "ERROR: no .sh files found under $SCRIPT_DIR" >&2
  exit 1
fi

for f in "${SHELL_FILES[@]}"; do
  bash -n "$f"
  echo "  [PASS] bash -n ${f#"$SCRIPT_DIR"/}"
done

echo "=== [2/5] shellcheck (optional) ==="
if command -v shellcheck >/dev/null 2>&1; then
  shellcheck -S warning "${SHELL_FILES[@]}"
  echo "  [PASS] shellcheck (${#SHELL_FILES[@]} files)"
else
  echo "  [NOT-RUN] shellcheck not installed in PATH — skipped (bash -n passed on ${#SHELL_FILES[@]} files)"
fi

echo "=== [3/5] Python AST syntax check ($("$PY" --version)) ==="
PYTHONDONTWRITEBYTECODE=1 "$PY" -B - \
  "$SCRIPT_DIR/bin/phaseb-ro-probe" \
  "$SCRIPT_DIR/bin/phaseb-session-probe" \
  "$SCRIPT_DIR/bin/vnc-login-profile" \
  "$SCRIPT_DIR/bin/logout-profile" \
  "$SCRIPT_DIR/bin/check-session" \
  "$SCRIPT_DIR/test_readonly_pilot.py" <<'PYEOF'
import ast
import pathlib
import sys

for path_str in sys.argv[1:]:
    src = pathlib.Path(path_str).read_text(encoding="utf-8")
    ast.parse(src, filename=path_str)
PYEOF
echo "  [PASS] ast.parse bin/phaseb-ro-probe, bin/phaseb-session-probe, bin/vnc-login-profile, bin/logout-profile, bin/check-session & test_readonly_pilot.py"

echo "=== [4/5] systemd unit structural lint ==="
PYTHONDONTWRITEBYTECODE=1 "$PY" -B - "$SCRIPT_DIR/systemd" <<'PYEOF'
import pathlib
import sys

unit_dir = pathlib.Path(sys.argv[1])
units = sorted(unit_dir.iterdir())
assert units, f"No systemd units found in {unit_dir}"
for unit in units:
    if unit.is_dir():
        continue
    current = None
    seen_sections = set()
    for lineno, raw in enumerate(unit.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
            seen_sections.add(current)
            continue
        if current is None or "=" not in line:
            raise SystemExit(f"Systemd syntax error in {unit.name}:{lineno}: {raw!r}")
        key = line.partition("=")[0].strip()
        if key == "CPUQuota":
            raise SystemExit(f"Forbidden CPUQuota= directive in {unit.name}:{lineno} (causes cgroup v2 CPU PSI Guard STOP)")
    if "Install" in seen_sections:
        raise SystemExit(f"Forbidden [Install] section in {unit.name} (units must remain disabled/on-demand)")
    print(f"  [PASS] systemd lint {unit.name} ({', '.join(sorted(seen_sections))})")
PYEOF

echo "=== [5/5] Offline static & behavioral suite (test_readonly_pilot.py) ==="
PYTHONDONTWRITEBYTECODE=1 PHASE_B_PYTHON="$PY" "$PY" -B -m unittest -v "$SCRIPT_DIR/test_readonly_pilot.py"

echo "=== OFFLINE VERIFICATION deploy/phase-b/readonly-pilot/ PASSED ==="
