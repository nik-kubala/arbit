"""Offline parser Tipsport LIVE ponuky: REST snapshot + Socket.IO LE/LMEG (verzionovaný JSON Patch).

Použitie: feed = TipsportFeed(); feed.load(source.snapshots()); feed.handle(message); feed.snapshot().
Protokol, neisté časti a rozhranie live zdroja: README.md v tomto adresári.
"""
from .feed import MarketCatalog, TipsportFeed
from ..ingestion.transport.jsonpatch import PatchError, apply_patch
from .models import (FeedMessage, FeedSnapshot, OddsChange, SnapshotBundle, StreamStatus, TipsportMarket,
                     TipsportMatch, TipsportSelection, UpdateResult)
from .source import (RECORDED_DIR, RecordedTipsportSource, ReplayReport, TipsportFeedSource, parse_socketio_frame,
                     replay)

__all__ = [
    "RECORDED_DIR", "FeedMessage", "FeedSnapshot", "MarketCatalog", "OddsChange", "PatchError", "RecordedTipsportSource",
    "ReplayReport", "SnapshotBundle", "StreamStatus", "TipsportFeed", "TipsportFeedSource", "TipsportMarket",
    "TipsportMatch", "TipsportSelection", "UpdateResult", "apply_patch", "parse_socketio_frame", "replay",
]
