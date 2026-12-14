"""Jednorazová snímka vstupu PREMATCH párovania, bez siete a bez surových odpovedí."""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import stat
import tempfile
import time
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from . import config, settlement, settlement_rules
from .arbitrage import classify_opportunities
from .identity import SquadClass
from .identity_recorder import _SECRET_PATTERNS
from .matcher import resolve
from .models import Event, Quote

ROOT = Path("scan_capture")
FILE = "prematch.jsonl"
SCHEMA = "surebet-scan-capture/1"
MAX_BYTES = 16 * 1024 * 1024
MAX_SOURCES = 64
MAX_QUOTES_PER_EVENT = 2048
REQUEST_TTL_SEC = 300
WRITE_BUDGET_SEC = 1.0
EVENT_FIELDS = ("id", "sport", "league", "home", "away", "live", "score", "clock", "competition_id", "start_real")
log = logging.getLogger(__name__)


def _row(index: int, event: Event) -> dict:
    fields = {key: getattr(event, key) for key in EVENT_FIELDS}
    refs = {"sportradar": event.refs["sportradar"]} if "sportradar" in event.refs else {}
    quotes = []
    for market, outcomes in event.markets.items():
        for outcome, values in outcomes.items():
            for quote in values:
                if len(quotes) == MAX_QUOTES_PER_EVENT:
                    raise ValueError("prekročený limit kurzov na zápas")
                quotes.append((market, outcome, quote.bookmaker, quote.price, quote.updated, quote.expires))
    return {"source": index, "event": fields, "start": event.start.timestamp(), "refs": refs,
            "squad": asdict(event.squad) if event.squad is not None else None, "quotes": quotes}


def _policy() -> dict:
    return {"reference_only": sorted(settlement_rules.REFERENCE_ONLY),
            "enforced_scopes": [list(scope) for scope in sorted(settlement.ENFORCED_SCOPES)],
            "match_v2": config.MATCH_V2,
            "max_hours_ahead": config.MAX_HOURS_AHEAD,
            "min_profit": config.MIN_PROFIT,
            "max_profit": config.MAX_PROFIT if math.isfinite(config.MAX_PROFIT) else None,
            "max_age_sec": config.MAX_ODDS_AGE_MIN * 60 or None, "total_stake": config.TOTAL_STAKE,
            "round_to": config.STAKE_ROUND, "books": config.MY_BOOKS or None}


def capture(sources: list[list[Event]], at: float, *, root: Path = ROOT, budget: float | None = None) -> bool:
    """Operátor vytvorí prázdny request. Jeden cyklus ho spotrebuje; nad limitom nevznikne nič."""
    request, output = root / "request", root / FILE
    candidate = None
    try:
        try:
            info = request.lstat()
            request.unlink()
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(info.st_mode) or info.st_size or not 0 <= time.time() - info.st_mtime <= REQUEST_TTL_SEC:
            log.warning("Snímka scannera: neplatná alebo expirovaná žiadosť")
            return False
        if output.exists() or config.MATCH_TIER3 or len(sources) > MAX_SOURCES:
            log.warning("Snímka scannera: súbor už existuje, MATCH_TIER3 je zapnutý alebo priveľa zdrojov")
            return False
        deadline = time.monotonic() + WRITE_BUDGET_SEC
        size = 0
        with tempfile.NamedTemporaryFile(dir=root, prefix=".capture-", delete=False) as fh:
            candidate = Path(fh.name)

            def emit(value: dict) -> None:
                nonlocal size
                row = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                if "https://" in row.lower() or "http://" in row.lower() or any(pattern.search(row) for pattern, _ in _SECRET_PATTERNS):
                    raise ValueError("podozrivé pole v snímke")
                raw = (row + "\n").encode("utf-8")
                size += len(raw)
                if size > MAX_BYTES or time.monotonic() >= deadline:
                    raise ValueError("prekročený limit veľkosti alebo času")
                fh.write(raw)

            emit({"schema": SCHEMA, "at": at, "sources": len(sources), "policy": _policy() if budget is None else {**_policy(), "total_stake": budget}})
            for index, source in enumerate(sources):
                for event in source:
                    emit(_row(index, event))
            emit({"end": True})
        if time.monotonic() >= deadline:
            raise ValueError("prekročený limit času")
        os.link(candidate, output)  # kompletný súbor, bez prepisu existujúceho záznamu
        log.info("Snímka scannera uložená (%d B)", size)
        return True
    except (OSError, ValueError, TypeError) as exc:
        # Výnimka môže obsahovať hodnotu zo vstupu; do journalu patrí len trieda chyby.
        log.warning("Snímka scannera nevznikla (%s)", type(exc).__name__)
        return False
    finally:
        if candidate is not None:
            try:
                candidate.unlink(missing_ok=True)
            except OSError:
                log.warning("Nepodarilo sa odstrániť dočasný súbor snímky scannera")


