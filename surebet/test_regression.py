import json, os, tempfile, time, unittest
from pathlib import Path
from surebet import regression as R


class RegressionTest(unittest.TestCase):
    def setUp(self):
        self.old = os.getcwd(); self.d = tempfile.mkdtemp(); os.chdir(self.d)

    def tearDown(self):
        os.chdir(self.old)

    def _state(self, now, p429, scan):
        Path("state.json").write_text(json.dumps({"updated": now, "scan_seconds": scan, "events": 10,
            "books": {"Bet365": {"age_med": 100, "quotes": 500}},
            "b365_budget": {"pulsescore_10min": {"pct429": p429, "requests": 100}}}))

    def test_versions_and_worse(self):
        t = time.time() - 7200
        for i, (c, p) in enumerate([("aaa1111", 2.0)] * 6 + [("bbb2222", 40.0)] * 6):
            Path("VERSION.json").write_text(json.dumps({"commit": c + "xyz"}))
            self._state(t + i * 300, p, 20)
            self.assertIsNotNone(R.record(0, t + i * 300))
        self.assertIsNone(R.record(0, t + 11 * 300 + 10))        # príliš skoro
        rep = R.report()
        self.assertEqual([v["commit"] for v in rep["versions"]], ["aaa1111", "bbb2222"])
        self.assertEqual(rep["baseline"], "aaa1111")
        self.assertIn("Odmietnutia 429 Bet365 (%)", rep["worse"])
        R.set_baseline("bbb2222")
        self.assertEqual(R.report()["baseline"], "bbb2222")

    def test_old_state_skipped(self):
        self._state(time.time() - 5000, 1, 1)
        self.assertIsNone(R.take_snapshot())


if __name__ == "__main__":
    unittest.main()
