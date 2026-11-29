"""Inspector-only identity evidence. No candidate is a publication proof."""
from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from difflib import SequenceMatcher
from functools import lru_cache
from itertools import chain, combinations

from .. import identity, matcher
from ..arbitrage import leg_market
from ..ingestion import bridge
from ..markets import swapped_key, swapped_outcome
from ..models import Event

WINDOW = 300
MAX_COMPARISONS = 40_000
MAX_GROUPS = 2_000
CLUB_MARKS = frozenset({"fc", "fk", "afc", "cf", "sc", "sk", "ac", "hc"})


@lru_cache(maxsize=24_000)
def _words(text: str) -> tuple[str, ...]:
    plain = "".join(c for c in unicodedata.normalize("NFKD", text.casefold())
                    if not unicodedata.combining(c))
    return tuple(re.findall(r"[^\W_]+", plain))


@lru_cache(maxsize=48_000)
def _name_quality(a: str, b: str, kind: str) -> int:
    if identity.exact_name(a) == identity.exact_name(b):
        return 100
    if kind == "pair":
        return 0  # dvojica musí sedieť menom oboch osôb alebo overenou mapou
    x, y = _words(a), _words(b)
    if not x or not y:
        return 0
    if x == y:
        return 98
    if kind == "team":
        x = tuple(w for w in x if w not in CLUB_MARKS)
        y = tuple(w for w in y if w not in CLUB_MARKS)
    if not x or not y or {w for w in x if any(c.isdigit() for c in w)} != {
            w for w in y if any(c.isdigit() for c in w)}:
        return 0
    if sorted(x) == sorted(y):
        return 96
    if kind == "person":
        return 0  # rozdielne krstné mená/iniciály sa navzájom nepotvrdzujú
    common = set(x).intersection(y) - {w for w in x if len(w) < 4}
    if not common:
        return 0  # žiadny skrytý kandidát mimo predvýberu presných tokenov
    ratio = SequenceMatcher(None, " ".join(x), " ".join(y), autojunk=False).ratio()
    if ratio >= .84:
        return min(91, int(100 * ratio))
    # Slabšie, odstupňované dôkazy (iba tímy): skrátený/predĺžený zápis toho istého klubu („Marseille“ –
    # „Olympique Marseille“) aj spoločné výrazné slovo. Iná značka družstva (B, II, ženy, U19) nikdy.
    if kind != "team" or identity.squad_class_from_text(a) != identity.squad_class_from_text(b):
        return 0
    short, long = sorted((set(x), set(y)), key=len)
    if {w for w in short if len(w) >= 3} <= long:
        return 70
    return int(60 * ratio)


@dataclass(frozen=True, slots=True)
class Pair:
    a: str
    b: str
    score: int
    orientation: str
    home: int
    away: int
    kickoff_seconds: float
    support: tuple[str, ...]
    missing: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Header:
    sides: tuple[str, str]
    league: str
    kind: str
    countries: frozenset
    score: tuple | None
    evidence: identity.FixtureEvidence


@dataclass(slots=True)
class Candidates:
    groups: list[tuple[tuple[str, ...], tuple[Pair, ...]]]
    counts: dict


def header_key(ev: Event) -> tuple:
    """Natívna hlavička bez cien/odkazov; zmena ľubovoľného tvrdenia zneplatní príležitosť."""
    return (ev.id, ev.sport, ev.live, ev.start, ev.native_start, ev.start_real, ev.home, ev.away,
            ev.league, ev.competition_id, ev.squad, ev.score if ev.live else None, tuple(sorted(ev.refs.items())),
            ev.participant_ids, ev.identity_conflict, ev.identity_extra_refs, ev.identity_extra_headers)


def _participant(a, b, an: str, bn: str, kind: str) -> tuple[int, bool]:
    if a[0] == b[0] == "mapped":
        return (100, True) if a == b else (0, False)
    if a[0] == b[0] == "pair":
        if a == b:
            return 100, all(p[0] == "mapped" for p in a[1:])
        # Ani rovnaký text nesmie zakryť overený rozpor jednotlivých hráčov.
        return 0, False
    return _name_quality(an, bn, kind), False

