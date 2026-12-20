"""R31 offline unit tests: ActiveCdpClient timeout circuit-breaker & warm_sync logged_in_bookmakers."""
from __future__ import annotations

import json
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from surebet.execution.adapters.driver import ActiveCdpClient, BrowserDriverError
from surebet.execution.journal import ExecutionJournal
from surebet.execution.pilot_audit import PilotAuditStore
from surebet.execution.pilot_contracts import SESSION_BOOKMAKERS
from surebet.execution.pilot_engine import PilotEngine, _logged_in_warm_bookmakers
from surebet.execution.pilot_store import PilotStore

NOW = 1_760_000_000.0


class _FakeWebSocket:
    """In-memory stub implementing the ``_LoopbackWebSocket`` interface used by ``ActiveCdpClient``."""

    def __init__(
        self,
        responses: list[str | BaseException] | None = None,
        *,
        close_error: BaseException | None = None,
    ) -> None:
        self._responses: list[str | BaseException] = list(responses or [])
        self._close_error = close_error
        self.sent: list[dict[str, Any]] = []
        self.recv_calls: int = 0
        self.close_calls: int = 0
        self.closed: bool = False

    def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))

    def recv_text(self, *, timeout: float | None = None) -> str:
        self.recv_calls += 1
        if not self._responses:
            raise TimeoutError("fake websocket recv timeout")
        item = self._responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self) -> None:
        self.close_calls += 1
        self.closed = True
        if self._close_error is not None:
            raise self._close_error


def _make_client(fake_ws: _FakeWebSocket, *, timeout: float = 0.05) -> ActiveCdpClient:
    client = ActiveCdpClient.__new__(ActiveCdpClient)
    client._ws = fake_ws  # type: ignore[assignment]
    client._next_id = 1
    client._events = []
    client._default_timeout = timeout
    client._broken = False
    return client


