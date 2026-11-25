"""Synottip (https://sport.synottip.sk/) – adaptér zbernej vrstvy. Popis: INTEGRATION.md, pokrytie: COVERAGE.md.

Tento modul musí ostať ľahký (žiadne sieťové ani ťažké importy): registry ho načíta pri štarte scannera.
"""
from ...ingestion.adapter import BookmakerInfo

# Synottip je vlastná identita stávkovky, hoci ponuku číta rovnakým API ako Tipos
# (tools/bet365-cdp/tipos.mjs SITES.synottip). `replaces`: legacy ext zdroj tej istej identity.
INFO = BookmakerInfo(key="synottip", bookmaker="Synottip", family="Synottip", site="https://sport.synottip.sk/",
                     prematch=True, live=False, replaces=("ext:synottip",))
