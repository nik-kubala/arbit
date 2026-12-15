"""Inspector-only identity evidence. No candidate is a publication proof.

Pravidlá sú parametre profilu párovania (`Rules`, vrstva `diagnostic` v surebet/match_profiles.py). Výsledky
závisia len od vstupu a pravidiel; cache čistých funkcií má každá sada pravidiel vlastnú (`_fns`), takže iný
profil nikdy nevytlačí ani neovplyvní výsledky iného."""
from __future__ import annotations

import math
import re
import threading
import unicodedata
from collections import Counter, OrderedDict, defaultdict
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timezone
from difflib import SequenceMatcher
from functools import lru_cache, partial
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
FNS_MAX = 4                    # naraz najviac toľko sád pravidiel s vlastnou cache (A, B a nedávne úpravy)


@dataclass(frozen=True, slots=True)
class Rules:
    """Diagnostické pravidlá profilu; predvolené = aktuálne pravidlá (10b6b7e) s opravami 6 FP dier."""
    containment_tiers: bool = True
    anchor_substitution: bool = True
    orientation_dominance: bool = True
    witness_veto: bool = False
    window_sec: int = WINDOW
    enhanced_normalization: bool = False
    adaptive_window: bool = False

    @classmethod
    def from_params(cls, params: dict) -> "Rules":
        defaults = {f.name: f.default for f in fields(cls)}
        return cls(**{f.name: params.get(f.name, defaults[f.name]) for f in fields(cls)})


DEFAULT_RULES = Rules()
_FNS: "OrderedDict[Rules, tuple]" = OrderedDict()
_FNS_LOCK = threading.Lock()


def _fns(rules: Rules) -> tuple:
    """(podobnosť mien, posúdenie páru) s vlastnou cache pre túto sadu pravidiel."""
    with _FNS_LOCK:
        fns = _FNS.get(rules)
        if fns is None:
            nq = lru_cache(maxsize=48_000)(partial(
                _name_quality, tiers=rules.containment_tiers, enhanced=rules.enhanced_normalization))
            fns = _FNS[rules] = nq, lru_cache(maxsize=24_000)(partial(_assessment, rules=rules, nq=nq))
            while len(_FNS) > FNS_MAX:
                _FNS.popitem(last=False)
        else:
            _FNS.move_to_end(rules)
        return fns

@lru_cache(maxsize=24_000)
def _words(text: str) -> tuple[str, ...]:
    plain = "".join(c for c in unicodedata.normalize("NFKD", text.casefold())
                    if not unicodedata.combining(c))
    return tuple(re.findall(r"[^\W_]+", plain))


