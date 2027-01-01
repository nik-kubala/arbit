"""Offline testy CDP brány: python -m surebet.cdp_gateway.tests"""
from __future__ import annotations

import contextlib
import gzip
import io
import logging
import os
import socket
import json
import tempfile
import threading
import time
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import requests

from ..ingestion import locks
from ..ingestion.adapter import BatchBuilder, BookmakerInfo, Item
from ..ingestion.contract import Fixture, Health, Market, Selection
from ..ingestion.wire import RemoteAdapter
from . import __main__ as cli
from . import gateway as mod
from .gateway import MAX_BODY, MAX_NODES, SILENT_SEC, Gateway, make_server

INFO = BookmakerInfo("fakebook", "FakeBook", "FakeBook", "https://fake.example/", True, False)
TOKEN = "t0k3n"


class _Clock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def _fake_module(site: str = "fakebook", hosts=("fake.example",), info: BookmakerInfo = INFO) -> types.ModuleType:
    """Minimálny cdp_source: každý upload `{id, price}` = jeden zápas s jedným trhom."""
    mod = types.ModuleType("fake_cdp_source")
    mod.SITE, mod.HOSTS, mod.SOURCE = site, hosts, "prematch"
    _info = info

    class CaptureSource:
        info = _info

        def __init__(self, clock=None):
            self.builder = BatchBuilder(self.info.bookmaker, "prematch", clock)
            self.fx: dict[str, Fixture] = {}
            self.items: list[dict] = []
            self.resyncs = 0

        def accept(self, item):
            self.items.append(item)
            d = item["data"]
            if not isinstance(d, dict) or "id" not in d:
                return "parse_error"
            at = item["captured_at"]
            m = Market("1x2", "Zápas", (Selection("1", "A", d["price"]), Selection("2", "B", 2.0)))
            self.fx[str(d["id"])] = Fixture(str(d["id"]), "A - B", "football", at, 300.0, (m,),
                                            sport="football", home="A", away="B", start=at + 3600)
            return None

        def collect(self):
            if not self.fx:
                return []
            return [self.builder.build([Item.of(f) for f in self.fx.values()], Health(True, "ok", (), 60.0))]

        def resync(self, source):
            self.resyncs += 1
            self.builder.reset()

        def plan(self, now, peers):
            return {"wanted": sorted(self.fx), "peers": len(peers)}

        def status(self):
            return {"fixtures": len(self.fx)}

    mod.CaptureSource = CaptureSource
    return mod


def _gw(tmp: str, clock: _Clock, **kw) -> Gateway:
    return Gateway(["fakebook"], tmp, clock=clock, lock_dir="", modules={"fakebook": _fake_module()}, **kw)


def _item(fid="e1", price=2.1, at=None, host="fake.example", path="/api/x", **extra):
    return {"url": f"https://{host}{path}", "body": None, "data": {"id": fid, "price": price},
            "captured_at": at, **extra}


def test_routing_and_export() -> None:
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _gw(tmp, clock)
        r = gw.ingest([
            _item(at=clock.t * 1000),                                           # ms -> s
            _item(at=clock.t + 60),                                             # budúcnosť
            {"url": "https://www.ifortuna.sk/x", "data": {}, "captured_at": clock.t},
            {"url": "https://www.etipos.sk/x", "data": {}, "captured_at": clock.t},
            {"url": "https://www.bet365.com/x", "data": {}, "captured_at": clock.t},
            {"url": "https://evil.example/x", "data": {}, "captured_at": clock.t},
            {"url": "https://fake.example/x", "data": "zlé", "captured_at": clock.t},
            _item(via="nieco", at=clock.t),
            "nie slovník",
        ], "prematch")
        assert r["accepted"] == 1, r
        assert r["rejected"] == {"future_capture": 1, "owned_by_native_producer": 2, "telemetry": 1, "unrouted": 1,
                                 "parse_error": 1, "unknown_via": 1, "bad_item": 1}, r
        src = gw.sites["fakebook"].source
        assert src.items[0]["captured_at"] == clock.t and src.items[0]["host"] == "fake.example"
        gw.pump()
        (v,) = gw.store.sources("FakeBook")
        assert v.usable and len(v.fixtures) == 1, v
        st = gw.status()
        site = st["sites"]["fakebook"]
        assert st["schema"] == "surebet-collector-status/1" and site["state"] == "enabled"
        assert site["source"]["usable"] and site["source"]["priced"] == 2 and site["source"]["fresh_fixtures"] == 1
        assert st["telemetry"]["bet365_dom"]["items"] == 1 and st["unrouted"] == {"evil.example": 1}
        plan = gw.plan()
        assert plan["wanted"] == {"fakebook": ["e1"]} and "fortuna" in plan["disabled"] and "tipsport" in plan["disabled"]
        assert "fakebook" not in plan["disabled"]


def test_large_catalogue_keeps_review_evidence() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        gw = _gw(tmp, _Clock())
        rows = [{"sport": "Hokej", "type_id": "27", "count": 5}]
        with patch.object(gw.sites["fakebook"].source, "status",
                          return_value={"available_games": list(range(5000)), "market_review": rows}):
            pkg = gw.status()["sites"]["fakebook"]["package"]
        assert pkg == {"_truncated": True, "market_review": rows}


def test_status_uses_observation_time() -> None:
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _gw(tmp, clock)
        address = "https://fake.example/__surebet_state"
        for at, rps in [(clock.t - 130, 0.75), (clock.t - 140, 1.0)]:
            assert gw.ingest([{"url": address, "captured_at": at, "data": {"rps": rps}}])["accepted"] == 1
        st = gw.status()["sites"]["fakebook"]
        assert st["collector_state_at"] == clock.t - 130
        assert st["collector_state"]["rps"] == 0.75


def test_traffic_marker() -> None:
    """Počítadlá prenosu: najnovšie na automat, nie sú kontaktom zberača ani položkou, aux aj Bet365 zvlášť."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        mod = _fake_module("tipsport", ("tipsport.sk",))
        gw = Gateway(["tipsport"], tmp, clock=clock, lock_dir="", modules={"tipsport": mod})
        snap = lambda rx: {"schema": "surebet-traffic/1", "c": {"rx": rx}}
        items = [{"url": "https://www.tipsport.sk/__surebet_traffic", "data": snap(5), "captured_at": clock.t - 10},
                 {"url": "https://www.tipsport.sk/__surebet_traffic", "data": snap(3), "captured_at": clock.t - 20},
                 {"url": "https://www.chance.sk/__surebet_traffic", "data": snap(7), "captured_at": clock.t},
                 {"url": "https://www.bet365.com/__surebet_traffic", "data": snap(9), "captured_at": clock.t}]
        assert gw.ingest(items, "prematch")["accepted"] == 4
        assert gw.ingest([{**items[0], "data": snap(1)}], "lane2")["accepted"] == 1
        st = gw.status()
        site = st["sites"]["tipsport"]
        assert site["traffic"] == {"prematch": snap(5), "lane2": snap(1)}, "staršie hlásenie neprepíše novšie"
        assert site["contact_at"] is None and site["accepted"] == 0, "prenos nie je kontakt zberača ani dáta"
        assert st["aux"]["chance"]["traffic"] == {"prematch": snap(7)}
        assert st["telemetry"]["bet365_dom"]["traffic"] == {"prematch": snap(9)}
        assert st["telemetry"]["bet365_dom"]["items"] == 0
        for i in range(6):
            gw.ingest([{**items[0], "captured_at": clock.t + i}], f"a{i}")
        assert set(gw.status()["sites"]["tipsport"]["traffic"]) == {"a2", "a3", "a4", "a5"}


def test_blocked_persists_and_operator_wins() -> None:
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _gw(tmp, clock)
        gw.ingest([_item(at=clock.t)], "prematch")
        gw.pump()
        gw.ingest([{"url": "https://fake.example/__surebet_blocked", "data": {"status": 403}, "captured_at": clock.t}])
        gw.pump()
        (v,) = gw.store.sources("FakeBook")
        assert not v.usable and v.state == "denied", v
        assert "fakebook" in gw.plan()["disabled"]
        assert gw.ingest([_item(at=clock.t)])["rejected"] == {"site_disabled": 1}
        # reštart brány: stav ostáva, kým ho operátor nepovolí
        locks.release_all()
        gw2 = _gw(tmp, clock)
        assert gw2.status()["sites"]["fakebook"]["state"] == "denied"
        gw2.ingest([{"url": "https://fake.example/__surebet_blocked", "data": {"status": 429}, "captured_at": clock.t}])
        assert gw2.states.get("fakebook")["state"] == "denied", "druhé hlásenie neprepisuje prvé"
        gw2.states.set("fakebook", "enabled", None, "operator")
        assert gw2.ingest([_item(at=clock.t)])["accepted"] == 1
        for status, state in ((429, "rate_limited"), (401, "auth_required"), ("challenge", "challenge"),
                              ("teapot", "denied")):
            gw2.states.set("fakebook", "enabled", None, "operator")
            gw2.ingest([{"url": "https://fake.example/__surebet_blocked", "data": {"status": status},
                         "captured_at": clock.t}])
            assert gw2.states.get("fakebook")["state"] == state, (status, gw2.states.get("fakebook"))
        # hlásenie doručené až po `disable` sa nesmie stratiť: inak by `enable` obnovil zber bez `resume`
        gw2.states.set("fakebook", "disabled", "údržba", "operator")
        r = gw2.ingest([{"url": "https://fake.example/__surebet_blocked", "data": {"status": 403},
                         "captured_at": clock.t}])
        assert r["accepted"] == 1 and gw2.states.get("fakebook")["state"] == "denied", (r, gw2.states.get("fakebook"))
        assert not gw2.states.set("fakebook", "enabled", None, "operator", allowed_from=("enabled", "disabled")), \
            "enable (bez resume) odmietnutie nezmaže"
        # Bet365 (len DOM telemetria): odmietnutie sa uloží trvalo a automat ho dostane v plan.disabled
        assert "bet365" not in gw2.plan()["disabled"]
        gw2.ingest([{"url": "https://www.bet365.com/__surebet_blocked", "data": {"status": "challenge"},
                     "captured_at": clock.t}], "bet365")
        assert gw2.states.get("bet365")["state"] == "challenge" and "bet365" in gw2.plan()["disabled"]
        assert gw2.status()["telemetry"]["bet365_dom"]["state"] == "challenge"
        # poškodený súbor pri štarte = odmietnutie štartu, nie ticho „všetko povolené"
        Path(tmp, "sites.json").write_text("{zlé")
        locks.release_all()
        try:
            _gw(tmp, clock)
        except SystemExit:
            pass
        else:
            raise AssertionError("poškodený sites.json musí zastaviť štart")


def test_silent_and_resync() -> None:
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _gw(tmp, clock)
        gw.ingest([_item(at=clock.t)])
        gw.pump()
        gw.store.reject("FakeBook", "prematch", "test: stratená dávka")
        gw.pump()
        src = gw.sites["fakebook"].source
        (v,) = gw.store.sources("FakeBook")
        assert src.resyncs == 1 and v.usable, (src.resyncs, v)
        clock.t += SILENT_SEC + 1
        gw.pump()
        (v,) = gw.store.sources("FakeBook")
        assert not v.usable and gw.status()["sites"]["fakebook"]["state"] == "silent", v
        assert "fakebook" not in gw.plan()["disabled"], "mlčiaca stránka sa má dál zbierať"


def test_chance_aux() -> None:
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        mod = _fake_module("tipsport", ("tipsport.sk",))
        gw = Gateway(["tipsport"], tmp, clock=clock, lock_dir="", modules={"tipsport": mod})
        url = "https://www.tipsport.sk/rest/offer/v3/matches/1"
        ok = {"url": url, "data": {"id": "1", "price": 2.0}, "captured_at": clock.t, "via": "chance"}
        assert gw.ingest([ok])["accepted"] == 1
        assert gw.sites["tipsport"].source.items[-1]["via"] == "chance"
        gw.ingest([{"url": "https://www.tipsport.sk/__surebet_blocked", "data": {"status": 403},
                    "captured_at": clock.t, "via": "chance"}])
        assert gw.states.get("chance")["state"] == "denied" and gw.states.get("tipsport")["state"] == "enabled"
        plan = gw.plan()
        assert "chance" in plan["disabled"] and "tipsport" not in plan["disabled"]
        assert gw.ingest([ok])["rejected"] == {"site_disabled": 1}
        assert gw.ingest([{**ok, "via": None}])["accepted"] == 1, "Tipsport ide ďalej"
        assert gw.status()["aux"]["chance"]["rejected"] == {"site_disabled": 1}
        # bez Tipsportu Chance neexistuje
        gw2 = _gw(tempfile.mkdtemp(), clock)
        assert "chance" in gw2.plan()["disabled"]


def test_lock_prevents_second_producer() -> None:
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        try:
            Gateway(["fakebook"], tmp, clock=clock, lock_dir=tmp, modules={"fakebook": _fake_module()})
            try:
                locks._HELD.clear()     # simulácia druhého procesu: vlastný deskriptor bez zámku
                Gateway(["fakebook"], tmp, clock=clock, lock_dir=tmp, modules={"fakebook": _fake_module()})
            except SystemExit as e:
                assert "producent už beží" in str(e)
            else:
                raise AssertionError("druhý producent FakeBook prematch musí skončiť")
        finally:
            locks.release_all()


def _cli(*argv) -> tuple[int, str]:
    """CLI v teste; jeho logging.basicConfig nesmie presmerovať logy ďalších testov do zahodeného bufferu."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            rc = cli.main(["sites", *argv])
    finally:
        for h in [h for h in root.handlers if h not in handlers]:
            root.removeHandler(h)
        root.setLevel(level)
    return rc, err.getvalue()


def test_serve_batches_short_lived_allocations() -> None:
    """Nastavenie patrí iba procesu serve, rešpektuje vlastnú konfiguráciu GC."""
    import gc

    original = gc.get_threshold()
    enabled = gc.isenabled()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            for young in (700, 2000, 0, 12345):
                gc.set_threshold(young, 27, 38)
                before = gc.get_threshold()
                assert _cli("list", "--state-dir", tmp)[0] == 0
                assert gc.get_threshold() == before
                seen = []

                def stop_before_server(*args, **kwargs):
                    seen.append(gc.get_threshold())
                    raise StopIteration

                with patch.object(cli, "Gateway", stop_before_server), contextlib.suppress(StopIteration):
                    cli.main(["serve", "--state-dir", tmp])
                (after,) = seen
                if young in (700, 2000):
                    assert after[0] > 30_000 and after[1:] == before[1:]
                else:
                    assert after == before
                assert gc.isenabled() == enabled
    finally:
        gc.set_threshold(*original)


def test_operator_cli_semantics() -> None:
    """Odmietnutie prístupu zmaže iba `resume`; `enable`/`disable` ho nesmú potichu prepísať."""
    with tempfile.TemporaryDirectory() as tmp:
        gw = _gw(tmp, _Clock())
        gw.ingest([{"url": "https://fake.example/__surebet_blocked", "data": {"status": 429}, "captured_at": None}])
        d = ("--state-dir", tmp)
        rc, err = _cli("enable", "nike", *d)          # nike: bez záznamu = enabled -> enable je no-op OK
        assert rc == 0, err
        Path(tmp, "sites.json").write_text(json.dumps({"version": 1, "sites": {"nike": {"state": "denied"}}}))
        rc, err = _cli("enable", "nike", *d)
        assert rc == 3 and "resume" in err, (rc, err)
        rc, err = _cli("disable", "nike", *d)
        assert rc == 0 and "ponechávam" in err, (rc, err)
        gw.states.reload()
        assert gw.states.get("nike")["state"] == "denied", "disable nesmie zmazať odmietnutie"
        assert _cli("resume", "nike", *d)[0] == 0
        assert _cli("disable", "nike", *d)[0] == 0
        gw.states.reload()
        assert gw.states.get("nike")["state"] == "disabled"
        assert _cli("resume", "nike", *d)[0] == 3, "resume nepovolí ručne vypnutú stránku"
        assert _cli("enable", "nike", *d)[0] == 0
        gw.states.reload()
        assert gw.states.get("nike")["state"] == "enabled"
        try:
            _cli("enable", "bogus", *d)
        except SystemExit as e:
            assert e.code == 2
        else:
            raise AssertionError("neznáma stránka musí skončiť chybou")
        Path(tmp, "sites.json").write_text("{zlé")
        rc, err = _cli("list", *d)
        assert rc == 2 and "poškodený" in err, (rc, err)


def test_resume_cas() -> None:
    """Panelová obnova: `resume` s očakávaným riadkom a generáciou zmení stav iba ak sa od overenia nič nezmenilo."""
    with tempfile.TemporaryDirectory() as tmp:
        d, path = ("--state-dir", tmp), Path(tmp, "sites.json")
        row = {"state": "denied", "reason": "zberač hlási denied", "by": "automat:prematch", "since": 100.0}
        path.write_text(json.dumps({"version": 1, "sites": {"synottip": row}, "generations": {"synottip": 4}}))
        cas = ("--expect-row", json.dumps(row), "--expect-generation", "4")
        # medzitým nové odmietnutie (iný riadok) -> 4, nič sa nezmení
        newer = {**row, "since": 200.0}
        path.write_text(json.dumps({"version": 1, "sites": {"synottip": newer}, "generations": {"synottip": 4}}))
        rc, err = _cli("resume", "synottip", *d, *cas)
        assert rc == 4 and "zmenili" in err, (rc, err)
        assert json.loads(path.read_text())["sites"]["synottip"] == newer
        # rovnaký riadok, ale generácia posunutá (nový claim/grant) -> 4
        path.write_text(json.dumps({"version": 1, "sites": {"synottip": row}, "generations": {"synottip": 5}}))
        assert _cli("resume", "synottip", *d, *cas)[0] == 4
        # nezmenený stav -> resume prejde a generácia sa zvýši
        path.write_text(json.dumps({"version": 1, "sites": {"synottip": row}, "generations": {"synottip": 4}}))
        rc, err = _cli("resume", "synottip", *d, *cas)
        saved = json.loads(path.read_text())
        assert rc == 0 and "synottip" not in saved["sites"], (rc, err, saved)     # enabled = bez riadku
        assert saved["generations"]["synottip"] == 5, saved
        # opakovanie s tým istým (už neplatným) očakávaním -> 4, žiadny druhý posun
        assert _cli("resume", "synottip", *d, *cas)[0] == 4
        assert json.loads(path.read_text())["generations"]["synottip"] == 5


def test_corrupt_runtime_holds_denial() -> None:
    """sites.json sa pokazí za behu: odmietnutie sa nezapíše, ale stránka aj tak ostane zastavená."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _gw(tmp, clock)
        gw.ingest([_item(at=clock.t)])
        Path(tmp, "sites.json").write_text("{zlé")
        r = gw.ingest([{"url": "https://fake.example/__surebet_blocked", "data": {"status": 403}, "captured_at": clock.t}])
        assert r["accepted"] == 0 and r["rejected"] == {"denial_not_persisted": 1}, r
        assert gw.states.get("fakebook")["state"] == "denied" and "neuložené" in gw.states.get("fakebook")["reason"]
        assert Path(tmp, "sites.json").read_text() == "{zlé", "poškodený súbor sa neprepisuje"
        assert "fakebook" in gw.plan()["disabled"]
        assert gw.ingest([_item(at=clock.t)])["rejected"] == {"site_disabled": 1}
        r = gw.ingest([{"url": "https://fake.example/__surebet_blocked", "data": {"status": 429}, "captured_at": clock.t}])
        assert r["rejected"] == {"denial_not_persisted": 1}, r
        assert gw.states.get("fakebook")["state"] == "denied", "neskoršie 429 neprepíše neuložené 403"
        # operátor opraví súbor: zopakované hlásenie sa uloží bez reštartu brány a pamäťový záznam zmizne;
        # uloží sa prvé (podržané) 403, aj keď po oprave ako prvé dorazí neskoršie 429
        Path(tmp, "sites.json").write_text('{"version": 1, "sites": {}}')
        r = gw.ingest([{"url": "https://fake.example/__surebet_blocked", "data": {"status": 429},
                        "captured_at": clock.t}])
        assert r["accepted"] == 1 and not r["rejected"], r
        s = gw.states.get("fakebook")
        assert s["state"] == "denied" and "neuložené" not in s["reason"], s
        locks.release_all()
        gw2 = _gw(tmp, clock)       # reštart brány: zákaz je v súbore
        assert gw2.states.get("fakebook")["state"] == "denied"
        locks.release_all()


def test_unsaved_denial_survives_file_restore() -> None:
    """Neuložené odmietnutie drží pamäť, nie posledný načítaný obsah súboru: obnova zálohy bez stránky ho nezruší."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _gw(tmp, clock)
        gw.ingest([_item(at=clock.t)])
        assert gw.states.set("fakebook", "rate_limited", "staré", "test")
        Path(tmp, "sites.json").write_text("{zlé")
        r = gw.ingest([{"url": "https://fake.example/__surebet_blocked", "data": {"status": 403}, "captured_at": clock.t}])
        assert r["rejected"] == {"denial_not_persisted": 1}, r
        Path(tmp, "sites.json").write_text('{"version": 1, "sites": {}}')
        gw.states.reload()
        assert gw.states.get("fakebook")["state"] == "denied", gw.states.get("fakebook")
        assert "fakebook" in gw.plan()["disabled"], "neuložené 403 platí aj po obnove súboru"
        locks.release_all()


def test_site_state_writes_preserve_other_sites_and_generations() -> None:
    """Zmena jednej stránky nepoškodí iné: cudzie záznamy, neznáme polia aj generácie ostanú; starší zapisovač
    bez `generations` (produkcia 6. 12.: surebetctl z b15871d) generácie nevynuluje ani po reštarte brány."""
    with tempfile.TemporaryDirectory() as tmp:
        path, d = Path(tmp, "sites.json"), ("--state-dir", tmp)
        others = {"chance": {"state": "denied", "reason": "zberač hlási 403", "since": 1.0, "by": "automat:prematch"},
                  "doxxbet": {"state": "disabled", "reason": "vypnuté", "since": 2.0, "by": "operator", "ticket": 7},
                  "synottip": {"state": "auth_required", "reason": "401", "since": 3.0, "by": "automat:prematch"},
                  "future": {"state": "paused_v3", "since": 4.0}}       # stav novšieho vydania
        path.write_text(json.dumps({"version": 1, "sites": others, "note": {"by": "novší nástroj"},
                                    "generations": {"synottip": 1, "bet365": 1, "odd": "x"}}))
        st = mod.SiteStates(path)
        old = others["synottip"]
        for expected, gen in (({**old, "since": 2.0}, 1), (old, 0)):
            assert not st.set("synottip", "enabled", None, "operator", ("auth_required",),
                              expected_row=expected, expected_generation=gen)
            assert st.get("synottip")["state"] == "auth_required"
        assert _cli("disable", "bet365", *d)[0] == 0 and _cli("enable", "bet365", *d)[0] == 0
        assert st.set("tipsport", "disabled", "test", "operator") and st.set("tipsport", "enabled", None, "operator")
        data = json.loads(path.read_text())
        assert {k: data["sites"][k] for k in others} == others, data["sites"]
        assert data["note"] == {"by": "novší nástroj"}, data
        assert data["generations"] == {"synottip": 1, "bet365": 2, "odd": "x", "tipsport": 1}, data["generations"]
        # starší zapisovač prepíše súbor bez generácií: brána ich z pamäte vráti hneď pri ďalšom načítaní
        path.write_text(json.dumps({"version": 1, "sites": data["sites"]}))
        st.reload()
        assert (st.generation("bet365"), st.generation("synottip"), st.generation("tipsport")) == (2, 1, 1)
        assert json.loads(path.read_text())["generations"] == {"synottip": 1, "bet365": 2, "tipsport": 1}
        assert mod.SiteStates(path).generation("bet365") == 2, "reštart brány vidí opravený súbor"
        path.unlink()                                  # zmazaný súbor = všetko povolené, generácie nie späť na 0
        st.reload()
        assert st.get("chance")["state"] == "enabled" and st.generation("bet365") == 2
        assert st.set("bet365", "disabled", "test", "operator") and st.set("bet365", "enabled", None, "operator")
        assert json.loads(path.read_text())["generations"]["bet365"] == 3


