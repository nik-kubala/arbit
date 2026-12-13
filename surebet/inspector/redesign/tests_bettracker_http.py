"""Offline HTTP: Scanner-final authority, idempotency, history and read-only preview."""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import json
import time

from .server import AppState, make_server


@contextmanager
def running(app):
    with make_server(app, port=0) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


def call(port, method, path, body=None, *, site="same-origin"):
    with_connection = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        with_connection.request(method, path, None if body is None else json.dumps(body),
                                {"Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json",
                                 "Sec-Fetch-Site": site})
        response = with_connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        with_connection.close()


def scanner_state(now):
    legs = []
    for i, (book, outcome) in enumerate((("FortunaSK", "home"), ("TipsportSK", "away"))):
        source, fixture, market, selection = f"src{i}", f"ev{i}", "mw", outcome
        legs.append({"bookmaker": book, "outcome": outcome, "price": 2.2, "stake": 10.01,
                     "source": source, "fixture": fixture, "market_id": market, "selection_id": selection,
                     "trace": f"{source}|{market}|{selection}", "updated": now - 1, "expires": now + 60})
    row = {"key": "ver:fixture", "first_seen": now - 22.12345, "start": datetime.fromtimestamp(now + 600, timezone.utc).isoformat(),
           "active_since": now - 2,
           "home": "Sinner", "away": "Alcaraz", "sport": "tennis", "league": "ATP", "market": "Víťaz zápasu",
           "canonical_market": "h2h", "klass": "confirmed", "basis": "strict", "settlement": "verified",
           "identity_verified": True, "identity_valid_until": now + 60, "live": False, "profit": 10, "legs": legs}
    return {"updated": now, "surebets_count": 1, "surebets": [row]}