def _name_quality(a: str, b: str, kind: str, *, tiers: bool = True, enhanced: bool = False,
                  ctx: frozenset[str] = frozenset(),
                  squad_a: identity.SquadClass | None = None,
                  squad_b: identity.SquadClass | None = None) -> int:
    if identity.exact_name(a) == identity.exact_name(b):
        return 100
    if kind == "league":
        if not enhanced:
            x, y = _words(a), _words(b)
            if not x or not y:
                return 0
            if x == y:
                return 98
            if sorted(x) == sorted(y):
                return 96
            common = set(x).intersection(y) - {w for w in x if len(w) < 4}
            if not common:
                return 0
            ratio = SequenceMatcher(None, " ".join(x), " ".join(y), autojunk=False).ratio()
            return min(91, int(100 * ratio)) if ratio >= .84 else 0
        ca, cb = matcher.canon_name(a), matcher.canon_name(b)
        if not ca or not cb:
            return 0
        if ca == cb:
            return 98
        ta, tb = set(ca.split()), set(cb.split())
        if ta & tb - {w for w in ta if len(w) < 4}:
            ratio = SequenceMatcher(None, ca, cb, autojunk=False).ratio()
            return min(91, int(100 * ratio)) if ratio >= .65 else 0
        return 0
    if enhanced:
        sc, _full, _near = matcher.lexical_pair_score(
            a, b, kind=kind, ctx=ctx, squad_a=squad_a, squad_b=squad_b)
        return sc
    if kind == "pair":
        return 0  # dvojica musí sedieť menom oboch osôb alebo overenou mapou
    # P1: Prísna kontrola súťažnej triedy, číslovaných tímov a RIVAL/CITY/GENERIC vet aj v default profile
    sa_cls = squad_a if squad_a is not None else identity.squad_class_from_text(a)
    sb_cls = squad_b if squad_b is not None else identity.squad_class_from_text(b)
    if not identity.squad_strict_compatible(sa_cls, sb_cls, kind=kind):
        return 0
    if kind == "team" and identity.team_suffix_marker(a) != identity.team_suffix_marker(b):
        return 0
    x, y = _words(a), _words(b)
    if not x or not y:
        return 0
    if x == y:
        return 98
    raw_x, raw_y = x, y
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
    # Oprava 6 FP dier (Man City vs Man United, Real Madrid vs Real Sociedad, PSG vs Paris FC)
    if common <= matcher._W1_GENERIC:
        return 0
    own_x = [w for w in x if w not in common]
    own_y = [w for w in y if w not in common]
    if own_x and own_y:
        rx = [matcher._gk(w) for w in own_x]
        ry = [matcher._gk(w) for w in own_y]
        if all(w in matcher._W1_RIVAL for w in rx) and all(w in matcher._W1_RIVAL for w in ry) and not (set(rx) & set(ry)):
            return 0
        if common <= (matcher._W1_CITY | ctx):
            if (any(w not in matcher._W1_CITY and w not in matcher._W1_GENERIC for w in own_x)
                    and any(w not in matcher._W1_CITY and w not in matcher._W1_GENERIC for w in own_y)):
                return 0
            if any(matcher._gk(w) in matcher._W1_RIVAL for w in own_x + own_y):
                return 0
    elif common <= matcher._W1_CITY and (own_x or own_y):
        short_raw = raw_x if len(x) <= len(y) else raw_y
        if any(w in CLUB_MARKS for w in short_raw):
            extra = own_x + own_y
            if any(w not in matcher._W1_CITY and w not in matcher._W1_GENERIC for w in extra) or any(
                    matcher._gk(w) in matcher._W1_RIVAL for w in extra):
                return 0
    ratio = SequenceMatcher(None, " ".join(x), " ".join(y), autojunk=False).ratio()
    if ratio >= .84:
        return min(91, int(100 * ratio))
    if not tiers or kind != "team":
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
    game: str | None = None

@dataclass(slots=True)
class Candidates:
    groups: list[tuple[tuple[str, ...], tuple[Pair, ...]]]
    counts: dict
    # na vysvetlenie rozdielov profilov: výsledok komponentu pre každý nacenený člen a hlavičky porovnania
    outcomes: dict[str, str] = field(default_factory=dict)
    headers: dict = field(default_factory=dict)
    # Priame hrany pre ručné posúdenie, nikdy nie vstup do merge()/výpočtu.
    alternatives: dict[str, dict[str, Pair | None]] = field(default_factory=dict)


def header_key(ev: Event) -> tuple:
    """Natívna hlavička bez cien/odkazov; zmena ľubovoľného tvrdenia zneplatní príležitosť."""
    refs = ev.refs
    refs_t = () if not refs else (tuple(refs.items()) if len(refs) == 1 else tuple(sorted(refs.items())))
    return (ev.id, ev.sport, ev.live, ev.start, ev.native_start, ev.start_real, ev.home, ev.away,
            ev.league, ev.competition_id, ev.squad, ev.score if ev.live else None, refs_t,
            ev.participant_ids, ev.identity_conflict, ev.identity_extra_refs, ev.identity_extra_headers)


def _participant(a, b, an: str, bn: str, kind: str, nq=None, *,
                 enhanced: bool = False, ctx: frozenset[str] = frozenset(),
                 squad_a: identity.SquadClass | None = None,
                 squad_b: identity.SquadClass | None = None) -> tuple[int, bool]:
    if a[0] == b[0] == "mapped":
        return (100, True) if a == b else (0, False)
    if a[0] == b[0] == "pair":
        if a == b:
            return 100, all(p[0] == "mapped" for p in a[1:])
        if not enhanced:
            return 0, False
        # Pri enhanced: ak obaja hráči v páre sú zamapovaní na iné kanonické ID, je to konflikt
        if all(p[0] == "mapped" for p in a[1:]) and all(p[0] == "mapped" for p in b[1:]):
            return 0, False
        return (nq or _fns(DEFAULT_RULES)[0])(an, bn, "pair", ctx=ctx, squad_a=squad_a, squad_b=squad_b), False
    return (nq or _fns(DEFAULT_RULES)[0])(an, bn, kind, ctx=ctx, squad_a=squad_a, squad_b=squad_b), False
