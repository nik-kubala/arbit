"""Natívne potvrdenie, strata kontinuity a skutočná exportná cesta."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from ...ingestion.store import OddsStore
from ...ingestion.testkit import prices, pump
from .hub_source import EXPORT_GRACE, HubExport, HubSource
from .tests_mapping import load, response


@dataclass
class Clock:
    now: float = 1000.0

    def __call__(self):
        return self.now


def setup(now=1000.0, raw=None):
    clock = Clock(now)
    hub = HubSource(clock=clock)
    sequence = [0]

    def send(kind, **values):
        clock.now += 0.1
        sequence[0] += 1
        msg = dict(seq=sequence[0], at=clock.now, tab=7, generation=1, type=kind)
        msg.update(values)
        payload = dict(protocol="bet365-capture/1", client="test-client", instance="test-instance", messages=[msg])
        assert hub.accept(payload)["ack"] == sequence[0]
        return payload

    send("start")
    coupon = raw or response("prematch", "/coupon")["data"]
    send("http", path="/contentdata/matchbettingcontentapi/coupon", data=coupon, request_at=clock.now + 0.05)
    send("socket_open", socket="s1")
    return clock, hub, send


def confirm(send, socket="s1", count=3):
    frames = [frame for record in load("prematch") if record["type"] == "ws"
              for frame in record["data"].split("\x08")]
    for sid in ("148397563", "148397566", "148397567")[:count]:
        send("ws", socket=socket, data=next(frame for frame in frames
             if frame.startswith(f"\x14PM202407734-{sid}\x01")))


def test_cached_http_is_never_exported_and_native_pm_replaces_prices():
    clock, hub, send = setup()
    store = OddsStore(clock=clock)
    pump(hub, store)
    assert prices(store, "Bet365", False, clock()) == {}
    confirm(send)
    pump(hub, store)
    assert prices(store, "Bet365", False, clock())["202407734"]["h2h"] == {
        "home": 7.0, "draw": 5.5, "away": 1.38}


def test_missing_pm_selection_never_falls_back_to_http():
    clock, hub, send = setup()
    confirm(send, count=2)
    store = OddsStore(clock=clock)
    pump(hub, store)
    actual = prices(store, "Bet365", False, clock()).get("202407734", {}).get("h2h", {})
    assert "away" not in actual
    assert 1.42 not in actual.values()


def test_heartbeat_and_duplicate_delivery_do_not_renew_prices():
    clock, hub, send = setup()
    confirm(send)
    duplicate = send("contact")
    clock.now += 31
    assert hub.accept(duplicate)["ack"] == duplicate["messages"][-1]["seq"]
    send("ws", socket="s1", data="\x15__time\x01U|TI=20261117140500000;|")
    send("contact")
    store = OddsStore(clock=clock)
    pump(hub, store)
    assert prices(store, "Bet365", False, clock()) == {}


def test_disconnect_requires_snapshot_on_the_new_physical_socket():
    clock, hub, send = setup()
    confirm(send)
    send("socket_closed", socket="s1")
    store = OddsStore(clock=clock)
    pump(hub, store)
    assert prices(store, "Bet365", False, clock()) == {}
    send("socket_open", socket="s2")
    send("ws", socket="s2", data="\x15PM202407734-148397563\x01U|OD=9/1;DO=10;SU=0;|")
    pump(hub, store)
    assert prices(store, "Bet365", False, clock()) == {}
    confirm(send, socket="s2")
    pump(hub, store)
    assert prices(store, "Bet365", False, clock())["202407734"]["h2h"]["home"] == 7


def test_capture_gap_rejects_delayed_pre_loss_http_and_old_snapshot():
    clock, hub, send = setup()
    confirm(send)
    old_request = clock()
    send("gap")
    send("http", path="/contentdata/matchbettingcontentapi/coupon", data=response("prematch", "/coupon")["data"], request_at=old_request)
    confirm(send)
    store = OddsStore(clock=clock)
    pump(hub, store)
    assert prices(store, "Bet365", False, clock()) == {}
    send("http", path="/contentdata/matchbettingcontentapi/coupon", data=response("prematch", "/coupon")["data"], request_at=clock.now + 0.05)
    confirm(send)
    pump(hub, store)
    assert prices(store, "Bet365", False, clock())["202407734"]["h2h"]["home"] == 7


def test_native_suspension_and_silence_remove_engine_prices():
    clock, hub, send = setup()
    confirm(send)
    send("ws", socket="s1", data="\x15PM202407734-148397563\x01U|SU=1;|")
    store = OddsStore(clock=clock)
    pump(hub, store)
    actual = prices(store, "Bet365", False, clock()).get("202407734", {}).get("h2h", {})
    assert "home" not in actual
    clock.now += 16
    pump(hub, store)
    assert prices(store, "Bet365", False, clock()) == {}


def test_malformed_capture_invalidates_already_exportable_prices():
    for kind in ("unknown-native-operation", [], {}):
        clock, hub, send = setup()
        confirm(send)
        last = send("contact")
        bad = {**last, "messages": [{**last["messages"][0], "seq": last["messages"][0]["seq"] + 1,
                                   "type": kind}]}
        try:
            hub.accept(bad)
        except ValueError:
            pass
        else:
            raise AssertionError("neznámy protokol musí byť odmietnutý")
        store = OddsStore(clock=clock)
        pump(hub, store)
        assert prices(store, "Bet365", False, clock()) == {}


def test_sequence_gap_cannot_be_repaired_by_an_already_captured_snapshot():
    clock, hub, send = setup()
    confirm(send)
    last = send("contact")
    frame = next(r["data"] for r in load("prematch") if r["type"] == "ws" and r["data"].startswith("\x14PM"))
    delayed = {**last, "messages": [{**last["messages"][0], "seq": last["messages"][0]["seq"] + 2,
                                   "type": "ws", "socket": "s1", "data": frame}]}
    hub.accept(delayed)
    store = OddsStore(clock=clock)
    pump(hub, store)
    assert prices(store, "Bet365", False, clock()) == {}


def test_prematch_confirmation_cannot_outlive_kickoff():
    start = datetime.fromtimestamp(1002, timezone.utc).strftime("%Y%m%d%H%M%S")
    raw = response("prematch", "/coupon")["data"].replace("20261117194500", start)
    clock, hub, send = setup(raw=raw)
    confirm(send)
    store = OddsStore(clock=clock)
    pump(hub, store)
    assert prices(store, "Bet365", False, clock())["202407734"]["h2h"]["home"] == 7
    clock.now = 1003
    pump(hub, store)
    assert prices(store, "Bet365", False, clock()) == {}


def test_contact_after_silence_does_not_reanimate_prices():
    for collect_during_loss in (False, True):
        clock, hub, send = setup()
        confirm(send)
        store = OddsStore(clock=clock)
        pump(hub, store)
        clock.now += 16
        if collect_during_loss:
            pump(hub, store)
        send("contact")
        pump(hub, store)
        assert prices(store, "Bet365", False, clock()) == {}


def test_exported_source_deadline_is_original_contact_deadline():
    clock, hub, send = setup()
    confirm(send)
    deadline = clock.now + 15
    clock.now += 14
    store = OddsStore(clock=clock)
    pump(hub, store)
    source = next(s for s in store.sources() if s.source.endswith(":prematch"))
    assert abs(source.deadline - deadline) < 1e-6
    clock.now += 2
    assert prices(store, "Bet365", False, clock()) == {}


def test_fresh_confirmation_is_not_aged_by_expired_siblings():
    clock, hub, send = setup()
    confirm(send)
    store = OddsStore(clock=clock)
    for _ in range(7):
        clock.now += 4
        send("contact")
    clock.now += 3
    frame = next(frame for r in load("prematch") if r["type"] == "ws"
                 for frame in r["data"].split("\x08") if frame.startswith("\x14PM202407734-148397563\x01"))
    send("ws", socket="s1", data=frame)
    pump(hub, store)
    assert prices(store, "Bet365", False, clock())["202407734"]["h2h"] == {"home": 7.0}


def test_new_start_resets_generation_and_same_time_socket_is_registered():
    clock, hub, send = setup()
    send("navigation", generation=4)
    send("stop", generation=4)
    started = send("start", generation=1)
    send("socket_open", socket="same-time", at=started["messages"][0]["at"])
    send("http", path="/contentdata/matchbettingcontentapi/coupon", data=response("prematch", "/coupon")["data"], request_at=clock.now + 0.05)
    confirm(send, socket="same-time")
    store = OddsStore(clock=clock)
    pump(hub, store)
    assert prices(store, "Bet365", False, clock())["202407734"]["h2h"]["home"] == 7


def test_status_only_updates_do_not_renew_old_prices():
    clock, hub, send = setup()
    confirm(send)
    store = OddsStore(clock=clock)
    pump(hub, store)
    assert prices(store, "Bet365", False, clock())["202407734"]["h2h"]["home"] == 7
    topic = "\x15PM202407734-148397563\x01U|"
    send("ws", socket="s1", data=topic + "SU=1;|")
    pump(hub, store)
    assert "home" not in prices(store, "Bet365", False, clock())["202407734"]["h2h"]
    for _ in range(4):
        clock.now += 8
        send("contact")
    send("ws", socket="s1", data=topic + "SU=0;|")
    pump(hub, store)
    assert not prices(store, "Bet365", False, clock())
    send("ws", socket="s1", data=topic + "OD=3/1;|")
    pump(hub, store)
    assert prices(store, "Bet365", False, clock())["202407734"]["h2h"] == {"home": 4}


def test_recorded_live_price_updates_reach_the_store():
    clock, hub, send = setup()
    store = OddsStore(clock=clock)
    initial = next(r for r in load("hockey-live") if r["type"] == "ws" and r["data"].startswith("\x14InPlay"))
    send("ws", socket="s1", data=initial["data"])

    def selections():
        pump(hub, store)
        source = next(s for s in store.sources() if s.source.endswith(":live") and s.usable)
        fixture = next(f for f in source.fixtures if f.id == "204630463")
        return [(s.id, s.price, s.status) for m in fixture.markets for s in m.selections]

    assert selections() == [("474735786", 6.5, "open"), ("474735787", 1.1, "open")]
    for record in load("hockey-live-deltas"):
        send("ws", socket="s1", data=record["data"])
        if "L204724355-474735787_26_0\x01U|OD=9/100;" in record["data"]:
            break
    assert selections() == [("474735786", 6.75, "open"), ("474735787", 1.09, "open")]


def test_live_price_without_address_cannot_age_with_a_sibling_update():
    clock, hub, send = setup()
    store = OddsStore(clock=clock)
    initial = next(r for r in load("hockey-live") if r["type"] == "ws" and r["data"].startswith("\x14InPlay"))
    send("ws", socket="s1", data=initial["data"].replace("IT=L204724355-474735786_26_0;", ""))
    snapshot_at = clock()
    send("ws", socket="s1", data="\x15L204724355-474735787_26_0\x01U|OD=9/100;|")
    pump(hub, store)
    source = next(s for s in store.sources() if s.source.endswith(":live") and s.usable)
    market, = next(f for f in source.fixtures if f.id == "204630463").markets
    assert {s.id: s.price for s in market.selections} == {"474735786": 6.5, "474735787": 1.09}
    assert market.confirmed_at == snapshot_at


def test_access_denial_marks_sources_unusable_with_explicit_reason():
    clock, hub, send = setup()
    confirm(send)
    store = OddsStore(clock=clock)
    pump(hub, store)
    assert prices(store, "Bet365", False, clock())["202407734"]["h2h"]["home"] == 7
    send("blocked")
    pump(hub, store)
    assert prices(store, "Bet365", False, clock()) == {}
    sources = [s for s in store.sources() if s.bookmaker == "Bet365"]
    assert sources and all(not s.usable for s in sources), [(s.source, s.usable) for s in sources]
    priced = [s for s in sources if not s.source.endswith(":observed")]
    assert priced and all("blocked" in s.reasons for s in priced), [(s.source, s.reasons) for s in priced]
    assert hub.status()["views"] == [] and hub.status()["finished"][0]["state"] == "blocked"


def test_recycled_tabs_do_not_exhaust_capture_contexts():
    clock, hub, send = setup()
    confirm(send)
    sequence = [send("contact")["messages"][0]["seq"]]

    def post(tab, kind, **values):
        clock.now += 0.1
        sequence[0] += 1
        message = dict(seq=sequence[0], at=clock.now, tab=tab, generation=1, type=kind, **values)
        hub.accept(dict(protocol="bet365-capture/1", client="test-client", instance="test-instance",
                        messages=[message]))

    coupon = response("prematch", "/coupon")["data"]
    for tab in range(100, 140):            # 3 automatu karty denne recyklované = desiatky nových ID kariet
        post(tab, "start")
        post(tab, "http", path="/contentdata/matchbettingcontentapi/coupon", data=coupon,
             request_at=clock.now)
        post(tab, "stop")
    assert [v.tab for v in hub.views.values()] == [7], hub.status()   # drží len práve bežiaci zber
    assert len(hub.finished) == 40, hub.status()


def test_late_message_of_released_capture_cannot_resurrect_or_export_it():
    clock, hub, send = setup()
    confirm(send)
    export = HubExport(hub, clock)           # skutočná exportná cesta receivera, nielen vlastný store v teste
    export.pump(force=True)
    store = export.store
    assert prices(store, "Bet365", False, clock())["202407734"]["h2h"]["home"] == 7
    send("stop")
    export.pump(force=True)
    assert prices(store, "Bet365", False, clock()) == {}
    assert all("stop" in s.reasons for s in store.sources() if not s.source.endswith(":observed"))
    listed = [row["source"] for row in export.respond("/odds/v1/sources", {})[1]]
    assert any(not name.endswith(":observed") for name in listed), listed
    frame = next(frame for record in load("prematch") if record["type"] == "ws"
                 for frame in record["data"].split("\x08") if frame.startswith("\x14PM202407734-148397563\x01"))
    send("ws", socket="s1", data=frame)
    send("http", path="/contentdata/matchbettingcontentapi/coupon",
         data=response("prematch", "/coupon")["data"], request_at=clock.now + 0.05)
    export.pump(force=True)
    assert hub.status()["views"] == []
    assert prices(store, "Bet365", False, clock()) == {}
    # uvoľnený zdroj ostane v /sources, kým si ho čitateľ nevyzdvihne, potom zmizne (nezaplaví zoznam)
    clock.now += EXPORT_GRACE + 1
    export.pump(force=True)
    assert export.respond("/odds/v1/sources", {})[1] == [], export.respond("/odds/v1/sources", {})[1]


def test_vector_slots_are_bound_to_source_lifecycle_and_delayed_send():
    import threading

    import requests

    from ...ingestion import vectors, wire
    from .receiver import make_server

    clock, hub, send = setup()
    confirm(send)
    server = make_server(hub, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    entered, release = threading.Event(), threading.Event()
    delayed, errors = None, []
    original_encode = vectors.encode
    try:
        rows = requests.get(base + "/odds/v1/sources", timeout=5).json()
        source = next(row["source"] for row in rows if row["source"].endswith(":prematch"))
        params = {"bookmaker": "Bet365", "source": source, "epoch": "", "after": "", "mc": "1"}
        for reader in ("scanner", "inspector"):
            wire.read_changes(requests, base + "/odds/v1/changes", params, {}, 5.0,
                              reader=reader, cache={})
        slots = server._vector_slots
        assert len(slots) == 2, slots
        assert sum(len(value[3]) for value in slots.values()) > 0

        def slow_encode(batch, basis):
            entered.set()
            assert release.wait(5), "oneskorená odpoveď sa neuvolnila"
            yield from original_encode(batch, basis)

        def read_delayed():
            try:
                wire.read_changes(requests, base + "/odds/v1/changes", params, {}, 5.0,
                                  reader="scanner", cache={})
            except Exception as exc:  # chyba sa má objaviť v assert-e hlavného vlákna
                errors.append(exc)

        vectors.encode = slow_encode
        delayed = threading.Thread(target=read_delayed, daemon=True)
        delayed.start()
        assert entered.wait(5), "vektorová odpoveď sa nedostala do encode"
        send("stop")
        clock.now += 2
        requests.get(base + "/odds/v1/sources", timeout=5).raise_for_status()
        assert server._vector_slots == {}, server._vector_slots
        clock.now += EXPORT_GRACE + 2
        assert requests.get(base + "/odds/v1/sources", timeout=5).json() == []
        release.set()
        delayed.join(timeout=10)
        assert not delayed.is_alive()
        assert errors == [], errors
        assert server._vector_slots == {}, server._vector_slots
    finally:
        release.set()
        vectors.encode = original_encode
        if delayed is not None:
            delayed.join(timeout=10)
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_stop_delta_during_grace_does_not_recreate_vector_slot():
    import threading

    import requests

    from ...ingestion import wire
    from ...ingestion.contract import DELTA
    from .receiver import make_server

    clock, hub, send = setup()
    confirm(send)
    server = make_server(hub, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        rows = requests.get(base + "/odds/v1/sources", timeout=5).json()
        source = next(row["source"] for row in rows if row["source"].endswith(":prematch"))
        params = {"bookmaker": "Bet365", "source": source, "epoch": "", "after": "", "mc": "1"}
        cache = {}
        first, _ = wire.read_changes(requests, base + "/odds/v1/changes", params, {}, 5.0,
                                     reader="scanner", cache=cache)
        assert server._vector_slots
        params["epoch"], params["after"] = first.epoch, first.seq
        send("stop")
        clock.now += 2
        requests.get(base + "/odds/v1/sources", timeout=5).raise_for_status()
        second, _ = wire.read_changes(requests, base + "/odds/v1/changes", params, {}, 5.0,
                                      reader="scanner", cache=cache)
        assert second.kind == DELTA, second.kind
        assert not second.health.usable
        assert server._vector_slots == {}, server._vector_slots
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_stale_response_before_send_never_seeds_vector_slot():
    import threading

    import requests

    from ...ingestion import vectors, wire
    from .receiver import make_server

    def scenario(recreate):
        clock, hub, send = setup()
        confirm(send)
        server = make_server(hub, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        entered, release = threading.Event(), threading.Event()
        delayed, errors = None, []
        original_send = vectors.send
        try:
            rows = requests.get(base + "/odds/v1/sources", timeout=5).json()
            source = next(row["source"] for row in rows if row["source"].endswith(":prematch"))
            params = {"bookmaker": "Bet365", "source": source, "epoch": "", "after": "", "mc": "1"}
            wire.read_changes(requests, base + "/odds/v1/changes", params, {}, 5.0,
                              reader="scanner", cache={})
            assert len(server._vector_slots) == 1

            def paused_send(*args, **kwargs):
                entered.set()
                assert release.wait(5), "send pred prvým zámkom sa neuvolnil"
                return original_send(*args, **kwargs)

            def read_delayed():
                try:
                    wire.read_changes(requests, base + "/odds/v1/changes", params, {}, 5.0,
                                      reader="scanner", cache={})
                except Exception as exc:
                    errors.append(exc)

            vectors.send = paused_send
            delayed = threading.Thread(target=read_delayed, daemon=True)
            delayed.start()
            assert entered.wait(5), "odpoveď sa nedostala pred vectors.send"
            send("stop")
            clock.now += 2
            requests.get(base + "/odds/v1/sources", timeout=5).raise_for_status()
            if recreate:
                clock.now += EXPORT_GRACE + 2
                assert requests.get(base + "/odds/v1/sources", timeout=5).json() == []
                send("start")
                send("http", path="/contentdata/matchbettingcontentapi/coupon",
                     data=response("prematch", "/coupon")["data"], request_at=clock.now + 0.05)
                send("socket_open", socket="s1")
                confirm(send)
                clock.now += 2
                document = requests.get(base + "/odds/v1/changes", params=params, timeout=5).json()
                assert document["health"]["usable"] is True
            release.set()
            delayed.join(timeout=10)
            assert not delayed.is_alive()
            assert errors == [], errors
            assert server._vector_slots == {}, server._vector_slots
        finally:
            release.set()
            vectors.send = original_send
            if delayed is not None:
                delayed.join(timeout=10)
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    scenario(False)       # stop + pump počas grace pred prvým zámkom
    scenario(True)        # rovnaký race, ale po drop+recreate zdroja


def test_frames_that_never_reach_a_view_are_counted_by_reason():
    """0 zápasov PREMATCH musí mať dôvod: socket bez socket_open, stará generácia, čas pred hranicou."""
    clock, hub, send = setup()
    send("ws", socket="s2", data="\x15__time\x01U|TI=20261117140500000;|")   # socket sa nikdy neotvoril
    send("contact", generation=0)                                          # stará generácia karty
    send("gap")
    fence = clock.now
    send("ws", socket="s1", data="\x15__time\x01U|TI=20261117140500000;|", at=fence - 0.2)   # čas pred hranicou
    assert hub.status()["dropped"] == {"ws_unopened_socket": 1, "stale_generation": 1, "below_fence": 1}, hub.status()
    # počítanie nezastaví zdravý zber: po medzere treba novú snímku ponuky (ako obnovená karta)
    send("http", path="/contentdata/matchbettingcontentapi/coupon",
         data=response("prematch", "/coupon")["data"], request_at=clock.now)
    confirm(send)
    store = OddsStore(clock=clock)
    pump(hub, store)
    assert prices(store, "Bet365", False, clock())["202407734"]["h2h"]["home"] == 7


def run():
    for name, fn in sorted(globals().copy().items()):
        if name.startswith("test_"):
            fn()


if __name__ == "__main__":
    run()
