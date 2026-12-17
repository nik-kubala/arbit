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

import hashlib
import json
import math
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from urllib.parse import quote, unquote

UNKNOWN = "unknown"

# vekové skupiny: U-21 / U21 / U 21 / Under 21 / Sub-21 / do 21 / (U21) / Belgicko 19
# Hranice slov zachytia aj „(U21)“ a „[U‑19]“, nie však časť názvu či roku.
_AGE = re.compile(r"(?<!\w)(?:u|under|sub|do)[\s\u2010\u2011-]*(1[5-9]|2[0-3])(?!\w|[.,:]\d)", re.I)
_AGE_RANGE = re.compile(_AGE.pattern + r"(?:\s*[-/\u2010-\u2015\u2212]\s*|\s+(?:to|až|az|bis)\s+)\d{2}(?!\w|[./:]\d|\.\s*\w)", re.I)

_GENDER_WORDS = {"women", "woman", "zeny", "fem", "femeni", "feminino", "femenino", "feminin",
                 "femenina", "femenil", "femminile", "ladies", "wfc", "lfc", "dff", "frauen",
                 "fraun", "damen", "damy", "dames", "female", "zednaci", "kobiet", "kvinner",
                 "naiset", "vrouwen", "damer", "kvinde", "damehand", "damallsvenskan",
                 "wnba", "wnbl", "wta", "nwsl", "wsl", "sdhl"}
# „w“ a „ž“ len ako samostatné slovo na konci alebo v zátvorke: „Real Madrid W“, „(W)“, „Everton ž.“;
# holé veľké „Z“ bez mäkčeňa a zátvoriek (napr. „Earthfriends Tokyo Z“) NIE je značka žien.
_B_WORDS = {"b", "c", "ii", "iii", "2", "jong", "amateure", "amateur", "amateurs",
            "castilla", "atletic", "promesas", "mestalla", "ilicitano", "rezervy2"}
_RESERVE_WORDS = {"res", "reserves", "reserve", "rezerva", "rezervy", "rez"}
_YOUTH_WORDS = {"youth", "juniors", "dorost", "juniorka", "mladez", "mladsi", "jr",
                "junior", "academy", "acad", "juvenil", "juveniles", "primavera"}   # „NaVi Junior“ / „EBL Academy“ = akadémia (R3, WP1.2);
# „Acad.“ = skrátená „Academy“ – ROVNAKÁ trieda (inak by „Sport Academy“ vs „Acad.“
# vyzeralo ako youth vs senior; kurátorský alias test 12. 11.)
# Seniorské kluby, ktoré majú „Juniors“ v riadnom mene (nie mládež/rezerva):
_SENIOR_JUNIORS_RE = re.compile(r"\b(?:boca|argentinos|juniors\s+oo|de\s+cali)\b", re.I)
_AMATEUR_MARK_RE = re.compile(r"\(\s*am\.?\s*\)|\bam\.\s*$", re.I)
# Ženská značka v surovom texte: zachováva citlivosť na veľké Z bez mäkčeňa (Earthfriends Tokyo Z).
_GENDER_MARK_RE = re.compile(
    r"(?:^|\s)(?:[wW]\.?|[žŽ]\.?|z\.)(?=$|\s)|(?:\(\s*[wWzZžŽ]\s*\))"
)
_TEAM_SUFFIX_RE = re.compile(r"\S\s+([1-9]|I|III|IV|C|D)$")

# Herný titul esportu z názvu súťaže alebo explicitného extra["esport_game"]:
# rovnaký tím v CS2 a LoL („Team Liquid CS2“ vs „Team Liquid LoL“) sú rôzne zápasy.
_ESPORT_GAMES: tuple[tuple[str, re.Pattern], ...] = (
    ("cs", re.compile(r"\b(?:cs\s*2?|cs:?go|counter[\s.-]*strike|iem|esl\s+pro\s+league|pgl|cct|esea|blast\s+premier)\b", re.I)),
    ("valorant", re.compile(r"\b(?:valorant|vct)\b", re.I)),
    ("lol", re.compile(r"\b(?:lol|league\s+of\s+legends|lck|lec|lpl|lcs|lta|msi|worlds|emea\s+masters)\b", re.I)),
    ("dota", re.compile(r"\b(?:dota\s*2?|dreamleague|esl\s+one|the\s+international)\b", re.I)),
    ("ow", re.compile(r"\b(?:overwatch|owl|owcs)\b", re.I)),
    ("r6", re.compile(r"\b(?:rainbow\s*(?:six|6)|r6)\b", re.I)),
    ("cod", re.compile(r"\b(?:call\s+of\s+duty|cod|cdl)\b", re.I)),
    ("kog", re.compile(r"\b(?:king\s+of\s+glory|honor\s+of\s+kings|kpl)\b", re.I)),
    ("mlbb", re.compile(r"\b(?:mobile\s+legends|mlbb|mpl)\b", re.I)),
    ("rl", re.compile(r"\b(?:rocket\s+league|rlcs)\b", re.I)),
    ("efoot", re.compile(r"\b(?:fifa|ea\s+sports\s+fc|fc\s*2\d|e-?soccer|efootball)\b", re.I)),
    ("ebasket", re.compile(r"\b(?:e-?basketball|ebasketball|nba\s*2k)\b", re.I)),
    ("madden", re.compile(r"\bmadden\b", re.I)),
    ("starcraft", re.compile(r"\b(?:starcraft|sc2|gsl)\b", re.I)),
    ("pubg", re.compile(r"\bpubg\b", re.I)),
)
_ESPORT_AMBIGUOUS_RE = re.compile(r"\bblast\s+slam\b", re.I)


