"""Exec activation: isolated files, local socketpairs and a recording systemctl."""
from __future__ import annotations

import fcntl
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parent / "pilot-broker"
GUARD = "surebet-server-collection-guard.service"
SOCKET = "surebet-phase-b-exec-broker.socket"
SERVICE = "surebet-phase-b-exec-broker.service"
HOOK = Path(GUARD + ".d/60-phase-b-exec.conf")


def load(name):
    loader = importlib.machinery.SourceFileLoader(name, str(ROOT / name))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class ExecAdmission(unittest.TestCase):
    def test_local_client_roundtrip_then_guard_loss_closes_listener(self):
        broker = load("phaseb-exec-broker")
        with (tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True),
              patch.object(broker.signal, "signal")):
            path = str(Path(tmp) / "exec.sock")
            active = Path(tmp) / "active"
            active.mkdir()
            listener = broker._acquire_listen_socket(path)
            self.addCleanup(listener.close)
            handler = Mock()
            handler.handle.return_value = {"ok": True}
            replies = []

            def client():
                try:
                    with socket.socket(socket.AF_UNIX) as conn:
                        conn.settimeout(3)
                        conn.connect(path)
                        conn.sendall(b'{"op":"health"}\n')
                        replies.append(conn.recv(128))
                finally:
                    active.rmdir()

            worker = threading.Thread(target=client)
            worker.start()
            self.assertEqual(broker.serve_forever(listener, handler, {os.geteuid()}, guard=active), 0)
            worker.join(timeout=4)
            self.assertEqual(replies, [b'{"ok": true}\n'])
            handler.handle.assert_called_once_with({"op": "health"})
            with socket.socket(socket.AF_UNIX) as retry, self.assertRaises(OSError):
                retry.connect(path)

    def test_bad_activation_does_not_fall_back_to_manual_bind(self):
        broker = load("phaseb-exec-broker")
        with (patch.dict(os.environ, {"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": "0"}, clear=True),
              tempfile.TemporaryDirectory() as tmp):
            path = Path(tmp) / "offline.sock"
            with self.assertRaises(RuntimeError):
                broker._acquire_listen_socket(str(path))
            self.assertFalse(path.exists())

    def test_manual_bind_cannot_replace_the_managed_listener(self):
        broker = load("phaseb-exec-broker")
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            directory = Path(tmp) / "managed"
            directory.mkdir()
            alias = Path(tmp) / "alias"
            alias.symlink_to(directory, target_is_directory=True)
            broker.MANAGED_SOCKET = directory / "exec-broker.sock"
            with self.assertRaises(RuntimeError):
                broker._acquire_listen_socket(str(alias / "exec-broker.sock"))
            self.assertFalse(broker.MANAGED_SOCKET.exists())

    def test_guard_death_between_read_and_dispatch_rejects_work(self):
        broker = load("phaseb-exec-broker")
        handler = Mock()
        with tempfile.TemporaryDirectory() as tmp:
            active = Path(tmp) / "active"
            active.mkdir()
            listener = Mock()
            client, peer = socket.socketpair()
            self.addCleanup(peer.close)
            self.addCleanup(client.close)
            listener.accept.side_effect = [(client, None), socket.timeout(), AssertionError("accepted again")]
            read = broker._recv_json_line

            def receive(conn):
                result = read(conn)
                active.rmdir()
                return result

            # Run the real worker synchronously at the admission boundary.
            with (patch.object(broker, "_check_peer_cred", return_value=(True, "")),
                  patch.object(broker, "_recv_json_line", side_effect=receive) as recv,
                  patch.object(broker.signal, "signal"),
                  patch.object(broker, "ThreadPoolExecutor") as pool):
                pool.return_value.submit.side_effect = lambda fn, *args: fn(*args)
                peer.sendall(b'{"op":"health"}\n')
                self.assertEqual(broker.serve_forever(listener, handler, set(), guard=active), 0)
                recv.assert_called_once()
            handler.handle.assert_not_called()
            listener.accept.assert_called_once()
            listener.close.assert_called_once()
            handler.cleanup_all.assert_called_once()

    def test_systemd_requires_guard_even_when_live_off_and_manual_socket_still_works(self):
        broker = load("phaseb-exec-broker")
        with (patch.object(broker, "ExecBrokerHandler"), patch.object(broker, "_resolve_allowed_uids"),
              patch.object(broker, "_acquire_listen_socket"), patch.object(broker, "serve_forever", return_value=0) as serve,
              patch.dict(os.environ, {"PHASE_B_LIVE_EXECUTION": "0"}, clear=True)):
            self.assertEqual(broker.main(["--socket", "offline.sock"]), 0)
            self.assertIsNone(serve.call_args.kwargs.get("guard"))
            os.environ.update(LISTEN_PID=str(os.getpid()), LISTEN_FDS="1")
            self.assertEqual(broker.main([]), 0)
            self.assertEqual(serve.call_args.kwargs.get("guard"), Path("/run/surebet-phase-b-exec-guard/active"))

    def test_no_guard_never_accepts(self):
        broker = load("phaseb-exec-broker")
        listener = Mock()
        listener.accept.side_effect = AssertionError("accepted without guard")
        with tempfile.TemporaryDirectory() as tmp, patch.object(broker.signal, "signal"):
            self.assertEqual(broker.serve_forever(listener, Mock(), set(), guard=Path(tmp) / "absent"), 0)
        listener.accept.assert_not_called()
        listener.close.assert_called_once()


