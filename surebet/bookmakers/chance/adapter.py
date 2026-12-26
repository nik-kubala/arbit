"""Scanner Chance číta dávky kontraktu z CDP brány (prematch automat, 127.0.0.1:8780).

Zber beží v nástroji `tools/bet365-cdp/main.mjs` (site `chance`, kolektor `chance.mjs` – karta
https://www.chance.sk/kurzy, fetch v kontexte stránky); prevod na `surebet-odds/1` robí
`surebet.bookmakers.chance.cdp_source` na strane brány. Tu je len tenký klient `/odds/v1` –
žiadne prehliadanie ani natívne požiadavky do chance.sk (natívna cesta je nedostupná: anonymný
curl dostáva 403 na oboch kanáloch platformy, detail chance.sk je intermitentne za Cloudflare
challenge – INTEGRATION.md „Prečo táto stratégia“).

Aktivácia site `chance` v bráne je v tomto PR zapojená (odvodené `KNOWN_SITES`, registrácia len
s povolenou centrálou, legacy AUX s guardmi izolácie – INTEGRATION.md „Konfigurácia, spustenie, testy“).
Zber je default OFF: kanonický `source_budgets.json` nesie pre chance veto `active_restriction`
"denied_403", ktoré enabled=true neprebije; odstránenie veta je revidovaná zmena registra mimo tohto PR.
"""
from __future__ import annotations

from ... import config
from ...ingestion.wire import RemoteAdapter
from . import INFO


def build() -> RemoteAdapter:
    """Adaptér z `surebet.config`. Bez siete – pripája sa až pri `collect()`."""
    return RemoteAdapter(INFO, config.INGEST_REMOTE.get(INFO.key) or config.CDP_GATEWAY_URL,
                         config.INGEST_REMOTE_TOKEN)
