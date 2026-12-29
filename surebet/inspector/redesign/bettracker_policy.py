"""Denný prehľad (Bratislava) + prospektívna exekučná politika.

Limitné polia policy sú EUR sumy (`execution_policy.validate`): `leg_limit` =
max. vklad jednej nohy, `stake` = celkový vklad operácie, `daily_cap` = denný
obrat. Policy sa číta fail-closed cez `...execution_policy.policy` — pri chybe
prospektívny krok blokuje. Kontrola beží pri alokácii a povoľovaní expozície, nikdy pri
historickom zázname, skutočných faktoch ani recovery. Smer sa porovnáva len
medzi nohami tej istej stávkovky (bookmaker) na prísne identickej udalosti:
opačné nohy v rámci jednej arbitráže sú normálne a nikdy neblokujú.
"""
from __future__ import annotations

import json
import math
import unicodedata
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from ...execution_policy import (
    evaluate_latency_cutoff,
    evaluate_pair_risk,
    policy as _policy_record,
)
from .bettracker_reports import TZ, boundaries, _local_date, _active_events, _verdict, report, verdict_metrics
from .bettracker_receipts import submitted_conflicts, submitted_floor
from .bettracker_store import BetError, _BOOK_ALIASES
from .bettracker_views import last_seq


def policy_active() -> bool:
    """Legacy buildy bez SUREBET_OWNER_STAKE_FILE policy nikdy neaktivujú (žiadny implicitný default)."""
    import os
    return bool(os.environ.get("SUREBET_OWNER_STAKE_FILE"))


def _load_policy(explicit=None) -> dict:
    """Vratné None = neaktívne (legacy bez owner súboru, explicit None z volajúceho v legacy režime).
    Explicitný dict (test/owner override) vždy aktívny. Chyba záznamu pri aktívnej policy = fail-closed 503."""
    if explicit is not None:
        if not isinstance(explicit, dict):
            raise BetError('policy_unavailable', 503, 'Exekučná politika nie je dostupná.')
        return dict(explicit)
    if not policy_active():
        return None
    try:
        p = _policy_record()
    except Exception:
        raise BetError('policy_unavailable', 503, 'Exekučná politika nie je dostupná.')
    if not isinstance(p, dict):
        raise BetError('policy_unavailable', 503, 'Exekučná politika nie je dostupná.')
    return p


