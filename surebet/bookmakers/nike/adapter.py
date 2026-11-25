"""Vzdialený prematch zber Niké: dávky číta scanner z CDP brány (`INGEST_REMOTE`).

Zber beží v inom procese (`tools/bet365-cdp/main.mjs` cez `surebet.cdp_gateway`); kontrakt
prichádza cez lokálny export `/odds/v1`. Skoršia natívna vetva `feat/nike-ingestion` ostáva
referenciou mapovania, ale tento adaptér je čistý RemoteAdapter (PREMATCH only, live=False).
"""
from __future__ import annotations

from ... import config
from ...ingestion.wire import RemoteAdapter
from . import INFO


def build() -> RemoteAdapter:
    url = config.INGEST_REMOTE.get(INFO.key) or config.CDP_GATEWAY_URL
    return RemoteAdapter(INFO, url, config.INGEST_REMOTE_TOKEN)
