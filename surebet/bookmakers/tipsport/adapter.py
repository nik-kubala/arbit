"""Čítanie exportov Tipsportu cez `/odds/v1`.

Pre PREMATCH z CDP brány používa Runner explicitný `INGEST_REMOTE` a spoločný čítač.
Bez presmerovania `build()` zachováva adresu, diagnostiku a pripravenosť prijímača rozšírenia.
"""
from __future__ import annotations

from ... import config
from ...ingestion.registry import AdapterUnavailable
from ...ingestion.wire import BaseChromeAdapter
from . import INFO

REMOTE_ADAPTER = BaseChromeAdapter


class TipsportAdapter(BaseChromeAdapter):
    """Dávky Tipsportu z lokálneho receivera zberu; nič nečíta priamo z tipsport.sk."""

    @classmethod
    def from_config(cls, info) -> TipsportAdapter:
        """Prijímač rozšírenia je predvolený iba pri chýbajúcom kľúči exportu."""
        if info.key in config.INGEST_REMOTE:
            url = config.INGEST_REMOTE[info.key]
            if not isinstance(url, str) or not any(part.strip().rstrip("/") for part in url.split("|")):
                raise AdapterUnavailable(f"{info.key}: empty INGEST_REMOTE")
        else:
            url = config.TIPSPORT_SK_LIVE_URL
        return cls(info, url, config.INGEST_REMOTE_TOKEN)

    def status(self) -> dict:
        return {**super().status(), "collector": self.url}

    def ready(self, live: bool) -> bool:
        """Prvý úspešný prenos dávok (snímka) z receivera – `--once` nemá čakať na nič iné."""
        return self._error is None and bool(self._cursor)


def build() -> TipsportAdapter:
    """Adaptér z `surebet/config.py`. Bez siete – prvý prenos sa deje až v `collect()`."""
    return TipsportAdapter(INFO, config.TIPSPORT_SK_LIVE_URL, config.INGEST_REMOTE_TOKEN)
