"""MonacoBetSK (https://kurzy.monacobet.sk/kurzy) – adaptér zbernej vrstvy. Popis: INTEGRATION.md, pokrytie: COVERAGE.md.

Tento modul musí ostať ľahký (žiadne sieťové ani ťažké importy): registry ho načíta pri štarte scannera.
"""
from ...ingestion.adapter import BookmakerInfo

INFO = BookmakerInfo(key="monacobet", bookmaker="MonacoBetSK", family="PERIX", site="https://kurzy.monacobet.sk/kurzy",
                     prematch=True, live=False, replaces=())
