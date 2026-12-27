"""Opt-in DEV tests. Run this file directly in an outer private namespace (README)."""
import concurrent.futures
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import pwd
import runpy
import select
import shutil
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager, redirect_stdout


CLI = Path(__file__).absolute().with_name("sqlite_snapshot.py")
MOUNTS = Path("/proc/self/mountinfo")
ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
GIB = 1024**3

# Static probe prepended to the synthetic CLI only. Inspect our own launches before
# exec and our own argv after forwarding. Never render a command or config on failure.
AUDIT = r"""
import fcntl, os, stat, sys
def check_forwarded(tail):
    if len(tail) == 2:
        cfg, program = tail
    elif len(tail) == 4:
        cfg, image, program, role = tail
    else:
        role, image, cfg = tail
        program = None
    if program is not None:
        assert program.startswith("__name__ = 'isolated_worker'\n")
    if len(tail) != 2:
        assert role in ('capture', 'verify') and image.isdecimal() and image != cfg
        assert stat.S_ISREG(os.fstat(int(image)).st_mode)
    assert cfg.isdecimal() and int(cfg) > 2
    assert fcntl.fcntl(int(cfg), fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY
    assert fcntl.fcntl(int(cfg), fcntl.F_GET_SEALS) == (
        fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL)
def check_launch(event, args):
    if event not in ('subprocess.Popen', 'os.exec'):
        return
    _, cmd, *rest = args
    assert rest[-1] == {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'}
    assert not any(arg.startswith(('{', '[', '--reuid', '--regid')) for arg in cmd)
    if cmd[0] == '/usr/bin/mount':
        assert all(not part.startswith(('uid=', 'gid=')) or part in ('uid=0', 'gid=0')
                   for arg in cmd for part in arg.split(','))
        assert cmd[-1] == '.'
    else:
        assert cmd[0] in ('/usr/bin/timeout', '/usr/bin/setpriv')
        i = cmd.index('-c')
        assert cmd[i-2:i] == ['/usr/bin/python3', '-ISB']
        if cmd[0] == '/usr/bin/setpriv':
            assert cmd[1:i-2] == ['--no-new-privs', '--inh-caps=-all', '--ambient-caps=-all', '--']
        else:
            assert cmd[1:3] == ['-k', '1s'] and cmd[3].endswith('s') and 0 < float(cmd[3][:-1]) <= 901
            assert cmd[4:i-2] in ([], ['/usr/bin/unshare', '--net', '--pid', '--fork',
                   '--kill-child=KILL', '--mount', '--propagation', 'private', '--mount-proc', '--'])
        check_forwarded(cmd[i+2:])
sys.addaudithook(check_launch)
if __name__ == 'isolated_worker':
    assert os.environ == {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'}
    check_forwarded(sys.argv[1:])
"""


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()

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

LARGE_WRITER = """
import sqlite3, sys
c = sqlite3.connect(sys.argv[1], isolation_level=None)
c.execute('PRAGMA page_size=4096')
c.executescript('''CREATE TABLE parent(id INTEGER PRIMARY KEY);
CREATE TABLE child(ref INTEGER REFERENCES parent(id), data BLOB);
INSERT INTO parent VALUES(1); BEGIN;''')
c.executemany('INSERT INTO child VALUES(1,zeroblob(?))', [(1048576,)] * 672)
c.execute('COMMIT')
assert c.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',)
c.execute('PRAGMA wal_autocheckpoint=0')
c.execute('INSERT INTO child VALUES(1,zeroblob(4718592))')
c.execute('BEGIN IMMEDIATE')
c.execute('INSERT INTO child VALUES(1,NULL)')
print('ready', flush=True)
sys.stdin.readline()
c.rollback()
c.close()
"""