def _eur_cents(value):
    """EUR číslo -> centy (2 dp, half-up); neplatné/bool/NaN -> None (fail-closed na vstupe)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        d = Decimal(str(value))
    except Exception:
        return None
    if not d.is_finite():
        return None
    return int((d * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def _minor_to_cents(minor, scale):
    """Minor v danej škále účtu -> EUR centy. scale=2 -> identita; iné škály presne cez Decimal."""
    try:
        s = int(scale)
    except Exception:
        return None
    if s == 2:
        return int(minor)
    return int((Decimal(int(minor)) * 100 / (Decimal(10) ** s)).quantize(Decimal('1'), rounding=ROUND_HALF_UP))




def _placed_and_turnover(db, now, exclude_op=0, *, ledger=None, exclude_op_from_counts=True):
    """Prijaté tikety dnes, EUR centy obratu dnes, posledné prijatie aj cez polnoc.
    Turnover = entries.turnover s effective dnes len na EUR účtoch (mena sa nikdy nemieša:
    ne-EUR účty policy strop nikdy neovplyvnia). Holds/rezervácie sa do turnover nikdy
    nepridávajú; `exclude_op` sa vždy vynechá zo spacingu (`last`), a z denného počtu/obratu
    len ak `exclude_op_from_counts=True` (pred rozdelením accepted vs remaining nôh)."""
    day_s, day_e = boundaries(now, "day")
    # Výkaz dodáva vlastnú historickú snímku. Pri povoľovaní musia prijatia aj
    # opravy vidieť rovnaký stav ako holds, aj keď sa hodiny od zápisu vrátili.
    if ledger is None:
        ledger = _active_events(db, last_seq(db))
    events, by_seq = ledger
    eur_scale = {r[0]: r[1] for r in db.execute("SELECT id, scale FROM accounts WHERE currency='EUR'")}
    cents, last = 0, None
    count_events = [
        ev for ev in events
        if not exclude_op or not exclude_op_from_counts or ev.get("op") != exclude_op
    ]
    for ev in count_events:
        accepted = _verdict(ev["kind"], ev["data"]) == "accepted"
        if accepted and (not exclude_op or ev.get("op") != exclude_op):
            last = ev["effective_us"] if last is None else max(last, ev["effective_us"])
        if not (day_s <= ev["effective_us"] < day_e):
            continue
        for en in by_seq.get(ev["seq"], []):
            if en["account"] in eur_scale and en["turnover"]:
                cents += _minor_to_cents(en["turnover"], eur_scale[en["account"]])
    return verdict_metrics(count_events, day_s, day_e)["accepted"], cents, last


def _active_other_holds(db, exclude_op=None):
    """Aktívne ne-legacy holdy iných otvorených operácií: (ticket_count, eur_cents).
    Zabraňuje súbežným operáciám obísť daily_limit alebo daily_cap pred prijatím
    tiketov; vlastná operácia (`exclude_op`) je vylúčená (jej zostávajúce nohy sú
    započítané cez `remaining_count`/`remaining_cents`)."""
    count, cents = 0, 0
    conflicts = None
    for tid, submission, amount, currency, scale in db.execute(
            """SELECT t.id, t.submission, COALESCE(h.amount,0), a.currency, a.scale
               FROM tickets t
               LEFT JOIN holds h ON t.id = h.ticket
               JOIN operations o ON o.id = t.op
               JOIN accounts a ON a.id = t.account
               WHERE o.id <> ? AND o.closed_us IS NULL
                 AND (h.amount > 0 OR t.submission='unknown')
                 AND (h.kind IS NULL OR h.kind <> 'legacy_unknown')""",
            (exclude_op or "",)):
        # Stará v2 uložila neskorý pokus bez pohybu. Doplň len deficit pri
        # povoľovaní; výkaz aj uvoľnenie naďalej pracujú so zaúčtovaným holdom.
        if submission == "unknown":
            if conflicts is None:
                conflicts = submitted_conflicts(db)
            amount = max(amount, submitted_floor(db, tid, conflicts))
        if not amount:
            continue
        count += 1
        if currency == "EUR":
            c = _minor_to_cents(amount, scale)
            if c is not None and c > 0:
                cents += c
    return count, cents


def _canon_book(name) -> str | None:
    """Kanonický kľúč stávkovky (zjednocuje aliasy ako 'FortunaSK'/'fortuna', 'NikéSK'/'NikeSK')."""
    if not isinstance(name, str) or not name.strip():
        return None
    norm = unicodedata.normalize("NFKD", name)
    alpha = "".join(c for c in norm.lower() if "a" <= c <= "z")
    if alpha in _BOOK_ALIASES:
        return _BOOK_ALIASES[alpha]
    if alpha in ("monacobet", "monacobetsk"):
        return "monacobet"
    return name.strip().lower()


def _outcome_dir(outcome) -> str:
    if not isinstance(outcome, str) or not outcome.strip():
        return "unknown"
    o = outcome.strip().lower()
    if o in ("12", "home_or_away", "away_or_home"):
        return "unknown"
    if o in ("1x", "home_or_draw", "draw_or_home"):
        return "home"
    if o in ("x2", "draw_or_away", "away_or_draw"):
        return "away"
    if o in ("1", "1w", "home") or o.startswith("home"):
        return "home"
    if o in ("2", "2w", "away") or o.startswith("away"):
        return "away"
    if o in ("x", "draw"):
        return "draw"
    return "unknown"


def direction(semantics, outcome=None):
    """Strana tímu. Dvojitá šanca 12 (home_or_away) nemá jednoznačný smer."""
    if not isinstance(semantics, dict):
        # fallback z outcome kódu (napr. '1W'/'1', '2W'/'2', 'home'/'away', '1X'/'X2')
        return _outcome_dir(outcome)
    fam = semantics.get("family")
    if fam in ("winner", "draw_no_bet", "handicap"):
        # outcome je rola výberu; semantics.side pri handicap nemení stranu (čiara != smer)
        d = _outcome_dir(outcome)
        if d != "unknown":
            return d
        side = semantics.get("side")
        if side in ("home", "away"):
            return side
        return "unknown"
    if fam == "double_chance" and isinstance(outcome, str):
        o = outcome.strip().lower()
        if o in ("1x", "home_or_draw", "draw_or_home"):
            return "home"
        if o in ("x2", "draw_or_away", "away_or_draw"):
            return "away"
        return "unknown"
    return "unknown"


def _norm_team(value) -> str | None:
    if not isinstance(value, str):
        return None
    s = value.strip().casefold()
    return s or None


def _is_swapped_orientation(a, b) -> bool:
    """True ak majú dve reprezentácie tej istej udalosti vymenené (home, away)."""
    ah, aa = _norm_team(a.get("home")), _norm_team(a.get("away"))
    bh, ba = _norm_team(b.get("home")), _norm_team(b.get("away"))
    return bool(ah and aa and bh and ba and ah != aa and ah == ba and aa == bh)


def _align_dir(d: str, swapped: bool) -> str:
    if not swapped:
        return d
    if d == "home":
        return "away"
    if d == "away":
        return "home"
    return d


def _same_event(a, b, *, old_leg=None) -> bool:
    """Link cez OR exaktných identifikátorov: event_id, canonical_id,
    (sport,home,away,start) vrátane vymeneného (home,away) poradia, alebo
    (bookmaker,fixture) per-leg zhoda (vrátane natívneho tiketu z record_external).
    Žiadne fuzzy/name-only linky."""
    if a.get("event_id") and b.get("event_id") and a["event_id"] == b["event_id"]:
        return True
    if a.get("canonical_id") and b.get("canonical_id") and a["canonical_id"] == b["canonical_id"]:
        return True
    ah, aa = _norm_team(a.get("home")), _norm_team(a.get("away"))
    bh, ba = _norm_team(b.get("home")), _norm_team(b.get("away"))
    if (a.get("sport") and b.get("sport") and a.get("sport") == b.get("sport")
            and ah and aa and bh and ba
            and a.get("start") is not None and a.get("start") == b.get("start")
            and ((ah, aa) == (bh, ba) or (ah, aa) == (ba, bh))):
        return True
    a_leg = list(a.get("legs")) if isinstance(a.get("legs"), list) else []
    if isinstance(old_leg, dict):
        a_leg.append(old_leg)
    b_leg = b.get("legs") if isinstance(b.get("legs"), list) else []
    a_fix = {(_canon_book(l.get("bookmaker")), l.get("fixture"))
             for l in a_leg if isinstance(l, dict) and l.get("fixture") and _canon_book(l.get("bookmaker"))}
    return any(isinstance(l, dict) and l.get("fixture")
               and (_canon_book(l.get("bookmaker")), l.get("fixture")) in a_fix
               for l in b_leg)


def _leg_direction(leg):
    if not isinstance(leg, dict):
        return "unknown"
    return direction(leg.get("semantics"), leg.get("outcome"))


def _in_hours(now, start_hm, end_hm):
    """Okno vrátane overnight (start>end, napr. 22:00-05:00). start==end nikdy (validate)."""
    hm = datetime.fromtimestamp(now / 1_000_000, TZ).strftime("%H:%M")
    if start_hm < end_hm:
        return start_hm <= hm < end_hm, hm
    return hm >= start_hm or hm < end_hm, hm


def _finite_nonneg(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _epoch_ts(value) -> float | None:
    if type(value) in (int, float) and math.isfinite(value) and value >= 1_000_000_000:
        return float(value)
    return None


def _row_latency_sec(row, now, *, ages=None, reaction_latency_sec=None, accepted_legs=None) -> float | None:
    """Post-revalidation confirmation age / reaction latency in seconds (remaining legs only).

    Strictly separates post-revalidation `confirmed_at` from passive catalog `updated`:
    - Passive `leg.updated` NEVER poisons a leg that has `confirmed_at`.
    - Unconfirmed passive-only rows (no `confirmed_at` and no explicit `reaction_latency_sec`)
      return `None` so they never trigger post-revalidation reaction-window alarms.
    """
    if _finite_nonneg(reaction_latency_sec):
        return float(reaction_latency_sec)
    if not isinstance(row, dict):
        return None
    candidates: list[float] = []
    for key in ("reaction_latency_sec", "confirmed_age_sec"):
        val = row.get(key)
        if _finite_nonneg(val):
            candidates.append(float(val))
    now_s = (float(now) / 1_000_000.0) if (type(now) in (int, float) and math.isfinite(now) and now > 0) else None
    accepted = set(row.get("accepted") or ()) if isinstance(row.get("accepted"), (list, tuple, set)) else set()
    if accepted_legs is not None:
        accepted |= {i for i in accepted_legs if isinstance(i, int) and not isinstance(i, bool)}

    ages_by_ord: dict[int, dict] = {}
    if isinstance(ages, dict) and isinstance(ages.get("legs"), list):
        for aleg in ages["legs"]:
            if not isinstance(aleg, dict):
                continue
            ord_idx = aleg.get("ordinal")
            if isinstance(ord_idx, int) and not isinstance(ord_idx, bool):
                ages_by_ord[ord_idx] = aleg
            elif now_s is not None:
                cat = _epoch_ts(aleg.get("confirmed_at"))
                if cat is not None:
                    candidates.append(max(0.0, now_s - cat))

    legs = row.get("legs") if isinstance(row.get("legs"), list) else []
    for i, leg in enumerate(legs):
        if i in accepted:
            continue
        aleg = ages_by_ord.get(i)
        cat = _epoch_ts(aleg.get("confirmed_at")) if isinstance(aleg, dict) else None
        if cat is None and isinstance(leg, dict):
            cat = _epoch_ts(leg.get("confirmed_at"))
            if cat is None and isinstance(leg.get("freshness"), dict):
                cat = _epoch_ts(leg["freshness"].get("confirmed_at"))
        if cat is not None and now_s is not None:
            candidates.append(max(0.0, now_s - cat))
    # Include any ages["legs"] ordinals not covered by row["legs"]
    for ord_idx, aleg in ages_by_ord.items():
        if ord_idx in accepted or 0 <= ord_idx < len(legs):
            continue
        cat = _epoch_ts(aleg.get("confirmed_at"))
        if cat is not None and now_s is not None:
            candidates.append(max(0.0, now_s - cat))
    return max(candidates) if candidates else None


def policy_check(db, row, now, stakes_cents=None, exclude_op=None, policy=None, accepted_legs=None,
                 *, ages=None, reaction_latency_sec=None):
    """(blocks, warnings) pre prospektívnu prípravu. Fail-closed cez _load_policy.
    stakes_cents: skutočné vklady per noha v EUR centoch (rovnaké poradie ako row['legs']);
    None = neznáme skutočné vklady -> len budget strop sa skontroluje cez volajúceho (tu block
    policy_stake_unknown, nikdy tichý priechod). Menové sumy sú vždy per (currency,scale)
    účtu — EUR centy sa počítajú len z EUR účtov, nič sa nesčítava cez meny."""
    p = _load_policy(policy)  # raises BetError(503) fail-closed; None = legacy neaktívne
    if p is None:
        return [], []
    blocks, warnings = [], []
    legs = row.get("legs") or []
    if p.get("two_only") is True and len(legs) != 2:
        blocks.append(dict(field="policy_two_only", required=2, remaining=len(legs)))
    leg_cap = _eur_cents(p.get("leg_limit"))
    total_cap = _eur_cents(p.get("stake"))
    if leg_cap is None or total_cap is None or leg_cap < 0 or total_cap < 0:
        blocks.append(dict(field="policy_invalid"))
        return blocks, warnings
    if not isinstance(stakes_cents, (list, tuple)) or len(stakes_cents) != len(legs) \
            or any(not isinstance(s, int) or isinstance(s, bool) or s < 0 for s in stakes_cents):
        blocks.append(dict(field="policy_stake_unknown"))
        return blocks, warnings
    if accepted_legs is not None:
        accepted_set = {
            i for i in accepted_legs
            if isinstance(i, int) and not isinstance(i, bool) and 0 <= i < len(legs)
        }
    elif exclude_op:
        accepted_set = {
            r[0] for r in db.execute(
                "SELECT ordinal FROM tickets WHERE op=? AND submission='accepted'", (exclude_op,))
            if isinstance(r[0], int) and not isinstance(r[0], bool) and 0 <= r[0] < len(legs)
        }
    else:
        accepted_set = set()
    remaining_indices = [i for i in range(len(legs)) if i not in accepted_set]
    remaining_count = len(remaining_indices)
    remaining_cents = sum(stakes_cents[i] for i in remaining_indices)
    if leg_cap > 0:
        for i in remaining_indices:
            s = stakes_cents[i]
            if s > leg_cap:
                blocks.append(dict(field="policy_leg_limit", required_cents=leg_cap, remaining_cents=s, leg=i))
    if total_cap > 0 and sum(stakes_cents) > total_cap:
        blocks.append(dict(field="policy_total_stake", required_cents=total_cap,
                           remaining_cents=sum(stakes_cents)))
    start_hm, end_hm = p.get("start"), p.get("end")
    if isinstance(start_hm, str) and isinstance(end_hm, str) and start_hm != end_hm:
        inside, hm = _in_hours(now, start_hm, end_hm)
        if not inside:
            blocks.append(dict(field="policy_hours", required=f"{start_hm}-{end_hm}", remaining=hm))
    placed, turnover_cents, last_any = _placed_and_turnover(
        db, now, exclude_op or 0, exclude_op_from_counts=not accepted_set)
    held_count, held_cents = _active_other_holds(db, exclude_op)
    daily_limit = p.get("daily_limit")
    if isinstance(daily_limit, bool) or (daily_limit is not None and (not isinstance(daily_limit, int) or daily_limit < 0)):
        blocks.append(dict(field="policy_invalid"))
    elif isinstance(daily_limit, int) and daily_limit > 0 \
            and placed + held_count + remaining_count > daily_limit:
        blocks.append(dict(field="policy_daily_limit", required=remaining_count,
                           remaining=max(0, daily_limit - placed - held_count)))
    spacing = p.get("spacing")
    if isinstance(spacing, int) and not isinstance(spacing, bool) and spacing > 0:
        if last_any is not None and now - last_any < spacing * 60 * 1_000_000:
            blocks.append(dict(field="policy_spacing", required=spacing,
                               remaining=(now - last_any) // 60_000_000))
    daily_cap = _eur_cents(p.get("daily_cap"))
    if daily_cap is None or daily_cap < 0:
        blocks.append(dict(field="policy_invalid"))
    elif daily_cap > 0 and turnover_cents + held_cents + remaining_cents > daily_cap:
        blocks.append(dict(field="policy_daily_cap", required_cents=daily_cap,
                           remaining_cents=turnover_cents + held_cents + remaining_cents,
                           turnover_cents=turnover_cents))
    # Smer: LEN nohy tej istej stávkovky (kanonicky) na prísne identickej udalosti.
    # Opačné strany v rámci jednej arbitráže (rôzne bookmakery) sa nikdy neporovnávajú.
    my_by_book = {}
    my_book_label = {}
    for leg in legs:
        if isinstance(leg, dict) and leg.get("bookmaker"):
            cb = _canon_book(leg["bookmaker"])
            if cb:
                my_by_book.setdefault(cb, set()).add(_leg_direction(leg))
                my_book_label.setdefault(cb, leg["bookmaker"])
    # Dve opačné nohy tej istej stávkovky v rámci jednej operácie = opačná expozícia.
    for cb, dirs in my_by_book.items():
        concrete = sorted(d for d in dirs if d in ("home", "away", "draw"))
        if len(concrete) > 1:
            blocks.append(dict(field="same_direction_opposite", bookmaker=my_book_label[cb],
                               required=concrete[0], remaining=concrete[1]))
    for snap_raw, native_raw, amount in db.execute(
            """SELECT o.snapshot,t.native,SUM(i.open_cost+i.held) FROM operations o
               JOIN tickets t ON t.op=o.id JOIN entries i ON i.ticket=t.id
               WHERE o.id<>? AND o.closed_us IS NULL GROUP BY t.id
               HAVING SUM(i.open_cost+i.held)>0""", (exclude_op or "",)):
        try:
            old = json.loads(snap_raw)
        except Exception:
            continue
        try:
            old_leg = json.loads(native_raw)
        except Exception:
            old_leg = {}
        if not _same_event(old, row, old_leg=old_leg if isinstance(old_leg, dict) else None):
            continue
        book = old_leg.get("bookmaker") if isinstance(old_leg, dict) else None
        cb = _canon_book(book)
        if not cb:
            continue
        if cb not in my_by_book:
            # Disjunktné booky na tom istom zápase: direction nemožno overiť (fixture identity
            # je per-bookmaker) — len warning, nikdy block (opposing legs v hedži sú normálne).
            warnings.append(dict(field="same_direction_disjoint_books", bookmaker=book))
            continue
        old_dir = direction(old_leg.get("semantics") if isinstance(old_leg, dict) else None,
                            old_leg.get("outcome") if isinstance(old_leg, dict) else None)
        if old_dir == "unknown" and isinstance(old.get("legs"), list):
            dirs = {_leg_direction(l) for l in old["legs"]
                    if isinstance(l, dict) and _canon_book(l.get("bookmaker")) == cb}
            old_dir = dirs.pop() if len(dirs) == 1 else "unknown"
        aligned_old = _align_dir(old_dir, _is_swapped_orientation(old, row))
        my_dirs = my_by_book[cb]
        opposing = [d for d in sorted(my_dirs)
                    if d in ("home", "away", "draw") and aligned_old in ("home", "away", "draw") and d != aligned_old]
        if opposing:
            blocks.append(dict(field="same_direction_opposite", bookmaker=book,
                               required=opposing[0], remaining=aligned_old))
        elif "unknown" in my_dirs or aligned_old == "unknown":
            warnings.append(dict(field="same_direction_unknown", bookmaker=book))
    books = [
        leg.get("bookmaker")
        for leg in legs
        if isinstance(leg, dict) and isinstance(leg.get("bookmaker"), str) and leg.get("bookmaker").strip()
    ]
    pair_blocks, pair_warnings = evaluate_pair_risk(books, p)
    blocks.extend(pair_blocks)
    warnings.extend(pair_warnings)
    age_sec = _row_latency_sec(row, now, ages=ages, reaction_latency_sec=reaction_latency_sec,
                               accepted_legs=accepted_set)
    warnings.extend(evaluate_latency_cutoff(age_sec, p))
    return blocks, warnings


def filter_variants(db, row, now, variants, account_cents, exclude_op=None, policy=None,
                    accepted_legs=None, *, ages=None, reaction_latency_sec=None):
    """Filtruje varianty alokácie podľa skutočných stakes_minor variantu (per účet -> EUR centy).
    account_cents: zoznam (currency, scale) per noha v poradí variant['stakes_minor'].
    Vracia (allowed, rejected_blocks, warnings). Legacy bez owner súboru = bez filtrácie."""
    p = _load_policy(policy)
    if p is None:
        return list(variants or []), [], []
    allowed, rejected, all_warnings = [], [], []
    seen_warnings: set[str] = set()
    for v in variants or []:
        stakes = v.get("stakes_minor") if isinstance(v, dict) else None
        cents = None
        if isinstance(stakes, (list, tuple)) and len(stakes) == len(account_cents):
            cents = []
            for minor, (cur, scale) in zip(stakes, account_cents):
                if cur != "EUR" or not isinstance(minor, int) or isinstance(minor, bool):
                    cents = None
                    break
                cents.append(_minor_to_cents(minor, scale))
        blocks, warns = policy_check(db, row, now, stakes_cents=cents,
                                     exclude_op=exclude_op, policy=p,
                                     accepted_legs=accepted_legs,
                                     ages=ages, reaction_latency_sec=reaction_latency_sec)
        for w in warns:
            wkey = json.dumps(w, sort_keys=True, ensure_ascii=False, default=str)
            if wkey not in seen_warnings:
                seen_warnings.add(wkey)
                all_warnings.append(w)
        if blocks:
            rejected.extend(blocks)
        else:
            allowed.append(v)
    return allowed, rejected, all_warnings


def _expected_today(db, now, day_s, day_e):
    """(expected_roi_pct_str|None, n) z approved plánov distinct EUR ops s accepted ticketom dnes.
    ROI = 100 * sum(worst_minor) / sum(total_minor) cez scenarios approved plánu (EUR minor)."""
    ops = [r[0] for r in db.execute(
        """SELECT DISTINCT t.op FROM tickets t JOIN accounts a ON a.id=t.account
           WHERE a.currency='EUR' AND t.submission='accepted' AND t.accepted_us>=? AND t.accepted_us<?""",
        (day_s, day_e))]
    worst = total = 0
    n = 0
    for op in ops:
        row = db.execute("SELECT approved_plan FROM operations WHERE id=?", (op,)).fetchone()
        if not row or row[0] is None:
            continue
        plan = db.execute("SELECT scenarios, allocation FROM plans WHERE op=? AND rev=?",
                          (op, row[0])).fetchone()
        if not plan:
            continue
        scen, alloc = json.loads(plan[0]), json.loads(plan[1])
        w, tot = scen.get("worst_minor"), alloc.get("total_minor")
        if not isinstance(w, int) or not isinstance(tot, int) or isinstance(w, bool) or isinstance(tot, bool) or tot <= 0:
            continue
        worst += w; total += tot; n += 1
    if not n or total <= 0:
        return None, 0
    roi = (Decimal(worst) * 100 / Decimal(total)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return format(roi, "f"), n


def daily_summary(db, filters=None, now=None):
    """LEN dnešný Bratislava deň. Akékoľvek filter polia okrem None sú invalid_request
    (žiadne arbitrary date/as_of_seq)."""
    filters = dict(filters or {})
    if filters:
        raise BetError("invalid_request", 400, "Denný prehľad je len za dnešok.")
    if now is None:
        raise BetError("invalid_request", 400, "Chýba čas.")
    day_s, day_e = boundaries(now, "day")
    d = _local_date(day_s)
    rep_filters = {"period": "day", "from": d.isoformat(), "to": (d + timedelta(days=1)).isoformat()}
    rep = report(db, rep_filters, now)
    pin = rep.get("as_of_seq", 0)
    # otvorená expozícia teraz (pin): entries súm cez aktívne udalosti <= pin
    events, by_seq = _active_events(db, pin)
    open_by_acc = {}
    for ev in events:
        for en in by_seq.get(ev["seq"], []):
            a = open_by_acc.setdefault(en["account"], [0, 0])
            a[0] += en["open_cost"]; a[1] += en["held"]
    # Použiť rovnakú množinu udalostí po korekciách ako pri otvorenom náklade.
    by_ticket = {}
    for entries in by_seq.values():
        for en in entries:
            if en["ticket"] and en["open_cost"]:
                key = en["account"], en["ticket"]
                by_ticket[key] = by_ticket.get(key, 0) + en["open_cost"]
    open_tickets = {}
    for (acc_id, _), oc in by_ticket.items():
        if oc > 0:
            amounts = open_tickets.setdefault(acc_id, [0, 0])
            amounts[0] += 1
            amounts[1] += oc
    accounts = []
    bucket = rep["buckets"][0]["accounts"] if rep.get("buckets") else []
    for row in bucket:
        oc, held = open_by_acc.get(row["account"], [0, 0])
        cnt, ostake = open_tickets.get(row["account"], [0, 0])
        accounts.append({**row,
                         "open_count": cnt, "open_stake_minor": ostake,
                         "active_exposure_minor": int(oc) + int(held),
                         "failed_count": row.get("rejected", 0),
                         "uncertain_count": row.get("unknown_count", 0),
                         "pnl_minor": row.get("pnl", 0), "turnover_minor": row.get("turnover", 0),
                         "settled_cost_minor": row.get("settled_cost", 0), "roi_pct": row.get("roi")})
    totals = []
    for t in rep.get("totals_by_currency", []):
        accs = [a for a in accounts if a["currency"] == t["currency"] and a["scale"] == t["scale"]]
        totals.append({**t,
                       "open_count": sum(a["open_count"] for a in accs),
                       "open_stake_minor": sum(a["open_stake_minor"] for a in accs),
                       "active_exposure_minor": sum(a["active_exposure_minor"] for a in accs),
                       "failed_count": t.get("rejected", 0),
                       "uncertain_count": t.get("unknown_count", 0),
                       "pnl_minor": t.get("pnl", 0), "turnover_minor": t.get("turnover", 0),
                       "settled_cost_minor": t.get("settled_cost", 0), "roi_pct": t.get("roi")})
    # Rovnaké verdikty a pin ako v dennom reporte.
    placed, turnover_cents, _ = _placed_and_turnover(db, now, ledger=(events, by_seq))
    p = _load_policy() or {}
    daily_limit = p.get("daily_limit") if isinstance(p.get("daily_limit"), int) and not isinstance(p.get("daily_limit"), bool) else None
    daily_cap_cents = _eur_cents(p.get("daily_cap"))
    control = db.execute("SELECT stopped FROM control").fetchone()
    # Neznámy smer: len tikety s aktuálnou expozíciou (open_cost+held > 0 podľa entries v pine),
    # direction z native tiketu, zálohou snapshot legs. Konzervatívne: chýbajúci smer = unknown.
    _exposed = {}
    for _entries in by_seq.values():
        for _en in _entries:
            if _en["ticket"]:
                _exposed[_en["ticket"]] = _exposed.get(_en["ticket"], 0) + _en["open_cost"] + _en["held"]
    _native_by_ticket = {}
    for _tid, _nat, _snap in db.execute(
            "SELECT t.id,t.native,o.snapshot FROM tickets t JOIN operations o ON o.id=t.op"):
        _native_by_ticket[_tid] = (_nat, _snap)
    unknown_dir = 0
    for _tid, _amt in _exposed.items():
        if _amt <= 0 or _tid not in _native_by_ticket:
            continue
        _nat_raw, _snap_raw = _native_by_ticket[_tid]
        try:
            _nat = json.loads(_nat_raw)
        except Exception:
            _nat = {}
        _d = direction(_nat.get("semantics") if isinstance(_nat, dict) else None,
                       _nat.get("outcome") if isinstance(_nat, dict) else None)
        if _d == "unknown":
            try:
                _snap = json.loads(_snap_raw)
            except Exception:
                _snap = {}
            _legs = _snap.get("legs") if isinstance(_snap, dict) else None
            if isinstance(_legs, list):
                _nat_cb = _canon_book(_nat.get("bookmaker") if isinstance(_nat, dict) else None)
                _dirs = {_leg_direction(_l) for _l in _legs if isinstance(_l, dict)
                         and _canon_book(_l.get("bookmaker")) == _nat_cb}
                _d = _dirs.pop() if len(_dirs) == 1 else "unknown"
        if _d == "unknown":
            unknown_dir += 1
    expected_roi_pct, expected_n = _expected_today(db, now, day_s, day_e)
    return {
        "timezone": "Europe/Bratislava", "date": d.isoformat(),
        "from_us": day_s, "to_us": day_e,
        "as_of_us": now, "as_of_seq": pin,
        "expected_roi_pct": expected_roi_pct, "expected_n": expected_n,
        "stopped": bool(control[0]) if control else False,
        "policy": p,
        "placed_vs_limit": {"count": placed, "limit": daily_limit,
                            "remaining": max(0, daily_limit - placed) if daily_limit else None,
                            "exceeded": bool(daily_limit and placed >= daily_limit),
                            "turnover_cents": turnover_cents,
                            "daily_cap_cents": daily_cap_cents},
        "totals_by_currency": totals, "accounts": accounts,
        "same_direction_unknown_count": unknown_dir,
        "last_seq": last_seq(db),
    }