class TestActiveCdpClientCircuitBreaker(unittest.TestCase):
    def test_timeout_marks_broken_closes_socket_and_subsequent_sends_fail_fast(self) -> None:
        ws = _FakeWebSocket([TimeoutError("timed out")])
        client = _make_client(ws, timeout=5.0)
        self.assertFalse(client.is_broken)

        with self.assertRaises(TimeoutError):
            client.send("Runtime.evaluate", {"expression": "1"})

        self.assertTrue(client.is_broken)
        self.assertEqual(ws.close_calls, 1)
        self.assertTrue(ws.closed)
        self.assertEqual(len(ws.sent), 1)
        self.assertEqual(ws.recv_calls, 1)

        t0 = time.monotonic()
        for _ in range(20):
            with self.assertRaisesRegex(BrowserDriverError, "closed after prior timeout"):
                client.send("DOM.getDocument", {"depth": 0})
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self.assertLess(elapsed_ms, 50.0, f"Expected <50ms for 20 fail-fast sends, got {elapsed_ms:.2f}ms")
        self.assertEqual(len(ws.sent), 1)
        self.assertEqual(ws.recv_calls, 1)
        self.assertEqual(ws.close_calls, 1)

        with self.assertRaisesRegex(BrowserDriverError, "closed after prior timeout"):
            client.navigate_blank()
        self.assertEqual(len(ws.sent), 1)

    def test_socket_timeout_and_close_error_still_mark_broken_and_raise_timeout(self) -> None:
        ws = _FakeWebSocket([socket.timeout("recv timed out")], close_error=OSError("bad fd"))
        client = _make_client(ws, timeout=5.0)

        with self.assertRaises(TimeoutError):
            client.send("Page.getFrameTree")

        self.assertTrue(client.is_broken)
        self.assertEqual(ws.close_calls, 1)
        with self.assertRaisesRegex(BrowserDriverError, "closed after prior timeout"):
            client.send("Page.getFrameTree")

    def test_send_deadline_expired_marks_broken_and_closes_socket(self) -> None:
        ws = _FakeWebSocket()
        client = _make_client(ws, timeout=0.0)

        with self.assertRaises(TimeoutError):
            client.send("DOM.getDocument", {"depth": 0}, timeout=0.0)

        self.assertTrue(client.is_broken)
        self.assertEqual(ws.close_calls, 1)
        self.assertEqual(ws.recv_calls, 0)
        with self.assertRaisesRegex(BrowserDriverError, "closed after prior timeout"):
            client.send("DOM.getDocument", {"depth": 0})

    def test_navigate_blank_deadline_expired_and_recv_timeout(self) -> None:
        ws_rem = _FakeWebSocket()
        c_rem = _make_client(ws_rem, timeout=0.0)
        with self.assertRaises(TimeoutError):
            c_rem.navigate_blank(timeout=0.0)
        self.assertTrue(c_rem.is_broken)
        self.assertEqual(ws_rem.close_calls, 1)
        self.assertEqual(ws_rem.recv_calls, 0)
        with self.assertRaisesRegex(BrowserDriverError, "closed after prior timeout"):
            c_rem.navigate_blank()

        ws_recv = _FakeWebSocket([TimeoutError("blank nav timeout")])
        c_recv = _make_client(ws_recv, timeout=5.0)
        with self.assertRaises(TimeoutError):
            c_recv.navigate_blank()
        self.assertTrue(c_recv.is_broken)
        self.assertEqual(ws_recv.close_calls, 1)
        self.assertEqual(ws_recv.recv_calls, 1)
        with self.assertRaisesRegex(BrowserDriverError, "closed after prior timeout"):
            c_recv.send("Page.getFrameTree")

    def test_pump_events_returns_buffered_without_touching_broken_socket(self) -> None:
        ws = _FakeWebSocket([
            json.dumps({"method": "Page.frameNavigated", "params": {"frame": {}}}),
            TimeoutError("command timed out"),
        ])
        client = _make_client(ws, timeout=5.0)

        with self.assertRaises(TimeoutError):
            client.send("Page.getFrameTree")

        self.assertTrue(client.is_broken)
        recv_before = ws.recv_calls
        events = client.pump_events(duration=0.2)
        self.assertEqual(events, [{"method": "Page.frameNavigated", "params": {"frame": {}}}])
        self.assertEqual(ws.recv_calls, recv_before)
        # Second pump returns empty without touching socket.
        self.assertEqual(client.pump_events(duration=0.2), [])
        self.assertEqual(ws.recv_calls, recv_before)

    def test_pump_events_idle_timeout_does_not_mark_broken(self) -> None:
        ws = _FakeWebSocket([TimeoutError("idle")])
        client = _make_client(ws, timeout=5.0)
        with patch("surebet.execution.adapters.driver.time.monotonic", side_effect=[10.0, 10.01, 10.2]):
            events = client.pump_events(duration=0.1)
        self.assertEqual(events, [])
        self.assertFalse(client.is_broken)
        self.assertEqual(ws.close_calls, 0)


class _RecordingExecClient:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.called = threading.Event()

    def warm_sync(
        self,
        desired_warm: bool,
        *,
        reason: str = "",
        blocking: bool = False,
        logged_in_bookmakers: list[str] | None = None,
    ) -> dict[str, Any]:
        self.calls.append({
            "desired_warm": desired_warm,
            "reason": reason,
            "blocking": blocking,
            "logged_in_bookmakers": logged_in_bookmakers,
        })
        self.called.set()
        return {"ok": True}


