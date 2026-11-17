"""python -m surebet.inspector [--port 8790] [--export URL ...] [--only-export] [--history-dir DIR]

Spustí inšpektor kurzov na http://127.0.0.1:8790. Číta exporty /odds/v1 bežiacich zberačov (scanner
s INGEST_SERVE=1, `python -m surebet.ingestion serve`, receiver rozšírenia, devsource); sám nič nezbiera.
História zmien je na disku, samostatná pre každú stávkovku (SQLite v --history-dir). Návod: docs/odds-inspector.md.
"""
from __future__ import annotations

import argparse
import logging
import signal

from .. import config
from .arb import ArbSearch
from .history import RETAIN_DAYS, RETAIN_MB
from .hub import Hub, Endpoint, enabled_from_config, endpoints_from_config
from .server import make_server


def _interrupt(*_):
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m surebet.inspector", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8790)
    ap.add_argument("--export", action="append", default=[], metavar="URL",
                    help="ďalší export /odds/v1 (napr. zberač z inej vetvy); dá sa opakovať")
    ap.add_argument("--only-export", action="store_true",
                    help="ignorovať BOOKMAKERS/INGEST_REMOTE z .env a čítať len --export")
    ap.add_argument("--history-dir", default="inspector_history",
                    help="adresár histórie zmien (jeden SQLite súbor na stávkovku); predvolene ./inspector_history")
    ap.add_argument("--retain-days", type=float, default=RETAIN_DAYS,
                    help=f"história staršia ako toľko dní sa maže (predvolene {RETAIN_DAYS:g})")
    ap.add_argument("--retain-mb", type=float, default=RETAIN_MB,
                    help=f"strop veľkosti histórie jednej stávkovky v MB; maže sa najstaršie (predvolene {RETAIN_MB:g})")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if a.only_export:
        endpoints = [Endpoint(u.rstrip("/"), "--export", config.INGEST_REMOTE_TOKEN) for u in dict.fromkeys(a.export)]
        enabled = {}
    else:
        endpoints, enabled = endpoints_from_config(a.export), enabled_from_config()
    hub = Hub(endpoints, enabled, history_dir=a.history_dir, retain_days=a.retain_days, retain_mb=a.retain_mb)
    arb = ArbSearch(hub)
    server = make_server(hub, arb, a.host, a.port)
    hub.start()
    signal.signal(signal.SIGTERM, _interrupt)       # aj `kill` dopíše históriu (finally nižšie)
    logging.getLogger("surebet.inspector").info(
        "Inšpektor kurzov: http://%s:%d  (zapnuté: %s; exporty: %s; história: %s)", a.host, server.server_address[1],
        ", ".join(enabled) or "žiadne", ", ".join(e.url for e in endpoints) or "žiadne", a.history_dir)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        arb.stop()
        hub.close()                     # dopíše rozpracovanú históriu na disk
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
