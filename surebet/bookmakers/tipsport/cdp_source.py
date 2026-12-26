"""CDP zber Tipsportu (PREMATCH) na strane zberača: preklad uploadov `tools/bet365-cdp/tipsport.mjs`
do dávok kontraktu `surebet-odds/1`. Zdroj `prematch-cdp`, identita `TipsportSK` (rodina `Tipsport`).

Vrstvy pozorovania (všetky pasívne, zverejnená ponuka v karte prehliadača):

  zoznam  `POST /rest/offer/v2/offer` – objavenie zápasov + čiastočné ceny (riadky `oppsTab` buniek)
  pohľad  `POST /rest/offer/v3/offer` – jeden `matchView` naprieč zápasmi; rovnaký bunkový formát
  detail  `GET  /rest/offer/v3/matches/<id>` – úplná štruktúra trhov zápasu (tabuľky/boxy/bunky)

Zlučovanie je **cell-exact** (bunka = `(match_id, event_id, opp_id)`; archív 16. 11. dokazuje
rovnaké `eventId` v detaile aj v2/v3 pohľade):

  * Každá bunka nesie vlastný dôkaz: `request_started_at` (kotva začiatku požiadavky z obálky),
    `captured_at` (prijatie odpovede), cenu, dostupnosť a kanál. Čas potvrdenia je
    `request_started_at`; pri starých uploadoch bez obálky len `captured_at` a dôkaz je označený
    `legacy` (slabšia autorita – shared validator ho nemá čítať ako kotvený).
  * Preteky `request_started_at` vs `captured_at`: pomalý detail a rýchly pohľad sa prekrývajú.
    Vyhráva dôkaz s neskorším started; pri neznámom started sa porovnáva captured. Pri rovnakom
    started pohľadu a detailu má prednosť nedostupnosť, potom pohľad. Starší started nesmie
    vrátiť cenu späť ani pri neskoršom capture (requeue).
  * Čiastočné vrstvy (v2/v3 pohľady) sú striktne aditívne per bunka: novšia odpoveď bez riadku
    zápasu NIKDY nemaže trh ani neobnovuje iné bunky. Prázdna bunka (`null` alebo nulová výplň
    `id:0, eventId:0`) nie je dôkaz – nemá natívnu identitu, nenesie ani suspensiu.
  * Len autoritatívny úplný detail nahrádza vo svojom rozsahu: úplnosť dokazuje
    `GROUP_ALL ⊆ eventTables` (+ negatívny signál `countEventTables`); detail bez tohto dôkazu
    zlúči bunky, ale nič nemaže a `complete` netvrdí. Detail so started pred čerstvým čiastkovým
    dôkazom zachová novo potvrdené bunky prehľadu (C5 poradie). Vymazané trhy majú tombstone:
    oneskorený starý detail ich neznovuzrodení.
  * Hlavička zápasu (zoznam bez buniek) nikdy nepotvrdzuje žiadny trh.
  * Trh je čerstvý len tak, ako jeho najmenej potvrdená bunka (`confirmed_at` = MINIMUM per-cell
    časov): chýbajúci kolega výberu sa nikdy nestane akčným cez razítko odpovede.
  * Explicitná suspensia (`active`/`bettingEnabled` false) je presný stav bunky; neznáma
    dostupnosť (pole chýba) ostáva v per-cell dôkaze ako `None`, nikdy sa nedoplňa.
  * Roly, labely a štruktúra trhov pochádzajú z detailu a sú stabilné naprieč čerstvými bulk
    cenami. Oneskorený detail smie doplniť iba jednoznačne spárovanú identitu; nikdy cenu
    ani čas potvrdenia. Trhy známe len z pohľadov sa klasifikujú z vlastných buniek.

Obálka uploadu: zberač posiela v `item.body` JSON `tipsport-cdp-upload/1` (`request_started_at`,
`captured_at`, `kind`, `scope`, `payload`) aj pri GET – brána hlavičky nestíska. Malformovaná nová
obálka je odmietnutie `bad_envelope` (fail closed). Staré uploady (bez obálky, surové telo alebo
`body=None`) sa prijímajú konzervatívne: neznámy started = slabšia autorita.

Žiadna substitúcia tretích strán: `via` iné než prázdne je odmietnutie `third_party_origin` –
rovnaké natívne ID u inej značky nedokazuje rovnaké ceny ani oprávnenie (Chance je len rodina,
nie nezávislý svedok). SRL/simulácie sa filtrujú pri objavovaní (schválená výnimka), počítadlo
je v telemetrii.

Politika čerstvosti: zdieľaná `PrematchFreshnessPolicy` – nie vlastná konštanta; exportné
`max_age` = `effective_candidate_max_age(PREMATCH_MAX_AGE_SEC)` (300 s v oboch režimoch).
"""
from __future__ import annotations

import json
import math
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass, replace
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlparse

from ...ingestion.adapter import BatchBuilder, Item, Same, market_times
from ...ingestion.contract import (Batch, CLOSED, Coverage, Fixture, Health, OPEN, SUSPENDED,
                                   market_confirmed_at, market_min_multiple, selection_min_multiple)
from ...ingestion.bridge import _fixture_reason, _rows as bridge_rows
from ...ingestion.freshness import DEFAULT_PREMATCH_POLICY, PrematchFreshnessPolicy
from . import INFO, mapping, native_detail
from .structure_manifest import StructureManifest
from .hub_source import HEALTH_TTL, PREMATCH_MAX_AGE_SEC

SITE = "tipsport"
HOSTS = ("tipsport.sk",)
SOURCE = "prematch-cdp"
# Opt-in perzistencie štrukturálneho manifestu: brána predáva `state_dir`/`generation` len stránkam
# s touto vlajkou; bez nej dostáva zdroj presne starý konštruktor a žiadny súbor sa neotvorí.
PERSIST_STRUCTURE = True


ENVELOPE_SCHEMA = "tipsport-cdp-upload/1"

_LIST_SUFFIX = "/rest/offer/v2/offer"
_BULK_SUFFIX = "/rest/offer/v3/offer"
_DETAIL_MARK = "/rest/offer/v3/matches/"
_SKIP_MARKERS = ("__surebet_blocked", "__surebet_state")
_PRUNE_AGE = 6 * 3600.0                     # zápasy so štartom viac než 6 h pred posledným capture (ako synottip/stake/doxxbet)
# Samotné potvrdenie trhu ide von hneď ako `market_confirmed` (bez prestavby a bez celého zápasu).
# Zmena hlavičky bez vplyvu na fázu (názov, súťaž, počet tabuliek…) prestaví zápas najviac raz
# za minútu: každá prestavba znamená odoslanie celého zápasu, čo pri ~45 tis. trhoch zahltilo bránu.
_CONTENT_COALESCE_SEC = 60.0
# Horizont „blížiacej sa expirácie" pre plánovacie počty `dk`: obnova má dobehnúť skôr,
# než kurz prekročí max_age; nie je to nová platnosť kurzu, len cieľový predstih plánovača.
_PLAN_LEAD_SEC = 120.0
_REVIEW_REFRESH_SEC = 30.0     # recompute market_review najviac 1×/30 s (full scan trhov mimo zámku)
_PRICE_FIELDS = ("price", "enabled", "winning", "date_closed")
_IDENTITY_FIELDS = ("label", "name", "type")

_CH_V2 = "v2/offer"
_CH_BULK = "v3/offer"
_CH_DETAIL = "v3/matches"

_OP_FOR_CHANNEL = {_CH_DETAIL: "detail", _CH_BULK: "view", _CH_V2: "discovery"}

_SRL_RE = re.compile(r"\bSRL\b|simulated reality", re.IGNORECASE)


