"""E2E test Chrome rozšírenia proti napodobenine Tipsportu (devmock) – bez prístupu k Tipsportu.

python -m surebet.tipsport_feed.e2e [--chrome CESTA] [--headed]

Spustí receiver (127.0.0.1:8766), devmock (127.0.0.1:8790) a Chrome for Testing s dočasným profilom
a kópiou rozšírenia nasmerovanou na mock (auto-resync zapnutý, kratšie časy). Rozšírenie číta sieť cez
chrome.debugger rovnako ako v bežnom Chrome; vlastný CDP port testu slúži len na otvorenie a zatvorenie
karty. Overí snapshot, aktualizácie, filtrovanie cudzích dát, chýbajúcu verziu + resync, výpadok
WebSocketu, ticho, obnovenie stránky, zatvorenie karty a reštart receivera.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import websocket

from . import devmock
from .feed import TipsportFeed
from .models import SnapshotBundle
from .receiver import CONNECTED, DISCONNECTED, STALE, LiveReceiver, make_server

RX_PORT, MOCK_PORT = 8766, 8790
EXTENSION_DIR = Path(__file__).resolve().parent / "chrome_extension"
MOCK = f"http://127.0.0.1:{MOCK_PORT}"
TEST_CONFIG = f"""export const CONFIG = {{
  origin: "{MOCK}", wsPrefix: "ws://127.0.0.1:{MOCK_PORT}/socket.io/", receiverUrl: "http://127.0.0.1:{RX_PORT}",
  autoResyncDefault: true, resyncAfterMs: 2000, resyncMinGapMs: 4000,
}};
"""


def find_chrome() -> str | None:
    pattern = os.path.expanduser("~/Library/Caches/ms-playwright/chromium-*/chrome-mac*/"
                                 "Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing")
    found = sorted(glob.glob(pattern))
    return found[-1] if found else None


class Browser:
    """Chrome for Testing s dočasným profilom; CDP len na správu kariet."""

    def __init__(self, chrome: str, extension: Path, profile: Path, headed: bool):
        args = [chrome, f"--user-data-dir={profile}", f"--load-extension={extension}",
                f"--disable-extensions-except={extension}", "--no-first-run", "--no-default-browser-check",
                "--remote-debugging-port=0", "about:blank"]
        if not headed:
            args.insert(1, "--headless=new")
        self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        port_file = profile / "DevToolsActivePort"
        deadline = time.time() + 30
        while not port_file.exists() or len(port_file.read_text().splitlines()) < 2:
            if time.time() > deadline:
                raise RuntimeError("Chrome for Testing nenaštartoval")
            time.sleep(0.1)
        port, path = port_file.read_text().splitlines()[:2]
        self.ws = websocket.create_connection(f"ws://127.0.0.1:{port}{path}", timeout=30)
        self._id = 0

    def cmd(self, method: str, **params) -> dict:
        self._id += 1
        self.ws.send(json.dumps({"id": self._id, "method": method, "params": params}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == self._id:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg["result"]

    def open(self, url: str) -> str:
        return self.cmd("Target.createTarget", url=url)["targetId"]

    def close_tab(self, target_id: str) -> None:
        self.cmd("Target.closeTarget", targetId=target_id)

    def quit(self) -> None:
        try:
            self.cmd("Browser.close")
        except Exception:
            self.proc.terminate()
        self.proc.wait(timeout=10)


class Receiver:
    def __init__(self, record: Path):
        self.record = record
        self.start()

    def start(self) -> None:
        self.rx = LiveReceiver(record_path=str(self.record))
        self.rx.start()
        self.server = make_server(self.rx, "127.0.0.1", RX_PORT)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def restart(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.rx.stop()
        self.start()

    def status(self) -> dict:
        return self.rx.status()


def wait_for(receiver: Receiver, pred, what: str, timeout: float = 30) -> dict:
    deadline = time.time() + timeout
    st = receiver.status()
    while time.time() < deadline:
        st = receiver.status()
        if pred(st):
            return st
        time.sleep(0.2)
    raise AssertionError(f"{what}: neprišlo do {timeout} s; stav {st['status']} {st['reasons']} "
                         f"LE {st['streams']['LE']['version']} LMEG {st['streams']['LMEG']['version']} "
                         f"chyby {st['errors'][-3:]}")


def _mock(path: str) -> dict:
    with urllib.request.urlopen(MOCK + path, timeout=5) as r:
        return json.loads(r.read())


def _odds_equal_to_mock(receiver: Receiver) -> None:
    """Zastaví časovú os mocku a porovná normalizované kurzy receivera s nezávislo normalizovaným stavom mocku."""
    _mock("/control/silence?seconds=3")
    time.sleep(1.0)
    st = _mock("/control/state")
    data = receiver.rx.snapshot_json()
    assert data["versions"] == st["versions"], (data["versions"], st["versions"])
    with urllib.request.urlopen(MOCK + "/rest/offer/v1/live/in-play/entities") as r:
        entities = json.loads(r.read())
    with urllib.request.urlopen(MOCK + "/rest/offer/v1/live/in-play/event-groups/odds") as r:
        odds = json.loads(r.read())
    reference = TipsportFeed()
    reference.load(SnapshotBundle(entities, odds))
    expected = {s.opp_id: (s.odd, s.betting_enabled) for s in reference.snapshot().selections()}
    got = {s["opp_id"]: (s["odd"], s["betting_enabled"]) for m in data["matches"] for mk in m["markets"]
           for s in mk["selections"]}
    assert got == expected, f"rozdiel v {len(set(got.items()) ^ set(expected.items()))} príležitostiach"
    time.sleep(2.2)                                  # koniec ticha, aby ďalší scenár začínal z CONNECTED


def run(chrome: str, headed: bool) -> None:
    tmp = Path(tempfile.mkdtemp(prefix="tipsport-e2e-"))
    ext = tmp / "extension"
    shutil.copytree(EXTENSION_DIR, ext)
    (ext / "config.js").write_text(TEST_CONFIG, encoding="utf-8")
    record = tmp / "capture.jsonl"
    receiver = Receiver(record)
    mock_server = devmock.make_server(devmock.MockTipsport(speed=10, ping_interval=2), MOCK_PORT)
    threading.Thread(target=mock_server.serve_forever, daemon=True).start()
    browser = Browser(chrome, ext, tmp / "profile", headed)
    ok = lambda name: print(f"  ✓ {name}")
    try:
        tab = browser.open(MOCK + "/live?delay=1500")
        wait_for(receiver, lambda s: s["status"] == CONNECTED, "inicializácia snapshotu")
        st = wait_for(receiver, lambda s: s["streams"]["LE"]["version"] >= 10398 and s["streams"]["LMEG"]["version"] >= 10687
                      and s["status"] == CONNECTED, "prehratie záznamu (pridanie/odstránenie zápasov, presuny polí)")
        assert st["matches"] == 111 and st["selections"] == 622, (st["matches"], st["selections"])
        ok(f"snapshot + priebežné aktualizácie: CONNECTED, {st['matches']} zápasov, {st['selections']} príležitostí")
        _odds_equal_to_mock(receiver)
        ok("normalizované kurzy = nezávisle normalizovaný stav servera (vrátane syntetických zmien kurzu)")
        captured = record.read_text(encoding="utf-8")
        for secret in ("mock-sid-should-not-leak", "mock-ns-sid", "secret-should-not-leak", "MULTIBET", "Smock-session",
                       "nesúvisiace dáta", "X-Mock-Token"):
            assert secret not in captured, f"rozšírenie preposlalo nepovolené dáta: {secret}"
        ok("rozšírenie neposlalo sid, tokeny, session namespace, tikety ani nesúvisiace REST")

        _mock("/control/unsubscribe")
        st = wait_for(receiver, lambda s: s["status"] == STALE, "klientské odhlásenie namespace", timeout=5)
        assert not receiver.rx.snapshot_json()["usable"] and st["available_selections"] == 0
        wait_for(receiver, lambda s: s["status"] == CONNECTED, "resync po odhlásení namespace", timeout=40)
        ok("odchádzajúce odhlásenie LE/LMEG pri živých pingoch -> STALE -> resync")

        _mock("/control/binary")
        st = wait_for(receiver, lambda s: s["status"] == STALE, "nepodporovaný live binárny rámec", timeout=5)
        assert not receiver.rx.snapshot_json()["usable"] and st["available_selections"] == 0
        assert "binary-sensitive-payload" not in record.read_text(encoding="utf-8")
        wait_for(receiver, lambda s: s["status"] == CONNECTED, "resync po binárnej udalosti", timeout=40)
        ok("nepodporovaný live binárny rámec -> STALE bez preposlania payloadu -> resync")

        _mock("/control/drop?stream=LMEG")
        wait_for(receiver, lambda s: s["status"] == STALE and s["lost_versions"], "detekcia chýbajúcej verzie")
        st = wait_for(receiver, lambda s: s["status"] == CONNECTED, "auto-resync po medzere", timeout=40)
        assert any("obnovilo kartu" in e["message"] for e in st["errors"]), st["errors"]
        ok(f"chýbajúca verzia {st['lost_versions'][-1]} -> STALE -> obnovenie karty -> CONNECTED")

        _mock("/control/close")
        wait_for(receiver, lambda s: s["status"] != CONNECTED, "výpadok WebSocketu")
        wait_for(receiver, lambda s: s["status"] == CONNECTED, "obnova po výpadku", timeout=40)
        ok("prerušenie spojenia -> nie CONNECTED -> znova CONNECTED")

        _mock("/control/silence?seconds=7")
        wait_for(receiver, lambda s: s["status"] == STALE and any("dáta" in r for r in s["reasons"]), "ticho na spojení")
        wait_for(receiver, lambda s: s["status"] == CONNECTED, "obnova po tichu", timeout=30)
        ok("bez dát dlhšie ako pingInterval + pingTimeout -> STALE -> CONNECTED")

        before = receiver.status()["snapshots_received"]
        _mock("/control/reload")
        wait_for(receiver, lambda s: s["snapshots_received"] >= before + 2 and s["status"] == CONNECTED, "obnovenie stránky")
        ok("obnovenie stránky -> nový snapshot -> CONNECTED")

        browser.close_tab(tab)
        wait_for(receiver, lambda s: s["status"] == DISCONNECTED, "zatvorenie karty")
        browser.open(MOCK + "/live?delay=1500")
        wait_for(receiver, lambda s: s["status"] == CONNECTED, "nová karta")
        ok("zatvorenie karty -> DISCONNECTED; nová karta -> CONNECTED")

        receiver.restart()
        wait_for(receiver, lambda s: s["status"] == CONNECTED, "reštart receivera (auto-resync)", timeout=40)
        ok("reštart receivera -> nový snapshot cez obnovenie karty -> CONNECTED")
        _odds_equal_to_mock(receiver)
        ok("po všetkých scenároch sú kurzy zhodné so serverom")
    finally:
        browser.quit()
        mock_server.shutdown()
        receiver.server.shutdown()
        receiver.rx.stop()
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m surebet.tipsport_feed.e2e", description=__doc__.splitlines()[0])
    ap.add_argument("--chrome", default=find_chrome(), help="Chrome for Testing (bežný Chrome nevie --load-extension)")
    ap.add_argument("--headed", action="store_true", help="viditeľné okno namiesto headless")
    args = ap.parse_args(argv)
    if not args.chrome:
        print("Chýba Chrome for Testing: npx @puppeteer/browsers install chrome@stable alebo --chrome CESTA")
        return 2
    print(f"E2E rozšírenia proti mocku ({args.chrome.split('/')[-1]}):")
    run(args.chrome, args.headed)
    print("E2E prešiel ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
