"""Service-level smoke: real `python -m surebet.main --demo` subprocess,
pre-stop quiesce handshake over AF_UNIX. Izolované: tmp cwd, žiadna sieť, žiadny prod.
Spustenie: python -m surebet.tests_scanner_control_smoke
"""
import json
import os
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def _req(sock_path, payload, timeout=20.0):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
        c.settimeout(timeout)
        c.connect(sock_path)
        c.sendall((json.dumps(payload) + "\n").encode())
        data = b""
        while b"\n" not in data:
            chunk = c.recv(8192)
            if not chunk:
                break
            data += chunk
    return json.loads(data.splitlines()[0]) if data.strip() else {}


def _episodes(db):
    with sqlite3.connect(db) as con:
        return con.execute("SELECT key,state,producer FROM episodes ORDER BY key").fetchall()


def run():
    # python3.11/3.14 izolačne; tmp cwd drží match registry + pending spool v tmp
    with tempfile.TemporaryDirectory(prefix="surebet-quiesce-smoke-") as d:
        tmp = Path(d)
        db, sock = str(tmp / "arb_history.sqlite3"), str(tmp / "ctl.sock")
        inv = secrets.token_hex(16)
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
               "SUREBET_ARB_HISTORY_DB": db, "SUREBET_CONTROL_SOCKET": sock,
               "INVOCATION_ID": inv, "INTERVAL_SEC": "60", "DIAG_INTERVAL_SEC": "0",
               "LIVE_ENABLED": "0", "PULSESCORE_OFF": "1", "PULSESCORE_KEY": "",
               "TELEGRAM_TOKEN": "", "TELEGRAM_CHAT_ID": "",
               "TELEGRAM_LIVE_TOKEN": "", "TELEGRAM_LIVE_CHAT_ID": "",
               "PYTHONUNBUFFERED": "1"}
        # Zamkni archive+spool PRED Popen: prvý demo zápis ostane v RAM, žiadny
        # pretek medzi pollingom socketu a zamknutím (nezávislé pokrytie reálnej
        # zamknutej DB ostáva: fail-alive -> retry ack nižšie).
        holder = sqlite3.connect(db, isolation_level=None)
        holder.execute("BEGIN EXCLUSIVE")
        holder.execute("CREATE TABLE IF NOT EXISTS lock_probe (x INTEGER)")
        spool_holder = sqlite3.connect(str(tmp / "arb-history-pending.sqlite3"), isolation_level=None)
        spool_holder.execute("BEGIN EXCLUSIVE")
        spool_holder.execute("CREATE TABLE IF NOT EXISTS lock_probe (x INTEGER)")
        # Background runners may pass SIG_IGN across exec; model the service's SIGINT.
        boot = ("import runpy, signal; signal.signal(signal.SIGINT, signal.default_int_handler); "
                "runpy.run_module('surebet.main', run_name='__main__')")
        proc = subprocess.Popen([sys.executable, "-c", boot, "--demo"], cwd=d, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        out = []
        def drain():
            for line in proc.stdout:
                out.append(line)
        import threading
        threading.Thread(target=drain, daemon=True).start()
        try:
            pid = proc.pid
            # ControlServer.listen je synchrónny pred prematch slučkou: keď
            # prvý sken loguje RAM zápis, socket už počúva (probe netreba).
            for _ in range(240):   # počkaj, kým demo sken pod lockom skúsi zápis (ostane v RAM; INTERVAL_SEC=60)
                if proc.poll() is not None:
                    raise AssertionError(f"demo skončil rc={proc.returncode}\n{''.join(out[-40:])}")
                if any("ostáva len v RAM" in ln for ln in out):
                    break
                time.sleep(0.5)
            else:
                raise AssertionError(f"demo zápis pod lockom sa neobjavil v RAM\n{''.join(out[-40:])}")
            base = {"version": 1, "op": "quiesce_drain", "pid": pid, "starttime": None,
                    "invocation_id": inv, "nonce": secrets.token_hex(16), "timeout_sec": 10.0}
            from .scanner_control import request_quiesce
            bad_cli = subprocess.run([sys.executable, "-m", "surebet.scanner_control",
                                     f"--target-pid={pid}", f"--invocation-id={inv}", "5"], cwd=d,
                                    env={**env, "SUREBET_CONTROL_SOCKET": sock},
                                    capture_output=True, text=True, timeout=30)
            # CLI pošle identitu cieľa; so zamknutou DB musí vrátiť ok=false a exit 1, proces živý
            assert bad_cli.returncode == 1, bad_cli.stdout + bad_cli.stderr
            assert proc.poll() is None, "failed drain cez CLI: proces ostáva živý"
            respj = json.loads(bad_cli.stdout.strip().splitlines()[-1])
            assert respj["ok"] is False and respj["drained"] is False, respj
            assert (respj.get("health") or {}).get("volatile_batches", 0) >= 1, respj.get("health")
            bad = _req(sock, {**base, "invocation_id": "wrong-other-16hex!!"})
            assert bad["ok"] is False and bad["reason"] == "identity_mismatch", bad
            assert proc.poll() is None
            for con in (holder, spool_holder):
                con.execute("ROLLBACK"); con.close()
            holder = spool_holder = None
            resp = request_quiesce(sock, target_pid=pid, timeout=10.0, invocation_id=inv)
            assert resp["ok"] is True and resp["drained"] is True, resp
            assert resp["pid"] == pid and resp["invocation_id"] == inv, resp
            assert proc.poll() is None, "ack po draini, proces stále živý"
            eps = _episodes(db)
            assert eps, "RAM pozorovanie musí byť perzistované pri retry"
            ok_cli = subprocess.run([sys.executable, "-m", "surebet.scanner_control",
                                     f"--target-pid={pid}", f"--invocation-id={inv}", "5"], cwd=d,
                                    env={**env, "SUREBET_CONTROL_SOCKET": sock},
                                    capture_output=True, text=True, timeout=30)
            assert ok_cli.returncode == 0, ok_cli.stdout + ok_cli.stderr
            assert proc.poll() is None
        finally:
            for con in (holder, spool_holder):
                if con is not None:
                    try:
                        con.execute("ROLLBACK"); con.close()
                    except Exception:
                        pass
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT)
                try:
                    assert proc.wait(timeout=10) in (-signal.SIGINT, 130)
                except subprocess.TimeoutExpired:
                    proc.kill(); proc.wait(timeout=10)
                    raise AssertionError("Scanner po SIGINT neskončil; SIGKILL nie je úspešný stop")
            assert not os.path.exists(sock), "atexit neodstránil socket Scanneru"
            log = "".join(out)
            assert "HISTÓRIA NEZAPÍSANÁ: atexit force-close" not in log, log[-3000:]
    print("SMOKE OK: quiesce handshake (fail-alive -> retry ack -> SIGINT bez force-close)")


if __name__ == "__main__":
    run()
