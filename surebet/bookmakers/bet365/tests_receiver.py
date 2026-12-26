"""Loopback a pôvod požiadaviek sa overujú na skutočnom HTTP serveri."""
from __future__ import annotations

from http.client import HTTPConnection
import json
import os
import threading
from urllib.parse import urlencode

import requests

from ...ingestion import vectors, wire
from ...ingestion.contract import (DELTA, MATCH, OPEN, REGULATION, SNAPSHOT, SUSPENDED, WINNER, Batch, Coverage, Fixture,
                                   Health, Market, Selection, Semantics, batch_problems, to_json)
from .hub_source import HubSource
from .receiver import MAX_BODY, make_server


def test_receiver_rejects_web_origins_rebinding_and_invalid_payloads():
    extension = "a" * 32
    server = make_server(HubSource(), port=0, extension_ids=frozenset({extension}))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        cases = (
            ({}, b"{}", 403),
            ({"Origin": "https://www.bet365.com"}, b"{}", 403),
            ({"Origin": "chrome-extension://" + "b" * 32}, b"{}", 403),
            ({"Host": "attacker.invalid"}, b"{}", 403),
            ({"Content-Type": "text/plain"}, b"{}", 415),
            ({"Content-Length": str(MAX_BODY + 1)}, b"{}", 413),
            ({}, b"[]", 400),
            ({}, b"{", 400),
        )
        for overrides, body, expected in cases:
            headers = {"Origin": "chrome-extension://" + extension, "Content-Type": "application/json"}
            if expected == 403 and not overrides:
                headers.pop("Origin")
            headers.update(overrides)
            connection = HTTPConnection("127.0.0.1", port, timeout=2)
            try:
                connection.request("POST", "/ingest", body, headers)
                response = connection.getresponse()
                assert response.status == expected, (overrides, response.status)
                response.read()
            finally:
                connection.close()
        connection = HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            connection.request("GET", "/odds/v1/sources", headers={"Host": "attacker.invalid"})
            response = connection.getresponse()
            assert response.status == 403
            response.read()
        finally:
            connection.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_receiver_cannot_bind_public_interface():
    try:
        make_server(HubSource(), host="0.0.0.0", port=0)
    except ValueError:
        pass
    else:
        raise AssertionError("receiver nesmie vystaviť neautentifikovaný ingest do siete")


def test_second_receiver_on_the_same_host_exits_before_binding():
    import subprocess
    import sys
    import tempfile
    from pathlib import Path

    root = str(Path(__file__).resolve().parents[3])
    locks_dir = tempfile.mkdtemp()
    env = {**os.environ, "INGEST_LOCK_DIR": locks_dir, "PYTHONPATH": root}
    code = ("import time; from surebet.bookmakers.bet365.receiver import hold_locks; hold_locks(); "
            "print('held', flush=True); time.sleep(60)")
    first = subprocess.Popen([sys.executable, "-c", code], cwd=root, env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        line = first.stdout.readline()
        assert line.strip() == "held", (line, first.stderr.read())
        for name in ("Bet365-live.lock", "Bet365-prematch.lock"):
            assert (Path(locks_dir) / name).exists(), name
        second = subprocess.run([sys.executable, "-c", code], cwd=root, env=env,
                                capture_output=True, text=True, timeout=30)
        assert second.returncode != 0
        assert "producent už beží" in second.stderr, second.stderr
    finally:
        first.kill()
        first.wait(timeout=10)


def test_sigterm_stops_the_http_server():
    import signal
    import subprocess
    import sys
    from pathlib import Path

    root = str(Path(__file__).resolve().parents[3])
    env = {**os.environ, "INGEST_LOCK_DIR": "", "PYTHONPATH": root}
    code = ("from surebet.bookmakers.bet365.receiver import main; "
            "raise SystemExit(main(['--port', '0']))")
    proc = subprocess.Popen([sys.executable, "-c", code], cwd=root, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        line = proc.stderr.readline()
        assert "Bet365 receiver" in line, line
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=20) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)


NOW = 1_800_000_000.0
EXPORT = "/odds/v1/changes"
PARAMS = {"bookmaker": "Bet365", "source": "prematch", "epoch": "", "after": "", "mc": "1"}


