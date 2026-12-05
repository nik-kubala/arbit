"""Zamerané testy aktivácie tempa (autorizované stropy Fortuna/Niké 20, Tipos/SYNOTtip/Stake/Tipsport 10; operátor želaný strop vždy platí, obmedzenia zdrojov sú nezávislé veto).

Bez siete: adaptéry sa skladajú offline (`build()` neotvára spojenia), HTTP transport sa testuje
proti atrape relácie. Prístupové brzdy (ACCESS-STOP, 429 Retry-After) sa nesmú potlačiť
a regulátor nesmie vygenerovať žiadnu požiadavku navyše.
"""
from __future__ import annotations

import json
import math
import os
import tempfile
import threading
import time
from dataclasses import replace
from pathlib import Path

from . import bookmaker_config
from .bookmaker_config import load_bookmaker_config, load_source_budgets, ConfigError
from .ingestion.transport.rate import AdaptiveRate, RateStore, MIN_RATE


def _central_file(td: str, books: dict, defaults: dict | None = None) -> Path:
    payload = {"schema": bookmaker_config.SCHEMA, "bookmakers": books}
    if defaults:
        payload["defaults"] = defaults
    p = Path(td) / "bookmakers.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    return p


def test_budget_targets():
    budgets = load_source_budgets()
    # Šesť nezávislých autorizovaných stropov 20/20/10/10/10/10: Fortuna/Niké 20, Tipos/SYNOTtip/Stake/Tipsport 10.
    assert budgets["fortuna"].authorized_max_rps == 20.0
    assert budgets["nike"].authorized_max_rps == 20.0
    assert budgets["fortuna"].technical_max_rps == 20.0
    assert budgets["nike"].technical_max_rps == 20.0
    # Tipos: operátor dosvedčil 10/s cez proxy (m00520); statické ACCESS-STOP bolo zrušené,
    # runtime marker a proxy-only trasa ostávajú fail-closed (test_access_stop_not_suppressed, proxy testy).
    assert budgets["tipos"].technical_max_rps == 10.0, "Tipos má mať technický strop 10/s"
    assert budgets["tipos"].authorized_max_rps == 10.0
    assert budgets["tipos"].active_restriction is None
    # SYNOTtip/Stake/Tipsport: autorizovaný strop 10 rovný technickému, prevádzka ostáva nízka (legacy 1 rps).
    for key in ("synottip", "stake", "tipsport"):
        assert budgets[key].technical_max_rps == 10.0, key
        assert budgets[key].authorized_max_rps == 10.0, key
        assert budgets[key].legacy_operating_rps == 1.0, key
    for key in ("synottip", "tipsport", "chance", "doxxbet", "bet365"):
        assert budgets[key].migration_scope == "deferred", key
    # Obmedzenia zdrojov sú nezávislé od povolených stropov: Tipsport ostáva obmedzený (429),
    # Chance odmietnutý (403), Bet365 len referenčný – žiadne z nich tempo nepovoľuje.
    assert budgets["tipsport"].active_restriction == "rate_limited_429"
    assert budgets["chance"].active_restriction == "denied_403"
    assert budgets["bet365"].active_restriction == "reference_only"


def test_restriction_is_independent_veto():
    """Aktívne obmedzenie (429/403) je nezávislé veto: explicitné enabled=true v centrálnej konfigurácii
    ho nesmie prebiť a žiadny obmedzený zdroj sa implicitne nepovoľuje. Tipos statické ACCESS-STOP už
    nemá; priamy prístup mu zakazuje proxy-only trasa (testované v proxy suite)."""
    with tempfile.TemporaryDirectory() as td:
        p = _central_file(td, {
            "tipos": {"enabled": True, "desired_max_rps": 5.0},
            "tipsport": {"enabled": True, "desired_max_rps": 5.0},
            "chance": {"enabled": True},
            "fortuna": {"enabled": True},
        })
        cfg = load_bookmaker_config(p, env={})
        assert cfg.get("fortuna").enabled is True
        assert cfg.get("tipos").enabled is True, "statické ACCESS-STOP bolo zrušené; bráni runtime marker a proxy"
        for key in ("tipsport", "chance"):
            assert cfg.get(key).enabled is False, f"{key}: obmedzenie je veto aj proti explicitnému enabled"
            assert cfg.permits(key) is False
        # Neobmedzený zdroj uvedený v konfigurácii bez enabled kľúča je implicitne povolený (doterajšia politika);
        # obmedzený nie je implicitne povolený nikdy.
        p2 = _central_file(td, {"tipsport": {}, "stake": {}})
        cfg2 = load_bookmaker_config(p2, env={})
        assert cfg2.get("stake").enabled is True
        assert cfg2.get("tipsport").enabled is False
        assert cfg2.permits("tipsport") is False

