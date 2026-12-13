"""HTTP klient pre verejné offer API Fortuny: adresa a hlavičky nad zdieľaným `PoliteHTTP`.

Limit, backoff, Retry-After, pauza pri 401/403/429 a metriky sú v `surebet/ingestion/transport/http.py`.
"""
from __future__ import annotations

from urllib3.response import HTTPResponse

from ..ingestion.transport.http import PoliteHTTP

BASE = "https://api.ifortuna.sk/offer"
HEADERS = {"Accept": "application/json", "Accept-Language": "sk-SK"}


class FortunaHTTP(PoliteHTTP):
    def __init__(self, base: str = BASE, min_interval: float = 0.5, lane: str = "prematch", **kw):
        # Offer JSON API Fortuny legitímne nepresmerováva; 3xx značí bránu prístupu / údržbu -> fail closed.
        kw.setdefault("redirects", False)
        headers = HEADERS
        if lane == "prematch":
            encoding = "br, gzip" if "br" in HTTPResponse.CONTENT_DECODERS else "gzip"
            headers = {**HEADERS, "Accept-Encoding": encoding}
        super().__init__(base, headers, "fortuna", min_interval, lane, **kw)

    def _ok(self, r, endpoint, started, kind, demand, timing):
        result = super()._ok(r, endpoint, started, kind, demand, timing)
        # Neopakuj požiadavku. Po nečitateľnej br odpovedi zmeň až ďalší riadny GET.
        if self.lane == "prematch" and result.error in ("connection", "invalid_json"):
            encoding = (r.headers or {}).get("Content-Encoding", "")
            if any(part.strip().lower() == "br" for part in encoding.split(",")):
                with self._lock:
                    headers = self.session.headers.copy()
                    headers["Accept-Encoding"] = "gzip"
                    self.session.headers = headers
        return result