def test_plan_disabled_is_fresh_and_complete() -> None:
    """Zákaz platí hneď (nie po vypršaní cache plánu) a nenakonfigurované stránky automat nezbiera."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _gw(tmp, clock)
        gw.ingest([_item(at=clock.t)])
        gw.pump()
        plan = gw.plan()
        assert plan["wanted"] == {"fakebook": ["e1"]}
        assert {"nike", "doxxbet", "tipsport", "synottip", "stake"} <= set(plan["disabled"]), plan["disabled"]
        gw.states.set("fakebook", "disabled", "údržba", "operator")      # do 5 s cache
        plan = gw.plan()
        assert "fakebook" in plan["disabled"] and "fakebook" not in plan.get("wanted", {}), plan


def test_plan_peers_are_foreign_fixtures_only() -> None:
    """Peers zdroja = zápasy cudzích stávkoviek (nikdy vlastné), presne ako pred presunom výpočtu
    mimo zámku; poradie peerov je poradie `store.sources()`."""
    clock = _Clock()
    a = BookmakerInfo("book_a", "A", "A", "https://a.example/", True, False)
    b = BookmakerInfo("book_b", "B", "B", "https://b.example/", True, False)
    with tempfile.TemporaryDirectory() as tmp:
        gw = Gateway(["sitea", "siteb"], tmp, clock=clock, lock_dir="", modules={
            "sitea": _fake_module("sitea", hosts=("a.example",), info=a),
            "siteb": _fake_module("siteb", hosts=("b.example",), info=b)})
        gw.ingest([_item("a1", at=clock.t, host="a.example"), _item("a2", at=clock.t, host="a.example"),
                   _item("b1", at=clock.t, host="b.example")])
        gw.pump()
        plan = gw.plan()
        views = gw.store.sources()
        assert {v.bookmaker for v in views} == {a.bookmaker, b.bookmaker}
        for name, info in (("sitea", a), ("siteb", b)):     # pôvodný výpočet peerov
            old = [f.id for v in views if v.bookmaker != info.bookmaker for f in v.fixtures]
            assert plan["peers"][name] == len(old), (name, plan["peers"], old)
        assert plan["peers"] == {"sitea": 1, "siteb": 2}
        assert plan["wanted"] == {"sitea": ["a1", "a2"], "siteb": ["b1"]}
        clock.t += 1
        assert {k: v for k, v in gw.plan().items() if k != "at"} == {k: v for k, v in plan.items() if k != "at"}


def test_verify_poll_during_upload() -> None:
    """Čítanie pending vrátane touch nemusí čakať na accept, plán zdroja naďalej musí."""
    clock = _Clock()
    entered, release = threading.Event(), threading.Event()
    fake = _fake_module()
    accept = fake.CaptureSource.accept

    def slow_accept(self, item):
        entered.set()
        release.wait(10)
        return accept(self, item)

    fake.CaptureSource.accept = slow_accept
    with tempfile.TemporaryDirectory() as tmp:
        gw = Gateway(["fakebook"], tmp, clock=clock, lock_dir="", modules={"fakebook": fake})
        upload = threading.Thread(target=gw.ingest, args=([_item(at=clock.t)], "worker"))
        done = threading.Event()

        def poll():
            gw.touch("worker")
            gw.pending_verifications()
            done.set()

        reader = threading.Thread(target=poll)
        upload.start()
        try:
            assert entered.wait(5)
            clock.t += 1
            reader.start()
            assert done.wait(2), "poll čaká za uploadom"
        finally:
            release.set()
            upload.join(5)
            if reader.ident is not None:
                reader.join(5)
        worker = gw.status()["automats"]["worker"]
        assert worker["last_contact_at"] == clock.t and worker["uploads"] == 1


def test_source_plan_is_serialized_with_ingest() -> None:
    """`source.plan` beží pod zámkom brány ako accept: balíky bez vlastného zámku (doxxbet, synottip)
    iterujú svoj stav v pláne a súbežný accept by ho menil („dictionary changed size during iteration“)."""
    clock = _Clock()
    entered, release = threading.Event(), threading.Event()
    fake = _fake_module()
    real = fake.CaptureSource.plan

    def slow_plan(self, now, peers):
        entered.set()
        release.wait(10)
        return real(self, now, peers)

    fake.CaptureSource.plan = slow_plan
    with tempfile.TemporaryDirectory() as tmp:
        gw = Gateway(["fakebook"], tmp, clock=clock, lock_dir="", modules={"fakebook": fake})
        gw.ingest([_item(at=clock.t)])
        gw.pump()
        planned = threading.Thread(target=gw.plan, daemon=True)
        planned.start()
        done = threading.Event()
        try:
            assert entered.wait(5), "plán sa nespustil"
            threading.Thread(target=lambda: (gw.ingest([_item("e2", at=clock.t)]), done.set()), daemon=True).start()
            assert not done.wait(0.3), "accept bežal súbežne s plánom zdroja"
        finally:
            release.set()
            planned.join(10)
        assert done.wait(5) and sorted(gw.sites["fakebook"].source.fx) == ["e1", "e2"]


def test_ingest_during_plan_build_refreshes_plan() -> None:
    """Upload prijatý počas skladania plánu (po pláne svojej stránky) sa v pláne objaví o ~1 s ako
    pri ingeste po skladaní, nie až po vypršaní celej cache plánu."""
    clock = _Clock()
    a = BookmakerInfo("book_a", "A", "A", "https://a.example/", True, False)
    b = BookmakerInfo("book_b", "B", "B", "https://b.example/", True, False)
    mods = {"sitea": _fake_module("sitea", hosts=("a.example",), info=a),
            "siteb": _fake_module("siteb", hosts=("b.example",), info=b)}
    real = mods["siteb"].CaptureSource.plan
    with tempfile.TemporaryDirectory() as tmp:
        gw = Gateway(["sitea", "siteb"], tmp, clock=clock, lock_dir="", modules=mods)

        def plan_b(self, now, peers):          # stránka A je už naplánovaná; jej nový upload príde teraz
            if "a2" not in gw.sites["sitea"].source.fx:
                gw.ingest([_item("a2", at=clock.t, host="a.example")])
            return real(self, now, peers)

        mods["siteb"].CaptureSource.plan = plan_b
        gw.ingest([_item("a1", at=clock.t, host="a.example"), _item("b1", at=clock.t, host="b.example")])
        assert gw.plan()["wanted"]["sitea"] == ["a1"]
        clock.t += 1.5
        assert gw.plan()["wanted"]["sitea"] == ["a1", "a2"]


def test_denial_during_plan_build_applies_to_same_response() -> None:
    """Odmietnutie (403) hlásené počas skladania plánu platí už v tej istej odpovedi: stránka je v `disabled`
    a automat ju z plánu nezbiera, hoci jej fragment vznikol pred odmietnutím."""
    clock = _Clock()
    a = BookmakerInfo("book_a", "A", "A", "https://a.example/", True, False)
    b = BookmakerInfo("book_b", "B", "B", "https://b.example/", True, False)
    mods = {"sitea": _fake_module("sitea", hosts=("a.example",), info=a),
            "siteb": _fake_module("siteb", hosts=("b.example",), info=b)}
    real = mods["siteb"].CaptureSource.plan
    with tempfile.TemporaryDirectory() as tmp:
        gw = Gateway(["sitea", "siteb"], tmp, clock=clock, lock_dir="", modules=mods)

        def plan_b(self, now, peers):          # stránka A je už naplánovaná; jej automat práve hlási 403
            gw.ingest([{"url": "https://a.example/__surebet_blocked", "data": {"status": 403}, "captured_at": now}])
            return real(self, now, peers)

        mods["siteb"].CaptureSource.plan = plan_b
        gw.ingest([_item("a1", at=clock.t, host="a.example"), _item("b1", at=clock.t, host="b.example")])
        p = gw.plan()
        assert "sitea" in p["disabled"] and "sitea" not in p["wanted"], p
        assert gw.plan()["wanted"].get("sitea") is None


def test_plan_operator_change_during_build() -> None:
    """CLI môže zmeniť súbor aj počas plánovania. Starú požiadavku neprepečiatkuj ani neprenes do novej epizódy."""
    for rotate in (False, True):
        clock = _Clock()
        with tempfile.TemporaryDirectory() as tmp:
            gw = _gw(tmp, clock)
            gw.ingest([_item(at=clock.t)])
            gw.accept_boost("fakebook", ["e1"])
            operator = mod.SiteStates(gw.states.path, clock)
            start = clock.t

            def slow_plan(now, peers):
                clock.t += 31
                operator.set("fakebook", "disabled", "údržba", "operator")
                if rotate:
                    operator.set("fakebook", "enabled", None, "operator")
                return {"wanted": ["e1"]}

            gw.sites["fakebook"].source.plan = slow_plan
            p = gw.plan()
            assert p["at"] == start and not p.get("boost")
            assert ("fakebook" in p["disabled"]) is not rotate
            assert p["generation"]["fakebook"] == int(rotate) and not p["generation_claimed"]["fakebook"]
            assert "fakebook" not in p.get("wanted", {})
            if rotate:
                assert gw.plan()["wanted"]["fakebook"] == []


def test_bad_urls_do_not_break_upload() -> None:
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _gw(tmp, clock)
        r = gw.ingest([
            {"url": "https://fake.example:99999/x", "data": {"id": 1, "price": 2}, "captured_at": clock.t},
            {"url": "ftp://fake.example/x", "data": {"id": 1, "price": 2}, "captured_at": clock.t},
            {"url": "https://[zlé/x", "data": {}, "captured_at": clock.t},
            _item(via=["chance"], at=clock.t),
            _item(at=float("nan")),
            _item(at=clock.t),
        ])
        assert r["accepted"] == 1 and r["rejected"] == {"bad_url": 3, "bad_item": 1, "bad_captured_at": 1}, r


def test_http() -> None:
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _gw(tmp, clock)
        try:
            make_server(gw, "127.0.0.1", 0, "")
        except SystemExit:
            pass
        else:
            raise AssertionError("brána bez CDP_INGEST_TOKEN nesmie štartovať")
        srv = make_server(gw, "127.0.0.1", 0, TOKEN)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        hdr = {"X-Ingest-Token": TOKEN, "X-Surebet-Automat": "prematch"}
        try:
            body = gzip.compress(json.dumps({"items": [_item(at=clock.t)]}).encode())
            assert requests.post(base + "/api/ingest", data=body, headers={"X-Gzip": "1"}).status_code == 403
            r = requests.post(base + "/api/ingest", data=body, headers={**hdr, "X-Gzip": "1"})
            assert r.status_code == 200 and r.json()["accepted"] == 1, r.text
            many = json.dumps({"items": [_item(str(i), at=clock.t) for i in range(201)]})
            assert requests.post(base + "/api/ingest", data=many, headers=hdr).status_code == 413
            assert requests.post(base + "/api/ingest", data=b"{x", headers=hdr).status_code == 400
            whole = gzip.compress(json.dumps({"items": [_item("cut", at=clock.t)]}).encode())
            for bad in (whole[:-8], whole + b"\x1f\x8b-rest"):        # useknutý / zlepený gzip
                r = requests.post(base + "/api/ingest", data=bad, headers={**hdr, "X-Gzip": "1"})
                assert r.status_code == 400 and r.json()["error"] in ("incomplete_gzip", "bad_body"), r.text
            with socket.create_connection(("127.0.0.1", srv.server_address[1]), timeout=10) as s:
                s.sendall(f"POST /api/ingest HTTP/1.1\r\nHost: x\r\nX-Ingest-Token: {TOKEN}\r\n"
                          f"Content-Length: 100\r\n\r\n".encode() + b'{"items": [')
                s.shutdown(socket.SHUT_WR)          # spojenie padlo uprostred tela
                assert b" 400 " in s.recv(4096).split(b"\r\n", 1)[0]
            assert "cut" not in gw.sites["fakebook"].source.fx, "neúplný upload sa nesmie čiastočne prijať"
            assert requests.post(base + "/api/extension-heartbeat", json={"version": "cdp-1.10.0"},
                                 headers=hdr).status_code == 200
            assert requests.get(base + "/api/ingest-wanted?source=cdp").status_code == 403
            plan = requests.get(base + "/api/ingest-wanted?source=cdp", headers=hdr).json()
            assert plan["wanted"] == {"fakebook": ["e1"]} and plan["at"] == clock.t
            assert requests.get(base + "/healthz").json()["ok"]
            gw.pump()
            st = requests.get(base + "/api/status").json()
            assert st["automats"]["prematch"]["version"] == "cdp-1.10.0" and st["automats"]["prematch"]["items"] == 1
            ra = RemoteAdapter(INFO, base, clock=clock)
            (b,) = ra.collect()
            assert b.health.usable and [f.id for f in b.fixtures] == ["e1"], b
            mixed = requests.post(base + "/api/ingest", headers=hdr,
                                  json={"items": [None, _item("other", at=clock.t), {}]}).json()
            assert mixed["accepted"] == 1 and mixed["rejected_indices"] == [0, 2]
        finally:
            srv.shutdown()
            srv.server_close()


class StatusTimingTests(unittest.TestCase):
    def setUp(self):
        self.clock = _Clock()
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        mods = _budget_test_mods(self_locked={"synottip"})
        mods["fakebook"] = _fake_module()
        self.gw = Gateway(["synottip", "fakebook"], tmp, clock=self.clock, lock_dir="", modules=mods)
        self.server = self.enterContext(make_server(self.gw, port=0, ingest_token=TOKEN))
        self.ms = 0
        self.enterContext(patch.object(mod.time, "monotonic_ns", lambda: self.ms * 1_000_000))

    def _handler(self, output):
        handler = object.__new__(self.server.RequestHandlerClass)
        handler.path, handler.command = "/api/status?ignored=private-query", "GET"
        handler.request_version, handler.requestline = "HTTP/1.0", "GET"
        handler.headers, handler.wfile = {"X-Surebet-Automat": "private-header"}, output
        return handler

    def _rotate(self, *names):
        operator = mod.SiteStates(self.gw.states.path, self.clock)
        for name in names:
            self.assertTrue(operator.set(name, mod.DISABLED, "údržba", "operator"))
            self.assertTrue(operator.set(name, mod.ENABLED, None, "operator"))
        self.gw._sync_states()

    def test_status_rotation_before_store_snapshot_replaces_package(self):
        self.assertEqual(self.gw.ingest([_item("a", at=self.clock.t, host="sport.synottip.sk"),
                                         _item("b", at=self.clock.t)])["accepted"], 2)
        self.gw.pump()
        sources = self.gw.store.sources
        old = self.gw.sites["synottip"].source

        def rotate_once(*args, **kwargs):
            if self.gw.sites["synottip"].source is old:
                self._rotate("synottip", "fakebook")
            return sources(*args, **kwargs)

        with patch.object(self.gw.store, "sources", rotate_once):
            sites = self.gw.status()["sites"]
        self.assertIsNot(old, self.gw.sites["synottip"].source)
        for name in ("synottip", "fakebook"):
            self.assertEqual(sites[name]["package"]["fixtures"], 0, name)
            self.assertEqual(sites[name]["source"]["state"], "no_data", name)
            self.assertEqual(sites[name]["generation"], 1, name)

    def test_status_rotation_during_package_discards_retired_review_and_export(self):
        self.assertEqual(self.gw.ingest([_item("a", at=self.clock.t, host="sport.synottip.sk")])["accepted"], 1)
        self.gw.pump()
        old = self.gw.sites["synottip"].source

        def retired_status():
            self._rotate("synottip")
            return {"fixtures": 1, "market_review": [{"type_id": "retired"}]}

        with patch.object(old, "status", retired_status):
            site = self.gw.status()["sites"]["synottip"]
        self.assertIsNot(old, self.gw.sites["synottip"].source)
        self.assertNotIn("market_review", site["package"])
        self.assertEqual(site["package"]["fixtures"], 0)
        self.assertEqual(site["source"]["state"], "no_data")
        self.assertEqual(site["generation"], 1)

    def test_status_repeated_rotation_omits_unstable_evidence(self):
        self.clock.t += SILENT_SEC + 1
        source_type = type(self.gw.sites["synottip"].source)
        rotations = []

        def unstable_status(source):
            if len(rotations) < 2:
                rotations.append(source)
                self._rotate("synottip")
            return {"market_review": [{"type_id": "unstable"}]}

        with patch.object(source_type, "status", unstable_status):
            sites = self.gw.status()["sites"]
        self.assertNotIn("market_review", sites["synottip"]["package"])
        self.assertEqual(sites["synottip"]["package"]["error"], "generation_changed")
        self.assertEqual(sites["synottip"]["source"]["state"], "no_data")
        self.assertEqual(sites["synottip"]["generation"], 2)
        self.assertEqual(sites["synottip"]["state"], mod.SILENT)
        self.assertEqual(sites["fakebook"]["package"]["fixtures"], 0)

    def test_http_slow_status_phase_costs_and_bytes(self):
        from ..bookmakers.synottip.tests import prematch_fixture

        fx = prematch_fixture()
        self.clock.t = fx.confirmed_at
        batch = BatchBuilder("Synottip", "prematch", self.clock).build([Item.of(fx)], Health(True, "ok", (), 60))
        self.assertEqual(self.gw.store.apply(batch).status, "applied")
        expected = self.gw.status()
        self.assertEqual(expected["sites"]["synottip"]["source"]["fixtures"], 1)
        body = json.dumps(expected, ensure_ascii=False, allow_nan=False, default=str).encode()
        calls = []

        def cost(obj, method, ms, *, final_json=False):
            original = getattr(obj, method)

            def timed(*args, **kwargs):
                if not final_json or args[0].get("schema") == mod.SCHEMA:
                    calls.append(method)
                    self.ms += ms
                return original(*args, **kwargs)

            self.enterContext(patch.object(obj, method, timed))

        cost(self.gw, "_sync_states", 11)
        cost(self.gw.store, "sources", 23)
        cost(self.gw.sites["synottip"].source, "status", 451)
        cost(self.gw.sites["fakebook"].source, "status", 3)
        cost(mod, "_bounded_package", 5)
        cost(mod, "_source_summary", 17)
        cost(json, "dumps", 7, final_json=True)
        cost(self.server.RequestHandlerClass, "_write_response", 13)
        with self.assertLogs(mod.log, "WARNING") as logs:
            threading.Thread(target=self.server.handle_request, daemon=True).start()
            with socket.create_connection(self.server.server_address, timeout=5) as conn:
                conn.sendall(b"GET /api/status?ignored=private-query HTTP/1.0\r\n\r\n")
                with conn.makefile("rb") as stream:
                    headers, actual = stream.read().split(b"\r\n\r\n", 1)
        self.assertTrue(headers.startswith(b"HTTP/1.0 200 "))
        self.assertIn(b"Content-Type: application/json; charset=utf-8", headers)
        self.assertIn(b"Cache-Control: no-store", headers)
        self.assertIn(f"Content-Length: {len(body)}".encode(), headers)
        self.assertEqual(actual, body)
        self.assertEqual(calls, ["_sync_states", "sources", "status", "_bounded_package", "_source_summary",
                                 "status", "_bounded_package", "_source_summary", "dumps", "_write_response"])
        self.assertEqual([r.getMessage() for r in logs.records], [
            "gateway_status outcome=ok total_ms=552 status_ms=532 sync_ms=11 store_ms=23 "
            "slowest_site=synottip site_ms=473 source_status_ms=451 bound_ms=5 summary_ms=17 "
            "serialize_ms=7 write_ms=13"])

    def test_fast_success_clock_jump_and_interrupted_write(self):
        output = io.BytesIO()
        handler = self._handler(output)
        with self.assertNoLogs(mod.log):
            self.assertIsNone(handler.do_GET())
        self.assertEqual(json.loads(output.getvalue().split(b"\r\n\r\n", 1)[1]), self.gw.status())
        self.gw.touch("private-automat")
        error = BrokenPipeError("private-error")

        def write(body):
            if body.startswith(b"{"):
                self.ms += 4
                raise error

        def slow():
            self.clock.t -= 3600
            self.ms += 500
            raise ValueError("private-package")

        with self.assertLogs(mod.log, "WARNING") as logs:
            with patch.object(self.gw.sites["fakebook"].source, "status", slow):
                self.assertIsNone(handler.do_GET())
                self.assertIn(b"ValueError: private-package", output.getvalue())
                handler.do_GET()
            handler.wfile = types.SimpleNamespace(write=write)
            for advance in (0, 0, 30_000):
                self.clock.t += 7200
                self.ms += advance
                with self.assertRaises(BrokenPipeError) as raised:
                    handler.do_GET()
                self.assertIs(raised.exception, error)
        self.assertEqual(self.gw.status()["broken_pipe"], 0)
        self.assertEqual(len(logs.records), 3)
        self.assertIn("outcome=ok total_ms=500", logs.output[0])
        self.assertIn("slowest_site=other site_ms=500", logs.output[0])
        for line in logs.output[1:]:
            self.assertIn("outcome=disconnected total_ms=4 status_ms=0", line)
            self.assertIn("write_ms=4", line)
        for record in logs.records:
            self.assertIsNone(record.exc_info)
            self.assertNotIn("private", record.getMessage())
            self.assertNotIn("fakebook", record.getMessage())

    def test_concurrent_requests_have_independent_timings_and_bounded_logs(self):
        local = threading.local()
        ready = threading.Barrier(8, timeout=5)

        def status():
            local.ms += 600 if local.success else 9
            ready.wait()
            return {}

        def request(index):
            local.success, local.ms = index % 2, 0
            output = io.BytesIO()
            if not local.success:
                def reset(_):
                    raise ConnectionResetError("private-reset")
                output = types.SimpleNamespace(write=reset)
            try:
                self._handler(output).do_GET()
                return "ok"
            except ConnectionResetError:
                return "reset"

        with patch.object(mod.time, "monotonic_ns", lambda: local.ms * 1_000_000), \
                patch.object(self.gw.sites["synottip"].source, "status", status), \
                self.assertLogs(mod.log, "WARNING") as logs, ThreadPoolExecutor(8) as pool:
            self.assertEqual(list(pool.map(request, range(8))), ["reset", "ok"] * 4)
        self.assertEqual(len(logs.records), 2)
        for line in logs.output:
            ms = 600 if "outcome=ok" in line else 9
            self.assertIn(f"total_ms={ms} status_ms={ms}", line)
            self.assertIn(f"slowest_site=synottip site_ms={ms} source_status_ms={ms}", line)
        self.assertTrue(any("outcome=disconnected" in line for line in logs.output))

    def test_failures_preserve_exception_and_stage(self):
        handler = self._handler(io.BytesIO())
        for obj, method, outcome in ((self.gw.store, "sources", "status_error"),
                                     (handler, "_write_response", "write_error")):
            error = TimeoutError("private-error")
            with patch.object(obj, method, side_effect=error), self.assertLogs(mod.log, "WARNING") as logs:
                with self.assertRaises(TimeoutError) as raised:
                    handler.do_GET()
                self.assertIs(raised.exception, error)
            self.assertIn(f"outcome={outcome}", logs.output[0])
            self.assertNotIn("private", logs.output[0])
            self.ms += 30_000
        self.gw.sites["fakebook"].contact_at = float("nan")
        with self.assertLogs(mod.log, "WARNING") as logs, self.assertRaises(ValueError):
            handler.do_GET()
        self.assertIn("outcome=serialize_error", logs.output[0])
        self.assertEqual(handler.wfile.getvalue(), b"")

    def test_slow_write_and_logging_failure_do_not_change_http_result(self):
        attempts = []

        def faulty_sink(record):
            attempts.append(record.getMessage())
            raise RuntimeError("sink")

        def write(body):
            if body.startswith(b"{"):
                self.ms += 501
                if attempts:
                    raise BrokenPipeError()

        handler = self._handler(types.SimpleNamespace(write=write))
        with patch.object(mod.log, "handle", faulty_sink):
            self.assertIsNone(handler.do_GET())
            self.assertEqual(len(attempts), 1)
            self.assertIn("outcome=ok total_ms=501 status_ms=0", attempts[0])
            self.assertIn("write_ms=501", attempts[0])
            with self.assertRaises(BrokenPipeError):
                handler.do_GET()
        self.assertEqual(len(attempts), 2)


def test_http_limits_and_denial_persistence() -> None:
    """Strop tela/uzlov, koncový čas čítania a neuložené odmietnutie (503, aby automat zopakoval)."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _gw(tmp, clock)
        srv = make_server(gw, "127.0.0.1", 0, TOKEN)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        hdr = {"X-Ingest-Token": TOKEN, "X-Surebet-Automat": "prematch"}
        port = srv.server_address[1]
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=10) as s:
                s.sendall(f"POST /api/ingest HTTP/1.1\r\nHost: x\r\nX-Ingest-Token: {TOKEN}\r\n"
                          f"Content-Length: {MAX_BODY + 1}\r\n\r\n".encode() + b"{}")
                assert b" 413 " in s.recv(4096).split(b"\r\n", 1)[0]
            # málo bajtov, veľa uzlov: bajtový strop by ho pustil, pamäťový nie
            dense = b'{"items":[' + b",".join([b"[1.5,2.5]"] * (MAX_NODES // 2 + 1000)) + b"]}"
            assert len(dense) < MAX_BODY // 2
            r = requests.post(base + "/api/ingest", data=gzip.compress(dense), headers={**hdr, "X-Gzip": "1"})
            assert r.status_code == 413 and r.json()["error"] == "too_many_nodes", r.text
            assert requests.post(base + "/api/ingest", json=[_item(at=clock.t)], headers=hdr).status_code == 200
            Path(tmp, "sites.json").write_text("{zlé")
            blocked = {"url": "https://fake.example/__surebet_blocked", "data": {"status": 403},
                       "captured_at": clock.t}
            r = requests.post(base + "/api/ingest", json={"items": [blocked]}, headers=hdr)
            assert r.status_code == 503 and r.json()["error"] == "denial_not_persisted", r.text
            assert r.json()["accepted"] == 0 and "fakebook" in gw.plan()["disabled"]
            r = requests.post(base + "/api/ingest", json={"items": [_item(at=clock.t)]}, headers=hdr)
            assert r.status_code == 200 and r.json()["rejected"] == {"site_disabled": 1}, r.text
            # posledné čítanie tela dostane len zvyšok limitu – nie celý READ_TIMEOUT_SEC
            old, mod.READ_TIMEOUT_SEC = mod.READ_TIMEOUT_SEC, 0.3
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
                    s.sendall(f"POST /api/ingest HTTP/1.1\r\nHost: x\r\nX-Ingest-Token: {TOKEN}\r\n"
                              "Content-Length: 100\r\n\r\n".encode() + b'{"items": [')
                    t0 = time.monotonic()
                    head = s.recv(4096)
                    took = time.monotonic() - t0
                assert b" 400 " in head.split(b"\r\n", 1)[0], head
                assert took < 1.5, f"neúplné telo sa prijalo až po {took:.1f} s (limit 0.3 s)"
            finally:
                mod.READ_TIMEOUT_SEC = old
        finally:
            srv.shutdown()
            srv.server_close()


def test_nike_gateway_applies_configured_candidate_ttl() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "bookmakers.json"
        cfg.write_text(json.dumps({
            "schema": "surebet-bookmakers-config/1",
            "bookmakers": {"nike": {"freshness": {"prematch_policy_mode": "unified_300s"}}},
        }))
        with patch.dict(os.environ, {"SUREBET_BOOKMAKERS_CONFIG": str(cfg)}):
            gw = Gateway(["nike"], tmp, clock=_Clock(), lock_dir="")
        assert gw.status()["sites"]["nike"]["package"]["candidate_ttl_sec"] == 300


def test_gateway_isolates_incomplete_budgets() -> None:
    from dataclasses import replace
    from ..ingestion import registry

    base = mod.load_bookmaker_config(env={})
    modules = {key: _fake_module(key, info=registry.infos()[key]) for key in ("nike", "stake")}
    for mode in ("bookmakers.json", "legacy_fallback"):
        central = replace(base, authoritative_source=mode, bookmakers={"nike": base.get("nike")})
        with tempfile.TemporaryDirectory() as tmp, patch.object(mod, "load_bookmaker_config", return_value=central):
            gw = Gateway(["stake", "nike"], tmp, clock=_Clock(), lock_dir="", modules=modules)
            assert set(gw.sites) == {"nike"}
            assert "stake" in gw.disabled() and "nike" not in gw.disabled()
            assert mod.TELEMETRY_SITE not in gw.disabled()

    restricted = replace(base.get("stake"), source_authorization=replace(
        base.get("stake").source_authorization, active_restriction="reference_only"))
    central = replace(base, bookmakers={**base.bookmakers, "stake": restricted})
    with tempfile.TemporaryDirectory() as tmp, patch.object(mod, "load_bookmaker_config", return_value=central):
        gw = Gateway(["stake", "nike"], tmp, clock=_Clock(), lock_dir="", modules=modules)
        assert set(gw.sites) == {"nike"} and "stake" in gw.disabled()


def test_gateway_accepts_standalone_partial_source() -> None:
    partial = _fake_module()
    del partial.HOSTS
    del partial.CaptureSource.resync
    with tempfile.TemporaryDirectory() as tmp:
        gw = Gateway(["fakebook"], tmp, clock=_Clock(), lock_dir="", modules={"fakebook": partial})
        assert set(gw.sites) == {"fakebook"}


def test_gateway_isolates_broken_cdp_sources() -> None:
    from ..ingestion import registry

    healthy = _fake_module("nike", info=registry.infos()["nike"])
    broken = _fake_module("stake", info=registry.infos()["stake"])
    broken.CaptureSource.collect = None
    failed = _fake_module("stake", info=registry.infos()["stake"])

    def fail(**kw):
        raise SystemExit("do not echo")

    failed.CaptureSource = fail
    for bad in (ModuleNotFoundError("do not echo"), _fake_module("other"), broken, failed):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(mod.importlib, "import_module", side_effect=[bad]), \
                patch.object(mod.log, "error") as errors:
            gw = Gateway(["stake", "nike"], tmp, clock=_Clock(), lock_dir="", modules={"nike": healthy})
            assert set(gw.sites) == {"nike"} and "stake" in gw.disabled()
            assert errors.called and "do not echo" not in str(errors.call_args_list)


def test_gateway_isolates_missing_cdp_package() -> None:
    from importlib.util import find_spec

    def missing(name):
        if name.endswith(".stake.cdp_source"):
            raise ModuleNotFoundError
        return find_spec(name)

    with patch("importlib.util.find_spec", missing):
        known = mod._known_sites()
    assert "nike" in known and "stake" not in known
    with tempfile.TemporaryDirectory() as tmp, patch.object(mod, "KNOWN_SITES", known):
        gw = Gateway(["nike"], tmp, clock=_Clock(), lock_dir="")
        assert "stake" in gw.disabled() and "nike" in gw.sites
        assert mod.TELEMETRY_SITE not in gw.disabled()


def test_central_enablement_owns_plan() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "bookmakers.json"
        cfg.write_text(json.dumps({
            "schema": "surebet-bookmakers-config/1",
            "bookmakers": {"nike": {"enabled": False}, "synottip": {"enabled": True},
                           "chance": {"enabled": True}},
        }))
        with patch.dict(os.environ, {"SUREBET_BOOKMAKERS_CONFIG": str(cfg)}):
            gw = Gateway(["nike"], tmp, clock=_Clock(), lock_dir="")
        gw.states.set("nike", "enabled", "starý stav", "operator")
        plan = gw.plan()
        assert plan["sites"] == ["synottip"], plan
        assert {"nike", "chance", "tipos", "stake", "tipsport"} <= set(plan["disabled"]), plan
        assert gw.status()["sites"]["nike"]["state"] == "disabled"
        gw.states.set("synottip", "auth_required", "401", "automat")
        assert gw.plan()["sites"] == []
        assert gw.status()["sites"]["synottip"]["state"] == "auth_required"


def _verify_module(site: str = "fakebook", hosts=("fake.example",), info: BookmakerInfo = INFO) -> types.ModuleType:
    """cdp_source pre verify/lifecycle testy: upload `{id, price, markets?, capture_at?}` prijme čokoľvek
    (zámerne nedropuje staré capture – dokazovanie čerstvosti je výlučne na bráne)."""
    mod = types.ModuleType("fake_verify_source")
    mod.SITE, mod.HOSTS, mod.SOURCE = site, hosts, "prematch"
    _info = info

    class CaptureSource:
        info = _info

        def __init__(self, clock=None):
            self.builder = BatchBuilder(self.info.bookmaker, "prematch", clock)
            self.fx: dict[str, Fixture] = {}

        def accept(self, item):
            d = item["data"]
            if not isinstance(d, dict) or "id" not in d:
                return "parse_error"
            at = d.get("capture_at", item["captured_at"])
            markets = []
            for mid, sels in (d.get("markets") or {"1x2": {"1": d.get("price", 2.1), "2": 2.0}}).items():
                markets.append(Market(mid, mid, tuple(Selection(sid, sid, price) for sid, price in sels.items()),
                                      confirmed_at=d.get("stamp")))
            self.fx[str(d["id"])] = Fixture(str(d["id"]), "A - B", "football", at, 300.0, tuple(markets),
                                            sport="football", home="A", away="B", start=at + 7200)
            return None

        def collect(self):
            if not self.fx:
                return []
            return [self.builder.build([Item.of(f) for f in self.fx.values()], Health(True, "ok", (), 60.0))]

        def resync(self, source):
            self.builder.reset()

        def plan(self, now, peers):
            return {}

        def status(self):
            return {"fixtures": len(self.fx)}

    mod.CaptureSource = CaptureSource
    return mod


def _vgw(tmp: str, clock: _Clock) -> Gateway:
    return Gateway(["fakebook"], tmp, clock=clock, lock_dir="", modules={"fakebook": _verify_module()})


def _state(gw: Gateway, action: str) -> None:
    """Operátorská zmena stavu fake stránky priamo: CLI `sites` pozná len KNOWN stránky automatu
    (test používa vymyslenú 'fakebook'), no zapisuje tú istú `sites.json` a posúva generáciu rovnako."""
    assert gw.states.set("fakebook", mod.DISABLED if action == "disable" else mod.ENABLED,
                         "vypnuté operátorom" if action == "disable" else None, "operator",
                         allowed_from=(mod.ENABLED, mod.DISABLED))


def _complete_verify(gw: Gateway, req, complete) -> object:
    """Pošle refresh, počká na zaradenie medzi čakajúce a dokončí ho `complete(rid)`; vráti RefreshResult."""
    from ..ingestion.refresh import RefreshRequest  # lokálne: testy načítavajú len tu
    box: list = []

    def _run():
        box.append(gw.request_refresh(req))

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    rid = None
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        pending = gw.pending_verifications()
        rows = [r for r in pending["items"] if r["fixture_id"] == req.fixture_id]
        if rows:
            rid = rows[0]["request_id"]
            break
        if box:                     # fresh_enough skratka: žiadna sieťová práca
            break
        time.sleep(0.01)
    if rid is not None:
        complete(rid)
    th.join(timeout=5.0)
    assert box, "refresh vlákno sa nedokončilo"
    return box[0]


def _refresh_req(fid: str, markets=("1x2",), selections=("1",), **kw):
    from ..ingestion.refresh import RefreshRequest
    return RefreshRequest(bookmaker="FakeBook", fixture_id=fid, market_ids=tuple(markets),
                          selection_ids=tuple(selections), deadline_ms=kw.pop("deadline_ms", 2000), **kw)


def test_refresh_budget_includes_routing_and_keeps_dispatch_floor() -> None:
    """Čakanie na smerovanie ukrojí z termínu, ale potvrdenie musí byť až po dispatchi."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _vgw(tmp, clock)
        try:
            req = _refresh_req("late", deadline_ms=1500, force_fresh=True)
            received = clock.t
            results = []
            with gw._lock:
                th = threading.Thread(target=lambda: results.append(gw.request_refresh(req)), daemon=True)
                th.start()
                time.sleep(0.25)
                clock.t += 0.25
            row, = _collector_cycle(gw, "late")
            data = {"id": "late", "capture_at": received + 0.1}
            assert gw.ingest([_item("late", at=clock.t, data=data)])["accepted"] == 1
            assert gw.submit_verify_result(row["request_id"], ok_flag=True)
            th.join(2)
            assert results[0].error == "verify_proof_not_fresh", results
            assert row["deadline_at"] <= received + 1.6, row
            assert results[0].elapsed_ms >= 150
        finally:
            locks.release_all()


def test_refresh_timeout_does_not_cancel_accepted_capture() -> None:
    """Aj keď pump čaká za uploadom, volajúci dostane timeout bez dôkazu a dávka sa nestratí."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _vgw(tmp, clock)
        try:
            req = _refresh_req("slow", deadline_ms=400, candidate_id="c", force_fresh=True)
            results = []
            th = threading.Thread(target=lambda: results.append(gw.request_refresh(req)), daemon=True)
            th.start()
            row, = _collector_cycle(gw, "slow")
            clock.t += 0.1
            assert gw.ingest([_item("slow", at=clock.t, data={"id": "slow"})])["accepted"] == 1
            with gw._data_gate:
                assert gw.submit_verify_result(row["request_id"], ok_flag=True)
                th.join(0.85)
                assert results, "odpoveď ostala za zámkom aj po termíne"
                res, = results
                assert res.status == "timeout" and not res.markets and not res.ok, res
                assert res.request_id == req.request_id and res.candidate_id == "c"
                assert res.error == "pump_deadline_exceeded" and res.elapsed_ms >= 400, res
            end = time.monotonic() + 2.0
            while not (stored := gw.store.fixture("FakeBook", "prematch", "slow", clock.t)):
                assert time.monotonic() < end, "prijatá dávka nedobehla"
                time.sleep(0.01)
            assert stored[0].confirmed_at == clock.t
        finally:
            locks.release_all()


def test_refresh_short_joiner_keeps_owner_and_timing() -> None:
    """Čakateľ má svoj termín a nie je druhý zber ani pri vypršaní termínu."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _vgw(tmp, clock)
        try:
            owner = _refresh_req("shared", force_fresh=True)
            joiner = _refresh_req("shared", force_fresh=True, deadline_ms=150)
            results = []
            th = threading.Thread(target=lambda: results.append(gw.request_refresh(owner)), daemon=True)
            th.start()
            row, = _collector_cycle(gw, "shared")
            res = gw.request_refresh(joiner)
            assert _collector_cycle(gw, "shared") == [row]
            clock.t += 0.2
            assert gw.ingest([_item("shared", at=clock.t, data={"id": "shared"})])["accepted"] == 1
            assert gw.submit_verify_result(owner.request_id, ok_flag=True)
            th.join(2)
            assert results[0].ok and results[0].request_id == owner.request_id
            assert res.status == "timeout" and res.deduplicated and res.request_id == joiner.request_id, res
            assert res.error == "inflight_deadline_exceeded" and not res.markets
        finally:
            locks.release_all()


def test_refresh_expiry_before_dispatch_does_not_spend_cooldown() -> None:
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _vgw(tmp, clock)
        try:
            results = []
            with gw._verify_cond:
                req = _refresh_req("busy", deadline_ms=150)
                th = threading.Thread(target=lambda: results.append(gw.request_refresh(req)), daemon=True)
                th.start()
                th.join(0.7)
                expired, = results
                assert expired.status == "timeout" and not expired.markets
                assert expired.error == "gateway_deadline_exceeded"

            def finish(rid):
                clock.t += 0.1
                assert gw.ingest([_item("busy", at=clock.t, data={"id": "busy"})])["accepted"] == 1
                assert gw.submit_verify_result(rid, ok_flag=True)

            result = _complete_verify(gw, _refresh_req("busy"), finish)
            assert result.ok and result.matched_requested_selections, result
        finally:
            locks.release_all()


def test_slow_verifies_leave_fresh_and_other_book_available() -> None:
    """Čakajúce lístky jedného zdroja neblokujú čerstvú cenu ani iného zberača."""
    from dataclasses import replace

    clock = _Clock()
    other = BookmakerInfo("other", "Other", "Other", "https://other.example/", True, False)
    with tempfile.TemporaryDirectory() as tmp:
        gw = Gateway(["fakebook", "other"], tmp, clock=clock, lock_dir="", modules={
            "fakebook": _verify_module(), "other": _verify_module("other", ("other.example",), other)})
        threads = []
        try:
            assert gw.ingest([_item("ready", at=clock.t, data={"id": "ready"})])["accepted"] == 1
            gw.pump()
            for i in range(10):
                req = _refresh_req(f"slow{i}", force_fresh=True, deadline_ms=3000)
                th = threading.Thread(target=gw.request_refresh, args=(req,), daemon=True)
                th.start()
                threads.append(th)
            end = time.monotonic() + 1
            while len(gw._pending_verifies) < len(threads):
                assert time.monotonic() < end
                time.sleep(0.005)
            cached = gw.request_refresh(_refresh_req("ready", deadline_ms=300))
            second = replace(_refresh_req("another", deadline_ms=300), bookmaker="Other")
            answer = _complete_verify(gw, second, lambda rid: gw.submit_verify_result(
                rid, ok_flag=False, error="other_replied"))
            assert (cached.status, answer.error) == ("fresh_enough", "other_replied"), (cached, answer)
        finally:
            for rid in list(gw._pending_verifies):
                gw.submit_verify_result(rid, ok_flag=False)
            for th in threads:
                th.join(1)
            locks.release_all()


def test_joiner_after_undispatched_refresh_can_still_verify() -> None:
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _vgw(tmp, clock)
        results = {}

        def run(req):
            results[req.request_id] = gw.request_refresh(req)

        try:
            first = _refresh_req("waiting", deadline_ms=350)
            second = _refresh_req("waiting", deadline_ms=1800)
            with gw._verify_cond:
                a = threading.Thread(target=run, args=(first,), daemon=True)
                a.start()
                end = time.monotonic() + 0.25
                while not gw._refresh_coordinator._inflight:
                    assert time.monotonic() < end
                    time.sleep(0.005)
                b = threading.Thread(target=run, args=(second,), daemon=True)
                b.start()
                a.join(0.8)
                assert results[first.request_id].error == "gateway_deadline_exceeded"
            rows = _collector_cycle(gw, "waiting", timeout=0.6)
            assert [r["request_id"] for r in rows] == [second.request_id], results
            clock.t += 0.1
            assert gw.ingest([_item("waiting", at=clock.t, data={"id": "waiting"})])["accepted"] == 1
            assert gw.submit_verify_result(second.request_id, ok_flag=True)
            b.join(1.0)
            assert results[second.request_id].ok
        finally:
            locks.release_all()


def test_verify_end_to_end_store_proof() -> None:
    """request_refresh → pending → upload → store → dôkaz: refreshed len pri presnom a čerstvom potvrdení;
    chýbajúci trh/výber, cena-lookalike v inom trhu ani stale capture nikdy nepotvrdia."""
    from ..ingestion.refresh import STATUS_ERROR, STATUS_NOT_FOUND, STATUS_REFRESHED
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _vgw(tmp, clock)
        try:
            gw.pump()

            def finish(fid, data):
                def go(_rid):
                    clock.t += 2.0                            # capture až po dispatchi
                    assert gw.ingest([_item(fid, at=clock.t, data=data)], "prematch")["accepted"] == 1
                    assert gw.submit_verify_result(_rid, ok_flag=True)
                return go

            # pozitívne: trh aj výber potvrdené čerstvým capture
            r = _complete_verify(gw, _refresh_req("e_pos"), finish("e_pos", {"id": "e_pos"}))
            assert r.status == STATUS_REFRESHED and r.matched_requested_markets and r.matched_requested_selections, r
            assert r.markets["1x2"]["prices"].get("1") is not None

            # chýbajúci požadovaný trh v odpovedi
            bad = finish("e_missing", {"id": "e_missing", "markets": {"other": {"1": 2.1}}})
            r = _complete_verify(gw, _refresh_req("e_missing"), bad)
            assert r.status == STATUS_NOT_FOUND and r.error == "requested_market_missing", (r.status, r.error)

            # cena-lookalike: iný trh má výber s rovnakou cenou – identita je ID, nie hodnota kurzu
            look = finish("e_look", {"id": "e_look", "markets": {"total25": {"1": 2.1}}})
            r = _complete_verify(gw, _refresh_req("e_look"), look)
            assert r.status == STATUS_NOT_FOUND, (r.status, r.error)
            assert not r.matched_requested_markets

            # požadovaný výber v trhu chýba
            nosel = finish("e_nosel", {"id": "e_nosel", "markets": {"1x2": {"2": 2.0}}})
            r = _complete_verify(gw, _refresh_req("e_nosel"), nosel)
            assert r.status == STATUS_NOT_FOUND and r.error == "requested_selection_missing", (r.status, r.error)

            # stale capture: balík ho prijme, ale potvrdenie pochádza z času pred dispatchom
            def stale_go(_rid):
                clock.t += 2.0
                assert gw.ingest([_item("e_stale", at=clock.t,
                                        data={"id": "e_stale", "capture_at": clock.t - 100.0})], "prematch")["accepted"] == 1
                assert gw.submit_verify_result(_rid, ok_flag=True)
            r = _complete_verify(gw, _refresh_req("e_stale"), stale_go)
            assert r.status == STATUS_ERROR and r.error == "verify_proof_not_fresh", (r.status, r.error)

            # samotné ok=True bez akéhokoľvek capture: fixture nemá nové potvrdenie
            def empty_go(_rid):
                assert gw.submit_verify_result(_rid, ok_flag=True)
            r = _complete_verify(gw, _refresh_req("e_empty"), empty_go)
            assert r.status != STATUS_REFRESHED, (r.status, r.error)
        finally:
            locks.release_all()


def test_verify_result_after_reenable_denied() -> None:
    """Oneskorený verify-result z epizódy pred re-enable nikdy nepotvrdí: generácia zmenená počas verify."""
    from ..ingestion.refresh import STATUS_REFRESHED
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _vgw(tmp, clock)
        try:
            gw.pump()

            def revive(_rid):
                clock.t += 1.0
                _state(gw, "disable")
                _state(gw, "enable")
                clock.t += 1.0
                # oneskorený capture aj result z predchádzajúcej generácie dorazia až po re-enable
                assert gw.ingest([_item("e_rev", at=clock.t, data={"id": "e_rev"})], "prematch")["accepted"] == 1
                assert gw.submit_verify_result(_rid, ok_flag=True)

            r = _complete_verify(gw, _refresh_req("e_rev"), revive)
            assert r.status != STATUS_REFRESHED and "generation" in (r.error or ""), (r.status, r.error)
        finally:
            locks.release_all()


def test_pending_verify_never_delivered_to_disabled_site() -> None:
    """Čakajúca revalidácia sa vypnutej stránke nedoručí a zlyhá bez čakania na deadline."""
    from ..ingestion.refresh import STATUS_ERROR, STATUS_REFRESHED
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _vgw(tmp, clock)
        try:
            gw.pump()
            done: list = []

            def _run():
                done.append(gw.request_refresh(_refresh_req("e_dis")))

            th = threading.Thread(target=_run, daemon=True)
            th.start()
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not gw.pending_verifications()["items"]:
                time.sleep(0.01)
            _state(gw, "disable")
            th.join(timeout=5.0)
            assert done and done[0].status == STATUS_ERROR, (done[0].status, done[0].error)
            assert done[0].error == "site_disabled_during_verify", done[0].error
            assert done[0].status != STATUS_REFRESHED
        finally:
            locks.release_all()


class PendingVerifyQueueTests(unittest.TestCase):
    """Verejný životný cyklus fronty čakajúcich revalidácií (C4 §3c) v podobe, ktorú číta zberač
    z `/api/ingest-verify`: `request_refresh` lístok zaradí, `pending_verifications` ho doručí a
    `submit_verify_result` ho dokončí. Strop je `MAX_VERIFY_PER_SITE` na povolenú stránku, opakovaný
    pohľad je len čítanie (lístky nespotrebuje, poradie nezmení) a slot sa uvoľní hneď, ako lístok
    skončí alebo zanikne – prepadnutý termín = `timeout`, nová generácia stránky = `error` bez čakania
    na deadline. Zámerne sa neassertuje súkromný dict `_pending_verifies` ani prepis duplicitného
    `request_id`: dispatch taký stav odmieta (`duplicate_request_id`).
    """

    def setUp(self) -> None:
        other = BookmakerInfo("other", "Other", "Other", "https://other.example/", True, False)
        self.clock = _Clock()
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.gw = Gateway(["fakebook", "other"], tmp, clock=self.clock, lock_dir="", modules={
            "fakebook": _verify_module(), "other": _verify_module("other", ("other.example",), other)})
        self.threads: list[threading.Thread] = []
        self.results: dict[str, list] = {}

    def tearDown(self) -> None:
        try:
            self._finish()
        finally:
            for th in self.threads:
                th.join(timeout=2.0)
            locks.release_all()

    def _finish(self) -> None:
        """Dokončí doručené lístky, aby po teste nezostal čakajúci refresh ani plný slot."""
        for _ in range(4):
            rows = self.gw.pending_verifications()["items"]
            if not rows:
                return
            for row in rows:
                self.gw.submit_verify_result(row["request_id"], ok_flag=False)

    def _start(self, fid: str, *, bookmaker: str = "FakeBook", deadline_ms: int = 60_000,
               force_fresh: bool = False) -> None:
        req = _refresh_req(fid, deadline_ms=deadline_ms, force_fresh=force_fresh)
        if bookmaker != req.bookmaker:
            from dataclasses import replace
            req = replace(req, bookmaker=bookmaker)
        box = self.results.setdefault(fid, [])
        th = threading.Thread(target=lambda: box.append(self.gw.request_refresh(req)), daemon=True)
        th.start()
        self.threads.append(th)

    def _wait(self, wanted: int, timeout: float = 5.0) -> dict:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            view = self.gw.pending_verifications()
            if len(view["items"]) >= wanted:
                return view
            time.sleep(0.01)
        self.fail(f"pohľad nedoručil {wanted} lístkov: {self.gw.pending_verifications()}")

    def _wait_fixture(self, site: str, fid: str, timeout: float = 5.0) -> None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            rows = [row for row in self.gw.pending_verifications()["items"]
                    if row["site"] == site and row["fixture_id"] == fid]
            if rows:
                self.assertEqual(len(rows), 1, "uvoľnený slot sa doručí práve raz")
                return
            time.sleep(0.01)
        self.fail(f"uvoľnený slot nedoručil {site}/{fid}")

    def test_busy_site_coalesces_late_acks_without_starving_other_site(self) -> None:
        # Presne jedno vlákno na stránku. Prvý prechod už exportoval dáta, keď prídu ďalšie ACK.
        workers = self.enterContext(ThreadPoolExecutor(max_workers=2))
        self.enterContext(patch.object(self.gw, "_refresh_workers", workers))
        pump, wait = self.gw.pump, mod.wait
        exported, release, queued = threading.Event(), threading.Event(), threading.Event()
        passes = []

        def slow_pump(name):
            pump(name)
            if name == "fakebook":
                passes.append(name)
                exported.set()
                release.wait(10)

        def wait_for_pump(*args, **kwargs):
            queued.set()  # nasledujúci ACK smie prísť až po zaradení predchádzajúceho
            return wait(*args, **kwargs)

        def verify(fid, bookmaker="FakeBook", host="fake.example", deadline_ms=8000):
            self._start(fid, bookmaker=bookmaker, force_fresh=True, deadline_ms=deadline_ms)
            row, = self._wait(1)["items"]
            self.assertEqual(row["fixture_id"], fid)
            self.clock.t += 0.1
            self.assertEqual(self.gw.ingest([_item(fid, at=self.clock.t, host=host)])["accepted"], 1)
            queued.clear()
            self.assertIs(self.gw.submit_verify_result(row["request_id"], ok_flag=True), True)
            self.assertTrue(queued.wait(2))

        with patch.object(self.gw, "pump", slow_pump), patch.object(mod, "wait", wait_for_pump):
            try:
                verify("first")
                self.assertTrue(exported.wait(2))
                verify("late1")
                verify("late2")
                verify("fast", "Other", "other.example", deadline_ms=1500)
                self.threads[-1].join(3)
                fast, = self.results["fast"]
                self.assertEqual(fast.status, "refreshed", fast.error)
                self.assertIsNone(self.gw.store.find_fixture("FakeBook", "late1", self.clock.t))
            finally:
                release.set()
                for th in self.threads:
                    th.join(3)
        self.assertEqual(len(passes), 2)
        for fid in ("first", "late1", "late2"):
            result, = self.results[fid]
            self.assertEqual(result.status, "refreshed", (fid, result.error))
            self.assertEqual(result.fixture_id, fid)

    def test_timed_out_followup_still_pumps_after_first_pass_fails(self) -> None:
        pump = self.gw.pump
        entered, release, applied = threading.Event(), threading.Event(), threading.Event()

        def fail_first(name):
            if not entered.is_set():
                entered.set()
                release.wait(5)
                raise RuntimeError("prvý prechod")
            pump(name)
            applied.set()

        with patch.object(self.gw, "pump", fail_first):
            try:
                self._start("first")
                row, = self._wait(1)["items"]
                self.assertIs(self.gw.submit_verify_result(row["request_id"], ok_flag=True), True)
                self.assertTrue(entered.wait(2))
                self._start("late", deadline_ms=400)
                row, = self._wait(1)["items"]
                self.assertEqual(self.gw.ingest([_item("late", at=self.clock.t)])["accepted"], 1)
                self.assertIs(self.gw.submit_verify_result(row["request_id"], ok_flag=True), True)
                self.threads[-1].join(2)
                late, = self.results["late"]
                self.assertEqual((late.status, late.error), ("timeout", "pump_deadline_exceeded"))
                self.assertFalse(late.markets)
            finally:
                release.set()
                self.threads[0].join(2)
            self.assertTrue(applied.wait(2))
        self.assertEqual(self.results["first"][0].status, "error")
        self.assertIsNotNone(self.gw.store.find_fixture("FakeBook", "late", self.clock.t))

    def test_view_is_read_only_and_capped_per_site(self) -> None:
        empty = self.gw.pending_verifications()
        self.assertEqual(empty, {"at": self.clock.t, "items": [], "by_site": {}})
        self.assertEqual(json.loads(json.dumps(empty)), empty, "prázdny pohľad je serializovateľný bez NaN")

        fixtures = {"FakeBook": [f"eb{i}" for i in range(6)], "Other": [f"eo{i}" for i in range(6)]}
        for bookmaker, fids in fixtures.items():
            for fid in fids:
                self._start(fid, bookmaker=bookmaker)

        view = self._wait(10)
        rows = view["items"]
        self.assertEqual(view["at"], self.clock.t)
        self.assertEqual(len(rows), 10, "strop platí na stránku, nie na celú bránu")
        self.assertEqual({site: len(rs) for site, rs in view["by_site"].items()},
                         {"fakebook": 5, "other": 5})
        self.assertEqual(len({row["request_id"] for row in rows}), 10, "jeden lístok = jeden riadok")
        for row in rows:
            self.assertLessEqual({"request_id", "fixture_id", "market_ids", "selection_ids",
                                  "force_fresh", "deadline_at"}, set(row))
            self.assertNotIn("generation", row, "nefencovaná stránka generáciu neexportuje")
            self.assertEqual((row["market_ids"], row["selection_ids"]), (["1x2"], ["1"]))
            self.assertFalse(row["force_fresh"])
            self.assertGreater(row["deadline_at"], view["at"])
        # Opakovaný pohľad je len čítanie: nič nespotrebuje, poradie ani stav lístkov nezmení.
        self.assertEqual(self.gw.pending_verifications()["items"], rows)
        self.assertTrue(all(th.is_alive() for th in self.threads), "pohľad nesmie dokončiť refresh")
        self.assertEqual([fid for fid, box in self.results.items() if box], [], "pohľad nespotrebuje lístok")

        # Uvoľnenie jedného slotu sprístupní práve ten lístok, ktorý sa do pohľadu nevošiel.
        for site, bookmaker in (("fakebook", "FakeBook"), ("other", "Other")):
            waiting, = set(fixtures[bookmaker]) - {row["fixture_id"] for row in rows if row["site"] == site}
            rid = next(row["request_id"] for row in rows if row["site"] == site)
            self.assertIs(self.gw.submit_verify_result(rid, ok_flag=False), True)
            self._wait_fixture(site, waiting)
            released = self.gw.pending_verifications()
            self.assertEqual(len(released["items"]), 10)
            self.assertEqual(len(released["by_site"][site]), 5, "slot sa uvoľní len o jeden")
            self.assertEqual(len({row["request_id"] for row in released["items"]}), 10)

    def test_view_retires_expired_ticket_and_reuses_slot(self) -> None:
        from ..ingestion.refresh import STATUS_TIMEOUT

        for fid in (f"el{i}" for i in range(4)):
            self._start(fid)
        self._start("short", deadline_ms=3000, force_fresh=True)
        view = self._wait(5)                     # päť slotov je plných
        short = [row for row in view["items"] if row["fixture_id"] == "short"]
        self.assertEqual(len(short), 1, view["items"])
        self.assertTrue(short[0]["force_fresh"])

        self.clock.t += 5.0                      # termín krátkeho lístka prepadol
        view = self.gw.pending_verifications()
        self.assertNotIn("short", {row["fixture_id"] for row in view["items"]}, "prepadnutý lístok sa nedoručí")
        self.assertEqual(len(view["items"]), 4, "prepadnutý lístok sa z fronty odstráni, nie len skryje")

        # Uvoľnený slot naozaj prijme nový lístok; bez odstránenia by bol šiesty lístok nad stropom.
        self._start("queued")
        self._wait_fixture("fakebook", "queued")
        view = self.gw.pending_verifications()
        self.assertEqual(len(view["items"]), 5)
        self.assertEqual(len({row["request_id"] for row in view["items"]}), 5)

        end = time.monotonic() + 5.0
        while time.monotonic() < end and not self.results.get("short"):
            time.sleep(0.01)
        self.assertTrue(self.results.get("short"), "prepadnutý lístok musí refresh ukončiť")
        self.assertEqual(self.results["short"][0].status, STATUS_TIMEOUT)
        self._finish()

    def test_view_retires_ticket_when_generation_changes(self) -> None:
        from ..ingestion.refresh import STATUS_ERROR

        self._start("gen")
        view = self._wait(1)
        self.assertEqual([row["fixture_id"] for row in view["items"]], ["gen"])
        _state(self.gw, "disable")
        _state(self.gw, "enable")                # nová generácia zruší revalidáciu hneď
        end = time.monotonic() + 5.0
        while time.monotonic() < end and not self.results.get("gen"):
            self.gw.pending_verifications()
            time.sleep(0.01)
        self.assertTrue(self.results.get("gen"))
        self.assertEqual(self.results["gen"][0].status, STATUS_ERROR)
        self.assertEqual(self.results["gen"][0].error, "generation_changed_during_verify")
        self.assertEqual(self.gw.pending_verifications()["items"], [])


def test_structure_grant_changes_before_first_sync() -> None:
    clock = _Clock()
    module = _fake_module()

    class Remembered(module.CaptureSource):
        def __init__(self, clock, state_dir=None, generation=None):
            super().__init__(clock)
            self.witness = None if state_dir is None else Path(state_dir) / f"witness-{generation}"

    module.CaptureSource = Remembered
    module.PERSIST_STRUCTURE = True
    with tempfile.TemporaryDirectory() as tmp:
        def restart():
            return Gateway(["fakebook"], tmp, clock=clock, lock_dir="", modules={"fakebook": module})

        old = restart()
        old.sites["fakebook"].source.witness.touch()
        new = restart()
        assert new.sites["fakebook"].source.witness.is_file()
        old.states.set("fakebook", "disabled", "test", "operator")
        assert restart().sites["fakebook"].source.witness is None
        old.states.set("fakebook", "enabled", None, "operator")
        new.status()
        assert not new.sites["fakebook"].source.witness.exists()


def test_generation_fencing_and_reenable_invalidation() -> None:
    """Generácia rastie len pri prechode do enabled; capture zo zrevokovanej epizódy je stale_generation;
    pre-disable export sa po re-enable neoživí (drop_source) a položka bez generácie je legacy-akceptovaná."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _vgw(tmp, clock)
        try:
            assert gw.plan()["generation"]["fakebook"] == 0
            # legacy položka bez generácie: správanie ako doteraz
            r = gw.ingest([_item("e1", at=clock.t)], "prematch")
            assert r["accepted"] == 1 and not r["rejected"], r
            gw.pump()
            views = list(gw.store.sources("FakeBook", clock.t))
            assert views and any(f.id == "e1" for f in views[0].fixtures)

            gen0 = gw.states.generation("fakebook")
            _state(gw, "disable")
            assert gw.states.generation("fakebook") == gen0, "disable generáciu nemení"
            # počas disable: upload zamietnutý stavom (leak signál), in-flight capture neprejde
            r = gw.ingest([_item("e2", at=clock.t, generation=gen0)], "prematch")
            assert r["rejected"].get("site_disabled") == 1, r
            st = gw.status()["sites"]["fakebook"]
            assert st["disabled_contacts"] == 1 and st["disabled_contact_at"] is not None, st

            _state(gw, "enable")
            gen1 = gw.states.generation("fakebook")
            assert gen1 == gen0 + 1, (gen0, gen1)
            gw.pump()
            # export sa neoživil: starý zápas e1 je preč, kým neprídu nové dáta
            views = list(gw.store.sources("FakeBook", clock.t))
            alive = {f.id for v in views for f in v.fixtures}
            assert "e1" not in alive and "e2" not in alive, alive

            # in-flight capture z epizódy pred revoke, doručený až po re-enable: stale_generation
            r = gw.ingest([_item("e3", at=clock.t, generation=gen0)], "prematch")
            assert r["rejected"].get("stale_generation") == 1, r
            # aktuálna generácia prejde (aj ako integrálny float z JSON)
            r = gw.ingest([_item("e3", at=clock.t, generation=float(gen1))], "prematch")
            assert r["accepted"] == 1, r
            gw.pump()
            views = list(gw.store.sources("FakeBook", clock.t))
            assert any(f.id == "e3" for v in views for f in v.fixtures)
            assert gw.plan()["generation"]["fakebook"] == gen1
            # plán nesie aj udelenie hlavy: zberač podľa neho rozlíši cudzie vytlačenie od re-enable bumpu
            assert "generation_claimed" in gw.plan() and gw.plan()["generation_claimed"]["fakebook"] is False

            # generácia prežije reštart brány (perzistencia v sites.json)
            gw2 = _vgw(tmp, clock)
            assert gw2.states.generation("fakebook") == gen1
            locks.release_all()
        finally:
            locks.release_all()


def test_lifecycle_relay_and_no_silent_stop() -> None:
    """Stop/zlyhanie hlási len zberač: relay platí aj počas disable, nehlásené = chýba (nikdy stop_confirmed),
    stale lifecycle hlásenie sa nefence-uje a koreláciu nesie generation v hlásení."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _vgw(tmp, clock)
        try:
            st = gw.status()["sites"]["fakebook"]
            assert st["lifecycle"] is None, "bez hlásenia zberača nie je žiadny lifecycle stav"
            state_url = "https://fake.example/__surebet_state"

            def state_item(data, at):
                return {"url": state_url, "body": None, "data": data, "captured_at": at}

            running = {"lifecycle": {"site": "fakebook", "phase": "running", "generation": 0, "at": clock.t}}
            r = gw.ingest([state_item({**running, "note": "x"}, clock.t)], "prematch")
            assert r["accepted"] == 1, r
            assert gw.status()["sites"]["fakebook"]["lifecycle"]["phase"] == "running"

            _state(gw, "disable")
            # zlyhanie disposalu dorazí aj po vypnutí a nie je počítané ako leak kolekcie
            failed = {"lifecycle": {"site": "fakebook", "phase": "incomplete", "generation": 0,
                                    "at": clock.t + 1, "detail": "target close timeout"}}
            r = gw.ingest([state_item(failed, clock.t + 1)], "prematch")
            assert r["accepted"] == 1, r
            st = gw.status()["sites"]["fakebook"]
            assert st["lifecycle"]["phase"] == "incomplete" and st["lifecycle"]["detail"] == "target close timeout"
            assert st["disabled_contacts"] == 0, "lifecycle markery nie sú leak kolekcie"
            # neplatné hlásenie sa neuloží
            bogus = {"lifecycle": {"site": "fakebook", "phase": "stopped-ish", "generation": 0, "at": clock.t + 2}}
            gw.ingest([state_item(bogus, clock.t + 2)], "prematch")
            assert gw.status()["sites"]["fakebook"]["lifecycle"]["phase"] == "incomplete"
            # validný stopped po incomplete sa prejaví (novší čas)
            stopped = {"lifecycle": {"site": "fakebook", "phase": "stopped", "generation": 0, "at": clock.t + 3}}
            gw.ingest([state_item(stopped, clock.t + 3)], "prematch")
            st = gw.status()["sites"]["fakebook"]
            assert st["lifecycle"]["phase"] == "stopped" and st["lifecycle"]["generation"] == 0
            assert isinstance(st["lifecycle"]["reported_at"], float)
        finally:
            locks.release_all()


def _claim_module(site: str = "fakebook") -> types.ModuleType:
    """cdp_source so striktným generačným fencingom (ako stake): všetko vrátane markerov len s grantom."""
    m = _verify_module()
    m.SITE = site
    m.REQUIRES_GENERATION = True
    m.GENERATION_FENCED_MARKERS = True
    return m


def _cgw(tmp: str, clock: _Clock, site: str = "fakebook") -> Gateway:
    """Brána striktnej stránky po operátorskom `sites enable`: inicializácia zapíše explicitnú 0
    (neudelenú), z ktorej prvý CAS bootstrap udelí grant 1 – rovnaký postup ako produkcia."""
    gw = Gateway([site], tmp, clock=clock, lock_dir="", modules={site: _claim_module(site)})
    assert gw.states.set(site, mod.ENABLED, None, "operator")
    return gw


_TOK_A = "11111111-1111-4111-8111-111111111111"
_TOK_B = "22222222-2222-4222-8222-222222222222"
_TOK_C = "33333333-3333-4333-8333-333333333333"
_TOK_D = "44444444-4444-4444-8444-444444444444"


def test_claim_generation_cas() -> None:
    """CAS registrácia epizódy: grant sa udeľuje len vzostupne z `previous` nad NEUDELENOU hlavou;
    identický replay vlastníka sa potvrdzuje bez zápisu; bootstrap proti udelenej hlave je krádež
    (conflict); revokácia je viazaná na vlastníctvo grantu (revoke:<token>); chýbajúci súbor,
    chýbajúca položka generácie ani rozbité sekcie nikdy neudelia tichý bootstrap 0→1."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        st = mod.SiteStates(Path(tmp, "sites.json"), clock)
        # REGRESIA vzkriesenia: chýbajúci súbor/položka generácie nie je prvý štart – CAS odmietne.
        outcome, gen = st.claim_generation("fakebook", 0, _TOK_A)
        assert outcome == "inconsistent" and gen == 0, (outcome, gen)
        # inicializuje výlučne operátor (enable zapíše explicitnú 0, neudelenú)
        assert st.set("fakebook", mod.ENABLED, None, "operator")
        assert st.generation("fakebook") == 0 and not st.claimed("fakebook")
        data = json.loads(Path(tmp, "sites.json").read_text())
        assert data["generations"]["fakebook"] == 0, "inicializácia je explicitná v súbore"
        # prvý bootstrap z inicializovanej 0: advanced na 1
        outcome, gen = st.claim_generation("fakebook", 0, _TOK_A)
        assert (outcome, gen) == ("advanced", 1), (outcome, gen)
        # replay strateného potvrdenia vlastníka: rovnaké previous aj token -> replayed, nič sa neposúva
        outcome, gen = st.claim_generation("fakebook", 0, _TOK_A)
        assert (outcome, gen) == ("replayed", 1), (outcome, gen)
        # KRITICKÁ REGRESIA krádeže: bootstrap s previous == hlavou nesúcou cudzí živý grant je conflict.
        # Zberateľ so strateným/malformed záznamom by inak strčil víťaza len čerstvým plánom.
        outcome, gen = st.claim_generation("fakebook", 1, _TOK_B)
        assert outcome == "conflict" and gen == 1, (outcome, gen)
        assert st.generation("fakebook") == 1 and st.claimed("fakebook"), "hlava víťaza je nedotknutá"
        # vlastníkovo pokračovanie po revoke/re-enable nevzniká bootstrapom – najprv odvolanie:
        # cudzí revoke (token nezodpovedá grantu) je conflict, hlava aj grant zostanú
        outcome, gen = st.claim_generation("fakebook", 1, "revoke:" + _TOK_B)
        assert outcome == "conflict" and gen == 1, (outcome, gen)
        assert st.claimed("fakebook"), "cudzia revokácia epizódu nezabije"
        # vlastnícka revokácia (revoke:<grant token>): hlava sa posunie a ostane NEUDELENÁ
        outcome, gen = st.claim_generation("fakebook", 1, "revoke:" + _TOK_A)
        assert (outcome, gen) == ("advanced", 2), (outcome, gen)
        assert st.generation("fakebook") == 2, "revoke hlavu posunul – generácia 1 je mŕtva"
        assert not st.claimed("fakebook"), "revokačný posun nie je grant epizódy"
        # replay revokačnej dvojice: žiadny replayed – conflict je moot, hlava stojí
        outcome, gen = st.claim_generation("fakebook", 1, "revoke:" + _TOK_A)
        assert outcome == "conflict" and gen == 2, (outcome, gen)
        # trvalé v súbore: po reštarte brány je hlava stále neudelená
        st2 = mod.SiteStates(Path(tmp, "sites.json"), clock)
        assert st2.generation("fakebook") == 2 and not st2.claimed("fakebook")
        # bootstrap z neudelenej hlavy udeľuje normálne
        outcome, gen = st2.claim_generation("fakebook", 2, _TOK_B)
        assert (outcome, gen) == ("advanced", 3), (outcome, gen)
        # STALE TOKEN PO NOVŠOM GRANTE: A sa nesmie nikdy nere-registrovať do svojej starej epizódy
        outcome, gen = st2.claim_generation("fakebook", 0, _TOK_A)
        assert outcome == "conflict" and gen == 3, (outcome, gen)
        assert st2.generation("fakebook") == 3, "conflict nič nezapisuje"
        # ani A s novším (ale stále zastaraným) previous: conflict
        outcome, gen = st2.claim_generation("fakebook", 1, _TOK_A)
        assert outcome == "conflict" and gen == 3, (outcome, gen)
        # replay vlastníka cez reštart brány
        st2b = mod.SiteStates(Path(tmp, "sites.json"), clock)
        outcome, gen = st2b.claim_generation("fakebook", 2, _TOK_B)
        assert (outcome, gen) == ("replayed", 3), (outcome, gen)
        # nepovolená stránka: žiadny grant – ani replay vlastníka
        assert st2b.set("fakebook", mod.DISABLED, "test", "operator")
        outcome, gen = st2b.claim_generation("fakebook", 2, _TOK_B)
        assert outcome == "not_enabled", outcome
        outcome, gen = st2b.claim_generation("fakebook", 3, _TOK_C)
        assert outcome == "not_enabled", outcome
        # re-enable posúva generáciu (bump NIE je grant); bootstrap z nej udelí ďalšiu
        assert st2b.set("fakebook", mod.ENABLED, None, "operator")
        assert st2b.generation("fakebook") == 4 and not st2b.claimed("fakebook")
        outcome, gen = st2b.claim_generation("fakebook", 4, _TOK_C)
        assert (outcome, gen) == ("advanced", 5), (outcome, gen)
        # zlý previous (vynechaná generácia): conflict – epizódy sa nepreskakujú
        outcome, gen = st2b.claim_generation("fakebook", 3, _TOK_D)
        assert outcome == "conflict" and gen == 5, (outcome, gen)
        # rozbitá položka generácie/grantu v súbore pri existujúcom grante: fail closed, nič sa neudeľuje
        data = json.loads(Path(tmp, "sites.json").read_text())
        data["generations"]["fakebook"] = "rozbité"
        Path(tmp, "sites.json").write_text(json.dumps(data))
        st3 = mod.SiteStates(Path(tmp, "sites.json"), clock)
        outcome, _ = st3.claim_generation("fakebook", 5, _TOK_D)
        assert outcome == "inconsistent", outcome
        outcome, _ = st3.claim_generation("fakebook", 4, _TOK_C)
        assert outcome == "inconsistent", outcome   # ani replay sa nespáruje cez rozbité sekcie
        # rozbitý CELÝ kontajner generácií (nie dict): fail closed – tichá obnova 0→1 je zakázaná
        data = json.loads(Path(tmp, "sites.json").read_text())
        data["generations"] = "rozbitý kontajner"
        data["claims"] = ["nie", "dict"]
        Path(tmp, "sites.json").write_text(json.dumps(data))
        st4 = mod.SiteStates(Path(tmp, "sites.json"), clock)
        outcome, _ = st4.claim_generation("fakebook", 0, _TOK_D)
        assert outcome == "inconsistent", outcome
        # zmazaný súbor = žiadne pozitívne zázemie: bootstrap odmietne, kým operátor neinicializuje
        Path(tmp, "sites.json").unlink()
        st5 = mod.SiteStates(Path(tmp, "sites.json"), clock)
        outcome, gen = st5.claim_generation("fakebook", 0, _TOK_A)
        assert outcome == "inconsistent" and gen == 0, (outcome, gen)
        assert st5.set("fakebook", mod.ENABLED, None, "operator")
        outcome, gen = st5.claim_generation("fakebook", 0, _TOK_A)
        assert (outcome, gen) == ("advanced", 1), (outcome, gen)


def test_sites_json_durable_write_merging() -> None:
    """Zápis je read-modify-write surového súboru: nedotknuté stránky, neznáme kľúče, generácie aj granty
    ostanú doslova; rozbitá položka inej stránky sa zapisuje späť surovo; zmazaný súbor = čistý štát
    (súbor je jediná autorita – žiadne pamäťové späťzliepanie)."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp, "sites.json")
        others = {"chance": {"state": "denied", "reason": "zberač hlási 403", "since": 1.0, "by": "automat:prematch"},
                  "future": {"state": "disabled", "since": 4.0, "note_x": 1}}
        path.write_text(json.dumps({"version": 1, "sites": others, "note": {"by": "novší nástroj"},
                                    "generations": {"synottip": 1, "odd": "x"},
                                    "claims": {"synottip": {"generation": 1, "claim": "c1", "extra": 9}}}))
        st = mod.SiteStates(path)
        # operátorská zmena inej stránky nič cudzie nezahodí
        assert st.set("stake", mod.DISABLED, "test", "operator")
        data = json.loads(path.read_text())
        assert {k: data["sites"][k] for k in others} == others, data["sites"]
        assert data["note"] == {"by": "novší nástroj"}
        assert data["generations"]["synottip"] == 1 and data["generations"]["odd"] == "x"
        assert data["claims"]["synottip"] == {"generation": 1, "claim": "c1", "extra": 9}
        # CAS grant sa zapíše spolu so stavmi naraz (žiadna cesta ho nesmie prepla) – stake je disabled,
        # preto najprv enable (bump nie je grant) a až potom CAS
        assert st.set("stake", mod.ENABLED, None, "operator")
        cur = st.generation("stake")
        assert st.claim_generation("stake", cur, _TOK_A) == ("advanced", cur + 1)
        data = json.loads(path.read_text())
        assert data["claims"]["stake"]["generation"] == data["generations"]["stake"] == cur + 1
        assert data["generations"]["synottip"] == 1 and data["claims"]["synottip"]["claim"] == "c1"
        # zmazaný súbor: čistý štát podľa súboru (žiadna pamäťová obnova); povolené stránky, generácia 0
        path.unlink()
        st.reload()
        assert st.get("chance")["state"] == "enabled" and st.generation("stake") == 0
        assert not st.claimed("stake")
        # reštart brány číta presne súbor: nič viac, nič menej
        assert mod.SiteStates(path).generation("stake") == 0


def test_strict_claim_fencing() -> None:
    """Stránka s GENERATION_FENCED_MARKERS (stake) prijme kurz len s generáciou udeleného grantu:
    chýbajúca/nulová/bump generácia je stale_generation – ani po re-enable operátora, kým si epizóda
    grant nevyžiada. Markery vrátane odmietnutí: stale generácia sa odmietne bez vedľajšieho efektu
    (zastaralý producent nesmie zablokovať novší zdroj)."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _cgw(tmp, clock)
        try:
            # migrácia: gen0 bez grantu – legacy položky aj „zhodná“ 0 sa zamietnu
            r = gw.ingest([_item("e1", at=clock.t)], "prematch")
            assert r["rejected"].get("stale_generation") == 1, r
            r = gw.ingest([_item("e1", at=clock.t, generation=0)], "prematch")
            assert r["rejected"].get("stale_generation") == 1, r
            # CAS grant: jediná platná generácia epizódy
            res = gw._claim_site_generation("fakebook", 0, _TOK_A)
            assert res["ok"] and res["generation"] == 1 and res["advanced"], res
            assert res["claimed"] is True, "udelený grant hlásí vlastníctvo hlavy"
            assert gw.plan()["generation_claimed"]["fakebook"] is True
            r = gw.ingest([_item("e1", at=clock.t, generation=1)], "prematch")
            assert r["accepted"] == 1, r
            # pre-enable bump generácie (bez grantu) je stale aj pri numerickej zhode po re-enable
            _state(gw, "disable")
            _state(gw, "enable")
            cur = gw.states.generation("fakebook")
            assert cur == 2 and not gw.states.claimed("fakebook")
            r = gw.ingest([_item("e2", at=clock.t, generation=cur)], "prematch")
            assert r["rejected"].get("stale_generation") == 1, r
            res = gw._claim_site_generation("fakebook", 2, _TOK_B)
            assert res["ok"] and res["generation"] == 3, res
            r = gw.ingest([_item("e2", at=clock.t, generation=3)], "prematch")
            assert r["accepted"] == 1, r
            # in-flight zo zrevokovanej epizódy: stale
            r = gw.ingest([_item("e3", at=clock.t, generation=1)], "prematch")
            assert r["rejected"].get("stale_generation") == 1, r
            # stop/incomplete ACK je retrospektíva epizódy, ktorá zhasla: revoke posunie hlavu PRED
            # zatvorením karty, takže prísny fence by ho vždy zahodil a STOP by nikdy nedošiel. Lifecycle-only
            # hlásenie prejde aj so starou generáciou, ale OKLIEŠTENÉ: deny/dáta mŕtvej epizódy sa nezaznamenajú.
            st_item = {"url": "https://fake.example/__surebet_state", "captured_at": clock.t,
                       "data": {"lifecycle": {"site": "fakebook", "phase": "stopped", "generation": 1,
                                              "at": clock.t}, "extra": "nesmie sa uložiť"}, "generation": 1}
            r = gw.ingest([st_item], "prematch")
            assert r["accepted"] == 1, r
            rep = gw.status()["sites"]["fakebook"]["lifecycle"]
            assert rep and rep["phase"] == "stopped" and rep["generation"] == 1, rep
            assert gw.sites["fakebook"].collector_state is None, "collector_state z mŕtvej epizódy sa neuloží"
            # granted state marker prejde celý (vrátane collector_state)
            st_item["generation"] = 3
            st_item["data"]["lifecycle"] = {"site": "fakebook", "phase": "running", "generation": 3, "at": clock.t + 1}
            r = gw.ingest([st_item], "prematch")
            assert r["accepted"] == 1, r
            assert gw.sites["fakebook"].collector_state is not None
            # stale-tagované odmietnutie cudzej epizódy: zamietnuté, stránka sa neblokuje
            r = gw.ingest([{"url": "https://fake.example/__surebet_blocked", "data": {"status": 403},
                            "captured_at": clock.t, "generation": 1}], "prematch")
            assert r["rejected"].get("stale_generation") == 1, r
            assert gw.states.get("fakebook")["state"] == "enabled"
            # odmietnutie BEZ generácie na striktnej stránke: legacy/zombie – zamietnuté, nezablokuje
            r = gw.ingest([{"url": "https://fake.example/__surebet_blocked", "data": {"status": 403},
                            "captured_at": clock.t}], "prematch")
            assert r["rejected"].get("stale_generation") == 1, r
            assert gw.states.get("fakebook")["state"] == "enabled"
        finally:
            locks.release_all()


def test_blocked_marker_fencing_order() -> None:
    """Odmietnutie s aktuálnym grantom epizódy prejde a zablokuje stránku; CAS na zamietnutej stránke
    je odmietnutý – ani replay vlastníka; po resume sa grant udeľuje znovu (na vyššiu generáciu)."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _cgw(tmp, clock)
        try:
            res = gw._claim_site_generation("fakebook", 0, _TOK_A)
            assert res["ok"] and res["generation"] == 1, res
            r = gw.ingest([{"url": "https://fake.example/__surebet_blocked", "data": {"status": 429},
                            "captured_at": clock.t, "generation": 1}], "prematch")
            assert r["accepted"] == 1, r
            assert gw.states.get("fakebook")["state"] == "rate_limited"
            # CAS na zamietnutej stránke je odmietnutý – ani replay vlastníka
            res = gw._claim_site_generation("fakebook", 0, _TOK_A)
            assert not res["ok"] and res["error"] == "not_enabled", res
            res = gw._claim_site_generation("fakebook", 1, _TOK_C)
            assert not res["ok"], res
            # resume (jedine východisko) znova povolí registráciu; grant ide na vyššiu generáciu
            assert gw.states.set("fakebook", mod.ENABLED, None, "operator", allowed_from=(mod.ENABLED,) + mod.DENIALS)
            cur = gw.states.generation("fakebook")
            res = gw._claim_site_generation("fakebook", cur, _TOK_D)
            assert res["ok"] and res["generation"] == cur + 1, res
        finally:
            locks.release_all()


def test_continuation_vs_advance_invalidation() -> None:
    """Graceful restart (identický replay páru previous+claim) je pokračovanie: generácia sa nemení,
    export žije ďalej a stránka sa neinvaliduje. Nová epizóda (posun cez CAS) invaliduje export.
    Revoke epizódy je CAS posun čerstvým tokenom: starý grant zhasína okamžite a trvalo.
    Reštart brány samotný nič nemení (trvalý súbor)."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _cgw(tmp, clock)
        try:
            assert gw._claim_site_generation("fakebook", 0, _TOK_A)["ok"]
            r = gw.ingest([_item("e1", at=clock.t, generation=1)], "prematch")
            assert r["accepted"] == 1
            gw.pump()
            alive = {f.id for v in gw.store.sources("FakeBook", clock.t) for f in v.fixtures}
            assert "e1" in alive, alive
            # replay pokračovania: žiadna invalidácia – dáta ostávajú exportované
            res = gw._claim_site_generation("fakebook", 0, _TOK_A)
            assert res["ok"] and not res["advanced"] and res["generation"] == 1, res
            gw.pump()
            alive = {f.id for v in gw.store.sources("FakeBook", clock.t) for f in v.fixtures}
            assert "e1" in alive, "graceful restart nesmie zhodiť export"
            # cudzí revoke (token nezodpovedá grantu) je conflict – epizódu nezabije
            res = gw._claim_site_generation("fakebook", 1, "revoke:" + _TOK_D)
            assert not res["ok"] and res["error"] == "conflict", res
            r = gw.ingest([_item("e1y", at=clock.t, generation=1)], "prematch")
            assert r["accepted"] == 1, "grant žije – cudzia revokácia ho nezasiahla"
            # REVOKE epizódy 1 vlastníkom: revoke:<grant token> z previous=1 – hlava sa posunie NEUDELENÁ
            res = gw._claim_site_generation("fakebook", 1, "revoke:" + _TOK_A)
            assert res["ok"] and res["advanced"] and res["generation"] == 2, res
            assert not gw.states.claimed("fakebook"), "revokačná hlava nie je grant"
            # grant 1 je mŕtvy: replay jeho pôvodnej dvojice je conflict, položky gen1 sú stale
            res = gw._claim_site_generation("fakebook", 0, _TOK_A)
            assert not res["ok"] and res["error"] == "conflict", res
            r = gw.ingest([_item("e1x", at=clock.t, generation=1)], "prematch")
            assert r["rejected"].get("stale_generation") == 1, r
            alive = {f.id for v in gw.store.sources("FakeBook", clock.t) for f in v.fixtures}
            assert "e1" not in alive, "revoke nesmie nechať pre-epsizóda export živiť"
            # generácia z plánu je autoritatívna pre zberača; hlava je neudelená (reštart sa obnoví bootstrapom)
            assert gw.plan()["generation"]["fakebook"] == 2
            assert gw.plan()["generation_claimed"]["fakebook"] is False
            # reštart brány: generácia prežije trvalo; bootstrap z neudelenej hlavy udelí nový grant
            locks.release_all()
            gw2 = _cgw(tmp, clock)
            res = gw2._claim_site_generation("fakebook", 2, _TOK_D)
            assert res["ok"] and res["advanced"] and res["generation"] == 3, res
        finally:
            locks.release_all()


def test_claim_endpoint_http() -> None:
    """POST /api/ingest-stake-generation: ingest token povinný, validácia tvaru (previous int >= 0,
    claim UUID), conflict 409 s autoritatívnou generáciou, replay 200 advanced=false; chybné telo 400."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _cgw(tmp, clock, site="stake")
        try:
            srv = make_server(gw, port=0, ingest_token="ing", odds_token="tok")
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                r = requests.post(f"{base}/api/ingest-stake-generation",
                                  json={"previous": 0, "claim": _TOK_A}, timeout=3.0)
                assert r.status_code == 403, r.status_code        # bez tokenu
                r = requests.post(f"{base}/api/ingest-stake-generation",
                                  json={"previous": 0, "claim": _TOK_A},
                                  headers={"X-Ingest-Token": "ing"}, timeout=3.0)
                assert r.status_code == 200, r.text
                body = r.json()
                assert body["ok"] and body["generation"] == 1 and body["advanced"], body
                # identický replay: 200, advanced=false, generácia rovnaká
                r = requests.post(f"{base}/api/ingest-stake-generation",
                                  json={"previous": 0, "claim": _TOK_A},
                                  headers={"X-Ingest-Token": "ing"}, timeout=3.0)
                assert r.status_code == 200 and r.json()["advanced"] is False and r.json()["generation"] == 1, r.text
                # stale previous: 409 s autoritatívnou generáciou brány
                r = requests.post(f"{base}/api/ingest-stake-generation",
                                  json={"previous": 0, "claim": _TOK_B},
                                  headers={"X-Ingest-Token": "ing"}, timeout=3.0)
                assert r.status_code == 409, r.status_code
                assert r.json()["generation"] == 1 and r.json()["error"] == "conflict", r.text
                # chybné tvary: 400 (zlý previous, zlý claim UUID, chýbajúce polia)
                for bad in ({"claim": _TOK_A}, {"previous": 0}, {"previous": -1, "claim": _TOK_A},
                            {"previous": "0", "claim": _TOK_A}, {"previous": 0, "claim": "nie-uuid"},
                            {"previous": 0, "claim": ""}, {"previous": 0.5, "claim": _TOK_A}):
                    r = requests.post(f"{base}/api/ingest-stake-generation", json=bad,
                                      headers={"X-Ingest-Token": "ing"}, timeout=3.0)
                    assert r.status_code == 400, (bad, r.status_code, r.text)
                # bootstrap proti udelenej hlave je krádež: 409 conflict aj s čerstvým previous
                r = requests.post(f"{base}/api/ingest-stake-generation",
                                  json={"previous": 1, "claim": _TOK_B},
                                  headers={"X-Ingest-Token": "ing"}, timeout=3.0)
                assert r.status_code == 409 and r.json()["claimed"] is True, r.text
                # vlastnícka revokácia cez HTTP: revoke:<grant token> posunie hlavu neudelene
                r = requests.post(f"{base}/api/ingest-stake-generation",
                                  json={"previous": 1, "claim": "revoke:" + _TOK_A},
                                  headers={"X-Ingest-Token": "ing"}, timeout=3.0)
                assert r.status_code == 200 and r.json()["generation"] == 2, r.text
                # integrálny float previous sa prijme (JSON klienti) – bootstrap z neudelenej hlavy
                r = requests.post(f"{base}/api/ingest-stake-generation",
                                  json={"previous": 2.0, "claim": _TOK_B},
                                  headers={"X-Ingest-Token": "ing"}, timeout=3.0)
                assert r.status_code == 200 and r.json()["generation"] == 3, r.text
            finally:
                srv.shutdown()
                srv.server_close()
        finally:
            locks.release_all()


def test_market_review_survives_package_bounding() -> None:
    """Dôkazy market_review v package nesmie zahodiť celkový strop: orezávajú sa riadky, nie celý kľúč."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        rows = [{"type_id": str(1000 + i), "name": "M" * 200, "occurrences": i + 1,
                 "examples": [{"fixture": f"f{i}"}]} for i in range(60)]
        mod = _verify_module()
        orig = mod.CaptureSource.status

        def status(self):
            base = orig(self)
            base["market_review"] = rows
            return base
        mod.CaptureSource.status = status
        gw = Gateway(["fakebook"], tmp, clock=clock, lock_dir="", modules={"fakebook": mod})
        try:
            gw.ingest([_item("e1", at=clock.t)], "prematch")
            pkg = gw.status()["sites"]["fakebook"]["package"]
            review = pkg.get("market_review")
            assert isinstance(review, list) and review, pkg.keys()
            assert len(review) <= 25, len(review)
            assert pkg.get("market_review_dropped") == 60 - len(review), pkg.get("market_review_dropped")
            assert "review_evidence" not in pkg
            assert not pkg.get("_truncated"), "mierne balenie nesmie skončiť celkovým _truncated"
            # aj pri rozvláknenom zvyšku statusu dôkazy prežijú
            def huge_status(self):
                base = orig(self)
                base["noise"] = "N" * 40000
                base["market_review"] = rows[:5]
                return base
            mod.CaptureSource.status = huge_status
            pkg = gw.status()["sites"]["fakebook"]["package"]
            assert len(pkg.get("market_review") or []) == 5, pkg.keys()
        finally:
            locks.release_all()


