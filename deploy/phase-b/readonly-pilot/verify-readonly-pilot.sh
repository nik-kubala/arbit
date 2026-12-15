#!/usr/bin/env bash
# Offline verification suite for deploy/phase-b/readonly-pilot/ (no root, no SSH, no network).
# 1) bash -n on all *.sh scripts under readonly-pilot/
# 2) shellcheck (if installed; reports [NOT-RUN] accurately if absent)
# 3) Python py_compile on bin/phaseb-ro-probe and test_readonly_pilot.py
# 4) Comprehensive offline static + behavioral unittest suite (test_readonly_pilot.py)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PHASE_B_PYTHON:-python3}"

echo "=== [1/4] bash -n syntax check (readonly-pilot) ==="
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

echo "=== [2/4] shellcheck (optional) ==="
if command -v shellcheck >/dev/null 2>&1; then
  shellcheck -S warning "${SHELL_FILES[@]}"
  echo "  [PASS] shellcheck (${#SHELL_FILES[@]} files)"
else
  echo "  [NOT-RUN] shellcheck not installed in PATH — skipped (bash -n passed on ${#SHELL_FILES[@]} files)"
fi

echo "=== [3/4] Python AST syntax check ($("$PY" --version)) ==="
PYTHONDONTWRITEBYTECODE=1 "$PY" -B - "$SCRIPT_DIR/bin/phaseb-ro-probe" "$SCRIPT_DIR/test_readonly_pilot.py" <<'PYEOF'
import ast
import pathlib
import sys

for path_str in sys.argv[1:]:
    src = pathlib.Path(path_str).read_text(encoding="utf-8")
    ast.parse(src, filename=path_str)
PYEOF
echo "  [PASS] ast.parse bin/phaseb-ro-probe & test_readonly_pilot.py"

echo "=== [4/4] Offline static & behavioral suite (test_readonly_pilot.py) ==="
PYTHONDONTWRITEBYTECODE=1 PHASE_B_PYTHON="$PY" "$PY" -B -m unittest -v "$SCRIPT_DIR/test_readonly_pilot.py"

echo "=== OFFLINE VERIFICATION deploy/phase-b/readonly-pilot/ PASSED ==="
