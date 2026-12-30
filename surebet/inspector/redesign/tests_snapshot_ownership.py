"""Vlastníctvo lokálneho PREMATCH snapshotu: jedna celá generácia a vlastná kópia čitateľa.

Dve reálne čitateľské plochy nad tým istým publikovaným stavom Scannera:

1. Súborová – `bettracker_api._read_final` (jeden deskriptor, `O_NOFOLLOW|O_NONBLOCK`,
   `stamp` = (dev, ino, size, mtime_ns) pred aj po čítaní) a verejné `resolve_current` /
   `resolve_snapshot`. Zapisovateľ je reálny `main._write_json_atomic` / `main._state_write`
   (tmp + `os.replace`, jediný zapisovateľ pod `_DIAG_LOCK`), nie napodobenina.
2. Pamäťová – `snapshot_reader.SnapshotReader` (TTL, single-flight zámok počas fetchu,
   negatívna cache, `copy.deepcopy`), trieda z produkčnej cesty.

Tvrdenia: každý čitateľ dostane práve jednu celú generáciu, drží si vlastnú kópiu (žiadne
aliasovanie na živý súbor, cache ani na inú odpoveď) a nekompletný alebo zlyhaný vstup je
`None` (fail-closed). Všetko je deterministické: pevné hodiny, `threading.Event` brány
(žiadne sleepy) a žiadne vzorkovanie prepletení. Kontrolné mutácie (plytká kópia, zápis na
miesto) dokazujú, že tvrdenia majú zuby; bez nich prejdú aj poškodené implementácie.

Transport cache je syntetický (model SSH): protitrhací mechanizmus vzdialeného
`_REMOTE_SCRIPT` (dvojitý stat inode/mtime/veľkosť + PID/cwd) sa offline overiť nedá
a test ho netvrdí. Sada sa nedotýka `_DEFAULT` ani siete.

    python -m surebet.inspector.redesign.tests_snapshot_ownership
"""
from __future__ import annotations

import copy
import json
import os
import shutil
import sys
import tempfile
import threading
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ... import main as scanner_main
from . import bettracker_api as api
from . import snapshot_reader as sr

T = 1_800_000_000.0            # pevné hodiny; žiadne meranie reálneho času
MAX_GEN = 6
GATE_WAIT = 30.0               # poistka proti uviaznutiu testu, nie synchronizácia


# ---------------------------------------------------------------- syntetické generácie
def _start_iso() -> str:
    return (datetime.fromtimestamp(T, timezone.utc) + timedelta(hours=2)).isoformat()


def _leg(g: int, i: int, j: int, price: float) -> dict:
    """Každá noha má vlastnú natívnu identitu, inak `current` riadok zahodí ako duplicitu."""
    return {"bookmaker": "SynBookSK", "outcome": f"home-{g}-{i}-{j}", "price": price, "stake": 10.0,
            "updated": T - 5, "source": "syn", "fixture": f"syn-fx-{g}-{i}-{j}",
            "market_id": f"syn-mkt-{g}-{i}-{j}", "selection_id": f"syn-sel-{g}-{i}-{j}",
            "trace": f"syn|syn-mkt-{g}-{i}-{j}|syn-sel-{g}-{i}-{j}", "expires": T + 300}


def _row(g: int, i: int) -> dict:
    return {"key": f"syn-key-{g}-{i}", "profit": 5.0, "sport": "football", "league": "SynL",
            "live": False, "score": None, "clock": None, "home": f"Home {g}", "away": f"Away {g}",
            "start": _start_iso(), "market": "1X2", "canonical_market": "h2h",
            "total_stake": 20.0, "klass": "confirmed", "reasons": [], "settlement": "verified",
            "risks": [], "basis": "market_outcomes", "assumptions": [], "canonical_id": None,
            "identity_verified": True, "identity_valid_until": T + 3600, "first_seen": T - 100,
            "legs": [_leg(g, i, j, 1.9 + 0.1 * j) for j in range(2)]}


def payload(g: int) -> dict:
    """Jedna generácia snapshotu; počet riadkov sa strieda 1/2, aby bola zmes generácií čitateľná."""
    n = 1 + g % 2
    return {"updated": T - 5 + g, "surebets_count": n, "surebets": [_row(g, i) for i in range(n)]}


# Očakávaný výsledok je `project()` tej istej generácie, takže zmes generácií aj tiché
# dropnutie poľa je viditeľné porovnaním celej štruktúry.
EXPECT = {g: sr.project(copy.deepcopy(payload(g))) for g in range(MAX_GEN + 1)}


