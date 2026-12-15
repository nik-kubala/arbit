"""SockJS + STOMP 1.2 kódovanie a dekódovanie (čisté funkcie, žiadne I/O).

Fakty z HAR Fortuny:
- server (SockJS) posiela: ``o`` (open), ``h`` (heartbeat), ``a[...]`` (JSON pole STOMP rámov),
  ``c[kód,"dôvod"]`` (close),
- klient posiela JSON pole reťazcov, napr. ``["CONNECT\\naccept-version:1.2\\n...\\n\\u0000"]``,
  heartbeat je ``["\\n"]`` (t. j. rám obsahujúci iba znak nového riadku),
- hlavičky sa escapujú: ``\\c`` = ``:``, ``\\n`` = nový riadok, ``\\r`` = CR, ``\\\\`` = ``\\``,
- ``content-length`` je počet BYTOV UTF-8 tela (diakritika => viac bytov než znakov),
- pri zopakovaní hlavičky platí PRVÝ výskyt (STOMP 1.2).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

HEARTBEAT = "\n"
NUL = "\x00"

_ESCAPES = {"\\": "\\\\", ":": "\\c", "\n": "\\n", "\r": "\\r"}
_UNESCAPES = {"c": ":", "n": "\n", "r": "\r", "\\": "\\"}


@dataclass(frozen=True)
class StompFrame:
    """Jeden STOMP rám (hlavičky už odescapované, telo skrátené podľa content-length)."""

    command: str
    headers: dict[str, str]
    body: str


def escape_header(value: str) -> str:
    """Hodnota hlavičky -> STOMP 1.2 escapovanie (':' -> '\\c', LF/CR/backslash)."""
    return "".join(_ESCAPES.get(ch, ch) for ch in value)


def unescape_header(value: str) -> str:
    """STOMP 1.2 escapovanie -> pôvodná hodnota; neznáma sekvencia = ValueError."""
    out: list[str] = []
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == "\\":
            if i + 1 >= len(value):
                raise ValueError("hlavička končí osamoteným backslashom")
            nxt = value[i + 1]
            try:
                out.append(_UNESCAPES[nxt])
            except KeyError:
                raise ValueError(f"neznáma escape sekvencia '\\{nxt}'") from None
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def decode_sockjs(message: str) -> tuple[str, Any]:
    """SockJS rám -> ('o', None) | ('h', None) | ('a', [rám, ...]) | ('c', [kód, dôvod]) | ('?', pôvod).

    Neznámy/poškodený rám sa vracia ako ('?', pôvodný text) – nič sa nezahadzuje.
    """
    if not isinstance(message, str) or not message:
        return ("?", message)
    kind = message[0]
    if kind == "o":
        return ("o", None)
    if kind == "h":
        return ("h", None)
    if kind in ("a", "c"):
        try:
            data = json.loads(message[1:])
        except (ValueError, RecursionError):
            return ("?", message)
        if kind == "a":
            if isinstance(data, list) and all(isinstance(item, str) for item in data):
                return ("a", data)
            return ("?", message)
        if isinstance(data, list) and len(data) == 2:
            return ("c", data)
        return ("?", message)
    return ("?", message)


def parse_stomp(text: str) -> list[StompFrame]:
    """Jeden prvok SockJS poľa -> 0..n STOMP rámov.

    Prázdne riadky medzi rámami (heartbeat) sa preskakujú, rám musí končiť NUL.
    Poškodený rám -> ValueError.
    """
    frames: list[StompFrame] = []
    i = 0
    n = len(text)
    while i < n:
        while i < n and text[i] in "\r\n":            # heartbeat / oddelovače medzi rámami
            i += 1
        if i >= n:
            break
        end = text.find(NUL, i)
        if end < 0:
            raise ValueError("rám nie je ukončený NUL")
        frames.append(_parse_frame(text[i:end]))
        i = end + 1
    return frames


def _parse_frame(chunk: str) -> StompFrame:
    sep = chunk.find("\n\n")
    if sep < 0:
        raise ValueError("rám nemá prázdny riadok za hlavičkami")
    head, body = chunk[:sep], chunk[sep + 2:]
    lines = head.split("\n")
    command = lines[0].strip()
    if not command:
        raise ValueError("rám bez príkazu")
    headers: dict[str, str] = {}
    for raw_line in lines[1:]:
        line = raw_line.rstrip("\r")
        if not line:
            break
        key, colon, value = line.partition(":")
        if not colon:
            raise ValueError(f"hlavička bez ':' ({line!r})")
        key = unescape_header(key)
        if key in headers:                            # STOMP 1.2: prvý výskyt vyhráva
            continue
        headers[key] = unescape_header(value)
    length = headers.get("content-length")
    if length is not None:
        try:
            want = int(length)
        except ValueError:
            raise ValueError(f"neplatný content-length {length!r}") from None
        if want < 0:
            raise ValueError(f"záporný content-length {length!r}")
        raw = body.encode("utf-8")
        if want > len(raw):
            raise ValueError(f"content-length {want} > telo {len(raw)} B")
        body = raw[:want].decode("utf-8")             # presne toľko BYTOV, koľko hlási hlavička
    return StompFrame(command=command, headers=headers, body=body)


def encode_frame(command: str, headers: dict[str, str], body: str = "") -> str:
    """STOMP rám -> text ukončený NUL; pri tele sa doplní content-length (v bytoch)."""
    if not command or "\n" in command or ":" in command:
        raise ValueError(f"neplatný príkaz {command!r}")
    head = {str(k): str(v) for k, v in headers.items()}
    if body and "content-length" not in head:
        head["content-length"] = str(len(body.encode("utf-8")))
    lines = [command] + [f"{escape_header(k)}:{escape_header(v)}" for k, v in head.items()]
    return "\n".join(lines) + "\n\n" + body + NUL


def sockjs_message(frames: list[str]) -> str:
    """Zoznam STOMP rámov -> SockJS správa klienta (JSON pole reťazcov, UTF-8, bez ASCII únikov)."""
    return json.dumps(list(frames), ensure_ascii=False)
