"""Offline regressions for the integration skill. Does not start any collectors."""
import gzip
import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPTS = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("gate", SCRIPTS / "check_integration.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


class IntegrationGate(unittest.TestCase):
    def test_scaffold_both_transports_and_no_overwrite(self):
        for mode, base in (("native", "BaseHttpAdapter"), ("cdp", "BaseChromeAdapter")):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                books = root / "surebet/bookmakers"
                books.mkdir(parents=True)
                (books / "__init__.py").touch()
                args = [sys.executable, str(SCRIPTS / "scaffold.py"), "example", "--bookmaker", "ExampleSK",
                        "--family", "Example", "--site", "https://example.invalid", "--mode", mode]
                result = subprocess.run(args, cwd=root, capture_output=True)
                self.assertEqual(result.returncode, 0)
                pkg = books / "example"
                for module in pkg.glob("*.py"):
                    compile(module.read_text(), str(module), "exec")
                # Import the generated code against the real shared contract, with a synthetic package path.
                subprocess.run([sys.executable, "-c", """
import sys
from pathlib import Path
from surebet import bookmakers
bookmakers.__path__.insert(0, str(Path("surebet/bookmakers").resolve()))
from surebet.bookmakers.example import INFO
assert "surebet.ingestion.adapter" not in sys.modules
assert INFO.collector_mode == sys.argv[1] and not INFO.live and INFO.session is None
from surebet.bookmakers.example.adapter import ExampleAdapter
assert sys.argv[2] in {t.__name__ for t in ExampleAdapter.__mro__}
""", mode, base], cwd=root, check=True, env={"PYTHONPATH": str(SCRIPTS.parents[3])})
                self.assertTrue(all((root / "docs/bookmakers/example" / name).is_file() for name in gate.DOCS))
                (pkg / "tests.py").write_text("preserve")
                self.assertEqual(subprocess.run(args, cwd=root, capture_output=True).returncode, 1)
                self.assertEqual((pkg / "tests.py").read_text(), "preserve")

    def test_gzip_and_raw_har_are_checked_without_echoing_content(self):
        self.assertTrue(hasattr(gate, "fixture_problem"))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "recording.json.gz")
            path.write_bytes(gzip.compress(b'{"authorization": "synthetic-marker"}'))
            problem = gate.fixture_problem(path)
            self.assertTrue(problem)
            self.assertNotIn("synthetic-marker", problem)
            path.write_bytes(gzip.compress(b'{"offers": []}'))
            self.assertIsNone(gate.fixture_problem(path))
            self.assertTrue(gate.fixture_problem(path.rename(Path(tmp, "recording.har.gz"))))

    def test_empty_generator_and_stale_or_extra_evidence_are_rejected(self):
        self.assertTrue(hasattr(gate, "recordings"))
        with self.assertRaises(ValueError):
            gate.recordings(iter(()))
        table = "| Záznam | Trhy |\n|---|---|\n| A | 12 |"
        self.assertTrue(gate.evidence_matches(table, table))
        self.assertFalse(gate.evidence_matches(table, table.replace("12", "13")))
        self.assertFalse(gate.evidence_matches(table, table + "\n| old | 0 |"))

    def test_all_discovers_unimportable_packages_and_unregistered_budget(self):
        self.assertTrue(hasattr(gate, "all_keys"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for key in ("active", "broken"):
                pkg = root / "surebet/bookmakers" / key
                pkg.mkdir(parents=True)
                (pkg / "__init__.py").write_text("raise RuntimeError")
            (root / "surebet/bookmakers/unregistered").mkdir()
            (root / "surebet/bookmakers/unregistered/adapter.py").touch()
            self.assertEqual(gate.all_keys(root, {"missing", "active"}),
                             ["active", "broken", "missing", "unregistered"])


if __name__ == "__main__":
    unittest.main()
