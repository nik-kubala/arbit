"""Vytiahne z HAR záznamov Fortuny iba telá odpovedí offer API a WebSocket rámce do offline fixtures.

    python -m surebet.fortuna.har_extract --pre assets/www.ifortuna.sk-hokej.har \
        --live assets/www.ifortuna.sk-hokej-live.har --out surebet/fortuna/fixtures

Nekopírujú sa hlavičky, cookies ani URL s parametrami mimo offer API. Identita STOMP session
(`user-name` v CONNECTED) sa nahradí nulami. Výsledok pred commitom skontroluj (README v adresári).
"""
from __future__ import annotations

import argparse
import json
import re
from datetime import datetime
from pathlib import Path

API = "https://api.ifortuna.sk/offer"
WS = "wss://ws-offer.ifortuna.sk/stomp/"
_USER = re.compile(r"user-name:[0-9a-f-]{36}")
FORBIDDEN = ("cookie", "authorization", "set-cookie", "bearer ", "jsessionid", "token=")


def _entries(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["log"]["entries"]


def _times(entry: dict) -> tuple[float, float]:
    start = datetime.fromisoformat(entry["startedDateTime"].replace("Z", "+00:00")).timestamp()
    return round(start, 3), round(start + entry["time"] / 1000, 3)


def _body(entry: dict):
    text = entry["response"]["content"].get("text")
    if text is None or entry["response"]["status"] != 200:
        return None
    return json.loads(text)


def _path(entry: dict) -> str:
    return entry["request"]["url"][len(API):] if entry["request"]["url"].startswith(API) else ""


def _first(entries: list[dict], pattern: str):
    rx = re.compile(pattern)
    for i, e in enumerate(entries):
        if rx.search(_path(e)) and e["response"]["status"] == 200:
            return i, e
    raise SystemExit(f"v HAR chýba {pattern}")


def _all(entries: list[dict], pattern: str):
    rx = re.compile(pattern)
    return [(i, e) for i, e in enumerate(entries) if rx.search(_path(e))]


def _ws(entries: list[dict]) -> list[tuple[int, list[dict]]]:
    out = []
    for i, e in enumerate(entries):
        if e["request"]["url"].startswith(WS) and e.get("_webSocketMessages"):
            frames = [{"t": round(f["time"], 3), "dir": "recv" if f["type"] == "receive" else "send",
                       "data": _USER.sub("user-name:00000000-0000-0000-0000-000000000000", f["data"])}
                      for f in e["_webSocketMessages"]]
            out.append((i, frames))
    return out


def extract(pre_har: Path, live_har: Path, out: Path) -> dict[str, int]:
    pre, live = _entries(pre_har), _entries(live_har)
    out.mkdir(parents=True, exist_ok=True)
    files: dict[str, object] = {}

    i, e = _first(live, r"^/structure/api/v1_0/sports\?timeFilter=all$")
    files["structure_sports_all.json"] = _body(e)
    i, e = _first(live, r"^/structure/api/v1_0/sport/ufo:sprt:0w/tournaments\?categories=true&timeFilter=all$")
    files["structure_sport_0w_tournaments.json"] = _body(e)
    matches = {}
    for i, e in _all(pre, r"^/structure/api/v1_0/tournament/[^/]+/matches\?timeFilter=all$"):
        body = _body(e)
        if body:
            matches.setdefault(body["tournament"]["id"], body)
    files["structure_tournament_matches.json"] = matches

    overview_pre, overview_live = {}, {}
    for entries, target in ((pre, overview_pre), (live, overview_live)):
        for i, e in _all(entries, r"^/markets/api/v1_0/fixtures/markets/overview\?fixtureIds="):
            body = _body(e)
            if body is None:
                continue
            for fid, markets in body.items():
                target.setdefault(fid, markets)
    files["overview_prematch.json"] = overview_pre
    files["overview_live.json"] = {k: v for k, v in overview_live.items() if k not in overview_pre}

    detail = {}
    for i, e in _all(live, r"^/markets/api/v1_0/fixture/[^/]+/markets$"):
        t_req, t_resp = _times(e)
        detail[str(i)] = {"t_req": t_req, "t_resp": t_resp, "body": _body(e)}
    files["detail_1xn-0bo.json"] = detail

    i, e = _first(live, r"^/structure/api/v1_0/live/sports\?timeFilter=live$")
    files["live_sports.json"] = _body(e)
    i, e = _first(live, r"^/structure/api/v1_0/live/sport/ufo:sprt:0w/tournaments\?categories=true&timeFilter=live$")
    files["live_sport_0w_tournaments.json"] = _body(e)
    live_matches: dict[str, object] = {}
    missing: set[str] = set()
    for i, e in _all(live, r"^/structure/api/v1_0/live/tournament/[^/]+/matches\?timeFilter=live$"):
        tid = _path(e).split("?")[0].split("/")[6]
        body = _body(e)
        if body is None:
            missing.add(tid)
        else:
            live_matches.setdefault(tid, body)
    files["live_tournament_matches.json"] = {"matches": live_matches, "not_found": sorted(missing - set(live_matches))}

    rendered = {name: json.dumps(data, ensure_ascii=False, indent=1) + "\n" for name, data in files.items()}
    for i, frames in _ws(live):
        rendered[f"ws_{i}.jsonl"] = "".join(json.dumps(f, ensure_ascii=False) + "\n" for f in frames)
    for name, text in rendered.items():
        _check(name, text)
    for name, text in rendered.items():
        (out / name).write_text(text, encoding="utf-8")
    return {name: len(text) for name, text in rendered.items()}


def _check(name: str, text: str) -> None:
    low = text.lower()
    bad = [w for w in FORBIDDEN if w in low]
    if bad:
        raise SystemExit(f"{name}: podozrivý obsah {bad} – skontroluj ručne, nič sa nezapísalo")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--pre", type=Path, required=True)
    ap.add_argument("--live", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=Path(__file__).parent / "fixtures")
    args = ap.parse_args(argv)
    for name, size in extract(args.pre, args.live, args.out).items():
        print(f"{name}: {size} B")


if __name__ == "__main__":
    main()
