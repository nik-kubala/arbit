import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from . import backtest_runner as br


class BacktestRunnerTests(unittest.TestCase):
    def test_branch_validation(self):
        self.assertTrue(br.start("../etc"))
        self.assertTrue(br.start("a;rm -rf /"))

    def test_run_with_local_code(self):
        here = Path(__file__).resolve().parent
        tmp = Path(tempfile.mkdtemp())
        cwd = os.getcwd()
        os.chdir(tmp)
        try:
            (tmp / "tap" / "melbet").mkdir(parents=True)
            import gzip
            from datetime import datetime, timedelta, timezone
            st = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
            def rnd(book, side, odds):
                return {"book": book, "name": book.title(), "at": time.time(), "full": True, "pages": [["soccer", 1, {
                    "events": [{"eventId": book, "home": "Run FC", "away": "Branch United", "live": False, "startTime": st,
                                "markets": [{"canonicalMarket": "OVER_UNDER", "period": "FULL_TIME", "selections": [
                                    {"canonicalOutcome": side, "line": 2.5, "odds": odds}]}]}]}]]}
            (tmp / "tap" / "thunderpick").mkdir(parents=True)
            for book, side, odds in (("melbet", "OVER", 2.2), ("thunderpick", "UNDER", 2.05)):
                with gzip.open(tmp / "tap" / book / "20260101-000000.json.gz", "wt") as fh:
                    json.dump(rnd(book, side, odds), fh)
            def fake_download(branch, dest):
                dest.mkdir(parents=True, exist_ok=True)
                shutil.copytree(here, dest / "surebet", ignore=shutil.ignore_patterns("__pycache__"), dirs_exist_ok=True)
                return "abc1234"
            orig = br._download
            br._download = fake_download
            try:
                self.assertIsNone(br.start("test/vetva", 3, 15, 0))
                for _ in range(300):
                    r = br.results()
                    if r and r[0]["state"] != "running":
                        break
                    time.sleep(0.2)
            finally:
                br._download = orig
            r = br.results()[0]
            self.assertEqual(r["state"], "done", r.get("text"))
            self.assertIn("Melbet + Thunderpick", r["text"])
        finally:
            os.chdir(cwd)


if __name__ == "__main__":
    unittest.main()
