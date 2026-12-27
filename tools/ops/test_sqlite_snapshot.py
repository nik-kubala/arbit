"""Opt-in DEV tests. Run this file directly in an outer private namespace (README)."""
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import pwd
import select
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager


CLI = Path(__file__).absolute().with_name("sqlite_snapshot.py")
MOUNTS = Path("/proc/self/mountinfo")
ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}

# Keep SQLite locks in a different process from the test's hash observations.
WRITER = """
import sqlite3, sys, time, select
c = sqlite3.connect(sys.argv[1], isolation_level=None)
c.execute('pragma page_size=1024')
c.execute('pragma journal_mode=' + sys.argv[2])
c.execute('pragma wal_autocheckpoint=0')
c.executescript('''CREATE TABLE parent(id INTEGER PRIMARY KEY);
CREATE TABLE child(ref INTEGER REFERENCES parent(id), data BLOB);
INSERT INTO parent VALUES(1);
INSERT INTO child VALUES(1,zeroblob(280000));''')
if sys.argv[2] == 'WAL':
    assert c.execute('pragma wal_checkpoint(TRUNCATE)').fetchone() == (0,0,0)
print('ready', flush=True)
while True:
    action = sys.stdin.readline().strip()
    if not action:
        break
    if action == 'write':
        c.execute('INSERT INTO child VALUES(1,zeroblob(280000))')
        c.execute('BEGIN IMMEDIATE')
        c.execute('INSERT INTO child VALUES(1,zeroblob(280000))')
    if action == 'race':
        c.execute('INSERT INTO child VALUES(1,zeroblob(280000))')
        print('ready', flush=True)
        i = 1
        while not select.select([sys.stdin], [], [], .006)[0]:
            i += 1
            c.executescript('BEGIN; UPDATE parent SET id=%d; UPDATE child SET ref=%d; COMMIT;' % (i, i))
        assert input() == 'pause'
        print(i, flush=True)
        continue
    if action == 'badfk':
        c.execute('PRAGMA foreign_keys=OFF')
        c.execute('INSERT INTO child VALUES(777,NULL)')
    if action == 'busy':
        c.execute('BEGIN EXCLUSIVE')
    if action == 'journal':
        c.executescript('BEGIN IMMEDIATE; INSERT INTO child VALUES(1,NULL);')
    print('ready', flush=True)
c.close()
"""


