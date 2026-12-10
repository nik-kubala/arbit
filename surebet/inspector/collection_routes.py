"""Autentifikované loopback rozhranie k privilegovanému brokeru PREMATCH."""
from __future__ import annotations

import json
import re
import socket

from ..server.collection_ops import MAX_REQUEST, MAX_RESPONSE


def register_collection_routes(routes, path: str, ops_view) -> None:
    route = "/api/collection"

    def request(payload, headers):
        auth = headers.get_all("Authorization", [])
        if len(auth) != 1 or not re.fullmatch(r"Bearer [A-Za-z0-9_-]{32,128}", auth[0]):
            return 401, {"message": "Zadaj operátorský kľúč."}
        wire = json.dumps({"token": auth[0][7:], "data": payload}, ensure_ascii=False).encode() + b"\n"
        if len(wire) > MAX_REQUEST:
            return 413, {"message": "Požiadavka je príliš veľká."}
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(2)
                client.connect(path)
                client.sendall(wire)
                # Po odoslaní príkazu žiadne automatické opakovanie – mohol byť vykonaný.
                client.settimeout(147 if payload else 8)
                with client.makefile("rb") as reader:
                    reply = reader.readline(MAX_RESPONSE + 1)
            if len(reply) > MAX_RESPONSE or not reply.endswith(b"\n"):
                raise ValueError("Neúplná odpoveď brokera")
            code, data = json.loads(reply)
            return code, data
        except (OSError, ValueError):
            return 503, {"message": "Výsledok nie je potvrdený. Obnov stav; príkaz neopakuj naslepo."}

    def get(q, headers):
        if q:
            return 400, {"message": "Táto cesta nemá parametre."}
        code, data = request({}, headers)
        if code == 200:
            ops = ops_view()
            modes = ops.get("modes", {})
            for row in data["sources"].values():
                m = modes.get(row["bookmaker"] + "/prematch", {})
                row["health"] = {k: m[k] for k in ("ingesting", "state", "last_batch", "age", "prematch", "eligible") if k in m}
                if row["running"] is None and m.get("ingesting") is True:
                    row["running"] = True
        return code, data

    def preflight(q, headers):
        host = headers.get("Host", "")
        if (headers.get_all("Origin") not in (["http://" + host], ["https://" + host]) or
                headers.get_all("X-Surebet-Operator") != ["1"]):
            return 403, {"message": "Akciu možno odoslať iba z prihláseného panelu."}
        if (q or headers.get_content_type() != "application/json" or
                headers.get("Transfer-Encoding") is not None or len(headers.get_all("Content-Length", [])) != 1):
            return 400, {"message": "Neplatná požiadavka."}
        return None

    def post(payload, q, headers):
        if not isinstance(payload, dict) or not payload:
            return 400, {"message": "Chýba potvrdená akcia."}
        return request(payload, headers)

    routes.add_get(route, get)
    routes.add_post(route, post, max_bytes=2048, preflight=preflight)
