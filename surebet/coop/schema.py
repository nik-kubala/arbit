"""Closed wire types. No arbitrary labels, native payloads or error strings."""
import re

from ..ingestion.registry import infos

ID = re.compile("[0-9a-f]{32}")
MAX_PAUSE = 86400
SHA = re.compile("[0-9a-f]{64}")


def require(condition):
    if not condition:
        raise ValueError("invalid")


def fields(obj, *keys):
    require(type(obj) is dict and obj.keys() == set(keys))


def number(value):
    return type(value) in (float, int) and -1e15 < value < 1e15


def identifier(value):
    return type(value) is str and ID.fullmatch(value) is not None


def digest(value):
    return type(value) is str and SHA.fullmatch(value) is not None


def registered(book):
    return (type(book) is str and book not in ("chance", "monacobet") and
            book in infos() and infos()[book].prematch)


def check_pause(body):
    fields(body, "book", "seconds")
    require(registered(body["book"]) and number(body["seconds"]) and 0 < body["seconds"] <= MAX_PAUSE)


def native(book):
    return registered(book) and infos()[book].collector_mode == "native"


def check_row(row):
    fields(row, "fixture", "market", "start", "at", "ttl", "open", "cells")
    require(identifier(row["fixture"]) and identifier(row["market"]))
    require(number(row["start"]) and number(row["at"]) and 0 < row["at"] < row["start"])
    require(number(row["ttl"]) and 0 < row["ttl"] <= 300)
    cells = row["cells"]
    require(type(cells) is list and len(cells) <= 64 and bool(cells) is row["open"])
    seen = set()
    for cell in cells:
        fields(cell, "id", "price", "at")
        require(identifier(cell["id"]) and cell["id"] not in seen)
        require(number(cell["price"]) and 1 < cell["price"] <= 1e6)
        require(number(cell["at"]) and 0 < cell["at"] < row["start"])
        seen.add(cell["id"])


def check_ticket(ticket):
    fields(ticket, "id", "fixture", "market", "selections", "deadline")
    require(all(identifier(ticket[k]) for k in ("id", "fixture", "market")))
    ids = ticket["selections"]
    require(type(ids) is list and 1 <= len(ids) <= 64 and all(map(identifier, ids)))
    require(len(set(ids)) == len(ids) and number(ticket["deadline"]))


def check_change(change):
    if "fixtures" in change:
        fields(change, "seq", "fixtures")
        keys = change["fixtures"]
        require(type(keys) is list and 1 <= len(keys) <= 64 and all(map(identifier, keys)))
        require(len(set(keys)) == len(keys))
    else:
        fields(change, "seq", "ticket", "rows")
        require(change["ticket"] is None or identifier(change["ticket"]))
        require(type(change["rows"]) is list and 1 <= len(change["rows"]) <= 64)
        for row in change["rows"]:
            check_row(row)
    require(type(change["seq"]) is int and 0 < change["seq"] < 2**53)


def check_hello(body, *, reply=False):
    fields(body, "challenge", "states", "session" if reply else "instance")
    if reply:
        require(identifier(body["challenge"]) or body["challenge"] is None and body["session"] is None)
        require(body["session"] is None or identifier(body["session"]))
    else:
        require(identifier(body["instance"]))
        require(body["challenge"] is None or identifier(body["challenge"]))
    states = body["states"]
    require(type(states) is dict and 1 <= len(states) <= 16)
    for book, row in states.items():
        require(registered(book))
        require(type(row) is dict)
        fields(row, "status", "limit", *(() if reply else ("seed",)), *(("pause",) if "pause" in row else ()))
        if "pause" in row:
            require(number(row["pause"]) and 0 < row["pause"] <= MAX_PAUSE)
        require(row["status"] in ("ready", "offline", "hold", "stop"))
        require(number(row["limit"]) and .05 <= row["limit"] <= 100)
        require(reply or type(row["seed"]) is bool)


def _purpose(body):
    require((body["purpose"] == "collect" and body["ticket"] is None)
            or (body["purpose"] == "verify" and identifier(body["ticket"])))


_TIMES = ("admitted_at", "started_at", "finished_at")
_BIND = ("obs_hash", "cov_hash", "read_epoch", "read_seq", "delivery_mode")


def _binding(body):
    require(digest(body["obs_hash"]) and digest(body["cov_hash"]) and identifier(body["read_epoch"]))
    require(type(body["read_seq"]) is int and 0 < body["read_seq"] < 2**53)
    require(body["delivery_mode"] in ("applied", "preapplied_empty_delta"))


