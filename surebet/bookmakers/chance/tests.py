"""Testy adaptéra Chance – offline nad zaznamenanými odpoveďami vo `fixtures/`.

Spúšťa ich `python -m surebet.tests` (registry nájde tests.py aj tests_*.py) a samostatne
`python -m surebet.bookmakers.chance.tests`. Štýl repozitára: obyčajné `assert`, žiadna sieť,
žiadne tajné údaje, injektovaný čas. Záznamy sú skutočné odpovede chance.sk z 25. 12. 2026
(VERIFICATION.md); arb testy čítajú reálne hodiny, preto si start posúvajú do budúcnosti.
"""
from __future__ import annotations

import copy
import gzip
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from ...ingestion import bridge, testkit, wire
from ...ingestion.contract import Fixture
from ...ingestion.store import OddsStore
from . import INFO, mapping
from .cdp_source import CaptureSource, MAX_AGE, SOURCE

FIX = Path(__file__).parent / "fixtures"
AT = 1_766_950_000.0          # pevný čas testov zodpovedajúci capture (25. 12. 2026); nie time.time()
LIST_PATH = "/rest/offer/v2/offer?limit=3000"
DETAIL_PATH = "/rest/offer/v3/matches/8834443?fromResults=false"
DETAIL_PATH_45 = "/rest/offer/v3/matches/8834445?fromResults=false"


def _load(name: str):
    with gzip.open(FIX / f"{name}.json.gz") as f:
        return json.loads(f.read())


def load(name: str):
    return copy.deepcopy(_load(name))


def recorded() -> list[tuple[str, list[Fixture]]]:
    """[(názov záznamu, [contract.Fixture])] pre každý záznam – vstup `evidence` do COVERAGE.md."""
    return [
        ("overview-prematch", mapping.overview(load("overview-prematch"), AT, MAX_AGE)),
        ("detail-8834443", [mapping.detail(load("detail-8834443"), AT, MAX_AGE)]),
        ("detail-8834445", [mapping.detail(load("detail-8834445"), AT, MAX_AGE)]),
    ]


def _item(url_path: str, data, host: str = "www.chance.sk", at: float = AT, via=None,
          started_at: float | None = None, body=None) -> dict:
    item = {"url": "https://www.chance.sk" + url_path, "host": host, "body": body,
            "data": data, "captured_at": at, "via": via}
    if started_at is not None:
        item["started_at"] = started_at
    return item


def _raw_cells(data: dict) -> int:
    """Počet buniek v surovom detaile (kontrola, že mapovanie nič nestratilo)."""
    return sum(len(b.get("cells") or []) for t in data["match"]["eventTables"]
               for b in (t.get("boxes") or []))


def _source_with(detail: dict, at: float, clock=None) -> CaptureSource:
    src = CaptureSource(clock=clock or (lambda: at))
    assert src.accept(_item(DETAIL_PATH, detail, at=at)) is None
    return src


def _export(src: CaptureSource, now: float):
    store = OddsStore(clock=lambda: now)
    testkit.pump(src, store)
    return bridge.export(store, INFO.bookmaker, False, now)


# ------------------------------------------------------------------------------------------ mapovanie

def test_recorded_counts_match_raw():
    """Počty zápasov/trhov/výberov sedia na surové záznamy – mapovanie nič nestratilo."""
    rows = dict(recorded())
    over = rows["overview-prematch"]
    raw_over = _load("overview-prematch")
    n_raw = sum(len(ca.get("matches") or [])
                for ss in raw_over["offerSuperSports"] for t in ss.get("tabs") or []
                for node in [t] + (t.get("subTabs") or [])
                for ca in node.get("offerCompetitionAnnuals") or [])
    assert len(over) == 1043, len(over)          # unikátne ID zápasov (nraw >= 1043 – záložky sa deduplikujú)
    assert n_raw >= len(over)
    for name, path in (("detail-8834443", DETAIL_PATH), ("detail-8834445", DETAIL_PATH_45)):
        fx = rows[name][0]
        raw = _load(name)
        assert sum(len(m.selections) for m in fx.markets) == _raw_cells(raw), name
        assert fx.id == str(raw["match"]["id"])


def test_recorded_valid_contract():
    problems = testkit.recorded_problems(recorded())
    assert not problems, problems[:10]


def test_list_markets_unclassified_detail_classified():
    """Zoznam nesie bunky bez eventStatId: trhy ostanú bez významu, ale s dôvodom. Detail klasifikuje."""
    over = dict(recorded())["overview-prematch"]
    fx = next(f for f in over if f.id == "8834443")
    assert fx.markets, "záznam zoznamu musí niesť trhy"
    for m in fx.markets:
        assert m.semantics is None and m.note, (m.id, m.note)
    detail = dict(recorded())["detail-8834443"][0]
    winner = next(m for m in detail.markets if m.name == "Výsledok zápasu" and m.semantics is not None
                  and m.semantics.way == 3)
    assert [s.role for s in winner.selections] == ["home", "draw", "away"]
    assert all(m.note for m in detail.markets if m.semantics is None)


