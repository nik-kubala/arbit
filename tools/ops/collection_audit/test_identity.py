"""Serial, unprivileged Linux tests. No operational paths or SQLite contents."""
import contextlib
from dataclasses import replace
import fcntl
import hashlib
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch


TOOL = Path(__file__).absolute().with_name("identity.py")
SOURCE = "/var/lib/surebet-server/collection-ops/audit.sqlite3"
BASE = "/opt/surebet-server/backups"
PATHS = ("/var", "/var/lib", "/var/lib/surebet-server", str(Path(SOURCE).parent),
         SOURCE, "/opt", "/opt/surebet-server")


def load():
    # Same in-memory handoff as IDENTITY.md, using synthetic test inputs only.
    module = types.ModuleType("w0f_identity")
    exec(compile(TOOL.read_bytes(), "identity.py", "exec"), vars(module))
    return module


def identity(path):
    s = path.stat()
    return s.st_dev, s.st_ino


class Fixture(unittest.TestCase):
    def setUp(self):
        if not os.geteuid() or not os.getuid():
            self.fail("unprivileged test process required")
        self.m = m = load()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.base = self.root / BASE[1:]
        self.db = self.root / SOURCE[1:]
        self.base.mkdir(parents=True, mode=0o700)
        self.db.parent.mkdir(parents=True, mode=0o700)
        self.service = self.db.parent.parent
        self.service.chmod(0o750)
        self.db.touch(mode=0o600)
        with self.db.open("wb") as stream:
            stream.truncate(512)
        self.old = self.base / "w0f-identity-20000101T000000000000Z"
        self.old.mkdir(mode=0o700)
        self.hidden = self.base / ".older"
        self.hidden.touch(mode=0o600)
        # A previous record must remain opaque, even if it is unusable.
        (self.old / "identity.pin").symlink_to("missing")
        self.locks = []
        for name in ("first", "second"):
            fd = os.open(self.root / name, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            self.addCleanup(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.locks.append(fd)
        self.phases = []
        self.base_id = identity(self.base)
        self.service_id = identity(self.service)
        self.db_id = identity(self.db)
        self.actual_stamp = m._stamp
        self.alter = lambda s: s
        self.enterContext(patch.object(m, "_runtime", lambda: None))
        self.enterContext(patch.object(m, "_root", lambda: os.open(self.root, m.DIR)))
        self.enterContext(patch.object(m, "_stamp", self.zfs_stamp))
        self.enterContext(patch.object(m, "_zfs_version", lambda: b"2.3.2-1\n"))
        self.enterContext(patch.object(m, "_magic", lambda fd: 0x2FC12FC1))
        self.enterContext(patch.object(m, "_mountinfo", self.table))
        self.platform = ("synthetic", "boot", 1, 2)
        self.enterContext(patch.object(m, "_system", lambda: self.platform))
        self.prepare()

    def table(self):
        with contextlib.ExitStack() as stack:
            fd = os.open(self.root, self.m.DIR)
            stack.callback(os.close, fd)
            s = self.actual_stamp(fd)
        return (f"{s.mnt} 1 {os.major(s.dev)}:{os.minor(s.dev)} / / rw - zfs pool rw\n").encode()

    def zfs_stamp(self, fd):
        """Real FD/statx; model only root ownership and ZFS directory accounting."""
        s = self.actual_stamp(fd)
        key = s.dev, s.ino
        if key != self.service_id:
            s = replace(s, uid=0, gid=0)
        if key == self.base_id:
            count = len(tuple(self.base.iterdir()))
            # ZFS clocks are independent. In particular this is NOT child btime.
            stamp = self.base.stat().st_ctime_ns + 17
            s = replace(s, size=count + 2, nlink=count + 1, mtime=stamp, ctime=stamp)
        elif stat.S_ISDIR(s.mode) and key != identity(self.old):
            for path in self.base.iterdir():
                if key == identity(path):
                    s = replace(s, size=2 + int((path / "identity.pin").exists()), nlink=2)
        return self.alter(s)

    def observe(self, challenge, exit_code=0, alias_stdout=False):
        packet_r, packet_w = os.pipe()
        receipt_r, receipt_w = os.pipe()
        pid = os.fork()
        if not pid:
            try:
                # Only test fixtures cross fork. Close inherited copies without unlocking.
                for fd in (*self.locks, packet_r, receipt_r):
                    os.close(fd)
                if alias_stdout:
                    os.dup2(packet_w, 1)
                result = self.m.observe(challenge, packet_w, receipt_w)
                os.close(packet_w)
                os.close(receipt_w)
                os._exit(exit_code if result.ok else 1)
            except BaseException:
                os._exit(2)
        self.addCleanup(os.waitpid, pid, 0)
        os.close(packet_w)
        os.close(receipt_w)
        with os.fdopen(packet_r, "rb") as packet, os.fdopen(receipt_r, "rb") as receipt:
            status = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)
            self.assertEqual(status.si_pid, pid)
            self.assertEqual(status.si_code, os.CLD_EXITED)
            payload, digest = packet.read(145), receipt.read(33)
            return pid, status.si_status, payload, digest

    def prepare(self, **overrides):
        now = time.monotonic_ns()
        fields = dict(locks=tuple(self.locks), locked_ns=now-3, w0b_ns=now-2,
                      w0c_ns=now-1, deadline_ns=now+10**10, original=SOURCE,
                      size=512, inspect_rc=0, nonce=os.urandom(32), provenance=os.urandom(32))
        self.attempt = self.m.Evidence(**(fields | overrides))
        challenge = self.m.challenge(self.attempt)
        self.assertIs(type(challenge), bytes)
        pid, rc, packet, digest = self.observe(challenge)
        self.assertEqual(rc, 0)
        self.assertEqual(len(packet), 144)
        self.assertTrue(hashlib.sha256(packet).digest() == digest)
        self.assertTrue(packet[:32] == challenge)
        self.assertTrue(struct.unpack_from("!II", packet, 32) == (os.getpid(), pid))
        self.proof = self.m.Witness(pid, time.monotonic_ns(), packet, digest)

    def evidence(self, **overrides):
        return replace(self.attempt, **overrides)

    def check(self, phase):
        self.phases.append(phase)
        return True

    def record(self, **overrides):
        return self.m.record(self.evidence(**overrides), self.check, replace(self.proof))

    def leaves(self):
        return [path for path in self.base.iterdir() if path not in (self.old, self.hidden)]

    def test_self_mkdir_is_the_only_parent_delta(self):
        result = self.record()
        self.assertTrue(result.ok, result.stage)
        self.assertEqual(self.phases, ["entry", "mkdir", "write", "final"])
        leaf, = self.leaves()
        self.assertEqual(leaf.name, result.leaf)
        self.assertRegex(leaf.name, r"^w0f-identity-[0-9]{8}T[0-9]{12}Z$")
        self.assertEqual(stat.S_IMODE(leaf.stat().st_mode), 0o700)
        record, = leaf.iterdir()
        self.assertEqual(record.name, "identity.pin")
        self.assertEqual(stat.S_IMODE(record.stat().st_mode), 0o600)
        values = (*self.service_id, os.getuid(), os.getgid(), *identity(self.db.parent), *self.db_id)
        self.assertTrue(record.read_bytes() == (" ".join(map(str, values)) + "\n").encode())
        self.assertTrue((self.old / "identity.pin").is_symlink())
        for fd in self.locks:
            self.assertIn("FLOCK", Path(f"/proc/self/fdinfo/{fd}").read_text())

    def test_inspection_is_read_only_even_on_failure(self):
        self.assertTrue(self.m.inspect().ok)
        (self.db.parent / ".unexpected").touch()
        self.assertFalse(self.m.inspect().ok)
        self.assertEqual(self.leaves(), [])

    def test_without_prior_observation_no_pin_can_be_created(self):
        self.assertFalse(self.m.record(self.evidence(), self.check, None).ok)
        self.assertFalse(self.m.record(self.evidence(), self.check, object()).ok)
        self.assertEqual(self.leaves(), [])

    def test_receipt_must_be_exact_and_previously_approved(self):
        for change in (dict(receipt=None), dict(receipt=b""),
                       dict(receipt=os.urandom(32)), dict(pid=os.getpid()),
                       dict(approved_ns=True), dict(approved_ns=self.attempt.w0c_ns),
                       dict(approved_ns=self.attempt.deadline_ns), dict(packet=self.proof.packet[:-1])):
            proof = replace(self.proof, **change)
            self.assertFalse(self.m.record(self.evidence(), self.check, proof).ok)
        self.assertEqual(self.leaves(), [])

    def test_swapped_attempt_even_with_matching_receipt_and_fresh_exit(self):
        old = self.proof
        self.prepare()
        self.assertFalse(self.m.record(self.evidence(), self.check, old).ok)
        for field in ("nonce", "provenance"):
            e = self.evidence(**{field: os.urandom(32)})
            self.assertFalse(self.m.record(e, self.check, replace(self.proof)).ok)
        self.assertEqual(self.leaves(), [])

    def test_substitute_descriptor_for_same_lock_is_not_the_original_attempt(self):
        substitute = os.dup(self.locks[0])
        self.addCleanup(os.close, substitute)
        self.assertFalse(self.record(locks=(substitute, self.locks[1])).ok)
        self.assertEqual(self.leaves(), [])

    def test_nonzero_observer_exit_rejects_complete_packet(self):
        pid, rc, packet, digest = self.observe(self.m.challenge(self.attempt), exit_code=3)
        self.assertEqual(rc, 3)
        self.assertEqual(len(packet), 144)
        failed = self.m.Witness(pid, time.monotonic_ns(), packet, digest)
        self.assertFalse(self.m.record(self.attempt, self.check, failed).ok)
        self.assertEqual(self.leaves(), [])

    def test_failed_observer_emits_no_usable_packet(self):
        with patch.object(os, "getxattr", side_effect=OSError(95, "unsupported")):
            self.assertFalse(self.m.inspect().ok)
            _, rc, packet, digest = self.observe(self.m.challenge(self.attempt))
        self.assertEqual(rc, 1)
        self.assertFalse(packet or digest)
        self.assertEqual(self.leaves(), [])

    def test_observer_refuses_regular_files_or_aliased_channels(self):
        challenge = self.m.challenge(self.attempt)
        with tempfile.TemporaryFile() as f:
            self.assertFalse(self.m.observe(challenge, f.fileno(), f.fileno()).ok)
            self.assertEqual(f.tell(), 0)
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        self.addCleanup(os.close, w)
        self.assertFalse(self.m.observe(challenge, w, w).ok)

    def test_observer_refuses_stdout_alias_before_sending_any_bytes(self):
        _, rc, packet, digest = self.observe(self.m.challenge(self.attempt), alias_stdout=True)
        self.assertEqual(rc, 1)
        self.assertFalse(packet or digest)

    def test_original_observation_expires_even_with_a_longer_operator_deadline(self):
        self.prepare(deadline_ns=time.monotonic_ns() + 60_000_000_000)
        with patch.object(time, "monotonic_ns", return_value=self.attempt.w0c_ns + 30_000_000_000):
            self.assertFalse(self.record().ok)
        self.assertEqual(self.leaves(), [])

    def test_observer_rejection_is_read_only_even_before_approval(self):
        _, rc, packet, digest = self.observe(None)
        self.assertEqual(rc, 1)
        self.assertFalse(packet or digest)
        self.assertEqual(self.leaves(), [])

    def test_validly_bound_wrong_w0b_size_stops(self):
        self.prepare(size=1024)
        result = self.record()
        self.assertFalse(result.ok)
        self.assertEqual(result.stage, "binding")
        self.assertEqual(self.leaves(), [])

    def test_origin_boot_mount_namespace_and_service_continuity(self):
        original = self.platform
        for index in range(len(original)):
            self.platform = (*original[:index], "changed", *original[index+1:])
            self.assertFalse(self.m.record(self.evidence(), self.check, replace(self.proof)).ok)
        self.platform = original
        with patch.object(self.m, "_mountinfo", return_value=self.table().replace(b"pool", b"pool2")):
            self.assertFalse(self.m.record(self.evidence(), self.check, replace(self.proof)).ok)
        self.assertEqual(self.leaves(), [])

    def test_all_eight_observed_values_checked_even_with_matching_digest(self):
        for index in range(8):
            packet = bytearray(self.proof.packet)
            packet[48 + 8 * index + 7] ^= 1
            altered = replace(self.proof, packet=bytes(packet), receipt=hashlib.sha256(packet).digest())
            self.assertFalse(self.m.record(self.evidence(), self.check, altered).ok)
        self.assertEqual(self.leaves(), [])

    def test_same_size_replacement_and_changed_source_metadata_refused(self):
        self.alter = lambda s: replace(s, ctime=s.ctime + 1) if s.key == self.db_id else s
        self.assertFalse(self.m.record(self.evidence(), self.check, replace(self.proof)).ok)
        self.alter = lambda s: s
        other = self.root / "replacement"
        other.touch(mode=0o600)
        with other.open("wb") as stream:
            stream.truncate(512)
        other.replace(self.db)
        self.assertFalse(self.record().ok)
        self.assertEqual(self.leaves(), [])

    def test_transient_sibling_either_side_of_mkdir(self):
        mkdir = os.mkdir
        for before in (True, False):
            def transient():
                # Both events reach the real parent watch, but no sibling remains.
                path = self.base / ".transient"
                mkdir(path, 0o700)
                path.rmdir()

            def race(*args, **kwargs):
                if before:
                    transient()
                mkdir(*args, **kwargs)
                if not before:
                    transient()

            self.prepare()
            with patch.object(os, "mkdir", race):
                result = self.record()
            self.assertFalse(result.ok)
            self.assertEqual(result.stage, "delta")
            leaf, = self.leaves()
            self.assertEqual(list(leaf.iterdir()), [])
            leaf.rmdir()

    def test_only_new_pin_is_read_and_old_directories_remain_opaque(self):
        forbidden = {identity(self.hidden), identity(self.old), self.db_id}
        touched = []
        def watch(function):
            def watched(fd, *args, **kwargs):
                if type(fd) is int:
                    s = os.fstat(fd)
                    if (s.st_dev, s.st_ino) in forbidden:
                        touched.append(function.__name__)
                return function(fd, *args, **kwargs)
            return watched
        with patch.object(os, "read", watch(os.read)), patch.object(os, "pread", watch(os.pread)), \
                patch.object(os, "listdir", watch(os.listdir)), patch.object(os, "scandir", watch(os.scandir)):
            self.assertTrue(self.m.inspect().ok)
            self.assertTrue(self.record().ok)
        self.assertEqual(touched, [])

    def test_symlink_hardlink_and_unsafe_mode_stop_before_creation(self):
        alias = self.base / "alias"
        alias.symlink_to(self.old)
        self.assertFalse(self.record().ok)
        alias.unlink()
        alias.hardlink_to(self.hidden)
        self.assertFalse(self.record().ok)
        alias.unlink()
        self.hidden.chmod(0o620)
        self.assertFalse(self.record().ok)
        self.assertEqual(self.leaves(), [])

    def test_zero_or_extra_parent_delta_is_not_tolerated(self):
        for field, delta in (("size", -1), ("nlink", -1), ("size", 1), ("nlink", 1),
                             ("mtime", 1), ("ino", 1), ("btime", 1), ("mnt", 1), ("mask", 1)):
            with self.subTest(field=field, delta=delta):
                self.prepare()
                def alter(s):
                    if (s.dev, s.ino) == self.base_id and self.leaves():
                        return replace(s, **{field: getattr(s, field) + delta})
                    return s
                self.alter = alter
                self.assertFalse(self.record().ok)
                leaf, = self.leaves()
                self.assertEqual(list(leaf.iterdir()), [])
                leaf.rmdir()  # Synthetic fixture only.

    def test_all_seven_paths_are_stable_across_mkdir(self):
        for name in PATHS:
            self.prepare()
            key = identity(self.root / name[1:])
            def change(s):
                if self.leaves() and (s.dev, s.ino) == key:
                    return replace(s, ctime=s.ctime + 1)
                return s
            self.alter = change
            self.assertFalse(self.record().ok)
            leaf, = self.leaves()
            self.assertEqual(list(leaf.iterdir()), [])
            leaf.rmdir()

    def test_old_sibling_change_rejected_without_traversal(self):
        key = identity(self.old)
        self.alter = lambda s: (replace(s, ctime=s.ctime + 1)
                                if self.leaves() and (s.dev, s.ino) == key else s)
        self.assertFalse(self.record().ok)
        leaf, = self.leaves()
        self.assertEqual(list(leaf.iterdir()), [])

    def test_post_mkdir_signature_cannot_move_again(self):
        def alter(s):
            if (s.dev, s.ino) == self.base_id and any((p / "identity.pin").exists()
                                                     for p in self.leaves()):
                return replace(s, ctime=s.ctime + 1, mtime=s.mtime + 1)
            return s
        self.alter = alter
        self.assertFalse(self.record().ok)
        leaf, = self.leaves()
        self.assertTrue((leaf / "identity.pin").is_file())

    def test_collision_never_retries_or_reuses(self):
        with patch.object(self.m, "_leaf", return_value=self.old.name):
            self.assertFalse(self.record().ok)
        self.assertEqual(self.leaves(), [])
        self.assertTrue((self.old / "identity.pin").is_symlink())

    def test_racing_mkdir_collision_no_second_attempt(self):
        mkdir = os.mkdir
        def collision(*args, **kwargs):
            mkdir(*args, **kwargs)
            mkdir(*args, **kwargs)
        with patch.object(os, "mkdir", collision):
            self.assertFalse(self.record().ok)
        leaf, = self.leaves()
        self.assertEqual(list(leaf.iterdir()), [])

    def test_bad_evidence_cannot_reach_mkdir(self):
        for bad in (dict(locks=()), dict(locks=(self.locks[0],)*2), dict(locks=(False,)),
                    dict(locks=(self.locks[0],)),
                    dict(w0b_ns=0), dict(w0c_ns=1), dict(deadline_ns=time.monotonic_ns()),
                    dict(size=True), dict(original="/elsewhere"), dict(inspect_rc=1),
                    dict(inspect_rc=False), dict(nonce=bytes(32)), dict(provenance=b"")):
            self.assertFalse(self.m.record(self.evidence(**bad), self.check, replace(self.proof)).ok)
        self.assertFalse(self.m.record(None, self.check, replace(self.proof)).ok)
        self.assertFalse(self.m.record(self.evidence(), None, replace(self.proof)).ok)
        self.assertEqual(self.leaves(), [])

    def test_stale_future_or_spent_attempt_after_runtime_failure(self):
        now = time.monotonic_ns()
        for completed in (now - 31_000_000_000, now + 5_000_000_000):
            e = self.evidence(locked_ns=completed - 2, w0b_ns=completed - 1, w0c_ns=completed)
            self.assertFalse(self.m.record(e, self.check, replace(self.proof)).ok)
        evidence = self.evidence()
        with patch.object(self.m, "_runtime", side_effect=ValueError):
            self.assertFalse(self.m.record(evidence, self.check, self.proof).ok)
        self.assertFalse(self.m.record(evidence, self.check, replace(self.proof)).ok)
        self.assertFalse(self.m.record(self.evidence(), self.check, self.proof).ok)
        self.assertEqual(self.leaves(), [])

    def test_caller_must_succeed_explicitly_and_once(self):
        for value in (False, None, 1, "yes"):
            e = self.evidence()
            self.assertFalse(self.m.record(e, lambda stage: value, replace(self.proof)).ok)
            self.assertFalse(self.m.record(e, self.check, replace(self.proof)).ok)
        self.assertEqual(self.leaves(), [])

    def test_callback_failure_is_redacted_and_terminal(self):
        def fail(phase):
            if phase == "final":
                raise KeyboardInterrupt("sensitive")
            return True
        result = self.m.record(self.evidence(), fail, self.proof)
        self.assertFalse(result.ok)
        self.assertIsNone(result.leaf)
        self.assertNotIn("sensitive", repr(result))
        leaf, = self.leaves()
        self.assertTrue((leaf / "identity.pin").is_file())

    def test_lost_lock_even_when_callback_says_yes(self):
        def lose(phase):
            if phase == "mkdir":
                fcntl.flock(self.locks[0], fcntl.LOCK_UN)
            return True
        self.assertFalse(self.m.record(self.evidence(), lose, self.proof).ok)
        self.assertEqual(self.leaves(), [])

    def test_shared_or_following_fd_does_not_count_as_exclusive_nofollow(self):
        extra = os.open(self.root / "other", os.O_CREAT | os.O_EXCL, 0o600)
        self.addCleanup(os.close, extra)
        fcntl.flock(extra, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertFalse(self.record(locks=(self.locks[0], extra)).ok)
        fcntl.flock(self.locks[1], fcntl.LOCK_SH | fcntl.LOCK_NB)
        self.assertFalse(self.record().ok)
        self.assertEqual(self.leaves(), [])

    def test_final_lock_loss_and_source_change_deny_success(self):
        def lose(phase):
            if phase == "final":
                fcntl.flock(self.locks[0], fcntl.LOCK_UN)
            return True
        self.assertFalse(self.m.record(self.evidence(), lose, self.proof).ok)
        leaf, = self.leaves()
        self.assertTrue((leaf / "identity.pin").is_file())
        fcntl.flock(self.locks[0], fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.prepare()
        def change(phase):
            if phase == "final":
                self.db.chmod(0o640)
            return True
        self.assertFalse(self.m.record(self.evidence(), change, self.proof).ok)
        self.assertEqual(len(self.leaves()), 2)

    def test_incomplete_or_wrong_fs_evidence(self):
        for name, value in (("_magic", 0), ("_zfs_version", b"2.3.20\n"),
                            ("_mountinfo", self.table() * 2)):
            with patch.object(self.m, name, return_value=value):
                self.assertFalse(self.record().ok)
        self.assertEqual(self.leaves(), [])

    def test_hidden_mount_or_dataset_root_refused(self):
        extra = b"99 1 4:3 / " + BASE.encode() + b" rw - zfs pool rw\n"
        with patch.object(self.m, "_mountinfo", return_value=self.table() + extra):
            self.assertFalse(self.record().ok)
        self.alter = lambda s: (replace(s, attributes=s.attributes | 0x2000)
                                if s.key == self.base_id else s)
        self.assertFalse(self.record().ok)
        self.assertEqual(self.leaves(), [])

    def test_mount_table_shift_after_creation_stops_before_pin(self):
        table = self.table()
        with patch.object(self.m, "_mountinfo",
                          lambda: table.replace(b" rw ", b" ro ") if self.leaves() else table):
            self.assertFalse(self.record().ok)
        leaf, = self.leaves()
        self.assertEqual(list(leaf.iterdir()), [])

    def test_missing_statx_bits_and_acl_errors_stop(self):
        self.alter = lambda s: replace(s, mask=s.mask & ~0x800)
        self.assertFalse(self.record().ok)
        self.alter = lambda s: s
        for fault in (PermissionError(), OSError(95, "unsupported")):
            with patch.object(os, "getxattr", side_effect=fault):
                self.assertFalse(self.record().ok)
        with patch.object(os, "getxattr", return_value=b"acl"):
            self.assertFalse(self.record().ok)
        self.assertEqual(self.leaves(), [])

    def test_event_loss_wrong_name_cookie_and_duplicates(self):
        expected = b"chosen"
        def event(mask=0x40000100, cookie=0, name=expected):
            return struct.pack("=iIII16s", 1, mask, cookie, 16, name)
        self.m._event(event(), 1, expected)
        for raw in (b"", event()[:-1], event()*2, event(0x4000), event(0x8000),
                    event(0x100), event(cookie=1), event(name=b"else")):
            with self.assertRaises(ValueError):
                self.m._event(raw, 1, expected)

    def test_transient_mutation_in_final_callback(self):
        def extra(stage):
            if stage == "final":
                # Model indistinguishable directory timestamps. Only inotify sees the pair.
                stamp = self.base.stat().st_ctime_ns + 17
                self.alter = lambda s: (replace(s, mtime=stamp, ctime=stamp)
                                        if s.key == self.base_id else s)
                (self.base / ".hidden").touch()
                (self.base / ".hidden").unlink()
            return True
        self.assertFalse(self.m.record(self.evidence(), extra, self.proof).ok)
        leaf, = self.leaves()
        self.assertTrue((leaf / "identity.pin").is_file())

    def test_new_directory_cannot_acquire_a_second_timestamp_after_file_creation(self):
        def extra(stage):
            if stage == "final":
                leaf, = self.leaves()
                key = identity(leaf)
                self.alter = lambda s: (replace(s, mtime=s.mtime + 1, ctime=s.ctime + 1)
                                        if s.key == key else s)
            return True
        self.assertFalse(self.m.record(self.evidence(), extra, self.proof).ok)
        leaf, = self.leaves()
        self.assertTrue((leaf / "identity.pin").is_file())

    def test_all_fsync_failures_leave_only_unconfirmed_record(self):
        for index in range(3):
            self.prepare()
            sync = os.fsync
            calls = []
            def fail(fd):
                calls.append(stat.S_ISDIR(os.fstat(fd).st_mode))
                if len(calls) == index + 1:
                    raise InterruptedError
                sync(fd)
            with patch.object(os, "fsync", fail):
                result = self.record()
            self.assertFalse(result.ok)
            self.assertIsNone(result.leaf)
            self.assertEqual(calls, [False, True, True][:index+1])
            leaf, = self.leaves()
            (leaf / "identity.pin").unlink()
            leaf.rmdir()

    def test_parent_signature_during_sync_and_reopen(self):
        for index in range(1, 4):
            self.prepare()
            calls = []
            sync = os.fsync
            def mark(fd):
                sync(fd)
                calls.append(fd)
            def alter(s):
                if s.key == self.base_id and len(calls) == index:
                    return replace(s, ctime=s.ctime + 1)
                return s
            self.alter = alter
            with patch.object(os, "fsync", mark):
                self.assertFalse(self.record().ok)
            self.assertEqual(len(calls), index)
            leaf, = self.leaves()
            (leaf / "identity.pin").unlink()
            leaf.rmdir()
            self.alter = lambda s: s

    def test_short_write_and_reopen_digest_mismatch_are_terminal(self):
        for method in (patch.object(os, "write", return_value=0),
                       patch.object(os, "pread", return_value=b"wrong")):
            self.prepare()
            with method:
                self.assertFalse(self.record().ok)
            leaf, = self.leaves()
            (leaf / "identity.pin").unlink()
            leaf.rmdir()

    def test_failed_pin_close_is_terminal(self):
        close = os.close
        def fail(fd):
            pin = os.readlink(f"/proc/self/fd/{fd}").endswith("/identity.pin")
            close(fd)
            if pin:
                raise InterruptedError
        with patch.object(os, "close", fail):
            result = self.record()
        self.assertFalse(result.ok)
        self.assertIsNone(result.leaf)
        leaf, = self.leaves()
        self.assertTrue((leaf / "identity.pin").is_file())

    def test_no_write_cli(self):
        for args in (["record"], ["observe"], ["inspect", "--record"], []):
            p = subprocess.run([sys.executable, "-ISB", TOOL, *args], capture_output=True)
            self.assertEqual((p.returncode, p.stdout, p.stderr), (1, b"failed cli\n", b""))
        p = subprocess.run([sys.executable, "-ISB", TOOL, "inspect"], capture_output=True)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (1, b"failed runtime\n", b""))


if __name__ == "__main__":
    unittest.main()
