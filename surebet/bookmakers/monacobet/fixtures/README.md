# Verejné snímky MonacoBet, 13. 12. 2026 (CET)

Iba JSON dáta z `https://ibet-monaco.dualsoft.bet/restapi/offer/sk/`, bez hlavičiek, relácie či účtu.
Odstránené zložené zobrazovacie kľúče `sportToken`, `leagueToken`, `leagueGroupToken`; pôvodné ID ostali.

- `sports.json`: `categories/s?annex=4`, koreň s počtami podľa športov; nejde o menovateľ pre výrezy nižšie.
- `labels.json`: iba použité záznamy `ttg_lang` (`betPickMap` cez `tt_sport`, potom `betMap` cez `betCode`).
- `overview.json`: tri celé riadky `esMatches` z `time/mob?annex=4&date=13.12.2026` (11:28:23), športy S, TT, OR. Nie je to celý katalóg.
- `indoor.json`: štyri ďalšie celé riadky tej istej odpovede `time/mob` (H, B, HB, V); príslušné heslá sú v `labels.json`.
- `detail.json`: `match/513778331?annex=4`, 11:29:55.984, Hoffenheim – Bayern München.
- `update.json`: rovnaké ID z `matches/by-ids?annex=4&matchIdsToken=…` o 11:31:49.626. Rovnaké identity výberov, 31 cien zmenených. V testoch sa čas príjmu dodáva oddelene od `tmstmp` dát.

Overenie: `python .opencode/skills/bookmaker-integration/scripts/capture_summary.py --strict surebet/bookmakers/monacobet/fixtures/*.json`.
