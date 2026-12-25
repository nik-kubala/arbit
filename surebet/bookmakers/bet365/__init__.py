"""Bet365 (https://www.bet365.com) – adaptér zbernej vrstvy. Popis: INTEGRATION.md, pokrytie: COVERAGE.md.

Tento modul musí ostať ľahký (žiadne sieťové ani ťažké importy): registry ho načíta pri štarte scannera.
"""
from ...ingestion.registry import BookmakerInfo

INFO = BookmakerInfo(key="bet365", bookmaker="Bet365", family="Bet365", site="https://www.bet365.com",
                     prematch=True, live=True, replaces=("pulsescore:bet365", "ext:bet365"))