def test_complete_flag_group_all_rule():
    """complete=True len s dôkazom GROUP_ALL; prázdny layout box dôkaz ruší (fail closed)."""
    raw = load("detail-8834443")
    fx = mapping.detail(raw, AT, MAX_AGE)
    assert fx.complete is False               # capture má tabuľku s prázdnym boxom
    fixed = load("detail-8834443")
    for t in fixed["match"]["eventTables"]:
        if t.get("id") == "tid2315453524":
            t["boxes"] = [b for b in t["boxes"] if b.get("cells")]
    assert mapping.detail(fixed, AT, MAX_AGE).complete is True
    no_group = load("detail-8834443")
    no_group["match"]["eventTableGroups"] = []
    assert mapping.detail(no_group, AT, MAX_AGE).complete is False


# ------------------------------------------------------------------------------------------ routing

def test_routing_rejections():
    src = CaptureSource(clock=lambda: AT)
    detail = load("detail-8834443")
    assert src.accept(_item(DETAIL_PATH, detail, host="www.tipsport.sk")) == "unknown_url"
    assert src.accept(_item(DETAIL_PATH, detail, host="evil-chance.sk")) == "unknown_url"
    assert src.accept(_item(DETAIL_PATH, detail, host="chance.sk.evil.com")) == "unknown_url"
    assert src.accept(_item(DETAIL_PATH, detail, via="tipsport")) == "third_party_origin"
    assert src.accept(_item(DETAIL_PATH, detail, at=0.0)) == "bad_capture_time"
    assert src.accept(_item(DETAIL_PATH, detail, at=AT + 10 ** 6)) == "bad_capture_time"
    assert src.accept(_item("/rest/offer/v3/offer?limit=3000", {"offerSuperSports": []})) == "unknown_url"
    assert src.accept(_item(DETAIL_PATH, "nie json")) == "not_json"
    other = load("detail-8834445")
    assert src.accept(_item(DETAIL_PATH, other)) == "id_mismatch"   # cesta 8834443, telo 8834445
    assert src.accept(_item(DETAIL_PATH, detail, host="chance.sk")) is None   # holá doména prejde
    assert src.accept(_item(DETAIL_PATH, detail, host="www.chance.sk")) is None
    assert src.status()["rejected"]["unknown_url"] >= 3


def test_started_at_is_confirmation_anchor():
    """Potvrdenie sa kotví na začiatok požiadavky (started_at), nie na prijatie odpovede."""
    src = CaptureSource(clock=lambda: AT)
    assert src.accept(_item(DETAIL_PATH, load("detail-8834443"), at=AT, started_at=AT - 5)) is None
    fx = src._fixtures["8834443"][1]
    assert all(m.confirmed_at == AT - 5 for m in fx.markets)
    src2 = CaptureSource(clock=lambda: AT)
    assert src2.accept(_item(DETAIL_PATH, load("detail-8834443"), at=AT)) is None
    fx2 = src2._fixtures["8834443"][1]
    assert all(m.confirmed_at == AT for m in fx2.markets)


# ------------------------------------------------------------------------------------------ zlučovanie

def test_overview_then_detail_then_overview():
    """Detail doplní trhy zo zoznamu; novší zoznam prepíše len ceny trhov, ktoré nesie, a nič neodoberá."""
    src = CaptureSource(clock=lambda: AT + 100)
    assert src.accept(_item(LIST_PATH, load("overview-prematch"), at=AT)) is None
    n_over = len(src._fixtures["8834443"][1].markets)
    assert n_over == 2, n_over                # zoznam nesie 2 trhy (eventId 2312818146/47)
    assert src.accept(_item(DETAIL_PATH, load("detail-8834443"), at=AT + 10)) is None
    fx = src._fixtures["8834443"][1]
    assert len(fx.markets) == 446, len(fx.markets)   # detail doplnil plnú štruktúru
    assert src.accept(_item(LIST_PATH, load("overview-prematch"), at=AT + 20)) is None
    fx2 = src._fixtures["8834443"][1]
    assert len(fx2.markets) == 446, "zoznam nesmie odobrať trhy detailu"
    carried = {m.id: m for m in fx2.markets if m.id in ("2312818146", "2312818147")}
    assert all(m.confirmed_at == AT + 20 for m in carried.values())
    others = [m for m in fx2.markets if m.id not in carried]
    assert all(m.confirmed_at == AT + 10 for m in others), "cudzie trhy sa nepotvrdzujú zoznamom"


