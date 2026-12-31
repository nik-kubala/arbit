#!/usr/bin/env bash
# Offline verifikácia blueprintu deploy/phase-b/ (bez root, bez SSH, bez siete).
# 1) bash -n na všetkých *.sh skriptoch v deploy/phase-b/
# 2) shellcheck (ak je nainštalovaný; ak chýba, presne to nahlási bez falošného pass)
# 3) štrukturálny lint všetkých systemd jednotiek v deploy/phase-b/ (bez [Install])
# 4) Python offline statická a behaviorálna sada deploy/phase-b/test_deploy_phase_b.py
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PHASE_B_PYTHON:-python3}"

echo "=== [1/4] bash -n syntax check ==="
SHELL_FILES=()
while IFS= read -r f; do
  SHELL_FILES+=("$f")
done < <(find "$SCRIPT_DIR" -type f -name '*.sh' | LC_ALL=C sort)

if [ "${#SHELL_FILES[@]}" -eq 0 ]; then
  echo "CHYBA: v $SCRIPT_DIR sa nenašli žiadne .sh súbory." >&2
  exit 1
fi

for f in "${SHELL_FILES[@]}"; do
  bash -n "$f"
  echo "  [PASS] bash -n ${f#"$SCRIPT_DIR"/}"
done

echo "=== [2/4] shellcheck (voliteľný) ==="
if command -v shellcheck >/dev/null 2>&1; then
  shellcheck -S warning "${SHELL_FILES[@]}"
  echo "  [PASS] shellcheck (${#SHELL_FILES[@]} súborov)"
else
  echo "  [NOT-RUN] shellcheck nie je nainštalovaný v PATH — preskočené (bash -n prešlo na ${#SHELL_FILES[@]} súboroch)"
fi

echo "=== [3/4] systemd unit structural lint & broker AST check ==="
PYTHONDONTWRITEBYTECODE=1 "$PY" -B - "$SCRIPT_DIR" <<'PYEOF'
import ast
import pathlib
import sys

root = pathlib.Path(sys.argv[1])
unit_files = sorted(
    [
        *root.glob("systemd/*"),
        *root.glob("readonly-pilot/systemd/*"),
        *root.glob("pilot-broker/systemd/*"),
        *root.glob("pilot-broker/systemd/*.d/*.conf"),
    ]
)
assert unit_files, f"No systemd units found under {root}"
for unit in unit_files:
    if unit.is_dir():
        continue
    current = None
    seen = set()
    for lineno, raw in enumerate(unit.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
            seen.add(current)
            continue
        if current is None or "=" not in line:
            raise SystemExit(f"Systemd syntax error in {unit.relative_to(root)}:{lineno}: {raw!r}")
        key = line.partition("=")[0].strip()
        if key == "CPUQuota":
            raise SystemExit(f"Forbidden CPUQuota= directive in {unit.relative_to(root)}:{lineno} (causes cgroup v2 CPU PSI Guard STOP)")
    if "Install" in seen:
        raise SystemExit(f"Forbidden [Install] section in {unit.relative_to(root)}")
    print(f"  [PASS] systemd lint {unit.relative_to(root)} ({', '.join(sorted(seen))})")

for broker_script in (
    root / "pilot-broker" / "phaseb-pilot-broker",
    root / "pilot-broker" / "phaseb-session-relogin",
    root / "pilot-broker" / "phaseb-exec-broker",
    root / "pilot-broker" / "phaseb-exec-units",
    root / "pilot-broker" / "financial_preflight.py",
):
    src = broker_script.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(broker_script))
    doc_nodes = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                doc_nodes.add(id(first.value))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in doc_nodes:
            if "CPUQuota=" in node.value:
                raise SystemExit(f"Forbidden CPUQuota= literal in {broker_script.relative_to(root)}")
    print(f"  [PASS] AST & 0-CPUQuota check {broker_script.relative_to(root)}")
PYEOF

echo "=== [4/4] Offline static & behavioral suite ($("$PY" --version)) ==="
PYTHONDONTWRITEBYTECODE=1 PHASE_B_PYTHON="$PY" "$PY" -B -m unittest discover -s "$SCRIPT_DIR" -p 'test_*.py' -v
PYTHONDONTWRITEBYTECODE=1 PHASE_B_PYTHON="$PY" "$PY" -B -m unittest "$SCRIPT_DIR/pilot-broker/test_pilot_broker.py" -v

echo "=== OFFLINE VERIFIKÁCIA deploy/phase-b/ DOKONČENÁ ==="
