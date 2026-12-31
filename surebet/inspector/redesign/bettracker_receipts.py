"""BET financial authority: receipts, verdikty, kredity, opravy a legacy potvrdenie.

Implementuje ``apply(tx, action, data)`` podľa kontraktu a plánu §4–6, §9, §11.
Hlavný modul (store.Ledger) vlastní transakciu, idempotenciu, verzie a stav
operácie; tento modul len píše fakty, entries, holds, attempts, payments a
reviews cez ``tx`` rozhranie a vracia detail odpovede.
"""
from __future__ import annotations

import hashlib
import uuid
from copy import deepcopy
from decimal import Decimal, InvalidOperation

from ...server.collection_ops import BOOKS
from .bettracker_accounts import _payment_existing
from .bettracker_store import BetError, _json

__all__ = ["apply", "effective_decisions"]

_RESULTS = ("won", "lost", "cancelled", "void", "refunded", "cash_out")
_ACCEPT_FROM = ("intent_recorded", "attempted", "unknown")
_REJECT_FROM = ("intent_recorded", "attempted", "unknown")
_UNKNOWN_FROM = ("intent_recorded", "attempted", "unknown", "preparing", "prepared",
                 "prepare_failed", "awaiting_manual")
_NOT_SUBMITTED_FROM = ("planned", "preparing", "prepared", "awaiting_manual",
                       "prepare_failed", "intent_recorded", "attempted",
                       "unknown")
_SUBMITTED_FROM = ("intent_recorded", "attempted", "unknown")
_DEPENDENT_KINDS = ("decision", "credit", "accept", "reject", "not_submitted",
                    "unknown", "submitted", "record_external")


def _invalid(msg):
    return BetError("invalid_request", 422, msg)


def _transition(msg="Prechod stavu nie je povolený"):
    return BetError("invalid_transition", 409, msg)


def _conflict(msg, **extra):
    return BetError("external_conflict", 409, msg, **extra)


def _evtype(ev):
    return ev.get("type") if isinstance(ev, dict) else None


def _is_attestation(ev):
    return _evtype(ev) in ("operator_attestation", "helper_observation")


def _touch(tx, account=None, ticket=None, op=None):
    if account:
        tx.touch("accounts", account)
    if ticket:
        tx.touch("tickets", ticket)
    if op:
        tx.touch("operations", op)


def _check(tx, account=None, ticket=None, op=None):
    if ticket:
        tx.check("tickets", ticket)
    if account:
        tx.check("accounts", account)
    if op:
        tx.check("operations", op)


def _upd_ticket(tx, tid, **cols):
    if not cols:
        return
    sets = ", ".join(f"{k}=?" for k in cols)
    tx.db.execute(f"UPDATE tickets SET {sets} WHERE id=?", (*cols.values(), tid))


def _hold_row(tx, tid):
    r = tx.db.execute("SELECT * FROM holds WHERE ticket=?", (tid,)).fetchone()
    return dict(r) if r else None


def _hold_amount(tx, tid):
    h = _hold_row(tx, tid)
    return h["amount"] if h else 0


def _set_hold(tx, tid, amount, kind="unknown_upper"):
    if amount <= 0:
        tx.db.execute("DELETE FROM holds WHERE ticket=?", (tid,))
        return
    h = _hold_row(tx, tid)
    if h:
        tx.db.execute("UPDATE holds SET amount=? WHERE ticket=?", (amount, tid))
    else:
        tx.db.execute("INSERT INTO holds(ticket,kind,amount,created_us,deadline_us)"
                      " VALUES(?,?,?,?,NULL)", (tid, kind, amount, tx.now))


def _attempt_row(tx, tid):
    r = tx.db.execute("SELECT * FROM attempts WHERE ticket=?", (tid,)).fetchone()
    return dict(r) if r else None


def _ensure_attempt(tx, tid, declared_minor=None, declared_odds=None,
                    submitted_us=None, attempted_minor=None, upper_minor=None,
                    intent_until_us=None, proof_data=None):
    att = _attempt_row(tx, tid)
    if att:
        return att
    proof = hashlib.sha256(_json(proof_data or {}).encode()).hexdigest()
    tx.db.execute(
        "INSERT INTO attempts(id,ticket,intent_us,submitted_us,declared_minor,"
        "declared_odds,upper_minor,intent_until_us,attempted_minor,decided_us,"
        "proof_hash,provider_state) VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL)",
        (str(uuid.uuid4()), tid, tx.now, submitted_us, declared_minor,
         declared_odds, upper_minor, intent_until_us, attempted_minor, None, proof))
    return _attempt_row(tx, tid)


def _attempt_verdict(tx, tid, state, decided_us):
    tx.db.execute("UPDATE attempts SET provider_state=?, decided_us=?"
                  " WHERE ticket=?", (state, decided_us, tid))


def _load_events(db, ticket=None):
    """Eventy (voliteľne len tiket) s dekódovanými dátami a aktívnosťou."""
    if ticket:
        rows = [dict(r) for r in db.execute(
            "SELECT * FROM events WHERE ticket=? ORDER BY seq", (ticket,))]
    else:
        rows = [dict(r) for r in db.execute("SELECT * FROM events ORDER BY seq")]
    reversed_seqs = {r["reverses"] for r in rows if r["reverses"] is not None}
    dead = {r["reverses"] for r in rows
            if r["reverses"] is not None and r["seq"] not in reversed_seqs}
    for r in rows:
        r["_data"] = _json_decode(r["data"])
        r["_active"] = r["reverses"] is None and r["seq"] not in dead
    return rows


def _json_decode(text):
    import json
    return json.loads(text) if text else {}


def _event_by_seq(tx, seq):
    r = tx.db.execute("SELECT * FROM events WHERE seq=?", (seq,)).fetchone()
    if r is None:
        raise BetError("not_found", 404, "Udalosť sa nenašla")
    d = dict(r)
    d["_data"] = _json_decode(d["data"])
    return d


def _entries_of(tx, seq):
    return [dict(r) for r in tx.db.execute(
        "SELECT * FROM entries WHERE seq=? ORDER BY line", (seq,))]


def _active_reopened_credits(events):
    """Seq kreditov nahradených PLNÝM reopenom (nie čiastočným sporom)."""
    out = set()
    for e in events:
        if e["_active"] and e["kind"] == "decision":
            d = e["_data"]
            if d.get("reopens_seq") and not d.get("reopen_pending"):
                out.add(d["reopens_seq"])
    return out


def _decisions(db, events, tid):
    """Efektívne rozhodnutia tiketu (aktívne, overené, nie spory).
    Plný reopen nahrádza pôvodné rozhodnutie; čiastočný spor (reopen_pending)
    nie je effective ani pending — pôvodné rozhodnutie ostáva effective."""
    reopened = _active_reopened_credits(events)
    credits = {e["_data"]["decision_seq"]: e["seq"] for e in events
               if e["_active"] and e["kind"] == "credit"}
    credits.update(db.execute("SELECT p.decision_seq,p.event_seq FROM events e JOIN payments p "
                              "ON p.decision_seq=e.seq WHERE e.ticket=?", (tid,)))
    out = []
    for e in events:
        if e["kind"] != "decision" or e.get("ticket") != tid:
            continue
        if e["_data"].get("unverified"):
            continue  # atestované rozhodnutie nie je pending ani creditovateľné
        if e["_data"].get("reopen_pending"):
            continue  # čiastočný spor: nie je pending, nemožno creditovať
        if not e["_active"]:
            continue
        credit_seq = credits.get(e["seq"])
        if e["seq"] in reopened or credit_seq in reopened:
            continue
        out.append({
            "seq": e["seq"], "result": e["_data"].get("result"),
            "cost_minor": e["_data"].get("cost_minor") or 0,
            "credited": credit_seq is not None, "credit_seq": credit_seq,
            "event": e,
        })
    return out


def effective_decisions(db, tid):
    return _decisions(db, _load_events(db, tid), tid)


def has_pending_reopen(db, tid):
    """Nezávislé od administratívneho stavu kontroly aj od vyrovnanej istiny."""
    return db.execute("""
        SELECT 1 FROM events e WHERE e.ticket=? AND e.kind='decision'
        AND json_extract(e.data,'$.reopen_pending')=1 AND e.reverses IS NULL
        AND NOT EXISTS (SELECT 1 FROM events r WHERE r.reverses=e.seq) LIMIT 1
    """, (tid,)).fetchone() is not None


def _pending_math(tx, ticket):
    tid = ticket["id"]
    decs = effective_decisions(tx.db, tid)
    settled = tx.db.execute(
        "SELECT COALESCE(SUM(settled_cost),0) s FROM entries WHERE ticket=?",
        (tid,)).fetchone()["s"]
    pending = sum(d["cost_minor"] for d in decs if not d["credited"])
    stake = ticket.get("accepted_minor") or 0
    settled_total = settled
    return {
        "open_minor": stake - settled_total - pending,
        "pending_cost_minor": pending,
        "settled_cost_minor": settled_total,
        "decisions": decs,
    }


def _require_unbooked(tx, tid):
    # Vratka vyrovná istinu, obrat však ostáva. Až reverz prijatia ho vynuluje.
    if tx.db.execute("SELECT SUM(turnover) FROM entries WHERE ticket=?", (tid,)).fetchone()[0]:
        raise _conflict("Tiket už má zaúčtované prijatie", ticket=tid)


def _settled_basis(tx, tid):
    r = tx.db.execute(
        "SELECT data FROM events WHERE ticket=? AND kind IN ('accept','legacy_confirm')"
        " ORDER BY seq DESC LIMIT 1", (tid,)).fetchone()
    if not r:
        return False
    return _json_decode(r["data"]).get("basis") == "settled"


def _opening_parts(events):
    """Doklady z pôvodného legacy_confirm vrátane ich následných verzií."""
    request = next((e["request_id"] for e in events if e["kind"] == "legacy_confirm"
                    and e["_data"].get("basis") == "settled"), None)
    parts = {}
    for event in events:
        if event["kind"] not in ("decision", "credit"):
            continue
        data = event["_data"]
        # Pri oprave prijatia majú aj neskoršie verdikty rovnaké nové request_id.
        # Väzbu sleduj aj cez neaktívne verzie, do súčtu patrí iba účinná.
        prior = data.get("corrects_seq") or data.get("replays_seq")
        if event["request_id"] == request or prior in parts:
            parts[event["seq"]] = event
    return parts