def _evidence_key(sig):
    return None if sig is None else (sig.instance, sig.sides, sig.competition, sig.refs, sig.anchors)


def _abbreviated(name: str) -> bool:
    return len(_words(name)) < 2 or any(len(word) == 1 for word in _words(name))


def _assessment(a: Header, b: Header, *, witness_only: bool = False, rules: Rules = DEFAULT_RULES, nq=None) -> tuple | None:
    """Posúdenie dvoch hlavičiek; volaj cez `_fns(rules)[1]` (cache sady pravidiel)."""
    nq = nq or _fns(rules)[0]
    x, y = a.evidence, b.evidence
    if a.kind != b.kind or (a.countries and b.countries and not a.countries & b.countries):
        return None
    # P1: Rozdielne esportové tituly rovnakého tímu (Team Liquid CS2 vs Team Liquid LoL) sú rôzne zápasy.
    if a.game and b.game and a.game != b.game:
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
    sport = x.instance[0]
    max_possible_win = matcher.sport_window_sec(sport, strong_both=True, base_sec=rules.window_sec) if rules.adaptive_window else rules.window_sec
    if delta > max_possible_win:
        return None
    possible = []
    # Spoločná dôveryhodná kotva (napr. auditované sportradar ID) nahradí chýbajúcu zhodu mena jednej strany;
    # rozpor (iný zamapovaný účastník, dvojica) nenahradí nikdy. Skóre ostáva nízke: min(domáci, hostia) = 0.
    anchored = rules.anchor_substitution and bool(x.anchors & y.anchors)
    if rules.enhanced_normalization:
        tags_a = tuple(matcher.player_tag(s) or None for s in a.sides)
        tags_b = tuple(matcher.player_tag(s) or None for s in b.sides)
    else:
        tags_a, tags_b = tuple(map(matcher._tags, a.sides)), tuple(map(matcher._tags, b.sides))
    # Kontextové slová zdieľané oboma tímami v tom istom zápase (napr. Tel Aviv, Milano)
    ctx_words: frozenset[str] = frozenset()
    if a.kind == "team":
        ta0 = set(matcher.canonical_tokens(a.sides[0], "team"))
        ta1 = set(matcher.canonical_tokens(a.sides[1], "team"))
        tb0 = set(matcher.canonical_tokens(b.sides[0], "team"))
        tb1 = set(matcher.canonical_tokens(b.sides[1], "team"))
        ctx_words = frozenset((ta0 & ta1) | (tb0 & tb1))
    for rev in (False, True):
        if tags_a != (tags_b[::-1] if rev else tags_b):
            continue
        strength, raw_strength, mapped, classes = [], [], [], []
        youth_or_women = False
        for i in (0, 1):
            j = i ^ rev
            (left_s, lc), (right_s, rc) = x.sides[i], y.sides[j]
            lk, rk = lc.split("/"), rc.split("/")
            cls_l = identity.SquadClass(lk[0], lk[1], lk[2])
            cls_r = identity.SquadClass(rk[0], rk[1], rk[2])
            if cls_l.gender == "women" or cls_r.gender == "women" or cls_l.age != identity.UNKNOWN or cls_r.age != identity.UNKNOWN:
                youth_or_women = True
            # Oprava P1: prísna kompatibilita súťažnej triedy (Barcelona vs Barcelona B, Vítkovice vs Vítkovice B)
            if not identity.squad_strict_compatible(cls_l, cls_r, kind=a.kind):
                break
            value, verified = _participant(
                left_s, right_s, a.sides[i], b.sides[j], a.kind, nq,
                enhanced=rules.enhanced_normalization, ctx=ctx_words,
                squad_a=cls_l, squad_b=cls_r)
            if not value and (not anchored or "pair" in (left_s[0], right_s[0]) or left_s[0] == right_s[0] == "mapped"):
                break
            raw_strength.append(value)
            strength.append(min(value, 80) if a.kind == "person" and not verified
                            and (_abbreviated(a.sides[i]) or _abbreviated(b.sides[j])) else value)
            mapped.append(verified)
            classes.append(lk == rk and all(p != identity.UNKNOWN for p in lk))
        else:
            if any(strength):
                if rules.adaptive_window:
                    strong_both = min(raw_strength) >= 85
                    allowed_dt = matcher.sport_window_sec(
                        sport, strong_both=strong_both, youth_or_women=youth_or_women, base_sec=rules.window_sec)
                    if rev:
                        # Prehodené poradie strán akceptuj iba pri tesnom čase výkopu (zabráni zlučovaniu odviet)
                        allowed_dt = min(allowed_dt, rules.window_sec)
                    if delta > allowed_dt:
                        continue
                possible.append((rev, strength, mapped, classes))
    if not possible:
        return None
    if len(possible) != 1:
        if not rules.orientation_dominance:
            return ()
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
    elif a.league and b.league and nq(a.league, b.league, "league"):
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


