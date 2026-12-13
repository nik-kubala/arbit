"""Matcher authority: jeden presný dôkaz Scanner × Inspector pre ručný BetTracker.

`checked_row` je URL-nezávislá časť kontroly z tools/prefill.checked_pick
(bez Playwrightu); `prove` navyše viaže Scanner-final riadok, pôvodné FIELDS
a knihu tiketov. Jediné uvoľnenie oproti bežnej príprave: cena už prijatých
nôh v kópií FIELDS (continuation), nikdy identita ani cena nepodaných nôh.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import stat
from decimal import Decimal, InvalidOperation, ROUND_FLOOR

FIELDS = ('bookmaker', 'source', 'fixture', 'market_id', 'selection_id', 'outcome', 'price',
          'event_name', 'market_name', 'selection_name', 'native_start', 'native_competition')
_SOURCES = ('prematch', 'prematch-cdp')
_TICKET_FIELDS = ("id", "op", "ordinal", "account", "plan_rev", "native", "planned_minor",
                  "planned_odds", "submission", "result", "prepare_id", "external_id",
                  "submitted_us", "accepted_us", "accepted_minor", "accepted_odds",
                  "decided_us", "version")
_NATIVE_TICKET = ("bookmaker", "outcome", "source", "fixture", "market_id", "selection_id", "trace")
_MAX_SCANNER_BYTES = 16 * 1024 * 1024


class BetproofError(ValueError):
    """Odmietnutie dôkazu; code/status zrkadlia redesign.bettracker_store.BetError."""

    def __init__(self, message, code="not_actionable", status=422):
        super().__init__(message)
        self.code, self.status, self.message = code, status, message


def _fail(message, code="not_actionable", status=422):
    raise BetproofError(message, code, status)


def _num(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _canon_odds(value) -> Decimal:
    if not isinstance(value, str) or not value:
        _fail("Kurz musí byť kanonický desatinný reťazec")
    try:
        dec = Decimal(value)
    except InvalidOperation:
        _fail("Kurz musí byť kanonický desatinný reťazec")
    if not dec.is_finite() or dec <= 1 or format(dec.normalize(), "f") != value:
        _fail("Kurz musí byť kanonický desatinný reťazec väčší než 1")
    return dec


def _us(seconds: float) -> int:
    return int((Decimal(str(seconds)) * 1_000_000).to_integral_value(rounding=ROUND_FLOOR))


def file_stat(path) -> tuple:
    """Stat momentka bez nasledovania symlinku: (dev, ino, size, mtime_ns)."""
    info = os.stat(path, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        _fail("Scanner stav musí byť regulárny súbor")
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def check_stat(path, expected) -> tuple:
    """Súbor sa od zachytenia dôkazu nesmie zmeniť."""
    actual = file_stat(path)
    if tuple(expected) != actual:
        _fail("Scanner súbor sa zmenil", "opportunity_changed", 409)
    return actual


def _check_selection(selection) -> dict:
    if not isinstance(selection, dict):
        _fail("Chýba výber")
    extra = set(selection) - {"key", "inspector_since", "legs", "scanner_first_seen",
                              "sequence", "snapshot", "sport", "canonical_market", "start"}
    if extra:
        _fail(f"Neznáme polia výberu: {sorted(extra)}")
    key, since, legs = selection.get("key"), selection.get("inspector_since"), selection.get("legs")
    if not isinstance(key, str) or not key or not _num(since) or since <= 0:
        _fail("Výber bez kľúča alebo epizódy Inspectora")
    if not isinstance(legs, list) or len(legs) < 2:
        _fail("Výber musí mať aspoň dve nohy")
    if len(legs) > 4:
        _fail("Výber má viac než štyri nohy")
    for leg in legs:
        if not isinstance(leg, (list, tuple)) or len(leg) != len(FIELDS):
            _fail("Noha výberu má nesprávny tvar FIELDS")
        book, source, fixture, mid, sid, outcome, price = leg[:7]
        strings = (book, source, fixture, mid, sid, outcome, leg[7], leg[8], leg[9])
        if not all(isinstance(v, str) and v for v in strings):
            _fail("Noha výberu má prázdne natívne pole")
        if source not in _SOURCES or not _num(price) or price <= 1:
            _fail("Noha výberu nie je overiteľná prematch cena")
        if not _num(leg[10]) or leg[10] <= 0 or not (leg[11] is None or isinstance(leg[11], str)):
            _fail("Noha výberu má nesprávny natívny začiatok")
    identities = {(l[0], l[1], l[2], l[3], l[4]) for l in legs}
    if len(identities) != len(legs):
        _fail("Výber má duplicitnú natívnu identitu nohy")
    return {"key": key, "inspector_since": float(since), "legs": [list(l) for l in legs]}


def _check_tickets(tickets, legs) -> list:
    if tickets == []:
        return []  # select/quote/reserve: select/quote/reserve ešte nemajú tikety
    if not isinstance(tickets, list) or len(tickets) != len(legs):
        _fail("Tikety nesedia počtom nôh")
    ordered = []
    for ticket in tickets:
        if not isinstance(ticket, dict) or any(k not in ticket for k in _TICKET_FIELDS):
            _fail("Tiket nemá úplné polia knihy")
        ordinal = ticket["ordinal"]
        if type(ordinal) is not int or not 0 <= ordinal < len(legs):
            _fail("Tiket má nesprávny ordinal")
        if type(ticket["planned_minor"]) is not int or ticket["planned_minor"] <= 0:
            _fail("Plánovaná suma tiketu musí byť kladné celé číslo")
        _canon_odds(ticket["planned_odds"])
        if Decimal(str(legs[ordinal][6])) != Decimal(ticket["planned_odds"]):
            _fail("Plánovaný kurz tiketu nesedí s výberom", "opportunity_changed", 409)
        native = ticket["native"]
        if not isinstance(native, dict) or any(k not in native for k in _NATIVE_TICKET):
            _fail("Tiket nemá úplnú natívnu identitu")
        f = legs[ordinal]
        expect = {"bookmaker": f[0], "outcome": f[5], "source": f[1], "fixture": f[2],
                  "market_id": f[3], "selection_id": f[4],
                  "trace": f"{f[1]}|{f[3]}|{f[4]}"}
        if any(native[k] != expect[k] for k in _NATIVE_TICKET):
            _fail("Natívna identita tiketu nesedí s výberom", "opportunity_changed", 409)
        ordered.append(ticket)
    ordered.sort(key=lambda t: t["ordinal"])
    if [t["ordinal"] for t in ordered] != list(range(len(legs))):
        _fail("Tikety nepokrývajú všetky nohy presne raz")
    return ordered


def _accepted_split(tickets, sequence, n_legs=None) -> tuple:
    """accepted/remaining podľa SKUTOČNÉHO sequence (nie vzostupných ordinalov).

    tickets môžu byť [] (pred reserve) — potom n_legs určuje rozsah a
    sequence, ak je daný, musí byť permutáciou 0..n_legs-1.
    accepted = prefix sequence tých tiketov so submission=='accepted',
    v poradí sequence (3+ nohy nemusia byť vzostupné)."""
    n = n_legs if n_legs is not None else len(tickets)
    if n <= 0:
        _fail("Chýba počet nôh pre rozdelenie prijatých")
    for t in tickets:
        if t["submission"] == "accepted":
            if (not isinstance(t["external_id"], str) or not t["external_id"]
                    or type(t["accepted_us"]) is not int or t["accepted_us"] <= 0
                    or t["accepted_minor"] != t["planned_minor"]
                    or t["accepted_odds"] != t["planned_odds"]):
                _fail("Prijatý tiket nemá presné doložené fakty podľa plánu",
                      "opportunity_changed", 409)
    if sequence is not None:
        if (not isinstance(sequence, list) or len(sequence) != n
                or any(type(v) is not int for v in sequence)
                or sorted(sequence) != list(range(n))):
            _fail("Poradie podania nie je permutácia nôh")
        order = list(sequence)
    else:
        # Bez sequence: vzostupné ordinaly sú implicitný plán (select/quote bez poradia).
        # Prefix kontrola potom vyžaduje vzostupné prijaté — pre 3+ s vlastným
        # poradím musí volajúci sequence dodať explicitne.
        order = list(range(n))
    by_ord = {t["ordinal"]: t["submission"] == "accepted" for t in tickets}
    accepted_count = sum(1 for v in by_ord.values() if v)
    accepted = order[:accepted_count]
    if any(not by_ord.get(o, False) for o in accepted) \
            or any(by_ord.get(o, False) for o in order[accepted_count:]):
        _fail("Prijaté tikety nie sú presným prefixom poradia", "opportunity_changed", 409)
    return accepted, order[accepted_count:]


def _leg_identity(d: dict) -> tuple:
    trace = d.get("trace") or f"{d.get('source')}|{d.get('market_id')}|{d.get('selection_id')}"
    return (d.get("bookmaker"), d.get("source"), d.get("fixture"), d.get("market_id"),
            d.get("selection_id"), d.get("outcome"), trace)


def _match_leg(by_identity, fields_leg, what):
    ident = (fields_leg[0], fields_leg[1], fields_leg[2], fields_leg[3], fields_leg[4],
             fields_leg[5], f"{fields_leg[1]}|{fields_leg[3]}|{fields_leg[4]}")
    leg = by_identity.get(ident)
    if leg is None:
        _fail(f"{what} nemá nohu {ident[:4]}", "opportunity_changed", 409)
    return leg


def _same_fields_except_price(fields_leg, leg: dict):
    pairs = ((0, "bookmaker"), (1, "source"), (2, "fixture"), (3, "market_id"),
             (4, "selection_id"), (5, "outcome"), (7, "event_name"), (8, "market_name"),
             (9, "selection_name"), (10, "native_start"), (11, "native_competition"))
    return all(fields_leg[i] == leg.get(k) for i, k in pairs)


def checked_row(request: dict, result: dict, now: float) -> dict:
    """Presné predikáty checked_pick bez URL/indexu (tie ostávajú v pomocníkovi).

    result = {**arb.revalidate_opportunity(key, force=True), "state": arb.state()}.
    Vracia {"row": riadok Inspectora, "deadline": sekundy, "proof": revalidácia}.
    """
    if not _num(now) or now <= 0:
        _fail("Nesprávny čas dôkazu")
    now = float(now)
    if not isinstance(request, dict) or not isinstance(result, dict):
        _fail("Chýba žiadosť alebo výsledok revalidácie")
    state, proof, key = result.get("state"), result.get("revalidation"), request.get("key")
    episode = request.get("episode")
    if not isinstance(state, dict) or not isinstance(proof, dict) or not isinstance(key, str) \
            or not _num(episode) or episode <= 0:
        _fail("Chýba stav alebo revalidácia")
    if result.get("ok") is not True or result.get("key") != key or proof.get("status") != "confirmed":
        _fail("Revalidácia nie je potvrdená")
    if proof.get("force_fresh") is not True or proof.get("guarantee_verified") is not True \
            or proof.get("quotes_fresh") is not True or proof.get("episode_since") != episode:
        _fail("Revalidácia nie je vynútene čerstvá pre túto epizódu")
    eligibility = state.get("eligibility")
    if state.get("running") is not True or not isinstance(eligibility, dict) \
            or eligibility.get("ok") is not True or state.get("error"):
        _fail("Inspector nebeží v akčnom stave")
    opps = [o for o in state.get("opportunities") or [] if isinstance(o, dict) and o.get("key") == key]
    if len(opps) != 1:
        _fail("Príležitosť nie je jednoznačne aktívna")
    row = opps[0]
    row_reval = row.get("revalidation") or {}
    if (row.get("state") != "active" or row.get("live") is not False or row.get("actionable") is not True
            or row.get("identity_verified") is not True or row.get("identity_provisional")
            or not row.get("revalidation") or row.get("pending_recheck")
            or row.get("settlement_status") != "compatible"
            or row_reval.get("status") != "confirmed"
            or row_reval.get("generation") != proof.get("generation")
            or type(proof.get("generation")) is not int
            or row.get("active_since") != episode):
        _fail("Riadok Inspectora nie je akčný pre túto epizódu")
    legs = row.get("legs")
    request_legs = request.get("legs")
    if not isinstance(legs, list) or not legs or not isinstance(request_legs, list):
        _fail("Riadok nemá nohy")
    if [[leg.get(k) for k in FIELDS] for leg in legs] != [list(l) for l in request_legs]:
        _fail("Nohy sa nezhodujú s výberom", "opportunity_changed", 409)
    allocation = row.get("allocation")
    if not isinstance(allocation, dict) or not allocation.get("valid") \
            or not allocation.get("guarantee_safe") or allocation.get("preliminary"):
        _fail("Alokácia Inspectora nie je garantovaná")

    def identities(items):
        return sorted(tuple(item[k] for k in ("bookmaker", "fixture", "market_id",
                                               "selection_id", "outcome", "price"))
                      for item in items)
    try:
        same = identities(legs) == identities(allocation.get("legs") or ())
    except (KeyError, TypeError):
        same = False
    if not same:
        _fail("Alokácia nesedí s nohami", "opportunity_changed", 409)
    terms = [request.get("until"), row.get("identity_valid_until"), row.get("actionable_until")]
    terms += [leg.get("native_start") for leg in legs]
    if not all(_num(v) for v in terms):
        _fail("Chýba platný termín niektorej nohy")
    deadline = min(float(v) for v in terms)
    state_now = state.get("now", 0)
    if not _num(state_now):
        _fail("Stav Inspectora nemá platný čas")
    if not math.isfinite(deadline) or deadline <= now or deadline <= float(state_now):
        _fail("Dôkaz už vypršal")
    for leg in legs:
        if leg.get("source") not in _SOURCES or not _num(leg.get("price")) or leg["price"] <= 1:
            _fail("Noha nie je overiteľná prematch cena")
    return {"row": row, "deadline": deadline, "proof": proof}


def _read_scanner(path, key, original_first_seen, now):
    """Premietnutý Scanner-final dôkaz z jedného deskriptora; vracia (row, stat, view_expires)."""
    from .redesign.current import snapshot
    from .redesign.snapshot_reader import project

    flags = os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        with open(path, "rb", opener=lambda name, mode: os.open(name, mode | flags)) as fh:
            before = os.fstat(fh.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size > _MAX_SCANNER_BYTES:
                _fail("Scanner stav nie je dostupný", "unavailable", 503)
            raw = fh.read(_MAX_SCANNER_BYTES + 1)
            after = os.fstat(fh.fileno())
    except BetproofError:
        raise
    except (OSError, ValueError, OverflowError):
        _fail("Scanner stav nie je dostupný", "unavailable", 503)
    stat_tuple = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
    if stat_tuple != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) \
            or len(raw) > _MAX_SCANNER_BYTES:
        _fail("Scanner súbor sa počas čítania zmenil", "opportunity_changed", 409)
    try:
        data = project(json.loads(raw))
    except (ValueError, OverflowError, RecursionError):
        data = None
    if data is None:
        _fail("Scanner stav nie je čitateľný", "unavailable", 503)
    view = snapshot(data, now)
    if view["source"] != "scanner.prematch" or view["state"] != "available" or view["expires_at"] <= now:
        _fail("Scanner nemá aktuálnu ponuku", "unavailable", 503)
    if sum(1 for r in data["surebets"] if r.get("key") == key) != 1:
        _fail("Kľúč nie je v Scanneri jednoznačný", "opportunity_changed", 409)
    matches = [r for r in view["opportunities"] if r.get("key") == key]
    if len(matches) != 1:
        _fail("Scanner nemá platný riadok pre kľúč", "opportunity_changed", 409)
    row = matches[0]
    first_seen = row.get("first_seen")
    if type(first_seen) not in (int, float) or isinstance(first_seen, bool) \
            or not 0 < first_seen <= view["as_of"] or row["expires_at"] <= now \
            or (original_first_seen is not None and first_seen != original_first_seen):
        _fail("Epizóda Scannera sa zmenila", "opportunity_changed", 409)
    return row, stat_tuple, float(view["expires_at"]), float(first_seen)


def _semantics_ok(sport, leg: dict, canonical):
    from ..ingestion.contract import Semantics
    from ..ingestion.semantics import engine_market

    def build(d):
        if not isinstance(d, dict):
            return None
        parts = tuple(build(p) for p in d.get("parts") or ())
        if any(p is None for p in parts):
            return None
        try:
            return Semantics(family=d["family"], way=d["way"], period=d.get("period", "match"),
                             scope=d.get("scope", "regulation"), unit=d.get("unit"),
                             line=d.get("line"), side=d.get("side"), parts=parts)
        except (KeyError, TypeError, ValueError):
            return None

    sem = build(leg.get("semantics"))
    if sem is None:
        return False
    try:
        engine, _why = engine_market(sport, sem)
    except Exception:
        return False
    return engine == canonical


def sequence_of(selection) -> list:
    seq = selection.get("sequence")
    return list(seq) if seq is not None else list(range(len(_check_selection(selection)["legs"])))


def prove(arb, scanner_state_path, selection: dict, tickets: list, now) -> dict:
    """Presný dvojzdrojový dôkaz. now je volateľné hodiny v sekundách.

    selection: {key, inspector_since, legs(FIELDS arrays), scanner_first_seen?,
    sequence?(ordinals v poradí podania), snapshot?(pôvodný schválený riadok)}.
    tickets: úplné polia knihy zoradené podľa ordinal; accepted iff submission.
    Koordinátor overí stat cez check_stat tesne pred zápisom.
    """
    if not callable(now):
        _fail("Čas dôkazu musí byť volateľné hodiny")
    now_s = float(now())
    if not math.isfinite(now_s) or now_s <= 0:
        _fail("Nesprávny čas dôkazu")
    sel = _check_selection(selection)
    legs = sel["legs"]
    ordered = _check_tickets(tickets, legs)
    accepted, remaining = _accepted_split(ordered, selection.get("sequence"), len(legs))
    snapshot_row = selection.get("snapshot")
    if accepted and not isinstance(snapshot_row, dict):
        _fail("Po prijatí chýba pôvodný schválený riadok")
    original_first_seen = selection.get("scanner_first_seen")
    if original_first_seen is not None and not _num(original_first_seen):
        _fail("Nesprávny scanner_first_seen")
    if original_first_seen is None and isinstance(snapshot_row, dict):
        original_first_seen = snapshot_row.get("first_seen")
    # Pomalá vynútená revalidácia Inspectora PRED čítaním Scannera (§3):
    # Scanner sa číta až po nej, s čerstvým now() a zachytený stat slúži ako guard.
    try:
        result = arb.revalidate_opportunity(sel["key"], force=True)
    except KeyError:
        _fail("Príležitosť nie je v Inspectore", "opportunity_changed", 409)
    state = arb.state()
    if not isinstance(result, dict) or not isinstance(state, dict):
        _fail("Inspector nie je dostupný", "unavailable", 503)
    now_s = float(now())
    if not math.isfinite(now_s) or now_s <= 0:
        _fail("Nesprávny čas dôkazu")
    now_us = _us(now_s)
    for tkn in ordered:
        if tkn["submission"] == "accepted" and tkn["accepted_us"] > now_us:
            _fail("Čas prijatia je v budúcnosti")
    srow, stat_tuple, view_expires, _fs = _read_scanner(
        scanner_state_path, sel["key"], original_first_seen, now_s)
    if srow.get("klass") != "confirmed" or srow.get("settlement") != "verified" \
            or srow.get("live") is not False:
        _fail("Scanner riadok nie je overený prematch")
    if srow.get("payout_basis") != "market_outcomes":
        _fail("Scanner nemá preukázaný výplatný základ market_outcomes")
    canonical = srow.get("canonical_market")
    if not isinstance(canonical, str) or not canonical.strip():
        _fail("Scanner riadok nemá kanonický trh")
    # Snapshot (ak existuje) musí byť tá istá epizóda a schválené FIELDS okrem ceny.
    if isinstance(snapshot_row, dict):
        if snapshot_row.get("key") != sel["key"] \
                or snapshot_row.get("canonical_market") != canonical:
            _fail("Pôvodný riadok nesedí s aktuálnym", "opportunity_changed", 409)
        from .redesign.current import _start_ts as _snap_start_ts
        snap_kickoff = _snap_start_ts(snapshot_row.get("start")) if snapshot_row.get("start") else None
        cur_kickoff = _snap_start_ts(srow.get("start"))
        # Founder-závislé polia (home/away/league/canonical_id) sa NEPOROVNÁVAJÚ:
        # Scanner a Inspector môžu legitímne zvoliť iného zakladateľa ver: epizódy
        # a mohol sa zmeniť kohortný 3. bookmaker. Viažu len šport, štart, trh a identity.
        if snapshot_row.get("sport") != srow.get("sport") \
                or (snap_kickoff is not None and cur_kickoff is not None
                    and abs(snap_kickoff - cur_kickoff) > 0.001):
            _fail("Pôvodný riadok nesedí s aktuálnym", "opportunity_changed", 409)
        snap_legs = snapshot_row.get("legs") or []
        snap_by = {}
        for sl in snap_legs:
            if isinstance(sl, dict):
                snap_by.setdefault(_leg_identity(sl), sl)
        snap_fields = snapshot_row.get("fields")
        for i, f in enumerate(legs):
            sl = _match_leg(snap_by, f, "Pôvodný riadok")
            if isinstance(snap_fields, list):
                # Schválený prove() riadok nesie pôvodné FIELDS; Scanner tvar ich nemá.
                if i >= len(snap_fields) or list(snap_fields[i]) != list(f):
                    _fail("Pôvodný riadok sa zmenil", "opportunity_changed", 409)
            elif sl.get("price") != f[6]:
                _fail("Pôvodný riadok sa zmenil", "opportunity_changed", 409)
    opps = [o for o in state.get("opportunities") or []
            if isinstance(o, dict) and o.get("key") == sel["key"]]
    if len(opps) != 1:
        _fail("Inspector nemá jednoznačný riadok")
    irow = opps[0]
    proof = result.get("revalidation") or {}
    # Efektívne FIELDS: prijaté ceny nahradí čerstvá cena Inspectora, nič iné.
    by_id = {}
    for leg in irow.get("legs") or []:
        if isinstance(leg, dict):
            by_id.setdefault(_leg_identity(leg), leg)
    if accepted:
        # Jediná cesta pre cenu prijatých: continuation_inputs nahradí len ju.
        plan = {"key": sel["key"], "inspector_since": sel["inspector_since"],
                "legs": legs, "sequence": sequence_of(selection), "canonical_market": canonical,
                "until": float(srow["expires_at"])}
        effective = continuation_inputs(plan, ordered, srow, irow, now_s)[0]["legs"]
    else:
        effective = [list(f) for f in legs]
    request = {"key": sel["key"], "episode": sel["inspector_since"],
               "until": float(srow["expires_at"]), "legs": effective}
    try:
        checked = checked_row(request, {**result, "state": state}, now_s)
    except KeyError:
        _fail("Príležitosť nie je v Inspectore", "opportunity_changed", 409)
    irow, proof = checked["row"], checked["proof"]
    if irow.get("klass") != "confirmed" or irow.get("settlement") != "verified":
        _fail("Inspector riadok nie je overený")
    _alloc_i = irow.get("allocation") or {}
    _alloc_p = proof.get("allocation") or {}
    if _alloc_i.get("payout_basis") != "market_outcomes" \
            or _alloc_p.get("payout_basis") != "market_outcomes":
        _fail("Inspector nemá preukázaný výplatný základ market_outcomes")
    event = irow.get("event") or {}
    if not isinstance(event.get("id"), str) or not event["id"].strip():
        _fail("Chýba identita udalosti pre limit expozície", "opportunity_changed", 409)
    sport = event.get("sport")
    if sport != srow.get("sport") or not isinstance(sport, str) or not sport:
        _fail("Šport sa nezhoduje medzi zdrojmi", "opportunity_changed", 409)
    if not _num(event.get("start")):
        _fail("Udalosť nemá platný začiatok v Inspectore", "opportunity_changed", 409)
    from .redesign.current import _start_ts
    kickoff_s = _start_ts(srow.get("start"))
    if kickoff_s is None or abs(kickoff_s - float(event["start"])) > 0.001:
        _fail("Začiatok zápasu sa nezhoduje medzi zdrojmi", "opportunity_changed", 409)
    equiv = irow.get("equivalence") or {}
    if equiv.get("verified") is not True or equiv.get("engine_key") != canonical \
            or irow.get("market") != canonical:
        _fail("Ekvivalencia trhov nie je potvrdená")
    legs_i = irow["legs"]
    sems = [l.get("semantics") for l in legs_i]
    if any(not isinstance(s, dict) for s in sems):
        _fail("Chýba sémantika trhovej nohy")
    derived_scope = sorted({f"{s['period']}/{s['scope']}" for s in sems})
    if equiv.get("period_scope") != derived_scope:
        _fail("Rozsah období trhov nie je jednotný")
    if any(not _semantics_ok(sport, l, canonical) for l in legs_i):
        _fail("Sémantika nohy nesedí s kanonickým trhom")
    # Scanner nohy: bijekcia podľa natívnej identity; nepodané ceny presne podľa plánu.
    s_legs = srow.get("legs") or []
    s_by = {}
    for leg in s_legs:
        if isinstance(leg, dict):
            s_by.setdefault(_leg_identity(leg), leg)
    if len(s_by) != len(legs):
        _fail("Scanner nohy nesedia počtom", "opportunity_changed", 409)
    last_accepted_s = None
    if accepted:
        last_accepted_s = max(ordered[o]["accepted_us"] for o in accepted) / 1_000_000
    for i, f in enumerate(legs):
        sleg = _match_leg(s_by, f, "Scanner")
        ileg = _match_leg(by_id, f, "Inspector")
        if sleg.get("trace") != f"{f[1]}|{f[3]}|{f[4]}" or not _num(sleg.get("expires")) \
                or sleg["expires"] <= now_s or not _num(sleg.get("updated")):
            _fail("Scanner noha nemá platnú natívnu exspiráciu")
        if i in accepted:
            continue
        if sleg.get("price") != f[6] or ileg.get("price") != f[6]:
            _fail("Cena nepodanej nohy sa zmenila", "opportunity_changed", 409)
        if last_accepted_s is not None and not float(sleg["updated"]) > last_accepted_s \
                and i in remaining:
            _fail("Scanner nepotvrdil zostávajúcu nohu po prijatí")
    # Čerstvosť podľa skutočných producentov (§3 + arb.py:665-670, revalidator):
    #  Inspector: revalidácia confirmed_at (+ quote_updated_at keď je skorší) —
    #             scan-time leg.updated sa NEPOUŽÍVA (revalidátor ho neprepisuje).
    #  Scanner: leg.updated v publish okne; pred first_seen bez obmedzenia (<20 %).
    #  Obaja po epizóde: potvrdenie ≥ episode_start-5s (arb tolerance).
    #  Po prijatí: zostávajúca confirmed_at (Inspector) a leg.updated (Scanner)
    #             striktne > last_accepted; quote_updated_at keď je skorší tiež.
    #  ≥20 % (§3 riadky 69/70/78, obe potvrdenia po VYbraní): každy leg.updated
    #             po začiatku PRÍSLUŠNEJ epizódy; Inspector navyše confirmed_at
    #             >= requested_at vynútenej kontroly (rovnosť povolená).
    from ..ingestion.freshness import PrematchFreshnessPolicy
    policy = PrematchFreshnessPolicy()
    clock_ahead = float(policy.clock_ahead_sec)
    proof_legs = {}
    for pl in proof.get("legs") or []:
        if isinstance(pl, dict):
            proof_legs.setdefault((pl.get("bookmaker"), pl.get("fixture_id") or pl.get("fixture"),
                                   pl.get("market_id"), pl.get("selection_id")), pl)
    profit_i = proof.get("confirmed_profit")
    profit_s = srow.get("profit")
    if not _num(profit_i) or not _num(profit_s):
        _fail("Chýba potvrdený výnos niektorého zdroja")
    if profit_i <= 0 or profit_s <= 0:
        _fail("Výnos niektorého zdroja nie je kladný")
    limit = float(policy.publish_age_limit(max(float(profit_i), float(profit_s))))
    high20 = max(float(profit_i), float(profit_s)) >= 20.0
    requested_at = proof.get("requested_at")
    if high20 and not _num(requested_at):
        _fail("Pri výnose ≥20 % chýba čas začiatku vynútenej kontroly")
    confirmed_legs = []
    for i, f in enumerate(legs):
        ileg = _match_leg(by_id, f, "Inspector")
        sleg = _match_leg(s_by, f, "Scanner")
        pl = proof_legs.get((f[0], f[2], f[3], f[4]))
        if pl is None or not _num(pl.get("confirmed_at")) or not _num(pl.get("price")) \
                or pl["price"] != ileg["price"]:
            _fail("Revalidácia nemá presnú nohu")
        confirmed_legs.append(pl)
        if i in accepted:
            continue
        cat = float(pl["confirmed_at"])
        s_upd = float(sleg["updated"])
        q_upd = pl.get("quote_updated_at")
        q_upd_f = float(q_upd) if _num(q_upd) else None
        # Inspector čerstvosť: confirmed_at v okne; quote_updated_at (keď prítomný a
        # skorší než cat) musí tiež byť v okne — rovnako ako arb.py:665-670.
        if cat > now_s + clock_ahead or now_s - cat > limit:
            _fail("Potvrdenie Inspectora je zastarané")
        if q_upd_f is not None and q_upd_f < cat \
                and (now_s - q_upd_f > limit or q_upd_f > now_s + clock_ahead):
            _fail("quote_updated_at Inspectora je zastarané")
        if cat < sel["inspector_since"] - clock_ahead:
            _fail("Potvrdenie Inspectora je pred epizódou")
        # Scanner čerstvosť: leg.updated v okne (pred first_seen je normálne, <20 %)
        if s_upd > now_s + clock_ahead or now_s - s_upd > limit:
            _fail("Potvrdenie Scannera je zastarané")
        if last_accepted_s is not None:
            if not cat > last_accepted_s or not s_upd > last_accepted_s:
                _fail("Niektorý zdroj nepotvrdil zostávajúcu nohu po prijatí")
            if q_upd_f is not None and q_upd_f < cat and not q_upd_f > last_accepted_s:
                _fail("Inspector nepotvrdil zostávajúcu nohu po prijatí")
        if high20:
            # §3: obe leg.updated po začiatku príslušnej epizódy (nie po requeste);
            # Inspector confirmed_at >= requested_at (rovnosť podľa revalidatora).
            if not cat >= float(requested_at):
                _fail("Pri výnose ≥20 % chýba potvrdenie Inspectora po začiatku kontroly")
            if not s_upd > float(srow["first_seen"]):
                _fail("Pri výnose ≥20 % chýba potvrdenie Scannera po detekcii")
            if not _num(ileg.get("updated")) or not float(ileg["updated"]) > sel["inspector_since"]:
                _fail("Pri výnose ≥20 % chýba Inspector leg.updated po epizóde")
    age_ends = []
    for i, f in enumerate(legs):
        if i in accepted:
            continue
        pl = confirmed_legs[i]
        age_ends += [float(pl["confirmed_at"]) + limit,
                     float(_match_leg(s_by, f, "Scanner")["updated"]) + limit]
        _q = pl.get("quote_updated_at")
        if _num(_q) and float(_q) < float(pl["confirmed_at"]):
            age_ends.append(float(_q) + limit)
    deadline_s = min(checked["deadline"], view_expires, kickoff_s,
                     float(srow["identity_valid_until"]), float(srow["expires_at"]),
                     *(float(_match_leg(s_by, f, "Scanner")["expires"]) for f in legs),
                     *age_ends)
    if not _num(srow.get("identity_valid_until")):
        _fail("Scanner riadok nemá platnosť identity")
    deadline_us = _us(deadline_s)
    if deadline_us <= now_us:
        _fail("Dôkaz už vypršal")
    # Finančný riadok v poradí Inspectora; žiadne URL/raw polia.
    out_legs = []
    for i, f in enumerate(legs):
        sleg = _match_leg(s_by, f, "Scanner")
        ileg = _match_leg(by_id, f, "Inspector")
        pl = confirmed_legs[i]
        price = f[6] if i in accepted else ileg["price"]
        out_legs.append({"bookmaker": f[0], "outcome": f[5], "price": price,
                         "stake": sleg.get("stake"), "updated": sleg.get("updated"),
                         "inspector_updated": ileg.get("updated"),
                         "confirmed_at": pl.get("confirmed_at"),
                         "quote_updated_at": pl.get("quote_updated_at"),
                         "quote_age_sec": pl.get("quote_age_sec"),
                         "status": pl.get("status"),
                         "name": ileg.get("event_name"),
                         "event_name": ileg.get("event_name"),
                         "market_name": ileg.get("market_name"),
                         "selection_name": ileg.get("selection_name"),
                         "native_start": ileg.get("native_start"),
                         "native_competition": ileg.get("native_competition"),
                         "type_id": ileg.get("type_id"),
                         "semantics": copy.deepcopy(ileg.get("semantics")),
                         "source": f[1], "fixture": f[2], "market_id": f[3],
                         "selection_id": f[4], "trace": f"{f[1]}|{f[3]}|{f[4]}",
                         "expires": sleg.get("expires")})
    # §4: kanonicky zoradená množina natívnych identít (bookmaker, source, fixture,
    # market_id, selection_id) + kanonický trh. Bez ceny, času, poradia, účtu a kľúča
    # epizódy (mutable key by rovnakú športovú príležitosť rozdelil).
    native_set = sorted({(f[0], f[1], f[2], f[3], f[4]) for f in legs})
    fingerprint = hashlib.sha256(json.dumps(
        {"canonical_market": canonical,
         "identities": [list(x) for x in native_set]}, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, allow_nan=False).encode()).hexdigest()
    sequence = list(selection.get("sequence")) if selection.get("sequence") is not None \
        else list(range(len(legs)))
    row = {"key": sel["key"], "first_seen": srow["first_seen"], "sport": sport,
           "league": srow.get("league"), "live": False, "home": srow.get("home"),
           "away": srow.get("away"), "start": srow.get("start"), "market": srow.get("market"),
           "canonical_market": canonical, "profit": srow.get("profit"),
           "klass": "confirmed", "settlement": "verified", "identity_verified": True,
           "identity_valid_until": min(float(srow["identity_valid_until"]),
                                        float(irow["identity_valid_until"])),
           "canonical_id": srow.get("canonical_id"), "event_id": event.get("id"), "legs": out_legs,
           "inspector_since": sel["inspector_since"],
           "fields": copy.deepcopy(legs), "deadline_us": deadline_us,
           "expires_at": deadline_us / 1_000_000, "generation": proof["generation"],
           "fingerprint": fingerprint, "accepted": list(accepted),
           "remaining": list(remaining), "sequence": sequence}
    digest = hashlib.sha256(json.dumps(
        {k: row[k] for k in ("key", "first_seen", "inspector_since", "canonical_market",
                             "sport", "start", "legs", "deadline_us", "generation",
                             "fingerprint", "accepted", "remaining", "sequence")},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False).encode()).hexdigest()
    ages = {"limit_sec": limit,
            "policy": {"publish_max_age_sec": float(policy.publish_max_age_sec),
                       "high_profit_publish_max_age_sec": float(policy.high_profit_publish_max_age_sec),
                       "high_profit_threshold_pct": float(policy.high_profit_threshold_pct),
                       "high_roi_review_threshold_pct": float(policy.high_roi_review_threshold_pct),
                       "publish_fresh_without_reval_sec": float(policy.publish_fresh_without_reval_sec),
                       "clock_ahead_sec": clock_ahead},
            "profit_inspector": float(profit_i), "profit_scanner": float(profit_s),
            "high20": bool(high20), "requested_at": requested_at,
            "episode_start": sel["inspector_since"], "first_seen": float(srow["first_seen"]),
            "last_accepted_s": last_accepted_s,
            "legs": [{"ordinal": i,
                      "confirmed_at": confirmed_legs[i].get("confirmed_at"),
                      "inspector_updated": out_legs[i]["inspector_updated"],
                      "scan_updated": out_legs[i]["inspector_updated"],
                      "scanner_updated": out_legs[i]["updated"],
                      "quote_updated_at": confirmed_legs[i].get("quote_updated_at")}
                     for i in range(len(legs))]}
    return {"row": row, "stat": stat_tuple, "digest": digest,
            "fingerprint": fingerprint, "generation": proof["generation"],
            "deadline_us": deadline_us, "accepted": list(accepted),
            "remaining": list(remaining), "sequence": sequence,
            "inspector_since": sel["inspector_since"], "first_seen": srow["first_seen"],
            "canonical_market": canonical, "ages": ages,
            "event_id": event.get("id"), "profit_inspector": float(profit_i),
            "profit_scanner": float(profit_s)}


def _proof_leg(inspector: dict, fields_leg) -> dict | None:
    """Revalidation leg z inspector['revalidation']['legs'] podľa natívnej identity."""
    reval = inspector.get("revalidation") or {}
    ident = (fields_leg[0], fields_leg[2], fields_leg[3], fields_leg[4])
    for pl in reval.get("legs") or []:
        if isinstance(pl, dict) and (pl.get("bookmaker"),
                                     pl.get("fixture_id") or pl.get("fixture"),
                                     pl.get("market_id"), pl.get("selection_id")) == ident:
            return pl
    return None


def continuation_inputs(plan: dict, tickets: list, scanner: dict, inspector: dict,
                        now: float) -> list:
    """Vstup pre checked_row po prijatí: v kópii pôvodných FIELDS nahradí len cenu
    prijatých nôh čerstvou cenou Inspectora. Vstupy nemení."""
    if not isinstance(plan, dict) or not isinstance(scanner, dict) \
            or not isinstance(inspector, dict) or not _num(now):
        _fail("Chýba plán alebo aktuálny riadok")
    sel = _check_selection({"key": plan.get("key"),
                            "inspector_since": plan.get("inspector_since") or plan.get("episode"),
                            "legs": plan.get("legs")})
    ordered = _check_tickets(tickets, sel["legs"])
    accepted, remaining = _accepted_split(ordered, plan.get("sequence"), len(sel["legs"]))
    if not accepted:
        _fail("Pokračovanie vyžaduje aspoň jedno prijatie")
    if scanner.get("key") != sel["key"] or inspector.get("key") != sel["key"]:
        _fail("Aktuálne riadky nesedia s plánom", "opportunity_changed", 409)
    canonical = plan.get("canonical_market")
    if canonical is not None and (scanner.get("canonical_market") != canonical
                                  or inspector.get("market") != canonical):
        _fail("Kanonický trh sa zmenil", "opportunity_changed", 409)
    s_by, i_by = {}, {}
    for leg in scanner.get("legs") or []:
        if isinstance(leg, dict):
            s_by.setdefault(_leg_identity(leg), leg)
    for leg in inspector.get("legs") or []:
        if isinstance(leg, dict):
            i_by.setdefault(_leg_identity(leg), leg)
    last_accepted_s = max(ordered[o]["accepted_us"] for o in accepted) / 1_000_000
    effective = [list(f) for f in sel["legs"]]
    for i, f in enumerate(sel["legs"]):
        ileg = _match_leg(i_by, f, "Inspector")
        sleg = _match_leg(s_by, f, "Scanner")
        if not _same_fields_except_price(f, ileg):
            _fail("Identita nohy sa zmenila", "opportunity_changed", 409)
        if not _num(ileg.get("price")) or ileg["price"] <= 1:
            _fail("Aktuálna cena Inspectora nie je platná")
        if i in accepted:
            effective[i][6] = ileg["price"]
            continue
        if ileg.get("price") != f[6] or sleg.get("price") != f[6]:
            _fail("Cena zostávajúcej nohy sa zmenila", "opportunity_changed", 409)
        if not _num(sleg.get("updated")) or float(sleg["updated"]) <= last_accepted_s:
            _fail("Scanner nepotvrdil zostávajúcu nohu po prijatí")
        # Inspector: revalidácia confirmed_at (scan-time updated revalidátor neprepisuje);
        # fallback quote_updated_at na view leg, keď revalidation legs chýbajú.
        _pl = _proof_leg(inspector, f)
        _cat = _pl.get("confirmed_at") if _pl else None
        _q = (_pl.get("quote_updated_at") if _pl else None) or ileg.get("quote_updated_at")
        if not _num(_cat):
            _fail("Inspector nepotvrdil zostávajúcu nohu po prijatí")
        if not float(_cat) > last_accepted_s:
            _fail("Inspector nepotvrdil zostávajúcu nohu po prijatí")
        if _num(_q) and float(_q) < float(_cat) and not float(_q) > last_accepted_s:
            _fail("Inspector nepotvrdil zostávajúcu nohu po prijatí")
    if _num(plan.get("until")):
        until = float(plan["until"])
    elif type(plan.get("deadline_us")) is int:
        until = plan["deadline_us"] / 1_000_000
    elif _num(plan.get("expires_at")):
        until = float(plan["expires_at"])
    else:
        _fail("Plán nemá platný termín")
    return [{"key": sel["key"], "episode": sel["inspector_since"], "until": until,
             "legs": effective, "accepted": list(accepted), "remaining": list(remaining)}]
