"""Trvalý register párovacích rozhodnutí (WP2.B1, plán 8.5 / D3).

Jeden SQLite súbor v pracovnom adresári scanneru (git-ignored; nikdy kurzy ani
tajomstvá). Vrstva 2 resolvera (integrácia do matcher.resolve príde neskôr) tu
nachádza cachované rozhodnutia: kľúč (stávkovka, ID zápasu, fáza), platné len
kým sa nezmení identity_hash a verzia pravidiel.

Pravidlá z plánu 8.5:
- WAL + busy_timeout, krátke transakcie; scanner zapisuje z JEDNOHO vlákna na
  pozadí (write-behind, jedna dávková transakcia za cyklus) – sken nikdy
  nečaká na disk (S5: ≤ 50 ms na cyklus mimo skenového vlákna).
- Migrácie len vpred, číslované, podľa PRAGMA user_version; pred migráciou
  denná online záloha (Connection.backup) vedľa registra. Panel nikdy
  nemigruje a odmieta zapisovať do novšej schémy než pozná.
- PRAGMA quick_check pri štarte; pri zlyhaní sa súbor presunie bokom (NIKDY
  sa nemaže), obnoví sa posledná záloha; bez použiteľného registra beží
  resolver stateless a `different` verdikty sa stále aplikujú z JSON zrkadla.
- Retencia: fixture_link/pair_decision 14 dní po štarte, review_item/audit
  180 dní; entity a aliasy sa nemažú.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import queue
import shutil
import sqlite3
import threading
import time
import weakref
from collections import OrderedDict
from dataclasses import dataclass
from functools import lru_cache, partial
from pathlib import Path
from types import MappingProxyType

from . import identity as _identity
from .matcher import normalize as _normalize
from .models import Event, canonical_event_id

# bucket začiatku v identity hashi: malý posun času nezmení identitu zápasu,
# posun cez bucket áno (zápas „niekde inde“ = nové rozhodnutie)
START_BUCKET_SEC = 300
# svedectvá prepojenia súťaží v alias_corroboration: šport s touto predponou
COMP_PREFIX = "comp:"

# schéma v1: presne tabuľky plánu 8.5 vrátane čiastočných unikátnych indexov
_SCHEMA = [
    "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE entity(
      id INTEGER PRIMARY KEY,
      kind TEXT NOT NULL CHECK(kind IN ('team','person','pair')),
      sport TEXT NOT NULL,
      squad_gender TEXT NOT NULL DEFAULT 'unknown',
      squad_age TEXT NOT NULL DEFAULT 'unknown',
      squad_reserve TEXT NOT NULL DEFAULT 'unknown',
      country TEXT,
      merged_into INTEGER REFERENCES entity(id))""",
    """CREATE TABLE participant_alias(
      id INTEGER PRIMARY KEY,
      family TEXT NOT NULL, sport TEXT NOT NULL, norm_name TEXT NOT NULL,
      squad_key TEXT NOT NULL DEFAULT 'unknown',
      entity_id INTEGER NOT NULL REFERENCES entity(id),
      source TEXT NOT NULL CHECK(source IN ('seed','anchor','corroborated','review')),
      confidence REAL, evidence_json TEXT,
      first_seen REAL, last_seen REAL, hits INTEGER NOT NULL DEFAULT 0,
      status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','revoked')))""",
    "CREATE UNIQUE INDEX ux_alias_active ON participant_alias(family, sport, norm_name, squad_key) WHERE status='active'",
    "CREATE INDEX ix_alias_entity ON participant_alias(entity_id)",
    """CREATE TABLE competition_alias(
      family TEXT NOT NULL, sport TEXT NOT NULL, competition_key TEXT NOT NULL,
      name TEXT, country TEXT,
      PRIMARY KEY(family, sport, competition_key))""",
    """CREATE TABLE fixture_link(
      bookmaker TEXT NOT NULL, fixture_id TEXT NOT NULL, phase TEXT NOT NULL,
      identity_hash TEXT NOT NULL,
      canonical_event_id TEXT,
      orientation TEXT NOT NULL DEFAULT 'unknown' CHECK(orientation IN ('same','swapped','unknown')),
      status TEXT NOT NULL CHECK(status IN ('match','ambiguous','distinct','unmatched')),
      tier INTEGER, confidence REAL, rule_version TEXT,
      alias_ids TEXT, evidence_json TEXT, decided_at REAL, last_seen REAL,
      start_ts REAL,
      PRIMARY KEY(bookmaker, fixture_id, phase))""",
    "CREATE INDEX ix_link_canonical ON fixture_link(canonical_event_id)",
    "CREATE INDEX ix_link_start ON fixture_link(start_ts)",
    """CREATE TABLE pair_decision(
      a_bookmaker TEXT NOT NULL, a_fixture TEXT NOT NULL,
      b_bookmaker TEXT NOT NULL, b_fixture TEXT NOT NULL,
      a_hash TEXT, b_hash TEXT,
      outcome TEXT NOT NULL CHECK(outcome IN ('ambiguous','distinct')),
      tier INTEGER, reasons TEXT, evidence_json TEXT, decided_at REAL, start_ts REAL,
      PRIMARY KEY(a_bookmaker, a_fixture, b_bookmaker, b_fixture),
      CHECK((a_bookmaker, a_fixture) < (b_bookmaker, b_fixture)))""",
    """CREATE TABLE override(
      id INTEGER PRIMARY KEY,
      scope TEXT NOT NULL CHECK(scope IN ('pair','alias','fixture')),
      scope_key TEXT NOT NULL,
      verdict TEXT NOT NULL CHECK(verdict IN ('same','same_swapped','different')),
      author TEXT, reason TEXT,
      created_at REAL NOT NULL, revoked_at REAL)""",
    "CREATE UNIQUE INDEX ux_override_active ON override(scope, scope_key) WHERE revoked_at IS NULL",
    """CREATE TABLE review_item(
      id INTEGER PRIMARY KEY,
      pair_key TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','confirmed','rejected','expired','superseded')),
      reasons TEXT, evidence_json TEXT, opp_json TEXT,
      opened_at REAL NOT NULL, resolved_at REAL, resolver TEXT)""",
    "CREATE UNIQUE INDEX ux_review_open ON review_item(pair_key) WHERE status='open'",
    """CREATE TABLE audit(
      id INTEGER PRIMARY KEY, at REAL NOT NULL, subject TEXT NOT NULL, action TEXT NOT NULL, detail TEXT)""",
    "CREATE INDEX ix_audit_subject ON audit(subject, at)",
    """CREATE TABLE alias_corroboration(
      sport TEXT NOT NULL, na TEXT NOT NULL, nb TEXT NOT NULL,
      pair_key TEXT NOT NULL, tier INTEGER, first_seen REAL NOT NULL, last_seen REAL NOT NULL,
      PRIMARY KEY(sport, na, nb, pair_key))""",
]

# Overené scoped identity (evidence_snapshot). Rodiny 'participant' (presne
# normalizované natívne meno, normalizuje volajúci), 'competition' (natívne ID
# súťaže) a 'external' (presný namespaced odkaz, napr. 'sportradar:123').
# Kandidáti sú len návrhy: nikdy neaktualizujú overené riadky.
_REGISTRY_SCHEMA = [
    """CREATE TABLE verified_binding(
      kind TEXT NOT NULL CHECK(kind IN ('participant','competition','external')),
      bookmaker TEXT NOT NULL, source TEXT NOT NULL, sport TEXT NOT NULL,
      native TEXT NOT NULL, canonical TEXT NOT NULL, confidence REAL,
      provenance TEXT NOT NULL, author TEXT NOT NULL,
      verified_at REAL NOT NULL, valid_until REAL, revoked_at REAL,
      revoke_author TEXT, revoke_reason TEXT,
      PRIMARY KEY(kind, bookmaker, source, sport, native))""",
    """CREATE TABLE identity_candidate(
      kind TEXT NOT NULL CHECK(kind IN ('participant','competition','external')),
      bookmaker TEXT NOT NULL, source TEXT NOT NULL, sport TEXT NOT NULL,
      native TEXT NOT NULL, canonical TEXT NOT NULL, evidence_json TEXT,
      first_seen REAL NOT NULL, last_seen REAL NOT NULL, hits INTEGER NOT NULL DEFAULT 1,
      PRIMARY KEY(kind, bookmaker, source, sport, native, canonical))""",
    # Novšie registre: štruktúrovaný pôvod (JSON). Migrácia (len init) doplní
    # stĺpec; čítanie aj zápis vyžadujú presne aktuálnu schému.
    "ALTER TABLE verified_binding ADD COLUMN lineage TEXT",
    # v3: nový druh 'participant_id' (presné natívne ID účastníka). SQLite nevie
    # zmeniť CHECK, preto rebuild; poradie stĺpcov musí ostať (INSERT SELECT *).
    "ALTER TABLE verified_binding RENAME TO verified_binding_v2",
    """CREATE TABLE verified_binding(
      kind TEXT NOT NULL CHECK(kind IN ('participant','competition','external','participant_id')),
      bookmaker TEXT NOT NULL, source TEXT NOT NULL, sport TEXT NOT NULL,
      native TEXT NOT NULL, canonical TEXT NOT NULL, confidence REAL,
      provenance TEXT NOT NULL, author TEXT NOT NULL,
      verified_at REAL NOT NULL, valid_until REAL, revoked_at REAL,
      revoke_author TEXT, revoke_reason TEXT, lineage TEXT,
      PRIMARY KEY(kind, bookmaker, source, sport, native))""",
    "INSERT INTO verified_binding SELECT * FROM verified_binding_v2",
    "DROP TABLE verified_binding_v2",
    "ALTER TABLE identity_candidate RENAME TO identity_candidate_v2",
    """CREATE TABLE identity_candidate(
      kind TEXT NOT NULL CHECK(kind IN ('participant','competition','external','participant_id')),
      bookmaker TEXT NOT NULL, source TEXT NOT NULL, sport TEXT NOT NULL,
      native TEXT NOT NULL, canonical TEXT NOT NULL, evidence_json TEXT,
      first_seen REAL NOT NULL, last_seen REAL NOT NULL, hits INTEGER NOT NULL DEFAULT 1,
      PRIMARY KEY(kind, bookmaker, source, sport, native, canonical))""",
    "INSERT INTO identity_candidate SELECT * FROM identity_candidate_v2",
    "DROP TABLE identity_candidate_v2",
    # v29 (Wave 1 P4+P7): adaptívne učenie z nezávislej koroborácie a životný cyklus mapovaní
    """CREATE TABLE learning_observation(
      id INTEGER PRIMARY KEY,
      kind TEXT NOT NULL CHECK(kind IN ('participant','competition','external','participant_id')),
      bookmaker TEXT NOT NULL, source TEXT NOT NULL, sport TEXT NOT NULL,
      native TEXT NOT NULL, canonical TEXT NOT NULL,
      fixture_key TEXT NOT NULL, opponent_key TEXT NOT NULL,
      anchor_ref TEXT, evidence_source TEXT NOT NULL,
      upstream_family TEXT NOT NULL,
      event_start REAL NOT NULL, observed_at REAL NOT NULL,
      UNIQUE(kind, bookmaker, source, sport, native, canonical, fixture_key))""",
    "CREATE INDEX ix_learn_obs_key ON learning_observation(kind, bookmaker, source, sport, native)",
    """CREATE TABLE mapping_lifecycle(
      kind TEXT NOT NULL CHECK(kind IN ('participant','competition','external','participant_id')),
      bookmaker TEXT NOT NULL, source TEXT NOT NULL, sport TEXT NOT NULL,
      native TEXT NOT NULL, canonical TEXT NOT NULL,
      state TEXT NOT NULL CHECK(state IN ('CANDIDATE','VERIFIED','QUARANTINED','REJECTED','REVOKED')),
      revision INTEGER NOT NULL DEFAULT 1,
      confidence REAL NOT NULL DEFAULT 0.0,
      provenance TEXT, reason TEXT, evidence_json TEXT, dependents_json TEXT,
      created_at REAL NOT NULL, updated_at REAL NOT NULL,
      PRIMARY KEY(kind, bookmaker, source, sport, native))""",
    "CREATE INDEX ix_lifecycle_state ON mapping_lifecycle(state, updated_at)",
]
_SCHEMA = _SCHEMA + _REGISTRY_SCHEMA
_REGISTRY_VER = len(_SCHEMA) - len(_REGISTRY_SCHEMA)   # ver < toto: tabuľky ešte neexistujú

VERIFIED_KINDS = ("participant", "competition", "external", "participant_id")


class SchemaTooNew(RuntimeError):
    """Register má novšiu schému, než tento kód pozná – zdravý súbor sa
    NESMIE presúvať bokom ani prepisovať (starý kód musí odísť do stateless)."""


def _conn(path) -> sqlite3.Connection:
    c = sqlite3.connect(str(path), timeout=5.0, isolation_level=None)
    c.row_factory = sqlite3.Row
    return c


def _is_corruption(error: sqlite3.DatabaseError) -> bool:
    """Poškodený obsah súboru, nie zámok, práva alebo disk. SQLITE_ERROR pri otvorení
    znamená nepodporovaný formát hlavičky, hoci ho Python hlási ako OperationalError."""
    if not isinstance(error, sqlite3.OperationalError):
        return True
    code = getattr(error, "sqlite_errorcode", None)
    return code is not None and code & 0xFF == sqlite3.SQLITE_ERROR


