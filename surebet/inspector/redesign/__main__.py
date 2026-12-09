"""python -m surebet.inspector.redesign --port 18795 --data-dir /tmp/surebet-redesign-data [--upstream http://127.0.0.1:18790]"""
from __future__ import annotations

import argparse
import tempfile
from pathlib import Path

from .server import AppState, make_server


def main() -> None:
    ap = argparse.ArgumentParser(description="Preview redizajnu: Arbitráž | BetTracker | Administrácia")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=18795)
    ap.add_argument("--data-dir", type=Path, help="Adresár úložiska; pre osobný tracker musí byť výslovne zadaný.")
    source = ap.add_mutually_exclusive_group()
    source.add_argument("--scanner-state-path", type=Path, help="Osobný tracker: lokálny PREMATCH state.json Scannera.")
    source.add_argument("--upstream", default=None,
                    help="Lokálny SSH tunel na Inspector. Iba povolené GET, bez ukážkových dát, zápisov a revalidácie. "
                         "Arbitráž rozlišuje posledný publikovaný PREMATCH výsledok Scannera a archív Inspectora.")
    ap.add_argument("--no-seed", action="store_true", help="Nenapĺňať BetTracker ukážkovými záznamami")
    a = ap.parse_args()
    if a.scanner_state_path is not None and (a.data_dir is None or a.host != "127.0.0.1"):
        ap.error("Osobný tracker vyžaduje --data-dir a loopback 127.0.0.1.")
    data_dir = a.data_dir or Path(tempfile.gettempdir()) / "surebet-redesign-preview-data"
    app = AppState(data_dir, a.upstream, seed=not a.no_seed and a.scanner_state_path is None,
                   scanner_state_path=a.scanner_state_path)
    srv = make_server(app, a.host, a.port)
    mode = f"upstream {a.upstream} (bez lokálneho úložiska)" if a.upstream else f"{'mock' if app.mock else 'tracker'} (dáta: {data_dir})"
    print(f"Preview: http://{a.host}:{srv.server_port}/  režim: {mode}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