def _settled_part(tx, ticket, events, fields, extra_data):
    """Po importe je v počiatočnej hotovosti len oprava pôvodnej časti.

    Nový verdikt ani platba nesmú zaplniť medzeru v pôvodnom vyrovnaní.
    Pri úplnom krytí už bežná kontrola S − Z − P rozlišuje voľnú istinu
    od častí čakajúcich na platbu bez ohľadu na poradie verdiktov.
    """
    opening = _opening_parts(events)
    links = extra_data or {}
    prior = links.get("corrects_seq") or links.get("replays_seq")
    decision = fields.get("decision_seq")
    if decision is not None and (decision in opening) != (prior in opening):
        raise _transition("Kredit musí zachovať väzbu na pôvodné vyrovnanie")
    if prior in opening:
        if fields.get("reopens_seq") or (decision is None and opening[prior]["_data"]["result"] == "lost"
                                         and fields["result"] != "lost"):
            raise _transition("Zmena pôvodnej prehry vyžaduje samostatné znovuotvorenie")
        return True

    posted = {row["seq"]: row for row in tx.db.execute("""
        SELECT i.seq, SUM(i.open_cost + i.settled_cost) AS principal,
               SUM(CASE WHEN i.kind='credit' THEN i.settled_cost END) AS credit_cost
        FROM events e JOIN entries i ON i.seq=e.seq
        WHERE e.ticket=? AND i.ticket=e.ticket GROUP BY i.seq
    """, (ticket["id"],))}
    # Plný reverz nezruší dôkaz pôvodného vyrovnania. Jeho záporná
    # položka už je zahrnutá v Z, druhýkrát ju neodpočítavaj.
    covered = sum(row["principal"] for seq, row in posted.items()
                  if seq in opening and opening[seq]["_active"] and row["principal"] == row["credit_cost"])
    if covered != ticket["accepted_minor"]:
        raise _transition("Najprv dolož a oprav celé pôvodné vyrovnanie starého tiketu")
    # S − Z nesmie sľúbiť viac než zaúčtované O. Prípadný prebytok O
    # nezväčšuje limit S − Z a nebráni platbe inej doloženej časti.
    if sum(row["principal"] for row in posted.values()) < covered:
        raise _transition("V knihe chýba znovuotvorená istina")
    target = fields.get("reopens_seq")
    if target is not None and (target not in posted or not posted[target]["credit_cost"]):
        raise _transition("Chýba pôvodná položka vyrovnania")
    # Starý zapisovač mohol aj novú časť zaúčtovať ako počiatočnú.
    # Nesmie sa potichu opraviť prehratím iného dokladu ani odpísať znova.
    for seq in (links.get("replays_seq"), target):
        if seq in posted and seq not in opening and posted[seq]["principal"] != 0:
            raise _transition("Najprv oprav priamo nesprávne zaúčtovanú časť tiketu")
    return False


def _other_external(tx, account, external_id, self_tid):
    if not external_id:
        return None
    r = tx.db.execute(
        "SELECT id FROM tickets WHERE account=? AND external_id=? AND id<>?",
        (account, external_id, self_tid)).fetchone()
    return r["id"] if r else None


def _terms_changed(ticket, accepted_minor, accepted_odds):
    planned = ticket.get("planned_minor")
    if planned is not None and accepted_minor is not None and planned != accepted_minor:
        return True
    po, ao = ticket.get("planned_odds"), accepted_odds
    if po and ao:
        try:
            if Decimal(str(po)) != Decimal(str(ao)):
                return True
        except InvalidOperation:
            if str(po) != str(ao):
                return True
    return False


# --------------------------------------------------------------------------- #
# jadrové efekty (volané z akcií aj z replay po oprave)
# --------------------------------------------------------------------------- #

def _do_accept(tx, ticket, fields, evidence, *, event_kind="accept",
               check_transition=True, replay_hold=None, settled_basis=False,
               extra_data=None):
    tid, op_id, acct = ticket["id"], ticket["op"], ticket["account"]
    if check_transition and ticket["submission"] not in _ACCEPT_FROM:
        raise _transition("Prijatie nie je z tohto stavu možné")
    if _is_attestation(evidence) or (fields.get("submitted_us") or 0) > fields["accepted_us"]:
        raise _invalid("Chýba doklad prijatia alebo nesúhlasí čas podania")
    external_id = fields.get("external_id")
    other = _other_external(tx, acct, external_id, tid)
    if other:
        raise _conflict("Externé ID už patrí inému tiketu", ticket=other)
    _require_unbooked(tx, tid)
    hold_amt = replay_hold if replay_hold is not None else _hold_amount(tx, tid)
    accepted = fields["accepted_minor"]
    event_data = {
        "op": op_id, "ticket": tid, "external_id": external_id,
        "accepted_minor": accepted, "accepted_odds": fields.get("accepted_odds"),
        "accepted_us": fields.get("accepted_us"),
    }
    if event_kind == "record_external":
        event_data["submission"] = "accepted"
    if fields.get("submitted_us") is not None:
        event_data["submitted_us"] = fields["submitted_us"]
    if fields.get("attempted_minor") is not None:
        event_data["attempted_minor"] = fields["attempted_minor"]
    if settled_basis:
        event_data["basis"] = "settled"
    if extra_data:
        event_data.update(extra_data)
    seq = tx.event(event_kind, event_data, op=op_id, ticket=tid, account=acct,
                   effective_us=fields["accepted_us"], evidence=evidence)
    if settled_basis:
        tx.entry(seq, acct, tid, kind="accept", cash=0, held=-hold_amt,
                 open_cost=0, turnover=accepted)
    else:
        tx.entry(seq, acct, tid, kind="accept", cash=-accepted, held=-hold_amt,
                 open_cost=accepted, turnover=accepted)
    tx.db.execute("DELETE FROM holds WHERE ticket=?", (tid,))
    submitted = fields.get("submitted_us")
    att = _attempt_row(tx, tid)
    if submitted is None and att and att.get("submitted_us") is not None:
        submitted = att["submitted_us"]
    if submitted is not None and submitted > fields["accepted_us"]:
        raise _invalid("Čas pokusu je po prijatí")
    _ensure_attempt(tx, tid, submitted_us=submitted,
                    attempted_minor=fields.get("attempted_minor"),
                    proof_data=event_data)
    tx.db.execute("UPDATE attempts SET submitted_us=?,attempted_minor=COALESCE(?,attempted_minor) "
                  "WHERE ticket=?", (submitted, fields.get("attempted_minor"), tid))
    _upd_ticket(tx, tid, submission="accepted", result=("open" if ticket.get("result") in (None, "none") else ticket.get("result")), external_id=external_id,
                accepted_minor=accepted, accepted_odds=fields.get("accepted_odds"),
                accepted_us=fields["accepted_us"], submitted_us=submitted)
    _attempt_verdict(tx, tid, "accepted", fields["accepted_us"])
    changed = _terms_changed(ticket, accepted, fields.get("accepted_odds"))
    # Pri prehratí ostáva pôvodná kontrola aj jej vyriešenie. Náhrada
    # samotného prijatia (corrects_seq) má vlastné podmienky na kontrolu.
    if changed and "replays_seq" not in event_data:
        tx.review("terms_changed", seq, op=op_id, ticket=tid, account=acct)
    _touch(tx, acct, tid, op_id)
    return {"seq": seq, "terms_changed": changed, "hold_minor": 0,
            "op": op_id, "ticket": tid, "account": acct}


def _do_reject(tx, ticket, fields, evidence, *, event_kind="reject", replay_hold=None, extra_data=None):
    tid, op_id, acct = ticket["id"], ticket["op"], ticket["account"]
    hold_amt = replay_hold if replay_hold is not None else _hold_amount(tx, tid)
    event_data = {"op": op_id, "ticket": tid, "reason": fields.get("reason"),
                  "effective_us": fields.get("effective_us")}
    if event_kind == "record_external":
        event_data["submission"] = "rejected"
    if fields.get("attempted_minor") is not None:
        event_data["attempted_minor"] = fields["attempted_minor"]
    if extra_data:
        event_data.update(extra_data)
    seq = tx.event(event_kind, event_data, op=op_id, ticket=tid, account=acct,
                   effective_us=fields.get("effective_us"), evidence=evidence)
    if hold_amt:
        tx.entry(seq, acct, tid, kind=event_kind, held=-hold_amt)
    tx.db.execute("DELETE FROM holds WHERE ticket=?", (tid,))
    _upd_ticket(tx, tid, submission=("not_submitted" if event_kind == "not_submitted" else "rejected"))
    if event_kind == "not_submitted":
        _attempt_verdict(tx, tid, "not_submitted", fields.get("effective_us"))
    else:
        _attempt_verdict(tx, tid, "rejected", fields.get("effective_us"))
    _touch(tx, acct, tid, op_id)
    return {"seq": seq, "hold_minor": 0, "op": op_id, "ticket": tid,
            "account": acct}


