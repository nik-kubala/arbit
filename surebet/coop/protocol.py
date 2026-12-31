"""Authenticated one-shot RPC. Encryption and peer routing belong to the VPN."""
from __future__ import annotations

import errno
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import socket
import socketserver
import struct
import sys
import threading
import time
from collections import OrderedDict

from ..ingestion.transport.http import PaidResponse, PaidStart
from .authority import BACKSTOP, PRIMARY, SEND_WINDOW
from .markets import bounds, translate
from .schema import (check_change, check_hello, check_pause, check_ticket, fields, identifier, native, number, registered,
                     require, validate)

MAX_FRAME = 128 * 1024
REQUEST = b"coop/3/request"
REPLY = b"coop/3/reply"
PAIR_REVISION = 4  # native v3 grants and failover fencing must be negotiated together
NETWORKS = tuple(map(ipaddress.ip_network, ("100.64.0.0/10", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def overlay(local, peer):
    a, b = ipaddress.IPv4Address(local), ipaddress.IPv4Address(peer)
    require(type(local) is str and type(peer) is str and a != b and
            any(a in net and b in net for net in NETWORKS))


def check_interface(interface):
    pattern = {"darwin": r"utun[0-9]+", "linux": r"(?:tailscale|wg)[0-9]+"}.get(sys.platform)
    require(pattern and type(interface) is str and re.fullmatch(pattern, interface))


def _tunnel(interface):
    check_interface(interface)
    index = socket.if_nametoindex(interface)
    require(index > 0)  # IP_BOUND_IF=0 would remove the binding.
    return index


def _darwin_tunnel(sock, local):
    """Resolve a renumbered utun by its exact configured IPv4, never by route."""
    import fcntl
    owners = []
    for index, name in socket.if_nameindex():
        if not re.fullmatch(r"utun[0-9]+", name):
            continue
        try:
            # Darwin SIOCGIFADDR: _IOWR('i', 33, struct ifreq), sockaddr_in
            # follows the 16-byte name. An IPv6-only utun has no IPv4.
            result = fcntl.ioctl(sock.fileno(), 0xc0206921, struct.pack("16s16x", name.encode("ascii")))
        except OSError as exc:
            if exc.errno == errno.EADDRNOTAVAIL:
                continue
            raise
        require(len(result) == 32 and result[17] == socket.AF_INET)
        if result[20:24] == socket.inet_aton(local):
            owners.append((name, index))
    require(len(owners) == 1)
    return owners[0]


def _pin(sock, interface):
    index = _tunnel(interface)
    if sys.platform == "darwin":
        # Darwin netinet/in.h IP_BOUND_IF is not exported by all Python versions.
        sock.setsockopt(socket.IPPROTO_IP, getattr(socket, "IP_BOUND_IF", 25), index)
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode("ascii") + b"\0")
    return index


def _unique(items):
    d = dict(items)
    require(len(d) == len(items))
    return d


def _response(op, book, body):
    require(type(body) is dict)
    if op == "hello":
        check_hello(body, reply=True)
    elif op == "permit" and native(book):
        fields(body, "ok", "grant_id", "granted_at")
        require(type(body["ok"]) is bool)
        if body["ok"]:
            require(identifier(body["grant_id"]) and number(body["granted_at"]))
        else:
            require(body["grant_id"] is None and body["granted_at"] is None)
    elif op not in ("lease", "pull"):
        fields(body, "ok")
        require(type(body["ok"]) is bool)
    elif body.get("fence") is None:
        fields(body, "fence")
    else:
        extra = ["changes", "owner"] if op == "pull" else ["verify"] if native(book) or "verify" in body else []
        fields(body, "fence", "since", "until", "seq", *extra)
        require(identifier(body["fence"]) and type(body["seq"]) is int and 0 <= body["seq"] < 2**53)
        require(number(body["since"]) and number(body["until"]))
        require(body["since"] < body["until"] + (.5 if op == "pull" else 0))
        if op == "pull":
            require(body["owner"] in (PRIMARY, BACKSTOP))
            changes = body["changes"]
            require(type(changes) is list and len(changes) <= 128)
            for offset, change in enumerate(reversed(changes)):
                require(type(change) is dict)
                check_change(change)
                require(change["seq"] == body["seq"] - offset)
        elif extra and (body["verify"] is not None or not native(book)):
            check_ticket(body["verify"])


class Channel:
    """Only Mac mini is a remote principal; the backstop calls the authority locally."""
    def __init__(self, key: bytes, clock=time.time, *, failover=False):
        require(type(key) is bytes and len(key) == 32)
        require(type(failover) is bool)
        self.failover = failover
        self._key, self._clock = key, clock
        self._seen = OrderedDict()
        self._lock = threading.Lock()
        self._anchors = {}
        self._pulls = {}

    def _pack(self, context, obj):
        raw = json.dumps(obj, separators=(",", ":"), allow_nan=False).encode()
        require(len(raw) + 32 <= MAX_FRAME)
        return hmac.digest(self._key, context + raw, "sha256") + raw

    def _open(self, context, data):
        require(32 < len(data) <= MAX_FRAME)
        require(hmac.compare_digest(data[:32], hmac.digest(self._key, context + data[32:], "sha256")))
        body = json.loads(data[32:].decode("utf8"), object_pairs_hook=_unique)
        require(type(body) is dict)
        return body

    def _validate(self, op, body, session):
        if self.failover and op == "hello":
            require(session is None)
            check_hello(body)
        else:
            require(identifier(session) if self.failover else session is None)
            if self.failover and op == "pause":
                check_pause(body)
            else:
                validate(op, body)

    def request(self, op, body, *, session=None):
        self._validate(op, body, session)
        msg = {"op": op, "body": body, "at": self._clock(), "nonce": secrets.token_hex(16)}
        if self.failover:
            msg["session"] = session
            msg["revision"] = PAIR_REVISION
        if op == "ingest" and not native(body["book"]):
            with self._lock:
                fence, anchor, offset = self._anchors.get(body["book"], (None, None, None))
            require(fence == body["fence"])
            msg["anchor"] = anchor
            if self.failover:
                msg["offset"] = offset
        elif op == "verify":
            with self._lock:
                fence, offset = self._pulls.get(body["book"], (None, None))
            require(fence == body["fence"])
            msg["body"] = dict(body, ticket=dict(body["ticket"], deadline=body["ticket"]["deadline"] + offset))
        return self._pack(REQUEST, msg)

    def receive(self, data, authority):
        msg = self._open(REQUEST, data)
        body = msg.get("body")
        require(type(body) is dict)
        book = body.get("book")
        anchored = msg.get("op") == "ingest" and not native(book)
        evidence = ("anchor", "offset") if self.failover else ("anchor",)
        fields(msg, "op", "body", "at", "nonce", *(evidence if anchored else ()),
               *(("session", "revision") if self.failover else ()))
        if self.failover:
            require(type(msg["revision"]) is int and msg["revision"] == PAIR_REVISION)
        self._validate(msg["op"], msg["body"], msg.get("session"))
        nonce = msg["nonce"]
        require(identifier(nonce) and number(msg["at"]))
        with self._lock:
            now = self._clock()
            require(abs(now - msg["at"]) <= .5)
            while self._seen and next(iter(self._seen.values())) < now - 2:
                self._seen.popitem(last=False)
            require(nonce not in self._seen and len(self._seen) < 8192)
            self._seen[nonce] = now
        opts = {"session": msg["session"]} if self.failover else {}
        if anchored:
            require(number(msg["anchor"]) and all(bounds(r)[1] <= msg["at"] for r in msg["body"]["rows"]))
            opts["peer_anchor"] = msg["anchor"]
            if self.failover:
                require(number(msg["offset"]) and abs(msg["offset"]) <= .5)
                opts["peer_offset"] = msg["offset"]
        elif native(book):
            # Only the authenticated envelope supplies the peer's send time.
            opts["peer_sent"] = msg["at"]
        result = authority.call(PRIMARY, msg["op"], body, **opts)
        _response(msg["op"], book, result)
        granted = msg["op"] == "permit" and native(book) and result["ok"]
        at = result["granted_at"] if granted else self._clock()
        return self._pack(REPLY + hashlib.sha256(data).digest(), {"body": result, "at": at})

    def reply(self, request, data):
        msg = self._open(REQUEST, request)
        reply = self._open(REPLY + hashlib.sha256(request).digest(), data)
        fields(reply, "at", "body")
        op, book, result = msg["op"], msg["body"].get("book"), reply["body"]
        _response(op, book, result)
        sent, remote, now = msg["at"], reply["at"], self._clock()
        require(number(remote) and 0 <= now - sent <= .5 and abs(now - remote) <= .5 and abs(sent - remote) <= .5)
        if op == "hello":
            return result
        if op == "permit" and result["ok"] and native(book):
            require(result["granted_at"] == remote and now < sent + SEND_WINDOW)
        elif (op == "permit" and result["ok"]) or (op == "lease" and result["fence"]):
            fence = msg["body"]["fence"] if op == "permit" else result["fence"]
            with self._lock:
                prior, anchor, offset = self._anchors.get(book, (None, None, None))
                # The signed response predates receipt. Keep the largest
                # observed upper bound on the Mac's lead for this lease.
                if prior == fence:
                    self._anchors[book] = fence, anchor, max(offset, now - remote)
                elif op == "permit":
                    self._anchors[book] = fence, now, now - remote
        if op in ("pull", "lease") and result["fence"]:
            # Server's signed reply was emitted between our send and receive.
            # Use the earlier bound for expiry, the later for a lease start.
            result["until"] = sent + (result["until"] - remote)
            if op == "lease":
                result["since"] = now + (result["since"] - remote)
                if ticket := result.get("verify"):
                    ticket["deadline"] = sent + (ticket["deadline"] - remote)
            else:
                if result["owner"] == BACKSTOP:
                    result["since"] = sent + (result["since"] - remote)
                    for change in result["changes"]:
                        if "rows" in change:
                            require(all(bounds(r)[1] <= remote for r in change["rows"]))
                            change["rows"] = [translate(r, remote, sent) for r in change["rows"]]
                with self._lock:
                    self._pulls[book] = result["fence"], remote - now
            require(result["since"] < result["until"])
        return result


def _read(sock, size, deadline):
    buf = bytearray()
    while len(buf) < size:
        sock.settimeout(max(0., deadline - time.monotonic()))
        part = sock.recv(size - len(buf))
        require(part)
        buf.extend(part)
    return bytes(buf)


def _frame(sock, deadline):
    size, = struct.unpack("!I", _read(sock, 4, deadline))
    require(32 < size <= MAX_FRAME)
    return _read(sock, size, deadline)


def _send(sock, data, deadline):
    sock.settimeout(max(0., deadline - time.monotonic()))
    sock.sendall(struct.pack("!I", len(data)) + data)


def exchange(sock, raw):
    deadline = time.monotonic() + .5
    _send(sock, raw, deadline)
    return _frame(sock, deadline)


def handle(sock, channel, authority):
    deadline = time.monotonic() + .5
    result = channel.receive(_frame(sock, deadline), authority)
    _send(sock, result, deadline)


def client(local, peer, port, channel, *, interface=None):
    overlay(local, peer)
    if not channel.failover:
        _tunnel(interface)
    else:
        check_interface(interface)

    def call(op, body, **kwargs):
        raw = channel.request(op, body, **kwargs)
        with socket.socket() as sock:
            sock.settimeout(.3)
            rebind = channel.failover and sys.platform == "darwin"
            if rebind:
                name, index = _darwin_tunnel(sock, local)
                require(_pin(sock, name) == index)
            else:
                _pin(sock, interface)
            sock.bind((local, 0))
            if rebind:
                require(_tunnel(name) == index)
            sock.connect((peer, port))
            return channel.reply(raw, exchange(sock, raw))

    return call


class _TCPServer(socketserver.TCPServer):
    # Allow restart with closed connections in TIME_WAIT. Never share a
    # live listening port or change the address/interface checks.
    allow_reuse_address = True
    allow_reuse_port = False


def server(address, handler, *, peer=None, interface=None):
    """One bounded pool per listener. Reject unknown peers before starting a thread."""
    base = socketserver.UnixStreamServer if peer is None else _TCPServer
    if peer is not None:
        overlay(address[0], peer)
    slots = threading.BoundedSemaphore(16)

    class Server(socketserver.ThreadingMixIn, base):
        daemon_threads = True
        request_queue_size = 16

        def server_bind(self):
            if peer is not None:
                _pin(self.socket, interface)
            super().server_bind()

        def verify_request(self, request, client_address):
            return (peer is None or client_address[0] == peer) and slots.acquire(False)

        def finish_request(self, request, client_address):
            try:
                handler(request)
            finally:
                slots.release()

        def handle_error(self, request, client_address):
            pass  # close without echoing details, incoming bytes or peer identity

    return Server(address, None)


def serve_peer(stop, address, handler, *, peer, interface):
    """Re-enter on tunnel recreation. Never fall back to an unpinned socket."""
    index = _tunnel(interface)
    with server(address, handler, peer=peer, interface=interface) as srv:
        srv.timeout = .5
        while not stop.is_set() and _tunnel(interface) == index:
            srv.handle_request()


def socket_time(value):
    require(re.fullmatch(r"[0-9]{1,15}(?:\.[0-9]{1,17})?", value))
    stamp = float(value)
    require(number(stamp) and stamp > 0)
    return stamp


def _command(book, op, fence, ticket, paid):
    require(registered(book) and op in ("permit", "begin", "valid", "ready"))
    require(identifier(fence) if op == "valid" else fence is None)
    if not native(book):
        require(ticket is None and paid is None)
        return f"{op} {book}" + (" " + fence if fence else "")
    if op == "begin":
        require(paid is None and (ticket is None or identifier(ticket)))
        return f"v3 begin {book} {ticket or '-'}"
    require(ticket is None)
    if op == "ready":
        require(paid is None)
        return f"v3 ready {book}"
    require(op == "valid" and isinstance(paid, PaidResponse) and isinstance(paid.start, PaidStart))
    start = paid.start
    require((start.book, start.fence) == (book, fence))
    validate("valid", dict(book=book, instance=start.instance, fence=fence, grant_id=start.id,
                           admitted_at=start.at, started_at=paid.started_at, finished_at=paid.finished_at,
                           outcome=paid.outcome, payload_hash=paid.payload_hash))
    return (f"v3 valid {book} {fence} {start.id} {start.at} {paid.started_at} {paid.finished_at} "
            f"{paid.outcome} {paid.payload_hash or '-'}")


def _start_reply(reply, book, ticket):
    require(reply.endswith(b"\n"))
    version, ok, gid, node, instance, fence, granted, admitted = reply[:-1].decode("ascii").split(" ")
    require((version, ok) == ("v3", "ok") and node in (PRIMARY, BACKSTOP))
    require(identifier(gid) and identifier(instance) and identifier(fence))
    granted, admitted = socket_time(granted), socket_time(admitted)
    require(abs(admitted - granted) <= .5)
    if node == BACKSTOP:
        require(0 <= admitted - granted < SEND_WINDOW)
    return PaidStart(gid, book, node, instance, fence, "verify" if ticket else "collect", ticket, admitted, granted)


def local_permit(path, book, *, op="permit", fence=None, ticket=None, paid=None):
    """One bounded exchange. A native command never retries with the old grammar."""
    deadline = time.monotonic() + SEND_WINDOW
    try:
        require(type(path) is str and path.startswith("/"))
        command = _command(book, op, fence, ticket, paid)
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(SEND_WINDOW)
            sock.connect(path)
            require(time.monotonic() < deadline)
            sock.sendall((command + "\n").encode("ascii"))
            reply = b""
            while len(reply) < 256:
                sock.settimeout(max(0., deadline - time.monotonic()))
                part = sock.recv(256 - len(reply))
                if not part:
                    break
                reply += part
            require(len(reply) < 256 and time.monotonic() < deadline)
            if native(book):
                return _start_reply(reply, book, ticket) if op == "begin" else reply == b"v3 ok\n"
            if op == "begin":
                return reply[:-1].decode("ascii") if re.fullmatch(rb"[0-9a-f]{32}\n", reply) else False
            return reply == b"ok\n"
    except (ValueError, OSError):
        return False
