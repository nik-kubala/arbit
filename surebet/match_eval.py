"""Vyhodnotenie párovania zápasov (WP0.2, WP0.6): identity, šedé páry, metriky, report.

  python -m surebet.match_eval identities -o identities.jsonl [--keys ...] [--synottip-root CESTA]
  python -m surebet.match_eval silver identities.jsonl -o pairs.jsonl
  python -m surebet.match_eval curated -o curated.jsonl   (štruktúra: {identities: [...], pairs: [...]})
  python -m surebet.match_eval blind identities.jsonl pairs.jsonl -o blind.txt
  python -m tools.pair_consistency pairs.jsonl --identities identities.jsonl
  python -m surebet.match_eval report -d názov=identity.jsonl,páry.jsonl ... -o report.json

Formáty (plán 11.2–11.3):
  identity.jsonl – jedna identita na riadok: bookmaker, fixture_id, phase, sport, league,
    competition_id, home, away, start (unix), start_real, refs (menný priestor -> ID).
  pairs.jsonl – {a, b} (kľúče "<bookmaker>:<fixture_id>"), label (same|same_swapped|different|unsure),
    source (ak chýba, „?“), labeller, note. Pre hodnotený pár musí byť verdikt aj zdroj jednoznačný.

Párovač sa tu volá len cez matcher.merge_sources / matcher.resolve (zmluva WP0.2). Nahrávky
iných vetiev (Synottip) sa čítajú v izolovanom podprocese, aby ich import neovplyvnil tento strom.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

from .models import Event, Quote, Resolution
from .pair_annotations import LABELS_SAME, AnnotationError, Pair, Verdict, jsonl_objects, pair_key, verdict_source

NOW = 1_800_000_000.0               # pevný čas – deterministické kurzy (párovač ceny ignoruje)
THREE_WAY = ("soccer", "icehockey", "basketball", "handball")   # hlavný trh s remízou

# Kľúče v `Fixture.extra`, ktoré sú ID zápasu tretej strany -> menný priestor (plán 5.4).
# Tipos `statistics_id` a Synottip `external_id` sú obe Sportradar ID (overené: 25 zhôd [M]).
EXTRA_REFS = {"statistics_id": "sportradar", "external_id": "sportradar", "sportradar_ids": "sportradar"}

# Dvojice stávkoviek, pre ktoré je rovnaký menný priestor ID overený (plán 13.3/2: inak [U]).
# Pozitíva (spoločné ID) sú overené samy osebe; negatíva (rôzne ID) vyžadujú známy priestor.
KNOWN_NS_PAIRS = {frozenset(("tipos", "synottip"))}

# --------------------------------------------------------------------------- štatistika (11.5)

def wilson(errors: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """Wilsonov 95 % interval pre podiel chýb errors/n; pri n == 0 (0, 1)."""
    if n <= 0:
        return 0.0, 1.0
    p = errors / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, c - h), min(1.0, c + h)


def zero_error_bound(n: int) -> float:
    """Horná hranica chyby pri n pozorovaniach bez jedinej chyby: ~3/n (95 %, plán 11.5)."""
    return 3.0 / n if n > 0 else 1.0


def rate_ci(errors: int, n: int, per: float = 1000.0) -> dict:
    """Miera chýb (errors/n)·per s intervalom; pri 0 chybách ~3/n hranica namiesto intervalu."""
    if n == 0:
        return {"rate": None, "ci_low": None, "ci_high": None, "n": 0}
    if errors == 0:
        return {"rate": 0.0, "ci_low": 0.0, "ci_high": round(per * zero_error_bound(n), 3),
                "bound": "3/n", "n": n}
    lo, hi = wilson(errors, n)
    return {"rate": round(per * errors / n, 3), "ci_low": round(per * lo, 3),
            "ci_high": round(per * hi, 3), "n": n}


def pairwise_counts(labels: dict[tuple[str, str], str], predicted: set[tuple[str, str]]) -> dict:
    """tp/fp/fn: `different` spojené = FP, `same*` nespojené = FN; `unsure` sa počíta len zvlášť."""
    tp = fp = fn = unsure_merged = 0
    for k, label in labels.items():
        hit = k in predicted
        if label in LABELS_SAME:
            tp, fn = (tp + 1, fn) if hit else (tp, fn + 1)
        elif label == "different":
            fp += hit
        elif label == "unsure":
            unsure_merged += hit
    return {"tp": tp, "fp": fp, "fn": fn, "unsure_merged": unsure_merged}


def prf(counts: dict) -> dict:
    tp, fp, fn = counts["tp"], counts["fp"], counts["fn"]
    p = tp / (tp + fp) if tp + fp else None
    r = tp / (tp + fn) if tp + fn else None
    f = 2 * p * r / (p + r) if p and r else None
    return {"precision": None if p is None else round(p, 4),
            "recall": None if r is None else round(r, 4),
            "f1": None if f is None else round(f, 4)}


def bcubed(clusters: list[list[str]], gold_pairs: dict[tuple[str, str], bool]) -> dict:
    """B-cubed presnosť a recall (Bagga–Baldwin) cez ohodnotené dvojice: presnosť váži
    správne spoločné dvojice nad všetkými ohodnotenými spoločnými, recall nad zlatými `same`.
    Neohodnotené dvojice nevplývajú do ani jednej zlatnice (riešenie riedkeho ohodnotenia)."""
    same = {k for k, v in gold_pairs.items() if v}
    diff = {k for k, v in gold_pairs.items() if not v}
    together: set[tuple[str, str]] = set()
    for cl in clusters:
        ids = sorted(cl)
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                together.add((ids[i], ids[j]))
    wrong = len(together & diff)
    right = len(together & same)
    missed = len(same - together)
    tot_p, tot_r = wrong + right, len(same)
    return {"precision": round(right / tot_p, 4) if tot_p else None,
            "recall": round((tot_r - missed) / tot_r, 4) if tot_r else None,
            "n_precision_pairs": tot_p, "n_gold_pairs": tot_r}


# ---------------------------------------------------------------------------- súborové I/O

def _atomic_write(path: Path, content: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def read_jsonl(path: Path | str) -> list[dict]:
    out = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out


def write_jsonl(path: Path | str, rows: list[dict]) -> None:
    _atomic_write(Path(path), "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))


def _key(row: dict) -> str:
    return f"{row['bookmaker']}:{row['fixture_id']}"


# --------------------------------------------------------------------------- identity (11.3)

def fixture_row(bookmaker: str, fx) -> dict | None:
    """Identita zo zmluvného zápasu adaptéra; None = bez mena alebo športu (nepárovateľné).
    `start_real`: adaptéry držia skutočný začiatok aj pre živé zápasy (plán 5.5)."""
    if not fx.sport or not fx.home or not fx.away:
        return None
    refs: dict[str, str] = {}
    extra = fx.extra or {}
    for k, ns in EXTRA_REFS.items():
        v = extra.get(k)
        if not v:
            continue
        refs[ns] = str(v[0] if isinstance(v, (list, tuple)) else v)
    return {"bookmaker": bookmaker, "fixture_id": str(fx.id),
            "phase": "live" if fx.live else "prematch",
            "sport": fx.sport, "league": fx.competition or "", "competition_id": fx.competition_id,
            "home": fx.home, "away": fx.away,
            "start": fx.start, "start_real": bool(fx.start), "refs": refs}


def _merge_recordings(rows: list[tuple[str, list]]) -> list:
    """Zápas s rovnakým ID z viacerých nahrávok: nechá najnovší (LIVE > prematch)."""
    newest: dict[str, object] = {}
    for _label, fixtures in rows:
        for fx in fixtures:
            cur = newest.get(fx.id)
            if cur is None or (fx.live, fx.confirmed_at) >= (cur.live, cur.confirmed_at):
                newest[fx.id] = fx
    return list(newest.values())


def _recorded_rows(key: str) -> list:
    """[(nahrávka, [Fixture])] adaptéra z tejto vetvy."""
    import importlib
    return importlib.import_module(f"surebet.bookmakers.{key}.tests").recorded()


def _foreign_rows(root: Path, key: str = "synottip") -> list[dict]:
    """Identity adaptéra, ktorý žije v inej pracovnej vetve: izolovaný podproces s PYTHONPATH
    danej vetvy (čítanie nahrávok, žiadny vplyv na importy tohto stromu). Vracia hotové riadky."""
    script = (
        "import json, sys\n"
        "from surebet.bookmakers." + key + ".tests import recorded\n"
        "REFS = {'statistics_id': 'sportradar', 'external_id': 'sportradar', 'sportradar_ids': 'sportradar'}\n"
        "newest = {}\n"
        "for _label, fixtures in recorded():\n"
        "    for fx in fixtures:\n"
        "        cur = newest.get(str(fx.id))\n"
        "        keep = cur is None or (fx.live, fx.confirmed_at) >= (cur[0], cur[1])\n"
        "        if keep and fx.sport and fx.home and fx.away:\n"
        "            refs = {}\n"
        "            for k, ns in REFS.items():\n"
        "                v = (fx.extra or {}).get(k)\n"
        "                if v:\n"
        "                    refs[ns] = str(v[0] if isinstance(v, (list, tuple)) else v)\n"
        "            newest[str(fx.id)] = (bool(fx.live), float(fx.confirmed_at), {\n"
        "                'bookmaker': '" + key + "', 'fixture_id': str(fx.id),\n"
        "                'phase': 'live' if fx.live else 'prematch', 'sport': fx.sport,\n"
        "                'league': fx.competition or '', 'competition_id': fx.competition_id,\n"
        "                'home': fx.home, 'away': fx.away, 'start': fx.start,\n"
        "                'start_real': bool(fx.start), 'refs': refs})\n"
        "for row in newest.values():\n"
        "    print(json.dumps(row[2], ensure_ascii=False))\n")
    env = {**os.environ, "PYTHONPATH": str(Path(root))}
    out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True,
                         env=env, check=True, cwd=str(Path(root)))
    return [json.loads(line) for line in out.stdout.splitlines() if line.strip()]


def collect_identities(keys: list[str], synottip_root: str | None = None) -> list[dict]:
    """Identity zo záznamov adaptérov z tejto vetvy + (voliteľne) Synottip z inej vetvy."""
    rows = []
    for key in keys:
        if key == "synottip" and synottip_root:
            rows.extend(_foreign_rows(Path(synottip_root)))
        else:
            mapper = fixture_row
            for fx in _merge_recordings(_recorded_rows(key)):
                r = mapper(key, fx)
                if r:
                    rows.append(r)
    rows.sort(key=lambda r: (r["bookmaker"], r["fixture_id"]))
    return rows


# --------------------------------------------------------------------------- šedé páry (11.2)

def silver_pairs(identities: list[dict], time_window_min: int = 15,
                negative_book_pairs: set[frozenset] | None = None) -> list[dict]:
    """Pozitívy: spoločné menované ID tretej strany (same). Ťažké negatívy: rovnaký šport,
    začiatok v okne ±time_window_min, obe strany majú ID v overenom mennom priestore a
    nerovnajú sa, spoločný token mena (different). Bez ID na aspoň jednej strane pár nie je
    ani pozitívum, ani negatívum – šedý súbor labeluje len to, čo je ID dokázané."""
    negative_book_pairs = negative_book_pairs or KNOWN_NS_PAIRS
    by_id: dict[tuple, list[int]] = defaultdict(list)
    for i, r in enumerate(identities):
        for ns, v in (r["refs"] or {}).items():
            by_id[(ns, str(v))].append(i)

    def ok_ns_pair(a: dict, b: dict) -> bool:
        """Negatívum len medzi stávkovkami s overeným rovnakým menným priestorom."""
        for pair in negative_book_pairs:
            if a["bookmaker"] in pair and b["bookmaker"] in pair:
                return True
        return False

    def ids(r: dict) -> set[tuple]:
        return {(ns, str(v)) for ns, v in (r["refs"] or {}).items()}

    def shared_token(a: dict, b: dict) -> bool:
        return (bool(set(str(a["home"]).lower().split()) & set(str(b["home"]).lower().split()))
                or bool(set(str(a["away"]).lower().split()) & set(str(b["away"]).lower().split())))

    pairs: list[dict] = []
    seen: set[tuple] = set()

    def emit(a: int, b: int, label: str, note: str) -> None:
        ka, kb = _key(identities[a]), _key(identities[b])
        key = tuple(sorted((ka, kb)))
        if key in seen or identities[a]["bookmaker"] == identities[b]["bookmaker"]:
            return
        seen.add(key)
        pairs.append({"a": key[0], "b": key[1], "label": label,
                      "source": "silver", "labeller": "auto", "note": note})

    for group in by_id.values():                    # pozitíva: spoločné ID
        for x in range(len(group)):
            for y in range(x + 1, len(group)):
                emit(group[x], group[y], "same", "shared third-party id")

    step = time_window_min * 60                    # negatíva: šport × časové okno
    for si, r in enumerate(identities):
        if not r.get("start"):
            continue
        for sj in range(si + 1, len(identities)):  # shortcut: O(n²) len cez rovnaký šport a okno
            s = identities[sj]
            if s["bookmaker"] == r["bookmaker"] or s["sport"] != r["sport"] or not s.get("start"):
                continue
            if abs(r["start"] - s["start"]) > step or not shared_token(r, s):
                continue
            ia, ib = ids(r), ids(s)
            if ia and ib and not (ia & ib) and ok_ns_pair(r, s):
                emit(si, sj, "different", "same sport/time/token, different id")
    pairs.sort(key=lambda p: (p["a"], p["b"]))
    return pairs


# ----------------------------------------------------------------- beh aktuálneho párovača

def event_from_identity(row: dict, idx: int | None = None) -> Event:
    """Event z identity: hlavný trh s cenovými značkami. Párovač ceny ignoruje, ale
    jedinečné ceny podľa (kľúč, strana) umožnia zistiť orientáciu po zlúčení (WP0.6)."""
    from datetime import datetime, timezone
    if idx is None:
        idx = abs(hash(_key(row))) % 8000
    book = row["bookmaker"]
    ev = Event(id=_key(row), sport=row["sport"], league=row.get("league") or "",
               home=row["home"], away=row["away"],
               start=datetime.fromtimestamp(row["start"] or NOW, tz=timezone.utc),
               live=row["phase"] == "live", competition_id=row.get("competition_id"))
    ev.refs = dict(row.get("refs") or {})          # contract: refs sa prenášajú (WP0.2)
    ev.start_real = bool(row.get("start_real"))    # schéma záznamu identít (recenzia #17)
    ev.score = row.get("score")                    # LIVE: replay kontrol skóre
    ev.clock = row.get("clock")
    ph = round(1.10 + idx / 10_000.0, 6)           # domáci kurz = značka (idx, home)
    pa = round(3.10 + idx / 10_000.0, 6)           # hostia = značka (idx, away)
    ev.add_quote("h2h", "home", Quote(book, ph, ref=row["fixture_id"], updated=NOW))
    if row["sport"] in THREE_WAY:
        ev.add_quote("h2h", "draw", Quote(book, 3.72, ref=row["fixture_id"], updated=NOW))
    ev.add_quote("h2h", "away", Quote(book, pa, ref=row["fixture_id"], updated=NOW))
    if row["sport"] == "soccer":
        ev.add_quote("totals_2.5", "over", Quote(book, 1.90, ref=row["fixture_id"], updated=NOW))
        ev.add_quote("totals_2.5", "under", Quote(book, 1.90, ref=row["fixture_id"], updated=NOW))
    return ev


def run_matcher(identities: list[dict], neutralize_phase: bool = False,
                 v2: bool | None = None, store=None) -> Resolution:
    """Aktuálny párovač nad identitami: jeden zdroj na stávkovku. Používa `matcher.resolve`
    (nová zmluva), ak existuje, inak `merge_sources` – volajúci sa o rozdiel nestará.
    `neutralize_phase`: všetky zápasy ako prematch. Nahrávky rôznych adaptérov sú z rôznych
    dní, takže rovnaký zápas je u jedného live a u druhého prematch; párovač ich (správne)
    nespája – na meranie identity sa fáza zneutralizuje (rovnako ako v plánu 5.4 [M]).
    `v2`: None = výrobná defaultna konfigurácie; True = pravidlá v2, ktorými boli zlaté
    prípady kurátorované (test_matcher_near beží s v2=True).
    `store` (WP2.B3): MatchStore s aliasmi – v hodnotení sa použijú ako dôkaz E4."""
    from . import matcher
    if neutralize_phase:
        identities = [{**r, "phase": "prematch", "live": False} for r in identities]
    idx = {k: i for i, k in enumerate(sorted({_key(r) for r in identities}))}
    by_book: dict[str, list[Event]] = defaultdict(list)
    for row in identities:
        by_book[row["bookmaker"]].append(event_from_identity(row, idx[_key(row)]))
    sources = [by_book[b] for b in sorted(by_book)]
    if hasattr(matcher, "resolve"):
        params = resolve_params()
        kw = {k: v for k, v in (("v2", v2), ("store", store)) if k in params}
        return matcher.resolve(sources, **kw)
    return Resolution(confirmed=matcher.merge_sources(sources, v2=v2))


def resolve_params() -> set:
    """Parametre matcher.resolve – zmluva sa sleduje, staré agenti nezlyhajú (WP2.0)."""
    import inspect
    from . import matcher
    if not hasattr(matcher, "resolve"):
        return set()
    try:
        return set(inspect.signature(matcher.resolve).parameters)
    except (TypeError, ValueError):
        return set()


def shadow_report(identities: list[dict], neutralize_phase: bool = False) -> dict:
    """WP2.0: rozdiel aktívneho párovania (fáza 1, MATCH_TIER3=0) a vrstvy 3 (tieň).
    Porovnáva POTVRDENÉ skupiny (členstvo) a rozdiely vrstvy 3 z `Resolution.decisions`
    (outcome shadow_tier3_*). Párovanie nemení; tieň zapne len počas reportu."""
    from unittest.mock import patch
    with patch("surebet.config.MATCH_TIER3_SHADOW", True):
        res = run_matcher(identities, neutralize_phase, None)
    clusters = sorted(tuple(sorted(c)) for c in cluster_membership(res))
    diffs = [d for d in res.decisions if str(d.get("outcome", "")).startswith("shadow_tier3_")]
    return {"n_identities": len(identities),
            "active_groups": len(clusters),
            "tier3_shadow_diffs": len(diffs),
            "tier3_would_split": sorted({f"{d['a']}|{d['b']}" for d in diffs
                                         if d.get("evidence", {}).get("active")})[:200],
            "tier3_would_join": sorted({f"{d['a']}|{d['b']}" for d in diffs
                                        if d["outcome"] == "shadow_tier3_match"})[:200],
            "clusters": [list(c) for c in clusters[:50]]}


def resolve_takes_v2() -> bool:
    """Zmluva `resolve(sources, threshold, time_tol, v2)` – ak iný agent práve mení signatúru,
    vraciame False a v2 sa pre nicely stratí (merge_sources ho pozná vždy)."""
    import inspect
    from . import matcher
    if not hasattr(matcher, "resolve"):
        return False
    try:
        return "v2" in inspect.signature(matcher.resolve).parameters
    except (TypeError, ValueError):
        return False


def cluster_membership(res: Resolution) -> list[list[str]]:
    """Zdrojové kľúče "<bookmaker>:<fixture_id>" v každej potvrdenj skupine: z ref kurzu
    (každá identita má kurz s ref = fixture_id), párov používa id prvého člena inak."""
    clusters = []
    for ev in res.confirmed:
        ids = {f"{q.bookmaker}:{q.ref}" for outcomes in ev.markets.values()
               for quotes in outcomes.values() for q in quotes
               if q.ref is not None}
        if not ids:
            ids = {ev.id}
        clusters.append(sorted(ids))
    return clusters


def _side_map(res: Resolution) -> dict[str, dict[str, str]]:
    """Strana domáceho kurzu každého člena skupiny po zlúčení: cenová značka z event_from_identity
    (domáci kurz < 2.0); pri `swapped` zlúčení _swap_sides kurz presunie na `away` stranu trhu."""
    out: dict[str, dict[str, str]] = {}
    for ev in res.confirmed:
        sides: dict[str, str] = {}
        for outcome, quotes in (ev.markets.get("h2h") or {}).items():
            for q in quotes:
                if q.ref is not None and q.price < 2.0:   # domáci kurz = značka
                    sides[f"{q.bookmaker}:{q.ref}"] = outcome
        out[ev.id] = sides
    return out


def evaluate(identities: list[dict], pairs: list[dict], neutralize_phase: bool = False,
             v2: bool | None = None, store=None) -> dict:
    """Metriky aktuálneho párovača nad identitami a ohodnotenými pármi (plán 11.5).
    Neznáme konce ostávajú mimo hodnotenia. Rozporné anotácie vyžadujú ručné rozhodnutie.
    store (WP2.B3): register aliasov – alias-equal E4 dôkaz v párovači."""
    by_key = {_key(r): r for r in identities}
    annotations: dict[Pair, Verdict] = {}
    for row in pairs:
        key = pair_key(row)
        if key[0] not in by_key or key[1] not in by_key:
            continue
        value = verdict_source(row)
        if annotations.setdefault(key, value) != value:
            raise AnnotationError("Nejednoznačné anotácie. Skontrolujte ich cez tools.pair_consistency "
                                  "a ručne určte jeden verdikt a zdroj pre každý pár.")

    labels: dict[Pair, str] = {}
    by_source: dict[str, dict[Pair, str]] = defaultdict(dict)
    for key, (label, source) in sorted(annotations.items()):
        labels[key] = label
        by_source[source][key] = label

    res = run_matcher(identities, neutralize_phase, v2, store)
    clusters = cluster_membership(res)
    predicted = {tuple(sorted((clusters[i][x], clusters[i][y])))
                 for i in range(len(clusters))
                 for x in range(len(clusters[i])) for y in range(x + 1, len(clusters[i]))}

    # orientácia: rovnaká strana domáceho kurzu oboch členov v zlúčenom zápase
    side_by_event = _side_map(res)
    orient: dict[tuple[str, str], str] = {}
    for ev in res.confirmed:
        sides = side_by_event.get(ev.id, {})
        keys = sorted(sides)
        for i in range(len(keys)):
            for j in range(i + 1, len(keys)):
                orient[(keys[i], keys[j])] = "same" if sides[keys[i]] == sides[keys[j]] else "swapped"

    def counts(sub: dict) -> dict:
        return pairwise_counts(sub, predicted)

    def stratum(sub: dict, name: str) -> dict:
        c = counts(sub)
        gold = {k: v in LABELS_SAME for k, v in sub.items() if v != "unsure"}
        silent = sorted(list(k) for k, v in sub.items()
                        if v in LABELS_SAME and k not in predicted
                        and k not in _provisional_keys(res))
        return {"label": name, "n_pairs": len(sub), "labels": dict(sorted(Counter(sub.values()).items())),
                "pairwise": prf(c) | c, "false_merge_per_1000": rate_ci(c["fp"], c["tp"] + c["fp"]),
                "b3": bcubed(clusters, gold),
                "orientation": _orientation_metrics(sub, orient),
                "provisional_groups": len(getattr(res, "provisional", []) or []),
                "provisional_rate": _rate(getattr(res, "provisional", []) or [], res.confirmed),
                "silent_loss": silent}

    out = {"n_identities": len(identities), "by_bookmaker": dict(sorted(Counter(
              r["bookmaker"] for r in identities).items())),
           "by_sport": dict(sorted(Counter(r["sport"] for r in identities).items())),
           "overall": stratum(labels, "all"),
           "by_source": {src: stratum(sub, src) for src, sub in sorted(by_source.items())},
           "breakdowns": {}}

    # členenie: šport × dvojica stávkoviek × fáza (11.5)
    def cells(filter_fn) -> dict:
        groups: dict[tuple, dict] = defaultdict(dict)
        for k, v in labels.items():
            if v == "unsure":
                continue
            groups[filter_fn(k)][k] = v
        return {str(cell): prf(counts(sub)) | counts(sub) for cell, sub in sorted(groups.items())}

    out["breakdowns"]["by_sport"] = cells(lambda k: by_key[k[0]]["sport"])
    out["breakdowns"]["by_bookmaker_pair"] = cells(
        lambda k: "+".join(sorted({by_key[k[0]]["bookmaker"], by_key[k[1]]["bookmaker"]})))
    out["breakdowns"]["by_phase"] = cells(lambda k: by_key[k[0]]["phase"])
    # Rozhodovacia úroveň sa zatiaľ určuje podľa zdroja anotácie.
    out["breakdowns"]["by_decision_tier"] = cells(lambda k: annotations[k][1])
    return out


def _provisional_keys(res: Resolution) -> set[tuple[str, str]]:
    """Kľúče dvojíc, ktoré sa aspoň objavili v nejakej neistej hypotéze."""
    keys: set[tuple[str, str]] = set()
    for g in getattr(res, "provisional", []) or []:
        mem = sorted(g.members)
        for i in range(len(mem)):
            for j in range(i + 1, len(mem)):
                keys.add((mem[i], mem[j]))
    return keys


def _rate(numer: list, denom: list) -> float | None:
    return round(len(numer) / len(denom), 4) if denom else None


def _orientation_metrics(labels: dict[tuple[str, str], str],
                         orient: dict[tuple[str, str], str]) -> dict:
    n = ok = 0
    wrong = []
    for k, label in labels.items():
        if label not in LABELS_SAME:
            continue
        n += 1
        got = orient.get(k)
        if (label == "same" and got == "same") or (label == "same_swapped" and got == "swapped"):
            ok += 1
        else:
            wrong.append({"pair": list(k), "label": label, "got": got})
    return {"n": n, "correct": ok, "pct": round(100 * ok / n, 2) if n else None,
            "wrong": wrong[:50]}


# --------------------------------------------------------------------------- slepé ohodnotenie

def blind_export(identities: list[dict], pairs: list[dict]) -> str:
    """Dvojice pre človeka: obe identity vedľa seba, bez verdiktu párovača (11.3 krok 2)."""
    by_key = {_key(r): r for r in identities}
    out = []
    for i, p in enumerate(pairs):
        ra, rb = by_key.get(p["a"]), by_key.get(p["b"])
        if ra is None or rb is None:
            continue
        out.append(f"#{i}  {p.get('source', '')}\n"
                   f"  A {ra['sport']} · {ra['home']} – {ra['away']} · {ra.get('league', '')} "
                   f"· start {ra['start']} · {ra['phase']}\n"
                   f"  B {rb['sport']} · {rb['home']} – {rb['away']} · {rb.get('league', '')} "
                   f"· start {rb['start']} · {rb['phase']}\n"
                   f"  verdikt: same / same_swapped / different / unsure: ______\n")
    return "\n".join(out) + ("\n" if out else "")


def stratified_sample(identities: list[dict], pairs: list[dict], per_cell: int = 10,
                      seed: int = 0) -> list[dict]:
    """Vzorka podľa športu × dvojice stávkoviek × rozhodovacej úrovne (11.3 krok 1);
    úroveň = zdroj páru (silver/gold/adversarial…), kým skutočné tiery párovača nebudú
    merateľné (rozhodnutia získava resolver až vo WP2)."""
    import random
    rng = random.Random(seed)
    by_key = {_key(r): r for r in identities}
    cells = defaultdict(list)
    for p in pairs:
        ra, rb = by_key.get(p["a"]), by_key.get(p["b"])
        if ra is None or rb is None:
            continue
        cells[(ra["sport"], "+".join(sorted({ra["bookmaker"], rb["bookmaker"]})),
               p.get("source", "?"))].append(p)
    out = []
    for cell in sorted(cells):
        group = sorted(cells[cell], key=lambda p: (p["a"], p["b"]))
        rng.shuffle(group)
        out.extend(group[:per_cell])
    return out


# ------------------------------------------------------ zlatý súbor z kurátorovaných testov (11.1)

def curated_gold() -> tuple[list[dict], list[dict]]:
    """Počiatočný zlatý súbor z existujúcich testov párovača (plán 11.2 „seed gold“):
    test_matcher_near.P (T/F), test_match_pairs_1212.PairTests (same/differ),
    test_matcher_age.AgeTeams (same/different podľa druhu asertcie) a prípady orientácie
    z test_orientation. Každý pár dostane vlastný (izolovaný) čas, aby sa zlaté prípady
    navzájom nezlúčili. Vracia (identity, páry)."""
    import unittest as _ut
    from datetime import datetime, timezone

    identities: list[dict] = []
    pairs: list[dict] = []
    base = datetime(2030, 1, 1, tzinfo=timezone.utc).timestamp()

    def add_pair(sport: str, a: tuple[str, str], b: tuple[str, str], dt_min: int, label: str,
                 src: str, note: str = "") -> None:
        i = len(pairs)
        ids = []
        for book, home, away in (("gold_A", *a), ("gold_B", *b)):
            identities.append({"bookmaker": book, "fixture_id": f"p{i}", "phase": "prematch",
                               "sport": sport, "league": "", "competition_id": None,
                               "home": home, "away": away,
                               "start": base + i * 86_400 + (dt_min * 60 if book == "gold_B" else 0),
                               "start_real": True, "refs": {}})
            ids.append(f"{book}:p{i}")
        pairs.append({"a": ids[0], "b": ids[1], "label": label,
                      "source": src, "labeller": "curated", "note": note})

    # 1) test_matcher_near: (T/F, šport, dt_min, A, B) – OPEN prípady sú zatiaľ vyriešené aliasom
    from . import test_matcher_near as near
    for lab, sport, dt, aname, bname in near.P:
        if aname in near.OPEN:
            continue
        ah, aa = [x.strip() for x in aname.split("–")]
        bh, ba = [x.strip() for x in bname.split("–")]
        add_pair(sport, (ah, aa), (bh, ba), dt, "same" if lab == "T" else "different",
                 "gold:test_matcher_near", f"dt={dt} min")

    # 2) test_match_pairs_1212: zachytenie párov prekrytím same/differ
    from . import test_match_pairs_1212 as pairs_mod
    captured: list[tuple[str, tuple, tuple, int, str]] = []

    class _Recorder(pairs_mod.PairTests):
        def same(self, a, b, minutes=0, sport="soccer"):
            captured.append(("same", a, b, minutes, sport))

        def differ(self, a, b, minutes=0, sport="soccer"):
            captured.append(("different", a, b, minutes, sport))

    rec = _Recorder("test_aliases")
    for name in sorted(dir(_Recorder)):
        if name.startswith("test_"):
            try:
                getattr(rec, name)()
            except Exception:                      # nové asertcie netreba – páry sú zachytené
                pass
    for label, a, b, minutes, sport in captured:
        add_pair(sport, tuple(a), tuple(b), minutes, label, "gold:test_match_pairs_1212",
                 f"dt={minutes} min")

    # 3) test_matcher_age: asertcie interpretované ako label (assertIsNone=different,
    #    assertEqual(...,\"same\")=same). rel() je globálna funkcia modulu – nahradíme ju záznamom.
    from . import test_matcher_age as age_mod
    age_pairs: list[tuple[tuple, tuple, int, str]] = []
    last: list = []
    orig_rel = age_mod.rel
    orig_is_none, orig_equal = _ut.TestCase.assertIsNone, _ut.TestCase.assertEqual

    def _rel(a, b, v2, dt=0):
        last.append((tuple(a), tuple(b), dt))
        return "RECORDED"

    def _is_none(self, obj, msg=None):
        if obj == "RECORDED" and last:
            a, b, dt = last.pop()
            age_pairs.append((a, b, dt, "different"))

    def _equal(self, obj, expected, msg=None):
        if obj == "RECORDED" and expected == "same" and last:
            a, b, dt = last.pop()
            age_pairs.append((a, b, dt, "same"))

    age_mod.rel = _rel
    _ut.TestCase.assertIsNone, _ut.TestCase.assertEqual = _is_none, _equal
    try:
        for name in sorted(dir(age_mod.AgeTeams)):
            if name.startswith("test_"):
                try:
                    getattr(age_mod.AgeTeams(name), name)()
                except Exception:
                    pass
    finally:
        age_mod.rel = orig_rel
        _ut.TestCase.assertIsNone, _ut.TestCase.assertEqual = orig_is_none, orig_equal
    for a, b, dt, label in age_pairs:
        add_pair("soccer", a, b, dt, label, "gold:test_matcher_age", f"dt={dt} min, v1 aj v2")

    # 4) orientácia z test_orientation (slepé prípady): predpoklad rovnakého zápasu je daný
    #    kurátorom; label nesie očakávanú orientáciu.
    for ah, aa, bh, ba, label in (
            ("Rakúsko Ž", "Japonsko Ž", "Japonsko", "Rakúsko", "same_swapped"),
            ("Japonsko Ž", "Rakúsko Ž", "Japonsko", "Rakúsko", "same"),
            ("Sparta Praha", "Slavia Praha", "Sparta Praha", "Slavia Praha", "same"),
            ("Slavia Praha", "Sparta Praha", "Sparta Praha", "Slavia Praha", "same_swapped"),
            ("Bayern München", "Dortmund", "Borussia Dortmund", "Bayern Munich", "same_swapped")):
        add_pair("icehockey" if "Hokej" in ah else "soccer", (ah, aa), (bh, ba), 0, label,
                 "gold:test_orientation", "orientácia")
    return identities, pairs


# ------------------------------------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m surebet.match_eval",
                                description="Nástroje na vyhodnotenie párovania (WP0.2)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("identities", help="export identít z nahrávok adaptérov")
    p.add_argument("-o", "--out", type=Path, required=True)
    p.add_argument("--keys", default="bet365,fortuna,tipos,tipsport",
                   help="adaptéry v tejto vetve, čiarkou oddelené")
    p.add_argument("--synottip-root", default=None,
                   help="koreň vetvy so synottip adaptérom (čítané podprocesom)")

    p = sub.add_parser("silver", help="šedé páry z identít")
    p.add_argument("identities", type=Path)
    p.add_argument("-o", "--out", type=Path, required=True)
    p.add_argument("--window", type=int, default=15, help="časové okno ťažkých negatív (min)")

    p = sub.add_parser("curated", help="zlatý súbor z kurátorovaných testov -> jeden JSONL súbor")
    p.add_argument("-o", "--out", type=Path, required=True)

    p = sub.add_parser("blind", help="export dvojíc na slepé ohodnotenie")
    p.add_argument("identities", type=Path)
    p.add_argument("pairs", type=Path)
    p.add_argument("-o", "--out", type=Path, required=True)
    p.add_argument("--sample", type=int, default=0,
                   help="vrstvená vzorka (šport × stávkovky × fáza), 0 = všetky")

    p = sub.add_parser("report", help="metriky párovača (11.5)")
    p.add_argument("-d", "--data", action="append", default=[], metavar="NÁZOV=identity.jsonl,páry.jsonl")
    p.add_argument("-o", "--out", type=Path, required=True)
    p.add_argument("--neutralize-phase", action="store_true",
                   help="hodnotiť s fázu zneutralizovanou (nahrávky z rôznych dní, plán 5.4)")
    p.add_argument("--v2", action="store_true", help="pravidlá párovania v2 (MATCH_V2=1)")
    p.add_argument("--store", default=None,
                   help="register aliasov (WP2.B3): match_registry.sqlite3 – alias-E4 dôkaz")


    p = sub.add_parser("shadow", help="WP2.0: rozdiel aktívneho párovania a vrstvy 3 (tieň)")
    p.add_argument("identities", type=Path, help="identity.jsonl (nahrávky/zlato)")
    p.add_argument("-o", "--out", type=Path, required=True)
    p.add_argument("--neutralize-phase", action="store_true",
                   help="všetky zápasy ako prematch (nahrávky z rôznych dní)")

    a = ap.parse_args(argv)
    if a.cmd == "identities":
        keys = [k.strip() for k in a.keys.split(",") if k.strip()]
        rows = collect_identities(keys, a.synottip_root)
        write_jsonl(a.out, rows)
        print(f"Identít: {len(rows)} "
              f"({', '.join(f'{b} ×{n}' for b, n in sorted(Counter(r['bookmaker'] for r in rows).items()))})")
        return 0
    if a.cmd == "shadow":
        report = shadow_report(read_jsonl(a.identities), a.neutralize_phase)
        _atomic_write(a.out, json.dumps(report, ensure_ascii=False, indent=1))
        print(json.dumps(report, ensure_ascii=False, indent=1))
        return 0
    if a.cmd == "silver":
        rows = read_jsonl(a.identities)
        pairs = silver_pairs(rows, a.window)
        write_jsonl(a.out, pairs)
        print(f"Šedých párov: {len(pairs)} "
              f"({', '.join(f'{l} ×{n}' for l, n in sorted(Counter(p['label'] for p in pairs).items()))})")
        return 0
    if a.cmd == "curated":
        identities, pairs = curated_gold()
        _atomic_write(a.out, json.dumps({"identities": identities, "pairs": pairs},
                                        ensure_ascii=False, indent=1))
        print(f"Zlatých identít: {len(identities)}, párov: {len(pairs)} "
              f"({', '.join(f'{s}: {n}' for s, n in sorted(Counter(p['source'] for p in pairs).items()))})")
        return 0
    if a.cmd == "blind":
        identities, pairs = read_jsonl(a.identities), read_jsonl(a.pairs)
        if a.sample:
            pairs = stratified_sample(identities, pairs, a.sample)
        _atomic_write(a.out, blind_export(identities, pairs))
        print(f"Slepých dvojíc: {len(pairs)} -> {a.out}")
        return 0
    if a.cmd == "report":
        report: dict = {}
        store = None
        if getattr(a, "store", None):
            from .match_store import MatchStore
            store = MatchStore(path=str(a.store))
            store.load()
        try:
            for spec in a.data:
                name, files = spec.split("=", 1)
                idf, pf = (Path(x) for x in files.split(",", 1))
                with pf.open("rb") as stream:
                    pairs = [row for _, row in jsonl_objects(stream)]
                report[name] = evaluate(read_jsonl(idf), pairs, a.neutralize_phase, a.v2, store)
        except AnnotationError as exc:
            ap.error(str(exc))
        finally:
            if store is not None:
                store.close()
        _atomic_write(a.out, json.dumps(report, ensure_ascii=False, indent=1))
        print(json.dumps(report, ensure_ascii=False, indent=1))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
