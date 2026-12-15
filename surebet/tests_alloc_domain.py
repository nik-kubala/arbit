"""Regression tests for Domains 2 & 3 (execution.js, assisted.js, telegram_calc, owner_stake).

Run with: python3 -m unittest surebet.tests_alloc_domain
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from surebet import owner_stake, telegram_calc
from surebet.models import Event, Leg, Surebet

REPO_ROOT = Path(__file__).resolve().parent.parent


class AllocDomainRegressionTests(unittest.TestCase):
    def test_execution_js_node_suite(self):
        test_file = REPO_ROOT / "surebet/inspector/static/execution.node-test.mjs"
        proc = subprocess.run(
            ["node", "--test", str(test_file)],
            capture_output=True, text=True, check=False, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + "\n" + proc.stderr)

    def test_telegram_rescale_exact_profit_and_cent_floor_display(self):
        ev = Event("e1", "tennis", "L", "Home", "Away", datetime(2030, 1, 1, 18, 0, tzinfo=timezone.utc))
        # Exact break-even: 50.00 * 2.0002 = 100.01 == total_stake (100.01) -> profit_pct MUST be 0.0, not +1.42e-14
        sb_be = Surebet(ev, "h2h", 1.0, 100.0, [Leg("home", "B0", 2.0002, 50.0), Leg("away", "B1", 2.0002, 50.0)])
        rs_be = telegram_calc.rescale(sb_be, 100.01)
        self.assertEqual(rs_be.profit_pct, 0.0)
        # Sub-cent raw payout: 50.00 * 2.0001 = 100.005 -> bookmaker cent-floor payout is 100.00 (+0.00), NOT 100.01 (+0.01)
        sb_sub = Surebet(ev, "h2h", 0.01, 100.0, [Leg("home", "B0", 2.0001, 50.0), Leg("away", "B1", 2.0001, 50.0)])
        txt = telegram_calc.stakes_text({"best": sb_sub}, 100.0)
        self.assertIn("Výplata 100.00 € · zisk +0.00 €", txt)
        # make_parts preserves multi-market tail summary when len(group) > 4
        sbs = [Surebet(ev, "h2h", 1.0 + i, 100.0, [Leg("home", "B0", 2.1, 50.0), Leg("away", "B1", 2.1, 50.0)]) for i in range(6)]
        parts = telegram_calc.make_parts(sbs[0], sbs, tail=True)
        self.assertTrue(parts["tail"].startswith("\n   … "), parts["tail"])

    def test_owner_stake_rejects_subcent_values(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "stake.json"
            with patch.dict(os.environ, SUREBET_OWNER_STAKE_FILE=str(p)):
                for subcent in (25.555, 10.001, 100.999):
                    with self.assertRaises(ValueError):
                        owner_stake.total_stake(subcent)
                self.assertEqual(owner_stake.total_stake(25.99), 25.99)

    def test_assisted_js_ordered_handles_missing_bookmaker(self):
        script = (
            "const fs = require('fs');"
            f"new Function(fs.readFileSync({str(REPO_ROOT / 'surebet/inspector/static/assisted.js')!r}, 'utf8'))();"
            "const res = globalThis.Assisted.ordered([{}, {}]);"
            "if (res.length !== 2 || res[0].order !== 1 || res[1].order !== 2) process.exit(2);"
        )
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=False, timeout=15)
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + "\n" + proc.stderr)


if __name__ == "__main__":
    unittest.main()
