"""Kontrolovaný zber identít (Fortuna, Tipos, …) a tieňové párovanie – validácia učenia.

Spúšťať VÝHRADNE v izolovanom pracovnom adresári (config číta `.env` z CWD); nič neposiela
do Telegramu, nezapisuje produkčný stav ani register. Každé kolo zapíše:
- `snap-NNNN.jsonl.gz`: identity VŠETKÝCH zápasov zo store adaptérov (aj bez trhov scannera),
  vrátane surových ID tretích strán (`raw_ids`) – dôkaz pre overenie menného priestoru;
- riadok do `metrics.jsonl`: počty podľa stávkovky/športu, starý párovač vs vrstva 3
  (kotvy, register, dôkazy), provizórne hypotézy, aliasy, čas.

    cd /tmp/izolovany && PYTHONPATH=<repo> python -m surebet.match_observe \\
        --keys fortuna,tipos --minutes 15 --every 60 --out .
"""
from __future__ import annotations

import argparse
import gzip
import json
import logging
import time
from collections import Counter
from pathlib import Path

from . import config, matcher
from .ingestion import bridge, runtime
from . import match_eval as ME
from .match_eval import EXTRA_REFS, fixture_row

log = logging.getLogger("surebet.match_observe")


def snapshot_rows(runners: dict, now: float) -> list[dict]:
    """Identity zo store (všetky zdroje, aj nepoužiteľné – stav sa zapíše pri riadku)."""
    rows = []
    for r in runners.values():
        book = r.adapter.info.bookmaker
        for view in r.store.sources(book, now):
            for fx in view.fixtures:
                row = fixture_row(book, fx)
                if row is None:
                    continue
                row.update(source=view.source, usable=view.usable, adapter_refs=dict(fx.refs),
                           raw_ids={k: fx.extra.get(k) for k in EXTRA_REFS if (fx.extra or {}).get(k)},
                           score=fx.score, clock=fx.clock, markets=len(fx.markets))
                rows.append(row)
    return rows


def _pairs(groups) -> set[tuple[str, str]]:
    out = set()
    for g in groups:
        ids = sorted(g.members or [g.id])
        out.update((ids[i], ids[j]) for i in range(len(ids)) for j in range(i + 1, len(ids))
                   if ids[i].split(":", 1)[0] != ids[j].split(":", 1)[0])
    return out


def run_matchers(sources: list[list], store) -> dict:
    """Ten istý vstup: starý párovač (stateless, MATCH_TIER3=0) a vrstva 3 s izolovaným registrom."""
    old = config.MATCH_TIER3
    try:
        config.MATCH_TIER3 = False
        t = time.perf_counter()
        legacy = matcher.resolve(sources, store=None)
        t_legacy = time.perf_counter() - t
        config.MATCH_TIER3 = True
        cached = len(matcher._cached_joins(sources, store, True)) if store is not None else 0
        t = time.perf_counter()
        tier3 = matcher.resolve(sources, store=store)
        t_tier3 = time.perf_counter() - t
    finally:
        config.MATCH_TIER3 = old
    lp, tp = _pairs(legacy.confirmed), _pairs(tier3.confirmed)
    anchors = matcher._anchor_decisions(sources) or {}
    anchored = {tuple(sorted(k[-2:])) for k, a in anchors.items() if a["outcome"] == "match"}
    evs = {e.id: e for s in sources for e in s}
    by = Counter()                      # odkiaľ je potvrdené spojenie: kotva / naučený alias / dôkazy mien
    for p in tp:
        a, b = evs.get(p[0]), evs.get(p[1])
        if p in anchored:
            by["anchor"] += 1
        elif store is not None and a and b and any(
                x != y and store.alias_e4(a.sport, x, y, count=False)
                for x, y in ((matcher._normalize(a.home, True), matcher._normalize(b.home, True)),
                             (matcher._normalize(a.away, True), matcher._normalize(b.away, True)),
                             (matcher._normalize(a.home, True), matcher._normalize(b.away, True)),
                             (matcher._normalize(a.away, True), matcher._normalize(b.home, True)))):
            by["alias"] += 1
        else:
            by["evidence"] += 1
    ref = lambda i: (getattr(evs.get(i), "refs", None) or {}).get("sportradar")
    fp = [p for p in tp if ref(p[0]) and ref(p[1]) and ref(p[0]) != ref(p[1])]
    return {
        "legacy": {"pairs": len(lp), "provisional": len(legacy.provisional), "sec": round(t_legacy, 3),
                   "fp_refs": sum(1 for p in lp if ref(p[0]) and ref(p[1]) and ref(p[0]) != ref(p[1]))},
        "tier3": {"pairs": len(tp), "provisional": len(tier3.provisional), "sec": round(t_tier3, 3),
                  "by": by, "registry_reuse": cached, "fp_refs": len(fp), "fp_examples": fp[:20],
                  "big_groups": sum(1 for g in tier3.confirmed if len(g.members or []) > 2),
                  "reasons": Counter(r for p in tier3.provisional for r in p.reasons),
                  "decisions": Counter((d.get("reasons") or [d.get("outcome")])[0] for d in tier3.decisions)},
        "anchors": Counter(a["outcome"] for a in anchors.values()),
        "only_legacy": sorted(lp - tp)[:200], "only_tier3": sorted(tp - lp)[:200],
    }


