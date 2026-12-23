"""Offline testy C4 replay harnessu cielenej revalidácie SynotTipu (bez siete a hodín steny).

Dokladajú pre rodiča (integrátor):
  1. harness nekalkuluje tempo – konzumuje konečné sloty; skutočný `adaptive-rate.mjs` cez
     `synottip-replay-slots.mjs` drží desired 10 rps pod interným stropom 1 rps (a learned 0.6),
     pričom sa reálny limit nemení (žiadne povolenie sa nevydáva, scenár je čisto offline);
  2. jeden zdieľaný rozpočet: slot = najviac jedna upstream požiadavka, dedup nešetrí rozpočet,
     ohraničená požička (`borrow_max`) a garancia pozadia;
  3. úspech len zo skutočného pozorovania novšieho než začiatok požiadavky s presnými trhmi/výbermi,
     stavmi, TTL a hranicami – „reconfirmed price“, nie „verified arb“.

Spustenie: python -m surebet.bookmakers.synottip.tests_revalidation_replay
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from ...ingestion.refresh import RefreshRequest
from . import INFO
from .revalidation_replay import (RECORDED, BudgetLedger, RevalidationReplay, decode_record,
                                  map_capture, observe)

MAIN = "prematch_ext_3925289"     # Bodo Glimt - LASK Linz, 194 trhov / 754 kurzov (reálny záznam)
PROBES = ("probe_ext_3906268", "probe_ext_3966550", "probe_ext_3990278", "probe_ext_3993929")
ROOT = Path(__file__).resolve().parents[3]


def _slots(step: float, count: int, start: float = 0.0) -> list[float]:
    """Fixné offline sloty (testové zadanie, nie výpočet tempa)."""
    return [round(start + i * step, 6) for i in range(count)]


def _real_ids() -> tuple[str, list[str]]:
    fx = map_capture(MAIN, 1.0)
    market = fx.markets[0]
    return market.id, [s.id for s in market.selections]


def _base(spec: dict | None = None) -> dict:
    base = {
        "bookmaker": INFO.bookmaker, "horizon": 90.0, "fetch_latency_sec": 1.5,
        "slots": _slots(0.5, 200),
        "initial": [MAIN],
        "captures": [], "requests": [],
    }
    base.update(spec or {})
    return base


def _run(spec: dict) -> dict:
    return RevalidationReplay(spec).run()


def _by_candidate(report: dict, cand: str) -> dict:
    rows = [r for r in report["requests"] if r["candidate_id"] == cand]
    assert len(rows) == 1, rows
    return rows[0]


def test_recorded_fixture_ids_and_native_row_match():
    """Záznamy sa mapujú na natívne EventID a riadok v tele naozaj nesie požadované ID."""
    for name, (_sport, eid) in RECORDED.items():
        _path, event = decode_record(name)
        assert str(event.get("Id")) == str(eid), (name, event.get("Id"), eid)
        fx = map_capture(name, 5.0)
        assert fx.id == str(eid) and fx.status == "open" and not fx.live
        assert all(m.confirmed_at == 5.0 for m in fx.markets)
    fx = map_capture(MAIN, 5.0)
    assert len(fx.markets) == 194 and sum(len(m.selections) for m in fx.markets) == 754
    assert fx.max_age == 300.0, "kandidátske TTL je zdieľané unified 300 s, nie legacy 360"


def test_desired10_internal_hard1_and_no_grant_via_real_adaptive_rate():
    """Skutočný `adaptive-rate.mjs` (virtuálne hodiny, bez siete): config desired=10, ale interný
    strop je 1 rps a naučené 0.6. Sloty nikdy neprekročia interný strop; bez grantu
    (`synottip_hard_max_rps` absent) hard = initial = 1 rps – žiadny rast, žiadne reálne povolenie."""
    if shutil.which("node") is None:
        print("    (node nie je dostupný – kontrola generátora preskočená, invarianty slotov platia)")
        return
    out = subprocess.run(["node", str(ROOT / "tools/bet365-cdp/synottip-replay-slots.mjs")],
                         capture_output=True, text=True, cwd=ROOT, timeout=60)
    assert out.returncode == 0, out.stderr[-500:]
    doc = json.loads(out.stdout)
    assert doc["desired"] == 10.0, "v reálnej konfigurácii je desired 10 rps"
    assert doc["hard"] == 1.0, "interný strop kolektora ostáva 1 rps aj pri desired 10"
    assert doc["current"] == 0.6 and doc["initial"] == 1.0
    gaps = [round(b - a, 6) for a, b in zip(doc["slots"], doc["slots"][1:])]
    assert min(gaps) >= 1.0 / doc["hard"] - 1e-6, "žiadny slot nie je rýchlejší než interný strop"
    # replay nad skutočnými slotmi: report potvrdí, že tempo drží interný strop, nie desired
    report = _run({**_base(), "slots": doc["slots"], "slot_provenance": {
        "desired": doc["desired"], "hard": doc["hard"], "current": doc["current"],
        "generator": "tools/bet365-cdp/synottip-replay-slots.mjs"}})
    s = report["slots"]
    assert s["desired_never_exceeded"] is True and s["effective_rate_rps"] <= 1.0 + 1e-6
    assert s["desired_cap_rps"] == 10.0 and s["hard_cap_rps"] == 1.0
    # no-grant: bez explicitného hard_max v cfg AdaptiveRate nerastie – hard = initial = 1 rps.
    # Overené cez rovnaký regulátor s konfiguráciou bez grantu:
    probe = subprocess.run(["node", "-e", """
