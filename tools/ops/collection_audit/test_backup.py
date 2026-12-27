"""Explicit opt-in, synthetic Linux integration tests. No operational paths are opened."""
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest


PY = ["/usr/bin/python3.13", "-ISB"]
NS = ["/usr/bin/unshare", "--mount", "--propagation", "private", "--net", "--ipc",
      "--pid", "--fork", "--kill-child", "--mount-proc"]
TOOL = Path(__file__).with_name("backup.py")
LIVE = "/var/lib/surebet-server/collection-ops/audit.sqlite3"
SERVICE = Path("/tmp/fixture")
DB = SERVICE / "collection-ops/audit.sqlite3"
OUT = Path("/tmp/out")
SCRIPT = Path("/tmp/subject.py")
ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}


def mounts():
    return Path("/proc/self/mountinfo").read_bytes()


def private(parent):
    if (os.getpid() != 1 or os.stat("/proc/self/ns/mnt").st_ino == parent
            or any(line.split(b" - ")[0].split()[6:] for line in mounts().splitlines())):
        raise RuntimeError("private namespace required")


def mount(*args):
    subprocess.run(["/usr/bin/mount", "-nic", *args], check=True)


# The fixture generator is deliberately separate from the tested code. Its only
# writable directory is the empty synthetic input. A checker gets a RO view.
FIXTURE = """
import os, sys
with open(int(sys.argv[1])) as f:
    s = dict(line.split(':', 1) for line in f if ':' in line)
assert all(int(s[k], 16) == 0 for k in ('CapAmb','CapInh','CapPrm','CapEff','CapBnd'))
assert not os.getgroups() and int(s['NoNewPrivs']) == 1
import sqlite3
kind = sys.argv[2]
if kind == 'check':
    assert os.statvfs('/data').f_flag & os.ST_RDONLY
    c = sqlite3.connect('file:/data/audit.sqlite3?mode=ro', uri=True)
    c.execute('PRAGMA query_only=ON')
    assert c.execute('SELECT event FROM audit').fetchall() == [('synthetic',)]
    assert c.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
else:
    c = sqlite3.connect('/data/audit.sqlite3')
    if kind == 'wal':
        assert c.execute('PRAGMA journal_mode=wal').fetchone() == ('wal',)
    c.execute('CREATE TABLE IF NOT EXISTS audit (event TEXT NOT NULL)')
    if kind == 'wrong':
        c.execute('CREATE TABLE other (x)')
    c.execute("INSERT INTO audit VALUES ('synthetic')")
    c.commit()
    if kind == 'crash':
        c.execute('PRAGMA cache_size=3')
        c.execute('BEGIN IMMEDIATE')
        c.executemany('INSERT INTO audit VALUES (?)', [('x'*1000,)]*128)
        os._exit(0)
c.close()
"""


def fixture(parent, kind):
    private(parent)
    os.umask(0o077)
    jail = Path("/tmp/jail")
    mount("-t", "tmpfs", "-o", "mode=0700,size=2M,nosuid,nodev,noexec", "tmpfs", jail)
    files = ["/lib64/ld-linux-x86-64.so.2", "/usr/bin/python3.13", "/usr/bin/setpriv",
             "/usr/lib/python3.13"]
    files += ["/lib/x86_64-linux-gnu/" + n for n in
              ("libcap-ng.so.0", "libm.so.6", "libz.so.1", "libexpat.so.1", "libc.so.6", "libsqlite3.so.0")]
    for path in files:
        dest = jail / path[1:]
        dest.parent.mkdir(parents=True, exist_ok=True)
        if Path(path).is_dir():
            dest.mkdir()
        else:
            dest.touch()
        mount("--bind", path, dest)
        mount("-o", "remount,bind,ro,nosuid,nodev", dest, dest)
    data = jail / "data"
    data.mkdir()
    mount("--bind", OUT if kind == "check" else DB.parent, data)
    if kind == "check":
        mount("-o", "remount,bind,ro,nosuid,nodev,noexec", data, data)
    mount("-o", "remount,ro,nosuid,nodev,noexec", "tmpfs", jail)
    status = os.open("/proc/self/status", os.O_RDONLY)
    os.set_inheritable(status, True)
    os.chroot(jail)
    os.chdir("/")
    os.execve("/usr/bin/setpriv", ["setpriv", "--clear-groups", "--no-new-privs",
              "--bounding-set=-all", "--ambient-caps=-all", "--inh-caps=-all",
              *PY, "-c", FIXTURE, str(status), kind], {})


def pins():
    service, parent, db = (p.stat() for p in (SERVICE, DB.parent, DB))
    return [service.st_dev, service.st_ino, service.st_uid, service.st_gid,
            parent.st_dev, parent.st_ino, db.st_dev, db.st_ino]


def state():
    return {f.name: (s.st_dev, s.st_ino, s.st_size, s.st_ctime_ns, s.st_mtime_ns, s.st_mode)
            for f in DB.parent.iterdir() for s in [f.lstat()]}


