"""Správa overeného scoped registra identít (evidence_snapshot).

Overenie je vždy explicitný krok človeka s auditovateľným pôvodom. Existujúce
overenie sa nikdy neprepíše ani nevzkriesi ticho; iný canonical alebo
revokovaný riadok vyžaduje samostatný krok (--replace / --revive). Dávkový
import je prísny insert alebo presný no-op a pri konflikte nezapíše nič.
`--dry-run` (import aj verify) je výhradne read-only: register nemigruje,
nezakladá, neobnovuje zo zálohy a nepotvrdzuje recovery marker.

Príklady:
    python -m surebet.identity_registry_cli init
    python -m surebet.identity_registry_cli import registry.json --author nk --dry-run
    python -m surebet.identity_registry_cli import registry.json --author nk
    python -m surebet.identity_registry_cli verify --kind participant \\
        --bookmaker Fortuna --source fortuna_prematch --sport soccer \\
        --native "slovan bratislava" --canonical team:1 \\
        --provenance "review: klubová stránka + súpiska 2026-11-28" --author nk \\
        --authority "SFZ" --source-record "doc:sfz-supiska-2026-11-28" \\
        --origin "klubová stránka" --origin "ligová súpiska" \\
        --subject "ŠK Slovan Bratislava – A-tím" --dry-run
    python -m surebet.identity_registry_cli revoke --kind participant \\
        --bookmaker Fortuna --source fortuna_prematch --sport soccer \\
        --native "slovan bratislava" --author nk --reason "zlý klub"
    python -m surebet.identity_registry_cli candidates
    python -m surebet.identity_registry_cli show
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
import time
from pathlib import Path

from . import config as cfg
from .match_store import (MatchStore, RegistryConflict, acknowledge_recovery,
                          VERIFIED_KINDS,
                          evidence_snapshot, import_verified_bindings as run_import,
                          preview_verified_binding,
                          record_verified_binding as write_binding,
                          recovery_blocked, revoke_verified_binding as revoke_binding)


def _add_binding_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--kind", required=True,
                   choices=("participant", "participant_id", "competition", "external"))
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


def _load_import(path: Path, author: str | None,
                 provenance: str | None) -> tuple[list, str, str | None]:
    """Formát importu (schema 1). Neprijíma verified_at ani iné neznáme kľúče:
    čas overenia určuje zápis, nie súbor."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ValueError(f"importný súbor sa nedá prečítať: {e}") from e
    if not isinstance(data, dict):
        raise ValueError("importný súbor musí byť objekt")
    unknown = set(data) - {"schema", "author", "provenance", "entries"}
    if unknown:
        raise ValueError(f"neznáme kľúče importu: {sorted(unknown)}")
    if data.get("schema") != 1:
        raise ValueError("podporovaná schéma importu je 1")
    file_author = data.get("author")
    if author is not None and file_author is not None and author != file_author:
        raise ValueError("--author a author v súbore sa musia zhodovať")
    actor = author if author is not None else file_author
    if not isinstance(actor, str) or not actor.strip():
        raise ValueError("autor importu chýba (--author alebo author v súbore)")
    entries = data.get("entries")
    if not isinstance(entries, list) or not entries:
        raise ValueError("entries musí byť neprázdny zoznam")
    province = provenance if provenance is not None else data.get("provenance")
    if province is not None and (not isinstance(province, str) or not province.strip()):
        raise ValueError("provenance v súbore musí byť neprázdny text")
    return entries, actor, province


_CLAIM_KEY = ("kind", "bookmaker", "source", "sport", "native")


def _pinned_json(path: Path, digest: str) -> dict:
    from hashlib import sha256

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicitný kľúč JSON: {key}")
            result[key] = value
        return result

    try:
        raw = path.read_bytes()
        if sha256(raw).hexdigest() != digest:
            raise ValueError(f"SHA-256 nesedí: {path}")
        data = json.loads(raw, object_pairs_hook=unique)
    except (OSError, ValueError) as exc:
        raise ValueError(f"neplatný dôkaz: {exc}") from exc
    if not isinstance(data, dict) or type(data.get("schema")) is not int or data["schema"] != 1:
        raise ValueError(f"nepodporovaná schéma dôkazu: {path}")
    return data


