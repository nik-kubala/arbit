"""Opt-in pre-stop quiesce handshake pre Scanner (živý PID, PRED systemctl stop).

SUREBET_CONTROL_SOCKET=/path/ctl.sock zapne lokálny AF_UNIX listener (jeden JSON
riadok na spojenie). Operátor pošle quiesce_drain so svojím PID/starttime/invocation
a nonce; server zamrzne admisju, počká na dobeh aktívnych skenov (prematch park +
LIVE join) a až po dokázanom draini histórie pošle atomické ack. Chyba/timeout =
žiadne ack, proces ostáva živý a quiesced; retry s novým nonce pokračuje bez
znovuadmisie. Bežné SIGINT/SIGTERM/atexit správanie sa nemení."""
from __future__ import annotations

import json
import os
import re
import secrets
import socket
import threading
import time

_MAX_REQ, _MAX_RESP = 16 * 1024, 64 * 1024
_NONCE = re.compile(r"\A[A-Za-z0-9._-]{16,128}\Z")
_INSTANCE_ID = secrets.token_hex(16)


def process_starttime(pid=None):
    """Linux /proc/<pid>/stat field 22: nameraný kladný int alebo None (bez /proc, macOS dev).
    Chyba čítania = None; žiadny zdieľaný sentinel (−1 sa už nepoužíva)."""
    pid = os.getpid() if pid is None else pid
    try:
        with open(f"/proc/{pid}/stat") as f:
            return int(f.read().rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def _valid(req):
    """Platforma rozhoduje tvar starttime FAIL-CLOSED:
    - Linux (/proc existuje): own MUSÍ byť nameraný kladný int a req ho musí niesť zhodný;
      None/-1/<=0 nikdy neprejdú (žiadny shared failure sentinel).
    - Bez /proc (macOS dev): own je None a req.starttime MUSÍ byť None."""
    if not isinstance(req, dict) or req.get("version") != 1 or req.get("op") != "quiesce_drain":
        return False
    pid = req.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid != os.getpid():
        return False
    st = req.get("starttime")
    own = process_starttime()
    if os.path.isdir("/proc"):
        if not isinstance(st, int) or isinstance(st, bool) or st <= 0 or not isinstance(own, int) or own <= 0 or st != own:
            return False
    elif own is not None or st is not None:
        return False
    inv, owninv = req.get("invocation_id"), os.environ.get("INVOCATION_ID") or None
    if owninv is None:
        if inv is not None:
            return False
    elif not isinstance(inv, str) or inv != owninv:
        return False
    nonce = req.get("nonce")
    if not isinstance(nonce, str) or not _NONCE.match(nonce):
        return False
    to = req.get("timeout_sec", 30.0)
    return isinstance(to, (int, float)) and not isinstance(to, bool) and 0.1 <= to <= 300.0

def _peer_ok(conn):
    """Peer cred fail-closed: na Linuxe (SO_PEERCRED existuje) MUSÍ peer byť root/uid
    servera a pid != 0 (pid 0 neobchádza uid kontrolu). macOS Python LOCAL_PEERCRED
    vracia len 4B (bez uid/pid) — tam rozhoduje identita+nonce v _valid() a 0600 socket;
    produkcia je Linux."""
    import struct
    if hasattr(socket, "SO_PEERCRED"):
        try:
            pid, uid, _gid = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            return uid in (0, os.getuid()) and pid != 0
        except (OSError, struct.error):
            return False
    return True


def _identity(req):
    nonce = req.get("nonce") if isinstance(req, dict) else None
    return {"pid": os.getpid(), "starttime": process_starttime(),
            "invocation_id": os.environ.get("INVOCATION_ID") or None,
            "instance_id": _INSTANCE_ID, "nonce": nonce}


class ControlServer:
    """Jeden request na spojenie; drain serializovaný cez _drain_lock."""

    def __init__(self, path, quiesce):
        self.path, self.quiesce = path, quiesce   # quiesce(timeout) -> (ok: bool, reason: str|None, extra: dict)
        self._drain_lock = threading.Lock()
        self.sock = None
        self.thread = None

    def start(self):
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        if os.path.exists(self.path):
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.settimeout(0.5)
                probe.connect(self.path)
            except ConnectionRefusedError:
                os.unlink(self.path)      # mŕtvy socket z minulej inštancie
            except OSError:
                raise SystemExit(f"control socket {self.path} obsadený/živý – nespúšťam druhú inštanciu")
            finally:
                probe.close()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError as exc:
            srv.close()
            try:
                os.unlink(self.path)
            except OSError:
                pass
            raise SystemExit(f"control socket {self.path}: chmod 0600 zlyhal ({exc}) – fail-closed, nespúšťam") from exc
        srv.listen(8)
        self.sock = srv
        self._ino = os.stat(self.path).st_ino
        self.thread = threading.Thread(target=self._loop, daemon=True, name="control")
        self.thread.start()
        return self

    def _loop(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            try:
                self._handle(conn)   # serial: jeden bounded request naraz, žiadne vlákno na klienta
            except Exception:
                pass   # jeden zlý request nikdy nezabije slučku

    def _cleanup(self):
        try:
            st = os.stat(self.path)
            if st.st_ino == self._ino:
                os.unlink(self.path)
        except OSError:
            pass

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self._cleanup()

    def _handle(self, conn):
        try:
            conn.settimeout(2.0)
            raw = b""
            while b"\n" not in raw and len(raw) <= _MAX_REQ:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                raw += chunk
            try:
                req = json.loads(raw.splitlines()[0]) if raw.strip() else None
            except (ValueError, IndexError):
                req = None
            if not _valid(req) or not _peer_ok(conn):
                resp = {"version": 1, "op": "quiesce_drain", "ok": False,
                        "reason": "identity_mismatch" if isinstance(req, dict) else "bad_request",
                        "quiesced": False, "drained": False, **_identity(req)}
                conn.sendall((json.dumps(resp) + "\n").encode())
                return
            with self._drain_lock:
                ok, reason, extra = self.quiesce(float(req.get("timeout_sec", 30.0)))
            from .scanner_arb_history import history_health, quiesced
            resp = {"version": 1, "op": "quiesce_drain", "ok": bool(ok),
                    "reason": reason, "quiesced": quiesced(),
                    "drained": True if ok else False,
                    **_identity(req), **extra, "health": history_health()}
            conn.sendall((json.dumps(resp) + "\n").encode())
        except (OSError, ValueError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass


def target_identity(pid, invocation_id=None):
    """Identita CIEĽOVÉHO procesu (nie volajúceho CLI): pid + Linux starttime + invocation.
    Invocation z explicitného tvrdenia, inak z /proc/<pid>/environ; server ho vždy
    overí voči vlastnému env — zlá domnienka = identity_mismatch, fail-closed."""
    st = process_starttime(pid)
    inv = invocation_id
    if inv is None:
        try:
            with open(f"/proc/{pid}/environ", "rb") as f:
                for entry in f.read().split(b"\0"):
                    if entry.startswith(b"INVOCATION_ID="):
                        inv = entry.split(b"=", 1)[1].decode() or None
                        break
        except OSError:
            pass
    return {"pid": pid, "starttime": st, "invocation_id": inv}


def _client_peer_ok(conn, target_pid):
    """Linux: klient sám overí SO_PEERCRED servera == cieľ (pid + uid z /proc/<pid>)
    predtým, než echo odpovede považuje za dôkaz živého cieľového procesu."""
    import struct
    if not hasattr(socket, "SO_PEERCRED"):
        return True
    try:
        pid, uid, _gid = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        return pid == target_pid and uid == os.stat(f"/proc/{target_pid}").st_uid
    except (OSError, struct.error):
        return False


def request_quiesce(path, target_pid=None, timeout=30.0, invocation_id=None):
    """Klient handshake: pošle identitu CIEĽA (target_pid alebo vlastný pid) + nonce,
    čaká na ack. Na Linuxe najprv overí peer cred servera == cieľ."""
    target_pid = os.getpid() if target_pid is None else target_pid
    ident = target_identity(target_pid, invocation_id)
    nonce = secrets.token_hex(16)
    req = {"version": 1, "op": "quiesce_drain", **ident,
           "nonce": nonce, "timeout_sec": timeout}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(max(5.0, timeout + 5.0))
        s.connect(path)
        if not _client_peer_ok(s, target_pid):
            raise ConnectionError("control socket: peer cred servera nesedí s cieľom")
        s.sendall((json.dumps(req) + "\n").encode())
        raw = b""
        while b"\n" not in raw and len(raw) <= _MAX_RESP:
            chunk = s.recv(8192)
            if not chunk:
                break
            raw += chunk
    if not raw.strip():
        raise ConnectionError("control socket: žiadna odpoveď (EOF)")
    resp = json.loads(raw.splitlines()[0])
    if (resp.get("nonce") != nonce or resp.get("pid") != ident["pid"]
            or resp.get("starttime") != ident["starttime"]
            or resp.get("invocation_id") != ident["invocation_id"]):
        raise ConnectionError("control socket: odpoveď nesedí (nonce/identita cieľa)")
    return resp


if __name__ == "__main__":
    import sys
    path = os.environ.get("SUREBET_CONTROL_SOCKET", "")
    if not path:
        raise SystemExit("SUREBET_CONTROL_SOCKET nie je nastavený")
    argv = sys.argv[1:]
    def _opt(name):
        return next((a.split("=", 1)[1] for a in argv if a.startswith(name + "=")), None)
    target = _opt("--target-pid")
    positional = [a for a in argv if not a.startswith("--")]
    resp = request_quiesce(path, target_pid=int(target) if target else None,
                           timeout=float(positional[0]) if positional else 30.0,
                           invocation_id=_opt("--invocation-id"))
    print(json.dumps(resp, ensure_ascii=False))
    raise SystemExit(0 if resp.get("ok") is True and resp.get("drained") is True else 1)
