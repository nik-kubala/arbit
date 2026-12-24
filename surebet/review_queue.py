"""Jednotná 3-kategóriová Review Queue (Wave 1 C10).

Jedna zdieľaná SQLite perzistencia, HTTP API (`/api/review/*`) a XLSX export/import pre:
1. `identity`: nevyriešené mapovania účastníkov/súťaží, konflikty a karanténa.
2. `market_classification`: neznáme typy trhov / sporné klasifikácie z adaptérov a bridge.
3. `odds_anomaly`: cenové anomálie, podozrenie na posunutú čiaru, sesterský feed.

Kľúčové invarianty:
- Zoskupovanie opakovaných pozorovaní podľa stabilného `dedup_key`; rutinné aktualizácie
  zvyšujú `observation_count` a obmedzený zoznam ukážok (`examples_json`, max 5), ale
  NEMENIA `decision_revision` — exportovaný XLSX sa tak nezneplatní novou telemetriou.
- `decision_revision` sa zvýši len pri zmene statusu, rozhodnutia alebo navrhovaného cieľa.
- Nikdy neumožňuje ručné prepísanie pozorovaných kurzov (`odds_anomaly` nikdy nemení kurzy).
- `preview_import()` je čisto read-only (nemutuje DB); `apply_import()` vyžaduje explicitné
  potvrdenie, je transakčný (`BEGIN IMMEDIATE`), idempotentný (`import_hash`) a plne auditovaný.
- Rozhodnutia kategórie `identity` sa priamo aplikujú do typovaného registra `match_store.py`;
  rozhodnutia `market_classification` vytvárajú overené návrhy kanonických pravidiel bez
  obchádzania kanonického klasifikátora.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from . import match_store, review_xlsx

CATEGORIES = ("identity", "market_classification", "odds_anomaly")
STATUSES = ("pending", "approved", "rejected", "corrected", "distinct", "quarantined", "revoked", "deferred")

ALLOWED_DECISIONS: dict[str, frozenset[str]] = {
    "identity": frozenset({"approve", "reject", "correct", "distinct", "defer", "quarantine", "revoke"}),
    "market_classification": frozenset({"approve", "reject", "correct", "defer"}),
    "odds_anomaly": frozenset({"confirm_genuine", "reject_false_arb", "defer", "quarantine"}),
}

_SCHEMA_DDL = (
    """CREATE TABLE IF NOT EXISTS review_proposal(
      proposal_id TEXT PRIMARY KEY,
      dedup_key TEXT NOT NULL UNIQUE,
      category TEXT NOT NULL CHECK(category IN ('identity','market_classification','odds_anomaly')),
      entity_type TEXT NOT NULL,
      sport TEXT NOT NULL DEFAULT '',
      competition TEXT NOT NULL DEFAULT '',
      bookmaker TEXT NOT NULL DEFAULT '',
      source TEXT NOT NULL DEFAULT '',
      native_identifiers_json TEXT NOT NULL DEFAULT '{}',
      raw_labels_json TEXT NOT NULL DEFAULT '{}',
      suggested_canonical TEXT NOT NULL DEFAULT '',
      alternative_candidates_json TEXT NOT NULL DEFAULT '[]',
      existing_evidence_json TEXT NOT NULL DEFAULT '{}',
      reason TEXT NOT NULL DEFAULT '',
      examples_json TEXT NOT NULL DEFAULT '[]',
      status TEXT NOT NULL DEFAULT 'pending',
      decision_revision INTEGER NOT NULL DEFAULT 1,
      observation_count INTEGER NOT NULL DEFAULT 1,
      impact_score REAL NOT NULL DEFAULT 1.0,
      decision TEXT,
      corrected_canonical TEXT,
      research_evidence TEXT,
      reviewer_notes TEXT,
      decided_by TEXT,
      decided_at REAL,
      created_at REAL NOT NULL,
      last_seen_at REAL NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS ix_review_cat_status ON review_proposal(category, status, impact_score DESC)",
    "CREATE INDEX IF NOT EXISTS ix_review_book ON review_proposal(bookmaker, category)",
    """CREATE TABLE IF NOT EXISTS review_audit(
      id INTEGER PRIMARY KEY,
      at REAL NOT NULL,
      proposal_id TEXT NOT NULL,
      action TEXT NOT NULL,
      author TEXT NOT NULL,
      old_revision INTEGER,
      new_revision INTEGER,
      detail_json TEXT NOT NULL DEFAULT '{}'
    )""",
    """CREATE TABLE IF NOT EXISTS review_import_log(
      import_hash TEXT PRIMARY KEY,
      applied_at REAL NOT NULL,
      author TEXT NOT NULL,
      applied_count INTEGER NOT NULL,
      summary_json TEXT NOT NULL
    )""",
)


# Pohľad k jednému okamihu, nie rozhodnutie. Už prvý štart ukončí PREMATCH;
# bez známeho času všetkých členov nevieme potvrdiť budúci zápas.
_REVIEW_STATUS = """
CASE WHEN category='identity' AND entity_type='event_match'
          AND status IN ('pending','deferred','quarantined')
     THEN CASE WHEN json_type(native_identifiers_json,'$.members')='array'
          THEN (SELECT CASE WHEN min(kickoff) <= julianday(?,'unixepoch') THEN 'archived'
                            WHEN count(*)=0 OR count(kickoff)<count(*) THEN 'undated'
                            ELSE status END
                FROM (SELECT CASE WHEN type='object' THEN
                      CASE WHEN json_extract(value,'$.start') GLOB '*T*Z'
                             OR json_extract(value,'$.start') GLOB '*T*[+-]??:??'
                           THEN julianday(json_extract(value,'$.start')) END END AS kickoff
                      FROM json_each(native_identifiers_json,'$.members')))
          WHEN json_type(native_identifiers_json,'$.tipsport.start_epoch') IN ('integer','real')
               AND json_extract(native_identifiers_json,'$.tipsport.start_epoch') > 0
          THEN CASE WHEN json_extract(native_identifiers_json,'$.tipsport.start_epoch') <= ?
                    THEN 'archived' ELSE status END
          ELSE 'undated' END
     ELSE status END
"""