def _payload(data: object) -> dict | None:
    """`data` položky ako objekt alebo JSON text; inak None (volajúci rozlíši dôvod)."""
    if isinstance(data, dict):
        return data
    if isinstance(data, (str, bytes)):
        try:
            parsed = json.loads(data)
        except (ValueError, UnicodeDecodeError):
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _time(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        f = float(value)
    except OverflowError:
        return None
    return f if math.isfinite(f) and f > 0 else None


def _safe_price(odd: object) -> float | None:
    if isinstance(odd, bool) or not isinstance(odd, (int, float)):
        return None
    try:
        f = float(odd)
    except OverflowError:
        return None
    return f if math.isfinite(f) and f > 1 else None


def _seq(value: object) -> list[Any] | tuple[Any, ...]:
    return value if isinstance(value, (list, tuple)) else ()


def _num(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and abs(value) < 10**30 else None


def _is_srl(meta: Mapping[str, Any]) -> bool:
    """SRL/virtuálne simulácie: schválená výnimka z Collect all – filtrujú sa pri objavovaní."""
    return any(_SRL_RE.search(str(meta.get(key) or "")) for key in ("competition", "name", "super_sport"))


# ---------------------------------------------------------------------- obálka uploadu

def _envelope(body: object) -> tuple[dict | None, str | None]:
    """`item.body` -> (obálka, chyba). Nový tvar je JSON aj pri GET; staré telo = `(None, None)`.

    `(None, kód)` znamená malformovanú novú obálku – volajúci musí odmietnuť (fail closed).
    """
    if body is None:
        return None, None
    raw = body
    if isinstance(raw, (str, bytes)):
        try:
            raw = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            return None, "bad_envelope"                # string, ktorý nie je JSON, nie je staré telo
    if not isinstance(raw, Mapping):
        return None, "bad_envelope"
    if "schema" not in raw:
        return None, None                              # staré surové telo požiadavky (POST payload)
    if raw.get("schema") != ENVELOPE_SCHEMA:
        return None, "bad_envelope"
    if _time(raw.get("request_started_at")) is None:
        return None, "bad_envelope"
    if not isinstance(raw.get("kind"), str) or not raw.get("kind"):
        return None, "bad_envelope"
    payload = raw.get("payload")
    if payload is not None and not isinstance(payload, Mapping):
        return None, "bad_envelope"
    return dict(raw), None


def _scope_of(envelope: Mapping[str, Any] | None, payload: Mapping[str, Any] | None) -> dict:
    """Natívny rozsah objavovania: z obálky, inak odvodený zo surového tela požiadavky."""
    if envelope is not None and isinstance(envelope.get("scope"), Mapping):
        return dict(envelope["scope"])
    if payload:
        if isinstance(payload.get("type"), str):
            return {"op": _CH_V2, "type": payload.get("type"), "id": _num(payload.get("id")),
                    "page": _num(payload.get("page")) or 1, "limit": _num(payload.get("limit")),
                    "continuation": bool(payload.get("continuation"))}
        filters = payload.get("matchViewFilters")
        if isinstance(filters, list) and filters and isinstance(filters[0], Mapping):
            first = filters[0]
            ids = [_num((f.get("id") or {}).get("superSportId"))
                   for f in filters if isinstance(f, Mapping) and isinstance(f.get("id"), Mapping)]
            return {"op": _CH_BULK, "match_view": first.get("matchView"),
                    "super_sport_ids": [i for i in ids if i is not None]}
        # Najstarší tvar zberača: {"matchView":…,"sports":[…]} priamo.
        if isinstance(payload.get("matchView"), str):
            return {"op": _CH_BULK, "match_view": payload.get("matchView"),
                    "super_sport_ids": [i for i in _seq(payload.get("sports")) if type(i) is int]}
    return {}


# ---------------------------------------------------------------------- natívne parsrovanie

def _meta(match: Mapping[str, Any], match_id: int, fallback: str | None) -> dict:
    """Meta zápasu pre `mapping.fixture` – rovnaké kľúče, aké skladá `prematch._match_meta` (+ `in_live`)."""
    home, away = native_detail._team(match, "homeParticipants"), native_detail._team(match, "visitingParticipants")
    out = {
        "match_id": match_id,
        "name": match.get("nameFull") if isinstance(match.get("nameFull"), str) else "",
        "competition": match.get("competition") if isinstance(match.get("competition"), str) else None,
        "competition_id": _num(match.get("competitionId")),
        "competition_annual_id": _num(match.get("competitionAnnualId")),
        "super_sport_id": _num(match.get("superSportId")),
        "sport_id": _num(match.get("sportId")),
        "sport": match.get("sport") if isinstance(match.get("sport"), str) else None,
        "super_sport": (match.get("superSport") if isinstance(match.get("superSport"), str) else None) or fallback,
        "date_closed": match.get("dateClosed") if isinstance(match.get("dateClosed"), str) else None,
        "url": match.get("url") if isinstance(match.get("url"), str) else None,
        "declared_markets": _num(match.get("countEventTables")),
        "in_live": match.get("inLive") if isinstance(match.get("inLive"), bool) else None,
        "ended": match.get("ended") if isinstance(match.get("ended"), bool) else None,
        "postponed": any(match.get(k) is True for k in ("postponed", "canceled", "cancelled", "abandoned")),
        "match_offer_type": match.get("matchOfferType") if isinstance(match.get("matchOfferType"), str) else None,
        "connect_to_live_score": match.get("connectToLiveScore") if isinstance(match.get("connectToLiveScore"), bool) else None,
        "has_live_score": bool(match.get("liveScore")) if ("liveScore" in match or "matchOfferType" in match) else None,
    }
    if not out["name"]:
        home_name = match.get("participantHome") if isinstance(match.get("participantHome"), str) else None
        away_name = match.get("participantVisiting") if isinstance(match.get("participantVisiting"), str) else None
        if home_name and away_name:
            out["name"] = f"{home_name} - {away_name}"
    sides = mapping._teams(out["name"])
    out["participant_conflict"] = any(
        isinstance(match.get(field), str) and match[field] and match[field].strip() != side
        for field, side in zip(("participantHome", "participantVisiting"), sides))
    if home or away:
        out["native_teams"] = (home, away)
        if (any(t and t[0] != side for t, side in zip((home, away), sides))
                or (home and away and home[1] and home[1] == away[1])):
            out["participant_conflict"] = True
    return out


def _absent_cell(opp: object) -> bool:
    """Prázdna bunka: JSON `null` alebo nulová výplň – nemá identitu, nenesie žiadny dôkaz."""
    if opp is None:
        return True
    if not isinstance(opp, Mapping):
        return False
    return (_num(opp.get("id")) == 0 and _num(opp.get("eventId")) == 0
            and opp.get("label") == "" and opp.get("odd") == 1 and opp.get("bettingEnabled") is False)


def _offer_cell(opp: Mapping[str, Any]) -> dict | None:
    """Bunka v2/v3 riadku -> interná podoba; None, ak bunka nemá natívnu identitu (preskočí sa)."""
    opp_id, event_id = _num(opp.get("id")), _num(opp.get("eventId"))
    if opp_id is None or event_id is None or opp_id <= 0 or event_id <= 0:
        return None
    price = _safe_price(opp.get("odd"))
    enabled = opp.get("bettingEnabled")
    return {"opp_id": opp_id, "event_id": event_id, "price": price,
            "enabled": enabled if isinstance(enabled, bool) else None,   # tri-stav: neznáme ≠ zámok
            "label": str(opp.get("label")) if opp.get("label") is not None else "",
            "name": str(opp.get("label")) if opp.get("label") is not None else "",
            "type": str(opp.get("type")) if opp.get("type") is not None else None,
            "winning": None,
            "date_closed": opp.get("dateClosed") if isinstance(opp.get("dateClosed"), str) else None}


@dataclass(frozen=True, slots=True)
class _Binding:
    fixture: tuple
    team_ids: tuple
    conflict: bool
    prematch: bool

    def differs(self, other: _Binding, *, check_phase: bool = True) -> bool:
        # Pohľad nemusí niesť ID účastníkov. Ak ich nesú obe odpovede, musia súhlasiť.
        if check_phase and self.prematch != other.prematch:
            return True
        return self.conflict or other.conflict or any(
            a is not None and b is not None and a != b
            for a, b in zip(self.fixture + self.team_ids, other.fixture + other.team_ids))


def _binding(meta: Mapping[str, Any]) -> _Binding:
    """Hlavička konkrétnej odpovede pred zlúčením s predchádzajúcimi hodnotami."""
    teams = meta.get("native_teams") or (None, None)
    return _Binding((meta.get("super_sport_id"), meta.get("competition_id"), meta.get("competition_annual_id"),
                     meta.get("name"), _start_ts(meta)),
                    tuple(t[1] if t else None for t in teams), bool(meta.get("participant_conflict")),
                    meta.get("in_live") is False and not meta.get("ended") and not meta.get("postponed"))


def _current_binding(state: dict) -> _Binding:
    return _binding({**state["meta"], "native_teams": state.get("native_teams")})


_WINNERS = ("WINNER_3W-1/1", "WINNER_2W-1/1")
_WIN_TYPES = {"1": "1", "0": "x", "2": "2", "10": "1x", "02": "x2", "12": "12"}


def _winner_state_valid(cell: dict) -> bool:
    # Zámok dvojitej šance je lokálny. Pri základnom víťazovi potrebujeme
    # aj použiteľného svedka pre orientáciu závislých trhov.
    return (cell["enabled"] is True and cell["price"] is not None
            or cell["label"] in ("10", "02", "12") and cell["enabled"] is False)


def _same_selection(detail: dict, view: dict, entry: dict, binding: _Binding) -> bool:
    """Tá istá kontrola v oboch poradiach. V3 môže vynechať súťaž a ročník."""
    offered = view["binding"]
    sport, _, _, name, start = offered.fixture
    if (not binding.prematch or not all(binding.fixture) or binding.differs(offered)
            or not sport or not name or not start
            or (view["channel"] == _CH_V2 and not all(offered.fixture))
            or not detail["date_closed"] or detail["date_closed"] != view["date_closed"]):
        return False
    stat, code = entry["event_stat_id"], view["view"]
    label, kind = view["label"], view["type"]
    if stat in _WINNERS:
        if (code != "WINNER_WHOLE_MATCH" or label != detail["label"] or label not in _WIN_TYPES
                or kind != _WIN_TYPES[label] or (stat == "WINNER_2W-1/1" and label not in ("1", "2"))):
            return False
        return _winner_state_valid(view)
    if (not label or label != detail["name"] or not kind or view["enabled"] is None
            or (view["enabled"] and view["price"] is None)):
        return False
    if stat in ("ASIAN_TOTAL-1/1", "ASIAN_TOTAL-1/2"):
        spec = mapping._OFFER_TOTAL_VIEWS.get(code)
        if (not spec or spec[0] != (mapping.MATCH if stat == "ASIAN_TOTAL-1/1" else "half1")
                or mapping.sport(sport)[0] not in spec[2]):
            return False
        return (label, kind) in ((f"Menej ako {spec[1]}", "u"), (f"Viac ako {spec[1]}", "o"))
    if (stat, code) in (("DRAW_NO_BET-1/1", "DRAW_NO_BET"), ("WINNER_3W-1/2", "WINNER_FIRST_GAME_PART")):
        home, away = mapping._teams(name)
        return (kind == "1" and label == home or kind == "2" and label == away
                or code == "WINNER_FIRST_GAME_PART" and kind == "x" and label == "Remíza")
    return False


def _late_identity(state: dict, entry: dict, cells: dict, binding: _Binding, complete: bool,
                   started: float | None) -> None:
    """Volá sa len pre prijatú verziu štruktúry, pred unionom neúplných detailov."""
    upgrades = {}
    for oid in entry["opps"]:
        current = state["cells"].get(oid)
        native = cells.get(oid)
        if (not current or current.get("ambiguous") or current["event_id"] != entry["event_id"]
                or not native or native.get("ambiguous") or native["event_id"] != entry["event_id"]):
            entry["identity_issue"] = "chýbajúca bunka alebo konflikt eventId výberu"
            return
        if current["channel"] == _CH_DETAIL:
            continue
        legacy = started is None and current["started"] is None
        available = (_winner_state_valid(native) if entry["event_stat_id"] in _WINNERS
                     else native["enabled"] is True and native["price"] is not None)
        if (not complete or (started is None) != (current["started"] is None) or not available
                or binding.differs(_current_binding(state))
                or not _same_selection(native, current, entry, binding)):
            entry["identity_issue"] = "nepotvrdená zhoda oneskoreného detailu s pohľadom"
            return
        if not legacy:  # Bez kotvy sa mená z oneskoreného detailu nedopĺňajú.
            upgrades[oid] = _identity(native, started, 2)
    # Ceny, časy, dostupnosť aj pôvod ostávajú výhradne v state["cells"].
    state["identity"].update(upgrades)


def _identity(cell: dict, key: float, rank: int) -> dict:
    return {"label": cell["label"], "name": cell["name"], "type": cell["type"],
            "date_closed": cell["date_closed"], "key": key, "rank": rank}


def _invalidate_market(state: dict, event_id: int, key: float) -> None:
    """Rozpor patrí trhu aj bez detailu. Odvolať ho môže až novší úplný detail."""
    conflicts = state["market_conflicts"]
    conflicts[event_id] = max(key, conflicts.get(event_id, -math.inf))
    state["touched"] = None
    state["dirty"] = state["urgent"] = True


def _quote_conflict(old: dict, cell: dict, key: float) -> bool:
    """Čas prijatia ani kanál neurčujú poradie cien a dostupnosti pri rovnakej kotve."""
    return (key == _order_key(old)
            and (cell["price"], cell["enabled"]) != (old["price"], old["enabled"]))


def _check_detail_overlap(state: dict, cells: dict, key: float) -> bool:
    """Starší alebo súbežný detail môže odhaliť kolíziu aj bez zápisu buniek."""
    conflict = False
    for oid, cell in cells.items():
        old = state["cells"].get(oid)
        if not old:
            continue
        same_start = old["channel"] == _CH_DETAIL and _order_key(old) == key
        if (old["event_id"] != cell["event_id"] or cell.get("ambiguous") or _quote_conflict(old, cell, key)
                or (same_start and any(old[k] != cell[k] for k in _IDENTITY_FIELDS + ("date_closed", "winning")))):
            conflict = True
            for event_id in (old["event_id"], cell["event_id"]):
                _invalidate_market(state, event_id, max(key, _order_key(old)))
    return conflict


def _detail_evidence(match: Mapping[str, Any]) -> dict[int, dict]:
    """Per-cell dôkaz detailu priamo zo surového tela: presná trojstavová dostupnosť (`active`).

    shortcut: štruktúru trhov parsuje `native_detail.parse_detail`; tu sa číta len dostupnosť
    a cena buniek, ktoré `native_detail` splošťuje – upgrade: trojstav priamo v native_detail.
    """
    out: dict[int, dict] = {}
    for table in _seq(match.get("eventTables")):
        if not isinstance(table, Mapping):
            continue
        for box in _seq(table.get("boxes")):
            if not isinstance(box, Mapping):
                continue
            for cell in _seq(box.get("cells")):
                if not isinstance(cell, Mapping):
                    continue
                opp_id, event_id = _num(cell.get("id")), _num(cell.get("eventId"))
                if opp_id is None or event_id is None or opp_id <= 0 or event_id <= 0:
                    continue
                if opp_id in out:
                    out[opp_id]["ambiguous"] = True
                    continue
                price = _safe_price(cell.get("odd"))
                active = cell.get("active")
                out[opp_id] = {"opp_id": opp_id, "event_id": event_id, "price": price,
                               "enabled": active if isinstance(active, bool) else None,
                               "label": str(cell.get("oppNumber")) if cell.get("oppNumber") is not None else "",
                               "name": str(cell.get("name")) if cell.get("name") is not None else "",
                               "type": None,
                               "winning": cell.get("winning") if isinstance(cell.get("winning"), bool) else None,
                               "date_closed": cell.get("dateClosed") if isinstance(cell.get("dateClosed"), str) else None}
    return out


def _offer_nodes(node: Mapping[str, Any], view: str | None, name: str | None):
    """Iteratívne `tabs`/`subTabs`: (uzol s annuals, matchView, názov záložky)."""
    out = []
    stack: list[tuple[Mapping[str, Any], str | None, str | None]] = [(node, view, name)]
    visited = 0
    while stack and visited < 50_000:
        cur, cur_view, cur_name = stack.pop()
        visited += 1
        node_view = cur.get("matchView") if isinstance(cur.get("matchView"), str) else cur_view
        node_name = cur.get("name") if isinstance(cur.get("name"), str) and cur.get("name") else cur_name
        if isinstance(cur.get("offerCompetitionAnnuals"), list) and cur["offerCompetitionAnnuals"]:
            out.append((cur, node_view, node_name))
        subs = [sub for sub in _seq(cur.get("subTabs")) if isinstance(sub, Mapping)]
        for sub in reversed(subs):
            stack.append((sub, node_view, node_name))
    return out


def _grid(data: Mapping[str, Any]):
    """Zoznam/pohľad: `(match_dict, view, tab_name, ss_id, ss_name)` pre každý riadok každého zápasu."""
    for ss in _seq(data.get("offerSuperSports")):
        if not isinstance(ss, Mapping):
            continue
        ss_id = _num(ss.get("id").get("superSportId")) if isinstance(ss.get("id"), Mapping) else _num(ss.get("id"))
        ss_name = ss.get("name") if isinstance(ss.get("name"), str) else None
        for tab in _seq(ss.get("tabs")):
            if not isinstance(tab, Mapping):
                continue
            for node, view, tab_name in _offer_nodes(tab, None, None):
                for annual in _seq(node.get("offerCompetitionAnnuals")):
                    if not isinstance(annual, Mapping):
                        continue
                    for match in _seq(annual.get("matches")):
                        if isinstance(match, Mapping) and _num(match.get("id")) is not None:
                            yield match, view, tab_name, ss_id, ss_name, annual


def _detail_completeness(match: Mapping[str, Any], tables_present: int) -> tuple[bool, str | None]:
    """Dôkaz úplnosti detailu: `GROUP_ALL ⊆ eventTables`; bez neho detail nie je autorita rozsahu."""
    tables = match.get("eventTables")
    if not isinstance(tables, list) or not tables or tables_present == 0:
        return False, "no_tables"
    groups = match.get("eventTableGroups")
    group_all = None
    if isinstance(groups, list):
        for group in groups:
            if isinstance(group, Mapping) and group.get("groupId") == "GROUP_ALL":
                group_all = group
                break
    if group_all is None:
        return False, "group_all_missing"
    declared = group_all.get("tableIds")
    if not isinstance(declared, list) or not declared:
        return False, "group_all_missing"
    present = {str(t.get("id")) for t in tables if isinstance(t, Mapping) and t.get("id") is not None}
    if not all(str(tid) in present for tid in declared):
        return False, "group_all_missing_tables"
    if any(not isinstance(t, Mapping) or not isinstance(t.get("boxes"), list) or not t["boxes"] or
           any(not isinstance(b, Mapping) or not isinstance(b.get("cells"), list) or not b["cells"] for b in t["boxes"])
           for t in tables):
        return False, "incomplete_structure"
    count = _num(match.get("countEventTables"))
    if count is not None and count > len(tables):
        return False, "count_shortfall"
    return True, None


# ---------------------------------------------------------------------- časové preteky

def _order_key(evidence: Mapping[str, Any]) -> float:
    """Poradový kľúč dôkazu: kotvený started, pri legacy len captured (horšia, ale jediná známa hranica)."""
    return evidence["started"] if evidence["started"] is not None else evidence["captured"]


def _newer(candidate: Mapping[str, Any], incumbent: Mapping[str, Any]) -> bool:
    """Pri rovnakej kotve nesmie pomalší detail oživiť bunku alebo vrátiť jej cenu."""
    ka, kb = _order_key(candidate), _order_key(incumbent)
    if ka != kb:
        return ka > kb
    if (candidate["started"] is not None and incumbent["started"] is not None
            and (candidate["channel"] == _CH_DETAIL) != (incumbent["channel"] == _CH_DETAIL)):
        active = candidate["enabled"] is True and candidate["price"] is not None
        was_active = incumbent["enabled"] is True and incumbent["price"] is not None
        if active != was_active:
            return not active
        return candidate["channel"] != _CH_DETAIL
    return candidate["captured"] > incumbent["captured"]


def _evidence(cell: Mapping[str, Any], *, started: float | None, captured: float,
              channel: str, view: str | None) -> dict:
    return {"opp_id": cell["opp_id"], "event_id": cell["event_id"], "price": cell["price"],
            "enabled": cell["enabled"], "label": cell.get("label") or "", "name": cell.get("name") or "",
            "type": cell.get("type"), "winning": cell.get("winning"), "date_closed": cell.get("date_closed"),
            "started": started, "captured": captured, "channel": channel, "view": view,
            "changed_at": captured, "ambiguous": bool(cell.get("ambiguous"))}


def _start_ts(meta: Mapping[str, Any]) -> float | None:
    """`date_closed` (ISO s časovým pásmom) -> unix čas; neplatný vstup ostáva neznámy."""
    stamp = meta.get("date_closed")
    if not isinstance(stamp, str) or not stamp:
        return None
    from datetime import datetime
    try:
        parsed = datetime.fromisoformat(stamp)
        if parsed.tzinfo is not None:
            ts = parsed.timestamp()
            return ts if math.isfinite(ts) else None
        return None
    except (ValueError, OverflowError, OSError):
        return None


def _same_content(old: Fixture, new: Fixture) -> bool:
    """Časy potvrdenia idú zvlášť. Nealokuj dve kópie každého nezmeneného trhu."""
    if len(old.markets) != len(new.markets) or replace(
            old, confirmed_at=new.confirmed_at, markets=new.markets) != new:
        return False
    for a, b in zip(old.markets, new.markets):
        if a is b or a == b:
            continue
        if a.confirmed_at is None or b.confirmed_at is None or replace(a, confirmed_at=b.confirmed_at) != b:
            return False
    return True


def _phase(meta: Mapping[str, Any], now: float) -> tuple[str, str]:
    """Fáza zápasu pre `Fixture.status`: fail-closed.

    OPEN len pri explicitnom `inLive=false` v hlavičke a neprebehnutom začiatku;
    `ended=true` alebo začatý zápas = CLOSED (LIVE odberá receiver, nie tento zdroj);
    všetko ostatné (inLive=true/None – archív ukazuje true aj na prematch, takže to nedokazuje
    fázu; neznámy ended; neznámy štart) = SUSPENDED: zápas sa zbiera pre diagnostiku,
    ale nevojde do arbitráže ani cielenej verifikácie.
    """
    ended = meta.get("ended")
    start = _start_ts(meta)
    if ended is True:
        return CLOSED, "ended=true"
    if meta.get("postponed"):
        return SUSPENDED, "postponed/cancelled"
    in_live = meta.get("in_live")
    if start is not None and start <= now:
        return CLOSED, f"started {start:.0f} <= {now:.0f}"
    if in_live is False and start is not None:
        return OPEN, "inLive=false, nezačatý"
    bits = [f"inLive={in_live!r}"]
    if ended is not True:
        bits.append(f"ended={ended!r}")
    if start is None:
        bits.append("štart neznámy")
    return SUSPENDED, "nejednoznačná fáza (" + ", ".join(bits) + ")"


class CaptureSource:
    """Preklad uploadov CDP zberača do kontraktu; vládne ho brána (jeden zámer vlákien)."""

    info = INFO

    def __init__(self, clock: Callable[[], float] = time.time,
                 freshness: PrematchFreshnessPolicy | None = None,
                 *, state_dir: str | None = None, generation: int | None = None) -> None:
        self._clock = clock
        self._lock = threading.RLock()
        self._builder = BatchBuilder(INFO.bookmaker, SOURCE, clock)
        self._policy = freshness or DEFAULT_PREMATCH_POLICY
        self._ttl = self._policy.effective_candidate_max_age(PREMATCH_MAX_AGE_SEC)
        # Hints-only manifest: len scheduling/diagnostika, nikdy emisia/klasifikácia/pečiatky.
        # Bez state_dir+generation (denied stránky, testy, stará brána) je čisto in-memory.
        self._manifest = StructureManifest(state_dir, generation)
        self._fixtures: dict[str, dict[str, Any]] = {}   # eid -> interný stav zápasu
        self._accepted = 0
        self._rejected: Counter[str] = Counter()
        self._filtered_srl = 0
        self._last_accept_at: float | None = None
        self._last_error: str | None = None
        self._scopes: dict[str, dict] = {}               # posledné natívne rozsahy objavovania podľa op
        self._view_last_at: dict[tuple[str, int | None], float] = {}  # posledný order_key (view, ss_id) v v3/offer
        self._exported = False
        self._exports: Counter[str] = Counter()          # prestavby podľa dôvodu + lacné posuny časov
        self._mutations = 0                              # každá zmena stavu zápasov (cache market_review)
        self._review_cache: dict[int, tuple[int, float, list[dict[str, Any]]]] = {}

    # ------------------------------------------------------------------------ vstup
    def accept(self, item: Mapping[str, Any]) -> str | None:
        """None = spotrebované; str = stabilný kód odmietnutia. Zlý vstup nikdy nehádže."""
        try:
            if not isinstance(item, Mapping):
                return self._reject("parse_error")
            url = str(item.get("url") or "")
            if any(mark in url for mark in _SKIP_MARKERS):
                return None                              # hlásenie zberača, nie kurzy
            host = str(item.get("host") or "")
            origin = urlparse(url)
            if origin.scheme != "https" or origin.netloc not in ("www.tipsport.sk", "tipsport.sk") or origin.hostname != host:
                return self._reject("unknown_url")
            via = item.get("via")
            if via not in (None, ""):
                # Žiadna substitúcia: rovnaké natívne ID u inej značky nedokazuje rovnaké ceny
                # ani oprávnenie. Tretia strana nesmie vytvárať, meniť ani potvrdzovať ceny.
                return self._reject("third_party_origin")
            at = _time(item.get("captured_at"))
            if at is None or at > self._clock() + 300.0:
                return self._reject("bad_capture_time")
            envelope, error = _envelope(item.get("body"))
            if error:
                return self._reject(error)
            started = _time(envelope.get("request_started_at")) if envelope is not None else None
            if envelope is not None:
                env_captured = _time(envelope.get("captured_at"))
                if env_captured is None or env_captured != at or started > at:
                    return self._reject("bad_capture_time")
            data = _payload(item.get("data"))
            if data is None:
                return self._reject("not_json")
            payload = envelope.get("payload") if envelope is not None else _payload(item.get("body"))
            scope = _scope_of(envelope, payload)
            path = urlparse(url).path
            tail = path[len(_DETAIL_MARK):].strip("/") if path.startswith(_DETAIL_MARK) else ""
            if tail.isdigit():
                if scope:
                    if scope.get("op") != _CH_DETAIL:
                        return self._reject("identity_mismatch")   # obálka hovorí o inom type než URL
                    scope_id = str(scope.get("match_id") or "")
                    if scope_id and scope_id != tail:
                        return self._reject("identity_mismatch")
                return self._detail(path, tail, data, at, started)
            if path == _BULK_SUFFIX:
                if scope and scope.get("op") not in (None, _CH_BULK):
                    return self._reject("identity_mismatch")
                return self._offer(data, at, started, _CH_BULK, scope)
            if path == _LIST_SUFFIX:
                if scope and scope.get("op") not in (None, _CH_V2):
                    return self._reject("identity_mismatch")
                return self._offer(data, at, started, _CH_V2, scope)
            return self._reject("unknown_url")
        except Exception as exc:                          # noqa: BLE001 – zlá dávka nespadne
            return self._reject("parse_error", f"{type(exc).__name__}: {exc}")

    def _reject(self, code: str, error: str | None = None) -> str:
        with self._lock:
            self._rejected[code] += 1
            self._last_error = error or code
        return code

    def _accepted_at(self, at: float) -> None:
        with self._lock:
            self._accepted += 1
            self._mutations += 1
            # Requeued starší upload nesmie posunúť horizont prunovania dozadu.
            self._last_accept_at = at if self._last_accept_at is None else max(self._last_accept_at, at)

    # ------------------------------------------------------------------------ stav zápasu
    def _fx(self, eid: str) -> dict[str, Any]:
        state = self._fixtures.get(eid)
        if state is None:
            state = {"meta": None, "meta_key": -1.0, "meta_rank": -1, "start_ts": None,
                     "cells": {}, "v3_seen": {}, "identity": {},
                     "events": {}, "detail": None, "tombstones": {}, "dirty": True, "urgent": True,
                     "content": False, "export": None, "built_at": None, "token": None, "opps": None,
                     "mtimes": None, "identity_conflicts": 0, "market_conflicts": {}}
            self._fixtures[eid] = state
        return state

    def _apply_meta(self, state: dict, meta: dict, key: float, rank: int, eid: str = "") -> None:
        """Bohatšia alebo novšia hlavička vyhráva; samotná hlavička nikdy nepotvrdzuje trhy."""
        # Hlavička bez účastníkov neprebíja ich posledný dôkaz. Detail môže starú identitu odvolať.
        teams = meta.pop("native_teams", None)
        if (teams is not None or rank == 3) and (key, rank) >= state.get("teams_key", (-math.inf, 0)):
            if teams != state.get("native_teams"):
                state["dirty"] = state["urgent"] = state["content"] = True
            state["teams_key"], state["native_teams"] = (key, rank), teams
        if state["meta"] is None:
            state["meta"], state["meta_key"], state["meta_rank"] = meta, key, rank
            state["start_ts"] = _start_ts(state["meta"])
            state["urgent"] = True
        elif key >= state["meta_key"]:
            previous = state["meta"]
            state["meta"] = {**previous, **{k: v for k, v in meta.items() if v is not None}}
            for field in ("in_live", "ended", "date_closed", "postponed"):
                state["meta"][field] = meta.get(field)
            state["meta_key"], state["meta_rank"] = key, rank
            state["start_ts"] = _start_ts(state["meta"])
            if state["meta"] == previous:
                return
            now = self._clock()
            if (previous.get("date_closed") != state["meta"]["date_closed"]
                    or _phase(previous, now)[0] != _phase(state["meta"], now)[0]):
                state["urgent"] = True
            state["content"] = True
        else:
            return
        # Stráž identity manifestu: zmenená usporiadaná identita (matchId recycling, zamenení
        # účastníci) zahodí záznamy zápasu. Neúplná aktuálna identita nič nezahodí ani nepotvrdí.
        if eid and state["meta"] is not None and self._manifest.identity_status(eid, state["meta"]) == "mismatch":
            self._manifest.drop_fixture(eid)
        state["dirty"] = True

    def _conflict(self, eid: str, state: dict, key: float) -> None:
        """Rozpor neodvolá iná hlavička ani čiastková alebo rovnako stará odpoveď."""
        state["conflict_at"] = max(key, state.get("conflict_at", -math.inf))
        state["touched"] = None
        state["dirty"] = state["urgent"] = True
        self._manifest.drop_fixture(eid)

    def _apply_cell(self, state: dict, cell: dict, *, started: float | None, captured: float,
                    channel: str, view: str | None, eid: str = "") -> None:
        opp_id = cell["opp_id"]
        # Tombstone: trh vypadol z novšieho autoritatívneho detailu – starší dôkaz ho nesmie vrátiť.
        stone = state["tombstones"].get(cell["event_id"])
        key = started if started is not None else captured
        if stone is not None and key <= stone and cell["event_id"] not in (
                state["detail"]["structure"] if state["detail"] else ()):
            return
        ev = _evidence(cell, started=started, captured=captured, channel=channel, view=view)
        if channel != _CH_DETAIL:
            ev["binding"] = cell["binding"]
        old = state["cells"].get(opp_id)
        old_id = state["identity"].get(opp_id)
        detail = state["detail"]
        entry = detail["structure"].get(ev["event_id"]) if detail else None
        # Úplný detail vylučuje aj dovtedy nevidené trhy. Pre ne ešte nevznikol tombstone.
        if old is None and "last_complete" in state:
            last_key, last_capture = state["last_complete"]
            if key < last_key or (key == last_key and (channel != _CH_DETAIL or captured <= last_capture)):
                return
        if old is not None:
            if old["event_id"] != ev["event_id"]:
                if key < state.get("last_complete", (-math.inf, 0))[0]:
                    return
                # Obe väzby sú podozrivé aj pri opačnom poradí doručenia.
                state["identity_conflicts"] += 1
                old["ambiguous"] = True
                for event_id in (old["event_id"], ev["event_id"]):
                    _invalidate_market(state, event_id, max(key, _order_key(old)))
                self._manifest.drop_fixture(eid)
                return
            # Oneskorený legacy detail overil kódy, ale nedodal mená. Aj pri
            # rovnakej kotve porovnaj pohľad s pôvodným kódom ešte pred prepisom.
            if (channel != _CH_DETAIL and entry and old_id and old_id["rank"] == 1
                    and key >= _order_key(old) and opp_id in entry["opps"]
                    and not _same_selection(old_id, ev, entry, detail["binding"])):
                _invalidate_market(state, ev["event_id"], key)
                self._manifest.drop_fixture(eid)
                return
            # Pri rozpore vyberie _newer iba surový diagnostický záznam.
            if _quote_conflict(old, ev, key):
                _invalidate_market(state, ev["event_id"], key)
                self._manifest.drop_fixture(eid)
            if channel == _CH_BULK and view:
                vmap = state["v3_seen"].setdefault(opp_id, {})
                if key > vmap.get(view, -math.inf):
                    vmap[view] = key
            if not _newer(ev, old):
                if ((key, captured, channel) == (_order_key(old), old["captured"], old["channel"])
                        and any(old[k] != ev[k] for k in _IDENTITY_FIELDS + _PRICE_FIELDS + ("view",))):
                    old["ambiguous"] = True
                    _invalidate_market(state, old["event_id"], key)
                    self._manifest.drop_fixture(eid)
                return                                     # starší alebo rovnocenný dôkaz: nič nemení
        elif channel == _CH_BULK and view:
            vmap = state["v3_seen"].setdefault(opp_id, {})
            if key > vmap.get(view, -math.inf):
                vmap[view] = key
        urgent = old is None or any(old[k] != ev[k] for k in _PRICE_FIELDS)
        if old is not None and (old["price"], old["enabled"]) == (ev["price"], ev["enabled"]):
            ev["changed_at"] = old["changed_at"]           # obsah sa nezmenil – zostáva čas zmeny
        state["cells"][opp_id] = ev
        # Štrukturálna identita (label/name/type): najnovší dôkaz v poradí detail > pohľad.
        ident = _identity(ev, key, 2 if channel == _CH_DETAIL else 1)
        if old_id is None or ident["rank"] > old_id["rank"] or (
                ident["rank"] == old_id["rank"] and ident["key"] >= old_id["key"]):
            state["identity"][opp_id] = ident
            urgent = urgent or old_id is None or any(old_id[k] != ident[k] for k in _IDENTITY_FIELDS)
        event = state["events"].setdefault(ev["event_id"], {"view_opps": set(), "extra_opps": set()})
        event["view_opps"].add(opp_id)
        if channel != _CH_DETAIL:
            if not entry:
                # Pred príchodom detailu nesmie protirečivý kód potvrdiť ani
                # samostatný pohľad. Ďalší pohľad rozpor neodvoláva.
                if ((view == "WINNER_WHOLE_MATCH" and
                     (ev["label"] not in _WIN_TYPES or ev["type"] != _WIN_TYPES[ev["label"]]))
                        or (old and old["channel"] != _CH_DETAIL and
                            any(old[k] != ev[k] for k in ("view", "label", "type", "date_closed")))):
                    _invalidate_market(state, ev["event_id"], key)
                    self._manifest.drop_fixture(eid)
            elif opp_id not in entry["opps"]:
                event["extra_opps"].add(opp_id)
                _invalidate_market(state, ev["event_id"], key)
            elif old_id and old_id["rank"] == 2:
                # Pri starých obálkach bez časovej kotvy ani dátumu máme len presné meno.
                legacy = (started is None and detail["started"] is None and not ev["date_closed"]
                          and ev["label"] and ev["label"] == old_id["name"]
                          and (ev["price"], ev["enabled"]) == (old["price"], old["enabled"]))
                if not legacy and not _same_selection(old_id, ev, entry, detail["binding"]):
                    _invalidate_market(state, ev["event_id"], key)
                    # Od víťaza závisia aj roly iných trhov. Manifest kódy nepozná.
                    self._manifest.drop_fixture(eid)
        # Od posledného úplného mapovania vrátane kompaktných potvrdení (_patch nemení extra).
        # Zmena mien/kódov môže zmeniť aj roly INÉHO trhu cez mapping.fixture(known).
        touched = state.get("touched")
        if touched is not None:
            if (old is None or old_id is None or channel == _CH_DETAIL
                    or any((old_id[k] or old[k]) != (state["identity"][opp_id][k] or ev[k])
                           for k in ("label", "name"))
                    or (not (detail and ev["event_id"] in detail["structure"])
                        and (old["channel"], old["view"]) != (channel, view))):
                state["touched"] = None
            else:
                touched.add(ev["event_id"])
        if (old is not None and (old["channel"], old["view"]) != (ev["channel"], ev["view"])
                and not (detail and ev["event_id"] in detail["structure"])):
            state["content"] = True     # trh len z pohľadov berie názov a transport z najnovšej bunky
        state["dirty"] = True
        state["urgent"] = state["urgent"] or urgent
        # Štrukturálna stráž manifestu len pre pohľadové kanály: detail je autorita, ktorá
        # manifest sama učí (jej bunky nesmú protirečiť učeniu). Stráž nikdy nemení ceny,
        # štruktúru ani emisiu – len tombstonuje pasívny hint.
        if eid and channel != _CH_DETAIL:
            self._manifest.note_cell(eid, cell, key)

    # ------------------------------------------------------------------------ detail
    def _detail(self, path: str, eid: str, data: dict, at: float, started: float | None) -> str | None:
        match = data.get("match")
        if not isinstance(match, Mapping):
            return self._reject("parse_error")
        if str(match.get("id")) != eid:
            return self._reject("identity_mismatch")      # telo nie je o zápase z URL
        if "superSportId" not in match or "competitionId" not in match:
            return self._reject("trimmed_detail")         # trimDetail zahadzuje šport a súťaž
        try:
            match_id, row = native_detail.parse_detail(data, at)
        except (ValueError, TypeError) as exc:
            return self._reject("parse_error", f"{type(exc).__name__}: {exc}")
        cells = _detail_evidence(match)                   # presná trojstavová dostupnosť per bunka
        if not cells:
            return self._reject("parse_error")
        meta = _meta(match, match_id, None)
        if _is_srl(meta):
            with self._lock:
                self._filtered_srl += 1
            self._accepted_at(at)
            return None
        # Štruktúra trhov z natívneho parsera (event_id -> trh s natívnymi dokladmi).
        structure = {}
        for market in row["markets"]:
            entry = {"event_id": int(market["event_id"]), "name": market.get("name") or "",
                     "event_group_id": market.get("event_group_id") or "",
                     "table_id": market.get("table_id"), "box_id": market.get("box_id"),
                     "box_name": market.get("box_name"), "quarter_line": market.get("quarter_line"),
                     "count_active_opp": market.get("count_active_opp"),
                     "event_stat_id": market.get("event_stat_id"), "event_note_id": market.get("event_note_id"),
                     "box_name_position": market.get("box_name_position"),
                     "box_name_visible": market.get("box_name_visible"),
                     "opps": [int(sel["opp_id"]) for sel in market.get("selections") or ()
                              if _num(sel.get("opp_id")) is not None]}
            if market.get("detail_total_pair") and len(entry["opps"]) == 2:
                # Pred zjednotením s neúplným detailom. Neskorší pohľad smie zmeniť len cenu.
                entry["detail_total_pair"] = tuple((s["opp_id"], s["label"], s["name"]) for s in market["selections"])
            structure[entry["event_id"]] = entry
        complete, reason = _detail_completeness(match, len(structure))
        side_conflict = mapping.detail_side_conflict(meta, row["markets"], match)
        binding = _binding(meta)
        key = started if started is not None else at
        with self._lock:
            state = self._fx(eid)
            old_detail = state["detail"]
            if (old_detail and state.get("last_complete", (-math.inf, 0))[0] <= key <= _order_key(old_detail)
                    and _check_detail_overlap(state, cells, key)):
                self._manifest.drop_fixture(eid)
            if old_detail and (key, at) <= (_order_key(old_detail), old_detail["captured"]):
                # Odmietnutá verzia štruktúry nesmie zapísať ani jednu bunku alebo meno
                # do pohľadového trhu. Neúplný detail však starší rozpor nevyvracia.
                if key >= state.get("last_complete", (-math.inf, 0))[0]:
                    if (side_conflict or not binding.prematch or binding.differs(old_detail["binding"])
                            or binding.differs(_current_binding(state))):
                        self._conflict(eid, state, _order_key(old_detail))
                self._accepted_at(at)
                return None
            # Skontrolovať aj pôvodné hlavičky buniek pred ich nahradením.
            if (complete and started is not None and key > state.get("conflict_at", math.inf)
                    and binding.prematch and all(binding.fixture) and not side_conflict and not binding.conflict):
                state.pop("conflict_at")
            if (side_conflict or binding.conflict
                    or (not complete and old_detail and binding.differs(old_detail["binding"]))
                    or (key <= state["meta_key"] and binding.differs(_current_binding(state)))):
                self._conflict(eid, state, key)
            for current in state["cells"].values():
                if ("binding" in current and _order_key(current) >= key
                        and binding.differs(current["binding"])):
                    self._conflict(eid, state, _order_key(current))
            if (complete and started is not None and binding.prematch and all(binding.fixture)
                    and "conflict_at" not in state):
                # Autoritatívna oprava pred zápisom cien. Pôvodný trh nesmie pri neskoršom
                # čistení odstrániť už opravený výber, ani mu požičať atribúciu pohľadu.
                pending = state["market_conflicts"]
                for event_id, since in list(pending.items()):
                    if key > since:
                        del pending[event_id]
                for oid, cell in cells.items():
                    old = state["cells"].get(oid)
                    if (old and old["event_id"] != cell["event_id"] and key > _order_key(old)
                            and old["event_id"] not in pending and cell["event_id"] not in pending
                            and not cell.get("ambiguous")):
                        state["events"][old["event_id"]]["view_opps"].discard(oid)
                        del state["cells"][oid], state["identity"][oid]
                        state["v3_seen"].pop(oid, None)
            for cell in cells.values():
                self._apply_cell(state, cell, started=started, captured=at, channel=_CH_DETAIL,
                                 view=None, eid=eid)
            self._apply_meta(state, meta, key, 3, eid)
            if complete:
                state["last_complete"] = (key, at)
            for entry in structure.values():
                _late_identity(state, entry, cells, binding, complete and "conflict_at" not in state, started)
                if entry.get("identity_issue"):
                    latest = max((_order_key(state["cells"][oid]) for oid in entry["opps"]
                                  if oid in state["cells"]), default=key)
                    _invalidate_market(state, entry["event_id"], max(key, latest))
            # Manifest smie vidieť len zloženie, ktoré tento detail skutočne dosvedčil.
            fresh_opps = {event_id: list(entry["opps"]) for event_id, entry in structure.items()}
            self._replace_structure(state, structure, started=started, captured=at,
                                    complete=complete, reason=reason)
            state["detail"]["binding"] = binding
            self._learn_structure(eid, state, meta, fresh_opps, key, complete)
            self._scopes[_CH_DETAIL] = {"op": _CH_DETAIL, "match_id": eid, "at": at}
            # Detail slúži aj aktívnej revalidácii: ide von hneď, aj keď len potvrdil ceny.
            state["dirty"] = state["urgent"] = True
            # Zápis manifestu len pod zámkom (serializácia číta záznamy, ktoré iné vlákno môže
            # práve meniť); throttle drží cenu zámku na milisekundách a len raz za okno.
            self._manifest.flush(now=self._clock())
        self._accepted_at(at)
        return None

    def _learn_structure(self, eid: str, state: dict, meta: dict, fresh_opps: dict,
                         key: float, complete: bool) -> None:
        """Učenie manifestu z čerstvo dosvedčeného detailu – len scheduling, nikdy emisia.

        Splnenosť sa číta z dočasného exportu toho istého stavu cez zdieľaný `bridge_rows`.
        Trhy možno znova použiť do najbližšej prestavby; token ani čas emisie sa tu nemení."""
        if not fresh_opps and not complete:
            return
        opps = []
        probe = self._export_fixture(eid, state, opps)
        if probe is None:
            return
        rows_by_event: dict[int, bool] = {}
        sport_ready = bool(probe.sport and probe.home and probe.away)
        if sport_ready:
            for market, key_, why, _detail in bridge_rows(probe):
                structural = bool(key_ and not why and market.status == OPEN
                                  and market_min_multiple(market) <= 1
                                  and any(s.offered and s.role and selection_min_multiple(s) <= 1
                                          for s in market.selections))
                try:
                    rows_by_event[int(market.id)] = structural
                except ValueError:
                    continue
        self._manifest.learn(eid, meta, state["detail"]["structure"], fresh_opps,
                             rows_by_event, key, complete)
        state["probe"] = (probe, opps)
        state["touched"] = set()

    def _replace_structure(self, state: dict, structure: dict, *, started: float | None, captured: float,
                           complete: bool, reason: str | None) -> None:
        """Detail nahrádza štruktúru vo svojom rozsahu; nič nemaže mimo neho a nie bez dôkazu úplnosti."""
        state["touched"] = None
        state.pop("probe", None)
        key = started if started is not None else captured
        if not complete and state["detail"]:
            previous = state["detail"]["structure"]
            for event_id, old in previous.items():
                if event_id not in structure:
                    structure[event_id] = old
                else:
                    entry = structure[event_id]
                    if old.get("identity_issue"):
                        entry["identity_issue"] = old["identity_issue"]
                    elif not set(old["opps"]).issubset(entry["opps"]):
                        entry["identity_issue"] = "neúplný detail nepotvrdil celú zostavu výberov"
                    entry["opps"] = list(dict.fromkeys((*entry["opps"], *old["opps"])))
        dropped = []
        if complete:
            # Mimo potvrdenej zostavy prežije iba konkrétna novšia bunka pohľadu (C5).
            # Odvolaný detail jej už nesmie požičiavať meno ani ostatné výbery.
            for event_id, event in list(state["events"].items()):
                entry = structure.get(event_id)
                for opp in event["view_opps"].difference(entry["opps"] if entry else ()):
                    cell = state["cells"].get(opp)
                    if cell and cell["channel"] != _CH_DETAIL and _order_key(cell) > key:
                        state["identity"][opp] = _identity(cell, _order_key(cell), 1)
                        continue
                    event["view_opps"].discard(opp)
                    state["cells"].pop(opp, None)
                    state["identity"].pop(opp, None)
                    state["v3_seen"].pop(opp, None)
                if entry or event["view_opps"]:
                    continue
                dropped.append(event_id)
                del state["events"][event_id]
                # Tombstone drží len dovtedy, kým trh neznovuožije v novšom detaile.
                state["tombstones"][event_id] = key
        state["detail"] = {"structure": structure, "started": started, "captured": captured,
                           "complete": complete, "reason": reason, "dropped": len(dropped)}
        for event_id in list(state["tombstones"]):
            if event_id in structure:
                del state["tombstones"][event_id]          # trh sa v novšej štruktúre vrátil
        # Iba úplný detail vyššie odstránil staršie externé bunky. Čas neúplného
        # detailu nič nevypovedá o členstve v iných trhoch.
        for event_id, entry in structure.items():
            event = state["events"].setdefault(event_id, {"view_opps": set(), "extra_opps": set()})
            extras = event["view_opps"].difference(entry["opps"])
            event["extra_opps"] = extras
            if extras and (complete or entry["event_stat_id"] in _WINNERS or entry.get("detail_total_pair")):
                _invalidate_market(state, event_id, max(_order_key(state["cells"][oid]) for oid in extras))
        state["dirty"] = True

    # ------------------------------------------------------------------------ zoznam / pohľad
    def _offer(self, data: dict, at: float, started: float | None, channel: str, scope: dict) -> str | None:
        rows = list(_grid(data))
        supersports = data.get("offerSuperSports")
        if not rows and not isinstance(supersports, list):
            return self._reject("parse_error")           # telo nemá tvar ponuky vôbec
        key = started if started is not None else at
        rank = 2 if channel == _CH_V2 else 1
        seen_view_sports: set[tuple[str, int | None]] = set()
        with self._lock:
            for match, view, tab_name, ss_id, ss_name, annual in rows:
                match_id = _num(match.get("id"))
                eid = str(match_id)
                meta = _meta(match, match_id, ss_name)
                meta["competition"] = meta["competition"] or annual.get("name")
                meta["competition_id"] = meta["competition_id"] or _num(annual.get("competitionId"))
                if meta["super_sport_id"] is None:
                    meta["super_sport_id"] = ss_id
                if channel == _CH_BULK and view:
                    seen_view_sports.add((view, meta["super_sport_id"]))
                if _is_srl(meta):
                    self._filtered_srl += 1
                    continue
                state = self._fx(eid)
                binding = _binding(meta)
                # Poradie hlavičiek nie je poradím cien. Aj pri staršej hlavičke môže
                # byť toto najnovší dôkaz pre konkrétny výber.
                if key >= state.get("last_complete", (-math.inf, 0))[0]:
                    detail = state["detail"]
                    has_rows = bool(match.get("oppRows"))
                    incomplete = (has_rows and started is not None and channel == _CH_V2
                                  and view in ("WINNER_WHOLE_MATCH", "ASIAN_TOTAL_25") and not all(binding.fixture))
                    if (binding.conflict or incomplete or meta["in_live"] is True
                            or (detail and binding.differs(detail["binding"], check_phase=has_rows))
                            or (started is not None and state["meta"] and
                                binding.differs(_current_binding(state), check_phase=has_rows))):
                        self._conflict(eid, state, key)
                self._apply_meta(state, meta, key, rank, eid)
                for row in _seq(match.get("oppRows")):
                    if not isinstance(row, Mapping):
                        continue
                    for opp in _seq(row.get("oppsTab")):
                        if _absent_cell(opp):
                            continue                      # prázdna bunka nie je dôkaz – ani suspensia
                        if not isinstance(opp, Mapping):
                            continue
                        cell = _offer_cell(opp)
                        if cell is None:
                            continue
                        cell["binding"] = binding
                        self._apply_cell(state, cell, started=started, captured=at,
                                         channel=channel, view=view, eid=eid)
            if channel == _CH_BULK:
                req_view = scope.get("match_view") if scope else None
                if isinstance(req_view, str) and req_view:
                    for sid in _seq(scope.get("super_sport_ids")):
                        if type(sid) is int:
                            seen_view_sports.add((req_view, sid))
                for vpair in seen_view_sports:
                    if key > self._view_last_at.get(vpair, -math.inf):
                        self._view_last_at[vpair] = key
            if scope:
                # Natívne deklarované počty: matchesTotalCount videných supersportov + stránkovanie.
                # Čestný denominator pokrytia – nič sa nedopočítava, len čo server sám tvrdí.
                record = {**scope, "at": at}
                totals = {}
                for ss in supersports or ():
                    if not isinstance(ss, Mapping):
                        continue
                    ss_id = _num(ss.get("id").get("superSportId")) if isinstance(ss.get("id"), Mapping) else _num(ss.get("id"))
                    total = _num(ss.get("matchesTotalCount"))
                    if ss_id is not None and total is not None:
                        totals[str(ss_id)] = total
                if totals:
                    record["declared_matches"] = totals
                pagination = data.get("pagination")
                if isinstance(pagination, Mapping):
                    record["pagination"] = {k: pagination.get(k) for k in ("page", "limit", "offset", "nextPage")
                                            if pagination.get(k) is not None}
                self._scopes[channel] = record

        self._accepted_at(at)
        return None

    # ------------------------------------------------------------------------ export
    def _market_raw(self, state: dict, event_id: int) -> tuple[dict, dict] | None:
        """Surový trh pre `mapping` + per-cell dôkazy; None, ak trh nemá žiadnu bunku.

        Štruktúra (názov, label, rola) zostáva stabilná z detailu/nativity; cena a dostupnosť
        vždy z najnovšieho dôkazu bunky – timestamp + rola sú tak stabilné naprieč čerstvým bulkom.
        """
        detail = state["detail"]
        structured = detail["structure"].get(event_id) if detail else None
        event = state["events"].get(event_id)
        if structured is not None:
            members = list(structured["opps"])
            extras = sorted((event or {}).get("extra_opps") or ())
            members.extend(opp for opp in extras if opp not in members)
            cells = [state["cells"].get(opp) for opp in members]
            cells = [ev for ev in cells if ev is not None and ev["event_id"] == event_id]
            if not cells:
                return None
            raw_cells = []
            for ev in cells:
                ident = state["identity"].get(ev["opp_id"]) or {}
                label = ident.get("label") or ev["label"]
                raw_cells.append({"opp_id": ev["opp_id"], "event_id": event_id, "label": label,
                                  "opp_number": ident.get("label") if ident.get("rank") == 2 else None,
                                  "name": ident.get("name") or ev["name"] or label,
                                  "odd": ev["price"], "betting_enabled": ev["enabled"],
                                  "type": ident.get("type") or ev["type"], "winning": ev["winning"],
                                  "date_closed": ev["date_closed"]})
            raw = {"event_id": event_id, "name": structured["name"], "label": structured.get("box_name"),
                   "event_group_id": structured["event_group_id"], "selections": raw_cells,
                   "table_id": structured.get("table_id"), "box_id": structured.get("box_id"),
                   "box_name": structured.get("box_name"), "quarter_line": structured.get("quarter_line"),
                   "count_active_opp": structured.get("count_active_opp"),
                   "event_stat_id": structured.get("event_stat_id"),
                   "event_note_id": structured.get("event_note_id"),
                   "box_name_position": structured.get("box_name_position"),
                   "box_name_visible": structured.get("box_name_visible"),
                   "source": {"endpoint": _CH_DETAIL}}
            if structured.get("identity_issue") or extras or len(cells) != len(members):
                raw["identity_issue"] = structured.get("identity_issue") or "zmenená zostava výberov"
                raw["identity_conflict"] = (structured["event_stat_id"] in _WINNERS
                                            or bool(structured.get("detail_total_pair")))
            elif "detail_total_pair" in structured and len(members) == len(cells) == 2:
                raw["detail_total_pair"] = all(
                    ev["event_id"] == event_id and state["identity"][ev["opp_id"]]["rank"] == 2
                    and (sel["opp_id"], sel["label"], sel["name"]) == original
                    for ev, sel, original in zip(cells, raw_cells, structured["detail_total_pair"]))
            return raw, {ev["opp_id"]: ev for ev in cells}
        # Trh známy len z pohľadov: štruktúra = najnovšie dôkazy buniek, nič sa neodhaduje.
        cells = [state["cells"].get(opp) for opp in sorted((event or {}).get("view_opps") or ())]
        cells = [ev for ev in cells if ev is not None]
        if not cells:
            return None
        newest = max(cells, key=_order_key)
        view = newest.get("view") or newest["channel"]
        raw_cells = [{"opp_id": ev["opp_id"], "event_id": event_id,
                      "label": (state["identity"].get(ev["opp_id"]) or {}).get("label") or ev["label"],
                      "name": (state["identity"].get(ev["opp_id"]) or {}).get("name") or ev["name"] or ev["label"],
                      "odd": ev["price"], "betting_enabled": ev["enabled"],
                      "type": (state["identity"].get(ev["opp_id"]) or {}).get("type") or ev["type"],
                      "winning": ev["winning"], "date_closed": ev["date_closed"]}
                     for ev in cells]
        raw = {"event_id": event_id, "name": view, "label": None, "event_group_id": view,
               "selections": raw_cells, "source": {"endpoint": newest["channel"]}}
        return raw, {ev["opp_id"]: ev for ev in cells}

    def _export_fixture(self, eid: str, state: dict, opps: list | None = None,
                        subset: set | None = None) -> Fixture | None:
        """Mapovanie celého zápasu alebo dotknutých trhov; `opps` dostane ich bunky v poradí exportu."""
        meta = state["meta"]
        if meta is None:
            return None
        raws, evidence = [], {}
        for event_id in sorted(state["events"] if subset is None else subset):
            built = self._market_raw(state, event_id)
            if built is None:
                continue
            raw, cells = built
            if event_id in state["market_conflicts"] or any(ev["ambiguous"] for ev in cells.values()):
                raw["identity_issue"] = "rozpor natívnej identity výberu"
                raw["identity_conflict"] = True
            raws.append(raw)
            evidence[event_id] = cells
        row = dict(meta)
        detail = state["detail"]
        row["identity_conflict"] = meta.get("participant_conflict") or "conflict_at" in state
        if state.get("native_teams") is not None:
            row["native_teams"] = state["native_teams"]
        row["markets"] = raws
        confirmed = max((ev["started"] if ev["started"] is not None else ev["captured"])
                        for cells in evidence.values() for ev in cells.values()) if evidence else 0.0

        # `complete` = úplná štruktúra z autoritatívneho detailu a žiadne čerstvé protirečenie:
        # novšia bunka mimo štruktúry dokazuje, že zoznam trhov nie je (už) úplný.
        contradicted = any(
            detail is not None and event_id not in detail["structure"]
            for event_id in evidence) if detail else False
        complete = bool(detail and detail["complete"] and not contradicted)
        fixture = mapping.fixture(row, live=False, confirmed_at=confirmed, max_age=self._ttl,
                                  complete=complete, transport="CDP", verify_detail_sides=True,
                                  declared_markets=meta.get("declared_markets"))
        # Per-market časy a per-cell dôkazy: `mapping` ich nepozná, doplnia sa tu pred exportom.
        markets = []
        for market, raw in zip(fixture.markets, raws):
            cells = evidence[int(raw["event_id"])]
            # Samostatný trh novej ponuky bez detailu má vlastný čas pozorovania
            # aj pri konflikte so starším detailom. Použiteľnosť ostáva zablokovaná.
            standalone = (fixture.identity_conflict and detail and raw["source"]["endpoint"] != _CH_DETAIL
                          and all(ev["started"] is None and not ev["binding"].conflict
                                  and ev["binding"].prematch for ev in cells.values()))
            unconfirmed = (fixture.identity_conflict and not standalone) or bool(raw.get("identity_issue"))
            blocked = fixture.identity_conflict or raw.get("identity_conflict")
            if opps is not None:
                opps.append(tuple(cells))
            confirms = [(ev["started"] if ev["started"] is not None else ev["captured"])
                        for ev in cells.values()]
            changed = max((ev["changed_at"] for ev in cells.values()), default=0.0)
            by_opp = {}
            for sel in cells.values():
                stamp = sel["started"] if sel["started"] is not None else sel["captured"]
                evidence_extra = {"confirmed_at": None if blocked else stamp,
                                  "captured_at": sel["captured"], "request_started_at": sel["started"],
                                  "channel": sel["channel"], "changed_at": sel["changed_at"],
                                  "enabled": sel["enabled"], "legacy": sel["started"] is None}
                if sel.get("view"):
                    evidence_extra["view"] = sel["view"]
                by_opp[sel["opp_id"]] = evidence_extra
            # Natívne ceny a časy žijú ďalej ako diagnostika. Pri rozpore
            # nesmú byť potvrdením pre OddsStore ani pre cielenú revalidáciu.
            new_sels = tuple(
                replace(s, extra={**s.extra, "cdp": by_opp.get(int(s.id), {})},
                        price=None if blocked else s.price,
                        status=SUSPENDED if blocked else s.status)
                for s in market.selections)
            channels = sorted({ev["channel"] for ev in cells.values()})
            markets.append(replace(
                market, selections=new_sels,
                status=SUSPENDED if unconfirmed or fixture.identity_conflict else market.status,
                confirmed_at=min(confirms) if confirms and not unconfirmed else None,
                observed_at=changed,
                max_age=self._ttl,
                extra={**market.extra,
                       **({"unconfirmed": True} if unconfirmed else {}),
                       "partial_source": channels[0] if len(channels) == 1 else "+".join(channels),
                       "confirmation_channels": tuple(channels),
                       "structure_source": "detail" if detail and int(raw["event_id"]) in detail["structure"] else "view"}))
        # Fáza zápasu je fail-closed (`docs/tipsport-prematch-discovery.md:194–195`: `inLive` ani
        # budúci `dateClosed` samotné fázu nedokazujú). OPEN len pri explicitnom `inLive=false`
        # v najnovšej hlavičke; LIVE-ovlivnené alebo začaté = CLOSED; nejednoznacné = SUSPENDED
        # (zbiera sa pre diagnostiku, ale neexportuje sa do arbitráže ani neverifikuje).
        now = self._clock()
        phase, reason = _phase(meta, now)
        if fixture.identity_conflict and phase == OPEN:
            phase, reason = SUSPENDED, "rozpor identity alebo fázy zápasu"
        phase_evidence = {
            "reason": reason,
            "match_offer_type": meta.get("match_offer_type"),
            "connect_to_live_score": meta.get("connect_to_live_score"),
            "has_live_score": meta.get("has_live_score"),
        }
        fixture = replace(fixture, markets=tuple(markets), status=phase,
                          observed_at=max((m.observed_at for m in markets), default=0.0),
                          extra={**fixture.extra, "phase_evidence": phase_evidence})
        return fixture

    def _sparse_export(self, eid: str, state: dict) -> Fixture | None:
        """Len ceny/dostupnosť pri stabilnej klasifikácii. Hlavičku a fázu vždy načítaj nanovo."""
        touched = state.get("touched")
        if touched is None or state["market_conflicts"]:
            return None
        base, groups = state.get("probe", (state["export"], state["opps"]))
        if base is None or base.identity_conflict or len(touched) >= len(base.markets):
            return None
        part = self._export_fixture(eid, state, subset=touched)
        if part is None or part.identity_conflict or part.sport != base.sport or len(part.markets) != len(touched):
            return None
        if not touched:
            return replace(part, markets=base.markets, complete=base.complete,
                           confirmed_at=base.confirmed_at, observed_at=base.observed_at)
        updates = {m.id: m for m in part.markets}
        markets = []
        top = 0.0
        for old, ids in zip(base.markets, groups):
            new = updates.pop(old.id, old)
            if new is not old:
                # NAMED môže pri mapovaní podmnožiny stratiť doklad z iného trhu.
                if (new.type_id != old.type_id or new.name != old.name or new.note != old.note
                        or new.semantics != old.semantics or len(new.selections) != len(old.selections)
                        or any(a.id != b.id or a.role != b.role or a.name != b.name
                               for a, b in zip(new.selections, old.selections))):
                    return None
            markets.append(new)
            for oid in ids:
                ev = state["cells"][oid]
                top = max(top, _order_key(ev))
        if updates:
            return None
        return replace(part, markets=tuple(markets), complete=base.complete, confirmed_at=top,
                       observed_at=max(m.observed_at for m in markets))

    def _rebuild(self, eid: str, state: dict, now: float) -> None:
        old = state["export"]
        export = self._sparse_export(eid, state)
        if export is None:
            opps = []
            export = self._export_fixture(eid, state, opps)
        else:
            opps = state["probe"][1] if "probe" in state else state["opps"]
        state.pop("probe", None)
        state["touched"] = set()
        state["export"], state["opps"], state["built_at"] = export, opps, now
        # Nový token (= celý zápas na drôte) len pri zmene porovnávaného obsahu; prestavba, ktorá zmení iba
        # časy potvrdenia alebo diagnostiku `extra` (pohľad po detaile nenesie winning/dateClosed bunky),
        # ide ako `market_confirmed`.
        if state["token"] is None or old is None or export is None or not _same_content(old, export):
            state["token"] = Same((export,))
        state["mtimes"] = None if export is None else market_times(export)
        state["dirty"] = state["urgent"] = state["content"] = False

    def _patch(self, state: dict) -> bool:
        """Len posun časov potvrdenia: trh = najslabšia bunka, zápas = najnovšia (ako v `_export_fixture`).
        False = bunka trhu chýba (štruktúra sa zmenila) – treba plnú prestavbu."""
        fx, cells = state["export"], state["cells"]
        if fx.identity_conflict:
            return False
        markets, top, moved = list(fx.markets), 0.0, False
        for i, opps in enumerate(state["opps"]):
            low = math.inf
            for opp in opps:
                ev = cells.get(opp)
                if ev is None:
                    return False
                at = ev["started"] if ev["started"] is not None else ev["captured"]
                low, top = min(low, at), max(top, at)
            m = markets[i]
            if m.extra.get("unconfirmed"):
                return False
            sels = None
            for j, sel in enumerate(m.selections):
                ev = cells.get(int(sel.id))
                if not ev or str(ev["event_id"]) != m.id or ev["price"] != sel.price:
                    return False
                cell = sel.extra.get("cdp", {})
                at = ev["started"] if ev["started"] is not None else ev["captured"]
                if cell.get("confirmed_at") != at:
                    if sels is None:
                        sels = list(m.selections)
                    meta = {**cell, "confirmed_at": at, "captured_at": ev["captured"],
                            "request_started_at": ev["started"], "legacy": ev["started"] is None,
                            "channel": ev["channel"]}
                    sels[j] = replace(sel, extra={**sel.extra, "cdp": meta})
            if low != m.confirmed_at or sels is not None:
                markets[i] = replace(m, confirmed_at=low, selections=tuple(sels) if sels else m.selections)
                moved = True
        if moved or top != fx.confirmed_at:
            state["export"] = replace(fx, confirmed_at=top, markets=tuple(markets))
            if moved:
                state["mtimes"] = market_times(state["export"])
        state["dirty"] = False
        return True

    def _rebuild_due(self) -> None:
        # Mimo collect() je to bezpečné: BatchBuilder porovná token aj časy pri najbližšom collect().
        # Fáza zápasu sa mení aj plynutím času bez nového uploadu (začatý zápas -> CLOSED), preto
        # prechod fázy kontrolujeme ešte pred preskočením čistého (`not dirty and not content`) stavu.
        now = self._clock()
        for eid, state in self._fixtures.items():
            export = state["export"]
            start_ts = state.get("start_ts")
            phase_due = (
                export is not None
                and export.status != CLOSED
                and start_ts is not None
                and start_ts <= now
                and not (state["meta"] or {}).get("postponed")
                and export.status != _phase(state["meta"], now)[0]
            )
            if not (state["dirty"] or state["content"] or phase_due):
                continue
            if state["urgent"] or export is None or state["opps"] is None:
                reason = "change"
            elif phase_due or export.status != _phase(state["meta"], now)[0]:
                reason = "phase"
            elif state["content"] and now - state["built_at"] >= _CONTENT_COALESCE_SEC:
                reason = "content"
            elif not state["dirty"]:
                continue
            elif self._patch(state):
                self._exports["patched"] += 1
                continue
            else:
                reason = "structure"
            self._exports[reason] += 1
            self._rebuild(eid, state, now)

    # ------------------------------------------------------------------------ výstup
    def _prune(self) -> None:
        # Odrezanie podľa času posledného capture, nie hodín steny: historický záznam prežije.
        horizon = (self._last_accept_at or 0.0) - _PRUNE_AGE
        for eid, state in list(self._fixtures.items()):
            fixture = state["export"]
            if fixture is not None and fixture.start is not None and fixture.start < horizon:
                del self._fixtures[eid]
                self._manifest.drop_fixture(eid)       # skončený zápas: hint už nič neplánuje
                self._mutations += 1

    def collect(self) -> list[Batch]:
        with self._lock:
            now = self._clock()
            self._manifest.flush(now=now)              # obohatenie/tombstony sa dopíšu len sem
            self._rebuild_due()
            self._prune()
            fixtures = [(eid, state["export"]) for eid, state in self._fixtures.items()]
            fixtures = [(eid, fx) for eid, fx in fixtures if fx is not None]
            if not fixtures and not self._exported:
                return []
            items = [Item(eid, state["token"], fx.confirmed_at, lambda fx=fx: fx, state["mtimes"], fx)
                     for eid, fx in fixtures for state in (self._fixtures[eid],)]
            pending = sum(1 for eid, state in self._fixtures.items()
                          if not self._detail_fresh(state, now))
            # Čestný denominator: súčet natívne deklarovaných počtov zápasov vo videných supersportoch
            # (`matchesTotalCount` v odpovedi), nikdy odhad; bez známeho súčtu ostáva len zozbierané.
            # Celkový katalóg pozná len stránka – úplnosť sa netvrdí (complete=None).
            scope = self._scopes.get(_CH_V2) or {}
            totals = scope.get("declared_matches") if isinstance(scope.get("declared_matches"), Mapping) else {}
            declared = {"fixtures": sum(totals.values())} if totals else {}
            if fixtures and all(fx.declared_markets is not None for _, fx in fixtures):
                declared["markets"] = sum(fx.declared_markets for _, fx in fixtures)
            gaps = ["objavenie zápasov závisí od rozsahu natívneho zoznamu; úplnosť katalógu nie je overená",
                    "úplné trhy dáva len detail s dôkazom GROUP_ALL; zoznam a pohľady sú čiastočné",
                    "LIVE sa v tomto zdroji nezbiera (patrí receiveru rozšírenia)"]
            coverage = Coverage(declared, {"fixtures": pending} if pending else {}, None, tuple(gaps))
            batch = self._builder.build(items, Health(True, "ok", (), HEALTH_TTL), coverage)
            self._exported = True
            return [batch]

    def resync(self, source: str) -> None:
        with self._lock:
            if source == SOURCE:
                self._builder.reset()          # `_exported` ostáva: prázdny stav po resync musí vyčistiť store

    def _detail_fresh(self, state: dict, now: float) -> bool:
        detail = state["detail"]
        if not detail:
            return False
        # Čiastková odpoveď nedokáže odstrániť rozpor. Nesmie opakovane
        # odsunúť splatnosť obnovy štruktúry za TTL posledného úplného čítania.
        # Bez predošlého úplného detailu nemusí JS poznať zápas v katalógu;
        # zachovaj pôvodný interval aj po prvom neúplnom čítaní.
        key = _order_key(detail)
        if "last_complete" in state and ("conflict_at" in state or state["market_conflicts"]):
            key = state["last_complete"][0]
        return key > now - self._ttl

    def plan(self, now: float, peers: Sequence[Fixture] = ()) -> dict:
        """Zápasy bez čerstvej detailnej štruktúry, najskôr začínajúce (tvar číta `tipsport.mjs`).

        Bulk ceny poradie nemenia: pohľad obnovuje ceny, nie štruktúru trhov – detail treba bez ohľadu
        na čerstvosť cien. Zápasy v LIVE fáze nepatria do PREMATCH fronty (odoberie ich receiver).

        Navyše fragment `scheduling` pre plánovač zberača (brána ho len ďalej posiela):
        `rows[fid] = [ek, dk, bk, exp, dd, mk]` – `ek` počet štrukturálne použiteľných trhov (klasifikácia
        výlučne zdieľaného `bridge_rows` vrátane `duplicate_key`/iných vyradení, žiadna druhá klasifikácia),
        `dk` z nich počet expirovaných alebo do horizontu `_PLAN_LEAD_SEC`, `bk` koľko z `dk` potvrdzuje
        výhradne bulk kanál (v2/v3 – cenu vie obnoviť pohľad bez detailu), `exp` epoch najbližšej expirácie
        použiteľného kľúča, `dd` = `dk - bk` (len detailom obnoviteľné), `mk` = pasívny hint manifestu:
        počet detailne dosvedčených použiteľných trhov, ktorých witness je novší než posledný detail
        prečítaný v tomto procese (anti-loop: prvé detailne prečítanie – či už nájde čokoľvek – kľúče
        miniem; nikdy neovplyvňuje poradie ani `wanted`). `views[matchView] =
        [v3_bunky, v3_splatné, v2_bunky]` – v3 hodnoty sú zMERANÉ z posledných dôkazov, ktoré skutočne
        prišli v3 fetchom toho pohľadu; v2 hodnoty sú len dôkaz prítomnosti v riadku zoznamu. Ani jedno
        sa nikdy nedomýšľa pre pohľad bez pozorovania.
        """
        with self._lock:
            wanted = []
            rows: dict[str, list] = {}
            structure_stats: dict[str, dict] = {}
            native_due: dict[str, list] = {}
            view3_cells: Counter[str] = Counter()
            view3_due: Counter[str] = Counter()
            view2_cells: Counter[str] = Counter()
            self._rebuild_due()
            for eid, state in self._fixtures.items():
                fixture = state["export"]
                detail = state["detail"]
                detail_key = (detail["started"] if detail["started"] is not None else detail["captured"]) \
                    if detail else None
                # mk = pasívny hint manifestu: koľko detailne dosvedčených použiteľných trhov čaká
                # na prvé detailne prečítanie v tomto procese. Nikdy neubera z `wanted`, len čísla.
                mk = self._manifest.missing_keys(eid, state["meta"], detail_key)
                stats = self._manifest.fixture_stats(eid, state["meta"], detail_key)
                if stats:
                    structure_stats[eid] = stats
                # Konflikt sa môže vyriešiť len novým detailom. Pri jeho splatnosti
                # ponechaj obnovu v pláne iba pre inak spôsobilú PREMATCH hlavičku.
                if (fixture is not None and fixture.identity_conflict and not fixture.live
                        and _phase(state["meta"], now)[0] == OPEN
                        and not _fixture_reason(replace(fixture, status=OPEN), now)):
                    if not self._detail_fresh(state, now):
                        wanted.append(((0, fixture.start), eid))
                    continue
                if fixture is None or fixture.live or _fixture_reason(fixture, now):
                    if mk and fixture is None:
                        rows[eid] = [0, 0, 0, None, 0, mk]   # zápas bez exportu: prioritný signál prežije
                    continue
                if not self._detail_fresh(state, now):
                    started = fixture.start
                    wanted.append(((0, started) if started is not None else (1, math.inf), eid))
                # Nezávislé od klasifikácie: aj trh bez kľúča môže starnúť napriek čerstvej hlavičke.
                oldest, count = now, 0
                for market in fixture.markets:
                    if market.status != OPEN:
                        continue
                    at, _ = market_confirmed_at(fixture, market)
                    if at is None or at + (market.max_age or self._ttl) > now:
                        continue
                    offered = sum(s.offered for s in market.selections)
                    if offered:
                        oldest = min(oldest, at)
                        count += offered
                if count:
                    native_due[eid] = [oldest, count]
                elig = self._eligibility(state)
                if elig is None:
                    continue                            # bez exportu: splnenosť je neznáma, žiadna fikcia
                structural = elig["structural"]
                if not structural:
                    rows[eid] = [0, 0, 0, None, 0, mk]  # meraná nula: žiadny použiteľný trh
                    continue
                entries = self._fixture_scheduling(fixture, state, structural, now)
                ek = len(entries)
                due = 0
                bulk_due = 0
                for expiry, bulk, v3_views, v2_views in entries:
                    is_due = expiry is None or expiry <= now + _PLAN_LEAD_SEC
                    if is_due:
                        due += 1
                        if bulk:
                            bulk_due += 1
                    for view, share in v3_views:
                        view3_cells[view] += share
                        if is_due:
                            view3_due[view] += share
                    for view, share in v2_views:
                        view2_cells[view] += share
                expirations = [expiry for expiry, _b, _v3, _v2 in entries if expiry is not None]
                nearest = round(min(expirations), 1) if expirations else None
                rows[eid] = [ek, due, bulk_due, nearest, due - bulk_due, mk]
            wanted.sort()
            # `views`: [v3_bunky, v3_splatné, v2_bunky] – v3 hodnoty sú výnos zMERANÝ zo skutočných
            # v3 fetchov; v2 hodnoty len svedectvo prítomnosti v riadkoch zoznamu (nikdy výnos v3).
            names = sorted(set(view3_cells) | set(view2_cells))
            views_out = {view: [round(view3_cells.get(view, 0.0), 2), round(view3_due.get(view, 0.0), 2),
                                round(view2_cells.get(view, 0.0), 2)] for view in names}
            return {"wanted": [eid for _, eid in wanted],
                    "scheduling": {"rows": rows, "views": views_out, "native_due": native_due},
                    # Pasívna diagnostika manifestu (usable/recorded/tombstoned/identity): žiadne
                    # ceny, sémantika ani poradie – len pravdivé počty pre plánovač a operátora.
                    "structure": structure_stats}

    # ---------------------------------------------------------------- plánovacia splnenosť
    def _eligibility(self, state: dict) -> dict | None:
        """Štrukturálna splnenosť trhov zápasu pre plánovanie, kešovaná podľa obsahového tokenu.

        Klasifikácia je výlučne zdieľaný `bridge_rows` – rešpektuje sa celé rozhodnutie vrátane
        vyradenia `duplicate_key`/`unclassified`/`engine_unsupported` (trh s `why` sa NIKDY neráta
        ako použiteľný). Keš nesmie obsahovať nič časovo alebo kanálovo premenlivé: len index trhu,
        `max_age` fallback a frozenset spôsobilých `opp_id` z významu trhu. Potvrdenia, expirácie
        aj kanálová atribúcia sa čítajú pri každom pláne priamo z aktuálneho stavu buniek – preto
        zmena kanálu (detail → pohľad) bez zmeny obsahu neurobí keš neplatnou: ona v nej jednoducho nie je.
        """
        export = state["export"]
        if export is None or state["opps"] is None:
            return None
        token = state["token"]
        cache = state.get("elig_cache")
        if cache is not None and cache[0] is token:
            return cache[1]
        structural: list[tuple[int, float, frozenset]] = []
        if export.sport and export.home and export.away:
            rows = bridge_rows(export)
            for idx, (market, key, why, _detail) in enumerate(rows):
                if not key or why:
                    continue                            # unclassified / engine_unsupported / duplicate_key
                if market.status != OPEN or market_min_multiple(market) > 1:
                    continue
                qual = frozenset(
                    int(s.id) for s in market.selections
                    if s.offered and s.role and selection_min_multiple(s) <= 1)
                if not qual:
                    continue
                structural.append((idx, float(market.max_age or self._ttl), qual))
        result = {"structural": structural}
        state["elig_cache"] = (token, result)
        return result

    def _fixture_scheduling(self, fixture: Fixture, state: dict, structural: list, now: float) -> list:
        """Časovo aktuálne expirácie a MERANÁ kanálová atribúcia použiteľných trhov.

        Pre každý štrukturálne použiteľný trh: (expiry, bulk, v3_views, v2_views) –
        `bulk` len keď VŠETKY bunky potvrdzuje bulk kanál (v2/v3 alebo čerstvý posledný fetch v3 pohľadu),
        `v3_views` pohľady, ktoré bunku skutočne dodali vo svojej poslednej odpovedi (nestratia sa len preto,
        že medzitým prišiel novší detail), `v2_views` len v2 záznamy (NIE dôkaz v3 výnosu).
        """
        cells = state["cells"]
        v3_seen = state["v3_seen"]
        ss_id = (state["meta"] or {}).get("super_sport_id")
        recent_cutoff = now - self._ttl * 2

        def _opp_v3_views(opp_id: int) -> tuple[list[str], bool]:
            seen = v3_seen.get(opp_id)
            if not seen:
                return [], False
            active = []
            recent = False
            for vname, seen_at in seen.items():
                if seen_at >= self._view_last_at.get((vname, ss_id), 0.0):
                    active.append(vname)
                    if seen_at >= recent_cutoff:
                        recent = True
            return active, recent

        entries = []
        for idx, max_age, qual in structural:
            opps = state["opps"][idx] if idx < len(state["opps"]) else ()
            market = fixture.markets[idx]
            at, _prov = market_confirmed_at(fixture, market)
            expiry = (at + (market.max_age or max_age)) if at is not None else None
            # Trhový timestamp drží minimum VŠETKÝCH buniek vrátane zamknutých. Ak niektorú
            # nepotvrdzuje aktuálny bulk kanál (v2 alebo čerstvá posledná odpoveď v3 pohľadu),
            # samotným pohľadom nemožno sľúbiť obnovu celého trhu.
            bulk = bool(opps)
            if bulk:
                for opp in opps:
                    ev = cells.get(opp)
                    if ev is None:
                        bulk = False
                        break
                    if ev["channel"] != _CH_V2:
                        _, has_recent_v3 = _opp_v3_views(opp)
                        if not has_recent_v3 and not (ev["channel"] == _CH_BULK and not ev["view"]):
                            bulk = False
                            break
            v3: Counter[str] = Counter()
            v2: Counter[str] = Counter()
            for opp in qual:
                ev = cells.get(opp)
                active_v3, has_recent_v3 = _opp_v3_views(opp)
                for vname in active_v3:
                    v3[vname] += 1
                if ev is not None and ev["channel"] == _CH_V2 and ev["view"]:
                    v2[ev["view"]] += 1
                if ev is None or (ev["channel"] != _CH_V2 and not has_recent_v3
                                  and not (ev["channel"] == _CH_BULK and not ev["view"])):
                    bulk = False
            denom = len(qual)
            entries.append((expiry, bulk,
                            [(view, count / denom) for view, count in v3.items()],
                            [(view, count / denom) for view, count in v2.items()]))
        return entries


    # ------------------------------------------------------------------------ review a telemetria
    def _market_review(self, now: float, *, limit: int = 200, use_ttl: bool = True) -> tuple[bool, list[dict[str, Any]]]:
        """Stavové dopyty nemajú opakovane prechádzať celú ponuku pod zámkom brány."""
        helper = getattr(mapping, "collect_review_evidence", None)
        if not callable(helper):
            return False, []
        with self._lock:
            cached = self._review_cache.get(limit)
            if cached is not None:
                if cached[0] == self._mutations:
                    return True, list(cached[2])
                if use_ttl and cached[0] > 0 and 0.0 <= now - cached[1] < _REVIEW_REFRESH_SEC:
                    return True, list(cached[2])
            self._rebuild_due()
            mutations = self._mutations
            fixtures = [state["export"] for state in self._fixtures.values() if state["export"] is not None]
        rows = list(helper(fixtures, max_groups=limit))
        with self._lock:
            cur = self._review_cache.get(limit)
            if cur is None or (mutations, now) >= (cur[0], cur[1]):
                if limit not in self._review_cache and len(self._review_cache) >= 8:
                    self._review_cache.clear()
                self._review_cache[limit] = (mutations, now, list(rows))
        return True, list(rows)

    def review_evidence(self, *, limit: int = 200) -> list[dict[str, Any]]:
        """Zoskupená natívna evidencia neklasifikovaných trhov pre zdieľanú Review Queue (C10).

        Implementácia je v `mapping.collect_review_evidence` (vlastní ju NativeMeaning) – tu sa len
        dodávajú exportované zápasy. Bez helpera vracia prázdny zoznam (žiadna duplicitná logika).
        """
        _available, rows = self._market_review(self._clock(), limit=limit, use_ttl=False)
        return rows

    def _telemetry(self, now: float) -> dict:
        """C12 slovník v rozsahu, ktorý zdroj vie podložiť; `eligible` je source-side aproximácia
        (open + sémantika + ponúkaný výber s rolou + neexpirované), presné vyradenie robí bridge.
        `unknown` počty sú trhy/bunky, kde natívna odpoveď nenesie dostupnosť (neznáme ≠ zámok)."""
        native_m = native_s = classified_m = classified_s = eligible_m = eligible_s = 0
        expired_m = unknown_avail_s = 0
        ages: list[float] = []
        for eid, state in self._fixtures.items():
            fx = state["export"]
            if fx is None:
                continue
            for m in fx.markets:
                native_m += 1
                native_s += len(m.selections)
                if m.semantics is not None:
                    classified_m += 1
                    classified_s += len(m.selections)
                for s in m.selections:
                    ev = (s.extra or {}).get("cdp") or {}
                    if ev.get("enabled") is None and "enabled" in ev:
                        unknown_avail_s += 1
                at = m.confirmed_at
                if at:
                    ages.append(now - at)
                    if now - at > (m.max_age or self._ttl):
                        expired_m += 1
                        continue
                if at and fx.status == OPEN and m.status == OPEN and m.semantics is not None and any(s.offered and s.role for s in m.selections):
                    eligible_m += 1
                    eligible_s += sum(1 for s in m.selections if s.offered and s.role)
        ages.sort()

        def pct(p: float) -> float | None:
            return round(ages[min(len(ages) - 1, int(p * len(ages)))], 3) if ages else None
        denominator = len(ages)                      # trhy s potvrdením; bez neho percentá nemajú zmysel
        return {"native_markets_count": native_m, "native_selections_count": native_s,
                "classified_markets_count": classified_m, "classified_selections_count": classified_s,
                "eligible_markets_count": eligible_m, "eligible_selections_count": eligible_s,
                "expired_markets_count": expired_m,
                "expired_markets_pct": (round(100.0 * expired_m / denominator, 2) if denominator else None),
                "unknown_availability_selections_count": unknown_avail_s,
                "market_confirmed_age_sec": {"p50": pct(0.5), "p90": pct(0.9), "p95": pct(0.95),
                                             "p99": pct(0.99),
                                             "max": round(ages[-1], 3) if ages else None,
                                             "markets": denominator or None},
                "filtered_srl_events_count": self._filtered_srl,
                "eligible_note": "source-side aproximácia; presné vyradenie robí bridge export"}

    def status(self) -> dict:
        now = self._clock()
        market_review_available, market_review = self._market_review(now)
        with self._lock:
            self._rebuild_due()
            fixtures = [state["export"] for state in self._fixtures.values() if state["export"] is not None]
            sports: Counter[str] = Counter(str(fx.sport_raw) for fx in fixtures)
            last_detail = max((state["detail"]["captured"] for state in self._fixtures.values()
                               if state["detail"]), default=None)
            return {"accepted": self._accepted, "rejected": dict(self._rejected),
                    "last_accept_at": self._last_accept_at, "last_error": self._last_error,
                    "last_detail_at": last_detail,
                    "fixtures": len(fixtures),
                    "markets": sum(len(fx.markets) for fx in fixtures),
                    "selections": sum(len(m.selections) for fx in fixtures for m in fx.markets),
                    "sports": dict(sports),
                    "detailed": sum(1 for state in self._fixtures.values() if state["detail"]),
                    "complete": sum(1 for state in self._fixtures.values()
                                    if state["detail"] and state["detail"]["complete"]),
                    "filtered_srl_events": self._filtered_srl,
                    "identity_conflicts": sum(state["identity_conflicts"] for state in self._fixtures.values()),
                    "scopes": dict(self._scopes),
                    "market_review": market_review,
                    "market_review_available": market_review_available,
                    "exports": dict(self._exports),
                    "structure_manifest": self._manifest.stats(),
                    "telemetry": self._telemetry(now)}