@lru_cache(maxsize=16_384)
def _esport_game_from_league(league: str) -> str | None:
    if not league or _ESPORT_AMBIGUOUS_RE.search(league):
        return None
    hits = [code for code, pat in _ESPORT_GAMES if pat.search(league)]
    return hits[0] if len(hits) == 1 else None


def esport_game(league: str = "", extra: dict | None = None) -> str | None:
    """Extrahuje herný titul esportu z explicitného `extra['esport_game']` alebo názvu súťaže."""
    if isinstance(extra, dict):
        explicit = extra.get("esport_game") or extra.get("game")
        if isinstance(explicit, str) and explicit.strip():
            raw = explicit.strip().lower()
            alias = {"cs2": "cs", "csgo": "cs", "cs:go": "cs", "counter-strike": "cs",
                     "dota2": "dota", "dota 2": "dota", "league of legends": "lol",
                     "overwatch": "ow", "rainbow six": "r6", "rocket league": "rl",
                     "call of duty": "cod", "king of glory": "kog"}
            return alias.get(raw, raw)
    return _esport_game_from_league(league or "")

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
    m = _AGE.search(text)
    if m:
        age, reserve = f"u{m.group(1)}", "youth"
    word_list = _words(text)
    words = set(word_list)
    # „Chemik Police Ž“ / „Everton ž.“ / „Arsenal W“ / „(z)“: veľké holé „Z“ (Earthfriends Tokyo Z) nie je žena.
    if words & _GENDER_WORDS or _GENDER_MARK_RE.search(text):
        gender = "women"
    if age == UNKNOWN:
        if _AMATEUR_MARK_RE.search(text):
            reserve = "b"
        elif words & _B_WORDS and not words & _RESERVE_WORDS \
                and word_list and (word_list[-1] in _B_WORDS or "jong" in words
                                   or "castilla" in words or "atletic" in words
                                   or "promesas" in words or "mestalla" in words):
            reserve = "b"     # „Slavia B“, „Kolos 2“, „Jong Ajax“; „B 93“ ostáva tím bez značky
        elif words & _RESERVE_WORDS:
            reserve = "reserves"
        elif words & _YOUTH_WORDS and not (
            words & {"juniors", "junior"} and _SENIOR_JUNIORS_RE.search(" ".join(word_list))
            and not (words & (_YOUTH_WORDS - {"juniors", "junior"}))
        ):
            reserve = "youth"
    return SquadClass(gender, age, reserve)


def team_suffix_marker(text: str) -> str:
    """Koncová číslovka/písmeno rozlišujúce tímy rovnakého mena („Japonsko 1“ vs „Japonsko 2“, „Real Madrid C“)."""
    if not text:
        return ""
    s = text.strip()
    if s.endswith("."):
        return ""
    m = _TEAM_SUFFIX_RE.search(s)
    if not m:
        return ""
    # „U21“ / „Island 21“ nie je 1–9, ale „Team 2“ je už zachytené aj v _B_WORDS; 1–9/I/III/IV/C/D musia sedieť.
    return m.group(1).upper()


