"""Čítanie a bezpečný zápis súboru .env (používa panel, preset a setup)."""
from __future__ import annotations

import os
import re
from pathlib import Path

ENV = Path(".env")


def read() -> dict[str, str]:
    out: dict[str, str] = {}
    if ENV.exists():
        for line in ENV.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    return out


def write(values: dict[str, str]) -> None:
    """Prepíše alebo doplní kľúče; komentáre a ostatné riadky ostanú."""
    text = ENV.read_text(encoding="utf-8") if ENV.exists() else ""
    for k, v in values.items():
        v = str(v).replace("\n", ",").replace("\r", "").strip()
        if not re.fullmatch(r"[A-Z0-9_]+", k):
            raise ValueError(f"Neplatný kľúč {k!r}")
        if re.search(rf"^{k}=.*$", text, flags=re.M):
            text = re.sub(rf"^{k}=.*$", lambda _m: f"{k}={v}", text, flags=re.M)
        else:
            text = text.rstrip("\n") + f"\n{k}={v}\n"
    tmp = ENV.with_suffix(".tmp")
    tmp.write_text(text.rstrip("\n") + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)        # kľúče číta len vlastník
    os.replace(tmp, ENV)