def test_status_hides_blocked_capture_source_until_replacement() -> None:
    from ..bookmakers.synottip.tests_replay_generation import _binding
    from ..bookmakers.synottip.tests_wave2b_source import T0, _full_detail_item

    with tempfile.TemporaryDirectory() as tmp:
        clock = _Clock(T0)
        gw = Gateway(["synottip", "fakebook"], tmp, clock=clock, lock_dir="",
                     modules={"fakebook": _fake_module()})

        def rotate():
            for state in (mod.DISABLED, mod.ENABLED):
                assert gw.states.set("synottip", state, None, "operator")
            return gw.status()["sites"]

        item = _binding(gw) | _full_detail_item(T0)
        assert gw.ingest([item, _item("peer", at=T0)])["accepted"] == 2
        gw.pump()
        assert gw.status()["sites"]["synottip"]["package"].get("market_review")

        with patch.object(gw, "_new_source", side_effect=RuntimeError("synthetic")), \
                patch.object(mod.log, "exception"):
            failed = rotate()
        assert gw.sites["synottip"].capture_blocked
        for sites in (failed, gw.status()["sites"]):
            row = sites["synottip"]
            assert row["generation"] == 1 and row["source"]["state"] == "no_data"
            assert "market_review" not in row["package"], "zlyhaná výmena preniesla staré dôkazy"
            assert row["package"] == {"error": "capture_blocked"}
            assert sites["fakebook"]["package"]["fixtures"] == 1

        fresh = rotate()["synottip"]
        assert fresh["generation"] == 2 and fresh["package"]["fixtures"] == 0
        assert not fresh["package"].get("market_review")
        assert gw.ingest([_binding(gw) | _full_detail_item(T0)])["accepted"] == 1
        gw.pump()
        assert gw.status()["sites"]["synottip"]["package"]["fixtures"] == 1
        clock.t += 31  # prvý status novej generácie uložil prázdne market_review na 30 s
        assert gw.status()["sites"]["synottip"]["package"].get("market_review")


