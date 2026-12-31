"""Profily vyhodnotenia stávok (WP3.3, D5 fáza 2) + deterministická tabuľka kompatibility.

Profil = jeden riadok: (rodina stávkovky, šport, rodina trhu) + hodnoty rizikových faktorov
(taxonómia settlement.RISKS) + dôkazy. Rodina trhu = settlement.market_family, teda rovnaká
vec ako v rozsahoch fázy 1/3 („h2h_regtime“ aj „set1_h2h“ patria do rodiny „h2h“).

Pravidlá dát (iba fakty doložené v repozitári; žiaden web):
- hodnota faktora sa zapíše LEN z doloženého textu v repozitári (INTEGRATION.md / COVERAGE.md /
  docs/, s revíziou/dátumom), inak None = neznáme – riziko ostáva otvorené;
- rodina, v ktorej stávkovka emituje VIAC období s rôznym doloženým vyhodnotením toho istého
  faktora (hokej:  h2h = vrátane predĺženia, h2h_regtime = riadny čas), dostáva None – profil
  je zrno rodiny a jednoznačná hodnota neexistuje (fáza 3 to vyžaduje vyriešiť, kým sa vynúti).

Odvodenie kompatibility (deterministické – tie isté dáta dávajú ten istý výsledok):
- menej ako 2 rodiny, alebo pre scope neexistuje žiadny profil -> UNVERIFIED (štandard fázy 1);
- dva rôzne doložené hodnoty toho istého faktora medzi zúčastnenými stávkovkami -> INCOMPATIBLE;
- hociktorý relevantný faktor neznámy (None) -> UNVERIFIED;
- zhoda na všetkých relevantných faktoroch + schválenie recenzenta (APPROVALS) -> VERIFIED;
  bez schválenia UNVERIFIED.

Technický podpis completed_only overuje len riadne dohranie na uvedených typoch.
Nie je schválením celej rodiny ani povolením vynútenia (fáza 3, WP3.5).
"""
from __future__ import annotations

import itertools
import logging
from dataclasses import dataclass

log = logging.getLogger("surebet.settlement")

VERIFIED, UNVERIFIED, INCOMPATIBLE = "verified", "unverified", "incompatible"

# settlement_proof/v1: aj neaplikovateľnosť výnimky vyžaduje samostatný dôkaz zhody.
EXCEPTION_KEYS = (
    "completion", "postponement", "interruption", "abandonment", "replay",
    "retirement", "walkover", "minimum_duration", "overtime", "shootout",
    "venue_change", "unknown_result", "correction",
)
EXCEPTION_STATES = (VERIFIED, "different", UNVERIFIED, INCOMPATIBLE)
EXCEPTION_CODES = {
    (key, state): f"settlement_{key}_{state}"
    for key in EXCEPTION_KEYS for state in (*EXCEPTION_STATES, "missing") if state != VERIFIED
}


def exception_risk_codes(statuses) -> tuple[str, ...]:
    """Stabilné poradie a uzavretá množina kódov pre Inspector aj exekúciu."""
    codes = []
    for key in EXCEPTION_KEYS:
        status = statuses.get(key)
        if type(status) is not str or status not in EXCEPTION_STATES:
            status = "missing"
        if status != VERIFIED:
            codes.append(EXCEPTION_CODES[key, status])
    return tuple(codes)


# Kanonický trh každej rodiny: na ňom sa počítajú otvorené riziká pre odvodenie tabuľky
# (settlement.risk_lines). Musí zodpovedať rodine cez settlement.market_family.
CANONICAL_MARKETS: dict[str, str] = {
    "h2h": "h2h", "dc": "dc", "dnb": "dnb_home", "btts": "btts",
    "totals": "totals_2.5", "ah": "ah_1.5", "cross": "cross_home", "crossot": "crossot_home",
}


@dataclass(frozen=True)
class Profile:
    """Jeden riadok dôkazovej bázy: stávkovka × šport × rodina trhu + dôkazy."""
    book: str          # rodina stávkovky (BOOK_FAMILY), tak ako ju vidí engine
    sport: str
    family: str
    factors: tuple[tuple[str, str | None], ...]   # kód rizika -> doložená hodnota alebo None
    evidence: tuple[str, ...] = ()                # cesta:riadky/dôkaz + revízia (dátum)
    note: str = ""

    def val(self, factor: str) -> str | None:
        return dict(self.factors).get(factor)


