"""Perzistentný štrukturálny manifest Tipsportu: pasívna hints-only pamäť detailne dosvedčených trhov.

Prečo existuje: po reštarte brány trvá návrat detailnej štruktúry hodiny a plánovač zberača
nepozná, ktoré zápasy mali predtým štrukturálne použiteľné trhy. Manifest je výlučne
**scheduling a diagnostický** zdroj: nikdy nevstupuje do emisie, klasifikácie, cien,
pečiatok, rolí, periód ani dostupnosti trhov. Pohľadové bunky nedokážu pozitívne dosvedčiť
detail-level sémantiku (eventStatId/periódu/vyhodnotenie) – preto sa z manifestu NIČ
neinjektne do exportovaných trhov a žiadny trh sa jeho zásluhou neklasifikuje. Štrukturálne
nerozoznateľná zmena skrytej sémantiky (rovnaké ID, iné vyhodnotenie) sa nedá detegovať –
jediná obrana je pretrvávajúca detail revalidácia, ktorú manifest nikdy nenahrádza ani
neodberá z fronty `wanted`.

Čo sa učí: len trhy z detailu prijatého za behu, ktoré prešli tou istou štrukturálnou
splnenosťou ako plánovacie `rows` (zdieľaný `bridge_rows`, OPEN, min_multiple ≤ 1,
kvalifikované výbery s rolou). Záznam je minimálny: usporiadaná identita zápasu (poradie
home/away z `nameFull` + `competition_id` + `super_sport_id`), watermark detailu a per-trh
len `(eventId, natívny skupinový kód, witness, zloženie oppId)`. Žiadne ceny, pečiatky,
per-opp labely, per-view formy ani dostupnosť – nič, čo by mohlo byť zneužité ako dôkaz
sémantiky alebo čerstvosti.

Stráže (platia aj v rámci jedného behu procesu):
  * oneskorený dôkaz (order-key ≤ witness záznamu) nevaliduje ani neprotirečí – replikovaný
    starý upload nesmie manifest zmeniť;
  * čerstvá bunka, ktorá protirečí zloženiu (oppId zaznamenané pod iným eventId, alebo
    neznáme oppId pod zaznamenaným eventId – zloženie sa zmenilo mimo detailu), záznam trhu
    okamžite tombstonuje – trvalo, kým detail trh nenaučí znova;
  * učenie zo staršieho detailu (witness ≤ watermark záznamu) sa odmietne – nesmie regresovať
    identitu, zloženie ani tombstony;
  * zmena usporiadanej identity zápasu záznamy zápasu zahodí (matchId recycling);
  * úplný detail, z ktorého trh vypadol, ho v manifeste tombstonuje (zrkadlí in-memory
    tombstony v `_replace_structure`).

Perzistencia: jeden súbor per stránka, atómový prepis (tmp+rename+fsync), ohraničený počtom
zápasov aj bajtov so single-pass eviction (najstarší detail_witness odchádza prvý), throttle
zápisov. Verzia súboru je viazaná na schému, verziu klasifikátora a generáciu brány:
re-enable (nová generácia) nikdy neoživí diskový stav, reštart procesu s rovnakou generáciou
áno. Konštruktor nikdy nezapisuje; súbor väčší než limit, poškodený alebo nečitateľný
znamená prázdny manifest a zber beží ďalej; zlyhanie zápisu vypne len zápis, nie pamäť ani
zber. Prvé nasadenie nemá žiadny súbor: plánovanie beží presne ako bez manifestu (mk=0) a
záznamy sa naplnia z bežných detailov počas prvej detailnej vlny – žiadne seedovanie.
"""
from __future__ import annotations

import json
import math
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping

from . import mapping

SCHEMA = "tipsport-structure/1"
# Verzia je viazaná na klasifikačné pravidlá: každá zmena RULES/LINED/WINNER_SEGMENTS/NAMED
# alebo splnenosťového filtra musí bumpnúť toto číslo, inak sa staré záznamy nesmú načítať.
CLASSIFIER_VERSION = 1

MAX_FIXTURES = 1200
MAX_FILE_BYTES = 1 << 20          # 1 MiB; reprezentatívnych 855 zápasov / 3369 trhov ≈ 450 kB
WRITE_THROTTLE_SEC = 30.0
MAX_ID_DIGITS = 20

