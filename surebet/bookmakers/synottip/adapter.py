"""Scanner SynotTipu číta dávky kontraktu z CDP brány (prematch automat, 127.0.0.1:8780).

Zber beží v nástroji `tools/bet365-cdp/main.mjs` (sites: synottip, samostatný TiposCollector
zo SITES.synottip); prevod na `surebet-odds/1` robí `surebet.bookmakers.synottip.cdp_source`
na strane brány. Tu je len tenký klient /odds/v1 – žiadne prehliadanie ani natívne požiadavky
do SynotTip (natívna cesta skončila denied, pozri INTEGRATION.md).
"""
from __future__ import annotations

from ...ingestion.wire import BaseChromeAdapter
from . import INFO

REMOTE_ADAPTER = BaseChromeAdapter


def build() -> BaseChromeAdapter:
    """Adaptér z `surebet.config`. Bez siete – pripája sa až pri `collect()`."""
    return BaseChromeAdapter.from_config(INFO)
