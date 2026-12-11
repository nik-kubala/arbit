"""Loopback rozhranie k privilegovanému brokeru PREMATCH (peer identita procesu)."""
from __future__ import annotations

import json
import socket

from ..server.collection_ops import MAX_REQUEST, MAX_RESPONSE


def register_collection_routes(routes, path: str, ops_view) -> None:
    route = "/api/collection"

    def request(payload, headers):
        wire = json.dumps({"data": payload}, ensure_ascii=False).encode() + b"\n"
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
                # Tipsport PREMATCH ingestuje cez CDP režim "prematch-cdp", ostatné cez "prematch".
                found = [modes.get(f'{row["bookmaker"]}/{mode}', {}) for mode in ("prematch", "prematch-cdp")]
                m = next((x for x in found if x.get("ingesting")), found[0])
                # last_batch = príjem dávky Inspectorom, collected_at = čas dávky u producenta,
                # market_confirmed_at = najnovšie potvrdenie ponúkaného trhu (jediný dôkaz čerstvých kurzov)
                row["health"] = {k: m[k] for k in ("ingesting", "state", "last_batch", "collected_at",
                                                   "market_confirmed_at", "age", "prematch", "eligible") if k in m}
                if row["running"] is None and m.get("ingesting") is True:
                    row["running"] = True
                rec, stop = row.get("recovery"), row.get("restriction")
                if rec and rec.get("last"):
                    at, confirmed = rec["last"].get("started") or 0, row["health"].get("market_confirmed_at")
                    # Zdravý až keď zdroj po obnove potvrdil trh (čas potvrdenia, nie príjmu dávky); nový STOP = zlyhanie.
                    if stop and (stop.get("since") or 0) >= at:
                        rec["verification"] = "failed"
                    elif (not stop and m.get("ingesting") is True and isinstance(confirmed, (int, float)) and confirmed > at
                          and row.get("grant") is not False):
                        rec["verification"] = "verified"
                    else:
                        rec["verification"] = "pending"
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