def _corroborated_import(path: Path, approved_digest: str) -> tuple[list, str, int]:
    """Dva priame záznamy od nezávislých pôvodcov; kandidáti ani odds sem nevstupujú."""
    manifest = _pinned_json(path, approved_digest)
    author, sources = manifest.get("author"), manifest.get("sources")
    if (set(manifest) != {"schema", "author", "sources"}
            or not isinstance(author, str) or not author.strip()
            or not isinstance(sources, list) or not 1 <= len(sources) <= 8):
        raise ValueError("manifest vyžaduje author a 1–8 schválených sources")
    claims = {}
    digests, records = set(), {}
    for source in sources:
        if not isinstance(source, dict) or set(source) != {"path", "sha256", "origin", "record"}:
            raise ValueError("zdroj vyžaduje path, sha256, origin a ID prvotného dokladu record")
        if not all(isinstance(v, str) and v.strip() for v in source.values()):
            raise ValueError("údaje schváleného zdroja musia byť neprázdne texty")
        origin = " ".join(source["origin"].split()).lower()
        record = source["record"].strip()
        if records.setdefault(record, origin) != origin:
            raise ValueError("prvotný doklad má rozporný pôvod")
        digest = source["sha256"]
        if digest in digests:
            raise ValueError("ten istý artefakt nemožno schváliť dvakrát")
        digests.add(digest)
        data = _pinned_json(path.parent / source["path"], digest)
        if (set(data) != {"schema", "record", "claims"} or data["record"] != record
                or not isinstance(data["claims"], list)):
            raise ValueError("zdroj musí označiť schválený prvotný doklad s priamymi tvrdeniami")
        for row in data["claims"]:
            if (not isinstance(row, dict) or set(row) != {*_CLAIM_KEY, "canonical", "valid_until"}
                    or not all(isinstance(row[k], str) and row[k].strip()
                               for k in (*_CLAIM_KEY, "canonical"))
                    or row["kind"] not in VERIFIED_KINDS):
                raise ValueError("neplatné scoped tvrdenie")
            expiry = row["valid_until"]
            if expiry is not None:
                try:
                    finite = type(expiry) in (int, float) and math.isfinite(expiry)
                except OverflowError:
                    finite = False
                if not finite:
                    raise ValueError("neplatná platnosť tvrdenia")
            key = tuple(row[k] for k in _CLAIM_KEY)
            original, origins = claims.setdefault(key, (row, set()))
            if original["canonical"] != row["canonical"]:
                raise ValueError(f"rozporné priame dôkazy: {key}")
            # Expirujúci doklad môže viazanie len skrátiť, nikdy predĺžiť.
            previous = original["valid_until"]
            if expiry is not None and (previous is None or expiry < previous):
                original["valid_until"] = expiry
            origins.add(origin)
    entries = []
    for key, (row, origins) in sorted(claims.items()):
        if len(origins) < 2:
            continue
        entries.append({**row, "provenance": "corroborated sha256:" + approved_digest,
                        "lineage": {"authority": "approved independent direct sources",
                                    "source_record": "doc:sha256:" + approved_digest,
                                    "origins": sorted(origins), "subject": row["canonical"],
                                    "attested_by": author}})
    return entries, author, len(claims) - len(entries)


def _plan_json(plan: dict, store: Path) -> dict:
    snap = evidence_snapshot(store)
    return {**plan, "available": snap.available, "revision": snap.revision}


def _print_verify(store: Path, args, action: str, *, dry_run: bool) -> int:
    snap = evidence_snapshot(store)
    rec = snap.lookup(args.kind, args.bookmaker, args.source, args.sport, args.native)
    print(json.dumps({"action": action, "dry_run": dry_run, "revision": snap.revision,
                      "active": None if rec is None else rec.active,
                      "version": None if rec is None else rec.version},
                     ensure_ascii=False))
    return 1 if action in ("conflict", "revoked") else 0


