"""One read-only authorization per AF_UNIX connection. No account data or caller SQL."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import socket
import struct
import time

from .pilot_contracts import PILOT_POLICY_V2, PilotConflictError
from .pilot_micro import PilotGrant, _ATTEMPT_ID, _canonical, _read_only


ENDPOINT = "unix:/run/surebet-phase-b-pilot-authorization.sock"
STORE = Path("/var/lib/surebet-server/inspector/pilot/pilot_state.sqlite3")
LISTENER_UID = 0  # systemd creates and listens on the socket before handing it to the reader
_TIMEOUT = 1.0
_REQUEST_MAX = 512
_REPLY_MAX = 65536


def _peer_uid(conn):
    creds = struct.Struct("iII")
    return creds.unpack(conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, creds.size))[1]


def _budget(conn, until):
    seconds = until - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    conn.settimeout(seconds)


def _receive(conn, until, limit):
    # EOF terminates the only message. No second object or duplicate JSON key.
    raw = bytearray()
    while True:
        _budget(conn, until)
        chunk = conn.recv(min(4096, limit + 1 - len(raw)))
        if not chunk:
            break
        raw.extend(chunk)
        if len(raw) > limit:
            raise ValueError
    data = json.loads(raw.decode("ascii"))
    if _canonical(data).encode("ascii") != raw:
        raise ValueError
    return data


def _reply(request, path, clock):
    if request == {"op": "available"}:
        # A pre-enable check must work with LIVE off. Return no config or grant.
        with closing(_read_only(path)) as db:
            rows = db.execute("SELECT pilot_policy,halted FROM pilot_config LIMIT 2").fetchall()
            db.execute("SELECT authorization,binding FROM pilot_finance_v2_reservations LIMIT 0")
        return b"true" if rows == [(PILOT_POLICY_V2, 0)] else b"false"
    if type(request) is not dict or set(request) != {"attempt_id", "phase"}:
        raise ValueError
    aid, phase = request["attempt_id"], request["phase"]
    if type(aid) is not str or not _ATTEMPT_ID.fullmatch(aid) or phase not in (None, "LEG1", "LEG2"):
        raise ValueError
    grant = PilotGrant.read_snapshot(path, aid, clock(), phase=phase)
    if not grant.issued_at <= clock() < grant.expires_at:
        raise ValueError
    return _canonical(dict(request, grant=grant.raw)).encode("ascii")


def serve_one(conn, path, allowed_uid, *, clock=time.time):
    """Only serve the configured exec UID and the current active reservation."""
    until = time.monotonic() + _TIMEOUT
    try:
        if _peer_uid(conn) != allowed_uid:
            return
        request = _receive(conn, until, _REQUEST_MAX)
        reply = _reply(request, path, clock)
        if len(reply) > _REPLY_MAX:
            raise ValueError
    except Exception:
        reply = b"null"
    try:
        _budget(conn, until)
        conn.sendall(reply)
    except OSError:
        pass


def _exchange(endpoint, request, until):
    try:
        raw = _canonical(request).encode("ascii")
        if len(raw) > _REQUEST_MAX:
            raise ValueError
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            _budget(conn, until)
            conn.connect(endpoint.removeprefix("unix:"))
            if _peer_uid(conn) != LISTENER_UID:
                raise ValueError
            _budget(conn, until)
            conn.sendall(raw)
            conn.shutdown(socket.SHUT_WR)
            return _receive(conn, until, _REPLY_MAX)
    except (ValueError, KeyError, TypeError, RecursionError, AttributeError, OSError):
        raise PilotConflictError("approval_invalid") from None


def available(endpoint):
    try:
        return _exchange(endpoint, {"op": "available"}, time.monotonic() + 0.35) is True
    except PilotConflictError:
        return False


def read_grant(endpoint, attempt_id, now, phase=None):
    """No caching or fallback. Recheck the returned document at the broker."""
    request = dict(attempt_id=attempt_id, phase=phase)
    until = time.monotonic() + _TIMEOUT
    try:
        reply = _exchange(endpoint, request, until)
        if type(reply) is not dict or type(reply.get("grant")) is not str:
            raise ValueError
        grant = PilotGrant(reply.pop("grant")).verify()
        if (reply != request or grant.attempt_id != attempt_id or not grant.issued_at <= now < grant.expires_at
                or time.monotonic() >= until):
            raise ValueError
        return grant
    except (ValueError, KeyError, TypeError, RecursionError, AttributeError, OSError):
        raise PilotConflictError("approval_invalid") from None


def main():
    import pwd
    if os.environ.get("LISTEN_PID") != str(os.getpid()) or os.environ.get("LISTEN_FDS") != "1":
        raise SystemExit(1)
    uid = pwd.getpwnam("surebet-exec").pw_uid
    with socket.socket(fileno=3) as listener:
        if (listener.family != socket.AF_UNIX or listener.type != socket.SOCK_STREAM
                or listener.getsockname() != ENDPOINT.removeprefix("unix:")
                or not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)):
            raise SystemExit(1)
        listener.settimeout(30)
        while True:
            try:
                conn, _ = listener.accept()
            except TimeoutError:
                return
            with conn:
                serve_one(conn, STORE, uid)


if __name__ == "__main__":
    main()
