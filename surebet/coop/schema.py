"""Closed wire types. No arbitrary labels, native payloads or error strings."""
import re

from ..ingestion.registry import infos

ID = re.compile("[0-9a-f]{32}")


def require(condition):
    if not condition:
        raise ValueError("invalid")


def fields(obj, *keys):
    require(type(obj) is dict and obj.keys() == set(keys))


def number(value):
    return type(value) in (float, int) and -1e15 < value < 1e15


def identifier(value):
    return type(value) is str and ID.fullmatch(value) is not None


def registered(book):
    return (type(book) is str and book not in ("chance", "monacobet") and
            book in infos() and infos()[book].prematch)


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


def validate(op, body):
    require(type(body) is dict and registered(body.get("book")))
    if op == "lease":
        fields(body, "book", "instance", "status", "lag_ms", "ceiling", *(("handled",) if "handled" in body else ()))
        require("handled" not in body or identifier(body["handled"]))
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
