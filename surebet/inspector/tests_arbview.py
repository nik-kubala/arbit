"""Behaviorálne testy karty Arbitráž: deterministický DOM test (Node VM) v balíku.

Browser smoke (Chrome for Testing) je EXPLICITNÝ opt-in, nikdy súčasť generického
`python -m surebet.tests`: `python -m surebet.inspector.test_arbview_browser_smoke --out-dir <externý adresár>`.
Dôkaz ide mimo balíka (napr. ~/Projekty/surebet-scanner-evidence/arb-integration-20261208/).
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def run() -> None:
    for name in ("test_arbview_dom.mjs", "test_arbview_histfeed_dom.mjs"):
        r = subprocess.run(["node", str(HERE / name)], capture_output=True, text=True, timeout=120)
        print(r.stdout, end="")
        if r.returncode != 0:
            print(r.stderr, file=sys.stderr)
            raise AssertionError(f"{name} zlyhal (rc={r.returncode})")
    print("arbview: OK")


if __name__ == "__main__":
    run()
