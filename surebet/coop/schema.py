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


def validate(op, body):
    require(type(body) is dict and registered(body.get("book")))
    if op == "lease":
        fields(body, "book", "instance", "status", "lag_ms", "ceiling")
        require(body["status"] in ("ready", "offline", "stop") and identifier(body["instance"]))
        require(type(body["lag_ms"]) is int and 0 <= body["lag_ms"] <= 3_600_000)
        require(number(body["ceiling"]) and .05 <= body["ceiling"] <= 100)
    elif op == "permit":
        fields(body, "book", "fence")
        require(identifier(body["fence"]))
    elif op in ("withdraw", "ingest"):
        fields(body, "book", "fence", "seq", *(("fixtures",) if op == "withdraw" else ("ticket", "rows")))
        require(identifier(body["fence"]) and type(body["seq"]) is int and 0 < body["seq"] < 2**53)
        if op == "withdraw":
            keys = body["fixtures"]
            require(type(keys) is list and 1 <= len(keys) <= 64 and all(map(identifier, keys)))
            require(len(set(keys)) == len(keys))
            return
        require(body["ticket"] is None or identifier(body["ticket"]))
        require(type(body["rows"]) is list and 1 <= len(body["rows"]) <= 64)
        for row in body["rows"]:
            check_row(row)
    else:
        raise ValueError("invalid")