def test_http_refresh_roundtrip_and_denials() -> None:
    """End-to-end cez HTTP: POST /odds/v1/refresh → /api/ingest-verify → upload → verify-result → store."""
    from ..ingestion.refresh import STATUS_ERROR, STATUS_NOT_FOUND, STATUS_REFRESHED
    with tempfile.TemporaryDirectory() as tmp:
        clock = _Clock(time.time())
        gw = _vgw(tmp, clock)
        try:
            srv = make_server(gw, "127.0.0.1", 0, ingest_token="ing", odds_token="odds")
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            base = f"http://127.0.0.1:{port}"
            try:
                gw.pump()

                def roundtrip(fid, data, expect_status, expect_err=None):
                    out: list = []

                    def _call():
                        resp = requests.post(f"{base}/odds/v1/refresh",
                                             json=_refresh_req(fid).to_json(),
                                             headers={"X-Odds-Token": "odds"}, timeout=6.0)
                        out.append(resp.json())

                    t = threading.Thread(target=_call, daemon=True)
                    t.start()
                    rid = None
                    end = time.monotonic() + 3.0
                    while time.monotonic() < end:
                        ver = requests.get(f"{base}/api/ingest-verify",
                                           headers={"X-Ingest-Token": "ing"}, timeout=3.0).json()
                        rows = [r for r in ver["items"] if r["fixture_id"] == fid]
                        if rows:
                            rid = rows[0]["request_id"]
                            break
                        if out:
                            break
                        time.sleep(0.02)
                    if rid is not None:
                        clock.t = time.time()
                        if data is not None:
                            up = requests.post(f"{base}/api/ingest",
                                               json={"items": [_item(fid, at=clock.t, data=data)]},
                                               headers={"X-Ingest-Token": "ing",
                                                        "X-Surebet-Automat": "prematch"}, timeout=3.0)
                            assert up.status_code == 200 and up.json()["accepted"] == 1, up.text
                        rb = requests.post(f"{base}/api/ingest-verify-result",
                                           json={"request_id": rid, "ok": True},
                                           headers={"X-Ingest-Token": "ing"}, timeout=3.0)
                        assert rb.status_code == 200 and rb.json()["ok"] is True
                    t.join(timeout=6.0)
                    assert out, "refresh odpoveď chýba"
                    assert out[0]["status"] == expect_status, out[0]
                    if expect_err is not None:
                        assert out[0]["error"] == expect_err, out[0]
                    return out[0]

                r = roundtrip("h_pos", {"id": "h_pos"}, STATUS_REFRESHED)
                assert r["markets"]["1x2"]["prices"]["1"] == 2.1
                roundtrip("h_missing", {"id": "h_missing", "markets": {"other": {"1": 2.1}}},
                          STATUS_NOT_FOUND, "requested_market_missing")
                roundtrip("h_look", {"id": "h_look", "markets": {"dc": {"1": 2.1}}},
                          STATUS_NOT_FOUND, "requested_market_missing")
                roundtrip("h_empty", None, STATUS_ERROR)          # ok=True bez capture: žiadny dôkaz
                # výsledok pre neznáme request_id: 404
                rb = requests.post(f"{base}/api/ingest-verify-result",
                                   json={"request_id": "req_none", "ok": True},
                                   headers={"X-Ingest-Token": "ing"}, timeout=3.0)
                assert rb.status_code == 404
            finally:
                srv.shutdown()
                srv.server_close()
        finally:
            locks.release_all()