def _do_unknown(tx, ticket, fields, evidence, *, event_kind="unknown",
                extra_reviews=(), extra_data=None, replay=False):
    tid, op_id, acct = ticket["id"], ticket["op"], ticket["account"]
    att = _ensure_attempt(tx, tid, submitted_us=fields.get("submitted_us"),
                          attempted_minor=fields.get("attempted_minor"),
                          upper_minor=fields.get("upper_minor"),
                          proof_data=fields)
    hold_amt = _hold_amount(tx, tid)
    _obs = fields.get("observed") or {}
    candidates = [hold_amt, fields.get("upper_minor"), fields.get("attempted_minor"),
                  _obs.get("accepted_minor") if isinstance(_obs, dict) else None,
                  att.get("attempted_minor") if att else None,
                  att.get("declared_minor") if att else None,
                  ticket.get("planned_minor")]
    known = max([c for c in candidates if c is not None], default=0)
    event_data = {"op": op_id, "ticket": tid, "reason": fields.get("reason"),
                  "effective_us": fields.get("effective_us")}
    if event_kind == "record_external":
        event_data["submission"] = "unknown"
    for k in ("upper_minor", "attempted_minor", "submitted_us", "observed"):
        if fields.get(k) is not None:
            event_data[k] = fields[k]
    if extra_data:
        event_data.update(extra_data)
    seq = tx.event(event_kind, event_data, op=op_id, ticket=tid, account=acct,
                   effective_us=fields.get("effective_us"), evidence=evidence)
    delta = known - hold_amt
    if delta > 0:
        tx.entry(seq, acct, tid, kind="unknown_upper", held=delta)
        _set_hold(tx, tid, known)
    if fields.get("upper_minor") is not None:
        tx.db.execute("UPDATE attempts SET upper_minor=? WHERE ticket=?", (known, tid))
    if fields.get("submitted_us") is not None:
        tx.db.execute("UPDATE attempts SET submitted_us=COALESCE(submitted_us,?)"
                      " WHERE ticket=?", (fields["submitted_us"], tid))
        att = _attempt_row(tx, tid)
        if att and att.get("submitted_us") in (None,):
            tx.db.execute("UPDATE attempts SET submitted_us=? WHERE ticket=?",
                          (fields["submitted_us"], tid))
    _upd_ticket(tx, tid, submission="unknown",
                submitted_us=fields.get("submitted_us") or ticket.get("submitted_us"))
    _attempt_verdict(tx, tid, "unknown", fields.get("effective_us"))
    if not replay:
        tx.review("unknown", seq, op=op_id, ticket=tid, account=acct)
    for reason in extra_reviews:
        tx.review(reason, seq, op=op_id, ticket=tid, account=acct)
    unbounded = fields.get("upper_minor") is None
    if unbounded and not replay:
        tx.review("unknown_unbounded", seq, op=op_id, ticket=tid, account=acct)
    _touch(tx, acct, tid, op_id)
    return {"seq": seq, "hold_minor": known, "unbounded": unbounded,
            "op": op_id, "ticket": tid, "account": acct}


def _check_loss_part(tx, tid, reference, reopens_seq, extra_data):
    used = dict(tx.db.execute("""
        SELECT seq, data FROM events WHERE ticket=? AND kind='decision'
          AND json_extract(data,'$.result')='lost' AND json_extract(data,'$.unverified') IS NOT 1
          AND json_extract(evidence,'$.reference')=?
    """, (tid, reference)))
    if extra_data:
        # Only the internal replay can remap an earlier credit. A correction
        # pointing at another credit would assign this receipt to a new part.
        prior = extra_data.get("corrects_seq") or extra_data["replays_seq"]
        while prior in used:
            data = _json_decode(used[prior])
            if prior == extra_data.get("corrects_seq") and data.get("reopens_seq") != reopens_seq:
                break
            del used[prior]
            prior = data.get("corrects_seq") or data.get("replays_seq")
    if used:
        raise _conflict("Každá časť prehry vyžaduje samostatnú referenciu dokladu", ticket=tid)


def _do_decision(tx, ticket, fields, evidence, *, extra_data=None, in_opening=False):
    tid, op_id, acct = ticket["id"], ticket["op"], ticket["account"]
    stake = ticket.get("accepted_minor") or 0
    cost = fields["cost_minor"]
    if fields["result"] not in _RESULTS or _is_attestation(evidence) or fields["decided_us"] < ticket["accepted_us"]:
        raise _invalid("Chýba doklad alebo nesúhlasí výsledok či čas rozhodnutia")
    math_ = _pending_math(tx, ticket)
    reopens_seq = fields.get("reopens_seq")
    excluded_cost = 0
    credit_row = None
    if reopens_seq:
        credit_row = _event_by_seq(tx, reopens_seq)
        is_loss_credit = (credit_row["kind"] == "decision"
                          and credit_row["_data"].get("result") == "lost")
        if credit_row["ticket"] != tid or credit_row["kind"] not in ("credit", "decision") \
                or (credit_row["kind"] == "decision" and not is_loss_credit):
            raise _transition("reopens_seq nepatrí tomuto tiketu")
        _evs_now = _load_events(tx.db, tid)
        _by_now = {e["seq"]: e for e in _evs_now}
        if credit_row["kind"] == "credit":
            if not _by_now.get(reopens_seq, {}).get("_active", False):
                raise _transition("Reopens_seq kredit už nie je aktívny")
            _pay = tx.db.execute("SELECT * FROM payments WHERE event_seq=? AND account=?",
                                 (reopens_seq, acct)).fetchone()
            if _pay is None:
                raise _transition("Reopens_seq kredit nemá aktívnu platbu")
            if _pay["decision_seq"] is None:
                raise _transition("Platba kreditu nemá väzbu na rozhodnutie")
        else:  # lost decision = vlastný kredit
            _pay = tx.db.execute("SELECT * FROM payments WHERE event_seq=? AND account=?",
                                 (reopens_seq, acct)).fetchone()
            if _pay is None or _pay["decision_seq"] != reopens_seq:
                raise _transition("Lost rozhodnutie nemá aktívnu platbu")
        _already = [e for e in _evs_now if e["_active"] and e["kind"] == "decision"
                    and e["_data"].get("reopens_seq") == reopens_seq
                    and not e["_data"].get("reopen_pending")]
        if _already:
            raise _conflict("Táto časť už bola znovuotvorená", ticket=tid)
        _partial = [e for e in _evs_now if e["_active"] and e["kind"] == "decision"
                    and e["_data"].get("reopens_seq") == reopens_seq
                    and e["_data"].get("reopen_pending")]
        if _partial:
            raise _conflict("Čiastočný spor existuje — pokračuj opravou (correct) na sporné rozhodnutie", ticket=tid)
        excluded_cost = credit_row["_data"].get("cost_minor") or 0
        if is_loss_credit:
            credit_row = {"_data": {"cost_minor": excluded_cost,
                                     "gross_minor": 0, "fee_minor": 0},
                          "ticket": tid, "kind": "decision", "seq": reopens_seq}
    if cost > math_["open_minor"] + excluded_cost:
        raise _invalid("Súčet rozhodnutých častí presahuje prijatú sumu")
    if fields["result"] == "lost":
        _check_loss_part(tx, tid, evidence.get("reference"), reopens_seq, extra_data)
    event_data = {"op": op_id, "ticket": tid, "result": fields["result"],
                  "decided_us": fields["decided_us"], "cost_minor": cost}
    for k in ("reopens_seq", "debited_us", "debit_minor"):
        if fields.get(k) is not None:
            event_data[k] = fields[k]
    if extra_data:
        event_data.update(extra_data)
    settled_basis = _settled_basis(tx, tid)
    if in_opening and reopens_seq:
        raise _transition("Znovuotvorenie vyžaduje už potvrdený import")
    if settled_basis and not in_opening:
        events = _evs_now if reopens_seq else _load_events(tx.db, tid)
        in_opening = _settled_part(tx, ticket, events, fields, extra_data)

    if reopens_seq:
        gross = credit_row["_data"].get("gross_minor") or 0
        fee = credit_row["_data"].get("fee_minor") or 0
        net = gross - fee
        if credit_row.get("kind") == "decision":
            net = 0
        debit = fields.get("debit_minor", 0)
        if debit == net:
            seq = tx.event("decision", {**event_data, "reopen_reversed": True},
                           op=op_id, ticket=tid, account=acct,
                           effective_us=fields.get("debited_us") or fields["decided_us"],
                           evidence=evidence)
            for e in _entries_of(tx, reopens_seq):
                # Pri opakovanej zmene verdiktu neobracaj aj staršie storno.
                if e["kind"] != "credit":
                    continue
                _rev_cash = -e["cash"]
                _rev_open = -e["open_cost"]
                _rev_settled = -e["settled_cost"]
                if settled_basis and not e["open_cost"]:
                    # settled legacy: pôvodný kredit písal cash=0/open=0 (už v C);
                    # plné znovuotvorenie musí skutočne odčerpať istinu z old C.
                    _rev_cash = -(credit_row["_data"].get("gross_minor") or 0) + (credit_row["_data"].get("fee_minor") or 0)
                    _rev_open = credit_row["_data"].get("cost_minor") or 0
                    _rev_settled = -(credit_row["_data"].get("cost_minor") or 0)
                tx.entry(seq, e["account"], e["ticket"], kind="correction_reversal",
                         cash=_rev_cash, held=-e["held"], open_cost=_rev_open,
                         turnover=-e["turnover"], settled_cost=_rev_settled,
                         pnl=-e["pnl"])
            tx.db.execute("DELETE FROM payments WHERE event_seq=?", (reopens_seq,))
            event_data["reopen_reversed"] = True
            _reopen_operation(tx, op_id, seq, "reopened")
        else:
            seq = tx.event("decision", {**event_data, "reopen_pending": True},
                           op=op_id, ticket=tid, account=acct,
                           effective_us=fields["debited_us"], evidence=evidence)
            if debit:
                # doložený spätný odpis je skutočný pohyb hotovosti; rozpis
                # istiny ostáva sporom, preto settled/open_cost nemeníme.
                tx.entry(seq, acct, tid, kind="reopen_debit", cash=-debit)
            tx.review("reopen_partial", seq, op=op_id, ticket=tid, account=acct)
            _reopen_operation(tx, op_id, seq, "reopened")
            # spor nemení tickets.result/decided_us (ostáva pôvodné rozhodnutie)
            _touch(tx, acct, tid, op_id)
            m = _pending_math(tx, _ticket_fresh(tx, tid))
            return {"seq": seq, "reopen_pending": True, "credited": False,
                    "open_minor": m["open_minor"],
                    "pending_cost_minor": m["pending_cost_minor"], "op": op_id,
                    "ticket": tid, "account": acct}
    else:
        seq = tx.event("decision", event_data, op=op_id, ticket=tid, account=acct,
                       effective_us=fields["decided_us"], evidence=evidence)
    _upd_ticket(tx, tid, decided_us=fields["decided_us"])
    credited = False
    if fields["result"] == "lost":
        tx.entry(seq, acct, tid, kind="credit", cash=0, open_cost=0 if in_opening else -cost,
                 settled_cost=cost, pnl=-cost)
        tx.db.execute(
            "INSERT INTO payments(account,reference,decision_seq,event_seq)"
            " VALUES(?,?,?,?)", (acct, f"loss:{seq}", seq, seq))
        credited = True
    _upd_ticket(tx, tid, result=_derive_result(tx, _ticket_fresh(tx, tid)))
    _touch(tx, acct, tid, op_id)
    m = _pending_math(tx, _ticket_fresh(tx, tid))
    return {"seq": seq, "credited": credited, "reopen_reversed": bool(
                reopens_seq and event_data.get("reopen_reversed")),
            "open_minor": m["open_minor"],
            "pending_cost_minor": m["pending_cost_minor"], "op": op_id,
            "ticket": tid, "account": acct}