def _p(book: str, sport: str, family: str, evidence: tuple[str, ...],
       note: str = "", **factors: str | None) -> Profile:
    return Profile(book, sport, family, tuple(sorted(factors.items())), evidence, note)


# --- Dôkazy: cesta v repozitári : riadky, + revízia (dátum) dokumentu --------------------------------
# Tipos, herný plán https://hp.etipos.sk/kurzove-stavky (prevzaté z INTEGRATION.md, offline repozitár)
_TIPOS_EVID = ("surebet/bookmakers/tipos/INTEGRATION.md:127,137 (herný plán čl. 11 „dva výsledky – víťaz“, "
               "čl. 14 písm. b); rev. 2026-11-18")
_TIPOS_SKREC = "docs/settlement/tipos.md čl. 14/11,16c,18 (skreč, nerozhodnuté tipy); rev. 2026-12-23"
_TIPOS_HOCKEY_OT = ("surebet/bookmakers/tipos/INTEGRATION.md:137 (hokej typy 100–102 „vrátane predlženia a nájazdov“, "
                    "z nájazdov len rozhodujúci gól – čl. 14 písm. g); rev. 2026-11-18")
_TIPOS_DNB = ("surebet/bookmakers/tipos/INTEGRATION.md:129 (futbal typ 21 „Stávka bez remízy“, draw_no_bet/2/match/"
              "regulation, riadny čas; legacy kód – herný plán nedefinuje); rev. 2026-11-18")
# Fortuna (HAR, adaptér)
_FORT_HOCKEY_RT = "surebet/bookmakers/fortuna/INTEGRATION.md:112 (0w-00 „riadny čas, 1/0/2“; HAR); rev. 2026-11-18"
_FORT_HOCKEY_OT = ("surebet/bookmakers/fortuna/INTEGRATION.md:113 (0w-0d „Víťaz zápasu do rozhodnutia – vrátane "
                   "predlženia a nájazdov“; HAR); rev. 2026-11-18")
_FORT_WINNER_NA = ("surebet/bookmakers/fortuna/INTEGRATION.md:133-137 (0x/0j/0i „Víťaz zápasu“ → winner/2/match/na; "
                   "overené 3. 11. 2026 na webe, nie v HAR); rev. 2026-11-18")
_FORT_DNB = ("surebet/bookmakers/fortuna/INTEGRATION.md:121 (00-03 „Výsledok zápasu bez remízy“ → draw_no_bet/2/"
             "match/regulation; prenesené z produkcie, vyhodnotenie neoverené); rev. 2026-11-18")
# Tipsport
_TIPS_WIN2 = ("surebet/bookmakers/tipsport/COVERAGE.md:67 (WINNER_3W_2W_2W_2U → winner/2/match/na pri tenise, "
              "stolnom tenise, ešportoch); rev. 2026-11-17")
_TIPS_HOCKEY = ("surebet/bookmakers/tipsport/COVERAGE.md:67 + docs/tipsport-known-issues.md:137-138 (3-way s remízou = "
                "riadny čas; dvojcestný hokej sa nemapuje – zahŕňa predlženie?); rev. 2026-11-18")
# Bet365 – jediné doložené pravidlo je futbal typ 40; hokej bez spojenia s pravidlami
_B365_SOCCER = ("surebet/bookmakers/bet365/COVERAGE.md:442 (natívny typ 40 = 1/X/2 celý riadny čas; "
                "https://help.bet365.com/s/en/sportsrules/soccer/result-event-half-time); rev. 2026-11-18")
_B365_UNKNOWN = "surebet/bookmakers/bet365/COVERAGE.md:444 (žiadne iné doložené pravidlá); rev. 2026-11-18"


