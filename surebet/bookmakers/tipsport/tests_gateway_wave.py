"""C4: skutočná lokálna Gateway a JS zberač, namiesto upstreamu len nahraný hádzanársky detail."""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import tempfile
import threading
import time

from ...cdp_gateway.gateway import Gateway, make_server
from ...ingestion import locks
from ...ingestion.refresh import RefreshRequest
from .tests_cdp import _fresh


def run() -> None:
    with tempfile.TemporaryDirectory() as td:
        gw = Gateway(['tipsport'], td, lock_dir=td)
        srv = make_server(gw, port=0, ingest_token='offline-test')
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            now = time.time()
            baseline = _fresh(now - 45)
            assert gw.ingest([baseline])['accepted'] == 1
            gw.pump()
            item = _fresh(now)
            cell = item['data']['match']['eventTables'][0]['boxes'][0]['cells'][0]
            cell['odd'] = 2.75
            mid, sid = str(cell['eventId']), str(cell['id'])
            with ThreadPoolExecutor(max_workers=2) as pool:
                pending = []
                for requested, expect in ((sid, True), ('99999999999', False)):
                    req = RefreshRequest('TipsportSK', '8424987', market_ids=(mid,), selection_ids=(requested,),
                                         deadline_ms=4000, force_fresh=True)
                    pending.append((pool.submit(gw.request_refresh, req), expect))
                deadline = time.monotonic() + 2
                while len(gw.pending_verifications()['by_site'].get('tipsport', [])) < 2:
                    assert time.monotonic() < deadline, 'rozdielne výbery sa nesmú zlúčiť'
                    time.sleep(.005)
                root = Path(__file__).resolve().parents[3]
                result = subprocess.run(['node', 'tools/bet365-cdp/replay-tipsport-verify.mjs', str(srv.server_port)],
                                        cwd=root, input=json.dumps(item['data']), text=True, capture_output=True,
                                        timeout=8, check=False)
                assert result.returncode == 0, (result.stderr, result.stdout)
                for future, expect in pending:
                    reply = future.result(timeout=5)
                    assert reply.ok is expect, reply
                    if expect:
                        evidence = reply.markets[mid]
                        assert evidence['prices'][sid] == 2.75 and evidence['confirmed_at'] >= now
                    else:
                        assert reply.status != 'refreshed'
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join()
            locks.release_all()
    print('Tipsport C4: lokálna Gateway + JS + archívny detail, presný výber potvrdený, cudzí nepotvrdený.')


if __name__ == '__main__':
    run()