def test_stake_requires_lease_and_preserves_query_start() -> None:
    from ..bookmakers.stake.tests import AB, DETAIL_AT, _item as capture
    with tempfile.TemporaryDirectory() as tmp:
        gw = Gateway(["stake"], tmp, clock=lambda: DETAIL_AT, lock_dir=tmp)
        try:
            row = capture(light=False, detail=True, fid=AB)
            # stake je striktne generačne fence-ovaný: bez udeleného grantu neprejde nič, ani „zhodná“ 0
            for invalid in ({}, {"generation": None}, {"generation": True}, {"generation": -1},
                            {"generation": 0}, {"generation": 1}):
                result = gw.ingest([{**row, **invalid}], "prematch")
                assert result["rejected"].get("stale_generation") == 1, result
            assert gw.states.set("stake", mod.ENABLED, None, "operator")  # inicializácia generácie operátorom
            res = gw.claim_stake_generation(0, "tok-stake")
            assert res["ok"] and res["generation"] == 1 and res["advanced"], res
            assert gw.ingest([{**row, "generation": 1}], "prematch")["accepted"] == 1
            gw.pump()
            fx = next(f for src in gw.store.sources("Stake", DETAIL_AT) for f in src.fixtures if f.id == AB)
            assert fx.markets[0].confirmed_at == row["started_at"] < row["captured_at"]
            gw.states.set("stake", mod.DISABLED, "test", "test")
            # striktný fencing: aj stop ACK musí niesť generáciu epizódy, ktorá ho hlási (inak sa zahodí)
            gw.ingest([{"url": "https://stake.com/__surebet_state", "captured_at": DETAIL_AT, "generation": 1,
                        "data": {"lifecycle": {"site": "stake", "phase": "stopped", "generation": 1,
                                               "at": DETAIL_AT}}}], "prematch")
            assert gw.status()["sites"]["stake"]["lifecycle"]["phase"] == "stopped"
            gw.states.set("stake", mod.ENABLED, "test", "test")
            assert gw.status()["sites"]["stake"]["lifecycle"] is None, "nová epizóda nemá dôkaz predchádzajúceho STOP"
        finally:
            locks.release_all()


def _collector_cycle(gw: Gateway, fixture_id: str, rows_expected: int = 1, timeout: float = 3.0) -> list[dict]:
    """Emulácia zberača cez generickú verify frontu: počká, kým sa čakajúce riadky zápasu objavia
    v `pending_verifications` (presne to, čo zberač číta z `/api/ingest-verify`), vráti riadky."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rows = [r for r in gw.pending_verifications()["items"] if r["fixture_id"] == fixture_id]
        if len(rows) >= rows_expected:
            return rows
        time.sleep(0.01)
    return []


def test_synottip_refresh_via_active_queue() -> None:
    """Aktívna revalidácia SYNOTtip ide generickou verify frontou ako každá iná stránka: force_fresh
    požiadavka sa doručí zberačovi, čerstvé potvrdenie dôkazu musí vzniknúť z capture PUBLIKOVANÉHO
    až po dispatchi; publikácia z času pred dispatchom (stale) ani vypršané vlastné TTL trhu
    revalidáciu nedokazujú. Neforce požiadavka na čerstvý trh ide skratkou fresh_enough bez fronty."""
    from dataclasses import replace
    from ..ingestion.refresh import RefreshRequest

    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = Gateway(["synottip"], tmp, clock=clock, lock_dir="",
                     modules={"synottip": _fake_module("synottip")})
        gw.ingest([_item(at=clock.t)])
        fx = gw.sites["synottip"].source.fx["e1"]

        def publish(at, *, sel_status="open", market_status="open", max_age=None):
            m = replace(fx.markets[0], confirmed_at=at, status=market_status, max_age=max_age,
                        selections=(replace(fx.markets[0].selections[0], status=sel_status),
                                    fx.markets[0].selections[1]))
            gw.sites["synottip"].source.fx["e1"] = replace(fx, confirmed_at=at, markets=(m,))
            gw.pump()

        try:
            publish(clock.t)
            req = RefreshRequest("FakeBook", "e1", market_ids=("1x2",), selection_ids=("1",),
                                 force_fresh=True, deadline_ms=1500)
            # čerstvé potvrdenie bez force_fresh: skratka, žiadna práca pre zberača
            assert gw.request_refresh(replace(req, force_fresh=False)).status == "fresh_enough"

            # force_fresh: publikácia až po dispatchi dokazuje; zberač potvrdí cez generickú frontu
            def fresh_go(_rid):
                clock.t += 2.0
                publish(clock.t)
                assert gw.submit_verify_result(_rid, ok_flag=True)
            r = _complete_verify(gw, req, fresh_go)
            assert r.status == "refreshed" and r.markets["1x2"]["confirmed_at"] == clock.t, (r.status, r.error)

            # capture z času pred dispatchom: zberač aj ACKuje, dôkaz je stale -> nesmie potvrdiť
            def stale_go(_rid):
                clock.t += 2.0
                publish(clock.t - 100.0)
                assert gw.submit_verify_result(_rid, ok_flag=True)
            clock.t += 1.0
            publish(clock.t)
            r = _complete_verify(gw, req, stale_go)
            assert r.status != "refreshed" and r.error == "verify_proof_not_fresh", (r.status, r.error)

            # pozastavený výber v čerstvom capture nie je v ponuke -> requested_selection_missing
            def suspended_sel_go(_rid):
                clock.t += 2.0
                publish(clock.t, sel_status="suspended")
                assert gw.submit_verify_result(_rid, ok_flag=True)
            r = _complete_verify(gw, req, suspended_sel_go)
            assert r.status == "not_found" and r.error == "requested_selection_missing", (r.status, r.error)

            # pozastavený trh nie je použiteľný dôkaz ani pri čerstvom capture
            def suspended_mkt_go(_rid):
                clock.t += 2.0
                publish(clock.t, market_status="suspended")
                assert gw.submit_verify_result(_rid, ok_flag=True)
            r = _complete_verify(gw, req, suspended_mkt_go)
            assert r.status != "refreshed" and r.error == "requested_market_unavailable", (r.status, r.error)

            # vlastná krátka expirácia trhu: capture po dispatchi, ale vyhodnotený až za TTL -> nie dôkaz
            def ttl_go(_rid):
                clock.t += 2.0
                publish(clock.t, max_age=1.0)
                clock.t += 3.0                     # capture je už za vlastným TTL trhu
                assert gw.submit_verify_result(_rid, ok_flag=True)
            r = _complete_verify(gw, req, ttl_go)
            assert r.status != "refreshed" and r.error == "verify_proof_not_fresh", (r.status, r.error)

            # už začatý zápas nie je PREMATCH cieľ: čerstvý capture revalidáciu nedokazuje
            fx_started = replace(fx, start=clock.t)
            def started_go(_rid):
                clock.t += 2.0
                gw.sites["synottip"].source.fx["e1"] = replace(
                    fx_started, confirmed_at=clock.t,
                    markets=(replace(fx_started.markets[0], confirmed_at=clock.t),))
                gw.pump()
                assert gw.submit_verify_result(_rid, ok_flag=True)
            gw.sites["synottip"].source.fx["e1"] = fx_started
            gw.pump()
            r = _complete_verify(gw, req, started_go)
            assert not r.ok and r.error == "fixture_not_prematch", (r.status, r.error)
        finally:
            locks.release_all()


def test_concurrent_selection_requests_exact_publication_proof() -> None:
    """Regresia exaktnej koalescencie výberov cez skutočnú publikáciu kolektora:
    dve súbežné force_fresh požiadavky na TEN ISTÝ zápas a trh s RÓZNYMI výbermi sa nesmú
    zlúčiť ani vzájomne potvrdiť. Zberač publikuje jediný reálny detail zápasu (nahrávka
    `prematch_ext_3925289` cez produkčný `synottip.cdp_source`), v ktorom je iba jeden z výberov –
    vráti sa presne jedna požiadavka ako refreshed, druhá padne na presnom vstupe (výber v publikácii
    nie je), hoci samotný ACK zberača prišiel pre obe."""
    from ..ingestion.refresh import RefreshRequest
    from ..bookmakers.synottip import cdp_source as synot_mod
    from ..bookmakers.synottip.tests import PREMATCH, _item as synot_item, _load as synot_load

    rec = synot_load(PREMATCH)
    t0 = float(rec["t"])
    body_rv = rec["response"]["ReturnValue"]
    clock = _Clock(t0)
    with tempfile.TemporaryDirectory() as tmp:
        gw = Gateway(["synottip"], tmp, clock=clock, lock_dir=tmp)
        try:
            assert synot_mod.SITE == "synottip"
            ext = "/WebServices/Api/SportsBettingService.svc/GetWebStandardEventExt"
            eid = "3925289"

            def detail_item(at):
                plan = gw.plan(site_filter=synot_mod.SITE)
                return {**synot_item(ext, {"EventID": 3925289}, body_rv, at=at),
                        "generation": plan["generation"][synot_mod.SITE],
                        "capture_epoch": plan["capture_epoch"][synot_mod.SITE]}

            # počiatočná publikácia: zápas v store, trhy z reálneho detailu
            assert gw.ingest([detail_item(t0)], "prematch")["accepted"] == 1
            gw.pump()
            src = gw.store.fixture(synot_mod.INFO.bookmaker, synot_mod.SOURCE, eid, clock.t)
            assert src and src[0].markets, "reálny detail sa nepremapoval do store"
            real_market = src[0].markets[0]
            mid = real_market.id
            real_sel = next(s.id for s in real_market.selections if s.offered)
            missing_sel = real_sel + "999999999"          # rovnaký trh, ale výber v publikácii nie je

            base = dict(market_ids=(mid,), deadline_ms=3500, force_fresh=True)
            req_hit = RefreshRequest(synot_mod.INFO.bookmaker, eid, selection_ids=(real_sel,), **base)
            req_miss = RefreshRequest(synot_mod.INFO.bookmaker, eid, selection_ids=(missing_sel,), **base)
            results: dict[str, object] = {}

            def call(tag, req):
                results[tag] = gw.request_refresh(req)

            th_hit = threading.Thread(target=call, args=("hit", req_hit), daemon=True)
            th_miss = threading.Thread(target=call, args=("miss", req_miss), daemon=True)
            th_hit.start(); th_miss.start()
            rows = _collector_cycle(gw, eid, rows_expected=2)
            assert len(rows) == 2, "rozličné výbery sa nesmú koalescovať do jedného riadku fronty"
            assert {tuple(r["selection_ids"]) for r in rows} == {(real_sel,), (missing_sel,)}, rows

            # zberač vykoná JEDNU natívnu prácu: jediná publikácia detailu až po dispatchi oboch riadkov
            clock.t += 2.0
            assert gw.ingest([detail_item(clock.t)], "prematch")["accepted"] == 1
            for row in rows:
                assert gw.submit_verify_result(row["request_id"], ok_flag=True)
            th_hit.join(timeout=5.0); th_miss.join(timeout=5.0)
            assert "hit" in results and "miss" in results, results.keys()

            hit, miss = results["hit"], results["miss"]
            assert hit.status == "refreshed", (hit.status, hit.error)
            assert hit.matched_requested_selections and hit.markets[mid]["prices"].get(real_sel) is not None
            outcomes = {hit.status, miss.status}
            assert outcomes == {"refreshed", "not_found"}, (hit.status, miss.status, miss.error)
            assert miss.error == "requested_selection_missing", miss.error
            ok_count = sum(1 for r in (hit, miss) if r.ok)
            assert ok_count == 1, "jedna publikácia potvrdila viac než presne jednu požiadavku"

            # identické požiadavky sa zlúčia do jedného riadku; obaja čakajúci dostanú vlastný výsledok.
            # Posun hodín za cooldown koordinátora (15 s) aj vekové okno 0 znemožní skratky, takže obe
            # neforce požiadavky garantovane vojdú do fronty – nie len tá, ktorá nabehne neskôr.
            clock.t += 20.0
            dup_results: list = []
            dup = dict(market_ids=(mid,), deadline_ms=3500, force_fresh=False, max_confirmed_age_sec=0.0)
            req_d1 = RefreshRequest(synot_mod.INFO.bookmaker, eid, selection_ids=(real_sel,), **dup)
            req_d2 = RefreshRequest(synot_mod.INFO.bookmaker, eid, selection_ids=(real_sel,), **dup)
            def call_dup(req):
                dup_results.append(gw.request_refresh(req))
            d1 = threading.Thread(target=call_dup, args=(req_d1,), daemon=True)
            d2 = threading.Thread(target=call_dup, args=(req_d2,), daemon=True)
            d1.start(); d2.start()
            time.sleep(0.4)
            rows = [r for r in gw.pending_verifications()["items"] if r["fixture_id"] == eid]
            assert len(rows) == 1, "identické požiadavky musia zdieľať jeden riadok fronty (jedna natívna práca)"
            clock.t += 2.0
            assert gw.ingest([detail_item(clock.t)], "prematch")["accepted"] == 1
            assert gw.submit_verify_result(rows[0]["request_id"], ok_flag=True)
            d1.join(timeout=5.0); d2.join(timeout=5.0)
            assert len(dup_results) == 2 and all(r.ok for r in dup_results), dup_results
            assert sum(1 for r in dup_results if r.deduplicated) == 1, dup_results
            assert len({r.request_id for r in dup_results}) == 2, "každý čakateľ nesie vlastný request_id"
        finally:
            locks.release_all()


def test_refresh_concurrent_callers_are_independent() -> None:
    """Súbežné čakanie cez frontu je per-caller: krátky termín jednej požiadavky nesmie ukončiť druhú
    a publikácia dokazuje každú zvlášť podľa jej vlastných presných vstupov (nie zdieľaného verdiktu)."""
    from dataclasses import replace
    from ..ingestion.refresh import RefreshRequest

    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = Gateway(["synottip"], tmp, clock=clock, lock_dir="",
                     modules={"synottip": _fake_module("synottip")})
        gw.ingest([_item(at=clock.t)])
        fx = gw.sites["synottip"].source.fx["e1"]

        def publish(at):
            m = replace(fx.markets[0], confirmed_at=at)
            gw.sites["synottip"].source.fx["e1"] = replace(fx, confirmed_at=at, markets=(m,))
            gw.pump()

        try:
            publish(clock.t)
            req_a = RefreshRequest("FakeBook", "e1", market_ids=("1x2",), selection_ids=("nonexistent",),
                                   deadline_ms=200, force_fresh=True)
            req_b = RefreshRequest("FakeBook", "e1", market_ids=("1x2",), selection_ids=("1",),
                                   deadline_ms=3000, force_fresh=True)
            results: dict[str, object] = {}

            def call(tag, req):
                results[tag] = gw.request_refresh(req)

            ta = threading.Thread(target=call, args=("a", req_a), daemon=True)
            tb = threading.Thread(target=call, args=("b", req_b), daemon=True)
            ta.start(); tb.start()
            deadline = time.monotonic() + 2.0
            while "a" not in results and time.monotonic() < deadline:
                time.sleep(0.005)                 # termín A vyprší (zberač ho neobslúžil), B ešte čaká
            assert "a" in results and results["a"].status == "timeout", results.get("a")
            assert "b" not in results, "timeout iného volajúceho ukončil aj požiadavku B"

            rows = [r for r in gw.pending_verifications()["items"] if r["fixture_id"] == "e1"]
            assert len(rows) == 1, "po vypršaní A čaká vo fronte už len B"
            clock.t += 1.0
            publish(clock.t)
            assert gw.submit_verify_result(rows[0]["request_id"], ok_flag=True)
            tb.join(timeout=5.0)
            assert results["b"].status == "refreshed", results["b"]
            assert results["b"].markets["1x2"]["confirmed_at"] == clock.t
        finally:
            locks.release_all()


def _nike_module() -> types.ModuleType:
    """Falošná Niké stránka: rovnaký capture tvar ako _verify_module, ale s epizodickým fencingom
    (REQUIRES_GENERATION + striktné markery), ako ho vyžaduje reálny balík nike/cdp_source."""
    mod = _verify_module("nike", ("nike.sk",), BookmakerInfo("nike", "Niké", "Niké", "https://nike.sk/", True, False))
    mod.REQUIRES_GENERATION = True
    mod.GENERATION_FENCED_MARKERS = True
    return mod


def _ngw(tmp: str, clock: _Clock) -> Gateway:
    return Gateway(["nike"], tmp, clock=clock, lock_dir="", modules={"nike": _nike_module()})


def _nike_item(fid="e1", at=None, generation=0, path="/api/x", **extra):
    it = _item(fid, at=at, host="nike.sk", path=path, generation=generation)
    for key in ("markets", "stamp"):                    # brána preposiela len data – kľúče drôtu patria doň
        if key in extra:
            it["data"][key] = extra.pop(key)
    return {**it, **extra}


def _nike_state(data, at, generation=0, **extra):
    return {"url": "https://nike.sk/__surebet_state", "body": None, "data": data,
            "captured_at": at, "generation": generation, **extra}


CLAIM1 = "11111111-2222-4333-8444-555555555555"
CLAIM2 = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
CLAIM3 = "12345678-1234-4234-8234-123456789abc"


def test_nike_generation_cas_semantics() -> None:
    """CAS registrácia epizódy: valid/stale/mismatch/replay/rollover/reštart + žiadne vzkriesenie
    pri disabled/denied. Potvrdenie (claim UUID) je perzistované a replikované len identicky."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _ngw(tmp, clock)
        try:
            # valid: 0 -> 1
            r = gw.claim_nike_generation(0, CLAIM1)
            assert r["ok"] and r["generation"] == 1 and r["advanced"] is True, r
            assert gw.states.generation("nike") == 1
            # replay rovnakého potvrdenia: stále ok, generácia 1 (idempotentné, nie advanced znova)
            r = gw.claim_nike_generation(0, CLAIM1)
            assert r["ok"] and r["generation"] == 1 and r["advanced"] is False, r
            # cudzie potvrdenie pre rovnaké previous: konflikt, generácia sa nehýbe
            r = gw.claim_nike_generation(0, CLAIM2)
            assert not r["ok"] and r["error"] == "conflict" and r["generation"] == 1, r
            # stale previous (epizóda 0 dávno preč)
            r = gw.claim_nike_generation(0, CLAIM3)
            assert not r["ok"] and r["error"] == "conflict" and r["generation"] == 1, r
            # mismatch: previous nesedí s aktuálnou generáciou
            r = gw.claim_nike_generation(3, CLAIM2)
            assert not r["ok"] and r["error"] == "conflict" and r["generation"] == 1, r
            assert gw.states.generation("nike") == 1
            # rollover: správne previous posunie ďalej
            r = gw.claim_nike_generation(1, CLAIM2)
            assert r["ok"] and r["generation"] == 2 and r["advanced"] is True, r
            # replay staršieho prechodu už neplatí (generácia je 2, nie previous+1)
            r = gw.claim_nike_generation(0, CLAIM1)
            assert not r["ok"] and r["generation"] == 2, r
            # perzistencia cez reštart brány (sites.json): generácia aj potvrdenie prežijú
            gw2 = _ngw(tmp, clock)
            assert gw2.states.generation("nike") == 2
            r = gw2.claim_nike_generation(1, CLAIM2)
            assert r["ok"] and r["generation"] == 2 and r["advanced"] is False, r
            # receipt sa nikdy neukazuje cez status
            blob = json.dumps(gw2.status())
            assert CLAIM1 not in blob and CLAIM2 not in blob, "claim UUID nesmie uniknúť do /api/status"
            # vypnutá stránka: žiadne vzkriesenie cez CAS
            assert gw.states.set("nike", mod.DISABLED, "vypnuté operátorom", "operator")
            assert gw.states.generation("nike") == 2, "disable generáciu nemení"
            r = gw.claim_nike_generation(2, CLAIM3)
            assert not r["ok"] and r["error"] == "not_enabled" and r["generation"] == 2, r
            assert gw.states.generation("nike") == 2
            # denied stránka: tiež nie
            assert gw.states.set("nike", "denied", "403", "automat")
            r = gw.claim_nike_generation(2, CLAIM3)
            assert not r["ok"] and r["error"] == "not_enabled", r
            assert gw.states.generation("nike") == 2
            # po re-enable operátora generácia rastie sama; staré previous už nikdy neprejde
            assert gw.states.set("nike", mod.ENABLED, None, "operator")
            assert gw.states.generation("nike") == 3
            r = gw.claim_nike_generation(2, CLAIM3)
            assert not r["ok"] and r["generation"] == 3, r
            r = gw.claim_nike_generation(3, CLAIM3)
            assert r["ok"] and r["generation"] == 4, r
        finally:
            locks.release_all()


