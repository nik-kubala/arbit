"""RAM-admission pre archive mutácie (profiles/compare/promote/rollback/
incorrect-match): writer v RAM-only stave (ram_pending>0) nesmie pustiť
žiadnu mutáciu — ani zmenu súboru profilov, ani _sync/run efekty, ani
override v registri, ani Review Queue zápis, ani invalidation v lane,
ani queue submissions. Kontrola: po drainení writera tie isté akcie
prejdú (control). Vrátane skutočnej HTTP cesty (server.py)."""
from __future__ import annotations

import copy
import http.client
import json
import os
import tempfile
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from .. import config, match_profiles
from ..match_store import MatchStore
from .arb import ArbSearch
from .arb_history import ArbHistory
from .devsource import A, B, DevSource
from .server import make_server
from .tests import _Clock, _hub
from .tests_archive_worker import FakeWriter
from .tests_arb_history import _rec
from .tests_compare import _diag_hub, _guard, _pair


class _ReviewQueue:
    def __init__(self):
        self.submitted = []

    def submit(self, **kw):
        self.submitted.append(kw)
        return {"proposal_id": f"rev{len(self.submitted)}"}


def _setup(clock, d, *, block=True):
    """Plný ArbSearch nad diag hubom + profiles file + história + RAM writer + queue."""
    hub, ep, dev, left, right = _diag_hub(clock)
    registry = str(Path(d) / "registry.sqlite3")
    MatchStore(registry).close()
    profiles_path = os.path.join(d, "profiles.json")
    store = match_profiles.ProfileStore(profiles_path, clock)
    store.ensure()
    hist = ArbHistory(os.path.join(d, "hist.sqlite3"), clock=clock)
    writer = FakeWriter(hist)
    if block:
        writer.ram_fail = True
        writer.ram.append(("run", {"id": "seed", "started": 90.0, "ended": None, "updated": 100.0}))
    queue = _ReviewQueue()
    arb = ArbSearch(hub, clock, profiles=store, history=hist, guard=_guard(clock),
                    review_queue=queue, registry_path=registry, archive_writer=writer)
    # POZOR: run_once() číta registry cez config.MATCH_STORE_FILE — testy bežia pod patchom v run().
    return arb, store, profiles_path, hist, writer, queue, registry


def _snap(arb, store, profiles_path, hist, writer, queue, registry):
    from ..match_store import evidence_snapshot
    return {
        "file": Path(profiles_path).read_bytes(),
        "mem_state": copy.deepcopy(store.state),
        "revision": store.state["revision"],
        "compare_run": copy.deepcopy(arb.compare.run),
        "lanes": sorted(arb.lanes),
        "hist_a": len(hist.page("A")), "hist_b": len(hist.page("B")),
        "runs": len(hist.runs()),
        "submissions": writer.submissions,
        "ram_pending": writer.ram_pending,
        "pending": writer.pending_count(),
        "queue": len(queue.submitted),
        "registry": evidence_snapshot(path=registry, now=arb._clock()).records,
    }


def _assert_same(before, after, label):
    for k, v in before.items():
        assert after[k] == v, f"{label}: {k} sa zmenilo {v!r} -> {after[k]!r}"


def _blocked(fn, label) -> None:
    from .archive_writer import ArchiveMutationBlocked
    try:
        fn()
    except ArchiveMutationBlocked as e:
        assert str(e), f"{label}: prázdna chyba"
        return
    raise AssertionError(f"{label}: RAM gate nesmie pustiť mutáciu")


def test_direct_mutations_blocked_before_effects() -> None:
    clock = _Clock()
    with tempfile.TemporaryDirectory() as d:
        arb, store, ppath, hist, writer, queue, registry = _setup(clock, d)
        before = _snap(arb, store, ppath, hist, writer, queue, registry)

        _blocked(lambda: arb.set_profile("B", "Prísny", {"min_confidence": 90}), "set_profile")
        _assert_same(before, _snap(arb, store, ppath, hist, writer, queue, registry), "set_profile")

        _blocked(lambda: arb.set_compare(enabled=True), "set_compare")
        _assert_same(before, _snap(arb, store, ppath, hist, writer, queue, registry), "set_compare")

        ok, check = arb.promote()
        assert ok is False, "promote pod RAM gate musí odmietnuť"
        assert any("RAM" in r or "archív" in r for r in check["reasons"]), check
        _assert_same(before, _snap(arb, store, ppath, hist, writer, queue, registry), "promote")

        _blocked(lambda: arb.rollback(), "rollback")
        _assert_same(before, _snap(arb, store, ppath, hist, writer, queue, registry), "rollback")

        # incorrect-match: aktívna príležitosť v lane A
        arb.run_once()
        key = next(iter(arb.lanes["A"].opps))
        mid = _snap(arb, store, ppath, hist, writer, queue, registry)
        assert mid["queue"] == 0 and mid["registry"] == before["registry"]
        _blocked(lambda: arb.report_incorrect_match(key, author="op", reason="test"), "incorrect")
        after = _snap(arb, store, ppath, hist, writer, queue, registry)
        _assert_same(mid, after, "incorrect")
        assert arb.lanes["A"].opps[key]["state"] == "active", "lane nesmie invalidovať"
        hist.close()


