"""python -m surebet.inspector.redesign --port 18795 --data-dir /tmp/surebet-redesign-data [--upstream http://127.0.0.1:18790]"""
from __future__ import annotations

import argparse
import tempfile
from pathlib import Path

from .server import AppState, DEFAULT_HELPER_URL, make_server


def _valid(args) -> bool:
    """Len explicitný produkčný režim smie spojiť upstream, Scanner súbor a ledger."""
    return bool(args.production and args.data_dir is not None and args.scanner_state_path is not None
                and args.upstream is not None and args.host == "127.0.0.1"
                and not args.no_seed)


def main() -> None:
    ap = argparse.ArgumentParser(description="Redizajn: Arbitráž | BetTracker | Administrácia")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=18795)
    ap.add_argument("--data-dir", type=Path, help="Adresár úložiska; pre osobný tracker musí byť výslovne zadaný.")
    ap.add_argument("--upstream", default=None,
                    help="Lokálny SSH tunel na Inspector. Iba povolené GET, bez ukážkových dát, zápisov a revalidácie. "
                         "Arbitráž rozlišuje posledný publikovaný PREMATCH výsledok Scannera a archív Inspectora.")
    ap.add_argument("--scanner-state-path", type=Path, help="Osobný tracker/production: lokálny PREMATCH state.json Scannera.")
    ap.add_argument("--production", action="store_true",
                    help="Integrovaný produkčný režim: --upstream (iba povolené GET) + "
                         "--scanner-state-path (lokálny bounded PREMATCH state.json) + --data-dir "
                         "(iba osobný ledger). Vyžaduje všetky tri vstupy a loopback; jediný explicitný opt-in.")
    ap.add_argument("--legacy-path", type=Path,
                    help="Jednorazový import pôvodného tracker.json (iba v produkčnom režime, vnútri --data-dir).")
    ap.add_argument("--preview-tracker", action="store_true",
                    help="Používateľský náhľad s lokálnym BetTrackerom mimo produkcie.")
    ap.add_argument("--helper-url", default=DEFAULT_HELPER_URL,
                    help="Lokálny loopback endpoint prefill helpera (predvolene http://127.0.0.1:18791).")
    ap.add_argument("--no-seed", action="store_true", help="Nenapĺňať BetTracker ukážkovými záznamami")
    a = ap.parse_args()
    if a.preview_tracker and (not a.upstream or not a.data_dir or a.host != "127.0.0.1"
                              or a.production or a.scanner_state_path or a.legacy_path):
        ap.error("Náhľad vyžaduje len --upstream, --data-dir a loopback 127.0.0.1.")
    if a.production and not _valid(a):
        ap.error("Produkčný režim vyžaduje --upstream, --scanner-state-path, --data-dir, loopback 127.0.0.1 a bez --no-seed.")
    if a.legacy_path is not None and not a.production:
        ap.error("--legacy-path je povolený iba v produkčnom režime.")
    if a.scanner_state_path is not None and (a.data_dir is None or a.host != "127.0.0.1"):
        ap.error("Osobný tracker vyžaduje --data-dir a loopback 127.0.0.1.")
    if a.upstream is not None and a.scanner_state_path is not None and not a.production:
        ap.error("Spojenie --upstream + --scanner-state-path vyžaduje explicitný --production.")
    data_dir = a.data_dir or Path(tempfile.gettempdir()) / "surebet-redesign-preview-data"
    try:
        app = AppState(data_dir, a.upstream, seed=not (a.no_seed or a.preview_tracker or a.scanner_state_path),
                       scanner_state_path=a.scanner_state_path, legacy_path=a.legacy_path,
                       production=a.production, preview_tracker=a.preview_tracker,
                       helper_url=a.helper_url)
    except ValueError as exc:
        ap.error(str(exc))
    srv = make_server(app, a.host, a.port)
    mode = (f"production upstream {a.upstream} + Scanner {a.scanner_state_path} (dáta: {data_dir})"
            if a.production else
            f"upstream {a.upstream} + lokálny BetTracker ({data_dir})" if a.preview_tracker else
            f"upstream {a.upstream} (bez lokálneho úložiska)" if a.upstream else
            f"{'mock' if app.mock else 'tracker'} (dáta: {data_dir})")
    print(f"Preview: http://{a.host}:{srv.server_port}/  režim: {mode}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