def identity_hash(ev: Event, v2: bool | None = None) -> str:
    """Hash identity zápasu (plán 8.5 bod 1): šport, fáza (live flag),
    normalizované mená, bucket začiatku, súťaž (ID, inak meno), súťažná trieda
    oboch strán, druh účastníka a referencie tretích strán. Normalizácia a
    trieda sa berú z existujúcich matcher/identity (len čítanie)."""
    if v2 is None:
        from . import config
        v2 = bool(getattr(config, "MATCH_V2", False))
    kind, hcls, acls = _identity.participant_class(ev.home, ev.away, ev.sport, ev.league or "")
    comp = (ev.competition_id or _normalize(ev.league or "", v2)).strip()
    refs = "|".join(f"{k}={v}" for k, v in sorted((ev.refs or {}).items()))
    parts = [ev.sport, "live" if ev.live else "pre",
             _normalize(ev.home, v2), _normalize(ev.away, v2),
             str(int(ev.start.timestamp() // START_BUCKET_SEC)), comp,
             str(hcls), str(acls), kind, refs]
    return hashlib.sha1("\x1f".join(parts).encode()).hexdigest()


def order_pair(a_book: str, a_fix: str, b_book: str, b_fix: str) -> tuple:
    """Usporiadaný kľúč páru – CHECK v pair_decision ho vynucuje."""
    return (a_book, a_fix, b_book, b_fix) if (a_book, a_fix) < (b_book, b_fix) else (b_book, b_fix, a_book, a_fix)


def open_default() -> "MatchStore | None":
    """Register podľa MATCH_STORE=1, inak None (integrácia do resolvera)."""
    from . import config as cfg
    return MatchStore() if cfg.MATCH_STORE else None


# ---------- overené scoped identity: read-only snapshot (oba procesy) ----------

class _EvidenceVersionCache:
    """Non-field slot so dataclasses.fields/asdict/astuple/replace/eq/hash stay unchanged."""
    __slots__ = ("_version_cache",)


@dataclass(frozen=True, slots=True)
class EvidenceRecord(_EvidenceVersionCache):
    """Jeden explicitne overený scoped binding. `active` je odvodené od now
    snapshotu (revokácia / valid_until), takže aj hash/version sa mení pri
    revokácii a expirácii. `canonical` je presne to, čo overil človek."""
    kind: str
    bookmaker: str
    source: str
    sport: str
    native: str
    canonical: str
    confidence: float
    provenance: str
    author: str
    verified_at: float
    valid_until: float | None
    revoked_at: float | None
    active: bool
    lineage: str = ""

    def __post_init__(self):
        object.__setattr__(self, "_version_cache", None)

    @property
    def version(self) -> str:
        try:
            cached = self._version_cache
        except AttributeError:
            cached = None
        if cached is not None:
            return cached
        raw = json.dumps([self.kind, self.bookmaker, self.source, self.sport, self.native,
                          self.canonical, self.confidence, self.provenance, self.author,
                          self.verified_at, self.valid_until, self.revoked_at, self.active,
                          self.lineage],
                         ensure_ascii=False, separators=(",", ":"))
        digest = hashlib.sha1(raw.encode()).hexdigest()
        object.__setattr__(self, "_version_cache", digest)
        return digest


class _ScopeBindings:
    """Memo patrí nemennej verzii prúdu. Po revokácii nedrží staré generácie registra."""
    __slots__ = ("rows", "derive")

    def __init__(self, rows):
        self.rows = MappingProxyType(rows)
        self.derive = lru_cache(maxsize=1024)(partial(_identity._derive_fixture, self.rows.get))


_EMPTY_SCOPE = _ScopeBindings({})

# Hodnota C1 alebo celý kľúč položky (stávkovka, šport, native) pre zložený namespace.
_ExternalKey = str | tuple[str, str, str]


class EvidenceSnapshot:
    """Nemenný obraz registra pre jeden resolver cyklus. `denied` sú operátorské
    zákazy párov (scope 'pair', verdikt 'different'), aby ich rechecky videli aj
    pri MATCH_STORE=0. Pri `available=False` je register nečitateľný/novší/poškodený
    – volajúci nesmie prázdne `denied` čítať ako 'žiadne zákazy' (fail closed)."""
    __slots__ = ("at", "available", "records", "denied", "revision", "_index", "_external", "_participants",
                 "fixture_members", "fixture_active_members", "fixture_ids")

    def __init__(self, at: float, available: bool, records: tuple[EvidenceRecord, ...],
                 denied: frozenset[str], previous=None):
        self.at = at
        self.available = available
        self.records = records
        self.denied = denied
        self.revision = _registry_revision(available, records, denied)
        scopes = {}
        for r in records:
            scopes.setdefault((r.bookmaker, r.source, r.sport), {})[r.kind, r.native] = r
        self._index = {}
        for key, rows in scopes.items():
            old = previous._index.get(key) if previous is not None else None
            # Nezmenená autorita prúdu si ponechá memo aj po zmene iného prúdu alebo zákazu páru.
            self._index[key] = old if old is not None and old.rows == rows else _ScopeBindings(rows)
        self._participants = {}
        self.fixture_members = {}
        self.fixture_active_members = {}
        self.fixture_ids = set()
        self._external: dict[str, set[_ExternalKey]] = {}
        fx_roles: dict[tuple, set[str]] = {}
        for r in records:
            if r.kind == "external" and ":" in r.native:
                values = self._external.setdefault(r.canonical, set())
                raw = r.native.partition(":")[2]
                values.add(raw)
                if ":" in raw:
                    # Jediný ďalší kľúč pokrýva všetky neskoršie miesta delenia
                    # bez výroby všetkých prípon a vyhľadávania krátkych cudzích ID.
                    values.add((r.bookmaker, r.sport, r.native))
            if r.kind in ("participant", "competition") and r.native.startswith(_identity.FIXTURE_PROOF_PREFIX):
                parsed = _identity.parse_fixture_proof_native(r.native)
                if parsed is not None and (parsed[0] == "comp") == (r.kind == "competition"):
                    mid = f"{r.bookmaker}:{parsed[1]}"
                    self.fixture_ids.add(mid)
                    if _fx_prov_ok(r.provenance):
                        prov = json.loads(r.provenance)
                        lin = (prov["file"], prov["proposal"])
                        self.fixture_members.setdefault(lin, set()).add(mid)
                        if r.active:
                            tkey = (lin, mid, r.source, r.sport, parsed[2], parsed[3], parsed[4], parsed[5])
                            fx_roles.setdefault(tkey, set()).add(parsed[0])
                    # Fx riadok inverzne registrujeme vloženým natívnym menom, nie
                    # surovým fxv1| kľúčom: candidate_index_keys tak nájde všetky
                    # zápasy (aj konkurenčné/revokované) cez ("participant", meno).
                    if r.kind == "participant":
                        embedded = parsed[3] if parsed[0] == "home" else parsed[4] \
                            if parsed[0] == "away" else None
                        if embedded:
                            self._participants.setdefault((r.sport, r.canonical), set()) \
                                .add(("participant", embedded))
                    continue
            if r.kind in ("participant", "participant_id"):
                self._participants.setdefault((r.sport, r.canonical), set()).add((r.kind, r.native))
        for tkey, roles in fx_roles.items():
            if roles == {"home", "away", "comp"}:
                lin, mid = tkey[0], tkey[1]
                self.fixture_active_members.setdefault(lin, set()).add(mid)

    def participant_names(self, sport, canonical):
        # Aj tombstony: observed=True ich musí nájsť a zablokovať starú identitu.
        return self._participants.get((sport, canonical), ())

    def bindings(self, book, source, sport):
        return self._index.get((book, source, sport), _EMPTY_SCOPE)

    def lookup(self, kind: str, bookmaker: str, source: str, sport: str,
               native: str) -> EvidenceRecord | None:
        """Presná zhoda kľúčov (žiadna normalizácia ani fallback na legacy
        aliasy). Tombstone (neaktívny riadok) sa vracia tiež – chýba = None."""
        return self.bindings(bookmaker, source, sport).rows.get((kind, native))

    def external_values(self, anchors) -> set[_ExternalKey]:
        """Len kľúče kandidátov. Presnú väzbu vrátane prúdu overuje identity._external."""
        return {raw for kind, key in anchors if kind == "external" for raw in self._external.get(key, ())}

    def __repr__(self) -> str:
        return (f"EvidenceSnapshot(at={self.at!r}, available={self.available!r}, "
                f"records={len(self.records)}, denied={len(self.denied)}, "
                f"revision={self.revision!r})")


_UNAVAILABLE_REV = hashlib.sha1(b"unavailable").hexdigest()
_EVIDENCE_READERS = threading.local()


class _EvidenceReader:
    """One cached read-only connection per worker, released with its thread-local owner."""

    def __init__(self, path: Path, file_id: tuple):
        self.file_id = file_id
        # Only the owning worker queries this connection. Thread-local cleanup
        # (or interpreter shutdown) can run on a different thread.
        self.db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5.0,
                                  check_same_thread=False)
        self.close = weakref.finalize(self, self.db.close)
        self.db.row_factory = sqlite3.Row
        self.version = self.snapshot = self.until = None


def _close_evidence_reader() -> None:
    reader = getattr(_EVIDENCE_READERS, "reader", None)
    if reader is not None:
        del _EVIDENCE_READERS.reader
        reader.close()


def _registry_revision(available: bool, records: tuple[EvidenceRecord, ...],
                       denied: frozenset[str]) -> str:
    """Deterministická revízia: zoradené verzie overených riadkov (vrátane
    neaktívnych/expirovaných) + zákazy párov. Kandidáti ani čas snapshotu do
    revízie nevstupujú; zmena platnosti (expirácia) áno."""
    if not available:
        return _UNAVAILABLE_REV
    payload = "\x1f".join(sorted(r.version for r in records)) + "\x1e" + "\x1f".join(sorted(denied))
    return hashlib.sha1(payload.encode()).hexdigest()


def evidence_snapshot(path: str | os.PathLike | None = None, *,
                      now: float | None = None) -> EvidenceSnapshot:
    """Read-only obraz overeného registra; nezávisí od MATCH_STORE a nikdy
    nemigruje ani nezapisuje. Chýbajúci súbor aj schéma bez registra sú
    nedostupné (fail closed) – registrácia vyžaduje explicitný init/migráciu,
    aby vymazanie súboru potichu nezapojilo statické kotvy ani nezmazalo
    zákazy. Nečitateľný/poškodený/novší súbor alebo poškodený riadok = tiež
    unavailable, nikdy výnimka."""
    from . import config as cfg
    at = time.time() if now is None else float(now)
    unavailable = EvidenceSnapshot(at, False, (), frozenset())
    f = Path(path) if path is not None else Path(cfg.MATCH_STORE_FILE)
    try:
        f = f.resolve()
        marker = Path(str(f) + RECOVERY_MARKER_SUFFIX)
        if marker.exists():
            _close_evidence_reader()
            return unavailable
        st = f.stat()
        file_id = (f, st.st_dev, st.st_ino)
        reader = getattr(_EVIDENCE_READERS, "reader", None)
        if reader is None or reader.file_id != file_id:
            _close_evidence_reader()
            reader = _EvidenceReader(f, file_id)
            _EVIDENCE_READERS.reader = reader
        c = reader.db
        version = c.execute("PRAGMA data_version").fetchone()[0]
        snap = reader.snapshot
        if snap is None or version != reader.version or at < snap.at or at >= reader.until:
            # data_version platí pre toto spojenie. Čítaj ho pred transakciou, aby súbežný
            # commit nanajvýš vyvolal nadbytočné ďalšie čítanie, nie znovupoužitie starej snímky.
            with c:
                c.execute("BEGIN")
                # Starý/čiastočný register nie je prázdny register: bez presnej
                # aktuálnej schémy (aj pre prázdne tabuľky) je snapshot nedostupný.
                if not _schema_current(c):
                    return unavailable
                denied = frozenset(r[0] for r in c.execute(
                    "SELECT scope_key FROM override WHERE scope='pair' "
                    "AND verdict='different' AND revoked_at IS NULL"))
                records = tuple(_evidence_record(r, at) for r in c.execute("SELECT * FROM verified_binding"))
            snap = EvidenceSnapshot(at, True, records, denied, previous=snap)
            until = min((r.valid_until for r in records if r.active and r.valid_until is not None),
                        default=float("inf"))
            reader.version, reader.snapshot, reader.until = version, snap, until
        current = f.stat()
        if marker.exists() or (current.st_dev, current.st_ino) != file_id[1:]:
            _close_evidence_reader()
            return unavailable
        return snap
    except (sqlite3.Error, OSError, TypeError, ValueError, KeyError, IndexError):
        _close_evidence_reader()
        return unavailable


def _evidence_record(r: sqlite3.Row, at: float) -> EvidenceRecord:
    return EvidenceRecord(
        r["kind"], r["bookmaker"], r["source"], r["sport"], r["native"], r["canonical"],
        1.0 if r["confidence"] is None else float(r["confidence"]),
        r["provenance"], r["author"], r["verified_at"], r["valid_until"], r["revoked_at"],
        r["revoked_at"] is None and (r["valid_until"] is None or at < r["valid_until"]),
        r["lineage"] or "")


_CAND_SEEN: OrderedDict = OrderedDict()   # (abs cesta, kľúč) – v procese sa ten istý návrh nezapisuje dvakrát
_CAND_SEEN_MAX = 4096
_CAND_REJECT: dict[str, tuple] = {}   # abs cesta -> pečiatka registra bez aktuálnej schémy


def _store_stamp(f: Path) -> tuple:
    """Pečiatka súboru vrátane WAL (migrácia sa do hlavného súboru dostane až
    checkpointom); zmena = znovu overiť schému."""
    out = []
    for p in (f, Path(str(f) + "-wal")):
        try:
            st = p.stat()
            out.append((st.st_mtime_ns, st.st_size))
        except OSError:
            out.append((0, 0))
    return tuple(out)


def note_candidate(path: str | os.PathLike | None = None, *, kind: str, bookmaker: str,
                   source: str, sport: str, native: str, canonical: str,
                   evidence: dict | None = None) -> int:
    """Návrh kandidáta do existujúceho registra (proposal-only). Nezapisuje do
    `verified_binding`, nemigruje a nič nevytvára: bez súboru alebo bez
    aktuálnej schémy vráti 0 (zamietnutie sa pamätá, kým sa súbor nezmení, aby
    sa SQLite neotváral pre každý ďalší návrh). Vhodné aj pre resolver pri
    MATCH_STORE=0."""
    _validate_binding(kind, bookmaker, source, sport, native, canonical)
    from . import config as cfg
    f = Path(path) if path is not None else Path(cfg.MATCH_STORE_FILE)
    if not f.exists():
        return 0
    resolved = str(f.resolve())
    stamp = _store_stamp(f)
    if _CAND_REJECT.get(resolved) == stamp:
        return 0
    key = (resolved, kind, bookmaker, source, sport, native, canonical)
    if key in _CAND_SEEN:
        _CAND_SEEN.move_to_end(key)
        return 0
    now = time.time()
    where = ("kind=? AND bookmaker=? AND source=? AND sport=? AND native=? AND canonical=?",
             (kind, bookmaker, source, sport, native, canonical))
    try:
        c = sqlite3.connect(resolved, timeout=cfg.MATCH_STORE_BUSY_MS / 1000.0,
                            isolation_level=None)
        try:
            c.execute(f"PRAGMA busy_timeout={int(cfg.MATCH_STORE_BUSY_MS)}")
            if c.execute("PRAGMA user_version").fetchone()[0] != len(_SCHEMA):
                _reject_candidate_store(resolved, stamp)
                return 0                    # migruje len CLI/MatchStore, nikdy resolver
            c.execute("BEGIN IMMEDIATE")
            row = c.execute(f"SELECT hits FROM identity_candidate WHERE {where[0]}", where[1]).fetchone()
            if row is None:
                c.execute("INSERT INTO identity_candidate(kind, bookmaker, source, sport, native, "
                          "canonical, evidence_json, first_seen, last_seen, hits) "
                          "VALUES(?,?,?,?,?,?,?,?,?,1)",
                          (kind, bookmaker, source, sport, native, canonical,
                           json.dumps(evidence, ensure_ascii=False) if evidence else None,
                           now, now))
                hits = 1
            else:
                c.execute("UPDATE identity_candidate SET last_seen=?, hits=hits+1, "
                          "evidence_json=COALESCE(?, evidence_json) WHERE " + where[0],
                          (now, json.dumps(evidence, ensure_ascii=False) if evidence else None,
                           *where[1]))
                hits = int(row[0]) + 1
            MatchStore._audit(c, f"candidate:{kind}:{bookmaker}:{source}:{sport}:{native}",
                              "candidate", canonical)
            c.execute("COMMIT")
        finally:
            c.close()
    except sqlite3.OperationalError as e:   # chýbajúca tabuľka = staršia schéma, nie lock
        if "no such table" in str(e).lower() or "no column" in str(e).lower():
            _reject_candidate_store(resolved, stamp)
        return 0
    except sqlite3.Error:
        return 0                            # register práve migruje/zamyká – návrh sa stratí
    _CAND_SEEN[key] = None
    if len(_CAND_SEEN) > _CAND_SEEN_MAX:
        _CAND_SEEN.popitem(last=False)
    return hits


def _reject_candidate_store(path: str, stamp: tuple) -> None:
    _CAND_REJECT[path] = stamp
    if len(_CAND_REJECT) > 64:
        _CAND_REJECT.pop(next(iter(_CAND_REJECT)))


def _fx_proof_key(kind: str, native: str):
    """(rola, fixture_id, start, domáce, hosťujúce, fingerprint) pre fxv1| riadok;
    ValueError pri neplatnom formáte alebo nesúlade kind/rola."""
    parsed = _identity.parse_fixture_proof_native(native)
    if parsed is None:
        raise ValueError(f"neplatný fixture-scoped kľúč fxv1: {native!r}")
    role, fid, start, home, away, fp = parsed
    if (role == "comp") != (kind == "competition") or kind not in ("participant", "competition"):
        raise ValueError(f"fxv1 rola {role!r} nesedí s druhom {kind!r}")
    if not fid or not home or not away or len(fp) != 64:
        raise ValueError(f"neúplný fixture-scoped kľúč fxv1: {native!r}")
    return parsed


def _fx_prov_ok(provenance) -> bool:
    """JSON provenance fx riadku musí niesť rovnakú schválenú dávku:
    {"file": "sha256:...", "proposal": "rq_..."}. Lineage (v EvidenceRecord
    nie je) sa pri importe vyžaduje samostatne ako obvykle."""
    try:
        prov = json.loads(provenance or "")
    except (TypeError, ValueError):
        return False
    if not isinstance(prov, dict) or set(prov) != {"file", "proposal"}:
        return False
    return (provenance == json.dumps(prov, sort_keys=True)
            and isinstance(prov["file"], str) and prov["file"].startswith("sha256:")
            and isinstance(prov["proposal"], str) and bool(prov["proposal"].strip()))


def _validate_binding(kind: str, *parts: str) -> None:
    if kind not in VERIFIED_KINDS:
        raise ValueError(f"neplatný druh identity: {kind!r}")
    for value in parts:
        if not isinstance(value, str) or not value:
            raise ValueError(f"prázdny identitný kľúč: {value!r}")


# ---------- explicitné overenie: pôvod, konflikty, prísny import ----------

class RegistryConflict(ValueError):
    """Zápis by prepísal/vzkriesil existujúce overenie. Dávkový import ani
    bežné verify to nikdy nerobia ticho – vyžaduje sa samostatný explicitný
    krok človeka (CLI --replace/--revive), ktorý ostane v audit logu."""

    def __init__(self, conflicts: list[dict]):
        self.conflicts = conflicts
        super().__init__("; ".join(f"{c['key']}: {c['reason']}" for c in conflicts))


_DERIVED_ORIGIN_PREFIXES = ("feed:", "echo:", "candidate:", "fuzzy:", "legacy:",
                            "alias:", "proposal:", "override:")
# two URLs are not two independent origins; origins are named sources, references
# belong to source_record
_REFERENCE_PREFIXES = ("http://", "https://", "doc:", "file:")


def _validate_lineage(lineage) -> str:
    """Štruktúrovaný pôvod viazania. Nezávislosť sa len zaznamenáva: žiadame
    nezávislú autoritu, reprodukovateľný záznam, aspoň dva RÔZNE pomenované
    zdroje, predmet overenia a ľudské potvrdenie. Neoverujeme ju porovnávaním
    URL – dve URL nie sú dva nezávislé zdroje."""
    if not isinstance(lineage, dict):
        raise ValueError("lineage musí byť objekt")
    unknown = set(lineage) - {"authority", "source_record", "origins", "attested_by", "subject"}
    if unknown:
        raise ValueError(f"neznáme kľúče lineage: {sorted(unknown)}")
    for key in ("authority", "source_record", "attested_by", "subject"):
        value = lineage.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"lineage.{key} musí byť neprázdny text")
        if len(value) > 256:
            raise ValueError(f"lineage.{key} je príliš dlhý (max 256 znakov)")
    origins = lineage.get("origins")
    if not isinstance(origins, list) or len(origins) < 2:
        raise ValueError("lineage.origins musí mať aspoň dva nezávislé zdroje")
    if len(origins) > 8:
        raise ValueError("lineage.origins má príliš veľa zdrojov (max 8)")
    normalized = []
    for origin in origins:
        if not isinstance(origin, str) or not origin.strip():
            raise ValueError("lineage.origins musia byť neprázdne texty")
        if len(origin) > 128:
            raise ValueError("lineage.origins položka je príliš dlhá (max 128 znakov)")
        text = " ".join(origin.split()).lower()
        if text.startswith(_DERIVED_ORIGIN_PREFIXES):
            raise ValueError(f"lineage.origins nesmie byť odvodený/echo zdroj: {origin!r}")
        if text.startswith(_REFERENCE_PREFIXES):
            raise ValueError(f"lineage.origins musí byť pomenovaný zdroj, nie URL/referencia: "
                             f"{origin!r}")
        normalized.append(text)
    if len(set(normalized)) != len(normalized):
        raise ValueError("lineage.origins musia byť rôzne zdroje (ani rovnaká URL nie je dva zdroje)")
    return json.dumps({**lineage, "origins": [o.strip() for o in origins]},
                      ensure_ascii=False, sort_keys=True)


def _binding_key(p: dict) -> tuple:
    return tuple(p[k] for k in ("kind", "bookmaker", "source", "sport", "native"))


def _key_json(p: dict) -> dict:
    return {k: p[k] for k in ("kind", "bookmaker", "source", "sport", "native")}


def _same_prepared(a: dict, b: dict) -> bool:
    return (a["canonical"], a["confidence"], a["provenance"], a["author"],
            a["valid_until"], a["lineage"]) == \
           (b["canonical"], b["confidence"], b["provenance"], b["author"],
            b["valid_until"], b["lineage"])


def _same_binding(row: sqlite3.Row, p: dict) -> bool:
    """Presná zhoda uloženého riadku so vstupom (bez revoked_at – ten rieši plán)."""
    return (row["canonical"] == p["canonical"]
            and float(row["confidence"] if row["confidence"] is not None else 1.0) == p["confidence"]
            and (row["provenance"] or "") == p["provenance"]
            and (row["author"] or "") == p["author"]
            and row["valid_until"] == p["valid_until"]
            and (row["lineage"] or None) == p["lineage"])


def _plan_binding(row: sqlite3.Row | None, p: dict, *, replace: bool, revive: bool,
                  strict: bool) -> tuple[str, str]:
    """(akcia, dôvod). `strict` = dávkový import: insert alebo presný no-op,
    nikdy refresh/overwrite/revive. Každý deštruktívny krok má vlastné,
    nezávislé schválenie: iný canonical = replace, revokácia = revive."""
    if row is None:
        return "inserted", ""
    if row["canonical"] != p["canonical"] and not replace:
        return "conflict", f"iný canonical: {row['canonical']!r} != {p['canonical']!r}"
    drop_expiry = row["valid_until"] is not None and p["valid_until"] is None
    if drop_expiry and not replace:
        return "conflict", "odstránenie expirácie vyžaduje explicitný --replace"
    if row["revoked_at"] is not None:
        if strict or not revive:
            return "revoked", f"viazanie je revokované ({float(row['revoked_at']):.0f})"
        return "revived", ""
    if _same_binding(row, p):
        return "unchanged", ""
    if strict:
        return "conflict", "existujúce overenie má iný pôvod/platnosť – import neprepisuje"
    if row["canonical"] != p["canonical"] or drop_expiry:
        return "replaced", ""
    return "updated", ""


ENTRY_KEYS = frozenset({"kind", "bookmaker", "source", "sport", "native", "canonical",
                        "provenance", "confidence", "valid_until", "lineage"})

# Audit pomenúva presne to, čo sa stalo; "unchanged" sa neaudituje (nič sa nezmenilo).
_AUDIT_ACTION = {"inserted": "verify", "updated": "refresh", "replaced": "replace",
                 "revived": "revive"}


def _binding_entry(kind: str, bookmaker: str, source: str, sport: str, native: str,
                   canonical: str, *, provenance: str, author: str, confidence: float = 1.0,
                   valid_until: float | None = None, lineage: dict | None = None) -> dict:
    """Overí a normalizuje jedno viazanie. `valid_until` musí byť konečné číslo
    (NaN/inf sa v SQLite viaže ako NULL = večná platnosť, preto sa odmieta).
    Fx riadok: platný fxv1| formát, valid_until == presný výkop z kľúča a JSON
    provenance {file: sha256:..., proposal: ...}."""
    _validate_binding(kind, bookmaker, source, sport, native, canonical)
    if native.startswith(_identity.FIXTURE_PROOF_PREFIX):
        _role, _fid, fx_start, _h, _a, _fp = _fx_proof_key(kind, native)
        if valid_until is None or float(valid_until) != fx_start:
            raise ValueError("fx riadok musí mať valid_until == presný výkop z kľúča")
        if not _fx_prov_ok(provenance):
            raise ValueError('fx provenance musí byť JSON {"file": "sha256:...", "proposal": "..."}')
    if not isinstance(provenance, str) or not provenance.strip():
        raise ValueError("provenance overeného viazania musí byť neprázdna")
    if not isinstance(author, str) or not author.strip():
        raise ValueError("autor overeného viazania musí byť neprázdny")
    if valid_until is not None:
        if isinstance(valid_until, bool) or not isinstance(valid_until, (int, float)):
            raise ValueError("valid_until musí byť číslo alebo None")
        valid_until = float(valid_until)
        if not math.isfinite(valid_until):
            raise ValueError("valid_until musí byť konečný čas, nie NaN/inf")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) \
            or not math.isfinite(float(confidence)) or not 0.0 <= float(confidence) <= 1.0:
        raise ValueError("confidence musí byť číslo 0..1")
    lineage_text = _validate_lineage(lineage) if lineage is not None else None
    if lineage_text is not None and \
            json.loads(lineage_text)["attested_by"].strip().lower() != author.strip().lower():
        raise ValueError("lineage.attested_by musí zodpovedať autorovi")
    return {"kind": kind, "bookmaker": bookmaker, "source": source, "sport": sport,
            "native": native, "canonical": canonical, "confidence": float(confidence),
            "provenance": provenance, "author": author, "valid_until": valid_until,
            "lineage": lineage_text}


def _prepare_binding(entry, *, author: str, provenance_default: str | None = None) -> dict:
    """Jedna položka importu: presne definované kľúče, žiadne hádanie.
    `verified_at` sa nedá importovať – vždy ho určí čas zápisu, takže dávka
    nemôže tvrdiť retroaktívnu autoritu."""
    if not isinstance(entry, dict):
        raise ValueError("položka importu musí byť objekt")
    unknown = set(entry) - ENTRY_KEYS
    if unknown:
        raise ValueError(f"neznáme kľúče položky importu: {sorted(unknown)}")
    missing = ENTRY_KEYS - set(entry) - {"provenance", "confidence", "valid_until", "lineage"}
    if missing:
        raise ValueError(f"položka importu nemá povinné kľúče: {sorted(missing)}")
    if "valid_until" not in entry:
        raise ValueError("valid_until musí byť explicitne uvedené (null = bez expirácie)")
    p = _binding_entry(entry["kind"], entry["bookmaker"], entry["source"], entry["sport"],
                       entry["native"], entry["canonical"],
                       provenance=entry.get("provenance") or provenance_default,
                       author=author, confidence=entry.get("confidence", 1.0),
                       valid_until=entry["valid_until"], lineage=entry.get("lineage"))
    if p["lineage"] is None:
        raise ValueError("lineage je pre import povinný (autorita, záznam, origins, subject)")
    if p["valid_until"] is not None and p["valid_until"] <= time.time():
        raise ValueError("valid_until musí byť v budúcnosti")
    return p