def gen_of(value):
    """Generácia payloadu alebo None; neznáma/zmiešaná generácia sa nedá zamaskovať."""
    if not isinstance(value, dict) or not isinstance(value.get("updated"), (int, float)):
        return None
    return int(round(value["updated"] - (T - 5)))


class _Fails:
    """Porušené tvrdenia; prázdny zoznam = sada prešla. Kontrolné behy čítajú labely."""

    def __init__(self) -> None:
        self.items: list[str] = []
        self.total = 0

    def check(self, label: str, cond, detail: str = "") -> bool:
        self.total += 1
        ok = bool(cond)
        if not ok:
            self.items.append(f"{label} ({detail})" if detail else label)
        return ok


# ---------------------------------------------------------------- deterministické brány
class _GatedOpen:
    """Proxy za modul `os` čitateľa: prvý `os.open` fd otvorí (starý inode) a čaká na uvoľnenie.

    `os.replace` otvorený deskriptor nepreruší, takže čitateľ deterministicky dočíta starý
    inode; brána len zaručí, že náhrada prebehne až po otvorení.
    """

    def __init__(self, real) -> None:
        self._real, self._armed = real, True
        self.entered, self.release = threading.Event(), threading.Event()

    def open(self, path, flags, mode=0o777, *, dir_fd=None):
        fd = (self._real.open(path, flags, mode) if dir_fd is None
              else self._real.open(path, flags, mode, dir_fd=dir_fd))
        if self._armed:
            self._armed = False
            self.entered.set()
            if not self.release.wait(GATE_WAIT):
                os.close(fd)
                raise OSError("brána os.open sa neuvoľnila")
        return fd

    def __getattr__(self, name):
        return getattr(self._real, name)


class _GatedReplace:
    """Proxy za modul `os` zapisovateľa: prvý `os.replace` sa zastaví už za zápisom `tmp` súboru."""

    def __init__(self, real) -> None:
        self._real, self._armed = real, True
        self.entered, self.release = threading.Event(), threading.Event()

    def replace(self, src, dst, *args, **kwargs):
        if self._armed:
            self._armed = False
            self.entered.set()
            if not self.release.wait(GATE_WAIT):
                raise OSError("brána os.replace sa neuvoľnila")
        return self._real.replace(src, dst, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._real, name)


class _Clock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class _Transport:
    """Syntetický transport cache (model SSH): ďalšia generácia, zlyhanie alebo brána."""

    def __init__(self, payloads, *, gated: bool = False) -> None:
        self.payloads = list(payloads)
        self.calls = 0
        self.fail = False
        self._gated = gated
        self.entered, self.release = threading.Event(), threading.Event()

    def __call__(self, _script: bytes) -> bytes:
        self.calls += 1
        if self.fail:
            raise OSError("syntetické zlyhanie transportu")
        body = json.dumps(self.payloads.pop(0), ensure_ascii=False).encode("utf-8")
        if self._gated:
            self._gated = False
            self.entered.set()
            if not self.release.wait(GATE_WAIT):
                raise OSError("brána transportu sa neuvoľnila")
        return body


def _reader(transport, clock, *, ttl: float = 10.0) -> sr.SnapshotReader:
    return sr.SnapshotReader(transport=transport, ttl=ttl, negative_ttl=5.0, now=clock)


# ---------------------------------------------------------------- súborová plocha
def _generations(fails: _Fails, root: Path) -> None:
    """Dokončená náhrada = celá nová generácia; držaná odpoveď sa neskoršou náhradou nemení."""
    path = root / "gens.json"
    scanner_main._write_json_atomic(path, payload(0))
    ino_old = os.stat(path).st_ino
    data, stamp = api._read_final(path)
    fails.check("F1", data == EXPECT[0] and stamp is not None and stamp[1] == ino_old,
                "prvý čitateľ nevidel celú generáciu G0")
    scanner_main._write_json_atomic(path, payload(1))
    ino_new = os.stat(path).st_ino
    data, stamp = api._read_final(path)
    fails.check("F2", data == EXPECT[1] and stamp is not None and stamp[1] == ino_new,
                "čitateľ po dokončenej náhrade nevidel celú generáciu G1")
    fails.check("F2b", ino_new != ino_old, "náhrada nezmenila inode (rename sa nevykonal)")
    held, held_stamp = data, stamp
    frozen = copy.deepcopy(held)
    row, rstamp = api.resolve_current(path, "syn-key-1-0", T - 100, T, classic=True)
    fails.check("F8", row is not None and row.get("key") == "syn-key-1-0" and rstamp == held_stamp,
                "resolve_current nevrátil riadok a stamp z tej istej generácie")
    scanner_main._write_json_atomic(path, payload(3))
    api._read_final(path)
    fails.check("F9", held == frozen and gen_of(held) == 1,
                "držaná odpoveď sa zmenila po neskoršej náhrade (aliasovanie na živý stav)")


