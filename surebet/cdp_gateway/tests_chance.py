"""Offline testy zapojenia Chance do CDP brány (PR #13): fixture → ingest → plan → export cez
reálnu Gateway, default OFF (statické veto denied_403 v kanonickom source_budgets.json),
denied/STOP a izolácia od Tipsportu. Povolenie sa simuluje LEN izolovanou testovacou konfiguráciou
(temp source_budgets.json + bookmakers.json) – trvalý register sa nemení a veto sa neuvoľňuje.
Spúšťa ich run() v tests.py (a tým aj surebet.tests)."""
from __future__ import annotations

import gzip
import json
import tempfile
import types
from pathlib import Path
from unittest.mock import patch

from ..bookmaker_config import load_bookmaker_config
from ..bookmakers.chance import INFO
from ..bookmakers.chance import cdp_source as chance_mod
from ..ingestion import registry, wire
from ..ingestion.registry import BookmakerInfo
from . import gateway as mod
from .gateway import Gateway

FIX = Path(__file__).parent.parent / "bookmakers" / "chance" / "fixtures"
AT = 1_766_950_000.0
LIST_URL = "https://www.chance.sk/rest/offer/v2/offer?limit=3000"
DETAIL_URL = "https://www.chance.sk/rest/offer/v3/matches/8834443?fromResults=false"


class _Clock:
    def __init__(self, t: float) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def _load(name: str):
    with gzip.open(FIX / f"{name}.json.gz") as f:
        return json.loads(f.read())


def _item(url: str, data, at: float) -> dict:
    return {"url": url, "body": None, "data": data, "captured_at": at}


def _fake_site(site: str, hosts: tuple[str, ...], bookmaker: str) -> types.ModuleType:
    """Minimálny cdp_source pre vedľajšiu stránku (skutočný je len chance_mod)."""
    m = types.ModuleType(f"fake_{site}_cdp_source")
    m.SITE, m.HOSTS, m.SOURCE = site, hosts, "prematch"
    info = BookmakerInfo(key=site, bookmaker=bookmaker, family=bookmaker, site="",
                         prematch=True, live=False)

    class CaptureSource:
        def __init__(self, clock=None) -> None:
            self.info = info

        def accept(self, item):
            return None

        def collect(self):
            return []

        def resync(self, source):
            pass

        def plan(self, now, peers):
            return {"wanted": [], "hot": []}

        def status(self):
            return {}

    m.CaptureSource = CaptureSource
    return m


def _isolated_central(tmp: Path, *, chance_enabled: bool, tipsport_enabled: bool = True):
    """Izolovaná testovacia konfigurácia: temp source_budgets.json (bez active_restriction) +
    bookmakers.json, odvodené z kanonického registry (KNOWN_SITES + infos) – žiadny duplicitný
    zoznam. Trvalý register surebet/source_budgets.json (s denied_403) sa NEdotýka."""
    infos = registry.infos()
    budgets = tmp / "source_budgets.json"
    budgets.write_text(json.dumps({"schema": "surebet-source-budgets/1", "sources": {
        key: {"bookmaker": infos[key].bookmaker, "authorized_max_rps": 1.0,
              "technical_max_rps": 1.0, "legacy_operating_rps": 1.0}
        for key in mod.KNOWN_SITES}}))
    books = tmp / "bookmakers.json"
    books.write_text(json.dumps({"schema": "surebet-bookmakers-config/1", "bookmakers": {
        "chance": {"enabled": chance_enabled, "mode": "cdp"},
        "tipsport": {"enabled": tipsport_enabled, "mode": "cdp"},
    }}))
    return load_bookmaker_config(books, budgets_path=budgets)


def _gateway(tmp: Path, central, clock: _Clock) -> Gateway:
    modules = {"chance": chance_mod,
               "tipsport": _fake_site("tipsport", ("tipsport.sk",), "TipsportSK")}
    with patch.object(mod, "load_bookmaker_config", lambda: central):
        return Gateway([], tmp, clock=clock, lock_dir="", modules=modules)


def test_chance_ingest_plan_export() -> None:
    """Povolená Chance (izolovaná konfigurácia): reálny ingest fixture → pump → plan → /odds/v1
    export; identita ChanceSK; legacy aux sa pri first-class stránke neregistruje."""
    clock = _Clock(AT + 60)
    with tempfile.TemporaryDirectory() as tmp:
        gw = _gateway(Path(tmp), _isolated_central(Path(tmp), chance_enabled=True), clock)
        assert "chance" in gw.sites and "tipsport" in gw.sites
        assert "chance" not in gw.aux, "first-class stránka: legacy aux kanál sa neregistruje"
        assert gw.site_for_bookmaker("ChanceSK") == "chance", "kanonická identita ChanceSK"
        reply = gw.ingest([_item(LIST_URL, _load("overview-prematch"), AT),
                           _item(DETAIL_URL, _load("detail-8834443"), AT + 10)], "prematch")
        assert reply["accepted"] == 2 and not reply["rejected"], reply
        gw.pump("chance")
        plan = gw.plan()
        assert "chance" in plan["sites"] and "chance" not in plan["disabled"]
        assert plan["hot"]["chance"], "hot fragment zo zdieľaného plánovania"
        clock.t = AT + 400                      # po TTL (300 s) + lead (120 s) je zápas wanted
        plan = gw.plan()
        assert "8834443" in plan["wanted"]["chance"], "po exspirácii je zápas vo wanted"
        status, payload = wire.respond(gw.store, "/odds/v1/sources", {})
        assert status == 200 and any(s["bookmaker"] == "ChanceSK" for s in payload), payload
        status, payload = wire.respond(gw.store, "/odds/v1/changes",
                                       {"bookmaker": "ChanceSK", "source": "prematch",
                                        "epoch": "", "after": ""})
        assert status == 200 and any(f["id"] == "8834443" for f in payload["fixtures"]), "export"


