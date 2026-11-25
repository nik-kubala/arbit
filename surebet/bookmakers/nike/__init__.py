"""NikeSK (https://www.nike.sk/) – adaptér zbernej vrstvy. Popis: INTEGRATION.md, pokrytie: COVERAGE.md.

Tento modul musí ostať ľahký (žiadne sieťové ani ťažké importy): registry ho načíta pri štarte scannera.
"""
from ...ingestion.adapter import BookmakerInfo

INFO = BookmakerInfo(key="nike", bookmaker="NikeSK", family="Nike", site="https://www.nike.sk/",
                     prematch=True, live=False, replaces=("ext:nike", "pulsescore:nike-sk"))
