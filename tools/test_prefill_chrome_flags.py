"""Synthetic prefill launches: never start a browser or touch a user profile."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from tools import prefill


class PrefillChromeFlags(unittest.TestCase):
    def test_classic_guest_uses_mock_keychain_only_on_darwin(self):
        for platform in ("darwin", "linux", "win32"):
            with self.subTest(platform=platform), patch.object(sys, "platform", platform), \
                    patch.object(prefill, "executable", return_value="synthetic"), \
                    patch.object(prefill.subprocess, "Popen", side_effect=InterruptedError) as start:
                with self.assertRaises(InterruptedError), prefill._guest_browser(Mock(), "TipsportSK", []):
                    self.fail("unexpected browser")
                args = start.call_args.args[0]
                self.assertEqual(args.count("--use-mock-keychain"), int(platform == "darwin"))

    def test_private_context_has_no_mock_keychain(self):
        for platform in ("darwin", "linux", "win32"):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as root, \
                    patch.object(sys, "platform", platform), patch.object(prefill, "ROOT", Path(root) / "profiles"), \
                    patch.object(prefill, "proxy_args", return_value=[]):
                pw = Mock()
                prefill._private_context(pw, "FortunaSK", None)
                options = pw.chromium.launch_persistent_context.call_args.kwargs
                self.assertIs(options["ignore_default_args"], True)
                self.assertEqual(options["args"].count("--use-mock-keychain"), 0)


if __name__ == "__main__":
    unittest.main()