def test_detail_requeue_older_ignored():
    src = CaptureSource(clock=lambda: AT + 100)
    assert src.accept(_item(DETAIL_PATH, load("detail-8834443"), at=AT + 10)) is None
    before = src._fixtures["8834443"][1]
    assert src.accept(_item(DETAIL_PATH, load("detail-8834443"), at=AT + 5)) is None
    after = src._fixtures["8834443"][1]
    assert before is after or before == after
    assert all(m.confirmed_at == AT + 10 for m in after.markets)


def test_complete_detail_authoritative_for_market_set():
    """Úplný detail (GROUP_ALL) je autorita rozsahu: odchod trhu z ponuky sa aplikuje."""
    complete = load("detail-8834443")
    for t in complete["match"]["eventTables"]:
        if t.get("id") == "tid2315453524":
            t["boxes"] = [b for b in t["boxes"] if b.get("cells")]
    assert mapping.detail(complete, AT, MAX_AGE).complete is True
    src = CaptureSource(clock=lambda: AT + 100)
    assert src.accept(_item(DETAIL_PATH, load("detail-8834443"), at=AT)) is None   # neúplný: 446 trhov
    assert len(src._fixtures["8834443"][1].markets) == 446
    # úplná verzia bez jednej tabuľky (aj z GROUP_ALL) -> trhy tej tabuľky sa odstránia
    smaller = copy.deepcopy(complete)
    dropped = smaller["match"]["eventTables"].pop()
    dropped_id = str(dropped["id"])
    for g in smaller["match"]["eventTableGroups"]:
        if g.get("groupId") == "GROUP_ALL":
            g["tableIds"] = [t for t in g["tableIds"] if str(t) != dropped_id]
    assert mapping.detail(smaller, AT, MAX_AGE).complete is True
    assert src.accept(_item(DETAIL_PATH, smaller, at=AT + 10)) is None
    fx = src._fixtures["8834443"][1]
    dropped_events = {str(c["eventId"]) for b in dropped["boxes"] for c in b["cells"]}
    assert dropped_events, "odstránená tabuľka musí mať bunky"
    assert not (dropped_events & {m.id for m in fx.markets}), "úplný detail má odstrániť svoje trhy"
    assert len(fx.markets) < 446
    # oneskorený requeue staršieho úplného detailu sa zahodí
    assert src.accept(_item(DETAIL_PATH, complete, at=AT + 5)) is None
    assert src._fixtures["8834443"][1] == fx


def test_duplicate_accept_idempotent():
    src = CaptureSource(clock=lambda: AT)
    item = _item(DETAIL_PATH, load("detail-8834443"))
    assert src.accept(copy.deepcopy(item)) is None
    snap = src._fixtures["8834443"][1]
    assert src.accept(copy.deepcopy(item)) is None
    assert src._fixtures["8834443"][1] == snap
    assert src.status()["accepted"] == 2 and not src.status()["rejected"]


# ------------------------------------------------------------------------------------------ výstup

def test_health_fail_closed_and_coverage():
    src = CaptureSource(clock=lambda: AT)
    batch = src.collect()[0]
    assert batch.health.usable is False and batch.health.state == "syncing"
    assert src.accept(_item(LIST_PATH, load("overview-prematch"))) is None
    batch = src.collect()[0]
    assert batch.health.usable is True
    assert batch.coverage.declared.get("fixtures", 0) >= 1043
    assert batch.coverage.gaps, "medzery musia byť pomenované"
    assert any("challenge" in g for g in batch.coverage.gaps)


def test_plan_due_and_started_excluded():
    src = CaptureSource(clock=lambda: AT)
    assert src.accept(_item(LIST_PATH, load("overview-prematch"))) is None
    plan_now = src.plan(AT)
    assert plan_now["hot"] and not plan_now["wanted"]   # čerstvo potvrdené kurzy ešte nie sú due
    plan = src.plan(AT + 200)                           # o 200 s uz due (max_age 300, lead 120)
    assert plan["wanted"] and plan["hot"]
    assert "8834443" in plan["wanted"]
    # začatý zápas sa neplánuje
    raw = load("overview-prematch")
    for ss in raw["offerSuperSports"]:
        for t in ss.get("tabs") or []:
            for ca in t.get("offerCompetitionAnnuals") or []:
                for m in ca.get("matches") or []:
                    if m.get("id") == 8834443:
                        m["dateClosed"] = datetime.fromtimestamp(AT - 3600, timezone.utc).isoformat()
    src2 = CaptureSource(clock=lambda: AT)
    assert src2.accept(_item(LIST_PATH, raw)) is None
    assert "8834443" not in src2.plan(AT + 200)["wanted"]
    assert "8834443" not in src2.plan(AT + 200)["hot"]