def test_effective_ceiling_min_of_layers():
    with tempfile.TemporaryDirectory() as td:
        # Operátor želá plných 20: bez číselného autorizačného stropu je stropom technika (20).
        p = _central_file(td, {"fortuna": {"desired_max_rps": 20.0}, "nike": {"desired_max_rps": 20.0}})
        cfg = load_bookmaker_config(p, env={})
        assert cfg.get("fortuna").effective_ceiling_rps == 20.0
        assert cfg.get("nike").effective_ceiling_rps == 20.0
        # Nižší operátorský override vždy vyhrá (nariadené spomalenie pod technikou).
        p2 = _central_file(td, {"fortuna": {"desired_max_rps": 7.5}})
        assert load_bookmaker_config(p2, env={}).get("fortuna").effective_ceiling_rps == 7.5
        # Želanie nad technikou sa oreže technickým stropom – žiadne tiché povolenie navyše.
        p3 = _central_file(td, {"fortuna": {"desired_max_rps": 99.0}})
        assert load_bookmaker_config(p3, env={}).get("fortuna").effective_ceiling_rps == 20.0
        # Tipos: pri dosvedčených 10/s a technických 10/s je plné želanie operátora stropom 10/s.
        p4 = _central_file(td, {"tipos": {"desired_max_rps": 10.0}})
        assert load_bookmaker_config(p4, env={}).get("tipos").effective_ceiling_rps == 10.0
        # Nižší operátorský override Tiposu zostáva tvrdý aj pod autorizáciou.
        p5 = _central_file(td, {"tipos": {"desired_max_rps": 3.0}})
        assert load_bookmaker_config(p5, env={}).get("tipos").effective_ceiling_rps == 3.0


def _central_config(key: str, **over):
    base = load_bookmaker_config(env={}).get(key)
    return replace(base, authoritative_source="bookmakers.json", **over)


def test_fortuna_adapter_hard_cap():
    from .bookmakers.fortuna.adapter import build
    # Central 20 -> hard cap regulátora je presne effektívny strop (desired aj technika).
    central = _central_config("fortuna", effective_ceiling_rps=20.0, initial_rps=4.0, workers=4)
    built = build(bookmaker_config=central)
    st = built.status()
    ar = st["prematch"]["http"]["adaptive_rate"]
    assert ar["hard_max_rps"] == 20.0, ar
    assert ar["initial_rps"] == 4.0
    # Naučené tempo nad stropom sa pri štarte oreže (persistované učenie nesmie obísť strop).
    assert ar["current_rps"] <= 20.0
    # Operátorský override 6/s je tvrdý strop aj pre uložené učenie.
    lowered = _central_config("fortuna", effective_ceiling_rps=6.0, initial_rps=4.0,
                              operator_desired_max_rps=6.0)
    st2 = build(bookmaker_config=lowered).status()
    assert st2["prematch"]["http"]["adaptive_rate"]["hard_max_rps"] == 6.0
    # Strop nad technikou (20) je konfiguračná chyba – fail-closed, nie tiché orezanie.
    too_much = _central_config("fortuna", effective_ceiling_rps=25.0, initial_rps=4.0)
    try:
        build(bookmaker_config=too_much)
        raise AssertionError("strop nad technickým maximom musí zlyhať")
    except ValueError:
        pass