def test_nike_generation_cas_http() -> None:
    """HTTP binding POST /api/ingest-nike-generation: auth, tvar tela, 200 ok / 409 konflikt."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _ngw(tmp, clock)
        try:
            srv = make_server(gw, "127.0.0.1", 0, ingest_token="ing", odds_token="odds")
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            hdr = {"X-Ingest-Token": "ing", "X-Surebet-Automat": "prematch"}

            def claim(body, headers=hdr):
                return requests.post(base + "/api/ingest-nike-generation", json=body, headers=headers, timeout=3.0)

            try:
                r = claim({"previous": 0, "claim": CLAIM1}, headers={"X-Ingest-Token": "zly"})
                assert r.status_code == 403, r.text
                for bad in ({"claim": CLAIM1}, {"previous": 0}, {"previous": "0", "claim": CLAIM1},
                            {"previous": -1, "claim": CLAIM1}, {"previous": True, "claim": CLAIM1},
                            {"previous": 0, "claim": "nie-uuid"}, {"previous": 0, "claim": 5}):
                    r = claim(bad)
                    assert r.status_code == 400, (bad, r.status_code, r.text)
                assert gw.states.generation("nike") == 0, "neplatné požiadavky nesmú pohnúť generáciou"
                r = claim({"previous": 0, "claim": CLAIM1})
                assert r.status_code == 200 and r.json() == {"generation": 1, "advanced": True, "ok": True}, r.text
                # zopakovaná (sieťovo stratená) odpoveď: identický replay je ok
                r = claim({"previous": 0, "claim": CLAIM1})
                assert r.status_code == 200 and r.json()["generation"] == 1 and r.json()["advanced"] is False, r.text
                # iný nárokovateľ s rovnakým previous: 409 a generácia sa nehýbe
                r = claim({"previous": 0, "claim": CLAIM2})
                assert r.status_code == 409 and r.json()["generation"] == 1 and r.json()["advanced"] is False, r.text
                blob = r.text
                assert CLAIM1 not in blob and CLAIM2 not in blob, "409 nesmie prezradiť claim UUID"
                # integrálny float previous sa toleruje ako v ingest fencingu
                r = claim({"previous": 1.0, "claim": CLAIM2})
                assert r.status_code == 200 and r.json()["generation"] == 2, r.text
            finally:
                srv.shutdown()
                srv.server_close()
        finally:
            locks.release_all()


def test_nike_marker_fencing_and_denial_fail_closed() -> None:
    """Striktný fencing markerov pre Niké: položka bez udeleného grantu (nevyžiadaná generácia) ani
    so stale/missing generáciou nemá žiadny vedľajší efekt (kontakt, collector_state, traffic,
    accepted) – vrátane __surebet_blocked, ktorý sa potvrdzuje a zasekáva len v grante aktuálnej
    epizódy (fail closed). Ostatné stránky sa správajú legacy."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _ngw(tmp, clock)
        try:
            before = gw.status()["sites"]["nike"]["contact_at"]
            # nevyžiadaná generácia 0 (počiatočná, žiadny producent): číselná zhoda nestačí
            r = gw.ingest([_nike_state({"nike_lifecycle": "ingesting"}, clock.t, generation=0)], "prematch")
            assert r["rejected"].get("stale_generation") == 1 and r["accepted"] == 0, r
            st = gw.status()["sites"]["nike"]
            assert st["contact_at"] == before and st["collector_state"] is None, st
            # CAS 0 -> 1: epizóda má grant; state bez generácie je fenced
            assert gw.claim_nike_generation(0, CLAIM1)["generation"] == 1
            row = _nike_state({"nike_lifecycle": "ingesting"}, clock.t, generation=1)
            del row["generation"]
            r = gw.ingest([row], "prematch")
            assert r["rejected"].get("stale_generation") == 1, r
            assert gw.status()["sites"]["nike"]["collector_state"] is None
            # state so zlou generáciou: fenced, zdravotný marker sa nedotkne ničoho
            r = gw.ingest([_nike_state({"nike_lifecycle": "paused"}, clock.t, generation=7)], "prematch")
            assert r["rejected"].get("stale_generation") == 1, r
            assert gw.status()["sites"]["nike"]["collector_state"] is None
            # správny grant prejde a kontakt aj stav sa uložia
            r = gw.ingest([_nike_state({"nike_lifecycle": "ingesting"}, clock.t, generation=1)], "prematch")
            assert r["accepted"] == 1, r
            st = gw.status()["sites"]["nike"]
            assert st["contact_at"] == clock.t and st["collector_state"]["nike_lifecycle"] == "ingesting", st
            # traffic so zlou generáciou sa neuloží, so správnou áno
            traf = {"url": "https://nike.sk/__surebet_traffic", "body": None, "data": {"bytes": 5},
                    "captured_at": clock.t, "generation": 7}
            assert gw.ingest([traf], "prematch")["rejected"].get("stale_generation") == 1
            assert gw.status()["sites"]["nike"]["traffic"] == {}
            traf["generation"] = 1
            assert gw.ingest([traf], "prematch")["accepted"] == 1
            assert gw.status()["sites"]["nike"]["traffic"], "traffic so správnou generáciou sa ukladá"
            # denied hlásenie so STAROU/cudzou generáciou: zamietnuté bez akejkoľvek stopy – nepotvrdzuje sa,
            # nezasekáva stránku (dôkaz mŕtvej epizódy), nedotýka sa kontaktu ani grantu
            blocked = {"url": "https://nike.sk/__surebet_blocked", "body": None,
                       "data": {"status": "403"}, "captured_at": clock.t, "generation": 99}
            r = gw.ingest([blocked], "prematch")
            assert r["accepted"] == 0 and r["rejected"].get("stale_generation") == 1, r
            assert gw.states.get("nike")["state"] == "enabled", "stale deny nesmie zaseknúť živú epizódu"
            assert gw.status()["sites"]["nike"]["contact_at"] == clock.t, "stale deny nie je kontakt"
            assert gw.states.generation("nike") == 1, "stale deny nesmie zmeniť grant"
            del blocked["generation"]
            r = gw.ingest([blocked], "prematch")
            assert r["accepted"] == 0 and r["rejected"].get("stale_generation") == 1, r
            assert gw.states.get("nike")["state"] == "enabled", "deny bez generácie sa nepotvrdzuje"
            # denied hlásenie v grante AKTUÁLNEJ epizódy: reálne obmedzenie sa zasekne fail closed
            blocked["generation"] = 1
            r = gw.ingest([blocked], "prematch")
            assert r["accepted"] == 1, r
            assert gw.states.get("nike")["state"] == "denied", "403 v grante epizódy musí zastaviť stránku"
            # a deny marker nesmie nikdy prejsť ako kurzy: žiadne kurzové dáta z neho
            views = list(gw.store.sources("Niké", clock.t))
            assert not views or not any(v.fixtures for v in views)
        finally:
            locks.release_all()
    # ostatné stránky: markery bez generácie fungujú legacy (žiadna zmena správania)
    with tempfile.TemporaryDirectory() as tmp:
        gw = _vgw(tmp, clock)
        try:
            row = {"url": "https://fake.example/__surebet_state", "body": None,
                   "data": {"lifecycle": {"site": "fakebook", "phase": "running", "generation": 0, "at": clock.t}},
                   "captured_at": clock.t}
            assert gw.ingest([row], "prematch")["accepted"] == 1
            assert gw.status()["sites"]["fakebook"]["collector_state"] is not None
        finally:
            locks.release_all()


def test_nike_unclaimed_generation_is_rejected() -> None:
    """Generácia bez udeleného grantu nie je platná: počiatočná 0 ani bump z re-enable pred prvým
    CAS nedovoľuje žiadnu návštevu; grant inej stránky sa neprenáša. Po CAS epizóda zbiera."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _ngw(tmp, clock)
        try:
            # počiatočná generácia 0: capture aj pri číselnej zhode zamietnutý (žiadny grant)
            r = gw.ingest([_nike_item("e0", at=clock.t, generation=0)], "prematch")
            assert r["rejected"].get("stale_generation") == 1 and r["accepted"] == 0, r
            gw.pump()
            assert not list(gw.store.sources("Niké", clock.t)), "bez grantu sa nič neuloží"
            # disable+enable operátorom: generácia skočí 0 -> 1 bez udelenia epizódy
            assert gw.states.set("nike", mod.DISABLED, "test", "operator")
            assert gw.states.set("nike", mod.ENABLED, None, "operator")
            assert gw.states.generation("nike") == 1
            r = gw.ingest([_nike_item("e0", at=clock.t, generation=1)], "prematch")
            assert r["rejected"].get("stale_generation") == 1, \
                "bump z re-enable bez CAS grantu nesmie prijímať návštevy"
            # CAS previous=1 udelí grant generácie 2: odvtedy generácia 2 zbiera
            assert gw.claim_nike_generation(1, CLAIM1)["generation"] == 2
            r = gw.ingest([_nike_item("e1", at=clock.t, generation=2)], "prematch")
            assert r["accepted"] == 1, r
            # grant generácie 1 (medzibump) ostáva neplatný aj po udelení 2
            r = gw.ingest([_nike_item("e0", at=clock.t, generation=1)], "prematch")
            assert r["rejected"].get("stale_generation") == 1, r
        finally:
            locks.release_all()
    # ostatné stránky: markery bez generácie fungujú legacy (žiadna zmena správania)
    with tempfile.TemporaryDirectory() as tmp:
        gw = _vgw(tmp, clock)
        try:
            row = {"url": "https://fake.example/__surebet_state", "body": None,
                   "data": {"lifecycle": {"site": "fakebook", "phase": "running", "generation": 0, "at": clock.t}},
                   "captured_at": clock.t}
            assert gw.ingest([row], "prematch")["accepted"] == 1
            assert gw.status()["sites"]["fakebook"]["collector_state"] is not None
        finally:
            locks.release_all()


def test_nike_late_arrivals_after_rotation() -> None:
    """Oneskorené príchody z mŕtvej epizódy po CAS rotácii: capture, aj oneskorený state/traffic
    sú stale_generation bez akejkoľvek stopy; nová epizóda s generáciou +1 prechádza.
    Rotácia zahodí export (drop_source) – pre-rotation kurzy sa nikdy neoživia."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _ngw(tmp, clock)
        try:
            # epizóda 1 po CAS: zber beží
            assert gw.claim_nike_generation(0, CLAIM1)["ok"]
            r = gw.ingest([_nike_item("e1", at=clock.t, generation=1)], "prematch")
            assert r["accepted"] == 1, r
            gw.pump()
            views = list(gw.store.sources("Niké", clock.t))
            assert any(f.id == "e1" for v in views for f in v.fixtures), "epizóda 1 zbiera"
            # strata karty -> nová epizóda: CAS 1 -> 2
            assert gw.claim_nike_generation(1, CLAIM2)["generation"] == 2
            gw.pump()
            views = list(gw.store.sources("Niké", clock.t))
            assert not any(f.id == "e1" for v in views for f in v.fixtures), \
                "rotácia zahodí pre-rotation export (žiadne vzkriesenie starých cien)"
            # oneskorený capture z epizódy 1: zamietnutý, žiadny kontakt ani dáta
            r = gw.ingest([_nike_item("e1", at=clock.t, generation=1)], "prematch")
            assert r["rejected"].get("stale_generation") == 1, r
            # oneskorený state z epizódy 1: zamietnutý, collector_state ostane prázdny
            r = gw.ingest([_nike_state({"nike_lifecycle": "lost"}, clock.t, generation=1)], "prematch")
            assert r["rejected"].get("stale_generation") == 1, r
            assert gw.status()["sites"]["nike"]["collector_state"] is None
            # nová epizóda prijíma generáciu 2 (aj ako integrálny float)
            r = gw.ingest([_nike_item("e2", at=clock.t, generation=2.0)], "prematch")
            assert r["accepted"] == 1, r
            r = gw.ingest([_nike_state({"nike_lifecycle": "ingesting"}, clock.t, generation=2)], "prematch")
            assert r["accepted"] == 1, r
            gw.pump()
            views = list(gw.store.sources("Niké", clock.t))
            assert any(f.id == "e2" for v in views for f in v.fixtures)
        finally:
            locks.release_all()


def test_nike_lifecycle_health_and_staleness() -> None:
    """paused/recovering/reconnecting/lost z autentifikovaného stavu = export nepoužiteľný
    (bez zmeny potvrdení cien); ingesting bez čerstvého potvrdeného trhu tiež – ani heartbeat
    ani katalógový kontakt nemôže držať zdroj „zdravý“, keď nič čerstvé neostáva."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _ngw(tmp, clock)
        try:
            assert gw.claim_nike_generation(0, CLAIM1)["ok"]
            r = gw.ingest([_nike_item("e1", at=clock.t, generation=1)], "prematch")
            assert r["accepted"] == 1
            assert gw.ingest([_nike_state({"nike_lifecycle": "ingesting"}, clock.t, generation=1)], "prematch")["accepted"] == 1
            gw.pump()
            (v,) = gw.store.sources("Niké", clock.t)
            assert v.usable, (v.state, v.reasons)
            # paused: export zdravotne nepoužiteľný aj pri neexpirovaných cenách
            assert gw.ingest([_nike_state({"nike_lifecycle": "paused"}, clock.t, generation=1)], "prematch")["accepted"] == 1
            gw.pump()
            (v,) = gw.store.sources("Niké", clock.t)
            assert not v.usable and v.state == "paused", (v.state, v.reasons)
            # potvrdenie cien sa nemení: trh má naďalej pôvodný čas
            fx = next(f for f in v.fixtures if f.id == "e1")
            assert fx.confirmed_at == clock.t
            # recovering/lost/reconnecting: rovnako nepoužiteľné
            for phase in ("recovering", "lost", "reconnecting"):
                assert gw.ingest([_nike_state({"nike_lifecycle": phase}, clock.t, generation=1)], "prematch")["accepted"] == 1
                gw.pump()
                (v,) = gw.store.sources("Niké", clock.t)
                assert not v.usable and v.state == phase, (phase, v.state)
            # späť na ingesting: zdravie sa obnoví (ceny sú ešte čerstvé)
            assert gw.ingest([_nike_state({"nike_lifecycle": "ingesting"}, clock.t, generation=1)], "prematch")["accepted"] == 1
            gw.pump()
            (v,) = gw.store.sources("Niké", clock.t)
            assert v.usable, (v.state, v.reasons)
            # stale stav zo starej generácie nesmie prebiť zdravie aktuálnej epizódy
            r = gw.ingest([_nike_state({"nike_lifecycle": "paused"}, clock.t, generation=9)], "prematch")
            assert r["rejected"].get("stale_generation") == 1
            gw.pump()
            (v,) = gw.store.sources("Niké", clock.t)
            assert v.usable, "stale hlásenie nesmie zmeniť zdravie"
            # ceny zostarnú (max_age 300 s): zdroj je nepoužiteľný aj napriek ingesting heartbeatom –
            # prázdna dávka ani kontakt katalógu nemôže držať zdroj použiteľný bez čerstvého trhu
            clock.t += 400.0
            for _ in range(3):
                assert gw.ingest([_nike_state({"nike_lifecycle": "ingesting"}, clock.t, generation=1)], "prematch")["accepted"] == 1
                gw.pump()
                (v,) = gw.store.sources("Niké", clock.t)
                assert not v.usable, f"heartbeat bez čerstvého trhu držal zdroj použiteľný: {v.state}"
            assert v.state == "stale", v.state
            # čerstvé potvrdenie trhu aktuálnej generácie zdroj ozdraví
            r = gw.ingest([_nike_item("e1", at=clock.t, generation=1)], "prematch")
            assert r["accepted"] == 1
            gw.pump()
            (v,) = gw.store.sources("Niké", clock.t)
            assert v.usable, (v.state, v.reasons)
        finally:
            locks.release_all()


def test_nike_real_confirmation_survives_watermark_shrink() -> None:
    from ..bookmakers.nike.tests import AT, _detail, load, page

    a, b = load()["details"][:2]
    clock = _Clock(AT)
    with tempfile.TemporaryDirectory() as tmp:
        gw = Gateway(["nike"], tmp, clock=clock, lock_dir="")
        assert gw.claim_nike_generation(0, CLAIM1)["ok"]

        def pump(*items):
            payload = [dict(item, generation=1) for item in items]
            assert gw.ingest(payload, "prematch")["accepted"] == len(items)
            gw.pump()
            return gw.store.sources("NikeSK")[0]

        initial = pump(_detail(a, AT))
        fx, = initial.fixtures
        ttl = fx.max_age
        assert initial.usable
        clock.t = AT + ttl - 20
        renewed = pump(_detail(a, clock.t))
        assert renewed.usable and renewed.counters["market_confirmed"] == len(fx.markets)
        clock.t += 5
        assert len(pump(page(b, at=clock.t, pid="1000", end="done"), _detail(b, clock.t)).fixtures) == 2
        clock.t = AT + ttl + 1
        empty = {"sportEvents": [], "bets": [], "hasMoreBets": False}
        remaining = pump(page(empty, at=clock.t, pid="2000", started=clock.t - 1, end="done"))
        bid = str(b["sportEvents"][0]["sportEventId"])
        statuses = {f.id: f.status for f in remaining.fixtures}
        assert statuses == {fx.id: "open", bid: "suspended"} and remaining.usable, remaining.reasons
        assert gw.sites["nike"].fresh_smax == AT + 2 * ttl - 20
        stale = pump(_detail(b, clock.t - 2))
        assert next(f for f in stale.fixtures if f.id == bid).status == "suspended"
        assert bid not in gw.sites["nike"].fresh_exp
        clock.t += 1
        reopened = pump(_detail(b, clock.t))
        assert next(f for f in reopened.fixtures if f.id == bid).status == "open"
        assert gw.sites["nike"].fresh_smax == clock.t + ttl

        clock.t = AT + 400
        recovered = pump(_detail(a, clock.t))
        assert recovered.usable and next(f for f in recovered.fixtures if f.id == fx.id).confirmed_at == clock.t
        assert gw.sites["nike"].fresh_smax == clock.t + ttl
        clock.t += ttl + 1
        silent = pump(_nike_state({"nike_lifecycle": "ingesting"}, clock.t))
        assert not silent.usable and silent.state == "stale"


def test_nike_last_accepted_capture_timestamp() -> None:
    """Produkčná observabilita: status nesie čas capture poslednej prijatej položky Niké
    (odozva capture->brána vrátane fronty uploadu); je to len telemetria, nie zdravie."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _ngw(tmp, clock)
        try:
            assert gw.claim_nike_generation(0, CLAIM1)["ok"]
            cap = clock.t - 12.5
            r = gw.ingest([_nike_item("e1", at=cap, generation=1)], "prematch")
            assert r["accepted"] == 1
            st = gw.status()["sites"]["nike"]
            assert st.get("last_accepted_capture_at") == cap, st.get("last_accepted_capture_at")
            # stale položka ho nesmie pohnúť
            assert gw.ingest([_nike_item("e1", at=clock.t, generation=0)], "prematch")["rejected"].get("stale_generation") == 1
            assert gw.status()["sites"]["nike"]["last_accepted_capture_at"] == cap
        finally:
            locks.release_all()


def test_nike_watermark_maintained_during_pause() -> None:
    """Watermark sa udržiava za KAŽDÚ dávku aj počas pauzy: trhy uzavreté/vymiznuté počas pauzy
    po resume žiadne zdravie nepotvrdzujú – žiadny obnovený stale watermark. Marker samotný
    zostáva nepoužiteľný a fixture-only heartbeat so starými pečiatkami zostáva stale."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _ngw(tmp, clock)
        try:
            assert gw.claim_nike_generation(0, CLAIM1)["ok"]
            r = gw.ingest([_nike_item("e1", at=clock.t, generation=1)], "prematch")
            assert r["accepted"] == 1
            gw.pump()
            (v,) = gw.store.sources("Niké", clock.t)
            assert v.usable, (v.state, v.reasons)
            # pauza: trh počas nej zanikne z ponuky (žiadne ponúkané výsledky); watermark to musí
            # zaznamenať hneď, nie až po resume
            assert gw.ingest([_nike_state({"nike_lifecycle": "paused"}, clock.t, generation=1)], "prematch")["accepted"] == 1
            r = gw.ingest([_nike_item("e1", at=clock.t, generation=1, markets={"1x2": {}})], "prematch")
            assert r["accepted"] == 1
            gw.pump()
            # resume: dôkaz z pauzy je stratený – export zostáva nepoužiteľný aj po návrate ingesting
            assert gw.ingest([_nike_state({"nike_lifecycle": "ingesting"}, clock.t, generation=1)], "prematch")["accepted"] == 1
            gw.pump()
            (v,) = gw.store.sources("Niké", clock.t)
            assert not v.usable and v.state == "stale", (v.state, v.reasons)
            # len samotný marker žiadne čerstvé trhy nepridá
            assert gw.ingest([_nike_state({"nike_lifecycle": "ingesting"}, clock.t, generation=1)], "prematch")["accepted"] == 1
            gw.pump()
            (v,) = gw.store.sources("Niké", clock.t)
            assert not v.usable, v.state
            # fixture-only heartbeat (nová cena) so starými pečiatkami trhov: pečiatka trhu rozhoduje,
            # čas doručenia/capture žiadne zdravie nepredlžuje
            stamped = clock.t - 500.0          # max_age 300 -> už dávno po expirácii
            r = gw.ingest([_nike_item("e1", at=clock.t, generation=1, stamp=stamped)], "prematch")
            assert r["accepted"] == 1
            gw.pump()
            (v,) = gw.store.sources("Niké", clock.t)
            assert not v.usable and v.state == "stale", (v.state, v.reasons)
            # čerstvá pečiatka trhu zdroj ozdraví
            r = gw.ingest([_nike_item("e1", at=clock.t, generation=1, stamp=clock.t)], "prematch")
            assert r["accepted"] == 1
            gw.pump()
            (v,) = gw.store.sources("Niké", clock.t)
            assert v.usable, (v.state, v.reasons)
        finally:
            locks.release_all()


def test_nike_cas_volatile_denial_and_aba_corruption() -> None:
    """CAS nikdy nepotvrdí živú epizódu nepovolenej stránky: neuložené odmietnutie blokuje aj
    replay vlastníka. Rozbitá generácia pri existujúcom grante zlyhá fail-closed ('inconsistent')
    – nikdy sa nevydá generácia odznova (ABA kolízia s pôvodnou epizódou); cudzie neznáme polia
    grantov sa zapisujú späť nezmenené."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _ngw(tmp, clock)
        try:
            assert gw.claim_nike_generation(0, CLAIM1) == {
                "ok": True, "generation": 1, "advanced": True, "error": None}
            # vypnutie operátorom: replay vlastníka NESMIE potvrdiť živý grant (žiadne vzkriesenie)
            assert gw.states.set("nike", "disabled", "vypnuté", "operator", allowed_from=(mod.ENABLED, mod.DISABLED))
            r = gw.claim_nike_generation(0, CLAIM1)
            assert not r["ok"] and r["error"] == "not_enabled", r
            # neuložené (volatile) odmietnutie: súbor je corrupt, deny platí len v pamäti – rovnako blokuje
            gw.states.set("nike", "enabled", None, "operator", allowed_from=(mod.ENABLED, mod.DISABLED))
            assert gw.states.generation("nike") == 2, "re-enable bump zdvihol generáciu"
            path = Path(tmp) / "sites.json"
            r = gw.claim_nike_generation(2, CLAIM2)          # epizóda generácie 3 (vlastník CLAIM2)
            assert r["ok"] and r["advanced"] and r["generation"] == 3, r
            blob = json.loads(path.read_text())
            blob.setdefault("sites", {}).setdefault("tipsport", {"state": "disabled"})["foreign"] = {"keep": True}
            # cudzí záznam inej stránky vrátane neznámych polí: zápis nike CAS ho nesmie normalizovať
            blob.setdefault("claims", {}).setdefault("tipsport", {"generation": 7, "claim": "x"})["opaque"] = {"future": 1}
            # neznáme pole cudzieho grantu: zápis nike CAS ho nesmie normalizovať ani zahodiť
            path.write_text(json.dumps(blob))
            gw.states.reload(strict=True)
            path.write_text(json.dumps(json.loads(path.read_text()))[:40] + "...")  # syntakticky rozbitý súbor:
            # strict reload odmietne -> deny sa nedá uložiť a drží len pamäť
            r = gw.ingest([{**_nike_item("e1", at=clock.t, generation=3),
                            "url": "https://nike.sk/__surebet_blocked", "data": {"status": "403"}}], "prematch")
            assert r["rejected"].get("denial_not_persisted") == 1, r   # corrupt súbor -> deny drží len pamäť
            assert gw.states.get("nike")["state"] == "denied"
            # corrupt súbor: CAS ani nevie čítať granty -> fail closed úplne
            r = gw.claim_nike_generation(2, CLAIM2)
            assert not r["ok"] and r["error"] == "state_store_error", r
            # obnov súbor: deny žije len v pamäti (v súbore nie je) – CAS ho musí rešpektovať:
            # ani replay vlastníka, ani nová epizóda sa nevzkriesi
            path.write_text(json.dumps(blob))
            r = gw.claim_nike_generation(2, CLAIM2)                     # replay vlastníka počas deny: zamietnuté
            assert not r["ok"] and r["error"] == "not_enabled", r
            r = gw.claim_nike_generation(3, CLAIM3)                     # ani nová epizóda: denial sa nevzkriesi
            assert not r["ok"] and r["error"] == "not_enabled", "neuložené denial musí zastaviť CAS"
            # resume zmaže aj pamäťový hold: súbor deny nikdy nezaznamenal (žiadny prechod, žiadny
            # bump) a replay vlastníka opäť platí – epizóda pokračuje tam, kde bola
            assert gw.states.set("nike", "enabled", None, "operator")    # resume: z ľubovoľného stavu
            assert gw.states.generation("nike") == 3
            r = gw.claim_nike_generation(2, CLAIM2)
            assert r["ok"] and not r["advanced"] and r["generation"] == 3, "replay vlastníka po resume platí"
            r = gw.claim_nike_generation(3, CLAIM3)
            assert r["ok"] and r["advanced"] and r["generation"] == 4, r
            blob2 = json.loads(path.read_text())
            assert blob2["sites"]["tipsport"]["foreign"] == {"keep": True}, "cudzie položky sa zahodili"
            # ABA: receipt existuje, ale generations.nike chýba/je rozbitá -> inconsistent, nie nové 1
            bad = json.loads(path.read_text())
            del bad["generations"]["nike"]
            path.write_text(json.dumps(bad))
            gw.states.reload(strict=True)
            r = gw.claim_nike_generation(3, CLAIM3)
            assert not r["ok"] and r["error"] == "inconsistent", r
            r = gw.claim_nike_generation(0, CLAIM1)
            assert not r["ok"] and r["error"] == "inconsistent", "rozbitá generácia nesmie re-issue grant odznova"
            bad2 = json.loads(path.read_text())
            assert "nike" not in bad2["generations"], "fail-closed nič nezapisuje"
            # rozbitá (neint) generácia pri existujúcom grante – rovnako fail closed
            bad["generations"]["nike"] = "štyri"
            path.write_text(json.dumps(bad))
            gw.states.reload(strict=True)
            r = gw.claim_nike_generation(3, CLAIM3)
            assert not r["ok"] and r["error"] == "inconsistent", r
            broken = {**bad, "claims": {**bad["claims"], "nike": None}}
            path.write_text(json.dumps(broken))
            r = gw.claim_nike_generation(0, CLAIM1)
            assert not r["ok"] and r["error"] == "inconsistent", r
            # oprava: konzistentný súbor (generácia pokrýva grant) -> CAS opäť funguje a postúpi ďalej
            bad["generations"]["nike"] = 4
            path.write_text(json.dumps(bad))
            gw.states.reload(strict=True)
            r = gw.claim_nike_generation(3, CLAIM3)
            assert r["ok"] and not r["advanced"] and r["generation"] == 4, "replay vlastníka sa potvrdzuje"
            r = gw.claim_nike_generation(4, CLAIM1)
            assert r["ok"] and r["advanced"] and r["generation"] == 5, r
            blob3 = json.loads(path.read_text())
            assert blob3["claims"]["tipsport"]["opaque"] == {"future": 1}, "cudzie polia grantu sa zahodili"
            assert blob3["claims"]["nike"] == {"generation": 5, "claim": CLAIM1}, blob3["claims"]["nike"]
        finally:
            locks.release_all()


