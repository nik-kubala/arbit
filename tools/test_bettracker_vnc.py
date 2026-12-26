"""Offline contract tests for the macOS BetTracker launcher."""

import argparse
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


LAUNCHER = Path(__file__).with_name("BetTracker-VNC.command")


class BetTrackerVNCTest(unittest.TestCase):
    def launch(self, *args, ssh_status=0, open_status=0):
        self.assertTrue(LAUNCHER.is_file() and os.access(LAUNCHER, os.X_OK))
        source = LAUNCHER.read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, status in (("ssh", ssh_status), ("open", open_status)):
                # Replace both absolute binaries before executing any branch.
                binary = f"/usr/bin/{name}"
                self.assertEqual(source.count(binary), 1)
                source = source.replace(binary, f"./stub_{name}")
                stub = root / f"stub_{name}"
                stub.write_text(
                    "#!/bin/sh\n"
                    f"printf '%s\\n' {name} >> calls\n"
                    f"printf '%s\\n' \"$@\" > {name}.args\n"
                    f'printf "%s" "${{SSH_ASKPASS_REQUIRE-}}" > {name}.askpass\n'
                    "printf 'RAW_OUTPUT\\n'\n"
                    "printf 'RAW_ERROR\\n' >&2\n"
                    f"exit {status}\n",
                    encoding="utf-8",
                )
                stub.chmod(0o700)

            self.assertNotRegex(source, r"\b(?:ssh|open)\b")
            script = root / LAUNCHER.name
            script.write_text(source, encoding="utf-8")
            script.chmod(0o700)
            calls = root / "calls"
            calls.touch()
            result = subprocess.run(
                [str(script), *args], cwd=root, env={"PATH": tmp, "HOME": tmp},
                stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", timeout=5,
            )
            self.assertNotIn("RAW_", result.stdout + result.stderr)
            invocation = [
                (name, (root / f"{name}.args").read_text().splitlines())
                for name in calls.read_text().splitlines()
            ]
            if (root / "ssh.askpass").exists():
                self.assertEqual((root / "ssh.askpass").read_text(), "never")
            return result, invocation

    def test_only_fixed_private_tunnel_then_local_viewer(self):
        result, calls = self.launch()
        self.assertEqual(result.returncode, 0)
        self.assertIn("Inspector", result.stdout)
        self.assertEqual([name for name, _ in calls], ["ssh", "open"])
        self.assertEqual(calls[1][1], ["vnc://127.0.0.1:5999"])

        # Reject additional forwards, alternate targets and extra commands.
        parser = argparse.ArgumentParser(add_help=False)
        for flag in "fnTax":
            parser.add_argument("-" + flag, action="store_true", required=True)
        for flag in "SLo":
            parser.add_argument("-" + flag, action="append", required=True)
        parser.add_argument("destination", nargs="+")
        ssh = parser.parse_args(calls[0][1])
        self.assertEqual(ssh.destination, ["proxmox2", "sleep", "300"])
        self.assertEqual(ssh.S, ["none"])
        self.assertEqual(ssh.L, ["127.0.0.1:5999:127.0.0.1:5999"])
        self.assertCountEqual(ssh.o, [
            "ControlMaster=no", "ControlPersist=no", "BatchMode=yes",
            "StrictHostKeyChecking=yes", "UpdateHostKeys=no", "ExitOnForwardFailure=yes",
            "ClearAllForwardings=no", "GatewayPorts=no", "PermitLocalCommand=no",
            "ConnectTimeout=10", "ConnectionAttempts=1", "SessionType=default",
            "ServerAliveInterval=15", "ServerAliveCountMax=2",
        ])

    def test_rejects_even_empty_or_option_like_arguments_before_ssh(self):
        for arg in ("", "-g", "unexpected-input"):
            with self.subTest(arg=arg):
                result, calls = self.launch(arg)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(calls, [])
                self.assertIn("argument", result.stderr)
                self.assertNotIn("unexpected-input", result.stdout + result.stderr)

    def test_bind_or_host_failure_never_reuses_a_listener(self):
        for status in (1, 255):
            with self.subTest(status=status):
                result, calls = self.launch(ssh_status=status)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual([name for name, _ in calls], ["ssh"])
                self.assertIn("tunel", result.stderr)

    def test_viewer_failure_is_reported_without_retrying(self):
        result, calls = self.launch(open_status=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual([name for name, _ in calls], ["ssh", "open"])
        self.assertIn("VNC", result.stderr)


if __name__ == "__main__":
    unittest.main()
