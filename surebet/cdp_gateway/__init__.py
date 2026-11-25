"""Brána CDP zberačov (tools/bet365-cdp/main.mjs) do kontraktu surebet-odds/1.

Automat v prehliadači posiela odpovede stávkoviek rovnakým protokolom ako na starý panel
(`POST /api/ingest`, `GET /api/ingest-wanted`, …). Brána ich podľa hostiteľa odovzdá balíku
`surebet/bookmakers/<site>/cdp_source.py`, dávky drží v jednom `OddsStore` a vystaví ich cez
`/odds/v1` – scanner (`wire.RemoteAdapter`) aj Inspector (`--export`) ich čítajú ako každý iný zdroj.
Stavy stránok (vypnutá, odmietnutý prístup, limit, prihlásenie, výzva) sú trvalé v `sites.json`.
"""