def _sequence(fails: _Fails, root: Path) -> None:
    """Postupné náhrady: každé čítanie je celá generácia a poradie generácií nikdy neklesne."""
    path = root / "seq.json"
    seen, whole = [], True
    for g in range(MAX_GEN + 1):
        scanner_main._write_json_atomic(path, payload(g))
        data, stamp = api._read_final(path)
        whole = whole and data == EXPECT[g] and stamp is not None
        seen.append(gen_of(data))
    fails.check("F4", whole and seen == list(range(MAX_GEN + 1)),
                f"čitateľ nevidel celé generácie v poradí: {seen}")


def _pinned(fails: _Fails, root: Path) -> None:
    """Čitateľ s otvoreným starým inode dostane po náhrade celú starú generáciu a starý stamp."""
    path = root / "pin.json"
    scanner_main._write_json_atomic(path, payload(0))
    ino_old = os.stat(path).st_ino
    gate = _GatedOpen(os)
    out: list = []
    reader = threading.Thread(target=lambda: out.append(api._read_final(path)), daemon=True)
    api.os = gate
    try:
        reader.start()
        fails.check("F3a", gate.entered.wait(GATE_WAIT), "čitateľ sa nedostal do brány os.open")
        scanner_main._write_json_atomic(path, payload(1))
    finally:
        gate.release.set()
        api.os = os
    reader.join(GATE_WAIT)
    fails.check("F3b", not reader.is_alive() and len(out) == 1, "čitateľ nedokončil čítanie")
    data, stamp = out[0] if out else (None, None)
    fails.check("F3", data == EXPECT[0] and stamp is not None and stamp[1] == ino_old,
                "čitateľ so starým deskriptorom nedostal celú starú generáciu so starým stampom")
    data, stamp = api._read_final(path)
    fails.check("F4", data == EXPECT[1] and stamp is not None and stamp[1] == os.stat(path).st_ino,
                "čitateľ začatý po náhrade nevidel celú generáciu G1")
    fails.check("F4b", stamp is not None and stamp[1] != ino_old,
                "stamp nového čitateľa ukazuje starý inode")


def _atomic_window(fails: _Fails, root: Path) -> None:
    """Reálny zapisovateľ blokovaný pred `os.replace`: čitateľ vidí len celú pôvodnú generáciu."""
    path = root / "window.json"
    scanner_main._write_json_atomic(path, payload(0))
    before = api._read_final(path)
    gate = _GatedReplace(os)
    failed: list = []

    def _write() -> None:
        try:
            scanner_main._write_json_atomic(path, payload(2))
        except BaseException as exc:            # noqa: BLE001 - zlyhanie zapisovateľa nesmie zmiznúť
            failed.append(exc)

    writer = threading.Thread(target=_write, daemon=True)
    scanner_main.os = gate
    try:
        writer.start()
        fails.check("F5a", gate.entered.wait(GATE_WAIT), "zapisovateľ sa nedostal pred os.replace")
        fails.check("F5b", path.with_suffix(".tmp").exists(), "zapisovateľ nepripravil tmp súbor")
        during = [api._read_final(path) for _ in range(4)]
        fails.check("F5", during == [before] * 4,
                    "čitateľ počas zápisu tmp videl niečo iné ako celú pôvodnú generáciu")
    finally:
        gate.release.set()
        scanner_main.os = os
    writer.join(GATE_WAIT)
    after, after_stamp = api._read_final(path)
    fails.check("F6", not writer.is_alive() and not failed and after == EXPECT[2]
                and after_stamp is not None and after_stamp[1] == os.stat(path).st_ino,
                "po os.replace čitateľ nevidel celú novú generáciu")


