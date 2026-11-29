"""Pokrytie overenej identity na zachytených produkčných exportoch – offline, bez siete.

Vstup: adresár so snapshotmi kontraktu `surebet-odds/1` (JSON alebo `.json.gz`), presne v tvare
`GET /odds/v1/changes?bookmaker=&source=&epoch=&after=` (kind=snapshot). Nič sa nedopytuje; dávky
sa čítajú z disku a prejdú tou istou cestou ako v Inspectori: `OddsStore.apply` -> `bridge.export`.

Merané vrstvy (každá iná otázka, nezamieňať):
  collected            čo zberač vôbec dodal (zápasy/trhy/výbery, declared vs received, medzery)
  usable               health.usable + store stav prúdu (nie úplnosť ponuky stávkovky)
  identity events      zápasy s úplnou hlavičkou (šport, obaja účastníci, začiatok) -> dôkaz
  priced / exportable  zápasy s práve platným kurzom / zápasy, ktoré prejdú do arbitráže
  groups               `matcher.resolve_verified` s prázdnym registrovaným registrom (len vstavané
                       overené priestory) a varianty: bez FortunaSK/prematch (stav pred zmenou),
                       so všetkými refs (horná hranica, keby bol každý priestor overený)
  overlap              surový prienik inštancií a zdieľaných externých ID naprieč stávkovkami
                       (raw coverage, NIE recall)

Register: `--registry` = kópia produkčného registra (read-only). Bez neho sa použije dočasný
prázdny register s aktuálnou schémou – to je stav „nič nebolo overené“, nie produkčný register.

Reprodukcia (zachytené 2026-11-29T08:40–08:41Z na proxmox2, revízia 53342a86):
  PYTHONPATH=<repo> python tools/identity_coverage.py --input /tmp/identity-production-evidence/raw \\
      --json /tmp/identity-production-evidence/coverage.json --compact /tmp/identity-production-evidence/compact.json
Overenie nástroja samého: `--self-check` (syntetické dávky, asserts).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from surebet import arbitrage, identity, match_store, matcher, publication
from surebet.ingestion import bridge
from surebet.ingestion.contract import from_json
from surebet.ingestion.coverage import measure as coverage_measure
from surebet.ingestion.store import OddsStore
from surebet.inspector.hub import coverage_scope

VARIANTS = ("current", "base", "all_sportradar")
BASE_AUDIT = {("FortunaSK", "browser-prematch"), ("FortunaSK", "browser-live"),
              ("Tipos", "prematch"), ("Tipos", "live")}


class _Everything:
    def __contains__(self, _item) -> bool:
        return True


def _load(path: Path) -> dict:
    raw = path.read_bytes()
    if path.suffix == ".gz":
        import gzip
        raw = gzip.decompress(raw)
    return json.loads(raw)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


def _groups(resolution) -> list:
    return [ev for ev in resolution.confirmed if len(ev.members) > 1]


def _clear_scopes(snapshot) -> None:
    """lru_cache v `_ScopeBindings.derive` drží výsledky jedného policy variantu; prázdny register
    zdieľa globálny `_EMPTY_SCOPE`, takže bez vyčistenia pred aj po variante sa výsledky pomiešajú."""
    scopes = {id(match_store._EMPTY_SCOPE): match_store._EMPTY_SCOPE}
    for bindings in getattr(snapshot, "_index", {}).values():
        scopes.setdefault(id(bindings), bindings)
    for bindings in scopes.values():
        bindings.derive.cache_clear()


def _resolve(events_by_book: dict, snapshot):
    """Skupiny overené resolverom pre jeden variant vstavaných priestorov."""
    books = [b for b in sorted(events_by_book) if events_by_book[b]]
    res = matcher.resolve_verified([events_by_book[b] for b in books], evidence=snapshot)
    groups = _groups(res)
    singles = [ev for ev in res.confirmed if len(ev.members) == 1]
    by_sport = Counter(ev.sport or "unknown" for ev in groups)
    members_by_sport = Counter(ev.sport or "unknown" for ev in groups for _m in ev.members)
    singles_by_sport = Counter(ev.sport or "unknown" for ev in singles)
    cross = Counter(len({mid.split(":", 1)[0] for mid in ev.members}) for ev in groups)
    decisions = Counter(tuple(d["reasons"]) for d in res.decisions
                        if d.get("outcome") == "ambiguous")
    summary = {"groups": len(groups), "singles": len(singles),
               "group_sizes": {str(k): v for k, v in sorted(Counter(len(ev.members) for ev in groups).items())},
               "books_per_group": {str(k): v for k, v in sorted(cross.items())},
               "groups_by_sport": dict(sorted(by_sport.items())),
               "members_by_sport": dict(sorted(members_by_sport.items())),
               "singles_by_sport": dict(sorted(singles_by_sport.items())),
               "ambiguous_decisions": {" | ".join(k): v for k, v in sorted(decisions.items())},
               "decision_count": len(res.decisions)}
    return summary, res


PUBLISH_THRESHOLDS = {"total_stake": 100.0, "min_profit": 0.0, "max_age_sec": 360, "round_to": 0}


def _publishable(resolution, snapshot, store, now: float) -> dict:
    """Offline replay tvaru produkčnej brány, nie produkčná brána: `publication.validate` dostane
    `current=store.authoritative_fixture` a navyše `matcher.current_cohort` nad `store.identity_candidates`,
    presne ako `publication.validate_current`; čas je zamrznutý (`now`), nie `time.time()`.

    Prahy sú zjavne meracie (min_profit=0, max_age_sec=360, vklad 100) – produkčné marže a limity
    prichádzajú z konfigurácie a môžu výsledok len znížiť. Preto sa to volá „offline replay brány",
    nie publikovanie."""
    sbs = arbitrage.find_surebets(resolution.confirmed,
                                 total_stake=PUBLISH_THRESHOLDS["total_stake"],
                                 min_profit=PUBLISH_THRESHOLDS["min_profit"],
                                 max_age_sec=PUBLISH_THRESHOLDS["max_age_sec"], now=now)
    ok, reasons = [], Counter()
    with store.read_lock():
        for sb in sbs:
            why = publication.validate(sb, snapshot, now, PUBLISH_THRESHOLDS["max_age_sec"],
                                       current=store.authoritative_fixture)
            if why is None and not matcher.current_cohort(sb.event, snapshot, now,
                                                         store.identity_candidates):
                why = "current_cohort"
            if why is None:
                ok.append(sb)
            else:
                reasons[why] += 1
    groups = {tuple(sorted(sb.event.members)) for sb in ok}
    return {"class": "offline replay of publication gate (frozen now, store authority + current_cohort)",
            "thresholds": dict(PUBLISH_THRESHOLDS), "opportunities_math": len(sbs),
            "opportunities_gate_ok": len(ok), "groups_with_gate_ok_opportunity": len(groups),
            "rejections": dict(sorted(reasons.items()))}


def _run_variant(audited, snapshot, identity_events: dict, priced_events: dict, store,
                 now: float) -> dict:
    """Každý policy variant beží s čistými scope cache (pred aj po) a vlastným zoznamom priestorov."""
    saved = identity._AUDITED_SPORTRADAR
    _clear_scopes(snapshot)
    identity._AUDITED_SPORTRADAR = audited
    try:
        identity_summary, identity_res = _resolve(identity_events, snapshot)
        priced_summary, priced_res = _resolve(priced_events, snapshot)
        return {"identity": identity_summary, "priced": priced_summary,
                "publishable": _publishable(priced_res, snapshot, store, now)}
    finally:
        identity._AUDITED_SPORTRADAR = saved
        _clear_scopes(snapshot)


def measure(batches: dict, snapshot, now: float, registry_note: str,
            variants_order=VARIANTS) -> dict:
    sources = {b: pure for b, pure in batches.items()}
    store = OddsStore(clock=lambda: now, identity_index=True)
    for book in sorted(sources):
        store.apply(sources[book])
    books = {}
    identity_events, priced_events = {}, {}
    for book in sorted(sources):
        views = store.sources(book, now)
        rows = []
        for v in views:
            m = coverage_measure(v, now)
            rows.append({"source": v.source, "usable": v.usable, "state": v.state,
                         "reasons": list(v.reasons), "epoch": v.epoch, "seq": v.seq,
                         "collected": m["collected"], "declared": m["declared"], "pending": m["pending"],
                         "discovery_complete": m["discovery_complete"], "classified_markets": m["classified_markets"],
                         "partial_fixtures": m["partial_fixtures"], "expired": m["expired"],
                         "by_sport": m["by_sport"], "offering": coverage_scope(v),
                         "store_counters": v.counters, "problems": m["problems"]})
        ident = []
        for fx in sources[book].fixtures:
            ev = bridge.native_event(fx, book, sources[book].source)
            if ev is not None:
                ident.append(ev)
        identity_events[book] = ident
        priced = bridge.export(store, book, False, now)[0] + bridge.export(store, book, True, now)[0]
        priced_events[book] = priced
        batch = sources[book]
        books[book] = {"source": batch.source, "kind": batch.kind, "at": batch.at,
                       "health": {"usable": batch.health.usable, "state": batch.health.state,
                                  "reasons": list(batch.health.reasons)},
                       "batches": rows, "fixtures": len(batch.fixtures),
                       "identity_events": len(ident), "priced_events": len(priced),
                       "fixtures_with_refs": sum(1 for fx in batch.fixtures if fx.refs),
                       "ref_namespaces": dict(sorted(Counter(ns for fx in batch.fixtures
                                                             for ns in fx.refs).items())),
                       "fixtures_with_participant_ids": sum(1 for fx in batch.fixtures if fx.participant_ids),
                       "fixtures_with_competition_id": sum(1 for fx in batch.fixtures if fx.competition_id),
                       "sports": dict(sorted(Counter(fx.sport or fx.sport_raw for fx in batch.fixtures).items()))}

    variants = {}
    for name in variants_order:
        audited = {"current": identity._AUDITED_SPORTRADAR,
                   "base": BASE_AUDIT, "all_sportradar": _Everything()}[name]
        variants[name] = _run_variant(audited, snapshot, identity_events, priced_events, store, now)

    overlap = _overlap(sources, snapshot, now)
    return {"now": now, "now_iso": _iso(now), "registry": registry_note,
            "books": books, "variants": variants, "overlap": overlap}


def _overlap(sources: dict, snapshot, now: float) -> dict:
    """Surový prienik naprieč knihami: rovnaká inštancia (šport, čas, presné mená), zdieľané
    externé ID a z nich odvodené hranice. Nie je to recall voči ponuke stávkoviek."""
    instances = defaultdict(set)
    refs = defaultdict(list)
    ref_same_sport_start = 0
    ref_same_instance = 0
    ref_conflict = 0
    for book, batch in sources.items():
        for fx in batch.fixtures:
            ev = bridge.native_event(fx, book, batch.source)
            sig = None if ev is None else identity.fixture_evidence(ev, snapshot)
            if sig is not None:
                instances[sig.instance].add(book)
            for ns, ref in fx.refs.items():
                refs[(ns, str(ref))].append((book, fx, None if sig is None else sig.instance))
    shared = {k: v for k, v in refs.items() if len({b for b, _f, _s in v}) > 1}
    for items in shared.values():
        inst = {s for *_x, s in items if s is not None}
        if any(s is None for *_x, s in items):
            continue
        starts = {round(fx.start or 0) for _b, fx, _s in items}
        sports = {fx.sport for _b, fx, _s in items}
        if len(inst) == 1:
            ref_same_instance += 1
        else:
            ref_conflict += 1
            if len(starts) == 1 and len(sports) == 1:
                ref_same_sport_start += 1
    multi = {k: v for k, v in instances.items() if len(v) > 1}
    return {"instances": len(instances), "instances_in_multiple_books": len(multi),
            "instances_by_book_count": dict(sorted(Counter(len(v) for v in multi.values()).items())),
            "shared_ref_values": len(shared),
            "shared_refs_same_instance": ref_same_instance,
            "shared_refs_conflicting_instance": ref_conflict,
            "shared_refs_conflict_same_sport_start": ref_same_sport_start,
            "note": "shared_refs_conflict_same_sport_start = §2-style upper bound (rovnaký šport aj začiatok, "
                    "mená sa líšia textom); nie je to potvrdená zhoda."}


def compact(batches: dict) -> dict:
    """Malý sanitizovaný vstup pre meranie bez cien: hlavičky, refs, počty trhov."""
    out = {"note": "sanitized identity headers; no prices, no tokens, no raw payloads",
           "books": {}}
    for book, batch in sorted(batches.items()):
        out["books"][book] = {
            "source": batch.source, "kind": batch.kind, "at": batch.at,
            "health": {"usable": batch.health.usable, "state": batch.health.state},
            "fixtures": [{"id": fx.id, "sport": fx.sport, "sport_raw": fx.sport_raw,
                          "competition": fx.competition, "competition_id": fx.competition_id,
                          "home": fx.home, "away": fx.away, "start": fx.start, "live": fx.live,
                          "status": fx.status, "refs": dict(fx.refs),
                          "participant_ids": list(fx.participant_ids) if fx.participant_ids else None,
                          "markets": len(fx.markets), "complete": fx.complete}
                         for fx in batch.fixtures]}
    return out


def run(input_dir: Path, registry: Path | None, now: float | None, json_out: Path | None,
        compact_out: Path | None) -> dict:
    files = sorted([p for p in input_dir.iterdir()
                    if p.is_file() and (p.suffix == ".json" or p.name.endswith(".json.gz"))])
    if not files:
        raise SystemExit(f"žiadne snapshoty v {input_dir}")
    batches, inputs = {}, []
    for p in files:
        data = _load(p)
        batch = from_json(data)
        if batch.kind != "snapshot":
            raise SystemExit(f"{p}: kind={batch.kind}, čakám snapshot (počiatočný stav zdroja)")
        if batch.bookmaker in batches:
            raise SystemExit(f"{p}: duplicitná stávkovka {batch.bookmaker}; vstup podporuje jeden prúd "
                             f"na stávkovku (ďalší prúd by ticho prepísal predošlý)")
        batches[batch.bookmaker] = batch
        inputs.append({"file": p.name, "sha256": _sha256(p), "bytes": p.stat().st_size,
                       "bookmaker": batch.bookmaker, "source": batch.source, "kind": batch.kind,
                       "at": batch.at, "at_iso": _iso(batch.at), "seq": batch.seq, "epoch": batch.epoch,
                       "schema": batch.schema, "fixtures": len(batch.fixtures),
                       "health": {"usable": batch.health.usable, "state": batch.health.state}})
    now = now if now is not None else max(b.at for b in batches.values())
    if registry is not None:
        snapshot = match_store.evidence_snapshot(path=registry, now=now)
        note = {"path": str(registry), "available": snapshot.available,
                "records": len(snapshot.records), "revision": snapshot.revision}
    else:
        with tempfile.TemporaryDirectory(prefix="identity-coverage-") as td:
            path = Path(td) / "empty.sqlite3"
            store = match_store.MatchStore(path=str(path))
            store.close()
            snapshot = match_store.evidence_snapshot(path=path, now=now)
            note = {"path": None, "available": snapshot.available, "records": len(snapshot.records),
                    "revision": snapshot.revision, "kind": "empty-temp-registry"}
    result = {"meta": {"tool": "tools/identity_coverage.py", "generated_at": _iso(time.time()),
                       "input_dir": str(input_dir), "inputs": inputs, "now": now, "now_iso": _iso(now),
                       "registry": note,
                       "variants": {"current": "vstavané overené priestory v tejto revízii",
                                    "base": "vstavané priestory bez FortunaSK/prematch",
                                    "all_sportradar": "hypoteticky všetky scopes pre priestor sportradar "
                                                      "(iné menné priestory sa nemenia; nie dôkaz)"},
                       "limits": [
                           "Snapshot je jeden okamih exportu; LIVE zdroje v tomto zbere neboli dostupné.",
                           "Zdroj je jeden prúd na stávkovku; úplnosť ponuky stávkovky sa nemeria.",
                           "Skupiny s prázdnym registrom = len vstavané priestory; žiadne operátorské väzby.",
                           "Prienik inštancií je raw coverage (presné mená), nie recall voči ponuke.",
                           "Chýbajúce externé ID alebo hlavička nie je dôkaz o neexistencii zápasu."]},
              **measure(batches, snapshot, now, note)}
    if json_out is not None:
        json_out.write_text(json.dumps(result, ensure_ascii=False, indent=1))
    if compact_out is not None:
        compact_out.write_text(json.dumps(compact(batches), ensure_ascii=False, indent=1))
    return result


def _self_check() -> None:
    now = 1_800_000_000.0

    def fx(fid, home, away, ref, start):
        return {"id": fid, "name": f"{home} - {away}", "sport_raw": "1", "sport": "soccer",
                "confirmed_at": now - 5, "max_age": 600, "competition": "Liga", "competition_id": "c1",
                "home": home, "away": away, "start": start, "live": False, "status": "open",
                "refs": {"sportradar": ref}, "markets": [
                    {"id": "m1", "name": "1X2", "selections": [
                        {"id": "h", "name": home, "price": 2.0, "role": "home"},
                        {"id": "d", "name": "draw", "price": 3.5, "role": "draw"},
                        {"id": "a", "name": away, "price": 4.0, "role": "away"}],
                     "semantics": {"family": "winner", "way": 3}}]}

    def batches_for(away="B"):
        def batch(book, f):
            return {"schema": "surebet-odds/1", "bookmaker": book, "source": "prematch", "epoch": "e1",
                    "seq": 1, "kind": "snapshot", "at": now,
                    "health": {"usable": True, "state": "ok", "ttl": 60}, "fixtures": [f]}
        return {"FortunaSK": from_json(batch("FortunaSK", fx("f1", "A", "B", "r1", now + 3600))),
                "Tipos": from_json(batch("Tipos", fx("t1", "A", away, "r1", now + 3600)))}

    def run_order(variants_order):
        with tempfile.TemporaryDirectory(prefix="identity-coverage-selfcheck-") as td:
            path = Path(td) / "empty.sqlite3"
            store = match_store.MatchStore(path=str(path))
            store.close()
            snap = match_store.evidence_snapshot(path=path, now=now)
            assert snap.available and not snap.records
            bridge._STATIC.clear()
            return measure(batches_for(), snap, now, {"kind": "empty-temp-registry"}, variants_order)

    # rovnaké mená + spoločný overený priestor = 1 skupina; bez FortunaSK/prematch = 0 (len Fortuna má ref).
    # Oba poradia musia dať to isté: inak sa výsledok predošlého variantu prelieva cez scope cache.
    for order in (VARIANTS, VARIANTS[::-1]):
        result = run_order(order)
        assert result["variants"]["current"]["identity"]["groups"] == 1, order
        assert result["variants"]["base"]["identity"]["groups"] == 0, order
        assert result["variants"]["all_sportradar"]["identity"]["groups"] == 1, order
        assert result["variants"]["current"]["priced"]["groups"] == 1, order
        assert result["overlap"]["shared_refs_same_instance"] == 1, order
    # odlišné meno pri tom istom ID = konflikt, žiadna skupina ani pri overenom priestore
    with tempfile.TemporaryDirectory(prefix="identity-coverage-selfcheck-") as td:
        path = Path(td) / "empty.sqlite3"
        store = match_store.MatchStore(path=str(path))
        store.close()
        snap = match_store.evidence_snapshot(path=path, now=now)
        bridge._STATIC.clear()
        result = measure(batches_for(away="B. C."), snap, now, {"kind": "empty-temp-registry"})
    assert result["variants"]["current"]["identity"]["groups"] == 0, result["variants"]["current"]
    assert result["overlap"]["instances_in_multiple_books"] == 0
    print("self-check OK")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Offline pokrytie overenej identity zo snapshotov surebet-odds/1.")
    ap.add_argument("--input", type=Path, help="adresár so snapshotmi (*.json, *.json.gz)")
    ap.add_argument("--registry", type=Path, help="kópia registra (read-only); bez neho prázdny register")
    ap.add_argument("--now", type=float, help="čas hodnotenia (predvolene max batch.at)")
    ap.add_argument("--json", dest="json_out", type=Path)
    ap.add_argument("--compact", type=Path, help="sanitizovaný vstup bez cien pre ďalšie meranie")
    ap.add_argument("--self-check", action="store_true")
    a = ap.parse_args(argv)
    if a.self_check:
        _self_check()
        return 0
    if a.input is None:
        ap.error("--input je povinný (alebo --self-check)")
    result = run(a.input, a.registry, a.now, a.json_out, a.compact)
    m = result["meta"]
    print(f"now={m['now_iso']} books={','.join(sorted(result['books']))}")
    for name in VARIANTS:
        v = result["variants"][name]
        print(f"  {name:14s} identity groups={v['identity']['groups']:5d} "
              f"priced groups={v['priced']['groups']:5d} singles={v['identity']['singles']:5d} "
              f"gate groups={v['publishable']['groups_with_gate_ok_opportunity']:4d}")
    o = result["overlap"]
    print(f"  overlap instances={o['instances']} multi_book={o['instances_in_multiple_books']} "
          f"shared_refs={o['shared_ref_values']} same_instance={o['shared_refs_same_instance']} "
          f"conflict={o['shared_refs_conflicting_instance']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
