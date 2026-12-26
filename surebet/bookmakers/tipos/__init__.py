"""Tipos (https://tipkurz.etipos.sk) – adaptér zbernej vrstvy. Popis: INTEGRATION.md, pokrytie: COVERAGE.md.

Tento modul musí ostať ľahký (žiadne sieťové ani ťažké importy): registry ho načíta pri štarte scannera.
"""
from ...ingestion.registry import BookmakerInfo, SessionInfo

# `replaces`: zberač tools/bet365-cdp/tipos.mjs (TIPOS_FEED, providers/tipos.py) – pri BOOKMAKERS=tipos sa vynechá
INFO = BookmakerInfo(
    collector_mode="native",
    key="tipos", bookmaker="Tipos", family="Tipos", site="https://tipkurz.etipos.sk",
    prematch=True, live=True, replaces=("ext:tipos",),
    session=SessionInfo(
        top_origin_hosts=("tipkurz.etipos.sk", "www.etipos.sk"),
        order=3, sk=True, adapter_approved=True, ledger_v1_order=3, warm_order=3,
        aliases=("etipos",), chrome_aliases=("tipossk",),
        login_url="https://tipkurz.etipos.sk/",
        broker_url="https://tipkurz.etipos.sk/sk/top-zapasy",
        warm_shell_url="https://tipkurz.etipos.sk/sk/top-zapasy",
    ),
)
