"""Diskriminačné offline porovnanie archivovaných natívnych odpovedí Tipsportu.

Účel: pre ľubovoľný natívny vstup (záznamy REST odpovedí, probe JSONy, HAR) zodpovedať
opakovateľne a bez siete:

1. čo je za endpoint a verziu (v2/offer ≠ v3/offer; syntetický tvar ≠ záznam skutočnej odpovede);
2. ktoré výbery sú porovnateľné – výber je `(matchId, eventId, oppId)`; porovnateľný je len
   vtedy, keď sa táto identita nachádza v oboch artefaktoch. Zhoda cien pri rovnakom kľúči je
   meraná samostatne a len v rámci uvedeného časového skewu;
3. koľko výberov odpoveď nesie na dopyt a na dekódovaný bajt. Wire bajty sa počítajú iba
   vtedy, keď vstup nesie `_transferSize`/`bodySize` (HAR); z parsed-JSON záznamov sa nikdy
   neodhadujú a report hlasí `bytes_wire: null` s dôvodom.

Čo nástroj vedomé nerobí: nevydáva v2/offer za v3/offer (zhoda schém je nedokázaná – chýba
akýkoľvek v3/offer archív), nezlučuje čísla naprieč oknami/súťažami/športmi a neodvodzuje
úplnosť univerza z jednej súťaže. Párovanie je striktne rovnaké `(fixture, porovnateľná
množina natívnych ID)`; výsledok bez spoločného zápasu je `no_shared_fixture`, nie nula.

CLI: `python -m surebet.bookmakers.tipsport.replay_eval <cesta> [cesta…] [--json]`
Vstupy: adresár probe JSONov, jednotlivé probe/trim JSONy, HAR súbory (hlavičky sa nekopírujú).
"""
from __future__ import annotations

import base64
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

KIND_DETAIL = "v3/matches detail"
KIND_OFFER = "offer"
KIND_MATCHES = "v2/matches"
KIND_UNKNOWN = "unknown"

_OFFER_TAIL = "/rest/offer/v2/offer"
_BULK_TAIL = "/rest/offer/v3/offer"
_DETAIL_MARK = "/rest/offer/v3/matches/"
_MATCHES_TAIL = "/rest/offer/v2/matches"
_COMPETITION_MARK = "/rest/offer/v3/competitions/"
_TOP_TAIL = "/rest/offer/v1/matches/top"


KIND_DETAIL = "v3/matches detail"
KIND_OFFER = "offer"
KIND_MATCHES = "v2/matches"
KIND_COMPETITION = "v3/competitions"
KIND_TOP = "v1/matches top"
KIND_UNKNOWN = "unknown"


# --------------------------------------------------------------------------- načítanie
@dataclass
class Artifact:
    label: str
    kind: str
    endpoint: str
    endpoint_version: str | None
    method: str | None
    http_status: int | None
    started_at: float | None
    received_at: float | None
    body: Any
    fixture_ids: set[int]
    requested_views: list[str]
    synthetic: bool
    bytes_decoded: int | None
    bytes_wire: int | None
    encoding: str | None
    provenance: dict[str, Any] = field(default_factory=dict)

    @property
    def captured_window(self) -> bool:
        return self.started_at is not None and self.received_at is not None

    @property
    def time_skew_s(self) -> float | None:
        if self.started_at is None or self.received_at is None:
            return None
        return self.received_at - self.started_at


def _endpoint_version(path: str | None) -> str | None:
    if not path:
        return None
    if path.startswith(_OFFER_TAIL):
        return "v2/offer"
    if path.startswith(_BULK_TAIL):
        return "v3/offer"
    if path.startswith(_TOP_TAIL):
        return "v1/matches-top"
    if path.startswith(_MATCHES_TAIL):
        return "v2/matches"
    if path.startswith(_COMPETITION_MARK):
        return "v3/competitions"
    if path.startswith(_DETAIL_MARK):
        return "v3/matches"
    return None


def _clean_path(path: str | None) -> str:
    if not path:
        return ""
    return path.split("?", 1)[0]


