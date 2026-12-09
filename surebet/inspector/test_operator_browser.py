"""OPT-IN real-Chrome regression for the default-off `/operator` page.

Real production `make_server` (same host:port) with the existing
`register_review_routes` + `register_outage_routes`, disposable temp fixtures.
No proxy, no second server, no production state:

1. disabled (`operator_origin=None`): `/operator` is 404, `/` is preserved;
2. foreign origin, two distinct layers:
   a. server configured for a different origin: the exact Host check rejects
      the document itself with 403 (concrete, not 200-or-403);
   b. browser refusal path: a test-only route serves the same operator page
      with a mismatched `data-operator-origin` body attribute, so the
      document loads but operator.js refuses before any hook mounts/fetches;
3. correct origin: all three mounts (`#operator-arb`, `#operator-review`,
   `#operator-outage`) appear exactly once, no duplicates on lifecycle
   re-dispatch, `pagehide` cleanup clears the roots, persisted `pageshow`
   (bfcache) re-mounts exactly once;
4. `/` (original Inspector shell) unchanged in every mode.

Run (opt-in only, never part of the default suite):
    cd <repo> && python3 -m surebet.inspector.test_operator_browser [--chrome PATH]
"""
from __future__ import annotations

import argparse
import html
import os
import shutil
import socket
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_CHECKS: list[tuple[str, bool, str]] = []
_REFUSED = "Ovládanie je dostupné len na autorizovanom pôvodnom Inspectore."