def test_nike_via_rejected_and_centrally_disabled_cas() -> None:
    """Niké nemá pomocný kanál: položka s via sa vždy odmietne (aux iných stránk beze zmeny).
    Centrálne vypnutá Niké (bookmakers.json) nie je v bráne vôbec – CAS končí unknown_site/404."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _ngw(tmp, clock)
        try:
            assert gw.claim_nike_generation(0, CLAIM1)["generation"] == 1
            # data aj marker s via: striktná stránka ich nesmie nasmerovať na cudzí kanál
            r = gw.ingest([_nike_item("e1", at=clock.t, generation=1, via="chance")], "prematch")
            assert r["rejected"].get("unknown_via") == 1 and r["accepted"] == 0, r
            row = _nike_state({"nike_lifecycle": "ingesting"}, clock.t, generation=1, via="chance")
            r = gw.ingest([row], "prematch")
            assert r["rejected"].get("unknown_via") == 1 and r["accepted"] == 0, r
            assert gw.status()["sites"]["nike"]["collector_state"] is None
            blocked = {"url": "https://nike.sk/__surebet_blocked", "body": None, "data": {"status": "403"},
                       "captured_at": clock.t, "generation": 1, "via": "chance"}
            r = gw.ingest([blocked], "prematch")
            assert r["rejected"].get("unknown_via") == 1, r
            assert gw.states.get("nike")["state"] == "enabled", "via deny sa nesmie zaseknúť"
        finally:
            locks.release_all()
    # centrálne vypnutie: Niké v bráne nie je, CAS odpovedá unknown_site (HTTP 404)
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "bookmakers.json"
        cfg.write_text(json.dumps({
            "schema": "surebet-bookmakers-config/1",
            "bookmakers": {"nike": {"enabled": False}},
        }))
        with patch.dict(os.environ, {"SUREBET_BOOKMAKERS_CONFIG": str(cfg)}):
            gw = Gateway(["nike"], tmp, clock=clock, lock_dir="")
        try:
            assert "nike" not in gw.sites
            out = gw.claim_nike_generation(0, CLAIM1)
            assert not out["ok"] and out["error"] == "unknown_site", out
            srv = make_server(gw, "127.0.0.1", 0, ingest_token="ing", odds_token="odds")
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                r = requests.post(f"http://127.0.0.1:{srv.server_address[1]}/api/ingest-nike-generation",
                                  json={"previous": 0, "claim": CLAIM1},
                                  headers={"X-Ingest-Token": "ing"}, timeout=3.0)
                assert r.status_code == 404, r.text
            finally:
                srv.shutdown()
                srv.server_close()
        finally:
            locks.release_all()


def test_nike_verify_result_fencing() -> None:
    """Revalidačný lístok Niké nesmie skonzumovať stale producent: riadok fronty nesie generáciu
    dispatchu a ACK sa prijme len so zhodným, aktuálne udeleným grantom; inak 409 a lístok čaká."""
    from ..ingestion.refresh import RefreshRequest, STATUS_REFRESHED
    clock = _Clock(time.time())
    with tempfile.TemporaryDirectory() as tmp:
        gw = _ngw(tmp, clock)
        try:
            assert gw.claim_nike_generation(0, CLAIM1)["generation"] == 1
            srv = make_server(gw, "127.0.0.1", 0, ingest_token="ing", odds_token="odds")
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            hdr = {"X-Ingest-Token": "ing", "X-Surebet-Automat": "prematch"}
            try:
                gw.pump()
                out: list = []

                def _call():
                    resp = requests.post(f"{base}/odds/v1/refresh",
                                         json=RefreshRequest("Niké", "e1", deadline_ms=4000,
                                                             force_fresh=True).to_json(),
                                         headers={"X-Odds-Token": "odds"}, timeout=6.0)
                    out.append(resp.json())

                t = threading.Thread(target=_call, daemon=True)
                t.start()
                rid = row_gen = None
                end = time.monotonic() + 3.0
                while time.monotonic() < end:
                    ver = requests.get(f"{base}/api/ingest-verify", headers=hdr, timeout=3.0).json()
                    rows = [r for r in ver["items"] if r["fixture_id"] == "e1"]
                    if rows:
                        rid, row_gen = rows[0]["request_id"], rows[0].get("generation")
                        break
                    time.sleep(0.02)
                assert rid, "čakajúci riadok sa neobjavil"
                assert row_gen == 1, "riadok fronty Niké musí niesť generáciu dispatchu"

                def result(payload):
                    return requests.post(f"{base}/api/ingest-verify-result", json=payload,
                                         headers=hdr, timeout=3.0)

                # ACK bez generácie: ne-2xx, lístok zostáva čakať
                r = result({"request_id": rid, "ok": True})
                assert r.status_code == 409 and not r.json().get("ok"), r.text
                assert rid in gw._pending_verifies, "beztagový ACK nesmie skonzumovať lístok"
                # ACK so zlou generáciou: rovnako
                r = result({"request_id": rid, "ok": True, "generation": 7})
                assert r.status_code == 409, r.text
                assert rid in gw._pending_verifies
                # ACK so starou generáciou 0 (pred grantom): rovnako
                r = result({"request_id": rid, "ok": True, "generation": 0})
                assert r.status_code == 409, r.text
                assert rid in gw._pending_verifies
                # správny grant: lístok sa skonzumuje (ACK je prijatý)
                r = result({"request_id": rid, "ok": False, "error": "x", "generation": 1})
                assert r.status_code == 200 and r.json()["ok"] is True, r.text
                assert rid not in gw._pending_verifies
                t.join(timeout=6.0)
                assert out and out[0]["status"] != STATUS_REFRESHED
            finally:
                srv.shutdown()
                srv.server_close()
        finally:
            locks.release_all()


def test_concurrent_claim_and_reload_for_verify_no_generation_revert() -> None:
    """Regresia #2: súbežný _reload_for_verify() nesmie vrátiť späť generáciu z claim_nike_generation()."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _ngw(tmp, clock)
        try:
            assert gw.claim_nike_generation(0, CLAIM1)["generation"] == 1
            # Operátor mimo brány zapíše cudziu stránku -> sites.json má nový mtime, nike má stále gen=1
            mod.SiteStates(gw.states.path, clock).set("tipsport", "disabled", "op", "operator")
            read_entered = threading.Event()
            claim_waiting = threading.Event()
            orig_read_text = Path.read_text
            target_path = gw.states.path
            hooked = {"done": False}
            main_thread = threading.current_thread()
            real_control_lock = gw._control_lock

            class ObservedControlLock:
                contended = False

                def __enter__(self):
                    if threading.current_thread() is main_thread:
                        if real_control_lock.acquire(blocking=False):
                            real_control_lock.release()
                        else:
                            self.contended = True
                            claim_waiting.set()
                    return real_control_lock.__enter__()

                def __exit__(self, *exc):
                    return real_control_lock.__exit__(*exc)

            observed_lock = ObservedControlLock()
            gw._control_lock = observed_lock

            def delayed_read(self_path, *args, **kwargs):
                text = orig_read_text(self_path, *args, **kwargs)
                if self_path == target_path and threading.current_thread().name == "verify-racer" and not hooked["done"]:
                    hooked["done"] = True
                    read_entered.set()
                    assert claim_waiting.wait(5.0), "claim nečakal na control lock"
                return text

            err: list = []

            def run_reload():
                try:
                    gw._reload_for_verify()
                except BaseException as exc:
                    err.append(exc)

            with patch.object(Path, "read_text", delayed_read):
                th = threading.Thread(target=run_reload, name="verify-racer", daemon=True)
                th.start()
                assert read_entered.wait(2.0), "reload nezačal čítanie súboru"
                res = gw.claim_nike_generation(1, CLAIM2)
                assert observed_lock.contended, "_reload_for_verify nedržal _control_lock"
                th.join(timeout=3.0)
            assert not err, err
            assert res["ok"] and res["generation"] == 2, res
            assert gw.states.generation("nike") == 2, f"generácia bola vrátená späť: {gw.states.generation('nike')}"
            assert gw.states.claimed("nike"), "claim grantu bol stratený"
        finally:
            locks.release_all()


def test_nonstrict_marker_with_unknown_or_disabled_via_does_not_block_parent() -> None:
    """Regresia #3: marker s vypnutým alebo neznámym `via` sa odmietne ako `unknown_via`, nikdy nezablokuje rodiča."""
    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "bookmakers.json"
        cfg.write_text(json.dumps({
            "schema": "surebet-bookmakers-config/1",
            "bookmakers": {"tipsport": {"enabled": True}, "chance": {"enabled": False}},
        }))
        mod_tp = _fake_module("tipsport", ("tipsport.sk",))
        with patch.dict(os.environ, {"SUREBET_BOOKMAKERS_CONFIG": str(cfg)}):
            gw = Gateway(["tipsport"], tmp, clock=clock, lock_dir="", modules={"tipsport": mod_tp})
        try:
            assert "chance" not in gw.aux
            for url, data in (
                ("https://www.tipsport.sk/__surebet_blocked", {"status": "403"}),
                ("https://www.tipsport.sk/__surebet_state", {"rps": 0.5}),
                ("https://www.tipsport.sk/__surebet_traffic", {"rx": 100}),
            ):
                r = gw.ingest([{"url": url, "via": "chance", "data": data, "captured_at": clock.t}], "prematch")
                assert r["accepted"] == 0 and r["rejected"] == {"unknown_via": 1}, (url, r)
            assert gw.states.get("tipsport")["state"] == "enabled"
            assert gw.status()["sites"]["tipsport"]["collector_state"] is None
            assert gw.status()["sites"]["tipsport"]["traffic"] == {}
        finally:
            locks.release_all()


def test_nike_pump_ignores_rejected_fixtures_and_rejected_batches_in_freshness() -> None:
    """Regresia #4: odmietnutý zápas ani odmietnutá dávka nesmú ozdraviť Niké alebo vymazať platný watermark."""
    from ..ingestion.contract import SNAPSHOT, Batch

    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _ngw(tmp, clock)
        try:
            assert gw.claim_nike_generation(0, CLAIM1)["ok"]
            site = gw.sites["nike"]
            stale_fx = Fixture("f_stale", "A - B", "football", clock.t - 500.0, 300.0, (
                Market("1x2", "1X2", (Selection("1", "1", 2.0),), confirmed_at=clock.t - 500.0, max_age=300.0),
            ), sport="football", home="A", away="B", start=clock.t + 3600)
            bad_fx = Fixture("f_bad", "C - D", "football", 0.0, 300.0, (
                Market("1x2", "1X2", (Selection("1", "1", 2.0),), confirmed_at=clock.t, max_age=300.0),
            ), sport="football", home="C", away="D", start=clock.t + 3600)
            bad_snap = Batch("Niké", "prematch", "ep1", 1, SNAPSHOT, clock.t,
                             Health(True, "ok", (), 60.0), fixtures=(stale_fx, bad_fx))
            with patch.object(site.source, "collect", return_value=[bad_snap]):
                gw.pump()
            assert site.fresh_smax <= clock.t, f"odmietnutý zápas zdvihol fresh_smax: {site.fresh_smax}"
            assert "f_bad" not in site.fresh_exp and "f_bad" not in site.fresh_fixtures, site.fresh_fixtures
            (v,) = gw.store.sources("Niké", clock.t)
            assert not v.usable and v.state == "stale", (v.usable, v.state)

            # Chybný trh v inak platnom zápase (bad_markets ho vyradí) nesmie ozdraviť Niké
            bad_mkt_fx = Fixture("f_badm", "G - H", "football", clock.t - 500.0, 300.0, (
                Market("1x2", "1X2", (Selection("1", "1", 2.0),), confirmed_at=clock.t, max_age=-1.0),
            ), sport="football", home="G", away="H", start=clock.t + 3600)
            bad_mkt_snap = Batch("Niké", "prematch", "ep1b", 1, SNAPSHOT, clock.t,
                                 Health(True, "ok", (), 60.0), fixtures=(bad_mkt_fx,))
            with patch.object(site.source, "collect", return_value=[bad_mkt_snap]):
                gw.pump()
            assert site.fresh_smax == 0.0, f"odmietnutý trh zdvihol fresh_smax: {site.fresh_smax}"
            (v,) = gw.store.sources("Niké", clock.t)
            assert not v.usable and v.state == "stale", (v.usable, v.state)

            # Platný snapshot nastaví watermark; následná odmietnutá dávka (resync=True) ho nesmie zmazať.
            good_fx = Fixture("f_good", "E - F", "football", clock.t, 300.0, (
                Market("1x2", "1X2", (Selection("1", "1", 2.0),), confirmed_at=clock.t, max_age=300.0),
            ), sport="football", home="E", away="F", start=clock.t + 3600)
            good_snap = Batch("Niké", "prematch", "ep2", 1, SNAPSHOT, clock.t,
                              Health(True, "ok", (), 60.0), fixtures=(good_fx,))
            with patch.object(site.source, "collect", return_value=[good_snap]):
                gw.pump()
            saved_smax = site.fresh_smax
            assert saved_smax > clock.t
            invalid_snap = Batch("Niké", "prematch", "ep2", 2, SNAPSHOT, clock.t,
                                 Health(True, "ok", (), 60.0), after=1, fixtures=())
            with patch.object(site.source, "collect", return_value=[invalid_snap]), \
                 patch.object(site.source, "resync"):
                gw.pump()
            assert site.fresh_smax == saved_smax, "odmietnutý snapshot vymazal platný watermark"
            assert "f_good" in site.fresh_fixtures
        finally:
            locks.release_all()


def test_request_refresh_rejects_paused_unusable_and_silent_sources() -> None:
    """Regresia #5: request_refresh nesmie vrátiť fresh_enough ani refreshed pre paused/unusable/SILENT zdroj."""
    from ..ingestion.refresh import RefreshRequest, STATUS_SOURCE_UNAVAILABLE

    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _ngw(tmp, clock)
        try:
            assert gw.claim_nike_generation(0, CLAIM1)["ok"]
            assert gw.ingest([_nike_item("f1", at=clock.t, generation=1)], "prematch")["accepted"] == 1
            assert gw.ingest([_nike_state({"nike_lifecycle": "paused"}, clock.t, generation=1)], "prematch")["accepted"] == 1
            gw.pump()
            (v,) = gw.store.sources("Niké", clock.t)
            assert not v.usable and v.state == "paused"
            req = RefreshRequest("Niké", "f1", market_ids=("1x2",), max_confirmed_age_sec=15.0, deadline_ms=500)
            res = gw.request_refresh(req)
            assert res.status == STATUS_SOURCE_UNAVAILABLE, res
            assert res.source_state == "PAUSED", res

            # SILENT zdroj: žiadny kontakt > SILENT_SEC
            assert gw.ingest([_nike_state({"nike_lifecycle": "ingesting"}, clock.t, generation=1)], "prematch")["accepted"] == 1
            gw.pump()
            clock.t += SILENT_SEC + 10.0
            res_silent = gw.request_refresh(req)
            assert res_silent.status == STATUS_SOURCE_UNAVAILABLE, res_silent
            assert res_silent.source_state == "SILENT", res_silent
        finally:
            locks.release_all()


def test_compose_plan_cache_hit_skips_overlap_reload_and_preserves_at() -> None:
    """Regresia #9: cache hit nevolá overlap.reload() a zachová pôvodný timestamp `at`; cache miss zachytí `now` pod zámkom."""
    clock = _Clock()

    class _Overlap:
        def __init__(self):
            self.reloads = 0

        def reload(self):
            self.reloads += 1

        def active_snapshot(self, now):
            return None

        def book_entries(self, book, now):
            return []

    ov = _Overlap()
    with tempfile.TemporaryDirectory() as tmp:
        gw = _gw(tmp, clock, overlap=ov)
        try:
            p1 = gw.plan()
            assert p1["at"] == 1_800_000_000.0 and ov.reloads == 1, (p1["at"], ov.reloads)
            clock.t += 2.0
            p2 = gw.plan()
            assert ov.reloads == 1, f"overlap.reload() bežal na cache hite ({ov.reloads})"
            assert p2["at"] == 1_800_000_000.0, f"cache hit prepísal pôvodný at: {p2['at']}"

            # Kontencia pred _lock: `now` sa musí zobrať až po získaní _lock, nie pred ním
            clock.t += 10.0  # po expirácii cache
            waiting = threading.Event()
            out: list = []

            def run_plan():
                out.append(gw.plan())

            with gw._lock:
                th = threading.Thread(target=run_plan, daemon=True)
                th.start()
                # Počkaj kým vlákno dobehne až k pokusu o _lock (cez overlap.reload)
                end = time.monotonic() + 2.0
                while ov.reloads < 2 and time.monotonic() < end:
                    time.sleep(0.005)
                time.sleep(0.05)
                clock.t += 35.0
            th.join(timeout=3.0)
            assert out and out[0]["at"] == 1_800_000_047.0, out[0]["at"]
        finally:
            locks.release_all()


def test_stake_verify_generation_fencing_and_deadline_boundary_result() -> None:
    """Regresia #10: Stake verify vyžaduje generáciu grantu a request_refresh neprepíše dokončený výsledok na hrane termínu."""
    from ..bookmakers.stake.tests import AB, DETAIL_AT
    from ..ingestion.refresh import RefreshRequest, RefreshResult, STATUS_REFRESHED, STATUS_TIMEOUT

    with tempfile.TemporaryDirectory() as tmp:
        gw = Gateway(["stake"], tmp, clock=lambda: DETAIL_AT, lock_dir=tmp)
        try:
            assert gw.states.set("stake", mod.ENABLED, None, "operator")
            assert gw.claim_stake_generation(0, CLAIM1)["generation"] == 1
            out: list = []
            req = RefreshRequest("Stake", AB, deadline_ms=2000, force_fresh=True)
            th = threading.Thread(target=lambda: out.append(gw.request_refresh(req)), daemon=True)
            th.start()
            rows = _collector_cycle(gw, AB)
            assert len(rows) == 1 and rows[0].get("generation") == 1, rows
            rid = rows[0]["request_id"]
            assert gw.submit_verify_result(rid, ok_flag=True) == "stale_generation"
            assert rid in gw._pending_verifies
            assert gw.submit_verify_result(rid, ok_flag=True, generation=99) == "stale_generation"
            assert rid in gw._pending_verifies
            assert gw.submit_verify_result(rid, ok_flag=False, error="done", generation=1) is True
            th.join(timeout=3.0)
            assert out and out[0].status != STATUS_REFRESHED

            # Pozitívna cesta: zhodná generácia (1) po publikácii detailu úspešne dokončí refresh a vypopuje frontu
            out_ok: list = []
            req_ok = RefreshRequest("Stake", AB, deadline_ms=2000, force_fresh=True)
            th_ok = threading.Thread(target=lambda: out_ok.append(gw.request_refresh(req_ok)), daemon=True)
            th_ok.start()
            rows_ok = _collector_cycle(gw, AB)
            assert len(rows_ok) == 1 and rows_ok[0].get("generation") == 1, rows_ok
            rid_ok = rows_ok[0]["request_id"]
            assert gw.submit_verify_result(rid_ok, ok_flag=True, generation=1) is True
            assert rid_ok not in gw._pending_verifies
            th_ok.join(timeout=3.0)
            assert out_ok and out_ok[0].status != STATUS_TIMEOUT, out_ok

            # Hranica deadline v request_refresh: už dokončený STATUS_REFRESHED sa nesmie prepísať na STATUS_TIMEOUT
            completed = RefreshResult(
                request_id="req-done", candidate_id=None, bookmaker="Stake", fixture_id=AB,
                status=STATUS_REFRESHED, source_state="HEALTHY",
            )
            with patch.object(gw, "_refresh", side_effect=lambda r, b: (setattr(b, "end", time.monotonic() - 1.0), completed)[1]):
                res = gw.request_refresh(RefreshRequest("Stake", AB, deadline_ms=100))
            assert res.status == STATUS_REFRESHED and res.status != STATUS_TIMEOUT, res
        finally:
            locks.release_all()


def _budget_test_mods(*, self_locked: set[str] = ()) -> dict[str, Any]:
    specs = (
        ("synottip", ("sport.synottip.sk",), BookmakerInfo("synottip", "Synottip", "SY", "https://sport.synottip.sk/", True, False)),
        ("nike", ("www.nike.sk",), BookmakerInfo("nike", "NikeSK", "NK", "https://www.nike.sk/", True, False)),
        ("stake", ("stake.com",), BookmakerInfo("stake", "Stake", "ST", "https://stake.com/", True, False)),
        ("tipsport", ("www.tipsport.sk",), BookmakerInfo("tipsport", "TipsportSK", "TP", "https://www.tipsport.sk/", True, False)),
    )
    mods = {}
    for name, hosts, info in specs:
        m = _fake_module(name, hosts=hosts, info=info)
        if name in self_locked:
            base_cls = m.CaptureSource

            class _LockedSource(base_cls):
                def __init__(self, clock=time.time):
                    self._lock = threading.RLock()
                    super().__init__(clock)

                def accept(self, item):
                    with self._lock:
                        code = super().accept(item)
                        if code is None:
                            d = item["data"]
                            fid = str(d["id"])
                            at = item["captured_at"]
                            m = Market("1x2", "Zápas", (Selection("1", "A", d["price"]), Selection("2", "B", 2.0)),
                                       confirmed_at=at, max_age=300.0)
                            self.fx[fid] = Fixture(fid, "A - B", "football", at, 300.0, (m,),
                                                   sport="football", home="A", away="B", start=at + 3600)
                        return code

                def collect(self):
                    with self._lock:
                        return super().collect()

                def plan(self, now, peers):
                    with self._lock:
                        return super().plan(now, peers)

                def status(self):
                    with self._lock:
                        return super().status()

            m.CaptureSource = _LockedSource
        mods[name] = m
    return mods


