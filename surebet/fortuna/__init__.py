"""iFortuna.sk – kompletná ponuka (PRE-MATCH aj LIVE) z verejného offer API webu.

Vrstvy:
  model.py     – surové, ale štruktúrované dáta: zápas, trh, výsledok (nič sa nezahadzuje)
  parse.py     – prevod JSON (REST aj WebSocket) na model, validácia kurzov a stavov
  normalize.py – bezpečný prevod overených trhov na kľúče scannera (h2h, dc, totals_…)
  api.py       – HTTP klient: zdieľaný limit, backoff, Retry-After, pauza pri 403/429
  prematch.py  – objavovanie športov → turnajov → zápasov a plánovač obnovy kurzov
  stomp.py     – SockJS + STOMP 1.2 kódovanie/dekódovanie
  live.py      – LIVE: REST snímka + WebSocket aktualizácie, synchronizácia, STALE

Provider pre scanner je adaptér zbernej vrstvy surebet/bookmakers/fortuna (kontrakt `surebet-odds/1`);
starý provider `surebet/providers/fortuna.py` v tomto repozitári sa už nepoužíva na nové zdroje.
"""