def _valid_until_arg(args) -> bool:
    if args.valid_until is None:
        return True
    return math.isfinite(args.valid_until) and args.valid_until > time.time()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Overené scoped identity: verify/revoke/import/show.")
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
    vp.add_argument("--authority", required=True, help="nezávislá autorita dôkazu")
    vp.add_argument("--source-record", required=True, help="reprodukovateľný záznam (doc:/URL)")
    vp.add_argument("--origin", action="append", required=True,
                    help="nezávislý zdroj; uveď aspoň dva rôzne (opakovateľné)")
    vp.add_argument("--subject", required=True, help="čo presne bolo overené (predmet viazania)")
    vp.add_argument("--replace", action="store_true",
                    help="samostatný krok: prepísať iný canonical / odstrániť expiráciu")
    vp.add_argument("--revive", action="store_true",
                    help="samostatný krok: znovu overiť revokované viazanie")
    vp.add_argument("--dry-run", action="store_true",
                    help="len naplánuj (read-only), nič nezapisuj")
    ip = sub.add_parser("import", help="dávkový bootstrap: prísny insert/no-op, jedna transakcia")
    ip.add_argument("file", type=Path)
    ip.add_argument("--author", help="autor importu (inak author z súboru)")
    ip.add_argument("--provenance", help="predvolená provenance pre položky bez vlastnej")
    ip.add_argument("--dry-run", action="store_true",
                    help="len naplánuj (read-only), nič nezapisuj")
    cp = sub.add_parser("corroborate", help="prienik schválených priamych dôkazov, potom auditovaný import")
    cp.add_argument("file", type=Path)
    cp.add_argument("--sha256", required=True, help="nezávisle schválený hash manifestu")
    cp.add_argument("--dry-run", action="store_true", help="len čítanie, bez inicializácie registra")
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
                                       "revoked_at": r.revoked_at, "version": r.version,
                                       "lineage": r.lineage}
                                      for r in snap.records]},
                         ensure_ascii=False, indent=2))
        return 0 if snap.available else 1
    if args.cmd == "candidates":
        rows = _read_only(store, "SELECT * FROM identity_candidate ORDER BY last_seen DESC")
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0

    if args.cmd in ("import", "corroborate"):
        try:
            if args.cmd == "corroborate":
                entries, actor, pending = _corroborated_import(args.file, args.sha256)
                province = None
                if not entries:
                    print(json.dumps({"pending": pending, "written": 0, "actions": []}))
                    return 0
            else:
                entries, actor, province = _load_import(args.file, args.author, args.provenance)
                pending = 0
            plan = run_import(store, entries, author=actor, provenance=province,
                              dry_run=args.dry_run)
        except RegistryConflict as e:
            print(json.dumps({"conflicts": e.conflicts}, ensure_ascii=False, indent=2))
            print(f"import zrušený bez zápisu: {len(e.conflicts)} konflikt(ov)", file=sys.stderr)
            return 1
        except ValueError as e:
            print(str(e), file=sys.stderr)
            return 2
        print(json.dumps(_plan_json({**plan, "pending": pending}, store), ensure_ascii=False, indent=2))
        return 1 if any(a["action"] in ("conflict", "revoked")
                        for a in plan["actions"]) else 0

    lineage = None
    if args.cmd == "verify":
        if not _valid_until_arg(args):
            print("--valid-until musí byť konečný čas v budúcnosti", file=sys.stderr)
            return 2
        lineage = {"authority": args.authority, "source_record": args.source_record,
                   "origins": args.origin, "subject": args.subject,
                   "attested_by": args.author}
        if args.dry_run:                       # read-only: žiadny MatchStore, žiadna migrácia
            try:
                action = preview_verified_binding(
                    store, args.kind, args.bookmaker, args.source, args.sport, args.native,
                    args.canonical, provenance=args.provenance, author=args.author,
                    confidence=args.confidence, valid_until=args.valid_until,
                    lineage=lineage, replace=args.replace, revive=args.revive)
            except ValueError as e:
                print(str(e), file=sys.stderr)
                return 2
            return _print_verify(store, args, action, dry_run=True)

    if args.cmd == "init":
        st = MatchStore(path=str(store))
        try:
            print(json.dumps(st.status(), ensure_ascii=False, indent=2))
            return 0 if st.health["ok"] else 1
        finally:
            st.close()

    # verify/revoke: existujúci register s aktuálnou schémou (mode=rw), žiadna
    # migrácia ani obnova – rovnaká cesta ako import/preview.
    try:
        if args.cmd == "verify":
            try:
                action = write_binding(
                    store, args.kind, args.bookmaker, args.source, args.sport, args.native,
                    args.canonical, provenance=args.provenance, author=args.author,
                    confidence=args.confidence, valid_until=args.valid_until,
                    lineage=lineage, replace=args.replace, revive=args.revive)
            except RegistryConflict as e:
                print(json.dumps({"conflicts": e.conflicts}, ensure_ascii=False, indent=2))
                print("overenie zamietnuté: existuje iné overenie; použite samostatný "
                      "--replace/--revive krok", file=sys.stderr)
                return 1
            return _print_verify(store, args, action, dry_run=False)
        ok = revoke_binding(store, args.kind, args.bookmaker, args.source, args.sport,
                            args.native, author=args.author, reason=args.reason)
        print("revoked" if ok else "aktívne viazanie neexistuje", file=sys.stderr)
        return 0 if ok else 1
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2
    except RuntimeError as e:
        print(str(e), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
