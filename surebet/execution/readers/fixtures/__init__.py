"""Offline HTML/iframe fixtures and local multi-port HTTP server for Phase B readers."""
from __future__ import annotations

from . import bookmaker_pages, common, gate_pages
from .server import (
    DEFAULT_CHROMIUM_ARGS,
    LocalFixtureServer,
    launch_headless_chromium,
    resolve_chromium_binary,
)

__all__ = [
    "DEFAULT_CHROMIUM_ARGS",
    "LocalFixtureServer",
    "bookmaker_pages",
    "common",
    "gate_pages",
    "launch_headless_chromium",
    "resolve_chromium_binary",
]
