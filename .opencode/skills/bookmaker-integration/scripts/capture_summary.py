#!/usr/bin/env python3
"""Inventory of a network capture: endpoints, WebSocket protocols, pagination hints, secrets.

    python .opencode/skills/bookmaker-integration/scripts/capture_summary.py capture.har [more files…] [--strict]

Accepts Chrome/Firefox HAR (.har), JSON (.json) and JSON Lines (.jsonl, one frame/message per line).
Prints names and counts only – never header, cookie or token VALUES. `--strict` exits 1 when anything that
looks like a credential is present (use before copying a capture into fixtures/).

The summary is a starting point for investigation, not proof: an endpoint absent from the capture may
still exist, and a frame classified here still has to be read.
"""
from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

SECRET_HEADERS = re.compile(r"^(cookie|set-cookie|authorization|proxy-authorization|x-.*(token|auth|session|csrf|key).*)$", re.I)
SECRET_PARAMS = re.compile(r"(token|sid$|session|auth|signature|sig$|apikey|api_key|password|secret|jwt)", re.I)
JWT = re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.")
PAGING = re.compile(r"^(page|pagesize|page_size|offset|limit|cursor|skip|take|from|size|start|count|after|before)$", re.I)
ID_SEGMENT = re.compile(r"^(\d+|[0-9a-f]{8,}|[0-9a-f]{8}-[0-9a-f-]{27}|[A-Za-z0-9_-]*[:.][A-Za-z0-9:._-]*\d[A-Za-z0-9:._-]*)$")
STOMP = ("CONNECT", "CONNECTED", "STOMP", "SUBSCRIBE", "UNSUBSCRIBE", "SEND", "MESSAGE", "RECEIPT", "ERROR",
         "DISCONNECT", "ACK", "NACK", "BEGIN", "COMMIT", "ABORT")


def template(path: str) -> str:
    return "/".join("{id}" if ID_SEGMENT.match(seg) else seg for seg in path.split("/"))


def classify(frame: str) -> tuple[str, str | None]:
    """-> (protocol, detail such as topic / event name)."""
    if not isinstance(frame, str):
        return "binary", None
    text = frame
    if text[:1] in ("a", "m") and text[1:2] == "[":                    # SockJS array frame
        try:
            inner = json.loads(text[1:])
        except ValueError:
            return "sockjs?", None
        proto, detail = classify(inner[0]) if inner and isinstance(inner[0], str) else ("json", None)
        return f"sockjs+{proto}", detail
    if text in ("o", "h") or text.startswith("c["):
        return "sockjs-control", text[:1]
    head = text.split("\n", 1)[0].strip()
    if head in STOMP:
        dest = re.search(r"^(destination|id):(.*)$", text, re.M)
        return "stomp", f"{head} {dest.group(2).strip()}" if dest else head
    if text.endswith("\x1e"):                                           # SignalR record separator
        try:
            msg = json.loads(text.rstrip("\x1e").split("\x1e")[0])
            return "signalr", f"type={msg.get('type')} target={msg.get('target')}"
        except ValueError:
            return "signalr?", None
    m = re.match(r"^(\d{1,2})(/[^,\[{]*,)?(\d*)([\[{].*)?$", text, re.S)
    if m:                                                               # Engine.IO / Socket.IO
        code, ns, _ack, body = m.groups()
        detail = f"packet {code}" + (f" ns={ns[:-1]}" if ns else "")
        if body and body.startswith("["):
            try:
                detail += f" event={json.loads(body)[0]}"
            except (ValueError, IndexError, TypeError):
                pass
        return "socket.io", detail
    try:
        msg = json.loads(text)
    except ValueError:
        return "text", None
    if isinstance(msg, dict):
        for key in ("type", "event", "op", "action", "method", "channel", "topic", "t"):
            if isinstance(msg.get(key), (str, int)):
                return "json", f"{key}={msg[key]}"
        return "json", "keys=" + ",".join(sorted(msg)[:6])
    if isinstance(msg, list) and msg and isinstance(msg[0], str):     # SockJS client frame: ["<inner frame>"]
        proto, detail = classify(msg[0])
        return f"sockjs+{proto}", detail
    return "json", type(msg).__name__