def check(name: str, ok: bool, detail: str = "") -> None:
    _CHECKS.append((name, bool(ok), detail))
    print(f"{'ok' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not ok else ""), flush=True)


class _Clock:
    def __init__(self, t: float = 1_760_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def _chrome_path(explicit: str | None) -> str | None:
    if explicit:
        return explicit
    if os.environ.get("SUREBET_TEST_CHROME"):
        return os.environ["SUREBET_TEST_CHROME"]
    system = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    return str(system) if system.exists() else None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def _backend(*, td: Path, clock: _Clock, operator_origin: str | None):
    """Real Hub + ArbSearch + make_server with review & outage routes, one port."""
    from surebet import match_store
    from surebet.inspector.arb import ArbSearch
    from surebet.inspector.hub import Hub
    from surebet.inspector.outages import OutageMonitor, register_outage_routes
    from surebet.inspector.server import OPERATOR_PAGE, RouteRegistry, make_server
    from surebet.review_queue import ReviewQueue, register_review_routes

    td.mkdir(parents=True, exist_ok=True)
    reg = str(td / "reg.sqlite3")
    match_store.MatchStore(reg).close()
    rq = ReviewQueue(td / "rq.sqlite3", registry_path=reg)
    hub = Hub([], {}, clock=clock, history_dir=str(td / "hist"))
    arb = ArbSearch(hub, clock=clock, review_queue=rq, registry_path=reg)
    outage = OutageMonitor(hub, state_path=td / "outages.json", clock=clock, max_history=10)
    routes = RouteRegistry()
    register_review_routes(routes, rq, registry_path=reg)
    register_outage_routes(routes, outage)
    port = _free_port()
    # None stays None (default-off). Enabled/foreign callers pass a concrete
    # origin string; because the port is only known here, the "correct origin"
    # case below also accepts the server's canonical self-origin by passing
    # the sentinel "__SELF__" (resolved to this server's actual origin).
    origin = f"http://127.0.0.1:{port}" if operator_origin == "__SELF__" else operator_origin
    if operator_origin == "__REFUSAL__":
        # Test-only surface: the server is configured for its own origin (so
        # /operator/* assets pass the Host check), but this extra page carries
        # a mismatched data-operator-origin. operator.js's own
        # `location.origin !== ORIGIN` refusal is then what stops every hook.
        origin = f"http://127.0.0.1:{port}"
        foreign = f"http://127.0.0.1:{_free_port()}"
        def _refusal_page(_q, _headers=None):
            page = OPERATOR_PAGE.replace("__OPERATOR_ORIGIN__", html.escape(foreign, quote=True))
            return 200, page.encode(), "text/html; charset=utf-8", {}
        routes.add_get("/api/__operator_refusal__", _refusal_page)
    srv = make_server(hub, arb, "127.0.0.1", port, routes=routes, operator_origin=origin)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    # One real ACCESS-STOP incident so the outage mount renders an ack button.
    outage.evaluate(sources_override=[],
                    ops_override={"tipos": {"access_stopped": True, "blocked": True}})
    try:
        yield {"origin": f"http://127.0.0.1:{port}", "outage": outage, "rq": rq}
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)
        hub.close()


def _get(url: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def _text(page, selector: str) -> str:
    loc = page.locator(selector)
    return loc.first.inner_text().strip() if loc.count() else ""


def run(chrome: str | None) -> int:
    from playwright.sync_api import expect, sync_playwright

    base = Path(tempfile.mkdtemp(prefix="operator-browser-"))
    clock = _Clock()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=chrome)
        page = browser.new_page()
        page.set_default_timeout(5000)
        posts: list[str] = []
        page.on("request", lambda r: posts.append(r.method + " " + r.url) if r.method == "POST" else None)
        try:
            # --- disabled: no /operator, / preserved -------------------------
            with _backend(td=base / "off", clock=clock, operator_origin=None) as be:
                check("disabled: GET /operator -> 404", _get(be["origin"] + "/operator")[0] == 404)
                check("disabled: GET / -> 200 (shell preserved)", _get(be["origin"] + "/")[0] == 200)
                page.goto(be["origin"] + "/operator")
                check("disabled: no operator roots rendered",
                      page.locator("#operator-arb, #operator-review, #operator-outage").count() == 0)

            # --- foreign origin, server layer: configured for another port --
            # The exact Host check rejects the document itself: concrete 403.
            posts.clear()
            with _backend(td=base / "foreign", clock=clock,
                          operator_origin=f"http://127.0.0.1:{_free_port()}") as be:
                resp = page.goto(be["origin"] + "/operator")
                check("foreign(server): GET /operator -> 403",
                      resp is not None and resp.status == 403, str(resp and resp.status))
                check("foreign(server): no POST mutations issued",
                      not posts, "; ".join(posts[:3]))
                check("foreign(server): / preserved", _get(be["origin"] + "/")[0] == 200)

            # --- foreign origin, browser layer: mismatched data attribute --
            # Server configured for its own origin (assets pass), but the page
            # carries a foreign data-operator-origin, so operator.js itself
            # refuses before any hook mounts or fetches (POST-free).
            posts.clear()
            with _backend(td=base / "refusal", clock=clock, operator_origin="__REFUSAL__") as be:
                resp = page.goto(be["origin"] + "/api/__operator_refusal__")
                page.wait_for_timeout(700)
                check("foreign(browser): refusal page -> 200",
                      resp is not None and resp.status == 200, str(resp and resp.status))
                check("foreign(browser): exact refusal text in arb root",
                      _text(page, "#operator-arb") == _REFUSED, _text(page, "#operator-arb")[:80])
                check("foreign(browser): no arb controls mounted",
                      page.locator("#operator-arb select, #operator-arb button").count() == 0)
                check("foreign(browser): review mount empty (no queue UI)",
                      page.locator("#operator-review #rq-reload").count() == 0)
                check("foreign(browser): outage mount has no ack button",
                      page.locator("#operator-outage [data-outage-ack]").count() == 0)
                check("foreign(browser): no POST mutations issued",
                      not posts, "; ".join(posts[:3]))
                check("foreign(browser): / preserved", _get(be["origin"] + "/")[0] == 200)

            # --- correct origin: all three mounts, once, cleaned up ----------
            with _backend(td=base / "on", clock=clock, operator_origin="__SELF__") as be:
                posts.clear()
                resp = page.goto(be["origin"] + "/operator")
                check("correct: GET /operator -> 200", resp is not None and resp.status == 200,
                      str(resp and resp.status))
                expect(page.locator("#operator-arb section[aria-label='Ovládanie pôvodného Inspectora']")).to_have_count(1)
                expect(page.locator("#operator-review #rq-reload")).to_have_count(1)
                expect(page.locator("#operator-outage")).to_contain_text("ACCESS-STOP")
                check("correct: exactly one outage ack button",
                      page.locator("#operator-outage [data-outage-ack]").count() == 1)
                check("correct: review loaded without error banner",
                      page.locator("#operator-review .banner.bad").count() == 0)
                check("correct: no POST before any click", not posts, "; ".join(posts[:3]))

                page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: false}))")
                page.wait_for_timeout(300)
                check("no duplicates: non-persisted pageshow keeps single arb mount",
                      page.locator("#operator-arb section[aria-label]").count() == 1)
                check("no duplicates: non-persisted pageshow keeps single review mount",
                      page.locator("#operator-review #rq-reload").count() == 1)

                page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide'))")
                page.wait_for_timeout(300)
                check("cleanup: arb root cleared on pagehide",
                      _text(page, "#operator-arb") == "")
                check("cleanup: review root cleared on pagehide",
                      page.locator("#operator-review #rq-reload").count() == 0)
                check("cleanup: outage root cleared on pagehide",
                      page.locator("#operator-outage [data-outage-ack]").count() == 0)

                page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")
                expect(page.locator("#operator-arb section[aria-label]")).to_have_count(1)
                expect(page.locator("#operator-review #rq-reload")).to_have_count(1)
                page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")
                page.wait_for_timeout(300)
                check("bfcache: repeated persisted pageshow does not duplicate",
                      page.locator("#operator-arb section[aria-label]").count() == 1
                      and page.locator("#operator-review #rq-reload").count() == 1)
                check("correct: / preserved after lifecycle", _get(be["origin"] + "/")[0] == 200)
        finally:
            browser.close()

    shutil.rmtree(base, ignore_errors=True)
    failed = [c for c in _CHECKS if not c[1]]
    print(f"\n{len(_CHECKS) - len(failed)}/{len(_CHECKS)} checks passed")
    return 1 if failed else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--chrome", default=None,
                    help="Chrome executable (default: $SUREBET_TEST_CHROME, system Chrome, Playwright bundle)")
    a = ap.parse_args()
    return run(_chrome_path(a.chrome))


if __name__ == "__main__":
    raise SystemExit(main())
