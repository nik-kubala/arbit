#!/usr/bin/env bash
# Offline verifikácia blueprintu deploy/phase-b/ (bez root, bez SSH, bez siete).
# 1) bash -n na všetkých *.sh skriptoch v deploy/phase-b/
# 2) shellcheck (ak je nainštalovaný; ak chýba, presne to nahlási bez falošného pass)
# 3) Python offline statická a behaviorálna sada deploy/phase-b/test_deploy_phase_b.py
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PHASE_B_PYTHON:-python3}"

echo "=== [1/3] bash -n syntax check ==="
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

echo "=== [2/3] shellcheck (voliteľný) ==="
if command -v shellcheck >/dev/null 2>&1; then
  shellcheck -S warning "${SHELL_FILES[@]}"
  echo "  [PASS] shellcheck (${#SHELL_FILES[@]} súborov)"
else
  echo "  [NOT-RUN] shellcheck nie je nainštalovaný v PATH — preskočené (bash -n prešlo na ${#SHELL_FILES[@]} súboroch)"
fi

echo "=== [3/3] Offline static & behavioral suite ($("$PY" --version)) ==="
PYTHONDONTWRITEBYTECODE=1 PHASE_B_PYTHON="$PY" "$PY" -B -m unittest discover -s "$SCRIPT_DIR" -p 'test_*.py' -v

echo "=== OFFLINE VERIFIKÁCIA deploy/phase-b/ DOKONČENÁ ==="