def _competition_nodes(body: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Zápasy zo stromu `v3/competitions` (`body.data.children[].match`), rekurzívne cez skupiny."""
    out: list[Mapping[str, Any]] = []
    root = body.get("data")
    if not isinstance(root, Mapping):
        return out
    stack = list(root.get("children") or ())
    while stack:
        node = stack.pop()
        if not isinstance(node, Mapping):
            continue
        match = node.get("match")
        if isinstance(match, Mapping) and isinstance(match.get("id"), int):
            out.append(match)
        else:
            stack.extend(child for child in node.get("children") or () if isinstance(child, Mapping))
    return out


def _fixture_ids_of(body: Any, kind: str) -> set[int]:
    ids: set[int] = set()
    if kind == KIND_DETAIL and isinstance(body, Mapping):
        match = body.get("match")
        if isinstance(match, Mapping) and isinstance(match.get("id"), int):
            ids.add(match["id"])
    elif kind in (KIND_MATCHES, KIND_TOP) and isinstance(body, Mapping):
        for m in body.get("matches") or ():
            if isinstance(m, Mapping) and isinstance(m.get("id"), int):
                ids.add(m["id"])
    elif kind == KIND_COMPETITION and isinstance(body, Mapping):
        for match in _competition_nodes(body):
            ids.add(match["id"])
    elif kind == KIND_OFFER and isinstance(body, Mapping):
        for ss in body.get("offerSuperSports") or ():
            if not isinstance(ss, Mapping):
                continue
            for tab in ss.get("tabs") or ():
                if not isinstance(tab, Mapping):
                    continue
                nodes = [tab] + [s for s in tab.get("subTabs") or () if isinstance(s, Mapping)]
                for node in nodes:
                    for annual in node.get("offerCompetitionAnnuals") or ():
                        if not isinstance(annual, Mapping):
                            continue
                        for m in annual.get("matches") or ():
                            if isinstance(m, Mapping) and isinstance(m.get("id"), int):
                                ids.add(m["id"])
    return ids


def _classify(body: Any, path: str | None) -> str:
    if isinstance(body, Mapping):
        if isinstance(body.get("match"), Mapping) and isinstance(body["match"].get("eventTables"), list):
            return KIND_DETAIL
        if isinstance(body.get("offerSuperSports"), list):
            return KIND_OFFER
        if isinstance(body.get("matches"), list):
            # v1/matches/top má carousel/chips a mieša LIVE aj prematch; POST v2/matches je holý batch
            if isinstance(body.get("carousel"), list) or isinstance(body.get("superSportChips"), list):
                return KIND_TOP
            return KIND_MATCHES
        if _competition_nodes(body):
            return KIND_COMPETITION
    if path:
        version = _endpoint_version(path)
        if version == "v3/matches":
            return KIND_DETAIL
        if version in ("v2/offer", "v3/offer"):
            return KIND_OFFER
        if version == "v2/matches":
            return KIND_MATCHES
        if version == "v1/matches-top":
            return KIND_TOP
        if version == "v3/competitions":
            return KIND_COMPETITION
    return KIND_UNKNOWN


def _har_artifacts(obj: Mapping[str, Any]) -> list[Artifact]:
    """HAR súbor: vytiahne iba URL/metódu/status/telo/veľkosti. Hlavičky (cookies, relácia)
    sa zámerne nečítajú ani nekopírujú."""
    out: list[Artifact] = []
    entries = (obj.get("log") or {}).get("entries") or []
    for index, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            continue
        request = entry.get("request") or {}
        response = entry.get("response") or {}
        url = str(request.get("url") or "")
        if "/rest/offer/" not in url:
            continue
        content = response.get("content") or {}
        text = content.get("text")
        body: Any = None
        if isinstance(text, str) and text:
            raw: str | bytes = text
            if content.get("encoding") == "base64":
                try:
                    raw = base64.b64decode(text)
                except ValueError:
                    raw = text
            try:
                body = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                body = None
        encoding = None
        # jediné čítanie hlavičiek: content-encoding kvôli interpretácii kompresie; hodnoty sa
        # neukladajú ako hlavičky, len samostatný atribút encoding
        for header in response.get("headers") or ():
            if str(header.get("name", "")).lower() == "content-encoding":
                encoding = header.get("value")
        transfer = response.get("_transferSize")
        body_size = response.get("bodySize")
        wire = transfer if isinstance(transfer, (int, float)) and transfer and transfer > 0 else (
            body_size if isinstance(body_size, (int, float)) and body_size and body_size > 0 else None)
        decoded = content.get("size") if isinstance(content.get("size"), (int, float)) else None
        if decoded is None and body is not None:
            decoded = len(json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        compression = content.get("compression")
        if decoded is None and isinstance(compression, (int, float)) and wire is not None:
            decoded = wire + compression           # HAR: compression = decoded - encoded
        stamp = entry.get("startedDateTime")
        at = None
        if isinstance(stamp, str):
            try:
                from datetime import datetime
                at = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
            except ValueError:
                at = None
        path = url.split("tipsport.sk", 1)[-1] if "tipsport.sk" in url else url
        path = _clean_path(path)
        kind = _classify(body, path)
        label = f"har[{index}]:{path or url[:60]}"
        out.append(Artifact(
            label=label, kind=kind, endpoint=path or url, endpoint_version=_endpoint_version(path),
            method=request.get("method"), http_status=response.get("status"),
            started_at=at, received_at=at + (entry.get("time") or 0) / 1000.0 if at else None,
            body=body, fixture_ids=_fixture_ids_of(body, kind), requested_views=[],
            synthetic=False,
            bytes_decoded=int(decoded) if decoded else None,
            bytes_wire=int(wire) if wire else None,
            encoding=encoding if isinstance(encoding, str) else None,
            provenance={"source_format": "har", "note": "hlavičky sa nekopírujú; wire = _transferSize/bodySize"},
        ))
    return out


def load_artifact(source: Any) -> Artifact:
    """Jeden artefakt z probe/trim JSONu (dict alebo cesta), bare body, alebo HAR objektu.

    Pre HAR súbor používaj `load_any` (vracia viac artefaktov); tu sa berie prvý, ak je jediný.
    """
    if isinstance(source, (str, Path)):
        obj = json.loads(Path(source).read_text(encoding="utf-8"))
    else:
        obj = source
    if isinstance(obj, Mapping) and isinstance(obj.get("log"), Mapping):
        arts = _har_artifacts(obj)
        if len(arts) == 1:
            return arts[0]
        if not arts:
            raise ValueError("HAR neobsahuje žiadny /rest/offer/ záznam")
        raise ValueError(f"HAR obsahuje {len(arts)} záznamov – použi load_any (vráti všetky)")
    if not isinstance(obj, Mapping):
        raise ValueError("artefakt nie je JSON objekt")

    cdp = isinstance(obj.get("request"), Mapping) and isinstance((obj.get("request") or {}).get("url"), str)
    probe_like = "body" in obj or "path" in obj
    body = obj.get("body") if probe_like else obj
    if cdp:
        url = str(obj["request"]["url"])
        path = url.split("tipsport.sk", 1)[-1] if "tipsport.sk" in url else url
        path = _clean_path(path)
    else:
        path = _clean_path(obj.get("path")) if probe_like else None
    kind = _classify(body, path)
    requested: list[str] = []
    req_body = obj.get("request_body")
    if cdp and isinstance(obj["request"].get("body"), Mapping):
        req_body = obj["request"]["body"]
    if isinstance(req_body, Mapping):
        filters = req_body.get("matchViewFilters")
        if isinstance(filters, list):
            requested = [f["matchView"] for f in filters
                         if isinstance(f, Mapping) and isinstance(f.get("matchView"), str)]
        elif isinstance(req_body.get("matchView"), str):
            requested = [req_body["matchView"]]
    decoded = None
    if body is not None:
        decoded = len(json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    synthetic = bool(obj.get("synthetic")) or bool(
        isinstance(obj.get("source"), str) and obj["source"].startswith("synthetic"))
    if cdp:
        method = obj["request"].get("method") if isinstance(obj["request"].get("method"), str) else None
        status = obj.get("status") if isinstance(obj.get("status"), int) else None
        started = obj["request"].get("started_wall_time")
        started = float(started) if isinstance(started, (int, float)) else None
        received_ms = obj.get("received_at_ms")
        received = float(received_ms) / 1000.0 if isinstance(received_ms, (int, float)) else None
        fmt = "cdp_capture_json"
    else:
        method = obj.get("method") if isinstance(obj.get("method"), str) else None
        status = obj.get("http_status") if isinstance(obj.get("http_status"), int) else None
        started = obj.get("started_at") if isinstance(obj.get("started_at"), (int, float)) else None
        received = obj.get("received_at") if isinstance(obj.get("received_at"), (int, float)) else None
        fmt = "bridge_probe_json" if probe_like else "bare_body"
    label = str(obj.get("label") or obj.get("path") or "artifact")
    return Artifact(
        label=label, kind=kind, endpoint=path or "",
        endpoint_version=_endpoint_version(path),
        method=method, http_status=status,
        started_at=started, received_at=received,
        body=body, fixture_ids=_fixture_ids_of(body, kind), requested_views=requested,
        synthetic=synthetic, bytes_decoded=decoded, bytes_wire=None, encoding=None,
        provenance={"source_format": fmt,
                    "note": "parsed JSON, nie wire záznam" if fmt != "bare_body" else ""},
    )


def load_any(paths: Iterable[str | Path]) -> tuple[list[Artifact], list[str]]:
    """Všetky artefakty z ciest (adresáre rekurzívne; .har a .json). Druhá návratová hodnota
    je zoznam preskočených súborov s dôvodom."""
    artifacts: list[Artifact] = []
    skipped: list[str] = []
    files: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            files += sorted(p.rglob("*.json")) + sorted(p.rglob("*.har"))
        elif p.exists():
            files.append(p)
        else:
            skipped.append(f"{raw}: neexistuje")
    seen: set[Path] = set()
    for f in files:
        if f in seen:
            continue
        seen.add(f)
        try:
            obj = json.loads(f.read_text(encoding="utf-8"))
        except (ValueError, UnicodeDecodeError, OSError) as exc:
            skipped.append(f"{f.name}: nečitateľný JSON ({type(exc).__name__})")
            continue
        try:
            if isinstance(obj, Mapping) and isinstance(obj.get("log"), Mapping):
                arts = _har_artifacts(obj)
                for art in arts:
                    art.provenance["file"] = str(f)
                artifacts += arts
                if not arts:
                    skipped.append(f"{f.name}: HAR bez /rest/offer/ záznamov")
            else:
                art = load_artifact(obj)
                art.provenance["file"] = str(f)
                if art.label == "artifact":
                    art.label = f"{f.parent.name}/{f.name}"       # bez labelu je súbor jediná proveniencia
                if art.kind == KIND_UNKNOWN or art.body is None:
                    skipped.append(f"{f.name}: neznámy tvar alebo bez tela")
                    continue
                artifacts.append(art)
        except (ValueError, TypeError) as exc:
            skipped.append(f"{f.name}: {exc}")
    return artifacts, skipped


# --------------------------------------------------------------------------- bunky
def detail_cells(body: Any) -> tuple[dict[tuple, dict], int | None]:
    """`(matchId, eventId, oppId)` → kontext bunky z v3 detailu. Druhá hodnota je matchId."""
    out: dict[tuple, dict] = {}
    if not isinstance(body, Mapping):
        return out, None
    match = body.get("match")
    if not isinstance(match, Mapping):
        return out, None
    mid = match.get("id")
    for table in match.get("eventTables") or ():
        if not isinstance(table, Mapping):
            continue
        for box in table.get("boxes") or ():
            if not isinstance(box, Mapping):
                continue
            for cell in box.get("cells") or ():
                if not isinstance(cell, Mapping):
                    continue
                key = (mid, cell.get("eventId"), cell.get("id"))
                out[key] = {
                    "odd": cell.get("odd"), "active": cell.get("active"),
                    "winning": cell.get("winning"), "oppNumber": cell.get("oppNumber"),
                    "name": cell.get("name"), "table": table.get("name"),
                    "table_id": table.get("id"), "box": box.get("name"),
                }
    return out, mid if isinstance(mid, int) else None


def offer_cells(body: Any) -> dict[tuple, dict]:
    """`(matchId, eventId, oppId)` → kontext bunky z offer odpovede (všetky taby aj subtaby)."""
    out: dict[tuple, dict] = {}
    if not isinstance(body, Mapping):
        return out
    for ss in body.get("offerSuperSports") or ():
        if not isinstance(ss, Mapping):
            continue
        raw_id = ss.get("id")
        ssid = raw_id.get("superSportId") if isinstance(raw_id, Mapping) else raw_id
        for tab in ss.get("tabs") or ():
            if not isinstance(tab, Mapping):
                continue
            nodes = [(tab, "tab")] + [(s, "sub") for s in tab.get("subTabs") or ()
                                      if isinstance(s, Mapping)]
            for node, where in nodes:
                view = node.get("matchView")
                for annual in node.get("offerCompetitionAnnuals") or ():
                    if not isinstance(annual, Mapping):
                        continue
                    for match in annual.get("matches") or ():
                        if not isinstance(match, Mapping):
                            continue
                        mid = match.get("id")
                        for row in match.get("oppRows") or ():
                            if not isinstance(row, Mapping):
                                continue
                            for cell in row.get("oppsTab") or ():
                                if not isinstance(cell, Mapping):
                                    continue
                                key = (mid, cell.get("eventId"), cell.get("id"))
                                out[key] = {
                                    "odd": cell.get("odd"),
                                    "bettingEnabled": cell.get("bettingEnabled"),
                                    "label": cell.get("label"), "type": cell.get("type"),
                                    "view": view, "kind": where,
                                    "headers": annual.get("oppHeaders"),
                                    "sport": ss.get("name"), "superSportId": ssid,
                                }
    return out


def matches_cells(body: Any) -> dict[tuple, dict]:
    """`(matchId, eventId, oppId)` → bunky z `v2/matches` odpovede (`{matches: [...]}`)."""
    out: dict[tuple, dict] = {}
    if not isinstance(body, Mapping):
        return out
    for match in body.get("matches") or ():
        if not isinstance(match, Mapping):
            continue
        mid = match.get("id")
        for row in match.get("oppRows") or ():
            if not isinstance(row, Mapping):
                continue
            for cell in row.get("oppsTab") or ():
                if not isinstance(cell, Mapping):
                    continue
                key = (mid, cell.get("eventId"), cell.get("id"))
                out[key] = {"odd": cell.get("odd"), "bettingEnabled": cell.get("bettingEnabled"),
                            "label": cell.get("label"), "type": cell.get("type"),
                            "view": None, "kind": "matches", "headers": None,
                            "sport": None, "superSportId": match.get("superSportId")}
    return out

def comp_cells(body: Any) -> dict[tuple, dict]:
    """`(matchId, eventId, oppId)` → bunky zo stromu `v3/competitions/{id}/matches`.

    Záznam nesie zoznamový riadok na zápas (nie tabuľky) – nie je to náhrada detailu ani
    dôkaz ekvivalencie s v3/offer bulkom.
    """
    out: dict[tuple, dict] = {}
    if not isinstance(body, Mapping):
        return out
    for match in _competition_nodes(body):
        mid = match.get("id")
        for row in match.get("oppRows") or ():
            if not isinstance(row, Mapping):
                continue
            for cell in row.get("oppsTab") or ():
                if not isinstance(cell, Mapping):
                    continue
                key = (mid, cell.get("eventId"), cell.get("id"))
                out[key] = {"odd": cell.get("odd"), "bettingEnabled": cell.get("bettingEnabled"),
                            "label": cell.get("label"), "type": cell.get("type"),
                            "view": None, "kind": "competition_tree", "headers": None,
                            "sport": match.get("sport"), "superSportId": match.get("superSportId")}
    return out


def cells_of(art: Artifact) -> dict[tuple, dict]:
    if art.kind == KIND_DETAIL:
        cells, _ = detail_cells(art.body)
        return cells
    if art.kind in (KIND_MATCHES, KIND_TOP):
        return matches_cells(art.body)
    if art.kind == KIND_OFFER:
        return offer_cells(art.body)
    if art.kind == KIND_COMPETITION:
        return comp_cells(art.body)
    return {}


# --------------------------------------------------------------------------- porovnanie
def compare_pair(a: Artifact, b: Artifact) -> dict[str, Any]:
    """Porovnanie dvoch artefaktov striktne cez spoločné zápasy a rovnaké natívne ID.

    `comparison_type`: `repeated_same_endpoint` (rovnaký endpoint – drift v čase) alebo
    `native_identity_exact` (kríž endpointov – zhoda identity, nie dôkaz zhody schém).
    """
    shared = sorted(a.fixture_ids & b.fixture_ids)
    base: dict[str, Any] = {"a": a.label, "b": b.label,
                            "a_kind": a.kind, "b_kind": b.kind,
                            "a_version": a.endpoint_version, "b_version": b.endpoint_version}
    if not shared:
        return {**base, "status": "no_shared_fixture",
                "note": "porovnanie bez spoločného zápasu je nedefinované, nie nulové"}
    same_endpoint = (a.endpoint_version or a.kind) == (b.endpoint_version or b.kind)
    skew = None
    if a.received_at is not None and b.received_at is not None:
        skew = abs(a.received_at - b.received_at)
    out_fixtures = []
    for fixture in shared:
        ca = {k: v for k, v in cells_of(a).items() if k[0] == fixture}
        cb = {k: v for k, v in cells_of(b).items() if k[0] == fixture}
        common = set(ca) & set(cb)
        odd_pairs = [(ca[k].get("odd"), cb[k].get("odd")) for k in common]
        comparable = [(x, y) for x, y in odd_pairs
                      if isinstance(x, (int, float)) and isinstance(y, (int, float))]
        equal = sum(1 for x, y in comparable if x == y)
        diff = len(comparable) - equal
        open_a = sum(1 for k in common if ca[k].get("active") or ca[k].get("bettingEnabled"))
        open_b = sum(1 for k in common if cb[k].get("active") or cb[k].get("bettingEnabled"))
        out_fixtures.append({
            "fixture": fixture,
            "comparison_type": "repeated_same_endpoint" if same_endpoint else "native_identity_exact",
            "a_cells": len(ca), "b_cells": len(cb),
            "view_cells": len(ca) if a.kind != KIND_DETAIL else len(cb),
            "common": len(common),
            "a_only": len(set(ca) - set(cb)), "b_only": len(set(cb) - set(ca)),
            "view_only": len(set(ca) - set(cb)) if a.kind != KIND_DETAIL else len(set(cb) - set(ca)),
            "odds_comparable": bool(comparable) if common else False,
            "odd_equal": equal, "odd_diff": diff, "odd_not_comparable": len(odd_pairs) - len(comparable),
            "validated_view_events": len({k[1] for k in common}),
            "open_in_a": open_a, "open_in_b": open_b,
        })
    if len(out_fixtures) == 1:
        rep = dict(out_fixtures[0])
        rep.update(base)
        rep["shared_fixtures"] = shared
        rep["time_skew_s"] = skew
        rep["status"] = "ok"
        return rep
    return {**base, "status": "ok", "shared_fixtures": shared, "time_skew_s": skew,
            "comparison_type": "repeated_same_endpoint" if same_endpoint else "native_identity_exact",
            "per_fixture": out_fixtures,
            "common": sum(f["common"] for f in out_fixtures),
            "odd_equal": sum(f["odd_equal"] for f in out_fixtures),
            "odd_diff": sum(f["odd_diff"] for f in out_fixtures)}


def _pair_key(a: Artifact, b: Artifact) -> tuple[str, str]:
    return tuple(sorted((a.label, b.label)))  # type: ignore[return-value]


def pair_artifacts(artifacts: Sequence[Artifact]) -> list[dict[str, Any]]:
    """Spáruje každé dva artefakty so spoločným zápasom. `comparison_type` vždy povie, či ide
    o opakovanú snímku toho istého endpointu (drift v čase) alebo kríž endpointov – kríž je
    meraný striktne cez zhodu natívnych ID, nie cez predpoklad ekvivalencie schém."""
    out: list[dict[str, Any]] = []
    done: set[tuple[str, str]] = set()
    for i, a in enumerate(artifacts):
        for b in artifacts[i + 1:]:
            if _pair_key(a, b) in done or not (a.fixture_ids & b.fixture_ids):
                continue
            repeated = (a.kind == b.kind and a.endpoint_version == b.endpoint_version
                        and a.label != b.label)
            done.add(_pair_key(a, b))
            rep = compare_pair(a, b)
            rep["pair_reason"] = "drift_repeated" if repeated else "cross_endpoint"
            out.append(rep)
    return out


def _coverage_summary(real: Sequence[Artifact]) -> list[dict[str, Any]]:
    """Koľko detailných výberov zápasu validuje únia zoznamových endpointov vo vstupe.

    Validované = výber detailu, ktorého `(matchId, eventId, oppId)` sa objavuje aspoň v jednom
    zoznamovom artefakte. Nie je to výrok o dostupnosti kurzu v čase – len o tom, že identitu
    niesol iný záznam. Časový skew uvádza najhoršiu dvojicu detail ↔ zoznam, nie celý archív.
    """
    details = [a for a in real if a.kind == KIND_DETAIL]
    listed = [a for a in real if a.kind in (KIND_OFFER, KIND_MATCHES, KIND_COMPETITION)]
    out: list[dict[str, Any]] = []
    for det in details:
        det_cells, mid = detail_cells(det.body)
        if mid is None:
            continue
        mine: set[tuple] = set()
        worst_skew = None
        for other in listed:
            if mid not in other.fixture_ids:
                continue
            for key in cells_of(other):
                if key[0] == mid:
                    mine.add(key)
            if det.received_at is not None and other.received_at is not None:
                skew = abs(det.received_at - other.received_at)
                worst_skew = skew if worst_skew is None else max(worst_skew, skew)
        validated = set(det_cells) & mine
        out.append({
            "fixture": mid, "detail": det.label,
            "detail_cells": len(det_cells), "detail_events": len({k[1] for k in det_cells}),
            "validated_cells": len(validated),
            "validated_events": len({k[1] for k in validated}),
            "coverage_pct": round(100.0 * len(validated) / len(det_cells), 1) if det_cells else None,
            "listing_artifacts": sum(1 for other in listed if mid in other.fixture_ids),
            "max_skew_s": round(worst_skew, 0) if worst_skew is not None else None,
        })
    return out

# --------------------------------------------------------------------------- agregát
def aggregate_report(paths: Iterable[str | Path]) -> dict[str, Any]:
    artifacts, skipped = load_any(paths)
    inventory = []
    for art in artifacts:
        cells = cells_of(art)
        per_kib = None
        if art.bytes_decoded:
            per_kib = len(cells) / (art.bytes_decoded / 1024.0) if cells else 0.0
        inventory.append({
            "label": art.label, "kind": art.kind, "endpoint": art.endpoint,
            "endpoint_version": art.endpoint_version, "synthetic": art.synthetic,
            "method": art.method, "http_status": art.http_status,
            "requested_views": art.requested_views,
            "fixtures": len(art.fixture_ids), "cells": len(cells),
            "events": len({(k[0], k[1]) for k in cells}),
            "bytes_decoded": art.bytes_decoded, "bytes_wire": art.bytes_wire,
            "encoding": art.encoding,
            "cells_per_request": len(cells),
            "cells_per_KiB_decoded": round(per_kib, 3) if per_kib is not None else None,
            "provenance": art.provenance,
        })
    notes: list[str] = []
    real = [a for a in artifacts if not a.synthetic]
    if not any(a.endpoint_version == "v3/offer" and not a.synthetic for a in artifacts):
        notes.append("v3/offer bulk odpoveď: žiadny reálny archív vo vstupe – žiadne číslo pre v3 pohľady "
                     "nie je merané; syntetické telá sa do porovnaní nezapočítavajú ako dôkaz")
    if any(a.endpoint_version == "v2/offer" for a in real):
        notes.append("v2/offer ≠ v3/offer: ekvivalencia schémy je nedokázaná; čísla v2 pohľadov "
                     "nesmú byť interpretované ako kapacita v3 cesty")
    if any(a.bytes_wire is None for a in real):
        notes.append("wire bajty: nedostupné pre parsed-JSON vstupy (bez HAR/_transferSize); "
                     "bytes_decoded je kanonická UTF-8 dĺžka reserializovaného tela, nie prenos")
    if not any(a.kind == KIND_DETAIL and not a.synthetic for a in artifacts):
        notes.append("v3 detail: žiadny reálny archív vo vstupe – porovnania voči detailu nie sú možné")
    pairs = pair_artifacts([a for a in artifacts if not a.synthetic])
    eff = {"per_artifact": [{k: row[k] for k in ("label", "kind", "endpoint_version", "cells",
                                                 "events", "fixtures", "bytes_decoded", "bytes_wire",
                                                 "cells_per_request", "cells_per_KiB_decoded")}
                            for row in inventory],
           "note": "na dopyt = 1 HTTP odpoveď v archíve; na bajt iba pre dekódované telo; "
                   "wire metriky iba pri HAR vstupe"}
    return {
        "tool": "tipsport replay_eval",
        "inputs": [str(p) for p in paths],
        "artifacts": len(artifacts),
        "inventory": inventory,
        "pairs": pairs,
        "efficiency": eff,
        "coverage": _coverage_summary(real),
        "unavailable": notes,
        "skipped": skipped,
    }


# --------------------------------------------------------------------------- textový výstup
def _fmt_bytes(value: int | None) -> str:
    return str(value) if value is not None else "n/a(wire)"


def render_text(rep: Mapping[str, Any]) -> str:
    lines = ["# Tipsport offline replay porovnanie", ""]
    lines.append(f"vstupy: {', '.join(rep['inputs']) or '-'}  | artefakty: {rep['artifacts']}")
    lines.append("")
    lines.append("## Inventár artefaktov")
    lines.append(f"{'label':42s} {'kind':18s} {'verzia':10s} {'fix':>4s} {'cells':>5s} "
                 f"{'events':>6s} {'decB':>7s} {'wireB':>9s} {'syn':>3s}")
    for row in rep["inventory"]:
        lines.append(f"{row['label'][:42]:42s} {row['kind']:18s} {str(row['endpoint_version'])[:10]:10s} "
                     f"{row['fixtures']:4d} {row['cells']:5d} {row['events']:6d} "
                     f"{row['bytes_decoded'] or 0:7d} {_fmt_bytes(row['bytes_wire']):>9s} "
                     f"{'SYN' if row['synthetic'] else '':>3s}")
    lines.append("")
    lines.append("## Párované porovnania (striktne rovnaké (matchId, eventId, oppId))")
    if not rep["pairs"]:
        lines.append("žiadne spárované porovnanie (bez spoločných zápasov alebo bez krížových endpointov)")
    for pair in rep["pairs"]:
        lines.append(f"- {pair['a']} × {pair['b']} [{pair.get('pair_reason','')}] "
                     f"typ={pair.get('comparison_type','multi')}")
        if pair.get("status") == "no_shared_fixture":
            lines.append("    bez spoločného zápasu – nedefinované")
            continue
        skew = pair.get("time_skew_s")
        lines.append(f"    common={pair.get('common')} odd_equal={pair.get('odd_equal')} "
                     f"odd_diff={pair.get('odd_diff')} skew={'%.0fs' % skew if skew is not None else 'n/a'}")
        if "per_fixture" in pair:
            for fx in pair["per_fixture"]:
                lines.append(f"    fixture {fx['fixture']}: common={fx['common']}/{fx['a_cells']}v{fx['b_cells']} "
                             f"eq={fx['odd_equal']} diff={fx['odd_diff']}")
    lines.append("")
    lines.append("## Efektivita (za dopyt a za dekódovaný KiB; wire len z HAR)")
    lines.append(f"{'label':42s} {'cells/req':>9s} {'cells/KiB':>9s}")
    for row in rep["efficiency"]["per_artifact"]:
        ckib = row["cells_per_KiB_decoded"]
        lines.append(f"{row['label'][:42]:42s} {row['cells_per_request']:9d} "
                     f"{ckib if ckib is not None else 'n/a':>9}")
    if rep.get("coverage"):
        lines.append("")
        lines.append("## Validácia detailu zoznamovými endpointmi (zhoda natívnych ID, nie časová zhoda)")
        for row in rep["coverage"]:
            pct = row["coverage_pct"]
            lines.append(f"    fixture {row['fixture']} ({row['detail']}): validované "
                         f"{row['validated_cells']}/{row['detail_cells']} buniek "
                         f"({pct if pct is not None else 'n/a'} %), "
                         f"{row['validated_events']}/{row['detail_events']} udalostí, "
                         f"z {row['listing_artifacts']} zoznamových artefaktov, "
                         f"max skew {row['max_skew_s'] if row['max_skew_s'] is not None else 'n/a'} s")
    lines.append("")
    lines.append("## Nedostupné / výhrady")
    for note in rep["unavailable"]:
        lines.append(f"- {note}")
    if rep["skipped"]:
        lines.append("")
        lines.append("## Preskočené vstupy")
        for item in rep["skipped"][:20]:
            lines.append(f"- {item}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in args
    paths = [a for a in args if not a.startswith("--")]
    if not paths:
        print("použitie: python -m surebet.bookmakers.tipsport.replay_eval <cesta|adresár> […] [--json]",
              file=sys.stderr)
        return 2
    rep = aggregate_report(paths)
    if as_json:
        print(json.dumps(rep, ensure_ascii=False, indent=2, default=str))
    else:
        print(render_text(rep))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