class _LegacyExecClient:
    """Test double whose ``warm_sync`` predates the ``logged_in_bookmakers`` kwarg."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.called = threading.Event()

    def warm_sync(
        self,
        desired_warm: bool,
        *,
        reason: str = "",
        blocking: bool = False,
    ) -> dict[str, Any]:
        self.calls.append({
            "desired_warm": desired_warm,
            "reason": reason,
            "blocking": blocking,
        })
        self.called.set()
        return {"ok": True, "legacy": True}


class TestWarmSyncLoggedInBookmakers(unittest.TestCase):
    def _make_engine(self, exec_client: Any) -> tuple[PilotStore, PilotEngine]:
        td = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="r31_warmsync_")))
        env = {"PHASE_B_LIVE_EXECUTION": "0"}
        store = PilotStore(td / "pilot.db", env=env, clock=lambda: NOW)
        self.addCleanup(store.close)
        journal = ExecutionJournal(td / "journal.db")
        self.addCleanup(journal.close)
        audit = PilotAuditStore(td / "audit")
        engine = PilotEngine(
            store,
            journal,
            audit,
            exec_client=exec_client,
            env=env,
            clock=lambda: NOW,
        )
        return store, engine

    def _seed_sessions(self, store: PilotStore, books: tuple[str, ...]) -> None:
        for bm in books:
            store.update_session_state(
                bm,
                {
                    "bookmaker": bm,
                    "status": "logged_in",
                    "logged_in": True,
                    "healthy": True,
                    "checked_at": NOW,
                },
                now_ts=NOW,
            )

    def test_helper_filters_and_preserves_canonical_order(self) -> None:
        self.assertEqual(_logged_in_warm_bookmakers({}), [])
        self.assertEqual(_logged_in_warm_bookmakers({"sessions": None}), [])
        status = {
            "sessions": {
                "MonacoBetSK": {"logged_in": True},
                "Synottip": {"logged_in": True},
                "Stake": {"logged_in": "true"},
                "Tipos": {"logged_in": 1},
                "FortunaSK": {"logged_in": False},
                "NikeSK": {"logged_in": True},
                "UnknownBK": {"logged_in": True},
            }
        }
        self.assertEqual(
            _logged_in_warm_bookmakers(status),
            [bk for bk in SESSION_BOOKMAKERS if bk in {"NikeSK", "Synottip", "MonacoBetSK"}],
        )

    def test_sync_warm_pool_and_update_config_forward_logged_in_bookmakers(self) -> None:
        client = _RecordingExecClient()
        store, engine = self._make_engine(client)
        self._seed_sessions(store, ("MonacoBetSK", "Synottip", "FortunaSK", "Tipos"))

        res = engine.sync_warm_pool(blocking=True, now_ts=NOW)
        self.assertEqual(res, {"ok": True})
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(
            client.calls[0],
            {
                "desired_warm": False,
                "reason": "mode_off",
                "blocking": True,
                "logged_in_bookmakers": ["FortunaSK", "Tipos", "Synottip", "MonacoBetSK"],
            },
        )

        client.called.clear()
        engine.update_config({"mode": "dry_run"}, now_ts=NOW)
        self.assertTrue(client.called.wait(timeout=2.0), "async warm_sync thread did not invoke exec_client")
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(
            client.calls[1],
            {
                "desired_warm": True,
                "reason": "mode_dry_run",
                "blocking": False,
                "logged_in_bookmakers": ["FortunaSK", "Tipos", "Synottip", "MonacoBetSK"],
            },
        )

    def test_empty_logged_in_list_still_forwarded(self) -> None:
        client = _RecordingExecClient()
        _store, engine = self._make_engine(client)

        engine.sync_warm_pool(blocking=False, now_ts=NOW)
        self.assertEqual(client.calls[0]["logged_in_bookmakers"], [])

        client.called.clear()
        engine.update_config({"mode": "dry_run"}, now_ts=NOW)
        self.assertTrue(client.called.wait(timeout=2.0))
        self.assertEqual(client.calls[1]["logged_in_bookmakers"], [])

    def test_legacy_exec_client_typeerror_fallback(self) -> None:
        legacy = _LegacyExecClient()
        store, engine = self._make_engine(legacy)
        self._seed_sessions(store, ("Synottip", "MonacoBetSK"))

        res = engine.sync_warm_pool(blocking=True, now_ts=NOW)
        self.assertEqual(res, {"ok": True, "legacy": True})
        self.assertEqual(
            legacy.calls[0],
            {"desired_warm": False, "reason": "mode_off", "blocking": True},
        )

        legacy.called.clear()
        engine.update_config({"mode": "dry_run"}, now_ts=NOW)
        self.assertTrue(legacy.called.wait(timeout=2.0))
        self.assertEqual(
            legacy.calls[1],
            {"desired_warm": True, "reason": "mode_dry_run", "blocking": False},
        )

    def test_trigger_warm_sync_async_none_omits_logged_in_bookmakers(self) -> None:
        client = _RecordingExecClient()
        _store, engine = self._make_engine(client)

        engine._trigger_warm_sync_async(False, "pilot_halted")
        self.assertTrue(client.called.wait(timeout=2.0))
        self.assertEqual(
            client.calls[0],
            {
                "desired_warm": False,
                "reason": "pilot_halted",
                "blocking": False,
                "logged_in_bookmakers": None,
            },
        )


if __name__ == "__main__":
    unittest.main()