def _fx_import_groups(prepared):
    """Príprava fx tripletov v importe: kompletný {home, away, comp} na
    (kniha, zdroj, šport, zápas), rovnaký štart/fingerprint/vložené mená,
    rôzne kanonické strany. Vracia dict kľúča skupiny -> (start, canon_pár)."""
    groups = {}
    for p in prepared:
        if not p["native"].startswith(_identity.FIXTURE_PROOF_PREFIX):
            continue
        role, fid, start, home, away, fp = _fx_proof_key(p["kind"], p["native"])
        if p["valid_until"] != start or not _fx_prov_ok(p["provenance"]):
            raise ValueError("fx riadok: valid_until == výkop a JSON provenance povinné")
        key = (p["bookmaker"], p["source"], p["sport"], fid)
        trio = groups.setdefault(key, {})
        if role in trio:
            raise ValueError(f"duplicitná fx rola {role} pre {key}")
        trio[role] = (p, start, fp, home, away)
    out = {}
    for key, trio in groups.items():
        if set(trio) != {"home", "away", "comp"}:
            raise ValueError(f"neúplný fx triplet pre {key}")
        starts = {v[1] for v in trio.values()}
        fps = {v[2] for v in trio.values()}
        pairs = {(v[3], v[4]) for v in trio.values()}
        if len({v[0]["provenance"] for v in trio.values()}) != 1:
            raise ValueError(f"rôzny pôvod fx tripletu pre {key}")
        canon_h, canon_a = trio["home"][0]["canonical"], trio["away"][0]["canonical"]
        if len(starts) != 1 or len(fps) != 1 or len(pairs) != 1 or canon_h == canon_a:
            raise ValueError(f"nezhodný fx triplet pre {key}")
        out[key] = (starts.pop(), (canon_h, canon_a))
    seen = {}
    for (book, source, sport, fid), (start, pair) in out.items():
        token = (book.lower(), sport, start, tuple(sorted(pair)))
        if token in seen and seen[token] != (source, fid):
            raise ValueError("fx triplet duplikuje kanonický pár iného zápasu tej istej knihy")
        seen[token] = (source, fid)
    return out


def _bindings_transaction(c: sqlite3.Connection, entries: list[dict], *, replace: bool = False,
                          revive: bool = False, dry_run: bool = False,
                          strict: bool = False) -> dict:
    """Naplánuj všetko čítaním, potom zapíš v jednej transakcii. Konflikt
    zruší celú dávku; dry_run len vráti plán bez zápisu (ani audit)."""
    try:
        c.execute("BEGIN" if dry_run else "BEGIN IMMEDIATE")
        old = None
        if any(p["native"].startswith(_identity.FIXTURE_PROOF_PREFIX) for p in entries):
            old = {_binding_key(r): r for r in c.execute(
                "SELECT * FROM verified_binding WHERE native LIKE 'fxv1|%'")}
            _fx_import_groups(entries)
        plans: list[tuple[dict, sqlite3.Row | None, str]] = []
        conflicts: list[dict] = []
        for p in entries:
            row = c.execute("SELECT * FROM verified_binding WHERE kind=? AND bookmaker=? "
                            "AND source=? AND sport=? AND native=?",
                            _binding_key(p)).fetchone()
            action, reason = _plan_binding(row, p, replace=replace, revive=revive,
                                           strict=strict)
            if action in ("conflict", "revoked"):
                conflicts.append({"key": "/".join(_binding_key(p)), "action": action,
                                  "reason": reason})
            if action not in ("conflict", "revoked") \
                    and p["native"].startswith(_identity.FIXTURE_PROOF_PREFIX):
                # Prefix jedinečnosti: ten istý (scope, rola, fixture) s iným
                # kľúčom (tweaked fingerprint) nesmie obísť PK ani revokáciu.
                role, fid, *_rest = _fx_proof_key(p["kind"], p["native"])
                prefix = f"{_identity.FIXTURE_PROOF_PREFIX}{role}|"
                for other in c.execute(
                        "SELECT native FROM verified_binding WHERE kind=? AND bookmaker=? "
                        "AND source=? AND sport=? AND native LIKE ?",
                        (p["kind"], p["bookmaker"], p["source"], p["sport"], prefix + "%")):
                    parsed = _identity.parse_fixture_proof_native(other["native"])
                    if parsed is not None and parsed[1] == fid \
                            and other["native"] != p["native"]:
                        action = "conflict"
                        conflicts.append({
                            "key": "/".join(_binding_key(p)), "action": "conflict",
                            "reason": "iný fxv1 kľúč pre ten istý zápas a rolu"})
                        break
            plans.append((p, row, action))
        if old is not None and not conflicts:
            old.update((_binding_key(p), p) for p in entries)
            _fx_import_groups(old.values())
        actions = [{"key": "/".join(_binding_key(p)), "action": a} for p, _, a in plans]
        if dry_run:
            c.execute("ROLLBACK")
            return {"dry_run": True, "written": 0, "actions": actions}
        if conflicts:
            raise RegistryConflict(conflicts)
        now = time.time()
        written = 0
        for p, row, action in plans:
            if action == "unchanged":
                continue
            c.execute("""INSERT INTO verified_binding(kind, bookmaker, source, sport,
                         native, canonical, confidence, provenance, author, verified_at,
                         valid_until, lineage)
                         VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                         ON CONFLICT(kind, bookmaker, source, sport, native) DO UPDATE SET
                         canonical=excluded.canonical, confidence=excluded.confidence,
                         provenance=excluded.provenance, author=excluded.author,
                         verified_at=excluded.verified_at,
                         valid_until=excluded.valid_until, lineage=excluded.lineage,
                         revoked_at=NULL, revoke_author=NULL, revoke_reason=NULL""",
                      (*_binding_key(p), p["canonical"], p["confidence"], p["provenance"],
                       p["author"], now, p["valid_until"], p["lineage"]))
            if row is not None:
                # presný before/after záznam: identity audit sa nesmie orezať,
                # preto ide ako samostatný strojovo čitateľný 'supersede' riadok
                before = {k: row[k] for k in ("canonical", "confidence", "provenance",
                                              "author", "verified_at", "valid_until",
                                              "revoked_at", "revoke_author", "revoke_reason")}
                before["lineage"] = json.loads(row["lineage"]) if row["lineage"] else None
                after = {k: p[k] for k in ("canonical", "confidence", "provenance", "author",
                                           "valid_until")}
                after["lineage"] = json.loads(p["lineage"]) if p["lineage"] else None
                c.execute("INSERT INTO audit(at, subject, action, detail) VALUES(?, ?, ?, ?)",
                          (now, f"identity:{p['kind']}:{p['bookmaker']}:{p['source']}:"
                                f"{p['sport']}:{p['native']}", "supersede",
                           json.dumps({"action": action, "before": before, "after": after},
                                      ensure_ascii=False, sort_keys=True)))
            MatchStore._audit(c, f"identity:{p['kind']}:{p['bookmaker']}:{p['source']}:"
                                 f"{p['sport']}:{p['native']}",
                              _AUDIT_ACTION[action],
                              f"{action}: {p['author']}: {p['provenance']} -> {p['canonical']}")
            written += 1
        c.execute("COMMIT")
        return {"dry_run": False, "written": written, "actions": actions}
    except BaseException:
        try:
            c.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


_REQUIRED_COLUMNS = {
    "verified_binding": frozenset({"kind", "bookmaker", "source", "sport", "native",
                                   "canonical", "confidence", "provenance", "author",
                                   "verified_at", "valid_until", "revoked_at",
                                   "revoke_author", "revoke_reason", "lineage"}),
    "identity_candidate": frozenset({"kind", "bookmaker", "source", "sport", "native",
                                     "canonical", "evidence_json", "first_seen", "last_seen",
                                     "hits"}),
    "audit": frozenset({"at", "subject", "action", "detail"}),
    "override": frozenset({"scope", "scope_key", "verdict", "author", "reason",
                           "created_at", "revoked_at"}),
}


def _schema_current(c: sqlite3.Connection) -> bool:
    """Presne aktuálna schéma a štruktúra registra (aj pre prázdne tabuľky).
    Starý/čiastočný register sa nikdy nevyhodnocuje ako prázdny register."""
    ver = c.execute("PRAGMA user_version").fetchone()[0]
    if not isinstance(ver, int) or ver != len(_SCHEMA):
        return False
    for table, required in _REQUIRED_COLUMNS.items():
        cols = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
        if not required <= cols:
            return False
    return True


def _open_registry(path, *, readonly: bool, allow_recovery: bool = False) -> sqlite3.Connection:
    """Otvoriť existujúci register bez migrácie/obnovy. Vyžaduje presne aktuálnu
    schému a štruktúru; chýbajúci, starý, čiastočný, poškodený alebo novší
    register = ValueError (nikdy ticho prázdny register). Zápis otvára
    `mode=rw` – súbor sa nikdy nevytvorí (ani pri súbežnom zmazaní).
    `allow_recovery=True` povoľuje len auditovanú revokáciu počas karantény
    obnoveného registra (novšia revokácia sa musí dať reaplikovať pred ack)."""
    from . import config as cfg
    f = Path(path).resolve()
    if Path(str(f) + RECOVERY_MARKER_SUFFIX).exists() and not allow_recovery:
        raise ValueError("register vyžaduje obnovu – najprv ack-recovery")
    if not f.exists():
        raise ValueError(f"register neexistuje ({f}) – najprv explicitný init")
    c = None
    try:
        c = sqlite3.connect(f.as_uri() + ("?mode=ro" if readonly else "?mode=rw"),
                            uri=True, timeout=cfg.MATCH_STORE_BUSY_MS / 1000.0,
                            isolation_level=None)
        c.execute(f"PRAGMA busy_timeout={int(cfg.MATCH_STORE_BUSY_MS)}")
        c.row_factory = sqlite3.Row
        ok = _schema_current(c)
        ver = c.execute("PRAGMA user_version").fetchone()[0]
    except sqlite3.Error as e:
        if c is not None:
            c.close()
        raise ValueError(f"register sa nedá prečítať: {e}") from e
    if not ok:
        c.close()
        raise ValueError(f"register nemá aktuálnu schému/štruktúru (v{ver}, očakávam "
                         f"v{len(_SCHEMA)}) – najprv explicitný init/migrácia")
    return c


def preview_verified_binding(path, kind: str, bookmaker: str, source: str, sport: str,
                             native: str, canonical: str, *, provenance: str, author: str,
                             confidence: float = 1.0, valid_until: float | None = None,
                             lineage: dict | None = None, replace: bool = False,
                             revive: bool = False) -> str:
    """Read-only plán jednorazového verify: nič nemigruje, nezakladá, neobnovuje."""
    entry = _binding_entry(kind, bookmaker, source, sport, native, canonical,
                           provenance=provenance, author=author, confidence=confidence,
                           valid_until=valid_until, lineage=lineage)
    c = _open_registry(path, readonly=True)
    try:
        plan = _bindings_transaction(c, [entry], replace=replace, revive=revive, dry_run=True)
        return plan["actions"][0]["action"]
    except sqlite3.Error as e:
        raise ValueError(f"register sa nedá prečítať: {e}") from e
    finally:
        c.close()


def import_verified_bindings(path, entries: list[dict], *, author: str,
                             provenance: str | None = None, dry_run: bool = False) -> dict:
    """Dávkový bootstrap overených väzieb: prísny insert alebo presný no-op,
    jedna transakcia. Nikdy neprepíše, neaktualizuje ani nevzkriesi existujúce
    overenie – hocijaký konflikt zruší celý import bez zápisu. Vyžaduje
    existujúci register s aktuálnou schémou: nikdy nemigruje, neobnovuje zo
    zálohy ani nezakladá súbor; dry_run je výhradne read-only. Každá položka
    musí mať lineage s nezávislou autoritou, reprodukovateľným záznamom, aspoň
    dvoma rôznymi zdrojmi, predmetom a potvrdením autora; `verified_at` sa
    importovať nedá (vždy čas zápisu)."""
    if not isinstance(author, str) or not author.strip():
        raise ValueError("autor importu musí byť neprázdny")
    if not isinstance(entries, list) or not entries:
        raise ValueError("import musí mať neprázdny zoznam entries")
    prepared: list[dict] = []
    seen: dict[tuple, dict] = {}
    for entry in entries:
        p = _prepare_binding(entry, author=author, provenance_default=provenance)
        key = _binding_key(p)
        if key in seen:
            if _same_prepared(seen[key], p):
                continue        # presný duplikát v súbore = idempotentný vstup
            raise ValueError(f"duplicitný kľúč v importe s rozdielnym obsahom: {'/'.join(key)}")
        seen[key] = p
        prepared.append(p)
    c = _open_registry(path, readonly=dry_run)
    try:
        return _bindings_transaction(c, prepared, strict=True, dry_run=dry_run)
    except sqlite3.Error as e:
        raise ValueError(f"register sa nedá zapísať: {e}") from e
    finally:
        c.close()


def record_verified_binding(path, kind: str, bookmaker: str, source: str, sport: str,
                            native: str, canonical: str, *, provenance: str, author: str,
                            confidence: float = 1.0, valid_until: float | None = None,
                            lineage: dict | None = None, replace: bool = False,
                            revive: bool = False, dry_run: bool = False) -> str:
    """Jednorazové explicitné overenie na existujúcom registri s aktuálnou
    schémou (`mode=rw`, žiadne zakladanie/migrácia/obnova). Vráti akciu;
    konflikt vyhodí RegistryConflict ešte pred zápisom."""
    entry = _binding_entry(kind, bookmaker, source, sport, native, canonical,
                           provenance=provenance, author=author, confidence=confidence,
                           valid_until=valid_until, lineage=lineage)
    c = _open_registry(path, readonly=dry_run)
    try:
        plan = _bindings_transaction(c, [entry], replace=replace, revive=revive,
                                     dry_run=dry_run, strict=False)
    except sqlite3.Error as e:
        raise ValueError(f"register sa nedá zapísať: {e}") from e
    finally:
        c.close()
    return plan["actions"][0]["action"]


def revoke_verified_binding(path, kind: str, bookmaker: str, source: str, sport: str,
                            native: str, *, author: str, reason: str = "") -> bool:
    """Tombstone revokácia na existujúcom registri (audit v tej istej transakcii).
    Vráti False, ak aktívne viazanie neexistuje; nikdy nič nezakladá."""
    _validate_binding(kind, bookmaker, source, sport, native)
    if not isinstance(author, str) or not author.strip():
        raise ValueError("autor revokácie musí byť neprázdny")
    c = _open_registry(path, readonly=False, allow_recovery=True)
    try:
        c.execute("BEGIN IMMEDIATE")
        try:
            cur = c.execute("UPDATE verified_binding SET revoked_at=?, revoke_author=?, "
                            "revoke_reason=? WHERE kind=? AND bookmaker=? AND source=? AND "
                            "sport=? AND native=? AND revoked_at IS NULL",
                            (time.time(), author, reason, kind, bookmaker, source, sport, native))
            changed = bool(cur.rowcount)
            if changed:
                MatchStore._audit(c, f"identity:{kind}:{bookmaker}:{source}:{sport}:{native}",
                                  "revoke", f"{author}: {reason}")
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise
    except sqlite3.Error as e:
        raise ValueError(f"register sa nedá zapísať: {e}") from e
    finally:
        c.close()
    return changed




# ---------- obnova poškodeného registra: trvalý fail-closed marker ----------

RECOVERY_MARKER_SUFFIX = ".recovery-required"


def recovery_marker(path: str | os.PathLike | None = None) -> Path:
    """Cesta trvalého markeru obnovy registra (vedľa SQLite súboru)."""
    from . import config as cfg
    f = Path(path) if path is not None else Path(cfg.MATCH_STORE_FILE)
    return Path(str(f) + RECOVERY_MARKER_SUFFIX)


def recovery_blocked(path: str | os.PathLike | None = None) -> bool:
    """Po akejkoľvek obnove/posunutí poškodeného registra je register
    nedostupný, kým ho človek explicitne nepotvrdí cez CLI."""
    return recovery_marker(path).exists()


