"""OPT-IN real-click browser regresia pre `redesign/static/arb_controls.js`.

Nie je súčasťou bežnej sady (žiadny import z `tests.py`/`tests_redesign.py`).
Skutočný Chrome (Playwright) kliká na skutočnom Inspector HTTP serveri
(`make_server` + `RouteRegistry` s test-only `/api/__arbtest__/*` GET cestami
na TOM ISTOM host:port) + skutočnom `ArbSearch`/Hub nad lokálnym fake
collector exportom (`wave2b` helpery). Žiadna bookmaker sieť, žiadna proxy,
žiadne prepisovanie Origin/Host, žiadny produkčný server. Všetko v temp
adresári (SQLite registre/review queue/história).

Scenár (len skutočné kliky):
  1. refused origin → len správa, žiadne tlačidlá, žiadny request;
  2. správny mount → žiadna sieť pred klikom; „Načítať príležitosti“ (GET)
     naplní select; výber + „Overiť kurzy“ → preflight GET + 1× POST
     /api/arb/revalidate s natívnym `key` (nie `sig`); refresh handler
     potvrdí presné natívne nohy (`m1:h`/`m1:a`); backend vráti
     `estimated`+`observed_profit` a riadok v stave je už retired →
     status MUSÍ byť presne „Kurzy nepotvrdené: príležitosť už nie je
     aktuálna.“ (nikdy falošné confirmed pre retired riadok);
  3. druhá karta má stále vybratú medzičasom ukončenú epizódu;
     klik „Overiť kurzy“ so starým výberom → preflight mismatch → NULA
     nových POST /api/arb/revalidate a žiadny refresh;
  4. „Zastaviť hľadanie“ → running false; „Spustiť hľadanie“ → running true;
  5. teardown() odstráni panel.

Vola sa VÝHRADNE opt-in:

    python -m surebet.inspector.redesign.tests_arb_controls_browser [--chrome <cesta>]

Chrome: `--chrome`, env `SUREBET_TEST_CHROME`, systémový Chrome, inak
Playwright bundle. Bez Chrome skončí s jasnou chybou (exit 2).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
STATIC = HERE / "static"
ROOT = HERE.parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_PICKER = "select[aria-label='Aktívna príležitosť Inspectora']"
_BUTTONS = ("Spustiť hľadanie", "Zastaviť hľadanie", "Načítať príležitosti", "Overiť kurzy")
_REFUSED = "Ovládanie je dostupné len na autorizovanom pôvodnom Inspectore."
_RETIRED = "Kurzy nepotvrdené: príležitosť už nie je aktuálna."


def _chrome_path(explicit: str | None) -> str | None:
    """None = Playwright bundle. Nikdy hardcoded developer-home cesta."""
    if explicit:
        return explicit
    if os.environ.get("SUREBET_TEST_CHROME"):
        return os.environ["SUREBET_TEST_CHROME"]
    system = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    return str(system) if system.exists() else None


class _Clock:
    def __init__(self, t: float = 1_760_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


_TEST_HTML = """<!doctype html><html lang="sk"><head><meta charset="utf-8">
<title>arb_controls real-click test</title></head><body>
<div id="root"></div>
<script type="module">
import { mountArbControls } from '/api/__arbtest__/arb_controls.js';
const root = document.getElementById('root');
const origin = new URLSearchParams(location.search).get('origin') ?? location.origin;
window.__teardown = mountArbControls(root, { inspectorOrigin: origin });
window.__mounted = true;
</script></body></html>"""


def _start_backend():
    """Hub + ArbSearch + skutočný Inspector server (jeden host:port)."""
    from surebet import config, match_store
    from surebet.ingestion import refresh as refresh_mod
    from surebet.ingestion.store import OddsStore
    from surebet.inspector import arb as arb_mod
    from surebet.inspector import hub as hub_mod
    from surebet.inspector import revalidator as reval_mod
    from surebet.inspector.hub import Endpoint, Hub
    from surebet.inspector.server import RouteRegistry, make_server
    from surebet.review_queue import ReviewQueue
    from surebet.wave2b_integration_tests import _make_fixture, _snap, _start_mock_export

    clock = _Clock()
    now, start = clock.t, clock.t + 3600
    td = tempfile.mkdtemp(prefix="arb-controls-browser-")
    reg = os.path.join(td, "reg.sqlite3")
    match_store.MatchStore(reg).close()
    rq = ReviewQueue(os.path.join(td, "rq.sqlite3"), registry_path=reg)
    st_a, st_b = OddsStore(clock=clock), OddsStore(clock=clock)
    refs = {"sportradar": "9001"}
    st_a.apply(_snap("FortunaSK", "prematch", (_make_fixture(
        "f1", "Novak Djokovic", "Jannik Sinner", now=now - 40, start_at=start,
        price_h=2.20, price_a=1.70, refs=refs),), now - 40))
    st_b.apply(_snap("NikeSK", "prematch", (_make_fixture(
        "f2", "Novak Djokovic", "Jannik Sinner", now=now - 40, start_at=start,
        price_h=1.70, price_a=2.15, refs=refs),), now - 40))

    refresh_calls: list[dict] = []

    def on_refresh(req):
        # Potvrď ROVNAKÉ ceny ako seed (čerstvé confirmed_at, bez repricing):
        # riadok po revalidácii končí len kvôli sanitizácii provizórnej
        # identity, nie kvôli zmene ceny.
        t = clock.t
        refresh_calls.append({"bookmaker": req.bookmaker, "fixture_id": req.fixture_id,
                              "market_ids": list(req.market_ids),
                              "selection_ids": list(req.selection_ids),
                              "candidate_id": req.candidate_id})
        st = st_a if req.bookmaker == "FortunaSK" else st_b
        fx = _make_fixture(req.fixture_id, "Novak Djokovic", "Jannik Sinner", now=t,
                           start_at=start, price_h=2.20 if req.fixture_id == "f1" else 1.70,
                           price_a=1.70 if req.fixture_id == "f1" else 2.15, refs=refs)
        st.apply(_snap(req.bookmaker, "prematch", (fx,), t))
        return refresh_mod.RefreshResult(req.request_id, req.candidate_id, req.bookmaker,
                                         req.fixture_id, refresh_mod.STATUS_REFRESHED,
                                         fixture_confirmed_at=t, markets={"m1": {"confirmed_at": t}},
                                         matched_requested_markets=True,
                                         matched_requested_selections=True)

    exp_srv, url = _start_mock_export({("FortunaSK", "prematch"): st_a,
                                       ("NikeSK", "prematch"): st_b}, on_refresh)
    en = {"FortunaSK": hub_mod.BookmakerInfo("fortuna", "FortunaSK", "FortunaSK", ""),
          "NikeSK": hub_mod.BookmakerInfo("nike", "NikeSK", "NikeSK", "")}
    hub = Hub([Endpoint(url, "test")], en, clock=clock, history_dir=os.path.join(td, "hist"))
    hub.poll(hub.endpoints[0])
    rev = reval_mod.ArbRevalidator(hub, clock=clock, review_queue=rq, auto_enabled=False)
    patcher = mock.patch.object(config, "MATCH_STORE_FILE", reg)
    patcher.start()
    arb = arb_mod.ArbSearch(hub, clock=clock, revalidator=rev, review_queue=rq, registry_path=reg)

    def _asset(name: str):
        def handler(q, headers):
            if name == "":
                return 200, _TEST_HTML.encode(), "text/html; charset=utf-8", {}
            f = (STATIC / name).resolve()
            if STATIC.resolve() not in f.parents or not f.is_file():
                return 404, b"not found", "text/plain", {}
            return 200, f.read_bytes(), "text/javascript; charset=utf-8", {}
        return handler

    routes = RouteRegistry()
    routes.add_get("/api/__arbtest__/index", _asset(""))
    routes.add_get("/api/__arbtest__/arb_controls.js", _asset("arb_controls.js"))
    routes.add_get("/api/__arbtest__/core.js", _asset("core.js"))
    routes.add_get("/api/__arbtest__/icons.js", _asset("icons.js"))
    srv = make_server(hub, arb, "127.0.0.1", 0, routes=routes)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{srv.server_address[1]}"

    def shutdown():
        for s in (srv, exp_srv):
            try:
                s.shutdown(); s.server_close()
            except Exception:
                pass
        for fn in (arb.stop, lambda: rev.close(wait=False), hub.close, patcher.stop):
            try:
                fn()
            except Exception:
                pass
        shutil.rmtree(td, ignore_errors=True)

    return {"clock": clock, "arb": arb, "hub": hub, "origin": origin, "page": origin + "/api/__arbtest__/index",
            "refresh_calls": refresh_calls, "shutdown": shutdown}


def _status(page) -> str:
    loc = page.locator("[role='status']")
    return loc.first.inner_text().strip() if loc.count() else ""


def _wait_status(page, needle: str, timeout_ms: int = 15_000) -> None:
    page.wait_for_function(
        """need => { const el = document.querySelector("[role='status']");
                     return el && el.textContent.includes(need); }""",
        arg=needle, timeout=timeout_ms)


def run(chrome: str | None) -> int:
    from playwright.sync_api import sync_playwright

    be = _start_backend()
    origin, clock, arb = be["origin"], be["clock"], be["arb"]
    checks: list[tuple[str, bool, str]] = []

    def check(name, ok, detail=""):
        checks.append((name, bool(ok), detail))
        print(f"{'OK ' if ok else 'FAIL'}  {name}  {detail}".rstrip())

    try:
        arb.running = True
        arb.run_once()
        opps = arb.state()["opportunities"]
        check("backend: lane A aktívna PREMATCH príležitosť",
              len(opps) == 1 and not opps[0]["live"] and opps[0]["state"] == "active"
              and opps[0].get("lane") == "A", f"n={len(opps)}")
        if not opps:
            raise AssertionError(f"Žiadna príležitosť: {opps}")
        native_key, sig = opps[0]["key"], opps[0].get("sig")
        check("backend: natívny kľúč != sig", bool(sig) and native_key != sig)

        seen: list[dict] = []
        with sync_playwright() as p:
            kw = {"headless": True, "args": ["--no-sandbox"]}
            if chrome:
                kw["executable_path"] = chrome
            browser = p.chromium.launch(**kw)
            page = browser.new_context().new_page()
            page.context.on("request", lambda r: seen.append(
                {"method": r.method, "url": r.url, "post": r.post_data or ""}))
            page.on("pageerror", lambda e: print(f"PAGEERROR {e}"))

            def posts(path=None):
                return [r for r in seen if r["method"] == "POST"
                        and (path is None or path in r["url"])]

            def check_same_origin(step):
                bad = [r["url"] for r in seen if not r["url"].startswith(origin + "/")]
                check(f"{step}: žiadny request mimo Inspector originu", not bad, str(bad[:2]))

            # 1) refused origin: len správa, žiadne tlačidlá/requesty
            page.goto(be["page"] + "?origin=http://127.0.0.1:9")
            page.wait_for_function("() => window.__mounted === true")
            check("refused origin: správa bez tlačidiel",
                  _REFUSED in page.locator("#root").inner_text()
                  and page.get_by_role("button").count() == 0)
            check("refused origin: žiadny /api/arb request",
                  not [r for r in seen if "/api/arb" in r["url"] and "__arbtest__" not in r["url"]],
                  str(seen[:3]))
            check_same_origin("refused")

            # 2) správny mount: žiadna sieť pred klikom
            page.goto(be["page"])
            page.wait_for_function("() => window.__mounted === true")
            page.wait_for_timeout(400)
            for label in _BUTTONS:
                check(f"tlačidlo '{label}'", page.get_by_role("button", name=label).count() == 1)
            check("pred klikom: žiadny /api/arb request",
                  not [r for r in seen if "/api/arb" in r["url"]], str(seen))
            check("pred klikom: Spustiť/Zastaviť povolené (running neznámy)",
                  page.get_by_role("button", name="Spustiť hľadanie").is_enabled()
                  and page.get_by_role("button", name="Zastaviť hľadanie").is_enabled())

            # 3) Načítať príležitosti
            page.get_by_role("button", name="Načítať príležitosti").click()
            _wait_status(page, "Hľadanie")
            picker = page.locator(_PICKER)
            check("select po načítaní: placeholder + 1 príležitosť",
                  picker.count() == 1 and picker.locator("option").count() == 2)
            check("klik Načítať = GET /api/arb",
                  any(r["method"] == "GET" and "/api/arb" in r["url"] and "__arbtest__" not in r["url"]
                      for r in seen))
            check("Overiť disabled bez výberu",
                  page.get_by_role("button", name="Overiť kurzy").is_disabled())

            # 4) Overiť kurzy (aktuálny riadok): 1× POST, presné selection_ids,
            #    backend estimated/observed, status PRESNE retired receipt.
            #    (Refresh potvrdí rovnaké ceny; riadok po POST-e končí kvôli
            #    sanitizácii provizórnej identity → retired, nikdy confirmed.)
            def choose():
                page.get_by_role("button", name="Načítať príležitosti").click()
                _wait_status(page, "Hľadanie beží")
                picker.select_option(index=1)

            verify = page.get_by_role("button", name="Overiť kurzy")
            endpoint = origin + "/api/arb/revalidate"
            from surebet.inspector.archive_writer import ArchiveWriter
            from surebet.inspector.arb_history import ArbHistory
            with tempfile.TemporaryDirectory() as tmp:
                hist = ArbHistory(os.path.join(tmp, "archive.sqlite3"), clock=clock)
                writer = ArchiveWriter(hist, os.path.join(tmp, "pending.sqlite3"), clock=clock)
                try:
                    hist.min_free_mb = 10**9
                    writer.recover()
                    assert writer.ram_pending > 0
                    with mock.patch.object(arb, "archive_writer", writer):
                        choose()
                        with page.expect_response(endpoint) as response:
                            verify.click()
                        _wait_status(page, "archív len v RAM")
                        receipt = response.value
                        check("HTTP 200: Inspector odmietol revalidáciu bez refreshu",
                              receipt.status == 200 and receipt.json()["ok"] is False
                              and _status(page) == receipt.json()["error"] and not be["refresh_calls"],
                              f"{receipt.status} {_status(page)}")
                finally:
                    hist.min_free_mb = 0
                    writer.flush()
                    writer.close()
                    hist.close()

            choose()
            page.route(endpoint, lambda route: route.abort(), times=1)
            verify.click()
            _wait_status(page, "Výsledok úkonu nie je známy")
            check("transport: výsledok neznámy, bez refreshu", not be["refresh_calls"], _status(page))
            choose()
            lane = arb.lanes["A"]
            removed = {}
            def retire_before_post(route):
                with arb._lock:
                    removed[native_key] = lane.opps.pop(native_key)
                route.continue_()
            page.route(endpoint, retire_before_post, times=1)
            try:
                with page.expect_response(endpoint) as response:
                    verify.click()
                _wait_status(page, "príležitosť nenašiel")
                check("HTTP 404: po preflight chýba kľúč, bez refreshu",
                      response.value.status == 404 and not be["refresh_calls"], _status(page))
            finally:
                with arb._lock:
                    lane.opps.update(removed)
            choose()
            stale = page.context.new_page()
            stale.goto(be["page"])
            stale.get_by_role("button", name="Načítať príležitosti").click()
            _wait_status(stale, "Hľadanie")
            stale.locator(_PICKER).select_option(index=1)
            picker.select_option(index=1)
            check("Overiť povolené po výbere",
                  page.get_by_role("button", name="Overiť kurzy").is_enabled())
            posts_before = len(posts("/api/arb/revalidate"))
            calls_before = len(be["refresh_calls"])
            clock.t += 5
            page.get_by_role("button", name="Overiť kurzy").click()
            page.wait_for_function(
                """() => { const el = document.querySelector("[role='status']");
                            return el && el.textContent !== '' && !el.textContent.includes('Čakám'); }""",
                timeout=20_000)
            status_text = _status(page)
            rev_posts = posts("/api/arb/revalidate")
            check("Overiť: presne 1 nový POST /api/arb/revalidate",
                  len(rev_posts) == posts_before + 1, str(rev_posts))
            sent_ok = False
            if rev_posts:
                try:
                    sent = json.loads(rev_posts[-1]["post"] or "{}")
                    sent_ok = sent.get("key") == native_key and sent.get("key") != sig
                except Exception:
                    sent_ok = False
            check("POST body: natívny key (nie sig)", sent_ok,
                  rev_posts[-1]["post"] if rev_posts else "")
            new_calls = be["refresh_calls"][calls_before:]
            check("refresh: presné selection_ids m1:h + m1:a",
                  sorted(tuple(c.get("selection_ids") or ()) for c in new_calls)
                  == [("m1:a",), ("m1:h",)]
                  and {c["fixture_id"] for c in new_calls} == {"f1", "f2"}
                  and all(c["market_ids"] == ["m1"] for c in new_calls), str(new_calls))
            check("status PRESNE retired receipt (nie confirmed)",
                  status_text == _RETIRED, status_text)
            st = arb.state()
            row = next((o for o in st["opportunities"] if o["key"] == native_key), None)
            rv = (row or {}).get("revalidation") or {}
            check("backend: estimated + observed_profit, confirmed_profit None",
                  rv.get("status") == "estimated" and rv.get("confirmed_profit") is None
                  and (rv.get("observed_profit") is not None or rv.get("estimated_profit") is not None),
                  str({k: rv.get(k) for k in ("status", "reason", "observed_profit", "estimated_profit", "quotes_fresh")}))
            check_same_origin("verify")

            # Druhá karta má ešte pôvodný výber. Preflight musí odmietnuť mutáciu.
            posts_before = len(posts("/api/arb/revalidate"))
            calls_before = len(be["refresh_calls"])
            stale.get_by_role("button", name="Overiť kurzy").click()
            _wait_status(stale, "Príležitosť sa zmenila")
            stale.close()
            check("mismatch: žiaden nový POST ani refresh",
                  len(posts("/api/arb/revalidate")) == posts_before
                  and len(be["refresh_calls"]) == calls_before)
            check_same_origin("mismatch")

            # 6) Stop / Start
            page.get_by_role("button", name="Zastaviť hľadanie").click()
            _wait_status(page, "Hľadanie zastavené")
            check("po Stop: running False", arb.state()["running"] is False)
            check("po Stop: Overiť disabled (žiadny výber)",
                  page.get_by_role("button", name="Overiť kurzy").is_disabled())
            page.get_by_role("button", name="Spustiť hľadanie").click()
            _wait_status(page, "Hľadanie spustené")
            check("po Start: running True", arb.state()["running"] is True)

            # 7) teardown
            page.evaluate("() => { if (window.__teardown) window.__teardown(); }")
            page.wait_for_timeout(200)
            check("teardown: panel odstránený",
                  page.locator("section[aria-label='Ovládanie pôvodného Inspectora']").count() == 0)
            check_same_origin("teardown")
            browser.close()
    finally:
        be["shutdown"]()

    failed = [c for c in checks if not c[1]]
    print(f"\narb_controls browser: {len(checks) - len(failed)}/{len(checks)} prešlo"
          + (f", zlyhali: {[f[0] for f in failed]}" if failed else " ✅"))
    return 1 if failed else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--chrome", default=None,
                    help="Cesta na Chrome (inak SUREBET_TEST_CHROME / systémový Chrome / Playwright bundle)")
    a = ap.parse_args()
    return run(_chrome_path(a.chrome))


if __name__ == "__main__":
    raise SystemExit(main())