def _evidence_key(sig):
    return None if sig is None else (sig.instance, sig.sides, sig.competition, sig.refs, sig.anchors)


def _abbreviated(name: str) -> bool:
    return len(_words(name)) < 2 or any(len(word) == 1 for word in _words(name))


@lru_cache(maxsize=24_000)
def _assessment(a: Header, b: Header, *, witness_only: bool = False) -> tuple | None:
    x, y = a.evidence, b.evidence
    if a.kind != b.kind or (a.countries and b.countries and not a.countries & b.countries):
        return None
    if x.competition and y.competition and x.competition != y.competition:
        return None
    refs = dict(x.refs)
    if any(refs.get(ns, rid) != rid for ns, rid in y.refs):
        return None
    left = {ref for ns, ref in x.anchors if ns == "external"}
    right = {ref for ns, ref in y.anchors if ns == "external"}
    if left and right and left != right:
        return None
    delta = abs(x.instance[2] - y.instance[2])
    if delta > WINDOW:
        return None
    possible = []
    # Spoločná dôveryhodná kotva (napr. auditované sportradar ID) nahradí chýbajúcu zhodu mena jednej strany;
    # rozpor (iný zamapovaný účastník, dvojica) nenahradí nikdy. Skóre ostáva nízke: min(domáci, hostia) = 0.
    anchored = bool(x.anchors & y.anchors)
    tags_a, tags_b = tuple(map(matcher._tags, a.sides)), tuple(map(matcher._tags, b.sides))
    for rev in (False, True):
        if tags_a != (tags_b[::-1] if rev else tags_b):
            continue
        strength, mapped, classes = [], [], []
        for i in (0, 1):
            j = i ^ rev
            (left, lc), (right, rc) = x.sides[i], y.sides[j]
            lk, rk = lc.split("/"), rc.split("/")
            if any(p != identity.UNKNOWN and q != identity.UNKNOWN and p != q for p, q in zip(lk, rk)):
                break
            value, verified = _participant(left, right, a.sides[i], b.sides[j], a.kind)
            if not value and (not anchored or "pair" in (left[0], right[0]) or left[0] == right[0] == "mapped"):
                break
            strength.append(min(value, 80) if a.kind == "person" and not verified
                            and (_abbreviated(a.sides[i]) or _abbreviated(b.sides[j])) else value)
            mapped.append(verified)
            classes.append(lk == rk and all(p != identity.UNKNOWN for p in lk))
        else:
            if any(strength):
                possible.append((rev, strength, mapped, classes))
    if not possible:
        return None
    if len(possible) != 1:
        # Slabé zhody oboch poradí (spoločné slovo) neprekryjú orientáciu, v ktorej je každá strana silnejšia
        # než ktorákoľvek strana opačného poradia; inak ostáva nejednoznačná.
        best, other = sorted(possible, key=lambda p: min(p[1]), reverse=True)
        if min(best[1]) <= max(other[1]):
            return ()                       # možný konkurent, ale nie jednoznačná orientácia
        possible = [best]
    rev, (home, away), mapped, classes = possible[0]
    if x.instance[1] and not witness_only and (a.score is None or b.score is None
                                               or a.score != (b.score[::-1] if rev else b.score)):
        return None
    support = ["Rovnaký šport a fáza; jednoznačné poradie účastníkov", "Doložené natívne ID a zdroje"]
    missing = []
    points = .64 * min(home, away) + 3
    for label, verified in zip(("Domáci", "Hostia"), mapped):
        (support if verified else missing).append(f"{label}: overená identita alebo alias")
        points += int(verified)
    if x.anchors & y.anchors:
        points += 5
        support.append("Spoločná overená externá referencia")
    else:
        missing.append("Spoločná overená externá referencia")
    if x.competition and x.competition == y.competition:
        points += 10
        support.append("Overená spoločná súťaž")
    elif a.league and b.league and _words(a.league) and _words(a.league) == _words(b.league):
        points += 8
        support.append("Zhodný názov súťaže (nie overená identita)")
        missing.append("Overená spoločná súťaž")
    elif a.league and b.league and _name_quality(a.league, b.league, "league"):
        points += 3
        support.append("Podobný názov súťaže")
        missing.append("Overená spoločná súťaž")
    else:
        missing.append("Spoločná identita súťaže")
    points += 12 if delta == 0 else 8 if delta <= 60 else 3
    if a.kind == "person" and min(home, away) <= 80:
        missing.append("Celé mená alebo overené ID hráčov (iniciály môžu patriť viacerým osobám)")
    support.append("Bez konkurenta v úplnom predvýbere dostupných hlavičiek")
    support.append("Zhodný presný čas výkopu" if delta == 0 else f"Odchýlka výkopu {delta:g} s")
    if all(classes):
        points += 3
        support.append("Zhodná súťažná trieda oboch účastníkov")
    else:
        missing.append("Úplná súťažná trieda oboch účastníkov")
    if x.instance[1] and not witness_only:
        support.append("Zhodné skóre LIVE v určenom poradí")
    return min(99, round(points)), "swapped" if rev else "same", home, away, delta, tuple(support), tuple(missing)


