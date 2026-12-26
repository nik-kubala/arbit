"""Fortuna SK (ifortuna.sk) – adaptér zbernej vrstvy. Popis: INTEGRATION.md, pokrytie: COVERAGE.md.

Tento súbor musí ostať ľahký: register ho importuje pri štarte scannera len kvôli `INFO`.
"""
from ...ingestion.registry import BookmakerInfo, SessionInfo

INFO = BookmakerInfo(
    collector_mode="native",
    key="fortuna", bookmaker="FortunaSK", family="Fortuna", site="https://www.ifortuna.sk",
    replaces=("provider:fortuna", "ext:fortuna", "pulsescore:fortuna-sk"),
    session=SessionInfo(
        headed_linux=True,
        order=1, sk=True, adapter_approved=True, ledger_v1_order=1, warm_order=1,
        login_url="https://www.ifortuna.sk/stavkovanie",
        warm_shell_url="https://www.ifortuna.sk/stavkovanie/vysledky",
    ),
)