class ExecUnits(unittest.TestCase):
    def setUp(self):
        self.ops = load("phaseb-exec-units")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.units = self.ops.UNITS = base / "units"
        self.units.mkdir()
        self.approval = self.ops.APPROVAL = base / "approval"
        self.active = self.ops.ACTIVE = base / "active"
        self.ops.LOCK = base / "lock"
        self.ops.BROKER = base / "phaseb-exec-broker"
        shutil.copyfile(ROOT / "phaseb-exec-broker", self.ops.BROKER)
        self.commands = []
        self.states = {GUARD: "inactive"}
        self.load_states = {}
        self.drift = ""

        def ctl(*args):
            self.commands.append(args)
            if args[0] == "show":
                if "LoadState" in args:
                    if args[-1] in self.load_states:
                        return self.load_states[args[-1]]
                    return "loaded" if args[-1] in self.states or (self.units / args[-1]).exists() else "not-found"
                if "ActiveState" in args:
                    return self.states.get(args[-1], "inactive")
                if "NeedDaemonReload" in args:
                    return "no"
                if "DropInPaths" in args:
                    return str(self.units / HOOK) if args[-1] == GUARD else self.drift
                if "StopPropagatedFrom" in args or "Requisite" in args:
                    return GUARD
                raise AssertionError(args)
            if args[0] == "start":
                self.assertEqual(args, ("start", SOCKET))
                self.states[SOCKET] = "active"
            if args[0] == "stop":
                for name in args[1:]:
                    self.states[name] = "inactive"
            return ""

        self.ops.ctl = ctl
        root = patch.object(self.ops.os, "geteuid", return_value=0)
        root.start()
        self.addCleanup(root.stop)

    def apply(self, action):
        self.ops.main([action, "--apply"])

    def test_install_never_arms_and_rollback_quarantines_even_with_old_client(self):
        self.ops.main(["install"])
        self.assertEqual(self.commands, [])
        self.assertFalse(list(self.units.iterdir()))
        self.apply("install")
        for path in (SOCKET, SERVICE, HOOK):
            self.assertEqual((self.units / path).read_bytes(), (ROOT / "systemd" / path).read_bytes())
        self.assertIn(("daemon-reload",), self.commands)
        self.states.update({SOCKET: "active", SERVICE: "active"})
        self.apply("rollback")
        self.assertIn(("stop", SOCKET, SERVICE), self.commands)
        self.assertFalse((self.units / HOOK).exists())
        for name in (SOCKET, SERVICE):
            self.assertEqual(os.readlink(self.units / name), "/dev/null")
        self.assertFalse(any(c[0] in ("start", "restart", "enable", "reset-failed") for c in self.commands))

    def test_recovery_requires_current_units_active_guard_and_approval(self):
        self.apply("install")
        self.approval.touch()
        self.active.mkdir()
        for state in (None, "inactive", "failed", "activating", "deactivating"):
            with self.subTest(state=state), self.assertRaises(SystemExit):
                if state is None:
                    del self.states[GUARD]
                else:
                    self.states[GUARD] = state
                self.apply("start")
        self.states[GUARD] = "active"
        self.approval.unlink()
        with self.assertRaises(SystemExit):
            self.apply("start")
        self.approval.touch()
        self.active.rmdir()
        with self.assertRaises(SystemExit):
            self.apply("start")
        self.active.mkdir()
        hook = self.units / HOOK
        hook.unlink()
        with self.assertRaises(SystemExit):
            self.apply("start")
        self.assertFalse(any(c[0] in ("start", "reset-failed") for c in self.commands))
        shutil.copyfile(ROOT / "systemd" / HOOK, hook)
        self.states[SOCKET] = "failed"
        self.apply("start")
        self.assertIn(("reset-failed", SOCKET), self.commands)
        self.assertNotIn(("reset-failed", GUARD), self.commands)
        self.assertIn(("start", SOCKET), self.commands)
        self.assertTrue(self.approval.is_file())
        self.assertEqual(self.states[GUARD], "active")

    def test_stop_does_not_need_guard_or_change_approval(self):
        self.approval.touch()
        self.states = {SOCKET: "active", SERVICE: "active"}
        self.apply("stop")
        self.assertEqual(self.states, {SOCKET: "inactive", SERVICE: "inactive"})
        self.assertTrue(self.approval.exists())

    def test_mask_or_missing_fragment_does_not_hide_running_units(self):
        for action in ("stop", "install", "rollback"):
            for socket_state, service_state in (("masked", "not-found"), ("not-found", "masked")):
                with self.subTest(action=action, socket=socket_state):
                    self.load_states = {SOCKET: socket_state, SERVICE: service_state}
                    self.states.update({SOCKET: "active", SERVICE: "active"})
                    self.apply(action)
                    self.assertEqual((self.states[SOCKET], self.states[SERVICE]), ("inactive", "inactive"))

    def test_unconfirmed_stop_prevents_success_and_unit_replacement(self):
        original = self.ops.ctl

        def stuck(*args):
            if args[0] != "stop":
                return original(*args)

        self.ops.ctl = stuck
        for action in ("stop", "install", "rollback"):
            for unit, state in ((SOCKET, "active"), (SERVICE, "deactivating"), (SOCKET, ""), (SERVICE, "unknown")):
                with self.subTest(action=action, unit=unit, state=state):
                    self.states = {GUARD: "inactive", unit: state}
                    with self.assertRaisesRegex(SystemExit, "STOP"):
                        self.apply(action)
                    self.assertFalse(list(self.units.iterdir()))
                    self.assertNotIn(("daemon-reload",), self.commands)

    def test_reload_must_leave_both_units_inactive(self):
        original = self.ops.ctl

        def reload(*args):
            result = original(*args)
            if args == ("daemon-reload",):
                self.states[SERVICE] = "activating"
            return result

        self.ops.ctl = reload
        for action in ("install", "rollback"):
            with self.subTest(action=action):
                with self.assertRaisesRegex(SystemExit, "STOP"):
                    self.apply(action)
                self.assertEqual(self.states[SERVICE], "inactive")

    def test_unreadable_stop_result_is_a_controlled_error(self):
        self.states[SOCKET] = "active"
        original = self.ops.ctl

        def unavailable(*args):
            if args[0] == "show" and any(cmd[0] == "stop" for cmd in self.commands):
                raise subprocess.CalledProcessError(1, ["systemctl", "show"])
            return original(*args)

        self.ops.ctl = unavailable
        with self.assertRaisesRegex(SystemExit, "STOP"):
            self.apply("stop")

    def test_stop_waits_for_mutation_then_stops_its_result(self):
        with self.ops.LOCK.open("a") as owner:
            fcntl.flock(owner, fcntl.LOCK_EX)

            def finish_start(_delay):
                self.assertFalse(self.commands, "STOP bypassed the mutation lock")
                self.states.update({SOCKET: "active", SERVICE: "active"})
                fcntl.flock(owner, fcntl.LOCK_UN)

            with patch("time.sleep", side_effect=finish_start) as wait:
                self.apply("stop")
                wait.assert_called_once()
            self.assertEqual((self.states[SOCKET], self.states[SERVICE]), ("inactive", "inactive"))

    def test_other_mutations_never_queue_behind_stop(self):
        with self.ops.LOCK.open("a") as owner, patch("time.sleep", side_effect=AssertionError("queued")):
            fcntl.flock(owner, fcntl.LOCK_EX)
            for action in ("start", "install", "rollback"):
                with self.subTest(action=action), self.assertRaisesRegex(SystemExit, "zámok"):
                    self.apply(action)
            self.assertFalse(self.commands)

    def test_overlapping_stops_both_verify_the_final_state(self):
        self.states.update({SOCKET: "active", SERVICE: "active"})
        with self.ops.LOCK.open("a") as owner:
            fcntl.flock(owner, fcntl.LOCK_EX)

            def other_stop(_delay):
                fcntl.flock(owner, fcntl.LOCK_UN)
                self.apply("stop")

            with patch("time.sleep", side_effect=other_stop):
                self.apply("stop")
        self.assertEqual((self.states[SOCKET], self.states[SERVICE]), ("inactive", "inactive"))
        for unit in (SOCKET, SERVICE):
            self.assertGreaterEqual(sum("ActiveState" in c and c[-1] == unit for c in self.commands), 2)

    def test_stop_timeout_blocks_start_until_serialized_stop_succeeds(self):
        self.apply("install")
        self.approval.touch()
        self.active.mkdir()
        self.states[GUARD] = "active"
        self.commands.clear()
        with self.ops.LOCK.open("a") as owner, patch("time.monotonic", side_effect=[0, 60]):
            fcntl.flock(owner, fcntl.LOCK_EX)
            with self.assertRaisesRegex(SystemExit, "STOP nepotvrdený"):
                self.apply("stop")
        self.assertFalse(self.commands)
        with self.assertRaisesRegex(SystemExit, "STOP"):
            self.apply("start")
        self.assertNotIn(("start", SOCKET), self.commands)
        self.apply("stop")
        self.apply("start")
        self.assertEqual(self.states[SOCKET], "active")

    def test_stop_during_start_prevents_rearm_even_if_stop_times_out(self):
        self.apply("install")
        self.approval.touch()
        self.active.mkdir()
        self.states[GUARD] = "active"
        original = self.ops.ctl

        def race(*args):
            if args == ("start", SOCKET):
                with patch("time.monotonic", side_effect=[0, 60]):
                    with self.assertRaisesRegex(SystemExit, "STOP nepotvrdený"):
                        self.apply("stop")
            return original(*args)

        self.ops.ctl = race
        with self.assertRaisesRegex(SystemExit, "STOP"):
            self.apply("start")
        self.assertEqual(self.states[SOCKET], "inactive")
        self.assertEqual(self.states[SERVICE], "inactive")
        self.assertEqual(self.states[GUARD], "active")

    def test_manager_timeout_is_bounded_and_unconfirmed(self):
        with patch.object(subprocess, "check_output", side_effect=subprocess.TimeoutExpired("systemctl", 30)) as run:
            # Use the real wrapper, still entirely offline.
            self.ops.ctl = load("phaseb-exec-units").ctl
            with self.assertRaisesRegex(SystemExit, "STOP nepotvrdený"):
                self.apply("stop")
            self.assertIn("timeout", run.call_args.kwargs)
            self.assertGreater(run.call_args.kwargs["timeout"], 0)
            self.assertLessEqual(run.call_args.kwargs["timeout"], 30)

    def test_incomplete_rollback_must_not_arm_an_old_broker(self):
        self.apply("install")
        self.approval.touch()
        self.active.mkdir()
        self.states[GUARD] = "active"
        self.ops.BROKER.write_text("# previous release")
        with self.assertRaises(SystemExit):
            self.apply("start")
        self.assertNotIn(("start", SOCKET), self.commands)

    def test_hook_upgrade_requires_old_release_rollback_and_preserves_unknown_hook(self):
        self.apply("install")
        previous = self.ops.SOURCE
        updated = self.units.parent / "new"
        shutil.copytree(previous, updated)
        with (updated / HOOK).open("a") as hook:
            hook.write("# newer version\n")
        self.ops.SOURCE = updated
        for action in ("install", "rollback"):
            with self.subTest(action=action), self.assertRaisesRegex(SystemExit, "rollback.*pôvodn"):
                self.apply(action)
            self.assertEqual((self.units / HOOK).read_bytes(), (previous / HOOK).read_bytes())
        self.ops.SOURCE = previous
        self.apply("rollback")
        self.ops.SOURCE = updated
        self.apply("install")
        self.assertEqual((self.units / HOOK).read_bytes(), (updated / HOOK).read_bytes())
        (self.units / HOOK).unlink()
        (self.units / HOOK).symlink_to(updated / HOOK)
        with self.assertRaises(SystemExit):
            self.apply("rollback")
        self.assertTrue((self.units / HOOK).is_symlink())

    def test_old_override_and_guard_loss_during_recovery_fail_closed(self):
        self.apply("install")
        self.approval.touch()
        self.active.mkdir()
        self.states[GUARD] = "active"
        self.drift = "old-guard-binding.conf"
        with self.assertRaises(SystemExit):
            self.apply("start")
        self.assertNotIn(("start", SOCKET), self.commands)
        self.drift = ""
        original = self.ops.ctl

        def lose_guard(*args):
            result = original(*args)
            if args == ("start", SOCKET):
                self.states[GUARD] = "failed"
                self.active.rmdir()
            return result

        self.ops.ctl = lose_guard
        with self.assertRaises(SystemExit):
            self.apply("start")
        self.assertEqual(self.states[SOCKET], "inactive")
        self.assertEqual(self.states[GUARD], "failed")
        self.assertIn(("stop", SOCKET, SERVICE), self.commands)


@unittest.skipUnless(shutil.which("systemd-analyze"), "systemd-analyze unavailable")
class SystemdVerify(unittest.TestCase):
    def test_verify_real_units_with_offline_guard(self):
        # verify only builds transactions; no contact with a running manager.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(ROOT / "systemd", root, dirs_exist_ok=True)
            # Keep the real dependencies and Type=notify, replace only the uninstalled venv binary.
            guard = (ROOT.parent.parent / "systemd" / GUARD).read_text()
            (root / GUARD).write_text(guard.replace("/opt/surebet-server/current/venv/bin/python", "/usr/bin/python3"))
            shutil.copyfile(ROOT.parent / "systemd/surebet-phase-b.slice", root / "surebet-phase-b.slice")
            result = subprocess.run(
                ["systemd-analyze", "verify", "--man=no", str(root / SOCKET), str(root / SERVICE), str(root / GUARD)],
                env={"SYSTEMD_UNIT_PATH": tmp + ":/usr/lib/systemd/system", "PATH": os.defpath},
                capture_output=True, timeout=20,
            )
            self.assertEqual(result.returncode, 0)
            for warning in (b"ordering cycle", b"Unknown key", b"Unknown lvalue"):
                self.assertNotIn(warning, result.stderr)
