"""Tipos (https://tipkurz.etipos.sk) – adaptér zbernej vrstvy. Popis: INTEGRATION.md, pokrytie: COVERAGE.md.

Tento modul musí ostať ľahký (žiadne sieťové ani ťažké importy): registry ho načíta pri štarte scannera.
"""
from ...ingestion.adapter import BookmakerInfo

# `replaces`: zberač tools/bet365-cdp/tipos.mjs (TIPOS_FEED, providers/tipos.py) – pri BOOKMAKERS=tipos sa vynechá
INFO = BookmakerInfo(key="tipos", bookmaker="Tipos", family="Tipos", site="https://tipkurz.etipos.sk",
                     prematch=True, live=True, replaces=("ext:tipos",))