def load_rows(paths: list[str]) -> list[dict]:
    """Identity zo snímok (posledná snímka vyhráva pre ten istý zápas a fázu)."""
    by: dict = {}
    for p in paths:
        with gzip.open(p, "rt", encoding="utf-8") as f:
            for line in f:
                r = json.loads(line)
                by[(ME._key(r), r["phase"])] = r
    return list(by.values())


def _split(ref: str) -> str:
    """Deterministické delenie kotiev: učenie / held-out (podľa ID, nie podľa poradia)."""
    import hashlib
    return "train" if int(hashlib.sha1(ref.encode()).hexdigest(), 16) % 2 == 0 else "test"


def _score(rows: list[dict], truth: dict, res) -> dict:
    """Pármetriky voči pravde z kotiev: truth[(ka, kb)] = 'same'|'swapped'|'unknown'|'different'."""
    clusters = ME.cluster_membership(res)
    pred = {tuple(sorted((c[i], c[j]))) for c in clusters for i in range(len(c)) for j in range(i + 1, len(c))
            if c[i].split(":", 1)[0] != c[j].split(":", 1)[0]}
    # hypotéza bez spoločného trhu bez strán (skupina nevznikne) je stále AMBIGUOUS, nie „bez kandidáta“
    prov = ME._provisional_keys(res) | {tuple(sorted((d["a"], d["b"]))) for d in (res.decisions or [])
                                        if d.get("outcome") == "ambiguous"}
    sides: dict = {}
    for m in ME._side_map(res).values():
        sides.update(m)
    refs = {ME._key(r): (r.get("refs") or {}).get("sportradar") for r in rows}
    out = Counter()
    wrong = []
    for k, lab in truth.items():
        if lab == "different":
            out["neg"] += 1
            out["fp_hard_negative"] += k in pred
            continue
        out["pos"] += 1
        if k in pred:
            out["tp"] += 1
            if lab in ("same", "swapped") and k[0] in sides and k[1] in sides:
                got = "same" if sides[k[0]] == sides[k[1]] else "swapped"
                if got != lab:
                    out["wrong_orientation"] += 1
                    wrong.append(k)
        elif k in prov:
            out["abstain"] += 1          # neistá hypotéza (review), nie spojenie
        else:
            out["no_candidate"] += 1     # ani spojenie, ani hypotéza
    for k in pred:                       # falošné spojenie dokázané rozdielnymi ID (aj mimo ťažkých negatív)
        ra, rb = refs.get(k[0]), refs.get(k[1])
        if ra and rb and ra != rb:
            out["fp_verified"] += 1
        elif k not in truth:
            out["unlabeled_joins"] += 1
    tp, fp = out["tp"], out["fp_verified"]
    out = dict(out)
    out["precision"] = round(tp / (tp + fp), 4) if tp + fp else None
    out["recall"] = round(tp / out["pos"], 4) if out.get("pos") else None
    out["wrong_examples"] = wrong[:10]
    return out