def _index_keys(head: Header):
    sig = head.evidence
    # Každé prijaté porovnanie zdieľa presný token alebo odvodenú identitu účastníka.
    words = {word for name in head.sides for word in _words(name)}
    keys = {("name", word) for word in words} | {("side", side) for side, _ in sig.sides} | sig.anchors
    sport, live, start, _ = sig.instance
    slot = int(start // WINDOW)
    return keys, sport, live, slot


def candidates(sources, evidence, resolved, family, now: float, *, witnesses=(), incomplete=()) -> Candidates:
    """Jednoznačné úplné kohorty, nie tranzitívne zlučovanie ani výber prvého kandidáta."""
    # rejected = vetoed (člen s rozsudkom „iný zápas“) + blocked (iná nejednoznačná hlavička) + conflict
    counts = dict(comparisons=0, pairs=0, groups=0, ambiguous=0, rejected=0, vetoed=0, blocked=0, conflict=0,
                  truncated=False, registry_available=evidence.available)
    result = Candidates([], counts)
    if not evidence.available:
        return result
    events = [ev for source in sources for ev in source]
    multiplicity = Counter(ev.id for ev in events)
    verified = {mid: frozenset(gr.members) for gr in resolved.confirmed if gr.identity_proof for mid in gr.members}
    denied_members = {mid for dec in resolved.decisions if dec["outcome"] == "distinct" for mid in dec["members"]}
    blocked = {(mid, 0) for mid in denied_members}
    vetoed = set(blocked)
    blocked.update((mid, 0) for mid, count in multiplicity.items() if count > 1)
    index, graph = defaultdict(list), defaultdict(dict)
    anchors, instances = defaultdict(set), defaultdict(set)
    headers, primary, observed = {}, {}, set()
    for book, source, fx in incomplete:
        scope = book, source
        mid = f"{book}:{fx.id}"
        blocked.add((mid, 0))
        for instance in identity.header_instances(scope, fx.live, fx.identity_extra_headers, evidence):
            instances[instance].add(mid)
        refs = chain(((fx.sport, ns, ref) for ns, ref in fx.refs.items()), fx.identity_extra_refs)
        if book == "FortunaSK" and isinstance(extra := fx.extra.get("sportradar_ids"), (tuple, list)):
            refs = chain(refs, ((fx.sport, "sportradar", ref) for ref in extra))
        for sport, ns, ref in refs:
            if sport:
                for anchor in identity.trusted_refs(scope, sport, ns, ref, evidence):
                    anchors[anchor].add(mid)

    def unique_headers():
        for ev, priced in chain(((ev, True) for ev in events), ((ev, False) for ev in witnesses)):
            sig = identity.fixture_evidence(ev, evidence)
            if priced and ev.id not in primary:
                primary[ev.id] = header_key(ev), sig
                yield (ev.id, 0), ev, sig
            else:
                main = primary.get(ev.id)
                key = header_key(ev)
                # Zrkadlo tej istej hlavičky a ekvivalentných dôkazov nie je ďalší zápas.
                if main and key == main[0] and _evidence_key(sig) == _evidence_key(main[1]):
                    continue
                if main:
                    blocked.add((ev.id, 0))
                if (key, _evidence_key(sig)) in observed:
                    continue
                observed.add((key, _evidence_key(sig)))
                node = ev.id, len(observed)
                blocked.add(node)
                yield node, ev, sig
            if ev.identity_extra_headers:
                for sport, start, home, away, league in ev.identity_extra_headers:
                    try:
                        alternate_start = datetime.fromtimestamp(start, timezone.utc)
                    except (ValueError, OSError, OverflowError):
                        continue
                    shadow = replace(ev, sport=sport, home=home, away=away, league=league,
                                     start=alternate_start, native_start=start,
                                     competition_id="", refs={}, participant_ids=None, squad=None,
                                     identity_conflict=False, identity_extra_refs=(), identity_extra_headers=())
                    key = header_key(shadow), shadow.identity_source
                    if key not in observed:
                        observed.add(key)
                        node = ev.id, len(observed)
                        blocked.add(node)
                        yield node, shadow, None

    for mid, ev, sig in unique_headers():
        for anchor in identity.trusted_anchors(ev, evidence) if sig is None or ev.identity_extra_refs else sig.anchors:
            anchors[anchor].add(ev.id)
        if sig is None:
            blocked.add(mid)
            instances_for_event = identity.conflicting_instances(ev, evidence)
            for alt in instances_for_event:
                instances[alt].add(ev.id)
            sig = identity.fixture_evidence(ev, evidence, observed=True)
        if (sig is None or ev.identity_source[0] not in family or (not ev.live and sig.instance[2] <= now)):
            continue
        instances[sig.instance].add(ev.id)
        if ev.identity_extra_headers or ev.identity_extra_refs:
            blocked.add(mid)
        kind = "pair" if sig.sides[0][0][0] == "pair" else (
            "person" if ev.sport in {"tennis", "tabletennis", "table-tennis", "badminton"} else "team")
        head = headers[mid] = Header((ev.home, ev.away), ev.league or "", kind, matcher._league_countries(ev.league),
                                     matcher._norm_score(ev.score) if ev.live else None, sig)
        if ev.live and head.score is None:
            blocked.add(mid)                 # LIVE hlavička bez skóre môže iba vylúčiť nejednoznačnosť
        keys, sport, live, slot = _index_keys(head)
        nearby = {other for key in keys for pos in (slot - 1, slot, slot + 1)
                  for other in index.get((sport, live, pos, key), ())}
        for other in nearby:
            prev = headers[other]
            if abs(prev.evidence.instance[2] - sig.instance[2]) > WINDOW:
                continue
            counts["comparisons"] += 1
            if counts["comparisons"] > MAX_COMPARISONS:
                counts["truncated"] = True
                return result                 # neúplný predvýber nevie vylúčiť konkurentov
            a, b = sorted((other, mid))
            match = _assessment(headers[a], headers[b], witness_only=live and (prev.score is None or head.score is None))
            if match == ():
                blocked.update((mid, other))
            elif match is not None:
                graph[mid][other] = graph[other][mid] = Pair(a[0], b[0], *match)
                counts["pairs"] += 1
        for key in keys:
            index[sport, live, slot, key].append(mid)
    seen = set()
    for first in sorted(graph):
        if first in seen:
            continue
        members = {first}
        stack = [first]
        while stack:
            for other in graph[stack.pop()]:
                if other not in members:
                    members.add(other)
                    stack.append(other)
        seen.update(members)
        # Hlavička bez exportovaných kurzov (iná rodina v úplnej klike) zápas iba potvrdzuje; ako konkurent
        # sa prejaví rodinou alebo neúplnou klikou nižšie. Blokovaný nacenený člen kohortu vždy zamietne.
        witness = {m for m in members if m[1] and m[0] not in primary}
        if any(m in blocked for m in members - witness):
            counts["rejected"] += 1
            counts["vetoed" if any(m in vetoed for m in members) else "blocked"] += 1
            continue
        nodes = sorted(members)
        ids = tuple(mid for mid, k in nodes if not k)
        if len(ids) < 2 or verified.get(ids[0]) == set(ids):
            continue                          # bez dvoch cien nie je príležitosť; overenú kohortu robí overená cesta
        if (len({family[headers[m].evidence.scope[0]] for m in members}) != len(members)
                or any(len(graph[m]) != len(members) - 1 for m in members)):
            counts["ambiguous"] += 1
            continue
        mids = {mid for mid, _ in members}
        if (matcher._denied_members(sorted(mids), evidence.denied)
                or any(instances.get(headers[m].evidence.instance, frozenset()).difference(mids) for m in members)
                or any(anchors[anchor].difference(mids) for m in members for anchor in headers[m].evidence.anchors)):
            counts["rejected"] += 1
            counts["conflict"] += 1
            continue
        base = nodes[0]
        reversed_from_base = {base[0]: False, **{n[0]: graph[base][n].orientation == "swapped" for n in nodes[1:]}}
        if any((graph[a][b].orientation == "swapped") != (reversed_from_base[a[0]] ^ reversed_from_base[b[0]])
               for a, b in combinations(nodes, 2)):
            counts["ambiguous"] += 1
            continue
        pairs = tuple(graph[a][b] for a, b in combinations([n for n in nodes if not n[1]], 2))
        counts["groups"] += 1
        if len(result.groups) == MAX_GROUPS:
            counts["truncated"] = True        # už overené úplné kohorty sú nezávislé od ďalších
        else:
            result.groups.append((ids, pairs))
    return result


def merge(members: tuple[str, ...], pairs: tuple[Pair, ...], native: dict[str, Event]) -> Event:
    event = matcher._copy(native[members[0]])
    matcher._promote(event, 0)
    event.identity_proof = None
    orientation = {p.b: p.orientation for p in pairs if p.a == members[0]}
    for mid in members[1:]:
        matcher._join(event, native[mid], orientation[mid])
    return event


def for_legs(pairs: tuple[Pair, ...], selected: set[str]) -> tuple[int, tuple[Pair, ...]] | None:
    checked = tuple(p for p in pairs if p.a in selected and p.b in selected)
    if len(selected) < 2 or len(checked) != len(selected) * (len(selected) - 1) // 2:
        return None
    return min(p.score for p in checked), checked


def witness_snapshot(snapshot, family):
    """Hlavičky všetkých dostupných autorít, aj keď ich ceny neprešli exportom."""
    out = {False: [], True: []}
    for book in sorted(family):
        for st in snapshot.streams(book):
            key = book, st.id
            if st.available and (snapshot.avail.get(key) is not None or len(snapshot.owners.get(key, ())) == 1):
                for fx in st.view.fixtures:
                    out[fx.live].append((book, st.id, fx))
    return out


def stamp(rows):
    """Zápas/identita, nie revízia ceny. Zahŕňa aj dôkazy z vyradených hlavičiek."""
    return frozenset((book, source, fx.id, fx.sport, fx.start, fx.home, fx.away, fx.competition,
                      fx.competition_id, fx.live, fx.score if fx.live else None, fx.squad,
                      tuple(sorted(fx.refs.items())), fx.participant_ids, fx.identity_conflict,
                      fx.identity_extra_refs, fx.identity_extra_headers,
                      repr(fx.extra.get("sportradar_ids")) if book == "FortunaSK" else None)
                     for book, source, fx in rows)


def stamp_index(rows_stamp) -> dict:
    """Pečiatka po natívnych zápasoch (`kniha:id`): príležitosť zneplatní zmena hlavičky jej členov, nie
    ľubovoľného iného zápasu v ponuke (nový zápas alebo výkop inde sa započíta v ďalšom behu)."""
    out = defaultdict(set)
    for row in rows_stamp:
        out[f"{row[0]}:{row[2]}"].add(row)
    return out


def same_members(old: dict, new: dict, members) -> bool:
    return all(m in old and old[m] == new.get(m) for m in members)


class CandidateMemo:
    def __init__(self):
        self._last = {}

    def get(self, live, sources, evidence, resolved, family, now, rows, signature):
        heads = tuple((header_key(ev), ev.identity_source, ev.live or (ev.start is not None and ev.start.timestamp() > now))
                      for book in sources for ev in book)
        proof = tuple(tuple(ev.members) for ev in resolved.confirmed if ev.identity_proof)
        veto = tuple(tuple(d["members"]) for d in resolved.decisions if d["outcome"] == "distinct")
        key = (evidence.revision, tuple(sorted(family.items())), heads, proof, veto, signature)
        old = self._last.get(live)
        if old is not None and old[0] == key and old[1] <= now < old[2]:
            return old[3]
        witnesses, incomplete = [], []
        for book, source, fx in rows:
            event = bridge.native_event(fx, book, source)
            if event is None:
                incomplete.append((book, source, fx))
            else:
                witnesses.append(event)
        out = candidates(sources, evidence, resolved, family, now, witnesses=witnesses, incomplete=incomplete)
        expires = min((start for _, _, fx in rows if not live
                       for start in chain((fx.start,), (h[1] for h in fx.identity_extra_headers))
                       if start is not None and start > now), default=math.inf)
        self._last[live] = (key, now, expires, out)
        return out


def native_valid(sb, native, now, max_age, current, checked) -> bool:
    """Zopakuj iba kontrolu natívnych cien/strán, nikdy nevydávaj dôkaz identity."""
    if sb.identity_verified or sb.event.identity_proof is not None or sb.klass != "provisional":
        return False
    for leg in sb.legs:
        q = leg.quote
        if (q is None or not q.ref or q.bookmaker != leg.bookmaker or q.price != leg.price
                or q.continuity is None or q.updated is None or not math.isfinite(q.updated)
                or (q.expires is not None and (not math.isfinite(q.expires) or now > q.expires))
                or (max_age is not None and now - q.updated > max_age)):
            return False
        raw = (q.trace or "").split("|")
        if len(raw) != 3 or not all(raw):
            return False
        src, market, selection = raw
        member = f"{q.bookmaker}:{q.ref}"
        ev = native.get(member)
        orientation = sb.event.orient.get(member)
        key, outcome = leg_market(sb.market, leg.outcome), leg.outcome
        if ev is None or orientation not in ("same", "swapped"):
            return False
        if orientation == "swapped":
            key, outcome = swapped_key(key), swapped_outcome(key, outcome)
        if not any(x is q for x in ev.markets.get(key, {}).get(outcome, ())):
            return False
        token = (member, src, market)
        if token not in checked:
            hit = current(q.bookmaker, src, q.ref, now, market_id=market)
            value = None
            if hit and len(hit) >= 3:
                fx, deadline, continuity = hit
                fixture_key = member, src, id(fx)
                cached = checked.get(fixture_key)
                if cached is None:
                    head = bridge.native_event(fx, q.bookmaker, src)
                    cached = checked[fixture_key] = (fx, head, {
                        m.id: (m, engine_key) for m, engine_key, why, _ in bridge._decide(fx, now) if not why
                    } if bridge._fixture_reason(fx, now) is None else {})
                _, head, markets = cached
                if (continuity is not None and (deadline is None or now <= deadline)
                        and head is not None and not head.identity_conflict and header_key(head) == header_key(ev)
                        and market in markets):
                    m, engine_key = markets[market]
                    value = m, engine_key, continuity, m.confirmed_at or fx.confirmed_at
            checked[token] = value
        row = checked[token]
        if row is None:
            return False
        m, engine_key, continuity, confirmed_at = row
        if (continuity != q.continuity or engine_key != key or not math.isfinite(confirmed_at)
                or (max_age is not None and now - confirmed_at > max_age)
                or not any(s.id == selection and s.role == outcome and s.offered and s.price == q.price
                           for s in m.selections)):
            return False
    return True
