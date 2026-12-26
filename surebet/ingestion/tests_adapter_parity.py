"""Replay the complete reference corpus and public batches against the pre-migration output."""
from __future__ import annotations

import hashlib
import json
import unittest
from dataclasses import replace

from . import contract, wire
from .store import OddsStore


def _batches(adapter):
    """Include heartbeat and forced snapshot. Every new producer generates a random epoch."""
    for action in ("initial", "unchanged", "resync"):
        if action == "resync":
            adapter.resync("prematch")
        (batch,) = adapter.collect()
        yield contract.to_json(replace(batch, epoch="fixed"))


def _fortuna():
    from ..bookmakers.fortuna import tests as f

    for _, rows in f.recorded_captures():
        views = []
        for fid, markets, at, live, channel, fixture in rows:
            if not live:
                views.append(f.View(fixture or f.fixture_for(fid, markets, at), None, tuple(markets), at, channel,
                                    at if channel == "detail" else None, at if channel == "overview" else None))
        if views:
            adapter = f.FortunaAdapter(f.FakeEngine(views), clock=lambda: f.CAPTURE_AT, threads=False)
            yield from _batches(adapter)


def _nike():
    from ..bookmakers.nike import INFO, tests as n
    from ..bookmakers.nike.adapter import NikeAdapter

    store = OddsStore(clock=lambda: n.AT)
    source = n.CaptureSource(clock=lambda: n.AT)
    for item in n.upload_items():
        assert source.accept(item) is None
    for batch in source.collect():
        store.apply(batch)

    class LocalExport:
        def get(self, url, params, **kwargs):
            code, payload = wire.respond(store, url.removeprefix("https://export.invalid"), params or {})
            assert code == 200
            return type("Response", (), {"raise_for_status": lambda self: None, "json": lambda self: payload})()

    yield from _batches(NikeAdapter(INFO, "https://export.invalid", clock=lambda: n.AT, http=LocalExport()))


def signature(key):
    from ..bookmakers.fortuna import tests as f
    from ..bookmakers.nike import tests as n

    mod, replay = (f, _fortuna) if key == "fortuna" else (n, _nike)
    rows = [(label, list(fixtures)) for label, fixtures in mod.recorded()]
    fixtures = [fx for _, group in rows for fx in group]
    markets = [m for fx in fixtures for m in fx.markets]
    counts = len(rows), len(fixtures), len(markets), sum(len(m.selections) for m in markets)

    def ordered(group):
        # Source dictionaries may originate in sets. Diff by identity, not hash iteration order.
        for fx in group:
            fx["markets"].sort(key=lambda m: m["id"])
        return sorted(group, key=lambda fx: fx["id"])

    corpus = [(label, ordered([contract._fixture_out(fx) for fx in group])) for label, group in rows]
    batches = list(replay())
    for batch in batches:
        batch["fixtures"] = ordered(batch["fixtures"])
    encoded = json.dumps([corpus, batches], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return counts, len(batches), hashlib.sha256(encoded.encode()).hexdigest()


class ReferenceParity(unittest.TestCase):
    def test_reference_outputs(self):
        # Captured on 906539cd using identical clocks, recordings and export.
        baseline = {
            "fortuna": ((15, 80, 2486, 4980), 30, "9addcb47a8bf0367802656ea1ad192454010c43c52da4038b6ecb43a8ea3f158"),
            "nike": ((1, 4, 178, 575), 3, "8a2f3f70a4c7278834e79f23daa399aefb6dbbaf2a321213a20c3ad5b47502cc"),
        }
        for key, expected in baseline.items():
            with self.subTest(key=key):
                self.assertEqual(signature(key), expected)

    def test_http_resync_is_per_source(self):
        from . import adapter, registry
        from ..bookmakers.fortuna.adapter import FortunaAdapter
        self.assertIn(getattr(adapter, "BaseHttpAdapter", None), FortunaAdapter.__mro__)
        source = adapter.BaseHttpAdapter(registry.infos()["fortuna"], clock=lambda: 1.0)
        health = contract.Health(True, "ok", ttl=5)
        source._prematch.build([], health)
        source._live_batches.build([], health)
        source.resync("prematch")
        self.assertEqual(source._prematch.build([], health).kind, contract.SNAPSHOT)
        self.assertEqual(source._live_batches.build([], health).kind, contract.DELTA)

    def test_chrome_respects_explicit_export(self):
        from unittest.mock import patch
        from .. import config
        from ..bookmakers.nike.adapter import NikeAdapter
        from . import registry
        self.assertIn(getattr(wire, "BaseChromeAdapter", None), NikeAdapter.__mro__)
        with patch.object(config, "INGEST_REMOTE", {"nike": "https://export.invalid"}):
            source = registry.build("nike")
            self.assertEqual(source.url, "https://export.invalid")
            self.assertEqual(source.deep_link_capabilities().bookmaker, "NikeSK")
