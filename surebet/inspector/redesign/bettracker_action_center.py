"""BetTracker Pro: Unfinished & Uncertain Operations Action Center (Idea #9) + Review Age.

Upgrades recovery / "Najprv vyrieš toto" into a structured, prioritized operator queue.
STRICT SAFETY INVARIANT: Every item sets `auto_retry_allowed: False` — uncertain bets
are NEVER auto-retried; operators always perform concrete manual verification first.
"""
from __future__ import annotations

from datetime import datetime

from .bettracker_reports import TZ, US

_SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}
_SUBMISSION_CONFLICT = (
    "unknown_submission", "critical", "Stav tiketu nesúhlasí s účtovným denníkom",
    "Porovnaj audit tiketu s pôvodnými dokladmi a odovzdaj nesúlad na ručnú účtovnú kontrolu. "
    "Nemeň stav tiketu a nepodávaj ho znova.",
)

_UNKNOWN_SUBMISSIONS = frozenset({"unknown", "legacy_unverified", "intent_recorded", "attempted"})
_UNKNOWN_REVIEW_REASONS = frozenset({
    "unknown",
    "unknown_unbounded",
    "accept_incomplete",
    "accept_unverified",
    "reject_unverified",
    "not_submitted_unverified",
    "legacy_unknown",
    "legacy_unverified",
    "intent_expired",
})
_PARTIAL_STATES = frozenset({"partially_submitted", "recovery_required", "partially_refunded"})
_IN_PROGRESS_SUBMISSIONS = frozenset({"preparing", "prepared", "awaiting_manual"})


def _iso_bratislava(us_val: int | None) -> str | None:
    if us_val is None:
        return None
    return datetime.fromtimestamp(int(us_val) / US, TZ).isoformat()