def _stable_id(dedup_key: str) -> str:
    return "rq_" + hashlib.sha256(dedup_key.encode("utf-8")).hexdigest()[:16]


def _json_compact(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class ReviewQueue:
    """Jednotná SQLite fronta pre všetky tri kategórie revízie."""

    def __init__(self, db_path: str | os.PathLike, *, registry_path: str | os.PathLike | None = None):
        self._path = Path(db_path)
        self._registry_path = Path(registry_path) if registry_path is not None else None
        self._path.parent.mkdir(parents=True, exist_ok=True)
        c = self._connect()
        try:
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            c.execute("BEGIN IMMEDIATE")
            for ddl in _SCHEMA_DDL:
                c.execute(ddl)
            c.execute("COMMIT")
        finally:
            c.close()

    def _connect(self) -> sqlite3.Connection:
        c = sqlite3.connect(str(self._path), timeout=5.0, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA busy_timeout=5000")
        return c

    @staticmethod
    def _prepare_submit(
        *,
        category: str,
        entity_type: str,
        bookmaker: str,
        source: str,
        sport: str = "",
        competition: str = "",
        native_identifiers: Mapping[str, Any] | None = None,
        raw_labels: Mapping[str, Any] | None = None,
        suggested_canonical: str = "",
        alternative_candidates: Sequence[str] = (),
        existing_evidence: Mapping[str, Any] | None = None,
        reason: str = "",
        fixture_example: Mapping[str, Any] | None = None,
        impact_score: float = 1.0,
        dedup_key: str | None = None,
        once: bool = False,
        now: float | None = None,
        default_now: float | None = None,
    ) -> tuple:
        if category not in CATEGORIES:
            raise ValueError(f"neznáma kategória Review Queue: {category!r}")
        if now is not None:
            t = float(now)
        elif default_now is not None:
            t = float(default_now)
        else:
            t = time.time()
        nat_ids = dict(native_identifiers or {})
        raw_l = dict(raw_labels or {})
        scope_id = _json_compact(nat_ids) if nat_ids else _json_compact(raw_l)
        dkey = dedup_key or "|".join([
            category, entity_type, bookmaker, source, sport, scope_id,
        ])
        pid = _stable_id(dkey)
        return (
            pid, dkey, category, entity_type, sport, competition, bookmaker, source,
            nat_ids, raw_l, suggested_canonical, list(alternative_candidates),
            dict(existing_evidence or {}), reason,
            dict(fixture_example) if fixture_example else None,
            float(impact_score), bool(once), t,
        )

    @staticmethod
    def _apply_prepared_in_tx(c: sqlite3.Connection, item: tuple) -> dict[str, Any]:
        (
            pid, dkey, category, entity_type, sport, competition, bookmaker, source,
            nat_ids, raw_l, suggested_canonical, alt_cands, existing_ev, reason,
            fixture_example, impact_score, once, t,
        ) = item
        row = c.execute(
            "SELECT proposal_id, status, decision_revision, observation_count, "
            "examples_json, impact_score FROM review_proposal WHERE dedup_key=?",
            (dkey,),
        ).fetchone()
        if once and row is not None:
            return {"proposal_id": row["proposal_id"], "created": False,
                    "decision_revision": row["decision_revision"],
                    "observation_count": row["observation_count"]}
        if row is None:
            examples = [fixture_example] if fixture_example else []
            c.execute(
                "INSERT INTO review_proposal("
                "proposal_id, dedup_key, category, entity_type, sport, competition, bookmaker, source, "
                "native_identifiers_json, raw_labels_json, suggested_canonical, alternative_candidates_json, "
                "existing_evidence_json, reason, examples_json, status, decision_revision, "
                "observation_count, impact_score, created_at, last_seen_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',1,1,?,?,?)",
                (pid, dkey, category, entity_type, sport, competition, bookmaker, source,
                 _json_compact(nat_ids), _json_compact(raw_l), suggested_canonical,
                 _json_compact(alt_cands), _json_compact(existing_ev),
                 reason, _json_compact(examples[:5]), impact_score, t, t),
            )
            return {"proposal_id": pid, "created": True, "decision_revision": 1, "observation_count": 1}

        examples = json.loads(row["examples_json"] or "[]")
        if fixture_example:
            ex_s = _json_compact(fixture_example)
            if all(_json_compact(x) != ex_s for x in examples):
                examples = (examples + [fixture_example])[-5:]
        obs = int(row["observation_count"]) + 1
        imp = max(float(row["impact_score"]), impact_score)
        # Kľúčový invariant C10: rutinné pozorovanie NEMENÍ decision_revision!
        c.execute(
            "UPDATE review_proposal SET observation_count=?, examples_json=?, "
            "impact_score=?, last_seen_at=? WHERE proposal_id=?",
            (obs, _json_compact(examples), imp, t, row["proposal_id"]),
        )
        return {
            "proposal_id": row["proposal_id"],
            "created": False,
            "decision_revision": int(row["decision_revision"]),
            "observation_count": obs,
        }

    def submit(
        self,
        *,
        category: str,
        entity_type: str,
        bookmaker: str,
        source: str,
        sport: str = "",
        competition: str = "",
        native_identifiers: Mapping[str, Any] | None = None,
        raw_labels: Mapping[str, Any] | None = None,
        suggested_canonical: str = "",
        alternative_candidates: Sequence[str] = (),
        existing_evidence: Mapping[str, Any] | None = None,
        reason: str = "",
        fixture_example: Mapping[str, Any] | None = None,
        impact_score: float = 1.0,
        dedup_key: str | None = None,
        once: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Zaregistruje alebo zoskupí položku v Review Queue.

        Opakované pozorovanie tej istej položky zvýši `observation_count` a pridá ukážku
        (max 5 ukážok), ale NEZVÝŠI `decision_revision` — exporty zostanú platné!
        Pri `once=True` je `dedup_key` ID pôvodného hlásenia: retry nie je nové pozorovanie.
        """
        prepared = self._prepare_submit(
            category=category, entity_type=entity_type, bookmaker=bookmaker, source=source,
            sport=sport, competition=competition, native_identifiers=native_identifiers,
            raw_labels=raw_labels, suggested_canonical=suggested_canonical,
            alternative_candidates=alternative_candidates, existing_evidence=existing_evidence,
            reason=reason, fixture_example=fixture_example, impact_score=impact_score,
            dedup_key=dedup_key, once=once, now=now,
        )
        c = self._connect()
        try:
            c.execute("BEGIN IMMEDIATE")
            res = self._apply_prepared_in_tx(c, prepared)
            c.execute("COMMIT")
            return res
        except Exception:
            try:
                c.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            c.close()

    def submit_many(
        self,
        items: Iterable[Mapping[str, Any]],
        *,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Atomicky zapíše dávku položiek v jedinej WAL transakcii (`BEGIN IMMEDIATE ... COMMIT`).

        Zachováva presne rovnakú dedup/idempotency/C10 `decision_revision` sémantiku ako
        postupné volania `submit()`, ale bez per-row `connect`+`COMMIT` fsync čakania."""
        prepared = [
            self._prepare_submit(default_now=now, **dict(spec))
            for spec in (items or ())
        ]
        if not prepared:
            return []
        c = self._connect()
        try:
            c.execute("BEGIN IMMEDIATE")
            out = [self._apply_prepared_in_tx(c, item) for item in prepared]
            c.execute("COMMIT")
            return out
        except Exception:
            try:
                c.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            c.close()

    def sync_from_registry(self, *, now: float | None = None) -> int:
        """Načíta CANDIDATE a QUARANTINED mapovania z `match_store` do kategórie `identity`."""
        if self._registry_path is None or not self._registry_path.exists():
            return 0
        batch = []
        for state in ("CANDIDATE", "QUARANTINED"):
            for item in match_store.list_mapping_states(self._registry_path, state=state, limit=2000):
                batch.append(dict(
                    category="identity",
                    entity_type=item["kind"],
                    bookmaker=item["bookmaker"],
                    source=item["source"],
                    sport=item["sport"],
                    native_identifiers={"kind": item["kind"], "native": item["native"]},
                    raw_labels={"native": item["native"]},
                    suggested_canonical=item["canonical"],
                    existing_evidence=item.get("evidence") or {},
                    reason=item.get("reason") or state.lower(),
                    impact_score=10.0 if state == "QUARANTINED" else 2.0,
                    dedup_key=f"identity|{item['kind']}|{item['bookmaker']}|{item['source']}|{item['sport']}|{item['native']}",
                    now=now,
                ))
        if not batch:
            return 0
        self.submit_many(batch, now=now)
        return len(batch)

    def list_proposals(
        self,
        *,
        category: str | None = None,
        bookmaker: str | None = None,
        status: str | None = None,
        limit: int = 500,
        as_of: float | None = None,
    ) -> list[dict[str, Any]]:
        c = self._connect()
        try:
            clauses = []
            params: list[Any] = []
            if category:
                clauses.append("category=?")
                params.append(category)
            if bookmaker:
                clauses.append("bookmaker=?")
                params.append(bookmaker)
            if status:
                if as_of is not None and status in ("pending", "deferred", "quarantined", "archived", "undated"):
                    clauses.append(f"({_REVIEW_STATUS})=?")
                    params.extend((as_of, as_of))
                else:
                    clauses.append("status=?")
                params.append(status)
            where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
            params.append(max(1, int(limit)))
            rows = c.execute(
                f"SELECT * FROM review_proposal{where} "
                "ORDER BY impact_score DESC, observation_count DESC, created_at ASC LIMIT ?",
                params,
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["native_identifiers"] = json.loads(d.pop("native_identifiers_json") or "{}")
                d["raw_labels"] = json.loads(d.pop("raw_labels_json") or "{}")
                d["alternative_candidates"] = json.loads(d.pop("alternative_candidates_json") or "[]")
                d["existing_evidence"] = json.loads(d.pop("existing_evidence_json") or "{}")
                d["fixture_examples"] = json.loads(d.pop("examples_json") or "[]")
                out.append(d)
            return out
        finally:
            c.close()

    def stats(self, *, as_of: float | None = None) -> dict[str, Any]:
        """Bez as_of vráti pôvodnú účtovnú bilanciu pre audit importov."""
        c = self._connect()
        try:
            view = _REVIEW_STATUS if as_of is not None else "status"
            rows = c.execute(
                f"SELECT category, {view} AS status, COUNT(*) AS cnt FROM review_proposal GROUP BY 1, 2",
                (as_of, as_of) if as_of is not None else (),
            ).fetchall()
            by_cat: dict[str, dict[str, int]] = {cat: {} for cat in CATEGORIES}
            total = 0
            pending = 0
            for r in rows:
                by_cat.setdefault(r["category"], {})[r["status"]] = int(r["cnt"])
                total += int(r["cnt"])
                if r["status"] == "pending" or (as_of is None and r["status"] in ("deferred", "quarantined")):
                    pending += int(r["cnt"])
            stats = {"total": total, "pending": pending, "by_category": by_cat}
            if as_of is not None:
                stats["archived"] = by_cat["identity"].get("archived", 0)
                stats["undated"] = by_cat["identity"].get("undated", 0)
                stats["unresolved"] = pending + stats["archived"] + stats["undated"] + sum(
                    counts.get("deferred", 0) + counts.get("quarantined", 0) for counts in by_cat.values())
            return stats
        finally:
            c.close()

    def existing_keys(self, keys: list[str]) -> set[str]:
        """Len kľúče aktuálnych zápasov; zahŕňa aj rozhodnuté návrhy."""
        c = self._connect()
        try:
            rows = c.execute("SELECT dedup_key FROM review_proposal WHERE dedup_key IN "
                             "(SELECT value FROM json_each(?))", (_json_compact(keys),))
            return {r[0] for r in rows}
        finally:
            c.close()

    def audit_log(self, *, limit: int = 100) -> list[dict[str, Any]]:
        c = self._connect()
        try:
            rows = c.execute(
                "SELECT * FROM review_audit ORDER BY at DESC, id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["detail"] = json.loads(d.pop("detail_json") or "{}")
                out.append(d)
            return out
        finally:
            c.close()

    def export_xlsx(
        self,
        *,
        category: str | None = None,
        bookmaker: str | None = None,
        status: str | None = "pending",
        limit: int = 5000,
        as_of: float | None = None,
    ) -> bytes:
        """Exportuje filtrované návrhy do bezpečného `.xlsx` zošita."""
        items = self.list_proposals(category=category, bookmaker=bookmaker, status=status, limit=limit,
                                    as_of=as_of)
        flat_rows = []
        for it in items:
            flat_rows.append({
                "proposal_id": it["proposal_id"],
                "decision_revision": str(it["decision_revision"]),
                "category": it["category"],
                "entity_type": it["entity_type"],
                "sport": it["sport"],
                "competition": it["competition"],
                "bookmaker": it["bookmaker"],
                "source": it["source"],
                "native_identifiers": _json_compact(it["native_identifiers"]),
                "raw_labels": _json_compact(it["raw_labels"]),
                "suggested_canonical": it["suggested_canonical"],
                "alternative_candidates": ", ".join(str(x) for x in it["alternative_candidates"]),
                "existing_evidence": _json_compact(it["existing_evidence"]),
                "reason": it["reason"],
                "fixture_examples": _json_compact(it["fixture_examples"]),
                "current_status": it["status"],
                "observation_count": str(it["observation_count"]),
                "impact_score": f"{it['impact_score']:.2f}",
                "decision": "",
                "corrected_canonical": "",
                "research_evidence": "",
                "reviewer_notes": "",
            })
        return review_xlsx.export_proposals_xlsx(flat_rows)

    def preview_import(self, xlsx_bytes: bytes) -> dict[str, Any]:
        """Čisto read-only validácia a náhľad XLSX importu (NIKDY nemutuje DB!)."""
        rows = review_xlsx.parse_proposals_xlsx(xlsx_bytes)
        import_hash = hashlib.sha256(xlsx_bytes).hexdigest()

        valid_changes: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        invalid_rows: list[dict[str, Any]] = []
        already_resolved: list[dict[str, Any]] = []
        skipped_unresolved: list[dict[str, Any]] = []
        expected_effects: list[dict[str, Any]] = []

        # Detekcia duplicitných proposal_id v rámci jedného importu
        seen_ids: dict[str, tuple[int, str]] = {}
        dup_ids: set[str] = set()
        for r in rows:
            pid = r.get("proposal_id", "")
            dec = r.get("decision", "").lower()
            if pid in seen_ids:
                dup_ids.add(pid)
            else:
                seen_ids[pid] = (r["_row_num"], dec)

        c = self._connect()
        try:
            already_applied = c.execute(
                "SELECT applied_at, author, applied_count FROM review_import_log WHERE import_hash=?",
                (import_hash,),
            ).fetchone()
            for r in rows:
                rnum = r["_row_num"]
                pid = r.get("proposal_id", "")
                dec = r.get("decision", "").strip().lower()
                if not dec:
                    skipped_unresolved.append({"row": rnum, "proposal_id": pid})
                    continue
                if not pid:
                    invalid_rows.append({"row": rnum, "error": "missing_proposal_id"})
                    continue
                if pid in dup_ids:
                    conflicts.append({"row": rnum, "proposal_id": pid, "error": "duplicate_proposal_in_file"})
                    continue
                try:
                    file_rev = int(r.get("decision_revision", ""))
                except ValueError:
                    invalid_rows.append({"row": rnum, "proposal_id": pid, "error": "invalid_decision_revision"})
                    continue

                db_row = c.execute("SELECT * FROM review_proposal WHERE proposal_id=?", (pid,)).fetchone()
                if db_row is None:
                    invalid_rows.append({"row": rnum, "proposal_id": pid, "error": "unknown_proposal_id"})
                    continue

                cat = db_row["category"]
                if r.get("category", "") and r.get("category") != cat:
                    invalid_rows.append({"row": rnum, "proposal_id": pid, "error": "category_mismatch"})
                    continue
                if dec not in ALLOWED_DECISIONS[cat]:
                    invalid_rows.append({
                        "row": rnum, "proposal_id": pid,
                        "error": f"invalid_decision_for_{cat}:{dec}",
                    })
                    continue
                corrected = r.get("corrected_canonical", "").strip()
                if dec == "correct" and not corrected:
                    invalid_rows.append({"row": rnum, "proposal_id": pid, "error": "corrected_canonical_required"})
                    continue

                db_rev = int(db_row["decision_revision"])
                db_status = db_row["status"]
                if file_rev != db_rev:
                    if db_status not in ("pending", "deferred"):
                        already_resolved.append({
                            "row": rnum, "proposal_id": pid,
                            "file_revision": file_rev, "db_revision": db_rev,
                            "db_status": db_status, "db_decision": db_row["decision"],
                        })
                    else:
                        conflicts.append({
                            "row": rnum, "proposal_id": pid,
                            "error": "stale_revision",
                            "file_revision": file_rev, "db_revision": db_rev,
                        })
                    continue

                if db_status not in ("pending", "deferred"):
                    already_resolved.append({
                        "row": rnum, "proposal_id": pid,
                        "file_revision": file_rev, "db_revision": db_rev,
                        "db_status": db_status, "db_decision": db_row["decision"],
                    })
                    continue

                target_canon = corrected if dec == "correct" else db_row["suggested_canonical"]
                change = {
                    "row": rnum,
                    "proposal_id": pid,
                    "category": cat,
                    "entity_type": db_row["entity_type"],
                    "bookmaker": db_row["bookmaker"],
                    "source": db_row["source"],
                    "sport": db_row["sport"],
                    "decision_revision": db_rev,
                    "decision": dec,
                    "target_canonical": target_canon,
                    "research_evidence": r.get("research_evidence", "").strip(),
                    "reviewer_notes": r.get("reviewer_notes", "").strip(),
                }
                valid_changes.append(change)
                expected_effects.append({
                    "proposal_id": pid,
                    "category": cat,
                    "effect": (
                        f"registry:{dec}->{target_canon}" if cat == "identity"
                        else f"classification_rule:{dec}->{target_canon}" if cat == "market_classification"
                        else f"anomaly_resolution:{dec} (odds_unchanged)"
                    ),
                })
        finally:
            c.close()

        return {
            "import_hash": import_hash,
            "already_applied": bool(already_applied is not None),
            "valid_changes": valid_changes,
            "conflicts": conflicts,
            "invalid_rows": invalid_rows,
            "already_resolved": already_resolved,
            "skipped_unresolved": skipped_unresolved,
            "expected_effects": expected_effects,
            "summary": {
                "total_rows": len(rows),
                "valid": len(valid_changes),
                "conflicts": len(conflicts),
                "invalid": len(invalid_rows),
                "already_resolved": len(already_resolved),
                "skipped_unresolved": len(skipped_unresolved),
            },
        }

    def apply_import(
        self,
        xlsx_bytes: bytes,
        *,
        author: str,
        confirm: bool = False,
        expected_hash: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Transakčne a idempotentne aplikuje validovaný XLSX import po explicitnom potvrdení."""
        if not confirm:
            raise ValueError("apply_import vyžaduje explicitné confirm=True po kontrole náhľadu")
        if not isinstance(author, str) or not author.strip():
            raise ValueError("author musí byť neprázdny")

        preview = self.preview_import(xlsx_bytes)
        ihash = preview["import_hash"]
        if expected_hash and expected_hash != ihash:
            raise ValueError("import_hash_mismatch: súbor sa zmenil od náhľadu")
        if preview["already_applied"]:
            return {"idempotent_replay": True, "import_hash": ihash, "applied": 0, "preview": preview}

        t = time.time() if now is None else float(now)
        applied_ids: list[str] = []
        identity_actions: list[dict[str, Any]] = []
        c = self._connect()
        try:
            c.execute("BEGIN IMMEDIATE")
            # Re-check idempotencie pod zámkom
            if c.execute("SELECT 1 FROM review_import_log WHERE import_hash=?", (ihash,)).fetchone():
                c.execute("COMMIT")
                return {"idempotent_replay": True, "import_hash": ihash, "applied": 0, "preview": preview}

            for ch in preview["valid_changes"]:
                pid = ch["proposal_id"]
                db_row = c.execute("SELECT * FROM review_proposal WHERE proposal_id=?", (pid,)).fetchone()
                if db_row is None or int(db_row["decision_revision"]) != int(ch["decision_revision"]):
                    continue
                if db_row["status"] not in ("pending", "deferred"):
                    continue
                dec = ch["decision"]
                new_status = {
                    "approve": "approved",
                    "reject": "rejected",
                    "correct": "corrected",
                    "distinct": "distinct",
                    "defer": "deferred",
                    "quarantine": "quarantined",
                    "revoke": "revoked",
                    "confirm_genuine": "approved",
                    "reject_false_arb": "rejected",
                }[dec]
                old_rev = int(db_row["decision_revision"])
                new_rev = old_rev + 1
                c.execute(
                    "UPDATE review_proposal SET status=?, decision_revision=?, decision=?, "
                    "corrected_canonical=?, research_evidence=?, reviewer_notes=?, "
                    "decided_by=?, decided_at=? WHERE proposal_id=?",
                    (new_status, new_rev, dec, ch["target_canonical"] if dec == "correct" else None,
                     ch["research_evidence"], ch["reviewer_notes"], author, t, pid),
                )
                c.execute(
                    "INSERT INTO review_audit(at, proposal_id, action, author, old_revision, new_revision, detail_json) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (t, pid, f"import:{dec}", author, old_rev, new_rev, _json_compact(ch)),
                )
                applied_ids.append(pid)

                if db_row["category"] == "identity":
                    nat = json.loads(db_row["native_identifiers_json"] or "{}")
                    identity_actions.append({
                        "decision": dec,
                        "kind": nat.get("kind") or db_row["entity_type"],
                        "bookmaker": db_row["bookmaker"],
                        "source": db_row["source"],
                        "sport": db_row["sport"],
                        "native": nat.get("native") or "",
                        "canonical": ch["target_canonical"],
                        "evidence": ch["research_evidence"] or ch["reviewer_notes"] or f"review_import:{pid}",
                    })

            c.execute(
                "INSERT INTO review_import_log(import_hash, applied_at, author, applied_count, summary_json) "
                "VALUES(?,?,?,?,?)",
                (ihash, t, author, len(applied_ids), _json_compact(preview["summary"])),
            )
            c.execute("COMMIT")
        except Exception:
            try:
                c.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            c.close()

        # Propagácia schválených / zamietnutých `identity` rozhodnutí do typovaného registra `match_store`
        registry_effects: list[dict[str, Any]] = []
        if self._registry_path is not None and self._registry_path.exists():
            for act in identity_actions:
                if not act["native"] or act["kind"] not in match_store.VERIFIED_KINDS:
                    continue
                dec = act["decision"]
                if dec in ("approve", "correct") and act["canonical"]:
                    res = match_store.recover_mapping(
                        self._registry_path, act["kind"], act["bookmaker"], act["source"],
                        act["sport"], act["native"], act["canonical"],
                        author=author, provenance="manual_review:xlsx_import",
                        reason=act["evidence"], now=t,
                    )
                    registry_effects.append({"key": act["native"], "action": dec, "result": res})
                elif dec in ("reject", "distinct"):
                    res = match_store.reject_mapping(
                        self._registry_path, act["kind"], act["bookmaker"], act["source"],
                        act["sport"], act["native"],
                        reason=act["evidence"], author=author, canonical=act["canonical"], now=t,
                    )
                    registry_effects.append({"key": act["native"], "action": dec, "result": res})
                elif dec in ("quarantine", "revoke"):
                    res = match_store.quarantine_mapping(
                        self._registry_path, act["kind"], act["bookmaker"], act["source"],
                        act["sport"], act["native"],
                        reason=act["evidence"], author=author, cascade=True, now=t,
                    )
                    registry_effects.append({"key": act["native"], "action": dec, "result": res})

        return {
            "idempotent_replay": False,
            "import_hash": ihash,
            "applied": len(applied_ids),
            "applied_ids": applied_ids,
            "registry_effects": registry_effects,
            "preview": preview,
        }


def register_review_routes(routes, queue: ReviewQueue, *, registry_path: str | os.PathLike | None = None) -> None:
    """Zaregistruje `/api/review/*` a `/api/identity/learning` na Wave 0 `RouteRegistry`."""
    reg = getattr(routes, "routes", routes)
    reg_path = Path(registry_path) if registry_path is not None else queue._registry_path
    review_js_path = Path(__file__).resolve().parent / "inspector" / "static" / "review.js"

    def _get_ui_js(_query, _headers=None):
        if not review_js_path.exists():
            return 404, {"error": "review_js_missing"}
        return 200, review_js_path.read_bytes(), "text/javascript; charset=utf-8", {}

    def _get_queue(query, _headers=None):
        cat = query.get("category") or None
        book = query.get("bookmaker") or None
        status = query.get("status") or "pending"
        now = time.time()
        return 200, {
            "stats": queue.stats(as_of=now),
            "proposals": queue.list_proposals(category=cat, bookmaker=book,
                                              status=None if status == "all" else status, as_of=now),
            "audit": queue.audit_log(limit=50),
        }

    def _get_learning(_query, _headers=None):
        if reg_path is None or not reg_path.exists():
            return 200, {"available": False, "states": {}, "activity": []}
        by_state = {
            st: match_store.list_mapping_states(reg_path, state=st, limit=200)
            for st in match_store.MAPPING_STATES
        }
        return 200, {
            "available": True,
            "counts": {st: len(v) for st, v in by_state.items()},
            "states": by_state,
            "activity": match_store.recent_learning_activity(reg_path, limit=100),
        }

    def _get_export(query, _headers=None):
        cat = query.get("category") or None
        book = query.get("bookmaker") or None
        status = query.get("status") or "pending"
        data = queue.export_xlsx(category=cat, bookmaker=book,
                                 status=None if status == "all" else status, as_of=time.time())
        fname = f"surebet-review-{cat or 'all'}.xlsx"
        return 200, data, review_xlsx.XLSX_MIME, {
            "Content-Disposition": f'attachment; filename="{fname}"',
        }

    def _post_submit(body, _query, _headers=None):
        if not isinstance(body, dict):
            return 400, {"error": "json_object_required"}
        try:
            res = queue.submit(
                category=body["category"],
                entity_type=body.get("entity_type", "unknown"),
                bookmaker=body.get("bookmaker", ""),
                source=body.get("source", ""),
                sport=body.get("sport", ""),
                competition=body.get("competition", ""),
                native_identifiers=body.get("native_identifiers"),
                raw_labels=body.get("raw_labels"),
                suggested_canonical=body.get("suggested_canonical", ""),
                alternative_candidates=body.get("alternative_candidates") or (),
                existing_evidence=body.get("existing_evidence"),
                reason=body.get("reason", ""),
                fixture_example=body.get("fixture_example"),
                impact_score=float(body.get("impact_score", 1.0)),
                dedup_key=body.get("dedup_key"),
            )
            return 200, res
        except (KeyError, ValueError, TypeError) as exc:
            return 400, {"error": str(exc)}

    def _post_preview(raw_body, _query, _headers=None):
        try:
            return 200, queue.preview_import(raw_body)
        except review_xlsx.UnsafeSpreadsheetError as exc:
            return 400, {"error": f"unsafe_spreadsheet:{exc}"}

    def _post_apply(raw_body, query, _headers=None):
        confirm = (query.get("confirm") or "0") in ("1", "true", "yes")
        author = query.get("author") or "operator"
        expected_hash = query.get("expected_hash")
        if not expected_hash:
            return 400, {"error": "expected_hash_required: použite import_hash z náhľadu"}
        try:
            return 200, queue.apply_import(
                raw_body, author=author, confirm=confirm, expected_hash=expected_hash,
            )
        except (review_xlsx.UnsafeSpreadsheetError, ValueError) as exc:
            return 400, {"error": str(exc)}

    def _post_ingest_evidence(body, _query, _headers=None):
        if not isinstance(body, dict):
            return 400, {"error": "json_object_required"}
        bk = str(body.get("bookmaker") or "").strip()
        items = body.get("items")
        if not bk or not isinstance(items, list):
            return 400, {"error": "bookmaker_and_items_required"}
        src = str(body.get("source") or "prematch")
        n = submit_adapter_review_evidence(queue, bk, items, source=src)
        return 200, {"ok": True, "submitted": n, "stats": queue.stats(as_of=time.time())}

    reg.add_get("/api/review/ui.js", _get_ui_js)
    reg.add_get("/api/review/queue", _get_queue)
    reg.add_get("/api/review/export.xlsx", _get_export)
    reg.add_get("/api/identity/learning", _get_learning)
    reg.add_post("/api/review/submit", _post_submit)
    reg.add_post("/api/review/ingest-evidence", _post_ingest_evidence)
    reg.add_post("/api/review/import/preview", _post_preview, raw_body=True)
    reg.add_post("/api/review/import/apply", _post_apply, raw_body=True)


def _canonical_bookmaker(name: str) -> str:
    """Technické meno producenta (`fortuna`, ops názov, kľúč stránky) -> kanonická stávkovka z registra.
    Neznáme meno ostáva nedotknuté – nič sa nevymýšľa."""
    try:
        from .ingestion import registry
        for key, info in registry.infos().items():
            if str(name).casefold() in (key.casefold(), info.bookmaker.casefold()):
                return info.bookmaker
    except Exception:  # noqa: BLE001 – chýbajúci register nesmie zhodiť sync dôkazov
        pass
    return name


def _row_labels(row: Mapping[str, Any]) -> dict[str, Any]:
    """Natívne označenia z riadku dôkazu: adaptéry ich nesú v troch tvaroch – dict, list mien
    (`raw_labels`) alebo zoznam vzoriek (`sample_names`/`sample_selections`)."""
    labels = row.get("raw_labels")
    if isinstance(labels, Mapping):
        return dict(labels)
    out: dict[str, Any] = {}
    if isinstance(labels, (list, tuple)) and labels:
        out["labels"] = [str(x) for x in labels[:12]]
    names = row.get("sample_names")
    if isinstance(names, (list, tuple)) and names:
        out["sample_names"] = [str(x) for x in names[:3]]
    sels = row.get("sample_selections")
    if isinstance(sels, (list, tuple)) and sels:
        out["sample_selections"] = [str(x) for x in sels[:6]]
    if row.get("raw_name") and "labels" not in out:
        out["name"] = str(row["raw_name"])
    return out


def _adapter_review_payloads(
    bookmaker: str,
    items: Iterable[dict[str, Any]],
    *,
    source: str = "prematch",
    now: float | None = None,
) -> list[dict[str, Any]]:
    payloads: list[dict[str, Any]] = []
    for row in items or ():
        if not isinstance(row, dict):
            continue
        sport_raw = str(row.get("sport_raw") or "")
        sport = str(row.get("sport") or row.get("sport_id") or sport_raw)
        type_id = str(row.get("type_id") or row.get("native_type_id") or row.get("game_id")
                      or row.get("market_type") or "")
        period = str(row.get("period") or row.get("period_hint") or "")
        reason = str(row.get("reason") or row.get("note") or "unclassified")
        samples = row.get("sample_names")
        name = str(row.get("name") or row.get("market_name") or row.get("raw_name")
                   or (samples[0] if isinstance(samples, (list, tuple)) and samples else "")
                   or row.get("sample_name") or type_id)
        occ = int(row.get("occurrences") or row.get("count") or 1)
        dedup_key = str(row.get("dedup_key") or "") or (
            f"market|{bookmaker}|{source}|{sport_raw or sport}|{type_id}|{period}|{reason}")
        examples = row.get("examples") or row.get("sample_events") or row.get("fixture_examples") or []
        first_ex = examples[0] if isinstance(examples, list) and examples else None
        native_ids: dict[str, Any] = {"type_id": type_id, "period": period}
        if sport_raw:
            native_ids["sport_raw"] = sport_raw
        for key in ("native_event_id", "native_market_id", "fixture_count", "fixtures_seen"):
            val = row.get(key)
            if val is not None and not isinstance(val, (list, tuple, dict)):
                native_ids[key] = val
        labels = _row_labels(row)
        if name and "name" not in labels:
            labels["name"] = name
        labels["reason"] = reason
        payloads.append(dict(
            category="market_classification",
            entity_type="market",
            bookmaker=bookmaker,
            source=str(row.get("source") or source),
            sport=sport,
            native_identifiers=native_ids,
            raw_labels=labels,
            existing_evidence={"occurrences": occ, "sample": row},
            reason=reason,
            fixture_example=first_ex if isinstance(first_ex, dict) else ({"example": first_ex} if first_ex else None),
            impact_score=float(max(1, occ)),
            dedup_key=dedup_key,
            now=now,
        ))
    return payloads


def submit_adapter_review_evidence(
    queue: ReviewQueue,
    bookmaker: str,
    items: Iterable[dict[str, Any]],
    *,
    source: str = "prematch",
    now: float | None = None,
) -> int:
    """Zjednotí zoskupené dôkazy neklasifikovaných trhov z adaptérov (Fortuna, Nike, Stake, Tipos,
    SYNOTtip, Tipsport) a uloží ich do zdieľanej `ReviewQueue` pod kategóriou `market_classification`.
    Natívne identifikátory (`type_id`/`game_id`/`native_type_id`, `period`/`period_hint`, `sport_raw`,
    natívne ID zápasu/trhu) a natívne označenia musia prejsť do XLSX exportu – reviewer rozhoduje
    podľa nich, nie podľa preložených mien. `dedup_key` od adaptéra má prednosť (nesie natívny rozsah
    vrátane `sport_raw`), inak sa odvodí z natívnych identifikátorov."""
    payloads = _adapter_review_payloads(bookmaker, items, source=source, now=now)
    if not payloads:
        return 0
    if hasattr(queue, "submit_many"):
        queue.submit_many(payloads, now=now)
    else:
        for spec in payloads:
            queue.submit(**spec)
    return len(payloads)


def _evidence_items(data: Mapping[str, Any] | None) -> list:
    items = (data or {}).get("market_review") or (data or {}).get("review_evidence")
    return list(items) if isinstance(items, list) and items else []


def _collect_one(seen: set[tuple[str, str]], out: list[dict[str, Any]], book_key: str, items: list,
                 *, now: float | None) -> None:
    """Jeden producent (kanonická stávkovka) x zdroj prematch; v rámci jedného sync prechodu sa
    neopakuje – ops-file `fortuna` a stránka brány s `bookmaker=FortunaSK` sú ten istý producent."""
    key = str(book_key or "").strip()
    if not key or not items:
        return
    canon = _canonical_bookmaker(key)
    if (canon.casefold(), "prematch") in seen:
        return
    seen.add((canon.casefold(), "prematch"))
    out.extend(_adapter_review_payloads(canon, items, source="prematch", now=now))


def sync_ops_review_evidence(
    ops_snapshot: Mapping[str, Any] | None,
    queue: ReviewQueue,
    *,
    now: float | None = None,
) -> int:
    """Extrahuje `market_review`/`review_evidence` z `OpsMonitor` snímky a uloží ich do spoločnej
    `ReviewQueue` bez akýchkoľvek dodatočných požiadaviek na stávkovky (v jednej WAL transakcii).

    Pokrýva všetky tri produkčné tvary ops riadkov:
    1. HTTP riadok brány (`summary.sites.<site>.package.market_review` po `summarize()`;
       stránka nesie kanonickú stávkovku vo svojom poli `bookmaker`).
    2. HTTP riadok kolektora s vlastným statusom (`summary.raw` – generické nestovanie pre
       nie-bránové statusy; priamo `raw.market_review` alebo `raw.bookmakers.<key>.adapter...`).
    3. ops-file riadok (`ingest_status.json` runtime zberača: dôkazy vybrané `OpsMonitor`
       do `summary.adapter_review`, fallback `summary.bookmakers.<key>.adapter`)."""
    if not isinstance(ops_snapshot, Mapping):
        return 0
    batch: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def from_container(container: Mapping[str, Any], fallback_key: str) -> None:
        """Dôkazy v jednom statuse: priamo, v `adapter`, alebo vnorené v `bookmakers.<key>`."""
        items = _evidence_items(container)
        if items:
            _collect_one(seen, batch, fallback_key, items, now=now)
        adapter = container.get("adapter")
        if not items and isinstance(adapter, Mapping):
            items = _evidence_items(adapter)
            if items:
                _collect_one(seen, batch, fallback_key, items, now=now)
        books = container.get("bookmakers")
        if isinstance(books, Mapping):
            for bkey, bdata in books.items():
                if not isinstance(bdata, Mapping):
                    continue
                b_items = _evidence_items(bdata)
                if not b_items and isinstance(bdata.get("adapter"), Mapping):
                    b_items = _evidence_items(bdata["adapter"])
                if b_items:
                    _collect_one(seen, batch, str(bkey), b_items, now=now)

    for ep in (ops_snapshot.get("ops") or ()):
        if not isinstance(ep, Mapping) or not ep.get("reachable", ep.get("ok")):
            continue
        name = str(ep.get("name") or "").strip()
        data = ep.get("summary") if ep.get("summary") is not None else ep.get("data")
        if not isinstance(data, Mapping) or not name:
            continue
        # 1. Brána: rozobrané stránky (kanonická stávkovka z poľa `bookmaker`, kľúč stránky je fallback)
        sites = data.get("sites")
        if isinstance(sites, Mapping):
            for site, sdata in sites.items():
                if not isinstance(sdata, Mapping):
                    continue
                items = _evidence_items(sdata)
                if not items and isinstance(sdata.get("package"), Mapping):
                    items = _evidence_items(sdata["package"])
                if items:
                    book = str(sdata.get("bookmaker") or site).strip()
                    _collect_one(seen, batch, book, items, now=now)
        # 2. Generické nestovanie nie-bránového HTTP statusu
        raw = data.get("raw")
        if isinstance(raw, Mapping):
            from_container(raw, name)
        # 3. ops-file: vybrané dôkazy adaptéra alebo celý runtime kontajner
        direct = data.get("adapter_review")
        if isinstance(direct, list) and direct:
            _collect_one(seen, batch, name, direct, now=now)
        from_container(data, name)

    if not batch:
        return 0
    if hasattr(queue, "submit_many"):
        queue.submit_many(batch, now=now)
    else:
        for spec in batch:
            queue.submit(**spec)
    return len(batch)