def child(function, *args, cwd="/"):
    before = mounts()
    code = "import runpy,sys; runpy.run_path(sys.argv[1])[sys.argv[2]](int(input()),*sys.argv[3:])"
    r = subprocess.run([*NS, *PY, "-c", code, str(Path(__file__).absolute()), function,
                        *args], cwd=cwd, env=ENV, timeout=60,
                       input=b"%d\n" % os.stat("/proc/self/ns/mnt").st_ino)
    if mounts() != before or r.returncode:
        raise SystemExit(1)


@unittest.skipUnless(__name__ == "<run_path>" and os.getpid() == 1, "requires --isolated-dev")
class Audit(unittest.TestCase):
    def setUp(self):
        self.assertTrue(SCRIPT.is_file(), "missing dedicated backup CLI")
        DB.parent.mkdir()
        OUT.mkdir()
        self.addCleanup(os.rename, DB.parent, SERVICE / self._testMethodName)
        self.addCleanup(os.rename, OUT, OUT.with_name(self._testMethodName))
        child("fixture", {"test_wrong_schema": "wrong", "test_wal": "wal",
                          "test_crash": "crash"}.get(self._testMethodName, "normal"))

    def invoke(self, *, pin=None, dest=OUT, extra=(), coordinated=True, deadline="5",
               ok=False, late_failure=False):
        record = " ".join(map(str, pins() if pin is None else pin)) + "\n"
        args = [*PY, str(SCRIPT), "--destination", str(dest), "--deadline", deadline, *extra]
        if coordinated:
            args.append("--coordinated")
        old = state(), mounts()
        result = subprocess.run(args, input=record, cwd="/", env=ENV, text=True,
                                capture_output=True, timeout=10)
        self.assertTrue(old == (state(), mounts()), "source or mount change")
        self.assertTrue(not result.stderr, "unexpected diagnostic")
        self.assertEqual(result.returncode, 0 if ok else 1)
        expected = '{"status":"ok"}\n' if ok else '{"status":"failed"}\n'
        self.assertTrue(result.stdout == expected, "non-redacted result")
        if not ok and not late_failure:
            self.assertFalse((OUT / "audit.json").exists())

    def test_snapshot(self):
        self.invoke(ok=True)
        self.assertEqual({p.name for p in OUT.iterdir()}, {"audit.sqlite3", "audit.json"})
        child("fixture", "check")
        data, meta = OUT / "audit.sqlite3", OUT / "audit.json"
        for f in (data, meta):
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
            self.assertEqual(f.stat().st_nlink, 1)
        raw = meta.read_text()
        self.assertTrue("synthetic" not in raw and str(DB) not in raw)
        m = json.loads(raw)
        self.assertEqual((m["status"], m["rc"], m["mode"], m["sidecars"]), ("ok", 0, "DELETE", {}))
        self.assertTrue(m["sha256"] == hashlib.sha256(data.read_bytes()).hexdigest())
        self.assertTrue(m["source"]["inode"] == DB.stat().st_ino)
        self.assertTrue(m["source"] == m["source_after"])
        self.assertEqual(set(m["source"]), set(m["output"]))
        self.assertTrue(m["output"]["inode"] == data.stat().st_ino)
        self.assertEqual(m["page_count"] * m["page_size"], data.stat().st_size)
        self.assertEqual((m["integrity_check"], m["foreign_key_errors"]), ("ok", 0))
        self.assertTrue(m["pre_bind_mount_id"] != m["bind_mount_id"])
        self.assertTrue({"ro", "nosymfollow", "noexec", "nodev", "nosuid"} <= set(m["mount_flags"]))

    def test_contract(self):
        self.invoke(coordinated=False)
        self.invoke(extra=("--db", str(DB)))
        self.invoke(deadline="0")
        self.invoke(deadline="99999")
        self.invoke(pin=[])

    def instrument(self, check, **expect):
        # Observe only the disposable subject. No production switch or peer inspection.
        original = SCRIPT.read_text()
        try:
            self.assertEqual(original.count("def require(condition):"), 1)
            SCRIPT.write_text(original.replace("def require(condition):", check + "\ndef require(condition):"))
            self.invoke(**expect)
        finally:
            SCRIPT.write_text(original)

    def test_child_arguments(self):
        self.instrument('''
def watch(event, args):
    if event == "import" and args[0] == "sqlite3":
        if fcntl.fcntl(0, fcntl.F_GET_SEALS) != SEALS:
            raise ValueError
        if sys.argv[1] == "verify" and (Path("/src").exists() or fcntl.fcntl(4, fcntl.F_GET_SEALS) != SEALS):
            raise ValueError
    if event not in ("subprocess.Popen", "os.exec"):
        return
    app, argv = args[:2]
    env = args[-1]
    if env not in ({}, ENV):
        raise ValueError
    if app == "/usr/bin/setpriv":
        fixed = ["setpriv", "--clear-groups", "--no-new-privs", "--bounding-set=-all",
                 "--ambient-caps=-all", "--inh-caps=-all", *PY, "-"]
        if argv[:-1] != fixed or argv[-1] not in ("capture", "verify"):
            raise ValueError
    elif app == "/usr/bin/unshare":
        if argv[argv.index("-c")+2:] != [__file__]:
            raise ValueError
    elif any("inode" in arg or "device" in arg or "mount_id" in arg for arg in map(str, argv)):
        raise ValueError
sys.addaudithook(watch)
''', ok=True)

    def test_parent_swap_between_workers(self):
        self.instrument('''
def swap(event, args):
    if event == "fcntl.fcntl" and args[1] == fcntl.F_ADD_SEALS and os.getpid() != 1:
        DB.parent.rename(SERVICE / "hold")
        DB.parent.symlink_to("hold")
sys.addaudithook(swap)
''')
        self.assertTrue(DB.parent.is_symlink())
        self.assertEqual(os.listdir(OUT), [])

    def test_late_collision(self):
        self.instrument('''
def race(event, args):
    if event == "os.link" and args[1] == DB.name:
        fd = os.open(DB.name, NEW, 0o600, dir_fd=args[-1])
        os.write(fd, b"reserved")
        os.close(fd)
sys.addaudithook(race)
''')
        self.assertTrue((OUT / DB.name).read_bytes() == b"reserved")

    def test_closed_output_changed_during_receipt(self):
        self.instrument('''
def change(event, args):
    if event == "os.link" and args[1] == "audit.json":
        fd = os.open(DB.name, os.O_WRONLY | os.O_NOFOLLOW, dir_fd=args[-1])
        os.write(fd, b"changed")
        os.close(fd)
sys.addaudithook(change)
''', late_failure=True)
        self.assertTrue((OUT / DB.name).read_bytes().startswith(b"changed"))

    def test_pins(self):
        for n in range(8):
            wrong = pins()
            wrong[n] += 1
            self.invoke(pin=wrong)

    def test_replaced_parent(self):
        expected = pins()
        DB.parent.rename(SERVICE / "moved")
        DB.parent.mkdir()
        (SERVICE / "moved" / DB.name).rename(DB)
        self.invoke(pin=expected)

    def test_alias(self):
        ref = pins()
        DB.rename(DB.parent / "other")
        DB.symlink_to("other")
        self.invoke(pin=ref)

    def test_hardlink(self):
        os.link(DB, SERVICE / "alias")
        self.invoke()

    def test_destination(self):
        self.invoke(dest=DB.parent)
        link = OUT.with_name("link")
        link.symlink_to(OUT)
        self.invoke(dest=link)
        nested = OUT / "unsafe"
        old = os.umask(0o022)
        try:
            nested.mkdir(mode=0o755)
        finally:
            os.umask(old)
        self.assertEqual(stat.S_IMODE(nested.stat().st_mode), 0o755)
        self.invoke(dest=nested)

    def test_capacity(self):
        limited = OUT / "small"
        limited.mkdir()
        mount("-t", "tmpfs", "-o", "mode=0700,size=1M,nosuid,nodev,noexec", "tmpfs", limited)
        self.invoke(dest=limited)
        self.assertEqual(os.listdir(limited), [])

    def test_timeout_covers_pin_read(self):
        args = [*PY, str(SCRIPT), "--destination", str(OUT), "--deadline", "1", "--coordinated"]
        with subprocess.Popen(args, cwd="/", env=ENV, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as p:
            try:
                self.assertEqual(p.wait(timeout=4), 1)
                self.assertEqual(p.stdout.read(), b'{"status":"failed"}\n')
                self.assertFalse(p.stderr.read())
                self.assertEqual(os.listdir(OUT), [])
            finally:
                if p.poll() is None:
                    p.kill()

    def test_collision(self):
        occupied = OUT / "audit.sqlite3"
        occupied.write_bytes(b"untouched")
        self.invoke()
        self.assertEqual(occupied.read_bytes(), b"untouched")

    def test_crash(self):
        self.assertTrue(Path(str(DB) + "-journal").exists())
        self.invoke()

    def test_wrong_schema(self):
        self.invoke()
        self.assertFalse((OUT / DB.name).exists())

    def test_wal(self):
        self.assertEqual(len(state()), 1)
        self.invoke()


def suite(parent, subject):
    private(parent)
    os.umask(0o077)
    program = Path(subject).read_text() if Path(subject).is_file() else ""
    mount("--bind", ".", "/tmp")
    os.chdir("/")
    if program:
        if program.count(LIVE) != 1:
            raise RuntimeError("test substitution refused")
        SCRIPT.write_text(program.replace(LIVE, str(DB)))
    SERVICE.mkdir()
    Path("/tmp/jail").mkdir()
    mount("-t", "tmpfs", "-o", "mode=0750,uid=nobody,gid=nogroup,size=8M,nosuid,nodev,noexec",
          "tmpfs", SERVICE)
    tests = unittest.defaultTestLoader.loadTestsFromTestCase(Audit)
    result = unittest.TextTestRunner(verbosity=2).run(tests)
    if not result.wasSuccessful() or result.skipped:
        raise SystemExit(1)


if __name__ == "__main__":
    if sys.argv[1:] != ["--isolated-dev"] or os.geteuid() or not sys.flags.isolated:
        raise SystemExit(2)
    with tempfile.TemporaryDirectory() as work:
        child("suite", str(TOOL.absolute()), cwd=work)
