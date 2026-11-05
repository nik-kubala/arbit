"""Offline prehratie záznamu: python -m surebet.tipsport_feed [adresár] [--updates súbor.jsonl]

Vypíše verzie a stav streamov, súhrn správ a posledné zmeny kurzov. Exit 1, ak stav nie je platný
(medzera vo verziách alebo chyba patchu).
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime

from .models import StreamStatus
from .source import RECORDED_DIR, RecordedTipsportSource, replay


def _stream_line(s: StreamStatus) -> str:
    state = f"STALE ({s.stale_reason})" if s.stale else "ok"
    gaps = f", medzery {list(s.gaps)}" if s.gaps else ""
    return f"{s.name:<5} verzia {s.version}  {state}{gaps}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m surebet.tipsport_feed", description=__doc__.splitlines()[0])
    ap.add_argument("directory", nargs="?", default=str(RECORDED_DIR), help="adresár so snapshotmi")
    ap.add_argument("--updates", default="updates_tezt.jsonl", help="JSONL s udalosťami LE/LMEG")
    ap.add_argument("--changes", type=int, default=10, help="koľko posledných zmien kurzov vypísať")
    args = ap.parse_args(argv)

    report = replay(RecordedTipsportSource(args.directory, updates=args.updates))
    snap = report.snapshot
    sels = list(snap.selections())
    markets = sum(len(m.markets) for m in snap.matches.values()) + len(snap.orphan_markets)
    print(_stream_line(snap.entities))
    print(_stream_line(snap.odds))
    print("správy:", dict(Counter(r.status for r in report.results)))
    print(f"zápasy {len(snap.matches)}, trhy {markets}, príležitosti {len(sels)} "
          f"(dostupné {sum(s.available for s in sels)}), trhy bez zápasu {len(snap.orphan_markets)}")
    print("zmeny kurzov:", dict(Counter(c.kind for c in report.changes)))
    for c in report.changes[-args.changes:] if args.changes > 0 else []:
        match = snap.matches.get(c.match_id)
        when = datetime.fromtimestamp(c.received_at).strftime("%H:%M:%S.%f")[:-3] if c.received_at else "?"
        enabled = f"  stávkovanie {c.old_enabled} -> {c.new_enabled}" if (
            c.kind == "changed" and c.old_enabled != c.new_enabled) else ""
        print(f"  {when} v{c.version} {c.kind:<7} {match.name if match else c.match_id} | "
              f"{c.event_group_id} {c.label!r}: {c.old_odd} -> {c.new_odd}{enabled}")
    return 1 if report.feed.needs_resync else 0


if __name__ == "__main__":
    raise SystemExit(main())