def real_eval(rows: list[dict], workdir: Path) -> dict:
    """Held-out hodnotenie na reálnych dátach (Fortuna × Tipos, prematch): pravda = spoločné
    Sportradar ID (overený priestor), orientácia z kotvy. Párovače bežia BEZ refs (meria sa
    identita z mien/metadát). Aliasy sa učia len z kotiev polovice „train“ a merajú sa na
    „test“ (generalizácia) aj na „train“ (memorovanie)."""
    from .anchors import anchor_pairs
    from .match_store import MatchStore
    rows = [r for r in rows if r["phase"] == "prematch" and r["bookmaker"] in ("FortunaSK", "Tipos")]
    pairs = ME.silver_pairs(rows, 15, {frozenset(("FortunaSK", "Tipos"))})
    evs = {ME._key(r): ME.event_from_identity(r) for r in rows}
    orient = {tuple(sorted((a.a.id, a.b.id))): (a.orientation if a.outcome == "match" else "conflict")
              for a in anchor_pairs(list(evs.values()))}
    truth: dict = {}
    for p in pairs:
        k = (p["a"], p["b"])
        truth[k] = "different" if p["label"] == "different" else orient.get(k, "unknown")
    ref_of = {ME._key(r): (r.get("refs") or {}).get("sportradar") for r in rows}
    part = {k: _split(ref_of[k[0]]) if v != "different" else _split(ref_of[k[0]] + ref_of[k[1]])
            for k, v in truth.items()}
    noref = [{**r, "refs": {}} for r in rows]
    train_keys = {x for k, s in part.items() if s == "train" and truth[k] != "different" for x in k}
    learn_rows = [r if ME._key(r) in train_keys else {**r, "refs": {}} for r in rows]

    def run(t3: bool, data: list[dict], store=None):
        old = config.MATCH_TIER3
        config.MATCH_TIER3 = t3
        try:
            t = time.perf_counter()
            res = ME.run_matcher(data, v2=True if t3 else None, store=store)
            return res, round(time.perf_counter() - t, 3)
        finally:
            config.MATCH_TIER3 = old

    sub = lambda s: {k: v for k, v in truth.items() if part[k] == s}
    out = {"rows": Counter(r["bookmaker"] for r in rows), "truth": Counter(truth.values()),
           "split": Counter(f"{part[k]}|{'neg' if v == 'different' else 'pos'}" for k, v in truth.items())}
    for name, t3 in (("legacy", False), ("tier3", True)):
        res, sec = run(t3, noref)
        out[name] = {"all": _score(rows, truth, res), "test": _score(rows, sub("test"), res),
                     "train": _score(rows, sub("train"), res), "sec": sec}
        res, _ = run(t3, rows)
        out[name + "_with_refs"] = _score(rows, truth, res)
    for f in workdir.glob("eval_registry.sqlite3*"):
        f.unlink()                            # každé hodnotenie začína s prázdnym registrom
    store = MatchStore(str(workdir / "eval_registry.sqlite3"))
    store.load()
    try:
        run(True, learn_rows, store)          # učenie: kotvy len pre train
        store.flush(10)
        out["learned"] = {"aliases": store.status()["aliases"],
                          "examples": sorted(f"{a['sport']}:{a['norm_name']}->{a['entity_id']}"
                                             for a in store._aliases.values())[:40],
                          "candidates": len(store.candidate_aliases())}
        res, sec = run(True, noref, store)
        out["tier3_learned"] = {"test": _score(rows, sub("test"), res),
                                "train_memorized": _score(rows, sub("train"), res), "sec": sec}
    finally:
        store.close()
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--keys", default="fortuna,tipos")
    ap.add_argument("--minutes", type=float, default=15.0)
    ap.add_argument("--every", type=float, default=60.0, help="kolo snímky a párovania (s)")
    ap.add_argument("--out", default=".")
    ap.add_argument("--no-match", action="store_true", help="len zber identít")
    ap.add_argument("--eval", nargs="+", default=None, metavar="SNAP",
                    help="len held-out hodnotenie zo snímok (žiadny zber), výsledok do --out/eval.json")
    args = ap.parse_args(argv)
    if args.eval:
        out = Path(args.out).resolve()
        out.mkdir(parents=True, exist_ok=True)
        rep = real_eval(load_rows(args.eval), out)
        (out / "eval.json").write_text(json.dumps(rep, ensure_ascii=False, indent=1, default=str))
        print(json.dumps({k: v for k, v in rep.items() if k != "learned"}, ensure_ascii=False, default=str))
        return 0
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    if (out / "state.json").exists() or (out / "sent.json").exists():
        raise SystemExit(f"{out}: vyzerá ako produkčný adresár (state.json/sent.json) – použi izolovaný")
    runtime.STATUS_FILE = out / "ingest_status.json"
    store = None
    if not args.no_match:
        from .match_store import MatchStore
        store = MatchStore(str(out / "match_registry.sqlite3"))
    runners = {k: runtime.runner(k) for k in args.keys.split(",") if k}
    end, next_cycle, n = time.time() + args.minutes * 60, 0.0, 0
    try:
        while time.time() < end:
            for r in runners.values():
                r.pump()
            if time.time() < next_cycle:
                time.sleep(1.0)
                continue
            next_cycle = time.time() + args.every
            now = time.time()
            rows = snapshot_rows(runners, now)
            with gzip.open(out / f"snap-{n:04d}.jsonl.gz", "wt", encoding="utf-8") as f:
                f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
            rec = {"cycle": n, "at": now, "fixtures": Counter(f"{r['bookmaker']}|{r['phase']}" for r in rows),
                   "by_sport": Counter(f"{r['bookmaker']}|{r['phase']}|{r['sport']}" for r in rows),
                   "adapters": {k: r.adapter.status() for k, r in runners.items()}}
            for live in (False, True):
                sources = [bridge.export(r.store, r.adapter.info.bookmaker, live, now)[0] for r in runners.values()]
                rec["events_" + ("live" if live else "pre")] = [len(s) for s in sources]
                if store is not None and sum(map(bool, sources)) >= 2:
                    rec["match_" + ("live" if live else "pre")] = run_matchers(sources, store)
            if store is not None:
                store.flush()
                rec["store"] = store.status()
            with open(out / "metrics.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
            log.info("kolo %d: %s", n, dict(rec["fixtures"]))
            n += 1
    finally:
        for r in runners.values():
            r.stop()
        if store is not None:
            store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
