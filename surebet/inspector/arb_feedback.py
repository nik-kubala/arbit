"""Hodnotenie príležitostí majiteľom (owner feedback): append-only audit nad
identitou príležitosti, dve nezávislé dimenzie — pravidlá vyhodnotenia
(compatible/incompatible) a zhoda zápasu (correct_match/wrong_match).

Server je jediná autorita snapshotu: klient posiela len identitu, dimenziu,
rozhodnutie a voliteľnú poznámku; názvy zápasu/trhu, šport, stávkovky a nohy
sa skladajú z aktívnej dráhy A alebo z historickej epizódy. Žiadne riadky sa
nikdy neprepisujú ani nemažú — neskoršie hodnotenie len pribudne a čítanie
berie najnovší riadok na dimenziu. Feedback nikdy nemení pravidlá ani
párovanie; je to výlučne auditná stopa.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import threading
import time

DECISIONS = {"rules": frozenset(("compatible", "incompatible")),
             "match": frozenset(("correct_match", "wrong_match"))}
MAX_KEY_LEN = 512
MAX_NOTE_LEN = 500
_ALLOWED_FIELDS = frozenset(("key", "episode_since", "episode_id", "dimension",
                             "decision", "note", "lane"))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS arb_feedback(
    id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL, episode_since REAL NOT NULL,
    episode_id INTEGER, dimension TEXT NOT NULL, decision TEXT NOT NULL, note TEXT,
    created_at REAL NOT NULL, snapshot_json TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_arb_feedback_key_since ON arb_feedback(key, episode_since, dimension, id);
CREATE INDEX IF NOT EXISTS ix_arb_feedback_episode ON arb_feedback(episode_id, dimension, id);
"""


class FeedbackError(Exception):
    """Štruktúrovaná chyba feedback endpointu: stabilný kód + HTTP stav."""

    def __init__(self, code: str, status: int = 400):
        super().__init__(code)
        self.code = code
        self.status = status


class FeedbackValidationError(FeedbackError):
    def __init__(self, code: str = "parameters"):
        super().__init__(code, 400)


def _finite_number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    return num if math.isfinite(num) else None


def clean_key(value) -> str:
    if not isinstance(value, str):
        raise FeedbackValidationError()
    key = value.strip()
    if not key or len(key) > MAX_KEY_LEN:
        raise FeedbackValidationError()
    return key


def clean_since(value) -> float:
    num = _finite_number(value)
    if num is None or num <= 0:
        raise FeedbackValidationError()
    return num


