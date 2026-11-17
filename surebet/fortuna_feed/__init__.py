"""Natívny browser zber Fortuny pre spoločný localhost validačný dashboard.

Rozšírenie objavuje ponuku vlastnými kartami; zberová karta odoberá LIVE WS a sťahuje verejné REST detaily.
Receiver opätovne používa existujúce parse/model/LiveSync; nejde o druhý scraper.
Webové rozhranie aj párovanie poskytuje ``python -m surebet.fortuna_validation`` na 8768.
Samostatný receiver/HTML server na 8769 sa nepoužíva. Export scanneru je predvolene vypnutý.
HTTP 429 spomalí a pozastaví zber; 403, výzva, odmietnutý WS mimo 429 a STOMP ERROR beh ukončia.
"""