# Možné hodnoty faktorov: regulation / overtime / void / at_odds (1,00) / walkover – konzervatívne
PROFILES: tuple[Profile, ...] = (
    # --- Tenis: víťaz zápasu (2-way) – rodina h2h -----------------------------------------------
    _p("Tipos", "tennis", "h2h", (_TIPOS_EVID, _TIPOS_SKREC),
       retirement="at_odds", player_not_starting=None, min_duration=None),
    _p("Tipsport", "tennis", "h2h", (_TIPS_WIN2,),
       note="význam trhu doložený, pravidlá vyhodnotenie pri skreči/odstúpení nedoložené",
       retirement=None, player_not_starting=None, min_duration=None),
    _p("Fortuna", "tennis", "h2h", (_FORT_WINNER_NA,),
       note="význam trhu doložený, vyhodnotenie pri skreči/odstúpení nedoložené",
       retirement=None, player_not_starting=None, min_duration=None),
    _p("Bet365", "tennis", "h2h", (_B365_UNKNOWN,),
       retirement=None, player_not_starting=None, min_duration=None),
    # --- Stolný tenis: víťaz zápasu ---------------------------------------------------------------
    _p("Tipos", "tabletennis", "h2h", (_TIPOS_EVID,),
       retirement=None, player_not_starting=None, min_duration=None),
    _p("Tipsport", "tabletennis", "h2h", (_TIPS_WIN2,),
       retirement=None, player_not_starting=None, min_duration=None),
    # --- Esporty: 2-way víťaz ---------------------------------------------------------------------
    _p("Tipsport", "esports", "h2h", (_TIPS_WIN2,), regulation_vs_overtime=None),
    # --- Hokej: rodina h2h = dve obdobia s rôznym doloženým vyhodnotením -> None -----------------
    _p("Tipos", "icehockey", "h2h", (_TIPOS_HOCKEY_OT, _TIPOS_EVID),
       note="h2h je „vrátane predlženia a nájazdov“, h2h_regtime riadný čas – rodina nemá jednotnú hodnotu",
       regulation_vs_overtime=None),
    _p("Fortuna", "icehockey", "h2h", (_FORT_HOCKEY_RT, _FORT_HOCKEY_OT),
       note="h2h je „vrátane predlženia a nájazdov“, h2h_regtime riadný čas – rodina nemá jednotnú hodnotu",
       regulation_vs_overtime=None),
    _p("Bet365", "icehockey", "h2h", (_B365_UNKNOWN,), regulation_vs_overtime=None),
    _p("Tipsport", "icehockey", "h2h", (_TIPS_HOCKEY,), regulation_vs_overtime=None),
    # --- Basketbal: Tipos emituje riadny čas (19) aj „vrátane predlženia“ (13) -> None ------------
    _p("Tipos", "basketball", "h2h", ("surebet/bookmakers/tipos/INTEGRATION.md:127,138 (typ 19 = riadny čas; "
                                      "typ 13 „Víťaz (vrátane predlženia)“); rev. 2026-11-18",),
       regulation_vs_overtime=None),
    # --- Hádzaná: 3-way riadny čas, predlženie nedoložené ----------------------------------------
    _p("Tipos", "handball", "h2h", ("surebet/bookmakers/tipos/INTEGRATION.md:127 (typ 19 = 1/X/2 riadny čas, herný plán čl. 11); rev. 2026-11-18",),
       regulation_vs_overtime=None),
    # --- Hokej crossot: noha h2h je vrátane predlženia, porovnáva sa s dc riadneho času -----------
    _p("Tipos", "icehockey", "crossot", (_TIPOS_HOCKEY_OT,), regulation_vs_overtime="overtime", postponement=None),
    _p("Fortuna", "icehockey", "crossot", (_FORT_HOCKEY_OT,), regulation_vs_overtime="overtime", postponement=None),
    # --- Futbal bez remízy (riadny čas) ----------------------------------------------------------
    _p("Tipos", "soccer", "dnb", (_TIPOS_DNB,), regulation_vs_overtime="regulation", postponement=None),
    _p("Fortuna", "soccer", "dnb", (_FORT_DNB,), regulation_vs_overtime="regulation", postponement=None),
    # --- Futbal: dvjitá šanca (riadny čas) --------------------------------------------------------
    _p("Tipos", "soccer", "dc", ("surebet/bookmakers/tipos/INTEGRATION.md:127 (typ 20 „Dvojtip“ → "
                                "double_chance/3/match/regulation, čl. 11); rev. 2026-11-18",),
       regulation_vs_overtime="regulation", postponement=None),
    _p("Fortuna", "soccer", "dc", ("surebet/bookmakers/fortuna/INTEGRATION.md:114 (0w-01 „dvojtip – riadny čas“; HAR) + 123 (00-01); rev. 2026-11-18",),
       regulation_vs_overtime="regulation", postponement=None),
    _p("Bet365", "soccer", "dc", (_B365_SOCCER,), regulation_vs_overtime=None, postponement=None),
    # --- Futbal: totals (riadny čas) -------------------------------------------------------------
    _p("Tipos", "soccer", "totals", ("surebet/bookmakers/tipos/INTEGRATION.md:131 (typ 25 „Celkový počet gólov“, "
                                    "góly len v riadnom čase – čl. 14); rev. 2026-11-18",),
       regulation_vs_overtime="regulation", postponement=None),
    _p("Fortuna", "soccer", "totals", ("surebet/bookmakers/fortuna/INTEGRATION.md:122 (00-0u Počet gólov, "
                                      "totals/2/match/regulation; prenesené z produkcie, vyhodnotenie neoverené); rev. 2026-11-18",),
       regulation_vs_overtime=None, postponement=None),
    _p("Bet365", "soccer", "totals", (_B365_SOCCER,), regulation_vs_overtime=None, postponement=None),
    # --- Futbal: handicap (riadny čas) -----------------------------------------------------------
    _p("Tipos", "soccer", "ah", ("surebet/bookmakers/tipos/INTEGRATION.md:130 (typ 24 „Handicap“, čl. 11 písm. c/d); rev. 2026-11-18",),
       regulation_vs_overtime="regulation", postponement=None),
    _p("Bet365", "soccer", "ah", (_B365_SOCCER,), regulation_vs_overtime=None, postponement=None),
    # --- Futbal: oba tímy dajú gól (90 min) ------------------------------------------------------
    _p("Tipos", "soccer", "btts", ("surebet/bookmakers/tipos/INTEGRATION.md:133 (typ 36 „Obaja dajú gól“, čl. 11 písm. h); rev. 2026-11-18",),
       postponement=None),
    _p("Fortuna", "soccer", "btts", ("surebet/bookmakers/fortuna/INTEGRATION.md:125 (00-1c) + 123 (každý z tímov dá gól, totals/2/match/regulation); rev. 2026-11-18",),
       postponement=None),
    # --- Futbal: 1X2 viďh2h (90 min) — tretí profil pre páry so soccer dc/totals/ah/btts ---------
    _p("Tipos", "soccer", "h2h", ("surebet/bookmakers/tipos/INTEGRATION.md:127 (typ 19 „Zápas“ = 1/X/2 riadny čas, "
                                  "herný plán čl. 11 + čl. 14 písm. a); rev. 2026-11-18",),
       postponement=None, regulation_vs_overtime="regulation"),
    _p("Fortuna", "soccer", "h2h", (_FORT_HOCKEY_RT,),  # 0w-00 – futbal i hokej „riadny čas 1/0/2“
       postponement=None, regulation_vs_overtime="regulation"),
    _p("Bet365", "soccer", "h2h", (_B365_SOCCER,), postponement=None, regulation_vs_overtime="regulation"),
    _p("Tipsport", "soccer", "h2h", ("surebet/bookmakers/tipsport/COVERAGE.md:68 (futbal 1X2 prevzatý z legacy providera – NEOVERENÉ voči pravidlám Tipsportu); rev. 2026-11-17",),
       postponement=None, regulation_vs_overtime=None),
)

