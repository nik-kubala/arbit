"""python -m surebet.cdp_gateway serve|sites – CDP brána a správa stavov stránok."""
from __future__ import annotations

import argparse
import gc
import json
import logging
import signal
import sys
import threading
import time

from .. import config
from .gateway import (AUX, DENIALS, DISABLED, ENABLED, KNOWN_SITES, TELEMETRY_SITE, Gateway, SiteStates,
                      StatesCorrupt, make_server, run_pump)

DEFAULT_SITES = ",".join(KNOWN_SITES)
KNOWN = set(KNOWN_SITES) | {x for x, _ in AUX.values()} | {TELEMETRY_SITE}


def _states(state_dir: str) -> SiteStates:
    from pathlib import Path
    return SiteStates(Path(state_dir) / "sites.json")


def _configure_gc() -> None:
    # Krátkodobé riadky potvrdení pri pumpovaní a exporte majú zaniknúť
    # pred prechodom mladej generácie. Staršie generácie ostávajú automatické.
    young, middle, old = gc.get_threshold()
    if young in (700, 2000):
        gc.set_threshold(150_000, middle, old)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m surebet.cdp_gateway")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="spustí bránu (upload zberača + export /odds/v1)")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8780)
    s.add_argument("--state-dir", required=True, help="trvalé stavy stránok (sites.json)")
    s.add_argument("--sites", default=DEFAULT_SITES, help="stránky s balíkom cdp_source, oddelené čiarkou")
    s.add_argument("--overlap-file", default=None, help="súbor surebet-overlap/1 (inak SUREBET_OVERLAP_FILE)")
    s.add_argument("--overlap-url", default=None, help="URL surebet-overlap/1 (inak SUREBET_OVERLAP_URL)")
    t = sub.add_parser("sites", help="stavy stránok: list | enable SITE | disable SITE [--reason] | resume SITE")
    t.add_argument("action", nargs="?", default="list", choices=("list", "enable", "disable", "resume"))
    t.add_argument("site", nargs="?")
    t.add_argument("--reason", default="vypnuté operátorom")
    t.add_argument("--state-dir", required=True)
    # CAS pre resume z panelu: zmena riadku odmietnutia alebo generácie (aj grant ju posúva) od overenia = kód 4
    t.add_argument("--expect-row", type=json.loads, default=None, help="JSON riadok sites.json overený operátorom")
    t.add_argument("--expect-generation", type=int, default=None)
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if a.cmd == "sites":
        try:
            st = _states(a.state_dir)
        except SystemExit as e:         # poškodený sites.json: nič nemeníme, kód 2 (surebetctl ho rozlíši)
            print(e, file=sys.stderr)
            return 2
        if a.action == "list":
            for name in sorted(KNOWN | set(st.all())):
                v = st.get(name)
                since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(v["since"])) if v["since"] else "-"
                print(f"{name:10} {v['state']:14} {since:20} {v['by'] or '-':20} {v['reason'] or ''}")
            return 0
        if not a.site:
            p.error("chýba SITE")
        if a.site not in KNOWN:
            p.error(f"neznáma stránka {a.site!r} (známe: {', '.join(sorted(KNOWN))})")
        # Kontrola aj zápis prebehnú pod zámkom sites.json: súbežné hlásenie zberača sa neprepíše.
        # Odmietnutie prístupu zmaže iba `resume`; `enable` ani `disable` ho nemenia.
        if a.action == "enable":
            state, reason, allowed = ENABLED, None, (ENABLED, DISABLED)
        elif a.action == "resume":
            state, reason, allowed = ENABLED, None, (ENABLED,) + DENIALS
        else:
            state, reason, allowed = DISABLED, a.reason, (ENABLED, DISABLED)
        try:
            changed = st.set(a.site, state, reason, "operator", allowed_from=allowed,
                             expected_row=a.expect_row, expected_generation=a.expect_generation)
        except StatesCorrupt as e:
            print(f"{st.path}: poškodený súbor stavov ({e}) – nič som nezmenil; oprav ho alebo zmaž",
                  file=sys.stderr)
            return 2
        cur = st.get(a.site)
        print(json.dumps({a.site: cur}, ensure_ascii=False))
        if not changed:
            if a.expect_row is not None or a.expect_generation is not None:
                print(f"{a.site}: stav alebo generácia sa od overenia zmenili – nič som nezmenil.", file=sys.stderr)
                return 4
            if a.action == "disable":       # odmietnutie ostáva; stránka je aj tak zastavená
                print(f"{a.site}: ponechávam stav {cur['state']} ({cur['reason'] or '-'}); po vyriešení "
                      f"použi `resume`.", file=sys.stderr)
                return 0
            hint = "použi `resume` až po vyriešení príčiny" if cur["state"] in DENIALS else "použi `enable`"
            print(f"{a.site}: stav {cur['state']} ({cur['reason'] or '-'}) – {a.action} ho nemení; {hint}.",
                  file=sys.stderr)
            return 3
        print("Bežiaca brána zmenu načíta do ~1 s (sites.json).", file=sys.stderr)
        return 0

    from ..ingestion.overlap import default_overlap_consumer
    _configure_gc()
    sites = [x.strip() for x in a.sites.split(",") if x.strip()]
    overlap = default_overlap_consumer(path=a.overlap_file, url=a.overlap_url)
    gw = Gateway(sites, a.state_dir, overlap=overlap)
    server = make_server(gw, a.host, a.port, config.CDP_INGEST_TOKEN, config.INGEST_REMOTE_TOKEN)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    run_pump(gw, stop)
    logging.getLogger("surebet.cdp_gateway").info(
        "CDP brána http://%s:%d · stránky %s · stavy %s/sites.json · neaktívne: %s",
        a.host, server.server_address[1], ",".join(sites), a.state_dir, ",".join(gw.disabled()) or "-")
    # Vlastná slučka namiesto serve_forever() vo vlákne + shutdown(): signál pred vstupom vlákna do
    # serve_forever() by shutdown() zablokoval navždy (systemd by bránu zabil až po TimeoutStopSec).
    server.timeout = 0.5
    while not stop.is_set():
        server.handle_request()
    server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