def _applier(fails: _Fails, root: Path) -> None:
    """Reálny zapisovateľ `main._state_write` pripája payload; čitateľ vidí celý zlúčený stav."""
    path = root / "state.json"
    scanner_main._state_write(path, payload(0))
    first, _stamp = api._read_final(path)
    fails.check("A1", first == EXPECT[0], "čitateľ nevidel celý stav po prvom zápise")
    scanner_main._state_write(path, {"diag": {"ok": True}})
    merged, merged_stamp = api._read_final(path)
    fails.check("A2", merged == EXPECT[0] and merged_stamp is not None,
                "applier po pripojení diagnostiky nezachoval celú generáciu pre čitateľa")
    raw = json.loads(path.read_text(encoding="utf-8"))
    fails.check("A3", raw.get("diag") == {"ok": True} and raw.get("updated") == EXPECT[0]["updated"],
                "applier nepripojil diagnostiku k pôvodnému stavu")


def _torn_control(fails: _Fails, root: Path) -> None:
    """Kontrola zubov F5/F6: náhrada na miesto (polovica, brána, zvyšok) musí byť pre čitateľa None."""
    path = root / "torn.json"
    scanner_main._write_json_atomic(path, payload(0))
    raw = json.dumps(payload(3), ensure_ascii=False).encode("utf-8")
    half, finish = threading.Event(), threading.Event()

    def _inplace() -> None:
        with open(path, "wb") as fh:
            fh.write(raw[: len(raw) // 2])
            fh.flush()
            os.fsync(fh.fileno())
            half.set()
            finish.wait(GATE_WAIT)
            fh.write(raw[len(raw) // 2:])

    writer = threading.Thread(target=_inplace, daemon=True)
    writer.start()
    try:
        fails.check("X5a", half.wait(GATE_WAIT), "polovičný zápis sa nedostal do okna")
        torn: list = []
        readers = [threading.Thread(target=lambda: torn.append(api._read_final(path)), daemon=True)
                   for _ in range(4)]
        for reader in readers:
            reader.start()
        for reader in readers:
            reader.join(GATE_WAIT)
        fails.check("X5", len(torn) == 4 and all(item == (None, None) for item in torn),
                    f"čitateľ prijal nekompletný snapshot namiesto (None, None): {torn}")
    finally:
        finish.set()
        writer.join(GATE_WAIT)
    whole, _stamp = api._read_final(path)
    fails.check("X5c", whole == EXPECT[3], "po dokončení zápisu čitateľ nevidel celú novú generáciu")


# ---------------------------------------------------------------- pamäťová cache
def _cache_ttl(fails: _Fails) -> None:
    """Cache hit v TTL a invalidácia presne na hranici (`now - cache_at < ttl` je striktné)."""
    clock = _Clock()
    transport = _Transport([payload(0), payload(1)])
    reader = _reader(transport, clock)
    fails.check("C1a", reader.read_current() == EXPECT[0], "prvý čitateľ cache nevidel celú generáciu G0")
    again = reader.read_current()
    fails.check("C1", again == EXPECT[0] and transport.calls == 1,
                f"druhé čítanie v TTL nebolo cache hit (calls={transport.calls})")
    clock.advance(10.0)
    new = reader.read_current()
    fails.check("C2", new == EXPECT[1] and new != EXPECT[0] and transport.calls == 2,
                f"na hranici TTL čitateľ nevidel celú generáciu G1 (calls={transport.calls})")


def _cache_isolation(fails: _Fails) -> None:
    """Mutácia kópie jedného čitateľa nesmie preniknúť k druhému ani do cache."""
    clock, transport = _Clock(), _Transport([payload(3)])
    reader = _reader(transport, clock)
    mine = reader.read_current()
    fails.check("C4a", mine == EXPECT[3], "prvý čitateľ nevidel celú generáciu G3")
    mine["surebets"][0]["legs"][0]["price"] = 99.0
    mine["surebets"][0]["reasons"].append("syn-mutation")
    mine["surebets_count"] = 999
    other, third = reader.read_current(), reader.read_current()
    fails.check("C4", other == EXPECT[3] and third == EXPECT[3],
                "mutácia kópie jedného čitateľa prenikla k druhému čitateľovi alebo do cache")
    fails.check("C5", mine is not other and other is not third
                and other["surebets"][0] is not third["surebets"][0]
                and other["surebets"][0]["legs"][0] is not third["surebets"][0]["legs"][0],
                "čitatelia zdieľajú vnorené objekty")


def _cache_flight(fails: _Fails) -> None:
    """Single-flight: čitateľ začatý počas prebiehajúceho fetchu si nevyžiada druhý a vidí celú G2."""
    clock, transport = _Clock(), _Transport([payload(2)], gated=True)
    reader = _reader(transport, clock)
    out: list = []
    first = threading.Thread(target=lambda: out.append(reader.read_current()), daemon=True)
    second = threading.Thread(target=lambda: out.append(reader.read_current()), daemon=True)
    first.start()
    try:
        fails.check("C3a", transport.entered.wait(GATE_WAIT), "prvý čitateľ sa nedostal do transportu")
        second.start()
    finally:
        transport.release.set()
    first.join(GATE_WAIT)
    second.join(GATE_WAIT)
    fails.check("C3", not first.is_alive() and not second.is_alive() and len(out) == 2
                and all(item == EXPECT[2] for item in out) and transport.calls == 1,
                f"čitatelia si vyžiadali viac ako jeden fetch alebo nevideli celú G2 (calls={transport.calls})")


def _cache_fail_closed(fails: _Fails) -> None:
    """Zlyhaný fetch nesmie vrátiť starý payload; negatívna cache potláča pokusy do negative_ttl."""
    clock, transport = _Clock(), _Transport([payload(0)])
    reader = _reader(transport, clock)
    fails.check("C6a", reader.read_current() == EXPECT[0], "úvodná generácia G0 nie je celá")
    clock.advance(10.0)
    transport.fail = True
    fails.check("C6", reader.read_current() is None, "po zlyhanom fetchi čitateľ dostal starý payload")
    calls = transport.calls
    fails.check("C6b", reader.read_current() is None and transport.calls == calls,
                f"negatívna cache nepotlačila ďalší pokus (calls={transport.calls})")
    clock.advance(5.0)
    transport.fail = False
    transport.payloads = [payload(4)]
    fails.check("C7", reader.read_current() == EXPECT[4], "po negative_ttl čitateľ nevidel celú G4")


def _shallow_control(fails: _Fails) -> None:
    """Kontrola zubov C4/C5: s plytkou kópiou musia tie isté tvrdenia padnúť."""
    real = sr.copy
    probe = _Fails()
    try:
        sr.copy = types.SimpleNamespace(deepcopy=copy.copy, __name__="copy")
        _cache_isolation(probe)
    finally:
        sr.copy = real
    caught = {label for label in ("C4", "C5") for item in probe.items if item.startswith(label)}
    fails.check("X-C4", caught == {"C4", "C5"},
                f"plytká kópia nepadla na C4 aj C5 (padlo: {sorted(caught)})")
    green = _Fails()
    _cache_isolation(green)
    fails.check("X-C4b", green.items == [], f"izolácia po obnovení deepcopy neprešla: {green.items}")


# ---------------------------------------------------------------- runner
def run() -> None:
    fails = _Fails()
    fails.check("P0", all(value is not None for value in EXPECT.values())
                and len({json.dumps(value, sort_keys=True) for value in EXPECT.values()}) == len(EXPECT),
                "syntetické generácie nie sú platné pre project() alebo sa nedajú rozlíšiť")
    fails.check("P1", sr._DEFAULT._cache is None and sr._DEFAULT._transport is sr._ssh_transport
                and sr._DEFAULT._failed_at is None,
                "sada siahla na globálneho čitateľa _DEFAULT (inak by mohla ísť cez SSH)")
    root = Path(tempfile.mkdtemp(prefix="snap-owner-"))
    try:
        for name in ("gens", "seq", "pin", "window", "state", "torn"):
            (root / name).mkdir()
        _generations(fails, root / "gens")
        _sequence(fails, root / "seq")
        _pinned(fails, root / "pin")
        _atomic_window(fails, root / "window")
        _applier(fails, root / "state")
        _torn_control(fails, root / "torn")
    finally:
        shutil.rmtree(root, ignore_errors=True)
    _cache_ttl(fails)
    _cache_isolation(fails)
    _cache_flight(fails)
    _cache_fail_closed(fails)
    _shallow_control(fails)
    fails.check("P1b", sr._DEFAULT._cache is None and sr._DEFAULT._transport is sr._ssh_transport,
                "počas sady sa zmenil globálny čitateľ _DEFAULT")
    print(f"snapshot ownership: checks={fails.total} failures={len(fails.items)} "
          f"python={sys.version.split()[0]}")
    if fails.items:
        raise AssertionError("; ".join(fails.items))


if __name__ == "__main__":
    run()