# Záznam zápasu v pamäti/súbore:
#   {"identity": {"home","away","competition_id","super_sport_id"},
#    "detail_witness": float,          watermark: kľúč posledného detailu, ktorý záznam učil
#    "markets": {"<eventId>": {"w": witness, "g": eventStatId|table_id, "opps": [oppId,...]}},
#    "tombstones": {"<eventId>": order-key tombstonu}}
# plus len v pamäti: "index": {opp_id: event_id} – invertovaný index zloženia (O(1) stráž).


def _i(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 < value else None


def _s(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _f(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        out = float(value)
    except OverflowError:
        return None
    return out if math.isfinite(out) and out > 0 else None


def _id_key(value: object) -> int | None:
    """Kľúč zo súboru: krátky číselný reťazec -> int; inak None (žiadne nekonečné ID)."""
    if not isinstance(value, str) or not value.isascii() or not value.isdigit() or len(value) > MAX_ID_DIGITS:
        return None
    return int(value)


def identity_of(meta: Mapping[str, Any]) -> dict | None:
    """Usporiadaná identita zápasu z čerstvej meta hlavičky (detail aj ponuka ju nesú rovnako);
    neúplná identita je None – manifest sa nesmie použiť ani zahodiť na jej základe."""
    home, away = mapping._teams(meta.get("name"))
    if not home or not away:
        return None
    competition_id, super_sport_id = _i(meta.get("competition_id")), _i(meta.get("super_sport_id"))
    if competition_id is None or super_sport_id is None:
        return None
    return {"home": home, "away": away, "competition_id": competition_id,
            "super_sport_id": super_sport_id}


def _valid_identity(raw: object) -> dict | None:
    if not isinstance(raw, Mapping):
        return None
    home, away = _s(raw.get("home")), _s(raw.get("away"))
    if not home or not away or len(home) > 200 or len(away) > 200:
        return None
    competition_id, super_sport_id = _i(raw.get("competition_id")), _i(raw.get("super_sport_id"))
    if competition_id is None or super_sport_id is None:
        return None
    return {"home": home, "away": away, "competition_id": competition_id,
            "super_sport_id": super_sport_id}


def _valid_entry(raw: object) -> dict | None:
    """Prísna validácia záznamu trhu z disku; čokoľvek nepodložené = záznam neexistuje."""
    if not isinstance(raw, Mapping):
        return None
    witness, group = _f(raw.get("w")), _s(raw.get("g"))
    raw_opps = raw.get("opps")
    if witness is None or not group or len(group) > 120 or not isinstance(raw_opps, list) \
            or not raw_opps or len(raw_opps) > 64:
        return None
    opps: list[int] = []
    for value in raw_opps:
        opp_id = _i(value)
        if opp_id is None:
            return None
        opps.append(opp_id)
    if len(set(opps)) != len(opps):
        return None
    return {"w": witness, "g": group, "opps": opps}


def _build_index(record: dict) -> dict[int, int]:
    out: dict[int, int] = {}
    for event_id, entry in record["markets"].items():
        for opp_id in entry["opps"]:
            out[opp_id] = event_id
    return out


def _duplicate_index_conflicts(markets: dict[int, dict]) -> bool:
    """Konzistencia disku: ak by dva trhy tvrdili to isté oppId, záznam je nespoľahlivý."""
    seen: dict[int, int] = {}
    for event_id, entry in markets.items():
        for opp_id in entry["opps"]:
            if opp_id in seen and seen[opp_id] != event_id:
                return True
            seen[opp_id] = event_id
    return False


class StructureManifest:
    """Ohraničená, verzovaná, generačne oplotená hints-only pamäť štruktúr; emisie sa nedotýka."""

    def __init__(self, state_dir: str | Path | None, generation: int | None) -> None:
        self.generation = generation
        self.fixtures: dict[str, dict] = {}
        self.dirty = False
        self.write_enabled = True
        self.load_error: str | None = None
        self.evicted = 0
        self._last_write = 0.0
        self.path: Path | None = None
        if state_dir is None or generation is None:
            return                                    # in-memory len; brána bez opt-in nič neotvorí
        self.path = Path(state_dir) / "tipsport-structure.json"
        try:
            size = self.path.stat().st_size           # limit pred čítaním: bombu nikdy nenačítame
            if size > MAX_FILE_BYTES:
                self.load_error = f"file_too_large:{size}"
                return
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError, RecursionError) as exc:
            self.load_error = f"{type(exc).__name__}: {exc}"
            return
        if (not isinstance(raw, Mapping) or raw.get("schema") != SCHEMA
                or raw.get("classifier_version") != CLASSIFIER_VERSION
                or raw.get("generation") != generation):
            return                                    # iná epoch/verzia: nikdy neoživovať z disku
        raw_fixtures = raw.get("fixtures")
        if not isinstance(raw_fixtures, Mapping) or len(raw_fixtures) > MAX_FIXTURES * 2:
            return
        fixtures: dict[str, dict] = {}
        for eid, fraw in raw_fixtures.items():
            if not isinstance(eid, str) or _id_key(eid) is None or not isinstance(fraw, Mapping):
                continue
            identity = _valid_identity(fraw.get("identity"))
            detail_witness = _f(fraw.get("detail_witness"))
            raw_markets = fraw.get("markets")
            if identity is None or detail_witness is None or not isinstance(raw_markets, Mapping) \
                    or len(raw_markets) > 512:
                continue
            markets: dict[int, dict] = {}
            for ekey, eraw in raw_markets.items():
                event_id = _id_key(ekey)
                entry = _valid_entry(eraw)
                if event_id is not None and entry is not None:
                    markets[event_id] = entry
            tombstones: dict[int, float] = {}
            raw_stones = fraw.get("tombstones")
            if isinstance(raw_stones, Mapping):
                for skey, sval in raw_stones.items():
                    event_id, key = _id_key(skey), _f(sval)
                    if event_id is not None and key is not None:
                        tombstones[event_id] = key
            if not markets and not tombstones:
                continue
            if _duplicate_index_conflicts(markets):
                continue                              # nekonzistentné zloženie z disku = žiadny záznam
            record = {"identity": identity, "detail_witness": detail_witness,
                      "markets": markets, "tombstones": tombstones}
            record["index"] = _build_index(record)
            fixtures[eid] = record
        self.fixtures = fixtures
        self._evict_count()

    # ------------------------------------------------------------------ základné otázky
    def _record(self, eid: str) -> dict | None:
        return self.fixtures.get(str(eid))

    def identity_status(self, eid: str, meta: Mapping[str, Any]) -> str:
        """`ok` / `unknown` / `mismatch` voči uloženej usporiadanej identite; bez záznamu `none`."""
        record = self._record(eid)
        if record is None:
            return "none"
        current = identity_of(meta)
        if current is None:
            return "unknown"
        return "ok" if current == record["identity"] else "mismatch"

    def drop_fixture(self, eid: str) -> None:
        if self.fixtures.pop(str(eid), None) is not None:
            self.dirty = True

    # ------------------------------------------------------------------ stráž buniek
    def note_cell(self, eid: str, cell: Mapping[str, Any], key: float) -> str | None:
        """Štrukturálna stráž pohľadovej bunky; None = bez akcie, inak výsledok.

        Len identita zloženia (oppId ↔ eventId): žiadne labely ani type – tie manifest
        neukladá, preto ich nemôže ani porovnávať. Oneskorený dôkaz (key ≤ witness) je
        ignorovaný v oboch smeroch. Protirečenie tombstone celý záznam trhu."""
        eid = str(eid)
        record = self.fixtures.get(eid)
        if record is None:
            return None
        opp_id, event_id = _i(cell.get("opp_id")), _i(cell.get("event_id"))
        if opp_id is None or event_id is None:
            return None
        cached_event = record["index"].get(opp_id)
        if cached_event is not None and cached_event != event_id:
            entry = record["markets"][cached_event]
            if key <= entry["w"]:
                return None                            # oneskorený presun – ignorovaný
            # Presun oppId pod iný eventId protirečí zloženiu OBIDOCH trhov: pôvodnému
            # (bunka odišla) aj cieľovému (bunka v jeho zložení nikdy nebola).
            self._tombstone(eid, record, cached_event, key)
            record = self.fixtures.get(eid)            # tombstone mohol záznam zahodiť
            if record is None:
                return "tombstone"
            target = record["markets"].get(event_id)
            if target is not None and key > target["w"] and opp_id not in target["opps"]:
                self._tombstone(eid, record, event_id, key)
            return "tombstone"
        entry = record["markets"].get(event_id)
        if entry is None or key <= entry["w"]:
            return None                                # oneskorený dôkaz – ignorovaný v oboch smeroch
        if opp_id not in entry["opps"]:
            # Neznáme oppId pod zaznamenaným eventId: zloženie sa zmenilo mimo detailu.
            self._tombstone(eid, record, event_id, key)
            return "tombstone"
        return "consistent"

    def _tombstone(self, eid: str, record: dict, event_id: int, key: float) -> None:
        entry = record["markets"].pop(event_id, None)
        if entry is not None:
            record["tombstones"][event_id] = max(float(key), entry["w"])
            for opp_id in entry["opps"]:
                record["index"].pop(opp_id, None)
            self.dirty = True
            if not record["markets"]:
                # Prázdny záznam nič neplánuje – tombstony bez trhov nemajú význam; záznam
                # zmizne, kým ho detail nenaučí znova (žiadna negatívna znalosť).
                self.fixtures.pop(str(eid), None)

    # ------------------------------------------------------------------ učenie z detailu
    def learn(self, eid: str, meta: Mapping[str, Any], structure: Mapping[int, Mapping[str, Any]],
              fresh_opps: Mapping[int, list[int]], rows_by_event: Mapping[int, bool],
              witness: float, complete: bool) -> int:
        """Zapíše trhy dosvedčené detailom s platnou splnenosťou; vráti počet naučených trhov.

        `fresh_opps` = zloženie z čerstvého detailu pred union-merge so staršími bunkami;
        `rows_by_event` = eventId -> prešiel tou istou štrukturálnou splnenosťou ako rows.
        Starší detail (witness ≤ watermark) sa odmietne – nesmie regresovať záznam.
        Pri kompletnom detaile sa záznamy nedosvedčené novou štruktúrou tombstonujú.
        Negatívna znalosť sa nezapisuje: zápas bez použiteľných trhov nemá záznam vôbec,
        takže ho nič natrvalo netlačí v poradí nadol."""
        identity = identity_of(meta)
        if identity is None:
            return 0                                   # neúplná identita – učiť sa nesmie
        eid = str(eid)
        record = self.fixtures.get(eid)
        if record is not None and witness <= record["detail_witness"]:
            return 0                                   # starší/rovný detail nikdy neregresuje záznam
        if record is None:
            record = {"identity": identity, "detail_witness": float(witness), "markets": {},
                      "tombstones": {}, "index": {}}
            self.fixtures[eid] = record
        elif record["identity"] != identity:
            # Detail s inou usporiadanou identitou: staré záznamy patria inému zápasu.
            record["markets"], record["tombstones"], record["index"] = {}, {}, {}
            record["identity"] = identity
        learned = 0
        seen: set[int] = set()
        for event_id, opps in fresh_opps.items():
            entry_structure = structure.get(event_id)
            if entry_structure is None or not rows_by_event.get(event_id) or not opps:
                continue                               # len podporované detailné štruktúry
            group = _s(entry_structure.get("event_stat_id")) or _s(entry_structure.get("event_group_id"))
            if not group:
                continue                               # neúplný natívny dôkaz – nedomýšľa sa
            composition = sorted(int(opp) for opp in dict.fromkeys(opps))
            old = record["markets"].get(event_id)
            if old is not None and old["opps"] != composition:
                for opp_id in old["opps"]:
                    if record["index"].get(opp_id) == event_id:
                        del record["index"][opp_id]
            record["markets"][event_id] = {"w": float(witness), "g": group, "opps": composition}
            for opp_id in composition:
                record["index"][opp_id] = event_id
            record["tombstones"].pop(event_id, None)
            seen.add(event_id)
            learned += 1
        if complete:
            for event_id in list(record["markets"]):
                if event_id not in seen:
                    self._tombstone(eid, record, event_id, witness)
        record = self.fixtures.get(eid)                # tombstoning mohol prázdny záznam zahodiť
        if record is not None:
            record["detail_witness"] = max(float(witness), record["detail_witness"])
            if not record["markets"]:
                self.fixtures.pop(eid, None)           # žiadna negatívna znalosť na disku
        self.dirty = True
        return learned

    # ------------------------------------------------------------------ plánovacie počty
    def missing_keys(self, eid: str, meta: Mapping[str, Any] | None, detail_key: float | None) -> int:
        """`mk`: živé záznamy, ktorých witness je prísne novší ako posledný detail prečítaný
        v tomto procese. Anti-loop: prvé detailne prečítanie (bez ohľadu na výsledok) má kľúč
        novší než witness -> záznam vypadne, plánovač sa nemôže zacykliť."""
        record = self._record(eid)
        if record is None or not record["markets"]:
            return 0
        if meta is not None and self.identity_status(eid, meta) != "ok":
            return 0
        base = detail_key if detail_key is not None else 0.0
        return sum(1 for entry in record["markets"].values() if entry["w"] > base)

    def fixture_stats(self, eid: str, meta: Mapping[str, Any] | None, detail_key: float | None) -> dict:
        record = self._record(eid)
        if record is None:
            return {}
        identity = self.identity_status(eid, meta) if meta is not None else "unknown"
        base = detail_key if detail_key is not None else 0.0
        usable = sum(1 for entry in record["markets"].values() if entry["w"] > base) \
            if identity == "ok" else 0
        return {"usable": usable, "recorded": len(record["markets"]),
                "tombstoned": len(record["tombstones"]), "identity": identity,
                "detail_since_restart": detail_key is not None}

    # ------------------------------------------------------------------ perzistencia
    def _evict_count(self) -> None:
        """Ohraničenie počtu: najviac MAX_FIXTURES zápasov, najstarší watermark odchádza prvý.
        Žiadna serializácia – len prepočet kľúčov."""
        while len(self.fixtures) > MAX_FIXTURES:
            oldest = min(self.fixtures, key=lambda key: self.fixtures[key]["detail_witness"])
            del self.fixtures[oldest]
            self.evicted += 1
            self.dirty = True

    def _serialize(self) -> bytes:
        fixtures = {}
        for eid, record in self.fixtures.items():
            markets = {str(event_id): {"w": round(entry["w"], 3), "g": entry["g"], "opps": entry["opps"]}
                       for event_id, entry in sorted(record["markets"].items())}
            fixtures[eid] = {"identity": record["identity"],
                             "detail_witness": round(record["detail_witness"], 3),
                             "markets": markets,
                             "tombstones": {str(k): round(v, 3)
                                            for k, v in sorted(record["tombstones"].items())}}
        payload = {"schema": SCHEMA, "classifier_version": CLASSIFIER_VERSION,
                   "generation": self.generation, "written_at": time.time(), "fixtures": fixtures}
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    def flush(self, *, force: bool = False, now: float | None = None) -> bool:
        """Ohraničený atómový zápis; True = zapísané. Najviac dve serializácie na flush
        (žiadna kvadratická eviction); zlyhanie vypne len zápis, nie zber."""
        if self.path is None or not self.write_enabled or not self.dirty:
            return False
        at = time.time() if now is None else now
        if not force:
            if at < self._last_write + WRITE_THROTTLE_SEC:
                return False                       # throttle trvá
        # shortcut: reštart procesu stratí tombstony/náuky z posledných ≤30 s – sú to len
        # plánovacie hinty, ich strata stojí nanajvýš zbytočný detail; upgrade: per-entry atómy.
        self._evict_count()
        try:
            data = self._serialize()
            if len(data) > MAX_FILE_BYTES and self.fixtures:
                # Single-pass eviction: odhad bajtov na zápas z jednej serializácie, zahodí sa
                # naraz toľko najstarších, koľko treba; druhá serializácia je posledná.
                per_fixture = max(1, len(data) // max(1, len(self.fixtures)))
                overflow = len(data) - MAX_FILE_BYTES
                drop_count = min(len(self.fixtures) - 1, overflow // per_fixture + 2)
                for victim in sorted(self.fixtures,
                                     key=lambda key: self.fixtures[key]["detail_witness"])[:drop_count]:
                    del self.fixtures[victim]
                    self.evicted += 1
                data = self._serialize()
            if len(data) > MAX_FILE_BYTES:
                self.write_enabled = False             # ani prázdny záznam sa nezmestí – chyba formátu
                return False
            fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".tipsport-structure-")
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, self.path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        except OSError:
            self.write_enabled = False                 # disk je mŕtvy, zber nie
            return False
        self._last_write = at
        self.dirty = False
        return True

    def stats(self) -> dict:
        return {"fixtures": len(self.fixtures),
                "markets": sum(len(r["markets"]) for r in self.fixtures.values()),
                "tombstones": sum(len(r["tombstones"]) for r in self.fixtures.values()),
                "evicted": self.evicted, "dirty": self.dirty,
                "write_enabled": self.write_enabled, "persistent": self.path is not None,
                "load_error": self.load_error}
