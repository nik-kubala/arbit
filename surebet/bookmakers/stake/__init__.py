"""Stake (https://stake.com/) – adaptér zbernej vrstvy. Popis: INTEGRATION.md, pokrytie: COVERAGE.md.

Tento modul musí ostať ľahký (žiadne sieťové ani ťažké importy): registry ho načíta pri štarte scannera.
Ponuku číta zberač `tools/bet365-cdp/stake.mjs` (GraphQL vo fille neprihlásenej karty), prevod na
`surebet-odds/1` robí `cdp_source.py` na strane CDP brány.
"""
from ...ingestion.registry import BookmakerInfo, SessionInfo

# Stake je vlastná identita stávkovky; `replaces`: legacy ext zdroj tej istej identity (surebet/main.py
# `extension_books`, surebet/providers/extension.py BOOKS["stake"] = "Stake").
INFO = BookmakerInfo(
    key="stake", bookmaker="Stake", family="Stake", site="https://stake.com/",
    prematch=True, live=False, replaces=("ext:stake",),
    session=SessionInfo(
        top_origin_hosts=("stake.com",),
        order=6, ledger_v1_order=5, warm_order=6, chrome_aliases=("stakecom",),
        broker_url="https://stake.com/sports",
    ),
)
