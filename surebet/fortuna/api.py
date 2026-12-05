"""HTTP klient pre verejné offer API Fortuny: adresa a hlavičky nad zdieľaným `PoliteHTTP`.

Limit, backoff, Retry-After, pauza pri 401/403/429 a metriky sú v `surebet/ingestion/transport/http.py`.
"""
from __future__ import annotations

from ..ingestion.transport.http import PoliteHTTP

BASE = "https://api.ifortuna.sk/offer"
HEADERS = {"Accept": "application/json", "Accept-Language": "sk-SK"}


class FortunaHTTP(PoliteHTTP):
    def __init__(self, base: str = BASE, min_interval: float = 0.5, lane: str = "prematch", **kw):
        # Offer JSON API Fortuny legitímne nepresmerováva; 3xx značí bránu prístupu / údržbu -> fail closed.
        kw.setdefault("redirects", False)
        super().__init__(base, HEADERS, "fortuna", min_interval, lane, **kw)