def _derive_result(tx, ticket):
    """tickets.result z efektívnych rozhodnutí: jednoznačné alebo 'mixed'."""
    tid = ticket["id"]
    decs = effective_decisions(tx.db, tid)
    results = {d["result"] for d in decs if d.get("result")}
    if not results:
        return ticket.get("result") or "none"
    if len(results) == 1:
        return next(iter(results))
    return "mixed"


def _reopen_operation(tx, op_id, seq, reason="reopened"):
    if not op_id:
        return
    row = tx.db.execute("SELECT closed_us FROM operations WHERE id=?", (op_id,)).fetchone()
    if row and row["closed_us"] is not None:
        tx.db.execute("UPDATE operations SET closed_us=NULL WHERE id=?", (op_id,))
        tx.review(reason, seq, op=op_id)


def _ticket_fresh(tx, tid):
    return dict(tx.db.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone())


def _do_credit(tx, ticket, fields, evidence, *, in_opening=False, extra_data=None):
    tid, op_id, acct = ticket["id"], ticket["op"], ticket["account"]
    decision = _event_by_seq(tx, fields["decision_seq"])
    ref = (evidence or {}).get("reference")
    cost = fields["cost_minor"]
    gross = fields["gross_minor"]
    fee = fields["fee_minor"]
    _evs_cred = _load_events(tx.db, tid)
    _by_cred = {e["seq"]: e for e in _evs_cred}
    _dec_live = _by_cred.get(fields["decision_seq"])
    _eff_seqs = {d["seq"] for d in _decisions(tx.db, _evs_cred, tid)}
    if (not ref or _is_attestation(evidence) or decision["ticket"] != tid or decision["kind"] != "decision"
            or decision["_data"].get("cost_minor") != cost or decision["_data"].get("result") == "lost"
            or decision["_data"].get("unverified") or decision["_data"].get("reopen_pending")
            or fields["credited_us"] < decision["_data"]["decided_us"]
            or not _dec_live or not _dec_live["_active"] or fields["decision_seq"] not in _eff_seqs):
        raise _invalid("Kredit nezodpovedá doloženému rozhodnutiu")
    if fee > gross:
        raise _invalid("Poplatok nesmie presiahnuť hrubú sumu")
    if not in_opening and _settled_basis(tx, tid):
        in_opening = _settled_part(tx, ticket, _evs_cred, fields, extra_data)
    event_data = {"op": op_id, "ticket": tid,
                  "decision_seq": fields["decision_seq"], "cost_minor": cost,
                  "gross_minor": gross, "fee_minor": fee,
                  "credited_us": fields["credited_us"],
                  "result": fields.get("result")}
    if extra_data:
        event_data.update(extra_data)
    seq = tx.event("credit", event_data, op=op_id, ticket=tid, account=acct,
                   effective_us=fields["credited_us"], evidence=evidence)
    if in_opening:
        tx.entry(seq, acct, tid, kind="credit", cash=0, open_cost=0,
                 settled_cost=cost, pnl=gross - fee - cost)
    else:
        tx.entry(seq, acct, tid, kind="credit", cash=gross - fee,
                 open_cost=-cost, settled_cost=cost, pnl=gross - fee - cost)
    if ref:
        tx.db.execute(
            "INSERT INTO payments(account,reference,decision_seq,event_seq)"
            " VALUES(?,?,?,?)", (acct, ref, fields["decision_seq"], seq))
    _touch(tx, acct, tid, op_id)
    m = _pending_math(tx, _ticket_fresh(tx, tid))
    return {"seq": seq, "credited": True, "duplicate": False,
            "open_minor": m["open_minor"],
            "pending_cost_minor": m["pending_cost_minor"], "op": op_id,
            "ticket": tid, "account": acct}


# --------------------------------------------------------------------------- #
# akcie
# --------------------------------------------------------------------------- #

def _require_ticket(tx, data):
    tid = data.get("ticket") or tx.ticket
    if not tid:
        raise _invalid("Chýba ticket")
    ticket = tx.get("tickets", tid)
    if ticket["submission"] == "accepted":
        legacy = _legacy_row(tx, tid)
        if legacy and legacy["status"] != "confirmed":
            raise _transition("Prijatie odporuje stavu migrovaného tiketu")
    return ticket


def _submission_ticket(tx, data):
    """Spoločná kontrola pred verdiktom, pokusom aj degradáciou na neistotu."""
    ticket = _require_ticket(tx, data)
    if ticket["submission"] != "accepted":
        if _legacy_row(tx, ticket["id"]):
            raise _transition("Migrovaný tiket vyžaduje kontrolu cez legacy_confirm/legacy_exclude")
        _require_unbooked(tx, ticket["id"])
    return ticket


def _action_submitted(tx, data):
    ticket = _submission_ticket(tx, data)
    if ticket["submission"] not in _SUBMITTED_FROM:
        raise _transition("submitted nie je z tohto stavu možné")
    tid, op_id, acct = ticket["id"], ticket["op"], ticket["account"]
    submitted_us = data["submitted_us"]
    att = _attempt_row(tx, tid)
    if att and att.get("submitted_us") is not None and att["submitted_us"] != submitted_us:
        pass  # review nižšie po evente
    event_data = {"op": op_id, "ticket": tid, "submitted_us": submitted_us}
    if data.get("attempted_minor") is not None:
        event_data["attempted_minor"] = data["attempted_minor"]
    _ensure_attempt(tx, tid, submitted_us=submitted_us,
                    attempted_minor=data.get("attempted_minor"),
                    proof_data=event_data)
    att2 = _attempt_row(tx, tid)
    conflict = (att is not None and att.get("submitted_us") is not None
                and att["submitted_us"] != submitted_us)
    seq = tx.event("submitted", event_data, op=op_id, ticket=tid, account=acct,
                   effective_us=submitted_us, evidence=data.get("evidence"))
    if conflict:
        tx.review("submitted_conflict", seq, op=op_id, ticket=tid, account=acct)
    elif att2:
        tx.db.execute("UPDATE attempts SET submitted_us=COALESCE(submitted_us,?)"
                      " WHERE ticket=?", (submitted_us, tid))
        if data.get("attempted_minor") is not None:
            tx.db.execute("UPDATE attempts SET attempted_minor="
                          "COALESCE(attempted_minor,?) WHERE ticket=?",
                          (data["attempted_minor"], tid))
    new_sub = "attempted" if ticket["submission"] == "intent_recorded" else ticket["submission"]
    _upd_ticket(tx, tid, submission=new_sub, submitted_us=submitted_us)
    _touch(tx, acct, tid, op_id)
    return {"seq": seq, "submitted_us": submitted_us,
            "hold_minor": _hold_amount(tx, tid), "op": op_id, "ticket": tid,
            "account": acct}


def _downgrade_unknown(tx, ticket, data, evidence, review_reason):
    fields = {"reason": data.get("reason"), "effective_us": data.get("effective_us"),
              "upper_minor": data.get("upper_minor"),
              "attempted_minor": data.get("attempted_minor"),
              "observed": data.get("observed")}
    detail = _do_unknown(tx, ticket, fields, evidence,
                         extra_reviews=(review_reason,))
    detail["unverified"] = True
    return detail


def _action_reject(tx, data):
    ticket = _submission_ticket(tx, data)
    if ticket["submission"] not in _REJECT_FROM:
        raise _transition("reject nie je z tohto stavu možné")
    evidence = data.get("evidence")
    if _is_attestation(evidence):
        return _downgrade_unknown(tx, ticket, data, evidence, "reject_unverified")
    return _do_reject(tx, ticket, data, evidence)


def _action_not_submitted(tx, data):
    ticket = _submission_ticket(tx, data)
    if ticket["submission"] not in _NOT_SUBMITTED_FROM:
        raise _transition("not_submitted nie je z tohto stavu možné")
    evidence = data.get("evidence")
    if _is_attestation(evidence) and (
            _attempt_row(tx, ticket["id"]) is not None
            or ticket["submission"] in ("intent_recorded", "attempted", "unknown")):
        return _downgrade_unknown(tx, ticket, data, evidence,
                                  "not_submitted_unverified")
    return _do_reject(tx, ticket, data, evidence, event_kind="not_submitted")


def _action_unknown(tx, data):
    ticket = _submission_ticket(tx, data)
    if ticket["submission"] not in _UNKNOWN_FROM:
        raise _transition("unknown nie je z tohto stavu možné")
    return _do_unknown(tx, ticket, data, data.get("evidence"))