def test_controls_pass_after_ram_drains() -> None:
    clock = _Clock()
    with tempfile.TemporaryDirectory() as d:
        arb, store, ppath, hist, writer, queue, registry = _setup(clock, d)
        writer.ram_fail = False
        assert writer.flush() is True and writer.ram_pending == 0
        arb.set_profile("B", "Prísny", {"min_confidence": 90})
        assert store.state["shadow"]["params"]["min_confidence"] == 90
        arb.set_compare(enabled=True)
        assert store.state["compare"]["enabled"] is True
        arb.run_once()
        key = next(iter(arb.lanes["A"].opps))
        out = arb.report_incorrect_match(key, author="op", reason="test")
        assert out["ok"] and out["override_recorded"] and out["review_id"]
        assert len(queue.submitted) == 1
        assert arb.lanes["A"].opps[key]["state"] == "invalid"
        hist.close()


def test_http_mutations_blocked_until_drain() -> None:
    clock = _Clock()
    with tempfile.TemporaryDirectory() as d:
        arb, store, ppath, hist, writer, queue, registry = _setup(clock, d)
        arb.run_once()   # aktívna príležitosť pre incorrect-match cestu
        key = next(iter(arb.lanes["A"].opps))
        srv = make_server(arb.hub, arb, port=0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]

        def call(method, path, body=None):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            c.request(method, path, body=json.dumps(body) if body is not None else None,
                      headers={"Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port}"})
            r = c.getresponse()
            raw = r.read()
            c.close()
            return r.status, json.loads(raw)

        try:
            before = _snap(arb, store, ppath, hist, writer, queue, registry)
            for label, path, body in [
                ("profile", "/api/arb/profile", {"lane": "B", "params": {"min_confidence": 90}}),
                ("compare", "/api/arb/compare", {"enabled": True}),
                ("promote", "/api/arb/promote", {}),
                ("rollback", "/api/arb/rollback", {}),
                ("incorrect", "/api/arb/incorrect-match", {"key": key, "reason": "x"}),
            ]:
                code, res = call("POST", path, body)
                assert code == 409, (label, code, res)
                assert res.get("error") or res.get("check"), (label, res)
                assert res.get("ok") is not True, (label, res)
                _assert_same(before, _snap(arb, store, ppath, hist, writer, queue, registry), f"http-{label}")
            assert arb.lanes["A"].opps[key]["state"] == "active"

            # control: po drainení rovnaké cesty prejdú
            writer.ram_fail = False
            assert writer.flush() is True
            code, res = call("POST", "/api/arb/profile", {"lane": "B", "params": {"min_confidence": 90}})
            assert code == 200 and res["ok"], (code, res)
            code, res = call("POST", "/api/arb/compare", {"enabled": True})
            assert code == 200 and res["ok"], (code, res)
            code, res = call("POST", "/api/arb/profile", {"lane": "A", "params": {"min_confidence": 0}})
            assert code == 200 and res["ok"], (code, res)   # vytvorí history záznam pre rollback
            code, res = call("POST", "/api/arb/rollback", {})
            assert code == 200 and res["ok"], (code, res)
            code, res = call("POST", "/api/arb/incorrect-match", {"key": key, "reason": "x"})
            assert code == 200 and res["ok"], (code, res)
        finally:
            srv.shutdown()
            srv.server_close()
            hist.close()



def run() -> None:
    # Každý test si registráciu vytvára v TemporaryDirectory; config patch musí trvať
    # počas celého testu, preto ho držíme tu okolo všetkých troch (registry sa líšia podľa tmp).
    import tempfile as _tf
    _outer = _tf.TemporaryDirectory()
    _reg = str(Path(_outer.name) / "registry.sqlite3")
    MatchStore(_reg).close()
    with patch.object(config, "MATCH_STORE_FILE", _reg):
        test_direct_mutations_blocked_before_effects()
        test_controls_pass_after_ram_drains()
        test_http_mutations_blocked_until_drain()
    _outer.cleanup()


if __name__ == "__main__":
    run()
    print("archive mutations RAM admission tests OK")