def _market(mid: str, home, draw, away, *, status: str = OPEN, extra=None) -> Market:
    return Market(mid, "1X2", (
        Selection(f"{mid}-1", "1", home, role="home"),
        Selection(f"{mid}-x", "X", draw, role="draw", extra={} if extra is None else extra),
        Selection(f"{mid}-2", "2", away, role="away"),
    ), type_id="1x2", status=status, semantics=Semantics(WINNER, 3, MATCH, REGULATION),
        observed_at=NOW, transport="browser", extra={} if extra is None else extra)


def _snapshot(source: str = "prematch") -> Batch:
    """Snímka s pozastaveným trhom, chýbajúcim kurzom a natívnymi `extra` – práve to musí prežiť prúd."""
    fixtures = tuple(
        Fixture(f"1{i:06d}", f"Home {i} - Away {i}", "football", confirmed_at=NOW, max_age=30.0,
                markets=(
                    _market(f"m{i}a", 2.05, 3.4, 3.6, extra={"label": "Víťaz zápasu"}),
                    _market(f"m{i}b", 1.95, None, 4.1, status=SUSPENDED, extra={"frozen": True}),
                ),
                sport="soccer", competition="Liga", home=f"Home {i}", away=f"Away {i}",
                start=NOW + 3600.0, observed_at=NOW, url=f"https://www.bet365.com/#/AC/B1/C1/E{i}/",
                refs={"bet365": f"1{i:06d}"}, extra={"source": "coupon"})
        for i in (1, 2))
    return Batch("Bet365", source, "b1", 1, SNAPSHOT, NOW, Health(True, "connected", (), 30.0),
                 fixtures=fixtures, coverage=Coverage({"fixtures": 2}, {}, True, ()))


class _ExportSource:
    """Minimálny zdroj pre `HubExport.pump()`: jedna stála snímka, žiadne uvoľnené zdroje."""

    def __init__(self, source: str = "prematch"):
        self.source = source
        self.now = NOW
        self.batch = _snapshot(source)
        self.clock = lambda: self.now
        self.lock = threading.Lock()

    def collect(self):
        return [self.batch]

    def resync(self, name):
        pass

    def forget_released(self, now):
        return ()

    def status(self):
        return {"bookmaker": "Bet365"}


def _serve(extension: str, source: str = "prematch"):
    server = make_server(_ExportSource(source), port=0, extension_ids=frozenset({extension}))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{server.server_address[1]}"