def _coverage(fx, purpose):
    fields(fx, "fixture", "source_complete", "projected_scope", "markets")
    require(identifier(fx["fixture"]) and type(fx["source_complete"]) is bool)
    require(fx["projected_scope"] in ("target_only", "full_fixture"))
    require(purpose != "verify" or fx["projected_scope"] == "target_only")
    markets = fx["markets"]
    require(type(markets) is list and len(markets) <= 64)
    require(markets or (fx["source_complete"] and fx["projected_scope"] == "full_fixture"))
    for market in markets:
        fields(market, "market", "prior_market", "state", "at", "provenance", "cells")
        require(identifier(market["market"]) and
                (market["prior_market"] is None or identifier(market["prior_market"])))
        require(market["state"] in ("full", "partial", "retained", "closed", "absent"))
        require(market["provenance"] in ("market", "tipos_full", "selection", "none"))
        require(market["at"] is None if market["state"] in ("retained", "absent") else number(market["at"]))
        require(type(market["cells"]) is list and len(market["cells"]) <= 64)
        for cell in market["cells"]:
            fields(cell, "id", "prior_id", "state", "at", "provenance", "offer_hash")
            require(identifier(cell["id"]) and cell["state"] in ("open", "suspended", "unavailable", "removed"))
            require(cell["provenance"] in ("market", "tipos_full", "selection", "none"))
            require(number(cell["at"]) if cell["state"] == "open" else cell["at"] is None)
            if cell["state"] == "removed":
                require(identifier(cell["prior_id"]) and cell["offer_hash"] is None)
            else:
                require(cell["prior_id"] is None and digest(cell["offer_hash"]))


def _proof(proof):
    fields(proof, "grant_id", "purpose", "ticket", "payload_hash", *_TIMES, *_BIND, "projection_hash", "fixtures")
    _purpose(proof)
    _binding(proof)
    require(identifier(proof["grant_id"]) and digest(proof["payload_hash"]) and digest(proof["projection_hash"]))
    require(all(number(proof[k]) for k in _TIMES))
    require(type(proof["fixtures"]) is list and 1 <= len(proof["fixtures"]) <= 64)
    for fx in proof["fixtures"]:
        _coverage(fx, proof["purpose"])


def _native_request(op, body):
    common = ("book", "instance", "fence")
    require(identifier(body.get("instance")) and identifier(body.get("fence")))
    if op == "permit":
        fields(body, *common, "purpose", "ticket")
        _purpose(body)
    elif op == "valid":
        if body.get("grant_id") is None:
            fields(body, *common, "grant_id", "outcome")
            require(body["outcome"] is None)
        else:
            fields(body, *common, "grant_id", *_TIMES, "outcome", "payload_hash")
            require(identifier(body["grant_id"]) and all(number(body[k]) for k in _TIMES))
            require((body["outcome"] == "ok" and digest(body["payload_hash"])) or
                    (body["outcome"] == "not_found" and body["payload_hash"] is None))
    elif op == "bind":
        fields(body, *common, "grant_id", *_BIND)
        require(identifier(body["grant_id"]))
        _binding(body)
    else:
        fields(body, *common, "seq", "rows", "proof")
        require(type(body["seq"]) is int and 0 < body["seq"] < 2**53)
        require(type(body["rows"]) is list and len(body["rows"]) <= 64)
        for row in body["rows"]:
            check_row(row)
        if body["proof"] is not None:
            _proof(body["proof"])


def validate(op, body, *, local=False):
    require(type(body) is dict and registered(body.get("book")))
    is_native = native(body["book"])
    if is_native and op in ("permit", "valid", "bind", "ingest"):
        # Only the original in-process interface has instance-less calls.
        # Neither Channel nor a negotiated lease may use those shapes.
        if not local or "instance" in body or op == "bind":
            return _native_request(op, body)
    if op == "lease":
        require(local or not is_native or "handled" in body)
        fields(body, "book", "instance", "status", "lag_ms", "ceiling", *(("handled",) if "handled" in body else ()))
        require(body.get("handled") is None or identifier(body["handled"]))
        require(body["status"] in ("ready", "offline", "hold", "stop") and identifier(body["instance"]))
        require(type(body["lag_ms"]) is int and 0 <= body["lag_ms"] <= 3_600_000)
        require(number(body["ceiling"]) and .05 <= body["ceiling"] <= 100)
    elif op in ("permit", "valid"):
        fields(body, "book", "fence")
        require(identifier(body["fence"]))
    elif op == "pull":
        fields(body, "book", "fence", "after")
        require(body["fence"] is None or identifier(body["fence"]))
        require(type(body["after"]) is int and 0 <= body["after"] < 2**53)
    elif op == "verify":
        fields(body, "book", "fence", "ticket")
        require(identifier(body["fence"]))
        check_ticket(body["ticket"])
    elif op in ("withdraw", "ingest"):
        fields(body, "book", "fence", "seq", *(("fixtures",) if op == "withdraw" else ("ticket", "rows")))
        require(identifier(body["fence"]))
        check_change({k: v for k, v in body.items() if k not in ("book", "fence")})
    else:
        raise ValueError("invalid")
