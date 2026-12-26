"""Obsluha zberu cez adaptéry stávkoviek.

  python -m surebet.ingestion list                       registrované adaptéry
  python -m surebet.ingestion status [--json]            pokrytie, stav zdrojov a dôvody vyradenia (ingest_status.json)
  python -m surebet.ingestion serve                      zber adaptérov z BOOKMAKERS v tomto procese + export /odds/v1
  python -m surebet.ingestion explain <kľúč> <zápas>     prečo trhy zápasu (ne)idú do arbitráže; číta bežiaci export
  python -m surebet.ingestion evidence <kľúč> [--json]   pokrytie zaznamenaných dát stávkovky (tabuľky do COVERAGE.md)
  python -m surebet.ingestion eval <príkaz match_eval>    vyhodnotenie párovania: identities/silver/curated/blind/report

`status` končí kódom 1, ak niektorý zdroj hlási problém (nepoužiteľný zdroj, medzera, neúplné pokrytie).
"""
from __future__ import annotations

import argparse
import importlib
import json
import logging
import sys
import time
from pathlib import Path

from . import bridge, evidence, registry, runtime, wire
from .store import OddsStore


def _list() -> int:
    for key, info in sorted(registry.infos().items()):
        modes = "+".join(m for m, on in (("PREMATCH", info.prematch), ("LIVE", info.live)) if on)
        print(f"{key:12} {info.bookmaker:14} rodina {info.family:10} {modes:14} {info.site}")
        if info.replaces:
            print(f"{'':12} nahrádza: {', '.join(info.replaces)}")
    for key, reason in registry.discovery_errors().items():
        print(f"{key:12} INFO nedostupné ({reason})")
    return int(bool(registry.discovery_errors()))


def _top(counter: dict, n: int = 8) -> str:
    return ", ".join(f"{k} ×{v}" for k, v in sorted(counter.items(), key=lambda kv: -kv[1])[:n]) or "–"


def _status(path: Path, as_json: bool) -> int:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        print(f"{path}: nedá sa prečítať ({e}). Beží scanner alebo `serve` s BOOKMAKERS v tomto adresári?")
        return 2
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    bad = False
    age = time.time() - data.get("updated", 0)
    if not as_json:
        print(f"Stav spred {age:.0f} s ({path})")
    if age > 4 * runtime.STATUS_EVERY_SEC:
        bad = True
        print("  PROBLÉM: stavový súbor sa neobnovuje – proces zberu nebeží")
    for key, st in sorted(data.get("bookmakers", {}).items()):
        if not st["coverage"]:
            bad = True
        if as_json:
            bad = bad or any(c["problems"] for c in st["coverage"])
            continue
        print(f"\n{key} ({st['bookmaker']}), chyby collect(): {st['collect_errors']}")
        if not st["coverage"]:
            print("  PROBLÉM: adaptér zatiaľ neposlal žiadnu dávku")
        for c in st["coverage"]:
            got = c["collected"]
            print(f"  zdroj {c['source']}: {'použiteľný' if c['usable'] else 'NEPOUŽITEĽNÝ'} ({c['state']}), "
                  f"športy {got['sports']}, súťaže {got['competitions']}, zápasy {got['fixtures']}, "
                  f"trhy {got['markets']} (so sémantikou {c['classified_markets']}), "
                  f"výbery {got['selections']} (v ponuke {got['offered']})")
            if c["declared"] is not None:
                print(f"    známy rozsah: {c['declared']}, čaká: {c['pending']}, "
                      f"úplný prechod: {c['discovery_complete']}")
            if c["confirmed_age"]:
                print(f"    vek potvrdenia: medián {c['confirmed_age']['median']} s, max {c['confirmed_age']['max']} s")
            for p in c["problems"]:
                bad = True
                print(f"    PROBLÉM: {p}")
        for mode, r in sorted(st["export"].items()):
            print(f"  arbitráž {mode}: {r['events']}/{r['fixtures']} zápasov, "
                  f"{r['markets_exported']}/{r['markets']} trhov, {r['quotes']} kurzov")
            print(f"    vyradené zápasy: {_top(r['fixture_rejections'])}")
            print(f"    vyradené trhy: {_top(r['market_rejections'])}")
            if r["unmapped_sports"]:
                print(f"    športy bez mapovania: {_top(r['unmapped_sports'])}")
            if r["unclassified"]:
                print(f"    najčastejšie trhy bez sémantiky: {_top(r['unclassified'], 5)}")
    return 1 if bad else 0


def _serve(host: str, port: int, token: str, keys: list[str]) -> int:
    from ..bookmaker_config import load_bookmaker_config

    central = load_bookmaker_config()
    disabled = [key for key in keys if not central.permits_adapter(key)]
    if disabled:
        print(f"Vypnuté v bookmakers.json: {', '.join(disabled)}")
        keys = [key for key in keys if key not in disabled]
    if not keys:
        print("BOOKMAKERS je prázdne – nie je čo zbierať.")
        return 2
    runners = runtime.available_runners(keys)
    if not runners:
        print("Nie je dostupný žiadny povolený adaptér.")
        return 2
    keys = [r.adapter.info.key for r in runners]
    wire.serve(runtime.STORE, host, port, token, boost=runtime.boost_local, refresh=runtime.refresh_local)
    print(f"Zber {', '.join(keys)}; export na http://{host}:{port}{wire.PREFIX}sources (Ctrl+C ukončí)")
    try:
        while True:
            for r in runners:
                r.pump()
            runtime.write_status(time.time())
            time.sleep(1)
    except KeyboardInterrupt:
        return 0
    finally:
        for r in runners:
            r.stop()


