"""Trieda účastníka podľa zápisu (WP1.2 / plán 6.0): druh účastníka (tím / osoba / dvojica)
a súťažná trieda (pohlavie, veková skupina, rezerva) parsovaná vzormi z mena AJ zo súťaže.

Súťažná trieda je bezpečnostná brzda: „Slavia Praha U-21“ nesmie byť nikdy potvrdená ako
„Slavia Praha“. Tri nezávislé dimenzie, každá hodnota alebo UNKNOWN:

  gender   women / unknown
  age      u15…u23 / unknown
  reserve  b / reserves / youth / unknown

Zápisy z plánu: U-21/U21/Under 21/Sub-21/do 21, Jong, II/B/2, ženské slovníky
(W, Women, Ženy, Feminino, Femenino, Ladies, WFC, LFC, DFF), rezervy (Reserves,
Amateure, Castilla). Súťaž dopĺňa len dimenzie, ktoré meno nevie (88 zo 1 567
tímových zápasov v záznamoch má značku žien LEN v názve súťaže, plán M3).
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache

UNKNOWN = "unknown"

# vekové skupiny: U-21 / U21 / U 21 / Under 21 / Sub-21 / do 21 / (U21) / Belgicko 19
_AGE = re.compile(r"(?:^|\s)(?:u[\s-]*|under[\s-]*|sub[\s-]*|do[\s-]*)(1[5-9]|2[0-3])(?=$|[\s.)])", re.I)

_GENDER_WORDS = {"women", "woman", "zeny", "fem", "feminino", "femenino", "feminin",
                 "ladies", "wfc", "lfc", "dff", "frauen", "fraun", "damen", "damy", "dames", "female", "zednaci"}
# „w“ a „z“ len ako samostatné slovo na konci alebo v zátvorke: „Real Madrid W“, „(W)“;
# iniciály „K.W.“ a mená „Zenit“/„Zacatecoluca“ ženy nie sú
_B_WORDS = {"b", "c", "ii", "iii", "2", "jong", "amateure", "amateur", "amateurs", "castilla", "rezervy2"}
_RESERVE_WORDS = {"res", "reserves", "reserve", "rezerva", "rezervy", "rez"}
_YOUTH_WORDS = {"youth", "juniors", "dorost", "juniorka", "mladez", "mladsi", "jr",
                "junior", "academy", "acad"}   # „NaVi Junior“ / „EBL Academy“ = akadémia (R3, WP1.2);
# „Acad.“ = skrátená „Academy“ – ROVNAKÁ trieda (inak by „Sport Academy“ vs „Acad.“
# vyzeralo ako youth vs senior; kurátorský alias test 12. 11.)


@dataclass(frozen=True)
class SquadClass:
    """Súťažná trieda tímu: každý rozmer hodnota alebo UNKNOWN."""
    gender: str = UNKNOWN
    age: str = UNKNOWN
    reserve: str = UNKNOWN

    def known(self) -> bool:
        return self != SquadClass()

    def conflict(self, other: "SquadClass") -> bool:
        """Známy nesúlad ľubovoľnej dimenzie = veto (DISTINCT, WP1.2)."""
        return any(getattr(self, f) != UNKNOWN and getattr(other, f) != UNKNOWN
                   and getattr(self, f) != getattr(other, f) for f in ("gender", "age", "reserve"))

    def fill(self, other: "SquadClass") -> "SquadClass":
        """Známe dimenzie druhej strany, tam kde táto nevie nič (súťaž dopĺňa meno)."""
        return SquadClass(*(a if a != UNKNOWN else b for a, b in zip(
            (self.gender, self.age, self.reserve), (other.gender, other.age, other.reserve))))

    def __str__(self):
        return "/".join(getattr(self, f) for f in ("gender", "age", "reserve"))

    __repr__ = __str__


def _words(text: str) -> list[str]:
    # bez diakritiky: „ženy“ v súťaži Tipos/Fortuna („Čína / WCBA, ženy“) inak nikdy nezodpovedá „zeny“
    plain = unicodedata.normalize("NFKD", text.lower()).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", " ", plain).split()


@lru_cache(maxsize=100_000)
def squad_class_from_text(text: str) -> SquadClass:
    """Trieda z mena alebo názvu súťaže. „Slavia U-21“ -> age=u21; „Juventus ž.“ -> gender=women."""
    if not text:
        return SquadClass()
    gender = age = reserve = UNKNOWN
    m = _AGE.search(" " + text + " ") or _AGE.search(text)
    if m:
        age, reserve = f"u{m.group(1)}", "youth"
    words = set(_words(text))
    # „Chemik Police Ž“ má diakritiku; slová sú bez nej (z bez ž), preto aj prípona ž.:
    if words & _GENDER_WORDS or re.search(r"(?:^|\s)(?:[wzž]|ž)\.?(?:$|\s)|(?:\(\s*[wzž]\s*\))", text.lower()):
        gender = "women"
    elif words & _B_WORDS and age == UNKNOWN and not words & _RESERVE_WORDS \
            and (_words(text)[-1] in _B_WORDS or "jong" in words):
        reserve = "b"     # „Slavia B“, „Kolos 2“, „Jong Ajax“; „B 93“ ostáva tím bez značky
    elif words & _RESERVE_WORDS:
        reserve = "reserves"
    elif not m and words & _YOUTH_WORDS:
        reserve = "youth"
    return SquadClass(gender, age, reserve)


_PAIR_MARK = "/"


@lru_cache(maxsize=100_000)
def participant_kind(home: str, away: str, sport: str) -> str:
    """team / pair / person (druh účastníka podľa zápisu a športu); čistá funkcia -> cache."""
    if _PAIR_MARK in home or _PAIR_MARK in away:
        return "pair"
    # tenis/stolný tenis sú osoby: stačí jedna strana v tvare osoby („Willwerth B.“ vs
    # „De Carvalho Cardoso Alves M.“ – 4 slová), inak by sa iniciála „B.“ čítala ako B-tím
    if sport in ("tennis", "tabletennis", "badminton") and (_looks_person(home) or _looks_person(away)):
        return "person"
    return "team"


def _looks_person(name: str) -> bool:
    """„Zverev A.“ / „Pliskova Ka.“ / „S.W.Hsieh“: 1–3 slová, iniciála alebo bodka na konci.
    Tipos zapisuje osoby „Priezvisko, Krstné mená“ („Couto Loureiro, Joao Victor“)."""
    if name.count(",") == 1:
        return all(1 <= len(_words(p)) <= 3 for p in name.split(","))
    words = _words(name)
    n = len(words)
    while n > 1 and len(words[n - 1]) == 1:
        n -= 1
    if n < len(words):
        return n <= 3                  # „Fuentes Vasquez J.C.“: 1–3 slová priezviska + iniciály
    if not 1 <= len(words) <= 3:
        return False
    return any(w.endswith(".") or len(w) == 1 for w in words) or len(words[-1]) <= 2


def split_doubles(name: str) -> list[str]:
    """„Krawietz K./Puetz T.“ -> dvaja ľudia; prázdne časti vypadnú (WP1.3)."""
    return [p.strip() for p in name.split(_PAIR_MARK) if p.strip()]


_DIVISION_WORDS = {"deux", "trois", "quatre", "primera", "segunda", "tercera", "divizia"}

@lru_cache(maxsize=100_000)
def strip_division(text: str) -> str:
    """Nález 11: divízie súťaže („France Ligue 2“ vs „Ligue Deux“, „Druhá liga“) sa
    parsujú OSOBITE od triedy tímu – z názvu súťaže sa pred triedou odstránia, aby
    „2“/„Deux“ nikdy neurobilo rezervu B (Ligue 2 nie je B-tím)."""
    if not text:
        return ""
    words = re.split(r"(\s+)", text)
    out = []
    for w in words:
        plain = re.sub(r"[^a-z0-9]", "", w.lower())
        if plain and (plain in _DIVISION_WORDS or (plain.isdigit() and len(plain) <= 2)):
            continue
        out.append(w)
    return "".join(out).strip()


def participant_class(home: str, away: str, sport: str, league: str = "") -> tuple[str, SquadClass, SquadClass]:
    """(druh, trieda domácich, trieda hostí); súťaž dopĺňa len to, čo meno nevie.
    Divízie súťaže („Ligue 2“) sa pred triedou odstránia (nález 11)."""
    kind = participant_kind(home, away, sport)
    comp = squad_class_from_text(strip_division(league))
    if comp.reserve == "b":
        # „Serie B“ / „Serie C, skupina B“ / „3. Taliansko B“ je divízia, nie B-tím (živé dáta 23. 11.)
        comp = SquadClass(comp.gender, comp.age, UNKNOWN)
    return (kind, squad_class_from_text(home).fill(comp), squad_class_from_text(away).fill(comp))


def compat(left: SquadClass, right: SquadClass) -> str:
    """match/ambiguous/distinct pre jednu dimenzionálnu dvojicu tried (WP1.2):
    konflikt = distinct, jednoznacne známe a rovnaké = match, neznáme = ambiguous."""
    if left.conflict(right):
        return "distinct"
    if left == right or (left.known() and right.known()):
        return "match"
    return "ambiguous"


@lru_cache(maxsize=100_000)
def exact_name(name: str) -> str:
    """Zachová diakritiku, interpunkciu, poradie, číslovky aj značky tímu."""
    return " ".join(unicodedata.normalize("NFC", name).lower().split())


@dataclass(frozen=True, slots=True)
class FixtureEvidence:
    scope: tuple[str, str]
    instance: tuple
    sides: tuple
    competition: str | None
    refs: tuple
    anchors: frozenset
    records: tuple
    participant_ids: tuple[str | None, str | None] | None = None

    @property
    def contexts(self) -> frozenset:
        def mapped(side):
            return side[0] == "mapped" or (side[0] == "pair" and all(p[0] == "mapped" for p in side[1:]))

        if self.competition is None or not all(mapped(side) for side, _ in self.sides):
            return self.anchors
        return self.anchors | {("competition", self.competition)}


_AUDITED_SPORTRADAR = {("FortunaSK", "prematch"), ("FortunaSK", "browser-prematch"), ("FortunaSK", "browser-live"),
                      ("Tipos", "prematch"), ("Tipos", "live")}
# Fortuna natívny PREMATCH je overený živým zberom 23. 11. 2026 (docs/matching-learning-validation.md §2:
# 201/201 spoločných sportradar ID malo rovnaký šport aj presný začiatok). Natívny LIVE sa nepridáva –
# v tom behu skončil 403 a Fortuna×Tipos LIVE nebolo overené.


def _external(scope, namespace, ref, lookup):
    ns = lookup(("external", namespace))
    item = lookup(("external", f"{namespace}:{ref}"))
    records = tuple(r for r in (ns, item) if r is not None)
    if any(not r.active for r in records):
        return namespace, (), records
    canonical = ns.canonical if ns is not None else namespace
    anchor = ("ref:" + canonical, str(ref))
    anchors = (anchor,) if ns is not None or (
        namespace == "sportradar" and scope in _AUDITED_SPORTRADAR) else ()
    if item is not None:
        anchors += (("external", item.canonical),)
    return canonical, anchors, records


def trusted_refs(scope, sport, namespace, ref, registry) -> tuple:
    if registry.available and scope and all(scope) and namespace and ref:
        return _external(scope, namespace, ref, registry.bindings(*scope, sport).rows.get)[1]
    return ()


def trusted_anchors(event, registry) -> frozenset:
    """Externé ID nie je dôkaz účastníkov; indexuj ho aj pri neoveriteľnej hlavičke."""
    scope = event.identity_source
    anchors = {anchor for ns, ref in event.refs.items()
               for anchor in trusted_refs(scope, event.sport, ns, ref, registry)}
    anchors.update(anchor for sport, ns, ref in event.identity_extra_refs if sport
                   for anchor in trusted_refs(scope, sport, ns, ref, registry))
    return frozenset(anchors)


def candidate_names(signature, registry):
    """Nutná podmienka, nie dôkaz: aspoň jeden účastník, v oboch poradiach a vo všetkých aliasoch."""
    person = signature.sides[0][0]
    if person[0] == "pair":
        person = person[1]
    if person[0] == "name":
        return (("participant", person[1]),)
    return registry.participant_names(signature.instance[0], person[1]) if person[0] == "mapped" else ()


def header_instances(scope, live, headers, registry):
    for sport, start, home, away, league in headers:
        derive = registry.bindings(*scope, sport).derive
        sig = derive(scope, sport, live, start, home, away, league, None, None, (), None, True, False)
        if sig is not None:
            yield sig.instance


def conflicting_instances(event, registry):
    """Pri neplatnej hlavičke vráť aj alternatívy. Nikdy neautorizujú kurz."""
    if event.identity_source and event.identity_extra_headers:
        yield from header_instances(event.identity_source, event.live, event.identity_extra_headers, registry)
    if event.participant_ids:
        yield from fixture_evidence(event, registry, observed=True, alternatives=True) or ()


def fixture_evidence(event, registry, *, observed: bool = False, alternatives: bool = False):
    """Číta len hlavičku natívneho zápasu a nezávislé, explicitne overené väzby."""
    import math

    scope = event.identity_source
    if (not registry.available or not scope or not all(scope) or (event.identity_conflict and not observed)
            or not event.id.startswith(scope[0] + ":") or not event.id[len(scope[0]) + 1:]
            or not event.sport or not event.start_real or event.start is None or event.start.utcoffset() is None):
        return None
    start = event.start.timestamp()
    if event.native_start is not None and event.native_start != start:
        # Index používa natívny float. Odlišný výkop nesmie splynúť po zaokrúhlení na mikrosekundy.
        if type(event.native_start) not in (int, float) or not math.isfinite(event.native_start):
            return None
        try:
            if datetime.fromtimestamp(event.native_start, timezone.utc) != event.start:
                return None
        except (ValueError, OSError, OverflowError):
            return None
        start = float(event.native_start)
    if not math.isfinite(start):
        return None
    derive = registry.bindings(*scope, event.sport).derive
    return derive(scope, event.sport, event.live, start, event.home, event.away, event.league,
                  event.competition_id, event.squad, tuple(sorted(event.refs.items())) if event.refs else (),
                  event.participant_ids, observed, alternatives)


def _derive_fixture(lookup, scope, sport, live, start, home_name, away_name, league, comp_id, squad,
                    native_refs, participant_ids, observed, alternatives):
    """Kľúč obsahuje iba nemenné vstupy: nikdy Event, kurzy, skupinu ani oprávnenie publikovať."""
    records = []

    def binding(kind, native):
        record = lookup((kind, native))
        if record is not None:
            records.append(record)
        return record.canonical if record is not None and (record.active or observed) else None

    def person(name):
        key = exact_name(name)
        if not key or not any(c.isalpha() for c in key):
            return ()
        canonical = binding("participant", key)
        return ("mapped", canonical) if canonical else ("name", key)

    def side(name):
        if "/" not in name:
            return person(name)
        parts = split_doubles(name)
        if len(parts) != 2 or name.count("/") != 1:
            return ()
        a, b = map(person, parts)
        return ("pair", *sorted((a, b))) if a and b and a != b else ()

    home, away = side(home_name), side(away_name)
    if not home or not away:
        return None
    ambiguous = False
    choices = [] if alternatives else None
    if participant_ids:
        resolved = []
        for person_key, native_id in zip((home, away), participant_ids):
            canonical = binding("participant_id", native_id) if native_id else None
            if canonical:
                # ID dvojice nenahrádza dôkaz oboch osôb. Konflikt s menom nikdy neprehlasuje.
                if person_key[0] == "pair" or (person_key[0] == "mapped" and person_key[1] != canonical):
                    if not alternatives:
                        return None
                    ambiguous = True
                    choices.append((person_key,) if person_key[0] == "pair" else (person_key, ("mapped", canonical)))
                    resolved.append(person_key)
                    continue
                person_key = ("mapped", canonical)
            if alternatives:
                choices.append((person_key,))
            resolved.append(person_key)
        home, away = resolved
    if not ambiguous and home == away:
        return None
    if (home[0] == "pair") != (away[0] == "pair"):
        return None
    if home[0] == "pair" and set(home[1:]).intersection(away[1:]):
        return None
    _, hc, ac = participant_class(home_name, away_name, sport, league)
    if sport in {"tennis", "tabletennis", "table-tennis", "badminton"}:
        # Iniciála mena hráča nie je B-tím. Trieda turnaja a explicitné značky zostávajú.
        hc, ac = (SquadClass(c.gender, c.age, c.reserve if c.reserve != "b" else UNKNOWN)
                  for c in (hc, ac))
    if squad:
        if squad.conflict(hc) or squad.conflict(ac):
            return None
        hc, ac = hc.fill(squad), ac.fill(squad)
    if alternatives:
        return tuple((sport, live, start, tuple(sorted(((h, str(hc)), (a, str(ac))))))
                     for h in choices[0] for a in choices[1] if h != a)
    sides = ((home, str(hc)), (away, str(ac)))
    anchors = set()
    refs = {}
    for ns, rid in native_refs:
        if not ns or not rid:
            continue
        key, trusted, ref_records = _external(scope, ns, rid, lookup)
        records.extend(ref_records)
        if key in refs and refs[key] != str(rid):
            return None
        refs[key] = str(rid)
        anchors.update(trusted)
    competition = binding("competition", comp_id or "name:" + exact_name(league))
    if not observed and any(not r.active for r in records):
        return None
    return FixtureEvidence(scope, (sport, live, start, tuple(sorted(sides))), sides,
                           competition, tuple(sorted(refs.items())), frozenset(anchors), tuple(records), participant_ids)