const {AdaptiveRate} = await import('./tools/bet365-cdp/adaptive-rate.mjs');
let now = 0;
const d = {cfg: {synottip_rps: 1}, now: () => now, sleep: async ms => { now += ms / 1000; }, load: () => ({adaptive_rate: {current: 0.6}})};
const rate = new AdaptiveRate(d, 'synottip', 1, 1, 1);
console.log(JSON.stringify({hard: rate.hard, initial: rate.initial, ceiling: rate.ceiling, current: rate.current}));
"""], capture_output=True, text=True, cwd=ROOT, timeout=60)
    assert probe.returncode == 0, probe.stderr[-500:]
    nogrant = json.loads(probe.stdout)
    assert nogrant["hard"] == 1.0 and nogrant["ceiling"] == 1.0, \
        "bez grantu je stropom pôvodné tempo: žiadny rast, žiadne nové povolenie"


def test_dense_slot_claim_still_bottled_by_shared_budget():
    """Aj keby sloty prišli hustejšie (napr. naučené tempo by stúplo pod interným stropom),
    rozpočet je stále jeden zdieľaný: fetch + pozadie spolu nikdy neprekročia počet slotov."""
    dense = _slots(1.0, 60)                     # interný strop 1 rps naplnený
    spec = _base({"slots": dense,
                  "captures": [{"fixture": "probe_ext_3906268", "at": 0.5, "period_sec": 2.0}],
                  "requests": [{"at": 0.2, "fixture": MAIN, "force_fresh": True,
                                "deadline_ms": 6000, "candidate_id": "dense"}]})
    report = _run(spec)
    assert report["slots"]["no_extra_requests"] is True
    assert report["stats"]["fetches"] == 1
    assert _by_candidate(report, "dense")["status"] == "refreshed"
    assert _by_candidate(report, "dense")["outcome"] == "reconfirmed_price"


def test_force_fresh_reconfirms_exact_market_and_selection():
    """force_fresh revalidácia: odpoveď s reálnymi trhmi/výbermi v lehote -> refreshed,
    report nesie reálne kurzy s capture časom novším než začiatok požiadavky."""
    mid, sids = _real_ids()
    spec = _base({"requests": [{"at": 1.0, "fixture": MAIN, "force_fresh": True, "deadline_ms": 8000,
                                "market_ids": [mid], "selection_ids": sids, "candidate_id": "exact"}]})
    report = _run(spec)
    row = _by_candidate(report, "exact")
    assert row["status"] == "refreshed" and row["outcome"] == "reconfirmed_price"
    assert row["matched_markets"] is True and row["matched_selections"] is True
    assert mid in row["markets"] and row["markets"][mid]["trusted"] is True
    assert row["markets"][mid]["confirmed_at"] > 1.0, "dôkaz je z capture novšieho než požiadavka"
    assert set(row["markets"][mid]["prices"]) == set(sids)
    assert all(p and p > 1 for p in row["markets"][mid]["prices"].values())
    assert "verified" not in json.dumps(row), "žiadne tvrdenie o overenej arbitráži"


def test_dedup_shared_fetch_with_individual_deadlines():
    """Dedup podľa zápasu počas letu: jedna upstream požiadavka pre dvoch čakateľov,
    každý s vlastnou lehotou. Krátky čakateľ timeoutuje v JEHO lehote, zdieľaný fetch beží
    ďalej a dlhší čakateľ sa potvrdí. Dlh nenesie rozpočet navyše."""
    spec = _base({"requests": [
        {"at": 1.0, "fixture": MAIN, "force_fresh": True, "deadline_ms": 8000, "candidate_id": "long"},
        {"at": 1.1, "fixture": MAIN, "force_fresh": True, "deadline_ms": 1000, "candidate_id": "short"}]})
    report = _run(spec)
    assert report["stats"]["fetches"] == 1, "dedup: jedna upstream požiadavka, nie dve"
    long_row = _by_candidate(report, "long")
    short_row = _by_candidate(report, "short")
    assert long_row["deduplicated"] is False and long_row["status"] == "refreshed"
    assert short_row["deduplicated"] is True and short_row["status"] == "timeout"
    assert short_row["error"] == "deadline_before_proof" and short_row["elapsed_ms"] == 1000
    assert long_row["outcome"] == "reconfirmed_price"
    # dedup kľúč nie je deadline: rovnaká lehota dvoch požiadaviek ich NEzdruží
    spec2 = _base({"requests": [
        {"at": 1.0, "fixture": MAIN, "force_fresh": True, "deadline_ms": 8000, "candidate_id": "a"},
        {"at": 20.0, "fixture": MAIN, "force_fresh": True, "deadline_ms": 8000, "candidate_id": "b"}]})
    report2 = _run(spec2)
    assert report2["stats"]["fetches"] == 2, "rovnaký deadline nie je dedup kľúč – druhá požiadavka je nová"
    assert all(r["deduplicated"] is False for r in report2["requests"])


def test_joiner_never_reconfirmed_by_evidence_older_than_own_request():
    """Neskorý čakateľ (joiner) sa nesmie potvrdiť dôkazom, ktorý vznikol pred JEHO požiadavkou –
    ani keď je zdieľaný capture v lehote. Dedup ho pripojí k letu, ale okno je individuálne."""
    spec = _base({"requests": [
        {"at": 1.0, "fixture": MAIN, "force_fresh": True, "deadline_ms": 8000, "candidate_id": "leader"},
        {"at": 1.2, "fixture": MAIN, "force_fresh": True, "deadline_ms": 8000, "candidate_id": "joiner"}],
        "fetch_latency_sec": 1.0})
    # leader fetch slot 1.5 -> capture 2.5 > joiner 1.2: joiner by mal prejsť rovnakým capture,
    spec["requests"][1]["at"] = 3.0
    spec["requests"][1]["deadline_ms"] = 800        # dokončenie jeho fetchu (slot 3.5+1.0=4.5) je za lehotou 3.8
    report = _run(spec)
    joiner = _by_candidate(report, "joiner")
    assert joiner["deduplicated"] is False, "po uzavretí entry ide joiner vlastnou cestou"
    assert joiner["status"] == "timeout", "nesmie sa potvrdiť starým capture z 2.5 a nový nestihne lehotu"
    assert joiner["error"] == "deadline_before_proof"
    leader = _by_candidate(report, "leader")
    assert leader["status"] == "refreshed"
    # a priamo predikát: capture v čase 2.5 nepotvrdí požiadavku z času 3.0
    snap_fx = map_capture(MAIN, 2.5)
    from .revalidation_replay import Snapshot
    req = RefreshRequest(bookmaker=INFO.bookmaker, fixture_id=str(RECORDED[MAIN][1]), force_fresh=True,
                         deadline_ms=4000)
    ok, why = observe(Snapshot(snap_fx, 2.5), req, 3.4, 3.0)
    assert ok is False and why == "evidence_predates_request"


def test_no_new_observation_means_timeout_not_success():
    """Žiadne sloty pre revalidáciu (alebo žiadne sloty vôbec) -> timeout, nikdy nie vymyslený
    úspech: kurz sa bez nového capture nepotvrdí."""
    spec = _base({"slots": [],
                  "requests": [{"at": 1.0, "fixture": MAIN, "force_fresh": True,
                                "deadline_ms": 3000, "candidate_id": "nostamp"}]})
    report = _run(spec)
    row = _by_candidate(report, "nostamp")
    assert row["status"] == "timeout" and row["outcome"] == "failed_to_reconfirm"
    assert row["error"] in ("deadline_before_proof", "slots_exhausted_before_proof")
    assert report["stats"]["fetches"] == 0
    # existujúce capture PRED požiadavkou bez nového dôkazu nestačí ani keď je TTL v poriadku
    spec2 = _base({"requests": [{"at": 1.0, "fixture": MAIN, "force_fresh": True,
                                 "deadline_ms": 2500, "candidate_id": "stale"}],
                   "captures": [{"fixture": MAIN, "at": 0.5}]})
    # capture z 0.5 je starší než požiadavka (1.0); force_fresh ho nesmie akceptovať
    report2 = _run({**spec2, "slots": _slots(50.0, 2)})   # sloty až dávno po lehote
    row2 = _by_candidate(report2, "stale")
    assert row2["status"] == "timeout"


def test_fresh_enough_shortcut_without_new_request():
    """Ne-force požiadavka nad čerstvým záznamom sa obslúži bez upstream slotu (fresh_enough)."""
    mid, sids = _real_ids()
    spec = _base({"requests": [{"at": 2.0, "fixture": MAIN, "force_fresh": False,
                                "market_ids": [mid], "selection_ids": sids,
                                "deadline_ms": 4000, "candidate_id": "fresh"}]})
    report = _run(spec)
    row = _by_candidate(report, "fresh")
    assert row["status"] == "fresh_enough" and row["outcome"] == "fresh_enough"
    assert report["stats"]["fetches"] == 0, "skratka nežerie rozpočet"
    # force_fresh tú istú požiadavku pošle cez rozpočet
    spec["requests"][0]["force_fresh"] = True
    report2 = _run(spec)
    assert report2["stats"]["fetches"] == 1
    assert _by_candidate(report2, "fresh")["status"] == "refreshed"


def test_exact_missing_market_or_selection_fails_closed():
    """Požiadavka na trh/výber, ktorý v odpovedi nie je, sa nepotvrdí – ani ked' fetch beží:
    404-inexistent ID -> not_found; dropnutý trh vo verify capture -> not_found."""
    mid, sids = _real_ids()
    ghost = "999999999"
    spec = _base({"requests": [
        {"at": 1.0, "fixture": MAIN, "force_fresh": True, "market_ids": [ghost],
         "deadline_ms": 8000, "candidate_id": "ghost-market"},
        {"at": 20.0, "fixture": MAIN, "force_fresh": True, "market_ids": [mid],
         "selection_ids": [ghost], "deadline_ms": 8000, "candidate_id": "ghost-selection"}],
        "verify": [{"fixture": MAIN}]})
    report = _run(spec)
    gm = _by_candidate(report, "ghost-market")
    gs = _by_candidate(report, "ghost-selection")
    assert gm["status"] == "not_found" and gm["error"] == "requested_markets_or_selections_missing"
    assert gs["status"] == "not_found" and gs["error"] == "requested_markets_or_selections_missing"
    # dropnutý reálny trh vo verify odpovedi: chýbajúci trh sa nemôže potvrdiť
    spec2 = _base({"verify": [{"fixture": MAIN, "drop_markets": [mid]}],
                   "requests": [{"at": 1.0, "fixture": MAIN, "force_fresh": True, "market_ids": [mid],
                                 "deadline_ms": 8000, "candidate_id": "dropped"}]})
    row = _by_candidate(_run(spec2), "dropped")
    assert row["status"] == "not_found" and row["outcome"] == "failed_to_reconfirm"


def test_suspended_closed_live_or_started_never_reconfirm():
    """Znovuotvorenie/nesvieži/stavové potvrdenia sú zakázané: suspendovaný, zatvorený, živý alebo
    už začatý zápas sa nikdy nepotvrdí – ani keď capture príde v lehote."""
    mid, _sids = _real_ids()
    for label, mut in (("suspended", {"suspend_fixture": True}),
                       ("closed", {"close_fixture": True}),
                       ("live", {"mark_live": True}),
                       ("started", {"start": 0.5})):
        spec = _base({"verify": [{"fixture": MAIN, **mut}],
                      "requests": [{"at": 1.0, "fixture": MAIN, "force_fresh": True,
                                    "market_ids": [mid], "deadline_ms": 8000, "candidate_id": label}]})
        row = _by_candidate(_run(spec), label)
        assert row["status"] == "not_found", (label, row["status"], row["error"])
        assert row["error"] in (f"fixture_status:{label}", "fixture_live", "fixture_already_started",
                                "fixture_status:closed", "fixture_status:suspended"), row["error"]
        assert row["outcome"] == "failed_to_reconfirm"
    # výber bez kurzu (neponúkaný, cena stiahnutá) sa nepotvrdí ako ponúkaný
    spec = _base({"verify": [{"fixture": MAIN, "close_fixture": False,
                              "price_overrides": {f"{mid}/{_real_ids()[1][0]}": None}}],
                  "requests": [{"at": 1.0, "fixture": MAIN, "force_fresh": True,
                                "market_ids": [mid], "selection_ids": [_real_ids()[1][0]],
                                "deadline_ms": 8000, "candidate_id": "unpriced"}]})
    row = _by_candidate(_run(spec), "unpriced")
    assert row["status"] == "not_found" and row["outcome"] == "failed_to_reconfirm"
    assert not row["matched_selections"] and not row["markets"]


def test_ttl_expired_evidence_fails_even_within_deadline():
    """Dôkaz starší než min(max_confirmed_age, eff TTL) sa nikdy nepotvrdí; TTL plynie od vlastného
    času capture, nie od vyhodnotenia. Nový capture v lehote naopak potvrdí (sanity kontrola dráhy)."""
    mid, _sids = _real_ids()
    # sanity: force=False požiadavka v čase 200 nemá čerstvý záznam (capture 0.001 je mimo
    # max_confirmed_age 15 s), ale nový capture z dedup fetchu v lehote ju potvrdí
    spec = _base({"captures": [],
                  "requests": [{"at": 200.0, "fixture": MAIN, "force_fresh": False,
                                "market_ids": [mid], "deadline_ms": 20000,
                                "max_confirmed_age_sec": 15.0, "candidate_id": "aged"}],
                  "slots": _slots(0.5, 200, start=199.0)})
    row = _by_candidate(_run(spec), "aged")
    assert row["status"] == "refreshed", "nový capture v lehote ju potvrdí (sanity kontrola dráhy)"
    # čistá TTL kontrola na predikáte: capture starší než eff TTL voči now sa zamietne
    # aj pri veľkom max_confirmed_age – TTL je horná hranica okna, nie len vekový filter
    from .revalidation_replay import Snapshot
    snap = Snapshot(map_capture(MAIN, 10.0), 10.0)
    req = RefreshRequest(bookmaker=INFO.bookmaker, fixture_id=str(RECORDED[MAIN][1]),
                         market_ids=(mid,), deadline_ms=4000, max_confirmed_age_sec=400.0)
    ok, why = observe(snap, req, 10.0 + 300.0 + 1.0, 5.0)   # now - at = 301 > min(400, 300 TTL)
    assert ok is False and why == "evidence_outside_ttl_or_age_window"
    # a symetricky: max_confirmed_age je prísnejšia než TTL -> zlyhá na veku aj pri čerstvom TTL
    req2 = RefreshRequest(bookmaker=INFO.bookmaker, fixture_id=str(RECORDED[MAIN][1]),
                          market_ids=(mid,), deadline_ms=4000, max_confirmed_age_sec=5.0)
    ok2, why2 = observe(snap, req2, 10.0 + 6.0, 5.0)        # now - at = 6 > min(5, 300)
    assert ok2 is False and why2 == "evidence_outside_ttl_or_age_window"
    ok3, _why3 = observe(snap, req2, 10.0 + 4.0, 5.0)       # v okne
    assert ok3 is True

def test_budget_bounded_borrow_and_background_floor():
    """Účtovná kniha: work-conserving dispatch nikdy nepremešká slot s prácou; osamelá strana si
    nevyužité turny druhej bezplatne požičiava (bez dlhu); účtovný dlh pri súbežnej práci je
    ohraničený borrow_max a spláca sa preferenciou veriteľa – floor pozadia drží."""
    led = BudgetLedger(reserve_share=0.5, borrow_max=4)
    # 1) len revalidácia má prácu: VŠETKY sloty obslúži (žiadne zámerné idle), požičky bez dlhu
    lanes = [led.allocate(refresh_work=True, background_work=False) for _ in range(12)]
    assert lanes == ["revalidation"] * 12 and led.idle == 0, lanes
    assert led.deficit == 0, "bezplatné požičky osamelej práce netvoria dlh"
    assert led.borrowed["revalidation"] > 0, "požička nevyužitých turnov pozadia je doložená"
    assert led.as_dict()["bounded"] is True
    # 2) len pozadie má prácu: symetricky využije aj rezervu revalidácie
    led1b = BudgetLedger(reserve_share=0.5, borrow_max=4)
    lanes1b = [led1b.allocate(refresh_work=False, background_work=True) for _ in range(10)]
    assert lanes1b == ["background"] * 10 and led1b.deficit == 0
    assert led1b.borrowed["background"] > 0
    # 3) bez práce: jediný prípad idle slotu
    led1c = BudgetLedger()
    assert led1c.allocate(refresh_work=False, background_work=False) is None and led1c.idle == 1
    # 4) trvalá práca oboch strán: podiely zbiehajú k reserve/floor s odchýlkou v rámci borrow_max,
    #    hladovanie žiadnej strany je zhora ohraničené
    led2 = BudgetLedger(reserve_share=0.5, borrow_max=4)
    out = [led2.allocate(refresh_work=True, background_work=True) for _ in range(200)]
    rv, bg = out.count("revalidation"), out.count("background")
    assert rv > 0 and bg > 0 and abs(rv - bg) <= 2 * 4 + 1, f"floor aj rezerva držia pomer: {rv}/{bg}"
    assert led2.as_dict()["bounded"] is True and led2.idle == 0
    # žiadna postupnosť 2*borrow_max+2 po sebe idúcich slotov nevynechá pozadie
    worst = max((len(run) for run in "".join("R" if l == "revalidation" else "." for l in out).split(".")),
                default=0)
    assert worst <= 2 * 4 + 1, f"hladovanie pozadia je ohraničené: {worst}"
    # 5) nesymetrický podiel: reserve 0.25 -> pozadie má floor 0.75
    led3 = BudgetLedger(reserve_share=0.25, borrow_max=4)
    out3 = [led3.allocate(refresh_work=True, background_work=True) for _ in range(400)]
    share_rv = out3.count("revalidation") / len(out3)
    assert 0.10 <= share_rv <= 0.40, f"podiel revalidácie sa drží okolo rezervy: {share_rv}"
    assert led3.as_dict()["bounded"] is True


def test_end_to_end_floor_and_borrow_in_replay():
    """End-to-end: sloty jediného zdieľaného rozpočtu obsluhujú pozadie aj revalidáciu; dedup
    nešetrí ani nepridáva rozpočet a hladovanie pozadia je ohraničené."""
    spec = _base({
        "slots": _slots(0.5, 60),
        "captures": [{"fixture": "probe_ext_3906268", "at": 0.0, "period_sec": 1.0}],
        "initial": [MAIN, "probe_ext_3906268"],
        "requests": [
            {"at": 0.5, "fixture": MAIN, "force_fresh": True, "deadline_ms": 9000, "candidate_id": "r1"},
            {"at": 0.6, "fixture": MAIN, "force_fresh": True, "deadline_ms": 9000, "candidate_id": "r2"},
            {"at": 12.0, "fixture": MAIN, "force_fresh": True, "deadline_ms": 9000, "candidate_id": "r3"}]})
    report = _run(spec)
    assert report["slots"]["no_extra_requests"] is True
    assert report["stats"]["fetches"] == 2, "dedup zdieľa fetch pre r1+r2; r3 je nový"
    assert report["stats"]["bg_captures"] >= 5, "pozadie sa nehladovaní ani pri práci revalidácie"
    assert report["budget"]["bounded"] is True
    assert abs(report["budget"]["deficit"]) <= report["budget"]["borrow_max"]
    statuses = {r["candidate_id"]: r["status"] for r in report["requests"]}
    assert statuses == {"r1": "refreshed", "r2": "refreshed", "r3": "refreshed"}, statuses
    assert report["verdicts"]["reconfirmed_price"] == 3


def test_report_schema_and_honest_labels():
    """Report nesie doložiteľné polia a úspech je výslovne „reconfirmed price“."""
    mid, sids = _real_ids()
    spec = _base({"slot_provenance": {"generator": "test-fixed-slots"},
                  "requests": [{"at": 0.5, "fixture": MAIN, "force_fresh": True,
                                "market_ids": [mid], "selection_ids": sids,
                                "deadline_ms": 8000, "candidate_id": "doc"}]})
    report = _run(spec)
    assert report["schema"] == "synottip-revalidation-replay/1"
    assert set(report["verdicts"]) == {"reconfirmed_price", "fresh_enough", "failed_to_reconfirm", "total"}
    text = json.dumps(report, ensure_ascii=False)
    assert "verified_arb" not in text and "verified arb" not in text
    row = _by_candidate(report, "doc")
    assert row["outcome"] == "reconfirmed_price" and row["elapsed_ms"] > 0
    # report nesmie tvrdiť súhlas so stropom, ktorý sloty porušujú – podvod sa pozná:
    lying = _base({"slot_provenance": {"desired": 10, "hard": 1, "generator": "test-fixed-slots"}})
    assert _run(lying)["slots"]["desired_never_exceeded"] is False, \
        "fixné testovacie sloty 2 rps sú nad interným stropom 1 rps a report to musí ukázať"


def test_inspector_reprices_all_three_outcomes_after_targeted_observation():
    """Modelový 1X2: druhá kniha a zmeny cien sú syntetické, ID trhu/výberov zo záznamu."""
    from ...inspector.revalidator import ArbRevalidator, STATE_CONFIRMED, STATE_INVALIDATED

    mid, (home, draw, away) = _real_ids()
    peer = map_capture(MAIN, 40, price_overrides={f"{mid}/{s}": 3 for s in (draw, away)})
    for new_price, expected in ((3.3, STATE_CONFIRMED), (2.4, STATE_INVALIDATED)):
        replay = RevalidationReplay(_base({"slots": [41], "verify": [
            {"fixture": MAIN, "price_overrides": {f"{mid}/{home}": new_price}}]}))
        now = 40.

        class OfflineHub:
            def current_fixture(self, bk, src, fid, at, *, market_id=None):
                assert fid == peer.id and market_id == mid
                fx = peer if bk == "Peer" else replay.store.get(fid, at).fixture
                # One continuous replay stream per book, no transport expiry.
                return fx, None, (bk, 1, 1)

            def refresh_market(self, bk, src, req):
                nonlocal now
                assert bk == INFO.bookmaker and req.selection_ids == (home,)
                replay._push(now, "request", req)
                report = replay.run()
                assert report["stats"]["fetches"] == 1
                result = replay._entries[req.fixture_id].waiters[0].result
                now += result.elapsed_ms / 1000
                return result

        opp = {"key": "offline-1x2", "profit": 1., "market": "h2h", "settlement": "verified",
               "klass": "confirmed", "stake": 100.0, "event": {"sport": "soccer"}, "legs": [
            {"bookmaker": bk, "source": "offline", "fixture": peer.id, "market_id": mid,
             "selection_id": sid, "price": price, "outcome": outcome}
            for bk, sid, price, outcome in ((INFO.bookmaker, home, 3.1, "home"), ("Peer", draw, 3., "draw"), ("Peer", away, 3., "away"))]}
        validator = ArbRevalidator(OfflineHub(), clock=lambda: now)
        try:
            result = validator.revalidate_sync(opp)
        finally:
            validator.close()
        assert result["status"] == expected, result
        theoretical = round(100 * (1 / (1 / new_price + 2 / 3) - 1), 3)
        alloc = result["allocation"]
        if expected == STATE_CONFIRMED:
            # new_price == 3.3: stakes (31, 34, 35), payouts (102.3, 102.0, 105.0), worst 102.0,
            # actual profit 2.0 %, theoretical 3.125 %.
            assert alloc is not None and alloc["valid"], result
            assert [l["stake"] for l in alloc["legs"]] == [31.0, 34.0, 35.0], alloc["legs"]
            assert [l["payout"] for l in alloc["legs"]] == [102.3, 102.0, 105.0], alloc["legs"]
            assert alloc["total_stake"] == 100.0 and alloc["worst_payout"] == 102.0, alloc
            assert alloc["profit_pct"] == 2.0, alloc["profit_pct"]
            assert round(alloc["theoretical_profit_pct"], 3) == 3.125, alloc["theoretical_profit_pct"]
            assert result["confirmed_profit"] == 2.0, result["confirmed_profit"]
            assert theoretical == 3.125 and result["confirmed_profit"] != theoretical
        else:
            # new_price == 2.4 (profit_dropped): theoretical -7.692 %, actual rounded -7.7 %,
            # stakes (38.46, 30.77, 30.77), payouts (92.3, 92.31, 92.31), worst 92.3.
            assert alloc is None, result
            assert result["reason"] == "profit_dropped:-7.70%", result["reason"]
            worst = min(round(stake * odd, 2) for stake, odd in
                        zip((38.46, 30.77, 30.77), (new_price, 3.0, 3.0)))
            assert worst == 92.30 and theoretical == -7.692
            assert result["confirmed_profit"] == round(worst - 100., 2) == -7.70


def run() -> None:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
        print(f"  {test.__name__}: OK")
    print(f"{INFO.bookmaker} revalidačný replay harness: OK – {len(tests)} testov")


if __name__ == "__main__":
    run()
