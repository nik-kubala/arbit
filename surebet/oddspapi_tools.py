"""Jednorazové pomocné príkazy pre OddsPapi (šetria limit – spúšťaj len raz).

    ./venv/bin/python -m surebet.oddspapi_tools setup               # športy + trhy do cache (2 requesty)
    ./venv/bin/python -m surebet.oddspapi_tools tournaments 10      # turnaje pre sportId 10 (1 request)
"""
import logging
import sys

from . import config
from .providers.oddspapi import OddsPapi


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if not config.ODDSPAPI_KEY:
        raise SystemExit("Chýba ODDSPAPI_KEY v .env")
    api = OddsPapi(config.ODDSPAPI_KEY, [], config.ODDSPAPI_BOOKMAKERS)
    cmd, args = (sys.argv[1] if len(sys.argv) > 1 else ""), sys.argv[2:]
    if cmd == "setup":
        api.setup()
        for sid, name in sorted(api.cache["sports"].items(), key=lambda x: int(x[0])):
            print(sid, name)
    elif cmd == "tournaments" and args:
        rows = api.get("/tournaments", sportId=int(args[0])) or []
        rows.sort(key=lambda t: -(t.get("upcomingFixtures") or t.get("futureFixtures") or 0))
        for t in rows:
            n = t.get("upcomingFixtures", t.get("futureFixtures", "?"))
            print(t.get("tournamentId"), "|", t.get("categoryName"), "|", t.get("tournamentName"),
                  "| zápasov:", n)
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
