"""Scanner Stake číta dávky kontraktu z CDP brány (prematch automat, 127.0.0.1:8780).

Zber beží v nástroji `tools/bet365-cdp/stake.mjs` (samostatný StakeCollector, GraphQL
`POST /_api/v1/graphql` v kontexte otvorenej karty stake.com); prevod na `surebet-odds/1` robí
`surebet.bookmakers.stake.cdp_source` na strane brány. Tu je len tenký klient /odds/v1 – žiadne
prehliadanie ani požiadavky do Stake (natívna cesta neexistuje, pozri INTEGRATION.md).
"""
from __future__ import annotations

from ... import config
from ...ingestion.wire import RemoteAdapter
from . import INFO


def build() -> RemoteAdapter:
    """Adaptér z `surebet.config`. Bez siete – pripája sa až pri `collect()`."""
    return RemoteAdapter(INFO, config.INGEST_REMOTE.get(INFO.key) or config.CDP_GATEWAY_URL,
                         config.INGEST_REMOTE_TOKEN)
