"""Offline regresie spoločných poistiek: python tools/test_odds_lab_native.py."""
from requests import Request, RequestException, Response, Session
from requests.adapters import HTTPAdapter

from odds_lab_native import Window, guard_http, guard_ws


class Refusal:
    def stream(self, *args, **kwargs):
        raise AssertionError("Nečítaj telo odmietnutej HTTP odpovede.")

    def close(self):
        pass


class Stub(HTTPAdapter):
    def __init__(self, status, headers):
        super().__init__()
        self.status, self.headers = status, headers
        self.calls = []

    def send(self, request, **kw):
        self.calls.append(request.path_url)
        response = Response()
        response.status_code = self.status
        response.headers.update(self.headers)
        if self.status != 200 or self.headers:
            response.raw = Refusal()
        else:
            response._content, response._content_consumed = b"{}", True
        return response


def http(window, lane, routes, status=200, headers=None):
    session, transport = Session(), Stub(status, headers or {})
    session.mount("https://", transport)
    guard_http(window, session, lane, routes)
    return session, transport.calls


def denied(call):
    try:
        call()
    except RequestException:
        return
    raise AssertionError("Poistka dovolila ďalší prenos")


def run():
    url = "https://odds.invalid/read"
    get = Request("GET", url).prepare()
    routes = (("GET", "odds.invalid", "/read"),)
    for status, headers in ((302, {"Location": url}), (401, {}), (403, {}), (429, {}), (503, {}),
                            (200, {"Content-Type": "text/html"}), (200, {"cf-mitigated": "challenge"})):
        window = Window(60, 3, {"prematch": 0, "live": 0})
        pre, pre_calls = http(window, "prematch", routes, status, headers)
        live, live_calls = http(window, "live", routes)
        denied(lambda: pre.send(get, allow_redirects=True, stream=True))
        denied(lambda: live.send(get))
        assert pre_calls == ["/read"] and not live_calls

    for seconds, method, target in ((0, "GET", url), (60, "POST", url),
                                    (60, "GET", "https://odds.invalid:444/read"),
                                    (60, "GET", "https://odds.invalid/write")):
        window = Window(seconds, 3, {"live": 0})
        live, live_calls = http(window, "live", routes)
        denied(lambda: live.send(Request(method, target).prepare()))
        assert not live_calls

    window = Window(60, 2, {"prematch": 0, "live": 0})
    pre, pre_calls = http(window, "prematch", routes)
    live, live_calls = http(window, "live", routes)
    pre.send(get)
    live.send(get)
    denied(lambda: pre.send(get))
    assert pre_calls == live_calls == ["/read"]

    ws_url = "wss://odds.invalid/socket"
    window = Window(60, 10, {})
    attempts = []
    dial = guard_ws(window, lambda url, **kw: attempts.append((url, kw)), "odds.invalid", "/socket")
    dial(ws_url)
    denied(lambda: dial(ws_url))
    assert attempts == [(ws_url, {"redirect_limit": 0})]


if __name__ == "__main__":
    run()
    print("OK: refusal across lanes, input scope, deadline, budget, single WS")