def run():
    with TemporaryDirectory() as tmp:
        data = Path(tmp)
        published = scanner_state(int(time.time()))  # first_seen po zaokrúhlení určite nie je rovnaký
        final_file = data / "state.json"

        def publish():
            tmp_file = final_file.with_suffix(".tmp")
            tmp_file.write_text(json.dumps(published), encoding="utf-8")
            tmp_file.replace(final_file)

        row = published["surebets"][0]
        bet_url, money_url = "/api/app/bets", "/api/app/balances"
        payload = {"client_request_id": "case-1", "stakes_eur": [10.01, 10.01],
                   "opportunity": {"key": row["key"], "episode": row["first_seen"], "market": row["market"],
                                   "start": row["start"], "legs": deepcopy(row["legs"]), "raw": deepcopy(row)}}
        row["legs"][0]["slip"] = "not-for-the-tracker"
        publish()
        app = AppState(data / "personal", None, seed=False, scanner_state_path=final_file)
        with running(app) as port:
            assert call(port, "GET", "/api/app/current", site="cross-site") == (403, {"error": "origin"})
            status, current = call(port, "GET", "/api/app/current")
            assert status == 200 and current["opportunities"][0]["first_seen"] == row["first_seen"]
            assert "slip" not in current["opportunities"][0]["legs"][0]
            status, failed = call(port, "POST", bet_url, payload)
            assert status == 422 and failed["error"] == "insufficient_balance", failed
            assert call(port, "GET", bet_url)[1]["total"] == 0
            for book in ("fortuna", "tipsport"):
                assert call(port, "PUT", f"{money_url}/{book}", {"available_eur": 100})[0] == 200
            stale_native = deepcopy(payload)
            stale_native["opportunity"]["raw"]["legs"][0]["fixture"] += "-other"
            assert call(port, "POST", bet_url, stale_native)[0] == 409
            stale_episode = deepcopy(payload)
            stale_episode["opportunity"]["episode"] = round(row["first_seen"], 2)
            assert call(port, "POST", bet_url, stale_episode)[0] == 422
            stale_episode["opportunity"]["episode"] = row["active_since"]
            assert call(port, "POST", bet_url, stale_episode)[0] == 422
            row.pop("canonical_market")
            publish()
            assert call(port, "POST", bet_url, payload)[0] == 422
            row["canonical_market"] = "h2h"
            published["surebets"].append(deepcopy(row))
            published["surebets_count"] = 2
            publish()
            assert call(port, "POST", bet_url, payload)[0] == 422
            published["surebets"][-1]["legs"][0]["expires"] = published["updated"]
            publish()
            assert call(port, "POST", bet_url, payload)[0] == 422
            published["surebets"].pop()
            published["surebets_count"] = 1
            expiry = row["legs"][0]["expires"]
            row["legs"][0]["expires"] = published["updated"]
            publish()
            assert call(port, "POST", bet_url, payload)[0] == 422
            row["legs"][0]["expires"] = expiry
            publish()
            status, created = call(port, "POST", bet_url, payload)
            assert status == 201 and created["duplicate"] is False, created
            bet = created["bet"]
            assert bet["opportunity"]["raw"]["canonical_market"] == "h2h"
            assert "slip" not in bet["opportunity"]["raw"]["legs"][0]
            assert created["balances"]["fortuna"]["available_eur"] == 89.99
            final_file.unlink()
            status, restored = call(port, "POST", bet_url, payload)
            assert status == 200 and restored["duplicate"] and restored["bet"]["id"] == bet["id"]
            assert call(port, "POST", bet_url, dict(payload, stakes_eur=[10.02, 10.01]))[0] == 409
            assert call(port, "POST", bet_url, dict(payload, client_request_id="case-2"))[0] == 422
            alternate = data / "alternate.json"
            alternate.write_text(json.dumps(published), encoding="utf-8")
            fresh_attempt = dict(payload, client_request_id="case-2", scanner_state_path=str(alternate))
            assert call(port, "POST", bet_url, fresh_attempt)[0] == 422
            final_file.symlink_to(alternate)
            assert call(port, "POST", bet_url, fresh_attempt)[0] == 422
            final_file.unlink()
            final_file.write_text("{", encoding="utf-8")
            assert call(port, "POST", bet_url, fresh_attempt)[0] == 422
            with final_file.open("wb") as file:
                file.truncate(16 * 1024 * 1024 + 1)
            assert call(port, "POST", bet_url, fresh_attempt)[0] == 422
            assert call(port, "GET", bet_url + "?status=pending&book=fortuna&q=sinner")[1]["bets"] == [bet]
            assert call(port, "GET", bet_url + "?status=settled")[1]["bets"] == []
            assert call(port, "GET", bet_url + "?limit=-1")[0] == 400
            settle_url = f"{bet_url}/{bet['id']}/settle"
            resolution = {"confirmed": True, "legs": [{"result": "won", "actual_payout_eur": 21.68}, {"result": "lost"}]}
            assert call(port, "POST", settle_url, dict(resolution, confirmed=False))[0] == 422
            status, settled = call(port, "POST", settle_url, resolution)
            assert status == 200 and settled["bet"]["actual_profit_eur"] == 1.66, settled
            assert settled["balances"]["fortuna"]["balance_eur"] == 111.67
            assert settled["balances"]["tipsport"]["balance_eur"] == 89.99
            assert call(port, "POST", settle_url, resolution) == (200, settled)
            status, stats = call(port, "GET", bet_url + "/stats")
            bucket = {"settled_count": 1, "stake_eur": 20.02, "profit_eur": 1.66, "roi_pct": 8.29}
            assert status == 200 and stats["total"] == stats["last_30_days"] == bucket, stats
            utc_day = datetime.fromtimestamp(settled["bet"]["settled_at"], timezone.utc).date()
            assert stats["daily"] == [{"start_date": utc_day.isoformat(), **bucket}]
            assert stats["weekly"][0]["start_date"] == utc_day.fromordinal(
                utc_day.toordinal() - utc_day.weekday()).isoformat()
            assert stats["monthly"][0]["start_date"] == utc_day.replace(day=1).isoformat()

        with running(AppState(data / "personal", None, seed=False, scanner_state_path=final_file)) as port:
            assert call(port, "GET", bet_url + "?status=settled")[1]["bets"][0]["id"] == bet["id"]
            assert call(port, "GET", money_url)[1]["balances"]["fortuna"]["reserved_eur"] == 0
            published.clear()
            published.update(scanner_state(time.time() - 0.1))
            row = published["surebets"][0]
            row["key"] = "ver:other_fixture"
            publish()
            payload.update(client_request_id="refund-1", opportunity={
                "key": row["key"], "episode": row["first_seen"], "market": row["market"],
                "start": row["start"], "legs": deepcopy(row["legs"]), "raw": deepcopy(row)})
            status, created = call(port, "POST", bet_url, payload)
            assert status == 201, created
            settle_url = f"{bet_url}/{created['bet']['id']}/settle"
            status, refunded = call(port, "POST", settle_url, {"confirmed": True, "legs": ["void", {"result": "void"}]})
            assert status == 200 and refunded["bet"]["result"] == "void", refunded
            assert call(port, "GET", bet_url + "?result=refunded")[1]["bets"] == [refunded["bet"]]
            assert call(port, "GET", bet_url + "/stats")[1]["total"] == {
                "settled_count": 2, "stake_eur": 40.04, "profit_eur": 1.66, "roi_pct": 4.15}

        untouched = data / "read-only"
        with running(AppState(untouched, "http://127.0.0.1:1", seed=True)) as port:
            for method, path, body in (("GET", bet_url, None), ("POST", bet_url, payload),
                                       ("PUT", money_url + "/fortuna", {"available_eur": 1}),
                                       ("POST", "/api/app/review/incorrect", {})):
                assert call(port, method, path, body) == (403, {"error": "read_only"})
        assert not untouched.exists()
    print("OK: offline BetTracker HTTP authority, replay, settlement, restart, read-only preview")


if __name__ == "__main__":
    run()
