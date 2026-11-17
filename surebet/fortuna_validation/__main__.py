"""Spustenie: python -m surebet.fortuna_validation --port 8768."""
from __future__ import annotations

import argparse
import signal
from pathlib import Path

from waitress import create_server

from .web import create_app


def main() -> None:
    parser = argparse.ArgumentParser(description='Lokálna Fortuna diagnostika. OFFLINE predvolene; žiadny Telegram ani produkčný stav.')
    parser.add_argument('--port', type=int, default=8768, help='Loopback port (predvolene 8768; 8765 používa Tipsport).')
    parser.add_argument('--storage', type=Path, help='Oddelený adresár behov; predvolene systémový temp/surebet-fortuna-validation.')
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error('port musí byť 1–65535')
    app = create_app(storage=args.storage)
    server = create_server(app, host='127.0.0.1', port=args.port, threads=4, clear_untrusted_proxy_headers=True)
    def interrupted(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupted)
    print(f'Fortuna validation OFFLINE: http://127.0.0.1:{args.port}', flush=True)
    print(f'Oddelené úložisko: {app.config["VALIDATION_STORAGE"]}', flush=True)
    print('LIVE sa spúšťa výhradne potvrdením vo webovom rozhraní. Ctrl+C ukončí server.', flush=True)
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    finally:
        app.config['VALIDATION_RUNNER'].close()
        server.close()


if __name__ == '__main__':
    main()