def squad_strict_compatible(left: SquadClass, right: SquadClass, *, kind: str = "team") -> bool:
    """Prísna kompatibilita súťažnej triedy pre kandidátov (P1):
    - explicitný rozpor v ľubovoľnej dimenzii -> False;
    - pre tímy: senior/neoznačený (`unknown`) vs explicitné `b`/`reserves`/`youth`/`u15..u23`/`women` -> False;
    - holandský/európsky ekvivalent rezervy (`Jong Ajax` = `b` vs `Ajax U21` = `u21/youth`, `b` vs `reserves`) -> True,
      pokiaľ oba nesú explicitnú rezervnú/U21-U23 značku a neodporujú si v konkrétnej vekovej kategórii."""
    if left.conflict(right):
        # Jediná povolená výnimka: explicitná rezerva (`b`/`reserves` bez veku) vs U21–U23 rezervný tím (`Jong Ajax` ↔ `Ajax U21`).
        if (left.gender == right.gender
                and ((left.age == UNKNOWN and left.reserve in ("b", "reserves") and right.age in ("u21", "u22", "u23"))
                     or (right.age == UNKNOWN and right.reserve in ("b", "reserves") and left.age in ("u21", "u22", "u23"))
                     or (left.age == right.age == UNKNOWN and {left.reserve, right.reserve} == {"b", "reserves"}))):
            return True
        return False
    if kind != "team":
        return True
    # Pohlavie sa predtým dopĺňa z názvu súťaže (`participant_class`), takže `women` vs `unknown` je rozpor.
    if left.gender != right.gender:
        return False
    left_non_senior = left.age != UNKNOWN or left.reserve != UNKNOWN
    right_non_senior = right.age != UNKNOWN or right.reserve != UNKNOWN
    if left_non_senior != right_non_senior:
        return False
    return True

_PAIR_MARK = "/"


def participant_parts(name: str, sport: str) -> tuple[str, ...]:
    """Vo futbale patrí lomka klubu. Prázdne časti dvojíc nechávame na validáciu."""
    if sport == "soccer" or _PAIR_MARK not in name:
        return (name,)
    return tuple(name.split(_PAIR_MARK))


@lru_cache(maxsize=100_000)
def participant_kind(home: str, away: str, sport: str) -> str:
    """team / pair / person (druh účastníka podľa zápisu a športu); čistá funkcia -> cache."""
    if len(participant_parts(home, sport)) > 1 or len(participant_parts(away, sport)) > 1:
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
    # „Under 21“ nie je číslo divízie: zviaž ho pred odobratím voľných číslic.
    words = re.split(r"(\s+)", _AGE.sub(r"U\1", text))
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


FIXTURE_PROOF_PREFIX = "fxv1|"


def _fixture_proof_fingerprint(*, sport, league, competition_id, refs, participant_ids):
    payload = {"v": 1, "live": False, "sport": sport, "league": exact_name(league or ""),
               "competition_id": competition_id or "",
               "refs": sorted((str(k), str(v)) for k, v in dict(refs or {}).items()),
               "participant_ids": list(participant_ids) if participant_ids is not None else None}
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def fixture_proof_native(role, *, fixture_id, start, home, away, sport, league="",
                         competition_id=None, refs=None, participant_ids=None):
    """Natívny kľúč fx riadku: presná hlavička vrátane participant_ids (aj None)."""
    if role not in ("home", "away", "comp"):
        raise ValueError(f"neplatná fx rola: {role!r}")
    if not fixture_id or not isinstance(fixture_id, str):
        raise ValueError("fx fixture_id musí byť neprázdny text")
    start = float(start)
    if not math.isfinite(start):
        raise ValueError("fx start musí byť konečné číslo")
    fp = _fixture_proof_fingerprint(sport=sport, league=league, competition_id=competition_id,
                                    refs=refs, participant_ids=participant_ids)
    return "|".join((FIXTURE_PROOF_PREFIX + role, quote(fixture_id, safe=""), repr(start),
                     quote(exact_name(home), safe=""), quote(exact_name(away), safe=""), fp))