def test_per_site_lock_isolation_ingest_pump_plan_status() -> None:
    """Pomalý SYNOTtip accept() drží iba synottip.lock; Niké/Stake/Tipsport ingest, pump, plan aj status bežia bez blokácie."""
    clock = _Clock()
    mods = _budget_test_mods(self_locked={"nike", "stake", "tipsport", "synottip"})
    entered, release = threading.Event(), threading.Event()
    orig_syn_accept = mods["synottip"].CaptureSource.accept

    def slow_syn_accept(self, item):
        if item.get("data", {}).get("slow"):
            entered.set()
            release.wait(10)
        return orig_syn_accept(self, item)

    mods["synottip"].CaptureSource.accept = slow_syn_accept
    with tempfile.TemporaryDirectory() as tmp:
        gw = Gateway(["synottip", "nike", "stake", "tipsport"], tmp, clock=clock, lock_dir="", modules=mods)
        # Predohrejeme cache plánu pre všetky 4 stávkovky.
        assert gw.ingest([
            _item("s0", at=clock.t, host="sport.synottip.sk"),
            _item("n0", at=clock.t, host="www.nike.sk"),
            _item("st0", at=clock.t, host="stake.com"),
            _item("t0", at=clock.t, host="www.tipsport.sk"),
        ])["accepted"] == 4
        gw.pump()
        p0 = gw.plan()
        assert p0["wanted"]["synottip"] == ["s0"] and p0["wanted"]["nike"] == ["n0"]

        clock.t += 2.0
        syn_thread = threading.Thread(
            target=lambda: gw.ingest([_item("s_slow", at=clock.t, host="sport.synottip.sk", data={"id": "s_slow", "price": 2.1, "slow": True})]),
            daemon=True,
        )
        syn_thread.start()
        try:
            assert entered.wait(5), "SYNOTtip accept sa nespustil"
            # Kým SYNOTtip drží synottip.lock, ostatné stávkovky musia okamžite prijímať, pumpovať aj plánovať.
            assert gw.ingest([_item("n1", at=clock.t, host="www.nike.sk")])["accepted"] == 1
            assert gw.ingest([_item("st1", at=clock.t, host="stake.com")])["accepted"] == 1
            assert gw.ingest([_item("t1", at=clock.t, host="www.tipsport.sk")])["accepted"] == 1
            gw.pump("nike")
            gw.pump("stake")
            gw.pump("tipsport")
            assert gw.store.fixture("NikeSK", "prematch", "n1", clock.t) is not None
            assert gw.store.fixture("Stake", "prematch", "st1", clock.t) is not None
            assert gw.store.fixture("TipsportSK", "prematch", "t1", clock.t) is not None

            clock.t += 2.0
            # Cielený plán jednej stávkovky aj kombinovaný plán (skip_busy s cache synottipu) nesmú čakať na synottip.lock.
            p_nike = gw.plan(site_filter="nike")
            assert p_nike["wanted"] == {"nike": ["n0", "n1"]}, p_nike
            p_all = gw.plan()
            assert p_all["wanted"]["nike"] == ["n0", "n1"]
            assert p_all["wanted"]["stake"] == ["st0", "st1"]
            assert p_all["wanted"]["tipsport"] == ["t0", "t1"]
            assert p_all["wanted"]["synottip"] == ["s0"], "zaneprázdnený SYNOTtip použil cached fragment bez blokácie"
        finally:
            release.set()
            syn_thread.join(5)
        clock.t += 2.0
        assert gw.plan()["wanted"]["synottip"] == ["s0", "s_slow"]


def test_per_site_plan_cache_isolation_and_site_filter_http() -> None:
    """Ingest ani boost na jednej stávkovke nevyvolá source.plan() ostatných; GET /api/ingest-wanted?site=x vráti iba x."""
    from collections import Counter

    clock = _Clock()
    mods = _budget_test_mods(self_locked={"nike", "stake", "tipsport", "synottip"})
    plan_calls = Counter()
    for name, m in mods.items():
        orig_plan = m.CaptureSource.plan

        def _make_counted(sname, fn):
            def _counted(self, now, peers):
                plan_calls[sname] += 1
                return fn(self, now, peers)
            return _counted

        m.CaptureSource.plan = _make_counted(name, orig_plan)

    with tempfile.TemporaryDirectory() as tmp:
        gw = Gateway(["synottip", "nike", "stake", "tipsport"], tmp, clock=clock, lock_dir="", modules=mods)
        gw.ingest([
            _item("s1", at=clock.t, host="sport.synottip.sk"),
            _item("n1", at=clock.t, host="www.nike.sk"),
            _item("st1", at=clock.t, host="stake.com"),
            _item("t1", at=clock.t, host="www.tipsport.sk"),
        ])
        gw.plan()
        assert dict(plan_calls) == {"synottip": 1, "nike": 1, "stake": 1, "tipsport": 1}, dict(plan_calls)

        # Ingest iba na SYNOTtip + >1s -> prepočíta sa IBA synottip.source.plan()!
        clock.t += 0.5
        gw.ingest([_item("s2", at=clock.t, host="sport.synottip.sk")])
        clock.t += 1.5
        p = gw.plan()
        assert p["wanted"]["synottip"] == ["s1", "s2"]
        assert dict(plan_calls) == {"synottip": 2, "nike": 1, "stake": 1, "tipsport": 1}, dict(plan_calls)

        # Boost iba na NikeSK -> prepočíta sa IBA nike.source.plan()!
        gw.accept_boost("NikeSK", ["n1"])
        p2 = gw.plan()
        assert p2.get("boost") == {"nike": ["n1"]}
        assert dict(plan_calls) == {"synottip": 2, "nike": 2, "stake": 1, "tipsport": 1}, dict(plan_calls)

        # HTTP ?site=stake vráti a pri znečistení prepočíta iba Stake.
        srv = make_server(gw, "127.0.0.1", 0, TOKEN)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        hdr = {"X-Ingest-Token": TOKEN, "X-Surebet-Automat": "prematch"}
        try:
            clock.t += 0.5
            gw.ingest([_item("st2", at=clock.t, host="stake.com")])
            clock.t += 1.5
            r = requests.get(base + "/api/ingest-wanted?source=cdp&site=stake", headers=hdr, timeout=5)
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["wanted"] == {"stake": ["st1", "st2"]}, body
            assert set(body["sites"]) == {"synottip", "nike", "stake", "tipsport"}
            assert dict(plan_calls) == {"synottip": 2, "nike": 2, "stake": 2, "tipsport": 1}, dict(plan_calls)
        finally:
            srv.shutdown()
            srv.server_close()

    # [P2-3] Filtered plan(site_filter=...) na čerstvej bráne (pred plným plan(), kedy majú nefiltrované
    # stránky ešte `gen_seen == -1`) vráti živé generácie zo `states` zhodné s `generation_claimed`.
    with tempfile.TemporaryDirectory() as tmp2:
        gw2 = Gateway(["synottip", "nike", "stake", "tipsport"], tmp2, clock=clock, lock_dir="",
                      modules=_budget_test_mods(self_locked={"nike", "stake", "tipsport", "synottip"}))
        operator = mod.SiteStates(gw2.states.path, clock)
        assert operator.set("stake", mod.ENABLED, None, "operator")
        outcome, gen = operator.claim_generation("stake", 0, CLAIM1)
        assert outcome == "advanced" and gen == 1
        assert gw2.sites["stake"].gen_seen == -1 and gw2.sites["nike"].gen_seen == -1
        p_tip = gw2.plan(site_filter="tipsport")
        assert gw2.sites["stake"].gen_seen == -1, "filtered plan nesmie synchronizovať nefiltrovaného peera"
        assert p_tip["generation"]["stake"] == 1 and p_tip["generation_claimed"]["stake"] is True, p_tip
        assert p_tip["generation"]["tipsport"] == 0 and p_tip["generation"]["nike"] == 0 and p_tip["generation"]["synottip"] == 0, p_tip
        assert all(g >= 0 for g in p_tip["generation"].values()), p_tip
        operator.set("stake", "disabled", "údržba", "operator")
        operator.set("stake", "enabled", None, "operator")
        p_tip2 = gw2.plan(site_filter="tipsport")
        assert p_tip2["generation"]["stake"] == 2 and p_tip2["generation_claimed"]["stake"] is False, p_tip2


def test_per_site_refresh_pump_concurrency() -> None:
    """Pomalý targeted pump SYNOTtipu v `_refresh_workers` nesmie blokovať súbežný C4 refresh Niké."""
    from ..ingestion.refresh import RefreshRequest, STATUS_REFRESHED

    clock = _Clock()
    mods = _budget_test_mods(self_locked={"nike", "synottip"})
    syn_pump_entered, syn_pump_release = threading.Event(), threading.Event()
    orig_syn_collect = mods["synottip"].CaptureSource.collect

    def slow_syn_collect(self):
        if "s_slow_ref" in self.fx:
            syn_pump_entered.set()
            syn_pump_release.wait(10)
        return orig_syn_collect(self)

    mods["synottip"].CaptureSource.collect = slow_syn_collect
    with tempfile.TemporaryDirectory() as tmp:
        gw = Gateway(["synottip", "nike"], tmp, clock=clock, lock_dir="", modules=mods)
        try:
            syn_req = RefreshRequest("Synottip", "s_slow_ref", market_ids=("1x2",), selection_ids=("1",),
                                     deadline_ms=4000, force_fresh=True)
            syn_res: list = []
            th_syn = threading.Thread(target=lambda: syn_res.append(gw.request_refresh(syn_req)), daemon=True)
            th_syn.start()
            s_row, = _collector_cycle(gw, "s_slow_ref")
            clock.t += 0.1
            assert gw.ingest([_item("s_slow_ref", at=clock.t, host="sport.synottip.sk")])["accepted"] == 1
            assert gw.submit_verify_result(s_row["request_id"], ok_flag=True) is True
            assert syn_pump_entered.wait(5), "SYNOTtip targeted pump sa nespustil"

            # Kým SYNOTtip visí v collect() v jednom vlákne _refresh_workers, Niké refresh musí dobehnúť okamžite!
            nike_req = RefreshRequest("NikeSK", "n_fast_ref", market_ids=("1x2",), selection_ids=("1",),
                                      deadline_ms=2000, force_fresh=True)
            nike_res: list = []
            t0 = time.monotonic()
            th_nike = threading.Thread(target=lambda: nike_res.append(gw.request_refresh(nike_req)), daemon=True)
            th_nike.start()
            n_row, = _collector_cycle(gw, "n_fast_ref")
            clock.t += 0.1
            assert gw.ingest([_item("n_fast_ref", at=clock.t, host="www.nike.sk")])["accepted"] == 1
            assert gw.submit_verify_result(n_row["request_id"], ok_flag=True) is True
            th_nike.join(2.0)
            elapsed = time.monotonic() - t0
            assert nike_res and nike_res[0].status == STATUS_REFRESHED, nike_res
            assert elapsed < 1.5, f"Niké refresh bol spomalený SYNOTtip pumpom ({elapsed:.2f}s)"
        finally:
            syn_pump_release.set()
            th_syn.join(5.0)
            locks.release_all()


def test_http_upload_admission_isolation_and_ram_guard() -> None:
    """2 ťažké SYNOTtip POSTy obsadia MAX_PARSE=2 (3. ťažký + gzip-bomba dostanú 503), no Niké/Stake/Tipsport
    normálne uploady aj malý __surebet_blocked marker na samotnom SYNOTtipe prejdú okamžite 200 OK."""
    clock = _Clock()
    mods = _budget_test_mods(self_locked={"nike", "stake", "tipsport", "synottip"})
    heavy_entered_count = 0
    heavy_both = threading.Event()
    heavy_release = threading.Event()
    mu = threading.Lock()
    orig_syn_accept = mods["synottip"].CaptureSource.accept

    def hold_heavy_syn(self, item):
        nonlocal heavy_entered_count
        if item.get("data", {}).get("hold"):
            with mu:
                heavy_entered_count += 1
                if heavy_entered_count >= 2:
                    heavy_both.set()
            heavy_release.wait(10)
        return orig_syn_accept(self, item)

    mods["synottip"].CaptureSource.accept = hold_heavy_syn
    with tempfile.TemporaryDirectory() as tmp:
        gw = Gateway(["synottip", "nike", "stake", "tipsport"], tmp, clock=clock, lock_dir="", modules=mods)
        gw.plan()  # predohrejeme počiatočný plán všetkých 4 stránok (ako v živej prevádzke)
        srv = make_server(gw, "127.0.0.1", 0, TOKEN)
        # Test overuje 503 busy pri zaplnených slotoch, nie dĺžku produkčného 2 s čakania.
        admission = gw._admission
        original_wait = admission._wait_for
        admission._wait_for = lambda pred, timeout: original_wait(pred, min(timeout, 0.05))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        hdr_base = {"X-Ingest-Token": TOKEN, "X-Surebet-Automat": "prematch"}

        # 2 ťažké nekomprimované telá > HEAVY_BODY_BYTES (512 KiB) obsadia oba heavy parse sloty.
        heavy_pad = "x" * (mod.HEAVY_BODY_BYTES + 16_384)
        heavy_body = json.dumps({"items": [
            _item("h1", at=clock.t, host="sport.synottip.sk", data={"id": "h1", "price": 2.0, "hold": True, "pad": heavy_pad})
        ]}).encode()
        assert len(heavy_body) > mod.HEAVY_BODY_BYTES

        # Znížime `synottip` seriálizáciu pre 2 súbežné holdy? Pozor: oba heavy POSTy chcú získať parse slot SÚBEŽNE;
        # jeden stojí v accept() (drží synottip.lock) a druhý čaká pred synottip.lock (už drží svoj heavy parse slot!).
        # Preto overíme cez krátky sleep po štarte oboch, alebo použijeme 2 rôzne bucket-y pre 2 heavy sloty?
        # Ešte lepšie: 1 heavy POST na synottip (stojí v accept()) + 2. heavy POST na synottip (čaká na synottip.lock s držaným heavy slotom) ->
        # presne simuluje 2 súbežné ťažké SYNOTtip POSTy v produkcii!
        heavy_results: list[int] = []

        def _send_heavy():
            r = requests.post(base + "/api/ingest", data=heavy_body,
                              headers={**hdr_base, "X-Surebet-Site": "synottip"}, timeout=15)
            heavy_results.append(r.status_code)

        t1 = threading.Thread(target=_send_heavy, daemon=True)
        t2 = threading.Thread(target=_send_heavy, daemon=True)
        try:
            try:
                t1.start()
                # Počkáme, kým t1 vstúpi do accept(), potom pošleme t2, ktorý zoberie 2. heavy parse slot a čaká na synottip.lock.
                deadline = time.monotonic() + 5.0
                while heavy_entered_count < 1 and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert heavy_entered_count == 1
                t2.start()
                time.sleep(0.15)  # t2 načíta 528 KiB na loopbacku a získa 2. heavy parse slot

                # 1) Normálne POSTy ostatných 3 stávkoviek musia prejsť okamžite 200 OK (žiadne 503!).
                for site, host in (("nike", "www.nike.sk"), ("stake", "stake.com"), ("tipsport", "www.tipsport.sk")):
                    r = requests.post(
                        base + "/api/ingest",
                        json={"items": [_item(f"{site}_ok", at=clock.t, host=host)]},
                        headers={**hdr_base, "X-Surebet-Site": site},
                        timeout=3.0,
                    )
                    assert r.status_code == 200 and r.json()["accepted"] == 1, (site, r.status_code, r.text)

                # 2) Malý __surebet_blocked marker (<= 4 KiB) aj na inú stávkovku (napr. tipsport) aj cez control reserve prejde 200 OK.
                r_ctl = requests.post(
                    base + "/api/ingest",
                    json={"items": [{"url": "https://www.tipsport.sk/__surebet_blocked", "data": {"status": 403}, "captured_at": clock.t}]},
                    headers={**hdr_base, "X-Surebet-Site": "tipsport"},
                    timeout=3.0,
                )
                assert r_ctl.status_code == 200 and r_ctl.json()["accepted"] == 1, (r_ctl.status_code, r_ctl.text)
                assert "tipsport" in gw.plan()["disabled"]

                # 3) 3. ťažký POST (> HEAVY_BODY_BYTES) je ohraničený RAM strážou (503 busy).
                heavy_body_3 = json.dumps({"items": [
                    _item("h3", at=clock.t, host="www.nike.sk", data={"id": "h3", "price": 2.0, "pad": heavy_pad})
                ]}).encode()
                r_h3 = requests.post(
                    base + "/api/ingest",
                    data=heavy_body_3,
                    headers={**hdr_base, "X-Surebet-Site": "nike"},
                    timeout=5.0,
                )
                assert r_h3.status_code == 503 and r_h3.json()["error"] == "busy", (r_h3.status_code, r_h3.text)

                # 4) [P2-4] Vysoko-komprimovaná gzip bomba (<= 512 KiB wire, ale ~8 MiB dekomprimované)
                #    sa rozbalí PRED upgrade_to_heavy() najviac na HEAVY_DECOMPRESSED_BYTES + 1 B a dostane 503 busy!
                bomb_raw = json.dumps({"items": [
                    _item("bomb", at=clock.t, host="www.nike.sk",
                          data={"id": "bomb", "price": 2.0, "pad": "A" * (mod.HEAVY_DECOMPRESSED_BYTES * 2)})
                ]}).encode()
                bomb_gz = gzip.compress(bomb_raw)
                assert len(bomb_gz) < mod.HEAVY_BODY_BYTES and len(bomb_raw) > mod.HEAVY_DECOMPRESSED_BYTES * 2
                decompressed_before_503: list[int] = []
                real_decompressobj = mod.zlib.decompressobj

                def _spy_decompressobj(*a, **kw):
                    real_d = real_decompressobj(*a, **kw)

                    class _SpyD:
                        def decompress(self, data, max_length=0):
                            out = real_d.decompress(data, max_length)
                            decompressed_before_503.append(len(out))
                            return out

                        @property
                        def unconsumed_tail(self):
                            return real_d.unconsumed_tail

                        @property
                        def unused_data(self):
                            return real_d.unused_data

                        @property
                        def eof(self):
                            return real_d.eof

                    return _SpyD()

                with patch.object(mod.zlib, "decompressobj", side_effect=_spy_decompressobj):
                    r_bomb = requests.post(
                        base + "/api/ingest",
                        data=bomb_gz,
                        headers={**hdr_base, "X-Gzip": "1", "X-Surebet-Site": "nike"},
                        timeout=5.0,
                    )
                assert r_bomb.status_code == 503 and r_bomb.json()["error"] == "busy", (r_bomb.status_code, r_bomb.text)
                assert decompressed_before_503 and sum(decompressed_before_503) <= mod.HEAVY_DECOMPRESSED_BYTES + 1, (
                    f"pre-upgrade gunzip rozbalil priveľa bajtov pred 503: {decompressed_before_503}"
                )

                # 4b) [P2-4] Malá gzipovaná dátová dávka (<= 4 KiB wire) na obsadenej stávkovke NESMIE ísť cez control rezervu -> 503 busy!
                tiny_gz = gzip.compress(json.dumps({"items": [_item("syn_tiny", at=clock.t, host="sport.synottip.sk")]}).encode())
                assert len(tiny_gz) <= mod.MARKER_BYPASS_BYTES
                r_tiny_gz = requests.post(
                    base + "/api/ingest",
                    data=tiny_gz,
                    headers={**hdr_base, "X-Gzip": "1", "X-Surebet-Site": "synottip"},
                    timeout=5.0,
                )
                assert r_tiny_gz.status_code == 503 and r_tiny_gz.json()["error"] == "busy", (r_tiny_gz.status_code, r_tiny_gz.text)
                adm_stats = gw.status()["admission"]
                assert adm_stats["busy_503"] == {"parse": 1, "upgrade_heavy": 1, "upload": 1}, adm_stats
                assert adm_stats["busy_503_by_site"] == {"nike": 2, "synottip": 1}, adm_stats
                assert adm_stats["upload_broken_pipe"] == 0, adm_stats

                # 5) Priamy dôkaz control-reserve na tej istej stávkovke: aj keď má synottip 2/2 data uploady,
                #    nekomprimovaný malý marker (is_control=True) dostane okamžite "control" slot, kým gzipovaná
                #    dátová dávka (is_control=False) ide do "data" fronty a neobíde per-site limit.
                adm = mod._UploadAdmission(site_count=4, max_uploads_per_site=2, max_heavy_parse=2, max_normal_per_site=1)
                assert adm.acquire_upload("synottip", 100_000, timeout=0.05, is_control=False) == "data"
                assert adm.acquire_upload("synottip", 100_000, timeout=0.05, is_control=False) == "data"
                assert adm.acquire_upload("synottip", 512, timeout=0.02, is_control=False) is None  # malý gzip dáta != control
                assert adm.acquire_upload("synottip", 512, timeout=0.05, is_control=True) == "control"
                assert adm.acquire_upload("nike", 100_000, timeout=0.05, is_control=False) == "data"
            finally:
                heavy_release.set()
                t1.join(5.0)
                t2.join(5.0)

            # 6) Po uvoľnení heavy slotov musí 2-fázové rozbalenie veľkej gzip dávky (> 4 MiB) dobehnúť 200 OK
            #    a dávka nad MAX_JSON vrátiť 413 decompressed_size.
            r_bomb_ok = requests.post(
                base + "/api/ingest",
                data=bomb_gz,
                headers={**hdr_base, "X-Gzip": "1", "X-Surebet-Site": "nike"},
                timeout=5.0,
            )
            assert r_bomb_ok.status_code == 200 and r_bomb_ok.json()["accepted"] == 1, (r_bomb_ok.status_code, r_bomb_ok.text)
            old_max_json = mod.MAX_JSON
            try:
                mod.MAX_JSON = mod.HEAVY_DECOMPRESSED_BYTES + 1024
                r_bomb_413 = requests.post(
                    base + "/api/ingest",
                    data=bomb_gz,
                    headers={**hdr_base, "X-Gzip": "1", "X-Surebet-Site": "nike"},
                    timeout=5.0,
                )
                assert r_bomb_413.status_code == 413 and r_bomb_413.json()["error"] == "decompressed_size", (
                    r_bomb_413.status_code, r_bomb_413.text
                )
            finally:
                mod.MAX_JSON = old_max_json
        finally:
            srv.shutdown()
            srv.server_close()
        assert heavy_results == [200, 200], heavy_results


def test_lock_order_site_lock_outer_to_source_lock() -> None:
    """Overí poriadok zámkov: `site.lock` je vždy nadriadený `source._lock` (žiadna inverzia pri ingest/pump/plan/status)."""
    clock = _Clock()
    mods = _budget_test_mods(self_locked={"synottip", "nike"})
    with tempfile.TemporaryDirectory() as tmp:
        gw = Gateway(["synottip", "nike"], tmp, clock=clock, lock_dir="", modules=mods)
        held = threading.local()

        def _wrap_lock(real_lock, label):
            class _TrackedLock:
                def acquire(self, blocking=True, timeout=-1):
                    ok = real_lock.acquire(blocking, timeout) if timeout != -1 else real_lock.acquire(blocking)
                    if ok:
                        stack = getattr(held, "stack", None)
                        if stack is None:
                            stack = held.stack = []
                        # Zakázaná inverzia: source._lock nesmie nikdy získať site.lock!
                        if label.startswith("site:") and any(x.startswith("source:") for x in stack):
                            raise AssertionError(f"Lock order inversion: acquiring {label} while holding {stack}")
                        stack.append(label)
                    return ok

                def release(self):
                    stack = getattr(held, "stack", [])
                    if stack and stack[-1] == label:
                        stack.pop()
                    return real_lock.release()

                def __enter__(self):
                    self.acquire()
                    return self

                def __exit__(self, *a):
                    self.release()

            return _TrackedLock()

        for name, site in gw.sites.items():
            site.lock = _wrap_lock(site.lock, f"site:{name}")
            site.source._lock = _wrap_lock(site.source._lock, f"source:{name}")

        assert gw.ingest([_item("s1", at=clock.t, host="sport.synottip.sk"),
                          _item("n1", at=clock.t, host="www.nike.sk")])["accepted"] == 2
        gw.pump()
        gw.plan()
        gw.plan(site_filter="synottip")
        st = gw.status()
        assert "synottip" in st["sites"] and "nike" in st["sites"]


def run() -> None:
    test_refresh_concurrent_callers_are_independent()
    test_routing_and_export()
    test_large_catalogue_keeps_review_evidence()
    test_synottip_refresh_via_active_queue()
    test_concurrent_selection_requests_exact_publication_proof()
    test_nike_gateway_applies_configured_candidate_ttl()
    test_central_enablement_owns_plan()
    test_gateway_isolates_incomplete_budgets()
    test_gateway_accepts_standalone_partial_source()
    test_gateway_isolates_broken_cdp_sources()
    test_gateway_isolates_missing_cdp_package()
    test_status_uses_observation_time()
    test_traffic_marker()
    test_blocked_persists_and_operator_wins()
    test_silent_and_resync()
    test_chance_aux()
    test_lock_prevents_second_producer()
    test_serve_batches_short_lived_allocations()
    test_operator_cli_semantics()
    test_resume_cas()
    test_corrupt_runtime_holds_denial()
    test_unsaved_denial_survives_file_restore()
    test_site_state_writes_preserve_other_sites_and_generations()
    test_plan_disabled_is_fresh_and_complete()
    test_plan_peers_are_foreign_fixtures_only()
    test_verify_poll_during_upload()
    test_source_plan_is_serialized_with_ingest()
    test_ingest_during_plan_build_refreshes_plan()
    test_denial_during_plan_build_applies_to_same_response()
    test_plan_operator_change_during_build()
    test_bad_urls_do_not_break_upload()
    test_http()
    unittest.defaultTestLoader.loadTestsFromTestCase(StatusTimingTests).debug()
    test_http_limits_and_denial_persistence()
    test_refresh_budget_includes_routing_and_keeps_dispatch_floor()
    test_refresh_timeout_does_not_cancel_accepted_capture()
    test_refresh_short_joiner_keeps_owner_and_timing()
    test_refresh_expiry_before_dispatch_does_not_spend_cooldown()
    test_slow_verifies_leave_fresh_and_other_book_available()
    test_joiner_after_undispatched_refresh_can_still_verify()
    test_verify_end_to_end_store_proof()
    test_verify_result_after_reenable_denied()
    test_pending_verify_never_delivered_to_disabled_site()
    unittest.defaultTestLoader.loadTestsFromTestCase(PendingVerifyQueueTests).debug()
    test_generation_fencing_and_reenable_invalidation()
    test_structure_grant_changes_before_first_sync()
    test_stake_requires_lease_and_preserves_query_start()
    test_lifecycle_relay_and_no_silent_stop()
    test_claim_generation_cas()
    test_sites_json_durable_write_merging()
    test_strict_claim_fencing()
    test_blocked_marker_fencing_order()
    test_continuation_vs_advance_invalidation()
    test_claim_endpoint_http()
    test_market_review_survives_package_bounding()
    test_status_hides_blocked_capture_source_until_replacement()
    test_http_refresh_roundtrip_and_denials()
    test_nike_generation_cas_semantics()
    test_nike_generation_cas_http()
    test_nike_marker_fencing_and_denial_fail_closed()
    test_nike_late_arrivals_after_rotation()
    test_nike_lifecycle_health_and_staleness()
    test_nike_real_confirmation_survives_watermark_shrink()
    test_nike_last_accepted_capture_timestamp()
    test_nike_unclaimed_generation_is_rejected()
    test_nike_verify_result_fencing()
    test_nike_via_rejected_and_centrally_disabled_cas()
    test_nike_watermark_maintained_during_pause()
    test_nike_cas_volatile_denial_and_aba_corruption()
    test_concurrent_claim_and_reload_for_verify_no_generation_revert()
    test_nonstrict_marker_with_unknown_or_disabled_via_does_not_block_parent()
    test_nike_pump_ignores_rejected_fixtures_and_rejected_batches_in_freshness()
    test_request_refresh_rejects_paused_unusable_and_silent_sources()
    test_compose_plan_cache_hit_skips_overlap_reload_and_preserves_at()
    test_stake_verify_generation_fencing_and_deadline_boundary_result()
    test_per_site_lock_isolation_ingest_pump_plan_status()
    test_per_site_plan_cache_isolation_and_site_filter_http()
    test_per_site_refresh_pump_concurrency()
    test_http_upload_admission_isolation_and_ram_guard()
    test_lock_order_site_lock_outer_to_source_lock()
    from .tests_chance import run as run_chance
    run_chance()                          # Chance: first-class stránka, default OFF, izolácia, STOP
    print("cdp_gateway: OK")


if __name__ == "__main__":
    run()
