"""Tipsport SK v procese scannera: číta kontrakt, ktorý vystaví receiver zberu (`/odds/v1`).

Prečo nie vlastný klient Tipsportu: stránka funguje len v bežnej Chrome karte (automatizovaný
prehliadač dostal HTTP 403, docs/tipsport-live-feed.md), preto dáta získava rozšírenie a vlastní ich
receiver na `TIPSPORT_SK_LIVE_URL`. Ten istý proces prekladá stav na kontrakt (`hub_source.HubExport`)
a vystaví ho na `/odds/v1`; scanner ho číta ako vzdialený zdroj – kontinuita, strata dávky a karanténa
sú tak riešené raz, na hranici (`ingestion/store.py`), nie dvakrát.

`INGEST_REMOTE=tipsport=<url>` je rovnocenná cesta (runtime.Runner postaví `wire.RemoteAdapter` sám);
`build()` ju sprístupní aj jedným kľúčom `BOOKMAKERS=tipsport`. Vzdialený režim nevie `refresh`/`boost`,
preto pre Tipsport platí limit `INGEST_MAX_SEND_AGE_SEC` pred odoslaním upozornenia
(docs/ingestion-architecture.md §8).
"""
from __future__ import annotations

from ... import config
from ...ingestion.wire import RemoteAdapter
from . import INFO


class TipsportAdapter(RemoteAdapter):
    """Dávky Tipsportu z lokálneho receivera zberu; nič nečíta priamo z tipsport.sk."""

    def status(self) -> dict:
        return {**super().status(), "collector": self.url}

    def ready(self, live: bool) -> bool:
        """Prvý úspešný prenos dávok (snímka) z receivera – `--once` nemá čakať na nič iné."""
        return self._error is None and bool(self._cursor)


def build() -> TipsportAdapter:
    """Adaptér z `surebet/config.py`. Bez siete – prvý prenos sa deje až v `collect()`."""
    return TipsportAdapter(INFO, config.TIPSPORT_SK_LIVE_URL, config.INGEST_REMOTE_TOKEN)