def collapse(detail: str | None) -> str:
    """Variable parts out, structure kept: LMJPID123sk -> LMJPID{n}sk, market.ufo:mtch:1xn-014 -> market.ufo:mtch:{id}."""
    if not detail:
        return "-"
    text = detail.replace("\\c", ":")                                  # STOMP header escaping
    text = re.sub(r"\d{3,}", "{n}", text)
    return re.sub(r"(?<=[:.])[A-Za-z0-9{}_-]*(?:\d|\{n\})[A-Za-z0-9{}_-]*", "{id}", text)


class Summary:
    def __init__(self) -> None:
        self.endpoints: dict[tuple[str, str, str], dict] = {}
        self.ws: dict[str, Counter] = defaultdict(Counter)
        self.secrets: Counter = Counter()
        self.notes: list[str] = []

    def secret(self, kind: str, name: str) -> None:
        self.secrets[f"{kind}: {name.lower()}"] += 1

    def scan_text(self, where: str, text: str) -> None:
        if isinstance(text, str) and JWT.search(text):
            self.secret("jwt-like value", where)

    def har(self, data: dict) -> None:
        for e in data.get("log", {}).get("entries", []):
            req, resp = e.get("request", {}), e.get("response", {})
            url = urlsplit(req.get("url", ""))
            params = [k for k, _ in parse_qsl(url.query, keep_blank_values=True)]
            row = self.endpoints.setdefault((req.get("method", "?"), url.netloc, template(url.path)), {
                "n": 0, "status": Counter(), "types": Counter(), "bytes": 0, "params": Counter(), "ws": 0})
            row["n"] += 1
            row["status"][resp.get("status", 0)] += 1
            content = resp.get("content", {})
            row["types"][(content.get("mimeType") or "?").split(";")[0]] += 1
            row["bytes"] += max(0, content.get("size") or 0)
            row["params"].update(params)
            for h in req.get("headers", []) + resp.get("headers", []):
                if SECRET_HEADERS.match(h.get("name", "")):
                    self.secret("header", h["name"])
                self.scan_text(f"header {h.get('name', '')}", h.get("value", ""))
            if req.get("cookies") or resp.get("cookies"):
                self.secret("har field", "cookies")
            for p in params:
                if SECRET_PARAMS.search(p):
                    self.secret("query parameter", p)
            self.scan_text("request url", req.get("url", ""))
            self.scan_text("request body", (req.get("postData") or {}).get("text", ""))
            for msg in e.get("_webSocketMessages", []) or []:
                row["ws"] += 1
                proto, detail = classify(msg.get("data"))
                self.ws[f"{url.netloc}{template(url.path)}"][(msg.get("type", "?"), proto, collapse(detail))] += 1
                self.scan_text("websocket frame", msg.get("data") if isinstance(msg.get("data"), str) else "")

    def lines(self, name: str, rows: list) -> None:
        for row in rows:
            frame = row
            if isinstance(row, dict):
                for key in ("cookie", "cookies", "authorization", "headers", "token", "sid", "session"):
                    if key in {k.lower() for k in row}:
                        self.secret("json key", key)
                frame = next((row[k] for k in ("data", "frame", "text", "payload", "body", "message", "raw")
                              if isinstance(row.get(k), str)), None)
                if frame is None:
                    self.ws[name][("-", "json-object", "keys=" + ",".join(sorted(row)[:8]))] += 1
                    continue
            proto, detail = classify(frame)
            self.ws[name][("-", proto, collapse(detail))] += 1
            self.scan_text("frame", frame if isinstance(frame, str) else "")

    def json(self, name: str, data) -> None:
        def walk(node, depth=0):
            if isinstance(node, dict):
                for k, v in node.items():
                    if SECRET_PARAMS.search(k) and isinstance(v, str) and len(v) >= 16:
                        self.secret("json key", k)
                    walk(v, depth + 1)
            elif isinstance(node, list):
                for v in node[:2000]:
                    walk(v, depth + 1)
            elif isinstance(node, str):
                self.scan_text("json value", node)
        walk(data)
        shape = (f"object keys={','.join(sorted(data)[:12])}" if isinstance(data, dict)
                 else f"array[{len(data)}]" if isinstance(data, list) else type(data).__name__)
        self.notes.append(f"{name}: JSON {shape}")

    def print(self) -> None:
        if self.endpoints:
            print("## HTTP endpoints (ids collapsed to {id})\n")
            print("| n | method | host | path | status | type | KB | query params | ws frames |")
            print("|---|---|---|---|---|---|---|---|---|")
            for (method, host, path), r in sorted(self.endpoints.items(), key=lambda kv: (-kv[1]["n"], kv[0])):
                status = ",".join(f"{k}×{v}" for k, v in sorted(r["status"].items()))
                params = ",".join(f"{'**' + k + '**' if PAGING.match(k) else k}" for k in sorted(r["params"]))
                print(f"| {r['n']} | {method} | {host} | {path} | {status} | {r['types'].most_common(1)[0][0]} | "
                      f"{r['bytes'] // 1024} | {params or '-'} | {r['ws'] or '-'} |")
            paged = sorted({f"{h}{p}" for (_, h, p), r in self.endpoints.items() if any(PAGING.match(k) for k in r["params"])})
            blocked = sorted({f"{h}{p}" for (_, h, p), r in self.endpoints.items() if set(r["status"]) & {401, 403, 429}})
            print(f"\nPagination candidates (bold params): {', '.join(paged) or 'none seen'}")
            print(f"Refused/limited responses (401/403/429): {', '.join(blocked) or 'none seen'}")
        if self.ws:
            print("\n## Message streams\n")
            for name, counts in self.ws.items():
                print(f"### {name}\n")
                print("| n | direction | protocol | detail |\n|---|---|---|---|")
                for (direction, proto, detail), n in counts.most_common(40):
                    print(f"| {n} | {direction} | {proto} | {detail} |")
                if len(counts) > 40:
                    print(f"\n… {len(counts) - 40} more distinct frame kinds")
                print()
        for note in self.notes:
            print(note)
        print("\n## Credentials check\n")
        if self.secrets:
            for name, n in self.secrets.most_common():
                print(f"- {name} ×{n}")
            print("\nNOT SAFE to commit as a fixture. Extract only the response bodies you need and re-check.")
        else:
            print("nothing credential-like found by name/pattern (still read the file before committing it)")


def read(path: Path):
    raw = path.read_bytes()
    if path.suffix == ".gz":
        raw, path = gzip.decompress(raw), path.with_suffix("")
    text = raw.decode("utf-8", errors="replace")
    if path.suffix == ".jsonl":
        rows = []
        for line in text.splitlines():
            if line.strip():
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    rows.append(line)
        return "lines", rows
    data = json.loads(text)
    return ("har", data) if isinstance(data, dict) and "log" in data else ("json", data)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("files", nargs="+", type=Path)
    ap.add_argument("--strict", action="store_true", help="exit 1 if credential-like content is present")
    a = ap.parse_args()
    s = Summary()
    for path in a.files:
        try:
            kind, data = read(path)
        except (OSError, ValueError) as exc:
            print(f"{path}: cannot read ({exc})")
            return 2
        if kind == "har":
            s.har(data)
        elif kind == "lines":
            s.lines(path.name, data)
        else:
            s.json(path.name, data)
    s.print()
    return 1 if a.strict and s.secrets else 0


if __name__ == "__main__":
    sys.exit(main())
