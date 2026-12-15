"""BetTracker Pro: Readiness Center ("Centrum pripravenosti", Idea #4).

Read-only status & remediation report combining:
  - MANUAL vs backup-verified mode (automated betting strictly OFF)
  - Backup metadata & restore-verification readiness (delegating to
    `bettracker_backup.inspect_backup_readiness` when available, with strict
    sidecar-free fallback inspection of `backup_dir` / active `Ledger` backup)
  - Account statement freshness, payout_verified rules, policies, open reviews,
    and unknown tickets
  - Concrete, prioritized Slovak remediation steps and target UI links.

NEVER weakens or bypasses `Ledger.backed_up(now)` or backup verification checks.
"""
from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

from .bettracker_reports import US
from .bettracker_views import last_seq

_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
_DARWIN_SYSTEM_SYMLINKS = (
    {Path("/tmp"): "private/tmp", Path("/var"): "private/var"}
    if sys.platform == "darwin"
    else {}
)


def _safe_int(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    return None


def _is_allowed_system_symlink(path: Path) -> bool:
    expected = _DARWIN_SYSTEM_SYMLINKS.get(path)
    if expected is None:
        return False
    try:
        return os.readlink(path) == expected
    except OSError:
        return False


def _has_forbidden_symlink_component(path: Path) -> bool:
    cur = Path(path).absolute()
    while True:
        if cur.is_symlink() and not _is_allowed_system_symlink(cur):
            return True
        if cur.parent == cur:
            break
        cur = cur.parent
    return False


def _has_sqlite_sidecar(path: Path) -> bool:
    for suffix in _SIDECAR_SUFFIXES:
        side = Path(str(path) + suffix)
        if side.exists() or side.is_symlink():
            return True
    return False


def _stray_sidecars_in_dir(bdir: Path) -> list[str]:
    found = []
    try:
        for p in sorted(bdir.iterdir()):
            if any(p.name.endswith(suf) for suf in _SIDECAR_SUFFIXES):
                found.append(p.name)
    except OSError:
        pass
    return found


def _inspect_ledger_backup_fallback(
    backup_dir: Path | None,
    *,
    now_us: int,
    backed_up: bool,
    active_backup: Path | None = None,
    max_age_hours: int = 36,
) -> dict:
    """Strict read-only fallback metadata inspection when bettracker_backup is unavailable."""
    if backup_dir is None:
        return {
            "configured": False,
            "backup_dir_ok": False,
            "verified": False,
            "latest_filename": None,
            "verified_at_us": None,
            "age_seconds": None,
            "last_seq": None,
            "size_bytes": None,
            "sha256_prefix": None,
            "verify_status": "not_configured",
            "verify_error": "Argument --bettracker-backups nie je nastavený.",
            "verified_count": 0,
            "max_age_hours": max_age_hours,
            "remediation": [
                "Nastav súkromný adresár (0700) cez --bettracker-backups mimo pracovného repozitára.",
                "Spusti overenú zálohu (surebet-bettracker-backup) a reštartuj Inspector s --bettracker-backups.",
            ],
        }

    bdir = Path(backup_dir)
    dir_ok = False
    dir_err = None
    try:
        if _has_forbidden_symlink_component(bdir):
            dir_err = "Cesta záloh alebo jej nadradený adresár obsahuje zakázaný symlink."
        elif not bdir.exists():
            dir_err = "Adresár záloh neexistuje."
        elif bdir.is_symlink() or not bdir.is_dir():
            dir_err = "Cesta záloh nie je regulárny adresár (symlink zakázaný)."
        else:
            st = bdir.lstat()
            if st.st_uid != os.geteuid() or (stat.S_IMODE(st.st_mode) != 0o700):
                dir_err = "Adresár záloh musí patriť vlastníkovi a mať práva presne 0700."
            else:
                dir_ok = True
    except OSError as exc:
        dir_err = f"Adresár záloh nie je čitateľný ({type(exc).__name__})."

    if not dir_ok:
        return {
            "configured": True,
            "backup_dir_ok": False,
            "verified": False,
            "latest_filename": None,
            "verified_at_us": None,
            "age_seconds": None,
            "last_seq": None,
            "size_bytes": None,
            "sha256_prefix": None,
            "verify_status": "dir_invalid",
            "verify_error": dir_err,
            "verified_count": 0,
            "max_age_hours": max_age_hours,
            "remediation": [
                "Skontroluj existenciu a práva 0700 pre adresár --bettracker-backups.",
                "Po oprave spusti overenú zálohu (surebet-bettracker-backup).",
            ],
        }

    candidates = []
    try:
        for p in sorted(bdir.iterdir()):
            if p.is_symlink() or not p.is_file():
                continue
            if p.suffix not in (".sqlite", ".sqlite3", ".db"):
                continue
            sidecar = p.with_name(p.name + ".sha256")
            if not sidecar.is_file() or sidecar.is_symlink():
                continue
            try:
                st = p.stat()
                candidates.append((st.st_mtime_ns, p, sidecar, st.st_size))
            except OSError:
                continue
    except OSError:
        candidates = []

    if active_backup is not None and active_backup.is_file():
        sidecar = active_backup.with_name(active_backup.name + ".sha256")
        if sidecar.is_file() and all(c[1] != active_backup for c in candidates):
            try:
                st = active_backup.stat()
                candidates.append((st.st_mtime_ns, active_backup, sidecar, st.st_size))
            except OSError:
                pass

    stray_sidecars = _stray_sidecars_in_dir(bdir)

    if not candidates:
        if stray_sidecars:
            return {
                "configured": True,
                "backup_dir_ok": True,
                "verified": False,
                "latest_filename": None,
                "verified_at_us": None,
                "age_seconds": None,
                "last_seq": None,
                "size_bytes": None,
                "sha256_prefix": None,
                "verify_status": "sidecar_rejected",
                "verify_error": f"V adresári záloh sa nachádzajú zakázané SQLite sidecary: {', '.join(stray_sidecars)}.",
                "verified_count": 0,
                "max_age_hours": max_age_hours,
                "remediation": [
                    "Odstráň cudzie -wal/-shm/-journal súbory z adresára záloh a spusti overenú zálohu.",
                ],
            }
        return {
            "configured": True,
            "backup_dir_ok": True,
            "verified": False,
            "latest_filename": None,
            "verified_at_us": None,
            "age_seconds": None,
            "last_seq": None,
            "size_bytes": None,
            "sha256_prefix": None,
            "verify_status": "missing",
            "verify_error": "V adresári záloh zatiaľ nie je žiadna overená záloha so sidecarom .sha256.",
            "verified_count": 0,
            "max_age_hours": max_age_hours,
            "remediation": [
                "Spusti overenú zálohu (surebet-bettracker-backup) a skontroluj výsledok overenia.",
            ],
        }

    candidates.sort(key=lambda item: (item[0], item[1].name))
    mtime_ns, latest_path, sidecar_path, size_bytes = candidates[-1]
    verified_at_us = mtime_ns // 1000
    age_s = max(0, (int(now_us) - verified_at_us) // US)

    meta = {}
    verify_error = None
    verify_status = "ok"
    if _has_sqlite_sidecar(latest_path) or stray_sidecars:
        verify_status = "sidecar_rejected"
        verify_error = "V adresári záloh sa nachádza zakázaný SQLite sidecar (-wal/-shm/-journal)."
    else:
        try:
            meta = json.loads(sidecar_path.read_text(encoding="utf-8"))
            if not isinstance(meta, dict):
                verify_status = "invalid_manifest"
                verify_error = "Manifest .sha256 má neplatný tvar."
            elif meta.get("size") is not None and int(meta["size"]) != size_bytes:
                verify_status = "size_mismatch"
                verify_error = "Veľkosť zálohy nesedí s manifestom .sha256."
        except (OSError, ValueError, TypeError):
            verify_status = "invalid_manifest"
            verify_error = "Manifest .sha256 nie je čitateľný."

    if verify_status == "ok" and age_s > max_age_hours * 3600:
        verify_status = "stale"
        verify_error = f"Posledná záloha je staršia než limit {max_age_hours} h."

    sha = str(meta.get("sha256") or "")
    last_seq_val = _safe_int(meta.get("last_seq"))
    if last_seq_val is None:
        last_seq_val = _safe_int(meta.get("seq"))
    is_verified = bool(backed_up and verify_status == "ok")
    if verify_status == "ok" and not backed_up:
        verify_status = "unverified_today"
        verify_error = "Dnešná záloha ešte nebola overená aktívnym procesom Ledger."

    remediation = []
    if not is_verified:
        remediation.append("Spusti overenú zálohu a obnovu (surebet-bettracker-backup) bez -wal/-shm/-journal súborov.")
        remediation.append("Over, že proces Inspector beží s platným --bettracker-backups adresárom.")

    return {
        "configured": True,
        "backup_dir_ok": True,
        "verified": is_verified,
        "latest_filename": latest_path.name,
        "verified_at_us": verified_at_us,
        "age_seconds": age_s,
        "last_seq": last_seq_val,
        "size_bytes": size_bytes,
        "sha256_prefix": sha[:12] if sha else None,
        "verify_status": verify_status,
        "verify_error": verify_error,
        "verified_count": len(candidates) if verify_status == "ok" else max(0, len(candidates) - 1),
        "max_age_hours": max_age_hours,
        "remediation": remediation,
    }


def _format_remediation(items) -> list[str]:
    """Normalize remediation entries (plain strings or backup-eng dicts) to list[str]."""
    out = []
    for it in items or ():
        if isinstance(it, str) and it.strip():
            out.append(it.strip())
        elif isinstance(it, dict):
            title = str(it.get("title") or "").strip()
            detail = str(it.get("detail") or "").strip()
            cmd = str(it.get("command") or "").strip()
            parts = [p for p in (title, detail) if p]
            text = " — ".join(parts) if parts else str(it.get("code") or "")
            if cmd:
                text = f"{text} ({cmd})" if text else cmd
            if text:
                out.append(text)
    return out


def backup_metadata(
    backup_dir: Path | str | None,
    *,
    now_us: int,
    backed_up: bool,
    active_backup: Path | None = None,
    db_path: Path | str | None = None,
    max_age_hours: int = 36,
) -> dict:
    """Return normalized backup metadata dict for `/v2/overview`, `/v2/daily`, and `/v2/readiness`.

    Delegates to `bettracker_backup.inspect_backup_readiness` when present, while ALWAYS
    enforcing `verified = bool(backed_up and ...)` so readiness never weakens `Ledger.backed_up`.
    """
    bdir = Path(backup_dir) if backup_dir else None
    try:
        from . import bettracker_backup as bt_backup
    except ImportError:
        bt_backup = None

    if bt_backup is not None and hasattr(bt_backup, "inspect_backup_readiness") and bdir is not None:
        try:
            raw = bt_backup.inspect_backup_readiness(
                bdir, max_age_hours=max_age_hours, now_us=int(now_us), db_path=db_path
            )
        except TypeError:
            raw = bt_backup.inspect_backup_readiness(bdir, max_age_hours=max_age_hours)
        except Exception as exc:
            err = f"Kontrola záloh zlyhala ({type(exc).__name__})."
            return {
                "configured": True,
                "backup_dir_ok": False,
                "verified": False,
                "latest_filename": None,
                "verified_at_us": None,
                "age_seconds": None,
                "last_seq": None,
                "size_bytes": None,
                "sha256_prefix": None,
                "verify_status": "error",
                "verify_error": err,
                "verified_count": 0,
                "max_age_hours": max_age_hours,
                "remediation": [
                    "Skontroluj adresár --bettracker-backups a spusti surebet-bettracker-backup status."
                ],
            }
        if isinstance(raw, dict):
            latest_ok = bool(raw.get("ready") and raw.get("verified"))
            # NEVER lower backup safety requirements: Ledger.backed_up(now) MUST also be True
            effective_verified = bool(backed_up and latest_ok)
            verify_status = str(
                raw.get("verify_status")
                or raw.get("status")
                or ("ok" if effective_verified else "unverified")
            )
            verify_error = raw.get("verify_error")
            if not verify_error and isinstance(raw.get("errors"), list) and raw["errors"]:
                verify_error = "; ".join(str(e) for e in raw["errors"])
            if latest_ok and not backed_up:
                verify_status = "unverified_today"
                verify_error = verify_error or "Dnešná záloha ešte nebola potvrdená bežiacim Ledgerom."
            remediation = _format_remediation(raw.get("remediation") or raw.get("remediation_steps"))
            if not effective_verified and not remediation:
                remediation.append("Spusti overenú zálohu (surebet-bettracker-backup) a over stav v Centre pripravenosti.")
            verified_at_us = _safe_int(raw.get("verified_at_us"))
            if verified_at_us is None and isinstance(raw.get("timestamp_us"), int):
                verified_at_us = raw["timestamp_us"]
            elif verified_at_us is None and isinstance(raw.get("timestamp"), (int, float)):
                verified_at_us = int(round(raw["timestamp"] * US))
            sha_prefix = raw.get("sha256_prefix")
            if not sha_prefix and isinstance(raw.get("sha256"), str) and raw["sha256"]:
                sha_prefix = raw["sha256"][:12]
            last_seq_val = _safe_int(raw.get("last_seq"))
            if last_seq_val is None:
                last_seq_val = _safe_int(raw.get("seq"))
            return {
                "configured": True,
                "backup_dir_ok": bool(raw.get("backup_dir_ok", raw.get("dir_ok", True))),
                "verified": effective_verified,
                "latest_filename": raw.get("latest_filename") or raw.get("filename"),
                "verified_at_us": verified_at_us,
                "age_seconds": _safe_int(raw.get("age_seconds")),
                "last_seq": last_seq_val,
                "size_bytes": _safe_int(raw.get("size_bytes")),
                "sha256_prefix": sha_prefix,
                "verify_status": verify_status,
                "verify_error": verify_error,
                "verified_count": int(raw.get("verified_count") or raw.get("total_verified_count") or 0),
                "max_age_hours": int(round(float(raw.get("max_age_hours") or max_age_hours))),
                "remediation": remediation,
            }

    return _inspect_ledger_backup_fallback(
        bdir,
        now_us=now_us,
        backed_up=backed_up,
        active_backup=active_backup,
        max_age_hours=max_age_hours,
    )


def readiness_report(
    db,
    now_us: int,
    backed_up: bool,
    *,
    backup_dir: Path | str | None = None,
    active_backup: Path | None = None,
    db_path: Path | str | None = None,
    backup_meta: dict | None = None,
    accounts_rows: list[dict] | None = None,
) -> dict:
    """Build complete Readiness Center (`GET /v2/readiness`) payload."""
    from .bettracker_accounts import accounts as _accounts_fn

    now_us = int(now_us)
    ctl = dict(db.execute("SELECT * FROM control WHERE id=1").fetchone())
    stopped = bool(ctl["stopped"])
    restore_pending = bool(ctl["restore_pending"])
    cur_seq = int(last_seq(db))

    bmeta = (
        dict(backup_meta)
        if backup_meta is not None
        else backup_metadata(
            backup_dir, now_us=now_us, backed_up=backed_up,
            active_backup=active_backup, db_path=db_path,
        )
    )
    # Never weaken safety: new exposure requires verified backup AND not stopped AND not restore_pending
    new_exposure_allowed = bool(backed_up and bmeta.get("verified") and not stopped and not restore_pending)

    if stopped:
        mode_label = "STOPPED"
    elif restore_pending:
        mode_label = "RESTORE_PENDING"
    elif new_exposure_allowed:
        mode_label = "MANUAL_BACKUP_VERIFIED"
    else:
        mode_label = "MANUAL_FACTS_ONLY"

    acc_rows = accounts_rows if accounts_rows is not None else _accounts_fn(db, now_us)

    # Open reviews count and unknown ticket count per account
    open_reviews_by_acc: dict[str, int] = {}
    for aid, cnt in db.execute(
        "SELECT account, COUNT(*) FROM reviews WHERE resolved_seq IS NULL AND account IS NOT NULL GROUP BY account"
    ):
        open_reviews_by_acc[aid] = int(cnt)
    unknown_by_acc: dict[str, int] = {}
    for aid, cnt in db.execute(
        "SELECT account, COUNT(*) FROM tickets WHERE submission IN ('unknown','legacy_unverified') GROUP BY account"
    ):
        unknown_by_acc[aid] = int(cnt)

    accounts_readiness = []
    remediation_steps = []
    prio_seq = 1

    def _add_step(code: str, title: str, action_text: str, target_view: str, target_id: str | None = None):
        nonlocal prio_seq
        remediation_steps.append({
            "priority": prio_seq,
            "code": code,
            "title": title,
            "action_text": action_text,
            "target_view": target_view,
            "target_id": target_id,
        })
        prio_seq += 1

    if restore_pending:
        _add_step(
            "restore_pending",
            "Dokončiť porovnanie účtov po obnove",
            "Porovnaj zostatky všetkých kont s aktuálnymi výpismi stávkoviek (reconcile) a potom obnov BetTracker (resume).",
            "accounts",
        )
    if stopped:
        _add_step(
            "stopped",
            "BetTracker je zastavený (STOP)",
            "Dorieš všetky neisté tikety a otvorené revízie v Centre akcií a následne spusti Obnoviť BetTracker (resume).",
            "actions",
        )
    if not bmeta["verified"]:
        rem = "; ".join(bmeta.get("remediation") or []) or "Spusti overenú dennú zálohu (--bettracker-backups)."
        _add_step(
            "backup_required",
            "Overená denná záloha nie je aktívna",
            rem,
            "readiness",
        )

    stale_accounts_count = 0
    unverified_payout_count = 0
    missing_policy_count = 0
    total_unknown_tickets = 0

    for acc in acc_rows:
        if acc.get("status") == "closed":
            continue
        aid = acc["id"]
        rules = acc.get("rules")
        has_policy = isinstance(rules, dict)
        payout_verified = bool(has_policy and rules.get("payout_verified") is True)
        max_age_s = rules.get("max_balance_age_s") if has_policy else None
        rec_us = acc.get("reconciled_us")
        age_s = max(0, (now_us - int(rec_us)) // US) if rec_us is not None else None
        statement_fresh = bool(
            rec_us is not None and (max_age_s is None or (age_s is not None and age_s <= int(max_age_s)))
        )
        open_revs = open_reviews_by_acc.get(aid, 0)
        unk_cnt = unknown_by_acc.get(aid, 0)
        total_unknown_tickets += unk_cnt

        blockers = []
        if acc.get("status") != "active":
            blockers.append({
                "code": "account_status",
                "label": f"Stav účtu je {acc.get('status')}",
                "remediation": "Po porovnaní výpisu prepni konto do stavu active.",
                "target_view": "accounts",
                "target_id": aid,
            })
        if not has_policy:
            missing_policy_count += 1
            blockers.append({
                "code": "missing_policy",
                "label": "Chýbajú pravidlá účtu",
                "remediation": "Nastav limity, kroky vkladu a pravidlá vyplácania v Kontách a pravidlách.",
                "target_view": "accounts",
                "target_id": aid,
            })
        elif not payout_verified:
            unverified_payout_count += 1
            blockers.append({
                "code": "payout_unverified",
                "label": "Nevyplnené potvrdenie pravidiel vyplácania (payout_verified)",
                "remediation": "Over skutočné pravidlá výplaty stávkovky a potvrď payout_verified v pravidlách konta.",
                "target_view": "accounts",
                "target_id": aid,
            })
        if not statement_fresh:
            stale_accounts_count += 1
            blockers.append({
                "code": "stale_statement",
                "label": "Výpis konta chýba alebo je zastaraný",
                "remediation": "Porovnaj zostatok s výpisom stávkovky (reconcile) alebo importuj výpis CSV/XLSX.",
                "target_view": "accounts",
                "target_id": aid,
            })
        if unk_cnt > 0:
            blockers.append({
                "code": "unknown_tickets",
                "label": f"{unk_cnt} neistý/é tiket(y)",
                "remediation": "Over výsledok tiketu priamo v histórii stávkovky a zapíš fakt v Centre akcií.",
                "target_view": "actions",
                "target_id": aid,
            })
        if open_revs > 0:
            blockers.append({
                "code": "open_reviews",
                "label": f"{open_revs} otvorená/é revízia/e",
                "remediation": "Skontroluj a vyrieš otvorené revízie konta.",
                "target_view": "actions",
                "target_id": aid,
            })
        h = acc.get("health") or {}
        if h.get("blocked") or h.get("needs_review"):
            blockers.append({
                "code": "profit_limit_risk",
                "label": "Aktívny signál profit-limit / gubbing rizika",
                "remediation": "Skontroluj limity stávkovky a vyrieš revíziu profit-limit prahu.",
                "target_view": "bankroll",
                "target_id": aid,
            })

        accounts_readiness.append({
            "account": aid,
            "book": acc["book"],
            "alias": acc["alias"],
            "currency": acc["currency"],
            "scale": acc["scale"],
            "status": acc["status"],
            "eligible": bool(acc.get("eligible")),
            "statement_fresh": statement_fresh,
            "reconciled_us": rec_us,
            "balance_age_seconds": age_s,
            "max_balance_age_s": max_age_s,
            "payout_verified": payout_verified,
            "has_policy": has_policy,
            "open_reviews": open_revs,
            "unknown_tickets": unk_cnt,
            "blockers": blockers,
        })

    if stale_accounts_count > 0:
        _add_step(
            "stale_statements",
            f"Zosúladiť výpisy ({stale_accounts_count} kont)",
            "Aktualizuj zostatok podľa výpisu (reconcile) alebo cez offline import CSV/XLSX výpisu.",
            "accounts",
        )
    if unverified_payout_count > 0 or missing_policy_count > 0:
        _add_step(
            "payout_rules",
            "Doplniť pravidlá a potvrdenie výplat",
            "Over pravidlá kont a nastav payout_verified=true po potvrdení výplatného modelu stávkovky.",
            "accounts",
        )
    if total_unknown_tickets > 0:
        _add_step(
            "unknown_tickets",
            f"Vyriešiť neisté tikety ({total_unknown_tickets})",
            "Otvor Centrum akcií a ručne potvrď stav každého neistého tiketu podľa dokladu.",
            "actions",
        )

    active_count = len(accounts_readiness)
    eligible_count = sum(1 for a in accounts_readiness if a["eligible"])

    checks = [
        {
            "id": "manual_mode",
            "ok": True,
            "severity": "info",
            "title": "Režim MANUAL (automatické podávanie vypnuté)",
            "detail": "Všetky tikety podáva výhradne operátor ručne; BetTracker nikdy nepodáva stávky automaticky.",
            "remediation": None,
            "target_view": "readiness",
        },
        {
            "id": "backup_verified",
            "ok": bool(bmeta["verified"]),
            "severity": "ok" if bmeta["verified"] else "high",
            "title": "Overená denná záloha a obnova",
            "detail": (
                f"Overená záloha {bmeta['latest_filename']} (seq {bmeta['last_seq']}, {bmeta['size_bytes']} B)."
                if bmeta["verified"]
                else (bmeta.get("verify_error") or "Bez overenej zálohy je povolená len evidencia známych faktov.")
            ),
            "remediation": None if bmeta["verified"] else "; ".join(bmeta.get("remediation") or []),
            "target_view": "readiness",
        },
        {
            "id": "control_state",
            "ok": not stopped and not restore_pending,
            "severity": "ok" if (not stopped and not restore_pending) else "critical",
            "title": "Prevádzkový stav knihy",
            "detail": (
                "Kniha je aktívna bez čakajúcej obnovy."
                if (not stopped and not restore_pending)
                else ("Čaká na rekonciliáciu po obnove." if restore_pending else "BetTracker je v stave STOP.")
            ),
            "remediation": None if (not stopped and not restore_pending) else "Skontroluj Centrum akcií a po vyriešení obnov prevádzku.",
            "target_view": "actions",
        },
        {
            "id": "statement_freshness",
            "ok": active_count > 0 and stale_accounts_count == 0,
            "severity": "ok" if (active_count > 0 and stale_accounts_count == 0) else "high",
            "title": "Čerstvosť výpisov účtov",
            "detail": (
                f"Všetky kontá ({active_count}) majú čerstvo zosúladený výpis."
                if (active_count > 0 and stale_accounts_count == 0)
                else (
                    "Zatiaľ nie je založené žiadne konto."
                    if active_count == 0
                    else f"{stale_accounts_count} z {active_count} kont má zastaraný alebo chýbajúci výpis."
                )
            ),
            "remediation": None if (active_count > 0 and stale_accounts_count == 0) else "Porovnaj zostatky v Kontách alebo nahraj CSV/XLSX výpis.",
            "target_view": "accounts",
        },
        {
            "id": "payout_rules",
            "ok": active_count > 0 and missing_policy_count == 0 and unverified_payout_count == 0,
            "severity": "ok" if (active_count > 0 and missing_policy_count == 0 and unverified_payout_count == 0) else "medium",
            "title": "Pravidlá kont a overené vyplácanie",
            "detail": (
                f"Spôsobilých na nové plány: {eligible_count} z {active_count} kont."
                if active_count > 0
                else "Založ kontá a nastav im pravidlá."
            ),
            "remediation": None if (active_count > 0 and missing_policy_count == 0 and unverified_payout_count == 0) else "Nastav pravidlá a potvrď payout_verified pre každé aktívne konto.",
            "target_view": "accounts",
        },
        {
            "id": "unknown_tickets",
            "ok": total_unknown_tickets == 0,
            "severity": "ok" if total_unknown_tickets == 0 else "critical",
            "title": "Neisté tikety",
            "detail": (
                "Žiadne neisté tikety."
                if total_unknown_tickets == 0
                else f"{total_unknown_tickets} neistý/é tiket(y) blokujú nové riziko na dotknutých kontách."
            ),
            "remediation": None if total_unknown_tickets == 0 else "Dorieš neisté tikety ručne v Centre akcií (bez auto-retry).",
            "target_view": "actions",
        },
    ]

    return {
        "as_of_us": now_us,
        "as_of_seq": cur_seq,
        "mode": "MANUAL",
        "mode_label": mode_label,
        "stopped": stopped,
        "restore_pending": restore_pending,
        "new_exposure_allowed": new_exposure_allowed,
        "backup": bmeta,
        "accounts_readiness": accounts_readiness,
        "checks": checks,
        "remediation_steps": remediation_steps,
    }