def test_chance_default_off_denied_403() -> None:
    """Kanonický register: source_budgets.json nesie pre chance active_restriction "denied_403",
    ktoré ani explicitné enabled=true v bookmakers.json neprebije -> default OFF, upload fail closed."""
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "bookmakers.json"
        cfg.write_text(json.dumps({"schema": "surebet-bookmakers-config/1",
                                   "bookmakers": {"chance": {"enabled": True, "mode": "cdp"}}}))
        central = load_bookmaker_config(cfg)      # repo budgets (s denied_403) + tento bookmakers.json
        assert central.authoritative_source == "bookmakers.json"
        assert central.get("chance").bookmaker == "ChanceSK", "kanonické meno identity"
        assert not central.permits("chance"), "veto denied_403: enabled=true ho neprebije"
        clock = _Clock(AT + 60)
        with patch.object(mod, "load_bookmaker_config", lambda: central):
            gw = Gateway([], tmp, clock=clock, lock_dir="", modules={"chance": chance_mod})
        assert "chance" not in gw.sites
        assert "chance" in gw.plan()["disabled"], "default OFF v pláne"
        reply = gw.ingest([_item(LIST_URL, _load("overview-prematch"), AT)], "prematch")
        assert reply["accepted"] == 0 and reply["rejected"], reply


def test_chance_legacy_mode_never_starts() -> None:
    """Legacy permits() vráti pre chance True napriek denied_403 – preto Gateway chance v legacy
    režime neregistruje ANI pri explicitnom --sites chance (guard v registrácii)."""
    central = load_bookmaker_config()               # bez env -> legacy_fallback (repo budgets)
    assert central.authoritative_source == "legacy_fallback"
    assert central.permits("chance") is True, "legacy permits ignoruje denied_403 – preto guard"
    clock = _Clock(AT + 60)
    with tempfile.TemporaryDirectory() as tmp:
        gw = Gateway(["chance"], tmp, clock=clock, lock_dir="", modules={"chance": chance_mod})
        assert "chance" not in gw.sites, "legacy režim Chance nespustí ani pri --sites chance"
        assert "chance" in gw.plan()["disabled"]
        reply = gw.ingest([_item(LIST_URL, _load("overview-prematch"), AT)], "prematch")
        assert reply["accepted"] == 0 and reply["rejected"], reply


def test_chance_denied_stop_and_tipsport_isolation() -> None:
    """denied_403/STOP sa rešpektuje (BLOCKED 403 -> denied, dáta site_disabled) a stav Tipsportu
    NEvypína Chance (izolácia; legacy aux by ju via rodiča vypol)."""
    clock = _Clock(AT + 60)
    with tempfile.TemporaryDirectory() as tmp:
        gw = _gateway(Path(tmp), _isolated_central(Path(tmp), chance_enabled=True), clock)
        reply = gw.ingest([{"url": "https://www.tipsport.sk/__surebet_blocked",
                            "data": {"status": "403"}, "captured_at": clock.t}], "prematch")
        assert reply["accepted"] == 1, reply
        assert gw.states.get("tipsport")["state"] == "denied"
        plan = gw.plan()
        assert "tipsport" in plan["disabled"] and "chance" not in plan["disabled"], plan["disabled"]
        reply = gw.ingest([_item(DETAIL_URL, _load("detail-8834443"), clock.t)], "prematch")
        assert reply["accepted"] == 1, "Chance dáta prechádzajú aj pri denied Tipsporte"
        reply = gw.ingest([{"url": "https://www.chance.sk/__surebet_blocked",
                            "data": {"status": "403"}, "captured_at": clock.t}], "prematch")
        assert reply["accepted"] == 1, reply
        assert gw.states.get("chance")["state"] == "denied", "BLOCKED 403 -> denied (trvalý STOP)"
        reply = gw.ingest([_item(DETAIL_URL, _load("detail-8834443"), clock.t + 1)], "prematch")
        assert reply["rejected"] == {"site_disabled": 1}, reply
        assert "chance" in gw.plan()["disabled"]


def test_chance_aux_legacy_preserved() -> None:
    """Kým Chance nie je first-class stránka (legacy tipsport-only brána), aux kanál funguje
    ako doteraz: data na host chance.sk odmieta aux_not_exported (fail closed)."""
    clock = _Clock(AT + 60)
    with tempfile.TemporaryDirectory() as tmp:
        gw = Gateway(["tipsport"], tmp, clock=clock, lock_dir="",
                     modules={"tipsport": _fake_site("tipsport", ("tipsport.sk",), "TipsportSK")})
        assert "chance" in gw.aux, "legacy aux kanál ostáva, kým Chance nie je stránka"
        assert "chance" in gw.plan()["disabled"] and "chance" not in gw.plan()["sites"]
        reply = gw.ingest([_item(LIST_URL, {"offerSuperSports": []}, clock.t)], "prematch")
        assert reply["rejected"] == {"aux_not_exported": 1}, reply
        assert "chance" in gw.disabled() and "tipsport" not in gw.disabled()


def run() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for test in tests:
        test()
        print(f"  {test.__name__}: OK")
    print(f"cdp_gateway chance: OK – {len(tests)} testov")


if __name__ == "__main__":
    run()