def _action_accept(tx, data):
    ticket = _submission_ticket(tx, data)
    tid = ticket["id"]
    evidence = data.get("evidence")
    # idempotentné zopakovanie rovnakých faktov na tom istom tikete
    if (ticket["submission"] == "accepted" and data.get("external_id")
            and ticket.get("external_id") == data.get("external_id")):
        if (ticket.get("accepted_minor") == data.get("accepted_minor")
                and ticket.get("accepted_odds") == data.get("accepted_odds")
                and ticket.get("accepted_us") == data.get("accepted_us")):
            # Len aktívny doklad so skutočným obratom, aj po oprave či prehratí.
            matches = [e["seq"] for e in _load_events(tx.db, tid)
                       if e["_active"] and _replay_kind(e) in ("accept", "legacy_confirm")
                       and not e["_data"].get("incomplete")
                       and all(e["_data"].get(k) == ticket[k] for k in
                               ("external_id", "accepted_minor", "accepted_odds", "accepted_us"))]
            if len(matches) != 1:
                raise _conflict("Prijatie nemá jednoznačný aktívny doklad", ticket=tid)
            return {"duplicate": True, "seq": matches[0],
                    "terms_changed": False, "op": ticket["op"], "ticket": tid,
                    "account": ticket["account"]}
        raise _conflict("Externé ID už je viazané na iné fakty", ticket=tid)
    if ticket["submission"] not in _ACCEPT_FROM:
        raise _transition("accept nie je z tohto stavu možné")
    other = _other_external(tx, ticket["account"], data.get("external_id"), tid)
    if other and data.get("external_id"):
        raise _conflict("Externé ID už patrí inému tiketu", ticket=other)
    evidence_strong = not _is_attestation(evidence)
    has_attempt = (_attempt_row(tx, tid) is not None
                   or ticket["submission"] in ("intent_recorded", "attempted", "unknown"))
    for _f in ("accepted_us", "submitted_us"):
        if data.get(_f) is not None and data[_f] > tx.now:
            raise _invalid(f"{_f} nesmie byť v budúcnosti")
    _att0 = _attempt_row(tx, tid)
    if (_att0 and _att0.get("submitted_us") is not None
            and data.get("accepted_us") is not None
            and data["accepted_us"] < _att0["submitted_us"]):
        raise _invalid("accepted_us je pred časom podania pokusu")
    missing = [k for k in ("external_id", "accepted_minor", "accepted_odds",
                           "accepted_us") if data.get(k) is None]
    if missing or (not evidence_strong and has_attempt):
        if not evidence_strong and has_attempt and not missing:
            observed = {k: data.get(k) for k in
                        ("external_id", "accepted_minor", "accepted_odds",
                         "accepted_us", "submitted_us") if data.get(k) is not None}
            fields = {"reason": "accept_unverified",
                      "effective_us": data.get("accepted_us"),
                      "upper_minor": data.get("upper_minor"),
                      "attempted_minor": data.get("attempted_minor"),
                      "observed": observed,
                      "submitted_us": data.get("submitted_us")}
            detail = _do_unknown(tx, ticket, fields, evidence,
                                 extra_reviews=("accept_unverified",))
            detail["unverified"] = True
            return detail
        # neúplné prijatie: fakty do eventu, hold aspoň väčšia známa suma
        op_id, acct = ticket["op"], ticket["account"]
        hold_amt = _hold_amount(tx, tid)
        candidates = [hold_amt, data.get("accepted_minor"),
                      data.get("attempted_minor"), ticket.get("planned_minor")]
        known = max([c for c in candidates if c is not None], default=0)
        event_data = {"op": op_id, "ticket": tid, "incomplete": True}
        for k in ("external_id", "accepted_minor", "accepted_odds",
                  "accepted_us", "submitted_us", "attempted_minor"):
            if data.get(k) is not None:
                event_data[k] = data[k]
        _ensure_attempt(tx, tid, submitted_us=data.get("submitted_us"),
                        attempted_minor=data.get("attempted_minor"),
                        proof_data=event_data)
        seq = tx.event("accept", event_data, op=op_id, ticket=tid, account=acct,
                       effective_us=data.get("accepted_us") or tx.now,
                       evidence=evidence)
        delta = known - hold_amt
        if delta > 0:
            tx.entry(seq, acct, tid, kind="unknown_upper", held=delta)
            _set_hold(tx, tid, known)
        _upd_ticket(tx, tid, submission="unknown",
                    submitted_us=data.get("submitted_us") or ticket.get("submitted_us"))
        _attempt_verdict(tx, tid, "unknown", data.get("accepted_us"))
        tx.review("accept_incomplete", seq, op=op_id, ticket=tid, account=acct)
        _touch(tx, acct, tid, op_id)
        return {"seq": seq, "incomplete": True, "hold_minor": known,
                "unbounded": known == 0, "op": op_id, "ticket": tid,
                "account": acct}
    return _do_accept(tx, ticket, data, evidence)


def _action_decision(tx, data):
    ticket = _require_ticket(tx, data)
    if ticket["submission"] != "accepted":
        raise _transition("decision vyžaduje prijatý tiket")
    if data.get("result") not in _RESULTS:
        raise _invalid("Neplatný výsledok rozhodnutia")
    if data.get("decided_us") is not None and data["decided_us"] > tx.now:
        raise _invalid("decided_us nesmie byť v budúcnosti")
    if ticket.get("accepted_us") is not None and data.get("decided_us") is not None \
            and data["decided_us"] < ticket["accepted_us"]:
        raise _invalid("decided_us je pred prijatím tiketu")
    if _is_attestation(data.get("evidence")):
        return _downgrade_unknown_decision(tx, ticket, data)
    return _do_decision(tx, ticket, data, data.get("evidence"))


def _downgrade_unknown_decision(tx, ticket, data):
    # atestácia sama neurčuje športový výsledok prijatého tiketu
    tid, op_id, acct = ticket["id"], ticket["op"], ticket["account"]
    seq = tx.event("decision", {"op": op_id, "ticket": tid, "unverified": True,
                                "result": data.get("result"),
                                "decided_us": data.get("decided_us"),
                                "cost_minor": data.get("cost_minor")},
                   op=op_id, ticket=tid, account=acct,
                   effective_us=data.get("decided_us"), evidence=data.get("evidence"))
    tx.review("decision_unverified", seq, op=op_id, ticket=tid, account=acct)
    _reopen_operation(tx, op_id, seq, "reopened")
    _touch(tx, acct, tid, op_id)
    m = _pending_math(tx, ticket)
    return {"seq": seq, "unverified": True, "credited": False,
            "open_minor": m["open_minor"],
            "pending_cost_minor": m["pending_cost_minor"], "op": op_id,
            "ticket": tid, "account": acct}


def _action_credit(tx, data):
    ticket = _require_ticket(tx, data)
    if ticket["submission"] != "accepted":
        raise _transition("credit vyžaduje prijatý tiket")
    tid, acct = ticket["id"], ticket["account"]
    evidence = data.get("evidence")
    ref = (evidence or {}).get("reference")
    if not ref:
        raise _invalid("Credit vyžaduje referenciu dokladu")
    if data.get("credited_us") is not None and data["credited_us"] > tx.now:
        raise _invalid("credited_us nesmie byť v budúcnosti")
    dec_seq = data["decision_seq"]
    dec = _event_by_seq(tx, dec_seq)
    if dec["_data"].get("decided_us") is not None and data.get("credited_us") is not None \
            and data["credited_us"] < dec["_data"]["decided_us"]:
        raise _invalid("credited_us je pred rozhodnutím")
    dec_data = dec["_data"]
    if dec["kind"] != "decision" or dec["ticket"] != tid:
        raise _transition("decision_seq nepatrí tomuto tiketu")
    if dec_data.get("unverified"):
        raise _transition("Neoverené rozhodnutie nemožno pripísať")
    if dec_data.get("reopen_pending"):
        raise _transition("Čiastočne sporné rozhodnutie nemožno pripísať")
    events = _load_events(tx.db, tid)
    ev_by_seq = {e["seq"]: e for e in events}
    if not ev_by_seq.get(dec_seq, {}).get("_active", False):
        raise _transition("Rozhodnutie už nie je aktívne")
    _eff = {d["seq"] for d in _decisions(tx.db, events, tid)}
    if dec_seq not in _eff:
        raise _transition("Rozhodnutie nie je efektívne")
    pay = _payment_existing(tx, acct, ref)
    if pay:
        orig = ev_by_seq.get(pay["event_seq"])
        if orig and orig["_active"] and orig["kind"] == "credit" \
                and orig["ticket"] == tid \
                and orig["_data"].get("decision_seq") == dec_seq \
                and orig["_data"].get("cost_minor") == data["cost_minor"] \
                and orig["_data"].get("gross_minor") == data["gross_minor"] \
                and orig["_data"].get("fee_minor") == data["fee_minor"] \
                and orig["_data"].get("credited_us") == data["credited_us"]:
            m = _pending_math(tx, ticket)
            return {"duplicate": True, "seq": pay["event_seq"], "credited": True,
                    "open_minor": m["open_minor"],
                    "pending_cost_minor": m["pending_cost_minor"],
                    "op": ticket["op"], "ticket": tid, "account": acct}
        raise _conflict("Referencia platby už existuje s inými faktmi",
                        ticket=tid)
    existing = [e for e in events if e["_active"] and e["kind"] == "credit"
                and e["_data"].get("decision_seq") == dec_seq]
    pay_by_dec = tx.db.execute(
        "SELECT * FROM payments WHERE decision_seq=?", (dec_seq,)).fetchone()
    if existing or pay_by_dec:
        raise _conflict("Táto časť rozhodnutia už bola pripísaná", ticket=tid)
    if dec_data.get("cost_minor") != data["cost_minor"]:
        raise _invalid("cost_minor nesedí s rozhodnutím")
    m = _pending_math(tx, ticket)
    stake = ticket.get("accepted_minor") or 0
    if m["settled_cost_minor"] + data["cost_minor"] > stake:
        raise _invalid("Súčet pripísaných častí presahuje prijatú sumu")
    fields = dict(data, result=dec_data.get("result"))
    return _do_credit(tx, ticket, fields, evidence)


def _new_external_op(tx, account, snapshot, parent=None):
    op_id = str(uuid.uuid4())
    tx.db.execute(
        "INSERT INTO operations(id,origin,key,scanner_first_seen,inspector_since,"
        "parent,fingerprint,state,version,created_us,approved_plan,snapshot,closed_us)"
        " VALUES(?, ?,NULL,NULL,NULL,NULL,NULL,'partially_submitted',0,?,NULL,?,NULL)",
        (op_id, "external", tx.now, _json(snapshot or {})))
    if parent:
        tx.db.execute("UPDATE operations SET parent=? WHERE id=?", (parent, op_id))
    tx.op = op_id
    return op_id


