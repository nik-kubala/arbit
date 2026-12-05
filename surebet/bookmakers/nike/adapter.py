"""Vzdialený prematch zber Niké: dávky číta scanner z CDP brány (`INGEST_REMOTE`).

Zber beží v inom procese (`tools/bet365-cdp/main.mjs` cez `surebet.cdp_gateway`); kontrakt
prichádza cez lokálny export `/odds/v1`. Skoršia natívna vetva `feat/nike-ingestion` ostáva
referenciou mapovania, ale tento adaptér je čistý RemoteAdapter (PREMATCH only, live=False).
"""
from __future__ import annotations

from ... import config
from ...ingestion.deeplink import DeepLinkCapabilities
from ...ingestion.wire import RemoteAdapter
from . import INFO

NIKE_DEEP_LINK_CAPABILITIES = DeepLinkCapabilities(
    bookmaker=INFO.bookmaker,
    allowed_domains=("www.nike.sk", "nike.sk"),
    event_link=True,
    market_link=False,
    prefill_betslip=False,
    required_params=("native_event_id", "sports_slug"),
    limitations=(
        "sport_section_url_only_exact_event_slug_unverified",
        "market_link_unverified",
        "prefill_betslip_unverified",
    ),
)


class NikeAdapter(RemoteAdapter):
    """Vzdialený Niké adaptér so zdieľanou deklaráciou schopností odkazov (C13)."""

    def deep_link_capabilities(self) -> DeepLinkCapabilities:
        return NIKE_DEEP_LINK_CAPABILITIES


def build() -> NikeAdapter:
    url = config.INGEST_REMOTE.get(INFO.key) or config.CDP_GATEWAY_URL
    return NikeAdapter(INFO, url, config.INGEST_REMOTE_TOKEN)
