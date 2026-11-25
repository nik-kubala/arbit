"""Stake (https://stake.com/) – adaptér zbernej vrstvy. Popis: INTEGRATION.md, pokrytie: COVERAGE.md.

Tento modul musí ostať ľahký (žiadne sieťové ani ťažké importy): registry ho načíta pri štarte scannera.
Ponuku číta zberač `tools/bet365-cdp/stake.mjs` (GraphQL vo fille neprihlásenej karty), prevod na
`surebet-odds/1` robí `cdp_source.py` na strane CDP brány.
"""
from ...ingestion.adapter import BookmakerInfo

# Stake je vlastná identita stávkovky; `replaces`: legacy ext zdroj tej istej identity (surebet/main.py
# `extension_books`, surebet/providers/extension.py BOOKS["stake"] = "Stake").
INFO = BookmakerInfo(key="stake", bookmaker="Stake", family="Stake", site="https://stake.com/",
                     prematch=True, live=False, replaces=("ext:stake",))
