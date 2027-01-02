"""Offline unit, bare-stdlib subprocess, slowloris & AF_UNIX tests for deploy/phase-b/pilot-broker."""
from __future__ import annotations

from contextlib import redirect_stderr
from dataclasses import asdict, replace
import errno
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import select
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
BROKER_DIR = Path(__file__).resolve().parent
BROKER_BIN = BROKER_DIR / "phaseb-pilot-broker"
SYSTEMD_DIR = BROKER_DIR / "systemd"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from surebet import bookmaker_registry  # noqa: E402
from surebet.inspector.pilot_routes import (  # noqa: E402
    PilotApiError,
    UnixSocketAuditReader,
    UnixSocketSessionBridge,
)


def _load_broker_module():
    loader = importlib.machinery.SourceFileLoader("phaseb_pilot_broker_mod", str(BROKER_BIN))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


BROKER = _load_broker_module()

MINIMAL_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc`\x00\x00\x00\x02\x00\x01\xe2!\xbc3"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _BrokerServerThread:
    def __init__(
        self,
        sock_path: Path,
        handler,
        *,
        allowed_uids: set[int],
        read_deadline_sec: float = 2.0,
        write_deadline_sec: float = 5.0,
    ) -> None:
        self._sock_path = sock_path
        self._handler = handler
        self._allowed = allowed_uids
        self._read_deadline = read_deadline_sec
        self._write_deadline = write_deadline_sec
        self._stop = threading.Event()
        self._listener: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> Path:
        if self._sock_path.exists():
            self._sock_path.unlink()
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener.bind(str(self._sock_path))
        os.chmod(str(self._sock_path), 0o600)
        self._listener.listen(8)
        self._thread = threading.Thread(
            target=BROKER.serve_forever,
            args=(self._listener, self._handler),
            kwargs={
                "allowed_uids": self._allowed,
                "stop_flag": self._stop.is_set,
                "read_deadline_sec": self._read_deadline,
                "write_deadline_sec": self._write_deadline,
            },
            daemon=True,
        )
        self._thread.start()
        return self._sock_path

    def __exit__(self, *_exc) -> None:
        self._stop.set()
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=3.0)
        try:
            if self._sock_path.exists():
                self._sock_path.unlink()
        except OSError:
            pass


def _private_account_stops(case: unittest.TestCase) -> Path:
    """Keep admission checks real, with per-test runtime markers."""
    stops = Path(case.enterContext(tempfile.TemporaryDirectory(prefix="broker_stops_")))
    case.enterContext(mock.patch.object(bookmaker_registry, "ACCOUNT_STOP_DIR", stops))
    return stops


def _offline_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestFinancialPreflight(unittest.TestCase):
    def setUp(self):
        source = BROKER_DIR / "financial_preflight.py"
        self.assertTrue(source.is_file(), "missing independent financial gate")
        self.fp = fp = _offline_module("financial_preflight", source)
        self.stops = _private_account_stops(self)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "owner"
        self.entropy = os.urandom(32)
        self.plan = fp.FinancialApproval(
            approval_id="offline", revision="a" * 40, pair=("fortuna", "nike"),
            market_id="synthetic:full_time:totals:2.5", selection_ids=("left", "right"),
            stakes_cents=(100, 100), max_loss_cents=200, daily_loss_cap_cents=200,
            issued_at=100, expires_at=150, revoked=False,
            one_shot_token_digest=hashlib.sha256(self.entropy).hexdigest(),
        )
        self.assertEqual(self.plan.schema, "financial_approval/v1")
        self.path.write_text(json.dumps(asdict(self.plan)))
        self.path.chmod(0o600)
        self.mem = self.root / "mem"
        self.cpu = self.root / "cpu"
        self.mem.write_text("MemAvailable: 12582912 kB\n")
        self.cpu.write_text("some avg10=34.99 avg60=0.00 avg300=0.00 total=42\n")
        self.now = 100
        self.clear = True
        self.routes = {book: (book, "proxy", True) for book in self.plan.pair}
        self.enterContext(mock.patch.multiple(
            fp, OWNER_FILE=self.path, OWNER_UID=os.getuid(), MEMINFO=self.mem, CPU_PSI=self.cpu,
        ))
        self.enterContext(mock.patch.object(fp.time, "time", side_effect=lambda: self.now))
        self.enterContext(mock.patch.object(fp, "_master_clear", return_value=True))
        self.production_policy = fp.APPROVED_MARKETS
        self.enterContext(mock.patch.object(
            fp, "APPROVED_MARKETS", frozenset({(self.plan.pair, self.plan.market_id)}),
        ))

    def gate(self):
        return self.fp.FinancialPreflight(
            safety_clear=lambda: self.clear,
            verified_route=lambda key: self.routes.get(key),
        )

    def check(self, gate=None, plan=None, **changes):
        args = dict(one_shot_token=self.entropy, worst_loss_cents=200)
        return (gate or self.gate()).check(plan or self.plan, **(args | changes))

    def denied(self, reason, *args, **kwargs):
        with self.assertRaises(self.fp.PreflightDenied) as err:
            self.check(*args, **kwargs)
        self.assertEqual(err.exception.reason_code, reason)
        self.assertEqual(str(err.exception), reason)

    def test_exact_boundary_and_empty_production_policy(self):
        self.assertFalse(self.production_policy)
        with mock.patch.object(self.fp, "APPROVED_MARKETS", self.production_policy):
            self.denied("approval_mismatch")
        self.assertEqual(self.check(), self.plan)
        self.assertNotIn(self.plan.one_shot_token_digest, repr(self.plan))
        self.now = 150
        self.denied("approval_expired")
        self.now = 99
        self.denied("approval_invalid")

    def test_owner_replacement_or_clock_regression_cannot_extend_window(self):
        self.now = 125
        gate = self.gate()
        self.check(gate)
        self.now = 124
        self.denied("approval_invalid", gate)
        gate = self.gate()
        self.check(gate)
        other = replace(self.plan, expires_at=151)
        self.path.write_text(json.dumps(asdict(other)))
        self.denied("approval_mismatch", gate, other)

    def test_master_denies_live_off_without_invoking_script(self):
        fp = _offline_module("financial_preflight", BROKER_DIR / "financial_preflight.py")
        with mock.patch.dict(os.environ, {"PHASE_B_LIVE_EXECUTION": "0"}, clear=True):
            self.assertFalse(fp._master_clear())

    def test_no_route_work_before_master_or_on_master_loss(self):
        def unexpected(_key):
            raise AssertionError("route probe while stopped")

        gate = self.fp.FinancialPreflight(safety_clear=lambda: True, verified_route=unexpected)
        with mock.patch.object(self.fp, "_master_clear", return_value=False):
            self.denied("approval_invalid", gate)
        with mock.patch.object(self.fp, "_master_clear", side_effect=[True, False]):
            self.denied("approval_invalid")

    def test_untrusted_or_unreadable_owner_file_fails_closed(self):
        self.path.unlink()
        self.denied("approval_invalid")
        self.path.symlink_to(self.cpu)
        self.denied("approval_invalid")
        self.path.unlink()
        os.mkfifo(self.path, 0o600)
        self.denied("approval_invalid")
        self.path.unlink()
        self.path.write_text(json.dumps(asdict(self.plan)))
        self.path.chmod(0o644)
        self.denied("approval_invalid")
        self.path.chmod(0o600)
        with mock.patch.object(self.fp, "OWNER_UID", os.getuid() + 1):
            self.denied("approval_invalid")
        self.root.chmod(0o770)
        self.denied("approval_invalid")
        self.root.chmod(0o700)
        os.link(self.path, self.root / "alias")
        self.denied("approval_invalid")

    def test_schema_including_duplicates_and_wrong_types(self):
        data = asdict(self.plan)
        for field in data:
            with self.subTest(field=field):
                self.path.write_text(json.dumps({k: v for k, v in data.items() if k != field}))
                self.denied("schema_invalid")
        for change in ({"schema": "financial_approval/v2"}, {"approved": True}, {"revoked": 0},
                       {"issued_at": True}, {"expires_at": float("inf")}, {"expires_at": None},
                       {"pair": ["fortuna"]}, {"selection_ids": ["", "right"]},
                       {"stakes_cents": [True, 100]}, {"stakes_cents": [100.0, 100]},
                       {"max_loss_cents": True}, {"daily_loss_cap_cents": "200"},
                       {"revision": "a" * 7}, {"one_shot_token_digest": "A" * 64}):
            with self.subTest(field=next(iter(change))):
                self.path.write_text(json.dumps(data | change))
                self.denied("schema_invalid")
        self.path.write_text('{"revoked":true,' + json.dumps(data)[1:])
        self.denied("schema_invalid")

    def test_no_scope_substitution_or_digest_as_bearer(self):
        for field, value in (("approval_id", "other"), ("revision", "b" * 40),
                             ("pair", self.plan.pair[::-1]), ("market_id", "synthetic:first_half:totals:2.5"),
                             ("market_id", "synthetic:full_time:totals:3.5"),
                             ("selection_ids", self.plan.selection_ids[::-1]), ("expires_at", 151),
                             ("stakes_cents", (100, 101)), ("one_shot_token_digest", "b" * 64)):
            with self.subTest(field=field):
                self.denied("approval_mismatch", plan=replace(self.plan, **{field: value}))
        self.denied("schema_invalid", plan=replace(self.plan, revoked=0))
        self.denied("schema_invalid", plan=replace(self.plan, stakes_cents=(100.0, 100)))
        for value in (None, b"", os.urandom(32), self.plan.one_shot_token_digest.encode()):
            self.denied("approval_mismatch", one_shot_token=value)

    def test_owner_cannot_raise_caps_or_override_registry(self):
        for change in ({"max_loss_cents": 201}, {"daily_loss_cap_cents": 201},
                       {"stakes_cents": (101, 99)}, {"stakes_cents": (0, 100)},
                       {"daily_loss_cap_cents": 199}, {"max_loss_cents": 199}):
            plan = replace(self.plan, **change)
            self.path.write_text(json.dumps(asdict(plan)))
            self.denied("approval_invalid", plan=plan)
        self.path.write_text(json.dumps(asdict(self.plan)))
        for loss in (201, None, False, -1, 200.0):
            self.denied("approval_invalid", worst_loss_cents=loss)
        for pair in (("stake", "nike"), ("fortuna", "stake"), ("synottip", "nike"),
                     ("fortuna", "monacobet"), ("nike", "nike"), ("fortuna", "unknown")):
            plan = replace(self.plan, pair=pair)
            self.path.write_text(json.dumps(asdict(plan)))
            with mock.patch.object(self.fp, "APPROVED_MARKETS", frozenset({(pair, plan.market_id)})):
                self.denied("approval_invalid", plan=plan)

    def test_exact_metrics_never_round_up_or_default(self):
        self.mem.write_text("MemAvailable: 12582911 kB\n")
        self.denied("ram_insufficient")
        for text in ("", "MemAvailable: 12582912 B\n", "MemAvailable: 12582912 kB\n" * 2):
            self.mem.write_text(text)
            self.denied("metrics_unavailable")
        self.mem.unlink()
        self.denied("metrics_unavailable")
        self.mem.write_text("MemAvailable: 12582912 kB\n")
        for text in ("", "full avg10=0.00", "some avg10=NaN", "some avg10=-1", "some avg10=35.00",
                     "some avg10=0.00 avg10=0.00", "some avg10=0.00\n" * 2,
                     "some avg10=0.00 avg60=. avg300=0.00 total=42"):
            self.cpu.write_text(text)
            self.denied("metrics_unavailable")
        self.cpu.unlink()
        self.denied("metrics_unavailable")
        with mock.patch.object(self.fp, "_metrics", return_value=(None, None)):
            self.denied("metrics_unavailable")

    def test_every_route_rechecked_without_direct_fallback(self):
        for key in self.plan.pair:
            for value in (None, True, (key, "direct", True), ("other", "proxy", True),
                          (key, "proxy", False), (key, "proxy", 1)):
                with mock.patch.dict(self.routes, {key: value}):
                    self.denied("account_route_missing")
        with mock.patch.object(self, "routes", mock.Mock(get=mock.Mock(side_effect=OSError))):
            self.denied("account_route_missing")
        gate = self.gate()
        self.check(gate)
        del self.routes["fortuna"]
        self.denied("account_route_missing", gate)

    def test_stop_between_legs_latches_until_new_independent_decision(self):
        for state in (False, None, 1):
            gate = self.gate()
            self.check(gate)
            self.clear = state
            self.denied("approval_invalid", gate)
            self.clear = True
            self.denied("approval_invalid", gate)
        with mock.patch.object(self.fp, "_master_clear", side_effect=OSError):
            self.denied("approval_invalid")
        with mock.patch.object(self.fp, "_master_clear", return_value=False):
            self.denied("approval_invalid")
        (self.stops / "nike").touch()
        self.denied("approval_invalid")

    def test_revocation_expiry_or_stop_during_route_check(self):
        def verify(key):
            if key == "nike":
                change()
            return self.routes[key]

        for change, code in (
            (lambda: setattr(self, "clear", False), "approval_invalid"),
            (lambda: setattr(self, "now", 150), "approval_expired"),
            (lambda: self.path.write_text(json.dumps(asdict(self.plan) | {"revoked": True})), "approval_revoked"),
        ):
            self.clear, self.now = True, 100
            gate = self.fp.FinancialPreflight(safety_clear=lambda: self.clear, verified_route=verify)
            self.denied(code, gate)
        self.denied("approval_revoked")


class TestMasterStop(unittest.TestCase):
    def test_never_echo_unreadable_input_paths(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "synthetic-label"
        result = subprocess.run(
            ["bash", BROKER_DIR.parent / "bin/phase-b-kill-switch-check.sh", "--mode=status",
             "--arm-file", path, "--hw-sentinel", path, "--meminfo", path],
            env={"PATH": os.defpath, "PHASE_B_PYTHON": sys.executable}, capture_output=True, timeout=5,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn(b"LIVE_ALLOWED=0", result.stdout)
        self.assertFalse(b"synthetic-label" in result.stdout + result.stderr)

    def test_no_optional_expiry_sentinel_waiver_or_ambiguous_live_env(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        arm, hw, mem = (root / name for name in ("arm", "hw", "mem"))
        mem.write_text("MemAvailable: 12582912 kB\n")
        hw.write_text("HW_SENTINEL_PRESENT=1\n")
        hw.chmod(0o600)
        header = "PHASE_B_ARMED=1\nARMED_BY=synthetic-label\nARMED_REASON=offline\n"
        expiry = f"EXPIRES_AT_EPOCH={int(time.time()) + 60}\n"
        for extra, env in (("", {}), (expiry, {"PHASE_B_KILL_SWITCH": "1"}),
                           (expiry, {"PHASE_B_KILL_SWITCH": "unknown"}),
                           (expiry, {"PHASE_B_LIVE_EXECUTION": " 1 "}),
                           (expiry + "HW_SENTINEL_WAIVED=1\n", {"PHASE_B_REQUIRE_HW_SENTINEL": "0"})):
            with self.subTest(case=tuple(env)):
                arm.write_text(header + extra)
                arm.chmod(0o600)
                result = subprocess.run(
                    ["bash", BROKER_DIR.parent / "bin/phase-b-kill-switch-check.sh", "--mode=live",
                     "--arm-file", arm, "--hw-sentinel", hw, "--meminfo", mem,
                     "--test-expected-uid", str(os.getuid())],
                    env={"PATH": os.defpath, "PHASE_B_PYTHON": sys.executable,
                         "PHASE_B_LIVE_EXECUTION": "1"} | env,
                    capture_output=True, timeout=5,
                )
                self.assertEqual(result.returncode, 10)
                self.assertNotIn(b"synthetic-label", result.stdout + result.stderr)


class TestExecStopRaces(unittest.TestCase):
    def setUp(self):
        # Reuse the recording manager and private cgroup/UNIX fixtures; never call systemctl.
        fixture = _offline_module("exec_activation", BROKER_DIR.parent / "test_exec_activation.py")
        self.case = fixture.ExecUnits()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.case.arm_fixture()
        self.ops = self.case.ops

    def test_stalled_start_cannot_overtake_a_completed_stop(self):
        acquire = self.ops.acquire

        def delayed(lock, *, stopping):
            if not stopping:
                self.case.apply("stop")
            acquire(lock, stopping=stopping)

        with mock.patch.object(self.ops, "acquire", delayed), self.assertRaises(SystemExit):
            self.case.apply("start")
        self.assertNotIn(("start", self.ops.SOCKET), self.case.commands)

    def test_socket_requires_transient_permit_only_during_explicit_start(self):
        ctl = self.ops.ctl
        permit = self.ops.ACTIVE.parent / "socket-start"
        self.assertFalse(permit.exists())

        def guarded(*args):
            if args[0] == "start":
                self.assertTrue(permit.is_symlink())
                self.assertEqual(os.readlink(permit), f"/proc/{os.getpid()}/task")
            return ctl(*args)

        with mock.patch.object(self.ops, "ctl", guarded):
            self.case.apply("start")
        self.assertFalse(permit.is_symlink())
        self.case.apply("stop")
        self.assertFalse(permit.is_symlink())
        socket_unit = (SYSTEMD_DIR / self.ops.SOCKET).read_text()
        self.assertIn("AssertPathIsDirectory=/run/surebet-phase-b-exec-guard/socket-start", socket_unit)
        service_unit = (SYSTEMD_DIR / self.ops.SERVICE).read_text()
        self.assertIn("AssertPathExistsGlob=!/run/surebet-phase-b-exec-stop.pending*", service_unit)

    def test_guard_replacement_while_starting_fences_both_units(self):
        ctl = self.ops.ctl

        def restart(*args):
            result = ctl(*args)
            if args[0] == "start":
                self.ops.ACTIVE.rename(self.ops.ACTIVE.with_name("old"))
                self.ops.ACTIVE.mkdir()
            return result

        with mock.patch.object(self.ops, "ctl", restart), self.assertRaises(SystemExit):
            self.case.apply("start")
        for unit in (self.ops.SOCKET, self.ops.SERVICE):
            self.assertEqual(self.case.states[unit], "inactive")

    def test_stop_during_start_acknowledgement_prevents_reactivation(self):
        acknowledge = self.ops.acknowledge

        def interrupt(path, identity):
            with mock.patch("time.monotonic", side_effect=[0, 60]), self.assertRaises(SystemExit):
                self.case.apply("stop")
            acknowledge(path, identity)

        with mock.patch.object(self.ops, "acknowledge", interrupt), self.assertRaises(SystemExit):
            self.case.apply("start")
        self.assertEqual(self.case.states[self.ops.SOCKET], "inactive")
        with self.assertRaises(SystemExit):
            self.case.apply("start")


class TestPilotBroker(unittest.TestCase):
    def test_empty_allowlist_and_unicode_digits_fail_closed(self) -> None:
        s1, s2 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            ok, reason = BROKER._check_peer_cred(s1, set())
            self.assertFalse(ok)
            self.assertEqual(reason, "empty_allowlist")
        finally:
            s1.close()
            s2.close()
        # Unicode Arabic-Indic zero "٠" MUST NOT resolve to root UID 0!
        uids = BROKER._resolve_allowed_uids(["\u0660", "nonexistent_surebet_user_xyz"], allow_current_uid=False)
        self.assertEqual(uids, set())
        self.assertEqual(BROKER._resolve_allowed_uids(["1000"], allow_current_uid=False), {1000})

    def test_manual_socket_refuses_to_unlink_regular_file(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pilot_broker_file_") as td:
            regular = Path(td) / "not_a_socket"
            regular.write_text("keep-me", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                BROKER._bind_manual_socket(regular, 0o600)
            self.assertEqual(regular.read_text(encoding="utf-8"), "keep-me")

    def test_bare_stdlib_subprocess_audit_broker_roundtrip(self) -> None:
        """P0-2: verify phaseb-pilot-broker runs under bare python3 -B -S with ZERO PYTHONPATH/site-packages."""
        with tempfile.TemporaryDirectory(prefix="pilot_broker_bare_") as td:
            audit_dir = Path(td) / "audit"
            aid = "20261216T140000Z_dryrun_fn01"
            adir = audit_dir / aid
            adir.mkdir(parents=True, mode=0o700)
            (adir / "attempt.json").write_text(
                json.dumps(
                    {
                        "attempt_id": aid,
                        "mode": "DRY_RUN",
                        "status": "DRY_RUN_COMPLETE",
                        "started_at": 1797430000.0,
                        "date_bratislava": "2026-12-16",
                        "event_name": "Slovan vs Kosice",
                        "leg1_bookmaker": "FortunaSK",
                        "leg2_bookmaker": "NikeSK",
                    }
                ),
                encoding="utf-8",
            )
            (adir / "timeline.jsonl").write_text(
                json.dumps(
                    {
                        "step_seq": 1,
                        "ts_utc": "2026-12-16T14:00:01.000Z",
                        "bookmaker": "FortunaSK",
                        "leg": "LEG1",
                        "action": "dry_run_stop_before_submit",
                        "outcome": "ok",
                        "before_screenshot": "0001_before.png",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            (adir / "0001_before.png").write_bytes(MINIMAL_PNG)
            (adir / "not_a_png.png").write_bytes(b"NOT_PNG_DATA")

            sock_path = Path("/tmp") / f"sb_bare_audit_{os.getpid()}.sock"
            if sock_path.exists():
                sock_path.unlink()
            clean_env = {"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"}
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-B",
                    "-S",
                    str(BROKER_BIN),
                    "--mode",
                    "audit",
                    "--socket",
                    str(sock_path),
                    "--socket-mode",
                    "0600",
                    "--audit-dir",
                    str(audit_dir),
                    "--allowed-users",
                    "",
                    "--allow-current-uid",
                ],
                env=clean_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 5.0
                while not sock_path.exists() and time.monotonic() < deadline:
                    if proc.poll() is not None:
                        _, err = proc.communicate(timeout=2)
                        self.fail(f"Bare -S audit broker exited early rc={proc.returncode}: {err}")
                    time.sleep(0.05)
                self.assertTrue(sock_path.exists(), "Audit broker socket did not appear")

                reader = UnixSocketAuditReader(sock_path)
                self.assertEqual(reader.count_attempts(), 1)
                listed = reader.list_attempts(limit=10, offset=0)
                self.assertEqual(listed["total"], 1)
                self.assertEqual(listed["items"][0]["attempt_id"], aid)
                detail = reader.read_attempt(aid)
                self.assertIsNotNone(detail)
                assert detail is not None
                self.assertEqual(detail["attempt_id"], aid)
                self.assertEqual(len(detail["timeline"]), 1)
                self.assertEqual(
                    detail["timeline"][0]["before_screenshot_url"],
                    f"/api/pilot/audits/{aid}/screenshot/0001_before.png",
                )
                self.assertEqual(reader.read_screenshot_bytes(aid, "0001_before.png"), MINIMAL_PNG)
                self.assertIsNone(reader.read_screenshot_bytes(aid, "not_a_png.png"))
                self.assertIsNone(reader.read_attempt("20261216T000000Z_missing"))

                # Non-string status/mode/date rejected with 400 directly on wire.
                for bad_req in (
                    {"action": "list_attempts", "status": 123},
                    {"action": "list_attempts", "mode": ["DRY_RUN"]},
                    {"action": "list_attempts", "date": 20261216},
                ):
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
                        c.connect(str(sock_path))
                        c.sendall(json.dumps(bad_req).encode("utf-8") + b"\n")
                        resp = json.loads(c.recv(4096).decode("utf-8"))
                    self.assertEqual(resp["http_status"], 400)
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()
                if sock_path.exists():
                    sock_path.unlink()

    def test_slowloris_bounded_total_deadline(self) -> None:
        """P1-3: trickling 1B/0.08s cannot freeze concurrent clients beyond read_deadline_sec."""
        with tempfile.TemporaryDirectory(prefix="pilot_broker_slow_") as td:
            sock_path = Path("/tmp") / f"sb_slow_{os.getpid()}.sock"
            handler = BROKER.AuditBrokerHandler(Path(td) / "missing_audit_dir")
            with _BrokerServerThread(
                sock_path,
                handler,
                allowed_uids={os.geteuid()},
                read_deadline_sec=0.30,
                write_deadline_sec=1.0,
            ):
                def _attacker() -> None:
                    try:
                        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                            s.connect(str(sock_path))
                            for ch in b'{"action":"count_attempts"}':
                                s.sendall(bytes([ch]))
                                time.sleep(0.08)
                    except OSError:
                        pass

                atk = threading.Thread(target=_attacker, daemon=True)
                atk.start()
                time.sleep(0.05)
                t0 = time.monotonic()
                reader = UnixSocketAuditReader(sock_path)
                self.assertEqual(reader.count_attempts(), 0)
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 1.5, f"Slowloris stalled second client for {elapsed:.2f}s")
                atk.join(timeout=2.0)

    def test_session_broker_roundtrip_and_explicit_stop_bookmaker(self) -> None:
        _private_account_stops(self)
        with tempfile.TemporaryDirectory(prefix="pilot_broker_sess_") as td:
            helper = Path(td) / "fake_vnc_login_profile.py"
            helper.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "args = sys.argv[1:]\n"
                "sub = args[0] if args else ''\n"
                "if sub == 'start' and args[1] == 'FortunaSK':\n"
                "    print(json.dumps({'ok': True, 'status': 'started', 'bookmaker': 'FortunaSK', 'vnc_port': 5999, 'vnc_bind': '127.0.0.1:5999'}))\n"
                "    raise SystemExit(0)\n"
                "if sub == 'start' and args[1] == 'NikeSK':\n"
                "    print(json.dumps({'ok': False, 'error': 'conflict', 'detail': 'FortunaSK active Bearer s3cr3tTok3n', 'active_bookmaker': 'FortunaSK'}))\n"
                "    raise SystemExit(14)\n"
                "if sub == 'stop' and args[1] == 'FortunaSK':\n"
                "    print(json.dumps({'ok': True, 'status': 'stopped', 'bookmaker': args[1]}))\n"
                "    raise SystemExit(0)\n"
                "if sub == 'check-session':\n"
                "    print(json.dumps({'ok': True, 'bookmaker': args[1], 'status': 'logged_out', 'logged_in': False, 'guest_detected': True, 'checked_at': 1797430000.0}))\n"
                "    raise SystemExit(0)\n"
                "if sub == 'logout-profile':\n"
                "    print(json.dumps({'ok': True, 'bookmaker': args[1], 'status': 'logged_out', 'cookies_wiped': True}))\n"
                "    raise SystemExit(0)\n"
                "raise SystemExit(2)\n",
                encoding="utf-8",
            )
            os.chmod(str(helper), 0o700)

            sock_path = Path("/tmp") / f"sb_sess_test_{os.getpid()}.sock"
            handler = BROKER.SessionBrokerHandler(
                helper, use_systemd_run_for_probe=False, exec_broker_socket=Path(td) / "exec.sock",
                probe_pythonpath=str(REPO_ROOT),
            )
            with _BrokerServerThread(sock_path, handler, allowed_uids={os.geteuid()}):
                bridge = UnixSocketSessionBridge(sock_path)
                res_start = bridge.login_start("FortunaSK")
                self.assertTrue(res_start["ok"])
                self.assertEqual(res_start["vnc_port"], 5999)

                with self.assertRaises(PilotApiError) as cm_conflict:
                    bridge.login_start("NikeSK")
                self.assertEqual(cm_conflict.exception.status, 409)
                self.assertEqual(cm_conflict.exception.code, "session_conflict")
                self.assertNotIn("s3cr3tTok3n", str(cm_conflict.exception.detail))

                res_chk = bridge.check("FortunaSK")
                self.assertEqual(res_chk["status"], "logged_out")
                self.assertFalse(res_chk["logged_in"])

                res_out = bridge.logout("FortunaSK")
                self.assertTrue(res_out["cookies_wiped"])

                res_stop = bridge.login_stop("FortunaSK")
                self.assertEqual(res_stop["status"], "stopped")
                self.assertEqual(res_stop["bookmaker"], "FortunaSK")

                # Bridge now allows exactly the 7 canonical books and rejects unknowns (fail-closed 400).
                with self.assertRaises(PilotApiError) as cm_bk:
                    bridge.check("BogusSK")
                self.assertEqual(cm_bk.exception.status, 400)

    def test_session_broker_systemd_run_hardening_and_timeout_cleanup(self) -> None:
        """P1-1: Guard BindsTo, RuntimeMaxSec=36, --timeout-sec 32, sandbox props, and systemctl stop on timeout."""
        _private_account_stops(self)
        with tempfile.TemporaryDirectory(prefix="pilot_broker_sd_") as td:
            helper = Path(td) / "vnc-login-profile"
            helper.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            os.chmod(str(helper), 0o700)
            captured: list[list[str]] = []

            def _fake_run(cmd, **_kw):
                captured.append(list(cmd))
                if cmd[0] == "/usr/bin/systemd-run":
                    raise subprocess.TimeoutExpired(cmd=cmd, timeout=38.0)
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            orig_which = BROKER.shutil.which

            def _fake_which(name: str):
                if name == "systemd-run":
                    return "/usr/bin/systemd-run"
                if name == "systemctl":
                    return "/usr/bin/systemctl"
                return orig_which(name)

            BROKER.shutil.which = _fake_which
            try:
                handler = BROKER.SessionBrokerHandler(
                    helper, run_fn=_fake_run, use_systemd_run_for_probe=True, exec_broker_socket=Path(td) / "exec.sock",
                )
                res = handler.handle({"action": "check", "bookmaker": "FortunaSK", "mode": "probe"})
                self.assertEqual(res["http_status"], 503)
                self.assertEqual(res["error"], "vnc_helper_timeout")
                self.assertEqual(len(captured), 2)
                cmd = captured[0]
                stop_cmd = captured[1]
                self.assertEqual(cmd[0], "/usr/bin/systemd-run")
                unit_arg = [x for x in cmd if x.startswith("--unit=surebet-phase-b-sess-probe-FortunaSK-")]
                self.assertEqual(len(unit_arg), 1)
                unit_name = unit_arg[0].split("=", 1)[1]
                self.assertEqual(stop_cmd, ["/usr/bin/systemctl", "stop", unit_name])
                joined = " ".join(cmd)
                for req_prop in (
                    "Slice=surebet-phase-b.slice",
                    "BindsTo=surebet-server-collection-guard.service",
                    "After=surebet-server-collection-guard.service",
                    "User=surebet-exec",
                    "RuntimeMaxSec=36",
                    "TimeoutStopSec=10s",
                    "MemoryMax=2G",
                    "MemorySwapMax=0",
                    "Nice=10",
                    "OOMPolicy=kill",
                    "OOMScoreAdjust=550",
                    "CapabilityBoundingSet=",
                    "AmbientCapabilities=",
                    "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX",
                    "-/var/lib/surebet-phase-b/vnc",
                    "-/var/lib/surebet-phase-b/x11",
                    "-/var/lib/surebet-phase-b/audit",
                    "--timeout-sec 32",
                ):
                    self.assertIn(req_prop, joined)
                self.assertNotIn("CPUQuota=", joined)
            finally:
                BROKER.shutil.which = orig_which

    def test_systemd_units_p0_p1_hardening_invariants(self) -> None:
        units = sorted(SYSTEMD_DIR.glob("surebet-phase-b-*-broker.*"))
        self.assertEqual(len(units), 6)
        for u in units:
            txt = u.read_text(encoding="utf-8")
            self.assertNotIn("CPUQuota=", txt, f"CPUQuota= forbidden in {u.name}")
            self.assertNotIn("[Install]", txt, f"[Install] forbidden in {u.name}")

        # P0-1: dedicated root-owned socket dir, NEVER /run/surebet-phase-b/
        for sock_name in (
            "surebet-phase-b-audit-broker.socket",
            "surebet-phase-b-session-broker.socket",
            "surebet-phase-b-exec-broker.socket",
        ):
            stxt = (SYSTEMD_DIR / sock_name).read_text(encoding="utf-8")
            self.assertNotIn("/run/surebet-phase-b/", stxt)
            self.assertIn("ListenStream=/run/surebet-phase-b-broker/", stxt)
            self.assertIn("DirectoryMode=0755", stxt)
            self.assertIn("SocketGroup=surebet-server", stxt)
            self.assertIn("SocketMode=0660", stxt)

        # P0-2 + P1-4: pure stdlib -B -S audit broker + TemporaryFileSystem + optional BindReadOnlyPaths
        audit_svc = (SYSTEMD_DIR / "surebet-phase-b-audit-broker.service").read_text(encoding="utf-8")
        for req in (
            "User=surebet-exec",
            "/usr/bin/python3 -B -S ",
            "Restart=no",
            "MemorySwapMax=0",
            "Nice=10",
            "PrivateNetwork=yes",
            "PrivateIPC=yes",
            "MemoryDenyWriteExecute=yes",
            "RestrictAddressFamilies=AF_UNIX",
            "TemporaryFileSystem=/var/lib/surebet-phase-b:ro",
            "BindReadOnlyPaths=-/var/lib/surebet-phase-b/audit",
            "-/var/lib/surebet-phase-b/profiles",
            "-/var/lib/surebet-phase-b/x11",
            "-/var/lib/surebet-phase-b/locks",
            "/etc/surebet-phase-b",
        ):
            self.assertIn(req, audit_svc)

        # P1-2 + R21.1: hardened session broker (intentionally NOT BindsTo=Guard so UI stays responsive on Guard stop;
        # all actual VNC/Chromium/probe units remain strictly BindsTo=Guard!)
        sess_svc = (SYSTEMD_DIR / "surebet-phase-b-session-broker.service").read_text(encoding="utf-8")
        sess_active_lines = [ln.strip() for ln in sess_svc.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        self.assertFalse(any(ln.startswith("BindsTo=") for ln in sess_active_lines))
        for req in (
            "Slice=surebet-phase-b.slice",
            "User=root",
            "Restart=no",
            "PHASE_B_LIVE_EXECUTION=0",
            "PHASE_B_READONLY_ONLY=1",
            "SUREBET_PHASE_B_ALLOW_DIRECT=0",
            "MemorySwapMax=0",
            "Nice=10",
            "CapabilityBoundingSet=CAP_CHOWN CAP_FOWNER CAP_DAC_OVERRIDE CAP_DAC_READ_SEARCH CAP_KILL",
            "AmbientCapabilities=",
            "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK",
            "-/var/lib/surebet-phase-b/audit",
            "/var/lib/surebet-server",
        ):
            self.assertIn(req, sess_svc)

        self.assertTrue(os.access(str(BROKER_BIN), os.X_OK), "phaseb-pilot-broker must be executable")
        mode = stat.S_IMODE(BROKER_BIN.stat().st_mode)
        self.assertEqual(mode & 0o100, 0o100)

    def test_session_broker_check_retries_once_on_transient_rc11(self) -> None:
        """R21.1: transient rc=11 right after VNC stop retries once and succeeds."""
        stops = _private_account_stops(self)
        with tempfile.TemporaryDirectory(prefix="pilot_broker_rc11_") as td:
            helper = Path(td) / "vnc-login-profile"
            helper.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            os.chmod(str(helper), 0o700)
            calls = []

            def _fake_run(cmd, **_kw):
                calls.append(cmd)
                if len(calls) == 1:
                    return subprocess.CompletedProcess(
                        cmd,
                        11,
                        stdout=json.dumps({"ok": False, "detail": "transient psi"}),
                        stderr="",
                    )
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"ok": True, "bookmaker": "FortunaSK", "status": "logged_in", "logged_in": True}),
                    stderr="",
                )

            orig_sleep = BROKER.time.sleep
            BROKER.time.sleep = lambda _s: None
            try:
                handler = BROKER.SessionBrokerHandler(
                    helper, run_fn=_fake_run, use_systemd_run_for_probe=False, exec_broker_socket=Path(td) / "exec.sock",
                )
                res = handler.handle({"action": "check", "bookmaker": "FortunaSK", "mode": "probe"})
                self.assertEqual(res["http_status"], 200)
                self.assertTrue(res["logged_in"])
                self.assertEqual(len(calls), 2)
                calls.clear()
                marker = stops / bookmaker_registry.BOOK_KEYS["FortunaSK"]
                BROKER.time.sleep = lambda _s: marker.touch()
                res = handler.handle({"action": "check", "bookmaker": "FortunaSK", "mode": "probe"})
                self.assertEqual((res["http_status"], res["error"]), (409, "access_stop"))
                self.assertEqual(len(calls), 1)
            finally:
                BROKER.time.sleep = orig_sleep

    def test_session_broker_journals_only_fixed_waf_marker_codes(self) -> None:
        _private_account_stops(self)
        with tempfile.TemporaryDirectory() as td:
            helper = Path(td) / "vnc-login-profile"
            helper.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            os.chmod(str(helper), 0o700)
            waf = {"status": "needs_attention", "logged_in": False, "gate_kind": "cloudflare_waf"}
            good = {"status": "logged_in", "logged_in": True, "gate_kind": "none"}
            for fields, line in (
                ({**waf, "gate_rule": "waf:selector:1:visible"}, "TipsportSK cloudflare_waf rule=waf:selector:1:visible\n"),
                ({**waf, "gate_rule": "https://x.invalid/?secret=1"}, "TipsportSK cloudflare_waf rule=unavailable\n"),
                (waf, "TipsportSK cloudflare_waf rule=unavailable\n"),
                ({**good, "gate_rule": "waf:selector:1:hidden"}, "TipsportSK cloudflare_waf rule=waf:selector:1:hidden\n"),
                (good, ""),
            ):
                reply = json.dumps({"ok": True, "bookmaker": "TipsportSK", **fields})
                handler = BROKER.SessionBrokerHandler(
                    helper, use_systemd_run_for_probe=False, exec_broker_socket=Path(td) / "exec.sock",
                    run_fn=lambda cmd, _r=reply, **_kw: subprocess.CompletedProcess(cmd, 0, stdout=_r, stderr=""))
                with self.subTest(fields=fields), redirect_stderr(io.StringIO()) as err:
                    res = handler.handle({"action": "check", "bookmaker": "TipsportSK", "mode": "probe"})
                    self.assertEqual(res["http_status"], 200)
                    self.assertEqual(res["status"], fields["status"])
                    self.assertEqual(err.getvalue(), line)

    def test_exec_broker_systemd_hardening_and_double_lock(self) -> None:
        """R21.3: isolated surebet-exec exec-broker socket/service hardening & PHASE_B_LIVE_EXECUTION=0 default."""
        exec_bin = BROKER_DIR / "phaseb-exec-broker"
        self.assertTrue(exec_bin.is_file(), "phaseb-exec-broker script missing")
        self.assertTrue(os.access(str(exec_bin), os.X_OK), "phaseb-exec-broker must be executable")

        exec_sock = (SYSTEMD_DIR / "surebet-phase-b-exec-broker.socket").read_text(encoding="utf-8")
        self.assertIn("ListenStream=/run/surebet-phase-b-broker/exec-broker.sock", exec_sock)
        self.assertNotIn("/run/surebet-phase-b/", exec_sock)
        self.assertIn("SocketUser=surebet-exec", exec_sock)
        self.assertIn("SocketGroup=surebet-server", exec_sock)
        self.assertIn("SocketMode=0660", exec_sock)

        exec_svc = (SYSTEMD_DIR / "surebet-phase-b-exec-broker.service").read_text(encoding="utf-8")
        for line in exec_svc.splitlines():
            s = line.strip()
            if s and not s.startswith("#"):
                self.assertFalse(s.startswith("CPUQuota="), f"Forbidden CPUQuota= in exec-broker.service: {s}")
        for req in (
            "Slice=surebet-phase-b.slice",
            "User=surebet-exec",
            "Group=surebet-exec",
            "BindsTo=surebet-phase-b-exec-broker.socket",
            "Requisite=surebet-server-collection-guard.service",
            "StopPropagatedFrom=surebet-server-collection-guard.service",
            "RefuseManualStart=yes",
            "Environment=PHASE_B_LIVE_EXECUTION=0",
            "Environment=SUREBET_PHASE_B_ALLOW_DIRECT=0",
            "Environment=PREFILL_PROXY_FAIL_CLOSED=1",
            "MemoryHigh=3072M",
            "MemoryMax=3584M",
            "MemorySwapMax=0",
            "TasksMax=1024",
            "Nice=10",
            "NoNewPrivileges=yes",
            "ProtectSystem=strict",
            "CapabilityBoundingSet=",
            "/var/lib/surebet-server",
            "/etc/surebet-server",
        ):
            self.assertIn(req, exec_svc)

    def _r22_parent_stops(self) -> Path:
        stops = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="r22_stops_")))
        self.enterContext(mock.patch.object(bookmaker_registry, "ACCOUNT_STOP_DIR", stops))
        return stops

    def test_r22_session_broker_keepalive_relogin_hardened_systemd_and_headroom_defers(self) -> None:
        """R22 Fix #2: verify keepalive/relogin transient systemd-run unit (0 CPUQuota=) + pre-spawn & rc11/rc14 defers."""
        self._r22_parent_stops()
        relogin_bin = BROKER_DIR / "phaseb-session-relogin"
        self.assertTrue(relogin_bin.is_file(), "phaseb-session-relogin script missing")
        self.assertTrue(os.access(str(relogin_bin), os.X_OK), "phaseb-session-relogin must be executable")

        with (
            tempfile.TemporaryDirectory(prefix="r22_", dir="/tmp") as td,
            mock.patch.object(socket.socket, "connect", side_effect=FileNotFoundError(errno.ENOENT, "absent")),
        ):
            td_p = Path(td)
            exec_sock = td_p / "exec.sock"
            fake_vnc = td_p / "vnc-login-profile"
            fake_vnc.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            os.chmod(str(fake_vnc), 0o700)

            fake_relogin = td_p / "phaseb-session-relogin"
            fake_relogin.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            os.chmod(str(fake_relogin), 0o700)

            psi_hi = td_p / "psi_hi"
            psi_ok = td_p / "psi_ok"
            mem_lo = td_p / "mem_lo"
            mem_ok = td_p / "mem_ok"
            psi_hi.write_text("some avg10=29.50 avg60=20.00 avg300=15.00 total=1\n", encoding="utf-8")
            psi_ok.write_text("some avg10=8.10 avg60=6.00 avg300=5.00 total=1\n", encoding="utf-8")
            mem_lo.write_text("MemAvailable:   8388608 kB\n", encoding="utf-8")
            mem_ok.write_text("MemAvailable:   16777216 kB\n", encoding="utf-8")

            # 1) Pre-spawn CPU PSI >= 28.0 -> defers cleanly with 0 subprocess calls!
            calls: list[list[str]] = []

            def _fake_run(cmd, **_kw):
                calls.append(cmd)
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"ok": True, "bookmaker": "FortunaSK", "status": "logged_in", "logged_in": True}),
                    stderr="",
                )

            h_hi = BROKER.SessionBrokerHandler(
                fake_vnc,
                relogin_helper_path=fake_relogin,
                run_fn=_fake_run,
                use_systemd_run_for_probe=False,
                cpu_psi_path=str(psi_hi),
                meminfo_path=str(mem_ok),
                exec_broker_socket=exec_sock,
            )
            res_psi = h_hi.handle({"action": "keepalive", "bookmaker": "FortunaSK"})
            self.assertEqual(res_psi["http_status"], 200)
            self.assertTrue(res_psi["deferred"])
            self.assertEqual(res_psi["defer_reason"], "cpu_psi_high")
            self.assertEqual(res_psi["keepalive_status"], "deferred_cpu_psi")
            self.assertEqual(calls, [])

            # 2) Pre-spawn MemAvailable < 11 GiB -> defers cleanly with 0 subprocess calls!
            h_mem = BROKER.SessionBrokerHandler(
                fake_vnc,
                relogin_helper_path=fake_relogin,
                run_fn=_fake_run,
                use_systemd_run_for_probe=False,
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_lo),
                exec_broker_socket=exec_sock,
            )
            res_mem = h_mem.handle({"action": "relogin", "bookmaker": "NikeSK"})
            self.assertEqual(res_mem["http_status"], 200)
            self.assertTrue(res_mem["deferred"])
            self.assertEqual(res_mem["defer_reason"], "mem_low")
            self.assertIs(res_mem["submit_started"], False)
            self.assertEqual(calls, [])

            # 3) Hardened transient systemd-run unit for keepalive & relogin (0 CPUQuota=, surebet-exec, Guard-bound)
            orig_which = BROKER.shutil.which
            BROKER.shutil.which = lambda name: "/usr/bin/systemd-run" if name == "systemd-run" else orig_which(name)
            try:
                h_sd = BROKER.SessionBrokerHandler(
                    fake_vnc,
                    relogin_helper_path=fake_relogin,
                    run_fn=_fake_run,
                    use_systemd_run_for_probe=True,
                    cpu_psi_path=str(psi_ok),
                    meminfo_path=str(mem_ok),
                    exec_broker_socket=exec_sock,
                )
                for act in ("keepalive", "relogin"):
                    calls.clear()
                    out = h_sd.handle({"action": act, "bookmaker": "NikeSK"})
                    self.assertEqual(out["http_status"], 200)
                    self.assertEqual(len(calls), 1)
                    argv = calls[0]
                    joined = " ".join(argv)
                    self.assertIn("Slice=surebet-phase-b.slice", argv)
                    self.assertIn("BindsTo=surebet-server-collection-guard.service", argv)
                    self.assertIn("User=surebet-exec", argv)
                    self.assertIn("MemoryHigh=1792M", argv)
                    self.assertIn("MemoryMax=2G", argv)
                    self.assertIn("MemorySwapMax=0", argv)
                    self.assertIn("CPUWeight=10", argv)
                    self.assertIn("IOWeight=10", argv)
                    self.assertIn("Nice=10", argv)
                    self.assertIn("TasksMax=512", argv)
                    self.assertNotIn("TasksMax=256", argv)
                    self.assertIn("PHASE_B_LIVE_EXECUTION=0", argv)
                    self.assertNotIn("CPUQuota=", joined)
                    self.assertIn(act, argv)
                calls.clear()
                out_chk = h_sd.handle({"action": "check", "bookmaker": "TipsportSK", "mode": "probe"})
                self.assertEqual(out_chk["http_status"], 200)
                self.assertEqual(len(calls), 1)
                chk_argv = calls[0]
                self.assertIn("MemoryHigh=1792M", chk_argv)
                self.assertIn("MemoryMax=2G", chk_argv)
                self.assertIn("MemorySwapMax=0", chk_argv)
                self.assertIn("CPUWeight=10", chk_argv)
                self.assertIn("IOWeight=10", chk_argv)
                self.assertIn("Nice=10", chk_argv)
                self.assertIn("TasksMax=512", chk_argv)
                self.assertNotIn("TasksMax=256", chk_argv)
                self.assertNotIn("CPUQuota=", " ".join(chk_argv))
            finally:
                BROKER.shutil.which = orig_which

            # 4) Child rc=11 (PSI) and rc=14 (single-flight lock busy) -> immediate non-erroring defer (0 retries!)
            for rc, expected_st, expected_reason in (
                (11, "deferred_cpu_psi", "cpu_psi_high"),
                (14, "deferred_busy", "lock_busy"),
            ):
                rc_calls: list[list[str]] = []

                def _rc_run(cmd, _rc=rc, _er=expected_reason, **_kw):
                    rc_calls.append(cmd)
                    return subprocess.CompletedProcess(
                        cmd,
                        _rc,
                        stdout=json.dumps({"ok": False, "error": _er, "detail": _er, "submit_started": False}),
                        stderr="",
                    )

                h_rc = BROKER.SessionBrokerHandler(
                    fake_vnc,
                    relogin_helper_path=fake_relogin,
                    run_fn=_rc_run,
                    use_systemd_run_for_probe=False,
                    cpu_psi_path=str(psi_ok),
                    meminfo_path=str(mem_ok),
                    exec_broker_socket=exec_sock,
                )
                resp = h_rc.handle({"action": "keepalive", "bookmaker": "FortunaSK"})
                self.assertEqual(resp["http_status"], 200)
                self.assertTrue(resp["deferred"])
                self.assertEqual(resp["keepalive_status"], expected_st)
                self.assertEqual(len(rc_calls), 1)  # Zero retry sleeps!
                self.assertNotIn("submit_started", resp)
                resp = h_rc.handle({"action": "relogin", "bookmaker": "FortunaSK"})
                self.assertEqual((resp["keepalive_status"], resp["submit_started"]), (expected_st, False))

    def test_r22_bare_session_cli_refuses_non_socket(self) -> None:
        """Exercise the script's actual __main__ with no request or helper dispatch."""
        with tempfile.TemporaryDirectory(prefix="r22_", dir="/tmp") as td:
            sentinel = Path(td) / "session.sock"
            sentinel.write_bytes(b"keep")
            result = subprocess.run(
                [sys.executable, "-B", "-S", str(BROKER_BIN), "--mode", "session",
                 "--socket", str(sentinel), "--allowed-users", "", "--allow-current-uid"],
                cwd=td, env={"PATH": td}, capture_output=True, timeout=5,
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn(b"Refusing to unlink non-socket path", result.stderr)
            self.assertEqual(sentinel.read_bytes(), b"keep")

    def test_r22_session_cli_default_exec_socket_fails_closed(self) -> None:
        """Omitting --exec-broker-socket must still coordinate with the exec broker."""
        self._r22_parent_stops()
        with tempfile.TemporaryDirectory(prefix="r22_", dir="/tmp") as td:
            helper = Path(td) / "vnc-login-profile"
            helper.touch()
            client, peer = socket.socketpair()
            with (
                client, peer,
                mock.patch.object(BROKER.signal, "signal"),
                mock.patch.object(socket.socket, "accept", side_effect=[(peer, None), OSError()]),
                mock.patch.object(socket.socket, "connect", side_effect=PermissionError(errno.EACCES, "denied")) as connect,
                mock.patch.object(subprocess, "run") as run,
            ):
                client.settimeout(2)
                client.sendall(b'{"action":"login-start","bookmaker":"FortunaSK"}\n')
                rc = BROKER.main(["--mode", "session", "--socket", str(Path(td) / "session.sock"),
                                  "--vnc-helper", str(helper), "--allowed-users", "", "--allow-current-uid"])
                self.assertEqual(rc, 0)
                connect.assert_called_once_with("/run/surebet-phase-b-broker/exec-broker.sock")
                run.assert_not_called()
                with client.makefile("rb") as reader:
                    self.assertEqual(json.loads(reader.readline())["error"], "warm_teardown_failed")

    def test_r22_linux_session_handler_defaults(self) -> None:
        """Exercise automatic runner selection and both default /proc reads without host I/O."""
        self._r22_parent_stops()
        cpu, mem = "/proc/pressure/cpu", "/proc/meminfo"
        samples = {cpu: "some avg10=28.00 total=1\n", mem: "MemAvailable: 8388608 kB\n"}
        request = {"action": "keepalive", "bookmaker": "FortunaSK"}
        with (
            tempfile.TemporaryDirectory(prefix="r22_") as td,
            mock.patch.object(BROKER, "sys", platform="linux", executable=sys.executable),
            mock.patch.object(BROKER, "os", wraps=os) as host,
            mock.patch.object(Path, "read_text", lambda path, **kw: samples[str(path)]),
            mock.patch.object(socket.socket, "connect", side_effect=FileNotFoundError(errno.ENOENT, "absent")) as connect,
            mock.patch.object(BROKER.shutil, "which", return_value=str(Path(td) / "systemd-run")),
            mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, '{"ok":true}', "")) as run,
        ):
            helper = Path(td) / "phaseb-session-relogin"
            helper.touch()
            host.environ = {}
            host.path.isfile.side_effect = samples.__contains__
            host.geteuid.return_value = 0
            handler = BROKER.SessionBrokerHandler(relogin_helper_path=helper)
            self.assertEqual(handler.handle(request)["defer_reason"], "cpu_psi_high")
            samples[cpu] = "some avg10=4.00 total=1\n"
            self.assertEqual(handler.handle(request)["defer_reason"], "mem_low")
            connect.assert_not_called()
            run.assert_not_called()

            samples[mem] = "MemAvailable: 16777216 kB\n"
            self.assertTrue(handler.handle(request)["ok"])
            connect.assert_called_once_with("/run/surebet-phase-b-broker/exec-broker.sock")
            run.assert_called_once()
            cmd = run.call_args.args[0]
            self.assertEqual(cmd[0], str(Path(td) / "systemd-run"))
            self.assertIn("PYTHONPATH=/opt/surebet-phase-b/current", cmd)
            host.geteuid.return_value = 1001
            run.reset_mock()
            direct = BROKER.SessionBrokerHandler(relogin_helper_path=helper)
            self.assertTrue(direct.handle(request)["ok"])
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0][:3], [sys.executable, "-B", str(helper)])
            self.assertEqual(run.call_args.kwargs["env"]["PYTHONPATH"], "/opt/surebet-phase-b/current")

    def test_r22_bare_stdlib_session_broker_keepalive_and_relogin_roundtrip(self) -> None:
        """Verify bare python3 -B -S session broker serves keepalive & relogin over AF_UNIX."""
        parent_stops = self._r22_parent_stops()
        # Keep AF_UNIX names short even with a long macOS TMPDIR. mkdtemp creates a private 0700 directory.
        with tempfile.TemporaryDirectory(prefix="r22_", dir="/tmp") as td:
            td_p = Path(td)
            self.assertEqual(stat.S_IMODE(td_p.stat().st_mode), 0o700)
            child_stops = td_p / "child-stops"
            child_stops.mkdir(mode=0o700)
            fake_vnc = td_p / "vnc-login-profile"
            fake_vnc.write_text("#!/usr/bin/env python3\nimport json; print(json.dumps({'ok': True}))\n", encoding="utf-8")
            os.chmod(str(fake_vnc), 0o700)

            fake_relogin = td_p / "phaseb-session-relogin"
            fake_relogin.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "with Path(__file__).with_name('calls').open('a') as calls: calls.write('x')\n"
                "assert os.environ.get('PHASE_B_LIVE_EXECUTION') == '0'\n"
                "act = sys.argv[sys.argv.index('--action') + 1]\n"
                "bm = sys.argv[sys.argv.index('--bookmaker') + 1]\n"
                "print(json.dumps({'ok': True, 'action': act, 'bookmaker': bm, 'status': 'logged_in', 'logged_in': True, 'balance_minor': 7700, 'relogin_attempted': act == 'relogin'}))\n",
                encoding="utf-8",
            )
            os.chmod(str(fake_relogin), 0o700)

            sock_path = td_p / "session.sock"
            exec_sock = td_p / "exec.sock"
            cpu, mem = td_p / "cpu", td_p / "meminfo"
            cpu_ok = "some avg10=8.10 avg60=6.00 avg300=5.00 total=1\n"
            mem_ok = "MemAvailable: 16777216 kB\n"
            cpu.write_text(cpu_ok, encoding="utf-8")
            mem.write_text(mem_ok, encoding="utf-8")
            # Only the handler accepts headroom fixtures and a runner choice.
            # Set those in the bare child; main still parses the real CLI and serves AF_UNIX.
            child = """
import runpy, socket, sys
from functools import partial
from pathlib import Path

sys.argv = sys.argv[1:]
root = Path(sys.argv[sys.argv.index("--socket") + 1]).parent
def private_only(event, args):
    if event == "socket.connect" and args[1] != str(root / "exec.sock"):
        raise AssertionError("unexpected socket")
    if event == "subprocess.Popen":
        helper = [sys.executable, "-B", str(root / "phaseb-session-relogin")]
        if args[0] != sys.executable or args[1][:3] != helper or args[3].get("PYTHONPATH"):
            raise AssertionError("unexpected helper")
    if event == "open" and args[0] in ("/proc/pressure/cpu", "/proc/meminfo"):
        raise AssertionError("unexpected host input")
sys.addaudithook(private_only)

listen = socket.socket.listen
def ready(sock, backlog):
    listen(sock, backlog)
    print("ready", flush=True)
socket.socket.listen = ready

broker = runpy.run_path(sys.argv[0])
# The bare interpreter has its own registry, independent of the client's STOP markers.
sys.modules["surebet.bookmaker_registry"].ACCOUNT_STOP_DIR = root / "child-stops"
main = broker["main"]
main.__globals__["SessionBrokerHandler"] = partial(
    broker["SessionBrokerHandler"], cpu_psi_path=str(root / "cpu"), meminfo_path=str(root / "meminfo"),
    use_systemd_run_for_probe=False, probe_pythonpath="",
)
raise SystemExit(main())
"""
            clean_env = {"PATH": td, "PYTHONDONTWRITEBYTECODE": "1"}
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-B",
                    "-S",
                    "-c",
                    child,
                    str(BROKER_BIN),
                    "--mode",
                    "session",
                    "--socket",
                    str(sock_path),
                    "--exec-broker-socket",
                    str(exec_sock),
                    "--socket-mode",
                    "0600",
                    "--vnc-helper",
                    str(fake_vnc),
                    "--relogin-helper",
                    str(fake_relogin),
                    "--allowed-users",
                    "",
                    "--allow-current-uid",
                ],
                cwd=td_p,
                env=clean_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                self.assertTrue(select.select([proc.stdout], [], [], 5.0)[0], "Session broker did not start")
                self.assertEqual(proc.stdout.readline(), "ready\n")
                self.assertTrue(sock_path.exists())
                bridge = UnixSocketSessionBridge(sock_path)
                ka = bridge.keepalive("FortunaSK")
                self.assertFalse(ka.get("deferred"), ka.get("defer_reason"))
                self.assertTrue(ka["logged_in"])
                self.assertEqual(ka["balance_minor"], 7700)
                self.assertEqual(ka["action"], "keepalive")
                rl = bridge.relogin("NikeSK")
                self.assertFalse(rl.get("deferred"), rl.get("defer_reason"))
                self.assertTrue(rl["logged_in"])
                self.assertTrue(rl["relogin_attempted"])
                self.assertEqual(rl["action"], "relogin")

                cpu.write_text("some avg10=28.00 total=1\n", encoding="utf-8")
                pressure = bridge.keepalive("FortunaSK")
                self.assertTrue(pressure["deferred"])
                self.assertEqual(pressure["defer_reason"], "cpu_psi_high")
                cpu.write_text(cpu_ok, encoding="utf-8")
                mem.write_text("MemAvailable: 8388608 kB\n", encoding="utf-8")
                low = bridge.relogin("NikeSK")
                self.assertTrue(low["deferred"])
                self.assertEqual(low["defer_reason"], "mem_low")
                self.assertIs(low["submit_started"], False)
                mem.write_text(mem_ok, encoding="utf-8")

                class BusyExec:
                    def handle(self, request):
                        return {"ok": False, "http_status": 409, "error": "single_flight_busy"}

                with _BrokerServerThread(exec_sock, BusyExec(), allowed_uids={os.geteuid()}):
                    busy = bridge.keepalive("FortunaSK")
                    self.assertTrue(busy["deferred"])
                    self.assertEqual(busy["defer_reason"], "exec_attempt_busy")
                self.assertEqual((td_p / "calls").read_text(), "xx")

                # The same request must stop before connect in the bridge, or at the remote broker.
                key = bookmaker_registry.BOOK_KEYS["FortunaSK"]
                parent_marker = parent_stops / key
                parent_marker.touch()
                with self.subTest(stop="parent"), mock.patch.object(socket.socket, "connect") as connect:
                    with self.assertRaises(PilotApiError) as error:
                        bridge.keepalive("FortunaSK")
                    self.assertEqual((error.exception.status, error.exception.code), (409, "access_stop"))
                    connect.assert_not_called()
                    self.assertEqual((td_p / "calls").read_text(), "xx")
                parent_marker.unlink()

                with self.subTest(stop="child"):
                    (child_stops / key).touch()
                    self.assertFalse(bridge.access_stopped("FortunaSK"))
                    with self.assertRaises(PilotApiError) as error:
                        bridge.keepalive("FortunaSK")
                    self.assertEqual((error.exception.status, error.exception.code), (409, "access_stop"))
                    self.assertEqual((td_p / "calls").read_text(), "xx")
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()
                if sock_path.exists():
                    sock_path.unlink()

    def test_r24_session_broker_pre_spawn_warm_teardown_and_busy_conflict(self) -> None:
        """R24: session-broker tears down exec-broker warm browser BEFORE touching 0700 profile; 0 SingletonLock collision."""
        _private_account_stops(self)
        with tempfile.TemporaryDirectory(prefix="pilot_broker_r24_td_") as td:
            td_p = Path(td)
            fake_vnc = td_p / "vnc-login-profile"
            fake_vnc.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            os.chmod(str(fake_vnc), 0o700)
            fake_relogin = td_p / "phaseb-session-relogin"
            fake_relogin.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            os.chmod(str(fake_relogin), 0o700)
            psi_ok = td_p / "psi_ok"
            mem_ok = td_p / "mem_ok"
            psi_ok.write_text("some avg10=4.20 avg60=4.00 avg300=3.50 total=1\n", encoding="utf-8")
            mem_ok.write_text("MemAvailable:   16777216 kB\n", encoding="utf-8")

            events: list[tuple[str, object]] = []
            busy_mode = [False]

            class _FakeExecWarmHandler:
                def handle(self, req: dict) -> dict:
                    events.append(("exec_rpc", dict(req)))
                    if busy_mode[0]:
                        return {
                            "ok": False,
                            "http_status": 409,
                            "error": "single_flight_busy",
                            "detail": "attempt active",
                        }
                    return {"ok": True, "http_status": 200, "torn_down": [req.get("bookmaker")]}

            def _fake_run(cmd, **_kw):
                events.append(("helper_run", list(cmd)))
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "bookmaker": "FortunaSK",
                            "status": "logged_in",
                            "logged_in": True,
                            "balance_minor": 5000,
                        }
                    ),
                    stderr="",
                )

            exec_sock = Path("/tmp") / f"sb_r24_exec_td_{os.getpid()}.sock"
            with _BrokerServerThread(exec_sock, _FakeExecWarmHandler(), allowed_uids={os.geteuid()}):
                handler = BROKER.SessionBrokerHandler(
                    fake_vnc,
                    relogin_helper_path=fake_relogin,
                    run_fn=_fake_run,
                    use_systemd_run_for_probe=False,
                    cpu_psi_path=str(psi_ok),
                    meminfo_path=str(mem_ok),
                    exec_broker_socket=exec_sock,
                )

                # 1) login-start, logout, check(probe), keepalive, relogin ALL teardown BEFORE helper runs!
                for req in (
                    {"action": "login-start", "bookmaker": "FortunaSK"},
                    {"action": "logout", "bookmaker": "NikeSK"},
                    {"action": "check", "bookmaker": "FortunaSK", "mode": "probe"},
                    {"action": "keepalive", "bookmaker": "FortunaSK"},
                    {"action": "relogin", "bookmaker": "NikeSK"},
                ):
                    events.clear()
                    resp = handler.handle(req)
                    self.assertEqual(resp["http_status"], 200, (req, resp))
                    self.assertEqual(len(events), 2, (req, events))
                    self.assertEqual(events[0][0], "exec_rpc")
                    self.assertEqual(events[0][1]["op"], "warm_teardown")
                    self.assertEqual(events[0][1]["bookmaker"], req["bookmaker"])
                    self.assertEqual(events[1][0], "helper_run")

                # 2) check(mode=offline) and login-stop do NOT tear down warm browser unnecessarily
                for req in (
                    {"action": "check", "bookmaker": "FortunaSK", "mode": "offline"},
                    {"action": "login-stop", "bookmaker": "FortunaSK"},
                ):
                    events.clear()
                    resp = handler.handle(req)
                    self.assertEqual(resp["http_status"], 200, (req, resp))
                    self.assertEqual([ev[0] for ev in events], ["helper_run"])

                # 3) If exec-broker is busy with an active attempt (409 single_flight_busy):
                #    - login-start / logout / check(probe) return 409 and NEVER launch helper!
                #    - keepalive / relogin defer cleanly (deferred_busy) and NEVER launch helper!
                busy_mode[0] = True
                for req in (
                    {"action": "login-start", "bookmaker": "FortunaSK"},
                    {"action": "logout", "bookmaker": "NikeSK"},
                    {"action": "check", "bookmaker": "FortunaSK", "mode": "probe"},
                ):
                    events.clear()
                    resp = handler.handle(req)
                    self.assertEqual(resp["http_status"], 409, (req, resp))
                    self.assertEqual([ev[0] for ev in events], ["exec_rpc"])

                for req in (
                    {"action": "keepalive", "bookmaker": "FortunaSK"},
                    {"action": "relogin", "bookmaker": "NikeSK"},
                ):
                    events.clear()
                    resp = handler.handle(req)
                    self.assertEqual(resp["http_status"], 200, (req, resp))
                    self.assertTrue(resp["deferred"])
                    self.assertEqual(resp["keepalive_status"], "deferred_busy")
                    self.assertEqual([ev[0] for ev in events], ["exec_rpc"])

            # 4) Fail-safe when exec-broker socket is absent (exec-broker stopped) -> helper still runs!
            missing_sock = Path("/tmp") / f"sb_r24_missing_{os.getpid()}.sock"
            self.assertFalse(missing_sock.exists())
            events.clear()
            h_missing = BROKER.SessionBrokerHandler(
                fake_vnc,
                relogin_helper_path=fake_relogin,
                run_fn=_fake_run,
                use_systemd_run_for_probe=False,
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                exec_broker_socket=missing_sock,
            )
            resp_m = h_missing.handle({"action": "login-start", "bookmaker": "FortunaSK"})
            self.assertEqual(resp_m["http_status"], 200)
            self.assertEqual([ev[0] for ev in events], ["helper_run"])

    def test_p0_2_warm_teardown_fails_closed_on_timeout_empty_corrupt_or_eacces(self) -> None:
        """P0-2 regression: session-broker fails closed on teardown timeout, EOF, corrupt JSON, non-ok, or EACCES."""
        import errno as _errno
        from unittest.mock import patch

        _private_account_stops(self)
        with tempfile.TemporaryDirectory(prefix="pilot_broker_p02_") as td:
            td_p = Path(td)
            fake_vnc = td_p / "vnc-login-profile"
            fake_vnc.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            os.chmod(str(fake_vnc), 0o700)
            fake_relogin = td_p / "phaseb-session-relogin"
            fake_relogin.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            os.chmod(str(fake_relogin), 0o700)
            psi_ok = td_p / "psi_ok"
            mem_ok = td_p / "mem_ok"
            psi_ok.write_text("some avg10=4.20 avg60=4.00 avg300=3.50 total=1\n", encoding="utf-8")
            mem_ok.write_text("MemAvailable:   16777216 kB\n", encoding="utf-8")

            helper_calls: list[list[str]] = []

            def _fake_run(cmd, **_kw):
                helper_calls.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True}), stderr="")

            # 1) Empty EOF reply & corrupt JSON reply -> MUST fail closed (503 warm_teardown_failed / deferred_busy, 0 helper calls!)
            for mode_name, wire_bytes in (
                ("empty_eof", b""),
                ("corrupt_json", b"NOT_JSON\n"),
                ("non_ok", b'{"ok":false,"error":"internal_failure"}\n'),
            ):
                sock_path = Path("/tmp") / f"sb_p02_{mode_name}_{os.getpid()}.sock"
                if sock_path.exists():
                    sock_path.unlink()
                srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                srv.bind(str(sock_path))
                srv.listen(4)
                srv.settimeout(0.2)
                stop_ev = threading.Event()

                def _serve_raw(s_obj=srv, wb=wire_bytes, sev=stop_ev) -> None:
                    while not sev.is_set():
                        try:
                            c, _ = s_obj.accept()
                        except socket.timeout:
                            continue
                        except OSError:
                            break
                        with c:
                            try:
                                c.recv(4096)
                                if wb:
                                    c.sendall(wb)
                            except OSError:
                                pass

                th = threading.Thread(target=_serve_raw, daemon=True)
                th.start()
                try:
                    h = BROKER.SessionBrokerHandler(
                        fake_vnc,
                        relogin_helper_path=fake_relogin,
                        run_fn=_fake_run,
                        use_systemd_run_for_probe=False,
                        cpu_psi_path=str(psi_ok),
                        meminfo_path=str(mem_ok),
                        exec_broker_socket=sock_path,
                    )
                    helper_calls.clear()
                    r_lo = h.handle({"action": "logout", "bookmaker": "FortunaSK"})
                    self.assertEqual(r_lo["http_status"], 503, (mode_name, r_lo))
                    self.assertEqual(r_lo["error"], "warm_teardown_failed", (mode_name, r_lo))
                    self.assertEqual(helper_calls, [], mode_name)

                    r_ka = h.handle({"action": "keepalive", "bookmaker": "FortunaSK"})
                    self.assertEqual(r_ka["http_status"], 200, (mode_name, r_ka))
                    self.assertTrue(r_ka["deferred"], (mode_name, r_ka))
                    self.assertEqual(r_ka["defer_reason"], "warm_teardown_failed", (mode_name, r_ka))
                    self.assertIs(h.handle({"action": "relogin", "bookmaker": "FortunaSK"})["submit_started"], False)
                    self.assertEqual(helper_calls, [], mode_name)
                finally:
                    stop_ev.set()
                    srv.close()
                    th.join(timeout=2.0)
                    if sock_path.exists():
                        sock_path.unlink()

            # 2) Socket timeout & EACCES MUST fail closed; ECONNREFUSED/ENOENT cleanly proceed!
            h_err = BROKER.SessionBrokerHandler(
                fake_vnc,
                relogin_helper_path=fake_relogin,
                run_fn=_fake_run,
                use_systemd_run_for_probe=False,
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                exec_broker_socket=td_p / "dummy.sock",
            )
            for exc_obj in (socket.timeout("timed out"), PermissionError(_errno.EACCES, "Permission denied")):
                helper_calls.clear()
                with patch.object(socket.socket, "connect", side_effect=exc_obj):
                    r_fc = h_err.handle({"action": "login-start", "bookmaker": "NikeSK"})
                self.assertEqual(r_fc["http_status"], 503, (exc_obj, r_fc))
                self.assertEqual(r_fc["error"], "warm_teardown_failed", (exc_obj, r_fc))
                self.assertEqual(helper_calls, [])

            for stopped_exc in (
                FileNotFoundError(_errno.ENOENT, "No such file"),
                ConnectionRefusedError(_errno.ECONNREFUSED, "Connection refused"),
            ):
                helper_calls.clear()
                with patch.object(socket.socket, "connect", side_effect=stopped_exc):
                    r_ok = h_err.handle({"action": "login-start", "bookmaker": "NikeSK"})
                self.assertEqual(r_ok["http_status"], 200, (stopped_exc, r_ok))
                self.assertEqual(len(helper_calls), 1)

    def test_r24_warm_sync_async_never_deadlocks_against_slot_lock_to_pool_lock(self) -> None:
        """P0 regression: warm_sync(True, blocking=False) must release _pool_lock before warm_status() acquires slot.lock."""
        import importlib.machinery as _imach

        _private_account_stops(self)
        exec_path = Path(__file__).resolve().parent / "phaseb-exec-broker"
        loader = _imach.SourceFileLoader("phaseb_exec_broker_deadlock_test", str(exec_path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        assert spec is not None
        exec_mod = importlib.util.module_from_spec(spec)
        loader.exec_module(exec_mod)

        with tempfile.TemporaryDirectory(prefix="pilot_broker_ab_ba_") as td:
            td_p = Path(td)
            psi_ok = td_p / "psi_ok"
            mem_ok = td_p / "mem_ok"
            psi_ok.write_text("some avg10=4.20 avg60=4.00 avg300=3.50 total=1\n", encoding="utf-8")
            mem_ok.write_text("MemAvailable:   16777216 kB\n", encoding="utf-8")

            launched = threading.Event()

            def _fake_launcher(bk: str, *, pilot_guard=None):
                del pilot_guard
                if bk == "FortunaSK" and threading.current_thread() is mgr._warm_thread:
                    launched.set()
                return {
                    "adapter": object(),
                    "driver": object(),
                    "alive_fn": lambda: True,
                    "rss_fn": lambda: 100.0,
                    "close_fn": lambda: None,
                    "tab_count": 1,
                    "parked_url": "about:blank",
                }

            mgr = exec_mod._WarmBrowserPoolManager(
                profiles_dir=td_p,
                proxy_config=str(td_p / "proxy.json"),
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                warm_stagger_sec=0.0,
                slot_launcher=_fake_launcher,
            )
            slot = mgr._slots["FortunaSK"]
            slot_locked = threading.Event()
            sync_done = threading.Event()
            slot_done = threading.Event()
            errors: list[BaseException] = []

            def _holder() -> None:
                try:
                    with slot.lock:
                        slot_locked.set()
                        time.sleep(0.08)
                        # Must acquire _pool_lock cleanly while holding slot.lock (standard lock order).
                        with mgr._pool_lock:
                            _ = mgr._desired_warm
                    slot_done.set()
                except BaseException as exc:
                    errors.append(exc)

            def _caller() -> None:
                try:
                    slot_locked.wait(timeout=2.0)
                    mgr.warm_sync(True, reason="mode_dry_run", blocking=False)
                    sync_done.set()
                except BaseException as exc:
                    errors.append(exc)

            t1 = threading.Thread(target=_holder, daemon=True)
            t2 = threading.Thread(target=_caller, daemon=True)
            t1.start()
            t2.start()
            try:
                self.assertTrue(slot_done.wait(timeout=3.0), "AB-BA deadlock: holder holding slot.lock starved on _pool_lock")
                self.assertTrue(sync_done.wait(timeout=3.0), "AB-BA deadlock: warm_sync(blocking=False) hung on slot.lock")
                self.assertEqual(errors, [])
                self.assertTrue(launched.wait(timeout=3.0), "Async warmup never launched the locked slot")
            finally:
                mgr.warm_sync(False, reason="test_done", blocking=True)
                t1.join(timeout=2.0)
                t2.join(timeout=2.0)


    def test_seven_canonical_books_cli_mapping_no_warm_and_fail_closed(self) -> None:
        """Only admitted actions reach the helper. Local status, stop, offline check and logout stay available."""
        stops = _private_account_stops(self)
        books = ("FortunaSK", "NikeSK", "Tipos", "TipsportSK", "Synottip", "Stake", "MonacoBetSK")
        self.assertEqual(BROKER.CANONICAL_SESSION_BOOKMAKERS, books)
        self.assertEqual(BROKER.ALLOWED_BOOKMAKERS, frozenset(books))
        self.assertEqual(
            BROKER.ALLOWED_SESSION_ACTIONS,
            frozenset(("login-start", "login-stop", "check", "logout")),
        )
        self.assertEqual(BROKER.PAIR_BOOKMAKERS, frozenset(("FortunaSK", "NikeSK")))

        with tempfile.TemporaryDirectory(prefix="pilot_broker_seven_") as td:
            td_p = Path(td)
            fake_vnc = td_p / "vnc-login-profile"
            fake_vnc.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            os.chmod(str(fake_vnc), 0o700)
            fake_relogin = td_p / "phaseb-session-relogin"
            fake_relogin.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            os.chmod(str(fake_relogin), 0o700)
            psi_ok = td_p / "psi_ok"
            mem_ok = td_p / "mem_ok"
            psi_ok.write_text("some avg10=4.20 avg60=4.00 avg300=3.50 total=1\n", encoding="utf-8")
            mem_ok.write_text("MemAvailable:   16777216 kB\n", encoding="utf-8")

            events: list[tuple[str, object]] = []

            class _ExecWarmHandler:
                def handle(self, req: dict) -> dict:
                    events.append(("exec_rpc", dict(req)))
                    return {"ok": True, "http_status": 200}

            def _fake_run(cmd, **_kw):
                events.append(("helper_run", list(cmd)))
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True}), stderr="")

            exec_sock = Path("/tmp") / f"sb_seven_exec_{os.getpid()}.sock"
            with _BrokerServerThread(exec_sock, _ExecWarmHandler(), allowed_uids={os.geteuid()}):
                h = BROKER.SessionBrokerHandler(
                    fake_vnc,
                    relogin_helper_path=fake_relogin,
                    run_fn=_fake_run,
                    use_systemd_run_for_probe=False,
                    cpu_psi_path=str(psi_ok),
                    meminfo_path=str(mem_ok),
                    exec_broker_socket=exec_sock,
                )
                # All canonical names, including a stopped account, with exact helper argv.
                expect_sub = {
                    "login-status": "status",
                    "login-start": "start",
                    "login-stop": "stop",
                    "check": "check-session",
                    "logout": "logout-profile",
                }
                for bk in books:
                    for act, sub in expect_sub.items():
                        events.clear()
                        resp = h.handle({"action": act, "bookmaker": bk, "mode": "probe"})
                        if bk == "MonacoBetSK" and act in ("login-start", "check"):
                            self.assertEqual((resp["http_status"], resp.get("error")), (409, "access_stop"))
                            self.assertEqual(events, [])
                            continue
                        self.assertEqual(resp["http_status"], 200, (act, bk, resp))
                        runs = [ev[1] for ev in events if ev[0] == "helper_run"]
                        self.assertEqual(len(runs), 1, (act, bk, events))
                        argv = runs[0]
                        # Exact prefix: [python, "-B", <vnc-login-profile>, <sub>, <bookmaker>, ...]
                        self.assertEqual(argv[0], sys.executable, (act, bk, argv))
                        self.assertEqual(argv[1], "-B", (act, bk, argv))
                        self.assertEqual(argv[2], str(fake_vnc), (act, bk, argv))
                        self.assertEqual(argv[3], sub, (act, bk, argv))
                        self.assertEqual(argv[4], bk, (act, bk, argv))
                        if act == "check":
                            self.assertEqual(argv[5:7], ["--mode", "probe"], (act, bk, argv))
                            self.assertEqual(argv[-1], "--json", (act, bk, argv))
                        else:
                            self.assertEqual(argv[5:], ["--json"], (act, bk, argv))
                        # All 7 canonical bookmakers coordinate warm_teardown before touching their profile.
                        rpcs = [ev[1] for ev in events if ev[0] == "exec_rpc"]
                        if act in ("login-start", "logout", "check"):
                            self.assertEqual(len(rpcs), 1, (act, bk, events))
                            self.assertEqual(rpcs[0].get("op"), "warm_teardown", (act, bk, rpcs))
                            self.assertEqual(rpcs[0].get("bookmaker"), bk, (act, bk, rpcs))
                        else:  # login-stop and login-status never tear down
                            self.assertEqual(rpcs, [], (act, bk, events))
                events.clear()
                offline = h.handle({"action": "check", "bookmaker": "MonacoBetSK", "mode": "offline"})
                self.assertEqual(offline["http_status"], 200)
                self.assertEqual([ev[0] for ev in events], ["helper_run"])
                self.assertEqual(events[0][1][3:7], ["check-session", "MonacoBetSK", "--mode", "offline"])
                # Account STOP also vetoes automation, independently of the relogin allowlist.
                for act in ("keepalive", "relogin"):
                    for ok_bk in ("FortunaSK", "NikeSK", "Tipos", "TipsportSK", "Synottip", "MonacoBetSK"):
                        events.clear()
                        resp = h.handle({"action": act, "bookmaker": ok_bk})
                        if ok_bk == "MonacoBetSK":
                            self.assertEqual((resp["http_status"], resp.get("error")), (409, "access_stop"))
                            self.assertEqual(events, [])
                            continue
                        self.assertEqual(resp["http_status"], 200, (act, ok_bk, resp))
                        self.assertEqual(len([ev for ev in events if ev[0] == "exec_rpc"]), 1, (act, ok_bk, events))
                        self.assertEqual([ev[0] for ev in events], ["exec_rpc", "helper_run"])
                    events.clear()
                    resp = h.handle({"action": act, "bookmaker": "Stake"})
                    self.assertEqual(resp["http_status"], 400, (act, "Stake", resp))
                    self.assertEqual(resp["error"], "invalid_bookmaker", (act, "Stake", resp))
                    self.assertEqual(events, [], (act, "Stake", events))
                # Invalid / unsupported fail closed with zero subprocess calls.
                for bad in (
                    {"action": "login-start", "bookmaker": "fortuna"},
                    {"action": "login-start", "bookmaker": "FORTUNASK"},
                    {"action": "login-start", "bookmaker": "Tipsport"},
                    {"action": "login-start", "bookmaker": "Stake ", "mode": "probe"},
                    {"action": "login-start", "bookmaker": "BogusSK"},
                    {"action": "login-start", "bookmaker": ""},
                    {"action": "login-start", "bookmaker": 123},
                    {"action": "launch", "bookmaker": "FortunaSK"},
                    {"action": "start", "bookmaker": "FortunaSK"},
                    {"action": "keepalive ", "bookmaker": "FortunaSK"},
                    {"bookmaker": "FortunaSK"},
                    {"action": "check", "bookmaker": "NikeSK", "mode": "bogus"},
                    {"action": "check", "bookmaker": "NikeSK", "mode": 1},
                ):
                    events.clear()
                    resp = h.handle(bad)
                    self.assertEqual(resp["http_status"], 400, (bad, resp))
                    self.assertFalse(resp["ok"], (bad, resp))
                    self.assertEqual(events, [], (bad, events))
                # Helper failure on an extra book surfaces as 503, never silent success.
                def _boom(cmd, **_kw):
                    return subprocess.CompletedProcess(
                        cmd, 7, stdout=json.dumps({"ok": False, "detail": "boom"}), stderr=""
                    )

                h_boom = BROKER.SessionBrokerHandler(
                    fake_vnc,
                    relogin_helper_path=fake_relogin,
                    run_fn=_boom,
                    use_systemd_run_for_probe=False,
                    cpu_psi_path=str(psi_ok),
                    meminfo_path=str(mem_ok),
                    exec_broker_socket=exec_sock,
                )
                for req in (
                    {"action": "login-start", "bookmaker": "Tipos"},
                    {"action": "login-stop", "bookmaker": "Synottip"},
                    {"action": "logout", "bookmaker": "MonacoBetSK"},
                ):
                    resp = h_boom.handle(req)
                    self.assertEqual(resp["http_status"], 503, (req, resp))
                    self.assertEqual(resp["error"], "vnc_helper_error", (req, resp))
                    self.assertFalse(resp["ok"], (req, resp))

                # check without structured JSON (helper crashed) also fails closed.
                def _crash(cmd, **_kw):
                    return subprocess.CompletedProcess(cmd, 12, stdout="", stderr="crash")

                h_crash = BROKER.SessionBrokerHandler(
                    fake_vnc,
                    relogin_helper_path=fake_relogin,
                    run_fn=_crash,
                    use_systemd_run_for_probe=False,
                    cpu_psi_path=str(psi_ok),
                    meminfo_path=str(mem_ok),
                    exec_broker_socket=exec_sock,
                )
                resp = h_crash.handle({"action": "check", "bookmaker": "Synottip"})
                self.assertEqual(resp["http_status"], 503, resp)
                self.assertEqual(resp["error"], "vnc_helper_error", resp)

                # The same handler must see a new STOP before teardown or helper dispatch.
                (stops / bookmaker_registry.BOOK_KEYS["FortunaSK"]).touch()
                for act in ("login-start", "check", "keepalive", "relogin"):
                    events.clear()
                    resp = h.handle({"action": act, "bookmaker": "FortunaSK"})
                    self.assertEqual((resp["http_status"], resp.get("error")), (409, "access_stop"))
                    self.assertEqual(events, [])

    def test_r31c_fork_exhaustion_deferral_and_non_masking(self) -> None:
        """Fork/thread exhaustion defers keepalive, defers relogin only with submit_started=false, and marks check transient without masking gates."""
        from unittest.mock import patch

        _private_account_stops(self)
        with tempfile.TemporaryDirectory(prefix="pilot_broker_r31c_") as td:
            td_p = Path(td)
            fake_vnc = td_p / "vnc-login-profile"
            fake_vnc.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            os.chmod(str(fake_vnc), 0o700)
            fake_relogin = td_p / "phaseb-session-relogin"
            fake_relogin.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            os.chmod(str(fake_relogin), 0o700)
            psi_ok = td_p / "psi_ok"
            mem_ok = td_p / "mem_ok"
            psi_ok.write_text("some avg10=3.10 avg60=3.00 avg300=2.50 total=1\n", encoding="utf-8")
            mem_ok.write_text("MemAvailable:   16777216 kB\n", encoding="utf-8")

            def _make_handler(run_fn):
                return BROKER.SessionBrokerHandler(
                    fake_vnc,
                    relogin_helper_path=fake_relogin,
                    run_fn=run_fn,
                    use_systemd_run_for_probe=False,
                    cpu_psi_path=str(psi_ok),
                    meminfo_path=str(mem_ok),
                    exec_broker_socket="",
                )

            tokens = (
                "can't start new thread",
                "Resource temporarily unavailable",
                "fork rejected",
                "pthread_create failed",
                "fork_limit_busy",
                "broker_thread_exhausted",
            )
            for idx, tok in enumerate(tokens):
                # keepalive without JSON and relogin with submit_started=false -> deferred_busy, no raw stderr leak
                secret_stderr = f"{tok} Bearer supersecret123 cookie=sid999"
                h_ka = _make_handler(lambda cmd, _s=secret_stderr, **_kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr=_s))
                h_re = _make_handler(lambda cmd, _s=secret_stderr, **_kw: subprocess.CompletedProcess(
                    cmd, 12, stdout='{"ok": false, "error": "relogin_error", "submit_started": false}', stderr=_s))
                with patch("sys.stderr"):
                    unproven = h_ka.handle({"action": "relogin", "bookmaker": "FortunaSK"})
                self.assertEqual((unproven["http_status"], unproven["error"], unproven["detail"]), (503, "vnc_helper_error", "helper_rc_1"), tok)
                for act, handler in (("keepalive", h_ka), ("relogin", h_re)):
                    resp = handler.handle({"action": act, "bookmaker": "FortunaSK"})
                    self.assertEqual(resp["http_status"], 200, (tok, act, resp))
                    self.assertTrue(resp["ok"], (tok, act, resp))
                    self.assertTrue(resp["deferred"], (tok, act, resp))
                    self.assertEqual(resp["defer_reason"], "fork_limit_busy", (tok, act, resp))
                    self.assertEqual(resp["keepalive_status"], "deferred_busy", (tok, act, resp))
                    self.assertNotIn("supersecret123", resp["detail"])
                    self.assertNotIn("sid999", resp["detail"])

                # check with parsed JSON -> sanitized + transient=True + defer_reason=fork_limit_busy
                h_chk_parsed = _make_handler(
                    lambda cmd, _t=tok, **_kw: subprocess.CompletedProcess(
                        cmd,
                        1,
                        stdout=json.dumps(
                            {
                                "ok": False,
                                "bookmaker": "TipsportSK",
                                "status": "needs_attention",
                                "logged_in": False,
                                "error": "probe_failed",
                                "detail": f"{_t} token=abc123",
                            }
                        ),
                        stderr="",
                    )
                )
                resp_cp = h_chk_parsed.handle({"action": "check", "bookmaker": "TipsportSK", "mode": "probe"})
                self.assertEqual(resp_cp["http_status"], 200, (tok, resp_cp))
                self.assertTrue(resp_cp["transient"], (tok, resp_cp))
                self.assertEqual(resp_cp["defer_reason"], "fork_limit_busy", (tok, resp_cp))
                self.assertNotIn("abc123", resp_cp["detail"])

                # check with no parsed JSON -> 503 probe_failed transient=True defer_reason=fork_limit_busy
                h_chk_raw = _make_handler(
                    lambda cmd, _s=secret_stderr, _i=idx, **_kw: subprocess.CompletedProcess(
                        cmd, 1, stdout=_s if _i % 2 == 0 else "", stderr="" if _i % 2 == 0 else _s
                    )
                )
                resp_cr = h_chk_raw.handle({"action": "check", "bookmaker": "Synottip", "mode": "probe"})
                self.assertEqual(resp_cr["http_status"], 503, (tok, resp_cr))
                self.assertFalse(resp_cr["ok"], (tok, resp_cr))
                self.assertEqual(resp_cr["error"], "probe_failed", (tok, resp_cr))
                self.assertTrue(resp_cr["transient"], (tok, resp_cr))
                self.assertEqual(resp_cr["defer_reason"], "fork_limit_busy", (tok, resp_cr))
                self.assertNotIn("supersecret123", resp_cr["detail"])
                self.assertNotIn("sid999", resp_cr["detail"])

            # Never mask guest_detected=True or permanent HTTP/WAF/CAPTCHA/2FA gates
            permanent_cases = [
                {"ok": False, "guest_detected": True, "detail": "can't start new thread"},
                {"ok": False, "gate_kind": "http_401_unauthorized", "detail": "can't start new thread"},
                {"ok": False, "gate_kind": "http_403_forbidden", "detail": "fork rejected"},
                {"ok": False, "gate_kind": "http_407_proxy_auth", "detail": "pthread_create"},
                {"ok": False, "gate_kind": "http_429_rate_limit", "detail": "fork_limit_busy"},
                {"ok": False, "gate_kind": "captcha", "detail": "broker_thread_exhausted"},
                {"ok": False, "gate_kind": "challenge_2fa", "detail": "resource temporarily unavailable"},
                {"ok": False, "gate_kind": "cloudflare_waf", "detail": "can't start new thread"},
            ]
            for payload in permanent_cases:
                h_perm = _make_handler(
                    lambda cmd, _p=payload, **_kw: subprocess.CompletedProcess(
                        cmd, 1, stdout=json.dumps(_p), stderr="can't start new thread"
                    )
                )
                r_chk = h_perm.handle({"action": "check", "bookmaker": "TipsportSK", "mode": "probe"})
                self.assertEqual(r_chk["http_status"], 200)
                self.assertNotIn("defer_reason", r_chk, (payload, r_chk))
                self.assertNotIn("transient", r_chk, (payload, r_chk))
                r_ka = h_perm.handle({"action": "keepalive", "bookmaker": "FortunaSK"})
                self.assertEqual(r_ka["http_status"], 503, (payload, r_ka))
                self.assertEqual(r_ka["error"], "vnc_helper_error", (payload, r_ka))

    def test_session_handle_strictly_serialized_and_stop_owns_active_login(self) -> None:
        """Serialized handle calls; login-stop forwards only the named bookmaker, never a bare stop."""
        _private_account_stops(self)
        with tempfile.TemporaryDirectory(prefix="pilot_broker_serial_") as td:
            td_p = Path(td)
            fake_vnc = td_p / "vnc-login-profile"
            fake_vnc.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            os.chmod(str(fake_vnc), 0o700)
            fake_relogin = td_p / "phaseb-session-relogin"
            fake_relogin.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            os.chmod(str(fake_relogin), 0o700)
            psi_ok = td_p / "psi_ok"
            mem_ok = td_p / "mem_ok"
            psi_ok.write_text("some avg10=4.20 avg60=4.00 avg300=3.50 total=1\n", encoding="utf-8")
            mem_ok.write_text("MemAvailable:   16777216 kB\n", encoding="utf-8")

            state = {"active": 0, "peak": 0}
            state_lock = threading.Lock()
            cmds: list[list[str]] = []

            def _slow(cmd, **_kw):
                with state_lock:
                    state["active"] += 1
                    state["peak"] = max(state["peak"], state["active"])
                time.sleep(0.05)
                with state_lock:
                    state["active"] -= 1
                cmds.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True}), stderr="")

            h = BROKER.SessionBrokerHandler(
                fake_vnc,
                relogin_helper_path=fake_relogin,
                run_fn=_slow,
                use_systemd_run_for_probe=False,
                cpu_psi_path=str(psi_ok),
                meminfo_path=str(mem_ok),
                exec_broker_socket="",
            )
            results: list[dict] = []

            def _call(act: str, bk: str) -> None:
                results.append(h.handle({"action": act, "bookmaker": bk}))

            threads = [
                threading.Thread(target=_call, args=("login-start", "Tipos")),
                threading.Thread(target=_call, args=("check", "Tipos")),
                threading.Thread(target=_call, args=("login-stop", "Tipos")),
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)
            self.assertEqual(len(results), 3, results)
            self.assertTrue(all(r["http_status"] == 200 for r in results), results)
            self.assertEqual(state["peak"], 1, state)
            self.assertCountEqual([c[3] for c in cmds], ["start", "check-session", "stop"])
            # Anchor after the executable: [python, "-B", <helper>, "stop", <bookmaker>, "--json"].
            stop_cmds = [c for c in cmds if c[3] == "stop"]
            self.assertEqual(len(stop_cmds), 1, cmds)
            self.assertEqual(stop_cmds[0][3:], ["stop", "Tipos", "--json"], stop_cmds[0])


class TestExecBrokerR27DryOnlyPairs(unittest.TestCase):
    """All 15 Slovak pairs dry-run; the 14 non-FN pairs are locked dry-only; Stake is excluded."""

    @classmethod
    def setUpClass(cls) -> None:
        exec_bin = BROKER_DIR / "phaseb-exec-broker"
        loader = importlib.machinery.SourceFileLoader("phaseb_exec_broker_mod_r27", str(exec_bin))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        assert spec is not None
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        cls.exec_mod = mod

    def test_warm_order_locked_and_seven_slots_and_adapter_factory_wiring(self) -> None:
        from surebet.execution.pilot_contracts import SESSION_BOOKMAKERS

        self.assertEqual(self.exec_mod.WARM_BOOKMAKER_ORDER, ("FortunaSK", "NikeSK", "Tipos"))
        self.assertEqual(self.exec_mod.DEFAULT_PILOT_PAIR, ("FortunaSK", "NikeSK"))
        self.assertEqual(self.exec_mod.ALLOWED_BOOKMAKERS, frozenset(("FortunaSK", "NikeSK")))
        self.assertEqual(self.exec_mod.WARM_SLOT3_MIN_MEM_GIB, 10.2)
        with tempfile.TemporaryDirectory() as td:
            mgr = self.exec_mod._WarmBrowserPoolManager(
                profiles_dir=Path(td) / "profiles",
                proxy_config=Path(td) / "proxy.json",
                chrome_bin="/bin/false",
                cpu_psi_path="",
                meminfo_path="",
                warm_stagger_sec=0.0,
            )
            self.assertEqual(set(mgr._slots.keys()), set(SESSION_BOOKMAKERS))
            self.assertEqual(set(mgr._slot_holdoff_until.keys()), set(self.exec_mod.WARM_ALL_BOOKMAKER_ORDER))

        src = (BROKER_DIR / "phaseb-exec-broker").read_text(encoding="utf-8")
        for cls_name in (
            "TiposDryRunAdapter",
            "SynottipDryRunAdapter",
            "TipsportDryRunAdapter",
            "StakeDryRunAdapter",
            "MonacoBetDryRunAdapter",
        ):
            self.assertIn(cls_name, src)

    def test_all_15_pairs_dry_only_guards_and_no_park_for_non_warm(self) -> None:
        from surebet.execution.pilot_contracts import NON_LIVE_BOOKMAKERS, PILOT_DRY_PAIRS
        from surebet.execution import tests_pilot_warm_parallel as warm

        _private_account_stops(self)
        with tempfile.TemporaryDirectory() as td:
            ads = {b: warm._FakeWarmAdapter(b, clock=lambda: 1790000000.0) for b in (
                "FortunaSK", "NikeSK", "Tipos", "TipsportSK", "Synottip", "Stake", "MonacoBetSK"
            )}
            fixture = warm.TestPilotWarmParallelAndWaterfall()
            pool, handler = fixture._make_clear_pool_and_handler(Path(td), ads)
            try:
                self.assertEqual(len(PILOT_DRY_PAIRS), 15)
                for idx, pair in enumerate(PILOT_DRY_PAIRS):
                    pair_list = list(pair)
                    if pair != ("FortunaSK", "NikeSK"):
                        for bad_dry in (False, 1, "true", None):
                            res = handler.handle({
                                "op": "start_attempt",
                                "attempt_id": f"bad-{idx}-{bad_dry}",
                                "dry_run": bad_dry,
                                "pair": pair_list,
                            })
                            self.assertFalse(res["ok"], (pair, bad_dry, res))
                    aid = f"r27-ok-{idx}"
                    res_ok = handler.handle({
                        "op": "start_attempt",
                        "attempt_id": aid,
                        "dry_run": True,
                        "pair": pair_list,
                    })
                    if "MonacoBetSK" in pair:
                        self.assertEqual((res_ok["ok"], res_ok.get("error")), (False, "access_stop"))
                        self.assertEqual(res_ok["http_status"], 409)
                        self.assertIsNone(handler._active_attempt_id)
                        self.assertIsNone(handler._lock_fd)
                        self.assertFalse((Path(td) / "audit" / aid).exists())
                        continue
                    self.assertTrue(res_ok["ok"], (pair, res_ok))
                    self.assertEqual(handler._active_attempt_id, aid)
                    if pair != ("FortunaSK", "NikeSK"):
                        for bk in pair:
                            for forbidden_op in ("submit_leg", "recheck_prepared_leg", "cancel_leg_online", "prepare_leg"):
                                denied = handler.handle({
                                    "op": forbidden_op,
                                    "attempt_id": aid,
                                    "bookmaker": bk,
                                    "dry_run": True,
                                })
                                self.assertFalse(denied["ok"], (pair, forbidden_op, denied))
                        # Second prepare_parallel (retry) must be blocked.
                        if pair in (("FortunaSK", "Synottip"), ("TipsportSK", "Synottip"), ("Tipos", "Synottip")):
                            legs = {
                                bk: {
                                    "match_url": self.exec_mod.DEFAULT_SESSION_URLS[bk],
                                    "market": "1x2",
                                    "selection": "1",
                                    "stake_eur": 5,
                                    "min_acceptable_odds": "2.00",
                                    "expected_odds": "2.00",
                                }
                                for bk in pair
                            }
                            p1 = handler.handle({"op": "prepare_parallel", "attempt_id": aid, "legs": legs})
                            self.assertTrue(p1["ok"], (pair, p1))
                            p2 = handler.handle({"op": "prepare_parallel", "attempt_id": aid, "legs": legs})
                            self.assertFalse(p2["ok"], (pair, p2))
                            self.assertEqual(p2["error"], "prepare_retry_blocked")
                            clr = handler.handle({
                                "op": "clear_betslips_and_park",
                                "attempt_id": aid,
                                "bookmakers": pair_list,
                                "park": True,
                            })
                            self.assertTrue(clr["ok"], clr)
                            for bk in pair:
                                if bk in NON_LIVE_BOOKMAKERS and bk not in self.exec_mod.WARM_BOOKMAKER_ORDER:
                                    self.assertNotIn(bk, clr["parked"])
                    fin = handler.handle({"op": "finish_attempt", "attempt_id": aid, "summary": None})
                    self.assertTrue(fin["ok"], (pair, fin))
                    self.assertEqual(handler._owned_cleanup_cache, {})
                    for bk in pair:
                        if bk in NON_LIVE_BOOKMAKERS:
                            self.assertFalse(pool.has_active_slot(bk))

                stake = handler.handle({"op": "start_attempt", "attempt_id": "stake", "dry_run": True,
                                        "pair": ["TipsportSK", "Stake"]})
                self.assertFalse(stake["ok"])

                # Live env lock blocks every non-FN pair even when dry_run=True
                handler._env["PHASE_B_LIVE_EXECUTION"] = "1"
                denied_env = handler.handle({
                    "op": "start_attempt",
                    "attempt_id": "r27-env-live-blocked",
                    "dry_run": True,
                    "pair": ["TipsportSK", "MonacoBetSK"],
                })
                self.assertFalse(denied_env["ok"])
                self.assertEqual(denied_env["error"], "dry_only")
            finally:
                handler.cleanup_all()

    def test_r32_warm_teardown_includes_tier23_slots_and_reports_unconfirmed_close(self) -> None:
        from surebet.execution import tests_pilot_warm_parallel as warm

        _private_account_stops(self)
        with tempfile.TemporaryDirectory() as td:
            active_books = ("FortunaSK", "NikeSK", "Tipos", "Synottip", "MonacoBetSK", "TipsportSK")
            ads = {
                b: warm._FakeWarmAdapter(b, clock=lambda: 1790000000.0)
                for b in (*active_books, "Stake")
            }
            fixture = warm.TestPilotWarmParallelAndWaterfall()
            pool, handler = fixture._make_clear_pool_and_handler(Path(td), ads)
            try:
                for bk in active_books:
                    if bk == "MonacoBetSK":
                        # Teardown must still handle a slot left by an earlier admission.
                        old = pool._slot_launcher(bk)
                        slot = pool._slots[bk]
                        slot.adapter, slot.driver = old["adapter"], old["driver"]
                        slot.custom_alive_fn, slot.custom_close_fn = old["alive_fn"], old["close_fn"]
                        slot.browser_mode, slot.state = "warm", "ready"
                        continue
                    pool.acquire_slot_adapter(bk)
                    pool.park_slot(bk, clear_betslip=False)
                # Ensure Stake stays off and is not reported as torn down.
                self.assertFalse(pool.has_active_slot("Stake"))

                res = handler.handle({"op": "warm_teardown", "reason": "vnc_login_start:Synottip"})
                self.assertTrue(res["ok"], res)
                self.assertEqual(set(res["torn_down"]), set(active_books))
                self.assertNotIn("Stake", res["torn_down"])
                wp = res["warm_pool"]
                self.assertEqual(wp["state"], "off")
                self.assertFalse(wp["desired_warm"])
                for bk in active_books:
                    self.assertIn(bk, wp["browsers"], wp)
                    self.assertEqual(wp["browsers"][bk]["state"], "off", (bk, wp["browsers"][bk]))

                # Single-slot Tier-2/3 teardown also includes that slot in warm_pool["browsers"].
                pool.acquire_slot_adapter("Synottip")
                pool.park_slot("Synottip", clear_betslip=False)
                res_one = handler.handle(
                    {"op": "warm_teardown", "bookmaker": "Synottip", "reason": "vnc_login_start:Synottip"}
                )
                self.assertTrue(res_one["ok"], res_one)
                self.assertEqual(res_one["torn_down"], ["Synottip"])
                self.assertEqual(res_one["warm_pool"]["browsers"]["Synottip"]["state"], "off")

                # Unconfirmed close on Tier-2/3 slot surfaces state="error" / CLOSE_UNCONFIRMED (fail-closed!).
                class _StuckProc:
                    pid = 999999

                    def poll(self):
                        return None

                    def send_signal(self, _sig):
                        pass

                    def terminate(self):
                        pass

                    def kill(self):
                        pass

                    def wait(self, timeout=None):
                        del timeout
                        raise subprocess.TimeoutExpired("chromium", 1)

                slot = pool._slots["Synottip"]
                with slot.lock:
                    slot.proc = _StuckProc()
                    slot.state = "ready"
                    slot.browser_mode = "warm"
                res_fail = handler.handle({"op": "warm_teardown", "reason": "vnc_login_start:Synottip"})
                self.assertFalse(res_fail["ok"], res_fail)
                self.assertEqual(res_fail["http_status"], 503)
                self.assertEqual(res_fail["error"], self.exec_mod.CLOSE_UNCONFIRMED)
                snap = pool.warm_status(include_bookmakers=("Synottip",))
                self.assertEqual(snap["state"], "degraded")
                self.assertEqual(snap["browsers"]["Synottip"]["state"], "error")
                self.assertEqual(snap["browsers"]["Synottip"]["last_error"], self.exec_mod.CLOSE_UNCONFIRMED)
                # Clear fake stuck proc so cleanup_all exits cleanly.
                with slot.lock:
                    slot.proc = None
                    slot.state = "off"
                    slot.last_error = None
                pool.set_close_failed(False)
            finally:
                handler.cleanup_all()

    def test_r32_tier23_health_transient_vs_fail_closed_and_broken_cdp_recovery(self) -> None:
        from contextlib import nullcontext, redirect_stderr
        import io
        import types
        from unittest import mock

        from surebet.execution.adapters.base import SessionHealthResult as AdpHealth, SessionHealthStatus
        from surebet.execution.adapters.driver import NavigationResponse
        from surebet.execution.readers.models import AccessGateKind, AccessGateSignals, AccessGateVerdict
        from surebet.execution import tests_pilot_warm_parallel as warm

        _private_account_stops(self)

        class _StubDriver:
            def __init__(self, url: str) -> None:
                self.url = url

            def readonly_page_view(self):
                return object()

            def query_all(self, _sel: str):
                return []

            def wait_ms(self, _ms: int) -> None:
                pass

        class _StubAdapter:
            def _wrapper(self):
                return None

        no_gate = AccessGateVerdict(blocked=False, kind=AccessGateKind.NONE, signals=AccessGateSignals())
        with mock.patch("surebet.execution.readers.waf.detect_access_gate", return_value=no_gate):
            # Transport error_text -> transient=True, gate="none", redacted
            for bk, url in (
                ("Synottip", "https://sport.synottip.sk/"),
                ("MonacoBetSK", "https://kurzy.monacobet.sk/kurzy"),
            ):
                drv = _StubDriver(url)
                h = self.exec_mod._check_tier23_shell_session_health(
                    bk, drv, _StubAdapter(), {"status": None, "error_text": "net::ERR_CONNECTION_RESET Bearer secret999", "url": url}
                )
                ser = self.exec_mod._serialize_session_health(h)
                self.assertEqual(ser["attention_reason"], "transport_error", ser)
                self.assertEqual(ser["gate"], "none", ser)
                self.assertTrue(ser["transient"], ser)
                self.assertNotIn("secret999", ser["detail"])

                # HTTP 502 / 503 / 504 -> transient=True, gate="none", http_status preserved
                for code in (502, 503, 504):
                    h5 = self.exec_mod._check_tier23_shell_session_health(
                        bk, drv, _StubAdapter(), {"status": code, "url": url}
                    )
                    s5 = self.exec_mod._serialize_session_health(h5)
                    self.assertEqual(s5["attention_reason"], f"http_{code}", s5)
                    self.assertEqual(s5["gate"], "none", s5)
                    self.assertEqual(s5["gate_reason"], f"http_{code}", s5)
                    self.assertEqual(s5["http_status"], code, s5)
                    self.assertTrue(s5["transient"], s5)

                # status=None with non-https URL -> transient main_document_load_failed
                for bad_url in ("about:blank", "chrome-error://chromewebdata/", ""):
                    hb = self.exec_mod._check_tier23_shell_session_health(
                        bk, _StubDriver(bad_url), _StubAdapter(), {"status": None, "url": bad_url}
                    )
                    sb = self.exec_mod._serialize_session_health(hb)
                    self.assertEqual(sb["attention_reason"], "main_document_load_failed", (bad_url, sb))
                    self.assertEqual(sb["gate"], "none", (bad_url, sb))
                    self.assertTrue(sb["transient"], (bad_url, sb))

                # HTTP 401 / 403 / 407 / 429 / 404 -> STRICTLY non-transient & exact gate
                for code, expected_gate in (
                    (401, "http_401_unauthorized"),
                    (403, "http_403_forbidden"),
                    (407, "http_407_proxy_auth"),
                    (429, "http_429_rate_limit"),
                    (404, "unexpected_html"),
                ):
                    h4 = self.exec_mod._check_tier23_shell_session_health(
                        bk, drv, _StubAdapter(), {"status": code, "url": url}
                    )
                    s4 = self.exec_mod._serialize_session_health(h4)
                    self.assertEqual(s4["gate"], expected_gate, (code, s4))
                    self.assertEqual(s4["http_status"], code, (code, s4))
                    self.assertFalse(s4["transient"], (code, s4))

                # HTTP 200 on wrong origin -> non-transient unexpected_origin
                ho = self.exec_mod._check_tier23_shell_session_health(
                    bk, _StubDriver("http://evil.example/"), _StubAdapter(), {"status": 200, "url": "http://evil.example/"}
                )
                so = self.exec_mod._serialize_session_health(ho)
                self.assertEqual(so["attention_reason"], "unexpected_origin", so)
                self.assertFalse(so["transient"], so)

        # Chromium error-page verdicts -> transient main_document_load_failed; real gates -> non-transient
        for err_reason in (
            "browser_error_page_dom:neterror",
            "browser_error_page:chrome-error://chromewebdata/",
            "navigation_error:ERR_TIMED_OUT",
        ):
            v = AccessGateVerdict(
                blocked=True,
                kind=AccessGateKind.UNEXPECTED_HTML,
                reason=err_reason,
                signals=AccessGateSignals(),
            )
            with mock.patch("surebet.execution.readers.waf.detect_access_gate", return_value=v):
                hs = self.exec_mod._check_tier23_shell_session_health(
                    "Synottip", _StubDriver("https://sport.synottip.sk/"), _StubAdapter(), {"status": 200}
                )
                ss = self.exec_mod._serialize_session_health(hs)
                self.assertEqual(ss["attention_reason"], "main_document_load_failed", ss)
                self.assertEqual(ss["gate"], "none", ss)
                self.assertTrue(ss["transient"], ss)

        for perm_kind, perm_reason in (
            (AccessGateKind.CLOUDFLARE_WAF, "cf_challenge"),
            (AccessGateKind.CAPTCHA, "recaptcha"),
            (AccessGateKind.LOGIN_REQUIRED, "otp_required"),
            (AccessGateKind.GEO_BLOCK, "geo_blocked"),
            (AccessGateKind.MAINTENANCE, "maintenance_banner"),
            (AccessGateKind.UNEXPECTED_HTML, "unexpected_body_shape"),
        ):
            v = AccessGateVerdict(blocked=True, kind=perm_kind, reason=perm_reason, signals=AccessGateSignals())
            with mock.patch("surebet.execution.readers.waf.detect_access_gate", return_value=v):
                hp = self.exec_mod._check_tier23_shell_session_health(
                    "Synottip", _StubDriver("https://sport.synottip.sk/"), _StubAdapter(), {"status": 200}
                )
                sp = self.exec_mod._serialize_session_health(hp)
                self.assertEqual(sp["gate"], perm_kind.value, sp)
                self.assertFalse(sp["transient"], sp)

        # _serialize_session_health refuses transient=True on permanent gates, 4xx, or logged_out
        for bad_h in (
            AdpHealth(
                bookmaker="Synottip",
                status=SessionHealthStatus.NEEDS_ATTENTION,
                logged_in=False,
                healthy=False,
                needs_attention=True,
                attention_reason="http_404",
                gate=AccessGateKind.UNEXPECTED_HTML,
                metadata={"transient": True, "http_status": 404},
            ),
            AdpHealth(
                bookmaker="Synottip",
                status=SessionHealthStatus.NEEDS_ATTENTION,
                logged_in=False,
                healthy=False,
                needs_attention=True,
                attention_reason="transport_error",
                gate=AccessGateKind.HTTP_403_FORBIDDEN,
                metadata={"transient": True, "http_status": 403},
            ),
            AdpHealth(
                bookmaker="Synottip",
                status=SessionHealthStatus.LOGGED_OUT,
                logged_in=False,
                healthy=False,
                metadata={"transient": True},
            ),
            AdpHealth(
                bookmaker="Synottip",
                status=SessionHealthStatus.NEEDS_ATTENTION,
                logged_in=False,
                healthy=False,
                needs_attention=True,
                attention_reason="challenge_2fa",
                gate=AccessGateKind.NONE,
                metadata={"transient": True},
            ),
        ):
            self.assertFalse(self.exec_mod._serialize_session_health(bad_h)["transient"], bad_h)

        # _SettlingDriver: broken client short-circuits ensure_network_enabled() & goto() without 7s settle sleep
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            prof = td_p / "profiles" / "Synottip"
            prof.mkdir(parents=True, mode=0o700)
            pool = self.exec_mod._WarmBrowserPoolManager(
                profiles_dir=td_p / "profiles",
                proxy_config=td_p / "proxy.json",
                chrome_bin="/bin/false",
                cpu_psi_path="",
                meminfo_path="",
                warm_stagger_sec=0.0,
            )

            class _FakeClient:
                def __init__(self, _ws: str, timeout: float = 18.0) -> None:
                    del timeout
                    self._broken = False
                    self.sent: list[str] = []

                @property
                def is_broken(self) -> bool:
                    return self._broken

                def send(self, method: str, params=None, *, session_id=None, timeout=None):
                    del params, session_id, timeout
                    self.sent.append(method)
                    if method == "Target.getTargets":
                        return {"targetInfos": [{"targetId": "t1", "type": "page"}]}
                    if method == "Target.attachToTarget":
                        return {"sessionId": "s1"}
                    if method == "Network.enable":
                        self._broken = True
                        return {}
                    return {}

                def close(self) -> None:
                    pass

            class _FakeProc:
                pid = 12345

                def poll(self):
                    return 0

            class _FakeRelayHandle:
                port = 18080

            with (
                mock.patch.object(self.exec_mod, "_load_proxy_route_fail_closed", return_value={"mode": "proxy", "scheme": "http", "host": "127.0.0.1", "port": 3128, "username": "u", "password": "p"}),
                mock.patch("tools.prefill_proxy.relay", return_value=nullcontext(_FakeRelayHandle())),
                mock.patch("subprocess.Popen", return_value=_FakeProc()),
                mock.patch.object(self.exec_mod, "_wait_cdp_ws", return_value="ws://127.0.0.1:9999/devtools/browser/1"),
                mock.patch("surebet.execution.adapters.driver.ActiveCdpClient", _FakeClient),
                mock.patch("surebet.execution.adapters.driver.enforce_single_cdp_tab", return_value=1),
                mock.patch.object(self.exec_mod, "_settle_page_after_goto") as settle_mock,
            ):
                slot = pool._slots["Synottip"]
                with slot.lock:
                    _ad, drv = pool._launch_slot_locked(slot)
                drv._network_enabled = False
                self.assertFalse(drv.ensure_network_enabled())
                self.assertTrue(slot.client.is_broken)
                t0 = time.monotonic()
                resp = drv.goto("https://sport.synottip.sk/", force_full=True)
                self.assertEqual(resp.error_text, "cdp_transport_broken")
                self.assertLess(time.monotonic() - t0, 0.5)
                settle_mock.assert_not_called()

                # super().goto returning error_text also skips _settle_page_after_goto
                slot.client._broken = False
                drv._network_enabled = True
                with mock.patch(
                    "surebet.execution.adapters.driver.ActiveCdpPageDriver.goto",
                    return_value=NavigationResponse(url="https://sport.synottip.sk/", status=None, error_text="net::ERR_ABORTED"),
                ):
                    r2 = drv.goto("https://sport.synottip.sk/", force_full=True)
                self.assertEqual(r2.error_text, "net::ERR_ABORTED")
                settle_mock.assert_not_called()
                pool.close_browser()

        # acquire_slot_adapter retires broken warm slot and falls back to cold_fallback;
        # check_session_health on broken CDP client returns transient transport_error & retires slot.
        with tempfile.TemporaryDirectory() as td:
            ads = {
                "FortunaSK": warm._FakeWarmAdapter("FortunaSK", clock=lambda: 1790000000.0),
                "NikeSK": warm._FakeWarmAdapter("NikeSK", clock=lambda: 1790000000.0),
                "Synottip": warm._FakeWarmAdapter("Synottip", clock=lambda: 1790000000.0),
            }
            fixture = warm.TestPilotWarmParallelAndWaterfall()
            pool, handler = fixture._make_clear_pool_and_handler(Path(td), ads)
            try:
                pool.acquire_slot_adapter("Synottip")
                pool.park_slot("Synottip", clear_betslip=False)
                slot = pool._slots["Synottip"]
                with slot.lock:
                    slot.driver.ensure_network_enabled = lambda: False
                    slot.client = types.SimpleNamespace(is_broken=True)
                launch_count = [0]
                orig_launcher = pool._slot_launcher

                def _counting_launcher(bk, *, pilot_guard=None):
                    launch_count[0] += 1
                    return orig_launcher(bk, pilot_guard=pilot_guard)

                pool._slot_launcher = _counting_launcher
                _ad2, _drv2, mode2, _ms2 = pool.acquire_slot_adapter("Synottip")
                self.assertEqual(mode2, "cold_fallback")
                self.assertEqual(launch_count[0], 1)

                # Now simulate dead WebSocket during check_session_health RPC
                slot.state = "ready"
                slot.browser_mode = "warm"
                live_client = types.SimpleNamespace(is_broken=False)

                def _broken_goto(url, **_kw):
                    live_client.is_broken = True
                    return NavigationResponse(url=url, status=None, error_text="cdp_transport_broken")

                with slot.lock:
                    slot.driver.ensure_network_enabled = lambda: True
                    slot.driver.goto = _broken_goto
                    slot.adapter.check_session_health = lambda **_kw: self.fail(
                        "DOM check must not run on dead WS"
                    )
                    slot.client = live_client
                stderr_buf = io.StringIO()
                with redirect_stderr(stderr_buf):
                    chk = handler.handle({"op": "check_session_health", "bookmaker": "Synottip"})
                self.assertTrue(chk["ok"], chk)
                self.assertEqual(chk["health"]["status"], "needs_attention", chk)
                self.assertEqual(chk["health"]["attention_reason"], "transport_error", chk)
                self.assertEqual(chk["health"]["gate"], "none", chk)
                self.assertTrue(chk["health"]["transient"], chk)
                self.assertEqual(chk["health"]["detail"], "cdp_transport_broken", chk)
                self.assertFalse(pool.has_active_slot("Synottip"))
                self.assertEqual(slot.state, "error")
                self.assertIn("bookmaker=Synottip", stderr_buf.getvalue())
                self.assertIn("reason=transport_error", stderr_buf.getvalue())
                self.assertIn("transient=True", stderr_buf.getvalue())
            finally:
                handler.cleanup_all()


if __name__ == "__main__":
    unittest.main(verbosity=2)
