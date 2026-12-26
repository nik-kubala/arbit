"""Authenticated one-shot RPC. Encryption and peer routing belong to the VPN."""
from __future__ import annotations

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

from .authority import PRIMARY, SEND_WINDOW
from .schema import fields, identifier, number, registered, require, validate

MAX_FRAME = 128 * 1024
NETWORKS = tuple(map(ipaddress.ip_network, ("100.64.0.0/10", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def overlay(local, peer):
    a, b = ipaddress.IPv4Address(local), ipaddress.IPv4Address(peer)
    require(type(local) is str and type(peer) is str and a != b and
            any(a in net and b in net for net in NETWORKS))


def _tunnel(interface):
    pattern = {"darwin": r"utun[0-9]+", "linux": r"(?:tailscale|wg)[0-9]+"}.get(sys.platform)
    require(pattern and type(interface) is str and re.fullmatch(pattern, interface))
    return socket.if_nametoindex(interface)


def _pin(sock, interface):
    index = _tunnel(interface)
    if sys.platform == "darwin":
        # Darwin netinet/in.h IP_BOUND_IF is not exported by all Python versions.
        sock.setsockopt(socket.IPPROTO_IP, getattr(socket, "IP_BOUND_IF", 25), index)
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode("ascii") + b"\0")


def _unique(items):
    d = dict(items)
    require(len(d) == len(items))
    return d


def _response(op, body):
    if op != "lease":
        fields(body, "ok")
        require(type(body["ok"]) is bool)
    elif body.get("fence") is None:
        fields(body, "fence")
    else:
        extra = ["verify"] if "verify" in body else []
        fields(body, "fence", "since", "until", "seq", *extra)
        require(identifier(body["fence"]) and type(body["seq"]) is int and body["seq"] >= 0)
        require(number(body["since"]) and number(body["until"]) and body["since"] < body["until"])
        if extra:
            ticket = body["verify"]
            fields(ticket, "id", "fixture", "market", "selections", "deadline")
            require(all(identifier(ticket[k]) for k in ("id", "fixture", "market")))
            ids = ticket["selections"]
            require(type(ids) is list and 1 <= len(ids) <= 64 and all(map(identifier, ids)))
            require(number(ticket["deadline"]))


class Channel:
    """Only Mac mini is a remote principal; the backstop calls the authority locally."""
    def __init__(self, key: bytes, clock=time.time):
        require(type(key) is bytes and len(key) == 32)
        self._key, self._clock = key, clock
        self._seen = OrderedDict()
        self._lock = threading.Lock()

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

    def request(self, op, body):
        validate(op, body)
        return self._pack(b"coop/1/request", {"op": op, "body": body, "at": self._clock(),
                                              "nonce": secrets.token_hex(16)})

    def receive(self, data, authority):
        msg = self._open(b"coop/1/request", data)
        fields(msg, "op", "body", "at", "nonce")
        nonce = msg["nonce"]
        require(identifier(nonce) and number(msg["at"]))
        with self._lock:
            now = self._clock()
            require(abs(now - msg["at"]) <= .5)
            while self._seen and next(iter(self._seen.values())) < now - 2:
                self._seen.popitem(last=False)
            require(nonce not in self._seen and len(self._seen) < 8192)
            self._seen[nonce] = now
        result = authority.call(PRIMARY, msg["op"], msg["body"])
        _response(msg["op"], result)
        return self._pack(b"coop/1/reply" + hashlib.sha256(data).digest(), result)

    def reply(self, request, data):
        result = self._open(b"coop/1/reply" + hashlib.sha256(request).digest(), data)
        _response(self._open(b"coop/1/request", request)["op"], result)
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
    _tunnel(interface)

    def call(op, body):
        raw = channel.request(op, body)
        with socket.socket() as sock:
            sock.settimeout(.3)
            _pin(sock, interface)
            sock.bind((local, 0))
            sock.connect((peer, port))
            return channel.reply(raw, exchange(sock, raw))

    return call


def server(address, handler, *, peer=None, interface=None):
    """One bounded pool per listener. Reject unknown peers before starting a thread."""
    base = socketserver.UnixStreamServer if peer is None else socketserver.TCPServer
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


def local_permit(path, book):
    if not path.startswith("/") or not registered(book):
        return False
    deadline = time.monotonic() + SEND_WINDOW
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(SEND_WINDOW)
            sock.connect(path)
            sock.sendall(f"permit {book}\n".encode("ascii"))
            if _read(sock, 3, deadline) != b"ok\n":
                return False
            sock.settimeout(max(0., deadline - time.monotonic()))
            return not sock.recv(1) and time.monotonic() < deadline
    except (ValueError, OSError):
        return False
