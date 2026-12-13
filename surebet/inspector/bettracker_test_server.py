"""Izolovaný testovací server BetTrackera v2 pre UI e2e (§15.9/15.11), len loopback.

Stavia skutočný `make_server` nad syntetickou knihou (`configure` z
`tests_bettracker_v2`, ktorú dodáva integrátor), syntetickým Scanner súborom a
FakeArb z `tests_bettracker`/`tests_betproof` tvarov. Dôkazy sa obnovujú pri
každom `state()`/`revalidate_opportunity()` v reálnom čase (rolling refresh) pri
fixnom `first_seen` Scannera a fixnej epizóde Inspectora, takže Classic karta
ostáva akčná a tlačidlo „Skontrolovať vklady“ sa zobrazí.

Kontrakt pre test harness:
- `serve(key_path)` vygeneruje efemérny 64-hex kľúč, zapíše jeho SHA-256 hash
  (64 hex + LF, mód 0600) do `key_path` a samotný kľúč do sibling súboru
  `<key_path>.key` (tiež 0600). Na stdout vytlačí JEDEN riadok: iba číslo portu.
  Všetky logy idú na stderr, kľúč sa nikdy netlačí.
- Obidva pôvody (operátorský aj guest gate pre `prepare/method=guest`) sú v
  tomto procese nastavené na `http://127.0.0.1:<port>`; guest gate cez
  `bettracker_http._GUEST_ORIGIN` (test-only, nikdy cez env/route).
- Guard vracia `(200, {guard, sources})` so `sources` ako DICT kľúčovaným
  malým názvom knihy (reálny tvar brokera), nie zoznam.

CLI: `python -B -m surebet.inspector.tests_bettracker_v2 --serve <key_path>`
(alebo priamo tento modul s rovnakým argumentom).
"""
from __future__ import annotations

import copy
import hashlib
import logging
import os
import secrets
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

from ..ingestion.adapter import BookmakerInfo
from . import bettracker_http
from .bettracker_http import register_bettracker_routes
from .hub import Hub
from .server import RouteRegistry, make_server
from .tests_betproof import (
    BOOKS,
    FakeArb,
    KEY,
    refresh,
    make_inspector_row,
    make_selection,
)

log = logging.getLogger("surebet.inspector.bettracker-test")

# Syntetické vklady pre zobrazenie v Classic (2,20 @ Tipos + 2,00 @ Synottip = 100 € plán).
_STAKES = (48., 52.)


class LiveClock:
    """Hodiny v reálnom čase s rozhraním tests_betproof.MutableClock."""

    @property
    def t(self) -> float:
        return time.time()

    def __call__(self) -> float:
        return time.time()

    def us(self) -> int:
        return int(time.time() * 1_000_000)

    def advance(self, seconds: float) -> float:
        return self.t  # čas plynie sám; krok sa nepodporuje


class _Synthetic:
    """Fixná epizóda (first_seen + inspector_since); dôkazy stabilné medzi tickami.

    Refresh prepíše Scanner súbor a proof najviac raz za _TICK_SEC — medzi
    tickami sa súbor nemení, takže stat guard a hash dôkazu v Coordinator
    držia rovnaké hodnoty pri opakovaných čítaniach.
    """

    _TICK_SEC = 3.0

    def __init__(self, root: Path):
        self.clock = LiveClock()
        self.selection = make_selection(self.clock)
        self.scanner_path = root / "scanner-state.json"
        self.first_seen: float | None = None
        self._last_refresh: float | None = None
        row, proof = make_inspector_row(self.clock, self.selection)
        self.fake = FakeArb(self.clock, row, proof)

    def refresh(self, *, force: bool = False) -> dict:
        now = self.clock.t
        if not force and self._last_refresh is not None \
                and now - self._last_refresh < self._TICK_SEC:
            return {}
        _sel, srow, _fake = refresh(
            self.fake, self.scanner_path, self.clock, self.selection,
            first_seen=self.first_seen)
        if self.first_seen is None:
            self.first_seen = srow["first_seen"]
        self._last_refresh = now
        return srow




class _RevalidatorStub:
    """ArbSearch-facing revalidator: prah zisku pre prove() bránu."""

    min_profit_pct = 1.0

    def state_for(self, key):
        return None