# PREMATCH: dôkazy pre bežné zápasy dvoch tímov, nie turnajové výnimky.
# Plné znenia a výklad hraníc: docs/settlement/sk_6books_rules_evidence.md (23. 12. 2026).
TEAM_SPORTS = frozenset({"soccer", "handball", "icehockey", "basketball", "volleyball"})


@dataclass(frozen=True)
class Postponement:
    citation: str
    window: str | None
    interruption: str | None = None
    missing_result: str | None = None
    abandonment: str | None = None
    replay: str | None = None
    venue: str | None = None
    correction: str | None = None
    # Zhoda sa neprenáša ani medzi RT, OT a časťami rovnakej rodiny.
    scopes: frozenset[tuple[str, str]] = frozenset()

    def terms(self) -> tuple[str | None, ...]:
        return (self.window, self.interruption, self.missing_result, self.abandonment, self.replay, self.venue,
                self.correction)


POSTPONEMENT = {
    "Fortuna": Postponement("Fortuna §14.1–3: začiatok do polnoci D+1, výklad prerušenia neistý", "D+1",
                            missing_result="D+1 od termínu"),
    "Nike": Postponement("Niké §14.1/1–4: uskutočnenie alebo dohranie do 24 h, ak tip ešte nevrátili", "24h",
                         replay="vyhodnotené platia, ostatné vrátiť"),
    "Tipos": Postponement("TIPOS čl. 14/9–11,16: D+2 od pôvodného termínu, pri dohrávke sporná kotva", "D+2"),
    "Synottip": Postponement("SYNOTtip §13.1 f vs. §14.1: D+1 alebo 48 h; §14.2: prerušenie 48 h", None,
                             ">48 h od posledného prerušenia: vrátiť nerozhodnuté", "D+1 od termínu"),
    "Tipsport": Postponement("Tipsport §14.1–3: začiatok 12 h, prerušenie 48 h; §13.1 a: povinné vrátenie",
                             "12h", ">48 h od posledného prerušenia: vrátiť nerozhodnuté", "12 h od termínu",
                             abandonment="povinné vrátenie"),
    "PERIX": Postponement("PERIX čl. 7.1/1 ii–v: začiatok 12 h, prerušenie 48 h; 6/3 ii–iii: právo zrušiť",
                          "12h", ">48 h od posledného prerušenia: vrátiť nerozhodnuté", "12 h od termínu",
                          abandonment="právo zrušiť", correction="24 h od prvého zverejnenia"),
}


