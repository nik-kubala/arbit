"""Offline prehratie JSONL záznamu z receivera (protokol 2) – bez prehliadača a bez Fortuny.

    python -m surebet.fortuna_feed --record /tmp/fortuna-capture.jsonl
    python -m surebet.fortuna_feed --record /tmp/fortuna-capture.jsonl --json

Záznam môže vytvoriť programové ``Receiver(record=...)``; štandardný dashboard nemá voľbu
plného capture archívu. Replay kontroluje rovnaký protokol 2 (súvislé seq, nemenné capture,
kvalifikované snímky). Nič nekontaktuje Fortunu ani nespúšťa webserver.
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from ..bookmakers.fortuna.hub_source import HubExport
from .receiver import Receiver


def replay(path: Path, stale_after: float = 25.0) -> dict:
    """Prehratie záznamu cez Receiver; hodiny sa posúvajú na časy správ (STALE neklame)."""
    state = {"now": 0.0}
    receiver = Receiver(clock=lambda: state["now"], stale_after=stale_after)
    batches = 0
    last_at = 0.0
    epoch_changes = 0
    epoch = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        envelope = json.loads(line)
        if not isinstance(envelope, dict):
            raise ValueError("záznam musí obsahovať JSON objekty protokolu 2")
        if epoch is None:
            epoch = envelope.get("receiver_epoch")
        elif envelope.get("receiver_epoch") != epoch:
            epoch_changes += 1                 # rotácia receivera: vykážeme, ale prehratie pokračuje
            envelope["receiver_epoch"] = epoch
        messages = envelope.get("messages")
        times = [item.get("at") for item in messages or []
                 if isinstance(item, dict) and isinstance(item.get("at"), (int, float))
                 and not isinstance(item.get("at"), bool)]
        if times:
            state["now"] = max(times)
            last_at = max(last_at, state["now"])
        receiver.ingest(envelope)
        batches += 1
    status, errors = receiver.state()
    export = HubExport(receiver.hub, clock=lambda: state["now"])
    export.pump(force=True)
    sources = export.respond("/odds/v1/sources", {})[1]
    batches_out = [export.respond("/odds/v1/changes", {"bookmaker": item["bookmaker"],
                                                       "source": item["source"], "after": ""})[1]
                   for item in sources]
    stamp = time.strftime('%H:%M:%S', time.localtime(last_at)) if last_at else '–'
    print(f"prehrané dávky: {batches}, posledný rám: {stamp}")
    print(json.dumps(status, ensure_ascii=False, indent=1, default=str))
    if errors:
        print("chyby (novšie prvé):")
        for error in errors[:30]:
            print(f"  {error['code']}: {error['message']}")
    if epoch_changes:
        print(f"pozor: záznam mení receiver epoch ({epoch_changes}×) – skontroluj, či patrí jednému behu")
    return {"batches": batches, "last_at": last_at, "epoch_changes": epoch_changes,
            "status": status, "errors": errors, "export": batches_out}

def main() -> None:
    parser = argparse.ArgumentParser(description="Prehratie záznamu Fortuna feedu (protokol 2)")
    parser.add_argument("--record", type=Path, required=True,
                        help="JSONL z programového Receiver(record=...), nie export výsledkov dashboardu")
    parser.add_argument("--stale-after", type=float, default=25.0,
                        help="sekundy ticha spojenia, po ktorých kurzy nie sú použiteľné (default 25)")
    parser.add_argument("--json", action="store_true", help="vypíš aj dávky kontraktu pre scanner")
    args = parser.parse_args()
    result = replay(args.record, args.stale_after)
    if args.json:
        print(json.dumps(result["export"], ensure_ascii=False, indent=1, default=str))


if __name__ == "__main__":
    main()