def parse_fixture_proof_native(native):
    """(rola, fixture_id, start, domáce meno, hosťujúce meno, fingerprint) alebo None."""
    if not isinstance(native, str) or not native.startswith(FIXTURE_PROOF_PREFIX):
        return None
    parts = native.removeprefix(FIXTURE_PROOF_PREFIX).split("|")
    if len(parts) != 6 or parts[0] not in ("home", "away", "comp"):
        return None
    try:
        start = float(parts[2])
    except ValueError:
        return None
    if not math.isfinite(start):
        return None
    return (parts[0], unquote(parts[1]), start,
            unquote(parts[3]), unquote(parts[4]), parts[5])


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
# Rozšíriteľná mapa auditovaných externých menných priestorov -> kanonický priestor (P2).
# Overené na historických záznamoch 2026-11-29 (3 captures, 11 985 párov) a 2026-12-04 (4 512 párov):
# 0 konfliktov športu z 16 497 párov, 0 vnútroknižných duplicít, 0 head-to-head znovupoužití ID,
# 98,8 % dt=0 s, 95,5–96,7 % priameho prekryvu tokenov mien. Orientácia a dt sa overujú osobitne.
_AUDITED_EXTERNAL_NS: dict[tuple[str, str, str], str] = {
    ("FortunaSK", "prematch", "sportradar"): "sportradar",
    ("FortunaSK", "browser-prematch", "sportradar"): "sportradar",
    ("FortunaSK", "browser-live", "sportradar"): "sportradar",
    ("Tipos", "prematch", "sportradar"): "sportradar",
    ("Tipos", "live", "sportradar"): "sportradar",
    # PERIX: iba kladný brMatchId s totožným sourceId BR_<id> z natívneho PREMATCH adaptéra.
    ("MonacoBetSK", "prematch", "sportradar"): "sportradar",
    # SportFixture: provider=betradar a extId=sr:match:<id>, nie UUID ani slug.
    ("Stake", "prematch", "stake-betradar"): "sportradar",
    ("NikeSK", "prematch", "nike-betradar"): "sportradar",
    ("NikeSK", "browser-prematch", "nike-betradar"): "sportradar",
    ("NikeSK", "prematch", "nike-statistics"): "sportradar",
    ("NikeSK", "browser-prematch", "nike-statistics"): "sportradar",
    ("Synottip", "prematch", "synottip-statistics"): "sportradar",
    ("Synottip", "browser-prematch", "synottip-statistics"): "sportradar",
}
# Fortuna natívny PREMATCH je overený živým zberom 23. 11. 2026 (docs/matching-learning-validation.md §2:
# 201/201 spoločných sportradar ID malo rovnaký šport aj presný začiatok). Natívny LIVE sa nepridáva –
# v tom behu skončil 403 a Fortuna×Tipos LIVE nebolo overené.


def audited_external_canonical(scope: tuple[str, str], namespace: str) -> str | None:
    """Kanonický menný priestor pre auditovanú dvojicu `(scope, namespace)`, alebo None."""
    if not scope or len(scope) != 2 or not namespace:
        return None
    canon = _AUDITED_EXTERNAL_NS.get((scope[0], scope[1], namespace))
    if canon is not None:
        return canon
    if namespace == "sportradar" and scope in _AUDITED_SPORTRADAR:
        return "sportradar"
    return None


def _external(scope, namespace, ref, lookup):
    ns = lookup(("external", namespace))
    item = lookup(("external", f"{namespace}:{ref}"))
    records = tuple(r for r in (ns, item) if r is not None)
    if any(not r.active for r in records):
        return namespace, (), records
    audited = audited_external_canonical(scope, namespace)
    canonical = ns.canonical if ns is not None else (audited or namespace)
    anchor = ("ref:" + canonical, str(ref))
    anchors = (anchor,) if ns is not None or audited is not None else ()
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


def fixture_proof_lineage(sig):
    """Spoločné (file, proposal) z JSON provenance všetkých fx records podpisu.

    None, ak podpis nemá fx records alebo sa odlišujú. Provenance formát:
    json.dumps({"file": "sha256:...", "proposal": "rq_..."}) – rovnaká
    schválená dávka musí niesť rovnaký pár na každom fx riadku skupiny."""
    pairs = set()
    for record in getattr(sig, "records", ()) or ():
        if not str(getattr(record, "native", "")).startswith(FIXTURE_PROOF_PREFIX):
            continue
        try:
            prov = json.loads(record.provenance or "")
        except (TypeError, ValueError):
            return None
        pair = (prov.get("file"), prov.get("proposal")) if isinstance(prov, dict) else None
        if not pair or not all(isinstance(v, str) and v for v in pair):
            return None
        pairs.add(pair)
    return pairs.pop() if len(pairs) == 1 else None


def header_instances(scope, live, headers, registry):
    for sport, start, home, away, league in headers:
        derive = registry.bindings(*scope, sport).derive
        # Fx nikdy pre extra hlavičky: bez fixture_id/comp/refs by kľúč nesedel.
        sig = derive(scope, sport, live, start, home, away, league, None, None, (), None,
                     True, False, None, False)
        if sig is not None:
            yield sig.instance


def conflicting_instances(event, registry):
    """Pri neplatnej hlavičke vráť aj alternatívy. Nikdy neautorizujú kurz."""
    if event.identity_source and event.identity_extra_headers:
        yield from header_instances(event.identity_source, event.live, event.identity_extra_headers, registry)
    if event.participant_ids:
        yield from fixture_evidence(event, registry, observed=True, alternatives=True) or ()


