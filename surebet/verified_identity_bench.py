"""Benchmark overenej identity: matica scenárov v izolovaných procesoch, base vs candidate.

Každý scenár beží v samostatnom procese; wall/CPU sú merané len pre dané operácie
a `peak_rss_mb` je maximum procesu (vrátane setupu), takže procesné HWM neobsahuje
iné scenáre. Setup (register, kurzy, export, snímka registra) je meraný po krokoch
a do wall času operácií nevstupuje.

Scenáre: cold, warm, partial_odds, new_event, metadata, registry,
source_removal_reappearance, publication, cache_invalidation.
Workloady:
  synthetic  – 100 kníh × 200 zápasov (60 000 kurzov), umelý demonštračný register;
  incident   – 4 natívne zápasy incidentu 28. 11. 2026, umelý demonštračný register,
               historický vstup (zápasy už začali), preto bez brány;
  production – skutočné PREMATCH snímky z `--production DIR` (predvolene
               /tmp/identity-production-evidence/raw), prázdny inicializovaný register,
               žiadne umelé väzby a žiadne zmeny kurzov/poradia.

Register pri synthetic/incident je umelý (provenance "bench synthetic demonstration"),
pretože vstup nemá skutočné overené väzby; neznamená, že produkcia potrebuje
predplnené zápasy. Production beží s prázdnym registrom: brána abstinuje (očakávané
pokrytie 0), meria sa cena odvodenia dôkazov a export na reálnej hustote.

Spustenie:
    python -m surebet.verified_identity_bench
    python -m surebet.verified_identity_bench --archive DIR   # ten istý driver, kód z DIR
    python -m surebet.verified_identity_bench --production DIR --json out.json
    python -m surebet.verified_identity_bench --list

`--archive DIR` je pre exportovaný balík (napr. `git archive HEAD | tar -x -C DIR`);
nič sa nekopíruje a `surebet` sa importuje z DIR. API musí byť kompatibilné
(resolve_verified, classify_opportunities, validate_current, evidence_snapshot,
bridge.export, OddsStore.apply, MatchStore.record_verified_binding/revoke_verified_binding).

Nespúšťa sa v `python -m surebet.tests`.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import platform
import resource
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path

DRIVER = Path(__file__).resolve()
ROOT = DRIVER.parents[1]

ALL_SCENARIOS = ("cold", "warm", "full", "legacy", "partial_odds", "new_event", "metadata",
                 "registry", "source_removal_reappearance", "publication",
                 "cache_invalidation")
WORKLOADS = {"synthetic": ALL_SCENARIOS,
             "incident": ("cold", "warm", "registry", "source_removal_reappearance"),
             "production": ("cold", "warm")}
# validate_current číta skutočný čas: historické a prázdnym registrom pokryté vstupy
# nemajú čerstvé overené tipy, preto sa na nich brána nemeria.
GATED = {"synthetic": True, "incident": False, "production": False}

SOURCE = "prematch"
EPOCH = "bench"
BOOKS = tuple(f"Bench{i:03d}" for i in range(100))
EVENTS = 200
PAIRS = tuple((f"Alpha Team {i}", f"Beta Team {i}") for i in range(10))
INCIDENT = Path("fixtures") / "verified_identity" / "incident_20261128_replay.json"
PROVENANCE = "bench synthetic demonstration"

_MODS: dict = {}
_COUNTING = False
_COUNTS: dict[str, int] = {}


def _bump(name: str) -> None:
    _COUNTS[name] = _COUNTS.get(name, 0) + 1


def _rss_mb() -> float:
    # macOS: ru_maxrss v bajtoch, Linux v KiB
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(value / (1024 * 1024 if value > 10**7 else 1024), 1)


def _timed(label: str, fn):
    _COUNTS.clear()
    w0, c0 = time.perf_counter(), time.process_time()
    result = fn()
    row = {"op": label, "wall_s": round(time.perf_counter() - w0, 4),
           "cpu_s": round(time.process_time() - c0, 4)}
    if _COUNTING:
        row["work"] = dict(sorted(_COUNTS.items()))
    return result, row


def _load(archive: str | None) -> dict:
    """Importuje `surebet` z archívu (base) alebo z tohto repozitára (candidate)."""
    root = Path(archive).resolve() if archive else ROOT
    sys.path.insert(0, str(root))
    for name in [m for m in sys.modules if m == "surebet" or m.startswith("surebet.")]:
        del sys.modules[name]             # presne jeden balík `surebet`, žiadne miešanie
    import importlib
    names = {"arbitrage": "arbitrage", "bridge": "ingestion.bridge",
             "contract": "ingestion.contract", "identity": "identity",
             "incremental": "incremental", "incremental_match": "incremental_match",
             "matcher": "matcher", "match_store": "match_store",
             "publication": "publication", "store": "ingestion.store"}
    return {key: importlib.import_module("surebet." + name) for key, name in names.items()}


def _install_counters() -> None:
    """Počíta prácu volaní (nie čas); obaly existujú iba v counts passe."""
    global _COUNTING
    def wrap(holder, name):
        original = getattr(holder, name, None)
        if original is None:
            return
        def counted(*a, **k):
            _bump(name)
            return original(*a, **k)
        setattr(holder, name, counted)

    wrap(_MODS["identity"], "fixture_evidence")
    wrap(_MODS["bridge"], "native_event")
    for name in ("current_cohort", "verify_event_group", "cohort_compatible", "_verified_candidates"):
        wrap(_MODS["matcher"], name)
    wrap(_MODS["publication"], "validate")
    for name in ("identity_candidates", "authoritative_fixture"):
        wrap(_MODS["store"].OddsStore, name)
    wrap(_MODS["match_store"], "evidence_snapshot")
    _COUNTING = True


# ------------------------------------------------------------------ korpusy

class Corpus:
    def __init__(self, odds, store, registry, books, sources, snap, now, fixtures, bindings,
                 meta, gated, expect=None):
        self.odds, self.store, self.registry = odds, store, registry
        self.books, self.sources, self.snap, self.now = books, sources, snap, now
        self.fixtures, self.bindings = fixtures, bindings
        self.meta, self.gated, self.expect = meta, gated, expect

    def match(self, memo=None):
        return _MODS["matcher"].resolve_verified(self.sources, evidence=self.snap, memo=memo)

    def classify(self, groups, arb=None):
        res = _MODS["arbitrage"].classify_opportunities(
            groups, min_profit=0.5, max_age_sec=600, now=self.now, engine=arb)
        return res.confirmed + res.provisional

    def gate(self, tips):
        return sum(_MODS["publication"].validate_current((sb,), self.snap, 600, self.odds)
                   for sb in tips)

    def reexport(self, books):
        position = {book: i for i, book in enumerate(self.books)}
        for book in books:
            self.sources[position[book]] = _MODS["bridge"].export(
                self.odds, book, False, self.now)[0]
        return sum(len(self.sources[position[book]]) for book in books)


def _health(ttl=600):
    return _MODS["contract"].Health(True, "connected", ttl=ttl)


def _snapshot(book, seq, now, fixtures):
    contract = _MODS["contract"]
    return contract.Batch(book, SOURCE, EPOCH, seq, contract.SNAPSHOT, now, _health(),
                          fixtures=tuple(fixtures))


def _delta(book, seq, now, fixtures):
    contract = _MODS["contract"]
    return contract.Batch(book, SOURCE, EPOCH, seq, contract.DELTA, now, _health(),
                          after=seq - 1, fixtures=tuple(fixtures))


def _synthetic_book(n: int, now: float):
    contract = _MODS["contract"]
    sem = contract.Semantics(contract.WINNER, 3, scope=contract.REGULATION)
    fixtures = []
    for i in range(EVENTS):
        home, away = PAIRS[i % len(PAIRS)]
        prices = tuple(3.2 if j == n % 3 else 2.7 for j in range(3))
        picks = tuple(contract.Selection(role, name, p, role=role) for role, name, p
                      in zip(("home", "draw", "away"), (home, "Draw", away), prices))
        market = contract.Market(f"m{i}", "Winner", picks, semantics=sem)
        fixtures.append(contract.Fixture(
            str(i), f"{home} – {away}", "soccer", now, 600, (market,), sport="soccer",
            competition="Bench League", competition_id="bench", home=home, away=away,
            start=now + 3600 + i // len(PAIRS) * 900))
    return tuple(fixtures)


def _bind(ms, bindings, kind, book, source, native, canonical):
    key = (kind, book, source, "soccer", native)
    if key not in bindings:
        ms.record_verified_binding(*key, canonical, provenance=PROVENANCE, author="bench")
        bindings.append(key)


def _build_synthetic(now: float, stages: list, td: Path) -> Corpus:
    """`now` je celá sekunda: Event.start.timestamp() sa zaokrúhľuje na mikrosekundy
    a store indexuje surový float; zlomková časť by rozpojila časové skupiny."""
    """100 kníh × 200 zápasov; 10 dvojíc v jednej časovej skupine (ako pôvodný bench)."""
    store, registry_path = _MODS["match_store"], td / "registry.sqlite3"

    def registry():
        ms = store.MatchStore(path=str(registry_path))
        bindings = []
        for book in BOOKS:
            _bind(ms, bindings, "competition", book, SOURCE, "bench", "bench-league")
            for pair in PAIRS:
                for name in pair:
                    native = _MODS["identity"].exact_name(name)
                    _bind(ms, bindings, "participant", book, SOURCE, native, native)
        return ms, bindings

    (ms, bindings), row = _timed("registry", registry)
    stages.append(row)
    odds = _MODS["store"].OddsStore(identity_index=True)
    fixtures = {book: _synthetic_book(n, now) for n, book in enumerate(BOOKS)}

    def apply_all():
        for book in BOOKS:
            assert odds.apply(_snapshot(book, 0, now, fixtures[book])).status == "applied"

    _, row = _timed("odds_apply", apply_all)
    stages.append(row)
    sources, row = _timed("export_all", lambda: [
        _MODS["bridge"].export(odds, book, False, now)[0] for book in BOOKS])
    stages.append(row)
    snap, row = _timed("snapshot", lambda: store.evidence_snapshot(registry_path, now=now))
    stages.append(row)
    assert snap.available, "syntetický register sa nepodarilo načítať"
    return Corpus(odds, ms, registry_path, BOOKS, sources, snap, now, fixtures, bindings,
                  {"human": True}, GATED["synthetic"],
                  {"groups": EVENTS, "members": len(BOOKS) * EVENTS})


def _build_incident(now: float | None, stages: list, td: Path) -> Corpus:
    """Retained workload: 4 normalizované natívne zápasy incidentu Niké/Fortuna (2 knihy)."""
    contract, store, bridge = _MODS["contract"], _MODS["match_store"], _MODS["bridge"]
    raw = json.loads((Path(_MODS["identity"].__file__).parent / INCIDENT).read_bytes())
    at = float(raw["at"]) if now is None else now
    batches = {b["bookmaker"]: b for b in raw["batches"]}
    registry_path = td / "registry.sqlite3"

    def registry():
        ms = store.MatchStore(path=str(registry_path))
        bindings = []
        for book, payload in batches.items():
            for fx in payload["fixtures"]:
                native = fx.get("competition_id") or "name:" + _MODS["identity"].exact_name(
                    fx["competition"])
                _bind(ms, bindings, "competition", book, SOURCE, native, "bench-incident-league")
                for name in (fx["home"], fx["away"]):
                    name = _MODS["identity"].exact_name(name)
                    _bind(ms, bindings, "participant", book, SOURCE, name, name)
        return ms, bindings

    (ms, bindings), row = _timed("registry", registry)
    stages.append(row)
    odds = _MODS["store"].OddsStore(identity_index=True)

    def apply_all():
        for book in batches:
            assert odds.apply(contract.from_json(batches[book])).status == "applied"

    _, row = _timed("odds_apply", apply_all)
    stages.append(row)
    fixtures = {book: contract.from_json(batches[book]).fixtures for book in batches}
    books = tuple(fixtures)
    sources, row = _timed("export_all", lambda: [
        bridge.export(odds, book, False, at)[0] for book in books])
    stages.append(row)
    snap, row = _timed("snapshot", lambda: store.evidence_snapshot(registry_path, now=at))
    stages.append(row)
    assert snap.available
    return Corpus(odds, ms, registry_path, books, sources, snap, at, fixtures, bindings,
                  {"human": True, "historical": True}, GATED["incident"],
                  {"groups": 2, "members": 4})


def _sample(book: str, fixtures, cap: int):
    """Deterministická stratifikácia podľa športu a hashu ID; rovnaký výber v každom behu."""
    if not cap or len(fixtures) <= cap:
        return tuple(fixtures)
    strata: dict = {}
    for fx in fixtures:
        strata.setdefault(fx.sport or "?", []).append(fx)
    for items in strata.values():
        items.sort(key=lambda fx: hashlib.sha256(f"{book}|{fx.id}".encode()).hexdigest())
    selected = []
    total = len(fixtures)
    for sport in sorted(strata):
        items = strata[sport]
        selected.extend(items[:max(1, round(cap * len(items) / total))])
    return tuple(selected[:cap])


def _build_production(directory: str | None, cap: int, stages: list, td: Path) -> Corpus:
    """Skutočné PREMATCH snímky, prázdny inicializovaný register, žiadne umelé väzby."""
    contract, store, bridge = _MODS["contract"], _MODS["match_store"], _MODS["bridge"]
    assert directory, "workload production vyžaduje --production DIR"
    files = sorted(Path(directory).glob("*.prematch.json.gz"))
    assert files, f"v {directory} nie sú žiadne *.prematch.json.gz"
    filled, manifest, maximum = [], [], 0.0
    for path in files:
        raw = path.read_bytes()
        batch = contract.from_json(json.loads(gzip.decompress(raw)))
        selected = _sample(batch.bookmaker, batch.fixtures, cap)
        entry = {"file": path.name, "sha256": hashlib.sha256(raw).hexdigest(),
                 "fixtures_total": len(batch.fixtures), "fixtures_sampled": len(selected),
                 "markets_total": sum(len(fx.markets) for fx in batch.fixtures),
                 "markets_sampled": sum(len(fx.markets) for fx in selected),
                 "usable": batch.health.usable, "state": batch.health.state,
                 "sample_sha256": hashlib.sha256("|".join(
                     f"{batch.bookmaker}:{fx.id}" for fx in selected).encode()).hexdigest()}
        manifest.append(entry)
        maximum = max(maximum, batch.at)
        filled.append((path.name, batch, selected))
    odds = _MODS["store"].OddsStore(identity_index=True)
    fixtures, books = {}, []

    def apply_all():
        for name, batch, selected in filled:
            assert odds.apply(replace(batch, fixtures=selected)).status == "applied"
            books.append(batch.bookmaker)
            fixtures[batch.bookmaker] = selected

    _, row = _timed("odds_apply", apply_all)
    stages.append(row)
    # Export v čase vlastnej snímky zdroja: každá dávka má vlastný `at`, sken ich
    # spracúva po príchode; spoločný `now` by staršie zdroje oprávnene vyhodil ako stale.
    at_by_book = {batch.bookmaker: batch.at for _name, batch, _sel in filled}
    sources, row = _timed("export_all", lambda: [
        bridge.export(odds, book, False, at_by_book[book])[0] for book in books])
    stages.append(row)
    registry_path = td / "registry.sqlite3"
    ms, row = _timed("registry", lambda: store.MatchStore(path=str(registry_path)))
    stages.append(row)
    snap, row = _timed("snapshot", lambda: store.evidence_snapshot(registry_path, now=maximum))
    stages.append(row)
    assert snap.available and not snap.records, "production beží s prázdnym registrom"
    exported = dict(zip(books, (len(events) for events in sources)))
    for entry in manifest:
        entry["events_exported"] = exported.get(entry["file"].split(".")[0], 0)
    return Corpus(odds, ms, registry_path, tuple(books), sources, snap, maximum, fixtures, [],
                  {"human": False, "manifest": manifest}, GATED["production"])


def _build(workload: str, stages: list, td: Path, production: str, cap: int) -> Corpus:
    if workload == "synthetic":
        return _build_synthetic(float(int(time.time())), stages, td)
    if workload == "incident":
        return _build_incident(None, stages, td)
    return _build_production(production, cap, stages, td)


# ------------------------------------------------------------------ scenáre

def _shape(groups, tips=None, active=None, decisions=None):
    """`confirmed` = všetky potvrdené záznamy (môžu obsahovať singly), `multi_member` = skupiny ≥2."""
    out = {"confirmed": len(groups),
           "multi_member": sum(1 for ev in groups if len(ev.members) > 1),
           "singletons": sum(1 for ev in groups if len(ev.members) == 1),
           "members": sum(len(ev.members) for ev in groups)}
    if decisions is not None:
        out["decisions"] = decisions
    if tips is not None:
        out["tips"] = len(tips)
        out["active"] = active          # None = brána sa nemerala (nie "všetko prešlo")
    return out


def _memo(memo, arb):
    return {"match_hits": memo.hits, "match_misses": memo.misses,
            "match_rematched": memo.rematched, "match_pairs": memo.pairs,
            "arb_hits": arb.hits, "arb_misses": arb.misses}


def _prime(c: Corpus):
    memo, arb = _MODS["incremental_match"].MatchMemo(), _MODS["incremental"].ArbMemo()
    resolved = c.match(memo)
    tips = c.classify(resolved.confirmed, arb)
    active = c.gate(tips) if c.gated else None
    return memo, arb, resolved, tips, active


def _cold(c: Corpus):
    memo, arb = _MODS["incremental_match"].MatchMemo(), _MODS["incremental"].ArbMemo()
    resolved, o1 = _timed("match", lambda: c.match(memo))
    groups = resolved.confirmed
    tips, o2 = _timed("classify", lambda: c.classify(groups, arb))
    ops = [o1, o2]
    active = None
    if c.gated:
        active, o3 = _timed("gate", lambda: c.gate(tips))
        ops.append(o3)
    out = _shape(groups, tips, active, len(resolved.decisions))
    if c.expect:
        assert out["multi_member"] == c.expect["groups"], (out["multi_member"], c.expect)
        assert out["members"] == c.expect["members"]
    return ops, out, _memo(memo, arb)


def _warm(c: Corpus):
    memo, arb, cold, cold_tips, _ = _prime(c)
    resolved, o1 = _timed("match", lambda: c.match(memo))
    groups = resolved.confirmed
    tips, o2 = _timed("classify", lambda: c.classify(groups, arb))
    ops = [o1, o2]
    active = None
    if c.gated:
        active, o3 = _timed("gate", lambda: c.gate(tips))
        ops.append(o3)
    out = _shape(groups, tips, active, len(resolved.decisions))
    out["checks"] = {"same_confirmed_as_cold": out["confirmed"] == len(cold.confirmed),
                     "same_members_as_cold": out["members"] == sum(len(ev.members)
                                                                  for ev in cold.confirmed),
                     "same_tips_as_cold": len(tips) == len(cold_tips)}
    return ops, out, _memo(memo, arb)


def _full(c: Corpus):
    """Bez MatchMemo/ArbMemo: explicitná plná cesta, nie "cold s novou pamäťou"."""
    resolved, o1 = _timed("match", lambda: c.match(None))
    groups = resolved.confirmed
    tips, o2 = _timed("classify", lambda: c.classify(groups, None))
    ops = [o1, o2]
    active = None
    if c.gated:
        active, o3 = _timed("gate", lambda: c.gate(tips))
        ops.append(o3)
    return ops, _shape(groups, tips, active, len(resolved.decisions)), {}


def _legacy(c: Corpus):
    """Historická cesta `merge_sources` (starý default); tipy nemajú identity_proof, brána sa nemeria."""
    groups, o1 = _timed("match", lambda: _MODS["matcher"].merge_sources(c.sources))
    tips, o2 = _timed("classify", lambda: c.classify(groups, None))
    return [o1, o2], _shape(groups, tips, None), {}


def _reprice(fx, now: float):
    markets = tuple(replace(m, selections=tuple(
        replace(s, price=round(s.price + 0.01, 2)) if s.price is not None else s
        for s in m.selections)) for m in fx.markets)
    return replace(fx, markets=markets, confirmed_at=now)


def _apply_partial(c: Corpus, books, indexes, now: float):
    changed = 0
    for book in books:
        fixtures = [_reprice(c.fixtures[book][i], now) for i in indexes]
        assert c.odds.apply(_delta(book, 1, now, fixtures)).status == "applied"
        for fx in fixtures:
            c.fixtures[book] = tuple(fx if f.id == fx.id else f for f in c.fixtures[book])
        changed += len(fixtures)
    return changed


def _partial_odds(c: Corpus):
    memo, arb, before, tips0, active0 = _prime(c)
    old_snap = c.snap
    members0 = sum(len(ev.members) for ev in before.confirmed)
    books = c.books[:10]
    indexes = tuple(range(0, EVENTS, 10))
    changed, o1 = _timed("apply_delta", lambda: _apply_partial(c, books, indexes, c.now))
    exported, o2 = _timed("export_affected", lambda: c.reexport(books))
    resolved, o3 = _timed("match", lambda: c.match(memo))
    groups = resolved.confirmed
    tips, o4 = _timed("classify", lambda: c.classify(groups, arb))
    ops = [o1, o2, o3, o4]
    active = None
    if c.gated:
        active, o5 = _timed("gate", lambda: c.gate(tips))
        ops.append(o5)
    out = _shape(groups, tips, active, len(resolved.decisions)) | {
        "books_changed": len(books), "fixtures_changed": changed,
        "fixtures_exported": exported, "confirmed_before": len(before.confirmed),
        "members_before": members0, "tips_before": len(tips0), "active_before": active0}
    out["checks"] = {"confirmed_stable": len(groups) == len(before.confirmed),
                     "members_stable": out["members"] == members0}
    return ops, out, _memo(memo, arb)


def _add_events(c: Corpus, books, home, away):
    contract = _MODS["contract"]
    sem = contract.Semantics(contract.WINNER, 3, scope=contract.REGULATION)
    picks = tuple(contract.Selection(role, name, p, role=role) for role, name, p
                  in zip(("home", "draw", "away"), (home, "Draw", away), (2.4, 3.1, 2.9)))
    market = contract.Market("m-new", "Winner", picks, semantics=sem)
    added = 0
    for n, book in enumerate(books):
        fx = contract.Fixture(f"new{n}", f"{home} – {away}", "soccer", c.now, 600, (market,),
                              sport="soccer", competition="Bench League", competition_id="bench",
                              home=home, away=away, start=c.now + 7200)
        assert c.odds.apply(_delta(book, 1, c.now, (fx,))).status == "applied"
        c.fixtures[book] = c.fixtures[book] + (fx,)
        for name in (home, away):
            native = _MODS["identity"].exact_name(name)
            _bind(c.store, c.bindings, "participant", book, SOURCE, native, native)
        added += 1
    return added


def _new_event(c: Corpus):
    memo, arb, before, tips0, _ = _prime(c)
    books = c.books[:10]
    added, o1 = _timed("apply_delta", lambda: _add_events(c, books, "Gamma Team", "Delta Team"))
    snap, o1b = _timed("snapshot_reread", lambda: _MODS["match_store"].evidence_snapshot(
        c.registry, now=c.now))
    c.snap = snap
    exported, o2 = _timed("export_affected", lambda: c.reexport(books))
    resolved, o3 = _timed("match", lambda: c.match(memo))
    groups = resolved.confirmed
    tips, o4 = _timed("classify", lambda: c.classify(groups, arb))
    ops = [o1, o1b, o2, o3, o4]
    active = None
    if c.gated:
        active, o5 = _timed("gate", lambda: c.gate(tips))
        ops.append(o5)
    out = _shape(groups, tips, active, len(resolved.decisions)) | {
        "fixtures_added": added, "fixtures_exported": exported,
        "confirmed_before": len(before.confirmed),
        "members_before": sum(len(ev.members) for ev in before.confirmed),
        "tips_before": len(tips0)}
    out["checks"] = {"one_new_group": out["confirmed"] == out["confirmed_before"] + 1}
    return ops, out, _memo(memo, arb)


def _move_start(c: Corpus, books, index):
    moved = 0
    for book in books:
        fx = replace(c.fixtures[book][index], start=c.fixtures[book][index].start + 900,
                     confirmed_at=c.now)
        assert c.odds.apply(_delta(book, 1, c.now, (fx,))).status == "applied"
        c.fixtures[book] = tuple(fx if f.id == fx.id else f for f in c.fixtures[book])
        moved += 1
    return moved


def _metadata(c: Corpus):
    memo, arb, before, tips0, _ = _prime(c)
    books = c.books[:5]
    moved, o1 = _timed("apply_delta", lambda: _move_start(c, books, 7))
    exported, o2 = _timed("export_affected", lambda: c.reexport(books))
    resolved, o3 = _timed("match", lambda: c.match(memo))
    groups = resolved.confirmed
    tips, o4 = _timed("classify", lambda: c.classify(groups, arb))
    ops = [o1, o2, o3, o4]
    active = None
    if c.gated:
        active, o5 = _timed("gate", lambda: c.gate(tips))
        ops.append(o5)
    members0 = sum(len(ev.members) for ev in before.confirmed)
    out = _shape(groups, tips, active, len(resolved.decisions)) | {
        "fixtures_moved": moved, "fixtures_exported": exported,
        "confirmed_before": len(before.confirmed), "members_before": members0,
        "tips_before": len(tips0)}
    out["checks"] = {"members_stable": out["members"] == members0,
                     "group_split": out["confirmed"] == out["confirmed_before"] + 1}
    return ops, out, _memo(memo, arb)


def _registry(c: Corpus):
    memo, arb, before, tips0, active0 = _prime(c)
    key = next(k for k in c.bindings if k[0] == "competition")
    revoked, o1 = _timed("revoke_binding", lambda: c.store.revoke_verified_binding(
        *key, author="bench", reason="bench synthetic revoke"))
    snap, o2 = _timed("snapshot_reread", lambda: _MODS["match_store"].evidence_snapshot(
        c.registry, now=c.now))
    c.snap = snap
    resolved, o3 = _timed("match", lambda: c.match(memo))
    groups = resolved.confirmed
    tips, o4 = _timed("classify", lambda: c.classify(groups, arb))
    ops = [o1, o2, o3, o4]
    active = None
    if c.gated:
        active, o5 = _timed("gate", lambda: c.gate(tips))
        ops.append(o5)
    stale_active = c.gate(tips0) if c.gated else None
    out = _shape(groups, tips, active, len(resolved.decisions)) | {
        "revoked": revoked, "snapshot_available": snap.available, "binding": "/".join(key),
        "confirmed_before": len(before.confirmed),
        "members_before": sum(len(ev.members) for ev in before.confirmed),
        "tips_before": len(tips0), "active_before": active0,
        "stale_tips_active_after_revoke": stale_active}
    multi_before = sum(1 for ev in before.confirmed if len(ev.members) > 1)
    out["checks"] = {"decision_changed": (out["multi_member"], len(tips))
                     != (multi_before, len(tips0)),
                     "old_tips_rejected": active0 is None or stale_active == 0}
    assert revoked and snap.available
    return ops, out, _memo(memo, arb)


def _source_removal_reappearance(c: Corpus):
    bridge = _MODS["bridge"]
    memo, arb, before, tips0, active0 = _prime(c)
    book, position = c.books[0], 0
    members0 = sum(len(ev.members) for ev in before.confirmed)
    assert c.odds.drop_source(book, SOURCE)
    events, o1 = _timed("export_after_drop",
                        lambda: bridge.export(c.odds, book, False, c.now)[0])
    c.sources[position] = events
    dropped, o2 = _timed("match_after_drop", lambda: c.match(memo))
    tips_dropped, o3 = _timed("classify_after_drop", lambda: c.classify(dropped.confirmed, arb))
    ops = [o1, o2, o3]
    active_dropped = None
    if c.gated:
        active_dropped, o4 = _timed("gate_after_drop", lambda: c.gate(tips_dropped))
        ops.append(o4)
    assert c.odds.apply(_snapshot(book, 0, c.now, c.fixtures[book])).status == "applied"
    restored_events, o5 = _timed("export_appeared",
                                 lambda: bridge.export(c.odds, book, False, c.now)[0])
    c.sources[position] = restored_events
    restored, o6 = _timed("match_after_reappearance", lambda: c.match(memo))
    tips, o7 = _timed("classify_after_reappearance",
                      lambda: c.classify(restored.confirmed, arb))
    ops += [o5, o6, o7]
    active = None
    if c.gated:
        active, o8 = _timed("gate_after_reappearance", lambda: c.gate(tips))
        ops.append(o8)
    out = _shape(restored.confirmed, tips, active, len(restored.decisions)) | {
        "exported_after_drop": len(events), "exported_after_reappearance": len(restored_events),
        "confirmed_after_drop": len(dropped.confirmed),
        "members_after_drop": sum(len(ev.members) for ev in dropped.confirmed),
        "tips_after_drop": len(tips_dropped), "active_after_drop": active_dropped,
        "members_before": members0, "tips_before": len(tips0), "active_before": active0}
    out["checks"] = {"shrank_while_removed": out["members_after_drop"] <= members0,
                     "restored": out["members"] == members0}
    return ops, out, _memo(memo, arb)


def _changed_legs(c: Corpus, tips):
    """Nezávislá kontrola: koľko vybratých nôh má v store inú cenu než pri tipe."""
    total = changed = 0
    for sb in tips:
        for leg in sb.legs:
            quote = leg.quote
            if quote is None or not quote.trace:
                continue
            source, market_id, selection_id = quote.trace.split("|")[:3]
            total += 1
            current = c.odds.authoritative_fixture(
                leg.bookmaker, source, quote.ref, c.now, market_id=market_id)
            price = None
            if current is not None:
                for market in current[0].markets:
                    if market.id == market_id:
                        price = next((sel.price for sel in market.selections
                                      if sel.id == selection_id), None)
                        break
            if price != quote.price:
                changed += 1
    return {"legs": total, "changed": changed}


def _publication(c: Corpus):
    assert c.gated, "publication sa nemeria bez čerstvých overených tipov"
    memo, arb, resolved, tips, _ = _prime(c)
    assert tips, "žiadne potvrdené príležitosti – publication by nemerala nič"
    active, o1 = _timed("gate", lambda: c.gate(tips))
    out = _shape(resolved.confirmed, tips, active, len(resolved.decisions)) | {
        "legs": sum(len(sb.legs) for sb in tips)}
    return [o1], out, _memo(memo, arb)


def _cache_invalidation(c: Corpus):
    memo, arb, before, tips0, active0 = _prime(c)
    old_snap = c.snap
    members0 = sum(len(ev.members) for ev in before.confirmed)
    ops = []
    if c.gated:
        _, o = _timed("gate_warm", lambda: c.gate(tips0))
        ops.append(o)
    books = c.books[:10]
    indexes = tuple(range(0, EVENTS, 10))
    _, o = _timed("apply_price_delta", lambda: _apply_partial(c, books, indexes, c.now))
    ops.append(o)
    _, o = _timed("export_affected", lambda: c.reexport(books))
    ops.append(o)
    stale_active = None
    if c.gated:
        stale_active, o = _timed("gate_stale_tips", lambda: c.gate(tips0))
        ops.append(o)
    changed_legs, o = _timed("count_changed_legs", lambda: _changed_legs(c, tips0))
    ops.append(o)
    memo_before = _memo(memo, arb)
    resolved, o = _timed("match_after_price_change", lambda: c.match(memo))
    ops.append(o)
    snap, o = _timed("snapshot_reuse", lambda: _MODS["match_store"].evidence_snapshot(
        c.registry, now=c.now))
    ops.append(o)
    tips, o = _timed("classify", lambda: c.classify(resolved.confirmed, arb))
    ops.append(o)
    active = None
    if c.gated:
        active, o = _timed("gate_after", lambda: c.gate(tips))
        ops.append(o)
    out = _shape(resolved.confirmed, tips, active, len(resolved.decisions)) | {
        "snapshot_reused": snap is old_snap, "memo_before": memo_before,
        "confirmed_before": len(before.confirmed), "members_before": members0,
        "tips_before": len(tips0), "active_before": active0,
        "stale_tips_active_after_price_change": stale_active,
        "selected_legs": changed_legs["legs"], "selected_legs_reprised": changed_legs["changed"]}
    out["checks"] = {"snapshot_reused": snap is old_snap,
                     "confirmed_stable": out["confirmed"] == len(before.confirmed),
                     "members_stable": out["members"] == members0,
                     "stale_tips_rejected": stale_active is None or stale_active < (active0 or 0),
                     "reprised_legs_measured": changed_legs["changed"] > 0}
    return ops, out, _memo(memo, arb)


SCENARIO_FUNCS = {"cold": _cold, "warm": _warm, "full": _full, "legacy": _legacy,
                  "partial_odds": _partial_odds,
                  "new_event": _new_event, "metadata": _metadata, "registry": _registry,
                  "source_removal_reappearance": _source_removal_reappearance,
                  "publication": _publication, "cache_invalidation": _cache_invalidation}


# ------------------------------------------------------------------ worker a orchester

def _worker(workload: str, scenario: str, archive: str | None, counts: bool,
            production: str, cap: int) -> dict:
    _MODS.clear()
    _MODS.update(_load(archive))
    if counts:
        _install_counters()
    stages: list = []
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="vi-bench-") as directory:
        corpus = _build(workload, stages, Path(directory), production, cap)
        setup_peak = _rss_mb()
        ops, out, memo = SCENARIO_FUNCS[scenario](corpus)
        peak = _rss_mb()
    return {"workload": workload, "scenario": scenario,
            "code_root": str(Path(archive).resolve() if archive else ROOT),
            "counts_pass": counts, "meta": corpus.meta, "setup": stages,
            "setup_peak_rss_mb": setup_peak, "peak_rss_mb": peak,
            "worker_wall_s": round(time.perf_counter() - started, 3),
            "ops": ops, "outputs": out, "memo": memo,
            "derived": {"measured_wall_s": round(sum(o["wall_s"] for o in ops), 4),
                        "measured_cpu_s": round(sum(o["cpu_s"] for o in ops), 4),
                        "cold_export_wall_s": next(s["wall_s"] for s in stages
                                                   if s["op"] == "export_all")}}


def _spawn(workload: str, scenario: str, archive: str | None, counts: bool,
           production: str, cap: int, seed: str) -> dict:
    cmd = [sys.executable, str(DRIVER), "--worker", "--workload", workload,
           "--scenario", scenario, "--production-cap", str(cap)]
    if production:
        cmd += ["--production", production]
    if archive:
        cmd += ["--archive", str(Path(archive).resolve())]
    if counts:
        cmd += ["--counts"]
    env = dict(os.environ)
    env["PYTHONHASHSEED"] = seed
    started = time.perf_counter()
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900, env=env)
    wall = round(time.perf_counter() - started, 3)
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip().startswith("{")]
    if proc.returncode != 0 or not lines:
        raise RuntimeError(f"{workload}/{scenario} zlyhal (exit {proc.returncode}):\n"
                           f"{proc.stdout[-2000:]}\n{proc.stderr[-4000:]}")
    row = json.loads(lines[-1])
    row["process_wall_s"] = wall
    return row


def _run_matrix(archive, workloads, scenarios, with_counts, production, cap, seed) -> dict:
    rows = {}
    for workload in workloads:
        for scenario in scenarios:
            if scenario not in WORKLOADS[workload]:
                continue
            row = _spawn(workload, scenario, archive, False, production, cap, seed)
            if with_counts:
                counted = _spawn(workload, scenario, archive, True, production, cap, seed)
                row["counts"] = [{"op": op["op"], "work": op.get("work", {})}
                                 for op in counted["ops"]]
                row["counts_outputs_match"] = counted["outputs"] == row["outputs"]
            rows[f"{workload}/{scenario}"] = row
    return {"python": platform.python_version(), "executable": sys.executable,
            "platform": platform.platform(),
            "code_root": str(Path(archive).resolve()) if archive else str(ROOT),
            "archive": str(Path(archive).resolve()) if archive else None,
            "production_dir": production, "production_cap": cap, "hash_seed": seed,
            "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "rows": rows}


def _print_table(report: dict) -> None:
    print(f"python {report['python']}  code {report['code_root']}")
    print(f"{'scenario':38} {'wall':>7} {'cpu':>7} {'peak':>7} {'setup':>7} "
          f"{'conf':>5} {'multi':>5} {'members':>8} {'tips':>5} {'active':>6} {'decide':>6}")
    for name, row in report["rows"].items():
        out, derived = row["outputs"], row["derived"]
        cell = lambda value: "—" if value is None else str(value)
        print(f"{name:38} {derived['measured_wall_s']:7.3f} {derived['measured_cpu_s']:7.3f} "
              f"{row['peak_rss_mb']:7.1f} {row['setup_peak_rss_mb']:7.1f} "
              f"{cell(out.get('confirmed')):>5} {cell(out.get('multi_member')):>5} "
              f"{cell(out.get('members')):>8} {cell(out.get('tips')):>5} "
              f"{cell(out.get('active')):>6} {cell(out.get('decisions')):>6}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark overenej identity (base vs candidate)")
    parser.add_argument("--archive", help="adresár s exportovaným balíkom surebet (base)")
    parser.add_argument("--workload", choices=sorted(WORKLOADS), action="append")
    parser.add_argument("--scenario", action="append", choices=ALL_SCENARIOS)
    parser.add_argument("--production",
                        help="adresár s *.prematch.json.gz; vyžaduje --workload production")
    parser.add_argument("--production-cap", type=int, default=0,
                        help="max fixtures na knihu, 0 = celá snímka (deterministický výber)")
    parser.add_argument("--json", help="zapíš strojový výstup sem")
    parser.add_argument("--no-counts", action="store_true", help="vynechaj counts pass")
    parser.add_argument("--hash-seed", default="0",
                        help="PYTHONHASHSEED pre workery (predvolene 0; 'random' = nenastavovať)")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--counts", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.worker and args.workload == ["production"] and not args.production:
        parser.error("--workload production vyžaduje --production DIR")
    if args.list:
        for workload, scenarios in WORKLOADS.items():
            print(f"{workload}: {', '.join(scenarios)}")
        return 0
    if args.worker:
        print(json.dumps(_worker(args.workload[0], args.scenario[0], args.archive, args.counts,
                                 args.production, args.production_cap), ensure_ascii=False))
        return 0
    workloads = args.workload or ["synthetic", "incident"]
    if "production" in workloads and not args.production:
        parser.error("--workload production vyžaduje --production DIR (žiadne súkromné cesty)")
    report = _run_matrix(args.archive, workloads,
                         args.scenario or list(ALL_SCENARIOS), not args.no_counts,
                         args.production, args.production_cap,
                         "" if args.hash_seed == "random" else args.hash_seed)
    _print_table(report)
    if args.json:
        Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=1),
                                   encoding="utf-8")
        print(f"json -> {args.json}")
    else:
        print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