def postponement_status(sport: str, market: str, families: set[str]) -> str:
    """Neúplnosť nezakryje konflikt, ani zhoda čiastkových lehôt nepotvrdí celý profil."""
    if sport not in TEAM_SPORTS or len(families) < 2:
        return UNVERIFIED
    rules = [POSTPONEMENT[f] for f in families if f in POSTPONEMENT and POSTPONEMENT[f].citation.strip()]
    if "Stake" in families and any(r.window and r.window != "48h" for r in rules):
        return "different"
    # Aj pri oboch čítaniach SYNOTtipu platí začiatok v pôvodný deň (+13 h),
    # nie po +51 h; prerušenie má 48 h namiesto 24 h Niké. S Fortunou neisté.
    if "Synottip" in families and families.intersection(("Tipos", "Nike", "Tipsport", "PERIX")):
        return "different"
    complete = len(rules) == len(families) and all((sport, market) in r.scopes for r in rules)
    for values in zip(*(r.terms() for r in rules)):
        if len(set(values) - {None}) > 1:
            return "different"
        if not all(values):
            complete = False
    return VERIFIED if complete else UNVERIFIED


# R41: pri každej dvojici týchto rodín treba navyše preukázať každú natívnu nohu
# v registri TierRule. Nejde o schválenie celej rodiny trhov (napr. RT aj OT).
COMPLETED_SOURCES = {
    "Fortuna": "fortuna.md §15.2", "Nike": "nike.md §15.1", "Tipos": "tipos.md 14/2a,7",
    "Synottip": "synottip.md §15.2", "Tipsport": "tipsport.md §15.2", "PERIX": "monacobet.md 7/3",
}

# Výnimky pre presné natívne typy, nie pre celú rodinu trhov alebo pri odklade.
TIPOS_GOAL_AH = "HP TIPOS 11/8/d, 14/7: góly, RT, hostia .5 alebo domáci celé H proti H−0.5 [docs/settlement/tipos.md]"
TIPOS_HANDBALL_TEAM = "HP TIPOS 14/2a,7a + IHF 9:1 [docs/settlement/sk_6books_rules_evidence.md]"

# Len explicitné OT body pri riadnom dohraní, nie odklad ani LIVE.
# Typ, polovičnú čiaru, stranu a znenie ponuky overuje settlement_tiers._proof.
APPROVALS: dict[tuple[str, str, tuple[str, ...]], dict] = {
    ("basketball", "pts_totals", ("Nike", "Tipos")): {
        "approved_by": "R40 technical review", "approved_at": "2026-12-24", "completed_only": True,
        "citation": "docs/settlement/sk_6books_rules_evidence.md: Niké §14/6 a TIPOS čl. 14/7",
        "types": {"NikeSK": ("3126", "3124", "3125"), "Tipos": ("183", "184", "185")},
    },
}