def _new_external_ticket(tx, op_id, account, native, snapshot):
    stored = dict(native or {})
    if not all(stored.get(k) for k in ("bookmaker", "source", "fixture", "market_id", "selection_id")):
        stored["identity_unverified"] = True
    tid = str(uuid.uuid4())

    tx.db.execute(
        "INSERT INTO tickets(id,op,ordinal,account,plan_rev,native,planned_minor,"
        "planned_odds,submission,result,prepare_id,external_id,submitted_us,"
        "accepted_us,accepted_minor,accepted_odds,decided_us,version)"
        " VALUES(?,?,0,?,NULL,?,NULL,NULL,'planned','none',NULL,NULL,NULL,NULL,NULL,NULL,NULL,0)",
        (tid, op_id, account, _json(stored)))
    tx.ticket = tid
    tx.account = account
    return _ticket_fresh(tx, tid)


def _validate_native_attach(ticket, native):
    stored = _json_decode(ticket["native"])
    for key in ("bookmaker", "source", "fixture", "market_id", "selection_id", "outcome"):
        if not stored.get(key) or stored[key] != native.get(key):
            raise _conflict("Neúplná alebo odlišná identita tiketu", ticket=ticket["id"])


def _action_record_external(tx, data):
    acct = data.get("account") or tx.account
    if not acct:
        raise _invalid("Chýba account")
    book = tx.get("accounts", acct)["book"]
    native = data["native"]
    if native.get("bookmaker") not in (book, BOOKS[book]):
        raise _invalid("Stávkovka na doklade nezodpovedá účtu")
    native = dict(native, bookmaker=BOOKS[book])
    submission = data.get("submission")
    if submission not in ("accepted", "rejected", "unknown"):
        raise _invalid("Neplatné submission pre record_external")
    details = dict(data.get("details") or {})
    evidence = details.get("evidence") or data.get("evidence")
    tid_in = data.get("ticket")
    ticket = None
    op_id = data.get("op")
    if tid_in:
        ticket = _submission_ticket(tx, data)
        if ticket["account"] != acct:
            raise _invalid("Tiket patrí inému účtu, než je uvedené")
        _validate_native_attach(ticket, native)
        op_id = op_id or ticket["op"]
        if ticket["op"] != op_id:
            raise _invalid("op nesedí s tiketom")
        _check(tx, acct, tid_in, op_id)
    else:
        parent = data.get("parent")
        if parent:
            tx.get("operations", parent)
        op_id = _new_external_op(tx, acct, data.get("snapshot"), parent=parent)
        ticket = _new_external_ticket(tx, op_id, acct, native, data["snapshot"])
    fields = dict(details)
    fields.pop("evidence", None)
    # event kind = record_external; účtovné efekty podľa submission
    if ticket["submission"] in ("rejected", "not_submitted", "legacy_unverified"):
        raise _transition("Odlišný doklad vyžaduje opravu alebo samostatný tiket")
    if ticket["submission"] in ("accepted",) and submission in ("rejected", "unknown"):
        raise _transition("Prijatý tiket nemožno prepísať odmietnutím/neurčitosťou")
    if submission == "accepted":
        if ticket["submission"] == "accepted":
            return _action_accept(tx, {"ticket": ticket["id"], **details})
        if _is_attestation(evidence):
            return _do_unknown(tx, ticket, dict(observed=fields, effective_us=fields["accepted_us"]), evidence,
                               event_kind="record_external",
                               extra_reviews=("accept_unverified",))
        return _do_accept(tx, ticket, fields, evidence,
                          event_kind="record_external", check_transition=False)
    if submission == "rejected":
        if not _is_attestation(evidence):
            return _do_reject(tx, ticket, fields, evidence, event_kind="record_external")
    # unknown
    return _do_unknown(tx, ticket, fields, evidence,
                       event_kind="record_external")


def _legacy_row(tx, tid):
    r = tx.db.execute("SELECT * FROM legacy_map WHERE ticket=?", (tid,)).fetchone()
    return dict(r) if r else None


def _resolve_legacy_reviews(tx, tid, seq):
    tx.db.execute(
        "UPDATE reviews SET resolved_seq=? WHERE ticket=? AND resolved_seq IS NULL"
        " AND reason IN ('legacy_recovery','recovery_required','legacy_unknown')",
        (seq, tid))


def _action_legacy_confirm(tx, data):
    ticket = _require_ticket(tx, data)
    tid, op_id, acct = ticket["id"], ticket["op"], ticket["account"]
    lm = _legacy_row(tx, tid)
    if lm is None:
        raise _invalid("Tiket nemá legacy záznam")
    if lm["status"] != "unreviewed":
        raise _transition("Legacy tiket už bol vybavený")
    if ticket["submission"] == "accepted":
        raise _transition("Legacy tiket už je prijatý")
    if ticket["submission"] not in ("unknown", "legacy_unverified"):
        raise _transition("Legacy_confirm vyžaduje unknown alebo legacy_unverified tiket")
    _op_row = tx.db.execute("SELECT closed_us FROM operations WHERE id=?", (op_id,)).fetchone()
    if _op_row and _op_row["closed_us"] is not None:
        raise _transition("Operácia je uzavretá")
    evidence = data.get("evidence")
    hold = _hold_row(tx, tid)
    basis_pending = bool(hold and hold["kind"] == "legacy_unknown") \
        or ticket["submission"] == "unknown"
    basis = "pending" if basis_pending else "settled"
    accept_fields = dict(data.get("accept") or {})
    evidence = accept_fields.pop("evidence", None) or evidence
    acc = _do_accept(tx, ticket, accept_fields, evidence,
                     event_kind="legacy_confirm", check_transition=False,
                     settled_basis=not basis_pending)
    dec_seqs = []
    for dec in (data.get("decisions") or []):
        df = dict(dec)
        decision_evidence = df.pop("evidence", None) or evidence
        dec_seqs.append(_do_decision(tx, _ticket_fresh(tx, tid), df, decision_evidence,
                                     in_opening=not basis_pending)["seq"])
    credit_seqs = []
    seen_decisions = set()
    seen_refs = set()
    for cr in (data.get("credits") or []):
        cf = dict(cr)
        c_evidence = cf.pop("evidence", None) or evidence
        if cf.get("decision_index") is not None:
            idx = cf["decision_index"]
            if not isinstance(idx, int) or isinstance(idx, bool) or not (0 <= idx < len(dec_seqs)):
                raise _invalid("credit bez platného decision_index")
            cf["decision_seq"] = dec_seqs[idx]
        elif cf.get("decision_seq") is not None:
            drow = _event_by_seq(tx, cf["decision_seq"])
            if drow["ticket"] != tid or drow["kind"] != "decision":
                raise _transition("decision_seq nepatrí tomuto tiketu")
            cf["decision_seq"] = drow["seq"]
        else:
            raise _invalid("credit bez decision_index")
        if cf["decision_seq"] in seen_decisions:
            raise _conflict("Rozhodnutie má už kredit v legacy_confirm", ticket=tid)
        seen_decisions.add(cf["decision_seq"])
        dec_data = _event_by_seq(tx, cf["decision_seq"])["_data"]
        if dec_data.get("cost_minor") != cf.get("cost_minor"):
            raise _invalid("cost_minor nesedí s rozhodnutím")
        ref = (c_evidence or {}).get("reference")
        if not ref:
            raise _invalid("Credit vyžaduje referenciu dokladu")
        if ref in seen_refs:
            raise _conflict("Duplicitná referencia platby", ticket=tid)
        seen_refs.add(ref)
        existing_pay = _payment_existing(tx, acct, ref)
        if existing_pay:
            raise _conflict("Referencia platby už existuje", ticket=tid)
        existing_cred = tx.db.execute(
            "SELECT 1 FROM payments WHERE decision_seq=?",
            (cf["decision_seq"],)).fetchone()
        if existing_cred:
            raise _conflict("Táto časť rozhodnutia už bola pripísaná", ticket=tid)
        cf["result"] = dec_data.get("result")
        cf.pop("decision_index", None)
        credit_seqs.append(_do_credit(tx, _ticket_fresh(tx, tid), cf, c_evidence,
                                      in_opening=not basis_pending)["seq"])
    if not basis_pending and _pending_math(tx, _ticket_fresh(tx, tid))["settled_cost_minor"] != accept_fields["accepted_minor"]:
        raise _invalid("Starý vyrovnaný tiket vyžaduje doložené vyrovnanie celej istiny")
    tx.db.execute("UPDATE legacy_map SET status='confirmed' WHERE ticket=?", (tid,))
    _resolve_legacy_reviews(tx, tid, acc["seq"])
    _touch(tx, acct, tid, op_id)
    return {"seq": acc["seq"], "basis": basis, "decisions": dec_seqs,
            "credits": credit_seqs, "op": op_id, "ticket": tid, "account": acct}


def _action_legacy_exclude(tx, data):
    ticket = _require_ticket(tx, data)
    tid, op_id, acct = ticket["id"], ticket["op"], ticket["account"]
    lm = _legacy_row(tx, tid)
    if lm is None:
        raise _invalid("Tiket nemá legacy záznam")
    if lm["status"] != "unreviewed":
        raise _transition("Legacy tiket už bol vybavený")
    if ticket["submission"] == "accepted":
        raise _transition("Prijatý tiket nemožno vylúčiť ako legacy")
    _require_unbooked(tx, tid)
    hold_amt = _hold_amount(tx, tid)
    seq = tx.event("legacy_exclude",
                   {"op": op_id, "ticket": tid, "reason": data.get("reason")},
                   op=op_id, ticket=tid, account=acct, evidence=data.get("evidence"))
    if hold_amt:
        tx.entry(seq, acct, tid, kind="legacy_exclude", held=-hold_amt)
        tx.db.execute("DELETE FROM holds WHERE ticket=?", (tid,))
    _upd_ticket(tx, tid, submission="not_submitted")
    tx.db.execute("UPDATE legacy_map SET status='excluded' WHERE ticket=?", (tid,))
    _resolve_legacy_reviews(tx, tid, seq)
    _touch(tx, acct, tid, op_id)
    return {"seq": seq, "hold_minor": 0, "op": op_id, "ticket": tid,
            "account": acct}


# --------------------------------------------------------------------------- #
# correct
# --------------------------------------------------------------------------- #

