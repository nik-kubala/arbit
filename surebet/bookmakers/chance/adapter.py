"""Scanner Chance číta dávky kontraktu z CDP brány (prematch automat, 127.0.0.1:8780).

Zber beží v nástroji `tools/bet365-cdp/main.mjs` (site `chance`, kolektor `chance.mjs` – karta
https://www.chance.sk/kurzy, fetch v kontexte stránky); prevod na `surebet-odds/1` robí
`surebet.bookmakers.chance.cdp_source` na strane brány. Tu je len tenký klient `/odds/v1` –
žiadne prehliadanie ani natívne požiadavky do chance.sk (natívna cesta je nedostupná: anonymný
curl dostáva 403 na oboch kanáloch platformy, detail chance.sk je intermitentne za Cloudflare
challenge – INTEGRATION.md „Prečo táto stratégia“).

Aktivácia site `chance` v bráne (KNOWN_SITES + centrálny bookmakers.json) je koordinovaná zmena
so správcom gateway – pozor na legacy AUX kanál `chance.sk -> ("chance", "tipsport")`
(INTEGRATION.md „Známe obmedzenia“).
"""
from __future__ import annotations

from ... import config
from ...ingestion.wire import RemoteAdapter
from . import INFO


def build() -> RemoteAdapter:
    """Adaptér z `surebet.config`. Bez siete – pripája sa až pri `collect()`."""
    return RemoteAdapter(INFO, config.INGEST_REMOTE.get(INFO.key) or config.CDP_GATEWAY_URL,
                         config.INGEST_REMOTE_TOKEN)
