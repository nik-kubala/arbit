"""Fortuna SK (ifortuna.sk) – adaptér zbernej vrstvy. Popis: INTEGRATION.md, pokrytie: COVERAGE.md.

Tento súbor musí ostať ľahký: register ho importuje pri štarte scannera len kvôli `INFO`.
"""
from ...ingestion.adapter import BookmakerInfo

INFO = BookmakerInfo(
    key="fortuna", bookmaker="FortunaSK", family="Fortuna", site="https://www.ifortuna.sk",
    replaces=("provider:fortuna", "ext:fortuna", "pulsescore:fortuna-sk"),
)