def _explain(key: str, fixture_id: str, url: str, token: str) -> int:
    info = registry.infos().get(key)
    if info is None:
        print(f"Neznámy adaptér {key!r} (dostupné: {', '.join(sorted(registry.infos()))})")
        return 2
    store = OddsStore()
    remote = wire.RemoteAdapter(info, url, token)
    for b in remote.collect():
        store.apply(b)
    out = bridge.explain(store, info.bookmaker, fixture_id, time.time())
    if out is None:
        err = remote.status()["error"]
        print(f"Export {url} nedostupný: {err}" if err else f"Zápas {fixture_id!r} nie je v žiadnom zdroji {url}")
        return 1
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _evidence(key: str, as_json: bool) -> int:
    info = registry.infos().get(key)
    if info is None:
        print(f"Neznámy adaptér {key!r} (dostupné: {', '.join(sorted(registry.infos()))})")
        return 2
    tests = importlib.import_module(f"{registry.PACKAGE}.{key}.tests")
    recorded = getattr(tests, "recorded", None)
    if recorded is None:
        print(f"{tests.__name__} nemá recorded() -> [(popis, [contract.Fixture])] – pokrytie sa nedá zmerať")
        return 2
    rows = [evidence.summarize(info.bookmaker, label, fixtures) for label, fixtures in recorded()]
    if as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=2, default=dict))
    else:
        print(evidence.markdown(rows))
    return 1 if not rows or any(r.get("error") for r in rows) else 0


def _publish(a, config) -> int:
    from .publish import ExportFeed, HttpSink, Publisher
    families = {}
    for p in a.family:
        bk, _, fam = p.partition("=")
        if not (bk and fam):
            print(f"--family {p!r}: očakávané STÁVKOVKA=RODINA")
            return 2
        families[bk] = fam
    try:
        sink = HttpSink(a.dashboard, config.PUBLISH_TOKEN, a.ca_file or None)
    except ValueError as e:
        print(f"Publisher: {e}")
        return 2
    pub = Publisher(ExportFeed(a.export, config.INGEST_REMOTE_TOKEN), sink, a.instance,
                    [b.strip() for b in a.bookmakers.split(",") if b.strip()], families, a.interval)
    try:
        pub.run_forever()
    except KeyboardInterrupt:
        pass
    finally:
        pub.stop()                      # bye: dashboard hneď označí prúdy ako nedostupné
    return 0
def _eval(args: list[str]) -> int:
    """`python -m surebet.ingestion eval ...` = `python -m surebet.match_eval ...` (WP0.2)."""
    from .. import match_eval
    return match_eval.main(args)


def main(argv: list[str] | None = None) -> int:
    from .. import config
    ap = argparse.ArgumentParser(prog="python -m surebet.ingestion", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    p = sub.add_parser("status")
    p.add_argument("--file", type=Path, default=runtime.STATUS_FILE)
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("serve")
    p.add_argument("--host", default=config.INGEST_HOST)
    p.add_argument("--port", type=int, default=config.INGEST_PORT)
    p = sub.add_parser("explain")
    p.add_argument("key")
    p.add_argument("fixture_id")
    p.add_argument("--url", help="adresa exportu; predvolene INGEST_REMOTE[kľúč] alebo lokálny INGEST_PORT")
    p = sub.add_parser("evidence")
    p.add_argument("key")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("publish", help="posielať export do zjednoteného dashboardu (token v PUBLISH_TOKEN)")
    p.add_argument("--dashboard", default=config.PUBLISH_URL, required=not config.PUBLISH_URL,
                   help="adresa príjmu dashboardu, napr. http://127.0.0.1:8791 (SSH tunel)")
    p.add_argument("--instance", default=config.PUBLISH_INSTANCE)
    p.add_argument("--export", default=f"http://127.0.0.1:{config.INGEST_PORT}", help="lokálny export /odds/v1")
    p.add_argument("--bookmakers", default="", help="len tieto stávkovky (čiarky); predvolene všetky z exportu")
    p.add_argument("--family", action="append", default=[], metavar="BK=RODINA",
                   help="deklarovaná rodina (dashboard ju len zobrazí, arbitráž sa riadi jeho konfiguráciou)")
    p.add_argument("--ca-file", default=config.PUBLISH_CA_FILE)
    p.add_argument("--interval", type=float, default=config.PUBLISH_INTERVAL)
    p = sub.add_parser("eval", help="vyhodnotenie párovania (match_eval): identities/silver/curated/blind/report")
    p.add_argument("args", nargs=argparse.REMAINDER,
                   help="argumenty python -m surebet.match_eval, napr. `identities -o i.jsonl`")
    a = ap.parse_args(argv)
    if a.cmd == "eval":
        return _eval(a.args)
    if a.cmd == "list":
        return _list()
    if a.cmd == "status":
        return _status(a.file, a.json)
    if a.cmd == "evidence":
        return _evidence(a.key, a.json)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if a.cmd == "publish":
        return _publish(a, config)
    if a.cmd == "serve":
        return _serve(a.host, a.port, config.INGEST_REMOTE_TOKEN, [k for k in config.BOOKMAKERS
                                                                    if k not in config.INGEST_REMOTE])
    url = a.url or config.INGEST_REMOTE.get(a.key) or f"http://127.0.0.1:{config.INGEST_PORT}"
    return _explain(a.key, a.fixture_id, url, config.INGEST_REMOTE_TOKEN)


if __name__ == "__main__":
    sys.exit(main())
