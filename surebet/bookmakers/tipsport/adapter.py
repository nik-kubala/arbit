"""Čítanie exportov Tipsportu cez `/odds/v1`.

Pre PREMATCH z CDP brány používa Runner explicitný `INGEST_REMOTE` a spoločný čítač.
Bez presmerovania `build()` zachováva adresu, diagnostiku a pripravenosť prijímača rozšírenia.
"""
from __future__ import annotations

from ... import config
from ...ingestion.wire import BaseChromeAdapter
from . import INFO

REMOTE_ADAPTER = BaseChromeAdapter


class TipsportAdapter(BaseChromeAdapter):
    """Dávky Tipsportu z lokálneho receivera zberu; nič nečíta priamo z tipsport.sk."""

    @classmethod
    def from_config(cls, info) -> TipsportAdapter:
        """Bez explicitného exportu je zdrojom Tipsportu prijímač rozšírenia."""
        url = config.INGEST_REMOTE.get(info.key) or config.TIPSPORT_SK_LIVE_URL
        return cls(info, url, config.INGEST_REMOTE_TOKEN)

    def status(self) -> dict:
        return {**super().status(), "collector": self.url}

    def ready(self, live: bool) -> bool:
        """Prvý úspešný prenos dávok (snímka) z receivera – `--once` nemá čakať na nič iné."""
        return self._error is None and bool(self._cursor)


def build() -> TipsportAdapter:
    """Adaptér z `surebet/config.py`. Bez siete – prvý prenos sa deje až v `collect()`."""
    return TipsportAdapter(INFO, config.TIPSPORT_SK_LIVE_URL, config.INGEST_REMOTE_TOKEN)
