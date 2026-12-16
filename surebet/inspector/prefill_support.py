"""Jediná verzovaná matica podpory predvyplnenia (Idea #6, R19: 7 stávkoviek).

Zdieľaný, bez-závislostný modul (len stdlib) importovaný súčasne Inšpektorom
(`arb.py`, `server.py`) aj lokálnym pomocníkom (`tools/prefill.py`).

Všetky schopnosti v tejto matici musia byť poctivo podložené skutočne
implementovanými cestami v `tools/prefill.py` a `tools/prefill.js` — žiadne
vymyslené „verified“ tvrdenia. Polia `profile_empty_slip_click` a
`stake_input_prefill` sú predvolene `False` (opt-in brány v pomocníkovi).
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Mapping, Sequence

SCHEMA_VERSION = "surebet-prefill-support/1"
MATRIX_VERSION = "2026-12-16.1"
HELPER_MIN_VERSION = "1.0.0"
HELPER_COMPATIBLE_MAJOR = 1

CANONICAL_BOOKMAKERS: tuple[str, ...] = (
    "FortunaSK",
    "NikeSK",
    "Tipos",
    "Synottip",
    "TipsportSK",
    "Stake",
    "MonacoBetSK",
)

CANONICAL_SPORTS: tuple[str, ...] = (
    "soccer",
    "icehockey",
    "basketball",
    "handball",
    "tennis",
    "volleyball",
    "tabletennis",
    "esports",
)

MARKET_FAMILIES: tuple[str, ...] = (
    "1X2/Moneyline",
    "Double Chance",
    "Draw No Bet",
    "Handicap",
    "Totals",
    "BTTS",
)

TIPOS_SYNOTTIP_MATCH_SPORTS: tuple[str, ...] = (
    "soccer",
    "basketball",
    "handball",
    "icehockey",
)

# Presné rodiny klasifikované v `surebet/bookmakers/monacobet/mapping.py` (RULES).
MONACOBET_CLASSIFIED_MARKETS: Mapping[str, tuple[str, ...]] = {
    "soccer": (
        "1X2/Moneyline",
        "Double Chance",
        "Draw No Bet",
        "Handicap",
        "Totals",
        "BTTS",
    ),
    "icehockey": (
        "1X2/Moneyline",
        "Double Chance",
        "Draw No Bet",
        "Totals",
    ),
    "basketball": (
        "1X2/Moneyline",
        "Totals",
    ),
    "handball": (
        "1X2/Moneyline",
        "Double Chance",
        "Draw No Bet",
        "Totals",
    ),
    "volleyball": (
        "1X2/Moneyline",
        "Totals",
    ),
    "tabletennis": (
        "1X2/Moneyline",
        "Totals",
    ),
}

PROFILE_EMPTY_SLIP_CLICK_DEFAULT = False
STAKE_INPUT_PREFILL_DEFAULT = False

_SPORT_ALIASES: Mapping[str, str] = {
    "football": "soccer",
    "futbal": "soccer",
    "ice-hockey": "icehockey",
    "ice_hockey": "icehockey",
    "hockey": "icehockey",
    "hokej": "icehockey",
    "basketbal": "basketball",
    "hadzana": "handball",
    "hádzaná": "handball",
    "tenis": "tennis",
    "volejbal": "volleyball",
    "table-tennis": "tabletennis",
    "table_tennis": "tabletennis",
    "stolny-tenis": "tabletennis",
    "e-sports": "esports",
}

_FAMILY_CANONICAL_MAP: Mapping[str, str] = {
    f.lower(): f for f in MARKET_FAMILIES
}

_PERIOD_PREFIX_RE = re.compile(
    r"^(?:rt|1h|2h|half[12]|p[1-3]|period[1-3]|q[1-4]|quarter[1-4]|s[1-7]|set[1-7])_"
)

_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:[-+][0-9A-Za-z.-]+)?$")


@dataclass(frozen=True, slots=True)
class SupportEntry:
    """Jedna položka matice pre kombináciu `(bookmaker, sport, market_family)`."""

    bookmaker: str
    sport: str
    market_family: str
    open: bool
    prefill: bool
    verify: bool
    hud_verify: bool
    profile_empty_slip_click: bool = PROFILE_EMPTY_SLIP_CLICK_DEFAULT
    stake_input_prefill: bool = STAKE_INPUT_PREFILL_DEFAULT
    verification_level: str = "unverified"
    transport: str = "manual"
    last_verified: str | None = None
    version: str = MATRIX_VERSION
    notes: str = ""

    @property
    def supported_level(self) -> str:
        if self.open and self.prefill and self.verify and self.hud_verify:
            return "full"
        if self.open:
            return "open_only"
        return "unsupported"

    def as_dict(self) -> dict[str, Any]:
        return {
            "bookmaker": self.bookmaker,
            "sport": self.sport,
            "market_family": self.market_family,
            "open": self.open,
            "prefill": self.prefill,
            "verify": self.verify,
            "hud_verify": self.hud_verify,
            "profile_empty_slip_click": self.profile_empty_slip_click,
            "stake_input_prefill": self.stake_input_prefill,
            "supported_level": self.supported_level,
            "verification_level": self.verification_level,
            "transport": self.transport,
            "last_verified": self.last_verified,
            "last_verified_date": self.last_verified,
            "version": self.version,
            "notes": self.notes,
        }


def normalize_sport(sport: str | None) -> str:
    """Normalizuje názov športu na kanonický kľúč alebo `*`."""
    if not isinstance(sport, str):
        return "*"
    raw = sport.strip().lower()
    if not raw or raw == "*":
        return "*"
    return _SPORT_ALIASES.get(raw, raw)


def normalize_market_family(
    market_key: str | None = None,
    *,
    market_name: str | None = None,
    type_id: str | None = None,
) -> str:
    """Preloží kľúč trhu scannera, `type_id` alebo natívny názov na rodinu matice."""
    if isinstance(market_key, str) and market_key.strip():
        raw = market_key.strip()
        low = raw.lower()
        if low in _FAMILY_CANONICAL_MAP:
            return _FAMILY_CANONICAL_MAP[low]
        if low.startswith("x:"):
            return "Other"
        core = _PERIOD_PREFIX_RE.sub("", low)
        core = _PERIOD_PREFIX_RE.sub("", core)
        if core in ("h2h", "h2h_regtime", "winner", "moneyline", "1x2", "ml") or core.startswith("h2h_"):
            return "1X2/Moneyline"
        if core in ("dc", "double_chance", "doublechance") or core.startswith("dc_"):
            return "Double Chance"
        if core in ("dnb", "draw_no_bet", "drawnobet") or core.startswith("dnb_"):
            return "Draw No Bet"
        if core in ("ah", "eh", "handicap", "spread") or core.startswith(("ah_", "eh_", "handicap", "spread")):
            return "Handicap"
        if core in ("totals", "total", "ou") or core.startswith(
            ("totals_", "total_", "ou_", "over_under", "sets_totals", "games_totals", "pts_totals")
        ) or "_totals" in core:
            return "Totals"
        if core == "btts" or core.startswith("btts_") or "both_teams_to_score" in core:
            return "BTTS"

    if isinstance(type_id, str) and type_id.strip():
        tid = type_id.strip()
        if tid in ("1", "406", "19", "WINNER_WHOLE_MATCH", "WINNER_FIRST_GAME_PART", "WINNER_FINAL_DECISION"):
            return "1X2/Moneyline"
        if tid == "10":
            return "Double Chance"
        if tid == "DRAW_NO_BET":
            return "Draw No Bet"
        if tid in ("29", "75", "95"):
            return "BTTS"
        if tid in ("412", "314") or tid.startswith(("ASIAN_TOTAL", "TOTAL_")):
            return "Totals"
        if tid == "419":
            return "Other"

    if isinstance(market_name, str) and market_name.strip():
        name = market_name.strip().lower()
        if any(tok in name for tok in ("dvojtip", "double chance", "dvojitá šanca")):
            return "Double Chance"
        if any(tok in name for tok in ("bez remízy", "draw no bet")):
            return "Draw No Bet"
        if any(tok in name for tok in ("both teams to score", "oba tímy dajú", "btts")):
            return "BTTS"
        if any(tok in name for tok in ("handicap", "spread", "hendikep")):
            return "Handicap"
        if any(tok in name for tok in ("počet ", "celkový počet", "total", "over/under")):
            return "Totals"
        if name in ("zápas", "víťaz", "1x2", "výsledok zápasu", "winner", "moneyline") or name.startswith(
            ("víťaz zápasu", "výsledok zápasu", "winner (", "1x2")
        ):
            return "1X2/Moneyline"

    return "Other"


def _build_entries() -> tuple[SupportEntry, ...]:
    entries: list[SupportEntry] = []

    # --- FortunaSK ---
    for fam in MARKET_FAMILIES:
        entries.append(
            SupportEntry(
                bookmaker="FortunaSK",
                sport="*",
                market_family=fam,
                open=True,
                prefill=True,
                verify=True,
                hud_verify=True,
                profile_empty_slip_click=False,
                verification_level="verified_dom",
                transport="direct_url_dom",
                last_verified="2026-12-15",
                notes=(
                    "Priama URL zápasu + UFO ID (`ufo:opt:...`) a `selection_long`; "
                    "hosťovské predvyplnenie aj HUD kontrola tiketu overené."
                ),
            )
        )

    # --- NikeSK ---
    for fam in ("1X2/Moneyline", "Double Chance"):
        entries.append(
            SupportEntry(
                bookmaker="NikeSK",
                sport="*",
                market_family=fam,
                open=True,
                prefill=True,
                verify=True,
                hud_verify=True,
                profile_empty_slip_click=False,
                verification_level="verified_dom",
                transport="direct_url_dom",
                last_verified="2026-12-15",
                notes=(
                    "Trh `Zápas` (tipy 49/88/50/51/52/53) overený oproti detailu "
                    "`/boxes/extended/sport-event-id` aj DOM tiketu."
                ),
            )
        )
    for fam in ("Handicap", "Totals"):
        entries.append(
            SupportEntry(
                bookmaker="NikeSK",
                sport="*",
                market_family=fam,
                open=True,
                prefill=True,
                verify=True,
                hud_verify=True,
                profile_empty_slip_click=False,
                verification_level="offline_dom",
                transport="direct_url_dom",
                last_verified="2026-12-15",
                notes=(
                    "Overené na offline DOM (`Handicap` / `Počet ...`, tipy 49/50 s čiarou); "
                    "bez zachyteného detailu sa overí iba kurz na stránke (`page_only`) bez kliknutia."
                ),
            )
        )
    for fam in ("Draw No Bet", "BTTS"):
        entries.append(
            SupportEntry(
                bookmaker="NikeSK",
                sport="*",
                market_family=fam,
                open=True,
                prefill=False,
                verify=False,
                hud_verify=False,
                profile_empty_slip_click=False,
                verification_level="open_only",
                transport="direct_url_only",
                last_verified=None,
                notes="Priamy odkaz na zápas funguje; predvyplnenie a HUD kontrola pre tento trh nie sú overené.",
            )
        )

    # --- Tipos ---
    for sp in TIPOS_SYNOTTIP_MATCH_SPORTS:
        entries.append(
            SupportEntry(
                bookmaker="Tipos",
                sport=sp,
                market_family="1X2/Moneyline",
                open=True,
                prefill=True,
                verify=True,
                hud_verify=True,
                profile_empty_slip_click=False,
                verification_level="verified_dom",
                transport="direct_url_dom",
                last_verified="2026-12-15",
                notes=(
                    "Trh `Zápas` (`type_id=19`) overený cez React `oddKey` / tooltip ID "
                    "a kontrolu prázdneho tiketu."
                ),
            )
        )
        for fam in ("Handicap", "Totals"):
            entries.append(
                SupportEntry(
                    bookmaker="Tipos",
                    sport=sp,
                    market_family=fam,
                    open=True,
                    prefill=True,
                    verify=True,
                    hud_verify=True,
                    profile_empty_slip_click=False,
                    verification_level="offline_dom",
                    transport="direct_url_dom",
                    last_verified="2026-12-15",
                    notes=(
                        "Overené na offline DOM s prepnutím záložky (`Handicap`/`Góly`/`Body`); "
                        "ak záložka chýba, vráti sa iba kontrola kurzu na stránke (`page_only`)."
                    ),
                )
            )
    for fam in MARKET_FAMILIES:
        entries.append(
            SupportEntry(
                bookmaker="Tipos",
                sport="*",
                market_family=fam,
                open=True,
                prefill=False,
                verify=False,
                hud_verify=False,
                profile_empty_slip_click=False,
                verification_level="open_only",
                transport="direct_url_only",
                last_verified=None,
                notes=(
                    "Mimo športov futbal/basketbal/hádzaná/hokej alebo pre neoverené rodiny trhov "
                    "len otvorenie zápasu bez kliknutia na tiket."
                ),
            )
        )

    # --- Synottip ---
    for sp in TIPOS_SYNOTTIP_MATCH_SPORTS:
        entries.append(
            SupportEntry(
                bookmaker="Synottip",
                sport=sp,
                market_family="1X2/Moneyline",
                open=True,
                prefill=True,
                verify=True,
                hud_verify=True,
                profile_empty_slip_click=False,
                verification_level="verified_dom",
                transport="direct_url_dom",
                last_verified="2026-12-15",
                notes=(
                    "Trh `Zápas` (`type_id=19`) overený cez React `oddKey` a kontrolu tiketu; "
                    "storno je len telefonická žiadosť."
                ),
            )
        )
    for fam in MARKET_FAMILIES:
        entries.append(
            SupportEntry(
                bookmaker="Synottip",
                sport="*",
                market_family=fam,
                open=True,
                prefill=False,
                verify=False,
                hud_verify=False,
                profile_empty_slip_click=False,
                verification_level="open_only",
                transport="direct_url_only",
                last_verified=None,
                notes=(
                    "Mimo trhu `Zápas` (`type_id=19`) vo futbale/basketbale/hádzanej/hokeji "
                    "len otvorenie detailu zápasu a ručný výber."
                ),
            )
        )

    # --- TipsportSK ---
    for fam in ("1X2/Moneyline", "Double Chance", "Draw No Bet", "Totals"):
        entries.append(
            SupportEntry(
                bookmaker="TipsportSK",
                sport="*",
                market_family=fam,
                open=True,
                prefill=True,
                verify=True,
                hud_verify=True,
                profile_empty_slip_click=False,
                verification_level="verified_dom",
                transport="guest_search_dom",
                last_verified="2026-12-15",
                notes=(
                    "Hosťovská navigácia cez vyhľadávanie na úvodnej stránke (`/co-sa-tipuje`; "
                    "priama URL zápasu bola predtým odmietnutá 403). Pevné hlavičky a natívne ID."
                ),
            )
        )
    for fam in ("Handicap", "BTTS"):
        entries.append(
            SupportEntry(
                bookmaker="TipsportSK",
                sport="*",
                market_family=fam,
                open=True,
                prefill=False,
                verify=False,
                hud_verify=False,
                profile_empty_slip_click=False,
                verification_level="open_only",
                transport="guest_search_dom",
                last_verified=None,
                notes=(
                    "Otvorenie cez vyhľadávanie na úvodnej stránke; hlavičky tiketu pre túto "
                    "rodinu trhu zatiaľ nie sú overené."
                ),
            )
        )

    # --- Stake ---
    entries.append(
        SupportEntry(
            bookmaker="Stake",
            sport="*",
            market_family="1X2/Moneyline",
            open=True,
            prefill=True,
            verify=True,
            hud_verify=True,
            profile_empty_slip_click=False,
            verification_level="verified_dom",
            transport="guest_search_dom",
            last_verified="2026-12-15",
            notes=(
                "Hosťovská navigácia cez vyhľadávanie (`type_id` 1 / 406); "
                "bez storna a Slovensko je medzi obmedzenými jurisdikciami."
            ),
        )
    )
    for fam, tids in (("Double Chance", "10"), ("BTTS", "29/75/95")):
        entries.append(
            SupportEntry(
                bookmaker="Stake",
                sport="soccer",
                market_family=fam,
                open=True,
                prefill=True,
                verify=True,
                hud_verify=True,
                profile_empty_slip_click=False,
                verification_level="verified_dom",
                transport="guest_search_dom",
                last_verified="2026-12-15",
                notes=(
                    f"Futbal (`type_id` {tids}) cez hosťovské vyhľadávanie; "
                    "bez storna a mimo SR jurisdikcie."
                ),
            )
        )
    for sp in ("icehockey", "basketball"):
        entries.append(
            SupportEntry(
                bookmaker="Stake",
                sport=sp,
                market_family="Totals",
                open=True,
                prefill=True,
                verify=True,
                hud_verify=True,
                profile_empty_slip_click=False,
                verification_level="verified_dom",
                transport="guest_search_dom",
                last_verified="2026-12-15",
                notes=(
                    "`Total (Incl. Overtime and Penalties)` (`type_id=412`) cez hosťovské vyhľadávanie; "
                    "bez storna a mimo SR jurisdikcie."
                ),
            )
        )
    entries.append(
        SupportEntry(
            bookmaker="Stake",
            sport="volleyball",
            market_family="Totals",
            open=True,
            prefill=True,
            verify=True,
            hud_verify=True,
            profile_empty_slip_click=False,
            verification_level="verified_dom",
            transport="guest_search_dom",
            last_verified="2026-12-15",
            notes=(
                "`Total Sets` (`type_id=314`) cez hosťovské vyhľadávanie; "
                "bez storna a mimo SR jurisdikcie."
            ),
        )
    )
    for fam in ("Double Chance", "Draw No Bet", "Handicap", "Totals", "BTTS"):
        entries.append(
            SupportEntry(
                bookmaker="Stake",
                sport="*",
                market_family=fam,
                open=True,
                prefill=False,
                verify=False,
                hud_verify=False,
                profile_empty_slip_click=False,
                verification_level="open_only",
                transport="guest_search_dom",
                last_verified=None,
                notes=(
                    "Pre túto kombináciu športu a trhu je overené len otvorenie zápasu; "
                    "predvyplnenie tiketu nie je overené (bez storna, mimo SR jurisdikcie)."
                ),
            )
        )

    # --- MonacoBetSK (DualSoft cross-origin OOPIF: kurzy.monacobet.sk -> ibet-monaco.dualsoft.bet) ---
    for sp, fams in MONACOBET_CLASSIFIED_MARKETS.items():
        for fam in fams:
            entries.append(
                SupportEntry(
                    bookmaker="MonacoBetSK",
                    sport=sp,
                    market_family=fam,
                    open=True,
                    prefill=True,
                    verify=True,
                    hud_verify=True,
                    profile_empty_slip_click=False,
                    stake_input_prefill=False,
                    verification_level="offline_dom",
                    transport="iframe_cdp_dom",
                    last_verified="2026-12-16",
                    notes=(
                        "Overené na offline cross-origin OOPIF (`kurzy.monacobet.sk` -> "
                        "`ibet-monaco.dualsoft.bet`, CDP izolovaný svet a horný HUD); pred "
                        "povýšením na `verified_dom` vyžaduje 1 živý smoke test a fail-closed "
                        "kontrolu nejednoznačného iframe/DOM."
                    ),
                )
            )
    for fam in MARKET_FAMILIES:
        entries.append(
            SupportEntry(
                bookmaker="MonacoBetSK",
                sport="*",
                market_family=fam,
                open=True,
                prefill=False,
                verify=False,
                hud_verify=False,
                profile_empty_slip_click=False,
                stake_input_prefill=False,
                verification_level="open_only",
                transport="iframe_cdp_dom",
                last_verified=None,
                notes=(
                    "Mimo klasifikovaných športov a rodín v `surebet/bookmakers/monacobet/mapping.py` "
                    "len otvorenie portálu `kurzy.monacobet.sk` bez kliknutia na tiket."
                ),
            )
        )

    return tuple(entries)


SUPPORT_ENTRIES: tuple[SupportEntry, ...] = _build_entries()

_INDEX: dict[tuple[str, str, str], SupportEntry] = {
    (e.bookmaker, e.sport, e.market_family): e for e in SUPPORT_ENTRIES
}


def is_helper_compatible(helper_version: str | None) -> dict[str, Any]:
    """Overí kompatibilitu verzie lokálneho pomocníka s touto maticou."""
    min_match = _SEMVER_RE.match(HELPER_MIN_VERSION)
    min_tuple = tuple(int(x) for x in min_match.groups()) if min_match else (1, 0, 0)
    if not isinstance(helper_version, str) or not helper_version.strip():
        return {
            "compatible": False,
            "reason": "missing_helper_version",
            "helper_version": None,
            "min_version": HELPER_MIN_VERSION,
        }
    ver = helper_version.strip()
    m = _SEMVER_RE.match(ver)
    if not m:
        return {
            "compatible": False,
            "reason": "invalid_helper_version",
            "helper_version": ver,
            "min_version": HELPER_MIN_VERSION,
        }
    parts = tuple(int(x) for x in m.groups())
    if parts[0] != HELPER_COMPATIBLE_MAJOR:
        return {
            "compatible": False,
            "reason": "incompatible_major_version",
            "helper_version": ver,
            "min_version": HELPER_MIN_VERSION,
        }
    if parts < min_tuple:
        return {
            "compatible": False,
            "reason": "helper_version_too_old",
            "helper_version": ver,
            "min_version": HELPER_MIN_VERSION,
        }
    return {
        "compatible": True,
        "reason": None,
        "helper_version": ver,
        "min_version": HELPER_MIN_VERSION,
    }


def lookup_support(
    bookmaker: str,
    sport: str | None = None,
    market_family: str | None = None,
    *,
    market_key: str | None = None,
    market_name: str | None = None,
    type_id: str | None = None,
) -> dict[str, Any]:
    """Vráti najpresnejšiu položku podpory pre `(bookmaker, sport, market_family)`."""
    book = str(bookmaker or "").strip()
    norm_sport = normalize_sport(sport)
    if market_family:
        norm_family = normalize_market_family(market_family, market_name=market_name, type_id=type_id)
    else:
        norm_family = normalize_market_family(market_key, market_name=market_name, type_id=type_id)

    entry = _INDEX.get((book, norm_sport, norm_family))
    matched_rule = "exact"
    if entry is None and norm_sport != "*":
        entry = _INDEX.get((book, "*", norm_family))
        matched_rule = "sport_wildcard"
    if entry is not None:
        out = entry.as_dict()
        out["requested_sport"] = norm_sport
        out["requested_market_family"] = norm_family
        out["matched_rule"] = matched_rule
        return out

    if book in CANONICAL_BOOKMAKERS:
        transport = (
            "iframe_cdp_dom" if book == "MonacoBetSK"
            else "guest_search_dom" if book in ("Stake", "TipsportSK")
            else "direct_url_only"
        )
        fallback = SupportEntry(
            bookmaker=book,
            sport=norm_sport,
            market_family=norm_family,
            open=True,
            prefill=False,
            verify=False,
            hud_verify=False,
            profile_empty_slip_click=False,
            stake_input_prefill=False,
            verification_level="open_only",
            transport=transport,
            last_verified=None,
            notes="Neklasifikovaný alebo neoverený trh; len otvorenie zápasu a ručná kontrola.",
        )
        out = fallback.as_dict()
        out["requested_sport"] = norm_sport
        out["requested_market_family"] = norm_family
        out["matched_rule"] = "other_market_open_only"
        return out

    fallback = SupportEntry(
        bookmaker=book,
        sport=norm_sport,
        market_family=norm_family,
        open=False,
        prefill=False,
        verify=False,
        hud_verify=False,
        profile_empty_slip_click=False,
        verification_level="unverified",
        transport="manual",
        last_verified=None,
        notes="Stávkovka nie je v podpornej matici pomocníka.",
    )
    out = fallback.as_dict()
    out["requested_sport"] = norm_sport
    out["requested_market_family"] = norm_family
    out["matched_rule"] = "unknown_bookmaker"
    return out


def summarize_opportunity_support(
    legs: Sequence[Mapping[str, Any]],
    sport: str | None = None,
    market_key: str | None = None,
) -> dict[str, Any]:
    """Zhrnutie podpory predvyplnenia cez všetky nohy jednej arbitrážnej príležitosti."""
    leg_results: list[dict[str, Any]] = []
    for leg in legs or ():
        if not isinstance(leg, Mapping):
            continue
        book = str(leg.get("bookmaker") or "")
        leg_sport = leg.get("sport") or sport
        leg_market_key = leg.get("market_key") or leg.get("canonical_market") or market_key
        leg_family = leg.get("market_family")
        res = lookup_support(
            book,
            sport=str(leg_sport) if leg_sport is not None else None,
            market_family=str(leg_family) if leg_family is not None else None,
            market_key=str(leg_market_key) if leg_market_key is not None else None,
            market_name=str(leg["market_name"]) if leg.get("market_name") is not None else None,
            type_id=str(leg["type_id"]) if leg.get("type_id") is not None else None,
        )
        leg_results.append(res)

    if not leg_results:
        return {
            "matrix_version": MATRIX_VERSION,
            "level": "unsupported",
            "all_open": False,
            "all_prefill": False,
            "all_verify": False,
            "all_hud_verify": False,
            "any_prefill": False,
            "legs": [],
        }

    all_open = all(r["open"] for r in leg_results)
    all_prefill = all(r["prefill"] for r in leg_results)
    all_verify = all(r["verify"] for r in leg_results)
    all_hud_verify = all(r["hud_verify"] for r in leg_results)
    any_prefill = any(r["prefill"] for r in leg_results)

    if all_open and all_prefill and all_verify and all_hud_verify:
        level = "full"
    elif any_prefill:
        level = "partial"
    elif all_open:
        level = "open_only"
    else:
        level = "unsupported"

    return {
        "matrix_version": MATRIX_VERSION,
        "level": level,
        "all_open": all_open,
        "all_prefill": all_prefill,
        "all_verify": all_verify,
        "all_hud_verify": all_hud_verify,
        "any_prefill": any_prefill,
        "legs": leg_results,
    }


def export_matrix(
    *,
    bookmaker: str | None = None,
    sport: str | None = None,
    market_family: str | None = None,
    market_key: str | None = None,
) -> dict[str, Any]:
    """Exportuje celú (alebo filtrovanú) verzovanú maticu podpory ako čistý JSON dict."""
    book_filter = bookmaker.strip() if isinstance(bookmaker, str) and bookmaker.strip() else None
    sport_filter = normalize_sport(sport) if isinstance(sport, str) and sport.strip() else None
    family_filter = (
        normalize_market_family(market_family or market_key)
        if (isinstance(market_family, str) and market_family.strip())
        or (isinstance(market_key, str) and market_key.strip())
        else None
    )

    filtered: list[dict[str, Any]] = []
    for entry in SUPPORT_ENTRIES:
        if book_filter and entry.bookmaker != book_filter:
            continue
        if sport_filter and sport_filter != "*" and entry.sport not in ("*", sport_filter):
            continue
        if family_filter and entry.market_family != family_filter:
            continue
        filtered.append(entry.as_dict())

    out: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "version": MATRIX_VERSION,
        "helper_min_version": HELPER_MIN_VERSION,
        "helper_compatible_major": HELPER_COMPATIBLE_MAJOR,
        "bookmakers": list(CANONICAL_BOOKMAKERS),
        "sports": list(CANONICAL_SPORTS),
        "market_families": list(MARKET_FAMILIES),
        "profile_empty_slip_click_default": PROFILE_EMPTY_SLIP_CLICK_DEFAULT,
        "stake_input_prefill_default": STAKE_INPUT_PREFILL_DEFAULT,
        "entries": filtered,
    }
    if book_filter:
        out["match"] = lookup_support(
            book_filter,
            sport=sport_filter,
            market_family=family_filter,
            market_key=market_key,
        )
    return out