def test_tipos_adapter_hard_is_effective_ceiling():
    from .bookmakers.tipos.adapter import build as tipos_build
    # Centrálna konfigurácia Tiposu: hard musí byť effektívny strop (min autorizované/želané/technika),
    # nie holá technika – operátor želaný pokles pod techniku je tvrdý.
    with tempfile.TemporaryDirectory() as td:
        p = _central_file(td, {"tipos": {"desired_max_rps": 1.5, "initial_rps": 1.0, "enabled": False}})
        old = os.environ.get("SUREBET_BOOKMAKERS_CONFIG")
        os.environ["SUREBET_BOOKMAKERS_CONFIG"] = str(p)
        try:
            adapter = tipos_build()
        finally:
            if old is None:
                os.environ.pop("SUREBET_BOOKMAKERS_CONFIG", None)
            else:
                os.environ["SUREBET_BOOKMAKERS_CONFIG"] = old
    ar = adapter.client.http.rate
    # effektívny strop = min(authorized 10.0, desired 1.5, technical 10.0) = 1.5
    assert ar.hard == 1.5, ar.hard
    assert ar.initial == 1.0
    assert ar.hard <= 10.0  # nikdy nad technikou

def test_desired_cap_binds_live_lanes():
    """Operátor želaný strop platí naprieč pruhmi: LIVE pruh nesmie prekročiť effektívny strop zdroja."""
    from .bookmakers.tipos import adapter as tipos_adapter_mod
    import surebet.config as config

    # Tipos: central enabled=True, desired 1.5 -> hard LIVE pruhu je min(TIPOS_LIVE_HARD_MAX_RPS, 1.5)
    with tempfile.TemporaryDirectory() as td:
        p = _central_file(td, {"tipos": {"desired_max_rps": 1.5, "initial_rps": 1.0, "enabled": True}})
        old_env = os.environ.get("SUREBET_BOOKMAKERS_CONFIG")
        old_live = config.TIPOS_LIVE_SEC
        old_live_hard = config.TIPOS_LIVE_HARD_MAX_RPS
        os.environ["SUREBET_BOOKMAKERS_CONFIG"] = str(p)
        config.TIPOS_LIVE_SEC = 5.0
        config.TIPOS_LIVE_HARD_MAX_RPS = 4.0
        try:
            adapter = tipos_adapter_mod.build()
        finally:
            config.TIPOS_LIVE_SEC = old_live
            config.TIPOS_LIVE_HARD_MAX_RPS = old_live_hard
            if old_env is None:
                os.environ.pop("SUREBET_BOOKMAKERS_CONFIG", None)
            else:
                os.environ["SUREBET_BOOKMAKERS_CONFIG"] = old_env
    prematch_ar = adapter.client.http.rate
    live_ar = adapter.client.live_http.rate
    assert prematch_ar.hard == 1.5, prematch_ar.hard
    assert live_ar is not prematch_ar, "LIVE a PREMATCH sú nezávislé regulátory"
    assert live_ar.hard == 1.5, f"LIVE pruh nesmie prekročiť operátor želaný strop: {live_ar.hard}"

    # Fortuna: rovnaká väzba pre LIVE pruh.
    from .bookmakers.fortuna.adapter import build as fortuna_build
    old_flive = config.FORTUNA_LIVE
    old_flive_hard = config.FORTUNA_LIVE_HARD_MAX_RPS
    config.FORTUNA_LIVE = True
    config.FORTUNA_LIVE_HARD_MAX_RPS = 8.0
    try:
        central = _central_config("fortuna", effective_ceiling_rps=6.0, initial_rps=4.0,
                                  operator_desired_max_rps=6.0)
        fadapter = fortuna_build(bookmaker_config=central)
    finally:
        config.FORTUNA_LIVE = old_flive
        config.FORTUNA_LIVE_HARD_MAX_RPS = old_flive_hard
    live_http = fadapter._live.http
    assert live_http.rate.hard == 6.0, f"LIVE pruh Fortuny nesmie prekročiť želaný strop: {live_http.rate.hard}"
    prematch_http = fadapter._engine.http
    assert prematch_http.rate is not live_http.rate, "nezávislé regulátory"
    # Zdieľaný stavový súbor Fortuny: prematch a live pruhy sú v ňom oddelené.
    assert prematch_http.rate.lane == "prematch" and live_http.rate.lane == "live"


class _FakeResponse:
    def __init__(self, status: int, body: bytes = b"{}", headers: dict | None = None):
        self.status_code = status
        self.headers = headers or {}
        self.history = ()
        self.url = "https://example.invalid/x"
        self.request = None
        self._body = body

    def iter_content(self, chunk_size=1):
        yield self._body

    def close(self):
        pass