def clean_episode_id(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise FeedbackValidationError()
    return value


def clean_note(value) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > MAX_NOTE_LEN:
        raise FeedbackValidationError()
    return value.strip() or None


def parse_feedback_body(body) -> dict:
    """Striktná validácia tela POST: povolené polia, povinná dimenzia+
    rozhodnutie z uzavretej množiny a práve jeden režim identity
    (episode_id, alebo key+episode_since). Vráti normalizovaný požiadavok."""
    if not isinstance(body, dict) or set(body) - _ALLOWED_FIELDS:
        raise FeedbackValidationError()
    if body.get("lane") not in (None, "A"):
        raise FeedbackValidationError("lane")
    dimension, decision = body.get("dimension"), body.get("decision")
    if not isinstance(dimension, str) or dimension not in DECISIONS \
            or not isinstance(decision, str) or decision not in DECISIONS[dimension]:
        raise FeedbackValidationError()
    key = body.get("key")
    since = body.get("episode_since")
    episode_id = body.get("episode_id")
    if episode_id is not None:
        episode_id = clean_episode_id(episode_id)
        key = clean_key(key) if key is not None else None
        since = clean_since(since) if since is not None else None
    elif key is not None and since is not None:
        key, since = clean_key(key), clean_since(since)
    else:
        raise FeedbackValidationError()
    return {"key": key, "episode_since": since, "episode_id": episode_id,
            "dimension": dimension, "decision": decision,
            "note": clean_note(body.get("note"))}


def _snapshot(rec: dict, *, episode_id, episode_since: float, group_key=None) -> dict:
    """Autoritatívny snapshot z vlastného serverového záznamu (aktívny alebo
    historický latest): udalosť, šport, trh a nohy s natívnymi názvami."""
    ev = rec.get("event") if isinstance(rec.get("event"), dict) else {}
    legs = []
    for leg in rec.get("legs") or ():
        if not isinstance(leg, dict):
            continue
        market_name, selection_name = leg.get("market_name"), leg.get("selection_name")
        bet_label = leg.get("bet_label") or " › ".join(
            x for x in (market_name, selection_name) if x) or leg.get("outcome")
        legs.append({"bookmaker": leg.get("bookmaker"), "outcome": leg.get("outcome"),
                     "price": _finite_number(leg.get("price")),
                     "market_name": market_name, "selection_name": selection_name,
                     "bet_label": bet_label,
                     "fixture": leg.get("fixture") or leg.get("fixture_id"),
                     "market_id": leg.get("market_id"), "selection_id": leg.get("selection_id")})
    market = rec.get("market")
    return {"key": str(rec.get("key") or ""), "episode_id": episode_id,
            "episode_since": float(episode_since),
            "group_key": group_key or rec.get("group_key"),
            "event": {"home": ev.get("home") or rec.get("home"),
                      "away": ev.get("away") or rec.get("away"),
                      "league": ev.get("league") or rec.get("league"),
                      "sport": ev.get("sport") or rec.get("sport"),
                      "start": _finite_number(ev.get("start") if ev.get("start") is not None else rec.get("start")),
                      "live": ev.get("live") if ev.get("live") is not None else rec.get("live")},
            "market": market,
            "market_key": str(rec.get("market_key") or rec.get("canonical_market") or market or ""),
            "label": rec.get("label"), "profit": _finite_number(rec.get("profit")),
            "state": rec.get("state"), "lane": rec.get("lane"),
            "books": sorted({str(l["bookmaker"]) for l in legs if l.get("bookmaker")}),
            "legs": legs}


def feedback_path_for(history_path: str) -> str:
    """Append store vedľa histórie: arb_history.sqlite3 → arb_feedback.sqlite3."""
    return os.path.join(os.path.dirname(os.path.abspath(history_path)), "arb_feedback.sqlite3")


def _episode_snapshot(ep: dict) -> dict:
    if str(ep.get("lane") or "") == "B":
        raise FeedbackError("lane", 400)
    latest = ep.get("latest")
    if not isinstance(latest, dict) or not ep.get("key"):
        raise FeedbackError("unknown_episode", 404)
    since = _finite_number(ep.get("since"))
    if since is None:
        raise FeedbackError("unknown_episode", 404)
    return _snapshot(latest, episode_id=ep.get("id"), episode_since=since,
                     group_key=ep.get("group_key"))



def _alias_pairs(hist, episode_id: int) -> list[tuple[str, float]]:
    """(key, alias_since) páry viazané na epizódu (vrátane kanonického since)
    pre GET dohľadanie feedbacku zapísaného pod aliasovaným since aktívnej
    karty. História bez metódy → prázdne (len kanonický pár volajúceho)."""
    fn = getattr(hist, "episode_alias_pairs", None)
    if not callable(fn):
        return []
    try:
        pairs = fn(int(episode_id))
    except Exception:
        return []
    out = []
    for pair in pairs or ():
        try:
            p_key, p_since = pair
            num = _finite_number(p_since)
            if isinstance(p_key, str) and p_key and num is not None:
                out.append((p_key, num))
        except (TypeError, ValueError):
            continue
    return out

def resolve_snapshot(arb, *, key=None, episode_since=None, episode_id=None) -> dict:
    """Identitu preloží na autoritatívny snapshot. História len cez
    episode_id (key+since z epizódy; prípadné klientské hodnoty musia
    sedieť). Aktívna príležitosť výlučne cez ArbSearch.opportunity_snapshot
    (dráha A) — bez nej fail closed 503, nikdy súkromný fallback. Keď
    aktívny záznam medzitým skončil, presný history.episode_by_key_since
    (ak ho história ponúka) ho zachytí ako históriu."""
    if episode_id is not None:
        hist = getattr(arb, "history", None)
        if hist is None:
            raise FeedbackError("feedback_unavailable", 503)
        ep = hist.episode(int(episode_id))
        if ep is None:
            raise FeedbackError("unknown_episode", 404)
        snap = _episode_snapshot(ep)
        if key is not None and key != snap["key"]:
            raise FeedbackError("identity_mismatch", 409)
        if episode_since is not None and float(episode_since) != snap["episode_since"]:
            raise FeedbackError("identity_mismatch", 409)
        return snap
    method = getattr(arb, "opportunity_snapshot", None)
    if not callable(method):
        raise FeedbackError("feedback_unavailable", 503)
    try:
        rec = method(key)
    except FeedbackError:
        raise
    except Exception:
        raise FeedbackError("feedback_unavailable", 503) from None
    if rec is None:
        hist = getattr(arb, "history", None)
        lookup = getattr(hist, "episode_by_key_since", None) if hist is not None else None
        if callable(lookup):
            try:
                ep = lookup(key, float(episode_since), lane="A")
            except sqlite3.Error:
                ep = None
            if isinstance(ep, dict):
                # Alias: kanonická epizóda má pôvodný since, nie alias_since
                # karty — dôverujeme presnému/aliasovému lookupu histórie
                # (key musí sedieť), nie rovnosti since.
                snap = _episode_snapshot(ep)
                if snap["key"] == key:
                    return snap
        raise FeedbackError("unknown_opportunity", 404)
    if not isinstance(rec, dict):
        raise FeedbackError("unknown_opportunity", 404)
    since = next((_finite_number(rec.get(f)) for f in ("active_since", "first_seen", "since")
                  if _finite_number(rec.get(f)) is not None), None)
    if since is None:
        raise FeedbackError("unknown_opportunity", 404)
    if float(episode_since) != since:
        raise FeedbackError("identity_mismatch", 409)
    return _snapshot(rec, episode_id=None, episode_since=since)


class ArbFeedback:
    """Append-only SQLite audit vedľa arb_history.sqlite3 (rovnaký adresár)."""

    def __init__(self, path: str, *, clock=time.time, timeout: float = 30.0):
        self.path = path
        self._clock = clock
        self._lock = threading.RLock()
        self._closed = False
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._con = sqlite3.connect(path, check_same_thread=False,
                                    isolation_level=None, timeout=float(timeout))
        self._con.row_factory = sqlite3.Row
        try:
            self._con.execute(f"PRAGMA busy_timeout = {int(float(timeout) * 1000)}")
            self._con.execute("PRAGMA synchronous=FULL")
            try:
                self._con.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError:
                pass
            self._con.executescript(_SCHEMA)
        except BaseException:
            self._con.close()
            raise

    @staticmethod
    def _public(row, *, with_snapshot: bool = False) -> dict:
        out = {"id": row["id"], "key": row["key"], "episode_since": row["episode_since"],
               "episode_id": row["episode_id"], "dimension": row["dimension"],
               "decision": row["decision"], "note": row["note"],
               "created_at": row["created_at"]}
        if with_snapshot:
            try:
                out["snapshot"] = json.loads(row["snapshot_json"])
            except (TypeError, ValueError):
                out["snapshot"] = None
        return out

    def append(self, row: dict) -> dict:
        """Validovaný riadok pribudne; nikdy sa nič neprepisuje."""
        if not isinstance(row, dict):
            raise FeedbackValidationError()
        key = clean_key(row.get("key"))
        since = clean_since(row.get("episode_since"))
        episode_id = row.get("episode_id")
        episode_id = clean_episode_id(episode_id) if episode_id is not None else None
        dimension, decision = row.get("dimension"), row.get("decision")
        if dimension not in DECISIONS or decision not in DECISIONS.get(dimension, ()):
            raise FeedbackValidationError()
        note = clean_note(row.get("note"))
        snapshot = row.get("snapshot")
        if not isinstance(snapshot, dict):
            raise FeedbackValidationError()
        try:
            payload = json.dumps(snapshot, ensure_ascii=False, allow_nan=False,
                                 separators=(",", ":"), default=str)
        except (TypeError, ValueError):
            raise FeedbackValidationError() from None
        created_at = _finite_number(self._clock())
        if created_at is None:
            raise FeedbackValidationError()
        with self._lock:
            cur = self._con.execute(
                "INSERT INTO arb_feedback (key, episode_since, episode_id, dimension,"
                " decision, note, created_at, snapshot_json) VALUES (?,?,?,?,?,?,?,?)",
                (key, since, episode_id, dimension, decision, note, created_at, payload))
            row_id = cur.lastrowid
        got = self.get(row_id)
        if got is None:                      # spojením sa práve zapisovalo inde
            raise FeedbackError("feedback_unavailable", 503)
        return got

    def get(self, row_id: int) -> dict | None:
        with self._lock:
            row = self._con.execute("SELECT * FROM arb_feedback WHERE id = ?",
                                    (int(row_id),)).fetchone()
        return self._public(row, with_snapshot=True) if row is not None else None

    def latest(self, identities: list[dict]) -> list[dict]:
        """Najnovší riadok na každú dimenziu nezávisle. Identita matchuje
        (key, episode_since) ALEBO episode_id, takže dohľadanie podľa
        episode_id vidí aj skorší feedback zapísaný bez episode_id."""
        out = []
        with self._lock:
            for ident in identities:
                key, since, episode_id = ident.get("key"), ident.get("episode_since"), ident.get("episode_id")
                conds, args, pairs = [], [], set()
                if key is not None and since is not None:
                    pairs.add((key, float(since)))
                if episode_id is not None:
                    conds.append("episode_id = ?")
                    args.append(int(episode_id))
                    # Aktívna karta mohla hlasovať pod aliasom ešte pred pridelením ID.
                    pairs.update((k, float(t)) for k, t in self._con.execute(
                        "SELECT DISTINCT key, episode_since FROM arb_feedback WHERE episode_id = ?",
                        (int(episode_id),)))
                    hist = ident.get("_history")
                    if hist is not None:
                        pairs.update(_alias_pairs(hist, int(episode_id)))
                for pair in pairs:
                    conds.append("(key = ? AND episode_since = ?)")
                    args.extend(pair)
                entry = {"key": key, "episode_since": (float(since) if since is not None else None),
                         "episode_id": episode_id, "rules": None, "match": None}
                if conds:
                    where = "(" + " OR ".join(conds) + ")"
                    for dim in ("rules", "match"):
                        row = self._con.execute(
                            f"SELECT * FROM arb_feedback WHERE {where} AND dimension = ?"
                            " ORDER BY id DESC LIMIT 1", [*args, dim]).fetchone()
                        if row is not None:
                            entry[dim] = self._public(row)
                            if entry["key"] is None:
                                entry["key"] = row["key"]
                            if entry["episode_since"] is None:
                                entry["episode_since"] = row["episode_since"]
                            if entry["episode_id"] is None:
                                entry["episode_id"] = row["episode_id"]
                out.append(entry)
        return out

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._con.close()