def replay(path: Path) -> dict:
    if config.MATCH_TIER3:
        raise ValueError("replay vyžaduje MATCH_TIER3=0")
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("snímka musí byť bežný súbor")
        if st.st_size > MAX_BYTES:
            raise ValueError("snímka presahuje strop veľkosti")
        remaining = MAX_BYTES

        def read_line() -> bytes:
            nonlocal remaining
            line = fh.readline(remaining + 1)
            remaining -= len(line)
            if remaining < 0:
                raise ValueError("snímka presahuje strop veľkosti")
            return line

        header = json.loads(read_line())
        if header["schema"] != SCHEMA or not 0 <= header["sources"] <= MAX_SOURCES:
            raise ValueError("neplatná schéma snímky")
        sources: list[list[Event]] = [[] for _ in range(header["sources"])]
        for line in iter(read_line, b""):
            row = json.loads(line)
            if row == {"end": True}:
                if not line.endswith(b"\n") or fh.read(1):
                    raise ValueError("neplatný koniec snímky")
                break
            if not 0 <= row["source"] < len(sources):
                raise ValueError("neplatný index zdroja")
            squad = row["squad"]
            event = Event(**{key: row["event"][key] for key in EVENT_FIELDS},
                          start=datetime.fromtimestamp(row["start"], timezone.utc), refs=row["refs"],
                          squad=SquadClass(**squad) if squad is not None else None)
            for market, outcome, book, price, updated, expires in row["quotes"]:
                event.add_quote(market, outcome, Quote(book, price, updated=updated, expires=expires))
            sources[row["source"]].append(event)
        else:
            raise ValueError("neúplná snímka")
    policy = header["policy"]
    for field in ("reference_only", "enforced_scopes"):
        if policy[field] != _policy()[field]:
            raise ValueError(f"nesúhlasí politika {field}; použi rovnaké nastavenie ako zachytený sken")
    at = header["at"]
    resolution = resolve(sources, v2=policy["match_v2"])
    horizon = at + policy["max_hours_ahead"] * 3600 if policy["max_hours_ahead"] else math.inf
    events = [e for e in resolution.confirmed if at < e.start.timestamp() <= horizon]
    counts: Counter = Counter()
    ops = classify_opportunities(events, resolution.provisional, policy["total_stake"], policy["min_profit"],
                                 float("inf") if policy["max_profit"] is None else policy["max_profit"],
                                 policy["max_age_sec"], policy["round_to"], policy["books"], now=at, stats=counts)
    return {"mode": "stateless_post_bridge", "at": at, "sources": [len(src) for src in sources],
            "match": {"groups": len(events), "cross_source_groups": sum(len(e.members) > 1 for e in events),
                      "decisions": dict(Counter((d.get("reasons") or ["unknown"])[0] for d in resolution.decisions))},
            "engine": {"confirmed": len(ops.confirmed), "provisional": len(ops.provisional),
                       "invalid": dict(ops.invalid), "stats": dict(counts)}}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    args = parser.parse_args()
    print(json.dumps(replay(args.snapshot), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
