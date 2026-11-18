"""Scanner číta iba štandardný kontrakt lokálneho browser zberača."""
from __future__ import annotations

from ... import config
from ...ingestion.wire import RemoteAdapter
from . import INFO


def build() -> RemoteAdapter:
    return RemoteAdapter(INFO, config.INGEST_REMOTE.get(INFO.key, "http://127.0.0.1:8771"),
                         config.INGEST_REMOTE_TOKEN)
