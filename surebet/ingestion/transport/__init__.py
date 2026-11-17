"""Protokolové stavebnice, ktoré nie sú viazané na jednu stávkovku.

  http.py       – ohľaduplný REST klient (limit, backoff, Retry-After, pauza pri 401/403/429, metriky)
  stomp.py      – kodek SockJS + STOMP 1.2 (čisté funkcie, bez I/O)
  socketio.py   – rozbor textových rámcov Engine.IO 4 / Socket.IO (čistá funkcia, bez I/O)
  jsonpatch.py  – RFC 6901/6902 (JSON Pointer a JSON Patch) nad obyčajnými dict/list

Sem patrí iba to, čo má aspoň dvoch možných odberateľov a nenesie význam jednej stávkovky. Stavové
automaty synchronizácie (napr. `fortuna.live.LiveSync`, `tipsport_feed.stream.VersionedStream`) ostávajú
pri stávkovke, kým ich pravidlá nepotvrdí druhý zdroj.
"""