SIGNOFFS: dict[tuple[str, str], dict] = {
    ("basketball", "tipos_182_home"): {
        "approved_by": "R44 owner", "approved_at": "2026-12-24", "completed_only": True,
        "citation": "docs/settlement/sk_6books_rules_evidence.md: R44 SIGNOFF – TIPOS 11/8/d bod 2, "
                    "+0,5 namiesto +0,25 považuje vlastník za preklep, nie potvrdenie TIPOS",
    },
    **{(sport, "native_label"): {
        "approved_by": "R43 operator", "approved_at": "2026-12-24", "completed_only": True,
        "citation": "docs/settlement/sk_6books_rules_evidence.md: R43 SIGNOFF",
    } for sport in ("basketball", "icehockey", "soccer", "handball", "volleyball")},
    ("basketball", "pts_totals"): {
        "approved_by": "R40 technical review", "approved_at": "2026-12-24", "completed_only": True,
        "citation": "docs/settlement/sk_6books_rules_evidence.md: 80:80 RT, 88:87 OT; Niké §14/6, TIPOS 14/7",
    },
}


def pair_status(sport: str, family: str, fams: tuple[str, ...], factors: tuple[str, ...]) -> str:
    """Odvodená kompatibilita zúčastnených rodín stávkoviek na jednej rodine trhu."""
    uniq = tuple(sorted(set(fams)))
    if len(uniq) < 2 or not factors:
        return UNVERIFIED
    profs = [p for p in PROFILES if p.sport == sport and p.family == family and p.book in uniq]
    if len(profs) < 2:
        return UNVERIFIED
    for f in factors:                      # rozpor dvoch doložených hodnôt = dokumentovaná nezlučiteľnosť
        if len({p.val(f) for p in profs} - {None}) > 1:
            return INCOMPATIBLE
    if {p.book for p in profs} != set(uniq):   # každá zúčastnená stávkovka musí mať profil
        return UNVERIFIED
    if any(p.val(f) is None for p in profs for f in factors):   # neznámy relevantný faktor
        return UNVERIFIED
    rec = APPROVALS.get((sport, family, uniq), {})
    return VERIFIED if not rec.get("completed_only") and rec.get("approved_by") and rec.get("approved_at") else UNVERIFIED


def compatibility_table() -> dict[tuple[str, str, tuple[str, ...]], str]:
    """Deterministická tabuľka pre všetky páry rodín v rámci každého (šport, rodina) profilov.

    Otvorené faktory určuje settlement.risk_lines na kanonickom trhu rodiny (CANONICAL_MARKETS).
    Importuje sa až tu (lazy): settlement pri inicializácii číta compatibility_table().
    Páry bez profilu (rngstné rodiny) sú UNVERIFIED a v tabuľke nie sú – fáza 1 ich necháva tak.
    """
    from .settlement import market_family, risk_lines

    out: dict[tuple[str, str, tuple[str, ...]], str] = {}
    for sport, family in sorted({(p.sport, p.family) for p in PROFILES}):
        market = CANONICAL_MARKETS[family]
        assert market_family(market) == family, (family, market)
        factors = tuple(risk_lines(market, sport))
        books = sorted({p.book for p in PROFILES if p.sport == sport and p.family == family})
        for a, b in itertools.combinations(books, 2):
            out[(sport, family, (a, b))] = pair_status(sport, family, (a, b), factors)
    return out


# Varovanie o rozsahu raz za proces (python -m vykoná settlement.py dvakrát: __main__ + import)
_warned: set[tuple[str, str]] = set()


def warn_scope(scope: tuple[str, str], msg: str, *args) -> None:
    if scope in _warned:
        return
    _warned.add(scope)
    logging.getLogger("surebet.settlement").warning("SETTLEMENT_ENFORCED: " + msg, *args)


def signoff_ok(scope: tuple[str, str]) -> bool:
    """True, keď SIGNOFFS nesie pre rozsah záznam s approved_by aj approved_at (kto/kedy)."""
    rec = SIGNOFFS.get(scope)
    if not (isinstance(rec, dict) and not rec.get("completed_only") and rec.get("approved_by") and rec.get("approved_at")):
        log.warning("SETTLEMENT_ENFORCED: rozsah %s:%s bez záznamu schválenia "
                    "(approved_by/approved_at v SIGNOFFS) – nie je vynútený", *scope)
        return False
    return True