def _head_of(events, target):
    head = target
    while True:
        nxt = None
        for e in events:
            if e["kind"] == head["kind"] and e["ticket"] == head["ticket"] and e["account"] == head["account"] \
                    and e["seq"] > head["seq"] \
                    and (e["_data"].get("corrects_seq") or e["_data"].get("replays_seq")) == head["seq"]:
                nxt = e
                break
        if nxt is None:
            return head
        head = nxt


def _replay_accept_hold(tx, old_seq):
    total = sum(e["held"] for e in _entries_of(tx, old_seq))
    return -total


def _restore_payment(tx, account, event_seq, evidence, *, decision_seq=None,
                     fallback_ref=None):
    ref = (evidence or {}).get("reference") or fallback_ref
    if not ref:
        return
    row = tx.db.execute("SELECT 1 FROM payments WHERE account=? AND reference=?",
                        (account, ref)).fetchone()
    if row:
        raise _conflict("Referencia platby už existuje")
    tx.db.execute("INSERT INTO payments(account,reference,decision_seq,event_seq)"
                  " VALUES(?,?,?,?)", (account, ref, decision_seq, event_seq))



def _apply_legacy_replacement(tx, head, merged, evidence, replay_map):
    """Main validuje opravený legacy_confirm ako flat accept (op/ticket
    injektované journalom). Dependent decision/credit eventy replayuje
    všeobecný correct reťazec, nie táto funkcia."""
    tid = head["ticket"]
    ticket = _ticket_fresh(tx, tid)
    settled_basis = _settled_basis(tx, tid)
    acc = _do_accept(tx, ticket, merged, evidence,
                     event_kind="legacy_confirm", check_transition=False,
                     replay_hold=_replay_accept_hold(tx, head["seq"]),
                     settled_basis=settled_basis,
                     extra_data={"corrects_seq": head["seq"]})
    replay_map[head["seq"]] = acc["seq"]
    return {"seq": acc["seq"]}


def _dep_evidence(dep):
    try:
        ev = _json_decode(dep.get("evidence")) if dep.get("evidence") else None
    except Exception:
        ev = None
    return ev if isinstance(ev, dict) and ev else None


def _reversal_event(tx, e, reason, evidence=None):
    """Vlastný reverzný event pre jeden článok reťazca (entries negované)."""
    seq = tx.event("correct",
                   {"target_seq": e["seq"], "reason": reason,
                    "replaces_kind": e["kind"]},
                   op=e["op"], ticket=e["ticket"], account=e["account"],
                   effective_us=e["effective_us"], evidence=evidence,
                   reverses=e["seq"])
    for en in _entries_of(tx, e["seq"]):
        tx.entry(seq, en["account"], en["ticket"], kind="correction_reversal",
                 cash=-en["cash"], held=-en["held"], open_cost=-en["open_cost"],
                 turnover=-en["turnover"], settled_cost=-en["settled_cost"],
                 pnl=-en["pnl"])
    return seq


def _replay_submitted(tx, dep, ddata, ev, extra):
    """Correct replay pokusu: bez _SUBMITTED_FROM a bez submitted_conflict;
    aktualizuje attempts aj ticket, zachováva corrects/replays_seq+evidence."""
    tid = dep["ticket"]
    ticket = _ticket_fresh(tx, tid)
    submitted_us = ddata.get("submitted_us") or dep["effective_us"]
    _ensure_attempt(tx, tid, submitted_us=submitted_us,
                    attempted_minor=ddata.get("attempted_minor"),
                    proof_data=dict(ddata, **extra))
    tx.db.execute("UPDATE attempts SET submitted_us=? WHERE ticket=?",
                  (submitted_us, tid))
    if ddata.get("attempted_minor") is not None:
        tx.db.execute("UPDATE attempts SET attempted_minor=? WHERE ticket=?",
                      (ddata["attempted_minor"], tid))
    event_data = {"op": ticket["op"], "ticket": tid, "submitted_us": submitted_us}
    if ddata.get("attempted_minor") is not None:
        event_data["attempted_minor"] = ddata["attempted_minor"]
    event_data.update(extra)
    seq = tx.event("submitted", event_data, op=ticket["op"], ticket=tid,
                   account=ticket["account"], effective_us=submitted_us, evidence=ev)
    # submission tiketu určuje ďalší replay článok; tu len čas podania
    _upd_ticket(tx, tid, submitted_us=submitted_us)
    _touch(tx, ticket["account"], tid, ticket["op"])
    return {"seq": seq, "submitted_us": submitted_us}


def _replay_kind(event):
    """Externý doklad uchováva skutočný verdikt v dátach udalosti."""
    if event["kind"] == "record_external":
        return {"accepted": "accept", "rejected": "reject", "unknown": "unknown"}.get(
            event["_data"].get("submission"))
    return event["kind"]


def _replay_dependent(tx, dep, evidence, *, head=False, merged=None,
                      replay_map=None, settled_basis=False, old_payments=None,
                      correct_seq=None):
    """Replay jedného článku s vlastným pôvodným dôkazom; vracia výsledok."""
    replay_map = replay_map if replay_map is not None else {}
    tid = dep["ticket"]
    ticket = _ticket_fresh(tx, tid) if tid else None
    ev = evidence if head else _dep_evidence(dep)
    ddata = deepcopy(merged if merged is not None else dep["_data"])
    ddata.pop("corrects_seq", None)
    ddata.pop("replays_seq", None)
    extra = {"corrects_seq": dep["seq"]} if head else {"replays_seq": dep["seq"]}
    kind = _replay_kind(dep)
    # Fáza A mohla obrat vynulovať, no skorší článok prehratia už mohol
    # prijatie obnoviť. Kontroluj každý pokus a verdikt vrátane externých.
    if kind in ("submitted", "unknown", "reject", "not_submitted"):
        _require_unbooked(tx, tid)
    if kind == "credit":
        if ddata.get("decision_seq") in replay_map:
            ddata["decision_seq"] = replay_map[ddata["decision_seq"]]
        dec = _event_by_seq(tx, ddata["decision_seq"])
        ddata["result"] = dec["_data"].get("result")
        if old_payments and dep["seq"] in old_payments:
            ev = dict(ev or {})
            ev.setdefault("reference", old_payments[dep["seq"]]["reference"])
            ev.setdefault("type", "operator_receipt")
        elif head and isinstance(evidence, dict) and evidence.get("reference"):
            ev = evidence
        r = _do_credit(tx, ticket, ddata, ev,
                       extra_data=extra)
        # jedinečnosť kreditu: payment väzba pre replayovaný kredit
        replay_map[dep["seq"]] = r["seq"]
        return r
    if kind == "decision":
        if ddata.get("reopens_seq") in replay_map:
            ddata["reopens_seq"] = replay_map[ddata["reopens_seq"]]
        if ddata.get("unverified") or (not head and _is_attestation(ev)):
            _udata = {"op": ticket["op"], "ticket": tid, "unverified": True,
                      "result": ddata.get("result"), "decided_us": ddata.get("decided_us"),
                      "cost_minor": ddata.get("cost_minor")}
            _udata.update(extra)
            _seq = tx.event("decision", _udata, op=ticket["op"], ticket=tid,
                            account=ticket["account"], effective_us=ddata.get("decided_us"),
                            evidence=ev)
            tx.review("correction_disputed", _seq, op=ticket["op"], ticket=tid,
                      account=ticket["account"])
            _reopen_operation(tx, ticket["op"], _seq, "reopened")
            replay_map[dep["seq"]] = _seq
            return {"seq": _seq, "unverified": True}
        r = _do_decision(tx, ticket, ddata, ev, extra_data=extra)
        replay_map[dep["seq"]] = r["seq"]
        return r
    if kind is None:
        raise _transition("Nejednoznačný externý doklad nemožno prehrať")
    if kind == "accept":
        return _do_accept(tx, ticket, ddata, ev, event_kind=dep["kind"], check_transition=False,
                          settled_basis=settled_basis, extra_data=extra)
    if kind in ("reject", "not_submitted"):
        return _do_reject(tx, ticket, ddata, ev, event_kind=dep["kind"], extra_data=extra)
    if kind == "unknown":
        return _do_unknown(tx, ticket, ddata, ev, event_kind=dep["kind"], extra_data=extra, replay=True)
    if kind == "submitted":
        return _replay_submitted(tx, dep, ddata, ev, extra)
    if kind == "cash":
        if ddata.get("kind") not in ("opening", "deposit", "withdrawal"):
            raise _invalid("Neplatný druh hotovostného pohybu pri oprave")
        if ddata.get("kind") == "opening":
            _others = tx.db.execute(
                "SELECT 1 FROM events e WHERE e.account=? AND e.kind='cash'"
                " AND e.seq<>? AND json_extract(e.data,'$.kind')='opening'"
                " AND NOT EXISTS(SELECT 1 FROM events r WHERE r.reverses=e.seq) LIMIT 1",
                (dep["account"], dep["seq"])).fetchone()
            if _others:
                raise _conflict("Účet už má opening pohyb", ticket=tid)
        amount = ddata.get("amount_minor") or 0
        signed = -amount if ddata.get("kind") == "withdrawal" else amount
        seq = tx.event("cash", dict(ddata, **extra), account=dep["account"],
                       effective_us=ddata.get("effective_us"), evidence=ev)
        tx.entry(seq, dep["account"], kind="cash", cash=signed)
        _restore_payment(tx, dep["account"], seq, ev, decision_seq=None,
                         fallback_ref=f"cash:{dep['seq']}")
        return {"seq": seq}
    if kind == "adjust":
        seq = tx.event("adjust", dict(ddata, **extra), account=dep["account"],
                       effective_us=ddata.get("effective_us") or dep["effective_us"], evidence=ev)
        tx.entry(seq, dep["account"], kind="adjust",
                 cash=ddata.get("difference_minor") or 0)
        _restore_payment(tx, dep["account"], seq, ev, decision_seq=None,
                         fallback_ref=f"adjust:{dep['seq']}")
        return {"seq": seq}
    raise _invalid(f"Replay druhu {kind} nie je podporovaný")


