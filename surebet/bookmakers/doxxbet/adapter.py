"""Scanner DOXXbetu číta dávky kontraktu z CDP brány (prematch automat, 127.0.0.1:8780).

Zber beží v nástroji `tools/bet365-cdp/main.mjs` (sites: doxxbet, `DoxxCollector` z doxx.mjs);
prevod na `surebet-odds/1` robí `surebet.bookmakers.doxxbet.cdp_source` na strane brány.
Tu je len tenký klient /odds/v1 – žiadne prehliadanie ani natívne požiadavky do doxxbet.sk
(natívna cesta zostáva na nezlúčenej vetve feat/doxxbet-ingestion, pozri INTEGRATION.md).
"""
from __future__ import annotations

from ... import config
from ...ingestion.wire import RemoteAdapter
from . import INFO


def build() -> RemoteAdapter:
    """Adaptér z `surebet.config`. Bez siete – pripája sa až pri `collect()`."""
    return RemoteAdapter(INFO, config.INGEST_REMOTE.get(INFO.key) or config.CDP_GATEWAY_URL,
                         config.INGEST_REMOTE_TOKEN)