def test_export_streams_the_batch_and_keeps_cors_headers():
    """Prúdový export dá čitateľovi ten istý dokument a rovnaké hlavičky ako materializovaná cesta."""
    extension = "c" * 32
    origin = "chrome-extension://" + extension
    assert batch_problems(_snapshot()) == []
    server, thread, base = _serve(extension)
    try:
        plain = requests.get(base + EXPORT, params=PARAMS, headers={"Origin": origin}, timeout=5)
        assert plain.headers["Content-Type"] == "application/json; charset=utf-8"
        assert plain.headers["Content-Length"] == str(len(plain.content))
        assert b'"bookmaker": "Bet365"' in plain.content   # plain klient zostáva na pôvodnom json.dumps
        assert plain.headers["Cache-Control"] == "no-store"
        assert plain.headers["X-Content-Type-Options"] == "nosniff"
        assert plain.headers["Access-Control-Allow-Origin"] == origin
        assert plain.headers["Vary"] == "Origin"
        document = plain.json()                     # pôvodný celotelový dokument pre starého čitateľa
        assert document["bookmaker"] == "Bet365" and document["kind"] == SNAPSHOT
        assert document["fixtures"] == to_json(_snapshot())["fixtures"]   # natívne dáta bez zmien

        with requests.get(base + EXPORT, params=PARAMS, timeout=5, stream=True,
                          headers={"Origin": origin, "Accept": wire.STREAM_MEDIA}) as stream:
            assert stream.headers["Content-Type"] == wire.STREAM_MEDIA + "; charset=utf-8"
            assert stream.headers["Cache-Control"] == "no-store"
            assert stream.headers["X-Content-Type-Options"] == "nosniff"
            assert stream.headers["Access-Control-Allow-Origin"] == origin
            assert stream.headers["Vary"] == "Origin"
            assert "Content-Length" not in stream.headers      # dĺžka prúdu nie je známa vopred
            streamed, size = wire.decode_changes(stream)
        assert to_json(streamed) == document
        assert size < len(plain.content)                        # kompaktný prúd bez predvolených polí

        cache: dict = {}                                       # scanner: vektory trhov nad tým istým exportom
        for _ in (1, 2):
            batch, _size = wire.read_changes(requests, base + EXPORT, PARAMS, {}, 5.0,
                                             reader="scanner", cache=cache)
            assert to_json(batch) == document

        connection = HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
        try:                        # vektorová odpoveď nesie tie isté hlavičky ako celotelová
            connection.request("GET", EXPORT + "?" + urlencode(PARAMS),
                               headers={"Origin": origin, "Accept": wire.STREAM_MEDIA,
                                        vectors.HEADER: "scanner:-"})
            response = connection.getresponse()
            assert response.status == 200
            assert response.getheader("Content-Type") == vectors.MEDIA
            assert response.getheader("X-Content-Type-Options") == "nosniff"
            assert response.getheader("Access-Control-Allow-Origin") == origin
            assert response.getheader("Vary") == "Origin"
            response.read()
        finally:
            connection.close()

        foreign = requests.get(base + EXPORT, params=PARAMS, timeout=5,
                               headers={"Origin": "https://www.bet365.com"})
        assert foreign.json() == document
        assert "Access-Control-Allow-Origin" not in foreign.headers
        assert "Vary" not in foreign.headers
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_export_stream_ends_only_on_the_closing_null():
    """Prúd musí mať obálku, jeden zápas na riadok a záverečné `null` – inak by ho čitateľ neprijal."""
    extension = "d" * 32
    server, thread, _base = _serve(extension)
    try:
        connection = HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
        try:
            connection.request("GET", EXPORT + "?" + urlencode(PARAMS),
                               headers={"Accept": wire.STREAM_MEDIA})
            response = connection.getresponse()
            assert response.status == 200
            assert response.getheader("Connection") == "close"
            raw = response.read()
        finally:
            connection.close()
        lines = raw.splitlines()
        assert lines[-1] == b"null" and len(lines) == 4, lines     # obálka + dva zápasy + koniec
        assert "fixtures" not in json.loads(lines[0])             # zápasy idú po jednom, nie v obálke
        assert [json.loads(line)["id"] for line in lines[1:-1]] == ["1000001", "1000002"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_export_stream_is_only_for_negotiated_prematch():
    extension = "e" * 32
    source = "capture-1:prematch"
    params = {**PARAMS, "source": source}
    server, thread, base = _serve(extension, source)
    try:
        with requests.get(base + EXPORT, params=params, timeout=5, stream=True,
                          headers={"Accept": wire.STREAM_MEDIA}) as response:
            assert response.headers["Content-Type"] == wire.STREAM_MEDIA + "; charset=utf-8"
            batch, _size = wire.decode_changes(response)
            assert batch.source == source
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    source = "capture-1:live"
    params = {**PARAMS, "source": source}
    server, thread, base = _serve(extension, source)
    try:
        response = requests.get(base + EXPORT, params=params, timeout=5,
                                headers={"Accept": wire.STREAM_MEDIA, vectors.HEADER: "scanner:-"})
        assert response.headers["Content-Type"] == "application/json; charset=utf-8"
        assert response.headers["Content-Length"] == str(len(response.content))
        assert b'"bookmaker": "Bet365"' in response.content
        document = response.json()
        assert document["source"] == source
        assert document["fixtures"] == to_json(_snapshot(source))["fixtures"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_export_rejects_non_finite_json_on_stream_and_vector():
    from dataclasses import replace

    from ...ingestion import contract as contract_module

    state = _ExportSource()
    fixture = state.batch.fixtures[0]
    state.batch = replace(state.batch, fixtures=(
        replace(fixture, extra={"bad": float("nan")}),) + state.batch.fixtures[1:])
    for encode in (lambda: b"".join(contract_module.iter_json(state.batch, framed=True)),
                   lambda: b"".join(vectors.encode(state.batch, {}))):
        try:
            encode()
        except ValueError:
            pass
        else:
            raise AssertionError("non-finite JSON nesmie byť serializovaný")

    extension = "0" * 32
    server = make_server(state, port=0, extension_ids=frozenset({extension}))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def raw(headers):
        try:
            with requests.get(base + EXPORT, params=PARAMS, headers=headers,
                              timeout=5, stream=True) as response:
                return response.content
        except requests.RequestException:
            return b""

    try:
        for headers in ({"Accept": wire.STREAM_MEDIA},
                        {"Accept": wire.STREAM_MEDIA, vectors.HEADER: "scanner:-"}):
            body = raw(headers)
            assert b"NaN" not in body and b"Infinity" not in body
            assert not body.endswith(b"null\n"), body[-120:]
        assert server._vector_slots == {}, server._vector_slots
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_stream_timeout_has_no_terminal_null_or_retained_slot():
    import socket

    state = _ExportSource()
    server = make_server(state, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    original_encode, original_iter = vectors.encode, wire.iter_json

    def timeout_encode(batch, basis):
        yield next(original_encode(batch, basis))
        raise socket.timeout()

    def timeout_iter(batch, *, framed=False):
        yield next(original_iter(batch, framed=framed))
        raise socket.timeout()

    def raw(headers):
        try:
            with requests.get(base + EXPORT, params=PARAMS, headers=headers,
                              timeout=5, stream=True) as response:
                return response.content
        except requests.RequestException:
            return b""

    vectors.encode, wire.iter_json = timeout_encode, timeout_iter
    try:
        for headers in ({"Accept": wire.STREAM_MEDIA},
                        {"Accept": wire.STREAM_MEDIA, vectors.HEADER: "scanner:-"}):
            body = raw(headers)
            assert not body.endswith(b"null\n"), body[-120:]
        assert server._vector_slots == {}, server._vector_slots
    finally:
        vectors.encode, wire.iter_json = original_encode, original_iter
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_export_vector_delta_round_trip_advances_cursor():
    from dataclasses import replace

    extension = "f" * 32
    source = "capture-1:prematch"
    state = _ExportSource(source)
    producer = state.batch
    server = make_server(state, port=0, extension_ids=frozenset({extension}))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    params = {**PARAMS, "source": source}
    cache: dict = {}

    class RecordingHttp:
        def __init__(self):
            self.vector_bases = []

        def get(self, *args, **kwargs):
            response = requests.get(*args, **kwargs)
            self.vector_bases.append(response.headers.get(vectors.HEADER, "").partition(":")[0])
            return response

    http = RecordingHttp()
    try:
        first, _size = wire.read_changes(http, base + EXPORT, params, {}, 5.0,
                                         reader="scanner", cache=cache)
        assert first.kind == SNAPSHOT
        first_token = cache[(params["bookmaker"], params["source"])][3]
        params["epoch"] = first.epoch
        params["after"] = first.seq       # RemoteAdapter drží store kurzor ako int, nie ako query string.

        fixture = first.fixtures[0]
        market = fixture.markets[0]
        selection = market.selections[0]
        changed_market = replace(
            market,
            selections=(replace(selection, price=selection.price + 0.11),) + market.selections[1:],
            observed_at=NOW + 2, confirmed_at=NOW + 2)
        changed = replace(fixture, confirmed_at=NOW + 2, observed_at=NOW + 2,
                          markets=(changed_market,) + fixture.markets[1:])
        state.now = NOW + 2
        state.batch = Batch("Bet365", source, producer.epoch, producer.seq + 1, DELTA, NOW + 2, producer.health,
                            after=producer.seq, fixtures=(changed,), coverage=producer.coverage)

        second, _size = wire.read_changes(http, base + EXPORT, params, {}, 5.0,
                                          reader="scanner", cache=cache)
        assert second.kind == DELTA
        assert second.epoch == first.epoch and second.after == first.seq and second.seq > first.seq
        assert to_json(second)["fixtures"] == to_json(state.batch)["fixtures"]
        assert http.vector_bases == ["-", first_token]   # DELTA skutočne použila basis z prvej odpovede.
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def run():
    tests = [fn for name, fn in sorted(globals().items()) if name.startswith("test_")]
    for fn in tests:
        fn()
    print(f"Bet365 receiver: OK – {len(tests)} testy hranice dôvery a exportu")


if __name__ == "__main__":
    run()