def test_prune_old_started():
    src = CaptureSource(clock=lambda: AT)
    raw = load("overview-prematch")
    for ss in raw["offerSuperSports"]:
        for t in ss.get("tabs") or []:
            for ca in t.get("offerCompetitionAnnuals") or []:
                for m in ca.get("matches") or []:
                    if m.get("id") == 8834443:
                        m["dateClosed"] = datetime.fromtimestamp(AT - 7 * 3600, timezone.utc).isoformat()
    assert src.accept(_item(LIST_PATH, raw, at=AT)) is None
    assert "8834443" in src._fixtures
    src.collect()                             # prune beží v collect
    assert "8834443" not in src._fixtures


def test_wire_roundtrip():
    """Dávky zdroja prejdú wire.respond a RemoteAdapter rozhranie (/odds/v1)."""
    now = AT
    src = _source_with(load("detail-8834443"), now)
    store = OddsStore(clock=lambda: now)
    testkit.pump(src, store)
    status, payload = wire.respond(store, "/odds/v1/sources", {})
    assert status == 200 and payload and payload[0]["bookmaker"] == INFO.bookmaker
    status, payload = wire.respond(store, "/odds/v1/changes",
                                   {"bookmaker": INFO.bookmaker, "source": SOURCE, "epoch": "", "after": ""})
    assert status == 200 and any(f["id"] == "8834443" for f in payload["fixtures"])


# ------------------------------------------------------------------------------------------ arbitráž

def _future_detail(name: str = "detail-8834443", now: float | None = None) -> dict:
    """Detail so startom v budúcnosti voči reálnym hodinám (arb číta time.time())."""
    now = time.time() if now is None else now
    raw = load(name)
    raw["match"]["dateClosed"] = datetime.fromtimestamp(now + 7200, timezone.utc).isoformat()
    return raw


def test_valid_arbitrage_and_false_lookalikes():
    now = time.time()
    src = CaptureSource(clock=lambda: now)
    assert src.accept(_item(DETAIL_PATH, _future_detail(now=now), at=now)) is None
    events, _ = _export(src, now)
    assert len(events) == 1
    ev = events[0]
    keys = set(ev.markets)
    assert "h2h_regtime" in keys             # hokejový víťaz riadneho času sa preklasifikuje
    total_key = next(k for k in keys if k.startswith("rt_totals_"))
    # platná arbitráž: Chance under + rival over na tom istom totale
    under = ev.markets[total_key]["under"][0].price
    rival_over = 1.0 / (1.0 - 1.0 / under) * 1.05 if under > 1.0 else None
    assert rival_over and rival_over > 1.0
    rival = testkit.rival(ev, "RivalBook", {total_key: {"over": rival_over}}, updated=now)
    found = testkit.surebets(events, [rival])
    assert any(s.market == total_key and s.profit_pct > 0 for s in found), found
    # rovnaká rodina (TipsportSK) sa nikdy nespári s Chance – žiadna „arbitráž“ medzi kanálmi
    same_family = testkit.rival(ev, "TipsportSK", {total_key: {"over": rival_over}}, updated=now)
    assert not testkit.surebets(events, [same_family])
    # expirovaná snímka (confirmed_at starší než max_age) sa do arbitráže nedostane
    old_src = CaptureSource(clock=lambda: now - 700)
    assert old_src.accept(_item(DETAIL_PATH, _future_detail(now=now - 700), at=now - 700)) is None
    old_events, _ = _export(old_src, now)
    assert not testkit.surebets(old_events, [testkit.rival(ev, "RivalBook",
                                                           {total_key: {"over": rival_over}}, updated=now)])
    # pozastavené trhy sa neposielajú do arbitráže
    suspended = _future_detail(now=now)
    for t in suspended["match"]["eventTables"]:
        for b in t.get("boxes") or []:
            for c in b.get("cells") or []:
                c["active"] = False
    src2 = CaptureSource(clock=lambda: now)
    assert src2.accept(_item(DETAIL_PATH, suspended, at=now)) is None
    ev2, _ = _export(src2, now)
    assert not ev2 or not testkit.surebets(ev2, [testkit.rival(ev2[0], "RivalBook",
                                                               {total_key: {"over": rival_over}},
                                                               updated=now)])


def run() -> None:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
        print(f"  {test.__name__}: OK")
    print(f"{INFO.bookmaker} kontrakt a arbitráž: OK – {len(tests)} testov")


if __name__ == "__main__":
    run()
