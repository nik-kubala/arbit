"""Iba explicitne nastavený experimentálny browser collector; natívny zber nie je dostupný."""
from __future__ import annotations

from ... import config
from ...ingestion.wire import RemoteAdapter
from . import INFO


def build() -> RemoteAdapter:
    url = config.INGEST_REMOTE.get(INFO.key)
    if not url:
        raise SystemExit(
            "Bet365: natívny zber nie je dostupný. Existujúci experimentálny browser collector "
            "vyžaduje explicitné INGEST_REMOTE=bet365=http://127.0.0.1:8771 a Chrome; "
            "nejde o natívny zber."
        )
    return RemoteAdapter(INFO, url, config.INGEST_REMOTE_TOKEN)