def _index_keys(head: Header, window: int = WINDOW, *, enhanced: bool = False):
    sig = head.evidence
    # Každé prijaté porovnanie zdieľa presný token, kanonický/transliterovaný kľúč alebo identitu účastníka.
    words = {word for name in head.sides for word in _words(name)}
    keys = {("name", word) for word in words} | {("side", side) for side, _ in sig.sides} | sig.anchors
    if enhanced:
        for name in head.sides:
            for tok in matcher.canonical_tokens(name, head.kind):
                if len(tok) >= 2:
                    keys.add(("cn", tok))
                    if len(tok) >= 5:
                        keys.add(("tr", matcher.tr_fold(tok)))
                        keys.add(("tr1", matcher.tr1_fold(tok)))
                        keys.add(("pre5", tok[:5]))
    sport, live, start, _ = sig.instance
    slot = int(start // window)
    return keys, sport, live, slot

def candidates(sources, evidence, resolved, family, now: float, *, witnesses=(), incomplete=(),
               rules: Rules = DEFAULT_RULES) -> Candidates:
    """Jednoznačné úplné kohorty, nie tranzitívne zlučovanie ani výber prvého kandidáta."""
    # rejected = vetoed (člen s rozsudkom „iný zápas“) + blocked (iná nejednoznačná hlavička) + conflict
    counts = dict(comparisons=0, pairs=0, groups=0, ambiguous=0, rejected=0, vetoed=0, blocked=0, conflict=0,
                  truncated=False, registry_available=evidence.available)
    result = Candidates([], counts)
    if not evidence.available:
        return result
    assess = _fns(rules)[1]
    window = rules.window_sec
    events = [ev for source in sources for ev in source]
    multiplicity = Counter(ev.id for ev in events)
    verified = {mid: frozenset(gr.members) for gr in resolved.confirmed if gr.identity_proof for mid in gr.members}
    denied_members = {mid for dec in resolved.decisions if dec["outcome"] == "distinct" for mid in dec["members"]}
    blocked: dict = {}                      # uzol -> prvý dôvod blokovania (na vysvetlenie rozdielov profilov)

    def block(node, why):
        blocked.setdefault(node, why)

    review_edges = 0

    def remember(a, b, pair):
        nonlocal review_edges
        if a[1] or b[1] or a[0] in denied_members or b[0] in denied_members:
            return
        x, y = headers[a].evidence, headers[b].evidence
        if x.instance[1] or family[x.scope[0]] == family[y.scope[0]]:
            return
        if review_edges == MAX_COMPARISONS:
            if result.alternatives:
                result.alternatives.clear()   # čiastočnú množinu konkurentov nevydávaj za úplnú
                counts["review_truncated"] = True
            return
        review_edges += 1
        result.alternatives.setdefault(a[0], {})[b[0]] = pair
        result.alternatives.setdefault(b[0], {})[a[0]] = pair

    for mid in denied_members:
        block((mid, 0), "veto")
    vetoed = set(blocked)
    for mid, count in multiplicity.items():
        if count > 1:
            block((mid, 0), "duplicate")
    index, graph = defaultdict(list), defaultdict(dict)
    anchors, instances = defaultdict(set), defaultdict(set)
    headers, primary, observed = {}, {}, set()
    result.headers = headers
    for book, source, fx in incomplete:
        scope = book, source
        mid = f"{book}:{fx.id}"
        block((mid, 0), "incomplete")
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
                    block((ev.id, 0), "mirror")
                if (key, _evidence_key(sig)) in observed:
                    continue
                observed.add((key, _evidence_key(sig)))
                node = ev.id, len(observed)
                block(node, "witness")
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
                        block(node, "alternate_header")
                        yield node, shadow, None

    for mid, ev, sig in unique_headers():
        for anchor in identity.trusted_anchors(ev, evidence) if sig is None or ev.identity_extra_refs else sig.anchors:
            anchors[anchor].add(ev.id)
        if sig is None:
            block(mid, "no_signature")
            instances_for_event = identity.conflicting_instances(ev, evidence)
            for alt in instances_for_event:
                instances[alt].add(ev.id)
            sig = identity.fixture_evidence(ev, evidence, observed=True)
        if (sig is None or ev.identity_source[0] not in family or (not ev.live and sig.instance[2] <= now)):
            continue
        instances[sig.instance].add(ev.id)
        if ev.identity_extra_headers or ev.identity_extra_refs:
            block(mid, "alternate_header")
        kind = "pair" if sig.sides[0][0][0] == "pair" else (
            "person" if ev.sport in {"tennis", "tabletennis", "table-tennis", "badminton"} else "team")
        game = (ev.esport_game or identity.esport_game(ev.league or "")) if ev.sport == "esports" else None
        head = headers[mid] = Header((ev.home, ev.away), ev.league or "", kind, matcher._league_countries(ev.league),
                                     matcher._norm_score(ev.score) if ev.live else None, sig, game=game)
        if ev.live and head.score is None:
            block(mid, "live_no_score")      # LIVE hlavička bez skóre môže iba vylúčiť nejednoznačnosť
        index_win = matcher.sport_window_sec(ev.sport, strong_both=True, base_sec=window) if rules.adaptive_window else window
        keys, sport, live, slot = _index_keys(head, index_win, enhanced=rules.enhanced_normalization)
        nearby = {other for key in keys for pos in (slot - 1, slot, slot + 1)
                  for other in index.get((sport, live, pos, key), ())}
        for other in nearby:
            prev = headers[other]
            if abs(prev.evidence.instance[2] - sig.instance[2]) > index_win:
                continue
            if counts["comparisons"] >= MAX_COMPARISONS:
                counts["truncated"] = True
                return result                 # neúplný predvýber nevie vylúčiť konkurentov
            counts["comparisons"] += 1
            a, b = sorted((other, mid))
            match = assess(headers[a], headers[b], witness_only=live and (prev.score is None or head.score is None))
            if match == ():
                block(mid, f"ambiguous:{other[0]}")
                block(other, f"ambiguous:{mid[0]}")
                remember(mid, other, None)
            elif match is not None:
                graph[mid][other] = graph[other][mid] = Pair(a[0], b[0], *match)
                counts["pairs"] += 1
        for key in keys:
            index[sport, live, slot, key].append(mid)
    outcomes = result.outcomes

    def outcome(members, why):
        for mid, k in members:
            if not k:
                outcomes.setdefault(mid, why)
        if why.startswith(("ambiguous:", "blocked:ambiguous:")) or why == "conflict":
            for a in members:
                for b, pair in graph[a].items():
                    if a < b:
                        remember(a, b, pair)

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
        # witness_veto (pravidlá c5cc0ed): blokuje aj svedok.
        witness = set() if rules.witness_veto else {m for m in members if m[1] and m[0] not in primary}
        hit = sorted(m for m in members - witness if m in blocked)
        if hit:
            counts["rejected"] += 1
            counts["vetoed" if any(m in vetoed for m in members) else "blocked"] += 1
            outcome(members, f"blocked:{blocked[hit[0]]}")
            continue
        nodes = sorted(members)
        ids = tuple(mid for mid, k in nodes if not k)
        if len(ids) < 2 or verified.get(ids[0]) == set(ids):
            outcome(members, "verified_path" if len(ids) >= 2 else "single_price")
            continue                          # bez dvoch cien nie je príležitosť; overenú kohortu robí overená cesta
        if (len({family[headers[m].evidence.scope[0]] for m in members}) != len(members)
                or any(len(graph[m]) != len(members) - 1 for m in members)):
            counts["ambiguous"] += 1
            outcome(members, "ambiguous:incomplete_clique_or_family")
            continue
        mids = {mid for mid, _ in members}
        if (matcher._denied_members(sorted(mids), evidence.denied)
                or any(instances.get(headers[m].evidence.instance, frozenset()).difference(mids) for m in members)
                or any(anchors[anchor].difference(mids) for m in members for anchor in headers[m].evidence.anchors)):
            counts["rejected"] += 1
            counts["conflict"] += 1
            outcome(members, "conflict")
            continue
        base = nodes[0]
        reversed_from_base = {base[0]: False, **{n[0]: graph[base][n].orientation == "swapped" for n in nodes[1:]}}
        if any((graph[a][b].orientation == "swapped") != (reversed_from_base[a[0]] ^ reversed_from_base[b[0]])
               for a, b in combinations(nodes, 2)):
            counts["ambiguous"] += 1
            outcome(members, "ambiguous:orientation")
            continue
        pairs = tuple(graph[a][b] for a, b in combinations([n for n in nodes if not n[1]], 2))
        counts["groups"] += 1
        if len(result.groups) == MAX_GROUPS:
            counts["truncated"] = True        # už overené úplné kohorty sú nezávislé od ďalších
            outcome(members, "truncated")
        else:
            result.groups.append((ids, pairs))
            outcome(members, "group")
    return result


def merge(members: tuple[str, ...], pairs: tuple[Pair, ...], native: dict[str, Event]) -> Event:
    event = matcher._copy(native[members[0]], snapshot=True)
    matcher._promote(event, 0)
    event.identity_proof = None
    orientation = {p.b: p.orientation for p in pairs if p.a == members[0]}
    matcher._join_many(event, [(native[mid], orientation[mid]) for mid in members[1:]])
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
    out = []
    for book, source, fx in rows:
        refs = fx.refs
        refs_t = () if not refs else (tuple(refs.items()) if len(refs) == 1 else tuple(sorted(refs.items())))
        sr = repr(fx.extra.get("sportradar_ids")) if (book == "FortunaSK" and fx.extra) else None
        out.append((book, source, fx.id, fx.sport, fx.start, fx.home, fx.away, fx.competition,
                    fx.competition_id, fx.live, fx.score if fx.live else None, fx.squad,
                    refs_t, fx.participant_ids, fx.identity_conflict,
                    fx.identity_extra_refs, fx.identity_extra_headers, sr))
    return frozenset(out)


def stamp_index(rows_stamp) -> dict:
    """Pečiatka po natívnych zápasoch (`kniha:id`): príležitosť zneplatní zmena hlavičky jej členov, nie
    ľubovoľného iného zápasu v ponuke (nový zápas alebo výkop inde sa započíta v ďalšom behu)."""
    out: dict = {}
    for row in rows_stamp:
        key = f"{row[0]}:{row[2]}"
        prev = out.get(key)
        if prev is None:
            out[key] = row
        elif type(prev) is frozenset:
            out[key] = prev | frozenset((row,))
        elif prev != row:
            out[key] = frozenset((prev, row))
    return out


def same_members(old: dict, new: dict, members) -> bool:
    return all(m in old and old[m] == new.get(m) for m in members)


def witness_events(rows) -> tuple[list, list]:
    """(natívne udalosti svedkov, neúplné hlavičky) – nezávislé od profilu, porovnanie A/B ich zdieľa."""
    witnesses, incomplete = [], []
    for book, source, fx in rows:
        event = bridge.native_event(fx, book, source)
        if event is None:
            incomplete.append((book, source, fx))
        else:
            witnesses.append(event)
    return witnesses, incomplete


def _heads_match(sources, cached_heads: tuple, now: float) -> bool:
    if sum(len(b) for b in sources) != len(cached_heads):
        return False
    idx = 0
    for book in sources:
        for ev in book:
            hk, id_src, fut = cached_heads[idx]
            idx += 1
            ev_fut = ev.live or (ev.native_start > now if ev.native_start is not None
                                 else (ev.start is not None and ev.start.timestamp() > now))
            if ev_fut != fut or ev.identity_source != id_src:
                return False
            if (ev.id != hk[0] or ev.sport != hk[1] or ev.live != hk[2] or ev.start != hk[3]
                    or ev.native_start != hk[4] or ev.start_real != hk[5]
                    or ev.home != hk[6] or ev.away != hk[7] or ev.league != hk[8]
                    or ev.competition_id != hk[9] or ev.squad != hk[10]
                    or (ev.score if ev.live else None) != hk[11]
                    or ev.participant_ids != hk[13] or ev.identity_conflict != hk[14]
                    or ev.identity_extra_refs != hk[15] or ev.identity_extra_headers != hk[16]):
                return False
            refs = ev.refs
            hr = hk[12]
            if not refs:
                if hr:
                    return False
            elif not hr:
                return False
            elif len(refs) == 1:
                k, v = next(iter(refs.items()))
                if len(hr) != 1 or hr[0] != (k, v):
                    return False
            elif tuple(sorted(refs.items())) != hr:
                return False
    return True


class CandidateMemo:
    def __init__(self):
        self._last = {}

    def get(self, live, sources, evidence, resolved, family, now, rows, signature, *, rules: Rules = DEFAULT_RULES,
            natives=None):
        old = self._last.get(live)
        ev_rev = evidence.revision
        fam_t = proof = veto = None
        if old is not None and old[1] <= now < old[2]:
            p = old[0]
            if p[0] == ev_rev and p[5] == rules and p[4] == signature:
                fam_t = tuple(sorted(family.items()))
                if p[1] == fam_t:
                    proof = tuple(tuple(ev.members) for ev in resolved.confirmed if ev.identity_proof)
                    veto = tuple(tuple(d["members"]) for d in resolved.decisions if d["outcome"] == "distinct")
                    if p[2] == proof and p[3] == veto and _heads_match(sources, old[4], now):
                        return old[3]
        if fam_t is None:
            fam_t = tuple(sorted(family.items()))
        if proof is None:
            proof = tuple(tuple(ev.members) for ev in resolved.confirmed if ev.identity_proof)
            veto = tuple(tuple(d["members"]) for d in resolved.decisions if d["outcome"] == "distinct")
        heads = tuple(
            (header_key(ev), ev.identity_source,
             ev.live or (ev.native_start > now if ev.native_start is not None
                         else (ev.start is not None and ev.start.timestamp() > now)))
            for book in sources for ev in book
        )
        prefix = (ev_rev, fam_t, proof, veto, signature, rules)
        witnesses, incomplete = natives() if natives is not None else witness_events(rows)
        out = candidates(sources, evidence, resolved, family, now, witnesses=witnesses, incomplete=incomplete,
                         rules=rules)
        expires = min((start for _, _, fx in rows if not live
                       for start in chain((fx.start,), (h[1] for h in fx.identity_extra_headers))
                       if start is not None and start > now), default=math.inf)
        self._last[live] = (prefix, now, expires, out, heads)
        return out


def native_valid(sb, native, now, max_age, current, checked) -> bool:
    """Zopakuj iba kontrolu natívnych cien/strán, nikdy nevydávaj dôkaz identity."""
    if sb.identity_verified or sb.event.identity_proof is not None or sb.klass != "provisional":
        return False
    for leg in sb.legs:
        q = leg.quote
        # Čerstvosť len z aktuálneho zdroja nižšie (deadline, potvrdenie trhu, _decide); zamrznuté
        # q.expires/q.updated nesú lehotu zdroja z času exportu a výpočet trvá desiatky sekúnd.
        if (q is None or not q.ref or q.bookmaker != leg.bookmaker or q.price != leg.price
                or q.continuity is None or q.updated is None or not math.isfinite(q.updated)):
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
