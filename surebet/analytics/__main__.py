"""Allow ``python3 -m surebet.analytics`` execution."""
from __future__ import annotations

from surebet.analytics.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