class _FakeSession:
    def __init__(self, responses):
        self.headers = {}
        self.responses = list(responses)
        self.calls = 0

    def get(self, url, params=None, timeout=None, stream=False, **kw):
        self.calls += 1
        return self.responses.pop(0)


def _polite(state_dir: Path, lane: str, session, **kw):
    from .ingestion.transport.http import PoliteHTTP
    return PoliteHTTP("https://example.invalid", {}, name="tipos", min_interval=1.0, lane=lane,
                      session=session, clock=time.time,
                      rate_initial_rps=kw.pop("initial", 1.0), rate_adaptive_ceiling_rps=kw.pop("ceiling", 2.0),
                      rate_hard_max_rps=kw.pop("hard", 10.0), rate_state=state_dir / "native_rate.json",
                      rate_window_sec=60.0, **kw)


def test_access_stop_not_suppressed():
    # ACCESS-STOP / 429 STOP marker: ani vysoký adaptívny strop nevyrobí ďalšiu požiadavku.
    with tempfile.TemporaryDirectory() as td:
        os.environ["SUREBET_NATIVE_STOP_FILE"] = str(Path(td) / "ACCESS-STOP")
        try:
            session = _FakeSession([_FakeResponse(429, headers={"Retry-After": "1"}),
                                    _FakeResponse(200), _FakeResponse(200)])
            http = _polite(Path(td), "prematch", session, hard=10.0)
            r1 = http.get("/x")
            assert r1.status == 429
            assert (Path(td) / "ACCESS-STOP").exists(), "429 so STOP markerom zapisuje ACCESS-STOP"
            calls_after_stop = session.calls
            time.sleep(1.2)                      # Retry-After aj backoff dávno vypršali
            r2 = http.get("/x")
            assert r2.error in ("blocked", None) or r2.outcome == "blocked", r2
            assert session.calls == calls_after_stop, "po ACCESS-STOP nesmie odísť žiadna požiadavka"
            # Reštart transportu: STOP pretrváva, regulátor ho nesmie „vyliečiť“.
            session2 = _FakeSession([_FakeResponse(200)])
            http2 = _polite(Path(td), "prematch", session2, hard=10.0)
            r3 = http2.get("/x")
            assert session2.calls == 0, "ACCESS-STOP prežíva reštart a blokuje pred adaptívnym tempom"
        finally:
            os.environ.pop("SUREBET_NATIVE_STOP_FILE", None)


def test_no_suppression_of_access_brakes():
    # Bez STOP súboru: 429 spomaľuje a Retry-After sa rešpektuje – vysoký strop nepomáha.
    with tempfile.TemporaryDirectory() as td:
        os.environ.pop("SUREBET_NATIVE_STOP_FILE", None)
        session = _FakeSession([_FakeResponse(429, headers={"Retry-After": "30"}),
                                _FakeResponse(200)])
        http = _polite(Path(td), "prematch", session, hard=10.0)
        started = time.monotonic()
        r1 = http.get("/x")
        assert r1.status == 429
        r2 = http.get("/x")
        assert session.calls == 1, "počas Retry-After nesmie byť ďalšia požiadavka (bez ohľadu na hard 10/s)"
        assert time.monotonic() - started < 5.0, "pauza je lokálna, test čakať nemá"