@unittest.skipUnless(__name__ == "__main__", "explicit isolated DEV invocation required")
class Snapshot(unittest.TestCase):
    def setUp(self):
        self.assertTrue(CLI.is_file(), "operator CLI missing")
        temp = tempfile.TemporaryDirectory()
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
    def writer(self, mode="WAL", action=None, program=WRITER):
        with subprocess.Popen(
            ["/usr/bin/python3", "-ISB", "-c", program, self.db, mode],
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
        return {p.name: (digest(p), p.stat().st_ino, p.stat().st_mtime_ns) for p in self.src.iterdir()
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
        p = subprocess.run(cmd, capture_output=True, timeout=int(options.get("seconds", 6)) + 6, cwd="/", env=ENV)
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
            self.assertEqual(meta["sha256"], digest(self.out))
            self.assertEqual(meta["rc"], 0)
            self.assertEqual((meta["integrity_check"], meta["foreign_key_errors"]), ("ok", 0))
            self.assertEqual(meta["deadline_seconds"], int(options.get("seconds", 6)))
            self.assertTrue(meta["source"]["uid"] == self.user.pw_uid)
            self.assertTrue(meta["source"]["gid"] == self.user.pw_gid)
            self.assertTrue(meta["source"]["inode"] == self.db.stat().st_ino)
            self.assertTrue(meta["output"]["inode"] == self.out.stat().st_ino)
            self.assertEqual(meta["output"]["uid"], 0)
            self.assertEqual(meta["output"]["bytes"], self.out.stat().st_size)
            self.assertTrue({"page_count", "page_size"} <= meta.keys())
            self.assertEqual(meta["page_count"] * meta["page_size"], self.out.stat().st_size)
            self.assertTrue({"ro", "nosuid", "nodev", "noexec", "nosymfollow"} <= set(meta["mount_flags"]))
            self.assertNotIn("rw", meta["mount_flags"])
            self.assertTrue(meta["bind_mount_id"] > 0)
            self.assertTrue(meta["bind_mount_id"] != meta["pre_bind_mount_id"])
            self.assertEqual(set(meta["sidecars"]), {"wal", "shm"} if options.get("mode") != "DELETE" else set())
            self.assertNotIn(b"/", self.meta.read_bytes())
            st = self.meta.lstat()
            self.assertEqual((st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode), st.st_nlink), (0, 0, 0o600, 1))
            st = self.out.lstat()
            self.assertEqual((st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode), st.st_nlink), (0, 0, 0o600, 1))
            with self.out.open("rb") as file:
                self.assertEqual(file.read(20)[18:20], b"\x01\x01")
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

    def test_internal_launches_do_not_forward_identities(self):
        probe = self.src.parent / "audit_cli.py"
        probe.write_text(AUDIT + CLI.read_text())
        with self.writer(action="write"):
            cmd = self.command()
            cmd[2] = str(probe)
            before = self.hashes()
            p = subprocess.run(cmd, capture_output=True, timeout=12, cwd="/", env=ENV)
            self.assertTrue(p.returncode == 0 and not p.stderr and p.stdout == b'{"status":"ok"}\n',
                            "internal forwarding failed privacy checks")
            self.assertTrue(self.hashes() == before)
            self.assertTrue(set(self.dest.iterdir()) == {self.meta, self.out})
            self.restored(2)

    def test_bad_supervisor_reply_never_reaches_console(self):
        probe = self.src.parent / "reply_cli.py"
        cmd = self.command()
        cmd[2] = str(probe)
        for reply in ('print(json.dumps(dict(status="ok", extra="unexpected")))',
                      'print(json.dumps(dict(status="failed", reason="unexpected")))',
                      'print("unexpected", file=sys.stderr); print(json.dumps(dict(status="ok")))'):
            probe.write_text(CLI.read_text() + "\ndef supervisor():\n    " + reply + "\n")
            p = subprocess.run(cmd, capture_output=True, timeout=12, cwd="/", env=ENV)
            self.assertTrue(p.returncode == 1 and not p.stderr and
                            p.stdout == b'{"status":"failed","reason":"refused"}\n',
                            "unexpected diagnostic forwarded")
        self.assertFalse(list(self.dest.iterdir()))

    def test_config_descriptor_is_private_sealed_bounded_and_consumed(self):
        ops = runpy.run_path(str(CLI))
        self.assertTrue({"read_config", "config_fd"} <= ops.keys())
        a = dict(source=str(self.db), output=str(self.out), metadata=str(self.meta),
                 uid=self.user.pw_uid, gid=self.user.pw_gid, mode="WAL", timeout=6,
                 deadline=time.monotonic() + 6)
        with ops["config_fd"]("snapshot", a) as fd:
            self.assertFalse(os.get_inheritable(fd))
            st = os.fstat(fd)
            self.assertTrue(st.st_uid == st.st_gid == st.st_nlink == 0 and stat.S_IMODE(st.st_mode) == 0o400)
            self.assertEqual(fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE, os.O_RDONLY)
            self.assertEqual(fcntl.fcntl(fd, fcntl.F_GET_SEALS), ops["SEALS"])
            received = os.dup(fd)
            self.assertTrue(ops["read_config"]("snapshot", received) == a)
            with self.assertRaises(OSError):
                os.fstat(received)
            with self.assertRaises(ValueError):
                ops["read_config"]("capture", os.dup(fd))
        with self.assertRaises(OSError):
            os.fstat(fd)
        self.assertFalse(list(self.dest.iterdir()))

    def test_reject_bad_config_without_disclosing_data(self):
        ops = runpy.run_path(str(CLI))
        self.assertTrue({"read_config", "config_fd"} <= ops.keys())
        a = dict(source=str(self.db), output=str(self.out), metadata=str(self.meta),
                 uid=self.user.pw_uid, gid=self.user.pw_gid, mode="WAL", timeout=6,
                 deadline=time.monotonic() + 6)
        with ops["config_fd"]("snapshot", a) as fd:
            data = os.pread(fd, os.fstat(fd).st_size, 0)
        def reject(payload, *, seals=ops["SEALS"], writable=False):
            tmp = os.memfd_create("test", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
            try:
                os.fchmod(tmp, 0o400)
                os.write(tmp, payload)
                fcntl.fcntl(tmp, fcntl.F_ADD_SEALS, seals)
                other = os.dup(tmp) if writable else os.open(f"/proc/self/fd/{tmp}", os.O_RDONLY)
                with self.assertRaises(ValueError) as caught:
                    ops["read_config"]("snapshot", other)
                self.assertFalse(str(caught.exception))
                with self.assertRaises(OSError):
                    os.fstat(other)
            finally:
                os.close(tmp)
        reject(data, seals=0)
        reject(data, seals=ops["SEALS"] ^ fcntl.F_SEAL_WRITE)
        reject(data, writable=True)
        for bad in (b"", b"[]", b"\xff", b"{" * 1024, data[:-1], data + b"\0", data + b" " * 65536,
                    data.replace(b'"timeout":6', b'"timeout":true'),
                    data.replace(b'"timeout":6', b'"timeout":6,"timeout":6'),
                    data.replace(b'"WAL"', b'"OTHER"')):
            reject(bad)
        with self.assertRaises(ValueError):
            ops["read_config"]("snapshot", os.open(self.dest, os.O_DIRECTORY))
        with self.assertRaises(TimeoutError):
            with ops["config_fd"]("snapshot", dict(a, deadline=time.monotonic()-1)):
                self.fail("expired configuration accepted")

    def test_verifier_itself_reports_checks(self):
        ops = runpy.run_path(str(CLI))
        fd = os.memfd_create("test", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
        self.addCleanup(os.close, fd)
        db = sqlite3.connect(":memory:")
        try:
            db.execute("CREATE TABLE t(x)")
            os.write(fd, db.serialize())
        finally:
            db.close()
        fcntl.fcntl(fd, fcntl.F_ADD_SEALS, ops["SEALS"])
        with redirect_stdout(io.StringIO()) as out:
            ops["verify"](fd)
        report = json.loads(out.getvalue())
        self.assertTrue(report.get("integrity_check") == "ok" and report.get("foreign_key_errors") == 0)

    def test_isolation_config_rejects_malformed_identities(self):
        ops = runpy.run_path(str(CLI))
        with self.writer():
            src = os.open(self.src, os.O_DIRECTORY)
            self.addCleanup(os.close, src)
            a = dict(uid=self.user.pw_uid, gid=self.user.pw_gid, mode="WAL", source=str(self.db),
                     parent=os.readlink("/proc/self/ns/mnt"), src=ops["identity"](src), timeout=6,
                     deadline=time.monotonic() + 6)
            a["ids"] = ops["companions"](a, src)
            for change in (dict(ids=a["ids"][:1]), dict(src=a["src"][:2]), dict(uid=True),
                           dict(parent="invalid"), dict(dest=a["src"]), dict(deadline=float("nan")),
                           dict(ids=[a["ids"][0]] * 3), dict(ids=[*a["ids"][:2], [False, 1]])):
                with self.assertRaises(ValueError):
                    with ops["config_fd"]("isolate-capture", dict(a, **change)):
                        self.fail("malformed identity accepted")

    def test_header_only_wal_refused(self):
        with self.writer():
            path = Path(str(self.db) + "-wal")
            self.assertEqual(path.stat().st_size, 0)
            path.write_bytes(bytes(32))  # synthetic fixture only
            before = self.hashes()
            self.assertEqual(self.run_cli()["reason"], "preflight")
            self.assertFalse(self.out.exists())
            self.assertTrue(self.hashes() == before)

    def test_source_mapping_matches_original_main_and_logical_image(self):
        with self.writer(action="write"):
            initial = self.db.stat()
            self.run_cli(ok=True)
            meta = json.loads(self.meta.read_bytes())
            self.assertEqual(meta["source"]["bytes"], initial.st_size)
            self.assertEqual(meta["source"]["mode"], initial.st_mode)
            self.assertEqual(meta["source"]["permissions"], stat.S_IMODE(initial.st_mode))
            self.assertEqual(meta["source"]["mtime_ns"], initial.st_mtime_ns)
            self.assertGreater(meta["output"]["bytes"], initial.st_size)
            self.assertEqual(meta["page_size"], 1024)
            with sqlite3.connect(self.out.as_uri() + "?mode=ro", uri=True) as db:
                self.assertEqual(meta["page_count"], db.execute("PRAGMA page_count").fetchone()[0])
            db.close()

    def separate_source(self):
        private = self.src.parent / "root-source"
        private.mkdir()
        private.chmod(0o711)
        self.src = self.src.rename(private / self.src.name)
        self.db = self.src / self.db.name
        return private

    def test_source_under_root_only_ancestor_fails_closed(self):
        private = self.separate_source()
        with self.writer(action="write"):
            before = self.hashes()
            private.chmod(0o700)
            try:
                result = self.run_cli()
                self.assertEqual(result["reason"], "source_access")
                self.assertEqual(json.loads(self.meta.read_bytes())["reason"], "source_access")
                self.assertFalse(self.out.exists())
                self.assertEqual(self.hashes(), before)
                self.assertEqual(stat.S_IMODE(private.stat().st_mode), 0o700)
            finally:
                private.chmod(0o711)

    def test_delete_0750_ancestor_service_owner(self):
        private = self.separate_source()
        os.chown(private, self.user.pw_uid, 0)
        private.chmod(0o750)
        with self.writer("DELETE"):
            before = self.hashes()
            self.run_cli(ok=True, mode="DELETE")
            self.assertEqual(self.hashes(), before)

    def test_root_owned_open_delete_is_ineligible_even_with_service_ancestor(self):
        private = self.separate_source()
        os.chown(private, self.user.pw_uid, self.user.pw_gid)
        private.chmod(0o750)
        writer = """
import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.executescript('PRAGMA page_size=4096; CREATE TABLE t(x); INSERT INTO t VALUES(zeroblob(13000));')
print('ready', flush=True)
sys.stdin.readline()
db.close()
"""
        with self.writer("DELETE", program=writer):
            self.assertEqual(self.db.stat().st_size, 20 * 1024)
            self.assertFalse(Path(str(self.db) + "-journal").exists())
            os.chown(self.db, 0, 0)
            os.chown(self.src, 0, 0)
            before = self.hashes()
            self.assertEqual(self.run_cli(mode="DELETE", uid=0, gid=0)["reason"], "refused")
            self.assertFalse(list(self.dest.iterdir()))
            self.assertEqual(self.run_cli(mode="DELETE")["reason"], "preflight")
            self.assertEqual(self.hashes(), before)
            self.assertFalse(self.out.exists())

    def test_delete_0750_ancestor_primary_group(self):
        private = self.separate_source()
        os.chown(private, 0, self.user.pw_gid)
        private.chmod(0o750)
        with self.writer("DELETE"):
            self.run_cli(ok=True, mode="DELETE")

    def test_delete_0750_ancestor_acl_search_only(self):
        private = self.separate_source()
        # Linux POSIX ACL: owner rwx, named service user --x, group r-x, mask r-x, other ---.
        entries = [(1, 7, -1), (2, 1, self.user.pw_uid), (4, 5, -1), (16, 5, -1), (32, 0, -1)]
        acl = struct.pack("<I", 2) + b"".join(struct.pack("<HHi", *entry) for entry in entries)
        os.setxattr(private, "system.posix_acl_access", acl)
        self.assertEqual(stat.S_IMODE(private.stat().st_mode), 0o750)
        with self.writer("DELETE"):
            self.run_cli(ok=True, mode="DELETE")
            self.assertEqual(os.getxattr(private, "system.posix_acl_access"), acl)

    def test_delete_0750_unrelated_group_and_parent_without_read_refused(self):
        private = self.separate_source()
        with self.writer("DELETE"):
            before = self.hashes()
            for path, mode in ((private, 0o750), (self.src, 0o100), (self.src, 0o400)):
                previous = stat.S_IMODE(path.stat().st_mode)
                path.chmod(mode)
                try:
                    self.assertEqual(self.run_cli(mode="DELETE")["reason"], "source_access")
                    self.assertFalse(self.out.exists())
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)
                finally:
                    path.chmod(previous)
            self.assertEqual(self.hashes(), before)

    def test_wal_read_access_required_for_main_and_each_sidecar(self):
        with self.writer(action="write"):
            before = self.hashes()
            for suffix in ("", "-wal", "-shm"):
                path = Path(str(self.db) + suffix)
                previous = stat.S_IMODE(path.stat().st_mode)
                path.chmod(0o200)
                try:
                    self.assertEqual(self.run_cli()["reason"], "source_access")
                    self.assertFalse(self.out.exists())
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o200)
                finally:
                    path.chmod(previous)
            self.assertEqual(self.hashes(), before)

    def test_worker_mounts_and_stage_headroom(self):
        # Inspect actual namespaces after setpriv in place of SQLite, without opening the DB.
        ops = runpy.run_path(str(CLI))
        program = "__name__ = 'isolated_worker'\n" + CLI.read_text() + """
def worker():
    a = read_config(sys.argv[1], int(sys.argv[3]))
    assert os.geteuid() == a['uid'] and os.getegid() == a['gid']
    assert 'output' not in a and 'metadata' not in a and 'dest' not in a
    assert set(os.listdir('/proc/self/fd')) >= {'0', '1', '2', sys.argv[2]}
    assert len(os.listdir('/proc/self/fd')) == 5  # plus listdir itself
    src = Path(a['source']).parent
    records = source_mount(src, private=True)
    assert len(records) == 1 and b'ro' in records[0][1]
    if sys.argv[1] == 'verify':
        assert not os.access(src, os.X_OK)
        assert not os.access(a['source'], os.R_OK)
    else:
        assert os.access(a['source'], os.R_OK)
        assert 1024**3 < os.statvfs(STAGE).f_blocks * os.statvfs(STAGE).f_frsize <= 1024**3 + 64 * 1024**2
        os.write(int(sys.argv[2]), json.dumps([records[0][0], sorted(f.decode() for f in records[0][1])]).encode())
    if sys.argv[1] == 'verify':
        print('{}')
"""
        with self.writer():
            fd = os.memfd_create("test")
            self.addCleanup(os.close, fd)
            src = os.open(self.src, os.O_DIRECTORY)
            self.addCleanup(os.close, src)
            dest = os.open(self.dest, os.O_DIRECTORY)
            self.addCleanup(os.close, dest)
            a = dict(uid=self.user.pw_uid, gid=self.user.pw_gid, mode="WAL", source=str(self.db),
                     output=str(self.out), parent=os.readlink("/proc/self/ns/mnt"), src=ops["identity"](src),
                     timeout=6)
            a["ids"] = ops["companions"](a, src)
            for capture in (False, True):
                with self.subTest(capture=capture):
                    a["deadline"] = time.monotonic() + 6
                    try:
                        proof = ops["run_worker"](a, fd, program, capture, dest)
                    except ValueError:
                        self.fail("worker source isolation or tmpfs headroom missing")
                    if capture:
                        self.assertTrue([proof["bind_mount_id"], proof["mount_flags"]] ==
                                        json.loads(os.pread(fd, 1024, 0)))

    def test_root_only_output_ancestors_are_supported(self):
        with self.writer(action="write"):
            self.dest = self.dest / "trusted"
            self.dest.mkdir(mode=0o700)
            self.out = self.dest / "out.db"
            self.meta = self.dest / "result.json"
            self.run_cli(ok=True)
            self.restored(2)

    def test_image_and_budget_boundaries(self):
        ops = runpy.run_path(str(CLI))
        self.assertTrue("image_size" in ops)
        self.assertEqual(ops["image_size"](262144, 4096), GIB)
        with self.assertRaises(ValueError):
            ops["image_size"](262145, 4096)
        self.assertEqual(ops["image_size"](16384, 65536), GIB)
        for pages, size in ((0, 4096), (1, 0), (1, 1025), (1, 256), (1, 131072)):
            with self.assertRaises(ValueError):
                ops["image_size"](pages, size)
        self.assertTrue("reserve" in ops)
        ops["reserve"](12 * GIB, 12 * GIB, preflight=True)
        for ram, disk in ((12 * GIB - 1, 13 * GIB), (13 * GIB, 12 * GIB - 1)):
            with self.assertRaises(ops["CapacityError"]):
                ops["reserve"](ram, disk, preflight=True)
        for ram, disk in ((8 * GIB, 13 * GIB), (13 * GIB, 8 * GIB)):
            with self.assertRaises(ops["CapacityError"]):
                ops["reserve"](ram, disk)

    def test_worker_memory_and_file_limits(self):
        # Apply irreversible process limits in fresh children, never in the test runner.
        check = """
import resource, sqlite3, sys
ops = {'__name__': 'limits_test'}
exec(sys.stdin.read(), ops)
assert 'limit_worker' in ops
size = int(sys.argv[1])
ops['limit_worker'](size)
assert resource.getrlimit(resource.RLIMIT_AS) == (2 * size + 256 * 1024**2,) * 2
assert resource.getrlimit(resource.RLIMIT_FSIZE) == (1024**3,) * 2
with sqlite3.connect(':memory:') as db:
    assert db.execute('PRAGMA hard_heap_limit').fetchone() == (size + 128 * 1024**2,)
"""
        for size in (0, GIB):
            p = subprocess.run(["/usr/bin/python3", "-ISB", "-c", check, str(size)],
                               input=CLI.read_bytes(), capture_output=True, timeout=5,
                               user=self.user.pw_uid, group=self.user.pw_gid, extra_groups=(),
                               cwd="/", env=ENV)
            self.assertEqual(p.returncode, 0, "missing or incorrect worker limits")

    @contextmanager
    def destination_tmpfs(self, size):
        before = MOUNTS.read_bytes()
        subprocess.run(["/usr/bin/mount", "-nic", "-t", "tmpfs", "-o",
                        f"size={size},mode=0700,nosuid,nodev,noexec", "tmpfs", self.dest],
                       check=True, env=ENV, capture_output=True)
        try:
            yield
        finally:
            subprocess.run(["/usr/bin/umount", "-nic", self.dest], check=True, env=ENV, capture_output=True)
            self.assertEqual(MOUNTS.read_bytes(), before)

    def test_small_tmpfs_refused_before_capture(self):
        with self.writer(), self.destination_tmpfs("4M"):
            self.assertEqual(self.run_cli()["reason"], "capacity")
            self.assertEqual(json.loads(self.meta.read_bytes())["reason"], "capacity")
            self.assertFalse(self.out.exists())

    def test_guard_during_busy_capture(self):
        with self.writer("DELETE", "busy"), self.destination_tmpfs("13G"), subprocess.Popen(
            self.command(mode="DELETE"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd="/", env=ENV
        ) as p:
            # A tmpfs size is a ceiling; this simulates pressure without filling the disk.
            end = time.monotonic() + 3
            while not list(self.dest.glob(".failed-*")) and time.monotonic() < end:
                time.sleep(.005)
            time.sleep(.3)
            self.assertIsNone(p.poll())
            subprocess.run(["/usr/bin/mount", "-nic", "-o", "remount,size=4M", self.dest],
                           check=True, env=ENV, capture_output=True)
            out, err = p.communicate(timeout=9)
            self.assertEqual((p.returncode, err), (1, b""))
            self.assertEqual(json.loads(out)["reason"], "capacity")
            self.assertFalse(self.out.exists())

    def test_deadline_before_publication_writes_no_blocks(self):
        ops = runpy.run_path(str(CLI))
        d = os.open(self.dest, os.O_DIRECTORY)
        self.addCleanup(os.close, d)
        fd = os.memfd_create("test")
        self.addCleanup(os.close, fd)
        os.write(fd, b"synthetic")
        with self.assertRaises(TimeoutError):
            ops["publish"](d, self.out.name, fd, "unused", time.monotonic() - 1, "0" * 64)
        self.assertFalse(list(self.dest.iterdir()))

    def test_verifier_digest_mismatch_cannot_publish(self):
        ops = runpy.run_path(str(CLI))
        d = os.open(self.dest, os.O_DIRECTORY)
        self.addCleanup(os.close, d)
        fd = os.memfd_create("test")
        self.addCleanup(os.close, fd)
        os.write(fd, b"synthetic")
        with self.assertRaises(ValueError):
            ops["publish"](d, self.out.name, fd, "unused", time.monotonic() + 6, "0" * 64)
        self.assertFalse(self.out.exists())

    def large_image(self):
        """One opt-in invocation only; run separately under an external DEV reserve monitor."""
        ram = int(next(l.split()[1] for l in Path("/proc/meminfo").read_text().splitlines()
                       if l.startswith("MemAvailable:"))) * 1024
        self.assertGreater(ram, 15 * GIB)
        self.assertGreater(shutil.disk_usage(self.dest).free, 13 * GIB)
        self.assertGreater(shutil.disk_usage("/").free, 10 * GIB)
        with self.writer(program=LARGE_WRITER):
            self.assertGreater(self.db.stat().st_size, 661 * 1024**2)
            wal_size = Path(str(self.db) + "-wal").stat().st_size
            self.assertGreater(wal_size, 4 * 1024**2)
            before = self.hashes()
            self.assertEqual(set(before), {self.db.name + suffix for suffix in ("", "-wal", "-shm")})
            started = time.monotonic()
            self.run_cli(ok=True, seconds="90")
            self.assertEqual(before, self.hashes())
            self.assertEqual(set(self.dest.iterdir()), {self.out, self.meta})
            self.assertGreater(self.out.stat().st_size, 661 * 1024**2)
            meta = json.loads(self.meta.read_bytes())
            self.assertEqual(meta["source"]["bytes"], self.db.stat().st_size)
            self.assertGreater(meta["output"]["bytes"], meta["source"]["bytes"])
            self.assertEqual(meta["source"]["mtime_ns"], self.db.stat().st_mtime_ns)
            self.assertEqual(meta["source"]["mode"], self.db.stat().st_mode)
            db = sqlite3.connect(self.out.as_uri() + "?mode=ro", uri=True)
            try:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM child").fetchone()[0], 673)
                self.assertEqual(db.execute("SELECT length(data) FROM child WHERE rowid=673").fetchone(),
                                 (4718592,))
                self.assertEqual(db.execute("PRAGMA page_count").fetchone()[0],
                                 json.loads(self.meta.read_bytes())["page_count"])
            finally:
                db.close()
            print("LARGE main", self.db.stat().st_size, "WAL", wal_size, "out", self.out.stat().st_size,
                  "pages", meta["page_count"], "wall including checks",
                  round(time.monotonic() - started, 2), "source unchanged, one output + metadata", flush=True)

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
            for flags in ("-IB", "-IS", "-SB", "-ISBO"):
                p = subprocess.run([*cmd[:1], flags, *cmd[2:]], cwd="/", env=ENV, capture_output=True)
                self.assertEqual(p.returncode, 1, flags)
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
    if (sys.argv[1:] not in (["--isolated-dev"], ["--isolated-dev", "--large"]) or os.geteuid() != 0
            or [n for _, n in socket.if_nameindex()] != ["lo"]
            or os.readlink("/proc/self/ns/mnt") == os.readlink("/proc/1/ns/mnt")
            or any(t.startswith(("shared:", "master:", "propagate_from:"))
                   for line in MOUNTS.read_text().splitlines() for t in line.split(" - ")[0].split()[6:])):
        sys.exit("Requires isolated DEV namespace; see README")
    os.umask(0o077)
    unittest.main(argv=[sys.argv[0], "Snapshot.large_image"] if "--large" in sys.argv else [sys.argv[0]])
