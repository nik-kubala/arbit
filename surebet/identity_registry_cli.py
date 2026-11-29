"""Správa overeného scoped registra identít (evidence_snapshot).

Príklady:
    python -m surebet.identity_registry_cli init
    python -m surebet.identity_registry_cli verify --kind participant \\
        --bookmaker Fortuna --source fortuna_prematch --sport soccer \\
        --native "slovan bratislava" --canonical team:1 \\
        --provenance "review: klubová stránka + súpiska 2026-11-28" --author nk
    python -m surebet.identity_registry_cli revoke --kind participant \\
        --bookmaker Fortuna --source fortuna_prematch --sport soccer \\
        --native "slovan bratislava" --author nk --reason "zlý klub"
    python -m surebet.identity_registry_cli candidates
    python -m surebet.identity_registry_cli show
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from . import config as cfg
from .match_store import (MatchStore, acknowledge_recovery, evidence_snapshot,
                          recovery_blocked)


def _add_binding_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--kind", required=True, choices=("participant", "competition", "external"))
    p.add_argument("--bookmaker", required=True)
    p.add_argument("--source", required=True, help="presne zdrojový stream (napr. fortuna_prematch)")
    p.add_argument("--sport", required=True)
    p.add_argument("--native", required=True, help="presný natívny kľúč (mená už normalizuje volajúci)")


def _read_only(path: Path, sql: str) -> list[dict]:
    if not path.exists():
        return []
    try:
        c = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)
        try:
            c.row_factory = sqlite3.Row
            return [dict(r) for r in c.execute(sql)]
        finally:
            c.close()
    except sqlite3.Error as e:
        print(f"register nečitateľný: {e}", file=sys.stderr)
        return []


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Overené scoped identity: verify/revoke/candidates/show.")
    ap.add_argument("--store", type=Path, help="cesta k registru (predvolene MATCH_STORE_FILE)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="vytvorí/migruje register (jediné miesto s migráciou pre resolver)")
    vp = sub.add_parser("verify", help="zapíše explicitne overené viazanie (audit + provenance)")
    _add_binding_args(vp)
    vp.add_argument("--canonical", required=True)
    vp.add_argument("--provenance", required=True)
    vp.add_argument("--author", required=True)
    vp.add_argument("--confidence", type=float, default=1.0)
    vp.add_argument("--valid-until", type=float, help="unix čas expirácie (predvolene bez expirácie)")
    rp = sub.add_parser("revoke", help="zruší platnosť viazania (tombstone ostáva)")
    _add_binding_args(rp)
    rp.add_argument("--author", required=True)
    rp.add_argument("--reason", default="")
    sub.add_parser("candidates", help="návrhy na posúdenie (proposal-only)")
    ap_ack = sub.add_parser("ack-recovery",
                            help="explicitné auditované potvrdenie obnovy registra (zruší marker)")
    ap_ack.add_argument("--author", required=True)
    ap_ack.add_argument("--reason", required=True)
    sp = sub.add_parser("show", help="aktuálny overený snapshot + zákazy párov")
    sp.add_argument("--now", type=float, help="čas pre vyhodnotenie platnosti")
    args = ap.parse_args(argv)
    store = args.store or Path(cfg.MATCH_STORE_FILE)

    if args.cmd == "ack-recovery":
        try:
            ok = acknowledge_recovery(store, author=args.author, reason=args.reason)
        except ValueError as e:
            print(str(e), file=sys.stderr)
            return 2
        except RuntimeError as e:
            print(str(e), file=sys.stderr)
            return 1
        print("obnova potvrdená" if ok else "žiadny marker obnovy", file=sys.stderr)
        return 0 if ok else 1

    if args.cmd == "show":
        snap = evidence_snapshot(store, now=args.now)
        print(json.dumps({"at": snap.at, "available": snap.available,
                          "recovery_required": recovery_blocked(store),
                          "revision": snap.revision, "denied": sorted(snap.denied),
                          "records": [{"kind": r.kind, "bookmaker": r.bookmaker,
                                       "source": r.source, "sport": r.sport, "native": r.native,
                                       "canonical": r.canonical, "active": r.active,
                                       "confidence": r.confidence, "provenance": r.provenance,
                                       "author": r.author, "valid_until": r.valid_until,
                                       "revoked_at": r.revoked_at, "version": r.version}
                                      for r in snap.records]},
                         ensure_ascii=False, indent=2))
        return 0 if snap.available else 1
    if args.cmd == "candidates":
        rows = _read_only(store, "SELECT * FROM identity_candidate ORDER BY last_seen DESC")
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0

    st = MatchStore(path=str(store))
    try:
        if args.cmd == "init":
            print(json.dumps(st.status(), ensure_ascii=False, indent=2))
            return 0 if st.health["ok"] else 1
        if args.cmd == "verify":
            st.record_verified_binding(args.kind, args.bookmaker, args.source, args.sport,
                                       args.native, args.canonical, provenance=args.provenance,
                                       author=args.author, confidence=args.confidence,
                                       valid_until=args.valid_until)
            snap = evidence_snapshot(store)
            rec = snap.lookup(args.kind, args.bookmaker, args.source, args.sport, args.native)
            print(json.dumps({"revision": snap.revision, "active": rec.active,
                              "version": rec.version}, ensure_ascii=False))
            return 0
        ok = st.revoke_verified_binding(args.kind, args.bookmaker, args.source, args.sport,
                                        args.native, author=args.author, reason=args.reason)
        print("revoked" if ok else "aktívne viazanie neexistuje", file=sys.stderr)
        return 0 if ok else 1
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2
    finally:
        st.close()


if __name__ == "__main__":
    raise SystemExit(main())