def _action_correct(tx, data):
    target_seq = data.get("target_seq")
    if not isinstance(target_seq, int) or isinstance(target_seq, bool):
        raise _invalid("target_seq musí byť celé číslo")
    target = _event_by_seq(tx, target_seq)
    if target["reverses"] is not None:
        raise _transition("Reverzný event nemožno opraviť")
    events = _load_events(tx.db, target["ticket"])
    target = next((e for e in events if e["seq"] == target_seq), target)
    head = _head_of(events, target)
    if not head["_active"]:
        raise _transition("Cieľ opravy už nie je aktívny")
    tid, op_id, acct = head["ticket"], head["op"], head["account"]
    _check(tx, acct, tid, op_id)
    # V starých knihách mohol pokus predchádzať aj potvrdeniu či vylúčeniu.
    # Ich účinky bežný replay neobnoví. Zastav sa ešte pred zápisom sporu.
    if tid and head["kind"] in ("unknown", "submitted") and _legacy_row(tx, tid):
        raise _transition("Starší pokus migrovaného tiketu vyžaduje ručnú kontrolu auditu")
    if tid and _require_ticket(tx, head)["submission"] != "accepted":
        if head["kind"] in ("accept", "record_external", "legacy_confirm"):
            raise _transition("Oprava prijatia vyžaduje prijatý tiket")
        # Starý nesúlad vyžaduje ručnú kontrolu aj pri slabom dôkaze,
        # ktorý by inak zapísal spor a obišiel samotné prehratie.
        _require_unbooked(tx, tid)
    replacement = data.get("replacement") or {}
    if not isinstance(replacement, dict):
        raise _invalid("replacement musí byť objekt")
    for k in ("op", "ticket", "account"):
        if k in replacement and replacement[k] != head.get(k):
            raise _conflict("replacement mení identitu cieľa", ticket=tid)
    if head["kind"] == "adjust" and replacement.get("review", head["_data"]["review"]) != head["_data"]["review"]:
        raise _conflict("Oprava úpravy musí zachovať pôvodnú kontrolu")
    merged = deepcopy(head["_data"])
    for k, v in replacement.items():
        if k in ("op", "ticket", "account", "evidence"):
            continue
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            m2 = dict(merged[k])
            m2.update(v)
            merged[k] = m2
        else:
            merged[k] = deepcopy(v)
    merged.pop("corrects_seq", None)
    merged.pop("replays_seq", None)
    for _derived in ("unverified", "reopen_pending", "reopen_reversed"):
        merged.pop(_derived, None)
    evidence = replacement.get("evidence") or data.get("evidence")
    if evidence is None:
        evidence = _dep_evidence(head)

    # závislé eventy: aktívne, rovnaký tiket/účet, po hlave, finančné druhy.
    # Pri head bez tiketu (cash/adjust) je reťazec len hlava.
    if tid:
        dependents = [e for e in events if e["_active"] and e["ticket"] == tid
                      and e["seq"] > head["seq"] and e["kind"] in _DEPENDENT_KINDS]
    else:
        dependents = []
    if _is_attestation(evidence) or any(not _dep_evidence(e) for e in dependents if e["kind"] != "submitted" and not e["_data"].get("unverified")):
        seq = tx.event("correction_disputed", {"target_seq": target_seq, "reason": data["reason"]},
                       op=op_id, ticket=tid, account=acct, evidence=evidence)
        tx.review("correction_disputed", seq, op=op_id, ticket=tid, account=acct)
        _reopen_operation(tx, op_id, seq, "reopened")
        _touch(tx, acct, tid, op_id)
        return {"seq": seq, "disputed": True}
    chain = [head] + dependents

    if head["kind"] in ("cash", "adjust", "credit"):
        # The correction proof belongs to the reversal. Only a separate receipt
        # inside replacement can change the movement's own reference.
        original = _dep_evidence(head) or {}
        evidence = replacement.get("evidence") or original or evidence
        ref = evidence.get("reference")
        if ref != original.get("reference") and _payment_existing(tx, acct, ref):
            raise _conflict("Referencia platby už existuje", ticket=tid)

    old_payments = {}
    for e in chain:
        r = tx.db.execute("SELECT * FROM payments WHERE event_seq=?",
                          (e["seq"],)).fetchone()
        if r:
            old_payments[e["seq"]] = dict(r)

    # fáza A: vlastný reverzný event pre KAŽDÝ článok, odzadu, s jeho vlastným
    # effective_us; payment projekcie článkov sa odstránia (obnoví replay).
    correct_seq = None
    for e in reversed(chain):
        s = _reversal_event(tx, e, data.get("reason"), data["evidence"] if e is head else None)
        if e["seq"] == head["seq"]:
            correct_seq = s
        tx.db.execute("DELETE FROM payments WHERE event_seq=?", (e["seq"],))
    # Oprava skoršej neistoty či pokusu nemení prijaté podmienky ani
    # vyrovnanie. Skutočná oprava dokladu a spory naďalej otvárajú operáciu.
    replay_accept = head["kind"] in ("unknown", "submitted") and any(
        _replay_kind(e) == "accept" and not e["_data"].get("incomplete") for e in dependents)
    if op_id and not replay_accept:
        _reopen_operation(tx, op_id, correct_seq, "reopened")
    # Obnov účinnú platbu spred zmeny verdiktu, aj pri oprave neskoršieho
    # článku, ktorého nový verdikt odkazuje na kredit pred začiatkom reťazca.
    for event in chain:
        original = event["_data"]
        if event["kind"] != "decision" or not original.get("reopen_reversed"):
            continue
        previous = original["reopens_seq"]
        if previous >= head["seq"]:
            continue  # tento kredit obnoví samotný replay
        credit = _event_by_seq(tx, previous)
        if credit["kind"] == "decision":
            ref, decision_seq = f"loss:{previous}", previous
        else:
            ref = (_dep_evidence(credit) or {}).get("reference")
            decision_seq = credit["_data"]["decision_seq"]
        if not ref:
            raise _transition("Pôvodný kredit nemá referenciu")
        tx.db.execute("INSERT INTO payments(account,reference,decision_seq,event_seq)"
                      " VALUES(?,?,?,?)", (acct, ref, decision_seq, previous))
    # #2: synchronizuj holds na SUM(entries.held) po reverzoch (ak tiket existuje)
    if tid:
        _sum_held = tx.db.execute(
            "SELECT COALESCE(SUM(held),0) s FROM entries WHERE ticket=?", (tid,)).fetchone()["s"]
        if _sum_held > 0:
            _set_hold(tx, tid, _sum_held)
        else:
            tx.db.execute("DELETE FROM holds WHERE ticket=?", (tid,))

    # fáza B: náhrada hlavy (plná, s dôkazom hlavy/novej evidence), potom
    # dependenty v pôvodnom poradí s ich VLASTNÝMI pôvodnými dôkazmi.
    replay_map = {}
    settled_basis = _settled_basis(tx, tid) if tid else False
    if head["kind"] == "legacy_confirm":
        result = _apply_legacy_replacement(tx, head, merged, evidence, replay_map)
    elif head["kind"] == "record_external":
        result = _apply_record_external_replacement(tx, head, merged, evidence,
                                                    replay_map)
    elif head["kind"] in ("cash", "adjust"):
        result = _replay_dependent(tx, head, evidence, head=True, merged=merged,
                                   replay_map=replay_map,
                                   old_payments=old_payments)
    else:
        result = _replay_dependent(tx, head, evidence, head=True, merged=merged,
                                   replay_map=replay_map,
                                   settled_basis=settled_basis,
                                   old_payments=old_payments)
    replayed = 0
    for dep in dependents:
        if head["kind"] == "submitted" and _replay_kind(dep) in ("unknown", "accept", "reject"):
            # Aj verdikt môže obsahovať kópiu opraveného údaja o pokuse.
            for key in ("submitted_us", "attempted_minor"):
                if key in replacement and key in dep["_data"]:
                    if dep["_data"][key] not in (head["_data"].get(key), replacement[key]):
                        raise _conflict("Doklad odporuje oprave pokusu", ticket=tid)
                    dep["_data"][key] = replacement[key]
        _replay_dependent(tx, dep, evidence, replay_map=replay_map,
                          settled_basis=settled_basis,
                          old_payments=old_payments)
        replayed += 1
    _touch(tx, acct, tid, op_id)
    return {"seq": result.get("seq"), "correct_seq": correct_seq,
            "target_seq": head["seq"], "kind": head["kind"],
            "replayed": replayed, "op": op_id, "ticket": tid, "account": acct}


def _apply_record_external_replacement(tx, head, merged, evidence, replay_map):
    """Accepted record_external sa opravuje flat accept replacementom (§5);
    kind eventu ostáva record_external."""
    tid = head["ticket"]
    ticket = _ticket_fresh(tx, tid)
    accept_fields = {}
    for src in (merged, merged.get("details") or {}, merged.get("accept") or {}):
        if isinstance(src, dict):
            for k in ("external_id", "accepted_minor", "accepted_odds",
                      "accepted_us", "submitted_us", "attempted_minor"):
                if src.get(k) is not None:
                    accept_fields[k] = src[k]
    r = _do_accept(tx, ticket, accept_fields, evidence,
                   event_kind="record_external", check_transition=False,
                   replay_hold=_replay_accept_hold(tx, head["seq"]),
                   extra_data={"corrects_seq": head["seq"]})
    replay_map[head["seq"]] = r["seq"]
    return r


_HANDLERS = {
    "submitted": _action_submitted,
    "unknown": _action_unknown,
    "accept": _action_accept,
    "reject": _action_reject,
    "not_submitted": _action_not_submitted,
    "record_external": _action_record_external,
    "decision": _action_decision,
    "credit": _action_credit,
    "correct": _action_correct,
    "legacy_confirm": _action_legacy_confirm,
    "legacy_exclude": _action_legacy_exclude,
}


def apply(tx, action: str, data: dict) -> dict:
    """Aplikuje jednu receipts akciu; vracia extra detail odpovede."""
    handler = _HANDLERS.get(action)
    if handler is None:
        raise _invalid(f"Neznáma akcia: {action}")
    return handler(tx, data or {})
