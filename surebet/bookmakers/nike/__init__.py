"""NikeSK (https://www.nike.sk/) – adaptér zbernej vrstvy. Popis: INTEGRATION.md, pokrytie: COVERAGE.md.

Tento modul musí ostať ľahký (žiadne sieťové ani ťažké importy): registry ho načíta pri štarte scannera.
"""
from ...ingestion.registry import BookmakerInfo, SessionInfo

INFO = BookmakerInfo(
    key="nike", bookmaker="NikeSK", family="Nike", site="https://www.nike.sk/",
    prematch=True, live=False, replaces=("ext:nike", "pulsescore:nike-sk"),
    session=SessionInfo(
        order=2, sk=True, adapter_approved=True, ledger_v1_order=2, warm_order=2,
        short_name="Niké", probe_url="https://www.nike.sk/tipovanie",
        warm_shell_url="https://www.nike.sk/o-nas",
    ),
)
