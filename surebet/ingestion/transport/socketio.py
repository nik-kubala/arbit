"""Rozbor textových rámcov Engine.IO 4 / Socket.IO (čistá funkcia, bez I/O).

Tvar udalosti: `42[/namespace,][ack id][json pole]` – Engine.IO „4“ (message) + Socket.IO „2“ (EVENT).
Riadiace rámce (open, ping, pong, connect, disconnect…) nie sú udalosť a vracajú None. Binárne udalosti
(45/46 s prílohami) sa odmietnu chybou: mlčky preskočená udalosť by bola neviditeľná strata dát.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

_EVENT_FRAME = re.compile(r"42(?:/([^,]*),)?(\d*)(\[.*)\Z", re.S)


@dataclass(frozen=True, slots=True)
class SocketIOEvent:
    namespace: str | None        # bez úvodnej lomky; None = hlavný namespace
    event: str
    args: tuple[Any, ...]
    ack: int | None = None


def parse_event(frame: str) -> SocketIOEvent | None:
    """Textový WebSocket rámec -> udalosť; riadiaci rámec -> None; neznámy tvar -> ValueError."""
    if frame.startswith(("45", "46")):
        raise ValueError("binárne Socket.IO udalosti (prílohy) parser nepodporuje")
    if not frame.startswith("42"):
        return None
    m = _EVENT_FRAME.match(frame)
    if m is None:
        raise ValueError(f"neznámy tvar Socket.IO udalosti: {frame[:60]!r}")
    try:
        data = json.loads(m.group(3))
    except RecursionError:
        raise ValueError("príliš hlboké vnorenie JSON v Socket.IO udalosti") from None
    if not isinstance(data, list) or not data or not isinstance(data[0], str):
        raise ValueError(f"Socket.IO udalosť nemá tvar [názov, …]: {frame[:60]!r}")
    return SocketIOEvent(m.group(1), data[0], tuple(data[1:]), int(m.group(2)) if m.group(2) else None)