@unittest.skipUnless(__name__ == "__main__", "explicit isolated DEV invocation required")
class Snapshot(unittest.TestCase):
    def setUp(self):
        self.assertTrue(CLI.is_file(), "operator CLI missing")
        temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        base.chmod(0o711)
        self.user = pwd.getpwnam("nobody")
        self.src = base / "source-private"
        self.dest = base / "root-private"
        self.src.mkdir(mode=0o700)
        self.dest.mkdir(mode=0o700)
        os.chown(self.src, self.user.pw_uid, self.user.pw_gid)
        self.db = self.src / "synthetic.db"
        self.out = self.dest / "new.sqlite"
        self.meta = self.dest / "result.json"

    @contextmanager
    def writer(self, mode="WAL", action=None):
        with subprocess.Popen(
            ["/usr/bin/python3", "-ISB", "-c", WRITER, self.db, mode],
            user=self.user.pw_uid, group=self.user.pw_gid, extra_groups=(), cwd="/",
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=ENV,
        ) as p:
            def send(command):
                print(command, file=p.stdin, flush=True)
                return p.stdout.readline().strip()
            try:
                self.assertEqual(p.stdout.readline().strip(), "ready")
                if action:
                    self.assertEqual(send(action), "ready")
                yield send
            finally:
                p.stdin.close()
                p.wait(timeout=3)

    def hashes(self):
        return {p.name: hashlib.sha256(p.read_bytes()).digest() for p in self.src.iterdir()
                if p.is_file() and not p.is_symlink()}

    def command(self, mode="WAL", seconds="6", **options):
        args = dict(db=self.db, out=self.out, uid=self.user.pw_uid, metadata=self.meta,
                    gid=self.user.pw_gid, mode=mode, deadline=seconds)
        args.update(options)
        cmd = ["/usr/bin/python3", "-ISB", str(CLI)]
        for key, value in args.items():
            cmd.extend(["--" + key, str(value)])
        return cmd

    def run_cli(self, ok=False, **options):
        if self.meta.exists() and "metadata" not in options:
            self.meta = self.dest / (os.urandom(8).hex() + ".json")
        cmd = self.command(**options)
        before = MOUNTS.read_bytes()
        p = subprocess.run(cmd, capture_output=True, timeout=12, cwd="/", env=ENV)
        self.assertEqual(before, MOUNTS.read_bytes())
        self.assertFalse(p.stderr, "unexpected stderr")
        self.assertNotIn(b"/", p.stdout)
        self.assertNotIn(b"synthetic", p.stdout)
        self.assertLess(len(p.stdout), 256)
        reply = json.loads(p.stdout)
        self.assertEqual(p.returncode, 0 if ok else 1, reply)
        self.assertEqual(reply["status"], "ok" if ok else "failed", reply)
        if ok:
            self.assertEqual(reply, {"status": "ok"})
            meta = json.loads(self.meta.read_bytes())
            self.assertEqual(meta["sha256"], hashlib.sha256(self.out.read_bytes()).hexdigest())
            self.assertEqual(meta["rc"], 0)
            self.assertEqual(meta["deadline_seconds"], 6)
            self.assertEqual(meta["source"]["uid"], self.user.pw_uid)
            self.assertEqual(meta["source"]["gid"], self.user.pw_gid)
            self.assertEqual(meta["source"]["inode"], self.db.stat().st_ino)
            self.assertEqual(meta["output"]["inode"], self.out.stat().st_ino)
            self.assertEqual(meta["output"]["uid"], 0)
            self.assertEqual(set(meta["mount_flags"]), {"ro", "nosuid", "nodev", "noexec", "nosymfollow"})
            self.assertEqual(set(meta["sidecars"]), {"wal", "shm"} if options.get("mode") != "DELETE" else set())
            self.assertNotIn(b"/", self.meta.read_bytes())
            st = self.meta.lstat()
            self.assertEqual((st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode), st.st_nlink), (0, 0, 0o600, 1))
            st = self.out.lstat()
            self.assertEqual((st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode), st.st_nlink), (0, 0, 0o600, 1))
            self.assertEqual(self.out.read_bytes()[18:20], b"\x01\x01")
            for suffix in ("-wal", "-shm", "-journal"):
                self.assertFalse(os.path.lexists(str(self.out) + suffix))
        else:
            self.assertNotIn("sha256", reply)
        return reply

    @contextmanager
    def synthetic_bind(self, source, target):
        before = MOUNTS.read_bytes()
        subprocess.run(["/usr/bin/mount", "-nic", "--bind", source, target], check=True,
                       env=ENV, capture_output=True)
        try:
            yield
        finally:
            subprocess.run(["/usr/bin/umount", "-nic", target], check=True,
                           env=ENV, capture_output=True)
            self.assertEqual(MOUNTS.read_bytes(), before)

    def restored(self, count):
        ram = sqlite3.connect(":memory:")
        try:
            ram.deserialize(self.out.read_bytes())
            self.assertEqual(ram.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual(ram.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(ram.execute("SELECT COUNT(*) FROM child").fetchone(), (count,))
        finally:
            ram.close()

    def test_committed_wal_not_pending_no_source_changes(self):
        with self.writer(action="write"):
            before = self.hashes()
            self.run_cli(ok=True)
            self.assertEqual(before, self.hashes())
            self.restored(2)

    def test_concurrent_commits_are_consistent(self):
        with self.writer(action="race") as send:
            try:
                self.run_cli(ok=True)
            finally:
                self.assertGreater(int(send("pause")), 1)
            self.restored(2)

    def test_empty_wal_present(self):
        with self.writer():
            self.assertEqual(Path(str(self.db) + "-wal").stat().st_size, 0)
            before = self.hashes()
            self.run_cli(ok=True)
            self.assertEqual(before, self.hashes())
            self.restored(1)

    def test_open_delete_without_journal(self):
        with self.writer("DELETE"):
            before = self.hashes()
            self.run_cli(ok=True, mode="DELETE")
            self.assertEqual(before, self.hashes())
            self.restored(1)

    def test_missing_and_linked_wal_views(self):
        with self.writer(action="write"):
            for suffix in ("-wal", "-shm"):
                path = Path(str(self.db) + suffix)
                hidden = path.with_suffix(".hidden")
                path.rename(hidden)  # disposable idle fixture only
                try:
                    self.run_cli()
                    self.assertFalse(os.path.lexists(path))
                    path.symlink_to(hidden)
                    self.run_cli()
                    path.unlink()
                finally:
                    hidden.replace(path)
        self.run_cli()  # closed WAL database with neither companion
        self.assertFalse(self.out.exists())

    def test_wrong_sidecar_owner_or_link_count(self):
        with self.writer(action="write"):
            for suffix in ("-wal", "-shm"):
                p = Path(str(self.db) + suffix)
                alias = self.src / "second"
                alias.hardlink_to(p)
                try:
                    self.run_cli()
                finally:
                    alias.unlink()
                for uid, gid in ((0, self.user.pw_gid), (self.user.pw_uid, 0)):
                    os.chown(p, uid, gid)
                    try:
                        self.run_cli()
                    finally:
                        os.chown(p, self.user.pw_uid, self.user.pw_gid)
            self.assertFalse(self.out.exists())

    def test_owner_mode_hardlinks_and_symlinks(self):
        with self.writer():
            self.run_cli(uid=0)
            self.run_cli(gid=0)
            self.run_cli(uid=1)
            self.run_cli(gid=1)
            self.run_cli(mode="DELETE")
            self.run_cli(mode="immutable")
            alias = self.src / "alias"
            alias.symlink_to(self.db)
            self.run_cli(db=alias)
            alias.unlink()
            alias.hardlink_to(self.db)
            self.run_cli()
            alias.unlink()
            link = self.src.parent / "via"
            link.symlink_to(self.src)
            self.run_cli(db=link / self.db.name)
        self.assertFalse(self.out.exists())

    def test_no_clobber_and_private_destination(self):
        with self.writer():
            self.run_cli(out=self.src / "copy", metadata=self.src / "result.json")
            self.assertFalse((self.src / "copy").exists())
            self.out.write_bytes(b"keep")
            self.run_cli()
            self.assertEqual(self.out.read_bytes(), b"keep")
            self.out.unlink()
            self.out.symlink_to(self.db)
            self.run_cli()
            self.assertTrue(self.out.is_symlink())
            self.out.unlink()
            self.dest.chmod(0o755)
            self.run_cli()
            self.assertFalse(self.out.exists())

    def test_rollback_journal_refused(self):
        with self.writer("DELETE", "journal"):
            before = self.hashes()
            self.run_cli(mode="DELETE")
            self.assertEqual(before, self.hashes())
        self.assertFalse(self.out.exists())

    def test_fk_failure_not_published(self):
        with self.writer(action="badfk"):
            self.run_cli()
        self.assertFalse(self.out.exists())
        self.assertTrue(list(self.dest.glob(".failed-*")))
        meta = json.loads(self.meta.read_bytes())
        self.assertEqual(meta["rc"], 1)
        self.assertNotIn("sha256", meta)
        self.assertEqual(meta["reason"], "verification")

    def test_metadata_required_private_distinct_and_exclusive(self):
        with self.writer():
            cmd = self.command()
            i = cmd.index("--metadata")
            p = subprocess.run(cmd[:i] + cmd[i+2:], cwd="/", env=ENV, capture_output=True)
            self.assertEqual(p.returncode, 1)
            self.assertFalse(p.stderr)
            self.run_cli(metadata=self.src / "other.json")
            self.run_cli(metadata=self.out)
            self.meta.write_text("keep")
            self.run_cli(metadata=self.meta)
            self.assertEqual(self.meta.read_text(), "keep")
            self.meta.unlink()
            self.meta.symlink_to(self.db)
            self.run_cli(metadata=self.meta)
            self.assertTrue(self.meta.is_symlink())
            self.assertFalse(self.out.exists())

    def test_busy_deadline(self):
        with self.writer("DELETE", "busy"):
            result = self.run_cli(mode="DELETE", seconds="1")
            self.assertEqual(result["reason"], "timeout")
            self.assertEqual(json.loads(self.meta.read_bytes())["rc"], 1)
        self.assertFalse(self.out.exists())

    def test_nested_mount_refused(self):
        child = self.src / "child"
        child.mkdir()
        with self.writer(), self.synthetic_bind(child, child):
            self.run_cli()
        self.assertFalse(self.out.exists())

    def test_destination_cannot_alias_source_tree(self):
        child = self.src / "child"
        child.mkdir(mode=0o700)
        with self.writer(), self.synthetic_bind(child, self.dest):
            self.run_cli()
            self.assertFalse(list(child.iterdir()), "even a failure receipt would write into source")

    def test_stale_output_wal_fails(self):
        with self.writer():
            path = Path(str(self.out) + "-wal")
            path.write_bytes(b"keep")
            self.run_cli()
            self.assertFalse(self.out.exists())
            self.assertEqual(path.read_bytes(), b"keep")

    def test_commit_race_publishes_exactly_once(self):
        with self.writer(action="write"), concurrent.futures.ThreadPoolExecutor(2) as pool:
            def invoke():
                return subprocess.run(self.command(), capture_output=True, timeout=12, cwd="/", env=ENV)
            before = MOUNTS.read_bytes()
            jobs = [pool.submit(invoke) for _ in range(2)]
            results = [job.result() for job in jobs]
            self.assertEqual(before, MOUNTS.read_bytes())
            self.assertEqual(sorted(p.returncode for p in results), [0, 1])
            self.assertTrue(all(not p.stderr for p in results))
            self.assertEqual(sorted(json.loads(p.stdout)["status"] for p in results), ["failed", "ok"])
            self.assertEqual(self.out.stat().st_nlink, 1)
            self.restored(2)

    def test_inherited_descriptor_released_before_lock_wait(self):
        with self.writer("DELETE", "busy"):
            r, w = os.pipe()
            self.addCleanup(os.close, r)
            with subprocess.Popen(self.command(mode="DELETE", seconds="2"), pass_fds=(w,), stdin=w,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=ENV, cwd="/") as p:
                os.close(w)
                self.assertTrue(select.select([r], [], [], 1)[0])
                self.assertEqual(os.read(r, 1), b"")
                self.assertIsNone(p.poll())
                out, err = p.communicate(timeout=6)
                self.assertFalse(err)
                self.assertEqual(json.loads(out)["reason"], "timeout")

    def test_requires_root_and_isolated_python(self):
        with self.writer():
            cmd = self.command()
            p = subprocess.run([*cmd[:1], "-IB", *cmd[2:]], cwd="/", env=ENV, capture_output=True)
            self.assertEqual(p.returncode, 1)
            self.assertFalse(p.stderr)
            self.assertEqual(json.loads(p.stdout)["reason"], "refused")
            # Feed via stdin so the non-root test does not require access to this checkout.
            p = subprocess.run([*cmd[:2], "-", *cmd[3:]], input=CLI.read_bytes(),
                               user=self.user.pw_uid, group=self.user.pw_gid, extra_groups=(),
                               cwd="/", env=ENV, capture_output=True)
            self.assertEqual(p.returncode, 1)
            self.assertFalse(p.stderr)
            self.assertEqual(json.loads(p.stdout)["reason"], "refused")
            self.assertFalse(list(self.dest.iterdir()))

    def test_destination_sidecar_appearing_during_capture(self):
        with self.writer(action="write"):
            with subprocess.Popen(self.command(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  cwd="/", env=ENV) as p:
                end = time.monotonic() + 4
                while not list(self.dest.glob(".failed-*")) and time.monotonic() < end:
                    time.sleep(.005)
                self.assertIsNone(p.poll())
                Path(str(self.out) + "-shm").write_bytes(b"keep")
                out, err = p.communicate(timeout=10)
                self.assertFalse(err)
                self.assertEqual(json.loads(out)["status"], "failed")
                self.assertFalse(self.out.exists())


if __name__ == "__main__":
    if (sys.argv[1:] != ["--isolated-dev"] or os.geteuid() != 0
            or [n for _, n in socket.if_nameindex()] != ["lo"]
            or os.readlink("/proc/self/ns/mnt") == os.readlink("/proc/1/ns/mnt")
            or any(t.startswith(("shared:", "master:", "propagate_from:"))
                   for line in MOUNTS.read_text().splitlines() for t in line.split(" - ")[0].split()[6:])):
        sys.exit("Requires isolated DEV namespace; see README")
    os.umask(0o077)
    unittest.main(argv=[sys.argv[0]])
