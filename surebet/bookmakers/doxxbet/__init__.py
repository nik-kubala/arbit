"""DOXXbet (https://www.doxxbet.sk/) – adaptér zbernej vrstvy. Popis: INTEGRATION.md, pokrytie: COVERAGE.md.

Tento modul musí ostať ľahký (žiadne sieťové ani ťažké importy): registry ho načíta pri štarte scannera.
"""
from ...ingestion.registry import BookmakerInfo

INFO = BookmakerInfo(key="doxxbet", bookmaker="DOXXbet", family="Doxxbet", site="https://www.doxxbet.sk/",
                     prematch=True, live=False, replaces=("ext:doxxbet", "pulsescore:doxxbet-sk"))