class ServingArb:
    """ArbSearch-facing stub: Classic stav + revalidácia pre Coordinator.prove()."""

    history = None

    def __init__(self, home: _Synthetic):
        self.home = home
        self._stats_lock = threading.Lock()
        self.running = True
        self.revalidator = _RevalidatorStub()

    def _row(self) -> dict:
        fake = self.home.fake
        row = copy.deepcopy(fake.row)
        alloc = copy.deepcopy(fake.proof["allocation"])
        legs = alloc.get("legs") or []
        for leg, stake in zip(legs, _STAKES):
            leg["stake"] = stake
        prices = [float(f[6]) for f in self.home.selection["legs"]]
        payouts = [round(s * p, 2) for s, p in zip(_STAKES, prices)]
        total = round(sum(_STAKES), 2)
        worst = min(payouts)
        profit = round(worst - total, 2)
        alloc.update({
            "total_stake": total,
            "worst_payout": worst,
            "profit_eur": profit,
            "profit_pct": round(profit / total * 100, 3) if total else None,
            "states": [{"state": leg["outcome"], "payout": payout,
                        "profit_eur": round(payout - total, 2),
                        "profit_pct": round((payout - total) / total * 100, 3) if total else None}
                       for leg, payout in zip(legs, payouts)],
        })
        row["allocation"] = alloc
        row["label"] = "Zápas"
        row["first_seen"] = self.home.first_seen
        row["match_confidence"] = {"score": 100, "pairs": []}
        row["revalidation"] = {
            "status": fake.proof["status"],
            "generation": fake.proof["generation"],
            "legs": fake.proof["legs"],
            "allocation": alloc,
            "confirmed_profit": fake.proof.get("confirmed_profit"),
            "completed_at": fake.proof.get("completed_at"),
            "reason": "confirmed",
        }
        return row

    def state(self) -> dict:
        self.home.refresh()
        now = self.home.clock.t
        return {
            "now": now,
            "running": True,
            "error": None,
            "params": {"min_profit": 1.0, "stake": 100.0},
            "started_at": now - 3600,
            "stopped_at": None,
            "last_run": now - 2,
            "runs": 1,
            "counts": {"prematch": 1, "live": 0},
            "eligibility": {
                "ok": True,
                "families": {book.lower(): [book] for book, *_ in BOOKS},
                "excluded": [],
                "reason": "",
            },
            "opportunities": [self._row()],
            "pending": [],
            "lanes": {"A": {"opportunities": None}, "B": {"opportunities": []}},
            "config": {"min_profit": 0.0, "live_min_profit": 0.0, "stake": 100.0,
                       "round_to": 0.01, "max_age_prematch_sec": 300,
                       "max_age_live_sec": 60, "live_sports": []},
        }

    def pending_view(self) -> dict:
        return {"now": self.home.clock.t, "running": True, "pending": []}

    def leg_view(self, *args, **kwargs) -> dict:
        return {}

    def revalidate_opportunity(self, key, *, force=True):
        self.home.refresh()
        return {"ok": True, "key": key,
                "revalidation": copy.deepcopy(self.home.fake.proof)}

    def __getattr__(self, name):
        # Coordinator môže siahnuť na ďalšie atribúty FakeArb; neznáme nechaj spadnúť.
        fake = self.__dict__.get("home", None)
        if fake is not None and hasattr(fake.fake, name):
            return getattr(fake.fake, name)
        raise AttributeError(name)


def _write_private(path: Path, text: str) -> None:
    if path.is_symlink():
        raise ValueError(f"odmietam symlink: {path}")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, text.encode("ascii"))
    finally:
        os.close(fd)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _guard():
    sources = {}
    from ..server.collection_ops import BOOKS as collection_books
    for name, book in collection_books.items():
        sources[name] = {
            "key": name,
            "bookmaker": book,
            "enabled": True,
            "running": True,
            "paused": False,
            "restriction": None,
            "grant": True,
            "generation": 1,
            "health": {"ingesting": True},
        }
    return 200, {
        "guard": {"state": "active", "approved": True},
        "sources": sources,
    }


def serve(key_path: Path) -> int:
    """Syntetický Loopback server (§15 --serve). Vracia 0 po čistom ukončení."""
    logging.basicConfig(stream=sys.stderr, level=logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")
    from .bettracker import Coordinator
    from .redesign.bettracker_schema import migrate
    from .redesign.bettracker_store import Ledger
    from .tests_bettracker_v2 import configure

    key_path = Path(key_path)
    key = secrets.token_hex(32)
    _write_private(key_path, hashlib.sha256(key.encode()).hexdigest() + "\n")
    _write_private(Path(str(key_path) + ".key"), key + "\n")

    # tempfile na Macu dá /var -> /private/var symlink; rozlíš skutočný koreň hneď.
    root = Path(tempfile.mkdtemp(prefix="bettracker-serve-")).resolve()
    os.chmod(root, 0o700)
    (root / "backups").mkdir(parents=True, exist_ok=True)
    os.chmod(root / "backups", 0o700)
    home = _Synthetic(root)
    home.refresh(force=True)
    arb = ServingArb(home)

    now_us = int(time.time() * 1_000_000)
    migrate(None, root / "book.db", now=now_us)
    store = Ledger(root / "book.db",
                   now=lambda: int(time.time() * 1_000_000),
                   backup_dir=root / "backups")
    for book, *_rest in BOOKS:
        configure(store, book.lower(), int(time.time() * 1_000_000))

    coordinator = Coordinator(store, arb, home.scanner_path, _guard, time.time)
    coordinator.start()

    # Efemérny port: origin sa musí zhodovať s Hostom, ktorý pošle prehliadač.
    port = _free_port()
    origin = f"http://127.0.0.1:{port}"
    bettracker_http._GUEST_ORIGIN = origin  # len test proces; nikdy env/route

    enabled = {book: BookmakerInfo(book.lower(), book, book.lower(), "")
               for book, *_rest in BOOKS}
    hub = Hub([], enabled, clock=home.clock, history_dir=str(root / "history"))
    routes = RouteRegistry()
    register_bettracker_routes(routes, coordinator, origin, key_path)
    server = make_server(hub, arb, "127.0.0.1", port, routes=routes,
                         operator_origin=origin, bettracker_enabled=True)
    print(server.server_address[1], flush=True)
    log.info("bettracker test server: syntetická príležitosť %s, účty %s",
             KEY, [b.lower() for b, *_ in BOOKS])
    try:
        server.serve_forever(poll_interval=0.05)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        coordinator.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(serve(Path(sys.argv[1])))