def _write_recovery_marker(f: Path, detail: dict) -> bool:
    """Atomicky zapíše marker; volá sa PRED posunom/obnovou, aby obnova nikdy
    nevzkriesila odvolané dôkazy. Pri zlyhaní zápisu sa obnova nesmie vykonať."""
    target = Path(str(f) + RECOVERY_MARKER_SUFFIX)
    tmp = Path(str(target) + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(detail, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
        return True
    except OSError:
        tmp.unlink(missing_ok=True)
        return False


def acknowledge_recovery(path: str | os.PathLike | None = None, *, author: str,
                         reason: str) -> bool:
    """Explicitné a auditované potvrdenie obnovy: najprv audit do aktuálneho
    registra, až potom odstránenie markeru. Init ani štart ho nikdy nerušia."""
    if not isinstance(author, str) or not author.strip() \
            or not isinstance(reason, str) or not reason.strip():
        raise ValueError("author aj reason musia byť neprázdne")
    marker = recovery_marker(path)
    if not marker.exists():
        return False
    from . import config as cfg
    f = Path(path) if path is not None else Path(cfg.MATCH_STORE_FILE)
    if not f.exists():
        raise RuntimeError(f"register neexistuje ({f}) – najprv init/migrácia")
    try:
        marker_info = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        marker_info = {}
    try:
        c = sqlite3.connect(str(f), timeout=cfg.MATCH_STORE_BUSY_MS / 1000.0,
                            isolation_level=None)
        try:
            c.execute(f"PRAGMA busy_timeout={int(cfg.MATCH_STORE_BUSY_MS)}")
            if c.execute("PRAGMA user_version").fetchone()[0] != len(_SCHEMA):
                raise RuntimeError("register nemá aktuálnu schému – najprv init/migrácia")
            c.execute("BEGIN IMMEDIATE")
            MatchStore._audit(c, "store", "recovery_ack",
                              f"{author}: {reason} "
                              f"[why={marker_info.get('why')}; "
                              f"restored={marker_info.get('restored_from')}]")
            c.execute("COMMIT")
        finally:
            c.close()
    except sqlite3.Error as e:
        raise RuntimeError(f"audit obnovy zlyhal: {e}") from e
    marker.unlink(missing_ok=True)
    return True


# ---------- Wave 1 (P4+P7): Adaptívne učenie, karanténa, revokácia a bootstrap ----------

MAPPING_STATES = ("CANDIDATE", "VERIFIED", "QUARANTINED", "REJECTED", "REVOKED")

# Prahové hodnoty automatického povýšenia podľa sily dôkazu a typu entity:
# - Externá auditovaná kotva (Sportradar/Betradar): ≥2 nezávislé zápasy, ≥2 rôzni súperi,
#   žiadne konfliktné kanonické ID, nezávislé upstream feed rodiny.
# - Bez externej kotvy (TT, tenis, esport, ostatné): ≥3 nezávislé zápasy, ≥2 rôzni súperi,
#   časový rozostup ≥3600 s, exaktná/transliterovaná zhoda (lexical_pair_score ≥ 95) alebo
#   overená súťaž/druhý účastník, nezávislé upstream feed rodiny (Tipos+Synottip = 1 rodina!).
ANCHOR_PROMOTE_MIN_FIXTURES = 2
ANCHOR_PROMOTE_MIN_OPPONENTS = 2
NO_ANCHOR_PROMOTE_MIN_FIXTURES = 3
NO_ANCHOR_PROMOTE_MIN_OPPONENTS = 2
NO_ANCHOR_PROMOTE_MIN_SPAN_SEC = 3600.0


def _upsert_lifecycle(
    c: sqlite3.Connection,
    *,
    kind: str,
    bookmaker: str,
    source: str,
    sport: str,
    native: str,
    canonical: str,
    state: str,
    confidence: float = 0.0,
    provenance: str = "",
    reason: str = "",
    evidence: dict | None = None,
    dependents: list[str] | None = None,
    now: float | None = None,
) -> int:
    """Uloží/aktualizuje stav mapovania v `mapping_lifecycle` a vráti nové `revision`."""
    t = time.time() if now is None else float(now)
    row = c.execute(
        "SELECT state, canonical, revision, dependents_json FROM mapping_lifecycle "
        "WHERE kind=? AND bookmaker=? AND source=? AND sport=? AND native=?",
        (kind, bookmaker, source, sport, native),
    ).fetchone()
    ev_txt = json.dumps(evidence or {}, ensure_ascii=False, sort_keys=True)
    if row is None:
        dep_txt = json.dumps(sorted(set(dependents or ())), ensure_ascii=False)
        c.execute(
            "INSERT INTO mapping_lifecycle(kind, bookmaker, source, sport, native, canonical, "
            "state, revision, confidence, provenance, reason, evidence_json, dependents_json, "
            "created_at, updated_at) VALUES(?,?,?,?,?,?,?,1,?,?,?,?,?,?,?)",
            (kind, bookmaker, source, sport, native, canonical, state, float(confidence),
             provenance, reason, ev_txt, dep_txt, t, t),
        )
        return 1
    old_deps = set(json.loads(row["dependents_json"] or "[]"))
    if dependents:
        old_deps.update(dependents)
    rev = int(row["revision"]) + (1 if (row["state"] != state or row["canonical"] != canonical) else 0)
    c.execute(
        "UPDATE mapping_lifecycle SET canonical=?, state=?, revision=?, confidence=?, "
        "provenance=?, reason=?, evidence_json=?, dependents_json=?, updated_at=? "
        "WHERE kind=? AND bookmaker=? AND source=? AND sport=? AND native=?",
        (canonical, state, rev, float(confidence), provenance, reason, ev_txt,
         json.dumps(sorted(old_deps), ensure_ascii=False), t,
         kind, bookmaker, source, sport, native),
    )
    return rev


def _open_registry_write(path) -> sqlite3.Connection:
    return _open_registry(path, readonly=False)


def quarantine_mapping(
    path: str | os.PathLike,
    kind: str,
    bookmaker: str,
    source: str,
    sport: str,
    native: str,
    *,
    reason: str,
    author: str = "adaptive_learner",
    evidence: dict | None = None,
    cascade: bool = True,
    now: float | None = None,
) -> dict:
    """Presunie mapovanie do QUARANTINED, okamžite revokuje aktívne `verified_binding`
    a pri `cascade=True` dá do karantény aj závislé mapovania (zabráni reťazeniu chýb)."""
    t = time.time() if now is None else float(now)
    c = _open_registry_write(path)
    quarantined: list[str] = []
    revoked_bindings: list[str] = []
    try:
        c.execute("BEGIN IMMEDIATE")
        vb = c.execute(
            "SELECT canonical, revoked_at FROM verified_binding "
            "WHERE kind=? AND bookmaker=? AND source=? AND sport=? AND native=?",
            (kind, bookmaker, source, sport, native),
        ).fetchone()
        lc = c.execute(
            "SELECT canonical, dependents_json FROM mapping_lifecycle "
            "WHERE kind=? AND bookmaker=? AND source=? AND sport=? AND native=?",
            (kind, bookmaker, source, sport, native),
        ).fetchone()
        canonical = (vb["canonical"] if vb is not None else (lc["canonical"] if lc is not None else ""))
        key_str = f"{kind}:{bookmaker}:{source}:{sport}:{native}"
        if vb is not None and vb["revoked_at"] is None:
            c.execute(
                "UPDATE verified_binding SET revoked_at=?, revoke_author=?, revoke_reason=? "
                "WHERE kind=? AND bookmaker=? AND source=? AND sport=? AND native=?",
                (t, author, f"quarantine: {reason}", kind, bookmaker, source, sport, native),
            )
            revoked_bindings.append(key_str)
        _upsert_lifecycle(
            c, kind=kind, bookmaker=bookmaker, source=source, sport=sport, native=native,
            canonical=canonical, state="QUARANTINED", confidence=0.0,
            provenance=f"quarantine:{author}", reason=reason, evidence=evidence, now=t,
        )
        quarantined.append(key_str)
        MatchStore._audit(c, f"lifecycle:{key_str}", "quarantine", f"{author}: {reason}")

        if cascade:
            # Nájdi priamo závislé mapovania cez dependents_json alebo lineage/evidence obsahujúci key_str/canonical
            dep_keys = set(json.loads(lc["dependents_json"] or "[]")) if lc is not None else set()
            if canonical:
                for r in c.execute(
                    "SELECT kind, bookmaker, source, sport, native, canonical, evidence_json "
                    "FROM mapping_lifecycle WHERE state IN ('VERIFIED','CANDIDATE')"
                ).fetchall():
                    rk = f"{r['kind']}:{r['bookmaker']}:{r['source']}:{r['sport']}:{r['native']}"
                    if rk == key_str:
                        continue
                    ev_str = r["evidence_json"] or ""
                    if rk in dep_keys or key_str in ev_str or (
                        canonical and f'"derived_from":"{key_str}"' in ev_str
                    ):
                        dep_keys.add(rk)
            for dk in sorted(dep_keys):
                parts = dk.split(":", 4)
                if len(parts) != 5:
                    continue
                dk_kind, dk_book, dk_src, dk_sport, dk_nat = parts
                dvb = c.execute(
                    "SELECT canonical, revoked_at FROM verified_binding "
                    "WHERE kind=? AND bookmaker=? AND source=? AND sport=? AND native=?",
                    (dk_kind, dk_book, dk_src, dk_sport, dk_nat),
                ).fetchone()
                if dvb is not None and dvb["revoked_at"] is None:
                    c.execute(
                        "UPDATE verified_binding SET revoked_at=?, revoke_author=?, revoke_reason=? "
                        "WHERE kind=? AND bookmaker=? AND source=? AND sport=? AND native=?",
                        (t, author, f"cascade_quarantine:{key_str}", dk_kind, dk_book, dk_src, dk_sport, dk_nat),
                    )
                    revoked_bindings.append(dk)
                dlc = c.execute(
                    "SELECT canonical FROM mapping_lifecycle "
                    "WHERE kind=? AND bookmaker=? AND source=? AND sport=? AND native=?",
                    (dk_kind, dk_book, dk_src, dk_sport, dk_nat),
                ).fetchone()
                dcan = dvb["canonical"] if dvb is not None else (dlc["canonical"] if dlc is not None else "")
                _upsert_lifecycle(
                    c, kind=dk_kind, bookmaker=dk_book, source=dk_src, sport=dk_sport, native=dk_nat,
                    canonical=dcan, state="QUARANTINED", confidence=0.0,
                    provenance=f"cascade:{author}", reason=f"dependent_on:{key_str}", now=t,
                )
                quarantined.append(dk)
                MatchStore._audit(c, f"lifecycle:{dk}", "cascade_quarantine", f"from={key_str}")
        c.execute("COMMIT")
    except Exception:
        try:
            c.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        c.close()
    return {"quarantined": quarantined, "revoked_bindings": revoked_bindings}


def reject_mapping(
    path: str | os.PathLike,
    kind: str,
    bookmaker: str,
    source: str,
    sport: str,
    native: str,
    *,
    reason: str,
    author: str,
    canonical: str = "",
    now: float | None = None,
) -> dict:
    """Označí mapovanie ako REJECTED a revokuje prípadné aktívne overené viazanie."""
    t = time.time() if now is None else float(now)
    c = _open_registry_write(path)
    try:
        c.execute("BEGIN IMMEDIATE")
        vb = c.execute(
            "SELECT canonical, revoked_at FROM verified_binding "
            "WHERE kind=? AND bookmaker=? AND source=? AND sport=? AND native=?",
            (kind, bookmaker, source, sport, native),
        ).fetchone()
        can = canonical or (vb["canonical"] if vb is not None else "")
        revoked = False
        if vb is not None and vb["revoked_at"] is None:
            c.execute(
                "UPDATE verified_binding SET revoked_at=?, revoke_author=?, revoke_reason=? "
                "WHERE kind=? AND bookmaker=? AND source=? AND sport=? AND native=?",
                (t, author, f"rejected: {reason}", kind, bookmaker, source, sport, native),
            )
            revoked = True
        rev = _upsert_lifecycle(
            c, kind=kind, bookmaker=bookmaker, source=source, sport=sport, native=native,
            canonical=can, state="REJECTED", confidence=0.0,
            provenance=f"reject:{author}", reason=reason, now=t,
        )
        MatchStore._audit(c, f"lifecycle:{kind}:{bookmaker}:{source}:{sport}:{native}",
                          "reject", f"{author}: {reason}")
        c.execute("COMMIT")
    except Exception:
        try:
            c.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        c.close()
    return {"state": "REJECTED", "revision": rev, "revoked_binding": revoked}


def recover_mapping(
    path: str | os.PathLike,
    kind: str,
    bookmaker: str,
    source: str,
    sport: str,
    native: str,
    canonical: str,
    *,
    author: str,
    provenance: str,
    reason: str = "operator_recovery",
    lineage: dict | None = None,
    now: float | None = None,
) -> dict:
    """Bezpečná obnova z QUARANTINED/REVOKED/REJECTED do VERIFIED s explicitným auditom."""
    t = time.time() if now is None else float(now)
    action = record_verified_binding(
        path, kind, bookmaker, source, sport, native, canonical,
        provenance=provenance, author=author, confidence=1.0,
        lineage=lineage or {"authority": author, "source_record": f"recovery:{reason}",
                            "origins": ["manual_review", f"bookmaker:{bookmaker.lower()}"],
                            "subject": native, "attested_by": author},
        replace=True, revive=True,
    )
    c = _open_registry_write(path)
    try:
        c.execute("BEGIN IMMEDIATE")
        rev = _upsert_lifecycle(
            c, kind=kind, bookmaker=bookmaker, source=source, sport=sport, native=native,
            canonical=canonical, state="VERIFIED", confidence=1.0,
            provenance=provenance, reason=reason, now=t,
        )
        MatchStore._audit(c, f"lifecycle:{kind}:{bookmaker}:{source}:{sport}:{native}",
                          "recover", f"{author}: {canonical} ({reason})")
        c.execute("COMMIT")
    except Exception:
        try:
            c.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        c.close()
    return {"action": action, "state": "VERIFIED", "revision": rev}


def list_mapping_states(path: str | os.PathLike, *, state: str | None = None,
                        limit: int = 500) -> list[dict]:
    """Read-only výpis stavov z `mapping_lifecycle` pre Inspector UI."""
    f = Path(path)
    if not f.exists():
        return []
    c = sqlite3.connect(f"file:{f.resolve()}?mode=ro", uri=True, timeout=2.0)
    c.row_factory = sqlite3.Row
    try:
        if state:
            rows = c.execute(
                "SELECT * FROM mapping_lifecycle WHERE state=? ORDER BY updated_at DESC LIMIT ?",
                (state, max(1, int(limit))),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM mapping_lifecycle ORDER BY updated_at DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["evidence"] = json.loads(d.pop("evidence_json") or "{}")
            except json.JSONDecodeError:
                d["evidence"] = {}
            try:
                d["dependents"] = json.loads(d.pop("dependents_json") or "[]")
            except json.JSONDecodeError:
                d["dependents"] = []
            out.append(d)
        return out
    except sqlite3.Error:
        return []
    finally:
        c.close()


def recent_learning_activity(path: str | os.PathLike, *, limit: int = 100) -> list[dict]:
    """Posledná aktivita učenia a revízií z tabuľky `audit`."""
    f = Path(path)
    if not f.exists():
        return []
    c = sqlite3.connect(f"file:{f.resolve()}?mode=ro", uri=True, timeout=2.0)
    c.row_factory = sqlite3.Row
    try:
        rows = c.execute(
            "SELECT id, at, subject, action, detail FROM audit "
            "WHERE subject LIKE 'lifecycle:%' OR subject LIKE 'verified:%' OR subject LIKE 'review:%' "
            "ORDER BY at DESC, id DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.Error:
        return []
    finally:
        c.close()


def observe_cross_book_events(
    path: str | os.PathLike,
    sources: list[list[Event]],
    *,
    auto_promote: bool = True,
    now: float | None = None,
    author: str = "adaptive_learner",
) -> dict:
    """Automatické objavovanie kandidátov a bezpečné koroborované učenie z reálnych/historických dát.

    Pravidlá ochrany pred kruhovým učením:
    1. Nikdy sa neučí z čírej fuzzy podobnosti mien, z neoverených väzieb, z opakovaného pozorovania
       toho istého zápasu, z podobnosti kurzov ani z dvoch kópií tej istej upstream rodiny
       (`sister_feeds.upstream_feed_family`: napr. Tipos + Synottip = 1 upstream rodina).
    2. Kotvou podložené pozorovania (auditované externé ID `sportradar` z rôznych upstream rodín,
       kompatibilný šport, `dt <= 120 s` alebo koroborované `<= 900 s`, jednoznačná orientácia
       a nekonfliktné mená): automaticky povýši na `VERIFIED` po `>= 2` rôznych zápasoch s `>= 2`
       rôznymi súpermi bez akéhokoľvek konfliktu.
    3. Bez externej kotvy (TT, tenis, esport, atď.): vyžaduje `>= 3` rôzne zápasy, `>= 2` rôznych
       súperov, časový rozostup `>= 3600 s`, nezávislé upstream rodiny a buď presnú transliteráciu
       (`lexical_pair_score >= 95`) s kompatibilnou súťažou/triedou, alebo už overeného druhého
       účastníka.
    4. Pri objavení konfliktného kanonického ID pre rovnaký `(kind, book, source, sport, native)`
       okamžite presunie existujúce mapovanie do `QUARANTINED`, revokuje `verified_binding` a
       kaskádovo zneplatní závislé mapovania.
    """
    from . import identity as _id, matcher as _m, sister_feeds as _sf

    t = time.time() if now is None else float(now)
    flat = [ev for src in sources for ev in src if ev.identity_source and ev.start is not None]
    if len(flat) < 2:
        return {"observations": 0, "candidates": 0, "promoted": 0, "quarantined": 0, "conflicts": []}

    # Krok 0: Načítaj aktívne manuálne zamietnutia párov (verdict='different'), aby automatické učenie
    # nikdy okamžite neobnovilo operátorom nahlásený chybný zápas, pričom nesúvisiace mapovania ostávajú.
    denied_pairs: set[str] = set()
    try:
        ev_snap = evidence_snapshot(path=path, now=t)
        denied_pairs = set(ev_snap.denied)
    except Exception:
        denied_pairs = set()
    by_anchor: dict[tuple[bool, str, str], list[Event]] = {}
    for ev in flat:
        scope = ev.identity_source
        for ns, rid in (ev.refs or {}).items():
            canon_ns = _id.audited_external_canonical(scope, ns)
            if canon_ns is not None and rid:
                by_anchor.setdefault((ev.live, canon_ns, str(rid)), []).append(ev)

    raw_obs: list[dict] = []
    for (live, cns, rid), evs in by_anchor.items():
        if len(evs) < 2:
            continue
        # Skupina len z rôznych stávkoviek a rôznych upstream feed rodín
        by_book: dict[str, Event] = {}
        for e in evs:
            bk = e.identity_source[0]
            if bk in by_book:
                by_book = {}
                break
            by_book[bk] = e
        if len(by_book) < 2:
            continue
        elist = sorted(by_book.values(), key=lambda x: x.id)
        if len({e.sport for e in elist}) != 1:
            continue
        fams = {_sf.upstream_feed_family(e.identity_source[0]) for e in elist}
        if len(fams) < 2:
            continue
        starts = [e.start.timestamp() for e in elist if e.start.utcoffset() is not None]
        if len(starts) != len(elist):
            continue
        dt = max(starts) - min(starts)
        if dt > 900.0:
            continue
        empty_ev = EvidenceSnapshot(t, True, (), frozenset())
        founder = elist[0]
        founder_sig = _id.fixture_evidence(founder, empty_ev)
        if founder_sig is None:
            continue
        # Urči jednoznačnú orientáciu každého člena voči founderovi
        aligned: list[tuple[Event, str]] = [(founder, "same")]
        ok_group = True
        for other in elist[1:]:
            if "|".join(sorted((founder.id, other.id))) in denied_pairs:
                ok_group = False
                break
            other_sig = _id.fixture_evidence(other, empty_ev)
            if other_sig is None:
                ok_group = False
                break
            ori, min_c, _margin, _dt = _m._anchor_bridge_orientation(founder, founder_sig, other, other_sig, max_dt=900.0)
            if ori is None:
                ok_group = False
                break
            if dt > 120.0 and min_c < 75:
                ok_group = False
                break
            aligned.append((other, ori))
        if not ok_group:
            continue
        side_names: list[list[str]] = [[], []]
        for e, ori in aligned:
            h, a = (e.away, e.home) if ori == "swapped" else (e.home, e.away)
            side_names[0].append(_id.exact_name(h))
            side_names[1].append(_id.exact_name(a))
        canon_sides = [
            f"team:{founder.sport}:{min(_m.canon_name(n) or n for n in side_names[0])}",
            f"team:{founder.sport}:{min(_m.canon_name(n) or n for n in side_names[1])}",
        ]
        if canon_sides[0] == canon_sides[1]:
            continue
        anchor_key = f"{cns}:{rid}"
        fams_str = ",".join(sorted(fams))
        for e, ori in aligned:
            book, src = e.identity_source
            ufam = fams_str
            h_raw, a_raw = (e.away, e.home) if ori == "swapped" else (e.home, e.away)
            h_ex, a_ex = _id.exact_name(h_raw), _id.exact_name(a_raw)
            es = e.start.timestamp()
            if h_ex:
                raw_obs.append({
                    "kind": "participant", "bookmaker": book, "source": src, "sport": e.sport,
                    "native": h_ex, "canonical": canon_sides[0],
                    "fixture_key": f"anchor:{anchor_key}", "opponent_key": canon_sides[1],
                    "anchor_ref": anchor_key, "evidence_source": f"anchor:{cns}",
                    "upstream_family": ufam, "event_start": es,
                })
            if a_ex:
                raw_obs.append({
                    "kind": "participant", "bookmaker": book, "source": src, "sport": e.sport,
                    "native": a_ex, "canonical": canon_sides[1],
                    "fixture_key": f"anchor:{anchor_key}", "opponent_key": canon_sides[0],
                    "anchor_ref": anchor_key, "evidence_source": f"anchor:{cns}",
                    "upstream_family": ufam, "event_start": es,
                })
            if e.competition_id:
                comp_canon = f"comp:{e.sport}:{min(_m.canon_name(x.league) or _id.exact_name(x.league) for x, _ in aligned)}"
                raw_obs.append({
                    "kind": "competition", "bookmaker": book, "source": src, "sport": e.sport,
                    "native": str(e.competition_id), "canonical": comp_canon,
                    "fixture_key": f"anchor:{anchor_key}",
                    "opponent_key": f"{canon_sides[0]}|{canon_sides[1]}",
                    "anchor_ref": anchor_key, "evidence_source": f"anchor:{cns}",
                    "upstream_family": ufam, "event_start": es,
                })

    # Krok 2: Bez-kotvové pozorovania (TT, tenis, esport, atď.) z prísnej transliterácie/exact zhody
    # pri rovnakom športe, tesnom výkope (dt <= 300 s) a dvoch rôznych upstream rodinách.
    by_bucket: dict[tuple[str, bool, int], list[Event]] = {}
    for ev in flat:
        if ev.start.utcoffset() is None:
            continue
        if any(_id.audited_external_canonical(ev.identity_source, ns) for ns in (ev.refs or {})):
            continue
        bkt = int(ev.start.timestamp() // 300)
        by_bucket.setdefault((ev.sport, ev.live, bkt), []).append(ev)
    for (sport, live, _bkt), evs in by_bucket.items():
        if len(evs) < 2 or len(evs) > 120:
            continue
        for i, a in enumerate(evs):
            ba, sa = a.identity_source
            fa = _sf.upstream_feed_family(ba)
            for b in evs[i + 1:]:
                bb, sb = b.identity_source
                if ba == bb or fa == _sf.upstream_feed_family(bb):
                    continue
                if "|".join(sorted((a.id, b.id))) in denied_pairs:
                    continue
                if abs(a.start.timestamp() - b.start.timestamp()) > 300.0:
                    continue
                if sport == "esports":
                    ga = a.esport_game or _id.esport_game(a.league)
                    gb = b.esport_game or _id.esport_game(b.league)
                    if not ga or not gb or ga != gb:
                        continue
                kind_p = _id.participant_kind(sport, a.home, a.away)
                sq_a = _id.squad_class_from_text(f"{a.home} {a.away} {a.league}")
                sq_b = _id.squad_class_from_text(f"{b.home} {b.away} {b.league}")
                sh, _, _ = _m.lexical_pair_score(a.home, b.home, kind=kind_p, squad_a=sq_a, squad_b=sq_b)
                sa_sc, _, _ = _m.lexical_pair_score(a.away, b.away, kind=kind_p, squad_a=sq_a, squad_b=sq_b)
                if sh < 95 or sa_sc < 95:
                    continue
                ch = f"team:{sport}:{min(_m.canon_name(a.home) or _id.exact_name(a.home), _m.canon_name(b.home) or _id.exact_name(b.home))}"
                ca = f"team:{sport}:{min(_m.canon_name(a.away) or _id.exact_name(a.away), _m.canon_name(b.away) or _id.exact_name(b.away))}"
                if ch == ca:
                    continue
                fkey = f"noanchor:{sport}:{int(min(a.start.timestamp(), b.start.timestamp()))}:{ch}:{ca}"
                for ev, bk, src, ufam in ((a, ba, sa, fa), (b, bb, sb, _sf.upstream_feed_family(bb))):
                    es = ev.start.timestamp()
                    for nat_raw, can, opp in ((ev.home, ch, ca), (ev.away, ca, ch)):
                        nat = _id.exact_name(nat_raw)
                        if nat:
                            raw_obs.append({
                                "kind": "participant", "bookmaker": bk, "source": src, "sport": sport,
                                "native": nat, "canonical": can,
                                "fixture_key": fkey, "opponent_key": opp,
                                "anchor_ref": None, "evidence_source": "no_anchor:exact_translit",
                                "upstream_family": ufam, "event_start": es,
                            })

    if not raw_obs:
        return {"observations": 0, "candidates": 0, "promoted": 0, "quarantined": 0, "conflicts": []}

    # Krok 2.5: Zjednotenie kanonických názvov v rámci rovnakej overenej zložky (napr. 2-book + 2-book -> 3-book)
    # Zabraňuje falošným self-konfliktom typu "ABA Liga" vs "Jadranska liga" pri rôznych dvojiciach stávkoviek,
    # ale NIKDY neskrýva konflikt dvoch odlišných už existujúcich kanonických záznamov v DB.
    by_cohort: dict[tuple[str, str, str], list[int]] = {}
    for idx, o in enumerate(raw_obs):
        by_cohort.setdefault((o["kind"], o["fixture_key"], o["canonical"]), []).append(idx)
    uf_parent: dict[tuple[str, str, str, str, str], tuple[str, str, str, str, str]] = {}

    def _uf_find(x):
        while uf_parent.get(x, x) != x:
            uf_parent[x] = uf_parent.get(uf_parent[x], uf_parent[x])
            x = uf_parent[x]
        return x

    def _uf_union(a, b):
        ra, rb = _uf_find(a), _uf_find(b)
        if ra != rb:
            if ra < rb:
                uf_parent[rb] = ra
            else:
                uf_parent[ra] = rb

    node_canons: dict[tuple[str, str, str, str, str], set[str]] = {}
    for idx, o in enumerate(raw_obs):
        k = (o["kind"], o["bookmaker"], o["source"], o["sport"], o["native"])
        uf_parent.setdefault(k, k)
        node_canons.setdefault(k, set()).add(o["canonical"])
    for indices in by_cohort.values():
        if len(indices) < 2:
            continue
        k0 = (raw_obs[indices[0]]["kind"], raw_obs[indices[0]]["bookmaker"],
              raw_obs[indices[0]]["source"], raw_obs[indices[0]]["sport"], raw_obs[indices[0]]["native"])
        for j in indices[1:]:
            kj = (raw_obs[j]["kind"], raw_obs[j]["bookmaker"],
                  raw_obs[j]["source"], raw_obs[j]["sport"], raw_obs[j]["native"])
            # Zjednoť len v rámci rovnakého druhu a športu
            if k0[0] == kj[0] and k0[3] == kj[3]:
                _uf_union(k0, kj)

    # Zisti existujúce kanonické záznamy v DB pre dotknuté uzly
    existing_db_canons: dict[tuple[str, str, str, str, str], set[str]] = {}
    c_pre = _open_registry_write(path)
    try:
        for r in c_pre.execute(
            "SELECT kind, bookmaker, source, sport, native, canonical FROM verified_binding WHERE revoked_at IS NULL"
        ).fetchall():
            existing_db_canons.setdefault(
                (r["kind"], r["bookmaker"], r["source"], r["sport"], r["native"]), set()
            ).add(r["canonical"])
        for r in c_pre.execute(
            "SELECT DISTINCT kind, bookmaker, source, sport, native, canonical FROM learning_observation"
        ).fetchall():
            existing_db_canons.setdefault(
                (r["kind"], r["bookmaker"], r["source"], r["sport"], r["native"]), set()
            ).add(r["canonical"])
    finally:
        c_pre.close()

    comp_nodes: dict[tuple[str, str, str, str, str], list[tuple[str, str, str, str, str]]] = {}
    for k in uf_parent:
        comp_nodes.setdefault(_uf_find(k), []).append(k)
    unified_canon: dict[tuple[str, str, str, str, str], str] = {}
    for root, members in comp_nodes.items():
        if len(members) > 20:
            continue  # Bezpečnostný strop: zabráň tranzitívnemu zrúteniu veľkej zložky
        db_c = set()
        new_c = set()
        for m in members:
            db_c.update(existing_db_canons.get(m, ()))
            new_c.update(node_canons.get(m, ()))
        if len(db_c) > 1:
            continue  # Reálny konflikt voči DB -> nechaj nezjednotené, nech ho karanténa zachytí
        chosen = next(iter(db_c)) if len(db_c) == 1 else min(new_c)
        for m in members:
            unified_canon[m] = chosen
    for o in raw_obs:
        k = (o["kind"], o["bookmaker"], o["source"], o["sport"], o["native"])
        if k in unified_canon:
            o["canonical"] = unified_canon[k]

    # Krok 3: Transakčný zápis pozorovaní, detekcia konfliktov a vyhodnotenie povýšenia (1 SQLite spojenie)
    c = _open_registry_write(path)
    inserted_obs = 0
    touched_keys: set[tuple[str, str, str, str, str]] = set()
    try:
        c.execute("BEGIN IMMEDIATE")
        for o in raw_obs:
            cur = c.execute(
                "INSERT OR IGNORE INTO learning_observation("
                "kind, bookmaker, source, sport, native, canonical, fixture_key, opponent_key, "
                "anchor_ref, evidence_source, upstream_family, event_start, observed_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (o["kind"], o["bookmaker"], o["source"], o["sport"], o["native"], o["canonical"],
                 o["fixture_key"], o["opponent_key"], o["anchor_ref"], o["evidence_source"],
                 o["upstream_family"], o["event_start"], t),
            )
            if cur.rowcount:
                inserted_obs += 1
            touched_keys.add((o["kind"], o["bookmaker"], o["source"], o["sport"], o["native"]))

        # Načítaj pozorovania, lifecycle a verified_binding jedným prechodom
        obs_by_key: dict[tuple[str, str, str, str, str], list] = {}
        for r in c.execute(
            "SELECT kind, bookmaker, source, sport, native, canonical, fixture_key, opponent_key, "
            "anchor_ref, evidence_source, upstream_family, event_start FROM learning_observation"
        ).fetchall():
            k = (r["kind"], r["bookmaker"], r["source"], r["sport"], r["native"])
            if k in touched_keys:
                obs_by_key.setdefault(k, []).append(r)
        lc_by_key: dict[tuple[str, str, str, str, str], tuple[str, str]] = {}
        for r in c.execute(
            "SELECT kind, bookmaker, source, sport, native, state, canonical FROM mapping_lifecycle"
        ).fetchall():
            k = (r["kind"], r["bookmaker"], r["source"], r["sport"], r["native"])
            if k in touched_keys:
                lc_by_key[k] = (r["state"], r["canonical"])
        vb_by_key: dict[tuple[str, str, str, str, str], tuple[str, Any]] = {}
        for r in c.execute(
            "SELECT kind, bookmaker, source, sport, native, canonical, revoked_at FROM verified_binding"
        ).fetchall():
            k = (r["kind"], r["bookmaker"], r["source"], r["sport"], r["native"])
            if k in touched_keys:
                vb_by_key[k] = (r["canonical"], r["revoked_at"])
        c.execute("COMMIT")
    except Exception:
        try:
            c.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        c.close()

    candidates = 0
    promoted = 0
    quarantined = 0
    conflicts: list[dict] = []
    to_quarantine: list[tuple] = []
    to_promote_vb: list[tuple] = []
    to_upsert_lc: list[tuple] = []
    to_audit: list[tuple] = []
    to_note_cand: list[tuple] = []

    for kind, bookmaker, source, sport, native in sorted(touched_keys):
        k = (kind, bookmaker, source, sport, native)
        rows = obs_by_key.get(k, [])
        lc = lc_by_key.get(k)
        vb = vb_by_key.get(k)

        if lc is not None and lc[0] in ("REJECTED", "REVOKED"):
            continue
        canonicals = sorted({r["canonical"] for r in rows})
        if len(canonicals) > 1 or (
            vb is not None and vb[1] is None and vb[0] not in canonicals
        ):
            reason = f"conflicting_canonicals:{canonicals}"
            to_quarantine.append((kind, bookmaker, source, sport, native, reason, canonicals, len(rows)))
            continue

        if not canonicals:
            continue
        canonical = canonicals[0]
        anchor_rows = [r for r in rows if r["anchor_ref"]]
        anchor_fixtures = {r["fixture_key"] for r in anchor_rows}
        anchor_opponents = {r["opponent_key"] for r in anchor_rows}
        all_fixtures = {r["fixture_key"] for r in rows}
        all_opponents = {r["opponent_key"] for r in rows}
        starts = [float(r["event_start"]) for r in rows]
        span_sec = (max(starts) - min(starts)) if len(starts) >= 2 else 0.0

        anchor_ok = (
            len(anchor_fixtures) >= ANCHOR_PROMOTE_MIN_FIXTURES
            and len(anchor_opponents) >= ANCHOR_PROMOTE_MIN_OPPONENTS
        )
        no_anchor_ok = (
            len(all_fixtures) >= NO_ANCHOR_PROMOTE_MIN_FIXTURES
            and len(all_opponents) >= NO_ANCHOR_PROMOTE_MIN_OPPONENTS
            and span_sec >= NO_ANCHOR_PROMOTE_MIN_SPAN_SEC
        )

        ev_summary = {
            "fixtures": len(all_fixtures),
            "anchor_fixtures": len(anchor_fixtures),
            "opponents": len(all_opponents),
            "span_sec": round(span_sec, 1),
            "sources": sorted({r["evidence_source"] for r in rows}),
        }
        if auto_promote and (anchor_ok or no_anchor_ok) and (lc is None or lc[0] != "QUARANTINED"):
            prov = "auto:anchor_corroborated" if anchor_ok else "auto:multi_fixture_corroborated"
            origins_set: set[str] = set()
            for r in rows:
                if r["evidence_source"]:
                    origins_set.add(str(r["evidence_source"]))
                for part in str(r["upstream_family"] or "").split(","):
                    part = part.strip()
                    if part:
                        origins_set.add(f"upstream:{part}")
            origins_list = sorted(origins_set)[:8]
            if len(origins_list) < 2:
                origins_list = sorted(origins_set | {f"bookmaker:{bookmaker.lower()}", "adaptive_corroboration"})[:8]
            lineage = {
                "authority": "adaptive_learner",
                "source_record": f"{prov}:{len(all_fixtures)}f/{len(all_opponents)}o",
                "origins": origins_list,
                "subject": f"{bookmaker}/{sport}/{native}",
                "attested_by": author,
            }
            conf = 0.98 if anchor_ok else 0.92
            if vb is None or vb[1] is not None:
                to_promote_vb.append((kind, bookmaker, source, sport, native, canonical, prov, conf, lineage))
            to_upsert_lc.append((kind, bookmaker, source, sport, native, canonical, "VERIFIED", conf, prov, "auto_promoted", ev_summary))
            to_audit.append((f"lifecycle:{kind}:{bookmaker}:{source}:{sport}:{native}", "auto_promote", f"{canonical} ({prov})"))
            promoted += 1
        else:
            if lc is None or lc[0] not in ("VERIFIED", "QUARANTINED"):
                to_upsert_lc.append((
                    kind, bookmaker, source, sport, native, canonical, "CANDIDATE",
                    min(0.85, 0.35 + 0.15 * len(all_fixtures)),
                    "auto:candidate", "insufficient_corroboration", ev_summary,
                ))
                candidates += 1
            to_note_cand.append((kind, bookmaker, source, sport, native, canonical, ev_summary))

    for kind, bookmaker, source, sport, native, reason, canonicals, n_rows in to_quarantine:
        qres = quarantine_mapping(
            path, kind, bookmaker, source, sport, native,
            reason=reason, author=author,
            evidence={"canonicals": canonicals, "observations": n_rows},
            cascade=True, now=t,
        )
        quarantined += len(qres["quarantined"])
        conflicts.append({"key": f"{kind}:{bookmaker}:{source}:{sport}:{native}",
                          "canonicals": canonicals, "quarantined": qres["quarantined"]})

    for kind, bookmaker, source, sport, native, canonical, prov, conf, lineage in to_promote_vb:
        record_verified_binding(
            path, kind, bookmaker, source, sport, native, canonical,
            provenance=prov, author=author, confidence=conf, lineage=lineage,
            replace=False, revive=False,
        )

    if to_upsert_lc or to_note_cand:
        c = _open_registry_write(path)
        try:
            c.execute("BEGIN IMMEDIATE")
            for kind, bookmaker, source, sport, native, canonical, state, conf, prov, reason, ev_summary in to_upsert_lc:
                _upsert_lifecycle(
                    c, kind=kind, bookmaker=bookmaker, source=source, sport=sport,
                    native=native, canonical=canonical, state=state,
                    confidence=conf, provenance=prov, reason=reason, evidence=ev_summary, now=t,
                )
            for target, action, detail in to_audit:
                MatchStore._audit(c, target, action, detail)
            for kind, bookmaker, source, sport, native, canonical, ev_summary in to_note_cand:
                c.execute(
                    "INSERT INTO identity_candidate(kind, bookmaker, source, sport, native, canonical, "
                    "evidence_json, first_seen, last_seen, hits) VALUES(?,?,?,?,?,?,?,?,?,1) "
                    "ON CONFLICT(kind, bookmaker, source, sport, native, canonical) DO UPDATE SET "
                    "evidence_json=excluded.evidence_json, last_seen=excluded.last_seen, hits=hits+1",
                    (kind, bookmaker, source, sport, native, canonical,
                     json.dumps(ev_summary, sort_keys=True, ensure_ascii=False), t, t),
                )
            c.execute("COMMIT")
        except Exception:
            try:
                c.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            c.close()
    return {
        "observations": inserted_obs,
        "candidates": candidates,
        "promoted": promoted,
        "quarantined": quarantined,
        "conflicts": conflicts,
    }


def bootstrap_friend_aliases(
    path: str | os.PathLike,
    aliases: str | os.PathLike | dict[str, str],
    *,
    snapshots: list[list[Event]] | None = None,
    now: float | None = None,
    author: str = "bootstrap:surebettester",
) -> dict:
    """Prevedie globálne referenčné aliasy (~619 z `aliases.json`) na scoped návrhy (CANDIDATE).

    Nikdy ich neimportuje slepo ako globálne dôveryhodné produkčné mapovania:
    - deteguje reťazce (A -> B -> C), nejednoznačné ciele a krížovo-športové kolízie
      (napr. `Novyj Urengoj -> Fakel`),
    - ak sú dodané lokálne snímky (`snapshots`), určí šport/stávkovku/zdroj a overí
      podporu cez nezávislé auditované kotvy; automaticky povýši len plne podložené mapovania,
    - všetko nepodložené, nejednoznačné alebo konfliktné ostáva v `CANDIDATE` (alebo `QUARANTINED`)
      pripravené pre Review Queue.
    """
    from . import identity as _id, matcher as _m, sister_feeds as _sf

    t = time.time() if now is None else float(now)
    if isinstance(aliases, (str, os.PathLike)):
        raw_map = json.loads(Path(aliases).read_text(encoding="utf-8"))
    else:
        raw_map = dict(aliases)
    if not isinstance(raw_map, dict):
        raise ValueError("aliases musí byť JSON objekt {raw: target}")

    # 1. Normalizácia, detekcia reťazcov a kolízií
    norm_map: dict[str, tuple[str, str]] = {}   # exact(raw) -> (raw, target)
    chains: list[str] = []
    exact_targets = {_id.exact_name(v) for v in raw_map.values() if isinstance(v, str)}
    for k, v in raw_map.items():
        if not isinstance(k, str) or not isinstance(v, str) or not k.strip() or not v.strip():
            continue
        ek, ev = _id.exact_name(k), _id.exact_name(v)
        if not ek or not ev or ek == ev:
            continue
        if ek in exact_targets:
            chains.append(f"{k} -> {v}")
        norm_map[ek] = (k, v)

    # 2. Kontext z lokálnych snímok (ak sú k dispozícii): zisti (sport, bookmaker, source) pre raw mená
    # a skontroluj nezávislú koroboráciu cez auditované Sportradar kotvy.
    seen_scopes: dict[str, set[tuple[str, str, str]]] = {}   # exact_name -> {(book, source, sport)}
    anchor_corrob: dict[tuple[str, str, str, str], set[tuple[str, str]]] = {}  # (book,src,sport,native) -> {(anchor,opp)}
    if snapshots:
        flat = [e for s in snapshots for e in s if e.identity_source]
        by_anchor: dict[tuple[str, str], list[Event]] = {}
        for e in flat:
            bk, src = e.identity_source
            for side in (e.home, e.away):
                ex = _id.exact_name(side)
                if ex:
                    seen_scopes.setdefault(ex, set()).add((bk, src, e.sport))
            for ns, rid in (e.refs or {}).items():
                cns = _id.audited_external_canonical(e.identity_source, ns)
                if cns and rid:
                    by_anchor.setdefault((cns, str(rid)), []).append(e)
        for (cns, rid), evs in by_anchor.items():
            if len(evs) < 2 or len({e.sport for e in evs}) != 1:
                continue
            if len({_sf.upstream_feed_family(e.identity_source[0]) for e in evs}) < 2:
                continue
            empty_ev = EvidenceSnapshot(t, True, (), frozenset())
            sigs_map = {e.id: _id.fixture_evidence(e, empty_ev) for e in evs}
            # Zápas s kotvou: ak jedna stávkovka má raw meno `ek` a druhá cieľ `ev` na tej istej strane
            for a in evs:
                for b in evs:
                    if a.id == b.id:
                        continue
                    if _sf.are_same_upstream_family(a.identity_source[0], b.identity_source[0]):
                        continue
                    sig_a, sig_b = sigs_map.get(a.id), sigs_map.get(b.id)
                    if sig_a is None or sig_b is None:
                        continue
                    ori, _min_c, _margin, _dt = _m._anchor_bridge_orientation(a, sig_a, b, sig_b, max_dt=900.0)
                    if ori is None:
                        continue
                    pairs = ((a.home, b.home, b.away), (a.away, b.away, b.home)) if ori == "same" else (
                        (a.home, b.away, b.home), (a.away, b.home, b.away)
                    )
                    for ra, rb, opp in pairs:
                        eka, ekb = _id.exact_name(ra), _id.exact_name(rb)
                        if eka in norm_map:
                            target_ex = _id.exact_name(norm_map[eka][1])
                            if ekb == target_ex or _m.canon_name(rb) == _m.canon_name(norm_map[eka][1]):
                                key = (a.identity_source[0], a.identity_source[1], a.sport, eka)
                                anchor_corrob.setdefault(key, set()).add((f"{cns}:{rid}", _id.exact_name(opp)))

    proposals = 0
    verified = 0
    cross_sport_flagged = 0
    chained_flagged = 0
    c = _open_registry_write(path)
    try:
        c.execute("BEGIN IMMEDIATE")
        for ek, (raw_k, raw_v) in sorted(norm_map.items()):
            scopes = sorted(seen_scopes.get(ek, set()))
            sports = {sp for _, _, sp in scopes}
            is_chain = ek in exact_targets
            if is_chain:
                chained_flagged += 1
            if len(sports) > 1:
                cross_sport_flagged += 1
            if not scopes:
                # Nezachytili sme v snímkach -> ohraničený neoverený návrh pre manuálnu revíziu
                scopes = [("reference", "surebettester", "unknown")]
            for bk, src, sport in scopes:
                canonical = f"team:{sport}:{_m.canon_name(raw_v) or _id.exact_name(raw_v)}"
                corrob = anchor_corrob.get((bk, src, sport, ek), set())
                anchors = {a for a, _ in corrob}
                opps = {o for _, o in corrob}
                reasons = []
                if is_chain:
                    reasons.append("ambiguous_alias_chain")
                if len(sports) > 1:
                    reasons.append(f"cross_sport_bleed:{sorted(sports)}")
                ev_info = {
                    "reference_raw": raw_k, "reference_target": raw_v,
                    "anchor_fixtures": len(anchors), "anchor_opponents": len(opps),
                    "flags": reasons,
                }
                can_promote = (
                    sport != "unknown"
                    and not reasons
                    and len(anchors) >= ANCHOR_PROMOTE_MIN_FIXTURES
                    and len(opps) >= ANCHOR_PROMOTE_MIN_OPPONENTS
                )
                if can_promote:
                    # Overenie priamo v tej istej transakcii (ak ešte neexistuje aktívne viazanie)
                    existing = c.execute(
                        "SELECT canonical, revoked_at FROM verified_binding "
                        "WHERE kind='participant' AND bookmaker=? AND source=? AND sport=? AND native=?",
                        (bk, src, sport, ek),
                    ).fetchone()
                    if existing is None:
                        lin = json.dumps({
                            "authority": "bootstrap_corroborated",
                            "source_record": f"surebettester:{raw_k}->{raw_v}",
                            "origins": ["surebettester_aliases", "audited_sportradar"],
                            "subject": f"{bk}/{sport}/{ek}",
                            "attested_by": author,
                        }, ensure_ascii=False, sort_keys=True)
                        c.execute(
                            "INSERT INTO verified_binding(kind, bookmaker, source, sport, native, "
                            "canonical, confidence, provenance, author, verified_at, valid_until, lineage) "
                            "VALUES('participant',?,?,?,?,?,?,?,?,?,NULL,?)",
                            (bk, src, sport, ek, canonical, 0.96,
                             "bootstrap:reference_anchor_corroborated", author, t, lin),
                        )
                        _upsert_lifecycle(
                            c, kind="participant", bookmaker=bk, source=src, sport=sport,
                            native=ek, canonical=canonical, state="VERIFIED", confidence=0.96,
                            provenance="bootstrap:reference_anchor_corroborated",
                            reason="corroborated_by_audited_anchors", evidence=ev_info, now=t,
                        )
                        verified += 1
                        continue
                state = "QUARANTINED" if len(sports) > 1 else "CANDIDATE"
                _upsert_lifecycle(
                    c, kind="participant", bookmaker=bk, source=src, sport=sport,
                    native=ek, canonical=canonical, state=state,
                    confidence=0.4 if not reasons else 0.1,
                    provenance="bootstrap:reference_proposal",
                    reason=",".join(reasons) if reasons else "uncorroborated_reference_alias",
                    evidence=ev_info, now=t,
                )
                proposals += 1
        MatchStore._audit(
            c, "bootstrap:surebettester", "import_proposals",
            f"total={len(norm_map)} verified={verified} proposals={proposals} "
            f"chains={chained_flagged} cross_sport={cross_sport_flagged}",
        )
        c.execute("COMMIT")
    except Exception:
        try:
            c.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        c.close()
    return {
        "input_aliases": len(raw_map),
        "normalized": len(norm_map),
        "verified": verified,
        "proposals": proposals,
        "chains_flagged": chained_flagged,
        "cross_sport_flagged": cross_sport_flagged,
    }


class MatchStore:
    """Register pre resolver (vrstva 2) + zápis override/revízií z panelu."""

    def __init__(self, path: str | None = None, panel: bool = False):
        from . import config as cfg
        self._file = Path(path) if path else Path(cfg.MATCH_STORE_FILE)
        self._mirror = self._file.with_name(self._file.stem + "_overrides.json")
        self._panel = panel
        self._busy_ms = int(cfg.MATCH_STORE_BUSY_MS)
        self._link_days = float(cfg.MATCH_STORE_LINK_DAYS)
        self._archive_days = float(cfg.MATCH_STORE_ARCHIVE_DAYS)
        self.rule_version = cfg.MATCH_RULE_VERSION
        self.health = {"ok": False, "stateless": True, "warning": None, "moved_aside": None,
                       "restored_from": None, "unsaved": 0, "last_cycle_ms": None,
                       "last_retention_ts": None, "schema": len(_SCHEMA)}
        self._links: dict[tuple, dict] = {}
        self._pairs: dict[tuple, dict] = {}
        self._overrides: dict[tuple, dict] = {}
        self._aliases: dict[tuple[str, str], dict] = {}     # (sport, norm_name) -> alias row (aktívne)
        self._corrob: dict[tuple[str, str, str], dict] = {}  # (sport, na, nb) -> {pair_key: (first,last,tier)}
        self._corrob_dirty: set = set()
        self._comp_links: set = set()                       # (šport, kľúč súťaže A, kľúč B) prepojené kotvami
        self._alias_hits: dict[tuple, int] = {}
        self._conn: sqlite3.Connection | None = None
        self._writer_conn: sqlite3.Connection | None = None
        self._writer: threading.Thread | None = None
        self._q: "queue.Queue" = queue.Queue()
        self._dv: int | None = None        # PRAGMA data_version pri otvorení
        self._dv_own = 0                   # vlastné commity od poslednej kontroly
        self._newer_schema = False
        self._pending_audit: list[tuple] = []
        self._mirror_mtime: float | None = (
            os.path.getmtime(self._mirror) if os.path.exists(self._mirror) else None)   # baseline zrkadla
        self.open()

    # ---------- otvorenie, migrácie, obnova ----------

    def open(self) -> None:
        if self._panel:
            self._open_panel()
        else:
            self._open_scanner()

    def _tune(self, c: sqlite3.Connection) -> None:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute(f"PRAGMA busy_timeout={self._busy_ms}")
        c.execute("PRAGMA synchronous=NORMAL")

    def _quick_ok(self, c: sqlite3.Connection) -> bool:
        row = c.execute("PRAGMA quick_check").fetchone()
        return bool(row) and str(row[0]).lower().startswith("ok")

    def _backups(self) -> list[Path]:
        try:
            found = list(self._file.parent.glob(self._file.name + ".backup-*"))
            return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            return []

    def _backup(self) -> bool:
        """Denná online záloha vedľa registra (plán 8.5); pri chybe len False."""
        if not self._conn or not os.path.exists(self._file):
            return False
        target = Path(str(self._file) + ".backup-" + time.strftime("%Y%m%d"))
        try:
            dst = _conn(target)
            self._conn.backup(dst)
            dst.close()
            for side in self._backups()[1:]:        # držíme ~30 denných záloh
                if time.time() - side.stat().st_mtime > 30 * 86400:
                    side.unlink(missing_ok=True)
            return True
        except sqlite3.Error:
            return False

    def _apply_migrations(self, c: sqlite3.Connection) -> None:
        ver = c.execute("PRAGMA user_version").fetchone()[0]
        if not isinstance(ver, int):
            return
        if ver > len(_SCHEMA):
            raise SchemaTooNew(f"register má schému v{ver}, tento kód pozná v{len(_SCHEMA)}")
        if ver == len(_SCHEMA):
            return
        if os.path.exists(self._file) and self._file.stat().st_size > 0:
            self._backup()
        c.execute("BEGIN IMMEDIATE")
        try:
            # Dva inicializátory môžu obidva prečítať starú verziu pred zámkom;
            # po získaní zápisového zámku rozhoduje čerstvá verzia, nie tá pred ním.
            ver = c.execute("PRAGMA user_version").fetchone()[0]
            if not isinstance(ver, int):
                c.execute("ROLLBACK")
                return
            if ver > len(_SCHEMA):
                raise SchemaTooNew(f"register má schému v{ver}, tento kód pozná v{len(_SCHEMA)}")
            pending = _SCHEMA[ver:]
            if not pending:
                c.execute("ROLLBACK")
                return
            for stmt in pending:
                c.execute(stmt)                     # každá položka = jeden príkaz
            c.execute(f"PRAGMA user_version = {len(_SCHEMA)}")
            c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)", (str(len(_SCHEMA)),))
            c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('migrated_at', ?)", (f"{time.time():.0f}",))
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise
        self._audit_standalone("store", "migrate", f"v{ver} -> v{len(_SCHEMA)}")


    def _open_scanner(self) -> None:
        err: str | None = None
        while True:                                  # 2. kolo len po obnove zo zálohy
            try:
                self._conn = _conn(self._file)
                self._tune(self._conn)
                ver = self._conn.execute("PRAGMA user_version").fetchone()[0]
                if isinstance(ver, int) and ver > len(_SCHEMA):
                    raise SchemaTooNew(f"v{ver}")
                if not self._quick_ok(self._conn):
                    raise sqlite3.DatabaseError("quick_check zlyhal")
            except SchemaTooNew as e:                # zdravý súbor, len novší: NIKDY bokom
                self._close_main()
                self.health.update(ok=False, stateless=True, warning=f"novšia schéma ({e}) – bez migrácie dozadu")
                return
            except sqlite3.DatabaseError as e:       # poškodený súbor: bokom + obnova
                self._close_main()
                if not _is_corruption(e):            # zámok alebo I/O: súbor ostáva na mieste
                    self.health.update(ok=False, stateless=True, warning=f"register dočasne nedostupný: {e}")
                    return
                if err is not None:
                    self.health.update(ok=False, stateless=True, warning=f"register nedostupný: {err}")
                    return
                err = str(e)
                if not self._recover(err):
                    self.health.update(ok=False, stateless=True, warning=f"register nedostupný: {err}")
                    return
                continue
            self._apply_migrations(self._conn)
            self._conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('rule_version', ?)", (self.rule_version,))
            for subject, action, detail in self._pending_audit:
                self._audit_standalone(subject, action, detail)
            self._pending_audit = []
            self._backup()                    # denná záloha aj pri bežnom štarte (vždy svieža)
            self._dv = self._conn.execute("PRAGMA data_version").fetchone()[0]
            self.health.update(ok=True, stateless=False, warning=None,
                               schema=self._conn.execute("PRAGMA user_version").fetchone()[0])
            self.health["last_retention_ts"] = time.time()   # automatická retencia až o hodinu
            return

    def _open_panel(self) -> None:
        """Panel nikdy nemigruje; do novšej schémy odmieta zapisovať (plán 8.5)."""
        if not os.path.exists(self._file):
            self.health.update(ok=False, stateless=True, warning="register neexistuje (scanner ešte nebežal)")
            return
        try:
            self._conn = _conn(self._file)
            self._tune(self._conn)
            if not self._quick_ok(self._conn):
                raise sqlite3.DatabaseError("quick_check zlyhal")
            ver = self._conn.execute("PRAGMA user_version").fetchone()[0]
            if isinstance(ver, int) and ver > len(_SCHEMA):
                self._newer_schema = True
                self.health.update(ok=True, stateless=False, warning=f"novšia schéma v{ver} – iba čítanie")
            else:
                self.health.update(ok=True, stateless=False, warning=None, schema=ver)
            self._dv = self._conn.execute("PRAGMA data_version").fetchone()[0]
        except sqlite3.DatabaseError as e:
            self._close_main()
            self.health.update(ok=False, stateless=True, warning=f"panel: register nedostupný: {e}")

    def _close_main(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            self._conn = None

    def _sidecars(self, f: Path) -> list[Path]:
        return [Path(str(f) + "-wal"), Path(str(f) + "-shm")]

    def _move_aside(self, f: Path) -> Path:
        """Presunie súbor bokom – nikdy nemaže (plán 8.5)."""
        aside = Path(str(f) + ".corrupt-" + time.strftime("%Y%m%dT%H%M%S"))
        os.replace(f, aside)
        for s in self._sidecars(f):
            if s.exists():
                os.replace(s, Path(str(aside) + str(s)[len(str(f)):]))
        return aside

    def _recover(self, why: str) -> bool:
        """Poškodený register presunieme bokom (nikdy nemaž), obnovíme poslednú
        použiteľnú zálohu. Trvalý marker obnovy sa zapíše PRED posunom/obnovou,
        takže snapshot je nedostupný, kým ho človek explicitne nepotvrdí (CLI
        recovery-ack); obnova tak nikdy ticho nevzkriesi odvolané dôkazy."""
        if not os.path.exists(self._file):
            self._pending_audit = [("store", "recover_no_file", why)]
            return False                      # súbor neexistuje: netreba nič presúvať
        marker = {"at": time.time(), "why": why, "db": str(self._file)}
        if not _write_recovery_marker(self._file, marker):
            self.health["warning"] = f"obnova zablokovaná: marker sa nepodarilo zapísať ({why})"
            self._pending_audit = [("store", "recovery_marker_failed", why)]
            return False                      # bez markeru sa nič neposúva ani neobnovuje
        aside = self._move_aside(self._file)
        self.health["moved_aside"] = str(aside)
        events: list[tuple] = [("store", "moved_aside", f"{aside}: {why}")]
        marker.update(moved_aside=str(aside))
        _write_recovery_marker(self._file, marker)
        for b in self._backups():
            tmp = Path(str(self._file) + ".restore.tmp")
            try:
                shutil.copyfile(b, tmp)
                probe = _conn(tmp)
                ok = self._quick_ok(probe)
                probe.close()
                if not ok:
                    raise sqlite3.DatabaseError("quick_check zálohy zlyhal")
                os.replace(tmp, self._file)
                # záloha je kompletný obraz vrátane -wal? Nie: copyfile len jedného
                # súboru; WAL sa do zálohy zalomil checkpointom pri backup().
                self.health["restored_from"] = str(b)
                marker.update(restored_from=str(b))
                _write_recovery_marker(self._file, marker)
                events.append(("store", "restored", str(b)))
                self._pending_audit = events
                return True
            except (OSError, sqlite3.Error) as e:
                tmp.unlink(missing_ok=True)
                events.append(("store", "restore_failed", f"{b}: {e}"))
        marker["restore_failed"] = True
        _write_recovery_marker(self._file, marker)
        self._pending_audit = events
        return False

    def _audit_standalone(self, subject: str, action: str, detail: str = "") -> None:
        """Záznam do auditu mimo bežnej transakcie – vytvára tabuľku len vtedy,
        keď ešte neexistuje (nemôže predbehnúť migráciu)."""
        target = self._file if os.path.exists(self._file) else ":memory:"
        try:
            c = _conn(target)
            c.execute("INSERT INTO audit(at, subject, action, detail) VALUES(?, ?, ?, ?)",
                      (time.time(), subject, action, detail[:400]))
            c.close()
        except sqlite3.Error:
            pass                       # bez tabuľky audit: obnova registra nesmie zlyhať

    # ---------- write-behind: JEDNO vlákno, jedna transakcia za cyklus ----------

    def record_decisions(self, batch: list[dict]) -> int:
        """Zapíše rozhodnutia cyklu: pamäť hneď, disk na pozadí (sk nečaká).
        Položka linku: bookmaker, fixture_id, phase, identity_hash, status,
        orientation, canonical_event_id, rule_version, start_ts, tier,
        confidence, alias_ids, evidence. Položka páru: {'pair': (aB,aF,bB,bF)},
        'a_hash', 'b_hash', 'outcome', 'reasons', 'start_ts'…"""
        if not batch:
            return 0
        mem: list[dict] = []
        now = time.time()
        for item in batch:
            if "pair" in item:
                key = order_pair(*item["pair"])
                m = {"a_bookmaker": key[0], "a_fixture": key[1],
                     "b_bookmaker": key[2], "b_fixture": key[3],
                     "a_hash": item.get("a_hash"), "b_hash": item.get("b_hash"),
                     "outcome": item["outcome"], "tier": item.get("tier"),
                     "reasons": "|".join(item.get("reasons") or []),
                     "evidence_json": json.dumps(item.get("evidence") or {}, ensure_ascii=False),
                     "decided_at": item.get("decided_at") or now,
                     "start_ts": item.get("start_ts")}
                self._pairs[key] = m
            else:
                key = (item["bookmaker"], str(item["fixture_id"]), item["phase"])
                m = {"bookmaker": key[0], "fixture_id": key[1], "phase": key[2],
                     "identity_hash": item["identity_hash"],
                     "canonical_event_id": item.get("canonical_event_id"),
                     "orientation": item.get("orientation") or "unknown",
                     "status": item["status"],
                     "tier": item.get("tier"), "confidence": item.get("confidence"),
                    "alias_ids": json.dumps(item["alias_ids"], ensure_ascii=False)
                    if isinstance(item.get("alias_ids"), (list, tuple)) else item.get("alias_ids"),
                    "rule_version": item.get("rule_version") or self.rule_version,
                     "evidence_json": json.dumps(item.get("evidence") or {}, ensure_ascii=False),
                     "decided_at": item.get("decided_at") or now, "last_seen": now,
                     "start_ts": item.get("start_ts")}
                self._links[key] = m
            mem.append(m)
        if self.health["stateless"]:
            self.health["unsaved"] += len(mem)
            return len(mem)
        if self._writer is None:
            self._writer = threading.Thread(target=self._writer_loop, name="match-store-writer", daemon=True)
            self._writer.start()
        for m in mem:
            self._q.put(m)
        return len(mem)

    def _writer_loop(self) -> None:
        while True:
            first = self._q.get()
            if first is None:
                return
            batch: list[dict] = []
            markers: list[threading.Event] = []
            stop = False
            if isinstance(first, threading.Event):
                markers.append(first)
            else:
                batch.append(first)
            while len(batch) < 20000:
                try:
                    nxt = self._q.get_nowait()
                except queue.Empty:
                    break
                if isinstance(nxt, threading.Event):
                    markers.append(nxt)
                elif nxt is None:
                    stop = True
                else:
                    batch.append(nxt)
            if batch:
                t0 = time.monotonic()
                try:
                    self._write_batch(batch)
                except Exception as e:             # noqa: BLE001 – zápis nesmie zrútiť sken
                    self.health["warning"] = f"write-behind: {e}"
                    self.health["unsaved"] += len(batch)
                self.health["last_cycle_ms"] = (time.monotonic() - t0) * 1000
            for m in markers:
                m.set()
            if stop:
                return
            # retencia najviac raz za hodinu – DELETE-y netreba robiť každý cyklus
            last = self.health.get("last_retention_ts") or 0
            if time.time() - last > 3600:
                try:
                    self.retention()
                except Exception as e:             # noqa: BLE001
                    self.health["warning"] = f"retencia: {e}"

    def _writer_connect(self) -> sqlite3.Connection:
        if self._writer_conn is None:
            self._writer_conn = _conn(self._file)
            self._tune(self._writer_conn)
        return self._writer_conn

    def _write_batch(self, batch: list[dict]) -> None:
        c = self._writer_connect()
        c.execute("BEGIN IMMEDIATE")
        try:
            for m in batch:
                if "a_bookmaker" in m:
                    c.execute("""INSERT INTO pair_decision(a_bookmaker, a_fixture, b_bookmaker, b_fixture,
                        a_hash, b_hash, outcome, tier, reasons, evidence_json, decided_at, start_ts)
                        VALUES(:a_bookmaker, :a_fixture, :b_bookmaker, :b_fixture, :a_hash, :b_hash,
                        :outcome, :tier, :reasons, :evidence_json, :decided_at, :start_ts)
                        ON CONFLICT(a_bookmaker, a_fixture, b_bookmaker, b_fixture) DO UPDATE SET
                        a_hash=excluded.a_hash, b_hash=excluded.b_hash, outcome=excluded.outcome,
                        tier=excluded.tier, reasons=excluded.reasons, evidence_json=excluded.evidence_json,
                        decided_at=excluded.decided_at, start_ts=excluded.start_ts""", m)
                else:
                    c.execute("""INSERT INTO fixture_link(bookmaker, fixture_id, phase, identity_hash,
                        canonical_event_id, orientation, status, tier, confidence, rule_version,
                        alias_ids, evidence_json, decided_at, last_seen, start_ts)
                        VALUES(:bookmaker, :fixture_id, :phase, :identity_hash, :canonical_event_id,
                        :orientation, :status, :tier, :confidence, :rule_version, :alias_ids,
                        :evidence_json, :decided_at, :last_seen, :start_ts)
                        ON CONFLICT(bookmaker, fixture_id, phase) DO UPDATE SET
                        identity_hash=excluded.identity_hash, canonical_event_id=excluded.canonical_event_id,
                        orientation=excluded.orientation, status=excluded.status, tier=excluded.tier,
                        confidence=excluded.confidence, rule_version=excluded.rule_version,
                        alias_ids=excluded.alias_ids, evidence_json=excluded.evidence_json,
                        decided_at=excluded.decided_at, last_seen=excluded.last_seen,
                        start_ts=COALESCE(excluded.start_ts, fixture_link.start_ts)""", m)
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise
        self._dv_own += 1                       # vlastný commit neznamená cudzí zásah

    def flush(self, timeout: float = 5.0) -> bool:
        """Počka, kým write-behind zapíše všetko doteraz odoslané (testy, ukončenie)."""
        if self.health["stateless"] or self._writer is None:
            return True
        marker = threading.Event()
        self._q.put(marker)
        return marker.wait(timeout)

    # ---------- načítanie a vyhľadávanie (horúca cesta) ----------

    def load(self) -> int:
        """Studene načítanie fixture_link / pair_decision / override do pamäti.
        Vráti počet linkov (cieľ S5: 100 000 ≤ 2 s)."""
        t0 = time.monotonic()
        self._links.clear()
        self._pairs.clear()
        self._overrides.clear()
        if self.health["stateless"] or not self._conn:
            self._load_mirror()
            return 0
        for r in self._conn.execute("SELECT * FROM fixture_link"):
            self._links[(r["bookmaker"], r["fixture_id"], r["phase"])] = dict(r)
        for r in self._conn.execute("SELECT * FROM pair_decision"):
            key = (r["a_bookmaker"], r["a_fixture"], r["b_bookmaker"], r["b_fixture"])
            self._pairs[key] = dict(r)
        self.load_aliases()
        dt = time.monotonic() - t0
        if dt > 2.0:
            self.health["warning"] = f"load trval {dt:.1f} s (cieľ ≤ 2 s)"
        return len(self._links)

    def lookup(self, bookmaker: str, fixture_id: str, phase: str,
               identity_hash: str, rule_version: str | None = None) -> dict | None:
        """Rozhodnutie z pamäti (O(1)), LEN kým sa nezmenil identity hash
        ani verzia pravidiel – inak None a fixture ide znova vrstvami 0–3."""
        row = self._links.get((bookmaker, fixture_id, phase))
        if not row:
            return None
        if row.get("identity_hash") != identity_hash:
            return None
        if (rule_version or self.rule_version) != row.get("rule_version"):
            return None
        return self._link_view(row)

    def lookup_pair(self, a_book: str, a_fix: str, b_book: str, b_fix: str,
                    rule_version: str | None = None) -> dict | None:
        """Rozhodnutie o konkrétnom páre (ambiguous/distinct) z pamäti."""
        row = self._pairs.get(order_pair(a_book, a_fix, b_book, b_fix))
        if not row:
            return None
        if (rule_version or self.rule_version) != row.get("rule_version"):
            return None
        try:
            evidence = json.loads(row.get("evidence_json") or "{}")
        except json.JSONDecodeError:
            evidence = {}
        return {"outcome": row.get("outcome"), "tier": row.get("tier"),
                "reasons": [r for r in (row.get("reasons") or "").split("|") if r],
                "evidence": evidence, "decided_at": row.get("decided_at")}

    @staticmethod
    def _link_view(row: dict) -> dict:
        try:
            evidence = json.loads(row.get("evidence_json") or "{}")
        except json.JSONDecodeError:
            evidence = {}
        return {k: row.get(k) for k in ("status", "orientation", "canonical_event_id",
                                        "tier", "confidence", "decided_at", "last_seen")} | {"evidence": evidence}

    # ---------- aliasy účastníkov (WP2.B3, plán 8.5 entity/participant_alias) ----------

    # Učenie aliasov len z OVERENÝCH dôkazov (zadanie 23. 11.): tier 0 = výslovné potvrdenie
    # operátora (override same/same_swapped), tier 1 = kotva v overenom mennom priestore.
    # Tier 3 (podobnosť mien + korobora) sa eviduje len ako KANDIDÁT – opakovanie nič nepovýši.
    _VERIFIED_TIERS = (0, 1)
    #shortcut: 2 rôzne kotvené zápasy pre mená bez lexikálnej väzby (E0); kalibrácia z dlhších behov
    _alias_min_anchor = 2
    _alias_min_corrob = _alias_min_anchor          # spätná kompatibilita názvu (testy, diagnostika)
    #shortcut: 2 rôzne kotvené zápasy na prepojenie súťaží dvoch stávkoviek; kalibrácia z dlhších behov
    _comp_min_anchor = 2

    # ---------- prepojenie súťaží (korobora tieru 3) ----------
    # Súťaže stávkoviek majú vlastné ID a názvy („1. Rumunsko“ vs „Rumunsko / Superliga“),
    # textové porovnanie ich často nespojí. Overené kotvy (tier 0/1) z RÔZNYCH zápasov
    # spoja kľúče „kniha/súťaž“; prepojenie je len nezávislá korobora pre E2 stranu –
    # samo nikdy nespojí zápas. Svedectvá zdieľajú tabuľku alias_corroboration so
    # športom s predponou COMP_PREFIX (rovnaká perzistencia, revokácia cez override).

    def note_competition_evidence(self, sport: str, ka: str, kb: str, pair_key: str, tier: int) -> tuple:
        self.note_pair_evidence(COMP_PREFIX + sport, ka, kb, pair_key, tier=tier)
        return (COMP_PREFIX + sport, *sorted((ka, kb)))

    def competition_linked(self, sport: str, ka: str, kb: str) -> bool:
        return bool(self._comp_links) and (sport, *sorted((ka, kb))) in self._comp_links

    def _refresh_comp_link(self, key: tuple, blocked: set) -> None:
        sport, a, b = key
        ver = {pk for pk, r in (self._corrob.get(key) or {}).items() if r.get("tier") in self._VERIFIED_TIERS}
        plain = (sport[len(COMP_PREFIX):], a, b)
        if key not in blocked and len(ver) >= self._comp_min_anchor:
            self._comp_links.add(plain)
        else:
            self._comp_links.discard(plain)

    def revoke_competition_link(self, sport: str, ka: str, kb: str, author: str = "reviewer") -> bool:
        """Zrušenie prepojenia súťaží: svedectvá preč + zákaz (rovnaké kotvy ho nevzkriesia)."""
        key = (COMP_PREFIX + sport, *sorted((ka, kb)))
        if key not in self._corrob:
            return False
        self._require_writable()
        c = self._short_conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            c.execute("DELETE FROM alias_corroboration WHERE sport=? AND na=? AND nb=?", key)
            self._audit(c, f"competition:{sport}/{key[1]}~{key[2]}", "revoke", author)
            c.execute("COMMIT")
        finally:
            c.close()
        self._corrob.pop(key, None)
        self._corrob_dirty.discard(key)
        self._comp_links.discard((sport, key[1], key[2]))
        self.add_override("alias", self.alias_block_key(*key), "different", author,
                          "revokácia prepojenia súťaží")
        self._dv_own += 1
        return True


    def alias_lookup(self, sport: str, name: str) -> dict | None:
        """Aktívny alias z PAMÄTI (horúca cesta E4): (šport, normálne meno) -> riadok.
        Vracia None, keď register nie je načítaný alebo alias neexistuje."""
        return self._aliases.get((sport, name)) if self._aliases else None
    def links_by_canonical(self) -> dict:
        """canonical_event_id -> {(bookmaker, fixture_id, phase)} aktívnych 'match'
        linkov z PAMÄTI (vrstva 2 overuje celistvosť skupiny, WP2.B1)."""
        out: dict = {}
        for (b, f, p), row in self._links.items():
            if row.get("status") != "match":
                continue
            out.setdefault(row.get("canonical_event_id"), set()).add((b, f, p))
        return out

    def alias_family(self, sport: str, name: str) -> dict[str, dict]:
        """Aktívne normované mená entity daného mena (rovnaké entity_id, rovnaký šport):
        norm_name -> alias row. Dvojica mien je alias-equal ⟺ obe sú v jednej rodine."""
        me = self.alias_lookup(sport, name)
        if me is None:
            return {}
        eid = me.get("entity_id")
        return {a["norm_name"]: a for a in self._aliases.values()
                if a.get("entity_id") == eid and a.get("sport") == sport}

    def alias_e4(self, sport: str, x: str, y: str, count: bool = True) -> bool:
        """Alias-equal (plán 6.C E4): obe mená patria do jednej entity; zásah párovača
        sa počíta k hits aliasu (provenance, WP2.B3 – flush ide cez persist_corrob).
        count=False = interná kontrola registra (učenie), nie použitie aliasu."""
        if not self._aliases:
            return False
        fx = self.alias_family(sport, x)
        hit = bool(fx) and y in fx
        if hit and count:
            self._alias_hits[(sport, x)] = self._alias_hits.get((sport, x), 0) + 1
        return hit

    def alias_ids(self, sport: str, names: tuple) -> list[int] | None:
        """ID aliasových riadkov strán (pre fixture_link.alias_ids pri tier 2 zásahu)."""
        if not self._aliases:
            return None
        out = []
        for n in names:
            r = self.alias_lookup(sport, n)
            if r is not None:
                out.append(int(r["id"]))
        return out or None

    def note_pair_evidence(self, sport: str, na: str, nb: str, pair_key: str,
                           tier: int | None = None, alias_hit: bool = False) -> None:
        """Zapíše dôkaz páru do koroboračnej pamäti (vrátane alias-hit, tie nesvedčia
        o NOVOM aliase, len hydra hits existujúceho). Učí sa len z MATCH rozhodnutí
        tierov 0/1/3 (WP2.B3); AMBIGUOUS nikdy (tu už len zaznamenávame, rozhoduje volajúci)."""
        if not na or not nb:
            return
        if na > nb:
            na, nb = nb, na
        slf = self._corrob.setdefault((sport, na, nb), {})
        self._corrob_dirty.add((sport, na, nb))   # write-behind perzistencia len zmenených
        row = slf.get(pair_key)
        now = time.time()
        if row is None:
            slf[pair_key] = {"first_seen": now, "last_seen": now, "tier": tier, "alias": alias_hit}
        else:
            row["last_seen"] = now
            if tier is not None and (row.get("tier") is None or tier < row["tier"]):
                row["tier"] = tier            # najsilnejšie (najnižšie) overenie páru sa nezhorší

    def learn_alias_from_corrob(self, touched=None) -> int:
        """Povýšenie kandidáta na alias (WP2.B3, sprísnené 23. 11.). Rozhodujú len OVERENÉ
        svedectvá (_VERIFIED_TIERS) z rôznych zápasov (pair_key):
        - operátor (tier 0): jedno potvrdenie stačí,
        - kotva (tier 1): jedna, keď mená majú lexikálnu väzbu bez konfliktu (E1+),
          inak _alias_min_anchor rôznych zápasov.
        Tier 3 svedectvá ostávajú kandidátmi. Blokované dvojice (override scope=alias,
        napr. po revokácii), konflikt triedy a krátke podmnožinové mená sa nepovýšia."""
        if self.health["stateless"]:
            return 0
        n = 0
        keys = self._corrob.items() if touched is None \
            else ((k, self._corrob[k]) for k in touched if k in self._corrob)
        blocked = self._alias_blocks()
        for (sport, na, nb), slf in list(keys):
            if sport.startswith(COMP_PREFIX):
                self._refresh_comp_link((sport, na, nb), blocked)
                continue                          # súťaže sa neučia ako aliasy účastníkov
            if self.alias_e4(sport, na, nb, count=False):
                continue                          # už sú jedna entita
            if (sport, na, nb) in blocked:
                continue                          # operátor alias zrušil/zakázal
            ver = [r for r in slf.values() if not r.get("alias") and r.get("tier") in self._VERIFIED_TIERS]
            if not ver:
                continue
            if not any(r.get("tier") == 0 for r in ver):
                need = 1 if self._lexical_link(sport, na, nb) else self._alias_min_anchor
                if len(ver) < need or self._short_subset(na, nb):
                    continue
            if self._recheck_squad_conflict(na, nb):
                continue
            n += self._learn_alias(sport, na, nb, "anchor" if not any(r.get("tier") == 0 for r in ver)
                                   else "review")
        return n

    def candidate_aliases(self) -> list[dict]:
        """Nepovýšené dvojice mien s počtom svedectiev podľa tieru (diagnostika/review)."""
        out = []
        for (sport, na, nb), slf in self._corrob.items():
            if sport.startswith(COMP_PREFIX) or self.alias_e4(sport, na, nb, count=False):
                continue
            tiers: dict = {}
            for r in slf.values():
                tiers[r.get("tier")] = tiers.get(r.get("tier"), 0) + 1
            out.append({"sport": sport, "na": na, "nb": nb, "witnesses": tiers})
        return out

    @staticmethod
    def _lexical_link(sport: str, na: str, nb: str) -> bool:
        """Mená majú aspoň slabú väzbu bez konfliktu (E1+, bez registra) – jedna overená kotva stačí."""
        from . import matcher as _m
        return _m._evidence(na, nb, True) >= _m.E1

    @staticmethod
    def _short_subset(na: str, nb: str) -> bool:
        """Jednoslovné meno ako podmnožina dlhšieho („cerro“ ⊂ „cerro porteno“, R2): jedno
        slovo často nesie viac klubov – z jednej kotvy sa alias neučí (fail closed)."""
        ta, tb = na.split(), nb.split()
        short, other = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
        return len(short) == 1 and len(other) > 1 and short[0] in other

    def _alias_blocks(self) -> set:
        """(šport, na, nb) zakázané operátorom (override scope='alias', verdict='different')."""
        out = set()
        for (scope, key), o in self.active_overrides().items():
            if scope == "alias" and o.get("verdict") == "different":
                parts = key.split("|")
                if len(parts) == 3:
                    out.add(tuple(parts))
        return out

    @staticmethod
    def alias_block_key(sport: str, a: str, b: str) -> str:
        a, b = sorted((a, b))
        return f"{sport}|{a}|{b}"

    def _recheck_squad_conflict(self, na: str, nb: str) -> bool:
        """WP2.B3 alias poisoning guard: porovnajú sa RANKY ako v párovači
        (_squad_conflict_ev) – neznačené meno = SENIOR; u19/b/youth vs senior
        je KONFLIKT. Naviac: ženy vs neoznačení (seniori) sú pre ALIAS tiež
        konflikt – ellen by to zlúčilo ženský tím s mužským (plán 6.0: ženy
        sú v párovači AMBIGUOUS, alias ale spája natrvalo). Jeden zlý dôkaz
        (kotva/override) teda NEMÔŽE aliasovať cudziu súťažnú triedu."""
        from . import identity as _id, matcher as _m
        ca, cb = _id.squad_class_from_text(na), _id.squad_class_from_text(nb)
        if _m._squad_conflict_ev(ca, cb):
            return True
        return (ca.gender != "unknown" or cb.gender != "unknown") and ca.gender != cb.gender

    def _learn_alias(self, sport: str, na: str, nb: str, source: str) -> int:
        """Zjednotenie mien do JEDNEJ entity (existujúcej alebo novej) a zápis oboch
        participant_alias riadkov; pri konflikte entity (alias už v inej) sa nič nemení.
        Pripojenie k existujúcej entite (tranzitivita A~B, B~C ⇒ A~C) mimo operátora vyžaduje,
        aby nové meno malo s KAŽDÝM členom priame overené svedectvo alebo dôkaz E2+."""
        ent_a = self._alias_entity(sport, na)
        ent_b = self._alias_entity(sport, nb)
        if ent_a is not None and ent_b is not None and ent_a != ent_b:
            return 0                        # obaja aliasovaní inde: konflikt, fail closed
        eid = ent_a or ent_b
        if eid is not None and source != "review":
            newcomer = nb if ent_a is not None else na
            anchor_name = na if ent_a is not None else nb
            if not self._transitive_ok(sport, newcomer, anchor_name):
                self._audit_standalone(f"alias:{sport}/{newcomer}", "transitive_blocked",
                                       f"entity {eid}")
                return 0
        if eid is None:
            eid = self._new_entity(sport, na)
        evid = {"pairs": [k for k, r in (self._corrob.get((sport, min(na, nb), max(na, nb))) or {}).items()
                          if r and not r.get("alias")][:16],
                "tiers": sorted({r.get("tier") for r in (self._corrob.get((sport, min(na, nb), max(na, nb)))
                                                         or {}).values() if r and r.get("tier") is not None})}
        ok = self._write_alias_row(sport, na, eid, source, evid) and \
            self._write_alias_row(sport, nb, eid, source, evid)
        return 1 if ok else 0

    def _transitive_ok(self, sport: str, newcomer: str, partner: str) -> bool:
        from . import matcher as _m
        for member in self.alias_family(sport, partner):
            if member == partner:
                continue
            k = (sport, min(member, newcomer), max(member, newcomer))
            direct = [r for r in (self._corrob.get(k) or {}).values() if r.get("tier") in self._VERIFIED_TIERS]
            if not direct and _m._evidence(newcomer, member, True) < _m.E2:
                return False
        return True

    def _alias_entity(self, sport: str, name: str) -> int | None:
        row = self.alias_lookup(sport, name)
        return int(row["entity_id"]) if row else None

    def _new_entity(self, sport: str, name: str) -> int:
        """Nová entity pre meno (kind + triedy z identity, len čítanie) – krátka transakcia."""
        from . import identity as _id
        self._require_writable()
        kind = _id.participant_kind(name, name, sport)
        sc = _id.squad_class_from_text(name)
        c = self._short_conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            cur = c.execute("INSERT INTO entity(kind, sport, squad_gender, squad_age, squad_reserve) "
                            "VALUES(?, ?, ?, ?, ?)", (kind, sport, sc.gender, sc.age, sc.reserve))
            eid = int(cur.lastrowid)
            c.execute("COMMIT")
        finally:
            c.close()
        self._dv_owned = getattr(self, "_dv_owned", 0) + 1
        self._dv_own += 1
        return eid

    def _write_alias_row(self, sport: str, name: str, entity_id: int, source: str,
                         evidence: dict | None = None) -> bool:
        """INSERT ... ON CONFLICT (family, sport, norm_name, squad_key) DO UPDATE; konflikt
        s aktívnym aliasom INEJ entity vracia False (fail closed). Aktualizuje pamäť."""
        from . import identity as _id
        self._require_writable()
        ex = self.alias_lookup(sport, name)
        if ex is not None and int(ex["entity_id"]) != entity_id:
            return False
        sc = _id.squad_class_from_text(name)
        squad_key = f"{sc.gender}/{sc.age}/{sc.reserve}"
        evid = evidence or {"source": source, "at": time.time()}
        row = {"family": "book", "sport": sport, "norm_name": name, "squad_key": squad_key,
               "entity_id": entity_id, "source": source, "confidence": None,
               "evidence_json": json.dumps(evid, ensure_ascii=False),
               "first_seen": time.time(), "last_seen": time.time(), "hits": 0, "status": "active"}
        c = self._short_conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            try:
                c.execute("""INSERT INTO participant_alias(family, sport, norm_name, squad_key,
                    entity_id, source, confidence, evidence_json, first_seen, last_seen, hits, status)
                    VALUES(:family, :sport, :norm_name, :squad_key, :entity_id, :source, :confidence,
                    :evidence_json, :first_seen, :last_seen, :hits, 'active')""", row)
            except sqlite3.IntegrityError:
                # len aktívny riadok – revokované riadky sú história a nesmú sa oživiť
                c.execute("""UPDATE participant_alias SET entity_id=:entity_id, source=:source,
                    confidence=:confidence, evidence_json=:evidence_json, last_seen=:last_seen
                    WHERE family='book' AND sport=:sport AND norm_name=:norm_name
                    AND squad_key=:squad_key AND status='active'""", row)
            # pamäťový riadok potrebuje id (alias_ids / alias_dependants / revokácia)
            row["id"] = c.execute("SELECT id FROM participant_alias WHERE family='book' AND sport=? "
                                  "AND norm_name=? AND squad_key=? AND status='active'",
                                  (sport, name, squad_key)).fetchone()[0]
            c.execute("COMMIT")
        finally:
            c.close()
        self._aliases[(sport, name)] = row
        self._dv_own += 1
        return True

    def load_aliases(self) -> int:
        """Načítanie aktívnych aliasov a koroborovanej pamäti do PAMÄTI (štart/cudzí zápis)."""
        self._aliases.clear()
        self._corrob.clear()
        if self.health["stateless"] or not self._conn:
            return 0
        try:
            for r in self._conn.execute("SELECT * FROM participant_alias WHERE status='active'"):
                row = dict(r)
                self._aliases[(row["sport"], row["norm_name"])] = row
            for r in self._conn.execute("SELECT sport, na, nb, pair_key, tier, first_seen, last_seen "
                                        "FROM alias_corroboration"):
                row = dict(r)
                self._corrob.setdefault((row["sport"], row["na"], row["nb"]), {})[row["pair_key"]] = {
                    "first_seen": row["first_seen"], "last_seen": row["last_seen"],
                    "tier": row["tier"], "alias": False}
        except sqlite3.Error:
            pass                       # ešte bez tabuliek (migrácia beží pri otvorení)
        self._comp_links.clear()
        blocked = self._alias_blocks() if self._corrob else set()
        for key in self._corrob:
            if key[0].startswith(COMP_PREFIX):
                self._refresh_comp_link(key, blocked)
        return len(self._aliases)

    def add_alias(self, sport: str, na: str, nb: str, source: str = "review",
                  author: str = "reviewer") -> int:
        """Alias z review (tier 0 „rozšírený verdikt na mená", plán 8.8) alebo seed.
        Nekontroluje koroboráciu – autorizácia je na volajúcom. Výslovné potvrdenie
        operátora ruší skorší zákaz (override scope=alias) tej istej dvojice."""
        key = self.alias_block_key(sport, na, nb)
        if ("alias", key) in self.active_overrides():
            self.revoke_override("alias", key, author)
        return self._learn_alias(sport, na, nb, source)

    def revoke_alias(self, sport: str, name: str, author: str = "reviewer") -> bool:
        """Zrušenie aliasu mena (status='revoked', audit, pamäť). Bez zvyškov:
        - fixture_linky závislé od ktoréhokoľvek aliasu entity sa zmažú (ďalší cyklus ich
          rozhodne znova vrstvami 0/1/3 bez aliasu, plán 8.5 bod 3),
        - svedectvá dvojíc meno × členovia entity sa zmažú a dvojice dostanú zákaz
          (override scope=alias, verdict=different) – rovnaké kotvy alias nevzkriesia,
        - osamotený zvyšný člen entity sa tiež zruší (entita bez dvojice nič nespája)."""
        row = self.alias_lookup(sport, name)
        if row is None:
            return False
        self._require_writable()
        family = self.alias_family(sport, name)
        others = [m for m in family if m != name]
        drop = [row] + ([family[others[0]]] if len(others) == 1 else [])
        dep = sorted({k for r in family.values() for k in self.alias_dependants(r["id"])})
        pairs = [(sport, min(name, m), max(name, m)) for m in others]
        c = self._short_conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            c.executemany("UPDATE participant_alias SET status='revoked' WHERE id=?",
                          [(r["id"],) for r in drop])
            c.executemany("DELETE FROM fixture_link WHERE bookmaker=? AND fixture_id=? AND phase=?", dep)
            c.executemany("DELETE FROM alias_corroboration WHERE sport=? AND na=? AND nb=?", pairs)
            self._audit(c, f"alias:{sport}/{name}", "revoke",
                        f"{author}; entity {row['entity_id']}; re-resolve {len(dep)} linkov; "
                        f"zákaz {len(pairs)} dvojíc")
            c.execute("COMMIT")
        finally:
            c.close()
        for r in drop:
            self._aliases.pop((sport, r["norm_name"]), None)
        for key in dep:
            self._links.pop(key, None)
        for p in pairs:
            self._corrob.pop(p, None)
            self._corrob_dirty.discard(p)
        for p in pairs:
            self.add_override("alias", self.alias_block_key(*p), "different", author,
                              f"revokácia aliasu {name}")
        self._dv_own += 1
        return True

    def alias_dependants(self, alias_id: int) -> list[tuple]:
        """Kľúče fixture_link, ktorých alias_ids obsahuje daný alias (presne, z pamäte)."""
        out = []
        for key, r in self._links.items():
            ids = r.get("alias_ids")
            if isinstance(ids, str):
                try:
                    ids = json.loads(ids)
                except ValueError:
                    ids = None
            if ids and alias_id in ids:
                out.append(key)
        return out

    def persist_corrob(self) -> int:
        """Zápis ZMENENEJ koroboračnej pamäti a hits aliasov na disk (write-behind,
        jedna krátka transakcia – v steady-state S5 je to pár riadkov za cyklus)."""
        if self.health["stateless"]:
            return 0
        rows = [{"sport": s, "na": a, "nb": b, "pair_key": pk, "tier": r.get("tier"),
                 "first_seen": r["first_seen"], "last_seen": r["last_seen"]}
                for (s, a, b) in list(self._corrob_dirty)
                for pk, r in (self._corrob.get((s, a, b)) or {}).items()]
        hits = dict(self._alias_hits)
        if not rows and not hits:
            return 0
        c = self._short_conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            for row in rows:
                c.execute("""INSERT INTO alias_corroboration(sport, na, nb, pair_key, tier,
                    first_seen, last_seen) VALUES(:sport, :na, :nb, :pair_key, :tier,
                    :first_seen, :last_seen) ON CONFLICT(sport, na, nb, pair_key) DO UPDATE SET
                    tier=excluded.tier, last_seen=excluded.last_seen""", row)
            for (sport, name), n in hits.items():
                c.execute("UPDATE participant_alias SET hits = hits + ?, last_seen = ? "
                          "WHERE sport = ? AND norm_name = ? AND status='active'",
                          (n, time.time(), sport, name))
            c.execute("COMMIT")
        finally:
            c.close()
        self._corrob_dirty.clear()
        self._alias_hits.clear()
        self._dv_own += 1
        return len(rows)

    # ---------- zrkadlo override (stateless režim) ----------

    def _write_mirror(self) -> None:
        """Atómický zápis aktívnych override do JSON (tmp + os.replace)."""
        rows = sorted(self._overrides.values(),
                      key=lambda r: (r.get("scope", ""), r.get("scope_key", "")))
        tmp = Path(str(self._mirror) + ".tmp")
        tmp.write_text(json.dumps({"at": time.time(), "overrides": rows}, ensure_ascii=False),
                       encoding="utf-8")
        os.replace(tmp, self._mirror)
        self._mirror_mtime = os.path.getmtime(self._mirror)

    def _load_mirror(self) -> None:
        if not os.path.exists(self._mirror):
            return
        try:
            data = json.loads(self._mirror.read_text(encoding="utf-8"))
            for r in data.get("overrides", []):
                self._overrides[(r["scope"], r["scope_key"])] = r
        except (json.JSONDecodeError, KeyError, TypeError, OSError) as e:
            self.health["warning"] = f"zrkadlo override nečitateľné: {e}"
        self._mirror_mtime = os.path.getmtime(self._mirror)

    def _db_overrides(self) -> dict[tuple, dict]:
        out: dict[tuple, dict] = {}
        if not self._conn:
            return out
        try:
            for r in self._conn.execute("SELECT * FROM override WHERE revoked_at IS NULL"):
                out[(r["scope"], r["scope_key"])] = dict(r)
        except sqlite3.Error:
            pass                            # ešte bez tabuľky override (v0 súbor)
        return out

    def active_overrides(self) -> dict[tuple, dict]:
        """Aktívne verdikty – platné aj v stateless režime (zo zrkadla)."""
        if not self._overrides:
            if self.health["stateless"]:
                self._load_mirror()
            else:
                self._overrides = self._db_overrides()
        return dict(self._overrides)

    def different_pairs(self) -> set[str]:
        """Kľúče párov s verdiktom `different` – „strata registra nikdy nestratí
        revízorovo NIE“ (plán 8.5)."""
        return {k for (scope, k), o in self.active_overrides().items()
                if scope == "pair" and o.get("verdict") == "different"}

    # ---------- audit ----------

    @staticmethod
    def _audit(c: sqlite3.Connection, subject: str, action: str, detail: str = "") -> None:
        c.execute("INSERT INTO audit(at, subject, action, detail) VALUES(?, ?, ?, ?)",
                  (time.time(), subject, action, detail[:400]))

    # ---------- krátke transakcie (použiteľné aj z iného procesu) ----------

    def _short_conn(self) -> sqlite3.Connection:
        c = _conn(self._file)
        self._tune(c)
        return c

    def _own_commit(self) -> None:
        self._dv_own += 1

    def _require_writable_panel(self) -> None:
        """Override a revízie sú jediné zápisy, ktoré musia fungovať aj bez
        registra – v stateless režime idú do JSON zrkadla (plán 8.5)."""
        if self._newer_schema:
            raise SchemaTooNew(f"register má novšiu schému – zápis zamietnutý (poznám v{len(_SCHEMA)})")

    def _require_writable(self) -> None:
        if self._newer_schema:
            raise SchemaTooNew(f"register má novšiu schému – zápis zamietnutý (poznám v{len(_SCHEMA)})")
        if self.health["stateless"]:
            raise RuntimeError("register nedostupný (stateless režim) – zápis možný len do zrkadla")

    def add_override(self, scope: str, scope_key: str, verdict: str,
                     author: str = "reviewer", reason: str = "") -> int | None:
        """Nový verdikt (vrstva 0): jedna krátka transakcia, audit, JSON zrkadlo."""
        if verdict not in ("same", "same_swapped", "different") or scope not in ("pair", "alias", "fixture"):
            raise ValueError(f"neplatný override {scope}/{verdict}")
        self._require_writable_panel()
        row = {"scope": scope, "scope_key": scope_key, "verdict": verdict,
               "author": author, "reason": reason, "created_at": time.time(), "revoked_at": None}
        if self.health["stateless"]:
            self._overrides[(scope, scope_key)] = row
            self._write_mirror()
            return None
        if not self._panel and (scope, scope_key) in self._overrides:
            return None                      # už aktívny, nič nemeníme
        c = self._short_conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            cur = c.execute("INSERT INTO override(scope, scope_key, verdict, author, reason, created_at) "
                            "VALUES(?, ?, ?, ?, ?, ?)",
                            (scope, scope_key, verdict, author, reason, row["created_at"]))
            oid = cur.lastrowid
            self._audit(c, f"override:{scope_key}", verdict, f"{author}: {reason}")
            c.execute("COMMIT")
        except sqlite3.IntegrityError:
            return None                      # medzitím zapísal iný proces – nič nemeníme
        finally:
            c.close()
        self._overrides[(scope, scope_key)] = row
        self._write_mirror()
        self._own_commit()
        return oid

    def revoke_override(self, scope: str, scope_key: str, author: str = "reviewer") -> bool:
        """Zrušenie verdiktu: riadok ostáva v histórii, doplní sa revoked_at."""
        self._require_writable_panel()
        if self.health["stateless"]:
            if not self._overrides:
                self._load_mirror()
            if (scope, scope_key) not in self._overrides:
                return False
            del self._overrides[(scope, scope_key)]
            self._write_mirror()
            return True
        c = self._short_conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            cur = c.execute("UPDATE override SET revoked_at = ? WHERE scope = ? AND scope_key = ? "
                            "AND revoked_at IS NULL", (time.time(), scope, scope_key))
            if not cur.rowcount:
                c.execute("COMMIT")
                return False
            self._audit(c, f"override:{scope_key}", "revoke", author)
            c.execute("COMMIT")
        finally:
            c.close()
        self._overrides.pop((scope, scope_key), None)
        self._write_mirror()
        self._own_commit()
        return True

    # ---------- overené scoped identity: zápisy (CLI / revízor) ----------

    def record_verified_binding(self, kind: str, bookmaker: str, source: str, sport: str,
                                native: str, canonical: str, *, provenance: str,
                                author: str, confidence: float = 1.0,
                                valid_until: float | None = None, lineage: dict | None = None,
                                replace: bool = False, revive: bool = False,
                                dry_run: bool = False) -> str:
        """Jedno explicitné overenie človeka (provenance + autor povinné, žiadne
        auto-promotion). Vráti akciu: inserted/updated/replaced/revived/unchanged
        (pri dry_run aj conflict/revoked). Existujúce overenie sa nikdy
        neprepíše ani nevzkriesi ticho: iný canonical vyžaduje replace,
        revokovaný riadok revive; obe sú výhradne samostatné kroky operátora.
        Odstránenie expirácie vyžaduje replace (inak vznikne večná platnosť)."""
        self._require_writable()
        return record_verified_binding(self._file, kind, bookmaker, source, sport, native,
                                       canonical, provenance=provenance, author=author,
                                       confidence=confidence, valid_until=valid_until,
                                       lineage=lineage, replace=replace, revive=revive,
                                       dry_run=dry_run)

    def import_verified_bindings(self, entries: list[dict], *, author: str,
                                 provenance: str | None = None,
                                 dry_run: bool = False) -> dict:
        """Dávkový bootstrap overených väzieb: prísny insert alebo presný no-op,
        jedna transakcia, nikdy neprepíše ani nevzkriesi. Deleguje na modulový
        import (read-only dry-run; žiadna migrácia ani obnova registra)."""
        return import_verified_bindings(self._file, entries, author=author,
                                        provenance=provenance, dry_run=dry_run)

    def revoke_verified_binding(self, kind: str, bookmaker: str, source: str, sport: str,
                                native: str, *, author: str, reason: str = "") -> bool:
        """Zruší platnosť viazania; riadok ostáva ako tombstone (audit v tej istej
        transakcii). Vráti False, ak aktívne viazanie neexistuje."""
        self._require_writable()
        return revoke_verified_binding(self._file, kind, bookmaker, source, sport, native,
                                       author=author, reason=reason)

    def note_identity_candidate(self, kind: str, bookmaker: str, source: str, sport: str,
                                native: str, canonical: str, evidence: dict | None = None) -> int:
        """Návrh na overenie (nikdy nie je promotion). Funguje aj pri MATCH_STORE=0;
        bez existujúceho registra/schémy vráti 0 a nič nevytvorí."""
        return note_candidate(self._file, kind=kind, bookmaker=bookmaker, source=source,
                              sport=sport, native=native, canonical=canonical, evidence=evidence)

    def identity_candidates(self) -> list[dict]:
        """Návrhy na manuálne posúdenie (read-only; CLI/panel)."""
        if not self._conn:
            return []
        try:
            return [dict(r) for r in self._conn.execute(
                "SELECT * FROM identity_candidate ORDER BY last_seen DESC")]
        except sqlite3.Error:
            return []                        # staršia schéma bez registra

    def open_review(self, pair_key: str, reasons: list[str] | None = None,
                    evidence: dict | None = None, opp: dict | None = None,
                    resolver: str = "resolver") -> int:
        """Otvorí revíziu páru; už otvorený pár frontu nezaplaví (partial unique)."""
        self._require_writable()
        if self.health["stateless"]:
            return 0
        c = self._short_conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            cur = c.execute("INSERT OR IGNORE INTO review_item(pair_key, reasons, evidence_json, "
                            "opp_json, opened_at, resolver) VALUES(?, ?, ?, ?, ?, ?)",
                            (pair_key, "|".join(reasons or []),
                             json.dumps(evidence or {}, ensure_ascii=False),
                             json.dumps(opp or {}, ensure_ascii=False),
                             time.time(), resolver))
            changed = bool(cur.rowcount)
            rid = cur.lastrowid or 0
            if changed:
                self._audit(c, f"review:{pair_key}", "open", "|".join(reasons or []))
            c.execute("COMMIT")
        finally:
            c.close()
        if changed:
            self._own_commit()
        return rid if changed else 0

    def resolve_review(self, review_id: int, status: str, resolver: str = "reviewer") -> bool:
        """Zatvorenie revízie (confirmed/rejected/expired/superseded)."""
        if status not in ("confirmed", "rejected", "expired", "superseded"):
            raise ValueError(f"neplatný status revízie: {status}")
        self._require_writable()
        if self.health["stateless"]:
            return False
        c = self._short_conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            cur = c.execute("UPDATE review_item SET status = ?, resolved_at = ?, resolver = ? "
                            "WHERE id = ? AND status = 'open'", (status, time.time(), resolver, review_id))
            if not cur.rowcount:
                c.execute("COMMIT")
                return False
            self._audit(c, f"review:{review_id}", status, resolver)
            c.execute("COMMIT")
        finally:
            c.close()
        self._own_commit()
        return True

    def expire_reviews(self, max_age_days: float = 30.0) -> int:
        """Otvorené revízie staršie než X dní sa uzavrú ako expired."""
        self._require_writable()
        if self.health["stateless"]:
            return 0
        c = self._short_conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            cur = c.execute("UPDATE review_item SET status = 'expired', resolved_at = ? "
                            "WHERE status = 'open' AND opened_at < ?",
                            (time.time(), time.time() - max_age_days * 86400))
            n = cur.rowcount
            if n:
                self._audit(c, "review", "expire", f"{n} revízií po {max_age_days} dňoch")
            c.execute("COMMIT")
        finally:
            c.close()
        return n

    # ---------- retencia ----------

    def retention(self, now: float | None = None) -> dict:
        """Plán 8.5 bod 4: linky/páry 14 dní po štarte, revízie/audit 180 dní.
        Entity a aliasy sa nemažú."""
        now = time.time() if now is None else now
        self.health["last_retention_ts"] = now
        if self.health["stateless"]:
            return {}
        link_max = now - self._link_days * 86400
        arch_max = now - self._archive_days * 86400
        c = self._short_conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            links = c.execute("DELETE FROM fixture_link WHERE start_ts IS NOT NULL AND start_ts < ?",
                              (link_max,)).rowcount
            pairs = c.execute("DELETE FROM pair_decision WHERE start_ts IS NOT NULL AND start_ts < ?",
                              (link_max,)).rowcount
            reviews = c.execute("DELETE FROM review_item WHERE COALESCE(resolved_at, opened_at) < ?",
                                (arch_max,)).rowcount
            audits = c.execute("DELETE FROM audit WHERE at < ?", (arch_max,)).rowcount
            self._audit(c, "store", "retention",
                        f"links={links} pairs={pairs} reviews={reviews} audits={audits}")
            c.execute("COMMIT")
        finally:
            c.close()
        for key, row in list(self._links.items()):        # pamäť drží rovnaký stav ako disk
            ts = row.get("start_ts")
            if ts is not None and ts < link_max:
                del self._links[key]
        for key, row in list(self._pairs.items()):
            ts = row.get("start_ts")
            if ts is not None and ts < link_max:
                del self._pairs[key]
        self._own_commit()
        return {"links": links, "pairs": pairs, "reviews": reviews, "audits": audits}

    # ---------- kanonické ID (plán 8.5 / WP1.7) ----------

    def split_canonical(self, canonical_id: str, winners: list[tuple], losers: list[tuple]) -> str:
        """Rozdelenie skupiny: väčšia časť si ponechá ID, menšia dostane nové;
        zmena sa audituje. winners/losers: (stávkovka, zápas, fáza)."""
        new_id = canonical_event_id([f"{b}:{f}" for b, f, _ in losers])
        if not self.health["stateless"] and not self._newer_schema:
            c = self._short_conn()
            try:
                c.execute("BEGIN IMMEDIATE")
                for b, f, phase in winners:
                    c.execute("UPDATE fixture_link SET canonical_event_id = ? "
                              "WHERE bookmaker = ? AND fixture_id = ? AND phase = ?",
                              (canonical_id, b, f, phase))
                for b, f, phase in losers:
                    c.execute("UPDATE fixture_link SET canonical_event_id = ? "
                              "WHERE bookmaker = ? AND fixture_id = ? AND phase = ?",
                              (new_id, b, f, phase))
                self._audit(c, f"canonical:{canonical_id}", "split",
                            f"ostáva {len(winners)}, nové {new_id} pre {len(losers)}")
                c.execute("COMMIT")
            finally:
                c.close()
            self._own_commit()
        for b, f, phase in winners + losers:
            row = self._links.get((b, f, phase))
            if row:
                row["canonical_event_id"] = canonical_id if (b, f, phase) in winners else new_id
        return new_id

    # ---------- cudzie zápisy (panel / Telegram z iného procesu) ----------

    def changed_externally(self) -> bool:
        """Zistí zápis iného procesu: PRAGMA data_version (v stateless režime
        mtime zrkadla). Vlastné commity sa odpočítajú; pri cudzej zmene sa
        override prečítajú znova do pamäti."""
        if self.health["stateless"] or not self._conn:
            m = os.path.getmtime(self._mirror) if os.path.exists(self._mirror) else None
            if m == self._mirror_mtime:
                return False
            self._mirror_mtime = m
            self._overrides.clear()
            self._load_mirror()
            return True
        own = self._dv_own
        self._dv_own = 0
        dv = self._conn.execute("PRAGMA data_version").fetchone()[0]
        if self._dv is None:
            self._dv = dv
            return False
        external = dv - self._dv > own
        self._dv = dv
        if external:
            self._overrides = self._db_overrides()
            self.load_aliases()      # cudzí zásah môže zrušiť/pridať alias (WP2.B3)
        return external

    # ---------- stav a ukončenie ----------

    def status(self) -> dict:
        """Zdravie registra pre diagnostics (state.json / panel)."""
        out = dict(self.health)
        out.update({"file": str(self._file), "links": len(self._links), "pairs": len(self._pairs),
                    "aliases": len(self._aliases), "corrob_pairs": len(self._corrob),
                    "comp_links": len(self._comp_links), "rule_version": self.rule_version,
                    "recovery_required": recovery_blocked(self._file)})
        return out

    def close(self) -> None:
        if self._writer is not None:
            self._q.put(None)
            self._writer.join(timeout=5)
            self._writer = None
        for c in (self._writer_conn, self._conn):
            if c is not None:
                try:
                    c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.Error:
                    pass
                try:
                    c.close()
                except sqlite3.Error:
                    pass
        self._writer_conn = None
        self._close_main()

    # ---------- revízie: čítanie (panel) ----------

    def open_reviews(self) -> list[dict]:
        """Otvorené revízie (panel): id, pár, dôvody, dôkazy, snapshot príležitosti."""
        if self.health["stateless"] or not self._conn:
            return []
        try:
            rows = self._conn.execute(
                "SELECT i.id, i.pair_key, i.reasons, i.evidence_json, i.opp_json, i.opened_at, "
                "i.resolver FROM review_item i WHERE i.status='open' ORDER BY i.opened_at").fetchall()
        except sqlite3.Error:
            return []
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["evidence"] = json.loads(d.pop("evidence_json") or "{}")
            except json.JSONDecodeError:
                d["evidence"] = {}
            try:
                d["opp"] = json.loads(d.pop("opp_json") or "{}")
            except json.JSONDecodeError:
                d["opp"] = {}
            out.append(d)
        return out

    def review_history(self, limit: int = 100) -> list[dict]:
        """Vyriešené revízie + kdo ich vyriešil (panel: história s možnosťou zrušiť verdikt)."""
        if self.health["stateless"] or not self._conn:
            return []
        try:
            rows = self._conn.execute(
                "SELECT i.id, i.pair_key, i.reasons, i.status, i.opened_at, i.resolved_at, i.resolver, "
                "o.id AS override_id, o.verdict AS override_verdict, o.author AS override_author, "
                "o.revoked_at AS override_revoked_at "
                "FROM review_item i LEFT JOIN override o ON o.scope='pair' AND o.scope_key=i.pair_key "
                "AND o.created_at=(SELECT MAX(o2.created_at) FROM override o2 WHERE o2.scope='pair' "
                "AND o2.scope_key=i.pair_key) "
                "WHERE i.status!='open' ORDER BY COALESCE(i.resolved_at, i.opened_at) DESC LIMIT ?",
                (max(1, int(limit)),)).fetchall()
        except sqlite3.Error:
            return []
        return [dict(r) for r in rows]

    def review_by_id(self, rid: int) -> dict | None:
        """Jedna revízia podľa id (Telegram callback: pár, status)."""
        if self.health["stateless"] or not self._conn:
            return None
        try:
            r = self._conn.execute("SELECT id, pair_key, status, reasons, opened_at, resolved_at, "
                                    "resolver FROM review_item WHERE id = ?", (rid,)).fetchone()
        except sqlite3.Error:
            return None
        return dict(r) if r else None

    def expire_stale_reviews(self, events=None, live: bool = False) -> int:
        """Plán 8.8: otvorená revízia sa uzavrie (expired), keď jej zápas začal (prematch)
        alebo už v LIVE feede nie je (skončil). Expired riadky ostanú audítované.
        `events` = zápasy aktuálneho skenu (ak člen v ňom chýba, zápas už bežal/skončil)."""
        if self.health["stateless"] or not self._conn:
            return 0
        now = time.time()
        current = {e.id for e in (events or [])}
        expired = 0
        c = self._short_conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            rows = c.execute("SELECT i.id, i.pair_key, i.evidence_json FROM review_item i "
                             "WHERE i.status='open'").fetchall()
            for r in rows:
                members = r["pair_key"].split("|")
                try:
                    evid = json.loads(r["evidence_json"] or "{}")
                except json.JSONDecodeError:
                    evid = {}
                starts = [s.get("start") for s in (evid.get("sources") or {}).values()
                          if isinstance(s, dict) and s.get("start")]
                start = _parse_iso(starts[0]) if starts else None
                gone = [m for m in members if m not in current]
                # prematch: začiatok prešiel -> expired; LIVE: člen z feedu zmizol (skončil)
                if (not live and start is not None and start <= now) or (live and gone):
                    c.execute("UPDATE review_item SET status='expired', resolved_at=? "
                              "WHERE id=? AND status='open'", (now, r["id"]))
                    self._audit(c, f"review:{r['id']}", "expire",
                                "zápas začal" if not live else "zápas skončil (člen zmizol)")
                    expired += 1
            c.execute("COMMIT")
        finally:
            c.close()
        if expired:
            self._own_commit()
        return expired


    def review_by_pair(self, pair_key: str) -> dict | None:
        """Otvorená revízia páru (tlačidlá neistého tipu hľadajú ju podľa páru)."""
        if self.health["stateless"] or not self._conn:
            return None
        try:
            r = self._conn.execute("SELECT id, pair_key, status FROM review_item "
                                   "WHERE pair_key = ? AND status='open'", (pair_key,)).fetchone()
        except sqlite3.Error:
            return None
        return dict(r) if r else None


def _parse_iso(s) -> float | None:
    """ISO čas z dôkazov revízie -> unix (start sa zapisuje ako isoformat())."""
    if not s:
        return None
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(s)).timestamp()
    except (ValueError, TypeError):
        return None