def test_independent_controllers_and_persisted_learning():
    with tempfile.TemporaryDirectory() as td:
        state = Path(td) / "native_rate.json"
        clock_box = [1000.0]
        pre = AdaptiveRate("tipos", "prematch", legacy_rps=1.0, initial_rps=1.0,
                           adaptive_ceiling_rps=2.0, hard_max_rps=10.0, window_sec=60.0,
                           state=state, clock=lambda: clock_box[0])
        live = AdaptiveRate("tipos", "live", legacy_rps=1.0, initial_rps=1.0,
                            adaptive_ceiling_rps=2.0, hard_max_rps=10.0, window_sec=60.0,
                            state=state, clock=lambda: clock_box[0])
        nike = AdaptiveRate("nike", "prematch", legacy_rps=1.0, initial_rps=1.0,
                            adaptive_ceiling_rps=2.0, hard_max_rps=20.0, window_sec=60.0,
                            state=state, clock=lambda: clock_box[0])
        # Brzda len v prematch pruhu Tiposu.
        pre.observe(clock_box[0] - 0.01, "transient", "refresh", retry=30.0)
        assert pre.paused() and pre.backoff == 1030.0
        assert not live.paused() and not nike.paused(), "pruhy a zdroje sú nezávislé regulátory"
        assert live.current == 1.0 and nike.current == 1.0
        # Naučené spomalenie prežíva reštart len pre svoj pruh/zdroj.
        pre2 = AdaptiveRate("tipos", "prematch", legacy_rps=1.0, initial_rps=1.0,
                            adaptive_ceiling_rps=2.0, hard_max_rps=10.0, window_sec=60.0,
                            state=state, clock=lambda: clock_box[0])
        assert pre2.paused() and abs(pre2.backoff - 1030.0) < 1e-9, "persistovaná brzda prežije reštart"
        assert pre2.current == pre.current < 1.0 or pre2.current <= pre.current
        live2 = AdaptiveRate("tipos", "live", legacy_rps=1.0, initial_rps=1.0,
                             adaptive_ceiling_rps=2.0, hard_max_rps=10.0, window_sec=60.0,
                             state=state, clock=lambda: clock_box[0])
        assert live2.current == 1.0 and not live2.paused()
        # Znížený operátorský strop oreže aj uložené učenie po reštarte.
        clock_box[0] += 40.0
        capped = AdaptiveRate("tipos", "prematch", legacy_rps=1.0, initial_rps=1.0,
                              adaptive_ceiling_rps=0.5, hard_max_rps=0.5, window_sec=60.0,
                              state=state, clock=lambda: clock_box[0])
        assert capped.current <= 0.5 and capped.ceiling <= 0.5
        # Poškodený stavový súbor je bezpečne ignorovaný (žiadne zdvihnutie tempa ani pád).
        state.write_text("{{{corrupted", encoding="utf-8")
        fresh = AdaptiveRate("tipos", "prematch", legacy_rps=1.0, initial_rps=1.0,
                             adaptive_ceiling_rps=2.0, hard_max_rps=10.0, window_sec=60.0,
                             state=state, clock=lambda: clock_box[0])
        assert fresh.current == 1.0


def test_growth_to_hard_cap_is_bounded():
    # Zdravé okná s trvalým dopytom: tempo rastie, ale nikdy nie nad hard (želaný strop operátora).
    clock_box = [2000.0]
    ar = AdaptiveRate("nike", "prematch", legacy_rps=1.0, initial_rps=1.0,
                      adaptive_ceiling_rps=1.0, hard_max_rps=20.0, window_sec=60.0,
                      clock=lambda: clock_box[0])
    for window in range(400):
        start = clock_box[0]
        step = 0.9 / ar.current          # práca pri plnej kapacite: využitie ≈ 0,9 >= 0,8
        count = int(60.0 / step) + 1
        for i in range(count):
            clock_box[0] = start + i * step
            ar.observe(clock_box[0] - 0.02, "ok", "refresh", demand=True)
        clock_box[0] = start + 61.0
        if ar.current >= 20.0:
            break
    assert ar.current <= 20.0, ar.current
    assert ar.ceiling <= 20.0
    assert ar.current > 1.0, "zdravý regulátor s dopytom rastie"
    # Bez dopytu sa nepridáva prevádzka – žiadne požiadavky navyše.
    idle = AdaptiveRate("nike", "prematch", legacy_rps=1.0, initial_rps=1.0,
                        adaptive_ceiling_rps=1.0, hard_max_rps=20.0, window_sec=60.0,
                        clock=lambda: clock_box[0])
    for window in range(10):
        start = clock_box[0]
        for i in range(40):
            clock_box[0] = start + i * 1.5
            idle.observe(clock_box[0] - 0.02, "ok", "refresh", demand=False)
        clock_box[0] = start + 61.0
    assert idle.current == 1.0, idle.current


def run():
    test_budget_targets()
    test_restriction_is_independent_veto()
    test_effective_ceiling_min_of_layers()
    test_fortuna_adapter_hard_cap()
    test_tipos_adapter_hard_is_effective_ceiling()
    test_desired_cap_binds_live_lanes()
    test_access_stop_not_suppressed()
    test_no_suppression_of_access_brakes()
    test_independent_controllers_and_persisted_learning()
    test_growth_to_hard_cap_is_bounded()