def fixture_evidence(event, registry, *, observed: bool = False, alternatives: bool = False,
                     fixture_proof: bool = False):
    """Číta len hlavičku natívneho zápasu a nezávislé, explicitne overené väzby.

    `fixture_proof=True` navyše aditívne dopĺňa strany/súťaž z kompletného
    aktívneho fxv1 tripletu tohto zápasu (matcher Pass 2); bez neho je fx
    úplne inertný a výsledok je bitovo legacy."""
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
    fixture_id = event.id[len(scope[0]) + 1:] if fixture_proof else None
    return derive(scope, event.sport, event.live, start, event.home, event.away, event.league,
                  event.competition_id, event.squad, tuple(sorted(event.refs.items())) if event.refs else (),
                  event.participant_ids, observed, alternatives, fixture_id, fixture_proof)


def _derive_fixture(lookup, scope, sport, live, start, home_name, away_name, league, comp_id, squad,
                    native_refs, participant_ids, observed, alternatives, fixture_id=None,
                    fixture_proof=False):
    """Kľúč obsahuje iba nemenné vstupy: nikdy Event, kurzy, skupinu ani oprávnenie publikovať."""
    records = []

    def binding(kind, native):
        if native.startswith(FIXTURE_PROOF_PREFIX):
            return None        # rezervovaný fxv1| priestor nikdy nie je všeobecné meno/ID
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
        parts = participant_parts(name, sport)
        if len(parts) == 1:
            return person(name)
        if len(parts) != 2:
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
    trio_comp = None
    if fixture_proof and fixture_id and not live and not alternatives \
            and home[0] != "pair" and away[0] != "pair":
        # Aditívne: kompletný aktívny triplet dopĺňa len nezamapované strany a
        # chýbajúcu súťaž. Neúplný/neaktívny/driftovaný fx je inertný – legacy
        # derivácia vyššie ostáva nedotknutá vrátane jej veto pravidiel.
        kw = dict(fixture_id=fixture_id, start=start, home=home_name, away=away_name,
                  sport=sport, league=league, competition_id=comp_id,
                  refs=dict(native_refs), participant_ids=participant_ids)
        trio = []
        for role, kind in (("home", "participant"), ("away", "participant"),
                           ("comp", "competition")):
            rec = lookup((kind, fixture_proof_native(role, **kw)))
            trio.append(rec)
        if all(r is not None and (observed or r.active) for r in trio) \
                and trio[0].canonical != trio[1].canonical:
            # Explicitný nesúlad už mapovaných strán/súťaže s tripletom vetuje
            # LEN fx cestu (legacy derivácia bez fixture_proof ostáva platná).
            if not observed and ((home[0] == "mapped" and home[1] != trio[0].canonical)
                                 or (away[0] == "mapped" and away[1] != trio[1].canonical)):
                return None
            home = ("mapped", trio[0].canonical)
            away = ("mapped", trio[1].canonical)
            trio_comp = trio[2].canonical
            for rec in trio:
                if rec not in records:
                    records.append(rec)
            if home == away:
                return None
    if not ambiguous and home == away:
        return None
    if (home[0] == "pair") != (away[0] == "pair"):
        return None
    if home[0] == "pair" and set(home[1:]).intersection(away[1:]):
        return None
    _, hc, ac = participant_class(home_name, away_name, sport, league)
    if not observed and (hc.age != UNKNOWN or ac.age != UNKNOWN):
        # Pri rozpore či rozsahu („U19/U21“, „U19–21“) nesmie prvá značka sama rozhodnúť.
        # Pozorovaná hlavička zostáva k dispozícii pre veto konkurenčných ID.
        if any(_AGE_RANGE.search(label) for label in (league or "", home_name, away_name)):
            return None
        league_ages = set(_AGE.findall(league or ""))
        if any(len(league_ages.union(_AGE.findall(name))) > 1 for name in (home_name, away_name)):
            return None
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
    if fixture_proof and not live and not observed and trio_comp is not None:
        if competition is not None and competition != trio_comp:
            return None        # nesúlad všeobecnej súťaže s tripletom: len fx cesta mizne
        if competition is None:
            competition = trio_comp
    if not observed and any(not r.active for r in records):
        return None
    return FixtureEvidence(scope, (sport, live, start, tuple(sorted(sides))), sides,
                           competition, tuple(sorted(refs.items())), frozenset(anchors), tuple(records), participant_ids)
