"""Zdieľaná validácia sesterských feedov (C9 — staleSister) a rodín upstream zdrojov.

Účel:
1. Detekcia situácie, keď zdokumentovaný sesterský feed (napr. Tipos ↔ Synottip na zdieľanom
   eTIPOS upstream feede) má novšie pozorovanie toho istého overeného zápasu/trhu/výsledku
   s nižším kurzom alebo pozastaveným trhom — signál na cielenú revalidáciu (`require_revalidation`),
   nikdy samostatný dôkaz neaktuálnosti ani tiché vyradenie zdravého zdroja.
2. Jednotná definícia upstream feed rodiny (`upstream_feed_family`) pre adaptívne učenie identít,
   aby sa kópie toho istého upstream zdroja nikdy nepočítali ako nezávislá koroborácia.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Mapping, Sequence

from .markets import leg_key as leg_market
from .models import Event, Leg, Quote


def valid_price(p) -> bool:
    return isinstance(p, (int, float)) and math.isfinite(p) and float(p) > 1.0
ACTION_REQUIRE_REVALIDATION = "require_revalidation"
ACTION_DIAGNOSTIC = "diagnostic"


@dataclass(frozen=True)
class SisterFeedRelation:
    """Konfigurácia evidenciou podloženého vzťahu dvoch sesterských stávkoviek."""
    book_a: str
    book_b: str
    feed_family: str
    min_lead_sec: float = 10.0
    max_sister_age_sec: float = 120.0
    price_ratio_threshold: float = 1.05
    min_prob_diff: float = 0.03
    action: str = ACTION_REQUIRE_REVALIDATION
    enabled: bool = True

    def partner_of(self, bookmaker: str) -> str | None:
        b = (bookmaker or "").strip().lower()
        if b == self.book_a.strip().lower():
            return self.book_b
        if b == self.book_b.strip().lower():
            return self.book_a
        return None

    def matches_pair(self, b1: str, b2: str) -> bool:
        x, y = (b1 or "").strip().lower(), (b2 or "").strip().lower()
        a, b = self.book_a.strip().lower(), self.book_b.strip().lower()
        return (x == a and y == b) or (x == b and y == a)


@dataclass(frozen=True)
class SisterCheckResult:
    """Výsledok kontroly jedného nohy voči sesterskému feedu."""
    triggered: bool
    bookmaker: str
    sister_bookmaker: str
    feed_family: str
    market: str
    outcome: str
    own_price: float
    sister_price: float | None
    own_confirmed_at: float
    sister_confirmed_at: float | None
    lead_sec: float | None
    sister_age_sec: float | None
    price_ratio: float | None
    prob_diff: float | None
    sister_suspended: bool
    action: str
    reason: str

    def to_dict(self) -> dict:
        return {
            "triggered": self.triggered,
            "bookmaker": self.bookmaker,
            "sister_bookmaker": self.sister_bookmaker,
            "feed_family": self.feed_family,
            "market": self.market,
            "outcome": self.outcome,
            "own_price": self.own_price,
            "sister_price": self.sister_price,
            "own_confirmed_at": self.own_confirmed_at,
            "sister_confirmed_at": self.sister_confirmed_at,
            "lead_sec": round(self.lead_sec, 3) if self.lead_sec is not None else None,
            "sister_age_sec": round(self.sister_age_sec, 3) if self.sister_age_sec is not None else None,
            "price_ratio": round(self.price_ratio, 4) if self.price_ratio is not None else None,
            "prob_diff": round(self.prob_diff, 4) if self.prob_diff is not None else None,
            "sister_suspended": self.sister_suspended,
            "action": self.action,
            "reason": self.reason,
        }


# Predvolený evidenciou podložený pár (C9): Tipos ↔ Synottip (zdieľaný eTIPOS upstream feed).
# Ďalšie páry možno pridať cez `relations` bez kopírovania logiky do adaptérov.
DEFAULT_RELATIONS: tuple[SisterFeedRelation, ...] = (
    SisterFeedRelation(
        book_a="Tipos",
        book_b="Synottip",
        feed_family="etipos_synottip",
        min_lead_sec=10.0,
        max_sister_age_sec=120.0,
        price_ratio_threshold=1.05,
        min_prob_diff=0.03,
        action=ACTION_REQUIRE_REVALIDATION,
        enabled=True,
    ),
)

# Kanonické stávkovkové rodiny (rovnaká firma/značka) — zjednotené s arbitrage.book_family
_SAME_COMPANY_FAMILY: dict[str, str] = {
    "tipsportcz": "tipsport",
    "tipsportsk": "tipsport",
    "tipsport": "tipsport",
    "chance": "tipsport",
    "fortunask": "fortuna",
    "fortunacz": "fortuna",
    "fortuna": "fortuna",
}


def upstream_feed_family(
    bookmaker: str,
    *,
    relations: Sequence[SisterFeedRelation] = DEFAULT_RELATIONS,
) -> str:
    """Identifikátor upstream feed rodiny pre detekciu ne-nezávislých zdrojov.

    Dve stávkovky v rovnakej `upstream_feed_family` (napr. Tipos a Synottip, alebo
    TipsportSK a TipsportCZ) sa nikdy nepočítajú ako dve nezávislé koroborácie
    pri automatickom učení identít.
    """
    b = (bookmaker or "").strip()
    low = b.lower()
    if low in _SAME_COMPANY_FAMILY:
        return _SAME_COMPANY_FAMILY[low]
    for rel in relations:
        if rel.enabled and rel.partner_of(b) is not None:
            return rel.feed_family
    return low


def are_same_upstream_family(
    book_a: str,
    book_b: str,
    *,
    relations: Sequence[SisterFeedRelation] = DEFAULT_RELATIONS,
) -> bool:
    return upstream_feed_family(book_a, relations=relations) == upstream_feed_family(
        book_b, relations=relations
    )


def _book_market_no_vig(
    event: Event,
    market: str,
    bookmaker_low: str,
) -> dict[str, float]:
    """De-vigované implicitné pravdepodobnosti pre danú stávkovku na rovnakom trhu."""
    outs = event.markets.get(market) or {}
    best: dict[str, float] = {}
    for outcome, quotes in outs.items():
        for q in quotes:
            if (q.bookmaker or "").strip().lower() == bookmaker_low and valid_price(q.price):
                best[outcome] = max(best.get(outcome, 0.0), float(q.price))
    if len(best) < 2:
        return {}
    inv_sum = sum(1.0 / p for p in best.values())
    if not math.isfinite(inv_sum) or inv_sum <= 0:
        return {}
    return {o: (1.0 / p) / inv_sum for o, p in best.items()}


def _best_sister_quote(
    event: Event,
    market: str,
    outcome: str,
    sister_low: str,
    *,
    suspended_observations: Mapping[tuple[str, str, str], float] | None = None,
) -> tuple[Quote | None, float | None, bool]:
    """Vráti (najnovší platný Quote sestry, čas pozastavenia ak známy, je_pozastavená).

    Chýbajúca, zastavená (stopped collector) alebo staršia sestra nikdy neblokuje zdravý zdroj.
    """
    outs = event.markets.get(market) or {}
    quotes = [
        q for q in outs.get(outcome, ())
        if (q.bookmaker or "").strip().lower() == sister_low
        and isinstance(q.updated, (int, float)) and math.isfinite(q.updated)
    ]
    susp_at = None
    if suspended_observations:
        for (b, m, o), ts in suspended_observations.items():
            if b.strip().lower() == sister_low and m == market and o == outcome:
                if isinstance(ts, (int, float)) and math.isfinite(ts):
                    susp_at = max(susp_at, float(ts)) if susp_at is not None else float(ts)
    if not quotes:
        return None, susp_at, susp_at is not None
    latest = max(quotes, key=lambda q: float(q.updated))
    if not valid_price(latest.price):
        return latest, float(latest.updated), True
    if susp_at is not None and susp_at > float(latest.updated):
        return latest, susp_at, True
    return latest, None, False


def check_sister_staleness(
    event: Event,
    legs: Sequence[Leg],
    market: str,
    *,
    now: float,
    relations: Sequence[SisterFeedRelation] = DEFAULT_RELATIONS,
    suspended_observations: Mapping[tuple[str, str, str], float] | None = None,
) -> list[SisterCheckResult]:
    """Skontroluje každú nohu voči evidenciou podloženým sesterským feedom (C9).

    Pravidlá:
    - Používa overený kontext rovnakého zápasu (`event`), kompatibilného trhu (`leg_market`)
      a zarovnaného výsledku (`leg.outcome`).
    - Chýbajúca, zastavená (napr. Tipos s ACCESS-STOP) alebo staršia sestra vráti
      `triggered=False` a nikdy neblokuje zdravý zdroj.
    - Spustí sa iba ak:
      1. sestra je novšia aspoň o `min_lead_sec` (predvolene 10 s),
      2. pozorovanie sestry nie je staršie než `max_sister_age_sec` (predvolene 120 s),
      3. sestra je pozastavená (`sister_suspended=True`) ALEBO
         `own_price / sister_price >= price_ratio_threshold` (1.05) A rozdiel pravdepodobnosti
         `>= min_prob_diff` (0.03).
    - Výsledok je signál na cielenú revalidáciu (`action="require_revalidation"`), nikdy
      samostatné tiché zahodenie.
    """
    if not isinstance(now, (int, float)) or not math.isfinite(now):
        return []
    results: list[SisterCheckResult] = []
    for leg in legs:
        q = leg.quote
        if q is None or not valid_price(leg.price):
            continue
        if not isinstance(q.updated, (int, float)) or not math.isfinite(q.updated):
            continue
        mkey = leg_market(market, leg.outcome)
        own_book = leg.bookmaker
        own_low = own_book.strip().lower()
        own_at = float(q.updated)
        own_price = float(leg.price)

        for rel in relations:
            if not rel.enabled:
                continue
            sister_name = rel.partner_of(own_book)
            if sister_name is None:
                continue
            sister_low = sister_name.strip().lower()
            sq, susp_at, is_susp = _best_sister_quote(
                event, mkey, leg.outcome, sister_low,
                suspended_observations=suspended_observations,
            )
            if sq is None and not is_susp:
                # Sestra chýba (napr. stopped/ACCESS-STOP/nie je v ponuke) -> neblokuj
                continue
            sis_at = susp_at if (is_susp and susp_at is not None) else (
                float(sq.updated) if sq is not None else None
            )
            if sis_at is None or not math.isfinite(sis_at):
                continue
            lead = sis_at - own_at
            sis_age = now - sis_at
            if sis_age < -5.0:
                # Budúci časový údaj (clock skew) -> nedôveryhodný signál, neblokuj
                continue
            if lead < rel.min_lead_sec or sis_age > rel.max_sister_age_sec:
                # Sestra je staršia, takmer rovnako stará alebo sama príliš stará -> neblokuj
                continue
            if is_susp:
                results.append(SisterCheckResult(
                    triggered=True,
                    bookmaker=own_book,
                    sister_bookmaker=sister_name,
                    feed_family=rel.feed_family,
                    market=mkey,
                    outcome=leg.outcome,
                    own_price=own_price,
                    sister_price=None,
                    own_confirmed_at=own_at,
                    sister_confirmed_at=sis_at,
                    lead_sec=lead,
                    sister_age_sec=max(0.0, sis_age),
                    price_ratio=None,
                    prob_diff=None,
                    sister_suspended=True,
                    action=rel.action,
                    reason="sister_suspended_newer",
                ))
                continue
            if sq is None or not valid_price(sq.price):
                continue
            sis_price = float(sq.price)
            ratio = own_price / sis_price
            # Porovnaj no-vig pravdepodobnosti ak má sestra aj vlastná stávkovka celý trh;
            # inak hrubý rozdiel implicitnej pravdepodobnosti (1/sis - 1/own).
            own_nv = _book_market_no_vig(event, mkey, own_low)
            sis_nv = _book_market_no_vig(event, mkey, sister_low)
            if leg.outcome in own_nv and leg.outcome in sis_nv:
                prob_diff = sis_nv[leg.outcome] - own_nv[leg.outcome]
            else:
                prob_diff = (1.0 / sis_price) - (1.0 / own_price)
            triggered = (ratio >= rel.price_ratio_threshold and prob_diff >= rel.min_prob_diff)
            if triggered:
                results.append(SisterCheckResult(
                    triggered=True,
                    bookmaker=own_book,
                    sister_bookmaker=sister_name,
                    feed_family=rel.feed_family,
                    market=mkey,
                    outcome=leg.outcome,
                    own_price=own_price,
                    sister_price=sis_price,
                    own_confirmed_at=own_at,
                    sister_confirmed_at=sis_at,
                    lead_sec=lead,
                    sister_age_sec=max(0.0, sis_age),
                    price_ratio=ratio,
                    prob_diff=prob_diff,
                    sister_suspended=False,
                    action=rel.action,
                    reason="sister_newer_lower_price",
                ))
    return results


def triggered_reasons(results: Iterable[SisterCheckResult]) -> tuple[str, ...]:
    """Unikátne dôvody spustených sesterských kontrol."""
    seen: list[str] = []
    for r in results:
        if r.triggered and r.reason not in seen:
            seen.append(r.reason)
    return tuple(seen)