def _age_seconds(opened_us: int | None, now_us: int) -> int | None:
    if opened_us is None:
        return None
    return max(0, (int(now_us) - int(opened_us)) // US)


def _is_overdue(due_us: int | None, opened_us: int | None, now_us: int, *, default_sla_s: int = 86400) -> bool:
    if due_us is not None:
        return int(now_us) > int(due_us)
    age = _age_seconds(opened_us, now_us)
    if age is None:
        return False
    return age >= default_sla_s


def enrich_reviews(db, reviews: list[dict], now_us: int) -> list[dict]:
    """Attach `opened_us`, `created_at`, `age_seconds`, and `overdue` to review rows."""
    if not reviews:
        return []
    seqs = sorted({int(r["opened_seq"]) for r in reviews if r.get("opened_seq") is not None})
    seq_times: dict[int, int] = {}
    if seqs:
        placeholders = ",".join("?" for _ in seqs)
        for row in db.execute(
            f"SELECT seq, recorded_us, effective_us FROM events WHERE seq IN ({placeholders})",
            seqs,
        ):
            seq_times[int(row["seq"])] = int(row["recorded_us"] or row["effective_us"])
    out = []
    for r in reviews:
        item = dict(r)
        opened_seq = item.get("opened_seq")
        opened_us = seq_times.get(int(opened_seq)) if opened_seq is not None else None
        is_open = item.get("resolved_seq") is None
        age_s = _age_seconds(opened_us, now_us) if is_open else None
        overdue = _is_overdue(item.get("due_us"), opened_us, now_us) if is_open else False
        item["opened_us"] = opened_us
        item["created_at"] = _iso_bratislava(opened_us)
        item["age_seconds"] = age_s
        item["overdue"] = overdue
        out.append(item)
    return out


def _book_label(acc: dict | None) -> str:
    if not acc:
        return "stávkovke"
    book = acc.get("book") or "stávkovke"
    alias = acc.get("alias")
    return f"{book} ({alias})" if alias else str(book)


def _review_instruction(reason: str, acc: dict | None) -> tuple[str, str, str, str]:
    """Return (category, severity, title, exact_next_manual_check) for a review reason."""
    bk = _book_label(acc)
    if reason in _UNKNOWN_REVIEW_REASONS:
        if reason in ("legacy_unknown", "legacy_unverified"):
            return (
                "unknown_submission",
                "critical",
                "Neoverený migrovaný tiket",
                f"Porovnaj migrovaný tiket v {bk} s históriou účtu a potvrď ho (legacy_confirm) alebo vylúč (legacy_exclude). Nikdy nepodávaj znova naslepo.",
            )
        return (
            "unknown_submission",
            "critical",
            "Neznámy výsledok podania",
            f"Otvor históriu tiketov v {bk} a ručne over, či bol tiket prijatý alebo odmietnutý. NIKDY nepodávaj tiket znova automaticky — zapíš skutočný stav (accept / reject / not_submitted) podľa dokladu.",
        )
    if reason == "overdrawn":
        return (
            "open_review",
            "critical",
            "Prečerpaný zostatok konta",
            f"Skontroluj dostupný zostatok a všetky vklady/výbery na konte {bk}. Doplň chýbajúci vklad alebo oprav chybný záznam a potom vyrieš revíziu (resolve_review).",
        )
    if reason == "reopen_partial":
        return (
            "open_review",
            "critical",
            "Čiastočné znovuotvorenie / spor platby",
            f"Over spätný odpis (debit) v histórii {bk} a dorieš sporné vyhodnotenie tiketu opravou (correct) podľa finálneho dokladu stávkovky.",
        )
    if reason == "reconcile_mismatch":
        return (
            "stale_balance",
            "high",
            "Rozdiel vo výpise konta",
            f"Porovnaj pohyby na konte {bk} s výpisom stávkovky. Najprv vylúč chýbajúci tiket alebo vklad/výber; až potom zaúčtuj doložený rozdiel (adjust) alebo urob nové porovnanie (reconcile).",
        )
    if reason == "terms_changed":
        return (
            "partial_leg_fill",
            "high",
            "Zmenené podmienky prijatia",
            f"Stávkovka {bk} prijala iný kurz alebo vklad než plán. Skontroluj nové riziko celej operácie a po kontrole vyrieš revíziu (resolve_review).",
        )
    if reason == "session_lost":
        return (
            "partial_leg_fill",
            "high",
            "Prerušená relácia počas podávania",
            f"Skontroluj stav tiketu priamo v {bk}. Ak sa nepodal, zapíš not_submitted s dokladom a vyrieš revíziu; ak sa podal, zapíš skutočné prijatie (accept).",
        )
    if reason == "verification_expired":
        return (
            "open_review",
            "high",
            "Vypršalo overenie kurzu",
            f"Over v {bk}, že tiket nebol podaný, označ ho ako not_submitted (alebo zaeviduj skutočný stav) a vyrieš revíziu (resolve_review).",
        )
    if str(reason).startswith("health:"):
        return (
            "open_review",
            "medium",
            "Riziko limitovania účtu (profit-limit)",
            f"Konto {bk} dosiahlo prah týždenného zisku (gubbing / profit-limit riziko). Skontroluj prípadné obmedzenia vkladov v stávkovke, uprav pravidlá ak treba a uzavri revíziu (resolve_review).",
        )
    if reason == "recovery_required":
        return (
            "partial_leg_fill",
            "critical",
            "Operácia vyžaduje manuálnu obnovu",
            f"Otvor detail operácie, skontroluj stav všetkých nôh v {bk} a dorieš každú nedokončenú nohu ručne podľa dokladov (žiadne automatické opakovanie).",
        )
    return (
        "open_review",
        "high",
        f"Otvorená revízia ({reason})",
        f"Skontroluj doklady a históriu v {bk} k revízii „{reason}“ a po overení ju ručne uzavri (resolve_review).",
    )


def _target_view_for(op_id: str | None, ticket_id: str | None, account_id: str | None, category: str) -> str:
    if category in ("backup_required", "restore_pending"):
        return "readiness"
    if category == "stale_balance":
        return "accounts"
    if op_id:
        return "operation"
    if ticket_id:
        return "ticket"
    if account_id:
        return "accounts"
    return "readiness"


def build_action_center(
    db,
    now_us: int,
    backed_up: bool,
    *,
    accounts_rows: list[dict] | None = None,
) -> tuple[dict, list[dict]]:
    """Build both the structured Action Center response (`/v2/actions`) and
    backward-compatible enriched `overview.alerts` list.

    Returns `(actions_payload, overview_alerts)`.
    """
    from .bettracker_accounts import accounts as _accounts_fn, statement_fresh
    from .bettracker_receipts import effective_decisions
    from .bettracker_views import last_seq, submission_conflict

    now_us = int(now_us)
    acc_rows = accounts_rows if accounts_rows is not None else _accounts_fn(db, now_us)
    acc_by_id = {a["id"]: a for a in acc_rows}
    ctl = dict(db.execute("SELECT * FROM control WHERE id=1").fetchone())
    stopped = bool(ctl["stopped"])
    restore_pending = bool(ctl["restore_pending"])
    cur_seq = int(last_seq(db))

    # Map ticket -> earliest relevant timestamp for wait time computation
    ticket_wait_us: dict[str, int] = {}
    for row in db.execute(
        """SELECT t.id, COALESCE(a.submitted_us, a.intent_us, h.created_us, t.decided_us, o.created_us) ts
           FROM tickets t
           JOIN operations o ON o.id = t.op
           LEFT JOIN attempts a ON a.ticket = t.id
           LEFT JOIN holds h ON h.ticket = t.id
           WHERE o.closed_us IS NULL OR t.decided_us IS NOT NULL"""
    ):
        if row["ts"] is not None:
            ticket_wait_us[row["id"]] = int(row["ts"])

    # 1. Unresolved reviews (joined with events for opened_us, age_seconds, overdue)
    raw_reviews = [
        dict(r)
        for r in db.execute(
            """SELECT r.*, o.state
               FROM reviews r
               LEFT JOIN operations o ON o.id = r.op
               WHERE r.resolved_seq IS NULL
               ORDER BY CASE o.state WHEN 'submission_unknown' THEN 0
                                     WHEN 'partially_submitted' THEN 1
                                     ELSE 2 END, r.due_us, r.opened_seq"""
        )
    ]
    reviews = enrich_reviews(db, raw_reviews, now_us)

    # Keep accounting conflicts visible even for previously closed operations.
    ticket_risk_map: dict[str, dict] = {}
    manual_checks = {}
    conflicted_ops = set()
    for row in db.execute(
        """SELECT t.id ticket, t.op, t.account, t.submission, t.planned_minor,
                  o.state, o.closed_us, a.upper_minor, a.attempted_minor,
                  SUM(i.turnover) booked_turnover, l.status legacy_status,
                  COALESCE(h.amount, 0) + COALESCE(SUM(i.open_cost), 0) risk_minor
           FROM tickets t
           JOIN operations o ON t.op = o.id
           LEFT JOIN holds h ON h.ticket = t.id
           LEFT JOIN attempts a ON a.ticket = t.id
           LEFT JOIN entries i ON i.ticket = t.id
           LEFT JOIN legacy_map l ON l.ticket = t.id
           WHERE o.closed_us IS NULL OR t.submission <> 'accepted' OR l.status IN ('unreviewed', 'excluded')
           GROUP BY t.id"""
    ):
        tid = row["ticket"]
        conflict = submission_conflict(row)
        if row["closed_us"] is not None and not conflict:
            continue
        ticket_risk_map[tid] = dict(row, submission_conflict=conflict)
        if conflict:
            conflicted_ops.add(row["op"])
            manual_checks[tid] = _SUBMISSION_CONFLICT
        elif row["legacy_status"] == "unreviewed":
            manual_checks[tid] = _review_instruction("legacy_unknown", acc_by_id.get(row["account"]))

    action_items: list[dict] = []
    overview_alerts: list[dict] = []
    review_tickets_seen: set[str] = set()

    # Restore pending banner item (in Action Center; overview already has restore_pending flag)
    if restore_pending:
        restore_ev = db.execute(
            "SELECT recorded_us FROM events WHERE kind='restore' ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        r_opened = int(restore_ev["recorded_us"]) if restore_ev else None
        action_items.append({
            "id": "restore_pending:global",
            "category": "restore_pending",
            "severity": "critical",
            "priority_rank": 10,
            "title": "Obnova zo zálohy čaká na porovnanie účtov",
            "reason": "restore_pending",
            "op_id": None,
            "ticket_id": None,
            "account_id": None,
            "review_id": None,
            "book": None,
            "currency": None,
            "scale": None,
            "amount_at_risk_minor": None,
            "elapsed_wait_seconds": _age_seconds(r_opened, now_us),
            "opened_us": r_opened,
            "due_us": None,
            "overdue": True,
            "exact_next_manual_check": (
                "Po obnove zo zálohy porovnaj zostatky všetkých kont s aktuálnym výpisom "
                "stávkovky (reconcile) a po vyriešení revízií ručne obnov BetTracker (resume)."
            ),
            "target_view": "readiness",
            "auto_retry_allowed": False,
        })

    # Convert open reviews into both action items and backward-compatible overview alerts
    for rev in reviews:
        tid = rev.get("ticket")
        tr = ticket_risk_map.get(tid) if tid else None
        if tr and not rev.get("account"):
            rev["account"] = tr["account"]
        acc = acc_by_id.get(rev.get("account")) if rev.get("account") else None
        risk_minor = None
        if tr is not None:
            risk_minor = int(tr["risk_minor"])
            rev["risk_minor"] = risk_minor
            if risk_minor == 0 and rev["reason"] in _UNKNOWN_REVIEW_REASONS:
                risk_minor = max(
                    int(tr.get("upper_minor") or 0),
                    int(tr.get("attempted_minor") or 0),
                    int(tr.get("planned_minor") or 0),
                )
        elif acc is not None and rev["reason"] in ("reconcile_mismatch", "overdrawn"):
            risk_minor = abs(int(acc.get("cash") or 0))

        conflict = bool(tr and tr["submission_conflict"]) if tid else rev.get("op") in conflicted_ops
        check = _SUBMISSION_CONFLICT if conflict else manual_checks.get(tid)
        cat, sev, title, check_text = check or _review_instruction(rev["reason"], acc)
        if rev.get("state") == "submission_unknown":
            cat, sev = "unknown_submission", "critical"
        prio = {"unknown_submission": 20, "partial_leg_fill": 30, "stale_balance": 50, "open_review": 55}.get(cat, 55)
        if sev == "critical":
            prio = min(prio, 25)
        opened_us = rev.get("opened_us")
        wait_s = rev.get("age_seconds")
        tview = _target_view_for(rev.get("op"), tid, rev.get("account"), cat)

        action_item = {
            "id": rev["id"],
            "category": cat,
            "severity": sev,
            "priority_rank": prio,
            "title": title,
            "reason": rev["reason"],
            "op_id": rev.get("op"),
            "ticket_id": tid,
            "account_id": rev.get("account"),
            "review_id": rev["id"],
            "book": acc["book"] if acc else None,
            "currency": acc["currency"] if acc else None,
            "scale": acc["scale"] if acc else None,
            "amount_at_risk_minor": risk_minor,
            "elapsed_wait_seconds": wait_s,
            "opened_us": opened_us,
            "due_us": rev.get("due_us"),
            "overdue": bool(rev.get("overdue")),
            "exact_next_manual_check": check_text,
            "target_view": tview,
            "auto_retry_allowed": False,
        }
        action_items.append(action_item)
        if tid:
            review_tickets_seen.add(tid)

        # Overview alert keeps exact DB review columns (including `id` = reviews.id!) + Action Center metadata
        ov_alert = dict(rev)
        ov_alert.update({
            "submission_conflict": conflict,
            "category": cat,
            "severity": sev,
            "priority_rank": prio,
            "title": title,
            "op_id": rev.get("op"),
            "ticket_id": tid,
            "account_id": rev.get("account"),
            "review_id": rev["id"],
            "book": acc["book"] if acc else None,
            "currency": acc["currency"] if acc else None,
            "scale": acc["scale"] if acc else None,
            "amount_at_risk_minor": risk_minor,
            "elapsed_wait_seconds": wait_s,
            "exact_next_manual_check": check_text,
            "target_view": tview,
            "auto_retry_allowed": False,
        })
        overview_alerts.append(ov_alert)

    # 2. Unfinished / uncertain tickets without an existing open review on that ticket
    for tid, tr in ticket_risk_map.items():
        if tid in review_tickets_seen:
            continue
        sub = tr["submission"]
        state = tr["state"]
        risk = int(tr["risk_minor"])
        needs_attention = sub in (_UNKNOWN_SUBMISSIONS | _IN_PROGRESS_SUBMISSIONS) or (
            risk > 0 and state in _PARTIAL_STATES
        )
        if not needs_attention and tid not in manual_checks:
            continue
        acc = acc_by_id.get(tr["account"])
        bk = _book_label(acc)
        opened_us = ticket_wait_us.get(tid)
        wait_s = _age_seconds(opened_us, now_us)
        reason = sub if sub != "accepted" else state

        if tid in manual_checks or sub in _UNKNOWN_SUBMISSIONS or state == "submission_unknown":
            prio = 20
            risk_amt = max(risk, int(tr.get("upper_minor") or 0), int(tr.get("attempted_minor") or 0), int(tr.get("planned_minor") or 0))
            if tid in manual_checks:
                cat, sev, title, check_text = manual_checks[tid]
            else:
                cat, sev, title = "unknown_submission", "critical", "Neistý stav podania tiketu"
                check_text = (
                    f"Otvor históriu tiketov v {bk} a ručne skontroluj, či bol tiket prijatý. "
                    "NIKDY nepodávaj tiket znova automaticky — zapíš overený stav (accept / reject / not_submitted) podľa dokladu."
                )
        elif state in _PARTIAL_STATES:
            cat, sev, prio = "partial_leg_fill", "critical", 30
            title = "Čiastočne podaná / neúplná operácia"
            risk_amt = risk
            if sub == "accepted":
                check_text = (
                    f"Noha v {bk} je prijatá, ale operácia nemá kompletné všetky nohy. "
                    "Skontroluj otvorené riziko ostatných nôh, vyžiadaj čerstvý prepočet (continuation) alebo dorieš protipozíciu ručne."
                )
            else:
                check_text = (
                    f"Čakajúca noha v {bk} v rozpracovanej operácii. Over kurzy a platnosť povolenia (continuation) "
                    "alebo nohu označ ako not_submitted s dokladom na uvoľnenie rezervácie."
                )
        else:
            cat, sev, prio = "in_progress_submission", "medium", 65
            title = "Rozpracovaný tiket s rezerváciou"
            risk_amt = risk
            check_text = (
                f"Rozpracovaný tiket ({sub}) v {bk} drží rezerváciu. "
                "Dokonči ručné overenie na stávkovke alebo ho označ ako not_submitted na uvoľnenie prostriedkov."
            )

        action_items.append({
            "id": f"{cat}:{tid}",
            "category": cat,
            "severity": sev,
            "priority_rank": prio,
            "title": title,
            "reason": reason,
            "op_id": tr["op"],
            "ticket_id": tid,
            "account_id": tr["account"],
            "review_id": None,
            "book": acc["book"] if acc else None,
            "currency": acc["currency"] if acc else None,
            "scale": acc["scale"] if acc else None,
            "amount_at_risk_minor": risk_amt,
            "elapsed_wait_seconds": wait_s,
            "opened_us": opened_us,
            "due_us": None,
            "overdue": _is_overdue(None, opened_us, now_us, default_sla_s=1800 if sev == "critical" else 7200),
            "exact_next_manual_check": check_text,
            "target_view": "operation" if tr["op"] else "ticket",
            "auto_retry_allowed": False,
        })
        # NOTE: DO NOT set `id` on non-review overview alerts (keeps resolve_review UI & tests 100% safe!)
        overview_alerts.append({
            "ticket": tid,
            "submission_conflict": tr["submission_conflict"],
            "op": tr["op"],
            "account": tr["account"],
            "submission": sub,
            "state": state,
            "risk_minor": risk,
            "reason": reason,
            "category": cat,
            "severity": sev,
            "priority_rank": prio,
            "title": title,
            "op_id": tr["op"],
            "ticket_id": tid,
            "account_id": tr["account"],
            "review_id": None,
            "book": acc["book"] if acc else None,
            "currency": acc["currency"] if acc else None,
            "scale": acc["scale"] if acc else None,
            "amount_at_risk_minor": risk_amt,
            "elapsed_wait_seconds": wait_s,
            "opened_us": opened_us,
            "age_seconds": wait_s,
            "due_us": None,
            "overdue": _is_overdue(None, opened_us, now_us, default_sla_s=1800 if sev == "critical" else 7200),
            "exact_next_manual_check": check_text,
            "target_view": "operation" if tr["op"] else "ticket",
            "auto_retry_allowed": False,
        })

    # 3. Settled but unpaid tickets (verified decision exists, awaiting credit)
    for row in db.execute(
        "SELECT id, op, account, decided_us FROM tickets WHERE submission='accepted' AND decided_us IS NOT NULL"
    ):
        decs = effective_decisions(db, row["id"])
        pending_decs = [d for d in decs if not d["credited"]]
        pending = sum(int(d["cost_minor"]) for d in pending_decs)
        if not pending:
            continue
        acc = acc_by_id.get(row["account"])
        bk = _book_label(acc)
        decided_us = min(
            (int(d["event"]["effective_us"]) for d in pending_decs if d.get("event")),
            default=int(row["decided_us"]),
        )
        wait_s = _age_seconds(decided_us, now_us)
        check_text = (
            f"Tiket v {bk} je vyhodnotený, ale výplata ešte nie je zaúčtovaná. "
            f"Skontroluj pripísanie na výpise konta {bk} a zapíš kredit (credit) s referenciou platby."
        )
        action_items.append({
            "id": f"settled_unpaid:{row['id']}",
            "category": "settled_unpaid",
            "severity": "high",
            "priority_rank": 40,
            "title": "Vyhodnotený tiket čaká na pripísanie výplaty",
            "reason": "credit_pending",
            "op_id": row["op"],
            "ticket_id": row["id"],
            "account_id": row["account"],
            "review_id": None,
            "book": acc["book"] if acc else None,
            "currency": acc["currency"] if acc else None,
            "scale": acc["scale"] if acc else None,
            "amount_at_risk_minor": pending,
            "elapsed_wait_seconds": wait_s,
            "opened_us": decided_us,
            "due_us": None,
            "overdue": _is_overdue(None, decided_us, now_us, default_sla_s=43200),
            "exact_next_manual_check": check_text,
            "target_view": "operation" if row["op"] else "ticket",
            "auto_retry_allowed": False,
        })
        overview_alerts.append({
            "reason": "credit_pending",
            "op": row["op"],
            "ticket": row["id"],
            "account": row["account"],
            "pending_cost_minor": pending,
            "category": "settled_unpaid",
            "severity": "high",
            "priority_rank": 40,
            "title": "Vyhodnotený tiket čaká na pripísanie výplaty",
            "op_id": row["op"],
            "ticket_id": row["id"],
            "account_id": row["account"],
            "review_id": None,
            "book": acc["book"] if acc else None,
            "currency": acc["currency"] if acc else None,
            "scale": acc["scale"] if acc else None,
            "amount_at_risk_minor": pending,
            "elapsed_wait_seconds": wait_s,
            "opened_us": decided_us,
            "age_seconds": wait_s,
            "due_us": None,
            "overdue": _is_overdue(None, decided_us, now_us, default_sla_s=43200),
            "exact_next_manual_check": check_text,
            "target_view": "operation" if row["op"] else "ticket",
            "auto_retry_allowed": False,
        })

    # 4. Stale / unreconciled account balances (in Action Center; avoids injecting unexpected rows into legacy overview tests when no reconcile mismatch review exists)
    reconcile_review_accounts = {
        r["account"] for r in reviews if r.get("account") and r.get("reason") == "reconcile_mismatch"
    }
    for acc in acc_rows:
        if acc.get("status") == "closed":
            continue
        aid = acc["id"]
        if aid in reconcile_review_accounts:
            continue
        rules = acc.get("rules")
        rec_us = acc.get("reconciled_us")
        max_age_s = rules.get("max_balance_age_s") if isinstance(rules, dict) else None
        if statement_fresh(rec_us, now_us, max_age_s):
            continue
        bk = _book_label(acc)
        wait_s = _age_seconds(rec_us, now_us)
        if rec_us is None:
            check_text = (
                f"Konto {bk} ešte nemá porovnaný výpis. Prihlás sa do stávkovky, "
                "over aktuálny zostatok a zapíš rekonciliáciu (reconcile) alebo nahraj výpis CSV/XLSX."
            )
            title = "Chýba počiatočné porovnanie výpisu"
        else:
            max_h = max(1, round((max_age_s or 86400) / 3600))
            check_text = (
                f"Výpis konta {bk} je starší než limit ({max_h} h). "
                "Skontroluj zostatok priamo v stávkovke a zapíš čerstvú rekonciliáciu (reconcile)."
            )
            title = "Zastaraný výpis zostatku konta"
        sev = "high" if acc.get("status") in ("active", "reconcile") else "medium"
        action_items.append({
            "id": f"stale_balance:{aid}",
            "category": "stale_balance",
            "severity": sev,
            "priority_rank": 50 if sev == "high" else 60,
            "title": title,
            "reason": "stale_balance",
            "op_id": None,
            "ticket_id": None,
            "account_id": aid,
            "review_id": None,
            "book": acc["book"],
            "currency": acc["currency"],
            "scale": acc["scale"],
            "amount_at_risk_minor": max(0, int(acc.get("cash") or 0) + int(acc.get("open_cost") or 0)),
            "elapsed_wait_seconds": wait_s,
            "opened_us": rec_us,
            "due_us": (int(rec_us) + int(max_age_s) * US) if (rec_us is not None and max_age_s) else None,
            "overdue": True,
            "exact_next_manual_check": check_text,
            "target_view": "accounts",
            "auto_retry_allowed": False,
        })

    # 5. Missing/unverified daily backup
    if not backed_up:
        check_text = (
            "Chýba overená denná záloha (--bettracker-backups). Spusti overenú zálohu "
            "(surebet-bettracker-backup) a skontroluj stav v Centre pripravenosti — dovtedy je povolená len evidencia známych faktov."
        )
        action_items.append({
            "id": "backup_required:global",
            "category": "backup_required",
            "severity": "high",
            "priority_rank": 70,
            "title": "Chýba overená denná záloha",
            "reason": "backup_required",
            "op_id": None,
            "ticket_id": None,
            "account_id": None,
            "review_id": None,
            "book": None,
            "currency": None,
            "scale": None,
            "amount_at_risk_minor": None,
            "elapsed_wait_seconds": None,
            "opened_us": None,
            "due_us": None,
            "overdue": True,
            "exact_next_manual_check": check_text,
            "target_view": "readiness",
            "auto_retry_allowed": False,
        })
        overview_alerts.append({
            "reason": "backup_required",
            "category": "backup_required",
            "severity": "high",
            "priority_rank": 70,
            "title": "Chýba overená denná záloha",
            "op_id": None,
            "ticket_id": None,
            "account_id": None,
            "review_id": None,
            "book": None,
            "currency": None,
            "scale": None,
            "amount_at_risk_minor": None,
            "elapsed_wait_seconds": None,
            "opened_us": None,
            "age_seconds": None,
            "due_us": None,
            "overdue": True,
            "exact_next_manual_check": check_text,
            "target_view": "readiness",
            "auto_retry_allowed": False,
        })

    # Sort Action Center queue strictly by priority, severity, amount at risk (desc), wait time (desc)
    action_items.sort(
        key=lambda x: (
            x["priority_rank"],
            _SEVERITY_RANK.get(x["severity"], 9),
            -(x["amount_at_risk_minor"] or 0),
            -(x["elapsed_wait_seconds"] or 0),
            x["id"],
        )
    )
    # Keep existing overview_alerts sorting priority (`submission_unknown` first, then priority_rank)
    overview_alerts.sort(
        key=lambda r: (
            r.get("state") != "submission_unknown",
            r.get("priority_rank", 99),
            -(r.get("amount_at_risk_minor") or 0),
        )
    )

    counts = {
        "total": len(action_items),
        "critical": sum(1 for x in action_items if x["severity"] == "critical"),
        "high": sum(1 for x in action_items if x["severity"] == "high"),
        "medium": sum(1 for x in action_items if x["severity"] == "medium"),
        "unknown_submission": sum(1 for x in action_items if x["category"] == "unknown_submission"),
        "partial_leg_fill": sum(1 for x in action_items if x["category"] == "partial_leg_fill"),
        "settled_unpaid": sum(1 for x in action_items if x["category"] == "settled_unpaid"),
        "stale_balance": sum(1 for x in action_items if x["category"] == "stale_balance"),
        "open_review": sum(1 for x in action_items if x["category"] == "open_review"),
        "in_progress_submission": sum(1 for x in action_items if x["category"] == "in_progress_submission"),
        "restore_pending": sum(1 for x in action_items if x["category"] == "restore_pending"),
        "backup_required": sum(1 for x in action_items if x["category"] == "backup_required"),
    }

    payload = {
        "as_of_us": now_us,
        "as_of_seq": cur_seq,
        "stopped": stopped,
        "restore_pending": restore_pending,
        "counts": counts,
        "items": action_items,
    }
    return payload, overview_alerts
